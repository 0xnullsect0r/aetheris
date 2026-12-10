"""Free local speech: Kokoro-82M (ONNX) for TTS, faster-whisper for STT. Both run on CPU in a thread."""
import asyncio
import logging
import os
import re
import tempfile
import urllib.request
from functools import lru_cache
from pathlib import Path

import discord

from . import config

log = logging.getLogger("jarvis.voice")

KOKORO_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
KOKORO_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")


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


@lru_cache(maxsize=1)
def _whisper():
    from faster_whisper import WhisperModel
    return WhisperModel(config.STT_MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4,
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


def _tts_file(text: str, fmt: str) -> str:
    import soundfile as sf
    samples, sr = _kokoro().create(speakable(text), voice=config.TTS_VOICE, speed=1.0, lang="en-gb")
    suffix = ".ogg" if fmt == "ogg" else ".wav"
    path = tempfile.mktemp(prefix="jarvis-tts-", suffix=suffix, dir=str(config.WORK))
    if fmt == "ogg":
        sf.write(path, samples, sr, format="OGG", subtype="OPUS")
    else:
        sf.write(path, samples, sr)
    return path


async def tts(text: str, fmt: str = "ogg") -> str:
    return await asyncio.to_thread(_tts_file, text, fmt)


def _decode16k(path: str):
    """Decode any audio file to 16 kHz mono float32 with ffmpeg (avoids PyAV version issues)."""
    import subprocess

    import numpy as np
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "f32le", "-ac", "1",
                          "-ar", "16000", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def _stt(path: str) -> str:
    segs, _info = _whisper().transcribe(_decode16k(path), beam_size=1, vad_filter=True, language="en")
    return " ".join(s.text.strip() for s in segs).strip()


async def stt(path: str) -> str:
    return await asyncio.to_thread(_stt, path)


def _stt_array(samples) -> str:
    segs, _info = _whisper().transcribe(samples, beam_size=1, vad_filter=True, language="en")
    return " ".join(s.text.strip() for s in segs).strip()


async def stt_array(samples) -> str:
    return await asyncio.to_thread(_stt_array, samples)


async def warm() -> None:
    try:
        await asyncio.to_thread(_kokoro)
        await asyncio.to_thread(_whisper)
        log.info("voice models ready")
    except Exception:
        log.exception("voice warmup failed")


# ---------- streaming speech for the voice channel ----------
# Kokoro runs at roughly real time on the VM's CPU, so synthesising a whole reply before playing it made the listener
# wait as long as the reply lasts. Instead we split into sentences, synthesise them one by one in a thread and
# feed a live AudioSource: playback starts as soon as the first (short) chunk is ready.
SPOKEN_MAX = int(os.environ.get("JARVIS_SPOKEN_MAX_CHARS", "700"))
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
    samples, sr = _kokoro().create(chunk, voice=config.TTS_VOICE, speed=1.0, lang="en-gb")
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
