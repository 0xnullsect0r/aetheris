"""Detached agent runtime, run ON the worker host (workers.detached).

An agent (a Claude Code worker) runs under a transient `systemd-run --user` service (or `setsid` when there is no
user systemd), so nothing ties it to the ssh link the orchestrator talks over: its stdin is a FIFO the service
holds open read-write (it never sees EOF), its stdout goes to a file. The orchestrator's ssh only *attaches*:

  python -m aetheris.agent_runner attach WID GEN OFFSET [--reap SID] [-- CMD...]
      start the agent if it isn't running (only when CMD is given), then forward our stdin lines into its FIFO
      and stream its output file from OFFSET (when GEN is the running generation; else from 0). First line out:
      {"type": "aetheris_runner", "gen", "offset", "started", "alive", "turn_open"}; when the agent ends:
      {"type": "aetheris_runner_exit", "rc"} and we exit. Our stdin closing (the link dropped) never stops it.
  python -m aetheris.agent_runner stop WID        end the agent (TERM, then KILL)
  python -m aetheris.agent_runner kill WID        HARD kill: SIGKILL the service, the agent and every process
                                                  under them (its unit's whole cgroup too), at once
  python -m aetheris.agent_runner status WID      one JSON line
  python -m aetheris.agent_runner list            {wid: status} for every agent dir here
  python -m aetheris.agent_runner serve WID GEN   (internal) the service itself

A dropped link or an orchestrator restart therefore costs nothing: the agent keeps working and the orchestrator
re-attaches from the byte offset it had read. Stdlib only (it runs from the host's aetheris checkout).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(os.environ.get("AETHERIS_AGENT_DIR") or Path.home() / ".cache/aetheris-agents")
POLL_S = 0.1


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
            "size": size, "turn_open": turn_open(out) if out and out.exists() else False}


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


def start(wid: str, argv: list[str], cwd: str) -> str:
    d = _dir(wid)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    gen = str(int(time.time() * 1000))
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    spec = d / f"spec.{gen}.json"
    fd = os.open(spec, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"argv": argv, "cwd": cwd, "env": env}, f)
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
    (d / f"out.{gen}.jsonl").touch(mode=0o600)
    (d / "gen").write_text(gen)
    me = [sys.executable, "-m", "aetheris.agent_runner", "serve", wid, gen]
    pp = os.environ.get("PYTHONPATH") or str(Path(__file__).resolve().parent.parent)
    unit = f"aetheris-agent-{wid}-{gen}"
    if shutil.which("systemd-run") and os.environ.get("AETHERIS_RUNNER_NO_SYSTEMD") != "1":
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}",
                            "-p", "KillMode=mixed", "-p", "TimeoutStopSec=15",
                            f"--setenv=PYTHONPATH={pp}", f"--setenv=AETHERIS_AGENT_DIR={BASE}",
                            f"--working-directory={cwd}", *me],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            (d / "unit").write_text(unit)
            return gen
        sys.stderr.write(f"agent_runner: systemd-run failed ({r.stderr.strip()[:200]}); using setsid\n")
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


def attach(wid: str, gen: str, offset: int, cmd: list[str], reap: str = "") -> int:
    st = status(wid)
    started = False
    if not st["alive"]:
        if not cmd:
            print(json.dumps({"type": "aetheris_runner", "gen": st["gen"], "alive": False, "started": False,
                              "rc": st["rc"]}), flush=True)
            return 3
        if reap:
            _reap(reap)
        start(wid, cmd, os.getcwd())
        started = True
        t0 = time.time()
        while time.time() - t0 < 15 and not status(wid)["pid"]:
            time.sleep(0.1)
        st = status(wid)
    d = _dir(wid)
    cur = st["gen"]
    if cur != gen:
        offset = 0
    path = d / f"out.{cur}.jsonl"
    print(json.dumps({"type": "aetheris_runner", "gen": cur, "offset": offset, "started": started,
                      "alive": st["alive"] or started, "turn_open": st["turn_open"]}), flush=True)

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
            wid, gen, off = rest[0], rest[1] if len(rest) > 1 else "", int(rest[2]) if len(rest) > 2 else 0
            rc = attach(wid, gen if gen not in ("-", "") else "", off, cmd, reap)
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
        return 141
    print(f"unknown op {op}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
