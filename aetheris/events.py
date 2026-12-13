"""Activity event bus for the Aetheris app (and anything else that wants a live view).

Every brain turn and every worker session publishes what it does: the owner's message, the turn starting, the
model's text and thinking, each tool call with its full input, each tool result, the turn summary ("Thought for
N s, ran X tool calls and Y bash scripts"), and the worker equivalents. Events are persisted (app_events, a
bounded ring) so a client can page history and resume a stream after a disconnect, and fanned out to live
subscribers (the SSE endpoint in app_api).

Scopes: "main" is the owner's conversation with Aetheris; a project key (threads.canonical) is that project's
thread. publish() never raises and never blocks the caller.
"""
import asyncio
import json
import logging
import time

from . import db

log = logging.getLogger("aetheris.events")

KEEP = 20000            # events kept in the ring
SUMMARY_MAX = 600       # text kept in the list view; the full payload is fetched on tap (/app/events/{id})
_subs: set[asyncio.Queue] = set()

SCHEMA = """CREATE TABLE IF NOT EXISTS app_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, scope TEXT NOT NULL,
  summary TEXT, data TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_events_scope ON app_events(scope, id);"""
_ready = False


def _ensure():
    global _ready
    if not _ready:
        db.conn().executescript(SCHEMA)
        _ready = True


def scope_for_key(key: str) -> str:
    """Brain conversation key -> event scope: 'main', or the project of a project thread."""
    if key == "main" or not key:
        return "main"
    if key.startswith("thread:"):
        from . import threads
        try:
            tid = int(key.split(":", 1)[1])
        except ValueError:
            return key
        m = {int(v): k for k, v in (db.kv_get("project_threads", {}) or {}).items() if v}
        if tid in m:
            return m[tid]
        r = db.one("SELECT project FROM workers WHERE thread_id=? ORDER BY created DESC LIMIT 1", tid)
        return threads.canonical(r["project"]) if r else key
    return key


def publish(kind: str, scope: str, summary: str = "", **data) -> int | None:
    """Record and broadcast one event. -> its id (None if it could not be stored)."""
    try:
        _ensure()
        summary = " ".join((summary or "").split())[:SUMMARY_MAX]
        payload = json.dumps(data, default=str)
        eid = db.ex("INSERT INTO app_events(ts,kind,scope,summary,data) VALUES(?,?,?,?,?)",
                    time.time(), kind, scope or "main", summary, payload)
        if eid and eid % 500 == 0:
            db.ex("DELETE FROM app_events WHERE id <= ?", eid - KEEP)
        ev = {"id": eid, "ts": time.time(), "kind": kind, "scope": scope or "main", "summary": summary}
        for q in list(_subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass   # a slow client re-syncs from the store with its last id
        return eid
    except Exception:
        log.debug("event publish failed", exc_info=True)
        return None


def subscribe(maxsize: int = 1000) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
    _subs.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subs.discard(q)


def since(after_id: int = 0, scope: str | None = None, limit: int = 200) -> list[dict]:
    """Events after an id (oldest first): stream resume and incremental sync."""
    _ensure()
    q = "SELECT id, ts, kind, scope, summary FROM app_events WHERE id > ?" + (" AND scope=?" if scope else "")
    args = [after_id] + ([scope] if scope else [])
    return [dict(r) for r in db.q(q + " ORDER BY id LIMIT ?", *args, max(1, min(limit, 1000)))]


def page(scope: str, before_id: int | None = None, limit: int = 100) -> list[dict]:
    """A scope's history, newest page first (returned oldest first within the page)."""
    _ensure()
    q = "SELECT id, ts, kind, scope, summary FROM app_events WHERE scope=?" + (" AND id < ?" if before_id else "")
    args = [scope] + ([before_id] if before_id else [])
    rows = [dict(r) for r in db.q(q + " ORDER BY id DESC LIMIT ?", *args, max(1, min(limit, 500)))]
    return list(reversed(rows))


def get(eid: int) -> dict | None:
    """One event with its full payload (the tool call's full input / output, shown only on tap)."""
    _ensure()
    r = db.one("SELECT * FROM app_events WHERE id=?", eid)
    if not r:
        return None
    d = dict(r)
    try:
        d["data"] = json.loads(d["data"] or "{}")
    except ValueError:
        pass
    return d


def turn_summary(seconds: float, tool_calls: int, bash: int) -> str:
    """'Thought for 12 s, ran 3 tool calls and 1 bash script' (the collapsed line under a reply)."""
    parts = [f"Thought for {int(round(seconds))} s"]
    if tool_calls or bash:
        tc = f"{tool_calls} tool call" + ("s" if tool_calls != 1 else "")
        bs = f"{bash} bash script" + ("s" if bash != 1 else "")
        parts.append("ran " + " and ".join(x for x, n in ((tc, tool_calls), (bs, bash)) if n))
    return ", ".join(parts)
