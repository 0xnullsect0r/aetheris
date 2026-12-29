"""Archive approvals: a project is archived only when the WHOLE project is done and the owner said so.

The path (enforced here and in proactive.mark_project, the one place a project becomes archived):
  1. an agent's DONE means its task: the loop sends it the whole-project verification prompt (VERIFY_PROMPT);
  2. it answers with a line starting PROJECT-DONE: and the evidence (HANDOFF/PLAN closed, releases, deploys, live
     checks, no OWNER-ONLY items open), and the automatic repo check passes;
  3. request() hands the main conversation the project's final status, to ask the owner in its own words
     "Do you approve this as done?" (agents never ask the owner themselves); the agent keeps working meanwhile;
  4. only the owner's explicit yes records an approval (record(): who, when, the owner's text) — from a live owner
     turn (the brain's workers action=approve_done, which quotes the owner's message) or the owner's own archive
     button in the app;
  5. mark_project(state=done) consumes that approval; without one it raises NotApproved (a clear error), whoever
     asks: the loop, the limbo rule, the brain, triage.
"""
from __future__ import annotations

import re
import time

from . import config, db, threads

KV_REQUESTED = "archive_approval_requested"   # key -> {"at", "sig"}: asked once per final status
PROJECT_DONE_RX = re.compile(r"(^|\n)\W*PROJECT[- ]DONE\s*:", re.I)
YES_RX = re.compile(r"\b(yes|yep|yeah|approve[sd]?|approved|confirm(?:ed)?|ok(?:ay)?|archive it|mark it done|"
                    r"it'?s done|go ahead|sure)\b", re.I)
NO_RX = re.compile(r"\b(no|not yet|don'?t|do not|wait|hold on|keep (?:it )?open)\b", re.I)


class NotApproved(PermissionError):
    """Archiving refused: no recorded approval from the owner for this project."""


class RestoreRefused(PermissionError):
    """Restoring an archived project refused: only the owner restores one (their message, their app action)."""


VERIFY_PROMPT = (
    "({name}) Your DONE covers your task, not necessarily the whole project. Before anything is archived, verify the "
    "ENTIRE project now: every item of HANDOFF / PLAN / TODO / LOOSE-ENDS closed; releases published where the "
    "project ships any; deploys live and answering (check them); CI green; no OWNER-ONLY items open; nothing "
    "promised left for later. Fix whatever is not finished. Only when all of it is true, reply with one line starting "
    "PROJECT-DONE: followed by the evidence for each point (commits, release tags, URLs and what they answered). If "
    "anything is left, keep working on it instead.")


def checklist(project: str, result: str, evidence: str = "") -> dict:
    """The recorded done checklist (the repo check already passed when this runs: clean, pushed, CI, live URL):
    the agent's final report names nothing left, and no promise of this project is still open."""
    from . import runstate
    key = threads.canonical(project)
    left = runstate.open_items("", result or "")
    promises = db.one("SELECT COUNT(*) n FROM promises WHERE status='open' AND (project=? OR project=?)",
                      key, threads.title(key))
    return {f"repo clean, pushed, CI green{' and live' if 'live URL' in (evidence or '') else ''} "
            f"({evidence or 'checked'})": True,
            "the final report names nothing left": not left,
            "no open promises": not (promises and promises["n"])}


def final_status(project: str, result: str, check: dict) -> str:
    lines = "; ".join(("✓ " if ok else "✗ ") + c for c, ok in check.items())
    tail = " ".join((result or "").split())[-900:]
    return f"{tail} [checklist: {lines}]"


def gap_message(gaps: list[str], result: str) -> str:
    from . import runstate
    items = runstate.open_items("", result or "")
    return (f"({config.NAME}) Your DONE was checked and these are not closed yet: " + "; ".join(gaps)
            + (". Open in your report: " + "; ".join(items) if items else "")
            + ". Close them (or keep any open promise), then reply with one line starting DONE: and the evidence.")


def verify_prompt() -> str:
    return VERIFY_PROMPT.format(name=config.NAME)


def project_done_claimed(result: str) -> bool:
    return bool(PROJECT_DONE_RX.search(result or ""))


def record(project: str, by: str, text: str, status: str = "") -> int:
    """The owner's explicit approval of the whole project as done. -> the approval id."""
    key = threads.canonical(project)
    if not (text or "").strip():
        raise NotApproved("an approval needs the owner's own words")
    db.ex("INSERT INTO archive_approvals(project, approved_by, approved_at, text, status) VALUES(?,?,?,?,?)",
          key, by, time.time(), text.strip()[:2000], (status or "")[:2000])
    r = db.one("SELECT max(id) id FROM archive_approvals WHERE project=?", key)
    db.audit(by, "archive_approved", f"{key}: {text.strip()[:300]}")
    return int(r["id"])


def pending_approval(project: str):
    """The newest unused approval of this project (row) or None."""
    return db.one("SELECT * FROM archive_approvals WHERE project=? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
                  threads.canonical(project))


def consume(project: str) -> dict:
    """Use the project's approval for an archive; raises NotApproved without one."""
    r = pending_approval(project)
    if r is None:
        raise NotApproved(f"{threads.canonical(project)} can't be archived: {config.OWNER} has not approved the whole "
                          "project as done (no approval recorded). Verify the whole project, give "
                          f"{config.OWNER} its final status and ask 'Do you approve this as done?'; archive only after "
                          f"their explicit yes (workers action=approve_done in that owner turn).")
    db.ex("UPDATE archive_approvals SET used_at=? WHERE id=?", time.time(), r["id"])
    return dict(r)


def owner_says_yes(text: str) -> bool:
    """A short reply that is a yes as a whole ("yes", "ok, approve it"), with no no-word."""
    t = (text or "").strip()
    return bool(YES_RX.search(t)) and not NO_RX.search(t)


ARCHIVE_VERB_RX = re.compile(r"\b(archive[sd]?|approve[sd]?|mark (?:it |them )?(?:as )?done|close (?:it|them|out)|"
                             r"(?:it'?s|is|are) (?:done|finished)|go ahead|yes|yep|yeah|that'?s (?:fine|good|ok)|"
                             r"fine|good|sounds good|ok(?:ay)?|sure|do it|ship it|lgtm)\b", re.I)
CLAUSE_NO_RX = re.compile(r"\b(don'?t|do not|not yet|never|hold off|keep (?:\w+ ){0,4}open|wait (?:on|for|with)|"
                          r"not (?:archive|done)|leave (?:\w+ ){0,3}open)\b", re.I)
OTHERS_RX = re.compile(r"\b(the others|the rest|all of them|all five|all (?:those|these|of those))\b", re.I)


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[-_/]+", " ", (t or "").lower()).split())


def _clauses(text: str) -> list[str]:
    return [c for c in re.split(r"(?<=[.!?;])\s+|\n+", text or "") if c.strip()]


def approves(text: str, project: str, others: set | None = None) -> bool:
    """Does the owner's message approve archiving THIS project? Judged per clause that names it (its key or title,
    hyphens read as spaces): the clause has an archive/approve word ("go ahead and archive X", "you can archive X",
    "yes, archive X") and no negation of its own; a hedge about another project elsewhere doesn't count against it.
    "the others"/"the rest" in an approving clause covers `others` (projects asked about, or named earlier)."""
    key = threads.canonical(project)
    names = {_norm(key), _norm(threads.title(key))} - {""}
    for c in _clauses(text):
        nc = _norm(c)
        named = any(re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", nc) for n in names)
        if not named and not (others and key in others and OTHERS_RX.search(c)):
            continue
        if ARCHIVE_VERB_RX.search(c) and not CLAUSE_NO_RX.search(c) and not c.rstrip().endswith("?"):
            return True
    return False


def intent_yes(text: str) -> bool:
    """A reply whose clear intent is yes to the one pending question (rule-based, no model): some clause says
    yes/fine/go ahead/close it and no clause says no/not yet/wait/keep it open. Anything mixed is ambiguous:
    ask again, never guess."""
    cl = _clauses(text)
    return any(ARCHIVE_VERB_RX.search(c) and not c.rstrip().endswith("?") for c in cl) and not any(CLAUSE_NO_RX.search(c) or
                                                                  re.match(r"\W*no\b", c, re.I) for c in cl)


def open_requests(now: float | None = None) -> dict:
    """Projects the owner was asked "Do you approve this as done?" about and hasn't answered: key -> request."""
    now = now or time.time()
    win = float(config.get("runstate.approval_open_days") or 14) * 86400
    return {k: v for k, v in (db.kv_get(KV_REQUESTED, {}) or {}).items()
            if v.get("open") and now - float(v.get("at") or 0) < win}


def _names(key: str) -> set[str]:
    return {n.lower() for n in (key, threads.title(key)) if n}


KV_LAST_OWNER = "owner_last_message"   # key -> {"text", "at"}: the owner's previous message per conversation


def note_owner_message(key: str, text: str) -> None:
    """Remember the owner's message (enforce.turn calls it for owner turns): the next turn may need it when the
    brain's reply in between asked the approval question."""
    m = db.kv_get(KV_LAST_OWNER, {}) or {}
    m[key] = {"text": (text or "")[:4000], "at": time.time()}
    db.kv_set(KV_LAST_OWNER, m)


def approve_from_owner_turn(project: str, status: str = "") -> int:
    """The brain's approve_done, only inside a live owner turn. The owner's current message (or their message just
    before it in the same conversation, within approval_prev_minutes) must approve THIS project: it names it in an
    approving clause, or says "the others"/"the rest" while it was asked about, or is a bare yes while exactly this
    project's approval question is open. Their words are kept with the approval."""
    from . import enforce
    key = threads.canonical(project)
    st = enforce.current()
    if st is None or not st.owner:
        raise NotApproved(f"only {config.OWNER}'s own message can approve archiving a project")
    opened = open_requests()
    texts = [st.text]
    prev = (db.kv_get(KV_LAST_OWNER, {}) or {}).get(st.key) or {}
    if prev.get("text") and prev.get("text") != st.text and \
            time.time() - float(prev.get("at") or 0) < float(config.get("runstate.approval_prev_minutes") or 30) * 60:
        texts.append(prev["text"])
    for t in texts:
        if approves(t, key, set(opened)) or (key in opened and len(opened) == 1 and intent_yes(t)):
            aid = record(key, "owner", t, status or (opened.get(key) or {}).get("status", ""))
            req = db.kv_get(KV_REQUESTED, {}) or {}
            if key in req:
                req[key]["open"] = False
                req[key]["answered"] = time.time()
                db.kv_set(KV_REQUESTED, req)
            return aid
    raise NotApproved(f"{config.OWNER}'s message doesn't approve archiving {key}: name it with archive/approve "
                      f"(e.g. 'archive {threads.title(key)}'), or answer its open 'Do you approve this as done?' with "
                      "yes. Open questions: " + (", ".join(sorted(opened)) or "none"))


GRANT_RX = re.compile(r"\b(permission to archive|may archive|allowed to archive|can archive)\b", re.I)


def delegation(now: float | None = None):
    """A live owner grant letting the brain archive projects it finds done: an active memory of kind grant whose
    text says "permission to archive" / "may archive", not expired (end_ts). -> the memory row or None."""
    now = now or time.time()
    for r in db.q("SELECT id, text, start_ts, end_ts FROM memories WHERE kind='grant' AND active=1 ORDER BY id DESC"):
        if GRANT_RX.search(r["text"] or "") and (not r["end_ts"] or r["end_ts"] > now) and \
                (not r["start_ts"] or r["start_ts"] <= now):
            return r
    return None


async def approve_delegated(project: str, status: str = "", now: float | None = None) -> int:
    """Under the owner's delegation grant: archive approval for a project whose done checklist passes (the repo
    check, nothing left in its agent's final report, no open promise), recorded with the grant as the approval.
    Raises NotApproved otherwise."""
    from . import limbo
    now = now or time.time()
    g = delegation(now)
    if g is None:
        raise NotApproved(f"no live delegation from {config.OWNER} to archive projects")
    key = threads.canonical(project)
    rows = [r for r in db.q("SELECT * FROM workers ORDER BY created DESC") if threads.canonical(r["project"] or "") == key]
    if not rows:
        raise NotApproved(f"{key} has no agent record to verify")
    r = rows[0]
    raw = r["last_result"] or ""
    from .workers import manager
    w = manager.get_or_load(r["id"]) if hasattr(manager, "get_or_load") else manager.get(r["id"])
    host = limbo.agent_host(w) if w is not None else None
    verdict, reasons, ev = await limbo.verify(r["cwd"], key, raw, now, host)
    if verdict != "pass":
        raise NotApproved(f"{key} is not verified done ({verdict}: {'; '.join(reasons) or 'check inconclusive'})")
    check = checklist(key, raw, ev)
    gaps = [c for c, ok in check.items() if not ok]
    if gaps:
        raise NotApproved(f"{key}'s checklist has gaps: {'; '.join(gaps)}")
    return record(key, f"{config.NAME} (delegated by {config.OWNER}, memory #{g['id']})",
                  f"Delegation: {g['text']}", status or final_status(key, raw, check))


def standing_one_time() -> str | None:
    """The owner's standing instruction to archive verified one-time jobs: config runstate.one_time_standing_archive
    (their words) or a live delegation grant. -> the instruction text, or None."""
    t = config.get("runstate.one_time_standing_archive")
    if t:
        return t if isinstance(t, str) else "archive one-time jobs once verified done"
    g = delegation()
    return g["text"] if g else None


def record_standing(project: str, status: str = "") -> int:
    from . import verdict
    key = threads.canonical(project)
    if verdict.kind_of(key) != "one-time":
        raise NotApproved(f"{key} isn't a one-time job: the standing instruction covers only those")
    t = standing_one_time()
    if not t:
        raise NotApproved(f"no standing instruction from {config.OWNER} to archive verified one-time jobs")
    return record(key, f"{config.OWNER} (standing instruction)", f"Standing instruction: {t}", status)


def request(project: str, status: str, sig: str, bot=None) -> bool:
    """Ask the owner (through the main conversation, in its own words) to approve the whole project as done, once
    per final status. -> True if asked now."""
    key = threads.canonical(project)
    req = db.kv_get(KV_REQUESTED, {}) or {}
    if (req.get(key) or {}).get("sig") == sig:
        return False
    req[key] = {"at": time.time(), "sig": sig, "open": True, "status": status[:1500]}
    db.kv_set(KV_REQUESTED, req)
    text = (f"{threads.title(key)} reports the WHOLE project done and the automatic check passed. Final status: "
            f"{status[:1500]}\nAsk {config.OWNER} in your own words, with this status: 'Do you approve this as "
            f"done?' Archive it only after their explicit yes (workers action=approve_done project={key}). Its agent "
            "keeps working meanwhile.")
    db.audit("aetheris", "archive_approval_requested", f"{key}: {status[:300]}")
    if bot is None:
        try:
            from .brain import brain
            bot = getattr(brain, "bot", None)
        except Exception:
            bot = None
    if bot is not None and hasattr(bot, "report_to_main"):
        import asyncio
        try:
            asyncio.get_running_loop().create_task(bot.report_to_main(text, "normal"))
        except RuntimeError:
            pass
    return True
