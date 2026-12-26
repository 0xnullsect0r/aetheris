"""Test helpers: drive the real detached Agent SDK start (Worker._start -> _start_sdk_detached -> _attach_argv with
the session spec -> _spawn) with nothing spawned: the attach process is a fake whose stdout gives the runner's
header. Workers have no other start (the claude -p CLI backend is gone)."""
import asyncio
import json
import shlex


def header(**kw) -> bytes:
    return (json.dumps({"type": "aetheris_runner", "gen": "123", "offset": 0, "started": True, "alive": True,
                        "turn_open": False, "sdk": True, **kw}) + "\n").encode()


class Lines:
    def __init__(self, lines):
        self.lines = list(lines)

    async def readline(self):
        if self.lines:
            return self.lines.pop(0)
        await asyncio.sleep(3600)
        return b""


class Stdin:
    def __init__(self, on_write=None):
        self.data, self.closed, self.on_write = b"", False, on_write

    def write(self, b):
        self.data += b
        if self.on_write:
            self.on_write(b)

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class AttachProc:
    """The attach process as _spawn makes it: the runner's header (and lines) on stdout, our input on stdin."""
    def __init__(self, lines=None, on_write=None, stderr=b""):
        self.pid, self.returncode, self.killed, self.terminated = 99, None, False, False
        self.stdout = Lines([header()] if lines is None else lines)
        self.stdin = Stdin(on_write)

        async def read():
            return stderr
        self.stderr = type("E", (), {"read": staticmethod(read)})()

    def kill(self):
        self.killed = True
        self.returncode = -9

    def terminate(self):
        self.terminated = True
        self.returncode = -15


def sdk_spec(argv) -> tuple[dict, list[str]]:
    """The --sdk session spec and the claude path after `--` of an attach argv (local, or the remote ssh string)."""
    argv = list(argv)
    if argv and argv[0] == "ssh":
        argv = shlex.split(argv[-1].split(" exec ", 1)[1])
    i = argv.index("--sdk")
    return json.loads(argv[i + 1]), argv[argv.index("--", i) + 1:]


def patch(monkeypatch, cls, spawned: list | None = None, on_write=None, lines=None):
    """Worker class cls starts through the real detached SDK start: no reattach, no MCP file written, _spawn checks
    the CLI guard, records the argv (spawned) and gives an AttachProc."""
    from aetheris import workers

    async def no_reattach(self):
        return False

    async def no_write(self):
        return None

    async def spawn(self, argv, cwd, env):
        workers.assert_no_cli(argv)
        if spawned is not None:
            spawned.append(list(argv))
        self.proc = AttachProc(lines, on_write)
    monkeypatch.setattr(cls, "reattach", no_reattach)
    monkeypatch.setattr(cls, "_write_mcp_cfg", no_write)
    monkeypatch.setattr(cls, "_spawn", spawn)
