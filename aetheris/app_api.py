"""The app's HTTP API: /app/v1/* on the existing aiohttp server (api.py), for the Aetheris app's web server (the
only client; it holds AETHERIS_APP_TOKEN and forwards the Android app and the browser). Contract: the aetheris-app
repo's docs/protocol.md. Unset token = these routes do not exist (404)."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time

from aiohttp import web

from . import app_hub, app_stream, attachments, config, db, surface, threads
from .app_hub import hub

log = logging.getLogger("aetheris.app")

PREFIX = "/app/v1"
PING_S = 15.0
RETRY_MS = 1000                 # SSE reconnect delay the stream asks clients for
STT_MAX = 10 * 1024 * 1024      # an audio upload for POST stt
MAX_TEXT = 100_000
MAIN_WHERE = "Aetheris app"


# ---------------------------------------------------------------- auth / errors
def auth_error(request: web.Request) -> web.Response | None:
    """None = allowed. No token configured: 404 (the app is off). Wrong/missing Bearer: 401. Constant-time."""
    if not config.APP_TOKEN:
        return err(404, "not found")
    if not token_still_valid(_bearer(request)):
        return err(401, "unauthorized")
    return None


def _bearer(request: web.Request) -> str:
    h = request.headers.get("Authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else ""


def token_still_valid(tok: str) -> bool:
    """tok is (still) the configured app token. Constant-time."""
    return bool(tok and config.APP_TOKEN and hmac.compare_digest(tok.encode(), config.APP_TOKEN.encode()))


def err(status: int, text: str) -> web.Response:
    return web.json_response({"error": text}, status=status)


async def body(req: web.Request) -> dict | None:
    try:
        d = await req.json()
    except Exception:
        return None
    return d if isinstance(d, dict) else None


# ---------------------------------------------------------------- views
def worker_index() -> dict[str, list]:
    """Every worker row grouped by canonical project, oldest first: one table read for a whole thread list (it was
    read once per project, several times over)."""
    out: dict[str, list] = {}
    for r in db.q("SELECT * FROM workers ORDER BY created"):
        out.setdefault(threads.canonical(r["project"]), []).append(r)
    return out


def _worker_rows(project: str, index: dict | None = None) -> list:
    key = threads.canonical(project)
    if index is not None:
        return index.get(key, [])
    return [r for r in db.q("SELECT * FROM workers ORDER BY created") if threads.canonical(r["project"]) == key]


def project_worker(project: str, index: dict | None = None):
    """The project's worker: one with a turn in flight; else one whose session still runs on the worker host (cut
    off from us by a restart but working, e.g. a builder while the project's canonical record is its suspended
    planner); else its canonical open worker. -> Worker | None."""
    from . import bgprobe
    from .workers import manager, resumable_row
    key = threads.canonical(project)
    busy = [w for w in manager.workers.values() if w.busy and threads.canonical(w.project) == key]
    if busy:
        return busy[-1]
    rows = _worker_rows(project, index)
    live = [r for r in rows if r["status"] not in ("stopped", "gone") and bgprobe.is_live(r["session_id"] or "")]
    if live:
        w = manager.get_or_load(live[-1]["id"])
        if w is not None:
            return w
    r = resumable_row(rows)   # the canonical open one, or the agent the owner hard-stopped (resumes on a message)
    return manager.get_or_load(r["id"]) if r else None


def worker_obj(w, project: bool = False) -> dict:
    r = db.one("SELECT turns, task FROM workers WHERE id=?", w.id)
    st = app_stream.worker_state(w)
    o = {"id": w.id, "kind": w.kind, "state": st, "turns": (r["turns"] if r else w.turns) or 0,
         "steps": getattr(w, "steps", 0) or 0, "activity": app_stream.state_activity(w, st),
         "background": app_stream.background_obj(w), "last_activity": getattr(w, "last_activity", 0) or 0,
         "task": (r["task"] if r else w.task) or ""}
    if project:
        o["project"] = w.project
    return o


def _row_worker_obj(r) -> dict:
    from . import bgprobe
    st = r["status"] if r["status"] in ("exited", "new") else ("stopped" if r["status"] in ("stopped", "gone")
                                                               else "suspended")
    if st != "stopped" and bgprobe.is_live(r["session_id"] or ""):
        st = "running"      # not loaded here, but its session runs on the worker host
    elif st == "suspended" and bgprobe.started_at and not bgprobe.live_at:
        st = "running" if r["status"] == "running" else "idle"   # not probed yet after a restart: not "suspended"
    return {"id": r["id"], "kind": r["kind"], "state": st, "turns": r["turns"] or 0, "steps": r["steps"] or 0,
            "activity": "", "background": {"jobs": 0, "waiting_on": []},
            "last_activity": (r["last_activity"] if "last_activity" in r.keys() else 0) or 0, "task": r["task"] or ""}


def title(project: str, index: dict | None = None) -> str:
    """Display name: the configured/stored title, else the project name as its workers spell it."""
    rows = _worker_rows(project, index)
    return threads.title(rows[-1]["project"] if rows else project)


def _paused() -> dict:
    return db.kv_get("paused_projects", {}) or {}


def project_state(project: str) -> str:
    """The brain's project state (proactive.mark_project): active · waiting · paused · done; active when unset."""
    key = threads.canonical(project)
    return ((db.kv_get("project_state", {}) or {}).get(key) or {}).get("state") or "active"


def is_paused(project: str) -> bool:
    return project_state(project) == "paused"


def _pending_by_project() -> dict[str, int]:
    out: dict[str, int] = {}
    al = threads.aliases()
    for r in db.q("SELECT w.project FROM questions q LEFT JOIN workers w ON w.id = q.worker_id "
                  "WHERE q.status='pending'"):
        k = threads.canonical(r["project"] or "", al)
        out[k] = out.get(k, 0) + 1
    return out


def _last(thread: str) -> dict | None:
    m = hub.last_message(thread)
    if not m:
        return None
    return {"ts": m["ts"], "preview": " ".join((m["data"].get("text") or "").split())[:140], "event_id": m["id"]}


def known_projects() -> list[str]:
    seen: list[str] = []
    al = threads.aliases()

    def add(p):
        k = threads.canonical(p or "", al)
        if k and k not in seen:
            seen.append(k)
    for r in db.q("SELECT project FROM workers WHERE status NOT IN ('stopped','gone')"):
        add(r["project"])
    for k in _paused():
        add(k)
    for k in db.kv_get("project_state", {}) or {}:   # done (archived) projects too
        add(k)
    for t in hub.threads_with_events():
        if t.startswith("project:"):
            add(t.split(":", 1)[1])
    return seen


def is_known(thread: str) -> bool:
    if thread == "main":
        return True
    if not thread.startswith("project:") or not thread[8:]:
        return False
    p = threads.canonical(thread[8:])
    return p in known_projects() or bool(_worker_rows(p)) or bool(threads.thread_for(p))


def thread_obj(thread: str, pending: dict | None = None, index: dict | None = None, found: dict | None = None) -> dict:
    """One thread for the list. index: worker_index() shared across a list; found: gets {thread id: its Worker}."""
    pending = _pending_by_project() if pending is None else pending
    if thread == "main":
        from . import governor
        return {"id": "main", "kind": "main", "title": config.NAME, "project": None, "cwd": None, "worker": None,
                "paused": False, "pending_questions": sum(pending.values()), "last": _last("main"),
                "usage": governor.status_obj()}   # weekly subscription usage governor (week %, pace, level, cap)
    p = threads.canonical(thread.split(":", 1)[1])
    w = project_worker(p, index)
    rows = _worker_rows(p, index)
    if found is not None:
        found["project:" + p] = w
    if w is not None:
        wo, cwd = worker_obj(w), w.cwd
    elif rows:
        wo, cwd = _row_worker_obj(rows[-1]), rows[-1]["cwd"]
    else:
        wo, cwd = None, (_paused().get(p) or {}).get("cwd")
    st = project_state(p)
    from . import verdict as _verdict
    run = _run(p, st, w)
    kind = _verdict.kind_of(p)
    rs = (run or {}).get("state")
    if wo and wo.get("state") == "suspended" and rs in ("approval", "owner", "scheduled", "archived"):
        # the run state is what counts (live 12-28: ~20 projects read "suspended" in the app while the loop had them
        # awaiting approval or waiting on the owner): no process between turns is normal for those
        wo = {**wo, "state": "idle"}
    verdict = {"archived": "archived", "running": "working", "starting": "working", "approval": "awaiting approval",
               "owner": "waiting on you", "scheduled": "scheduled", "held": "held"}.get(rs or "", "needs attention" if rs
                                                                                    else "unknown")
    obj = {"id": "project:" + p, "kind": "project", "title": title(p, index), "project": p,
            "cwd": config.tilde(cwd) if cwd else None, "worker": wo, "paused": st == "paused",
            "state": st, "archived": st == "done", "pending_questions": pending.get(p, 0),
            "last": _last("project:" + p), "run": run, "project_kind": kind, "verdict": verdict,
            "archive": _archive_kind(p) if st == "done" else None}
    from . import appview
    obj["status"] = appview.status(obj)   # the ONE tag the app shows; the brain's `workers action=view` prints it
    return obj


def _archive_kind(p: str) -> str | None:
    from . import approvals
    return approvals.archive_kind(p)


def _run(p: str, st: str, w) -> dict | None:
    """The project's run state and its reason (aetheris.runstate, published every tick): running | starting |
    archived | paused | held | compute | budget | violation. A live turn always shows as running."""
    from . import runstate
    r = runstate.run_of(p)
    if w is not None and getattr(w, "busy", False):
        return {"state": "running", "reason": "an agent is working", "at": (r or {}).get("at") or time.time()}
    if st == "done":
        return {"state": "archived", "reason": (r or {}).get("reason") or "done and archived",
                "at": (r or {}).get("at") or 0}
    if r and r.get("state") == "approval":
        from . import approvals
        v = approvals.verdict_of(p)
        if not v or v.get("verdict") != "done":     # never shown without the brain's review verdict
            return {"state": "reviewing", "reason": "Aetheris is reviewing it (no review verdict yet)",
                    "at": r.get("at")}
    if r and r.get("state") == "archived":
        # a stale "archived" from before a restore (the project isn't done): never shown as archived (the app's
        # "alert · not archived"); the loop publishes its real state on the next tick
        return {"state": "violation", "reason": "restored, not archived: the loop starts its agent",
                "at": r.get("at") or 0}
    if r and r.get("state") == "starting" and time.time() - float(r.get("at") or 0) > STARTING_TTL_S:
        # "restarting" is only true right after the send: past STARTING_TTL_S with no turn in flight the agent
        # has answered (live 12-28: 16 agents read "restarting" for hours). Its real state: what the loop decided
        # for its last result, else not running (red) until the next tick gives it work
        from . import limbo
        e = (db.kv_get(limbo.KV, {}) or {}).get(threads.canonical(p)) or {}
        from . import approvals
        v = approvals.verdict_of(p)
        if e.get("outcome") == "awaiting_approval" and v and v.get("verdict") == "done":
            return {"state": "approval", "reason": "awaiting the owner's approval: " + v["evidence"][:300],
                    "at": r.get("at")}
        # its turn ended and the loop hasn't decided yet: Reviewing (runstate.quick_review decides within a minute)
        return {"state": "reviewing", "reason": "its turn ended: Aetheris is reviewing it", "at": r.get("at")}
    return dict(r) if r else None


STARTING_TTL_S = 120


def thread_list() -> list[dict]:
    """Every thread for the app. Runs on the event loop (the shared SQLite connection lives there), so it reads the
    workers table and the per-thread times once each instead of per project: it used to block the loop for seconds
    on every call, and the app calls it after nearly every event (the SSE stream stalled, the app showed
    'reconnecting')."""
    pending = _pending_by_project()
    index = worker_index()
    found: dict = {}
    projects = [thread_obj("project:" + p, pending, index, found) for p in known_projects()]
    last_ts = hub.last_ts_all()

    def activity(t):
        w = found.get(t["id"])
        return max(last_ts.get(t["id"], 0.0), (getattr(w, "last_activity", 0) or 0) if w else 0)
    projects.sort(key=activity, reverse=True)
    projects.sort(key=lambda t: t["archived"])   # stable: archived ones after the rest, each by activity
    return [thread_obj("main", pending)] + projects


# ---------------------------------------------------------------- actions
def _track(bot, coro) -> asyncio.Task:
    """Run an app-originated turn in the background; bot.busy() counts it so a deploy never cuts it off."""
    tasks = bot.__dict__.setdefault("_app_tasks", set())
    t = asyncio.create_task(coro)
    tasks.add(t)

    def done(x):
        tasks.discard(x)
        if not x.cancelled() and x.exception():
            log.error("app turn failed: %r", x.exception())
    t.add_done_callback(done)
    return t


INFLIGHT_KV = "inflight_app"     # app messages to main whose turn hasn't finished: re-run after a crash/restart
RECOVER_MAX_AGE = 3 * 3600       # like bot.RECOVER_MAX_AGE (Discord's restart recovery)


def _inflight_track(task: asyncio.Task, eid, text: str, where: str, ids: list[str]) -> None:
    """Record the message until its turn ends. A turn cut off by the process dying (SIGKILL, OOM, a restart that
    cancelled it) stays recorded and recover_inflight answers it on the next start; before, an app message whose
    turn died with the process was never answered (only Discord messages were recovered)."""
    if eid is None:
        return
    key = str(eid)
    d = db.kv_get(INFLIGHT_KV, {}) or {}
    d[key] = {"text": text, "where": where, "ids": ids, "ts": time.time()}
    db.kv_set(INFLIGHT_KV, dict(list(d.items())[-50:]))

    def done(x: asyncio.Task):
        if x.cancelled():
            return          # cut off by a shutdown: answer it after the restart
        try:
            cur = db.kv_get(INFLIGHT_KV, {}) or {}
            if cur.pop(key, None) is not None:
                db.kv_set(INFLIGHT_KV, cur)
        except Exception:
            log.exception("inflight_app cleanup failed")
    task.add_done_callback(done)


async def recover_inflight(bot, delay: float = 1.0) -> int:
    """On startup: answer the owner's app messages whose turn was cut off by the previous process dying. They are
    re-read together in ONE reply (the inbox batches them), once (cleared first: a crash loop never repeats them).
    -> number of messages re-run."""
    pend = db.kv_get(INFLIGHT_KV, {}) or {}
    if not pend:
        return 0
    db.kv_set(INFLIGHT_KV, {})
    now = time.time()
    todo = [v for _, v in sorted(pend.items(), key=lambda kv: kv[1].get("ts", 0))
            if isinstance(v, dict) and v.get("text") is not None and now - v.get("ts", 0) < RECOVER_MAX_AGE]
    if not todo:
        return 0
    await asyncio.sleep(delay)
    log.warning("recovering %d unanswered app message(s) after a restart", len(todo))
    db.audit("aetheris", "recover_app_msgs", " | ".join(v["text"][:80] for v in todo)[:500])
    hub.emit("main", "notice", {"text": f"Back after a restart — answering your "
                                        f"{'message' if len(todo) == 1 else f'{len(todo)} messages'} from before.",
                                "level": "info"})
    for v in todo:
        _track(bot, brain_turn("main", v["text"], v["where"], v.get("ids") or None))
        await asyncio.sleep(0)   # in order: the inbox queues them and answers them together
    return len(todo)


async def brain_turn(key: str, text: str, where: str, images: list[str] | None = None) -> str:
    """A brain turn from the app: the reply is events only (never mirrored to Discord). images: attachment ids,
    shown to the model as image blocks of this turn."""
    from .brain import brain
    with app_hub.origin("app"):   # the app handler echoed the message already
        if images:
            return await brain.handle(key, text, where, images=images)
        return await brain.handle(key, text, where)


def _addressed(text: str) -> bool:
    from .bot import addressed
    return addressed(text)


def main_where(surf: str = "", inferred: bool = False, locked: bool | None = None, device: str = "") -> str:
    """The 'where:' of an app message to Aetheris: the app plus the client surface it came from (and, from the
    voice assistant, whether the phone is locked and which device it is)."""
    return MAIN_WHERE + (f", surface {surface.where(surf, inferred, locked, device)}" if surf else "")


async def to_project(bot, project: str, text: str, to: str, images: list[str] | None = None,
                     surf: str = "", inferred: bool = False) -> str:
    """A message in a project thread: like writing in its Discord thread (the worker gets it, a pending question
    is answered, a paused project resumes), or to Aetheris with this project as context. images: attachment ids
    (image blocks for the brain or the worker; a pending question's answer can only be text, so it names them)."""
    p = threads.canonical(project)
    w = project_worker(p)
    if to != "aetheris" and not _addressed(text) and project_state(p) == "done":
        # the owner wrote to an archived project's agent: that is the owner restoring it (agents themselves can
        # never wake an archived project)
        from . import proactive
        proactive.mark_project(p, "active", "restored: the owner wrote to its agent", by="owner")
        hub.emit(app_hub.project_thread(p), "notice", {"text": "Restored from the archive.", "level": "info"})
    from . import governor
    gst = governor.state()
    if gst.get("known") and gst["level"] != "green" and to != "aetheris":
        day = int(time.time() // 86400)
        told = db.kv_get("governor_owner_notice", {}) or {}
        if told.get(p) != day:
            told[p] = day
            db.kv_set("governor_owner_notice", told)
            hub.emit(app_hub.project_thread(p), "notice", {"text": "Running because you asked. "
                     + governor.status_line(), "level": "info"})
    if to == "aetheris" or _addressed(text) or (w is None and not is_paused(p)):
        tid = threads.thread_for(p)
        key = f"thread:{tid}" if tid else f"project:{p}"
        where = (f"{main_where(surf, inferred)}, project thread {title(p)}" + (f" (worker {w.id})" if w else "")
                 + "; your reply is shown in that thread")
        return await brain_turn(key, text, where, images)
    from . import hold
    with app_hub.origin("app"), hold.owner_override():   # the owner writing to an agent themself: the hold allows it
        if is_paused(p):
            if images:
                return await bot.resume_project(p, text, images=images)
            return await bot.resume_project(p, text)
        if answer_pending(w, text, images):
            return "answered"
        if orphan_live(w):
            # its session still runs on the worker host, cut off from us by a restart: sending now would start a
            # second process on that session (ending the running one mid-turn). It gets the message when the turn
            # ends, as in Discord threads.
            from .workers import manager
            note = attachments.note([m for m in (attachments.get(a) for a in images or []) if m], ", not shown here") \
                if images else ""
            manager.queue_task(w.id, (text + (" " + note if note else "")).strip())
            hub.emit(app_hub.project_thread(p), "notice", {"text": "Its agent is in the middle of a turn: it gets "
                     "your message when that turn ends.", "level": "info"})
            return "queued"
        await send_to(w, text, images)
        return "sent"


def junk_answer(text: str) -> bool:
    """An answer with no letters or digits at all ("?", "/", "..."): never recorded as the owner's answer."""
    return not re.search(r"[^\W_]", text or "")


def pending_question(w):
    """The worker's newest pending question the owner's message can answer (never a guest-origin approval: those
    are answered only through POST questions/<qid>/answer). -> row(id, options) | None."""
    return db.one("SELECT id, options FROM questions WHERE worker_id=? AND status='pending' AND COALESCE(by_guest,0)=0 "
                  "ORDER BY created DESC LIMIT 1", w.id)


def answer_pending(w, text: str, images: list[str] | None = None) -> bool:
    """The owner's message answers the worker's pending question, if it has one (a choice by number or text; images
    are named, an answer can only be text). -> answered."""
    from . import api
    from .bot import resolve_choice
    q = pending_question(w)
    if not q or (text and not images and junk_answer(text)):
        return False      # a wordless message ("?", "/") is a message to the agent, never the answer
    ans = resolve_choice(text, json.loads(q["options"] or "[]")) if text else ""
    if images:
        metas = [m for m in (attachments.get(a) for a in images) if m]
        ans = (ans + " " + attachments.note(metas, ", not shown here")).strip()
    return api.answer_question(q["id"], ans)


def orphan_live(w) -> bool:
    """Its session still runs on the worker host, cut off from us by a restart (a send now would start a second
    process on that session)."""
    from . import bgprobe
    return not w.busy and not w.proc_alive() and bgprobe.is_live(w.session_id or "")


async def send_to(w, text: str, images: list[str] | None = None) -> None:
    if images:
        await w.send(text, images=images)
    else:
        await w.send(text)


async def archive(bot, p: str) -> tuple[int, str]:
    """The app's archive: Aetheris's mark done (proactive state done; its Discord thread archived, not deleted,
    while Discord is on), and every agent of the project halted: a turn in flight is cut, and any copy still
    running on the worker host (e.g. orphaned by a restart) is ended. An archived project's agents can't run
    (workers.Archived) until it is restored. -> (status, text)."""
    from . import approvals, proactive
    # the owner's own archive button is their explicit approval of the whole project as done: recorded first
    approvals.record(p, "owner (app archive button)", "Archived with the archive button in the app.")
    pkey = proactive.mark_project(p, "done", "archived from the app", by="app")
    dn = db.kv_get("done_notices", {}) or {}
    if dn.pop(pkey, None) is not None:   # the owner did it: nobody needs to tell them it is done
        db.kv_set("done_notices", dn)
    out = f"{title(pkey)} archived"
    tid = threads.thread_for(pkey)
    if tid and config.DISCORD_ENABLED and hasattr(bot, "archive_project_thread"):
        try:
            t = await bot.get_thread(tid)
            if t:
                out += "; thread archived to " + await bot.archive_project_thread(t, "project done", delete=False)
        except Exception as e:
            log.warning("archiving the Discord thread of %s failed: %r", pkey, e)
    halted = await halt_project(pkey, "project archived")
    if halted:
        out += f"; stopped {', '.join(halted)}"
    return 200, out


async def halt_project(p: str, why: str) -> list[str]:
    """Halt every open worker of project p (see Worker.halt). -> ids halted."""
    from .workers import manager
    key = threads.canonical(p)
    out = []
    for r in db.q("SELECT id, project FROM workers WHERE status NOT IN ('stopped','gone')"):
        if threads.canonical(r["project"]) != key:
            continue
        w = manager.get_or_load(r["id"])
        if w is not None:
            await w.halt(why)
            out.append(w.id)
    return out


# ---------------------------------------------------------------- routes
def add_routes(app: web.Application, bot) -> None:
    async def info(_req):
        from . import voice
        from .version import info as _vinfo
        vi = _vinfo()
        ver = vi["version"]
        return web.json_response({"name": config.NAME, "version": ver, "commit": vi.get("commit", ""),
                                  "built": vi.get("built", ""), "owner": config.OWNER,
                                  "voice": {"tts": bool(config.VOICE_ENABLED),
                                            "provider": voice.tts_provider() if config.VOICE_ENABLED else None},
                                  "discord": bool(config.DISCORD_ENABLED)})

    async def status(_req):
        from . import availability as av, llm
        from .workers import manager
        ws = []
        for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created"):
            w = manager.get_or_load(r["id"])
            if w:
                ws.append(worker_obj(w, project=True))
        ws += [worker_obj(w, project=True) for w in manager.workers.values() if w.busy
               and w.id not in {x["id"] for x in ws}]
        from . import governor
        return web.json_response({"availability": av.current().line(), "budget": llm.budget_line(), "workers": ws,
                                  "usage": governor.status_obj()})

    async def usage_get(_req):
        """The weekly usage governor: status, the priority list and the projects to choose from (per instance)."""
        from . import governor
        return web.json_response({**governor.status_obj(), "candidates": governor.candidate_projects()})

    async def usage_priority(req):
        """Set this instance's priority projects: {"projects": ["name", ...]} ([] = none, a choice too)."""
        from . import governor
        d = await body(req)
        ps = (d or {}).get("projects")
        if not isinstance(ps, list) or not all(isinstance(x, str) for x in ps):
            return err(422, "projects must be a list of project names")
        keys = governor.set_priorities(ps)
        db.audit("app", "usage:priority", ", ".join(keys) or "(none)")
        return web.json_response({**governor.status_obj(), "candidates": governor.candidate_projects()})

    async def usage_post(req):
        """The owner's budget controls (as workers action=budget). body {action, ...}: refresh · set {percent} ·
        override {project, hours?} · clear-override {project} · clear-queue · priorities {projects: [...]}
        (ORDERED, first = most important) -> {"usage": the usage object}."""
        from . import governor
        d = await body(req) or {}
        a = d.get("action")
        try:
            if a == "refresh":
                await governor.refresh(force=True)
            elif a == "set":
                pct = float(d.get("percent"))
                if not 0 <= pct <= 100:
                    return err(422, "percent must be 0-100")
                governor.set_manual(pct)
            elif a in ("override", "clear-override"):
                p = (d.get("project") or "").strip()
                if not p:
                    return err(422, "project required")
                if a == "override":
                    governor.set_override(p, float(d.get("hours") or 24))
                else:
                    await governor.command("clear-override", p)
            elif a == "clear-queue":
                await governor.command("clear-queue")
            elif a == "priorities":
                ps = d.get("projects")
                if not isinstance(ps, list) or not all(isinstance(x, str) for x in ps):
                    return err(422, "projects must be a list of project names")
                governor.set_priorities(ps)
            else:
                return err(422, "action must be refresh, set, override, clear-override, clear-queue or priorities")
        except (TypeError, ValueError):
            return err(422, "bad value")
        db.audit("app", f"usage:{a}", json.dumps({k: v for k, v in d.items() if k != "action"})[:300])
        app_hub.threads_changed()      # clients refetch the list; the main thread carries the usage
        return web.json_response({"usage": governor.status_obj()})

    async def threads_route(_req):
        return web.json_response({"threads": thread_list()})

    def _thread(req) -> str | None:
        return _thread_id(req.match_info["tid"])

    def _thread_id(t: str) -> str | None:
        if t.startswith("project:"):
            t = "project:" + threads.canonical(t[8:])
        return t if is_known(t) else None

    async def events(req: web.Request):
        t = _thread(req)
        if not t:
            return err(404, "unknown thread")
        try:
            before = int(req.query["before"]) if req.query.get("before") else None
            limit = int(req.query.get("limit") or 200)
        except ValueError:
            return err(422, "before and limit must be integers")
        evs, more = hub.page(t, before, max(1, min(limit, 500)))
        return web.json_response({"events": evs, "more": more})

    async def search(req: web.Request):
        """GET /app/v1/search?q=…[&thread=…][&limit=…]: messages across all history containing q (3+ chars)."""
        q = (req.query.get("q") or "").strip()
        if len(q) < 3:
            return err(422, "q needs at least 3 characters")
        t = None
        if req.query.get("thread"):
            t = _thread_id(req.query["thread"])
            if not t:
                return err(404, "unknown thread")
        try:
            limit = max(1, min(int(req.query.get("limit") or 20), 50))
        except ValueError:
            return err(422, "limit must be an integer")
        return web.json_response({"events": hub.search(q, t, limit)})

    async def messages(req: web.Request):
        t = _thread(req)
        if not t:
            return err(404, "unknown thread")
        d = await body(req)
        if d is None:
            return err(422, "JSON object required")
        ids = d.get("attachments") or []
        if not isinstance(ids, list) or len(ids) > attachments.MAX_PER_MESSAGE or not all(
                isinstance(a, str) for a in ids):
            return err(422, f"attachments must be a list of at most {attachments.MAX_PER_MESSAGE} ids")
        ids = list(dict.fromkeys(ids))
        metas = [attachments.get(a) for a in ids]
        if not all(metas):
            return err(422, "unknown attachment " + ", ".join(a for a, m in zip(ids, metas) if not m))
        txt = d.get("text", "" if ids else None)
        if not isinstance(txt, str) or not (txt.strip() or ids) or len(txt) > MAX_TEXT:
            return err(422, "text (non-empty string) required")
        to = d.get("to") or ("aetheris" if t == "main" else "worker")
        if to not in ("worker", "aetheris"):
            return err(422, "to must be worker or aetheris")
        cid = d.get("client_id")
        if cid is not None and not isinstance(cid, str):
            return err(422, "client_id must be a string")
        try:
            surf, inferred = surface.resolve(d.get("surface"), req.headers)
        except surface.Invalid as e:
            return err(422, str(e))
        locked = d.get("locked")
        if locked is not None and not isinstance(locked, bool):
            return err(422, "locked must be true or false")
        dev = _device(req)
        dev_label = f"{dev['name']} (id {dev['id']})" if dev else ""
        if bot is None:
            return err(503, "not ready")
        text = txt.strip()
        data = {"role": "user", "text": text, "source": "app", "surface": surf}
        if inferred:
            data["surface_inferred"] = True
        if locked is not None:
            data["locked"] = locked
        if cid:
            data["client_id"] = cid[:200]
        if ids:
            data["attachments"] = [attachments.public(m) for m in metas]
        ev = hub.emit(t, "message", data)
        if t == "main":
            where = main_where(surf, inferred, locked, dev_label)
            task = _track(bot, brain_turn("main", text, where, ids))
            _inflight_track(task, ev["id"] if ev else None, text, where, ids)
        else:
            _track(bot, to_project(bot, t[8:], text, to, ids, surf, inferred))
        return web.json_response({"ok": True, "event_id": ev["id"] if ev else None}, status=202)

    async def control(req: web.Request):
        t = _thread(req)
        if not t:
            return err(404, "unknown thread")
        if t == "main":
            return err(409, "no controls for main")
        d = await body(req)
        action = (d or {}).get("action")
        if action not in ("interrupt", "stop", "pause", "resume", "archive", "unarchive"):
            return err(422, "action must be interrupt, stop, pause, resume, archive or unarchive")
        p = t[8:]
        if action == "archive":
            if project_state(p) == "done":
                return err(409, "already archived")
            code, out = await archive(bot, p)
            if code != 200:
                return err(code, out)
            hub.emit(t, "notice", {"text": "Archived.", "level": "info"})
        elif action == "unarchive":
            from . import proactive
            if project_state(p) != "done":
                return err(409, "not archived")
            proactive.mark_project(p, "active", "unarchived from the app", by="owner")
            out = f"{title(p)} restored"
            hub.emit(t, "notice", {"text": "Restored from the archive.", "level": "info"})
        elif action == "pause":
            if is_paused(p):
                return err(409, "already paused")
            out = await bot.pause_project(p)
        elif action == "resume":
            if not is_paused(p):
                return err(409, "not paused")
            from . import hold
            with app_hub.origin("silent"), hold.owner_override():
                out = await bot.resume_project(p)
        else:
            # the square Stop ("stop", or "interrupt" from older app builds): a HARD kill of this one agent, its
            # process tree here and on the worker host (control.kill_agent). Status flips to stopped at once; the
            # host half runs at most control.HOST_WAIT_S before the response, then in the background. Other agents
            # are untouched. The owner's next message to it resumes the same session.
            from . import control
            from .workers import manager
            wid = (d or {}).get("worker_id")
            if wid:
                w = manager.get_or_load(str(wid))
                if w is None or threads.canonical(w.project) != threads.canonical(p):
                    return err(404, "no such worker in this project")
            else:
                w = project_worker(p)
            if w is None:
                return err(409, "no worker in this project")
            k = await control.kill_agent(w, "owner")
            out = (f"{w.id} stopped (hard kill); your next message to it resumes its session"
                   + ("" if k["host"] == "killed" else
                      " (the kill on the worker host is still finishing)" if k["host"] == "pending" else
                      f" (the kill on the worker host reported {k['host']})"))
            hub.emit(t, "notice", {"text": out, "level": "warn"})
            db.audit("app", f"control:{action}", f"{p}: {out[:300]}")
            app_hub.threads_changed()
            return web.json_response({"ok": True, "text": out, "action": action, **k})
        db.audit("app", f"control:{action}", f"{p}: {str(out)[:300]}")
        app_hub.threads_changed()
        return web.json_response({"ok": True, "text": out})

    async def control_state(req: web.Request):
        from . import control
        from .brain import brain
        from .workers import manager
        return web.json_response(control.state(manager, brain))

    async def control_hold(req: web.Request):
        from . import hold
        d = await body(req) or {}
        action = d.get("action")
        if action not in ("stop", "resume"):
            return err(422, "action must be stop or resume")
        reason = d.get("reason") if isinstance(d.get("reason"), str) else ""
        if action == "stop":   # a HARD kill of the orchestrator's running turn (control.stop_aetheris)
            from . import control
            from .brain import brain
            r = await control.stop_aetheris(brain, "owner", reason or "Stop pressed in the app")
            hub.emit("main", "notice", {"text": r["text"], "level": "warn"})
            return web.json_response({"ok": True, "hold": hold.state(),
                                      "killed": r["killed"], "tools": r["tools"], "dropped": r["dropped"]})
        else:
            st = hold.clear("owner", "Resume pressed in the app")
            hub.emit("main", "notice", {"text": f"Hold cleared: {config.NAME} works normally again.", "level": "info"})
        return web.json_response({"ok": True, "hold": st})

    async def control_stop_agents(req: web.Request):
        from . import control
        from .workers import manager
        d = await body(req) or {}
        r = await control.stop_all(manager, d.get("confirm") is True, "owner")
        if not r["ok"]:
            return web.json_response({"error": r["text"], "would_stop": r["would_stop"]}, status=409)
        hub.emit("main", "notice", {"text": r["text"], "level": "warn"})
        return web.json_response(r)

    async def hosts_route(_req: web.Request):
        """The worker hosts: id, label, live agents / cap, and which agents run where (aetheris.placement)."""
        from . import placement
        from .workers import manager
        hs = []
        for h in placement.hosts().values():
            if h.enabled:
                hs.append({"id": h.id, "label": h.label, "default": h.default, "max_agents": h.max_agents,
                           "live": placement.live_on(manager, h.id), "auto": h.auto,
                           "agents": [w.id for w in list(manager.workers.values()) if placement.host_id(w) == h.id
                                      and w.status not in ("stopped", "gone")]})
        return web.json_response({"mode": placement.mode(), "hosts": hs})

    async def move_agent(req: web.Request):
        """Move a project's agent to another worker host. body {host, worker_id?, sync_tree?: bool}. 200 with the
        result when it moved; 409 when refused (nothing changed) or failed and undone."""
        from . import placement
        from .workers import manager
        t = _thread(req)
        if not t or t == "main":
            return err(404, "unknown project thread")
        d = await body(req) or {}
        if not isinstance(d.get("host"), str) or not d["host"].strip():
            return err(422, "host required")
        p = t[8:]
        wid = d.get("worker_id")
        w = manager.get_or_load(str(wid)) if wid else project_worker(p)
        if w is None or threads.canonical(w.project) != threads.canonical(p):
            return err(404, "no such worker in this project")
        r = await placement.move_agent(w, d["host"].strip(), sync_tree=d.get("sync_tree") is True, by="owner")
        hub.emit(t, "notice", {"text": r.text, "level": "info" if r.ok else "warn"})
        app_hub.threads_changed()
        return web.json_response({"ok": r.ok, "text": r.text, "mode": r.mode, "src": r.src, "dst": r.dst,
                                  "refused": r.refused, "rolled_back": r.rolled_back, "backups": r.backups},
                                 status=200 if r.ok else 409)

    async def control_read_now(req: web.Request):
        from . import inbox
        from .brain import brain
        return web.json_response({"ok": True, "text": inbox.read_now(brain, "main")})

    async def answer(req: web.Request):
        from . import api
        from .bot import resolve_choice
        qid = req.match_info["qid"]
        d = await body(req)
        if d is None or not isinstance(d.get("answer"), str) or not d["answer"].strip():
            return err(422, "answer (non-empty string) required")
        if junk_answer(d["answer"]):
            # live 12-26: stray taps/keys recorded "?" and "/" as the owner's answer; the agent got nothing usable
            return err(422, "answer has no words: pick an option or type an answer")
        r = db.one("SELECT status, options FROM questions WHERE id=?", qid)
        if not r:
            return err(404, "unknown question")
        if r["status"] != "pending" or not api.answer_question(
                qid, resolve_choice(d["answer"], json.loads(r["options"] or "[]")), via=api.OWNER_ROUTE):
            return err(409, "already answered")
        return web.json_response({"ok": True})

    async def tts(req: web.Request):
        if not config.VOICE_ENABLED:
            return err(404, "voice is off")
        d = await body(req)
        if d is None or not isinstance(d.get("text"), str) or not d["text"].strip():
            return err(422, "text required")
        from . import voice
        profile = d.get("profile")
        if profile is not None and profile not in voice.PROFILES:
            return err(422, "profile must be one of " + ", ".join(voice.PROFILES))
        t0 = time.time()
        if profile is None:   # the general voice, exactly as before
            path, used = await voice.tts(d["text"][:5000], "ogg"), voice.tts_provider()
        else:
            path, used = await voice.tts_profile(d["text"][:5000], "ogg", profile)
        log.info("tts %s: %d chars by %s in %.2f s", profile or "default", len(d["text"]), used, time.time() - t0)
        try:
            data = await asyncio.to_thread(lambda: open(path, "rb").read())
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        # Which voice answered, so the phone can show "fallback voice" (docs/protocol.md, "Voice assistant").
        wanted = voice._profile(profile, "tts_provider") or voice.tts_provider()
        return web.Response(body=data, content_type="audio/ogg",
                            headers={"X-Aetheris-Voice-Provider": used,
                                     "X-Aetheris-Voice-Fallback": "1" if used != wanted else "0"})

    async def stream(req: web.Request):
        since = req.query.get("since") or req.headers.get("Last-Event-ID")
        try:
            since_id = int(since) if since not in (None, "") else None
        except ValueError:
            return err(422, "since must be an integer")
        # ping=1: keep-alives as `event: ping` frames instead of comments, so an EventSource client can see them and
        # tell a stalled link (no frame for 2-3 pings) from a quiet one, then reconnect without a page refresh
        named_ping = req.query.get("ping") == "1"
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        tok = _bearer(req)
        sub = hub.subscribe()   # before the replay, so nothing falls between replay and live
        try:
            await resp.prepare(req)
            # Bytes at once: until the first ping (15 s) a proxy may hold the headers back, and the voice assistant
            # waits for this stream before it sends.
            # retry: EventSource reconnects after 1 s instead of the browser default (3-5 s) when the link drops
            await resp.write(b": connected\nretry: %d\n\n" % RETRY_MS)
            last = 0
            if since_id is not None:
                top = hub.max_id()
                if hub.count_since(since_id) > app_hub.REPLAY_MAX:
                    await resp.write(sse({"id": top, "ts": time.time(), "thread": "main",
                                          "kind": "reset", "data": {}}))
                    last = top
                else:
                    for ev in hub.since(since_id, app_hub.REPLAY_MAX):
                        await resp.write(sse(ev))
                        last = ev["id"]
            # A reconnect after a network blip lost the live-only ack: if the owner is still waiting for a reply, say
            # so again (otherwise the app shows nothing until the whole turn ends).
            from . import inbox
            if inbox.owner_waiting("main"):
                await resp.write(sse({"ts": time.time(), "thread": "main", "kind": "notice",
                                      "data": {"text": "Got it — I'm on it.", "level": "info", "ack": True,
                                               "replayed": True}}))
            while True:
                ev = await sub.get(PING_S)
                if sub.dropped or not token_still_valid(tok):
                    break   # too slow, or the app token was rotated/expired: an open stream must not outlive it
                if ev is None:
                    await resp.write(b"event: ping\ndata: {}\n\n" if named_ping else b": ping\n\n")
                    continue
                if ev.get("id") is not None and ev["id"] <= last:
                    continue   # already sent in the replay
                await resp.write(sse(ev))
        except ConnectionResetError:
            pass
        finally:
            hub.unsubscribe(sub)
        return resp

    # ---------------------------------------------------------------- devices (docs/protocol.md, "Device channel")
    def _device(req: web.Request) -> dict | None:
        """Who the paired device is, as the web app says (X-Aetheris-Device-*). None without an id."""
        from urllib.parse import unquote
        h = req.headers
        did = h.get("X-Aetheris-Device-Id", "")
        if not did.isdigit():
            return None
        return {"id": int(did), "name": unquote(h.get("X-Aetheris-Device-Name", "") or f"device {did}")[:80],
                "kind": (h.get("X-Aetheris-Device-Kind") or "android")[:20],
                "scopes": (h.get("X-Aetheris-Device-Scopes") or "").split(),
                "caps": (h.get("X-Aetheris-Device-Caps") or "").split()}

    async def device_channel(req: web.Request):
        from .device_hub import hub as dhub
        d = _device(req)
        if d is None:
            return err(400, "device channel: no device (open it through /api/device/channel)")
        # ping=1: keep-alives as `event: ping` frames instead of comments, so an EventSource client can see them and
        # tell a stalled link (no frame for 2-3 pings) from a quiet one, then reconnect without a page refresh
        named_ping = req.query.get("ping") == "1"
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        c = dhub.connect(d["id"], d["name"], d["kind"], d["scopes"], d["caps"])
        try:
            await resp.prepare(req)
            await resp.write(sse({"ts": time.time(), "thread": "device", "kind": "hello",
                                  "data": {"device": c.public(), "ping_s": PING_S}}))
            while True:
                try:
                    msg = await asyncio.wait_for(c.queue.get(), PING_S)
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
                    continue
                if msg["kind"] == "_close":
                    break
                await resp.write(sse({"ts": time.time(), "thread": "device", "kind": msg["kind"],
                                      "data": msg["data"]}))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            dhub.disconnect(c)
        return resp

    async def device_results(req: web.Request):
        from .device_hub import hub as dhub
        d = _device(req)
        if d is None:
            return err(400, "no device")
        b = await body(req)
        if b is None:
            return err(422, "JSON object required")
        status, text = dhub.result(d["id"], b)
        return web.json_response({"ok": True}) if status == 200 else err(status, text)

    async def devices_online(_req):
        from .device_hub import hub as dhub
        return web.json_response({"devices": dhub.online()})

    # ---------------------------------------------------------------- speech to text (docs/protocol.md, "Voice")
    async def stt(req: web.Request):
        from . import voice
        if req.content_length is not None and req.content_length > STT_MAX:
            return err(413, f"audio too large (at most {STT_MAX} bytes)")
        data = await read_capped(req, STT_MAX)
        if data is None:
            return err(413, f"audio too large (at most {STT_MAX} bytes)")
        if len(data) < 64:
            return err(422, "audio required (the raw bytes of an ogg, webm, wav, mp3, m4a or flac file)")
        import tempfile
        fd, path = tempfile.mkstemp(prefix="aetheris-stt-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                samples = await asyncio.to_thread(voice._decode16k, path)
            except Exception:
                return err(415, "couldn't decode that audio")
            profile = req.query.get("profile") or None
            if profile is not None and profile not in voice.PROFILES:
                return err(422, "profile must be one of " + ", ".join(voice.PROFILES))
            wanted = voice._profile(profile, "stt_provider") or voice.stt_provider()
            secs = len(samples) / 16000
            # The level of what was sent: a near-silent clip (a muted or silenced mic) is visible in the log.
            import numpy as np
            peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
            if len(samples) < 1600:
                log.info("stt %s: %.2f s of audio, too short: empty", profile or "default", secs)
                return web.json_response({"text": "", "seconds": round(secs, 2),
                                          "provider": wanted, "fallback": False})
            t0 = time.time()
            try:
                text, used = await asyncio.to_thread(voice.transcribe_profile, samples, profile)
            except Exception as e:
                log.exception("stt %s failed after %.2f s (%.1f s of audio)", profile or "default", time.time() - t0, secs)
                return err(503, f"speech recognition failed: {str(e)[:200]}")
            log.info("stt %s: %.1f s of audio (peak %.3f) by %s in %.2f s -> %d chars%s", profile or "default", secs, peak,
                     used, time.time() - t0, len(text.strip()), "" if text.strip() else " (EMPTY)")
            if req.query.get("cleanup") in ("1", "true") and text.strip():
                try:
                    text = await voice.cleanup(text)
                except Exception:
                    log.exception("stt cleanup failed; returning the raw transcript")
            return web.json_response({"text": text.strip(), "seconds": round(len(samples) / 16000, 2),
                                      "provider": used, "fallback": used != wanted})
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    async def upload(req: web.Request):
        if req.content_length is not None and req.content_length > attachments.MAX_BYTES:
            return err(413, f"too large (at most {attachments.MAX_BYTES} bytes)")
        data = await read_capped(req, attachments.MAX_BYTES)
        if data is None:
            return err(413, f"too large (at most {attachments.MAX_BYTES} bytes)")
        try:
            from urllib.parse import unquote
            name = req.headers.get("X-Filename")
            att = await asyncio.to_thread(attachments.save, data, unquote(name) if name else None)
        except attachments.AttachmentError as e:
            return err(e.status, str(e))
        return web.json_response({"attachment": att}, status=201)

    async def download(req: web.Request):
        meta = attachments.get(req.match_info["aid"])
        if meta is None:
            return err(404, "unknown attachment")
        data = await asyncio.to_thread(attachments.read, meta["id"])
        return web.Response(body=data, content_type=meta["mime"], headers={
            "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"})

    async def close_streams(_app):
        for s in list(hub.subs):   # open SSE streams end now instead of holding up shutdown
            hub.drop(s)
        from .device_hub import hub as dhub
        for lst in list(dhub.conns.values()):   # device channels too (the devices reconnect to the new process)
            for c in lst:
                c.queue.put_nowait({"kind": "_close", "data": {}})
    app.on_shutdown.append(close_streams)

    P = PREFIX
    app.add_routes([
        web.get(P + "/info", info), web.get(P + "/status", status), web.get(P + "/threads", threads_route),
        web.get(P + "/usage", usage_get), web.put(P + "/usage/priority", usage_priority),
        web.post(P + "/usage", usage_post),
        web.get(P + "/threads/{tid}/events", events), web.get(P + "/search", search), web.post(P + "/threads/{tid}/messages", messages),
        web.post(P + "/threads/{tid}/control", control), web.post(P + "/questions/{qid}/answer", answer),
        web.post(P + "/tts", tts), web.get(P + "/stream", stream), web.post(P + "/attachments", upload),
        web.get(P + "/device/channel", device_channel), web.post(P + "/device/results", device_results),
        web.get(P + "/devices", devices_online), web.post(P + "/stt", stt),
        web.get(P + "/attachments/{aid}", download),
        web.get(P + "/control", control_state), web.post(P + "/control/hold", control_hold),
        web.post(P + "/control/stop-agents", control_stop_agents), web.post(P + "/control/read-now", control_read_now),
        web.get(P + "/hosts", hosts_route), web.post(P + "/threads/{tid}/move", move_agent)])
    from . import groups_api
    groups_api.add_routes(app, bot)


async def read_capped(req: web.Request, cap: int) -> bytes | None:
    """The raw body, read past aiohttp's client_max_size (1 MB) up to cap. None = larger than cap."""
    buf = bytearray()
    async for chunk in req.content.iter_chunked(256 * 1024):
        buf += chunk
        if len(buf) > cap:
            return None
    return bytes(buf)


def sse(ev: dict) -> bytes:
    """One SSE frame. Persisted events carry `id:` (so Last-Event-ID resumes exactly); live ones don't."""
    head = f"id: {ev['id']}\n" if ev.get("id") is not None else ""
    return (head + f"event: {ev['kind']}\ndata: {json.dumps(ev, separators=(',', ':'))}\n\n").encode()
