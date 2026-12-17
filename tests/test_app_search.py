"""Offline: GET /app/v1/search finds messages across all history (not only what a client has loaded)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from test_app_api import H, add_worker, fresh, with_client  # noqa: E402


def seed():
    fresh()
    add_worker()
    app_hub.emit("main", "message", {"role": "user", "text": "Did the Play review pass?", "source": "app"})
    app_hub.emit("main", "message", {"role": "system", "text": "(system: worker events) the play review passed", "source": "events"})
    app_hub.emit("project:testproject", "message", {"role": "assistant", "text": "Play REVIEW passed for v0.4.3 — café", "source": "worker"})
    app_hub.emit("main", "message", {"role": "assistant", "text": "50% done_now", "source": "aetheris"})
    for i in range(30):
        app_hub.emit("main", "tool_call", {"call_id": f"c{i}", "name": "Bash", "input": {"command": "play review"}})


def test_search_finds_messages_newest_first_and_skips_background_inputs():
    seed()
    hits = hub.search("play review")
    assert [h["data"]["text"] for h in hits] == ["Play REVIEW passed for v0.4.3 — café", "Did the Play review pass?"]
    assert [h["thread"] for h in hits] == ["project:testproject", "main"]
    assert [h["data"]["text"] for h in hub.search("CAFÉ".lower())] == ["Play REVIEW passed for v0.4.3 — café"]
    assert hub.search("play review", thread="main")[0]["data"]["text"] == "Did the Play review pass?"
    assert hub.search("50% done_") and not hub.search("50x done")         # % and _ are literal, not wildcards
    assert hub.search("pl") == [] and hub.search("text") == []          # too short; key names never match
    assert len(hub.search("play review", limit=1)) == 1


def test_search_endpoint():
    seed()

    async def go(c, _b):
        r = await c.get("/app/v1/search?q=play%20review", headers=H)
        assert r.status == 200
        ev = (await r.json())["events"]
        assert len(ev) == 2 and ev[0]["kind"] == "message" and ev[0]["id"] > ev[1]["id"]
        r = await c.get("/app/v1/search?q=play%20review&thread=project%3Atestproject", headers=H)
        assert [e["thread"] for e in (await r.json())["events"]] == ["project:testproject"]
        assert (await c.get("/app/v1/search?q=pl", headers=H)).status == 422
        assert (await c.get("/app/v1/search?q=play&thread=bogus", headers=H)).status == 404
        assert (await c.get("/app/v1/search?q=play&limit=x", headers=H)).status == 422
        assert (await c.get("/app/v1/search?q=play")).status == 401
    with_client(go)
