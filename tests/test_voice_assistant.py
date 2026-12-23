"""Offline: the phone voice assistant's brain side (docs/protocol.md in aetheris-app, "Voice assistant"): the
voice-assistant surface and its spoken style, the locked flag, the assistant voice profile (George on ElevenLabs,
Kokoro bm_george as the fallback) for tts and stt, and the device tool's phone and voice actions."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import numpy as np  # noqa: E402

from aetheris import brain, devices, surface, voice  # noqa: E402
from aetheris.device_hub import hub as dhub  # noqa: E402
from test_app_api import H, fresh, with_client  # noqa: E402

PHONE = {"X-Aetheris-Device-Id": "1", "X-Aetheris-Device-Name": "Pixel%2011%20Pro%20XL", "X-Aetheris-Device-Kind": "android",
         "X-Aetheris-Device-Scopes": "chat status notify phone", "X-Aetheris-Device-Caps": "phone voice notify"}


def test_surface_style_and_locked_in_where():
    assert "voice-assistant" in surface.SURFACES
    w = surface.where("voice-assistant", False, True, "Pixel 11 Pro XL (id 1)")
    assert "spoken aloud" in w and "1-3 short sentences" in w and "open_thread" in w
    assert "phone LOCKED" in w and "from device Pixel 11 Pro XL (id 1)" in w
    assert "phone unlocked" in surface.where("voice-assistant", False, False)
    assert "LOCKED" not in surface.where("mobile-app", False)


def test_message_with_voice_surface_and_locked(monkeypatch):
    fresh()
    seen = {}

    async def fake_turn(key, text, where, ids):
        seen["where"] = where
    from aetheris import app_api
    monkeypatch.setattr(app_api, "brain_turn", fake_turn)

    async def go(c, _b):
        r = await c.post("/app/v1/threads/main/messages", headers={**H, **PHONE},
                         json={"text": "set a timer for ten minutes", "surface": "voice-assistant", "locked": True, "client_id": "c-v1"})
        assert r.status == 202
        await asyncio.sleep(0.05)
        r = await c.post("/app/v1/threads/main/messages", headers=H, json={"text": "x", "surface": "voice-assistant", "locked": "yes"})
        assert r.status == 422
        ev = await (await c.get("/app/v1/threads/main/events?limit=10", headers=H)).json()
        m = [e for e in ev["events"] if e["kind"] == "message" and e["data"].get("client_id") == "c-v1"][0]["data"]
        assert m["surface"] == "voice-assistant" and m["locked"] is True
    with_client(go)
    assert "voice-assistant" in seen["where"] and "phone LOCKED" in seen["where"] and "Pixel 11 Pro XL (id 1)" in seen["where"]


def test_assistant_tts_profile_george_then_kokoro_fallback(monkeypatch):
    fresh()
    calls = []

    def el(text, voice_id=None, model=None):
        calls.append(("el", voice_id, model))
        if os.environ.get("_EL_FAIL"):
            raise RuntimeError("quota")
        return np.zeros(2400, dtype=np.float32), 24000

    class K:
        def create(self, text, voice, speed, lang):
            calls.append(("kokoro", voice))
            return np.zeros(2400, dtype=np.float32), 24000
    monkeypatch.setattr(voice, "_elevenlabs_synth", el)
    monkeypatch.setattr(voice, "_kokoro", lambda: K())
    monkeypatch.setattr(voice.config, "VOICE_ENABLED", True, raising=False)

    async def go(c, _b):
        r = await c.post("/app/v1/tts", headers=H, json={"text": "Your timer is set.", "profile": "assistant"})
        assert r.status == 200 and r.headers["X-Aetheris-Voice-Provider"] == "elevenlabs" and r.headers["X-Aetheris-Voice-Fallback"] == "0"
        os.environ["_EL_FAIL"] = "1"
        r = await c.post("/app/v1/tts", headers=H, json={"text": "Your timer is set.", "profile": "assistant"})
        del os.environ["_EL_FAIL"]
        assert r.status == 200 and r.headers["X-Aetheris-Voice-Provider"] == "kokoro" and r.headers["X-Aetheris-Voice-Fallback"] == "1"
        assert (await c.post("/app/v1/tts", headers=H, json={"text": "hi", "profile": "radio"})).status == 422
    with_client(go)
    assert ("el", "JBFqnCBsd6RMkjVDRZzb", "eleven_flash_v2_5") in calls and ("kokoro", "bm_george") in calls
    # The voice is a runtime setting, not a rebuild.
    voice.set_setting("assistant.voice_id", "otherVoiceId123")
    assert voice._profile("assistant", "voice_id") == "otherVoiceId123"
    voice.set_setting("assistant.voice_id", None)


def test_assistant_stt_profile(monkeypatch):
    fresh()
    monkeypatch.setattr(voice, "_decode16k", lambda path: np.zeros(32000, dtype=np.float32))
    monkeypatch.setattr(voice, "STT_API", {**voice.STT_API, "elevenlabs": lambda wav: "set a timer"})
    monkeypatch.setattr(voice, "_wav16k", lambda s: b"wav")

    async def go(c, _b):
        r = await c.post("/app/v1/stt?profile=assistant", headers={**H, "Content-Type": "audio/ogg"}, data=b"OggS" + b"\0" * 200)
        d = await r.json()
        assert r.status == 200 and d == {"text": "set a timer", "seconds": 2.0, "provider": "elevenlabs", "fallback": False}
        assert (await c.post("/app/v1/stt?profile=radio", headers={**H, "Content-Type": "audio/ogg"}, data=b"OggS" + b"\0" * 200)).status == 422
    with_client(go)


def test_device_tool_phone_and_voice_actions():
    assert brain._g_device({"action": "phone", "device": "Pixel", "command": "timer", "data": '{"seconds":600}'}) == (
        "device_phone", {"device": "Pixel", "command": "timer", "data": '{"seconds":600}', "reason": ""})
    for bad in ({"action": "phone", "device": "Pixel", "command": "selfdestruct"},
                {"action": "voice", "device": "Pixel", "command": "dance"},
                {"action": "voice", "device": "Pixel", "command": "open_thread", "target": ""}):
        try:
            brain._g_device(bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    assert devices.channel_args("phone", {"command": "text", "data": '{"contact":"Sam","body":"running late"}'}) == {
        "action": "text", "contact": "Sam", "body": "running late"}
    assert devices.channel_args("voice", {"command": "open_thread", "target": "project:lapboard"}) == {
        "action": "open_thread", "thread": "project:lapboard"}


def test_phone_actions_need_the_phone_grant_voice_needs_chat():
    dhub.conns.clear()
    c = dhub.connect(1, "Pixel 11 Pro XL", "android", ["chat", "status", "notify"], ["phone", "voice", "notify"])
    assert c.actions == ["notify", "voice"]          # phone actions wait for the owner's "phone" grant
    dhub.disconnect(c)
    c = dhub.connect(1, "Pixel 11 Pro XL", "android", ["chat", "status", "notify", "phone"], ["phone", "voice"])
    assert c.actions == ["phone", "voice"]
    assert "phones with the voice assistant" in devices.context_line()
    dhub.disconnect(c)
