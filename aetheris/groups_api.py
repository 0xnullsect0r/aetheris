# SPDX-License-Identifier: AGPL-3.0-or-later
"""The app API's guest routes (/app/v1/guests*, /app/v1/guest/*, turn-policy, guests-audit), on the app token like
every /app/v1 route. The web app pushes guest snapshots (owner side) and calls the guest routes on a guest's behalf
after checking who they are; the acting guest or guest AI comes in X-Aetheris-Actor. Logic lives in groups.py; the
contract is docs/groups.md. The old group/room routes answer 410 Gone."""
from __future__ import annotations

import asyncio
import logging
import time

from aiohttp import web

from . import app_hub, attachments, groups, threads
from .app_hub import hub

log = logging.getLogger("aetheris.groups_api")

P = "/app/v1"
PING_S = 15


def add_routes(app: web.Application, bot) -> None:
    from .app_api import body, err, sse
    groups.BOT = bot
    from . import wake
    wake.startup()   # an address stopped by a 401 is enabled again once its token was replaced

    # ------------------------------------------------------------ owner side: snapshots
    def _gid(req) -> str | None:
        g = req.match_info["guest"]
        return g if groups.GUEST_ID_RX.match(g) else None

    async def list_guests(_req):
        return web.json_response({"guests": [groups.guest_obj(g) for g in groups.all_guests()]})

    async def get_guest(req: web.Request):
        g = groups.get(_gid(req) or "")
        return web.json_response({"guest": groups.guest_obj(g)}) if g else err(404, "unknown guest")

    async def put_guest(req: web.Request):
        gid = _gid(req)
        if not gid:
            return err(422, "guest id must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
        d = await body(req)
        if d is None:
            return err(422, "JSON object required")
        try:
            created = groups.put(gid, groups.validate(d))
        except ValueError as e:
            return err(422, str(e))
        return web.json_response({"ok": True, "created": created, "guest": groups.guest_obj(groups.get(gid))},
                                 status=201 if created else 200)

    async def delete_guest(req: web.Request):
        gid = _gid(req)
        if not gid or not groups.delete(gid):
            return err(404, "unknown guest")
        return web.json_response({"ok": True})

    async def audit(req: web.Request):
        try:
            after = float(req.query.get("after") or 0)
        except ValueError:
            return err(422, "after must be a unix timestamp")
        return web.json_response({"entries": groups.audit_entries(after)})

    async def gone(_req):
        return web.json_response({"error": "groups and rooms were removed: guests talk in agent threads",
                                  "see": P + "/guests"}, status=410)

    # ------------------------------------------------------------ guest side
    def _caller(req) -> tuple[dict, dict] | web.Response:
        try:
            return groups.resolve(req.headers.get("X-Aetheris-Actor"))
        except groups.BadActor as e:
            return err(422, str(e))

    def _agent(req, g, a) -> str | None:
        p = threads.canonical(req.match_info["agent"])
        return p if groups.granted(g, a, p) else None

    async def my_threads(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        return web.json_response({"threads": groups.threads_for(*c)})

    async def events(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        g, a = c
        p = _agent(req, g, a)
        if not p:
            return err(404, "unknown thread")
        try:
            before = int(req.query["before"]) if req.query.get("before") else None
            after = int(req.query["after"]) if req.query.get("after") else None
            limit = int(req.query.get("limit") or 200)
        except ValueError:
            return err(422, "before, after and limit must be integers")
        evs, more = groups.page(g, a, p, before, after, max(1, min(limit, 500)))
        return web.json_response({"events": evs, "more": more})

    async def one(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        g, a = c
        p = _agent(req, g, a)
        try:
            eid = int(req.match_info["id"])
        except ValueError:
            return err(404, "unknown message")
        ev = groups.one_event(g, a, eid, p) if p else None
        return web.json_response({"event": ev}) if ev else err(404, "unknown message")

    async def message_by_id(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        try:
            eid = int(req.match_info["id"])
        except ValueError:
            return err(404, "unknown message")
        ev = groups.one_event(*c, eid)
        return web.json_response({"agent": ev["agent"], "event": ev}) if ev else err(404, "unknown message")

    async def post_message(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        g, a = c
        p = _agent(req, g, a)
        if not p:
            return err(404, "unknown thread")
        d = await body(req)
        if d is None:
            return err(422, "JSON object required")
        ids = d.get("attachments") or []
        if not isinstance(ids, list) or len(ids) > attachments.MAX_PER_MESSAGE or not all(
                isinstance(x, str) for x in ids):
            return err(422, f"attachments must be a list of at most {attachments.MAX_PER_MESSAGE} ids")
        ids = list(dict.fromkeys(ids))
        metas = [attachments.get(x) for x in ids]
        if not all(metas):
            return err(422, "unknown attachment " + ", ".join(x for x, m in zip(ids, metas) if not m))
        txt = d.get("text", "" if ids else None)
        if not isinstance(txt, str) or not (txt.strip() or ids) or len(txt) > groups.MAX_TEXT:
            return err(422, "text (non-empty string) required")
        cid = d.get("client_id")
        if cid is not None and not isinstance(cid, str):
            return err(422, "client_id must be a string")
        if bot is None:
            return err(503, "not ready")
        try:
            ev = groups.post(bot, g, a, p, txt.strip(), d.get("to"), cid, metas)
        except ValueError as e:
            return err(422, str(e))
        return web.json_response({"ok": True, "event_id": ev.get("id")}, status=202)

    async def attachment(req: web.Request):
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        aid = req.match_info["att"]
        if not groups.attachment_visible(*c, aid):
            return err(404, "unknown attachment")
        meta = attachments.get(aid)
        if meta is None:
            return err(404, "unknown attachment")
        data = await asyncio.to_thread(attachments.read, meta["id"])
        return web.Response(body=data, content_type=meta["mime"], headers={
            "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"})

    async def stream(req: web.Request):
        """The guest's view, live: every granted thread, filtered and redacted per event with the snapshot as it is
        at that moment (a revoked grant or guest stops at once)."""
        c = _caller(req)
        if isinstance(c, web.Response):
            return c
        gid, actor = c[0]["id"], c[1]
        since = req.query.get("since") or req.headers.get("Last-Event-ID")
        try:
            since_id = int(since) if since not in (None, "") else None
        except ValueError:
            return err(422, "since must be an integer")

        def frame(ev: dict) -> bytes | None:
            g = groups.get(gid)
            if g is None:
                raise ConnectionResetError   # the guest was removed: the stream ends
            v = groups.stream_view(g, actor, ev)
            return sse(v) if v else None

        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        sub = hub.subscribe()
        try:
            await resp.prepare(req)
            await resp.write(b": connected\n\n")
            last = 0
            if since_id is not None:
                top = hub.max_id()
                if hub.count_since(since_id) > app_hub.REPLAY_MAX:
                    await resp.write(sse({"id": top, "ts": time.time(), "thread": "", "kind": "reset", "data": {}}))
                    last = top
                else:
                    for ev in hub.since(since_id, app_hub.REPLAY_MAX):
                        f = frame(ev)
                        if f:
                            await resp.write(f)
                        last = ev["id"]
            while True:
                ev = await sub.get(PING_S)
                if sub.dropped:
                    break
                if ev is None:
                    if groups.get(gid) is None:
                        break
                    await resp.write(b": ping\n\n")
                    continue
                if ev.get("id") is not None and ev["id"] <= last:
                    continue
                f = frame(ev)
                if f:
                    await resp.write(f)
        except ConnectionResetError:
            pass
        finally:
            hub.unsubscribe(sub)
        return resp

    # ------------------------------------------------------------ turn policy (the hook, via the app token too)
    async def turn_policy(req: web.Request):
        wid = req.query.get("worker") or ""
        if not wid:
            return err(422, "worker required")
        return web.json_response(groups.turn_policy(wid))

    async def consume(req: web.Request):
        d = await body(req)
        if not d or not d.get("worker") or not d.get("action"):
            return err(422, "worker and action required")
        if groups.consume(str(d["worker"]), str(d["action"])):
            return web.json_response({"ok": True})
        return web.json_response({"ok": False, "error": "no grant"}, status=409)

    app.add_routes([
        web.get(P + "/guests", list_guests), web.get(P + "/guests/{guest}", get_guest),
        web.put(P + "/guests/{guest}", put_guest), web.delete(P + "/guests/{guest}", delete_guest),
        web.get(P + "/guests-audit", audit), web.get(P + "/groups-audit", audit),
        web.get(P + "/guest/threads", my_threads),
        web.get(P + "/guest/threads/{agent}/events", events),
        web.get(P + "/guest/threads/{agent}/events/{id}", one),
        web.post(P + "/guest/threads/{agent}/messages", post_message),
        web.get(P + "/guest/messages/{id}", message_by_id),
        web.get(P + "/guest/attachments/{att}", attachment),
        web.get(P + "/guest/stream", stream),
        web.route("*", P + "/groups", gone), web.route("*", P + "/groups/{tail:.*}", gone),
        web.get(P + "/turn-policy", turn_policy), web.post(P + "/turn-policy/consume", consume)])
