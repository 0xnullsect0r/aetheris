"""Two states only (config `runstate`): every project is either RUNNING (an agent actively working) or ARCHIVED (done,
verified). An agent never sits suspended, idle, orphaned or waiting, not even "waiting on the owner".

The only valid reasons for an open project's agent not to run this tick (published per project, see publish()):

  paused     the owner explicitly paused it, hard-stopped its agent, or left it outside their focus list
  held       the owner's emergency hold (Stop Aetheris) is on
  compute    no headroom across the worker hosts (the main host, extra worker hosts) and the brain host:
             load per CPU or memory over workers.max_load_per_cpu / workers.max_mem_percent, or the live-agent cap
  budget     the weekly Claude budget is at or over pace (governor)
  starting   the loop just sent it its next step this tick (it is running by the next tick)

Anything else is a VIOLATION, which enforce() fixes in the same tick: the agent's last result says done -> verified
and archived (with the restore trigger recorded); otherwise it gets a concrete next step (open items from its
HANDOFF / PLAN / LOOSE-ENDS / TODO files and its last result). Owner-only items never stop it: they go into one
bundled note for the owner while the agent carries on with everything else.

Questions never block: an agent's ask_human returns after a short wait (the agent continues with its
recommendation), and any question still pending after runstate.auto_answer_minutes is answered with the
recommended option (the first option, else "go with your recommendation"); the owner is told in the bundle.

Under budget pace (governor) with compute headroom, archived-but-unfinished projects (archived at the resume cap or
for compute) are restored and resumed, a wave per tick, so the week's usage reaches 100% by the reset.

Every tick the state of every project is published (kv project_run, app event run_state on its thread, the thread
list's `run` field) and a violation that survives two ticks is alerted (it means a fix did not take)."""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time

from . import config, db, threads

log = logging.getLogger("aetheris.runstate")

STATES = ("running", "starting", "archived", "paused", "held", "compute", "budget", "violation")
VALID_IDLE = frozenset({"archived", "held", "starting", "approval", "scheduled", "reviewing"})
KV_RUN = "project_run"              # key -> {"state", "reason", "at"}
KV_VIOL = "runstate_violations"     # key -> {"first", "ticks"}
KV_RESTORE = "archive_restore"      # key -> {"trigger", "at", "revive": bool}
KV_OWNER = "owner_items_bundle"     # key -> {"items", "at", "told"}
KV_DETACHED = "questions_detached"  # qid -> wid: ask_human returned before the answer; deliver it as a message


def cfg(key: str, default=None):
    return config.get(f"runstate.{key}", default)


def enabled() -> bool:
    return bool(cfg("enabled", True))


# ---------------------------------------------------------------- causes (pure)
_COMPUTE_RX = re.compile(r"\b(loaded|load\b|memory|capacity|cap \(|auto-resume cap|agents (?:are |already )?"
                         r"running|wave is full|headroom|unreachable|overloaded|moving back to the main worker host)",
                         re.I)
_BUDGET_RX = re.compile(r"\b(budget|usage|pace|week(?:ly)? )", re.I)
_WORKING_RX = re.compile(r"another agent is working in the same repo|session is still writing", re.I)
_STARTING_RX = re.compile(r"answer goes to its agent|answer to its question was (?:acted on|just given)", re.I)
_SCHEDULED_RX = re.compile(r"^scheduled\b", re.I)
_WAIT_OWNER_RX = re.compile(r"^waiting on you:", re.I)
_GAP_RX = re.compile(r"^its DONE was sent back with the open gaps", re.I)
_REVIEW_RX = re.compile(r"^reviewing\b", re.I)
_APPROVAL_RX = re.compile(r"awaiting the owner's approval|its DONE is being checked", re.I)
_OWNER_RX = re.compile(r"\b(focus mode|paused by the owner|archived)\b", re.I)


def cause_of(text: str) -> str | None:
    """Map a refusal's wording to a valid cause: budget | compute | paused | None (= not a valid reason)."""
    t = text or ""
    if _BUDGET_RX.search(t):
        return "budget"
    if _COMPUTE_RX.search(t):
        return "compute"
    if _OWNER_RX.search(t):
        return "paused"
    return None


def classify(p: dict) -> tuple[str, str]:
    """(state, reason) of one project from a snapshot dict (pure; tests drive it): archived (approved by the
    owner), held (the owner's emergency Stop), running (a turn in flight, or another agent live in its repo) or
    starting (its agent was started this tick). The owner's rule (12-27): anything else, including paused, a
    stopped agent, compute or the budget, is a violation the invariant fixes at once."""
    if p.get("archived"):
        return "archived", "done and archived (approved)"
    if p.get("held"):
        return "held", "the owner's hold (Stop) is on"
    if p.get("busy"):
        return "running", "an agent is working"
    if p.get("started"):
        return "starting", p.get("started") if isinstance(p.get("started"), str) else "next step sent this tick"
    why = p.get("refused") or (p.get("paused") if isinstance(p.get("paused"), str) else "") or ""
    if _WORKING_RX.search(why):
        return "running", why
    if _STARTING_RX.search(why):
        return "starting", why
    if _WAIT_OWNER_RX.search(why):
        return "owner", why           # DONE with only owner-only items: shown with the items, nothing re-sent
    if _GAP_RX.search(why):
        return "starting", why        # sent back with its gaps: it is working on them
    if _SCHEDULED_RX.search(why):
        return "scheduled", why       # a timer-driven job whose timer is active: it runs on its schedule
    if _REVIEW_RX.search(why):
        return "reviewing", why
    if _APPROVAL_RX.search(why):
        # finished and verified (or its whole-project check is out): the owner decides; not poked every tick
        return "approval", why
    return "violation", why or "no agent running"


def violations(projects: dict[str, dict]) -> list[str]:
    """The keys whose state is a violation (pure)."""
    return sorted(k for k, p in projects.items() if classify(p)[0] == "violation")


# ---------------------------------------------------------------- compute and budget
def budget_state(now: float | None = None) -> tuple[str, str]:
    """('over' | 'under' | 'unknown', why): over = weekly usage at or over pace (the straight line to 100% at the
    reset); under = room left this week."""
    from . import governor
    try:
        st = governor.state(now)
    except Exception:
        return "unknown", "usage unknown"
    if not st.get("known"):
        return "unknown", "usage unknown"
    used, budget = float(st["used"]), float(st["budget"])
    why = f"week {used:.0f}% used vs {budget:.0f}% pace"
    return ("over" if used >= budget or used >= 100 else "under"), why


async def compute_state(manager) -> tuple[bool, str]:
    """(headroom, why): any enabled worker host under its limits (agent cap, load per CPU, memory). The brain host
    (this machine) counts too: when it is overloaded nothing new starts."""
    from . import placement
    lines, room = [], False
    try:
        brain = local_load()
        why = placement.over_limits(brain)
        if why:
            return False, f"the brain host is {why}"
    except Exception:
        pass
    try:
        hs = [h for h in placement.hosts().values() if h.enabled]
    except Exception:
        return True, "hosts unknown"
    for h in hs:
        live = placement.live_on(manager, h.id)
        if live >= h.max_agents:
            lines.append(f"{h.label} full ({live}/{h.max_agents})")
            continue
        try:
            ld = await placement.host_load(h)
        except Exception:
            ld = {}
        why = placement.over_limits(ld)
        if why:
            lines.append(f"{h.label} {why}")
            continue
        room = True
    return room, ("; ".join(lines) or "headroom")


def local_load() -> dict:
    import os
    try:
        l1 = os.getloadavg()[0]
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0])
        return {"load1": l1, "cpus": os.cpu_count() or 1,
                "mem_percent": 100 * (mem["MemTotal"] - mem["MemAvailable"]) / mem["MemTotal"]}
    except Exception:
        return {}


# ---------------------------------------------------------------- next step
OPEN_FILES = ("HANDOFF.md", "PLAN.md", "LOOSE-ENDS.md", "TODO.md")   # not ledgers: they are history
OPEN_CMD = ("cd {q} 2>/dev/null || exit 0; for f in " + " ".join(OPEN_FILES) + "; do [ -f \"$f\" ] && "
            "grep -nE '^\\s*[-*] \\[ \\]|^\\s*(TODO|NEXT|OPEN)\\b|^\\s*[-*] TODO\\b' \"$f\" 2>/dev/null "
            "| head -5 | sed \"s|^|$f:|\"; done")
_FOLLOW_RX = re.compile(r"[^.\n]*\b(still (?:need|to do|have to)(?!s?\s+(?:his|her|their|your|an?\s+owner|the\s+owner)\b)"
                        r"(?! ?ed\b)\b|remaining:|todo\b|not yet done\b|not done yet\b|"
                        r"pending:|next step:|follow[- ]up:|open items?:)[^.\n]*", re.I)


def open_items(file_lines: str, result: str) -> list[str]:
    """Concrete open items: unchecked boxes / TODO lines from the project's notes, then follow-up phrases of the
    agent's last result (pure)."""
    items = []
    for line in (file_lines or "").splitlines():
        line = line.strip()
        if line:
            items.append(line[:200])
    for m in _FOLLOW_RX.finditer(result or ""):
        s = m.group(0).strip()
        pre = s[:s.lower().find(m.group(1).lower())]
        if pre.count('"') % 2 or pre.count("`") % 2 or pre.count("“") > pre.count("”"):
            continue     # the marker is quoted (the agent describing markers), not an open item
        if s and s not in items:
            items.append(s[:200])
    return items[:6]


async def next_step(w, result: str) -> str:
    from . import placement
    out = ""
    try:
        target, _ = placement.target_of(w)
        rc, out = await placement.sh(target, OPEN_CMD.format(q=shlex.quote(config.expand(w.cwd))), 30)
    except Exception:
        out = ""
    return next_step_message(open_items(out, result))


def next_step_message(items: list[str]) -> str:
    lead = f"({config.NAME}) Next step (the loop keeps every project running until it is done and archived). "
    if items:
        body = "Open items found in your notes / last result:\n" + "\n".join(f"- {i}" for i in items) + \
               "\nDo the first one that is not done now, then the next."
    else:
        body = ("Re-read your HANDOFF / PLAN and the task, pick the next concrete unfinished step and do it now.")
    return (lead + body + f" Never stop to wait for {config.OWNER}: anything only {config.OWNER} can do, list it on "
            "a line starting OWNER-ONLY: and carry on with everything else, assuming your recommended option. "
            "When everything is finished and verified (committed, pushed, deployed where that applies), reply with "
            "one line starting DONE: and the evidence.")


def owner_continue_message(items: str) -> str:
    return (f"({config.NAME}) Noted the items only {config.OWNER} can do ({items[:300]}); they are bundled for "
            f"{config.OWNER}. Don't wait for them: continue now with everything else in the project, assuming your "
            "recommended option where a decision is pending. If truly nothing else is left, reply with one line "
            "starting DONE: and the restore trigger (what must happen before work can resume). If work is due at a "
            "known time, add a line RESUME-AT: with its ISO date, time and UTC offset: you are resumed then.")


# ---------------------------------------------------------------- owner bundle, restore triggers
def bundle_owner(key: str, items: str, now: float | None = None) -> bool:
    """Record owner-only items for one bundled note. -> True if new (not told before)."""
    b = db.kv_get(KV_OWNER, {}) or {}
    e = b.get(key) or {}
    if e.get("items") == items[:600]:
        return False
    b[key] = {"items": items[:600], "at": now or time.time(), "told": False}
    db.kv_set(KV_OWNER, b)
    return True


def flush_owner_bundle(a) -> str | None:
    """One alert line with every owner item not told yet (the tick's digest carries it)."""
    b = db.kv_get(KV_OWNER, {}) or {}
    new = [(k, e) for k, e in b.items() if not e.get("told")]
    if not new:
        return None
    for k, e in new:
        e["told"] = True
    db.kv_set(KV_OWNER, b)
    line = (f"For {config.OWNER} when convenient (agents keep working meanwhile): "
            + "; ".join(f"{threads.title(k)}: {e['items'][:240]}" for k, e in new))
    a.alerts.append(line[:1500])
    return line


def note_restore(key: str, trigger: str, revive: bool) -> None:
    r = db.kv_get(KV_RESTORE, {}) or {}
    r[threads.canonical(key)] = {"trigger": trigger[:300], "at": time.time(), "revive": bool(revive)}
    db.kv_set(KV_RESTORE, r)


def archive(key: str, why: str, trigger: str, revive: bool = False) -> None:
    """Archive with the owner's recorded approval only (proactive.mark_project raises approvals.NotApproved)."""
    from . import proactive
    proactive.mark_project(key, "done", f"{why}; restore when: {trigger}"[:300], by="rule")
    note_restore(key, trigger, revive)


def proactive_sig(latest) -> str:
    from . import proactive
    try:
        return proactive.row_sig(latest)
    except Exception:
        return str(latest.get("last_result") if hasattr(latest, "get") else "")[-200:]


# ---------------------------------------------------------------- questions never block
def recommended(options: list) -> str:
    opts = [str(o).strip() for o in options or [] if str(o).strip()]
    return opts[0] if opts else "Go with your recommendation."


def auto_answer(now: float | None = None, bundle: bool = True) -> list[str]:
    """Answer every agent question pending longer than auto_answer_minutes with the recommended option.
    Guest approvals are never auto-answered. -> the qids answered."""
    import json
    from . import api
    now = now or time.time()
    limit = float(cfg("auto_answer_minutes", 10) or 10) * 60
    done = []
    for r in db.q("SELECT id, worker_id, question, options, created FROM questions WHERE status='pending' AND "
                  "COALESCE(by_guest,0)=0 AND created<=?", now - limit):
        try:
            opts = json.loads(r["options"] or "[]")
        except Exception:
            opts = []
        ans = recommended(opts)
        if api.answer_question(r["id"], ans, by="aetheris", via="auto"):
            done.append(r["id"])
            db.audit("aetheris", "question_auto_answered", f"{r['id']}: {ans[:200]}")
            if bundle:
                w = db.one("SELECT project FROM workers WHERE id=?", r["worker_id"])
                key = threads.canonical(w["project"]) if w and w["project"] else "main"
                bundle_owner(key, f"auto-answered after {int(limit / 60)} min with \"{ans[:120]}\": "
                                  f"{(r['question'] or '')[:200]} (reply in its thread to change it)", now)
    return done


def detach(qid: str, wid: str) -> None:
    d = db.kv_get(KV_DETACHED, {}) or {}
    d[qid] = wid
    db.kv_set(KV_DETACHED, dict(list(d.items())[-300:]))


async def deliver_detached(manager) -> list[str]:
    """Answers to questions whose ask_human already returned: sent to the agent as a message (it keeps working)."""
    d = db.kv_get(KV_DETACHED, {}) or {}
    sent = []
    for qid, wid in list(d.items()):
        r = db.one("SELECT status, answer, answered_by, question FROM questions WHERE id=?", qid)
        if r is None or r["status"] == "cancelled":
            d.pop(qid)
            continue
        if r["status"] != "answered":
            continue
        w = manager.get_or_load(wid) if hasattr(manager, "get_or_load") else manager.get(wid)
        d.pop(qid)
        if w is None:
            continue
        who = config.OWNER if (r["answered_by"] or "owner") == "owner" else config.NAME
        try:
            await w.send(f"({config.NAME}) Answer to your question {qid} ({(r['question'] or '')[:160]}), from "
                         f"{who}: {r['answer']}\nIf it differs from what you assumed, adjust; then carry on.")
            sent.append(qid)
        except Exception as e:
            log.warning("delivering %s to %s failed: %s", qid, wid, e)
    db.kv_set(KV_DETACHED, d)
    return sent


# ---------------------------------------------------------------- publish
def publish(key: str, state: str, reason: str, now: float | None = None) -> bool:
    """Record the project's run state; emit a run_state app event when it changed. -> changed."""
    now = now or time.time()
    if state == "approval":
        from . import approvals
        v = approvals.verdict_of(key)
        if not v or v.get("verdict") != "done":
            # the one guard (12-29 07:06): "awaiting approval" only over the brain's recorded review verdict
            db.audit("aetheris", "approval_refused", f"{key}: no review verdict ({reason[:120]})")
            state, reason = "reviewing", "Aetheris is reviewing it (no review verdict yet)"
        else:
            reason = "awaiting the owner's approval: " + v["evidence"][:300]
    runs = db.kv_get(KV_RUN, {}) or {}
    old = runs.get(key) or {}
    if old.get("state") == state and old.get("reason") == reason:
        return False
    runs[key] = {"state": state, "reason": reason[:300], "at": now}
    db.kv_set(KV_RUN, runs)
    try:
        from . import app_hub
        if app_hub.enabled():
            app_hub.emit("project:" + key, "run_state", {"project": key, "state": state, "reason": reason[:300],
                                                         "at": now}, persist=False)
            app_hub.threads_changed()
    except Exception:
        log.debug("run_state event failed", exc_info=True)
    return True


def run_of(key: str) -> dict | None:
    return (db.kv_get(KV_RUN, {}) or {}).get(threads.canonical(key))


def track(viol: list[str], now: float, a=None) -> list[str]:
    """Count consecutive ticks in violation; -> the keys violating for two ticks or more (alerted once a day)."""
    st = db.kv_get(KV_VIOL, {}) or {}
    new = {}
    stuck = []
    for k in viol:
        e = st.get(k) or {"first": now, "ticks": 0}
        e["ticks"] = int(e.get("ticks", 0)) + 1
        new[k] = e
        if e["ticks"] >= 2:
            stuck.append(k)
            if a is not None and now - float(e.get("told") or 0) > 86400:
                e["told"] = now
                a.alerts.append(f"run-state invariant: {threads.title(k)} has had no agent running and no valid "
                                f"reason for {e['ticks']} ticks")
                db.audit("aetheris", "runstate_stuck", k)
    db.kv_set(KV_VIOL, new)
    return stuck


# ---------------------------------------------------------------- the tick
def neutralise_waiting() -> list[str]:
    """'waiting' is not a state any more: every project marked waiting becomes active again (its note goes to the
    owner bundle). -> the keys changed."""
    ps = db.kv_get("project_state", {}) or {}
    changed = []
    for k, v in ps.items():
        if (v or {}).get("state") == "waiting":
            if v.get("note"):
                bundle_owner(k, v["note"])
            v.update(state="active", by="rule", ts=time.time(), note=f"was waiting: {v.get('note', '')}"[:300])
            changed.append(k)
    if changed:
        db.kv_set("project_state", ps)
        db.audit("aetheris", "waiting_neutralised", ", ".join(changed)[:400])
    return changed


def neutralise_paused() -> list[str]:
    """'paused' is not a state any more (the owner's rule, 12-27): every paused project becomes active again and its
    agent is restarted by the invariant. -> the keys changed."""
    ps = db.kv_get("project_state", {}) or {}
    changed = []
    for k, v in ps.items():
        if (v or {}).get("state") == "paused":
            v.update(state="active", by="rule", ts=time.time(), note=f"was paused: {v.get('note', '')}"[:300])
            v.pop("until", None)
            changed.append(k)
    if changed:
        db.kv_set("project_state", ps)
        db.audit("aetheris", "paused_neutralised", ", ".join(changed)[:400])
    return changed


TIMER_CMD = "systemctl --user show {t} -p ActiveState -p NextElapseUSecRealtime --value 2>/dev/null"


def parse_timer(out: str) -> tuple[bool, str]:
    """(active, next run text) from `systemctl show -p ActiveState -p NextElapseUSecRealtime --value` (pure)."""
    lines = [ln.strip() for ln in (out or "").splitlines()]
    active = bool(lines) and lines[0] == "active"
    nxt = lines[1] if len(lines) > 1 and lines[1] and lines[1] != "n/a" else ""
    return active, nxt


async def scheduled_states(run=None) -> dict[str, str]:
    """Projects in runstate.scheduled whose timer is active -> "scheduled, next run <time>"."""
    from . import placement
    run = run or placement.sh
    out = {}
    for proj, spec in (cfg("scheduled") or {}).items():
        spec = spec or {}
        t = spec.get("timer") or f"{proj}.timer"
        tgt = spec.get("target") or ""
        if spec.get("host"):            # a worker host id/label (e.g. the default host) instead of an ssh target
            h = placement.resolve(spec["host"])
            tgt = h.target if h else tgt
        try:
            rc, txt = await run(tgt, TIMER_CMD.format(t=shlex.quote(t)), 20)
        except Exception:
            continue
        active, nxt = parse_timer(txt)
        if active:
            out[threads.canonical(proj)] = f"scheduled, next run {nxt}" if nxt else "scheduled (timer active)"
    return out


async def start_next(w, latest, key: str, a, manager, sessions, why: str, prompt: str | None = None) -> tuple[bool, str]:
    """Send w its next step through the loop's resume path, bypassing backoff and per-worker resume caps (only
    compute, budget and owner state can refuse). -> (started, refusal)."""
    from . import proactive
    if prompt is None:
        prompt = await next_step(w, latest["last_result"] or "")
    ok = await proactive._resume(w, why, a, manager, prompt=prompt, sessions=sessions, next_step=True)
    return ok, ("" if ok else a.held.get(w.id) or a.refused.get(w.id, ""))


async def enforce(open_keys: dict, busy_keys: set, manager, a, now: float, sessions=None,
                  act: bool = True, owner_paused: dict | None = None, explained: dict | None = None) -> dict:
    """The deterministic invariant, run at the end of every audit: classify every open project, fix every
    violation (archive when done, else a next step), publish each state. -> {key: (state, reason)}."""
    from . import hold, limbo, proactive
    held_on = hold.active()
    ps = db.kv_get("project_state", {}) or {}
    out: dict = {}
    snap: dict = {}
    runs = db.kv_get(KV_RUN, {}) or {}
    keys = set(open_keys) | set(owner_paused or {}) | {k for k, v in ps.items()
                                                       if (v or {}).get("state") in ("done", "paused")} \
        | {k for k, v in runs.items() if (v or {}).get("state") == "archived"}   # stale "archived": republished
    for key in keys:
        st = (ps.get(key) or {}).get("state")
        snap[key] = {"archived": st == "done" and key not in open_keys,
                     "paused": "paused by the owner" if st == "paused" else (owner_paused or {}).get(key),
                     "held": held_on and key in open_keys,
                     "busy": key in busy_keys,
                     "started": "next step sent this tick" if any(
                         threads.canonical(x.project) == key for x in a.started) else None,
                     "refused": (a.refused.get(open_keys[key]["id"]) if key in open_keys else "")
                     or (explained or {}).get(key, "")}
    if act and not held_on:
        for key in violations(snap):
            latest = open_keys.get(key)
            if latest is None:
                continue
            w = manager.get_or_load(latest["id"]) if hasattr(manager, "get_or_load") else manager.get(latest["id"])
            if w is None:
                continue
            raw = latest["last_result"] or ""
            kind = limbo.classify(raw)
            try:
                if kind == "done":
                    verdict, reasons, ev = await limbo.verify(w.cwd, key, raw, now, limbo.agent_host(w))
                    if verdict == "pass":
                        # never archived here: whole-project verification, then the owner's approval
                        from . import approvals
                        if approvals.project_done_claimed(raw):
                            approvals.request(key, f"{raw[-1200:]} (automatic check: {ev or 'passed'})",
                                              proactive_sig(latest))
                        ok, why = await start_next(w, latest, key, a, manager, sessions,
                                                   "task done: whole-project verification",
                                                   approvals.verify_prompt())
                    else:
                        ok, why = await start_next(w, latest, key, a, manager, sessions, "reported done; check open",
                                                   limbo.fix_message(reasons, ev, verdict != "fail"))
                elif kind == "owner":
                    items = limbo.owner_items(raw)
                    bundle_owner(key, items, now)
                    ok, why = await start_next(w, latest, key, a, manager, sessions, "owner-only items bundled",
                                               owner_continue_message(items))
                else:
                    ok, why = await start_next(w, latest, key, a, manager, sessions, "idle with work left")
            except Exception as e:
                log.exception("runstate fix failed for %s", key)
                ok, why = False, f"fix failed: {type(e).__name__}"
            if ok:
                limbo.note(key, "resumed", now, resumed=True)
                snap[key]["started"] = "next step sent this tick"
            else:
                snap[key]["refused"] = why
        flush_owner_bundle(a)
    viol = violations(snap)
    for key, p in snap.items():
        state, reason = classify(p)
        out[key] = (state, reason)
        if act:
            publish(key, state, reason, now)
    if act:
        track(viol, now, a)
        if viol:
            db.audit("aetheris", "runstate_violation", ", ".join(viol)[:400])
    if act:
        try:
            self_check(a, now)
        except Exception:
            log.exception("run-state self-check failed")
    proactive_line = ", ".join(f"{threads.title(k)}={s}" for k, (s, _) in sorted(out.items()) if s != "archived")
    a.info.append(f"run states: {proactive_line or '-'}")
    return out


async def quick_review(manager, now: float | None = None, handle=None) -> list[str]:
    """Between loop ticks (every runstate.review_seconds, 60): every open project whose agent finished a turn and
    has no decision yet (run state starting older than 2 min, reviewing or violation) is reviewed now, so
    "reviewing" resolves within about two minutes into working (its next step or gaps sent) or awaiting approval
    (the owner's spec, 12-28 21:20). -> the projects handled."""
    from . import hold, limbo, proactive
    now = now or time.time()
    if hold.active():
        return []
    handle = handle or limbo.handle
    runs = db.kv_get(KV_RUN, {}) or {}
    ps = db.kv_get("project_state", {}) or {}
    a = proactive.Audit()
    done = []
    for r in db.q("SELECT * FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created DESC"):
        key = threads.canonical(r["project"] or "")
        if not key or key in done or (ps.get(key) or {}).get("state") == "done":
            continue
        run = runs.get(key) or {}
        st, at = run.get("state"), float(run.get("at") or 0)
        if st == "reviewing":
            from . import approvals
            qe = (db.kv_get(approvals.KV_REVIEW_Q, {}) or {}).get(key) or {}
            if qe and now - float(qe.get("at") or 0) < approvals.review_cap_s():
                continue          # its review is queued and within the cap: the brain is on it
            if qe and not approvals.verdict_of(key, qe.get("sig")):
                # past the cap with no verdict: queued again (never falls through to awaiting approval)
                approvals.queue_review(key, qe.get("sig") or "", qe.get("report") or r["last_result"] or "",
                                       qe.get("evidence") or "", None, now)
                db.audit("aetheris", "review_requeued", key)
                done.append(key)
                continue
        if not (st in ("reviewing", "violation") or (st == "starting" and now - at > 120)):
            continue
        w = manager.get_or_load(r["id"]) if hasattr(manager, "get_or_load") else manager.get(r["id"])
        if w is None or getattr(w, "busy", False):
            continue
        done.append(key)
        try:
            out = await handle(w, r, key, a, manager, None, now)
        except Exception:
            log.exception("quick review of %s failed", key)
            continue
        state = {"awaiting_approval": "approval", "resumed": "starting", "sent_gap": "starting",
                 "archived": "archived", "scheduled": "scheduled", "reviewing": "reviewing"}.get(out)
        if state:
            reason = {"approval": "awaiting the owner's approval as done", "starting": "next step sent",
                      "archived": "done and archived (approved)", "scheduled": "scheduled",
                      "reviewing": "reviewing: Aetheris is reviewing it"}[state]
            publish(key, state, reason, time.time())
        db.audit("aetheris", "quick_review", f"{key}: {out}")
    return done


def migrate_unreviewed(now: float | None = None) -> list[str]:
    """Once (kv flag): every project in "awaiting approval" without a recorded brain review verdict goes back to
    Reviewing with a review queued (the owner's rule, 12-29 07:06). -> the projects moved."""
    from . import approvals, limbo
    if db.kv_get("migrated_unreviewed_v1"):
        return []
    now = now or time.time()
    runs = db.kv_get(KV_RUN, {}) or {}
    st = db.kv_get(limbo.KV, {}) or {}
    rows = {}
    for r in db.q("SELECT * FROM workers ORDER BY created"):
        rows[threads.canonical(r["project"] or "")] = r
    moved = []
    for key, v in runs.items():
        e = st.get(key) or {}
        if (v.get("state") == "approval" or e.get("outcome") == "awaiting_approval") and \
                not approvals.verdict_of(key):
            r = rows.get(key)
            approvals.queue_review(key, proactive_sig(r) if r is not None else "", (r["last_result"] if r else "")
                                   or "", "moved back from awaiting approval: no review verdict on record", None, now)
            if key in st:
                st[key]["outcome"] = "reviewing"
            publish(key, "reviewing", "reviewing: Aetheris is reviewing it (no review verdict on record)", now)
            moved.append(key)
    db.kv_set(limbo.KV, st)
    db.kv_set("migrated_unreviewed_v1", {"at": now, "moved": moved})
    db.audit("aetheris", "migrate_unreviewed", ", ".join(moved)[:400])
    return moved


async def review_loop(manager) -> None:
    try:
        migrate_unreviewed()
    except Exception:
        log.exception("migrating unreviewed approvals failed")
    while True:
        await asyncio.sleep(float(cfg("review_seconds", 60) or 60))
        try:
            await quick_review(manager)
        except Exception:
            log.exception("quick review failed")


KV_RED = "runstate_red"   # project -> {"ticks", "label", "told"}


def self_check(a, now: float) -> list[str]:
    """Every tick: the app's own tags (appview over the thread list). The only legal non-running tags are archived,
    awaiting approval and scheduled; any red alert is a bug. One that survives two ticks is logged as an error and
    told to the owner in ONE bundled line naming each and why. -> the red projects."""
    from . import app_api, appview, enforce
    red = {}
    for t in app_api.thread_list():
        if t.get("kind") == "project":
            st = t.get("status") or appview.status(t)
            if st["alert"]:
                red[t["project"]] = st
    prev = db.kv_get(KV_RED, {}) or {}
    cur, stuck = {}, []
    for k, st in red.items():
        e = prev.get(k) or {"ticks": 0}
        e = {"ticks": e["ticks"] + 1, "label": st["label"], "told": e.get("told"), "detail": st["detail"][:160]}
        cur[k] = e
        if e["ticks"] >= 2:
            stuck.append(k)
    db.kv_set(KV_RED, cur)
    if red:
        log.error("run-state self-check: %d red alert(s): %s", len(red),
                  ", ".join(f"{k}={v['label']}" for k, v in sorted(red.items())))
        a.alerts.append(f"self-check: {len(red)} red alert(s): " + ", ".join(f"{k} ({v['label']})"
                                                                            for k, v in sorted(red.items())))
    untold = [k for k in stuck if not cur[k].get("told") or now - float(cur[k]["told"]) > 6 * 3600]
    if untold:
        line = ("Red in the app after two loop ticks (the loop couldn't fix them): "
                + "; ".join(f"{threads.title(k)}: {cur[k]['label']} ({cur[k]['detail'][:100]})" for k in untold))
        try:
            from .brain import brain
            enforce.bundle(line, "normal", bot=getattr(brain, "bot", None), source="runstate_selfcheck")
        except Exception:
            log.exception("self-check: bundling the red list failed")
        for k in untold:
            cur[k]["told"] = now
        db.kv_set(KV_RED, cur)
        db.audit("aetheris", "runstate_red", line[:400])
    return sorted(red)


async def govern(manager, a, sessions=None, now: float | None = None) -> list[str]:
    """Under budget pace with compute headroom: restore archived-but-unfinished projects (revive=True), a wave per
    tick, so the week's budget is used. -> the keys restored."""
    from . import hold, proactive, resume_policy
    now = now or time.time()
    # the owner's rule (12-28): an archived project is restored only when the owner asks, never by the loop or an
    # audit; this budget revival (and spare work below) stays off unless the config turns it on explicitly
    if hold.active() or not cfg("revive_under_pace", False):
        return []
    b, bwhy = budget_state(now)
    if b != "under":
        return []
    room, cwhy = await compute_state(manager)
    if not room:
        return []
    rs = db.kv_get(KV_RESTORE, {}) or {}
    wave = int(resume_policy.settings().get("wave_size") or 2)
    revived = []
    for key, e in sorted(rs.items(), key=lambda kv: kv[1].get("at", 0)):
        if len(revived) >= wave:
            break
        if not e.get("revive") or never_restart(key):
            continue
        row = db.one("SELECT id FROM workers WHERE project=? OR project=? ORDER BY created DESC LIMIT 1",
                     key, threads.title(key))
        if row is None:
            continue
        w = manager.get_or_load(row["id"]) if hasattr(manager, "get_or_load") else manager.get(row["id"])
        if w is None:
            continue
        proactive.mark_project(key, "active", f"restored under budget pace ({bwhy}; {cwhy})", by="rule")
        rs.pop(key, None)
        latest = db.one("SELECT * FROM workers WHERE id=?", w.id)
        ok, _ = await start_next(w, latest, key, a, manager, sessions, "restored: budget under pace")
        if ok:
            revived.append(key)
            a.actions.append(f"restored {threads.title(key)}: weekly budget under pace ({bwhy}) and compute free")
        else:
            pass             # active now: never re-archived without the owner's approval; the invariant restarts it
    db.kv_set(KV_RESTORE, rs)
    slots = wave - len(revived)
    if slots > 0 and cfg("spare_work", False) and budget_margin_ok(now):
        try:
            revived += await spare_work(manager, a, sessions, now, slots)
        except Exception:
            log.exception("runstate: spare work failed")
    return revived


def budget_margin_ok(now: float | None = None) -> bool:
    """Room for extra work: weekly usage at least runstate.spare_margin_points under the pace line."""
    from . import governor
    try:
        st = governor.state(now)
    except Exception:
        return False
    if not st.get("known"):
        return False
    return float(st["used"]) + float(cfg("spare_margin_points", 2) or 0) <= float(st["budget"])


# ---------------------------------------------------------------- overload: pull the newest agents back
KV_THROTTLED = "runstate_throttled"   # wid -> {"host", "at", "why"}


def overloaded(ld: dict) -> str | None:
    """Hard overload (pure): load per CPU or memory over the start limits by runstate.throttle_factor / margin.
    Starts stop at the plain limits, running agents are pulled back only here (hysteresis, no flapping)."""
    from . import placement
    if not ld:
        return None
    max_load, max_mem = placement._limits()
    f = float(cfg("throttle_factor", 1.5) or 1.5)
    per = ld["load1"] / max(1, ld["cpus"])
    if per > max_load * f:
        return f"load {ld['load1']:.0f} on {ld['cpus']} CPUs"
    if ld["mem_percent"] > min(99.0, max_mem + float(cfg("throttle_mem_margin", 8) or 8)):
        return f"memory {ld['mem_percent']:.0f}% used"
    return None


def pick_newest(ws: list):
    """The agent to pull back first (pure): least important project (governor rank, highest first), then the most
    recently started turn."""
    from . import governor
    cands = [w for w in ws if getattr(w, "busy", False) or w.proc_alive()]
    if not cands:
        return None
    return max(cands, key=lambda w: (governor.rank(w.project), float(getattr(w, "started_at", 0) or 0)))


async def throttle(manager, a, now: float | None = None, load_fn=None) -> list[str]:
    """Each host over the hard limit gets its newest (least important) running agent halted, one per host per
    tick; it is a `compute` project until its host has headroom again, then the invariant resumes it in the same
    session. Owner-requested turns are never pulled back. -> the worker ids halted."""
    from . import governor, hold, placement
    now = now or time.time()
    if hold.active() or not cfg("throttle", True):
        return []
    load_fn = load_fn or placement.host_load
    out = []
    th = db.kv_get(KV_THROTTLED, {}) or {}
    for h in [h for h in placement.hosts().values() if h.enabled]:
        try:
            why = overloaded(await load_fn(h))
        except Exception:
            why = None
        if not why:
            continue
        ws = [w for w in list(getattr(manager, "workers", {}).values())
              if placement.host_id(w) == h.id and not governor.exempt(w.project, now)
              and now - float(getattr(w, "started_at", 0) or 0) > float(cfg("throttle_min_run_s", 120) or 0)]
        w = pick_newest(ws)
        if w is None:
            continue
        try:
            await w.halt(f"{h.label} overloaded ({why}): pulled back until it has headroom")
        except Exception as e:
            log.warning("throttle: halting %s failed: %s", w.id, e)
            continue
        th[w.id] = {"host": h.id, "at": now, "why": f"{h.label} overloaded ({why})"}
        out.append(w.id)
        a.actions.append(f"pulled back {w.id} ({threads.title(w.project)}): {h.label} is overloaded ({why}); it "
                         "resumes in the same session when the host has headroom")
        db.audit("aetheris", "runstate_throttle", f"{w.id} ({w.project}) on {h.id}: {why}")
    db.kv_set(KV_THROTTLED, {k: v for k, v in th.items() if now - float(v.get("at") or 0) < 86400})
    return out


async def host_room(manager, w) -> tuple[bool, str]:
    """May w start on its own host now (agent cap, load, memory at the plain limits)?"""
    from . import placement
    try:
        h = placement.host_of(w)
    except Exception:
        return True, ""
    live = placement.live_on(manager, h.id, exclude=w)
    if live >= h.max_agents:
        return False, f"{h.label} full ({live}/{h.max_agents} agents)"
    try:
        why = placement.over_limits(await placement.host_load(h))
    except Exception:
        why = None
    return (False, f"{h.label} {why}") if why else (True, "")


# ---------------------------------------------------------------- never restarted by the loop
_GIVEN_UP_RX = re.compile(r"\b(scrapped|scrap(?:ped)? it|gave up|give up|given up|abandon(?:ed)?|"
                          r"(?:do not|don'?t|never) (?:restore|restart|resume|reopen|revive)|stays? archived|"
                          r"closed testing|testing only|keep (?:it )?closed)\b", re.I)


def never_restart(key: str) -> str | None:
    """Why the loop must never restore this archived project by itself (None = it may): listed in
    runstate.never_restart (config), archived by the owner (app or the owner's own word, now or ever), or an active
    memory note that names it with "scrapped", "gave up", "do not restart", "stays archived", "testing only" ..."""
    key = threads.canonical(key)
    if key in {threads.canonical(p) for p in cfg("never_restart") or []}:
        return "listed in runstate.never_restart"
    st = (db.kv_get("project_state", {}) or {}).get(key) or {}
    if st.get("state") == "done" and st.get("by") in ("owner", "app"):
        return f"archived by the owner ({st.get('by')})"
    if db.one("SELECT 1 FROM audit WHERE action='project_mark' AND (detail LIKE ? OR detail LIKE ?) LIMIT 1",
              f"{key}: done by owner%", f"{key}: done by app%"):
        return "archived by the owner before"
    names = {key, threads.title(key).lower()}
    try:
        rows = db.q("SELECT id, text FROM memories WHERE active=1")
    except Exception:
        rows = []
    for r in rows:
        text = r["text"] or ""
        if not _GIVEN_UP_RX.search(text):
            continue
        low = text.lower()
        if any(n and re.search(rf"(?<![\w-]){re.escape(n.lower())}(?![\w-])", low) for n in names):
            return f"memory #{r['id']}: {text[:120]}"
    return None


# ---------------------------------------------------------------- under pace: spare work
KV_SPARE = "runstate_spare_checked"   # key -> ts: archived project looked at for open items (no repeat within a day)


async def spare_work(manager, a, sessions=None, now: float | None = None, slots: int = 1,
                     items_fn=None) -> list[str]:
    """Under budget pace with compute free (after revived projects): restore archived projects whose notes still
    list open items (unchecked boxes / TODO lines in HANDOFF, PLAN, LOOSE-ENDS, TODO), most recently archived
    first, never one never_restart() excludes (config list, the owner's archive, a "scrapped"/"gave up" note). At most `slots` per tick and runstate.spare_max_checks repos
    looked at per tick (each a quick command on its host). -> the keys restored."""
    from . import placement, proactive
    now = now or time.time()
    if slots <= 0:
        return []
    ps = db.kv_get("project_state", {}) or {}
    checked = db.kv_get(KV_SPARE, {}) or {}
    max_age = float(cfg("spare_max_age_days", 30) or 30) * 86400
    cands = sorted(((k, v) for k, v in ps.items()
                    if (v or {}).get("state") == "done" and v.get("by") not in ("owner", "app")
                    and now - float(v.get("ts") or 0) < max_age and now - float(checked.get(k, 0)) > 86400),
                   key=lambda kv: -float(kv[1].get("ts") or 0))
    out = []
    looked = 0
    for key, prev in cands:
        if len(out) >= slots or looked >= int(cfg("spare_max_checks", 4) or 4):
            break
        row = db.one("SELECT * FROM workers WHERE project=? OR project=? ORDER BY created DESC LIMIT 1",
                     key, threads.title(key))
        if row is None:
            continue
        why_not = never_restart(key)
        if why_not:
            checked[key] = now
            continue
        w = manager.get_or_load(row["id"]) if hasattr(manager, "get_or_load") else manager.get(row["id"])
        if w is None:
            continue
        looked += 1
        checked[key] = now
        if items_fn is not None:
            items = await items_fn(w)
        else:
            try:
                target, _ = placement.target_of(w)
                _rc, txt = await placement.sh(target, OPEN_CMD.format(q=shlex.quote(config.expand(w.cwd))), 30)
            except Exception:
                txt = ""
            items = open_items(txt, "")
        if not items:
            continue
        proactive.mark_project(key, "active", f"spare work under budget pace: {len(items)} open item(s) in its "
                               "notes", by="rule")
        ok, why = await start_next(w, row, key, a, manager, sessions, "spare work under budget pace",
                                   next_step_message(items))
        if ok:
            out.append(key)
            a.actions.append(f"started spare work on {threads.title(key)} (budget under pace): {items[0][:120]}")

    db.kv_set(KV_SPARE, {k: v for k, v in checked.items() if now - v < 7 * 86400})
    return out
