"""Stall detector, run every audit tick (aetheris.proactive.audit; config stall.*).

An agent with a turn in flight (busy / status running) that produced no stream output and no tool activity for
stall.minutes gets a diagnosis of what it is waiting on:
  - its last tool call and how long ago (Worker.last_step / last_activity);
  - the processes in its agent unit on its host (one python3 scan per host per tick, only for stalled agents):
    state (R running, S sleeping, D disk wait, T stopped), CPU % over a short sample, CPU seconds used since the
    last tick, wait channel, command;
  - the lanes governor's state file (stall.lanes_state, written by aetheris.lanes on the host; read if present):
    a heavy process of this agent queued (SIGSTOPped) behind a lane;
  - host load per CPU and memory; its place in the capacity queue (an agent waiting to start).
Then it acts by cause, every action audited (stall_*):
  lane_queued, capacity, starved (runnable but the host is overloaded), unknown -> left alone, noted;
  building (CPU progress) -> left alone, the deadline extended by stall.minutes;
  idle / sleep_loop / network / disk -> a nudge message to the agent; still stalled stall.minutes after the nudge
  -> hard restart (Worker.halt: its unit is stopped on the host, then the same session resumes with a note);
  no_process (a turn in flight but nothing of it runs on the host) -> hard restart at once.
Each stalled agent is reported to the owner by thread name with the cause and what was done, once per cause, all
in one events message per tick (report_owner); nothing is sent while the owner's hold is on (the audit's report
only)."""
from __future__ import annotations

import json
import logging
import re
import shlex
import time

from . import config, db

log = logging.getLogger("aetheris.stall")

KV = "stall_state"
LEAVE = ("lane_queued", "capacity", "starved", "unknown")
EXTEND = ("building",)
NUDGE = ("idle", "sleep_loop", "network", "disk")
RESTART_NOW = ("no_process",)

NUDGE_TEXT = ("({name}) No output for {mins} min; you seem stuck on {what}. Ship what you have or explain in one "
              "line; don't build labs.")
RESTART_NOTE = ("({name}) You were restarted: no output for {mins} min, stuck on {what}, and the nudge got no answer. "
                "Same session. Check where you were (git status, the last command), skip whatever hung, and continue; "
                "one line on where you are.")


def S(key: str, default=None):
    v = config.get(f"stall.{key}")
    return default if v is None else v


def enabled() -> bool:
    return bool(S("enabled", True))


def minutes() -> float:
    return float(S("minutes", 15) or 15)


# ---------------------------------------------------------------- host scan (stdlib python3 on the agent's host)
HOST_PY = r'''
import json, os, re, sys, time
wids = set(x for x in sys.argv[1].split(",") if x)
lanes_path = os.path.expanduser(sys.argv[2]) if len(sys.argv) > 2 else ""
UNIT = re.compile(r"aetheris-agent-([A-Za-z0-9_]+)-[0-9]+\.service")
HZ = os.sysconf("SC_CLK_TCK")
def rd(p, b=False):
    try:
        with open(p, "rb") as f:
            d = f.read()
        return d if b else d.decode(errors="replace")
    except OSError:
        return b"" if b else ""
def wid_of(pid):
    m = UNIT.search(rd(f"/proc/{pid}/cgroup"))
    if m:
        return m.group(1)
    env = rd(f"/proc/{pid}/environ", True)
    for kv in env.split(b"\0"):
        if kv.startswith(b"AETHERIS_WORKER_ID="):
            return kv.split(b"=", 1)[1].decode(errors="replace")
    return None
def stat(pid):
    s = rd(f"/proc/{pid}/stat")
    if not s:
        return None
    comm = s[s.find("(") + 1:s.rfind(")")]
    f = s[s.rfind(")") + 2:].split()
    return comm, f[0], int(f[11]) + int(f[12]), int(f[19])
me = os.getpid()
found = {}
for p in os.listdir("/proc"):
    if not p.isdigit() or int(p) == me:
        continue
    w = wid_of(p)
    if w in wids:
        st = stat(p)
        if st:
            found[p] = (w, st)
t0 = time.time()
time.sleep(2)
dt = max(0.5, time.time() - t0)
agents = {w: [] for w in wids}
for p, (w, st) in found.items():
    st2 = stat(p)
    if not st2:
        continue
    comm, state, ticks, start = st2
    args = rd(f"/proc/{p}/cmdline").replace("\0", " ").strip()[:200]
    agents[w].append({"pid": int(p), "comm": comm, "state": state, "ticks": ticks, "start": start,
                      "cpu": round(100.0 * (ticks - st[2]) / HZ / dt, 1), "wchan": rd(f"/proc/{p}/wchan")[:40],
                      "args": args})
la = rd("/proc/loadavg").split()
mem = {}
for ln in rd("/proc/meminfo").splitlines():
    k, _, v = ln.partition(":")
    mem[k] = int((v.split() or ["0"])[0])
lanes = None
if lanes_path:
    try:
        lanes = json.loads(rd(lanes_path) or "null")
    except ValueError:
        lanes = None
print(json.dumps({"load1": float(la[0]) if la else 0.0, "cpus": os.cpu_count() or 1, "hz": HZ,
                  "mem_percent": round(100.0 * (1 - mem.get("MemAvailable", 0) / max(1, mem.get("MemTotal", 1))), 1),
                  "lanes": lanes, "agents": agents}))
'''


def scan_cmd(wids: list[str]) -> str:
    ids = ",".join(re.sub(r"[^A-Za-z0-9_]", "", w) for w in wids)
    return ("command -v python3 >/dev/null 2>&1 || { echo '{\"error\": \"no python3 on the host\"}'; exit 0; }; "
            "exec python3 -c " + shlex.quote(HOST_PY) + " " + shlex.quote(ids) + " "
            + shlex.quote(str(S("lanes_state", "~/.cache/aetheris-lanes/state.json"))))


async def scan_host(on: dict, wids: list[str]) -> dict:
    """One scan of an agent host for these wids. on: host.sh kwargs (Worker._on()). -> the scan JSON, or
    {"error": ...}."""
    from . import host
    import os
    if os.environ.get("PYTEST_CURRENT_TEST") and not all(w.startswith("zz") for w in wids):
        return {"error": "not scanned under tests"}   # never the developer's real agents
    try:
        rc, out = await host.sh(scan_cmd(wids), int(S("scan_timeout_seconds", 40) or 40), **on)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    for ln in reversed((out or "").splitlines()):
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                return json.loads(ln)
            except ValueError:
                break
    return {"error": f"no answer from the host (rc {rc}): {(out or '').strip()[-160:]}"}


# ---------------------------------------------------------------- the lanes governor's state file
def _entries(v) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        return [dict(x, pid=k) if isinstance(x, dict) else {"pid": k} for k, x in v.items()]
    return []


def lane_of(lanes, wid: str) -> dict | None:
    """This agent's entry in the lanes state file -> {"queued": bool, "lane", "behind", "running": n} or None.
    Tolerant of its shape: per agent ({"agents": {wid: {lane, running, queued}}} or {wid: {...}}) or per lane
    ({"lanes": {lane: {"running": [{wid, ...}], "queued": [{wid, ...}]}}})."""
    if not isinstance(lanes, dict):
        return None
    for top in ("agents", "by_wid", "wids"):
        ent = (lanes.get(top) or {}).get(wid) if isinstance(lanes.get(top), dict) else None
        if ent is not None:
            break
    else:
        ent = lanes.get(wid) if isinstance(lanes.get(wid), dict) else None
    if isinstance(ent, dict):
        queued = _entries(ent.get("queued"))
        running = _entries(ent.get("running"))
        state = str(ent.get("state") or "").lower()
        lane = ent.get("lane") or next((q.get("lane") for q in queued if isinstance(q, dict) and q.get("lane")), "")
        behind = ent.get("behind") or next((q.get("behind") for q in queued if isinstance(q, dict)
                                            and q.get("behind")), "")
        return {"queued": bool(queued) or state in ("queued", "stopped", "waiting"), "lane": str(lane or ""),
                "behind": str(behind or ""), "running": len(running)}
    per_lane = lanes.get("lanes")
    if isinstance(per_lane, dict):
        items = per_lane.items()
    elif isinstance(per_lane, list):
        items = [(x.get("name") or x.get("lane") or "?", x) for x in per_lane if isinstance(x, dict)]
    else:
        return None
    hit = None
    for name, ln in items:
        if not isinstance(ln, dict):
            continue
        run = [x for x in _entries(ln.get("running")) if isinstance(x, dict)]
        q = [x for x in _entries(ln.get("queued")) if isinstance(x, dict)]
        mine_q = [x for x in q if str(x.get("wid") or "") == wid]
        mine_r = [x for x in run if str(x.get("wid") or "") == wid]
        if mine_q:
            behind = ", ".join(sorted({str(x.get("wid") or "?") for x in run}))
            return {"queued": True, "lane": str(name), "behind": behind, "running": len(mine_r)}
        if mine_r:
            hit = {"queued": False, "lane": str(name), "behind": "", "running": len(mine_r)}
    return hit


# ---------------------------------------------------------------- classification (pure)
SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
NET_WCHAN = re.compile(r"sk_wait|tcp_|inet_|unix_stream|sock|recv|wait_for_connect", re.I)
NET_COMM = {"curl", "wget", "ssh", "scp", "rsync", "nc", "ncat", "gh", "http", "aria2c"}


def _is_agent_itself(p: dict) -> bool:
    a = (p.get("args") or "").lower()
    c = (p.get("comm") or "").lower()
    return (c in ("claude",) or "aetheris.agent_runner" in a or "worker_sdk" in a
            or (c in ("node", "bun") and "claude" in a) or c in SHELLS)


def focus(procs: list[dict]) -> dict | None:
    """The process the agent is most likely waiting on: the newest one that is not the agent itself or a shell
    (else the newest of all)."""
    if not procs:
        return None
    tools = [p for p in procs if not _is_agent_itself(p)]
    pool = tools or procs
    return max(pool, key=lambda p: (p.get("start") or 0, p.get("pid") or 0))


def describe(p: dict | None) -> str:
    if not p:
        return "nothing running"
    st = {"R": "running", "S": "sleeping", "D": "in disk wait (D)", "T": "stopped (T)", "t": "stopped (t)",
          "Z": "zombie"}.get(p.get("state") or "", p.get("state") or "?")
    cmd = (p.get("args") or p.get("comm") or "?")[:80]
    return f"`{cmd}` at {p.get('cpu', 0):.0f}% CPU, {st}"


def classify(diag: dict) -> tuple[str, str]:
    """diag: {"capacity": str|None, "error": str|None, "procs": [..], "lane": lane_of(...)|None,
    "load_per_cpu": float, "progress_s": CPU seconds the agent's processes used since the last tick (None = first
    look), "last_step": str} -> (cause, what it is waiting on)."""
    if diag.get("capacity"):
        return "capacity", f"waiting to start: {diag['capacity']}"
    if diag.get("error"):
        return "unknown", f"its host could not be checked ({diag['error'][:120]})"
    procs = diag.get("procs") or []
    lane = diag.get("lane") or {}
    stopped = [p for p in procs if p.get("state") in ("T", "t")]
    if lane.get("queued") or stopped:
        what = f"queued behind lane {lane['lane']}" if lane.get("lane") else "a process stopped by the lanes governor"
        if lane.get("behind"):
            what += f" (behind {lane['behind']})"
        if stopped:
            what += f": {describe(focus(stopped))}"
        return "lane_queued", what
    busy_pct = float(S("busy_cpu_percent", 5) or 5)
    prog = diag.get("progress_s")
    hot = [p for p in procs if float(p.get("cpu") or 0) >= busy_pct]
    if hot or (prog is not None and prog >= float(S("progress_cpu_seconds", 30) or 30)):
        top = max(hot, key=lambda p: p.get("cpu") or 0) if hot else focus(procs)
        return "building", f"{describe(top)}" + (f"; {prog:.0f} CPU s since the last check" if prog else "")
    if not procs:
        return "no_process", "nothing of it runs on its host"
    f = focus(procs)
    disk = [p for p in procs if p.get("state") == "D"]
    if disk:
        return "disk", describe(focus(disk))
    lpc = float(diag.get("load_per_cpu") or 0)
    if [p for p in procs if p.get("state") == "R"] and lpc >= float(S("overload_per_cpu", 2.0) or 2.0):
        return "starved", f"{describe(f)}; the host is overloaded ({lpc:.1f} load per CPU)"
    if any((p.get("comm") or "") == "sleep" for p in procs) or re.search(r"\b(sleep|watch)\b",
                                                                         (f or {}).get("args") or ""):
        return "sleep_loop", f"a sleep/poll loop: {describe(f)}"
    if f and ((f.get("comm") or "") in NET_COMM or NET_WCHAN.search(f.get("wchan") or "")):
        return "network", f"the network: {describe(f)}"
    if f and not _is_agent_itself(f):
        return "idle", describe(f)
    last = (diag.get("last_step") or "").strip()
    return "idle", (f"its last tool call ({last[:100]})" if last else "nothing (no tool running, no output)")


def action_for(cause: str) -> str:
    if cause in LEAVE:
        return "leave"
    if cause in EXTEND:
        return "extend"
    if cause in RESTART_NOW:
        return "restart"
    return "nudge"


# ---------------------------------------------------------------- the tick
def _progress(prev: dict, procs: list[dict], hz: float) -> float | None:
    """CPU seconds the agent's processes used since the previous scan (pids seen both times + new ones)."""
    if not prev or "ticks" not in prev:
        return None
    old = prev.get("ticks") or {}
    used = 0
    for p in procs:
        t0 = old.get(str(p["pid"]))
        used += (p["ticks"] - t0) if t0 is not None and p["ticks"] >= t0 else p["ticks"]
    return used / max(1.0, hz)


def _title(project: str) -> str:
    from . import threads
    try:
        return threads.title(project)
    except Exception:
        return project


def candidates(manager) -> tuple[list, list]:
    """(working agents: a turn in flight here, waiting to start: a start blocked in capacity_wait)."""
    working, waiting = [], []
    for w in list(manager.workers.values()):
        sl = w.__dict__.get("_start_lock")
        if w.busy:
            working.append(w)
        elif sl is not None and sl.locked() and not w.proc_alive():
            waiting.append(w)
    return working, waiting


async def check(manager, a, act: bool = True, resume_fn=None, scan_fn=None, now: float | None = None) -> list[str]:
    """One stall pass. a: the tick's Audit (actions / info / alerts). resume_fn: proactive._resume (the restart
    goes through its guards and limits). scan_fn(on, wids) -> scan JSON (tests). -> the owner report lines."""
    if not enabled():
        return []
    now = time.time() if now is None else now
    lim = minutes() * 60
    state = db.kv_get(KV, {}) or {}
    working, waiting = candidates(manager)
    live = {w.id for w in working + waiting}
    for wid in [k for k in state if k not in live]:
        state.pop(wid, None)          # it produced output, finished or stopped: the episode is over
    due: list = []
    for w in working:
        la = float(getattr(w, "last_activity", 0) or now)
        st = state.get(w.id) or {}
        if st.get("la") is None or la > float(st["la"]) + 1:
            prev_ticks = st.get("ticks")
            # new output since the last look (or first seen working): a new episode. Its silence counts from the
            # later of its last output and this first look, so a turn just started (a resume, a send) is never
            # judged by the silence before it
            st = {"la": la, "seen": now}
            if prev_ticks:
                st["ticks"] = prev_ticks
        state[w.id] = st
        quiet_from = max(la, float(st.get("seen") or la))
        if now - quiet_from < lim or now < float(st.get("next") or 0):
            continue
        due.append(w)
    for w in waiting:
        st = state.setdefault(w.id, {})
        st.setdefault("wait_since", now)
        if now - float(st["wait_since"]) >= lim and now >= float(st.get("next") or 0):
            due.append(w)
    if not due:
        db.kv_set(KV, state)
        return []
    # one scan per host, only of the stalled agents there
    by_host: dict[str, tuple[dict, list]] = {}
    for w in due:
        if w in waiting:
            continue
        by_host.setdefault(w.wh()[0] or "", (w._on(), []))[1].append(w.id)
    scans: dict[str, dict] = {}
    for t, (on, wids) in by_host.items():
        scans[t] = await (scan_fn or scan_host)(on, wids)
    queue = sorted(waiting, key=lambda x: float((state.get(x.id) or {}).get("wait_since") or now))
    lines: list[str] = []
    for w in due:
        st = state[w.id]
        name = _title(w.project)
        if w in waiting:
            why = None
            try:
                why = await manager.capacity_reason(w)
            except Exception:
                pass
            pos = queue.index(w) + 1
            cause, what = "capacity", (f"waiting to start for {int((now - st['wait_since']) / 60)} min: "
                                       f"{why or 'its start is queued'} (place {pos} of {len(queue)})")
            silent = now - float(st["wait_since"])
            sc: dict = {}
        else:
            sc = scans.get(w.wh()[0] or "") or {"error": "not scanned"}
            procs = (sc.get("agents") or {}).get(w.id) or []
            lpc = float(sc.get("load1") or 0) / max(1, int(sc.get("cpus") or 1))
            prog = _progress(st, procs, float(sc.get("hz") or 100)) if not sc.get("error") else None
            if not sc.get("error"):
                st["ticks"] = {str(p["pid"]): p["ticks"] for p in procs}
            diag = {"error": sc.get("error"), "procs": procs, "lane": lane_of(sc.get("lanes"), w.id),
                    "load_per_cpu": lpc, "progress_s": prog, "last_step": getattr(w, "last_step", "")}
            cause, what = classify(diag)
            silent = now - float(st["la"])
        mins = int(silent / 60)
        host_ = (f"host load {float(sc.get('load1') or 0):.0f} on {int(sc.get('cpus') or 1)} CPUs, memory "
                 f"{float(sc.get('mem_percent') or 0):.0f}%" if sc and not sc.get("error") else "")
        last = (getattr(w, "last_step", "") or "").strip()
        diag_line = (f"{name} ({w.id}): no output for {mins} min; waiting on {what}"
                     + (f"; last tool call {mins} min ago: {last[:100]}" if last and cause != "capacity" else "")
                     + (f"; {host_}" if host_ else ""))
        act_ = action_for(cause)
        done = ""
        if not act:
            a.info.append("stalled: " + diag_line + f" (would {act_})")
            continue
        if act_ in ("leave", "extend"):
            st["next"] = now + lim
            done = ("left alone (its build is making CPU progress; checked again in "
                    f"{int(lim / 60)} min)" if act_ == "extend" else "left alone")
            db.audit("aetheris", f"stall_{act_}", f"{w.id} ({w.project}) {cause}: {diag_line}"[:900])
            a.info.append(f"stalled: {diag_line}; {done}")
        elif act_ == "nudge" and not st.get("nudged"):
            what_short = what[:140]
            try:
                await w.send(NUDGE_TEXT.format(name=config.NAME, mins=mins, what=what_short))
                st["nudged"], st["next"] = now, now + lim
                done = "nudged it"
                db.audit("aetheris", "stall_nudge", f"{w.id} ({w.project}) {cause}: {diag_line}"[:900])
                a.actions.append(f"nudged the agent in thread '{name}': {diag_line}")
            except Exception as e:
                done = f"the nudge failed ({type(e).__name__})"
                db.audit("aetheris", "stall_nudge_failed", f"{w.id} ({w.project}): {type(e).__name__}: {e}"[:400])
                a.alerts.append(f"thread '{name}' is stalled and the nudge failed: {diag_line}")
        else:   # restart: no process at all, or still stalled stall.minutes after the nudge
            reason = ("still stalled after the nudge" if st.get("nudged") else cause)
            db.audit("aetheris", "stall_restart", f"{w.id} ({w.project}) {reason}: {diag_line}"[:900])
            ok = False
            try:
                await w.halt(f"stalled: no output for {mins} min ({cause})")
                if resume_fn is not None:
                    ok = await resume_fn(w, f"stalled: no output for {mins} min, {what[:100]}", a, manager,
                                         prompt=RESTART_NOTE.format(name=config.NAME, mins=mins, what=what[:140]))
            except Exception as e:
                db.audit("aetheris", "stall_restart_failed", f"{w.id} ({w.project}): {type(e).__name__}: {e}"[:400])
            done = ("restarted it in the same session" if ok else
                    "stopped it; the restart did not go through (the audit retries it)")
            if not ok:
                a.alerts.append(f"thread '{name}' was stalled ({diag_line}); {done}")
            state.pop(w.id, None)
            st = {}
        if st:
            state[w.id] = st
        sig = f"{cause}:{done.split(' (')[0]}"
        if st.get("reported") != sig:
            if st:
                st["reported"] = sig
            lines.append(f"{name}: {diag_line.split(': ', 1)[1]}; {done}")
    db.kv_set(KV, state)
    return lines


# ---------------------------------------------------------------- the owner report
def report_owner(lines: list[str]) -> str:
    """One owner message per tick for every stalled / orphaned agent handled (events, batched). Nothing while the
    owner's hold is on (audited only); the tick's summary still has it."""
    lines = [x for x in lines if x]
    if not lines or not bool(S("report", True)):
        return ""
    text = format_report(lines)
    from . import events, hold
    if hold.active():
        db.audit("aetheris", "owner_event_held:stall", text[:400])
        return ""
    events.stall_report(text)
    return text


def format_report(lines: list[str]) -> str:
    if len(lines) == 1:
        return "Stuck agent: " + lines[0]
    shown = lines[:8] + ([f"…and {len(lines) - 8} more (in the audit log)"] if len(lines) > 8 else [])
    return "Stuck or cut-off agents:\n" + "\n".join(f"• {x}" for x in shown)
