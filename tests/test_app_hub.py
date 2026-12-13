"""Offline: the app's event hub. Off without a token (nothing stored); persisted vs live-only events; ids strictly
increase; paging and replay; 64 KB cuts; retention pruning; a slow subscriber is dropped, never waited on."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, db  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402


def setup_function(_f):
    config.APP_TOKEN = "app-test-token"
    db.ex("DELETE FROM app_events")
    hub.subs.clear()


def test_off_without_token_stores_nothing():
    config.APP_TOKEN = ""
    assert app_hub.emit("main", "message", {"text": "hi"}) is None
    assert db.one("SELECT COUNT(*) n FROM app_events")["n"] == 0


def test_persisted_and_live_events():
    a = app_hub.emit("main", "message", {"role": "user", "text": "hi"})
    d = app_hub.emit("main", "text_delta", {"block": 0, "text": "Hel"}, turn="t1")
    b = app_hub.emit("project:testproject", "turn_start", {"actor": "w1"}, turn="t2")
    assert a["id"] < b["id"] and "id" not in d and d["turn"] == "t1"
    assert "turn" not in a
    rows = db.q("SELECT kind FROM app_events ORDER BY id")
    assert [r["kind"] for r in rows] == ["message", "turn_start"]    # the delta is live-only
    evs, more = hub.page("main")
    assert [e["data"]["text"] for e in evs] == ["hi"] and not more


def test_paging_backwards():
    ids = [app_hub.emit("main", "notice", {"text": str(i), "level": "info"})["id"] for i in range(7)]
    evs, more = hub.page("main", limit=3)
    assert [e["id"] for e in evs] == ids[-3:] and more                  # newest, oldest first
    evs, more = hub.page("main", before=evs[0]["id"], limit=3)
    assert [e["id"] for e in evs] == ids[1:4] and more
    evs, more = hub.page("main", before=evs[0]["id"], limit=3)
    assert [e["id"] for e in evs] == ids[:1] and not more
    assert hub.since(ids[4]) == [hub.row(r) for r in db.q("SELECT * FROM app_events WHERE id>?", ids[4])]
    assert hub.count_since(ids[4]) == 2 and hub.max_id() == ids[-1]


def test_long_strings_are_cut():
    big = "x" * (app_hub.MAX_STR + 10)
    ev = app_hub.emit("main", "tool_call", {"input": {"command": big, "list": [big, 1, None]}})
    stored = hub.page("main")[0][0]["data"]
    assert len(stored["input"]["command"]) == app_hub.MAX_STR + len(app_hub.CUT_MARK)
    assert stored["input"]["list"][1:] == [1, None] and ev["data"] == stored
    out, hit = app_hub.cut("short")
    assert out == "short" and not hit


def test_retention_pruning():
    old = app_hub.emit("main", "notice", {"text": "old"})
    db.ex("UPDATE app_events SET ts=? WHERE id=?", time.time() - 91 * 86400, old["id"])
    new = app_hub.emit("main", "notice", {"text": "new"})
    assert hub.prune() == 1                                              # app.retention_days default 90
    assert [e["id"] for e in hub.page("main")[0]] == [new["id"]]


def test_subscribers_get_everything_and_a_slow_one_is_dropped():
    async def run():
        fast, slow = hub.subscribe(), app_hub.Subscriber(maxsize=2)
        hub.subs.add(slow)
        for i in range(5):
            app_hub.emit("main", "text_delta", {"block": 0, "text": str(i)})
        assert slow.dropped and slow not in hub.subs and fast in hub.subs
        assert await slow.get(0.1) is None                              # woken, nothing more
        got = [await fast.get(0.1) for _ in range(5)]
        assert [g["data"]["text"] for g in got] == ["0", "1", "2", "3", "4"]
        assert await fast.get(0.05) is None                             # timeout -> None (the SSE ping)
    asyncio.run(run())


def test_thread_for_key():
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES('wk01','TestProject','/tmp/tp','builder','s',777,'idle',?,'t',0)", time.time())
    assert app_hub.thread_for_key("main") == "main"
    assert app_hub.thread_for_key("thread:777") == "project:testproject"
    assert app_hub.thread_for_key("project:TestProject") == "project:testproject"
    assert app_hub.thread_for_key("thread:1") is None and app_hub.thread_for_key("chan:5") is None


def test_origin_is_taken_once():
    with app_hub.origin("discord"):
        assert app_hub.take_origin() == "discord"
        assert app_hub.ORIGIN.get() == ""
    assert app_hub.ORIGIN.get() == ""
