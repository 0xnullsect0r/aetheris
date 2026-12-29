"""Offline: per-project kind and verdict (aetheris/verdict.py), the decision the loop, the app list and the brain's
workers list share. One-time jobs verified done are archived on the owner's standing instruction; products never
sit "awaiting approval" (a DONE gets the next task); standing jobs are scheduled; archived projects are never resumed
or restored by the loop; names resolve however they are spelled."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import approvals, config, db, enforce, limbo, proactive, runstate, verdict  # noqa: E402

NOW = 1_800_000_000.0


def test_kind_sources_and_tolerant_names(monkeypatch):
    db.kv_set(verdict.KV_KINDS, {})
    config.C.setdefault("runstate", {}).update(kinds={"usb-stick": "one-time"}, scheduled={"inbox-cleaner": {}})
    assert verdict.kind_of("usb-stick") == "one-time" and verdict.kind_of("inbox-cleaner") == "standing"
    assert verdict.kind_of("blue-moon") == "product"
    verdict.set_kind("blue-moon", "watcher")
    assert verdict.kind_of("blue-moon") == "watcher"
    keys = {"blue-moon", "usb-stick", "home-assistant"}
    assert verdict.resolve("Blue Moon", keys) == "blue-moon" and verdict.resolve("home_assistant", keys) == \
        "home-assistant" and verdict.resolve("nope", keys) is None
    config.C["runstate"].update(kinds={}, scheduled={})
    db.kv_set(verdict.KV_KINDS, {})


def test_the_loop_never_restores_an_archived_project():
    config.C.setdefault("runstate", {})["enabled"] = True
    db.ex("DELETE FROM archive_approvals")
    approvals.record("gk", "owner", "archive it")
    proactive.tell_archived = lambda *a, **k: True
    proactive.mark_project("gk", "done", by="owner")
    for by in ("brain", "rule", "system", "archive", "aetheris"):
        with pytest.raises(approvals.RestoreRefused):
            proactive.mark_project("gk", "active", "restore", by=by)
    assert db.kv_get("project_state")["gk"]["state"] == "done"
    with enforce.turn("main", True, "Claude trader is done, why is it still here?"):   # an owner turn, not asking
        with pytest.raises(approvals.RestoreRefused):
            proactive.mark_project("gk", "active", "restore", by="brain")
    with enforce.turn("main", True, "restore gk please"):          # the owner asked for this one: allowed
        proactive.mark_project("gk", "active", "the owner asked", by="brain")
    assert db.kv_get("project_state")["gk"]["state"] == "active"


class W:
    def __init__(self, project):
        self.id, self.project, self.cwd = "w1", project, f"/tmp/{project}"
        self.last_activity = NOW - 3600


def _handle(project, result, monkeypatch, kind, standing=""):
    config.C.setdefault("runstate", {}).update(kinds={project: kind}, one_time_standing_archive=standing)
    db.kv_set(limbo.KV, {})
    db.kv_set("project_state", {})
    db.ex("DELETE FROM archive_approvals")
    db.ex("DELETE FROM memories")
    sent, asks = [], []

    async def verify(cwd, key, result_, now, host=None):
        return "pass", [], "head abc; CI completed/success"

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(prompt)
        return True

    async def next_step(w, result):
        return "next task: the roadmap item"
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(runstate, "next_step", next_step)
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    monkeypatch.setattr(approvals, "request", lambda key, status, sig, bot=None: asks.append(key) or True)
    out = asyncio.run(limbo.handle(W(project), {"last_result": result, "id": "w1"}, project, proactive.Audit(),
                                   None, None, NOW))
    return out, sent, asks, ((db.kv_get("project_state") or {}).get(project) or {}).get("state")


def test_a_verified_one_time_job_is_archived_on_the_standing_instruction(monkeypatch):
    out, sent, asks, st = _handle("job", "DONE: ordered and delivered", monkeypatch, "one-time",
                                  standing="finished one-time jobs, verified done, are archived")
    assert out == "archived" and st == "done" and sent == [] and asks == []
    r = db.one("SELECT approved_by, text FROM archive_approvals WHERE project='job'")
    assert "standing instruction" in r["approved_by"]
    out, sent, asks, st = _handle("job2", "DONE: ordered and delivered", monkeypatch, "one-time")
    assert out == "awaiting_approval" and asks == ["job2"] and st != "done"        # no standing instruction: asks
    config.C["runstate"].update(kinds={}, one_time_standing_archive="")


def _product(monkeypatch, result, prev=None):
    config.C.setdefault("runstate", {}).update(kinds={})
    db.kv_set(limbo.KV, {"prod": prev} if prev else {})
    sent = []

    async def verify(cwd, key, result_, now, host=None):
        return "pass", [], "ok"

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(prompt)
        return True

    async def next_step(w, result):
        return "next task"
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(runstate, "next_step", next_step)
    out = asyncio.run(limbo.handle(W("prod"), {"last_result": result, "id": "w1"}, "prod", proactive.Audit(),
                                   None, None, NOW))
    return out, sent


def test_the_owner_reactivating_a_project_through_the_brain_is_allowed():
    config.C.setdefault("runstate", {})["enabled"] = True
    db.ex("DELETE FROM archive_approvals")
    approvals.record("ctb", "owner", "archive it")
    proactive.mark_project("ctb", "done", by="owner")
    with enforce.turn("main", True, "reactivate ctb and figure out the Bitstamp question"):
        proactive.mark_project("ctb", "active", "the owner reactivated it", by="brain")
    assert db.kv_get("project_state")["ctb"]["state"] == "active"


def test_decide_per_kind():
    """The owner's rule (12-28 21:15): a DONE never gets "next step" again."""
    d = verdict.decide
    assert d({"archived": True, "kind": "product", "result_kind": "unfinished"}) == ("archived", "none")
    assert d({"kind": "standing", "result_kind": "done"}) == ("scheduled", "none")
    assert d({"kind": "product", "result_kind": "done", "checked": True}) == ("ask-approval", "ask")
    assert d({"kind": "one-time", "result_kind": "done", "checked": True, "standing": True}) == ("archive", "archive")
    assert d({"kind": "one-time", "result_kind": "done", "checked": True}) == ("ask-approval", "ask")
    assert d({"kind": "product", "result_kind": "done", "checked": False}) == ("fix-gaps", "send-gaps")
    assert d({"kind": "product", "result_kind": "owner"}) == ("ask-approval", "ask")
    assert d({"kind": "product", "busy": True, "result_kind": "done"}) == ("working", "none")
    assert d({"kind": "product", "result_kind": "unfinished"}) == ("resume", "resume")


def test_replay_the_20_34_cases_no_repeat_sends(monkeypatch):
    """Live 12-28 20:34: 17 products read "restarting" for hours: each answered "DONE: nothing to do" or only
    OWNER-ONLY items, and every tick sent "next step" again. Now: a verified DONE -> awaiting approval (asked once),
    only owner-only items -> waiting on you with the items; the same result again sends nothing."""
    config.C.setdefault("runstate", {}).update(kinds={}, one_time_standing_archive="")
    asks = []
    monkeypatch.setattr(approvals, "request", lambda key, status, sig, bot=None: asks.append(key) or True)

    def run(result, prev=None):
        db.kv_set(limbo.KV, {"prod": prev} if prev else {})
        sent = []

        async def verify(cwd, key, result_, now, host=None):
            return "pass", [], "ok"

        async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
            sent.append(prompt)
            return True
        monkeypatch.setattr(limbo, "verify", verify)
        monkeypatch.setattr(proactive, "_resume", resume)
        out = asyncio.run(limbo.handle(W("prod"), {"last_result": result, "id": "w1"}, "prod", proactive.Audit(),
                                       None, None, NOW))
        return out, sent, (db.kv_get(limbo.KV) or {}).get("prod")
    out, sent, st = run("DONE: nothing to do; v2.1 is out and CI is green")
    assert out == "awaiting_approval" and sent == [] and asks == ["prod"]
    out, sent, st = run("DONE: nothing to do; v2.1 is out and CI is green", st)       # the next tick
    assert out == "awaiting_approval" and sent == []
    out, sent, st = run("Built it.\nOWNER-ONLY: sign the release in Play Console")
    assert out == "awaiting_approval" and sent == [] and "sign the release" in st["items"]
    out, sent, st = run("Built it.\nOWNER-ONLY: sign the release in Play Console", st)
    assert out == "awaiting_approval" and sent == []
    out, sent, st = run("Still no reply from Andrew, and nothing has changed. All six open items wait on him.")
    assert out == "awaiting_approval" and sent == []          # blocked on someone else: no next-step loop


def test_replay_a_stale_restarting_tag_resolves(monkeypatch):
    from aetheris import app_api, runstate as rs
    db.kv_set(rs.KV_RUN, {"prod": {"state": "starting", "reason": "next step sent this tick",
                                   "at": time.time() - 300}})
    db.kv_set(limbo.KV, {"prod": {"outcome": "awaiting_approval", "items": "sign the release"}})
    r = app_api._run("prod", "active", None)
    assert r["state"] == "approval" and "sign the release" in r["reason"]
    db.kv_set(limbo.KV, {"prod": {"outcome": "resumed"}})
    assert app_api._run("prod", "active", None)["state"] == "reviewing"          # its turn ended: reviewed now
    db.kv_set(rs.KV_RUN, {"prod": {"state": "starting", "reason": "x", "at": time.time() - 30}})
    assert app_api._run("prod", "active", None)["state"] == "starting"           # fresh: still restarting


def test_saved_for_later_only_on_the_owners_word():
    """Archived has two kinds (the owner, 12-28 21:15): done (approved as done) and later (saved for later). Only
    the owner saves a project for later; it is out of the must-run check like any archive."""
    config.C.setdefault("runstate", {})["enabled"] = True
    db.ex("DELETE FROM archive_approvals")
    db.kv_set("project_state", {})
    with pytest.raises(approvals.NotApproved):
        proactive.mark_project("six", "later", "deferred", by="brain")
    with enforce.turn("main", True, "put six on hold for later, not now"):
        proactive.mark_project("six", "later", "the owner: not done, deferred", by="brain")
    st = db.kv_get("project_state")["six"]
    assert st["state"] == "done" and st["archive"] == "later"
    from aetheris import workers as wk
    assert wk.is_archived("six")                                  # nothing runs it, nothing flags it
