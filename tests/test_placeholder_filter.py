"""Offline: Claude Code's synthetic placeholder 'No response requested.' is never relayed or stored as a reply.
Real case 2026-12-13 17:30:15 (and 15:57, 10:50): it reached the owner's app as the worker's answer right after he
asked a question. The turn still closes (turn_end), with no reply, so the app shows 'Finished without a reply'."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_stream  # noqa: E402
from test_app_worker_stream import assistant, block, delta, run_worker, se, stop  # noqa: E402

PH = "No response requested."


def test_is_placeholder():
    assert app_stream.is_placeholder(PH) and app_stream.is_placeholder("  no response requested ")
    assert not app_stream.is_placeholder("No response needed here: the deploy is done.")
    assert not app_stream.is_placeholder("") and not app_stream.is_placeholder(None)


def test_delta_gate_holds_then_releases_or_drops():
    g = app_stream.DeltaGate()
    assert g.feed(0, "No") == "" and g.feed(0, " response") == ""        # could still be the placeholder
    assert g.feed(0, " needed, done.") == "No response needed, done."      # released at once, whole
    assert g.feed(0, " More.") == " More."                                 # then streams normally
    assert g.feed(1, "No resp") == "" and g.feed(1, "onse requested.") == "" and g.stop(1) == ""   # dropped
    assert g.feed(2, "No") == "" and g.stop(2) == "No"                     # a real short 'No' still arrives


LINES = [
    {"type": "system", "subtype": "init", "session_id": "s1", "tools": []},
    se({"type": "message_start", "message": {"id": "m1"}}),
    block(0, "text", text=""), delta(0, "text_delta", "text", "No response "),
    delta(0, "text_delta", "text", "requested."), stop(0),
    assistant({"type": "text", "text": PH}),
    {"type": "result", "subtype": "success", "is_error": False, "result": PH, "duration_ms": 900,
     "total_cost_usd": 0.0, "num_turns": 1, "session_id": "s1"},
]


def test_worker_placeholder_is_not_relayed_and_the_turn_still_ends():
    w, sink, evs = run_worker(LINES)
    kinds = [e["kind"] for e in evs]
    texts = [str(e.get("data")) for e in evs]
    assert not any("No response requested" in t for t in texts if "please run" not in t), texts
    assert "turn_end" in kinds and not any(e["kind"] == "message" and (e.get("data") or {}).get("role") ==
                                           "assistant" for e in evs)
    assert ("text", PH) not in sink.calls                        # nor to Discord/the main conversation
    from aetheris import db
    assert (db.one("SELECT last_result FROM workers WHERE id=?", w.id)["last_result"] or "") == ""


def test_brain_turn_message_skips_the_placeholder():
    sent = []
    orig = app_stream.emit
    app_stream.emit = lambda thread, kind, data, turn=None: sent.append((kind, data))
    try:
        bt = app_stream.BrainTurn("main", "main", False)
        bt.message(PH)
        bt.end("done", PH)
    finally:
        app_stream.emit = orig
    assert [k for k, _ in sent] == ["turn_start", "turn_end"]
