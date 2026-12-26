"""Offline: the answer-first rule. A question from the owner must be answered before the turn ends: a reply that
only acknowledges (or says nothing) is sent back to answer it. Compaction and proactive work wait for the turn."""
import asyncio
import inspect
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import brain as brain_mod, config, db, llm, proactive, prompts  # noqa: E402


def test_rule_in_system_prompt():
    assert "answer" in prompts.system_prompt() and "questions first and completely" in prompts.system_prompt()


def test_question_detection():
    q = brain_mod.asks_question
    assert q("why did the deploy fail?")
    assert q("How many workers are running")
    assert q("Fix the login page. Also, which branch is it on?") == "Also, which branch is it on?"
    assert q("Deploy it now.") is None
    assert q("(system: proactive loop tick) is anything stalled?") is None
    assert q(f"({config.NAME}) Proactive check: what's next?") is None


def test_answered():
    a = brain_mod.answered
    assert not a([]) and not a(["On it, checking the logs now."]) and not a(["Let me look.", "-# working"])
    assert a(["Yes."]) and a(["Checking.", "The deploy failed because the tests timed out."])


def _resp(text, tool=False):
    blocks = [types.SimpleNamespace(type="text", text=text, model_dump=lambda **k: {"type": "text", "text": text})] \
        if text else []
    if tool:
        blocks.append(types.SimpleNamespace(type="tool_use", id="t1", name="run_shell", input={"command": "uptime"},
                                            model_dump=lambda **k: {"type": "tool_use", "id": "t1",
                                                                    "name": "run_shell", "input": {"command": "uptime"}}))
    return types.SimpleNamespace(content=blocks, stop_reason="tool_use" if tool else "end_turn")


def _turn(script, text):
    calls = []

    async def create(**kw):
        calls.append(list(kw["messages"]))
        return script[len(calls) - 1]

    async def tool(name, inp, key):
        return "exit 0\n up 3 days, load 0.4"
    orig = llm.create
    llm.create = create
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b._run_tool = tool
    b._load = lambda key: []
    b._save = lambda key, msgs: None
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        out = asyncio.run(b._turn("main", text, "Discord DM", None))
    finally:
        llm.create = orig
    return out, calls


def test_ack_only_reply_to_a_question_is_sent_back_to_answer():
    db.ex("DELETE FROM audit")
    out, calls = _turn([_resp("On it, checking now."), _resp("Checking.", tool=True),
                        _resp("It has been up 3 days with load 0.4.")], "how long has the server been up?")
    assert len(calls) == 3 and "does not answer it yet" in calls[1][-1]["content"][0]["text"]
    assert "up 3 days" in out
    assert db.one("SELECT detail FROM audit WHERE action='answer_guard'")["detail"].startswith("main: unanswered")


def test_tool_only_turn_with_no_text_is_sent_back():
    out, calls = _turn([_resp("", tool=True), _resp(""), _resp("The disk is 41% full.")], "how full is the disk?")
    assert len(calls) == 3 and out == "The disk is 41% full."


def test_answered_question_and_non_questions_pass_straight_through():
    out, calls = _turn([_resp("Version 2.3, per the release notes you sent.")], "which version did I ship?")
    assert len(calls) == 1
    out, calls = _turn([_resp("On it.")], "Restart the web server.")
    assert len(calls) == 1                                     # an instruction, not a question


def test_guard_gives_up_after_two_nudges():
    out, calls = _turn([_resp("Checking."), _resp("Looking."), _resp("Let me see.")], "what's the status?")
    assert len(calls) == 3                                      # never loops forever


def test_background_work_cannot_preempt_the_turn():
    """Compaction runs only after the turn, under the same per-conversation lock; the proactive judgement waits
    while the main conversation has a turn in flight."""
    src = inspect.getsource(brain_mod.Brain)
    assert "async with lock:" in src and "self.inflight[key] = time.time()" in src
    assert 'while "main" in brain.inflight' in inspect.getsource(proactive.tick)
