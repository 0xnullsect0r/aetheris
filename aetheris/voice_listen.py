"""Live listening in the Discord voice channel.

discord-ext-voice-recv predates Discord's DAVE end-to-end encryption, so we patch its Opus decoder to
DAVE-decrypt each frame with discord.py's own DaveSession before decoding. Speech is segmented per user with
a simple energy VAD (end of utterance = 0.9 s of quiet), then handed to whisper.
"""
import array
import logging
import threading
import time

import davey
from discord.ext import voice_recv
from discord.ext.voice_recv import opus as vr_opus

log = logging.getLogger("aetheris.listen")

_orig_decode = vr_opus.PacketDecoder._decode_packet
SILENCE_PCM = b"\x00" * 3840  # 20 ms of 48 kHz stereo s16
DAVE_MAGIC = b"\xfa\xfa"
stats = {"dave_ok": 0, "dave_fail": 0, "plain": 0, "opus_err": 0}
_last_log = [0.0]


def _dave_decode(self, packet):
    if packet and getattr(packet, "decrypted_data", None):
        data = bytes(packet.decrypted_data)
        if data.endswith(DAVE_MAGIC):
            try:
                vc = self.sink.voice_client
                sess = getattr(getattr(vc, "_connection", None), "dave_session", None)
                uid = self._cached_id or vc._get_id_from_ssrc(self.ssrc)
                if sess is None or uid is None:
                    raise RuntimeError(f"no session/uid (sess={sess is not None}, uid={uid})")
                packet.decrypted_data = sess.decrypt(uid, davey.MediaType.audio, data)
                stats["dave_ok"] += 1
            except Exception as e:
                stats["dave_fail"] += 1
                if stats["dave_fail"] < 5 or stats["dave_fail"] % 200 == 0:
                    try:
                        info = f"users={sess.get_user_ids()} status={sess.status} ready={sess.ready} epoch={sess.epoch} uid={uid}"
                    except Exception as e2:
                        info = f"(no info: {e2})"
                    log.warning("dave decrypt failed: %s | %s", e, info)
                return packet, SILENCE_PCM
        else:
            stats["plain"] += 1
    try:
        return _orig_decode(self, packet)
    except Exception as e:
        stats["opus_err"] += 1
        if stats["opus_err"] < 5 or stats["opus_err"] % 200 == 0:
            d = bytes(packet.decrypted_data or b"") if packet else b""
            log.warning("opus decode failed: %s len=%s head=%s tail=%s", e, len(d), d[:6].hex(), d[-6:].hex())
        return packet, SILENCE_PCM
    finally:
        if time.time() - _last_log[0] > 30:
            _last_log[0] = time.time()
            log.info("voice rx stats %s", stats)


vr_opus.PacketDecoder._decode_packet = _dave_decode

# ---- discord.py 2.7.1 never signals transitions to the davey session ("in the future…"), so the session
# never becomes ready and no per-user decryptors exist. Signal prepare/execute ourselves.
import struct

from discord import gateway as _gw
from discord import voice_state as _vs

_orig_exec = _vs.VoiceConnectionState._execute_transition


async def _exec_transition(self, transition_id):
    version = self.dave_pending_transitions.get(transition_id, self.dave_protocol_version)
    sess = self.dave_session
    if sess is not None:
        try:
            sess.prepare_transition(transition_id, version)
        except Exception as e:
            log.debug("prepare_transition(%s) skipped: %s", transition_id, e)
    await _orig_exec(self, transition_id)
    if sess is not None:
        try:
            ok = sess.execute_transition(transition_id)
            log.info("DAVE transition %s executed=%s ready=%s", transition_id, ok, sess.ready)
        except Exception as e:
            log.warning("execute_transition(%s) failed: %s", transition_id, e)


_vs.VoiceConnectionState._execute_transition = _exec_transition

_orig_bin = _gw.DiscordVoiceWebSocket.received_binary_message


async def _bin(self, msg: bytes):
    await _orig_bin(self, msg)
    try:
        op = msg[2]
        state = self._connection
        sess = state.dave_session
        if sess is None or op not in (self.MLS_ANNOUNCE_COMMIT_TRANSITION, self.MLS_WELCOME):
            return
        tid = struct.unpack_from(">H", msg, 3)[0]
        try:
            sess.prepare_transition(tid, state.dave_protocol_version)
        except Exception as e:
            log.debug("prepare after commit/welcome %s: %s", tid, e)
        if tid == 0:
            ok = sess.execute_transition(0)
            log.info("DAVE immediate transition executed=%s ready=%s users=%s", ok, sess.ready, sess.get_user_ids())
    except Exception as e:
        log.warning("dave transition hook failed: %s", e)


_gw.DiscordVoiceWebSocket.received_binary_message = _bin


class UtteranceSink(voice_recv.AudioSink):
    """Collects 48 kHz stereo PCM per user; calls on_utterance(user_id, pcm_bytes) after a pause."""

    def __init__(self, only_user: int, on_utterance, silence_s: float = 0.9, min_s: float = 0.5):
        super().__init__()
        self.only_user = only_user
        self.on_utterance = on_utterance
        self.silence_s, self.min_s = silence_s, min_s
        self.buf = bytearray()
        self.last_voice = 0.0
        self.speaking = False
        self.lock = threading.Lock()
        self._stop = False
        threading.Thread(target=self._watch, daemon=True).start()

    def wants_opus(self) -> bool:
        return False

    def write(self, user, data: voice_recv.VoiceData):
        if user is None or user.id != self.only_user or not data.pcm:
            return
        pcm = data.pcm
        a = array.array("h", pcm)
        peak = max((abs(x) for x in a[::16]), default=0)
        with self.lock:
            if peak > 900:
                self.speaking = True
                self.last_voice = time.time()
            if self.speaking:
                self.buf.extend(pcm)

    def _watch(self):
        while not self._stop:
            time.sleep(0.15)
            with self.lock:
                if self.speaking and time.time() - self.last_voice > self.silence_s:
                    pcm = bytes(self.buf)
                    self.buf.clear()
                    self.speaking = False
                else:
                    continue
            if len(pcm) >= int(48000 * 2 * 2 * self.min_s):
                try:
                    self.on_utterance(self.only_user, pcm)
                except Exception:
                    log.exception("utterance handler failed")

    def cleanup(self):
        self._stop = True


def pcm48_stereo_to_16k_mono(pcm: bytes):
    import numpy as np
    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    mono = a.reshape(-1, 2).mean(axis=1)
    return mono[::3].copy()  # 48k -> 16k (whisper is robust to this naive decimation)
