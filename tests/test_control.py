"""Offline: the owner's controls (aetheris.control), the app routes /app/v1/control*, the project thread's stop
action (control.stop_agent), and the brain's workers action=hold / stop_all / stop worker_id=all.
Nothing reaches a host: Worker.runner and host.sh are replaced by recorders."""
LEGACY_ARCHIVE_SETUP = True
LEGACY_RUNSTATE = True
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from aetheris import api, config, control, db, hold, host, inbox, procscan  # noqa: E402
from aetheris import brain as brain_mod  # noqa: E402
from aetheris.brain import brain  # noqa: E402
from aetheris.workers import Worker, manager  # noqa: E402

APP, WRK = "app-secret-token", "worker-secret-token"
H = {"Authorization": f"Bearer {APP}"}
CALLS: list = []
SCAN: dict = {}     # procscan host output by mode ("scan" | "kill"), per target; default: nothing runs there
EMPTY_KILL = '{"units": [], "killed": [], "left": [], "units_left": [], "by_wid": {}}'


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
        return {"killed": [], "alive": False} if op == "kill" else {}


class HangW(FW):
    async def kill_on_host(self):
        CALLS.append(("host-hang", self.id))
        await asyncio.sleep(10)


class BoomW(FW):
    async def kill_on_host(self):
        raise RuntimeError("host down")


class FakeBot:
    def busy(self):
        return {"messages": 0, "turns": {}, "compacting": []}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(config, "APP_TOKEN", APP)   # restored afterwards: an app token left set changes how
    monkeypatch.setattr(config, "API_TOKEN", WRK)   # later test files route notices (app_hub.enabled)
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

    async def fake_scan_run(target, cmd, timeout):   # procscan never reaches a real host here
        mode = "kill" if " kill --names" in cmd else "scan"
        CALLS.append(("scan", mode, target, cmd.rsplit("' ", 1)[1]))
        return 0, SCAN.get((mode, target), EMPTY_KILL if mode == "kill" else "")
    monkeypatch.setattr(procscan, "_run", fake_scan_run)
    SCAN.clear()
    db.kv_set("owner_stopped", {})
    yield
    manager.workers.clear()
    db.kv_set(hold.KV, {})              # never leak a Stop/hold or an owner stop into the next test file
    db.kv_set("owner_stopped", {})
    db.ex("DELETE FROM workers")
    db.ex("DELETE FROM questions")
    db.kv_set("project_state", {})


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


def test_stop_agent_hard_kills_on_host_and_marks_stopped():
    w = add("wa", "Alpha", busy=True, proc=True)
    p = w.proc
    out = run(control.stop_agent(w, "owner"))
    assert out == "wa (Alpha) stopped"
    assert ("runner", "wa", "kill") in CALLS                        # detached agent's tree SIGKILLed on its host
    assert ("runner", "wa", "stop") not in CALLS                    # (no TERM-and-wait stop when kill works)
    reap = [c[1] for c in CALLS if c[0] == "sh" and SESS in c[1]]
    assert reap and "kill -9" in reap[0] and "pgrep -P" in reap[0]  # its session reaped there, whole tree, KILL
    assert p.killed and not p.terminated and not w.busy             # SIGKILL here, not terminate()
    assert w.status == "stopped"
    assert db.kv_get("last_deliberate_stop")
    assert "wa" in db.kv_get("owner_stopped")
    assert audits("agent_stop") and "wa (Alpha): hard kill" in audits("agent_stop")[-1]


def test_stop_agent_host_hang_or_error_still_stops_at_once():
    w = add("wh", "Hang", cls=HangW, proc=True)
    t0 = time.time()
    out = run(control.stop_agent(w, "owner", timeout=0.2))
    assert time.time() - t0 < 3 and out.endswith("stopped")
    assert w.proc.killed and w.status == "stopped"
    assert "host pending" in audits("agent_stop")[-1]
    w2 = add("wx", "Boom", cls=BoomW, proc=True)
    r = run(control.kill_agent(w2, "aetheris"))
    assert w2.proc.killed and w2.status == "stopped" and "host down" in audits("agent_stop_error")[-1]
    assert r["host"].startswith("error") and r["status"] == "stopped"


def test_stop_all_warns_over_bulk_limit_then_stops_with_confirm():
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN + 1)]
    r = run(control.stop_all(manager, False))
    assert not r["ok"] and r["stopped"] == [] and len(r["would_stop"]) == len(ws)
    assert "w0 (P0)" in r["would_stop"] and "Confirm" in r["text"]
    assert all(w.status == "idle" for w in ws) and not any(c[0] == "runner" for c in CALLS)
    r = run(control.stop_all(manager, True))
    assert r["ok"] and sorted(r["stopped"]) == sorted(w.id for w in ws) and r["would_stop"] == []
    assert r["text"] == f"Stopped {len(ws)} agents. The workstation: none running."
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
    assert run(control.stop_all(manager, True))["text"] == "Stopped 1 agent. The workstation: none running."


def _kill_report(units, killed, left=(), by_wid=None):
    import json
    return json.dumps({"units": units, "killed": killed, "left": list(left), "units_left": [],
                       "by_wid": by_wid or {}})


def test_stop_all_kills_scanned_agents_with_stale_records():
    """2026-12-25: after a reboot the records listed no live agent while the worker host ran ~30 agent processes:
    stop_all must kill by scan and say what it killed, not 'No agent was running'."""
    units = [f"aetheris-agent-w{i}a{i}-17981{i}.service" for i in range(4)]
    SCAN[("kill", "")] = _kill_report(units, list(range(1000, 1031)), by_wid={"w0a0": 28, "w1a1": 3})
    r = run(control.stop_all(manager, True))
    assert r["ok"] and r["text"] == "Stopped 31 processes in 4 agent units on the workstation; 0 left."
    assert any(c[:2] == ("scan", "kill") and "--only" not in c[3] for c in CALLS)   # unrestricted: every agent
    assert "scan: Stopped 31 processes" in audits("stop_all_agents")[-1]


def test_stop_all_reports_what_is_left_and_unreachable_hosts(monkeypatch):
    monkeypatch.setattr(procscan, "hosts", lambda: [("", "the workstation"), ("sb", "the standby")])
    SCAN[("kill", "")] = _kill_report(["aetheris-agent-wx1-1.service"], [11, 12], left=[12])

    async def hang(target, cmd, timeout):
        if target == "sb":
            await asyncio.sleep(30)
        return 0, SCAN.get(("kill", target), "")
    monkeypatch.setattr(procscan, "_run", hang)
    monkeypatch.setattr(config, "C", {**config.C, "workers": {**config.C["workers"], "scan_timeout_s": 0.3}})
    r = run(control.stop_all(manager, True))
    assert r["text"] == ("Stopped 2 processes in 1 agent unit on the workstation; 1 left. "
                         "The standby: couldn't check (timeout).")


def test_stop_all_preview_counts_scanned_agents():
    import json
    SCAN[("scan", "")] = "\n".join(json.dumps(x) for x in [
        {"kind": "proc", "pid": 5, "ppid": 1, "unit": "aetheris-agent-wq1-1.service", "wid": "wq1", "comm": "claude",
         "cmd": "claude"},
        {"kind": "proc", "pid": 6, "ppid": 5, "unit": "", "wid": "wq2", "comm": "cargo", "cmd": "cargo build"},
        {"kind": "unit", "unit": "aetheris-agent-wq3-1.service", "wid": "wq3", "active": "active"}])
    r = run(control.stop_all(manager, False))
    assert not r["ok"] and len(r["would_stop"]) == 3 and "Confirm" in r["text"]
    assert "wq1 (running on the workstation, not in my records)" in r["would_stop"]
    assert not any(c[:2] == ("scan", "kill") for c in CALLS)        # a preview kills nothing


def test_stop_all_marks_scanned_agents_with_dormant_records_stopped():
    add("wz9", "Zed", status="suspended")
    manager.workers.clear()                                            # the record exists, not loaded, not live
    SCAN[("kill", "")] = _kill_report(["aetheris-agent-wz9-1.service"], [7, 8], by_wid={"wz9": 2})
    r = run(control.stop_all(manager, True))
    assert "wz9" in r["stopped"]
    assert db.one("SELECT status FROM workers WHERE id='wz9'")["status"] == "stopped"


def test_stop_agent_also_kills_its_id_by_scan():
    w = add("wk1", "K", busy=True)
    SCAN[("kill", "")] = _kill_report(["aetheris-agent-wk1-5.service"], [21, 22, 23], by_wid={"wk1": 3})
    r = run(control.kill_agent(w, "owner"))
    assert r["scan"]["killed"] == [21, 22, 23] and r["host"] == "killed"
    kc = [c for c in CALLS if c[:2] == ("scan", "kill")]
    assert len(kc) == 1 and "--only wk1" in kc[0][3]                  # only this agent
    assert audits("agent_kill_scan")


def test_procscan_refuses_real_hosts_under_tests(monkeypatch):
    monkeypatch.setattr(procscan, "_run", procscan._REAL_RUN)
    r = run(procscan.kill_agents(""))
    assert "refused" in r["error"] and r["killed"] == []
    assert "refused" in run(procscan.kill_agents("", only_wids=["w03e1"]))["error"]


# ---------- records resync (workers.Manager.resync) and the archive store

def _scan_lines(*rows):
    import json
    return "\n".join(json.dumps(r) for r in rows)


def test_resync_adopts_kills_orphans_and_closes_dead_records(monkeypatch):
    from aetheris import workers
    add("wa1", "Alive", status="idle")                    # record + live unit -> re-attached
    add("wc1", "Stopped", status="stopped")                # owner-stopped record + live unit -> killed
    db.kv_set("owner_stopped", {"wc1": {"ts": 1, "by": "owner"}})
    add("wd1", "Shelved", status="idle")                   # archived project + live unit -> killed
    db.kv_set("project_state", {"shelved": {"state": "done", "ts": 1, "by": "owner"}})
    add("we1", "Ghost", status="running")                  # says running, nothing on the host -> exited
    add("wf1", "Busy", status="running", busy=True)        # a turn in flight here: left alone
    keep = manager.workers.pop("wf1")
    manager.workers.clear()
    manager.workers["wf1"] = keep
    SCAN[("scan", "")] = _scan_lines(
        {"kind": "unit", "unit": "aetheris-agent-wa1-1.service", "wid": "wa1", "active": "active"},
        {"kind": "proc", "pid": 50, "ppid": 1, "unit": "aetheris-agent-wb1-1.service", "wid": "wb1",
         "comm": "cargo", "cmd": "cargo build"},                              # no record at all -> killed
        {"kind": "unit", "unit": "aetheris-agent-wc1-1.service", "wid": "wc1", "active": "active"},
        {"kind": "unit", "unit": "aetheris-agent-wd1-1.service", "wid": "wd1", "active": "active"},
        {"kind": "unit", "unit": "aetheris-agent-wz1-1.service", "wid": "wz1", "active": "failed"})   # not live
    SCAN[("kill", "")] = _kill_report(["aetheris-agent-wx-1.service"], [50], by_wid={"wx": 1})
    attached = []

    async def fake_reattach(self):
        attached.append(self.id)
        self.set_status("idle")
        return True
    monkeypatch.setattr(workers.Worker, "reattach", fake_reattach)
    rep = run(manager.resync("startup"))
    assert rep["adopted"] == ["wa1"] and attached == ["wa1"]
    assert sorted(rep["killed"]) == ["wb1", "wc1", "wd1"]
    kills = sorted(c[3].split("--only ")[1].split()[0] for c in CALLS if c[:2] == ("scan", "kill"))
    assert kills == ["wb1", "wc1", "wd1"]                                     # each restricted to its own id
    assert rep["exited"] == ["we1"] and db.one("SELECT status FROM workers WHERE id='we1'")["status"] == "exited"
    assert db.one("SELECT status FROM workers WHERE id='wf1'")["status"] == "running"
    det = " | ".join(audits("orphan_unit_killed"))
    assert "wb1" in det and "no record" in det and "owner-stopped" in det and "archived" in det
    assert audits("resync_adopt") and audits("resync_exited") and audits("records_resync")
    # throttled: a periodic resync right after does nothing
    assert run(manager.resync("periodic")).get("skipped")


def test_resync_never_closes_records_of_an_unreachable_host(monkeypatch):
    add("we2", "Ghost", status="running")
    manager.workers.clear()
    SCAN[("scan", "")] = '{"error": "no python3 on the host"}'
    rep = run(manager.resync("startup"))
    assert rep["exited"] == [] and rep["errors"]
    assert db.one("SELECT status FROM workers WHERE id='we2'")["status"] == "running"


def test_reattach_detached_runs_the_startup_resync(monkeypatch):
    calls = []

    async def fake_resync(why="periodic", force=False):
        calls.append(why)
        return {"adopted": ["wq"], "killed": [], "exited": [], "errors": []}
    monkeypatch.setattr(manager, "resync", fake_resync)
    monkeypatch.setattr(manager, "_resync_at", 0, raising=False)
    assert run(manager.reattach_detached()) == ["wq"] and calls == ["startup"]


def test_archive_store_wins_over_project_state(tmp_path, monkeypatch):
    import json
    from datetime import datetime
    from aetheris import threads, workers
    monkeypatch.setattr(threads, "ARCHIVE", tmp_path)
    now = time.time()
    iso = lambda t: datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")   # noqa: E731
    for proj, t in (("ghost-kit", now - 100), ("usb-stick", now - 100), ("restored", now - 500), ("quiet", now),
                    ("rebooted", now - 500)):
        (tmp_path / f"{proj}-1.json").write_text(json.dumps({"meta": {"project": proj, "archived_at": iso(t)},
                                                             "workers": [], "messages": []}))
    db.kv_set("project_state", {
        "ghost-kit": {"state": "active", "ts": now - 1000, "by": "system"},      # older than the archive
        "usb-stick": {"state": "active", "ts": now - 10, "by": "rule"},          # newer, but not the owner's
        "restored": {"state": "active", "ts": now - 50, "by": "owner"},          # the owner restored it after
        "rebooted": {"state": "active", "ts": now - 50, "by": "brain"}})         # the brain restarted it after (owner's word)
    fixed = workers.reconcile_archived()
    ps = db.kv_get("project_state", {})
    assert sorted(fixed) == ["ghost-kit", "usb-stick"]
    assert ps["ghost-kit"]["state"] == ps["usb-stick"]["state"] == "done" and ps["ghost-kit"]["by"] == "archive"
    assert ps["restored"]["state"] == ps["rebooted"]["state"] == "active" and "quiet" not in ps            # no state: nothing invented
    assert len(audits("project_reconcile")) == 2
    assert workers.reconcile_archived() == []


def test_attach_argv_carries_the_agent_limits(monkeypatch, tmp_path):
    import json
    from aetheris import workers
    monkeypatch.setattr(config, "C", {**config.C, "workers": {**config.C["workers"],
                                                              "limits": {"memory_max": "9G", "tasks_max": 77}}})
    w = add("wl1", "Lim")
    w.cwd = str(tmp_path / "Lim")                    # the local path creates the repo dir: never in the real home
    from aetheris import worker_sdk
    spec = worker_sdk.spec_for(w, "m", "sys", w.mcp_cfg_path(), None, False, False)
    env = w._env()
    argv, cwd = w._attach_argv(env, sdk=spec)
    assert json.loads(env["AETHERIS_AGENT_LIMITS"]) == {"memory_max": "9G", "tasks_max": 77}
    assert "--sdk" in argv and "-p" not in argv
    monkeypatch.setattr(workers.Worker, "wh", lambda self: ("ws", "/r"))
    monkeypatch.setattr(workers.Worker, "_mcp_cfg_dict", lambda self: {})
    argv, _ = w._attach_argv(w._env(), sdk=spec)
    assert "AETHERIS_AGENT_LIMITS='{\"memory_max\":\"9G\",\"tasks_max\":77}'" in argv[-1]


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


def test_thread_control_stop_uses_kill_agent(monkeypatch):
    w = add("wa", "TestProject", busy=True, proc=True)
    called = []
    real = control.kill_agent

    async def spy(w_, by="owner", wait=8):
        called.append((w_.id, by))
        return await real(w_, by, wait)
    monkeypatch.setattr(control, "kill_agent", spy)

    async def go(c):
        r = await c.post("/app/v1/threads/project%3Atestproject/control", json={"action": "stop"}, headers=H)
        d = await r.json()
        assert r.status == 200 and d["status"] == "stopped" and d["worker"] == "wa" and d["host"] == "killed"
    with_client(go)
    assert called == [("wa", "owner")] and w.status == "stopped" and ("runner", "wa", "kill") in CALLS


# ---------- the app's square Stop: a HARD kill of one agent, resumed by the owner's next message ----------

def _sess(w, sid):
    db.ex("UPDATE workers SET session_id=? WHERE id=?", sid, w.id)
    w.session_id = sid


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_kill_agent_sigkills_the_real_local_process_tree():
    """Our own process and every process under it die by SIGKILL (a TERM-ignoring child included), not by
    terminate() or an SDK interrupt that keeps the process."""
    from aetheris import safe_kill
    w = add("wt", "Tree", busy=True)

    async def go():
        w.proc = await asyncio.create_subprocess_exec(
            "bash", "-c", "trap '' TERM; (trap '' TERM; sleep 300; true) & sleep 300 & wait",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        for _ in range(100):
            pids = safe_kill.tree(w.proc.pid)
            if len(pids) >= 4:
                break
            await asyncio.sleep(0.05)
        assert len(pids) >= 4, pids                    # bash, the subshell, its sleep, the other sleep
        r = await control.kill_agent(w, "owner")
        assert w.status == "stopped" and not w.busy and r["status"] == "stopped"
        assert set(pids) <= set(r["local_killed"])
        assert await asyncio.wait_for(w.proc.wait(), 5) == -9          # SIGKILL, not SIGTERM
        for _ in range(100):
            if not any(_alive(p) for p in pids):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError(f"still alive: {pids}")
    run(go())


def test_app_square_stop_and_interrupt_kill_only_that_agent():
    a = add("wa", "TestProject", busy=True, proc=True)
    b = add("wb", "Other", busy=True, proc=True)
    _sess(b, "feedbeef-0000-1111-2222-333344445555")
    c = add("wc", "TestProject", proc=True)
    _sess(c, "c0ffee00-0000-1111-2222-333344445555")
    P = "/app/v1/threads/project%3Atestproject/control"

    async def go(cl):
        t0 = time.time()
        r = await cl.post(P, json={"action": "interrupt"}, headers=H)     # the square button (older builds)
        d = await r.json()
        assert time.time() - t0 < 10
        assert r.status == 200 and d["ok"] and d["worker"] == "wa" and d["status"] == "stopped"
        assert d["action"] == "interrupt" and d["host"] == "killed" and "resumes" in d["text"]
        r = await cl.post(P, json={"action": "stop", "worker_id": "wb"}, headers=H)   # another project's agent
        assert r.status == 404
        r = await cl.post(P, json={"action": "stop", "worker_id": "wc"}, headers=H)
        assert r.status == 200 and (await r.json())["worker"] == "wc"
        # pressing it again on an already stopped agent is harmless (never a 409 "not running")
        assert (await cl.post(P, json={"action": "interrupt", "worker_id": "wa"}, headers=H)).status == 200
    with_client(go)
    assert a.proc.killed and not a.proc.terminated and a.status == "stopped" and not a.busy
    assert c.proc.killed and c.status == "stopped"
    assert ("runner", "wa", "kill") in CALLS and ("runner", "wc", "kill") in CALLS
    # the other agent is untouched: process, status, busy, no host command for it
    assert not b.proc.killed and not b.proc.terminated and b.busy and b.status == "idle"
    assert not any(x[:2] == ("runner", "wb") for x in CALLS)
    assert not any(x[0] == "sh" and "feedbeef" in x[1] for x in CALLS)
    assert "wb" not in (db.kv_get("owner_stopped") or {})
    assert any("control:interrupt" == r["action"] for r in db.q("SELECT action FROM audit WHERE actor='app'"))


class StartW(FW):
    """ensure_running's real detached Agent SDK start, with nothing spawned: records the session spec it would run
    and gives a pipe (the attach process gives the runner's header)."""
    async def reattach(self):
        return False

    async def _write_mcp_cfg(self):
        return None

    def _attach_argv(self, env, attach_only=False, sdk=None):
        real = self.cwd
        self.cwd = f"/tmp/aetheris-startw-{self.id}"   # the local path creates the repo dir: never in the real home
        try:
            argv, cwd = Worker._attach_argv(self, env, attach_only, sdk)
        finally:
            self.cwd = real
        CALLS.append(("start", self.id, sdk, argv))
        return argv, cwd

    async def _spawn(self, argv, cwd, env):
        from aetheris import workers
        import _sdkstart
        workers.assert_no_cli(argv)
        self.proc = _sdkstart.AttachProc(on_write=lambda b_: CALLS.append(("stdin", b_)))


def test_next_owner_message_resumes_the_same_session(monkeypatch):
    from aetheris import app_api
    w = add("wa", "TestProject", cls=StartW, busy=True, proc=True)
    run(control.kill_agent(w, "owner"))
    assert w.status == "stopped"
    # found again for the owner's message (app thread, Discord thread), even after a restart dropped it from memory
    assert app_api.project_worker("TestProject") is w
    manager.workers.clear()
    w2 = app_api.project_worker("TestProject")
    assert w2 is not None and w2.id == "wa" and w2.session_id == SESS
    w2.__class__ = StartW
    db.ex("UPDATE workers SET thread_id=42 WHERE id='wa'")
    assert manager.by_thread(42) is w2                          # a Discord thread message finds it too
    assert run(app_api.to_project(FakeBot(), "TestProject", "carry on", "agent")) == "sent"
    start = [x for x in CALLS if x[0] == "start"]
    assert start and start[-1][1] == "wa"
    spec = start[-1][2]
    assert spec["resume"] == SESS and "session_id" not in spec   # the SAME session, resumed (Agent SDK)
    assert "--sdk" in start[-1][3]
    assert w2.status == "running" and w2.busy
    assert "wa" not in (db.kv_get("owner_stopped") or {})       # the hold of the stop ends with that message
    assert any(x[0] == "stdin" and b"carry on" in x[1] for x in CALLS)


def test_stopped_agent_is_not_restarted_or_asked_about_by_the_loop():
    from aetheris import proactive
    w = add("wa", "TestProject", busy=True, proc=True)
    run(control.kill_agent(w, "owner"))
    db.ex("UPDATE workers SET last_result='working on it, next step: tests' WHERE id='wa'")
    proactive.mark_project("TestProject", "active", "", by="brain")
    CALLS.clear()

    async def pc():
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": set()}

    async def ph(h):
        return True

    async def pv():
        return []
    a = run(proactive.audit(manager, act=True, probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv))
    assert w.status == "stopped" and not w.busy and not w.proc_alive()
    assert not any(x[0] in ("start", "runner") for x in CALLS)
    assert not db.q("SELECT id FROM questions WHERE worker_id='wa'")
    assert any("stopped by the owner" in x for x in a.info), a.info


# ---------- reap_cmd: the session's whole process tree on a host ----------

REAP_SID = "0123abcd-dead-beef-0000-1111" + "%08x" % (os.getpid() & 0xffffffff)


def _fake_claude(tmp_path, script, sid, env=None):
    """A process named exactly `claude` (comm) with the session id in its argv, running a bash script."""
    import subprocess
    fake = tmp_path / "claude"
    if not fake.exists():
        os.symlink("/usr/bin/bash", fake)
    return subprocess.Popen([str(fake), "-c", script, sid], env=env)


def _pids_under(pid, want, timeout=5):
    from aetheris import safe_kill
    t0 = time.time()
    while time.time() - t0 < timeout:
        pids = safe_kill.tree(pid)
        if len(pids) >= want:
            return pids
        time.sleep(0.05)
    raise AssertionError(f"tree of {pid} never reached {want}: {safe_kill.tree(pid)}")


def _all_dead(pids, timeout=8):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not any(_alive(p) for p in pids):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("hard", [True, False])
def test_reap_cmd_kills_the_whole_tree_and_escaped_processes(tmp_path, hard):
    """The verifier's case: reaping a session left its tool shells and the browser it launched running
    (re-parented to init). Now the whole tree goes (collected before the kill; TERM-ignoring children too), plus
    a daemonized process that only carries the agent's AETHERIS_WORKER_ID; nothing of another session, and
    never the caller."""
    import subprocess
    from aetheris.workers import reap_cmd
    wid = "wreap" + "%x" % os.getpid()
    tree_ = "trap '' TERM; (trap '' TERM; sleep 300; true) & sleep 300 & wait"
    victim = _fake_claude(tmp_path, tree_, REAP_SID)
    other = _fake_claude(tmp_path, "sleep 300; true", "ffffffff-0000-1111-2222-333344445555")
    escaped = subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 300; true"], start_new_session=True,
                               env={**os.environ, "AETHERIS_WORKER_ID": wid})   # a daemonized "browser"
    try:
        pids = _pids_under(victim.pid, 4)
        esc = _pids_under(escaped.pid, 2)
        assert reap_cmd("x;") == "true" and "AETHERIS_WORKER_ID" not in reap_cmd(REAP_SID)
        t0 = time.time()
        r = subprocess.run(["bash", "-c", reap_cmd(REAP_SID, hard=hard, wid=wid)], timeout=30,
                           capture_output=True, text=True)
        assert r.returncode == 0
        assert _all_dead(pids + esc), [p for p in pids + esc if _alive(p)]
        assert victim.wait(5) == -9 if hard else victim.wait(5) is not None
        if hard:
            assert time.time() - t0 < 4 and "aetheris-reap -9" in r.stderr
        assert other.poll() is None                     # another session: untouched
    finally:
        for p in (victim, other, escaped):
            try:
                p.kill()
                p.wait(2)
            except Exception:
                pass


# ---------- a Stop/hold pressed while an agent is being started ----------

def test_hold_pressed_during_the_capacity_wait_blocks_the_start(monkeypatch):
    w = add("wa", "TestProject", cls=StartW, status="suspended")
    released = []

    async def wait(w_):
        w_._capacity_reserved = True
        hold.set_hold("owner", "Stop pressed", until_owner=True)    # pressed while it waits for a wave slot
    monkeypatch.setattr(manager, "capacity_wait", wait)
    real_release = manager.release
    monkeypatch.setattr(manager, "release", lambda w_: (released.append(w_.id), real_release(w_)))
    with pytest.raises(hold.Held):
        run(w.ensure_running())
    assert not [x for x in CALLS if x[0] == "start"] and released == ["wa"]
    with hold.owner_override():                                      # the owner's own message still passes
        run(w.ensure_running())
    assert [x for x in CALLS if x[0] == "start"]


def test_hard_stop_while_a_send_is_starting_wins(monkeypatch):
    w = add("wa", "TestProject", cls=StartW, status="suspended")

    async def wait(w_):
        pass
    monkeypatch.setattr(manager, "capacity_wait", wait)
    real_start = StartW._start

    async def start_and_get_stopped(self):
        await real_start(self)
        self.kill_now("owner")          # the owner's Stop lands right as the process came up
        self.proc = FakeProc()          # (a process the start brought up after the kill)
        self.set_status("idle")
    monkeypatch.setattr(StartW, "_start", start_and_get_stopped)
    with pytest.raises(hold.Held):
        run(w.send("go"))
    assert w.proc.killed and w.status == "stopped" and not w.busy
    assert not any(x[0] == "stdin" for x in CALLS)                  # nothing was sent to it


def test_hold_set_mid_tick_skips_every_act_phase():
    from aetheris import proactive
    w = add("wa", "TestProject", cls=StartW, status="exited")       # the loop would resume an exited agent
    db.ex("UPDATE workers SET last_result='half way' WHERE id='wa'")
    proactive.mark_project("TestProject", "active", "", by="brain")

    async def pc():
        hold.set_hold("owner", "Stop pressed", until_owner=True)    # pressed just after the tick began
        return {"ok": True, "load": 1, "cpus": 8, "top": "", "sessions": set()}

    async def ph(h):
        return True

    async def pv():
        return []
    a = run(proactive.audit(manager, act=True, probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv))
    assert not [x for x in CALLS if x[0] in ("start", "stdin")] and w.status == "exited"
    assert not db.q("SELECT id FROM questions WHERE worker_id='wa'") and not a.actions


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
    assert _call(action="stop_all", text="confirm") == f"Stopped {len(ws)} agents. The workstation: none running."
    assert all(w.status == "stopped" for w in ws)
    w = add("solo", "Solo", busy=True)
    assert _call(action="stop", worker_id="solo") == "solo (Solo) stopped" and w.status == "stopped"
    assert _call(action="stop", worker_id="nope") == "ERROR: no such worker"


def test_brain_stop_all_without_confirm_only_previews():
    ws = [add(f"w{i}", f"P{i}", busy=True) for i in range(control.BULK_WARN)]
    _call(action="stop_all")
    assert all(w.status == "idle" for w in ws)
