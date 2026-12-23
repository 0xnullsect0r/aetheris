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

    def el(text, voice_id=None, model=None, speed=None):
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
    voice._down.clear()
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
    assert devices.channel_args("voice", {"command": "open_thread", "target": "project:demo"}) == {
        "action": "open_thread", "thread": "project:demo"}


def test_phone_actions_need_the_phone_grant_voice_needs_chat():
    dhub.conns.clear()
    c = dhub.connect(1, "Pixel 11 Pro XL", "android", ["chat", "status", "notify"], ["phone", "voice", "notify"])
    assert c.actions == ["notify", "voice"]          # phone actions wait for the owner's "phone" grant
    dhub.disconnect(c)
    c = dhub.connect(1, "Pixel 11 Pro XL", "android", ["chat", "status", "notify", "phone"], ["phone", "voice"])
    assert c.actions == ["phone", "voice"]
    assert "phones with the voice assistant" in devices.context_line()
    dhub.disconnect(c)


def test_the_name_is_spoken_his_way_per_provider(monkeypatch):
    fresh()
    voice._down.clear()
    said = {}
    monkeypatch.setattr(voice, "_elevenlabs_synth", lambda text, voice_id=None, model=None, speed=None: (said.__setitem__("el", text), (np.zeros(10, np.float32), 24000))[1])

    class K:
        def create(self, text, voice, speed, lang):
            said["kokoro"] = text
            return np.zeros(10, np.float32), 24000
    monkeypatch.setattr(voice, "_kokoro", lambda: K())
    voice.synth_profile("I'm Aetheris. AETHERIS works.", "assistant")
    assert said["el"] == "I'm uh-THEER-iss. uh-THEER-iss works."
    voice.set_setting("assistant.tts_provider", "kokoro")
    voice.synth_profile("I'm Aetheris.", "assistant")
    assert said["kokoro"] == "I'm Utheeris."          # espeak: ʌθˈiəɹɪs
    voice.set_setting("assistant.kokoro_pronounce", "Aetheris=Ah-theer-iss;Sam=Samuel")
    voice.synth_profile("Aetheris calls Sam, not Samantha.", "assistant")
    assert said["kokoro"] == "Ah-theer-iss calls Samuel, not Samantha."
    for k in ("assistant.tts_provider", "assistant.kokoro_pronounce"):
        voice.set_setting(k, None)
    assert voice.pronounce("Aetheris", "") == "Aetheris"


def test_a_refusing_provider_is_skipped_for_a_while(monkeypatch):
    fresh()
    voice._down.clear()
    calls = []

    def el(text, voice_id=None, model=None, speed=None):
        calls.append(text)
        raise RuntimeError('HTTP 401 from https://api.elevenlabs.io/v1/text-to-speech/x: {"detail":{"status":"detected_unusual_activity"}}')

    class K:
        def create(self, text, voice, speed, lang):
            return np.zeros(10, np.float32), 24000
    monkeypatch.setattr(voice, "_elevenlabs_synth", el)
    monkeypatch.setattr(voice, "_kokoro", lambda: K())
    assert voice.synth_profile("one", "assistant")[2] == "kokoro"
    assert voice.synth_profile("two", "assistant")[2] == "kokoro"
    assert calls == ["one"]                     # the second turn didn't wait for ElevenLabs again
    stt = []
    monkeypatch.setattr(voice, "STT_API", {**voice.STT_API, "elevenlabs": lambda wav: stt.append(1) or "x"})
    monkeypatch.setattr(voice, "_wav16k", lambda s: b"wav")
    monkeypatch.setattr(voice, "_local_stt", lambda samples, model=None: f"local {model}")
    assert voice.transcribe_profile(np.zeros(10, np.float32), "assistant") == ("local base.en", "faster-whisper")
    assert stt == []                            # ElevenLabs is down for STT too
    voice._down.clear()
    assert voice.transcribe_profile(np.zeros(10, np.float32), "assistant") == ("x", "elevenlabs")
    # A plain error (a timeout) doesn't mark it down.
    monkeypatch.setattr(voice, "STT_API", {**voice.STT_API, "elevenlabs": lambda wav: (_ for _ in ()).throw(TimeoutError("slow"))})
    voice.transcribe_profile(np.zeros(10, np.float32), "assistant")
    assert not voice._is_down("elevenlabs")


def test_the_event_stream_opens_with_bytes_at_once():
    fresh()

    async def go(c, _b):
        r = await c.get("/app/v1/stream", headers=H)
        first = await asyncio.wait_for(r.content.readline(), 2)
        assert first == b": connected\n"
        r.close()
    with_client(go)


def test_assistant_speed_setting_and_clamps():
    from aetheris import db, voice
    db.kv_set(voice.OVERRIDES_KV, {})
    assert voice.assistant_speed("elevenlabs") == 1.12 and voice.assistant_speed("kokoro") == 1.12
    voice.set_setting("assistant.speed", "1.15")
    assert voice.assistant_speed("elevenlabs") == 1.15
    voice.set_setting("assistant.speed", "1.4")
    assert voice.assistant_speed("elevenlabs") == 1.2 and voice.assistant_speed("kokoro") == 1.4   # per-engine clamp
    for bad in ("fast", "3"):
        try:
            voice.set_setting("assistant.speed", bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    voice.set_setting("assistant.speed", "")                         # 'assistant.speed=' resets it
    assert voice.assistant_speed("elevenlabs") == 1.12
    sent = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"\x00\x00" * 10

    def fake_open(req, timeout=0):
        import json as _j
        sent.update(_j.loads(req.data))
        return Resp()
    import urllib.request
    real, key = urllib.request.urlopen, voice._key
    urllib.request.urlopen, voice._key = fake_open, lambda p: "k"
    try:
        voice.set_setting("assistant.speed", "1.15")
        voice.synth_profile("hello", "assistant")
    finally:
        urllib.request.urlopen, voice._key = real, key
        voice.set_setting("assistant.speed", "")
    assert sent["voice_settings"]["speed"] == 1.15


def test_every_assistant_stt_and_tts_call_is_logged(monkeypatch, caplog):
    """A voice turn that never reached the brain, or came back empty, must be visible in the journal."""
    import logging
    fresh()
    voice._down.clear()
    monkeypatch.setattr(voice, "_decode16k", lambda path: np.zeros(32000, dtype=np.float32))
    monkeypatch.setattr(voice, "STT_API", {**voice.STT_API, "elevenlabs": lambda wav: ""})
    monkeypatch.setattr(voice, "_wav16k", lambda s: b"wav")
    monkeypatch.setattr(voice, "_elevenlabs_synth", lambda text, **kw: (np.zeros(2400, np.float32), 24000))
    monkeypatch.setattr(voice.config, "VOICE_ENABLED", True, raising=False)
    caplog.set_level(logging.INFO, logger="aetheris.app")

    async def go(c, _b):
        await c.post("/app/v1/stt?profile=assistant", headers={**H, "Content-Type": "audio/wav"}, data=b"RIFF" + b"\0" * 200)
        await c.post("/app/v1/tts", headers=H, json={"text": "Okay.", "profile": "assistant"})
    with_client(go)
    assert "stt assistant: 2.0 s of audio (peak 0.000) by elevenlabs" in caplog.text and "(EMPTY)" in caplog.text
    assert "tts assistant: 5 chars by elevenlabs" in caplog.text


def test_an_empty_transcript_of_real_speech_is_retried_locally(monkeypatch):
    fresh()
    voice._down.clear()
    monkeypatch.setattr(voice, "STT_API", {**voice.STT_API, "elevenlabs": lambda wav: ""})
    monkeypatch.setattr(voice, "_wav16k", lambda s: b"wav")
    monkeypatch.setattr(voice, "_local_stt", lambda samples, model=None: "hello there testing")
    loud = (np.sin(np.arange(32000) / 5) * 0.3).astype(np.float32)
    assert voice.transcribe_profile(loud, "assistant") == ("hello there testing", "faster-whisper")
    quiet = np.zeros(32000, np.float32)                      # silence: empty is the right answer, no second try
    monkeypatch.setattr(voice, "_local_stt", lambda samples, model=None: (_ for _ in ()).throw(AssertionError("not called")))
    assert voice.transcribe_profile(quiet, "assistant") == ("", "elevenlabs")
