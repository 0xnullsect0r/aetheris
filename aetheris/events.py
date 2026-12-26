"""Plain-language events to the owner as they happen: an agent exited unexpectedly, a link dropped and was
re-attached, a host failed over or back, agents found stalled or cut off by a restart (stall_report). Batched (events.batch_seconds) into one notice in the app's activity feed (never a chat message), capped per hour,
held while the owner is waiting for a reply (their messages come first), and still sent while on hold
(hold.allow_events): those are exactly the things the owner wants to see.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from . import config, db

log = logging.getLogger("aetheris.events")

_buf: list[dict] = []
_task: asyncio.Task | None = None
_sent: list[float] = []

RC_WHY = {255: "its connection to the worker host dropped (ssh)", -9: "it was killed (SIGKILL; out of memory?)",
          137: "it was killed (SIGKILL; out of memory?)", 1: "Claude Code stopped with an error",
          127: "Claude Code could not be started", 3: "its repo is not on this host", 134: "it crashed (abort)",
          139: "it crashed (segfault)", -11: "it crashed (segfault)", -6: "it crashed (abort)"}


def enabled() -> bool:
    return bool(config.get("events.enabled", True))


def why_of(rc, err: str = "") -> str:
    why = RC_WHY.get(rc) if rc is not None else None
    last = ""
    for line in reversed((err or "").strip().splitlines()):
        line = line.strip()
        if line and not line.startswith("aetheris-reap"):
            last = line
            break
    if re.search(r"usage limit|rate.?limit|\b429\b", err or "", re.I):
        why = "it hit the Claude usage limit"
    elif re.search(r"Connection (closed|reset|timed out)|Broken pipe|kex_exchange|No route to host", err or "", re.I):
        why = "its connection to the worker host dropped"
    elif re.search(r"out of memory|\boom\b|oom-kill", err or "", re.I):
        why = "it ran out of memory"
    why = why or f"it exited with code {rc}"
    if last and rc not in (255,) and len(last) < 200 and not why.startswith("its connection"):
        why += f" ({last[:160]})"
    return why


def worker_exited(w, rc, err: str, was_busy: bool) -> None:
    """From Worker._read_loop: tell the owner when an agent ends unexpectedly (not a stop, suspend or normal end)."""
    if rc in (0, -15, 143, None) or getattr(w, "_ending", False) or w.status == "stopped":
        return
    from . import hold, threads
    name = threads.title(w.project) if hasattr(threads, "title") else w.project
    doing = []
    if hold.active():
        doing.append("nothing restarts while you have Aetheris on hold")
    elif was_busy:
        doing.append("the audit will resume it where it stopped")
    else:
        doing.append("it resumes on your next message to it")
    post("exit", w, f"{name}'s agent ({w.id}) {'stopped mid-task' if was_busy else 'exited'}: {why_of(rc, err)}; "
                    + "; ".join(doing) + ".", key=w.id)


def post(kind: str, w=None, text: str = "", key: str | None = None, urgency: str = "normal") -> None:
    """Queue one event line. w: the worker it is about (its project is named if text doesn't). urgency: the batch
    goes out at the highest urgency it contains (normal | urgent)."""
    if not enabled() or not text:
        return
    from . import hold
    if not hold.allow_events() and hold.active():
        db.audit("aetheris", f"owner_event_held:{kind}", text[:400])
        return
    if w is not None and kind != "exit":
        from . import threads
        text = f"{threads.title(w.project)}'s agent ({w.id}): {text}"
    db.audit("aetheris", f"owner_event:{kind}", text[:400])
    k = key or text
    for e in _buf:
        if e["key"] == k:
            e["text"], e["n"] = text, e["n"] + 1
            if urgency == "urgent":
                e["urgency"] = "urgent"
            break
    else:
        _buf.append({"kind": kind, "text": text, "key": k, "n": 1, "ts": time.time(), "urgency": urgency})
    _schedule()


def stall_report(text: str) -> None:
    """The stall detector's tick report (aetheris.stall.report_owner): every stalled or cut-off agent of one tick,
    by thread name, cause and what was done, as one event (one key per tick: a later tick never merges into it)."""
    post("stall", None, text, key=f"stall:{int(time.time())}")


def host(text: str, urgency: str = "normal") -> None:
    post("host", None, text, key="host:" + text[:60], urgency=urgency)


def _schedule() -> None:
    global _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _task is None or _task.done():
        _task = loop.create_task(_flush_later())


def owner_waiting() -> bool:
    try:
        from . import inbox
        return inbox.owner_waiting()
    except Exception:
        return False


async def _flush_later() -> None:
    await asyncio.sleep(float(config.get("events.batch_seconds") or 45))
    waited = 0
    while owner_waiting() and waited < 300:   # the owner's own reply goes first
        await asyncio.sleep(5)
        waited += 5
    flush()


def flush() -> str:
    global _buf, _sent
    if not _buf:
        return ""
    now = time.time()
    _sent = [t for t in _sent if now - t < 3600]
    if len(_sent) >= int(config.get("events.max_per_hour") or 12):
        _schedule_retry()
        return ""
    batch, _buf = _buf, []
    lines = [e["text"] + (f" (x{e['n']})" if e["n"] > 1 else "") for e in batch]
    if len(lines) > 8:
        lines = lines[:6] + [f"…and {len(lines) - 6} more (the full list is in the audit log)"]
    text = lines[0] if len(lines) == 1 else "What just happened:\n" + "\n".join(f"• {x}" for x in lines)
    from . import hygiene
    urgency = "urgent" if any(e.get("urgency") == "urgent" for e in batch) else "normal"
    # system notices (exited, re-attached, stuck, failed over): the app's activity feed, never a chat message
    hygiene.activity(text, "warn" if urgency == "urgent" else "info", urgency, kind="events")
    _sent.append(now)
    return text


def _schedule_retry() -> None:
    async def later():
        await asyncio.sleep(600)
        flush()
    try:
        asyncio.get_running_loop().create_task(later())
    except RuntimeError:
        pass
