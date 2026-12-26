"""Heavy-process lanes: agents' heavy jobs run capped, queued and at a low priority, on every worker host.

Why: agents run in aetheris-agents.slice with per-agent caps (aetheris.agent_runner), but they escaped it by
starting their heavy jobs with `systemd-run --user` (blender / UnrealEditor in app.slice/run-p<pid>-i<n>.scope,
emulators as app.slice/<name>.service): no caps applied there, Stop all didn't see them, and three emulators, two
editors and a pile of blenders took the workstation to load 400.

Design (systemd 25x+; verified on 262):

  * Lanes. Each lane (config lanes.lanes: emulator, unreal, blender, gradle, java_server, browser) is a user slice
    aetheris-lane-<lane>.slice under aetheris.slice/aetheris-lane.slice, with a low CPUWeight (the parent's 10 vs
    aetheris-agents.slice's 50: the agents' light work and the desktop always win), MemoryHigh/MemoryMax and an
    IOWeight. The slice files are written to ~/.config/systemd/user/ (+ daemon-reload when they differ). IOWeight
    only acts when the io controller is delegated to user@.service and the disk has an io scheduler with weights
    (bfq); otherwise it is accepted and ignored, like the user manager's default.
  * Caps. At most `cap` jobs per lane run at once, and at most groups.<g> across the lanes sharing a group (unreal
    and blender share "3d": 1). A job is one heavy process tree: the top-most matching process (an `emulator`, its
    qemu-system-* child and all their descendants are one emulator; `companions` such as netsimd go to the lane but
    never count). Over a cap the NEWEST extra agent job is SIGSTOPped (queued) and SIGCONTed when a slot frees
    (oldest queued first). A job idle for idle_s (under idle_cpu_percent of one core) lends its slot (an idle Gradle
    daemon holds no CPU). Lanes with queue: false (gradle, browser by default: a stopped daemon or browser makes the
    Gradle client / Playwright time out and fail the build, which costs more than it saves) are capped by their
    slice only and over-cap is reported, never stopped. When the enforcer stops (or lanes are disabled) every job it
    stopped is resumed.
  * Ownership, decided per process, and NOTHING that isn't an agent's is ever moved or signalled (unknown = left
    alone): AETHERIS_WORKER_ID in its environment; or its cgroup is an agent unit (aetheris-agents.slice/
    aetheris-agent-<wid>-<gen>.service) or a job unit (aetheris-job-<wid>-*.scope/.service, created here or by the
    shim); or a unit the systemctl shim recorded for that agent (same InvocationID); or a run-p<pid>-i<n>.scope
    whose <pid> is an agent's; or an ancestor that is an agent's. The owner's own UnrealEditor/blender/emulators/
    Brave carry none of these.
  * Moving. An agent-owned heavy job outside the lane slices is moved, with its descendants that share its cgroup,
    into a new delegated scope aetheris-job-<wid>-<lane>-<pid>.scope in the lane slice: D-Bus StartTransientUnit
    with PIDs= (busctl; the processes keep running, only their cgroup changes). Delegate=yes lets processes forked
    in the meantime follow with AttachProcessesToUnit (refused on non-delegated units). A running unit's Slice=
    can't be changed, so this is the way to move one. The scope BindsTo= the agent's unit (bind_to_agent; not for
    gradle, whose daemons serve every agent's builds): when the agent ends, so does its emulator, as it did while
    it lived inside the agent's unit. An escaped service whose main process moved stays known to systemd
    (`systemctl --user stop soak-emu` still ends it).
  * The shim (install_shim; agent_runner puts ~/.cache/aetheris-agents/bin first on every agent's PATH):
    `systemd-run --user ...` from an agent gets --slice=<its lane> (or aetheris-agents.slice), --setenv=
    AETHERIS_WORKER_ID=<wid>, a unit name aetheris-job-<wid>-<lane|run>-<rand> when it gave none, and BindsTo/After
    its agent unit (AETHERIS_LANES_KEEP=1 on the call: no binding, for something the owner asked to keep running).
    Its own --slice / --slice-inherit / -p Slice= are dropped: it can't escape. `systemctl --user start|restart
    <unit>` of a unit file the agent wrote (fragment newer than the agent's start) is recorded with its
    InvocationID in ~/.cache/aetheris-lanes/units/, so the enforcer and Stop all (aetheris.procscan) know it is the
    agent's. Not covered: an agent calling /usr/bin/systemd-run by its full path (the enforcer still finds a
    --scope run by its inherited environment; a service started that way carries no tag and is left alone).

Files: ~/.cache/aetheris-lanes/state.json (what the brain reads: per lane cap, running, queued, over_cap, foreign
counts; written every pass), lanes.log (one audit line per move / queue / resume, also on stdout = the journal),
units/ (the shim's records). Config: the lanes block of config.yaml (aetheris.config DEFAULTS), overridden by
~/.config/aetheris/lanes.json (self-deploy writes the brain's lanes block there on every worker host).

  python -m aetheris.lanes enforce [--once] [--dry-run]
                                                 the enforcer (deploy/aetheris-lanes.service runs it every interval_s);
                                                 --dry-run changes nothing, it logs what it would do
  python -m aetheris.lanes status                print state.json
  python -m aetheris.lanes classify CMD...       which lane a command would run in
  python -m aetheris.lanes install-shim          write the PATH shim (agent_runner does it at every agent start)

Install on a worker host: self-deploy does it (deploy/aetheris-lanes.service -> ~/.config/systemd/user/, enable,
restart). By hand: cp deploy/aetheris-lanes.service ~/.config/systemd/user/ && systemctl --user daemon-reload &&
systemctl --user enable --now aetheris-lanes. Stdlib only (the shim runs it in every agent's systemd-run call).
"""
from __future__ import annotations

import copy
import fnmatch
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
STATE_DIR = Path(os.environ.get("AETHERIS_LANES_DIR") or HOME / ".cache/aetheris-lanes")
AGENT_DIR = Path(os.environ.get("AETHERIS_AGENT_DIR") or HOME / ".cache/aetheris-agents")
UNIT_DIR = Path(os.environ.get("AETHERIS_SYSTEMD_USER_DIR") or HOME / ".config/systemd/user")
OVERRIDE_FILE = Path(os.environ.get("AETHERIS_LANES_FILE") or HOME / ".config/aetheris/lanes.json")
AGENTS_SLICE = "aetheris-agents.slice"
PARENT_SLICE = "aetheris-lane.slice"
LANE_CG = "/aetheris-lane.slice/"
HEADER = "# Written by aetheris.lanes from config lanes.* (see aetheris/lanes.py); edit the config, not this file."
LOG_MAX = 1 << 20

AGENT_UNIT_RX = re.compile(r"aetheris-agent-([A-Za-z0-9_]+)-([0-9]+)\.service")
JOB_UNIT_RX = re.compile(r"aetheris-job-([A-Za-z0-9_]+)-[A-Za-z0-9_.@-]*?\.(?:service|scope)")
RUNP_RX = re.compile(r"run-p([0-9]+)-i[0-9]+\.scope")
UNIT_RX = re.compile(r"/([^/]+\.(?:service|scope))(?=/|$)")
_WID = re.compile(r"[^A-Za-z0-9_]")
_VAL = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?[KMGT%]?|infinity)$")
CLK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def clean_wid(w) -> str:
    return _WID.sub("", str(w or ""))[:64]


def sname(lane: str) -> str:
    """A lane name as it appears in unit names: [a-z0-9_] (a '-' would nest the slice one level deeper)."""
    return re.sub(r"[^a-z0-9_]", "_", str(lane).lower())[:32] or "lane"


def lane_slice(lane: str) -> str:
    return f"aetheris-lane-{sname(lane)}.slice"


# ---------- config

def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(base: dict | None = None) -> dict:
    """config lanes.* (aetheris.config: DEFAULTS < config.yaml) < ~/.config/aetheris/lanes.json."""
    if base is None:
        try:
            from aetheris import config as _config
            base = _config.get("lanes") or {}
        except Exception:
            base = {}
    cfg = copy.deepcopy(base) if isinstance(base, dict) else {}
    try:
        over = json.loads(OVERRIDE_FILE.read_text())
        if isinstance(over, dict):
            cfg = _merge(cfg, over)
    except (OSError, ValueError):
        pass
    return cfg


@dataclass
class Lane:
    name: str
    cap: int = 0                     # 0 = no cap
    group: str = ""
    queue: bool = True
    bind: bool = True
    match: list = field(default_factory=list)        # [(exe glob, arg glob | None)]
    companions: list = field(default_factory=list)
    props: dict = field(default_factory=dict)        # slice properties

    @property
    def slice(self) -> str:
        return lane_slice(self.name)


def _pat(s: str):
    s = str(s).strip()
    if not s:
        return None
    exe, _, arg = s.partition(" ")
    return exe.lower(), (arg.strip().lower() or None)


def _props(d: dict) -> dict:
    out = {}
    for key, prop in (("cpu_weight", "CPUWeight"), ("io_weight", "IOWeight"), ("memory_high", "MemoryHigh"),
                      ("memory_max", "MemoryMax"), ("tasks_max", "TasksMax")):
        v = d.get(key)
        if v not in (None, "", 0, "0") and _VAL.match(str(v)):
            out[prop] = str(v)
    return out


def lanes_of(cfg: dict) -> list[Lane]:
    out = []
    lq, lb = bool(cfg.get("queue", True)), bool(cfg.get("bind_to_agent", True))
    for name, d in (cfg.get("lanes") or {}).items():
        if not isinstance(d, dict) or d.get("enabled") is False:
            continue
        try:
            cap = max(0, int(d.get("cap") or 0))
        except (TypeError, ValueError):
            cap = 0
        out.append(Lane(name=str(name), cap=cap, group=str(d.get("group") or ""),
                        queue=lq and bool(d.get("queue", True)), bind=lb and bool(d.get("bind_to_agent", True)),
                        match=[p for p in map(_pat, d.get("match") or []) if p],
                        companions=[p for p in map(_pat, d.get("companions") or []) if p], props=_props(d)))
    return out


def groups_of(cfg: dict) -> dict[str, int]:
    out = {}
    for g, v in (cfg.get("groups") or {}).items():
        try:
            out[str(g)] = max(0, int(v))
        except (TypeError, ValueError):
            pass
    return out


# ---------- classification

def _base(x: str) -> str:
    return os.path.basename(x.split(" ", 1)[0] if x.startswith("/") else x).lower()


def _hit(pats, exes: set, args: list) -> bool:
    for exe, arg in pats:
        if any(fnmatch.fnmatchcase(e, exe) for e in exes):
            if arg is None or any(fnmatch.fnmatchcase(a, arg) for a in args):
                return True
    return False


def classify(lanes: list[Lane], argv: list, comm: str = ""):
    """(lane, companion) for one process (its argv[0] / comm is the program), or None."""
    if not argv and not comm:
        return None
    exes = {e for e in (_base(argv[0]) if argv else "", (comm or "").lower()) if e}
    args = [os.path.basename(a).lower() for a in argv[1:]]
    for ln in lanes:
        if _hit(ln.match, exes, args):
            return ln, False
    for ln in lanes:
        if _hit(ln.companions, exes, args):
            return ln, True
    return None


def classify_cmd(lanes: list[Lane], cmd: list) -> Lane | None:
    """The lane of a command line about to start (the shim): any program in it (also inside `sh -c "..."`,
    `flock L cmd`, `env X=1 cmd`) that matches a lane's main pattern; None = light work."""
    toks: list[str] = []
    for t in cmd:
        toks.append(t)
        if any(c.isspace() for c in t):
            try:
                toks.extend(shlex.split(t))
            except ValueError:
                toks.extend(t.split())
    for i, t in enumerate(toks):
        hit = classify(lanes, toks[i:i + 1] + toks[i + 1:], "")
        if hit and not hit[1]:
            return hit[0]
    return None


# ---------- slice units

def _slice_text(desc: str, props: dict) -> str:
    rows = [HEADER, "[Unit]", f"Description={desc}", "Before=slices.target", "", "[Slice]",
            "CPUAccounting=yes", "MemoryAccounting=yes", "TasksAccounting=yes"]
    rows += [f"{k}={v}" for k, v in props.items()]
    return "\n".join(rows) + "\n"


def slice_files(cfg: dict) -> dict[str, str]:
    files = {PARENT_SLICE: _slice_text("Aetheris lanes (agents' heavy jobs, capped)", _props(cfg.get("parent") or {}))}
    for ln in lanes_of(cfg):
        cap = f"at most {ln.cap} at once" if ln.cap else "no cap"
        files[ln.slice] = _slice_text(f"Aetheris lane {ln.name} ({cap})", ln.props)
    return files


def ensure_slices(cfg: dict, run=None, unit_dir: Path | None = None) -> bool:
    """Write/refresh the lane slice units (and remove ones of lanes no longer configured); daemon-reload when
    anything changed. -> changed."""
    d = unit_dir or UNIT_DIR
    want = slice_files(cfg) if cfg.get("enabled", True) else {}
    changed = False
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    for name, text in want.items():
        p = d / name
        try:
            if p.read_text() == text:
                continue
        except OSError:
            pass
        tmp = p.with_name(name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, p)
        changed = True
    for p in d.glob("aetheris-lane*.slice"):
        if p.name not in want:
            try:
                if p.read_text().startswith(HEADER):
                    p.unlink()
                    changed = True
            except OSError:
                pass
    if changed:
        try:
            (run or subprocess.run)(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=30)
        except Exception as e:
            sys.stderr.write(f"lanes: daemon-reload failed: {e}\n")
    return changed


# ---------- processes

@dataclass
class Proc:
    pid: int
    ppid: int
    comm: str
    argv: list
    start: int = 0                  # starttime, clock ticks since boot (pid reuse guard, age order)
    state: str = "S"
    cpu: int = 0                    # utime + stime, clock ticks
    cg: str | None = None           # cgroup v2 path (lazy)
    env: str | None = None          # AETHERIS_WORKER_ID (lazy; "" = none)

    def cmd(self, n: int = 160) -> str:
        return " ".join(self.argv)[:n]


def _rd(p: str) -> bytes:
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return b""


def read_procs(uid: int | None = None) -> dict[int, Proc]:
    """Every live (non-zombie, non-kernel) process of this user."""
    uid = os.getuid() if uid is None else uid
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            if os.stat(f"/proc/{d}").st_uid != uid:
                continue
        except OSError:
            continue
        st = _rd(f"/proc/{d}/stat").decode("utf-8", "replace")
        if ")" not in st:
            continue
        f = st[st.rfind(")") + 2:].split()
        if len(f) < 20 or f[0] in ("Z", "X"):
            continue
        argv = [x.decode("utf-8", "replace") for x in _rd(f"/proc/{d}/cmdline").split(b"\0") if x]
        if not argv:
            continue
        out[int(d)] = Proc(int(d), int(f[1]), st[st.find("(") + 1:st.rfind(")")], argv, int(f[19]), f[0],
                           int(f[11]) + int(f[12]))
    return out


class Host:
    """The real host: /proc, signals, the user manager over busctl. Tests use a fake with the same methods."""

    def procs(self) -> dict[int, Proc]:
        return read_procs()

    def cgroup(self, p: Proc) -> str:
        if p.cg is None:
            t = _rd(f"/proc/{p.pid}/cgroup").decode("utf-8", "replace")
            p.cg = next((ln[3:] for ln in t.splitlines() if ln.startswith("0::")), "")
        return p.cg

    def envwid(self, p: Proc) -> str:
        if p.env is None:
            p.env = ""
            for e in _rd(f"/proc/{p.pid}/environ").split(b"\0"):
                if e.startswith(b"AETHERIS_WORKER_ID="):
                    p.env = clean_wid(e[19:].decode("utf-8", "replace"))
                    break
        return p.env

    def _busctl(self, *args) -> str | None:
        try:
            r = subprocess.run(["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                "org.freedesktop.systemd1.Manager", *map(str, args)], capture_output=True, text=True,
                               timeout=20)
        except Exception as e:
            return f"{type(e).__name__}: {e}"
        return None if r.returncode == 0 else (r.stderr or r.stdout).strip()[:300] or f"rc {r.returncode}"

    def start_scope(self, name: str, slice_: str, pids: list, desc: str, bind: str = "") -> str | None:
        props = ["PIDs", "au", len(pids), *pids, "Slice", "s", slice_, "Description", "s", desc,
                 "CollectMode", "s", "inactive-or-failed", "Delegate", "b", "true"]
        n = 5
        if bind:
            props += ["BindsTo", "as", 1, bind, "After", "as", 1, bind]
            n += 2
        return self._busctl("StartTransientUnit", "ssa(sv)a(sa(sv))", name, "fail", n, *props, 0)

    def attach(self, unit: str, pids: list) -> str | None:
        return self._busctl("AttachProcessesToUnit", "ssau", unit, "", len(pids), *pids)

    def signal(self, pid: int, sig: int) -> bool:
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            return False

    def alive_start(self, pid: int) -> int:
        st = _rd(f"/proc/{pid}/stat").decode("utf-8", "replace")
        f = st[st.rfind(")") + 2:].split() if ")" in st else []
        return int(f[19]) if len(f) > 19 and f[0] not in ("Z", "X") else 0

    def agent_unit(self, wid: str) -> str:
        """The live agent unit of wid (newest generation), from the cgroup tree; '' = none."""
        uid = os.getuid()
        base = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/aetheris.slice/{AGENTS_SLICE}")
        best = ""
        try:
            for p in base.glob(f"aetheris-agent-{wid}-*.service"):
                m = AGENT_UNIT_RX.fullmatch(p.name)
                if m and m.group(1) == wid and (not best or int(m.group(2)) > int(AGENT_UNIT_RX.fullmatch(best)[2])):
                    best = p.name
        except OSError:
            pass
        return best

    def registry(self) -> dict[str, str]:
        return load_registry()

    def now(self) -> float:
        return time.time()


class DryHost(Host):
    """Reads the real host, changes nothing: moves and signals are only logged (enforce --dry-run)."""

    def start_scope(self, name, slice_, pids, desc, bind=""):
        return None

    def attach(self, unit, pids):
        return None

    def signal(self, pid, sig):
        return True


def unit_of(cg: str) -> str:
    """The innermost .service/.scope a cgroup path belongs to."""
    m = UNIT_RX.findall(cg or "")
    return m[-1] if m else ""


# ---------- the units registry (systemctl shim)

def _reg_dir() -> Path:
    return STATE_DIR / "units"


def record_unit(unit: str, wid: str, invocation: str, via: str) -> None:
    d = _reg_dir()
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.@:-]", "_", unit)
    (d / f"{safe}.json").write_text(json.dumps({"unit": unit, "wid": clean_wid(wid), "invocation": invocation,
                                                "via": via, "t": int(time.time())}))


def load_registry(verify=None) -> dict[str, str]:
    """{unit: wid} of the recorded units that still run the SAME invocation (a reused unit name later started by
    the owner is not the agent's); stale records are removed."""
    d = _reg_dir()
    recs = []
    try:
        files = list(d.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        try:
            r = json.loads(f.read_text())
            recs.append((f, str(r["unit"]), clean_wid(r["wid"]), str(r.get("invocation") or "")))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not recs:
        return {}
    cur = (verify or _invocations)([u for _, u, _, _ in recs])
    out = {}
    for f, u, w, inv in recs:
        if inv and cur.get(u) == inv and w:
            out[u] = w
        elif not cur.get(u):   # gone (no invocation now): forget it
            try:
                f.unlink()
            except OSError:
                pass
    return out


def _invocations(units: list[str]) -> dict[str, str]:
    """{unit: current InvocationID} ('' = not running)."""
    if not units:
        return {}
    try:
        r = subprocess.run(["systemctl", "--user", "show", "-p", "Id", "-p", "InvocationID", "--", *units],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return {u: "?" for u in units}   # can't tell: keep the records, trust none
    out, cur = {}, {}
    for block in r.stdout.split("\n\n"):
        cur = dict(ln.split("=", 1) for ln in block.splitlines() if "=" in ln)
        if cur.get("Id"):
            out[cur["Id"]] = cur.get("InvocationID", "")
    for i, u in enumerate(units):   # `show` keeps the order; names given without a suffix map by position
        if u not in out:
            blocks = [b for b in r.stdout.split("\n\n") if b.strip()]
            if i < len(blocks):
                b = dict(ln.split("=", 1) for ln in blocks[i].splitlines() if "=" in ln)
                out[u] = b.get("InvocationID", "")
    return out


# ---------- jobs

@dataclass
class Job:
    lane: Lane
    root: int
    pids: list
    start: int
    companion: bool
    wid: str | None
    cg: str
    cpu: int
    cmd: str

    @property
    def key(self) -> str:
        return f"{self.root}:{self.start}"

    @property
    def in_lane(self) -> bool:
        return LANE_CG in self.cg


def owner(host, procs: dict, pid: int, reg: dict, _depth: int = 0) -> str | None:
    """The agent a process belongs to, or None when it can't be told (then it is never touched)."""
    p = procs.get(pid)
    if p is None:
        return None
    w = host.envwid(p)
    if w:
        return w
    cg = host.cgroup(p)
    m = AGENT_UNIT_RX.search(cg) or JOB_UNIT_RX.search(cg)
    if m:
        return m.group(1)
    u = unit_of(cg)
    if u and u in reg:
        return reg[u]
    m = RUNP_RX.search(cg)
    if m and _depth == 0:
        q = int(m.group(1))
        if q != pid and q in procs:
            w = owner(host, procs, q, reg, 1)
            if w:
                return w
    x, seen = p.ppid, 0
    while x > 1 and x in procs and seen < 64:   # an ancestor that is an agent's (its environment cleared)
        a = procs[x]
        if a.comm in ("systemd", "(sd-pam)"):
            break
        w = host.envwid(a)
        if w:
            return w
        m = AGENT_UNIT_RX.search(host.cgroup(a))
        if m:
            return m.group(1)
        x, seen = a.ppid, seen + 1
    return None


def find_jobs(host, procs: dict, lanes: list[Lane], reg: dict) -> list[Job]:
    hit = {}
    for p in procs.values():
        c = classify(lanes, p.argv, p.comm)
        if c:
            hit[p.pid] = c
    kids: dict[int, list] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    jobs = []
    for pid, (ln, comp) in hit.items():
        x, top, n = procs[pid].ppid, True, 0
        while x > 1 and x in procs and n < 256:
            if x in hit:
                top = False
                break
            x, n = procs[x].ppid, n + 1
        if not top:
            continue
        tree, todo = [], [pid]
        while todo:
            q = todo.pop()
            if q in procs and q not in tree:
                tree.append(q)
                todo.extend(kids.get(q, []))
        p = procs[pid]
        jobs.append(Job(lane=ln, root=pid, pids=tree, start=p.start, companion=comp,
                        wid=owner(host, procs, pid, reg), cg=host.cgroup(p),
                        cpu=sum(procs[q].cpu for q in tree), cmd=p.cmd()))
    jobs.sort(key=lambda j: (j.start, j.root))
    return jobs


def allocate(jobs: list[Job], lanes: list[Lane], groups: dict, queued: set, idle: set):
    """-> (run keys, queue keys, over-cap keys of no-queue lanes). Jobs already running keep their slot (oldest
    first); then the queued ones, oldest first; idle jobs run without taking a slot."""
    used: dict[str, int] = {}
    gused: dict[str, int] = {}
    run, queue, over = set(), set(), set()
    order = sorted(jobs, key=lambda j: (j.key in queued, j.start, j.root))
    for j in order:
        ln = j.lane
        if j.key in idle and j.key not in queued:
            run.add(j.key)
            continue
        gcap = groups.get(ln.group, 0) if ln.group else 0
        fits = (not ln.cap or used.get(ln.name, 0) < ln.cap) and (not gcap or gused.get(ln.group, 0) < gcap)
        if fits:
            run.add(j.key)
        elif ln.queue:
            queue.add(j.key)
            continue
        else:
            run.add(j.key)
            over.add(j.key)
        used[ln.name] = used.get(ln.name, 0) + 1
        if ln.group:
            gused[ln.group] = gused.get(ln.group, 0) + 1
    return run, queue, over


# ---------- the enforcer

def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class Enforcer:
    def __init__(self, host=None, state_dir: Path | None = None, log=None, ensure=None, only=None):
        """only(wid) -> bool: act on those agents' jobs only (the rest count as foreign). On the real host under
        pytest it is required and must admit test wids (zz*) only: tests never touch a real agent's job."""
        self.host = host or Host()
        self.only = only
        if isinstance(self.host, Host) and not isinstance(self.host, DryHost) and os.environ.get("PYTEST_CURRENT_TEST"):
            if only is None or only("w1234") or not only("zztest"):
                raise RuntimeError("lanes.Enforcer on the real host under tests needs only= admitting zz* wids only")
        self.ensure = ensure or ensure_slices
        self.over_logged: set = set()
        self.dir = state_dir or STATE_DIR
        self.queued: dict[str, list] = {}      # job key -> [[pid, start], ...] stopped by us
        self.cpu: dict[str, tuple] = {}        # job key -> (cpu ticks, t, idle_since or None)
        self.origin: dict[str, str] = {}       # lane scope -> the cgroup its job came from
        self.log_fn = log
        self.slices_ok = None
        prev = self._read_state()
        for k, v in (prev.get("stopped") or {}).items():
            self.queued[str(k)] = [list(x) for x in v if isinstance(x, (list, tuple)) and len(x) == 2]

    # ---- io
    def _read_state(self) -> dict:
        try:
            return json.loads((self.dir / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def log(self, msg: str) -> None:
        line = f"{_ts()} {msg}"
        if self.log_fn:
            self.log_fn(line)
            return
        print(line, flush=True)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            p = self.dir / "lanes.log"
            if p.exists() and p.stat().st_size > LOG_MAX:
                os.replace(p, p.with_suffix(".log.1"))
            with open(p, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def write_state(self, st: dict) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / "state.json.tmp"
            tmp.write_text(json.dumps(st, indent=1))
            os.replace(tmp, self.dir / "state.json")
        except OSError as e:
            sys.stderr.write(f"lanes: state not written: {e}\n")

    # ---- signals
    def _cont(self, key: str, procs: dict | None = None, pids: list | None = None) -> int:
        n = 0
        for pid, start in (self.queued.pop(key, None) or []):
            if self.host.alive_start(pid) == start and self.host.signal(pid, signal.SIGCONT):
                n += 1
        for pid in pids or []:   # children forked since (they were stopped with the job)
            if procs and pid in procs and procs[pid].state == "T" and self.host.signal(pid, signal.SIGCONT):
                n += 1
        return n

    def resume_all(self, why: str) -> None:
        for key in list(self.queued):
            n = self._cont(key)
            self.log(f"resumed job {key} ({n} processes): {why}")
        self.queued.clear()

    # ---- one pass
    def step(self, cfg: dict) -> dict:
        h = self.host
        now = h.now()
        enabled = bool(cfg.get("enabled", True))
        if not enabled:
            if self.queued:
                self.resume_all("lanes disabled")
            st = {"t": int(now), "enabled": False, "lanes": {}, "stopped": {}}
            self.write_state(st)
            return st
        lanes = lanes_of(cfg)
        groups = groups_of(cfg)
        want = json.dumps(slice_files(cfg))
        if self.slices_ok != want:
            try:
                self.ensure(cfg)
                self.slices_ok = want
            except Exception as e:
                self.log(f"lane slices not written: {e}")
        procs = h.procs()
        reg = h.registry()
        jobs = find_jobs(h, procs, lanes, reg)
        if self.only:
            for j in jobs:
                if j.wid and not self.only(j.wid):
                    j.wid = None
        mine = [j for j in jobs if j.wid]
        if cfg.get("move", True):
            for j in mine:
                self._place(j, procs, cfg)
        # idle detection
        idle_pct = float(cfg.get("idle_cpu_percent") or 0)
        idle_s = float(cfg.get("idle_s") or 0)
        idle, seen = set(), set()
        for j in mine:
            seen.add(j.key)
            last = self.cpu.get(j.key)
            since = None
            if last:
                dt = max(1e-3, now - last[1])
                pct = (j.cpu - last[0]) / CLK / dt * 100
                since = (last[2] or now) if pct < idle_pct and j.key not in self.queued else None   # stopped != idle
            self.cpu[j.key] = (j.cpu, now, since)
            if idle_pct and idle_s and since is not None and now - since >= idle_s:
                idle.add(j.key)
        for k in list(self.cpu):
            if k not in seen:
                self.cpu.pop(k, None)
        counted = [j for j in mine if not j.companion]
        if cfg.get("count_foreign"):
            counted += [j for j in jobs if not j.wid and not j.companion]
        queued_now = set(self.queued)
        run, queue, over = allocate(counted, lanes, groups, queued_now, idle)
        queue = {k for k in queue if any(j.key == k and j.wid for j in counted)}   # never a foreign job
        if not cfg.get("queue", True):
            run |= queue
            queue = set()
        by_key = {j.key: j for j in jobs}
        # resume: queued jobs that got a slot, or vanished
        for key in list(self.queued):
            if key in queue:
                continue
            j = by_key.get(key)
            n = self._cont(key, procs, j.pids if j else None)
            if j:
                self.log(f"resumed {j.lane.name} job of {j.wid}: pid {j.root} ({n} processes) {j.cmd[:100]}")
        # stop: newly queued, and anything the queued jobs forked since
        for key in queue:
            j = by_key[key]
            new = key not in self.queued
            rec = self.queued.setdefault(key, [])
            have = {pid for pid, _ in rec}
            for pid in j.pids:
                p = procs[pid]
                if p.state != "T":
                    h.signal(pid, signal.SIGSTOP)
                if pid not in have:
                    rec.append([pid, p.start])
            if new:
                running = [f"{x.wid or 'owner'} pid {x.root}" for x in counted
                           if x.key in run and (x.lane is j.lane or (j.lane.group and x.lane.group == j.lane.group))]
                cap = f"group {j.lane.group} cap {groups.get(j.lane.group)}" if j.lane.group and \
                    groups.get(j.lane.group) else f"cap {j.lane.cap}"
                self.log(f"queued {j.lane.name} job of {j.wid}: pid {j.root} stopped ({cap}; running: "
                         f"{', '.join(running) or '-'}) {j.cmd[:100]}")
        self.over_logged &= set(by_key)
        for key in over:
            j = by_key[key]
            if key not in self.over_logged:   # once per job
                self.over_logged.add(key)
                self.log(f"over cap (not queued: {j.lane.name} has queue off) {j.wid}: pid {j.root} {j.cmd[:100]}")
        st = self._state(now, lanes, groups, jobs, run, queue, over, idle)
        self.write_state(st)
        return st

    def _place(self, j: Job, procs: dict, cfg: dict) -> None:
        h = self.host
        if j.in_lane:
            u = unit_of(j.cg)
            org = self.origin.get(u)
            if org and u.startswith("aetheris-job-"):
                strag = [q for q in j.pids if h.cgroup(procs[q]) == org]
                if strag:
                    err = h.attach(u, strag)
                    if err:
                        self.log(f"could not attach {strag} to {u}: {err}")
            return
        pids = [q for q in j.pids if h.cgroup(procs[q]) == j.cg]
        name = f"aetheris-job-{clean_wid(j.wid)}-{sname(j.lane.name)}-{j.root}.scope"
        bind = ""
        if j.lane.bind and cfg.get("bind_to_agent", True):
            m = AGENT_UNIT_RX.search(j.cg)
            bind = m.group(0) if m else h.agent_unit(clean_wid(j.wid))
        err = h.start_scope(name, j.lane.slice, pids, f"Aetheris lane {j.lane.name}: {j.cmd[:80]}", bind)
        if err and "exists" in err.lower():
            name = name.replace(".scope", f"-{j.start}.scope")
            err = h.start_scope(name, j.lane.slice, pids, f"Aetheris lane {j.lane.name}: {j.cmd[:80]}", bind)
        if err:
            self.log(f"could not move {j.lane.name} job of {j.wid} (pid {j.root}) from {unit_of(j.cg) or j.cg}: {err}")
            return
        if len(self.origin) > 512:
            self.origin.clear()
        self.origin[name] = j.cg
        self.log(f"moved {j.lane.name} job of {j.wid}: pid {j.root} (+{len(pids) - 1}) from "
                 f"{unit_of(j.cg) or j.cg} to {j.lane.slice}/{name}{' bound to ' + bind if bind else ''} {j.cmd[:100]}")
        for q in pids:   # re-read next pass
            procs[q].cg = None

    def _state(self, now, lanes, groups, jobs, run, queue, over, idle) -> dict:
        def row(j):
            return {"wid": j.wid, "pid": j.root, "procs": len(j.pids), "cmd": j.cmd[:120],
                    "unit": unit_of(j.cg),
                    "idle": j.key in idle, "companion": j.companion}
        out = {}
        for ln in lanes:
            mine = [j for j in jobs if j.lane is ln and j.wid]
            out[ln.name] = {"cap": ln.cap, "group": ln.group, "queue": ln.queue, "slice": ln.slice,
                            "running": [row(j) for j in mine if j.key not in queue],
                            "queued": [row(j) for j in mine if j.key in queue],
                            "over_cap": [row(j) for j in mine if j.key in over],
                            "foreign": sum(1 for j in jobs if j.lane is ln and not j.wid and not j.companion)}
        return {"t": int(now), "time": _ts(), "enabled": True, "groups": groups, "lanes": out,
                "stopped": {k: v for k, v in self.queued.items()}}


def enforce(once: bool = False, dry: bool = False) -> int:
    """The enforcer loop. dry: change nothing (no slices, moves or signals; state/log go to STATE_DIR/dry-run/)."""
    if dry:
        e = Enforcer(DryHost(), STATE_DIR / "dry-run", ensure=lambda cfg: False)
        e.queued.clear()
    else:
        e = Enforcer()
    stop = {"now": False}

    def bye(sig, _f):
        stop["now"] = True
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    try:
        if not dry:
            install_shim()
    except Exception as ex:
        e.log(f"shim not installed: {ex}")
    e.log(f"enforcer started (pid {os.getpid()})")
    try:
        while not stop["now"]:
            cfg = load_config()
            try:
                e.step(cfg)
            except Exception as ex:   # one bad pass never ends the enforcer
                e.log(f"pass failed: {type(ex).__name__}: {ex}")
            if once:
                break
            t_end = time.time() + max(2.0, float(cfg.get("interval_s") or 10))
            while not stop["now"] and time.time() < t_end:
                time.sleep(0.25)
    finally:
        if e.queued and not dry:
            e.resume_all("enforcer stopping")
            e.write_state({**e._read_state(), "stopped": {}, "t": int(time.time())})
        e.log("enforcer stopped")
    return 0


# ---------- the PATH shim (agents)

_RUN_ARG_LONG = {"host", "machine", "capsule", "unit", "property", "description", "slice", "expand-environment",
                 "service-type", "uid", "gid", "nice", "working-directory", "root-directory", "setenv", "output",
                 "json", "job-mode", "background", "path-property", "socket-property", "on-active", "on-boot",
                 "on-startup", "on-unit-active", "on-unit-inactive", "on-calendar", "timer-property"}
_RUN_FLAG_LONG = {"help", "version", "no-ask-password", "user", "system", "scope", "slice-inherit", "no-block",
                  "remain-after-exit", "wait", "send-sighup", "same-dir", "same-root-dir", "pty", "pty-late", "pipe",
                  "quiet", "verbose", "collect", "shell", "ignore-failure", "no-pager", "on-timezone-change",
                  "on-clock-change"}
_RUN_ARG_SHORT = set("HMCupE")


def _long(name: str) -> str:
    """getopt_long accepts unique prefixes."""
    if name in _RUN_ARG_LONG or name in _RUN_FLAG_LONG:
        return name
    c = [n for n in _RUN_ARG_LONG | _RUN_FLAG_LONG if n.startswith(name)]
    return c[0] if len(c) == 1 else name


def parse_run(args: list[str]):
    """systemd-run argv (after the program name) -> ([(opt, value|None, [raw tokens])], command)."""
    opts, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return opts, args[i + 1:]
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            name = _long(name)
            if name in _RUN_ARG_LONG and not eq:
                val = args[i + 1] if i + 1 < len(args) else ""
                opts.append((name, val, args[i:i + 2]))
                i += 2
                continue
            opts.append((name, val if eq else None, [a]))
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            j, raw = 1, [a]
            while j < len(a):
                ch = a[j]
                if ch in _RUN_ARG_SHORT:
                    val = a[j + 1:]
                    if not val:
                        val = args[i + 1] if i + 1 < len(args) else ""
                        raw = [a, val]
                        i += 1
                    opts.append(({"H": "host", "M": "machine", "C": "capsule", "u": "unit", "p": "property",
                                  "E": "setenv"}[ch], val, raw))
                    break
                opts.append(({"h": "help", "r": "remain-after-exit", "d": "same-dir", "R": "same-root-dir",
                              "t": "pty", "T": "pty-late", "P": "pipe", "q": "quiet", "v": "verbose", "G": "collect",
                              "S": "shell"}.get(ch, ch), None, raw))
                raw = []
                j += 1
            i += 1
            continue
        return opts, args[i:]
    return opts, []


def rewrite_run(args: list[str], wid: str, lanes: list[Lane], agent_unit: str = "", keep: bool = False,
                enabled: bool = True, rand: str | None = None):
    """The systemd-run argv an agent's call becomes -> (argv, lane | None, unit). Calls without --user (the
    system manager), or with a remote --host/--machine, pass through unchanged."""
    opts, cmd = parse_run(args)
    names = [o[0] for o in opts]
    if "user" not in names or any(n in ("host", "machine", "capsule", "help", "version") for n in names):
        return list(args), None, ""
    lane = classify_cmd(lanes, cmd) if enabled and cmd else None
    out: list[str] = []
    unit = ""
    for name, val, raw in opts:
        if name in ("slice", "slice-inherit"):
            continue
        if name == "property" and (val or "").split("=", 1)[0].strip() == "Slice":
            continue
        if name == "unit":
            unit = val or ""
        if name == "setenv" and (val or "").split("=", 1)[0] == "AETHERIS_WORKER_ID":
            continue
        out.extend(raw)
    timerish = any(n.startswith("on-") or n in ("timer-property", "path-property", "socket-property")
                   for n in names)
    out.append(f"--slice={lane.slice if lane else AGENTS_SLICE}")
    out.append(f"--setenv=AETHERIS_WORKER_ID={wid}")
    if not unit:
        unit = f"aetheris-job-{wid}-{sname(lane.name) if lane else 'run'}-{rand or secrets.token_hex(3)}"
        out.append(f"--unit={unit}")
    bind = agent_unit and not keep and not timerish and (lane.bind if lane else True)
    if bind:
        out += [f"--property=BindsTo={agent_unit}", f"--property=After={agent_unit}"]
    if cmd:
        out += ["--", *cmd]
    return out, lane, unit


def _self_agent_unit() -> str:
    m = AGENT_UNIT_RX.search(_rd("/proc/self/cgroup").decode("utf-8", "replace"))
    return m.group(0) if m else ""


def _restore_env() -> None:
    if "AETHERIS_SHIM_PP_SET" in os.environ:
        if os.environ.get("AETHERIS_SHIM_PP_SET") == "1":
            os.environ["PYTHONPATH"] = os.environ.get("AETHERIS_SHIM_PP", "")
        else:
            os.environ.pop("PYTHONPATH", None)
    os.environ.pop("AETHERIS_SHIM_PP", None)
    os.environ.pop("AETHERIS_SHIM_PP_SET", None)


def _shim_log(line: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        p = STATE_DIR / "shim.log"
        if p.exists() and p.stat().st_size > LOG_MAX:
            os.replace(p, p.with_suffix(".log.1"))
        with open(p, "a") as f:
            f.write(f"{_ts()} {line}\n")
    except OSError:
        pass


def shim_run(real: str, args: list[str]) -> int:
    """`systemd-run` for an agent: rewritten (rewrite_run), then exec'd. Any failure here runs the call as given."""
    _restore_env()
    new = list(args)
    try:
        wid = clean_wid(os.environ.get("AETHERIS_WORKER_ID"))
        if wid:
            cfg = load_config()
            on = bool(cfg.get("enabled", True))
            new, lane, unit = rewrite_run(args, wid, lanes_of(cfg) if on else [], _self_agent_unit(),
                                          os.environ.get("AETHERIS_LANES_KEEP") == "1", on)
            if lane:
                ensure_slices(cfg)
            if new != list(args):
                _shim_log(f"{wid} systemd-run -> {lane.slice if lane else AGENTS_SLICE} {unit}: "
                          f"{' '.join(args)[:200]}")
    except Exception as e:
        new = list(args)
        _shim_log(f"shim error ({type(e).__name__}: {e}); ran as given")
    os.execv(real, [real, *new])
    return 127


def shim_systemctl(real: str, args: list[str]) -> int:
    """`systemctl --user start|restart|... UNIT` for an agent: run it, then record each unit whose unit file the
    agent wrote (fragment newer than the agent's start) as the agent's, with its InvocationID."""
    _restore_env()
    rc = subprocess.call([real, *args])
    try:
        wid = clean_wid(os.environ.get("AETHERIS_WORKER_ID"))
        if rc == 0 and wid and "--user" in args:
            verbs = {"start", "restart", "reload-or-restart", "try-restart", "enable"}
            pos = [a for a in args if not a.startswith("-")]
            if pos and pos[0] in verbs and (pos[0] != "enable" or "--now" in args):
                t0 = _agent_start(wid)
                for u in pos[1:]:
                    _maybe_record(real, u, wid, t0)
    except Exception as e:
        _shim_log(f"systemctl shim error ({type(e).__name__}: {e})")
    return rc


def _agent_start(wid: str) -> float:
    try:
        return int((AGENT_DIR / wid / "gen").read_text().strip()) / 1000
    except (OSError, ValueError):
        return time.time() - 6 * 3600


def _maybe_record(real: str, unit: str, wid: str, t0: float) -> None:
    r = subprocess.run([real, "--user", "show", "-p", "Id", "-p", "FragmentPath", "-p", "InvocationID", "--", unit],
                       capture_output=True, text=True, timeout=10)
    d = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    frag, inv, uid = d.get("FragmentPath", ""), d.get("InvocationID", ""), d.get("Id", unit)
    if not inv or not frag:
        return
    roots = [str(UNIT_DIR), os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
                                         "systemd/transient")]
    try:
        ok = any(frag.startswith(r + "/") for r in roots) and os.stat(frag).st_mtime >= t0
    except OSError:
        ok = False
    if ok:
        record_unit(uid, wid, inv, "systemctl")
        _shim_log(f"{wid} systemctl started {uid} (its unit file): recorded as the agent's")


def _real(prog: str, skip: Path) -> str:
    for d in (os.environ.get("PATH") or "/usr/bin:/bin").split(":"):
        if d and Path(d).resolve() != skip.resolve():
            c = Path(d) / prog
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)
    return f"/usr/bin/{prog}"


def install_shim(python: str | None = None, root: str | None = None, bin_dir: Path | None = None) -> Path:
    """Write the agents' PATH shim (systemd-run, systemctl) into ~/.cache/aetheris-agents/bin. -> its dir."""
    d = Path(bin_dir or (AGENT_DIR / "bin"))
    d.mkdir(parents=True, exist_ok=True)
    py = python or sys.executable
    root = root or str(Path(__file__).resolve().parent.parent)
    head = ("#!/bin/sh\n# Aetheris agent shim, written by aetheris.lanes.install_shim (see aetheris/lanes.py): an "
            "agent's\n# systemd --user jobs stay in its slice/lane, tagged with its AETHERIS_WORKER_ID.\n")
    go = (f'export AETHERIS_SHIM_PP="${{PYTHONPATH-}}" AETHERIS_SHIM_PP_SET="${{PYTHONPATH+1}}"\n'
          f"export PYTHONPATH={shlex.quote(root)}\n")
    files = {}
    real = _real("systemd-run", d)
    files["systemd-run"] = (head + f"REAL={shlex.quote(real)}\n"
                            'if [ -n "$AETHERIS_WORKER_ID" ] && [ -z "$AETHERIS_LANES_SHIM_OFF" ]; then\n'
                            + go + f'exec {shlex.quote(py)} -s -m aetheris.lanes shim-run "$REAL" "$@"\nfi\n'
                            'exec "$REAL" "$@"\n')
    real = _real("systemctl", d)
    files["systemctl"] = (head + f"REAL={shlex.quote(real)}\n"
                          'if [ -n "$AETHERIS_WORKER_ID" ] && [ -z "$AETHERIS_LANES_SHIM_OFF" ]; then\n'
                          '  case " $* " in *" --user "*) case " $* " in *" start "*|*" restart "*|'
                          '*" reload-or-restart "*|*" try-restart "*|*" enable "*)\n'
                          + go + f'exec {shlex.quote(py)} -s -m aetheris.lanes shim-systemctl "$REAL" "$@";;\n'
                          "  esac;; esac\nfi\nexec \"$REAL\" \"$@\"\n")
    for name, text in files.items():
        p = d / name
        try:
            if p.read_text() == text:
                continue
        except OSError:
            pass
        tmp = p.with_name(name + ".tmp")
        tmp.write_text(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, p)
    return d


def shim_path(path: str, shim_dir: Path | str) -> str:
    """PATH with the shim dir first (once)."""
    s = str(shim_dir)
    return ":".join([s, *[x for x in (path or "/usr/local/bin:/usr/bin:/bin").split(":") if x and x != s]])


# ---------- cli

def main(argv: list[str]) -> int:
    op = argv[0] if argv else ""
    if op == "shim-run" and len(argv) >= 2:
        return shim_run(argv[1], argv[2:])
    if op == "shim-systemctl" and len(argv) >= 2:
        return shim_systemctl(argv[1], argv[2:])
    if op == "enforce":
        return enforce(once="--once" in argv, dry="--dry-run" in argv)
    if op == "status":
        try:
            print((STATE_DIR / "state.json").read_text())
        except OSError:
            print(json.dumps({"error": "no state yet (is aetheris-lanes.service running?)"}))
        return 0
    if op == "classify":
        ln = classify_cmd(lanes_of(load_config()), argv[1:])
        print(ln.name if ln else "-")
        return 0
    if op == "install-shim":
        print(install_shim())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
