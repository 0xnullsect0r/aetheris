"""The owner's messages come first (inbox.enabled).

Every owner message to the main conversation (app, Discord DM, typed voice transcripts) goes through here:
- an instant acknowledgement from code, before any model work (an app notice);
- if nothing is being written, it is answered at once; if Aetheris is busy with a background turn (worker events,
  the proactive loop), that turn is preempted (it runs again after the reply); if Aetheris is answering the
  owner already, the message is queued;
- everything queued is read TOGETHER and answered in ONE reply when the current reply ends — never one by one;
- read_now() (the app's "Read now" button) interrupts whatever is running and answers the queue immediately.
owner_waiting() tells the rest of the system to keep quiet (no question cards, event messages or reminders) while
the owner is waiting for that reply.
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import config, db

log = logging.getLogger("aetheris.inbox")


class Killed(Exception):
    """The owner pressed Stop: the running turn was hard-killed; nothing more is sent for it."""


class Preempted(Exception):
    """The turn was interrupted to answer the owner's messages first."""


_pending: dict[str, list[dict]] = {}
_drainers: dict[str, asyncio.Task] = {}
_owner_turn: dict[str, float] = {}     # key -> start of the owner batch turn in flight
_idle: dict[str, asyncio.Event] = {}


def enabled() -> bool:
    return bool(config.get("inbox.enabled", True))


def pending(key: str = "main") -> int:
    return len(_pending.get(key) or [])


def has_pending(key: str) -> bool:
    return bool(_pending.get(key))


def owner_waiting(key: str = "main") -> bool:
    """The owner wrote and hasn't had the reply yet."""
    return has_pending(key) or key in _owner_turn


def _event(key: str) -> asyncio.Event:
    ev = _idle.get(key)
    if ev is None:
        ev = _idle[key] = asyncio.Event()
        ev.set()
    return ev


def _update(key: str) -> None:
    ev = _event(key)
    if owner_waiting(key):
        ev.clear()
    else:
        ev.set()
    try:
        from . import app_hub
        if key == "main":
            app_hub.emit("main", "control", {"inbox": {"pending": pending(key), "busy": key in _owner_turn}},
                         persist=False)
    except Exception:
        pass


async def wait_idle(key: str, timeout: float | None = None) -> None:
    """Until the owner has their reply (nothing queued, no owner turn running)."""
    try:
        await asyncio.wait_for(_event(key).wait(), timeout)
    except asyncio.TimeoutError:
        pass


def _ack(key: str, brain, n_before: int) -> None:
    if not config.get("inbox.ack", True) or key != "main":
        return
    running = brain.turn_tasks.get(key) if hasattr(brain, "turn_tasks") else None
    if running and running.get("owner") and config.get("inbox.preempt_owner_turns", True):
        text = "Got it — reading this together with your earlier message now."
    elif running and running.get("owner"):
        text = (f"Got it — I'm still answering your earlier message; I'll read this together with "
                f"{'the others' if n_before else 'it'} right after (or press Read now).")
    elif running:
        text = "Got it — stopping what I was doing to answer you."
    else:
        text = "Got it — reading now."
    try:
        from . import app_hub
        app_hub.emit("main", "notice", {"text": text, "level": "info", "ack": True}, persist=False)
        # ... and in the status line, so it shows even if the live notice was missed
        app_hub.emit("main", "control", {"status": {"key": key, "text": text, "ack": True}}, persist=False)
        brain.__dict__.setdefault("_status_shown", set()).add(key)   # the turn watchdog replaces/clears it
    except Exception:
        pass
    db.audit("aetheris", "inbox_ack", f"{key}: {text[:120]} (queued {n_before + 1})")


async def submit(brain, key: str, text: str, where: str, on_progress=None, on_notice=None, auto_ack=False,
                 images=None) -> str:
    """Queue one owner message; returns the reply to send for it ('' when it was answered together with others
    and the reply went to the last of them)."""
    from . import app_stream
    thread = app_stream.brain_input(key, text, where)   # echo it in the app at once (this context's origin)
    fut = asyncio.get_running_loop().create_future()
    q = _pending.setdefault(key, [])
    n_before = len(q)
    q.append({"text": text, "where": where, "images": list(images or []), "fut": fut, "ts": time.time(),
              "on_progress": on_progress, "on_notice": on_notice, "auto_ack": auto_ack, "thread": thread})
    _ack(key, brain, n_before)
    if hasattr(brain, "yield_precompact") and brain.yield_precompact(key):
        db.audit("aetheris", "inbox_precompact_cut", f"{key}: compaction cut for the owner's message")
    running = brain.turn_tasks.get(key) if hasattr(brain, "turn_tasks") else None
    if running and not running.get("owner") and config.get("inbox.preempt_background", True):
        brain.preempt(key, "the owner wrote")
    elif running and running.get("owner") and config.get("inbox.preempt_owner_turns", False):
        brain.preempt(key, "the owner wrote again")
    _update(key)
    t = _drainers.get(key)
    if t is None or t.done():
        _drainers[key] = asyncio.get_running_loop().create_task(_drain(brain, key))
    return await fut


def drop(key: str = "main") -> int:
    """Stop: the queued (not yet read) owner messages are dropped; each one's caller sends nothing. -> count"""
    q, _pending[key] = _pending.get(key) or [], []
    for b in q:
        if not b["fut"].done():
            b["fut"].set_result("")
    if q:
        db.audit("owner", "inbox_dropped", f"{key}: {len(q)} queued message(s) dropped by Stop")
    _update(key)
    return len(q)


def read_now(brain, key: str = "main") -> str:
    """The app's Read now: interrupt whatever runs and answer every queued message at once."""
    n = pending(key)
    running = brain.turn_tasks.get(key) if hasattr(brain, "turn_tasks") else None
    if running:
        brain.preempt(key, "Read now pressed")
    db.audit("owner", "read_now", f"{key}: {n} queued, interrupted={'yes' if running else 'no'}")
    if not n and not running:
        return "Nothing is waiting: there are no unread messages."
    return (f"Reading your {n} waiting message{'s' if n != 1 else ''} now" if n else "Interrupted the current reply") + \
        (" (the current work was interrupted; it continues after)." if running else ".")


def combine(batch: list[dict]) -> tuple[str, str, list[str]]:
    """One prompt for several messages: all of them, in order, with the instruction to answer in one reply."""
    if len(batch) == 1:
        b = batch[0]
        return b["text"], b["where"], b["images"]
    owner = config.OWNER
    lines = [f"[{time.strftime('%H:%M', time.localtime(b['ts']))}] {b['text']}" for b in batch]
    text = (f"{owner} sent {len(batch)} messages (read them all, then answer ALL of them in ONE reply, most "
            f"important first; never one reply per message):\n" + "\n".join(lines))
    images = [i for b in batch for i in b["images"]]
    return text, batch[-1]["where"], images


async def _drain(brain, key: str) -> None:
    carry: list[dict] = []
    try:
        while _pending.get(key) or carry:
            batch, _pending[key] = carry + (_pending.get(key) or []), []
            carry = []
            text, where, images = combine(batch)
            last = batch[-1]
            _owner_turn[key] = time.time()
            _update(key)
            try:
                reply = await brain.handle(key, text, where, last["on_progress"], last["on_notice"], last["auto_ack"],
                                           images or None, _app_thread=last["thread"], _owner_batch=True)
            except Killed:
                for b in batch:            # Stop: the batch is dropped, nothing is sent for it
                    if not b["fut"].done():
                        b["fut"].set_result("")
                db.audit("owner", "inbox_killed", f"{key}: {len(batch)} message(s) dropped by Stop")
                continue
            except Preempted:
                carry = batch            # read again, together with whatever came in
                db.audit("aetheris", "inbox_preempted", f"{key}: {len(batch)} message(s) re-read with the new ones")
                continue
            except Exception as e:
                for b in batch:
                    if not b["fut"].done():
                        b["fut"].set_exception(e)
                continue
            finally:
                _owner_turn.pop(key, None)
            for b in batch[:-1]:
                if not b["fut"].done():
                    b["fut"].set_result("")
            if not last["fut"].done():
                last["fut"].set_result(reply)
            if len(batch) > 1:
                db.audit("aetheris", "inbox_batch", f"{key}: {len(batch)} messages answered in one reply")
    finally:
        _owner_turn.pop(key, None)
        _update(key)
        if _pending.get(key):   # came in while this drainer was finishing
            _drainers[key] = asyncio.get_running_loop().create_task(_drain(brain, key))
        elif not owner_waiting(key):
            try:
                from . import api
                api.show_pending_cards()   # question cards held while the owner waited
            except Exception:
                log.debug("pending cards after reply failed", exc_info=True)
