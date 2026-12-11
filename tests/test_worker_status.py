"""Offline: the stored worker status says what is true. Root cause of 'every worker shows idle in the DB though
no process exists': Manager.load() wrote 'idle' for every open worker at startup (no process survives a
restart), suspend() wrote 'idle' after killing the process, and a process ending between turns left 'idle'."""
import asyncio
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import db  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402


def add(status, turns=1):
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "p", "/tmp/p", "builder", str(uuid.uuid4()), 1, status, time.time(),
          "t", turns)
    return wid


def st(wid):
    return db.one("SELECT status FROM workers WHERE id=?", wid)["status"]


def test_load_marks_processless_workers_suspended_not_idle():
    db.ex("DELETE FROM workers")
    idle, running, new, stopped = add("idle"), add("running"), add("new", 0), add("stopped")
    Manager().load()
    assert st(idle) == "suspended" and st(running) == "suspended" and st(stopped) == "stopped"
    assert st(new) == "new"                      # never launched: keeps --session-id, not --resume
    assert Worker(db.one("SELECT * FROM workers WHERE id=?", idle)).started_once
    assert running in (db.kv_get("interrupted_workers", {}) or {})   # mid-turn ones are still resumed


class P:
    def __init__(self):
        self.returncode = None
        self.stdin = self

    def close(self):
        self.returncode = 0

    async def wait(self):
        return 0

    def terminate(self):
        self.returncode = -15


def test_suspend_writes_suspended():
    db.ex("DELETE FROM workers")
    w = Worker(db.one("SELECT * FROM workers WHERE id=?", add("idle")))
    w.proc = P()
    asyncio.run(w.suspend())
    assert st(w.id) == "suspended"
