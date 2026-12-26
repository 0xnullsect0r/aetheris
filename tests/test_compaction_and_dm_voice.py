"""Offline: compaction keeps the conversation intelligible, and no DM repeats a worker's own words.
Real cases (2026-12-12): main was compacted every few minutes (30-message threshold) into a 250-word summary
with nothing verbatim, so after the 23:52 compaction the brain could not tell what the owner meant, quoted the
synthetic 'Understood; continuing from there.' as its last DM, and sent a worker's first-person result
('I just re-checked. The working tree has no uncommitted changes, ...') to the owner via notify."""
import asyncio
import json
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, db, llm, transcripts  # noqa: E402

WORKER_TEXT = ("I just re-checked. The working tree has no uncommitted changes, and the local HEAD is c4e365d, the "
               "same commit as the local record of the remote branch. That record only shows the last push. I still "
               "couldn't contact the remote to confirm it, because it asks for credentials I don't have here.")


def convo(n_turns: int) -> list:
    msgs = []
    for i in range(n_turns):
        msgs.append({"role": "user", "content": [{"type": "text", "text": "<context>\nworkers: w1 running (old)\n</context>"},
                                                 {"type": "text", "text": f"owner message {i}"}]})
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": f"checking {i}"},
                                                      {"type": "tool_use", "id": f"t{i}", "name": "run_shell",
                                                       "input": {"command": f"echo {i}"}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": f"out {i}"}]})
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]})
    return msgs


def test_thresholds_use_the_real_budget():
    assert brain_mod.COMPACT_MSGS * brain_mod.COMPACT_AT >= 100
    assert brain_mod.COMPACT_CHARS * brain_mod.COMPACT_AT >= 120_000
    assert not brain_mod.Brain.needs_compact(None, convo(10))          # 40 messages: no compaction any more


def test_cut_keeps_tool_pairs_and_starts_on_an_owner_turn():
    msgs = convo(10)
    cut = brain_mod.compact_cut(msgs, 6)
    assert brain_mod._is_user_turn(msgs[cut]) and len(msgs) - cut >= 6
    tail = msgs[cut:]
    uses = {b["id"] for m in tail for b in m["content"] if b.get("type") == "tool_use"}
    results = {b["tool_use_id"] for m in tail for b in m["content"] if b.get("type") == "tool_result"}
    assert uses == results                                              # no orphaned tool_result / tool_use


def test_summary_input_drops_context_snapshots_and_keeps_tools():
    s = brain_mod.summary_input(convo(2))
    assert "<context>" not in s and "w1 running (old)" not in s
    assert "[tool run_shell]" in s and "[result] out 1" in s and "owner message 1" in s


def test_compaction_keeps_the_tail_verbatim_without_a_synthetic_reply(monkeypatch=None):
    msgs = convo(40)                                                    # 160 messages: over the threshold
    prompts = []

    async def quick(prompt, **kw):
        prompts.append((prompt, kw))
        return "1. Standing rules: ...\n4. Last: owner asked X; answered Y."
    orig_q, orig_save, orig_refs = llm.quick, transcripts.save, transcripts.carried_refs
    llm.quick = quick
    transcripts.save = lambda key, m: "/tmp/t_compaction_main.md"
    transcripts.carried_refs = lambda m: [f"/tmp/{i}_compaction_main.md" for i in range(120)]
    try:
        b = brain_mod.Brain.__new__(brain_mod.Brain)
        out = asyncio.run(b._maybe_compact("main", msgs))
    finally:
        llm.quick, transcripts.save, transcripts.carried_refs = orig_q, orig_save, orig_refs
    assert len(out) >= brain_mod.COMPACT_KEEP and out[1:] == msgs[len(msgs) - len(out) + 1:]   # verbatim tail
    assert out[0]["role"] == "user" and out[0]["content"][1:] == msgs[len(msgs) - len(out)]["content"]
    head = out[0]["content"][0]["text"]
    assert "Understood; continuing" not in json.dumps(out)
    assert "re-check" in head and "Do not send the owner any DM" in head
    assert head.count("_compaction_main.md") <= brain_mod.COMPACT_REFS_KEEP + 1     # 3 newest + this one
    p, kw = prompts[0]
    assert "Open asks" in p and "must NEVER be sent again" in p and "(as of then; re-check)" in p
    assert kw["max_tokens"] >= 3000 and "<context>" not in p


def _worker_with_result():
    db.ex("DELETE FROM workers")
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result,"
          "last_activity) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", "w" + uuid.uuid4().hex[:4], "kit-proj", "/tmp/k",
          "builder", str(uuid.uuid4()), 3, "idle", time.time(), "t", 2, WORKER_TEXT, time.time())


def test_worker_echo_detects_the_real_stray_dm():
    _worker_with_result()
    assert brain_mod.worker_echo(WORKER_TEXT + " The rest of the earlier DM stands.") == "kit-proj"
    assert brain_mod.worker_echo("Ghost Kit's repo is clean and matches what was pushed; the server copy itself "
                                 "is unconfirmed because it needs credentials.") is None


def test_notify_with_a_workers_words_is_refused_even_on_resend():
    _worker_with_result()
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    ran = []

    async def run_tool(name, inp, key):
        ran.append(inp)
        return "delivered"
    b._run_tool = run_tool
    u = types.SimpleNamespace(name="notify", id="n1", input={"text": WORKER_TEXT, "urgency": "normal"})
    for _ in range(2):
        out = asyncio.run(b._checked_tool(u, "main", ["x"], set()))
        assert out.startswith("ERROR: not sent.") and "own voice" in out
    assert ran == [] and db.one("SELECT 1 FROM audit WHERE action='dm_echo_blocked'")


def _resp(text):
    return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=text, model_dump=lambda **k: {
        "type": "text", "text": text})], stop_reason="end_turn")


def _turn(script, text):
    n = [0]

    async def create(**kw):
        n[0] += 1
        return script[n[0] - 1]
    orig = llm.create
    llm.create = create
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b._load, b._save = (lambda key: []), (lambda key, msgs: None)
    b.context_block = lambda where, *a, **k: "<context/>"
    try:
        return asyncio.run(b._turn("main", text, "events", None)), n[0]
    finally:
        llm.create = orig


def test_event_turn_reply_echoing_a_worker_is_rewritten_or_dropped():
    _worker_with_result()
    out, calls = _turn([_resp(WORKER_TEXT), _resp("Per the Ghost Kit thread's report, nothing is left uncommitted; I couldn't confirm the server copy.")],
                       "(system: worker events, not a message from the owner.) ghost kit finished")
    assert calls == 2 and out.startswith("Per the Ghost Kit thread's report")
    out, calls = _turn([_resp(WORKER_TEXT), _resp(WORKER_TEXT)], "(system: proactive loop tick) review")
    assert out in ("", "Done.") and calls == 2                          # still an echo: nothing goes out


def test_the_owner_can_still_ask_for_a_workers_exact_words():
    _worker_with_result()
    out, calls = _turn([_resp(WORKER_TEXT)], "what exactly did the kit agent say?")
    assert calls == 1 and WORKER_TEXT in out


def test_tail_is_capped_by_size_so_compaction_does_not_refire_every_turn():
    """Live 01:06: the first compaction kept 16 messages totalling 114k chars (big tool results), close to the
    150k trigger, so compaction would have re-fired after a few turns summarizing almost nothing."""
    msgs = convo(30)
    for m in msgs:
        for b in m["content"]:
            if b.get("type") == "tool_result":
                b["content"] = "z" * 20000
    cut = brain_mod.compact_cut(msgs, 16, max_chars=50_000)
    tail = msgs[cut:]
    assert sum(len(json.dumps(m)) for m in tail) <= 50_000 + 25_000      # within budget (one turn of slack)
    assert brain_mod._is_user_turn(tail[0]) and tail[-1] is msgs[-1]
    one = [{"role": "user", "content": [{"type": "text", "text": "y" * 90_000}]}]
    assert brain_mod.compact_cut(convo(3) + one, 16, max_chars=10_000) == len(convo(3))   # newest turn kept
