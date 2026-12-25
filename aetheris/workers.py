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


STEP_PERSIST_S = 15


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
        if config.WORKER_HOST:
            py, root = f"{config.REMOTE_AETHERIS_DIR}/.venv/bin/python", config.REMOTE_AETHERIS_DIR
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
        if config.WORKER_HOST:
            py, root = f"{config.REMOTE_AETHERIS_DIR}/.venv/bin/python", config.REMOTE_AETHERIS_DIR
        else:
            py, root = os.sys.executable, str(Path(__file__).resolve().parent.parent)
        cmd = " ".join(shlex.quote(x) for x in (py, f"{root}/scripts/hooks/guest_policy.py", "--mcp-config",
                                                 mcp_path))
        return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                                      "timeout": 20}]}]}}

    def _mcp_config(self) -> str:
        p = config.WORK / f"{self.id}-mcp.json"
        p.write_text(json.dumps(self._mcp_cfg_dict()))
        if config.WORKER_HOST:
            return f"/tmp/aetheris-{self.id}-mcp.json"  # written remotely in ensure_running
        return str(p)

    def _cmd(self) -> list[str]:
        if self.kind == "planner":
            plan_path = str(Path(self.cwd) / "PLAN.md")
            sysp = prompts.planner_prompt(plan_path)
        else:
            sysp = prompts.builder_prompt()
        claude = "claude" if config.WORKER_HOST else config.CLAUDE_BIN
        from . import governor
        model = governor.builder_model(self.kind, self.project) or config.WORKER_MODEL   # cheaper when over pace
        mcp = self._mcp_config()
        cmd = [claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--model", model, "--permission-mode", "bypassPermissions",
               "--mcp-config", mcp, "--append-system-prompt", sysp,
               "-n", f"{config.NAME.lower()}-{self.project}-{self.kind}"]
        if config.get("groups.replay", True):
            # the envelope of a group room message comes back when Claude Code takes it from stdin: that turn, and
            # only that one, answers the room (groups.on_replay)
            cmd.append("--replay-user-messages")
        if config.get("groups.hook", True):
            # the guest-turn policy (scripts/hooks/guest_policy.py): blocks edits, pushes, deploys, ssh, images and
            # Pass during a turn that answers a group guest, unless allowed or approved (docs/groups.md)
            cmd += ["--settings", json.dumps(self.hook_settings(mcp), separators=(",", ":"))]
        cmd += ["--resume", self.session_id] if self.started_once else ["--session-id", self.session_id]
        if app_hub.enabled():
            cmd.append("--include-partial-messages")   # token deltas for the app (stream_event lines)
        for d in self.extra_dirs:
            cmd += ["--add-dir", d]
        return cmd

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

    async def ensure_running(self):
        if self.proc and self.proc.returncode is None:
            return
        if is_archived(self.project):     # second gate: nothing starts an archived project's agent
            raise Archived(f"{self.project} is archived: its agent can't run until the project is restored")
        self.stop_relay()
        env = dict(os.environ)
        env.pop("ANTHROPIC_API_KEY", None)  # workers use the subscription login, never the capped API key
        env["MCP_TOOL_TIMEOUT"] = str(7 * 24 * 3600 * 1000)
        env["AETHERIS_WORKER_ID"] = self.id
        if config.WORKER_HOST:
            import shlex
            cfg = json.dumps(self._mcp_cfg_dict())
            # A Aetheris restart kills the ssh link but not the remote claude, which keeps working orphaned (its
            # output goes nowhere). Resuming next to it gave two workers on one session/repo, so kill any
            # survivor holding this session first.
            from . import failover
            if failover.on_standby():
                # a repo that isn't on the standby (or is an empty directory there) can't run here: say so plainly
                # instead of starting a process that exits rc=3 with nobody told
                q = shlex.quote(self.cwd)
                rc_, out_ = await failover.ssh(config.WORKER_HOST, f"test -d {q} && [ -n \"$(ls -A {q} 2>/dev/null)\" ] "
                                                                    "&& echo present || echo missing", 30)
                if "missing" in (out_ or ""):
                    db.audit("aetheris", "worker_repo_missing", f"{self.id} ({self.project}): {self.cwd}")
                    raise RepoMissing(f"{self.project}'s repo ({config.tilde(self.cwd)}) isn't on the standby host "
                                      f"(missing or empty there), so its agent can't run until "
                                      f"{config.WORKSTATION} is back (the work there is untouched)")
            # on the standby a missing directory means the repo was not copied there whole: never start a session
            # in an empty directory (it would look like the work is gone)
            mk = (f"{{ test -d {shlex.quote(self.cwd)} || {{ echo 'aetheris: this repo is not on the standby host' "
                  f">&2; exit 3; }}; }}" if failover.on_standby() else f"mkdir -p {shlex.quote(self.cwd)}")
            remote = (f"{reap_cmd(self.session_id)}; "
                      f"{mk} && umask 077 && printf %s {shlex.quote(cfg)} > "
                      f"/tmp/aetheris-{self.id}-mcp.json && cd {shlex.quote(self.cwd)} && "
                      f"PATH=$HOME/.local/bin:$PATH MCP_TOOL_TIMEOUT={env['MCP_TOOL_TIMEOUT']} "
                      f"AETHERIS_WORKER_ID={shlex.quote(self.id)} exec "
                      + " ".join(shlex.quote(c) for c in self._cmd()))
            argv, run_cwd = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", config.WORKER_HOST, remote], None
        else:
            Path(self.cwd).mkdir(parents=True, exist_ok=True)
            argv, run_cwd = self._cmd(), self.cwd
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=run_cwd, env=env, limit=64 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.started_once = True
        self.started_at = time.time()
        self._reader = asyncio.create_task(self._read_loop())
        self.set_status("idle")
        log.info("worker %s started pid=%s", self.id, self.proc.pid)

    async def send(self, text: str, images: list[str] | None = None):
        """images: attachment ids, sent as image blocks of this stream-json user message (after the text).
        Raises Archived when the project is archived (restore it first)."""
        if is_archived(self.project):
            raise Archived(f"{self.project} is archived: its agent can't run until the project is restored")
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
            app.on_send(text)   # the input (unless the app echoed it already) and a turn_start
        self.turn_steps = 0
        queued = [] if room else manager.take_queued(self.id)   # owner tasks never ride along in a room turn
        if queued:  # tasks parked while this worker was busy elsewhere (e.g. an orphaned session) ride along
            text += "\n\n" + "\n\n".join(f"({config.NAME}) Additional task queued for you while you were busy, "
                                         f"do it after the above:\n{q}" for q in queued)
        await self.ensure_running()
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
        self.last_input, self.last_images = text, list(images or []) or None
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self.proc.stdin.drain()
        self.busy = True
        self.set_status("running")
        db.audit("aetheris", "worker_send", f"{self.id}: {text[:300]}")

    async def stop(self):
        self.stop_relay()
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
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
        self.busy = False
        try:
            await host.sh(reap_cmd(self.session_id), 30)
        except Exception:
            log.exception("worker %s: reaping its session on the host failed", self.id)
        self.set_status("suspended")
        self._app_state()
        db.audit("aetheris", "worker_halt", f"{self.id} ({self.project}): {why}"[:300])

    async def interrupt(self):
        """Hard stop of the current turn; the session can be resumed with the next message."""
        app = app_stream.worker_stream(self)
        if app:
            app.interrupted = True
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
        rc, out = await host.sh(f"ls -t ~/.claude/projects/*/{self.session_id}.jsonl 2>/dev/null | head -1", 20)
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
        rc, out = await host.sh(f"tail -n {int(catchup_lines)} {shlex.quote(path)}", 60)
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
        argv = host.argv(f"tail -n 0 -F {shlex.quote(path)}")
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

    async def _read_loop(self):
        proc = self.proc
        assert proc and proc.stdout
        while True:
            try:
                raw = await proc.stdout.readline()
            except Exception as e:  # line too long etc.
                log.warning("worker %s read error %s", self.id, e)
                continue
            if not raw:
                break
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await self._handle_event(ev)
        rc = await proc.wait()
        err = ""
        if proc.stderr:
            try:
                err = (await asyncio.wait_for(proc.stderr.read(), 2)).decode(errors="replace")[-1500:]
            except Exception:
                pass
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
        if was_busy and not self.should_quick_restart(rc):
            try:
                from . import groups
                groups.on_worker_exit(self)   # a room turn cut off: the room is told
            except Exception:
                log.exception("room turn exit of %s", self.id)
        if rc in (0, -15, None):
            return
        log.error("worker %s exited rc=%s after %.0fs; stderr:\n%s", self.id, rc, time.time() - self.started_at,
                  err.strip() or "(empty)")
        if self.should_quick_restart(rc):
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
        await manager.sink.worker_exit(self, rc, err)

    def should_quick_restart(self, rc) -> bool:
        """Auto-restart a worker whose process failed (rc!=0) within QUICK_EXIT_S of starting, at most twice."""
        return (rc not in (0, -15, None) and time.time() - self.started_at < QUICK_EXIT_S
                and self._quick_retries < 2 and self.status != "stopped")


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


def reap_cmd(session_id: str) -> str:
    """Shell snippet: TERM (then KILL) every `claude` process whose argv holds this session id."""
    sid = re.sub(r"[^0-9a-fA-F-]", "", session_id)
    if len(sid) < 8:  # never match broadly
        return "true"
    return (f"for p in $(pgrep -x claude); do grep -qa -- {sid} /proc/$p/cmdline 2>/dev/null && "
            f"{{ echo aetheris-reap $p >&2; kill $p; }}; done; for i in 1 2 3 4 5 6 7 8 9 10; do "
            f"s=; for p in $(pgrep -x claude); do grep -qa -- {sid} /proc/$p/cmdline 2>/dev/null && s=$p; done; "
            f"[ -z \"$s\" ] && break; sleep 0.5; done; [ -n \"$s\" ] && kill -9 $s; true")


def _reap_local(session_id: str) -> None:
    import subprocess
    subprocess.run(["bash", "-c", reap_cmd(session_id)], capture_output=True, timeout=15)


class Manager:
    def __init__(self):
        self.workers: dict[str, Worker] = {}
        self.sink: Sink = Sink()

    def load(self):
        # workers mid-turn when Aetheris went down: the proactive loop resumes them once their session is free
        cut = {r["id"]: time.time() for r in db.q("SELECT id FROM workers WHERE status='running'")}
        if cut:
            db.kv_set("interrupted_workers", {**(db.kv_get("interrupted_workers", {}) or {}), **cut})
        for r in db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone')"):
            w = Worker(r)
            self.workers[w.id] = w
            # no process survives our restart: 'suspended' (was 'idle', which claimed a live process)
            if r["status"] != "new":
                db.ex("UPDATE workers SET status='suspended' WHERE id=?", w.id)

    def create(self, project: str, cwd: str, kind: str, thread_id: int, task: str,
               extra_dirs: list[str] | None = None) -> Worker:
        wid = "w" + secrets.token_hex(2)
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
        r = canonical_row(db.q("SELECT * FROM workers WHERE thread_id=?", thread_id))
        return self.get_or_load(r["id"]) if r else None

    def get(self, wid: str) -> Worker | None:
        return self.workers.get(wid)

    def get_or_load(self, wid: str) -> Worker | None:
        """A worker dropped from memory (e.g. its thread was archived) but still open in the DB is reloaded, so
        no unfinished project silently falls out of the proactive loop."""
        w = self.workers.get(wid)
        if w is None:
            r = db.one("SELECT * FROM workers WHERE id=?", wid)
            if r and r["status"] not in ("stopped", "gone"):
                w = self.workers[wid] = Worker(r)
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
            if config.WORKER_HOST:
                from . import host
                await host.sh(reap_cmd(w.session_id), 30)
            else:
                await asyncio.to_thread(_reap_local, w.session_id)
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
        """Every open worker record in this repo (DB, not just memory: dropped ones are reloaded), oldest first."""
        c = norm_cwd(cwd)
        out = []
        for r in db.q("SELECT id, cwd, kind FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created"):
            if norm_cwd(r["cwd"]) == c and (kind is None or r["kind"] == kind):
                w = self.get_or_load(r["id"])
                if w:
                    out.append(w)
        # in-memory workers whose DB row says closed but that still have a turn in flight count too
        out += [w for w in self.workers.values() if w not in out and norm_cwd(w.cwd) == c and w.busy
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
        gets its output relay re-attached (relay_orphan), so no running worker is left with a dead thread stream.
        Idempotent: a worker already being relayed is skipped; a relay whose session ended stops by itself.
        -> ids re-attached now."""
        if not sessions:
            return []
        out = []
        for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone')"):
            w = self.get_or_load(r["id"])
            if w is None or w.relaying() or w.live_state(sessions) != "orphaned" or is_archived(w.project):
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

    async def suspend_idle(self, after_s: int = 1800):
        for w in list(self.workers.values()):
            if w.proc and w.proc.returncode is None and not w.busy and time.time() - w.last_activity > after_s:
                if getattr(w, "bg_waiting", None):
                    continue   # waiting on background work (a build, a CI watch): suspending would kill it
                await w.suspend()

    async def stop_all(self):
        for w in list(self.workers.values()):
            await w.stop()


manager = Manager()
