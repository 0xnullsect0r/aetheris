"""Worker hosts' Claude login: checked from the proactive audit, reported loudly when it's missing or expired.

Every worker host (workers.host and each workers.hosts entry) runs its agents on the Claude Agent SDK, which needs a
login there: the host's long-lived CLAUDE_CODE_OAUTH_TOKEN in ~/.config/aetheris/worker.env (written by
scripts/provision-worker-host.sh), or a `claude` login. `claude auth status` (no model call, no usage) tells whether
one is there; a host that answers "not logged in", has no claude, or whose check fails is an urgent event for the owner
(at most every workers.login_alert_hours per host), and an audit line. The check runs every
workers.login_check_minutes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from . import config, db

log = logging.getLogger("aetheris.worker_hosts")

KV = "worker_login_checks"
CHECK = ("export PATH=$HOME/.local/bin:$PATH; set -a; [ -f ~/.config/aetheris/worker.env ] && "
         ". ~/.config/aetheris/worker.env; set +a; command -v claude >/dev/null || { echo NO_CLAUDE; exit 0; }; "
         "claude auth status 2>&1 | head -c 2000")


def hosts() -> list[tuple[str, str, str]]:
    """[(id, label, ssh target)] of every enabled worker host ("" target = this machine)."""
    out = [("main", config.get("workers.host_label") or "the workstation", config.WORKER_HOST or "")]
    for hid, h in (config.get("workers.hosts") or {}).items():
        if isinstance(h, dict) and h.get("target") and h.get("enabled", True):
            out.append((str(hid), str(h.get("label") or hid), str(h["target"])))
    return out


def parse(out: str) -> tuple[bool, str]:
    """`claude auth status` output -> (logged in, detail)."""
    out = (out or "").strip()
    if not out:
        return False, "no answer from the login check"
    if "NO_CLAUDE" in out:
        return False, "claude is not installed there"
    try:
        start = out.index("{")
        d = json.loads(out[start:out.rindex("}") + 1])
    except ValueError:
        low = out.lower()
        if "not logged in" in low or "login" in low and "expired" in low:
            return False, out[:160]
        return False, f"unreadable login status: {out[:160]}"
    if d.get("loggedIn"):
        return True, str(d.get("authMethod") or "logged in")
    return False, "not logged in" + (f" ({d.get('authMethod')})" if d.get("authMethod") else "")


async def check_host(target: str, timeout: float = 30) -> tuple[bool, str]:
    from . import host
    try:
        rc, out = await host.sh(CHECK, timeout, local=not target, target=target or None)
    except Exception as e:
        return False, f"check failed: {type(e).__name__}: {e}"[:200]
    if rc == 124:
        return False, "the login check timed out (host unreachable?)"
    return parse(out)


async def check_all() -> dict:
    """{id: {"ok", "detail", "label", "t"}} for every worker host, checked in parallel."""
    hs = hosts()
    res = await asyncio.gather(*(check_host(t) for _, _, t in hs), return_exceptions=True)
    now = time.time()
    out = {}
    for (hid, label, _), r in zip(hs, res):
        ok, detail = (False, f"{type(r).__name__}: {r}") if isinstance(r, BaseException) else r
        out[hid] = {"ok": ok, "detail": detail, "label": label, "t": now}
    return out


async def audit(force: bool = False) -> list[str]:
    """The proactive audit's step: check when due, report broken logins loudly. -> lines for the audit summary."""
    every = float(config.get("workers.login_check_minutes") or 30) * 60
    st = db.kv_get(KV) or {}
    if not force and time.time() - float(st.get("_last") or 0) < every:
        return []
    res = await check_all()
    lines = []
    alert_every = float(config.get("workers.login_alert_hours") or 6) * 3600
    for hid, r in res.items():
        prev = st.get(hid) or {}
        if r["ok"]:
            if prev and not prev.get("ok"):
                db.audit("aetheris", "worker_login_ok", f"{hid}: {r['detail']}")
                lines.append(f"{r['label']}: Claude login back ({r['detail']})")
            r["alerted"] = 0
        else:
            db.audit("aetheris", "worker_login_missing", f"{hid}: {r['detail']}")
            lines.append(f"{r['label']}: NO Claude login ({r['detail']})")
            last = float(prev.get("alerted") or 0)
            r["alerted"] = last
            if time.time() - last >= alert_every:
                r["alerted"] = time.time()
                try:
                    from . import events
                    events.post("login", None, f"Agents can't run on {r['label']}: its Claude login is missing or "
                                               f"expired ({r['detail']}). Fix: run scripts/provision-worker-host.sh "
                                               f"for it (a `claude setup-token` login in the brain's env).",
                                key=f"login:{hid}", urgency="urgent")
                except Exception:
                    log.exception("login alert for %s", hid)
    db.kv_set(KV, {**res, "_last": time.time()})
    return lines
