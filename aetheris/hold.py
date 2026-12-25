"""The owner's emergency stop ("Stop Aetheris"): a HOLD flag every loop checks.

While the hold is on, Aetheris starts and resumes nothing and sends nothing proactive:
- no agent process starts and no turn is sent to an agent, except a message the owner writes to that agent
  themself (owner_override(), set by the app's project thread and the owner's own resume/control actions);
- the proactive audit only reports (no restarts, nudges, question cards or digests), the usage governor starts
  nothing from its queue and resumes nothing at green, failover/failback moves the work but resumes nothing,
  limbo resumes nothing, and a crashed agent is not auto-restarted;
- events the owner must see (an agent exited, a host failed over) are still posted, batched (hold.allow_events).

The hold is on when the KV flag is set (the app's Stop button, the brain's `hold` tool, POST /app/v1/control/hold)
or when an active directive memory says so in words ("stop everything", "no worker starts", ...). Clearing the hold
also ends such directives, so one Resume really resumes.
"""
from __future__ import annotations

import contextlib
import contextvars
import re
import time

from . import config, db

KV = "aetheris_hold"
STOP_RX = re.compile(r"\bstop (?:everything|all(?: agents| work)?)\b|\bhold everything\b|"
                     r"\bno (?:proactive messages|(?:worker|agent) (?:starts|resumes))\b|"
                     r"\bno (?:other )?agents? (?:may |should |can )?start\b", re.I)

_override: contextvars.ContextVar[bool] = contextvars.ContextVar("hold_owner_override", default=False)


class Held(RuntimeError):
    """Refused because the owner's hold is on."""


def _directives(now: float | None = None) -> list:
    now = now or time.time()
    try:
        rows = db.q("SELECT id, text, start_ts, end_ts, created FROM memories WHERE kind='directive' AND active=1")
    except Exception:
        return []
    out = []
    for r in rows:
        if r["end_ts"] and r["end_ts"] < now:
            continue
        if r["start_ts"] and r["start_ts"] > now:
            continue
        if STOP_RX.search(r["text"] or ""):
            out.append(r)
    return out


def state(now: float | None = None) -> dict:
    """{active, since, by, reason, source: flag|directive|'', directive_ids}"""
    f = db.kv_get(KV) or {}
    if f.get("active"):
        return {"active": True, "since": f.get("since"), "by": f.get("by", ""), "reason": f.get("reason", ""),
                "source": "flag", "directive_ids": [r["id"] for r in _directives(now)]}
    if config.get("hold.from_directives", True):
        ds = _directives(now)
        if ds:
            d = ds[0]
            return {"active": True, "since": d["created"], "by": "directive", "reason": d["text"],
                    "source": "directive", "directive_ids": [r["id"] for r in ds]}
    return {"active": False, "since": None, "by": "", "reason": "", "source": "", "directive_ids": []}


def active() -> bool:
    return bool(state()["active"])


def set_hold(by: str, reason: str = "", until_owner: bool = False) -> dict:
    """until_owner: the app's Stop (control.stop_aetheris): the orchestrator's turn was killed, and the hold (with
    no background brain turns) lasts only until the owner's next message, which starts a fresh turn."""
    db.kv_set(KV, {"active": True, "since": time.time(), "by": by, "reason": reason[:300],
                   "until_owner": bool(until_owner)})
    db.audit(by or "owner", "hold_on", reason[:300])
    _emit()
    return state()


def clear(by: str, note: str = "") -> dict:
    """Clear the hold, and end the directives that put it on (so it doesn't come straight back)."""
    ended = [r["id"] for r in _directives()]
    for i in ended:
        db.ex("UPDATE memories SET active=0 WHERE id=?", i)
    db.kv_set(KV, {"active": False, "cleared": time.time(), "by": by})
    db.audit(by or "owner", "hold_off", (note + (f" (ended directives {ended})" if ended else ""))[:300])
    _emit()
    return state()


def brain_stopped() -> bool:
    """Stop was pressed and the owner hasn't written since: no background (non-owner) brain turn runs on main."""
    f = db.kv_get(KV) or {}
    return bool(f.get("active") and f.get("until_owner"))


def owner_wrote() -> bool:
    """The owner's next message after Stop: the Stop hold ends (directives are left alone) and that message wakes a
    fresh orchestrator turn. -> True when a Stop hold was lifted."""
    if not brain_stopped():
        return False
    db.kv_set(KV, {"active": False, "cleared": time.time(), "by": "owner"})
    db.audit("owner", "hold_off", "the owner wrote after Stop: the orchestrator starts fresh")
    _emit()
    return True


def _emit() -> None:
    try:
        from . import app_hub
        app_hub.emit("main", "control", {"hold": state()}, persist=False)
        app_hub.threads_changed()
    except Exception:
        pass


@contextlib.contextmanager
def owner_override():
    """The owner themself asked for this (wrote to an agent, pressed resume on it): the hold doesn't block it."""
    tok = _override.set(True)
    try:
        yield
    finally:
        _override.reset(tok)


def overridden() -> bool:
    return _override.get()


def blocks(what: str) -> str | None:
    """None when allowed; else the reason (the hold is on and the owner didn't ask for this themself)."""
    if overridden():
        return None
    st = state()
    if not st["active"]:
        return None
    why = st["reason"] if st["source"] == "directive" else (st["reason"] or "Stop pressed")
    return (f"{config.NAME} is on hold ({why[:120]}): {what} is not done until {config.OWNER} clears the hold "
            "(Resume in the app, or tells you to go: then call hold action=clear)")


def check(what: str) -> None:
    msg = blocks(what)
    if msg:
        raise Held(msg)


def allow_events() -> bool:
    """Crash/failover events still reach the owner while on hold."""
    return bool(config.get("hold.allow_events", True))
