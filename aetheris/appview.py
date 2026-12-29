"""The app's ONE status tag per project, computed here (single source of truth): the app list renders
thread_obj["status"], and the brain's `workers action=view` prints the same strings.

A port of the app's projectStatus (aetheris-app apps/web/lib/project-status.ts, shared cases in its
spec/project-status-cases.json), plus the states the owner's rules made legal (12-28): "awaiting approval"
(verified fully done, the owner asked) and "scheduled" (a timer-driven job). Everything that is neither running,
awaiting approval, scheduled nor archived is an alert (red) - a bug the loop must fix."""
from __future__ import annotations

TONE = {"working": "ok", "reviewing": "info", "between": "info", "restarting": "info", "awaiting": "info",
        "scheduled": "info",
        "blocked": "warn", "archived": "muted", "alert": "danger"}
BLOCKERS = {"paused": "paused", "held": "on hold", "compute": "no compute", "budget": "budget"}


def _q(n: int) -> str:
    return f" {n} open {'question' if n == 1 else 'questions'} for you." if n > 0 else ""


def _make(kind: str, label: str, detail: str) -> dict:
    return {"kind": kind, "label": label, "detail": detail, "tone": TONE[kind], "alert": kind == "alert"}


REVIEW_CAP_S = 150   # "reviewing" past this (no decision) is overdue: red, the review is stuck


def status(t: dict) -> dict:
    """{kind, label, detail, tone, alert} of one project. The owner's spec (12-28 21:20): exactly four states,
      working            an agent runs (a turn in flight, a step just sent, a timer-driven job)
      reviewing          Aetheris is checking it right now (its agent finished a turn), at most ~2 min
      awaiting approval  verified done, or only owner-only items left (listed in the text)
      archived           approved and archived
    Anything the data says outside these is reviewed automatically (it reads "reviewing"); a review that hasn't
    resolved after REVIEW_CAP_S is overdue and red (the only red). The owner's Stop shows as blocked."""
    import time as _t
    b = t.get("status")
    if isinstance(b, dict) and isinstance(b.get("kind"), str) and isinstance(b.get("label"), str) and \
            isinstance(b.get("detail"), str):
        kind = b["kind"] if b["kind"] in TONE else ("alert" if b.get("alert") else "between")
        return {"kind": kind, "label": b["label"], "detail": b["detail"], "tone": TONE[kind],
                "alert": bool(b.get("alert")) or kind == "alert"}
    run = t.get("run") if isinstance(t.get("run"), dict) else None
    rs = (run or {}).get("state")
    reason = (run or {}).get("reason") or ""
    w = t.get("worker") or None
    ws = (w or {}).get("state")
    if t.get("archived"):
        if t.get("archive") == "later":
            return _make("archived", "archived · saved for later", "Not finished: you chose not to work on it now.")
        if t.get("archive") == "unapproved":
            return _make("archived", "archived · no approval on record",
                         "Archived by an older rule, a delegation or a standing instruction: you never approved it "
                         "as done. Restore it or approve it.")
        return _make("archived", "archived · done", "Done, and archived with your approval.")
    if rs == "held":
        return _make("blocked", "blocked · on hold", reason or "Your Stop is on.")
    if ws == "running" or rs in ("running", "starting", "scheduled"):
        act = ((w or {}).get("activity") or "").replace("`", "").strip()
        return _make("working", "working", act if ws == "running" and act else (reason or "An agent is working."))
    if rs == "approval":
        return _make("awaiting", "awaiting approval", reason.replace("awaiting the owner's approval", "Waiting for "
                                                                     "your approval").strip() or
                     "Verified done: waiting for your 'Do you approve this as done?'")
    at = float((run or {}).get("at") or 0)
    mins = int((_t.time() - at) / 60) if at else 0
    return _make("reviewing", f"reviewing · {mins} min" if at else "reviewing",
                 "Aetheris is reviewing it: its agent finished a turn" + (f" {mins} min ago" if at else "") +
                 "; a review not decided within the cap is queued again.")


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
