"""Background jobs: long run_shell / ssh / pass_run calls must never leave the owner waiting in silence.

A long call (timeout_seconds > LONG_TIMEOUT) runs inline for up to INLINE_S seconds; if it is still going it is
detached into this registry and the tool returns a job id at once, so the brain can reply right away. When the job
finishes, the owner gets a message (the conversation's thread if it came from one, else routed by availability).
Jobs live in-process (asyncio tasks) and are mirrored to SQLite; a Aetheris restart marks running ones 'lost'.
"""
import asyncio
import logging
import secrets
import time
from typing import Awaitable, Callable

from . import config, db

log = logging.getLogger("aetheris.jobs")

LONG_TIMEOUT = 5    # calls with a timeout above this are eligible for the background
# inline seconds before detaching: tools.background_after_s (the chat never waits on a long call)
INLINE_S = float(config.get("tools.background_after_s") or config.get("behaviour.background_inline_seconds") or 5)

_tasks: dict[str, asyncio.Task] = {}
_notifier: Callable[[dict], Awaitable[None]] | None = None


def _ensure_table():
    db.conn().executescript("""
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, kind TEXT, label TEXT, conv_key TEXT, status TEXT, output TEXT,
  created REAL, finished REAL, notify INTEGER DEFAULT 1
);""")


def set_notifier(fn: Callable[[dict], Awaitable[None]] | None) -> None:
    global _notifier
    _notifier = fn


def recover() -> None:
    """At startup: anything still 'running' belonged to a previous process and is gone."""
    _ensure_table()
    db.ex("UPDATE jobs SET status='lost', finished=?, output=COALESCE(output,'')||'(Aetheris restarted while this ran)' "
          "WHERE status='running'", time.time())


def get(jid: str):
    _ensure_table()
    return db.one("SELECT * FROM jobs WHERE id=?", jid)


def recent(limit: int = 10) -> list:
    _ensure_table()
    return db.q("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", limit)


def line(r) -> str:
    age = (r["finished"] or time.time()) - r["created"]
    return f"{r['id']} [{r['status']}] {r['kind']}: {r['label'][:90]} ({int(age)}s)"


def context_lines() -> list[str]:
    """Running jobs plus those finished in the last hour, for the brain's <context>."""
    _ensure_table()
    rows = db.q("SELECT * FROM jobs WHERE status='running' OR finished > ? ORDER BY created DESC LIMIT 8",
                time.time() - 3600)
    return [line(r) for r in rows]


def _status_of(out: str) -> str:
    if out.startswith("ERROR"):
        return "failed"
    if out.startswith("(timed out"):
        return "timeout"
    first = out.split("\n", 1)[0]
    if first.startswith("exit "):
        return "done" if first.split()[1] == "0" else "failed"
    return "done"


async def run(kind: str, label: str, coro: Awaitable[str], conv_key: str, timeout: int,
              background: bool | None, notify: bool = True) -> str:
    """Run a tool coroutine; short calls stay synchronous, long ones detach to a job after INLINE_S seconds.

    background: True = detach immediately; False = always wait; None = auto (detach if timeout > LONG_TIMEOUT
    and it is still running after INLINE_S seconds).
    """
    task = asyncio.ensure_future(coro)
    if background is False or (background is None and timeout <= LONG_TIMEOUT):
        return await task
    if background is None:
        try:
            done, _ = await asyncio.wait({task}, timeout=INLINE_S)
        except asyncio.CancelledError:
            task.cancel()      # the caller was cancelled (Stop) while waiting inline: the call dies with it
            raise
        if done:
            return task.result()
    _ensure_table()
    jid = "j" + secrets.token_hex(3)
    db.ex("INSERT INTO jobs(id,kind,label,conv_key,status,output,created,notify) VALUES(?,?,?,?,?,?,?,?)",
          jid, kind, label[:500], conv_key, "running", "", time.time(), 1 if notify else 0)
    db.audit("aetheris", "job:start", f"{jid} {kind}: {label[:300]}")
    _tasks[jid] = task
    task.add_done_callback(lambda t: asyncio.ensure_future(_finish(jid, t)))
    return (f"BACKGROUND JOB {jid} started ({kind}: {label[:120]}); still running after "
            f"{0 if background else INLINE_S}s, timeout {timeout}s. Reply now; check it with job_status. "
            + ("The owner will be told automatically when it finishes." if notify else ""))


def adopt(kind: str, label: str, task: asyncio.Task, conv_key: str, notify: bool = True,
          after: float | None = None) -> str:
    """A tool call that is already running goes on as a background job. -> the tool result to return now."""
    after = INLINE_S if after is None else after
    _ensure_table()
    jid = "j" + secrets.token_hex(3)
    db.ex("INSERT INTO jobs(id,kind,label,conv_key,status,output,created,notify) VALUES(?,?,?,?,?,?,?,?)",
          jid, kind, label[:500], conv_key, "running", "", time.time(), 1 if notify else 0)
    db.audit("aetheris", "job:start", f"{jid} {kind}: {label[:300]} (moved to the background after {after:g}s)")
    _tasks[jid] = task
    task.add_done_callback(lambda t: asyncio.ensure_future(_finish(jid, t)))
    return (f"BACKGROUND JOB {jid}: {kind} is still running after {after:g}s, so it continues in the background. "
            "Reply now (don't wait for it); check it with job_status. "
            + ("The owner will be told automatically when it finishes." if notify else ""))


async def _finish(jid: str, t: asyncio.Task) -> None:
    _tasks.pop(jid, None)
    if t.cancelled():
        out, status = "(cancelled)", "cancelled"
    elif t.exception():
        e = t.exception()
        out, status = f"ERROR: {type(e).__name__}: {e}", "failed"
    else:
        out = t.result() or ""
        status = _status_of(out)
    db.ex("UPDATE jobs SET status=?, output=?, finished=? WHERE id=? AND status='running'",
          status, out[:20000], time.time(), jid)
    db.audit("aetheris", f"job:{status}", jid)
    r = get(jid)
    if r and r["notify"] and _notifier and status != "cancelled":
        try:
            await _notifier(dict(r))
        except Exception:
            log.exception("job notify failed")


def summary(r) -> str:
    out = (r["output"] or "").strip()
    tail = out if len(out) <= 700 else "…" + out[-700:]
    return f"Background job {r['id']} {r['status']} after {int((r['finished'] or time.time()) - r['created'])}s " \
           f"({r['kind']}: {r['label'][:120]})\n```\n{tail or '(no output)'}\n```"


def cancel(jid: str) -> bool:
    t = _tasks.get(jid)
    if not t:
        return False
    t.cancel()
    return True


def cancel_conv(conv_key: str) -> list:
    """Stop (Brain.kill_turn): cancel every running job a conversation's brain started. -> the cancelled tasks"""
    out = []
    for jid, t in list(_tasks.items()):
        if t.done():
            continue
        try:
            r = db.one("SELECT conv_key FROM jobs WHERE id=?", jid)
        except Exception:
            r = None
        if r and r["conv_key"] == conv_key:
            t.cancel()
            out.append(t)
    return out


def status_text(jid: str | None, action: str = "status") -> str:
    if not jid:
        rows = recent(12)
        return "\n".join(line(r) for r in rows) or "(no jobs)"
    if action == "cancel":
        if not cancel(jid):
            return f"ERROR: {jid} is not running"
        return f"{jid} cancelled (the remote process may need its own cleanup)"
    r = get(jid)
    if not r:
        return f"ERROR: no job {jid}"
    out = r["output"] or ("(still running, no output yet; output arrives when it finishes)"
                          if r["status"] == "running" else "(no output)")
    if len(out) > 8000:
        out = out[:3000] + "\n…[truncated]…\n" + out[-4500:]
    return line(r) + "\n" + out
