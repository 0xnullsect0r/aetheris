"""Detached agent runtime, run ON the worker host (workers.detached).

An agent (a Claude Code worker) runs under a transient `systemd-run --user` service (or `setsid` when there is no
user systemd), so nothing ties it to the ssh link the orchestrator talks over: its stdin is a FIFO the service
holds open read-write (it never sees EOF), its stdout goes to a file. The orchestrator's ssh only *attaches*:

  python -m aetheris.agent_runner attach WID GEN OFFSET [--reap SID] [--sdk SPEC] [-- CMD...]
      start the agent if it isn't running (only when CMD is given), then forward our stdin lines into its FIFO
      and stream its output file from OFFSET (when GEN is the running generation; else from 0). First line out:
      {"type": "aetheris_runner", "gen", "offset", "started", "alive", "turn_open", "sdk"}; when the agent ends:
      {"type": "aetheris_runner_exit", "rc"} and we exit. Our stdin closing (the link dropped) never stops it.
      --sdk SPEC (JSON, aetheris.worker_sdk.spec_for): the agent is a Claude Agent SDK session the service runs
      itself (worker_sdk.host_serve; CMD = the claude to run). When it can't start (the SDK isn't installed here,
      or its session fails to come up) the header says {"alive": false, "sdk": true, "error": ...} and we exit 4.
  python -m aetheris.agent_runner stop WID        end the agent (TERM, then KILL)
  python -m aetheris.agent_runner kill WID        HARD kill: SIGKILL the service, the agent and every process
                                                  under them (its unit's whole cgroup too), at once
  python -m aetheris.agent_runner status WID      one JSON line
  python -m aetheris.agent_runner list            {wid: status} for every agent dir here
  python -m aetheris.agent_runner serve WID GEN   (internal) the service itself

Limits (so a swarm of agents can't overload the host): every unit runs in the parent user slice
aetheris-agents.slice (MemoryHigh/MemoryMax as a share of RAM, TasksMax, a CPUWeight below the desktop's 100, a
CPUQuota of a share of all cores; written to ~/.config/systemd/user/ and daemon-reloaded whenever it is missing or
differs) with per-unit MemoryMax / TasksMax / CPUWeight. The values come from the orchestrator's workers.limits.*
as JSON in AETHERIS_AGENT_LIMITS ({"enabled": false} = none); without it the defaults below apply.
The agent's PATH starts with the lanes shim (aetheris.lanes): its own `systemd-run --user` jobs can't leave that
slice (heavy ones go to their capped lane) and carry its AETHERIS_WORKER_ID.

A dropped link or an orchestrator restart therefore costs nothing: the agent keeps working and the orchestrator
re-attaches from the byte offset it had read. Stdlib only (it runs from the host's aetheris checkout), except an
Agent SDK agent (--sdk), which needs claude-agent-sdk in the checkout's venv.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(os.environ.get("AETHERIS_AGENT_DIR") or Path.home() / ".cache/aetheris-agents")
POLL_S = 0.1


SLICE = "aetheris-agents.slice"
SLICE_DIR = Path(os.environ.get("AETHERIS_SYSTEMD_USER_DIR") or Path.home() / ".config/systemd/user")
LIMIT_DEFAULTS = {"enabled": True, "memory_max": "12G", "tasks_max": 2048, "cpu_weight": 50,
                  "slice_memory_high": "70%", "slice_memory_max": "80%", "slice_tasks_max": 16384,
                  "slice_cpu_weight": 50, "slice_cpu_quota_percent": 80}
_VAL = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?[KMGT%]?|infinity)$")


def limits() -> dict:
    """workers.limits from AETHERIS_AGENT_LIMITS over LIMIT_DEFAULTS; values that aren't plain systemd sizes,
    counts or percentages are dropped (they end up in a unit file)."""
    out = dict(LIMIT_DEFAULTS)
    try:
        given = json.loads(os.environ.get("AETHERIS_AGENT_LIMITS") or "{}")
    except ValueError:
        given = {}
    if isinstance(given, dict):
        out.update({k: v for k, v in given.items() if k in LIMIT_DEFAULTS})
    for k, v in list(out.items()):
        if k != "enabled" and (v in (None, "", 0, "0") or not _VAL.match(str(v))):
            out[k] = None
    out["enabled"] = bool(out.get("enabled"))
    return out


def slice_text(lim: dict, cpus: int | None = None) -> str:
    """The aetheris-agents.slice unit for these limits (deploy/aetheris-agents.slice shows the defaults)."""
    rows = ["# Written by aetheris.agent_runner from workers.limits (see deploy/aetheris-agents.slice).",
            "# Every Aetheris agent unit runs in this slice, so all of them together can't take the machine.",
            "[Unit]", "Description=Aetheris agents (detached worker agents)", "Before=slices.target", "",
            "[Slice]", "CPUAccounting=yes", "MemoryAccounting=yes", "TasksAccounting=yes"]
    for key, prop in (("slice_memory_high", "MemoryHigh"), ("slice_memory_max", "MemoryMax"),
                      ("slice_tasks_max", "TasksMax"), ("slice_cpu_weight", "CPUWeight")):
        if lim.get(key) is not None:
            rows.append(f"{prop}={lim[key]}")
    q = lim.get("slice_cpu_quota_percent")
    if q is not None:
        try:
            rows.append(f"CPUQuota={int(float(str(q).rstrip('%')) * (cpus or os.cpu_count() or 1))}%")
        except ValueError:
            pass
    return "\n".join(rows) + "\n"


def ensure_slice(lim: dict, run=None) -> bool:
    """Install or refresh ~/.config/systemd/user/aetheris-agents.slice (+ daemon-reload) when it is missing or
    differs. -> changed."""
    text = slice_text(lim)
    path = SLICE_DIR / SLICE
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    SLICE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    try:
        (run or subprocess.run)(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=30)
    except Exception as e:
        sys.stderr.write(f"agent_runner: daemon-reload failed: {e}\n")
    return True


def unit_limit_args(lim: dict) -> list[str]:
    """systemd-run arguments that put one agent unit in the slice with its own limits."""
    if not lim.get("enabled"):
        return []
    out = [f"--slice={SLICE}"]
    for key, prop in (("memory_max", "MemoryMax"), ("tasks_max", "TasksMax"), ("cpu_weight", "CPUWeight")):
        if lim.get(key) is not None:
            out += ["-p", f"{prop}={lim[key]}"]
    return out


WORKER_ENV_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN",)


def worker_env_path() -> Path:
    return Path(os.environ.get("AETHERIS_WORKER_ENV") or Path.home() / ".config/aetheris/worker.env")


def worker_env() -> dict:
    """KEY=VALUE lines of this host's worker env file (mode 600, written by scripts/provision-worker-host.sh): the
    long-lived Claude login every agent here uses. Only WORKER_ENV_KEYS are taken; a missing file = {}."""
    out = {}
    try:
        for line in worker_env_path().read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k in WORKER_ENV_KEYS and v:
                out[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def agent_env(env: dict, pp: str) -> dict:
    """The agent's environment: PATH starts with the lanes shim (aetheris.lanes.install_shim, in BASE/bin), so the
    agent's own `systemd-run --user` jobs stay in aetheris-agents.slice or their heavy-process lane, tagged with
    its AETHERIS_WORKER_ID (Stop all and the lanes enforcer see them). Without the shim the env is unchanged."""
    env = {**env, **worker_env()}   # the host's long-lived login (CLAUDE_CODE_OAUTH_TOKEN), never on a command line
    try:
        from aetheris import lanes
        shim = lanes.install_shim(sys.executable, pp, BASE / "bin")
        return {**env, "PATH": lanes.shim_path(env.get("PATH", ""), shim)}
    except Exception as e:
        sys.stderr.write(f"agent_runner: lanes shim not installed ({type(e).__name__}: {e})\n")
        return env


def _dir(wid: str) -> Path:
    if not wid or "/" in wid or wid.startswith("."):
        raise SystemExit("bad worker id")
    return BASE / wid


def _read(p: Path, default: str = "") -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return default


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:   # a zombie is not alive
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def status(wid: str) -> dict:
    d = _dir(wid)
    gen = _read(d / "gen")
    pid = int(_read(d / f"child.{gen}", "0") or 0) if gen else 0
    spid = int(_read(d / f"serve.{gen}", "0") or 0) if gen else 0
    rc = _read(d / f"rc.{gen}") if gen else ""
    alive = bool(gen) and not rc and (_pid_alive(pid) or (not pid and _pid_alive(spid)))
    out = d / f"out.{gen}.jsonl" if gen else None
    size = out.stat().st_size if out and out.exists() else 0
    return {"wid": wid, "gen": gen, "alive": alive, "pid": pid, "rc": int(rc) if rc.lstrip("-").isdigit() else None,
            "size": size, "turn_open": turn_open(out) if out and out.exists() else False,
            "sdk": bool(gen) and (d / f"sdk.{gen}").exists()}


def turn_open(path: Path, tail: int = 256 * 1024) -> bool:
    """True when the output's last turn has no result yet (an input was taken and the turn is still running)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - tail))
            data = f.read()
    except OSError:
        return False
    opened = False
    for line in data.splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        t = ev.get("type") if isinstance(ev, dict) else None
        if t == "result":
            opened = False
        elif t in ("assistant", "user", "stream_event"):
            opened = True
    return opened


def _reap(sid: str) -> None:
    """End legacy (non-detached) processes of this session: two processes on one session corrupt it."""
    sid = "".join(c for c in sid if c in "0123456789abcdefABCDEF-")
    if len(sid) < 8:
        return
    me = os.getpid()
    for p in Path("/proc").iterdir():
        if not p.name.isdigit() or int(p.name) == me:
            continue
        try:
            cmd = (p / "cmdline").read_bytes()
        except OSError:
            continue
        if sid.encode() in cmd and b"claude" in cmd.split(b"\0")[0] and b"agent_runner" not in cmd:
            try:
                os.kill(int(p.name), signal.SIGTERM)
            except OSError:
                pass


def systemd_run_argv(unit: str, pp: str, cwd: str, me: list[str], limit_args: list[str]) -> list[str]:
    return ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", *limit_args,
            "-p", "KillMode=mixed", "-p", "TimeoutStopSec=15",
            f"--setenv=PYTHONPATH={pp}", f"--setenv=AETHERIS_AGENT_DIR={BASE}",
            f"--working-directory={cwd}", *me]


def cli_print_mode(argv) -> bool:
    """argv runs the Claude Code CLI in print mode (`claude -p` / `--print`): the removed worker backend."""
    a = [str(x) for x in (argv or [])]
    for i, x in enumerate(a):
        if x.rsplit("/", 1)[-1] == "claude" and any(y in ("-p", "--print") for y in a[i + 1:]):
            return True
    return False


def start(wid: str, argv: list[str], cwd: str, sdk: dict | None = None) -> str:
    if sdk is None and cli_print_mode(argv):
        # workers run only on the Agent SDK now: an old brain (or anything else) asking for `claude -p` fails loudly
        raise RuntimeError("the Claude Code CLI worker backend (claude -p) is removed: start workers with --sdk")
    d = _dir(wid)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    gen = str(int(time.time() * 1000))
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "AETHERIS_AGENT_LIMITS")}
    pp = os.environ.get("PYTHONPATH") or str(Path(__file__).resolve().parent.parent)
    env = agent_env(env, pp)
    spec = d / f"spec.{gen}.json"
    fd = os.open(spec, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"argv": argv, "cwd": cwd, "env": env, "sdk": sdk}, f)
    fifo = d / "in"
    try:
        fifo.unlink()
    except FileNotFoundError:
        pass
    os.mkfifo(fifo, 0o600)
    for old in d.glob("out.*.jsonl"):   # keep the previous generation only
        if old.name != f"out.{_read(d / 'gen')}.jsonl":
            try:
                old.unlink()
            except OSError:
                pass
    for old in d.glob("sdk.*"):
        try:
            old.unlink()
        except OSError:
            pass
    (d / f"out.{gen}.jsonl").touch(mode=0o600)
    if sdk is not None:
        (d / f"sdk.{gen}").touch(mode=0o600)
    (d / "gen").write_text(gen)
    me = [sys.executable, "-m", "aetheris.agent_runner", "serve", wid, gen]
    unit = f"aetheris-agent-{wid}-{gen}"
    if shutil.which("systemd-run") and os.environ.get("AETHERIS_RUNNER_NO_SYSTEMD") != "1":
        lim = limits()
        extra = unit_limit_args(lim)
        if extra:
            try:
                ensure_slice(lim)
            except Exception as e:
                sys.stderr.write(f"agent_runner: installing {SLICE} failed ({e}); per-unit limits only\n")
                extra = [a for a in extra if not a.startswith("--slice=")]
        r = None
        for args in ([extra, []] if extra else [[]]):   # limits refused (an old systemd): run without them
            r = subprocess.run(systemd_run_argv(unit, pp, cwd, me, args), capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                (d / "unit").write_text(unit)
                return gen
            sys.stderr.write(f"agent_runner: systemd-run {'with limits ' if args else ''}failed "
                             f"({r.stderr.strip()[:200]})\n")
        sys.stderr.write("agent_runner: using setsid\n")
    subprocess.Popen(me, cwd=cwd, env={**env, "PYTHONPATH": pp, "AETHERIS_AGENT_DIR": str(BASE)}, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=open(d / f"err.{gen}.log", "ab"), start_new_session=True)
    (d / "unit").write_text("")
    return gen


def serve(wid: str, gen: str) -> int:
    d = _dir(wid)
    (d / f"serve.{gen}").write_text(str(os.getpid()))
    spec = json.loads((d / f"spec.{gen}.json").read_text())
    try:
        (d / f"spec.{gen}.json").unlink()   # holds the environment: not kept on disk longer than needed
    except OSError:
        pass
    fin = os.open(d / "in", os.O_RDWR)   # read-write: the FIFO always has a writer, so the agent never sees EOF
    out = os.open(d / f"out.{gen}.jsonl", os.O_WRONLY | os.O_APPEND)
    err = os.open(d / f"err.{gen}.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    if spec.get("sdk") is not None:
        return _serve_sdk(d, gen, spec, fin, out, err)
    try:
        p = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=spec["env"], stdin=fin, stdout=out, stderr=err)
    except OSError as e:
        os.write(err, f"agent_runner: could not start: {e}\n".encode())
        (d / f"rc.{gen}").write_text("127")
        return 127
    (d / f"child.{gen}").write_text(str(p.pid))

    def fwd(sig, _f):
        try:
            p.send_signal(sig)
        except OSError:
            pass
    signal.signal(signal.SIGTERM, fwd)
    signal.signal(signal.SIGINT, fwd)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    rc = p.wait()
    (d / f"rc.{gen}").write_text(str(rc))
    return 0


def _serve_sdk(d: Path, gen: str, spec: dict, fin: int, out: int, err: int) -> int:
    """serve for an Agent SDK session: this process owns the SDK client (aetheris.worker_sdk.host_serve); the
    child pid recorded is its `claude` process."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        from aetheris import worker_sdk
        rc = worker_sdk.host_serve(spec["sdk"], spec["argv"][0] if spec.get("argv") else "claude", spec["cwd"],
                                   spec["env"], fin, out, err,
                                   lambda pid: (d / f"child.{gen}").write_text(str(pid)))
    except Exception as e:
        os.write(err, f"agent_runner: the Agent SDK session failed: {type(e).__name__}: {e}\n".encode())
        rc = 4
    if not _read(d / f"rc.{gen}"):   # a hard kill may have written it already
        (d / f"rc.{gen}").write_text(str(rc))
    return 0


def sdk_missing() -> str:
    """'' when this python can run Agent SDK sessions, else why not."""
    import importlib.util
    try:
        if importlib.util.find_spec("claude_agent_sdk") is not None:
            return ""
    except (ImportError, ValueError):
        pass
    return f"claude-agent-sdk is not installed for {sys.executable} on this host (run `uv sync` in its checkout)"


def _err_tail(d: Path, gen: str, n: int = 600) -> str:
    try:
        return (d / f"err.{gen}.log").read_text(errors="replace")[-n:].strip()
    except OSError:
        return ""


def stop(wid: str, wait_s: float = 10) -> dict:
    st = status(wid)
    d = _dir(wid)
    gen = st["gen"]
    if not gen:
        return st
    pids = [int(_read(d / f"child.{gen}", "0") or 0), int(_read(d / f"serve.{gen}", "0") or 0)]
    for pid in pids:
        if pid and _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    t0 = time.time()
    while time.time() - t0 < wait_s and any(pid and _pid_alive(pid) for pid in pids):
        time.sleep(0.2)
    for pid in pids:
        if pid and _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    if not _read(d / f"rc.{gen}"):
        (d / f"rc.{gen}").write_text("-15")
    return status(wid)


def kill(wid: str, wait_s: float = 3) -> dict:
    """The owner's hard Stop: SIGKILL the service, the agent and every descendant (tool shells, MCP servers, ...)
    at once, no TERM wait; with systemd also every process left in the unit's cgroup. The rc file is written
    (-9) so any attach still streaming ends. -> status + {"killed": [pids]}."""
    from aetheris import safe_kill
    st = status(wid)
    d = _dir(wid)
    gen = st["gen"]
    if not gen:
        return {**st, "killed": []}
    spid = int(_read(d / f"serve.{gen}", "0") or 0)
    cpid = int(_read(d / f"child.{gen}", "0") or 0)
    roots = [p for p in (spid, cpid) if p and _pid_alive(p)]
    killed = safe_kill.kill_tree(*roots)
    if spid and spid in roots:
        try:   # the service leads its own session/group (setsid / systemd): anything else left in that group
            if os.getpgid(spid) == spid and spid != os.getpgrp():
                os.killpg(spid, signal.SIGKILL)
        except OSError:
            pass
    unit = _read(d / "unit")
    if unit and shutil.which("systemctl"):
        try:
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", unit], capture_output=True,
                           timeout=10)
        except Exception:
            pass
    t0 = time.time()
    while time.time() - t0 < wait_s and any(_pid_alive(p) for p in killed):
        time.sleep(0.05)
    if not _read(d / f"rc.{gen}"):
        (d / f"rc.{gen}").write_text("-9")
    return {**status(wid), "killed": killed}


SDK_START_S = 150   # an SDK session's start includes its initialize handshake with the CLI (the SDK allows 60 s)


def attach(wid: str, gen: str, offset: int, cmd: list[str], reap: str = "", sdk: dict | None = None) -> int:
    st = status(wid)
    started = False
    if not st["alive"]:
        if not cmd:
            print(json.dumps({"type": "aetheris_runner", "gen": st["gen"], "alive": False, "started": False,
                              "rc": st["rc"], "sdk": st["sdk"]}), flush=True)
            return 3
        if sdk is not None and sdk_missing():
            print(json.dumps({"type": "aetheris_runner", "gen": st["gen"], "alive": False, "started": False,
                              "sdk": True, "error": sdk_missing()}), flush=True)
            return 4
        if reap:
            _reap(reap)
        new = start(wid, cmd, os.getcwd(), sdk)
        started = True
        t0 = time.time()
        while time.time() - t0 < (SDK_START_S if sdk is not None else 15):
            s = status(wid)
            if s["pid"] or s["rc"] is not None:
                break
            time.sleep(0.1)
        st = status(wid)
        if sdk is not None and not st["pid"] and st["rc"] is not None:
            print(json.dumps({"type": "aetheris_runner", "gen": new, "alive": False, "started": True, "sdk": True,
                              "rc": st["rc"], "error": _err_tail(_dir(wid), new) or f"exited rc={st['rc']}"}),
                  flush=True)
            return 4
    d = _dir(wid)
    cur = st["gen"]
    if cur != gen:
        offset = 0
    path = d / f"out.{cur}.jsonl"
    print(json.dumps({"type": "aetheris_runner", "gen": cur, "offset": offset, "started": started,
                      "alive": st["alive"] or started, "turn_open": st["turn_open"], "sdk": st["sdk"]}), flush=True)

    def pump():
        try:
            w = os.open(d / "in", os.O_WRONLY)
        except OSError:
            return
        for line in sys.stdin.buffer:
            if line.strip():
                try:
                    os.write(w, line if line.endswith(b"\n") else line + b"\n")
                except OSError:
                    break
        os.close(w)   # our link closed: the agent keeps running (the FIFO still has its own writer)
    threading.Thread(target=pump, daemon=True).start()

    out = sys.stdout.buffer
    t_attach, checked = time.time(), time.time()
    with open(path, "rb") as f:
        f.seek(offset)
        buf = b""
        while True:
            chunk = f.read(1 << 16)
            if chunk:
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    out.write(ln + b"\n")
                out.flush()
                continue
            rc = _read(d / f"rc.{cur}")
            if not rc and time.time() - checked > 2:
                checked = time.time()
                if time.time() - t_attach > 20 and not status(wid)["alive"]:
                    rc = "1"   # the service died without a word (it never started the agent)
                    (d / f"rc.{cur}").write_text(rc)
            if rc:
                rest = f.read()
                if rest or buf:
                    out.write(buf + rest + (b"" if (buf + rest).endswith(b"\n") else b"\n"))
                out.write((json.dumps({"type": "aetheris_runner_exit", "rc": int(rc)}) + "\n").encode())
                out.flush()
                return 0
            time.sleep(POLL_S)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    op = argv[0]
    try:
        if op == "attach":
            rest = argv[1:]
            cmd: list[str] = []
            if "--" in rest:
                i = rest.index("--")
                rest, cmd = rest[:i], rest[i + 1:]
            reap = ""
            if "--reap" in rest:
                i = rest.index("--reap")
                reap = rest[i + 1]
                rest = rest[:i] + rest[i + 2:]
            sdk = None
            if "--sdk" in rest:
                i = rest.index("--sdk")
                sdk = json.loads(rest[i + 1])
                rest = rest[:i] + rest[i + 2:]
            wid, gen, off = rest[0], rest[1] if len(rest) > 1 else "", int(rest[2]) if len(rest) > 2 else 0
            rc = attach(wid, gen if gen not in ("-", "") else "", off, cmd, reap, sdk)
            try:
                sys.stdout.flush()
            except Exception:
                pass
            os._exit(rc)   # never wait on the stdin pump thread (it blocks interpreter shutdown)
        if op == "serve":
            return serve(argv[1], argv[2])
        if op == "stop":
            print(json.dumps(stop(argv[1])))
            return 0
        if op == "kill":
            print(json.dumps(kill(argv[1])))
            return 0
        if op == "status":
            print(json.dumps(status(argv[1])))
            return 0
        if op == "list":
            res = {}
            if BASE.exists():
                for d in BASE.iterdir():
                    if d.is_dir():
                        res[d.name] = status(d.name)
            print(json.dumps(res))
            return 0
    except BrokenPipeError:
        if op == "attach":
            os._exit(141)   # the stdin pump thread holds stdin: a normal shutdown would abort on its lock
        return 141
    print(f"unknown op {op}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
