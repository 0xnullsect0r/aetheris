"""Offline: with Discord on and the app configured, the bot mirrors into the app: the owner's message in a project
thread reaches the worker and shows as a `discord` user message there; the main conversation's deliveries are
app messages with their urgency (DM sent as before). Nothing changes on the Discord side."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_stream, config, db  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from test_paused_projects import make, run  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py


def test_owner_thread_message_to_worker_is_shown_once_as_discord():
    config.APP_TOKEN = "tok"
    db.ex("DELETE FROM app_events")
    b, m, w, t = make("TestProject")

    async def send(text):   # the real Worker.send's app part, then record
        app_stream.worker_stream(w).on_send(text)
        w.sent.append(text)
    w.send = send
    b._worker_pending = lambda *a: None
    b._connection = types.SimpleNamespace(user=None)
    msg = types.SimpleNamespace(id=7, content="run the tests again", attachments=[], channel=t)
    assert run(m, b._handle_owner_message(msg)) is False
    assert w.sent == ["run the tests again"]
    evs = [e for e in hub.page("project:testproject")[0] if e["kind"] == "message"]
    assert [e["data"] for e in evs] == [{"role": "user", "text": "run the tests again", "source": "discord"}]
    assert any(e["kind"] == "turn_start" for e in hub.page("project:testproject")[0])


def test_delivery_is_an_app_message_and_the_dm_still_goes_out():
    config.APP_TOKEN = "tok"
    db.ex("DELETE FROM app_events")
    b, m, w, t = make("TestProject")
    dms = []

    async def dm_send(parts, **kw):
        dms.append((parts, kw.get("source")))
        return [types.SimpleNamespace(id=99)]
    b.dm_send = dm_send
    sent = asyncio.run(b.deliver("The build is green.", "urgent"))
    assert [x.id for x in sent] == [99] and dms == [(["The build is green."], "main:deliver")]
    ev = hub.page("main")[0][-1]
    assert ev["data"] == {"role": "assistant", "text": "The build is green.", "source": "aetheris",
                          "urgency": "urgent"}


def test_nothing_is_emitted_without_the_app():
    config.APP_TOKEN = ""
    db.ex("DELETE FROM app_events")
    b, m, w, t = make("TestProject")

    async def dm_send(parts, **kw):
        return [types.SimpleNamespace(id=1)]
    b.dm_send = dm_send
    asyncio.run(b.deliver("Different text entirely.", "urgent"))
    assert db.one("SELECT COUNT(*) n FROM app_events")["n"] == 0
