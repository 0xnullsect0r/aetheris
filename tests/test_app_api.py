"""Offline: the app API (single-user Android/web app backend) and the activity event bus it streams."""
import asyncio
import json
import os
import sys
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, app_api, brain as brain_mod, config, db, events, llm, threads  # noqa: E402

_orig_get = config.get


def enable(on=True, **extra):
    vals = {"app.enabled": on, **extra}
    config.get = lambda k, d=None: vals[k] if k in vals else _orig_get(k, d)


def teardown_function(_f):
    config.get = _orig_get


class Bot:
    def __init__(self):
        self.resumed = []

    async def resume_project(self, key, text=None, thread=None):
        self.resumed.append((key, text))
        return "resumed"


def client_run(coro_fn, bot=None):
    async def go():
        app = api.make_app(bot or Bot())
        async with TestClient(TestServer(app)) as c:
            return await coro_fn(c)
    return asyncio.run(go())


def test_disabled_by_default_and_separate_from_the_worker_token():
    config.get = _orig_get
    async def f(c):
        return (await c.get("/app/info")).status
    assert client_run(f) == 404


def test_pairing_flow_and_device_auth():
    enable()

    async def f(c):
        assert (await c.get("/app/info")).status == 200
        bad = await c.post("/app/pair", json={"code": "NOPE1234", "device_name": "pixel"})
        assert bad.status == 403
        code = app_api.new_pairing_code()
        r = await c.post("/app/pair", json={"code": code.lower(), "device_name": "Pixel 9", "kind": "android"})
        tok = (await r.json())["token"]
        again = await c.post("/app/pair", json={"code": code, "device_name": "other"})
        assert again.status == 403                                   # one use only
        assert (await c.get("/app/me")).status == 401                # no token
        me = await (await c.get("/app/me", headers={"Authorization": f"Bearer {tok}"})).json()
        assert me["name"] == "Pixel 9" and "token_hash" not in me
        assert (await c.get("/app/me", headers={"Authorization": "Bearer wrong"})).status == 401
        return True
    assert client_run(f)
    assert db.one("SELECT 1 FROM app_devices WHERE name='Pixel 9'")
    assert not db.one("SELECT 1 FROM app_devices WHERE token_hash LIKE 'ey%'")   # stored hashed


def test_expired_code_is_rejected():
    enable()
    code = app_api.new_pairing_code()
    db.ex("UPDATE app_pairing SET expires=? WHERE used IS NULL", time.time() - 1)
    assert app_api.redeem(code, "x") is None


def _dev():
    enable()
    return app_api.redeem(app_api.new_pairing_code(), "test")


def test_threads_list_and_sending():
    tok = _dev()
    db.ex("DELETE FROM workers")
    db.kv_set("project_state", {"paused-proj": {"state": "paused"}})
    db.kv_set("project_threads", {"paused-proj": 42, "live-proj": 43})
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", "wa1b2", "live-proj", "/tmp/l", "builder", str(uuid.uuid4()), 43,
          "suspended", time.time(), "t", 2)
    handled = []

    async def handle(key, text, where, **k):
        handled.append((key, text))
        return "ok"
    orig = brain_mod.brain.handle
    brain_mod.brain.handle = handle
    bot = Bot()
    H = {"Authorization": f"Bearer {tok}"}

    async def f(c):
        ts = await (await c.get("/app/threads", headers=H)).json()
        by = {t["scope"]: t for t in ts}
        assert by["main"]["state"] == "conversation" and by["live-proj"]["state"] == "suspended"
        assert by["paused-proj"]["state"] == "paused" and by["live-proj"]["name"] == threads.title("live-proj")
        r = await c.post("/app/threads/main/messages", json={"text": "what's running?"}, headers=H)
        assert (await r.json())["result"] == "accepted"
        await asyncio.sleep(0.05)
        r = await c.post("/app/threads/paused-proj/messages", json={"text": "carry on"}, headers=H)
        assert (await r.json())["result"] == "resumed"
        r = await c.post("/app/threads/main/messages", json={"text": "  "}, headers=H)
        assert r.status == 400
        return True
    try:
        assert client_run(f, bot)
    finally:
        brain_mod.brain.handle = orig
    assert handled == [("main", "what's running?")] and bot.resumed == [("paused-proj", "carry on")]


def test_sse_stream_resumes_after_a_disconnect_and_detail_on_tap():
    tok = _dev()
    H = {"Authorization": f"Bearer {tok}"}
    first = events.publish("text", "main", "hello", text="hello")
    second = events.publish("tool_call", "main", "run_shell: ls", tool="run_shell", input={"command": "ls -la"})

    async def f(c):
        r = await c.get(f"/app/events?since={first}", headers=H)
        assert r.headers["Content-Type"].startswith("text/event-stream")
        chunk = b""
        while b"\n\n" not in chunk:
            chunk += await r.content.read(256)
        r.close()
        assert f"id: {second}".encode() in chunk and b"event: tool_call" in chunk and b"ls -la" not in chunk
        d = await (await c.get(f"/app/events/{second}", headers=H)).json()
        assert d["data"]["input"] == {"command": "ls -la"}            # the full payload only on tap
        page = await (await c.get("/app/threads/main/events?limit=5", headers=H)).json()
        assert page[-1]["id"] == second
        return True
    assert client_run(f)


def test_passkeys_need_configuration():
    tok = _dev()

    async def f(c):
        r = await c.post("/app/passkey/login/options")
        assert r.status == 501 and "passkey_rp_id" in (await r.json())["error"]
        return True
    assert client_run(f)
    enable(**{"app.passkey_rp_id": "aetheris.example.com", "app.passkey_origin": "https://aetheris.example.com"})

    async def g(c):
        r = await c.post("/app/passkey/register/options", headers={"Authorization": f"Bearer {tok}"})
        o = await r.json()
        assert r.status == 200 and o["rp"]["id"] == "aetheris.example.com" and o["challenge"]
        return True
    assert client_run(g)


def _resp(text, tool=False):
    blocks = [types.SimpleNamespace(type="text", text=text, model_dump=lambda **k: {"type": "text", "text": text})]
    if tool:
        blocks.append(types.SimpleNamespace(type="tool_use", id="t1", name="run_shell", input={"command": "uptime"},
                                            model_dump=lambda **k: {"type": "tool_use", "id": "t1",
                                                                    "name": "run_shell", "input": {"command": "uptime"}}))
    return types.SimpleNamespace(content=blocks, stop_reason="tool_use" if tool else "end_turn")


def test_a_brain_turn_publishes_its_live_activity_and_summary():
    script = [_resp("Checking the uptime.", tool=True), _resp("Up 3 days, load 0.4 per uptime.")]
    n = [0]

    async def create(**kw):
        n[0] += 1
        return script[n[0] - 1]

    async def tool(name, inp, key):
        return "exit 0\n up 3 days, load average 0.4"
    orig = llm.create
    llm.create = create
    b = brain_mod.Brain.__new__(brain_mod.Brain)
    brain_mod.Brain.__init__(b)
    b._run_tool, b._load, b._save = tool, (lambda key: []), (lambda key, msgs: None)
    b.context_block = lambda where: "<context/>"
    start = (db.one("SELECT max(id) m FROM app_events") or {"m": 0})["m"] or 0 if _table() else 0
    try:
        asyncio.run(b._turn("main", "how long has it been up?", "app", None))
    finally:
        llm.create = orig
    evs = events.since(start, scope="main")
    kinds = [e["kind"] for e in evs]
    assert kinds[:2] == ["message", "turn_start"] and kinds[-1] == "turn_done"
    assert "tool_call" in kinds and "tool_result" in kinds and kinds.count("text") == 2
    done = evs[-1]
    assert done["summary"].startswith("Thought for") and done["summary"].endswith("ran 1 bash script")
    full = events.get(done["id"])["data"]
    assert full["bash_scripts"] == 1 and full["tool_calls"] == 0 and "Up 3 days" in full["reply"]


def _table():
    return db.one("SELECT name FROM sqlite_master WHERE name='app_events'")


def test_turn_summary_wording():
    assert events.turn_summary(4.4, 0, 0) == "Thought for 4 s"
    assert events.turn_summary(12, 2, 1) == "Thought for 12 s, ran 2 tool calls and 1 bash script"


def test_app_pair_is_a_memory_action_not_a_new_tool():
    assert "app_pair" not in [t["name"] for t in brain_mod.TOOLS]
    assert brain_mod.GROUPED["memory"]({"action": "app_pair"}) == ("app_pair", {})


def test_worker_session_stream_publishes_tool_calls_and_results():
    from aetheris.workers import Worker
    db.ex("DELETE FROM workers")
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", "wf00d", "Live-Proj", "/tmp/l", "builder", str(uuid.uuid4()), 1,
          "running", time.time(), "t", 0)
    w = Worker(db.one("SELECT * FROM workers WHERE id='wf00d'"))
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Running the tests."},
                                                      {"type": "tool_use", "id": "tu1", "name": "Bash",
                                                       "input": {"command": "pytest -q", "description": "run tests"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "12 passed"}]}},
        {"type": "result", "result": "DONE: tests pass", "total_cost_usd": 0.1, "duration_ms": 4200, "num_turns": 2},
    ]

    class Out:
        def __init__(self):
            self.l = [json.dumps(x).encode() + b"\n" for x in lines] + [b""]

        async def readline(self):
            return self.l.pop(0)

    class Proc:
        stdout, stderr, returncode = Out(), None, 0

        async def wait(self):
            return 0
    w.proc = Proc()

    class Sink:
        async def worker_text(self, *a): ...
        async def worker_tools(self, *a): ...
        async def worker_result(self, *a): ...
        async def worker_exit(self, *a): ...
    from aetheris.workers import manager
    orig = manager.sink
    manager.sink = Sink()
    start = (db.one("SELECT max(id) m FROM app_events")["m"] or 0) if _table() else 0
    try:
        asyncio.run(w._read_loop())
    finally:
        manager.sink = orig
    evs = events.since(start, scope="live-proj")
    kinds = [e["kind"] for e in evs]
    assert kinds == ["worker_text", "worker_tool", "worker_tool_result", "worker_result"], kinds
    assert events.get(evs[1]["id"])["data"]["input"]["command"] == "pytest -q"
    assert events.get(evs[2]["id"])["data"]["output"] == "12 passed"
