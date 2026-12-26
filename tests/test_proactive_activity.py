"""Offline: the loop is genuinely proactive. Worker activity is visible while a turn runs (steps, last activity;
'turns' only counted finished turns, so a busy worker read 0), stalled agents are told apart from working ones,
a due promise raises an alert once, and working agents get a periodic silent progress line in their thread."""
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import bot as bot_mod, db, proactive, workers  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402


def row(status="running", turns=0):
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "proj-a", "/tmp/proj-a", "builder", str(uuid.uuid4()), 7, status,
          time.time(), "t", turns)
    return db.one("SELECT * FROM workers WHERE id=?", wid)


def test_steps_are_counted_and_persisted_during_a_turn():
    db.ex("DELETE FROM workers")
    w = Worker(row())
    for i in range(3):
        w.note_step(f"`Bash` step {i}", force=True)
    r = db.one("SELECT steps, last_step, last_activity FROM workers WHERE id=?", w.id)
    assert r["steps"] == 3 and r["last_step"] == "`Bash` step 2" and r["last_activity"]
    assert "3 steps this turn" in w.activity() and "step 2" in w.activity()
    assert "3 steps" in w.line(state="running")                      # visible although 0 turns finished
    assert Worker(db.one("SELECT * FROM workers WHERE id=?", w.id)).steps == 3   # survives a reload


def probes():
    async def pc():
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": set()}

    async def ph(h):
        return True

    async def pv():
        return []
    return dict(probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv)


def test_stalled_versus_working():
    """The legacy stall alert (stall.enabled false); with the stall detector on, see tests/test_stall.py."""
    from aetheris import config
    config.C.setdefault("stall", {})["enabled"] = False
    try:
        _stalled_versus_working()
    finally:
        config.C["stall"]["enabled"] = True


def test_with_the_stall_detector_a_silent_agent_is_left_to_it():
    from aetheris import config
    db.ex("DELETE FROM workers")
    db.kv_set("stall_told", [])
    db.kv_set("project_state", {})
    config.C.setdefault("stall", {})["enabled"] = True
    m = Manager()
    w = Worker(row())
    w.busy = True
    m.workers[w.id] = w
    w.last_activity = time.time() - proactive.STALL_S - 60
    a = asyncio.run(proactive.audit(m, act=True, **probes()))
    assert not any("looks stalled" in x for x in a.alerts)
    assert any("silent" in x and "stall check" in x for x in a.info), a.info


def _stalled_versus_working():
    db.ex("DELETE FROM workers")
    db.kv_set("stall_told", [])
    db.kv_set("project_state", {})
    m = Manager()
    w = Worker(row())
    w.busy = True
    m.workers[w.id] = w
    w.last_activity = time.time() - 5
    a = asyncio.run(proactive.audit(m, act=True, **probes()))
    assert any("working (" in x for x in a.info) and not any("stalled" in x for x in a.alerts)
    w.last_activity = time.time() - proactive.STALL_S - 60
    a = asyncio.run(proactive.audit(m, act=True, **probes()))
    assert any("looks stalled" in x and w.id not in x for x in a.alerts), a.alerts   # by thread name
    a = asyncio.run(proactive.audit(m, act=True, **probes()))
    assert not any("stalled" in x for x in a.alerts)                                   # told once


def test_due_promise_alerts_once():
    db.ex("DELETE FROM workers")
    db.ex("DELETE FROM promises")
    db.kv_set("promise_due_told", [])
    proactive.promise_add("Send the weekly backup report", time.time() - 60, "main")
    a = asyncio.run(proactive.audit(Manager(), act=True, **probes()))
    assert any("promise due now" in x and "weekly backup" in x for x in a.alerts), a.alerts
    a = asyncio.run(proactive.audit(Manager(), act=True, **probes()))
    assert not any("promise due now" in x for x in a.alerts)


def test_progress_note_is_periodic_silent_and_only_on_new_activity():
    db.ex("DELETE FROM workers")
    w = Worker(row())
    w.note_step("`Edit` app.py", force=True)
    sent = []

    class T:
        async def send(self, text=None, **kw):
            sent.append((text, kw))
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)

    async def get_thread(tid):
        return T()
    b.get_thread = get_thread
    assert asyncio.run(b.post_progress(w)) is True
    assert sent[0][0].startswith("-# ⏳ working: 1 steps") and sent[0][1]["silent"] is True
    assert asyncio.run(b.post_progress(w)) is False                  # too soon
    b._progress[w.id] = (0, w.steps)
    assert asyncio.run(b.post_progress(w)) is False                  # nothing new since the last note
    w.note_step("`Bash` pytest", force=True)
    assert asyncio.run(b.post_progress(w)) is True and len(sent) == 2
