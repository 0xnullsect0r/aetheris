"""Offline: the owner's hold ("Stop Aetheris"). The KV flag and stop-directives turn it on; clear() turns it off
and ends the directives that put it on. While on: Worker.send refuses (hold.Held) unless the owner themself is
writing (owner_override), the proactive tick only reports (audit act=False, nothing sent), the governor starts and
resumes nothing, failover resumes nothing (and on the standby resumes at most workers.max_agents_standby), a crashed
agent is not quick-restarted, and the brain's own turn never inherits an owner override."""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, failover, governor, hold, proactive, workers  # noqa: E402


def _directive(text, start=None, end=None, active=1):
    return db.ex("INSERT INTO memories(kind,text,start_ts,end_ts,created,active) VALUES('directive',?,?,?,?,?)",
                 text, start, end, time.time(), active)


def _active_directive_ids():
    return [r["id"] for r in db.q("SELECT id FROM memories WHERE kind='directive' AND active=1")]


def _audits(action):
    return [r["detail"] for r in db.q("SELECT detail FROM audit WHERE action=?", action)]


@pytest.fixture(autouse=True)
def _clean():
    db.kv_set(hold.KV, {})
    db.ex("DELETE FROM memories WHERE kind='directive'")
    yield
    db.kv_set(hold.KV, {})
    db.ex("DELETE FROM memories WHERE kind='directive'")


# ---------- the flag, the directive regex, clear() ----------
def test_off_by_default():
    st = hold.state()
    assert st["active"] is False and st["source"] == "" and not hold.active()
    assert hold.blocks("anything") is None
    hold.check("anything")   # no raise


def test_flag_on_and_off():
    st = hold.set_hold("owner", "going to bed")
    assert st["active"] and st["source"] == "flag" and st["reason"] == "going to bed" and hold.active()
    msg = hold.blocks("starting w1")
    assert msg and "going to bed" in msg and "starting w1" in msg
    with pytest.raises(hold.Held):
        hold.check("starting w1")
    st = hold.clear("owner")
    assert not st["active"] and not hold.active() and hold.blocks("x") is None


@pytest.mark.parametrize("text", [
    "stop everything",
    "Stop all agents now",
    "stop all work please",
    "hold everything until tomorrow",
    "no proactive messages",
    "no worker starts",
    "no agent resumes",
    "no other agents may start",
    "no agent should start",
    "stop everything; no proactive messages or worker starts until he says go",
])
def test_stop_regex_matches(text):
    assert hold.STOP_RX.search(text), text


@pytest.mark.parametrize("text", [
    "don't stop the build", "everything is fine", "proactive messages are fine", "workers start at 9",
    "unstoppable", "stop allowing guests",
])
def test_stop_regex_ignores(text):
    assert not hold.STOP_RX.search(text), text


def test_directive_turns_hold_on_and_clear_ends_it():
    other = _directive("reply in English")
    d = _directive("stop everything; no proactive messages or worker starts until he says go")
    st = hold.state()
    assert st["active"] and st["source"] == "directive" and st["directive_ids"] == [d]
    assert "stop everything" in st["reason"]
    with pytest.raises(hold.Held):
        hold.check("starting w1")
    st = hold.clear("owner", "go")
    assert not st["active"]
    assert _active_directive_ids() == [other]          # only the matching directive was ended
    assert not hold.active()


def test_clear_ends_directives_even_when_flag_was_the_source():
    hold.set_hold("owner")
    d = _directive("hold everything")
    assert hold.state()["source"] == "flag" and hold.state()["directive_ids"] == [d]
    hold.clear("owner")
    assert d not in _active_directive_ids() and not hold.active()


def test_directive_window_respected():
    now = time.time()
    _directive("stop everything", end=now - 60)       # expired
    _directive("stop everything", start=now + 3600)   # not yet
    _directive("stop everything", active=0)           # inactive
    assert not hold.active()
    future = _active_directive_ids()
    hold.clear("owner")
    assert sorted(_active_directive_ids()) == sorted(future)   # out-of-window directives are left alone


def test_from_directives_off(monkeypatch):
    _directive("stop everything")
    cfg = dict(config.C.get("hold") or {})
    monkeypatch.setitem(config.C, "hold", {**cfg, "from_directives": False})
    assert not hold.active()
    hold.set_hold("owner")
    assert hold.active()


def test_owner_override_scoped():
    hold.set_hold("owner")
    assert not hold.overridden()
    with hold.owner_override():
        assert hold.overridden() and hold.blocks("x") is None
        hold.check("x")
    assert not hold.overridden() and hold.blocks("x")


# ---------- Worker.send ----------
def _row(**kw):
    r = dict(id="wh01", project="holdproj", cwd="/tmp", kind="builder",
             session_id="0123abcd-0000-0000-0000-000000000000", thread_id=1, task="t", turns=0, status="new")
    r.update(kw)
    return r


class _Reached(Exception):
    pass


def _send_reaches_start(w):
    async def ensure_running():
        raise _Reached()
    w.ensure_running = ensure_running

    async def go():
        await w.send("hello")
    asyncio.run(go())


def test_worker_send_refused_on_hold(monkeypatch):
    monkeypatch.setattr(workers, "is_archived", lambda p: False)
    w = workers.Worker(_row())
    hold.set_hold("owner", "stop")
    with pytest.raises(hold.Held):
        _send_reaches_start(w)


def test_worker_send_allowed_with_owner_override(monkeypatch):
    monkeypatch.setattr(workers, "is_archived", lambda p: False)
    monkeypatch.setattr(workers, "_room_turn", lambda wid: None)
    w = workers.Worker(_row())
    hold.set_hold("owner", "stop")

    async def go():
        async def ensure_running():
            raise _Reached()
        w.ensure_running = ensure_running
        with hold.owner_override():
            await w.send("hello")
    with pytest.raises(_Reached):
        asyncio.run(go())


def test_worker_send_allowed_off_hold(monkeypatch):
    monkeypatch.setattr(workers, "is_archived", lambda p: False)
    monkeypatch.setattr(workers, "_room_turn", lambda wid: None)
    w = workers.Worker(_row())
    with pytest.raises(_Reached):
        _send_reaches_start(w)


# ---------- quick restart in _read_loop ----------
def _crash_worker(monkeypatch):
    db.ex("DELETE FROM workers WHERE id='wh02'")
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES('wh02','holdproj','/tmp','builder','0123abcd-0000-0000-0000-000000000002',1,'running',?,'t',0)",
          time.time())
    w = workers.Worker(_row(id="wh02", status="running"))
    w.started_at = time.time()          # died right after start: a quick-restart candidate
    w.busy = True
    w.last_input = "do the thing"
    w.proc = type("P", (), {"stdout": object(), "returncode": 1, "pid": 1})()
    sent = []

    async def read_stream(proc):
        return 1, "boom", None
    w._read_stream = read_stream

    async def send(text, images=None):
        sent.append(text)
    w.send = send

    async def no_sleep(*a, **k):
        return None
    monkeypatch.setattr(workers.asyncio, "sleep", no_sleep)

    class Sink:
        exits = []

        async def worker_exit(self, w_, rc, err):
            self.exits.append(rc)
    monkeypatch.setattr(workers.manager, "sink", Sink())
    from aetheris import events, groups
    monkeypatch.setattr(events, "worker_exited", lambda *a, **k: None)
    room_exits = []
    monkeypatch.setattr(groups, "on_worker_exit", lambda w_: room_exits.append(w_.id))
    w._room_exits = room_exits
    return w, sent


def test_quick_restart_skipped_on_hold(monkeypatch):
    w, sent = _crash_worker(monkeypatch)
    hold.set_hold("owner")
    assert w.should_quick_restart(1)
    asyncio.run(w._read_loop())
    assert sent == [] and w._quick_retries == 0
    assert any("wh02" in d for d in _audits("quick_restart_held"))


def test_room_told_when_held_quick_restart_skipped(monkeypatch):
    w, sent = _crash_worker(monkeypatch)
    hold.set_hold("owner")
    asyncio.run(w._read_loop())
    assert sent == []
    assert w._room_exits == ["wh02"]


def test_quick_restart_runs_off_hold(monkeypatch):
    w, sent = _crash_worker(monkeypatch)
    asyncio.run(w._read_loop())
    assert sent == ["do the thing"] and w._quick_retries == 1
    assert w._room_exits == []      # the restart re-sends the room turn: the room isn't told it failed


# ---------- proactive.tick ----------
class _Bot:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        async def rec(*a, **k):
            self.calls.append(name)
            return ""
        return rec


def test_proactive_tick_report_only_on_hold(monkeypatch):
    seen = {}

    async def fake_audit(manager, act=True, **kw):
        seen["act"] = act
        return proactive.Audit()
    monkeypatch.setattr(proactive, "audit", fake_audit)

    async def no_reattach():
        return []
    monkeypatch.setattr(workers.manager, "reattach_detached", no_reattach, raising=False)
    hold.set_hold("owner", "bed")
    bot = _Bot()
    a = asyncio.run(proactive.tick(bot, use_llm=True))
    assert isinstance(a, proactive.Audit)
    assert seen["act"] is False
    assert bot.calls == []    # nothing sent: no report_to_main, no nudges, no digests


# ---------- governor.loop ----------
def test_governor_loop_skips_resume_and_drain_on_hold(monkeypatch):
    calls = []

    async def arec(name):
        calls.append(name)

    async def refresh():
        calls.append("refresh")
    monkeypatch.setattr(governor, "enabled", lambda: True)
    monkeypatch.setattr(governor, "refresh", refresh)
    monkeypatch.setattr(governor, "maybe_ask_priorities", lambda bot: calls.append("ask"))

    async def resume_at_green(bot, manager):
        calls.append("resume")

    async def drain(bot, manager):
        calls.append("drain")
    monkeypatch.setattr(governor, "resume_at_green", resume_at_green)
    monkeypatch.setattr(governor, "drain", drain)

    async def stop_sleep(*a, **k):
        raise asyncio.CancelledError()
    monkeypatch.setattr(governor.asyncio, "sleep", stop_sleep)

    def run():
        calls.clear()
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(governor.loop(None, None))
        return list(calls)

    hold.set_hold("owner")
    assert run() == ["refresh"]
    hold.clear("owner")
    assert run() == ["refresh", "ask", "resume", "drain"]


# ---------- failover._resume_moved ----------
class _W:
    def __init__(self, wid):
        self.id, self.project, self.status = wid, f"proj-{wid}", "suspended"
        self.sent = []

    async def send(self, text, images=None):
        self.sent.append(text)


class _M:
    def __init__(self, ids):
        self.workers = {i: _W(i) for i in ids}

    def get(self, wid):
        return self.workers.get(wid)


def test_resume_moved_nothing_on_hold(monkeypatch):
    monkeypatch.setattr(failover, "on_standby", lambda: False)
    m = _M(["a", "b"])
    hold.set_hold("owner")
    done = asyncio.run(failover._resume_moved(None, m, ["a", "b"], "go on", 0))
    assert done == [] and all(not w.sent for w in m.workers.values())
    assert _audits("failover_resume_held")


def test_resume_moved_capped_on_standby(monkeypatch):
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    monkeypatch.setattr(workers, "is_archived", lambda p: False)
    monkeypatch.setitem(config.C, "workers", {**(config.C.get("workers") or {}), "max_agents_standby": 2})
    ids = ["a", "b", "c", "d"]
    m = _M(ids)
    done = asyncio.run(failover._resume_moved(None, m, ids, "go on", 0))
    assert done == ["a", "b"]
    assert [w.id for w in m.workers.values() if w.sent] == ["a", "b"]


def test_resume_moved_uncapped_on_primary(monkeypatch):
    monkeypatch.setattr(failover, "on_standby", lambda: False)
    monkeypatch.setattr(workers, "is_archived", lambda p: False)
    monkeypatch.setitem(config.C, "workers", {**(config.C.get("workers") or {}), "max_agents_standby": 2})
    ids = ["a", "b", "c", "d"]
    assert asyncio.run(failover._resume_moved(None, _M(ids), ids, "go on", 0)) == ids


# ---------- brain._locked_turn ----------
def test_locked_turn_resets_owner_override(monkeypatch):
    from aetheris import brain as brain_mod
    b = brain_mod.brain
    seen = {}

    async def dispatch(key, text, where, on_progress, auto_ack, images):
        seen["overridden"] = hold.overridden()
        return "ok"
    monkeypatch.setattr(b, "_dispatch_turn", dispatch)
    monkeypatch.setattr(b, "needs_compact", lambda h: False)
    monkeypatch.setattr(b, "schedule_precompact", lambda k: None)
    monkeypatch.setattr(brain_mod.proactive, "capture_promises", lambda *a, **k: None)

    async def go():
        with hold.owner_override():
            # as Brain.handle runs it: in a child task (its own copy of the context)
            child = asyncio.get_running_loop().create_task(
                b._locked_turn("hold-test", "hi", "Discord DM", None, False, None, None))
            r = await child
            return r, hold.overridden()
    r, caller_still = asyncio.run(go())
    assert r == "ok" and seen["overridden"] is False
    assert caller_still is True    # the reset never leaks back into the owner's own context
