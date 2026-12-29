"""Find and kill the REAL agent processes on a host by scanning it, never by trusting our records.

Records go stale (a host reboot, a restored DB, a crash between a start and its bookkeeping): "Stop all agents"
used to walk only manager.workers, so with stale records it stopped nothing while dozens of agent processes kept
the worker host at load 400 (2026-12-25). This module looks at what actually runs there:

  * the systemd --user units `aetheris-agent-<wid>-<gen>` (aetheris.agent_runner) and every process in their
    cgroups (cargo, rustc, node, gradle, emulators, subagent worktree shells ... a daemonized child stays in it);
  * every process carrying AETHERIS_WORKER_ID in its environment (/proc/*/environ, readable for our own user);
  * every `claude` process Aetheris started (`-n <name>-...`, or `--mcp-config /tmp/aetheris-...`);
  * what agents started OUTSIDE the agents' slice (aetheris.lanes): job units `aetheris-job-<wid>-*` (heavy jobs
    the lanes enforcer moved into a lane slice, and the agents' own systemd-run units, named and tagged by the
    lanes shim), units the shim recorded as an agent's (same InvocationID), and every process in a
    `run-p<pid>-i<n>.scope` whose <pid> is an agent's;
  * and all descendants of those.

A unit outside the agents' slice whose processes are ALL one agent's (an escaped run-p scope, a tagged service) is
killed as a unit too; a unit holding anything else never is (only its agent processes are).

Never included: the scanning process and its ancestors (the ssh session, the brain's shell), the Aetheris brain
service itself (`-m aetheris.main` or its aetheris.service cgroup, unless a process there is agent-tagged), pid 1,
systemd, sshd, and the desktop session (compositor, shell, display manager, dbus, audio).

One POSIX shell + python3 snippet runs the whole scan (or scan, SIGKILL, unit kill/stop, wait, re-scan) on the
host in a single round trip:

    scan_cmd()  -> JSON lines {"kind": "proc", pid, ppid, unit, wid, comm, cmd} and {"kind": "unit", unit, wid,
                   active} (a unit with no process left still shows)
    kill_cmd()  -> one JSON line {"units", "killed", "left", "units_left", "by_wid"}

    await scan(target)            target "" = this machine, else an ssh target (host.sh)   -> [proc dicts]
    await kill_agents(target, exclude_wids=(), only_wids=None)
        -> {"host", "label", "units", "killed", "left", "units_left", "by_wid", "error"?}
    await kill_everywhere(exclude_wids=())   every worker host in parallel, each bounded (~10 s) -> [results]
    await scan_everywhere()                  the same hosts, scan only -> [{"host", "label", "procs", "units"}]

Under pytest the real host is never touched unless the call is restricted to test wids (only_wids all starting
with "zz"): an unrestricted kill on a developer's machine would end their own live agents and session.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex

from . import config

log = logging.getLogger("aetheris.procscan")

SCAN_TIMEOUT_S = 10.0
KILL_WAIT_S = 3.0
SLICE = "aetheris-agents.slice"

# Runs on the host (python3, stdlib only). argv: MODE [--only a,b] [--exclude c,d] [--names x,y] [--wait S]
HOST_PY = r'''
import json, os, re, signal, subprocess, sys, time
a = sys.argv[1:]
mode = a[0] if a else "scan"
def opt(k, d=""):
    return a[a.index(k) + 1] if k in a and a.index(k) + 1 < len(a) else d
def lst(k):
    return [x for x in opt(k).split(",") if x]
ONLY, EXCL, NAMES = set(lst("--only")), set(lst("--exclude")), lst("--names") or ["aetheris"]
WAIT = float(opt("--wait", "3") or 3)
UNIT = re.compile(r"(aetheris-agent-([A-Za-z0-9_]+)-([0-9]+)\.service)")
JOB = re.compile(r"(aetheris-job-([A-Za-z0-9_]+)-[A-Za-z0-9_.@-]*?\.(?:service|scope))")
RUNP = re.compile(r"run-p([0-9]+)-i[0-9]+\.scope")
UNITX = re.compile(r"/([^/]+\.(?:service|scope))(?=/|$)")
MCP = re.compile(r"(?:^|/)(?:aetheris-)?([A-Za-z0-9_]+)-mcp\.json$")
DESK = {"systemd", "(sd-pam)", "sshd", "sshd-session", "sshd-auth", "login", "agetty", "sddm", "sddm-helper",
        "gdm", "gdm-session-wor", "gdm-wayland-ses", "lightdm", "Xorg", "Xwayland", "kwin_wayland", "kwin_x11",
        "kwin_wayland_wr", "plasmashell", "ksmserver", "kded5", "kded6", "startplasma-way", "startplasma-x11",
        "plasma_session", "gnome-shell", "gnome-session-b", "gnome-session-c", "mutter", "dbus-daemon",
        "dbus-broker", "dbus-broker-lau", "pipewire", "pipewire-pulse", "wireplumber", "pulseaudio",
        "xdg-desktop-por", "xdg-document-po", "xdg-permission-", "polkitd", "systemd-logind"}
def rd(p):
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return b""
def registry():
    """{unit: wid} the lanes shim recorded (aetheris/lanes.py: units an agent started from its own unit files),
    only while the unit still runs the recorded invocation."""
    d = os.path.join(os.environ.get("AETHERIS_LANES_DIR") or os.path.expanduser("~/.cache/aetheris-lanes"), "units")
    recs = {}
    try:
        names = os.listdir(d)
    except OSError:
        names = []
    for n in names:
        try:
            r = json.loads(rd(os.path.join(d, n)) or b"{}")
            w = re.sub(r"[^A-Za-z0-9_]", "", str(r.get("wid") or ""))
            if r.get("unit") and r.get("invocation") and w:
                recs[str(r["unit"])] = (w, str(r["invocation"]))
        except (ValueError, AttributeError):
            continue
    if not recs:
        return {}
    try:
        o = subprocess.run(["systemctl", "--user", "show", "-p", "Id", "-p", "InvocationID", "--", *recs],
                           capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return {}
    cur = {}
    for b in o.split("\n\n"):
        kv = dict(x.split("=", 1) for x in b.splitlines() if "=" in x)
        if kv.get("Id"):
            cur[kv["Id"]] = kv.get("InvocationID", "")
    return {u: w for u, (w, inv) in recs.items() if cur.get(u) == inv}
REG = registry()
def unit_wid(u):
    m = UNIT.fullmatch(u) or JOB.fullmatch(u)
    return m.group(2) if m else REG.get(u, "")
def procs():
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        st = rd("/proc/%s/stat" % d).decode("utf-8", "replace")
        if ")" not in st:
            continue
        comm = st[st.find("(") + 1:st.rfind(")")]
        f = st[st.rfind(")") + 1:].split()
        if len(f) < 2 or f[0] in ("Z", "X"):
            continue
        argv = [x.decode("utf-8", "replace") for x in rd("/proc/%s/cmdline" % d).split(b"\0") if x]
        cg = rd("/proc/%s/cgroup" % d).decode("utf-8", "replace")
        env = rd("/proc/%s/environ" % d)
        wid = ""
        for e in env.split(b"\0"):
            if e.startswith(b"AETHERIS_WORKER_ID="):
                wid = e[19:].decode("utf-8", "replace")
                break
        m = UNIT.search(cg) or JOB.search(cg)
        us = UNITX.findall(cg)
        cu = us[-1] if us else ""
        unit, uwid = (m.group(1), m.group(2)) if m else ((cu, REG[cu]) if cu in REG else ("", ""))
        out[int(d)] = {"pid": int(d), "ppid": int(f[1]), "comm": comm, "argv": argv, "cg": cg, "cu": cu,
                       "envwid": wid, "unit": unit, "uwid": uwid}
    return out
def claude_wid(argv):
    """'' = not an Aetheris claude; else its wid (or '?' when the wid can't be read)."""
    if not argv:
        return ""
    head = " ".join(os.path.basename(x) for x in argv[:2])
    if "claude" not in head and "cli.js" not in head:
        return ""
    ours, wid = False, ""
    for i, x in enumerate(argv[:-1]):
        v = argv[i + 1]
        if x == "-n" and any(v.startswith(n + "-") for n in NAMES):
            ours = True
        if x == "--mcp-config":
            if v.startswith("/tmp/aetheris-"):
                ours = True
            m = MCP.search(v)
            if m:
                wid = m.group(1)
    return (wid or "?") if ours else ""
def units():
    try:
        r = subprocess.run(["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--no-pager",
                            "aetheris-agent-*", "aetheris-job-*", *REG], capture_output=True, text=True, timeout=5)
    except Exception:
        return {}
    out = {}
    for ln in r.stdout.splitlines():
        p = ln.split()
        if len(p) >= 4 and unit_wid(p[0]):
            out[p[0]] = p[2]
    return out
def scan():
    P = procs()
    me = os.getpid()
    prot = set()
    x = me
    while x > 0 and x not in prot:
        prot.add(x)
        x = P[x]["ppid"] if x in P else 0
    for p in P.values():
        brain = any("aetheris.main" in y for y in p["argv"][:4]) or (
            "/aetheris.service" in p["cg"] and not p["envwid"] and not p["unit"])
        if brain or p["pid"] == 1 or p["comm"] in DESK:
            prot.add(p["pid"])
            if brain:   # and its ancestors (a wrapper shell, systemd)
                y = p["ppid"]
                while y > 0 and y in P and y not in prot:
                    prot.add(y)
                    y = P[y]["ppid"]
    kids = {}
    for p in P.values():
        kids.setdefault(p["ppid"], []).append(p["pid"])
    cws = {p["pid"]: claude_wid(p["argv"]) for p in P.values()}
    for p in P.values():   # a run-p<pid> scope (systemd-run --scope) whose <pid> is an agent's
        m = RUNP.search(p["cg"])
        q = P.get(int(m.group(1))) if m else None
        if q and q is not p and not p["unit"] and (q["envwid"] or q["unit"]):
            p["uwid"] = q["envwid"] or q["uwid"]
            p["unit"] = p["unit"] or "?"
    todo = [p["pid"] for p in P.values() if p["unit"] or p["envwid"] or cws[p["pid"]]]
    chosen = set()
    while todo:
        pid = todo.pop()
        if pid in chosen or pid in prot or pid not in P:
            continue
        chosen.add(pid)
        todo.extend(kids.get(pid, []))
    def own(pid):   # the agent id a process says it belongs to by itself: its environment, else its claude flags
        p = P[pid]
        return p["envwid"] or (cws[pid] if cws[pid] not in ("", "?") else "")
    sel = {}
    for pid in chosen:
        p, w, unit, x = P[pid], "", P[pid]["unit"], pid
        while x in chosen and not w:   # the nearest self-declared id up the selected tree, else the unit's
            w, unit = own(x), unit or P[x]["unit"]
            x = P[x]["ppid"]
        w = w or p["uwid"]
        sel[pid] = {"kind": "proc", "pid": pid, "ppid": p["ppid"], "unit": unit, "wid": w, "comm": p["comm"],
                    "cmd": " ".join(p["argv"])[:300]}
    for s in sel.values():
        if s["unit"] == "?":
            s["unit"] = ""
    # a unit (an escaped run-p scope, a service started with the agent's tag) whose processes are ALL the agent's:
    # its cgroup is killed too; a unit shared with anything else never is
    cu_all = {}
    for p in P.values():
        if p["cu"]:
            cu_all.setdefault(p["cu"], set()).add(p["pid"])
    for s in sel.values():
        cu = P[s["pid"]]["cu"]
        if not s["unit"] and cu and s["wid"] and cu_all.get(cu, set()) <= set(sel) and \
                len({sel[x]["wid"] for x in cu_all[cu]}) == 1:
            s["unit"] = cu
    keep = lambda w: (w in ONLY if ONLY else True) and w not in EXCL
    procs_ = [s for s in sel.values() if keep(s["wid"])]
    us = units()
    for s in procs_:
        if s["unit"] and s["unit"] not in us:
            us[s["unit"]] = "active"
    ulist = []
    own_units = {s["unit"]: s["wid"] for s in procs_ if s["unit"]}
    for u, act in sorted(us.items()):
        w = unit_wid(u) or own_units.get(u, "")
        if keep(w):
            ulist.append({"kind": "unit", "unit": u, "wid": w, "active": act})
    return procs_, ulist
def alive(pid):
    st = rd("/proc/%d/stat" % pid).decode("utf-8", "replace")
    return bool(st) and st[st.rfind(")") + 1:].split()[:1] not in (["Z"], ["X"])
LIVE = ("active", "activating", "deactivating", "reloading", "refreshing")
if mode == "scan":
    ps, us = scan()
    for x in ps + us:
        print(json.dumps(x))
    sys.exit(0)
ps, us = scan()
def enabled(u):
    try:
        r = subprocess.run(["systemctl", "--user", "is-enabled", u], capture_output=True, text=True, timeout=4)
        return r.stdout.strip() in ("enabled", "enabled-runtime", "static", "linked", "alias")
    except Exception:
        return False
# units an agent installed as part of its work (a daily timer, a watcher, a CI runner) are the owner's, not the
# agent's process: never stopped or killed here (live 12-28: archiving stopped inbox-cleaner.timer, ha-watch.timer,
# p515-watch.timer and a GitHub runner). Only the agent's own units (aetheris-agent-*, aetheris-job-*, its ssh
# session scopes) and their processes go.
PROTECTED = set(u["unit"] for u in us if not u["unit"].startswith(("aetheris-agent-", "aetheris-job-", "session-"))
                and (u["unit"].endswith(".timer") or enabled(u["unit"])))
us = [u for u in us if u["unit"] not in PROTECTED]
ps = [p for p in ps if p.get("unit") not in PROTECTED]
pids = [p["pid"] for p in ps]
for sig in (signal.SIGSTOP, signal.SIGKILL):   # freeze first: nothing forks a new child between the two passes
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass
killed = [p for p in pids if p not in (os.getpid(),)]
names = [u["unit"] for u in us]
for u in names:
    try:
        subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", u], capture_output=True, timeout=4)
    except Exception:
        pass
if names:
    try:
        subprocess.run(["systemctl", "--user", "stop", *names], capture_output=True, timeout=5)
    except Exception:
        pass
t0 = time.time()
while time.time() - t0 < WAIT and any(alive(p) for p in killed):
    time.sleep(0.1)
ps2, us2 = scan()
by = {}
for p in ps:
    by[p["wid"] or "?"] = by.get(p["wid"] or "?", 0) + 1
print(json.dumps({"units": names, "protected": sorted(PROTECTED), "killed": killed,
                  "left": sorted(set(p["pid"] for p in ps2) | set(p for p in killed if alive(p))),
                  "units_left": [u["unit"] for u in us2 if u["active"] in LIVE], "by_wid": by}))
'''

_WID_RX = re.compile(r"[^A-Za-z0-9_]")


def _clean(ids) -> list[str]:
    return [w for w in (_WID_RX.sub("", str(x)) for x in (ids or [])) if w]


def _names() -> list[str]:
    out = ["aetheris"]
    n = re.sub(r"[^a-z0-9_-]", "", str(getattr(config, "NAME", "") or "").lower())
    if n and n not in out:
        out.append(n)
    return out


def _cmd(mode: str, only_wids=None, exclude_wids=(), wait: float = KILL_WAIT_S) -> str:
    args = [mode, "--names", ",".join(_names()), "--wait", str(wait)]
    if only_wids is not None:
        args += ["--only", ",".join(_clean(only_wids)) or "-"]   # "-" matches no wid: an empty restriction is none
    ex = _clean(exclude_wids)
    if ex:
        args += ["--exclude", ",".join(ex)]
    return ("command -v python3 >/dev/null 2>&1 || { echo '{\"error\": \"no python3 on the host\"}'; exit 0; }; "
            "exec python3 -c " + shlex.quote(HOST_PY) + " " + " ".join(shlex.quote(x) for x in args))


def scan_cmd(only_wids=None, exclude_wids=()) -> str:
    """The host-side scan: prints one JSON line per agent process ({"kind": "proc", pid, ppid, unit, wid, comm,
    cmd}) and per agent unit ({"kind": "unit", unit, wid, active})."""
    return _cmd("scan", only_wids, exclude_wids)


def kill_cmd(include: str = "all", exclude_wids=(), only_wids=None, wait: float = KILL_WAIT_S) -> str:
    """The host-side kill: SIGSTOP+SIGKILL every scanned agent process (whole trees), `systemctl --user kill
    --signal=KILL` and `stop` each agent unit (the cgroup kill takes whatever the scan missed), wait up to `wait`
    s, re-scan. Prints {"units", "killed", "left", "units_left", "by_wid"}. include: "all" (every agent) or a
    comma-separated list of wids (the same as only_wids)."""
    if only_wids is None and include and include != "all":
        only_wids = [x for x in include.split(",") if x.strip()]
    return _cmd("kill", only_wids, exclude_wids, wait)


async def _run(target: str, cmd: str, timeout: float) -> tuple[int, str]:
    from . import host
    return await host.sh(cmd, max(1, int(timeout + 0.999)), target=target)


_REAL_RUN = _run


def _refused(only_wids) -> bool:
    """Under pytest a real host call must be restricted to test wids ("zz..."): never the developer's agents."""
    if globals()["_run"] is not _REAL_RUN or not os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    ids = _clean(only_wids) if only_wids is not None else []
    return not ids or not all(w.startswith("zz") for w in ids)


def _lines(out: str) -> list[dict]:
    res = []
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            if isinstance(d, dict):
                res.append(d)
    return res


def label(target: str) -> str:
    for t, lab in hosts():
        if t == target:
            return lab
    return target or "this machine"


async def scan_full(target: str, only_wids=None, exclude_wids=(), timeout: float | None = None) -> dict:
    """-> {"host", "label", "procs": [...], "units": [...], "error"?}"""
    timeout = float(timeout or config.get("workers.scan_timeout_s") or SCAN_TIMEOUT_S)
    res: dict = {"host": target, "label": label(target), "procs": [], "units": []}
    if _refused(only_wids):
        res["error"] = "refused under tests (restrict to zz* wids)"
        return res
    try:
        rc, out = await asyncio.wait_for(_run(target, scan_cmd(only_wids, exclude_wids), timeout), timeout + 2)
    except asyncio.TimeoutError:
        res["error"] = "timeout"
        return res
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"[:200]
        return res
    ds = _lines(out)
    if not ds and rc != 0:
        res["error"] = f"scan failed (rc {rc}): {(out or '').strip()[-200:]}"
    for d in ds:
        if d.get("error"):
            res["error"] = str(d["error"])
        elif d.get("kind") == "unit":
            res["units"].append(d)
        elif "pid" in d:
            res["procs"].append(d)
    return res


async def scan(target: str, only_wids=None, exclude_wids=()) -> list[dict]:
    """The agent processes really running on target ("" = this machine): [{pid, ppid, unit, wid, comm, cmd}]."""
    return (await scan_full(target, only_wids, exclude_wids))["procs"]


async def kill_agents(target: str, exclude_wids=(), only_wids=None, timeout: float | None = None) -> dict:
    """SIGKILL every agent process tree on target and kill+stop every agent unit, then re-scan and report what is
    left, honestly. only_wids restricts it to those agents (stop one agent; tests).
    -> {"host", "label", "units", "killed", "left", "units_left", "by_wid", "error"?}"""
    timeout = float(timeout or config.get("workers.scan_timeout_s") or SCAN_TIMEOUT_S)
    res: dict = {"host": target, "label": label(target), "units": [], "killed": [], "left": [], "units_left": [],
                 "by_wid": {}}
    if _refused(only_wids):
        res["error"] = "refused under tests (restrict to zz* wids)"
        return res
    try:
        rc, out = await asyncio.wait_for(_run(target, kill_cmd(exclude_wids=exclude_wids, only_wids=only_wids),
                                              timeout), timeout + 2)
    except asyncio.TimeoutError:
        res["error"] = "timeout"
        return res
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"[:200]
        return res
    ds = [d for d in _lines(out) if "killed" in d or "error" in d]
    if not ds:
        res["error"] = f"no report from the host (rc {rc}): {(out or '').strip()[-200:]}"
        return res
    d = ds[-1]
    if d.get("error"):
        res["error"] = str(d["error"])
        return res
    for k in ("units", "killed", "left", "units_left"):
        res[k] = list(d.get(k) or [])
    res["by_wid"] = dict(d.get("by_wid") or {})
    return res


def hosts() -> list[tuple[str, str]]:
    """(ssh target, label) of every host agents may run on: the worker host (and the primary while failed over),
    the failover standby, the placement hosts. "" = this machine. Deduplicated, the worker host first."""
    out: list[tuple[str, str]] = []

    def add(t, lab):
        t = str(t or "")
        if all(t != x for x, _ in out):
            out.append((t, lab))
    ws = str(getattr(config, "WORKSTATION", "") or "the worker host")
    try:
        from . import failover
        standby = str(config.get("workers.standby.host") or "")
        if failover.on_standby():
            add(failover.PRIMARY_HOST, ws)
            add(config.WORKER_HOST, "the standby")
        else:
            add(config.WORKER_HOST, ws)
        if standby:
            add(standby, "the standby")
    except Exception:
        add(config.WORKER_HOST, ws)
    try:
        from . import placement
        for h in placement.hosts().values():
            if h.enabled and not h.default:
                add(h.target, h.label)
    except Exception:
        log.exception("placement hosts")
    return out


async def kill_everywhere(exclude_wids=(), only_wids=None, timeout: float | None = None) -> list[dict]:
    """kill_agents on every agent host in parallel, each bounded to ~timeout s. -> [result per host]"""
    hs = hosts()
    res = await asyncio.gather(*(kill_agents(t, exclude_wids, only_wids, timeout) for t, _ in hs),
                               return_exceptions=True)
    out = []
    for (t, lab), r in zip(hs, res):
        if isinstance(r, BaseException):
            r = {"host": t, "units": [], "killed": [], "left": [], "units_left": [], "by_wid": {},
                 "error": f"{type(r).__name__}: {r}"[:200]}
        r["label"] = lab
        out.append(r)
    return out


async def scan_everywhere(only_wids=None, exclude_wids=(), timeout: float | None = None) -> list[dict]:
    hs = hosts()
    res = await asyncio.gather(*(scan_full(t, only_wids, exclude_wids, timeout) for t, _ in hs),
                               return_exceptions=True)
    out = []
    for (t, lab), r in zip(hs, res):
        if isinstance(r, BaseException):
            r = {"host": t, "procs": [], "units": [], "error": f"{type(r).__name__}: {r}"[:200]}
        r["label"] = lab
        out.append(r)
    return out


def agents_found(scans: list[dict]) -> dict[str, list[str]]:
    """{label: sorted agent ids} from scan_everywhere ("?" = processes whose agent can't be told)."""
    out: dict[str, list[str]] = {}
    for s in scans:
        ids = {u.get("wid") or "?" for u in s.get("units") or []} | {p.get("wid") or "?" for p in s.get("procs") or []}
        if ids:
            out[s.get("label") or s.get("host") or "?"] = sorted(ids)
    return out


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _pl(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 'es' if word.endswith('ss') else 's'}"


def summary(results: list[dict]) -> str:
    """One honest sentence per host from kill_everywhere results."""
    bits = []
    for r in results:
        lab = r.get("label") or r.get("host") or "this machine"
        if r.get("error"):
            bits.append(f"{_cap(lab)}: couldn't check ({r['error']}).")
            continue
        k, u, left = len(r.get("killed") or []), len(r.get("units") or []), len(r.get("left") or [])
        ul = len(r.get("units_left") or [])
        if not k and not u and not left:
            bits.append(f"{_cap(lab)}: none running.")
            continue
        s = f"Stopped {_pl(k, 'process')} in {_pl(u, 'agent unit')} on {lab}; {left} left"
        if ul:
            s += f" ({_pl(ul, 'unit')} still up)"
        bits.append(s + ".")
    return " ".join(bits)
