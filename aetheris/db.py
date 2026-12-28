"""SQLite storage. One connection, used only from the asyncio thread."""
import json
import logging
import os
import sqlite3
import threading
import time

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,            -- fact | pref | grant | note | directive
  text TEXT NOT NULL,
  mode TEXT,                     -- directives: dm | queue | silent (legacy "voice" reads as dm)
  start_ts REAL, end_ts REAL,    -- one-off window / expiry (unix seconds)
  rrule TEXT, duration_min INTEGER,   -- recurring directives
  break_through TEXT,            -- none | urgent | critical
  created REAL NOT NULL,
  source TEXT,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS history (
  key TEXT PRIMARY KEY, messages TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
  day TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, model)
);
CREATE TABLE IF NOT EXISTS workers (
  id TEXT PRIMARY KEY, project TEXT, cwd TEXT, kind TEXT, session_id TEXT, thread_id INTEGER,
  status TEXT, created REAL, task TEXT, last_result TEXT, turns INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS questions (
  id TEXT PRIMARY KEY, worker_id TEXT, question TEXT, options TEXT, urgency TEXT,
  answer TEXT, status TEXT, created REAL, answered REAL, pings INTEGER DEFAULT 0, last_ping REAL
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, urgency TEXT, thread_id INTEGER, created REAL, delivered INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, action TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS archive_approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at REAL NOT NULL,
  text TEXT NOT NULL, status TEXT, used_at REAL
);
CREATE TABLE IF NOT EXISTS community_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id TEXT UNIQUE, channel TEXT, author TEXT, link TEXT,
  text TEXT, summary TEXT, severity TEXT, status TEXT, dup_of INTEGER, worker_id TEXT, folder TEXT,
  created REAL, acted REAL
);  -- status: queued | dispatched | attached | duplicate
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, ts REAL, guild TEXT, channel_id INTEGER, channel TEXT, author_id INTEGER, author TEXT,
  bot INTEGER DEFAULT 0, content TEXT, attachments TEXT
);  -- every Discord message the bot sees that is not the owner's and not its own (recall source 'discord')
CREATE INDEX IF NOT EXISTS ix_messages_ts ON messages(ts);
CREATE TABLE IF NOT EXISTS promises (
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, project TEXT, due_ts REAL, created REAL,
  source TEXT, status TEXT DEFAULT 'open', last_review REAL, nags INTEGER DEFAULT 0, done_ts REAL, note TEXT,
  worker_id TEXT, link_turns INTEGER, auto INTEGER DEFAULT 0, merged INTEGER DEFAULT 0, touched REAL
);  -- things the assistant told the owner it would do later; status: open | done | dropped | expired | merged
--   auto: captured from reply text (not the promise tool); worker_id/link_turns: the worker active when it
--   was made (resolved when that worker finishes); merged: duplicates folded in; touched: last made/merged
CREATE TABLE IF NOT EXISTS app_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, thread TEXT NOT NULL, kind TEXT NOT NULL, turn TEXT,
  data TEXT
);  -- the app's persisted events (app_hub.py); pruned after app.retention_days
CREATE INDEX IF NOT EXISTS ix_app_events_thread ON app_events(thread, id);
CREATE INDEX IF NOT EXISTS ix_app_events_ts ON app_events(ts);
CREATE INDEX IF NOT EXISTS ix_app_events_thread_ts ON app_events(thread, ts);   -- last_ts(_all), threads_with_events
CREATE INDEX IF NOT EXISTS ix_app_events_msg ON app_events(thread, kind, ts);   -- last_message (the thread list)
CREATE TABLE IF NOT EXISTS groups (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, snapshot TEXT NOT NULL, created REAL, updated REAL, archived REAL
);  -- guest groups (groups.py): the web app's snapshot (agents, rules, members, tokens, permissions); archived =
--   deleted by the owner (its room history is kept under thread group-archived:<id>:<ts>, hidden)
CREATE TABLE IF NOT EXISTS guests (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, snapshot TEXT NOT NULL, created REAL, updated REAL, archived REAL
);  -- the owner's guests (groups.py, docs/groups.md): the web app's snapshot (granted agents, addresses, tokens,
--   permissions, rules); archived = removed by the owner. The old `groups` table only feeds the rooms migration.
CREATE TABLE IF NOT EXISTS group_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, project TEXT NOT NULL, worker_id TEXT,
  event_id INTEGER, actor TEXT, origin TEXT, text TEXT, attachments TEXT, permissions TEXT, grants TEXT,
  worker_turn INTEGER, status TEXT NOT NULL, created REAL, updated REAL
);  -- a guest's message relayed to an agent and the worker turn that answers it (group_id = the guest id).
--   status: queued | approval | running | done | failed | cancelled; origin: guest:<id>@<project> |
--   guest_agent:<id>@<project>; grants: approved actions for this turn (turn-policy)
CREATE INDEX IF NOT EXISTS ix_group_turns_status ON group_turns(status, worker_id);
"""

_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None, timeout=10)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        # This connection lives on the asyncio thread: a commit that waits on fsync freezes Discord handling (no
        # receipt reactions, no typing) whenever the disk is busy. WAL + NORMAL syncs only at checkpoints (a crash
        # can lose the last commits, never corrupt the DB).
        _conn.execute("PRAGMA synchronous=NORMAL")
        # ...and the checkpoints themselves (the fsync) never run on it either: WAL auto-checkpoint is off here and a
        # background thread checkpoints on its own connection (live 12-27: two >10 s freezes inside db calls on the
        # event loop, worker _save_pos and the control state)
        _conn.execute("PRAGMA wal_autocheckpoint=0")
        _start_checkpointer()
        _migrate(_conn)
        _conn.executescript(SCHEMA)
        _add_columns(_conn)
    return _conn


CHECKPOINT_S = 20.0
_ckpt: dict = {"thread": None, "runs": 0, "last": None}


def checkpoint_once(path=None) -> tuple | None:
    """One PASSIVE checkpoint on a separate connection (never waits for readers or writers) -> (busy, log, done)."""
    try:
        c = sqlite3.connect(str(path or config.DB_PATH), timeout=1, isolation_level=None)
        try:
            r = c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        finally:
            c.close()
        _ckpt["runs"] += 1
        _ckpt["last"] = tuple(r) if r else None
        return _ckpt["last"]
    except sqlite3.Error as e:
        logging.getLogger("aetheris.db").debug("checkpoint skipped: %s", e)
        return None


def _start_checkpointer() -> None:
    if _ckpt["thread"] is not None or os.environ.get("AETHERIS_DB_NO_CHECKPOINTER"):
        return

    def loop():
        while True:
            time.sleep(CHECKPOINT_S)
            checkpoint_once()
    t = threading.Thread(target=loop, name="aetheris-db-checkpoint", daemon=True)
    _ckpt["thread"] = t
    t.start()


def _migrate(c: sqlite3.Connection, renames: dict | None = None) -> None:
    """Renames from older installs (config storage.legacy_renames: {tables: {old: new}, kv_prefixes: {old: new}})."""
    renames = renames if renames is not None else (config.get("storage.legacy_renames") or {})
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for old, new in (renames.get("tables") or {}).items():
        if old in names and new not in names:
            c.execute(f'ALTER TABLE "{old}" RENAME TO "{new}"')
    if "kv" in names:
        for old, new in (renames.get("kv_prefixes") or {}).items():
            for (k,) in c.execute("SELECT k FROM kv WHERE substr(k, 1, ?) = ?", (len(old), old)).fetchall():
                c.execute("UPDATE OR IGNORE kv SET k=? WHERE k=?", (new + k[len(old):], k))


# columns added after a table first shipped: (table, column, type). CREATE TABLE IF NOT EXISTS never adds them.
ADDED_COLUMNS = [
    ("promises", "worker_id", "TEXT"), ("promises", "link_turns", "INTEGER"),
    ("promises", "auto", "INTEGER DEFAULT 0"), ("promises", "merged", "INTEGER DEFAULT 0"),
    ("promises", "touched", "REAL"), ("questions", "answered_by", "TEXT"),
    ("questions", "by_guest", "INTEGER DEFAULT 0"), ("questions", "group_id", "TEXT"),
    ("questions", "action", "TEXT"), ("questions", "group_turn", "INTEGER"),
    ("workers", "steps", "INTEGER DEFAULT 0"), ("workers", "last_activity", "REAL"), ("workers", "last_step", "TEXT"),
]


def _add_columns(c: sqlite3.Connection) -> None:
    for table, col, typ in ADDED_COLUMNS:
        have = {r[1] for r in c.execute(f'PRAGMA table_info("{table}")')}
        if col not in have:
            c.execute(f'ALTER TABLE "{table}" ADD COLUMN {col} {typ}')


# The one connection is shared with worker threads (asyncio.to_thread callers, the voice warm-up): a statement
# and its fetch must not interleave with another thread's, or a read returns a torn row (kv v=NULL, seen in tests)
_LOCK = threading.RLock()


SLOW_S = 1.0   # a db call slower than this is logged (lock wait vs. execution), to find any stall


def _slow(t0: float, t1: float, sql: str) -> None:
    t2 = time.monotonic()
    if t2 - t0 > SLOW_S:
        logging.getLogger("aetheris.db").warning("slow db call: %.2fs (lock wait %.2fs, execute %.2fs, thread %s): %s",
                                                 t2 - t0, t1 - t0, t2 - t1, threading.current_thread().name,
                                                 " ".join(sql.split())[:120])


def q(sql: str, *args) -> list[sqlite3.Row]:
    t0 = time.monotonic()
    with _LOCK:
        t1 = time.monotonic()
        out = conn().execute(sql, args).fetchall()
    _slow(t0, t1, sql)
    return out


def one(sql: str, *args) -> sqlite3.Row | None:
    t0 = time.monotonic()
    with _LOCK:
        t1 = time.monotonic()
        out = conn().execute(sql, args).fetchone()
    _slow(t0, t1, sql)
    return out


KV_VERSION = [0]   # bumped by every write to kv in this process: in-process kv caches (threads.aliases) check it


def ex(sql: str, *args) -> int:
    if " kv" in sql:
        KV_VERSION[0] += 1
    t0 = time.monotonic()
    with _LOCK:
        t1 = time.monotonic()
        out = conn().execute(sql, args).lastrowid
    _slow(t0, t1, sql)
    return out


def gen() -> tuple:
    """This process's write generation: changes whenever this connection wrote a row (sqlite total_changes). Read
    caches keyed on it stay exact for our own writes (the brain is the only writer of what they cache)."""
    c = conn()
    return (c, c.total_changes)   # the connection itself (not id(): a new one can reuse a freed id)


def kv_get(k: str, default=None):
    r = one("SELECT v FROM kv WHERE k=?", k)
    return json.loads(r["v"]) if r else default


def kv_set(k: str, v) -> None:
    # (threads.aliases() is invalidated by KV_VERSION, bumped in ex())
    ex("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, json.dumps(v))


def audit(actor: str, action: str, detail: str = "") -> None:
    ex("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)", time.time(), actor, action, detail[:4000])
