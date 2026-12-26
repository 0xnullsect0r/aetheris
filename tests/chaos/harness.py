"""Chaos harness: a LOCAL copy of the brain + app backend (never the live VM).

- the real aiohttp app (api.make_app) on a real loopback socket, the real Brain, inbox, hold and app hub;
- the model is replaced by FakeModel (Brain._dispatch_turn): it can answer, block, hang in a tool call, be slow;
- Proxy: a TCP proxy between "the app" and the backend that can add latency, stall or cut every connection;
- Sse: an SSE client of /app/v1/stream that records every event with its arrival time.
Everything lives in the throwaway data dir tests/_setup.py made."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import _setup  # noqa: E402,F401

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from aetheris import api, app_hub, config, db, hold, inbox  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402
from aetheris.workers import manager  # noqa: E402

TOKEN = "chaos-app-token"
H = {"Authorization": f"Bearer {TOKEN}"}
P = "/app/v1"
LEAK = "SHOULD-NEVER-REACH-CHAT"


class FakeModel:
    """mode: reply | block | hang_tool | slow (reply after `delay`)."""

    def __init__(self):
        self.mode = "reply"
        self.delay = 0.0
        self.calls: list[dict] = []
        self.cancelled = 0

    async def dispatch(self, brain, key, text, where, on_progress, auto_ack, images):
        call = {"text": text, "where": where, "t": time.monotonic()}
        self.calls.append(call)
        try:
            if where.startswith("background"):
                await asyncio.sleep(self.delay or 0.01)
                em = brain.__dict__.get("app_turns", {}).get(key)
                if em:
                    em.end("ok")
                return ""                       # background turns stay quiet unless the model chooses to speak
            if self.mode == "block":
                await asyncio.sleep(3600)
            elif self.mode == "hang_tool":
                async def never():
                    await asyncio.sleep(3600)
                brain_mod.Brain._tool = lambda self, n, i, k: never()
                await brain._run_tool("run_shell", {"cmd": "sleep infinity"}, key)
            elif self.mode == "slow":
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            if on_progress:
                try:
                    await on_progress(LEAK)     # a cancelled turn trying to speak must never reach the chat
                except Exception:
                    pass
            raise
        reply = f"reply to: {text[-60:]}"
        em = brain.__dict__.get("app_turns", {}).get(key)
        if em:                                   # what the real dispatch does when the turn ends
            em.end("ok", reply)
        return reply


class FakeBot:
    def busy(self):
        return {"messages": len(self.__dict__.get("_app_tasks", ())), "turns": {}, "compacting": []}


def reset_state():
    config.APP_TOKEN, config.API_TOKEN = TOKEN, "chaos-worker-token"
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()
    db.kv_set(hold.KV, {})
    db.kv_set("inflight_app", {})
    for t in ("app_events", "workers", "questions"):
        db.ex(f"DELETE FROM {t}")
    manager.workers.clear()
    app_hub.hub.subs.clear() if hasattr(app_hub.hub, "subs") else None


def install(monkeypatch) -> FakeModel:
    reset_state()
    m = FakeModel()
    monkeypatch.setattr(brain_mod.Brain, "schedule_precompact", lambda self, key, idle_s=20.0: None)
    monkeypatch.setattr(brain_mod.Brain, "schedule_compact", lambda self, key: None)
    monkeypatch.setattr(brain_mod.Brain, "_tool", brain_mod.Brain._tool)
    monkeypatch.setattr(brain_mod.av, "owner_back", lambda text: [])
    monkeypatch.setitem(config.C.setdefault("tools", {}), "background_after_s", 0)

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        return await m.dispatch(self, key, text, where, on_progress, auto_ack, images)
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", fake_dispatch)
    b = brain_mod.brain
    for d in (b.turn_tasks, b.inflight, b.locks):
        d.clear()
    b.__dict__.get("tool_tasks", {}).clear()
    return m


class Server:
    def __init__(self, bot=None):
        self.bot = bot or FakeBot()
        self.runner = None
        self.port = 0

    async def __aenter__(self):
        self.runner = web.AppRunner(api.make_app(self.bot), shutdown_timeout=0.5)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *a):
        await self.runner.cleanup()


class Proxy:
    """latency: seconds added per chunk each way; stalled: hold all bytes; cut(): reset every connection."""

    def __init__(self, target_port: int):
        self.target, self.latency, self.stalled = target_port, 0.0, False
        self.conns: list[tuple] = []
        self.port = 0
        self.srv = None

    async def __aenter__(self):
        self.srv = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        self.port = self.srv.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *a):
        self.cut()
        self.srv.close()

    async def _pipe(self, r, w):
        try:
            while data := await r.read(65536):
                while self.stalled:
                    await asyncio.sleep(0.02)
                if self.latency:
                    await asyncio.sleep(self.latency)
                w.write(data)
                await w.drain()
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    async def _conn(self, cr, cw):
        sr, sw = await asyncio.open_connection("127.0.0.1", self.target)
        self.conns.append((cw, sw))
        await asyncio.gather(self._pipe(cr, sw), self._pipe(sr, cw))

    def cut(self):
        for cw, sw in self.conns:
            for w in (cw, sw):
                try:
                    w.transport.abort()
                except Exception:
                    pass
        self.conns.clear()


class Sse:
    """Reads /app/v1/stream into self.events [(monotonic_t, event)]; reconnects with Last-Event-ID if asked."""

    def __init__(self, port: int, token: str = TOKEN, reconnect: bool = True):
        self.url = f"http://127.0.0.1:{port}{P}/stream"
        self.token, self.reconnect = token, reconnect
        self.events: list[tuple[float, dict]] = []
        self.last_id = None
        self.connects = 0
        self.closed_by_server = 0
        self.status = None
        self.task = None

    async def __aenter__(self):
        self.task = asyncio.create_task(self._run())
        await self.wait(lambda: self.connects > 0, 3)
        return self

    async def __aexit__(self, *a):
        self.task.cancel()
        try:
            await self.task
        except BaseException:
            pass

    async def _run(self):
        async with aiohttp.ClientSession() as s:
            while True:
                hdr = {"Authorization": f"Bearer {self.token}"}
                if self.last_id is not None:
                    hdr["Last-Event-ID"] = str(self.last_id)
                try:
                    async with s.get(self.url, headers=hdr, timeout=aiohttp.ClientTimeout(total=None,
                                                                                         sock_read=30)) as r:
                        self.status = r.status
                        if r.status != 200:
                            return
                        self.connects += 1
                        buf = ""
                        async for chunk in r.content.iter_any():
                            buf += chunk.decode()
                            while "\n\n" in buf:
                                frame, buf = buf.split("\n\n", 1)
                                for line in frame.splitlines():
                                    if line.startswith("data:"):
                                        ev = json.loads(line[5:])
                                        if ev.get("id") is not None:
                                            self.last_id = ev["id"]
                                        self.events.append((time.monotonic(), ev))
                        self.closed_by_server += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                if not self.reconnect:
                    return
                await asyncio.sleep(0.1)

    async def wait(self, pred, timeout: float):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            await asyncio.sleep(0.01)
        return False

    def kinds(self, kind, **match):
        return [(t, e) for t, e in self.events if e.get("kind") == kind
                and all((e.get("data") or {}).get(k) == v for k, v in match.items())]

    def acks(self):
        return self.kinds("notice", ack=True)

    def chat_text(self) -> str:
        return json.dumps([e for _, e in self.events])


async def post(port: int, text: str, token: str = TOKEN, timeout: float = 10) -> tuple[int, float]:
    t0 = time.monotonic()
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}{P}/threads/main/messages", json={"text": text},
                          headers={"Authorization": f"Bearer {token}"},
                          timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            await r.read()
            return r.status, t0


async def control(port: int, action: str, token: str = TOKEN) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}{P}/control/hold", json={"action": action},
                          headers={"Authorization": f"Bearer {token}"}) as r:
            return {"status": r.status, **(await r.json())}


BG = "background: worker events"
PROACTIVE = "background: proactive tick"


async def worker_event(i: int, text: str = "finished"):
    return await brain_mod.brain.handle("main", f"worker w{i:02d} {text}", BG)


def run(coro, timeout=60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def app_api_ping() -> float:
    from aetheris import app_api
    return app_api.PING_S
