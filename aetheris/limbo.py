"""No suspended limbo (config `limbo`): every open project is RUNNING (a live agent), ARCHIVED (done, verified) or
WAITING on the owner (a recorded question / owner-only items). A project whose newest agent is idle or suspended
and which is none of these is handled by this deterministic rule on every proactive tick (and the first one after
startup):

  agent's last result says DONE      -> verify (repo clean and pushed, CI, live URL when configured; a project
                                        without a repo: the result has no follow-up left) -> pass: archive and note
                                        it in the digest; fail/inconclusive: resume it with the audit's evidence
  last result names owner-only items -> WAITING, the items stored as a pending question (relayed once); the
                                        owner's answer resumes the agent
  anything else (unfinished)         -> resume it with "continue" (after idle_minutes), at most resume_cap times
                                        per window_hours and not within cooldown_minutes of the last one; at the
                                        cap the project becomes WAITING with that reason instead of looping
Projects in limbo.exempt_projects, paused, waiting or archived are never touched. An invariant check alerts when
a project is still in limbo a tick after the rule acted (or could not act) on it, so a regression shows.

Messages to agents only state what the audit actually found (its evidence), as instructions."""
from __future__ import annotations

import logging
import re
import shlex
import time

from . import config, db, threads

log = logging.getLogger("aetheris.limbo")
KV = "limbo_state"            # key -> {"resumes": [ts], "outcome": str, "at": ts}
KV_QUESTIONS = "limbo_questions"   # qid -> {"key", "wid"}
NOTHING_NEW_RX = re.compile(r"\b(nothing (?:new|more|else|is needed|needed)|no(?:thing)? new (?:work|task)|keep (?:it |"
                            r"\w+ )?(?:active|open)|wait (?:for|on) (?:his|her|their|the owner'?s?) feedback|"
                            r"no next step)\b", re.I)
ARCHIVE_ANSWER_RX = re.compile(r"^\W*(archive|mark (it )?done|close it)\b", re.I)

DONE_RX = re.compile(r"(^|\n)\W*(done|complete|completed|finished)\b", re.I)
OWNER_RX = re.compile(r"(^|\n)\s*OWNER[- ]ONLY\s*:", re.I)
RESUME_AT_RX = re.compile(r"^\W*RESUME-AT\W*:\W*(\d{4}-\d\d-\d\d[T ]\d\d:\d\d\S*)", re.M)   # done until then (timed_pause)
DONE_LINE_RX = re.compile(r"(^|\n)\W*(?:PROJECT[- ])?DONE\s*:")   # the explicit "DONE: <evidence>" line the loop asks for, anywhere
FOLLOWUP_RX = re.compile(r"\b(next step|todo|to do|still (?:need|to)|remaining|not (?:yet|done)|pending|blocked|"
                         r"follow[- ]up|will (?:continue|finish)|in progress|wip)\b", re.I)


def cfg(key: str, default=None):
    return config.get(f"limbo.{key}", default)


def enabled() -> bool:
    return bool(cfg("enabled", True))


def exempt(key: str) -> bool:
    return key in {threads.canonical(p) for p in cfg("exempt_projects") or []}


# ---------------------------------------------------------------- pins: projects that stay open
KV_PINS = "project_pins"      # key -> {"why", "by", "ts"}


def pinned(key: str) -> bool:
    """Never archived by the rule: limbo.pinned_projects in config, or pinned at runtime (workers action=mark
    text=pin, or automatically when a project the rule archived was reopened)."""
    key = threads.canonical(key)
    return key in {threads.canonical(p) for p in cfg("pinned_projects") or []} or key in (db.kv_get(KV_PINS, {}) or {})


def pin(key: str, why: str, by: str = "owner") -> bool:
    key = threads.canonical(key)
    pins = db.kv_get(KV_PINS, {}) or {}
    if key in pins:
        return False
    pins[key] = {"why": why[:200], "by": by, "ts": time.time()}
    db.kv_set(KV_PINS, pins)
    db.audit("aetheris", "project_pin", f"{key}: {why}"[:300])
    return True


def unpin(key: str) -> bool:
    key = threads.canonical(key)
    pins = db.kv_get(KV_PINS, {}) or {}
    if pins.pop(key, None) is None:
        return False
    db.kv_set(KV_PINS, pins)
    db.audit("aetheris", "project_unpin", key)
    return True


def pins() -> dict:
    out = {threads.canonical(p): {"why": "config limbo.pinned_projects", "by": "config"}
           for p in cfg("pinned_projects") or []}
    return {**out, **(db.kv_get(KV_PINS, {}) or {})}


def reset(key: str) -> None:
    """A fresh start for the project (the owner answered, reopened or resumed it): no resumes counted, and the
    rule's last outcome forgotten (a stale "archived" made the invariant report limbo after a reopen)."""
    st = _state()
    if key in st:
        st[key]["resumes"] = []
        st[key].pop("outcome", None)
        st[key].pop("prev", None)
        st[key].pop("standby_ack", None)
        _save(st)


def pending_question(key: str) -> str | None:
    """A pending owner question that belongs to this project (raised by the rule, or by one of its agents), or a
    settled repeat: the same question was answered within limbo.repeat_window_hours, that answer already reached
    its agent, and the agent's result hasn't changed since (so nothing new is asked; see settled())."""
    qid = _really_pending(key)
    return qid or settled(key)


def _really_pending(key: str) -> str | None:
    qs = db.kv_get(KV_QUESTIONS, {}) or {}
    for qid, q in qs.items():
        if q.get("key") == key:
            r = db.one("SELECT status FROM questions WHERE id=?", qid)
            if r and r["status"] == "pending":
                return qid
    wids = [r["id"] for r in db.q("SELECT id, project FROM workers") if threads.canonical(r["project"]) == key]
    for wid in wids:
        r = db.one("SELECT id FROM questions WHERE worker_id=? AND status='pending'", wid)
        if r:
            return r["id"]
    return None


def answered_undelivered(key: str) -> str | None:
    """A question raised for this project that is answered but whose answer answered_questions hasn't handled yet
    (it goes to the agent this tick): the project is not idle with no next step."""
    for qid, q in (db.kv_get(KV_QUESTIONS, {}) or {}).items():
        if q.get("key") == key:
            r = db.one("SELECT status FROM questions WHERE id=?", qid)
            if r and r["status"] == "answered":
                return qid
    return None


def just_delivered(key: str, now: float, within: float) -> bool:
    """An answer to one of this project's questions was given to its agent within the last `within` seconds."""
    return any(d.get("key") == key and now - float(d.get("at") or 0) < within
               for d in db.kv_get(KV_DELIVERED, []) or [])


def archived(key: str) -> bool:
    return ((db.kv_get("project_state", {}) or {}).get(threads.canonical(key)) or {}).get("state") == "done"


def question_project(qid: str, worker_id: str | None = None) -> str | None:
    """The project a question belongs to: the one the rule raised it for, else its worker's."""
    q = (db.kv_get(KV_QUESTIONS, {}) or {}).get(qid) or (db.kv_get(KV_ASKED, {}) or {}).get(qid)
    if q and q.get("key"):
        return q["key"]
    if worker_id is None:
        r = db.one("SELECT worker_id FROM questions WHERE id=?", qid)
        worker_id = r["worker_id"] if r else None
    r = db.one("SELECT project FROM workers WHERE id=?", worker_id) if worker_id else None
    return threads.canonical(r["project"]) if r and r["project"] else None


def cancel_questions(key: str, why: str = "its project was archived") -> list[str]:
    """Cancel every pending question of this project (raised by the rule for it, or by one of its agents): status
    cancelled, its app card closed, no more reminders. Guest approvals are left to their own flow. -> the ids."""
    key = threads.canonical(key)
    qids = []
    for r in db.q("SELECT id, worker_id FROM questions WHERE status='pending' AND COALESCE(by_guest,0)=0"):
        if question_project(r["id"], r["worker_id"]) == key:
            qids.append(r["id"])
    if not qids:
        return []
    from . import api
    now = time.time()
    for qid in qids:
        db.ex("UPDATE questions SET status='cancelled', answered=? WHERE id=? AND status='pending'", now, qid)
        try:
            api.close_question_card(qid, f"cancelled: {why}")
        except Exception:
            log.exception("limbo: closing the card of %s failed", qid)
    qs = db.kv_get(KV_QUESTIONS, {}) or {}
    if [qs.pop(qid) for qid in qids if qid in qs]:
        db.kv_set(KV_QUESTIONS, qs)
    db.audit("aetheris", "questions_cancelled", f"{key}: {', '.join(qids)} ({why})"[:400])
    return qids


KV_TOLD = "limbo_waiting_told"      # [qid]: questions the owner was alerted about (waiting / cap)


def tell_once(qid: str) -> bool:
    """Alert the owner about this question only if it is new to them: not a suppressed repeat (already answered or
    cancelled) and not alerted before."""
    r = db.one("SELECT status FROM questions WHERE id=?", qid)
    if r is not None and r["status"] != "pending":
        return False
    told = db.kv_get(KV_TOLD, []) or []
    if qid in told:
        return False
    db.kv_set(KV_TOLD, (told + [qid])[-300:])
    return True


# ---------------------------------------------------------------- classification (pure)
def classify(result: str) -> str:
    """done | owner | unfinished, from the agent's last result."""
    from .proactive import WAITING_RX
    text = (result or "").strip()
    if OWNER_RX.search(text) or WAITING_RX.search(text[-800:]):
        return "owner"
    if DONE_RX.search(text[:400]) or DONE_LINE_RX.search(text):
        return "done"
    return "unfinished"


def owner_items(result: str) -> str:
    """The owner-only items the agent listed (from an OWNER-ONLY: line on, else the tail mentioning the owner)."""
    text = (result or "").strip()
    m = OWNER_RX.search(text)
    if m:
        return text[m.end():].strip()[:800]
    return text[-800:]


# ---------------------------------------------------------------- verification
EVIDENCE_CMD = (
    "cd {q} 2>/dev/null || {{ echo repo=missing; exit 0; }}; "
    "git rev-parse --git-dir >/dev/null 2>&1 || {{ echo repo=none; exit 0; }}; echo repo=git; "
    "echo head_ts=$(git log -1 --format=%ct 2>/dev/null); "
    "echo head=$(git log -1 --format='%h %s' 2>/dev/null | cut -c1-80); "
    "echo dirty=$(git status --porcelain 2>/dev/null | wc -l); "
    "echo remotes=$(git remote 2>/dev/null | wc -l); "
    "echo upstream=$(git rev-parse --abbrev-ref '@{{u}}' 2>/dev/null); "
    "echo ahead=$(git rev-list --count '@{{u}}..HEAD' 2>/dev/null); "
    "if command -v gh >/dev/null 2>&1 && git remote get-url origin 2>/dev/null | grep -q github; then "
    "echo ci=$(timeout 25 gh run list -L1 --branch \"$(git branch --show-current)\" --json status,conclusion "
    "-q '.[0] | \"\\(.status)/\\(.conclusion)\"' 2>/dev/null); fi")


def parse_evidence(out: str) -> dict:
    ev = {}
    for line in (out or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            ev[k.strip()] = v.strip()
    return ev


def judge(ev: dict, result: str, now: float, url_status: int | None = None) -> tuple[str, list[str], str]:
    """(pass | fail | inconclusive, reasons, evidence line). Pure: tests drive it with evidence dicts."""
    reasons, notes = [], []
    repo = ev.get("repo", "missing")
    if repo == "missing":   # says nothing about the work: never a pass (it archived projects on another worker host)
        return "inconclusive", ["the project directory was not found on the agent's host"], ""
    if repo != "git":
        notes.append("no repo (one-off task)")
        if FOLLOWUP_RX.search(result or ""):
            reasons.append("its result still mentions follow-up work")
    else:
        notes.append(f"head {ev.get('head', '?')}")
        dirty = int(ev.get("dirty") or 0)
        if dirty:
            reasons.append(f"{dirty} uncommitted file(s)")
        if int(ev.get("remotes") or 0) and not ev.get("upstream"):
            reasons.append("the branch has no upstream: the work is not pushed")
        ahead = int(ev.get("ahead") or 0) if (ev.get("ahead") or "").isdigit() else 0
        if ahead:
            reasons.append(f"{ahead} commit(s) not pushed")
        age_days = float(cfg("head_max_age_days") or 0)
        if age_days and ev.get("head_ts", "").isdigit() and now - int(ev["head_ts"]) > age_days * 86400:
            reasons.append(f"the last commit is older than {age_days:g} days")
        ci = ev.get("ci") or ""
        if ci.split("/", 1)[0].strip().lower() in ("", "null", "none", "nil"):
            ci = ""          # no CI run at all (a repo without CI, e.g. a one-time job): "no CI", never "not done"
            notes.append("no CI")
        if ci:
            notes.append(f"CI {ci}")
            status, _, concl = ci.partition("/")
            if status == "completed" and concl not in ("success", "skipped", "neutral", ""):
                reasons.append(f"the latest CI run ended {concl}")
            elif status and status != "completed":
                return "inconclusive", [f"the latest CI run is still {status}"], "; ".join(notes)
    if url_status is not None:
        notes.append(f"live URL HTTP {url_status}")
        if not 200 <= url_status < 400:
            reasons.append(f"the live URL answers HTTP {url_status}")
    return ("fail" if reasons else "pass"), reasons, "; ".join(notes)


def agent_host(w) -> dict:
    """host.sh kwargs for the machine this agent and its project directory are on."""
    return w._on() if hasattr(w, "_on") else {}


async def verify(cwd: str, key: str, result: str, now: float, on: dict | None = None) -> tuple[str, list[str], str]:
    from . import host
    try:
        rc, out = await host.sh(EVIDENCE_CMD.format(q=shlex.quote(config.expand(cwd))), 60, **(on or {}))
    except Exception as e:
        return "inconclusive", [f"the check could not run ({type(e).__name__})"], ""
    if rc != 0 and "repo=" not in (out or ""):
        return "inconclusive", ["the check could not run"], (out or "")[-200:]
    url = (cfg("live_urls") or {}).get(key)
    code = None
    if url:
        try:
            rc2, o2 = await host.sh(f"curl -s -o /dev/null -m 20 -w '%{{http_code}}' {shlex.quote(url)}", 40)
            code = int((o2 or "0").strip()[-3:] or 0)
        except Exception:
            code = 0
    return judge(parse_evidence(out), result, now, code)


def timed_pause(key: str, result: str, now: float) -> str:
    """Disabled (the owner's rule, 12-27): no project rests paused until a time; its agent keeps running. -> ""."""
    return ""



# ---------------------------------------------------------------- decision (pure)
def decide(kind: str, verdict: str | None, resumes: list[float], idle_s: float, now: float,
           pinned_: bool = False) -> str:
    """archive | owner_continue | ci_resume | resume. An idle agent always gets its next step at once (no waiting,
    standby, cooldown, cap or not-yet). "archive" means only: its task is done and checked, so it gets the
    whole-project verification (handle), and the owner is asked to approve once it reports PROJECT-DONE: nothing
    here archives (approvals.consume). Owner-only items are bundled while the agent continues (owner_continue)."""
    if kind == "owner":
        return "owner_continue"
    if kind == "done" and verdict == "pass":
        return "archive"
    if kind == "done" and verdict == "ci_wait":
        return "ci_resume"
    # no resume cap any more (the owner's rule, 12-27): an unfinished project's agent is restarted every time
    return "resume"


def continue_message() -> str:
    return (f"({config.NAME}) Audit: your project is not archived and not waiting on {config.OWNER}, and your last "
            "result does not say it is done. Continue with the next concrete step now. When it is finished, reply "
            "with one line starting DONE: and a summary. If what is left can only be done by "
            f"{config.OWNER}, reply with one line starting OWNER-ONLY: followed by the exact items.")


def fix_message(reasons: list[str], evidence: str, inconclusive: bool) -> str:
    found = "; ".join(reasons)
    return (f"({config.NAME}) Audit: your last result says the task is done. The automatic check "
            + ("could not confirm it yet" if inconclusive else "found something open") + f": {found}"
            + (f" (checked: {evidence})" if evidence else "") + ". Finish that, then reply with one line starting "
            f"DONE: and a summary. If what is left can only be done by {config.OWNER}, reply with one line starting "
            "OWNER-ONLY: followed by the exact items.")


# ---------------------------------------------------------------- state
def _state() -> dict:
    return db.kv_get(KV, {}) or {}


def _save(st: dict) -> None:
    db.kv_set(KV, st)


def note(key: str, outcome: str, now: float, resumed: bool = False) -> None:
    st = _state()
    e = st.get(key) or {}
    prev = e.get("outcome")
    e.update(outcome=outcome, at=now, prev=prev)
    if resumed:
        window = float(cfg("window_hours") or 6) * 3600
        e["resumes"] = [t for t in e.get("resumes", []) if now - t < window] + [now]
    st[key] = e
    _save(st)


def resumes_of(key: str) -> list[float]:
    return list((_state().get(key) or {}).get("resumes") or [])


# ---------------------------------------------------------------- repeats (live 12-24: 274 questions in 2 days,
# 172 distinct texts; each repeat was answered by triage within seconds and every answer restarted the agent)
KV_ASKED = "limbo_asked_log"        # qid -> {"key", "wid", "kind", "at"}: every question the rule raised (kept)
KV_DELIVERED = "limbo_delivered"    # [{"key", "wid", "qid", "q", "at"}]: answers given to an agent
KV_SETTLED = "limbo_settled"        # key -> {"qid", "wid", "sig", "at"}: a repeat suppressed, agent unchanged since
_ID_RX = re.compile(r"\b(?:q[0-9a-f]{6}|w(?=[0-9a-f]*\d)[0-9a-f]{4,}|[0-9a-f]*\d[0-9a-f]*[a-f][0-9a-f]*"
                    r"|[0-9a-f]*[a-f][0-9a-f]*\d[0-9a-f]*)\b")
_NUM_RX = re.compile(r"\d+(?:[.,:]\d+)*")


def repeat_window_s() -> float:
    return float(cfg("repeat_window_hours", 12) or 0) * 3600


def normalize(text: str) -> str:
    """A question's text for comparison: case, whitespace, punctuation, ids (qids, worker ids, hashes) and numbers
    (minutes idle, resume counts, times) don't make it a different question."""
    t = (text or "").lower()
    t = _ID_RX.sub(" ", t)
    t = _NUM_RX.sub("#", t)
    t = re.sub(r"[^a-z#'_-]+", " ", t)
    return " ".join(t.split())


def similarity(a: str, b: str) -> float:
    """0..1: the same question after normalize() is 1; otherwise the larger of word overlap (Jaccard, from 4 words)
    and the character sequence ratio."""
    import difflib
    x, y = normalize(a), normalize(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    wx, wy = set(x.split()), set(y.split())
    jac = len(wx & wy) / max(1, len(wx | wy)) if min(len(wx), len(wy)) >= 4 else 0.0
    return max(jac, difflib.SequenceMatcher(None, x, y, autojunk=False).ratio())


def same_question(a: str, b: str) -> bool:
    return similarity(a, b) >= float(cfg("repeat_similarity", 0.85) or 0.85)


def _project_questions(key: str, since: float, status: str | None = None) -> list:
    """Questions of this project (its workers', or raised by the rule for it) created/answered since `since`."""
    asked = db.kv_get(KV_ASKED, {}) or {}
    col = "answered" if status == "answered" else "created"
    sql = (f"SELECT q.id, q.question, q.answer, q.answered, q.answered_by, q.status, q.created, q.worker_id, "
           f"w.project FROM questions q LEFT JOIN workers w ON w.id=q.worker_id WHERE q.{col}>=?")
    args = [since]
    if status:
        sql += " AND q.status=?"
        args.append(status)
    out = []
    for r in db.q(sql + f" ORDER BY q.{col} DESC", *args):
        mine = asked.get(r["id"])     # raised by the rule: the project it was raised for, else its worker's
        if (mine.get("key") == key) if mine else bool(r["project"] and threads.canonical(r["project"]) == key):
            out.append(r)
    return out


def recent_answer(key: str, text: str, now: float | None = None):
    """The newest question of this project answered within repeat_window_hours that asks the same thing."""
    now = now or time.time()
    win = repeat_window_s()
    if win <= 0:
        return None
    for r in _project_questions(key, now - win, status="answered"):
        if same_question(r["question"] or "", text):
            return r
    return None


def raised_by_rule(qid: str) -> bool:
    return qid in (db.kv_get(KV_ASKED, {}) or {})


def delivered(wid: str, qid: str, question: str, now: float | None = None, answer: str | None = None,
              by_owner: bool = False) -> bool:
    """This agent was already given the answer to this question (or to the same question under another id) within
    repeat_window_hours. A new answer from the owner himself to a repeated question still counts as new unless it
    says the same as the one given."""
    now = now or time.time()
    win = repeat_window_s()
    for d in db.kv_get(KV_DELIVERED, []) or []:
        if d.get("wid") != wid or now - float(d.get("at") or 0) > max(win, 0):
            continue
        if d.get("qid") == qid:
            return True
        if question and same_question(d.get("q") or "", question):
            if not by_owner or answer is None or normalize(answer) == normalize(d.get("a") or ""):
                return True
    return False


def _note_delivered(key: str, wid: str, qid: str, question: str, now: float, answer: str = "") -> None:
    win = max(repeat_window_s(), 3600)
    log_ = [d for d in db.kv_get(KV_DELIVERED, []) or [] if now - float(d.get("at") or 0) < win]
    log_.append({"key": key, "wid": wid, "qid": qid, "q": (question or "")[:1000], "a": (answer or "")[:1000],
                 "at": now})
    db.kv_set(KV_DELIVERED, log_[-300:])


def _lead_sig(key: str) -> str:
    try:
        from . import proactive
        return proactive._sig(key)
    except Exception:
        return ""


def settle(key: str, qid: str, wid: str, now: float | None = None) -> None:
    """The project waits on an answer it already got: nothing is asked again until its agent's result changes or
    the repeat window ends."""
    st = db.kv_get(KV_SETTLED, {}) or {}
    st[key] = {"qid": qid, "wid": wid, "sig": _lead_sig(key), "at": now or time.time()}
    db.kv_set(KV_SETTLED, st)


def settled(key: str, now: float | None = None) -> str | None:
    e = (db.kv_get(KV_SETTLED, {}) or {}).get(key)
    if not e:
        return None
    now = now or time.time()
    if now - float(e.get("at") or 0) > repeat_window_s() or _lead_sig(key) != e.get("sig"):
        st = db.kv_get(KV_SETTLED, {}) or {}
        st.pop(key, None)
        db.kv_set(KV_SETTLED, st)
        return None
    return e.get("qid")


def tick_guard_s() -> float:
    """Questions for one project created this close together belong to one tick: never two."""
    v = cfg("one_question_seconds")
    if v is None:
        v = 0.5 * 60 * float(config.get("proactive.tick_minutes") or 10)
    return float(v)


# ---------------------------------------------------------------- acting
def create_question(worker_id: str, text: str, key: str, bot=None, kind: str = "") -> str:
    """A pending question to the owner on behalf of the agent (shown in the app and relayed once); the owner's
    answer resumes the agent (answered_questions). One per project: a question still pending is reused, a
    question already created for the project this tick is reused, and the same (or a near-identical) question
    answered within limbo.repeat_window_hours is reused under its old id: its answer goes to the agent only if
    that agent didn't get it yet (otherwise nothing is sent and nothing restarts)."""
    old = pending_question(key)
    if old:
        return old
    now = time.time()
    guard = tick_guard_s()
    if guard > 0:
        same_tick = _project_questions(key, now - guard)
        if same_tick:
            qid = same_tick[0]["id"]
            log.info("limbo: %s already has question %s from this tick; not asking a second one", key, qid)
            db.audit("aetheris", "question_same_tick", f"{key}: {qid} reused for: {text[:200]}")
            return qid
    prev = recent_answer(key, text, now)
    if prev is not None:
        qid = prev["id"]
        if delivered(worker_id, qid, prev["question"] or "", now):
            settle(key, qid, worker_id, now)
            db.audit("aetheris", "question_repeat_suppressed",
                     f"{key}: same as {qid} (answered, already given to {worker_id}): {text[:200]}")
        else:
            # answered, but this agent never got it (e.g. a newer agent): give it the earlier answer, once
            qs = db.kv_get(KV_QUESTIONS, {}) or {}
            qs[qid] = {"key": key, "wid": worker_id, "kind": kind, "repeat": True}
            db.kv_set(KV_QUESTIONS, qs)
            db.audit("aetheris", "question_repeat_reused",
                     f"{key}: same as {qid} (answered); its answer goes to {worker_id}: {text[:200]}")
        log.info("limbo: %s asked again what %s already answered; not asked anew", key, qid)
        return qid
    import asyncio
    import json
    import secrets
    from . import api
    qid = "q" + secrets.token_hex(3)
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) VALUES(?,?,?,?,?,?,?)",
          qid, worker_id, text, json.dumps([]), "normal", "pending", now)
    try:
        api.hold_question_card(qid, {"qid": qid, "worker_id": worker_id, "project": key, "question": text,
                                            "options": [], "urgency": "normal"})
    except Exception:
        log.exception("limbo: app question event failed")
    if bot is None:
        try:
            from .brain import brain
            bot = getattr(brain, "bot", None)
        except Exception:
            bot = None
    if bot is not None and hasattr(bot, "post_question"):
        try:
            asyncio.get_running_loop().create_task(bot.post_question(qid))
        except RuntimeError:
            log.info("limbo: no event loop; %s is relayed by the next question reminder", qid)
    qs = db.kv_get(KV_QUESTIONS, {}) or {}
    qs[qid] = {"key": key, "wid": worker_id, "kind": kind}
    db.kv_set(KV_QUESTIONS, qs)
    asked = db.kv_get(KV_ASKED, {}) or {}
    asked[qid] = {"key": key, "wid": worker_id, "kind": kind, "at": now}
    db.kv_set(KV_ASKED, dict(list(asked.items())[-500:]))
    return qid


def answered_by_owner(by) -> bool:
    """answered_by: the owner (Discord, the app, older rows without it) vs Aetheris (triage, the brain)."""
    return (by or "owner").strip().lower() == "owner"


async def answered_questions(manager, a) -> set[str]:
    """A question this rule raised was answered (by the owner, or by triage from the owner's earlier answers):
    reopen the project and give the agent the answer, once: an agent that already got the answer to the same
    question within limbo.repeat_window_hours is neither sent it again nor restarted. "Archive it" archives only
    when the owner said it: from triage the project waits on the owner instead (told once).
    -> the projects handled (their answer was acted on this tick: not idle with no next step)."""
    from . import proactive
    qs = db.kv_get(KV_QUESTIONS, {}) or {}
    changed = False
    handled: set[str] = set()
    for qid, q in list(qs.items()):
        r = db.one("SELECT status, answer, answered_by, question FROM questions WHERE id=?", qid)
        if r is None or r["status"] == "cancelled":
            qs.pop(qid)
            changed = True
            continue
        if r["status"] != "answered":
            continue
        qs.pop(qid)
        changed = True
        ans = (r["answer"] or "").strip()
        title = threads.title(q["key"])
        owner = answered_by_owner(r["answered_by"])
        if ARCHIVE_ANSWER_RX.match(ans):
            handled.add(q["key"])
            if owner:
                # "archive it": do exactly that (it used to restart the agent just to be told to archive)
                from .approvals import NotApproved
                try:
                    proactive.mark_project(q["key"], "done", f"answered: {ans[:200]}", by="brain")
                    a.actions.append(f"{title}: the answer was to archive it; archived")
                except NotApproved as e:
                    a.info.append(f"{title}: not archived: {e}")
                continue
            # triage said "archive it" (live 12-25: it answered the audit's own "what next?" that way and the next
            # tick archived a project by itself): only the owner archives. It waits on the owner, who is told once.
            proactive.mark_project(q["key"], "waiting", f"{config.NAME} suggested archiving it ({qid}); only "
                                   f"{config.OWNER} archives a project"[:300], by="rule")
            ps = db.kv_get("project_state", {}) or {}
            if q["key"] in ps:
                ps[q["key"]].update(asked=qid, archive_refused=qid)
                db.kv_set("project_state", ps)
            a.alerts.append(f"{title}: {config.NAME} answered {qid} with \"{ans[:160]}\", but only {config.OWNER} "
                            f"archives a project: it stays open, waiting on {config.OWNER} (archive it or give it a "
                            "task)")
            db.audit("aetheris", "archive_refused", f"{q['key']}: {qid} answered by {r['answered_by']}: {ans[:200]}")
            continue
        w = manager.get_or_load(q["wid"]) if hasattr(manager, "get_or_load") else manager.get(q["wid"])
        if w is None:
            continue
        handled.add(q["key"])
        now = time.time()
        if delivered(w.id, qid, r["question"] or "", now, answer=ans, by_owner=owner):
            # the same answer already reached this agent: sending it again restarted the agent for nothing
            settle(q["key"], qid, w.id, now)
            a.info.append(f"{title}: {qid} answered again what {w.id} already has the answer to; not resent")
            db.audit("aetheris", "question_answer_not_resent", f"{q['key']}: {qid} -> {w.id}")
            continue
        who = config.OWNER if owner else config.NAME
        from .approvals import RestoreRefused
        try:
            proactive.mark_project(q["key"], "active", "the owner answered its open items" if owner else
                                   f"{config.NAME} answered its open items from the owner's earlier answer",
                                   by="owner" if owner else "brain")
        except RestoreRefused as e:
            a.info.append(f"{title}: answer not given: {e}")
            continue
        if q.get("kind") == "standby" and NOTHING_NEW_RX.search(ans):
            # "nothing new, keep it active, wait": acknowledged. Resuming the agent only made it answer DONE again,
            # which raised the same question again (a loop)
            st = _state()
            st.setdefault(q["key"], {}).update(standby_ack=True, outcome="standby", at=now)
            _save(st)
            _note_delivered(q["key"], w.id, qid, r["question"] or "", now, ans)
            a.actions.append(f"{title}: {'the owner' if owner else config.NAME} said nothing new; it stays open "
                             "quietly")
            continue
        if owner:
            msg = f"({config.NAME}) {config.OWNER} answered your open items: {r['answer']}\n"
        else:
            # triage answered: never claim the owner did
            msg = (f"({config.NAME}) {config.NAME} answered your open items from {config.OWNER}'s earlier answer "
                   f"({config.OWNER} was not asked again): {r['answer']}\n")
        try:
            await w.send(msg + "Continue with that now; when the task is finished, reply with one line starting "
                               "DONE:.")
            _note_delivered(q["key"], w.id, qid, r["question"] or "", now, ans)
            a.actions.append(f"{title}: {who} answered its open items"
                             + ("" if owner else f" (from {config.OWNER}'s earlier answer)") + f"; resumed {w.id}")
        except Exception as e:
            a.alerts.append(f"{title}: giving {w.id} the answer failed: {e}"[:300])
    if changed:
        db.kv_set(KV_QUESTIONS, qs)
    return handled


async def handle(w, latest, key: str, a, manager, sessions, now: float, bot=None, act: bool = True) -> str:
    """Apply the rule to one project in limbo. -> outcome (also recorded for the invariant check)."""
    from . import proactive
    res = " ".join((latest["last_result"] or "").split()) if latest["last_result"] else ""
    raw = latest["last_result"] or ""
    kind = classify(raw)
    # the persisted activity: a worker loaded after a restart starts with a fresh in-memory last_activity
    try:
        last = latest["last_activity"]
    except (KeyError, IndexError, TypeError):
        last = None
    idle_s = now - (last or getattr(w, "last_activity", 0) or now)
    title = threads.title(key)
    verdict, reasons, evidence = None, [], ""
    e = _state().get(key) or {}
    if kind == "done":
        verdict, reasons, evidence = await verify(w.cwd, key, raw, now, agent_host(w))
        if verdict == "inconclusive" and any("CI run is still" in r for r in reasons):
            verdict = "ci_wait"     # CI is running: wait for it, never send the agent back for that
    choice = decide(kind, verdict, resumes_of(key), idle_s, now)
    log.info("limbo: %s (%s): last result %s%s -> %s", title, w.id, kind,
             f", check {verdict}" + (f" ({'; '.join(reasons)})" if reasons else "") if verdict else "", choice)
    if not act:
        a.review.append(f"{title}: limbo rule would {choice} ({kind}{', ' + verdict if verdict else ''})")
        return "dry:" + choice
    from . import approvals, runstate
    from .runstate import proactive_sig
    sig = proactive_sig(latest)
    from . import verdict as _verdict
    pkind = _verdict.kind_of(key)
    if choice == "archive" and pkind == "one-time" and e.get("done_sig") == sig and \
            e.get("outcome") == "awaiting_approval":
        # the same finished/blocked result as last time: it was already handled (the owner asked to approve, the
        # agent watching its blocker, or sent back with the gap). Never poked again for the same result (live
        # 12-27: finished agents showed "restarting" all day); a new result, a message or an answer restarts it
        return e["outcome"]

    def remember(outcome: str) -> str:
        note(key, outcome, now)
        st_ = _state()
        st_.setdefault(key, {})["done_sig"] = sig
        _save(st_)
        return outcome
    def watching() -> str:
        st_ = _state()
        st_.setdefault(key, {}).update(outcome="watching", done_sig=sig, at=now)
        _save(st_)
        return "watching"
    recent = [t for t in e.get("resumes", []) if now - t < float(cfg("window_hours") or 6) * 3600]
    if choice in ("archive", "owner_continue") and pkind != "one-time" and (e.get("retasked") or recent):
        # it already got a next task for its last DONE and answered DONE again (nothing left, or only owner-only
        # items): a watcher now, until something new arrives (a message, an answer, a changed state). Re-sending
        # "next step" to an agent with nothing to do was a pointless loop (live 12-28: 16 agents "restarting" all
        # evening)
        return watching()
    if choice == "archive" and pkind == "product":
        # an ongoing product is never done: its DONE closes a task, and the agent gets the next one, once
        msg = await runstate.next_step(w, raw)
        ok = await proactive._resume(w, "product: task done, next task", a, manager, prompt=msg, sessions=sessions,
                                     next_step=True)
        if ok:
            note(key, "resumed", now, resumed=True)
            st_ = _state()
            st_.setdefault(key, {})["retasked"] = True
            _save(st_)
        return "resumed" if ok else "held"
    if choice == "archive" and pkind in ("standing", "watcher"):
        # a standing job runs on its timer (runstate.scheduled); a watcher's DONE gets its next look at once
        msg = await runstate.next_step(w, raw)
        ok = await proactive._resume(w, f"{pkind}: next round", a, manager, prompt=msg, sessions=sessions,
                                     next_step=True)
        return "resumed" if ok else "held"
    if choice == "archive":
        # DONE and the repo check passed. The rest of the checklist, recorded; nothing is archived here without an
        # approval (approvals.consume): the owner's standing instruction for one-time jobs, or their answer
        check = approvals.checklist(key, raw, evidence)
        gaps = [c for c, ok in check.items() if not ok]
        if not gaps and pkind == "one-time" and approvals.standing_one_time():
            try:
                approvals.record_standing(key, approvals.final_status(key, raw, check))
                proactive.mark_project(key, "done", "one-time job verified done (the owner's standing "
                                       "instruction)", by="owner")
                a.actions.append(f"archived {title}: one-time job, verified done (the owner's standing instruction)")
                return "archived"
            except approvals.NotApproved as e2:
                a.info.append(f"{title}: not archived: {e2}")
        if not gaps:
            asked = approvals.request(key, approvals.final_status(key, raw, check), sig, bot)
            if asked:
                a.actions.append(f"{title}: finished and verified; {config.NAME} asks {config.OWNER} to approve it "
                                 "as done")
            return remember("awaiting_approval")
        msg = approvals.gap_message(gaps, raw)
        ok = await proactive._resume(w, "done, but the checklist found gaps", a, manager, prompt=msg,
                                     sessions=sessions, next_step=True)
        if ok:
            note(key, "resumed", now, resumed=True)
        return "resumed" if ok else "held"
    if choice == "owner_continue":
        # blocked on the owner or something external: bundled once, the agent told once to carry on with the rest
        # and watch the blocker; then it is "watching" until its result changes
        items = owner_items(raw)
        runstate.bundle_owner(key, items, now)
        ok = await proactive._resume(w, "owner-only items bundled; continue with the rest", a, manager,
                                     prompt=runstate.owner_continue_message(items), sessions=sessions, next_step=True)
        db.audit("aetheris", "limbo_owner_continue", f"{key}: {items[:300]}")
        if ok:
            note(key, "owner_continue", now, resumed=True)
            st_ = _state()
            st_.setdefault(key, {})["retasked"] = True
            _save(st_)
        return "resumed" if ok else "held"
    if choice == "ci_resume":
        msg = (f"({config.NAME}) Audit: you reported done but the latest CI run is still going "
               f"({'; '.join(reasons)}). Watch it to the end (e.g. gh run watch), fix it if it fails, then reply "
               "with one line starting DONE: and the evidence.")
        ok = await proactive._resume(w, "CI still running", a, manager, prompt=msg, sessions=sessions,
                                     next_step=True)
        note(key, "resumed" if ok else "held", now, resumed=ok)
        return "resumed" if ok else "held"
    st_ = _state()
    if (st_.get(key) or {}).pop("retasked", None):
        _save(st_)        # unfinished work again: a later DONE gets a next task again
    if kind == "done":
        msg = fix_message(reasons, evidence, verdict == "inconclusive")
    else:
        msg = await runstate.next_step(w, raw)
    why = (f"reported done but the check found: {'; '.join(reasons)}" if kind == "done"
           else f"idle {int(idle_s / 60)} min, unfinished")
    ok = await proactive._resume(w, why, a, manager, prompt=msg, sessions=sessions, next_step=True)
    note(key, "resumed" if ok else "held", now, resumed=ok)
    if ok:
        db.audit("aetheris", "limbo_resume", f"{key}: {why}"[:400])
    return "resumed" if ok else "held"


def _asked(key: str, qid: str) -> None:
    ps = db.kv_get("project_state", {}) or {}
    if key in ps:
        ps[key]["asked"] = qid
        db.kv_set("project_state", ps)


INVARIANT_REPEAT_S = 24 * 3600


def invariant(limbo_now: set[str], now: float, a) -> list[str]:
    """Projects in limbo again this tick although the rule acted on them last tick in a way that should have ended
    it (archived/waiting/resumed and not running now), or that the rule could not handle twice in a row."""
    st = _state()
    ps = db.kv_get("project_state", {}) or {}
    bad = []
    for key in limbo_now:
        e = st.get(key) or {}
        cur = ps.get(key) or {}
        try:
            stale = float(cur.get("ts") or 0) > float(e.get("at") or 0) and cur.get("by") != "rule"
        except (TypeError, ValueError):
            stale = False
        if stale:
            continue      # someone set the project's state after the rule acted: that outcome no longer applies
        if e.get("outcome") in ("archived", "waiting", "cap"):
            bad.append(f"{threads.title(key)} is still in limbo after the rule made it {e['outcome']}")
        elif e.get("outcome") == "unhandled" and e.get("prev") == "unhandled":
            bad.append(f"{threads.title(key)} has been in limbo for two ticks without the rule handling it")
    told = db.kv_get("limbo_invariant_told", {}) or {}
    for b in bad:
        log.error("limbo invariant: %s", b)
        if now - told.get(b, 0) >= INVARIANT_REPEAT_S:   # once a day per finding, not every tick
            told[b] = now
            db.audit("aetheris", "limbo_invariant", b[:400])
            a.alerts.append(f"limbo invariant broken: {b}")
    if bad:
        db.kv_set("limbo_invariant_told", {k: v for k, v in told.items() if now - v < 7 * 86400})
    return bad
