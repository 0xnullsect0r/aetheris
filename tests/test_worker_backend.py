"""Offline: workers.backend() (cli default, sdk opt-in, anything else -> cli; workers.backend_overrides per
project), Worker.detached() (follows workers.detached on both backends), ensure_running on the sdk backend: detached
(the runner on the worker host runs the SDK session: attach argv with --sdk and the session spec, the runner's
header read at start, fallback to the CLI agent with audit worker_sdk_fallback when the runner can't start it,
reattach keeps the backend) and not detached (SDKProcess in-process, fallback to the plain CLI), and interrupt()
(a detached SDK session gets the interrupt control line and keeps its process; proc.interrupt() keeps an in-process
SDK process; a failing SDK interrupt or a CLI process ends the process and suspends)."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, worker_sdk, workers  # noqa: E402


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    wcfg = config.C.setdefault("workers", {})
    saved = dict(wcfg)
    old_host = config.WORKER_HOST
    config.WORKER_HOST = ""
    monkeypatch.setattr(workers, "is_archived", lambda p: False)

    async def room(w=None):
        return None   # capacity is not under test: no wave wait, no load probe (a loaded test host stalled starts)
    monkeypatch.setattr(workers.manager, "capacity_reason", room)
    monkeypatch.setattr(workers.manager, "_starts", [])
    yield
    wcfg.clear()
    wcfg.update(saved)
    config.WORKER_HOST = old_host


def mkworker(wid):
    db.ex("DELETE FROM workers WHERE id=?", wid)
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "demo", f"/tmp/demo-backend-{wid}", "builder",
          "aaaaaaaa-2222-3333-4444-555555555555", None, "new", time.time(), "t", 0)
    return workers.Worker(db.one("SELECT * FROM workers WHERE id=?", wid))


def status(wid):
    return db.one("SELECT status FROM workers WHERE id=?", wid)["status"]


def audits(action, wid):
    return [r for r in db.q("SELECT detail FROM audit WHERE action=?", action) if wid in (r["detail"] or "")]


class FakeStdout:
    async def readline(self):
        await asyncio.sleep(3600)
        return b""


class FakeCLIProc:
    """A process without interrupt() (the CLI)."""
    def __init__(self):
        self.pid, self.returncode, self.terminated = 7, None, 0
        self.stdout = FakeStdout()

    def terminate(self):
        self.terminated += 1


class FakeSDKProc(FakeCLIProc):
    def __init__(self, fail=False):
        super().__init__()
        self.interrupts, self.fail = 0, fail

    async def interrupt(self):
        self.interrupts += 1
        if self.fail:
            raise RuntimeError("control channel gone")


# ------------------------------------------------------------------ backend()

def test_backend_default_is_cli():
    config.C["workers"].pop("backend", None)
    assert workers.backend() == "cli"
    config.C["workers"]["backend"] = None
    assert workers.backend() == "cli"
    config.C["workers"]["backend"] = ""
    assert workers.backend() == "cli"


def test_backend_sdk_and_unknown_values():
    config.C["workers"]["backend"] = "sdk"
    assert workers.backend() == "sdk"
    config.C["workers"]["backend"] = "SDK"
    assert workers.backend() == "sdk"
    config.C["workers"]["backend"] = "cli"
    assert workers.backend() == "cli"
    for junk in ("api", "agent-sdk", "subscription"):
        config.C["workers"]["backend"] = junk
        assert workers.backend() == "cli"


def test_backend_tolerates_odd_yaml_values():
    config.C["workers"]["backend"] = " sdk "
    assert workers.backend() == "sdk"
    config.C["workers"]["backend"] = True
    assert workers.backend() == "cli"


# ------------------------------------------------------------------ detached()

def test_detached_follows_the_flag_on_both_backends():
    w = mkworker("wbk1")
    for b in ("cli", "sdk"):
        config.C["workers"]["backend"] = b
        config.C["workers"].pop("detached", None)
        assert w.detached() is True                  # detached is the default: the SDK runs inside the runner
        config.C["workers"]["detached"] = False
        assert w.detached() is False
        config.C["workers"]["detached"] = True
        assert w.detached() is True


# ------------------------------------------------------------------ backend_overrides

def test_backend_overrides_per_project():
    config.C["workers"]["backend"] = "cli"
    config.C["workers"]["backend_overrides"] = {"sdkcanary": "sdk", "legacy": " CLI ", "junk": "api", "none": None}
    assert workers.backend("sdkcanary") == "sdk"
    assert workers.backend("other") == "cli" and workers.backend() == "cli"
    config.C["workers"]["backend"] = "sdk"
    assert workers.backend("legacy") == "cli"        # a project can opt out of a global sdk too
    assert workers.backend("junk") == "sdk" and workers.backend("none") == "sdk"   # bad values: the global one
    config.C["workers"]["backend_overrides"] = ["sdkcanary"]     # not a mapping: ignored
    config.C["workers"]["backend"] = "cli"
    assert workers.backend("sdkcanary") == "cli"
    config.C["workers"].pop("backend_overrides", None)
    assert workers.backend("sdkcanary") == "cli"
    assert config.DEFAULTS["workers"]["backend_overrides"] == {}


# ------------------------------------------------------------------ ensure_running on sdk

def _no_runner(monkeypatch):
    calls = []

    async def reattach(self):
        calls.append("reattach")
        return True

    def attach_argv(self, env):
        calls.append("attach_argv")
        raise AssertionError("detached runner used on the sdk backend")
    monkeypatch.setattr(workers.Worker, "reattach", reattach)
    monkeypatch.setattr(workers.Worker, "_attach_argv", attach_argv)
    return calls


async def _ensure(w):
    await w.ensure_running()
    if w._reader:
        w._reader.cancel()


def test_sdk_backend_starts_through_sdkprocess_without_runner(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    config.C["workers"]["detached"] = False
    calls = _no_runner(monkeypatch)
    started = []

    async def start(opts):
        started.append(opts)
        return FakeSDKProc()
    monkeypatch.setattr(worker_sdk, "available", lambda: True)
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(start))

    async def no_exec(*a, **k):
        raise AssertionError("CLI spawned although the SDK started")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_exec)
    w = mkworker("wbk2")
    asyncio.run(_ensure(w))
    assert calls == [] and len(started) == 1
    assert w.backend == "sdk" and isinstance(w.proc, FakeSDKProc)
    assert w._via_runner is False and w._expect_header is False and w.started_once
    assert status("wbk2") == "idle" and not audits("worker_sdk_fallback", "wbk2")


def test_sdk_unavailable_falls_back_to_plain_cli(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    config.C["workers"]["detached"] = False
    calls = _no_runner(monkeypatch)
    monkeypatch.setattr(worker_sdk, "available", lambda: False)

    async def start(opts):
        raise AssertionError("SDKProcess.start called although the SDK is unavailable")
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(start))
    cli = []

    async def fake_exec(*argv, **kw):
        cli.append(argv)
        return FakeCLIProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    w = mkworker("wbk3")
    asyncio.run(_ensure(w))
    assert calls == []                                   # still not detached: the fallback is the plain CLI
    assert w.backend == "cli" and cli and "--input-format" in cli[0] and w._via_runner is False
    a = audits("worker_sdk_fallback", "wbk3")
    assert a and "not installed" in a[0]["detail"]


def test_cli_backend_never_touches_the_sdk(monkeypatch):
    config.C["workers"]["backend"] = "cli"
    config.C["workers"]["detached"] = False

    async def start(opts):
        raise AssertionError("SDK used on the cli backend")
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(start))
    cli = []

    async def fake_exec(*argv, **kw):
        cli.append(argv)
        return FakeCLIProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    w = mkworker("wbk4")
    asyncio.run(_ensure(w))
    assert w.backend == "cli" and cli and not audits("worker_sdk_fallback", "wbk4")


# ------------------------------------------------------------------ interrupt()

def _no_end_detached(monkeypatch):
    calls = []

    async def runner(self, *a, **k):
        calls.append(a)
        return 0, ""
    monkeypatch.setattr(workers.Worker, "runner", runner)
    return calls


def test_interrupt_sdk_keeps_the_process(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    runner_calls = _no_end_detached(monkeypatch)
    w = mkworker("wbk5")
    w.proc, w.busy, w._via_runner = FakeSDKProc(), True, False
    w.set_status("running")
    asyncio.run(w.interrupt())
    assert w.proc.interrupts == 1 and w.proc.terminated == 0 and w.proc.returncode is None
    assert w.busy is False and runner_calls == []
    assert status("wbk5") != "suspended"                 # the process lives on: not suspended
    assert any("(sdk)" in r["detail"] for r in audits("worker_interrupt", "wbk5"))


def test_interrupt_sdk_failure_ends_the_process(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    _no_end_detached(monkeypatch)
    w = mkworker("wbk6")
    w.proc, w.busy, w._via_runner = FakeSDKProc(fail=True), True, False
    asyncio.run(w.interrupt())
    assert w.proc.interrupts == 1 and w.proc.terminated == 1
    assert w.busy is False and status("wbk6") == "suspended"


def test_interrupt_dead_sdk_process_is_not_interrupted(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    _no_end_detached(monkeypatch)
    w = mkworker("wbk7")
    p = FakeSDKProc()
    p.returncode = 0
    w.proc, w.busy, w._via_runner = p, True, False
    asyncio.run(w.interrupt())
    assert p.interrupts == 0 and p.terminated == 0 and status("wbk7") == "suspended" and not w.busy


def test_interrupt_cli_process_terminates(monkeypatch):
    config.C["workers"]["backend"] = "cli"
    config.C["workers"]["detached"] = False
    runner_calls = _no_end_detached(monkeypatch)
    w = mkworker("wbk8")
    w.proc, w.busy, w._via_runner = FakeCLIProc(), True, False
    asyncio.run(w.interrupt())
    assert w.proc.terminated == 1 and runner_calls == [] and status("wbk8") == "suspended" and not w.busy


def test_interrupt_detached_cli_stops_runner(monkeypatch):
    config.C["workers"]["backend"] = "cli"
    config.C["workers"]["detached"] = True
    runner_calls = _no_end_detached(monkeypatch)
    w = mkworker("wbk9")
    w.proc, w.busy, w._via_runner = FakeCLIProc(), True, True
    asyncio.run(w.interrupt())
    assert runner_calls and runner_calls[0][0] == "stop" and w.proc.terminated == 1
    assert status("wbk9") == "suspended"


# ------------------------------------------------------------------ sdk backend on the standby host

def _sdk_on_standby(monkeypatch, wid, ssh_out):
    """sdk backend, remote worker host, failover active: -> (worker, SDK starts, wrapper prefixes, ssh commands)."""
    from aetheris import failover
    config.C["workers"]["backend"] = "sdk"
    config.C["workers"]["detached"] = False
    config.WORKER_HOST = "standby-host"
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    sshs = []

    async def ssh(host, cmd, timeout=30):
        sshs.append(cmd)
        return 0, ssh_out
    monkeypatch.setattr(failover, "ssh", ssh)
    async def room(w=None):
        return None   # no capacity wave wait, no load probe of the fake host
    monkeypatch.setattr(workers.manager, "capacity_reason", room)
    monkeypatch.setattr(workers.manager, "_starts", [])   # restored after: no wave debt
    monkeypatch.setattr(worker_sdk, "available", lambda: True)
    prefixes, started = [], []
    monkeypatch.setattr(worker_sdk, "wrapper", lambda w, prefix: prefixes.append(prefix) or "/tmp/fake-claude")

    async def start(opts):
        started.append(opts)
        return FakeSDKProc()
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(start))

    async def no_exec(*a, **k):
        raise AssertionError("CLI spawned")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_exec)
    return mkworker(wid), started, prefixes, sshs


def test_sdk_on_standby_repo_missing_raises_without_fallback(monkeypatch):
    w, started, prefixes, sshs = _sdk_on_standby(monkeypatch, "wbk9", "missing")
    with pytest.raises(workers.RepoMissing):
        asyncio.run(w.ensure_running())
    assert started == [] and prefixes == []            # checked before the SDK is ever started
    assert sshs and "ls -A" in sshs[0]
    assert audits("worker_repo_missing", "wbk9")
    assert not audits("worker_sdk_fallback", "wbk9")   # a missing repo is not an SDK failure


def test_sdk_on_standby_never_creates_the_repo_dir(monkeypatch):
    w, started, prefixes, sshs = _sdk_on_standby(monkeypatch, "wbk10", "present")
    monkeypatch.setattr(workers.Worker, "_write_mcp_cfg", lambda self: asyncio.sleep(0))
    asyncio.run(_ensure(w))
    assert len(started) == 1 and w.backend == "sdk"
    assert sshs and "ls -A" in sshs[0]
    assert "mkdir -p" not in prefixes[0] and "test -d" in prefixes[0] and "exit 3" in prefixes[0]


# ------------------------------------------------------------------ the sdk backend under the detached runtime

class FakeLines:
    def __init__(self, lines):
        self.lines = list(lines)

    async def readline(self):
        if self.lines:
            return self.lines.pop(0)
        await asyncio.sleep(3600)
        return b""


class FakeStdin:
    def __init__(self):
        self.data, self.closed = b"", False

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeAttach:
    """The attach process (ssh / agent_runner attach) as _spawn makes it: header and lines on stdout."""
    def __init__(self, lines, stderr=b""):
        self.pid, self.returncode, self.killed, self.terminated = 99, None, 0, 0
        self.stdout, self.stdin = FakeLines(lines), FakeStdin()
        self.stderr = type("E", (), {"read": staticmethod(lambda: _ret(stderr))})()

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def terminate(self):
        self.terminated += 1


async def _ret(v):
    return v


def _hdr(**kw):
    import json
    return (json.dumps({"type": "aetheris_runner", "gen": "123", "offset": 0, "started": True, "alive": True,
                        "turn_open": False, "sdk": True, **kw}) + "\n").encode()


def _detached_sdk(monkeypatch, attaches, wid, project="demo"):
    """Detached runtime, local host; each _spawn takes the next FakeAttach. -> (worker, spawned argvs, runner calls)."""
    config.C["workers"]["detached"] = True
    spawned, runner_calls = [], []

    async def spawn(self, argv, cwd, env):
        spawned.append(list(argv))
        self.proc = attaches.pop(0)

    async def runner(self, op, timeout=40):
        runner_calls.append(op)
        return {}

    async def no_reattach(self):
        return False
    async def room(w=None):
        return None
    monkeypatch.setattr(workers.Worker, "_spawn", spawn)
    monkeypatch.setattr(workers.Worker, "runner", runner)
    monkeypatch.setattr(workers.Worker, "reattach", no_reattach)
    monkeypatch.setattr(workers.manager, "capacity_reason", room)
    monkeypatch.setattr(workers.manager, "_starts", [])

    async def no_sdkprocess(opts):
        raise AssertionError("in-process SDKProcess used under the detached runtime")
    monkeypatch.setattr(worker_sdk.SDKProcess, "start", staticmethod(no_sdkprocess))
    w = mkworker(wid)
    if project != "demo":
        db.ex("UPDATE workers SET project=? WHERE id=?", project, wid)
        w.project = project
    return w, spawned, runner_calls


def _sdk_spec(argv):
    import json
    i = argv.index("--sdk")
    return json.loads(argv[i + 1]), argv[argv.index("--", i) + 1:]


def test_detached_sdk_start_runs_the_session_in_the_runner(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    w, spawned, runner_calls = _detached_sdk(monkeypatch, [FakeAttach([_hdr()])], "wbk11")
    asyncio.run(_ensure(w))
    argv = spawned[0]
    assert "aetheris.agent_runner" in argv and "attach" in argv and "--reap" in argv
    spec, cli = _sdk_spec(argv)
    assert cli == [str(config.CLAUDE_BIN)]                       # local host: the configured claude
    assert spec["session_id"] == w.session_id and "resume" not in spec
    assert isinstance(spec["mcp"], str) and spec["mcp"].endswith("wbk11-mcp.json")   # a file: no token on argv
    assert "AETHERIS_API_TOKEN" not in argv[argv.index("--sdk") + 1]
    assert spec["name"].endswith("-demo-builder") and spec["model"]
    assert w.backend == "sdk" and w._via_runner is True and w._expect_header is False
    assert w._rt_gen == "123" and status("wbk11") == "idle" and runner_calls == []
    assert not audits("worker_sdk_fallback", "wbk11")


def test_detached_sdk_resume_uses_the_session_id(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    w, spawned, _ = _detached_sdk(monkeypatch, [FakeAttach([_hdr()])], "wbk12")
    w.started_once = True
    asyncio.run(_ensure(w))
    spec, _ = _sdk_spec(spawned[0])
    assert spec["resume"] == w.session_id and "session_id" not in spec


def test_detached_sdk_that_cannot_start_falls_back_to_the_cli_agent(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    bad = FakeAttach([_hdr(alive=False, started=False, error="claude-agent-sdk is not installed for /x/python")])
    cli = FakeAttach([])
    w, spawned, runner_calls = _detached_sdk(monkeypatch, [bad, cli], "wbk13")
    asyncio.run(_ensure(w))
    assert len(spawned) == 2 and "--sdk" in spawned[0] and "--sdk" not in spawned[1]
    assert "--input-format" in spawned[1]                        # the CLI agent, still detached
    assert w.proc is cli and w.backend == "cli" and w._via_runner and w._expect_header
    a = audits("worker_sdk_fallback", "wbk13")
    assert a and "not installed" in a[0]["detail"]


def test_detached_sdk_no_header_falls_back_with_the_stderr(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    dead = FakeAttach([], stderr=b"ssh: connect to host x: Connection refused")
    dead.stdout = FakeLines([b""])                               # EOF at once: no header
    w, spawned, _ = _detached_sdk(monkeypatch, [dead, FakeAttach([])], "wbk14")
    asyncio.run(_ensure(w))
    assert w.backend == "cli" and len(spawned) == 2
    assert "Connection refused" in audits("worker_sdk_fallback", "wbk14")[0]["detail"]


def test_detached_sdk_timeout_stops_the_runner_before_the_cli(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    monkeypatch.setattr(workers, "SDK_START_S", 0.2)
    w, spawned, runner_calls = _detached_sdk(monkeypatch, [FakeAttach([]), FakeAttach([])], "wbk15")
    asyncio.run(_ensure(w))
    assert runner_calls == ["stop"] and w.backend == "cli" and len(spawned) == 2
    assert "no answer" in audits("worker_sdk_fallback", "wbk15")[0]["detail"]


def test_backend_override_starts_the_canary_on_sdk_only(monkeypatch):
    config.C["workers"]["backend"] = "cli"
    config.C["workers"]["backend_overrides"] = {"sdkcanary": "sdk"}
    w, spawned, _ = _detached_sdk(monkeypatch, [FakeAttach([_hdr()]), FakeAttach([])], "wbk16", "sdkcanary")
    asyncio.run(_ensure(w))
    assert "--sdk" in spawned[0] and w.backend == "sdk"
    w2 = mkworker("wbk17")                                       # another project: the global cli
    asyncio.run(_ensure(w2))
    assert "--sdk" not in spawned[1] and "--input-format" in spawned[1]


def test_detached_sdk_open_turn_on_start_is_running(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    w, _, _ = _detached_sdk(monkeypatch, [FakeAttach([_hdr(started=False, turn_open=True)])], "wbk18")
    asyncio.run(_ensure(w))
    assert w.busy and status("wbk18") == "running"


def test_reattach_takes_the_backend_from_the_runner(monkeypatch):
    config.C["workers"]["detached"] = True
    config.C["workers"]["backend"] = "cli"                       # the global flag changed since: the agent decides
    spawned = []

    async def spawn(self, argv, cwd, env):
        spawned.append(list(argv))
        self.proc = FakeAttach([_hdr(started=False, offset=40)])
    monkeypatch.setattr(workers.Worker, "_spawn", spawn)
    w = mkworker("wbk19")
    assert asyncio.run(_reattach(w))
    assert w.backend == "sdk" and "--sdk" not in spawned[0] and "--" not in spawned[0]
    assert w._rt_offset == 40


async def _reattach(w):
    ok = await w.reattach()
    if w._reader:
        w._reader.cancel()
    return ok


def test_interrupt_detached_sdk_sends_the_control_line_and_keeps_the_process(monkeypatch):
    import json
    config.C["workers"]["backend"] = "sdk"
    config.C["workers"]["detached"] = True
    runner_calls = _no_end_detached(monkeypatch)
    w = mkworker("wbk20")
    p = FakeAttach([])
    w.proc, w.busy, w._via_runner, w.backend = p, True, True, "sdk"
    w.set_status("running")
    asyncio.run(w.interrupt())
    assert [json.loads(x) for x in p.stdin.data.splitlines()] == [worker_sdk.INTERRUPT]
    assert runner_calls == [] and p.terminated == 0 and p.killed == 0 and p.returncode is None
    assert w.busy is False and status("wbk20") == "idle"
    assert any("(sdk, detached)" in r["detail"] for r in audits("worker_interrupt", "wbk20"))


def test_interrupt_detached_cli_agent_is_still_stopped(monkeypatch):
    config.C["workers"]["backend"] = "sdk"                       # the flag says sdk, the running agent is a CLI one
    config.C["workers"]["detached"] = True
    runner_calls = _no_end_detached(monkeypatch)
    w = mkworker("wbk21")
    p = FakeAttach([])
    w.proc, w.busy, w._via_runner, w.backend = p, True, True, "cli"
    asyncio.run(w.interrupt())
    assert p.stdin.data == b"" and runner_calls and runner_calls[0][0] == "stop" and status("wbk21") == "suspended"


def test_detached_sdk_on_standby_repo_missing_raises_before_any_attach(monkeypatch):
    from aetheris import failover
    config.C["workers"]["backend"] = "sdk"
    w, spawned, _ = _detached_sdk(monkeypatch, [], "wbk22")
    config.WORKER_HOST = "standby-host"
    monkeypatch.setattr(failover, "on_standby", lambda: True)

    async def ssh(host, cmd, timeout=30):
        return 0, "missing"
    monkeypatch.setattr(failover, "ssh", ssh)
    with pytest.raises(workers.RepoMissing):
        asyncio.run(w.ensure_running())
    assert spawned == [] and audits("worker_repo_missing", "wbk22") and not audits("worker_sdk_fallback", "wbk22")


def test_detached_sdk_remote_attach_writes_the_mcp_file_and_runs_claude_there(monkeypatch):
    config.C["workers"]["backend"] = "sdk"
    w, spawned, _ = _detached_sdk(monkeypatch, [FakeAttach([_hdr()])], "wbk23")
    config.WORKER_HOST = "workhost"
    wrote = []

    async def fake_write(self):
        wrote.append(self.mcp_cfg_path())
    monkeypatch.setattr(workers.Worker, "_write_mcp_cfg", fake_write)
    asyncio.run(_ensure(w))
    assert wrote == ["/tmp/aetheris-wbk23-mcp.json"]          # written first, through stdin
    argv = spawned[0]
    assert argv[0] == "ssh" and "workhost" in argv
    remote = argv[-1]
    assert "printf" not in remote and "mkdir -p" in remote and "PATH=$HOME/.local/bin" in remote   # no config on argv
    import shlex
    tail = shlex.split(remote.split(" exec ", 1)[1])
    spec, cli = _sdk_spec(tail)
    assert cli == ["claude"] and spec["mcp"] == "/tmp/aetheris-wbk23-mcp.json"
