"""Offline tests: worker -> owner relays are never forwarded raw. sanitize() strips "[project]" tags, "Pending
question for X" headers, Discord thread links and Options:/Recommendation: labels; rewrite goes through the
assistant (llm.quick) and falls back to the sanitized text; worker_note DMs the rewritten text only."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, config, relay  # noqa: E402
from aetheris.workers import manager  # noqa: E402
from test_typing import make_bot, patched  # noqa: E402

RAW = ("❓ **[shopsite] Pending question for Pat:**\n"
       "Should I migrate the listings DB tonight?\n\n"
       "**Options:**\n- Tonight\n- Weekend\n"
       "**Recommendation:** Tonight, traffic is lowest.\n"
       "Thread: https://discord.com/channels/158/159/160")


def test_sanitize_strips_tags_headers_links_labels():
    out = relay.sanitize(RAW)
    for bad in ("[shopsite]", "Pending question", "Options:", "Recommendation:", "discord.com", "Thread", "❓", "**"):
        assert bad not in out, (bad, out)
    assert out.startswith("Should I migrate the listings DB tonight?")
    assert "Tonight, traffic is lowest." in out
    assert relay.sanitize(out) == out  # idempotent


def test_sanitize_keeps_ordinary_text():
    for t in ("Update the README with the new flags?", "Note that the build is green.",
              "Keep [brackets] inside a sentence.", "The question is whether to cache."):
        assert relay.sanitize(t) == t
    assert relay.sanitize("[proj] Shipped v2 — <https://discord.com/channels/1/2>") == "Shipped v2"
    assert relay.sanitize("Question: which port?") == "Which port?"
    assert relay.sanitize("<#123> Deploy done") == "Deploy done"


def test_question_rewrite_uses_assistant_and_resanitizes():
    seen = {}

    async def fake_quick(prompt, system="", **kw):
        seen["prompt"], seen["system"] = prompt, system
        return "[shopsite] Want me to migrate the listings DB tonight? I'd do it now while traffic is lowest."
    with patched((relay.llm, "quick", fake_quick)):
        out = asyncio.run(relay.question("shopsite", RAW, ["Tonight", "Weekend"]))
    assert out == "Want me to migrate the listings DB tonight? I'd do it now while traffic is lowest."
    assert "discord.com" not in seen["prompt"] and "Pending question" not in seen["prompt"]
    assert config.NAME in seen["system"]


def test_rewrite_falls_back_to_sanitized_text():
    async def boom(*a, **k):
        raise RuntimeError("budget")
    with patched((relay.llm, "quick", boom)):
        out = asyncio.run(relay.question("shopsite", RAW, ["Tonight", "Weekend"]))
        note = asyncio.run(relay.update("shopsite", "[shopsite] Deployed v3 — https://discord.com/channels/1/2/3"))
    assert out == "Should I migrate the listings DB tonight? Tonight, traffic is lowest. (Tonight / Weekend)", out
    assert note == "shopsite: Deployed v3"


def test_worker_note_dm_is_rewritten_not_raw():
    sent = []

    class Thread:
        id, jump_url = 900, "https://discord.com/channels/1/900"

        async def send(self, t, **kw):
            pass

    async def get_thread(tid):
        return Thread()

    async def deliver(text, urgency, thread_id=None, skip_post=False):
        sent.append(text)

    async def fake_quick(prompt, system="", **kw):
        return "The listings migration finished cleanly."
    w = types.SimpleNamespace(id="w1", project="shopsite", thread_id=900)
    b = make_bot()
    b.get_thread, b.deliver = get_thread, deliver
    with patched((manager, "get", lambda wid: w), (relay.llm, "quick", fake_quick)):
        asyncio.run(b.worker_note("w1", "[shopsite] Migration done", "normal"))
    assert sent == ["The listings migration finished cleanly."]
