"""Proactive loop: the assistant acts without being asked (config: proactive.*, promises.*).

Every TICK_S (and shortly after startup) a cheap, deterministic audit runs first:
  - projects: workers grouped by project (threads.canonical), judged by their LIVE state on the worker host
    (Worker.live_state), never the DB status. The newest open worker is resumed when interrupted, exited, orphaned
    by a restart past orphan_grace_minutes, or idle past nudge_idle_minutes with the task unfinished; every
    restart is verified alive. Older open workers in the same repo are retired (one agent per repo). Results that
    claim DONE or wait on the owner go to the brain (main conversation) to verify / ask the owner.
  - mass stops: several workers that were working last tick and stopped without finishing a turn -> root cause
    (restart, worker host unreachable or overloaded, deliberate stop) is logged and they are resumed.
  - hosts: the worker host and proactive.probe_hosts, probed in two stages (TCP connect, then a command with a
    long timeout and one retry) and classified up / slow (overloaded; alert only after slow_alert_minutes) /
    down (TCP fails down_ticks ticks in a row). quiet_hosts never alert.
  - Proton Pass: session probed and self-repaired (re-login, or a fresh session if the old one is corrupt).
  - promises: things the assistant said it would do later (promises table), with their linked project's live
    state; reviewed at once when that project changes, escalated after escalate_after_nags; nags only count once
    the brain actually saw them. Todo-style memory notes too.
Every tick is audited ('proactive_tick' / 'proactive_tick_failed'); watchdog() alerts and restarts the loop when
no tick completed for stale_alert_minutes. A digest counts as sent only with a Discord message id.
Only when something needs judgement does the brain run (one turn on the main conversation), and its reply is
the DM digest. Nothing changed and nothing needs the owner -> no message at all.
"""
import asyncio
import json
import logging
import re
import time

from . import availability as av
from . import config, db, host, prompts, ssh_access, threads

log = logging.getLogger("aetheris.proactive")
P = lambda k: config.get(f"proactive.{k}")  # noqa: E731

TICK_S = int(60 * float(P("tick_minutes") or 10))
STARTUP_DELAY_S = int(P("startup_delay_seconds") or 90)
MASS_STOP_MIN = int(P("mass_stop_min") or 3)  # this many working workers stopping in one tick = a mass stop
RESUME_MAX = int(P("resume_max") or 3)         # auto-resumes per worker per window, then the owner is told once
RESUME_WINDOW = int(3600 * float(P("resume_window_hours") or 6))
REVIEW_BACKOFF = [0, 3600, 3 * 3600, 6 * 3600]  # re-review an untouched idle project after these gaps
PROMISE_STALE_S = int(60 * float(config.get("promises.stale_minutes") or 30))  # open promise, no due time
PROMISE_BACKOFF = int(60 * float(config.get("promises.nag_every_minutes") or 60))  # then at most this often
NOTE_BACKOFF = 6 * 3600               # todo-style memory notes are re-checked at most this often
PROBE_HOSTS = [str(h) for h in (P("probe_hosts") or [])]  # ssh aliases; the worker host is probed via host.sh
QUIET_HOSTS = {str(h) for h in (P("quiet_hosts") or [])}  # not always on: reported, never alerted
DIGEST_REPEAT_S = int(3600 * float(P("digest_repeat_hours") or 6))
STALE_ALERT_S = int(60 * float(P("stale_alert_minutes") or 20))
JUDGE_WAIT_S = int(P("judgement_wait_seconds") if P("judgement_wait_seconds") is not None else 120)
RETRY_S = int(P("retry_seconds") or 90)
LOAD_FACTOR = float(P("load_alert_factor") or 2.0)
WS = config.WORKSTATION
STARTED = time.time()

RESUME_PROMPT = (f"({config.NAME}) Your session was interrupted ({{why}}). Continue the task where you left off: check "
                 "git status and your notes first. If the task is already complete, reply with one line starting "
                 "DONE: and a summary, and stop.")

TODO_RX = re.compile(r"\b(todo|open task|when done|dm (him|her|them|me)|report back|remind|follow up|once .* done)\b",
                     re.I)
PROMISE_RX = re.compile(
    r"[^.!?\n]*\bI(?:'ll| will| am going to|'m going to)\b[^.!?\n]*\b(report back|let you know|dm you|message you|"
    r"ping you|tell you|update you|get back to you|circle back|follow up|check (?:back|again|on it)|keep an eye|"
    r"when (?:it|that|they|this)(?:'s| is| are)? (?:done|finished|ready|back))[^.!?\n]*[.!?]?", re.I)


STALL_S = int(config.get("proactive.stall_minutes") or 20) * 60


async def session_quiet_s(session_id: str | None) -> float | None:
    """Seconds since the worker's Claude Code session log last changed on the worker host (None = not found)."""
    if not session_id or not re.fullmatch(r"[0-9a-f-]{36}", session_id):
        return None
    try:
        rc, out = await host.sh(f"find ~/.claude/projects -maxdepth 2 -name '{session_id}.jsonl' -printf '%T@\\n' "
                                "2>/dev/null | sort -n | tail -1; date +%s", 20)
        vals = [float(x) for x in out.split()]
        return vals[-1] - vals[0] if len(vals) >= 2 else None
    except Exception:
        return None


TURN_OPEN_PY = r"""
import json, sys
open_ = 0
for line in sys.stdin:
    try:
        o = json.loads(line)
    except ValueError:
        continue
    m = o.get("message") or {}
    c = m.get("content")
    blocks = c if isinstance(c, list) else []
    if o.get("type") == "assistant":
        kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
        open_ = 1 if ("tool_use" in kinds or m.get("stop_reason") == "tool_use") else 0
    elif o.get("type") == "user" and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        open_ = 1      # a tool returned: the model is about to answer it
print(open_)
"""


async def session_turn_open(session_id: str | None) -> bool | None:
    """True when the worker's session is in the middle of a turn: its last assistant entry called a tool and no
    final answer followed (a long tool call, e.g. a deploy waiting for a restart, writes nothing to the log for
    minutes). None = unknown."""
    if not session_id or not re.fullmatch(r"[0-9a-f-]{36}", session_id):
        return None
    import shlex
    try:
        rc, out = await host.sh(f"f=$(find ~/.claude/projects -maxdepth 2 -name '{session_id}.jsonl' 2>/dev/null | "
                                f"head -1); [ -n \"$f\" ] && tail -n 40 \"$f\" | python3 -c {shlex.quote(TURN_OPEN_PY)}",
                                20)
        v = (out or "").strip().splitlines()
        return bool(int(v[-1])) if v and v[-1] in ("0", "1") else None
    except Exception:
        return None


DONE_EVIDENCE_CMD = ("cd {q} 2>/dev/null || {{ echo 'repo missing'; exit 0; }}; "
                     "git rev-parse --git-dir >/dev/null 2>&1 || {{ echo 'not a git repo'; exit 0; }}; "
                     "echo \"head: $(git log -1 --format='%h %cr: %s' 2>/dev/null | cut -c1-120)\"; "
                     "echo \"uncommitted files: $(git status --porcelain 2>/dev/null | wc -l)\"; "
                     "echo \"branch: $(git status -sb 2>/dev/null | head -1)\"")


async def done_evidence(cwd: str) -> str:
    """Live git facts for a worker that claims DONE: last commit, uncommitted files, ahead/behind its remote."""
    import shlex
    try:
        rc, out = await host.sh(DONE_EVIDENCE_CMD.format(q=shlex.quote(config.expand(cwd))), 20)
    except Exception as e:
        return f"(could not check: {e})"
    return "; ".join(l.strip() for l in (out or "").splitlines() if l.strip())[:400] or f"(no output, exit {rc})"


def done_contradicted(evidence: str) -> str | None:
    """Why the evidence contradicts a DONE claim, or None."""
    m = re.search(r"uncommitted files: (\d+)", evidence or "")
    if m and int(m.group(1)) > 0:
        return f"{m.group(1)} uncommitted file(s)"
    if re.search(r"\[ahead \d+", evidence or ""):
        return "commits not pushed (" + re.search(r"\[ahead[^\]]*\]", evidence).group(0) + ")"
    return None


# ---------------------------------------------------------------- promises (persistent todo store)
_P_STOP = set("""i ill i'll will you your once when it its that this the and to of for a an on in is be as so
then tell let know message dm ping update get back report soon now again done plainly either way confirmed confirm
works worked working deployed it's that's i've""".split())


def _pwords(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9'_-]+", (text or "").lower()) if w not in _P_STOP}


def similar(a: str, b: str) -> float:
    """Word-overlap (Jaccard) of two promises, ignoring filler ("I'll tell you once it's deployed")."""
    x, y = _pwords(a), _pwords(b)
    if len(x) <= 2 and len(y) <= 2:
        return 1.0          # both vague ("once that change is deployed"): the same promise in practice
    return len(x & y) / max(1, len(x | y))


def _duplicate_of(text: str, source: str, project: str | None, worker_id: str | None, now: float) -> int | None:
    window = float(config.get("promises.dedupe_window_minutes") or 240) * 60
    sim = float(config.get("promises.dedupe_similarity") or 0.5)
    for r in db.q("SELECT * FROM promises WHERE status='open' ORDER BY id"):
        same_ctx = (worker_id and r["worker_id"] == worker_id) or (project and r["project"] == project) \
            or (r["source"] == source)
        recent = now - (r["touched"] or r["created"] or 0) < window
        if r["text"].lower() == text.lower() or (same_ctx and recent and similar(r["text"], text) >= sim):
            return r["id"]
    return None


def promise_add(text: str, due_ts: float | None = None, source: str = "", project: str | None = None,
                auto: bool = False, worker_id: str | None = None) -> int:
    """Record a promise. A similar open one from the same conversation/project/worker within the dedupe window
    is merged instead (code-enforced: one 'I'll tell you once it's deployed', not fifteen)."""
    text = " ".join((text or "").split())[:500]
    now = time.time()
    dup = _duplicate_of(text, source, project, worker_id, now)
    if dup:
        db.ex("UPDATE promises SET merged=COALESCE(merged,0)+1, touched=?, worker_id=COALESCE(worker_id, ?) "
              "WHERE id=?", now, worker_id, dup)
        return dup
    turns = None
    if worker_id:
        r = db.one("SELECT turns, project FROM workers WHERE id=?", worker_id)
        if r:
            turns, project = r["turns"], project or r["project"]
    pid = db.ex("INSERT INTO promises(text,project,due_ts,created,source,auto,worker_id,link_turns,touched) "
                "VALUES(?,?,?,?,?,?,?,?,?)", text, project, due_ts, now, source, int(auto), worker_id, turns, now)
    db.audit("aetheris", "promise", f"#{pid}: {text}" + (f" [linked {worker_id}]" if worker_id else ""))
    return pid


def collapse_duplicate_promises() -> list[tuple[int, int]]:
    """Fold existing duplicate open promises into the oldest similar one (status 'merged'). Idempotent, audited.
    -> [(merged id, kept id)]"""
    sim = float(config.get("promises.dedupe_similarity") or 0.5)
    rows = db.q("SELECT * FROM promises WHERE status='open' ORDER BY id")
    kept: list = []
    orig: dict[int, str] = {r["id"]: r["text"] for r in rows}   # similarity uses the original wording
    out = []
    for r in rows:
        k = next((x for x in kept if similar(orig.get(x["id"], x["text"]), r["text"]) >= sim and
                  (not r["due_ts"] or not x["due_ts"] or abs((r["due_ts"] or 0) - (x["due_ts"] or 0)) < 3600)), None)
        if k is None:
            kept.append(r)
            continue
        db.ex("UPDATE promises SET status='merged', done_ts=?, note=? WHERE id=?", time.time(), f"merged into #{k['id']}",
              r["id"])
        # the kept promise carries the merged wording, so no distinct obligation disappears from view
        extra = "" if r["text"].lower() == orig[k["id"]].lower() else f" | also: {r['text']}"
        db.ex("UPDATE promises SET merged=COALESCE(merged,0)+1, text=substr(text || ?, 1, 900) WHERE id=?",
              extra, k["id"])
        k = dict(k) | {"text": (k["text"] + extra)[:900]}
        kept = [k if x["id"] == k["id"] else x for x in kept]
        out.append((r["id"], k["id"]))
    if out:
        db.audit("aetheris", "promise_collapse", ", ".join(f"#{a}->#{b}" for a, b in out)[:500])
    return out


def settle_linked_promises() -> tuple[list[str], list[int]]:
    """Promises linked to a worker are settled when it finishes: retired/stopped, or a newer finished turn whose
    result says DONE. Vague captured promises with no link expire quietly. -> (review lines for the brain to tell
    the owner once, expired ids)."""
    now = time.time()
    lines, expired = [], []
    paused = {k for k, v in (db.kv_get("project_state", {}) or {}).items() if v.get("state") == "paused"}
    archived = {k: v for k, v in (db.kv_get("project_state", {}) or {}).items() if v.get("state") == "done"}
    for p in db.q("SELECT * FROM promises WHERE status='open'"):
        if p["project"] and threads.canonical(p["project"]) in paused:
            continue   # its worker was stopped by a pause, not finished
        pk = threads.canonical(p["project"]) if p["project"] else None
        if pk and pk in archived:
            # its project was archived (done and verified, or by the owner): the promise is kept, settle it
            note = archived[pk].get("note") or "archived"
            promise_resolve(p["id"], f"auto: project {pk} archived ({note})"[:300], "done")
            lines.append(f"promise delivered: \"{p['text'][:160]}\" (project '{threads.title(pk)}' was archived: "
                         f"{note[:200]}). It is resolved; tell the owner the outcome ONCE if the archive message "
                         "didn't already")
            continue
        if p["worker_id"]:
            w = db.one("SELECT * FROM workers WHERE id=?", p["worker_id"])
            if not w:
                continue
            res = " ".join((w["last_result"] or "").split())
            finished = w["status"] in ("stopped", "gone") or (
                (w["turns"] or 0) > (p["link_turns"] or 0) and re.match(r"\W*DONE\b", res or "", re.I))
            if finished:
                ev = f"worker {w['id']} {w['status']} after {w['turns']} turns; last result: {res[-300:] or '(none)'}"
                promise_resolve(p["id"], "auto: " + ev, "done")
                lines.append(f"promise delivered: \"{p['text'][:160]}\" (thread '{threads.title(w['project'])}' "
                             f"finished: {res[-300:] or 'no result text'}). Check that result and tell the owner the "
                             "outcome ONCE in the DM (it is resolved; no further follow-up for it)")
        elif p["auto"] and not p["project"] and not p["due_ts"] and \
                now - (p["touched"] or p["created"] or now) > float(config.get("promises.vague_expire_hours") or 6) * 3600:
            promise_resolve(p["id"], "auto: vague, no linked work, no activity", "expired")
            expired.append(p["id"])
    return lines, expired


DONE_NOTICE_S = 15 * 60


def done_notices_seen(dm_text: str) -> list[str]:
    """A DM to the owner mentioned these completed projects: they were told."""
    dn = db.kv_get("done_notices", {}) or {}
    low = (dm_text or "").lower()
    seen = [k for k in list(dn) if k.lower() in low or threads.title(k).lower() in low]
    for k in seen:
        dn.pop(k, None)
    if seen:
        db.kv_set("done_notices", dn)
    return seen


def done_notices_due(now: float | None = None) -> list[str]:
    """Projects marked done more than DONE_NOTICE_S ago that no DM to the owner has mentioned (alert once)."""
    now = now or time.time()
    dn = db.kv_get("done_notices", {}) or {}
    due = [k for k, ts in dn.items() if now - ts >= DONE_NOTICE_S]
    for k in due:
        dn.pop(k, None)
    if due:
        db.kv_set("done_notices", dn)
    return due


def pauses_ended(now: float | None = None) -> list[str]:
    """Paused projects whose pause had an end time that has passed."""
    now = now or time.time()
    return [k for k, v in (db.kv_get("project_state", {}) or {}).items()
            if (v or {}).get("state") == "paused" and (v or {}).get("until") and v["until"] <= now]


TIME_RX = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b|\b(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|"
                     r"sat(?:ur)?|sun)(?:day)?\b|\bdec(?:ember)?\s+\d{1,2}\b", re.I)


def related_memories(text: str, limit: int = 6) -> list:
    """Active memories that carry the same commitment as a promise (shared distinctive words, or the same
    time phrase plus some overlap). When the promise is dropped or done they may still state it as pending: the
    root cause of a cancelled '7 AM dispatch' surviving in memories after the owner cancelled it."""
    pw = _pwords(text)
    times = {t.lower().replace(" ", "") for t in TIME_RX.findall(text or "")}
    out = []
    for m in av.active_memories():
        if m["kind"] == "directive":
            continue
        mw = _pwords(m["text"])
        if not pw or not mw:
            continue
        overlap = len(pw & mw) / max(1, min(len(pw), len(mw)))
        mt = {t.lower().replace(" ", "") for t in TIME_RX.findall(m["text"] or "")}
        if overlap >= 0.5 or (times & mt and overlap >= 0.2):
            out.append(m)
    return out[:limit]


def promise_resolve(pid: int, note: str = "", status: str = "done") -> bool:
    r = db.one("SELECT status FROM promises WHERE id=?", pid)
    if not r or r["status"] != "open":
        return False
    db.ex("UPDATE promises SET status=?, done_ts=?, note=? WHERE id=?", status, time.time(), note[:500], pid)
    db.audit("aetheris", f"promise_{status}", f"#{pid}: {note[:300]}")
    return True


def open_promises() -> list:
    return db.q("SELECT * FROM promises WHERE status='open' ORDER BY id")


def promise_line(r) -> str:
    due = f" (due {av.fmt_ts(r['due_ts'])})" if r["due_ts"] else ""
    age = int((time.time() - (r["created"] or time.time())) / 60)
    return f"P{r['id']} {r['text']}{due} [open {age} min, nagged {r['nags']}x]"


def capture_promises(reply: str, source: str, worker_id: str | None = None) -> list[int]:
    """Record every 'I'll report back / let you know / DM you when...' sentence in a reply as a promise, linked to
    the worker the turn dealt with (settled when it finishes) and merged with a similar open one."""
    if not config.get("promises.capture"):
        return []
    out = []
    for m in PROMISE_RX.finditer(reply or ""):
        s = m.group(0).strip()
        if len(s) > 12:
            pid = promise_add(s, None, source, auto=True,
                              worker_id=worker_id if config.get("promises.link_workers", True) else None)
            if pid not in out:
                out.append(pid)
    return out


# ---------------------------------------------------------------- project state (done / waiting / active)
def mark_project(project: str, state: str, note: str = "", until: float | None = None, by: str = "system") -> str:
    """Set a project's state. by: who set it (owner | app | brain | rule | system), so the loop's rule never
    overrides the owner. Archiving tells the owner once in the app (unless the owner archived it); reactivating a
    project the rule archived pins it (it must stay open, the rule was wrong); an explicit archive unpins it."""
    if state not in ("done", "waiting", "active", "paused", "later"):
        raise ValueError("state must be done|later|waiting|active|paused")
    key = threads.canonical(project)
    archive_kind = None
    if state == "later":
        # "archived, saved for later" (the owner's word, 12-28 21:15): not finished, the owner chose not to work on
        # it now. Only the owner decides that (their app action, or their own message naming the project)
        from . import approvals as _ap
        if by not in ("owner", "app") and not _owner_said(key, LATER_RX):
            raise _ap.NotApproved(f"only {config.OWNER} saves a project for later (their own message naming it)")
        state, archive_kind = "done", "later"
        _ap.record(key, by if by in ("owner", "app") else "owner", (note or "saved for later")[:500])
    from . import approvals, runstate
    if state == "done":
        # the owner's rule (12-27): archived only after the owner approved the WHOLE project as done, recorded in
        # archive_approvals (who, when, their words). Raises approvals.NotApproved otherwise, whoever asks.
        appr = approvals.consume(key)
        archive_kind = archive_kind or "done"
        note = (note + f" (approved by {appr['approved_by']}: {appr['text'][:120]})").strip()
    prev_state = ((db.kv_get("project_state", {}) or {}).get(key) or {}).get("state")
    if state == "active" and prev_state == "done" and runstate.enabled() \
            and by in ("brain", "rule", "system", "archive", "aetheris") and not _owner_asked_restore(key) \
            and not (by == "brain" and approvals.archive_kind(key) == "unapproved"):
        # (an archive the owner never approved - the old rule, a delegation, a standing instruction - the brain may
        # undo: 12-29 08:45)
        # the owner's rule (12-28): an archived project is restored only when the owner asks (their own message,
        # their app action, a guest they let in): never by the loop, an audit or the brain on its own
        db.audit("aetheris", "restore_refused", f"{key}: by {by} {note[:200]}")
        raise approvals.RestoreRefused(f"{key} is archived: only {config.OWNER} restores an archived project (ask "
                                       "them, or act on their own message)")
    if state == "paused" and runstate.enabled():
        # no resting state (the owner's rule, 12-27): nothing parks a project; its agent keeps running
        state, note = "active", f"pause by {by} refused (agents keep running): {note}"
    if state == "waiting" and runstate.enabled():
        # two states only: nothing waits on the owner. The note goes to the owner bundle; the project stays active
        # and the loop gives its agent the next step (aetheris.runstate)
        runstate.bundle_owner(key, note or "marked waiting")
        state, note = "active", f"was marked waiting by {by}: {note}"
    ps = db.kv_get("project_state", {}) or {}
    prev = ps.get(key) or {}
    ps[key] = {"state": state, "ts": time.time(), "note": note[:300], "sig": _sig(key), "by": by}
    if archive_kind:
        ps[key]["archive"] = archive_kind     # done (approved as done) | later (saved for later)
    if until and state == "paused":
        ps[key]["until"] = until      # a timed pause: the loop resumes it then (pauses used to never end)
    db.kv_set("project_state", ps)
    db.audit("aetheris", "project_mark", f"{key}: {state} by {by} {note[:200]}")
    from . import limbo
    if state == "active":
        limbo.reset(key)              # a reopened project starts with a fresh resume budget
        if prev.get("state") == "done" and prev.get("by") == "rule":
            limbo.pin(key, f"reopened by {by} after the audit archived it", by="auto")
    if state == "done":
        # an archived project asks nothing: its pending questions are cancelled (they nagged the owner for hours)
        limbo.cancel_questions(key, "its project was archived")
        if by != "rule":
            limbo.unpin(key)
        if by not in ("owner", "app") and not tell_archived(key, note, by):
            dn = db.kv_get("done_notices", {}) or {}   # no app: the brain must mention it (done_notices alert)
            dn[key] = time.time()
            db.kv_set("done_notices", dn)
    return key


def _owner_turn() -> bool:
    from . import enforce
    st = enforce.current()
    return bool(st and st.owner)


RESTORE_RX = re.compile(r"\b(restore|reopen|re-open|reactivate|re-activate|activate|unarchive|resume|continue|"
                        r"keep (?:working|going)|work on|pick up|bring back|start (?:it )?again|figure it out|do it)\b",
                        re.I)


# restoring by giving it work: "send the six in one docker agent X", "have it fix Y", "start a builder on ..."
RESTORE_OR_WORK_RX = re.compile(r"\b(restore|reopen|re-open|reactivate|re-activate|activate|unarchive|resume|"
                                r"continue|keep (?:working|going)|work on|pick up|bring back|start (?:it )?again|"
                                r"figure it out|do it|send|tell|have|ask|start|build|fix|work)\b", re.I)
LATER_RX = re.compile(r"\b(later|defer(?:red)?|park(?:ed)?|not now|save (?:it )?for later|on hold|shelve)\b", re.I)


def _owner_said(key: str, rx) -> bool:
    """An owner message (this turn or the last few of the conversation, aetheris.intent) has a clause that names this
    project - tolerantly: spoken and misheard forms, "it"/"that agent" for the project just discussed - with rx and
    no negation of its own. Only inside a brain turn: nothing acts on its own initiative."""
    from . import enforce, intent
    from .approvals import CLAUSE_NO_RX
    st = enforce.current()
    if st is None:
        return False
    ok, _, _ = intent.owner_intends(key, rx, st.key, negative=CLAUSE_NO_RX)
    return ok


def _owner_asked_restore(key: str) -> bool:
    """The owner asked to restore THIS project (live 12-28 17:49: in an owner turn about other things the brain
    reopened a project the owner called done)."""
    return _owner_said(key, RESTORE_RX)


def restore_for_owner(project: str, why: str) -> tuple[bool, str]:
    """Work for an archived project (a send, a new builder) restores it only when an owner message asks for it
    (tolerant names, aetheris.intent). -> (restored, why not / the candidates when ambiguous)."""
    from . import approvals, enforce, intent
    key = threads.canonical(project)
    st = enforce.current()
    if st is None:
        return False, "not in a brain turn"
    ok, cands, _ = intent.owner_intends(key, RESTORE_OR_WORK_RX, st.key, negative=approvals.CLAUSE_NO_RX)
    if not ok:
        return False, intent.ambiguity_text(cands) if cands else f"{config.OWNER} did not ask for work on {key}"
    mark_project(key, "active", f"restored: {why} ({config.OWNER} asked)", by="owner")
    return True, ""


def tell_archived(key: str, note: str, by: str) -> bool:
    """One notice in the app's activity feed (not a chat message): which project was archived and on what
    evidence. -> True if the app took it (that counts as told)."""
    from . import app_hub
    if not app_hub.enabled():
        return False
    if av.route("normal") == "queue":
        # the owner is away: hold it for the welcome-back brief instead of pushing it now
        db.ex("INSERT INTO outbox(text,urgency,thread_id,created) VALUES(?,?,?,?)",
              f"Archived {threads.title(key)}: {note[:300]}", "normal", None, time.time())
        return True
    why = note.replace("limbo rule: done verified", "the check passed").strip(" ()") if note else ""
    text = (f"Archived **{threads.title(key)}**" + (f" ({'the audit: ' if by == 'rule' else ''}{why})" if why else "")
            + ". Write in its thread to reopen it.")
    from . import hygiene
    if not hygiene.activity(text, kind="archived"):   # a system notice: the activity feed, never the chat
        log.warning("telling the owner about %s failed", key)
        return False
    db.audit("aetheris", "archive_told", f"{key}: {text}"[:400])
    return True


def _sig(project_key: str) -> str:
    rows = [r for r in db.q("SELECT * FROM workers ORDER BY created")
            if threads.canonical(r["project"]) == project_key]
    r = _lead(rows)
    return row_sig(r) if r else ""


def row_sig(r) -> str:
    """A project's waiting signature: its lead worker and a hash of that worker's last result. New turns that leave
    the result unchanged (a status message, a resume that said the same) keep it; a new result breaks it."""
    import hashlib
    h = hashlib.sha1((r["last_result"] or "").strip().encode()).hexdigest()[:10]
    return f"{r['id']}:{h}"


def _lead(rows):
    """A project's lead worker record: its canonical open worker (workers.canonical_row), else the newest row."""
    from .workers import canonical_row
    return canonical_row(rows) or (rows[-1] if rows else None)


# ---------------------------------------------------------------- probes
LIVE_CMD = ("cat /proc/loadavg; nproc; echo ---; ps -eo pcpu,comm --sort=-pcpu | sed -n 2,4p; echo ---; "
            "for p in $(pgrep -x claude); do tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null; "
            "tr '\\0' '\\n' < /proc/$p/environ 2>/dev/null | grep -m1 '^AETHERIS_WORKER_ID='; echo; done")
SID_RX = re.compile(r"(?:--resume|--session-id) ([0-9a-fA-F-]{36})")
# Agent SDK sessions run the claude CLI with neither flag on a fresh session (live 12-26: none of 12 running agents
# had one), so they were never in `sessions` and every agent we weren't attached to (e.g. right after a restart,
# while the serial re-attach ran) was listed "suspended". The runner exports AETHERIS_WORKER_ID: matched by worker.
WID_RX = re.compile(r"AETHERIS_WORKER_ID=(w[0-9a-z]+)")


def sessions_in(procs: str) -> set:
    """claude session ids running, per the probe output: from the CLI flags, and via the worker id the detached
    runner exports (its record's session id)."""
    out = set(SID_RX.findall(procs))
    wids = sorted(set(WID_RX.findall(procs)))
    if wids:
        qs = ",".join("?" * len(wids))
        out |= {r["session_id"] for r in db.q(f"SELECT session_id FROM workers WHERE id IN ({qs})", *wids)
                if r["session_id"]}
    return out


TCP_TIMEOUT = 5
CMD_TIMEOUT = int(P("command_timeout_seconds") or 25)  # a busy (disk-bound) host can take a while to run `true`
DOWN_TICKS = int(P("down_ticks") or 3)                  # consecutive failed TCP connects before "down"
SLOW_ALERT_S = int(60 * float(P("slow_alert_minutes") or 30))


async def tcp_ok(addr: str, port: int, timeout: float = TCP_TIMEOUT) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout)
        w.close()
        return True
    except Exception:
        return False


async def resolve(alias: str) -> tuple[str, int] | None:
    """(address, port) of an ssh host: ssh.hosts from config, else whatever `ssh -G alias` says."""
    ent = ssh_access.hosts().get(alias)
    if ent:
        return ent[1], ent[2]
    try:
        p = await asyncio.create_subprocess_exec("ssh", "-G", alias, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 5)
    except Exception:
        return None
    kv = dict(line.split(" ", 1) for line in out.decode().splitlines() if " " in line)
    return (kv.get("hostname") or alias), int(kv.get("port") or 22)


async def _two_stage(alias: str | None, command) -> str:
    """Stage 1: TCP connect (skipped for the local machine). Stage 2: run a command with a long timeout, retried
    once. -> 'up' | 'slow' (TCP fine, commands time out: overloaded, e.g. disk-bound) | 'unreachable'."""
    if alias:
        ap = await resolve(alias)
        if ap and not await tcp_ok(*ap):
            return "unreachable"
    for _ in range(2):
        if await command():
            return "up"
    return "slow"


async def probe_worker_host() -> dict:
    """{'ok', 'state', 'load', 'cpus', 'top', 'sessions'}: two-stage, like every other host."""
    res: dict = {}

    async def cmd() -> bool:
        rc, out = await host.sh(LIVE_CMD, CMD_TIMEOUT)
        if rc != 0 or "---" not in out:
            res["err"] = out.strip()[-200:]
            return False
        head, top, procs = (out.split("---", 2) + ["", ""])[:3]
        lines = head.split()
        try:
            load, cpus = float(lines[0]), int(lines[5])
        except Exception:
            load, cpus = 0.0, 1
        res.update(load=load, cpus=cpus, top=" ".join(top.split())[:160], sessions=sessions_in(procs))
        return True
    state = await _two_stage(config.WORKER_HOST or None, cmd)
    if state == "up":
        _LAST_SESSIONS.update(ts=time.time(), sessions=set(res["sessions"]))
    return {"ok": state == "up", "state": state, **res}


_LAST_SESSIONS: dict = {"ts": 0.0, "sessions": None}


def recent_sessions(max_age: float | None = None) -> set | None:
    """The claude sessions running on the worker host as of the last successful probe (None = none recent), so
    the brain's context shows live worker state without probing on every turn."""
    age = 2 * TICK_S if max_age is None else max_age
    if _LAST_SESSIONS["sessions"] is None or time.time() - _LAST_SESSIONS["ts"] > age:
        return None
    return set(_LAST_SESSIONS["sessions"])


async def probe_host(name: str) -> str:
    async def cmd() -> bool:
        return (await ssh_access.run(name, "true", CMD_TIMEOUT, audit=False)).startswith("exit 0")
    return await _two_stage(name, cmd)


def _probe_state(v) -> str:
    """Probe results may be a state string, a bool (True=up, False=no TCP) or an exception."""
    if isinstance(v, str) and v in ("up", "slow", "unreachable"):
        return v
    return "up" if v is True else "unreachable"


def classify(name: str, probe: str, st: dict, now: float, quiet: bool = False) -> tuple[dict, str | None]:
    """Fold one probe into a host's state. -> (new state record, alert line or None).
    up: fine. slow: reachable but commands time out (overloaded); alert only after SLOW_ALERT_S of it.
    down: TCP connect failed DOWN_TICKS ticks in a row; a shorter TCP blip keeps the previous state."""
    st = dict(st or {})
    if probe == "unreachable":
        st["tcp_fail"] = st.get("tcp_fail", 0) + 1
        state = "down" if st["tcp_fail"] >= DOWN_TICKS else (st.get("state") or "up")
    else:
        st["tcp_fail"] = 0
        state = probe
    st["state"] = state
    st["slow_since"] = (st.get("slow_since") or now) if state == "slow" else None
    alert = None
    if not quiet:
        if state == "down" and st.get("alerted") != "down":
            alert, st["alerted"] = f"{name} is DOWN (no connection for {st['tcp_fail']} checks in a row)", "down"
        elif state == "slow" and now - st["slow_since"] >= SLOW_ALERT_S and st.get("alerted") != "slow":
            mins = int((now - st["slow_since"]) / 60)
            alert, st["alerted"] = (f"{name} is up but overloaded (disk-bound?): commands have been timing out for "
                                    f"{mins} min"), "slow"
        elif state == "up" and st.get("alerted") in ("down", "slow"):
            alert, st["alerted"] = f"{name} is reachable again", None
    return st, alert


def _host_line(h: str, st: dict, now: float) -> str:
    s = st.get("state") or "?"
    if s == "slow":
        return f"{h} slow ({int((now - st['slow_since']) / 60)} min)"
    if st.get("tcp_fail") and s != "down":
        return f"{h} {s} (no TCP {st['tcp_fail']}/{DOWN_TICKS})"
    return f"{h} {s}"


# ---------------------------------------------------------------- the audit
NUDGE_IDLE_S = int(60 * float(P("nudge_idle_minutes") or 20))
ORPHAN_GRACE_S = int(60 * float(P("orphan_grace_minutes") or 45))
ORPHAN_QUIET_S = int(60 * float(P("orphan_quiet_minutes") or 10))   # an orphan whose session log is this quiet: resume now
VERIFY_S = float(P("verify_seconds") if P("verify_seconds") is not None else 8)
ESCALATE_NAGS = int(config.get("promises.escalate_after_nags") or 2)
ORPHAN_NOTE = (f"({config.NAME}) Your session was cut off by a {config.NAME} restart and its process ended on the host; "
               "the output since then was lost. Check where you were (git status, your last command and its result), "
               "then continue the task. One line first on where you are.")
NUDGE_PROMPT = (f"({config.NAME}) Proactive check: your project is unfinished and you have been idle. Continue the "
                "task now with the next concrete step (if you were waiting on CI or a background job, check its status "
                "now). If you are blocked on something only the owner can do, call ask_human with one plain question "
                "and your recommendation. If the task is complete, reply with one line starting DONE: and a summary.")
DONE_RX = re.compile(r"^\W*(done|complete|completed|finished)\b", re.I)
_OWNER_RX = re.escape(config.OWNER.lower()) if config.OWNER else "the owner"
WAITING_RX = re.compile(r"\b(waiting (?:for|on) (?:you|the owner|" + _OWNER_RX + r"|your)|need(?:s)? (?:you|your|the owner)|"
                        r"blocked on (?:you|the owner)|only you can|your (?:call|decision|approval|answer|code))\b", re.I)


class Audit:
    def __init__(self):
        self.actions: list[str] = []   # done deterministically (resumed, logged)
        self.alerts: list[str] = []    # the owner should hear these
        self.review: list[str] = []    # needs the brain's judgement
        self.info: list[str] = []      # status, for the report only
        self.reviewed_keys: list[str] = []
        self.nag_ids: list[int] = []   # promises in self.review: nag counters bump only once the brain judged them
        self.promise_sigs: dict = {}
        self.started: list = []        # workers (re)started this audit, verified alive at the end
        self.held: dict = {}           # worker id -> why resume_policy held its auto-resume (explained, not idle)
        self.refused: dict = {}        # worker id -> why _resume refused it (runstate classifies the cause)
        self.deferred = False
        self.open_projects: list[str] = []

    def report(self) -> str:
        sec = [("Done automatically", self.actions), ("Alerts", self.alerts), ("Needs judgement", self.review),
               ("Status", self.info)]
        return "\n".join(f"{h}:\n" + "\n".join(f"- {x}" for x in xs) for h, xs in sec if xs) or "All clear."

    def summary(self) -> str:
        return (f"{len(self.actions)} actions, {len(self.alerts)} alerts, {len(self.review)} reviews"
                + (": " + " | ".join(self.actions + self.alerts)[:900] if self.actions or self.alerts else ""))


def _working(w, sessions: set | None) -> bool:
    """Actually working now: a turn in flight here, or an orphaned session still running on the worker host."""
    if w.busy:
        return True
    ours = w.proc is not None and w.proc.returncode is None
    return bool(sessions) and not ours and w.session_id in sessions


def _alive(w, sessions: set | None) -> bool:
    return w.busy or (w.proc is not None and w.proc.returncode is None) or bool(sessions and w.session_id in sessions)


def _may_resume(wid: str) -> tuple[bool, bool]:
    """(allowed now, limit just reached)."""
    log_ = db.kv_get("resume_log", {}) or {}
    ts = [t for t in log_.get(wid, []) if time.time() - t < RESUME_WINDOW]
    return len(ts) < RESUME_MAX, len(ts) == RESUME_MAX


def _note_resume(wid: str):
    log_ = db.kv_get("resume_log", {}) or {}
    log_[wid] = [t for t in log_.get(wid, []) if time.time() - t < RESUME_WINDOW] + [time.time()]
    db.kv_set("resume_log", log_)


async def _resume(w, why: str, a: Audit, manager, prompt: str | None = None, sessions: set | None = None,
                  next_step: bool = False) -> bool:
    """next_step: the run-state invariant's own start (aetheris.runstate): no resume cap, backoff, wave, compute or
    budget holds it (the owner's rule, 12-27); only the hold, an archive or another agent live in the same repo
    refuse it. Every refusal is kept in a.refused."""
    ok, _ = _may_resume(w.id)
    if not ok and not next_step:
        a.refused[w.id] = f"auto-restarted {RESUME_MAX}x in {RESUME_WINDOW // 3600}h"
        told = db.kv_get("resume_gaveup", {}) or {}
        if told.get(w.id) is None:
            told[w.id] = time.time()
            db.kv_set("resume_gaveup", told)
            a.alerts.append(f"{w.project}: worker {w.id} keeps stopping ({why}); auto-restarted {RESUME_MAX}x in "
                            f"{RESUME_WINDOW // 3600}h, leaving it for a look")
        return False
    from . import resume_policy   # focus mode, paused, per-project backoff, auto-resume cap, waves
    held = (None if next_step else resume_policy.check(w, manager, len(a.started)))
    if held:
        a.info.append(f"{threads.title(w.project)}: {w.id} not restarted ({why}): {held}")
        a.held[w.id] = held
        a.refused[w.id] = held
        db.audit("aetheris", "auto_resume_held", f"{w.id} ({w.project}): {held}"[:400])
        return False
    # spawn guard at resume: DB + live state (a turn in flight here, or a session still running on the host)
    guard = manager.spawn_guard(w.cwd, sessions, exclude=w) if hasattr(manager, "spawn_guard") else (
        "busy" if [x for x in manager.busy_in(w.cwd) if x is not w] else None)
    if guard:
        a.info.append(f"{threads.title(w.project)}: {w.id} not restarted, another worker is active in "
                      f"{config.tilde(w.cwd)}")
        db.audit("aetheris", "auto_resume_refused", f"{w.id} ({w.project}): {guard}"[:400])
        a.refused[w.id] = "another agent is working in the same repo"
        return False
    from .workers import is_archived
    if is_archived(w.project):
        a.refused[w.id] = "archived"
        return False      # archived: never restarted
    from . import governor
    if next_step:
        pass   # the owner's rule (12-27): neither compute nor the budget leaves a project without its agent
    elif not governor.may_auto_resume(w.project):
        a.info.append(f"{threads.title(w.project)}: not restarted ({why}): weekly usage budget is "
                      f"{governor.state()['level']}, only priority projects resume by themselves")
        a.refused[w.id] = f"weekly usage budget is {governor.state()['level']}"
        return False
    ok_, why_ = (True, "") if next_step else governor.may_run(w, manager)
    if not ok_:
        a.info.append(f"{threads.title(w.project)}: not restarted yet ({why}): {why_}")
        a.refused[w.id] = why_
        return False
    try:
        from . import placement
        moved = await placement.rebalance(manager, w)
        if moved:
            db.audit("aetheris", "rebalance", f"{w.id} ({w.project}): {moved}"[:400])
            a.actions.append(f"rebalanced {w.id} ({threads.title(w.project)}): {moved}")
    except Exception as e:      # a failed rebalance never costs the resume: it starts where it is
        log.warning("rebalance %s: %s: %s", w.id, type(e).__name__, e)
    try:
        await w.send(prompt or RESUME_PROMPT.format(why=why))
    except Exception as e:
        a.alerts.append(f"{w.project}: restarting {w.id} failed: {type(e).__name__}: {e}"[:300])
        db.audit("aetheris", "auto_resume_failed", f"{w.id} ({w.project}): {type(e).__name__}: {e}"[:400])
        a.refused[w.id] = f"start failed: {type(e).__name__}: {e}"[:200]
        return False
    _note_resume(w.id)
    resume_policy.note(w.project)
    interrupted = db.kv_get("interrupted_workers", {}) or {}
    if interrupted.pop(w.id, None) is not None:
        db.kv_set("interrupted_workers", interrupted)
    db.audit("aetheris", "auto_resume", f"{w.id} ({w.project}): {why}")
    a.actions.append(f"resumed {w.id} ({threads.title(w.project)}): {why}")
    a.started.append(w)
    return True


async def _verify(a: Audit, manager):
    """Never claim a restart worked without looking: each (re)started worker must still have a live process."""
    if not a.started:
        return
    res = await asyncio.gather(*(manager.verify_started(w, VERIFY_S) for w in a.started), return_exceptions=True)
    for w, r in zip(a.started, res):
        ok, detail = r if isinstance(r, tuple) else (False, repr(r))
        db.audit("aetheris", "auto_resume_verified" if ok else "auto_resume_dead", f"{w.id} ({w.project}): {detail}")
        if not ok:
            a.alerts.append(f"{threads.title(w.project)}: restarted {w.id} but it is not running ({detail})")


def _project_of(text: str, keys) -> str | None:
    low = (text or "").lower()
    for k in sorted(keys, key=len, reverse=True):
        if len(k) >= 3 and (k.lower() in low or threads.title(k).lower() in low):
            return k
    return None


async def audit(manager, act: bool = True, probe_worker_host_fn=None, probe_host_fn=None, pass_health_fn=None,
                bookkeeping: bool | None = None) -> Audit:
    """The deterministic audit. act=False: report only (no restarts, no state writes). bookkeeping=False (the
    brain's own audit tool): restarts happen, but review/nag/snapshot state is left to the loop, so an ad-hoc
    audit never makes the loop skip a review it still owes."""
    bookkeeping = act if bookkeeping is None else (bookkeeping and act)
    from . import hold as _hold

    def acting() -> bool:
        """act, unless a Stop/hold arrived since the tick began: every act phase checks it again, so nothing is
        restarted, resumed or asked after the owner pressed Stop mid-tick."""
        return act and not _hold.active()
    a = Audit()
    now = time.time()
    pc = await (probe_worker_host_fn or probe_worker_host)()
    sessions = pc.get("sessions") if pc.get("ok") else None

    # ---- hosts: two-stage probes; up | slow (overloaded, alert after a while) | down (TCP fails N ticks)
    names = PROBE_HOSTS
    ups = await asyncio.gather(*((probe_host_fn or probe_host)(h) for h in names), return_exceptions=True)
    probes_ = {WS: pc.get("state") or ("up" if pc.get("ok") else "unreachable")} | \
              {h: _probe_state(u) for h, u in zip(names, ups)}
    prev = db.kv_get("proactive_hoststate", {}) or {}
    new = {}
    for h, pr in probes_.items():
        new[h], alert = classify(h, pr, prev.get(h, {}), now, quiet=h in QUIET_HOSTS)
        if alert and bookkeeping:
            a.alerts.append(alert)
    a.info.append("hosts: " + ", ".join(_host_line(h, st, now) for h, st in new.items()))
    if bookkeeping:
        db.kv_set("proactive_hoststate", new)
    if pc.get("ok"):
        a.info.append(f"{WS} load {pc['load']:.1f} on {pc['cpus']} cpus; top: {pc['top']}")
        if pc["load"] > LOAD_FACTOR * pc["cpus"] and (now - (db.kv_get("proactive_load_alert", 0) or 0)) > 3600:
            a.alerts.append(f"{WS} is overloaded: load {pc['load']:.0f} on {pc['cpus']} cpus (top: {pc['top']})")
            if bookkeeping:
                db.kv_set("proactive_load_alert", now)

    # ---- mass stops: working last tick, not working now, and no turn finished in between
    snap = db.kv_get("proactive_snapshot", {}) or {}
    prev_working = snap.get("working", {}) if now - snap.get("ts", 0) < 3 * TICK_S else {}
    working_now = {w.id: w.turns for w in manager.workers.values() if _working(w, sessions)}
    dropped = [wid for wid, turns in prev_working.items()
               if wid not in working_now and (manager.get(wid) is None or manager.get(wid).turns <= turns)]
    if len(dropped) >= MASS_STOP_MIN and sessions is not None:
        causes = []
        if STARTED > snap.get("ts", 0):
            causes.append(f"{config.NAME} restarted (service restart or deploy) and cut the links to the workers")
        if pc.get("state") == "slow":
            causes.append(f"{WS} overloaded (commands timing out, likely disk-bound)")
        elif not pc.get("ok"):
            causes.append(f"{WS} was unreachable")
        elif pc["load"] > LOAD_FACTOR * pc["cpus"]:
            causes.append(f"{WS} overloaded (load {pc['load']:.0f}/{pc['cpus']} cpus, top: {pc['top']})")
        stopped = [wid for wid in dropped if (manager.get(wid) is None or manager.get(wid).status == "stopped")]
        if stopped:
            causes.append(f"deliberate stop of {', '.join(stopped)}")
        cause = "; ".join(causes) or "unknown (they exited together; see journalctl --user -u aetheris)"
        msg = f"mass stop: {len(dropped)} workers stopped at once ({', '.join(dropped)}). Root cause: {cause}"
        log.warning(msg)
        if acting():
            db.audit("aetheris", "mass_stop", msg)
        a.alerts.append(msg)
        if acting():  # only the workers that were stopped on purpose stay stopped (one /stop never gags the rest)
            for wid in dropped:
                w = manager.get(wid)
                if w and w.status != "stopped" and not _alive(w, sessions):
                    if not await _resume(w, "mass stop: " + cause[:120], a, manager, sessions=sessions) \
                            and w.id in a.held:
                        # held (wave, cap, backoff): remembered as interrupted, so a later tick resumes it
                        it = db.kv_get("interrupted_workers", {}) or {}
                        it.setdefault(w.id, now)
                        db.kv_set("interrupted_workers", it)
    if bookkeeping:
        db.kv_set("proactive_snapshot", {"ts": now, "working": working_now})

    # ---- workers cut off by a restart but still running: re-attach them (a detached agent: input and output at
    # its byte offset; else a session-log relay). The outcome is reported, never assumed (the audit used to say
    # "re-attached" for attaches that then timed out, live 12-25)
    owner_lines: list[str] = []
    reattached_live: set[str] = set()      # re-attached this tick and still running on the host: working
    if acting() and sessions and hasattr(manager, "reattach_orphans"):
        ids = manager.reattach_orphans(sessions)
        res = (await manager.orphan_results(ids, float(config.get("stall.reattach_wait_seconds") or 20))
               if ids and hasattr(manager, "orphan_results") else {wid: "relay" for wid in ids})
        for wid in ids:
            w_ = manager.get(wid)
            name = threads.title(w_.project) if w_ else wid
            out = res.get(wid, "relay")
            if out == "relay":
                a.actions.append(f"re-attached the output of the agent in thread '{name}' after a restart")
            elif out == "attached":
                if w_:
                    reattached_live.add(threads.canonical(w_.project))
                a.actions.append(f"re-attached the agent in thread '{name}' after a restart (it kept running)")
                owner_lines.append(f"{name}: cut off by a restart, still running on its host; re-attached, its "
                                   "output flows again")
            elif out in ("pending", "waiting"):
                a.actions.append(f"re-attaching the agent in thread '{name}': its host is slow to answer; the link "
                                 "is kept and its output follows when it does")
            elif out == "gone":
                a.info.append(f"{name}: cut off by a restart and its agent has ended on the host; resumed in the "
                              "same session below")
            else:
                a.info.append(f"{name}: re-attaching after a restart failed ({out}); tried again next tick")
    # ---- duplicates: one canonical worker per repo; superseded, inactive records are retired (needs live sessions)
    if acting() and hasattr(manager, "retire_duplicates"):
        for old, keep in await manager.retire_duplicates(sessions, "proactive audit"):
            a.actions.append(f"retired duplicate {old}: superseded by {keep}, the repo's canonical worker")

    # ---- projects: verify the LIVE state of each open project's canonical worker, never the DB status
    rows = db.q("SELECT * FROM workers ORDER BY created")
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(threads.canonical(r["project"]), []).append(r)
    ps = db.kv_get("project_state", {}) or {}
    rv = db.kv_get("proactive_reviewed", {}) or {}
    interrupted = db.kv_get("interrupted_workers", {}) or {}
    pending = {r["worker_id"] for r in db.q("SELECT worker_id FROM questions WHERE status='pending'")}
    one_per_repo = config.get("behaviour.one_agent_per_repo", True)
    live_by_project: dict[str, str] = {}
    limbo_seen: dict[str, str] = {}
    open_keys: dict[str, object] = {}      # open project -> its lead worker row (for the closing invariant)
    busy_keys: set[str] = set()            # a turn in flight (really working)
    explained: dict[str, str] = {}         # open, not working, but with a recorded reason to wait this tick
    owner_paused: dict[str, str] = {}      # left alone by the owner's word (hard stop, focus): a valid reason
    from . import runstate
    two_state = runstate.enabled()
    try:
        scheduled = await runstate.scheduled_states() if two_state else {}
    except Exception:
        scheduled = {}
    if two_state and acting():
        # two states only: 'waiting' is neutralised, questions pending too long are answered with the
        # recommendation, and answers to questions whose ask_human already returned go to their agents
        for k in runstate.neutralise_waiting():
            a.actions.append(f"{threads.title(k)}: was 'waiting'; active again, its note bundled for {config.OWNER}")
        for k in runstate.neutralise_paused():
            a.actions.append(f"{threads.title(k)}: was 'paused'; active again, its agent restarts")
        ps = db.kv_get("project_state", {}) or {}
        for qid in runstate.auto_answer(now):
            a.actions.append(f"auto-answered {qid} with the recommended option (pending too long)")
        try:
            for qid in await runstate.deliver_detached(manager):
                a.actions.append(f"gave the answer to {qid} to its agent")
        except Exception:
            log.exception("runstate: delivering detached answers failed")
    for key, rs in by.items():
        latest = _lead(rs)
        st = ps.get(key, {})
        if key in scheduled and st.get("state") != "done":
            # a timer-driven job (runstate.scheduled): it runs on its timer; never resumed or flagged idle
            a.info.append(f"{threads.title(key)}: {scheduled[key]}")
            open_keys[key] = latest
            explained[key] = scheduled[key]
            continue
        if latest["status"] in ("stopped", "gone"):
            # deliberately stopped or superseded. Not archived and not paused = still an open project with no agent:
            # the closing invariant makes sure it gets an answer (it used to be skipped forever)
            from .workers import owner_stopped
            if latest["status"] == "stopped" and latest["id"] in owner_stopped():
                # hard-stopped by the owner: nothing restarts or asks about it; the owner's message resumes it
                if not two_state:
                    a.info.append(f"{threads.title(key)}: stopped by the owner (resumes when the owner writes to it)")
                    owner_paused[key] = "its agent was stopped by the owner"
                    continue
                # the owner's rule (12-27): no "resumes on the next message" agents; it is restarted below
            if st.get("state") not in ("done", "paused"):
                open_keys[key] = latest
            continue
        if st.get("state") == "paused":   # paused by the owner: never resumed, nudged or reviewed by the loop
            a.info.append(f"{threads.title(key)}: paused (resumes when the owner writes in its thread)")
            continue
        from . import resume_policy
        if st.get("state") != "done" and not resume_policy.in_focus(key) and not two_state:
            # focus mode ("only these agents"): the loop leaves every other project alone (no resume, nudge, review)
            a.info.append(f"{threads.title(key)}: outside the owner's focus (only "
                          f"{', '.join(sorted(resume_policy.focus() or ()))})")
            owner_paused[key] = "outside the owner's focus list"
            continue
        sig = row_sig(latest)
        if st.get("state") == "done":
            # archived: never resumed, nudged or reviewed, and nothing of it may run. Anything still running
            # (a turn in flight, a copy orphaned by a restart on the worker host) is halted, and nothing of it is
            # asked: questions still pending (raised before it was archived) are cancelled.
            if acting():
                from . import limbo
                gone = limbo.cancel_questions(key, "its project is archived")
                if gone:
                    a.actions.append(f"cancelled {len(gone)} pending question(s) of {threads.title(key)}: it is "
                                     f"archived ({', '.join(gone)})")
                for r in rs:
                    if r["status"] in ("stopped", "gone"):
                        continue
                    o = manager.get_or_load(r["id"]) if hasattr(manager, "get_or_load") else manager.get(r["id"])
                    if o is not None and (o.busy or o.proc_alive() or (sessions and o.session_id in sessions)):
                        await o.halt("its project is archived")
                        a.actions.append(f"stopped {o.id}: {threads.title(key)} is archived but its agent was "
                                         "still running")
            continue
        w = manager.get_or_load(latest["id"]) if hasattr(manager, "get_or_load") else manager.get(latest["id"])
        if w is None:
            continue
        open_keys[key] = latest
        # other open workers of the same kind in the same repo are superseded: retire them (one agent per repo),
        # unless still busy here or an orphan still inside its allowed window (it may be mid-deploy)
        if acting() and one_per_repo and hasattr(manager, "retire"):
            for r in rs:
                if r["id"] == latest["id"]:
                    continue
                o = manager.get_or_load(r["id"])
                if not o or r["status"] in ("stopped", "gone") or o.cwd != w.cwd or o.kind != w.kind or o.busy:
                    continue
                if o.live_state(sessions) == "orphaned" and now - interrupted.get(o.id, now) < ORPHAN_GRACE_S:
                    continue
                await manager.retire(o, f"superseded by {w.id}")
                a.actions.append(f"retired {o.id} ({threads.title(key)}): superseded by {w.id} in the same repo")
                interrupted.pop(o.id, None)
        ws = [x for x in (manager.get(r["id"]) for r in rs) if x]
        state = w.live_state(sessions)
        live_by_project[key] = f"{w.id} {state}"
        res = " ".join((latest["last_result"] or "").split())
        if key in reattached_live and not any(x.busy for x in ws):
            a.info.append(f"{threads.title(key)}: working (re-attached this tick, still running on its host)")
            busy_keys.add(key)
            continue
        if state == "running" or any(x.busy for x in ws):
            bw = next((x for x in ws if x.busy), w)
            idle = now - (getattr(bw, "last_activity", 0) or now)
            from . import stall as _stall
            if _stall.enabled() and idle >= STALL_S:
                a.info.append(f"{threads.title(key)}: working, silent {int(idle / 60)} min (the stall check below "
                              "diagnoses it)")
            elif idle >= STALL_S:   # a turn in flight but nothing happening: stalled, not working
                flag = f"{bw.id}:{int(getattr(bw, 'last_activity', 0))}"
                told = db.kv_get("stall_told", []) or []
                if flag not in told and acting():
                    a.alerts.append(f"thread '{threads.title(key)}' looks stalled: its agent has done nothing for "
                                    f"{int(idle / 60)} min (last: {(getattr(bw, 'last_step', '') or '?')[:80]})")
                    db.kv_set("stall_told", (told + [flag])[-50:])
            else:
                a.info.append(f"{threads.title(key)}: working ({bw.activity()})")
            busy_keys.add(key)
            continue
        orphan_idle = False
        if state == "orphaned" and acting():
            since = db.kv_get("orphan_since", {}) or {}
            if w.id not in since:
                since[w.id] = now
                db.kv_set("orphan_since", since)
            # cut off longer than the interrupted record knows (an agent not mid-turn at our restart had none, so
            # its orphan "age" stayed 0 and it was never resumed: live 12-25, three agents for over an hour)
            interrupted[w.id] = min(interrupted.get(w.id, now), float(since[w.id]))
        if state == "orphaned" and getattr(w, "orphan_outcome", None) == "gone" and acting():
            # a detached agent whose runner says it ended, while a stray copy of its session still shows on the
            # host: never left "orphaned"; resumed in the same session now (the start reaps the stray copy)
            if await _resume(w, "cut off by a restart and its process ended (output lost)", a, manager,
                             prompt=ORPHAN_NOTE, sessions=sessions):
                busy_keys.add(key)
                w.orphan_outcome = None
                owner_lines.append(f"{threads.title(key)}: cut off by a restart and its process had ended; resumed "
                                   "in the same session with a note to check where it was")
            else:
                explained[key] = "cut off by a restart, its process ended; resume refused (see the audit)"
            continue
        if state == "orphaned":
            quiet = await session_quiet_s(w.session_id)
            if getattr(w, "relaying", None) and w.relaying():
                if quiet is None or quiet < ORPHAN_QUIET_S or await session_turn_open(w.session_id):
                    # still working on the host and its output is relayed live into its thread: leave it alone
                    # (resuming it would start a second process on the same session)
                    a.info.append(f"{threads.title(key)}: working (re-attached after a restart; {w.activity()})")
                    busy_keys.add(key)
                    continue
                # re-attached, but its session has been quiet: the process is only waiting for input between
                # turns (it used to count as "working" forever after a restart). Handle it like an idle agent.
                orphan_idle = True
                if w.id in interrupted:
                    interrupted.pop(w.id, None)
                    cur_int = db.kv_get("interrupted_workers", {}) or {}
                    if cur_int.pop(w.id, None) is not None and acting():
                        db.kv_set("interrupted_workers", cur_int)
        if state == "orphaned" and not orphan_idle:
            age = now - interrupted.get(w.id, now)
            if quiet is not None and quiet >= ORPHAN_QUIET_S and not await session_turn_open(w.session_id):
                a.info.append(f"{threads.title(key)}: cut off by a restart and its session log has not changed for "
                              f"{int(quiet / 60)} min (stalled)")
                age = max(age, ORPHAN_GRACE_S)   # nothing is happening in it: resume now instead of waiting
            if age < ORPHAN_GRACE_S or not acting():
                a.info.append(f"{threads.title(key)}: {w.id} orphaned by a restart, still running on {WS} "
                              f"({int(age / 60)} min; resumed when it ends or after {ORPHAN_GRACE_S // 60} min)")
                explained[key] = "orphaned by a restart, its session is still writing"
                continue
            if await _resume(w, f"orphaned by a {config.NAME} restart for {int(age / 60)} min (output was lost)", a,
                             manager, sessions=sessions):
                busy_keys.add(key)
                owner_lines.append(f"{threads.title(key)}: cut off by a restart for {int(age / 60)} min with its "
                                   "output lost; resumed in the same session")
            continue
        if any(r["id"] in pending for r in rs) and not two_state:
            a.info.append(f"{threads.title(key)}: waiting on the owner's answer to a worker question"
                          + (f" ({st['note']})" if st.get("state") == "waiting" and st.get("note") else ""))
            continue
        if st.get("state") == "waiting" and st.get("sig") == sig:
            from . import limbo
            if acting() and not st.get("asked") and not limbo.pending_question(key):
                # marked waiting but nobody was asked anything (e.g. the brain's mark): ask once, so it can't hang
                text = (st.get("note") or "").strip() or limbo.owner_items(latest["last_result"] or "")
                qid = limbo.create_question(w.id, f"{threads.title(key)} is waiting on you: {text[:600]}", key)
                ps2 = db.kv_get("project_state", {}) or {}
                if key in ps2:
                    ps2[key]["asked"] = qid
                    db.kv_set("project_state", ps2)
                a.actions.append(f"{threads.title(key)}: marked waiting without a question; asked the owner ({qid})")
            a.info.append(f"{threads.title(key)}: waiting on the owner ({st.get('note') or 'marked'})")
            if limbo.answered_undelivered(key):
                # its question was answered: the answer goes to its agent below (answered_questions), not a new
                # "what next?" question in the same second (live 12-25: q0b9035, q7c677b)
                explained[key] = "its question was answered; the answer goes to its agent this tick"
            elif st.get("archive_refused"):
                explained[key] = f"waiting on {config.OWNER} to archive it (told once; triage may not archive)"
            continue
        if w.kind == "planner" and latest["status"] != "exited" and latest["id"] not in interrupted \
                and not two_state:
            from . import limbo
            idle_p = now - (latest["last_activity"] or getattr(w, "last_activity", 0) or now)
            if acting() and idle_p >= NUDGE_IDLE_S and not limbo.pending_question(key):
                # an idle planner waits for the owner: make that a question they see, once, instead of silence
                tail = " ".join((latest["last_result"] or "").split())[-600:] or "(no result yet)"
                qid = limbo.create_question(w.id, f"{threads.title(key)}: the planner is waiting for you: {tail}", key)
                mark_project(key, "waiting", f"planner waiting for the owner ({qid})", by="rule")
                ps2 = db.kv_get("project_state", {}) or {}
                ps2.setdefault(key, {})["asked"] = qid
                db.kv_set("project_state", ps2)
                a.actions.append(f"{threads.title(key)}: the planner was idle {int(idle_p / 60)} min waiting for the "
                                 f"owner; asked them ({qid})")
                continue
            a.info.append(f"{threads.title(key)}: planner idle, waiting on the owner in its thread")
            explained[key] = f"planner idle under {NUDGE_IDLE_S // 60} min (asks the owner then)"
            continue
        if sessions is None:
            a.info.append(f"{threads.title(key)}: not checked ({WS} {pc.get('state') or 'unreachable'}, can't resume)")
            explained[key] = f"{WS} unreachable"
            continue
        if latest["id"] in interrupted or latest["status"] == "exited":
            why = f"{config.NAME} restarted mid-turn" if latest["id"] in interrupted else "the worker process exited"
            gone = getattr(w, "orphan_outcome", None) == "gone"   # a late re-attach found its agent ended
            if gone:
                why = "cut off by a restart and its process ended (output lost)"
            if acting() and await _resume(w, why, a, manager, prompt=ORPHAN_NOTE if gone else None,
                                          sessions=sessions):
                busy_keys.add(key)
                if gone:
                    w.orphan_outcome = None
                    owner_lines.append(f"{threads.title(key)}: cut off by a restart and its process had ended; "
                                       "resumed in the same session with a note to check where it was")
            elif not acting():
                a.review.append(f"{threads.title(key)}: {w.id} interrupted ({why}); would be resumed")
            continue
        from . import limbo
        if limbo.enabled() and not limbo.exempt(key):
            # no suspended limbo: a deterministic rule archives (done, verified), resumes (unfinished, or done but
            # the check failed) or makes it WAITING (owner-only items), instead of leaving it to judgement
            limbo.invariant({key}, now, a)
            try:
                outcome = await limbo.handle(w, latest, key, a, manager, sessions, now, act=acting())
            except Exception as e:
                log.exception("limbo rule failed for %s", key)
                limbo.note(key, "unhandled", now)
                outcome = f"unhandled ({type(e).__name__})"
            limbo_seen[key] = outcome
            if outcome in ("awaiting_approval", "reviewing", "sent_gap", "scheduled"):
                explained[key] = {"awaiting_approval": "awaiting the owner's approval (review verdict done)",
                                  "reviewing": "reviewing: Aetheris is reviewing it",
                                  "sent_gap": "its DONE was sent back with the open gaps; it is working on them",
                                  "scheduled": "scheduled: a timer-driven job, it runs on its timer"}[outcome]
            continue
        looks_done = bool(DONE_RX.search(res))
        waits = bool(WAITING_RX.search(res[-600:]))
        if not looks_done and not waits:
            idle_s = now - (getattr(w, "last_activity", 0) or now)
            if idle_s >= NUDGE_IDLE_S:
                if acting():
                    if await _resume(w, f"idle {int(idle_s / 60)} min with the task unfinished", a, manager,
                                     prompt=NUDGE_PROMPT, sessions=sessions):
                        busy_keys.add(key)
                else:
                    a.review.append(f"{threads.title(key)}: {w.id} idle {int(idle_s / 60)} min, unfinished; would "
                                    "be restarted")
                continue
            a.info.append(f"{threads.title(key)}: {w.id} idle {int(idle_s / 60)} min (restarted if still idle at "
                          f"{NUDGE_IDLE_S // 60} min)")
            explained[key] = "just went idle (legacy path)"
            continue
        r = rv.get(key, {})
        n = r.get("n", 0) if r.get("sig") == sig else 0
        gap = REVIEW_BACKOFF[min(n, len(REVIEW_BACKOFF) - 1)]
        if r.get("sig") == sig and now - r.get("ts", 0) < max(gap, TICK_S - 30):
            a.info.append(f"{threads.title(key)}: idle (reviewed, next look in "
                          f"{int((r['ts'] + gap - now) / 60)} min)")
            explained[key] = "reviewed by the brain (legacy path)"
            continue
        res = res if len(res) <= 900 else "…" + res[-900:]
        age = int((now - (latest["created"] or now)) / 3600)
        ev = ""
        if looks_done:   # self-correction (worker_done_trusted): never relay a worker's DONE at face value
            ev = await done_evidence(w.cwd)
            bad = done_contradicted(ev)
            if bad:
                ev += f" — CONTRADICTS DONE: {bad}"
                db.audit("aetheris", "done_contradicted", f"{w.id} ({key}): {bad}")
        what = ("says it is DONE: confirm (check the repo/live result), then mark it done and tell the owner, or "
                "send it the next step. Auto-checked evidence: " + ev + (
                    ". If anything there contradicts DONE (uncommitted/unpushed work, no recent commit), it is NOT "
                    "done: send it back, don't report it" if ev else "")) if looks_done else (
                "says it is waiting on the owner but asked no question: ask the owner yourself in the DM (plainly, "
                "your recommendation included) and mark it waiting, or unblock it yourself")
        a.review.append(f"project {threads.title(key)} (key {key}): newest worker {w.id} [{w.kind}] in "
                        f"{config.tilde(w.cwd)}, live state {state}, {latest['turns']} turns, started {age}h ago, "
                        f"{what}. Task: {(latest['task'] or '')[:200]}. Last result: {res or '(none)'}")
        a.reviewed_keys.append(key)
        explained[key] = "handed to the brain for review (legacy path)"
        if bookkeeping:
            rv[key] = {"sig": sig, "ts": now, "n": n + 1}
    a.open_projects = list(live_by_project)
    if acting():
        # answers first: a project whose question was just answered is not "idle with no next step" (the closing
        # invariant used to ask the owner "what next?" in the same second the answer was delivered)
        from . import limbo as _limbo
        try:
            for k in await _limbo.answered_questions(manager, a) or ():
                explained.setdefault(k, "the answer to its question was acted on this tick")
        except Exception:
            log.exception("limbo: answered questions failed")
        if two_state:
            try:
                for wid in await runstate.throttle(manager, a, now):
                    w_ = manager.get(wid)
                    if w_ is not None:     # pulled back this tick: a compute project now, not running
                        busy_keys.discard(threads.canonical(w_.project))
                        a.refused[wid] = (db.kv_get(runstate.KV_THROTTLED, {}) or {}).get(wid, {}).get("why", "")
            except Exception:
                log.exception("runstate: throttle failed")
            await runstate.enforce(open_keys, busy_keys | reattached_live, manager, a, now, sessions=sessions,
                                   owner_paused=owner_paused, explained=explained)
            try:
                await runstate.govern(manager, a, sessions=sessions, now=now)
            except Exception:
                log.exception("runstate: budget governor failed")
        else:
            closing_invariant(open_keys, busy_keys, explained, manager, a, now)
    if limbo_seen:
        log.info("limbo rule: %d project(s): %s", len(limbo_seen),
                 ", ".join(f"{threads.title(k)}={v}" for k, v in sorted(limbo_seen.items())))
    else:
        log.info("limbo rule: no project in limbo")
    if bookkeeping:
        db.kv_set("proactive_reviewed", rv)
    if acting():  # forget interrupted entries of workers that are gone/retired (fresh read: _resume pops its own)
        cur = db.kv_get("interrupted_workers", {}) or {}
        keep = {k: v for k, v in cur.items() if manager.get(k) is not None and manager.get(k).status != "stopped"}
        if keep != cur:
            db.kv_set("interrupted_workers", keep)
        since = db.kv_get("orphan_since", {}) or {}
        still = {k: v for k, v in since.items()
                 if manager.get(k) is not None and manager.get(k).live_state(sessions) == "orphaned"}
        if still != since:
            db.kv_set("orphan_since", still)

    # ---- stalls: working agents silent stall.minutes are diagnosed and handled by cause (aetheris.stall); the
    # loop acts, an ad-hoc audit (the brain's tool) or a hold only reports. One owner message per tick at most.
    from . import stall
    try:
        owner_lines += await stall.check(manager, a, act=acting() and bookkeeping, resume_fn=_resume)
    except Exception:
        log.exception("stall check failed")
    if acting() and bookkeeping and owner_lines:
        try:
            stall.report_owner(owner_lines)
        except Exception:
            log.exception("stall report failed")

    # ---- secrets vault: probe + self-repair every tick (alerts only on change / expiry warning)
    from . import pass_vault
    if bookkeeping and (pass_health_fn or pass_vault.enabled()):
        try:
            if pass_health_fn is None:
                pass_health_fn = pass_vault.health
            for line in await pass_health_fn():
                (a.actions if "repaired automatically" in line or "works again" in line else a.alerts).append(line)
        except Exception as e:
            log.warning("pass health check failed: %r", e)

    # ---- worker hosts' Claude login (aetheris.worker_hosts): a missing/expired login is loud (urgent event)
    if bookkeeping and config.get("workers.login_check", True):
        try:
            from . import worker_hosts
            for line in await worker_hosts.audit():
                (a.actions if "login back" in line else a.alerts).append(line)
        except Exception as e:
            log.warning("worker login check failed: %r", e)

    # ---- promises: reviewed when due/stale (backoff), or at once when their project changed; escalated when
    # nagged repeatedly. Each line carries the linked project's LIVE state, so the brain checks instead of guessing.
    if acting():
        try:
            for old, keep in collapse_duplicate_promises():
                a.actions.append(f"merged duplicate promise P{old} into P{keep}")
            done_lines, expired = settle_linked_promises()
            a.alerts += done_lines       # delivered: the owner hears it (once), not only a review line
            if expired:
                a.actions.append(f"expired {len(expired)} vague promise(s) with no linked work: "
                                 + ", ".join(f"P{i}" for i in expired))
        except Exception:
            log.exception("promise housekeeping failed")
    psig = db.kv_get("promise_sigs", {}) or {}
    for p in open_promises():
        proj = threads.canonical(p["project"]) if p["project"] else _project_of(p["text"], by.keys())
        ctx, cur = "", ""
        if proj and proj in by:
            lr = _lead(by[proj])
            cur = f"{lr['id']}:{lr['turns']}:{lr['status']}"
            pst = (ps.get(proj) or {}).get("state")
            ctx = (f" — linked project {proj}: worker {live_by_project.get(proj) or lr['id'] + ' ' + lr['status']}"
                   + (f", marked {pst}" if pst else "") + ", last result: "
                   + " ".join((lr["last_result"] or "(none)").split())[-300:])
        changed = bool(cur) and psig.get(str(p["id"])) not in (None, cur)
        due = p["due_ts"] and now >= p["due_ts"]
        working = bool(proj) and (live_by_project.get(proj) or "").endswith(" running")
        if working and not due:
            a.info.append("open promise (its project is working on it) " + promise_line(p))
            if cur:
                a.promise_sigs[str(p["id"])] = cur
            continue
        if acting() and not changed and (p["nags"] or 0) > ESCALATE_NAGS:
            # nagged past the escalation and nothing moved: drop it with a record instead of nagging forever
            promise_resolve(p["id"], f"auto: nagged {p['nags']}x with no progress in its project; dropped", "dropped")
            a.actions.append(f"dropped promise P{p['id']} after {p['nags']} reminders with no progress: "
                             f"{p['text'][:120]}")
            a.alerts.append(f"I dropped a promise nobody acted on after {p['nags']} reminders: {p['text'][:160]} "
                            "(tell the owner once, plainly)")
            continue
        if due and acting():
            told = db.kv_get("promise_due_told", []) or []
            if p["id"] not in told:
                a.alerts.append(f"promise due now (tell the owner where it stands): {p['text'][:200]}")
                db.kv_set("promise_due_told", (told + [p["id"]])[-200:])
        stale = not p["due_ts"] and now - (p["created"] or now) > PROMISE_STALE_S
        if changed or ((due or stale) and now - (p["last_review"] or 0) > PROMISE_BACKOFF):
            esc = (f"ESCALATED (nagged {p['nags']}x, still open): settle it THIS turn: resolve it with concrete "
                   "evidence you checked, do it now, or ask the owner in the DM if only they can unblock it — "
                   if (p["nags"] or 0) >= ESCALATE_NAGS else "")
            a.review.append(esc + "open promise " + promise_line(p) + ctx
                            + (" [its project changed since the last check]" if changed else ""))
            a.nag_ids.append(p["id"])
        else:
            a.info.append("open promise " + promise_line(p))
        if cur:
            a.promise_sigs[str(p["id"])] = cur
    if bookkeeping:
        db.kv_set("promise_sigs", {**psig, **a.promise_sigs})
    seen = db.kv_get("proactive_notes", {}) or {}
    for m in av.active_memories():
        if m["kind"] in ("note", "fact") and TODO_RX.search(m["text"] or ""):
            if now - seen.get(str(m["id"]), 0) > NOTE_BACKOFF:
                a.review.append(f"memory todo #{m['id']}: {m['text'][:300]}")
                seen[str(m["id"])] = now
    if bookkeeping:
        db.kv_set("proactive_notes", seen)
    await _verify(a, manager)
    return a


def disposition(key: str, now: float, latest=None) -> str | None:
    """Why an open, not-working project may sit this tick, or None: archived, waiting with a pending question, or a
    next step sent (resumed recently) / about to be (idle under limbo.idle_minutes)."""
    from . import limbo
    st = (db.kv_get("project_state", {}) or {}).get(key) or {}
    if st.get("state") in ("done", "paused"):
        return st["state"]
    if limbo.pending_question(key):
        return "waiting on the owner's answer"
    if limbo.answered_undelivered(key):
        return "its question was answered; the answer goes to its agent"
    if limbo.just_delivered(key, now, 2 * TICK_S):
        return "the answer to its question was just given to its agent"
    if st.get("state") == "waiting" and st.get("archive_refused"):
        return f"waiting on {config.OWNER} to archive it (told once)"
    e = (db.kv_get(limbo.KV, {}) or {}).get(key) or {}
    if e.get("outcome") in ("resumed", "cooldown") and now - (e.get("at") or 0) < 2 * TICK_S:
        return "next step sent"
    if e.get("outcome") == "held" and now - (e.get("at") or 0) < 2 * TICK_S:
        return "next step held (another agent active in the repo, or the usage budget)"
    if e.get("outcome") in ("awaiting_approval", "reviewing", "sent_gap"):
        return {"awaiting_approval": "reviewed done: awaiting the owner's approval",
                "reviewing": "reviewing: its review is queued for the brain",
                "sent_gap": "sent back with the open gaps of its DONE"}[e["outcome"]]
    if e.get("outcome") == "ci_wait" and now - (e.get("at") or 0) < 2 * TICK_S:
        return "waiting for its CI run to finish"
    if e.get("outcome") == "not_yet" and now - (e.get("at") or 0) < 2 * TICK_S:
        return "just went idle; next step at limbo.idle_minutes"
    if e.get("outcome") == "standby" and e.get("standby_ack"):
        return "done for now; the owner said keep it open and wait for their feedback"
    if e.get("outcome") == "standby" and latest is not None and e.get("sig") == row_sig(latest):
        return "done for now (pinned); the owner was asked what is next"
    return None


def closing_invariant(open_keys: dict, busy_keys: set, explained: dict, manager, a, now: float) -> list[str]:
    """Hard rule after every tick: every open project (not archived, not paused) without a running agent is
    archived, has a next step sent, or waits on the owner with one pending question. Anything else is answered
    here, at once: the owner is asked once what should happen, and it is marked waiting."""
    from . import limbo
    fixed = []
    for key, latest in open_keys.items():
        w = manager.get(latest["id"]) if manager is not None else None
        if key in busy_keys or key in explained or (w is not None and w.busy) or disposition(key, now, latest) \
                or latest["id"] in getattr(a, "held", {}):   # its resume waits on the policy: not idle
            continue
        res = " ".join((latest["last_result"] or "").split())
        tail = res[-500:] or "(no result yet)"
        status = latest["status"]
        text = (f"{threads.title(key)} has no agent working and nothing queued (its agent is {status}; last result: "
                f"{tail}). What should happen next: give it a task, or archive it?")
        qid = limbo.create_question(latest["id"], text, key)
        mark_project(key, "waiting", f"no next step; asked the owner ({qid})", by="rule")
        ps = db.kv_get("project_state", {}) or {}
        if key in ps:
            ps[key]["asked"] = qid
            db.kv_set("project_state", ps)
        line = f"{threads.title(key)}: idle with no next step ({status}); asked the owner what next ({qid})"
        a.actions.append(line)
        db.audit("aetheris", "proactive_invariant", line[:400])
        fixed.append(key)
    return fixed


def note_nags(ids: list[int]):
    """Count a nag only once the brain actually saw the promise (not when its review was deferred)."""
    now = time.time()
    for pid in ids:
        db.ex("UPDATE promises SET last_review=?, nags=nags+1 WHERE id=?", now, pid)


# ---------------------------------------------------------------- the brain step + digest
def _recent_deliveries(hours: float = 3) -> str:
    rows = db.q("SELECT ts, detail FROM audit WHERE action LIKE 'deliver:%' AND ts > ? ORDER BY ts DESC LIMIT 15",
                time.time() - hours * 3600)
    return "\n".join(f"- {av.fmt_ts(r['ts'])}: {r['detail'][:200]}" for r in rows) or "(none)"


def thread_report(a: "Audit", th: dict) -> None:
    """Fold the thread audit into the tick, by THREAD NAME only. A finding is raised once (kv thread_flags);
    nothing is deleted or archived automatically."""
    for c in th["created"]:
        a.actions.append(f"created thread '{c}': an active agent had no thread")
    flags = [f"thread '{n}' has no active agent behind it" for n in th["no_agent"]] + \
            [f"thread '{n}' is done and should be archived" for n in th["should_archive"]] + \
            [f"duplicate threads: {d}" for d in th["duplicates"]]
    flagged = db.kv_get("thread_flags", []) or []
    a.alerts += [f for f in flags if f not in flagged]
    db.kv_set("thread_flags", flags)
    a.info.append(f"threads: {len(th['with_agent'])} with a live agent, {len(th.get('paused', []))} paused "
                  f"({', '.join(th.get('paused', [])) or '-'}), {len(th['waiting'])} waiting on the owner "
                  f"({', '.join(th['waiting']) or '-'}), {len(th['no_agent'])} without an agent")


async def tick(bot, use_llm: bool = True) -> Audit:
    from .brain import brain
    from .workers import manager
    from . import hold
    if hold.active():
        # the owner pressed Stop (or a directive says stop everything): report only. No restarts, nudges, question
        # cards, judgement turns or messages; detached agents are still re-attached (that starts nothing)
        a = await audit(manager, act=False)
        try:
            if hasattr(manager, "reattach_detached"):
                for wid in await manager.reattach_detached():
                    a.info.append(f"re-attached {wid} (its agent kept running)")
        except Exception:
            log.exception("re-attach during hold failed")
        st = hold.state()
        db.audit("aetheris", "proactive_tick", f"on hold ({st['source']}: {st['reason'][:120]}): report only — "
                 + a.summary()[:1200])
        return a
    a = await audit(manager)
    digest, judged, note = "", False, ""
    from .bot import reply_only as _reply_only
    if hasattr(bot, "ensure_agent_threads") and not _reply_only():  # every active agent has its own thread
        try:
            thread_report(a, await bot.ensure_agent_threads(recent_sessions()))
        except Exception:
            log.exception("agent thread check failed")
    if hasattr(bot, "resume_project") and not hold.active():  # timed pauses end by themselves (a paused project used to stay paused for good)
        for key in pauses_ended():
            try:
                out = await bot.resume_project(key, None)
                a.actions.append(f"the pause of '{threads.title(key)}' ended: {out}")
            except Exception:
                log.exception("resuming %s after its pause failed", key)
    for key in done_notices_due():
        a.alerts.append(f"'{threads.title(key)}' was marked done, but no message to the owner mentioned it; "
                        "tell them (within their DM rules)")
    if hasattr(bot, "retry_undelivered"):  # worker notes the main context could not report: retry, or relay
        try:
            r = await bot.retry_undelivered()
            if r:
                a.actions.append(r)
        except Exception:
            log.exception("retrying undelivered events failed")
    if hasattr(bot, "post_progress"):   # thread activity visible: a periodic one-line note per working agent
        for w in [x for x in manager.workers.values() if x.busy]:
            try:
                await bot.post_progress(w)
            except Exception:
                log.debug("progress note failed", exc_info=True)
    if hasattr(bot, "sweep_owner_threads") and not _reply_only():  # Discord hides non-member threads
        try:
            for name in await bot.sweep_owner_threads():
                a.actions.append(f"added the owner to the {name} thread (it was hidden from them)")
        except Exception:
            log.debug("thread membership sweep failed", exc_info=True)
    from . import selfcheck
    if selfcheck.due():   # nightly self-correction audit (archive action=selfcheck runs it on demand)
        try:
            res = await asyncio.to_thread(selfcheck.run)
            a.actions.append(f"self-correction audit: {len(res['cases'])} new admission(s)"
                             + (f", escalated {', '.join(res['escalated'])}" if res["escalated"] else ""))
            if res["escalated"]:
                a.alerts.append("A known failure pattern came back, so its automatic fix was made stricter: "
                                + "; ".join(res["escalated"]))
        except Exception:
            log.exception("selfcheck failed")
    if a.review and use_llm and not hold.active():   # a Stop pressed during the tick: no judgement turn
        waited = 0.0
        while "main" in brain.inflight and waited < JUDGE_WAIT_S:
            await asyncio.sleep(5)
            waited += 5
        if "main" in brain.inflight:
            log.info("proactive: the main conversation is busy; judgement retried in %ss", RETRY_S)
            a.deferred, note = True, f"judgement deferred (main busy), retry in {RETRY_S}s"
            rv = db.kv_get("proactive_reviewed", {}) or {}
            for k in a.reviewed_keys:
                rv.pop(k, None)
            db.kv_set("proactive_reviewed", rv)
        else:
            prompt = (prompts.proactive_brief() + "\n\nAudit:\n" + a.report() + "\n\nRecent deliveries to the owner:\n"
                      + _recent_deliveries())
            try:
                out = (await brain.handle("main", prompt, "background: proactive loop (the owner is not watching)")).strip()
                judged = not brain.failed.get("main")
            except Exception as e:
                log.exception("proactive brain step failed")
                out, note = "", f"brain step failed: {type(e).__name__}: {e}"[:300]
            if not judged and not note:
                note = "brain step failed (main conversation error)"
            from . import app_stream as _as
            from . import hygiene
            if judged and out and not hygiene.is_nothing(out) and _as.stands_alone(out):
                digest = out   # never a failed turn's error text (live: 'budget spent' every 3 min)
    if judged:
        note_nags(a.nag_ids)
    elif a.review and use_llm and not a.deferred:
        a.deferred = True  # failed: retry soon rather than in a whole tick
    # routine auto-resumes/restarts alone never DM the owner: they go to #audit silently. Alerts the main
    # context did not phrase are handed to it as input (never sent as a standalone digest).
    if not digest and a.alerts:
        alert = "; ".join(a.alerts)
        last = db.kv_get("proactive_last_alert", {}) or {}
        if last.get("text") != alert or time.time() - last.get("ts", 0) > DIGEST_REPEAT_S:
            db.kv_set("proactive_last_alert", {"text": alert, "ts": time.time()})
            await bot.report_to_main("the proactive audit raised: " + alert, "normal")
            note += "; alerts handed to the main conversation"
    if not digest and a.actions:
        try:
            await bot.audit_post("Proactive loop:\n" + "\n".join(a.actions))
        except Exception:
            log.debug("audit post failed", exc_info=True)
    if digest:
        last = db.kv_get("proactive_last_digest", {}) or {}
        if last.get("text") != digest or time.time() - last.get("ts", 0) > DIGEST_REPEAT_S:
            sent = await bot.deliver_background(digest, "normal", "proactive loop") or []   # aetheris.hygiene
            ids = [str(getattr(m, "id", "")) for m in sent if getattr(m, "id", None)]
            to_app = any(getattr(m, "app_event", None) is not None or type(m).__name__ in ("AppSent", "Bundled")
                         for m in sent)
            if ids or to_app:  # a confirmed Discord message or app delivery counts as sent (else retried next tick)
                db.kv_set("proactive_last_digest", {"text": digest, "ts": time.time()})
            note += f"; digest {'delivered, discord ids ' + ','.join(ids) if ids else 'NOT delivered (no message id)'}"
            try:
                await bot.audit_post("Proactive loop:\n" + "\n".join(a.alerts + a.actions)
                                     if (a.alerts or a.actions) else "Proactive loop: digest sent")
            except Exception:
                log.debug("audit post failed", exc_info=True)
        else:
            note += "; digest unchanged, not repeated"
    if judged:
        note = ("judged by the main conversation" + note) if note else "judged by the main conversation"
    summary = a.summary() + (f" — {note.lstrip('; ')}" if note else "")
    db.audit("aetheris", "proactive_tick", summary[:1500])
    if a.actions:   # the per-tick report of what the loop fixed by itself
        db.audit("aetheris", "proactive_fixed", "\n".join(f"- {x}" for x in a.actions)[:3900])
    log.info("proactive tick: %s", summary[:500])
    return a


_lock = asyncio.Lock()


async def run_once(bot, use_llm: bool = True) -> Audit | None:
    if _lock.locked():
        return None
    async with _lock:
        db.kv_set("proactive_last_tick", time.time())
        a = await tick(bot, use_llm)
        db.kv_set("proactive_last_tick_done", time.time())
        return a


async def loop(bot, first_delay: float | None = None):
    await asyncio.sleep(STARTUP_DELAY_S if first_delay is None else first_delay)
    while True:
        from . import governor
        delay = TICK_S * governor.tick_factor()   # longer gaps when the weekly usage is over pace
        try:
            a = await run_once(bot)
            if a is not None and a.deferred:
                delay = RETRY_S
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("proactive tick failed")
            db.audit("aetheris", "proactive_tick_failed", f"{type(e).__name__}: {e}"[:500])
            delay = RETRY_S
        await asyncio.sleep(delay)


def stale_for(now: float | None = None) -> float:
    """Seconds since the loop last completed a tick (since startup when it never has)."""
    now = now or time.time()
    last = max(db.kv_get("proactive_last_tick_done", 0) or 0, STARTED + STARTUP_DELAY_S)
    return max(0.0, now - last)


async def watchdog(bot) -> str | None:
    """Self-health: the loop must complete a tick every STALE_ALERT_S. If not: audit it, hand an alert to the main
    conversation (once per episode) and restart the loop task. Returns the alert text or None."""
    if not config.get("proactive.enabled"):
        return None
    age = stale_for()
    from . import governor
    if age < STALE_ALERT_S * max(1.0, governor.tick_factor()):   # the usage governor stretches the tick interval
        if db.kv_get("proactive_stale_alerted"):
            db.kv_set("proactive_stale_alerted", 0)
            db.audit("aetheris", "proactive_recovered", f"loop ticking again after {int(age)}s")
        return None
    task = getattr(bot, "_proactive", None)
    state = "not running" if task is None or task.done() else ("stuck in a tick" if _lock.locked() else "sleeping")
    msg = f"the proactive loop has not completed a tick for {int(age / 60)} min (task {state}); restarted it"
    if task is not None and not task.done():
        task.cancel()
    bot._proactive = asyncio.create_task(_restart_loop(bot))
    db.audit("aetheris", "proactive_stale", msg)
    log.error(msg)
    if not db.kv_get("proactive_stale_alerted"):
        db.kv_set("proactive_stale_alerted", time.time())
        try:
            await bot.report_to_main("self-health: " + msg, "normal")
        except Exception:
            log.exception("watchdog alert failed")
    db.kv_set("proactive_last_tick_done", time.time())  # give the restarted loop a full window
    return msg


def _restart_loop(bot):
    global _lock
    if _lock.locked():
        _lock = asyncio.Lock()  # the stuck tick was cancelled with the old task
    return loop(bot, 5)
