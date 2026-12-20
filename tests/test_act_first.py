"""Offline: the act-first rule (fix it, restart its own service if needed, report afterwards), the brain's
workers action=restart_self, and vault write notes reaching the brain and every builder."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, prompts  # noqa: E402
from aetheris.brain import GROUPED, brain  # noqa: E402


def test_act_rule_on_by_default_and_switchable():
    config.C.setdefault("behaviour", {}).pop("act_first", None)
    s = prompts.system_prompt()
    assert "Hard rule: act, don't ask" in s and "restart_self" in s and "say X and I will" in s
    config.C["behaviour"]["act_first"] = False
    assert "Hard rule: act, don't ask" not in prompts.system_prompt()
    config.C["behaviour"].pop("act_first")


def test_vault_write_notes_reach_brain_and_builders():
    sv = config.C.setdefault("secrets_vault", {})
    old = dict(sv)
    sv.update(provider="proton-pass", write_notes="use the writer helper on the brain host (one vault only)")
    try:
        assert "Writing to the vault: use the writer helper" in prompts.system_prompt()
        assert "Password vault writes: use the writer helper" in prompts.builder_prompt()
        sv["write_notes"] = ""
        assert "Writing to the vault" not in prompts.system_prompt()
        assert "Password vault writes" not in prompts.builder_prompt()
    finally:
        sv.clear()
        sv.update(old)


def test_restart_self_schedules_an_idle_restart():
    assert GROUPED["workers"]({"action": "restart_self", "text": "apply the fix"}) == \
        ("restart_self", {"reason": "apply the fix"})
    calls = []

    class Bot:
        def request_restart(self, reason, max_wait=0):
            calls.append(reason)
            return {"scheduled": True, "already": len(calls) > 1}
    old = brain.bot
    brain.bot = Bot()
    try:
        out = asyncio.run(brain._tool("workers", {"action": "restart_self", "text": "apply the fix", "project": None,
                                                  "cwd": None, "worker_id": None, "thread_id": None}, "test"))
        assert out.startswith("restart scheduled") and calls == ["self: apply the fix"]
        out = asyncio.run(brain._tool("workers", {"action": "restart_self", "text": None}, "test"))
        assert out.startswith("restart already scheduled") and calls[-1] == "self: the brain restarted itself"
    finally:
        brain.bot = old
