"""Offline tests: the fact-check rule. The prompt carries the hard rule; a reply asserting live state with no tool
run in the turn is sent back once to be verified (and audited)."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import brain as brain_mod, db, llm, prompts  # noqa: E402


def test_rule_in_system_prompt():
    assert "say only what you have checked" in prompts.system_prompt()


def test_claim_detection():
    f = brain_mod.unverified_claim
    assert f("Both builders are running again.")
    assert f("I've sent the code to the worker.")
    assert f("The fix is deployed.")
    assert f("Hi! What would you like me to look at?") is None
    assert f("I haven't verified that yet.") is None


def _resp(text, tool=False):
    blocks = [types.SimpleNamespace(type="text", text=text, model_dump=lambda **k: {"type": "text", "text": text})]
    if tool:
        blocks.append(types.SimpleNamespace(type="tool_use", id="t1", name="workers",
                                            input={"action": "list"},
                                            model_dump=lambda **k: {"type": "tool_use", "id": "t1", "name": "workers",
                                                                    "input": {"action": "list"}}))
    return types.SimpleNamespace(content=blocks, stop_reason="tool_use" if tool else "end_turn")


def test_unchecked_claim_sent_back_once_then_answer_from_tools(monkeypatch):
    # owner turns label instead of resending by default (test_responsiveness.py); the resend mode is opt-in
    from aetheris import config
    monkeypatch.setitem(config.C, "brain", {**config.C["brain"], "fact_check_resend_owner": True})
    calls = []
    script = [_resp("INIS is running again."), _resp("Checking.", tool=True), _resp("Checked: INIS is idle.")]

    async def create(**kw):
        calls.append([m for m in kw["messages"]])
        return script[len(calls) - 1]

    async def tool(name, inp, key):
        return "w1 idle"
    orig = llm.create
    llm.create = create
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b._run_tool = tool
    b._load = lambda key: []
    b._save = lambda key, msgs: None
    b.context_block = lambda where, **k: "<context/>"
    try:
        out = asyncio.run(b._turn("main", "is INIS running?", "Discord DM", None))
    finally:
        llm.create = orig
    assert "Checked: INIS is idle." in out and len(calls) == 3
    assert "fact-check" in calls[1][-1]["content"][0]["text"]
    assert db.one("SELECT 1 FROM audit WHERE action='fact_check'")
