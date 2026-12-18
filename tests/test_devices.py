"""Offline: the brain's `device` tool on the device channel (device_hub). The tool maps to channel actions,
blocks until the device's answer, only `approved` counts as having run (denied, error, timeout = nothing ran), the
reason reaches the approval card, everything is audit-logged; exec is a bash call in the timeline; the context
lists online desktops; the selftest never sends a real request."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import app_hub, app_stream, attachments, config, db, devices, device_hub  # noqa: E402
from aetheris.brain import GROUPED, brain  # noqa: E402
from aetheris.device_hub import hub  # noqa: E402
from test_app_api import H, fresh as app_fresh, with_client  # noqa: E402

DEV = {"X-Aetheris-Device-Id": "7", "X-Aetheris-Device-Name": "desk", "X-Aetheris-Device-Kind": "desktop",
       "X-Aetheris-Device-Scopes": "chat context exec notify", "X-Aetheris-Device-Caps": "exec screenshot notify open_url"}


def fresh():
    app_fresh()
    hub.conns.clear()
    hub.pending.clear()
    config.C.setdefault("devices", {})["consent_timeout_s"] = 10
    db.ex("DELETE FROM audit")


async def read_event(resp) -> dict:
    buf = ""
    while True:
        line = (await asyncio.wait_for(resp.content.readline(), 10)).decode()
        if line.startswith("data: "):
            buf = line[6:]
        if line == "\n" and buf:
            return json.loads(buf)


def tool(action, device="desk", command="", cwd="", target="", reason=""):
    return brain._tool("device", {"action": action, "device": device, "command": command, "cwd": cwd,
                                  "target": target, "reason": reason}, "test")


async def answer(c, resp, **result):
    req = await read_event(resp)
    assert req["kind"] == "request"
    r = await c.post("/app/v1/device/results", headers={**H, **DEV}, json={"rid": req["data"]["rid"], **result})
    assert r.status == 200
    return req["data"]


def test_grouped_mapping_and_timeline_kind():
    g = GROUPED["device"]
    assert g({"action": "list"}) == ("device_list", {})
    assert g({"action": "exec", "device": " desk ", "command": "ls", "cwd": "/tmp", "reason": "why"}) == \
        ("device_exec", {"device": "desk", "command": "ls", "cwd": "/tmp", "reason": "why"})
    assert g({"action": "open", "device": "desk", "target": "https://x"})[1]["target"] == "https://x"
    for bad in ({"action": "exec", "device": "desk", "command": " "}, {"action": "open", "device": "desk", "target": ""},
                {"action": "screenshot", "device": ""}, {"action": "format", "device": "desk"}):
        try:
            g(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert devices.channel_args("open", {"target": "https://example.com"}) == {"url": "https://example.com"}
    assert devices.channel_args("open", {"target": "firefox"}) == {"app": "firefox"}
    assert devices.channel_args("exec", {"command": "ls", "cwd": ""}) == {"command": "ls"}
    assert g({"action": "ui", "device": "desk", "command": "toggle settings"}) == \
        ("device_ui", {"device": "desk", "command": "toggle settings", "reason": ""})
    assert devices.channel_args("ui", {"command": "state"}) == {"command": "state"}
    try:
        g({"action": "ui", "device": "desk", "command": ""})
        raise AssertionError("ui without a command")
    except ValueError:
        pass
    assert app_stream.brain_kind("device", {"action": "exec"}) == "bash"
    assert app_stream.brain_kind("device", {"action": "screenshot"}) == "tool"
    assert app_stream.brain_kind("device", {"action": "ui"}) == "tool"


def test_nothing_online():
    fresh()
    assert devices.context_line() == "desktop devices: none online"
    assert "No devices online" in asyncio.run(tool("list"))
    out = asyncio.run(tool("exec", command="ls"))
    assert out.startswith("ERROR:") and "not online" in out


def test_exec_open_screenshot_through_the_channel():
    fresh()
    png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
           b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
    att = attachments.save(png, "shot.png")
    shown, emit = [], app_hub.emit
    app_hub.emit = lambda thread, kind, data=None, **k: shown.append((thread, kind, data))

    async def go(c, _b):
        resp = await c.get("/app/v1/device/channel", headers={**H, **DEV})
        assert (await read_event(resp))["kind"] == "hello"
        assert devices.context_line().endswith("desk [exec, open_url, screenshot, notify]")
        assert "desk (id 7, desktop)" in await tool("list")

        t = asyncio.create_task(tool("exec", command="uname -a", cwd="/tmp", reason="check the kernel"))
        req = await answer(c, resp, status="approved", output="Linux desk\n", exit_code=0)
        assert req["action"] == "exec" and req["args"] == {"command": "uname -a", "cwd": "/tmp"}
        assert req["reason"] == "check the kernel" and req["timeout"] == 10
        out = await asyncio.wait_for(t, 5)
        assert "approved it" in out and "exit 0" in out and "Linux desk" in out

        t = asyncio.create_task(tool("exec", command="rm -rf /tmp/x"))
        await answer(c, resp, status="denied", output="should not show")
        out = await asyncio.wait_for(t, 5)
        assert "did not allow" in out and "nothing ran" in out and "should not show" not in out

        t = asyncio.create_task(tool("open", target="https://example.com"))
        req = await answer(c, resp, status="approved", pattern="https://example.com/*")
        assert req["action"] == "open_url" and req["args"] == {"url": "https://example.com"}
        assert "always-allow pattern" in await asyncio.wait_for(t, 5)

        t = asyncio.create_task(tool("screenshot"))
        await answer(c, resp, status="approved", attachment=att["id"])
        out = await asyncio.wait_for(t, 5)
        assert att["id"] in out and "main thread" in out

        # ui is refused while the device doesn't report the cap; with it, it goes down the channel like exec
        out = await tool("ui", command="state")
        assert out.startswith("ERROR:") and "didn't report that capability" in out
        # the cap alone (with exec) is not enough: ui needs its own ui scope
        no_scope = {**DEV, "X-Aetheris-Device-Id": "9", "X-Aetheris-Device-Name": "noscope",
                    "X-Aetheris-Device-Caps": DEV["X-Aetheris-Device-Caps"] + " ui"}
        resp3 = await c.get("/app/v1/device/channel", headers={**H, **no_scope})
        assert "ui" not in (await read_event(resp3))["data"]["device"]["actions"]
        out = await tool("ui", device="noscope", command="state")
        assert out.startswith("ERROR:") and "lacks the ui scope" in out
        resp3.close()
        ui_dev = {**DEV, "X-Aetheris-Device-Id": "8", "X-Aetheris-Device-Name": "uidesk",
                  "X-Aetheris-Device-Caps": DEV["X-Aetheris-Device-Caps"] + " ui",
                  "X-Aetheris-Device-Scopes": DEV["X-Aetheris-Device-Scopes"] + " ui"}
        resp2 = await c.get("/app/v1/device/channel", headers={**H, **ui_dev})
        hello = await read_event(resp2)
        assert "ui" in hello["data"]["device"]["actions"]
        t = asyncio.create_task(tool("ui", device="uidesk", command="toggle settings", reason="open settings"))
        req = await read_event(resp2)
        assert req["data"]["action"] == "ui" and req["data"]["args"] == {"command": "toggle settings"}
        await c.post("/app/v1/device/results", headers={**H, **ui_dev},
                     json={"rid": req["data"]["rid"], "status": "approved", "output": '{"settings": true}'})
        out = await asyncio.wait_for(t, 5)
        assert "approved it" in out and '{"settings": true}' in out
        t = asyncio.create_task(tool("ui", device="uidesk", command="quit"))
        req = await read_event(resp2)
        await c.post("/app/v1/device/results", headers={**H, **ui_dev},
                     json={"rid": req["data"]["rid"], "status": "error", "error": "quit is refused"})
        assert (await asyncio.wait_for(t, 5)).startswith("ERROR on uidesk: quit is refused")
        resp2.close()

        t = asyncio.create_task(tool("exec", command="false"))
        await answer(c, resp, status="error", error="shell missing")
        assert (await asyncio.wait_for(t, 5)).startswith("ERROR on desk: shell missing")
        resp.close()
    try:
        with_client(go)
    finally:
        app_hub.emit = emit
    assert shown and shown[0][0] == "main" and shown[0][2]["attachments"][0]["id"] == att["id"]
    acts = [r["action"] for r in db.q("SELECT action FROM audit ORDER BY id")]
    assert "device.exec" in acts and "device.exec.approved" in acts and "device.exec.denied" in acts
    assert "device.ui" in acts and "device.ui.approved" in acts and "device.ui.error" in acts
    assert "device.open_url.approved" in acts and "device.screenshot.approved" in acts


def test_timeout_means_nothing_ran():
    fresh()
    out = devices.format_result({"device": "desk", "status": "timeout"})
    assert "nothing ran" in out and "withdrawn" in out
    assert "nothing ran" in devices.format_result({"device": "desk", "status": "offline"})
    assert "not run" in devices.format_result({"device": "desk", "status": "weird"})


def test_tool_offered_within_limits():
    from aetheris import brain as b
    assert "device" in [t["name"] for t in b.TOOLS]
    n, u = b.tool_limits()
    assert n <= b.STRICT_TOOL_MAX and u <= b.STRICT_UNION_MAX
    assert device_hub.ACTION_SCOPE["exec"] == "exec"
