"""Offline tests: project threads stay visible to the owner. The owner is (re)added to live project threads
(Discord hides threads you are not a member of), and the quiet-thread cleanup never archives an unfinished project."""
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import discord  # noqa: E402
from aetheris import bot as bot_mod, db, proactive, threads  # noqa: E402


class Thread:
    def __init__(self, tid, member=False):
        self.id, self.name, self.member, self.added = tid, f"t{tid}", member, 0
        self.last_message_id = None
        self.created_at = types.SimpleNamespace(timestamp=lambda: time.time() - 999999)

    async def fetch_member(self, uid):
        if not self.member:
            raise discord.NotFound(types.SimpleNamespace(status=404, reason="nf"), "Unknown Member")
        return object()

    async def add_user(self, u):
        self.member, self.added = True, self.added + 1


def make_bot(ts):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    archived = []

    async def project_threads():
        return ts

    async def archive(t, note="", delete=True):
        archived.append((t.id, delete) if delete is False else t.id)
        return "/x"
    b.project_threads, b.archive_project_thread = project_threads, archive
    return b, archived


def add_worker(project, tid, status="idle"):
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,0)", "w" + uuid.uuid4().hex[:4], project, "/tmp/" + project, "builder",
          str(uuid.uuid4()), tid, status, time.time(), "t")


def test_owner_added_to_hidden_thread_once():
    t = Thread(5)
    b, _ = make_bot([t])
    assert asyncio.run(b.ensure_owner_in_thread(t)) is True and t.added == 1
    assert asyncio.run(b.ensure_owner_in_thread(t)) is False  # rate-limited re-check
    b._owner_thread_checked = {}
    assert asyncio.run(b.ensure_owner_in_thread(t)) is False and t.added == 1  # already a member
    assert db.one("SELECT 1 FROM audit WHERE action='thread_owner_added'")


def test_cleanup_skips_unfinished_projects():
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {"shipped": {"state": "done"}})
    unfinished, finished = Thread(11), Thread(12)
    add_worker("inis", 11)
    add_worker("shipped", 12, status="stopped")   # done AND no agent left: only then is it closed
    b, archived = make_bot([unfinished, finished])
    b._thread_live = lambda tid: (["idle"], False, False)
    orig = threads.due
    threads.due = lambda *a: True
    try:
        asyncio.run(b.auto_archive())
    finally:
        threads.due = orig
    assert archived == [(12, False)]        # closed, never deleted automatically


def test_paused_project_thread_is_never_auto_archived():
    """Two paused projects: pausing stopped every worker and marked the project 'waiting'; a minute later
    auto-archive deleted both threads. Paused (waiting) and active projects are now left alone."""
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {"paused-proj": {"state": "waiting"}, "busy-proj": {"state": "active"}})
    paused, busy = Thread(31), Thread(32)
    add_worker("paused-proj", 31, status="stopped")
    add_worker("busy-proj", 32, status="stopped")
    b, archived = make_bot([paused, busy])
    b._thread_live = lambda tid: (["stopped"], False, False)
    orig = threads.due
    threads.due = lambda *a: True
    try:
        asyncio.run(b.auto_archive())
    finally:
        threads.due = orig
    assert archived == []


def test_auto_archive_closes_instead_of_deleting():
    import inspect
    src = inspect.getsource(bot_mod.AetherisBot.auto_archive)
    assert 'delete=False' in src and "thread.delete" not in src



def test_thread_message_resumes_worker_dropped_from_memory():
    from aetheris.workers import Manager
    db.ex("DELETE FROM workers")
    add_worker("inis", 77)
    m = Manager()  # nothing in memory, as after an archive or before load
    w = m.by_thread(77)
    assert w is not None and w.thread_id == 77 and m.get(w.id) is w
    db.ex("UPDATE workers SET status='stopped'")
    assert Manager().by_thread(77) is None


def test_receipt_reaction_before_any_db_write():
    import inspect
    src = inspect.getsource(bot_mod.AetherisBot.on_message)
    assert src.index('self._ack(msg, "👀")') < src.index("self._track(msg)")


def test_db_does_not_fsync_every_commit():
    assert db.one("PRAGMA synchronous")[0] == 1  # NORMAL


def test_sweep_adds_owner_to_every_live_project_thread_without_pinging():
    """The owner saw only one thread: membership was only ensured for 'open projects'. The sweep covers every
    active thread under #projects and every thread a project/worker points at, via a member add (no mention)."""
    db.ex("DELETE FROM workers")
    in_projects, worker_elsewhere, unrelated, member = Thread(21), Thread(22), Thread(23), Thread(24, member=True)
    for t, parent in ((in_projects, 1), (worker_elsewhere, 2), (unrelated, 2), (member, 1)):
        t.parent_id = parent
    add_worker("proj-b", 22)
    sent = []

    async def no_send(*a, **k):
        sent.append(a)
    for t in (in_projects, worker_elsewhere, unrelated, member):
        t.send = no_send

    async def active_threads():
        return [in_projects, worker_elsewhere, unrelated, member]
    guild = types.SimpleNamespace(active_threads=active_threads)
    b, _ = make_bot([])
    b.chan = lambda name: types.SimpleNamespace(id=1, guild=guild) if name == "projects" else None
    added = asyncio.run(b.sweep_owner_threads())
    assert sorted(added) == ["t21", "t22"], added
    assert unrelated.added == 0 and member.added == 0 and sent == []   # no messages, so no mention/ping


def test_thread_start_notice_never_mentions_the_owner():
    import inspect
    src = inspect.getsource(bot_mod.AetherisBot.open_worker)
    assert "ensure_owner_in_thread(t)" in src and "silent=True, **QUIET" in src
    assert bot_mod.QUIET["allowed_mentions"].users is False
