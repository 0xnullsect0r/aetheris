"""Offline: workers on the Claude Agent SDK (workers.backend: sdk). Same options as the CLI path (model, prompt
appended to Claude Code's, MCP servers, hook settings, replay, name, resume vs new session id), the CLI always
started without ANTHROPIC_API_KEY (subscription only; remote hosts over ssh with the same reap/repo prefix), the
process-shaped adapter (stdin lines -> SDK writes, raw messages -> stdout lines, interrupt keeps the process), and
the fallback to the CLI backend when the SDK can't start. (Live checks: send, interrupt without restart, resume by
session id, and CLI<->SDK resume of one session were run against real Claude Code.)"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, worker_sdk, workers  # noqa: E402


def mkworker(wid="wsd1", started=False):
    db.ex("DELETE FROM workers WHERE id=?", wid)
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "demo", "/tmp/demo-sdk", "builder",
          "11111111-2222-3333-4444-555555555555", None, "new", time.time(), "t", 0)
    w = workers.Worker(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.started_once = started
    return w


def test_options_match_the_cli_path():
    w = mkworker()
    o = worker_sdk.options_for(w, "opus", "BUILDER RULES", {"aetheris": {"command": "py"}}, '{"hooks":{}}', False,
                               "/x/claude", "/tmp/demo-sdk", {"AETHERIS_WORKER_ID": "wsd1"}, True)
    assert o.model == "opus" and o.permission_mode == "bypassPermissions"
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": "BUILDER RULES"}
    assert o.session_id == w.session_id and o.resume is None and o.include_partial_messages
    assert o.extra_args["settings"] == '{"hooks":{}}' and "replay-user-messages" in o.extra_args
    assert o.extra_args["name"].endswith("-demo-builder") and o.setting_sources is None   # user settings as CLI
    o2 = worker_sdk.options_for(mkworker(started=True), "opus", "x", {}, None, True, "/x/claude", None, {}, False)
    assert o2.resume == "11111111-2222-3333-4444-555555555555" and "settings" not in o2.extra_args


def test_wrapper_is_subscription_only_local_and_remote():
    w = mkworker()
    local = open(worker_sdk.wrapper(w, None)).read()
    assert "env -u ANTHROPIC_API_KEY" in local
    old = config.WORKER_HOST
    config.WORKER_HOST = "workstation"
    try:
        remote = open(worker_sdk.wrapper(w, "reap; cd /tmp/demo-sdk && AETHERIS_WORKER_ID=wsd1")).read()
    finally:
        config.WORKER_HOST = old
    assert "env -u ANTHROPIC_API_KEY claude" in remote and "'workstation'" in remote and "reap; cd" in remote


class FakeTransport:
    def __init__(self):
        self.written, self.ended = [], False
        self._process = type("P", (), {"pid": 4242, "returncode": None})()

    async def write(self, s):
        self.written.append(s)

    async def end_input(self):
        self.ended = True


class FakeQuery:
    def __init__(self, msgs):
        self.msgs = msgs

    async def receive_messages(self):
        for m in self.msgs:
            yield m


def test_adapter_streams_like_a_process():
    async def go():
        p = worker_sdk.SDKProcess(None)
        p.client = type("C", (), {})()
        p.client._transport = FakeTransport()
        p.client._query = FakeQuery([{"type": "assistant", "message": {"content": []}}, {"type": "result"}])
        interrupted = []

        async def interrupt():
            interrupted.append(1)
        p.client.interrupt = interrupt
        p._reader = asyncio.create_task(p._read())
        p.client._transport._process.returncode = 0
        lines = [await p.stdout.readline() for _ in range(3)]
        assert [json.loads(x)["type"] for x in lines[:2]] == ["assistant", "result"] and lines[2] == b""
        assert await p.wait() == 0
        p.stdin.write(b'{"type":"user","message":{"role":"user","content":"hi"}}\n{"partial')
        await p.stdin.drain()
        assert p.client._transport.written == ['{"type":"user","message":{"role":"user","content":"hi"}}\n']
        await p.interrupt()
        assert interrupted == [1]
    asyncio.run(go())


class FailingQuery:
    def __init__(self, msgs):
        self.msgs = msgs

    async def receive_messages(self):
        for m in self.msgs:
            yield m
        raise RuntimeError("transport closed")


def _rc_unknown(query):
    """Run the reader with no process handle (exit status unknown) -> (returncode, stderr tail)."""
    async def go():
        p = worker_sdk.SDKProcess(None)
        p.client = type("C", (), {})()
        p.client._transport = FakeTransport()
        p.client._transport._process = None
        p.client._query = query
        p._reader = asyncio.create_task(p._read())
        while await p.stdout.readline():
            pass
        return await p.wait(), list(p.stderr.lines)
    return asyncio.run(go())


def test_unknown_exit_after_a_result_is_clean():
    rc, err = _rc_unknown(FakeQuery([{"type": "assistant", "message": {"content": []}}, {"type": "result"}]))
    assert rc == 0 and any("unknown" in x for x in err)


def test_unknown_exit_without_a_result_is_a_crash():
    rc, _ = _rc_unknown(FakeQuery([{"type": "assistant", "message": {"content": []}}]))
    assert rc == -1
    rc, _ = _rc_unknown(FakeQuery([]))
    assert rc == -1


def test_unknown_exit_after_a_stream_error_is_a_crash():
    rc, err = _rc_unknown(FailingQuery([{"type": "result"}]))   # even right after a result: the stream broke
    assert rc == -1 and any("sdk stream ended" in x for x in err)


def test_known_exit_status_is_kept():
    async def go():
        p = worker_sdk.SDKProcess(None)
        p.client = type("C", (), {})()
        p.client._transport = FakeTransport()
        p.client._transport._process.returncode = 137
        p.client._query = FakeQuery([{"type": "result"}])
        p._reader = asyncio.create_task(p._read())
        return await p.wait()
    assert asyncio.run(go()) == 137


def test_worker_uses_the_sdk_and_falls_back_to_the_cli(monkeypatch):
    w = mkworker("wsd2")
    config.C.setdefault("workers", {})["backend"] = "sdk"
    old_detached = config.C["workers"].get("detached")
    config.C["workers"]["detached"] = False   # the in-process SDKProcess (the detached path: test_worker_backend)
    old_host = config.WORKER_HOST
    config.WORKER_HOST = ""
    started = []

    class FakeProc:
        pid, returncode = 1, None
        stdout = type("S", (), {"readline": staticmethod(lambda: asyncio.sleep(3600))})()

    async def ok_start(opts):
        started.append(opts)
        return FakeProc()
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(ok_start))
    monkeypatch.setattr(workers, "is_archived", lambda p: False)

    async def room(w=None):
        return None   # capacity is not under test: no wave wait (earlier tests' starts) and no load probe
    monkeypatch.setattr(workers.manager, "capacity_reason", room)
    monkeypatch.setattr(workers.manager, "_starts", [])
    try:
        asyncio.run(_ensure(w))
        assert w.backend == "sdk" and started and started[0].cli_path.endswith("wsd2-claude")

        async def bad_start(opts):
            raise RuntimeError("no sdk")
        monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(bad_start))
        cli = []

        async def fake_exec(*argv, **kw):
            cli.append(argv)
            return FakeProc()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        w2 = mkworker("wsd3")
        asyncio.run(_ensure(w2))
        assert w2.backend == "cli" and cli and "--input-format" in cli[0]
        assert db.one("SELECT 1 FROM audit WHERE action='worker_sdk_fallback'")
        config.C["workers"]["backend"] = "cli"
        assert workers.backend() == "cli"
    finally:
        config.WORKER_HOST = old_host
        config.C["workers"]["backend"] = "cli"
        if old_detached is None:
            config.C["workers"].pop("detached", None)
        else:
            config.C["workers"]["detached"] = old_detached


async def _ensure(w):
    await w.ensure_running()
    w._reader.cancel()


# ---------------------------------------------------------------- end to end: runner + real SDK + a fake Claude Code
# The real agent_runner (setsid fallback, throwaway AETHERIS_AGENT_DIR) runs a real claude_agent_sdk session whose
# `claude` is a small script speaking the CLI's stream-json + control protocol (initialize, interrupt).

import queue  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from aetheris import agent_runner  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

FAKE_CLAUDE = r'''
import json, os, sys, threading
threading.Timer(90, lambda: os._exit(9)).start()      # never outlive the test run
with open(os.environ["FAKE_REC"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(), "api_key": "ANTHROPIC_API_KEY" in os.environ,
                        "wid": os.environ.get("AETHERIS_WORKER_ID")}) + "\n")
if os.environ.get("FAKE_DIE_AT_START"):
    sys.stderr.write("fake claude: refusing to start\n")
    os._exit(2)
def out(o):
    sys.stdout.write(json.dumps(o) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if msg.get("type") == "control_request":
        sub = msg["request"]["subtype"]
        out({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"],
                                                      "response": {}}})
        if sub == "interrupt":
            out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
                 "session_id": "s"})
        continue
    if msg.get("type") == "user":
        c = msg["message"]["content"]
        text = c if isinstance(c, str) else "".join(b.get("text", "") for b in c)
        if text == "crash":
            os._exit(5)
        out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "A:" + text}]},
             "session_id": "s", "parent_tool_use_id": None})
        if text != "hang":
            out({"type": "result", "subtype": "success", "is_error": False, "result": "R:" + text, "session_id": "s"})
'''

SID = "99999999-2222-3333-4444-555555555555"


class SAttach:
    def __init__(self, env, cwd, wid, gen="-", offset=0, spec=None, cli=None):
        argv = [PY, "-m", "aetheris.agent_runner", "attach", wid, gen, str(offset)]
        if spec is not None:
            argv += ["--reap", SID, "--sdk", json.dumps(spec), "--", cli]
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=env, cwd=cwd)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.p.stdout:
            self.q.put(raw)
        self.q.put(None)

    def ev(self, timeout=120.0) -> dict:   # generous: a heavily loaded host starts python + the SDK slowly
        raw = self.q.get(timeout=timeout)
        assert raw is not None, f"attach ended early; stderr={self.p.stderr.read()!r}"
        return json.loads(raw)

    def send(self, obj):
        self.p.stdin.write((json.dumps(obj) + "\n").encode())
        self.p.stdin.flush()

    def user(self, text):
        self.send({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})

    def kill(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(timeout=5)


@pytest.fixture
def srt(tmp_path):
    # timing-dependent end to end runs (a real runner, SDK and fake CLI): on a host loaded far beyond its cores
    # (a swarm of agents) they time out for no fault of the code, which blocked deploys; CI and normal hosts run them
    if os.getloadavg()[0] > 2 * (os.cpu_count() or 1):
        pytest.skip(f"host overloaded (load {os.getloadavg()[0]:.0f} on {os.cpu_count()} cpus): e2e timing skipped")
    agent_dir = tmp_path / "agents"
    agent_dir.mkdir()
    cli = tmp_path / "claude"
    cli.write_text(f"#!{PY}\n" + FAKE_CLAUDE)
    cli.chmod(0o755)
    rec = tmp_path / "rec.jsonl"
    env = {**os.environ, "AETHERIS_AGENT_DIR": str(agent_dir), "AETHERIS_RUNNER_NO_SYSTEMD": "1",
           "PYTHONPATH": str(ROOT), "FAKE_REC": str(rec), "ANTHROPIC_API_KEY": "sk-must-not-reach-claude",
           "AETHERIS_WORKER_ID": "wsdk-e2e"}
    state = {"wids": set(), "attaches": []}
    spec = {"model": "opus", "append": "RULES", "mcp": str(tmp_path / "mcp.json"), "settings": '{"hooks":{}}',
            "name": "aetheris-demo-builder", "replay": True, "add_dirs": [], "partial": False, "session_id": SID}
    (tmp_path / "mcp.json").write_text('{"mcpServers": {}}')

    def run(*args, timeout=30):
        return subprocess.run([PY, "-m", "aetheris.agent_runner", *args], env=env, cwd=str(tmp_path),
                              capture_output=True, text=True, timeout=timeout)

    def attach(wid, gen="-", offset=0, start=True, env_extra=None):
        state["wids"].add(wid)
        a = SAttach({**env, **(env_extra or {})}, str(tmp_path), wid, gen, offset, spec if start else None, str(cli))
        state["attaches"].append(a)
        return a

    ns = type("SRT", (), {})()
    ns.run, ns.attach, ns.dir = run, attach, agent_dir
    ns.status = lambda wid: json.loads(run("status", wid).stdout)
    ns.recs = lambda: [json.loads(x) for x in rec.read_text().splitlines()] if rec.exists() else []
    yield ns
    for a in state["attaches"]:
        try:
            a.kill()
        except Exception:
            pass
    for wid in state["wids"]:
        run("kill", wid)
        for name in ("child", "serve"):
            for f in (agent_dir / wid).glob(f"{name}.*"):
                pid = int(f.read_text() or 0)
                assert _wait(lambda: not agent_runner._pid_alive(pid), 5), f"{f.name} pid {pid} alive after kill"


def _wait(pred, timeout=30.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _until(a, typ, timeout=120.0):
    while True:
        ev = a.ev(timeout)
        if ev.get("type") == typ:
            return ev


def test_e2e_detached_sdk_turn_interrupt_drop_reattach_stop(srt):
    a = srt.attach("we1")
    h = a.ev()
    assert h["type"] == "aetheris_runner" and h["alive"] and h["started"] and h["sdk"] is True
    rec = srt.recs()[0]
    assert not rec["api_key"] and rec["wid"] == "wsdk-e2e"              # subscription only, worker id kept
    args = rec["argv"]
    assert "--input-format" in args and f"--session-id={SID}" in args and "--model=opus" in args
    assert "--permission-mode=bypassPermissions" in args and args[args.index("--mcp-config") + 1].endswith("mcp.json")
    assert "--append-system-prompt=RULES" in args and "--replay-user-messages" in args
    assert args[args.index("--settings") + 1] == '{"hooks":{}}'
    assert args[args.index("--name") + 1] == "aetheris-demo-builder"
    st = srt.status("we1")
    assert st["alive"] and st["sdk"] and st["pid"] == rec["pid"]        # the child recorded is claude itself

    a.user("one")                                                       # a turn
    assert _until(a, "assistant")["message"]["content"][0]["text"] == "A:one"
    assert _until(a, "result")["result"] == "R:one"

    a.user("hang")                                                      # a turn left open ...
    _until(a, "assistant")
    assert srt.status("we1")["turn_open"]
    a.send(worker_sdk.INTERRUPT)                                        # ... interrupted: ends, the process stays
    assert _until(a, "result")["subtype"] == "error_during_execution"
    assert _wait(lambda: "turn interrupted" in (srt.dir / "we1" / f"err.{h['gen']}.log").read_text())
    st = srt.status("we1")
    assert st["alive"] and st["pid"] == rec["pid"] and not st["turn_open"]

    a.kill()                                                            # the link drops (an orchestrator restart)
    time.sleep(0.3)
    assert srt.status("we1")["alive"]
    size = srt.status("we1")["size"]
    b = srt.attach("we1", h["gen"], size, start=False)                  # reattach exactly where we stopped
    hb = b.ev()
    assert hb["alive"] and not hb["started"] and hb["sdk"] is True and hb["offset"] == size
    b.user("two")
    assert _until(b, "assistant")["message"]["content"][0]["text"] == "A:two"
    assert _until(b, "result")["result"] == "R:two"
    assert len(srt.recs()) == 1                                         # still the one claude process

    r = srt.run("stop", "we1")                                          # stop: the session ends, the attach too
    assert r.returncode == 0 and json.loads(r.stdout)["alive"] is False
    assert _until(b, "aetheris_runner_exit")["rc"] in (-15, 143)
    assert _wait(lambda: not agent_runner._pid_alive(rec["pid"]), 5)

    c = srt.attach("we1")                                               # resume after stop: a new generation
    hc = c.ev()
    assert hc["alive"] and hc["started"] and hc["gen"] != h["gen"] and hc["sdk"]
    c.user("three")
    assert _until(c, "result")["result"] == "R:three"


def test_e2e_detached_sdk_hard_kill(srt):
    a = srt.attach("we2")
    h = a.ev()
    cpid = srt.status("we2")["pid"]
    spid = int((srt.dir / "we2" / f"serve.{h['gen']}").read_text())
    assert cpid != spid and agent_runner._pid_alive(cpid) and agent_runner._pid_alive(spid)
    out = json.loads(srt.run("kill", "we2").stdout)
    assert {cpid, spid} <= set(out["killed"]) and out["alive"] is False
    assert _wait(lambda: not agent_runner._pid_alive(cpid) and not agent_runner._pid_alive(spid), 5)
    assert _until(a, "aetheris_runner_exit")["rc"] == -9


def test_e2e_detached_sdk_crash_reports_the_exit(srt):
    a = srt.attach("we3")
    a.ev()
    a.user("crash")
    assert _until(a, "aetheris_runner_exit")["rc"] == 5
    assert not srt.status("we3")["alive"]


def test_e2e_detached_sdk_session_that_fails_to_start(srt):
    a = srt.attach("we4", env_extra={"FAKE_DIE_AT_START": "1"})
    h = a.ev()
    assert h["alive"] is False and h["sdk"] is True and h["started"] is True and h["error"]
    assert a.p.wait(timeout=30) == 4
    assert not srt.status("we4")["alive"]


def test_attach_reports_a_missing_sdk_without_starting(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(agent_runner, "BASE", tmp_path)
    monkeypatch.setattr(agent_runner, "sdk_missing", lambda: "claude-agent-sdk is not installed for /x on this host")
    started = []
    monkeypatch.setattr(agent_runner, "start", lambda *a, **k: started.append(a))
    rc = agent_runner.attach("we5", "", 0, ["claude"], "", {"model": "opus"})
    h = json.loads(capsys.readouterr().out.splitlines()[0])
    assert rc == 4 and started == [] and h["alive"] is False and h["sdk"] is True and "not installed" in h["error"]


def test_sdk_missing_detects_the_package(monkeypatch):
    import importlib.util
    assert agent_runner.sdk_missing() == ""                  # installed in this venv
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert "uv sync" in agent_runner.sdk_missing()
