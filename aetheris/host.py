"""Run shell commands on the worker host (config workers.host): locally, or over ssh when the brain lives elsewhere."""
import asyncio
import shlex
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


def argv(cmd: str, local: bool = False, target: str | None = None) -> list[str]:
    """argv that runs cmd on the worker host (for long-running streams, e.g. tail -F); local=True: on this host;
    target: another worker host's ssh target ("" = this host; None = workers.host, aetheris.placement)."""
    t = config.WORKER_HOST if target is None else target
    if t and not local:
        return ["ssh", *ssh_opts(), t, "cd ~ && bash -lc " + shlex.quote(cmd)]
    return ["bash", "-lc", cmd]


async def sh(cmd: str, timeout: int = 60, local: bool = False, target: str | None = None) -> tuple[int, str]:
    """Run cmd on the worker host (local=True: on the brain's own host; target: another worker host)."""
    argv_ = argv(cmd, local, target)
    proc = await asyncio.create_subprocess_exec(*argv_, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL,
                                                cwd=str(config.HOME))
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"(timed out after {timeout}s)"
    except asyncio.CancelledError:
        proc.kill()
        raise
    return proc.returncode, out.decode(errors="replace")
