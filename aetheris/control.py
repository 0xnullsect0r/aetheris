"""The owner's controls, shared by the app (POST /app/v1/control/*), Discord /stop and the brain's tools:
Stop Aetheris / Resume (aetheris.hold), stop one agent, stop all agents (warned first), Read now (aetheris.inbox).

None of these waits on a brain turn or its lock, so they work while a turn is hung. Stopping an agent ends its
process for real, HARD (kill_agent: SIGKILL of its process tree here and on the host, its session reaped there),
not just our end of the link; only the owner's next message to it resumes it.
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


HOST_WAIT_S = 8   # how long a caller (the app's HTTP request) waits on the host half of a kill before it returns
_BG: set = set()  # host kills still running after the caller stopped waiting


def _host_done(w, by: str, t: asyncio.Task) -> None:
    _BG.discard(t)
    if t.cancelled():
        return
    e = t.exception()
    if e is not None:
        db.audit(by, "agent_stop_error", f"{w.id}: host kill: {type(e).__name__}: {e}"[:300])
    else:
        db.audit(by, "agent_kill_host", f"{w.id} ({w.project}): {str(t.result())[:250]}")


async def kill_agent(w, by: str = "owner", wait: float = HOST_WAIT_S) -> dict:
    """HARD kill of one agent (the app's square Stop, Discord /stop, the brain's stop worker): at once, before any
    await, its status is 'stopped', busy is off and our own process tree is SIGKILLed (Worker.kill_now); then
    the agent's whole tree on the worker host is SIGKILLed and its session reaped (Worker.kill_on_host). The
    caller waits at most `wait` seconds for the host half; past that it finishes in the background. Only this
    agent is touched. Its session resumes on the owner's next message to it; nothing restarts it before that.
    -> {"worker", "project", "status", "local_killed": [pids], "host": "killed"|"pending"|"error: ..."}"""
    try:
        local = w.kill_now(by)
    except Exception as e:
        log.exception("killing %s locally", w.id)
        local = []
        db.audit(by, "agent_stop_error", f"{w.id}: local kill: {type(e).__name__}: {e}"[:300])
        try:
            if w.proc is not None and w.proc.returncode is None:
                w.proc.kill()
        except Exception:
            pass
        w.busy = False
        w.set_status("stopped")
    task = asyncio.ensure_future(w.kill_on_host())
    _BG.add(task)
    try:
        await asyncio.wait_for(asyncio.shield(task), max(0.0, wait))
        host = "killed"
    except asyncio.TimeoutError:
        host = "pending"
    except Exception as e:
        host = f"error: {type(e).__name__}: {e}"[:200]
    if task.done():
        _host_done(w, by, task)
    else:
        task.add_done_callback(lambda t: _host_done(w, by, t))
    db.audit(by, "agent_stop", f"{w.id} ({w.project}): hard kill, {len(local)} local pid(s) SIGKILLed, host {host}")
    return {"worker": w.id, "project": w.project, "status": "stopped", "local_killed": local, "host": host}


async def stop_agent(w, by: str = "owner", timeout: float = HOST_WAIT_S) -> str:
    """End one agent at once (kill_agent: a HARD kill, status stopped; its session resumes when the owner writes
    to it)."""
    await kill_agent(w, by, timeout)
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


async def stop_aetheris(brain, by: str = "owner", reason: str = "") -> dict:
    """The owner's "Stop Aetheris": HARD-kill the main orchestrator's running turn (Brain.kill_turn: the turn, its
    tool calls in flight and its CLI process die, nothing more is sent from it). Worker agents keep running. Until
    the owner's next message (which wakes a fresh turn) no background brain turn runs and nothing new starts.
    -> {ok, killed, tools, dropped, hold, text}"""
    from . import hold
    st = hold.set_hold(by, reason or "Stop pressed", until_owner=True)   # first: nothing new starts meanwhile
    r = await brain.kill_turn("main", by)
    bits = ["Stopped." if r["killed"] else "Stopped (nothing was running)."]
    if r["tools"]:
        bits.append(f"{r['tools']} tool call{'s' if r['tools'] != 1 else ''} aborted.")
    if r["dropped"]:
        bits.append(f"{r['dropped']} queued message{'s' if r['dropped'] != 1 else ''} dropped.")
    bits.append("Agents keep running. Your next message starts me fresh.")
    return {"ok": True, **r, "hold": st, "text": " ".join(bits)}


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
