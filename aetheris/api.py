"""Local HTTP API (127.0.0.1 only) used by the workers' MCP server: questions and notes. The app's routes
(/app/v1/*, app_api.py) live on the same server with their own token."""
import asyncio
import logging
import os
import secrets
import time

from aiohttp import web

from . import app_hub, config, db, jobs, ssh_access, sunshine as _sun

STARTED = time.time()
from . import version as _version  # noqa: E402
_version.info()   # the running version, read once at startup

log = logging.getLogger("aetheris.api")
_events: dict[str, asyncio.Event] = {}


OWNER_ROUTE = "app-owner"   # via= of the app's POST questions/<qid>/answer: the only way to answer a guest approval


def answer_question(qid: str, answer: str, by: str = "owner", via: str = "") -> bool:
    r = db.one("SELECT status, by_guest, group_id FROM questions WHERE id=?", qid)
    if not r or r["status"] != "pending":
        return False
    if r["by_guest"] and via != OWNER_ROUTE:
        # a guest-origin approval: only the owner, through the app's question card (POST questions/<qid>/answer).
        # Never Aetheris, a Discord reply, a project-thread message or anything said in a room.
        from . import groups
        groups.gaudit("answer_refused", r["group_id"], by, f"{qid}: answer by {by} via {via or 'another path'} "
                      "refused (guest approvals are answered only by the owner in the app)")
        return False
    db.ex("UPDATE questions SET answer=?, status='answered', answered=?, answered_by=? WHERE id=?", answer,
          time.time(), by, qid)
    db.audit(by, "answer", f"{qid}: {answer[:500]}")
    ev = _events.get(qid)
    if ev:
        ev.set()
    _deliver_detached_soon(qid)
    if r["by_guest"]:
        from . import groups
        try:
            groups.on_answer(qid, answer)
        except Exception:
            log.exception("guest approval %s answered, but its follow-up failed", qid)
    if qid in (db.kv_get(CARDS_SHOWN, []) or []):   # only a card the owner saw gets its answer shown
        _app_question(qid, "question_answered", {"qid": qid, "answer": answer, "by": "owner" if by == "owner" else
                                                 "aetheris"})
    return True


def _deliver_detached_soon(qid: str) -> None:
    """An answer to a question whose ask_human already returned goes to its agent now (else the next tick)."""
    from . import runstate
    if qid not in (db.kv_get(runstate.KV_DETACHED, {}) or {}):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    from .workers import manager
    loop.create_task(runstate.deliver_detached(manager))


CARDS = "question_cards"          # qid -> the card's data, held until the question turns out to be for the owner
CARDS_SHOWN = "question_cards_shown"


def hold_question_card(qid: str, data: dict) -> None:
    """A new question's app card is held: the orchestrator triages and answers most agent questions itself, and
    the owner's feed shows a card only for a question that is genuinely theirs (show_question_card)."""
    cards = db.kv_get(CARDS, {}) or {}
    cards[qid] = data
    db.kv_set(CARDS, dict(list(cards.items())[-200:]))


def show_question_card(qid: str, force: bool = False) -> bool:
    """Show a held question card in the app (project thread + main, pushed to the phone) if the question is still
    pending, wasn't shown yet and the owner is reachable (unavailability holds it; critical breaks through).
    -> shown now."""
    r = db.one("SELECT status, urgency FROM questions WHERE id=?", qid)
    if not r or r["status"] != "pending":
        return False
    shown = db.kv_get(CARDS_SHOWN, []) or []
    if qid in shown:
        return False
    from . import availability as av
    if not force and av.route(r["urgency"] or "normal") == "queue":
        return False
    data = (db.kv_get(CARDS, {}) or {}).get(qid)
    if not data:
        return False
    if not data.get("by_guest"):
        # the owner's rule: agents never reach the owner directly. An agent's question goes to the main
        # conversation, which asks in its own words in the DM; it is never shown as a question box or card.
        # (Guest approvals keep their card: only the owner's answer in the app may approve a guest's action.)
        return False
    if not force and r["urgency"] != "critical":
        from . import hold, inbox
        if hold.active() or inbox.owner_waiting():
            return False   # on hold, or the owner is waiting for a reply: held (shown after the reply / Resume)
    dup = duplicate_card(qid, data, shown)
    if dup:
        db.kv_set(CARDS_SHOWN, (shown + [qid])[-300:])   # never shown twice under two ids
        db.audit("aetheris", "question_card_duplicate", f"{qid} = {dup}")
        prev = db.one("SELECT status, answer FROM questions WHERE id=?", dup)
        if prev and prev["status"] == "answered" and not data.get("by_guest"):
            # a repeat of a question answered within limbo.repeat_window_hours: it gets the same answer (by
            # Aetheris, never as the owner's) instead of hanging unseen
            answer_question(qid, prev["answer"] or "", by="aetheris")
        return False
    _app_question(qid, "question", data)
    db.kv_set(CARDS_SHOWN, (shown + [qid])[-300:])
    db.audit("aetheris", "question_card", qid)
    return True


def close_question_card(qid: str, why: str) -> None:
    """A cancelled question's card: a held card is dropped (never shown later), a shown one is closed in the app
    (the answered event, marked cancelled, by Aetheris)."""
    cards = db.kv_get(CARDS, {}) or {}
    if cards.pop(qid, None) is not None:
        db.kv_set(CARDS, cards)
    if qid in (db.kv_get(CARDS_SHOWN, []) or []):
        _app_question(qid, "question_answered", {"qid": qid, "answer": why, "by": "aetheris", "cancelled": True})


def duplicate_card(qid: str, data: dict, shown: list[str]) -> str | None:
    """The id of a still-pending card already shown that asks the same thing (same project, same text or nearly):
    the audit, limbo and the worker itself could each raise the same question under a new id. A question the audit
    raised (limbo) is also a duplicate of the same project's question answered within limbo.repeat_window_hours
    (the same text after ids/numbers/case are ignored, or nearly): the audit re-asked those every tick."""
    from . import limbo, threads
    if limbo.raised_by_rule(qid) and data.get("project") and not data.get("by_guest"):
        prev = limbo.recent_answer(threads.canonical(data["project"]), str(data.get("question") or ""))
        if prev is not None and prev["id"] != qid:
            return prev["id"]
    from .proactive import _pwords
    text = " ".join(str(data.get("question") or "").split()).lower()
    if not text:
        return None
    me = db.one("SELECT worker_id, question FROM questions WHERE id=?", qid)
    mine = _pwords(text)
    for r in db.q("SELECT q.id, q.question, q.worker_id, w.project FROM questions q LEFT JOIN workers w "
                  "ON w.id=q.worker_id WHERE q.status='pending' AND q.id<>?", qid):
        if r["id"] not in shown:
            continue
        same_worker = bool(me and me["worker_id"] and r["worker_id"] == me["worker_id"])
        same_project = bool(r["project"] and r["project"] == data.get("project"))
        if not (same_worker or same_project):
            continue
        other = " ".join((r["question"] or "").split()).lower()
        theirs = _pwords(other)
        if other == text or (min(len(mine), len(theirs)) >= 4
                             and len(mine & theirs) / max(1, len(mine | theirs)) >= 0.8):
            return r["id"]
    return None


def show_pending_cards() -> list[str]:
    """Cards of every pending question that was held (e.g. while the owner was away) and is still open."""
    return [r["id"] for r in db.q("SELECT id FROM questions WHERE status='pending' ORDER BY created")
            if show_question_card(r["id"])]


def _app_question(qid: str, kind: str, data: dict) -> None:
    """A question event in its project's app thread and in main (where pending questions are shown too)."""
    if not app_hub.enabled():
        return
    r = db.one("SELECT w.project FROM questions q LEFT JOIN workers w ON w.id = q.worker_id WHERE q.id=?", qid)
    if r and r["project"]:
        app_hub.emit(app_hub.project_thread(r["project"]), kind, data)
    app_hub.emit("main", kind, data)
    app_hub.threads_changed()


def token_ok(headers) -> bool:
    """X-Aetheris-Token, or any X-<name>-Token header: workers started before a rename of the assistant keep
    their API access until they restart. Constant-time compare."""
    import hmac
    for k, v in headers.items():
        if k.lower().startswith("x-") and k.lower().endswith("-token") and hmac.compare_digest(v, config.API_TOKEN):
            return True
    return False


@web.middleware
async def _auth(request: web.Request, handler):
    if request.path == "/app" or request.path.startswith("/app/"):
        from . import app_api   # the app's own Bearer token; the worker token never opens these, nor vice versa
        denied = app_api.auth_error(request)
        return denied if denied is not None else await handler(request)
    if config.API_TOKEN and not token_ok(request.headers):
        return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


def make_app(bot) -> web.Application:
    if config.API_HOST not in ("127.0.0.1", "localhost") and not config.API_TOKEN:
        raise SystemExit("AETHERIS_API_TOKEN is required when the API is not bound to loopback")
    app = web.Application(middlewares=[_auth])

    async def _warm_voice(_app):
        # The phone assistant's speech model, loaded in the background so its first turn doesn't wait 2–3 s for it.
        if getattr(config, "VOICE_ENABLED", False):
            from . import voice
            asyncio.get_running_loop().run_in_executor(None, voice.warm_assistant)
    app.on_startup.append(_warm_voice)

    async def _wake_secrets(_app):
        # credentials for waking guests' AIs, from the vault, in the background (startup isn't held up)
        if config.get("groups.wake_secrets"):
            from . import wake_secrets
            asyncio.get_running_loop().create_task(wake_secrets.load_all())
    app.on_startup.append(_wake_secrets)

    async def _hide_internal(_app):
        # injected/system turns stored before this build never render in the app (app_hub.hide_internal_history)
        from . import app_hub
        app_hub.hide_internal_history()
    app.on_startup.append(_hide_internal)

    async def _recover_app(_app):
        # the owner's app messages whose turn died with the previous process (app_api.recover_inflight)
        if bot is not None and config.APP_TOKEN:
            from . import app_api
            asyncio.get_running_loop().create_task(app_api.recover_inflight(bot))
    app.on_startup.append(_recover_app)

    async def ask(req: web.Request):
        d = await req.json()
        qid = "q" + secrets.token_hex(3)
        db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES(?,?,?,?,?,?,?)",
              qid, d.get("worker_id"), d.get("question", ""), __import__("json").dumps(d.get("options") or []),
              d.get("urgency", "normal"), "pending", time.time())
        _events[qid] = asyncio.Event()
        r = db.one("SELECT project FROM workers WHERE id=?", d.get("worker_id"))
        hold_question_card(qid, {"qid": qid, "worker_id": d.get("worker_id"),
                                 "project": r["project"] if r else None, "question": d.get("question", ""),
                                 "options": [str(o) for o in d.get("options") or []],
                                 "urgency": d.get("urgency", "normal")})
        asyncio.create_task(bot.post_question(qid))
        return web.json_response({"id": qid})

    async def answer(req: web.Request):
        qid = req.match_info["qid"]
        wait = min(float(req.query.get("wait", "0")), 60)
        r = db.one("SELECT status, answer FROM questions WHERE id=?", qid)
        if not r:
            return web.json_response({"status": "cancelled"})
        if r["status"] == "pending" and wait:
            ev = _events.setdefault(qid, asyncio.Event())
            try:
                await asyncio.wait_for(ev.wait(), wait)
            except asyncio.TimeoutError:
                pass
            r = db.one("SELECT status, answer FROM questions WHERE id=?", qid)
        return web.json_response({"status": r["status"], "answer": r["answer"]})

    async def ask_detach(req: web.Request):
        """A worker's ask_human returned before the answer (questions never block an agent): the answer, when it
        comes (the owner, triage, or the recommendation after runstate.auto_answer_minutes), is sent to the agent
        as a message (runstate.deliver_detached, every tick and right away below)."""
        from . import runstate
        d = await req.json()
        qid, wid = str(d.get("id") or ""), str(d.get("worker_id") or "")
        r = db.one("SELECT worker_id FROM questions WHERE id=?", qid)
        if not r or (wid and r["worker_id"] != wid):
            return web.json_response({"ok": False}, status=404)
        runstate.detach(qid, r["worker_id"])
        return web.json_response({"ok": True})

    async def notify(req: web.Request):
        d = await req.json()
        r = db.one("SELECT project FROM workers WHERE id=?", d.get("worker_id"))
        if r:
            # the agent's own words stay in its thread's activity feed (source activity: never pushed to the
            # owner's phone); the owner hears of it only from the main conversation (bot.worker_note)
            app_hub.emit(app_hub.project_thread(r["project"]), "notice", {
                "text": d.get("text", ""), "level": "warn" if d.get("urgency") in ("urgent", "critical") else "info",
                "source": "activity", "urgency": d.get("urgency", "low")})
        asyncio.create_task(bot.worker_note(d.get("worker_id"), d.get("text", ""), d.get("urgency", "low")))
        return web.json_response({"ok": True})

    async def attach(req: web.Request):
        """A worker's send_image: store the image and show it as the worker's message in its project thread (and in
        main when also_main)."""
        import base64
        import binascii
        import json as _json
        from . import app_api, attachments
        raw = await app_api.read_capped(req, attachments.MAX_BYTES * 4 // 3 + 64 * 1024)
        if raw is None:
            return web.json_response({"error": f"image too large (at most {attachments.MAX_BYTES} bytes)"},
                                     status=413)
        try:
            d = _json.loads(raw)
            data = base64.b64decode(d["data"], validate=True)
        except (ValueError, KeyError, TypeError, binascii.Error):
            return web.json_response({"error": "body must be JSON with base64 data"}, status=422)
        r = db.one("SELECT project FROM workers WHERE id=?", d.get("worker_id"))
        if not r:
            return web.json_response({"error": "unknown worker"}, status=422)
        try:
            att = await asyncio.to_thread(attachments.save, data, d.get("name"), True)   # send_image: images only
        except attachments.AttachmentError as e:
            return web.json_response({"error": str(e)}, status=e.status)
        msg = {"role": "assistant", "text": str(d.get("caption") or "")[:4000], "source": "worker",
               "attachments": [att]}
        shown = app_hub.emit(app_hub.project_thread(r["project"]), "message", msg)
        if d.get("also_main"):
            app_hub.emit("main", "message", msg)
        db.audit(f"worker:{d.get('worker_id')}", "attach", f"{att['id']} {att['name']} {msg['text'][:200]}")
        return web.json_response({"ok": True, "attachment": att, "shown": bool(shown)})

    async def ssh_route(req: web.Request):
        d = await req.json()
        t = max(5, min(int(d.get("timeout") or 120), 1800))
        coro = ssh_access.run(d["host"], d["command"], t)
        if d.get("background"):
            # builders poll job_status themselves; the owner is not pinged for their jobs
            out = await jobs.run("ssh", f"{d['host']}: {d['command']}", coro, f"worker:{d.get('worker_id')}",
                                 t, True, notify=False)
        else:
            out = await coro
        return web.json_response({"out": out})

    async def job_route(req: web.Request):
        d = await req.json()
        return web.json_response({"out": jobs.status_text(d.get("job_id") or None, d.get("action") or "status")})

    async def sunshine_route(req: web.Request):
        d = await req.json()
        a = d.get("action", "status")
        if a == "api":
            out = await _sun.call(d.get("method") or "GET", d.get("path") or "/", d.get("body") or "")
        elif a == "restart":
            out = await _sun.restart()
        elif a == "wake_display":
            out = await _sun.wake_display()
        else:
            out = await _sun.status()
        return web.json_response({"out": out})

    async def archive_route(req: web.Request):
        from . import threads
        d = await req.json()
        out = threads.read(d["file"], d.get("offset") or 0) if d.get("file") else threads.search(d.get("query") or "")
        return web.json_response({"out": out})

    async def recall_route(req: web.Request):
        from . import recall
        d = await req.json()
        out = await asyncio.to_thread(recall.search, d.get("query") or "", d.get("k") or 8, d.get("source"),
                                      d.get("since"), d.get("until"), d.get("agent"), d.get("thread"))
        return web.json_response({"out": out})

    async def proactive_route(req: web.Request):
        """Builders: the proactive audit as a read-only report (no resumes, no state changes)."""
        from . import proactive
        from .workers import manager
        a = await proactive.audit(manager, act=False)
        return web.json_response({"out": a.report()})

    # ---- the guest-turn policy (scripts/hooks/guest_policy.py) and approvals (worker_mcp request_approval)
    async def turn_policy_route(req: web.Request):
        from . import groups
        wid = req.query.get("worker") or ""
        if not wid:
            return web.json_response({"error": "worker required"}, status=422)
        return web.json_response(groups.turn_policy(wid))

    async def turn_policy_consume(req: web.Request):
        from . import groups
        try:
            d = await req.json()
        except Exception:
            d = None
        if not isinstance(d, dict) or not d.get("worker") or not d.get("action"):
            return web.json_response({"error": "worker and action required"}, status=422)
        if groups.consume(str(d["worker"]), str(d["action"])):
            return web.json_response({"ok": True})
        return web.json_response({"ok": False, "error": "no grant"}, status=409)

    async def turn_policy_blocked(req: web.Request):
        from . import groups
        try:
            d = await req.json()
        except Exception:
            d = None
        if not isinstance(d, dict) or not d.get("worker"):
            return web.json_response({"error": "worker required"}, status=422)
        acts = d.get("actions") if isinstance(d.get("actions"), list) else []
        groups.blocked(str(d["worker"]), str(d.get("tool") or "?")[:100], [str(a)[:20] for a in acts][:5],
                       str(d.get("reason") or "")[:300], str(d.get("detail") or "")[:300])
        return web.json_response({"ok": True})

    async def request_approval_route(req: web.Request):
        from . import groups
        try:
            d = await req.json()
        except Exception:
            d = None
        if not isinstance(d, dict) or not d.get("worker_id"):
            return web.json_response({"error": "worker_id required"}, status=422)
        qid, why = groups.request_approval(str(d["worker_id"]), str(d.get("action") or ""),
                                           str(d.get("summary") or ""))
        if not qid:
            return web.json_response({"id": None, "error": why}, status=409)
        _events[qid] = asyncio.Event()
        return web.json_response({"id": qid})

    async def ping_guest_route(req: web.Request):
        """A worker pings its guests in its own thread (worker MCP ping_guest), signed as its own agent by groups.py."""
        from . import groups
        try:
            d = await req.json()
        except Exception:
            d = None
        if not isinstance(d, dict) or not d.get("worker_id") or not isinstance(d.get("text"), str):
            return web.json_response({"error": "worker_id and text required"}, status=422)
        ev, why = groups.worker_ping(str(d["worker_id"]), d["text"], str(d.get("to") or ""))
        if ev is None:
            return web.json_response({"ok": False, "error": why}, status=409)
        return web.json_response({"ok": True, "event_id": ev.get("id"), "sender": ev["data"].get("sender_tag"),
                                  "to": ev["data"].get("to_names")})

    async def room_post_gone(_req):
        return web.json_response({"ok": False, "error": "rooms were removed: use ping_guest (write in your own "
                                  "thread, to the guest's addresses)"}, status=410)

    async def health(_req):
        return web.json_response({"ok": True})

    async def busy(_req):
        """Deploy gate: in-flight brain turns / owner messages being handled / background compactions."""
        b = bot.busy() if hasattr(bot, "busy") else {"messages": 0, "turns": {}, "compacting": []}
        b["idle"] = not (b["messages"] or b["turns"] or b["compacting"])
        if hasattr(bot, "restart_wait"):
            b.update(bot.restart_wait())   # idle covers brain turns only; these say which worker turns still hold it
        return web.json_response(b)

    async def restart(req: web.Request):
        """Deploy: restart this service as soon as nothing is in flight (never mid-turn). Returns immediately."""
        try:
            body = await req.json()
        except Exception:
            body = {}
        if not hasattr(bot, "request_restart"):
            return web.json_response({"error": "unsupported"}, status=501)
        ex = body.get("exclude_workers") or []
        return web.json_response(bot.request_restart(
            str(body.get("reason") or "deploy"), float(body.get("max_wait") or 6 * 3600),
            source=str(body.get("source") or ""), exclude_workers=[str(x) for x in ex if x] if isinstance(ex, list) else []))

    async def control_notice(req: web.Request):
        """The control service (aetheris.control_service): a notice for the owner's main thread, e.g. "the brain was
        unresponsive and was restarted" (posted once the brain answers again)."""
        try:
            d = await req.json()
        except Exception:
            d = {}
        text = str(d.get("text") or "").strip()[:1000]
        if not text:
            return web.json_response({"error": "text required"}, status=422)
        app_hub.emit("main", "notice", {"text": text, "level": "warn" if d.get("level") == "warn" else "info",
                                        "source": "control"})
        return web.json_response({"ok": True})

    async def health_info(_req):
        from .version import version as _ver
        return web.json_response({"ok": True, "pid": os.getpid(), "started": STARTED, "version": _ver()})

    app.add_routes([web.post("/restart", restart), web.get("/health_info", health_info), web.post("/control_notice", control_notice),
                    web.post("/ask", ask), web.post("/ask_detach", ask_detach), web.get("/answer/{qid}", answer), web.post("/notify", notify), web.post("/attach", attach),
                    web.post("/ssh", ssh_route), web.post("/job", job_route), web.post("/archive_search", archive_route), web.post("/recall", recall_route), web.post("/sunshine", sunshine_route), web.post("/proactive", proactive_route), web.get("/health", health),
                    web.get("/busy", busy), web.get("/turn-policy", turn_policy_route),
                    web.post("/turn-policy/consume", turn_policy_consume),
                    web.post("/turn-policy/blocked", turn_policy_blocked),
                    web.post("/request_approval", request_approval_route), web.post("/ping_guest", ping_guest_route),
                    web.post("/room_post", room_post_gone)])
    from . import app_api
    app_api.add_routes(app, bot)
    return app


async def start(bot) -> web.AppRunner:
    runner = web.AppRunner(make_app(bot))
    await runner.setup()
    site = web.TCPSite(runner, config.API_HOST, config.API_PORT)
    await site.start()
    log.info("api on %s:%s", config.API_HOST, config.API_PORT)
    from . import bgprobe
    from .workers import manager
    bgprobe.start(manager)
    return runner
