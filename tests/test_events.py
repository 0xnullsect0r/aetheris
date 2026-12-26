"""Offline: plain-language owner events (aetheris/events.py). An unexpected agent exit becomes one plain line, a
normal end / stop / suspend does not; why_of() explains rc 255/137 and usage-limit stderr; lines are batched into one
app message on thread "main", capped per hour, held while the owner waits for a reply, and >8 lines are summarized.
failover._report posts a host event and skips the brain-written report_to_main while events are on."""
import asyncio
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, events, failover, hold, inbox  # noqa: E402

SENT = []


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    events._buf.clear()
    events._sent.clear()
    events._task = None
    SENT.clear()
    saved = config.C.get("events")
    config.C["events"] = {"enabled": True, "batch_seconds": 0.01, "max_per_hour": 12}
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: SENT.append((thread, kind, data)))
    monkeypatch.setattr(hold, "active", lambda: False)
    monkeypatch.setattr(inbox, "owner_waiting", lambda key="main": False)
    yield
    if saved is None:
        config.C.pop("events", None)
    else:
        config.C["events"] = saved
    events._buf.clear()
    events._sent.clear()
    events._task = None


class W:
    def __init__(self, wid="w1", project="proj", status="exited", ending=False, quick=False, started=None,
                 retries=0):
        self.id, self.project, self.status, self._ending = wid, project, status, ending
        self._quick = quick
        self.started_at = started if started is not None else time.time() - 3600
        self._quick_retries = retries

    def should_quick_restart(self, rc):
        return self._quick


# ---------- worker_exited: which exits are events

@pytest.mark.parametrize("rc", [0, -15, 143, None])
def test_normal_end_or_stop_signal_is_not_an_event(rc):
    events.worker_exited(W(), rc, "", True)
    assert events._buf == []


def test_stopped_or_ending_worker_is_not_an_event():
    events.worker_exited(W(status="stopped"), 1, "boom", True)
    events.worker_exited(W(ending=True), 1, "boom", True)
    assert events._buf == []


def test_unexpected_exit_is_one_plain_line():
    events.worker_exited(W(), 137, "", True)
    assert len(events._buf) == 1
    t = events._buf[0]["text"]
    assert "w1" in t and "stopped mid-task" in t and "killed" in t and "audit will resume" in t
    assert t.endswith(".")


def test_exit_not_busy_and_quick_restart_and_hold_wording(monkeypatch):
    events.worker_exited(W(wid="a"), 1, "", False)
    assert "exited:" in events._buf[-1]["text"] and "resumes on your next message" in events._buf[-1]["text"]
    events.worker_exited(W(wid="b", quick=True), 1, "", True)
    assert "restarting it now" not in events._buf[-1]["text"]   # reached only when no restart happened
    monkeypatch.setattr(hold, "active", lambda: True)
    events.worker_exited(W(wid="c", quick=True), 1, "", True)
    assert "on hold" in events._buf[-1]["text"]


def test_disabled_events_post_nothing():
    config.C["events"]["enabled"] = False
    events.worker_exited(W(), 1, "x", True)
    events.host("web is down")
    assert events._buf == []


def test_same_worker_twice_is_merged_with_count():
    events.worker_exited(W(), 1, "", True)
    events.worker_exited(W(), 1, "", True)
    assert len(events._buf) == 1 and events._buf[0]["n"] == 2
    assert events.flush().endswith("(x2)")


# ---------- why_of

def test_why_of_rc_255_is_ssh_drop_without_stderr_noise():
    w = events.why_of(255, "some ssh chatter\nConnection to host closed by remote")
    assert w.startswith("its connection to the worker host dropped")
    assert "chatter" not in w


def test_why_of_rc_137_is_killed_plus_last_line():
    w = events.why_of(137, "aetheris-reap: x\nKilled\naetheris-reap: done")
    assert "killed" in w and "(Killed)" in w


def test_why_of_usage_limit_overrides_rc():
    assert events.why_of(1, "Claude AI usage limit reached|1735000000").startswith("it hit the Claude usage limit")
    assert events.why_of(1, "HTTP 429 Too Many Requests").startswith("it hit the Claude usage limit")


def test_why_of_unknown_rc_and_oom():
    assert events.why_of(42, "").startswith("it exited with code 42")
    assert events.why_of(1, "fatal: out of memory").startswith("it ran out of memory")


def test_why_of_no_false_positive_on_substrings():
    assert "out of memory" not in events.why_of(1, "Error: the group room is closed")
    assert "usage limit" not in events.why_of(1, "Error at line 14290 of main.py")


def test_quick_exit_not_busy_does_not_claim_restart():
    # the real predicate (workers.Worker.should_quick_restart) after one increment: still True
    from aetheris.workers import Worker
    w = W(started=time.time() - 5, retries=1)
    w.should_quick_restart = types.MethodType(Worker.should_quick_restart, w)
    assert w.should_quick_restart(1)
    events.worker_exited(w, 1, "", False)   # not busy: _read_loop only slept 2 s, nothing was re-sent
    assert "restarting it now" not in events._buf[-1]["text"]


# ---------- batching, cap, summary, hold

def test_batched_into_one_main_message():
    async def run():
        events.worker_exited(W(wid="a"), 1, "", True)
        events.worker_exited(W(wid="b"), 255, "", False)
        events.host("web failed over")
        assert SENT == []
        await asyncio.sleep(0.2)
    asyncio.run(run())
    assert len(SENT) == 1
    thread, kind, data = SENT[0]
    # system notices: the app's activity feed (a notice), never a chat message (aetheris.hygiene)
    assert thread == "main" and kind == "notice" and data["source"] == "activity" and data["kind"] == "events"
    assert data["text"].startswith("What just happened:\n")
    assert data["text"].count("• ") == 3 and "web failed over" in data["text"]
    assert events._buf == []


def test_single_event_is_sent_as_its_own_line():
    events.host("web is back")
    assert events.flush() == "web is back"
    assert SENT[0][2]["text"] == "web is back"


def test_more_than_8_lines_summarized():
    for i in range(10):
        events.host(f"event number {i}")
    text = events.flush()
    assert text.count("• ") == 7
    assert "event number 5" in text and "event number 6" not in text
    assert "…and 4 more (the full list is in the audit log)" in text


def test_exactly_8_lines_not_summarized():
    for i in range(8):
        events.host(f"event number {i}")
    text = events.flush()
    assert text.count("• ") == 8 and "more" not in text


def test_max_per_hour_cap_keeps_events_buffered():
    config.C["events"]["max_per_hour"] = 2
    for i in range(2):
        events.host(f"e{i}")
        assert events.flush()
    events.host("third")
    assert events.flush() == "" and len(SENT) == 2
    assert events._buf and events._buf[0]["text"] == "third"   # kept for the retry
    events._sent[:] = [time.time() - 3601] * 2                   # an hour later
    assert events.flush() == "third" and len(SENT) == 3


def test_held_while_owner_waiting(monkeypatch):
    waiting = {"v": True}
    monkeypatch.setattr(inbox, "owner_waiting", lambda key="main": waiting["v"])
    real_sleep = asyncio.sleep
    monkeypatch.setattr(events, "asyncio", types.SimpleNamespace(
        sleep=lambda s: real_sleep(min(s, 0.01)), get_running_loop=asyncio.get_running_loop, Task=asyncio.Task))

    async def run():
        events.host("web failed over")
        await real_sleep(0.15)
        assert SENT == [], "sent while the owner was waiting for a reply"
        waiting["v"] = False
        await real_sleep(0.15)
    asyncio.run(run())
    assert len(SENT) == 1 and SENT[0][2]["text"] == "web failed over"


def test_hold_wait_gives_up_after_300s(monkeypatch):
    monkeypatch.setattr(inbox, "owner_waiting", lambda key="main": True)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(events, "asyncio", types.SimpleNamespace(
        sleep=lambda s: real_sleep(0), get_running_loop=asyncio.get_running_loop, Task=asyncio.Task))

    async def run():
        events.host("x")
        await real_sleep(0.2)
    asyncio.run(run())
    assert len(SENT) == 1


# ---------- failover._report

class Bot:
    def __init__(self):
        self.reports = []

    async def report_to_main(self, text, urgency):
        self.reports.append((text, urgency))


def test_failover_report_posts_host_event_and_skips_report_to_main(monkeypatch):
    calls = []
    monkeypatch.setattr(events, "host", lambda t, urgency="normal": calls.append(t))
    bot = Bot()

    async def run():
        failover._report(bot, "the workstation is unreachable", "urgent")
        await asyncio.sleep(0.01)
    asyncio.run(run())
    assert calls == ["the workstation is unreachable"] and bot.reports == []


def test_failover_report_uses_report_to_main_when_events_off(monkeypatch):
    config.C["events"]["enabled"] = False
    bot = Bot()

    async def run():
        failover._report(bot, "the workstation is back", "normal")
        await asyncio.sleep(0.01)
    asyncio.run(run())
    assert bot.reports == [("the workstation is back", "normal")] and events._buf == []


def test_failover_report_on_hold_stays_quiet_even_with_events_off(monkeypatch):
    config.C["events"]["enabled"] = False
    monkeypatch.setattr(hold, "active", lambda: True)
    bot = Bot()

    async def run():
        failover._report(bot, "x", "normal")
        await asyncio.sleep(0.01)
    asyncio.run(run())
    assert bot.reports == []


def test_allow_events_off_holds_events_while_on_hold(monkeypatch):
    from aetheris import events, hold
    events._buf.clear()
    monkeypatch.setattr(events, "enabled", lambda: True)
    monkeypatch.setattr(hold, "active", lambda: True)
    monkeypatch.setattr(hold, "allow_events", lambda: False)
    events.post("host", None, "standby took over")
    assert events._buf == []
    monkeypatch.setattr(hold, "allow_events", lambda: True)
    events.post("host", None, "standby took over")
    assert len(events._buf) == 1
    events._buf.clear()


def test_urgent_host_event_keeps_its_urgency(monkeypatch):
    from aetheris import app_hub, events
    events._buf.clear()
    events._sent.clear()
    monkeypatch.setattr(events, "enabled", lambda: True)
    out = []
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: out.append(data))
    events.host("moving the workers failed", "urgent")
    events.post("host", None, "something minor")
    events.flush()
    assert out and out[-1]["urgency"] == "urgent"
    events.host("all fine")
    events.flush()
    assert out[-1]["urgency"] == "normal"
