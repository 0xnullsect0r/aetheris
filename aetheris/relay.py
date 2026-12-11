"""Worker -> owner relays. Worker text (ask_human questions, tell_owner notes) is never forwarded raw to the owner's
DM: sanitize() strips the scaffolding workers like to add ("[project]" tags, "Pending question for X" headers,
Discord thread links, "Options:" / "Recommendation:" labels), then rewrite() has the assistant say it in its own
voice as one natural, concise DM (one clear question, any recommendation woven in). If the model is unavailable
(budget, network) the sanitized text is used, so delivery never depends on the rewrite."""
from __future__ import annotations

import logging
import re

from . import config, llm

log = logging.getLogger("aetheris.relay")

_LINK = re.compile(r"<?https?://(?:[\w-]+\.)*discord(?:app)?\.com/channels/[\w/]+>?", re.IGNORECASE)
_CHAN_MENTION = re.compile(r"<#\d+>")
_TAG = re.compile(r"^\s*(?:\*\*)?\[[^\]\n]{1,60}\](?:\*\*)?\s*:?\s*")  # "[project] ..." / "**[x]** ..."
_EMOJI_LEAD = re.compile(r"^\s*(?:[❓⏰📣❗⚠️🔔📌]️?\s*)+")
_HEAD = (r"\s*(?:#+\s*)?(?:\*\*|__)?\s*(?:pending\s+|open\s+|new\s+)?(?:question|decision|update|note|heads[- ]up)"
         r"(?:\s+(?:for|to|from)\s+[\w .'-]{1,40}?)?\s*(?:\*\*|__)?\s*")
_HEADER_LINE = re.compile(_HEAD + r"[:\-—]?\s*(?:\*\*|__)?\s*", re.IGNORECASE)        # the whole line is a header
_HEADER_PREFIX = re.compile(_HEAD + r"[:—]\s*(?:\*\*|__)?\s*", re.IGNORECASE)          # "Pending question for X: ..."
_LABEL = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*|__)?\s*(options?|choices?|recommend(?:ation|ed)?|my\s+recommendation|context|"
    r"question|background|thread|link|project|status|summary|details?)\s*(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*",
    re.IGNORECASE)
_DANGLING = re.compile(r"\s*(?:[—–-]|\||\(\s*\)|thread\s*:?)\s*$", re.IGNORECASE)


def sanitize(text: str) -> str:
    """Strip relay scaffolding from worker text; keep the substance. Idempotent."""
    s = _LINK.sub("", text or "")
    s = _CHAN_MENTION.sub("", s)
    out: list[str] = []
    for line in s.splitlines():
        orig, prev = line, None
        while prev != line:  # peel stacked decorations: "❓ **[proj] Pending question for X:** ..."
            prev = line
            line = _EMOJI_LEAD.sub("", line)
            line = _TAG.sub("", line)
            if _HEADER_LINE.fullmatch(line):
                line = ""
            else:
                m = _HEADER_PREFIX.match(line)
                if m:
                    line = line[m.end():]
            line = _LABEL.sub("", line)
        line = _DANGLING.sub("", line.rstrip())
        line = re.sub(r"\*\*\s*\*\*", "", line).strip()
        if line != orig.strip() and line[:1].islower():  # "Question: which port?" -> "Which port?"
            line = line[0].upper() + line[1:]
        if line in ("**", "__", "-", "—"):
            line = ""
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def flatten(text: str, drop: list[str] | None = None) -> str:
    """One paragraph: bullets unwrapped, lines that only repeat an answer choice dropped (they are buttons)."""
    keep = []
    for line in (text or "").splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line).strip()
        if line and line.lower().strip(" .") not in {d.lower().strip(" .") for d in drop or []}:
            keep.append(line)
    return " ".join(keep)


def enabled() -> bool:
    return bool(config.get("behaviour.rewrite_worker_relays", True))


def _system() -> str:
    o, n = config.OWNER, config.NAME
    return (f"You are {n}, {config.possessive(o)} assistant. You are writing ONE Discord DM to {o} in your own "
            f"voice, relaying something a background worker on one of {config.possessive(o)} projects sent you. "
            "Rules: plain conversational text, at most about 70 words, no headers, no labels like 'Options:' or "
            "'Recommendation:', no bracketed tags, no links, no bullet lists, no emoji, no sign-off. Mention the "
            "project naturally by name only if it helps. Do not invent facts beyond what the worker said. "
            f"Output only the message text.")


async def _rewrite(prompt: str, fallback: str) -> str:
    if not enabled():
        return fallback
    try:
        out = await llm.quick(prompt, system=_system(), max_tokens=400)
    except Exception as e:  # budget cap, network: deliver the clean text instead
        log.warning("relay rewrite failed, sending sanitized text: %s", e)
        return fallback
    out = sanitize(out)
    return out or fallback


async def question(project: str, text: str, options: list[str] | None = None) -> str:
    """The owner-facing DM for a worker question: one clear question, any recommendation woven in."""
    clean = sanitize(text)
    opts = [sanitize(o) for o in (options or []) if sanitize(o)]
    fallback = flatten(clean, drop=opts)
    fallback += f" ({' / '.join(opts)})" if opts and not all(o in fallback for o in opts) else ""
    prompt = (f"The {project} worker needs a decision from {config.OWNER}. Its question:\n{clean}\n"
              + (f"\nThe answer choices (shown to {config.OWNER} as buttons; the first is the worker's pick): "
                 + "; ".join(opts) + "\n" if opts else "")
              + f"\nAsk {config.OWNER} this as ONE clear question. If the worker recommended something, weave it "
              "in as a short clause (e.g. 'I'd go with X because Y'). Keep only the context needed to decide.")
    return await _rewrite(prompt, fallback)


async def update(project: str, text: str) -> str:
    """The owner-facing DM for a worker progress note / milestone."""
    clean = sanitize(text)
    prompt = (f"The {project} worker sent this update for {config.OWNER}:\n{clean}\n\n"
              "Tell them in one or two short sentences what happened and anything they need to do.")
    return await _rewrite(prompt, f"{project}: {flatten(clean)}" if clean else project)
