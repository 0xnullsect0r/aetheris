"""Offline tests: the DM is the only main chat surface. No #inbox is created (a legacy one is deleted), DM failures
retry the DM and never post a mention in a channel, the 'post' route is a silent DM, voice replies go to the DM."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import availability as av, bot as bot_mod, config, db  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py


class Owner:
    def __init__(self, fail=0):
        self.sent, self.fail, self.dm_channel = [], fail, None

    async def send(self, text=None, **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("Cannot send messages to this user")
        self.sent.append((text, kw))
        return types.SimpleNamespace(id=1000 + len(self.sent))


class GuildChan:
    def __init__(self, cid):
        self.id, self.sent, self.deleted = cid, [], False

    async def send(self, text=None, **kw):
        self.sent.append(text)

    async def delete(self, reason=None):
        self.deleted = True


def make_bot(owner, chans=None):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._typers = {}
    chans = chans or {}
    b.ch = {k: c.id for k, c in chans.items()}
    b.get_channel = lambda cid: next((c for c in chans.values() if c.id == cid), None)

    async def get_owner():
        return owner
    b.owner = get_owner
    return b


def run(coro, route):
    orig_route, orig_sleep, orig_retries = av.route, asyncio.sleep, bot_mod.DM_RETRIES
    av.route = lambda urgency, a=None: route
    bot_mod.DM_RETRIES = (0, 0, 0)
    try:
        return asyncio.run(coro)
    finally:
        av.route, bot_mod.DM_RETRIES = orig_route, orig_retries


def test_no_inbox_channel_is_created():
    assert "inbox" not in bot_mod.TEXT_CHANNELS
    assert "inbox" not in (config.DEFAULTS["discord"]["channels"])
    assert "inbox" in bot_mod.LEGACY_CHANNELS


def test_dm_failure_retries_dm_and_never_pings_a_channel():
    owner, legacy, audit = Owner(fail=2), GuildChan(77), GuildChan(88)
    b = make_bot(owner, {"inbox": legacy, "audit": audit})
    run(b.deliver("build finished", "normal"), "dm")
    assert [t for t, _ in owner.sent] and owner.sent[0][0].startswith("build finished")
    assert legacy.sent == [] and audit.sent == []


def test_dm_undeliverable_is_logged_and_audited_not_posted():
    owner, legacy, audit = Owner(fail=99), GuildChan(77), GuildChan(88)
    b = make_bot(owner, {"inbox": legacy, "audit": audit})
    run(b.deliver("hello there", "urgent"), "dm")
    assert legacy.sent == []
    assert audit.sent and not any(f"<@{config.DISCORD_OWNER_ID}>" in t for t in audit.sent)
    row = db.one("SELECT * FROM audit WHERE action='dm_failed' ORDER BY id DESC LIMIT 1")
    assert row and "hello there" in row["detail"]


def test_post_route_is_a_silent_dm_without_mention():
    owner, legacy = Owner(), GuildChan(77)
    b = make_bot(owner, {"inbox": legacy})
    run(b.deliver("fyi: backups ok", "low"), "post")
    assert legacy.sent == [] and len(owner.sent) == 1
    text, kw = owner.sent[0]
    assert kw.get("silent") is True and f"<@{config.DISCORD_OWNER_ID}>" not in text


def test_legacy_inbox_channel_deleted_and_kv_cleaned():
    legacy = GuildChan(77)
    b = make_bot(Owner())
    b.ch = {"inbox": 77, "projects": 1}
    g = types.SimpleNamespace(get_channel=lambda cid: legacy if cid == 77 else None)
    asyncio.run(b._drop_legacy_channels(g, {"inbox": 77}))
    assert legacy.deleted and "inbox" not in b.ch


def test_delivery_logged_as_sent_only_with_a_discord_message_id():
    db.ex("DELETE FROM audit")
    owner = Owner()
    b = make_bot(owner, {"audit": GuildChan(88)})
    sent = run(b.deliver("the build is green", "normal"), "dm")
    row = db.one("SELECT detail FROM audit WHERE action='deliver:dm'")
    assert sent and row and f"ids={sent[0].id}" in row["detail"]
    b2 = make_bot(Owner(fail=99), {"audit": GuildChan(88)})
    assert run(b2.deliver("never arrives", "normal"), "dm") == []
    assert not db.one("SELECT 1 FROM audit WHERE action='deliver:dm' AND detail LIKE '%never arrives%'")
    assert db.one("SELECT 1 FROM audit WHERE action='deliver_failed' AND detail LIKE '%never arrives%'")
    run(b.deliver("later please", "normal"), "queue")
    q = db.one("SELECT detail FROM audit WHERE action='deliver:queue'")
    assert q and "not sent" in q["detail"]
