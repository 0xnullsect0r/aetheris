"""Offline: the device channel (SSE + results), devices online, POST stt, and document attachments
(docs/protocol.md in aetheris-app: "Device channel", "Voice", "Attachments")."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import attachments, device_hub  # noqa: E402
from aetheris.device_hub import DeviceError, hub as dhub  # noqa: E402
from test_app_api import H, fresh, with_client  # noqa: E402

DEV = {"X-Aetheris-Device-Id": "7", "X-Aetheris-Device-Name": "Laptop", "X-Aetheris-Device-Kind": "desktop",
       "X-Aetheris-Device-Scopes": "chat status notify exec", "X-Aetheris-Device-Caps": "exec screenshot notify open_url"}


async def read_event(resp) -> dict:
    """The next SSE event (skipping pings)."""
    buf = ""
    while True:
        line = (await resp.content.readline()).decode()
        if line.startswith(": ping"):
            continue
        if line.startswith("data: "):
            buf = line[6:]
        if line == "\n" and buf:
            return json.loads(buf)


def test_channel_request_result_round_trip():
    fresh()
    dhub.conns.clear()
    dhub.pending.clear()

    async def go(c, _b):
        resp = await c.get("/app/v1/device/channel", headers={**H, **DEV})
        assert resp.status == 200
        hello = await read_event(resp)
        assert hello["kind"] == "hello"
        # exec and open_url (exec scope) and notify; screenshot is a cap but context isn't granted.
        assert hello["data"]["device"]["actions"] == ["exec", "open_url", "notify"]
        on = await (await c.get("/app/v1/devices", headers=H)).json()
        assert [d["name"] for d in on["devices"]] == ["Laptop"]

        task = asyncio.create_task(dhub.request(7, "exec", {"command": "uname -a"}, timeout=10, reason="check"))
        req = await read_event(resp)
        assert req["kind"] == "request" and req["data"]["action"] == "exec"
        rid = req["data"]["rid"]
        # Another device can't answer it; a bad status is refused.
        other = {**DEV, "X-Aetheris-Device-Id": "8"}
        assert (await c.post("/app/v1/device/results", headers={**H, **other}, json={"rid": rid, "status": "approved"})).status == 403
        assert (await c.post("/app/v1/device/results", headers={**H, **DEV}, json={"rid": rid, "status": "yes"})).status == 422
        r = await c.post("/app/v1/device/results", headers={**H, **DEV},
                         json={"rid": rid, "status": "approved", "output": "Linux laptop", "exit_code": 0})
        assert r.status == 200
        res = await task
        assert res["status"] == "approved" and res["output"] == "Linux laptop" and res["exit_code"] == 0
        assert (await c.post("/app/v1/device/results", headers={**H, **DEV}, json={"rid": rid, "status": "approved"})).status == 404

        # Not granted: screenshot needs the context scope.
        try:
            await dhub.request(7, "screenshot", {})
            raise AssertionError("should refuse")
        except DeviceError as e:
            assert "context scope" in str(e)
        # No answer: timeout, and the device is told to drop it.
        device_hub.MAX_TIMEOUT  # noqa: B018
        t2 = asyncio.create_task(dhub.request("laptop", "notify", {"title": "hi"}, timeout=5))
        await read_event(resp)
        res2 = await t2
        assert res2["status"] == "timeout"
        cancel = await read_event(resp)
        assert cancel["kind"] == "cancel" and cancel["data"]["rid"] == res2["rid"]
        resp.close()
        await asyncio.sleep(0.1)
        try:
            await dhub.request(7, "exec", {"command": "true"})
            raise AssertionError("offline")
        except DeviceError as e:
            assert "not online" in str(e)
        # Without device headers (not through the web app's device route) there is no channel.
        assert (await c.get("/app/v1/device/channel", headers=H)).status == 400
    with_client(go)


def test_stt(monkeypatch):
    fresh()
    from aetheris import voice
    import numpy as np
    monkeypatch.setattr(voice, "_decode16k", lambda path: np.zeros(32000, dtype=np.float32))
    monkeypatch.setattr(voice, "transcribe", lambda samples: " hello there ")

    async def go(c, _b):
        r = await c.post("/app/v1/stt", headers={**H, "Content-Type": "audio/ogg"}, data=b"OggS" + b"\0" * 200)
        assert r.status == 200
        d = await r.json()
        assert d["text"] == "hello there" and d["seconds"] == 2.0 and d["provider"]
        assert (await c.post("/app/v1/stt", headers={**H, "Content-Type": "audio/ogg"}, data=b"x")).status == 422
        assert (await c.post("/app/v1/stt", data=b"OggS" + b"\0" * 200)).status == 401
    with_client(go)


def test_document_attachments(tmp_path, monkeypatch):
    fresh()
    t = attachments.save("hello\nfrom the clipboard".encode(), "clipboard.txt")
    assert t["mime"] == "text/plain" and t["name"] == "clipboard.txt" and t["width"] is None
    md = attachments.save("# Notes\ncafé".encode(), "notes.md")
    assert md["mime"] == "text/markdown"
    b = attachments.model_block(md["id"])
    assert b["type"] == "text" and b["text"].startswith("[Attachment notes.md (text/markdown") and "café" in b["text"]
    pdf = attachments.save(b"%PDF-1.4\n%fake\n", "spec.pdf")
    assert pdf["mime"] == "application/pdf"
    monkeypatch.setattr(attachments, "_pdf_text", lambda data: None)
    pb = attachments.model_block(pdf["id"])
    assert pb["type"] == "document" and pb["source"]["media_type"] == "application/pdf"
    monkeypatch.setattr(attachments, "_pdf_text", lambda data: "Page one text")
    pb2 = attachments.model_block(pdf["id"])
    assert pb2["type"] == "text" and "Page one text" in pb2["text"] and "text extracted" in pb2["text"]
    for bad in (b"\x00\x01\x02binary", "x".encode() * 0):
        try:
            attachments.save(bad, "x.bin")
            raise AssertionError("should refuse")
        except attachments.AttachmentError as e:
            assert e.status == 415
    try:
        attachments.save(b"a" * (attachments.MAX_TEXT_BYTES + 1), "big.txt")
        raise AssertionError("too big")
    except attachments.AttachmentError as e:
        assert e.status == 413
    assert "file(s)" in attachments.note([t, md]) and "image(s)" not in attachments.note([t])

    async def go(c, _b):
        r = await c.post("/app/v1/attachments", headers={**H, "Content-Type": "text/plain", "X-Filename": "my%20notes.md"},
                         data="# hi".encode())
        assert r.status == 201
        a = (await r.json())["attachment"]
        assert a["name"] == "my notes.md" and a["mime"] == "text/markdown"
    with_client(go)


def test_ui_action_needs_the_ui_cap_and_scope():
    """Driving the desktop's interface (eDEX-DE 4.0.1): only with the device's "ui" cap and the "ui" scope."""
    fresh()
    dhub.conns.clear()
    dhub.pending.clear()
    c = dhub.connect(9, "Laptop", "desktop", ["chat", "status", "notify"], ["ui", "notify", "bogus"])
    assert c.caps == ["ui", "notify"] and c.actions == ["notify"]
    try:
        asyncio.run(dhub.request(9, "ui", {"command": "toggle settings"}))
        raise AssertionError("should refuse without the ui scope")
    except DeviceError as e:
        assert "ui scope" in str(e)
    dhub.disconnect(c)
    c = dhub.connect(9, "Laptop", "desktop", ["chat", "status", "notify", "ui"], ["ui"])
    assert c.actions == ["ui"]

    async def go():
        t = asyncio.create_task(dhub.request(9, "ui", {"command": "state"}, timeout=10))
        msg = await asyncio.wait_for(c.queue.get(), 5)
        assert msg["data"]["action"] == "ui" and msg["data"]["args"] == {"command": "state"}
        assert dhub.result(9, {"rid": msg["data"]["rid"], "status": "approved", "output": '{"preset":"modern"}'}) == (200, "ok")
        return await t
    res = asyncio.run(go())
    assert res["status"] == "approved" and res["output"] == '{"preset":"modern"}'
    dhub.disconnect(c)
