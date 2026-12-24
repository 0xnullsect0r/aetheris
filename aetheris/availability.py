"""Memory with lifetimes, and the availability engine that decides how the assistant may reach its owner.

Modes, loudest first: dm > queue (hold until later) > silent. There is no 'voice' mode: the owner is never invited to
or called in the voice channel (live voice happens only when they join it themselves); a stored 'voice' directive
is read as 'dm'. Most specific wins: an active one-off directive beats a recurring one, which beats the default (dm).
Ties go to the most recently created directive.
"""
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from dateutil import parser as dtparser
from dateutil.rrule import rrulestr

from . import config, db

MODES = ("dm", "queue", "silent")
URGENCIES = ("low", "normal", "urgent", "critical")


def now() -> datetime:
    return datetime.now(config.TZ)


def parse_time(s: str | None) -> float | None:
    if not s:
        return None
    dt = dtparser.parse(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.TZ)
    return dt.timestamp()


def fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    d = datetime.fromtimestamp(ts, config.TZ)
    today = now().date()
    if d.date() == today:
        return d.strftime("%-I:%M %p")
    return d.strftime("%a %b %-d %-I:%M %p")


# ---------- memory ----------

def remember(kind: str, text: str, expires_ts: float | None = None, source: str = "") -> int:
    mid = db.ex("INSERT INTO memories(kind,text,end_ts,created,source) VALUES(?,?,?,?,?)",
                kind, text, expires_ts, time.time(), source)
    db.audit("aetheris", "remember", f"#{mid} {kind}: {text}")
    return mid


# "the next couple of hours", "a while", "for now": no real end time. Unavailability with a vague duration lasts
# until the owner says they are back (a guessed end let held messages through while they were still away).
VAGUE_RX = re.compile(r"\b(couple|few|several|some (?:time|hours?)|a while|a bit|for now|for a bit|until later|"
                      r"later today|rest of the (?:day|evening|night)|tonight|maybe|or so|ish)\b", re.I)
BACK_RX = re.compile(r"^\W*(?:ok(?:ay)?[,!. ]+|hey[,!. ]+)?(?:i'?m|i am|im)?\s*(?:back|here again|available again|"
                     r"free now)(?:\s+(?:now|again|home|online))?\s*(?:[,.!?;:\u2014-].*)?$", re.I | re.S)


def vague(text: str) -> bool:
    return bool(VAGUE_RX.search(text or ""))


def owner_back(text: str) -> list[int]:
    """The owner said they are back ("I'm back", "back now"): end the open-ended unavailability directives (queue or
    silent, no end time, not recurring). -> ended ids."""
    if not BACK_RX.match(text or ""):
        return []
    ended = []
    for r in db.q("SELECT id FROM memories WHERE kind='directive' AND active=1 AND mode IN ('queue','silent') "
                  "AND end_ts IS NULL AND (rrule IS NULL OR rrule='')"):
        db.ex("UPDATE memories SET active=0 WHERE id=?", r["id"])
        ended.append(r["id"])
    if ended:
        db.audit("aetheris", "owner_back", f"ended directive(s) {ended}: {text[:120]}")
    return ended


def add_directive(mode: str, text: str, start_ts=None, end_ts=None, rrule=None, duration_min=None,
                  break_through="none", source="") -> int:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode in ("queue", "silent") and end_ts and not rrule and vague(text):
        end_ts = None             # vague duration: until the owner says they're back, never a guessed end
        text = (text.rstrip(". ") + " (until you say you're back)")[:500]
    if rrule:
        rrulestr(rrule, dtstart=datetime.fromtimestamp(start_ts or time.time(), config.TZ))  # validate
        if not duration_min:
            raise ValueError("recurring directives need duration_minutes")
    mid = db.ex(
        "INSERT INTO memories(kind,text,mode,start_ts,end_ts,rrule,duration_min,break_through,created,source)"
        " VALUES('directive',?,?,?,?,?,?,?,?,?)",
        text, mode, start_ts, end_ts, rrule, duration_min, break_through or "none", time.time(), source)
    db.audit("aetheris", "directive", f"#{mid} {mode}: {text}")
    return mid


def forget(mid: int) -> bool:
    r = db.one("SELECT id FROM memories WHERE id=? AND active=1", mid)
    if not r:
        return False
    db.ex("UPDATE memories SET active=0 WHERE id=?", mid)
    db.audit("aetheris", "forget", f"#{mid}")
    return True


def active_memories(kind: str | None = None) -> list:
    rows = db.q("SELECT * FROM memories WHERE active=1 ORDER BY id")
    t = time.time()
    out = []
    for r in rows:
        if r["end_ts"] and r["end_ts"] < t and not r["rrule"]:
            continue
        if kind and r["kind"] != kind:
            continue
        out.append(r)
    return out


def _age(r) -> str:
    """Facts/notes carry their age so stale ones read as such (self-correction pattern stale_memory: a remembered
    state was repeated as current). Only shown from a day old."""
    try:
        if r["kind"] not in ("fact", "note") or not r["created"]:
            return ""
    except (KeyError, IndexError):
        return ""
    d = int((time.time() - r["created"]) / 86400)
    return f" (saved {d}d ago; re-check before stating it as current)" if d >= 1 else ""


def describe(r) -> str:
    if r["kind"] != "directive":
        exp = f" (until {fmt_ts(r['end_ts'])})" if r["end_ts"] else ""
        return f"#{r['id']} [{r['kind']}] {r['text']}{exp}{_age(r)}"
    when = ""
    if r["rrule"]:
        when = f"recurring {r['rrule']} for {r['duration_min']} min"
    else:
        a = fmt_ts(r["start_ts"]) if r["start_ts"] else "now"
        b = fmt_ts(r["end_ts"]) if r["end_ts"] else "until revoked"
        when = f"{a} → {b}"
    bt = f", lets {r['break_through']} through" if r["break_through"] and r["break_through"] != "none" else ""
    return f"#{r['id']} [{r['mode']}] {r['text']} ({when}{bt})"


# ---------- availability ----------

@dataclass
class Availability:
    mode: str
    directive_id: int | None
    reason: str
    break_through: str
    until: float | None

    def line(self) -> str:
        if self.directive_id is None:
            return "default: DM"
        u = f" until {fmt_ts(self.until)}" if self.until else ""
        bt = f"; {self.break_through} can break through" if self.break_through != "none" else ""
        return f"{self.mode}{u} — {self.reason} (#{self.directive_id}{bt})"


def _recurring_window(r, at: datetime) -> tuple[float, float] | None:
    start = datetime.fromtimestamp(r["start_ts"] or r["created"], config.TZ)
    rule = rrulestr(r["rrule"], dtstart=start)
    occ = rule.before(at, inc=True)
    if occ is None:
        return None
    end = occ + timedelta(minutes=r["duration_min"] or 0)
    if occ <= at < end:
        if r["end_ts"] and occ.timestamp() > r["end_ts"]:
            return None
        return occ.timestamp(), end.timestamp()
    return None


def current(at: datetime | None = None) -> Availability:
    at = at or now()
    ts = at.timestamp()
    oneoff, recurring = [], []
    for r in db.q("SELECT * FROM memories WHERE active=1 AND kind='directive'"):
        if r["rrule"]:
            w = _recurring_window(r, at)
            if w:
                recurring.append((r, w[1]))
        else:
            s = r["start_ts"] or r["created"]
            e = r["end_ts"]
            if s <= ts and (e is None or ts < e):
                oneoff.append((r, e))
    pick = None
    for group in (oneoff, recurring):
        if group:
            pick = max(group, key=lambda x: x[0]["created"])
            break
    if not pick:
        return Availability("dm", None, "default", "none", None)
    r, until = pick
    return Availability(normal_mode(r["mode"]), r["id"], r["text"], r["break_through"] or "none", until)


def route(urgency: str, av: Availability | None = None) -> str:
    """Return how to deliver: 'dm' (DM), 'post' (thread or silent DM, no ping) or 'queue'. Never 'voice'."""
    av = av or current()
    u = URGENCIES.index(urgency) if urgency in URGENCIES else 1
    bt = {"none": 99, "urgent": 2, "critical": 3}.get(av.break_through, 99)
    breaks = u >= bt
    mode = normal_mode(av.mode)
    if mode == "dm":
        return "dm" if u >= 1 else "post"
    if mode == "queue":
        return "dm" if breaks else "queue"
    # silent
    return "dm" if breaks else "queue"


def normal_mode(mode: str | None) -> str:
    """'voice' (removed) and unknown modes read as 'dm'."""
    return mode if mode in MODES else "dm"


def expire_directives() -> list:
    """Deactivate finished one-off directives and memories. Returns the directive rows that just ended."""
    t = time.time()
    ended = db.q("SELECT * FROM memories WHERE active=1 AND end_ts IS NOT NULL AND end_ts < ? AND rrule IS NULL", t)
    for r in ended:
        db.ex("UPDATE memories SET active=0 WHERE id=?", r["id"])
    return [r for r in ended if r["kind"] == "directive"]
