"""Hard limits on what the brain can do, enforced in code (never only asked for in the prompt).

One module so every limit has one place to read and one test file (tests/test_enforce.py) proving it holds:

1. Foreground cap. Every brain tool call waits in the foreground for at most FG_MAX_S seconds (config can only
   lower it); slow tools (shell, ssh, pass, workers, web, ...) get at most FG_MAX_CALLS foreground calls per turn,
   after that they start in the background at once. `web` is always background. Brain._run_tool asks fg_window()
   and moves anything still running to a job (jobs.adopt); there is no per-tool or per-call opt-out.
2. Owner channel. Only a live OWNER turn (the owner's own message: DM, app, voice) may deliver to the owner
   directly. Everything else (worker events, the proactive loop, job results, fact-check reruns, brainless relays)
   goes through bundle(): deduplicated, pre-send checked, sent as ONE standalone message per window by flush().
   bot.deliver redirects to bundle() by itself and guard.py refuses a 'main:deliver' DM outside an owner turn or
   flush, so no caller can skip it. The owner token is tied to the live turn: tasks that outlive it (jobs,
   callbacks) inherit a dead token and lose the right.
3. Agent context. Acting for an agent (workers answer / send / mark / ping) is recorded on the turn; any outgoing
   text afterwards that does not name that agent gets the agent's name in front, so a reply is never out of context.
4. Pre-send check (presend). Replaces the old reject-and-retry loop: a leading owner name is stripped, bare
   "Done." / "OK" is dropped, and any sentence stating status that no tool result this turn supports is removed;
   what is left is sent, nothing left = nothing sent (silently, audited).
5. Owner agent rule. While the owner's "only these agents" rule is set (agent_only), no other agent can be
   created or started: Worker._ensure_running and WorkerManager.create call check_agent_start().
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import re
import time

from . import config, db

# ---------- 1. foreground cap ----------
FG_MAX_S = 5.0          # hard ceiling: no config value raises it
FG_MAX_CALLS = 3        # slow-tool foreground calls per turn; later ones start in the background
SLOW_TOOLS = frozenset({"run_shell", "ssh", "pass", "pass_run", "workers", "web", "web_search", "web_fetch",
                        "proxmox", "self_evolve", "share", "device", "sunshine", "community"})
ALWAYS_BACKGROUND = frozenset({"web"})
# workers actions that return in about a second (the send itself starts in the background): exempt from the
# per-turn slow-call count, so a turn can archive/mark/send/view many projects in the foreground
FAST_WORKER_ACTIONS = frozenset({"send", "mark", "approve_done", "kind", "view", "list", "sweep", "projects",
                                 "answer", "review_verdict"})


class TurnState:
    def __init__(self, key: str, owner: bool, text: str = ""):
        self.key, self.owner = key, owner
        self.text = text or ""              # the owner's own message (owner turns): quoted by archive approvals
        self.fg_calls = 0
        self.on_behalf: list[str] = []      # agents acted for this turn (names / ids)
        self.alive = True


_TURN: contextvars.ContextVar[TurnState | None] = contextvars.ContextVar("aetheris_turn", default=None)
_FLUSHING: contextvars.ContextVar[bool] = contextvars.ContextVar("aetheris_flushing", default=False)


def owner_turn_of(text: str | None, where: str | None) -> bool:
    """A turn the owner started: not system input ('(system ...', events, proactive) and not a background where."""
    return not (text or "").lstrip().startswith("(") and not (where or "").lower().startswith("background")


@contextlib.contextmanager
def turn(key: str, owner: bool, text: str = ""):
    """Mark the current context as one brain turn (tasks created inside inherit it). On exit the state is dead:
    a job or callback that outlives the turn keeps the object but loses the owner right and the counters."""
    st = TurnState(key, owner, text if owner else "")
    tok = _TURN.set(st)
    prev_note = None
    if owner and text:
        prev_note = (key, text)
    try:
        yield st
    finally:
        st.alive = False
        _TURN.reset(tok)
        if prev_note:   # after the turn: the next owner turn can read it as "the previous message"
            try:
                from . import approvals, intent
                approvals.note_owner_message(*prev_note)
                intent.note_owner_text(*prev_note)
            except Exception:
                pass


def current() -> TurnState | None:
    st = _TURN.get()
    return st if st is not None and st.alive else None


def fg_window(name: str, inp: dict | None = None) -> float:
    """Seconds this call may run in the foreground before it becomes a background job (0 = background at once)."""
    if name in ALWAYS_BACKGROUND:
        return 0.0
    try:
        conf = float(config.get("tools.background_after_s") or FG_MAX_S)
    except (TypeError, ValueError):
        conf = FG_MAX_S
    cap = FG_MAX_S if conf <= 0 else min(conf, FG_MAX_S)
    if name == "workers" and (inp or {}).get("action") in FAST_WORKER_ACTIONS:
        return cap        # quick state changes/reads: never forced into a background job (12-28: sweeps never ended)
    if name in SLOW_TOOLS:
        st = current()
        if st is not None:
            if st.fg_calls >= FG_MAX_CALLS:
                db.audit("enforce", "fg_cap", f"{st.key}: {name} call {st.fg_calls + 1} this turn: background at once")
                return 0.0
            st.fg_calls += 1
    return cap


# ---------- 2. the owner channel ----------
BUNDLE_WINDOW_S = 60        # gather background messages this long before the one standalone send
BUNDLE_MIN_GAP_S = 900      # at most one bundled message per 15 minutes (urgent/critical skip the wait)
BUNDLE_KV = "enforce_bundle"
BUNDLE_LAST_KV = "enforce_bundle_last"
URGENT = ("urgent", "critical")
_flush_task: asyncio.Task | None = None


class Bundled:
    """deliver()'s result for text taken into the bundle (not sent yet; it will go out in the next flush)."""
    id = None
    app_event = None
    bundled = True

    def __init__(self, text: str):
        self.text = text


def may_deliver() -> bool:
    """Only a live owner turn, or the bundle flush itself, may write to the owner directly."""
    if _FLUSHING.get():
        return True
    st = current()
    return bool(st and st.owner)


def bundle(text: str, urgency: str = "normal", bot=None, source: str = "") -> list:
    """Take a background message into the bundle (the only way a non-owner turn reaches the owner)."""
    clean = presend(text, None, check_claims=False)
    from .app_stream import stands_alone
    if not clean or not stands_alone(clean):
        db.audit("enforce", "bundle_dropped", f"{source}: {(text or '')[:300]!r}")
        return []
    items = db.kv_get(BUNDLE_KV, []) or []
    if not any(i["text"] == clean for i in items):
        items.append({"text": clean, "urgency": urgency or "normal", "ts": time.time(), "source": source})
        db.kv_set(BUNDLE_KV, items[-30:])
        db.audit("enforce", "bundled", f"{source}: {clean[:300]}")
    if bot is not None:
        _schedule(bot, urgency in URGENT)
    return [Bundled(clean)]


def pending() -> list[dict]:
    return db.kv_get(BUNDLE_KV, []) or []


def compose(items: list[dict]) -> str:
    texts = [i["text"] for i in items]
    if len(texts) == 1:
        return texts[0]
    return "Updates while you were away from the chat:\n" + "\n".join(f"• {t}" for t in texts)


def _wait_s(items: list[dict], now: float) -> float:
    if any(i.get("urgency") in URGENT for i in items):
        return 0.0
    last = float(db.kv_get(BUNDLE_LAST_KV, 0) or 0)
    return max(0.0, last + BUNDLE_MIN_GAP_S - now)


async def flush(bot, force: bool = False) -> list:
    """Send the bundle as one standalone message (respecting the gap unless urgent / force). -> what deliver sent."""
    items = pending()
    if not items:
        return []
    if not force and _wait_s(items, time.time()) > 0:
        return []
    text = compose(items)
    top = "urgent" if any(i.get("urgency") in URGENT for i in items) else "normal"
    tok = _FLUSHING.set(True)
    try:
        sent = await bot.deliver(text, top)
    finally:
        _FLUSHING.reset(tok)
    db.kv_set(BUNDLE_KV, [i for i in pending() if i not in items])
    db.kv_set(BUNDLE_LAST_KV, time.time())
    db.audit("enforce", "bundle_sent", f"{len(items)} item(s): {text[:400]}")
    return sent or []


def _schedule(bot, urgent: bool) -> None:
    global _flush_task
    if _flush_task is not None and not _flush_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def later():
        await asyncio.sleep(10 if urgent else BUNDLE_WINDOW_S)
        while pending():
            wait = _wait_s(pending(), time.time())
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            await flush(bot)
    # a fresh context: the flusher never inherits the caller's turn
    _flush_task = loop.create_task(later(), context=contextvars.Context())


# ---------- 3. acting for an agent ----------
ON_BEHALF_ACTIONS = {"answer", "send", "mark", "ping"}


def note_action(name: str, inp: dict | None) -> None:
    """Record that this turn acted for an agent (workers answer / send / mark / ping)."""
    inp = inp or {}
    if name != "workers" or inp.get("action") not in ON_BEHALF_ACTIONS:
        return
    st = current()
    if st is None:
        return
    label = agent_label(inp)
    if label and label not in st.on_behalf:
        st.on_behalf.append(label)
    if inp.get("project"):
        try:
            from . import intent
            intent.note_discussed(threads_canonical(inp["project"]), st.key)   # "it" / "that agent" resolve here
        except Exception:
            pass


def threads_canonical(p: str) -> str:
    from . import threads
    return threads.canonical(p)


def agent_label(inp: dict) -> str:
    if inp.get("project"):
        return str(inp["project"]).strip()
    wid = str(inp.get("worker_id") or "").strip()
    if not wid:
        return ""
    try:
        if re.fullmatch(r"q[0-9a-f]{4,}", wid):
            q = db.one("SELECT worker_id FROM questions WHERE id=?", wid)
            wid = (q and q["worker_id"]) or wid
        w = db.one("SELECT project FROM workers WHERE id=?", wid)
        if w and w["project"]:
            return str(w["project"])
    except Exception:
        pass
    return wid


def with_context(text: str, agents: list[str]) -> str:
    if not text or not agents:
        return text
    low = text.lower()
    if any(a.lower() in low for a in agents):
        return text
    return f"About {', '.join(agents)}: {text}"


# ---------- 4. pre-send check ----------
DONE_RX = re.compile(r"^(?:done|ok|okay|k|noted|got it|will do|sure|on it|all set|all done|all good|handled|"
                     r"understood|roger|acknowledged|confirmed|yes|no)(?: (?:now|for now|then|here))?$", re.I)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _name_rx() -> re.Pattern:
    owner = re.escape(config.OWNER or "Owner")
    # never the possessive ("<owner>'s order: ..." used to become "'s order: ...")
    return re.compile(rf"^\s*(?:(?:hey|hi|hello|ok|okay|so|right)[\s,]+)?{owner}\b(?![’'`]s\b)[\s,:;!.\-—–]*", re.I)


def strip_name(text: str) -> str:
    t = _name_rx().sub("", text or "", count=1)
    if t != text and t:
        t = t[0].upper() + t[1:]
    return t


def is_bare(text: str) -> bool:
    t = re.sub(r"[*_`#>~]+", "", text or "")
    t = " ".join(re.sub(r"[^\w\s']", " ", t).split())
    return not t or bool(DONE_RX.match(t))


RAW_ERROR_RX = re.compile(r"error_max_turns|subscription turn failed|Traceback \(most recent call last\)|"
                          r"Reached maximum number of turns")
RAW_ERROR_TEXT = ("That turn stopped on an internal error before I could finish (it ran out of steps or crashed). "
                  "Ask again and I'll pick it up from where it stopped.")


def presend(text: str | None, evidence: list[str] | None, *, check_claims: bool = True,
            agents: list[str] | None = None, where: str = "") -> str:
    """The one check every outgoing text passes before it is sent: fixes what it can, '' = send nothing."""
    orig = (text or "").strip()
    to_agent = agents is not None and not agents   # a message to an agent: no owner-name rule, no "About ..." label
    t = orig if to_agent else strip_name(orig).strip()
    if check_claims and t and config.get("behaviour.fact_check", True):
        from .brain import unsupported_claim
        ev = list(evidence or [])
        parts = [p for p in _SENT_SPLIT.split(t) if p.strip()]
        kept = [p for p in parts if not unsupported_claim(p, ev)]
        if len(kept) != len(parts):
            db.audit("enforce", "presend_claims_removed",
                     f"{where}: {len(parts) - len(kept)} unsupported sentence(s) removed from {orig[:200]!r}")
            t = " ".join(kept).strip() if "\n" not in t else "\n".join(kept).strip()
    if RAW_ERROR_RX.search(t):
        # an internal error never reaches the owner verbatim (FAILURE-CATALOG F7: "error_max_turns", tracebacks)
        db.audit("enforce", "presend_raw_error", f"{where}: {orig[:200]!r}")
        t = RAW_ERROR_TEXT
    if is_bare(t):
        if orig:
            db.audit("enforce", "presend_dropped", f"{where}: {orig[:200]!r}")
        return ""
    if not to_agent:
        t = with_context(t, agents or (current().on_behalf if current() else []))
    if t != orig:
        db.audit("enforce", "presend_fixed", f"{where}: {orig[:150]!r} -> {t[:150]!r}")
    return t


# ---------- 5. the owner's "only these agents" rule ----------
AGENT_ONLY_KV = "owner_agent_only"


class AgentNotAllowed(RuntimeError):
    pass


def agent_only() -> list[str]:
    r = db.kv_get(AGENT_ONLY_KV) or {}
    return [a for a in (r.get("agents") or []) if a]


def set_agent_only(agents: list[str] | str | None) -> str:
    """Set (or clear with [] / 'clear') the rule. Only from a live owner turn: a background turn can't loosen it."""
    if not may_deliver() or _FLUSHING.get():
        db.audit("enforce", "agent_only_refused", f"not an owner turn: {agents!r}")
        return "ERROR: only the owner's own message can change the 'only these agents' rule"
    if isinstance(agents, str):
        agents = [] if agents.strip().lower() in ("", "clear", "off", "none") else \
            [a.strip() for a in re.split(r"[,\s]+", agents) if a.strip()]
    agents = list(agents or [])
    db.kv_set(AGENT_ONLY_KV, {"agents": agents, "set": time.time()} if agents else None)
    db.audit("enforce", "agent_only", ",".join(agents) or "cleared")
    return f"only these agents may run: {', '.join(agents)}" if agents else "the 'only these agents' rule is cleared"


def check_agent_start(project: str, wid: str = "") -> None:
    allow = {a.lower() for a in agent_only()}
    if not allow:
        return
    if (project or "").lower() in allow or (wid or "").lower() in allow:
        return
    db.audit("enforce", "agent_start_blocked", f"{wid} {project}: rule allows only {sorted(allow)}")
    raise AgentNotAllowed(f"{project or wid} can't start: the owner's rule allows only these agents: "
                          f"{', '.join(sorted(allow))}")
