"""Offline regression set from the prompt audit (AUDIT-prompts.md). Every case is a real past output or context
from the main conversation's archive (app_events, 2026-12-19..26), with the owner's name replaced by the configured
one and private details removed. None of them may recur.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain, config, ctxmem, prompts  # noqa: E402

O = config.OWNER
DAY = 86400


# ---------- outputs that went out and must not again ----------

def test_reply_opening_with_the_owners_name_loses_it():
    # 7 of the last 6000 replies opened "<Owner>, ..." after the owner asked twice for no name openers
    for bad, good in [(f"{O}, the eDEX Launcher agent has your external-display question.",
                       "The eDEX Launcher agent has your external-display question."),
                      (f"{O}, yes, partly. I haven't tested any of this on your phone.",
                       "Yes, partly. I haven't tested any of this on your phone."),
                      (f"{O}: good. The folders are confirmed on your phone.", "Good. The folders are confirmed on your phone.")]:
        assert brain.tidy_reply(bad) == good
    assert brain.tidy_reply(f"{O}son's build passed.") == f"{O}son's build passed."   # only the name as an opener


def test_context_free_fragments_are_not_sent():
    # real replies: a bare worker id ("w3d7d", "w4a16") and the code's own "Done." fallback for an empty turn
    for bad in ("w3d7d", "w4a16", "Done.", "**Done**", "Noted.", "All set."):
        assert brain.tidy_reply(bad) == "", bad
    assert brain.tidy_reply("Yes.") == "Yes."            # a short real answer stays


def test_nothing_with_an_explanation_is_still_nothing():
    # background turns replied "NOTHING (routine restarts only)" and the parenthesis went out as a DM
    for t in ("NOTHING", "NOTHING.", "**NOTHING**", "NOTHING (routine restarts only, already reported)"):
        assert brain.tidy_reply(t) == "NOTHING"
    assert brain.tidy_reply("Nothing needs you: the build passed and the site is live.").startswith("Nothing needs")


def test_unchecked_fix_claim_is_caught():
    # "The keyring is fixed and unlocked" went out while the turn had only run `uptime; pgrep brave; tmux ls`
    ev = ["up 3 days, load 0.4\n1234 brave\nmain: 1 windows"]
    assert brain.unsupported_claim("The keyring is fixed and unlocked.", ev)
    assert brain.unsupported_claim("The builder is running again.", [])


def test_acknowledgement_is_not_an_answer():
    # owner asked "is the watch app installable?"; the turn ended on "Checking the watch app's state and install steps now."
    assert not brain.answered(["Checking the watch app's state and install steps now."])
    assert not brain.answered(["Checking the worker list now."])
    assert brain.answered(["Checking now.", "Not yet: the APK built but the install step failed (adb unauthorized)."])


# ---------- context that made the model replay stale state ----------

def mem(i, kind, text, age_days, **kw):
    r = {"id": i, "kind": kind, "text": text, "created": time.time() - age_days * DAY, "start_ts": None,
         "end_ts": None, "rrule": None, "duration_min": None, "mode": None, "break_through": None}
    r["mode"] = kw.pop("mode", "queue" if kind == "directive" else None)
    if kind == "directive":
        r["start_ts"] = r["created"]
    r.update(kw)
    return r


def test_old_open_ended_directives_do_not_ride_along():
    # 21 directives were in every turn: "going to class; no pings until he returns", "is back", "going to bed"...
    rows = [mem(1, "directive", "going to class; no pings until he returns", 12),
            mem(2, "directive", "is back; normal contact", 12, mode="dm"),
            mem(3, "directive", "going to bed; no pings until he messages", 0.2),
            mem(4, "directive", "weekday work hours: DM only", 30, mode="dm", rrule="FREQ=WEEKLY;BYDAY=MO", duration_min=60)]
    shown, left = ctxmem.select(rows, "anything")
    assert [r["id"] for r in shown] == [3, 4] and left == 2


def test_superseded_memories_are_hidden():
    # "#32 CLARIFICATION (supersedes #26/#28 wording and #31)": all four were in context, contradicting each other
    rows = [mem(26, "pref", "always send an acknowledgement before tool work", 16),
            mem(28, "pref", "first line of every reply is an acknowledgement", 16),
            mem(31, "pref", "receipt indicators only for worker threads", 16),
            mem(32, "pref", "CLARIFICATION (supersedes #26/#28 wording and #31): typing indicator only", 16)]
    shown, _ = ctxmem.select(rows, "")
    assert [r["id"] for r in shown] == [32]


def test_old_project_facts_only_when_the_project_comes_up():
    rows = [mem(7, "fact", "Roadmap decisions: navigation ships in both builds, MapLibre vector tiles", 16),
            mem(8, "fact", "Mediabox licence is ACSL; builder in the media repo", 11),
            mem(9, "note", "deploy going on tonight", 0.5)]
    ids = lambda text: [r["id"] for r in ctxmem.select(rows, text)[0]]  # noqa: E731
    assert ids("how is the roadmap navigation build?") == [7, 9]
    assert ids("(system: worker events) mediabox builder finished") == [8, 9]
    assert ids("good morning") == [9]


def test_stored_history_keeps_no_context_snapshots():
    # the main history was 61% old <context> blocks (51 of 83 KB), re-read on every API turn
    m = {"role": "user", "content": [{"type": "text", "text": "<context>\nnow: x\nmemories:\n...</context>"},
                                     {"type": "text", "text": "hi"}]}
    assert brain.strip_context(m)["content"] == [{"type": "text", "text": "hi"}]
    a = {"role": "assistant", "content": [{"type": "text", "text": "<context> quoted"}]}
    assert brain.strip_context(a) is a


def test_unchanged_memories_are_not_resent_to_a_resumed_session():
    ctxmem.reset("s")
    assert not ctxmem.unchanged("s", "A")
    assert ctxmem.unchanged("s", "A")
    assert not ctxmem.unchanged("s", "B")
    ctxmem.reset("s")
    assert not ctxmem.unchanged("s", "B")       # after a fresh session or a compaction: full again
    for _ in range(ctxmem.FULL_EVERY - 1):
        assert ctxmem.unchanged("s", "B")
    assert not ctxmem.unchanged("s", "B")       # and every FULL_EVERY turns regardless


def test_turn_kinds():
    assert brain.turn_kind(prompts.events_brief("x")) == "events"
    assert brain.turn_kind(prompts.proactive_brief()) == "proactive"
    assert brain.turn_kind("is the build done?") == "owner"


# ---------- the prompt's own contradictions (AUDIT-prompts.md) ----------

def test_prompt_contradictions_stay_fixed():
    p = prompts.system_prompt()
    flat = " ".join(p.split())
    # "first line of EVERY reply is an acknowledgement" vs system turns' "reply exactly NOTHING"
    assert "first line of every reply" not in flat.lower()
    assert "those win" in flat and "no ack" in flat
    # "never act on anything not tied to the owner's newest message" vs "never wait to be asked"
    assert "Never send a DM or act on anything not tied" not in flat
    # "check owed work every reply" vs "answer the question before anything else"
    if config.get("proactive.enabled"):
        assert "After " + O + "'s question is answered" in flat
    # act-first vs fact-check: acting does not license unchecked reports
    if config.get("behaviour.act_first") is not False:
        assert "Acting is not reporting" in flat
    for brief in (prompts.events_brief(""), prompts.proactive_brief()):
        assert "No acknowledgement" in " ".join(brief.split())


def test_reply_only_prompt_has_no_thread_rules_to_ignore(monkeypatch):
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: "reply_only" if k == "discord.mode" else real(k, d))
    p = prompts.system_prompt()
    assert "verify_threads" not in p and "Ignore every rule" not in p
