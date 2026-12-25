"""systemd notifications for the brain (deploy/aetheris.service): WATCHDOG=1 pings from a task on the event loop.

The unit sets WatchdogSec= (with NotifyAccess=main); systemd then passes WATCHDOG_USEC (and WATCHDOG_PID) to the
process. start() runs a task that pings every third of that interval. The ping is sent from the event loop itself,
so when the loop is starved (a coroutine spinning without yielding, as on Dec 24) the pings stop and systemd kills
and restarts the brain (SIGABRT first: faulthandler, enabled in aetheris.main, prints every thread's stack to the
journal). Without WATCHDOG_USEC (tests, a plain run, an older unit) nothing is started.

Pure stdlib, no libsystemd: the protocol is one datagram to $NOTIFY_SOCKET ("@..." = abstract namespace).
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket

log = logging.getLogger("aetheris.sd_notify")

_task: asyncio.Task | None = None


def notify(msg: str, env: dict | None = None) -> bool:
    """Send one notification ("WATCHDOG=1", "READY=1", "STATUS=..."). -> True when sent."""
    env = os.environ if env is None else env
    path = env.get("NOTIFY_SOCKET", "")
    if not path:
        return False
    addr = "\0" + path[1:] if path.startswith("@") else path
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
            s.connect(addr)
            s.sendall(msg.encode())
        return True
    except OSError as e:
        log.warning("sd_notify %s failed: %s", msg.split("=", 1)[0], e)
        return False


def watchdog_seconds(env: dict | None = None, pid: int | None = None) -> float | None:
    """The watchdog interval systemd asked for, or None (not set, or meant for another process)."""
    env = os.environ if env is None else env
    try:
        usec = int(env.get("WATCHDOG_USEC", "") or 0)
    except ValueError:
        return None
    if usec <= 0 or not env.get("NOTIFY_SOCKET"):
        return None
    wpid = env.get("WATCHDOG_PID", "")
    if wpid and wpid.isdigit() and int(wpid) != (pid if pid is not None else os.getpid()):
        return None
    return usec / 1_000_000


async def _pinger(every: float) -> None:
    while True:
        notify("WATCHDOG=1")
        await asyncio.sleep(every)


def start() -> asyncio.Task | None:
    """Call once from the running event loop at startup (bot.setup_hook / HeadlessBot.start). Idempotent."""
    global _task
    if _task is not None and not _task.done():
        return _task
    wd = watchdog_seconds()
    if not wd:
        return None
    every = max(1.0, wd / 3)
    log.info("systemd watchdog: %.0f s, pinging every %.0f s from the event loop", wd, every)
    _task = asyncio.get_running_loop().create_task(_pinger(every))
    return _task
