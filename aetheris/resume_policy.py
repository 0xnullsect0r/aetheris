"""The proactive loop's resume policy: when may it restart an agent on its own (not on the owner's word).

Every automatic resume (proactive._resume: interrupted, exited, orphaned, idle-unfinished, mass stop, stall) asks
check() first. It refuses when:
  - the owner set focus mode ("only these agents"): kv 'agent_focus' {projects, by, at}, or the config list
    proactive.resume.only_projects; a project outside it is never resumed, nudged or reviewed by the loop
  - the project is paused (project_state paused) or archived
  - the project's own backoff runs: each auto-resume of a project pushes its next one out by
    backoff_minutes x 2^(n-1) (capped at backoff_max_minutes); n resets after resume_window_hours without one
  - the cap on live agents for auto-resumes is reached (max_concurrent; the owner's budget, below workers.max_agents)
  - this tick's wave is full (wave_size resumes per tick; the rest wait for the next tick)

Live 12-26 01:10-01:20: three brain restarts in six minutes, and at each one the loop resumed every idle,
unfinished project together, including ones the owner had not just asked for.

Settings: config proactive.resume.{max_concurrent, wave_size, backoff_minutes, backoff_max_minutes, only_projects},
overridable at runtime by kv 'resume_policy' (the brain's workers tool, action 'resume_policy')."""
import time

from . import config, db, threads

KV_FOCUS = "agent_focus"
KV_POLICY = "resume_policy"
KV_BACKOFF = "resume_backoff"

DEFAULTS = {"max_concurrent": 6, "wave_size": 2, "backoff_minutes": 10, "backoff_max_minutes": 360,
            "only_projects": []}


def settings() -> dict:
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (config.get("proactive.resume") or {}).items() if v is not None})
    s.update({k: v for k, v in (db.kv_get(KV_POLICY, {}) or {}).items() if k in DEFAULTS and v is not None})
    return s


def set_policy(**kw) -> dict:
    """Runtime override (kv). Values None drop the override. -> the effective settings."""
    cur = db.kv_get(KV_POLICY, {}) or {}
    for k, v in kw.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown resume policy setting {k!r}")
        if v is None:
            cur.pop(k, None)
        else:
            cur[k] = v
    db.kv_set(KV_POLICY, cur)
    db.audit("aetheris", "resume_policy", str(cur)[:400])
    return settings()


# ---------------------------------------------------------------- focus ("only these agents")
def focus() -> set | None:
    """The projects the loop may touch, or None (no focus mode: all)."""
    f = db.kv_get(KV_FOCUS) or {}
    ps = f.get("projects") if isinstance(f, dict) else None
    if not ps:
        ps = settings().get("only_projects") or []
    return {threads.canonical(p) for p in ps} if ps else None


def set_focus(projects: list[str] | None, by: str = "owner") -> set | None:
    """Focus mode on the given projects; None/[] ends it."""
    if projects:
        db.kv_set(KV_FOCUS, {"projects": [threads.canonical(p) for p in projects], "by": by, "at": time.time()})
    else:
        db.kv_set(KV_FOCUS, {})
    db.audit("aetheris", "agent_focus", f"{by}: {', '.join(projects or []) or 'off'}")
    return focus()


def in_focus(project: str) -> bool:
    f = focus()
    return f is None or threads.canonical(project) in f


# ---------------------------------------------------------------- per-project backoff
def _window() -> float:
    return 3600 * float(config.get("proactive.resume_window_hours") or 6)


def backoff_left(project: str, now: float | None = None) -> float:
    """Seconds until the project may be auto-resumed again (0 = now)."""
    now = now or time.time()
    e = (db.kv_get(KV_BACKOFF, {}) or {}).get(threads.canonical(project)) or {}
    return max(0.0, float(e.get("next") or 0) - now)


def note(project: str, now: float | None = None) -> dict:
    """An auto-resume of this project happened: push its next one out (exponential)."""
    now = now or time.time()
    s = settings()
    allb = db.kv_get(KV_BACKOFF, {}) or {}
    key = threads.canonical(project)
    e = allb.get(key) or {}
    n = int(e.get("n") or 0) if now - float(e.get("at") or 0) < _window() else 0
    n += 1
    gap = min(float(s["backoff_minutes"]) * 60 * 2 ** (n - 1), float(s["backoff_max_minutes"]) * 60)
    allb[key] = {"n": n, "at": now, "next": now + gap}
    db.kv_set(KV_BACKOFF, allb)
    return allb[key]


def reset(project: str) -> None:
    """The owner wrote to it / reopened it: its backoff starts over."""
    allb = db.kv_get(KV_BACKOFF, {}) or {}
    if allb.pop(threads.canonical(project), None) is not None:
        db.kv_set(KV_BACKOFF, allb)


# ---------------------------------------------------------------- the check
def live_agents(manager, exclude=None) -> int:
    n = 0
    for w in getattr(manager, "workers", {}).values():
        if w is exclude:
            continue
        alive = getattr(w, "busy", False) or (w.proc_alive() if hasattr(w, "proc_alive") else False) or (
            w.relaying() if hasattr(w, "relaying") else False)
        n += bool(alive)
    return n


def check(w, manager, started_this_tick: int = 0, now: float | None = None, ignore_backoff: bool = False) -> str | None:
    """Why the loop may not auto-resume w now (None = it may). ignore_backoff: the run-state invariant's next step
    (a project must never sit idle for a backoff or a fixed agent count; runstate.start_next checks real compute
    headroom across the hosts first, and the per-tick wave still applies)."""
    key = threads.canonical(w.project)
    if not in_focus(key):
        return "focus mode: the owner asked for only " + ", ".join(sorted(focus() or ()))
    st = ((db.kv_get("project_state", {}) or {}).get(key) or {}).get("state")
    if st == "paused":
        return "paused by the owner"
    if st == "done":
        return "archived"
    left = 0 if ignore_backoff else backoff_left(key, now)
    if left > 0:
        return f"resume backoff: next automatic resume in {int(left / 60) + 1} min"
    s = settings()
    if started_this_tick >= int(s["wave_size"]):
        return f"this tick's wave is full ({s['wave_size']} resumes); next tick"
    live = live_agents(manager, exclude=w)
    if live >= int(s["max_concurrent"]) and not ignore_backoff:   # next steps: the real compute check (runstate)
        return f"at the auto-resume cap ({live}/{s['max_concurrent']} agents live)"
    return None


def command(kind: str, text: str) -> str:
    """The brain's workers tool: action focus | resume_policy (see brain.py's tool description)."""
    t = (text or "status").strip()
    if kind == "focus":
        if t.lower() in ("off", "none", "clear", "all"):
            set_focus(None, by="brain")
        elif t.lower() != "status":
            set_focus([p.strip() for p in t.split(",") if p.strip()], by="brain")
        f = focus()
        return ("focus mode: the loop resumes/nudges/reviews only " + ", ".join(sorted(f))) if f else \
            "focus mode off: the loop looks after every open project"
    if t.lower() != "status":
        kw: dict = {}
        for part in t.replace(",", " ").split():
            k, _, v = part.partition("=")
            if k not in DEFAULTS or k == "only_projects" or not v:
                return "ERROR: use key=value with one of max_concurrent, wave_size, backoff_minutes, backoff_max_minutes"
            try:
                kw[k] = None if v == "default" else int(v)
            except ValueError:
                return f"ERROR: {k} must be a whole number (or 'default')"
        set_policy(**kw)
    s = settings()
    return (f"resume policy: at most {s['max_concurrent']} live agents for automatic resumes, {s['wave_size']} per "
            f"tick, per-project backoff {s['backoff_minutes']} min doubling to {s['backoff_max_minutes']} min")
