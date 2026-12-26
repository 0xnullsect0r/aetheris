"""End to end: freeze the brain, press both Stops, check they work and say so.

Real processes, real HTTP, real /proc: a fake brain (a tiny HTTP server with a child running in DATA/sub-brain, like
the orchestrator's Claude Code CLI) is frozen with SIGSTOP, so it accepts TCP connections and never answers: exactly
the Dec 24/26 wedge. The real control service runs as its own process (python -m aetheris.control_service, through
a launcher that swaps only the agent-host sweeps and remote ssh kills for fakes, so nothing on this machine or the
test config's hosts is touched) with a fake `systemctl` first on PATH that reports the frozen brain as the unit's
MainPID and really SIGKILLs it on `systemctl --user kill`.

Checked: "Stop Aetheris" over HTTP answers inside the web app's 25 s budget with path=forced, kills the sub-brain
child, sets the hold in the DB and restarts the brain; "Stop all agents" answers with the sweep's result; the
service's GET control answers while the brain is frozen (the app keeps its Stop buttons); and the out-of-band CLI
(the documented ssh command) stops a frozen brain with the control service itself down.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import config, db, hold  # noqa: E402

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc and signals")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "e2e-app-token"
APP_BUDGET = 25.0          # the web app's CONTROL_TIMEOUT_MS

BRAIN = textwrap.dedent("""
    import http.server, json, os, subprocess, sys
    port, sub = int(sys.argv[1]), sys.argv[2]
    os.makedirs(sub, exist_ok=True)
    child = subprocess.Popen(["sleep", "600"], cwd=sub)      # 'the orchestrator's CLI'
    open(sys.argv[3], "w").write(str(child.pid))
    class H(http.server.BaseHTTPRequestHandler):
        def _ok(self, d):
            b = json.dumps(d).encode(); self.send_response(200)
            self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
        def do_GET(self): self._ok({"ok": True, "main": {"busy": False}})
        def do_POST(self): self._ok({"ok": True, "killed": False})
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
""")

LAUNCHER = textwrap.dedent("""
    import asyncio, sys
    sys.path.insert(0, sys.argv[1] + "/tests"); sys.path.insert(0, sys.argv[1])
    import _setup  # inherits the test's env: same data dir, config, DB
    from aetheris import control_service as cs

    class E2E(cs.Control):
        async def kill_everywhere(self):
            return [{"host": "", "label": "the workstation", "killed": 2, "left": 0}]
        async def scan_everywhere(self):
            self.n = getattr(self, "n", 0) + 1
            procs = [{"wid": "w1"}, {"wid": "w2"}] if self.n == 1 else []
            return [{"label": "the workstation", "procs": procs, "units": []}]
        async def kill_remote_tools(self):
            return []
        async def kill_remote_sub_brain(self):
            return []

    ctl = E2E()
    ctl.watchdog_on = False
    if sys.argv[2] == "serve":
        asyncio.run(cs.serve(ctl))
    else:
        rc, r = asyncio.run(cs.cli(sys.argv[2:], ctl))
        import json; print(json.dumps(r, default=str)); sys.exit(rc)
""")

SYSTEMCTL = textwrap.dedent("""\
    #!/bin/sh
    # fake systemctl --user for the e2e test: the unit 'aetheris' is the frozen fake brain
    echo "$*" >> "$E2E_DIR/systemctl.log"
    pid=$(cat "$E2E_DIR/brain.pid" 2>/dev/null || echo 0)
    case "$2" in
      show) if kill -0 "$pid" 2>/dev/null; then echo "MainPID=$pid"; echo "ActiveState=active";
            else echo "MainPID=0"; echo "ActiveState=inactive"; fi ;;
      kill) kill -9 "$pid" 2>/dev/null; true ;;
      start) true ;;
    esac
""")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_port(port: int, t: float = 10.0) -> None:
    end = time.time() + t
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"nothing listens on {port}")


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def call(port, method, path, body=None, timeout=APP_BUDGET):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/app/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@pytest.fixture
def rig(tmp_path):
    db.ex("DELETE FROM kv WHERE k=?", hold.KV)
    db.ex("DELETE FROM audit")
    (tmp_path / "bin").mkdir()
    sc = tmp_path / "bin" / "systemctl"
    sc.write_text(SYSTEMCTL)
    sc.chmod(0o755)
    (tmp_path / "brain.py").write_text(BRAIN)
    (tmp_path / "launch.py").write_text(LAUNCHER)
    bport, cport = free_port(), free_port()
    env = {**os.environ, "AETHERIS_APP_TOKEN": TOKEN, "AETHERIS_API_PORT": str(bport),
           "AETHERIS_CONTROL_PORT": str(cport), "AETHERIS_API_HOST": "127.0.0.1", "E2E_DIR": str(tmp_path),
           "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}", "PYTHONPATH": ""}
    procs = []
    brain = subprocess.Popen([sys.executable, str(tmp_path / "brain.py"), str(bport),
                              str(config.DATA / "sub-brain"), str(tmp_path / "child.pid")], env=env)
    procs.append(brain)
    (tmp_path / "brain.pid").write_text(str(brain.pid))
    wait_port(bport)
    child = int((tmp_path / "child.pid").read_text())
    os.kill(brain.pid, signal.SIGSTOP)           # the wedge: connections are accepted, nothing ever answers

    def service():
        p = subprocess.Popen([sys.executable, str(tmp_path / "launch.py"), ROOT, "serve"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(p)
        wait_port(cport)
        return p

    def cli(*args):
        return subprocess.run([sys.executable, str(tmp_path / "launch.py"), ROOT, *args], env=env,
                              capture_output=True, text=True, timeout=60)
    try:
        yield {"brain": brain, "child": child, "cport": cport, "service": service, "cli": cli, "dir": tmp_path}
    finally:
        for p in procs:
            try:
                os.kill(p.pid, signal.SIGCONT)
            except OSError:
                pass
            p.kill()
            p.wait(5)
        try:
            os.kill(child, signal.SIGKILL)
        except OSError:
            pass


def test_both_stops_work_with_the_brain_frozen(rig):
    rig["service"]()
    port = rig["cport"]

    # the app's status call: answered by the service while the brain is frozen (so the Stop buttons show)
    t0 = time.time()
    st, d = call(port, "GET", "control", timeout=10)
    assert st == 200 and d["brain_unreachable"] and time.time() - t0 < 8

    t0 = time.time()
    st, d = call(port, "POST", "control/hold", {"action": "stop"})
    took = time.time() - t0
    assert st == 200 and d["ok"] and d["path"] == "forced", d
    assert took < APP_BUDGET - 5, f"Stop took {took:.1f} s"
    assert str(rig["child"]) in d["killed"] and not alive(rig["child"])        # the orchestrator's CLI is gone
    assert d["restarted"] and "restarted hard" in d["text"]
    assert hold.brain_stopped() and "Hold set." in d["text"]                   # the restarted brain stays stopped
    log = (rig["dir"] / "systemctl.log").read_text()
    assert "--user kill -s KILL aetheris" in log and "--user start --no-block aetheris" in log
    rig["brain"].wait(5)                                                       # the frozen brain was SIGKILLed

    t0 = time.time()
    st, d = call(port, "POST", "control/stop-agents", {"confirm": True})
    assert st == 200 and d["ok"] and sorted(d["stopped"]) == ["w1", "w2"], d
    assert "0 left" in d["text"] and "didn't answer" in d["text"]
    assert time.time() - t0 < APP_BUDGET - 5


def test_out_of_band_cli_stops_a_frozen_brain_with_the_control_service_down(rig):
    # no control service at all: the documented ssh command runs the same stop in its own process
    r = rig["cli"]("stop")
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(r.stdout.strip().splitlines()[-1])
    assert d["path"] == "forced" and not alive(rig["child"]) and hold.brain_stopped()
    r = rig["cli"]("stop-agents", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout.strip().splitlines()[-1])["ok"]
    r = rig["cli"]("status")
    assert r.returncode == 0 and "hold on" in r.stdout
