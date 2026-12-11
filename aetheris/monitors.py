"""Cheap periodic health checks. Each alerts only when its state changes (and disk at most daily)."""
import asyncio
import logging
import time

import aiohttp

from . import config, db, host

log = logging.getLogger("aetheris.monitors")


def sites() -> dict[str, str]:
    """config monitors.sites: {display name: url}. Alert when one goes down or comes back."""
    return dict(config.get("monitors.sites") or {})


def disks() -> dict[str, float]:
    """config monitors.disks: {mount point on the worker host: alert percent}."""
    return {str(k): float(v) for k, v in (config.get("monitors.disks") or {}).items()}


async def _up(session: aiohttp.ClientSession, url: str) -> bool:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=12), ssl=False, allow_redirects=True) as r:
            return r.status < 500
    except Exception:
        return False


async def check(notify) -> None:
    """notify(text, urgency) coroutine."""
    state = db.kv_get("monitor_state", {})
    SITES, DISKS = sites(), disks()
    async with aiohttp.ClientSession() as s:
        results = await asyncio.gather(*(_up(s, u) for u in SITES.values()))
    changes = []
    for (name, url), up in zip(SITES.items(), results):
        prev = state.get(name)
        if prev is not None and prev != up:
            changes.append(f"{name} is {'back UP' if up else 'DOWN'} ({url})")
        state[name] = up
    # worker-host disks (over ssh when the brain runs elsewhere); one alert per filesystem
    rc, out = (await host.sh("df -B1 --output=source,size,avail,target " + " ".join(DISKS), 20)) if DISKS \
        else (1, "")
    seen = set()
    for row in out.splitlines()[1:] if rc == 0 else []:
        parts = row.split()
        if len(parts) != 4 or parts[0] in seen:
            continue
        seen.add(parts[0])
        src, size, avail, path = parts[0], int(parts[1]), int(parts[2]), parts[3]
        pct = 100 * (size - avail) / size
        key = f"disk:{path}"
        last = state.get(key, 0)
        if pct >= DISKS.get(path, 95.0) and time.time() - last > 86400:
            changes.append(f"{config.WORKSTATION} {path} is {pct:.1f}% full ({avail / 2**30:.0f} GB free)")
            state[key] = time.time()
    db.kv_set("monitor_state", state)
    for c in changes:
        log.info("monitor: %s", c)
        await notify(c, "normal")
