"""Offline tests for streaming speech: chunking, the spoken-length cap and the live AudioSource."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import voice  # noqa: E402


def test_first_chunk_short_and_cap():
    c = voice.sentence_chunks("Here is a longer reply about the servers today. " * 60)
    assert len(c[0]) <= 80
    assert c[-1] == "The rest is in the chat."
    assert sum(map(len, c[:-1])) <= voice.SPOKEN_MAX


def test_short_reply_untouched():
    assert voice.sentence_chunks("Certainly, Alex.") == ["Certainly, Alex."]
    assert voice.sentence_chunks("```code``` `x`") == ["(code omitted) x"]
    assert voice.sentence_chunks("") == []


def test_long_sentence_split_keeps_words():
    text = "word " * 100
    c = voice.sentence_chunks(text)
    assert " ".join(c).split() == text.split()
    assert all(len(x) <= 240 for x in c)


def test_stream_source():
    s = voice.StreamSource()
    assert s.read() == b"\x00" * voice.FRAME  # waiting: silence, keeps playing
    s.feed(b"\x01" * (voice.FRAME + 10))
    assert s.read() == b"\x01" * voice.FRAME and s.first_audio
    s.finish()
    assert s.read() == (b"\x01" * 10).ljust(voice.FRAME, b"\x00")
    assert s.read() == b""  # drained: ends playback


def test_stream_source_abort():
    s = voice.StreamSource()
    s.feed(b"\x01" * (voice.FRAME * 5))
    s.abort()
    assert s.done and s.read() == b""  # queued speech dropped: playback ends immediately


def test_should_auto_leave():
    f = voice.should_auto_leave
    assert f(False, True, True, 2)  # the owner left, others still there: leave
    assert f(False, True, False, 0)  # last human left
    assert not f(False, True, False, 1)  # someone else left, a human remains
    assert not f(False, False, True, 0)  # left some other channel / joined ours
    assert not f(True, True, False, 0)  # a bot leaving doesn't count


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
