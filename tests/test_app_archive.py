"""Offline: archived projects. thread_obj carries the brain's project state and `archived`; done projects stay
listed, after the others; the archive/unarchive controls mark done/active, halt the project's agents (a running
one too: archived means nothing of it runs), emit a notice and audit. An archived project's agent can't be
sent anything, started or resumed by anyone but the owner (whose message to it restores the project)."""
LEGACY_ARCHIVE_SETUP = True
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_api, db, proactive  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from test_app_api import H, add_worker, fresh, with_client  # noqa: E402


def test_thread_state_and_archived_listing():
    fresh()
    add_worker()
    proactive.mark_project("OldThing", "done")
    proactive.mark_project("Waiter", "waiting")
    hub.emit("project:oldthing", "message", {"role": "assistant", "text": "shipped", "source": "worker"})
    ts = app_api.thread_list()
    ids = [t["id"] for t in ts]
    assert ids[0] == "main" and ids[-1] == "project:oldthing"            # archived last, though most recent
    by = {t["id"]: t for t in ts}
    assert by["project:oldthing"]["state"] == "done" and by["project:oldthing"]["archived"] is True
    assert by["project:testproject"]["state"] == "active" and by["project:testproject"]["archived"] is False
    # two states only: 'waiting' is never stored (aetheris.runstate); the note goes to the owner bundle
    assert by["project:waiter"]["state"] == "active" and not by["project:waiter"]["archived"]
    assert by["project:oldthing"]["run"]["state"] == "archived"
    assert app_api.is_known("project:oldthing")


def test_archive_and_unarchive_controls():
    fresh()
    w = add_worker()
    halted = []

    async def halt(why):
        halted.append(why)
        w.busy = False
    w.halt = halt

    async def go(c, _b):
        P = "/app/v1/threads/project%3Atestproject/control"
        assert (await c.post(P, json={"action": "unarchive"}, headers=H)).status == 409   # not archived
        w.busy = True                      # mid-turn: archiving still stops it (archived = nothing runs)
        r = await c.post(P, json={"action": "archive"}, headers=H)
        assert r.status == 200 and "archived" in (await r.json())["text"] and halted == ["project archived"]
        assert app_api.project_state("testproject") == "done" and not w.busy
        assert "testproject" not in (db.kv_get("done_notices", {}) or {})     # the owner did it themselves
        assert (await c.post(P, json={"action": "archive"}, headers=H)).status == 409
        t = [x for x in app_api.thread_list() if x["id"] == "project:testproject"][0]
        assert t["archived"] is True
        r = await c.post(P, json={"action": "unarchive"}, headers=H)
        assert r.status == 200 and app_api.project_state("testproject") == "active"
        notes = [e["data"]["text"] for e in hub.page("project:testproject")[0] if e["kind"] == "notice"]
        assert notes == ["Archived.", "Restored from the archive."]
        acts = [r["action"] for r in db.q("SELECT action FROM audit WHERE actor='app' ORDER BY rowid")]
        assert acts[-2:] == ["control:archive", "control:unarchive"]
    with_client(go)


def test_an_archived_projects_agent_cannot_run():
    import asyncio
    from aetheris import workers
    from aetheris.workers import Archived, Worker
    fresh()
    add_worker()
    proactive.mark_project("TestProject", "done")
    real = Worker(db.one("SELECT * FROM workers WHERE id='w1a2b'"))
    for call in (lambda: real.send("keep going"), real.ensure_running):
        try:
            asyncio.run(call())
            raise AssertionError("an archived project's agent ran")
        except Archived:
            pass
    assert real.proc is None
    # the proactive loop never restarts it
    a = proactive.Audit()
    assert asyncio.run(proactive._resume(real, "exited", a, workers.manager)) is False
    # the orphan relay never re-attaches it
    real.live_state = lambda sessions: "orphaned"
    workers.manager.workers[real.id] = real
    assert workers.manager.reattach_orphans({real.session_id}) == []


def test_the_owner_writing_to_an_archived_agent_restores_it():
    fresh()
    w = add_worker()
    proactive.mark_project("TestProject", "done")

    async def go(c, _b):
        r = await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "one more fix please"},
                         headers=H)
        assert r.status in (200, 202)
    with_client(go)
    assert app_api.project_state("testproject") == "active" and w.sent == ["one more fix please"]
    notes = [e["data"]["text"] for e in hub.page("project:testproject")[0] if e["kind"] == "notice"]
    assert "Restored from the archive." in notes


def test_thread_list_reads_the_workers_table_once():
    """2026-12-26: thread_list re-read the whole workers table ~4x per project and parsed kv per row, ~50k sqlite
    queries per call on the event loop; the brain's /health timed out and the control watchdog killed it."""
    fresh()
    for i in range(30):
        db.ex("INSERT INTO workers(id, project, status, created) VALUES(?,?,?,?)", f"wq{i}", f"Proj{i % 10}",
              "idle", float(i))
    db.kv_set("project_aliases", {"proj9": "proj8"})
    calls = {"workers": 0, "kv": 0}
    real_q, real_one = db.q, db.one

    def q(sql, *a):
        calls["workers"] += "FROM workers ORDER BY created" in sql
        return real_q(sql, *a)

    def one(sql, *a):
        calls["kv"] += "FROM kv" in sql
        return real_one(sql, *a)
    db.q, db.one = q, one
    try:
        ts = app_api.thread_list()
    finally:
        db.q, db.one = real_q, real_one
    ids = {t["id"] for t in ts}
    assert "project:proj8" in ids and "project:proj9" not in ids       # aliases still fold
    assert calls["workers"] == 1
    assert calls["kv"] < 400                                          # was thousands: O(projects), not O(rows x projects)
    assert len(app_api._worker_rows("proj8")) == 6                     # outside thread_list: a fresh read
