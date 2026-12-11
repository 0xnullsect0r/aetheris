"""Offline: every Discord message that is not the owner's (and not the bot's own) is logged in `messages` and
indexed by recall as source 'discord'; archive search also queries the recall index. Root cause of the gap:
on_message returned on any non-owner author before storing anything, so other people's messages were never kept."""
import asyncio
import datetime as dt
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import bot as bot_mod, brain as brain_mod, config, db, recall  # noqa: E402


def msg(mid, author_id, content, bot=False, guild="Guild", channel="general"):
    return types.SimpleNamespace(
        id=mid, content=content, created_at=dt.datetime.now(dt.timezone.utc), attachments=[],
        guild=types.SimpleNamespace(name=guild) if guild else None,
        channel=types.SimpleNamespace(id=77, name=channel),
        author=types.SimpleNamespace(id=author_id, display_name=f"user{author_id}", bot=bot))


def test_non_owner_messages_logged_owner_and_self_not():
    db.ex("DELETE FROM messages")
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)
    b._connection = types.SimpleNamespace(user=types.SimpleNamespace(id=999))
    for m in (msg(1, 555, "the server is lagging again"), msg(2, config.DISCORD_OWNER_ID, "owner text"),
              msg(3, 999, "our own reply"), msg(4, 666, "build passed", bot=True), msg(1, 555, "dupe event")):
        b.log_message(m)
    rows = db.q("SELECT id, author, bot, content FROM messages ORDER BY id")
    assert [r["id"] for r in rows] == [1, 4], [dict(r) for r in rows]
    assert rows[0]["content"] == "the server is lagging again" and rows[1]["bot"] == 1


def test_recall_indexes_discord_messages():
    db.ex("DELETE FROM messages")
    db.ex("INSERT INTO messages(id,ts,guild,channel_id,channel,author_id,author,bot,content) VALUES(?,?,?,?,?,?,?,?,?)",
          10, __import__("time").time(), "Guild", 77, "general", 555, "sam", 0, "the walrus server needs a restart")
    recall.index(remote=False)
    hits = recall.search_hits("walrus server restart", source="discord")
    assert hits and hits[0]["source"] == "discord" and "walrus" in hits[0]["text"]


def test_archive_search_also_queries_the_recall_index():
    db.ex("DELETE FROM messages")
    db.ex("INSERT INTO messages(id,ts,guild,channel_id,channel,author_id,author,bot,content) VALUES(?,?,?,?,?,?,?,?,?)",
          11, __import__("time").time(), "Guild", 77, "general", 555, "sam", 0, "narwhal deployment question")
    recall.index(remote=False)
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    out = asyncio.run(b._run_tool("archive", {"action": "search", "query": "narwhal"}, "test"))
    assert "long-term index" in out and "narwhal" in out, out
