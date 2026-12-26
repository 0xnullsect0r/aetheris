"""Offline: the owner's "Stop Aetheris" is a HARD kill of the main orchestrator's running turn (Brain.kill_turn via
control.stop_aetheris / POST /app/v1/control/hold action=stop): the turn task dies at once, its tool calls in flight
(inline and background jobs) are cancelled, its Claude Code CLI process is killed, nothing more is sent from it (no
progress, no reply, no API fallback), queued owner messages are dropped, background turns are skipped until the
owner writes again, and the owner's next message wakes a fresh turn. Worker agents are not touched."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import app_hub, config, control, db, hold, inbox, jobs, sub_brain  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402

OWNER_WHERE = "app chat"
REAL_SCHEDULE_PRECOMPACT = brain_mod.Brain.schedule_precompact
BG_WHERE = "background: worker events"


class Gate:
    def __init__(self):
        self.calls: list[dict] = []
        self.mode = "block"      # block | tool | reply

    async def dispatch(self, brain, key, text, where, on_progress, auto_ack, images):
        call = {"text": text, "where": where, "cancelled": False, "tool_cancelled": False, "sent": []}
        self.calls.append(call)
        if self.mode == "reply":
            return f"reply to: {text}"
        try:
            if self.mode == "tool":
                async def slow_tool():
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        call["tool_cancelled"] = True
                        raise
                    return "tool done"
                brain_mod.Brain._tool = lambda self, n, i, k: slow_tool()
                await brain._run_tool("run_shell", {"cmd": "sleep 30"}, key)
            else:
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            call["cancelled"] = True
            raise
        if on_progress:
            await on_progress("should never be sent")
        return "should never be sent"

    async def wait_calls(self, n):
        async def _w():
            while len(self.calls) < n:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(_w(), 3)
        return self.calls[n - 1]


@pytest.fixture
def env(monkeypatch):
    inb = dict(config.C.get("inbox") or {})
    inb["preempt_owner_turns"] = False     # queued owner messages (the queue mode) are what Stop drops here
    monkeypatch.setitem(config.C, "inbox", inb)
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()
    db.kv_set(hold.KV, {})
    emitted: list = []
    monkeypatch.setattr(app_hub, "emit", lambda *a, **k: emitted.append(a))
    monkeypatch.setattr(brain_mod.Brain, "schedule_precompact", lambda self, key, idle_s=20.0: None)
    monkeypatch.setattr(brain_mod.Brain, "schedule_compact", lambda self, key: None)
    monkeypatch.setattr(brain_mod.Brain, "_tool", brain_mod.Brain._tool)
    monkeypatch.setattr(brain_mod.av, "owner_back", lambda text: [])
    tools = config.C.setdefault("tools", {})
    monkeypatch.setitem(tools, "background_after_s", 0)
    g = Gate()

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        return await g.dispatch(self, key, text, where, on_progress, auto_ack, images)
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", fake_dispatch)
    yield g, brain_mod.Brain()
    db.kv_set(hold.KV, {})
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_stop_kills_owner_turn_now_and_sends_nothing(env):
    g, brain = env
    sent = []

    async def progress(t):
        sent.append(t)

    async def go():
        own = asyncio.create_task(brain.handle("main", "do the risky thing", OWNER_WHERE, progress))
        c = await g.wait_calls(1)
        r = await control.stop_aetheris(brain, "owner")
        assert r["killed"] and r["turns"] == 1
        assert c["cancelled"]
        assert await asyncio.wait_for(own, 2) == ""      # the owner's caller sends nothing
        assert "main" not in brain.turn_tasks and "main" not in brain.inflight
        return r
    r = run(go())
    assert sent == []
    assert "next message" in r["text"]
    assert any(a["action"] == "brain_killed" for a in db.q("SELECT action FROM audit ORDER BY id DESC LIMIT 5"))


def test_stop_aborts_tool_call_in_flight(env):
    g, brain = env
    g.mode = "tool"

    async def go():
        own = asyncio.create_task(brain.handle("main", "run it", OWNER_WHERE))
        c = await g.wait_calls(1)
        await asyncio.sleep(0.05)
        assert brain.tool_tasks.get("main")
        r = await brain.kill_turn("main")
        assert r["tools"] == 1
        assert await asyncio.wait_for(own, 2) == ""
        return c
    c = run(go())
    assert c["tool_cancelled"] and c["cancelled"]


def test_stop_cancels_background_job_of_the_orchestrator(env):
    g, brain = env

    async def go():
        async def long():
            await asyncio.sleep(30)
            return "late result"
        brain_mod.Brain._tool = lambda self, n, i, k: long()
        config.C["tools"]["background_after_s"] = 0.05
        out = await brain._run_tool("proxmox", {"method": "GET", "path": "/slow"}, "main")
        assert out.startswith("BACKGROUND JOB")
        (t,) = list(brain.tool_tasks["main"])
        r = await brain.kill_turn("main")
        assert r["tools"] == 1 and t.cancelled()
    run(go())


def test_after_stop_background_turns_skip_and_next_owner_message_wakes_fresh(env):
    g, brain = env

    async def go():
        own = asyncio.create_task(brain.handle("main", "first", OWNER_WHERE))
        await g.wait_calls(1)
        await control.stop_aetheris(brain, "owner")
        assert await own == ""
        assert hold.active() and hold.brain_stopped()
        g.mode = "reply"
        assert await brain.handle("main", "worker w1 finished", BG_WHERE) == ""   # skipped
        assert len(g.calls) == 1
        out = await brain.handle("main", "are you there?", OWNER_WHERE)
        assert out == "reply to: are you there?"
        assert not hold.active() and not hold.brain_stopped()
        assert await brain.handle("main", "worker w2 finished", BG_WHERE) == "reply to: worker w2 finished"
    run(go())


def test_stop_drops_queued_owner_messages(env):
    g, brain = env

    async def go():
        a = asyncio.create_task(brain.handle("main", "one", OWNER_WHERE))
        await g.wait_calls(1)
        b = asyncio.create_task(brain.handle("main", "two", OWNER_WHERE))
        await asyncio.sleep(0.05)
        assert inbox.pending("main") == 1
        r = await brain.kill_turn("main")
        assert r["dropped"] == 1
        assert await asyncio.wait_for(a, 2) == "" and await asyncio.wait_for(b, 2) == ""
        await asyncio.sleep(0.05)
        assert len(g.calls) == 1                         # nothing was re-read after the kill
    run(go())


def test_stop_with_nothing_running(env):
    g, brain = env
    r = run(control.stop_aetheris(brain, "owner"))
    assert r["killed"] is False and "nothing was running" in r["text"]


def test_killed_subscription_turn_never_falls_back_to_api(env, monkeypatch):
    g, brain = env
    # the subscription turn: blocked until killed; then the CLI death would look like Unavailable
    monkeypatch.setattr(sub_brain, "enabled", lambda: True)
    api_calls = []

    async def sub_turn(brain_, key, *a, **k):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise sub_brain.Unavailable("CLIConnectionError: process killed")
    monkeypatch.setattr(sub_brain, "turn", sub_turn)

    async def api_turn(self, *a, **k):
        api_calls.append(a)
        return "api reply"
    monkeypatch.setattr(brain_mod.Brain, "_turn", api_turn)
    # the real dispatch (the fixture mocks it)
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", REAL_DISPATCH)

    async def go():
        own = asyncio.create_task(brain.handle("main", "x", OWNER_WHERE))
        await asyncio.sleep(0.05)
        await brain.kill_turn("main")
        return await asyncio.wait_for(own, 2)
    assert run(go()) == ""
    assert api_calls == []


def test_kill_cli_kills_the_live_process():
    class P:
        returncode = None
        killed = False

        def kill(self):
            self.killed = True
    p = P()
    sub_brain._clients["main"] = type("C", (), {"_transport": type("T", (), {"_process": p})()})()
    try:
        assert sub_brain.kill_cli("main") and p.killed
        p.returncode = -9
        assert not sub_brain.kill_cli("main")
        assert not sub_brain.kill_cli("nobody")
    finally:
        sub_brain._clients.clear()


REAL_DISPATCH = brain_mod.Brain._dispatch_turn


def test_stop_cancels_shell_job_the_orchestrator_detached(env):
    g, brain = env

    async def go():
        async def long():
            await asyncio.sleep(30)
            return "late"
        out = await jobs.run("shell", "sleep 30", long(), "main", 600, True)
        assert out.startswith("BACKGROUND JOB")
        other = await jobs.run("shell", "other conv", long(), "dm-123", 600, True)
        assert other.startswith("BACKGROUND JOB")
        r = await brain.kill_turn("main")
        assert r["tools"] == 1
        live = [t for t in jobs._tasks.values() if not t.done()]
        assert len(live) == 1                            # the other conversation's job is untouched
        for t in live:
            t.cancel()
    run(go())


def test_background_false_means_auto_in_orchestrator_conversations():
    assert brain_mod._bg({"background": False}, "main") is None
    assert brain_mod._bg({"background": False}, "dm-123") is None
    assert brain_mod._bg({"background": False}, "worker:w1") is False
    assert brain_mod._bg({"background": True}, "main") is True
    assert brain_mod._bg({}, "main") is None


def test_waiting_background_turn_yields_lock_to_owner_batch(env):
    """A background turn queued on the lock must not run before an owner batch that is also queued on it (the
    drainer has already taken the batch out of _pending)."""
    g, brain = env

    async def go():
        lock = brain.locks.setdefault("main", asyncio.Lock())
        await lock.acquire()                       # e.g. a compaction holds the lock
        g.mode = "reply"
        bg = asyncio.create_task(brain.handle("main", "worker w1 finished", BG_WHERE))
        await asyncio.sleep(0.02)                  # the background turn is first in the lock's queue
        own = asyncio.create_task(brain.handle("main", "hello", OWNER_WHERE))
        await asyncio.sleep(0.02)
        lock.release()
        assert await asyncio.wait_for(own, 3) == "reply to: hello"
        assert await asyncio.wait_for(bg, 3) == "reply to: worker w1 finished"
    run(go())
    assert [c["text"] for c in g.calls] == ["hello", "worker w1 finished"]


def test_owner_message_cuts_idle_precompaction(env, monkeypatch):
    g, brain = env
    monkeypatch.setattr(brain_mod.Brain, "schedule_precompact", REAL_SCHEDULE_PRECOMPACT)
    state = {"cut": False}

    async def slow_compact(key, timeout=300):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cut"] = True
            raise
        return True
    monkeypatch.setattr(sub_brain, "precompact", slow_compact)
    monkeypatch.setattr(sub_brain, "needs_precompact", lambda key: True)

    async def go():
        brain.schedule_precompact("main", idle_s=0)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if brain.__dict__.get("_precompact_tasks", {}).get("main"):
                break
        assert brain.locks["main"].locked()
        g.mode = "reply"
        out = await asyncio.wait_for(brain.handle("main", "hi", OWNER_WHERE), 2)
        assert out == "reply to: hi"
    run(go())
    assert state["cut"]


def _alive(pattern):
    import subprocess
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


async def _gone(pattern, within=3.0):
    for _ in range(int(within / 0.05)):
        if not _alive(pattern):
            return True
        await asyncio.sleep(0.05)
    return False


def test_killable_remote_command_dies_with_its_children_on_abort():
    """Killing our ssh client doesn't stop the remote command; the kill command must take its whole group."""
    from aetheris import host

    async def go():
        wrapped, kill = host.killable("sleep 31.7 & sleep 31.7; echo late")
        p = await asyncio.create_subprocess_exec("bash", "-c", wrapped, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        for _ in range(50):
            await asyncio.sleep(0.05)
            if _alive("sleep 31.7"):
                break
        p.kill()                                   # our end goes away; the "remote" command keeps running
        await p.wait()
        await asyncio.sleep(0.1)
        assert _alive("sleep 31.7")
        await host.abort_remote(["bash", "-c"], kill)
        assert await _gone("sleep 31.7")
    run(go())


def test_killable_keeps_output_and_exit_code():
    from aetheris import host

    async def go():
        wrapped, _ = host.killable("echo hi; exit 7")
        p = await asyncio.create_subprocess_exec("bash", "-c", wrapped, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        out, _ = await p.communicate()
        return p.returncode, out.decode()
    assert run(go()) == (7, "hi\n")


def test_local_shell_cancel_kills_the_whole_group(monkeypatch):
    from aetheris import host
    monkeypatch.setattr(config, "WORKER_HOST", "")

    async def go():
        t = asyncio.ensure_future(host.sh("sleep 32.3 & sleep 32.3", 60))
        for _ in range(50):
            await asyncio.sleep(0.05)
            if _alive("sleep 32.3"):
                break
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        assert await _gone("sleep 32.3")
    run(go())


def test_stop_during_inline_wait_cancels_the_self_jobbed_call(env):
    """run_shell/ssh go through jobs.run, which waits inline for INLINE_S before detaching: a Stop in that window
    must cancel the real call, not leave it running untracked."""
    g, brain = env
    state = {"cancelled": False}

    async def go():
        async def long():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise
            return "late"
        brain_mod.Brain._tool = lambda self, n, i, k: jobs.run("ssh", "sleep", long(), k, 600, None)
        config.C["tools"]["background_after_s"] = 5
        t = asyncio.ensure_future(brain._run_tool("ssh", {"host": "web", "command": "sleep 30"}, "main"))
        await asyncio.sleep(0.1)
        r = await brain.kill_turn("main")
        assert r["tools"] == 1
        await asyncio.sleep(0.05)
        assert t.done()
    run(go())
    assert state["cancelled"]


def test_brain_tool_commands_get_a_brain_pidfile_and_the_forced_stop_kills_only_those():
    """A hard-killed brain can't abort its remote commands: the control service runs kill_brain_tools_cmd on the
    hosts. Only the orchestrator's own commands (BRAIN_TOOL) are marked; agents' commands are left alone."""
    from aetheris import host

    async def go():
        tok = host.BRAIN_TOOL.set(True)
        try:
            brain_cmd, _ = host.killable("sleep 33.1 & sleep 33.1; echo late")
        finally:
            host.BRAIN_TOOL.reset(tok)
        agent_cmd, agent_kill = host.killable("sleep 33.2; echo agent")
        assert host.BRAIN_PIDFILE in brain_cmd and host.BRAIN_PIDFILE not in agent_cmd
        ps = [await asyncio.create_subprocess_exec("bash", "-c", c, stdout=asyncio.subprocess.DEVNULL,
                                                   start_new_session=True) for c in (brain_cmd, agent_cmd)]
        for _ in range(60):
            await asyncio.sleep(0.05)
            if _alive("sleep 33.1") and _alive("sleep 33.2"):
                break
        p = await asyncio.create_subprocess_exec("bash", "-c", host.kill_brain_tools_cmd(),
                                                 stdout=asyncio.subprocess.PIPE)
        out, _ = await p.communicate()
        assert out.split()
        assert await _gone("sleep 33.1")
        assert _alive("sleep 33.2")                     # an agent's command keeps running
        await host.abort_remote(["bash", "-c"], agent_kill)
        assert await _gone("sleep 33.2")
        for x in ps:
            try:
                x.kill()
            except ProcessLookupError:
                pass
    run(go())
