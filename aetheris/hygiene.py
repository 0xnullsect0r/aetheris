"""Chat hygiene: what a background turn (worker events, the proactive loop, fact-check retries, the audit, the
welcome-back brief) may post into the owner's conversation, and where everything else goes.

Rules (incident 2026-12-25/26: the owner's chat filled with "I have to correct my last message...", "I've
rewritten my last message...", "Archived usb-stick...", "Stuck agent: ironkey..." with no question behind them):

1. A background turn posts only when its reply carries a decision/question for the owner or a finished result,
   as ONE standalone message that says what it is about. Progress chatter ("Still no confirmation", "The send
   went through") and corrections are dropped (audited).
2. The fact-check gate never produces a visible correction about something the owner did not ask: in a
   background turn it retries silently, and a reply still unsupported (or phrased as a correction) is dropped.
3. A final "NOTHING" is honoured in code, wherever it stands on its own line.
4. System notices (archived, resumed, stuck/exited agents, raw relays) go to the app's activity feed: a `notice`
   event with source "activity", never a chat `message`.
5. Never open with the owner's name; at most one background summary DM per window (more are held and bundled).
"""
from __future__ import annotations

import contextvars
import logging
import re
import time

from . import config, db

log = logging.getLogger("aetheris.hygiene")

# True while a background turn runs (set by Brain._dispatch_turn from its where: line). Tools that write to the
# owner (notify) consult it: from a background turn they go through gate() like the turn's reply.
BACKGROUND: contextvars.ContextVar[bool] = contextvars.ContextVar("aetheris_background_turn", default=False)


def is_background(where: str | None) -> bool:
    return (where or "").lstrip().lower().startswith("background")


# ---------------------------------------------------------------- NOTHING
def _bare(line: str) -> str:
    return re.sub(r"[^a-z]", "", (line or "").lower())


def is_nothing(text: str | None) -> bool:
    """The model decided there is nothing to say: empty, or a line that is just NOTHING (any markdown/punctuation)
    as its first or last line ("Checked the four agents, all fine.\\n\\nNOTHING" counts too)."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return True
    if _bare(lines[0]) == "nothing" or _bare(lines[-1]) == "nothing":
        return True
    return bool(re.match(r"\W*NOTHING\b", text or ""))   # the decision word itself, in capitals ("NOTHING - all quiet")


# ---------------------------------------------------------------- the owner's name
def strip_name_opening(text: str | None) -> str:
    """Never start with the owner's name: "Alex, the build is done" -> "The build is done"."""
    t = text or ""
    names = {n for n in (config.OWNER, (config.OWNER or "").split(" ")[0]) if n}
    for n in sorted(names, key=len, reverse=True):
        m = re.match(rf"^\s*(?:(?:hey|hi|ok|okay|so)\s*,?\s+)?{re.escape(n)}\b\s*[,:;.!\-—–]+\s*", t, re.I)
        if m:
            rest = t[m.end():]
            return rest[:1].upper() + rest[1:]
    return t


# ---------------------------------------------------------------- corrections / meta talk about the check
CORRECTION_RX = re.compile(
    r"^\W*(?:correction\b|i got (?:that|it|this) wrong|i (?:have|need) to correct|let me correct|to correct my|"
    r"i(?:'ve| have) rewritten|i(?:'ve| have) reworded|i missed one\b|i was wrong\b|i spoke too soon|"
    r"scratch (?:that|my last)|ignore my last|update to my last|i overstated|my last (?:message|reply) (?:was|said))",
    re.I)
META_SENT_RX = re.compile(
    r"\b(?:rewritten|reworded|corrected) my (?:last|previous|earlier) (?:message|reply)|\bthe only unchecked claim\b|"
    r"\b(?:system )?fact[- ]check\b|\bto say only what i(?:'ve| have) (?:checked|verified)\b", re.I)


def is_correction(text: str | None) -> bool:
    """A reply that is about the previous reply being wrong (what the fact-check gate's retry tends to produce)."""
    t = (text or "").strip()
    return bool(CORRECTION_RX.match(t) or META_SENT_RX.search(t.split("\n", 1)[0]))


def strip_meta(text: str | None) -> str:
    """Drop sentences that talk about the fact-check or a rewrite ("I've rewritten my last message to say only what
    I've checked.") from a reply; the rest stands as it is."""
    t = text or ""
    out = []
    for para in t.split("\n"):
        sents = re.split(r"(?<=[.!?])\s+", para)
        kept = [s for s in sents if not META_SENT_RX.search(s) and not CORRECTION_RX.match(s)]
        if para.strip() and not kept:
            continue
        out.append(" ".join(kept))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# ---------------------------------------------------------------- what a background message carries
ASK_RX = re.compile(
    r"\?|\b(?:your (?:call|decision|answer|ok|okay|go-ahead|approval|input|choice)|need(?:s)? (?:you|your)|"
    r"waiting (?:on|for) you|do you want|would you (?:like|rather)|should i\b|shall i\b|want me to|"
    r"(?:approve|decide|pick|choose|confirm) (?:it|this|one|which|whether|between)|"
    r"question (?:to|for) you|asks? you\b|blocked on you|only you\b|left for you|for you to (?:do|decide|check)|"
    r"waiting on you|when (?:you can|convenient))", re.I)
RESULT_RX = re.compile(
    r"^\s*(?:\*\*)?done\b|\b(?:is|are|was|were|has been|have been|now)\s+(?:all\s+)?(?:done|finished|complete|completed|"
    r"released|shipped|published|ready|installed|merged|deployed|out|back up|fixed|live|playable|available|passing|green|online)\b|\bfinished\b|\bi have the\b|"
    r"\b(?:published|released|shipped|merged|deployed|installed|completed)\b|\bhere(?:'s| is| are) (?:the|your)\b|\b(?:report|transcript|results?|summary|answer|breakdown|review) "
    r"(?:is|are) (?:ready|in|done|here)\b|\bcame back\b|\bnow (?:works|reads|shows|runs|answers|passes)\b|"
    r"\bworks end to end\b|\bis now the latest\b|\b(?:is|are|was|were) (?:now )?fixed\b|\bwas a bug\b|"
    r"\barrived\b", re.I)
NOT_DONE_RX = re.compile(
    r"\b(?:not|isn't|aren't|wasn't|hasn't|haven't|never|no longer)\s+(?:yet\s+)?(?:been\s+)?(?:done|finished|"
    r"complete|completed|released|ready|installed|deployed|live|confirmed|verified)\b|\bnot (?:finished|done) yet\b|"
    r"\bstill (?:running|building|sending|waiting|working|in progress)\b", re.I)
# openings that lean on context the owner doesn't have ("Still no confirmation.", "The send went through.")
CONTEXT_FREE_RX = re.compile(
    r"^\W*(?:still\b|that\b|this\b|those\b|these\b|it\b|it's\b|they\b|also\b|and\b|but\b|so\b|ok\b|okay\b|update:|"
    r"the send\b|the search\b|the check\b|the list\b|as (?:promised|i said)\b|following up\b|re:|"
    r"i(?:'ve| have) checked\.|i just checked\.|just checked\b|checking\b)", re.I)


def headline(text: str | None) -> str:
    """The first sentence: what the message says it is about."""
    t = re.sub(r"[*_`#>~]+", "", (text or "").strip())
    return re.split(r"(?<=[.!?])\s+|\n", t, maxsplit=1)[0].strip()


def carries(text: str | None) -> str | None:
    """'decision' (a question or decision for the owner), 'result' (a finished result), or None (progress,
    status, chatter: not worth interrupting the owner for)."""
    t = text or ""
    if ASK_RX.search(t):
        return "decision"
    h = headline(t)
    if RESULT_RX.search(h) and not NOT_DONE_RX.search(h):
        return "result"
    return None


def standalone(text: str | None) -> bool:
    """Says what it is about without the owner knowing what the agents were doing."""
    from .app_stream import stands_alone
    return stands_alone(text) and not CONTEXT_FREE_RX.match(re.sub(r"[*_`#>~]+", "", (text or "").strip()))


def verdict(text: str | None, question: bool = False) -> tuple[str | None, str]:
    """(kind or None, why): may this background reply reach the owner's chat at all (before the window)?
    question=True: the turn carries a worker question still pending for the owner (its card shows): a decision."""
    t = (text or "").strip()
    if is_nothing(t):
        return None, "NOTHING"
    if is_correction(t):
        return None, "correction about something the owner did not ask"
    kind = "decision" if question else carries(t)
    if not kind:
        return None, "no decision, question or finished result"
    if not standalone(t):
        return None, "not standalone (leans on context the owner doesn't have)"
    return kind, ""


# ---------------------------------------------------------------- the window
def window_s() -> float:
    return 60 * float(config.get("behaviour.background_dm_window_minutes") or 30)


def _held() -> list[dict]:
    return db.kv_get("hygiene_held", []) or []


def gate(text: str | None, urgency: str = "normal", source: str = "background", question: bool = False) -> str | None:
    """A background turn's reply (or its notify): the text to post now, or None (dropped, or held for the next
    bundled summary). Audited either way. question=True (a pending worker question asked in it): it is a decision
    and goes now (the owner's answer is what the agent waits on), but still counts as this window's summary."""
    t = strip_name_opening(strip_meta(text)).strip()
    kind, why = verdict(t, question)
    if not kind:
        if not is_nothing(text):
            db.audit("aetheris", "chat_hygiene_dropped", f"{source}: {why}: {' '.join((text or '').split())[:300]}")
        return None
    hot = urgency in ("urgent", "critical") or question
    last = float((db.kv_get("hygiene_last_bg_dm", {}) or {}).get("ts") or 0)
    if not hot and time.time() - last < window_s():
        q = _held()
        if t not in [h["text"] for h in q]:
            q.append({"text": t, "kind": kind, "ts": time.time(), "source": source})
            db.kv_set("hygiene_held", q[-20:])
        db.audit("aetheris", "chat_hygiene_held", f"{source}: one summary per window: {t[:300]}")
        return None
    held = _held()
    if held:   # what was held in the window goes out with this one, as one message
        db.kv_set("hygiene_held", [])
        t = bundle([h["text"] for h in held] + [t])
    return t


def sent_now() -> None:
    """A background summary reached the owner: the window starts now."""
    db.kv_set("hygiene_last_bg_dm", {"ts": time.time()})


def take_due() -> str | None:
    """Held summaries whose window has passed, bundled as one message (or None)."""
    held = _held()
    last = float((db.kv_get("hygiene_last_bg_dm", {}) or {}).get("ts") or 0)
    if not held or time.time() - last < window_s():
        return None
    db.kv_set("hygiene_held", [])
    return bundle([h["text"] for h in held])


def restore(text: str) -> None:
    """A bundle that could not be delivered is held again (as one item)."""
    q = _held()
    q.insert(0, {"text": text, "kind": "bundle", "ts": time.time(), "source": "restore"})
    db.kv_set("hygiene_held", q[-20:])


def bundle(texts: list[str]) -> str:
    texts = [x.strip() for x in texts if x and x.strip()]
    seen: list[str] = []
    for x in texts:
        if x not in seen:
            seen.append(x)
    if len(seen) == 1:
        return seen[0]
    return f"{len(seen)} updates from your agents:\n\n" + "\n\n".join(f"• {x}" for x in seen)


# ---------------------------------------------------------------- the activity feed
def activity(text: str, level: str = "info", urgency: str = "normal", kind: str = "") -> bool:
    """A system notice (archived, resumed, stuck or exited agent, a raw relay) for the app's activity feed: a
    `notice` in main with source "activity", never a chat message. Urgent ones ask for a push. -> True when the
    app took it (False: no app, or the emit failed)."""
    from . import app_hub
    t = strip_name_opening(text).strip()
    if not t:
        return False
    data = {"text": t, "level": level, "source": "activity", "urgency": urgency}
    if kind:
        data["kind"] = kind
    if urgency in ("urgent", "critical"):
        data["push"] = True
    db.audit("aetheris", "activity", f"{kind or '-'}: {t[:400]}")
    try:
        app_hub.emit("main", "notice", data)
    except Exception:
        log.exception("activity notice failed")
        return False
    return app_hub.enabled()
