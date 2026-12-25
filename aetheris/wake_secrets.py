"""Credentials for waking guests' AIs (wake.py), loaded from the password vault when the service starts.

config `groups.wake_secrets`: {"<address>": {"token": "pass://Vault/Item/password", "fire_url":
"pass://Vault/Item/fire_url"}}. Each value is read with pass_vault.read_secret into this process's environment
under the names wake.py expects (andrew-claude -> ANDREW_CLAUDE_TOKEN, ANDREW_CLAUDE_FIRE_URL), never logged or
written to disk. Then wake.startup() re-enables an address stopped by a 401 if its token changed."""
from __future__ import annotations

import logging
import os

from . import config

log = logging.getLogger("aetheris.wake_secrets")


async def load_all() -> list[str]:
    """-> the addresses whose token and URL are now set."""
    from . import pass_vault, wake
    spec = config.get("groups.wake_secrets") or {}
    ready = []
    if spec and not pass_vault.enabled():
        log.warning("wake secrets configured but the Proton Pass integration is off; nothing loaded")
        return ready
    for address, refs in spec.items():
        tok_env, url_env = wake.env_names(address)
        ok = True
        for env, ref in ((tok_env, (refs or {}).get("token")), (url_env, (refs or {}).get("fire_url"))):
            if not ref:
                ok = False
                continue
            val = await pass_vault.read_secret(ref, f"load {address} credentials at service start")
            if val:
                os.environ[env] = val.strip()
            else:
                ok = False
        if ok:
            ready.append(address)
        log.info("wake: %s credentials %s", address, "loaded" if ok else "NOT loaded (see the warnings above)")
    try:
        wake.startup()
    except Exception:
        log.exception("wake startup after loading secrets failed")
    return ready
