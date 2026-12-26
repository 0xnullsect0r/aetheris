"""Hard outbound guard. The bot may only *act* (send, react, type, edit, delete, respond to an interaction,
anything that is not a GET) in its own guild (DISCORD_GUILD_ID) and in DMs. Every other guild is read-only.
It is enforced at the HTTP layer of discord.py, so no code path can post elsewhere by accident, and inbound
interactions from other guilds are dropped before anything answers them.

The same layer enforces who may speak to the owner: a new message in a DM is refused unless the sender is the
main conversation (outgoing.SOURCE), and every outgoing message (channel, thread, DM, interaction or webhook) is
written to the audit log as 'discord_out' with its source and destination."""
import json
import logging

from . import config, db, outgoing

log = logging.getLogger("aetheris.guard")


class SendBlocked(Exception):
    pass


def allowed_guilds() -> set[int]:
    return {config.DISCORD_GUILD_ID}


def install_guard(bot) -> None:
    """Wrap discord.py's HTTP client so that every non-GET request aimed at a guild outside the allowlist is
    refused (fail closed when the target guild cannot be determined), and drop inbound interactions from such
    guilds so nothing ever answers them."""
    from discord.http import Route

    http = bot.http
    if getattr(http, "_aetheris_guarded", False):
        return
    orig = http.request
    chan_guild: dict[int, int | None] = {}  # channel id -> guild id (None = DM / no guild)

    async def channel_guild(cid: int) -> int | None:
        ch = bot.get_channel(cid)
        if ch is not None:
            g = getattr(ch, "guild", None)
            return g.id if g else None
        if cid in chan_guild:
            return chan_guild[cid]
        try:
            data = await orig(Route("GET", "/channels/{channel_id}", channel_id=cid))
        except Exception as e:
            raise SendBlocked(f"cannot resolve channel {cid} ({e}); refusing (fail closed)")
        gid = int(data["guild_id"]) if data.get("guild_id") else None
        chan_guild[cid] = gid
        return gid

    async def guarded(route, **kw):
        if route.method == "POST" and route.path == "/channels/{channel_id}/messages":
            cid = int(route.channel_id)
            gid = await channel_guild(cid)
            src = outgoing.current()
            dest = "dm" if gid is None else describe(bot, cid)
            text = message_text(kw)
            if gid is None and not outgoing.is_main(src):
                db.audit("guard", "dm_blocked", f"src={src} dest={dest} :: {text}"[:1500])
                log.warning("BLOCKED owner-DM message from non-main source %s: %.120s", src, text)
                raise SendBlocked(f"only the main conversation may write to the owner DM (source {src})")
            if gid is None and src.startswith("main:deliver"):
                from . import enforce
                if not enforce.may_deliver():   # backstop: deliver() outside an owner turn / the bundle flush
                    db.audit("guard", "dm_blocked", f"background deliver src={src} :: {text}"[:1500])
                    raise SendBlocked("background turns reach the owner only through the bundled channel")
            db.audit("discord", "discord_out", f"src={src} dest={dest} :: {text}"[:1500])
        if route.method != "GET":
            gid = None
            if route.guild_id is not None:
                gid = int(route.guild_id)
            elif route.channel_id is not None:
                gid = await channel_guild(int(route.channel_id))
            if gid is not None and gid not in allowed_guilds():
                db.audit("guard", "blocked", f"{route.method} {route.path} guild={gid}")
                log.warning("BLOCKED outbound %s %s to non-allowlisted guild %s", route.method, route.path, gid)
                raise SendBlocked(f"outbound {route.method} to guild {gid} is forbidden (read-only guild)")
        return await orig(route, **kw)

    http.request = guarded
    http._aetheris_guarded = True
    _log_webhooks()

    st = bot._connection
    orig_inter = st.parsers.get("INTERACTION_CREATE")
    if orig_inter:
        def parse_interaction(data):
            gid = data.get("guild_id")
            if gid and int(gid) not in allowed_guilds():
                log.info("dropped interaction from read-only guild %s", gid)
                return None
            return orig_inter(data)
        st.parsers["INTERACTION_CREATE"] = parse_interaction


def describe(bot, cid: int) -> str:
    ch = bot.get_channel(cid)
    name = getattr(ch, "name", None)
    kind = "thread" if getattr(ch, "parent_id", None) else "channel"
    return f"{kind}:{cid}" + (f" ({name})" if name else "")


def message_text(kw: dict) -> str:
    """Best-effort content of a create-message request (json payload or multipart payload_json)."""
    payload = kw.get("json") or kw.get("payload")
    if payload is None:
        for part in kw.get("form") or kw.get("multipart") or []:
            if part.get("name") == "payload_json":
                try:
                    payload = json.loads(part.get("value") or "{}")
                except Exception:
                    payload = {}
                break
    payload = payload or {}
    if isinstance(payload.get("data"), dict):  # interaction callback
        payload = payload["data"]
    text = payload.get("content") or ""
    if kw.get("files") or kw.get("form"):
        text += " [attachment]"
    if payload.get("components"):
        text += " [buttons]"
    return " ".join(text.split())[:500]


def _log_webhooks() -> None:
    """Interaction responses/followups and webhook posts use discord.py's webhook adapter, not bot.http:
    audit the ones that create a message (logging only; they answer the owner's own clicks/commands)."""
    from discord.webhook import async_ as wh

    cls = wh.AsyncWebhookAdapter
    if getattr(cls, "_aetheris_logged", False):
        return
    orig = cls.request

    async def request(self, route, session, **kw):
        try:
            p = kw.get("payload") or {}
            creates = (route.method == "POST" and route.path.startswith("/webhooks/")) or \
                (route.path.endswith("/callback") and p.get("type") == 4)
            if creates:
                db.audit("discord", "discord_out",
                         f"src={outgoing.current()} dest=interaction :: {message_text(kw)}"[:1500])
        except Exception:
            log.debug("webhook audit failed", exc_info=True)
        return await orig(self, route, session, **kw)

    cls.request = request
    cls._aetheris_logged = True


def is_readonly_guild(guild) -> bool:
    return guild is not None and guild.id not in allowed_guilds()
