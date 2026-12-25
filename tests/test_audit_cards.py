"""Offline audit: question cards (api.show_question_card) are never shown twice for the same question (duplicate_card),
are held while the owner's hold is on or while the owner waits for a reply (critical breaks through), and are shown
after the reply (inbox._drain). bot._tick skips remind_questions and the welcome-back brief while on hold or while
the owner waits."""
import asyncio
import json
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import api, app_hub, app_stream, availability as av, bot as bot_mod, db, hold, inbox  # noqa: E402

CARDS = []


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for t in ("questions", "memories", "outbox", "workers"):
        db.ex(f"DELETE FROM {t}")
    for k in (api.CARDS, api.CARDS_SHOWN, hold.KV):
        db.kv_set(k, None)
    CARDS.clear()
    inbox._pending.clear()
    inbox._owner_turn.clear()
    inbox._drainers.clear()
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit",
                        lambda thread, kind, data=None, *a, **k: CARDS.append((thread, kind, data)))
    monkeypatch.setattr(app_hub, "threads_changed", lambda: None)
    monkeypatch.setattr(av, "route", lambda urgency, a=None: "dm")
    yield
    inbox._pending.clear()
    inbox._owner_turn.clear()
    inbox._drainers.clear()


def worker(wid, project):
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, project, "/tmp/" + project, "builder", "s-" + wid, None, "running",
          time.time(), "t", 1)


def ask(qid, question, wid="w1", project="proj", urgency="normal", by_guest=False):
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES(?,?,?,?,?,?,?)",
          qid, wid, question, json.dumps(["A", "B"]), urgency, "pending", time.time())
    data = {"qid": qid, "worker_id": wid, "project": project, "question": question, "options": ["A", "B"],
            "urgency": urgency}
    if by_guest:
        data["by_guest"] = True
    api.hold_question_card(qid, data)


def shown_qids():
    return [c[2]["qid"] for c in CARDS if c[1] == "question" and c[0] == "main"]


# ---------- duplicates ----------

def test_exact_duplicate_same_worker_never_shown_twice():
    worker("w1", "proj")
    ask("q1", "Which database should the new service use?")
    ask("q2", "  which database should the NEW service   use? ")      # same text, other whitespace/case
    assert api.show_question_card("q1")
    assert not api.show_question_card("q2")
    assert shown_qids() == ["q1"]
    assert "q2" in db.kv_get(api.CARDS_SHOWN)                         # marked: never shown later either
    assert not api.show_question_card("q2", force=True)
    assert api.show_pending_cards() == []
    assert db.one("SELECT 1 FROM audit WHERE action='question_card_duplicate' AND detail LIKE 'q2 = q1%'")


def test_nearly_same_text_same_project_other_worker_is_duplicate():
    worker("w1", "proj")
    worker("w2", "proj")
    ask("q1", "Should the release pipeline publish the android build to the beta track today", wid="w1")
    ask("q2", "Should the release pipeline publish the android build to the beta track today please", wid="w2")
    assert api.show_question_card("q1")
    assert not api.show_question_card("q2")
    assert shown_qids() == ["q1"]


def test_same_text_other_project_is_not_duplicate():
    worker("w1", "proj")
    worker("w2", "other")
    ask("q1", "Which database should the new service use?", wid="w1", project="proj")
    ask("q2", "Which database should the new service use?", wid="w2", project="other")
    assert api.show_question_card("q1")
    assert api.show_question_card("q2")
    assert shown_qids() == ["q1", "q2"]


def test_different_question_same_worker_is_shown():
    worker("w1", "proj")
    ask("q1", "Which database should the new service use for the analytics events?")
    ask("q2", "What colour should the header of the landing page be in dark mode?")
    assert api.show_question_card("q1") and api.show_question_card("q2")


def test_answered_original_does_not_block_new_card():
    worker("w1", "proj")
    ask("q1", "Which database should the new service use?")
    assert api.show_question_card("q1")
    api.answer_question("q1", "postgres")
    ask("q2", "Which database should the new service use?")
    assert api.show_question_card("q2")                               # the first one is no longer pending


def test_audit_question_repeating_a_recently_answered_one_gets_that_answer_not_a_card():
    """Live 12-24: the audit re-asked the same owner question under a new id every tick once triage had answered
    it. A card for an audit (limbo) question that repeats this project's question answered within
    limbo.repeat_window_hours (ids/numbers/case ignored) is not shown; it gets the earlier answer, by Aetheris."""
    from aetheris import limbo
    worker("w1", "proj")
    ask("q1", "proj: only you can do what is left: enter the 2FA code (idle 30 min)")
    api.answer_question("q1", "the code is in the vault")
    ask("q2", "proj: only you can do what is left: enter the 2FA code (idle 95 min)")
    db.kv_set(limbo.KV_ASKED, {"q2": {"key": "proj", "wid": "w1"}})
    try:
        assert not api.show_question_card("q2") and shown_qids() == []
        r = db.one("SELECT status, answer, answered_by FROM questions WHERE id='q2'")
        assert (r["status"], r["answer"], r["answered_by"]) == ("answered", "the code is in the vault", "aetheris")
        ask("q3", "proj: the audit resumed its agent 3 times and it is still not finished; continue?")
        db.kv_set(limbo.KV_ASKED, {"q3": {"key": "proj", "wid": "w1"}})
        assert api.show_question_card("q3")                            # a different question is shown
    finally:
        db.kv_set(limbo.KV_ASKED, None)


def test_unshown_pending_original_does_not_block():
    worker("w1", "proj")
    ask("q1", "Which database should the new service use?")
    ask("q2", "Which database should the new service use?")
    assert api.show_question_card("q2")                               # q1 was never shown: q2 goes first
    assert not api.show_question_card("q1")


def test_short_different_questions_are_not_duplicates():
    worker("w1", "proj")
    ask("q1", "Is it OK to merge?")
    ask("q2", "Is it OK to delete?")
    assert api.show_question_card("q1")
    assert api.show_question_card("q2")


def test_null_worker_other_project_not_duplicate():
    ask("q1", "Approve the deploy?", wid=None, project="proj")
    ask("q2", "Approve the deploy?", wid=None, project="other")
    assert api.show_question_card("q1")
    assert api.show_question_card("q2")


# ---------- hold / owner waiting ----------

def test_held_while_hold_active_critical_breaks_through():
    worker("w1", "proj")
    hold.set_hold("owner", "test")
    assert hold.active()
    ask("q1", "Which database should the new service use?")
    ask("q2", "The disk on the web server is full, delete old backups now?", urgency="critical")
    assert not api.show_question_card("q1")
    assert "q1" not in (db.kv_get(api.CARDS_SHOWN) or [])           # held, not consumed
    assert api.show_question_card("q2")
    assert shown_qids() == ["q2"]
    assert api.show_pending_cards() == []                            # still on hold
    hold.clear("owner")
    assert api.show_pending_cards() == ["q1"]


def test_held_by_stop_directive():
    worker("w1", "proj")
    db.ex("INSERT INTO memories(kind,text,active,created) VALUES('directive','stop everything',1,?)", time.time())
    assert hold.active()
    ask("q1", "Which database should the new service use?")
    assert not api.show_question_card("q1")
    assert api.show_question_card("q1", force=True)                   # force bypasses the hold


def test_held_while_owner_waits():
    worker("w1", "proj")
    ask("q1", "Which database should the new service use?")
    ask("q2", "Production is down, roll back the release?", urgency="critical")
    inbox._pending["main"] = [{"text": "hi"}]
    assert inbox.owner_waiting()
    assert not api.show_question_card("q1")
    assert api.show_question_card("q2")
    inbox._pending["main"] = []
    inbox._owner_turn["main"] = time.time()                          # reply being written
    assert not api.show_question_card("q1")
    inbox._owner_turn.clear()
    assert api.show_question_card("q1")
    assert shown_qids() == ["q2", "q1"]


def test_drain_shows_held_cards_after_reply(monkeypatch):
    worker("w1", "proj")
    monkeypatch.setattr(app_stream, "brain_input", lambda key, text, where: None)
    seen = {}

    class Brain:
        turn_tasks = {}

        async def handle(self, key, text, where, *a, **k):
            # an agent asks while the owner waits: its card is held
            ask("q1", "Which database should the new service use?")
            seen["during"] = api.show_question_card("q1")
            seen["waiting"] = inbox.owner_waiting()
            return "Here is my answer."

    async def go():
        reply = await inbox.submit(Brain(), "main", "hello", "app")
        seen["after_reply_before_finally"] = list(shown_qids())
        await inbox._drainers["main"]
        return reply

    reply = asyncio.run(go())
    assert reply == "Here is my answer."
    assert seen["during"] is False and seen["waiting"] is True
    assert shown_qids() == ["q1"]                                    # shown once the reply went out
    assert not inbox.owner_waiting()


def test_drain_does_not_show_cards_while_on_hold(monkeypatch):
    worker("w1", "proj")
    monkeypatch.setattr(app_stream, "brain_input", lambda key, text, where: None)
    ask("q1", "Which database should the new service use?")
    hold.set_hold("owner", "test")

    class Brain:
        turn_tasks = {}

        async def handle(self, *a, **k):
            return "ok then"

    async def go():
        await inbox.submit(Brain(), "main", "hello", "app")
        await inbox._drainers["main"]

    asyncio.run(go())
    assert shown_qids() == []


def test_drain_shows_cards_even_after_failed_turn(monkeypatch):
    worker("w1", "proj")
    monkeypatch.setattr(app_stream, "brain_input", lambda key, text, where: None)

    class Brain:
        turn_tasks = {}

        async def handle(self, *a, **k):
            ask("q1", "Which database should the new service use?")
            assert not api.show_question_card("q1")
            raise RuntimeError("model down")

    async def go():
        with pytest.raises(RuntimeError):
            await inbox.submit(Brain(), "main", "hello", "app")
        await inbox._drainers["main"]

    asyncio.run(go())
    assert shown_qids() == ["q1"]


# ---------- bot._tick ----------

def mkbot(monkeypatch, brief="Welcome back: the share agent needs your pick."):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers = {}, {}
    b._proactive = None
    b._last_archive = time.time()
    b.vc = None
    calls = {"remind": 0, "brief": 0, "delivered": []}

    async def remind():
        calls["remind"] += 1
    b.remind_questions = remind

    async def deliver(text, urgency="normal", **kw):
        calls["delivered"].append(text)
    b.deliver = deliver

    async def audit_post(t):
        pass
    b.audit_post = audit_post

    async def drain():
        pass
    b.community = types.SimpleNamespace(drain=drain)

    class Brain:
        failed = {}

        async def handle(self, key, text, where, *a, **k):
            calls["brief"] += 1
            return brief

    async def suspend_idle(_secs):
        pass
    monkeypatch.setattr(bot_mod, "brain", Brain())
    monkeypatch.setattr(bot_mod, "manager", types.SimpleNamespace(suspend_idle=suspend_idle, get=lambda _w: None))
    monkeypatch.setattr(av, "expire_directives", lambda: [])
    return b, calls


def queue_event():
    db.ex("INSERT INTO outbox(text,urgency,thread_id,created) VALUES(?,?,?,?)", "share agent asks A or B",
          "normal", None, time.time())


def test_tick_normal_runs_brief_and_reminders(monkeypatch):
    b, calls = mkbot(monkeypatch)
    queue_event()
    asyncio.run(b._tick())
    assert calls["brief"] == 1 and calls["remind"] == 1
    assert calls["delivered"] == ["Welcome back: the share agent needs your pick."]
    assert db.one("SELECT COUNT(*) n FROM outbox WHERE delivered=0")["n"] == 0


def test_tick_on_hold_skips_brief_and_reminders(monkeypatch):
    b, calls = mkbot(monkeypatch)
    queue_event()
    hold.set_hold("owner", "test")
    asyncio.run(b._tick())
    assert calls["brief"] == 0 and calls["remind"] == 0
    assert db.one("SELECT COUNT(*) n FROM outbox WHERE delivered=0")["n"] == 1   # kept for later


def test_tick_owner_waiting_skips_brief_and_reminders(monkeypatch):
    b, calls = mkbot(monkeypatch)
    queue_event()
    inbox._owner_turn["main"] = time.time()
    asyncio.run(b._tick())
    assert calls["brief"] == 0 and calls["remind"] == 0
    assert db.one("SELECT COUNT(*) n FROM outbox WHERE delivered=0")["n"] == 1
    inbox._owner_turn.clear()
    inbox._pending["main"] = [{"text": "hi"}]
    asyncio.run(b._tick())
    assert calls["brief"] == 0 and calls["remind"] == 0
    inbox._pending.clear()
    asyncio.run(b._tick())
    assert calls["brief"] == 1 and calls["remind"] == 1


# ---------- archived projects ask nothing (live 12-25: "still unanswered after 30/60/99/129 min" for an archived one)

def test_archiving_cancels_pending_questions_and_closes_their_cards():
    from aetheris import limbo, proactive
    worker("wa1", "arch")
    worker("wa2", "other")
    ask("qa1", "Which logo should the arch site use?", wid="wa1", project="arch")     # its agent's question
    ask("qa2", "Deploy now?", wid="wa1", project="arch")                               # held, never shown
    ask("qa3", "Which DB for the other service?", wid="wa2", project="other")
    db.kv_set(limbo.KV_QUESTIONS, {"qa1": {"key": "arch", "wid": "wa1"}})
    assert api.show_question_card("qa1")
    proactive.mark_project("arch", "done", "the owner archived it", by="owner")
    st = {r["id"]: r["status"] for r in db.q("SELECT id, status FROM questions")}
    assert st == {"qa1": "cancelled", "qa2": "cancelled", "qa3": "pending"}, st
    closed = [c for c in CARDS if c[1] == "question_answered" and c[2]["qid"] == "qa1"]
    assert closed and closed[-1][2].get("cancelled") and "archived" in closed[-1][2]["answer"]
    assert "qa2" not in (db.kv_get(api.CARDS) or {}) and not api.show_question_card("qa2")    # never shown later
    assert "qa1" not in (db.kv_get(limbo.KV_QUESTIONS) or {})
    db.kv_set("project_state", None)


def test_reminders_skip_and_cancel_questions_of_archived_projects(monkeypatch):
    from aetheris import config
    worker("wa1", "arch")
    worker("wa2", "other")
    ask("qa1", "Which logo should the arch site use?", wid="wa1", project="arch")
    ask("qa2", "Which DB for the other service?", wid="wa2", project="other")
    db.ex("UPDATE questions SET created=?", time.time() - 7200)
    db.kv_set("project_state", {"arch": {"state": "done", "by": "rule"}})   # archived before the fix: still pending
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    reminded = []

    async def deliver_question(qid, link=None, reminder=False):
        reminded.append(qid)
        return "dm"

    async def worker_thread(w):
        return None
    b.deliver_question, b.worker_thread = deliver_question, worker_thread
    monkeypatch.setattr(bot_mod, "manager", types.SimpleNamespace(get=lambda _w: None))
    monkeypatch.setitem(config.C.setdefault("behaviour", {}), "question_redeliver_minutes", 30)
    asyncio.run(b.remind_questions())
    assert reminded == ["qa2"]
    assert db.one("SELECT status FROM questions WHERE id='qa1'")["status"] == "cancelled"
    db.kv_set("project_state", None)
