"""Offline: a spoken turn (surface voice-assistant) comes first. It runs at once in main's side session instead of
waiting for main's turn, tool call or compaction; the exchange is mirrored into main's history and main's session
hears about it at its next turn; the side session restarts small; main's session is compacted while idle before
Claude Code would do it inside a turn (that took 60 s of a voice turn on 2026-12-22)."""
import asyncio
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as B, config, db, llm, sub_brain  # noqa: E402
from test_sub_brain import AssistantMessage, FakeClient, ResultMessage, TextBlock, backend, teardown_function  # noqa: E402,F401

VOICE_WHERE = "Aetheris app, surface voice-assistant (the Android voice assistant; spoken aloud by TTS; from device Pixel (id 13); phone unlocked)"


@pytest.fixture(autouse=True)
def _restore_globals():
    """make_brain patches module globals (llm.create, sub_brain._client_factory, config.get via backend()):
    put the originals back so later tests in the same process see the real ones."""
    saved = (llm.create, sub_brain._client_factory, config.get)
    yield
    llm.create, sub_brain._client_factory, config.get = saved


def result(text, sid, tokens=None, turns=1):
    r = ResultMessage(text, session_id=sid)
    r.usage = {"input_tokens": 3, "cache_read_input_tokens": tokens or 1000, "cache_creation_input_tokens": 0}
    r.num_turns = turns
    return r


def make_brain(script, log):
    backend("subscription")

    async def no_network(**kw):
        raise RuntimeError("test tried the real API")
    llm.create = no_network
    sub_brain._client_factory = lambda options: FakeClient(options, script, log)
    b = B.Brain.__new__(B.Brain)
    B.Brain.__init__(b)
    b.context_block = lambda where, *a, **k: "<context/>"
    return b


def test_a_spoken_turn_doesnt_wait_for_main_and_main_hears_about_it():
    db.kv_set("sub_sessions", {"main": "main-sess"})
    sub_brain._context.clear()
    log = []
    script = [[AssistantMessage(TextBlock("Hello there.")), result("Hello there.", "voice-sess")]]
    b = make_brain(script, log)
    orig = (sub_brain._client_factory, llm.create)

    async def go():
        main = b.locks.setdefault("main", asyncio.Lock())
        await main.acquire()                      # main is busy: a long turn / tool call / compaction
        t0 = time.time()
        out = await asyncio.wait_for(b.handle("main", "Hello", VOICE_WHERE), 5)
        main.release()
        return out, time.time() - t0
    try:
        out, took = asyncio.run(go())
    finally:
        sub_brain._client_factory, llm.create = orig
    assert out == "Hello there." and took < 2
    assert log[0][2] is None                                   # its own session, not main's
    assert db.kv_get("sub_sessions") == {"main": "main-sess", "main:voice": "voice-sess"}
    assert b._load("main")[-1]["content"][0]["text"] == "Hello there."    # mirrored into main's history
    assert db.one("SELECT detail FROM audit WHERE action='voice_turn' ORDER BY id DESC")["detail"].endswith("main was busy")
    # main's own session hears about it, once, at its next turn
    log2 = []
    b2 = make_brain([[result("Noted.", "main-sess")], [result("Ok.", "main-sess")]], log2)
    b2.__dict__["side_notes"] = b.__dict__["side_notes"]
    try:
        asyncio.run(b2.handle("main", "what did I just ask by voice?", "Aetheris app"))
        asyncio.run(b2.handle("main", "and now?", "Aetheris app"))
    finally:
        sub_brain._client_factory, llm.create = orig
    assert "<said-by-voice>" in log2[0][1] and "Hello" in log2[0][1] and log2[0][2] == "main-sess"
    assert "<said-by-voice>" not in log2[1][1]


def test_a_spoken_question_gets_no_answer_first_round_trip():
    db.kv_set("sub_sessions", {})
    log = []
    b = make_brain([[AssistantMessage(TextBlock("Let me look.")), result("Let me look.", "v1")]], log)
    orig = (sub_brain._client_factory, llm.create)
    try:
        asyncio.run(b.handle("main", "what's on my calendar today?", VOICE_WHERE))
    finally:
        sub_brain._client_factory, llm.create = orig
    assert len(log) == 1          # the typed path would have sent it back: "does not answer it yet"


def test_the_voice_session_restarts_small_and_can_use_its_own_model(monkeypatch):
    db.kv_set("sub_sessions", {})
    sub_brain._context.clear()
    log = []
    seen = {}
    b = make_brain([[result("Sure.", "v-big", tokens=60_000)]], log)
    fc = sub_brain._client_factory
    sub_brain._client_factory = lambda o: (seen.__setitem__("model", o.model), fc(o))[1]
    _get = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: "claude-haiku-5-5" if k == "brain.voice_model" else _get(k, d))
    orig_llm = llm.create
    try:
        asyncio.run(b.handle("main", "set a timer", VOICE_WHERE))
    finally:
        sub_brain._client_factory, llm.create = fc, orig_llm
    assert seen["model"] == "claude-haiku-5-5"
    assert "main:voice" not in db.kv_get("sub_sessions")        # 60k > 50k: the next spoken turn starts fresh
    assert db.one("SELECT 1 FROM audit WHERE action='voice_session_reset'")


def test_main_is_compacted_while_idle_before_claude_code_would_mid_turn():
    db.kv_set("sub_sessions", {})
    sub_brain._context.clear()
    log = []
    b = make_brain([[result("Done.", "m1", tokens=130_000)]], log)
    queries = []

    class Compactor:
        def __init__(self, options):
            self.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            queries.append((text, self.options.resume))

        async def receive_response(self):
            yield result("", "m1")
    orig = (sub_brain._client_factory, llm.create)

    async def go():
        await b.handle("main", "status?", "Aetheris app")
        assert sub_brain.needs_precompact("main")
        sub_brain._client_factory = lambda o: Compactor(o)
        b.__dict__["_precompacting"] = set()
        b.schedule_precompact("main", idle_s=0.05)
        await asyncio.sleep(0.3)
    try:
        asyncio.run(go())
    finally:
        sub_brain._client_factory, llm.create = orig
    assert queries == [("/compact", "m1")]
    assert not sub_brain.needs_precompact("main")
    assert db.one("SELECT 1 FROM audit WHERE action='sub_precompact'")
