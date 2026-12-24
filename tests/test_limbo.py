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
    reset()
    assert limbo.decide("owner", None, [], 0, NOW) == "waiting"
    assert limbo.decide("done", "pass", [], 0, NOW) == "archive"
    assert limbo.decide("done", "fail", [], 0, NOW) == "resume"                 # no idle wait for a failed check
    assert limbo.decide("unfinished", None, [], 60, NOW) == "not_yet"           # idle 1 min < 20
    assert limbo.decide("unfinished", None, [], 3600, NOW) == "resume"
    assert limbo.decide("unfinished", None, [NOW - 600], 3600, NOW) == "cooldown"
    assert limbo.decide("unfinished", None, [NOW - 5 * 3600, NOW - 3 * 3600, NOW - 3000], 3600, NOW) == "cap"
    assert limbo.decide("unfinished", None, [NOW - 7 * 3600] * 3, 3600, NOW) == "resume"   # outside the window


class W:
    def __init__(self, wid="w1", project="proj", idle=3600):
        self.id, self.project, self.cwd = wid, project, "/tmp/proj"
        self.last_activity = NOW - idle
        self.sent = []


def run_handle(result, monkeypatch, check=("pass", [], "head abc"), idle=3600, resumes=None):
    reset()
    if resumes:
        db.kv_set(limbo.KV, {"proj": {"resumes": resumes}})
    marks, sent, questions = [], [], []

    async def verify(cwd, key, result_, now):
        return check

    async def resume(w, why, a, manager, prompt=None, sessions=None):
        sent.append(prompt)
        return True
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(proactive, "mark_project", lambda k, s, n="", until=None, **kw: marks.append((k, s, n)))
    monkeypatch.setattr(limbo, "create_question", lambda wid, text, key, bot=None, **kw: questions.append(text) or "q123")
    a = proactive.Audit()
    out = asyncio.run(limbo.handle(W(idle=idle), {"last_result": result}, "proj", a, None, None, NOW))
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


def test_unfinished_is_resumed_then_waits_on_the_owner_at_the_cap(monkeypatch):
    out, marks, sent, q, a = run_handle("Wrote the parser; next step is the UI", monkeypatch)
    assert out == "resumed" and "Continue with the next concrete step" in sent[0]
    out, marks, sent, q, a = run_handle("Wrote the parser; next step is the UI", monkeypatch,
                                        resumes=[NOW - 5 * 3600, NOW - 3 * 3600, NOW - 3000])
    assert out == "cap" and not sent and marks[0][:2] == ("proj", "waiting") and "resumed its agent 3 times" in q[0]
    out, *_ = run_handle("Wrote the parser", monkeypatch, idle=120)
    assert out == "not_yet"


def test_owner_only_items_become_waiting_with_a_question(monkeypatch):
    out, marks, sent, q, a = run_handle("Built and tested.\nOWNER-ONLY: approve the store listing", monkeypatch)
    assert out == "waiting" and marks[0][:2] == ("proj", "waiting") and not sent
    assert "approve the store listing" in q[0] and a.alerts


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
    assert marks == [("proj", "active")] and "answered your open items: go ahead" in sent[0]
    assert db.kv_get(limbo.KV_QUESTIONS) == {}


def test_idle_time_comes_from_the_persisted_record_not_the_fresh_in_memory_one(monkeypatch):
    """After a restart every loaded worker looked active (fresh in-memory last_activity), so the rule waited 20 min
    even for agents idle for hours."""
    reset()
    sent = []

    async def resume(w, why, a, manager, prompt=None, sessions=None):
        sent.append(prompt)
        return True
    monkeypatch.setattr(proactive, "_resume", resume)
    a = proactive.Audit()
    w = W(idle=5)                                  # in memory: just loaded
    out = asyncio.run(limbo.handle(w, {"last_result": "Wrote the parser", "last_activity": NOW - 3 * 3600},
                                   "proj", a, None, None, NOW))
    assert out == "resumed" and sent
