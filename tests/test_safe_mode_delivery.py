"""Offline: safe mode (the brain can't think, e.g. the API cap) never spams the owner and never loses worker notes.
Real case 2026-12-13 14:29-15:32: 'My API budget is spent...' every 2-3 minutes, and milestone notes logged as
event_undelivered (14:20, 14:44, 15:25) that never reached the owner."""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import availability as av, bot as bot_mod, db  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

BUDGET = "My API budget is spent (monthly cap $70 reached). I'm in safe mode: I can still relay to workers."


def mkbot():
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers = {}, {}
    out = []

    async def dm_send(parts, **kw):
        out.append(" ".join(parts))
        return [types.SimpleNamespace(id=len(out))]
    b.dm_send = dm_send
    b.app_deliver = lambda *a, **k: None

    b.audits = []

    async def audit_post(t):
        b.audits.append(t)
    b.audit_post = audit_post
    return b, out


def deliver(b, text):
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        return asyncio.run(b.deliver(text, "normal"))
    finally:
        av.route = orig


def test_safe_mode_notice_goes_out_once_per_episode():
    db.kv_set("safe_mode_notified", None)
    b, out = mkbot()
    deliver(b, BUDGET)
    for _ in range(5):
        b._recent_dms = []                       # past the short dedupe window, as in the live case
        deliver(b, BUDGET + " ")
    assert len(out) == 1
    db.kv_set("safe_mode_notified", None)       # a successful turn ends the episode
    b._recent_dms = []
    deliver(b, BUDGET)
    assert len(out) == 2


class FakeBrain:
    def __init__(self, ok):
        self.ok, self.failed, self.calls = ok, {}, []

    async def handle(self, key, text, where, **k):
        self.calls.append(text)
        self.failed[key] = not self.ok
        return "The INIS beta is playable." if self.ok else BUDGET


def run_with(brain_obj, coro_fn):
    orig = bot_mod.brain
    bot_mod.brain = brain_obj
    try:
        return asyncio.run(coro_fn())
    finally:
        bot_mod.brain = orig


def test_failed_report_is_queued_then_reported_on_recovery():
    db.kv_set("undelivered_events", [])
    b, out = mkbot()
    note = {"text": "the inis-online worker sent a MILESTONE note: closed beta playable", "urgency": "normal",
            "qid": None, "options": []}
    run_with(FakeBrain(False), lambda: b._main_reports([note]))
    q = db.kv_get("undelivered_events")
    assert len(q) == 1 and q[0]["text"] == note["text"] and out == []          # queued, not lost
    fb = FakeBrain(True)
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        r = run_with(fb, b.retry_undelivered)
    finally:
        av.route = orig
    assert "re-reported 1" in r and db.kv_get("undelivered_events") == [] and fb.calls
    assert out == ["The INIS beta is playable."]


def test_still_down_after_three_tries_relays_without_the_brain():
    db.kv_set("undelivered_events", [])
    db.kv_set("safe_mode_notified", None)
    b, out = mkbot()
    note = {"text": "the ghost-kit worker sent a MILESTONE note: pushed to GitLab", "urgency": "normal",
            "qid": None, "options": []}
    run_with(FakeBrain(False), lambda: b._main_reports([note]))
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        for _ in range(bot_mod.UNDELIVERED_TRIES):
            run_with(FakeBrain(False), b.retry_undelivered)
        assert db.kv_get("undelivered_events")[0]["tries"] == bot_mod.UNDELIVERED_TRIES
        r = run_with(FakeBrain(False), b.retry_undelivered)
    finally:
        av.route = orig
    assert "relayed 1" in r and db.kv_get("undelivered_events") == []
    # raw agent notes are system notices: the activity feed (no app: the audit channel), never the owner's chat
    assert out == [] and "brain, which could not run" in b.audits[-1]
    assert "pushed to GitLab" in b.audits[-1]
    assert db.one("SELECT 1 FROM audit WHERE action='event_relayed'")


def test_old_events_are_relayed_after_the_wait_even_with_few_tries():
    db.kv_set("undelivered_events", [{"text": "an old note", "urgency": "normal",
                                      "ts": time.time() - bot_mod.UNDELIVERED_RELAY_S - 5, "tries": 0}])
    b, out = mkbot()
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        r = run_with(FakeBrain(False), b.retry_undelivered)
    finally:
        av.route = orig
    assert "relayed 1" in r and out == [] and "an old note" in b.audits[0]
