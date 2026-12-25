# SPDX-License-Identifier: AGPL-3.0-or-later (GNU Affero General Public License v3)
"""Waking a guest's own AI when someone writes to it in an agent's thread (docs/groups.md, "Pings").

A guest's snapshot lists their addresses: `<name>` (the person: a notification only, sent by the web app) and
`<name>-claude` (their AI). A message in an agent's thread addressed to an AI address ("To: sam-claude" as its first
line, `to`, or @sam-claude) fires that AI's routine: POST <fire url> with
{"text": "agent=<agent> message_id=<event id>"} — never the words.

- Never for a message written by that guest or one of their tokens (loop guard).
- After the first message, wait WAIT_S, then one request per (address, agent) for the lowest new message id.
- 429 / 5xx: wait and retry, up to RETRIES times. 401: stop (until the token is replaced) and tell the owner.
- At most CAP requests an hour in all. The last fired id per (address, agent) is kept: nothing is sent twice.
- The token and the fire URL come only from the environment, named after the address (andrew-claude →
  ANDREW_CLAUDE_TOKEN, ANDREW_CLAUDE_FIRE_URL), filled from Pass when the service starts. Without them nothing is
  sent and the log says so (never the token). Success is a JSON reply with "type": "routine_fire".
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import time

from . import db

log = logging.getLogger("aetheris.wake")

WAIT_S = 60.0
RETRIES = 3
CAP = 30                       # requests per rolling hour, all addresses together
FIRED_KEY = "group_wake_fired"     # {"<address>@<agent>": last fired event id}
DISABLED_KEY = "group_wake_disabled"   # {"<address>": "why"} after a 401, until the token changes
HEADERS = {"anthropic-beta": "experimental-cc-routine-2026-04-01", "anthropic-version": "2023-06-01",
           "Content-Type": "application/json"}

_pending: dict[tuple[str, str], int] = {}
_tasks: dict[tuple[str, str], asyncio.Task] = {}
_sent: collections.deque[float] = collections.deque()


def env_names(address: str) -> tuple[str, str]:
    base = re.sub(r"[^A-Za-z0-9]+", "_", address).upper().strip("_")
    return f"{base}_TOKEN", f"{base}_FIRE_URL"


def _key(address: str, agent: str) -> str:
    return f"{address}@{agent}"


def last_fired(address: str, agent: str) -> int:
    return int((db.kv_get(FIRED_KEY, {}) or {}).get(_key(address, agent), 0))


def note(address: str, agent: str, event_id: int | None) -> None:
    """A message for `address` was saved in the thread of `agent`: fire after WAIT_S (with the lowest new id by then)."""
    if not event_id or event_id <= last_fired(address, agent):
        return
    k = (address, agent)
    _pending[k] = min(_pending.get(k, event_id), event_id)
    t = _tasks.get(k)
    if t is None or t.done():
        try:
            _tasks[k] = asyncio.get_running_loop().create_task(_later(address, agent))
        except RuntimeError:
            log.warning("wake: no event loop; agent=%s message_id=%s not queued", agent, event_id)


async def _later(address: str, agent: str) -> None:
    await asyncio.sleep(WAIT_S)
    eid = _pending.pop((address, agent), None)
    if eid:
        await fire(address, agent, eid)


async def _post(url: str, token: str, body: dict) -> tuple[int, dict, float | None]:
    """One request -> (status, json, retry-after seconds). Patched in tests."""
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=body, headers={**HEADERS, "Authorization": f"Bearer {token}"},
                          timeout=aiohttp.ClientTimeout(total=30)) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {}
            ra = r.headers.get("Retry-After")
            try:
                wait = float(ra) if ra else None
            except ValueError:
                wait = None
            return r.status, data if isinstance(data, dict) else {}, wait


def _audit(action: str, agent: str, detail: str) -> None:
    from . import groups
    groups.gaudit(action, None, "system", f"{agent}: {detail}")


async def _under_cap() -> None:
    now = time.time()
    while _sent and now - _sent[0] > 3600:
        _sent.popleft()
    if len(_sent) >= CAP:
        wait = 3600 - (now - _sent[0]) + 1
        log.info("wake: %d requests in the last hour; waiting %.0f s", CAP, wait)
        await asyncio.sleep(wait)
        await _under_cap()


async def fire(address: str, agent: str, event_id: int) -> str:
    """Fires the routine for one message. -> fired | skipped | failed | disabled."""
    what = f"agent={agent} message_id={event_id}"
    if event_id <= last_fired(address, agent):
        return "skipped"
    if (db.kv_get(DISABLED_KEY, {}) or {}).get(address):
        log.warning("wake: %s is stopped (a 401 earlier: its token needs replacing); not firing %s", address, what)
        _audit("wake_skipped", agent, f"{address}: stopped after a 401; {what}")
        return "disabled"
    tok_env, url_env = env_names(address)
    token, url = os.environ.get(tok_env, "").strip(), os.environ.get(url_env, "").strip()
    if not token or not url:
        missing = " and ".join(n for n, v in ((tok_env, token), (url_env, url)) if not v)
        log.warning("wake: %s not set; not firing %s", missing, what)
        _audit("wake_skipped", agent, f"{address}: {missing} not set; {what}")
        return "skipped"
    body = {"text": what}
    for attempt in range(RETRIES + 1):
        await _under_cap()
        _sent.append(time.time())
        try:
            status, data, ra = await _post(url, token, body)
        except Exception as e:
            status, data, ra = 0, {}, None
            log.warning("wake: %s %s: %s", address, what, type(e).__name__)
        if 200 <= status < 300 and data.get("type") == "routine_fire":
            fired = db.kv_get(FIRED_KEY, {}) or {}
            fired[_key(address, agent)] = max(int(fired.get(_key(address, agent), 0)), event_id)
            db.kv_set(FIRED_KEY, fired)
            log.info("wake: fired %s for %s", address, what)
            _audit("wake_fired", agent, f"{address}: {what}")
            return "fired"
        if status == 401:
            off = db.kv_get(DISABLED_KEY, {}) or {}
            off[address] = {"at": int(time.time()), "fp": _fp(token)}   # a short fingerprint, never the token
            db.kv_set(DISABLED_KEY, off)
            log.error("wake: %s got 401 (its token needs replacing); stopped. %s", address, what)
            _audit("wake_failed", agent, f"{address}: 401, stopped until the token is replaced; {what}")
            from . import groups
            groups.alert(None, f"Waking {address} failed with 401: its token ({tok_env}) needs "
                                          "replacing. Nothing more is sent until it is.")
            return "failed"
        if status == 429 or status >= 500 or status == 0:
            if attempt < RETRIES:
                wait = ra if ra and ra < 600 else 10 * 2 ** attempt
                log.info("wake: %s %s: status %s, retrying in %.0f s", address, what, status, wait)
                await asyncio.sleep(wait)
                continue
        log.warning("wake: %s %s: status %s (%s); giving up", address, what, status, str(data.get("type", ""))[:40])
        _audit("wake_failed", agent, f"{address}: status {status}; {what}")
        return "failed"
    return "failed"


def _fp(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def startup() -> None:
    """At service start: an address stopped by a 401 is enabled again once its token has been replaced."""
    off = db.kv_get(DISABLED_KEY, {}) or {}
    for address, why in list(off.items()):
        tok = os.environ.get(env_names(address)[0], "").strip()
        if tok and (not isinstance(why, dict) or why.get("fp") != _fp(tok)):
            off.pop(address)
            log.info("wake: %s has a new token; enabled again", address)
    db.kv_set(DISABLED_KEY, off)
