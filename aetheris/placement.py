"""Per-agent host placement and moving an agent between worker hosts.

Hosts (config):

    workers.host                 the default worker host (id workers.placement.default_id, "main"); while failed over
                                 it is the standby (aetheris.failover points config.WORKER_HOST there), so agents on
                                 the default host follow failover exactly as before
    workers.hosts.<id>           more worker hosts: {target: ssh target ("" = this machine), remote_dir: Aetheris
                                 checkout there (its .venv runs the worker MCP and the agent runner), home: the
                                 worker user's home (default: parent of an absolute remote_dir), label, max_agents,
                                 auto: eligible for automatic placement, enabled}
    workers.placement            {mode: pinned | auto | classify, default_id, light_host, projects,
                                 transfer_timeout_s, tree_exclude}

Placement (choose): an explicit host wins (checked: configured, enabled, not the mirror's standby, the repo isn't
already on another host); a repo that already has an open agent stays on that agent's host (two agents never work
two copies of one repo); mode pinned = the default host (today's behaviour); mode auto = among reachable auto hosts
that hold the repo (or all of them for a new repo), the one with the most headroom by agent count, load per CPU
and memory, the default host winning ties; mode classify (recommended with a second host) = heavy work (needs the
default host's GPU, display, Android SDK/emulators, Unreal/Blender or local hardware) on the default host, everything
else on the light host (workers.placement.light_host), see classify() and place_light(); it falls back to the
default host when the light host is unreachable, full, or lacks the repo and can't get it. Every decision is
audited ("placement") with its reason. Running agents are never moved by placement. The choice is kept per agent
in kv `agent_hosts` (absent = default).

Move (move_agent): refuses up front when anything would be lost or split (target unknown/unready, archived project,
hold, another open agent in the repo, uncommitted/unpushed/stashed work without sync_tree, the target holding its
own work at that path); then hard-stops the agent and checks no process holds its session any more, inspects the
repo again (it may have changed until the stop), copies the Claude Code session (jsonl + its side dir) and brings
the repo to the same state on the target (nothing / git clone-or-checkout to the same commit / a full tree copy,
.git and uncommitted work included), verifies both by checksum, points the record at the target and resumes the
same session there. Anything at the target path is moved aside first, never deleted. A failure at any step undoes
the target changes in reverse order, points the record back and resumes the agent on the source if it was working.
After a verified move the source's session file is archived (~/.cache/aetheris-moved) so it is never resumed stale
there; the source tree is left as it was.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import shlex
import time
from typing import Awaitable, Callable

from . import config, db

log = logging.getLogger("aetheris.placement")
KV = "agent_hosts"          # worker id -> host id (absent = the default host)
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
BACKUP_TAG = ".aetheris-move-"
MODES = ("pinned", "auto", "classify")
DEFAULT_TREE_EXCLUDE = ["node_modules", ".venv", "venv", "__pycache__", "*.pyc", ".gradle", ".next"]


class PlacementError(RuntimeError):
    """No (valid) host for this agent; the message says why, in plain words."""


class Refused(RuntimeError):
    """A move that would lose or split work, or can't work: nothing was changed."""


class _Fail(RuntimeError):
    """A move step failed after the agent was stopped: undone, the agent goes back."""


def pcfg(key: str, default=None):
    return config.get(f"workers.placement.{key}", default)


def default_id() -> str:
    return str(pcfg("default_id") or "main")


def mode() -> str:
    m = str(pcfg("mode") or "pinned").strip().lower()
    return m if m in MODES else "pinned"


# ---- hosts

@dataclasses.dataclass(frozen=True)
class Host:
    id: str
    target: str            # ssh target; "" = this machine
    remote_dir: str        # absolute path of the Aetheris checkout there
    home: str              # absolute home of the worker user there
    label: str
    max_agents: int
    auto: bool = True
    enabled: bool = True
    max_load: float = 0.0        # admission: load1 must stay under this (0 = cpus x workers.max_load_per_cpu)
    min_mem_gb: float = 0.0      # admission: MemAvailable must stay over this (0 = workers.admit_min_mem_gb)
    hard_max_agents: int = 0     # absolute ceiling (0 = workers.admit_hard_max_agents, default 32)

    @property
    def default(self) -> bool:
        return self.id == default_id()


def _local_checkout() -> str:
    from pathlib import Path
    return str(Path(__file__).resolve().parent.parent)


def _abs(p: str, home: str) -> str:
    return home + p[1:] if p == "~" or p.startswith("~/") else p


def default_host() -> Host:
    """The default host as it is right now (follows failover: config.WORKER_HOST is the standby while failed over)."""
    from . import failover
    standby = failover.on_standby()
    cap = int(config.get("workers.max_agents_standby" if standby else "workers.max_agents") or (8 if standby else 20))
    return Host(default_id(), config.WORKER_HOST or "",
                config.REMOTE_AETHERIS_DIR if config.WORKER_HOST else _local_checkout(),
                config.work_home(), str(config.WORKSTATION), cap, True, True)


def hosts() -> dict[str, Host]:
    """Every configured worker host by id, the default one first. Invalid entries are skipped (logged)."""
    out = {default_id(): default_host()}
    for hid, h in (config.get("workers.hosts") or {}).items():
        hid = str(hid)
        if not isinstance(h, dict) or not ID_RE.fullmatch(hid) or hid in out:
            log.warning("workers.hosts.%s: skipped (id must match %s, not repeat the default, entry a mapping)",
                        hid, ID_RE.pattern)
            continue
        rd = str(h.get("remote_dir") or "")
        home = str(h.get("home") or "")
        if not home and rd.startswith("/"):
            home = rd.rstrip("/").rsplit("/", 1)[0] or "/"
        if not home.startswith("/"):
            log.warning("workers.hosts.%s: skipped (needs home, or an absolute remote_dir)", hid)
            continue
        home = home.rstrip("/") or "/"
        out[hid] = Host(hid, str(h.get("target") or ""), _abs(rd or "~/aetheris", home).rstrip("/"), home,
                        str(h.get("label") or hid), int(h.get("max_agents") or 8), bool(h.get("auto", True)),
                        bool(h.get("enabled", True)), float(h.get("max_load") or 0), float(h.get("min_mem_gb") or 0),
                        int(h.get("hard_max_agents") or 0))
    return out


def resolve(name: str | None) -> Host | None:
    """A host by id or label (case-insensitive); None/"" = the default host."""
    hs = hosts()
    if not name or not str(name).strip():
        return hs[default_id()]
    n = str(name).strip().lower()
    for h in hs.values():
        if n in (h.id.lower(), h.label.lower()):
            return h
    return None


def mirror_conflict(h: Host) -> str | None:
    """Why this host can't take agents of its own: it is the failover standby that the mirror overwrites (rsync
    --delete from the primary) while it isn't the active host."""
    if h.default:
        return None
    from . import failover
    standby = str(config.get("workers.standby.host") or "")
    dests = {str(config.get("mirror.dest") or "")} | {str(x) for x in config.get("mirror.dest_alt") or []}
    if h.target and (h.target == standby or (config.get("mirror.enabled") and h.target in dests)):
        if failover.on_standby() and h.target == config.WORKER_HOST:
            return None
        return (f"{h.label} is the failover standby: the mirror overwrites its copies of the work, so agents can't "
                "be placed there (they run there only while failed over)")
    return None


# ---- the per-agent record

def _map() -> dict:
    return db.kv_get(KV, {}) or {}


def host_id(w) -> str:
    """The host id an agent runs on (its record; default when unset)."""
    wid = w if isinstance(w, str) else w.id
    return str(_map().get(wid) or default_id())


def host_of(w) -> Host:
    """The agent's host. A record naming a host no longer configured falls back to the default host (logged)."""
    hid = host_id(w)
    h = hosts().get(hid)
    if h is None:
        log.warning("agent %s: its host %r is not configured any more; using the default host",
                    w if isinstance(w, str) else w.id, hid)
        return default_host()
    return h


def target_of(w) -> tuple[str, str]:
    """(ssh target, Aetheris checkout) where this agent runs: what Worker uses instead of config.WORKER_HOST /
    config.REMOTE_AETHERIS_DIR."""
    h = host_of(w)
    return h.target, h.remote_dir


def on_default(w) -> bool:
    return host_id(w) == default_id()


def assign(wid: str, hid: str) -> None:
    m = _map()
    if hid == default_id():
        m.pop(wid, None)
    else:
        m[wid] = hid
    db.kv_set(KV, m)


def forget(wid: str) -> None:
    m = _map()
    if m.pop(wid, None) is not None:
        db.kv_set(KV, m)


def map_path(path: str, src_home: str, dst_home: str) -> str:
    """The same place under another home (paths outside the home stay as they are)."""
    if src_home == dst_home or not path:
        return path
    if path == src_home:
        return dst_home
    if path.startswith(src_home.rstrip("/") + "/"):
        return dst_home.rstrip("/") + path[len(src_home.rstrip("/")):]
    return path


def encode_project(cwd: str) -> str:
    """Claude Code's ~/.claude/projects directory name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def session_dir_on(dst: Host, src: Host, src_dirname: str, dst_cwd: str) -> str:
    """Where the session goes on dst: the same directory name when the homes match (Claude Code finds it exactly
    as before), else the name Claude Code derives from the path there."""
    name = src_dirname if src.home == dst.home else encode_project(dst_cwd)
    return f"{dst.home}/.claude/projects/{name}"


# ---- shell plumbing (defaults; tests inject their own or use local hosts)

def _argv(target: str, cmd: str) -> list[str]:
    if target:
        from . import host
        return ["ssh", *host.ssh_opts(), target, cmd]
    return ["bash", "-c", cmd]


async def _exec(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
    except OSError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, f"(timed out after {int(timeout)}s)"
    except asyncio.CancelledError:
        p.kill()
        raise
    return p.returncode, out.decode(errors="replace")


# ssh's own chatter on stderr (merged into the output): parsed results must never see it (live 2026-12-27: a
# "ControlSocket ... already exists, disabling multiplexing" line became part of a session path, so moves were
# refused as "session isn't on <host>" or failed copying it)
SSH_NOISE_RE = re.compile(r"^(?:ControlSocket \S+ already exists, disabling multiplexing|mux_client_\w+: .*"
                          r"|Warning: Permanently added .*)\r?\n?", re.M)


async def sh(target: str, cmd: str, timeout: float = 60) -> tuple[int, str]:
    """Run cmd on a host (ssh target, "" = here). ssh's own warnings are dropped from the output."""
    rc, out = await _exec(_argv(target, cmd), timeout)
    return rc, SSH_NOISE_RE.sub("", out) if target else out


async def pipe(src_target: str, src_cmd: str, dst_target: str, dst_cmd: str, timeout: float) -> tuple[int, str]:
    """src_cmd's stdout on one host into dst_cmd's stdin on another, relayed through this machine (needs no ssh
    trust between the two hosts). Fails when either side fails (pipefail)."""
    left = " ".join(shlex.quote(a) for a in _argv(src_target, src_cmd))
    right = " ".join(shlex.quote(a) for a in _argv(dst_target, dst_cmd))
    return await _exec(["bash", "-c", f"set -o pipefail; {left} | {right}"], timeout)


def _q(p: str) -> str:
    return shlex.quote(p)


# ---- capacity across hosts

_LOAD: dict[str, tuple[float, dict]] = {}
LOAD_CMD = ("cat /proc/loadavg; nproc; awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}END{print 100*(t-a)/t, a}' "
            "/proc/meminfo")


async def host_load(h: Host, run=None, max_age: float = 20) -> dict:
    """{load1, cpus, mem_percent} of a host ({} when it can't be read), cached max_age seconds."""
    ts, val = _LOAD.get(h.id, (0.0, {}))
    if time.time() - ts < max_age:
        return val
    run = run or sh
    val = {}
    try:
        rc, out = await run(h.target, LOAD_CMD, 20)
        parts = out.split()
        if rc == 0 and len(parts) >= 7:
            val = {"load1": float(parts[0]), "cpus": int(parts[5]), "mem_percent": float(parts[6])}
            if len(parts) >= 8:
                val["mem_avail_gb"] = float(parts[7]) / 1048576
    except Exception:
        val = {}
    _LOAD[h.id] = (time.time(), val)
    return val


def live_on(manager, hid: str, exclude=None) -> int:
    n = 0
    for w in list(getattr(manager, "workers", {}).values()):
        if w is exclude or host_id(w) != hid:
            continue
        relaying = getattr(w, "relaying", None)
        if w.proc_alive() or (relaying and relaying()):
            n += 1
    return n


def _limits() -> tuple[float, float]:
    return float(config.get("workers.max_load_per_cpu") or 0.85), float(config.get("workers.max_mem_percent") or 85)


def over_limits(ld: dict) -> str | None:
    if not ld:
        return None
    max_load, max_mem = _limits()
    if ld["load1"] / max(1, ld["cpus"]) > max_load:
        return f"loaded ({ld['load1']:.1f} on {ld['cpus']} CPUs)"
    if ld["mem_percent"] > max_mem:
        return f"memory {ld['mem_percent']:.0f}% used"
    return None


async def capacity_reason(manager, w, run=None) -> str | None:
    """Why w may not start on its own (non-default) host right now (None = it may). The default host keeps the
    Manager's own checks (global cap, waves, its load)."""
    h = host_of(w)
    if h.default:
        return None
    live = live_on(manager, h.id, exclude=w)
    if live >= h.max_agents:
        return f"{live} agents are running on {h.label} (cap {h.max_agents})"
    why = over_limits(await host_load(h, run))
    return f"{h.label} is {why}" if why else None


REBALANCE_GAP_S = 60.0     # at most one rebalance move per this many seconds (a move holds the audit tick)
_LAST_REBALANCE = [0.0]


async def rebalance(manager, w, run=None, move=None, now=None) -> str | None:
    """Before an automatic resume: move a light agent that sits on the default host to the light (or least-loaded) host, the cheap
    way (git: only a clean, pushed repo; move_agent refuses anything else), so resumes don't pile up on the
    default host while the light host stands empty (live 2026-12-28: the light host had 0 agents, the default host 48). Never blocks
    the resume: it returns why it moved, or None when it didn't (and the agent resumes where it is).
    Off with workers.placement.rebalance_on_resume: false; only in mode classify."""
    if pcfg("rebalance_on_resume") is False or mode() != "classify" or not on_default(w):
        return None
    if getattr(w, "busy", False) or w.proc_alive():
        return None
    light = light_host()
    if light is None or mirror_conflict(light):
        return None
    t = time.time() if now is None else now
    if t - _LAST_REBALANCE[0] < REBALANCE_GAP_S:
        return None
    run = run or sh
    d = await classify(run, w.cwd, w.project)
    if d.heavy or d.forced or d.host.default:
        return None
    dst = light
    if pcfg("balance", True):      # the same choice a new light agent gets (_choose_classify)
        dst = await least_loaded(manager, run)
        if dst is None or dst.default:
            return None
    if admits(dst, live_on(manager, dst.id, exclude=w), await host_load(dst, run)):
        return None
    _LAST_REBALANCE[0] = t
    r = await (move or move_agent)(w, dst.id, sync_tree=False, resume=False, by="aetheris")
    if not r.ok:
        log.info("rebalance %s to %s: not moved: %s", w.id, dst.id, r.text)
        return None
    return f"moved to {dst.label} before resuming ({d.reason})"


def admits(h: Host, live: int, ld: dict) -> str | None:
    """Load/memory admission for a NEW agent on h (None = it may). The owner's rule (12-27): no fixed slot count
    holds a start while the host has room: load1 under h.max_load (default cpus x workers.max_load_per_cpu) and
    MemAvailable over h.min_mem_gb (default workers.admit_min_mem_gb, 8 GB), up to an absolute ceiling
    (workers.admit_hard_max_agents, 32). Without a load reading only the ceiling applies."""
    hard = h.hard_max_agents or int(config.get("workers.admit_hard_max_agents") or 32)
    if live >= hard:
        return f"{h.label} is at its ceiling ({live}/{hard} agents)"
    if not ld:
        return None
    max_load = h.max_load or ld["cpus"] * float(config.get("workers.max_load_per_cpu") or 0.85)
    if ld["load1"] >= max_load:
        return f"{h.label} is loaded ({ld['load1']:.1f} on {ld['cpus']} CPUs, limit {max_load:g})"
    min_gb = h.min_mem_gb or float(config.get("workers.admit_min_mem_gb") or 8)
    if "mem_avail_gb" in ld and ld["mem_avail_gb"] < min_gb:
        return f"{h.label} has {ld['mem_avail_gb']:.1f} GB free (needs {min_gb:g})"
    return None


def score(live: int, cap: int, ld: dict) -> float:
    """Fullness 0..1+ of a host: the worst of agent slots, load per CPU and memory against their limits."""
    max_load, max_mem = _limits()
    s = live / max(1, cap)
    if ld:
        s = max(s, (ld["load1"] / max(1, ld["cpus"])) / max_load, ld["mem_percent"] / max_mem)
    return s


def describe(manager) -> list[str]:
    """One line per host: live agents / cap, and which ones run there (for workers list)."""
    out = []
    for h in hosts().values():
        if not h.enabled:
            continue
        ids = [w.id for w in list(getattr(manager, "workers", {}).values()) if host_id(w) == h.id
               and w.status not in ("stopped", "gone")]
        out.append(f"host {h.id} ({h.label}{'' if h.target else ', local'}): {live_on(manager, h.id)}/"
                   f"{h.max_agents} live" + (f"; agents {', '.join(ids)}" if ids else ""))
    return out


# ---- placement at start

def present_cmd(path: str) -> str:
    q = _q(path)
    return f"if [ -d {q} ] && [ -n \"$(ls -A {q} 2>/dev/null)\" ]; then echo present; else echo missing; fi"


async def _present(run, h: Host, path: str) -> bool | None:
    """True/False = the directory exists non-empty / not; None = the host didn't answer."""
    rc, out = await run(h.target, present_cmd(path), 30)
    if rc != 0:
        return None
    return "present" in out


class Placed(tuple):
    """(host, cwd there) as choose() returns it, plus why (reason) and a line for the agent's brief (note)."""

    def __new__(cls, h: "Host", cwd: str, reason: str = "", note: str = ""):
        t = super().__new__(cls, (h, cwd))
        t.reason, t.note = reason, note
        return t

    @property
    def host(self) -> "Host":
        return self[0]

    @property
    def cwd(self) -> str:
        return self[1]


def _audit_default(action: str, detail: str) -> None:
    db.audit("aetheris", action, detail[:900])


async def choose(manager, cwd: str, requested: str | None = None, run=None, *, project: str = "", brief: str = "",
                 tell=None, audit=None, pipe_fn=None) -> Placed:
    """The host a new agent in cwd (a path on the default host, as config.expand gives it) starts on, and cwd as
    a path there (a Placed: unpacks as (host, cwd), with .reason and .note). Raises PlacementError with a plain
    reason. project/brief feed mode classify; tell(key, text) sends the owner one note per key (classify: GitHub
    access missing on the light host); audit(action, detail) records the decision (default: the audit log)."""
    run = run or sh
    audit = audit or _audit_default
    hs = hosts()
    dflt = hs[default_id()]
    who = f"{project or '?'} ({config.tilde(cwd) if cwd else '?'})"

    def done(h: Host, c: str, reason: str, note: str = "") -> Placed:
        audit("placement", f"{who} -> {h.id}: {reason}")
        return Placed(h, c, reason, note)

    want = None
    if requested and str(requested).strip():
        want = resolve(requested)
        if want is None or not want.enabled:
            raise PlacementError(f"no worker host {requested!r} (hosts: {', '.join(h.id for h in hs.values() if h.enabled)})")
        why = mirror_conflict(want)
        if why:
            raise PlacementError(why)
    # one repo, one host: an open agent in this repo pins it
    in_repo = getattr(manager, "in_repo", None)
    sib = [x for x in (in_repo(cwd) if in_repo else []) if x.status not in ("stopped", "gone")]
    if sib:
        h = host_of(sib[-1])
        if want is not None and want.id != h.id:
            raise PlacementError(f"{sib[-1].id} already works in this repo on {h.label}: start it there, or move "
                                 f"{sib[-1].id} to {want.label} first (workers action=move)")
        return done(h, map_path(cwd, dflt.home, h.home), f"{sib[-1].id} already works in this repo there")
    if mode() == "classify":
        return await _choose_classify(manager, cwd, want, run, project, brief, tell, done, pipe_fn or pipe)
    if want is not None:
        here = await _present(run, want, map_path(cwd, dflt.home, want.home))
        if here is None:
            raise PlacementError(f"{want.label} isn't answering")
        if not here:
            for h in hs.values():
                if h.id != want.id and h.enabled and await _present(run, h, map_path(cwd, dflt.home, h.home)):
                    raise PlacementError(f"this repo is on {h.label}, not on {want.label}: start it on {h.label} "
                                         f"(or start it there and move it with workers action=move)")
        return done(want, map_path(cwd, dflt.home, want.home), "the host was named for this start")
    if mode() == "pinned":
        return done(dflt, cwd, "placement mode pinned")
    # auto: the host with the most headroom among those that hold the repo (all of them for a new repo)
    cands, present = [], []
    for h in hs.values():
        if not h.enabled or not h.auto or mirror_conflict(h):
            continue
        p = await _present(run, h, map_path(cwd, dflt.home, h.home))
        if p is None:
            continue              # not answering: not a candidate
        cands.append(h)
        if p:
            present.append(h)
    if present:
        cands = present
    elif not cands:
        return done(dflt, cwd, "auto: no host answered")   # the default host's own start path reports the problem
    ranked = []
    for h in cands:
        live = live_on(manager, h.id)
        ld = await host_load(h, run)
        full = bool(admits(h, live, ld))
        ranked.append((full, score(live, h.max_agents, ld), not h.default, h.id, h))
    ranked.sort(key=lambda t: t[:4])
    h = ranked[0][4]
    return done(h, map_path(cwd, dflt.home, h.home),
                f"auto: most headroom among hosts {'holding the repo' if present else 'answering (new repo)'}")


def repo_keyer() -> Callable[[str], str]:
    """A function mapping a working directory on any worker host to the same place under the default host's home
    (the repo's identity across hosts: an agent on another host with another home works in the same repo)."""
    import posixpath
    hs = hosts()
    dh = hs[default_id()].home
    homes = sorted({h.home.rstrip("/") for h in hs.values() if h.home != dh and h.home.rstrip("/")},
                   key=len, reverse=True)

    def key(cwd: str) -> str:
        c = posixpath.normpath(cwd) if cwd else ""
        for home in homes:
            if c == home or c.startswith(home + "/"):
                return map_path(c, home, dh)
        return c
    return key


# ---- mode classify: heavy work on the default host (the workstation), light work on the light host

HEAVY_MARKERS = {   # files in a repo (up to 3 levels deep) that mean it needs the workstation
    "AndroidManifest.xml": "an Android app",      # (a Gradle build counts only with the Android plugin: android=)
    "*.uproject": "an Unreal project", "*.uplugin": "an Unreal plugin", "*.blend": "Blender files",
    "project.godot": "a Godot project", "ProjectVersion.txt": "a Unity project", "src-tauri": "a desktop (Tauri) app",
}
HEAVY_WORDS = [   # (regex, what it needs) on the task text; word-bounded, case-insensitive
    (r"android|adb|apks?|aab|gradle|emulators?|avd|play store", "Android SDK/emulator"),   # gradle: see below
    (r"unreal|ue[45]|uproject|blender|godot|unity", "Unreal/Blender/game engine"),
    (r"gpus?|cuda|nvidia|vulkan|opengl|rocm|vram", "the GPU"),
    (r"desktop (?:app|apps|application|environment|session)|kwin|kde|plasma|wayland|x11|screenshots?|"
     r"screen ?record\w*|electron|tauri", "the display/desktop"),
    (r"usb|bluetooth|arduino|esp32|serial port|firmware|webcam|microphone", "local hardware"),
    (r"sunshine|moonlight|steam|game ?stream\w*", "game streaming"),
]
_HEAVY_RX = [(re.compile(rf"\b(?:{rx})\b", re.I), why) for rx, why in HEAVY_WORDS]
_NEG_RX = re.compile(r"\b(?:no|not|without|never|non|don'?t need|doesn'?t need|no need for)[\s-]+(?:\w+[\s-]+)?$", re.I)
# Gradle also builds Minecraft mods/plugins (light work): the bare word counts only without these
_MC_RX = re.compile(r"\b(?:minecraft|paper|spigot|bukkit|fabric|forge|neoforge|velocity|bungeecord)\b", re.I)
HOST_FILE = ".aetheris-host"
GPU_DEPS_RX = r"torch|tensorflow|cuda|jax\[cuda|onnxruntime-gpu"


@dataclasses.dataclass
class Decision:
    host: Host            # where it should start
    heavy: bool
    reason: str
    forced: bool = False  # the owner's own words / an explicit host: no silent fallback, and uncommitted work may go


def light_host() -> Host | None:
    """The host light agents start on: workers.placement.light_host, else the first enabled auto host that isn't
    the default one or the mirror's standby. None = none configured."""
    hs = hosts()
    name = str(pcfg("light_host") or "").strip()
    if name:
        h = resolve(name)
        if h is None or not h.enabled or h.default:
            log.warning("workers.placement.light_host %r: not an enabled non-default host", name)
            return None
        return h
    for h in hs.values():
        if not h.default and h.enabled and h.auto and not mirror_conflict(h):
            return h
    return None


def _names(h: Host) -> list[str]:
    out = {h.id.lower(), h.label.lower()}
    if h.default:
        out |= {"workstation", "the workstation", "main host", "default host"}
    return sorted((n for n in out if n), key=len, reverse=True)


def owner_host(text: str) -> Host | None:
    """The host the owner's words name for the work ("on <host>", "use <host>"), else None. 'not on X' is no
    request."""
    if not text:
        return None
    best = None
    for h in hosts().values():
        if not h.enabled:
            continue
        alt = "|".join(re.escape(n).replace("\\ ", "\\s+") for n in _names(h))
        rx = re.compile(rf"\b(?:on|use|using)\s+(?:the\s+)?(?:{alt})(?:\s+(?:host|box|machine|server|vm))?\b", re.I)
        for m in rx.finditer(text):
            if re.search(r"(?:\bnot|\bnever|n't|\bno)(?:\s+\w+){0,3}\s*$", text[max(0, m.start() - 30):m.start()],
                         re.I):
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), h)
            break
    return best[1] if best else None


def heavy_words(text: str) -> list[str]:
    """What the task text says it needs from the workstation (e.g. ['Android SDK/emulator (gradle)'])."""
    out = []
    mc = bool(_MC_RX.search(text or ""))
    for rx, why in _HEAVY_RX:
        for m in rx.finditer(text or ""):
            if _NEG_RX.search(text[max(0, m.start() - 30):m.start()]):
                continue
            if mc and m.group(0).lower() == "gradle":
                continue
            out.append(f"{why} ({m.group(0).lower()})")
            break
    return out


def markers_cmd(path: str) -> str:
    """Shell printing what in a repo means heavy work: override=<.aetheris-host>, marker=<file>, electron=1,
    gpu=<file>; exists=0 when it isn't there."""
    q = _q(path)
    names = " -o ".join(f"-name {_q(n)}" for n in HEAVY_MARKERS)
    return (f"cd {q} 2>/dev/null || {{ echo exists=0; exit 0; }}; echo exists=1; "
            f"[ -f {HOST_FILE} ] && echo \"override=$(head -c 64 {HOST_FILE} | head -1 | tr -d '\\r')\"; "
            "find . -maxdepth 3 \\( -name node_modules -o -name .git -o -name .venv -o -name venv \\) -prune -o "
            f"\\( {names} \\) -print 2>/dev/null | head -5 | sed 's/^/marker=/'; "
            "find . -maxdepth 3 \\( -name node_modules -o -name .git \\) -prune -o -name 'build.gradle*' -print "
            "2>/dev/null | head -20 | xargs -r grep -lE 'com\\.android|android \\{' 2>/dev/null | head -1 "
            "| sed 's/^/android=/'; "
            "for f in package.json */package.json; do [ -f \"$f\" ] && grep -q '\"electron\"' \"$f\" && echo electron=1 "
            "&& break; done; "
            "for f in requirements*.txt pyproject.toml environment.yml; do [ -f \"$f\" ] && "
            f"grep -qiE {_q(GPU_DEPS_RX)} \"$f\" && echo \"gpu=$f\" && break; done; true")


def repo_heavy(out: str) -> tuple[str, list[str]]:
    """(the .aetheris-host override or "", what the repo's files say it needs) from markers_cmd's output."""
    override, why = "", []
    for line in (out or "").splitlines():
        k, _, v = line.partition("=")
        v = v.strip()
        if k == "override":
            override = v
        elif k == "marker" and v:
            base = v.rsplit("/", 1)[-1]
            what = HEAVY_MARKERS.get(base) or next((d for n, d in HEAVY_MARKERS.items()
                                                    if n.startswith("*") and base.endswith(n[1:])), base)
            item = f"{what} ({v.removeprefix('./')})"
            if not any(x.startswith(what) for x in why):
                why.append(item)
        elif k == "android" and v:
            why.append(f"an Android Gradle build ({v.removeprefix('./')})")
        elif k == "electron":
            why.append("a desktop (Electron) app")
        elif k == "gpu":
            why.append(f"GPU libraries ({v})")
    return override, why


def _project_override(project: str, cwd: str) -> str:
    m = pcfg("projects") or {}
    if not isinstance(m, dict) or not m:
        return ""
    keys = {(project or "").strip().lower(), (cwd or "").rstrip("/").rsplit("/", 1)[-1].lower()}
    try:
        from . import threads
        keys.add(threads.canonical(project or ""))
    except Exception:
        pass
    for k, v in m.items():
        if str(k).strip().lower() in keys and v:
            return str(v).strip()
    return ""


def _to_host(word: str, light: Host | None) -> tuple[Host | None, bool | None]:
    """A config/file override word -> (host, heavy): heavy|workstation|default, light, or a host id/label."""
    w = (word or "").strip().lower()
    dflt = hosts()[default_id()]
    if w in ("heavy", "workstation", "default", "main"):
        return dflt, True
    if w == "light":
        return light, False
    h = resolve(w)
    if h is None or not h.enabled:
        return None, None
    return h, h.default


async def classify(run, cwd: str, project: str = "", brief: str = "", requested: Host | None = None) -> Decision:
    """Heavy (the default host) or light (light_host()) for a new agent, first match wins: an explicit host, the
    owner's words in the task ("on <host>"), workers.placement.projects, the repo's .aetheris-host file, the repo's
    files (Gradle/Android, Unreal, Blender, Godot/Unity, Electron/Tauri, GPU libraries), the task's words
    (android, emulator, gpu, unreal, desktop, usb, ...); anything else is light."""
    dflt = hosts()[default_id()]
    light = light_host()
    if requested is not None:
        return Decision(requested, requested.default, "the host was named for this start", True)
    h = owner_host(brief)
    if h is not None:
        return Decision(h, h.default, f"the owner's words name {h.label}", True)
    ov = _project_override(project, cwd)
    if ov:
        h, heavy = _to_host(ov, light)
        if h is not None:
            return Decision(h, bool(heavy), f"workers.placement.projects says {ov}")
        log.warning("workers.placement.projects: %r for %s names no enabled host", ov, project)
    try:
        rc, out = await run(dflt.target, markers_cmd(cwd), 30)
    except Exception as e:
        rc, out = 1, str(e)
    exists = rc == 0 and "exists=1" in out
    if rc == 0 and not exists and light is not None:       # a repo that lives only on the light host
        try:
            rc2, out2 = await run(light.target, markers_cmd(map_path(cwd, dflt.home, light.home)), 30)
            if rc2 == 0 and "exists=1" in out2:
                out = out2
        except Exception:
            pass
    override, files = repo_heavy(out if rc == 0 else "")
    if override:
        h, heavy = _to_host(override, light)
        if h is not None:
            return Decision(h, bool(heavy), f"the repo's {HOST_FILE} says {override}")
    if files:
        return Decision(dflt, True, "the repo has " + ", ".join(files))
    words = heavy_words(brief)
    if words:
        return Decision(dflt, True, "the task needs " + ", ".join(words))
    if light is None:
        return Decision(dflt, False, "light work, but no light host is configured (workers.placement.light_host)")
    return Decision(light, False, "light work (nothing in the repo or the task needs the workstation)")


GIT_ENV = "export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never; "
AUTH_NOTE_KEY = "placement-git-access:{host}"


def remote_check_cmd(url: str) -> str:
    """Can this host read the repo's remote without a prompt (git ls-remote)?"""
    return f"{GIT_ENV}git ls-remote -q {_q(url)} HEAD >/dev/null 2>&1 && echo remote-ok || echo remote-fail"


def tree_copy_cmds(src_cwd: str, dst_cwd: str, exclude: list[str]) -> tuple[str, str]:
    """(source side, target side) of a full tree copy (.git and uncommitted work included, rebuildable folders
    left out): the same copy a move with sync_tree makes."""
    ex = " ".join(f"--exclude={_q(x)}" for x in exclude)
    return (f"tar -C {_q(src_cwd)} {ex} -cf - .",
            f"mkdir -p {_q(dst_cwd)} && tar -C {_q(dst_cwd)} -xpf -")


async def _host_ok(manager, run, h: Host, forced: bool) -> str | None:
    """Why h can't take a new agent now (None = it can): answering with a checkout and claude; unless the owner
    named it, also not full (max_agents) and not over its load/memory limits."""
    why = mirror_conflict(h) or await _ready(run, h)
    if why or forced:
        return why
    return admits(h, live_on(manager, h.id), await host_load(h, run))


def _clear_told(key: str) -> None:
    try:
        from . import governor
        told = db.kv_get(governor.KV_TOLD, []) or []
        if key in told:
            db.kv_set(governor.KV_TOLD, [k for k in told if k != key])
    except Exception:
        pass


async def place_light(run, pipe_fn, src: Host, dst: Host, cwd: str, forced: bool = False,
                      tell=None) -> tuple[str | None, str]:
    """Bring the repo at cwd (a path on src, the default host) to dst for a new agent. -> (why it can't, None = it
    can; what was done, one line for the agent). A repo only on dst, or new, needs nothing. Otherwise:
    a clean, pushed git repo with a remote is cloned (or fetched) on dst at the same branch and commit
    (a newer copy already there of the same branch is kept); before that `git ls-remote` must work on dst, else
    the owner is told once to set up GitHub access there. A repo with no remote, or not git, is copied as a whole
    tree (only to an empty place). Uncommitted/unpushed/stashed work stays on src unless forced (the owner named
    the host: then the tree is copied as it is). Never touches a copy on dst that holds its own work."""
    dst_cwd = map_path(cwd, src.home, dst.home)
    excl = list(pcfg("tree_exclude") if pcfg("tree_exclude") is not None else DEFAULT_TREE_EXCLUDE)
    ttl = float(pcfg("transfer_timeout_s") or 3600)
    try:
        s = await inspect(run, src, cwd, excl)
        d = await inspect(run, dst, dst_cwd, excl)
    except _Fail as e:
        return str(e), ""
    s_has = bool(s.get("exists") and s.get("nonempty"))
    d_has = bool(d.get("exists") and d.get("nonempty"))
    if not s_has:
        return None, (f"the repo is on {dst.label} already" if d_has else "a new project")
    if s.get("git") and not s.get("top"):
        return f"the repo is inside a bigger git repo on {src.label} (only whole repos go to another host)", ""
    if d_has and d.get("git") and not d.get("top"):
        return f"on {dst.label} that path is inside another git repo", ""
    d_work = d_has and (not d.get("git") or d.get("dirty") or d.get("unpushed") or d.get("stashes"))

    async def copy_tree(why_copy: str) -> tuple[str | None, str]:
        if d_has:
            if d.get("fp") and d.get("fp") == s.get("fp") and d.get("head", "") == s.get("head", ""):
                return None, f"the copy on {dst.label} is already the same"
            return (f"{dst.label} already holds a different copy at {dst_cwd} (move the agent there with "
                    "workers action=move, or clear that copy)"), ""
        try:
            _safe_path(dst_cwd, dst)
        except _Fail as e:
            return str(e), ""
        left, right = tree_copy_cmds(cwd, dst_cwd, excl)
        rc, out = await pipe_fn(src.target, left, dst.target, right, ttl)
        got = await inspect(run, dst, dst_cwd, excl) if rc == 0 else {}
        if rc != 0 or got.get("fp") != s.get("fp") or got.get("head", "") != s.get("head", ""):
            await run(dst.target, f"rm -rf {_q(dst_cwd)}", 300)
            return (f"copying the tree to {dst.label} failed" + (f": {out.strip()[-200:]}" if rc else
                                                                 " (the copy differs from the original)")), ""
        return None, f"{why_copy}: the whole tree was copied from {src.label} as it is (verified)"

    if not s.get("git"):
        return await copy_tree("not a git repo")
    work = [f"{s['dirty']} uncommitted change(s)" if s.get("dirty") else "",
            f"{s['unpushed']} unpushed commit(s)" if s.get("unpushed") and s.get("remote_url") else "",
            f"{s['stashes']} stash(es)" if s.get("stashes") else ""]
    work = [x for x in work if x]
    if work:
        if not forced:
            return (f"the copy on {src.label} has {', '.join(work)} (commit and push it, or name {dst.label} for "
                    "the start to copy it as it is)"), ""
        return await copy_tree(f"the owner named {dst.label} ({', '.join(work)} included)")
    if not s.get("remote_url") or not s.get("head"):
        return await copy_tree("no git remote" if not s.get("remote_url") else "no commits yet")
    if d_work:
        return f"the copy on {dst.label} has its own uncommitted, unpushed or non-git work at {dst_cwd}", ""
    head, branch, up = s["head"], s.get("branch") or "", s.get("upstream") or ""
    if d_has and d.get("head") == head and (d.get("branch") or "") == branch:
        return None, f"the repo on {dst.label} is already at {head[:12]}"
    rc, out = await run(dst.target, remote_check_cmd(s["remote_url"]), 60)
    key = AUTH_NOTE_KEY.format(host=dst.id)
    if rc != 0 and "remote-" not in out:
        return f"{dst.label} didn't answer the remote check", ""
    if "remote-ok" not in out:
        if tell is not None:
            try:
                tell(key, f"Set up GitHub access on {dst.label} to run light agents there (git ls-remote of "
                          f"{s['remote_url']} fails there); until then they start on {src.label}.")
            except Exception:
                log.exception("placement: telling the owner")
        return f"{dst.label} can't read the repo's remote {s['remote_url']} (no GitHub access there yet)", ""
    _clear_told(key)
    co = f"git checkout -q -B {_q(branch)} {_q(head)}" if branch else f"git checkout -q --detach {_q(head)}"
    co += f" && {{ git branch -q --set-upstream-to={_q(up)} 2>/dev/null || true; }}" if branch and up else ""
    if d_has:
        keep = (f"[ \"$(git symbolic-ref -q --short HEAD)\" = {_q(branch)} ] && "
                f"git merge-base --is-ancestor {_q(head)} HEAD && echo kept=$(git rev-parse HEAD)") if branch else "false"
        cmd = f"{GIT_ENV}cd {_q(dst_cwd)} && git fetch -q --all && {{ {keep} || {{ {co}; }}; }}"
        made = False
    else:
        try:
            _safe_path(dst_cwd, dst)
        except _Fail as e:
            return str(e), ""
        cmd = (f"{GIT_ENV}mkdir -p {_q(dst_cwd.rsplit('/', 1)[0])} && git clone -q {_q(s['remote_url'])} "
               f"{_q(dst_cwd)} && cd {_q(dst_cwd)} && {co}")
        made = True
    rc, out = await run(dst.target, cmd, ttl)
    kept = re.search(r"kept=([0-9a-f]{40,64})", out or "")
    got = await inspect(run, dst, dst_cwd, excl) if rc == 0 else {}
    want_head = kept.group(1) if kept else head
    if rc != 0 or got.get("head") != want_head or got.get("dirty"):
        if made:
            await run(dst.target, f"rm -rf {_q(dst_cwd)}", 300)
        return (f"bringing the repo on {dst.label} to {head[:12]} failed"
                + (f": {out.strip()[-200:]}" if rc else " (not at that commit, clean, afterwards)")), ""
    if kept:
        return None, (f"the repo on {dst.label} already has newer commits on {branch} ({want_head[:12]}, "
                      f"{src.label} is at {head[:12]}); kept")
    return None, (f"the repo was {'cloned' if made else 'fetched'} on {dst.label} at "
                  f"{(branch + ' ') if branch else ''}{head[:12]} (the {src.label} copy's commit); gitignored "
                  f"local files (.env and such) are not there")


def balance_key(ld: dict) -> float:
    """Real load of a host for balancing (pure): the worse of load per CPU and RAM in use (0..1+); unknown = 1."""
    if not ld:
        return 1.0
    return max(ld["load1"] / max(1, ld["cpus"]), float(ld.get("mem_percent") or 0) / 100)


async def least_loaded(manager, run) -> Host | None:
    """Among enabled automatic hosts that admit a new agent (default host included), the one with the most real
    headroom (balance_key); None when none admits."""
    best = None
    for h in hosts().values():
        if not h.enabled or not h.auto or mirror_conflict(h):
            continue
        ld = await host_load(h, run)
        if admits(h, live_on(manager, h.id), ld) is not None:
            continue
        k = (balance_key(ld), not h.default, h.id)
        if best is None or k < best[0]:
            best = (k, h)
    return best[1] if best else None


async def _choose_classify(manager, cwd, want, run, project, brief, tell, done, pipe_fn) -> Placed:
    dflt = hosts()[default_id()]
    dec = await classify(run, cwd, project, brief, want)
    h = dec.host
    if not dec.heavy and not dec.forced and pcfg("balance", True):
        # the owner's policy (12-27): only GPU/display/local-hardware work is pinned to the default host; everything
        # else starts where there is more real headroom (load and RAM), the default host included
        lh = await least_loaded(manager, run)
        if lh is not None:
            h = lh
            dec = Decision(h, dec.heavy, f"{dec.reason}; least-loaded host by load and RAM", dec.forced)
    if h.default:
        if not dec.forced:   # heavy: a repo that so far lives only on another host can't be worked on here
            here = await _present(run, dflt, cwd)
            if here is False:
                for o in hosts().values():
                    if not o.default and o.enabled and await _present(run, o, map_path(cwd, dflt.home, o.home)):
                        raise PlacementError(f"{dec.reason}, so it belongs on {dflt.label}, but the repo is only on "
                                             f"{o.label}: start it there with host={o.id}, or bring the repo to "
                                             f"{dflt.label} first")
        return done(dflt, cwd, f"{'heavy' if dec.heavy else 'classify'}: {dec.reason}")
    why = await _host_ok(manager, run, h, dec.forced)
    note = ""
    if why is None:
        why, note = await place_light(run, pipe_fn, dflt, h, cwd, dec.forced, tell)
    if why is None:
        brief_note = (f"(Placement: you run on {h.label}, not on {dflt.label}: {dec.reason}; {note}. Work that "
                      f"needs {dflt.label}'s GPU, display, Android SDK or local hardware can't run here: say so "
                      "with tell_owner.)")
        return done(h, map_path(cwd, dflt.home, h.home), f"light: {dec.reason}; {note}", brief_note)
    if dec.forced:
        done(dflt, cwd, f"REFUSED {h.id}: {dec.reason}, but {why}")   # audit only: nothing starts
        raise PlacementError(f"not on {h.label}: {why}")
    # the light host can't take it: any other host that admits it (N hosts), most headroom first; the default host
    # only when it admits too or nothing else can (never "no compute")
    for o in await spread(manager, run, exclude={h.id, dflt.id}):
        why2, note2 = await place_light(run, pipe_fn, dflt, o, cwd, False, tell)
        if why2 is None:
            return done(o, map_path(cwd, dflt.home, o.home), f"spread: {h.label} {why}; {note2}",
                        f"(Placement: you run on {o.label}: {dec.reason}; {note2}.)")
    return done(dflt, cwd, f"fallback to {dflt.label}: {dec.reason}, but {why}")


async def spread(manager, run, exclude: set | None = None) -> list[Host]:
    """Enabled automatic hosts that admit a new agent now, most headroom first."""
    out = []
    for h in hosts().values():
        if not h.enabled or not h.auto or h.id in (exclude or set()) or mirror_conflict(h):
            continue
        live = live_on(manager, h.id)
        ld = await host_load(h, run)
        if admits(h, live, ld) is None:
            out.append((score(live, max(h.max_agents, 1), ld), h.id, h))
    return [h for _, _, h in sorted(out, key=lambda t: t[:2])]


# ---- repo inspection and the tree plan

def inspect_cmd(path: str, exclude: list[str] | None = None) -> str:
    """Shell that prints key=value lines describing a directory: exists, nonempty, git, top (repo top level ==
    this directory), head, branch, upstream, remote_url, dirty, unpushed, stashes, fp (fingerprint of the whole
    working state: status + diff against HEAD + untracked file contents; for a plain directory every file's hash)."""
    q = _q(path)
    prune = " -o ".join(f"-name {_q(x)}" for x in (exclude or []))
    find = (f"find . \\( {prune} \\) -prune -o -type f -print0" if prune else "find . -type f -print0")
    return (
        f"if ! cd {q} 2>/dev/null; then echo exists=0; exit 0; fi; echo exists=1; "
        "if [ -n \"$(ls -A 2>/dev/null)\" ]; then echo nonempty=1; else echo nonempty=0; fi; "
        "t=$(git rev-parse --show-toplevel 2>/dev/null); "
        "if [ -n \"$t\" ]; then echo git=1; "
        "if [ \"$(cd \"$t\" && pwd -P)\" = \"$(pwd -P)\" ]; then echo top=1; else echo top=0; fi; "
        "echo head=$(git rev-parse -q --verify HEAD 2>/dev/null); "
        "echo branch=$(git symbolic-ref -q --short HEAD 2>/dev/null); "
        "echo upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null); "
        "echo remote_url=$(git remote get-url origin 2>/dev/null); "
        "echo dirty=$(git status --porcelain --untracked-files=all 2>/dev/null | wc -l); "
        "echo unpushed=$(git log --branches --not --remotes --oneline 2>/dev/null | wc -l); "
        "echo stashes=$(git stash list 2>/dev/null | wc -l); "
        "echo fp=$({ git status --porcelain=v1 --untracked-files=all; git diff HEAD --binary 2>/dev/null; "
        "git ls-files -o --exclude-standard -z | xargs -0 -r sha256sum; } | sha256sum | cut -c1-64); "
        "else echo git=0; "
        f"echo files=$({find} | tr -cd '\\0' | wc -c); "
        f"echo fp=$({find} | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum | cut -c1-64); fi")


def parse_kv(out: str) -> dict:
    d: dict = {}
    for line in (out or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[a-z_]+", k):
            v = v.strip()
            d[k] = int(v) if k in ("exists", "nonempty", "git", "top", "dirty", "unpushed", "stashes", "files") \
                and v.lstrip("-").isdigit() else v
    return d


async def inspect(run, h: Host, path: str, exclude: list[str] | None = None) -> dict:
    rc, out = await run(h.target, inspect_cmd(path, exclude), 300)
    d = parse_kv(out)
    if rc != 0 or "exists" not in d:
        raise _Fail(f"couldn't inspect {path} on {h.label}: {out.strip()[-300:] or f'exit {rc}'}")
    return d


def plan_tree(src: dict, dst: dict, sync_tree: bool) -> str:
    """How the repo gets to the target: none (already the same) | git (clone/checkout the same pushed commit) |
    sync (copy the whole tree, .git and uncommitted work included). Raises Refused when work would be lost."""
    if not src.get("exists"):
        raise Refused("the agent's directory doesn't exist on its host")
    if src.get("git") and not src.get("top"):
        raise Refused("the agent's directory is inside a bigger git repo (not its top level); moving only part of a "
                      "repo isn't supported")
    if dst.get("exists") and dst.get("git") and not dst.get("top"):
        raise Refused("on the target that path is inside another git repo")
    dst_own = bool(dst.get("exists") and dst.get("nonempty"))
    dst_work = dst_own and (not dst.get("git") or dst.get("dirty") or dst.get("unpushed") or dst.get("stashes"))
    if sync_tree:
        return "sync"
    if not src.get("git"):
        if not src.get("nonempty"):
            return "none" if not dst_own else _refuse_dst()
        raise Refused("it isn't a git repo, so only a full copy of the directory can move it (sync_tree=true)")
    work = [f"{src['dirty']} uncommitted change(s)" if src.get("dirty") else "",
            f"{src['unpushed']} unpushed commit(s)" if src.get("unpushed") else "",
            f"{src['stashes']} stash(es)" if src.get("stashes") else ""]
    work = [x for x in work if x]
    if work:
        raise Refused(f"the repo has {', '.join(work)}: commit and push first, or move with sync_tree=true (copies "
                      "the working tree as it is, .git included)")
    if not src.get("head"):
        return "none" if not dst_own else _refuse_dst()
    if dst_work:
        _refuse_dst()
    if dst_own and dst.get("head") == src["head"]:
        return "none"
    if not dst_own and not src.get("remote_url"):
        raise Refused("the repo has no remote to clone from on the target: move with sync_tree=true")
    return "git"


def _refuse_dst():
    raise Refused("the target already holds its own uncommitted, unpushed or non-git work at that path: move with "
                  "sync_tree=true (the target's copy is moved aside into a backup, never deleted)")


# ---- dependencies (injected; defaults are the real thing)

@dataclasses.dataclass
class Deps:
    sh: Callable[[str, str, float], Awaitable[tuple[int, str]]] = sh
    pipe: Callable[[str, str, str, str, float], Awaitable[tuple[int, str]]] = pipe
    stop: Callable | None = None          # async (w) -> None: hard stop (both halves)
    resume: Callable | None = None        # async (w, prompt) -> None
    verify: Callable | None = None        # async (w) -> (ok, detail)
    set_record: Callable | None = None    # (w, host_id, cwd) -> None
    archived: Callable | None = None      # (w) -> bool
    held: Callable | None = None          # () -> bool
    owner_stopped: Callable | None = None  # (w) -> bool
    siblings: Callable | None = None      # (w) -> list of other open workers in its repo
    audit: Callable | None = None         # (action, detail) -> None
    now: Callable[[], float] = time.time


async def _stop(w) -> None:
    """The hard stop (control.kill_agent: both halves, SIGKILL). It marks the agent owner-stopped; unless the owner
    had stopped it before, that mark is lifted again and the agent is left suspended (moving it is not the owner's
    stop; nothing restarts it meanwhile because a running move blocks every start, see moving())."""
    from . import control
    from .workers import clear_owner_stopped, owner_stopped
    was = w.id in owner_stopped()
    await control.kill_agent(w, "move", 30)
    if not was:
        clear_owner_stopped(w.id)
        w.set_status("suspended")


async def _resume(w, prompt: str) -> None:
    from .workers import clear_owner_stopped
    clear_owner_stopped(w.id)
    await w.send(prompt)


async def _verify(w) -> tuple[bool, str]:
    from .workers import manager
    return await manager.verify_started(w, max(8.0, float(pcfg("verify_seconds") or 20)))


def set_record(w, hid: str, cwd: str) -> None:
    """Point an agent at a host: its placement, its cwd there, and a fresh read position for its detached output
    (the old host's runner generation means nothing on the new one)."""
    assign(w.id, hid)
    if cwd and cwd != w.cwd:
        db.ex("UPDATE workers SET cwd=? WHERE id=?", cwd, w.id)
        w.cwd = cwd
    from .workers import KV_RUNNER_POS
    pos = db.kv_get(KV_RUNNER_POS, {}) or {}
    if pos.pop(w.id, None) is not None:
        db.kv_set(KV_RUNNER_POS, pos)
    w._rt_gen, w._rt_offset = "", 0


def _archived(w) -> bool:
    from .workers import is_archived
    return is_archived(w.project)


def _held() -> bool:
    from . import hold
    return hold.active() and not hold.overridden()


def _owner_stopped(w) -> bool:
    from .workers import owner_stopped
    return w.id in owner_stopped()


def _siblings(w) -> list:
    from .workers import manager
    return [x for x in manager.in_repo(w.cwd) if x.id != w.id and x.status not in ("stopped", "gone")]


def default_deps(by: str = "aetheris") -> Deps:
    return Deps(sh=sh, pipe=pipe, stop=_stop, resume=_resume, verify=_verify, set_record=set_record,
                archived=_archived, held=_held, owner_stopped=_owner_stopped, siblings=_siblings,
                audit=lambda action, detail: db.audit(by, action, detail[:900]))


def _fill(d: Deps | None, by: str) -> Deps:
    base = default_deps(by)
    if d is None:
        return base
    for f in dataclasses.fields(Deps):
        if getattr(d, f.name) is None:
            setattr(d, f.name, getattr(base, f.name))
    return d


# ---- move

_MOVING: dict[str, str] = {}     # worker id -> target host id, while a move runs


def moving(wid: str) -> str | None:
    """The host an agent is being moved to right now (nothing may start it meanwhile), else None."""
    return _MOVING.get(wid)


@dataclasses.dataclass
class MoveResult:
    ok: bool
    wid: str
    src: str
    dst: str
    text: str
    mode: str = ""
    steps: list = dataclasses.field(default_factory=list)
    backups: list = dataclasses.field(default_factory=list)
    rolled_back: bool = False
    refused: bool = False


MOVE_PROMPT = ("({name}) This session was moved from {src} to {dst} ({by} asked): same session, the repo at {cwd}. "
               "{tree}{cut}Check the state first (git status/log, the files you were editing), then continue your "
               "task.")
ROLLBACK_PROMPT = ("({name}) Moving this session to {dst} failed and was undone: you are on {src} again, nothing "
                   "changed here. {cut}Check the state first, then continue your task.")


def count_cmd(sid: str) -> str:
    """Shell printing how many claude processes hold this session id."""
    return (f"n=0; for p in $(pgrep -x claude); do grep -qa -- {sid} /proc/$p/cmdline 2>/dev/null && n=$((n+1)); "
            "done; echo held=$n")


def reap_hard_cmd(sid: str) -> str:
    from .workers import reap_cmd
    return reap_cmd(sid, hard=True)


# top-level names in a home that a move never moves aside or removes (a repo directly in the home, like
# ~/INISOnline, is fine; these are not repos)
PROTECTED_TOP = {"Projects", "aetheris", "bin", "snap", "Desktop", "Documents", "Downloads", "go", "node_modules"}


def _safe_path(p: str, h: Host) -> str:
    """A path the move may move aside or remove on h: absolute, under the home, and either at least two levels
    below it or one level below it that is not a dot directory, the Aetheris checkout or another PROTECTED_TOP."""
    import posixpath
    n = posixpath.normpath(p)
    home = h.home.rstrip("/")
    depth = n.count("/") - home.count("/")
    top = n[len(home) + 1:].split("/", 1)[0] if n.startswith(home + "/") else ""
    checkout = h.remote_dir.rstrip("/").rsplit("/", 1)[-1] if h.remote_dir else ""
    if (n != p.rstrip("/") or not top or depth < 1
            or (depth == 1 and (top.startswith(".") or top in PROTECTED_TOP or top == checkout))):
        raise _Fail(f"refusing to touch {p} on {h.label} (not a safe path under {h.home})")
    return n


class _Undo:
    """Shell commands that undo target changes, run newest first."""

    def __init__(self):
        self.cmds: list[tuple[str, str]] = []   # (target, cmd)

    def add(self, target: str, cmd: str) -> None:
        self.cmds.append((target, cmd))

    async def run(self, run) -> list[str]:
        errs = []
        for target, cmd in reversed(self.cmds):
            rc, out = await run(target, cmd, 600)
            if rc != 0:
                errs.append(out.strip()[-200:] or f"exit {rc}")
        self.cmds.clear()
        return errs


async def _ready(run, h: Host) -> str | None:
    """Why h can't run an agent (None = it can): answering, the Aetheris checkout's venv, the claude CLI."""
    py = f"{h.remote_dir}/.venv/bin/python"
    rc, out = await run(h.target, f"test -x {_q(py)} && echo venv-ok; {{ command -v claude >/dev/null || test -x "
                                  f"{_q(h.home + '/.local/bin/claude')}; }} && echo claude-ok; echo probe-ok", 45)
    if rc != 0 or "probe-ok" not in out:
        return f"{h.label} isn't answering"
    if "venv-ok" not in out:
        return f"{h.label} has no Aetheris checkout with a venv at {h.remote_dir}"
    if "claude-ok" not in out:
        return f"{h.label} has no claude CLI"
    return None


async def _held_count(run, h: Host, sid: str) -> int | None:
    rc, out = await run(h.target, count_cmd(sid), 30)
    m = re.search(r"held=(\d+)", out or "")
    return int(m.group(1)) if rc == 0 and m else None


async def _find_session(run, h: Host, sid: str) -> str | None:
    rc, out = await run(h.target, f"ls -t {_q(h.home)}/.claude/projects/*/{sid}.jsonl 2>/dev/null | head -1", 30)
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip().startswith("/")]
    p = lines[-1] if lines else ""
    return p if rc == 0 and p.endswith(f"/{sid}.jsonl") else None


async def _sha(run, h: Host, path: str) -> str:
    rc, out = await run(h.target, f"sha256sum {_q(path)} | cut -c1-64", 120)
    return out.strip() if rc == 0 and re.fullmatch(r"[0-9a-f]{64}", out.strip()) else ""


async def move_agent(w, target: str, *, sync_tree: bool = False, resume: bool = True, by: str = "aetheris",
                     deps: Deps | None = None) -> MoveResult:
    """Move one agent to another worker host (see the module doc). Never raises for an expected failure: the
    result says what happened (refused = nothing was touched; rolled_back = it was undone)."""
    d = _fill(deps, by)
    src = host_of(w)
    dst = resolve(target)
    res = MoveResult(False, w.id, src.id, dst.id if dst else str(target), "")

    def step(s: str) -> None:
        res.steps.append(s)
        log.info("move %s: %s", w.id, s)

    def refuse(why: str) -> MoveResult:
        res.text, res.refused = f"Not moved: {why}.", True
        d.audit("agent_move_refused", f"{w.id} ({w.project}) {src.id} -> {res.dst}: {why}")
        return res

    if dst is None or not dst.enabled:
        return refuse(f"no worker host {target!r} (hosts: {', '.join(h.id for h in hosts().values() if h.enabled)})")
    if dst.id == src.id:
        return refuse(f"{w.id} already runs on {src.label}")
    why = mirror_conflict(dst)
    if why:
        return refuse(why)
    if not SID_RE.fullmatch(w.session_id or ""):
        return refuse(f"{w.id} has no valid session id")
    if moving(w.id):
        return refuse(f"{w.id} is already being moved to {moving(w.id)}")
    if d.archived(w):
        return refuse(f"{w.project} is archived")
    if d.held():
        return refuse("the owner's hold is on (nothing starts or resumes until it is cleared)")
    sib = d.siblings(w)
    if sib:
        return refuse(f"other agents are open in the same repo ({', '.join(x.id for x in sib)}); stop or move them "
                      "first, so the repo never splits across hosts")
    if resume and d.owner_stopped(w) and by != "owner":
        resume = False      # an owner-stopped agent resumes only on the owner's word: moved, not started
    _MOVING[w.id] = dst.id
    try:
        return await _move(w, src, dst, sync_tree, resume, by, d, res, step, refuse)
    finally:
        _MOVING.pop(w.id, None)


async def _move(w, src: Host, dst: Host, sync_tree: bool, resume: bool, by: str, d: Deps, res: MoveResult,
                step, refuse) -> MoveResult:
    run = d.sh
    sid = w.session_id
    src_cwd = w.cwd
    dst_cwd = map_path(src_cwd, src.home, dst.home)
    excl = list(pcfg("tree_exclude") if pcfg("tree_exclude") is not None else DEFAULT_TREE_EXCLUDE)
    ttl = float(pcfg("transfer_timeout_s") or 3600)
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(d.now()))
    # 1. preflight: nothing is touched before this passes
    for h in (src, dst):
        why = await _ready(run, h)
        if why:
            return refuse(why)
    try:
        plan = plan_tree(await inspect(run, src, src_cwd, excl), await inspect(run, dst, dst_cwd, excl), sync_tree)
        sess = await _find_session(run, src, sid)
    except Refused as e:
        return refuse(str(e))
    except _Fail as e:
        return refuse(str(e))
    if sess is None and getattr(w, "started_once", True):
        return refuse(f"its Claude Code session ({sid}) isn't on {src.label}")
    step(f"preflight ok: tree plan {plan}, session {'found' if sess else 'not started yet'}")
    # 2. stop hard, and make sure nothing holds the session any more
    was_busy = bool(w.busy or w.proc_alive() or (getattr(w, "relaying", None) and w.relaying()))
    await d.stop(w)
    held = await _held_count(run, src, sid)
    if held:
        await run(src.target, reap_hard_cmd(sid), 60)
        held = await _held_count(run, src, sid)
    undo = _Undo()
    copied_session: list[str] = []

    async def back(why: str) -> MoveResult:
        errs = await undo.run(run)
        d.set_record(w, src.id, src_cwd)
        _MOVING.pop(w.id, None)      # the move is over: the resume below may start it (on the source again)
        res.rolled_back = True
        note = ""
        if was_busy and resume:
            try:
                await d.resume(w, ROLLBACK_PROMPT.format(name=config.NAME, src=src.label, dst=dst.label,
                                                         cut="A turn was in progress and was cut by the move. "))
                note = " It was resumed there."
            except Exception as e:
                note = f" Resuming it there failed too ({type(e).__name__}: {e})."
        res.text = (f"Move of {w.id} to {dst.label} failed and was undone: {why}. It stays on {src.label}.{note}"
                    + (f" Undo problems: {'; '.join(errs)}" if errs else ""))
        d.audit("agent_move_failed", f"{w.id} ({w.project}) {src.id} -> {dst.id}: {why}; undo errors: {errs}")
        return res

    if held is None or held > 0:
        return await back(f"its session still runs on {src.label} after the stop" if held else
                          f"{src.label} didn't answer after the stop")
    step("stopped; no process holds the session")
    try:
        # 3. the authoritative look, after the stop (the agent may have changed things until then)
        post = await inspect(run, src, src_cwd, excl)
        dpre = await inspect(run, dst, dst_cwd, excl)
        try:
            plan = plan_tree(post, dpre, sync_tree)
        except Refused as e:
            res.refused = True
            return await back(str(e))
        res.mode = plan
        # 4. the session
        if sess:
            sdir, sname = sess.rsplit("/", 1)
            ddir = session_dir_on(dst, src, sdir.rsplit("/", 1)[1], dst_cwd)
            _safe_path(ddir + "/x", dst)
            dj, dside = f"{ddir}/{sid}.jsonl", f"{ddir}/{sid}"
            rc, out = await run(dst.target, f"mkdir -p {_q(ddir)} && for p in {_q(dj)} {_q(dside)}; do "
                                            f"[ -e \"$p\" ] && mv \"$p\" \"$p{BACKUP_TAG}{ts}\" && echo \"moved=$p\"; "
                                            "done; true", 60)
            if rc != 0:
                raise _Fail(f"preparing the session directory on {dst.label}: {out.strip()[-200:]}")
            for p in (dj, dside):     # undo runs newest first: the copy is removed, then the backup returns
                if f"moved={p}" in out:
                    undo.add(dst.target, f"mv {_q(p + BACKUP_TAG + ts)} {_q(p)}")
                    res.backups.append(f"{dst.id}:{p}{BACKUP_TAG}{ts}")
            for p in (dj, dside):
                undo.add(dst.target, f"rm -rf {_q(p)}")
            rc, out = await d.pipe(src.target,
                                   f"cd {_q(sdir)} && tar -cf - {_q(sname)} $( [ -d {_q(sid)} ] && echo {_q(sid)} )",
                                   dst.target, f"tar -C {_q(ddir)} -xpf -", ttl)
            if rc != 0:
                raise _Fail(f"copying the session to {dst.label}: {out.strip()[-300:]}")
            a, b = await _sha(run, src, sess), await _sha(run, dst, dj)
            if not a or a != b:
                raise _Fail(f"the session copy on {dst.label} doesn't match the original")
            copied_session = [sess, f"{sdir}/{sid}"]
            step(f"session copied and verified ({a[:12]})")
        # 5. the tree
        if plan == "sync":
            _safe_path(dst_cwd, dst)
            parent = dst_cwd.rsplit("/", 1)[0]
            if dpre.get("exists"):
                bk = dst_cwd + BACKUP_TAG + ts
                rc, out = await run(dst.target, f"mv {_q(dst_cwd)} {_q(bk)}", 300)
                if rc != 0:
                    raise _Fail(f"moving the target's existing copy aside: {out.strip()[-200:]}")
                undo.add(dst.target, f"mv {_q(bk)} {_q(dst_cwd)}")
                res.backups.append(f"{dst.id}:{bk}")
            undo.add(dst.target, f"rm -rf {_q(dst_cwd)}")
            left, right = tree_copy_cmds(src_cwd, dst_cwd, excl)
            rc, out = await d.pipe(src.target, left, dst.target, right, ttl)
            if rc != 0:
                raise _Fail(f"copying the working tree to {dst.label}: {out.strip()[-300:]}")
            got = await inspect(run, dst, dst_cwd, excl)
            if got.get("fp") != post.get("fp") or got.get("head", "") != post.get("head", ""):
                raise _Fail(f"the tree copied to {dst.label} differs from the original (if excluded build folders "
                            "aren't gitignored there, set workers.placement.tree_exclude to [])")
            step(f"tree copied and verified ({str(post.get('fp'))[:12]})")
        elif plan == "git":
            head, branch, up = post["head"], post.get("branch") or "", post.get("upstream") or ""
            co = (f"git checkout -q -B {_q(branch)} {_q(head)}" if branch else f"git checkout -q --detach {_q(head)}")
            co += f" && {{ git branch -q --set-upstream-to={_q(up)} 2>/dev/null || true; }}" if branch and up else ""
            if dpre.get("exists") and dpre.get("nonempty"):
                pre_ref = ""
                if branch:
                    rc, out = await run(dst.target, f"git -C {_q(dst_cwd)} rev-parse -q --verify "
                                                    f"{_q('refs/heads/' + branch)} || true", 30)
                    pre_ref = out.strip() if re.fullmatch(r"[0-9a-f]{40,64}", out.strip()) else ""
                restore = (f"git checkout -q -B {_q(dpre['branch'])} {_q(dpre['head'])}" if dpre.get("branch")
                           else f"git checkout -q --detach {_q(dpre['head'])}")
                if branch and branch != dpre.get("branch"):
                    restore += (f" && git branch -q -f {_q(branch)} {_q(pre_ref)}" if pre_ref
                                else f" && git branch -q -D {_q(branch)}")
                undo.add(dst.target, f"cd {_q(dst_cwd)} && {restore}")
                cmd = f"cd {_q(dst_cwd)} && git fetch -q --all && {co}"
            else:
                _safe_path(dst_cwd, dst)
                if dpre.get("exists"):    # an empty directory: git clone wants it absent or empty, both fine
                    undo.add(dst.target, f"mkdir -p {_q(dst_cwd)}")
                undo.add(dst.target, f"rm -rf {_q(dst_cwd)}")
                cmd = (f"mkdir -p {_q(dst_cwd.rsplit('/', 1)[0])} && git clone -q {_q(post['remote_url'])} "
                       f"{_q(dst_cwd)} && cd {_q(dst_cwd)} && {co}")
            rc, out = await run(dst.target, cmd, ttl)
            if rc != 0:
                raise _Fail(f"bringing the repo on {dst.label} to {head[:12]}: {out.strip()[-300:]}")
            got = await inspect(run, dst, dst_cwd, excl)
            if got.get("head") != head or got.get("dirty"):
                raise _Fail(f"the repo on {dst.label} isn't at {head[:12]} clean after the checkout")
            step(f"repo on {dst.label} at {head[:12]} (git)")
        else:
            step("repo already the same on the target")
    except _Fail as e:
        return await back(str(e))
    except Exception as e:
        log.exception("move %s", w.id)
        return await back(f"{type(e).__name__}: {e}")
    # 6. the record, then the resume there
    d.set_record(w, dst.id, dst_cwd)
    _MOVING.pop(w.id, None)          # from here a message to it starts it on the target (the record says so)
    step(f"record points at {dst.id}")
    cut = "A turn was in progress and was cut by the move. " if was_busy else ""
    tree = {"sync": "Your working tree was copied as it was (uncommitted work and .git included"
                    + (f"; not the rebuildable folders {', '.join(excl)}" if excl else "") + "). ",
            "git": f"The repo there was brought to the same commit ({str(post.get('head') or '')[:12]}); "
                   "gitignored local files (.env and such) were not copied. ",
            "none": "The repo there was already in the same state. "}[res.mode]
    if resume:
        try:
            await d.resume(w, MOVE_PROMPT.format(name=config.NAME, src=src.label, dst=dst.label, by=by,
                                                 cwd=config.tilde(dst_cwd) if dst.default else dst_cwd, tree=tree,
                                                 cut=cut))
            ok, detail = await d.verify(w)
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
        if not ok:
            _MOVING[w.id] = src.id
            try:
                await d.stop(w)
            except Exception:
                log.exception("move %s: stopping the failed resume", w.id)
            await run(dst.target, reap_hard_cmd(sid), 60)
            return await back(f"it didn't start on {dst.label} ({detail})")
        step(f"resumed on {dst.label}: {detail}")
    # 7. the source's session can't be resumed stale any more
    if copied_session:
        arch = f"{src.home}/.cache/aetheris-moved/{sid}-{ts}"
        rc, out = await run(src.target, f"mkdir -p {_q(arch)} && for p in {' '.join(_q(p) for p in copied_session)}; "
                                        f"do [ -e \"$p\" ] && mv \"$p\" {_q(arch)}/; done; true", 60)
        step(f"source session archived to {arch}" if rc == 0 else
             f"archiving the source session failed ({out.strip()[-160:]}); it is stale there")
    res.ok = True
    res.text = (f"Moved {w.id} ({w.project}) from {src.label} to {dst.label} ({res.mode}); "
                + ("resumed there, verified." if resume else "it resumes there on its next message.")
                + (f" Kept backups: {', '.join(res.backups)}." if res.backups else "")
                + (f" The old copy of the repo stays on {src.label} as it was." if res.mode != "none" else ""))
    d.audit("agent_move", f"{w.id} ({w.project}) {src.id} -> {dst.id}: {res.mode}; {'; '.join(res.steps)}")
    return res
