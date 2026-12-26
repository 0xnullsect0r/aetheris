"""Offline: worker detached mode (aetheris.agent_runner). The attach argv (ssh keepalive, attach <id> <gen> <offset>
--reap <sid> --sdk <session spec> -- <claude path>; no spec -> CLIBackendRemoved), the stream reader (runner header -> generation/offset persisted in kv runner_pos, byte
counting, exit line = the agent's real rc), re-linking when the stream ends without an exit line, runner('stop') on
stop/suspend/halt, reattach() after our restart (busy while a turn is open) and Manager.reattach_detached().
asyncio.create_subprocess_exec and host.sh are faked: nothing is started, nothing reaches a network."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, events, failover, host, workers  # noqa: E402
from aetheris.workers import KV_RUNNER_POS, Sink, Worker, manager  # noqa: E402



def spec(w) -> dict:
    """The Agent SDK session spec the detached start passes to _attach_argv (workers have no CLI argv)."""
    from aetheris import worker_sdk
    return worker_sdk.spec_for(w, "m", "sys", w.mcp_cfg_path(), None, w.started_once, False)
_real_sleep = asyncio.sleep


def enc(obj) -> bytes:
    return ((obj if isinstance(obj, str) else json.dumps(obj)) + "\n").encode()


def header(gen="g1", offset=0, alive=True, turn_open=False, **kw):
    return {"type": "aetheris_runner", "gen": gen, "offset": offset, "started": False, "alive": alive,
            "turn_open": turn_open, **kw}


def assistant(text, uid):
    return {"type": "assistant", "uuid": uid, "message": {"role": "assistant", "content": [{"type": "text",
                                                                                        "text": text}]}}


def result(text, uid):
    return {"type": "result", "uuid": uid, "result": text, "total_cost_usd": 0.1}


class Stdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class Lines:
    """stdout of a fake process: the prepared lines, then EOF (b"") or, eof=False, a link that stays open."""

    def __init__(self, lines, eof=True):
        self.lines = [ln if isinstance(ln, bytes) else enc(ln) for ln in lines]
        self.eof = eof

    async def readline(self):
        if self.lines:
            return self.lines.pop(0)
        if self.eof:
            return b""
        await asyncio.get_running_loop().create_future()   # forever (until cancelled)


class FakeProc:
    """An attach process: stdout yields the prepared lines, then EOF (with or without a runner exit line)."""

    def __init__(self, lines, rc=0, eof=True):
        self.stdout = Lines(lines, eof)
        self.stderr = None
        self.stdin = Stdin()
        self.returncode = None
        self._rc = rc
        self.pid = 4242
        self.killed = self.terminated = False

    async def wait(self):
        self.returncode = self._rc
        return self._rc

    def kill(self):
        self.killed = True
        self.returncode = -9

    def terminate(self):
        self.terminated = True
        self.returncode = -15


class RecSink(Sink):
    def __init__(self):
        self.calls = []

    async def worker_text(self, w, text):
        self.calls.append(("text", text))

    async def worker_tools(self, w, lines):
        self.calls.append(("tools", lines))

    async def worker_result(self, w, res, cost):
        self.calls.append(("result", res))

    async def worker_exit(self, w, rc, err):
        self.calls.append(("exit", rc))

    async def worker_system_note(self, w, text):
        self.calls.append(("note", text))


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A clean detached-mode setup: fake create_subprocess_exec (pops prepared procs), fake host.sh (records
    runner ops), fast sleeps, no events, no worker host."""
    wcfg = dict(config.C.get("workers") or {})
    wcfg.update(detached=True, backend="sdk", reattach_minutes=1)
    monkeypatch.setitem(config.C, "workers", wcfg)
    monkeypatch.setattr(config, "WORKER_HOST", "")
    monkeypatch.setattr(config, "APP_TOKEN", "", raising=False)
    st = {"procs": [], "spawned": [], "sh": [], "status": [], "posts": []}

    async def fake_exec(*argv, **kw):
        st["spawned"].append((list(argv), kw))
        if not st["procs"]:
            raise OSError("no more fake processes")
        return st["procs"].pop(0)

    async def fake_sh(cmd, timeout=60, local=False):
        st["sh"].append(cmd)
        if "agent_runner status" in cmd:
            s = st["status"].pop(0) if st["status"] else {"alive": False}
            return 0, json.dumps(s) + "\n"
        if "agent_runner stop" in cmd:
            return 0, "noise\n" + json.dumps({"alive": False, "rc": -15}) + "\n"
        return 0, ""

    async def fast_sleep(d, *a, **k):
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(host, "sh", fake_sh)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(events, "post", lambda *a, **k: st["posts"].append(a))
    monkeypatch.setattr(events, "worker_exited", lambda *a, **k: None)
    monkeypatch.setattr(failover, "on_standby", lambda: False)
    sink = RecSink()
    monkeypatch.setattr(manager, "sink", sink)
    st["sink"] = sink
    st["cwd"] = str(tmp_path / "repo")
    db.kv_set(KV_RUNNER_POS, {})
    yield st
    for w in list(manager.workers.values()):
        w.proc = None


def mk(st, status=None) -> Worker:
    w = manager.create("TestProject", st["cwd"], "builder", None, "build it")
    if status:
        w.set_status(status)
    return w


def pos(wid):
    return (db.kv_get(KV_RUNNER_POS, {}) or {}).get(wid)


# ---- _attach_argv

def test_attach_argv_local_full_and_attach_only(env):
    w = mk(env)
    e = w._env()
    sp = spec(w)
    argv, cwd = w._attach_argv(e, sdk=sp)
    py, root = w._runner_py()
    assert argv == [py, "-m", "aetheris.agent_runner", "attach", w.id, "-", "0", "--reap", w.session_id,
                    "--sdk", json.dumps(sp, separators=(",", ":")), "--", str(config.CLAUDE_BIN)]
    assert cwd == env["cwd"] and os.path.isdir(cwd) and e["PYTHONPATH"] == root
    with pytest.raises(workers.CLIBackendRemoved):   # no session spec: there is no CLI argv to start any more
        w._attach_argv(w._env())
    # a known position (from the kv after a restart) is passed through; attach_only never carries a command
    db.kv_set(KV_RUNNER_POS, {w.id: ["gen7", 1234]})
    argv, _ = w._attach_argv(w._env(), attach_only=True)
    assert argv[-3:] == [w.id, "gen7", "1234"] and "--reap" not in argv and "--" not in argv
    # the in-memory position wins over the kv
    w._rt_gen, w._rt_offset = "gen8", 99
    argv, _ = w._attach_argv(w._env(), attach_only=True)
    assert argv[-2:] == ["gen8", "99"]


def test_attach_argv_ssh_keepalive(env, monkeypatch):
    monkeypatch.setattr(config, "WORKER_HOST", "box")
    monkeypatch.setitem(config.C["workers"], "ssh_keepalive_s", 7)
    monkeypatch.setitem(config.C["workers"], "ssh_keepalive_count", 3)
    w = mk(env)
    argv, cwd = w._attach_argv(w._env(), sdk=spec(w))
    assert cwd is None and argv[0] == "ssh" and argv[-2] == "box"
    assert "ServerAliveInterval=7" in argv and "ServerAliveCountMax=3" in argv and "BatchMode=yes" in argv
    remote = argv[-1]
    assert f"-m aetheris.agent_runner attach {w.id} - 0 --reap {w.session_id} --sdk " in remote
    assert remote.endswith(" -- claude") and "claude -p" not in remote
    assert "printf" not in remote and "mkdir -p" in remote and " exec " in remote   # the MCP config is never on argv
    # attach only: no mcp file write, no cd, no command
    argv, _ = w._attach_argv(w._env(), attach_only=True)
    assert "--reap" not in argv[-1] and "printf" not in argv[-1] and argv[-1].endswith(f"attach {w.id} - 0")
    # default keepalive is 15 s
    monkeypatch.setitem(config.C["workers"], "ssh_keepalive_s", None)
    argv, _ = w._attach_argv(w._env(), sdk=spec(w))
    assert "ServerAliveInterval=15" in argv


# ---- _read_stream / _read_loop

def test_header_sets_position_counts_bytes_and_exit_rc_is_used(env):
    w = mk(env)
    a, r = assistant("working on it", "u1"), result("all done", "u2")
    junk = b"not json at all\n"
    proc = FakeProc([header("g1", 100), a, junk, r, {"type": "aetheris_runner_exit", "rc": 0}], rc=0)
    w.proc, w._via_runner, w.busy = proc, True, True
    w.set_status("running")
    asyncio.run(w._read_loop())
    assert w._rt_gen == "g1"
    assert w._rt_offset == 100 + len(enc(a)) + len(junk) + len(enc(r))   # header/exit lines are not agent output
    assert pos(w.id) == ["g1", w._rt_offset]                              # persisted (forced at the result)
    assert ("text", "working on it") in env["sink"].calls and ("result", "all done") in env["sink"].calls
    assert not any(c[0] == "exit" for c in env["sink"].calls)            # agent rc 0: no exit report
    assert w.status == "suspended" and not w.busy
    assert not [c for c in env["sh"] if "status" in c]                    # no relink attempt


def test_exit_line_rc_overrides_link_rc(env):
    w = mk(env)
    proc = FakeProc([header("g1", 0), assistant("x", "u3"), {"type": "aetheris_runner_exit", "rc": 3}], rc=0)
    w.proc, w._via_runner, w.busy = proc, True, True
    w.set_status("running")
    asyncio.run(w._read_loop())
    assert ("exit", 3) in env["sink"].calls and w.status == "exited"


def test_stream_end_without_exit_line_relinks_and_continues(env):
    w = mk(env)
    a1, a2, r = assistant("part one", "u10"), assistant("part two", "u11"), result("finished", "u12")
    first = FakeProc([header("g1", 0), a1], rc=255)                      # ssh died: no exit line
    off_after_first = len(enc(a1))
    second = FakeProc([header("g1", off_after_first), a2, r, {"type": "aetheris_runner_exit", "rc": 0}])
    env["procs"].append(second)
    env["status"] += [{}, {"alive": True}]                                  # unreachable once, then alive
    w.proc, w._via_runner, w.busy = first, True, True
    w.set_status("running")
    asyncio.run(w._read_loop())
    st_calls = [c for c in env["sh"] if "agent_runner status" in c]
    assert len(st_calls) == 2
    argv, kw = env["spawned"][0]
    assert argv[3:7] == ["attach", w.id, "g1", str(off_after_first)] and "--reap" not in argv   # from where we were
    assert kw["stdin"] == asyncio.subprocess.PIPE and kw["cwd"] == env["cwd"]
    assert w.proc is second
    texts = [c[1] for c in env["sink"].calls if c[0] == "text"]
    assert texts == ["part one", "part two"] and ("result", "finished") in env["sink"].calls
    assert w._rt_offset == off_after_first + len(enc(a2)) + len(enc(r))
    assert env["posts"] and env["posts"][0][0] == "relinked"
    assert not any(c[0] == "exit" for c in env["sink"].calls)
    assert w.status == "suspended"


def test_relink_gives_up_when_agent_ended(env):
    w = mk(env)
    w.started_at = 0   # long-running: no quick restart
    first = FakeProc([header("g1", 0), assistant("half", "u20")], rc=0)
    env["status"].append({"alive": False})
    w.proc, w._via_runner, w.busy = first, True, True
    w.set_status("running")
    asyncio.run(w._read_loop())
    assert env["spawned"] == []                     # never re-attached to a dead agent
    assert ("exit", 255) in env["sink"].calls        # link rc 0 without an exit line is not a clean exit
    assert w.status == "exited"


def test_no_relink_when_ending(env):
    w = mk(env)
    first = FakeProc([header("g1", 0)], rc=0)
    w.proc, w._via_runner, w._ending = first, True, True
    w.set_status("idle")
    asyncio.run(w._read_loop())
    assert not [c for c in env["sh"] if "status" in c] and not any(c[0] == "exit" for c in env["sink"].calls)


@pytest.mark.xfail(strict=True, reason="BUG: a dead-agent header (alive=false, rc=N, no offset) read by _read_stream "
                   "after a relink race resets the read offset to 0 and its rc is ignored (exit reported as 255)")
def test_relink_race_dead_header_keeps_offset_and_rc(env):
    w = mk(env)
    w.started_at = 0
    a = assistant("half", "u30")
    first = FakeProc([header("g1", 0), a], rc=255)
    # status said alive, the agent ended right before the attach: agent_runner prints a dead header, exits 3
    dead = FakeProc([{"type": "aetheris_runner", "gen": "g1", "alive": False, "started": False, "rc": 2}], rc=3)
    env["procs"].append(dead)
    env["status"] += [{"alive": True}, {"alive": False}]
    w.proc, w._via_runner, w.busy = first, True, True
    w.set_status("running")
    asyncio.run(w._read_loop())
    assert pos(w.id) == ["g1", len(enc(a))]
    assert ("exit", 2) in env["sink"].calls


# ---- stop / suspend / halt

def _live(env, w):
    w.proc = FakeProc([], rc=0)
    w.proc.stdout = None
    w._via_runner = True
    return w.proc


def test_stop_calls_runner_stop(env):
    w = mk(env, "idle")
    p = _live(env, w)
    asyncio.run(w.stop())
    assert any(f"agent_runner stop {w.id}" in c for c in env["sh"])
    assert p.stdin.closed and w.status == "stopped" and w._ending


def test_suspend_calls_runner_stop_only_when_idle(env):
    w = mk(env, "running")
    p = _live(env, w)
    w.busy = True
    asyncio.run(w.suspend())
    assert env["sh"] == [] and w.status == "running"
    w.busy = False
    asyncio.run(w.suspend())
    assert any(f"agent_runner stop {w.id}" in c for c in env["sh"])
    assert p.stdin.closed and w.status == "suspended"


def test_halt_calls_runner_stop_and_reaps(env):
    w = mk(env, "running")
    p = _live(env, w)
    w.busy = True
    asyncio.run(w.halt("archived"))
    assert any(f"agent_runner stop {w.id}" in c for c in env["sh"])
    assert any("pgrep -x claude" in c for c in env["sh"])
    assert p.terminated and not w.busy and w.status == "suspended"


def test_runner_parses_last_json_line(env):
    w = mk(env)
    assert asyncio.run(w.runner("stop")) == {"alive": False, "rc": -15}


# ---- reattach after a restart

def test_reattach_turn_open_sets_busy(env):
    w = mk(env, "suspended")
    db.kv_set(KV_RUNNER_POS, {w.id: ["g5", 40]})
    r = result("done while away", "u40")
    proc = FakeProc([header("g5", 40, turn_open=True), r, {"type": "aetheris_runner_exit", "rc": 0}])
    env["procs"].append(proc)

    async def go():
        ok = await w.reattach()
        busy_then, status_then = w.busy, w.status
        await w._reader
        return ok, busy_then, status_then
    ok, busy_then, status_then = asyncio.run(go())
    assert ok and busy_then and status_then == "running"
    argv, _ = env["spawned"][0]
    assert argv[3:7] == ["attach", w.id, "g5", "40"] and "--" not in argv
    assert ("result", "done while away") in env["sink"].calls and not w.busy
    assert w._rt_offset == 40 + len(enc(r))


def test_reattach_turn_closed_is_idle(env):
    w = mk(env, "suspended")
    proc = FakeProc([header("g5", 0, turn_open=False)], rc=0, eof=False)   # the link stays open
    env["procs"].append(proc)

    async def go():
        ok = await w.reattach()
        st = (w.busy, w.status)
        w._reader.cancel()
        return ok, st
    ok, (busy, status) = asyncio.run(go())
    assert ok and not busy and status == "idle"


def test_reattach_not_alive_returns_false(env):
    w = mk(env, "suspended")
    proc = FakeProc([{"type": "aetheris_runner", "gen": "g5", "alive": False, "rc": 0}], rc=3)
    env["procs"].append(proc)
    assert asyncio.run(w.reattach()) is False
    assert w.proc is None and w.status == "suspended"


def test_manager_reattach_detached(env):
    a = mk(env, "suspended")     # ran detached before: has a position
    b = mk(env, "suspended")     # never ran detached: skipped
    c = mk(env, "stopped")       # stopped: skipped
    db.kv_set(KV_RUNNER_POS, {a.id: ["g1", 10], c.id: ["g1", 0]})
    proc = FakeProc([header("g1", 10, turn_open=True)], rc=0, eof=False)
    env["procs"].append(proc)
    for w in (a, b, c):
        w.proc = None

    async def go():
        got = await manager.reattach_detached()
        busy = a.busy
        a._reader.cancel()
        return got, busy
    got, busy = asyncio.run(go())
    assert got == [a.id] and busy
    assert len(env["spawned"]) == 1 and env["spawned"][0][0][4] == a.id
    assert b.proc is None


def test_manager_reattach_detached_off(env, monkeypatch):
    monkeypatch.setitem(config.C["workers"], "detached", False)
    a = mk(env, "suspended")
    db.kv_set(KV_RUNNER_POS, {a.id: ["g1", 10]})
    assert asyncio.run(manager.reattach_detached()) == []
    assert env["spawned"] == []


def test_second_reader_on_a_stream_stops_instead_of_spinning():
    """readline() from a second coroutine raises RuntimeError at once without yielding: the reader must stop,
    never `continue` (that starved the event loop live)."""
    import asyncio as _a
    from aetheris.workers import Worker

    class P:
        class S:
            async def readline(self):
                raise RuntimeError("readuntil() called while another coroutine is already waiting for incoming data")
        stdout = S()
        returncode = None
    w = Worker.__new__(Worker)
    w.id = "wdup"
    out = _a.run(_a.wait_for(Worker._read_stream(w, P()), 2))
    assert out[1] == "duplicate reader"


def test_concurrent_ensure_running_starts_once(monkeypatch):
    import asyncio as _a
    from aetheris import workers as W
    starts = []

    async def inner(self):          # the real _ensure_running returns early when the process runs
        if self.proc is not None:
            return
        starts.append(1)
        await _a.sleep(0.05)        # e.g. capacity_wait: the second message arrives meanwhile

        class Pr:
            returncode = None
        self.proc = Pr()
    monkeypatch.setattr(W.Worker, "_ensure_running", inner)
    w = W.Worker.__new__(W.Worker)
    w.id, w.proc = "wrace", None

    async def go():
        await _a.gather(w.ensure_running(), w.ensure_running())
    _a.run(_a.wait_for(go(), 5))
    assert starts == [1]


def test_the_mcp_config_never_goes_on_a_command_line(monkeypatch, tmp_path):
    """The MCP config holds the API token: the attach argv only names the file, and _write_mcp_cfg writes it with
    mode 600 through stdin (any local user can read a command line from /proc)."""
    import asyncio as _a
    import os as _os
    from aetheris import config as C
    from aetheris import workers as W
    w = W.Worker.__new__(W.Worker)
    w.id, w.project, w.cwd, w.kind = "wsec", "secproj", str(tmp_path / "repo"), "builder"
    w.session_id, w.started_once = "sess-sec", False
    marker = "not-a-real-value-for-the-test"
    monkeypatch.setattr(W.Worker, "_mcp_cfg_dict", lambda self: {"mcpServers": {"aetheris": {"env": {"T": marker}}}})
    monkeypatch.setattr(W.Worker, "mcp_cfg_path", lambda self: str(tmp_path / "mcp.json"))
    monkeypatch.setattr(W.Worker, "wh", lambda self: ("", ""))
    _a.run(w._write_mcp_cfg())
    f = tmp_path / "mcp.json"
    assert marker in f.read_text() and (_os.stat(f).st_mode & 0o777) == 0o600
    monkeypatch.setattr(W.Worker, "wh", lambda self: ("user@host", "/home/user/aetheris"))
    monkeypatch.setattr(W.Worker, "_runner_pos", lambda self: ("", 0), raising=False)
    monkeypatch.setattr(W.Worker, "_runner_py", lambda self: ("python3", "/home/user/aetheris"), raising=False)
    w.extra_dirs = []
    argv, _ = w._attach_argv({"MCP_TOOL_TIMEOUT": "60"}, sdk=spec(w))
    assert w.mcp_cfg_path() in argv[-1]                              # the spec names the file, never its content
    assert marker not in " ".join(argv) and "printf" not in argv[-1]
