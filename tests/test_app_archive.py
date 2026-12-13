"""Offline: archived projects. thread_obj carries the brain's project state and `archived`; done projects stay
listed, after the others; the archive/unarchive controls mark done/active, suspend an idle worker, refuse a
running one (409), emit a notice and audit."""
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
    assert by["project:waiter"]["state"] == "waiting" and not by["project:waiter"]["archived"]
    assert app_api.is_known("project:oldthing")


def test_archive_and_unarchive_controls():
    fresh()
    w = add_worker()
    suspended = []

    async def suspend():
        suspended.append(True)
    w.suspend = suspend
    w.proc_alive = lambda: True

    async def go(c, _b):
        P = "/app/v1/threads/project%3Atestproject/control"
        assert (await c.post(P, json={"action": "unarchive"}, headers=H)).status == 409   # not archived
        w.busy = True
        r = await c.post(P, json={"action": "archive"}, headers=H)
        assert r.status == 409 and (await r.json())["error"] == "worker is running; interrupt or wait"
        assert app_api.project_state("testproject") == "active"
        w.busy = False
        r = await c.post(P, json={"action": "archive"}, headers=H)
        assert r.status == 200 and "archived" in (await r.json())["text"] and suspended
        assert app_api.project_state("testproject") == "done"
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
