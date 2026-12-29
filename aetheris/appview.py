"""The app's ONE status tag per project, computed here (single source of truth): the app list renders
thread_obj["status"], and the brain's `workers action=view` prints the same strings.

A port of the app's projectStatus (aetheris-app apps/web/lib/project-status.ts, shared cases in its
spec/project-status-cases.json), plus the states the owner's rules made legal (12-28): "awaiting approval"
(verified fully done, the owner asked) and "scheduled" (a timer-driven job). Everything that is neither running,
awaiting approval, scheduled nor archived is an alert (red) - a bug the loop must fix."""
from __future__ import annotations

TONE = {"working": "ok", "between": "info", "restarting": "info", "awaiting": "info", "scheduled": "info",
        "watching": "info",
        "blocked": "warn", "archived": "muted", "alert": "danger"}
BLOCKERS = {"paused": "paused", "held": "on hold", "compute": "no compute", "budget": "budget"}


def _q(n: int) -> str:
    return f" {n} open {'question' if n == 1 else 'questions'} for you." if n > 0 else ""


def _make(kind: str, label: str, detail: str) -> dict:
    return {"kind": kind, "label": label, "detail": detail, "tone": TONE[kind], "alert": kind == "alert"}


def status(t: dict) -> dict:
    """{kind, label, detail, tone, alert} of one project thread object (archived, paused, pending_questions,
    worker {state, activity, background}, run {state, reason})."""
    b = t.get("status")
    if isinstance(b, dict) and isinstance(b.get("kind"), str) and isinstance(b.get("label"), str) and \
            isinstance(b.get("detail"), str):
        # a status computed upstream wins (the app's rule: "the backend status wins"); an unknown kind keeps its
        # label and reads as an alert when it says so
        kind = b["kind"] if b["kind"] in TONE else ("alert" if b.get("alert") else "between")
        return {"kind": kind, "label": b["label"], "detail": b["detail"], "tone": TONE[kind],
                "alert": bool(b.get("alert")) or kind == "alert"}
    run = t.get("run") if isinstance(t.get("run"), dict) else None
    rs = (run or {}).get("state")
    reason = (run or {}).get("reason") or ""
    w = t.get("worker") or None
    ws = (w or {}).get("state")
    questions = t.get("pending_questions") if isinstance(t.get("pending_questions"), int) else 0
    questions = max(0, questions or 0)

    def say(s: str) -> str:
        return f"{s}{_q(questions)}".strip()
    if t.get("archived"):
        return _make("archived", "archived", "Done, and archived with your approval.")
    blocker = "paused" if t.get("paused") else (rs if rs in BLOCKERS else None)
    if blocker:
        return _make("blocked", f"blocked · {BLOCKERS[blocker]}",
                     say(reason or ("You paused this project." if blocker == "paused" else f"Blocked: {BLOCKERS[blocker]}.")))
    if ws == "running":
        act = ((w or {}).get("activity") or "").replace("`", "").strip()
        return _make("working", "working", say(act or "A turn is in flight."))
    if rs == "approval":
        return _make("awaiting", "awaiting approval",
                     say(reason or "Verified done: waiting for your 'Do you approve this as done?'"))
    if rs == "watching":
        return _make("watching", "watching", say(reason.split(":", 1)[-1].strip() if reason else
                                                 "Nothing left for now; its agent resumes on new work."))
    if rs == "scheduled":
        return _make("scheduled", reason.split(",")[0] if reason.startswith("scheduled") else "scheduled",
                     say(reason or "A timer-driven job: it runs on its schedule."))
    if rs == "archived":
        return _make("alert", "alert · not archived", say(
            "The brain counts it done and archived, but it isn't archived (approved) here: approve the archive or "
            "give it a next step."))
    if rs == "violation":
        return _make("alert", "alert · not running", say(reason or "Not running and no valid reason applies; the "
                                                                    "loop is fixing it."))
    if ws == "suspended":
        return _make("alert", "alert · suspended", say(f"The worker is suspended. {reason}" if reason else
                                                       "The worker is suspended; it should be running or archived."))
    if rs == "starting" or (ws in ("exited", "stopped", "new") and rs == "running"):
        return _make("restarting", "restarting", say(reason or "The loop is starting the next step."))
    if rs == "running" and (ws in ("idle", "background") or not ws):
        if questions:
            return _make("blocked", "blocked · your answer", f"Waiting for your answer:{_q(questions)}")
        waiting = [x.strip() for x in (((w or {}).get("background") or {}).get("waiting_on") or [])
                   if isinstance(x, str) and x.strip()][:3]
        return _make("between", "between turns", reason or (f"Between turns, waiting on {', '.join(waiting)}."
                                                            if waiting else "Between turns; the next one starts soon."))
    if questions:
        return _make("blocked", "blocked · your answer", f"Waiting for your answer:{_q(questions)}")
    what = "waiting" if ws == "background" else (ws if ws and ws != "running" else "no worker")
    return _make("alert", f"alert · {what}", f"The brain reports {'no worker' if what == 'no worker' else 'the worker ' + what} "
                                              "and no run state; a project should be running or archived.")


def view(threads_list: list[dict]) -> tuple[int, list[str]]:
    """(red alerts, one line per project) from the app's thread list, red first."""
    rows = []
    for t in threads_list:
        if t.get("kind") != "project":
            continue
        s = t.get("status") or status(t)
        rows.append((not s["alert"], s["kind"] == "archived", t.get("project") or "", s))
    rows.sort(key=lambda r: r[:3])
    red = sum(1 for r in rows if r[3]["alert"])
    lines = [f"{'RED ' if s['alert'] else ''}{p}: {s['label']} - {s['detail'][:140]}" for _, _, p, s in rows]
    return red, lines
