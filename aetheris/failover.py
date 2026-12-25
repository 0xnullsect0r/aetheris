"""Worker-host failover: when the worker host (workers.host) stops answering, move the workers to a standby host
that holds a continuous copy of its work (aetheris.mirror), and move them back once it is reliably up again.

    workers.standby.host        ssh target of the standby ("" = failover off)
    workers.standby.remote_dir  Aetheris checkout there (refreshed from this one on every failover)

Failover (primary failed `fail_after` probes in a row, standby answers):
  1. refresh the standby's Aetheris checkout (the worker MCP runs from it);
  2. write the takeover marker on the standby, which pauses the primary's mirror (its copy is never overwritten);
  3. point the worker host at the standby; ssh links to the dead host are cut, so the cut-off workers exit and
     the proactive loop resumes their sessions there (same paths, same session files);
  4. workers whose repo was not copied whole (too large) are parked, not resumed in an empty directory.

Failback (primary up for `failback_after_s`, no worker turn in flight):
  1. stop the standby's workers between turns (never two copies of a session);
  2. on the primary: reap any claude still running from before, then `python -m aetheris.mirror pull`, which
     brings back every file the standby changed (newer wins; replaced primary files are kept in a backup dir);
  3. hand the marker back (the mirror resumes) and point the worker host at the primary again.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shlex
import time
from pathlib import Path

from . import config, db

log = logging.getLogger("aetheris.failover")
KV = "worker_host_failover"
MARKER = ".cache/aetheris-mirror/active"

# what config.WORKER_HOST / REMOTE_AETHERIS_DIR were at startup (the primary)
PRIMARY_HOST = config.WORKER_HOST
PRIMARY_DIR = config.REMOTE_AETHERIS_DIR


def scfg(key: str, default=None):
    return config.get(f"workers.standby.{key}", default)


def enabled() -> bool:
    return bool(scfg("host")) and bool(PRIMARY_HOST)


def primary_id() -> str:
    return str(scfg("primary_id") or PRIMARY_HOST)


def standby_id() -> str:
    return str(scfg("id") or "standby")


def state() -> dict:
    return db.kv_get(KV, {}) or {}


def on_standby() -> bool:
    return enabled() and state().get("active") == "standby"


def draining() -> bool:
    """Moving the work back to the primary: turns already running finish, new ones (from Aetheris or the proactive
    loop) wait in the governor queue until the failback, so the standby reaches a quiet moment."""
    return on_standby() and bool(state().get("draining"))


def _point(standby: bool) -> None:
    if standby:
        config.WORKER_HOST = scfg("host")
        config.REMOTE_AETHERIS_DIR = scfg("remote_dir") or PRIMARY_DIR
    else:
        config.WORKER_HOST, config.REMOTE_AETHERIS_DIR = PRIMARY_HOST, PRIMARY_DIR


def apply_saved() -> None:
    """At startup: keep working where the work was when Aetheris stopped."""
    if on_standby():
        _point(True)
        log.warning("worker host: standby %s (failed over at %s)", scfg("host"), state().get("since"))


async def _run(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
    except OSError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "timeout"
    return p.returncode, out.decode(errors="replace")


def _ssh_argv(target: str, cmd: str, connect: int = 30) -> list[str]:
    """One shared ssh connection per host (host.ssh_opts): over a lossy relayed link a fresh handshake took ~25 s
    and most probes timed out; over the shared connection a probe is one round trip."""
    from . import host
    return ["ssh", *host.ssh_opts(connect), target, cmd]


async def ssh(target: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
    return await _run(_ssh_argv(target, cmd), timeout)


async def probe(target: str) -> bool:
    rc, out = await ssh(target, "echo aetheris-probe-ok", float(scfg("probe_timeout_s") or 20))
    return rc == 0 and "aetheris-probe-ok" in out


async def sync_code() -> tuple[bool, str]:
    """Refresh the standby's Aetheris checkout from this one (keeps its own .venv)."""
    src = str(Path(__file__).resolve().parent.parent)
    dst = scfg("remote_dir") or PRIMARY_DIR
    rc, out = await _run(["rsync", "-a", "--delete", "--exclude", ".venv", "--exclude", "__pycache__",
                          "--exclude", ".git", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
                          src + "/", f"{scfg('host')}:{dst}/"], 300)
    if rc != 0:
        return False, out[-300:]
    # a venv there the first time (the worker MCP needs the package's dependencies)
    rc, out = await ssh(scfg("host"), f"cd {shlex.quote(dst)} && {{ [ -x .venv/bin/python ] || "
                        f"{{ python3 -m venv .venv && .venv/bin/pip install -q -e . ; }} ; }}", 900)
    return rc == 0, out[-300:]


async def mirror_age() -> float | None:
    """Seconds since the primary's last complete mirror pass, as recorded on the standby."""
    rc, out = await ssh(scfg("host"), "cat .cache/aetheris-mirror/status.json 2>/dev/null", 30)
    try:
        last = json.loads(out).get("last_ok") if rc == 0 else None
    except ValueError:
        last = None
    return time.time() - last if last else None


async def present_on_standby(paths: list[str]) -> set[str]:
    if not paths:
        return set()
    cmd = "for d in " + " ".join(shlex.quote(p) for p in paths) + "; do [ -d \"$d\" ] && echo \"$d\"; done; true"
    rc, out = await ssh(scfg("host"), cmd, 30)
    return set(out.split("\n")) if rc == 0 else set()


ACTIVE_S = 900      # a worker active this recently counts as mid-task when the host changes
RESUME_DELAY_S = 45  # let the old host's fence end its copy first (it checks every 30 s)
FAILOVER_PROMPT = ("({name}) The worker host stopped answering, so this session continues on the standby host: same "
                   "paths, with a copy of your work from about {age} min before the cut (anything newer on the old "
                   "host may be missing until it is back). Check the state first (git status/log, the files you "
                   "were editing), then continue your task.")
FAILBACK_PROMPT = ("({name}) The main worker host is back and this session moved back to it; what you did on the "
                   "standby was copied over (newer files win). Check the state first, then continue your task.")


def _active(w, now: float) -> bool:
    """Mid-task at the host change: a turn in flight, a re-attached session, or real activity in the last ACTIVE_S
    by the persisted record (a worker loaded after a restart starts with a fresh in-memory last_activity, which
    made every loaded worker look active and woke idle ones)."""
    relaying = getattr(w, "relaying", None)
    if w.busy or (relaying and relaying()):
        return True
    r = db.one("SELECT last_activity FROM workers WHERE id=?", w.id)
    last = (r["last_activity"] if r else None) or 0
    return now - last < ACTIVE_S


KV_RESUME = "failover_resume_queue"   # [{id, prompt, at}]: moved sessions waiting for an agent slot (or the hold)


def resume_queue() -> list:
    return db.kv_get(KV_RESUME, []) or []


def _enqueue_resumes(ids: list[str], prompt: str) -> None:
    """Add (or refresh) waiting resumes; one entry per worker, the newer prompt wins. No await inside: atomic."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return
    now = time.time()
    q = [x for x in resume_queue() if x.get("id") not in ids]
    db.kv_set(KV_RESUME, q + [{"id": i, "prompt": prompt, "at": now} for i in ids])


def _dequeue_resume(wid: str) -> None:
    q = resume_queue()
    if any(x.get("id") == wid for x in q):
        db.kv_set(KV_RESUME, [x for x in q if x.get("id") != wid])


def _clear_resumes() -> list[str]:
    """Empty the queue. -> the ids that were waiting."""
    ids = [x.get("id") for x in resume_queue() if x.get("id")]
    db.kv_set(KV_RESUME, [])
    return ids


def _held() -> str | None:
    from . import hold
    return hold.blocks("resuming the sessions moved by the host change")


def _no_room(manager, sent: int) -> bool:
    """The current host has no agent slot for another resume (the standby is smaller: workers.max_agents_standby).
    The capacity waves and the load limits are applied by the worker's own start (manager.capacity_wait)."""
    if hasattr(manager, "cap") and hasattr(manager, "live_count"):
        try:
            return manager.live_count() >= manager.cap()
        except Exception:
            log.exception("failover: reading the agent capacity failed")
            return False
    if on_standby():
        return sent >= int(config.get("workers.max_agents_standby") or 8)
    return False


def _resumable(manager, wid: str):
    """The worker to resume, or None when it must not be (gone, stopped, archived or paused project)."""
    from .workers import is_archived
    w = manager.get(wid) if hasattr(manager, "get") else None
    if w is None or w.status in ("stopped", "gone") or is_archived(w.project):
        return None
    st = ((db.kv_get("project_state", {}) or {}).get(w.scope() if hasattr(w, "scope") else w.project) or {})
    if st.get("state") == "paused":
        return None
    return w


def _running(w) -> bool:
    proc = getattr(w, "proc", None)
    relaying = getattr(w, "relaying", None)
    return bool(getattr(w, "busy", False) or (proc is not None and proc.returncode is None)
                or (callable(relaying) and relaying()))


async def _send_resumes(manager, items: list[tuple[str, str]], queued: bool) -> tuple[list[str], list[str]]:
    """Resume (id, prompt) in order while the host has room and the owner's hold is off. Queued entries leave the
    queue as they are handled; what doesn't fit stays (or goes) in it. -> (resumed, left waiting)."""
    done, waiting = [], []
    for n, (wid, prompt) in enumerate(items):
        if _held() or _no_room(manager, len(done)):
            rest = items[n:]
            if not queued:
                for i, p in rest:
                    _enqueue_resumes([i], p)
            waiting = [i for i, _ in rest]
            break
        w = _resumable(manager, wid)
        if w is None or (queued and _running(w)):
            _dequeue_resume(wid)   # gone/stopped/paused, or already running again (resumed elsewhere): no twin
            continue
        _dequeue_resume(wid)
        try:
            await w.send(prompt)
            done.append(wid)
        except Exception as e:
            if type(e).__name__ == "Capacity":   # no room after the worker's own wait (cap, wave, load): wait on
                rest = items[n:]
                for i, p in rest:
                    _enqueue_resumes([i], p)
                waiting = [i for i, _ in rest]
                break
            log.exception("resuming %s after the host change failed", wid)
    return done, waiting


async def _resume_moved(bot, manager, ids: list[str], prompt: str, delay: float) -> list[str]:
    """Resume the sessions that were mid-task when the host changed (on the new host), unless their project is
    archived or paused. Not subject to the usage governor: this is work already running, not a new start. Those
    that don't fit the host's agent cap (the standby is smaller), or arrive while the owner's hold is on, wait in
    a persistent queue (KV_RESUME) and are resumed by pump_resumes as slots free up / the hold clears."""
    await asyncio.sleep(delay)
    if _held():
        _enqueue_resumes(ids, prompt)
        db.audit("aetheris", "failover_resume_held", f"on hold: queued {', '.join(ids)}"[:400])
        return []
    done, waiting = await _send_resumes(manager, [(i, prompt) for i in ids], queued=False)
    if waiting:
        db.audit("aetheris", "failover_resume_capped",
                 f"{len(ids)} mid-task, resumed {len(done)}; {len(waiting)} queued until a slot frees: "
                 f"{', '.join(waiting)}"[:400])
    if done:
        db.audit("aetheris", "failover_resume", ", ".join(done))
    return done


_pumping = False


async def pump_resumes(bot, manager) -> list[str]:
    """Resume queued moved sessions while there is room (every probe round). Nothing while the owner's hold is on
    or while the work is draining back to the primary (the failback takes the queue over). -> resumed ids."""
    global _pumping
    q = resume_queue()
    if not q or _pumping or _held() or draining():
        return []
    _pumping = True
    try:
        done, waiting = await _send_resumes(manager, [(x["id"], x.get("prompt") or "") for x in q if x.get("id")],
                                            queued=True)
    finally:
        _pumping = False
    if done:
        db.audit("aetheris", "failover_resume_queued", f"resumed {', '.join(done)}; {len(waiting)} still waiting"[:400])
    return done


def _report(bot, text: str, urgency: str = "normal") -> None:
    db.audit("aetheris", "failover", text)
    log.warning("%s", text)
    try:
        from . import events
        events.host(text, urgency)   # a plain event in the app as it happens (batched, keeps its urgency)
    except Exception:
        log.exception("failover event")
    from . import events, hold
    if hold.active() or events.enabled():
        return   # the plain event above is the message (no second, brain-written one about the same thing)
    if bot is not None and hasattr(bot, "report_to_main"):
        asyncio.create_task(bot.report_to_main(text, urgency))


async def failover(bot, manager, down_s: float) -> bool:
    ok, why = await sync_code()
    if not ok:
        _report(bot, f"{config.WORKSTATION} has been unreachable for {int(down_s / 60)} min, but moving the "
                     f"workers to the standby failed (refreshing its Aetheris copy: {why.strip()[:200]})", "urgent")
        return False
    rc, out = await ssh(scfg("host"), f"mkdir -p .cache/aetheris-mirror && echo {shlex.quote(standby_id())} > "
                        f"{MARKER}", 30)
    if rc != 0:
        _report(bot, f"failover to the standby failed (marker: {out.strip()[:200]})", "urgent")
        return False
    age = await mirror_age()
    now = time.time()
    from . import placement   # agents placed on other hosts are not on the failed host: left alone
    workers = [w for w in manager.workers.values() if placement.on_default(w)]
    was_active = [w.id for w in workers if _active(w, now)]
    _point(True)
    db.kv_set(KV, {"active": "standby", "since": time.time()})   # parked ids are added below
    for w in workers:      # links to the dead host: cut them so their workers exit and get resumed on the standby
        for p in (w.proc, getattr(w, "_relay_proc", None)):
            if p is not None and p.returncode is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
    open_ws = [w for w in workers if w.status not in ("stopped", "gone")]
    here = await present_on_standby(sorted({w.cwd for w in open_ws}))
    parked = []
    parked_ids = []
    for w in open_ws:
        if w.cwd not in here:
            w.set_status("suspended")
            parked.append(w.project)
            parked_ids.append(w.id)
    moved = [wid for wid in was_active if wid not in parked_ids]
    db.kv_set(KV, {**state(), "parked": parked_ids, "moved": moved})   # parked: failback leaves them alone
    if moved:
        asyncio.create_task(_resume_moved(bot, manager, moved, FAILOVER_PROMPT.format(
            name=config.NAME, age=int(age / 60) if age is not None else "?"), RESUME_DELAY_S))
    copy = f"its copy there is {int(age / 60)} min old" if age is not None else "its copy's age is unknown"
    _report(bot, f"{config.WORKSTATION} has been unreachable for {int(down_s / 60)} min: I moved the workers to "
                 f"the standby ({copy}) and the cut-off sessions resume there."
            + (f" Not moved (their repos are not on the standby; they stay on {config.WORKSTATION}): "
               f"{', '.join(sorted(set(parked)))}." if parked else ""), "urgent")
    asyncio.create_task(_tick_soon(bot))
    return True


STANDBY_SESSIONS_CMD = (
    "for p in $(pgrep -x claude); do a=$(tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null); "
    "case \"$a\" in *'--mcp-config /tmp/aetheris-'*) echo \"$a\" | grep -oE "
    "'(--resume|--session-id) [0-9a-f-]{36}' | cut -d' ' -f2;; esac; done; true")


async def standby_sessions() -> set[str] | None:
    """Session ids of the Aetheris workers running on the standby right now (also ones cut off from us by a
    restart, which the manager doesn't count as busy). None = couldn't tell (treat as running)."""
    rc, out = await ssh(scfg("host"), STANDBY_SESSIONS_CMD, 30)
    if rc != 0:
        return None
    return {x.strip() for x in out.split() if len(x.strip()) == 36}


async def _standby_busy(manager) -> bool:
    """A turn in flight, or a session running on the standby that isn't one of our own idle processes (those are
    suspended by the failback; sessions cut off from us by a restart are still working and must end first)."""
    from . import placement
    workers = [w for w in manager.workers.values() if placement.on_default(w)]
    if any(w.busy for w in workers):
        return True
    live = await standby_sessions()
    if live is None:
        return True
    ours_idle = {w.session_id for w in workers
                 if getattr(w, "proc", None) is not None and w.proc.returncode is None and not w.busy}
    return bool(live - ours_idle)


DRAIN_MAX_S = 180   # draining longer than this: running standby turns are cut and the failback goes ahead


async def _force_quiet(manager) -> None:
    """Suspend every worker process here and end sessions still running on the standby that we don't hold (cut off
    by a restart): their turns resume on the primary from the session."""
    from . import placement
    from .workers import reap_cmd
    for w in [w for w in manager.workers.values() if placement.on_default(w)]:
        if (getattr(w, "proc", None) is not None and w.proc.returncode is None) or w.busy:
            try:
                await w.suspend()
            except Exception:
                log.exception("failback: suspending %s failed", w.id)
            w.busy = False
    live = await standby_sessions() or set()
    if live:
        await ssh(scfg("host"), "; ".join(reap_cmd(s) for s in live), 120)
    log.warning("failback: drain took over %d s; cut %d standby session(s) to move the work back", DRAIN_MAX_S,
                len(live))


async def failback(bot, manager, now: float | None = None, force: bool = False) -> bool:
    """force: the drain took too long: turns still running on the standby are cut (each worker is suspended; its
    session resumes on the primary, where the work is copied back) instead of waiting forever."""
    started = time.time()
    now = now or started
    from . import placement
    workers = [w for w in manager.workers.values() if placement.on_default(w)]
    if not force and await _standby_busy(manager):
        return False      # never cut a turn (or a session still running on the standby); try again next probe
    if force:
        await _force_quiet(manager)
    for w in workers:
        if w.proc is not None and w.proc.returncode is None:
            await w.suspend()
    from .workers import reap_cmd
    parked = set(state().get("parked") or [])   # stayed on the primary (repo not on the standby): never reaped
    sids = [w.session_id for w in workers if w.session_id and w.id not in parked]
    reap = "; ".join(reap_cmd(s) for s in sids) or "true"
    await ssh(PRIMARY_HOST, reap, 120)
    py = f"{PRIMARY_DIR}/.venv/bin/python"
    fo_since = float(state().get("since") or 0) or None    # only what changed on the standby since the failover
    rc, out = await ssh(PRIMARY_HOST, f"cd {shlex.quote(PRIMARY_DIR)} && {shlex.quote(py)} -m aetheris.mirror pull"
                        + (f" --since {int(fo_since)}" if fo_since else ""),
                        float(scfg("pull_timeout_s") or 3600))
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        res = {}
    if rc != 0:
        why = "; ".join(res.get("failed") or []) or res.get("error") or out.strip()[-300:] or f"exit {rc}, no output"
        log.error("failback: mirror pull on %s failed (rc %s): %s", PRIMARY_HOST, rc, why[:1000])
        _failback_failed(bot, f"{config.WORKSTATION} is back, but copying the standby's work back to it failed, so "
                              f"the workers stay on the standby: {why[:400]}", now + time.time() - started)
        return False
    if res.get("partial"):
        log.warning("failback: some files didn't come back (kept on the standby): %s", "; ".join(res["partial"])[:1000])
    rc, out2 = await ssh(scfg("host"), f"echo {shlex.quote(primary_id())} > {MARKER}", 30)
    if rc != 0:
        _failback_failed(bot, f"failback: handing the mirror marker back failed ({out2.strip()[:200]}); workers stay "
                              "on the standby", now + time.time() - started)
        return False
    # the moved sessions must not keep running on the standby as well: a suspend only cuts our link to a remote
    # process, and after the last failback six copies kept working there next to their resumed twins on the primary
    if sids:
        await ssh(scfg("host"), "; ".join(reap_cmd(s) for s in sids), 120)
    _point(False)
    now = time.time()
    back = [w.id for w in workers if _active(w, now) and w.id not in parked]
    # sessions still waiting for a standby slot resume on the primary now (once: the queue is emptied, and ids
    # the failback resumes anyway are not added twice)
    back += [i for i in _clear_resumes() if i not in back and i not in parked]
    since = state().get("since") or time.time()
    db.kv_set(KV, {"active": "primary", "since": time.time(), "last_failover": since})
    for w in workers:
        if w.proc is not None and w.proc.returncode is None:
            w.proc.kill()
    if back:
        asyncio.create_task(_resume_moved(bot, manager, back, FAILBACK_PROMPT.format(name=config.NAME), 5))
    asyncio.create_task(_drain_queue_soon(bot, manager))
    kept = res.get("replaced", 0)
    _report(bot, f"{config.WORKSTATION} is back: the work done on the standby "
                 f"({int((time.time() - since) / 60)} min) was copied back and the workers run there again."
            + (f" {kept} older file(s) there were replaced; the originals are kept in {res.get('backup_dir')}."
               if kept else ""))
    return True


async def _drain_queue_soon(bot, manager) -> None:
    """What waited during the drain runs now, on the primary."""
    await asyncio.sleep(10)
    try:
        from . import governor
        await governor.drain(bot, manager)
    except Exception:
        log.exception("starting the queued work after failback failed")


async def _tick_soon(bot) -> None:
    await asyncio.sleep(5)
    try:
        from . import proactive
        await proactive.run_once(bot)
    except Exception:
        log.exception("post-failover tick failed")


FAILBACK_RETRY_S = (60, 120, 300, 600)   # after a failed failback: retry soon (queued work waits on the move)


def _signature(text: str) -> str:
    """What a failure is, without its changing details (numbers, times, pids, ports): equal signatures are the
    same problem."""
    import re
    return re.sub(r"\d+", "#", " ".join((text or "").lower().split()))[:240]


def _failback_failed(bot, text: str, now: float | None = None) -> None:
    """A failed failback goes to the main conversation once per distinct failure: the same error is not repeated
    (it was retried, and reported, every probe: dozens to hundreds of identical events); a different error is
    reported; the episode ends (and a recurrence is reported again) when a failback succeeds or the primary
    drops again. Retries pause 1, 2, 5, then 10 min (work queued for the primary waits on the move); the audit keeps
    every failure."""
    now = now or time.time()
    st = state()
    n = int(st.get("failback_fails") or 0) + 1
    wait = FAILBACK_RETRY_S[min(n - 1, len(FAILBACK_RETRY_S) - 1)]
    sig = _signature(text)
    new = sig != st.get("failback_sig")
    db.kv_set(KV, {**st, "failback_fails": n, "failback_next": now + wait, "draining": False,
                   "failback_sig": sig})
    if new:
        _report(bot, text + f" I keep retrying (next in {wait // 60} min) and report again only if the error "
                "changes or it works.", "urgent")
    else:
        db.audit("aetheris", "failback_retry", f"#{n}, same error, next in {wait // 60} min: {text[:300]}")
        log.warning("failback failed again (#%d, same error), next try in %d min", n, wait // 60)


async def check(bot, manager, now: float | None = None) -> str:
    """One probe round. Returns what happened (for logs/tests)."""
    now = now or time.time()
    st = state()
    if st.get("active") != "standby":
        if await probe(PRIMARY_HOST):
            if st.get("fails"):
                db.kv_set(KV, {**st, "fails": 0, "down_since": None})
            return "primary up"
        fails = int(st.get("fails") or 0) + 1
        down_since = st.get("down_since") or now
        db.kv_set(KV, {**st, "fails": fails, "down_since": down_since})
        if fails < int(scfg("fail_after") or 3):
            return f"primary down ({fails})"
        if not await probe(scfg("host")):
            return "primary down, standby down too"
        return "failed over" if await failover(bot, manager, now - down_since) else "failover failed"
    if not await probe(PRIMARY_HOST):
        misses = int(st.get("up_misses") or 0) + 1
        if misses < int(scfg("fail_after") or 3):
            # one missed probe over a slow or relayed link is not the primary going away: keep its up-time
            db.kv_set(KV, {**st, "up_misses": misses})
            return "on standby, primary flaky"
        if st.get("up_since") or st.get("draining") or st.get("failback_sig"):
            # gone again: the standby works on; a failback failure after this is a new episode (reported again)
            db.kv_set(KV, {**st, "up_since": None, "draining": False, "failback_sig": None, "failback_fails": 0,
                           "failback_next": 0, "up_misses": misses, "up_count": 0})
        elif misses != st.get("up_misses"):
            db.kv_set(KV, {**st, "up_misses": misses})
        return "on standby, primary down"
    up_since = st.get("up_since") or now
    up_count = int(st.get("up_count") or 0) + 1
    db.kv_set(KV, {**st, "up_since": up_since, "up_misses": 0, "up_count": up_count})
    st = state()
    # back = answering a couple of probes in a row (not one lucky probe over a flaky link); then move at once, so
    # the work queued for the primary starts there (it used to wait 10 more minutes)
    if up_count < int(scfg("failback_probes") or 2) or now - up_since < float(scfg("failback_after_s") or 0):
        return "on standby, primary up (waiting)"
    if now < float(st.get("failback_next") or 0):
        return "on standby, failback backing off"
    if await _standby_busy(manager):
        since_d = float(st.get("draining_since") or 0)
        if not st.get("draining") or not since_d:
            # start the drain (or repair a stale state saved without its start time: it never timed out)
            db.kv_set(KV, {**state(), "draining": True, "draining_since": now})
            if not st.get("draining"):
                _report(bot, f"{config.WORKSTATION} is back: moving the work back to it. Turns already running "
                             "finish first (at most a few minutes); new ones wait and run there after the move.",
                        "normal")
            return "on standby, draining for failback"
        if now - since_d < float(scfg("drain_max_s") or DRAIN_MAX_S):
            return "on standby, draining for failback"
        return ("failed back (drain timed out; running turns moved)" if await failback(bot, manager, now, force=True)
                else "on standby, failback deferred")
    return "failed back" if await failback(bot, manager, now) else "on standby, failback deferred"


async def loop(bot, manager) -> None:
    every = float(scfg("probe_s") or 60)
    last, last_t = None, 0.0
    while True:
        try:
            what = await check(bot, manager)
            if resume_queue():
                await pump_resumes(bot, manager)
            # every outcome that changed, and a repeated one every 10 minutes (a stuck state used to be silent)
            if what != last or time.time() - last_t > 600:
                log.info("failover: %s", what)
                last, last_t = what, time.time()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("failover check failed")
        await asyncio.sleep(every)
