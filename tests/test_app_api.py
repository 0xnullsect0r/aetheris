"""Offline: the app's HTTP API (/app/v1) with aiohttp's test client. Auth is separate from the worker API (404
without a token, 401 on a wrong one, neither token opens the other's routes); every endpoint; the SSE stream's
replay, `reset` past 2000 events, live events without ids; app messages to main and project threads."""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, app_hub, config, db, threads  # noqa: E402
from aetheris.app_hub import hub  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import Worker, manager  # noqa: E402

APP, WRK = "app-secret-token", "worker-secret-token"
H = {"Authorization": f"Bearer {APP}"}


class FakeBot:
    def __init__(self):
        self.calls = []

    def busy(self):
        return {"messages": len(self.__dict__.get("_app_tasks", ())), "turns": {}, "compacting": []}

    async def post_question(self, qid):
        self.calls.append(("post_question", qid))

    async def worker_note(self, wid, text, urgency):
        self.calls.append(("note", wid, text))

    async def pause_project(self, p):
        st = db.kv_get("project_state", {}) or {}
        st[threads.canonical(p)] = {"state": "paused"}
        db.kv_set("project_state", st)
        self.calls.append(("pause", p))
        return f"{p} paused"

    async def resume_project(self, p, text=None, thread=None):
        st = db.kv_get("project_state", {}) or {}
        st[threads.canonical(p)] = {"state": "active"}
        db.kv_set("project_state", st)
        self.calls.append(("resume", p, text, app_hub.ORIGIN.get()))
        return f"resumed {p}"


class FW(Worker):
    async def send(self, text):
        s = __import__("aetheris.app_stream", fromlist=["x"]).worker_stream(self)
        if s:
            s.on_send(text)
        self.sent.append(text)

    async def stop(self):
        self.stopped = True
        self.set_status("stopped")

    async def halt(self, why):     # the app's Stop ends the agent on its host (control.stop_agent -> halt)
        self.stopped = True
        self.set_status("suspended")

    async def interrupt(self):
        self.interrupted = True

    async def kill_on_host(self):    # the square Stop's host half (control.kill_agent): nothing leaves the test
        self.stopped = True
        return {}


def fresh(token=APP):
    config.APP_TOKEN, config.API_TOKEN = token, WRK
    for t in ("app_events", "workers", "questions"):
        db.ex(f"DELETE FROM {t}")
    db.kv_set("project_state", {})
    db.kv_set("paused_projects", {})
    manager.workers.clear()


def add_worker(project="TestProject", status="idle"):
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", "w1a2b", project, os.path.expanduser("~/TestProject"), "builder", "sess",
          None, status, time.time(), "build the thing", 3)
    w = FW(db.one("SELECT * FROM workers WHERE id='w1a2b'"))
    w.sent = []
    manager.workers[w.id] = w
    return w


def with_client(fn, bot=None):
    async def go():
        bot_ = bot or FakeBot()
        async with TestClient(TestServer(api.make_app(bot_))) as c:
            return await fn(c, bot_)
    return asyncio.run(go())


def test_auth_is_separate_from_the_worker_api():
    fresh(token="")

    async def off(c, _b):
        r = await c.get("/app/v1/info", headers=H)
        assert r.status == 404                                    # no app token configured: the routes don't exist
    with_client(off)
    fresh()

    async def on(c, _b):
        assert (await c.get("/app/v1/info")).status == 401
        assert (await c.get("/app/v1/info", headers={"Authorization": "Bearer nope"})).status == 401
        assert (await c.get("/app/v1/info", headers={"X-Aetheris-Token": WRK})).status == 401   # worker token
        assert (await c.get("/app/v1/info", headers={"Authorization": f"Bearer {WRK}"})).status == 401
        assert (await c.get("/health", headers=H)).status == 401                                # app token
        assert (await c.get("/health", headers={"X-Aetheris-Token": WRK})).status == 200
        r = await c.get("/app/v1/info", headers=H)
        assert r.status == 200
        d = await r.json()
        assert d["name"] == "Aetheris" and d["owner"] == "Alex" and d["discord"] is True
        assert set(d["voice"]) == {"tts", "provider"} and d["version"]
    with_client(on)


def test_status_threads_and_events():
    fresh()
    add_worker()
    app_hub.emit("project:testproject", "message", {"role": "assistant", "text": "Tests pass", "source": "worker"})
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES('q1','w1a2b','Which?',"
          "'[]','normal','pending',?)", time.time())

    async def go(c, _b):
        st = await (await c.get("/app/v1/status", headers=H)).json()
        assert "API spend" in st["budget"] and st["availability"]
        assert st["workers"][0]["id"] == "w1a2b" and st["workers"][0]["project"] == "TestProject"
        ts = (await (await c.get("/app/v1/threads", headers=H)).json())["threads"]
        assert [t["id"] for t in ts] == ["main", "project:testproject"]
        assert ts[0]["pending_questions"] == 1 and ts[0]["worker"] is None
        p = ts[1]
        assert p["title"] == "TestProject" and p["cwd"] == "~/TestProject" and not p["paused"]
        assert p["worker"]["state"] == "suspended" and p["worker"]["turns"] == 3 and p["pending_questions"] == 1
        assert p["last"]["preview"] == "Tests pass"
        r = await c.get("/app/v1/threads/project%3Atestproject/events?limit=5", headers=H)
        d = await r.json()
        assert [e["kind"] for e in d["events"]] == ["message"] and d["more"] is False
        assert (await c.get("/app/v1/threads/project%3Anothing/events", headers=H)).status == 404
        assert (await c.get("/app/v1/threads/bogus/events", headers=H)).status == 404
        assert (await c.get("/app/v1/threads/main/events?before=x", headers=H)).status == 422
    with_client(go)


def test_ask_and_answer_emit_question_events():
    fresh()
    add_worker()

    async def go(c, b):
        r = await c.post("/ask", json={"worker_id": "w1a2b", "question": "Ship it?", "options": ["yes", "no"]},
                         headers={"X-Aetheris-Token": WRK})
        qid = (await r.json())["id"]
        await asyncio.sleep(0)
        # the card is held until the main conversation leaves it for the owner (it answers most itself)
        assert not [e for e in hub.page("project:testproject")[0] if e["kind"] == "question"]
        from aetheris import api as api_mod, availability as av_mod
        orig_route = av_mod.route
        av_mod.route = lambda urgency, a=None: "dm"
        try:
            assert api_mod.show_question_card(qid)
        finally:
            av_mod.route = orig_route
        q = [e for e in hub.page("project:testproject")[0] if e["kind"] == "question"][0]["data"]
        assert q == {"qid": qid, "worker_id": "w1a2b", "project": "TestProject", "question": "Ship it?",
                     "options": ["yes", "no"], "urgency": "normal"}
        assert [e["kind"] for e in hub.page("main")[0]] == ["question"]
        assert (await c.post(f"/app/v1/questions/{qid}/answer", json={}, headers=H)).status == 422
        assert (await c.post("/app/v1/questions/qnope/answer", json={"answer": "x"}, headers=H)).status == 404
        r = await c.post(f"/app/v1/questions/{qid}/answer", json={"answer": "2"}, headers=H)
        assert r.status == 200 and (await r.json()) == {"ok": True}
        assert db.one("SELECT answer FROM questions WHERE id=?", qid)["answer"] == "no"   # option number
        ans = [e for e in hub.page("main")[0] if e["kind"] == "question_answered"][0]["data"]
        assert ans == {"qid": qid, "answer": "no", "by": "owner"}
        assert (await c.post(f"/app/v1/questions/{qid}/answer", json={"answer": "yes"}, headers=H)).status == 409
        await c.post("/notify", json={"worker_id": "w1a2b", "text": "milestone 1 done", "urgency": "low"},
                     headers={"X-Aetheris-Token": WRK})
        n = [e for e in hub.page("project:testproject")[0] if e["kind"] == "notice"][0]["data"]
        assert n == {"text": "milestone 1 done", "level": "info", "source": "worker_note", "urgency": "low"}
    with_client(go)


def test_messages_to_main_and_projects():
    fresh()
    w = add_worker()
    turns = []
    orig = brain.handle

    async def fake_handle(key, text, where, **kw):
        turns.append((key, text, where, app_hub.ORIGIN.get()))
        return "ok"
    brain.handle = fake_handle
    try:
        async def go(c, b):
            r = await c.post("/app/v1/threads/main/messages", json={"text": "hi there", "client_id": "c-1"},
                             headers=H)
            assert r.status == 202
            d = await r.json()
            assert d["ok"] and isinstance(d["event_id"], int)
            ev = hub.page("main")[0][-1]
            assert ev["id"] == d["event_id"] and ev["data"] == {"role": "user", "text": "hi there", "source": "app",
                                                                "client_id": "c-1", "surface": "desktop-web",
                                                                "surface_inferred": True}
            for body in ({}, {"text": ""}, {"text": 5}, {"text": "x", "to": "nobody"}, {"text": "x", "client_id": 3}):
                assert (await c.post("/app/v1/threads/main/messages", json=body, headers=H)).status == 422
            await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "run the tests"}, headers=H)
            await c.post("/app/v1/threads/project%3Atestproject/messages",
                         json={"text": "Aetheris, how is it going?"}, headers=H)
            await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "status?", "to": "aetheris"},
                         headers=H)
            for _ in range(50):
                await asyncio.sleep(0.01)
                if len(turns) == 3 and w.sent:
                    break
            return b
        b = with_client(go)
    finally:
        brain.handle = orig
    assert turns[0][:2] == ("main", "hi there") and turns[0][3] == "app"
    assert turns[0][2].startswith("Aetheris app, surface desktop-web (") and "inferred" in turns[0][2]   # old client
    assert w.sent == ["run the tests"]
    assert [t[0] for t in turns[1:]] == ["project:testproject", "project:testproject"]
    assert "project thread TestProject" in turns[1][2] and turns[1][3] == "app"
    user = [e["data"] for e in hub.page("project:testproject")[0] if e["kind"] == "message"]
    assert [u["text"] for u in user] == ["run the tests", "Aetheris, how is it going?", "status?"]   # echoed once
    assert not b.__dict__.get("_app_tasks")        # tracked while running, gone when done


def test_project_message_answers_a_pending_question_and_resumes_paused():
    fresh()
    w = add_worker()
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES('q9','w1a2b','Which?',"
          "'[\"red\", \"blue\"]','normal','pending',?)", time.time())

    async def go(c, b):
        await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "1"}, headers=H)
        await asyncio.sleep(0.05)
        assert db.one("SELECT answer FROM questions WHERE id='q9'")["answer"] == "red" and w.sent == []
        await b.pause_project("TestProject")
        await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "carry on"}, headers=H)
        await asyncio.sleep(0.05)
        assert b.calls[-1] == ("resume", "testproject", "carry on", "app")
    with_client(go)


def test_control():
    fresh()
    w = add_worker()

    async def go(c, b):
        P = "/app/v1/threads/project%3Atestproject/control"
        assert (await c.post("/app/v1/threads/main/control", json={"action": "stop"}, headers=H)).status == 409
        assert (await c.post(P, json={"action": "explode"}, headers=H)).status == 422
        w.busy = True
        r = await c.post(P, json={"action": "interrupt"}, headers=H)   # the square Stop: a hard kill, not a soft
        d = await r.json()                                             # interrupt that keeps the process
        assert r.status == 200 and w.stopped and not w.busy and not getattr(w, "interrupted", False)
        assert d["status"] == "stopped" and d["worker"] == "w1a2b" and "stopped (hard kill)" in d["text"]
        db.ex("UPDATE workers SET status='idle' WHERE id='w1a2b'")
        w.stopped = False
        assert (await c.post(P, json={"action": "resume"}, headers=H)).status == 409       # not paused
        assert (await (await c.post(P, json={"action": "pause"}, headers=H)).json())["ok"]
        assert (await c.post(P, json={"action": "pause"}, headers=H)).status == 409
        assert (await (await c.post(P, json={"action": "resume"}, headers=H)).json())["text"] == "resumed testproject"
        r = await c.post(P, json={"action": "stop"}, headers=H)
        assert r.status == 200 and w.stopped
    with_client(go)


def test_tts():
    fresh()
    from aetheris import voice

    async def go(c, _b):
        config.VOICE_ENABLED = False
        assert (await c.post("/app/v1/tts", json={"text": "hello"}, headers=H)).status == 404
        config.VOICE_ENABLED = True
        orig = voice.tts

        async def fake_tts(text, fmt="ogg"):
            p = config.WORK / "tts-test.ogg"
            p.write_bytes(b"OggS-fake")
            return str(p)
        voice.tts = fake_tts
        try:
            r = await c.post("/app/v1/tts", json={"text": "hello"}, headers=H)
            assert r.status == 200 and r.content_type == "audio/ogg" and await r.read() == b"OggS-fake"
            assert not (config.WORK / "tts-test.ogg").exists()
            assert (await c.post("/app/v1/tts", json={}, headers=H)).status == 422
        finally:
            voice.tts = orig
    with_client(go)


async def read_frames(resp, n, timeout=3.0):
    frames = []
    cur: dict = {}
    end = time.time() + timeout
    while len(frames) < n and time.time() < end:
        line = (await asyncio.wait_for(resp.content.readline(), timeout)).decode()
        if line == "\n":
            if cur and cur.get("comment") != "connected":   # the stream's opening bytes (+ its retry: hint)
                frames.append(cur)
            cur = {}
            continue
        k, _, v = line.rstrip("\n").partition(": ")
        if k == "":
            cur["comment"] = v
        else:
            cur[k] = v
    return frames


def test_sse_replay_then_live():
    fresh()
    first = app_hub.emit("main", "message", {"role": "user", "text": "one"})
    app_hub.emit("main", "message", {"role": "assistant", "text": "two", "source": "aetheris"})
    app_hub.emit("project:testproject", "notice", {"text": "three", "level": "info"})

    async def go(c, _b):
        r = await c.get(f"/app/v1/stream?since={first['id']}", headers=H)
        assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
        replay = await read_frames(r, 2)
        assert [f["event"] for f in replay] == ["message", "notice"]
        assert [int(f["id"]) for f in replay] == [first["id"] + 1, first["id"] + 2]
        assert json.loads(replay[0]["data"])["data"]["text"] == "two"
        app_hub.emit("main", "text_delta", {"block": 0, "text": "On it"}, turn="t1")
        live = app_hub.emit("main", "turn_end", {"status": "done"}, turn="t1")
        f = await read_frames(r, 2)
        assert f[0]["event"] == "text_delta" and "id" not in f[0]               # live-only: no id line
        assert f[1]["event"] == "turn_end" and int(f[1]["id"]) == live["id"]
        r.close()
    with_client(go)


def test_sse_opens_with_a_fast_retry_hint():
    """The stream tells EventSource to reconnect after RETRY_MS (browser default: 3-5 s of 'reconnecting')."""
    fresh()

    async def go(c, _b):
        from aetheris import app_api
        r = await c.get("/app/v1/stream", headers=H)
        lines = [await asyncio.wait_for(r.content.readline(), 2) for _ in range(3)]
        assert lines == [b": connected\n", b"retry: %d\n" % app_api.RETRY_MS, b"\n"]
        r.close()
    with_client(go)


def test_thread_list_reads_the_workers_table_once_and_canonical_stays_cheap(monkeypatch):
    """The thread list ran on the event loop with O(projects x workers) kv reads (threads.canonical per worker row,
    the workers table re-read per project): 2.5 s per /threads call on the live DB, blocking the SSE stream. Now
    one workers read per list and canonical() reads kv only when it changed."""
    from aetheris import app_api, threads
    fresh()
    for i in range(30):
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", f"w{i:04d}", f"Proj{i % 10}", "/tmp", "builder", "", None, "suspended",
              time.time() + i, "t", 1)
    for i in range(10):
        app_hub.emit(f"project:proj{i}", "message", {"role": "assistant", "text": f"hi {i}", "source": "worker"})
    calls = {"workers": 0, "aliases": 0}
    real_q, real_kv = db.q, db.kv_get

    def q(sql, *a):
        if "FROM workers" in sql and "ORDER BY created" in sql:
            calls["workers"] += 1
        return real_q(sql, *a)

    def kv_get(k, default=None):
        if k == "project_aliases":
            calls["aliases"] += 1
        return real_kv(k, default)
    monkeypatch.setattr(db, "q", q)
    monkeypatch.setattr(db, "kv_get", kv_get)
    threads._aliases_cache["ver"] = -1
    ts = app_api.thread_list()
    assert [t["id"] for t in ts][0] == "main" and len(ts) == 11
    assert {t["last"]["preview"] for t in ts[1:]} == {f"hi {i}" for i in range(10)}
    assert calls["workers"] == 1 and calls["aliases"] <= 1
    # an alias written in this process takes effect at once (the cache is invalidated by the kv write)
    db.kv_set("project_aliases", {"proj1": "proj0"})
    assert threads.canonical("Proj1") == "proj0"
    db.kv_set("project_aliases", {})
    assert threads.canonical("Proj1") == "proj1"


def test_sse_reset_when_too_far_behind_and_ping():
    fresh()
    now = time.time()
    db.conn().executemany("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)",
                          [(now, "main", "notice", None, '{"text":"x","level":"info"}')] * (app_hub.REPLAY_MAX + 1))
    top = hub.max_id()

    async def go(c, _b):
        from aetheris import app_api
        app_api_ping = app_api.PING_S
        app_api.PING_S = 0.05
        try:
            r = await c.get("/app/v1/stream?since=0", headers=H)
            f = await read_frames(r, 2)
            assert f[0]["event"] == "reset" and int(f[0]["id"]) == top
            assert f[1] == {"comment": "ping"}
            r.close()
            r = await c.get(f"/app/v1/stream?since={top}&ping=1", headers=H)
            f = await read_frames(r, 1)
            assert f[0] == {"event": "ping", "data": "{}"}                       # ping=1: a frame EventSource sees
            r.close()
            r = await c.get(f"/app/v1/stream?since={top - 5}", headers=H)
            assert len(await read_frames(r, 5)) == 5                              # within the limit: replayed
            r.close()
        finally:
            app_api.PING_S = app_api_ping
    with_client(go)


def test_a_message_to_an_agent_still_running_cut_off_by_a_restart_waits_for_its_turn(monkeypatch):
    """The thread now shows the worker whose session runs on the host (app-live-worker); writing to it must not
    start a second process on that session (which ends the running one mid-turn): it is queued for the turn's end."""
    from aetheris import bgprobe
    fresh()
    w = add_worker()
    monkeypatch.setattr(bgprobe, "is_live", lambda sid, now=None: sid == w.session_id)
    db.kv_set("worker_task_queue", {})

    async def go(c, _b):
        r = await c.post("/app/v1/threads/project%3Atestproject/messages", json={"text": "also fix the icon"},
                         headers=H)
        assert r.status in (200, 202)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if (db.kv_get("worker_task_queue") or {}).get(w.id):
                break
    with_client(go)
    assert w.sent == [] and (db.kv_get("worker_task_queue") or {}).get(w.id) == ["also fix the icon"]
    notes = [e["data"]["text"] for e in hub.page("project:testproject")[0] if e["kind"] == "notice"]
    assert any("gets your message when that turn ends" in n for n in notes)
