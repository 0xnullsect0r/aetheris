"""Offline tests for project-thread archiving. Run: .venv/bin/python tests/test_threads.py"""
import asyncio
import os
import sys
import tempfile
import time
import types
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import db, threads  # noqa: E402


def test_canonical_and_reuse():
    # families come from config threads.families (tests/_setup.py: old-name|new-name -> new-name)
    assert threads.canonical("old-name-channel") == "new-name"
    assert threads.canonical("New-Name-laptop-install") == "new-name"
    assert threads.canonical("the-old-name") == "new-name"
    assert threads.canonical("widget") == "widget"
    db.kv_set("project_aliases", {"mail-relay": "new-name"})
    assert threads.canonical("mail-relay") == "new-name"
    threads.set_thread("new-name-x", 42)
    assert threads.thread_for("old-name-install-test") == 42
    assert threads.title("old-name-x") == "New Name" and threads.title("Widget") == "Widget"
    threads.forget_thread(42)
    assert threads.thread_for("new-name") is None


class FakeThread:
    def __init__(self, tid, name, msgs):
        self.id, self.name, self._m, self.deleted = tid, name, msgs, False
        self.created_at = datetime.now(timezone.utc)

    def history(self, limit=None, oldest_first=True):
        async def gen():
            for m in self._m:
                yield m
        return gen()

    async def delete(self):
        self.deleted = True


def _msg(i, who, text):
    return types.SimpleNamespace(id=i, created_at=datetime.now(timezone.utc), content=text, attachments=[], embeds=[],
                                 author=types.SimpleNamespace(display_name=who, bot=who == "Aetheris"))


def test_archive_and_search():
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result) "
          "VALUES('wabc','widget','/x','builder','s',77,'idle',?,'build the map view',3,'Shipped v1.2 to alpha')",
          time.time())
    t = FakeThread(77, "widget", [_msg(1, "Alex", "please fix the gps drift"), _msg(2, "Aetheris", "on it")])
    path = asyncio.run(threads.archive_thread(t))
    assert t.deleted and path.endswith("widget-77.md")
    md = open(path).read()
    assert "build the map view" in md and "Shipped v1.2" in md and "gps drift" in md
    assert "widget-77.md" in open(os.path.join(os.environ["AETHERIS_ARCHIVE"], "index.md")).read()
    assert db.one("SELECT status FROM workers WHERE id='wabc'")["status"] == "stopped"
    assert "widget-77.md" in threads.search("GPS drift")
    assert "no matches" in threads.search("zebra unicorn")
    assert "gps drift" in threads.read("widget-77.md")


def test_due():
    now = time.time()
    assert not threads.due(now - 99 * 3600, ["idle"], True, False)
    assert not threads.due(now - 99 * 3600, ["idle"], False, True)
    assert threads.due(now - 13 * 3600, ["idle"], False, False)
    assert not threads.due(now - 3600, ["idle"], False, False)
    assert threads.due(now - 3600, ["stopped", "stopped"], False, False)


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
