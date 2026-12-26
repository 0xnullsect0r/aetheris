"""bgtools: Brain._run_tool moves a tool call still running after tools.background_after_s to a background job
(jobs.adopt); the job row is finished and the notifier called when the task ends; never_background tools,
SELF_JOBBED tools and workers list/hold/stop always run inline. Brain._tool is mocked; fully offline."""
import _setup  # noqa: F401

import asyncio
import re

import pytest

from aetheris import brain as brain_mod
from aetheris import config, jobs
from aetheris.brain import SELF_JOBBED, Brain

AFTER = 0.2


@pytest.fixture
def env(monkeypatch):
    tools = dict(config.C.get("tools") or {})
    tools.update(background_after_s=AFTER, never_background=["memory", "notify", "job_status"])
    monkeypatch.setitem(config.C, "tools", tools)
    notified = []

    async def notifier(row):
        notified.append(row)
    monkeypatch.setattr(jobs, "_notifier", notifier)
    calls = []

    def make(delay, result="exit 0\nok", exc=None):
        async def fake_tool(self, name, inp, key):
            calls.append((name, inp, key))
            await asyncio.sleep(delay)
            if exc:
                raise exc
            return result
        monkeypatch.setattr(Brain, "_tool", fake_tool)
    return {"make": make, "calls": calls, "notified": notified}


def run(coro):
    return asyncio.run(coro)


def _jid(out: str) -> str:
    m = re.match(r"BACKGROUND JOB (j[0-9a-f]{6})", out)
    assert m, out
    return m.group(1)


def test_fast_call_stays_inline(env):
    env["make"](0.0, "quick result")
    out = run(Brain()._run_tool("web_fetch", {"url": "x"}, "dm"))
    assert out == "quick result"
    assert not env["notified"]


def test_slow_call_becomes_background_job_finished_and_notified(env):
    env["make"](0.6, "exit 0\nall good")

    async def go():
        t0 = asyncio.get_running_loop().time()
        out = await Brain()._run_tool("web_fetch", {"url": "http://example.invalid"}, "conv-1")
        waited = asyncio.get_running_loop().time() - t0
        jid = _jid(out)
        r = jobs.get(jid)
        assert r["status"] == "running" and r["kind"] == "web_fetch" and r["conv_key"] == "conv-1"
        assert "web_fetch" in r["label"] and "example.invalid" in r["label"]
        assert jid in jobs._tasks
        for _ in range(100):
            await asyncio.sleep(0.05)
            if env["notified"]:
                break
        return out, waited, jid
    out, waited, jid = run(go())
    assert out.startswith("BACKGROUND JOB")
    assert AFTER - 0.05 <= waited < 0.5        # returned after ~background_after_s, not after the 0.6 s tool
    r = jobs.get(jid)
    assert r["status"] == "done" and "all good" in r["output"] and r["finished"]
    assert jid not in jobs._tasks
    assert len(env["notified"]) == 1 and env["notified"][0]["id"] == jid


def test_background_tool_error_marks_job_failed(env):
    env["make"](0.4, exc=RuntimeError("boom"))

    async def go():
        out = await Brain()._run_tool("web_fetch", {}, "dm")
        jid = _jid(out)
        for _ in range(100):
            await asyncio.sleep(0.05)
            if env["notified"]:
                break
        return jid
    jid = run(go())
    r = jobs.get(jid)
    assert r["status"] == "failed" and "RuntimeError: boom" in r["output"]
    assert env["notified"] and env["notified"][0]["status"] == "failed"


def test_cancelled_background_job_is_not_notified(env):
    env["make"](5.0)

    async def go():
        jid = _jid(await Brain()._run_tool("web_fetch", {}, "dm"))
        assert jobs.cancel(jid)
        for _ in range(20):
            await asyncio.sleep(0.05)
            if jobs.get(jid)["status"] != "running":
                break
        return jid
    jid = run(go())
    assert jobs.get(jid)["status"] == "cancelled"
    assert not env["notified"]


@pytest.fixture
def legacy(env, monkeypatch):
    """tools.force_background off: the old exemptions (never_background, SELF_JOBBED, workers control actions)."""
    monkeypatch.setitem(config.C["tools"], "force_background", False)
    return env


@pytest.mark.parametrize("name", ["memory", "notify", "job_status", "run_shell", "ssh"])
def test_force_background_has_no_exemptions(env, name):
    env["make"](0.4, "late result")

    async def go():
        out = await Brain()._run_tool(name, {}, "dm")
        await asyncio.sleep(0.4)
        return out
    assert run(go()).startswith("BACKGROUND JOB")


def test_force_background_covers_workers_control(env):
    env["make"](0.4, "late result")

    async def go():
        out = await Brain()._run_tool("workers", {"action": "list"}, "dm")
        await asyncio.sleep(0.4)
        return out
    assert run(go()).startswith("BACKGROUND JOB")


def test_fast_exempt_tool_still_inline(env):
    env["make"](0.0, "quick")
    assert run(Brain()._run_tool("memory", {}, "dm")) == "quick"


def test_inline_cap_per_turn_backgrounds_the_rest(env, monkeypatch):
    """After tools.max_inline_per_turn calls in one turn, the next slow call is a job at once (not after 5 s)."""
    from aetheris.brain import TURN_KEY
    monkeypatch.setitem(config.C["tools"], "background_after_s", 5)
    monkeypatch.setitem(config.C["tools"], "max_inline_per_turn", 2)
    env["make"](0.3, "slowish")

    async def go():
        b = Brain()
        TURN_KEY.set("main")
        b._turn_tools = {"main": 0}
        outs = [await b._run_tool("web_fetch", {}, "main") for _ in range(3)]
        await asyncio.sleep(0.4)
        return outs, b._turn_tools["main"]
    outs, n = run(go())
    assert outs[0] == outs[1] == "slowish"
    assert outs[2].startswith("BACKGROUND JOB") and "already ran 2 tool calls" in outs[2]
    assert n == 3


def test_inline_cap_not_counted_outside_a_turn(env, monkeypatch):
    monkeypatch.setitem(config.C["tools"], "max_inline_per_turn", 1)
    env["make"](0.0, "quick")

    async def go():
        b = Brain()
        return [await b._run_tool("web_fetch", {}, "x") for _ in range(3)]
    assert run(go()) == ["quick"] * 3


@pytest.mark.parametrize("name", ["memory", "notify", "job_status"])
def test_never_background_tools_run_inline(legacy, name):
    env = legacy
    env["make"](0.3, "inline result")
    assert run(Brain()._run_tool(name, {}, "dm")) == "inline result"


def test_never_background_from_config_is_honoured(legacy, monkeypatch):
    env = legacy
    monkeypatch.setitem(config.C["tools"], "never_background", ["web_fetch"])
    env["make"](0.3, "inline result")
    assert run(Brain()._run_tool("web_fetch", {}, "dm")) == "inline result"


@pytest.mark.parametrize("name", sorted(SELF_JOBBED))
def test_self_jobbed_tools_run_inline(legacy, name):
    env = legacy
    env["make"](0.3, "inline result")
    assert run(Brain()._run_tool(name, {}, "dm")) == "inline result"


@pytest.mark.parametrize("action", ["list", "hold", "stop", "stop_all", "answer"])
def test_workers_control_actions_run_inline(legacy, action):
    env = legacy
    env["make"](0.3, "inline result")
    assert run(Brain()._run_tool("workers", {"action": action}, "dm")) == "inline result"


def test_workers_other_action_can_go_background(env):
    env["make"](0.5)

    async def go():
        out = await Brain()._run_tool("workers", {"action": "start", "task": "x"}, "dm")
        await asyncio.sleep(0.5)
        return out
    assert run(go()).startswith("BACKGROUND JOB")


def test_background_after_zero_disables(env, monkeypatch):
    monkeypatch.setitem(config.C["tools"], "background_after_s", 0)
    env["make"](0.4, "inline result")
    assert run(Brain()._run_tool("web_fetch", {}, "dm")) == "inline result"


def test_inline_exception_becomes_error_text(env):
    env["make"](0.0, exc=ValueError("bad"))
    assert run(Brain()._run_tool("web_fetch", {}, "dm")) == "ERROR: ValueError: bad"


def test_background_message_reports_actual_wait(env, monkeypatch):
    monkeypatch.setattr(jobs, "INLINE_S", 5.0)   # what a process started with the default config has
    env["make"](0.4)

    async def go():
        out = await Brain()._run_tool("web_fetch", {}, "dm")
        await asyncio.sleep(0.4)
        return out
    out = run(go())
    assert f"after {AFTER:g}s" in out, out


def test_brain_module_uses_jobs_adopt(env, monkeypatch):
    seen = {}

    def fake_adopt(kind, label, task, key, notify=True, after=None):
        seen.update(kind=kind, label=label, key=key)
        task.cancel()
        return "BACKGROUND JOB jdeadbe: fake"
    monkeypatch.setattr(brain_mod.jobs, "adopt", fake_adopt)
    env["make"](1.0)
    out = run(Brain()._run_tool("web_fetch", {"q": 1}, "k1"))
    assert out.startswith("BACKGROUND JOB") and seen == {"kind": "web_fetch", "label": 'web_fetch {"q": 1}', "key": "k1"}
