"""Run shell commands on the worker host (config workers.host): locally, or over ssh when the brain lives elsewhere."""
import asyncio
import shlex

from . import config


def argv(cmd: str) -> list[str]:
    """argv that runs cmd on the worker host (for long-running streams, e.g. tail -F)."""
    if config.WORKER_HOST:
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
                config.WORKER_HOST, "cd ~ && bash -lc " + shlex.quote(cmd)]
    return ["bash", "-lc", cmd]


async def sh(cmd: str, timeout: int = 60) -> tuple[int, str]:
    argv_ = argv(cmd)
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
