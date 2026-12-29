"""enforce: every hard limit in AUDIT-tools.md has a test here that tries to get around it. Fully offline."""
import _setup  # noqa: F401

import asyncio
import types

import pytest

from aetheris import config, db, enforce, jobs
from aetheris import brain as brain_mod
from aetheris.brain import Brain


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def slow_tool(monkeypatch):
    monkeypatch.setattr(enforce, "FG_MAX_S", 0.2)
    monkeypatch.setattr(jobs, "_notifier", None)
    calls = []

    async def fake_tool(self, name, inp, key):
        calls.append(name)
        await asyncio.sleep(0.5)
        return "late"
    monkeypatch.setattr(Brain, "_tool", fake_tool)
    return calls


async def _call(name, inp=None, key="main"):
    out = await Brain()._run_tool(name, inp or {}, key)
    await asyncio.sleep(0.6)     # let the adopted job finish inside this loop
    return out


# ---------- 1. foreground cap ----------
@pytest.mark.parametrize("name,inp", [
    ("run_shell", {"command": "sleep 60", "timeout_seconds": 600, "background": False}),
    ("ssh", {"host": "x", "command": "sleep 60", "background": False}),
    ("pass", {"action": "run", "background": False}),
    ("workers", {"action": "answer"}), ("workers", {"action": "list"}), ("workers", {"action": "stop_all"}),
    ("memory", {}), ("notify", {}), ("job_status", {}),
])
def test_no_tool_input_or_name_escapes_the_foreground_cap(slow_tool, monkeypatch, name, inp):
    monkeypatch.setitem(config.C, "tools", {"background_after_s": 10_000, "never_background": [name]})
    assert run(_call(name, inp)).startswith("BACKGROUND JOB")


def test_web_is_always_background(slow_tool):
    async def go():
        out = await Brain()._run_tool("web", {"action": "search", "query": "x"}, "main")
        await asyncio.sleep(0.6)
        return out
    assert run(go()).startswith("BACKGROUND JOB")
    assert enforce.fg_window("web") == 0.0


def test_foreground_calls_per_turn_are_capped():
    with enforce.turn("main", True):
        wins = [enforce.fg_window("run_shell") for _ in range(enforce.FG_MAX_CALLS + 3)]
    assert all(w > 0 for w in wins[:enforce.FG_MAX_CALLS])
    assert wins[enforce.FG_MAX_CALLS:] == [0.0] * 3
    # a fresh turn gets its own budget; the cap is shared by every slow tool, not per tool
    with enforce.turn("main", True):
        assert [enforce.fg_window(n) > 0 for n in ("ssh", "pass", "workers", "run_shell")] == [True] * 3 + [False]


def test_cap_cannot_be_raised_by_config(monkeypatch):
    for v in (0, -1, 99, "nonsense", None):
        monkeypatch.setitem(config.C, "tools", {"background_after_s": v})
        assert 0 < enforce.fg_window("memory") <= enforce.FG_MAX_S


def test_sub_brain_offers_no_builtin_tools():
    import inspect

    from aetheris import sub_brain
    body = inspect.getsource(sub_brain._turn_once)
    assert 'tools=[]' in body and '"WebSearch", "WebFetch"' in body.split("disallowed_tools=")[1][:60]
    assert not any(t.get("type", "").startswith("web_search") for t in brain_mod.TOOLS), "no in-call web search"


# ---------- 2. one gated, bundled owner channel ----------
class FakeBot:
    def __init__(self):
        self.sent = []

    async def deliver(self, text, urgency="normal", **kw):
        if not enforce.may_deliver():          # the same gate bot.deliver has (tested against the real one below)
            return enforce.bundle(text, urgency)
        self.sent.append(text)
        return [types.SimpleNamespace(id=1)]


def _reset_bundle():
    db.kv_set(enforce.BUNDLE_KV, [])
    db.kv_set(enforce.BUNDLE_LAST_KV, 0)


def test_real_deliver_bundles_outside_an_owner_turn(monkeypatch):
    from aetheris import bot as bot_mod
    _reset_bundle()
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    out = run(bot_mod.AetherisBot.deliver(b, "The nightly backup of the photo library finished.", "normal"))
    assert out and getattr(out[0], "bundled", False)
    assert [i["text"] for i in enforce.pending()] == ["The nightly backup of the photo library finished."]


def test_background_contexts_cannot_deliver_directly():
    assert not enforce.may_deliver()                      # no turn at all (events task, proactive loop, jobs)
    with enforce.turn("main", False):                     # a background turn
        assert not enforce.may_deliver()
    with enforce.turn("main", True) as st:
        assert enforce.may_deliver()
    assert not st.alive


def test_task_that_outlives_the_owner_turn_loses_the_right():
    async def go():
        seen = {}

        async def later():
            await asyncio.sleep(0.05)
            seen["may"] = enforce.may_deliver()
        with enforce.turn("main", True):
            t = asyncio.ensure_future(later())   # inherits the owner turn's context (like an adopted job)
            seen["during"] = enforce.may_deliver()
        await t
        return seen
    assert run(go()) == {"during": True, "may": False}


def test_owner_turn_of_classifies_system_input_as_background():
    assert enforce.owner_turn_of("what's up", "Discord DM")
    assert not enforce.owner_turn_of("(system) worker events", "Discord DM")
    assert not enforce.owner_turn_of("anything", "background: proactive loop")


def test_bundle_is_one_standalone_message_with_gap():
    _reset_bundle()
    bot = FakeBot()
    enforce.bundle(f"{config.OWNER}, the photo library backup finished at 03:10.", "normal")
    enforce.bundle("Done.", "normal")                     # bare: dropped
    enforce.bundle("The photo library backup finished at 03:10.", "normal")   # same after the name fix: deduped
    enforce.bundle("The weekly usage is at 40 percent of the cap.", "normal")
    run(enforce.flush(bot))
    assert len(bot.sent) == 1
    assert "• The photo library backup" in bot.sent[0] and "40 percent" in bot.sent[0]
    assert not bot.sent[0].startswith(config.OWNER)
    enforce.bundle("Another normal update arrived right after the last one.", "normal")
    run(enforce.flush(bot))
    assert len(bot.sent) == 1                             # the gap holds it
    enforce.bundle("The worker host is down and three agents stopped.", "urgent")
    run(enforce.flush(bot))
    assert len(bot.sent) == 2                             # urgent skips the gap, still one bundled message


def test_background_notify_goes_to_the_bundle(monkeypatch):
    _reset_bundle()
    sent = []

    class B:
        async def deliver(self, *a, **k):
            sent.append(a)
            return [types.SimpleNamespace(id=1)]
    b = Brain()
    b.bot = B()
    with enforce.turn("main", False):
        out = run(b._tool("notify", {"text": "The deploy of the web app finished cleanly.", "urgency": "normal"},
                          "main"))
    assert "bundled" in out and sent == []
    assert enforce.pending()


def test_guard_backstop_refuses_background_deliver_source():
    import inspect

    from aetheris import guard
    assert "enforce.may_deliver()" in inspect.getsource(guard.install_guard)


# ---------- 3. acting for an agent ----------
def test_on_behalf_reply_always_names_the_agent():
    with enforce.turn("main", True) as st:
        enforce.note_action("workers", {"action": "answer", "worker_id": "q0000", "text": "eu"})
        enforce.note_action("workers", {"action": "mark", "project": "TestProject", "text": "done"})
        enforce.note_action("workers", {"action": "list"})            # not on behalf
        assert "TestProject" in st.on_behalf and len(st.on_behalf) == 2
        out = enforce.presend("I answered the region question with eu.", [], check_claims=False)
        assert out.startswith("About ") and "TestProject" in out
        assert enforce.presend("TestProject is archived now, as you asked.", [], check_claims=False) == \
            "TestProject is archived now, as you asked."


def test_checked_tool_records_on_behalf_actions(monkeypatch):
    async def fake_run(self, name, inp, key):
        return "sent to w0001"
    monkeypatch.setattr(Brain, "_run_tool", fake_run)
    b = Brain()
    u = types.SimpleNamespace(name="workers", input={"action": "send", "worker_id": "w0001", "text": "go ahead"},
                              id="t")
    with enforce.turn("main", True) as st:
        run(b._checked_tool(u, "main", [], set()))
    assert st.on_behalf == ["w0001"]


# ---------- 4. pre-send check ----------
@pytest.mark.parametrize("text", ["Done.", "done", "OK!", "**Done.**", "Got it.", "All set.", "", "  "])
def test_bare_acks_are_dropped(text):
    assert enforce.presend(text, []) == ""


def test_leading_owner_name_is_stripped():
    n = config.OWNER
    for t in (f"{n}, the build is green per the log above.", f"Hey {n}: the build is green per the log above.",
              f"{n} — the build is green per the log above."):
        assert enforce.presend(t, [], check_claims=False) == "The build is green per the log above."


def test_unsupported_claim_removed_supported_kept():
    out = enforce.presend("I checked the host. The fix is deployed.", [])
    assert out == "I checked the host."
    assert enforce.presend("The fix is deployed.", []) == ""
    ev = ["deployed fix v2 to web: exit 0"]
    assert enforce.presend("The fix is deployed.", ev) == "The fix is deployed."


def test_turn_never_returns_bare_done(monkeypatch):
    msg = types.SimpleNamespace(type="text", text="Done.", model_dump=lambda **k: {"type": "text", "text": "Done."})

    async def create(**kw):
        return types.SimpleNamespace(content=[msg], stop_reason="end_turn")
    monkeypatch.setattr(brain_mod.llm, "create", create)
    b = Brain()
    b._load = lambda key: []
    b._save = lambda key, msgs: None
    b.context_block = lambda where, *a, **k: "<context/>"
    assert run(b._turn("main", "(system) events", "background", None)) == ""


def test_notify_text_is_fixed_before_it_is_sent(monkeypatch):
    got = []

    async def fake_run(self, name, inp, key):
        got.append(inp)
        return "delivered"
    monkeypatch.setattr(Brain, "_run_tool", fake_run)
    u = types.SimpleNamespace(name="notify", input={"text": f"{config.OWNER}, Done.", "urgency": "normal"}, id="t")
    out = run(Brain()._checked_tool(u, "main", [], set()))
    assert got == [] and out.startswith("(not sent")


# ---------- 5. the owner's "only these agents" rule ----------
def test_only_these_agents_blocks_every_start(monkeypatch):
    db.kv_set(enforce.AGENT_ONLY_KV, None)
    with enforce.turn("main", False):          # a background turn cannot set or loosen it
        assert enforce.set_agent_only("TestProject").startswith("ERROR")
    with enforce.turn("main", True):
        assert "TestProject" in enforce.set_agent_only("TestProject, w1234")
    enforce.check_agent_start("TestProject")
    enforce.check_agent_start("other", "w1234")
    with pytest.raises(enforce.AgentNotAllowed):
        enforce.check_agent_start("OtherProject", "w9999")
    from aetheris.workers import manager
    with pytest.raises(enforce.AgentNotAllowed):
        manager.create("OtherProject", "~/OtherProject", "builder", None, "task")
    with enforce.turn("main", False):
        assert enforce.set_agent_only("clear").startswith("ERROR")
    assert enforce.agent_only() == ["TestProject", "w1234"]
    with enforce.turn("main", True):
        enforce.set_agent_only("clear")
    enforce.check_agent_start("OtherProject")


def test_worker_start_path_calls_the_rule():
    import inspect

    from aetheris import workers
    src = inspect.getsource(workers.Worker._ensure_running)
    assert src.index("check_agent_start") < src.index("await self._start()")
    assert src.index("check_agent_start") < src.index("capacity_wait")


def test_a_message_to_an_agent_is_not_relabelled_or_stripped():
    """Live 12-27: "<owner>'s order: resume ..." sent to agents arrived as "About unifi-wan, aetheris: 's order: ...":
    the owner-name strip ate the possessive and the agent-context label (meant for the owner's chat) piled up."""
    from aetheris import config, enforce
    owner = config.OWNER
    text = f"{owner}'s order: resume and finish every open item on this project."
    assert enforce.presend(text, None, check_claims=False, agents=[]) == text
    assert enforce.strip_name(f"{owner}'s call: ship it").startswith(f"{owner}'s call")
    assert enforce.strip_name(f"{owner}, the build is done") == "The build is done"
    assert enforce.with_context("the build is done", ["proj"]) == "About proj: the build is done"


def test_fast_workers_actions_are_never_forced_into_the_background():
    """Live 12-28: after 3 slow calls every workers call became a background job and the turn ended, so a sweep of
    ~40 projects never finished. Quick workers actions keep the foreground window."""
    from aetheris import enforce
    with enforce.turn("main", True):
        for _ in range(10):
            assert enforce.fg_window("workers", {"action": "mark"}) > 0
            assert enforce.fg_window("workers", {"action": "send"}) > 0
        assert enforce.fg_window("ssh", {}) > 0
