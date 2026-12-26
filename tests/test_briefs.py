"""Worker briefs: the per-task time budget, the no-test-lab rule and the efficiency rules in the builder and planner
prompts, the brief-writing guidance in the orchestrator's prompt and workers tool, and the briefs.* defaults.
Run: .venv/bin/python -m pytest -q tests/test_briefs.py"""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, config, prompts  # noqa: E402

SHIP = ("If the deliverable is not produced within N minutes, ship a first version of it as it is and report "
        "what's missing in one line; don't keep polishing.")


def _flat(s: str) -> str:
    return " ".join(s.split())


def _with(over: dict):
    """Temporarily override briefs.* in the live config."""
    class _Ctx:
        def __enter__(self):
            self.old = dict(config.C.get("briefs") or {})
            config.C["briefs"] = {**self.old, **over}

        def __exit__(self, *a):
            config.C["briefs"] = self.old
    return _Ctx()


def test_defaults_and_example():
    c = config.load(Path("/nonexistent"))
    assert c["briefs"] == {"default_minutes": 20, "max_minutes": 90}
    assert prompts.budget_minutes() == (20, 90)
    import yaml
    ex = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.example.yaml").read_text())
    assert ex["briefs"] == {"default_minutes": 20, "max_minutes": 90}


def test_bad_budget_config_is_sanitised():
    with _with({"default_minutes": "x", "max_minutes": 0}):
        assert prompts.budget_minutes() == (20, 90)
    with _with({"default_minutes": 200, "max_minutes": 60}):
        assert prompts.budget_minutes() == (60, 60)   # default never above the cap
    with _with({"default_minutes": 15, "max_minutes": 45}):
        b = _flat(prompts.builder_prompt())
        assert "none: 15; over 45 counts as 45" in b
        assert "up to 45; unsure: 15" in _flat(prompts.system_prompt())


def test_builder_prompt_rules():
    b = _flat(prompts.builder_prompt())
    for rule in ('"Time budget: N min" line (none: 20; over 90 counts as 90)',
                 "Note the start time (`date`) when you begin and check `date` before each long step",
                 "ship a first version of it as it is and report what's missing in one line (tell_owner); "
                 "don't keep polishing",
                 "Deliverable first: write the file or change that was asked for",
                 "cheapest real check (lint, a unit test, a dry run)",
                 "Never set up servers, emulators, VMs, test worlds or mock infrastructure unless the task "
                 "explicitly asks for it or Alex approved it",
                 "Heavy tools (emulators, game servers, game engines, Blender, full gradle builds) only when",
                 "one at a time, shut down when done",
                 "Batch downloads and installs into one script or step", "prefer tools already installed",
                 "instead of long sleep/poll loops",
                 "Report it right away (ask_human or tell_owner) instead of working around it for hours"):
        assert rule in b, rule
    assert "{" not in prompts.builder_prompt()   # every placeholder filled


def test_planner_prompt_rules():
    p = _flat(prompts.planner_prompt("/tmp/x/PLAN.md"))
    for rule in ("never set up servers, emulators, VMs, test worlds or mock infrastructure",
                 '"Time budget: N min" line (default 20)', "note the start time (`date`)",
                 "what's missing in one line",
                 "give every milestone its deliverable, its cheapest acceptance check and a \"Time budget: N min\" "
                 "line (small file/doc/fix 10-20, feature 30-60, big build up to 90)",
                 "PLAN READY: /tmp/x/PLAN.md"):
        assert rule in p, rule
    assert "{" not in prompts.planner_prompt("/tmp/x/PLAN.md")


def test_orchestrator_brief_guidance():
    s = _flat(prompts.system_prompt())
    for rule in ('"Time budget: N min" (small file/doc/fix 10-20, feature 30-60, big build up to 90; unsure: 20)',
                 SHIP, "names the deliverable (the file or change) and its cheapest real check",
                 "Split work bigger than 90 min into such tasks",
                 "Never ask for servers, emulators, VMs, test worlds or mock setups"):
        assert rule in s, rule
    w = next(t for t in brain_mod.TOOLS if t["name"] == "workers")["description"]
    assert "'Time budget: N min' line" in w and "a new task gets its own 'Time budget: N min' line" in w


def test_time_budget_parse():
    assert prompts.time_budget("Write door.py\nTime budget: 15 min\nIf the deliverable ...") == 15
    assert prompts.time_budget("  time budget: 30 minutes") == 30
    assert prompts.time_budget("Time budget: 500 min") == 90       # capped
    assert prompts.time_budget("no budget here") == 20             # default
    assert prompts.time_budget("Time budget: 0 min") == 20
    assert prompts.time_budget(None) == 20
