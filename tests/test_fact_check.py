"""Offline tests: the fact-check rule. The prompt carries the hard rule; a reply asserting live state with no tool
run in the turn loses that sentence before it is sent (enforce.presend; audited), never a rewrite round trip."""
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


def _brain(script, calls):
    async def create(**kw):
        calls.append([m for m in kw["messages"]])
        return script[len(calls) - 1]

    async def tool(name, inp, key):
        return "w1 idle"
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b._run_tool = tool
    b._load = lambda key: []
    b._save = lambda key, msgs: None
    b.context_block = lambda where, *a, **k: "<context/>"
    return b, create


def test_unchecked_claim_dropped_silently_no_rewrite_loop():
    # enforce.presend replaced the send-back loop: an unsupported status claim is removed before sending,
    # with no extra model round trip, and a reply that is nothing but the claim is not sent at all
    calls = []
    b, create = _brain([_resp("INIS is running again.")], calls)
    orig, llm.create = llm.create, create
    try:
        out = asyncio.run(b._turn("main", "is INIS running?", "Discord DM", None))
    finally:
        llm.create = orig
    assert out == "" and len(calls) == 1
    assert db.one("SELECT 1 FROM audit WHERE action='presend_claims_removed'")


def test_unchecked_sentence_removed_rest_kept():
    calls = []
    b, create = _brain([_resp("I looked into the logs for you. The fix is deployed.")], calls)
    orig, llm.create = llm.create, create
    try:
        out = asyncio.run(b._turn("main", "what about the fix", "Discord DM", None))
    finally:
        llm.create = orig
    assert out == "I looked into the logs for you." and len(calls) == 1
