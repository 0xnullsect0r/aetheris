"""Run shell commands on the worker host (config workers.host): locally, or over ssh when the brain lives elsewhere."""
import asyncio
import contextvars
import os
import secrets
import shlex
import signal
from pathlib import Path

from . import config


CONTROL_DIR = Path.home() / ".cache/aetheris-ssh"


def ssh_opts(connect: int = 30) -> list[str]:
    """ssh options for short commands: one shared connection per host (ControlMaster, kept 10 min). Over a lossy
    relayed link a fresh login took ~30 s and timed out; over the shared connection a command is one round trip.
    (Long-lived worker sessions keep their own connections, so one dropped master never cuts them all.)"""
    CONTROL_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect}", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3", "-o", "ControlMaster=auto", "-o", "ControlPersist=600",
            "-o", f"ControlPath={CONTROL_DIR}/%C"]


# set while the orchestrator itself runs a tool (Brain._run_tool): its remote commands get a "brain" pidfile, which
# the control service's forced Stop kills on every host (agents' own commands are never touched)
BRAIN_TOOL: contextvars.ContextVar[bool] = contextvars.ContextVar("aetheris_brain_tool", default=False)
TOOL_PIDFILE = "/tmp/.aetheris-tool-"
BRAIN_PIDFILE = TOOL_PIDFILE + "brain-"


# Group kills are written `kill -KILL -$p` (no `--`): dash, /bin/sh on Debian/Ubuntu hosts, rejects
# `kill -KILL -- -$p` ("Illegal number: -"), which left the children of an aborted command running there.
def kill_brain_tools_cmd() -> str:
    """Shell for a host: SIGKILL every process group of the orchestrator's own remote tool commands. Prints pids."""
    return ("sh -c " + shlex.quote(f"for f in {BRAIN_PIDFILE}*; do [ -f \"$f\" ] || continue; p=$(cat \"$f\" 2>/dev/null); "
            "[ -n \"$p\" ] && { kill -KILL -$p 2>/dev/null; pkill -KILL -g $p 2>/dev/null; pkill -KILL -P $p 2>/dev/null; kill -KILL $p 2>/dev/null; "
            "echo $p; }; rm -f \"$f\"; done; true"))


def killable(cmd: str, shell: str = '"${SHELL:-/bin/sh}" -c') -> tuple[str, str]:
    """A remote command that can be aborted for real: killing our ssh client does not stop the command on the far
    end (with ControlMaster the connection even stays up), so the command runs in its own process group (setsid
    where it exists) with its pid in a file, and the returned kill command (run over ssh on abort) SIGKILLs that
    whole group. -> (command for the remote login shell, kill command). POSIX sh only (also under tcsh/BSD)."""
    pidf = f"{BRAIN_PIDFILE if BRAIN_TOOL.get() else TOOL_PIDFILE}{secrets.token_hex(6)}"
    inner = f"echo $$ > {pidf}; {shell} {shlex.quote(cmd)}; rc=$?; rm -f {pidf}; exit $rc"
    body = (f"if command -v setsid >/dev/null 2>&1; then exec setsid -w sh -c {shlex.quote(inner)}; "
            f"else exec sh -c {shlex.quote(inner)}; fi")
    kill = (f"p=$(cat {pidf} 2>/dev/null) && {{ kill -KILL -$p 2>/dev/null; pkill -KILL -g $p 2>/dev/null; pkill -KILL -P $p 2>/dev/null; "
            f"kill -KILL $p 2>/dev/null; }}; rm -f {pidf}; true")
    return "sh -c " + shlex.quote(body), "sh -c " + shlex.quote(kill)


async def abort_remote(ssh_argv: list[str], kill_cmd: str, timeout: float = 15) -> None:
    """Run kill_cmd with the same ssh argv prefix (everything before the command), never raising."""
    try:
        p = await asyncio.create_subprocess_exec(*ssh_argv, kill_cmd, stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.DEVNULL,
                                                 stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), timeout)
    except BaseException:
        pass


_aborts: set = set()


def abort_soon(ssh_argv: list[str], kill_cmd: str) -> None:
    """Fire-and-forget abort_remote (from a cancelled task: it must outlive the cancellation)."""
    try:
        t = asyncio.get_running_loop().create_task(abort_remote(ssh_argv, kill_cmd))
    except RuntimeError:
        return
    _aborts.add(t)
    t.add_done_callback(_aborts.discard)


def argv(cmd: str, local: bool = False, target: str | None = None) -> list[str]:
    """argv that runs cmd on the worker host (for long-running streams, e.g. tail -F); local=True: on this host;
    target: another worker host's ssh target ("" = this host; None = workers.host, aetheris.placement)."""
    t = config.WORKER_HOST if target is None else target
    if t and not local:
        return ["ssh", *ssh_opts(), t, "cd ~ && bash -lc " + shlex.quote(cmd)]
    return ["bash", "-lc", cmd]


async def sh(cmd: str, timeout: int = 60, local: bool = False, target: str | None = None) -> tuple[int, str]:
    """Run cmd on the worker host (local=True: on the brain's own host; target: another worker host)."""
    t = config.WORKER_HOST if target is None else target
    remote = bool(t and not local)
    if remote:   # the command can be aborted on the host too (Stop, timeout): see killable()
        wrapped, kill_cmd = killable("cd ~ && bash -lc " + shlex.quote(cmd), shell="sh -c")
        prefix = ["ssh", *ssh_opts(), t]
        argv_ = prefix + [wrapped]
    else:
        argv_ = argv(cmd, local, target)
    proc = await asyncio.create_subprocess_exec(*argv_, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL,
                                                cwd=str(config.HOME), start_new_session=not remote)

    def _kill():
        # the whole command, not just our end: the remote process group, or the local session's group
        try:
            if remote:
                abort_soon(prefix, kill_cmd)
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        _kill()
        return 124, f"(timed out after {timeout}s)"
    except asyncio.CancelledError:
        _kill()
        raise
    return proc.returncode, out.decode(errors="replace")
