"""Proactive loop: the assistant acts without being asked (config: proactive.*, promises.*).

Every TICK_S (and shortly after startup) a cheap, deterministic audit runs first:
  - projects: workers grouped by project (threads.canonical). A project whose newest worker was interrupted
    (restart mid-turn, crash) and is not running is resumed with a resume prompt, no LLM needed.
    Idle projects with a new, unreviewed result are queued for the brain to judge (continue / done / waiting).
  - mass stops: several workers that were working last tick and stopped without finishing a turn -> root cause
    (restart, worker host unreachable or overloaded, deliberate stop) is logged and they are resumed.
  - hosts: the worker host and proactive.probe_hosts, probed in two stages (TCP connect, then a command with a
    long timeout and one retry) and classified up / slow (overloaded; alert only after slow_alert_minutes) /
    down (TCP fails down_ticks ticks in a row). quiet_hosts never alert.
  - Proton Pass: session probed and self-repaired (re-login, or a fresh session if the old one is corrupt).
  - promises: things the assistant said it would do later (promises table) and todo-style memory notes.
Only when something needs judgement does the brain run (one turn on the main conversation), and its reply is
the DM digest. Nothing changed and nothing needs the owner -> no message at all.
"""
import asyncio
import json
import logging
import re
import time

from . import availability as av
from . import config, db, host, prompts, ssh_access, threads

log = logging.getLogger("aetheris.proactive")
P = lambda k: config.get(f"proactive.{k}")  # noqa: E731

TICK_S = int(60 * float(P("tick_minutes") or 10))
STARTUP_DELAY_S = int(P("startup_delay_seconds") or 90)
MASS_STOP_MIN = int(P("mass_stop_min") or 3)  # this many working workers stopping in one tick = a mass stop
RESUME_MAX = int(P("resume_max") or 3)         # auto-resumes per worker per window, then the owner is told once
RESUME_WINDOW = int(3600 * float(P("resume_window_hours") or 6))
REVIEW_BACKOFF = [0, 3600, 3 * 3600, 6 * 3600]  # re-review an untouched idle project after these gaps
PROMISE_STALE_S = int(60 * float(config.get("promises.stale_minutes") or 30))  # open promise, no due time
PROMISE_BACKOFF = int(60 * float(config.get("promises.nag_every_minutes") or 60))  # then at most this often
NOTE_BACKOFF = 6 * 3600               # todo-style memory notes are re-checked at most this often
PROBE_HOSTS = [str(h) for h in (P("probe_hosts") or [])]  # ssh aliases; the worker host is probed via host.sh
QUIET_HOSTS = {str(h) for h in (P("quiet_hosts") or [])}  # not always on: reported, never alerted
DIGEST_REPEAT_S = int(3600 * float(P("digest_repeat_hours") or 6))
LOAD_FACTOR = float(P("load_alert_factor") or 2.0)
WS = config.WORKSTATION
STARTED = time.time()

RESUME_PROMPT = (f"({config.NAME}) Your session was interrupted ({{why}}). Continue the task where you left off: check "
                 "git status and your notes first. If the task is already complete, reply with one line starting "
                 "DONE: and a summary, and stop.")

TODO_RX = re.compile(r"\b(todo|open task|when done|dm (him|her|them|me)|report back|remind|follow up|once .* done)\b",
                     re.I)
PROMISE_RX = re.compile(
    r"[^.!?\n]*\bI(?:'ll| will| am going to|'m going to)\b[^.!?\n]*\b(report back|let you know|dm you|message you|"
    r"ping you|tell you|update you|get back to you|circle back|follow up|check (?:back|again|on it)|keep an eye|"
    r"when (?:it|that|they|this)(?:'s| is| are)? (?:done|finished|ready|back))[^.!?\n]*[.!?]?", re.I)


# ---------------------------------------------------------------- promises (persistent todo store)
def promise_add(text: str, due_ts: float | None = None, source: str = "", project: str | None = None) -> int:
    text = " ".join((text or "").split())[:500]
    dup = db.one("SELECT id FROM promises WHERE status='open' AND lower(text)=lower(?)", text)
    if dup:
        return dup["id"]
    pid = db.ex("INSERT INTO promises(text,project,due_ts,created,source) VALUES(?,?,?,?,?)",
                text, project, due_ts, time.time(), source)
    db.audit("aetheris", "promise", f"#{pid}: {text}")
    return pid


def promise_resolve(pid: int, note: str = "", status: str = "done") -> bool:
    r = db.one("SELECT status FROM promises WHERE id=?", pid)
    if not r or r["status"] != "open":
        return False
    db.ex("UPDATE promises SET status=?, done_ts=?, note=? WHERE id=?", status, time.time(), note[:500], pid)
    db.audit("aetheris", f"promise_{status}", f"#{pid}: {note[:300]}")
    return True


def open_promises() -> list:
    return db.q("SELECT * FROM promises WHERE status='open' ORDER BY id")


def promise_line(r) -> str:
    due = f" (due {av.fmt_ts(r['due_ts'])})" if r["due_ts"] else ""
    age = int((time.time() - (r["created"] or time.time())) / 60)
    return f"P{r['id']} {r['text']}{due} [open {age} min, nagged {r['nags']}x]"


def capture_promises(reply: str, source: str) -> list[int]:
    """Record every 'I'll report back / let you know / DM you when...' sentence in a reply as a promise."""
    if not config.get("promises.capture"):
        return []
    out = []
    for m in PROMISE_RX.finditer(reply or ""):
        s = m.group(0).strip()
        if len(s) > 12:
            out.append(promise_add(s, None, source))
    return out


# ---------------------------------------------------------------- project state (done / waiting / active)
def mark_project(project: str, state: str, note: str = "") -> str:
    if state not in ("done", "waiting", "active"):
        raise ValueError("state must be done|waiting|active")
    key = threads.canonical(project)
    ps = db.kv_get("project_state", {}) or {}
    ps[key] = {"state": state, "ts": time.time(), "note": note[:300], "sig": _sig(key)}
    db.kv_set("project_state", ps)
    db.audit("aetheris", "project_mark", f"{key}: {state} {note[:200]}")
    return key


def _sig(project_key: str) -> str:
    rows = [r for r in db.q("SELECT id, turns, project FROM workers ORDER BY created")
            if threads.canonical(r["project"]) == project_key]
    return f"{rows[-1]['id']}:{rows[-1]['turns']}" if rows else ""


# ---------------------------------------------------------------- probes
LIVE_CMD = ("cat /proc/loadavg; nproc; echo ---; ps -eo pcpu,comm --sort=-pcpu | sed -n 2,4p; echo ---; "
            "for p in $(pgrep -x claude); do tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null; echo; done")
SID_RX = re.compile(r"(?:--resume|--session-id) ([0-9a-fA-F-]{36})")


TCP_TIMEOUT = 5
CMD_TIMEOUT = int(P("command_timeout_seconds") or 25)  # a busy (disk-bound) host can take a while to run `true`
DOWN_TICKS = int(P("down_ticks") or 3)                  # consecutive failed TCP connects before "down"
SLOW_ALERT_S = int(60 * float(P("slow_alert_minutes") or 30))


async def tcp_ok(addr: str, port: int, timeout: float = TCP_TIMEOUT) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout)
        w.close()
        return True
    except Exception:
        return False


async def resolve(alias: str) -> tuple[str, int] | None:
    """(address, port) of an ssh host: ssh.hosts from config, else whatever `ssh -G alias` says."""
    ent = ssh_access.hosts().get(alias)
    if ent:
        return ent[1], ent[2]
    try:
        p = await asyncio.create_subprocess_exec("ssh", "-G", alias, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 5)
    except Exception:
        return None
    kv = dict(line.split(" ", 1) for line in out.decode().splitlines() if " " in line)
    return (kv.get("hostname") or alias), int(kv.get("port") or 22)


async def _two_stage(alias: str | None, command) -> str:
    """Stage 1: TCP connect (skipped for the local machine). Stage 2: run a command with a long timeout, retried
    once. -> 'up' | 'slow' (TCP fine, commands time out: overloaded, e.g. disk-bound) | 'unreachable'."""
    if alias:
        ap = await resolve(alias)
        if ap and not await tcp_ok(*ap):
            return "unreachable"
    for _ in range(2):
        if await command():
            return "up"
    return "slow"


async def probe_worker_host() -> dict:
    """{'ok', 'state', 'load', 'cpus', 'top', 'sessions'}: two-stage, like every other host."""
    res: dict = {}

    async def cmd() -> bool:
        rc, out = await host.sh(LIVE_CMD, CMD_TIMEOUT)
        if rc != 0 or "---" not in out:
            res["err"] = out.strip()[-200:]
            return False
        head, top, procs = (out.split("---", 2) + ["", ""])[:3]
        lines = head.split()
        try:
            load, cpus = float(lines[0]), int(lines[5])
        except Exception:
            load, cpus = 0.0, 1
        res.update(load=load, cpus=cpus, top=" ".join(top.split())[:160], sessions=set(SID_RX.findall(procs)))
        return True
    state = await _two_stage(config.WORKER_HOST or None, cmd)
    return {"ok": state == "up", "state": state, **res}


async def probe_host(name: str) -> str:
    async def cmd() -> bool:
        return (await ssh_access.run(name, "true", CMD_TIMEOUT, audit=False)).startswith("exit 0")
    return await _two_stage(name, cmd)


def _probe_state(v) -> str:
    """Probe results may be a state string, a bool (True=up, False=no TCP) or an exception."""
    if isinstance(v, str) and v in ("up", "slow", "unreachable"):
        return v
    return "up" if v is True else "unreachable"


def classify(name: str, probe: str, st: dict, now: float, quiet: bool = False) -> tuple[dict, str | None]:
    """Fold one probe into a host's state. -> (new state record, alert line or None).
    up: fine. slow: reachable but commands time out (overloaded); alert only after SLOW_ALERT_S of it.
    down: TCP connect failed DOWN_TICKS ticks in a row; a shorter TCP blip keeps the previous state."""
    st = dict(st or {})
    if probe == "unreachable":
        st["tcp_fail"] = st.get("tcp_fail", 0) + 1
        state = "down" if st["tcp_fail"] >= DOWN_TICKS else (st.get("state") or "up")
    else:
        st["tcp_fail"] = 0
        state = probe
    st["state"] = state
    st["slow_since"] = (st.get("slow_since") or now) if state == "slow" else None
    alert = None
    if not quiet:
        if state == "down" and st.get("alerted") != "down":
            alert, st["alerted"] = f"{name} is DOWN (no connection for {st['tcp_fail']} checks in a row)", "down"
        elif state == "slow" and now - st["slow_since"] >= SLOW_ALERT_S and st.get("alerted") != "slow":
            mins = int((now - st["slow_since"]) / 60)
            alert, st["alerted"] = (f"{name} is up but overloaded (disk-bound?): commands have been timing out for "
                                    f"{mins} min"), "slow"
        elif state == "up" and st.get("alerted") in ("down", "slow"):
            alert, st["alerted"] = f"{name} is reachable again", None
    return st, alert


def _host_line(h: str, st: dict, now: float) -> str:
    s = st.get("state") or "?"
    if s == "slow":
        return f"{h} slow ({int((now - st['slow_since']) / 60)} min)"
    if st.get("tcp_fail") and s != "down":
        return f"{h} {s} (no TCP {st['tcp_fail']}/{DOWN_TICKS})"
    return f"{h} {s}"


# ---------------------------------------------------------------- the audit
class Audit:
    def __init__(self):
        self.actions: list[str] = []   # done deterministically (resumed, logged)
        self.alerts: list[str] = []    # the owner should hear these
        self.review: list[str] = []    # needs the brain's judgement
        self.info: list[str] = []      # status, for the report only
        self.reviewed_keys: list[str] = []

    def report(self) -> str:
        sec = [("Done automatically", self.actions), ("Alerts", self.alerts), ("Needs judgement", self.review),
               ("Status", self.info)]
        return "\n".join(f"{h}:\n" + "\n".join(f"- {x}" for x in xs) for h, xs in sec if xs) or "All clear."


def _working(w, sessions: set | None) -> bool:
    """Actually working now: a turn in flight here, or an orphaned session still running on the worker host."""
    if w.busy:
        return True
    ours = w.proc is not None and w.proc.returncode is None
    return bool(sessions) and not ours and w.session_id in sessions


def _alive(w, sessions: set | None) -> bool:
    return w.busy or (w.proc is not None and w.proc.returncode is None) or bool(sessions and w.session_id in sessions)


def _may_resume(wid: str) -> tuple[bool, bool]:
    """(allowed now, limit just reached)."""
    log_ = db.kv_get("resume_log", {}) or {}
    ts = [t for t in log_.get(wid, []) if time.time() - t < RESUME_WINDOW]
    return len(ts) < RESUME_MAX, len(ts) == RESUME_MAX


def _note_resume(wid: str):
    log_ = db.kv_get("resume_log", {}) or {}
    log_[wid] = [t for t in log_.get(wid, []) if time.time() - t < RESUME_WINDOW] + [time.time()]
    db.kv_set("resume_log", log_)


async def _resume(w, why: str, a: Audit, manager) -> bool:
    ok, _ = _may_resume(w.id)
    if not ok:
        told = db.kv_get("resume_gaveup", {}) or {}
        if told.get(w.id) is None:
            told[w.id] = time.time()
            db.kv_set("resume_gaveup", told)
            a.alerts.append(f"{w.project}: worker {w.id} keeps stopping ({why}); auto-resumed {RESUME_MAX}x in "
                            f"{RESUME_WINDOW // 3600}h, leaving it for a look")
        return False
    if manager.busy_in(w.cwd):
        return False
    try:
        await w.send(RESUME_PROMPT.format(why=why))
    except Exception as e:
        a.alerts.append(f"{w.project}: resuming {w.id} failed: {type(e).__name__}: {e}"[:300])
        return False
    _note_resume(w.id)
    interrupted = db.kv_get("interrupted_workers", {}) or {}
    if interrupted.pop(w.id, None) is not None:
        db.kv_set("interrupted_workers", interrupted)
    db.audit("aetheris", "auto_resume", f"{w.id} ({w.project}): {why}")
    a.actions.append(f"resumed {w.id} ({threads.title(w.project)}): {why}")
    return True


async def audit(manager, act: bool = True, probe_worker_host_fn=None, probe_host_fn=None, pass_health_fn=None) -> Audit:
    """The deterministic audit. act=False: report only (no resumes, no state writes)."""
    a = Audit()
    now = time.time()
    pc = await (probe_worker_host_fn or probe_worker_host)()
    sessions = pc.get("sessions") if pc.get("ok") else None

    # ---- hosts: two-stage probes; up | slow (overloaded, alert after a while) | down (TCP fails N ticks)
    names = PROBE_HOSTS
    ups = await asyncio.gather(*((probe_host_fn or probe_host)(h) for h in names), return_exceptions=True)
    probes_ = {WS: pc.get("state") or ("up" if pc.get("ok") else "unreachable")} | \
              {h: _probe_state(u) for h, u in zip(names, ups)}
    prev = db.kv_get("proactive_hoststate", {}) or {}
    new = {}
    for h, pr in probes_.items():
        new[h], alert = classify(h, pr, prev.get(h, {}), now, quiet=h in QUIET_HOSTS)
        if alert:
            a.alerts.append(alert)
    a.info.append("hosts: " + ", ".join(_host_line(h, st, now) for h, st in new.items()))
    if act:
        db.kv_set("proactive_hoststate", new)
    if pc.get("ok"):
        a.info.append(f"{WS} load {pc['load']:.1f} on {pc['cpus']} cpus; top: {pc['top']}")
        if pc["load"] > LOAD_FACTOR * pc["cpus"] and (now - (db.kv_get("proactive_load_alert", 0) or 0)) > 3600:
            a.alerts.append(f"{WS} is overloaded: load {pc['load']:.0f} on {pc['cpus']} cpus (top: {pc['top']})")
            if act:
                db.kv_set("proactive_load_alert", now)

    # ---- mass stops: working last tick, not working now, and no turn finished in between
    snap = db.kv_get("proactive_snapshot", {}) or {}
    prev_working = snap.get("working", {}) if now - snap.get("ts", 0) < 3 * TICK_S else {}
    working_now = {w.id: w.turns for w in manager.workers.values() if _working(w, sessions)}
    dropped = [wid for wid, turns in prev_working.items()
               if wid not in working_now and (manager.get(wid) is None or manager.get(wid).turns <= turns)]
    if len(dropped) >= MASS_STOP_MIN and sessions is not None:
        causes = []
        if STARTED > snap.get("ts", 0):
            causes.append(f"{config.NAME} restarted (service restart or deploy) and cut the links to the workers")
        if pc.get("state") == "slow":
            causes.append(f"{WS} overloaded (commands timing out, likely disk-bound)")
        elif not pc.get("ok"):
            causes.append(f"{WS} was unreachable")
        elif pc["load"] > LOAD_FACTOR * pc["cpus"]:
            causes.append(f"{WS} overloaded (load {pc['load']:.0f}/{pc['cpus']} cpus, top: {pc['top']})")
        deliberate = (db.kv_get("last_deliberate_stop", 0) or 0) > snap.get("ts", 0)
        if deliberate:
            causes.append("a deliberate stop (/stop or workers stop)")
        cause = "; ".join(causes) or "unknown (they exited together; see journalctl --user -u aetheris)"
        msg = f"mass stop: {len(dropped)} workers stopped at once ({', '.join(dropped)}). Root cause: {cause}"
        log.warning(msg)
        if act:
            db.audit("aetheris", "mass_stop", msg)
        a.alerts.append(msg)
        if act and not deliberate:
            for wid in dropped:
                w = manager.get(wid)
                if w and w.status != "stopped" and not _alive(w, sessions):
                    await _resume(w, "mass stop: " + cause[:120], a, manager)
    if act:
        db.kv_set("proactive_snapshot", {"ts": now, "working": working_now})

    # ---- projects
    rows = db.q("SELECT * FROM workers ORDER BY created")
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(threads.canonical(r["project"]), []).append(r)
    ps = db.kv_get("project_state", {}) or {}
    rv = db.kv_get("proactive_reviewed", {}) or {}
    interrupted = db.kv_get("interrupted_workers", {}) or {}
    pending = {r["worker_id"] for r in db.q("SELECT worker_id FROM questions WHERE status='pending'")}
    for key, rs in by.items():
        latest = rs[-1]
        if latest["status"] in ("stopped", "gone"):
            continue  # archived, deliberately stopped, or superseded: not an open project
        st = ps.get(key, {})
        sig = f"{latest['id']}:{latest['turns']}"
        if st.get("state") == "done" and st.get("sig") == sig:
            continue
        ws = [manager.get(r["id"]) for r in rs if manager.get(r["id"])]
        if any(_working(w, sessions) for w in ws):
            a.info.append(f"{threads.title(key)}: running")
            continue
        if any(r["id"] in pending for r in rs):
            a.info.append(f"{threads.title(key)}: waiting on the owner's answer to a worker question")
            continue
        if st.get("state") == "waiting" and st.get("sig") == sig:
            a.info.append(f"{threads.title(key)}: waiting on the owner ({st.get('note') or 'marked'})")
            continue
        w = manager.get(latest["id"])
        if w is None:
            continue
        if w.kind == "planner" and latest["status"] != "exited" and latest["id"] not in interrupted:
            a.info.append(f"{threads.title(key)}: planner idle, waiting on the owner in its thread")
            continue
        if sessions is None:
            a.info.append(f"{threads.title(key)}: not checked ({WS} {pc.get('state') or 'unreachable'}, can't resume)")
            continue
        if (latest["id"] in interrupted or latest["status"] == "exited") and not _alive(w, sessions):
            why = f"{config.NAME} restarted mid-turn" if latest["id"] in interrupted else "the worker process exited"
            if act:
                await _resume(w, why, a, manager)
            else:
                a.review.append(f"{threads.title(key)}: {w.id} interrupted ({why}); would be resumed")
            continue
        r = rv.get(key, {})
        n = r.get("n", 0) if r.get("sig") == sig else 0
        gap = REVIEW_BACKOFF[min(n, len(REVIEW_BACKOFF) - 1)]
        if r.get("sig") == sig and now - r.get("ts", 0) < max(gap, TICK_S - 30):
            a.info.append(f"{threads.title(key)}: idle (reviewed, next look in "
                          f"{int((r['ts'] + gap - now) / 60)} min)")
            continue
        res = " ".join((latest["last_result"] or "").split())
        res = res if len(res) <= 900 else "…" + res[-900:]
        age = int((now - (latest["created"] or now)) / 3600)
        a.review.append(f"project {threads.title(key)} (key {key}): newest worker {w.id} [{w.kind}] in "
                        f"{config.tilde(w.cwd)}, idle, {latest['turns']} turns, started {age}h ago, thread_id "
                        f"{latest['thread_id']}. Task: {(latest['task'] or '')[:200]}. Last result: {res or '(none)'}")
        a.reviewed_keys.append(key)
        if act:
            rv[key] = {"sig": sig, "ts": now, "n": n + 1}
    if act:
        db.kv_set("proactive_reviewed", rv)

    # ---- secrets vault: probe + self-repair every tick (alerts only on change / expiry warning)
    from . import pass_vault
    if act and (pass_health_fn or pass_vault.enabled()):
        try:
            if pass_health_fn is None:
                pass_health_fn = pass_vault.health
            for line in await pass_health_fn():
                (a.actions if "repaired automatically" in line or "works again" in line else a.alerts).append(line)
        except Exception as e:
            log.warning("pass health check failed: %r", e)

    # ---- promises + todo-style notes
    for p in open_promises():
        due = p["due_ts"] and now >= p["due_ts"]
        stale = not p["due_ts"] and now - (p["created"] or now) > PROMISE_STALE_S
        if (due or stale) and now - (p["last_review"] or 0) > PROMISE_BACKOFF:
            a.review.append("open promise " + promise_line(p))
            if act:
                db.ex("UPDATE promises SET last_review=?, nags=nags+1 WHERE id=?", now, p["id"])
        else:
            a.info.append("open promise " + promise_line(p))
    seen = db.kv_get("proactive_notes", {}) or {}
    for m in av.active_memories():
        if m["kind"] in ("note", "fact") and TODO_RX.search(m["text"] or ""):
            if now - seen.get(str(m["id"]), 0) > NOTE_BACKOFF:
                a.review.append(f"memory todo #{m['id']}: {m['text'][:300]}")
                seen[str(m["id"])] = now
    if act:
        db.kv_set("proactive_notes", seen)
    return a


# ---------------------------------------------------------------- the brain step + digest
def _recent_deliveries(hours: float = 3) -> str:
    rows = db.q("SELECT ts, detail FROM audit WHERE action LIKE 'deliver:%' AND ts > ? ORDER BY ts DESC LIMIT 15",
                time.time() - hours * 3600)
    return "\n".join(f"- {av.fmt_ts(r['ts'])}: {r['detail'][:200]}" for r in rows) or "(none)"


async def tick(bot, use_llm: bool = True) -> Audit:
    from .brain import brain
    from .workers import manager
    a = await audit(manager)
    digest = ""
    if a.review and use_llm:
        if "main" in brain.inflight:
            log.info("proactive: the main conversation is mid-turn; judgement deferred to the next tick")
            rv = db.kv_get("proactive_reviewed", {}) or {}
            for k in a.reviewed_keys:
                rv.pop(k, None)
            db.kv_set("proactive_reviewed", rv)
        else:
            prompt = (prompts.proactive_brief() + "\n\nAudit:\n" + a.report() + "\n\nRecent deliveries to the owner:\n"
                      + _recent_deliveries())
            try:
                out = (await brain.handle("main", prompt, "background: proactive loop (the owner is not watching)")).strip()
            except Exception:
                log.exception("proactive brain step failed")
                out = ""
            if out and not out.upper().startswith("NOTHING"):
                digest = out
    # routine auto-resumes/restarts alone never DM the owner: they go to #audit silently. Alerts the main
    # context did not phrase are handed to it as input (never sent as a standalone digest).
    if not digest and a.alerts:
        alert = "; ".join(a.alerts)
        last = db.kv_get("proactive_last_alert", {}) or {}
        if last.get("text") != alert or time.time() - last.get("ts", 0) > DIGEST_REPEAT_S:
            db.kv_set("proactive_last_alert", {"text": alert, "ts": time.time()})
            await bot.report_to_main("the proactive audit raised: " + alert, "normal")
    if not digest and a.actions:
        try:
            await bot.audit_post("Proactive loop:\n" + "\n".join(a.actions))
        except Exception:
            log.debug("audit post failed", exc_info=True)
    if digest:
        last = db.kv_get("proactive_last_digest", {}) or {}
        if last.get("text") != digest or time.time() - last.get("ts", 0) > DIGEST_REPEAT_S:
            db.kv_set("proactive_last_digest", {"text": digest, "ts": time.time()})
            await bot.deliver(digest, "normal")
            try:
                await bot.audit_post("Proactive loop:\n" + "\n".join(a.alerts + a.actions)
                                     if (a.alerts or a.actions) else "Proactive loop: digest sent")
            except Exception:
                log.debug("audit post failed", exc_info=True)
    log.info("proactive tick: %d actions, %d alerts, %d reviews%s", len(a.actions), len(a.alerts), len(a.review),
             ", digest sent" if digest else "")
    return a


_lock = asyncio.Lock()


async def run_once(bot, use_llm: bool = True) -> Audit | None:
    if _lock.locked():
        return None
    async with _lock:
        db.kv_set("proactive_last_tick", time.time())
        return await tick(bot, use_llm)


async def loop(bot):
    await asyncio.sleep(STARTUP_DELAY_S)
    while True:
        try:
            await run_once(bot)
        except Exception:
            log.exception("proactive tick failed")
        await asyncio.sleep(TICK_S)
