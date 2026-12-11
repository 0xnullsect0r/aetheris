"""Offline tests: receipt reactions (👀 -> ✅/❌), Discord message dedupe, worker-session reaping, tool guards."""
import asyncio
import os
import subprocess
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, brain as brain_mod, workers  # noqa: E402


class FakeThread(bot_mod.discord.Thread):
    """A project/worker thread for isinstance checks, without discord.py state."""
    def __init__(self):
        pass

    id, topic, typing = 55, None, None


class Chan:  # DM / #inbox / any non-thread channel
    id, topic, typing = 66, None, None


class Msg:
    def __init__(self, mid, guild_id=1, author=9, thread=True):
        self.id, self.content, self.attachments = mid, "hi", []
        self.guild = types.SimpleNamespace(id=guild_id) if guild_id else None
        self.author = types.SimpleNamespace(id=author, bot=False)
        self.channel = FakeThread() if thread else Chan()
        self.log: list[str] = []

    async def add_reaction(self, e):
        self.log.append("+" + e)

    async def remove_reaction(self, e, _user):
        self.log.append("-" + e)


def make_bot(handler):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._seen_msgs, b._wacks, b._inflight, b._recovered = {}, {}, {}, set()
    b._connection = types.SimpleNamespace(user=types.SimpleNamespace(id=1))
    b.community = types.SimpleNamespace(is_watched=lambda g: False, observe=lambda m: None)
    b._handle_owner_message = handler
    return b


def test_ack_success_and_dedupe():
    calls = []

    async def handler(m):
        calls.append(m.id)
        return True
    b, m = make_bot(handler), Msg(1)
    asyncio.run(b.on_message(m))
    asyncio.run(b.on_message(m))  # replayed gateway event
    assert calls == [1]
    assert m.log == ["+👀", "-👀", "+✅"]


def test_ack_failure():
    async def handler(m):
        raise RuntimeError("boom")
    b, m = make_bot(handler), Msg(2)
    asyncio.run(b.on_message(m))
    assert m.log == ["+👀", "-👀", "+❌"]


def test_no_indicators_in_dm_or_inbox():
    async def handler(m):
        return True
    b = make_bot(handler)
    for i, guild in ((10, None), (11, 1)):  # DM (no guild), #inbox / other channel
        m = Msg(i, guild_id=guild, thread=False)
        asyncio.run(b.on_message(m))
        assert m.log == [], m.log
    assert not bot_mod.shows_indicators(Chan()) and bot_mod.shows_indicators(FakeThread())


def test_no_reaction_on_failure_outside_threads():
    async def handler(m):
        raise RuntimeError("boom")
    b, m = make_bot(handler), Msg(12, thread=False)
    asyncio.run(b.on_message(m))
    assert m.log == []


def test_dm_inbox_typing_until_reply_sent():
    """Regression (w25c2): the DM/#inbox lost its typing indicator when reactions were limited to threads.
    Typing must run from receipt, keep refreshing across a long turn, stay on until the reply is sent, and
    no reactions may appear there."""
    events = []

    class TypingChan(Chan):
        def __init__(self, cid):
            self.id = cid

        def typing(self):
            events.append("typing")
            return asyncio.sleep(0)

    async def handler(m):
        await asyncio.sleep(0.35)  # a long tool call
        events.append("reply sent")
        return True
    orig = bot_mod.TYPING_EVERY
    bot_mod.TYPING_EVERY = 0.1
    try:
        b = make_bot(handler)
        b.ch = {"inbox": 77}
        for cid, typed in ((77, True), (66, False)):  # #inbox types; another non-thread channel does not
            events.clear()
            m = Msg(20 + cid, thread=False)
            m.channel = TypingChan(cid)

            async def go():
                await b.on_message(m)
                n = len(events)
                await asyncio.sleep(0.25)
                return n
            n = asyncio.run(go())
            assert m.log == [], m.log
            if typed:
                assert events[0] == "typing" and events.count("typing") >= 3, events
                assert events[-1] == "reply sent" and n == len(events), events  # stopped after the reply
            else:
                assert events == ["reply sent"], events
        orig_dm = bot_mod.discord.DMChannel

        class FakeDM(TypingChan):
            pass
        bot_mod.discord.DMChannel = FakeDM
        try:
            assert b.shows_typing(FakeDM(5)) and not b.shows_typing(FakeThread())
        finally:
            bot_mod.discord.DMChannel = orig_dm
    finally:
        bot_mod.TYPING_EVERY = orig


STATUS_EMOJI = ("👀", "✅", "❌", "⏳", "🧠")


def test_dm_inbox_quiet_no_status_text():
    """discord.quiet_dm: in the DM/#inbox the ONLY working indicator is typing. No ack text, no 'still working',
    no compaction notice, no emoji, no reactions; only the model's own reply text goes out."""
    sent, typed, notice_cb = [], [], []

    class Ch:
        async def send(self, t):
            sent.append(t)

        def typing(self):
            typed.append(1)
            raise RuntimeError("run_turn must not drive typing in the DM (on_message does)")

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        notice_cb.append(on_notice)
        bot_mod.brain.activity[key] = "ssh web: systemctl status atm10"
        await asyncio.sleep(0.35)
        return "answer"
    orig_handle, orig_after = bot_mod.brain.handle, bot_mod.INTERIM_AFTER
    bot_mod.brain.handle, bot_mod.INTERIM_AFTER = fake_handle, 0.1
    try:
        b = make_bot(None)
        assert asyncio.run(b.run_turn(Ch(), "main", "hi", "Discord DM", indicators=False, quiet=True)) == "answer"
        assert sent == [] and typed == [] and notice_cb == [None], (sent, typed, notice_cb)
        assert not hasattr(bot_mod, "ACK_TEXT")
    finally:
        bot_mod.brain.handle, bot_mod.INTERIM_AFTER = orig_handle, orig_after


def test_thread_still_working():
    """Project threads keep 'still working: <what>' after silence plus a typing indicator."""
    sent, typed = [], []

    class Typing:
        async def __aenter__(self):
            typed.append(1)

        async def __aexit__(self, *a):
            return False

    class Ch:
        async def send(self, t):
            sent.append(t)

        def typing(self):
            return Typing()

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        bot_mod.brain.activity[key] = "ssh web: systemctl status atm10"
        await asyncio.sleep(0.3)
        return "answer"
    orig_handle, orig_after = bot_mod.brain.handle, bot_mod.INTERIM_AFTER
    bot_mod.brain.handle, bot_mod.INTERIM_AFTER = fake_handle, 0.1
    try:
        asyncio.run(make_bot(None).run_turn(Ch(), "thread:1", "hi", "thread", indicators=True))
        assert sent and sent[0].startswith("-# ⏳ still working: ssh web") and typed == [1], (sent, typed)
    finally:
        bot_mod.brain.handle, bot_mod.INTERIM_AFTER = orig_handle, orig_after


def test_dm_full_path_no_reaction_no_status():
    """End to end through on_message -> _handle_owner_message -> run_turn for a DM and #inbox: Discord sees
    typing and the reply only; never add_reaction, never a status line or status emoji."""
    sent, typed = [], []

    class FakeDM:
        def __init__(self, cid):
            self.id, self.topic, self.name = cid, None, "dm"

        async def send(self, t):
            sent.append(t)

        def typing(self):
            typed.append(1)
            return asyncio.sleep(0)

    async def fake_handle(key, text, where, on_progress=None, on_notice=None, auto_ack=False):
        await asyncio.sleep(0.3)
        return "the answer"
    orig = (bot_mod.brain.handle, bot_mod.INTERIM_AFTER, bot_mod.TYPING_EVERY, bot_mod.discord.DMChannel)
    bot_mod.brain.handle, bot_mod.INTERIM_AFTER, bot_mod.TYPING_EVERY = fake_handle, 0.05, 0.05
    bot_mod.discord.DMChannel = FakeDM
    try:
        b = make_bot(None)
        del b._handle_owner_message  # use the real handler
        b.ch = {"inbox": 77}
        b._owner_in_voice = lambda: False
        for mid, ch, guild in ((30, FakeDM(5), None), (31, Chan(), 1)):
            if not isinstance(ch, FakeDM):
                ch = FakeDM(77)  # #inbox: a guild text channel with the inbox id
                ch.__class__ = type("Inbox", (), dict(FakeDM.__dict__))
            sent.clear(), typed.clear()
            m = Msg(mid, guild_id=guild, thread=False)
            m.channel = ch
            asyncio.run(b.on_message(m))
            assert m.log == [], m.log  # no add_reaction / remove_reaction
            assert len(sent) == 1 and sent[0].startswith("the answer\n-# "), sent  # reply + divider, one message
            assert typed, "typing indicator must show"
            assert not any(e in t for t in sent for e in STATUS_EMOJI)
    finally:
        bot_mod.brain.handle, bot_mod.INTERIM_AFTER, bot_mod.TYPING_EVERY, bot_mod.discord.DMChannel = orig


def test_dm_path_strings_have_no_status_emoji():
    """Every fixed string that can be posted into the DM/#inbox is plain text."""
    for s in (brain_mod.COMPACT_NOTICE, brain_mod.COMPACT_DONE):
        assert not any(e in s for e in STATUS_EMOJI), s


def test_never_reacts_in_readonly_guild():
    b, m = make_bot(None), Msg(3, guild_id=777)
    asyncio.run(b._ack(m, "👀"))
    assert m.log == []


def test_worker_ack_swaps_on_answer():
    b, m = make_bot(None), Msg(4)
    w = types.SimpleNamespace(id="wx")
    b._wacks["wx"] = {"msgs": [m], "typing": None}
    asyncio.run(b._worker_answered(w))
    assert m.log == ["-👀", "+✅"] and "wx" not in b._wacks
    m2 = Msg(5)
    b._wacks["wx"] = {"msgs": [m2], "typing": None}
    asyncio.run(b._worker_answered(w, ok=False))
    assert m2.log == ["-👀", "+❌"]


def test_reap_kills_only_that_session():
    sid = "0123abcd-dead-beef-0000-111122223333"
    d = tempfile.mkdtemp()
    fake = os.path.join(d, "claude")  # comm must be exactly "claude"
    os.symlink("/usr/bin/bash", fake)
    victim = subprocess.Popen([fake, "-c", "sleep 30; true", sid])
    other = subprocess.Popen([fake, "-c", "sleep 30; true", "ffffffff-0000"])
    try:
        assert workers.reap_cmd("x;") == "true"  # too short / unsafe: matches nothing
        subprocess.run(["bash", "-c", workers.reap_cmd(sid)], timeout=15)
        assert victim.wait(5) is not None
        assert other.poll() is None
    finally:
        for p in (victim, other):
            p.kill()


def test_tool_guards():
    names = [t["name"] for t in brain_mod.TOOLS]
    assert len(names) == len(set(names))
    n_strict, n_union = brain_mod.tool_limits()
    assert n_strict <= 20 and n_union <= 16


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
