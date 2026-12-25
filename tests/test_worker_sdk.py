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


async def _ensure(w):
    await w.ensure_running()
    w._reader.cancel()
