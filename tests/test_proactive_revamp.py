"""Offline: the proactive-loop revamp (PLAN-proactive.md). Pinned and owner-reopened projects are never archived
by the rule (done work waits in standby); a project the rule archived and someone reopens is pinned automatically
(no flip-flop); waiting holds across new turns with the same result; one question per project; answering resets
the resume budget; archiving tells the owner once in the app; promises settle on archive; the tick reports what it
fixed."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, db, limbo, proactive  # noqa: E402
from test_limbo import NOW, W  # noqa: E402
from test_proactive import add, probes, reset as preset, run  # noqa: E402
from aetheris.workers import Manager  # noqa: E402


def reset():
    preset()
    config.C["limbo"] = {"enabled": True, "idle_minutes": 20, "resume_cap": 3, "window_hours": 6,
                         "cooldown_minutes": 30, "head_max_age_days": 0, "exempt_projects": [], "live_urls": {},
                         "pinned_projects": []}
    for k in (limbo.KV, limbo.KV_QUESTIONS, limbo.KV_PINS, "project_state", "done_notices"):
        db.kv_set(k, {})
    db.ex("DELETE FROM questions")


def handle(monkeypatch, result, key="proj", check=("pass", [], "head abc")):
    async def verify(cwd, key_, result_, now):
        verify.n += 1
        return check
    verify.n = 0

    async def resume(w, why, a, manager, prompt=None, sessions=None):
        return True
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    a = proactive.Audit()
    out = asyncio.run(limbo.handle(W(project=key), {"last_result": result, "id": "w1"}, key, a, None, None, NOW))
    return out, a, verify


def test_pinned_and_owner_reopened_are_never_archived(monkeypatch):
    reset()
    config.C["limbo"]["pinned_projects"] = ["Proj"]
    out, a, v = handle(monkeypatch, "DONE: shipped and pushed")
    assert out == "standby" and (db.kv_get("project_state", {}) or {}).get("proj", {}).get("state") != "done"
    out, a, v = handle(monkeypatch, "DONE: shipped and pushed")
    assert out == "standby" and v.n == 0                 # unchanged since verified: no new check every tick
    config.C["limbo"]["pinned_projects"] = []
    proactive.mark_project("proj", "active", "the owner said keep it open", by="owner")
    assert handle(monkeypatch, "DONE: another change, pushed")[0] == "standby"
    proactive.mark_project("proj", "active", "", by="brain")
    assert handle(monkeypatch, "DONE: yet another change")[0] == "archived"   # nobody pinned it: archived


def test_reopening_a_rule_archive_pins_it_no_flip_flop(monkeypatch):
    reset()
    assert handle(monkeypatch, "DONE: released")[0] == "archived"
    assert (db.kv_get("project_state") or {})["proj"]["by"] == "rule"
    proactive.mark_project("proj", "active", "", by="brain")       # someone reopens it
    assert limbo.pinned("proj")
    assert handle(monkeypatch, "DONE: released again")[0] == "standby"   # stays open from now on
    proactive.mark_project("proj", "done", "the owner archived it", by="app")
    assert not limbo.pinned("proj")                                   # an explicit archive unpins


def test_archive_tells_the_owner_once_in_the_app(monkeypatch):
    reset()
    sent = []
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, **k: sent.append((thread, kind, data)))
    proactive.mark_project("proj", "done", "limbo rule: done verified (head abc; CI completed/success)", by="rule")
    assert len(sent) == 1 and sent[0][0] == "main" and "Archived **proj**" in sent[0][2]["text"]
    assert sent[0][1] == "notice" and sent[0][2]["source"] == "activity"    # the activity feed, not the chat
    assert "the check passed" in sent[0][2]["text"]
    assert "proj" not in (db.kv_get("done_notices") or {})            # told: no "nobody told the owner" alert
    proactive.mark_project("other", "done", "archived from the app", by="app")
    assert len(sent) == 1                                              # the owner did it: not echoed back


def test_one_question_per_project_and_answer_resets_budget():
    reset()
    m = Manager()
    w = add(m, "proj")
    q1 = limbo.create_question(w.id, "proj: only you can do X", "proj")
    q2 = limbo.create_question(w.id, "proj: the audit resumed it 3 times", "proj")
    assert q1 == q2 and db.one("SELECT COUNT(*) n FROM questions WHERE status='pending'")["n"] == 1
    db.kv_set(limbo.KV, {"proj": {"resumes": [time.time()] * 3}})
    db.ex("UPDATE questions SET status='answered', answer='go on' WHERE id=?", q1)
    a = proactive.Audit()
    run(limbo.answered_questions(m, a))
    assert limbo.resumes_of("proj") == [] and (db.kv_get("project_state") or {})["proj"]["by"] == "owner"


def test_waiting_holds_across_new_turns_with_the_same_result():
    reset()
    m = Manager()
    w = add(m, "proj", result="OWNER-ONLY: approve the release")
    proactive.mark_project("proj", "waiting", "approve the release", by="rule")
    db.ex("UPDATE workers SET turns=turns+3 WHERE id=?", w.id)          # status messages: same result
    a = run(proactive.audit(m, **probes()))
    assert any("waiting on the owner" in x for x in a.info)
    assert not any("resumed" in x for x in a.actions)


def test_idle_planner_asks_the_owner_once():
    reset()
    m = Manager()
    p = add(m, "plan", kind="planner", result="Should the app support offline mode?")
    db.ex("UPDATE workers SET last_activity=? WHERE id=?", time.time() - 3 * 3600, p.id)
    a = run(proactive.audit(m, **probes()))
    assert any("planner was idle" in x for x in a.actions)
    assert db.one("SELECT COUNT(*) n FROM questions WHERE status='pending'")["n"] == 1
    a = run(proactive.audit(m, **probes()))
    assert not any("planner was idle" in x for x in a.actions)        # once
    assert db.one("SELECT COUNT(*) n FROM questions WHERE status='pending'")["n"] == 1


def test_promise_settles_when_its_project_is_archived():
    reset()
    pid = proactive.promise_add("tell the owner when proj ships", project="proj")
    proactive.mark_project("proj", "done", "limbo rule: done verified (head abc)", by="rule")
    lines, _ = proactive.settle_linked_promises()
    assert any("was archived" in x for x in lines)
    assert db.one("SELECT status FROM promises WHERE id=?", pid)["status"] == "done"


def test_tick_writes_what_it_fixed(monkeypatch):
    reset()
    acts = proactive.Audit()
    acts.actions = ["resumed w1", "archived proj"]

    async def fake_audit(manager):
        return acts

    class Bot:
        async def audit_post(self, t):
            pass

        async def report_to_main(self, t, u):
            pass
    monkeypatch.setattr(proactive, "audit", fake_audit)
    run(proactive.tick(Bot(), use_llm=False))
    r = db.one("SELECT detail FROM audit WHERE action='proactive_fixed' ORDER BY id DESC LIMIT 1")
    assert r and "- resumed w1" in r["detail"] and "- archived proj" in r["detail"]


def test_no_open_project_is_left_unexplained_after_a_tick(monkeypatch):
    """Regression for the live failure (20:26): after a restart, agents whose claude process survived were
    re-attached and counted as working forever; a pinned DONE project, a stopped-but-open project, a long-idle
    planner and an unfinished idle builder all sat with nothing done. After one tick, every open project must be
    working, have a next step sent, or wait on the owner with exactly one pending question."""
    reset()
    m = Manager()
    old = time.time() - 3 * 3600

    async def verify(cwd, key, result, now):
        return "pass", [], "head abc; CI completed/success"
    monkeypatch.setattr(limbo, "verify", verify)

    async def quiet(sid):
        return 3600.0                                    # every session log has been quiet for an hour
    monkeypatch.setattr(proactive, "session_quiet_s", quiet)
    config.C["limbo"]["pinned_projects"] = ["pinned"]
    pinned = add(m, "pinned", result="DONE: shipped, pushed, CI green")
    relayed = add(m, "relayed", result="Committed the parser; next step is the UI")
    relayed.relaying = lambda: True                    # re-attached after a restart, process idle between turns
    stopped = add(m, "stopped", status="stopped", result="DONE: wrote the note")
    proactive.mark_project("stopped", "active", "", by="brain")
    planner = add(m, "plan", kind="planner", result="Should it run offline?")
    idle = add(m, "idle", result="Wired the API; the UI is next")
    for w in (pinned, relayed, stopped, planner, idle):
        db.ex("UPDATE workers SET last_activity=? WHERE id=?", old, w.id)
        w.last_activity = old
    sessions = {relayed.session_id}
    a = run(proactive.audit(m, **probes(sessions=sessions)))
    for key in ("pinned", "relayed", "stopped", "plan", "idle"):
        w = next(x for x in (pinned, relayed, stopped, planner, idle) if x.project == key)
        latest = db.one("SELECT * FROM workers WHERE id=?", w.id)
        assert w.busy or proactive.disposition(key, time.time(), latest), (key, a.actions, a.info)
    assert (db.kv_get("project_state") or {})["pinned"]["state"] == "waiting"        # pinned: asked, not archived
    assert relayed.busy and idle.busy                                                # next step sent
    per_project = {}
    for r in db.q("SELECT q.id, w.project FROM questions q JOIN workers w ON w.id=q.worker_id WHERE q.status='pending'"):
        per_project[r["project"]] = per_project.get(r["project"], 0) + 1
    assert all(n == 1 for n in per_project.values()), per_project                    # one question each
    n_before = sum(per_project.values())
    run(proactive.audit(m, **probes(sessions=sessions)))                             # a second tick asks nothing new
    assert db.one("SELECT COUNT(*) n FROM questions WHERE status='pending'")["n"] == n_before


def test_an_archive_answer_archives_instead_of_restarting_the_agent():
    reset()
    m = Manager()
    w = add(m, "old", status="stopped", result="DONE: selftest passed")
    qid = limbo.create_question(w.id, "old has no agent working: what next?", "old")
    db.ex("UPDATE questions SET status='answered', answer='Archive it (workers mark done).' WHERE id=?", qid)
    a = proactive.Audit()
    run(limbo.answered_questions(m, a))
    assert (db.kv_get("project_state") or {})["old"]["state"] == "done" and w.sent == []


def test_no_flip_flop_when_ci_is_running_or_the_agent_is_mid_turn(monkeypatch):
    """Regression for 21:37: a stale 'archived' outcome made the invariant report limbo after a reopen; a CI run still
    queued sent the agent back; an agent mid-turn in a long tool call (quiet session log) counted as idle; a held
    resume made the closing invariant ask the owner."""
    reset()
    # 1. stale outcome: the rule archived it long ago, the project was reopened since -> no invariant alert
    db.kv_set(limbo.KV, {"proj": {"outcome": "archived", "at": time.time() - 3600}})
    proactive.mark_project("proj", "active", "", by="brain")
    a = proactive.Audit()
    assert limbo.invariant({"proj"}, time.time(), a) == [] and not a.alerts
    # 2. CI still running: wait (explained), never resume
    sent = []

    async def verify(cwd, key, result, now):
        return "inconclusive", ["the latest CI run is still queued"], "head abc"

    async def resume(w, why, a, manager, prompt=None, sessions=None):
        sent.append(why)
        return True
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    out = asyncio.run(limbo.handle(W(project="ci"), {"last_result": "DONE: pushed", "id": "w1"}, "ci",
                                   proactive.Audit(), None, None, NOW))
    assert out == "ci_wait" and not sent and proactive.disposition("ci", time.time()) is not None
    # 3. a held resume (another agent active / budget) is explained for a while: no question to the owner
    limbo.note("held", "held", time.time())
    assert proactive.disposition("held", time.time()) is not None
    # 4. re-attached, quiet log, but the turn is open (a long tool call): working, not handled as idle
    m = Manager()
    w = add(m, "busyrepo", result="Deploying; waiting for the restart")
    w.relaying = lambda: True

    async def quiet(sid):
        return 3600.0

    async def turn_open(sid):
        return True
    monkeypatch.setattr(proactive, "session_quiet_s", quiet)
    monkeypatch.setattr(proactive, "session_turn_open", turn_open)
    a = run(proactive.audit(m, **probes(sessions={w.session_id})))
    assert any("busyrepo: working (re-attached" in x for x in a.info), a.info
    assert not any("busyrepo" in x for x in a.actions), a.actions


def test_standby_answered_nothing_new_stays_quiet(monkeypatch):
    """Live loop (12-24): a pinned, done project asked 'anything next?', the answer was 'nothing new, keep it active',
    the agent was resumed with that, answered DONE again, and the same question came back every tick."""
    reset()
    config.C["limbo"]["pinned_projects"] = ["proj"]
    m = Manager()
    w = add(m, "proj", result="DONE: shipped")
    asyncio.run(_standby(monkeypatch, w, "DONE: shipped"))
    qid = limbo.pending_question("proj")
    assert qid
    db.ex("UPDATE questions SET status='answered', answer='Nothing new is needed; keep it active and wait for his "
          "feedback.' WHERE id=?", qid)
    a = proactive.Audit()
    run(limbo.answered_questions(m, a))
    assert w.sent == [] and any("stays open quietly" in x for x in a.actions)
    out = asyncio.run(_standby(monkeypatch, w, "DONE: shipped (confirmed again)"))
    assert out == "standby" and limbo.pending_question("proj") is None              # no new question
    assert proactive.disposition("proj", time.time()) is not None                    # explained for the invariant
    proactive.mark_project("proj", "active", "the owner wrote to it", by="owner")     # new owner input: ack ends
    assert not (db.kv_get(limbo.KV) or {}).get("proj", {}).get("standby_ack")


async def _standby(monkeypatch, w, result):
    async def verify(cwd, key, result_, now):
        return "pass", [], "head abc"
    monkeypatch.setattr(limbo, "verify", verify)
    a = proactive.Audit()
    return await limbo.handle(w, {"last_result": result, "id": w.id, "last_activity": 0}, "proj", a, None, None,
                              time.time())
