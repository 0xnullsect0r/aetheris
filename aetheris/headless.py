"""Headless mode (discord.enabled: false): Aetheris without Discord, the app as its only surface.

HeadlessBot reuses AetherisBot's logic (report_to_main, questions, workers, pause/resume, the background tick, the
proactive loop) without a Discord connection: it is never logged in, has no channels and no threads, and every
Discord-only step is a no-op. What reaches the owner goes through deliver(), which here is an app message (the
availability routing, quiet-period outbox and dedupe are the same as with Discord)."""
from __future__ import annotations

import asyncio
import logging
import signal
import time

from . import api, app_hub, availability as av, config, db, jobs, llm
from .bot import DM_DEDUPE_SECONDS, NAME, AetherisBot
from .brain import brain
from .workers import manager

log = logging.getLogger("aetheris.headless")


class AppSent:
    """Stands in for a sent Discord message: callers that need proof of delivery read `.id` (the app event id)."""

    def __init__(self, eid):
        self.id = eid


class NoCommunity:
    """The community watcher needs Discord; headless it is off."""

    async def drain(self):
        return None

    def status(self) -> str:
        return "the community watcher needs Discord (discord.enabled is false)"

    def is_watched(self, _guild) -> bool:
        return False


class HeadlessBot(AetherisBot):
    user = None   # never logged in to Discord (shadows discord.Client.user)

    def __init__(self):   # deliberately not discord.Client.__init__: no gateway, no HTTP client
        self.ch = {}
        self.vc = None
        self._speak_lock = asyncio.Lock()
        self._seen_msgs = {}
        self._wacks = {}
        self._typers = {}
        self._inflight = {}
        self._recovered = set()
        self._recover_extra = {}
        self._recovery_done = True
        self.vc_idle_since = 0.0
        self._cur_src = None
        self._bg = None
        self._api = None
        self._proactive = None
        self.community = NoCommunity()

    # ---------- Discord, absent ----------
    def chan(self, name: str):
        return None

    def get_channel(self, _id):
        return None

    def get_guild(self, _id):
        return None

    async def get_thread(self, tid: int):
        return None

    def _owner_in_voice(self) -> bool:
        return False

    async def audit_post(self, text: str):
        log.info("audit: %s", text[:500])

    async def dm_send(self, parts, *, source: str, view=None, silent: bool = False, what: str = "message") -> list:
        ev = app_hub.emit("main", "message", {"role": "assistant", "text": "\n".join(parts), "source": "aetheris"})
        return [AppSent(ev["id"])] if ev and ev.get("id") else []

    async def sweep_owner_threads(self) -> list[str]:
        return []

    async def ensure_owner_in_thread(self, t) -> bool:
        return False

    async def ensure_agent_threads(self, sessions=None) -> dict:
        return {"created": [], "with_agent": [], "no_agent": [], "waiting": [], "paused": [], "should_archive": [],
                "duplicates": []}

    async def project_threads(self) -> list:
        return []

    # ---------- delivery: the app ----------
    async def deliver(self, text: str, urgency: str = "normal", thread_id: int | None = None, skip_post=False,
                      view=None, attachments: list[dict] | None = None) -> list:
        """Same routing as Discord (queue = held in the outbox for the welcome-back brief, dedupe), delivered as an
        app message. Returns [AppSent(event id)] so callers see a confirmed delivery."""
        route = av.route(urgency)
        if route != "queue" and self._dm_duplicate(text):
            log.warning("delivery suppressed: the same text went to the owner within %ss", DM_DEDUPE_SECONDS)
            db.audit(NAME.lower(), "deliver:deduped", text[:500])
            return []
        if route == "queue":
            if attachments:   # the outbox holds text: the images are named, and stay in the attachment store
                text += "\n(with image(s): " + ", ".join(a.get("name") or a["id"] for a in attachments) + ")"
            db.audit("aetheris", "deliver:queue", "held for later (not sent): " + text[:480])
            db.ex("INSERT INTO outbox(text,urgency,thread_id,created) VALUES(?,?,?,?)", text, urgency, thread_id,
                  time.time())
            return []
        ev = (self.app_deliver(text, urgency, thread_id, attachments) if attachments
              else self.app_deliver(text, urgency, thread_id))
        if not ev or not ev.get("id"):
            self._dm_forget(text)
            db.audit("aetheris", "deliver_failed", f"{route}: no app event :: {text[:450]}")
            return []
        db.audit("aetheris", f"deliver:{route}", f"app={ev['id']} :: {text[:450]}")
        return [AppSent(ev["id"])]

    async def voice_note(self, text: str) -> str:
        ev = app_hub.emit("main", "message", {"role": "assistant", "text": text, "source": "aetheris",
                                              "urgency": "normal"})
        return "sent to the app (headless: no Discord voice); the app reads it aloud if voice replies are on" \
            if ev else "ERROR: not delivered"

    # ---------- lifecycle ----------
    async def start(self, serve: bool = True, loops: bool = True):
        """What setup_hook + on_ready do, minus Discord."""
        from . import sd_notify
        sd_notify.start()   # WATCHDOG=1 pings from this loop: systemd restarts a starved brain (WatchdogSec)
        brain.bot = self
        manager.sink = self
        from . import failover
        failover.apply_saved()
        manager.load()
        asyncio.create_task(manager.reattach_detached())   # detached agents that kept running
        jobs.recover()
        jobs.set_notifier(self.job_finished)
        if serve:
            self._api = await api.start(self)
        if loops:
            from . import proactive, recall, voice

            async def _warm():
                if config.VOICE_ENABLED:
                    await voice.warm()
                await asyncio.to_thread(recall.warm)
            asyncio.create_task(_warm())
            self._bg = asyncio.create_task(self._background())
            if config.get("proactive.enabled"):
                self._proactive = asyncio.create_task(proactive.loop(self))
            if failover.enabled():
                self._failover = asyncio.create_task(failover.loop(self, manager))
            from . import governor
            self._governor = asyncio.create_task(governor.loop(self, manager))
            from . import watchdog
            self._watchdog = asyncio.create_task(watchdog.loop(self))   # status watchdog (plain code, no model)
            from . import runstate as _rs
            self._review = asyncio.create_task(_rs.review_loop(manager))   # "reviewing" resolves within ~2 min
        log.info("headless %s online (no Discord). %s · %s", NAME, av.current().line(), llm.budget_line())

    async def serve_forever(self):
        await self.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        await stop.wait()
        log.info("shutting down")
        for t in (self._bg, self._proactive):
            if t:
                t.cancel()
        if self._api:
            await self._api.cleanup()


def run():
    asyncio.run(HeadlessBot().serve_forever())
