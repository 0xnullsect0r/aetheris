"""Run shell commands on the worker host (config workers.host): locally, or over ssh when the brain lives elsewhere."""
import asyncio
import shlex

from . import config


async def sh(cmd: str, timeout: int = 60) -> tuple[int, str]:
    if config.WORKER_HOST:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", config.WORKER_HOST,
                "cd ~ && bash -lc " + shlex.quote(cmd)]
    else:
        argv = ["bash", "-lc", cmd]
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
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
