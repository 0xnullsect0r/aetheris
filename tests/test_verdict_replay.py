"""Replay: the decision logic over real project states (a private fixture dumped read-only from the live brain:
private/replay/projects-*.json; skipped where it isn't, e.g. CI). Asserts the owner's rules for every project."""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import verdict  # noqa: E402

FIX = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", "private", "replay", "projects-*.json")))


@pytest.mark.skipif(not FIX, reason="no private replay fixture here")
def test_replay_every_project_follows_the_rules():
    projects = json.load(open(FIX[-1]))
    assert len(projects) >= 40
    for p in projects:
        v, act = verdict.decide(p)
        if p["archived"]:
            assert (v, act) == ("archived", "none"), p["project"]          # never resumed or restored
            continue
        if p["kind"] == "product":
            assert act != "archive", p["project"]                          # only the owner archives a product
            if p["result_kind"] == "done" and not p["busy"]:
                assert v in ("ask-approval", "fix-gaps"), p["project"]       # never another "next step"
        if p["kind"] == "one-time" and p["result_kind"] == "done" and p["checked"] and p["standing"]:
            assert (v, act) == ("archive", "archive"), p["project"]
        if p["kind"] == "standing":
            assert v == "scheduled", p["project"]
        assert v != "resume" or p["result_kind"] == "unfinished", p["project"]


EXP = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", "private", "replay", "expected-*.json")))


@pytest.mark.skipif(not (FIX and EXP), reason="no private replay fixture here")
def test_replay_matches_the_owners_own_judgement():
    """The owner's list (private/replay/expected-*.json): done one-time jobs end archived (or are archived now);
    the ones to resume always get work; the unknown ones are never left idle (running, next task or resume)."""
    by = {p["project"]: p for p in json.load(open(FIX[-1]))}
    exp = json.load(open(EXP[-1]))
    for k in exp["done_archive"]:
        p = by.get(k)
        if p is None:
            continue
        v, act = verdict.decide(p)
        assert v in ("archived", "archive", "scheduled"), (k, v)
    for k in exp["resume"] + exp["unknown"]:
        p = by.get(k)
        if p is None or p["archived"]:
            continue
        v, act = verdict.decide(p)
        assert v in ("working", "ask-approval", "resume", "fix-gaps") and act != "archive", (k, v)
