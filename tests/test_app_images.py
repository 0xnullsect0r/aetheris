"""Offline: image attachments. The store (magic bytes decide the type, 10 MB cap, sidecar, model downscale); the
upload/download routes and their auth; messages with attachments (event shape, image blocks for the brain and in a
worker's stream-json); a worker's send_image -> /attach; notify image_path; tool_result images passed through."""
import asyncio
import base64
import io
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from PIL import Image  # noqa: E402

from aetheris import app_hub, app_stream, attachments, brain as brain_mod, config, db, llm  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import manager  # noqa: E402
from test_app_api import APP, WRK, H, FakeBot, add_worker, fresh, with_client  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py

NS = types.SimpleNamespace


def png(w=40, h=20, color=(200, 10, 10)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- store
def test_store_sniffs_caps_and_writes_a_sidecar():
    data = png()
    a = attachments.save(data, "../../etc/screen.png")
    assert a["id"].startswith("att_") and len(a["id"]) == 20 and attachments.valid_id(a["id"])
    assert a == {"id": a["id"], "name": "screen.png", "mime": "image/png", "size": len(data), "width": 40,
                 "height": 20}
    side = json.loads((attachments.root() / f"{a['id']}.json").read_text())
    assert side["created"] > 0 and side["mime"] == "image/png"
    assert attachments.read(a["id"]) == data
    assert attachments.save(data, "again.png")["id"] == a["id"]           # same bytes, stored once
    assert attachments.sniff(b"GIF89a....") == "image/gif"
    assert attachments.sniff(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"
    assert attachments.sniff(b"\xff\xd8\xff\xe0") == "image/jpeg"
    for bad in (b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"%PDF-1.7", b""):
        try:
            attachments.save(bad, "x.png", images_only=True)                # a name or header never decides
            raise AssertionError("stored a non-image")
        except attachments.AttachmentError as e:
            assert e.status == 415
    try:
        attachments.save(b"\x89PNG\r\n\x1a\n" + b"0" * attachments.MAX_BYTES, "big.png")
        raise AssertionError("stored an oversized image")
    except attachments.AttachmentError as e:
        assert e.status == 413
    assert attachments.get("att_nope") is None and attachments.get("../x") is None


def test_model_block_downscales_large_images():
    small = attachments.save(png(), "s.png")
    b = attachments.model_block(small["id"])
    assert b["type"] == "image" and b["source"]["media_type"] == "image/png"
    assert base64.b64decode(b["source"]["data"]) == attachments.read(small["id"])   # small: the original
    big = attachments.save(png(3000, 1000, (1, 2, 3)), "big.png")
    b = attachments.model_block(big["id"])
    im = Image.open(io.BytesIO(base64.b64decode(b["source"]["data"])))
    assert max(im.size) == attachments.MODEL_SIDE and im.size[0] > im.size[1]
    assert (attachments.root() / f"{big['id']}.model").exists()                    # cached
    assert attachments.get(big["id"])["width"] == 3000                              # the original is kept


# ---------------------------------------------------------------- routes
def test_upload_and_download_routes():
    fresh()
    data = png()

    async def go(c, _b):
        assert (await c.post("/app/v1/attachments", data=data)).status == 401
        assert (await c.post("/app/v1/attachments", data=data, headers={"X-Aetheris-Token": WRK})).status == 401
        r = await c.post("/app/v1/attachments", data=data,
                         headers={**H, "Content-Type": "image/png", "X-Filename": "shot.png"})
        assert r.status == 201
        a = (await r.json())["attachment"]
        assert a["name"] == "shot.png" and a["mime"] == "image/png" and a["width"] == 40
        r = await c.post("/app/v1/attachments", data=b"\x00\x01 not an image, not text", headers={**H, "Content-Type": "image/png"})
        assert r.status == 415 and "error" in await r.json()
        big = b"\x89PNG\r\n\x1a\n" + b"0" * (attachments.MAX_BYTES + 10)
        assert (await c.post("/app/v1/attachments", data=big, headers=H)).status == 413
        r = await c.get(f"/app/v1/attachments/{a['id']}", headers=H)
        assert r.status == 200 and await r.read() == data and r.content_type == "image/png"
        assert r.headers["Cache-Control"] == "private, max-age=31536000, immutable"
        assert (await c.get(f"/app/v1/attachments/{a['id']}")).status == 401
        assert (await c.get("/app/v1/attachments/att_0000000000000000", headers=H)).status == 404
    with_client(go)


def test_large_upload_passes_aiohttp_body_limit():
    fresh()
    noise = Image.frombytes("RGB", (1200, 1200), os.urandom(1200 * 1200 * 3))
    buf = io.BytesIO()
    noise.save(buf, "PNG")
    data = buf.getvalue()
    assert len(data) > 2 * 1024 * 1024

    async def go(c, _b):
        r = await c.post("/app/v1/attachments", data=data, headers=H)
        assert r.status == 201 and (await r.json())["attachment"]["size"] == len(data)
    with_client(go)


def test_message_with_attachments_reaches_the_brain_and_the_worker():
    fresh()
    w = add_worker()
    a = attachments.save(png(), "screen.png")
    turns = []
    orig = brain.handle

    async def fake_handle(key, text, where, **kw):
        turns.append((key, text, kw.get("images")))
        return "ok"
    brain.handle = fake_handle

    async def wsend(text, images=None):
        w.sent.append((text, images))
    w.send = wsend
    try:
        async def go(c, _b):
            r = await c.post("/app/v1/threads/main/messages", json={"text": "", "attachments": [a["id"]]}, headers=H)
            assert r.status == 202
            ev = hub.page("main")[0][-1]
            assert ev["data"] == {"role": "user", "text": "", "source": "app", "attachments": [a],
                              "surface": "desktop-web", "surface_inferred": True}
            for bad in ({"attachments": ["att_0000000000000000"]}, {"attachments": "x"},
                        {"text": "", "attachments": []}, {"text": "x", "attachments": [a["id"]] * 9 + ["y"]}):
                assert (await c.post("/app/v1/threads/main/messages", json=bad, headers=H)).status == 422
            await c.post("/app/v1/threads/project%3Atestproject/messages",
                         json={"text": "look", "attachments": [a["id"]]}, headers=H)
            for _ in range(50):
                await asyncio.sleep(0.01)
                if turns and w.sent:
                    break
        with_client(go)
    finally:
        brain.handle = orig
    assert turns == [("main", "", [a["id"]])]
    assert w.sent == [("look", [a["id"]])]


def test_pending_question_answer_names_the_images():
    fresh()
    w = add_worker()
    a = attachments.save(png(), "bug.png")
    import time
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES('q7','w1a2b','Which?',"
          "'[]','normal','pending',?)", time.time())

    async def go(c, _b):
        await c.post("/app/v1/threads/project%3Atestproject/messages",
                     json={"text": "this one", "attachments": [a["id"]]}, headers=H)
        await asyncio.sleep(0.05)
    with_client(go)
    ans = db.one("SELECT answer FROM questions WHERE id='q7'")["answer"]
    assert ans.startswith("this one") and "1 image(s): bug.png" in ans and "not shown" in ans


class Blk:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_dump(self, exclude_none=True):
        return dict(self.__dict__)


def test_brain_turn_gets_image_blocks_and_history_drops_them():
    config.APP_TOKEN = ""
    db.ex("DELETE FROM history")
    a = attachments.save(png(), "screen.png")
    seen = []

    async def fake_create(**kw):
        seen.append(json.loads(json.dumps(kw["messages"])))
        return NS(content=[Blk(type="text", text="A red rectangle.")], stop_reason="end_turn")
    orig = llm.create
    llm.create = fake_create
    try:
        out = asyncio.run(brain.handle("main", "what is this", "Aetheris app", images=[a["id"]]))
    finally:
        llm.create = orig
    assert out == "A red rectangle."
    content = seen[0][-1]["content"]
    assert [b["type"] for b in content] == ["text", "text", "text", "image"]
    assert content[1]["text"] == "what is this" and "screen.png" in content[2]["text"]
    assert content[3]["source"]["media_type"] == "image/png" and content[3]["source"]["data"]
    hist = brain._load("main")
    assert "image" not in [b["type"] for b in hist[-2]["content"]]                  # history: a stand-in
    assert brain_mod.IMAGE_STANDIN in hist[-2]["content"]


def test_worker_send_puts_image_blocks_in_stream_json():
    config.APP_TOKEN = ""
    a = attachments.save(png(), "ui.png")
    written = []

    class Stdin:
        def write(self, b):
            written.append(b)

        async def drain(self):
            pass

    async def go():
        w = manager.create("ImgProject", "/tmp/ip", "builder", None, "x")
        w.proc = NS(returncode=None, stdin=Stdin())
        await w.send("fix this", images=[a["id"]])
        return w
    w = asyncio.run(go())
    msg = json.loads(written[0])
    c = msg["message"]["content"]
    assert [b["type"] for b in c] == ["text", "text", "image"] and c[0]["text"] == "fix this"
    assert c[2]["source"]["type"] == "base64" and w.last_images == [a["id"]]


# ---------------------------------------------------------------- agents -> owner
def test_attach_route_and_send_image_tool(tmp_path=None):
    import tempfile
    fresh()
    add_worker()
    from aetheris import worker_mcp
    d = tempfile.mkdtemp()
    p = os.path.join(d, "shot.png")
    with open(p, "wb") as f:
        f.write(png())
    calls = []
    orig = worker_mcp._post
    worker_mcp._post = lambda path, payload, timeout=30: calls.append((path, payload)) or {"ok": True, "shown": True}
    try:
        assert worker_mcp.send_image(p, "the new header", also_main=True).startswith("sent")
        txt = os.path.join(d, "notes.txt")
        open(txt, "w").write("hello")
        assert "not a PNG" in worker_mcp.send_image(txt)
        assert worker_mcp.send_image(os.path.join(d, "missing.png")).startswith("ERROR")
    finally:
        worker_mcp._post = orig
    assert len(calls) == 1
    path, payload = calls[0]
    assert path == "/attach" and payload["mime"] == "image/png" and payload["name"] == "shot.png"
    assert payload["also_main"] is True and payload["caption"] == "the new header"

    async def go(c, _b):
        r = await c.post("/attach", json={**payload, "worker_id": "w1a2b"}, headers={"X-Aetheris-Token": WRK})
        assert r.status == 200
        d_ = await r.json()
        assert d_["shown"] and d_["attachment"]["name"] == "shot.png"
        assert (await c.post("/attach", json={**payload, "worker_id": "w1a2b"}, headers=H)).status == 401
        bad = {**payload, "worker_id": "w1a2b", "data": base64.b64encode(b"plain text").decode()}
        r = await c.post("/attach", json=bad, headers={"X-Aetheris-Token": WRK})
        assert r.status == 415, await r.text()
        return d_["attachment"]
    att = with_client(go)
    for t in ("project:testproject", "main"):
        m = [e for e in hub.page(t)[0] if e["kind"] == "message"][-1]["data"]
        assert m == {"role": "assistant", "text": "the new header", "source": "worker", "attachments": [att]}


def test_notify_image_path_is_fetched_and_delivered():
    config.APP_TOKEN = APP
    db.ex("DELETE FROM app_events")
    import tempfile
    d = tempfile.mkdtemp()
    p = os.path.join(d, "graph.png")
    with open(p, "wb") as f:
        f.write(png(10, 10))
    from aetheris import host
    assert host.argv("x")[0] == "bash"                 # no worker host in tests: read locally (the real fetch)
    delivered = []

    class Bot:
        async def deliver(self, text, urgency, attachments=None):
            delivered.append((text, urgency, attachments))
            return [NS(id=None, app_event={"id": 1})]
    orig = brain.__dict__.get("bot")
    brain.bot = Bot()
    try:
        out = asyncio.run(brain._tool("notify", {"text": "Look", "urgency": "normal", "image_path": p}, "main"))
        assert "app" in out
        assert delivered[0][2][0]["name"] == "graph.png" and delivered[0][2][0]["mime"] == "image/png"
        out = asyncio.run(brain._tool("notify", {"text": "Look", "urgency": "normal",
                                                 "image_path": os.path.join(d, "nope.png")}, "main"))
        assert out.startswith("ERROR: not sent") and len(delivered) == 1
        out = asyncio.run(brain._tool("notify", {"text": "Plain", "urgency": "low", "image_path": None}, "main"))
        assert delivered[-1] == ("Plain", "low", None)
    finally:
        if orig is not None:
            brain.bot = orig
    # the app delivery carries the image
    from aetheris.bot import AetherisBot
    ev = AetherisBot.app_deliver("Look", "normal", None, [delivered[0][2][0]])
    assert ev["data"]["attachments"] == [delivered[0][2][0]]
    n = [t for t in brain_mod.TOOLS if t["name"] == "notify"][0]["input_schema"]
    assert n["required"] == ["text", "urgency", "image_path"] and n["properties"]["image_path"]["type"] == [
        "string", "null"]


def test_tool_result_images_pass_through():
    config.APP_TOKEN = APP
    db.ex("DELETE FROM app_events")
    imgs = [png(5 + i, 5) for i in range(6)]
    block = {"type": "tool_result", "tool_use_id": "tu9", "content": [
        {"type": "text", "text": "read it"}] + [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": base64.b64encode(b).decode()}} for b in imgs]}
    w = manager.create("PassProject", "/tmp/pp", "builder", None, "x")
    s = app_stream.worker_stream(w)
    s.on_line({"type": "user", "message": {"content": [block]}})
    r = [e for e in hub.page("project:passproject")[0] if e["kind"] == "tool_result"][0]["data"]
    assert len(r["attachments"]) == app_stream.RESULT_IMAGES_MAX == 4
    assert r["attachments"][0]["width"] == 5 and "[image: image/png]" in r["output"]
    s.on_line({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2",
                                                         "content": "plain"}]}})
    r = [e for e in hub.page("project:passproject")[0] if e["kind"] == "tool_result"][-1]["data"]
    assert "attachments" not in r


def test_prune_keeps_referenced_images():
    import time
    config.APP_TOKEN = APP
    db.ex("DELETE FROM app_events")
    keep = attachments.save(png(7, 7), "keep.png")
    drop = attachments.save(png(8, 8), "drop.png")
    for a in (keep, drop):
        m = attachments.get(a["id"])
        m["created"] = time.time() - 100 * 86400
        (attachments.root() / f"{a['id']}.json").write_text(json.dumps(m))
    app_hub.emit("main", "message", {"role": "user", "text": "", "attachments": [keep]})
    hub.prune(90)
    assert attachments.get(keep["id"]) and attachments.get(drop["id"]) is None
