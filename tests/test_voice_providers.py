"""Offline tests for the selectable voice providers (ElevenLabs TTS, Deepgram/OpenAI/ElevenLabs/local STT), runtime
overrides, Wispr Flow-style cleanup, the memory tool's voice/speak actions and the API token header."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import numpy as np  # noqa: E402

from aetheris import brain as brain_mod  # noqa: E402
from aetheris import config, db, voice  # noqa: E402


def reset():
    db.kv_set(voice.OVERRIDES_KV, {})
    for k in voice.KEY_ENV.values():
        os.environ.pop(k, None)


def test_defaults_are_local():
    reset()
    assert voice.tts_provider() == "kokoro" and voice.stt_provider() == "faster-whisper"
    assert voice.setting("elevenlabs.voice_id") and voice.setting("deepgram.model") == "nova-3"
    assert "TTS kokoro" in voice.status() and "STT faster-whisper" in voice.status()


def test_runtime_overrides_validate_and_reset():
    reset()
    voice.set_setting("tts_provider", "ElevenLabs")
    assert voice.tts_provider() == "elevenlabs"
    assert "NO ELEVENLABS_API_KEY" in voice.status()
    voice.set_setting("stt_cleanup", "true")
    assert voice.setting("stt_cleanup") is True
    for bad in (("tts_provider", "polly"), ("nope", "1"), ("stt_provider", "wispr")):
        try:
            voice.set_setting(*bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    voice.set_setting("tts_provider", "")
    assert voice.tts_provider() == "kokoro"
    reset()


def test_elevenlabs_synth_parses_pcm(monkeypatch):
    reset()
    os.environ["ELEVENLABS_API_KEY"] = "k"
    voice.set_setting("tts_provider", "elevenlabs")
    seen = {}

    def fake_http(url, data, headers, timeout=60):
        seen.update(url=url, body=json.loads(data), headers=headers)
        return np.array([0, 16384, -16384], dtype="<i2").tobytes()
    monkeypatch.setattr(voice, "_http", fake_http)
    samples, sr = voice.synth("Hello there.")
    assert sr == 24000 and list(np.round(samples, 2)) == [0.0, 0.5, -0.5]
    assert "/text-to-speech/" in seen["url"] and "pcm_24000" in seen["url"]
    assert seen["headers"]["xi-api-key"] == "k" and seen["body"]["text"] == "Hello there."
    reset()


def test_api_tts_falls_back_to_kokoro(monkeypatch):
    reset()
    voice.set_setting("tts_provider", "elevenlabs")  # no key -> error -> fallback
    monkeypatch.setattr(voice, "_kokoro_synth", lambda t: (np.zeros(10, dtype=np.float32), 24000))
    assert voice.synth("hi")[1] == 24000
    voice.set_setting("fallback_local", "false")
    try:
        voice.synth("hi")
        raise AssertionError("should raise without fallback")
    except RuntimeError:
        pass
    reset()


def test_deepgram_and_openai_stt(monkeypatch):
    reset()
    os.environ["DEEPGRAM_API_KEY"] = "dg"
    os.environ["OPENAI_API_KEY"] = "oa"
    calls = []

    def fake_http(url, data, headers, timeout=60):
        calls.append((url, headers, data))
        if "deepgram" in url:
            return json.dumps({"results": {"channels": [{"alternatives": [{"transcript": " deploy it "}]}]}}).encode()
        return json.dumps({"text": "ship it"}).encode()
    monkeypatch.setattr(voice, "_http", fake_http)
    pcm = np.zeros(1600, dtype=np.float32)
    voice.set_setting("stt_provider", "deepgram")
    assert voice.transcribe(pcm) == "deploy it"
    assert calls[-1][1]["Authorization"] == "Token dg" and "model=nova-3" in calls[-1][0]
    assert calls[-1][2][:4] == b"RIFF"
    voice.set_setting("stt_provider", "openai")
    assert voice.transcribe(pcm) == "ship it"
    url, h, body = calls[-1]
    assert url.endswith("/audio/transcriptions") and h["Authorization"] == "Bearer oa"
    assert b'name="model"' in body and b"gpt-4o-mini-transcribe" in body and b"RIFF" in body
    reset()


def test_elevenlabs_stt(monkeypatch):
    reset()
    assert voice.stt_provider() == "faster-whisper"   # default unchanged
    assert voice.setting("elevenlabs.stt_model") == "scribe_v1"
    os.environ["ELEVENLABS_API_KEY"] = "el"
    calls = []

    def fake_http(url, data, headers, timeout=60):
        calls.append((url, headers, data))
        return json.dumps({"language_code": "en", "text": " roll it back "}).encode()
    monkeypatch.setattr(voice, "_http", fake_http)
    voice.set_setting("stt_provider", "ElevenLabs")
    assert "STT elevenlabs (key set) [scribe_v1]" in voice.status()
    assert voice.transcribe(np.zeros(1600, dtype=np.float32)) == "roll it back"
    url, h, body = calls[-1]
    assert url == "https://api.elevenlabs.io/v1/speech-to-text" and h["xi-api-key"] == "el"
    assert h["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="model_id"\r\n\r\nscribe_v1' in body and b'name="file"' in body and b"RIFF" in body
    assert b'name="language_code"\r\n\r\nen' in body
    assert brain_mod._g_memory({"action": "voice", "text": "stt_provider=elevenlabs"}) == \
        ("voice_set", {"key": "stt_provider", "value": "elevenlabs"})
    reset()


def test_http_error_keeps_provider_detail(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    def boom(req, timeout=60):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {},
                                     io.BytesIO(b'{"detail":{"status":"quota_exceeded"}}'))
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    try:
        voice._http("https://api.example.test/v1/x?k=secret", b"", {})
        raise AssertionError("should raise")
    except RuntimeError as e:
        assert "HTTP 401" in str(e) and "quota_exceeded" in str(e) and "secret" not in str(e)


def test_elevenlabs_stt_falls_back_without_key(monkeypatch):
    reset()
    voice.set_setting("stt_provider", "elevenlabs")
    assert "NO ELEVENLABS_API_KEY" in voice.status()
    monkeypatch.setattr(voice, "_local_stt", lambda s: "local words")
    assert voice.transcribe(np.zeros(10, dtype=np.float32)) == "local words"
    reset()


def test_api_stt_falls_back_to_local(monkeypatch):
    reset()
    voice.set_setting("stt_provider", "deepgram")  # no key
    monkeypatch.setattr(voice, "_local_stt", lambda s: "local words")
    assert voice.transcribe(np.zeros(10, dtype=np.float32)) == "local words"
    reset()


def test_cleanup_off_by_default_and_safe(monkeypatch):
    reset()
    text = "um so like deploy the uh thing at three no four"
    assert asyncio.run(voice.cleanup(text)) == text   # off
    voice.set_setting("stt_cleanup", "true")
    from aetheris import llm

    async def fake_quick(prompt, system="", max_tokens=2000, model=None, subscription=True):
        assert "<dictation>" in prompt and "filler" in system
        return "Deploy the thing at four."
    monkeypatch.setattr(llm, "quick", fake_quick)
    assert asyncio.run(voice.cleanup(text)) == "Deploy the thing at four."
    assert asyncio.run(voice.cleanup("yes")) == "yes"   # too short to bother

    async def boom(*a, **k):
        raise RuntimeError("budget")
    monkeypatch.setattr(llm, "quick", boom)
    assert asyncio.run(voice.cleanup(text)) == text
    reset()


def test_memory_tool_voice_actions_without_new_tools():
    reset()
    names = [t["name"] for t in brain_mod.TOOLS]
    assert len(names) <= 20 and "voice" not in names and "speak" not in names
    mem = next(t for t in brain_mod.TOOLS if t["name"] == "memory")
    assert {"voice", "speak"} <= set(mem["input_schema"]["properties"]["action"]["enum"])
    assert brain_mod._g_memory({"action": "voice", "text": None}) == ("voice_status", {})
    assert brain_mod._g_memory({"action": "voice", "text": "stt_provider = deepgram"}) == \
        ("voice_set", {"key": "stt_provider", "value": "deepgram"})
    assert brain_mod._g_memory({"action": "speak", "text": "hi"}) == ("voice_speak", {"text": "hi"})
    B = brain_mod.brain
    out = asyncio.run(B._tool("memory", {"action": "voice", "text": "tts_provider=elevenlabs"}, "t"))
    assert "TTS elevenlabs" in out
    assert "TTS kokoro" in asyncio.run(B._tool("memory", {"action": "voice", "text": "tts_provider="}, "t"))
    n_strict, _ = brain_mod.tool_limits()
    assert n_strict <= 20
    reset()


def test_api_token_accepts_any_x_name_token_header():
    from aetheris import api
    old = config.API_TOKEN
    config.API_TOKEN = "secret"
    try:
        assert api.token_ok({"X-Aetheris-Token": "secret"})
        assert api.token_ok({"X-Oldname-Token": "secret"})   # workers started before a rename
        assert not api.token_ok({"X-Aetheris-Token": "nope"})
        assert not api.token_ok({"Authorization": "secret"})
    finally:
        config.API_TOKEN = old


def test_branding_applied_once_per_change(tmp_path):
    from aetheris import bot as bot_mod
    img = tmp_path / "logo.png"
    img.write_bytes(b"\x89PNG fake one")
    calls = []

    class U:
        name = "OldName"

        async def edit(self, **kw):
            calls.append(("user", sorted(kw)))

    class Me:
        nick = None

        async def edit(self, **kw):
            calls.append(("nick", kw))

    class G:
        me = Me()

        async def edit(self, **kw):
            calls.append(("guild", sorted(kw)))

    fake = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    fake._connection = type("C", (), {"user": U()})()
    db.kv_set("branding_avatar", None)
    db.kv_set("branding_server_icon", None)
    old = config.C.get("branding")
    config.C["branding"] = {"username": "Aetheris", "nickname": None, "avatar": str(img), "server_icon": str(img)}
    try:
        done = asyncio.run(bot_mod.AetherisBot.apply_branding(fake, G()))
        assert done == ["username Aetheris", "avatar", "server_icon"]
        assert ("user", ["username"]) in calls and ("user", ["avatar"]) in calls and ("guild", ["icon", "reason"]) in calls
        calls.clear()
        type(fake.user).name = "Aetheris"
        assert asyncio.run(bot_mod.AetherisBot.apply_branding(fake, G())) == [] and not calls  # unchanged: no calls
        img.write_bytes(b"\x89PNG fake two")
        assert asyncio.run(bot_mod.AetherisBot.apply_branding(fake, G())) == ["avatar", "server_icon"]
    finally:
        config.C["branding"] = old
