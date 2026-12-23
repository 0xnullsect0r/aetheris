"""Speech in and out, with selectable providers.

TTS: kokoro (default; free, local Kokoro-82M ONNX) | elevenlabs (API, ELEVENLABS_API_KEY).
STT: faster-whisper (default; free, local) | deepgram (API, DEEPGRAM_API_KEY) | openai (API, OPENAI_API_KEY) |
     elevenlabs (API, Scribe, ELEVENLABS_API_KEY).
Optional dictation cleanup (voice.stt_cleanup): a small-model pass that tidies a transcript the way dictation apps
such as Wispr Flow do (filler words, self-corrections, punctuation) without changing its meaning.
Settings come from config.yaml `voice.*`; the brain can override them at runtime (kv `voice_settings`, see
set_setting). API providers fall back to the local engine on errors when voice.fallback_local is on.
Local engines run on CPU in a thread.
"""
import asyncio
import logging
import os
import re

import numpy as np
import time
import tempfile
import urllib.request
from functools import lru_cache
from pathlib import Path

import discord

from . import config, db

log = logging.getLogger("aetheris.voice")

KOKORO_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
KOKORO_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")

TTS_PROVIDERS = ("kokoro", "elevenlabs")
STT_PROVIDERS = ("faster-whisper", "deepgram", "openai", "elevenlabs")
KEY_ENV = {"elevenlabs": "ELEVENLABS_API_KEY", "deepgram": "DEEPGRAM_API_KEY", "openai": "OPENAI_API_KEY"}
# runtime-settable keys -> allowed values (None = free text)
SETTABLE = {"tts_provider": TTS_PROVIDERS, "stt_provider": STT_PROVIDERS, "stt_cleanup": ("true", "false"),
            "tts_voice": None, "stt_model": None, "elevenlabs.voice_id": None, "elevenlabs.model": None,
            "elevenlabs.stt_model": None,
            "deepgram.model": None, "openai.model": None, "language": None, "fallback_local": ("true", "false"),
            # The phone's voice assistant (profile "assistant"): its own voice, so Discord voice is left alone.
            "assistant.tts_provider": TTS_PROVIDERS, "assistant.voice_id": None, "assistant.model": None,
            "assistant.kokoro_voice": None, "assistant.stt_provider": STT_PROVIDERS,
            "assistant.local_stt_model": None, "assistant.pronounce": None, "assistant.kokoro_pronounce": None,
            "assistant.speed": None}
FLOAT_KEYS = {"assistant.speed": (0.5, 2.0)}      # accepted range; each engine clamps further (see assistant_speed)
# The voice assistant's defaults: ElevenLabs "George" (warm British), Flash for low latency; Kokoro bm_george as the
# fallback so a fallback doesn't sound like a different person; Scribe for speech to text. All runtime-settable.
# local_stt_model: the assistant's on-VM recogniser (the fallback, or the provider). base.en: 1.4 s for a 3.7 s clip on
# the VM's 4 vCPUs against small.en's 4.7 s, with the same words. pronounce / kokoro_pronounce: "Word=spoken form"
# pairs (";"-separated) applied before ElevenLabs / Kokoro speak; the owner says the name "uh-THEER-iss", which
# espeak (Kokoro's phonemizer) only gets from "Utheeris" (ʌθˈiəɹɪs; "Aetheris" itself reads EE-ther-iss).
ASSISTANT = {"tts_provider": "elevenlabs", "voice_id": "JBFqnCBsd6RMkjVDRZzb", "model": "eleven_flash_v2_5",
             "kokoro_voice": "bm_george", "stt_provider": "elevenlabs", "local_stt_model": "base.en",
             "pronounce": "Aetheris=uh-THEER-iss", "kokoro_pronounce": "Aetheris=Utheeris",
             # speaking rate: ElevenLabs voice_settings.speed (it accepts 0.7-1.2) and Kokoro's speed (0.7-1.5)
             "speed": 1.12}
SPEED_RANGE = {"elevenlabs": (0.7, 1.2), "kokoro": (0.7, 1.5)}
# A provider that refused us (bad key, quota, account disabled) is skipped for this long, so each voice turn doesn't
# first wait for a call that will fail again.
DOWN_S = 600
EMPTY_RETRY_PEAK = 0.05   # a clip this loud has speech in it
_down: dict[str, float] = {}
PROFILES = ("assistant",)
OVERRIDES_KV = "voice_settings"


def _overrides() -> dict:
    try:
        return db.kv_get(OVERRIDES_KV, {}) or {}
    except Exception:
        return {}


def setting(key: str, default=None):
    """voice.<key> from the runtime overrides, else config.yaml, else default (dotted keys for nested ones)."""
    o = _overrides()
    if key in o:
        return o[key]
    v = config.get("voice." + key)
    return default if v is None else v


def set_setting(key: str, value: str | None) -> str:
    """Runtime override of one voice setting (value None/'' = back to config.yaml)."""
    if key not in SETTABLE:
        raise ValueError(f"unknown voice setting {key!r}; one of {', '.join(SETTABLE)}")
    o = _overrides()
    if value in (None, ""):
        o.pop(key, None)
    else:
        allowed = SETTABLE[key]
        v = str(value).strip()
        if key in FLOAT_KEYS:
            lo, hi = FLOAT_KEYS[key]
            try:
                f = float(v)
            except ValueError:
                raise ValueError(f"{key} must be a number ({lo}-{hi})") from None
            if not lo <= f <= hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            o[key] = f
            db.kv_set(OVERRIDES_KV, o)
            return status()
        if allowed and v.lower() not in allowed:
            raise ValueError(f"{key} must be one of {'|'.join(allowed)}")
        o[key] = (v.lower() == "true") if allowed == ("true", "false") else (v.lower() if allowed else v)
    db.kv_set(OVERRIDES_KV, o)
    if key in ("stt_model", "assistant.local_stt_model"):
        _whisper.cache_clear()
    return status()


def tts_provider() -> str:
    p = str(setting("tts_provider", "kokoro")).lower()
    return p if p in TTS_PROVIDERS else "kokoro"


def stt_provider() -> str:
    p = str(setting("stt_provider", "faster-whisper")).lower()
    return p if p in STT_PROVIDERS else "faster-whisper"


def _key(provider: str) -> str:
    return os.environ.get(KEY_ENV.get(provider, ""), "")


def status() -> str:
    def prov(p):
        return p + ("" if p not in KEY_ENV else (" (key set)" if _key(p) else f" (NO {KEY_ENV[p]})"))
    tts_detail = (setting("elevenlabs.voice_id") if tts_provider() == "elevenlabs" else setting("tts_voice"))
    stt_detail = {"faster-whisper": setting("stt_model"), "deepgram": setting("deepgram.model"),
                  "openai": setting("openai.model"), "elevenlabs": setting("elevenlabs.stt_model")}[stt_provider()]
    return (f"voice {'on' if config.VOICE_ENABLED else 'off'}; TTS {prov(tts_provider())} [{tts_detail}]; "
            f"STT {prov(stt_provider())} [{stt_detail}]; dictation cleanup "
            f"{'on' if setting('stt_cleanup') else 'off'}; local fallback {'on' if setting('fallback_local', True) else 'off'}"
            + (f"; overrides {_overrides()}" if _overrides() else ""))


def _http(url: str, data: bytes, headers: dict, timeout: float = 60) -> bytes:
    import urllib.error
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:  # keep the provider's reason (quota, bad key, blocked account) in the log
        detail = e.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {detail}") from e


def ensure_models() -> None:
    config.MODELS.mkdir(parents=True, exist_ok=True)
    for f in KOKORO_FILES:
        p = config.MODELS / f
        if not p.exists() or p.stat().st_size < 1000:
            log.info("downloading %s", f)
            tmp = p.with_suffix(".part")
            urllib.request.urlretrieve(KOKORO_URL + f, tmp)
            tmp.rename(p)


@lru_cache(maxsize=1)
def _kokoro():
    from kokoro_onnx import Kokoro
    ensure_models()
    return Kokoro(str(config.MODELS / KOKORO_FILES[0]), str(config.MODELS / KOKORO_FILES[1]))


@lru_cache(maxsize=2)
def _whisper(name: str | None = None):
    from faster_whisper import WhisperModel
    return WhisperModel(name or setting("stt_model", config.STT_MODEL), device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4,
                        download_root=str(config.MODELS / "whisper"))


def speakable(text: str) -> str:
    t = re.sub(r"(?m)^-#\s.*$", "", text)  # Discord subtext (reply divider, meta lines) is never read aloud
    t = re.sub(r"<t:-?\d+(?::[tTdDfFR])?>", "", t)
    t = re.sub(r"[─━—⸻·•]{2,}", " ", t)
    t = re.sub(r"```.*?```", " (code omitted) ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"<[#@]!?&?\d+>", "", t)
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"[*_#>|]+", "", t)
    return " ".join(t.split())[:1500]


def _kokoro_synth(text: str):
    return _kokoro().create(text, voice=setting("tts_voice", config.TTS_VOICE), speed=1.0, lang="en-gb")


def assistant_speed(engine: str) -> float:
    """The assistant's speaking rate for one engine, clamped to what that engine accepts."""
    try:
        f = float(_profile("assistant", "speed"))
    except (TypeError, ValueError):
        f = ASSISTANT["speed"]
    lo, hi = SPEED_RANGE[engine]
    return max(lo, min(hi, f))


def _elevenlabs_synth(text: str, voice_id: str | None = None, model: str | None = None, speed: float | None = None):
    """ElevenLabs TTS as raw 24 kHz 16-bit mono PCM -> (float32 samples, 24000). voice_id/model: a profile's
    (default: voice.elevenlabs.*)."""
    import json

    import numpy as np
    key = _key("elevenlabs")
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    vid = voice_id or setting("elevenlabs.voice_id")
    body = {"text": text, "model_id": model or setting("elevenlabs.model")}
    vs = {k: v for k, v in (setting("elevenlabs.voice_settings") or {}).items() if v is not None}
    if speed is not None:
        vs["speed"] = speed
        body["voice_settings"] = vs
    raw = _http(f"https://api.elevenlabs.io/v1/text-to-speech/{vid}?output_format=pcm_24000",
                json.dumps(body).encode(), {"xi-api-key": key, "Content-Type": "application/json",
                                            "Accept": "audio/pcm"})
    return np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0, 24000


def _profile(profile: str | None, key: str):
    return setting(f"{profile}.{key}", ASSISTANT[key]) if profile == "assistant" else None


def pronounce(text: str, pairs: str | None) -> str:
    """Apply "Word=spoken form;Other=…" to text before it is spoken (whole words, any case); the text shown stays."""
    for pair in (pairs or "").split(";"):
        word, _, said = pair.partition("=")
        if word.strip() and said.strip():
            text = re.sub(rf"\b{re.escape(word.strip())}\b", said.strip(), text, flags=re.I)
    return text


def _refused(e: BaseException) -> bool:
    """An answer that won't change on a retry: auth, payment, quota, a disabled account."""
    m = str(e)
    return any(f"HTTP {c} " in m for c in (401, 402, 403, 429)) or "detected_unusual_activity" in m or "quota" in m.lower()


def _is_down(provider: str) -> bool:
    return _down.get(provider, 0) > time.time()


def _mark(provider: str, e: BaseException) -> None:
    if _refused(e):
        _down[provider] = time.time() + DOWN_S
        log.warning("%s refused the request; skipping it for %d s", provider, DOWN_S)


def synth_profile(text: str, profile: str | None = None):
    """Like synth, for a voice profile. -> (samples, sample rate, the provider that answered). profile None = the
    general voice (as synth); "assistant" = the phone assistant's voice and fallback."""
    if profile is None:
        p = tts_provider()
        if p == "elevenlabs":
            try:
                return (*_elevenlabs_synth(text), "elevenlabs")
            except Exception:
                if not setting("fallback_local", True):
                    raise
                log.exception("elevenlabs tts failed; falling back to kokoro")
        return (*_kokoro_synth(text), "kokoro")
    if _profile(profile, "tts_provider") == "elevenlabs" and not _is_down("elevenlabs"):
        try:
            return (*_elevenlabs_synth(pronounce(text, _profile(profile, "pronounce")), voice_id=_profile(profile, "voice_id"),
                                       model=_profile(profile, "model"), speed=assistant_speed("elevenlabs")),
                    "elevenlabs")
        except Exception as e:
            if not setting("fallback_local", True):
                raise
            _mark("elevenlabs", e)
            log.exception("assistant elevenlabs tts failed; falling back to kokoro")
    return (*_kokoro().create(pronounce(text, _profile(profile, "kokoro_pronounce")), voice=_profile(profile, "kokoro_voice"),
                              speed=assistant_speed("kokoro"), lang="en-gb"), "kokoro")


def synth(text: str):
    """Text -> (float32 mono samples, sample rate) with the configured TTS provider."""
    if tts_provider() == "elevenlabs":
        try:
            return _elevenlabs_synth(text)
        except Exception:
            if not setting("fallback_local", True):
                raise
            log.exception("elevenlabs tts failed; falling back to kokoro")
    return _kokoro_synth(text)


def _tts_file(text: str, fmt: str) -> str:
    import soundfile as sf
    samples, sr = synth(speakable(text))
    suffix = ".ogg" if fmt == "ogg" else ".wav"
    path = tempfile.mktemp(prefix="aetheris-tts-", suffix=suffix, dir=str(config.WORK))
    if fmt == "ogg":
        sf.write(path, samples, sr, format="OGG", subtype="OPUS")
    else:
        sf.write(path, samples, sr)
    return path


async def tts(text: str, fmt: str = "ogg") -> str:
    return await asyncio.to_thread(_tts_file, text, fmt)


def _tts_file_profile(text: str, fmt: str, profile: str | None) -> tuple[str, str]:
    import soundfile as sf
    samples, sr, used = synth_profile(speakable(text), profile)
    path = tempfile.mktemp(prefix="aetheris-tts-", suffix=".ogg" if fmt == "ogg" else ".wav", dir=str(config.WORK))
    if fmt == "ogg":
        sf.write(path, samples, sr, format="OGG", subtype="OPUS")
    else:
        sf.write(path, samples, sr)
    return path, used


async def tts_profile(text: str, fmt: str = "ogg", profile: str | None = None) -> tuple[str, str]:
    """-> (audio file path, the provider that answered)."""
    return await asyncio.to_thread(_tts_file_profile, text, fmt, profile)


def _decode16k(path: str):
    """Decode any audio file to 16 kHz mono float32 with ffmpeg (avoids PyAV version issues)."""
    import subprocess

    import numpy as np
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "f32le", "-ac", "1",
                          "-ar", "16000", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def _local_stt(samples, model: str | None = None) -> str:
    segs, _info = _whisper(model).transcribe(samples, beam_size=1, vad_filter=True, language=setting("language", "en"))
    return " ".join(s.text.strip() for s in segs).strip()


def _wav16k(samples) -> bytes:
    import io

    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, samples, 16000, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _deepgram_stt(wav: bytes) -> str:
    import json
    import urllib.parse
    key = _key("deepgram")
    if not key:
        raise RuntimeError("DEEPGRAM_API_KEY is not set")
    q = urllib.parse.urlencode({"model": setting("deepgram.model"), "smart_format": "true",
                                "language": setting("language", "en")})
    out = json.loads(_http("https://api.deepgram.com/v1/listen?" + q, wav,
                           {"Authorization": "Token " + key, "Content-Type": "audio/wav"}))
    alts = (((out.get("results") or {}).get("channels") or [{}])[0].get("alternatives") or [{}])
    return (alts[0].get("transcript") or "").strip()


def _multipart(fields: dict, wav: bytes) -> tuple[bytes, str]:
    """multipart/form-data body with text fields + the WAV as `file`; returns (body, content-type)."""
    import uuid
    b = uuid.uuid4().hex
    parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
             for k, v in fields.items() if v not in (None, "")]
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
                 'Content-Type: audio/wav\r\n\r\n'.encode() + wav + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def _openai_stt(wav: bytes) -> str:
    import json
    key = _key("openai")
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    body, ctype = _multipart({"model": setting("openai.model"), "language": setting("language", "en")}, wav)
    out = json.loads(_http("https://api.openai.com/v1/audio/transcriptions", body,
                           {"Authorization": "Bearer " + key, "Content-Type": ctype}))
    return (out.get("text") or "").strip()


def _elevenlabs_stt(wav: bytes) -> str:
    import json
    key = _key("elevenlabs")
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    body, ctype = _multipart({"model_id": setting("elevenlabs.stt_model", "scribe_v1"),
                              "language_code": setting("language", "en"), "tag_audio_events": "false"}, wav)
    out = json.loads(_http("https://api.elevenlabs.io/v1/speech-to-text", body,
                           {"xi-api-key": key, "Content-Type": ctype}))
    return (out.get("text") or "").strip()


STT_API = {"deepgram": _deepgram_stt, "openai": _openai_stt, "elevenlabs": _elevenlabs_stt}


def transcribe_profile(samples, profile: str | None = None) -> tuple[str, str]:
    """Like transcribe, for a voice profile. -> (text, the provider that answered). No profile: exactly transcribe."""
    if profile is None:
        return transcribe(samples), stt_provider()
    p = _profile(profile, "stt_provider")
    if p != "faster-whisper" and not _is_down(p):
        try:
            text = STT_API[p](_wav16k(samples))
            # A clip with clear speech that comes back empty (Scribe did, 2026-12-23 07:20, peak 0.30): ask the local
            # recogniser before the owner hears "Sorry, I didn't catch that".
            if not (text or "").strip() and len(samples) and float(np.max(np.abs(samples))) >= EMPTY_RETRY_PEAK:
                log.warning("%s stt returned nothing for a clip with speech in it; trying faster-whisper", p)
                local = _local_stt(samples, _profile(profile, "local_stt_model"))
                if local.strip():
                    return local, "faster-whisper"
            return text, p
        except Exception as e:
            if not setting("fallback_local", True):
                raise
            _mark(p, e)
            log.exception("%s stt failed; falling back to faster-whisper", p)
    return _local_stt(samples, _profile(profile, "local_stt_model")), "faster-whisper"


def warm_assistant() -> None:
    """Load the assistant's local recogniser now (2–3 s), so the first voice turn doesn't wait for it."""
    try:
        _whisper(_profile("assistant", "local_stt_model"))
    except Exception:
        log.exception("couldn't load the assistant's speech model")


def transcribe(samples) -> str:
    """16 kHz mono float32 -> text with the configured STT provider (local fallback on API errors)."""
    p = stt_provider()
    if p != "faster-whisper":
        try:
            return STT_API[p](_wav16k(samples))
        except Exception:
            if not setting("fallback_local", True):
                raise
            log.exception("%s stt failed; falling back to faster-whisper", p)
    return _local_stt(samples)


CLEANUP_SYSTEM = ("You clean up dictated speech. Return only the cleaned text: remove filler words (um, uh, like, "
                  "you know), apply the speaker's own self-corrections ('at 3, no, 4' -> 'at 4'), fix punctuation, "
                  "capitalisation and obvious mis-hearings of names. Never answer, summarise, translate or add "
                  "anything; keep the wording and meaning. If it is already clean, return it unchanged.")


async def cleanup(text: str) -> str:
    """Wispr Flow-style dictation polish with the small model (voice.stt_cleanup). Returns the input on any error."""
    if not text or not setting("stt_cleanup") or len(text.split()) < 4:
        return text
    try:
        from . import llm
        out = await llm.quick(f"{config.NAME} is the assistant's name; {config.OWNER} is the speaker.\n\n"
                              f"<dictation>{text}</dictation>", system=CLEANUP_SYSTEM, max_tokens=1000,
                              subscription=False)   # live dictation: no Claude Code start-up delay
        out = out.replace("<dictation>", "").replace("</dictation>", "").strip()
        return out if out and len(out) < len(text) * 2 + 40 else text
    except Exception:
        log.exception("dictation cleanup failed")
        return text


def _stt(path: str) -> str:
    return transcribe(_decode16k(path))


async def stt(path: str) -> str:
    return await cleanup(await asyncio.to_thread(_stt, path))


async def stt_array(samples) -> str:
    return await cleanup(await asyncio.to_thread(transcribe, samples))


async def warm() -> None:
    """Load the local engines that are in use (or are the fallback for an API provider)."""
    try:
        if tts_provider() == "kokoro" or setting("fallback_local", True):
            await asyncio.to_thread(_kokoro)
        if stt_provider() == "faster-whisper" or setting("fallback_local", True):
            await asyncio.to_thread(_whisper)
        log.info("voice models ready")
    except Exception:
        log.exception("voice warmup failed")


# ---------- streaming speech for the voice channel ----------
# Kokoro runs at roughly real time on the VM's CPU, so synthesising a whole reply before playing it made the listener
# wait as long as the reply lasts. Instead we split into sentences, synthesise them one by one in a thread and
# feed a live AudioSource: playback starts as soon as the first (short) chunk is ready.
SPOKEN_MAX = int(os.environ.get("AETHERIS_SPOKEN_MAX_CHARS", "700"))
FRAME = 3840  # 20 ms of 48 kHz stereo s16le
TIMINGS: list[dict] = []  # recent per-utterance stage timings (seconds)


def _split_long(p: str, lim: int) -> tuple[str, str]:
    cut = p.rfind(", ", 0, lim)
    if cut < lim // 3:
        cut = p.rfind(" ", 0, lim)
    if cut < lim // 3:
        cut = lim
    return p[:cut + 1].strip(), p[cut + 1:].strip()


def sentence_chunks(text: str, max_chars: int = SPOKEN_MAX, first_max: int = 80, max_len: int = 240) -> list[str]:
    """Speakable text -> chunks for streaming. The first chunk is short so audio starts fast; later chunks grow
    (each is synthesised while the previous one plays). The total is capped at max_chars on a sentence boundary,
    with a pointer to the chat."""
    sentences = [p.strip() for p in re.split(r"(?<=[.!?;:])\s+", speakable(text)) if p.strip()]
    target = lambda i: min(max_len, first_max * 2 ** i)  # noqa: E731  80, 160, 240, 240...
    out: list[str] = []
    total, cut_short = 0, False
    for sent in sentences:
        room = max_chars - total
        if len(sent) > room:
            if room < 60:
                cut_short = True
                break
            sent, cut_short = _split_long(sent, room)[0], True
        total += len(sent)
        while sent:
            if len(out) >= 2 and len(out[-1]) + 1 + len(sent) <= target(len(out) - 1):
                out[-1] += " " + sent  # merge short sentences: fewer, more efficient inferences
                break
            if len(sent) <= target(len(out)):
                out.append(sent)
                break
            head, sent = _split_long(sent, target(len(out)))
            out.append(head)
        if cut_short:
            break
    if cut_short:
        out.append("The rest is in the chat.")
    return out


def _to_pcm48(samples, sr: int) -> bytes:
    import numpy as np
    s = np.asarray(samples, dtype=np.float32)
    if sr != 48000 and len(s):
        n = int(len(s) * 48000 / sr)
        s = np.interp(np.linspace(0, len(s) - 1, n), np.arange(len(s)), s).astype(np.float32)
    i16 = (np.clip(s, -1, 1) * 32767).astype(np.int16)
    return np.repeat(i16, 2).tobytes()  # mono -> interleaved stereo


def synth_pcm48(chunk: str) -> bytes:
    samples, sr = synth(chunk)
    return _to_pcm48(samples, sr)


class StreamSource(discord.AudioSource):
    """discord.AudioSource fed PCM as it is synthesised. Plays silence while waiting for the next chunk and
    ends once finish() was called and the buffer is drained."""

    def __init__(self):
        import threading
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.done = False
        self.first_read: float | None = None
        self.first_audio: float | None = None

    def feed(self, pcm: bytes):
        with self.lock:
            self.buf.extend(pcm)

    def finish(self):
        self.done = True

    def abort(self):
        """Stop now: drop queued audio so read() ends playback and the producer stops synthesising."""
        with self.lock:
            self.buf.clear()
        self.done = True

    def read(self) -> bytes:
        import time as _t
        if self.first_read is None:
            self.first_read = _t.time()
        with self.lock:
            if len(self.buf) >= FRAME:
                if self.first_audio is None:
                    self.first_audio = _t.time()
                out = bytes(self.buf[:FRAME])
                del self.buf[:FRAME]
                return out
            if self.done:
                if self.buf:
                    out = bytes(self.buf).ljust(FRAME, b"\x00")
                    self.buf.clear()
                    return out
                return b""
        return b"\x00" * FRAME

    def is_opus(self) -> bool:
        return False

    def cleanup(self):
        self.done = True


def should_auto_leave(member_is_bot: bool, left_bot_channel: bool, is_owner: bool, humans_remaining: int) -> bool:
    """Leave voice when a human leaves/moves out of the bot's channel and it was the owner, or nobody human is left."""
    if member_is_bot or not left_bot_channel:
        return False
    return is_owner or humans_remaining == 0
