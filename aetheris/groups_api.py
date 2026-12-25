# SPDX-License-Identifier: AGPL-3.0-or-later
"""The app API's group routes (/app/v1/groups*, turn-policy, groups-audit), on the app token like every /app/v1
route. The web app calls them on a guest's behalf after checking membership; the acting user comes in
X-Aetheris-Actor. Logic lives in groups.py; the contract is docs/groups.md."""
from __future__ import annotations

import asyncio
import logging

from aiohttp import web

from . import attachments, config, groups, threads

log = logging.getLogger("aetheris.groups_api")

P = "/app/v1"


def add_routes(app: web.Application, bot) -> None:
    from .app_api import body, err
    groups.BOT = bot
    from . import wake
    wake.startup()   # an address stopped by a 401 is enabled again once its token was replaced
    if config.get("groups.full_history"):
        try:   # the earlier history of full-history agents, copied into the guests' conversations once
            res = groups.backfill_history()
            if any(res.values()):
                log.info("group history backfill: %s", res)
        except Exception:
            log.exception("group history backfill failed")

    def _gid(req) -> str | None:
        g = req.match_info["gid"]
        return g if groups.GID_RX.match(g) else None

    async def put_group(req: web.Request):
        gid = _gid(req)
        if not gid:
            return err(422, "group id must match ^[a-z0-9][a-z0-9-]{0,39}$")
        d = await body(req)
        if d is None:
            return err(422, "JSON object required")
        try:
            snap = groups.validate(d)
        except ValueError as e:
            return err(422, str(e))
        created = groups.put(gid, snap)
        return web.json_response({"ok": True, "created": created, "group": groups.group_obj(groups.get(gid))},
                                 status=201 if created else 200)

    async def delete_group(req: web.Request):
        gid = _gid(req)
        if not gid or not groups.delete(gid):
            return err(404, "unknown group")
        return web.json_response({"ok": True})

    async def list_groups(_req):
        return web.json_response({"groups": [groups.group_obj(g) for g in groups.all_groups()]})

    async def events(req: web.Request):
        gid = _gid(req)
        if not gid or not groups.get(gid):
            return err(404, "unknown group")
        try:
            before = int(req.query["before"]) if req.query.get("before") else None
            after = int(req.query["after"]) if req.query.get("after") else None
            limit = int(req.query.get("limit") or 200)
        except ValueError:
            return err(422, "before, after and limit must be integers")
        project = req.match_info.get("project")
        if project is not None and threads.canonical(project) not in groups.get(gid)["agents"] \
                and not groups.has_conversation(gid, project):   # a past agent: its conversation stays readable
            return err(404, "that agent is not in this group")
        evs, more = groups.page(gid, before, after, max(1, min(limit, 500)), project=project)
        return web.json_response({"events": evs, "more": more})

    async def post_message(req: web.Request):
        gid = _gid(req)
        g = groups.get(gid) if gid else None
        if not g:
            return err(404, "unknown group")
        try:
            actor = groups.check_actor(g, groups.parse_actor(req.headers.get("X-Aetheris-Actor")))
        except groups.BadActor as e:
            return err(422, str(e))
        project = req.match_info.get("project")
        if project is not None and threads.canonical(project) not in g["agents"]:
            return err(404, "that agent is not in this group")   # past agents are read-only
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
        if not isinstance(txt, str) or not (txt.strip() or ids) or len(txt) > groups.MAX_TEXT:
            return err(422, "text (non-empty string) required")
        cid = d.get("client_id")
        if cid is not None and not isinstance(cid, str):
            return err(422, "client_id must be a string")
        if bot is None:
            return err(503, "not ready")
        try:
            ev = groups.post(bot, g, actor, txt.strip(), d.get("to"), cid, metas,
                             project=project)
        except ValueError as e:
            return err(422, str(e))
        return web.json_response({"ok": True, "event_id": ev.get("id")}, status=202)

    async def attachment(req: web.Request):
        gid = _gid(req)
        aid = req.match_info["att"]
        if not gid or not groups.get(gid) or not groups.attachment_in_room(gid, aid):
            return err(404, "unknown attachment")
        meta = attachments.get(aid)
        if meta is None:
            return err(404, "unknown attachment")
        data = await asyncio.to_thread(attachments.read, meta["id"])
        return web.Response(body=data, content_type=meta["mime"], headers={
            "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"})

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

    async def audit(req: web.Request):
        try:
            after = float(req.query.get("after") or 0)
        except ValueError:
            return err(422, "after must be a unix timestamp")
        return web.json_response({"entries": groups.audit_entries(after)})

    app.add_routes([
        web.get(P + "/groups", list_groups), web.put(P + "/groups/{gid}", put_group),
        web.delete(P + "/groups/{gid}", delete_group), web.get(P + "/groups/{gid}/events", events),
        web.post(P + "/groups/{gid}/messages", post_message),
        # the guests' direct conversation with one agent (no addressing: everything goes to that agent)
        web.get(P + "/groups/{gid}/agents/{project}/events", events),
        web.post(P + "/groups/{gid}/agents/{project}/messages", post_message),
        web.get(P + "/groups/{gid}/attachments/{att}", attachment),
        web.get(P + "/turn-policy", turn_policy), web.post(P + "/turn-policy/consume", consume),
        web.get(P + "/groups-audit", audit)])
