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


VERIFY_PROMPT = (
    "({name}) Your DONE covers your task, not necessarily the whole project. Before anything is archived, verify the "
    "ENTIRE project now: every item of HANDOFF / PLAN / TODO / LOOSE-ENDS closed; releases published where the "
    "project ships any; deploys live and answering (check them); CI green; no OWNER-ONLY items open; nothing "
    "promised left for later. Fix whatever is not finished. Only when all of it is true, reply with one line starting "
    "PROJECT-DONE: followed by the evidence for each point (commits, release tags, URLs and what they answered). If "
    "anything is left, keep working on it instead.")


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
    t = (text or "").strip()
    return bool(YES_RX.search(t)) and not NO_RX.search(t)


def open_requests(now: float | None = None) -> dict:
    """Projects the owner was asked "Do you approve this as done?" about and hasn't answered: key -> request."""
    now = now or time.time()
    win = float(config.get("runstate.approval_open_days") or 14) * 86400
    return {k: v for k, v in (db.kv_get(KV_REQUESTED, {}) or {}).items()
            if v.get("open") and now - float(v.get("at") or 0) < win}


def _names(key: str) -> set[str]:
    return {n.lower() for n in (key, threads.title(key)) if n}


def approve_from_owner_turn(project: str, status: str = "") -> int:
    """The brain's approve_done. Only inside a live owner turn whose message says yes, and only for a project the
    owner was actually asked about (an open approval request for that same project). When several are open, the
    owner's message must name the project. The owner's words are kept with the approval."""
    from . import enforce
    key = threads.canonical(project)
    st = enforce.current()
    if st is None or not st.owner:
        raise NotApproved(f"only {config.OWNER}'s own message can approve archiving a project")
    if not owner_says_yes(st.text):
        raise NotApproved(f"{config.OWNER}'s message does not say yes to archiving it: {st.text[:200]!r}")
    opened = open_requests()
    if key not in opened:
        raise NotApproved(f"{config.OWNER} was not asked about {key}: there is no open 'Do you approve this as "
                          f"done?' for it (open: {', '.join(sorted(opened)) or 'none'}). A yes only approves the "
                          "project it answered.")
    low = st.text.lower()
    if len(opened) > 1 and not any(re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", low) for n in _names(key)):
        raise NotApproved(f"several approvals are open ({', '.join(sorted(opened))}) and {config.OWNER}'s message "
                          f"doesn't name {key}: ask which one")
    aid = record(key, "owner", st.text, status or opened[key].get("status", ""))
    req = db.kv_get(KV_REQUESTED, {}) or {}
    if key in req:
        req[key]["open"] = False
        req[key]["answered"] = time.time()
        db.kv_set(KV_REQUESTED, req)
    return aid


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
