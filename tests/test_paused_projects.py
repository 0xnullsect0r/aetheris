"""Offline: first-class paused projects. Pausing stops the workers but keeps the thread (marked, never archived),
persists resume info; the loop leaves it alone; the owner writing in the paused thread brings the worker back
(saved session resumed, or a fresh builder with the saved brief) with the message as its next instruction."""
LEGACY_RUNSTATE = True
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import discord  # noqa: E402

from aetheris import bot as bot_mod, config, db, proactive, threads  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402


class T(discord.Thread):
    def __init__(self, tid, name):   # no discord.Thread.__init__: a plain fake that passes isinstance
        self.id, self._name, self.parent_id, self.archived, self.sent = tid, name, 1, False, []
        self.last_message_id = None

    @property
    def name(self):
        return self._name

    async def edit(self, name=None, archived=None):
        if name:
            self._name = name

    async def send(self, text=None, **kw):
        self.sent.append((text, kw))


class FW(Worker):
    async def send(self, text):
        self.sent.append(text)
        self.set_status("running")

    async def stop(self):
        self.set_status("stopped")


def make(project="proj-x", turns=4):
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {})
    db.kv_set("paused_projects", {})
    db.kv_set("project_threads", {})
    t = T(500, project)
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, project, f"/tmp/{project}", "builder", str(uuid.uuid4()), 500,
          "suspended", time.time(), "Build the thing: original brief", turns)
    threads.set_thread(project, 500)
    m = Manager()
    w = FW(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.sent = []
    m.workers[wid] = w
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.chan = lambda n: None

    async def get_thread(tid):
        return t if tid == 500 else None
    b.get_thread = get_thread

    async def fetch_thread(tid):
        return (t, False) if tid == 500 else (None, True)
    b.fetch_thread = fetch_thread
    b.opened = []

    async def open_worker(kind, project, cwd, brief, thread_id):
        b.opened.append((kind, project, cwd, brief, thread_id))
        return "started builder"
    b.open_worker = open_worker

    async def ack(*a, **k):
        return None
    b._ack = ack
    b._wacks = {}
    return b, m, w, t


def run(m, coro):
    orig = bot_mod.manager
    bot_mod.manager = m
    try:
        return asyncio.run(coro)
    finally:
        bot_mod.manager = orig


def test_pause_keeps_the_thread_marks_it_and_saves_resume_info():
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    assert w.status == "stopped"
    assert t.name == "proj-x (paused)" and t.sent[-1][1].get("silent") is True and "<@" not in t.sent[-1][0]
    info = db.kv_get("paused_projects")["proj-x"]
    assert info["worker_id"] == w.id and info["cwd"] == "/tmp/proj-x" and info["session_id"] == w.session_id
    assert info["brief"].startswith("Build the thing")
    assert db.kv_get("project_state")["proj-x"]["state"] == "paused"


def test_message_in_paused_thread_resumes_the_worker_with_the_message():
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    msg = types.SimpleNamespace(id=42, content="pick it back up and fix the login bug", attachments=[], channel=t)
    b._connection = types.SimpleNamespace(user=None)
    out = run(m, b._handle_owner_message(msg))
    assert out is False                                           # answered later by the worker
    assert w.sent == ["pick it back up and fix the login bug"]     # delivered as its next instruction
    assert w.status == "running" and w.started_once                # resumed with --resume (same session)
    assert db.kv_get("project_state")["proj-x"]["state"] == "active"
    assert t.name == "proj-x"                                      # marker removed
    assert "proj-x" not in (db.kv_get("paused_projects") or {})


def test_resume_after_restart_reopens_the_stopped_worker_and_resumes_its_session():
    """Live finding: after a restart the paused (stopped) worker is not in memory and get_or_load skips stopped
    rows, so the resume fell through to a FRESH builder instead of resuming the saved session."""
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    m2 = Manager()                                                  # restart: nothing in memory
    sent = []

    async def fake_send(self, text):
        from aetheris import worker_sdk   # the Agent SDK session spec its start would run: resume, not a new id
        spec = worker_sdk.spec_for(self, "m", "", self.mcp_cfg_path(), None, self.started_once, False)
        sent.append((self.id, self.session_id, text, spec.get("resume") == self.session_id))
        self.set_status("running")
    orig = Worker.send
    Worker.send = fake_send
    try:
        out = run(m2, b.resume_project("proj-x", "continue please"))
    finally:
        Worker.send = orig
    assert b.opened == [] and "session resumed" in out, out          # no fresh builder
    assert sent == [(w.id, w.session_id, "continue please", True)]


def test_paused_project_whose_worker_is_gone_starts_a_fresh_builder_with_the_saved_brief():
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    db.ex("DELETE FROM workers")                                   # record gone (e.g. pruned)
    m.workers.clear()
    out = run(m, b.resume_project("proj-x", "carry on"))
    assert out == "started builder"
    kind, project, cwd, brief, tid = b.opened[0]
    assert kind == "builder" and cwd == "/tmp/proj-x" and tid == 500
    assert brief.startswith("Build the thing: original brief") and brief.endswith("carry on")


def test_paused_survives_restart_and_is_left_alone_by_the_loop_and_archiver():
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    db.ex("UPDATE workers SET status='suspended'")                 # even if something reopened the record
    a = proactive.Audit()
    lines = []

    async def fake_resume(*a_, **k):
        lines.append("RESUMED")
    orig = proactive._resume
    proactive._resume = fake_resume

    async def pc():
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": set()}

    async def ph(h):
        return True

    async def pv():
        return []
    try:
        a = asyncio.run(proactive.audit(Manager(), act=True, probe_worker_host_fn=pc, probe_host_fn=ph,
                                        pass_health_fn=pv))
    finally:
        proactive._resume = orig
    assert lines == [] and any("paused" in x for x in a.info), a.info
    # the auto-archiver never closes or deletes a paused thread
    archived = []
    b.project_threads = lambda: _list([t])

    async def arch(*x, **k):
        archived.append(x)
    b.archive_project_thread = arch
    b._thread_live = lambda tid: (["stopped"], False, False)
    orig_due = threads.due
    threads.due = lambda *x: True
    try:
        run(m, b.auto_archive())
    finally:
        threads.due = orig_due
    assert archived == []


async def _list(x):
    return x


def test_thread_audit_counts_paused_threads_as_paused_not_orphans():
    th = {"created": [], "with_agent": [], "no_agent": [], "waiting": [], "paused": ["Proj-B (paused)"],
          "should_archive": [], "duplicates": []}
    db.kv_set("thread_flags", [])
    a = proactive.Audit()
    proactive.thread_report(a, th)
    assert a.alerts == [] and any("1 paused (Proj-B (paused))" in x for x in a.info)


def _resume_spy(b, m):
    calls = []

    async def fake_send(self, text):
        calls.append((self.id, self.thread_id, text))
        self.set_status("running")
    return calls, fake_send


def test_start_under_another_name_for_a_paused_repo_resumes_it_in_its_own_thread():
    """Live incident: 'inis-online' was started next to the paused 'inisonline' (same repo). It got a NEW thread and
    a fresh agent. Now the start resumes the paused project: original thread, saved worker and session."""
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    calls, fake_send = _resume_spy(b, m)
    orig = Worker.send
    Worker.send = fake_send
    n = db.one("SELECT COUNT(*) c FROM workers")["c"]
    try:
        out = run(Manager(), bot_mod.AetherisBot.open_worker(b, "builder", "proj-x-online", "/tmp/proj-x", "keep going", None))
    finally:
        Worker.send = orig
    assert "session resumed" in out and b.opened == [], out
    assert calls == [(w.id, 500, "keep going")]                      # the saved worker, in the original thread
    assert db.one("SELECT COUNT(*) c FROM workers")["c"] == n          # no new agent
    assert threads.canonical("proj-x-online") == "proj-x"             # the new name now maps to the project
    assert db.kv_get("project_state")["proj-x"]["state"] == "active" and t.name == "proj-x"


def test_same_name_start_of_a_paused_project_resumes_the_saved_session():
    """Live incident (third project): same name, so the paused thread was reused, but a NEW worker started instead of
    the saved session, and the project stayed marked paused while it ran."""
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    calls, fake_send = _resume_spy(b, m)
    orig = Worker.send
    Worker.send = fake_send
    try:
        run(Manager(), bot_mod.AetherisBot.open_worker(b, "builder", "proj-x", "/tmp/proj-x", "resume", None))
    finally:
        Worker.send = orig
    assert calls and calls[0][0] == w.id and db.kv_get("project_state")["proj-x"]["state"] == "active"


def test_thread_id_is_read_from_the_db_so_a_live_worker_can_be_reattached():
    b, m, w, t = make()
    db.ex("UPDATE workers SET thread_id=777 WHERE id=?", w.id)
    assert w.thread_id == 777                                           # no restart needed
    w.thread_id = 500
    assert db.one("SELECT thread_id FROM workers WHERE id=?", w.id)["thread_id"] == 500


def test_resume_uses_the_saved_thread_id_and_unarchives_it_never_a_name_lookup():
    """Tonight: the paused thread was renamed and the project key changed; resume must still land in the saved
    canonical thread (by id), unarchived, with the '(paused)' label stripped."""
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    assert db.kv_get("paused_projects")["proj-x"]["thread_id"] == 500
    t.archived = True
    db.kv_set("project_threads", {})                      # the name mapping is gone
    fetched = []

    async def fetch_thread(tid):
        fetched.append(tid)
        t.archived = False
        return (t if tid == 500 else None), tid != 500
    b.fetch_thread = fetch_thread
    calls, fake_send = _resume_spy(b, m)
    orig = Worker.send
    Worker.send = fake_send
    try:
        run(Manager(), b.resume_project("proj-x", "go"))
    finally:
        Worker.send = orig
    assert fetched == [500] and not t.archived and t.name == "proj-x"
    assert calls[0][1] == 500 and db.kv_get("project_threads")["proj-x"] == 500


def test_resume_adopts_an_open_worker_in_the_repo_instead_of_reopening_a_second():
    """Tonight (a third project): a fresh worker had already been started in the repo; the resume then reopened the
    saved one too, leaving two workers on one repo and thread."""
    b, m, w, t = make()
    run(m, b.pause_project("proj-x"))
    newer = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", newer, "proj-x", "/tmp/proj-x", "builder", str(uuid.uuid4()), 500,
          "suspended", time.time(), "t", 0)
    calls, fake_send = _resume_spy(b, m)
    orig = Worker.send
    Worker.send = fake_send
    try:
        run(Manager(), b.resume_project("proj-x", "go"))
    finally:
        Worker.send = orig
    assert [c[0] for c in calls] == [newer]
    assert db.one("SELECT status FROM workers WHERE id=?", w.id)["status"] == "stopped"   # not reopened
    assert db.one("SELECT COUNT(*) c FROM workers WHERE status NOT IN ('stopped','gone')")["c"] == 1
