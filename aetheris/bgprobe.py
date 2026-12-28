"""Background work of idle workers: a worker whose turn ended may still be waiting on shells it started in the
background (a CI watch, a build, a sleep/poll loop). Those are `bash -c source ~/.claude/shell-snapshots/...`
children of its `claude` process on the worker host. Between turns they mean "working in background", not idle;
and an idle-suspend must not kill them.

One `ps` on the worker host every PROBE_S (while any worker is not mid-turn: also finds sessions cut off by a
restart that still run on the host); each worker gets
`bg_waiting` (one short name per background shell, e.g. "gh run", "cargo test") and `bg_checked`."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

from . import config, db

log = logging.getLogger("aetheris.bgprobe")

PROBE_S = 20
_SNAPSHOT = "/.claude/shell-snapshots/snapshot-"
_UUID = re.compile(r"^[0-9a-fA-F-]{16,}$")
_PS = ["ps", "-eo", "pid=,ppid=,args=", "-ww"]


def _base(tok: str) -> str:
    return os.path.basename(tok.strip("'\""))


def short_name(args: str) -> str:
    """'/usr/bin/gh run watch 123 --exit-status' -> 'gh run'; 'cargo test -q' -> 'cargo test'; 'sleep 30' -> 'sleep'."""
    toks = args.split()
    if not toks:
        return "shell"
    i = 0
    while i < len(toks) - 1 and (toks[i] in ("env", "nice", "timeout", "nohup", "stdbuf") or "=" in toks[i]
                                 or re.fullmatch(r"-\S+|\d+[smh]?", toks[i])):
        i += 1
    name = _base(toks[i])
    if name in ("python", "python3", "node", "bash", "sh") and i + 1 < len(toks) and not toks[i + 1].startswith("-"):
        return f"{name} {_base(toks[i + 1])}"[:40]
    if name in ("sleep", "tail", "watch"):
        return name
    nxt = toks[i + 1] if i + 1 < len(toks) else ""
    if nxt and re.fullmatch(r"[A-Za-z][A-Za-z0-9_:-]{1,24}", nxt):
        return f"{name} {nxt}"[:40]
    return name[:40]


def parse_ps(text: str) -> dict[str, list[str]]:
    """`ps -eo pid=,ppid=,args=` output -> {claude session id: [short name per background shell]} for every
    claude process (sessions without background shells map to [])."""
    procs: dict[int, tuple[int, str]] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        procs[int(parts[0])] = (int(parts[1]), parts[2])
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _) in procs.items():
        kids.setdefault(ppid, []).append(pid)
    out: dict[str, list[str]] = {}
    for pid, (_, args) in procs.items():
        toks = args.split()
        if not toks or _base(toks[0]) != "claude":
            continue
        sid = next((toks[j + 1] for j, t in enumerate(toks[:-1]) if t in ("--resume", "--session-id", "-r")
                    and _UUID.match(toks[j + 1])), None)
        if not sid:
            sid = _runner_wid(pid, procs)   # an Agent SDK session: no flag; keyed "wid:<id>" (probe_once maps it)
        if not sid:
            continue
        names = []
        for c in sorted(kids.get(pid, [])):
            if _SNAPSHOT not in procs[c][1]:
                continue
            gk = sorted(kids.get(c, []))
            names.append(short_name(procs[gk[0]][1]) if gk else "shell")
        out[sid] = names
    return out


_RUNNER = re.compile(r"aetheris\.agent_runner\s+serve\s+(w[0-9a-z]+)\b")


def _runner_wid(pid: int, procs: dict) -> str | None:
    """'wid:<id>' when an ancestor of this claude process is the detached runner (agent_runner serve <wid> ...)."""
    seen = set()
    while pid in procs and pid not in seen:
        seen.add(pid)
        pid = procs[pid][0]
        if pid in procs:
            m = _RUNNER.search(procs[pid][1])
            if m:
                return "wid:" + m.group(1)
    return None


def by_session(found: dict, workers) -> dict:
    """Map the 'wid:<id>' keys of parse_ps to those workers' session ids (unknown workers are dropped)."""
    sids = {w.id: w.session_id for w in workers if getattr(w, "session_id", None)}
    out = {}
    for k, v in found.items():
        if k.startswith("wid:"):
            sid = sids.get(k[4:])
            if not sid:
                r = db.one("SELECT session_id FROM workers WHERE id=?", k[4:])
                sid = r["session_id"] if r else None
            if sid:
                out.setdefault(sid, v)
        else:
            out[k] = v
    return out


async def run_ps() -> str | None:
    if config.WORKER_HOST:
        from . import host
        argv = ["ssh", *host.ssh_opts(), config.WORKER_HOST, " ".join(_PS)]
    else:
        argv = _PS
    try:
        p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 20)
    except Exception as e:
        log.debug("ps on the worker host failed: %r", e)
        return None
    return out.decode(errors="replace") if p.returncode == 0 else None


# every claude session running on the worker host at the last probe (incl. ones cut off from us by a restart)
live: dict[str, list[str]] = {}
live_at = 0.0


def is_live(session_id: str, now: float | None = None) -> bool:
    """The session runs on the worker host (per a probe at most 3 periods old)."""
    return bool(session_id) and session_id in live and (now or time.time()) - live_at < 3 * PROBE_S + 10


def _key(w) -> tuple:
    return (tuple(getattr(w, "bg_waiting", None) or []), getattr(w, "_bg_live", False))


def apply(workers, found: dict[str, list[str]], now: float | None = None) -> list:
    """Store each worker's background shells (and whether its session runs on the host) -> the changed ones."""
    global live, live_at
    now = now or time.time()
    live, live_at = dict(found), now
    changed = []
    for w in workers:
        before = _key(w)
        w.bg_waiting = list(found.get(w.session_id, [])) if not w.busy else []
        w._bg_live = w.session_id in found
        w.bg_checked = now
        if _key(w) != before:
            changed.append(w)
    return changed


async def probe_once(manager) -> None:
    ws = [w for w in list(manager.workers.values()) if not w.busy]
    if not ws:
        for w in apply(list(manager.workers.values()), live):
            w._app_state()
        return
    text = await run_ps()
    if text is None:
        return
    ws = list(manager.workers.values())
    for w in apply(ws, by_session(parse_ps(text), ws)):
        w._app_state()


async def loop(manager) -> None:
    """Forever: probe, and re-announce state when a worker's recent-activity window closes."""
    while True:
        try:
            await probe_once(manager)
            for w in list(manager.workers.values()):
                w._app_state()     # re-evaluated every pass (sent only when it changed): running decays to idle
        except Exception:
            log.exception("background probe failed")
        await asyncio.sleep(PROBE_S)


_task: asyncio.Task | None = None


started_at = 0.0   # when this process started probing (0 = never): before its first probe nothing is known


def start(manager) -> None:
    global _task, started_at
    started_at = started_at or time.time()
    if _task is None or _task.done():
        _task = asyncio.create_task(loop(manager))
