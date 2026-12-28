"""Offline: the owner hears about milestones and completions, timed pauses end by themselves, and cancelling a
promise surfaces the memories that still state it. Each test replays a real case from 2026-12-12."""
LEGACY_ARCHIVE_SETUP = True
LEGACY_RUNSTATE = True
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import availability as av, bot as bot_mod, brain as brain_mod, db, proactive, threads  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402


def _bot_with_worker(project="proj-m"):
    db.ex("DELETE FROM workers")
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, project, "/tmp/m", "builder", str(uuid.uuid4()), 5, "running",
          time.time(), "t", 1)
    m = Manager()
    w = Worker(db.one("SELECT * FROM workers WHERE id=?", wid))
    m.workers[wid] = w
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    sent, reported = [], []

    class T:
        async def send(self, text=None, **kw):
            sent.append(text)

    async def get_thread(tid):
        return T()
    b.get_thread = get_thread

    async def report(event, urgency="normal", **k):
        reported.append((event, urgency))
        return "dm"
    b.report_to_main = report
    return b, m, w, sent, reported


def _run(m, coro):
    orig = bot_mod.manager
    bot_mod.manager = m
    try:
        return asyncio.run(coro)
    finally:
        bot_mod.manager = orig


def test_low_urgency_milestone_note_reaches_the_main_conversation():
    """Real case (23:35-23:51): four milestone notes (an app release, a route planner running end to end, a repo
    push, a mod release) were posted only in their threads: tell_owner defaults to 'low' and low notes stopped there."""
    b, m, w, sent, reported = _bot_with_worker()
    threads.open_thread(5)
    _run(m, b.worker_note(w.id, "Blindspot milestone: the app now runs end to end on a Google-free emulator.", "low"))
    assert reported and reported[0][1] == "normal" and "MILESTONE" in reported[0][0]
    assert w.id not in reported[0][0]                                  # by thread name, not worker id
    _run(m, b.worker_note(w.id, "still polling the upload", "low"))
    assert len(reported) == 2 and reported[1][1] == "low"              # plain notes reach it too, as low


def test_done_without_telling_the_owner_raises_an_alert_once():
    db.kv_set("done_notices", {})
    proactive.mark_project("ghost-kit", "done")
    proactive.mark_project("proj-y", "done")
    assert proactive.done_notices_due() == []                          # not yet: give the main context time
    dn = db.kv_get("done_notices")
    for k in dn:
        dn[k] -= proactive.DONE_NOTICE_S + 1
    db.kv_set("done_notices", dn)
    due = proactive.done_notices_due()
    assert "proj-y" in due and proactive.done_notices_due() == []   # alerted once


def test_dm_mentioning_a_project_clears_its_done_notice():
    db.kv_set("done_notices", {})
    proactive.mark_project("alpha-tool", "done")
    assert proactive.done_notices_seen("FYI: alpha-tool is finished and released.") == ["alpha-tool"]
    assert (db.kv_get("done_notices") or {}) == {}


def test_timed_pause_ends_by_itself():
    """Real case: a game project was paused 'until Dec 13 00:00' (a memory note) but the project state had no end
    time, so it stayed paused for good."""
    proactive.mark_project("game-x", "paused", until=time.time() - 5)
    proactive.mark_project("forever-x", "paused")
    ended = proactive.pauses_ended()
    assert "game-x" in ended and "forever-x" not in ended


def test_mark_paused_until_parses_the_end_time():
    assert brain_mod.GROUPED["workers"]({"action": "mark", "project": "p", "text": "paused until 2026-12-13T00:00"}) \
        == ("mark_project", {"project": "p", "state": "paused", "until": "2026-12-13T00:00"})
    assert brain_mod.GROUPED["workers"]({"action": "mark", "project": "p", "text": "Paused"})[1]["state"] == "paused"


def test_dropping_a_promise_surfaces_memories_that_still_state_it():
    """Real case: three promises ('dispatch ... at 7:00 AM Sun Dec 13') were dropped at 23:11, but three
    memories still said '7:00 AM dispatch' and kept resurfacing."""
    db.ex("DELETE FROM memories")
    db.ex("DELETE FROM promises")
    av.remember("fact", "Owner 2026-12-12 FINAL app plan: dispatch the Aetheris agent at 7:00 AM Sun Dec 13 "
                        "to build the Android and web app.", None)
    av.remember("pref", "The owner likes short replies.", None)
    pid = proactive.promise_add("At 7:00 AM Sun Dec 13 dispatch the Aetheris app agent to build it", None, "main")
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b.bot = types.SimpleNamespace()
    out = asyncio.run(b._run_tool("memory", {"action": "resolve", "id": pid, "text": "the owner cancelled it: already running",
                                            "kind": "dropped", "expires": None, "mode": None, "start": None,
                                            "end": None, "rrule": None, "duration_minutes": None,
                                            "break_through": None}, "main"))
    assert out.startswith("resolved. These active memories") and "7:00 AM" in out and "short replies" not in out
