"""The voice availability concept is gone: DMs are plain text (no join-voice line, no footer/divider), no urgency or
directive routes to 'voice' or calls the owner, a stored 'voice' directive reads as 'dm'. Live voice stays available
only when the owner joins the voice channel himself (bot.on_voice_state_update / _heard)."""
import asyncio
import os
import re
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import availability as av, bot as bot_mod, brain as brain_mod, db  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

JOIN_OR_FOOTER = re.compile(r"📞|join\s*<#\d+>|join the voice|<t:\d+(:\w)?>|^-#\s*─", re.M | re.I)


class Owner:
    def __init__(self):
        self.dm_channel, self.sent = None, []

    async def send(self, text=None, **kw):
        self.sent.append(text or "")
        return types.SimpleNamespace(id=len(self.sent))


def _bot(owner):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._typers, b.ch = {}, {"voice": 123}
    b.get_channel = lambda cid: types.SimpleNamespace(id=cid, mention=f"<#{cid}>")

    async def get_owner():
        return owner
    b.owner = get_owner
    b.call = None  # must never be needed
    return b


def test_no_dm_text_contains_join_voice_line_or_footer():
    owner = Owner()
    b = _bot(owner)
    orig_dedupe = bot_mod.DM_DEDUPE_SECONDS
    bot_mod.DM_DEDUPE_SECONDS = 0
    db.ex("DELETE FROM memories WHERE kind='directive'")
    try:
        for i, urgency in enumerate(av.URGENCIES):
            asyncio.run(b.deliver(f"Status update number {i}.", urgency))
        # even a legacy 'voice' directive with break-through never calls
        db.ex("INSERT INTO memories(kind,text,mode,break_through,created,active,start_ts) VALUES(?,?,?,?,?,?,?)",
              "directive", "call me", "voice", "critical", time.time(), 1, time.time() - 5)
        asyncio.run(b.deliver("Critical thing.", "critical"))
    finally:
        bot_mod.DM_DEDUPE_SECONDS = orig_dedupe
        db.ex("DELETE FROM memories WHERE kind='directive'")
    assert owner.sent, "deliveries should reach the DM"
    bad = [t for t in owner.sent if JOIN_OR_FOOTER.search(t)]
    assert not bad, f"DM text with a join-voice line or footer: {bad}"
    assert owner.sent[-1] == "Critical thing."


def test_routing_never_returns_voice():
    for mode in ("voice", "dm", "queue", "silent", "bogus"):
        for bt in ("none", "urgent", "critical"):
            a = av.Availability(mode, 1, "x", bt, None)
            for u in av.URGENCIES:
                assert av.route(u, a) != "voice", (mode, bt, u)
    assert av.current().mode in av.MODES and "voice" not in av.MODES
    assert not hasattr(bot_mod.AetherisBot, "call")


def test_directive_voice_mode_is_read_as_dm():
    name, args = brain_mod._g_memory({"action": "directive", "mode": "voice", "text": "x"})
    assert name == "set_directive" and args["mode"] == "dm"
    assert av.normal_mode("voice") == "dm"


def test_live_voice_still_works_when_owner_joins():
    # the inbound live-voice path is intact (joining on the owner's own join, replying to what they say)
    assert callable(bot_mod.AetherisBot.on_voice_state_update)
    assert callable(bot_mod.AetherisBot._heard) and callable(bot_mod.AetherisBot.join_voice)
