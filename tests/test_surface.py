"""Offline: message-origin awareness. App messages carry a `surface` (validated); without one it is inferred from
the device kind and User-Agent and marked inferred; it is stored on the message event and reaches the brain's
'where:' with the reply style for small surfaces; the system prompt explains it."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_api, db, prompts, surface  # noqa: E402
from test_app_api import H, fresh, with_client  # noqa: E402

PHONE_UA = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36"
DESK_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"


def test_resolve_and_where():
    assert surface.resolve("launcher-search", {}) == ("launcher-search", False)
    assert surface.resolve(None, {"X-Aetheris-Surface": "Desktop-Sidebar"}) == ("desktop-sidebar", False)
    assert surface.resolve(None, {"X-Aetheris-Device-Kind": "android"}) == ("mobile-app", True)
    assert surface.resolve(None, {"X-Aetheris-Device-Kind": "desktop"}) == ("desktop-app", True)
    assert surface.resolve(None, {"X-Aetheris-Client-User-Agent": PHONE_UA}) == ("mobile-web", True)
    assert surface.resolve(None, {"User-Agent": DESK_UA}) == ("desktop-web", True)
    assert surface.resolve(None, {}) == ("desktop-web", True)
    for bad in ("tv", 3):
        try:
            surface.resolve(bad, {})
            raise AssertionError(bad)
        except surface.Invalid:
            pass
    w = surface.where("launcher-search", False)
    assert w.startswith("launcher-search (") and "1-3 short sentences" in w and "no markdown" in w
    assert "inferred" in surface.where("mobile-web", True) and "compact" in surface.where("desktop-sidebar", False)
    assert "launcher-search" in prompts.system_prompt() and "where:" in prompts.system_prompt()


def test_message_route_stores_and_passes_the_surface():
    fresh()
    turns = []

    async def fake_turn(key, text, where, images=None):
        turns.append((key, text, where))
        return ""
    real = app_api.brain_turn
    app_api.brain_turn = fake_turn

    async def go(c, _b):
        r = await c.post("/app/v1/threads/main/messages", headers=H, json={"text": "weather?", "surface": "launcher-search"})
        assert r.status == 202
        r = await c.post("/app/v1/threads/main/messages", headers={**H, "X-Aetheris-Client-User-Agent": PHONE_UA},
                         json={"text": "hi"})
        assert r.status == 202
        r = await c.post("/app/v1/threads/main/messages", headers=H, json={"text": "x", "surface": "fridge"})
        assert r.status == 422 and "surface must be one of" in (await r.json())["error"]
        await asyncio.sleep(0.05)
    try:
        with_client(go)
    finally:
        app_api.brain_turn = real
    assert turns[0][2].startswith("Aetheris app, surface launcher-search (") and "no markdown" in turns[0][2]
    assert turns[1][2].startswith("Aetheris app, surface mobile-web (") and "inferred" in turns[1][2]
    import json
    evs = [json.loads(r["data"]) for r in db.q("SELECT data FROM app_events WHERE kind='message' ORDER BY id")]
    assert evs[0]["surface"] == "launcher-search" and "surface_inferred" not in evs[0]
    assert evs[1]["surface"] == "mobile-web" and evs[1]["surface_inferred"] is True
