"""Paired desktop devices (e.g. eDEX-DE) that Aetheris can act on, always with the owner's consent on the device.

The app's web server authenticates the device (its token and scopes) and relays two backend routes, adding the
device's identity in headers (trusted because only the web server holds the backend token):

    GET  /app/v1/devices/channel   SSE, one per connected device. Opening it = the device is online with the
                                   capabilities it declared; events `device_request` {rid, action, ...} and
                                   `device_request_cancel` {rid}; `: ping` comments keep it alive.
    POST /app/v1/devices/results   {rid, consent: approved|always|denied, exit_code?, stdout?, stderr?,
                                   attachment?, error?} from that device.
    headers: x-aetheris-device-id, x-aetheris-device-name, x-aetheris-device-kind, x-aetheris-device-caps (comma)

Actions: exec {command, cwd} (cap exec), open {target: URL or app} (cap open_url), screenshot (cap screenshot).
Policy: exec is never silent. Every request shows a consent card on the device and blocks until its answer or
devices.consent_timeout_s; only consent approved/always counts as having run ('always allow' patterns live on
the device, never here). Every request and result is audit-logged."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field

from . import config, db

log = logging.getLogger("aetheris.devices")
CAP_FOR = {"exec": "exec", "open": "open_url", "screenshot": "screenshot"}
RAN = ("approved", "always")


def cfg(key: str, default=None):
    return config.get(f"devices.{key}", default)


@dataclass
class Device:
    id: str
    name: str
    kind: str
    caps: list[str]
    since: float
    conn: int                                   # the channel connection holding this registration
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)


_devices: dict[str, Device] = {}
_pending: dict[str, dict] = {}                  # rid -> {"device", "action", "event", "result"}
_conn = 0


# ---------------------------------------------------------------- registry
def register(dev_id: str, name: str, kind: str, caps: list[str]) -> Device:
    global _conn
    _conn += 1
    d = Device(dev_id, name or dev_id, kind or "desktop", sorted({c.strip() for c in caps if c.strip()}),
               time.time(), _conn)
    _devices[dev_id] = d
    db.audit("aetheris", "device_online", f"{d.name} ({d.id}, {d.kind}): {', '.join(d.caps) or 'no caps'}")
    return d


def unregister(d: Device) -> None:
    if _devices.get(d.id) is d:      # a newer connection of the same device replaced this one: keep that
        _devices.pop(d.id, None)
        db.audit("aetheris", "device_offline", f"{d.name} ({d.id})")


def close_all() -> None:
    """Shutdown: end every open channel (devices reconnect to the new process)."""
    for d in list(_devices.values()):
        d.queue.put_nowait({"type": "_close"})


def online(kind: str | None = None) -> list[Device]:
    return [d for d in _devices.values() if kind is None or d.kind == kind]


def find(ref: str) -> Device | None:
    ref = (ref or "").strip().lower()
    for d in _devices.values():
        if ref in (d.id.lower(), d.name.lower()):
            return d
    return None


def context_line() -> str:
    ds = online("desktop")
    if not ds:
        return "desktop devices: none online"
    return "desktop devices (device tool; every action needs the owner's consent on the device): " + "; ".join(
        f"{d.name} [{', '.join(d.caps) or 'no capabilities'}]" for d in ds)


def describe() -> str:
    ds = online()
    if not ds:
        return "No devices online (a desktop appears here while its eDEX-DE session is connected)."
    return "\n".join(f"- {d.name} (id {d.id}, {d.kind}): {', '.join(d.caps) or 'no capabilities'}; online since "
                     f"{time.strftime('%H:%M', time.localtime(d.since))}" for d in ds)


# ---------------------------------------------------------------- requests
async def request(ref: str, action: str, args: dict, origin: str = "aetheris") -> str:
    """Ask a device to do something and wait for its consent result. -> text for the caller (tool result)."""
    if action not in CAP_FOR:
        return f"ERROR: unknown device action {action!r}"
    d = find(ref)
    if d is None:
        return f"ERROR: no online device {ref!r}. Online: " + (", ".join(x.name for x in online()) or "none")
    cap = CAP_FOR[action]
    if cap not in d.caps:
        return f"ERROR: {d.name} does not offer {cap} (it offers: {', '.join(d.caps) or 'nothing'})"
    timeout = float(cfg("consent_timeout_s") or 300)
    rid = "dr" + secrets.token_hex(6)
    what = {"exec": lambda: f"exec {args.get('command', '')!r}" + (f" in {args['cwd']}" if args.get("cwd") else ""),
            "open": lambda: f"open {args.get('target', '')!r}", "screenshot": lambda: "screenshot"}[action]()
    db.audit(origin, f"device_{action}", f"{d.name} ({d.id}) {rid}: {what}"[:500])
    ev = asyncio.Event()
    _pending[rid] = {"device": d.id, "action": action, "event": ev, "result": None}
    await d.queue.put({"type": "device_request", "rid": rid, "action": action, "timeout_s": int(timeout),
                       "requested_by": origin, **{k: v for k, v in args.items() if v not in (None, "")}})
    try:
        await asyncio.wait_for(ev.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    p = _pending.pop(rid, {})
    res = p.get("result")
    if res is None:
        await d.queue.put({"type": "device_request_cancel", "rid": rid})
        db.audit("aetheris", "device_result", f"{d.name} {rid}: no answer within {int(timeout)} s")
        return (f"No consent answer from {d.name} within {int(timeout)} s, so nothing ran (the request was "
                "withdrawn from the device).")
    return format_result(d, action, args, res)


def format_result(d: Device, action: str, args: dict, res: dict) -> str:
    consent = str(res.get("consent") or "")
    if consent not in RAN:
        db.audit("aetheris", "device_result", f"{d.name}: {action} {consent or 'no consent'}")
        return f"{config.OWNER} did not allow it on {d.name} ({consent or 'no consent given'}); nothing ran."
    mx = int(cfg("output_max_chars") or 12000)
    head = f"{d.name}: {config.OWNER} allowed it ({'always-allow pattern' if consent == 'always' else 'once'})."
    if res.get("error"):
        db.audit("aetheris", "device_result", f"{d.name}: {action} error: {str(res['error'])[:300]}")
        return f"{head} It failed on the device: {str(res['error'])[:mx]}"
    if action == "exec":
        out = str(res.get("stdout") or "")
        err = str(res.get("stderr") or "")
        db.audit("aetheris", "device_result", f"{d.name}: exec exit {res.get('exit_code')}")
        body = (f"exit {res.get('exit_code')}\n" + out[-mx:] + (f"\n[stderr]\n{err[-mx // 4:]}" if err.strip() else ""))
        return f"{head}\n{body}"
    if action == "screenshot":
        att = str(res.get("attachment") or "")
        db.audit("aetheris", "device_result", f"{d.name}: screenshot {att}")
        if att:
            _show_screenshot(d, att)
        return f"{head} Screenshot attachment {att or '(none)'}" + (", shown in the main thread." if att else ".")
    db.audit("aetheris", "device_result", f"{d.name}: opened {args.get('target', '')}"[:300])
    return f"{head} Opened {args.get('target', '')}."


def _show_screenshot(d: Device, att: str) -> None:
    try:
        from . import app_hub, attachments
        meta = attachments.get(att)
        if meta:
            app_hub.emit("main", "message", {"role": "assistant", "text": f"Screenshot from {d.name}",
                                             "source": "aetheris", "attachments": [attachments.public(meta)]})
    except Exception:
        log.exception("showing the screenshot failed")


def deliver(dev_id: str, body: dict) -> tuple[int, str]:
    """A device's result for one of its requests. -> (status, error)."""
    rid = str(body.get("rid") or "")
    p = _pending.get(rid)
    if p is None:
        return 404, "unknown or expired request"
    if p["device"] != dev_id:
        return 403, "this request belongs to another device"
    if str(body.get("consent") or "") not in ("approved", "always", "denied"):
        return 422, "consent must be approved, always or denied"
    p["result"] = body
    p["event"].set()
    return 200, ""


# ---------------------------------------------------------------- routes (added by app_api under /app/v1)
def _identity(req) -> tuple[str, str, str, list[str]]:
    h = req.headers
    return (h.get("x-aetheris-device-id", "").strip(), h.get("x-aetheris-device-name", "").strip(),
            h.get("x-aetheris-device-kind", "").strip() or "desktop",
            [c for c in h.get("x-aetheris-device-caps", "").split(",") if c.strip()])


async def channel_route(req):
    from aiohttp import web
    dev_id, name, kind, caps = _identity(req)
    if not dev_id:
        return web.json_response({"error": "no device identity (x-aetheris-device-id)"}, status=400)
    d = register(dev_id, name, kind, caps)
    resp = web.StreamResponse(headers={"content-type": "text/event-stream", "cache-control": "no-cache",
                                       "x-accel-buffering": "no"})
    await resp.prepare(req)
    ping = float(cfg("ping_seconds") or 15)
    try:
        await resp.write(f"event: hello\ndata: {json.dumps({'device': d.id, 'caps': d.caps})}\n\n".encode())
        while True:
            try:
                ev = await asyncio.wait_for(d.queue.get(), ping)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
                continue
            if ev["type"] == "_close":
                break
            await resp.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        unregister(d)
    return resp


async def results_route(req):
    from aiohttp import web
    dev_id = _identity(req)[0]
    try:
        body = await req.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"error": "body must be JSON"}, status=422)
    status, err = deliver(dev_id, body if isinstance(body, dict) else {})
    return web.json_response({"ok": True} if status == 200 else {"error": err}, status=status)
