"""Per-project kind and verdict: one decision the loop, the app list and the brain's `workers list` all share.

Kinds (config runstate.kinds, the brain's `workers action=kind`, kv project_kinds wins):
  one-time   a job with an end (an order, a migration, a debug session): verified done -> archived (on the owner's
             standing instruction, approvals.standing_one_time) or the owner is asked once
  product    an ongoing product (the default): a verified DONE waits for the owner's approval (they decide)
  watcher    watches something external (a review, a delivery, hardware): its agent keeps running its check
  standing   a timer-driven job (runstate.scheduled): "scheduled, next run <time>"

decide() is pure: the replay test (tests/test_verdict_replay.py) drives it with real project states."""
from __future__ import annotations

import re

from . import config, db, threads

KINDS = ("one-time", "product", "watcher", "standing")
KV_KINDS = "project_kinds"


def kind_of(key: str) -> str:
    key = threads.canonical(key)
    k = (db.kv_get(KV_KINDS, {}) or {}).get(key)
    if k in KINDS:
        return k
    conf = {threads.canonical(p): v for p, v in (config.get("runstate.kinds") or {}).items()}
    if conf.get(key) in KINDS:
        return conf[key]
    if key in {threads.canonical(p) for p in (config.get("runstate.scheduled") or {})}:
        return "standing"
    return "product"


def set_kind(key: str, kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    key = threads.canonical(key)
    k = db.kv_get(KV_KINDS, {}) or {}
    k[key] = kind
    db.kv_set(KV_KINDS, k)
    db.audit("aetheris", "project_kind", f"{key}: {kind}")
    return key


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def resolve(name: str, keys=None) -> str | None:
    """A project key from any spelling ("Blue Moon", "blue_moon", "blue-moon", the title): exact canonical
    first, then the normalized key or title; None when nothing or more than one matches."""
    if not (name or "").strip():
        return None
    key = threads.canonical(name)
    if keys is None:
        keys = set((db.kv_get("project_state", {}) or {}).keys())
        keys |= {threads.canonical(r["project"]) for r in db.q("SELECT DISTINCT project FROM workers") if r["project"]}
    if key in keys:
        return key
    n = _norm(name)
    hits = {k for k in keys if _norm(k) == n or _norm(threads.title(k)) == n}
    return hits.pop() if len(hits) == 1 else None


def decide(p: dict) -> tuple[str, str]:
    """(verdict, action) for one project (pure). p: kind, archived, run (run state), result_kind (done | owner |
    unfinished), checked (done check passed), standing (the owner's standing instruction to archive verified
    one-time jobs), busy.
      verdict: archived | working | scheduled | archive | ask-approval | fix-gaps | resume
      action:  none | archive | ask | send-gaps | resume
    The owner's rule (12-28 21:15): a DONE never gets "next step" again; it is awaiting approval (verified), its
    gaps go back once, or with only owner-only items it is "waiting on you". Only unfinished work is resumed."""
    if p.get("archived"):
        return "archived", "none"            # never resumed or restored by the loop
    kind = p.get("kind") or "product"
    if kind == "standing":
        return "scheduled", "none"
    if p.get("busy") or p.get("run") == "running":
        return "working", "none"
    rk = p.get("result_kind") or "unfinished"
    if rk == "owner":
        return "ask-approval", "ask"         # only owner-only/external items left: awaiting approval, items listed
    if rk == "done":
        if not p.get("checked"):
            return "fix-gaps", "send-gaps"
        if kind == "one-time" and p.get("standing"):
            return "archive", "archive"
        return "ask-approval", "ask"
    return "resume", "resume"
