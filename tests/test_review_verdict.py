"""The owner's rule (12-29 07:06): "awaiting approval" is produced only by the brain's review verdict
(workers action=review_verdict, evidence required). No other writer: limbo, the loop's publish, appview/app_api,
an agent's DONE line, a script outside a brain turn. Everything else is Reviewing with a review queued."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import app_api, approvals, appview, config, db, enforce, proactive, runstate  # noqa: E402

EV = "repo clean and pushed at abc123, CI green, v2 live and answering 200; only the owner can sign the Play release"


def reset():
    config.C.setdefault("runstate", {})["enabled"] = True
    for k in (approvals.KV_VERDICTS, approvals.KV_REVIEW_Q, runstate.KV_RUN, "project_state", "migrated_unreviewed_v1"):
        db.kv_set(k, None if k == "migrated_unreviewed_v1" else {})


def test_publish_refuses_awaiting_approval_without_a_verdict():
    reset()
    runstate.publish("p", "approval", "the loop thinks it is done")
    assert runstate.run_of("p")["state"] == "reviewing"
    assert db.one("SELECT 1 FROM audit WHERE action='approval_refused' AND detail LIKE 'p:%'")


def test_only_the_brain_records_a_verdict_and_only_with_evidence():
    reset()
    with pytest.raises(approvals.VerdictRefused):
        approvals.record_verdict("p", "done", EV)                 # a script / the loop: no brain turn
    with enforce.turn("main", False, ""):
        with pytest.raises(approvals.VerdictRefused):
            approvals.record_verdict("p", "done", "looks done")    # too little evidence
        with pytest.raises(approvals.VerdictRefused):
            approvals.record_verdict("p", "maybe", EV)
        approvals.record_verdict("p", "done", EV)
    runstate.publish("p", "approval", "x")
    st = runstate.run_of("p")
    assert st["state"] == "approval" and "sign the Play release" in st["reason"]
    s = appview.status({"worker": {"state": "idle"}, "run": st})
    assert s["label"] == "awaiting approval" and "sign the Play release" in s["detail"]


def test_the_brain_tool_review_verdict(monkeypatch):
    from aetheris.brain import brain
    reset()
    monkeypatch.setattr(approvals, "request", lambda *a, **k: True)
    base = {"cwd": None, "worker_id": None, "thread_id": None, "host": None}

    async def call(text):
        with enforce.turn("main", False, ""):
            return await brain._tool("workers", {**base, "action": "review_verdict", "project": "pv", "text": text},
                                     "main")
    assert asyncio.run(call("done: ok")).startswith("ERROR")
    out = asyncio.run(call("done: " + EV))
    assert "awaiting approval" in out and runstate.run_of("pv")["state"] == "approval"


def test_an_app_view_never_shows_approval_without_a_verdict():
    reset()
    db.kv_set(runstate.KV_RUN, {"q": {"state": "approval", "reason": "old", "at": time.time()}})
    assert app_api._run("q", "active", None)["state"] == "reviewing"


def test_migration_moves_unreviewed_approvals_back_to_reviewing():
    reset()
    db.kv_set(runstate.KV_RUN, {"a1": {"state": "approval", "at": 1}, "a2": {"state": "approval", "at": 1},
                                "w1": {"state": "running", "at": 1}})
    with enforce.turn("main", False, ""):
        approvals.record_verdict("a2", "done", EV)
    moved = runstate.migrate_unreviewed()
    assert moved == ["a1"] and runstate.run_of("a1")["state"] == "reviewing"
    assert "a1" in (db.kv_get(approvals.KV_REVIEW_Q) or {}) and runstate.migrate_unreviewed() == []   # once


def test_archived_without_the_owners_approval_says_so():
    reset()
    db.ex("DELETE FROM archive_approvals")
    db.kv_set("project_state", {"x": {"state": "done"}, "y": {"state": "done"}, "z": {"state": "done",
                                                                                     "archive": "later"}})
    db.ex("INSERT INTO archive_approvals(project, approved_by, approved_at, text) VALUES('x','owner',1,'yes')")
    db.ex("INSERT INTO archive_approvals(project, approved_by, approved_at, text) VALUES('y','Aetheris "
          "(standing instruction)',1,'standing')")
    assert approvals.archive_kind("x") == "done" and approvals.archive_kind("y") == "unapproved"
    assert approvals.archive_kind("z") == "later"


def test_a_review_past_its_cap_is_queued_again():
    reset()
    db.ex("DELETE FROM workers")
    db.ex("INSERT INTO workers(id, project, cwd, status, created, last_result) VALUES('wr','rq','/tmp/rq','idle',1,"
          "'DONE: x')")
    t0 = time.time()
    db.kv_set(runstate.KV_RUN, {"rq": {"state": "reviewing", "at": t0 - 3600}})
    db.kv_set(approvals.KV_REVIEW_Q, {"rq": {"at": t0 - 3600, "sig": "s1", "n": 1, "report": "DONE: x"}})
    import types
    m = types.SimpleNamespace(get=lambda wid: types.SimpleNamespace(id=wid, busy=False))
    assert asyncio.run(runstate.quick_review(m, now=t0)) == ["rq"]
    q = (db.kv_get(approvals.KV_REVIEW_Q) or {})["rq"]
    assert q["n"] == 2 and t0 - q["at"] < 5


def test_a_verdict_recorded_after_the_result_counts_and_jobs_may_record_it():
    reset()
    import contextvars
    with enforce.turn("main", False, ""):
        ctx = contextvars.copy_context()
    ctx.run(approvals.record_verdict, "jb", "done", EV)          # a background job started in a brain turn
    v = approvals.verdict_of("jb", sig="other-sig", since=time.time() - 60)
    assert v and v["verdict"] == "done"


def test_the_brain_may_restore_an_archive_the_owner_never_approved():
    reset()
    db.ex("DELETE FROM archive_approvals")
    db.kv_set("project_state", {"un": {"state": "done", "by": "rule"}, "ok": {"state": "done", "by": "owner"}})
    db.ex("INSERT INTO archive_approvals(project, approved_by, approved_at, text) VALUES('ok','owner',1,'yes')")
    proactive.mark_project("un", "active", "restore: never approved", by="brain")
    assert db.kv_get("project_state")["un"]["state"] == "active"
    with pytest.raises(approvals.RestoreRefused):
        proactive.mark_project("ok", "active", "restore", by="brain")


def test_a_burst_of_verdicts_lands_every_project_in_awaiting_approval_or_working(monkeypatch):
    """Live 12-29: verdicts recorded for ~14 projects, yet they stayed in reviewing: the loop's "same result"
    shortcut returned reviewing before reading the verdict. A burst of verdicts, then one loop pass: each project
    ends awaiting approval (done) or working (not done: its gap sent)."""
    from aetheris import limbo
    reset()
    db.kv_set(limbo.KV, {})
    monkeypatch.setattr(approvals, "request", lambda *a, **k: True)
    projects = [f"b{i}" for i in range(12)]

    async def verify(cwd, key, result, now, host=None):
        return "pass", [], "clean, pushed, CI green"
    monkeypatch.setattr(limbo, "verify", verify)
    sent = []

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(w.project)
        return True
    monkeypatch.setattr(proactive, "_resume", resume)

    class W:
        def __init__(self, p):
            self.id, self.project, self.cwd, self.last_activity = "w" + p, p, "/tmp/" + p, 1.0

    def tick():
        out = {}
        for p in projects:
            row = {"id": "w" + p, "last_result": "DONE: shipped, CI green", "last_activity": 1.0}
            out[p] = asyncio.run(limbo.handle(W(p), row, p, proactive.Audit(), None, None, time.time()))
        return out
    assert set(tick().values()) == {"reviewing"}                      # all queued for the brain
    with enforce.turn("main", False, ""):
        for i, p in enumerate(projects):                                # the burst, in one turn
            approvals.record_verdict(p, "done" if i % 2 == 0 else "not_done", EV)
    out = tick()
    for i, p in enumerate(projects):
        assert out[p] == ("awaiting_approval" if i % 2 == 0 else "sent_gap"), (p, out[p])
    for i, p in enumerate(projects):
        runstate.publish(p, "approval" if i % 2 == 0 else "starting", "x")
        assert runstate.run_of(p)["state"] == ("approval" if i % 2 == 0 else "starting")
