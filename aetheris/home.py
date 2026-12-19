"""Home Assistant for the brain: the `device` tool's ha_* actions (home_assistant.* config).

The token never enters this process: each call runs aetheris/ha_remote.py (sent inline) on the worker host under
`pass-cli run`, which injects the long-lived token from the vault (home_assistant.token_ref, a pass:// reference)
as HA_TOKEN and masks it in the output. Calls are audit-logged through the pass integration (reason included).
Risky calls (locks, alarm panels, garage/gate/door covers, open/unlock/disarm, Assist text that would) need
confirm=true, which the brain sets only after the owner agreed in chat."""
from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import Path

from . import config, db

REMOTE = Path(__file__).with_name("ha_remote.py")
ACTIONS = ("list", "state", "call", "assist", "history", "scenes", "scene", "summary")
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


def cfg(key: str, default=None):
    return config.get(f"home_assistant.{key}", default)


def enabled() -> bool:
    return bool(cfg("enabled")) and bool(cfg("url") or cfg("lan_url"))


def spec_for(action: str, inp: dict) -> dict | str:
    """The JSON spec for ha_remote, or an error string. inp: entity, service, data (JSON object string), filter,
    text, confirm."""
    if action not in ACTIONS:
        return f"ERROR: unknown Home Assistant action {action!r}"
    s: dict = {"action": action, "urls": [u for u in (cfg("url"), cfg("lan_url")) if u],
               "timeout": cfg("timeout_seconds") or 20, "max_chars": cfg("max_chars") or 4000,
               "max_lines": cfg("max_lines") or 60}
    ent = (inp.get("entity") or "").strip()
    if action in ("state", "history") and not ENTITY_RE.match(ent):
        return f"ERROR: {action} needs entity (an entity_id like sensor.kitchen_temperature)"
    if action == "scene" and not ent:
        return "ERROR: scene needs entity (scene.<name>; see ha_scenes)"
    if action == "call":
        svc = (inp.get("service") or "").strip()
        if not re.match(r"^[a-z_]+\.[a-z0-9_]+$", svc):
            return "ERROR: call needs service as domain.service (e.g. light.turn_on, climate.set_temperature)"
        try:
            data = json.loads(inp.get("data") or "{}")
        except ValueError:
            return "ERROR: data must be a JSON object string (or '')"
        if not isinstance(data, dict):
            return "ERROR: data must be a JSON object"
        s.update(service=svc, data=data)
    if action == "assist":
        if not (inp.get("text") or "").strip():
            return "ERROR: assist needs text (what to ask Home Assistant's Assist)"
        s["text"] = inp["text"].strip()
    if action == "history":
        m = re.search(r"hours?=(\d+)", inp.get("filter") or "")
        s["hours"] = int(m.group(1)) if m else 24
    s.update(entity=ent, filter=(inp.get("filter") or "").strip(), confirm=bool(inp.get("confirm")))
    return s


def command(spec: dict) -> str:
    src = base64.b64encode(REMOTE.read_bytes()).decode()
    return (f"printf %s {src} | base64 -d > \"${{TMPDIR:-/tmp}}/aetheris-ha-$$.py\" && "
            f"python3 \"${{TMPDIR:-/tmp}}/aetheris-ha-$$.py\" {shlex.quote(json.dumps(spec))}; "
            f"rc=$?; rm -f \"${{TMPDIR:-/tmp}}/aetheris-ha-$$.py\"; exit $rc")


async def call(action: str, inp: dict) -> str:
    if not enabled():
        return "ERROR: Home Assistant isn't configured (home_assistant.enabled, url, token_ref in config.yaml)."
    ref = cfg("token_ref") or ""
    if not ref.startswith("pass://"):
        return "ERROR: home_assistant.token_ref must be a pass:// reference to the long-lived token."
    spec = spec_for(action, inp)
    if isinstance(spec, str):
        return spec
    from . import pass_vault
    if not pass_vault.enabled():
        return "ERROR: Home Assistant needs the Proton Pass integration (secrets_vault.provider) for its token."
    what = action + (f" {spec.get('service')}" if action == "call" else "") + \
        (f" {spec['entity']}" if spec.get("entity") else "") + (" (confirmed)" if spec.get("confirm") else "")
    db.audit("aetheris", "home_assistant", what[:300])
    out = await pass_vault.run_with_secrets(command(spec), {"HA_TOKEN": ref}, f"Home Assistant: {what}"[:200],
                                            timeout=int(cfg("timeout_seconds") or 20) * 3 + 30)
    if out.startswith("exit 0\n"):
        return out[7:].strip()
    return out
