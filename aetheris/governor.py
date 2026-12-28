"""Usage governor: pace the owner's weekly Claude subscription usage so it lasts the whole week (config governor).

Usage source (approximate, treated as such):
  * Claude Code's own usage data (the numbers `/usage` shows): read on the worker host with its `claude` login
    (~/.claude/.credentials.json), at most every governor.refresh_minutes. Account-wide weekly percent + reset.
  * the owner's own figure ("set week usage to N%", workers action=budget): wins while newer than the last read.
Pacing: budget_so_far = elapsed fraction of the week x 100 + burst_points; ratio = used / budget_so_far.
  green <= thresholds.yellow, yellow <= thresholds.orange, orange <= thresholds.red, else red; red also when
  used >= thresholds.red_total while at/over pace (or used >= 100).
Policies per level (config governor.policies): max_running (concurrently working agents), new_projects
  (allow | owner = only when the owner asks | queue), auto_resume (all | priority | none), builder_model ("" = no
  change), tick_factor (proactive loop interval multiplier). governor.priority_projects (and per-project
  overrides the owner gives) are exempt from the cap, the queue and the auto-resume pause.
The owner always wins: anything the owner explicitly asks for runs; only the budget state is mentioned.
Deferred starts/messages wait in a queue (kv governor_queue) and start when the level allows it again, or one
per day boundary (unless red), with one plain sentence to the owner each time."""
from __future__ import annotations

import asyncio
import contextvars
import json
import shlex
import logging
import time
from datetime import datetime

from . import config, db

log = logging.getLogger("aetheris.governor")
LEVELS = ("green", "yellow", "orange", "red")
WEEK_S = 7 * 86400
KV_USAGE, KV_QUEUE, KV_OVERRIDES, KV_TOLD = "governor_usage", "governor_queue", "governor_overrides", "governor_told"
KV_PRIORITY, KV_ASKED = "governor_priority", "governor_priority_asked"
KV_PAUSED = "governor_budget_paused"     # projects paused for the budget: resumed by the governor at green

# set while a turn/handler runs because the owner asked for something (owner messages, owner brain turns)
OWNER: contextvars.ContextVar[bool] = contextvars.ContextVar("aetheris_owner_request", default=False)


def cfg(key: str, default=None):
    return config.get(f"governor.{key}", default)


def enabled() -> bool:
    return bool(cfg("enabled"))


def is_owner() -> bool:
    from . import app_hub
    return OWNER.get() or app_hub.ORIGIN.get() in ("app", "discord", "voice")


# ---------------------------------------------------------------- usage
FETCH_PY = r'''
import json, os, urllib.request, urllib.error
import shutil, subprocess
def token():
    try:
        return json.load(open(os.path.expanduser("~/.claude/.credentials.json")))["claudeAiOauth"]["accessToken"]
    except Exception:
        return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
def fetch(tok):
    req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
        "Authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20", "User-Agent": "claude-code"})
    return json.load(urllib.request.urlopen(req, timeout=20))
tok = token()
if not tok:
    print(json.dumps({"error": "no claude login on this host"})); raise SystemExit
try:
    d = fetch(tok)
except urllib.error.HTTPError as e:
    if e.code != 401:
        print(json.dumps({"error": str(e)[:200]})); raise SystemExit
    # the login's access token expired (nothing used Claude Code here lately): one tiny call lets Claude Code
    # refresh its own login (never refreshed by hand: that would rotate the token under running sessions)
    cli = os.path.expanduser("~/.local/bin/claude")
    cli = cli if os.path.exists(cli) else shutil.which("claude")
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    if cli:
        subprocess.run([cli, "-p", "Reply with just: ok", "--model", "haiku"], cwd="/tmp", env=env,
                       capture_output=True, timeout=120)
    try:
        d = fetch(token())
    except Exception as e2:
        print(json.dumps({"error": "after refreshing the login: " + str(e2)[:180]})); raise SystemExit
except Exception as e:
    print(json.dumps({"error": str(e)[:200]})); raise SystemExit
out = {"limits": [{k: l.get(k) for k in ("kind", "percent_precise", "percent", "resets_at", "scope")}
                  for l in d.get("limits") or []],
       "seven_day": d.get("seven_day"),
       "window_started_at": (d.get("seven_day_breakdown") or {}).get("window_started_at")}
print(json.dumps(out))
'''


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_usage(d: dict, now: float | None = None) -> dict | None:
    """The fetched usage JSON -> {used, resets_at, window_start, fable, source, at}; None if unusable."""
    now = now or time.time()
    used = resets = None
    fable = None
    for lim in d.get("limits") or []:
        if lim.get("kind") == "weekly_all":
            used = lim.get("percent_precise", lim.get("percent"))
            resets = _ts(lim.get("resets_at"))
        elif lim.get("kind") == "weekly_scoped":
            fable = lim.get("percent_precise", lim.get("percent"))
    if used is None and d.get("seven_day"):
        sd = d["seven_day"]
        used = sd.get("utilization_precise", sd.get("utilization"))
        resets = _ts(sd.get("resets_at"))
    if used is None or resets is None:
        return None
    start = _ts(d.get("window_started_at")) or resets - WEEK_S
    return {"used": float(used), "resets_at": resets, "window_start": start, "fable": fable,
            "source": "claude", "at": now}


async def refresh(force: bool = False) -> dict | None:
    """Read the usage on the worker host (where the workers' claude login is), at most every refresh_minutes."""
    from . import host
    st = db.kv_get(KV_USAGE, {}) or {}
    every = float(cfg("refresh_minutes") or 10) * 60
    if not force and time.time() - (st.get("fetched_at") or 0) < every:
        return st.get("claude")
    st["fetched_at"] = time.time()
    script = "python3 - <<'PYEOF'\n" + FETCH_PY + "\nPYEOF"
    try:
        from . import failover
        if failover.on_standby():
            # The owner's usage is read with the main worker host's claude login. The standby runs on a long-lived
            # token that can't read usage (and may be another account), so never read it there; if the main host
            # can't be reached, keep the last reading and say why.
            rc, out = await failover.ssh(failover.PRIMARY_HOST, "cd ~ && bash -lc " + shlex.quote(script), 60)
        else:
            rc, out = await host.sh(script, 40)
        d = json.loads(out.strip().splitlines()[-1]) if rc == 0 and out.strip() else {"error": out[-200:]}
    except Exception as e:
        d = {"error": f"{type(e).__name__}: {e}"[:200]}
    snap = parse_usage(d) if "error" not in d else None
    if snap:
        st["claude"] = snap
        st.pop("error", None)
    else:
        st["error"] = d.get("error") or "unreadable"
    db.kv_set(KV_USAGE, st)
    return st.get("claude")


def usage(now: float | None = None) -> dict | None:
    """The newest usage figure: the owner's own (manual) while newer than the last read, else the read one."""
    now = now or time.time()
    st = db.kv_get(KV_USAGE, {}) or {}
    snaps = [s for s in (st.get("claude"), st.get("manual")) if s]
    if not snaps:
        return None
    u = dict(max(snaps, key=lambda s: s["at"]))
    while u["resets_at"] <= now:            # a stale figure from an earlier week: that week has reset
        u.update(used=0.0, window_start=u["resets_at"], resets_at=u["resets_at"] + WEEK_S, source="reset")
    return u


def set_manual(percent: float, resets_at: float | None = None, now: float | None = None) -> dict:
    now = now or time.time()
    st = db.kv_get(KV_USAGE, {}) or {}
    prev = usage(now) or {}
    resets = resets_at or prev.get("resets_at") or now + WEEK_S
    st["manual"] = {"used": float(percent), "resets_at": resets, "window_start": resets - WEEK_S,
                    "fable": prev.get("fable"), "source": "owner", "at": now}
    db.kv_set(KV_USAGE, st)
    return st["manual"]


# ---------------------------------------------------------------- pacing
def pace(used: float, window_start: float, resets_at: float, now: float, burst: float) -> dict:
    """Straight line from 0% at the window start to 100% at the reset, plus a burst allowance."""
    span = max(resets_at - window_start, 1.0)
    frac = min(max((now - window_start) / span, 0.0), 1.0)
    budget = min(frac * 100 + burst, 100.0)
    return {"elapsed": frac, "budget": budget, "ratio": used / max(budget, 1e-6),
            "day": int(frac * 7) + 1, "day_index": int((now - window_start) // 86400)}


def level_for(used: float, budget: float) -> str:
    """Under pace is always green: the week is meant to be used up by the reset. red_total (default 100) only
    counts once usage is also at or over the pace line (live 12-26: 85% used vs 99% pace on day 7 went red and
    capped agents at 10 because red_total was 85 whatever the pace)."""
    t = {"yellow": 1.0, "orange": 1.3, "red": 1.6, "red_total": 100, **(cfg("thresholds") or {})}
    ratio = used / max(budget, 1e-6)
    if used >= 100 or (used >= float(t["red_total"]) and ratio >= 1.0):
        return "red"
    if ratio <= float(t["yellow"]):
        return "green"
    if ratio <= float(t["orange"]):
        return "yellow"
    if ratio <= float(t["red"]):
        return "orange"
    return "red"


DEFAULT_POLICIES = {
    "green": {"max_running": 6, "new_projects": "allow", "auto_resume": "all", "builder_model": "",
              "tick_factor": 1.0, "non_priority": "run"},
    "yellow": {"max_running": 4, "new_projects": "owner", "auto_resume": "all", "builder_model": "",
               "tick_factor": 1.5, "non_priority": "run"},
    "orange": {"max_running": 2, "new_projects": "queue", "auto_resume": "priority", "builder_model": "sonnet",
               "tick_factor": 2.0, "non_priority": "run"},
    "red": {"max_running": 1, "new_projects": "queue", "auto_resume": "priority", "builder_model": "sonnet",
            "tick_factor": 3.0, "non_priority": "run"},
}


DEFAULT_MAX_RUNNING = {"green": 60, "yellow": 40, "orange": 20, "red": 10}


def policy(level: str) -> dict:
    """The level's policy. max_running comes from governor.max_running (config; high by default: the cap that
    matters is the worker host's capacity, workers.max_agents), unless governor.policies sets it for the level.
    Raising it starts nothing by itself (and nothing starts at all while the owner's hold is on)."""
    mr = {**DEFAULT_MAX_RUNNING, **(cfg("max_running") or {})}
    return {**DEFAULT_POLICIES[level], "max_running": int(mr.get(level, DEFAULT_MAX_RUNNING[level])),
            **((cfg("policies") or {}).get(level) or {})}


def state(now: float | None = None) -> dict:
    """{enabled, level, used, budget, ratio, policy, ...}; level green and no limits when off or unknown."""
    now = now or time.time()
    if not enabled():
        return {"enabled": False, "level": "green", "policy": policy("green"), "known": False}
    u = usage(now)
    if not u:
        return {"enabled": True, "level": "green", "policy": policy("green"), "known": False}
    p = pace(u["used"], u["window_start"], u["resets_at"], now, float(cfg("burst_points") or 5))
    lv = level_for(u["used"], p["budget"])
    return {"enabled": True, "known": True, "level": lv, "policy": policy(lv), "used": u["used"],
            "budget": p["budget"], "ratio": p["ratio"], "day": p["day"], "day_index": p["day_index"],
            "resets_at": u["resets_at"], "source": u["source"], "as_of": u["at"], "fable": u.get("fable")}


# ---------------------------------------------------------------- overrides, priority
def overrides(now: float | None = None) -> dict:
    now = now or time.time()
    o = {k: v for k, v in (db.kv_get(KV_OVERRIDES, {}) or {}).items() if v > now}
    return o


def set_override(project: str, hours: float = 24, now: float | None = None) -> float:
    from . import threads
    now = now or time.time()
    o = overrides(now)
    o[threads.canonical(project)] = now + hours * 3600
    db.kv_set(KV_OVERRIDES, o)
    return o[threads.canonical(project)]


def priorities() -> list[str]:
    """This instance's priority projects, ORDERED (first = most important, throttled last): what the owner set
    (app, workers action=budget), else the config seed."""
    st = db.kv_get(KV_PRIORITY)
    return list(st["projects"]) if isinstance(st, dict) else list(cfg("priority_projects") or [])


def priority_set() -> bool:
    """Has the owner chosen (an empty choice counts) or does the config name any?"""
    return isinstance(db.kv_get(KV_PRIORITY), dict) or bool(cfg("priority_projects"))


def set_priorities(projects: list[str], now: float | None = None) -> list[str]:
    from . import threads
    keys = []
    for p in projects or []:
        k = threads.canonical(str(p).strip())
        if k and k not in keys:
            keys.append(k)
    db.kv_set(KV_PRIORITY, {"projects": keys, "at": now or time.time()})
    db.audit("aetheris", "governor_priority", ", ".join(keys) or "(none)")
    return keys


def candidate_projects() -> list[dict]:
    """Open (not archived) projects to choose priorities from: [{project, title}]."""
    from . import threads
    ps = db.kv_get("project_state", {}) or {}
    out, seen = [], set()
    for r in db.q("SELECT project FROM workers WHERE status NOT IN ('gone') ORDER BY created DESC"):
        k = threads.canonical(r["project"])
        if k in seen or (ps.get(k) or {}).get("state") == "done":
            continue
        seen.add(k)
        out.append({"project": k, "title": threads.title(r["project"])})
    return out


def maybe_ask_priorities(bot, now: float | None = None) -> bool:
    """Once per instance: at orange/red with no priority choice yet, ask the owner (through the main conversation)
    which projects must never be throttled. -> asked now."""
    st = state(now)
    if not st.get("known") or st["level"] not in ("orange", "red") or priority_set() or db.kv_get(KV_ASKED):
        return False
    db.kv_set(KV_ASKED, now or time.time())
    names = ", ".join(c["title"] for c in candidate_projects()[:15]) or "(no open projects)"
    if bot is not None and hasattr(bot, "report_to_main"):
        asyncio.create_task(bot.report_to_main(
            f"the weekly Claude usage is over pace ({status_line(now)}), so agents are being limited. Ask "
            f"{config.OWNER} once, plainly, which projects are priority and must never be throttled. Open projects: "
            f"{names}. Store the answer with workers action=budget text='priority <name>, <name>' (or 'priority "
            "none'); the app can also set it.", "normal"))
    return True


def rank(project: str | None) -> int:
    """Lower = more important, i.e. throttled last: the priority projects in their order, then
    governor.throttle_order read last-throttled-first (its first entry is throttled first), then the rest."""
    from . import threads
    if not project:
        return 10_000
    key = threads.canonical(project)
    pri = [threads.canonical(p) for p in priorities()]
    if key in pri:
        return pri.index(key)
    order = [threads.canonical(p) for p in cfg("throttle_order") or []]   # first = throttled first
    if key in order:
        return 100 + (len(order) - 1 - order.index(key))
    return 1_000


def by_rank(projects: list[str]) -> list[str]:
    return sorted(projects, key=rank)


def exempt(project: str | None, now: float | None = None) -> bool:
    """Priority projects and owner overrides are never throttled."""
    if not project:
        return False
    from . import threads
    key = threads.canonical(project)
    pri = {threads.canonical(p) for p in priorities()}
    return key in pri or key in overrides(now)


# ---------------------------------------------------------------- decisions
def running(manager) -> list:
    """Agents working right now (a turn in flight, or a live process of a session cut off by a restart)."""
    from . import bgprobe
    out, seen = [], set()
    for w in list(manager.workers.values()):
        # one entry per worker: the sub-agents a worker runs inside its own Claude Code session never count
        if w.id in seen:
            continue
        if w.busy or (getattr(w, "relaying", None) and w.relaying()) or bgprobe.is_live(w.session_id or ""):
            seen.add(w.id)
            out.append(w)
    return out


def may_run(w, manager, now: float | None = None) -> tuple[bool, str]:
    """May this worker start a turn now? (already running, owner request, exempt, or under the cap)"""
    from . import failover, runstate
    if runstate.enabled() and runstate.cfg("budget_never_waits", True):
        # the owner's rule (12-27): the budget never leaves a project without its agent; it only lowers per-agent
        # effort (builder_model)
        return True, ""
    if failover.draining() and not w.busy and not is_owner():
        return False, "the work is moving back to the main worker host; this runs there right after"
    st = state(now)
    if not st["enabled"] or not st["known"] or w.busy or is_owner() or exempt(w.project, now):
        return True, ""
    if st["policy"].get("non_priority") == "pause":
        return False, (f"paused while the weekly usage budget is {st['level']} (only priority projects run; "
                       "the rest resume at green)")
    cap = int(st["policy"]["max_running"])
    others = [x for x in running(manager) if x is not w]
    if len(others) < cap:
        return True, ""
    return False, (f"{len(others)} agents already running (budget {st['level']}: cap {cap}, week "
                   f"{st['used']:.0f}% used vs {st['budget']:.0f}% pace)")


def may_start(project: str, now: float | None = None) -> tuple[str, str]:
    """A new project/planner/builder start: ('allow'|'queue', why)."""
    from . import failover
    if failover.draining() and not is_owner():
        return "queue", "the work is moving back to the main worker host; it starts there right after"
    st = state(now)
    if not st["enabled"] or not st["known"] or exempt(project, now):
        return "allow", ""
    rule = st["policy"]["new_projects"]
    why = f"budget {st['level']}: week {st['used']:.0f}% used vs {st['budget']:.0f}% pace"
    if st["policy"].get("non_priority") == "pause" and not is_owner():
        return "queue", why + " (only priority projects run until green)"
    if rule == "allow" or is_owner():
        return "allow", (why if st["level"] != "green" else "")
    return "queue", why


def may_auto_resume(project: str, now: float | None = None) -> bool:
    st = state(now)
    if not st["enabled"] or not st["known"]:
        return True
    if exempt(project, now):
        return st["policy"]["auto_resume"] != "none"
    if st["policy"].get("non_priority") == "pause":
        return False
    return st["policy"]["auto_resume"] == "all"


def builder_model(kind: str, project: str, now: float | None = None) -> str:
    st = state(now)
    if not st["enabled"] or not st["known"] or kind != "builder" or exempt(project, now):
        return ""
    return st["policy"].get("builder_model") or ""


def tick_factor(now: float | None = None) -> float:
    st = state(now)
    return float(st["policy"].get("tick_factor") or 1.0) if st["enabled"] and st["known"] else 1.0


# ---------------------------------------------------------------- paused for the budget
def budget_paused() -> list[str]:
    return list(db.kv_get(KV_PAUSED, []) or [])


def add_budget_paused(projects: list[str]) -> list[str]:
    from . import threads
    cur = budget_paused()
    for p in projects:
        k = threads.canonical(p)
        if k and k not in cur:
            cur.append(k)
    db.kv_set(KV_PAUSED, cur)
    return cur


async def resume_at_green(bot, manager, now: float | None = None) -> list[str]:
    """Back at green: resume the projects paused for the budget, most important first, within the agent cap."""
    st = state(now)
    todo = by_rank(budget_paused())
    if not todo or not st.get("known") or st["level"] != "green":
        return []
    cap = int(st["policy"]["max_running"])
    done = []
    from . import resume_policy
    for p in todo:
        if len(running(manager)) >= cap:
            break
        if not resume_policy.in_focus(p):
            continue   # the owner's focus mode: budget-paused projects outside it stay paused
        try:
            out = await bot.resume_project(p)
        except Exception as e:
            out = f"ERROR: {type(e).__name__}: {e}"
        db.kv_set(KV_PAUSED, [x for x in budget_paused() if x != p])
        done.append(f"{p}: {out}"[:200])
    if done:
        tell_once(f"resumed:{int((now or time.time()) // 3600)}", "Budget is back on pace: resumed "
                  + ", ".join(d.split(":")[0] for d in done) + ".", bot)
    return done


# ---------------------------------------------------------------- queue
def queue() -> list:
    return db.kv_get(KV_QUEUE, []) or []


def enqueue(item: dict, now: float | None = None) -> dict:
    """item: {kind: start|message, project, ...}. One entry per (kind, project, worker): a newer one replaces it."""
    now = now or time.time()
    st = state(now)
    q = [x for x in queue() if not (x.get("kind") == item.get("kind") and x.get("project") == item.get("project")
                                    and x.get("worker_id") == item.get("worker_id"))]
    entry = {**item, "at": now, "day_index": st.get("day_index", 0)}
    q.append(entry)
    db.kv_set(KV_QUEUE, q)
    db.audit("aetheris", "governor_queue", f"{item.get('kind')} {item.get('project')}: {item.get('why', '')}"[:300])
    return entry


def due(now: float | None = None) -> list:
    """Queue entries that may run now: the level allows it, or a day boundary passed since queued (one per day,
    not at red)."""
    now = now or time.time()
    st = state(now)
    q = queue()
    if not q:
        return []
    q = sorted(q, key=lambda x: (rank(x.get("project")), x.get("at", 0)))    # most important first
    from . import failover
    on_standby = failover.on_standby()
    # starts that waited only because their repo isn't on the standby run once the work is back, whatever
    # the budget level (they were asked for; the failover held them, not the budget)
    after = [x for x in q if x.get("after_failback")]
    q = [x for x in q if not x.get("after_failback")]
    if not st["enabled"] or not st["known"]:
        return ([] if on_standby else after) + q
    out = [] if on_standby else list(after)
    starts_ok = st["policy"]["new_projects"] == "allow"
    for x in q:
        if x.get("kind") == "start" and (starts_ok or exempt(x.get("project"), now)):
            out.append(x)
        elif x.get("kind") == "message" and exempt(x.get("project"), now):
            out.append(x)
    if not out and st["level"] != "red":
        nxt = [x for x in q if x.get("day_index", 0) < st.get("day_index", 0)]
        if nxt:
            out.append(nxt[0])     # a new day: the most important waiting item
    return out


def drop(entry: dict) -> None:
    db.kv_set(KV_QUEUE, [x for x in queue() if x != entry])


def tell_once(key: str, text: str, bot) -> None:
    """One plain sentence to the owner per distinct event (never repeated)."""
    told = db.kv_get(KV_TOLD, []) or []
    if key in told:
        return
    db.kv_set(KV_TOLD, (told + [key])[-200:])
    if bot is not None and hasattr(bot, "report_to_main"):
        asyncio.create_task(bot.report_to_main(text, "low"))


async def drain(bot, manager, now: float | None = None) -> list[str]:
    """Start what the queue may start now. -> what was started."""
    from . import failover
    if failover.draining():
        return []
    done = []
    for x in due(now):
        try:
            if x.get("kind") == "start":
                out = await bot.open_worker(x.get("worker_kind") or "builder", x["project"], x.get("cwd") or "",
                                            x.get("brief") or "", x.get("thread_id"), from_queue=True)
            else:
                w = manager.get(x.get("worker_id") or "")
                if w is None:
                    drop(x)
                    continue
                ok, _ = may_run(w, manager, now)
                if not ok and not exempt(x.get("project"), now) and x.get("day_index", 0) >= state(now).get("day_index", 0):
                    continue
                await w.send(x.get("text") or "")
                out = f"sent to {w.id}"
        except Exception as e:
            log.exception("governor: starting queued %s failed", x.get("project"))
            out = f"ERROR: {type(e).__name__}: {e}"
        drop(x)
        done.append(f"{x.get('project')}: {out}"[:200])
        tell_once(f"start:{x.get('project')}:{x.get('at')}", f"Budget: the queued {x.get('kind')} for "
                  f"{x.get('project')} has started now ({status_line()}).", bot)
    return done


# ---------------------------------------------------------------- surface
def status_line(now: float | None = None) -> str:
    st = state(now)
    if not st["enabled"]:
        return "usage governor: off"
    if not st["known"]:
        return "usage governor: on, weekly usage unknown (no reading yet; the owner can say 'set week usage to N%')"
    q = len(queue())
    src = {"claude": "Claude usage", "owner": "your figure", "reset": "since reset"}.get(st["source"], st["source"])
    age = int((time.time() - st["as_of"]) / 60)
    return (f"Claude week {st['used']:.0f}% used vs {st['budget']:.0f}% pace (day {st['day']}/7) · "
            f"{st['level'].upper()} · agents ≤{st['policy']['max_running']}"
            + (f" · {q} queued" if q else "") + f" · {src}, {age} min old")


def status_obj(now: float | None = None) -> dict:
    """For the app (docs: the app's protocol, "Usage"): the reading, pace ('budget' = where usage may be by now),
    level, cap, queue, the ORDERED priority list (first = most important, throttled last), overrides."""
    now = now or time.time()
    st = state(now)
    q = sorted(queue(), key=lambda x: (rank(x.get("project")), x.get("at", 0)))
    return {k: st.get(k) for k in ("enabled", "known", "level", "used", "budget", "day", "resets_at", "source",
                                   "fable", "as_of")} | {
        "max_running": st["policy"]["max_running"], "queued": len(q), "line": status_line(now),
        "queue": [{"kind": x.get("kind"), "project": x.get("project"), "why": (x.get("why") or "")[:120],
                   "at": x.get("at")} for x in q][:20],
        "priority_projects": priorities(), "priority_chosen": priority_set(), "priority_set": priority_set(),
        "throttle_order": list(cfg("throttle_order") or []),
        "non_priority": st["policy"].get("non_priority", "run"), "budget_paused": by_rank(budget_paused()),
        "overrides": overrides(now), "error": (db.kv_get(KV_USAGE, {}) or {}).get("error")}


async def command(text: str, project: str | None = None) -> str:
    """workers action=budget: text = status | refresh | set <N>[%] | override [hours] (with project) |
    clear-override (project) | queue | clear-queue."""
    import re
    t = (text or "status").strip().lower()
    if t in ("", "status"):
        return status_line() + _queue_lines()
    if t == "refresh":
        await refresh(force=True)
        err = (db.kv_get(KV_USAGE, {}) or {}).get("error")
        return status_line() + (f"\n(read failed: {err})" if err else "")
    m = re.match(r"(?:set\s+)?(?:week(?:ly)?\s+usage\s+(?:to\s+)?)?(\d+(?:\.\d+)?)\s*%?$", t)
    if m:
        set_manual(float(m.group(1)))
        return "week usage set to " + m.group(1) + "%. " + status_line()
    m = re.match(r"override(?:\s+(\d+(?:\.\d+)?)\s*h?)?$", t)
    if m:
        if not project:
            return "ERROR: override needs project"
        until = set_override(project, float(m.group(1) or 24))
        return f"{project}: budget override until {datetime.fromtimestamp(until).strftime('%a %H:%M')}"
    if t == "clear-override":
        from . import threads
        o = overrides()
        o.pop(threads.canonical(project or ""), None)
        db.kv_set(KV_OVERRIDES, o)
        return f"{project}: override cleared"
    m = re.match(r"priority(?:\s+(.*))?$", (text or "").strip(), re.I)
    if m:
        arg = (m.group(1) or "").strip()
        if not arg:
            return "priority projects: " + (", ".join(priorities()) or "(none)") + (
                "" if priority_set() else " (the owner has not chosen yet)")
        names = [] if arg.lower() in ("none", "-", "clear") else [x for x in re.split(r"[,;]\s*|\s+and\s+", arg) if x]
        keys = set_priorities(names)
        return "priority projects set: " + (", ".join(keys) or "(none)")
    m = re.match(r"pause-until-green\s+(.+)$", (text or "").strip(), re.I)
    if m:
        cur = add_budget_paused([x for x in re.split(r"[,;]\s*|\s+and\s+", m.group(1)) if x])
        return "paused for the budget (resumed at green, most important first): " + ", ".join(by_rank(cur))
    if t == "queue":
        return _queue_lines() or "queue empty"
    if t == "clear-queue":
        db.kv_set(KV_QUEUE, [])
        return "queue cleared"
    return ("ERROR: budget text must be status | refresh | set N% | override [hours] | clear-override | "
            "priority [names in order, most important first | none] | pause-until-green <names> | queue | "
            "clear-queue")


def _queue_lines() -> str:
    q = queue()
    return ("\nqueued: " + "; ".join(f"{x.get('kind')} {x.get('project')} ({x.get('why', '')[:60]})" for x in q)
            ) if q else ""


async def loop(bot, manager) -> None:
    """Refresh the reading and start what the queue may start, every refresh_minutes."""
    while True:
        try:
            from . import hold
            if enabled():
                await refresh()
                if hold.active():   # the owner's Stop: nothing starts or resumes from here, nothing is asked
                    db.audit("aetheris", "governor_held", f"queue {len(queue())}, paused {len(budget_paused())}")
                else:
                    maybe_ask_priorities(bot)
                    await resume_at_green(bot, manager)
                    await drain(bot, manager)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("governor loop failed")
        await asyncio.sleep(max(60.0, float(cfg("refresh_minutes") or 10) * 60))


# names the app's own backend draft used (same storage): kept as aliases
priority_projects = priorities
priority_chosen = priority_set
set_priority = set_priorities
