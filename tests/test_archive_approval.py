"""Offline: the owner's archiving rule (12-27), enforced in code. A project is archived only when the WHOLE project is
done and the owner approved it: an explicit yes recorded in archive_approvals (who, when, their words). Every
other path (the limbo rule on green CI + DONE, the run-state loop, triage, the brain's mark done, the archive-store
reconcile) is refused with a clear error. And nothing rests: paused, stopped, compute or budget are violations the
loop fixes by restarting the agent."""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import approvals, config, db, enforce, governor, limbo, proactive, resume_policy, runstate  # noqa: E402

NOW = 1_800_000_000.0


def reset():
    config.C["runstate"] = {"enabled": True, "auto_answer_minutes": 10, "compute_never_waits": True,
                            "budget_never_waits": True, "kinds": {"proj": "one-time"}}   # the approval flow
    db.ex("DELETE FROM archive_approvals")
    for k in ("project_state", approvals.KV_REQUESTED, approvals.KV_LAST_OWNER, limbo.KV, runstate.KV_RUN,
              runstate.KV_VIOL):
        db.kv_set(k, {})


@pytest.mark.parametrize("by", ["rule", "brain", "system", "owner", "app", "archive"])
def test_mark_done_without_an_approval_is_refused_for_everyone(by):
    reset()
    with pytest.raises(approvals.NotApproved) as e:
        proactive.mark_project("alpha", "done", "green CI and a DONE line", by=by)
    assert "Do you approve this as done?" in str(e.value)
    assert ((db.kv_get("project_state") or {}).get("alpha") or {}).get("state") != "done"


def test_an_approval_archives_once_with_who_when_and_the_words(monkeypatch):
    reset()
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    aid = approvals.record("alpha", "owner", "Yes, approve it as done.", "all of PLAN closed")
    proactive.mark_project("alpha", "done", "approved", by="owner")
    r = db.one("SELECT * FROM archive_approvals WHERE id=?", aid)
    assert r["approved_by"] == "owner" and r["text"] == "Yes, approve it as done." and r["used_at"]
    assert db.kv_get("project_state")["alpha"]["state"] == "done"
    proactive.mark_project("alpha", "active", "reopened", by="owner")
    with pytest.raises(approvals.NotApproved):             # used up: a reopened project needs a new yes
        proactive.mark_project("alpha", "done", by="brain")


def _asked(*keys):
    db.kv_set(approvals.KV_REQUESTED, {k: {"at": time.time(), "sig": "s", "open": True, "status": "final"} for k in keys})


def test_only_the_owners_own_yes_to_an_open_question_about_that_project_approves():
    reset()
    _asked("alpha")
    with pytest.raises(approvals.NotApproved):
        approvals.approve_from_owner_turn("alpha")               # no turn at all
    with enforce.turn("main", False, "(system: proactive tick)"):
        with pytest.raises(approvals.NotApproved):
            approvals.approve_from_owner_turn("alpha")           # a background turn
    with enforce.turn("main", True, "No, not yet: the iOS build is missing"):
        with pytest.raises(approvals.NotApproved):
            approvals.approve_from_owner_turn("alpha")           # the owner said no
    with enforce.turn("main", True, "Yes, I approve alpha as done"):
        approvals.approve_from_owner_turn("alpha", "final status")
    assert approvals.pending_approval("alpha")["text"] == "Yes, I approve alpha as done"
    assert "alpha" not in approvals.open_requests()              # answered: closed


def test_a_bare_ok_with_no_matching_open_question_archives_nothing(monkeypatch):
    from aetheris.brain import brain
    reset()
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    base = {"cwd": None, "worker_id": None, "thread_id": None, "host": None, "text": ""}

    async def owner_says(text, project):
        with enforce.turn("main", True, text):
            return await brain._tool("workers", {**base, "action": "approve_done", "project": project}, "main")
    out = asyncio.run(owner_says("ok", "alpha"))                 # nobody asked about alpha
    assert out.startswith("ERROR: not archived") and "doesn't approve" in out
    _asked("beta")
    out = asyncio.run(owner_says("ok", "alpha"))                 # asked about beta, not alpha
    assert out.startswith("ERROR: not archived")
    _asked("beta", "gamma")
    out = asyncio.run(owner_says("sure", "beta"))                # two open: the yes must name the project
    assert out.startswith("ERROR: not archived")
    assert db.one("SELECT COUNT(*) n FROM archive_approvals")["n"] == 0
    assert all((v or {}).get("state") != "done" for v in (db.kv_get("project_state") or {}).values())
    out = asyncio.run(owner_says("yes, beta is done", "beta"))
    assert "archived with" in out and db.kv_get("project_state")["beta"]["state"] == "done"
    assert db.kv_get("project_state").get("gamma", {}).get("state") != "done"


def test_the_brains_tools_refuse_mark_done_and_archive_only_on_approve_done(monkeypatch):
    from aetheris.brain import brain
    reset()
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    base = {"project": "alpha", "cwd": None, "worker_id": None, "thread_id": None, "host": None}
    out = asyncio.run(brain._tool("workers", {**base, "action": "mark", "text": "done"}, "main"))
    assert out.startswith("ERROR: not archived") and db.kv_get("project_state").get("alpha", {}).get("state") != "done"
    out = asyncio.run(brain._tool("workers", {**base, "action": "approve_done", "text": "status"}, "main"))
    assert out.startswith("ERROR: not archived")                 # not in an owner turn

    _asked("alpha")

    async def owner_turn():
        with enforce.turn("main", True, "yes, approve it"):
            return await brain._tool("workers", {**base, "action": "approve_done", "text": "status"}, "main")
    out = asyncio.run(owner_turn())
    assert "archived with" in out and db.kv_get("project_state")["alpha"]["state"] == "done"


class W:
    def __init__(self, wid="w1", project="proj"):
        self.id, self.project, self.cwd = wid, project, "/tmp/proj"
        self.last_activity = NOW - 3600


def _limbo(result, monkeypatch):
    sent, asks = [], []

    async def verify(cwd, key, result_, now, host=None):
        return "pass", [], "head abc; CI completed/success"

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(prompt)
        return True
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(approvals, "request", lambda key, status, sig, bot=None: asks.append(key) or True)
    a = proactive.Audit()
    out = asyncio.run(limbo.handle(W(), {"last_result": result, "id": "w1"}, "proj", a, None, None, NOW))
    return out, sent, asks


def test_a_verified_done_goes_to_the_owner_a_gap_goes_back_to_the_agent_nothing_archives(monkeypatch):
    """Verify first: the recorded checklist (repo/CI/live, nothing left in the report, no open promises) passes ->
    the owner is asked "Do you approve this as done?" and the agent is not prompted again; a gap -> the agent gets
    that specific gap. Neither archives."""
    reset()
    out, sent, asks = _limbo("DONE: shipped v2, pushed, CI green", monkeypatch)
    assert out == "awaiting_approval" and sent == [] and asks == ["proj"]
    assert (db.kv_get("project_state") or {}).get("proj", {}).get("state") != "done"
    reset()
    out, sent, asks = _limbo("DONE: shipped v2. Still need to update the README.", monkeypatch)
    assert out == "resumed" and asks == [] and "Still need to update the README" in sent[0]
    assert (db.kv_get("project_state") or {}).get("proj", {}).get("state") != "done"


def test_the_archive_store_reconcile_never_archives():
    from aetheris import workers
    reset()
    assert workers.reconcile_archived() == []


# ---------------------------------------------------------------- nothing rests
def test_only_archived_running_starting_or_the_hold_are_valid():
    c = runstate.classify
    for p in ({"paused": "paused by the owner"}, {"refused": "proxmox is loaded (12 on 8 CPUs)"},
              {"refused": "weekly usage budget is red"}, {"refused": "its agent was stopped by the owner"},
              {"refused": "resume backoff"}, {}):
        assert c(p)[0] == "violation", p
    assert [c(p)[0] for p in ({"archived": True}, {"busy": True}, {"started": True}, {"held": True})] == \
        ["archived", "running", "starting", "held"]


def test_pause_is_never_stored_and_old_pauses_are_lifted():
    reset()
    proactive.mark_project("beta", "paused", "until Monday", until=NOW + 86400, by="owner")
    assert db.kv_get("project_state")["beta"]["state"] == "active"
    db.kv_set("project_state", {"gamma": {"state": "paused", "until": NOW + 3600, "ts": NOW}})
    assert runstate.neutralise_paused() == ["gamma"] and db.kv_get("project_state")["gamma"]["state"] == "active"


def test_a_next_step_ignores_compute_budget_backoff_and_caps(monkeypatch):
    """The loop's restart is never held by the governor, the resume policy or host load."""
    reset()
    monkeypatch.setattr(governor, "may_run", lambda w, m, now=None: (False, "budget red: cap 1"))
    monkeypatch.setattr(governor, "may_auto_resume", lambda p, now=None: False)
    monkeypatch.setattr(resume_policy, "check", lambda *a, **k: "at the auto-resume cap (6/6 agents live)")
    sent = []

    class Wk:
        id, project, cwd = "wq", "proj", "/tmp/proj"

        async def send(self, text):
            sent.append(text)
    m = types.SimpleNamespace(spawn_guard=lambda cwd, s, exclude=None: None)
    a = proactive.Audit()
    assert asyncio.run(proactive._resume(Wk(), "idle", a, m, prompt="go", next_step=True)) and sent == ["go"]
    assert not asyncio.run(proactive._resume(Wk(), "idle", proactive.Audit(), m, prompt="go"))   # legacy holds


def test_the_governor_never_holds_an_agent():
    reset()
    ok, why = governor.may_run(types.SimpleNamespace(busy=False, project="x"), types.SimpleNamespace(workers={}))
    assert ok and why == ""


def test_approval_is_judged_per_project_named_in_a_long_message():
    """Live 12-27 20:55/20:58: the owner's clear yes was refused because a hedge elsewhere in the message (or its
    length) poisoned the whole-message check."""
    msg1 = ("You can go ahead and archive the company store order and Home Assistant. Keyboard purchase: don't "
            "archive it yet, I'm not sure. Q7 hardening can wait. Also archive mobile net debug.")
    for p in ("company-store-order", "home-assistant", "mobile-net-debug"):
        assert approvals.approves(msg1, p), p
    for p in ("keyboard-purchase", "q7-hardening"):
        assert not approvals.approves(msg1, p), p
    msg2 = ("Go ahead and archive keyboard purchase, Q7 hardening, and the others, and company store order and "
            "home assistant.")
    for p in ("keyboard-purchase", "q7-hardening", "company-store-order", "home-assistant"):
        assert approvals.approves(msg2, p), p
    assert approvals.approves(msg2, "mobile-net-debug", others={"mobile-net-debug"})      # "the others"
    assert not approvals.approves(msg2, "mobile-net-debug")                              # not asked, not named
    assert approvals.approves("yes archive ironkey", "ironkey")
    assert not approvals.approves("ok", "ironkey")


def test_the_previous_owner_message_counts_when_the_reply_asked(monkeypatch):
    reset()
    with enforce.turn("main", True, "You can archive company store order, it's finished."):
        pass                                                     # the brain's reply asked to confirm
    with enforce.turn("main", True, "Yes."):
        approvals.approve_from_owner_turn("company-store-order")
    assert approvals.pending_approval("company-store-order")["text"].startswith("You can archive company store order")


def test_the_same_done_result_is_handled_once_not_poked_every_tick(monkeypatch):
    """Live 12-27: finished agents were resumed every tick (shown as 'restarting' all day)."""
    reset()
    out, sent, asks = _limbo("DONE: shipped v2. Still need the docs.", monkeypatch)
    assert out == "resumed" and len(sent) == 1
    out, sent, asks = _limbo("DONE: shipped v2. Still need the docs.", monkeypatch)
    assert out == "resumed" and len(sent) == 1           # a gap is never a resting state: re-tasked every idle
    assert runstate.classify({"refused": "watching: its DONE was sent back with the open gaps"})[0] == "watching"
    assert runstate.classify({"refused": "awaiting the owner's approval as done"})[0] == "approval"
    out, sent, asks = _limbo("DONE: shipped v2 and the docs", monkeypatch)    # verified: the owner is asked
    assert out == "awaiting_approval" and asks == ["proj"]
    out, sent, asks = _limbo("DONE: shipped v2 and the docs", monkeypatch)    # same result: asked once, no poke
    assert out == "awaiting_approval" and sent == [] and asks == []


def test_approval_intent_without_the_literal_words():
    """Part 3: 'that's fine', 'go ahead', 'good, close it' answer the one pending question; a paragraph covering
    several projects approves the ones it names; mixed or questioning replies are ambiguous: not approved."""
    for t in ("yes", "That's fine.", "go ahead", "Good, close it.", "Looks good to me, ship it"):
        assert approvals.intent_yes(t), t
    for t in ("no", "not yet", "Is it really done?", "Fine, but keep it open until the iOS build lands.",
              "wait"):
        assert not approvals.intent_yes(t), t
    para = ("Long day. The trader looks fine for now. For ac-setup: that's fine, close it. Ironkey I still want "
            "another look at, don't archive it. And edex-os is good, go ahead.")
    assert approvals.approves(para, "ac-setup") and approvals.approves(para, "edex-os")
    assert not approvals.approves(para, "ironkey")



def test_a_live_delegation_archives_only_verified_projects(monkeypatch):
    """The owner's grant ("you have permission to archive any you find to be done") lets the brain's own
    approve_done succeed for a project whose checklist passes; recorded with the grant; refused when it fails,
    when the grant expired, or without one."""
    from aetheris.brain import brain
    reset()
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    db.ex("DELETE FROM memories")
    db.ex("DELETE FROM workers")
    for wid, p, res in (("wd1", "alpha", "DONE: v2 shipped, pushed, CI green"),
                        ("wd2", "beta", "DONE: v1 shipped. Still need the docs.")):
        db.ex("INSERT INTO workers(id, project, cwd, status, created, last_result) VALUES(?,?,?,?,?,?)", wid, p,
              f"/tmp/{p}", "idle", NOW, res)

    async def verify(cwd, key, result, now, host=None):
        return "pass", [], "head abc; CI completed/success"
    monkeypatch.setattr(limbo, "verify", verify)
    base = {"cwd": None, "worker_id": None, "thread_id": None, "host": None, "text": ""}

    def approve(p):
        return asyncio.run(brain._tool("workers", {**base, "action": "approve_done", "project": p}, "main"))
    assert approve("alpha").startswith("ERROR: not archived")                    # no grant yet
    db.ex("INSERT INTO memories(kind, text, active, created, end_ts) VALUES('grant', ?, 1, ?, ?)",
          "Owner 12-27 21:12: you have permission to archive any you find to be done", time.time(),
          time.time() + 86400)
    out = approve("alpha")
    assert "delegation" in out and db.kv_get("project_state")["alpha"]["state"] == "done"
    r = db.one("SELECT approved_by, text FROM archive_approvals WHERE project='alpha'")
    assert "delegated" in r["approved_by"] and "permission to archive" in r["text"]
    assert "checklist has gaps" in approve("beta")                               # not verified: refused
    db.ex("UPDATE memories SET end_ts=?", time.time() - 10)
    db.ex("UPDATE workers SET last_result='DONE: all set' WHERE id='wd2'")
    assert approve("beta").startswith("ERROR: not archived")                     # the grant expired
