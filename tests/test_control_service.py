"""Offline: the control service (aetheris.control_service), a tiny process of its own that keeps "Stop Aetheris",
"Stop all agents" and a watchdog working while the brain's event loop is starved. Fakes for the brain's HTTP,
systemctl, ssh, /proc and procscan; the DB is the test database (the same tables the brain uses)."""
import asyncio
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import config, control_service as cs, db, hold  # noqa: E402
from aetheris import sd_notify  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0


class FakeControl(cs.Control):
    """brain: "ok" (answers, turn ends) | "busy" (answers, turn keeps running) | "dead" (answers nothing)."""

    def __init__(self, brain="ok", tmp=None):
        super().__init__()
        self.app_token = "app-secret"
        self.clock = Clock()
        self.brain_mode = brain
        self.calls: list[tuple] = []
        self.runs: list[list[str]] = []
        self.killed: list[int] = []
        self.unit_state = {"pid": 4242, "state": "active"}
        self.procs: dict[int, dict] = {}      # pid -> {ppid, cwd, cmd}
        self.ssh_out = ""
        self.sweep: list[dict] = []
        self.sweep_delay = 0.0
        self.age_s = 3600.0
        self.cpu = None
        if tmp is not None:
            self.proc = tmp   # unused by the fakes below, but must exist

    def now(self):
        return self.clock.t

    async def sleep(self, s):
        self.clock.t += s
        await asyncio.sleep(0)

    async def http(self, method, path, body=None, timeout=3.0, auth="app"):
        self.calls.append((method, path, body))
        if self.brain_mode == "dead":
            self.clock.t += timeout
            return None, None
        if path == "/health":
            return 200, {"ok": True}
        if path.endswith("/control/hold") and body["action"] == "stop":
            return 200, {"ok": True, "hold": hold.state(), "killed": True, "tools": 2, "dropped": 1}
        if path.endswith("/control/hold"):
            return 200, {"ok": True, "hold": {"active": False}}
        if path.endswith("/control"):
            return 200, {"main": {"busy": self.brain_mode == "busy"}}
        if path.endswith("/control/stop-agents"):
            return 200, {"ok": True, "stopped": ["w1"], "text": "Stopped 1 agent."}
        if path == "/control_notice":
            return 200, {"ok": True}
        return 404, {}

    async def run(self, argv, timeout=10.0):
        self.runs.append(argv)
        if argv[:3] == ["systemctl", "--user", "show"]:
            return 0, f"MainPID={self.unit_state['pid']}\nActiveState={self.unit_state['state']}\n"
        if argv[0] == "ssh":
            return 0, self.ssh_out
        return 0, ""

    def kill(self, pid):
        self.killed.append(pid)
        return True

    def _ppids(self):
        return {p: v["ppid"] for p, v in self.procs.items()}

    def _cmd(self, pid):
        return self.procs.get(pid, {}).get("cmd", "")

    def _cwd(self, pid):
        return self.procs.get(pid, {}).get("cwd", "")

    def cpu_percent(self, pid):
        return self.cpu

    def age(self, pid):
        return self.age_s

    async def kill_everywhere(self):
        if self.sweep_delay:
            await asyncio.sleep(self.sweep_delay)
        self.swept = True
        return self.sweep

    async def scan_everywhere(self):
        # before the sweep: what runs; after it: what the sweep left
        return self.scan_after if getattr(self, "swept", False) else self.scan_before

    scan_before: list = []
    scan_after: list = []


def run(coro):
    return asyncio.run(coro)


def setup_function(_f):
    db.ex("DELETE FROM kv WHERE k=?", hold.KV)
    db.ex("DELETE FROM audit")
    db.ex("DELETE FROM workers")


def audits(action):
    return [r["detail"] for r in db.q("SELECT detail FROM audit WHERE action=? ORDER BY id", action)]


def tree(ctl):
    """The brain (4242) with a sub-brain CLI (5000, its tool 5001), an ssh link to the subscription host (5100) and
    a local agent (6000, in its project) that must never be touched."""
    sb = str(ctl.sub_brain_dir)
    ctl.procs = {
        4242: {"ppid": 1, "cwd": "/home/user/aetheris", "cmd": "/home/user/aetheris/.venv/bin/python /home/user/aetheris/.venv/bin/aetheris"},
        5000: {"ppid": 4242, "cwd": sb, "cmd": "/x/claude_agent_sdk/_bundled/claude --output-format stream-json"},
        5001: {"ppid": 5000, "cwd": "/tmp", "cmd": "bash -c sleep 100"},
        5100: {"ppid": 4242, "cwd": "/home/user", "cmd": "ssh -o BatchMode=yes host mkdir -p ~/.cache/aetheris-sub-brain && exec claude"},
        6000: {"ppid": 4242, "cwd": "/home/user/Projects/app", "cmd": "/home/user/.local/bin/claude --input-format stream-json"},
    }


# ---------------------------------------------------------------- Stop Aetheris
def test_stop_brain_path_when_the_brain_answers_and_its_turn_ends():
    ctl = FakeControl("ok")
    r = run(ctl.stop_aetheris("pressed"))
    assert r["ok"] and r["path"] == "brain" and r["killed"] == [] and not r["restarted"]
    assert r["text"].startswith("Stopped.") and "2 tool calls aborted" in r["text"] and "1 queued message dropped" in r["text"]
    assert not ctl.killed and not any("kill" in a for a in ctl.runs)
    assert audits("control_stop") and "path=brain" in audits("control_stop")[0]


def test_stop_forced_when_the_turn_still_runs_5s_later_kills_only_the_sub_brain():
    ctl = FakeControl("busy")
    tree(ctl)
    t0 = ctl.clock.t
    r = run(ctl.stop_aetheris())
    assert r["path"] == "forced" and r["ok"]
    assert ctl.clock.t - t0 >= cs.BUSY_GRACE
    assert sorted(ctl.killed) == [5000, 5001, 5100]          # the agent (6000) and the brain itself stay
    assert not r["restarted"]                                  # the brain answers: no restart
    assert not any(a[:3] == ["systemctl", "--user", "kill"] for a in ctl.runs)
    assert "still running 5 s later" in r["text"] and "Killed 3 orchestrator" in r["text"]
    assert "path=forced" in audits("control_stop")[0]


def test_stop_forced_when_the_brain_is_dead_sets_hold_and_restarts_hard():
    ctl = FakeControl("dead")
    tree(ctl)
    ctl.sub_host = "subhost"
    ctl.ssh_out = "777\n778\n"
    r = run(ctl.stop_aetheris("frozen"))
    assert r["path"] == "forced" and r["ok"] and r["restarted"]
    assert "subhost:777" in r["killed"] and "5000" in r["killed"]
    # the hold, in the exact shape aetheris.hold writes (the restarted brain honours it)
    f = db.kv_get(hold.KV)
    assert f["active"] and f["until_owner"] and f["reason"] == "frozen"
    assert hold.state()["active"] and hold.brain_stopped()
    assert r["hold"]["active"] and r["hold"]["source"] == "flag"
    kills = [a for a in ctl.runs if a[:3] == ["systemctl", "--user", "kill"]]
    starts = [a for a in ctl.runs if a[:3] == ["systemctl", "--user", "start"]]
    assert kills == [["systemctl", "--user", "kill", "-s", "KILL", "aetheris"]] and len(starts) == 1
    assert ctl.runs.index(kills[0]) < ctl.runs.index(starts[0])
    assert "didn't answer" in r["text"] and "restarted hard" in r["text"]
    assert audits("brain_restart_hard") and audits("hold_on")
    # health was probed 3 times (unresponsive = all 3 failed)
    assert sum(1 for c in ctl.calls if c[1] == "/health") == 3


def test_remote_kill_script_only_targets_the_sub_brain_dir():
    ctl = FakeControl("dead")
    ctl.sub_host = "subhost"
    run(ctl.kill_remote_sub_brain())
    ssh = [a for a in ctl.runs if a[0] == "ssh"][0]
    assert ssh[-2] == "subhost" and ".cache/aetheris-sub-brain" in ssh[-1] and "kill -9" in ssh[-1]
    assert "BatchMode=yes" in ssh


def test_restart_is_not_repeated_within_the_cooldown():
    ctl = FakeControl("dead")
    run(ctl.restart_brain("one"))
    run(ctl.restart_brain("two"))
    assert len([a for a in ctl.runs if a[:3] == ["systemctl", "--user", "start"]]) == 1


def test_resume_falls_back_to_the_db():
    ctl = FakeControl("dead")
    hold.set_hold("owner", "x", until_owner=True)
    r = run(ctl.resume())
    assert r["ok"] and r["path"] == "forced" and not hold.state()["active"]


# ---------------------------------------------------------------- Stop all agents
def _workers(*rows):
    for wid, status in rows:
        db.ex("INSERT INTO workers(id, project, status, created) VALUES(?,?,?,?)", wid, "p-" + wid, status, 1.0)


def test_stop_agents_warns_before_a_bulk_stop():
    _workers(("w1", "running"), ("w2", "running"), ("w3", "idle"))
    ctl = FakeControl("dead")
    st, r = run(ctl.stop_agents(False))
    assert st == 409 and len(r["would_stop"]) == 3 and not ctl.calls


def _procs(host, **wids):
    return {"label": host, "procs": [{"pid": i, "wid": w} for w, n in wids.items() for i in range(n)],
            "units": [{"unit": f"aetheris-agent-{w}-1"} for w in wids]}


def test_stop_agents_without_the_brain_measures_by_scan_and_marks_only_running_records():
    _workers(("w1", "running"), ("w2", "idle"), ("w8", "suspended"), ("w9", "stopped"))
    ctl = FakeControl("dead")
    ctl.scan_before = [_procs("main", w1=3, w2=2, wx=4), _procs("spare")]
    ctl.scan_after = [_procs("main"), _procs("spare")]
    st, r = run(ctl.stop_agents(True))
    assert st == 200 and r["ok"] and r["path"] == "sweep"
    h = r["hosts"][0]
    assert (h["host"], h["before"], h["killed"], h["left"], h["units"]) == ("main", 9, 9, 0, 3)
    assert "main: stopped 3 agents (9 processes in 3 units); 0 left." in r["text"]
    assert "spare: nothing was running." in r["text"] and "didn't answer" in r["text"]
    st_ = {x["id"]: x["status"] for x in db.q("SELECT id, status FROM workers")}
    assert st_ == {"w1": "stopped", "w2": "stopped", "w8": "suspended", "w9": "stopped"}   # an old record untouched
    assert sorted(r["stopped"]) == ["w1", "w2", "wx"] and audits("control_stop_agents")


def test_stop_agents_reports_what_is_left_honestly():
    _workers(("w1", "running"))
    ctl = FakeControl("ok")
    ctl.scan_before = [_procs("main", w1=2)]
    ctl.scan_after = [_procs("main", w1=1)]
    st, r = run(ctl.stop_agents(True))
    assert r["path"] == "brain+sweep" and not r["ok"]
    assert "1 process LEFT." in r["text"] and r["hosts"][0]["killed"] == 1


def test_stop_agents_slow_sweep_finishes_in_the_background():
    ctl = FakeControl("dead")
    ctl.sweep_delay = 0.2
    old = cs.SWEEP_TIMEOUT
    cs.SWEEP_TIMEOUT = 0.01
    try:
        async def go():
            st, r = await ctl.stop_agents(True)
            await asyncio.sleep(0.4)
            return r
        r = run(go())
    finally:
        cs.SWEEP_TIMEOUT = old
    assert r["pending"] and "still finishing" in r["text"]
    assert audits("control_stop_agents_sweep")


# ---------------------------------------------------------------- watchdog
def test_watchdog_restarts_after_4_failures_and_posts_a_notice_later():
    ctl = FakeControl("dead")
    got = [run(ctl.watch_once()) for _ in range(4)]
    assert got == ["fail", "fail", "fail", "restart"]
    assert audits("brain_restart_hard") and ctl.notices
    ctl.brain_mode = "ok"
    ctl.unit_state["pid"] = 4343
    assert run(ctl.watch_once()) == "ok"
    assert not ctl.notices and any(c[1] == "/control_notice" for c in ctl.calls)


def test_watchdog_restarts_sooner_when_the_brain_spins_the_cpu():
    ctl = FakeControl("dead")
    ctl.cpu = 99.0
    assert [run(ctl.watch_once()) for _ in range(2)] == ["fail", "restart"]


def test_watchdog_backs_off_in_a_restart_loop_then_only_reports():
    """live 12-26: a startup stall at 100% CPU got the brain SIGKILLed at 01:10, 01:13 and 01:16. Each watchdog
    restart in the window doubles the warmup and the failures needed; after watchdog_loop_max it only reports."""
    ctl = FakeControl("dead")
    ctl.cpu = 99.0
    ctl.age_s = 200   # past the 120 s warmup, inside the doubled one
    assert [run(ctl.watch_once()) for _ in range(2)] == ["fail", "restart"]
    ctl.unit_state["pid"] = 5000
    assert run(ctl.watch_once()) == "warmup"          # 200 s < 2 x 120 s after one restart
    ctl.age_s = 3000
    assert [run(ctl.watch_once()) for _ in range(4)] == ["fail", "fail", "fail", "restart"]   # needs 4 hot fails now
    ctl.unit_state["pid"] = 5001
    assert [run(ctl.watch_once()) for _ in range(8)][-1] == "restart"
    ctl.unit_state["pid"] = 5002
    got = [run(ctl.watch_once()) for _ in range(20)]
    assert "restart" not in got and "suppressed" in got
    assert audits("brain_restart_suppressed") and any("left it running" in n["text"] for n in ctl.notices)
    kills = [a for a in ctl.runs if a[:3] == ["systemctl", "--user", "kill"]]
    assert len(kills) <= 3   # restart_brain has its own min gap too
    ctl.clock.t += 3600                                # the window passes: back to normal
    ctl.unit_state["pid"] = 5003
    assert [run(ctl.watch_once()) for _ in range(2)] == ["fail", "restart"]


def test_watchdog_leaves_a_young_or_stopped_brain_alone():
    ctl = FakeControl("dead")
    ctl.age_s = 10
    assert {run(ctl.watch_once()) for _ in range(6)} == {"warmup"}
    ctl.unit_state = {"pid": 0, "state": "inactive"}
    assert run(ctl.watch_once()) == "inactive"
    assert not any(a[:3] == ["systemctl", "--user", "kill"] for a in ctl.runs)


def test_proc_tree_and_cpu_from_a_fake_proc(tmp_path):
    def mk(pid, ppid, utime=0, start=0):
        d = tmp_path / str(pid)
        d.mkdir()
        rest = ["S", str(ppid)] + ["0"] * 9 + [str(utime), "0"] + ["0"] * 6 + [str(start)]
        (d / "stat").write_text(f"{pid} (a b) " + " ".join(rest) + "\n")
    mk(1, 0)
    mk(10, 1, utime=100, start=100)
    mk(11, 10)
    mk(12, 11)
    (tmp_path / "uptime").write_text("1000.0 0\n")
    ctl = cs.Control()
    ctl.proc = tmp_path
    assert sorted(ctl.descendants(10)) == [11, 12]
    hz = os.sysconf("SC_CLK_TCK")
    assert abs(ctl.age(10) - (1000 - 100 / hz)) < 0.01
    t = [0.0]
    ctl.now = lambda: t[0]
    assert ctl.cpu_percent(10) is None
    (tmp_path / "10" / "stat").write_text("10 (a b) S 1 " + " ".join(["0"] * 9) + f" {100 + hz} 0 " + " ".join(["0"] * 7) + "\n")
    t[0] = 1.0
    assert abs(ctl.cpu_percent(10) - 100.0) < 0.01


# ---------------------------------------------------------------- HTTP
def test_http_routes_auth_and_shapes():
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        ctl = FakeControl("ok")
        client = TestClient(TestServer(cs.make_app(ctl)))
        await client.start_server()
        try:
            r = await client.post("/app/v1/control/hold", json={"action": "stop"})
            assert r.status == 401
            h = {"Authorization": "Bearer app-secret"}
            r = await client.post("/app/v1/control/hold", json={"action": "nope"}, headers=h)
            assert r.status == 422
            r = await client.post("/app/v1/control/hold", json={"action": "stop"}, headers=h)
            d = await r.json()
            assert r.status == 200 and d["path"] == "brain" and d["text"]
            r = await client.get("/app/v1/control/health", headers=h)
            d = await r.json()
            assert d["ok"] and d["service"] == "control" and "fails" in d["brain"]
            ctl.app_token = ""
            r = await client.get("/app/v1/control/health", headers=h)
            assert r.status == 404
        finally:
            await client.close()
    run(go())


# ---------------------------------------------------------------- Dec 26: Stop said it failed when it hadn't
def test_hold_write_slower_than_the_budget_is_read_back_not_reported_failed(monkeypatch):
    """The brain held SQLite's write lock: the hold write outlived the timeout but landed. The answer must say
    what is in the DB ("Hold set."), not "Couldn't set the hold"."""
    import time as _t
    monkeypatch.setattr(cs, "HOLD_DB_BUDGET", 0.2)
    ctl = FakeControl("dead")
    real = ctl._set_hold_sync

    def slow(by, reason):
        r = real(by, reason)
        _t.sleep(0.5)          # landed, but the call returns late (lock wait, slow disk)
        return r
    ctl._set_hold_sync = slow
    r = run(ctl.stop_aetheris("frozen"))
    assert r["hold"] and r["hold"]["active"]
    assert "Hold set." in r["text"] and "Couldn't set" not in r["text"]


def test_hold_write_still_queued_says_so(monkeypatch):
    import time as _t
    monkeypatch.setattr(cs, "HOLD_DB_BUDGET", 0.2)
    ctl = FakeControl("dead")
    real = ctl._set_hold_sync
    ctl._set_hold_sync = lambda by, reason: (_t.sleep(0.6), real(by, reason))[1]
    r = run(ctl.stop_aetheris("frozen"))
    assert r["hold"] is None and "still queued" in r["text"]


def test_stop_right_after_a_watchdog_restart_says_so_honestly():
    ctl = FakeControl("dead")
    ctl.last_restart = ctl.clock.t - 5
    r = run(ctl.stop_aetheris())
    assert r["restarted"] and "already restarted" in r["text"] and "restarted hard" not in r["text"]


def test_control_state_falls_back_to_the_db_when_the_brain_is_wedged():
    """GET control (what makes the app show its Stop buttons) answers while the brain doesn't."""
    hold.set_hold("owner", "pressed", until_owner=True)
    db.ex("INSERT INTO workers(id, project, status, created) VALUES('w1','p','running',1)")
    ctl = FakeControl("dead")
    d = run(ctl.control_state())
    assert d["brain_unreachable"] and d["hold"]["active"] and d["hold"]["reason"] == "pressed"
    assert d["agents"]["live"] == 1 and d["main"]["busy"] is False
    d = run(FakeControl("ok").control_state())
    assert d.get("control_service") and not d.get("brain_unreachable")


def test_http_get_control_route():
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        client = TestClient(TestServer(cs.make_app(FakeControl("dead"))))
        await client.start_server()
        try:
            r = await client.get("/app/v1/control")
            assert r.status == 401
            r = await client.get("/app/v1/control", headers={"Authorization": "Bearer app-secret"})
            d = await r.json()
            assert r.status == 200 and d["brain_unreachable"] and "hold" in d
        finally:
            await client.close()
    run(go())


def test_cli_out_of_band_stop_and_stop_agents():
    rc, r = run(cs.cli(["stop"], FakeControl("dead")))
    assert rc == 0 and r["path"] == "forced" and hold.brain_stopped()
    ctl = FakeControl("dead")
    ctl.scan_before = [{"label": "ws", "procs": [{"wid": "w1"}, {"wid": "w2"}, {"wid": "w3"}], "units": []}]
    ctl.scan_after = [{"label": "ws", "procs": [], "units": []}]
    rc, r = run(cs.cli(["stop-agents"], ctl))
    assert rc == 1 and "--yes" in r["text"]
    rc, r = run(cs.cli(["stop-agents", "--yes"], ctl))
    assert rc == 0 and r["ok"] and "0 left" in r["text"]
    rc, r = run(cs.cli(["status"], FakeControl("dead")))
    assert rc == 0 and "NOT answering" in r["text"] and "hold on" in r["text"]
    rc, r = run(cs.cli(["bogus"], FakeControl("ok")))
    assert rc == 2 and "usage" in r["text"]


def test_brain_url_uses_loopback_for_wildcard_hosts(monkeypatch):
    monkeypatch.setattr(config, "API_HOST", "0.0.0.0")
    assert cs.brain_url() == f"http://127.0.0.1:{config.API_PORT}"
    monkeypatch.setattr(config, "API_HOST", "192.0.2.5")
    assert cs.brain_url().startswith("http://192.0.2.5:")


# ---------------------------------------------------------------- sd_notify (the brain's systemd watchdog)
def test_sd_notify_watchdog_interval_and_datagram(tmp_path):
    import socket
    assert sd_notify.watchdog_seconds({}) is None
    env = {"WATCHDOG_USEC": "90000000", "NOTIFY_SOCKET": "/x"}
    assert sd_notify.watchdog_seconds(env) == 90.0
    assert sd_notify.watchdog_seconds({**env, "WATCHDOG_PID": "1"}, pid=2) is None
    assert sd_notify.watchdog_seconds({**env, "WATCHDOG_PID": "2"}, pid=2) == 90.0
    path = str(tmp_path / "notify.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(path)
    try:
        assert sd_notify.notify("WATCHDOG=1", {"NOTIFY_SOCKET": path})
        assert srv.recv(64) == b"WATCHDOG=1"
    finally:
        srv.close()
    assert not sd_notify.notify("WATCHDOG=1", {})


def test_sd_notify_pings_from_the_event_loop(monkeypatch):
    sent = []
    monkeypatch.setattr(sd_notify, "notify", lambda m, env=None: sent.append(m) or True)
    monkeypatch.setenv("WATCHDOG_USEC", "3000000")
    monkeypatch.setenv("NOTIFY_SOCKET", "/x")
    monkeypatch.delenv("WATCHDOG_PID", raising=False)
    monkeypatch.setattr(sd_notify, "_task", None)

    async def go():
        t = sd_notify.start()
        assert t is not None and sd_notify.start() is t
        await asyncio.sleep(1.2)
        t.cancel()
    run(go())
    assert len(sent) >= 2 and set(sent) == {"WATCHDOG=1"}


def test_sd_notify_off_without_systemd(monkeypatch):
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    monkeypatch.setattr(sd_notify, "_task", None)

    async def go():
        return sd_notify.start()
    assert run(go()) is None


# ---------------------------------------------------------------- the unit files
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _unit(name):
    out = {}
    for line in open(os.path.join(ROOT, "deploy", name)):
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out.setdefault(k, v)
    return out


def test_unit_files():
    b = _unit("aetheris.service")
    assert b["Restart"] == "always" and b["RestartSec"] == "5" and b["WatchdogSec"] and b["NotifyAccess"] == "main"
    assert b["Type"] == "simple" and b["MemoryMax"].endswith("%") and b["MemoryHigh"].endswith("%")
    assert b["OOMPolicy"] == "continue" and b["LimitCORE"] == "0" and int(b["OOMScoreAdjust"]) >= 100
    assert b["StartLimitIntervalSec"] == "0" and b["TasksMax"]
    c = _unit("aetheris-control.service")
    assert c["Restart"] == "always" and "aetheris.control_service" in c["ExecStart"] and c["MemoryMax"]
    assert "Requires" not in c and "BindsTo" not in c and "aetheris.service" not in c.get("After", "")
