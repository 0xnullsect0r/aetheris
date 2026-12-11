"""Hard outbound guard. The bot may only *act* (send, react, type, edit, delete, respond to an interaction,
anything that is not a GET) in its own guild (DISCORD_GUILD_ID) and in DMs. Every other guild is read-only.
It is enforced at the HTTP layer of discord.py, so no code path can post elsewhere by accident, and inbound
interactions from other guilds are dropped before anything answers them."""
import logging

from . import config, db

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


def is_readonly_guild(guild) -> bool:
    return guild is not None and guild.id not in allowed_guilds()
