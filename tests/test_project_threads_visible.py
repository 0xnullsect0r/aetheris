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

    async def archive(t, note=""):
        archived.append(t.id)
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
    add_worker("shipped", 12)
    b, archived = make_bot([unfinished, finished])
    b._thread_live = lambda tid: (["idle"], False, False)
    orig = threads.due
    threads.due = lambda *a: True
    try:
        asyncio.run(b.auto_archive())
    finally:
        threads.due = orig
    assert archived == [12]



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
