"""Offline tests for background jobs and progress acks. Run: .venv/bin/python -m pytest -q tests"""
import asyncio
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, host, jobs, llm  # noqa: E402


def run(c):
    return asyncio.run(c)


def test_short_call_stays_sync():
    async def go():
        return await jobs.run("run_shell", "echo hi", host.sh("echo hi", 10), "main", 10, None)
    assert run(go()) == (0, "hi\n")


def test_long_timeout_but_fast_stays_sync():
    async def go():
        return await jobs.run("run_shell", "echo hi", brain_mod.run_shell("echo hi", 300), "main", 300, None)
    out = run(go())
    assert out.startswith("exit 0") and "hi" in out


def test_long_call_detaches_and_notifies():
    jobs.INLINE_S = 0.3
    seen = []

    async def notifier(r):
        seen.append(r)

    async def go():
        jobs.set_notifier(notifier)
        out = await jobs.run("run_shell", "sleep 1; echo done", brain_mod.run_shell("sleep 1; echo done", 300),
                             "thread:5", 300, None)
        assert out.startswith("BACKGROUND JOB j"), out
        jid = out.split()[2]
        assert jobs.get(jid)["status"] == "running"
        assert "running" in jobs.status_text(jid)
        assert any(jid in ln for ln in jobs.context_lines())
        await asyncio.sleep(2)
        r = jobs.get(jid)
        assert r["status"] == "done" and "done" in r["output"], dict(r)
        assert seen and seen[0]["id"] == jid and seen[0]["conv_key"] == "thread:5"
        assert "Background job" in jobs.summary(seen[0])
    run(go())
    jobs.set_notifier(None)


def test_explicit_background_and_cancel():
    async def go():
        out = await jobs.run("run_shell", "sleep 30", brain_mod.run_shell("sleep 30", 300), "main", 300, True)
        jid = out.split()[2]
        await asyncio.sleep(0.2)
        assert "cancelled" in jobs.status_text(jid, "cancel")
        await asyncio.sleep(0.3)
        assert jobs.get(jid)["status"] == "cancelled"
    run(go())


def test_recover_marks_lost():
    from aetheris import db
    jobs._ensure_table()
    db.ex("INSERT INTO jobs(id,kind,label,conv_key,status,output,created) VALUES('jdead','ssh','x','main','running','',0)")
    jobs.recover()
    assert jobs.get("jdead")["status"] == "lost"


def _block(**kw):
    b = types.SimpleNamespace(**kw)
    b.model_dump = lambda exclude_none=True: {k: v for k, v in kw.items()}
    return b


def test_progress_ack_sent_before_tool_and_not_repeated():
    calls = {"n": 0}
    order = []

    async def fake_create(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return types.SimpleNamespace(stop_reason="tool_use", content=[
                _block(type="text", text="On it, checking disk."),
                _block(type="tool_use", id="t1", name="list_memories", input={"kind": None})])
        return types.SimpleNamespace(stop_reason="end_turn", content=[])

    async def progress(t):
        order.append(("progress", t))

    orig = llm.create
    llm.create = fake_create
    try:
        out = run(brain_mod.brain.handle("test", "how's the disk", "test", on_progress=progress))
    finally:
        llm.create = orig
    assert order == [("progress", "On it, checking disk.")]
    assert out == ""  # already said; nothing more to send


def test_strict_tool_limit():
    # the API rejects more than 20 strict tools (400 on every turn)
    assert sum(1 for t in brain_mod.TOOLS if t.get("strict")) <= 20


def test_strict_union_limit():
    # the API also rejects > 16 union-typed (nullable) params across strict tools
    n_strict, n_union = brain_mod.tool_limits()
    assert n_strict <= brain_mod.STRICT_TOOL_MAX and n_union <= brain_mod.STRICT_UNION_MAX, (n_strict, n_union)
    assert brain_mod.tool_limits([{"strict": True, "input_schema": {"properties": {
        "a": {"type": ["string", "null"]}, "b": {"anyOf": [{}]}, "c": {"type": "array", "items": {
            "properties": {"d": {"type": ["integer", "null"]}}}}}}}]) == (1, 3)


def test_grouped_tools_translate():
    G = brain_mod.GROUPED
    assert G["memory"]({"action": "remember", "kind": "grant", "text": "X", "expires": None})[0] == "remember"
    n, i = G["memory"]({"action": "directive", "mode": "dm", "text": "school", "start": None, "end": None,
                        "rrule": "FREQ=DAILY", "duration_minutes": 60, "break_through": None})
    assert n == "set_directive" and i["description"] == "school" and i["break_through"] == "none"
    assert G["memory"]({"action": "list", "kind": None}) == ("list_memories", {"kind": None})
    assert G["workers"]({"action": "start_builder", "project": "p", "cwd": "~/p", "text": "do", "thread_id": None}) \
        == ("start_builder", {"project": "p", "cwd": "~/p", "task": "do", "thread_id": None})
    assert G["workers"]({"action": "send", "worker_id": "w1", "text": "hi"}) == ("send_to_worker", {"worker_id": "w1", "text": "hi", "project": ""})
    assert G["workers"]({"action": "projects"})[0] == "list_projects"
    assert G["pass"]({"action": "search", "query": "pve", "reason": "r"})[0] == "pass_search"
    assert G["pass"]({"action": "run", "command": "x", "secrets": [], "reason": "r", "timeout_seconds": None,
                      "background": None})[1]["timeout_seconds"] == 120
    assert G["archive"]({"action": "read", "file": "a.md"}) == ("archive_search", {"query": "", "file": "a.md", "offset": 0})
    out = run(brain_mod.brain._tool("memory", {"action": "remember", "kind": "fact", "text": "likes tea",
                                               "expires": None}, "test"))
    assert out.startswith("stored #")
    assert "likes tea" in run(brain_mod.brain._tool("memory", {"action": "list", "kind": None}, "test"))


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
