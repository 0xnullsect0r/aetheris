"""The four states the owner allows (12-28 21:20): working, reviewing (<= ~2 min), awaiting approval, archived. The
app renders the backend's status (its rule: "the backend status wins"); anything else reads reviewing and is
reviewed automatically; only a review overdue past REVIEW_CAP_S is red."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import appview  # noqa: E402


def lab(**t):
    s = appview.status(t)
    return s["label"], s["alert"]


def test_only_four_states():
    now = time.time()
    assert lab(archived=True, worker={"state": "running"}) == ("archived · done", False)
    assert lab(archived=True, archive="later") == ("archived · saved for later", False)
    assert lab(worker={"state": "running"}) == ("working", False)
    assert lab(worker={"state": "idle"}, run={"state": "starting", "at": now}) == ("working", False)
    assert lab(worker={"state": "suspended"}, run={"state": "scheduled", "reason": "scheduled, next run 05:00"}) \
        == ("working", False)
    assert lab(worker={"state": "suspended"}, run={"state": "approval", "reason": "awaiting the owner's approval: "
                                                   "only these are left: sign in Play Console"}) == \
        ("awaiting approval", False)
    assert "sign in Play Console" in appview.status({"run": {"state": "approval", "reason":
                                                    "awaiting the owner's approval: only these are left: sign in "
                                                    "Play Console"}})["detail"]
    for t in ({"worker": {"state": "suspended"}}, {"worker": {"state": "idle"}},
              {"worker": {"state": "idle"}, "run": {"state": "violation", "at": now}},
              {"worker": {"state": "exited"}, "run": {"state": "reviewing", "at": now}},
              {"run": {"state": "archived", "at": now}}):
        assert lab(**t)[0].startswith("reviewing") and not lab(**t)[1], t
    assert lab(worker={"state": "idle"}, run={"state": "reviewing", "at": now - 600}) == \
        ("reviewing · 10 min", False)                        # a visible timer; past the cap it is queued again
    assert lab(archived=True, archive="unapproved")[0] == "archived · no approval on record"


def test_an_upstream_status_wins():
    s = appview.status({"worker": {"state": "idle"}, "status": {"kind": "awaiting", "label": "awaiting approval",
                                                                 "detail": "Verified done.", "tone": "info",
                                                                 "alert": False}})
    assert (s["kind"], s["label"]) == ("awaiting", "awaiting approval")


def test_view_counts_red_first():
    red, lines = appview.view([{"kind": "main"},
                               {"kind": "project", "project": "a", "run": {"state": "reviewing",
                                                                          "at": time.time() - 900}},
                               {"kind": "project", "project": "b", "archived": True},
                               {"kind": "project", "project": "c", "worker": {"state": "running"}}])
    assert red == 0 and lines[0].startswith("a: reviewing · 15 min") and lines[-1].startswith("b: archived · done")
