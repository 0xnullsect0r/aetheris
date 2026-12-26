"""The control service: the owner's Stop buttons and a watchdog, in a tiny process of their own.

The brain's controls (POST /app/v1/control/*, app_api.py) live on the brain's single event loop. When that loop is
starved (Dec 24: a read loop spinning on an exception without yielding, on a VM under memory pressure) every control
endpoint is dead exactly when it is needed: "Stop Aetheris" did nothing for minutes. This process (systemd --user
unit deploy/aetheris-control.service, `python -m aetheris.control_service`) has no dependency on the brain being
healthy. It listens on api.host:api.control_port (default 8788) with the app's own Bearer token (AETHERIS_APP_TOKEN)
and mirrors the app's routes:

  POST /app/v1/control/hold {action: stop|resume, reason?}
       stop: ask the brain first (its own hard Stop, 3 s timeout). If it doesn't answer, or answers but its main
       turn is still running 5 s later, act on the real processes: SIGKILL the brain's sub-brain Claude Code CLI
       processes (descendants of the unit's MainPID; on brain.subscription_host too), set the hold flag in the DB
       directly (kv aetheris_hold, the shape aetheris.hold.set_hold writes, until_owner) and, when the brain is
       unresponsive (/health failed 3 times in 6 s), restart it hard (systemctl --user kill -s KILL + start).
       -> {ok, path: "brain"|"forced", killed: [...], restarted, hold, text}
  POST /app/v1/control/stop-agents {confirm}
       the brain's own stop-all first (3 s), then procscan.kill_everywhere() on every host (needs no brain), and the
       records marked stopped in the DB. -> {ok, path, stopped, hosts: [{host, killed, left}], text}
  GET  /app/v1/control/health
       this service and what the watchdog sees of the brain.

Watchdog: every control.watchdog_seconds (15) it GETs the brain's /health; after control.watchdog_fails (4)
consecutive failures, or control.watchdog_hot_fails (3) with the brain's MainPID over control.watchdog_cpu_percent (90)
of a CPU, it restarts the brain hard. Each watchdog restart within control.watchdog_window_seconds (1800) doubles the
failures the next one needs, and after control.watchdog_max_restarts (3) in that window it stops restarting and tells
the owner once: a brain that is slow but alive (its loop still pings systemd's WatchdogSec) is not helped by being
killed every 3 minutes (2026-12-26: 4 kills in 20 min, each costing a cold start at 100% CPU). A brain whose loop is
truly starved is still restarted by systemd's own watchdog. It writes an audit row and, once the brain answers again, posts a notice to the owner's main thread
(POST /control_notice). A brain younger than control.startup_grace_seconds (120) is left alone, and nothing is done
while the unit is not active (stopped on purpose, or systemd is already restarting it).

Every action writes an audit row. Everything that touches the outside (HTTP, systemctl, ssh, /proc, the DB, the
clock) is a method of Control, so the tests fake it.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from . import config

log = logging.getLogger("aetheris.control_service")

PREFIX = "/app/v1"
UNIT = "aetheris"
KV_HOLD = "aetheris_hold"          # aetheris.hold.KV
BULK_WARN = 2                      # aetheris.control.BULK_WARN
HOLD_TIMEOUT = 3.0                 # the brain must answer the stop this fast
BUSY_GRACE = 5.0                   # ... and its main turn must be gone this soon after
HEALTH_PROBES, HEALTH_SPAN = 3, 6.0
BRAIN_STOP_AGENTS_TIMEOUT = 3.0
SWEEP_TIMEOUT = 4.5                # the app waits ~8 s in all: past this the sweep finishes in the background
RESTART_COOLDOWN = 30.0
HOLD_DB_BUDGET = 8.0               # the hold's DB write (a busy brain can hold SQLite's write lock for seconds)
# remote kills over ssh: a fresh login VM -> WorkPC over the Tailscale DERP relay (no direct path) measured 4-6 s
# (WorkPC -> VM 10-20 s) on 2026-12-26, so the old 3 s connect / 4 s budget failed every time. The control service
# can't share the brain's ControlMaster (it dies with the brain's cgroup on a hard restart).
REMOTE_CONNECT = 10
REMOTE_TIMEOUT = 15.0
SUB_BRAIN_REMOTE_DIR = "~/.cache/aetheris-sub-brain"   # where sub_brain's ssh wrapper runs the CLI


def _num(v) -> int:
    """procscan counts may be ints or lists of pids/units."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, (list, tuple, set, dict)):
        return len(v)
    return 0


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else ('es' if word.endswith('s') else 's')}"


def brain_url() -> str:
    h = config.API_HOST or "127.0.0.1"
    if h in ("0.0.0.0", "::", "localhost", ""):
        h = "127.0.0.1"
    if ":" in h and not h.startswith("["):
        h = f"[{h}]"
    return f"http://{h}:{config.API_PORT}"


def control_port() -> int:
    return int(os.environ.get("AETHERIS_CONTROL_PORT") or config.get("api.control_port", 8788) or 8788)


class Control:
    def __init__(self):
        self.brain = brain_url()
        self.app_token = config.APP_TOKEN
        self.api_token = config.API_TOKEN
        self.db_path = Path(config.DB_PATH)
        self.proc = Path("/proc")
        self.sub_brain_dir = Path(config.DATA) / "sub-brain"
        self.sub_host = config.get("brain.subscription_host") or ""
        self.interval = float(config.get("control.watchdog_seconds", 15) or 15)
        self.fail_limit = int(config.get("control.watchdog_fails", 4) or 4)
        self.cpu_limit = float(config.get("control.watchdog_cpu_percent", 90) or 90)
        self.hot_fails = max(2, int(config.get("control.watchdog_hot_fails", 3) or 3))
        self.window = float(config.get("control.watchdog_window_seconds", 1800) or 1800)
        self.max_restarts = int(config.get("control.watchdog_max_restarts", 3) or 3)
        self.wd_restarts: list[float] = []      # times of the watchdog's own restarts (inside self.window)
        self.wd_gave_up = False
        self.warmup = float(config.get("control.startup_grace_seconds", 120) or 120)
        self.watchdog_on = bool(config.get("control.watchdog", True))
        # restart-loop backoff: each watchdog restart in the last loop_window doubles the warmup and the failures
        # needed; after loop_max of them the watchdog only reports (live 12-26: SIGKILLed at 01:10, 01:13, 01:16 for
        # the same startup stall, each kill cutting every worker's link and re-running the whole startup)
        self.loop_window = float(config.get("control.watchdog_loop_window_seconds", 1800) or 1800)
        self.loop_max = int(config.get("control.watchdog_loop_max", 3) or 3)
        self.wd_restarts: list[float] = []
        self._session: ClientSession | None = None
        self._restart_lock = asyncio.Lock()
        self.last_restart = 0.0
        self.notices: list[dict] = []
        self.bg: set = set()
        self.wd = {"fails": 0, "pid": 0, "cpu": None, "healthy": None, "last_check": None, "restarts": 0,
                   "state": ""}
        self._cpu_prev: tuple | None = None

    # ------------------------------------------------------------------ the outside world (faked in tests)
    def now(self) -> float:
        return time.time()

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(s)

    async def http(self, method: str, path: str, body: dict | None = None, timeout: float = 3.0,
                   auth: str = "app") -> tuple[int | None, dict | None]:
        """A request to the brain. -> (status, json) or (None, None) when it doesn't answer in time."""
        if self._session is None or self._session.closed:
            self._session = ClientSession()
        h = {"Authorization": f"Bearer {self.app_token}"} if auth == "app" else {}
        if self.api_token:
            h["X-Aetheris-Token"] = self.api_token
        try:
            async with self._session.request(method, self.brain + path, json=body, headers=h,
                                             timeout=ClientTimeout(total=timeout)) as r:
                try:
                    d = await r.json(content_type=None)
                except Exception:
                    d = None
                return r.status, d if isinstance(d, dict) else {}
        except Exception:
            return None, None

    async def run(self, argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
        try:
            p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                     stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT)
        except OSError as e:
            return 127, str(e)
        try:
            out, _ = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError:
            try:
                p.kill()
            except ProcessLookupError:
                pass
            return 124, "timed out"
        return p.returncode or 0, (out or b"").decode(errors="replace")

    def kill(self, pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def db(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=HOLD_DB_BUDGET, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    # ------------------------------------------------------------------ DB (direct: no brain needed)
    def _audit_sync(self, actor: str, action: str, detail: str) -> None:
        c = self.db()
        try:
            c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                      (self.now(), actor, action, detail[:4000]))
        finally:
            c.close()

    async def audit(self, actor: str, action: str, detail: str = "") -> bool:
        try:
            await asyncio.wait_for(asyncio.to_thread(self._audit_sync, actor, action, detail), 4)
            return True
        except Exception as e:
            log.warning("audit %s failed: %s", action, e)
            return False

    def _set_hold_sync(self, by: str, reason: str) -> dict:
        v = {"active": True, "since": self.now(), "by": by, "reason": reason[:300], "until_owner": True}
        c = self.db()
        try:
            c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (KV_HOLD, json.dumps(v)))
            c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                      (self.now(), by, "hold_on", f"{reason[:280]} (set by the control service)"))
        finally:
            c.close()
        return {"active": True, "since": v["since"], "by": by, "reason": v["reason"], "source": "flag"}

    def _hold_sync(self) -> dict:
        c = self.db()
        try:
            r = c.execute("SELECT v FROM kv WHERE k=?", (KV_HOLD,)).fetchone()
        finally:
            c.close()
        try:
            v = json.loads(r["v"]) if r else {}
        except (TypeError, ValueError):
            v = {}
        return v if isinstance(v, dict) else {}

    async def set_hold(self, by: str, reason: str) -> tuple[dict | None, str]:
        """Set the hold in the DB. A busy brain can hold SQLite's write lock for seconds (Dec 26: the write took
        longer than 4 s, landed anyway, and Stop said "Couldn't set the hold"): try for up to HOLD_DB_BUDGET, then
        read the flag back, so the answer says what is really in the DB."""
        t0 = self.now()
        job = asyncio.ensure_future(asyncio.to_thread(self._set_hold_sync, by, reason))
        err = ""
        try:
            return await asyncio.wait_for(asyncio.shield(job), HOLD_DB_BUDGET), ""
        except asyncio.TimeoutError:
            err = f"the database was busy for {HOLD_DB_BUDGET:.0f} s"
        except Exception as e:
            err = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        try:
            v = await asyncio.wait_for(asyncio.to_thread(self._hold_sync), 2)
        except Exception:
            v = {}
        if v.get("active") and float(v.get("since") or 0) >= t0 - 1:
            return {"active": True, "since": v.get("since"), "by": v.get("by", by), "reason": v.get("reason", ""),
                    "source": "flag"}, ""
        if not job.done():   # still waiting on the lock: it lands when the lock frees; the app is told so
            self.bg.add(job)
            job.add_done_callback(self.bg.discard)
            return None, err + "; the write is still queued and lands when the database frees up"
        return None, err

    def _clear_hold_sync(self, by: str) -> None:
        c = self.db()
        try:
            c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (KV_HOLD, json.dumps({"active": False, "cleared": self.now(), "by": by})))
            c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                      (self.now(), by, "hold_off", "Resume pressed; the brain didn't answer, cleared by the control service"))
        finally:
            c.close()

    def _live_workers_sync(self) -> list[dict]:
        c = self.db()
        try:
            return [dict(r) for r in c.execute(
                "SELECT id, project, status FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created")]
        finally:
            c.close()

    def _mark_stopped_sync(self, ids: list[str] | None) -> list[str]:
        """ids None = every record that isn't stopped/gone."""
        c = self.db()
        try:
            rows = [r["id"] for r in c.execute("SELECT id FROM workers WHERE status NOT IN ('stopped','gone')")]
            hit = rows if ids is None else [i for i in rows if i in set(ids)]
            for i in hit:
                c.execute("UPDATE workers SET status='stopped' WHERE id=?", (i,))
            return hit
        finally:
            c.close()

    async def _db_call(self, fn, *args, default=None):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), 4)
        except Exception as e:
            log.warning("%s failed: %s", getattr(fn, "__name__", "db"), e)
            return default

    # ------------------------------------------------------------------ the brain's unit and processes
    async def unit(self) -> dict:
        """{pid, state} of the brain's systemd unit (pid 0 when not running)."""
        rc, out = await self.run(["systemctl", "--user", "show", UNIT, "-p", "MainPID", "-p", "ActiveState"], 5)
        d = dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if rc == 0 else {}
        try:
            pid = int(d.get("MainPID", "0") or 0)
        except ValueError:
            pid = 0
        return {"pid": pid, "state": d.get("ActiveState", "")}

    def _ppids(self) -> dict[int, int]:
        out = {}
        for p in self.proc.iterdir():
            if not p.name.isdigit():
                continue
            try:
                stat = (p / "stat").read_text()
                out[int(p.name)] = int(stat[stat.rindex(")") + 2:].split()[1])
            except (OSError, ValueError, IndexError):
                continue
        return out

    def descendants(self, root: int) -> list[int]:
        kids: dict[int, list[int]] = {}
        for pid, pp in self._ppids().items():
            kids.setdefault(pp, []).append(pid)
        out, todo = [], list(kids.get(root, []))
        while todo:
            p = todo.pop()
            out.append(p)
            todo.extend(kids.get(p, []))
        return out

    def _cmd(self, pid: int) -> str:
        try:
            return (self.proc / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            return ""

    def _cwd(self, pid: int) -> str:
        try:
            return os.readlink(self.proc / str(pid) / "cwd")
        except OSError:
            return ""

    def is_sub_brain(self, pid: int) -> bool:
        """The brain's own Claude Code CLI (sub_brain): it runs in DATA/sub-brain, or is the ssh wrapper's link to
        the subscription host. Agents (workers) run in their projects and are never matched."""
        cwd, cmd = self._cwd(pid), self._cmd(pid)
        d = str(self.sub_brain_dir)
        return cwd == d or cwd.startswith(d + "/") or "aetheris-sub-brain" in cmd or "claude-subscription" in cmd \
            or "claude_agent_sdk/_bundled/claude" in cmd

    def sub_brain_pids(self, main_pid: int) -> list[int]:
        """The sub-brain CLI processes under the brain, each with its own descendants (its tool commands)."""
        if main_pid <= 0:
            return []
        out: list[int] = []
        for p in self.descendants(main_pid):
            if p not in out and self.is_sub_brain(p):
                out.append(p)
                out.extend(c for c in self.descendants(p) if c not in out)
        return out

    async def kill_remote_sub_brain(self) -> list[str]:
        """SIGKILL the sub-brain CLI on brain.subscription_host (processes running in its cache dir, and their
        children). -> ["host:pid", ...]"""
        if not self.sub_host:
            return []
        d = SUB_BRAIN_REMOTE_DIR.replace("~", "$HOME", 1)
        script = (f'd="{d}"; for p in /proc/[0-9]*; do [ "$(readlink "$p/cwd" 2>/dev/null)" = "$d" ] || continue; '
                  'n=${p#/proc/}; pkill -9 -P "$n" 2>/dev/null; kill -9 "$n" 2>/dev/null && echo "$n"; done; true')
        rc, out = await self.run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={REMOTE_CONNECT}", self.sub_host,
                                  script], REMOTE_TIMEOUT)
        if rc != 0:
            log.warning("sub-brain kill on %s: rc %s %s", self.sub_host, rc, out[:200])
            return []
        return [f"{self.sub_host}:{p}" for p in out.split() if p.isdigit()]

    def tool_hosts(self) -> list[str]:
        """ssh targets where the orchestrator may have remote tool commands running: the worker host and the
        configured ssh hosts."""
        out = []
        if config.WORKER_HOST:
            out.append(config.WORKER_HOST)
        try:
            from . import ssh_access
            for alias, ent in (ssh_access.hosts() or {}).items():
                user, addr, port = ent[0], ent[1], ent[2]
                out.append(f"{user}@{addr}" + (f":{port}" if port and str(port) != "22" else ""))
        except Exception:
            pass
        seen, uniq = set(), []
        for t in out:   # the worker host may also be an ssh alias: same user@address once
            k = t.split("@")[-1].split(":")[0]
            try:
                import socket
                k = socket.gethostbyname(k)
            except OSError:
                pass
            if k not in seen:
                seen.add(k)
                uniq.append(t)
        return uniq

    async def kill_remote_tools(self) -> list[str]:
        """SIGKILL the orchestrator's own in-flight remote tool commands (host.BRAIN_PIDFILE groups) on every host,
        in parallel, up to REMOTE_TIMEOUT each: a hard-killed brain can't abort them itself. -> ["host:pid", ...]"""
        from .host import kill_brain_tools_cmd
        cmd = kill_brain_tools_cmd()

        async def one(t):
            argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={REMOTE_CONNECT}"]
            tgt = t
            if ":" in t.rsplit("@", 1)[-1]:
                tgt, port = t.rsplit(":", 1)
                argv += ["-p", port]
            try:
                from . import ssh_access
                argv += ["-i", ssh_access.key()]
            except Exception:
                pass
            rc, out = await self.run(argv + [tgt, cmd], REMOTE_TIMEOUT)
            return [f"{t.split('@')[-1]}:{p}" for p in (out or "").split() if p.isdigit()] if rc == 0 else []
        res = await asyncio.gather(*(one(t) for t in self.tool_hosts()), return_exceptions=True)
        return [x for r in res if isinstance(r, list) for x in r]

    async def kill_sub_brain(self, main_pid: int) -> list[str]:
        tools = asyncio.ensure_future(self.kill_remote_tools())
        remote = asyncio.ensure_future(self.kill_remote_sub_brain())
        local = [str(p) for p in self.sub_brain_pids(main_pid) if self.kill(p)]
        out = list(local)
        for t in (remote, tools):
            try:
                out += await t
            except Exception:
                pass
        return out

    async def healthy(self, timeout: float = 2.0) -> bool:
        st, d = await self.http("GET", "/health", timeout=timeout, auth="api")
        return st == 200 and bool((d or {}).get("ok"))

    async def probe(self, n: int = HEALTH_PROBES, span: float = HEALTH_SPAN) -> bool:
        """True when any of n health checks over `span` seconds answers (unresponsive = all failed)."""
        gap = span / n
        for i in range(n):
            t0 = self.now()
            if await self.healthy(timeout=max(0.5, gap - 0.2)):
                return True
            if i < n - 1:
                await self.sleep(max(0.0, gap - (self.now() - t0)))
        return False

    async def restart_brain(self, why: str, by: str = "control") -> tuple[bool, str]:
        """Hard restart: SIGKILL the whole unit (KillMode=control-group: the sub-brain CLI with it), then start it.
        One at a time; a second request within RESTART_COOLDOWN is the same restart."""
        async with self._restart_lock:
            if self.now() - self.last_restart < RESTART_COOLDOWN:
                return True, f"already restarted {self.now() - self.last_restart:.0f} s ago"
            rc1, o1 = await self.run(["systemctl", "--user", "kill", "-s", "KILL", UNIT], 10)
            rc2, o2 = await self.run(["systemctl", "--user", "start", "--no-block", UNIT], 10)
            ok = rc2 == 0
            if ok:
                self.last_restart = self.now()
                self.wd["restarts"] += 1
            note = "restarted" if ok else f"start failed (rc {rc2}: {o2.strip()[:160]})"
            if rc1 != 0:
                note += f"; kill rc {rc1}: {o1.strip()[:120]}"
            await self.audit(by, "brain_restart_hard", f"{why}: {note}"[:900])
            return ok, note

    def cpu_percent(self, pid: int) -> float | None:
        """The process's CPU use since the previous call (percent of one CPU), None on the first call."""
        try:
            stat = (self.proc / str(pid) / "stat").read_text()
            f = stat[stat.rindex(")") + 2:].split()
            ticks = int(f[11]) + int(f[12])
        except (OSError, ValueError, IndexError):
            self._cpu_prev = None
            return None
        hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        now = self.now()
        prev, self._cpu_prev = self._cpu_prev, (pid, ticks, now)
        if not prev or prev[0] != pid or now <= prev[2]:
            return None
        return 100.0 * (ticks - prev[1]) / hz / (now - prev[2])

    def age(self, pid: int) -> float | None:
        """Seconds since the process started."""
        try:
            stat = (self.proc / str(pid) / "stat").read_text()
            start = int(stat[stat.rindex(")") + 2:].split()[19])
            up = float((self.proc / "uptime").read_text().split()[0])
            return up - start / (os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100)
        except (OSError, ValueError, IndexError):
            return None

    # ------------------------------------------------------------------ Stop Aetheris
    async def stop_aetheris(self, reason: str = "", by: str = "owner") -> dict:
        reason = reason or "Stop pressed in the app"
        health = asyncio.ensure_future(self.probe())   # runs alongside: the answer is ready when we need it
        st, d = await self.http("POST", PREFIX + "/control/hold", {"action": "stop", "reason": reason},
                                timeout=HOLD_TIMEOUT)
        answered = st == 200
        if answered:
            deadline = self.now() + BUSY_GRACE
            busy = True
            while True:
                s2, c = await self.http("GET", PREFIX + "/control", timeout=1.5)
                if s2 == 200 and not ((c or {}).get("main") or {}).get("busy"):
                    busy = False
                    break
                if self.now() >= deadline:
                    break
                await self.sleep(0.5)
            if not busy:
                health.cancel()
                d = d or {}
                bits = ["Stopped." if d.get("killed") else "Stopped (nothing was running)."]
                if _num(d.get("tools")):
                    bits.append(f"{_plural(_num(d['tools']), 'tool call')} aborted.")
                if _num(d.get("dropped")):
                    bits.append(f"{_plural(_num(d['dropped']), 'queued message')} dropped.")
                bits.append("Agents keep running. Your next message starts me fresh.")
                text = " ".join(bits)
                await self.audit(by, "control_stop", f"path=brain: {text}")
                return {"ok": True, "path": "brain", "killed": [], "restarted": False, "hold": d.get("hold"),
                        "tools": _num(d.get("tools")), "dropped": _num(d.get("dropped")),
                        "brain_killed": bool(d.get("killed")), "text": text}
        # forced: the brain didn't answer, or its turn outlived the stop
        u = await self.unit()
        killed = await self.kill_sub_brain(u["pid"])
        hold, hold_err = (None, "")
        if not answered:
            hold, hold_err = await self.set_hold(by, reason)
        try:
            alive = await health
        except Exception:
            alive = False
        restarted, rnote = False, ""
        if not alive and u["state"] in ("active", "activating", "reloading", "deactivating", ""):
            restarted, rnote = await self.restart_brain("Stop Aetheris: the brain is unresponsive", by)
        bits = ["The brain didn't answer the stop within 3 s." if not answered else
                "The brain took the stop, but its turn was still running 5 s later."]
        cli = [k for k in killed if ":" not in k or k.split(":", 1)[0] == self.sub_host]
        tools = [k for k in killed if k not in cli]
        if cli:
            bits.append(f"Killed {_plural(len(cli), 'orchestrator Claude Code process')} ({', '.join(cli)}).")
        else:
            bits.append("No orchestrator Claude Code process was running.")
        if tools:
            bits.append(f"Killed its {_plural(len(tools), 'running tool command')} ({', '.join(tools)}).")
        if answered:
            bits.append("The hold is on.")
        elif hold:
            bits.append("Hold set.")
        else:
            bits.append(f"Couldn't set the hold in the database ({hold_err}).")
        if not alive:
            bits.append(("The brain was unresponsive, so it was restarted hard." if rnote == "restarted" else
                         f"The brain was unresponsive; it was {rnote} and is starting up again.") if restarted else
                        f"The brain is unresponsive and restarting it failed: {rnote}.")
        bits.append("Agents keep running.")
        text = " ".join(bits)
        ok = answered or bool(killed) or bool(hold) or restarted
        await self.audit(by, "control_stop", f"path=forced: {text}"[:900])
        return {"ok": ok, "path": "forced", "killed": killed, "restarted": restarted,
                "hold": (d or {}).get("hold") if answered else hold, "text": text}

    async def resume(self, by: str = "owner") -> dict:
        st, d = await self.http("POST", PREFIX + "/control/hold", {"action": "resume"}, timeout=5)
        if st == 200:
            return {"ok": True, "path": "brain", "hold": (d or {}).get("hold"), "text": "Resumed."}
        try:
            await asyncio.wait_for(asyncio.to_thread(self._clear_hold_sync, by), 4)
        except Exception as e:
            return {"ok": False, "path": "forced", "error": f"The brain didn't answer and the hold couldn't be cleared: {e}"}
        return {"ok": True, "path": "forced", "hold": {"active": False, "since": None, "by": "", "reason": "", "source": ""},
                "text": "Resumed (the brain didn't answer; the hold was cleared in the database)."}

    async def control_state(self) -> dict:
        """GET control for the app: the brain's own answer when it gives one in 2.5 s, else what this service knows
        (the hold from the DB, the watchdog's view): the app keeps showing Stop while the brain is wedged."""
        st, d = await self.http("GET", PREFIX + "/control", timeout=2.5)
        if st == 200 and isinstance(d, dict) and d:
            return {**d, "control_service": True}
        try:
            v = await asyncio.wait_for(asyncio.to_thread(self._hold_sync), 3)
        except Exception:
            v = {}
        live = await self._db_call(self._live_workers_sync, default=[]) or []
        hold = ({"active": True, "since": v.get("since"), "by": v.get("by", ""), "reason": v.get("reason", ""),
                 "source": "flag"} if v.get("active") else
                {"active": False, "since": None, "by": "", "reason": "", "source": ""})
        return {"hold": hold, "main": {"busy": False, "pending": 0, "activity": ""},
                "agents": {"live": sum(1 for r in live if r.get("status") in ("running", "idle", "new")), "cap": 0},
                "control_service": True, "brain_unreachable": True,
                "brain": {k: self.wd.get(k) for k in ("healthy", "fails", "cpu", "restarts")},
                "text": "The brain isn't answering; Stop and Stop all agents still work (the control service acts "
                        "on the processes directly)."}

    # ------------------------------------------------------------------ Stop all agents
    async def kill_everywhere(self) -> list[dict]:
        from . import procscan
        return await procscan.kill_everywhere()

    async def scan_everywhere(self) -> list[dict]:
        from . import procscan
        return await procscan.scan_everywhere()

    async def _scan_counts(self, budget: float) -> dict | None:
        """{host label: {"procs": n, "units": n, "wids": [...]}} from a process scan, or None if it didn't finish."""
        try:
            res = await asyncio.wait_for(self.scan_everywhere(), budget)
        except Exception:
            return None
        out = {}
        for r in res or []:
            procs = r.get("procs") or []
            out[str(r.get("label") or r.get("host") or "?")] = {
                "procs": len(procs), "units": len(r.get("units") or []),
                "wids": sorted({str(x.get("wid")) for x in procs if x.get("wid")}), "error": r.get("error") or ""}
        return out

    async def stop_agents(self, confirm: bool, by: str = "owner") -> tuple[int, dict]:
        """Stop every agent that really runs. The result is measured, not assumed: a process scan of every agent
        host before and after (the brain's own stop and our direct sweep both act in between)."""
        before = await self._scan_counts(4.0)
        live = await self._db_call(self._live_workers_sync, default=[]) or []
        running = sorted({w for h in (before or {}).values() for w in h["wids"]} |
                         {r["id"] for r in live if r.get("status") in ("running", "idle", "new")})
        if len(running) > BULK_WARN and not confirm:
            names = {r["id"]: r["project"] for r in live}
            ids = [f"{w} ({names.get(w, '?')})" for w in running]
            return 409, {"error": f"This would stop {len(ids)} agents: {', '.join(ids)}. Confirm to stop them all.",
                         "would_stop": ids}
        brain_call = asyncio.ensure_future(self.http("POST", PREFIX + "/control/stop-agents", {"confirm": True},
                                                     timeout=BRAIN_STOP_AGENTS_TIMEOUT))
        sweep = asyncio.ensure_future(self.kill_everywhere())   # at once, in parallel: never wait on the brain
        pending = False
        try:
            await asyncio.wait_for(asyncio.shield(sweep), SWEEP_TIMEOUT)
        except asyncio.TimeoutError:
            pending = True
            self.bg.add(sweep)
            sweep.add_done_callback(lambda t: (self.bg.discard(t), self._sweep_done(t, by)))
        except Exception as e:
            log.warning("sweep failed: %r", e)
        try:
            st, bd = await brain_call
        except Exception:
            st, bd = 0, {}
        brain_ok = st == 200
        after = await self._scan_counts(4.0)
        marked = await self._db_call(self._mark_stopped_sync, running, default=[]) or []
        hosts = []
        for lab in sorted(set(before or {}) | set(after or {})):
            b, a = (before or {}).get(lab, {}), (after or {}).get(lab, {})
            hosts.append({"host": lab, "before": b.get("procs"), "units": b.get("units"), "left": a.get("procs"),
                          "killed": max(0, (b.get("procs") or 0) - (a.get("procs") or 0)) if b and a else None,
                          "agents": b.get("wids", []), "error": a.get("error") or b.get("error") or ""})
        bits = []
        for h in hosts:
            if h["before"] is None:
                bits.append(f"{h['host']}: couldn't scan before the stop.")
            elif not h["before"]:
                bits.append(f"{h['host']}: nothing was running.")
            else:
                bits.append(f"{h['host']}: stopped {_plural(len(h['agents']), 'agent')} "
                            f"({_plural(h['before'], 'process')} in {_plural(h['units'] or 0, 'unit')}); "
                            + ("couldn't re-scan." if h["left"] is None else
                               "0 left." if not h["left"] else f"{_plural(h['left'], 'process')} LEFT."))
        if not hosts:
            bits.append("Couldn't scan the agent hosts" + ("; the brain stopped its agents." if brain_ok else "."))
        if not brain_ok:
            bits.append("(The brain didn't answer in time; the hosts were swept directly.)")
        if pending:
            bits.append("The sweep is still finishing on a host.")
        left = sum(h["left"] or 0 for h in hosts)
        text = " ".join(bits)
        await self.audit(by, "control_stop_agents",
                         f"path={'brain+sweep' if brain_ok else 'sweep'} before={before} after={after} "
                         f"marked={marked}: {text}"[:900])
        stopped = list(dict.fromkeys(running + (((bd or {}).get("stopped") or []) if brain_ok else [])))
        return 200, {"ok": left == 0 and all(h["left"] is not None for h in hosts) and bool(hosts),
                     "path": "brain+sweep" if brain_ok else "sweep", "stopped": stopped, "would_stop": [],
                     "hosts": hosts, "pending": pending, "text": text}

    def _sweep_done(self, t: asyncio.Task, by: str) -> None:
        if t.cancelled():
            return
        e = t.exception()
        detail = f"error {type(e).__name__}: {e}" if e else ", ".join(
            f"{h.get('host')}: killed {_num(h.get('killed'))} left {_num(h.get('left'))}" for h in t.result() or [])
        task = asyncio.ensure_future(self.audit(by, "control_stop_agents_sweep", detail[:900]))
        self.bg.add(task)
        task.add_done_callback(self.bg.discard)

    # ------------------------------------------------------------------ watchdog
    async def watch_once(self) -> str:
        """One watchdog step. -> what it did: ok | warmup | inactive | fail | restart | suppressed (restart loop)"""
        u = await self.unit()
        self.wd["state"] = u["state"]
        self.wd["last_check"] = self.now()
        if u["state"] not in ("active", "reloading") or u["pid"] <= 0:
            self.wd["fails"] = 0
            return "inactive"
        if u["pid"] != self.wd["pid"]:
            self.wd.update(pid=u["pid"], fails=0)
            self._cpu_prev = None
        ok = await self.healthy(timeout=5)
        cpu = self.cpu_percent(u["pid"])
        self.wd["cpu"] = None if cpu is None else round(cpu, 1)
        self.wd["healthy"] = ok
        if ok:
            if self.wd["fails"]:
                log.info("brain healthy again after %d failed check(s)", self.wd["fails"])
            self.wd["fails"] = 0
            await self.flush_notices()
            return "ok"
        now = self.now()
        self.wd_restarts = [t for t in self.wd_restarts if now - t < self.loop_window]
        k = len(self.wd_restarts)
        self.wd["backoff"] = k
        age = self.age(u["pid"])
        if age is not None and age < self.warmup * (2 ** k):
            return "warmup"
        self.wd["fails"] += 1
        n = self.wd["fails"]
        hot = cpu is not None and cpu > self.cpu_limit
        log.warning("brain health check failed (%d in a row, cpu %s%%)", n, self.wd["cpu"])
        if n >= self.fail_limit * (2 ** k) or (hot and n >= self.hot_fails * (2 ** k)):
            why = (f"watchdog: /health failed {n} times in a row" + (f", the brain at {cpu:.0f}% CPU" if hot else ""))
            if k >= self.loop_max:
                if n == self.fail_limit * (2 ** k) or (hot and n == self.hot_fails * (2 ** k)):   # once per stall
                    log.error("%s; NOT restarting: %d watchdog restarts in %d min already (a restart loop)",
                              why, k, int(self.loop_window / 60))
                    await self.audit("watchdog", "brain_restart_suppressed", f"{why}; {k} restarts in the window")
                    self.notices.append({"text": f"{config.NAME} was unresponsive again ({why[10:]}) but the watchdog "
                                                 f"left it running: it already restarted it {k} times in "
                                                 f"{int(self.loop_window / 60)} min.", "level": "warn"})
                return "suppressed"
            self.wd_restarts.append(now)
            ok2, note = await self.restart_brain(why, "watchdog")
            self.wd["fails"] = 0
            self.notices.append({"text": f"{config.NAME} was unresponsive ({why[10:]}) and was restarted by the "
                                         f"watchdog{'' if ok2 else f' — the restart failed: {note}'}.",
                                 "level": "warn"})
            return "restart"
        return "fail"

    async def flush_notices(self) -> None:
        while self.notices:
            st, _ = await self.http("POST", "/control_notice", self.notices[0], timeout=3, auth="api")
            if st != 200:
                return
            self.notices.pop(0)

    async def watchdog(self) -> None:
        while True:
            await self.sleep(self.interval)
            try:
                await self.watch_once()
            except Exception:
                log.exception("watchdog step failed")

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


# ---------------------------------------------------------------------- HTTP
def auth_error(ctl: Control, request: web.Request) -> web.Response | None:
    """The app's auth (app_api.auth_error): no token configured = 404, wrong/missing Bearer = 401."""
    if not ctl.app_token:
        return web.json_response({"error": "not found"}, status=404)
    h = request.headers.get("Authorization", "")
    tok = h[7:].strip() if h[:7].lower() == "bearer " else ""
    if not tok or not hmac.compare_digest(tok.encode(), ctl.app_token.encode()):
        return web.json_response({"error": "unauthorized"}, status=401)
    return None


def make_app(ctl: Control) -> web.Application:
    @web.middleware
    async def _auth(request, handler):
        denied = auth_error(ctl, request)
        return denied if denied is not None else await handler(request)

    app = web.Application(middlewares=[_auth])

    async def _body(req) -> dict:
        try:
            d = await req.json()
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    async def hold(req: web.Request):
        d = await _body(req)
        action = d.get("action")
        if action not in ("stop", "resume"):
            return web.json_response({"error": "action must be stop or resume"}, status=422)
        if action == "stop":
            reason = d.get("reason") if isinstance(d.get("reason"), str) else ""
            return web.json_response(await ctl.stop_aetheris(reason))
        r = await ctl.resume()
        return web.json_response(r, status=200 if r["ok"] else 503)

    async def stop_agents(req: web.Request):
        d = await _body(req)
        status, r = await ctl.stop_agents(d.get("confirm") is True)
        return web.json_response(r, status=status)

    async def state(_req: web.Request):
        return web.json_response(await ctl.control_state())

    async def health(_req: web.Request):
        return web.json_response({"ok": True, "service": "control", "pid": os.getpid(),
                                  "brain": {**ctl.wd, "last_restart": ctl.last_restart or None,
                                            "watchdog": ctl.watchdog_on}})

    app.add_routes([web.post(PREFIX + "/control/hold", hold), web.post(PREFIX + "/control/stop-agents", stop_agents),
                    web.get(PREFIX + "/control/health", health), web.get(PREFIX + "/control", state)])
    return app


def _set_name(name: bytes = b"aetheris-ctl") -> None:
    """A process name of our own (comm), so earlyoom and ps tell it apart from other python processes."""
    try:
        import ctypes
        ctypes.CDLL(None).prctl(15, ctypes.c_char_p(name), 0, 0, 0)   # PR_SET_NAME
    except Exception:
        pass


async def serve(ctl: Control | None = None) -> None:
    ctl = ctl or Control()
    runner = web.AppRunner(make_app(ctl), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, config.API_HOST, control_port()).start()
    log.info("control service on %s:%s (brain %s)%s", config.API_HOST, control_port(), ctl.brain,
             "" if ctl.app_token else " — AETHERIS_APP_TOKEN unset: the routes answer 404")
    wd = asyncio.ensure_future(ctl.watchdog()) if ctl.watchdog_on else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    await stop.wait()
    if wd:
        wd.cancel()
    await runner.cleanup()
    await ctl.close()


CLI_USAGE = """usage: python -m aetheris.control_service [serve | stop | stop-agents [--yes] | resume | status]

The out-of-band Stop: run on the brain's machine (over ssh) when the app can't reach anything. It acts directly
(the same code as the control service's routes, in this process: no brain, no control service, no HTTP needed):
  stop          Stop Aetheris: ask the brain (3 s), else kill its CLI, set the hold in the DB, restart it if wedged
  stop-agents   Stop all agents: kill agent processes on every host, mark the records stopped (--yes past 2 agents)
  resume        clear the hold
  status        what the brain's unit, health and hold look like
Prints the result as JSON (with a plain "text") and exits 0 when it did what was asked, 1 when not."""


async def cli(argv: list[str], ctl: Control | None = None) -> tuple[int, dict]:
    cmd = argv[0] if argv else "serve"
    ctl = ctl or Control()
    try:
        if cmd == "stop":
            r = await ctl.stop_aetheris("Stop from the command line (out of band)", by="owner")
            return (0 if r.get("ok") else 1), r
        if cmd == "stop-agents":
            st, r = await ctl.stop_agents("--yes" in argv or "-y" in argv)
            if st == 409:
                r = {**r, "text": r.get("error", "") + " Run again with --yes."}
            if ctl.bg:   # a sweep still finishing on a slow host: let it finish before the process exits
                await asyncio.wait(set(ctl.bg), timeout=20)
            return (0 if st == 200 and r.get("ok") else 1), r
        if cmd == "resume":
            r = await ctl.resume()
            return (0 if r.get("ok") else 1), r
        if cmd == "status":
            u = await ctl.unit()
            ok = await ctl.healthy(timeout=3)
            try:
                h = await asyncio.wait_for(asyncio.to_thread(ctl._hold_sync), 5)
            except Exception as e:
                h = {"error": str(e)}
            r = {"ok": True, "unit": u, "brain_healthy": ok, "hold": h,
                 "text": f"brain unit {u['state'] or '?'} (pid {u['pid']}), "
                         f"{'answering' if ok else 'NOT answering'}; hold {'on' if h.get('active') else 'off'}"}
            return 0, r
        return 2, {"ok": False, "text": CLI_USAGE}
    finally:
        await ctl.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout if sys.argv[1:2] in ([], ["serve"]) else sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if sys.argv[1:2] not in ([], ["serve"]):
        rc, r = asyncio.run(cli(sys.argv[1:]))
        if rc == 2:
            print(r["text"], file=sys.stderr)
        else:
            print(r.get("text", ""), file=sys.stderr)
            print(json.dumps(r, default=str))
        sys.exit(rc)
    _set_name()
    if config.API_HOST not in ("127.0.0.1", "localhost") and not config.APP_TOKEN:
        sys.exit("AETHERIS_APP_TOKEN is required when api.host is not loopback")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
