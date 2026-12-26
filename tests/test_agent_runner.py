"""Offline: the detached agent runtime (aetheris/agent_runner.py) run as a real subprocess with the setsid fallback
(AETHERIS_RUNNER_NO_SYSTEMD=1) in a throwaway AETHERIS_AGENT_DIR, driving a fake agent (a small python script that
reads JSON lines on stdin and prints assistant/result events). Covers: attach starts the agent and streams output
after a header line; killing the attach process (a dropped ssh link) leaves the agent alive; re-attaching with
gen+offset continues exactly after the bytes already read (and a stale gen replays from 0); the exit line appears when
the agent ends; stop ends it and a plain attach then reports alive:false and exits 3; turn_open(). Every agent is
stopped through the module at the end."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import agent_runner  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

FAKE_AGENT = r'''
import json, sys, time, threading, os
# safety net: never outlive the test run by more than a minute
threading.Timer(60, lambda: os._exit(9)).start()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    text = msg.get("text", "")
    if text == "exit":
        sys.stdout.write(json.dumps({"type": "result", "result": "bye"}) + "\n")
        sys.stdout.flush()
        os._exit(7)
    sys.stdout.write(json.dumps({"type": "assistant", "text": "A:" + text}) + "\n")
    sys.stdout.flush()
    if msg.get("slow"):
        time.sleep(0.6)
    if msg.get("open"):
        continue   # leave the turn open (no result)
    sys.stdout.write(json.dumps({"type": "result", "result": "R:" + text}) + "\n")
    sys.stdout.flush()
'''


class Attach:
    """One `agent_runner attach` process with a line reader thread (stands in for the orchestrator's ssh)."""

    def __init__(self, env, cwd, wid, gen="-", offset=0, cmd=None):
        argv = [PY, "-m", "aetheris.agent_runner", "attach", wid, gen, str(offset)]
        if cmd:
            argv += ["--", *cmd]
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=env, cwd=cwd)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.p.stdout:
            self.q.put(raw)
        self.q.put(None)

    def line(self, timeout=8.0) -> bytes:
        raw = self.q.get(timeout=timeout)
        assert raw is not None, f"attach ended early; stderr={self.p.stderr.read()!r}"
        return raw

    def ev(self, timeout=8.0) -> dict:
        return json.loads(self.line(timeout))

    def send(self, **msg):
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()

    def no_more(self, wait=0.5):
        try:
            raw = self.q.get(timeout=wait)
        except queue.Empty:
            return True
        raise AssertionError(f"unexpected extra output: {raw!r}")

    def kill(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(timeout=5)


@pytest.fixture
def rt(tmp_path):
    agent_dir = tmp_path / "agents"
    agent_dir.mkdir()
    fake = tmp_path / "fake_agent.py"
    fake.write_text(FAKE_AGENT)
    env = {**os.environ, "AETHERIS_AGENT_DIR": str(agent_dir), "AETHERIS_RUNNER_NO_SYSTEMD": "1",
           "PYTHONPATH": str(ROOT)}
    env.pop("ANTHROPIC_API_KEY", None)
    state = {"wids": set(), "attaches": []}

    def run(*args, timeout=20):
        return subprocess.run([PY, "-m", "aetheris.agent_runner", *args], env=env, cwd=str(tmp_path),
                              capture_output=True, text=True, timeout=timeout)

    def attach(wid, gen="-", offset=0, start=True):
        state["wids"].add(wid)
        a = Attach(env, str(tmp_path), wid, gen, offset, [PY, str(fake)] if start else None)
        state["attaches"].append(a)
        return a

    def status(wid):
        return json.loads(run("status", wid).stdout)

    ns = type("RT", (), {})()
    ns.run, ns.attach, ns.status, ns.dir = run, attach, status, agent_dir
    yield ns
    for a in state["attaches"]:
        try:
            a.kill()
        except Exception:
            pass
    for wid in state["wids"]:
        run("stop", wid)
        st = status(wid)
        assert not st["alive"], f"cleanup left {wid} alive: {st}"
        for name in ("child", "serve"):
            for f in (agent_dir / wid).glob(f"{name}.*"):
                pid = int(f.read_text() or 0)
                assert not agent_runner._pid_alive(pid), f"{f.name} pid {pid} still alive after stop"


def _wait(pred, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_attach_starts_streams_survives_drop_and_resumes_at_offset(rt):
    a = rt.attach("w1")
    hdr = a.ev()
    assert hdr["type"] == "aetheris_runner"
    assert hdr["started"] is True and hdr["alive"] is True and hdr["offset"] == 0
    gen = hdr["gen"]
    assert gen and (rt.dir / "w1" / f"out.{gen}.jsonl").exists()

    a.send(text="hi")
    read = b""
    l1 = a.line(); read += l1
    l2 = a.line(); read += l2
    assert json.loads(l1) == {"type": "assistant", "text": "A:hi"}
    assert json.loads(l2) == {"type": "result", "result": "R:hi"}

    # one more turn: read only its first line, then drop the link while the agent is still writing
    a.send(text="two", slow=True)
    l3 = a.line(); read += l3
    assert json.loads(l3)["text"] == "A:two"
    pid = rt.status("w1")["pid"]
    a.kill()   # simulated ssh drop
    time.sleep(1.0)
    st = rt.status("w1")
    assert st["alive"] is True and st["pid"] == pid and st["gen"] == gen
    assert agent_runner._pid_alive(pid)
    assert st["size"] > len(read)   # the agent kept writing while detached

    # re-attach at gen+offset: continues exactly after what was read, nothing repeated
    b = rt.attach("w1", gen, len(read))
    h2 = b.ev()
    assert h2["gen"] == gen and h2["offset"] == len(read) and h2["started"] is False and h2["alive"] is True
    assert json.loads(b.line()) == {"type": "result", "result": "R:two"}
    b.no_more()
    # stdin still forwarded through the new attach
    b.send(text="three")
    assert json.loads(b.line())["text"] == "A:three"
    assert json.loads(b.line())["result"] == "R:three"
    full = (rt.dir / "w1" / f"out.{gen}.jsonl").read_bytes()
    assert full.startswith(read)
    b.kill()

    # a stale generation replays from byte 0
    c = rt.attach("w1", "123", 999)
    h3 = c.ev()
    assert h3["gen"] == gen and h3["offset"] == 0
    assert c.line() == l1


def test_exit_line_when_agent_ends(rt):
    a = rt.attach("w2")
    assert a.ev()["started"] is True
    a.send(text="exit")
    assert a.ev() == {"type": "result", "result": "bye"}
    assert a.ev() == {"type": "aetheris_runner_exit", "rc": 7}
    a.p.wait(timeout=5)   # it exits (its exit status is covered by test_attach_exits_cleanly_after_exit_line)
    st = rt.status("w2")
    assert st["alive"] is False and st["rc"] == 7
    # a later plain attach (no CMD) reports it dead
    b = rt.attach("w2", start=False)
    h = b.ev()
    assert h["alive"] is False and h["rc"] == 7
    assert b.p.wait(timeout=5) == 3


def test_stop_then_attach_reports_dead_exit_3(rt):
    a = rt.attach("w3")
    hdr = a.ev()
    a.send(text="x")
    assert a.ev()["type"] == "assistant"
    assert a.ev()["type"] == "result"
    pid = rt.status("w3")["pid"]
    r = rt.run("stop", "w3")
    assert r.returncode == 0
    st = json.loads(r.stdout)
    assert st["alive"] is False and st["gen"] == hdr["gen"]
    assert not agent_runner._pid_alive(pid)
    # the live attach sees the end too
    assert a.ev()["type"] == "aetheris_runner_exit"
    a.p.wait(timeout=5)

    b = rt.attach("w3", hdr["gen"], 0, start=False)
    h = b.ev()
    assert h["type"] == "aetheris_runner" and h["alive"] is False and h["started"] is False
    assert b.p.wait(timeout=5) == 3


# regression: attach used to return with its daemon stdin-pump thread blocked in sys.stdin.buffer, so CPython 3.13
# aborted at shutdown (Fatal Python error: _enter_buffered_busy) -> SIGABRT/134 + core dump instead of 0
def test_attach_exits_cleanly_after_exit_line(rt):
    a = rt.attach("w6")
    assert a.ev()["started"] is True
    a.send(text="exit")   # the link's stdin stays open, as with a live ssh session
    assert a.ev()["type"] == "result"
    assert a.ev() == {"type": "aetheris_runner_exit", "rc": 7}
    rc = a.p.wait(timeout=5)
    err = a.p.stderr.read()
    assert b"Fatal Python error" not in err
    assert rc == 0


def test_reattach_with_cmd_after_stop_starts_new_generation(rt):
    a = rt.attach("w4")
    g1 = a.ev()["gen"]
    a.kill()
    rt.run("stop", "w4")
    time.sleep(0.01)
    b = rt.attach("w4", g1, 50)
    h = b.ev()
    assert h["started"] is True and h["gen"] != g1 and h["offset"] == 0
    b.send(text="new")
    assert b.ev()["text"] == "A:new"


def test_turn_open_reported_in_header(rt):
    a = rt.attach("w5")
    gen = a.ev()["gen"]
    a.send(text="q", open=True)
    assert a.ev()["text"] == "A:q"
    a.kill()
    assert _wait(lambda: rt.status("w5")["turn_open"] is True)
    b = rt.attach("w5", gen, 0, start=False)
    assert b.ev()["turn_open"] is True


def test_turn_open_unit(tmp_path):
    p = tmp_path / "o.jsonl"
    assert agent_runner.turn_open(p) is False   # missing file
    p.write_text("")
    assert agent_runner.turn_open(p) is False
    p.write_text(json.dumps({"type": "system", "subtype": "init"}) + "\n")
    assert agent_runner.turn_open(p) is False
    with p.open("a") as f:
        f.write(json.dumps({"type": "assistant"}) + "\n")
    assert agent_runner.turn_open(p) is True
    with p.open("a") as f:
        f.write(json.dumps({"type": "user"}) + "\n" + "not json\n" + json.dumps([1, 2]) + "\n")
    assert agent_runner.turn_open(p) is True
    with p.open("a") as f:
        f.write(json.dumps({"type": "result"}) + "\n")
    assert agent_runner.turn_open(p) is False
    with p.open("a") as f:
        f.write(json.dumps({"type": "stream_event"}) + "\n")
    assert agent_runner.turn_open(p) is True
    # only the tail is scanned: an old open turn before a result far back doesn't count
    big = tmp_path / "big.jsonl"
    big.write_text(json.dumps({"type": "assistant"}) + "\n" + ("x" * 100 + "\n") * 50 + json.dumps({"type": "result"})
                   + "\n")
    assert agent_runner.turn_open(big, tail=200) is False


def test_bad_worker_id_rejected(rt):
    r = rt.run("status", "../evil")
    assert r.returncode != 0 and "bad worker id" in r.stderr


TREE_AGENT = r'''
import json, os, signal, subprocess, sys, threading
threading.Timer(60, lambda: os._exit(9)).start()
signal.signal(signal.SIGTERM, signal.SIG_IGN)            # a TERM-based stop would not end this one
kid = subprocess.Popen([sys.executable, "-c",
                        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
sys.stdout.write(json.dumps({"type": "assistant", "kid": kid.pid}) + "\n")
sys.stdout.flush()
for line in sys.stdin:
    pass
'''


def test_kill_sigkills_the_whole_tree_at_once(rt, tmp_path):
    """agent_runner kill (the owner's hard Stop on the host): the service, the agent (which ignores TERM) and its
    child tool process (which ignores TERM too) all die by SIGKILL at once; rc -9 is written so a streaming
    attach ends."""
    (tmp_path / "fake_agent.py").write_text(TREE_AGENT)
    a = rt.attach("wk")
    hdr = a.ev()
    kid = a.ev()["kid"]
    st = rt.status("wk")
    agent, serve = st["pid"], int((rt.dir / "wk" / f"serve.{hdr['gen']}").read_text())
    assert all(agent_runner._pid_alive(p) for p in (agent, serve, kid))
    t0 = time.time()
    r = rt.run("kill", "wk")
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert time.time() - t0 < 6                                      # no 10 s TERM wait
    assert {agent, serve, kid} <= set(out["killed"]) and out["alive"] is False
    assert _wait(lambda: not any(agent_runner._pid_alive(p) for p in (agent, serve, kid)), 5)
    assert (rt.dir / "wk" / f"rc.{hdr['gen']}").read_text() == "-9"
    assert a.ev()["type"] == "aetheris_runner_exit"
    assert rt.run("kill", "nothing-here").returncode == 0          # an unknown agent: a no-op


# ---------- per-agent limits: the agents' slice and the systemd-run arguments

def test_limits_from_env_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("AETHERIS_AGENT_LIMITS", raising=False)
    lim = agent_runner.limits()
    assert lim["enabled"] and lim["memory_max"] == "12G" and lim["tasks_max"] == 2048 and lim["cpu_weight"] == 50
    monkeypatch.setenv("AETHERIS_AGENT_LIMITS", json.dumps({"memory_max": "8G", "tasks_max": "512\nX=1",
                                                            "slice_cpu_quota_percent": 50, "bogus": 1}))
    lim = agent_runner.limits()
    assert lim["memory_max"] == "8G" and lim["tasks_max"] is None and "bogus" not in lim   # junk never reaches a unit
    monkeypatch.setenv("AETHERIS_AGENT_LIMITS", '{"enabled": false}')
    assert agent_runner.unit_limit_args(agent_runner.limits()) == []


def test_unit_limit_args_and_systemd_run_argv(monkeypatch):
    monkeypatch.setenv("AETHERIS_AGENT_LIMITS", json.dumps({"memory_max": "6G", "tasks_max": 1000, "cpu_weight": 30}))
    args = agent_runner.unit_limit_args(agent_runner.limits())
    assert args == ["--slice=aetheris-agents.slice", "-p", "MemoryMax=6G", "-p", "TasksMax=1000", "-p", "CPUWeight=30"]
    argv = agent_runner.systemd_run_argv("aetheris-agent-wx-1", "/pp", "/cwd", ["py", "serve"], args)
    assert argv[:5] == ["systemd-run", "--user", "--quiet", "--collect", "--unit=aetheris-agent-wx-1"]
    assert argv[5:12] == args and argv[-2:] == ["py", "serve"] and "--working-directory=/cwd" in argv


def test_slice_text_shares_of_ram_and_cores():
    lim = dict(agent_runner.LIMIT_DEFAULTS)
    t = agent_runner.slice_text(lim, cpus=16)
    for line in ("[Slice]", "MemoryHigh=70%", "MemoryMax=80%", "TasksMax=16384", "CPUWeight=50", "CPUQuota=1280%"):
        assert line in t.splitlines()
    lim["slice_cpu_quota_percent"] = None
    assert "CPUQuota" not in agent_runner.slice_text(lim, cpus=16)
    deployed = (ROOT / "deploy/aetheris-agents.slice").read_text()   # the reference copy shows the same defaults
    for line in ("MemoryHigh=70%", "MemoryMax=80%", "TasksMax=16384", "CPUWeight=50"):
        assert line in deployed.splitlines()


def test_ensure_slice_installs_once_and_refreshes_on_change(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "SLICE_DIR", tmp_path / "systemd/user")
    calls = []
    run = lambda argv, **kw: calls.append(argv)   # noqa: E731
    lim = dict(agent_runner.LIMIT_DEFAULTS)
    assert agent_runner.ensure_slice(lim, run=run) is True
    f = tmp_path / "systemd/user/aetheris-agents.slice"
    assert "MemoryMax=80%" in f.read_text() and calls == [["systemctl", "--user", "daemon-reload"]]
    assert agent_runner.ensure_slice(lim, run=run) is False and len(calls) == 1          # unchanged: nothing
    lim["slice_memory_max"] = "75%"
    assert agent_runner.ensure_slice(lim, run=run) is True and len(calls) == 2
    assert "MemoryMax=75%" in f.read_text()


def test_start_passes_limits_and_falls_back_without_them(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "BASE", tmp_path / "agents")
    monkeypatch.setattr(agent_runner, "SLICE_DIR", tmp_path / "systemd/user")
    monkeypatch.delenv("AETHERIS_RUNNER_NO_SYSTEMD", raising=False)
    monkeypatch.setenv("AETHERIS_AGENT_LIMITS", json.dumps({"memory_max": "4G"}))
    monkeypatch.setattr(agent_runner.shutil, "which", lambda n: "/usr/bin/" + n)
    seen = []

    class R:
        def __init__(self, rc):
            self.returncode, self.stderr = rc, "Unknown property" if rc else ""

    def fake_run(argv, **kw):
        seen.append(argv)
        if argv[0] == "systemd-run":
            return R(1 if any(a.startswith("--slice=") for a in argv) else 0)   # an old systemd refuses limits
        return R(0)
    monkeypatch.setattr(agent_runner.subprocess, "run", fake_run)
    agent_runner.start("wlim", ["true"], str(tmp_path))
    sr = [a for a in seen if a[0] == "systemd-run"]
    assert len(sr) == 2 and "MemoryMax=4G" in sr[0] and "--slice=aetheris-agents.slice" in sr[0]
    assert not any(a.startswith("--slice=") for a in sr[1])
    assert ["systemctl", "--user", "daemon-reload"] in seen
    assert (tmp_path / "systemd/user/aetheris-agents.slice").exists()
    assert (tmp_path / "agents/wlim/unit").read_text().startswith("aetheris-agent-wlim-")


def test_agent_env_puts_the_lanes_shim_first(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "BASE", tmp_path / "agents")
    env = agent_runner.agent_env({"PATH": "/usr/bin:/bin", "X": "1"}, str(ROOT))
    shim = tmp_path / "agents/bin"
    assert env["PATH"] == f"{shim}:/usr/bin:/bin" and env["X"] == "1"
    assert (shim / "systemd-run").exists() and (shim / "systemctl").exists()
    assert "aetheris.lanes" in (shim / "systemd-run").read_text()
    monkeypatch.setattr(agent_runner, "BASE", Path("/proc/nope"))            # can't write it: env unchanged
    assert agent_runner.agent_env({"PATH": "/usr/bin"}, str(ROOT)) == {"PATH": "/usr/bin"}
