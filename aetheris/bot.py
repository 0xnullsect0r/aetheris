"""Discord front end: the owner DM talks to the brain; project threads talk to workers; questions get buttons;
delivery is routed by the availability engine; voice via a voice channel and voice messages."""
import asyncio
import difflib
import json
import logging
import os
import re
import shlex
import tempfile
import time
from pathlib import Path

import discord
from discord import app_commands

from . import api, app_hub, app_stream, availability as av, config, db, failover, host, hygiene, jobs, llm, outgoing, prompts, relay, threads, voice
from .community import CommunityWatcher
from .guard import SendBlocked, install_guard, is_readonly_guild
from . import voice_listen  # noqa: F401  (patches discord.py voice for DAVE receive)
from .brain import brain
from .threads import open_thread, thread_is_open
from .workers import Sink, Worker, manager

log = logging.getLogger("aetheris.bot")
OWNER, NAME = config.OWNER, config.NAME
CATEGORY = config.get("discord.category") or NAME
_CH = config.get("discord.channels") or {}
# internal key -> (channel name from config, topic)
# The owner DM is the only main chat surface: there is no general text channel (a legacy #inbox is deleted).
TEXT_CHANNELS = {"projects": (_CH.get("projects") or "projects", "One thread per project/worker."),
                 "audit": (_CH.get("audit") or "audit", f"What {NAME} did, for the record.")}
LEGACY_CHANNELS = ("inbox",)  # kv 'channels' keys of channels older versions created; deleted on startup
DM_DEDUPE_SECONDS = float(config.get("discord.dm_dedupe_seconds") or 0)  # drop a near-identical DM sent this soon
EVENT_BATCH_SECONDS = 3.0  # worker events arriving this close together become one main-context turn
OWNER_THREAD_CHECK_S = 1800  # how often the owner's membership of a live project thread is re-checked
DM_RETRIES = (0, 2, 5)  # seconds to wait before each attempt to send to the owner DM (never falls back to a channel)
VOICE_CHANNEL = config.render(config.get("discord.voice_channel") or f"{NAME} Voice")
WAKE = re.escape(config.get("assistant.wake_word") or NAME)
ADDRESSED = re.compile(rf"^\s*{WAKE}\b", re.IGNORECASE)
_SHORT = re.compile(rf"^\s*{re.escape((config.get('assistant.wake_word') or NAME)[:1])}[:,]", re.IGNORECASE)


def addressed(text: str) -> bool:
    """'Aetheris, ...' (the wake word) or the 'j:' / 'j,' shorthand: meant for the brain, not the thread's worker."""
    return bool(ADDRESSED.match(text or "") or _SHORT.match(text or ""))
# Bridged channels (discord.bridged_channels: ids owned by another bridge bot, or any channel whose topic starts
# with "[bridge]"). The brain answers there only when a message starts with the wake word.
INTERIM_AFTER = 20      # project threads only: seconds of silence before Aetheris says it is still working
INTERIM_REPEAT = 90     # then at most this often while the silence lasts
# discord.quiet_dm: in the DM the ONLY working indicator is Discord's typing indicator. No ack text,
# no emoji, no 'still working' / 'compacting' status lines, no reactions. Threads keep their indicators.
RECOVER_MAX_AGE = 3 * 3600  # on startup, answer the owner's dropped/unanswered messages up to this old
RECOVER_MAX_TRIES = 1       # a cut-off message is re-run at most this many times (restart loops never multiply it)
RESTART_IDLE_SECONDS = 3    # self-restart only after this long with no turn/message/compaction in flight
RESTART_MAX_WAIT = 6 * 3600


def _systemd_restart(reason: str) -> None:
    """Queue a restart of our own unit (--no-block: systemd stops us after this returns)."""
    import subprocess
    unit = config.get("deploy.unit") or "aetheris"
    subprocess.Popen(["systemctl", "--user", "--no-block", "restart", unit], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


RESTART_CMD = _systemd_restart
UNDELIVERED_RELAY_S = 30 * 60   # a queued worker event is relayed without the brain after this long
UNDELIVERED_TRIES = 3           # ...or after this many failed re-reports
BUDGET_NOTICE_RX = re.compile(r"^My (?:API budget is spent|Claude subscription couldn.t take this turn)")


def reply_only() -> bool:
    """discord.mode: reply_only = the app is the main channel: Discord is a reply-only backup (DM answers to the
    owner's own DM messages), no proactive DM, no project threads, no Aetheris channels."""
    return (config.get("discord.mode") or "full") == "reply_only"


class AppSent:
    """A delivery that went to the app (reply_only mode): what deliver() returns instead of Discord messages."""
    def __init__(self, ev):
        self.id = None
        self.app_event = ev

    def __bool__(self):
        return True

# a worker note that reports a milestone or a finished piece of work (always reaches the main conversation)
MILESTONE_RX = re.compile(r"\b(?:milestone|released?|shipped|published|live (?:on|at)|deployed|launched|"
                          r"done|DONE|finished|completed?|ready (?:for|on|to)|v\d+\.\d+(?:\.\d+)?)\b", re.I)
WORKER_TYPING_CAP = 120  # typing in a worker thread until it answers (tool lines show progress after)
TYPING_CAP = 45         # the typing indicator never stays on longer than this per stretch
TYPING_EVERY = float(config.get("discord.typing_every") or 8)  # DM: re-trigger typing this often (Discord
#                                   shows one trigger ~10s, and a message the bot sends clears it at once)
DM_TYPING_CAP = float(config.get("discord.typing_cap_seconds") or 10800)  # safety cap on one keepalive's lifetime
TYPING_TIMEOUT = 6      # one typing trigger never blocks the keepalive longer than this (hung HTTP / 429 sleep)
TYPING_MIN_GAP = 1.0    # pokes (re-trigger right after the bot sent something) are rate-limited to this
IGNORE_CHANNELS = {int(x) for x in (config.get("discord.bridged_channels") or [])}


def still_working_line(activity: str | None) -> str:
    return f"-# ⏳ still working: {' '.join((activity or 'thinking').split())[:180]}"


def redact(text: str) -> str:
    """behaviour.redact_outbound: scrub secret-looking strings from everything posted to Discord."""
    if not config.get("behaviour.redact_outbound") or not text:
        return text
    from .recall import scrub_outbound
    try:
        return scrub_outbound(text)
    except Exception:
        log.exception("outbound redaction failed")
        return text


def chunks(text: str, n: int = 1900) -> list[str]:
    text = redact(text)
    out, cur = [], ""
    for para in text.split("\n"):
        while len(para) > n:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:n])
            para = para[n:]
        if len(cur) + len(para) + 1 > n:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur.strip():
        out.append(cur)
    return out or ["…"]



# Routine notices (thread starts, restarts/resumes/stops, tool lines, audit posts) are silent: no mentions and
# Discord's SUPPRESS_NOTIFICATIONS flag (send(silent=True)). Only approvals, blockers, questions and review
# requests may ping the owner.
QUIET = {"allowed_mentions": discord.AllowedMentions.none()}


def thread_start_text(role: str, wid: str, project: str, cwd: str) -> str:
    return (f"{role} **{wid}** for **{project}** in `{cwd}`. "
            f"Talk to it here; start a message with “{NAME},” to talk to me instead.")


async def _read_image(src: str) -> bytes:
    """Image bytes from a local path (~ expanded) or an http(s) URL."""
    if src.startswith(("http://", "https://")):
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.get(src, timeout=aiohttp.ClientTimeout(total=30)) as r:
                r.raise_for_status()
                return await r.read()
    return Path(src).expanduser().read_bytes()

def resolve_choice(text: str, options: list[str]) -> str:
    """A reply to a worker question: a bare option number ("2", "#2", "2.") picks that option; anything else is
    the answer verbatim."""
    m = re.fullmatch(r"\s*#?(\d{1,2})\s*[.)]?\s*", text or "")
    if m and options and 1 <= int(m.group(1)) <= len(options):
        return options[int(m.group(1)) - 1]
    return (text or "").strip()


def question_text(who: str, question: str, options: list[str], link: str | None = None,
                  reminder: bool = False) -> str:
    """The owner-facing text of a worker question: the FULL question, numbered options, how to answer, and the
    thread link only when there is a live thread."""
    head = f"⏰ **Still waiting on you — {who} asks:**" if reminder else f"❓ **{who} asks:**"
    lines = [head, (question or "").strip()]
    if options:
        lines.append("")
        lines += [f"**{i}.** {o}" for i, o in enumerate(options, 1)]
        how = "Tap a button, or reply to this message with the option number (e.g. `1`) or your own answer."
    else:
        how = "Reply to this message with your answer."
    lines.append(f"-# {how}" + (f" Thread: {link}" if link else ""))
    return "\n".join(lines)


class QuestionView(discord.ui.View):
    def __init__(self, qid: str, options: list[str]):
        super().__init__(timeout=None)
        for i, opt in enumerate(options[:4]):
            b = discord.ui.Button(label=opt[:80], style=discord.ButtonStyle.primary if i == 0 else discord.ButtonStyle.secondary,
                                  custom_id=f"q:{qid}:{i}")
            b.callback = self._make_cb(qid, opt)
            self.add_item(b)

    def _make_cb(self, qid: str, opt: str):
        async def cb(inter: discord.Interaction):
            if inter.user.id != config.DISCORD_OWNER_ID:
                return await inter.response.send_message("Not for you.", ephemeral=True)
            api.answer_question(qid, opt)
            for item in self.children:  # the receipt is the picked button turning green (no extra message)
                item.disabled = True
                if getattr(item, "label", None) == opt[:80]:
                    item.style = discord.ButtonStyle.success
            await inter.response.edit_message(view=self)
        return cb


class BuildView(discord.ui.View):
    def __init__(self, wid: str, plan_path: str):
        super().__init__(timeout=None)
        b = discord.ui.Button(label="Build it", style=discord.ButtonStyle.success, custom_id=f"build:{wid}")
        b.callback = self._cb
        self.wid, self.plan_path = wid, plan_path
        self.add_item(b)

    async def _cb(self, inter: discord.Interaction):
        if inter.user.id != config.DISCORD_OWNER_ID:
            return await inter.response.send_message("Not for you.", ephemeral=True)
        await inter.response.defer()
        planner = manager.get(self.wid)
        if not planner:
            return await inter.followup.send("That planner is gone.")
        await planner.stop()
        task = (f"Build the project according to the approved plan at {self.plan_path}. Work through every "
                f"milestone, test as you go, commit regularly, and use tell_ari at milestones and when done.")
        msg = await inter.client.open_worker("builder", planner.project, planner.cwd, task, planner.thread_id)
        await inter.followup.send(f"-# {msg}")


def shows_indicators(ch) -> bool:
    """👀/✅/❌ reactions, typing and 'working on it' appear only in project/worker threads (where nothing else
    shows a relayed message arrived). With discord.quiet_dm the DM and other channels get none of them."""
    return isinstance(ch, discord.Thread) or not config.get("discord.quiet_dm")


async def keep_typing(ch, every: float | None = None, cap: float | None = None):
    """Typing indicator from now until cancelled (one holder; see TypingKeeper for the shared, ref-counted one)."""
    k = TypingKeeper(ch, every, cap)
    k.hold()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    finally:
        k.release()


class TypingKeeper:
    """Discord's typing indicator for one channel, kept alive while anyone holds it.

    A single trigger lasts ~10s and any message the bot posts clears it client-side, so the keepalive
    re-triggers every `every` seconds measured from the previous trigger's start (not after it returns), and
    immediately when poked after the bot posts a progress line or another message's reply. Holders are
    ref-counted per channel: concurrent messages share one loop, and the indicator stops only when the last
    holder releases (its reply is sent or its turn failed). A failed, slow or rate-limited trigger never ends
    the loop; the loop is restarted on the next hold/poke if it ever dies."""

    def __init__(self, ch, every: float | None = None, cap: float | None = None):
        self.ch = ch
        self.every = every or TYPING_EVERY
        self.cap = cap or DM_TYPING_CAP
        self.holders = 0
        self.triggers = 0
        self.task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    @property
    def active(self) -> bool:
        return bool(self.task and not self.task.done())

    def hold(self):
        self.holders += 1
        self._ensure()

    def release(self):
        self.holders = max(0, self.holders - 1)
        if self.holders == 0:
            if self.task:
                self.task.cancel()
            self.task = None
        else:
            self.poke()  # another turn is still working here; the reply just sent cleared the indicator

    def poke(self):
        """The bot just posted here: re-show typing now instead of waiting for the next tick."""
        if self.holders:
            self._wake.set()
            self._ensure()

    def _ensure(self):
        if self.holders and not self.active:
            self.task = asyncio.create_task(self._run())

    async def _trigger(self) -> float | None:
        """One trigger; returns a retry delay when Discord rate-limited it, else None. Never raises (except cancel)."""
        try:
            await asyncio.wait_for(self.ch.typing(), TYPING_TIMEOUT)
            self.triggers += 1
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            log.debug("typing trigger timed out")
        except Exception as e:
            ra = getattr(e, "retry_after", None)
            if ra is None and getattr(e, "status", None) == 429:
                ra = 1.0
            log.debug("typing trigger failed (%r)", e)
            return float(ra) if ra is not None else None
        return None

    async def _run(self):
        end = time.monotonic() + self.cap
        try:
            while self.holders and time.monotonic() < end:
                try:
                    self._wake.clear()
                    t0 = time.monotonic()
                    retry = await self._trigger()
                    delay = self.every - (time.monotonic() - t0)
                    if retry is not None:
                        delay = max(min(retry, self.every), min(0.5, self.every))
                    if delay > 0:
                        try:
                            await asyncio.wait_for(self._wake.wait(), delay)
                            # poked: re-trigger now, but not faster than TYPING_MIN_GAP (endpoint rate limit)
                            gap = min(TYPING_MIN_GAP, self.every) - (time.monotonic() - t0)
                            if gap > 0:
                                await asyncio.sleep(gap)
                        except asyncio.TimeoutError:
                            pass
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("typing keepalive tick failed; continuing")
                    await asyncio.sleep(min(2.0, self.every))
        except asyncio.CancelledError:
            pass


def dm_parts(text: str) -> list[str]:
    """A DM is plain text only: no footer/divider, no call or join-voice line."""
    return chunks(text) if (text or "").strip() else []


class AetherisBot(discord.Client, Sink):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.ch: dict[str, int] = {}
        self.vc: discord.VoiceClient | None = None
        self._speak_lock = asyncio.Lock()
        self._seen_msgs: dict[int, None] = {}
        self._wacks: dict[str, dict] = {}  # worker id -> owner's messages awaiting its answer + typing task
        self._typers: dict[int, TypingKeeper] = {}  # channel id -> shared typing keepalive (DM)
        self._inflight: dict[int, float] = {}  # owner's message ids being handled now (deploy waits for none)
        self._recovered: set[int] = set()  # message ids re-run after a restart
        self._recover_extra: dict[int, list[str]] = {}  # re-run id -> earlier cut-off messages folded into it
        self._recovery_done = False
        self.vc_idle_since = 0.0
        self._cur_src = None  # StreamSource currently playing (aborted on auto-leave)
        self._bg: asyncio.Task | None = None
        self._api = None
        # Read-only everywhere except the bot's own guild and DMs (hard HTTP-level guard), then the community watcher.
        install_guard(self)
        self.community = CommunityWatcher(self)

    # ---------- lifecycle ----------
    async def setup_hook(self):
        from . import sd_notify
        sd_notify.start()   # WATCHDOG=1 pings from this loop: systemd restarts a starved brain (WatchdogSec)
        brain.bot = self
        manager.sink = self
        failover.apply_saved()
        manager.load()
        asyncio.create_task(manager.reattach_detached())   # detached agents that kept running
        jobs.recover()
        jobs.set_notifier(self.job_finished)
        self._api = await api.start(self)
        self._register_commands()
        guild = discord.Object(id=config.DISCORD_GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        # sync only when the command set changed (Discord rate-limits syncs hard)
        sig = json.dumps(sorted((c.name, c.description, [p.name for p in getattr(c, "parameters", [])])
                                for c in self.tree.get_commands(guild=guild)))
        if db.kv_get("cmd_sig") != sig:
            async def _sync():
                try:
                    await self.tree.sync(guild=guild)
                    db.kv_set("cmd_sig", sig)
                    log.info("slash commands synced")
                except Exception:
                    log.exception("command sync failed")
            asyncio.create_task(_sync())
        for r in db.q("SELECT * FROM questions WHERE status='pending'"):
            self.add_view(QuestionView(r["id"], json.loads(r["options"] or "[]")))
        from . import recall

        async def _warm():
            # one after the other: importing numpy/onnxruntime from two threads at once races (circular import)
            if config.VOICE_ENABLED:
                await voice.warm()
            await asyncio.to_thread(recall.warm)  # long-term memory: model + vector matrix, off the loop
        asyncio.create_task(_warm())

    async def on_ready(self):
        log.info("logged in as %s", self.user)
        await self._ensure_channels()
        if not self._bg:
            self._bg = asyncio.create_task(self._background())
            from . import proactive
            if config.get("proactive.enabled"):
                self._proactive = asyncio.create_task(proactive.loop(self))  # every tick + shortly after startup
            if failover.enabled():
                self._failover = asyncio.create_task(failover.loop(self, manager))
            from . import governor
            self._governor = asyncio.create_task(governor.loop(self, manager))
            from . import watchdog
            self._watchdog = asyncio.create_task(watchdog.loop(self))   # status watchdog (plain code, no model)
            from . import runstate as _rs
            self._review = asyncio.create_task(_rs.review_loop(manager))   # "reviewing" resolves within ~2 min
        if not self._recovery_done:
            self._recovery_done = True
            asyncio.create_task(self.recover_unanswered())
            asyncio.create_task(self.sweep_owner_threads())
        if self._owner_in_voice():
            await self.join_voice()
        await self.audit_post(f"Online. {av.current().line()} · {llm.budget_line()}")
        try:
            await self.community.on_ready()
        except Exception:
            log.exception("community watcher start failed")

    async def on_guild_join(self, guild: discord.Guild):
        await self.community.on_guild_join(guild)

    async def _ensure_channels(self):
        if reply_only():   # no #projects / #audit / voice channel: nothing is created (or recreated)
            self.ch = {}
            return
        g = self.get_guild(config.DISCORD_GUILD_ID)
        if not g:
            log.error("guild %s not found", config.DISCORD_GUILD_ID)
            return
        known = db.kv_get("channels", {}) or {}
        cat = discord.utils.get(g.categories, name=CATEGORY)
        if not cat:
            # the assistant (or its category) was renamed in config: rename the category we created before
            prev = next((c for c in (g.get_channel(int(known.get(k) or 0)) for k in ("projects", "audit", "inbox"))
                         if c is not None), None)
            if prev is not None and getattr(prev, "category", None) is not None:
                cat = prev.category
                await cat.edit(name=CATEGORY, reason="category renamed in config")
                log.info("renamed category to %s", CATEGORY)
            else:
                cat = await g.create_category(CATEGORY)
        for key, (name, topic) in TEXT_CHANNELS.items():
            c = discord.utils.get(g.text_channels, name=name)
            if not c:
                c = await g.create_text_channel(name, category=cat, topic=topic)
            self.ch[key] = c.id
        v = discord.utils.get(g.voice_channels, name=VOICE_CHANNEL)
        if not v:
            prev = g.get_channel(int(known.get("voice") or 0))
            if isinstance(prev, discord.VoiceChannel):
                v = prev
                await v.edit(name=VOICE_CHANNEL, reason="voice channel renamed in config")
                log.info("renamed voice channel to %s", VOICE_CHANNEL)
            else:
                v = await g.create_voice_channel(VOICE_CHANNEL, category=cat)
        self.ch["voice"] = v.id
        await self._drop_legacy_channels(g, known)
        db.kv_set("channels", self.ch)
        try:
            await self.apply_branding(g)
        except Exception:
            log.exception("branding failed")

    async def apply_branding(self, g: discord.Guild | None = None) -> list[str]:
        """Bot username / avatar, server nickname and server icon from config `branding.*` (a file path or an
        https URL). Each is applied once per change (content hash in kv), so restarts don't hit Discord's limits."""
        import hashlib
        b = config.get("branding") or {}
        done: list[str] = []
        g = g or self.get_guild(config.DISCORD_GUILD_ID)
        want_user = (b.get("username") or "").strip()
        if want_user and self.user and self.user.name != want_user:
            try:
                await self.user.edit(username=want_user)
                done.append(f"username {want_user}")
            except discord.HTTPException as e:  # Discord allows ~2 username changes per hour
                log.warning("username change refused: %s", e)
        want_nick = b.get("nickname")
        if want_nick is not None and g and g.me and (g.me.nick or "") != want_nick:
            await g.me.edit(nick=want_nick or None)
            done.append(f"nickname {want_nick or '(none)'}")
        for key in ("avatar", "server_icon"):
            src = (b.get(key) or "").strip()
            if not src or (key == "server_icon" and not g):
                continue
            data = await _read_image(src)
            sig = hashlib.sha256(data).hexdigest()
            if db.kv_get(f"branding_{key}") == sig:
                continue
            if key == "avatar":
                await self.user.edit(avatar=data)
            else:
                await g.edit(icon=data, reason="branding.server_icon")
            db.kv_set(f"branding_{key}", sig)
            done.append(key)
        if done:
            log.info("branding applied: %s", ", ".join(done))
            db.audit(NAME.lower(), "branding", ", ".join(done))
        return done

    async def _drop_legacy_channels(self, g, known: dict):
        """Delete channels older versions created (the #inbox: the DM is the only main chat surface now)."""
        for key in LEGACY_CHANNELS:
            cid = int(known.get(key) or 0)
            if not cid:
                continue
            c = g.get_channel(cid)
            if c is not None and not isinstance(c, discord.Thread):
                try:
                    await c.delete(reason=f"{NAME}: #{key} removed, the DM is the main chat surface")
                    log.info("deleted legacy channel #%s (%s)", getattr(c, "name", key), cid)
                    db.audit(NAME.lower(), "channel_removed", f"#{getattr(c, 'name', key)} {cid}")
                except Exception:
                    log.exception("deleting legacy channel #%s failed", key)
                    continue
            self.ch.pop(key, None)

    def chan(self, name: str):
        return self.get_channel(self.ch.get(name, 0))

    async def owner(self) -> discord.User:
        return self.get_user(config.DISCORD_OWNER_ID) or await self.fetch_user(config.DISCORD_OWNER_ID)

    async def owner_dm(self):
        owner = await self.owner()
        return owner.dm_channel or await owner.create_dm()

    async def dm_send(self, parts: list[str], *, source: str, view=None, silent: bool = False,
                      what: str = "message") -> list:
        """Send parts to the owner DM (view on the last part). Only the main conversation's text may come here:
        `source` must be a main source (outgoing.is_main), else nothing is sent. Retries the unsent parts with a
        fresh DM channel (DM_RETRIES); on final failure logs and audits it. Never falls back to a channel or a
        mention ping. Returns the sent messages."""
        if not outgoing.is_main(source):
            log.error("dm_send refused: %s is not the main conversation", source)
            db.audit("guard", "dm_blocked", f"src={source} :: {' '.join(parts)[:400]}")
            return []
        sent: list = []
        err = None
        for wait in DM_RETRIES:
            if wait:
                await asyncio.sleep(wait)
            try:
                owner = await self.owner()  # User.send opens the DM channel when needed
                while len(sent) < len(parts):
                    i = len(sent)
                    kw = {"silent": True, **QUIET} if silent else {}
                    if view is not None and i == len(parts) - 1:
                        kw["view"] = view
                    with outgoing.source(source):
                        sent.append(await owner.send(parts[i], **kw))
                if getattr(owner, "dm_channel", None):
                    self.typing_poke(owner.dm_channel)  # a turn may be working in the DM right now
                try:
                    from . import proactive
                    proactive.done_notices_seen(" ".join(parts))   # the owner was told about these completions
                except Exception:
                    log.debug("done-notice bookkeeping failed", exc_info=True)
                return sent
            except SendBlocked as e:
                err = e
                break
            except Exception as e:
                err = e
                log.warning("DM %s failed (%d/%d sent): %s", what, len(sent), len(parts), e)
        log.error("DM %s undeliverable after %d attempts: %s", what, len(DM_RETRIES), err)
        db.audit(NAME.lower(), "dm_failed", f"{what}: {err!r} :: {' '.join(parts)[:400]}")
        try:
            await self.audit_post(f"⚠️ DM {what} failed after {len(DM_RETRIES)} attempts: {str(err)[:200]}")
        except Exception:
            pass
        return sent

    def _dm_duplicate(self, text: str) -> bool:
        """Safety net: True if (nearly) the same text went to the DM within DM_DEDUPE_SECONDS. Records it if not."""
        norm = " ".join(re.sub(r"<t:\d+(?::\w)?>", "", text).lower().split())
        now = time.time()
        recent = [(t, n) for t, n in self.__dict__.get("_recent_dms", []) if now - t < DM_DEDUPE_SECONDS]
        dup = DM_DEDUPE_SECONDS > 0 and any(
            n == norm or difflib.SequenceMatcher(None, n, norm).ratio() >= 0.9 for _, n in recent)
        if not dup:
            recent.append((now, norm))
        self._recent_dms = recent
        return dup

    def _dm_forget(self, text: str) -> None:
        """A send that failed must not block its own retry: drop it from the dedupe window."""
        norm = " ".join(re.sub(r"<t:\d+(?::\w)?>", "", text).lower().split())
        self._recent_dms = [(t, n) for t, n in self.__dict__.get("_recent_dms", []) if n != norm]

    async def audit_post(self, text: str):
        c = self.chan("audit")
        if c:
            for part in chunks(text):
                await c.send(part, silent=True, **QUIET)

    async def fetch_thread(self, tid: int):
        """-> (thread or None, gone). gone=True only when Discord says it does not exist (404); a transient
        failure returns (None, False) and must never lead to creating a replacement thread. Archived threads are
        unarchived (the canonical thread is reused, never duplicated)."""
        if reply_only():
            return None, False
        t = self.get_channel(tid)
        if t is None:
            try:
                t = await self.fetch_channel(tid)
            except discord.NotFound:
                return None, True
            except Exception as e:
                log.warning("fetching thread %s failed (transient, not recreating): %s", tid, e)
                return None, False
        if isinstance(t, discord.Thread) and t.archived:
            try:
                await t.edit(archived=False)
            except Exception:
                pass
        return t, False

    async def get_thread(self, tid: int):
        if reply_only():   # no Discord threads: every post that would go to one is skipped (the app shows it)
            return None
        t = self.get_channel(tid)
        if t is None:
            try:
                t = await self.fetch_channel(tid)
            except Exception:
                return None
        if isinstance(t, discord.Thread) and t.archived:
            try:
                await t.edit(archived=False)
            except Exception:
                pass
        return t

    def shows_typing(self, ch) -> bool:
        """The DM shows only the typing indicator (no reactions, no 'working on it'), from receipt until the
        reply is fully sent. Threads have their own typing in run_turn / _worker_pending."""
        return isinstance(ch, discord.DMChannel)

    # ---------- typing keepalive (DM) ----------
    def typing_hold(self, ch) -> TypingKeeper:
        typers = self.__dict__.setdefault("_typers", {})
        k = typers.get(ch.id)
        if k is None or not k.holders:
            k = typers[ch.id] = TypingKeeper(ch)
        k.hold()
        return k

    def typing_release(self, ch):
        k = self.__dict__.get("_typers", {}).get(getattr(ch, "id", None))
        if k:
            k.release()
            if not k.holders:
                self._typers.pop(ch.id, None)

    def typing_poke(self, ch):
        k = self.__dict__.get("_typers", {}).get(getattr(ch, "id", None))
        if k:
            k.poke()

    # ---------- inbound ----------
    def log_message(self, msg: discord.Message) -> None:
        """Store every message that is not the owner's and not our own (the owner's are in the conversation
        history; ours in the audit log), so recall can answer 'what did X say'. Never raises."""
        try:
            if (self.user and msg.author.id == self.user.id) or msg.author.id == config.DISCORD_OWNER_ID:
                return
            ch = msg.channel
            db.ex("INSERT OR IGNORE INTO messages(id,ts,guild,channel_id,channel,author_id,author,bot,content,attachments) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", msg.id, msg.created_at.timestamp(),
                  getattr(msg.guild, "name", None), getattr(ch, "id", None),
                  getattr(ch, "name", None) or ("DM" if msg.guild is None else None), msg.author.id,
                  str(getattr(msg.author, "display_name", None) or msg.author), int(bool(msg.author.bot)),
                  msg.content or "", ", ".join(a.filename for a in getattr(msg, "attachments", []) or []) or None)
        except Exception:
            log.debug("message log failed", exc_info=True)

    async def on_message(self, msg: discord.Message):
        self.log_message(msg)
        if is_readonly_guild(msg.guild):
            # the watched community (or any other foreign guild): silently observe, never respond.
            if self.community.is_watched(msg.guild):
                self.community.observe(msg)
            return
        if msg.author.bot or msg.author.id != config.DISCORD_OWNER_ID:
            return
        if msg.id in self._seen_msgs:  # gateway resume/replay can redeliver; never answer twice
            log.warning("duplicate message event %s ignored", msg.id)
            return
        self._seen_msgs[msg.id] = None
        while len(self._seen_msgs) > 2000:
            self._seen_msgs.pop(next(iter(self._seen_msgs)))
        bridged = msg.channel.id in IGNORE_CHANNELS or (getattr(msg.channel, "topic", None) or "").startswith("[bridge]")
        if bridged and not ADDRESSED.match(msg.content or ""):
            return  # the bridge that owns this channel handles it
        show = shows_indicators(msg.channel)
        # receipt first: 👀 / typing go out before anything that could wait on the disk (DB writes)
        typer = self.typing_hold(msg.channel) if not show and self.shows_typing(msg.channel) else None
        if show:
            await self._ack(msg, "👀")
        self._track(msg)
        # DM: typing from receipt until the reply is fully sent. Independent of the reaction path
        # (which never runs there), and stopped only here, after the handler has sent everything.
        # Shared per channel (concurrent messages don't stop each other's), poked after every progress line.
        try:
            done = await self._handle_owner_message(msg)
        except Exception:
            log.exception("handling message %s failed", msg.id)
            if show:
                await self._ack(msg, "❌", "👀")
            return
        finally:
            if typer:
                self.typing_release(msg.channel)
            self._untrack(msg)
        if done:
            self._mark_answered(msg.id)
        if done and show:
            await self._ack(msg, "✅", "👀")

    # ---------- in-flight tracking + restart recovery ----------
    def _track(self, msg):
        self._inflight[msg.id] = time.time()
        pend = db.kv_get("inflight_msgs", {}) or {}
        pend[str(msg.id)] = {"ch": msg.channel.id, "ts": time.time()}
        db.kv_set("inflight_msgs", pend)

    def _untrack(self, msg):
        self._inflight.pop(msg.id, None)
        pend = db.kv_get("inflight_msgs", {}) or {}
        if pend.pop(str(msg.id), None) is not None:
            db.kv_set("inflight_msgs", pend)

    def busy(self) -> dict:
        """What would be dropped by a restart right now (the deploy script waits until this is empty)."""
        return {"messages": len(self._inflight) + len(self.__dict__.get("_app_tasks", ())),  # + app turns
                "turns": {k: round(time.time() - t) for k, t in brain.inflight.items()},
                "compacting": [k for k, t in brain._compacting.items() if not t.done()],
                "workers": [w.id for w in manager.workers.values() if w.busy],   # worker turns in flight
                "restart_pending": bool(getattr(self, "_restart_task", None) and not self._restart_task.done())}

    def is_idle(self, workers_too: bool = False, exclude=()) -> bool:
        """No brain turn, owner message or compaction in flight (and, with workers_too, no worker turn except the
        excluded ones: a restart cuts a worker's turn off too, its output during the restart is lost)."""
        b = self.busy()
        return not (b["messages"] or b["turns"] or b["compacting"]
                    or (workers_too and [w for w in b["workers"] if w not in set(exclude)]))

    @staticmethod
    def deploying_workers(source: str = "", ids=()) -> set[str]:
        """Busy workers that are running the deploy themselves: by id, or working in the deployed source checkout.
        They can't finish their turn while they wait for the restart, so a restart must never wait for them."""
        def norm(p: str) -> str:
            return (p or "").strip().rstrip("/")
        src = norm(source)
        out = {i for i in ids if i}
        if not src:
            return out
        for w in manager.workers.values():
            c = norm(getattr(w, "cwd", ""))
            if src and c and (c == src or (c.startswith("~/") and src.endswith(c[1:]))
                              or (src.startswith("~/") and c.endswith(src[1:]))):
                out.add(w.id)
        return out

    def request_restart(self, reason: str, max_wait: float = RESTART_MAX_WAIT, source: str = "",
                        exclude_workers=()) -> dict:
        """Restart this service once nothing is in flight. The idle check and the restart request happen in the
        same event-loop step (no await between them), so no owner message or brain turn can start in between:
        a deploy can never cut a turn off. Idempotent: a second request joins the pending one."""
        t = getattr(self, "_restart_task", None)
        if t and not t.done():
            return {"scheduled": True, "already": True}
        self._restart_info = {"since": time.time(), "source": source, "exclude": list(exclude_workers or ())}
        self._restart_task = asyncio.create_task(self._restart_when_idle(reason, max_wait, source, exclude_workers))
        return {"scheduled": True, "already": False}

    def restart_wait(self) -> dict:
        """For /busy: which worker turns hold a pending restart, and until when at most."""
        info = getattr(self, "_restart_info", None)
        t = getattr(self, "_restart_task", None)
        if not info or not t or t.done():
            return {}
        cap = info["since"] + float(config.get("deploy.wait_for_workers_minutes") or 0) * 60
        skip = self.deploying_workers(info["source"], info["exclude"])
        holding = [w for w in self.busy()["workers"] if w not in skip] if time.time() < cap else []
        return {"restart_waits_for_workers": holding, "restart_ignores_workers": sorted(skip),
                "restart_worker_wait_ends": round(cap)}

    async def _restart_when_idle(self, reason: str, max_wait: float, source: str = "", exclude_workers=()):
        start, idle_since = time.time(), None
        # worker turns may hold the restart for at most HALF of this request's window: a request whose max_wait
        # was <= the worker cap never got a chance to restart at all (live: 'never idle for 3s in 1800s')
        worker_cap = min(float(config.get("deploy.wait_for_workers_minutes") or 0) * 60, max_wait / 2)
        db.audit("aetheris", "restart_requested", reason[:300])
        while True:
            # worker turns are waited for up to deploy.wait_for_workers_minutes; after that only the brain's own
            # turns block the restart (the workers are resumed afterwards by the proactive loop)
            # the worker running this deploy (by id, or in the deployed checkout) is never waited for: its turn
            # can't end while it waits for this restart (it held every self-deploy for the whole worker cap)
            if self.is_idle(workers_too=time.time() - start < worker_cap,
                            exclude=self.deploying_workers(source, exclude_workers)):
                idle_since = idle_since or time.time()
                if time.time() - idle_since >= RESTART_IDLE_SECONDS:
                    # still idle at this instant, and nothing below yields to the loop before systemd stops us
                    log.warning("restart (idle %.0fs): %s", time.time() - idle_since, reason)
                    db.audit("aetheris", "restart_now", f"waited {time.time() - start:.0f}s: {reason[:200]}")
                    RESTART_CMD(reason)
                    return
            else:
                idle_since = None
            if time.time() - start > max_wait:
                db.audit("aetheris", "restart_gave_up", f"never idle for {RESTART_IDLE_SECONDS}s in {max_wait:.0f}s")
                log.warning("restart request expired: never idle (%s)", reason)
                return
            await asyncio.sleep(1)

    @staticmethod
    def _mark_answered(mid: int) -> None:
        """Persist that a message was handled, so no restart re-runs it (in-memory _seen_msgs dies with us)."""
        done = db.kv_get("answered_msgs", []) or []
        if mid not in done:
            done.append(mid)
            db.kv_set("answered_msgs", done[-500:])

    def recovery_plan(self, pend: dict, latest: list[tuple[int, int, str]], now: float | None = None
                      ) -> list[tuple[int, int, list[int]]]:
        """Pure: which cut-off messages to re-run. pend: kv inflight_msgs; latest: [(msg_id, channel_id, kind)]
        newest owner messages seen in channels. -> [(msg_id_to_run, channel_id, [older ids folded into it])].
        Skips anything already answered or already re-run RECOVER_MAX_TRIES times (persisted, so a restart loop
        can't answer the same message again and again), and coalesces several cut-off messages in one channel
        into one re-run of the newest (one answer, not a burst)."""
        now = now or time.time()
        answered = set(db.kv_get("answered_msgs", []) or [])
        tries = db.kv_get("recover_tries", {}) or {}
        cands: dict[int, int] = {}
        for mid, d in pend.items():
            if now - d.get("ts", 0) < RECOVER_MAX_AGE:
                cands[int(mid)] = d["ch"]
        for mid, cid, _ in latest:
            cands.setdefault(mid, cid)
        by_ch: dict[int, list[int]] = {}
        for mid, cid in sorted(cands.items()):
            if mid in answered or mid in self._seen_msgs or tries.get(str(mid), 0) >= RECOVER_MAX_TRIES:
                continue
            by_ch.setdefault(cid, []).append(mid)
        return [(ids[-1], cid, ids[:-1]) for cid, ids in by_ch.items()]

    async def recover_unanswered(self):
        """After a restart: re-run the owner's messages whose handling was cut off (recorded in kv), and answer the
        DM if its newest message is the owner's (they wrote and got no reply). Deduped and coalesced: see
        recovery_plan."""
        pend = db.kv_get("inflight_msgs", {}) or {}
        db.kv_set("inflight_msgs", {})
        latest = []
        try:
            ch = (await self.owner()).dm_channel or await (await self.owner()).create_dm()
            last = [m async for m in ch.history(limit=1)]
            if last and last[0].author.id == config.DISCORD_OWNER_ID and \
                    time.time() - last[0].created_at.timestamp() < RECOVER_MAX_AGE:
                latest.append((last[0].id, ch.id, "dm"))
        except Exception:
            log.exception("recovery: cannot read the owner DM")
        tries = db.kv_get("recover_tries", {}) or {}
        for mid, cid, older in self.recovery_plan(pend, latest):
            try:
                ch = self.get_channel(cid) or await self.fetch_channel(cid)
                msg = await ch.fetch_message(mid)
                folded = []
                for o in older:
                    try:
                        folded.append((await ch.fetch_message(o)).content or "")
                    except Exception:
                        pass
            except Exception:
                log.warning("recovery: message %s in %s not found", mid, cid)
                continue
            for o in [mid, *older]:
                tries[str(o)] = tries.get(str(o), 0) + 1
                if o != mid:
                    self._seen_msgs[o] = None
                    self._mark_answered(o)        # folded into the newest one's re-run
            db.kv_set("recover_tries", dict(list(tries.items())[-500:]))
            log.warning("recovering unanswered message %s (+%d folded) from the owner in %s", mid, len(older), cid)
            db.audit("aetheris", "recover_msg", f"{mid} (+{older}) in {cid}: {(msg.content or '')[:200]}")
            self._recovered.add(mid)
            if folded:
                self._recover_extra[mid] = folded
            await self.on_message(msg)            # one at a time: never parallel answers to a burst

    async def _ack(self, msg: discord.Message, add: str | None = None, remove: str | None = None):
        """Receipt/status reactions on the owner's message (👀 got it, ✅ answered, ❌ failed). Never in read-only
        guilds; never let a reaction failure break handling."""
        if is_readonly_guild(getattr(msg, "guild", None)):
            return
        try:
            if remove and self.user:
                await msg.remove_reaction(remove, self.user)
            if add:
                await msg.add_reaction(add)
        except Exception:
            log.debug("ack reaction failed", exc_info=True)

    async def _handle_owner_message(self, msg: discord.Message) -> bool:
        """Returns True when the reply has been sent (✅ now); False when the answer comes later (worker)."""
        text = msg.content or ""
        if self.user:
            text = text.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "").strip()
        spoke = False
        audio = [a for a in msg.attachments if (a.content_type or "").startswith("audio") or a.filename.endswith((".ogg", ".mp3", ".m4a", ".wav"))]
        if audio and config.VOICE_ENABLED:
            spoke = True
            path = tempfile.mktemp(suffix=Path(audio[0].filename).suffix or ".ogg", dir=str(config.WORK))
            await audio[0].save(path)
            heard = await voice.stt(path)
            os.unlink(path)
            text = (text + " " + heard).strip()
            with outgoing.source("main:heard" if isinstance(msg.channel, discord.DMChannel) else "heard"):
                await msg.reply(f"-# 🎙️ {heard or '(nothing heard)'}", mention_author=False)
        if not text:
            return True
        src = "voice" if spoke else "discord"   # how the owner's words are labelled in the app
        ch = msg.channel
        if isinstance(ch, discord.Thread):
            open_thread(ch.id)
            pk = self.project_of_thread(ch.id)
            if pk and ((db.kv_get("project_state", {}) or {}).get(pk) or {}).get("state") == "paused":
                # a paused thread is not an empty shell: the owner's message brings the worker back
                from . import hold
                with app_hub.origin(src), hold.owner_override():
                    await self.resume_project(pk, text, thread=ch)
                await self._ack(msg, "📨")
                rw = manager.by_thread(ch.id)
                if rw:
                    self._worker_pending(rw, msg)
                return False
            w = manager.by_thread(ch.id)
            if w and not addressed(text):
                pend = db.q("SELECT id FROM questions WHERE worker_id=? AND status='pending' AND "
                            "COALESCE(by_guest,0)=0 ORDER BY created", w.id)   # guest approvals: the app only
                if pend:
                    q = db.one("SELECT options FROM questions WHERE id=?", pend[-1]["id"])
                    app_hub.emit(app_hub.project_thread(w.project), "message",
                                 {"role": "user", "text": text, "source": src})
                    api.answer_question(pend[-1]["id"], resolve_choice(text, json.loads(q["options"] or "[]")))
                    return True
                from .workers import is_archived
                if is_archived(w.project):   # the owner wrote to the archived project's agent: restoring it
                    from . import proactive
                    proactive.mark_project(w.project, "active", "restored: the owner wrote in its thread", by="owner")
                from . import hold
                with app_hub.origin(src), hold.owner_override():
                    await w.send(text)
                await self._ack(msg, "📨")  # delivered to the worker; 👀 -> ✅ when it answers
                self._worker_pending(w, msg)
                return False
            key, where = f"thread:{ch.id}", f"Discord thread #{ch.name}" + (f" (worker {w.id})" if w else "")
        elif isinstance(ch, discord.DMChannel) and await self.answer_from_dm(msg, text):
            return True
        elif isinstance(ch, discord.DMChannel):
            key, where = "main", "Discord DM"
        else:
            key, where = f"chan:{ch.id}", f"#{ch.name}"
        if spoke:
            where += f" ({OWNER} sent a voice message; your reply will be spoken)"
        if msg.id in self._recovered:
            where += (" (re-delivered: a restart cut off this message before you answered it; answer it "
                      "now, once, and briefly say it was delayed by a restart)")
            extra = self._recover_extra.pop(msg.id, None)
            if extra:
                text = ("[earlier messages cut off by the same restart, answer them together with this one:]\n"
                        + "\n".join(f"- {t}" for t in extra) + "\n[latest:]\n" + text)
        with app_hub.origin(src):
            reply = await self.run_turn(ch, key, text, where, indicators=shows_indicators(ch),
                                        quiet=self.shows_typing(ch))
        if reply:
            await self.send_reply(ch, reply, speak=spoke, source=key)
        if brain.failed.get(key) and shows_indicators(ch):
            raise RuntimeError("brain turn failed")  # -> ❌ (the error text was already posted)
        return True

    # ---------- worker-bound acks: 👀 + typing until the worker answers, then ✅ (❌ if it dies) ----------
    def _worker_pending(self, w: Worker, msg: discord.Message):
        self._mark_answered(msg.id)  # delivered to the worker = handled; a restart must not re-run it
        ent = self._wacks.setdefault(w.id, {"msgs": [], "typing": None})
        ent["msgs"].append(msg)
        if not ent["typing"] or ent["typing"].done():
            async def typing():
                try:
                    async with msg.channel.typing():
                        await asyncio.sleep(WORKER_TYPING_CAP)
                except (asyncio.CancelledError, Exception):
                    pass
            ent["typing"] = asyncio.create_task(typing())

    async def _worker_answered(self, w: Worker, ok: bool = True):
        ent = self._wacks.pop(w.id, None)
        if not ent:
            return
        if ent["typing"]:
            ent["typing"].cancel()
        for m in ent["msgs"]:
            await self._ack(m, "✅" if ok else "❌", "👀")

    async def run_turn(self, ch, key: str, text: str, where: str, indicators: bool = False,
                       quiet: bool = False) -> str:
        """One brain turn with the owner watching. The model's own text (what it is doing before a long tool call)
        goes out as soon as it is written. quiet=True (DM): nothing else is posted, no 'still working',
        no compaction notice; the caller keeps the typing indicator alive until the reply is sent.
        Elsewhere: 'still working: <what>' after INTERIM_AFTER s of silence (then every INTERIM_REPEAT s),
        and indicators=True (project threads) also shows a capped typing indicator."""
        said = asyncio.Event()
        last = [time.time()]

        async def send(t: str):
            last[0] = time.time()
            for part in chunks(t):
                with outgoing.source(key):  # this conversation's own text ("main" only for the DM turn)
                    await ch.send(part)
            self.typing_poke(ch)  # posting cleared the typing indicator; the turn is still working

        async def typing():
            try:
                async with ch.typing():
                    await asyncio.wait_for(said.wait(), TYPING_CAP)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                log.debug("typing indicator failed", exc_info=True)

        async def interim():
            gap = INTERIM_AFTER
            while True:
                await asyncio.sleep(max(0.05, last[0] + gap - time.time()))
                if time.time() - last[0] >= gap:
                    said.set()
                    try:
                        await send(still_working_line(brain.activity.get(key)))
                    except Exception:
                        log.debug("still-working line failed", exc_info=True)
                    gap = INTERIM_REPEAT

        async def progress(t: str):
            said.set()
            await send(t)

        bg = []
        if not quiet:
            bg.append(asyncio.create_task(interim()))
            if indicators:
                bg.append(asyncio.create_task(typing()))
        try:
            return await brain.handle(key, text, where, on_progress=progress, on_notice=None if quiet else send,
                                      auto_ack=not quiet)
        finally:
            for t in bg:
                t.cancel()

    async def job_finished(self, r: dict):
        """A background job ended: report where the conversation was (thread), else route by availability."""
        text = jobs.summary(r)
        key = r.get("conv_key") or "main"
        if key.startswith(("thread:", "chan:")):
            c = await self.get_thread(int(key.split(":", 1)[1]))
            if c:
                for part in chunks(text):
                    await c.send(part)
                return  # posted where the owner was talking
        await self.report_to_main(f"background job finished: {text}", "normal" if r["status"] == "done" else "urgent")

    async def send_reply(self, ch, text: str, speak: bool = False, source: str = ""):
        """A conversation's reply in its own channel. `source` = its conversation key ("main" for the DM)."""
        src = source or outgoing.current()
        for part in (dm_parts(text) if self.shows_typing(ch) else chunks(text)):
            with outgoing.source(src):
                await ch.send(part)
        live = self._owner_in_voice() and not getattr(ch, "_aetheris_voice", False)
        if live:
            asyncio.create_task(self.speak(text, posted=time.time()))
        if speak and config.VOICE_ENABLED and not live:  # in the call he hears it live; skip the voice note
            try:
                path = await voice.tts(text, "ogg")
                with outgoing.source(src):
                    await ch.send(file=discord.File(path, filename=f"{NAME.lower()}.ogg"))
                os.unlink(path)
            except Exception:
                log.exception("tts reply failed")

    # ---------- worker sink ----------
    async def worker_text(self, w: Worker, text: str):
        """A worker's plain text. It is never relayed to the DM, and shown in its project thread only once the
        owner opened that thread (wrote there / asked for it / a planner they chat with); otherwise it stays in
        the worker's transcript, where the main conversation can read it."""
        await self._worker_answered(w)
        t = await self.get_thread(w.thread_id) if thread_is_open(w.thread_id) else None
        if t:
            for part in chunks(text):
                await t.send(part, silent=True, **QUIET)   # the owner is a member of every thread: never ping
        if w.kind == "planner" and "PLAN READY:" in text:
            path = text.split("PLAN READY:", 1)[1].strip().split()[0]
            if t:
                await t.send("Plan's ready. Build it?", view=BuildView(w.id, path))
            await self.report_to_main(f"the {w.project} planner ({w.id}) finished the plan ({path}); it waits for "
                                      f"{OWNER}'s go-ahead (the Build it button in the project thread).", "normal")
        if self._owner_in_voice() and w.kind == "planner":
            asyncio.create_task(self.speak(text))

    async def worker_tools(self, w: Worker, lines: list[str]):
        t = await self.get_thread(w.thread_id) if thread_is_open(w.thread_id) else None
        if t:
            shown = lines[:10] + ([f"…and {len(lines) - 10} more"] if len(lines) > 10 else [])
            await t.send("\n".join(f"-# {ln}" for ln in shown), silent=True, **QUIET)

    async def worker_system_note(self, w: Worker, text: str):
        """A system line in the agent's thread (e.g. the catch-up after re-attaching an orphaned worker). Always
        posted, silently: the thread must show that the agent is alive."""
        t = await self.get_thread(w.thread_id) if w.thread_id else None
        if t:
            for part in chunks(text):
                await t.send("-# " + part.replace("\n", "\n-# "), silent=True, **QUIET)

    async def worker_result(self, w: Worker, result: str, cost: float):
        t = await self.get_thread(w.thread_id) if thread_is_open(w.thread_id) else None
        if t:
            await t.send(f"-# ⏸ {w.id} waiting for you · turn {w.turns}", silent=True, **QUIET)
        await self._worker_answered(w)

    async def worker_exit(self, w: Worker, rc: int, err: str):
        t = await self.get_thread(w.thread_id) if thread_is_open(w.thread_id) else None
        await self._worker_answered(w, ok=False)
        note = f"⚠️ worker {w.id} exited ({rc}). Send a message here to resume it."
        if t:
            await t.send(note + (f"\n```{err[-800:]}```" if err.strip() else ""), silent=True, **QUIET)
        await self.audit_post(f"{note} [{w.project}]")

    async def worker_note(self, wid: str, text: str, urgency: str):
        w = manager.get(wid)
        t = await self.get_thread(w.thread_id) if w and thread_is_open(w.thread_id) else None
        if t:
            for part in chunks(f"📣 {text}"):
                await t.send(part)
        # EVERY note reaches the main conversation (it applies the owner's DM rules, e.g. milestone-only while
        # away). Root cause of milestones the owner never heard of: tell_owner defaults to 'low', and low notes
        # were only posted in the thread. Milestone/done wording is at least 'normal'.
        if urgency not in ("normal", "urgent", "critical") and MILESTONE_RX.search(text or ""):
            urgency = "normal"
        who = f"the {threads.title(w.project)} thread's agent" if w else f"worker {wid}"
        kind = "a MILESTONE/completion note" if MILESTONE_RX.search(text or "") else "a status note"
        await self.report_to_main(f"{who} sent {kind}: {relay.sanitize(text)}", urgency)

    async def worker_thread(self, w: Worker | None, recreate: bool = True):
        """The worker's project thread, or None. A thread that was deleted (or can't be fetched) is recreated
        in #projects when possible, so links are never dead; on any failure the caller simply omits the link."""
        if reply_only():   # workers run without Discord threads; their output is in the app
            return None
        if not w:
            return None
        t = await self.get_thread(w.thread_id) if w.thread_id else None
        if t is not None or not recreate:
            return t
        pc = self.chan("projects")
        if not pc:
            return None
        try:
            t = await pc.create_thread(name=threads.title(w.project)[:90],
                                       type=discord.ChannelType.public_thread, auto_archive_duration=10080)
        except Exception:
            log.exception("recreating the %s thread failed", w.project)
            return None
        if w.thread_id:
            if thread_is_open(w.thread_id):
                open_thread(t.id)
            threads.forget_thread(w.thread_id)
        threads.set_thread(w.project, t.id)
        await self.ensure_owner_in_thread(t)
        w.thread_id = t.id
        db.ex("UPDATE workers SET thread_id=? WHERE id=?", t.id, w.id)
        db.audit(NAME.lower(), "thread_recreated", f"{w.project}: {t.id} for {w.id}")
        try:
            await t.send(f"-# Thread recreated for **{w.project}** (worker {w.id}); the old one was gone.",
                         silent=True, **QUIET)
        except Exception:
            pass
        return t

    async def _project_thread(self, project: str, label: str):
        """The project's live thread, created silently (no mention) if it has none. -> (thread, created)."""
        if reply_only():
            return None, False
        tid = threads.thread_for(project)
        if tid:
            t, gone = await self.fetch_thread(tid)
            if t is not None or not gone:
                return t, False     # reuse (unarchived) the recorded thread; never create on a transient error
        pc = self.chan("projects")
        if not pc:
            return None, False
        t = await pc.create_thread(name=threads.title(project)[:90], type=discord.ChannelType.public_thread,
                                   auto_archive_duration=10080)
        if tid:
            threads.forget_thread(tid)
        threads.set_thread(project, t.id)
        await self.ensure_owner_in_thread(t)
        db.audit(NAME.lower(), "thread_recreated", f"{project}: {t.id} for {label}")
        try:
            await t.send(f"-# Thread for **{threads.title(project)}** ({label}): every active agent keeps its own "
                         "thread.", silent=True, **QUIET)
        except Exception:
            pass
        return t, True

    PAUSED_SUFFIX = " (paused)"

    @staticmethod
    def project_of_thread(tid: int) -> str | None:
        return threads.project_of_thread(tid)

    @staticmethod
    def save_resume_info(project: str) -> dict:
        """Persist what is needed to bring a paused project back (survives restarts): the newest worker that did
        real work, its cwd, kind, session id and brief."""
        key = threads.canonical(project)
        rows = [r for r in db.q("SELECT * FROM workers ORDER BY created") if threads.canonical(r["project"]) == key]
        if not rows:
            return {}
        best = max([r for r in rows if r["turns"]] or rows, key=lambda r: r["created"] or 0)
        info = {"worker_id": best["id"], "cwd": best["cwd"], "kind": best["kind"], "session_id": best["session_id"],
                "brief": best["task"] or "", "project": best["project"], "ts": time.time(),
                "thread_id": threads.thread_for(key) or best["thread_id"]}
        allp = db.kv_get("paused_projects", {}) or {}
        allp[key] = info
        db.kv_set("paused_projects", allp)
        return info

    async def _paused_marker(self, t, paused: bool) -> None:
        if t is None:
            return
        name = t.name[:-len(self.PAUSED_SUFFIX)] if t.name.endswith(self.PAUSED_SUFFIX) else t.name
        want = (name[:90 - len(self.PAUSED_SUFFIX)] + self.PAUSED_SUFFIX) if paused else name
        try:
            if t.name != want:
                await t.edit(name=want)
            await t.send("-# ⏸️ Paused. Write here to resume it: the worker picks up from where it stopped."
                         if paused else "-# ▶️ Resumed.", silent=True, **QUIET)
        except Exception as e:
            log.warning("paused marker on thread %s failed: %s", getattr(t, "id", "?"), e)

    @staticmethod
    def paused_project_for(project: str, cwd: str) -> str | None:
        """The paused project this start refers to: same project key, or the same repo (cwd) under another name."""
        from .workers import norm_cwd
        ps = db.kv_get("project_state", {}) or {}
        paused = {k for k, v in ps.items() if (v or {}).get("state") == "paused"}
        key = threads.canonical(project)
        if key in paused:
            return key
        c = norm_cwd(cwd)
        for k, info in (db.kv_get("paused_projects", {}) or {}).items():
            if k in paused and info.get("cwd") and norm_cwd(info["cwd"]) == c:
                return k
        return None

    async def pause_project(self, project: str, note: str = "", until: float | None = None) -> str:
        """Paused, first class: the project's workers stop, its thread stays (marked, never archived or deleted),
        resume info is persisted, and the loop leaves it alone until the owner writes in the thread."""
        from . import proactive, runstate
        key = threads.canonical(project)
        if runstate.enabled():
            # the owner's rule (12-27): a project is archived (approved) or has a running agent; nothing pauses.
            # The owner's Stop (hold) is the way to stop everything at once.
            db.audit("aetheris", "pause_refused", key)
            return (f"not paused: {threads.title(key)} keeps a running agent (projects are only running or archived "
                    f"after {config.OWNER}'s approval; use Stop / hold to stop everything)")
        info = self.save_resume_info(key)
        for r in db.q("SELECT id, project FROM workers WHERE status NOT IN ('stopped','gone')"):
            if threads.canonical(r["project"]) == key:
                w = manager.get_or_load(r["id"])
                if w:
                    await w.stop()
        proactive.mark_project(key, "paused", note, until=until)
        t, _ = await self._project_thread(key, "paused project")
        await self._paused_marker(t, True)
        db.audit("aetheris", "project_paused", f"{key}: resume info {info.get('worker_id')} {info.get('cwd')}")
        app_hub.emit(app_hub.project_thread(key), "notice", {"text": "Paused. Write here to resume it.",
                                                             "level": "info"})
        app_hub.threads_changed()
        return f"{threads.title(key)} paused; its thread stays" + (f" ('{t.name}')" if t else "")

    async def resume_project(self, project: str, text: str | None = None, thread=None,
                             images: list[str] | None = None) -> str:
        """Unpause: flip to active, drop the marker, and bring the worker back: the saved worker (same cwd, its
        session resumed) or, if it no longer exists, a fresh builder in the saved cwd with the saved brief.
        text (the owner's message) is delivered as its next instruction; images (app attachment ids) go with it
        to a resumed worker, and are named in text where they can't go (a queued task, a fresh builder's brief)."""
        from . import proactive
        key = threads.canonical(project)
        info = (db.kv_get("paused_projects", {}) or {}).get(key) or self.save_resume_info(key)
        proactive.mark_project(key, "active", "resumed")
        t = thread
        if t is None:   # ALWAYS the saved canonical thread, by id (unarchived), never a lookup by name
            tid = info.get("thread_id") or threads.thread_for(key)
            if tid:
                t, gone = await self.fetch_thread(int(tid))
                if t is not None:
                    threads.set_thread(key, t.id)
            if t is None:
                t = (await self._project_thread(key, "resumed project"))[0]
        await self._paused_marker(t, False)
        msg = text or "(the owner resumed this paused project) Continue where you left off."
        img_note = ""
        if images:
            from . import attachments
            img_note = "\n" + attachments.note([m for m in (attachments.get(a) for a in images) if m],
                                                ", not shown here")
        w = None
        if info.get("cwd"):   # a worker already open in this repo is adopted: never a second one
            open_ = manager.in_repo(info["cwd"], info.get("kind") or "builder")
            if open_:
                w = manager.canonical(info["cwd"], info.get("kind") or "builder") or open_[-1]
        if w is None and info.get("worker_id") and db.one("SELECT 1 FROM workers WHERE id=?", info["worker_id"]):
            # the pause stopped it on purpose: reopen the record so its session is resumed (get_or_load skips
            # stopped workers, which made a resume fall through to a fresh builder)
            db.ex("UPDATE workers SET status='suspended' WHERE id=? AND status IN ('stopped','gone')",
                  info["worker_id"])
            w = manager.get_or_load(info["worker_id"])
        if w is not None:
            if t is not None and w.thread_id != t.id:
                w.thread_id = t.id
            from . import proactive as _pa
            if w.live_state(_pa.recent_sessions()) == "orphaned":
                manager.queue_task(w.id, msg + img_note)   # its process still runs (cut off by a restart): never a 2nd one
                out = f"resumed {threads.title(key)}: its running agent gets the message when its turn ends"
            else:
                if images:
                    await w.send(msg, images=images)
                else:
                    await w.send(msg)
                out = f"resumed {threads.title(key)}: its worker picked up the message (session resumed)"
        elif info.get("cwd"):
            if t is not None:
                threads.set_thread(key, t.id)
            out = await self.open_worker(info.get("kind") or "builder", info.get("project") or key, info["cwd"],
                                         (info.get("brief") or "") + "\n\n(The owner resumed this paused project.) "
                                         + msg + img_note, t.id if t is not None else None)
        else:
            out = f"ERROR: no resume info for {key} (no cwd or worker on record)"
        allp = db.kv_get("paused_projects", {}) or {}
        allp.pop(key, None)
        db.kv_set("paused_projects", allp)
        db.audit("aetheris", "project_resumed", f"{key}: {out[:200]}")
        app_hub.emit(app_hub.project_thread(key), "notice", {"text": "Resumed.", "level": "info"})
        app_hub.threads_changed()
        return out

    async def post_progress(self, w: Worker) -> bool:
        """One silent line in the agent's thread every proactive.progress_minutes while it works, only when it
        did something new since the last note."""
        every = float(config.get("proactive.progress_minutes") or 30) * 60
        last = self.__dict__.setdefault("_progress", {}).get(w.id, (0, -1))
        if time.time() - last[0] < every or getattr(w, "steps", 0) == last[1]:
            return False
        t = await self.get_thread(w.thread_id) if w.thread_id else None
        if t is None:
            return False
        await t.send(f"-# ⏳ working: {w.activity()}", silent=True, **QUIET)
        self._progress[w.id] = (time.time(), getattr(w, "steps", 0))
        return True

    async def verify_threads(self, screenshot: bool = True) -> dict:
        """STANDING RULE: thread state is never claimed from internal records. This reads the LIVE state from
        the Discord API (every active thread in the server plus #projects threads archived in the last day) and,
        if configured (verify.screenshot_cmd), takes a screenshot of the live desktop showing Discord for a
        visual check. -> {threads: [{name, id, archived, agents, paused_label}], duplicates, paused_labels,
        no_agent, screenshot, text}"""
        g = self.get_guild(config.DISCORD_GUILD_ID)
        pc = self.chan("projects")
        found: dict[int, object] = {}
        for t in (await g.active_threads() if g else []):
            found[t.id] = t
        if pc is not None:
            cutoff = discord.utils.utcnow().timestamp() - 86400
            async for t in pc.archived_threads(limit=100):
                if t.archive_timestamp and t.archive_timestamp.timestamp() >= cutoff:
                    found.setdefault(t.id, t)
        rows, by_key = [], {}
        inv = {int(v): k for k, v in (db.kv_get("project_threads", {}) or {}).items() if v}
        for t in found.values():
            agents = [r["id"] for r in db.q("SELECT id FROM workers WHERE thread_id=? AND status NOT IN "
                                            "('stopped','gone')", t.id)]
            key = inv.get(t.id) or threads.canonical(t.name.removesuffix(self.PAUSED_SUFFIX))
            row = {"name": t.name, "id": t.id, "archived": bool(getattr(t, "archived", False)), "agents": agents,
                   "project": key, "paused_label": t.name.endswith(self.PAUSED_SUFFIX)}
            rows.append(row)
            if not row["archived"]:
                by_key.setdefault(key, []).append(row)
        ps = db.kv_get("project_state", {}) or {}
        out = {"threads": sorted(rows, key=lambda r: (r["archived"], r["name"].lower())),
               "duplicates": [f"{k}: " + ", ".join(f"'{r['name']}' {r['id']}" for r in v)
                              for k, v in by_key.items() if len(v) > 1],
               "paused_labels": [f"'{r['name']}' {r['id']}" + ("" if (ps.get(r["project"]) or {}).get("state") ==
                                 "paused" else " (STALE: the project is not paused)")
                                 for r in rows if r["paused_label"] and not r["archived"]],
               "no_agent": [f"'{r['name']}' {r['id']}" for r in rows if not r["archived"] and not r["agents"]
                            and (ps.get(r["project"]) or {}).get("state") not in ("paused", "waiting")],
               "screenshot": ""}
        cmd = config.get("verify.screenshot_cmd") or ""
        if screenshot and cmd:
            rc, o = await host.sh(cmd, 60)
            out["screenshot"] = o.strip().splitlines()[-1] if rc == 0 and o.strip() else f"(screenshot failed: {o[-200:]})"
        lines = [f"LIVE Discord threads (API, {time.strftime('%H:%M')}):"]
        for r in out["threads"]:
            lines.append(f"- {r['name']} ({r['id']}) {'archived' if r['archived'] else 'live'}; agents: "
                         f"{', '.join(r['agents']) or 'none'}")
        lines.append("duplicates: " + ("; ".join(out["duplicates"]) or "none"))
        lines.append("'(paused)' labels: " + ("; ".join(out["paused_labels"]) or "none"))
        lines.append("live threads with no agent: " + ("; ".join(out["no_agent"]) or "none"))
        if out["screenshot"]:
            lines.append(f"screenshot of the live desktop: {out['screenshot']} (look at it before claiming anything "
                         "visual)")
        out["text"] = "\n".join(lines)
        db.audit("aetheris", "verify_threads", out["text"][:900])
        return out

    async def rename_project(self, project: str, title: str) -> str:
        """Rename a project: its title (what its thread is called) and an alias for the new name; the thread is
        renamed now and kept in sync by every tick."""
        key = threads.canonical(project)
        ti = db.kv_get("project_titles", {}) or {}
        ti[key] = title.strip()[:80]
        db.kv_set("project_titles", ti)
        al = db.kv_get("project_aliases", {}) or {}
        al[title.strip().lower()] = key
        db.kv_set("project_aliases", al)
        tid = threads.thread_for(key)
        t = (await self.fetch_thread(tid))[0] if tid else None
        if t is not None:
            paused = ((db.kv_get("project_state", {}) or {}).get(key) or {}).get("state") == "paused"
            await t.edit(name=(ti[key] + (self.PAUSED_SUFFIX if paused else ""))[:90])
        db.audit("aetheris", "project_rename", f"{key} -> {ti[key]}")
        return f"{key} renamed to {ti[key]}" + (f"; thread renamed" if t is not None else "; no thread yet")

    async def ensure_agent_threads(self, sessions: set | None = None) -> dict:
        """STANDING RULE, enforced every proactive tick: every agent that exists and is not archived has a Discord
        thread. Open workers (running / idle / suspended) and the configured external agent sessions
        (proactive.external_agents: [{name, project, tmux}], e.g. a long-lived tmux session) whose thread is
        missing or was deleted get it (re)created silently. Then the server's live thread list, the source of truth
        for the owner, is checked thread by thread: a live agent behind it, waiting on the owner, done (should be
        archived), or no agent. Duplicates are reported. Nothing is deleted or archived here. Every entry is a
        thread NAME (the owner only knows threads, not worker ids, tmux or process names)."""
        out = {"created": [], "with_agent": [], "no_agent": [], "waiting": [], "paused": [], "should_archive": [],
               "duplicates": []}
        if reply_only():   # the thread-per-agent rule is off: agents live in the app
            return out
        if not self.chan("projects"):
            return out
        covered: dict[int, str] = {}
        for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone') ORDER BY created"):
            w = manager.get_or_load(r["id"])
            if w is None:
                continue
            t, gone = (await self.fetch_thread(w.thread_id)) if w.thread_id else (None, True)
            if t is None and not gone:
                continue          # Discord unreachable right now: never create a duplicate because of it
            if t is None:     # missing: join the project's thread, else (re)create it
                try:
                    t, made = await self._project_thread(w.project, f"worker {w.id}")
                except Exception:
                    log.exception("thread for %s failed", w.id)
                    continue
                if t is None:
                    continue
                w.thread_id = t.id
                db.ex("UPDATE workers SET thread_id=? WHERE id=?", t.id, w.id)
                if made:
                    out["created"].append(t.name)
            covered[t.id] = threads.canonical(w.project)
        for ag in config.get("proactive.external_agents") or []:
            name, project, tmux = ag.get("name") or ag.get("project"), ag.get("project"), ag.get("tmux")
            if not project:
                continue
            if tmux:
                rc, _ = await host.sh(f"tmux has-session -t {shlex.quote(tmux)} 2>/dev/null", 20)
                if rc != 0:
                    continue   # the session is gone: nothing active to keep a thread for
            try:
                t, made = await self._project_thread(project, f"{name}" + (f", tmux {tmux}" if tmux else ""))
            except Exception:
                log.exception("thread for external agent %s failed", name)
                continue
            if t is not None:
                covered[t.id] = threads.canonical(project)
                if made:
                    out["created"].append(t.name)
        # thread names follow project names (and the paused label) automatically
        ps_ = db.kv_get("project_state", {}) or {}
        for tid_, key_ in list(covered.items()):
            t_ = (await self.fetch_thread(tid_))[0]
            if t_ is None:
                continue
            want = threads.title(key_) + (self.PAUSED_SUFFIX if (ps_.get(key_) or {}).get("state") == "paused" else "")
            if t_.name != want[:90]:
                try:
                    await t_.edit(name=want[:90])
                    db.audit("aetheris", "thread_renamed", f"{tid_}: '{t_.name}' -> '{want}'")
                except Exception as e:
                    log.warning("renaming thread %s failed: %s", tid_, e)
        # the Discord thread list is the source of truth: every live thread in the server is checked for an agent
        try:
            g = self.get_guild(config.DISCORD_GUILD_ID)
            live = [t for t in (await g.active_threads() if g else []) if not getattr(t, "archived", False)]
        except Exception:
            live = []
        ignore = {int(x) for x in config.get("proactive.thread_audit_ignore") or []}
        mapped = {int(v): k for k, v in (db.kv_get("project_threads", {}) or {}).items() if v}
        ps = db.kv_get("project_state", {}) or {}
        by_proj: dict[str, list] = {}
        for t in live:
            if t.id in ignore or t.parent_id in ignore:
                continue
            key = covered.get(t.id) or mapped.get(t.id) or threads.canonical(t.name)
            by_proj.setdefault(key, []).append(t)
            if t.id in covered:
                out["with_agent"].append(t.name)
                continue
            state = (ps.get(key) or {}).get("state")
            if state == "paused":
                out["paused"].append(t.name)   # kept on purpose, no agent needed until the owner writes
            elif state == "waiting":
                out["waiting"].append(t.name)
            elif state == "done":
                out["should_archive"].append(t.name)
            else:
                out["no_agent"].append(t.name)
        for key, ts in by_proj.items():
            if len(ts) > 1:
                out["duplicates"].append(f"{len(ts)} threads for one project: " + ", ".join(f"'{t.name}'" for t in ts))
        return out

    async def post_question(self, qid: str):
        r = db.one("SELECT * FROM questions WHERE id=?", qid)
        w = manager.get(r["worker_id"])
        opts = json.loads(r["options"] or "[]")
        auto = await brain.try_autoanswer(w.line() if w else r["worker_id"], r["question"], opts)
        t = await self.worker_thread(w) if w and thread_is_open(w.thread_id) else None
        if auto:
            api.answer_question(qid, auto, by="aetheris")
            if t:
                for part in chunks(f"❓ {r['question']}\n-# Answered by {NAME} (triage): **{auto}** (reply here to override)"):
                    await t.send(part)
            return
        if t:
            body = question_text(w.project if w else "worker", r["question"], opts)
            body = body.rsplit("\n", 1)[0] + ("\n-# Pick one, or reply in this thread." if opts
                                              else "\n-# Reply in this thread to answer.")
            parts = chunks(body)
            try:
                for p in parts[:-1]:
                    await t.send(p)
                await t.send(parts[-1])   # no answer buttons: questions are asked in words
            except Exception:
                log.exception("posting question %s to its thread failed", qid)
                t = None
        db.ex("UPDATE questions SET pings=1, last_ping=? WHERE id=?", time.time(), qid)
        await self.deliver_question(qid, link=t.jump_url if t else None)

    async def deliver_question(self, qid: str, link: str | None = None, reminder: bool = False) -> str:
        """Hand a pending worker question to the main conversation as input (report_to_main). The main context
        decides how to ask and writes the one DM; the worker's text never goes to the DM itself. `link` is kept
        for callers; the thread is never linked in the DM. Returns the route used."""
        r = db.one("SELECT * FROM questions WHERE id=?", qid)
        if not r or r["status"] != "pending":
            return "none"
        w = manager.get(r["worker_id"])
        opts = [o for o in (relay.sanitize(x) for x in json.loads(r["options"] or "[]")) if o]
        who = f"the {w.project} worker ({w.id})" if w else f"worker {r['worker_id']}"
        waited = int((time.time() - (r["created"] or time.time())) / 60)
        event = (f"{who} asked {OWNER} (question {qid}"
                 + (f", still unanswered after {waited} min" if reminder else "") + "):\n"
                 + relay.sanitize(r["question"])
                 + (f"\nAnswer choices ({OWNER} gets them as buttons under your message; the worker's pick first): "
                    + "; ".join(opts) if opts else ""))
        return await self.report_to_main(event, r["urgency"] or "normal", qid=qid, options=opts,
                                         queued_already=reminder)

    # ---------- worker events -> the main conversation ----------
    async def report_to_main(self, event: str, urgency: str = "normal", qid: str | None = None,
                             options: list[str] | None = None, queued_already: bool = False,
                             internal: bool = False) -> str:
        """Queue a worker/system event as INPUT to the main conversation. Nothing is pushed to the owner here:
        the main context (the one the owner talks to) reads the batch, checks whatever it wants, and its reply
        is the ONE DM. While the owner is unavailable ('queue'), events wait in the outbox for the main context's
        welcome-back brief. Returns the route."""
        # internal: work for the brain itself (a review it must decide), never held for the owner's availability
        # (live 12-29: 26 reviews went to the welcome-back outbox while the owner slept, so nothing was reviewed)
        route = "dm" if internal else av.route(urgency)
        db.audit(NAME.lower(), f"event:{route}", event[:500])
        if route == "queue":
            if not queued_already:
                db.ex("INSERT INTO outbox(text,urgency,thread_id,created) VALUES(?,?,?,?)",
                      " ".join(event.split())[:1500], urgency, None, time.time())
            return route
        pend = self.__dict__.setdefault("_events", [])
        if qid and any(e["qid"] == qid for e in pend):
            return route  # already waiting for the main context
        pend.append({"text": event, "urgency": urgency, "qid": qid, "options": options or []})
        task = self.__dict__.get("_events_task")
        if task is None or task.done():
            self._events_task = asyncio.create_task(self._flush_events())
        return route

    async def _flush_events(self):
        """One main-context turn per batch of events (EVENT_BATCH_SECONDS gathers near-simultaneous ones)."""
        while self.__dict__.get("_events"):
            await asyncio.sleep(EVENT_BATCH_SECONDS)
            batch, self._events = self._events, []
            batch = [e for e in batch if not e["qid"] or (db.one(
                "SELECT status FROM questions WHERE id=?", e["qid"]) or {"status": ""})["status"] == "pending"]
            if not batch:
                continue
            try:
                await self._main_reports(batch)
            except Exception:
                log.exception("reporting %d event(s) to the main conversation failed", len(batch))

    @staticmethod
    def hold_undelivered(events: list[dict]) -> None:
        """Queue worker events the main context could not report (kv undelivered_events), deduplicated."""
        if not events:
            return
        q = db.kv_get("undelivered_events", []) or []
        have = {e["text"] for e in q}
        for e in events:
            if e["text"] not in have:
                q.append({"text": e["text"], "urgency": e.get("urgency") or "normal", "ts": time.time(), "tries": 0})
        db.kv_set("undelivered_events", q[-200:])

    async def retry_undelivered(self) -> str:
        """Each tick: report queued events to the main context again; when they have waited UNDELIVERED_RELAY_S or
        failed UNDELIVERED_TRIES times (the brain still can't think, e.g. safe mode), relay them to the owner
        without the brain, as plain, clearly labelled agent notes (sanitized), so no milestone is lost."""
        q = db.kv_get("undelivered_events", []) or []
        if not q:
            return ""
        now = time.time()
        stale = [e for e in q if now - e["ts"] >= UNDELIVERED_RELAY_S or e.get("tries", 0) >= UNDELIVERED_TRIES]
        if stale:
            lines = "\n".join(f"• {relay.sanitize(' '.join(e['text'].split()))[:600]}" for e in stale)
            top = max((av.URGENCIES.index(e["urgency"]) for e in stale if e["urgency"] in av.URGENCIES), default=1)
            # raw agent notes are system notices: the activity feed, never the chat
            note = f"Relayed without {NAME}'s brain, which could not run (agents' notes as logged, unedited):\n{lines}"
            sent = hygiene.activity(note, "warn", av.URGENCIES[max(top, 1)], kind="relay")
            if not sent and not app_hub.enabled():   # no app: the audit channel is the activity feed
                await self.audit_post(note)
                sent = True
            if sent:
                db.audit(NAME.lower(), "event_relayed", f"{len(stale)} queued event(s) relayed without the brain")
                q = [e for e in q if e not in stale]
                db.kv_set("undelivered_events", q)
        if not q:
            return f"relayed {len(stale)} queued note(s)"
        for e in q:
            e["tries"] = e.get("tries", 0) + 1
        db.kv_set("undelivered_events", [])
        batch = [{"text": e["text"], "urgency": e["urgency"], "qid": None, "options": []} for e in q]
        await self._main_reports(batch)      # on failure they are queued again (with their tries, via the dedupe)
        left = {e["text"]: e for e in (db.kv_get("undelivered_events", []) or [])}
        for e in q:                          # keep the original time and the try count
            if e["text"] in left:
                left[e["text"]].update(ts=e["ts"], tries=e["tries"])
        db.kv_set("undelivered_events", list(left.values()))
        return f"re-reported {len(q)} queued event(s)" + ("" if not left else f", {len(left)} still queued")

    async def _main_reports(self, batch: list[dict]):
        events = "\n\n".join(f"- {e['text']}" for e in batch)
        reply = (await brain.handle("main", prompts.events_brief(events),
                                    "background: worker events (the owner is not watching this turn)")).strip()
        if brain.failed.get("main"):
            # the main context could not speak: keep the events (questions are retried by remind_questions) and
            # report them again when it can (retry_undelivered); if it stays down, they are relayed as plain notes
            db.audit(NAME.lower(), "event_undelivered", events[:500])
            self.hold_undelivered([e for e in batch if not e["qid"]])
            await self.audit_post(f"⚠️ {len(batch)} worker event(s) not reported yet: the main conversation failed; "
                                  "they are queued")
            return
        self.__dict__["_main_ok_ts"] = time.time()
        qs = [e for e in batch if e["qid"]]
        # a question still pending after the main conversation's turn is genuinely the owner's (it didn't answer
        # it itself): only now does its card appear in the app
        for e in qs:
            api.show_question_card(e["qid"])
        top = max((av.URGENCIES.index(e["urgency"]) for e in batch if e["urgency"] in av.URGENCIES), default=1)
        view = None    # never answer buttons under the DM: the main conversation asks in its own words
        pending = [e for e in qs if (db.one("SELECT status FROM questions WHERE id=?", e["qid"]) or
                                     {"status": ""})["status"] == "pending"]
        sent = await self.deliver_background(reply, av.URGENCIES[top], "worker events", view=view,
                                             question=bool(pending))
        if len(qs) == 1:
            self._remember_question_msgs(qs[0]["qid"], sent or [])

    async def deliver_background(self, text: str, urgency: str = "normal", source: str = "background",
                                 view=None, question: bool = False) -> list:
        """What a background turn (worker events, the proactive loop, the welcome-back brief, a notify from one of
        them) may post to the owner: only a decision/question or a finished result, standalone, one summary per
        window (aetheris.hygiene). Everything else is dropped or held, audited. -> the sent messages."""
        out = hygiene.gate(text, urgency, source, question)
        if not out:
            return []
        sent = await self.deliver(out, urgency, view=view)
        if sent:
            hygiene.sent_now()
        return sent or []

    async def flush_held_summaries(self) -> None:
        """Each tick: summaries held in the last window go out as one bundled message once it has passed."""
        from . import hold
        if av.route("normal") == "queue" or hold.active():
            return
        text = hygiene.take_due()
        if not text:
            return
        sent = await self.deliver(text, "normal")
        if sent:
            hygiene.sent_now()
        else:
            hygiene.restore(text)

    def _remember_question_msgs(self, qid: str, msgs: list):
        m = db.kv_get("question_msgs", {}) or {}
        live = {r["id"] for r in db.q("SELECT id FROM questions WHERE status='pending'")}
        m = {k: v for k, v in m.items() if v in live}
        for x in msgs:
            if getattr(x, "id", None):
                m[str(x.id)] = qid
        db.kv_set("question_msgs", m)

    async def answer_from_dm(self, msg, text: str) -> bool:
        """DM: a reply to a question message answers it (an option number picks that option); a bare
        option number answers the only open question. True when the message was consumed as an answer."""
        m = db.kv_get("question_msgs", {}) or {}
        ref = getattr(getattr(msg, "reference", None), "message_id", None)
        qid = m.get(str(ref)) if ref else None
        if not qid:
            if not re.fullmatch(r"\s*#?\d{1,2}\s*[.)]?\s*", text or ""):
                return False
            open_qs = db.q("SELECT id FROM questions WHERE status='pending' AND id IN (%s)"
                           % ",".join("?" * len(set(m.values()))), *set(m.values())) if m else []
            if len(open_qs) > 1:
                return False  # ambiguous: the main conversation sorts it out (workers list / answer)
            if not open_qs:
                return False
            qid = open_qs[0]["id"]
        r = db.one("SELECT * FROM questions WHERE id=?", qid)
        if not r or r["status"] != "pending":
            return False  # already answered: the main conversation reads it as a normal message
        ans = resolve_choice(text, json.loads(r["options"] or "[]"))
        api.answer_question(qid, ans)
        await self._ack(msg, "✅")  # the receipt is a reaction on the owner's own message, never a message
        return True

    async def remind_questions(self):
        """Re-deliver still-pending questions: urgent/critical every 15 min (up to 4 times), the rest after
        behaviour.question_redeliver_minutes (default 30), up to behaviour.question_redeliver_max times."""
        now = time.time()
        every = 60 * float(config.get("behaviour.question_redeliver_minutes") or 30)
        cap = int(config.get("behaviour.question_redeliver_max") or 3)
        # guest approvals are shown as cards to the owner (groups.py), never handed to the main conversation to answer
        from . import limbo
        for r in db.q("SELECT * FROM questions WHERE status='pending' AND COALESCE(by_guest,0)=0"):
            key = limbo.question_project(r["id"], r["worker_id"])
            if key and limbo.archived(key):
                # its project is archived: nothing of it is asked (it nagged "still unanswered after 129 min")
                limbo.cancel_questions(key, "its project is archived")
                continue
            hot = r["urgency"] in ("urgent", "critical")
            gap, limit = (900, 4) if hot else (every, cap + 1)
            if (r["pings"] or 0) >= limit or (r["last_ping"] or r["created"] or 0) > now - gap:
                continue
            db.ex("UPDATE questions SET pings=COALESCE(pings,0)+1, last_ping=? WHERE id=?", now, r["id"])
            t = await self.worker_thread(manager.get(r["worker_id"]))
            try:
                await self.deliver_question(r["id"], link=t.jump_url if t else None, reminder=True)
            except Exception:
                log.exception("re-delivering question %s failed", r["id"])

    # ---------- workers ----------
    async def open_worker(self, kind: str, project: str, cwd: str, brief: str, thread_id: int | None,
                          from_queue: bool = False, host_name: str | None = None) -> str:
        """Start work in a repo. One canonical worker per repo and kind: if one is actively working there, nothing
        is started (an error names it; for the assistant's own repo the task is queued for it instead); if the
        repo has a suspended/idle canonical worker, it is RESUMED with the task, never duplicated."""
        from . import proactive
        from .workers import is_archived
        if is_archived(project):
            ok_r, why_r = proactive.restore_for_owner(project, f"a new {kind}")
            if not ok_r:
                return (f"ERROR: {threads.title(project)} is archived ({why_r}), so no agent may run in it. Only "
                        f"{OWNER} restores it (their own message asking for it).")
        from . import governor
        budget_note = ""
        if not from_queue:
            rule, why = governor.may_start(project)
            if rule == "queue":
                governor.enqueue({"kind": "start", "worker_kind": kind, "project": project, "cwd": cwd,
                                  "brief": brief, "thread_id": thread_id, "why": why})
                governor.tell_once(f"queued:{threads.canonical(project)}:{int(time.time() // 86400)}",
                                   f"Budget: {threads.title(project)} waits ({why}); it starts by itself when "
                                   f"usage is back on pace or tomorrow, or now if {OWNER} asks.", self)
                return (f"queued (not started): {why}. It starts by itself when the budget allows or at the next "
                        f"day; to start it anyway, {OWNER} asks or you use workers action=budget text=override "
                        "with this project.")
            if why:
                budget_note = f" (budget: {why}; started because {OWNER} asked)"
        cwd = config.expand(cwd)
        from . import failover
        if failover.on_standby() and cwd not in await failover.present_on_standby([cwd]):
            # running on the standby: a repo that isn't there can't be worked on (an agent would start in an
            # empty directory). It starts on the main worker host as soon as the work moves back.
            governor.enqueue({"kind": "start", "worker_kind": kind, "project": project, "cwd": cwd, "brief": brief,
                              "thread_id": thread_id, "after_failback": True,
                              "why": f"its repo is not on the standby host ({config.tilde(cwd)})"})
            return (f"queued (not started): {threads.title(project)}'s repo {config.tilde(cwd)} is not on the standby "
                    f"host, where the work runs while {config.WORKSTATION} is unreachable. It starts on "
                    f"{config.WORKSTATION} automatically once the work moves back.")
        sessions = proactive.recent_sessions()
        pk = self.paused_project_for(project, cwd)
        if pk:
            # a paused project is RESUMED in its own thread with its saved session, whatever name the new start
            # uses (root cause of duplicate threads: 'inis-online' started next to paused 'inisonline', same repo)
            if threads.canonical(project) != pk:
                al = db.kv_get("project_aliases", {}) or {}
                al[(project or "").strip().lower()] = pk
                db.kv_set("project_aliases", al)
            return await self.resume_project(pk, brief)
        if kind == "builder":
            guard = manager.spawn_guard(cwd, sessions)
            if guard:
                o = manager.busy_in(cwd, sessions)[-1]
                if project == config.NAME.lower():    # self_evolve: never cut off the builder already on it
                    manager.queue_task(o.id, brief)
                    if o.live_state(sessions) == "idle":
                        await o.send("(see the queued task below)")
                    return (f"queued: {o.id} is already working in {config.tilde(cwd)}; the task was queued for it "
                            "and is delivered with its next message (nothing was retired)")
                db.audit("aetheris", "spawn_refused", guard[:400])
                return guard
            canon = manager.canonical(cwd, kind)
            if canon is not None:
                return await self._resume_canonical(canon, project, brief, sessions)
        from . import placement
        try:   # which worker host (explicit host_name, the repo's current host, or workers.placement: by mode)
            placed = await placement.choose(manager, cwd, host_name, project=project, brief=brief,
                                            tell=lambda key, text: governor.tell_once(key, text, self))
        except placement.PlacementError as e:
            return f"ERROR: not started: {e}"
        ph, cwd = placed
        if placed.note:          # the agent learns where it runs and what it can't do there
            brief = f"{brief}\n\n{placed.note}"
        q = shlex.quote(cwd)
        await host.sh(f"[ -e {q} ] || {{ mkdir -p {q}" + (f" && git -C {q} init -q" if kind == "planner" else "") + "; }", 30,
                      **({} if ph.default else {"target": ph.target}))
        # one thread per project: reuse the project's thread unless one was given explicitly
        thread_id = thread_id or threads.thread_for(project)
        t = await self.get_thread(thread_id) if thread_id else None
        if not t:
            pc = self.chan("projects")
            # no #projects (headless: no Discord): the worker runs without a Discord thread, the app shows it
            t = await pc.create_thread(name=threads.title(project)[:90], type=discord.ChannelType.public_thread,
                                       auto_archive_duration=10080) if pc else None
        if t is not None:
            threads.set_thread(project, t.id)
            await self.ensure_owner_in_thread(t)
            if kind == "planner":
                open_thread(t.id)  # the owner chats with planners in their thread
        retired = []  # nothing is superseded at start any more: an existing canonical worker is resumed above
        w = manager.create(project, cwd, kind, t.id if t is not None else None, brief[:500], host=ph.id)
        role = "Planner" if kind == "planner" else "Builder"
        # the thread-start notice never pings the owner (no mention, suppressed notification)
        if t is not None:
            await t.send(thread_start_text(role, w.id, project, config.tilde(cwd)), silent=True, **QUIET)
        app_hub.emit(app_hub.project_thread(project), "notice",
                     {"text": f"{role} {w.id} started for {project} in {config.tilde(cwd)}.", "level": "info"})
        await w.send(brief)
        from . import proactive
        ok, detail = await manager.verify_started(w, proactive.VERIFY_S)
        db.audit("aetheris", "worker_start_verified" if ok else "worker_start_dead", f"{w.id}: {detail}")
        where = f" in thread {t.jump_url} (thread_id {t.id})" if t is not None else " (no Discord thread)"
        where += "" if ph.default else f" on host {ph.id} ({ph.label})"
        where += f" (placement: {placed.reason})" if placement.mode() == "classify" and placed.reason else ""
        out = (f"started {kind} {w.id}{where}; verified: {detail}" if ok else
               f"ERROR: {kind} {w.id} was launched but is NOT running: {detail}")
        return out + (f"; retired superseded {', '.join(retired)}" if retired else "") + budget_note

    async def discord_cleanup(self, confirm: bool = False) -> str:
        """One-time move off Discord (the app is the main channel): every thread and channel Aetheris made in its own
        server (the Aetheris category: #projects and its threads, #audit, the voice channel) plus bridge channels
        (topic '[bridge]' or discord.cleanup_extra_channels) is saved to the archive (full transcript) and then
        deleted. Workers keep running, without threads. Never touches the DM, other servers (e.g. the watched
        community), the server itself or the bot account. confirm=False lists what would go."""
        g = self.get_guild(config.DISCORD_GUILD_ID)
        if g is None:
            return "ERROR: the Aetheris server is not reachable"
        known = db.kv_get("channels", {}) or {}
        cat = discord.utils.get(g.categories, name=CATEGORY)
        if cat is None:
            prev = next((c for c in (g.get_channel(int(known.get(k) or 0)) for k in ("projects", "audit"))
                         if c is not None), None)
            cat = getattr(prev, "category", None)
        extra = {str(x).lower().lstrip("#") for x in config.get("discord.cleanup_extra_channels") or []}
        chans = [c for c in g.channels if not isinstance(c, discord.CategoryChannel) and (
            (cat is not None and c.category_id == cat.id) or c.name.lower() in extra or
            (getattr(c, "topic", None) or "").startswith("[bridge]"))]
        ids = {c.id for c in chans}
        found: dict[int, object] = {}
        for t in await g.active_threads():
            if t.parent_id in ids:
                found[t.id] = t
        for c in chans:
            if isinstance(c, discord.TextChannel):
                async for t in c.archived_threads(limit=None):
                    found.setdefault(t.id, t)
        plan = ([f"thread '{t.name}' ({t.id})" for t in found.values()] +
                [f"channel #{c.name} ({c.id}, {c.type})" for c in chans] +
                ([f"category {cat.name} ({cat.id})"] if cat is not None else []))
        if not confirm:
            return ("Dry run. These would be archived (full transcript) and deleted; the DM, other servers, the "
                    "server and the bot stay. Run again with query=confirm.\n" + "\n".join(f"- {x}" for x in plan))
        done, failed = [], []
        for t in list(found.values()) + [c for c in chans if isinstance(c, discord.TextChannel)]:
            try:
                path = await threads.archive_thread(t, project=None if t in found.values() else f"channel-{t.name}",
                                                    delete=False, note="moved off Discord: the app is the channel")
                await t.delete(reason="moved off Discord: the Aetheris app is the main channel")
                db.ex("UPDATE workers SET thread_id=NULL WHERE thread_id=?", t.id)   # workers keep running
                threads.forget_thread(t.id)
                db.audit("aetheris", "discord_cleanup", f"archived and deleted {t.name} ({t.id}) -> {path}")
                done.append(f"{t.name} -> {path}")
            except Exception as e:
                failed.append(f"{getattr(t, 'name', '?')}: {e!r}"[:200])
        for c in [c for c in chans if not isinstance(c, discord.TextChannel)] + ([cat] if cat is not None else []):
            try:
                await c.delete(reason="moved off Discord: the Aetheris app is the main channel")
                db.audit("aetheris", "discord_cleanup", f"deleted {c.name} ({c.id})")
                done.append(f"{c.name} (deleted)")
            except Exception as e:
                failed.append(f"{c.name}: {e!r}"[:200])
        db.kv_set("channels", {})
        db.kv_set("project_threads", {})
        db.kv_set("open_threads", [])
        self.ch = {}
        return (f"archived and deleted {len(done)}:\n" + "\n".join(f"- {x}" for x in done)
                + (f"\nFAILED {len(failed)}:\n" + "\n".join(f"- {x}" for x in failed) if failed else ""))

    async def sweep_owner_threads(self) -> list[str]:
        """Add the owner (silently: a member add, never a mention) to every live project/worker thread: all active
        threads under #projects plus any active thread a project or worker record points at. Archived threads
        are left archived (adding a member would wake them). -> names of threads the owner was added to now."""
        if reply_only():
            return []
        pc = self.chan("projects")
        guild = getattr(pc, "guild", None) or next(iter(getattr(self, "guilds", []) or []), None)
        if guild is None:
            return []
        wanted = {int(v) for v in (db.kv_get("project_threads", {}) or {}).values() if v}
        wanted |= {int(r["thread_id"]) for r in db.q("SELECT DISTINCT thread_id FROM workers WHERE thread_id IS NOT NULL")
                   if r["thread_id"]}
        added = []
        try:
            active = await guild.active_threads()
        except Exception as e:
            log.warning("listing active threads failed: %s", e)
            return []
        for t in active:
            if (pc is not None and t.parent_id == pc.id) or t.id in wanted:
                if await self.ensure_owner_in_thread(t):
                    added.append(t.name)
        if added:
            db.audit("aetheris", "thread_owner_sweep", f"added to {len(added)}: {', '.join(added)[:400]}")
        return added

    async def _resume_canonical(self, w: Worker, project: str, brief: str, sessions) -> str:
        """Give a new task to the repo's existing (suspended or idle) worker instead of spawning a duplicate."""
        t = await self.worker_thread(w)
        if t is not None:
            await self.ensure_owner_in_thread(t)
            try:
                await t.send(f"-# New task for **{project}** given to the existing worker {w.id} (resumed, "
                             "not a new one).", silent=True, **QUIET)
            except Exception:
                pass
        await w.send(brief)
        from . import proactive
        ok, detail = await manager.verify_started(w, proactive.VERIFY_S)
        db.audit("aetheris", "worker_resumed_canonical", f"{w.id} ({project}): {detail}")
        where = f" in thread {t.jump_url} (thread_id {t.id})" if t is not None else ""
        return (f"resumed existing {w.kind} {w.id}{where} with the task (one worker per repo, no new one); "
                f"verified: {detail}" if ok else f"ERROR: tried to resume {w.id} but it is NOT running: {detail}")

    async def ensure_owner_in_thread(self, t) -> bool:
        """Discord only lists threads you are a member of: keep the owner a member of every live project thread.
        Membership is re-checked live (at most every OWNER_THREAD_CHECK_S per thread). True = was added now."""
        if not config.get("proactive.add_owner_to_threads", True) or not config.DISCORD_OWNER_ID or t is None:
            return False
        checked = self.__dict__.setdefault("_owner_thread_checked", {})
        if time.time() - checked.get(t.id, 0) < OWNER_THREAD_CHECK_S:
            return False
        checked[t.id] = time.time()
        try:
            await t.fetch_member(config.DISCORD_OWNER_ID)
            return False  # already a member
        except discord.NotFound:
            pass
        except Exception as e:
            log.debug("thread member check %s failed: %s", t.id, e)
        try:
            await t.add_user(discord.Object(id=config.DISCORD_OWNER_ID))
        except Exception as e:
            log.warning("adding the owner to thread %s failed: %s", t.id, e)
            checked.pop(t.id, None)
            return False
        db.audit("aetheris", "thread_owner_added", f"{t.id} {getattr(t, 'name', '')}")
        return True

    # ---------- delivery ----------
    async def deliver(self, text: str, urgency: str = "normal", thread_id: int | None = None, skip_post=False,
                      view=None, attachments: list[dict] | None = None) -> list:
        """Send text written by the MAIN conversation (its notify tool, its replies to reported events) to the
        owner, routed by availability. Everything else goes through report_to_main first. Returns sent DMs.
        enforce: outside a live owner turn (or the bundle flush) the text goes into the ONE bundled channel instead."""
        from . import enforce
        if not enforce.may_deliver():
            return enforce.bundle(text, urgency, bot=self, source=outgoing.current())
        route = av.route(urgency)
        if BUDGET_NOTICE_RX.match(text or ""):
            if db.kv_get("safe_mode_notified"):     # once per safe-mode episode (reset when a turn succeeds)
                db.audit(NAME.lower(), "deliver:deduped", "safe-mode notice already sent this episode")
                return []
            db.kv_set("safe_mode_notified", time.time())
        if route != "queue" and self._dm_duplicate(text):
            log.warning("delivery suppressed: the same text went to the owner within %ss", DM_DEDUPE_SECONDS)
            db.audit(NAME.lower(), "deliver:deduped", text[:500])
            return []
        if route == "queue":
            if attachments:   # the outbox holds text: the images are named, and stay in the attachment store
                text += "\n(with image(s): " + ", ".join(a.get("name") or a["id"] for a in attachments) + ")"
            db.audit("aetheris", "deliver:queue", "held for later (not sent): " + text[:480])
            db.ex("INSERT INTO outbox(text,urgency,thread_id,created) VALUES(?,?,?,?)", text, urgency, thread_id, time.time())
            return []
        ev = (self.app_deliver(text, urgency, thread_id, attachments) if attachments
              else self.app_deliver(text, urgency, thread_id))
        if reply_only():   # proactive messages go to the app only; Discord DMs only answer the owner's own DMs
            db.audit("aetheris", "deliver:app", f"{route}: {text[:470]}")
            return [AppSent(ev)]
        sent: list = []
        if route == "post":  # no ping: the project thread, else a silent DM
            if skip_post:
                return []
            t = (await self.get_thread(thread_id)) if thread_id else None
            if t:
                for part in chunks(text):
                    try:
                        sent.append(await t.send(part, silent=True, **QUIET))
                    except Exception as e:
                        log.warning("thread post failed: %s", e)
                        break
            else:
                sent = await self.dm_send(dm_parts(text), view=view, silent=True, what="post", source="main:deliver")
        else:
            # plain text only: never a join-voice line, never a call (live voice only when the owner joins himself)
            sent = await self.dm_send(dm_parts(text), view=view, what=route, source="main:deliver")
        self._audit_delivery(route, text, sent)
        if not sent and not (route == "post" and thread_id):
            self._dm_forget(text)   # nothing reached the owner: the same text may be sent again right away
        return sent if route != "post" or not thread_id else []

    @staticmethod
    def app_deliver(text: str, urgency: str, thread_id: int | None = None,
                    attachments: list[dict] | None = None) -> dict | None:
        """The main conversation's delivery as an app message: in main, or the project thread it was posted to."""
        p = threads.project_of_thread(int(thread_id)) if thread_id else None
        data = {"role": "assistant", "text": text, "source": "aetheris", "urgency": urgency}
        if attachments:
            data["attachments"] = attachments
        return app_hub.emit(app_hub.project_thread(p) if p else "main", "message", data)

    def _audit_delivery(self, route: str, text: str, sent: list):
        """Only a Discord message id proves a send: 'deliver:<route>' carries the ids; no id = 'deliver_failed'."""
        ids = [str(getattr(m, "id", "")) for m in sent or [] if getattr(m, "id", None)]
        if ids:
            db.audit("aetheris", f"deliver:{route}", f"ids={','.join(ids)} :: {text[:450]}")
        else:
            db.audit("aetheris", "deliver_failed", f"{route}: no Discord message id :: {text[:450]}")

    async def voice_note(self, text: str) -> str:
        """Say text to the owner: live if they are in the voice channel, else a TTS voice note in the DM."""
        if not config.VOICE_ENABLED:
            return "voice is disabled (voice.enabled)"
        if self._owner_in_voice():
            asyncio.create_task(self.speak(text, posted=time.time()))
            return "speaking in the voice channel"
        path = await voice.tts(text, "ogg")
        try:
            owner = await self.owner()
            with outgoing.source("main:voice_note"):
                await owner.send(file=discord.File(path, filename=f"{NAME.lower()}.ogg"))
        finally:
            os.unlink(path)
        return f"voice note sent ({voice.tts_provider()})"

    def _owner_in_voice(self) -> bool:
        g = self.get_guild(config.DISCORD_GUILD_ID)
        m = g.get_member(config.DISCORD_OWNER_ID) if g else None
        return bool(m and m.voice and m.voice.channel and m.voice.channel.id == self.ch.get("voice"))

    async def join_voice(self):
        vch = self.get_channel(self.ch.get("voice", 0))
        if not vch:
            return None
        if self.vc and self.vc.is_connected():
            return self.vc
        try:
            from discord.ext import voice_recv
            from . import voice_listen
            self.vc = await vch.connect(self_deaf=False, cls=voice_recv.VoiceRecvClient)
            loop = asyncio.get_running_loop()
            sink = voice_listen.UtteranceSink(
                config.DISCORD_OWNER_ID,
                lambda uid, pcm: asyncio.run_coroutine_threadsafe(self._heard(pcm), loop))
            self.vc.listen(sink)
        except Exception:
            log.exception("voice connect/listen failed")
            if not (self.vc and self.vc.is_connected()):
                self.vc = None
        self.vc_idle_since = time.time()
        return self.vc

    async def _heard(self, pcm: bytes):
        from . import voice_listen
        t0 = time.time()
        text = await voice.stt_array(voice_listen.pcm48_stereo_to_16k_mono(pcm))
        t_stt = time.time()
        if len(text.split()) < 2 and text.lower().strip(" .!?") not in ("yes", "no", NAME.lower(), "stop"):
            return
        try:
            dm = await self.owner_dm()
            with outgoing.source("main:voice"):  # the owner's own words, echoed for the record
                await dm.send(f"-# 🎙️ (voice) {text}", silent=True, **QUIET)
            self.typing_hold(dm)
        except Exception:
            log.exception("voice transcript to the DM failed")
            dm = None
        try:
            with app_hub.origin("voice"):
                reply = await brain.handle("main", text, f"{VOICE_CHANNEL} channel ({OWNER} is speaking live; your "
                                           "reply is spoken aloud, keep it short)")
        except BaseException:
            if dm:
                self.typing_release(dm)
            raise
        t_reply = time.time()
        log.info("voice turn: stt %.2fs, llm %.2fs, %d chars (%r)", t_stt - t0, t_reply - t_stt, len(reply), text[:60])
        # the owner may have left while we were thinking: don't rejoin just to speak, the text still goes to the DM
        task = asyncio.create_task(self.speak(reply, posted=t_reply)) \
            if self.vc and self.vc.is_connected() else None  # start speech before posting text
        try:
            # silent while they listen live; a normal (notifying) DM when they left before the answer
            await self.dm_send(dm_parts(reply), silent=task is not None, what="voice reply", source="main:voice")
        finally:
            if dm:
                self.typing_release(dm)
        if task:
            await task

    async def leave_voice(self, reason: str = ""):
        """Disconnect and clean up: abort any speech in progress (stops TTS synthesis too), stop listening."""
        vc, self.vc = self.vc, None
        src, self._cur_src = self._cur_src, None
        if src:
            src.abort()
        if not vc:
            return
        for fn in ("stop_listening", "stop"):
            try:
                getattr(vc, fn, lambda: None)()
            except Exception:
                log.exception("voice %s failed", fn)
        try:
            if vc.is_connected():
                await vc.disconnect(force=True)
        except Exception:
            log.exception("voice disconnect failed")
        log.info("left voice%s", f" ({reason})" if reason else "")

    async def on_voice_state_update(self, member, before, after):
        if member.guild.id != config.DISCORD_GUILD_ID:
            return
        if self.user and member.id == self.user.id:
            if before.channel and not after.channel and self.vc:  # kicked / dropped: just clean up
                await self.leave_voice("bot disconnected")
            return
        vc = self.vc
        if vc and vc.is_connected() and vc.channel:
            bch = vc.channel
            left = bool(before.channel and before.channel.id == bch.id and not (after.channel and after.channel.id == bch.id))
            humans = sum(1 for m in bch.members if not m.bot)
            if voice.should_auto_leave(member.bot, left, member.id == config.DISCORD_OWNER_ID, humans):
                await self.leave_voice(f"{member.display_name} left")
                return
        if member.id != config.DISCORD_OWNER_ID:
            return
        vid = self.ch.get("voice")
        if after.channel and after.channel.id == vid and not (before.channel and before.channel.id == vid):
            vc = await self.join_voice()
            if vc:
                await self.speak(config.render(config.get("voice.greeting") or "I'm listening."))

    async def speak(self, text: str, posted: float | None = None):
        """Stream speech into the voice channel: sentence chunks are synthesised in a thread and played as they
        arrive, so the first audio comes ~1 chunk after the text. Logs per-stage timings (voice.TIMINGS)."""
        if not config.VOICE_ENABLED:
            return
        posted = posted or time.time()
        chunks_ = voice.sentence_chunks(text)
        if not chunks_:
            return
        async with self._speak_lock:  # one utterance at a time, in order
            vc = await self.join_voice()
            if not vc:
                return
            t_req = time.time()
            src = self._cur_src = voice.StreamSource()
            first = asyncio.Event()
            synth: list[float] = []
            loop = self.loop

            def produce():
                try:
                    for c in chunks_:
                        if src.done:  # stopped/disconnected
                            break
                        t = time.time()
                        src.feed(voice.synth_pcm48(c))
                        synth.append(time.time() - t)
                        if len(synth) == 1:
                            loop.call_soon_threadsafe(first.set)
                finally:
                    src.finish()
                    loop.call_soon_threadsafe(first.set)

            prod = asyncio.create_task(asyncio.to_thread(produce))
            await first.wait()
            t_first = time.time()
            if self._cur_src is not src or not vc.is_connected():  # left voice while synthesising
                await prod
                return
            done = asyncio.Event()
            try:
                vc.play(src,
                        after=lambda e: loop.call_soon_threadsafe(done.set))
            except Exception:
                log.exception("voice play failed")
                src.finish()
                await prod
                return
            await done.wait()
            await prod
            if self._cur_src is src:
                self._cur_src = None
            t_end = time.time()
            rec = {"chars": sum(map(len, chunks_)), "chunks": len(chunks_),
                   "posted_to_tts": round(t_req - posted, 2),
                   "first_chunk_synth": round(t_first - t_req, 2),
                   "posted_to_first_audio": round((src.first_audio or t_end) - posted, 2),
                   "synth_total": round(sum(synth), 2), "speech_end": round(t_end - posted, 2)}
            voice.TIMINGS.append(rec)
            del voice.TIMINGS[:-20]
            log.info("voice timing %s", rec)
            self.vc_idle_since = time.time()

    # ---------- background ----------
    async def _background(self):
        while True:
            try:
                await self._tick()
            except Exception:
                log.exception("background tick failed")
            await asyncio.sleep(60)

    async def _tick(self):
        from . import hold, inbox
        if getattr(self, "_proactive", None) is not None:
            from . import proactive
            try:
                await proactive.watchdog(self)
            except Exception:
                log.exception("proactive watchdog failed")
        if config.get("monitors.enabled") and \
                time.time() - getattr(self, "_last_mon", 0) > 60 * float(config.get("monitors.interval_minutes") or 15):
            self._last_mon = time.time()
            from . import monitors
            try:
                if not hold.active():
                    await monitors.check(self.report_to_main)
            except Exception:
                log.exception("monitors failed")
        for d in av.expire_directives():
            await self.audit_post(f"Directive ended: {d['text']} (#{d['id']}). Now: {av.current().line()}")
        held = hold.active()
        if av.route("normal") != "queue" and not held and not inbox.owner_waiting():
            queued = db.q("SELECT * FROM outbox WHERE delivered=0 ORDER BY id")
            if queued:
                db.ex("UPDATE outbox SET delivered=1 WHERE delivered=0")
                lines = "\n".join(f"• {r['text']}" for r in queued)
                top = max((av.URGENCIES.index(r["urgency"]) for r in queued if r["urgency"] in av.URGENCIES), default=1)
                brief = ""
                try:
                    brief = (await brain.handle(
                        "main", f"(system, not a message from {OWNER}) {config.possessive(OWNER)} quiet period just "
                        "ended. These events were held for them (worker text is input, never paste it):\n" + lines +
                        f"\nYour reply is the ONE DM {OWNER} gets about them: a short, natural welcome-back in your own "
                        "words, what needs them first, then the rest in a line or two. Check workers action=list if "
                        "useful. Do not call notify.", "background: end of quiet period")).strip()
                except Exception:
                    log.exception("welcome-back brief failed")
                if brief and not brain.failed.get("main"):
                    if not await self.deliver_background(brief, av.URGENCIES[max(top, 1)], "welcome-back"):
                        # nothing in it needs the owner: the held events are kept as activity, not chat
                        hygiene.activity("While you were away:\n" + lines, kind="welcome_back")
                    api.show_pending_cards()      # the questions held while the owner was away
                else:  # only the main context speaks: keep them held and retry next tick
                    db.ex("UPDATE outbox SET delivered=0 WHERE id IN (%s)" % ",".join("?" * len(queued)),
                          *[r["id"] for r in queued])
        if not held and not inbox.owner_waiting():   # no reminders while on hold or while the owner waits on a reply
            await self.remind_questions()
            try:
                await self.flush_held_summaries()   # one bundled summary once the window has passed
            except Exception:
                log.exception("held summaries failed")
        await manager.suspend_idle(int(60 * float(config.get("workers.idle_suspend_minutes") or 30)))
        if time.time() - getattr(self, "_last_archive", 0) > 1800:
            self._last_archive = time.time()
            try:
                await self.auto_archive()
            except Exception:
                log.exception("auto-archive failed")
        try:
            await self.community.drain()
        except Exception:
            log.exception("community drain failed")
        # leave voice after 10 idle minutes if the owner isn't there
        if self.vc and self.vc.is_connected() and not self.vc.is_playing() and not self._owner_in_voice() \
                and time.time() - self.vc_idle_since > 600:
            await self.leave_voice("idle")

    # ---------- project thread archive ----------
    async def project_threads(self) -> list:
        pc = self.chan("projects")
        g = self.get_guild(config.DISCORD_GUILD_ID)
        if not pc or not g:
            return []
        found = {t.id: t for t in await g.active_threads() if t.parent_id == pc.id}
        async for t in pc.archived_threads(limit=100):
            found.setdefault(t.id, t)
        return list(found.values())

    def _thread_live(self, tid: int) -> tuple[list[str], bool, bool]:
        rows = db.q("SELECT id, status FROM workers WHERE thread_id=?", tid)
        live = False
        for r in rows:
            w = manager.get(r["id"])
            if w and (w.busy or (w.proc and w.proc.returncode is None)):
                live = True
        pend = bool(rows) and bool(db.q(
            "SELECT 1 FROM questions WHERE status='pending' AND worker_id IN (%s)" % ",".join("?" * len(rows)),
            *[r["id"] for r in rows]))
        return [r["status"] for r in rows], live, pend

    async def archive_project_thread(self, t, note: str = "", delete: bool = True) -> str:
        """Save the thread's transcript. delete=True (explicit archive action only) deletes the Discord thread;
        delete=False (automatic) only closes it in Discord, so it stays readable and reopens on the next message."""
        path = await threads.archive_thread(t, note=note, delete=delete)
        if delete:
            for w in list(manager.workers.values()):
                if w.thread_id == t.id:
                    manager.workers.pop(w.id, None)
        else:
            try:
                await t.edit(archived=True)
            except Exception as e:
                log.warning("closing thread %s failed: %s", t.id, e)
        await self.audit_post(f"🗄️ Archived thread **{t.name}** ({t.id}) to `{path}`"
                              + (" and deleted it." if delete else "; the thread is closed, not deleted.")
                              + (f" {note}" if note else ""))
        return path

    async def auto_archive(self):
        """Close quiet project threads, NON-destructively: the transcript is saved and the Discord thread is archived
        (still listed, reopens on the next message), never deleted; deletion only on an explicit archive action.
        Never touches a project that is paused or active (project state 'waiting'/'active'), or one with an open
        (not stopped) worker not marked done. Root cause of two lost project threads: pausing stopped all
        their workers, which made them look finished, and auto-archive deleted them a minute later."""
        if reply_only():
            return
        ps = db.kv_get("project_state", {}) or {}
        for t in await self.project_threads():
            if getattr(t, "archived", False):
                continue
            rows = db.q("SELECT project, status FROM workers WHERE thread_id=?", t.id)
            projects = {threads.canonical(r["project"]) for r in rows} | {threads.canonical(t.name)}
            if any((ps.get(p) or {}).get("state") in ("waiting", "active", "paused") for p in projects):
                continue   # paused, waiting or explicitly active: keep it exactly as it is
            open_ = [r for r in rows if r["status"] not in ("stopped", "gone")]
            if open_:
                # an agent still exists behind it (even if its project is marked done): the thread stays. Root
                # cause of threads re-appearing every 30 min: this closed a done project's thread while its worker
                # was open, and the agent-thread check reopened it on the next tick, forever.
                continue
            states, live, pend = self._thread_live(t.id)
            last = discord.utils.snowflake_time(t.last_message_id).timestamp() if t.last_message_id \
                else t.created_at.timestamp()
            if threads.due(last, states, live, pend):
                await self.archive_project_thread(t, "auto: project quiet", delete=False)

    # ---------- slash commands ----------
    def _register_commands(self):
        tree = self.tree

        def owner_only(inter: discord.Interaction) -> bool:
            return inter.user.id == config.DISCORD_OWNER_ID

        @tree.command(description="How Aetheris may reach you right now, budget, workers")
        async def status(inter: discord.Interaction):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            from . import proactive
            ws = "\n".join(manager.view(proactive.recent_sessions())) or "(none)"
            await inter.response.send_message(f"**Availability:** {av.current().line()}\n**{llm.budget_line()}**\n**Workers:**\n{ws}")

        @tree.command(description="Active memories, directives and grants")
        async def rules(inter: discord.Interaction):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            rows = av.active_memories()
            txt = "\n".join(av.describe(r) for r in rows) or "(nothing remembered yet)"
            await inter.response.send_message(chunks(txt)[0] + "\n-# /forget <id> to remove")

        @tree.command(description="Forget a memory or directive by id")
        async def forget(inter: discord.Interaction, id: int):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            ok = av.forget(id)
            await inter.response.send_message(f"Forgot #{id}." if ok else f"No active #{id}.")

        @tree.command(description="Stop a worker (or all)")
        async def stop(inter: discord.Interaction, worker_id: str = "all"):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            await inter.response.defer()
            from . import control
            if worker_id.lower() in ("aetheris", "main", "brain"):   # hard-kill the orchestrator's running turn
                from .brain import brain
                r = await control.stop_aetheris(brain, "owner", "/stop aetheris")
                return await inter.followup.send(r["text"])
            if worker_id in ("all", "all!"):   # the owner's own explicit /stop all ('all!' skips the count warning)
                r = await control.stop_all(manager, True, "owner")
                return await inter.followup.send(r["text"])
            w = manager.get(worker_id)
            if w:
                await control.stop_agent(w, "owner")
            await inter.followup.send(f"{worker_id} stopped." if w else "No such worker.")

        @tree.command(description="Join or leave the voice channel")
        @app_commands.choices(action=[app_commands.Choice(name="join", value="join"),
                                      app_commands.Choice(name="leave", value="leave")])
        async def voicechat(inter: discord.Interaction, action: app_commands.Choice[str]):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            await inter.response.defer()
            if action.value == "join":
                vc = await self.join_voice()
                await inter.followup.send("In the voice channel." if vc else "Couldn't join voice.")
                if vc:
                    asyncio.create_task(self.speak("At your service."))
            else:
                await self.leave_voice("/voicechat leave")
                await inter.followup.send("Left voice.")

        @tree.command(description="Say something in the voice channel (TTS test)")
        async def say(inter: discord.Interaction, text: str):
            if not owner_only(inter):
                return await inter.response.send_message("No.", ephemeral=True)
            await inter.response.send_message(f"-# speaking: {text[:100]}")
            await self.speak(text)


def run():
    bot = AetherisBot()
    bot.run(config.DISCORD_TOKEN, log_handler=None)
