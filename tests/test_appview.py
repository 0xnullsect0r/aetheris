"""The app's status tag computed in the brain (aetheris/appview.py) matches the app's own rules on every shared
case (aetheris-app spec/project-status-cases.json, copied to tests/fixtures), and the owner's new legal states
(awaiting approval, scheduled) are not alerts."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import appview  # noqa: E402

CASES = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "project-status-cases.json")))["cases"]


def test_every_shared_app_case():
    for c in CASES:
        s = appview.status(c["in"])
        assert (s["kind"], s["label"]) == (c["kind"], c["label"]), c["name"]
        if "detail" in c:
            assert s["detail"] == c["detail"], c["name"]


def test_new_legal_states_and_red_alerts():
    s = appview.status({"worker": {"state": "suspended"}, "run": {"state": "approval", "reason": "awaiting"}})
    assert s["label"] == "awaiting approval" and not s["alert"]
    s = appview.status({"worker": {"state": "suspended"}, "run": {"state": "scheduled",
                                                                  "reason": "scheduled, next run Mon 05:00"}})
    assert s["label"] == "scheduled" and not s["alert"]
    red, lines = appview.view([{"kind": "main"},
                               {"kind": "project", "project": "a", "worker": {"state": "suspended"}},
                               {"kind": "project", "project": "b", "archived": True},
                               {"kind": "project", "project": "c", "worker": {"state": "running"}}])
    assert red == 1 and lines[0].startswith("RED a: alert · suspended") and lines[-1].startswith("b: archived")
