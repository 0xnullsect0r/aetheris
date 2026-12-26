"""Offline: the brain answers the owner first, fast (fix/responsiveness, 2026-12-26).

- worker-event / proactive turns of main run in their own lane (lock + Claude Code side session main:bg): an owner
  message never waits behind one, and each lane hears what the other did (lane notes);
- the owner's newest message preempts a running owner turn too (re-read together), and a cancelled turn's CLI is
  killed if it doesn't stop;
- the turn watchdog shows 'Still working on: X' as an app control event (never chat) and clears it;
- a Claude Code session gets the memories block only when it changed (or every N turns / on a fresh session);
- the mirrored history keeps a short <context> stub, not the whole block;
- owner turns: a fact-check labels the claim instead of resending; no guard resend past the deadline;
- the thread list no longer re-reads kv/workers thousands of times per build; threads_changed is debounced."""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, db, inbox, sub_brain, threads  # noqa: E402
from aetheris import brain as B  # noqa: E402

OWNER_WHERE = "app chat"
BG_WHERE = "background: worker events"


def run(coro, t=10):
    return asyncio.run(asyncio.wait_for(coro, t))


@pytest.fixture
def env(monkeypatch):
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()
    emitted: list[tuple] = []
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: emitted.append((thread, kind, data)))
    monkeypatch.setattr(B.Brain, "schedule_precompact", lambda self, key, idle_s=20.0: None)
    monkeypatch.setattr(B.Brain, "schedule_compact", lambda self, key: None)
    monkeypatch.setattr(B.av, "owner_back", lambda text: [])
    monkeypatch.setattr(B.Brain, "start_watchdog", lambda self: None)
    monkeypatch.setattr(B.proactive, "capture_promises", lambda *a, **k: None)
    yield emitted
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()


# ---------------------------------------------------------------- background lane

def test_background_turn_runs_in_its_own_lane_and_never_blocks_the_owner(env, monkeypatch):
    monkeypatch.setattr(sub_brain, "enabled", lambda: True)
    gate = asyncio.Event
    calls = []
    state = {}

    async def fake_sub_turn(brain, key, text, where, on_progress=None, auto_ack=False, images=None,
                            session_key=None, voice=False):
        calls.append(("sub", session_key, text))
        await state["bg_gate"].wait()           # the background turn is slow (30 tool calls, a long model call)
        return "bg done"
    monkeypatch.setattr(sub_brain, "turn", fake_sub_turn)

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        calls.append(("main", key, text))
        return f"reply to: {text}"
    monkeypatch.setattr(B.Brain, "_dispatch_turn", fake_dispatch)

    async def go():
        state["bg_gate"] = gate()
        b = B.Brain()
        bg = asyncio.create_task(b.handle("main", "(system: worker w1 finished)", BG_WHERE))
        for _ in range(20):
            await asyncio.sleep(0)
        assert ("sub", "main:bg", "(system: worker w1 finished)") in calls
        assert not b.locks.get("main") or not b.locks["main"].locked()     # main's lock is free
        t0 = time.time()
        r = await asyncio.wait_for(b.handle("main", "are you there?", OWNER_WHERE), 2)
        took = time.time() - t0
        assert not bg.done()                      # the background turn is still running, untouched
        state["bg_gate"].set()
        return r, took, await bg, b
    r, took, bgr, b = run(go())
    assert r == "reply to: are you there?" and took < 1
    assert bgr == "bg done"
    assert "main:bg" not in b.turn_tasks


def test_background_lane_falls_back_to_main_lane_when_subscription_is_unavailable(env, monkeypatch):
    monkeypatch.setattr(sub_brain, "enabled", lambda: True)

    async def unavailable(*a, **k):
        raise sub_brain.Unavailable("usage limit")
    monkeypatch.setattr(sub_brain, "turn", unavailable)
    seen = []

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        seen.append((key, text))
        return "api reply"
    monkeypatch.setattr(B.Brain, "_dispatch_turn", fake_dispatch)
    assert run(B.Brain().handle("main", "(system: tick)", BG_WHERE)) == "api reply"
    assert seen == [("main", "(system: tick)")]


def test_background_lane_off_uses_the_old_path(env, monkeypatch):
    monkeypatch.setattr(sub_brain, "enabled", lambda: True)
    monkeypatch.setitem(config.C["brain"], "background_lane", False)

    async def boom(*a, **k):
        raise AssertionError("side session used")
    monkeypatch.setattr(sub_brain, "turn", boom)

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        return "old path"
    monkeypatch.setattr(B.Brain, "_dispatch_turn", fake_dispatch)
    assert run(B.Brain().handle("main", "(system: tick)", BG_WHERE)) == "old path"


def test_lane_notes_cross_between_main_and_background():
    class Fake:
        def background_lane_on(self, key):
            return True
    b = Fake()
    b.lane_notes = {"main:bg": ["[10:00 chat] Alex: hi / you: hello"], "main": ["[10:01 background] (ev) / you: x"]}
    to_bg = sub_brain.take_side_notes(b, "main", "main:bg")
    assert "<other-lane>" in to_bg and "Alex: hi" in to_bg and "main lane" in to_bg
    to_main = sub_brain.take_side_notes(b, "main", "main")
    assert "<other-lane>" in to_main and "background lane" in to_main and "(ev)" in to_main
    assert sub_brain.take_side_notes(b, "main", "main") == ""          # once


# ---------------------------------------------------------------- the owner's newest message preempts

def test_newest_owner_message_preempts_running_owner_turn(env, monkeypatch):
    assert config.get("inbox.preempt_owner_turns") is True
    calls = []

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        calls.append(text)
        if len(calls) == 1:
            await asyncio.sleep(30)               # a long owner turn
        return f"reply to: {text}"
    monkeypatch.setattr(B.Brain, "_dispatch_turn", fake_dispatch)

    async def go():
        b = B.Brain()
        t1 = asyncio.create_task(b.handle("main", "first", OWNER_WHERE))
        while not calls:
            await asyncio.sleep(0.005)
        t0 = time.time()
        r2 = await asyncio.wait_for(b.handle("main", "second", OWNER_WHERE), 3)
        return await t1, r2, time.time() - t0
    r1, r2, took = run(go())
    assert took < 2
    assert r1 == "" and "first" in r2 and "second" in r2          # re-read together, one reply
    assert len(calls) == 2 and "2 messages" in calls[1]
    assert any("stopping" in (d or {}).get("text", "") or "Got it" in (d or {}).get("text", "")
               for (_t, k, d) in env if k == "notice")


def test_preempt_kills_a_cli_that_does_not_stop(monkeypatch):
    monkeypatch.setitem(config.C["inbox"], "preempt_kill_after_s", 0.05)
    killed = []
    monkeypatch.setattr(sub_brain, "kill_cli", lambda sk: killed.append(sk) or True)

    async def go():
        b = B.Brain()

        async def stubborn():
            while True:
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.2)      # the CLI takes a while to close
                    return
        t = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        b.turn_tasks["main"] = {"task": t, "owner": True, "since": time.time()}
        assert b.preempt("main", "the owner wrote again")
        await asyncio.sleep(0.15)
        await t
    run(go())
    assert killed == ["main"]


# ---------------------------------------------------------------- watchdog

def test_watchdog_status_is_a_control_event_and_clears(env, monkeypatch):
    monkeypatch.setitem(config.C["brain"], "status_after_s", 0.05)
    monkeypatch.setitem(config.C["brain"], "watchdog_s", 0.02)

    async def go():
        b = B.Brain()
        t = asyncio.create_task(asyncio.sleep(10))
        b.turn_tasks["main"] = {"task": t, "owner": True, "since": time.time()}
        b.activity["main"] = "ssh on workpc: df -h"
        w = asyncio.create_task(b._watchdog_loop())
        await asyncio.sleep(0.2)
        t.cancel()
        b.turn_tasks.pop("main")
        await asyncio.sleep(0.1)
        w.cancel()
    run(go())
    status = [d["status"] for (th, k, d) in env if k == "control" and "status" in d]
    assert status and status[0]["key"] == "main" and status[0]["text"].startswith("Still working on: ssh on workpc")
    assert status[-1] == {"key": "main", "clear": True}
    assert not [1 for (th, k, d) in env if k in ("message", "notice")]          # never chat


def test_status_lines_skip_young_turns(monkeypatch):
    monkeypatch.setitem(config.C["brain"], "status_after_s", 10)

    async def go():
        b = B.Brain()
        t = asyncio.create_task(asyncio.sleep(1))
        b.turn_tasks["main"] = {"task": t, "owner": True, "since": time.time()}
        b.turn_tasks["main:bg"] = {"task": t, "owner": False, "since": time.time() - 30}
        out = b.status_lines()
        t.cancel()
        return out
    out = run(go())
    assert list(out) == ["main:bg"] and "(background)" in out["main:bg"]["text"]


# ---------------------------------------------------------------- prompt size

def test_memories_block_only_when_changed(monkeypatch):
    b = B.Brain()
    monkeypatch.setitem(config.C["brain"], "context_full_every", 3)
    lines = ["- fact one", "- fact two"]
    full = b._memory_section(lines, "main", fresh=False)
    assert "fact one" in full
    stub = b._memory_section(lines, "main", fresh=False)
    assert "fact one" not in stub and "unchanged" in stub
    assert "fact one" in b._memory_section(lines + ["- new"], "main", fresh=False)    # changed
    assert "unchanged" in b._memory_section(lines + ["- new"], "main", fresh=False)
    assert "fact one" in b._memory_section(lines + ["- new"], "main", fresh=True)     # fresh session
    b._memory_section(lines + ["- new"], "main", fresh=False)
    b._memory_section(lines + ["- new"], "main", fresh=False)
    assert "fact one" in b._memory_section(lines + ["- new"], "main", fresh=False)    # every N turns
    assert "fact one" in b._memory_section(lines, None, fresh=False)                  # API path: always


def test_context_stub_is_small():
    s = B.Brain().context_stub("app chat")
    assert s.startswith("<context>") and "where: app chat" in s and "memories" not in s and len(s) < 200


# ---------------------------------------------------------------- thread list / CPU

def test_canonical_alias_cache_follows_writes():
    db.kv_set("project_aliases", {"foo-old": "foo"})
    assert threads.canonical("foo-old") == "foo"
    db.kv_set("project_aliases", {"foo-old": "bar"})
    assert threads.canonical("foo-old") == "bar"


def test_canonical_does_not_query_per_call(monkeypatch):
    db.kv_set("project_aliases", {})
    threads.canonical("x")
    n = []
    real = db.kv_get
    monkeypatch.setattr(db, "kv_get", lambda *a, **k: n.append(a) or real(*a, **k))
    for _ in range(500):
        threads.canonical("some-project")
    assert len(n) == 0


def test_threads_changed_is_debounced(monkeypatch):
    sent = []
    monkeypatch.setattr(app_hub.hub, "emit", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(app_hub, "THREADS_CHANGED_DEBOUNCE_S", 0.05)

    async def go():
        for _ in range(50):
            app_hub.threads_changed()
        await asyncio.sleep(0.1)
        app_hub.threads_changed()
        await asyncio.sleep(0.1)
    run(go())
    assert len(sent) == 2


# ---------------------------------------------------------------- guard round trips (API path)

class _Resp:
    def __init__(self, text):
        self.content = [type("T", (), {"type": "text", "text": text,
                                       "model_dump": lambda s, **k: {"type": "text", "text": s.text}})()]
        self.stop_reason = "end_turn"


def test_owner_turn_fact_check_no_resend(monkeypatch):
    calls = []

    async def create(**kw):
        calls.append(kw)
        return _Resp("The deploy is done and the site is live.")
    monkeypatch.setattr(B.llm, "create", create)
    monkeypatch.setattr(B.Brain, "context_block", lambda self, where, **k: "<context/>")
    out = run(B.Brain()._turn("fc-owner", "how is the deploy?", "app chat", None))
    assert len(calls) == 1                         # no second round trip
    # merged with fix/audit-tools: enforce.presend removes the unchecked claim instead of labelling it
    assert "site is live" not in (out or "")


def test_background_turn_fact_check_no_resend_either(monkeypatch):
    calls = []

    async def create(**kw):
        calls.append(kw)
        return _Resp("The deploy is done and the site is live.")
    monkeypatch.setattr(B.llm, "create", create)
    monkeypatch.setattr(B.Brain, "context_block", lambda self, where, **k: "<context/>")
    run(B.Brain()._turn("fc-bg", "(system: worker w1 says the deploy finished)", BG_WHERE, None))
    assert len(calls) == 1      # fix/audit-tools: presend fixes/drops in code, no rewrite round trip
