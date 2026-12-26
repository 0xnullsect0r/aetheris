"""Offline: discord.mode = reply_only (the Aetheris app is the main channel). Proactive messages go to the app
only; Discord DMs only answer the owner's own DM messages; no project threads or channels are created, enforced
or posted to; the one-time discord_cleanup archives every thread/channel transcript before deleting it, keeps
workers running, and never touches the DM, other servers, the server or the bot."""
import asyncio
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import discord  # noqa: E402

from aetheris import availability as av, bot as bot_mod, brain as brain_mod, config, db, proactive, threads  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

_get = config.get


def mode(m):
    config.get = lambda k, d=None: m if k == "discord.mode" else _get(k, d)


def teardown_function(_f):
    config.get = _get


def mkbot():
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b.ch, b._typers = {}, {}
    sent, app = [], []

    async def dm_send(parts, **kw):
        sent.append(parts)
        return [types.SimpleNamespace(id=1)]
    b.dm_send = dm_send
    b.app_deliver = lambda text, urgency, thread_id=None: app.append(text) or {"id": len(app)}
    return b, sent, app


def test_proactive_delivery_goes_to_the_app_only():
    mode("reply_only")
    b, sent, app = mkbot()
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        out = asyncio.run(b.deliver("Blindspot shipped to the closed test.", "normal"))
    finally:
        av.route = orig
    assert sent == [] and app == ["Blindspot shipped to the closed test."] and out and out[0].id is None
    assert db.one("SELECT 1 FROM audit WHERE action='deliver:app'")


def test_notify_reports_app_delivery():
    mode("reply_only")
    b, sent, app = mkbot()
    br = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(br)
    br.bot = b
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        out = asyncio.run(br._run_tool("notify", {"text": "Ghost Kit is complete.", "urgency": "normal"}, "main"))
    finally:
        av.route = orig
    assert out == "delivered to the Aetheris app (Discord is reply-only)" and sent == []


def test_full_mode_still_uses_the_dm():
    mode("full")
    b, sent, app = mkbot()
    orig = av.route
    av.route = lambda urgency, a=None: "dm"
    try:
        asyncio.run(b.deliver("hello", "normal"))
    finally:
        av.route = orig
    assert sent and app == ["hello"]


def test_no_threads_or_channels_in_reply_only_mode():
    mode("reply_only")
    b, sent, app = mkbot()
    asyncio.run(b._ensure_channels())
    assert b.ch == {}
    assert asyncio.run(b.get_thread(123)) is None and asyncio.run(b.fetch_thread(123)) == (None, False)
    assert asyncio.run(b._project_thread("p", "x")) == (None, False)
    w = types.SimpleNamespace(thread_id=5, project="p", id="w1", kind="builder")
    assert asyncio.run(b.worker_thread(w)) is None
    assert asyncio.run(b.ensure_agent_threads(set()))["created"] == []
    assert asyncio.run(b.sweep_owner_threads()) == []
    src = __import__("inspect").getsource(proactive.tick)
    assert "not _reply_only()" in src


def test_prompt_says_the_app_is_the_channel():
    from aetheris import prompts
    mode("reply_only")
    assert "reply-only backup" in prompts.system_prompt()
    mode("full")
    assert "reply-only backup" not in prompts.system_prompt()


class _Del:
    async def delete(self, reason=None):
        self.deleted = True


class Ch(_Del):
    def __init__(self, cid, name, kind="voice", cat=None, topic=""):
        self.id, self.name, self.category_id, self.topic, self.type, self.deleted = cid, name, cat, topic, kind, False


class TextCh(_Del, discord.TextChannel):
    _type = discord.ChannelType.text.value

    def __init__(self, cid, name, cat=None, topic="", archived=()):
        self.id, self.name, self.category_id, self.topic, self.deleted = cid, name, cat, topic, False
        self._arch = list(archived)

    def archived_threads(self, limit=None):
        async def gen():
            for t in self._arch:
                yield t
        return gen()


class Cat(_Del, discord.CategoryChannel):
    _type = discord.ChannelType.category.value

    def __init__(self, cid, name):
        self.id, self.name, self.deleted = cid, name, False


class Th(_Del):
    def __init__(self, cid, name, parent):
        self.id, self.name, self.parent_id, self.deleted = cid, name, parent, False


def test_discord_cleanup_archives_then_deletes_and_keeps_workers_running():
    mode("reply_only")
    db.ex("DELETE FROM workers")
    wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "kit", "/tmp/k", "builder", str(uuid.uuid4()), 11, "running",
          time.time(), "t", 3)
    cat = Cat(1, bot_mod.CATEGORY)
    old_t = Th(12, "old-proj", 2)
    projects = TextCh(2, "projects", cat=1, archived=[old_t])
    audit = TextCh(3, "audit", cat=1)
    voice = Ch(4, "Aetheris Voice", cat=1)
    general = TextCh(5, "general", cat=None)                      # not ours: untouched
    bridge = TextCh(6, "game-bridge", cat=None, topic="[bridge] relay")
    live_t = Th(11, "kit", 2)
    g = types.SimpleNamespace(categories=[cat], channels=[cat, projects, audit, voice, general, bridge],
                              get_channel=lambda i: None)

    async def active():
        return [live_t]
    g.active_threads = active
    b, sent, app = mkbot()
    b.get_guild = lambda gid: g
    archived = []

    async def archive_thread(t, project=None, delete=True, note=""):
        assert delete is False and not t.deleted                   # saved BEFORE it is deleted
        archived.append(t.name)
        return f"/archive/{t.name}.md"
    orig = threads.archive_thread
    threads.archive_thread = archive_thread
    try:
        dry = asyncio.run(b.discord_cleanup(confirm=False))
        assert "Dry run" in dry and not any(x.deleted for x in (live_t, old_t, projects, audit, voice))
        out = asyncio.run(b.discord_cleanup(confirm=True))
    finally:
        threads.archive_thread = orig
    assert sorted(archived) == sorted(["kit", "old-proj", "projects", "audit", "game-bridge"])
    assert all(x.deleted for x in (live_t, old_t, projects, audit, voice, bridge)) and cat.deleted, out
    assert not general.deleted and "FAILED" not in out
    r = db.one("SELECT status, thread_id FROM workers WHERE id=?", wid)
    assert r["status"] == "running" and r["thread_id"] is None     # the agent keeps running, thread-less
    assert db.kv_get("channels") == {} and db.kv_get("project_threads") == {} and sent == []


def test_cleanup_is_an_archive_action_not_a_new_tool():
    assert "discord_cleanup" not in [t["name"] for t in brain_mod.TOOLS]
    assert brain_mod.GROUPED["archive"]({"action": "discord_cleanup", "query": "confirm"}) == \
        ("discord_cleanup", {"confirm": True})
    assert brain_mod.GROUPED["archive"]({"action": "discord_cleanup"})[1] == {"confirm": False}


def test_failed_brain_turn_is_never_a_digest_and_app_delivery_counts_as_sent():
    """Live 15:09-15:29: 'My API budget is spent...' went to the app every ~3 min: the failed turn's error text
    became the proactive digest, and an app delivery (no Discord id) never counted as sent, so it was retried."""
    import inspect
    src = inspect.getsource(proactive.tick)
    assert "if judged and out and not out.upper().startswith(\"NOTHING\")" in src
    assert "if ids or to_app:" in src
