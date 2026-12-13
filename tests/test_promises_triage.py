"""Offline tests: promises are deduped at capture, linked to the turn's worker and settled when it finishes, vague
ones expire, existing duplicates collapse; worker questions are triaged before reaching the owner.

Root causes (live: ~30 open promises, ~15 of them 'I'll tell you once it's deployed' variants, nagged for hours):
capture only deduped exact text, nothing linked a promise to the work it waited on, so nothing could ever settle
it, and vague ones never expired. Worker questions went to the owner unless memories settled them verbatim."""
import asyncio
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, config, db, llm, proactive  # noqa: E402

LIVE_DUPES = ["I'll tell you once it's deployed.", "I'll tell you once that change is deployed.",
              "I'll tell you once it's deployed and I've confirmed it works.", "I'll tell you plainly either way.",
              "I'll message you once I've confirmed it works."]


def reset():
    for t in ("promises", "workers", "audit", "questions", "memories"):
        db.ex(f"DELETE FROM {t}")


def worker(status="running", turns=2, result=""):
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, "proj", "/tmp/proj", "builder", str(uuid.uuid4()), 1, status,
          time.time(), "t", turns, result)
    return wid


def test_live_duplicates_merge_at_capture():
    reset()
    ids = set()
    for t in LIVE_DUPES:
        ids |= set(proactive.capture_promises(t, "main"))
    assert len(ids) == 1, ids
    assert db.one("SELECT merged FROM promises")["merged"] == len(LIVE_DUPES) - 1
    assert len(proactive.capture_promises("I'll tell you once the ledger export finishes on the build server.",
                                          "main")) == 1
    assert db.one("SELECT COUNT(*) c FROM promises WHERE status='open'")["c"] == 2   # a specific one stays apart


def test_existing_duplicates_collapse_idempotently():
    reset()
    for t in LIVE_DUPES:
        db.ex("INSERT INTO promises(text,created,source,status) VALUES(?,?,?, 'open')", t, time.time(), f"s{t[:5]}")
    out = proactive.collapse_duplicate_promises()
    assert len(out) == len(LIVE_DUPES) - 1 and proactive.collapse_duplicate_promises() == []
    assert db.one("SELECT COUNT(*) c FROM promises WHERE status='open'")["c"] == 1
    assert db.one("SELECT 1 FROM audit WHERE action='promise_collapse'")
    kept = db.one("SELECT text FROM promises WHERE status='open'")["text"]
    assert "plainly either way" in kept and "confirmed it works" in kept   # wording kept, not lost


def test_linked_promise_settles_when_worker_finishes():
    reset()
    wid = worker(turns=2)
    [pid] = proactive.capture_promises("I'll tell you once it's deployed.", "main", worker_id=wid)
    assert db.one("SELECT worker_id, link_turns FROM promises WHERE id=?", pid)["link_turns"] == 2
    lines, _ = proactive.settle_linked_promises()
    assert lines == []                                                  # still working
    db.ex("UPDATE workers SET turns=3, status='idle', last_result='DONE: deployed 5b47ec4, healthy' WHERE id=?", wid)
    lines, _ = proactive.settle_linked_promises()
    assert len(lines) == 1 and "ONCE" in lines[0] and "5b47ec4" in lines[0] and wid not in lines[0]
    r = db.one("SELECT status, note FROM promises WHERE id=?", pid)
    assert r["status"] == "done" and r["note"].startswith("auto: worker")
    assert proactive.settle_linked_promises() == ([], [])              # told once


def test_vague_unlinked_promise_expires_quietly():
    reset()
    [pid] = proactive.capture_promises("I'll tell you plainly either way.", "main")
    db.ex("UPDATE promises SET created=created-86400, touched=touched-86400 WHERE id=?", pid)
    lines, expired = proactive.settle_linked_promises()
    assert expired == [pid] and lines == []
    assert db.one("SELECT status FROM promises WHERE id=?", pid)["status"] == "expired"
    # an explicit promise (memory tool, not auto-captured) never expires silently
    pid2 = proactive.promise_add("Report the backup result", None, "main")
    db.ex("UPDATE promises SET created=created-86400, touched=touched-86400 WHERE id=?", pid2)
    assert proactive.settle_linked_promises()[1] == []


def test_brain_links_the_turns_worker():
    b = brain_mod.Brain.__new__(brain_mod.Brain)

    async def run_tool(name, inp, key):
        return "sent to wab12; verified: turn in flight"
    b._run_tool = run_tool
    u = type("U", (), {"name": "workers", "input": {"action": "send", "worker_id": "wab12", "text": "do x"}})()
    asyncio.run(b._checked_tool(u, "main", ["x"], set()))
    assert b._turn_worker["main"] == "wab12"


def _triage(answer, question, options=None):
    orig = llm.quick
    calls = []

    async def quick(prompt, **kw):
        calls.append(prompt)
        return answer
    llm.quick = quick
    try:
        return asyncio.run(brain_mod.brain.try_autoanswer("w1 [builder] proj", question, options or [])), calls
    finally:
        llm.quick = orig


def test_triage_answers_engineering_questions_itself():
    reset()
    db.ex("INSERT INTO questions(id,worker_id,question,answer,status,created,answered) VALUES('q0','w0',"
          "'Should I run the full test suite before pushing?','yes, always',  'answered', 0, 1)")
    ans, calls = _triage("ANSWER: retry with backoff, 3 attempts (sensible default)",
                         "The upload flakes sometimes; should I add a retry or stop and ask?")
    assert ans.startswith("retry with backoff") and calls
    assert "earlier answers" in calls[0] and "full test suite" in calls[0]   # past owner answers are used
    assert db.one("SELECT detail FROM audit WHERE action='question_triage'")["detail"].startswith("answered")


def test_triage_escalates_owner_only_without_asking_the_model():
    reset()
    for q in ("Which colour scheme do you prefer for the landing page?", "Should I buy the $49 plan?",
              "Do you want me to publish the release to the store now?"):
        ans, calls = _triage("ANSWER: sure", q)
        assert ans is None and calls == [], q                 # code-enforced: always the owner's call
    ans, _ = _triage("ASK: needs the owner's account", "Can you sort out the vendor login?")
    assert ans is None
    assert config.get("behaviour.question_triage") is True


def test_thread_state_promise_resolves_only_on_the_live_discord_state():
    reset()
    pid = proactive.promise_add("Tell the owner when the duplicate threads are gone", None, "main")
    state = {"dups": ["inis: 'inis' 1, 'inis' 2"]}

    class Bot:
        async def verify_threads(self, screenshot=True):
            return {"duplicates": state["dups"], "paused_labels": [], "no_agent": [],
                    "threads": [{"name": "inis", "archived": False}], "text": "LIVE Discord threads (API): ..."}
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b.bot = Bot()
    out = asyncio.run(b._run_tool("memory", {"action": "resolve", "id": pid, "text": "duplicates archived, checked",
                                            "kind": None, "expires": None, "mode": None, "start": None,
                                            "end": None, "rrule": None, "duration_minutes": None,
                                            "break_through": None}, "main"))
    assert out.startswith("ERROR: not resolved") and "LIVE Discord threads" in out
    state["dups"] = []
    out = asyncio.run(b._run_tool("memory", {"action": "resolve", "id": pid, "text": "duplicates archived, checked",
                                            "kind": None, "expires": None, "mode": None, "start": None,
                                            "end": None, "rrule": None, "duration_minutes": None,
                                            "break_through": None}, "main"))
    assert out == "resolved"
    assert "verified live: inis" in db.one("SELECT note FROM promises WHERE id=?", pid)["note"]
