"""Offline: the owner's controls (aetheris.control), the app routes /app/v1/control*, the project thread's stop
action (control.stop_agent), and the brain's workers action=hold / stop_all / stop worker_id=all.
Nothing reaches a host: Worker.runner and host.sh are replaced by recorders."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, config, control, db, hold, host, inbox  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import Worker, manager  # noqa: E402

APP, WRK = "app-secret-token", "worker-secret-token"
H = {"Authorization": f"Bearer {APP}"}
CALLS: list = []


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = self.killed = False

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9


class FW(Worker):
    async def runner(self, op, timeout=40):
        CALLS.append(("runner", self.id, op))
        return {}


class HangW(FW):
    async def halt(self, why):
        CALLS.append(("halt-hang", self.id))
        await asyncio.sleep(10)


class BoomW(FW):
    async def halt(self, why):
        raise RuntimeError("host down")


class FakeBot:
    def busy(self):
        return {"messages": 0, "turns": {}, "compacting": []}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    config.APP_TOKEN, config.API_TOKEN = APP, WRK
    for t in ("app_events", "workers", "questions"):
        db.ex(f"DELETE FROM {t}")
    db.kv_set("project_state", {})
    db.kv_set("paused_projects", {})
    db.kv_set(hold.KV, {})
    db.kv_set("last_deliberate_stop", None)
    manager.workers.clear()
    inbox._pending.clear()
    brain.turn_tasks.clear()
    CALLS.clear()

    async def fake_sh(cmd, timeout=60, local=False):
        CALLS.append(("sh", cmd))
        return 0, ""
    monkeypatch.setattr(host, "sh", fake_sh)
    yield
    manager.workers.clear()


SESS = "0123abcd-4567-89ef-0123-456789abcdef"


def add(wid, project, cls=FW, busy=False, proc=False, status="idle"):
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, project, os.path.expanduser(f"~/{project}"), "builder", SESS,
          None, status, time.time(), "t", 1)
    w = cls(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.busy = busy
    if proc:
        w.proc = FakeProc()
    manager.workers[w.id] = w
    return w


def audits(action):
    return [r["detail"] for r in db.q("SELECT detail FROM audit WHERE action=? ORDER BY id", action)]


def run(coro):
    return asyncio.run(coro)


def with_client(fn):
    async def go():
        async with TestClient(TestServer(api.make_app(FakeBot()))) as c:
            return await fn(c)
    return asyncio.run(go())


# ---------- control.py ----------

def test_live_agents_counts_busy_proc_and_relaying_only():
    a = add("wa", "A", busy=True)
    b = add("wb", "B", proc=True)
    c = add("wc", "C")
    add("wd", "D")
    c.relaying = lambda: True
    assert {w.id for w in control.live_agents(manager)} == {a.id, b.id, c.id}


def test_stop_agent_halts_on_host_and_marks_stopped():
    w = add("wa", "Alpha", busy=True, proc=True)
    p = w.proc
    out = run(control.stop_agent(w, "owner"))
    assert out == "wa (Alpha) stopped"
    assert ("runner", "wa", "stop") in CALLS                        # detached agent ended on its host
    assert any(c[0] == "sh" and SESS in c[1] for c in CALLS)         # its session reaped there
    assert p.terminated and not w.busy
    assert w.status == "stopped"                                     # not halt's 'suspended'
    assert db.kv_get("last_deliberate_stop")
    assert audits("agent_stop") and "wa (Alpha)" in audits("agent_stop")[-1]


def test_stop_agent_halt_timeout_or_error_still_stops():
    w = add("wh", "Hang", cls=HangW, proc=True)
    t0 = time.time()
    out = run(control.stop_agent(w, "owner", timeout=0.2))
    assert time.time() - t0 < 3 and out.endswith("stopped")
    assert w.proc.killed and w.status == "stopped"
    assert "TimeoutError" in audits("agent_stop_error")[-1]
    w2 = add("wx", "Boom", cls=BoomW, proc=True)
    run(control.stop_agent(w2, "aetheris"))
    assert w2.proc.killed and w2.status == "stopped" and "host down" in audits("agent_stop_error")[-1]


def test_stop_all_warns_over_bulk_limit_then_stops_with_confirm():
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN + 1)]
    r = run(control.stop_all(manager, False))
    assert not r["ok"] and r["stopped"] == [] and len(r["would_stop"]) == len(ws)
    assert "w0 (P0)" in r["would_stop"] and "Confirm" in r["text"]
    assert all(w.status == "idle" for w in ws) and not any(c[0] == "runner" for c in CALLS)
    r = run(control.stop_all(manager, True))
    assert r["ok"] and sorted(r["stopped"]) == sorted(w.id for w in ws) and r["would_stop"] == []
    assert r["text"] == f"Stopped {len(ws)} agents."
    assert all(w.status == "stopped" for w in ws)
    assert audits("stop_all_agents")


def test_stop_all_at_or_under_limit_and_empty():
    ws = [add(f"w{i}", f"P{i}", proc=True) for i in range(control.BULK_WARN)]
    add("idle", "Idle")
    r = run(control.stop_all(manager, False))
    assert r["ok"] and sorted(r["stopped"]) == sorted(w.id for w in ws)
    assert db.one("SELECT status FROM workers WHERE id='idle'")["status"] == "idle"
    manager.workers.clear()
    r = run(control.stop_all(manager, False))
    assert r["ok"] and r["stopped"] == [] and r["text"] == "No agent was running."
    add("one", "One", busy=True)
    assert run(control.stop_all(manager, True))["text"] == "Stopped 1 agent."


def test_state_and_command():
    add("wa", "A", busy=True)
    inbox._pending["main"] = [{"text": "x"}, {"text": "y"}]
    brain.inflight["main"] = time.time()
    brain.activity["main"] = "thinking"
    try:
        st = control.state(manager, brain)
    finally:
        brain.inflight.pop("main", None)
        brain.activity.pop("main", None)
    assert st["hold"]["active"] is False
    assert st["main"] == {"busy": True, "pending": 2, "activity": "thinking"}
    assert st["agents"]["live"] == 1 and st["agents"]["cap"] == manager.cap() > 0
    assert control.state(manager)["main"]["busy"] is False
    assert run(control.command("status", manager)) == "Hold is off."
    assert "Hold is ON" in run(control.command("stop testing the switch", manager))
    assert hold.state()["reason"] == "testing the switch" and hold.state()["by"] == "aetheris"
    assert run(control.command("", manager)).startswith("Hold is ON since")
    assert "Hold cleared" in run(control.command("clear", manager))
    assert not hold.active()


# ---------- app routes ----------

def test_app_control_state_and_hold():
    add("wa", "A", proc=True)

    async def go(c):
        r = await c.get("/app/v1/control", headers=H)
        d = await r.json()
        assert r.status == 200 and d["hold"]["active"] is False and d["agents"]["live"] == 1
        assert "pending" in d["main"]
        assert (await c.get("/app/v1/control")).status == 401
        assert (await c.post("/app/v1/control/hold", json={"action": "pause"}, headers=H)).status == 422
        r = await c.post("/app/v1/control/hold", json={"action": "stop", "reason": "dinner"}, headers=H)
        d = await r.json()
        assert r.status == 200 and d["ok"] and d["hold"]["active"] and d["hold"]["reason"] == "dinner"
        assert hold.active()
        assert (await (await c.get("/app/v1/control", headers=H)).json())["hold"]["active"] is True
        r = await c.post("/app/v1/control/hold", json={"action": "resume"}, headers=H)
        assert (await r.json())["hold"]["active"] is False and not hold.active()
        kinds = [e["kind"] for e in db.q("SELECT kind FROM app_events WHERE thread='main'")]
        assert kinds.count("notice") == 2
    with_client(go)


def test_app_stop_agents_409_then_confirm():
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN + 1)]

    async def go(c):
        r = await c.post("/app/v1/control/stop-agents", json={}, headers=H)
        d = await r.json()
        assert r.status == 409 and len(d["would_stop"]) == len(ws) and d["error"]
        assert all(w.status == "idle" for w in ws)
        r = await c.post("/app/v1/control/stop-agents", json={"confirm": "yes"}, headers=H)   # only literal true
        assert r.status == 409
        r = await c.post("/app/v1/control/stop-agents", json={"confirm": True}, headers=H)
        d = await r.json()
        assert r.status == 200 and d["ok"] and sorted(d["stopped"]) == sorted(w.id for w in ws)
        assert all(w.status == "stopped" for w in ws)
        assert sum(1 for c_ in CALLS if c_[0] == "runner") == len(ws)   # each via Worker.halt
    with_client(go)


def test_app_read_now(monkeypatch):
    seen = []
    monkeypatch.setattr(brain, "preempt", lambda key, why: seen.append((key, why)) or True)

    async def go(c):
        d = await (await c.post("/app/v1/control/read-now", json={}, headers=H)).json()
        assert d["ok"] and "Nothing is waiting" in d["text"] and not seen
        inbox._pending["main"] = [{"text": "a"}, {"text": "b"}, {"text": "c"}]
        brain.turn_tasks["main"] = {"task": object(), "owner": False, "since": time.time()}
        d = await (await c.post("/app/v1/control/read-now", json={}, headers=H)).json()
        assert "Reading your 3 waiting messages now" in d["text"] and "interrupted" in d["text"]
        assert seen == [("main", "Read now pressed")]
    with_client(go)


def test_thread_control_stop_uses_stop_agent(monkeypatch):
    w = add("wa", "TestProject", busy=True, proc=True)
    called = []
    real = control.stop_agent

    async def spy(w_, by="owner", timeout=60):
        called.append((w_.id, by))
        return await real(w_, by, timeout)
    monkeypatch.setattr(control, "stop_agent", spy)

    async def go(c):
        r = await c.post("/app/v1/threads/project%3Atestproject/control", json={"action": "stop"}, headers=H)
        d = await r.json()
        assert r.status == 200 and d["text"] == "wa (TestProject) stopped"
    with_client(go)
    assert called == [("wa", "owner")] and w.status == "stopped" and ("runner", "wa", "stop") in CALLS


# ---------- the brain's tool ----------

def test_g_workers_mapping():
    g = brain_mod._g_workers
    assert g({"action": "hold", "text": None}) == ("hold", {"text": "status"})
    assert g({"action": "hold", "text": "stop x"}) == ("hold", {"text": "stop x"})
    assert g({"action": "stop_all", "text": None}) == ("stop_all", {"confirm": False})
    assert g({"action": "stop_all", "text": " Confirm "}) == ("stop_all", {"confirm": True})
    assert g({"action": "stop", "worker_id": "ALL"}) == ("stop_all", {"confirm": False})
    assert g({"action": "stop", "worker_id": "wa"}) == ("stop_worker", {"worker_id": "wa"})


def _call(**kw):
    inp = {"action": None, "project": None, "cwd": None, "text": None, "worker_id": None, "thread_id": None}
    inp.update(kw)
    return run(brain._tool("workers", inp, "main"))


def test_brain_tool_hold_stop_and_stop_all():
    assert _call(action="hold", text="stop owner asked").startswith("Hold is ON")
    assert hold.state()["by"] == "aetheris"
    assert _call(action="hold").startswith("Hold is ON since")
    assert _call(action="hold", text="clear").startswith("Hold cleared")
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN + 1)]
    out = _call(action="stop", worker_id="all")
    assert out.startswith("NOT STOPPED") and all(w.status == "idle" for w in ws)
    assert _call(action="stop_all").startswith("NOT STOPPED")
    assert _call(action="stop_all", text="confirm") == f"Stopped {len(ws)} agents."
    assert all(w.status == "stopped" for w in ws)
    w = add("solo", "Solo", busy=True)
    assert _call(action="stop", worker_id="solo") == "solo (Solo) stopped" and w.status == "stopped"
    assert _call(action="stop", worker_id="nope") == "ERROR: no such worker"


def test_brain_stop_all_without_confirm_only_previews():
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN)]
    _call(action="stop_all")
    assert all(w.status == "idle" for w in ws)
