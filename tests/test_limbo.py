"""Offline: the 'no suspended limbo' rule. A project whose agent is idle/suspended is archived when its DONE is
verified, resumed with the audit's evidence when the check fails, resumed with 'continue' when unfinished (with a
cool-down and a cap, after which it waits on the owner), and made WAITING with a pending question when only
owner-only items remain. Messages to agents only state what the audit found. The invariant flags regressions."""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, limbo, proactive  # noqa: E402

NOW = 1_800_000_000.0
CLEAN = {"repo": "git", "head": "abc fix", "head_ts": str(int(NOW) - 3600), "dirty": "0", "remotes": "1",
         "upstream": "origin/main", "ahead": "0", "ci": "completed/success"}


def reset():
    config.C["limbo"] = {"enabled": True, "idle_minutes": 20, "resume_cap": 3, "window_hours": 6,
                         "cooldown_minutes": 30, "head_max_age_days": 0, "exempt_projects": [], "live_urls": {}}
    db.kv_set(limbo.KV, {})
    db.kv_set(limbo.KV_QUESTIONS, {})
    db.kv_set("limbo_waiting_told", [])


def test_classify():
    assert limbo.classify("DONE: shipped v2 and pushed") == "done"
    assert limbo.classify("Finished the import.") == "done"
    assert limbo.classify("Built it.\nOWNER-ONLY: approve the Play listing; enter the 2FA code") == "owner"
    assert limbo.classify("All set except one thing: waiting on you for the DNS login") == "owner"
    assert limbo.classify("Committed the parser, next step is the UI") == "unfinished"
    assert limbo.owner_items("x\nOWNER-ONLY: approve the listing") == "approve the listing"


def test_judge_verification():
    reset()
    assert limbo.judge(CLEAN, "DONE", NOW)[0] == "pass"
    assert limbo.judge({**CLEAN, "dirty": "2"}, "DONE", NOW)[1] == ["2 uncommitted file(s)"]
    assert "1 commit(s) not pushed" in limbo.judge({**CLEAN, "ahead": "1"}, "DONE", NOW)[1]
    assert "not pushed" in limbo.judge({**CLEAN, "upstream": ""}, "DONE", NOW)[1][0]
    assert limbo.judge({**CLEAN, "remotes": "0", "upstream": ""}, "DONE", NOW)[0] == "pass"     # local-only repo
    assert "ended failure" in limbo.judge({**CLEAN, "ci": "completed/failure"}, "DONE", NOW)[1][0]
    assert limbo.judge({**CLEAN, "ci": "in_progress/"}, "DONE", NOW)[0] == "inconclusive"
    assert limbo.judge({"repo": "none"}, "DONE: ordered the part, confirmation saved", NOW)[0] == "pass"
    assert limbo.judge({"repo": "none"}, "DONE with the order; still need to track delivery", NOW)[0] == "fail"
    assert limbo.judge(CLEAN, "DONE", NOW, url_status=502)[0] == "fail"
    config.C["limbo"]["head_max_age_days"] = 1
    assert limbo.judge({**CLEAN, "head_ts": str(int(NOW) - 3 * 86400)}, "DONE", NOW)[0] == "fail"


def test_decide_state_machine():
    """Two states only: archive, or a next step now (no waiting, standby, cooldown or idle wait)."""
    reset()
    assert limbo.decide("owner", None, [], 0, NOW) == "owner_continue"
    assert limbo.decide("done", "pass", [], 0, NOW) == "archive"
    assert limbo.decide("done", "fail", [], 0, NOW) == "resume"
    assert limbo.decide("done", "ci_wait", [], 0, NOW) == "ci_resume"
    assert limbo.decide("unfinished", None, [], 60, NOW) == "resume"            # just idle: next step at once
    assert limbo.decide("unfinished", None, [NOW - 600], 3600, NOW) == "resume"  # no cooldown
    assert limbo.decide("unfinished", None, [NOW - 5 * 3600, NOW - 3 * 3600, NOW - 3000], 3600, NOW) == "cap"
    assert limbo.decide("unfinished", None, [NOW - 7 * 3600] * 3, 3600, NOW) == "resume"   # outside the window


class W:
    def __init__(self, wid="w1", project="proj", idle=3600):
        self.id, self.project, self.cwd = wid, project, "/tmp/proj"
        self.last_activity = NOW - idle
        self.sent = []


def run_handle(result, monkeypatch, check=("pass", [], "head abc"), idle=3600, resumes=None, row=None):
    reset()
    if resumes:
        db.kv_set(limbo.KV, {"proj": {"resumes": resumes}})
    marks, sent, questions = [], [], []

    async def verify(cwd, key, result_, now, on=None):
        return check

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(prompt)
        return True
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(proactive, "mark_project", lambda k, s, n="", until=None, **kw: marks.append((k, s, n)))
    monkeypatch.setattr(limbo, "create_question", lambda wid, text, key, bot=None, **kw: questions.append(text) or "q123")
    a = proactive.Audit()
    out = asyncio.run(limbo.handle(W(idle=idle), {"last_result": result, **(row or {})}, "proj", a, None, None, NOW))
    return out, marks, sent, questions, a


def test_done_verified_is_archived(monkeypatch):
    out, marks, sent, q, a = run_handle("DONE: released 1.2, pushed", monkeypatch)
    assert out == "archived" and marks[0][:2] == ("proj", "done") and not sent
    assert any("archived" in x for x in a.actions)


def test_done_unverified_is_resumed_with_the_audit_evidence(monkeypatch):
    out, marks, sent, q, a = run_handle("DONE: all good", monkeypatch,
                                        check=("fail", ["2 uncommitted file(s)"], "head abc fix"))
    assert out == "resumed" and not marks
    msg = sent[0]
    assert "The automatic check found something open: 2 uncommitted file(s)" in msg and "checked: head abc fix" in msg
    assert "is done" not in msg.lower().replace("says the task is done", "")   # never asserts done/undone itself


def test_unfinished_gets_a_next_step_then_is_archived_unfinished_at_the_cap(monkeypatch):
    from aetheris import runstate
    db.kv_set(runstate.KV_RESTORE, {})
    out, marks, sent, q, a = run_handle("Wrote the parser; next step is the UI", monkeypatch)
    assert out == "resumed" and "Next step" in sent[0]
    out, marks, sent, q, a = run_handle("Wrote the parser; next step is the UI", monkeypatch,
                                        resumes=[NOW - 5 * 3600, NOW - 3 * 3600, NOW - 3000])
    assert out == "archived" and not sent and not q and marks[0][:2] == ("proj", "done")
    assert db.kv_get(runstate.KV_RESTORE)["proj"]["revive"] is True          # the governor restores it later
    out, *_ = run_handle("Wrote the parser", monkeypatch, idle=120)
    assert out == "resumed"                                                    # no idle wait


def test_owner_only_items_are_bundled_and_the_agent_continues(monkeypatch):
    from aetheris import runstate
    db.kv_set(runstate.KV_OWNER, {})
    out, marks, sent, q, a = run_handle("Built and tested.\nOWNER-ONLY: approve the store listing", monkeypatch,
                                        row={"id": "w1"})
    assert out == "resumed" and not q and not marks and "Don't wait" in sent[0]
    assert "approve the store listing" in db.kv_get(runstate.KV_OWNER)["proj"]["items"]


def test_invariant_flags_a_project_still_in_limbo_after_the_rule_acted():
    reset()
    a = proactive.Audit()
    limbo.note("proj", "archived", NOW)
    assert limbo.invariant({"proj"}, NOW + 600, a) and a.alerts
    a = proactive.Audit()
    limbo.note("other", "unhandled", NOW)
    limbo.note("other", "unhandled", NOW + 600)
    assert limbo.invariant({"other"}, NOW + 1200, a)
    a = proactive.Audit()
    limbo.note("fine", "resumed", NOW)
    assert limbo.invariant({"fine"}, NOW + 600, a) == []


def test_answered_question_reopens_the_project_and_resumes_the_agent(monkeypatch):
    reset()
    marks = []
    monkeypatch.setattr(proactive, "mark_project", lambda k, s, n="", until=None, **kw: marks.append((k, s)))
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,answer) "
          "VALUES('qlimbo1','w1','x','[]','normal','answered',?,'go ahead')", time.time())
    db.kv_set(limbo.KV_QUESTIONS, {"qlimbo1": {"key": "proj", "wid": "w1"}})
    sent = []

    class Wk:
        id, project = "w1", "proj"

        async def send(self, text):
            sent.append(text)
    m = types.SimpleNamespace(get_or_load=lambda wid: Wk() if wid == "w1" else None)
    a = proactive.Audit()
    asyncio.run(limbo.answered_questions(m, a))
    assert marks == [("proj", "active")] and f"{config.OWNER} answered your open items: go ahead" in sent[0]
    assert db.kv_get(limbo.KV_QUESTIONS) == {}


def test_idle_time_comes_from_the_persisted_record_not_the_fresh_in_memory_one(monkeypatch):
    """After a restart every loaded worker looked active (fresh in-memory last_activity), so the rule waited 20 min
    even for agents idle for hours."""
    reset()
    sent = []

    async def resume(w, why, a, manager, prompt=None, sessions=None, **kw):
        sent.append(prompt)
        return True
    monkeypatch.setattr(proactive, "_resume", resume)
    a = proactive.Audit()
    w = W(idle=5)                                  # in memory: just loaded
    out = asyncio.run(limbo.handle(w, {"last_result": "Wrote the parser", "last_activity": NOW - 3 * 3600},
                                   "proj", a, None, None, NOW))
    assert out == "resumed" and sent


# ---------------------------------------------------------------- repeats (live 12-24: the audit re-asked the same
# question with a new id every tick once triage had answered it, and each answer restarted the agent)
class Wk:
    def __init__(self, wid):
        self.id, self.project, self.sent = wid, "proj", []

    async def send(self, text):
        self.sent.append(text)


def fresh(window=12):
    reset()
    config.C["limbo"]["repeat_window_hours"] = window
    for t in ("questions", "workers"):
        db.ex(f"DELETE FROM {t}")
    for k in (limbo.KV_ASKED, limbo.KV_DELIVERED, limbo.KV_SETTLED, "project_state"):
        db.kv_set(k, None)


def add_worker(wid, result="OWNER-ONLY: enter the 2FA code"):
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, "proj", "/tmp/proj", "builder", "s-" + wid, None, "idle",
          time.time(), "t", 1, result)


def age(qid, created_s, answered_s=None, answer=None, by="aetheris"):
    """Move a question back in time (out of this tick) and optionally answer it."""
    now = time.time()
    db.ex("UPDATE questions SET created=? WHERE id=?", now - created_s, qid)
    if answer is not None:
        db.ex("UPDATE questions SET status='answered', answer=?, answered=?, answered_by=? WHERE id=?", answer,
              now - (answered_s if answered_s is not None else created_s - 5), by, qid)


def deliver(workers, monkeypatch):
    monkeypatch.setattr(proactive, "mark_project", lambda k, s, n="", until=None, **kw: None)
    m = types.SimpleNamespace(get_or_load=lambda wid: workers.get(wid))
    a = proactive.Audit()
    asyncio.run(limbo.answered_questions(m, a))
    return a


def teardown_function(_):
    """Leave no worker/question of these tests behind (other files' cards follow workers' projects)."""
    db.ex("DELETE FROM questions WHERE worker_id LIKE 'wl%'")
    db.ex("DELETE FROM workers WHERE id LIKE 'wl%'")
    for k in (limbo.KV_ASKED, limbo.KV_DELIVERED, limbo.KV_SETTLED, limbo.KV_QUESTIONS):
        db.kv_set(k, None)


def n_questions():
    return db.one("SELECT COUNT(*) n FROM questions")["n"]


def test_normalize_and_similarity():
    a = "proj-alpha: only you can do what is left: enter the code for w3f2a (idle 45 min, q1a2b3c)"
    b = "Proj-Alpha:  only you can do what is left: enter the code for w9c01 (idle 112 min, qffee12)"
    assert limbo.normalize(a) == limbo.normalize(b) and limbo.same_question(a, b)
    assert limbo.same_question("proj has no agent working (last result: deployed 1.2.3). What next?",
                               "proj has no agent working (last result: deployed 1.2.4!). What next")
    assert not limbo.same_question("proj: only you can do what is left: approve the Play listing",
                                   "proj: the audit resumed its agent 3 times and it is still not finished")


def test_repeat_answered_by_triage_reuses_the_id_and_is_not_resent(monkeypatch):
    fresh()
    add_worker("wl1")
    text = "proj: only you can do what is left: enter the 2FA code (idle 30 min)"
    q1 = limbo.create_question("wl1", text, "proj")
    age(q1, 900, 880, "The owner already gave this answer: the code is in the vault")
    wl1 = Wk("wl1")
    a = deliver({"wl1": wl1}, monkeypatch)
    assert len(wl1.sent) == 1 and n_questions() == 1
    # (3) triage answered: never "<owner> answered", but Aetheris from the owner's earlier answer
    assert f"{config.OWNER} answered" not in wl1.sent[0]
    assert f"{config.NAME} answered your open items from {config.OWNER}'s earlier answer" in wl1.sent[0]
    assert any(f"(from {config.OWNER}'s earlier answer)" in x for x in a.actions)
    # (1) the agent comes back with the same items: same id, no new question, nothing resent, no restart
    q2 = limbo.create_question("wl1", text.replace("30 min", "75 min"), "proj")
    assert q2 == q1 and n_questions() == 1
    deliver({"wl1": wl1}, monkeypatch)
    assert len(wl1.sent) == 1
    assert db.one("SELECT 1 FROM audit WHERE action='question_repeat_suppressed' AND detail LIKE ?",
                  f"proj: same as {q1}%")
    # the project counts as waiting on that answer (no closing-invariant question) while the agent is unchanged
    assert limbo.pending_question("proj") == q1
    assert proactive.disposition("proj", time.time()) is not None
    db.ex("UPDATE workers SET last_result='Entered the code, next step is the release' WHERE id='wl1'")
    assert limbo.pending_question("proj") is None                     # a new result ends it


def test_repeat_goes_to_an_agent_that_never_got_it_once(monkeypatch):
    fresh()
    add_worker("wl1")
    text = "proj has no agent working and nothing queued. What should happen next: give it a task, or archive it?"
    q1 = limbo.create_question("wl1", text, "proj")
    age(q1, 900, 880, "Continue with the release", by="owner")
    wl1, wl2 = Wk("wl1"), Wk("wl2")
    deliver({"wl1": wl1, "wl2": wl2}, monkeypatch)
    assert f"{config.OWNER} answered your open items: Continue with the release" in wl1.sent[0]
    add_worker("wl2")
    assert limbo.create_question("wl2", text, "proj") == q1 and n_questions() == 1
    deliver({"wl1": wl1, "wl2": wl2}, monkeypatch)
    deliver({"wl1": wl1, "wl2": wl2}, monkeypatch)
    assert len(wl2.sent) == 1 and "Continue with the release" in wl2.sent[0] and len(wl1.sent) == 1


def test_repeat_window_is_configurable(monkeypatch):
    fresh(window=1)
    add_worker("wl1")
    text = "proj: only you can do what is left: enter the 2FA code"
    q1 = limbo.create_question("wl1", text, "proj")
    age(q1, 3 * 3600, 2 * 3600, "done it")                          # answered 2 h ago, window 1 h
    q2 = limbo.create_question("wl1", text, "proj")
    assert q2 != q1 and n_questions() == 2


def test_triage_answer_already_delivered_under_another_id_is_not_resent(monkeypatch):
    """A repeat created under a new id anyway (e.g. by an agent's own path) and answered by triage: the agent that
    already got the answer to the same question is not sent it again nor restarted."""
    fresh()
    add_worker("wl1")
    text = "proj: only you can do what is left: enter the 2FA code"
    q1 = limbo.create_question("wl1", text, "proj")
    age(q1, 900, 880, "the code is in the vault", by="owner")
    wl1 = Wk("wl1")
    deliver({"wl1": wl1}, monkeypatch)
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,answer,answered,answered_by) "
          "VALUES('qrep001','wl1',?,'[]','normal','answered',?,'The owner already gave this answer','',?)", text,
          time.time(), "aetheris")
    db.kv_set(limbo.KV_QUESTIONS, {"qrep001": {"key": "proj", "wid": "wl1"}})
    a = deliver({"wl1": wl1}, monkeypatch)
    assert len(wl1.sent) == 1 and any("not resent" in x for x in a.info)
    # a new, different answer from the owner himself still goes through
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,answer,answered,answered_by) "
          "VALUES('qrep002','wl1',?,'[]','normal','answered',?,'use the backup code instead',?, 'owner')", text,
          time.time(), time.time())
    db.kv_set(limbo.KV_QUESTIONS, {"qrep002": {"key": "proj", "wid": "wl1"}})
    deliver({"wl1": wl1}, monkeypatch)
    assert len(wl1.sent) == 2 and "use the backup code instead" in wl1.sent[1]


def test_never_two_questions_for_one_project_in_one_tick():
    fresh()
    add_worker("wl1")
    q1 = limbo.create_question("wl1", "proj: only you can do what is left: approve the listing", "proj")
    db.ex("UPDATE questions SET status='answered', answer='approved', answered=?, answered_by='aetheris' "
          "WHERE id=?", time.time(), q1)                              # triage answered within seconds
    q2 = limbo.create_question("wl1", "proj has no agent working and nothing queued. What next?", "proj")
    assert q2 == q1 and n_questions() == 1
    q3 = limbo.create_question("wl9", "other: only you can do it", "other")   # another project: its own
    assert q3 != q1 and n_questions() == 2
    age(q1, 3600)                                                     # a later tick: a different question is new
    q4 = limbo.create_question("wl1", "proj has no agent working and nothing queued. What next?", "proj")
    assert q4 != q1 and n_questions() == 3




def test_the_check_runs_on_the_agents_host_and_a_missing_directory_is_never_a_pass(monkeypatch):
    from aetheris import host
    seen = []

    async def sh(cmd, timeout=60, **kw):
        seen.append(kw)
        return 0, "repo=missing"
    monkeypatch.setattr(host, "sh", sh)
    w = W()
    w._on = lambda: {"target": "user@other-host"}
    verdict, reasons, _ = asyncio.run(limbo.verify(w.cwd, "proj", "DONE: ok", NOW, limbo.agent_host(w)))
    assert seen == [{"target": "user@other-host"}] and verdict == "inconclusive" and "not found" in reasons[0]
    assert limbo.agent_host(W()) == {}


def test_done_with_a_later_resume_time_is_paused_until_then(monkeypatch):
    iso = time.strftime("%Y-%m-%dT%H:%M+00:00", time.gmtime(NOW + 86400))
    out, marks, sent, *_ = run_handle(f"DONE: first part\nRESUME-AT: {iso}", monkeypatch)
    assert out == "paused" and marks[0][:2] == ("proj", "paused") and not sent
    old = time.strftime("%Y-%m-%dT%H:%M+00:00", time.gmtime(NOW - 86400))
    for line in (f"RESUME-AT: {old}", "RESUME-AT: 2099-99-99T10:00"):
        assert run_handle("DONE: first part\n" + line, monkeypatch)[0] == "archived"
