"""Offline: a restart never leaves a running worker with a dead thread stream. Workers cut off by a restart (their
process still runs on the worker host) get their output re-attached by tailing their session log: a catch-up of
what happened since the last relayed step, then live lines, handled like the normal stream."""
import asyncio
import json
import os
import shlex
import sys
import time
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import db, host, proactive, workers  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def line(t, kind, **msg):
    return json.dumps({"type": kind, "timestamp": iso(t), "message": msg})


class Sink:
    def __init__(self):
        self.notes, self.texts, self.tools, self.results = [], [], [], []

    async def worker_text(self, w, text):
        self.texts.append(text)

    async def worker_tools(self, w, lines):
        self.tools += lines

    async def worker_result(self, w, res, cost):
        self.results.append(res)

    async def worker_exit(self, w, rc, err):
        pass

    async def worker_system_note(self, w, text):
        self.notes.append(text)


def mk(status="running"):
    wid = "w" + uuid.uuid4().hex[:4]
    sid = str(uuid.uuid4())
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_activity) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, "relay-proj", "/tmp/r", "builder", sid, 9, status, time.time(), "t",
          2, time.time() - 600)
    return Worker(db.one("SELECT * FROM workers WHERE id=?", wid))


def test_orphan_relay_posts_a_catch_up_then_live_output_and_the_turn_end():
    db.ex("DELETE FROM workers")
    w = mk()
    now = time.time()
    catchup = "\n".join([
        line(now - 3600, "assistant", content=[{"type": "tool_use", "id": "a", "name": "Bash",
                                                "input": {"command": "old", "description": "before the restart"}}]),
        line(now - 300, "assistant", content=[{"type": "tool_use", "id": "b", "name": "Bash",
                                               "input": {"command": "pytest", "description": "run the tests"}}]),
        line(now - 200, "assistant", content=[{"type": "text", "text": "Tests pass; deploying next."}]),
    ])
    live = [line(now, "assistant", content=[{"type": "text", "text": "Deployed v2."}], stop_reason="end_turn")]
    sink = Sink()
    orig_sh, orig_argv, orig_sink = host.sh, host.argv, workers.manager.sink

    async def sh(cmd, timeout=60):
        if cmd.startswith("ls -t"):
            return 0, f"~/.claude/projects/x/{w.session_id}.jsonl\n"
        if cmd.startswith("tail -n "):
            return 0, catchup
        return 1, ""
    host.sh = sh
    host.argv = lambda cmd: ["bash", "-c", "printf '%s\\n' " + " ".join(shlex.quote(x) for x in live)]
    workers.manager.sink = sink
    try:
        out = asyncio.run(w.relay_orphan())
    finally:
        host.sh, host.argv, workers.manager.sink = orig_sh, orig_argv, orig_sink
    assert out == "relay ended"
    assert len(sink.notes) == 1 and "Reconnected after a restart" in sink.notes[0]
    assert "1 tool calls" in sink.notes[0] and "run the tests" in sink.notes[0] and "before the restart" not in sink.notes[0]
    assert "Tests pass; deploying next." in sink.notes[0]
    assert sink.texts == ["Deployed v2."] and sink.results == ["Deployed v2."]
    r = db.one("SELECT turns, last_result FROM workers WHERE id=?", w.id)
    assert r["turns"] == 3 and r["last_result"] == "Deployed v2."
    assert db.one("SELECT 1 FROM audit WHERE action='orphan_relay'")


def test_reattach_targets_only_orphans_and_is_idempotent():
    db.ex("DELETE FROM workers")
    m = Manager()
    orphan, quiet = mk(), mk(status="suspended")
    started = []

    async def fake_relay(self):
        started.append(self.id)
        await asyncio.sleep(0.2)
        return "relay ended"
    orig = Worker.relay_orphan
    Worker.relay_orphan = fake_relay
    try:
        async def go():
            first = m.reattach_orphans({orphan.session_id})
            again = m.reattach_orphans({orphan.session_id})
            await asyncio.sleep(0.05)
            return first, again
        first, again = asyncio.run(go())
    finally:
        Worker.relay_orphan = orig
    assert first == [orphan.id] and again == [] and started == [orphan.id]
    assert m.reattach_orphans(set()) == [] and m.reattach_orphans(None) == []


def test_tick_reattaches_orphans_and_never_resumes_a_relayed_one():
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {})
    m = Manager()
    w = mk()
    m.workers[w.id] = w

    async def fake_relay(self):
        await asyncio.sleep(5)
    orig = Worker.relay_orphan
    Worker.relay_orphan = fake_relay
    resumed = []
    orig_resume = proactive._resume

    async def no_resume(*a, **k):
        resumed.append(a)
    proactive._resume = no_resume

    async def pc():
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": {w.session_id}}

    async def ph(h):
        return True

    async def pv():
        return []
    try:
        async def go():
            a1 = await proactive.audit(m, act=True, probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv)
            a2 = await proactive.audit(m, act=True, probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv)
            for x in m.workers.values():
                t = getattr(x, "_relay_task", None)
                if t:
                    t.cancel()
            return a1, a2
        a1, a2 = asyncio.run(go())
    finally:
        Worker.relay_orphan = orig
        proactive._resume = orig_resume
    assert any("re-attached the output" in x and "relay-proj" in x for x in a1.actions), a1.actions
    assert any("re-attached after a restart" in x for x in a2.info) and resumed == []


def test_bot_has_the_relay_note_and_the_owner_note_as_separate_methods():
    """Live bug after merging the app backend: two bot methods were both called worker_note (the owner-note one
    takes urgency), so the relay's catch-up call raised TypeError and killed the relay task."""
    import inspect
    from aetheris import bot as bot_mod
    assert list(inspect.signature(bot_mod.AetherisBot.worker_system_note).parameters) == ["self", "w", "text"]
    assert "urgency" in inspect.signature(bot_mod.AetherisBot.worker_note).parameters
    src = inspect.getsource(Worker.relay_orphan)
    assert "sink.worker_system_note(" in src


def test_no_duplicate_messages_once_the_worker_runs_again():
    """Every worker message showed twice in the app after a restart: the session-log relay of a worker that
    was orphaned kept tailing after the worker got a new process. Starting the process ends the relay, a
    relayed line is dropped while our own process runs, and one event (by uuid) is handled once."""
    db.ex("DELETE FROM workers")
    w = mk()
    sink = Sink()
    orig_sink = workers.manager.sink
    workers.manager.sink = sink

    class P:
        returncode = None

        def kill(self):
            self.returncode = -9

    async def body():
        relay_proc = P()
        w._relay_proc = relay_proc
        w._relay_task = asyncio.create_task(asyncio.sleep(60))
        w.stop_relay()
        await asyncio.sleep(0)
        assert relay_proc.returncode == -9 and w._relay_task.cancelled()
        ev = {"type": "assistant", "uuid": "u-1", "message": {"content": [{"type": "text", "text": "Built 0.1.12."}]}}
        w.proc = P()                       # our own process is running
        await w._handle_event(dict(ev))                  # live stdout
        await w._handle_event(dict(ev), relayed=True)    # stale relay line: dropped
        await w._handle_event(dict(ev))                  # same uuid again: dropped
        await w._handle_event({**ev, "uuid": "u-2"})     # a new event: handled
    try:
        asyncio.run(body())
    finally:
        workers.manager.sink = orig_sink
    assert sink.texts == ["Built 0.1.12.", "Built 0.1.12."]


# ---- detached orphans (live 12-25: agents "orphaned by a restart, output lost" for an hour at load 150-200)
from test_detached_worker import FakeProc, env, header, mk as mk_detached  # noqa: E402,F401
from aetheris import config, stall as stall_mod  # noqa: E402
from aetheris.workers import KV_RUNNER_POS  # noqa: E402


class SlowLines:
    """stdout of an attach process on a loaded host: nothing for a while, then the lines fed to it."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()

    async def readline(self):
        return await self.q.get()


def test_reattach_on_a_slow_host_keeps_the_link_and_applies_the_late_header(env, monkeypatch):
    """The attach used to give up after 60 s without the runner's first line and count the agent as gone; the
    agent kept working, unseen, and the resync failed it again every 5 min. Now the link is kept (busy, so
    nothing writes a new turn into it or suspends it) and the header is applied when it arrives."""
    monkeypatch.setitem(config.C, "stall", {**(config.C.get("stall") or {}), "reattach_header_seconds": 0.05})
    w = mk_detached(env, "suspended")
    db.kv_set(KV_RUNNER_POS, {w.id: ["g7", 100]})
    proc = FakeProc([])

    async def go():
        proc.stdout = SlowLines()
        env["procs"].append(proc)
        ok = await w.reattach()
        then = (ok, w.busy, w.status, w.orphan_outcome, w.proc is proc, getattr(w, "_reattaching", False))
        proc.stdout.q.put_nowait((json.dumps(header("g7", 100, turn_open=False)) + "\n").encode())
        for _ in range(50):
            await asyncio.sleep(0)
        late = (w.busy, w.status, w.orphan_outcome)
        proc.stdout.q.put_nowait((json.dumps({"type": "aetheris_runner_exit", "rc": 0}) + "\n").encode())
        proc.stdout.q.put_nowait(b"")
        await w._reader
        return then, late
    then, late = asyncio.run(go())
    assert then == (True, True, "running", "pending", True, False)
    assert late == (False, "idle", "attached")
    assert db.one("SELECT 1 FROM audit WHERE action='runner_reattach_pending'")
    assert db.one("SELECT 1 FROM audit WHERE action='runner_reattach' AND detail LIKE '%late%'")


def test_late_header_of_an_agent_that_ended_marks_it_gone_for_a_resume(env, monkeypatch):
    monkeypatch.setitem(config.C, "stall", {**(config.C.get("stall") or {}), "reattach_header_seconds": 0.05})
    w = mk_detached(env, "suspended")
    proc = FakeProc([], rc=3)

    async def go():
        proc.stdout = SlowLines()
        env["procs"].append(proc)
        assert await w.reattach()
        proc.stdout.q.put_nowait((json.dumps({"type": "aetheris_runner", "gen": "g7", "alive": False,
                                              "rc": None}) + "\n").encode())
        proc.stdout.q.put_nowait(b"")
        await w._reader
    asyncio.run(go())
    assert w.orphan_outcome == "gone" and not w.busy and w.status == "exited"   # the audit resumes 'exited'
    assert db.one("SELECT 1 FROM audit WHERE action='runner_reattach_gone'")


def test_reattach_outcomes_gone_and_attached(env):
    w = mk_detached(env, "suspended")
    env["procs"].append(FakeProc([{"type": "aetheris_runner", "gen": "g5", "alive": False, "rc": 0}], rc=3))
    assert asyncio.run(w.reattach()) is False and w.orphan_outcome == "gone"
    env["procs"].append(FakeProc([header("g5", 0)], eof=False))

    async def go():
        ok = await w.reattach()
        w._reader.cancel()
        return ok
    w.last_activity = 0
    assert asyncio.run(go()) and w.orphan_outcome == "attached"
    assert time.time() - w.last_activity < 5       # fresh: never "idle 30 min" right after re-attaching


def test_suspend_idle_never_suspends_an_agent_mid_reattach():
    """Live 12-25 14:54 / 15:38: wc0f1 'suspended (idle)' in the same second its re-attach gave up: during the
    attach self.proc is the attach link, and suspend() stopped the detached agent on the host mid-turn."""
    m = Manager()
    w = mk(status="idle")
    m.workers[w.id] = w

    class Alive:
        returncode = None
    w.proc, w.busy, w.last_activity = Alive(), False, time.time() - 7200
    hit = []

    async def susp():
        hit.append(w.id)
    w.suspend = susp
    for flag in ("_reattaching", "_late_attach"):
        setattr(w, flag, True)
        asyncio.run(m.suspend_idle(1800))
        setattr(w, flag, False)
    assert hit == []
    asyncio.run(m.suspend_idle(1800))
    assert hit == [w.id]


class OW(Worker):
    async def send(self, text, images=None):
        self.sent.append(text)
        self.busy = True
        self.set_status("running")


def _orphan_world(outcome, attach=False, since=None):
    for t in ("workers", "kv", "audit", "questions"):
        db.ex(f"DELETE FROM {t}")
    config.C.setdefault("limbo", {})["enabled"] = False
    m = Manager()
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, "job-board", "/tmp/job-board", "builder", str(uuid.uuid4()), 9,
          "suspended", time.time(), "t", 3, "working on it")
    w = OW(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.sent = []
    m.workers[wid] = w
    db.kv_set(KV_RUNNER_POS, {wid: ["g1", 10]})
    if since:
        db.kv_set("orphan_since", {wid: since})

    async def fake_reattach():
        w.orphan_outcome = outcome
        if attach:
            class Alive:
                returncode = None
            w.proc = Alive()
            return True
        return False
    w.reattach = fake_reattach

    async def pc():
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": {w.session_id}}

    async def ph(h):
        return True

    async def pv():
        return []
    return m, w, dict(probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv)


def _quiet(monkeypatch, quiet=None, turn_open=None):
    async def q(sid):
        return quiet

    async def t(sid):
        return turn_open
    monkeypatch.setattr(proactive, "session_quiet_s", q)
    monkeypatch.setattr(proactive, "session_turn_open", t)


def test_orphan_whose_agent_ended_is_resumed_in_the_same_session_with_a_note(monkeypatch):
    _quiet(monkeypatch)
    posted = []
    monkeypatch.setattr(stall_mod, "report_owner", lambda lines: posted.append(list(lines)))
    m, w, pr = _orphan_world("gone")
    a = asyncio.run(proactive.audit(m, act=True, **pr))
    assert w.sent == [proactive.ORPHAN_NOTE], (w.sent, a.info, a.actions)
    assert "process ended" in w.sent[0] and "output since then was lost" in w.sent[0]
    assert any(x.startswith(f"resumed {w.id}") for x in a.actions)
    assert posted and any(x.startswith("job-board: cut off by a restart") and "resumed" in x for x in posted[0])


def test_orphan_still_running_is_reattached_and_reported_truthfully(monkeypatch):
    _quiet(monkeypatch)
    posted = []
    monkeypatch.setattr(stall_mod, "report_owner", lambda lines: posted.append(list(lines)))
    m, w, pr = _orphan_world("attached", attach=True)
    a = asyncio.run(proactive.audit(m, act=True, **pr))
    assert w.sent == [] and any("re-attached the agent in thread 'job-board'" in x for x in a.actions)
    assert posted and "re-attached" in posted[0][0]


def test_failed_reattach_is_not_reported_as_reattached(monkeypatch):
    _quiet(monkeypatch)
    m, w, pr = _orphan_world("failed")
    a = asyncio.run(proactive.audit(m, act=True, **pr))
    assert not any("re-attached" in x for x in a.actions)
    assert any("re-attaching after a restart failed" in x for x in a.info)


def test_orphan_not_in_interrupted_ages_and_is_resumed_after_the_grace(monkeypatch):
    """job-board / kit-app / soc2-tenancy were not mid-turn at the restart, so they had no interrupted record:
    their orphan age stayed 0 forever and they were never resumed. The age now counts from first seen."""
    _quiet(monkeypatch, quiet=60, turn_open=True)    # its log moved recently, a tool call open: not "quiet"
    m, w, pr = _orphan_world("failed")
    a = asyncio.run(proactive.audit(m, act=True, **pr))
    assert w.sent == [] and w.id in (db.kv_get("orphan_since") or {})
    m, w, pr = _orphan_world("failed", since=time.time() - proactive.ORPHAN_GRACE_S - 60)
    a = asyncio.run(proactive.audit(m, act=True, **pr))
    assert len(w.sent) == 1 and "orphaned" in w.sent[0], (a.info, a.actions)
