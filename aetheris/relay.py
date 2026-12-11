"""Worker -> owner relays. Worker text (ask_human questions, tell_owner notes) never goes to the owner's DM: it is
INPUT for the main conversation (bot.report_to_main), which writes the one DM in its own words. sanitize() strips
the scaffolding workers like to add ("[project]" tags, "Pending question for X" headers, Discord thread links,
"Options:" / "Recommendation:" labels) before the main context reads it."""
from __future__ import annotations

import logging
import re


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
