"""Offline: workers.backend() (cli default, sdk opt-in, anything else -> cli), Worker.detached() (the sdk backend
turns the detached runtime off), ensure_running on the sdk backend (SDKProcess, no reattach/runner, fallback to the
plain CLI with audit worker_sdk_fallback when the SDK is missing or fails) and interrupt() (proc.interrupt() keeps
an SDK process; a failing SDK interrupt or a CLI process ends the process and suspends)."""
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

def test_detached_follows_backend_and_flag():
    w = mkworker("wbk1")
    config.C["workers"].pop("detached", None)
    config.C["workers"]["backend"] = "cli"
    assert w.detached() is True                      # detached is the default on the CLI backend
    config.C["workers"]["detached"] = False
    assert w.detached() is False
    config.C["workers"]["detached"] = True
    config.C["workers"]["backend"] = "sdk"
    assert w.detached() is False                     # sdk turns the detached runtime off
    config.C["workers"].pop("detached", None)
    assert w.detached() is False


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
    config.C["workers"]["detached"] = True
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
    asyncio.run(_ensure(w))
    assert len(started) == 1 and w.backend == "sdk"
    assert sshs and "ls -A" in sshs[0]
    assert "mkdir -p" not in prefixes[0] and "test -d" in prefixes[0] and "exit 3" in prefixes[0]
