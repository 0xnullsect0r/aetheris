"""The owner's controls, shared by the app (POST /app/v1/control/*), Discord /stop and the brain's tools:
Stop Aetheris / Resume (aetheris.hold), stop one agent, stop all agents (warned first), Read now (aetheris.inbox).

None of these waits on a brain turn or its lock, so they work while a turn is hung. Stopping an agent ends its
process for real: its detached agent on the host and any copy of its session there (Worker.halt), not just our
end of the link.
"""
from __future__ import annotations

import asyncio
import logging

from . import config, db

log = logging.getLogger("aetheris.control")

BULK_WARN = 2    # stopping more agents than this at once needs confirm (the warn-before-bulk-stop rule)


def live_agents(manager) -> list:
    out = []
    for w in list(manager.workers.values()):
        if w.busy or w.proc_alive() or (hasattr(w, "relaying") and w.relaying()):
            out.append(w)
    return out


async def stop_agent(w, by: str = "owner", timeout: float = 60) -> str:
    """End one agent for good (status stopped; its session can be resumed later by writing to it)."""
    try:
        await asyncio.wait_for(w.halt(f"stopped by {by}"), timeout)
    except Exception as e:
        log.exception("halting %s", w.id)
        try:
            if w.proc is not None and w.proc.returncode is None:
                w.proc.kill()
        except Exception:
            pass
        db.audit(by, "agent_stop_error", f"{w.id}: {type(e).__name__}: {e}"[:300])
    w.set_status("stopped")
    db.kv_set("last_deliberate_stop", __import__("time").time())
    db.audit(by, "agent_stop", f"{w.id} ({w.project})")
    return f"{w.id} ({w.project}) stopped"


async def stop_all(manager, confirm: bool, by: str = "owner") -> dict:
    """Stop every live agent. More than BULK_WARN without confirm: nothing is stopped; the list is returned so the
    caller can warn first. -> {ok, stopped, would_stop, text}"""
    live = live_agents(manager)
    ids = [f"{w.id} ({w.project})" for w in live]
    if len(live) > BULK_WARN and not confirm:
        return {"ok": False, "stopped": [], "would_stop": ids,
                "text": f"This would stop {len(live)} agents: {', '.join(ids)}. Confirm to stop them all."}
    res = await asyncio.gather(*(stop_agent(w, by) for w in live), return_exceptions=True)
    stopped = [r for r in res if isinstance(r, str)]
    db.audit(by, "stop_all_agents", f"{len(stopped)} stopped: {', '.join(ids)}"[:900])
    try:
        from . import app_hub
        app_hub.threads_changed()
    except Exception:
        pass
    return {"ok": True, "stopped": [w.id for w in live], "would_stop": [],
            "text": f"Stopped {len(stopped)} agent{'s' if len(stopped) != 1 else ''}." if live else "No agent was running."}


def state(manager, brain=None) -> dict:
    from . import hold, inbox
    main = {"busy": False, "pending": inbox.pending("main"), "activity": ""}
    if brain is not None:
        main["busy"] = "main" in getattr(brain, "inflight", {})
        main["activity"] = (getattr(brain, "activity", {}) or {}).get("main", "")
    return {"hold": hold.state(), "main": main,
            "agents": {"live": len(live_agents(manager)), "cap": manager.cap() if hasattr(manager, "cap") else 0}}


async def command(text: str, manager, by: str = "aetheris") -> str:
    """The brain's workers action=hold (text stop|clear|status [reason])."""
    from . import hold
    t = (text or "status").strip()
    op, _, reason = t.partition(" ")
    op = op.lower()
    if op in ("stop", "on", "set"):
        st = hold.set_hold(by, reason or f"set by {by}")
        return f"Hold is ON: nothing starts, resumes or is sent proactively until it's cleared ({st['reason']})."
    if op in ("clear", "off", "resume", "go"):
        hold.clear(by, reason)
        return f"Hold cleared: {config.NAME} may start and resume agents again."
    st = hold.state()
    return (f"Hold is ON since {st['since']} ({st['source']}: {st['reason']})" if st["active"] else "Hold is off.")
