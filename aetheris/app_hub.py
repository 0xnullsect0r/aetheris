"""The app's event hub (docs: the aetheris-app repo's docs/protocol.md).

Everything the app shows is an event in a thread: `main` (the main conversation) or `project:<project>` (one
project: its worker and, when addressed, the brain). `emit()` stores persisted events in `app_events` (SQLite, on
the asyncio thread like every other write: keep events small) and hands every event to the live subscribers (the
SSE streams). A slow subscriber is dropped, never waited on. Live-only kinds (deltas) are never stored.

The hub is off (emit is a no-op, nothing is stored) unless the app is configured (AETHERIS_APP_TOKEN), so an
installation without the app behaves exactly as before. emit() never raises: the app must never break a turn.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import re
import time

from . import config, db

log = logging.getLogger("aetheris.app")

MAX_STR = 64 * 1024          # strings in tool inputs/outputs are cut here
REPLAY_MAX = 2000            # SSE replay: more than this since the client's id = one `reset` instead
SUB_QUEUE = 2000             # events buffered per subscriber before it is dropped as too slow
PRUNE_EVERY = 3600           # seconds between retention prunes
LIVE_KINDS = frozenset({"thinking_delta", "text_delta", "threads_changed"})

# ---- internal turns never render as chat (the owner had to dig through them, 2026-12-26) ----
# What the brain is fed by itself (worker-event briefs, proactive ticks, background-job reports, the other lane's
# notes, background turns' activity) is stored with kind "internal:<kind>" and left out of every read and the live
# stream. Reversible: strip the prefix to show them again.
INTERNAL_PREFIX = "internal:"
INTERNAL_RX = re.compile(r"^\s*(?:\(system:|<other-lane>|[-•*\s]*background job finished:|Background job j\w+ done)",
                         re.I)
_VISIBLE = f"kind NOT LIKE '{INTERNAL_PREFIX}%'"


def is_internal(kind: str, data: dict | None) -> bool:
    """An injected/system input or a background turn's activity, by its markers."""
    d = data or {}
    if kind.startswith(INTERNAL_PREFIX):
        return True
    if d.get("internal"):
        return True
    if kind == "message" and d.get("role") == "system":
        return True
    if kind == "notice" and d.get("kind") == "background_turn":
        return True
    text = str(d.get("text") or "")
    if kind in ("message", "notice") and d.get("role") != "assistant" and INTERNAL_RX.search(text):
        return True
    if kind == "notice":   # e.g. "While you were away:\n• background job finished: ...": every item is internal
        items = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().endswith(":")]
        return bool(items) and all(INTERNAL_RX.search(ln) for ln in items)
    return False


HIDE_KV = "app_internal_hidden_v1"


def hide_internal_history(force: bool = False) -> int:
    """Once (kv flag; force = again): tag stored internal rows, and the turn events of background turns (a turn that
    starts within 3 s after an internal input and has no message or question of its own), as internal. One scan of
    the table, updates by id. -> rows tagged."""
    import bisect
    if not force and db.kv_get(HIDE_KV):
        return 0
    n = 0
    try:
        marks = []
        for r in db.q(f"SELECT id, kind, data FROM app_events WHERE {_VISIBLE} AND kind IN ('message', 'notice') "
                      "AND (data LIKE '%(system:%' OR data LIKE '%\"role\":\"system\"%' OR data LIKE "
                      "'%background_turn%' OR data LIKE '%<other-lane>%' OR data LIKE '%ackground job%')"):
            try:
                d = json.loads(r["data"] or "{}")
            except ValueError:
                continue
            if is_internal(r["kind"], d):
                marks.append(r["id"])
        db.conn().executemany(f"UPDATE app_events SET kind='{INTERNAL_PREFIX}' || kind WHERE id=?",
                              [(i,) for i in marks])
        n += len(marks)
        inputs: dict[str, list[float]] = {}
        for r in db.q(f"SELECT thread, ts FROM app_events WHERE kind LIKE '{INTERNAL_PREFIX}%' ORDER BY ts"):
            inputs.setdefault(r["thread"], []).append(r["ts"])
        turns: dict[tuple, dict] = {}
        for r in db.q(f"SELECT id, ts, thread, kind, turn FROM app_events WHERE turn IS NOT NULL AND {_VISIBLE}"):
            t = turns.setdefault((r["thread"], r["turn"]), {"start": None, "said": False, "ids": []})
            t["ids"].append(r["id"])
            if r["kind"] == "turn_start":
                t["start"] = r["ts"]
            elif r["kind"] in ("message", "question"):
                t["said"] = True
        hide = []
        for (thread, _turn), t in turns.items():
            ts = inputs.get(thread)
            if t["start"] is None or t["said"] or not ts:
                continue
            i = bisect.bisect_right(ts, t["start"]) - 1
            if i >= 0 and t["start"] - ts[i] <= 3:
                hide += t["ids"]
        db.conn().executemany(f"UPDATE app_events SET kind='{INTERNAL_PREFIX}' || kind WHERE id=? AND {_VISIBLE}",
                              [(i,) for i in hide])
        n += len(hide)
        db.kv_set(HIDE_KV, time.time())
        log.info("app history: %d internal rows hidden (%d inputs, %d background-turn events)", n, len(marks),
                 len(hide))
    except Exception:
        log.exception("hiding internal app history failed")
    return n
CUT_MARK = "\n…[cut]"

# Who wrote the input that is about to reach a brain turn or a worker: "discord", "voice", "app" (already echoed
# by the app handler, so not echoed again), "silent" (a re-send: never echoed), or "" (Aetheris itself / the
# system). Set narrowly around the call with origin(); readers reset it so tasks they spawn don't inherit it.
ORIGIN: contextvars.ContextVar[str] = contextvars.ContextVar("aetheris_app_origin", default="")


@contextlib.contextmanager
def origin(name: str):
    tok = ORIGIN.set(name)
    try:
        yield
    finally:
        ORIGIN.reset(tok)


def take_origin() -> str:
    """The current origin, cleared for everything the caller runs from here on (the caller's own `with origin()`
    restores the outer value when it exits)."""
    o = ORIGIN.get()
    if o:
        ORIGIN.set("")
    return o


def cut(v, limit: int = MAX_STR):
    """Copy of v with every string longer than limit cut. -> (value, truncated?)."""
    hit = [False]

    def walk(x):
        if isinstance(x, str):
            if len(x) > limit:
                hit[0] = True
                return x[:limit] + CUT_MARK
            return x
        if isinstance(x, dict):
            return {str(k): walk(val) for k, val in x.items()}
        if isinstance(x, (list, tuple)):
            return [walk(i) for i in x]
        if x is None or isinstance(x, (int, float, bool)):
            return x
        return walk(str(x))
    out = walk(v)
    return out, hit[0]


def project_thread(project: str) -> str:
    from . import threads
    return "project:" + threads.canonical(project)


def thread_for_key(key: str) -> str | None:
    """The app thread of a brain conversation key: main -> main; thread:<discord id> -> its project's thread;
    project:<p> (app-originated project turns) -> itself; anything else (channels) -> None."""
    if key == "main":
        return "main"
    if key.startswith("project:"):
        return project_thread(key.split(":", 1)[1])
    if key.startswith("thread:"):
        from . import threads
        try:
            p = threads.project_of_thread(int(key.split(":", 1)[1]))
        except (ValueError, TypeError):
            return None
        return project_thread(p) if p else None
    return None


class Subscriber:
    def __init__(self, maxsize: int = SUB_QUEUE):
        self.q: asyncio.Queue = asyncio.Queue(maxsize)
        self.dropped = False

    async def get(self, timeout: float):
        """Next event, or None on timeout / when dropped."""
        if self.dropped:
            return None
        try:
            return await asyncio.wait_for(self.q.get(), timeout)
        except asyncio.TimeoutError:
            return None


class Hub:
    def __init__(self):
        self.subs: set[Subscriber] = set()
        self._pruned = 0.0
        self.force = False   # tests: on without a token

    def enabled(self) -> bool:
        return bool(self.force or config.APP_TOKEN)

    # ---------- write ----------
    def emit(self, thread: str | None, kind: str, data: dict | None = None, turn: str | None = None,
             persist: bool | None = None) -> dict | None:
        """Store (unless live-only) and publish one event. Returns the event (with `id` when stored) or None.
        Never raises."""
        if not thread or not self.enabled():
            return None
        try:
            persist = kind not in LIVE_KINDS if persist is None else persist
            payload, _ = cut(data or {})
            guest_view = persist and thread.startswith("project:") and kind in ("message", "notice")
            if guest_view:
                from . import groups
                groups.annotate(thread, kind, payload)   # guest-turn tag, addresses a message names (pings)
            if is_internal(kind, payload):
                if persist:   # kept for the record, never shown or streamed
                    db.ex("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)", time.time(), thread,
                          INTERNAL_PREFIX + kind, turn, json.dumps(payload, separators=(",", ":")))
                return None
            ev: dict = {"ts": time.time(), "thread": thread, "kind": kind}
            if turn:
                ev["turn"] = turn
            ev["data"] = payload
            if persist:
                eid = db.ex("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)", ev["ts"], thread,
                            kind, turn, json.dumps(payload, separators=(",", ":")))
                ev = {"id": eid, **ev}
                self._maybe_prune()
            self.publish(ev)
            if kind == "message" and payload.get("role") not in ("user", "system") and not thread.startswith("group:"):
                log_delivery(thread, payload, ev.get("id"))
            if guest_view:
                try:
                    from . import groups
                    groups.after_emit(thread, ev)   # a ping: notify the person, wake their AI (docs/groups.md)
                except Exception:
                    log.exception("guest ping from %s failed", thread)
            return ev
        except Exception:
            log.exception("app event %s/%s failed", thread, kind)
            return None

    def publish(self, ev: dict) -> None:
        for s in list(self.subs):
            try:
                s.q.put_nowait(ev)
            except asyncio.QueueFull:
                self.drop(s)

    def drop(self, s: Subscriber) -> None:
        """A subscriber that can't keep up is cut off (its client reconnects and replays from its last id)."""
        s.dropped = True
        self.subs.discard(s)
        while not s.q.empty():
            s.q.get_nowait()
        s.q.put_nowait(None)   # wake the reader
        log.warning("app stream subscriber dropped (too slow)")

    def subscribe(self) -> Subscriber:
        s = Subscriber()
        self.subs.add(s)
        return s

    def unsubscribe(self, s: Subscriber) -> None:
        self.subs.discard(s)

    # ---------- retention ----------
    def _maybe_prune(self) -> None:
        if time.time() - self._pruned > PRUNE_EVERY:
            self._pruned = time.time()
            try:   # off the event loop: the reference scan reads the whole table (1 s on the live DB, 12-27)
                asyncio.get_running_loop().run_in_executor(None, self.prune)
            except RuntimeError:
                self.prune()

    def prune(self, days: float | None = None) -> int:
        days = float(config.get("app.retention_days") or 90) if days is None else days
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        before = db.one("SELECT COUNT(*) n FROM app_events WHERE ts < ?", cutoff)["n"]
        if before:
            db.ex("DELETE FROM app_events WHERE ts < ?", cutoff)
            log.info("app events: pruned %d older than %s days", before, days)
        try:   # images only pruned events referred to go too (an image still shown somewhere stays)
            from . import attachments
            import sqlite3
            ro = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=10)   # never the shared lock
            try:
                refs = {m for (d,) in ro.execute("SELECT data FROM app_events WHERE data LIKE '%att_%'")
                        for m in re.findall(r"att_[0-9a-f]{16}", d or "")}
            finally:
                ro.close()
            gone = attachments.prune(cutoff, refs)
            if gone:
                log.info("attachments: pruned %d unreferenced older than %s days", gone, days)
        except Exception:
            log.exception("attachment pruning failed")
        return before

    # ---------- read ----------
    @staticmethod
    def row(r) -> dict:
        ev = {"id": r["id"], "ts": r["ts"], "thread": r["thread"], "kind": r["kind"]}
        if r["turn"]:
            ev["turn"] = r["turn"]
        ev["data"] = json.loads(r["data"] or "{}")
        return ev

    def page(self, thread: str, before: int | None = None, limit: int = 200) -> tuple[list[dict], bool]:
        """The `limit` newest events of a thread with id < before, oldest first, and whether there are more."""
        limit = max(1, min(int(limit), 500))
        if before:
            rows = db.q(f"SELECT * FROM app_events WHERE thread=? AND id<? AND {_VISIBLE} ORDER BY id DESC LIMIT ?",
                        thread, int(before), limit + 1)
        else:
            rows = db.q(f"SELECT * FROM app_events WHERE thread=? AND {_VISIBLE} ORDER BY id DESC LIMIT ?", thread,
                        limit + 1)
        more = len(rows) > limit
        return [self.row(r) for r in reversed(rows[:limit])], more

    def search(self, query: str, thread: str | None = None, limit: int = 20, scan: int = 2000) -> list[dict]:
        """Messages (the owner's, Aetheris's, the workers'; not background inputs) whose text contains `query`
        (case-insensitive), newest first, across all of history or one thread. SQL narrows by the query as stored
        (JSON-escaped, so non-ASCII matches too); Python then checks the decoded text. At most `scan` candidate
        rows are read."""
        q = (query or "").strip()
        if len(q) < 3:
            return []
        needle = json.dumps(q)[1:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql = "SELECT * FROM app_events WHERE kind='message' AND data LIKE ? ESCAPE '\\'"
        args: list = [f"%{needle}%"]
        if thread:
            sql += " AND thread=?"
            args.append(thread)
        rows = db.q(sql + " ORDER BY id DESC LIMIT ?", *args, int(scan))
        out, ql = [], q.lower()
        for r in rows:
            ev = self.row(r)
            d = ev["data"]
            if d.get("role") not in ("user", "assistant") or ql not in str(d.get("text") or "").lower():
                continue
            out.append(ev)
            if len(out) >= limit:
                break
        return out

    def since(self, since: int, limit: int = REPLAY_MAX) -> list[dict]:
        return [self.row(r) for r in db.q(f"SELECT * FROM app_events WHERE id>? AND {_VISIBLE} ORDER BY id LIMIT ?",
                                          int(since), limit)]

    def count_since(self, since: int) -> int:
        return db.one("SELECT COUNT(*) n FROM app_events WHERE id>?", int(since))["n"]

    def max_id(self) -> int:
        return db.one("SELECT COALESCE(MAX(id),0) m FROM app_events")["m"]

    def last_message(self, thread: str) -> dict | None:
        """The thread's newest message by time (ties by id): rows moved in later (the room migration) have new ids
        but their old times, so the highest id isn't the latest."""
        r = db.one("SELECT * FROM app_events WHERE thread=? AND kind='message' ORDER BY ts DESC, id DESC LIMIT 1",
                   thread)
        return self.row(r) if r else None

    def last_ts(self, thread: str) -> float:
        r = db.one("SELECT MAX(ts) ts FROM app_events WHERE thread=?", thread)
        return (r["ts"] or 0.0) if r else 0.0

    def last_ts_all(self) -> dict[str, float]:
        """{thread: its newest event time} for every thread, in one indexed pass (ix_app_events_thread_ts)."""
        return {r["thread"]: r["ts"] or 0.0 for r in db.q("SELECT thread, MAX(ts) ts FROM app_events GROUP BY thread")}

    def threads_with_events(self) -> list[str]:
        return [r["thread"] for r in db.q("SELECT DISTINCT thread FROM app_events")]


hub = Hub()


def log_delivery(thread: str, data: dict, event_id) -> None:
    """Every message that reaches the owner in the app is logged (audit 'delivered'): where, from whom, its event id
    and text, so 'did it reach the owner, when and where' is always answerable (the audit table)."""
    try:
        db.audit(str(data.get("source") or "aetheris")[:40], "delivered",
                 f"{thread} #{event_id if event_id is not None else '-'} [{data.get('urgency') or '-'}] {' '.join(str(data.get('text') or '').split())[:400]}")
    except Exception:
        log.debug("delivery log failed", exc_info=True)


def emit(thread, kind, data=None, turn=None, persist=None):
    return hub.emit(thread, kind, data, turn, persist)


def enabled() -> bool:
    return hub.enabled()


THREADS_CHANGED_DEBOUNCE_S = 1.0
_tc_pending: list = [None]


def threads_changed() -> None:
    """Tell clients to refetch the thread list, at most once per THREADS_CHANGED_DEBOUNCE_S (trailing): every
    worker state change used to make each connected client rebuild the whole list at once."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        hub.emit("main", "threads_changed", {}, persist=False)
        return
    p = _tc_pending[0]
    if p is not None and p[0] is loop and not p[0].is_closed() and not p[1].cancelled():
        return                                   # one is already scheduled on this loop

    def fire():
        _tc_pending[0] = None
        hub.emit("main", "threads_changed", {}, persist=False)
    _tc_pending[0] = (loop, loop.call_later(THREADS_CHANGED_DEBOUNCE_S, fire))
