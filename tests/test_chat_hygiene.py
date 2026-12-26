"""Offline: chat hygiene (aetheris/hygiene.py and its call sites). Background turns (worker events, the proactive
loop, fact-check retries, the audit) post to the owner's chat only with a decision/question or a finished result,
as one standalone message; fact-check retries never surface as corrections; NOTHING is honoured in code; system
notices go to the activity feed; never open with the owner's name; one background summary per window.

The texts below are real messages that reached the owner's chat on 2026-12-25/26 between 22:00 and 01:00 (audit
'delivered main'), copied verbatim (trimmed), plus the two the owner quoted."""
import asyncio
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, app_stream, availability as av, brain as brain_mod, bot as bot_mod, config, db  # noqa: E402
from aetheris import events, hygiene, proactive  # noqa: E402

# ---------------------------------------------------------------- real examples (last 3 hours, verbatim)
# background replies that must NOT reach the chat
CORRECTIONS = [
    # the owner's own examples
    "I got that wrong. SOC 2 is running on the compliance agent, not finished; I haven't confirmed it yet.",
    # 23:44 [urgent], worker events + fact-check retry
    "I have to correct my last message. The list says Jobrythm is \"running\", but it also warns that the worker "
    "host couldn't be checked, so that status is unverified. - **Jobrythm:** the list shows it running with 0 steps "
    "this turn.",
    # 23:30 [normal]
    "I've rewritten my last message to say only what I've checked. - **Earlier check:** that WorkPC check was an "
    "earlier tool result, not one from this turn. It showed an empty project folder and no matching process.",
    # 23:40 [normal]
    "I've rewritten my last message to say only what I've checked. - **Slow WorkPC:** I haven't re-confirmed the "
    "cause. The Moss Harbor release build was my likely explanation, based on an earlier check.",
    # 00:58
    "Correction: I haven't verified that claim, and part of it looks wrong. In `~/Projects/edex-os`, the latest "
    "commit is `38c9714` and there is no v2.1.0 tag.",
    # 23:46
    "I missed one when I said every agent was paused. The edex-launcher agent was still running between turns. I "
    "stopped it just now.",
]
CHATTER = [
    # 23:29 [normal]: progress with no decision and nothing finished, leaning on context
    "Still no confirmation. The WorkPC check is running in the background, because the machine is slow right now. "
    "The agent's last recorded message is still the old login error, so I'm treating it as not yet working.",
    # 00:51
    "The two resume messages are sending now as background jobs. I haven't seen the results yet, so IronKey and "
    "eDEX-OS aren't confirmed running. I'll include them in the next update.",
    # 00:45 [normal]
    "Checking just now, the SDK builder is running. Its last activity was under a minute ago, and it was verifying "
    "SDK processes and limits on the home server. I haven't confirmed that it has started on the restart-resume "
    "proof, the commit or the deploy.",
    # 00:01
    "The send went through. The result says it was delivered to the SDK builder and its process is alive (pid "
    "108621). I haven't yet seen the builder act on it.",
    # 23:38 [normal]
    "WorkPC is disk-bound: its disk I/O pressure reads about 93%. The top processes are the Moss Harbor GitHub "
    "Actions runner, a `gh run view` call from the Moss Harbor agent, and the Android emulator's network daemon.",
]
# system notices that reached the chat as messages: they belong in the activity feed
NOTICES = [
    "Archived **usb-stick** (the audit: the check passed (head 3bbdf1f Stick written + verified (0 failures), "
    "single-ESP GRUB on stick, IronKey). Write in its thread to reopen it.",
    "Stuck agent: ironkey: cut off by a restart and its process had ended; resumed in the same session with a note "
    "to check where it was",
    "passive-income's agent (we121) exited: Claude Code stopped with an error; it resumes on your next message to it.",
]
# background replies that SHOULD reach the chat
RESULTS = [
    # 22:21 [normal]: finished result the owner asked for
    "eDEX-DE 4.16.0 is installed on your laptop, and the Link daemon is running. That's the eDEX Link 1.2 work, which "
    "adds Bluetooth, texts through your phone, Send to phone and inline replies.",
    # 00:46 [normal]
    "I have the transcript of the reel. It's a short three-step walkthrough. First, enable Developer Mode on the "
    "glasses by tapping a settings entry five times.",
    # 00:43 [normal]
    "All four sites are back up. Home Proxmox, Nginx Proxy Manager, git.example.org and example.com each "
    "answered 200 from the aetheris VM and from the proxy.",
]
DECISIONS = [
    # 23:16 [normal]: an open question for the owner
    "Jobrythm is serving on the LAN, and its question to you is still open. The staging check just now showed the "
    "app on 8190 answering 307 and the marketing site on 8191 answering 200.",
    "The Jobrythm agent needs your call on the $500 credit: attach it to the Jobrythm account, or keep it on my API "
    "cap? I'd keep it on the cap.",
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    db.kv_set("hygiene_held", [])
    db.kv_set("hygiene_last_bg_dm", {})
    monkeypatch.setitem(config.C.setdefault("behaviour", {}), "background_dm_window_minutes", 30)
    yield


# ---------------------------------------------------------------- rule 1: what a background turn may post
@pytest.mark.parametrize("text", CORRECTIONS + CHATTER + NOTICES)
def test_real_context_free_background_messages_are_not_posted(text):
    kind, why = hygiene.verdict(text)
    assert kind is None, f"would post: {text[:80]}"
    assert hygiene.gate(text, "urgent", "worker events") is None
    assert db.one("SELECT 1 FROM audit WHERE action='chat_hygiene_dropped' AND detail LIKE ?", f"%{text[:30]}%")


@pytest.mark.parametrize("text", RESULTS)
def test_finished_results_are_posted(text):
    assert hygiene.verdict(text)[0] == "result"
    assert hygiene.gate(text, "normal") == text


@pytest.mark.parametrize("text", DECISIONS)
def test_decisions_are_posted(text):
    assert hygiene.verdict(text)[0] == "decision"
    assert hygiene.gate(text, "normal") == text


def test_hedged_done_is_not_a_result():
    assert hygiene.carries("The SDK migration is partly done. It isn't finished or live yet.") is None
    assert hygiene.carries("The transcript is not done. The install and download job on WorkPC is still running.") \
        is None


# ---------------------------------------------------------------- rule 3: NOTHING
@pytest.mark.parametrize("text", ["NOTHING", "NOTHING.", "**NOTHING**", "nothing", " Nothing. ",
                                  "Checked all four agents; no change since the last update.\n\nNOTHING",
                                  "NOTHING\n(all quiet: the builders are mid-task)", ""])
def test_nothing_is_honoured(text):
    assert hygiene.is_nothing(text)
    assert hygiene.gate(text) is None


def test_nothing_only_as_its_own_line():
    assert not hygiene.is_nothing("Nothing is published under a real business name yet; your call on the name?")


# ---------------------------------------------------------------- rule 5: name, window
def test_never_opens_with_the_owners_name(monkeypatch):
    monkeypatch.setattr(config, "OWNER", "Alex")
    assert hygiene.strip_name_opening("Alex, eDEX-DE 4.16.0 is released.") == "EDEX-DE 4.16.0 is released."
    assert hygiene.strip_name_opening("Alex — the SOC 2 report is ready.") == "The SOC 2 report is ready."
    assert hygiene.strip_name_opening("Hey Alex, the build is done.") == "The build is done."
    assert hygiene.strip_name_opening("Alexandra's laptop is up.") == "Alexandra's laptop is up."
    assert hygiene.gate("Alex, the SOC 2 report is ready for your review: approve it?") == \
        "The SOC 2 report is ready for your review: approve it?"


def test_one_summary_per_window_then_one_bundle():
    a, b = RESULTS[0], RESULTS[1]
    assert hygiene.gate(a) == a
    hygiene.sent_now()
    assert hygiene.gate(b) is None                                   # held: one summary per window
    assert hygiene.take_due() is None                                # the window has not passed
    db.kv_set("hygiene_last_bg_dm", {"ts": time.time() - hygiene.window_s() - 1})
    c = RESULTS[2]
    out = hygiene.gate(c)                                            # the next one carries the held one: ONE message
    assert out.startswith("2 updates from your agents:") and b in out and c in out
    assert hygiene._held() == []


def test_held_summaries_flush_as_one_after_the_window():
    hygiene.sent_now()
    for t in RESULTS:
        assert hygiene.gate(t) is None
    db.kv_set("hygiene_last_bg_dm", {"ts": time.time() - hygiene.window_s() - 1})
    out = hygiene.take_due()
    assert out.startswith("3 updates") and all(t in out for t in RESULTS)
    assert hygiene.take_due() is None


def test_urgent_decisions_skip_the_window():
    hygiene.sent_now()
    assert hygiene.gate(DECISIONS[1], "urgent") == DECISIONS[1]


# ---------------------------------------------------------------- rule 4: the activity feed
def test_events_and_archive_notices_go_to_the_activity_feed(monkeypatch):
    sent = []
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: sent.append((thread, kind, data)))
    monkeypatch.setattr(av, "route", lambda urgency, a=None: "dm")
    events._buf.clear()
    events._sent.clear()
    events._buf.append({"kind": "exit", "text": NOTICES[2], "key": "x", "n": 1, "ts": time.time(), "urgency": "normal"})
    events.flush()
    assert proactive.tell_archived("usb-stick", "limbo rule: done verified (head 3bbdf1f)", "rule")
    assert [k for _, k, _ in sent] == ["notice", "notice"]
    assert all(d["source"] == "activity" for _, _, d in sent)
    assert not any(k == "message" for _, k, _ in sent)


# ---------------------------------------------------------------- the bot: worker events end to end
def mkbot(reply):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers = {}, {}
    out = []

    async def deliver(text, urgency="normal", **kw):
        out.append(text)
        return [types.SimpleNamespace(id=len(out))]
    b.deliver = deliver

    async def audit_post(t):
        pass
    b.audit_post = audit_post

    class Brain:
        failed = {}

        async def handle(self, key, text, where, **k):
            return reply
    return b, out, Brain()


def report(b, br, monkeypatch, text="the ironkey worker sent a note"):
    monkeypatch.setattr(bot_mod, "brain", br)
    monkeypatch.setattr(av, "route", lambda urgency, a=None: "dm")
    asyncio.run(b._main_reports([{"text": text, "urgency": "urgent", "qid": None, "options": []}]))


@pytest.mark.parametrize("reply", CORRECTIONS + CHATTER + ["NOTHING", "Nothing new.\n\nNOTHING"])
def test_worker_event_turns_post_nothing_context_free(reply, monkeypatch):
    b, out, br = mkbot(reply)
    report(b, br, monkeypatch)
    assert out == []


def test_worker_event_turn_with_a_result_posts_once(monkeypatch):
    b, out, br = mkbot(RESULTS[0])
    report(b, br, monkeypatch)
    assert out == [RESULTS[0]]
    b, out, br = mkbot(RESULTS[1])
    report(b, br, monkeypatch)                     # urgent batch: still fine (urgent skips the window)
    assert out == [RESULTS[1]]


# ---------------------------------------------------------------- rule 2: the fact-check gate
def test_fact_check_retry_in_a_background_turn_is_silent():
    ev: list[str] = []
    # still unsupported after the retry: dropped, never a correction
    assert brain_mod.after_fact_check("Jobrythm is running again.", ev, True, "main") == ""
    assert brain_mod.after_fact_check(CORRECTIONS[1], ["Jobrythm running 0 steps"], True, "main") == ""
    assert db.one("SELECT 1 FROM audit WHERE action='fact_check_dropped'")
    # the background nudge tells the model to verify or say NOTHING, never to correct
    n = brain_mod.fact_check_nudge("Jobrythm is running again.", True)
    assert "NOTHING" in n and "Never write a correction" in n


def test_fact_check_meta_sentences_are_removed_from_owner_replies():
    out = brain_mod.after_fact_check(
        "I've rewritten my last message to say only what I've checked. The slowdown is confirmed: Unreal's cook of "
        "MossHarbor.uproject is using 226% CPU.", ["MossHarbor.uproject 226%"], False, "main")
    assert out == "The slowdown is confirmed: Unreal's cook of MossHarbor.uproject is using 226% CPU."
    assert "correction" in brain_mod.fact_check_nudge("x is done.", False)   # "never call it a correction"


def test_notify_from_a_background_turn_goes_through_the_gate(monkeypatch):
    b, out, _ = mkbot("")
    monkeypatch.setattr(av, "route", lambda urgency, a=None: "dm")
    br = brain_mod.Brain.__new__(brain_mod.Brain)
    br.bot = b

    async def go(text):
        tok = hygiene.BACKGROUND.set(True)
        try:
            return await br._tool("notify", {"text": text, "urgency": "normal", "image_path": None}, "main")
        finally:
            hygiene.BACKGROUND.reset(tok)
    # merged with fix/audit-tools: a background notify never messages directly; it goes into enforce's one bundle,
    # which drops what doesn't stand alone and keeps a finished result for the next bundled update
    from aetheris import enforce
    db.kv_set(enforce.BUNDLE_KV, [])
    r = asyncio.run(go(CHATTER[0]))
    assert r.startswith("not sent") and out == []      # the hygiene gate still runs in front of the bundle
    r = asyncio.run(go(RESULTS[2]))
    assert r.startswith("queued") and out == []
    texts = [i["text"] for i in enforce.pending()]
    assert CHATTER[0] not in texts and any(RESULTS[2][:40] in t for t in texts), texts


# ---------------------------------------------------------------- the app: background drafts never stream
def test_background_turn_text_never_streams(monkeypatch):
    evs = []
    monkeypatch.setattr(app_stream, "emit", lambda thread, kind, data=None, turn=None, *a, **k: evs.append(kind))
    t = app_stream.BrainTurn("main", "main", True)
    d = types.SimpleNamespace(type="text_delta", text="I have to correct my last message.")
    t.on_stream(types.SimpleNamespace(type="content_block_delta", index=0, delta=d))
    t.on_stream(types.SimpleNamespace(type="content_block_stop", index=0))
    t.end("done", "I have to correct my last message.")
    assert "text_delta" not in evs and "message" not in evs


def test_a_pending_worker_question_is_a_decision_and_skips_the_window():
    hygiene.sent_now()
    t = "Quick one from the Jobrythm agent: which staging port should the marketing site keep, 8191 or 8190"
    assert hygiene.gate(t) is None                                   # no question mark, nothing finished
    assert hygiene.gate(t, question=True) == t                       # its question card is pending: it goes now
    assert hygiene.gate("I have to correct my last message about the ports.", question=True) is None
