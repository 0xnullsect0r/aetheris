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


def _scan_done(w, by: str, t: asyncio.Task) -> None:
    _BG.discard(t)
    if t.cancelled():
        return
    e = t.exception()
    if e is not None:
        db.audit(by, "agent_stop_error", f"{w.id}: scan kill: {type(e).__name__}: {e}"[:300])
        return
    r = t.result() or {}
    if r.get("killed") or r.get("units") or r.get("left"):
        db.audit(by, "agent_kill_scan", f"{w.id} ({w.project}) on {r.get('label') or r.get('host') or 'host'}: "
                 f"{len(r.get('killed') or [])} pid(s) in {len(r.get('units') or [])} unit(s) killed, "
                 f"{len(r.get('left') or [])} left")


def _scan_target(w) -> str:
    try:
        return w.wh()[0]
    except Exception:
        return config.WORKER_HOST or ""


async def kill_agent(w, by: str = "owner", wait: float = HOST_WAIT_S, scan: bool = True) -> dict:
    """HARD kill of one agent (the app's square Stop, Discord /stop, the brain's stop worker): at once, before any
    await, its status is 'stopped', busy is off and our own process tree is SIGKILLed (Worker.kill_now); then
    the agent's whole tree on the worker host is SIGKILLed and its session reaped (Worker.kill_on_host), and,
    scan=True, every process and unit really tagged with its id there is killed by a process scan
    (procscan.kill_agents: works when our records of it are stale). The caller waits at most `wait` seconds for
    the host half; past that it finishes in the background. Only this agent is touched. Its session resumes on
    the owner's next message to it; nothing restarts it before that.
    -> {"worker", "project", "status", "local_killed": [pids], "host": "killed"|"pending"|"error: ...",
        "scan": procscan result | None}"""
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
    stask = None
    if scan:
        from . import procscan
        stask = asyncio.ensure_future(procscan.kill_agents(_scan_target(w), only_wids=[w.id]))
        _BG.add(stask)
    try:
        await asyncio.wait_for(asyncio.shield(asyncio.gather(task, *([stask] if stask else []),
                                                             return_exceptions=True)), max(0.0, wait))
    except asyncio.TimeoutError:
        pass
    if not task.done():
        host = "pending"
        task.add_done_callback(lambda t: _host_done(w, by, t))
    else:
        e = None if task.cancelled() else task.exception()
        host = ("error: cancelled" if task.cancelled() else "killed" if e is None
                else f"error: {type(e).__name__}: {e}"[:200])
        _host_done(w, by, task)
    sres = None
    if stask is not None:
        if stask.done():
            _scan_done(w, by, stask)
            sres = None if stask.cancelled() or stask.exception() else stask.result()
        else:
            stask.add_done_callback(lambda t: _scan_done(w, by, t))
    db.audit(by, "agent_stop", f"{w.id} ({w.project}): hard kill, {len(local)} local pid(s) SIGKILLed, host {host}"
             + (f", scan {len((sres or {}).get('killed') or [])} pid(s) killed" if sres else ""))
    return {"worker": w.id, "project": w.project, "status": "stopped", "local_killed": local, "host": host,
            "scan": sres}


async def stop_agent(w, by: str = "owner", timeout: float = HOST_WAIT_S, scan: bool = True) -> str:
    """End one agent at once (kill_agent: a HARD kill, by record and by process scan for its id; status stopped;
    its session resumes when the owner writes to it)."""
    await kill_agent(w, by, timeout, scan)
    return f"{w.id} ({w.project}) stopped"


SCAN_WAIT_S = 14   # stop_all waits this long for every host's scan-kill (each is bounded to ~10 s on its own)


async def stop_all(manager, confirm: bool, by: str = "owner", preview_only: bool = False) -> dict:
    """Stop every agent that really runs: the live records (each set stopped / owner-stopped as before) AND, by a
    process scan of every agent host (procscan.kill_everywhere), every agent unit and agent-tagged process there,
    with their whole trees, even when our records are stale (a reboot, a restored DB). More than BULK_WARN agents
    (records and scanned ids together) without confirm: nothing is stopped; the list is returned so the caller can
    warn first. The text is built from what the scan killed and what is left per host.
    -> {ok, stopped, would_stop, hosts, text}"""
    from . import procscan
    live = live_agents(manager)
    ids = [f"{w.id} ({w.project})" for w in live]
    known = {w.id for w in live}
    if not confirm:
        try:
            scans = await asyncio.wait_for(procscan.scan_everywhere(), SCAN_WAIT_S)
        except Exception as e:
            log.warning("stop_all preview scan failed: %r", e)
            scans = []
        extra = []
        for lab, wids in procscan.agents_found(scans).items():
            for wid in wids:
                if wid not in known:
                    known.add(wid)
                    extra.append(f"{wid} (running on {lab}, not in my records)" if wid != "?"
                                 else f"untagged agent processes on {lab}")
        if len(ids) + len(extra) > BULK_WARN or preview_only:
            allx = ids + extra
            if not allx:
                return {"ok": False, "stopped": [], "would_stop": [], "hosts": scans,
                        "text": "No agent is running (records and a process scan of every agent host agree)."}
            return {"ok": False, "stopped": [], "would_stop": allx, "hosts": scans,
                    "text": f"This would stop {len(allx)} agents: {', '.join(allx)}. Confirm to stop them all."}
    # records first, synchronously: nothing restarts them while the hosts are being cleaned
    rec = asyncio.gather(*(stop_agent(w, by, scan=False) for w in live), return_exceptions=True)
    sk = asyncio.ensure_future(procscan.kill_everywhere())
    res = await rec
    try:
        hosts = await asyncio.wait_for(asyncio.shield(sk), SCAN_WAIT_S)
    except Exception as e:
        hosts = [{"label": "the agent hosts", "error": f"{type(e).__name__}" if not str(e) else str(e)[:120],
                  "units": [], "killed": [], "left": []}]
    stopped = [r for r in res if isinstance(r, str)]
    # agents the scan found whose records were not live: marked stopped too (nothing resumes them on its own)
    marked = []
    for h in hosts:
        for wid in (h.get("by_wid") or {}):
            if wid in {w.id for w in live} or wid == "?":
                continue
            try:
                w = manager.get_or_load(wid) if hasattr(manager, "get_or_load") else None
                if w is not None and w.status != "stopped":
                    w.kill_now(by)
                    marked.append(wid)
            except Exception:
                log.exception("marking scanned agent %s stopped", wid)
    head = f"Stopped {len(stopped)} agent{'s' if len(stopped) != 1 else ''}." if live else ""
    scan_txt = procscan.summary(hosts)
    any_found = any(h.get("killed") or h.get("units") or h.get("left") for h in hosts)
    if not live and not any_found:
        text = "No agent was running." + (" " + scan_txt if any(h.get("error") for h in hosts) else "")
    else:
        text = " ".join(x for x in (head, scan_txt) if x)
    db.audit(by, "stop_all_agents", f"{len(stopped)} record(s) stopped: {', '.join(ids)}; scan: {scan_txt}"
             + (f"; also marked stopped: {', '.join(marked)}" if marked else ""))
    try:
        from . import app_hub
        app_hub.threads_changed()
    except Exception:
        pass
    return {"ok": True, "stopped": [w.id for w in live] + marked, "would_stop": [], "hosts": hosts, "text": text}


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
