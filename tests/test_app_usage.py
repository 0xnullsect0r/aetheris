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


def test_usage_controls_the_app_calls(monkeypatch):
    """The app's protocol: POST /app/v1/usage {action, ...} -> {"usage": ...}; the priority list is ORDERED."""
    monkeypatch.setattr(governor, "enabled", lambda: True)
    fresh()
    for k in (governor.KV_USAGE, governor.KV_QUEUE, governor.KV_OVERRIDES, governor.KV_PRIORITY):
        db.kv_set(k, None)

    async def go(c, _b):
        main = (await (await c.get("/app/v1/threads", headers=H)).json())["threads"][0]
        u = main["usage"]
        assert {"priority_projects", "priority_chosen", "queue", "overrides", "max_running"} <= set(u)
        assert u["priority_chosen"] is False
        r = await c.post("/app/v1/usage", headers=H, json={"action": "set", "percent": 42})
        u = (await r.json())["usage"]
        assert r.status == 200 and u["used"] == 42.0 and u["known"] and u["source"] == "owner"
        r = await c.post("/app/v1/usage", headers=H, json={"action": "priorities",
                                                            "projects": ["Zeta", "alpha", "zeta"]})
        u = (await r.json())["usage"]
        assert u["priority_projects"] == ["zeta", "alpha"] and u["priority_chosen"] is True   # order kept
        assert governor.rank("zeta") < governor.rank("alpha") < governor.rank("other")
        r = await c.post("/app/v1/usage", headers=H, json={"action": "override", "project": "infra", "hours": 2})
        assert "infra" in (await r.json())["usage"]["overrides"]
        r = await c.post("/app/v1/usage", headers=H, json={"action": "clear-override", "project": "infra"})
        assert "infra" not in (await r.json())["usage"]["overrides"]
        governor.enqueue({"kind": "start", "project": "infra", "why": "budget"})
        r = await c.post("/app/v1/usage", headers=H, json={"action": "clear-queue"})
        assert (await r.json())["usage"]["queued"] == 0
        for bad in ({"action": "set", "percent": 140}, {"action": "set", "percent": "x"}, {"action": "override"},
                    {"action": "priorities", "projects": "zeta"}, {"action": "nope"}):
            assert (await c.post("/app/v1/usage", headers=H, json=bad)).status == 422, bad
        assert (await c.post("/app/v1/usage", json={"action": "refresh"})).status == 401
        r = await c.post("/app/v1/usage", headers=H, json={"action": "priorities", "projects": []})
        assert (await r.json())["usage"]["priority_projects"] == [] and governor.priority_chosen()
    with_client(go)
