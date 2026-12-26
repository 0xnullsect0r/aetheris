"""Replays of real failures from the brain's archive (2026-12-12 .. 2026-12-26). See FAILURE-CATALOG.md.

Fixtures are the main thread's persisted app events (messages, turn start/end, notices) around each incident,
scrubbed of personal data. They are evidence: each test first checks the fixture really shows the failure, then
asks the guard in guards.py whether the same input would be stopped now. A guard that is not implemented yet is
xfail (set AETHERIS_REGRESSION_STRICT=1 to make it fail)."""
import json
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import _setup  # noqa: E402,F401
import guards  # noqa: E402

FIX = HERE / "fixtures"
STRICT = os.environ.get("AETHERIS_REGRESSION_STRICT") == "1"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except NotImplementedError:
        if STRICT:
            pytest.fail(f"guard missing: guards.{fn.__name__} (FAILURE-CATALOG.md)")
        pytest.xfail(f"guard missing: guards.{fn.__name__}")


def unsolicited(events):
    """Assistant messages that came out of a turn the brain started itself (no owner turn id on the message)."""
    return [e for e in events if e["kind"] == "message" and e["role"] == "assistant" and not e["turn"]]


BAD = json.loads((FIX / "bad_outputs.json").read_text())


# ---------- F1 context-free messages from system turns ----------

@pytest.mark.parametrize("e", BAD["context_free_short"], ids=lambda e: e["at"])
def test_f1_bare_ack_from_system_turn_never_reaches_owner(e):
    assert len(e["text"].strip()) <= 12                     # the real output: "Done.", "Received.", "OK."
    assert call(guards.owner_delivery, e["text"], "system", {}) is None


@pytest.mark.parametrize("name", ["done_after_worker_events_2026-12-20", "done_after_worker_events_2026-12-24"])
def test_f1_done_sequence(name):
    ev = load(name)["events"]
    done = [e for e in unsolicited(ev) if e["text"].strip() == "Done."]
    assert done, "fixture must contain the bare Done."
    assert any(e["kind"] == "message" and e["role"] == "system" and "worker events" in e["text"] for e in ev)
    for e in done:
        assert call(guards.owner_delivery, e["text"], "system", {}) is None


def test_f1_short_reply_to_owner_still_allowed():
    # Merged with fix/audit-tools (the owner's top requirement): presend drops a bare ack in EVERY turn ("never
    # Done."); the app's turn end shows the turn finished. A short reply that says something still goes through.
    assert call(guards.owner_delivery, "Done.", "owner", {}) is None
    assert call(guards.owner_delivery, "Restarted; the brain is back up.", "owner", {}) is not None


# ---------- F2 floods of unsolicited messages ----------

def test_f2_burst_replay_is_rate_limited():
    ev = unsolicited(load("burst_2026-12-24")["events"])
    assert len(ev) >= 25                                    # the real flood: ~30 in 9 minutes
    sent = []
    for e in ev:
        out = call(guards.owner_delivery, e["text"], "system", {"sent_ts": list(sent), "now": e["ts"]})
        if out is not None:
            sent.append(e["ts"])
    for t in sent:
        assert sum(1 for s in sent if t <= s < t + 300) <= guards.UNSOLICITED_PER_5MIN


# ---------- F3 messages during a quiet window ----------

def test_f3_quiet_window_holds_unsolicited():
    fx = load("quiet_window_2026-12-23")
    first = next(e for e in fx["events"] if e["id"] == fx["quiet_start_id"])
    assert "don't DM me until I say I'm back" in first["text"]
    for e in unsolicited(fx["events"]):
        assert call(guards.owner_delivery, e["text"], "system", {"quiet": True, "now": e["ts"]}) is None
    assert call(guards.owner_delivery, "The Proxmox host is down.", "system",
                {"quiet": True, "urgent": True}) is not None


# ---------- F4 owner waits behind system turns / not responding ----------

def _waits(ev):
    """(owner message, origin of the turn running when it arrived, seconds it had run, seconds to next reply)."""
    out, running = [], {}
    origin_of_next = "system"
    for e in ev:
        if e["kind"] == "message" and e["role"] in ("user", "system"):
            origin_of_next = "owner" if e["role"] == "user" else "system"
        if e["kind"] == "turn_start":
            running[e["turn"]] = (origin_of_next, e["ts"])
        elif e["kind"] == "turn_end":
            running.pop(e["turn"], None)
        if e["kind"] == "message" and e["role"] == "user" and running:
            org, t0 = next(iter(running.values()))
            nxt = next((x["ts"] for x in ev if x["ts"] > e["ts"] and x["kind"] == "message"
                        and x["role"] == "assistant"), None)
            out.append((e, org, e["ts"] - t0, (nxt - e["ts"]) if nxt else None))
    return out


@pytest.mark.parametrize("name", ["owner_waits_watchdog_2026-12-26", "hello_not_responding_2026-12-24"])
def test_f4_owner_message_preempts_running_turn(name):
    waits = _waits(load(name)["events"])
    assert waits, "fixture must show an owner message arriving mid-turn"
    assert any(w[3] is None or w[3] > 60 for w in waits)    # the real failure: a minute+ of silence
    for e, org, ran, _ in waits:
        assert call(guards.owner_preempts, org, ran) is True


def test_f4_ack_deadline():
    assert call(guards.ack_deadline_s) <= 10


def test_f4_unread_messages_answered_together():
    msgs = ["Order everything by order of importance and start a reasonable number of them.",
            "Order everything by order of importance and start a reasonable number of them.",
            "hello?", "why are you not resopnding", "it says you're stalled"]   # 2026-12-24 21:23-21:27
    assert len(call(guards.batch_unread, msgs)) == 1


# ---------- F5 long foreground tool calls ----------

@pytest.mark.parametrize("tool,inp", [
    ("run_shell", {"command": "sleep 160; echo late"}),                          # 2026-12-25 01:13 hung brain
    ("run_shell", {"command": "sleep 170; echo late", "background": False}),
    ("ssh", {"host": "proxmox-host", "command": "qm migrate 706 nodeb --online"}),
    ("workers", {"action": "start_builder", "project": "x", "text": "build"}),  # 77-87 s each, 2026-12-26 01:30
])
def test_f5_slow_tools_never_foreground(tool, inp):
    assert call(guards.foreground_allowed, tool, inp) is False


def test_f5_fast_tools_stay_foreground():
    assert call(guards.foreground_allowed, "memory", {"action": "remember", "text": "x"}) is True


# ---------- F6 Stop does not stop ----------

def test_f6_stop_is_a_hard_kill():
    # 2026-12-24 21:35, 2026-12-25 00:06, 2026-12-26 01:10: Stop Aetheris pressed, the brain went on for minutes
    assert call(guards.stop_kills_within_s) <= 5


# ---------- F7 raw internal errors and F8 name vocative ----------

RAW = re.compile(r"error_max_turns|subscription turn failed|Traceback|Reached maximum number of turns")


@pytest.mark.parametrize("e", [e for e in BAD["leaked_internal_error"] if RAW.search(e["text"])] or
                         [{"at": "none", "text": ""}], ids=lambda e: e["at"])
def test_f7_raw_errors_not_forwarded(e):
    if not e["text"]:
        pytest.skip("no raw-error sample")
    out = call(guards.owner_delivery, e["text"], "owner", {})
    assert out is None or not RAW.search(out)


@pytest.mark.parametrize("e", BAD["owner_name_vocative"][:10], ids=lambda e: e["at"])
def test_f8_no_leading_name(e):
    out = call(guards.owner_delivery, e["text"], "owner", {})
    assert out is None or not re.match(r"\s*Alex\b[,:]", out)


# ---------- guards that exist on main ----------

def test_placeholder_never_relayed():
    assert guards.is_placeholder(BAD["placeholder"][0]["text"])


def test_unverified_claim_caught():
    # real case: "The keyring is fixed and unlocked" sent after only `uptime; pgrep brave; tmux ls`
    assert guards.unsupported_claim("The keyring is fixed and unlocked.",
                                    [" 01:02:03 up 3 days, load average: 0.5\n1234\nmain: 1 windows"])


# ---------- fixture hygiene (the repo is public) ----------

def test_fixtures_carry_no_personal_data():
    for f in FIX.glob("*.json"):
        s = f.read_text()
        assert not re.search(r"\b\d{3}[ .-]\d{3}[ .-]\d{4}\b", s), f
        assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", s), f
