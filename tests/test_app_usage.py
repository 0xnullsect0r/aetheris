"""Offline: the app's usage governor routes: GET /app/v1/usage (status, priority list, candidates) and
PUT /app/v1/usage/priority (this instance's priority projects; 422 on bad input)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, governor  # noqa: E402
from test_app_api import H, add_worker, fresh, with_client  # noqa: E402


def test_usage_status_and_priority_routes():
    fresh()
    add_worker()
    config.C["governor"] = {"enabled": True}
    db.kv_set(governor.KV_PRIORITY, None)

    async def go(c, _b):
        r = await c.get("/app/v1/usage", headers=H)
        d = await r.json()
        assert r.status == 200 and d["priority_set"] is False and d["priority_projects"] == []
        assert {"project": "testproject", "title": "TestProject"} in d["candidates"]
        assert (await c.put("/app/v1/usage/priority", json={"projects": "x"}, headers=H)).status == 422
        r = await c.put("/app/v1/usage/priority", json={"projects": ["TestProject"]}, headers=H)
        d = await r.json()
        assert r.status == 200 and d["priority_projects"] == ["testproject"] and d["priority_set"] is True
        st = await (await c.get("/app/v1/status", headers=H)).json()
        assert st["usage"]["priority_projects"] == ["testproject"]
        assert (await c.get("/app/v1/usage")).status in (401, 403)       # token required
    try:
        with_client(go)
    finally:
        config.C["governor"] = {"enabled": False}
