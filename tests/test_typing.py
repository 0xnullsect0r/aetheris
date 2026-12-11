"""Offline tests: the DM/#inbox typing keepalive (continuous until the reply is sent, robust to failures,
shared by concurrent messages, survives compaction waits) and the reply divider (footer, chunking, TTS)."""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, config, voice  # noqa: E402
from aetheris.brain import brain  # noqa: E402


class Chan:
    """A DM-like channel recording typing triggers and sends with timestamps."""
    def __init__(self, cid=5, fail=None):
        self.id, self.topic, self.name = cid, None, "dm"
        self.events: list[tuple[str, float, str]] = []
        self.fail = fail  # callable(n) -> exception to raise for trigger n, or None

    def typing(self):
        n = sum(1 for e in self.events if e[0] == "typing")
        self.events.append(("typing", time.monotonic(), ""))
        exc = self.fail(n) if self.fail else None
        if exc == "hang":
            return asyncio.sleep(3600)
        if exc:
            raise exc
        return asyncio.sleep(0)

    async def send(self, t, **kw):
        self.events.append(("send", time.monotonic(), t))

    def typed(self, after=0.0):
        return [e[1] for e in self.events if e[0] == "typing" and e[1] >= after]

    def sends(self):
        return [e[2] for e in self.events if e[0] == "send"]


def make_bot():
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._seen_msgs, b._wacks, b._inflight, b._recovered = {}, {}, {}, set()
    b._connection = types.SimpleNamespace(user=types.SimpleNamespace(id=1))
    b.community = types.SimpleNamespace(is_watched=lambda g: False, observe=lambda m: None)
    b.ch = {"inbox": 77}
    b._owner_in_voice = lambda: False
    return b


class Msg:
    def __init__(self, mid, ch, text="hi"):
        self.id, self.content, self.attachments, self.guild = mid, text, [], None
        self.author = types.SimpleNamespace(id=config.DISCORD_OWNER_ID, bot=False)
        self.channel = ch
        self.log: list[str] = []

    async def add_reaction(self, e):
        self.log.append("+" + e)

    async def remove_reaction(self, e, _u):
        self.log.append("-" + e)


class patched:
    """Temporarily set module attributes."""
    def __init__(self, *triples):
        self.triples, self.saved = triples, []

    def __enter__(self):
        for obj, name, val in self.triples:
            self.saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, val)

    def __exit__(self, *a):
        for obj, name, val in reversed(self.saved):
            setattr(obj, name, val)


def dm(cls_chan):
    """Make discord.DMChannel the fake class so shows_typing() treats it as the DM."""
    return (bot_mod.discord, "DMChannel", cls_chan)


def max_gap(times, start, end):
    pts = [start] + [t for t in times if start <= t <= end] + [end]
    return max(b - a for a, b in zip(pts, pts[1:]))


def test_keepalive_continuous_through_long_turn_and_stops_after_reply():
    """A long multi-round turn: typing never lapses longer than one period, and nothing after the reply."""
    ch = Chan()

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        await asyncio.sleep(0.25)            # thinking
        await on_progress("On it: checking the server.")
        await asyncio.sleep(0.4)             # long tool call / background wait
        await on_progress("Still at it, second round.")
        await asyncio.sleep(0.25)
        return "all done"

    with patched((bot_mod, "TYPING_EVERY", 0.08), (brain, "handle", fake_handle), dm(Chan)):
        b = make_bot()

        async def go():
            t0 = time.monotonic()
            await b.on_message(Msg(1, ch))
            t_end = time.monotonic()
            await asyncio.sleep(0.3)
            return t0, t_end
        t0, t_end = asyncio.run(go())
    reply_at = max(e[1] for e in ch.events if e[0] == "send")
    assert ch.sends()[0] == "On it: checking the server."
    assert ch.sends()[-1].startswith("all done\n-# ")
    assert max_gap(ch.typed(), t0, reply_at) < 0.2, ch.events  # never more than ~one period without typing
    assert not ch.typed(after=t_end), "typing must stop once the reply is sent"
    assert not b._typers


def test_progress_send_repokes_typing_immediately():
    """Sending a progress line clears Discord's typing; the keepalive re-triggers right away, not next tick."""
    ch = Chan()

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        await asyncio.sleep(0.15)
        await on_progress("Looking now.")
        await asyncio.sleep(0.5)
        return "ok"

    with patched((bot_mod, "TYPING_EVERY", 5.0), (bot_mod, "TYPING_MIN_GAP", 0.0),
                 (brain, "handle", fake_handle), dm(Chan)):
        asyncio.run(make_bot().on_message(Msg(2, ch)))
    sent_at = next(e[1] for e in ch.events if e[0] == "send")
    after = ch.typed(after=sent_at)
    assert after and after[0] - sent_at < 0.1, ch.events


def test_failures_rate_limits_and_hangs_do_not_kill_keepalive():
    class RateLimited(Exception):
        status, retry_after = 429, 0.01

    def fail(n):
        return [RuntimeError("boom"), RateLimited(), "hang", None][n % 4]
    ch = Chan(fail=fail)

    async def go():
        k = bot_mod.TypingKeeper(ch, every=0.03)
        k.hold()
        await asyncio.sleep(0.6)
        alive = k.active
        k.release()
        await asyncio.sleep(0.05)
        return k, alive
    with patched((bot_mod, "TYPING_TIMEOUT", 0.05)):
        k, alive = asyncio.run(go())
    assert alive and len(ch.typed()) >= 8 and k.triggers >= 2, (len(ch.typed()), k.triggers)
    assert not k.active


def test_keepalive_restarts_if_loop_dies():
    ch = Chan()

    async def go():
        k = bot_mod.TypingKeeper(ch, every=0.05)
        k.hold()
        await asyncio.sleep(0.02)
        k.task.cancel()               # simulate the loop dying
        await asyncio.sleep(0.01)
        assert not k.active
        k.poke()                      # the next progress send / hold brings it back
        await asyncio.sleep(0.12)
        alive = k.active
        k.release()
        return alive
    assert asyncio.run(go())


def test_concurrent_messages_share_typing():
    """Message B is still being worked on when A's reply goes out: typing continues (and is re-shown at once)
    until B's reply is sent."""
    ch = Chan()
    gate = {}

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        await asyncio.sleep(0.2 if text == "a" else 0.6)
        return f"reply {text}"

    with patched((bot_mod, "TYPING_EVERY", 0.08), (bot_mod, "TYPING_MIN_GAP", 0.0),
                 (brain, "handle", fake_handle), dm(Chan)):
        b = make_bot()

        async def go():
            t0 = time.monotonic()
            ta = asyncio.create_task(b.on_message(Msg(10, ch, "a")))
            await asyncio.sleep(0.05)
            tb = asyncio.create_task(b.on_message(Msg(11, ch, "b")))
            await ta
            gate["a_done"] = time.monotonic()
            assert b._typers[ch.id].holders == 1 and b._typers[ch.id].active
            await tb
            gate["b_done"] = time.monotonic()
            await asyncio.sleep(0.25)
            return t0
        t0 = asyncio.run(go())
    a_sent = next(e[1] for e in ch.events if e[0] == "send" and e[2].startswith("reply a"))
    b_sent = next(e[1] for e in ch.events if e[0] == "send" and e[2].startswith("reply b"))
    assert max_gap(ch.typed(), t0, b_sent) < 0.2, ch.events
    assert any(a_sent <= t - 0 < a_sent + 0.05 for t in ch.typed()), "re-shown right after A's reply"
    assert not ch.typed(after=gate["b_done"])


def test_typing_survives_compaction_splice_wait():
    """The conversation lock is held by a background compaction splice: the turn waits, typing keeps going,
    no compaction notice is posted in the DM, and the reply ends it."""
    ch = Chan()

    async def fake_turn(key, text, where, on_progress, auto_ack=False):
        return "after compaction"

    async def splice():
        lock = brain.locks.setdefault("main", asyncio.Lock())
        async with lock:
            brain._splicing.add("main")
            await asyncio.sleep(0.5)
            brain._splicing.discard("main")

    with patched((bot_mod, "TYPING_EVERY", 0.08), (brain, "_turn", fake_turn),
                 (brain, "needs_compact", lambda msgs: False), dm(Chan)):
        b = make_bot()

        async def go():
            brain.locks.pop("main", None)
            t0 = time.monotonic()
            sp = asyncio.create_task(splice())
            await asyncio.sleep(0.01)
            await b.on_message(Msg(20, ch))
            await sp
            done = time.monotonic()
            await asyncio.sleep(0.2)
            return t0, done
        t0, done = asyncio.run(go())
    assert ch.sends() and ch.sends()[0].startswith("after compaction"), ch.sends()
    assert len(ch.sends()) == 1  # no "compacting" notice in the DM
    sent = next(e[1] for e in ch.events if e[0] == "send")
    assert sent - t0 >= 0.45 and max_gap(ch.typed(), t0, sent) < 0.2
    assert not ch.typed(after=done)


def test_typing_stops_when_turn_fails():
    ch = Chan()

    async def boom(m):
        await asyncio.sleep(0.1)
        raise RuntimeError("turn failed")

    with patched((bot_mod, "TYPING_EVERY", 0.03), dm(Chan)):
        b = make_bot()
        b._handle_owner_message = boom

        async def go():
            await b.on_message(Msg(30, ch))
            t = time.monotonic()
            await asyncio.sleep(0.15)
            return t
        t = asyncio.run(go())
    assert ch.typed() and not ch.typed(after=t) and not b._typers


# ---------- reply divider ----------
def test_footer_default_and_off_switch():
    f = bot_mod.reply_footer(1_700_000_000)
    assert f.startswith("-# ") and "<t:1700000000:t>" in f and config.NAME in f
    assert len(f) <= 40 and "\n" not in f  # one short line: no wrap on a narrow phone
    with patched((config, "C", {**config.C, "discord": {**config.C["discord"], "reply_footer": ""}})):
        assert bot_mod.reply_footer() == ""
        assert bot_mod.with_footer("hello") == ["hello"]


def test_with_footer_chunking_respects_limit():
    f = bot_mod.reply_footer()
    assert bot_mod.with_footer("short") == [f"short\n{f}"]
    long = "\n".join("x" * 100 for _ in range(40))          # ~4 KB -> several parts
    parts = bot_mod.with_footer(long)
    assert parts[-1].endswith(f) and all(len(p) <= 2000 for p in parts)
    assert sum(p.count(f) for p in parts) == 1
    full = "y" * 1890                                       # last part can't take the footer: it goes alone
    parts = bot_mod.with_footer(full, limit=1900)
    assert parts == [full, f]
    assert bot_mod.with_footer("") == [f]


def test_footer_only_in_dm_and_inbox_replies():
    dmch, inbox = Chan(5), Chan(77)

    class Thread(bot_mod.discord.Thread):
        def __init__(self):
            self.id, self.sent = 55, []

        async def send(self, t, **kw):
            self.sent.append(t)
    th = Thread()
    with patched(dm(Chan)):
        b = make_bot()
        asyncio.run(b.send_reply(dmch, "hi there"))
        asyncio.run(b.send_reply(th, "hi there"))
    assert dmch.sends() == [f"hi there\n{bot_mod.reply_footer()}"]
    assert th.sent == ["hi there"]


def test_divider_after_reply_sent_as_progress():
    """When the model's final text already went out as a progress line, the turn still closes with the divider."""
    ch = Chan()

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        await on_progress("Here's the answer.")
        return ""
    with patched((bot_mod, "TYPING_EVERY", 0.05), (brain, "handle", fake_handle), dm(Chan)):
        asyncio.run(make_bot().on_message(Msg(40, ch)))
    assert ch.sends() == ["Here's the answer.", bot_mod.reply_footer()], ch.sends()


def test_proactive_dm_notification_gets_divider():
    dmch = Chan(5)

    class Owner:
        dm_channel = dmch

        async def send(self, t):
            await dmch.send(t)
    b = make_bot()

    async def owner():
        return Owner()
    b.owner = owner
    with patched((bot_mod.av, "route", lambda u: "dm")):
        asyncio.run(b.deliver("Backup finished.", "normal"))
    assert dmch.sends() == [f"Backup finished.\n{bot_mod.reply_footer()}"]


def test_tts_never_reads_divider():
    text = f"The server is up.\n{bot_mod.reply_footer()}"
    said = voice.speakable(text)
    assert said == "The server is up.", said
    assert "t:" not in voice.speakable("ok <t:1700000000:t>") and "─" not in voice.speakable("a\n──────\nb")
