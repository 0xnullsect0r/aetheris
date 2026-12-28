"""Claude Code workers on the subscription (the `claude` CLI), one long-lived process per worker.

Each worker speaks stream-json on stdin/stdout, so the owner's messages can be fed in at any time. Output goes to
a `sink` (set by the bot), which shows it in the project thread only once the owner opened that thread. Sessions are resumable: if the
process dies or Aetheris restarts, the next message starts it again with --resume.
"""
import asyncio
import json
import shlex
import re
import logging
import os
import secrets
import time
import uuid
from pathlib import Path

from . import app_hub, app_stream, config, db, prompts

log = logging.getLogger("aetheris.workers")
QUICK_EXIT_S = 30  # a nonzero exit this soon after start is a launch failure: restart automatically


class RepoMissing(RuntimeError):
    """On the standby: the worker's repo wasn't copied there (missing or empty), so it can't start there."""


class Archived(RuntimeError):
    """The worker's project is archived: it may not run (nothing starts, resumes or messages it) until restored."""


def is_archived(project: str) -> bool:
    """Archived = the project's state is 'done' (the app's Archive, Aetheris's mark done)."""
    from . import threads
    st = ((db.kv_get("project_state", {}) or {}).get(threads.canonical(project)) or {}).get("state")
    return st == "done"

class Sink:
    """Interface the bot implements."""
    async def worker_text(self, w: "Worker", text: str): ...
    async def worker_tools(self, w: "Worker", lines: list[str]): ...
    async def worker_result(self, w: "Worker", result: str, cost: float): ...
    async def worker_exit(self, w: "Worker", rc: int, err: str): ...
    async def worker_system_note(self, w: "Worker", text: str): ...


def _tool_line(block: dict) -> str:
    name = block.get("name", "?")
    inp = block.get("input") or {}
    if name == "Bash":
        arg = inp.get("description") or inp.get("command", "")
    elif name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        arg = inp.get("file_path", "")
        arg = config.tilde(arg)
    elif name in ("Grep", "Glob"):
        arg = inp.get("pattern", "")
    elif name in ("WebFetch", "WebSearch"):
        arg = inp.get("url") or inp.get("query", "")
    elif name == "TodoWrite":
        todos = inp.get("todos") or []
        act = [t.get("content", "") for t in todos if t.get("status") == "in_progress"]
        arg = ("now: " + act[0]) if act else f"{len(todos)} todos"
    elif name.startswith("mcp__aetheris__"):
        return ""  # surfaced separately
    else:
        arg = json.dumps(inp)[:80]
    arg = " ".join(str(arg).split())
    return f"`{name}` {arg[:110]}"


OPEN = ("stopped", "gone")  # statuses of closed workers; everything else is an open worker record


def norm_cwd(cwd: str) -> str:
    return os.path.normpath(config.expand(cwd)) if cwd else ""


def canonical_row(rows):
    """The one worker a repo keeps: among the open records, the newest one with real work (finished turns), else
    the newest that was ever launched (has a session), else the newest. Older/empty duplicates are superseded."""
    rows = [r for r in rows if r["status"] not in OPEN]
    if not rows:
        return None
    worked = [r for r in rows if r["turns"]]
    started = [r for r in rows if r["status"] != "new"]
    return max(worked or started or rows, key=lambda r: r["created"] or 0)


def resumable_row(rows):
    """The record a message to this thread/project goes to: the canonical open one, unless the owner hard-stopped
    an agent there after it was created (KV_OWNER_STOPPED): writing to it resumes that same session."""
    r = canonical_row(rows)
    marks = owner_stopped()
    stopped = [x for x in rows if x["status"] == "stopped" and x["id"] in marks]
    if not stopped:
        return r
    s = max(stopped, key=lambda x: marks[x["id"]].get("ts", 0))
    if r is None or marks[s["id"]].get("ts", 0) > (r["created"] or 0):
        return s
    return r


_BG_KILLS: set = set()   # host kills of a start the owner's Stop overtook (Worker.send)
KV_OWNER_STOPPED = "owner_stopped"   # wid -> {"ts", "by"}: hard-stopped by the owner, resumes on the owner's message


def owner_stopped() -> dict:
    return db.kv_get(KV_OWNER_STOPPED, {}) or {}


def mark_owner_stopped(wid: str, by: str) -> None:
    m = owner_stopped()
    m[wid] = {"ts": time.time(), "by": by}
    db.kv_set(KV_OWNER_STOPPED, m)


def clear_owner_stopped(wid: str) -> None:
    m = owner_stopped()
    if wid in m:
        m.pop(wid)
        db.kv_set(KV_OWNER_STOPPED, m)


STEP_PERSIST_S = 15
KV_RUNNER_POS = "runner_pos"   # worker id -> [generation, byte offset read] of its detached agent's output


def _backend_value(v) -> str | None:
    b = v.strip().lower() if isinstance(v, str) else ""
    return b if b in ("cli", "sdk") else None


def backend(project: str | None = None) -> str:
    """Workers always run on the Claude Agent SDK (aetheris.worker_sdk) inside the detached runtime. The Claude Code
    CLI backend (`claude -p`) is gone: a config still saying workers.backend: cli (or a cli override) is logged and
    ignored, never honoured."""
    vals = [config.get("workers.backend")]
    ov = config.get("workers.backend_overrides") or {}
    if project and isinstance(ov, dict):
        vals.append(ov.get(project))
    if any(_backend_value(v) == "cli" for v in vals):
        log.warning("workers.backend cli is no longer supported; %s runs on the Agent SDK", project or "workers")
    return "sdk"


class CLIBackendRemoved(RuntimeError):
    """Something tried to start a worker through the Claude Code CLI (`claude -p`): that backend is gone."""


def assert_no_cli(argv) -> None:
    """The guard on every worker spawn: no `claude -p` / `--print` (the SDK drives Claude Code over stream-json,
    never in print mode). Raises CLIBackendRemoved."""
    a = [str(x) for x in (argv or [])]
    joined = " ".join(a)
    for i, x in enumerate(a):
        base = x.rsplit("/", 1)[-1]
        if base == "claude" and any(y in ("-p", "--print") for y in a[i + 1:]):
            raise CLIBackendRemoved(f"refusing to start a worker with the Claude Code CLI: {joined[:200]}")
    if re.search(r"(^|[\s/'\"])claude\s+(-p|--print)(\s|$)", joined):
        raise CLIBackendRemoved(f"refusing to start a worker with the Claude Code CLI: {joined[:200]}")


SDK_START_S = 200   # the detached SDK start: the runner allows the session 150 s to come up, plus the ssh link



def _jsonl(raw) -> dict | None:
    try:
        ev = json.loads(raw)
        return ev if isinstance(ev, dict) else None
    except (ValueError, TypeError):
        return None


def _blocks(ev: dict) -> list:
    c = (ev.get("message") or {}).get("content")
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


def _ts(ev: dict) -> float:
    from datetime import datetime
    t = ev.get("timestamp")
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp() if t else 0.0
    except ValueError:
        return 0.0


class Worker:
    def __init__(self, row):
        self.id: str = row["id"]
        self.project: str = row["project"]
        self.cwd: str = row["cwd"]
        self.kind: str = row["kind"]
        self.session_id: str = row["session_id"]
        self._thread_id: int | None = row["thread_id"]
        self.task: str = row["task"] or ""
        self.turns: int = row["turns"] or 0
        self.proc: asyncio.subprocess.Process | None = None
        self.busy = False
        # A session exists once the process was ever launched (status leaves 'new'), even with 0 finished
        # turns: a restart mid-first-turn must --resume it; --session-id on an existing session exits rc=1.
        self.started_once = bool(row["turns"]) or (row["status"] or "new") != "new"
        keys = row.keys() if hasattr(row, "keys") else []
        self.steps = (row["steps"] if "steps" in keys else 0) or 0
        self.last_step = (row["last_step"] if "last_step" in keys else "") or ""
        self.turn_steps = 0
        self.started_at = 0.0
        self.last_input: str | None = None  # last message sent, re-sent if the process dies right at start
        self.last_images: list[str] | None = None   # its attachment ids
        self._quick_retries = 0
        self._reader: asyncio.Task | None = None
        self._tool_buf: list[str] = []
        self._last_flush = time.time()
        self.extra_dirs: list[str] = []
        self.last_activity = time.time()
        self.bg_waiting: list[str] = []   # background shells still running between turns (bgprobe)
        self.bg_checked = 0.0
        self._app: app_stream.WorkerStream | None = None   # the app's view of this worker (app_stream)

    def wh(self) -> tuple[str, str]:
        """(ssh target, Aetheris checkout) of the host this agent runs on (aetheris.placement; the default host =
        config.WORKER_HOST / REMOTE_AETHERIS_DIR, which follow failover)."""
        from . import placement
        return placement.target_of(self)

    def _on(self) -> dict:
        """host.sh / host.argv kwargs for this agent's host: none on the default host (calls stay as they were)."""
        from . import placement
        return {} if placement.on_default(self) else {"target": self.wh()[0]}

    def _app_state(self) -> None:
        s = app_stream.worker_stream(self)
        if s:
            s.state_changed()

    def scope(self) -> str:
        from . import threads
        return threads.canonical(self.project)

    def note_step(self, what: str, force: bool = False) -> None:
        """Real activity, visible while a turn runs ('turns' only counts finished turns, so a long turn read 0):
        total steps, the last one and when; persisted at most every STEP_PERSIST_S."""
        self.steps = getattr(self, "steps", 0) + 1
        self.turn_steps = getattr(self, "turn_steps", 0) + 1
        self.last_step = what
        now = time.time()
        if force or now - getattr(self, "_step_saved", 0) > STEP_PERSIST_S:
            self._step_saved = now
            db.ex("UPDATE workers SET steps=?, last_activity=?, last_step=? WHERE id=?", self.steps, now,
                  what[:200], self.id)

    def activity(self) -> str:
        """'N steps this turn, last 3 min ago: <what>' for views, digests and thread notes."""
        ago = int((time.time() - (self.last_activity or time.time())) / 60)
        last = getattr(self, "last_step", "") or ""
        return (f"{getattr(self, 'turn_steps', 0)} steps this turn, last activity {ago} min ago"
                + (f": {last[:100]}" if last else ""))

    @property
    def thread_id(self) -> int | None:
        """The worker's Discord thread, read from the DB (like status), so re-attaching a running worker to another
        thread takes effect at once, without a restart that would cut its turn off."""
        r = db.one("SELECT thread_id FROM workers WHERE id=?", self.id)
        return r["thread_id"] if r else self._thread_id

    @thread_id.setter
    def thread_id(self, v: int | None) -> None:
        self._thread_id = v
        db.ex("UPDATE workers SET thread_id=? WHERE id=?", v, self.id)

    @property
    def status(self) -> str:
        r = db.one("SELECT status FROM workers WHERE id=?", self.id)
        return r["status"] if r else "gone"

    def set_status(self, s: str):
        db.ex("UPDATE workers SET status=? WHERE id=?", s, self.id)
        self._app_state()

    def proc_alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def live_state(self, sessions: set | None = None) -> str:
        """What is really happening, not what the DB says. sessions = claude session ids running on the worker
        host (None = host not checked). -> running (a turn in flight here) | orphaned (its session still runs on
        the host but is cut off from us by a restart: output lost) | idle (process up, between turns) |
        suspended (no process, resumable) | stopped (deliberately) | unknown (host not checked, no process)."""
        if self.busy:
            return "running"
        if self.proc_alive():
            return "idle"
        if sessions and self.session_id in sessions:
            return "orphaned"
        if self.status in ("stopped", "gone"):
            return "stopped"
        return "suspended" if sessions is not None else "unknown"

    def active(self, sessions: set | None = None) -> bool:
        """Actively working right now: a turn in flight here, or its session still running on the worker host."""
        return self.live_state(sessions) in ("running", "orphaned")

    def line(self, sessions: set | None = None, state: str | None = None) -> str:
        r = db.one("SELECT * FROM workers WHERE id=?", self.id)
        live = state or self.live_state(sessions)
        last = " ".join((r["last_result"] or "").split())[:160]
        act = f", {self.activity()}" if live.startswith("running") else ""
        return (f"{self.id} [{self.kind}] {self.project} ({config.tilde(self.cwd)}) — {live}, "
                f"{r['turns']} turns, {self.steps} steps{act}, thread_id {self.thread_id} — task: {self.task[:80]}"
                + (f" — last: {last}" if last else ""))

    # ---- process
    def _mcp_cfg_dict(self) -> dict:
        if self.wh()[0]:
            py, root = f"{self.wh()[1]}/.venv/bin/python", self.wh()[1]
        else:
            py, root = os.sys.executable, str(Path(__file__).resolve().parent.parent)
        feats = [f for f, on in (("ssh", config.enabled("ssh")), ("sunshine", config.enabled("sunshine"))) if on]
        env = {"AETHERIS_WORKER_ID": self.id, "AETHERIS_API_PORT": str(config.API_PORT), "PYTHONPATH": root,
               "AETHERIS_OWNER": config.OWNER, "AETHERIS_NAME": config.NAME, "AETHERIS_MCP_FEATURES": ",".join(feats)}
        if config.WORKER_API_URL:
            env["AETHERIS_API_URL"] = config.WORKER_API_URL
        if config.API_TOKEN:
            env["AETHERIS_API_TOKEN"] = config.API_TOKEN
        servers = {"aetheris": {"command": py, "args": ["-m", "aetheris.worker_mcp"], "env": env}}
        dm = config.get("workers.desktop_mcp") or {}
        if self.kind == "builder" and dm.get("enabled") and dm.get("command"):
            # optional desktop-control MCP for builders (e.g. kwin-mcp via deploy/kwin-mcp-aetheris)
            servers[dm.get("name") or "desktop"] = {"command": config.expand(dm["command"]),
                                                    "args": [str(x) for x in dm.get("args") or []]}
        return {"mcpServers": servers}

    def hook_settings(self, mcp_path: str) -> dict:
        """Claude Code settings for this worker's session (--settings): the PreToolUse guest-policy hook. It reads
        the API address and token from the worker's MCP config file, so no secret is on a command line."""
        if self.wh()[0]:
            py, root = f"{self.wh()[1]}/.venv/bin/python", self.wh()[1]
        else:
            py, root = os.sys.executable, str(Path(__file__).resolve().parent.parent)
        cmd = " ".join(shlex.quote(x) for x in (py, f"{root}/scripts/hooks/guest_policy.py", "--mcp-config",
                                                 mcp_path))
        return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                                      "timeout": 20}]}]}}

    def _mcp_config(self) -> str:
        p = config.WORK / f"{self.id}-mcp.json"
        p.write_text(json.dumps(self._mcp_cfg_dict()))
        if self.wh()[0]:
            return f"/tmp/aetheris-{self.id}-mcp.json"  # written remotely in ensure_running
        return str(p)

    def stop_relay(self) -> None:
        """End the session-log relay of this worker (it was orphaned; now we run it ourselves again). Left running,
        the tail repeats every event the new process prints: every message showed twice."""
        p = getattr(self, "_relay_proc", None)
        if p is not None and p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass
        t = getattr(self, "_relay_task", None)
        if t is not None and not t.done():
            t.cancel()

    def _seen(self, ev: dict) -> bool:
        """True when this event (by uuid) was already handled: live output and a session-log relay never both
        reach the thread/app."""
        uid = ev.get("uuid")
        if not uid or ev.get("type") == "stream_event":
            return False
        seen = self.__dict__.setdefault("_seen_uuids", {})
        if uid in seen:
            return True
        seen[uid] = True
        if len(seen) > 2000:
            for k in list(seen)[:1000]:
                seen.pop(k, None)
        return False

    def detached(self) -> bool:
        """This worker runs under the detached runtime (aetheris.agent_runner): its process outlives our link. On
        either backend: an SDK session runs inside the runner on the worker host (aetheris.worker_sdk.host_serve)."""
        return True   # always: SDK sessions run inside the detached runtime (they outlive our restarts)

    def _host_id(self) -> str:
        """This agent's worker host id (aetheris.placement; "" = the default host)."""
        try:
            from . import placement
            return "" if placement.on_default(self) else placement.host_id(self)
        except Exception:
            return ""

    def _runner_py(self) -> tuple[str, str]:
        if self.wh()[0]:
            return f"{self.wh()[1]}/.venv/bin/python", self.wh()[1]
        return os.sys.executable, str(Path(__file__).resolve().parent.parent)

    def _runner_pos(self) -> tuple[str, int]:
        pos = (db.kv_get(KV_RUNNER_POS, {}) or {}).get(self.id) or ["", 0]
        return str(pos[0] or ""), int(pos[1] or 0)

    def _save_pos(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - getattr(self, "_pos_saved", 0) < 3:
            return
        self._pos_saved = now
        allp = db.kv_get(KV_RUNNER_POS, {}) or {}
        allp[self.id] = [getattr(self, "_rt_gen", ""), getattr(self, "_rt_offset", 0)]
        db.kv_set(KV_RUNNER_POS, allp)

    async def runner(self, op: str, timeout: int = 40) -> dict:
        """agent_runner stop|status on the worker host -> its JSON ({} when it couldn't be reached)."""
        from . import host
        py, root = self._runner_py()
        rc, out = await host.sh(f"PYTHONPATH={shlex.quote(root)} {shlex.quote(py)} -m aetheris.agent_runner {op} "
                                f"{shlex.quote(self.id)}", timeout, **self._on())
        for line in reversed((out or "").splitlines()):
            try:
                return json.loads(line)
            except ValueError:
                continue
        return {}

    def _attach_argv(self, env: dict, attach_only: bool = False,
                     sdk: dict | None = None) -> tuple[list[str], str | None]:
        """argv of the attach process (ssh to the worker host, or local): starts the agent detached unless it runs
        already (attach_only: never start it), then streams its output from where we stopped reading. sdk: the
        Agent SDK session spec (worker_sdk.spec_for): the runner runs that session instead of the claude argv."""
        gen, off = getattr(self, "_rt_gen", "") or "", int(getattr(self, "_rt_offset", 0) or 0)
        if not gen:
            gen, off = self._runner_pos()
        py, root = self._runner_py()
        tail = [py, "-m", "aetheris.agent_runner", "attach", self.id, gen or "-", str(off)]
        if not attach_only and sdk is not None:
            tail += ["--reap", self.session_id, "--sdk", json.dumps(sdk, separators=(",", ":")), "--",
                     "claude" if self.wh()[0] else str(config.CLAUDE_BIN)]
        elif not attach_only:
            raise CLIBackendRemoved("workers start only on the Agent SDK (no claude CLI argv)")
        if self.wh()[0]:
            from . import failover, placement
            q = shlex.quote(self.cwd)
            mk = (f"{{ test -d {q} || {{ echo 'aetheris: this repo is not on the standby host' >&2; exit 3; }}; }}"
                  if failover.on_standby() and placement.on_default(self) else f"mkdir -p {q}")
            pre = "" if attach_only else f"{mk} && cd {q} && "   # the MCP config is written first (_write_mcp_cfg)
            remote = (pre + f"PATH=$HOME/.local/bin:$PATH MCP_TOOL_TIMEOUT={env['MCP_TOOL_TIMEOUT']} "
                      f"AETHERIS_AGENT_LIMITS={shlex.quote(agent_limits_json(self._host_id()))} "
                      f"AETHERIS_WORKER_ID={shlex.quote(self.id)} PYTHONPATH={shlex.quote(root)} exec "
                      + " ".join(shlex.quote(c) for c in tail))
            ka = int(config.get("workers.ssh_keepalive_s") or 15)
            kc = int(config.get("workers.ssh_keepalive_count") or 4)
            return (["ssh", "-o", "BatchMode=yes", "-o", f"ServerAliveInterval={ka}", "-o", f"ServerAliveCountMax={kc}",
                     "-o", "ConnectTimeout=30", "-o", "TCPKeepAlive=yes", self.wh()[0], remote], None)
        Path(self.cwd).mkdir(parents=True, exist_ok=True)
        env["PYTHONPATH"] = root
        env["AETHERIS_AGENT_LIMITS"] = agent_limits_json(self._host_id())
        return tail, self.cwd

    def mcp_cfg_path(self) -> str:
        return f"/tmp/aetheris-{self.id}-mcp.json"

    async def _write_mcp_cfg(self) -> None:
        """Write the agent's MCP config (it holds the API token) to its file on the agent's host, mode 600, through
        stdin: never on a command line, where any local user could read it from /proc (2026-12-25)."""
        data = json.dumps(self._mcp_cfg_dict()).encode()
        path = self.mcp_cfg_path()
        target = self.wh()[0]
        if not target:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, data)
            finally:
                os.close(fd)
            return
        p = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", target,
            f"umask 077 && cat > {shlex.quote(path)} && chmod 600 {shlex.quote(path)}",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(data), 60)
        if p.returncode != 0:
            raise RuntimeError(f"writing {self.id}'s MCP config on {target} failed: "
                               f"{(err or b'').decode(errors='replace')[:200]}")

    async def _spawn(self, argv: list[str], cwd: str | None, env: dict) -> None:
        assert_no_cli(argv)   # the guard: a worker never starts through `claude -p` again
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, limit=64 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    def _env(self) -> dict:
        env = dict(os.environ)
        env.pop("ANTHROPIC_API_KEY", None)  # workers use the subscription login, never the capped API key
        env["MCP_TOOL_TIMEOUT"] = str(7 * 24 * 3600 * 1000)
        env["AETHERIS_WORKER_ID"] = self.id
        return env

    async def reattach(self) -> bool:
        """Attach to this worker's detached agent if it still runs on the host (after a dropped link or our own
        restart). Never starts one. -> attached.

        The runner's first line is awaited stall.reattach_header_seconds. A host too loaded to answer in time
        (live 12-25: load 150-200, every attach timed out at 60 s, so agents that kept working stayed "orphaned,
        output lost" for hours and the records resync failed them every 5 min) is NOT taken for a dead agent: the
        link is kept, marked busy (assumed mid-turn, so nothing writes a new turn into it or suspends it), and the
        reader applies the header when it comes (late attach: an agent that turns out to be gone ends like any
        exited one and the audit resumes it in the same session). self.orphan_outcome: attached | pending | gone |
        failed (the audit's report and its orphan rule read it)."""
        if not self.detached() or self.proc_alive():
            return self.proc_alive()
        self._reattaching = True
        try:
            return await self._reattach()
        finally:
            self._reattaching = False

    async def _reattach(self) -> bool:
        env = self._env()
        argv, cwd = self._attach_argv(env, attach_only=True)
        wait_s = float(config.get("stall.reattach_header_seconds") or 120)
        h: dict = {}
        timed_out = False
        try:
            await self._spawn(argv, cwd, env)
            head = await asyncio.wait_for(self.proc.stdout.readline(), wait_s)
            h = json.loads(head) if head else {}
        except asyncio.TimeoutError:
            timed_out = True
        except Exception:
            h = {}
        if timed_out and self.proc is not None and self.proc.returncode is None:
            # slow host, live link: keep it; the header is applied by the reader when it arrives
            self.stop_relay()
            self._via_runner = True
            self._expect_header = True
            self._late_attach = True
            self.started_once = True
            self.busy = True
            self.last_activity = time.time()
            self.orphan_outcome = "pending"
            self.set_status("running")
            self._reader = asyncio.create_task(self._read_loop())
            db.audit("aetheris", "runner_reattach_pending", f"{self.id} ({self.project}): no answer from its host in "
                     f"{int(wait_s)} s (loaded?); link kept, its output follows when the host answers")
            return True
        if h.get("type") != "aetheris_runner" or not h.get("alive"):
            if self.proc is not None and self.proc.returncode is None:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            self.proc = None
            self.orphan_outcome = "gone" if h.get("type") == "aetheris_runner" else "failed"
            return False
        self.stop_relay()
        self._on_header(h)
        self._via_runner = True
        self._expect_header = False
        self.started_once = True
        self.last_activity = time.time()   # its silence before this is unknown, not idleness (suspend_idle)
        self.orphan_outcome = "attached"
        _not_interrupted(self.id)
        if h.get("turn_open"):
            self.busy = True
            self.set_status("running")
        else:
            if self.status != "running":
                self.set_status("idle")
            app = app_stream.worker_stream(self)
            if app and app.turn is not None:
                app.on_exit(0)   # the host's turn ended while we were away: the app's open turn ends too
        self._reader = asyncio.create_task(self._read_loop())
        db.audit("aetheris", "runner_reattach", f"{self.id} ({self.project}) gen {h.get('gen')} from byte "
                 f"{h.get('offset')}, turn {'open' if h.get('turn_open') else 'closed'}")
        return True

    def _late_header(self, h: dict) -> int | None:
        """The runner's header of a late attach (reattach timed out waiting for it): the agent's real state now.
        -> the agent's rc when it turned out to be gone (the stream then ends like an exit), else None."""
        self._late_attach = False
        if not h.get("alive"):
            self.orphan_outcome = "gone"
            db.audit("aetheris", "runner_reattach_gone", f"{self.id} ({self.project}): its agent had ended on the "
                     f"host (rc {h.get('rc')}); the audit resumes it in the same session")
            return int(h["rc"]) if isinstance(h.get("rc"), int) else 0
        self.orphan_outcome = "attached"
        _not_interrupted(self.id)
        self.last_activity = time.time()
        if h.get("turn_open"):
            self.busy = True
            self.set_status("running")
        else:
            self.busy = False
            self.set_status("idle")
        db.audit("aetheris", "runner_reattach", f"{self.id} ({self.project}) gen {h.get('gen')} from byte "
                 f"{h.get('offset')}, turn {'open' if h.get('turn_open') else 'closed'} (late: the host was slow)")
        return None

    def _on_header(self, h: dict) -> None:
        self._rt_gen, self._rt_offset = str(h.get("gen") or ""), int(h.get("offset") or 0)
        if "sdk" in h:   # what the running agent is (an SDK session interrupts through its control channel)
            self.backend = "sdk" if h.get("sdk") else "cli"
        self._save_pos(force=True)

    async def ensure_running(self):
        """Start (or re-attach) the agent unless it runs. One start at a time per worker: two messages that both
        waited for capacity used to start it twice, two readers then fought over one stream (2026-12-24)."""
        lock = self.__dict__.setdefault("_start_lock", asyncio.Lock())
        async with lock:
            return await self._ensure_running()

    async def _ensure_running(self):
        r = self._reader
        if getattr(self, "_ending", False) and r is not None and not r.done():
            # a hard stop just killed the old process: let its reader see it die and finish its exit bookkeeping
            # first (so the dead process is never written to, and its exit is never taken for the new one's)
            await asyncio.wait({r}, timeout=5)
        if self.proc and self.proc.returncode is None:
            return
        if is_archived(self.project):     # second gate: nothing starts an archived project's agent
            raise Archived(f"{self.project} is archived: its agent can't run until the project is restored")
        if not (self.proc and self.proc.returncode is None):
            from . import enforce
            enforce.check_agent_start(self.project, self.id)   # the owner's "only these agents" rule
        from . import placement
        if placement.moving(self.id):     # its session and repo are being copied: no start on either host
            raise RuntimeError(f"{self.id} is being moved to {placement.moving(self.id)}; try again in a minute")
        self._ending = False
        if self.detached() and await self.reattach():
            return   # its agent was still running on the host (a dropped link, our restart): attached again
        kills = getattr(self, "_kills", 0)
        await manager.capacity_wait(self)
        try:
            from . import hold
            if getattr(self, "_kills", 0) != kills:
                raise hold.Held(f"{self.project}'s agent ({self.id}) was stopped by the owner while it waited to start")
            # the wait for capacity can be long: a Stop/hold pressed meanwhile wins (the owner's own message,
            # under hold.owner_override, still passes)
            hold.check(f"starting {self.project}'s agent ({self.id})")
            await self._start()
        finally:
            manager.release(self)

    async def _start(self):
        self.stop_relay()
        env = self._env()
        if self.detached():
            if self.wh()[0]:
                from . import failover, placement
                if failover.on_standby() and placement.on_default(self):
                    q = shlex.quote(self.cwd)
                    rc_, out_ = await failover.ssh(self.wh()[0], f"test -d {q} && [ -n \"$(ls -A {q} 2>/dev/null)\" ] "
                                                                        "&& echo present || echo missing", 30)
                    if "missing" in (out_ or ""):
                        db.audit("aetheris", "worker_repo_missing", f"{self.id} ({self.project}): {self.cwd}")
                        raise RepoMissing(f"{self.project}'s repo ({config.tilde(self.cwd)}) isn't on the standby host "
                                          f"(missing or empty there), so its agent can't run until "
                                          f"{config.WORKSTATION} is back (the work there is untouched)")
            await self._start_sdk_detached(env)   # raises when it can't start: no CLI fallback
            return

    async def _start_sdk_detached(self, env: dict) -> bool:
        """workers.backend: sdk under the detached runtime: the runner on the worker host runs the SDK session
        (worker_sdk.host_serve), so it outlives our link and our restarts like a CLI agent. The runner's header is
        read here: an SDK that can't start there (not installed, the session failed) -> audit worker_sdk_start_failed
        and raise (there is no CLI fallback any more)."""
        from . import governor, worker_sdk
        h: dict = {}
        try:
            sysp = (prompts.planner_prompt(str(Path(self.cwd) / "PLAN.md")) if self.kind == "planner"
                    else prompts.builder_prompt())
            model = governor.builder_model(self.kind, self.project) or config.WORKER_MODEL
            mcp = self._mcp_config()   # a file path (remote: written by the attach prefix): no token on argv
            settings = (json.dumps(self.hook_settings(mcp), separators=(",", ":"))
                        if config.get("groups.hook", True) else None)
            spec = worker_sdk.spec_for(self, model, sysp, mcp, settings, self.started_once, app_hub.enabled())
            await self._write_mcp_cfg()
            argv, cwd = self._attach_argv(env, sdk=spec)
            await self._spawn(argv, cwd, env)

            async def header() -> dict:
                for _ in range(20):   # skip anything a login shell might print before the runner's header
                    raw = await self.proc.stdout.readline()
                    if not raw:
                        return {}
                    ev = _jsonl(raw)
                    if ev and ev.get("type") == "aetheris_runner":
                        return ev
                return {}
            try:
                h = await asyncio.wait_for(header(), SDK_START_S)
            except asyncio.TimeoutError:
                await self.runner("stop", 40)   # it may still be coming up: never leave a half-started runner
                raise RuntimeError(f"the runner gave no answer in {SDK_START_S}s")
            if not h.get("alive"):
                err = h.get("error") or ""
                if not err and self.proc.stderr:
                    try:
                        err = (await asyncio.wait_for(self.proc.stderr.read(), 5)).decode(errors="replace")
                    except Exception:
                        pass
                raise RuntimeError((err or "the runner did not start it").strip()[-300:])
        except Exception as e:
            p = self.proc
            if p is not None and p.returncode is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
            self.proc = None
            db.audit("aetheris", "worker_sdk_start_failed", f"{self.id}: {type(e).__name__}: {e}"[:300])
            log.error("worker %s: Agent SDK start failed: %s", self.id, e)
            if isinstance(e, (RepoMissing, CLIBackendRemoved)):
                raise
            raise RuntimeError(f"{self.project}'s agent ({self.id}) could not start on the Agent SDK: "
                               f"{type(e).__name__}: {e}"[:400]) from e
        self._via_runner = True
        self._expect_header = False
        self.backend = "sdk"
        self._on_header(h)   # an agent that already ran (a race with another start) keeps what it is
        self.started_once = True
        self.started_at = time.time()
        self._reader = asyncio.create_task(self._read_loop())
        if h.get("turn_open"):
            self.busy = True
            self.set_status("running")
        else:
            self.set_status("idle")
        log.info("worker %s started detached on the Agent SDK pid=%s", self.id, self.proc.pid)
        return True

    async def _start_sdk(self) -> bool:
        """workers.backend: sdk — the session through the Agent SDK (aetheris.worker_sdk); False = use the CLI."""
        from . import governor, worker_sdk
        try:
            if not worker_sdk.available():
                raise RuntimeError("claude-agent-sdk is not installed")
            env = self._env()
            prefix = None
            if self.wh()[0]:
                from . import failover, placement
                q = shlex.quote(self.cwd)
                standby = failover.on_standby() and placement.on_default(self)
                if standby:
                    # same check as the CLI path: a repo missing (or empty) on the standby can't run there
                    rc_, out_ = await failover.ssh(self.wh()[0], f"test -d {q} && [ -n \"$(ls -A {q} "
                                                                  "2>/dev/null)\" ] && echo present || echo missing", 30)
                    if "missing" in (out_ or ""):
                        db.audit("aetheris", "worker_repo_missing", f"{self.id} ({self.project}): {self.cwd}")
                        raise RepoMissing(f"{self.project}'s repo ({config.tilde(self.cwd)}) isn't on the standby "
                                          f"host (missing or empty there), so its agent can't run until "
                                          f"{config.WORKSTATION} is back (the work there is untouched)")
                # never create an empty repo directory on the standby (it would look like the work is gone)
                mk = (f"{{ test -d {q} || {{ echo 'aetheris: this repo is not on the standby host' >&2; exit 3; }}; }}"
                      if standby else f"mkdir -p {q}")
                prefix = (f"{reap_cmd(self.session_id)}; {mk} && "
                          f"cd {q} && PATH=$HOME/.local/bin:$PATH MCP_TOOL_TIMEOUT={env['MCP_TOOL_TIMEOUT']} "
                          f"AETHERIS_WORKER_ID={shlex.quote(self.id)}")
            else:
                Path(self.cwd).mkdir(parents=True, exist_ok=True)
            sysp = (prompts.planner_prompt(str(Path(self.cwd) / "PLAN.md")) if self.kind == "planner"
                    else prompts.builder_prompt())
            model = governor.builder_model(self.kind, self.project) or config.WORKER_MODEL
            settings = (json.dumps(self.hook_settings(self._mcp_config()), separators=(",", ":"))
                        if config.get("groups.hook", True) else None)
            opts = worker_sdk.options_for(self, model, sysp, self.mcp_cfg_path(), settings,   # a path: no token on argv
                                          self.started_once, worker_sdk.wrapper(self, prefix),
                                          None if self.wh()[0] else self.cwd, env, app_hub.enabled())
            await self._write_mcp_cfg()
            self.proc = await worker_sdk.SDKProcess.start(opts)
        except RepoMissing:
            raise   # not an SDK problem: the CLI would hit the same missing repo, so no fallback
        except Exception as e:
            db.audit("aetheris", "worker_sdk_start_failed", f"{self.id}: {type(e).__name__}: {e}"[:300])
            raise RuntimeError(f"{self.id} could not start on the Agent SDK: {type(e).__name__}: {e}"[:400]) from e
        self.backend = "sdk"
        self._via_runner = False
        self._expect_header = False
        self.started_once = True
        self.started_at = time.time()
        self._reader = asyncio.create_task(self._read_loop())
        self.set_status("idle")
        log.info("worker %s started on the Agent SDK pid=%s", self.id, self.proc.pid)
        return True

    async def send(self, text: str, images: list[str] | None = None):
        """images: attachment ids, sent as image blocks of this stream-json user message (after the text).
        Raises Archived when the project is archived (restore it first)."""
        if is_archived(self.project):
            raise Archived(f"{self.project} is archived: its agent can't run until the project is restored")
        from . import hold
        hold.check(f"sending {self.project}'s agent ({self.id}) a turn")
        from . import groups
        room = groups.ROOM_SEND.get()
        if not room:
            rt = _room_turn(self.id)
            if rt and (self.busy or getattr(self, "_room_sending", False)):
                # it is answering a group room message: anything else waits for that turn to end, so the room
                # never sees a reply to a private message (groups.flush delivers it)
                groups.defer(self, text, images, app_hub.ORIGIN.get())
                return
            if rt and app_hub.ORIGIN.get() in ("app", "discord", "voice"):
                groups.close_stale(self)   # a room turn left open (no process ran it to the end): the owner takes over
            elif rt:
                room = True   # a re-send or resume of the room turn itself (quick restart, the proactive loop)
        app = app_stream.worker_stream(self)
        if app:
            app.on_send(text, begin=False)   # the input now (unless the app echoed it); turn_start once it runs
        self.turn_steps = 0
        queued = [] if room else manager.take_queued(self.id)   # owner tasks never ride along in a room turn
        if queued:  # tasks parked while this worker was busy elsewhere (e.g. an orphaned session) ride along
            text += "\n\n" + "\n\n".join(f"({config.NAME}) Additional task queued for you while you were busy, "
                                         f"do it after the above:\n{q}" for q in queued)
        kills = getattr(self, "_kills", 0)
        try:
            await self.ensure_running()
            hold.check(f"sending {self.project}'s agent ({self.id}) a turn")   # a Stop pressed while it started
        except BaseException as e:
            if app:
                app.fail_start("stopped" if isinstance(e, (hold.Held, asyncio.CancelledError)) else str(e))
            raise
        if getattr(self, "_kills", 0) != kills:
            if app:
                app.fail_start("stopped")
            # hard-stopped by the owner while this send was starting it: the Stop wins (never undone by a start
            # that was already in flight); the owner's next message resumes it
            if self.proc_alive() or self.status != "stopped":   # a process started after the kill: it dies too
                self.kill_now((owner_stopped().get(self.id) or {}).get("by", "owner"))
                t = asyncio.ensure_future(self.kill_on_host())
                _BG_KILLS.add(t)
                t.add_done_callback(_BG_KILLS.discard)
            raise hold.Held(f"{self.project}'s agent ({self.id}) was stopped by the owner while it was starting")
        content = [{"type": "text", "text": text}] if text.strip() else []
        if images:
            from . import attachments
            metas = [m for m in (attachments.get(a) for a in images) if m]
            blocks = await asyncio.to_thread(attachments.model_blocks, [m["id"] for m in metas])
            if blocks:
                content.append({"type": "text", "text": attachments.note(metas)})
                content += blocks
        if not content:
            content = [{"type": "text", "text": text or "(empty message)"}]
        msg = {"type": "user", "message": {"role": "user", "content": content}}
        if app:
            app.begin()   # the agent runs: now the turn starts (never for a start that failed)
        self.last_input, self.last_images = text, list(images or []) or None
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self.proc.stdin.drain()
        self.busy = True
        self.set_status("running")
        clear_owner_stopped(self.id)   # resumed (an owner hard stop holds only until someone writes to it)
        db.audit("aetheris", "worker_send", f"{self.id}: {text[:300]}")

    async def _end_detached(self) -> None:
        """End the detached agent on its host (closing our link never does)."""
        if not self.detached() and not getattr(self, "_via_runner", False):
            return
        self._ending = True
        try:
            await self.runner("stop", 40)
        except Exception:
            log.exception("worker %s: stopping its detached agent failed", self.id)

    async def stop(self):
        self.stop_relay()
        self._ending = True
        await self._end_detached()
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.terminate()
                try:
                    await asyncio.wait_for(self.proc.wait(), 10)
                except asyncio.TimeoutError:
                    self.proc.kill()
        self.busy = False
        self.set_status("stopped")
        db.kv_set("last_deliberate_stop", time.time())  # the proactive loop never auto-resumes these

    async def suspend(self):
        """Free the process while idle; the session resumes on the next message (status 'suspended')."""
        if self.proc and self.proc.returncode is None and not self.busy:
            await self._end_detached()
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 10)
            except Exception:
                self.proc.terminate()
            self.set_status("suspended")
            log.info("worker %s suspended (idle)", self.id)

    async def halt(self, why: str) -> None:
        """Make sure nothing of this worker runs: cut a turn in flight, end the output relay, end our process and
        any copy of its session still running on the worker host (e.g. orphaned by a restart). Status suspended:
        restoring the project resumes the same session."""
        from . import host
        self.stop_relay()
        await self._end_detached()
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
        self.busy = False
        try:
            await host.sh(reap_cmd(self.session_id, wid=self.id), 30, **self._on())
        except Exception:
            log.exception("worker %s: reaping its session on the host failed", self.id)
        self.set_status("suspended")
        self._app_state()
        db.audit("aetheris", "worker_halt", f"{self.id} ({self.project}): {why}"[:300])

    def kill_now(self, by: str = "owner") -> list[int]:
        """The owner's hard Stop, local half (synchronous, instant): status 'stopped' at once (marked owner-stopped:
        only the owner's next message resumes the same session; the proactive loop, limbo and failover never
        restart a stopped agent), busy off, the session-log relay ended, and our own process plus every process
        under it SIGKILLed (no TERM wait, no SDK interrupt that keeps the process). The host half is
        kill_on_host. -> pids killed here."""
        from . import safe_kill
        self._ending = True        # the reader's exit path: no quick restart, no crash event, no relink
        self._kills = getattr(self, "_kills", 0) + 1   # a send that was starting it meanwhile gives up (send)
        app = app_stream.worker_stream(self)
        if app:
            app.interrupted = True
        was_busy, self.busy = self.busy, False
        self.set_status("stopped")
        mark_owner_stopped(self.id, by)
        db.kv_set("last_deliberate_stop", time.time())
        self.stop_relay()
        killed: list[int] = []
        p = self.proc
        if p is not None and p.returncode is None:
            pid = getattr(p, "pid", None)
            if isinstance(pid, int) and pid > 1:
                try:
                    killed = safe_kill.kill_tree(pid)
                except Exception:
                    log.exception("worker %s: killing its process tree failed", self.id)
            try:
                p.kill()
            except (ProcessLookupError, OSError):
                pass
        if was_busy:
            try:
                from . import groups
                groups.on_worker_exit(self)   # a room turn cut off: the room is told
            except Exception:
                log.exception("room turn exit of %s", self.id)
        r = self._reader
        if app and (r is None or r.done()):
            app.on_exit(-9)   # no reader will see this process die: close the app's open turn here
        self._app_state()
        return killed

    async def kill_on_host(self) -> dict:
        """The owner's hard Stop, host half: SIGKILL the detached agent's whole tree on the worker host
        (agent_runner kill), then SIGKILL every claude process still holding this session there, with all its
        children (reap_cmd hard). -> {"runner": runner JSON, "reap": shell output}."""
        from . import host
        res: dict = {}
        if self.detached() or getattr(self, "_via_runner", False):
            res["runner"] = await self.runner("kill", 30)
            if "killed" not in (res["runner"] or {}):   # an older checkout on the host without `kill`
                res["runner"] = await self.runner("stop", 40)
        rc, out = await host.sh(reap_cmd(self.session_id, hard=True, wid=self.id), 30, **self._on())
        res["reap"] = (out or "").strip()[-300:]
        return res

    async def interrupt(self):
        """Hard stop of the current turn; the session can be resumed with the next message."""
        app = app_stream.worker_stream(self)
        if app:
            app.interrupted = True
        if (getattr(self, "_via_runner", False) and getattr(self, "backend", "cli") == "sdk"
                and self.proc is not None and self.proc.returncode is None):
            try:   # a detached SDK session: its runner ends the turn through the SDK and keeps the process
                from . import worker_sdk
                self.proc.stdin.write((json.dumps(worker_sdk.INTERRUPT) + "\n").encode())
                await self.proc.stdin.drain()
                self.busy = False
                self.set_status("idle")
                db.audit("aetheris", "worker_interrupt", f"{self.id} (sdk, detached)")
                return
            except Exception:
                log.exception("worker %s: detached SDK interrupt failed; ending the process", self.id)
        if self.proc is not None and hasattr(self.proc, "interrupt") and self.proc.returncode is None:
            try:   # the Agent SDK ends the turn and keeps the process
                await self.proc.interrupt()
                self.busy = False
                self.set_status("idle")
                db.audit("aetheris", "worker_interrupt", f"{self.id} (sdk)")
                return
            except Exception:
                log.exception("worker %s: SDK interrupt failed; ending the process", self.id)
        await self._end_detached()
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
        self.busy = False
        # suspended, not exited: a deliberate interrupt is not a crash for the proactive loop to resume
        self.set_status("suspended")
        db.audit("aetheris", "worker_interrupt", self.id)

    async def _flush_tools(self, force=False):
        if self._tool_buf and (force or time.time() - self._last_flush > 25 or len(self._tool_buf) >= 12):
            lines, self._tool_buf = self._tool_buf, []
            self._last_flush = time.time()
            await manager.sink.worker_tools(self, lines)

    async def _handle_event(self, ev: dict, relayed: bool = False):
        """One stream-json event (or, relayed=True, one line of the session log of a worker orphaned by a restart):
        thread posts, app events, activity and turn bookkeeping."""
        if relayed and self.proc is not None and self.proc.returncode is None:
            return   # our own process prints this session's events: the log relay is stale
        if self._seen(ev):
            return
        t = ev.get("type")
        self.last_activity = time.time()
        if t != "stream_event":
            self._app_state()      # activity: the app's state follows it (sent only when it changes)
        app = app_stream.worker_stream(self)
        if app:
            try:
                app.on_line(ev)
            except Exception:
                log.exception("worker %s app event failed", self.id)
        if t == "stream_event":
            return   # token deltas: only the app uses them
        try:
            if t == "user" and ev.get("isReplay") and not relayed:
                content = (ev.get("message") or {}).get("content")
                text = content if isinstance(content, str) else "\n".join(
                    b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
                _room_replay(self, text)
            elif t == "assistant":
                for b in ev.get("message", {}).get("content", []):
                    if b.get("type") == "text" and b.get("text", "").strip() and \
                            not app_stream.is_placeholder(b["text"]):
                        await self._flush_tools(force=True)
                        self._last_text = b["text"].strip()
                        await manager.sink.worker_text(self, b["text"].strip())
                        self.note_step("wrote: " + " ".join(b["text"].split())[:100])
                    elif b.get("type") == "tool_use":
                        ln = _tool_line(b)
                        if ln:
                            self._tool_buf.append(ln)
                            self.note_step(ln)
                await self._flush_tools()
                msg = ev.get("message") or {}
                if relayed and msg.get("stop_reason") == "end_turn":   # session logs carry no 'result' event
                    res = "\n".join(b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text")
                    if app_stream.is_placeholder(res):
                        res = ""
                    self.turns += 1
                    db.ex("UPDATE workers SET turns=?, last_result=?, steps=?, last_activity=? WHERE id=?",
                          self.turns, res[:4000], self.steps, time.time(), self.id)
                    await manager.sink.worker_result(self, res, 0.0)
                    _room_turn_end(self, res)
            elif t == "result":
                await self._flush_tools(force=True)
                self.busy = False
                self._quick_retries = 0
                self.turns += 1
                cost = float(ev.get("total_cost_usd") or 0)
                res = ev.get("result") or ""
                if app_stream.is_placeholder(res):
                    res = ""   # Claude Code's 'No response requested.' is not a result
                db.ex("UPDATE workers SET turns=?, last_result=?, cost_usd=?, status='idle', steps=?, "
                      "last_activity=? WHERE id=?", self.turns, res[:4000], cost, self.steps, time.time(), self.id)
                self._app_state()
                await manager.sink.worker_result(self, res, cost)
                _room_turn_end(self, res)
        except Exception:
            log.exception("worker %s event handling failed", self.id)

    async def session_log(self) -> str | None:
        """Path of this worker's Claude Code session log on the worker host."""
        from . import host
        if not re.fullmatch(r"[0-9a-f-]{36}", self.session_id or ""):
            return None
        rc, out = await host.sh(f"ls -t ~/.claude/projects/*/{self.session_id}.jsonl 2>/dev/null | head -1", 20,
                                **self._on())
        out = out.strip()
        return out if rc == 0 and out.endswith(".jsonl") else None

    async def relay_orphan(self, catchup_lines: int = 3000) -> str:
        """A restart cut this worker off from us while its process kept running: re-attach its output by tailing
        its session log. First a short catch-up of what happened since the last step we relayed (the persisted
        last_activity), then every new line is handled like the live stream (thread posts, app events, activity,
        end of turn). Runs until the log stops growing for good (the process ended) or the task is cancelled."""
        from . import host
        path = await self.session_log()
        if not path:
            return "no session log"
        r = db.one("SELECT last_activity FROM workers WHERE id=?", self.id)
        since = (r["last_activity"] if r and r["last_activity"] else 0) or 0
        rc, out = await host.sh(f"tail -n {int(catchup_lines)} {shlex.quote(path)}", 60, **self._on())
        new = [e for e in (_jsonl(ln) for ln in out.splitlines()) if e and _ts(e) > since]
        tools = sum(1 for e in new for b in _blocks(e) if b.get("type") == "tool_use")
        texts = [b.get("text", "").strip() for e in new for b in _blocks(e)
                 if e.get("type") == "assistant" and b.get("type") == "text" and b.get("text", "").strip()]
        last_tools = [_tool_line(b) for e in new for b in _blocks(e) if b.get("type") == "tool_use"][-5:]
        note = (f"↩️ Reconnected after a restart. Since the last update: {tools} tool calls"
                + (f"; latest: {'; '.join(x for x in last_tools if x)[:300]}" if last_tools else "")
                + (f"\nLast message: {texts[-1][:600]}" if texts else ""))
        if new:
            await manager.sink.worker_system_note(self, note)
            self.note_step("reconnected: " + (last_tools[-1] if last_tools else "catch-up"), force=True)
        db.audit("aetheris", "orphan_relay", f"{self.id}: re-attached to {path}, catch-up {len(new)} lines")
        # live: follow the log from its current end
        argv = host.argv(f"tail -n 0 -F {shlex.quote(path)}", **self._on())
        proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL,
                                                    stdin=asyncio.subprocess.DEVNULL, limit=1 << 24)
        self._relay_proc = proc
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                ev = _jsonl(raw)
                if ev:
                    await self._handle_event(ev, relayed=True)
        finally:
            if proc.returncode is None:
                proc.kill()
        return "relay ended"

    def relaying(self) -> bool:
        t = getattr(self, "_relay_task", None)
        return bool(t and not t.done())

    async def _read_stream(self, proc) -> tuple[int | None, str, int | None]:
        """Read one process's stream to its end. -> (process rc, stderr tail, the agent's rc from the detached
        runtime's exit line, or None when the stream ended without one: the link dropped)."""
        agent_rc = None
        errors = 0
        while True:
            try:
                raw = await proc.stdout.readline()
                errors = 0
            except RuntimeError as e:
                # another reader already owns this stream (a duplicate start): never spin on it. readline() raises
                # this at once without yielding, so `continue` here starved the whole event loop (2026-12-24)
                log.error("worker %s: a second reader on its stream (%s); this reader stops", self.id, e)
                db.audit("aetheris", "worker_reader_duplicate", f"{self.id}: {e}"[:300])
                return None, "duplicate reader", None
            except Exception as e:  # line too long etc.
                errors += 1
                log.warning("worker %s read error %s", self.id, e)
                if errors >= 50:
                    log.error("worker %s: %d read errors in a row; giving up on this stream", self.id, errors)
                    return None, f"read errors: {e}", None
                await asyncio.sleep(0.05)
                continue
            if not raw:
                break
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                if getattr(self, "_via_runner", False):
                    self._rt_offset = getattr(self, "_rt_offset", 0) + len(raw)
                continue
            if isinstance(ev, dict) and ev.get("type") == "aetheris_runner":
                late = getattr(self, "_late_attach", False)
                if not ev.get("alive") and "offset" not in ev:
                    agent_rc = ev.get("rc")   # the agent ended before this attach: keep our position, use its rc
                    if late:
                        agent_rc = self._late_header(ev)
                    continue
                self._on_header(ev)
                self._expect_header = False
                if late:
                    self._late_header(ev)
                continue
            if isinstance(ev, dict) and ev.get("type") == "aetheris_runner_exit":
                agent_rc = ev.get("rc")
                continue
            if getattr(self, "_via_runner", False):
                self._rt_offset = getattr(self, "_rt_offset", 0) + len(raw)
                self._save_pos(force=ev.get("type") == "result")
            await self._handle_event(ev)
        if getattr(self, "_via_runner", False):
            self._save_pos(force=True)   # the end of a stream is a checkpoint: a relink or restart resumes from here
        rc = await proc.wait()
        err = ""
        if proc.stderr:
            try:
                err = (await asyncio.wait_for(proc.stderr.read(), 2)).decode(errors="replace")[-1500:]
            except Exception:
                pass
        return rc, err, agent_rc

    async def _relink(self) -> bool:
        """The link to a detached agent dropped (ssh died, the host blinked): re-attach while it still runs on the
        host, retrying for workers.reattach_minutes. -> re-attached (self.proc is the new link)."""
        deadline = time.time() + float(config.get("workers.reattach_minutes") or 30) * 60
        delay, tries = 2.0, 0
        while time.time() < deadline and not getattr(self, "_ending", False) and self.status != "stopped":
            tries += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
            st = await self.runner("status", 30)
            if not st:
                continue           # host unreachable: try again
            if not st.get("alive"):
                return False       # the agent itself ended
            env = self._env()
            argv, cwd = self._attach_argv(env, attach_only=True)
            try:
                await self._spawn(argv, cwd, env)
            except Exception:
                continue
            db.audit("aetheris", "runner_relink", f"{self.id} ({self.project}): re-attached after {tries} tries")
            try:
                from . import events
                events.post("relinked", self, "its connection dropped; it kept working on the host and is "
                                               "re-attached")
            except Exception:
                pass
            return True
        return False

    async def _read_loop(self):
        while True:
            proc = self.proc
            assert proc and proc.stdout
            rc, err, agent_rc = await self._read_stream(proc)
            if err == "duplicate reader":
                return            # the other reader owns this stream and its exit bookkeeping
            if not getattr(self, "_via_runner", False) or agent_rc is not None or getattr(self, "_ending", False):
                break
            # the stream ended without the agent's exit line: our link dropped, the agent may still run
            log.warning("worker %s: link to its detached agent dropped (rc=%s); re-attaching", self.id, rc)
            if not await self._relink():
                break
        if getattr(self, "_via_runner", False):
            if agent_rc is not None:
                rc = agent_rc
            elif not getattr(self, "_ending", False):
                rc = 255 if rc in (0, None) else rc
        was_busy, self.busy = self.busy, False
        app = app_stream.worker_stream(self)
        if app:
            app.on_exit(rc)
        # the DB status must say what is true now: no process. Between turns that is 'suspended' (resumes on the
        # next message); mid-turn it is 'exited' (the proactive loop resumes it); a deliberate stop stays stopped.
        if self.status in ("idle", "suspended"):
            self.set_status("suspended")
        elif self.status != "stopped":
            self.set_status("exited")
        log.info("worker %s exited rc=%s", self.id, rc)
        self._app_state()
        from . import hold
        restarting = self.should_quick_restart(rc) and not hold.blocks("restarting a crashed agent")
        if was_busy and not restarting:
            try:
                from . import groups
                groups.on_worker_exit(self)   # a room turn cut off: the room is told
            except Exception:
                log.exception("room turn exit of %s", self.id)
        if rc in (0, -15, 143, None) or getattr(self, "_ending", False):
            return
        log.error("worker %s exited rc=%s after %.0fs; stderr:\n%s", self.id, rc, time.time() - self.started_at,
                  err.strip() or "(empty)")
        if self.should_quick_restart(rc) and not restarting:
            db.audit("aetheris", "quick_restart_held", f"{self.id}: rc={rc}")
        elif restarting:
            self._quick_retries += 1
            # flip --session-id/--resume if the session state disagreed with what we assumed
            if re.search(r"already in use|No conversation found|session.*not found", err, re.I):
                self.started_once = "already in use" in err
            log.warning("worker %s died %.0fs after start; auto-restart %d (resume=%s)", self.id,
                        time.time() - self.started_at, self._quick_retries, self.started_once)
            await asyncio.sleep(2)
            try:
                if was_busy and (self.last_input or self.last_images) and self.status != "stopped":
                    with app_hub.origin("silent"):   # a re-send, not a new message
                        await self.send(self.last_input, images=self.last_images)
                    return
            except Exception:
                log.exception("worker %s auto-restart failed", self.id)
        app_hub.emit(app_hub.project_thread(self.project), "notice",
                     {"text": f"worker {self.id} exited ({rc}). Send a message to resume it.", "level": "warn"})
        try:
            from . import events
            events.worker_exited(self, rc, err, was_busy)
        except Exception:
            log.exception("exit event of %s", self.id)
        await manager.sink.worker_exit(self, rc, err)

    def should_quick_restart(self, rc) -> bool:
        """Auto-restart a worker whose process failed (rc!=0) within QUICK_EXIT_S of starting, at most twice."""
        return (rc not in (0, -15, 143, None) and time.time() - self.started_at < QUICK_EXIT_S
                and self._quick_retries < 2 and self.status != "stopped" and not getattr(self, "_ending", False))


def _not_interrupted(wid: str) -> None:
    """Its agent survived our restart (re-attached): nothing was interrupted, so the loop must not 'resume' it."""
    it = db.kv_get("interrupted_workers", {}) or {}
    if it.pop(wid, None) is not None:
        db.kv_set("interrupted_workers", it)
        db.audit("aetheris", "interrupted_cleared", f"{wid}: re-attached, its agent kept running")


def _room_turn(wid: str):
    try:
        from . import groups
        return groups.room_turn(wid)
    except Exception:
        log.exception("room turn lookup for %s", wid)
        return None


def _room_replay(w: "Worker", text: str) -> None:
    try:
        from . import groups
        groups.on_replay(w, text)
    except Exception:
        log.exception("room replay of %s", w.id)


def _room_turn_end(w: "Worker", res: str) -> None:
    try:
        from . import groups
        groups.on_turn_end(w, res)
    except Exception:
        log.exception("room turn end of %s", w.id)


def reap_cmd(session_id: str, hard: bool = False, wid: str = "") -> str:
    """Shell snippet that ends a session's processes on a host: every `claude` process whose argv holds this session
    id WITH its whole process tree (tool shells, polling loops, a browser it launched, MCP servers), collected
    before anything is signalled (a killed parent's children are re-parented to init and could no longer be
    found). wid also takes every process still carrying AETHERIS_WORKER_ID=<wid> in its environment (one that
    escaped the tree by daemonizing) and SIGKILLs and stops the detached agent's systemd units
    (aetheris-agent-<wid>-*). Never the shell running it or its ancestors. Default: TERM, then KILL what is left
    after up to 5 s; hard=True: SIGKILL at once (the owner's Stop)."""
    sid = re.sub(r"[^0-9a-fA-F-]", "", session_id)
    wid = re.sub(r"[^A-Za-z0-9_-]", "", wid or "")
    if len(sid) < 8:  # never match broadly
        sid = ""
    if len(wid) < 2:
        wid = ""
    if not sid and not wid:
        return "true"
    parts = ["_arx=' '; _a=$$; while [ \"${_a:-0}\" -gt 1 ] 2>/dev/null; do _arx=\"$_arx$_a \"; "
             "_a=$(ps -o ppid= -p $_a 2>/dev/null | tr -d ' '); done",
             "_art() { case \"$_arx\" in *\" $1 \"*) return;; esac; echo $1; "
             "for _c in $(pgrep -P $1); do _art $_c; done; }",
             "_arp="]
    if sid:
        parts.append(f"for _p in $(pgrep -x claude); do grep -qa -- {sid} /proc/$_p/cmdline 2>/dev/null && "
                     f"_arp=\"$_arp $(_art $_p)\"; done")
    if wid:
        parts.append(f"for _e in /proc/[0-9]*/environ; do _p=${{_e#/proc/}}; _p=${{_p%/environ}}; "
                     f"grep -qazx -- AETHERIS_WORKER_ID={wid} $_e 2>/dev/null && _arp=\"$_arp $(_art $_p)\"; done")
    if hard:
        parts.append("[ -n \"$(echo $_arp)\" ] && { echo aetheris-reap -9 $_arp >&2; kill -9 $_arp 2>/dev/null; }")
    else:
        parts.append("[ -n \"$(echo $_arp)\" ] && { echo aetheris-reap $_arp >&2; kill $_arp 2>/dev/null; "
                     "for _i in 1 2 3 4 5 6 7 8 9 10; do _ars=; for _p in $_arp; do "
                     "[ -e /proc/$_p ] && ! grep -q '^State:.*Z' /proc/$_p/status 2>/dev/null && _ars=\"$_ars $_p\"; "
                     "done; [ -z \"$_ars\" ] && break; sleep 0.5; done; "
                     "[ -n \"$_ars\" ] && kill -9 $_ars 2>/dev/null; }")
    if wid:
        parts.append(f"command -v systemctl >/dev/null 2>&1 && {{ systemctl --user kill --signal=SIGKILL "
                     f"'aetheris-agent-{wid}-*' ; systemctl --user stop 'aetheris-agent-{wid}-*' ; }} >/dev/null 2>&1")
    return "; ".join(parts) + "; true"


def _reap_local(session_id: str, wid: str = "") -> None:
    import subprocess
    subprocess.run(["bash", "-c", reap_cmd(session_id, wid=wid)], capture_output=True, timeout=15)


def agent_limits_json(host_id: str | None = None) -> str:
    """workers.limits as the JSON the host's agent_runner reads (AETHERIS_AGENT_LIMITS): the agents' slice and
    per-unit limits (deploy/aetheris-agents.slice). host_id: a workers.hosts entry's own `limits` override these (a
    shared server gets e.g. memory_max 4G so agents can't squeeze its VMs)."""
    lim = config.get("workers.limits")
    lim = dict(lim) if isinstance(lim, dict) else {}
    if host_id:
        h = (config.get("workers.hosts") or {}).get(host_id)
        if isinstance(h, dict) and isinstance(h.get("limits"), dict):
            lim.update(h["limits"])
    else:
        # failed over: the default host's agents run on the standby (the brain VM), which must keep the brain's
        # headroom -> workers.standby.limits override (brain 14G + default 70% slice overcommitted a 23G VM)
        try:
            from . import failover
            sl = config.get("workers.standby.limits") if failover.on_standby() else None
        except Exception:
            sl = None
        if isinstance(sl, dict):
            lim.update(sl)
    return json.dumps(lim, separators=(",", ":"))


def reconcile_archived() -> list[str]:
    """The newer decision wins: a project archived in the thread archive store (threads.ARCHIVE/*.json) whose
    project_state says otherwise is marked done again, unless that state was set AFTER the archive (by anyone: the
    brain restarts projects on the owner's word; taking the store's side killed a restarted agent, 2026-12-25). Written directly (no "archived" notice: it already was). -> project keys fixed."""
    from datetime import datetime
    from . import threads
    store: dict[str, float] = {}
    try:
        files = list(threads.ARCHIVE.glob("*.json")) if threads.ARCHIVE.exists() else []
    except OSError:
        files = []
    for f in files:
        try:
            m = json.loads(f.read_text())["meta"]
            key = threads.canonical(m["project"])
            ts = datetime.fromisoformat(str(m["archived_at"])).timestamp()
        except Exception:
            continue
        store[key] = max(store.get(key, 0.0), ts)
    from . import runstate
    if runstate.enabled():
        return []   # the owner's rule (12-27): nothing archives a project without their recorded approval
    ps = db.kv_get("project_state", {}) or {}
    fixed = []
    for key, ats in sorted(store.items()):
        cur = ps.get(key)
        if not cur or cur.get("state") == "done":
            continue   # never archived by state (a quiet thread closed by auto-archive), or already done
        if float(cur.get("ts") or 0) > ats and cur.get("by") in ("owner", "brain", "app"):
            continue   # set active again after that archive (the owner, or the brain on the owner's word): newer wins
        ps[key] = {**cur, "state": "done", "ts": time.time(), "by": "archive",
                   "note": f"archived in the archive store; project_state said {cur.get('state')}"}
        fixed.append(key)
    if fixed:
        db.kv_set("project_state", ps)
        for key in fixed:
            db.audit("aetheris", "project_reconcile", f"{key}: done (the archive store wins over project_state)")
    return fixed


LIVE_UNIT = ("active", "activating", "deactivating", "reloading", "refreshing")


class Capacity(RuntimeError):
    """No room for another agent process (cap, load or memory) within workers.capacity_wait_minutes."""


class Manager:
    def __init__(self):
        self.workers: dict[str, Worker] = {}
        self.sink: Sink = Sink()
        self._starts: list[float] = []
        self._pending = 0     # starts that passed capacity_wait whose process isn't up yet (reserved slots)
        self._load: tuple[float, dict] = (0.0, {})

    # ---- capacity: a cap on live agents, starts in waves, none while the host is loaded
    def live_count(self, exclude: "Worker | None" = None) -> int:
        """Live agents on the default host (agents on other hosts count against their own cap, placement)."""
        from . import placement
        return self._pending + sum(1 for w in self.workers.values()
                                   if w is not exclude and (w.proc_alive() or w.relaying()) and placement.on_default(w))

    def cap(self) -> int:
        from . import failover
        key = "workers.max_agents_standby" if failover.on_standby() else "workers.max_agents"
        return int(config.get(key) or (8 if "standby" in key else 20))

    def note_start(self) -> None:
        self._starts = [t for t in self._starts if time.time() - t < 3600] + [time.time()]

    def release(self, w: "Worker") -> None:
        """The reserved start of w is over (its process is up, or the start failed)."""
        if getattr(w, "_capacity_reserved", False):
            w._capacity_reserved = False
            self._pending = max(0, self._pending - 1)

    async def host_load(self, max_age: float = 20) -> dict:
        """{load1, cpus, mem_percent} of the worker host ({} when it can't be read), cached max_age seconds."""
        ts, val = self._load
        if time.time() - ts < max_age:
            return val
        from . import host
        val = {}
        try:
            rc, out = await host.sh("cat /proc/loadavg; nproc; awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}"
                                    "END{print 100*(t-a)/t}' /proc/meminfo", 20)
            parts = out.split()
            if rc == 0 and len(parts) >= 7:
                val = {"load1": float(parts[0]), "cpus": int(parts[5]), "mem_percent": float(parts[6])}
        except Exception:
            val = {}
        self._load = (time.time(), val)
        return val

    async def capacity_reason(self, w: "Worker | None" = None) -> str | None:
        """Why another agent may not start right now (None = it may)."""
        from . import placement, runstate
        if runstate.enabled() and runstate.cfg("compute_never_waits", True):
            # the owner's rule (12-27): compute is never a reason for a project to sit without its agent. Starts
            # are only spread in waves (seconds); agent caps, load and memory don't hold them
            wave, win = int(config.get("workers.wave_size") or 4), float(config.get("workers.wave_seconds") or 60)
            recent = [t for t in self._starts if time.time() - t < win]
            return (f"{len(recent)} agents started in the last {int(win)} s (waves of {wave})"
                    if len(recent) >= wave else None)
        if w is not None and not placement.on_default(w):
            # another host: its own cap and load (aetheris.placement); the waves below still apply to every start
            why = await placement.capacity_reason(self, w)
            if why:
                return why
            wave, win = int(config.get("workers.wave_size") or 4), float(config.get("workers.wave_seconds") or 60)
            recent = [t for t in self._starts if time.time() - t < win]
            return (f"{len(recent)} agents started in the last {int(win)} s (waves of {wave})"
                    if len(recent) >= wave else None)
        live, cap = self.live_count(exclude=w), self.cap()
        if live >= cap:
            return f"{live} agents are running (cap {cap})"
        wave, win = int(config.get("workers.wave_size") or 4), float(config.get("workers.wave_seconds") or 60)
        recent = [t for t in self._starts if time.time() - t < win]
        if len(recent) >= wave:
            return f"{len(recent)} agents started in the last {int(win)} s (waves of {wave})"
        ld = await self.host_load()
        if ld:
            per = ld["load1"] / max(1, ld["cpus"])
            if per > float(config.get("workers.max_load_per_cpu") or 0.85):
                return f"the worker host is loaded ({ld['load1']:.1f} on {ld['cpus']} CPUs)"
            if ld["mem_percent"] > float(config.get("workers.max_mem_percent") or 85):
                return f"the worker host's memory is {ld['mem_percent']:.0f}% used"
        return None

    async def capacity_wait(self, w: "Worker") -> None:
        """Wait for room to start w's process (cap, wave, load, memory); Capacity after capacity_wait_minutes."""
        deadline = time.time() + float(config.get("workers.capacity_wait_minutes") or 20) * 60
        told = False
        while True:
            why = await self.capacity_reason(w)
            if why is None:
                self.note_start()      # reserve the wave slot and the agent slot before any await
                self._pending += 1
                w._capacity_reserved = True
                return
            if not told:
                told = True
                db.audit("aetheris", "capacity_wait", f"{w.id} ({w.project}): {why}")
                app_hub.emit(app_hub.project_thread(w.project), "notice",
                             {"text": f"Waiting to start: {why}.", "level": "info"})
            if time.time() > deadline:
                raise Capacity(f"{w.project}'s agent can't start now: {why}; try again later")
            await asyncio.sleep(10)

    async def reattach_detached(self) -> list[str]:
        """After our restart: attach again to every detached agent still running on the worker host (none is
        started). -> ids attached."""
        out = []
        try:
            rs = await self.resync("startup" if not getattr(self, "_resync_at", 0) else "periodic")
            out += rs.get("adopted", [])
        except Exception:
            log.exception("records resync failed")
        if not config.get("workers.detached", True):
            return out
        todo = []
        for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone')"):
            w = self.get_or_load(r["id"])
            if w is None or w.proc_alive() or not w.detached() or w.id in out:
                continue
            pos = (db.kv_get(KV_RUNNER_POS, {}) or {}).get(w.id)
            if not pos:
                continue   # never ran detached
            todo.append(w)
        sem = asyncio.Semaphore(int(config.get("workers.reattach_parallel") or 4))

        async def one(w):
            async with sem:
                try:
                    if await w.reattach():
                        out.append(w.id)
                except Exception:
                    log.exception("re-attaching %s failed", w.id)
        await asyncio.gather(*(one(w) for w in todo))
        if out:
            db.audit("aetheris", "runner_reattach_all", ", ".join(out))
        return out

    async def resync(self, why: str = "periodic", force: bool = False) -> dict:
        """Records resync with what really runs (after any restart, and every workers.resync_s): the archive store
        is reconciled into project_state, then every agent host is scanned (aetheris.procscan). Each live agent unit
        (or agent-tagged process) aetheris-agent-<wid>-<gen>: an open record of an active project -> re-attached
        (the reattach path; it is running again); no record, a stopped/gone record (owner-stopped included) or an
        archived project -> killed (orphan_unit_killed). Records that say running/idle with nothing on their
        (scanned, reachable) host -> exited. -> {"adopted", "killed", "exited", "errors"}"""
        now = time.time()
        lock = self.__dict__.setdefault("_resync_lock", asyncio.Lock())
        if lock.locked() or (not force and why != "startup"
                             and now - getattr(self, "_resync_at", 0) < float(config.get("workers.resync_s") or 300)):
            return {"adopted": [], "killed": [], "exited": [], "errors": [], "skipped": True}
        async with lock:
            self._resync_at = now
            return await self._resync(why)

    async def _resync(self, why: str) -> dict:
        from . import procscan
        rep: dict = {"adopted": [], "killed": [], "exited": [], "errors": []}
        try:
            reconcile_archived()
        except Exception:
            log.exception("reconciling the archive store")
        scans = await procscan.scan_everywhere()
        seen: dict[str, set] = {}
        stopped_marks = owner_stopped()
        for sc in scans:
            t, lab = sc.get("host") or "", sc.get("label") or sc.get("host") or "this machine"
            if sc.get("error"):
                rep["errors"].append(f"{lab}: {sc['error']}")
                continue
            units: dict[str, list] = {}
            for u in sc.get("units") or []:
                if u.get("wid") and u.get("active") in LIVE_UNIT:
                    units.setdefault(u["wid"], []).append(u.get("unit"))
            wids = set(units) | {p["wid"] for p in sc.get("procs") or [] if p.get("wid")}
            seen[t] = wids
            todo: list = []
            for wid in sorted(wids):
                r = db.one("SELECT * FROM workers WHERE id=?", wid)
                if r is None:
                    bad = "no record"
                elif r["status"] in ("stopped", "gone"):
                    bad = "owner-stopped" if wid in stopped_marks else f"its record is {r['status']}"
                elif is_archived(r["project"]):
                    bad = f"project {r['project']} is archived"
                else:
                    bad = None
                if bad:
                    k = await procscan.kill_agents(t, only_wids=[wid])
                    ul = ", ".join(k.get("units") or units.get(wid) or []) or "-"
                    msg = (f"{wid} on {lab} ({why}): {bad}; units {ul}, {len(k.get('killed') or [])} pid(s) killed, "
                           f"{len(k.get('left') or [])} left"
                           + (f", error {k['error']}" if k.get("error") else ""))
                    log.warning("orphan agent killed: %s", msg)
                    db.audit("aetheris", "orphan_unit_killed", msg[:600])
                    rep["killed"].append(wid)
                    continue
                w = self.get_or_load(wid)
                if w is None or w.proc_alive() or w.relaying():
                    continue
                if (w.wh()[0] or "") != t:
                    db.audit("aetheris", "unit_on_other_host", f"{wid} runs on {lab}, its record says "
                             f"{w.wh()[0] or 'this machine'} ({why}); left alone")
                    continue
                if not w.detached():
                    continue
                todo.append((w, wid, lab))
            # re-attach in parallel (a few at a time): one by one took 10-15 s each on a loaded host, minutes for
            # ten agents, all listed as not running meanwhile (live 12-26)
            sem = asyncio.Semaphore(int(config.get("workers.reattach_parallel") or 4))

            async def adopt(w, wid, lab):
                async with sem:
                    try:
                        ok = await w.reattach()
                    except Exception as e:
                        ok = False
                        log.exception("resync: re-attaching %s", wid)
                        rep["errors"].append(f"{wid}: {type(e).__name__}")
                if ok:
                    rep["adopted"].append(wid)
                    db.audit("aetheris", "resync_adopt", f"{wid} ({w.project}) on {lab} ({why}): re-attached, "
                             f"status {w.status}")
                else:
                    db.audit("aetheris", "resync_adopt_failed", f"{wid} ({w.project}) on {lab} ({why})")
            await asyncio.gather(*(adopt(*x) for x in todo))
            todo.clear()
        for r in db.q("SELECT id, status FROM workers WHERE status IN ('running','idle')"):
            w = self.get_or_load(r["id"])
            if w is None or w.busy or w.proc_alive() or w.relaying():
                continue
            sl = w.__dict__.get("_start_lock")
            if sl is not None and sl.locked():
                continue   # starting right now: its unit may not exist yet
            t = w.wh()[0] or ""
            if t not in seen or w.id in seen[t]:
                continue   # its host wasn't scanned (unreachable), or it really runs there
            w.set_status("exited")
            rep["exited"].append(w.id)
            db.audit("aetheris", "resync_exited", f"{w.id} ({w.project}): its record said {r['status']} but"
                     f" nothing of it runs on {procscan.label(t)} ({why})")
        if rep["adopted"] or rep["killed"] or rep["exited"] or rep["errors"]:
            db.audit("aetheris", "records_resync", f"{why}: adopted {rep['adopted'] or '-'}, killed {rep['killed'] or '-'}"
                     f", exited {rep['exited'] or '-'}, errors {rep['errors'] or '-'}"[:900])
        return rep

    def load(self):
        # A detached agent (one with a runner position) outlives our restart on its host: its record keeps saying
        # running/idle until the startup resync re-attaches it or finds nothing there (-> exited). Live 12-26 every
        # open record was set 'suspended' here and marked interrupted, so after each restart the list flipped to
        # "all suspended" for the minutes the serial re-attach took, and the loop later "resumed" agents that had
        # never stopped ("Aetheris restarted mid-turn" sent into a session that was fine).
        pos = db.kv_get(KV_RUNNER_POS, {}) or {}
        cut = {r["id"]: time.time() for r in db.q("SELECT id FROM workers WHERE status='running'") if r["id"] not in pos}
        if cut:   # mid-turn and not detached: the proactive loop resumes them once their session is free
            db.kv_set("interrupted_workers", {**(db.kv_get("interrupted_workers", {}) or {}), **cut})
        for r in db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone')"):
            w = Worker(r)
            self.workers[w.id] = w
            if r["status"] == "new" or (r["id"] in pos and r["status"] in ("running", "idle")):
                continue
            db.ex("UPDATE workers SET status='suspended' WHERE id=?", w.id)

    def create(self, project: str, cwd: str, kind: str, thread_id: int, task: str,
               extra_dirs: list[str] | None = None, host: str | None = None) -> Worker:
        """host: placement host id (aetheris.placement.choose; None = the default host); cwd is a path there."""
        from . import enforce
        enforce.check_agent_start(project)   # the owner's "only these agents" rule: no new agent outside it
        wid = "w" + secrets.token_hex(2)
        if host:
            from . import placement
            placement.assign(wid, host)
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,0)", wid, project, cwd, kind, str(uuid.uuid4()), thread_id, "new",
              time.time(), task)
        w = Worker(db.one("SELECT * FROM workers WHERE id=?", wid))
        w.extra_dirs = extra_dirs or []
        self.workers[wid] = w
        w._app_state()
        db.audit("aetheris", "worker_create", f"{wid} {kind} {project} {cwd}")
        return w

    def by_thread(self, thread_id: int) -> Worker | None:
        """The thread's worker: one with a turn in flight, else its canonical open worker (suspended or orphaned
        ones included: sending resumes them), loaded from the DB if it was dropped from memory."""
        busy = [w for w in self.workers.values() if w.thread_id == thread_id and w.busy]
        if busy:
            return busy[-1]
        r = resumable_row(db.q("SELECT * FROM workers WHERE thread_id=?", thread_id))
        return self.get_or_load(r["id"]) if r else None

    def get(self, wid: str) -> Worker | None:
        return self.workers.get(wid)

    def get_or_load(self, wid: str) -> Worker | None:
        """A worker dropped from memory (e.g. its thread was archived) but still open in the DB is reloaded, so
        no unfinished project silently falls out of the proactive loop."""
        w = self.workers.get(wid)
        if w is None:
            r = db.one("SELECT * FROM workers WHERE id=?", wid)
            if r and (r["status"] not in ("stopped", "gone") or (r["status"] == "stopped" and wid in owner_stopped())):
                w = self.workers[wid] = Worker(r)   # (an owner-stopped one too: the owner's message resumes it)
        return w

    async def retire(self, w: Worker, why: str):
        """Superseded (a newer builder took over the same repo): close it and kill any orphaned session of it on
        the worker host, so two agents never work one repo. Not a deliberate owner stop (no mass-stop gag)."""
        if w.proc_alive():
            try:
                w.proc.stdin.close()
                await asyncio.wait_for(w.proc.wait(), 5)
            except Exception:
                w.proc.terminate()
        w.busy = False
        try:
            if w.wh()[0]:
                from . import host
                await host.sh(reap_cmd(w.session_id, wid=w.id), 30, **w._on())
            else:
                await asyncio.to_thread(_reap_local, w.session_id, w.id)
        except Exception:
            log.warning("reaping %s failed", w.id, exc_info=True)
        w.set_status("stopped")
        db.audit("aetheris", "worker_retired", f"{w.id} ({w.project}): {why}")

    async def verify_started(self, w: Worker, secs: float) -> tuple[bool, str]:
        """After a send/resume: is the process really alive `secs` later? -> (ok, detail)."""
        await asyncio.sleep(secs)
        if w.busy or w.proc_alive():
            return True, f"process alive (pid {getattr(w.proc, 'pid', '?')})"
        rc = getattr(w.proc, "returncode", None)
        return False, f"process exited (rc={rc}) right after the start"

    def in_repo(self, cwd: str, kind: str | None = None) -> list[Worker]:
        """Every open worker record in this repo (DB, not just memory: dropped ones are reloaded), oldest first. An
        agent on another worker host counts with its path mapped to the default host's home (placement)."""
        from . import placement
        key = placement.repo_keyer()
        c = key(norm_cwd(cwd))
        out = []
        for r in db.q("SELECT id, cwd, kind FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created"):
            if key(norm_cwd(r["cwd"])) == c and (kind is None or r["kind"] == kind):
                w = self.get_or_load(r["id"])
                if w:
                    out.append(w)
        # in-memory workers whose DB row says closed but that still have a turn in flight count too
        out += [w for w in self.workers.values() if w not in out and key(norm_cwd(w.cwd)) == c and w.busy
                and (kind is None or w.kind == kind)]
        return out

    def canonical(self, cwd: str, kind: str = "builder") -> Worker | None:
        """The repo's one worker of this kind to resume (see canonical_row), or None."""
        ws = {w.id: w for w in self.in_repo(cwd, kind)}
        rows = [r for r in db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone')") if r["id"] in ws]
        r = canonical_row(rows)
        return ws[r["id"]] if r else None

    def busy_in(self, cwd: str, sessions: set | None = None) -> list[Worker]:
        """Workers actively working in this repo, from the DB plus LIVE state: a turn in flight here, or (sessions
        = claude session ids running on the worker host) a session still running there, orphaned by a restart."""
        return [w for w in self.in_repo(cwd) if w.active(sessions)]

    def spawn_guard(self, cwd: str, sessions: set | None = None, exclude: Worker | None = None) -> str | None:
        """One agent per repo, at start AND resume: an error naming the worker already active in the repo (and how
        to reach it), or None when it is free. Never retires or supersedes anything."""
        if not config.get("behaviour.one_agent_per_repo", True):
            return None
        busy = [w for w in self.busy_in(cwd, sessions) if w is not exclude]
        if not busy:
            return None
        o = busy[-1]
        st = o.live_state(sessions)
        how = ("message it with workers action=send worker_id=" + o.id if st == "running" else
               "it was cut off by a restart and is still running on the worker host; the proactive loop resumes it "
               "when it ends, then message it with workers action=send worker_id=" + o.id)
        return (f"ERROR: {o.kind} {o.id} ({o.project}) is already {st} in {config.tilde(norm_cwd(cwd))}; one agent per "
                f"repo, nothing was started. To give it more work, {how}.")

    def view(self, sessions: set | None = None, limit: int = 12) -> list[str]:
        """The workers view for the brain: only workers that are running (orphaned ones say so), idle (process up
        between turns), or suspended-to-resume (the canonical record of a repo with nothing active: the next
        message resumes it). Never 'unknown': with the host unchecked, a worker without a process of ours is the
        suspended one to resume. Superseded duplicates and stopped ones are left out, summarised in one count."""
        rows = db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created")
        groups: dict[tuple, list] = {}
        for r in rows:
            groups.setdefault((norm_cwd(r["cwd"]), r["kind"]), []).append(r)
        shown, hidden = [], 0
        for rs in groups.values():
            keep = canonical_row(rs)
            for r in rs:
                w = self.get_or_load(r["id"])
                if w is None:
                    continue
                st = w.live_state(sessions)
                if st == "orphaned":
                    shown.append((r["created"] or 0, w.line(state="running (orphaned by a restart: output lost)")))
                elif st == "idle" and getattr(w, "bg_waiting", None):
                    shown.append((r["created"] or 0, w.line(
                        state="between turns, waiting on background work: " + ", ".join(w.bg_waiting[:3]))))
                elif st in ("running", "idle"):
                    shown.append((r["created"] or 0, w.line(state=st)))
                elif st in ("suspended", "unknown") and r["id"] == keep["id"]:
                    shown.append((r["created"] or 0, w.line(state="suspended (resumes on the next message)")))
                else:
                    hidden += 1
        shown += [(0, w.line(state="running")) for w in self.workers.values()
                  if w.busy and w.id not in {r["id"] for r in rows}]
        out = [ln for _, ln in sorted(shown, key=lambda x: x[0])][-limit:]
        if hidden:
            out.append(f"(+{hidden} superseded duplicate record(s) hidden; retired automatically)")
        return out

    # ---- tasks parked for a worker that can't take input right now (delivered with its next message)
    def queue_task(self, wid: str, text: str):
        q = db.kv_get("worker_task_queue", {}) or {}
        q.setdefault(wid, []).append(text)
        db.kv_set("worker_task_queue", q)
        db.audit("aetheris", "worker_task_queued", f"{wid}: {text[:300]}")

    def take_queued(self, wid: str) -> list[str]:
        q = db.kv_get("worker_task_queue", {}) or {}
        out = q.pop(wid, None) or []
        if out:
            db.kv_set("worker_task_queue", q)
        return out

    async def retire_duplicates(self, sessions: set | None, why: str = "duplicate") -> list[tuple[str, str]]:
        """Retire superseded duplicate records: per repo and kind, every open worker except the canonical one that
        is not active (no turn in flight, no session on the worker host), has no pending question and nothing
        queued. Needs the worker host's live sessions (None = not checked: nothing is retired, an orphan might be
        mid-task). Idempotent; each retirement is audited. -> [(retired id, canonical id)]."""
        if sessions is None:
            return []
        pending = {r["worker_id"] for r in db.q("SELECT worker_id FROM questions WHERE status='pending'")}
        queued = db.kv_get("worker_task_queue", {}) or {}
        rows = db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created")
        groups: dict[tuple, list] = {}
        for r in rows:
            groups.setdefault((norm_cwd(r["cwd"]), r["kind"]), []).append(r)
        out = []
        for rs in groups.values():
            keep = canonical_row(rs)
            if keep is None or len(rs) < 2:
                continue
            for r in rs:
                if r["id"] == keep["id"] or r["id"] in pending or queued.get(r["id"]):
                    continue
                o = self.get_or_load(r["id"])
                if o is None or o.active(sessions):
                    continue
                await self.retire(o, f"{why}: superseded by {keep['id']}, the repo's canonical worker")
                out.append((o.id, keep["id"]))
        return out

    def reattach_orphans(self, sessions: set | None) -> list[str]:
        """Every worker whose process still runs on the worker host but is cut off from us (orphaned by a restart)
        gets its output relay re-attached (relay_orphan), so no running worker is left with a dead thread stream; a
        detached one is attached again (reattach; its outcome: orphan_results, never assumed). Idempotent: a
        worker already being relayed or re-attached is skipped; a relay whose session ended stops by itself. It
        also starts the periodic records resync (resync: at most every workers.resync_s) in the background.
        -> ids whose re-attach started now."""
        self._resync_soon()
        if not sessions:
            return []
        out = []
        for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone')"):
            w = self.get_or_load(r["id"])
            if w is None or w.relaying() or w.live_state(sessions) != "orphaned" or is_archived(w.project):
                continue
            if w.detached() and (db.kv_get(KV_RUNNER_POS, {}) or {}).get(w.id):
                if not getattr(w, "_reattaching", False):   # a detached agent: attach again (input and output)
                    w._reattaching = True
                    t = asyncio.create_task(w.reattach())
                    t.add_done_callback(lambda _t, w=w: setattr(w, "_reattaching", False))
                    self.__dict__.setdefault("_orphan_tasks", {})[w.id] = t   # the audit reports the real outcome
                    out.append(w.id)
                continue
            w._relay_task = asyncio.create_task(w.relay_orphan())
            out.append(w.id)
        # relays of sessions that are no longer running end their tail
        for w in list(self.workers.values()):
            if w.relaying() and sessions is not None and w.session_id not in sessions:
                p = getattr(w, "_relay_proc", None)
                if p and p.returncode is None:
                    p.kill()
        return out

    async def orphan_results(self, ids: list[str], timeout: float) -> dict[str, str]:
        """Wait up to `timeout` s for the re-attaches reattach_orphans started for these ids. -> {wid: outcome}:
        attached (output flows again) | pending (the host is slow to answer; the link is kept) | gone (its agent
        ended on the host: the audit resumes it in the same session) | failed | relay (a session-log relay) |
        waiting (still trying when the timeout hit)."""
        tasks = self.__dict__.get("_orphan_tasks") or {}
        mine = {wid: tasks[wid] for wid in ids if wid in tasks}
        if mine:
            await asyncio.wait(set(mine.values()), timeout=max(0.0, timeout))
        out = {}
        for wid in ids:
            t = mine.get(wid)
            w = self.workers.get(wid)
            if t is None:
                out[wid] = "relay"
            elif not t.done():
                out[wid] = "waiting"
            else:
                tasks.pop(wid, None)
                out[wid] = (getattr(w, "orphan_outcome", None) or ("attached" if not t.exception() and t.result()
                                                                   else "failed")) if w else "failed"
        return out

    def _resync_soon(self) -> None:
        if time.time() - getattr(self, "_resync_at", 0) < float(config.get("workers.resync_s") or 300):
            return
        t = getattr(self, "_resync_task", None)
        if t is not None and not t.done():
            return
        try:
            self._resync_task = asyncio.get_running_loop().create_task(self.resync("periodic"))
        except RuntimeError:
            pass

    async def suspend_idle(self, after_s: int = 1800):
        for w in list(self.workers.values()):
            if w.proc and w.proc.returncode is None and not w.busy and time.time() - w.last_activity > after_s:
                if getattr(w, "bg_waiting", None):
                    continue   # waiting on background work (a build, a CI watch): suspending would kill it
                sl = w.__dict__.get("_start_lock")
                if getattr(w, "_reattaching", False) or getattr(w, "_late_attach", False) or (sl and sl.locked()):
                    # mid re-attach: self.proc is the attach link, not an idle agent. Suspending it stopped the
                    # detached agent on the host mid-turn (live 12-25 14:54 and 15:38: wc0f1 "suspended (idle)"
                    # in the same second its re-attach gave up)
                    continue
                await w.suspend()

    async def stop_all(self):
        for w in list(self.workers.values()):
            await w.stop()


manager = Manager()
