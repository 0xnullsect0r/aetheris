"""The device channel (the aetheris-app repo's docs/protocol.md, "Device channel").

A paired device (a desktop running eDEX-DE) keeps one SSE channel open through the web app, which tells us who it
is in X-Aetheris-Device-* headers (only the web app holds the app token). Aetheris sends it requests: run a command,
open a URL, take a screenshot, read the clipboard, show a notice. The device asks its owner and answers with a
result (POST device/results). Nothing runs without that answer: exec is never silent, and "always allow" patterns
live on the device, not here.

A request is allowed only when the device reported the capability (caps) AND holds the scope for it:
    exec, open_url -> exec        screenshot, clipboard -> context        notify -> notify
    ui -> ui   (drive the desktop's own interface: {"command": "<edex-de ipc command>"}; the device reports the cap
                only while its owner allows it there, and refuses program, power and quit commands)

For the brain's tools (device_list, device_exec, device_open, device_screenshot):
    hub.online()                                     -> [{id, name, kind, caps, scopes, actions, since}]
    await hub.request(device, action, args, timeout) -> {status: approved|denied|error|timeout|offline, ...}
Every request and its outcome is written to the audit table, like ssh_access.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field

from . import db

log = logging.getLogger("aetheris.device_hub")

ACTIONS = ("exec", "open_url", "screenshot", "clipboard", "notify", "ui", "phone", "voice")
ACTION_SCOPE = {"exec": "exec", "open_url": "exec", "screenshot": "context", "clipboard": "context",
                "notify": "notify", "ui": "ui",
                # The phone assistant: phone actions (timers, calls, texts, ...) need the owner's "phone" grant;
                # voice actions only steer the running voice session (end, open a thread, ask to unlock).
                "phone": "phone", "voice": "chat"}
RESULT_STATUSES = ("approved", "denied", "error")
DEFAULT_TIMEOUT = 300.0          # the owner may be away from the desktop; the brain's tool waits this long
MAX_TIMEOUT = 1800.0
MAX_OUTPUT = 200_000             # characters of command output kept from a result
PING_S = 15


class DeviceError(Exception):
    """A request that can't be sent: unknown/offline device, or an action it doesn't allow."""


@dataclass
class Conn:
    id: int
    name: str
    kind: str
    scopes: list[str]
    caps: list[str]
    since: float
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)

    @property
    def actions(self) -> list[str]:
        """What may be asked of this device: reported as a capability and allowed by a scope."""
        return [a for a in ACTIONS if a in self.caps and ACTION_SCOPE[a] in self.scopes]

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": self.kind, "caps": list(self.caps),
                "scopes": list(self.scopes), "actions": self.actions, "since": self.since}


@dataclass
class Pending:
    rid: str
    device: int
    action: str
    future: asyncio.Future


class Hub:
    def __init__(self):
        self.conns: dict[int, list[Conn]] = {}
        self.pending: dict[str, Pending] = {}

    # ---------------------------------------------------------------- channels
    def connect(self, device_id: int, name: str, kind: str, scopes: list[str], caps: list[str]) -> Conn:
        c = Conn(device_id, name, kind, [s for s in scopes if s], [a for a in caps if a in ACTIONS], time.time())
        self.conns.setdefault(device_id, []).append(c)
        db.audit("device", "device.online", f"{name} (#{device_id}, {kind}) can: {' '.join(c.actions) or 'nothing'}")
        return c

    def disconnect(self, c: Conn) -> None:
        lst = self.conns.get(c.id, [])
        if c in lst:
            lst.remove(c)
        if not lst:
            self.conns.pop(c.id, None)
            db.audit("device", "device.offline", f"{c.name} (#{c.id})")

    def conn(self, device: int | str) -> Conn | None:
        """The newest channel of a device, by id or (case-insensitive) name."""
        if isinstance(device, str) and device.strip().lstrip("#").isdigit():
            device = int(device.strip().lstrip("#"))
        if isinstance(device, int):
            lst = self.conns.get(device)
            return lst[-1] if lst else None
        key = str(device).strip().lower()
        for lst in self.conns.values():
            if lst and lst[-1].name.lower() == key:
                return lst[-1]
        return None

    def online(self) -> list[dict]:
        return [lst[-1].public() for lst in self.conns.values() if lst]

    # ---------------------------------------------------------------- requests
    async def request(self, device: int | str, action: str, args: dict | None = None,
                      timeout: float = DEFAULT_TIMEOUT, reason: str = "", actor: str = "aetheris") -> dict:
        """Asks a device to do something and waits for its answer (the owner's consent there, then the outcome).
        -> {status: approved|denied|error|timeout|offline, ...the device's result fields}. Raises DeviceError when
        the device is unknown or the action isn't allowed for it."""
        if action not in ACTIONS:
            raise DeviceError(f"unknown action {action!r} (one of {', '.join(ACTIONS)})")
        c = self.conn(device)
        if c is None:
            raise DeviceError(f"device {device!r} is not online")
        if action not in c.actions:
            why = "didn't report that capability" if action not in c.caps else \
                f"lacks the {ACTION_SCOPE[action]} scope (grant it in Settings → Devices)"
            raise DeviceError(f"{c.name} can't be asked to {action}: it {why}")
        timeout = max(5.0, min(float(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        rid = "dr_" + secrets.token_hex(8)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = Pending(rid, c.id, action, fut)
        summary = _summary(action, args or {})
        db.audit(actor, f"device.{action}", f"{c.name} (#{c.id}) {rid}: {summary}")
        await c.queue.put({"kind": "request", "data": {"rid": rid, "action": action, "args": args or {},
                                                       "reason": reason[:500], "timeout": timeout,
                                                       "ts": time.time()}})
        try:
            res = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            res = {"status": "timeout"}
            for lst in self.conns.get(c.id, []):
                await lst.queue.put({"kind": "cancel", "data": {"rid": rid}})
        finally:
            self.pending.pop(rid, None)
        res = {"rid": rid, "device": c.name, "action": action, **res}
        db.audit(c.name, f"device.{action}.{res['status']}", f"{rid}: {_result_summary(res)}")
        return res

    def result(self, device_id: int, d: dict) -> tuple[int, str]:
        """A device's answer. -> (http status, error text or 'ok'). Only the device a request went to can answer it."""
        rid = d.get("rid")
        p = self.pending.get(rid) if isinstance(rid, str) else None
        if p is None:
            return 404, "unknown or finished request"
        if p.device != device_id:
            return 403, "that request was sent to another device"
        status = d.get("status")
        if status not in RESULT_STATUSES:
            return 422, "status must be approved, denied or error"
        out = {"status": status}
        for k, typ in (("output", str), ("stderr", str), ("text", str), ("error", str), ("exit_code", int),
                       ("attachment", str), ("pattern", str)):
            v = d.get(k)
            if isinstance(v, typ) and not isinstance(v, bool):
                out[k] = v[:MAX_OUTPUT] if isinstance(v, str) else v
        if not p.future.done():
            p.future.set_result(out)
        return 200, "ok"


def _summary(action: str, args: dict) -> str:
    if action == "exec":
        return f"run `{str(args.get('command', ''))[:300]}`" + (f" in {args['cwd']}" if args.get("cwd") else "")
    if action == "open_url":
        return f"open {str(args.get('url') or args.get('app') or '')[:300]}"
    if action == "notify":
        return f"notice: {str(args.get('title', ''))[:120]}"
    if action == "ui":
        return f"interface: {str(args.get('command', ''))[:200]}"
    if action in ("phone", "voice"):
        rest = {k: v for k, v in args.items() if k != "action"}
        return f"{action} {args.get('action', '')} {str(rest)[:200] if rest else ''}".strip()
    return action


def _result_summary(r: dict) -> str:
    bits = [r["status"]]
    if "exit_code" in r:
        bits.append(f"exit {r['exit_code']}")
    if r.get("pattern"):
        bits.append(f"always-allowed by {r['pattern'][:120]}")
    if r.get("error"):
        bits.append(r["error"][:200])
    return ", ".join(bits)


hub = Hub()
