"""The brain's `device` tool on top of the device channel (device_hub; the app's docs/protocol.md, "Device channel").

Paired desktops (eDEX-DE sessions) keep a channel open through the app; Aetheris asks them to run a command, open
a URL or app, drive the eDEX-DE interface (ui: its IPC commands), or take a
screenshot. Policy: exec is never silent. Every request shows an approval card on the device
and blocks until the device answers or devices.consent_timeout_s passes; only status approved means it ran ('always
allow' patterns live on the device, never here). device_hub audit-logs every request and its outcome."""
from __future__ import annotations

import logging
import re
import time

from . import config
from .device_hub import DeviceError, hub

log = logging.getLogger("aetheris.devices")
ACTION = {"exec": "exec", "open": "open_url", "ui": "ui", "screenshot": "screenshot",   # tool action -> channel action
          "phone": "phone", "voice": "voice"}
PHONE_ACTIONS = ("timer", "alarm", "call", "text", "open_app", "media", "navigate", "flashlight", "volume", "dnd",
                 "settings_panel", "read_notifications", "contacts")
VOICE_ACTIONS = ("end", "open_thread", "ask_unlock")
URL_RE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)                         # https://…, file:…, mailto:…


def cfg(key: str, default=None):
    return config.get(f"devices.{key}", default)


def _desktops() -> list[dict]:
    return [d for d in hub.online() if d.get("kind") == "desktop"]


def _phones() -> list[dict]:
    return [d for d in hub.online() if d.get("kind") == "android" and ({"phone", "voice"} & set(d.get("actions", [])))]


def context_line() -> str:
    ds, ps = _desktops(), _phones()
    out = ("desktop devices (device tool; every action needs the owner's consent on the device): " + "; ".join(
        f"{d['name']} [{', '.join(d['actions']) or 'nothing allowed'}]" for d in ds)) if ds else "desktop devices: none online"
    if ps:
        out += ("; phones with the voice assistant (device tool phone/voice actions; calls and texts are confirmed by "
                "voice on the phone): " + "; ".join(f"{d['name']} [{', '.join(d['actions'])}]" for d in ps))
    return out


def describe() -> str:
    ds = hub.online()
    if not ds:
        return "No devices online (a desktop appears here while its eDEX-DE session is connected)."
    return "\n".join(
        f"- {d['name']} (id {d['id']}, {d['kind']}): may be asked {', '.join(d['actions']) or 'nothing'}"
        + (f" (it reports {', '.join(d['caps']) or 'nothing'}; scopes {', '.join(d['scopes']) or 'none'})"
           if set(d["caps"]) != set(d["actions"]) else "")
        + f"; online since {time.strftime('%H:%M', time.localtime(d['since']))}" for d in ds)


def channel_args(action: str, args: dict) -> dict:
    if action == "phone":
        import json
        try:
            data = json.loads(args.get("data") or "{}")
        except ValueError:
            data = {}
        return {"action": args["command"], **(data if isinstance(data, dict) else {})}
    if action == "voice":
        return {"action": args["command"], **({"thread": args["target"]} if args.get("target") else {})}
    if action == "exec":
        return {"command": args["command"], **({"cwd": args["cwd"]} if args.get("cwd") else {})}
    if action == "ui":
        return {"command": args["command"]}
    if action == "open":
        t = args["target"].strip()
        return {"url": t} if URL_RE.match(t) else {"app": t}
    return {}


async def request(device: str, action: str, args: dict, reason: str = "", actor: str = "aetheris") -> str:
    """Ask a device and wait for its answer. -> text for the tool result."""
    if action not in ACTION:
        return f"ERROR: unknown device action {action!r}"
    timeout = float(cfg("consent_timeout_s") or 300)
    try:
        res = await hub.request(device, ACTION[action], channel_args(action, args), timeout=timeout,
                                reason=reason, actor=actor)
    except DeviceError as e:
        online = ", ".join(d["name"] for d in hub.online()) or "none"
        return f"ERROR: {e}. Online devices: {online}"
    return format_result(res)


def format_result(res: dict) -> str:
    name, st = res.get("device", "the device"), res.get("status")
    if st == "timeout":
        return f"No answer from {name} in time, so nothing ran (the request was withdrawn from the device)."
    if st == "offline":
        return f"{name} went offline before answering; nothing ran."
    if st == "denied":
        return f"{config.OWNER} did not allow it on {name}; nothing ran."
    if st == "error":
        return f"ERROR on {name}: {res.get('error') or 'it failed'}" + (
            f"\n{str(res['output'])[-2000:]}" if res.get("output") else "")
    if st != "approved":
        return f"ERROR: unexpected answer from {name}: {st!r}; treat it as not run."
    how = f"always-allow pattern {res['pattern']!r}" if res.get("pattern") else f"{config.OWNER} approved it"
    head = f"{name}: {how}."
    mx = int(cfg("output_max_chars") or 12000)
    if res.get("action") == "exec":
        out, err = str(res.get("output") or ""), str(res.get("stderr") or "")
        return (f"{head}\nexit {res.get('exit_code')}\n{out[-mx:]}"
                + (f"\n[stderr]\n{err[-mx // 4:]}" if err.strip() else ""))
    if res.get("action") in ("phone", "voice"):
        # The phone says what it did (or what the owner answered), in a line it also spoke.
        return f"{name}: {res.get('output') or 'done'}"
    if res.get("action") == "ui":
        return f"{head}\n{str(res.get('output') or res.get('text') or '(no output)')[-mx:]}"
    if res.get("action") == "screenshot":
        att = str(res.get("attachment") or "")
        if att and _show(name, att):
            return f"{head} Screenshot {att}, shown in the main thread."
        return f"{head} Screenshot attachment: {att or '(none returned)'}."
    return f"{head} Opened."


def _show(name: str, att: str) -> bool:
    try:
        from . import app_hub, attachments
        meta = attachments.get(att)
        if not meta:
            return False
        app_hub.emit("main", "message", {"role": "assistant", "text": f"Screenshot from {name}", "source": "aetheris",
                                         "attachments": [attachments.public(meta)]})
        return True
    except Exception:
        log.exception("showing the screenshot failed")
        return False
