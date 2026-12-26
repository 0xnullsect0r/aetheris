"""Offline: the owner's inbox (aetheris/inbox.py + Brain.handle/_locked_turn/preempt). Owner messages to "main" get an
instant ack, are queued while an owner turn runs and answered together in ONE turn; a background turn is preempted by
an owner message and re-run after; read_now() interrupts the running turn and the queued batch is answered;
owner_waiting() is true until the owner has the reply. Brain._dispatch_turn is mocked (asyncio events control timing)."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, config, inbox  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402

OWNER_WHERE = "app chat"
BG_WHERE = "background: worker events"


class Turns:
    """Fake _dispatch_turn: every call is recorded and blocks until released (or auto-replies)."""

    def __init__(self):
        self.calls: list[dict] = []
        self.started = asyncio.Event()
        self.auto = False

    async def dispatch(self, brain, key, text, where, on_progress, auto_ack, images):
        call = {"key": key, "text": text, "where": where, "images": images, "gate": asyncio.Event(),
                "reply": None, "exc": None, "cancelled": False}
        self.calls.append(call)
        self.started.set()
        if self.auto:
            return f"reply to: {text}"
        try:
            await call["gate"].wait()
        except asyncio.CancelledError:
            call["cancelled"] = True
            raise
        if call["exc"]:
            raise call["exc"]
        return call["reply"] if call["reply"] is not None else f"reply to: {text}"

    async def wait_calls(self, n, timeout=3.0):
        async def _w():
            while len(self.calls) < n:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(_w(), timeout)
        return self.calls[n - 1]

    def release(self, i, reply=None, exc=None):
        c = self.calls[i]
        c["reply"], c["exc"] = reply, exc
        c["gate"].set()


@pytest.fixture
def env(monkeypatch):
    # these tests cover the queue mode (an owner message waits for the running owner reply); the default since
    # fix/responsiveness preempts it (tested in test_preempt_owner_turns_option_rereads_together and
    # test_responsiveness.py)
    inb = dict(config.C.get("inbox") or {})
    inb["preempt_owner_turns"] = False
    monkeypatch.setitem(config.C, "inbox", inb)
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()
    emitted: list[tuple] = []
    monkeypatch.setattr(app_hub, "emit", lambda thread, kind, data=None, *a, **k: emitted.append((thread, kind, data)))
    monkeypatch.setattr(brain_mod.Brain, "schedule_precompact", lambda self, key, idle_s=20.0: None)
    monkeypatch.setattr(brain_mod.Brain, "schedule_compact", lambda self, key: None)
    monkeypatch.setattr(brain_mod.av, "owner_back", lambda text: [])
    turns = Turns()

    async def fake_dispatch(self, key, text, where, on_progress, auto_ack, images):
        return await turns.dispatch(self, key, text, where, on_progress, auto_ack, images)
    monkeypatch.setattr(brain_mod.Brain, "_dispatch_turn", fake_dispatch)
    yield turns, emitted, brain_mod.Brain()
    for d in (inbox._pending, inbox._drainers, inbox._owner_turn, inbox._idle):
        d.clear()


def acks(emitted):
    return [d["text"] for (t, k, d) in emitted if k == "notice" and d.get("ack")]


async def settle(n=10):
    for _ in range(n):
        await asyncio.sleep(0)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


# ---------------------------------------------------------------- single message

def test_idle_owner_message_gets_ack_and_reply(env):
    turns, emitted, brain = env

    async def go():
        r = await brain.handle("main", "hello", OWNER_WHERE)
        return r
    turns.auto = True
    assert run(go()) == "reply to: hello"
    assert len(turns.calls) == 1 and turns.calls[0]["text"] == "hello"      # one message: raw text, no batch prompt
    assert acks(emitted) == ["Got it — reading now."]
    ack_ev = [e for e in emitted if e[1] == "notice"][0]
    assert ack_ev[0] == "main"
    assert not inbox.owner_waiting("main") and inbox.pending("main") == 0


def test_ack_is_instant_before_model_work(env):
    turns, emitted, brain = env

    async def go():
        t = asyncio.create_task(brain.handle("main", "hi", OWNER_WHERE))
        await settle(1)
        n_ack_before_turn = len(acks(emitted))
        await turns.wait_calls(1)
        assert inbox.owner_waiting("main")
        turns.release(0)
        return n_ack_before_turn, await t
    n, r = run(go())
    assert n == 1 and r == "reply to: hi"


# ---------------------------------------------------------------- batching

def test_messages_during_owner_turn_are_answered_together(env):
    turns, emitted, brain = env

    async def go():
        t1 = asyncio.create_task(brain.handle("main", "first", OWNER_WHERE))
        await turns.wait_calls(1)
        t2 = asyncio.create_task(brain.handle("main", "second", OWNER_WHERE))
        await settle()
        t3 = asyncio.create_task(brain.handle("main", "third", "discord dm"))
        await settle()
        assert inbox.pending("main") == 2 and inbox.owner_waiting("main")
        assert len(turns.calls) == 1                     # not answered one by one while the first runs
        assert not turns.calls[0]["cancelled"]           # owner turns are not preempted by default
        turns.release(0, "answer one")
        await turns.wait_calls(2)
        assert inbox.pending("main") == 0 and inbox.owner_waiting("main")
        turns.release(1, "answer two and three")
        return await t1, await t2, await t3
    r1, r2, r3 = run(go())
    assert (r1, r2, r3) == ("answer one", "", "answer two and three")   # earlier batched -> "", last gets the reply
    assert len(turns.calls) == 2
    batch = turns.calls[1]
    assert "sent 2 messages" in batch["text"] and "ONE reply" in batch["text"]
    assert batch["text"].index("second") < batch["text"].index("third")
    assert batch["where"] == "discord dm"                # the last message's where
    a = acks(emitted)
    assert a[0] == "Got it — reading now."
    assert a[1].startswith("Got it — I'm still answering") and "together with it" in a[1]
    assert "together with the others" in a[2]
    assert not inbox.owner_waiting("main")


def test_combine():
    one = [{"text": "a", "where": "w", "images": ["i1"], "ts": 0}]
    assert inbox.combine(one) == ("a", "w", ["i1"])
    many = [{"text": "a", "where": "w1", "images": ["i1"], "ts": 0},
            {"text": "b", "where": "w2", "images": [], "ts": 0},
            {"text": "c", "where": "w3", "images": ["i2", "i3"], "ts": 0}]
    text, where, images = inbox.combine(many)
    assert text.startswith(f"{config.OWNER} sent 3 messages")
    assert [ln.split("] ", 1)[1] for ln in text.splitlines()[1:]] == ["a", "b", "c"]
    assert where == "w3" and images == ["i1", "i2", "i3"]


def test_error_reaches_every_future_of_the_batch(env):
    turns, emitted, brain = env

    async def go():
        t1 = asyncio.create_task(brain.handle("main", "first", OWNER_WHERE))
        await turns.wait_calls(1)
        t2 = asyncio.create_task(brain.handle("main", "second", OWNER_WHERE))
        t3 = asyncio.create_task(brain.handle("main", "third", OWNER_WHERE))
        await settle()
        turns.release(0, "ok")
        await turns.wait_calls(2)
        turns.release(1, exc=RuntimeError("boom"))
        return await asyncio.gather(t1, t2, t3, return_exceptions=True)
    r1, r2, r3 = run(go())
    assert r1 == "ok"
    assert isinstance(r2, RuntimeError) and isinstance(r3, RuntimeError)
    assert not inbox.owner_waiting("main")


# ---------------------------------------------------------------- background preemption

def test_owner_message_preempts_background_turn_which_reruns_after(env):
    turns, emitted, brain = env

    async def go():
        bg = asyncio.create_task(brain.handle("main", "worker w1 finished", BG_WHERE))
        await turns.wait_calls(1)
        assert brain.turn_tasks["main"]["owner"] is False
        own = asyncio.create_task(brain.handle("main", "status?", OWNER_WHERE))
        oc = await turns.wait_calls(2)
        assert turns.calls[0]["cancelled"]               # the background turn was interrupted
        assert oc["text"] == "status?"
        assert brain.turn_tasks["main"]["owner"] is True
        await settle()
        assert len(turns.calls) == 2                     # the background turn waits for the owner's reply
        turns.release(1, "all good")
        assert await own == "all good"
        rc = await turns.wait_calls(3)
        assert rc["text"] == "worker w1 finished" and rc["where"] == BG_WHERE
        turns.release(2, "bg done")
        return await bg
    assert run(go()) == "bg done"
    assert acks(emitted) == ["Got it — stopping what I was doing to answer you."]
    assert [c["where"] for c in turns.calls] == [BG_WHERE, OWNER_WHERE, BG_WHERE]


def test_background_turn_waits_while_owner_is_queued(env):
    """A background turn arriving while the owner's message runs does not jump in before the queued batch."""
    turns, emitted, brain = env

    async def go():
        o1 = asyncio.create_task(brain.handle("main", "one", OWNER_WHERE))
        await turns.wait_calls(1)
        o2 = asyncio.create_task(brain.handle("main", "two", OWNER_WHERE))
        await settle()
        bg = asyncio.create_task(brain.handle("main", "event", BG_WHERE))
        await settle()
        turns.release(0)
        c2 = await turns.wait_calls(2)
        assert c2["text"] == "two"                       # the owner's queued message goes before the background one
        turns.release(1)
        c3 = await turns.wait_calls(3)
        assert c3["where"] == BG_WHERE
        turns.release(2)
        return await o1, await o2, await bg
    r = run(go())
    assert r == ("reply to: one", "reply to: two", "reply to: event")


# ---------------------------------------------------------------- read now

def test_read_now_interrupts_and_answers_queue_in_one_turn(env):
    turns, emitted, brain = env

    async def go():
        t1 = asyncio.create_task(brain.handle("main", "long question", OWNER_WHERE))
        await turns.wait_calls(1)
        t2 = asyncio.create_task(brain.handle("main", "also this", OWNER_WHERE))
        t3 = asyncio.create_task(brain.handle("main", "and this", OWNER_WHERE))
        await settle()
        msg = inbox.read_now(brain, "main")
        c2 = await turns.wait_calls(2)
        assert turns.calls[0]["cancelled"]
        assert "sent 3 messages" in c2["text"]           # the interrupted one is re-read with the queued ones
        for w in ("long question", "also this", "and this"):
            assert w in c2["text"]
        turns.release(1, "everything answered")
        return msg, await t1, await t2, await t3
    msg, r1, r2, r3 = run(go())
    assert msg.startswith("Reading your 2 waiting messages now") and "interrupted" in msg
    assert (r1, r2, r3) == ("", "", "everything answered")
    assert len(turns.calls) == 2
    assert not inbox.owner_waiting("main")


def test_read_now_with_nothing_waiting(env):
    _, _, brain = env
    assert inbox.read_now(brain, "main") == "Nothing is waiting: there are no unread messages."


def test_read_now_during_background_turn(env):
    turns, emitted, brain = env

    async def go():
        bg = asyncio.create_task(brain.handle("main", "proactive check", BG_WHERE))
        await turns.wait_calls(1)
        msg = inbox.read_now(brain, "main")
        await turns.wait_calls(2)                        # interrupted background turn re-runs (nothing queued)
        assert turns.calls[0]["cancelled"]
        turns.release(1, "bg")
        return msg, await bg
    msg, r = run(go())
    assert msg.startswith("Interrupted the current reply") and r == "bg"


# ---------------------------------------------------------------- owner_waiting / bypass

def test_owner_waiting_and_wait_idle(env):
    turns, emitted, brain = env

    async def go():
        assert not inbox.owner_waiting("main")
        t = asyncio.create_task(brain.handle("main", "q", OWNER_WHERE))
        await turns.wait_calls(1)
        assert inbox.owner_waiting("main")
        idle = asyncio.create_task(inbox.wait_idle("main", 5))
        await settle()
        assert not idle.done()
        turns.release(0)
        await t
        await asyncio.wait_for(idle, 2)
        assert not inbox.owner_waiting("main")
        controls = [d for (_, k, d) in emitted if k == "control" and "inbox" in d]
        assert controls and controls[-1] == {"inbox": {"pending": 0, "busy": False}}
        assert any(d.get("status", {}).get("ack") for (_, k, d) in emitted if k == "control")   # ack in status too
        assert any(c["inbox"]["busy"] for c in controls)
    run(go())


@pytest.mark.parametrize("key,text,where", [
    ("other", "hi", OWNER_WHERE),                       # not main
    ("main", "event", BG_WHERE),                        # background
    ("main", "(system note)", OWNER_WHERE),             # system text
    ("main", "hi", "phone surface voice-assistant"),    # voice has its own path
])
def test_non_owner_turns_bypass_inbox(env, monkeypatch, key, text, where):
    turns, emitted, brain = env
    turns.auto = True
    called = []
    monkeypatch.setattr(inbox, "submit", lambda *a, **k: called.append(a))
    if "voice" in where:
        async def voice(self, key, text, where, app_thread, on_progress):
            return "voice"
        monkeypatch.setattr(brain_mod.Brain, "_handle_voice", voice)
    run(brain.handle(key, text, where))
    assert not called and not acks(emitted)


def test_inbox_disabled_goes_straight_to_turn(env, monkeypatch):
    turns, emitted, brain = env
    turns.auto = True
    real_get = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: False if k == "inbox.enabled" else real_get(k, d))
    assert run(brain.handle("main", "hi", OWNER_WHERE)) == "reply to: hi"
    assert not acks(emitted)


def _cfg(monkeypatch, **over):
    real_get = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: over[k] if k in over else real_get(k, d))


def test_preempt_owner_turns_option_rereads_together(env, monkeypatch):
    turns, emitted, brain = env
    _cfg(monkeypatch, **{"inbox.preempt_owner_turns": True})

    async def go():
        t1 = asyncio.create_task(brain.handle("main", "first", OWNER_WHERE))
        await turns.wait_calls(1)
        t2 = asyncio.create_task(brain.handle("main", "second", OWNER_WHERE))
        c2 = await turns.wait_calls(2)
        assert turns.calls[0]["cancelled"] and "sent 2 messages" in c2["text"]
        turns.release(1, "both")
        return await t1, await t2
    assert run(go()) == ("", "both")


def test_ack_can_be_turned_off(env, monkeypatch):
    turns, emitted, brain = env
    turns.auto = True
    _cfg(monkeypatch, **{"inbox.ack": False})
    assert run(brain.handle("main", "hi", OWNER_WHERE)) == "reply to: hi"
    assert not acks(emitted)


def test_background_not_preempted_when_option_off(env, monkeypatch):
    turns, emitted, brain = env
    _cfg(monkeypatch, **{"inbox.preempt_background": False})

    async def go():
        bg = asyncio.create_task(brain.handle("main", "event", BG_WHERE))
        await turns.wait_calls(1)
        own = asyncio.create_task(brain.handle("main", "hey", OWNER_WHERE))
        await settle()
        assert not turns.calls[0]["cancelled"] and len(turns.calls) == 1
        turns.release(0, "bg")
        await turns.wait_calls(2)
        turns.release(1, "owner")
        return await bg, await own
    assert run(go()) == ("bg", "owner")
