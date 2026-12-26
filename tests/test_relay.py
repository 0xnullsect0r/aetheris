"""Offline tests: worker -> owner relays are never forwarded raw. sanitize() strips "[project]" tags, "Pending
question for X" headers, Discord thread links and Options:/Recommendation: labels from the text the MAIN
conversation reads; no separate composer exists; worker notes are input, not DMs; a dedupe window is the net."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aetheris import bot as bot_mod, relay  # noqa: E402
from aetheris.workers import manager  # noqa: E402
from test_typing import make_bot, patched  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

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


def test_flatten_drops_option_bullets():
    assert relay.flatten("Ship it?\n- Yes\n- No\nI'd say yes.", drop=["Yes", "No"]) == "Ship it? I'd say yes."


def test_relay_has_no_composer_of_its_own():
    """Only the main conversation writes to the owner: the relay module must not call a model."""
    src = open(relay.__file__).read()
    assert "import llm" not in src and "from . import" not in src and not hasattr(relay, "question") and not hasattr(relay, "update")


def test_worker_note_is_input_for_main_context_not_a_dm():
    reported, delivered = [], []

    class Thread:
        id, jump_url = 900, "https://discord.com/channels/1/900"

        async def send(self, t, **kw):
            pass

    async def get_thread(tid):
        return Thread()

    async def report(text, urgency="normal", **kw):
        reported.append(text)

    async def deliver(*a, **k):
        delivered.append(a)
    w = types.SimpleNamespace(id="w1", project="shopsite", thread_id=900)
    b = make_bot()
    b.get_thread, b.report_to_main, b.deliver = get_thread, report, deliver
    with patched((manager, "get", lambda wid: w)):
        asyncio.run(b.worker_note("w1", "[shopsite] Migration done — https://discord.com/channels/1/2/3", "normal"))
    assert delivered == [] and len(reported) == 1
    assert "Migration done" in reported[0] and "[shopsite]" not in reported[0] and "discord.com" not in reported[0]


def test_dedupe_window_drops_near_identical_delivery():
    sent = []

    class Owner:
        dm_channel = None

        async def send(self, text=None, **kw):
            sent.append(text)
            return types.SimpleNamespace(id=len(sent))
    b = make_bot()
    b.get_channel = lambda cid: None

    async def owner():
        return Owner()
    b.owner = owner
    with patched((bot_mod.av, "route", lambda u, a=None: "dm"), (bot_mod, "DM_DEDUPE_SECONDS", 120)):
        asyncio.run(b.deliver("Need the Apple code that just went to your phone ending 51.", "urgent"))
        asyncio.run(b.deliver("Need the Apple code that just went to your phone ending 51!", "urgent"))
        asyncio.run(b.deliver("Something else entirely.", "normal"))
    assert len(sent) == 2 and sent[1].startswith("Something else")
