"""Offline: the owner's feed stays quiet unless something is for them (2026-12-24). Trivial background replies
("Done.", "OK") are never posted; an agent question gets a card in the app only if it is still pending after the main
conversation's turn (it answers most itself), and never while the owner is away; a vague unavailability lasts until
the owner says they're back, and "I'm back" ends it."""
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import api, app_hub, app_stream, availability as av, bot as bot_mod, db  # noqa: E402

CARDS = []


def setup_function(_):
    for t in ("questions", "memories", "outbox"):
        db.ex(f"DELETE FROM {t}")
    for k in (api.CARDS, api.CARDS_SHOWN):
        db.kv_set(k, None)
    CARDS.clear()


def patch_emit(monkeypatch):
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: CARDS.append((thread, kind, data)))
    monkeypatch.setattr(app_hub, "threads_changed", lambda: None)


def test_trivial_replies_dont_stand_alone():
    for t in ("Done.", "OK", "ok!", "Noted.", "**Done**", "Nothing new.", "All set.", "Got it, thanks"):
        assert not app_stream.stands_alone(t), t
    for t in ("Answered the share agent's question: the simpler design is approved.",
              "The messenger release v0.2.7 is tagged and CI is green."):
        assert app_stream.stands_alone(t), t


def mkbot(reply, answer_qid=None):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers = {}, {}
    sent = []

    async def deliver(text, urgency="normal", **kw):
        sent.append(text)
        return [types.SimpleNamespace(id=1)]
    b.deliver = deliver

    async def audit_post(t):
        pass
    b.audit_post = audit_post

    class Brain:
        failed = {}

        async def handle(self, key, text, where, **k):
            if answer_qid:                     # the main conversation answers the agent itself
                api.answer_question(answer_qid, "use the simpler design", by="aetheris")
            return reply
    return b, sent, Brain()


def ask(qid="q1", urgency="normal", question="Which design?"):
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES(?,?,?,?,?,?,?)",
          qid, "w1", question, json.dumps(["A", "B"]), urgency, "pending", time.time())
    api.hold_question_card(qid, {"qid": qid, "worker_id": "w1", "project": None, "question": question,
                                 "options": ["A", "B"], "urgency": urgency})


def run_reports(b, brain, batch, monkeypatch):
    monkeypatch.setattr(bot_mod, "brain", brain)
    monkeypatch.setattr(av, "route", lambda urgency, a=None: "dm")
    asyncio.run(b._main_reports(batch))


def test_done_after_worker_events_is_not_posted(monkeypatch):
    patch_emit(monkeypatch)
    b, sent, brain = mkbot("Done.")
    run_reports(b, brain, [{"text": "milestone", "urgency": "normal", "qid": None, "options": []}], monkeypatch)
    assert sent == []
    b, sent, brain = mkbot("The share builder published v0.2.18; the site answers.")
    run_reports(b, brain, [{"text": "milestone", "urgency": "normal", "qid": None, "options": []}], monkeypatch)
    assert sent == ["The share builder published v0.2.18; the site answers."]


def test_an_agent_question_is_never_a_card(monkeypatch):
    """The owner's rule (12-27): agents never reach the owner directly. An agent's question goes to the main
    conversation, which asks in its own words in the DM; no question box or card, before or after its turn."""
    patch_emit(monkeypatch)
    ask("q1")
    assert CARDS == []
    b, sent, brain = mkbot("The phaser agent needs your pick between two button layouts: A or B?")
    run_reports(b, brain, [{"text": "question", "urgency": "normal", "qid": "q1", "options": ["A", "B"]}], monkeypatch)
    assert [c for c in CARDS if c[1] == "question"] == []
    assert sent and "A or B" in sent[0]                       # the main conversation's own words reach the owner
    assert not api.show_question_card("q1", force=True)


def test_vague_unavailability_lasts_until_back():
    now = time.time()
    mid = av.add_directive("queue", "Unavailable for the next couple of hours", now, now + 7200)
    r = db.one("SELECT end_ts, text FROM memories WHERE id=?", mid)
    assert r["end_ts"] is None and "until you say you're back" in r["text"]
    exact = av.add_directive("queue", "In a meeting until 15:00", now, now + 3600)
    assert db.one("SELECT end_ts FROM memories WHERE id=?", exact)["end_ts"] is not None
    assert av.owner_back("back up the database first") == []
    assert av.owner_back("I'm back, what did I miss?") == [mid]
    assert db.one("SELECT active FROM memories WHERE id=?", mid)["active"] == 0
    assert db.one("SELECT active FROM memories WHERE id=?", exact)["active"] == 1     # timed ones keep their end
