"""Offline: paired desktop devices. The channel (SSE) registers a device while open; the brain's device tool sends a
request down it and blocks until the device's consent result or a timeout; only approved/always counts as having
run; results from another device or with no consent are rejected; everything is audit-logged; exec is a bash call
in the timeline; the context lists online desktops."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, app_stream, attachments, config, db, devices  # noqa: E402
from aetheris.brain import GROUPED, brain  # noqa: E402

APP = "app-secret-token"
H = {"Authorization": f"Bearer {APP}"}
DEV = {**H, "x-aetheris-device-id": "dev1", "x-aetheris-device-name": "desk", "x-aetheris-device-kind": "desktop",
       "x-aetheris-device-caps": "exec,screenshot,open_url,notify"}


class Bot:
    def busy(self):
        return {"messages": 0, "turns": {}, "compacting": []}


def fresh():
    config.APP_TOKEN, config.API_TOKEN = APP, "worker-token"
    config.C.setdefault("devices", {})["consent_timeout_s"] = 5
    devices._devices.clear()
    devices._pending.clear()
    db.ex("DELETE FROM audit")


def audits():
    return [(r["action"], r["detail"]) for r in db.q("SELECT action, detail FROM audit ORDER BY id")]


async def read_events(resp, n):
    """The next n SSE events (type, data) from a channel response, skipping pings."""
    out, ev = [], None
    while len(out) < n:
        line = (await asyncio.wait_for(resp.content.readline(), 5)).decode().rstrip("\n")
        if line.startswith("event: "):
            ev = line[7:]
        elif line.startswith("data: "):
            out.append((ev, json.loads(line[6:])))
    return out


def run(fn):
    async def go():
        async with TestClient(TestServer(api.make_app(Bot()))) as c:
            return await fn(c)
    return asyncio.run(go())


def test_grouped_mapping_and_timeline_kind():
    assert GROUPED["device"]({"action": "list", "device": "", "command": "", "cwd": "", "target": ""}) == ("device_list", {})
    assert GROUPED["device"]({"action": "exec", "device": " desk ", "command": "ls", "cwd": "/tmp", "target": ""}) == \
        ("device_exec", {"device": "desk", "command": "ls", "cwd": "/tmp"})
    assert GROUPED["device"]({"action": "open", "device": "desk", "command": "", "cwd": "", "target": "https://x"}) == \
        ("device_open", {"device": "desk", "target": "https://x"})
    for bad in ({"action": "exec", "device": "desk", "command": " "}, {"action": "open", "device": "desk", "target": ""},
                {"action": "screenshot", "device": ""}):
        try:
            GROUPED["device"](bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert app_stream.brain_kind("device", {"action": "exec"}) == "bash"
    assert app_stream.brain_kind("device", {"action": "screenshot"}) == "tool"
    assert app_stream.brain_kind("device", {"action": "list"}) == "tool"


def test_no_device_online():
    fresh()
    assert "none online" in devices.context_line()
    assert "No devices online" in devices.describe()
    out = asyncio.run(devices.request("desk", "exec", {"command": "ls"}))
    assert out.startswith("ERROR: no online device")


def test_channel_presence_exec_consent_and_audit():
    fresh()

    async def go(c):
        assert (await c.get("/app/v1/devices/channel")).status == 401                 # app token required
        assert (await c.get("/app/v1/devices/channel", headers=H)).status == 400      # no device identity
        ch = await c.get("/app/v1/devices/channel", headers=DEV)
        assert ch.status == 200
        (kind, hello), = await read_events(ch, 1)
        assert kind == "hello" and hello["device"] == "dev1"
        assert "desk [exec, notify, open_url, screenshot]" in devices.context_line()
        assert "desk (id dev1, desktop)" in devices.describe()

        # approved: the output comes back
        task = asyncio.create_task(brain._tool("device", {"action": "exec", "device": "desk", "command": "uname -a",
                                                          "cwd": "/tmp", "target": ""}, "test"))
        (kind, req), = await read_events(ch, 1)
        assert kind == "device_request" and req["action"] == "exec" and req["command"] == "uname -a"
        assert req["cwd"] == "/tmp" and req["timeout_s"] == 5
        # another device can't answer it; a result needs a consent value
        other = {**DEV, "x-aetheris-device-id": "dev2"}
        r = await c.post("/app/v1/devices/results", headers=other, json={"rid": req["rid"], "consent": "approved"})
        assert r.status == 403
        r = await c.post("/app/v1/devices/results", headers=DEV, json={"rid": req["rid"]})
        assert r.status == 422
        r = await c.post("/app/v1/devices/results", headers=DEV, json={
            "rid": req["rid"], "consent": "approved", "exit_code": 0, "stdout": "Linux box\n", "stderr": ""})
        assert r.status == 200
        out = await asyncio.wait_for(task, 5)
        assert "allowed it (once)" in out and "exit 0" in out and "Linux box" in out
        r = await c.post("/app/v1/devices/results", headers=DEV, json={"rid": req["rid"], "consent": "approved"})
        assert r.status == 404                                                         # answered once only

        # denied: nothing ran, whatever else the result carries
        task = asyncio.create_task(devices.request("dev1", "exec", {"command": "rm -rf /tmp/x"}))
        (_, req), = await read_events(ch, 1)
        await c.post("/app/v1/devices/results", headers=DEV, json={"rid": req["rid"], "consent": "denied",
                                                                   "stdout": "should not show"})
        out = await asyncio.wait_for(task, 5)
        assert "did not allow" in out and "nothing ran" in out and "should not show" not in out

        # timeout: the request is withdrawn from the device and reported as not run
        config.C["devices"]["consent_timeout_s"] = 0.3
        out = await devices.request("desk", "open", {"target": "https://example.com"})
        assert "No consent answer" in out and "nothing ran" in out
        evs = await read_events(ch, 2)
        assert [e[0] for e in evs] == ["device_request", "device_request_cancel"] and evs[0][1]["rid"] == evs[1][1]["rid"]
        assert not devices._pending

        # a capability the device does not offer is refused before anything is sent
        devices._devices["dev1"].caps = ["notify"]
        assert "does not offer exec" in await devices.request("desk", "exec", {"command": "ls"})
        ch.close()
    run(go)
    acts = [a for a, _ in audits()]
    assert "device_online" in acts and acts.count("device_exec") == 2 and "device_open" in acts
    assert acts.count("device_result") >= 3
    assert any(a == "device_exec" and "uname -a" in d for a, d in audits())


def test_screenshot_attachment_shown_in_main():
    fresh()
    shown = []
    from aetheris import app_hub
    app_hub_emit = app_hub.emit
    app_hub.emit = lambda thread, kind, data=None, **k: shown.append((thread, kind, data))
    png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
           b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
    att = attachments.save(png, "shot.png")

    async def go(c):
        ch = await c.get("/app/v1/devices/channel", headers=DEV)
        await read_events(ch, 1)
        task = asyncio.create_task(devices.request("desk", "screenshot", {}))
        (_, req), = await read_events(ch, 1)
        await c.post("/app/v1/devices/results", headers=DEV, json={"rid": req["rid"], "consent": "always",
                                                                   "attachment": att["id"]})
        out = await asyncio.wait_for(task, 5)
        assert "always-allow pattern" in out and att["id"] in out and "main thread" in out
        ch.close()
    try:
        run(go)
    finally:
        app_hub.emit = app_hub_emit
    assert shown and shown[0][0] == "main" and shown[0][2]["attachments"][0]["id"] == att["id"]


def test_tool_offered_and_counted():
    from aetheris import brain as b
    assert "device" in [t["name"] for t in b.TOOLS]
    assert b.tool_limits()[0] <= b.STRICT_TOOL_MAX and b.tool_limits()[1] <= b.STRICT_UNION_MAX
