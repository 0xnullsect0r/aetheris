"""Offline: the edge cases of the brain's project actions (12-28): a send to an archived project, any spelling of a
project name, two workers of one project, a retried (interrupted) approve_done, a sweep over many projects in one
call with one verified line each, and sends that return at once (the start and its check run in the background)."""
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import approvals, config, db, enforce, governor, proactive, workers  # noqa: E402
from aetheris.brain import brain, send_target  # noqa: E402

BASE = {"cwd": None, "worker_id": None, "thread_id": None, "host": None, "text": ""}


def world(monkeypatch, projects):
    db.ex("DELETE FROM workers")
    db.ex("DELETE FROM archive_approvals")
    db.kv_set("project_state", {})
    ws = {}
    t0 = time.time()
    for i, (wid, proj) in enumerate(projects):
        db.ex("INSERT INTO workers(id, project, cwd, status, created) VALUES(?,?,?,?,?)", wid, proj, f"/tmp/{proj}",
              "idle", t0 + i)
        sent = []

        async def send(text, _s=sent):
            await asyncio.sleep(0.5)          # a slow start: the call must not wait for it
            _s.append(text)
        ws[wid] = types.SimpleNamespace(id=wid, project=proj, send=send, busy=False, sent=sent,
                                        proc_alive=lambda: True)
    monkeypatch.setattr(workers.manager, "get", lambda wid: ws.get(wid))

    async def verify(w, s):
        return True, "running"
    monkeypatch.setattr(workers.manager, "verify_started", verify)
    monkeypatch.setattr(governor, "may_run", lambda w, m, now=None: (True, ""))
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    config.C.setdefault("runstate", {})["enabled"] = True
    return ws


def call(**kw):
    return asyncio.run(brain._tool("workers", {**BASE, **kw}, "main"))


def test_a_send_returns_at_once_and_tolerates_any_spelling(monkeypatch):
    ws = world(monkeypatch, [("ws1", "blue-moon")])

    async def go():
        t = time.monotonic()
        out = await brain._tool("workers", {**BASE, "action": "send", "project": "Blue Moon", "text": "next"}, "m")
        took = time.monotonic() - t
        await asyncio.sleep(0.8)
        return out, took
    out, took = asyncio.run(go())
    assert out.startswith("sent to ws1") and took < 0.3, (out, took)
    assert ws["ws1"].sent == ["next"]


def test_a_send_to_an_archived_project_is_refused(monkeypatch):
    world(monkeypatch, [("wa1", "old")])
    db.kv_set("project_state", {"old": {"state": "done"}})
    out = call(action="send", project="old", text="hi")
    assert out.startswith("ERROR: not sent") and "archived" in out


def test_two_workers_of_one_project_the_newest_gets_it(monkeypatch):
    world(monkeypatch, [("wo1", "dup"), ("wo2", "dup")])
    assert send_target("dup") == "wo2"


def test_a_retried_approve_done_is_safe(monkeypatch):
    world(monkeypatch, [("wr1", "alpha")])
    approvals.record("alpha", "owner", "yes archive alpha")
    proactive.mark_project("alpha", "done", by="owner")
    out = call(action="approve_done", project="alpha")
    assert "already archived" in out


def test_a_sweep_applies_many_rows_in_one_call_with_one_line_each(monkeypatch):
    world(monkeypatch, [(f"wz{i}", f"p{i}") for i in range(6)])
    db.kv_set(approvals.KV_REQUESTED, {})
    table = [{"project": "p0", "action": "send", "text": "go"}, {"project": "P 1", "action": "kind",
                                                                  "text": "one-time"},
             {"project": "p2", "action": "leave"}, {"project": "nope", "action": "send", "text": "x"},
             {"project": "p3", "action": "archive"}]

    async def owner():
        with enforce.turn("main", True, "archive p3, it's done"):
            return await brain._tool("workers", {**BASE, "action": "sweep", "text": json.dumps(table)}, "main")
    t = time.monotonic()
    out = asyncio.run(owner())
    assert time.monotonic() - t < 2.0, out
    lines = out.splitlines()
    assert lines[0].startswith("sweep: 3/5 verified")
    assert any(x.startswith("p0: OK send") for x in lines) and any(x.startswith("p1: OK kind") for x in lines)
    assert any(x.startswith("p3: OK archive") for x in lines) and any("nope: ERROR" in x for x in lines)
    assert db.kv_get("project_state")["p3"]["state"] == "done"
