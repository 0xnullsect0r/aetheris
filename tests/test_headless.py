"""Offline: headless mode (discord.enabled: false). main.py asks for the app token instead of Discord's settings;
HeadlessBot boots without a Discord connection, an app message gets a brain reply (LLM mocked) as events, and the
main conversation's deliveries (event briefs) reach the owner as app messages."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, bot as bot_mod, config, db, llm, main  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.headless import HeadlessBot  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

NS = types.SimpleNamespace
H = {"Authorization": "Bearer head-token"}


class Blk:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_dump(self, exclude_none=True):
        return dict(self.__dict__)


def fake_llm(replies, gate):
    calls = []

    async def create(on_event=None, **kw):
        calls.append((kw["messages"][-1]["content"][-1]["text"], on_event is not None))
        await gate.wait()
        text = replies.pop(0)
        if on_event:
            on_event(NS(type="content_block_start", index=0, content_block=NS(type="text")))
            on_event(NS(type="content_block_delta", index=0, delta=NS(type="text_delta", text=text)))
            on_event(NS(type="content_block_stop", index=0))
        return NS(content=[Blk(type="text", text=text)], stop_reason="end_turn",
                  usage=NS(input_tokens=1, output_tokens=1))
    return create, calls


def test_main_checks_settings_for_the_mode():
    config.ANTHROPIC_API_KEY, config.APP_TOKEN, config.DISCORD_TOKEN = "k", "", ""
    config.DISCORD_ENABLED = True
    assert "DISCORD_TOKEN" in main.missing_settings()
    config.DISCORD_ENABLED = False
    assert main.missing_settings() == ["AETHERIS_APP_TOKEN"]
    config.APP_TOKEN = "head-token"
    assert main.missing_settings() == []


def test_headless_boot_message_and_delivery():
    config.DISCORD_ENABLED, config.APP_TOKEN, config.DISCORD_TOKEN = False, "head-token", ""
    db.ex("DELETE FROM app_events")
    orig = llm.create
    bot_mod.EVENT_BATCH_SECONDS = 0.01
    calls = []

    async def go():
        gate = asyncio.Event()
        create, seen = fake_llm(["Hello Alex, all quiet.", "The TestProject builder finished; tests pass."], gate)
        llm.create = create
        calls.append(seen)
        b = HeadlessBot()
        await b.start(serve=False, loops=False)
        assert brain.bot is b and b.user is None and b.chan("projects") is None
        async with TestClient(TestServer(api.make_app(b))) as c:
            info = await (await c.get("/app/v1/info", headers=H)).json()
            assert info["discord"] is False
            r = await c.post("/app/v1/threads/main/messages", json={"text": "anything new?", "client_id": "c-9"},
                             headers=H)
            assert r.status == 202
            await asyncio.sleep(0.05)
            assert b.busy()["messages"] == 1 and b.busy()["turns"]   # the app turn holds off a deploy restart
            gate.set()
            for _ in range(200):
                await asyncio.sleep(0.01)
                if any(e["kind"] == "turn_end" for e in hub.page("main")[0]):
                    break
            evs = (await (await c.get("/app/v1/threads/main/events", headers=H)).json())["events"]
            assert [e["kind"] for e in evs] == ["message", "turn_start", "message", "turn_end"]
            assert evs[0]["data"]["client_id"] == "c-9"
            # enforce.presend: a reply never starts with the owner's name
            assert evs[2]["data"] == {"role": "assistant", "text": "All quiet.", "source": "aetheris"}
            assert b.busy()["messages"] == 0
            # a worker event goes through the main conversation and is delivered to the app
            await b.report_to_main("the TestProject builder (w0001) finished: tests pass", "normal")
            for _ in range(300):
                await asyncio.sleep(0.01)
                if any(e["data"].get("urgency") for e in hub.page("main")[0] if e["kind"] == "message"):
                    break
            msgs = [e["data"] for e in hub.page("main")[0] if e["kind"] == "message"]
            notes = [e["data"] for e in hub.page("main")[0] if e["kind"] == "notice"]
            assert not any(n.get("kind") == "background_turn" for n in notes)   # the injected input never shows
            assert msgs[-1] == {"role": "assistant", "text": "The TestProject builder finished; tests pass.",
                                "source": "aetheris", "urgency": "normal"}
            sent = await b.deliver("Quick note", "normal")
            assert sent and isinstance(sent[0].id, int)                # proof of delivery for the proactive loop
    try:
        asyncio.run(go())
    finally:
        llm.create = orig
    assert calls[0][0] == ("anything new?", True)                       # streamed for the app
