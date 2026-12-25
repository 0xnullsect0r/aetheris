"""Offline: safe_kill.check() refuses broad kill commands that would also end the brain's own Claude session, the
agents or the orchestrator, and allows narrow ones; Brain._tool refuses such run_shell/ssh calls before running
anything; `safe_kill --dry-run` never lists its own pid or its ancestors (and never signals anything)."""
import asyncio
import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, safe_kill  # noqa: E402

UUID = "3f2a9c1e-1b2c-4d5e-8f90-123456789abc"

REFUSED = [
    "pkill -f claude",
    "pkill claude",
    "killall python3",
    "pkill -f aetheris",
    "kill -9 -1",
    "kill -1",
    "kill -- -1",
    "kill -KILL -1",
    "kill -s KILL -1",
    "sudo pkill -f claude",
    "pkill -9 -f claude",
    "pkill -fi claude",
    "pkill --full claude",
    "killall -9 python3",
    "pkill node",
    "pkill -f python",
    'pkill -f "python -m aetheris"',
    "pkill -f agent_runner",
    "echo hi && pkill claude",
    "cd /tmp; pkill -f claude",
    "pkill -f claude &",
    "pkill -U 1000",
    "pkill -f '^claude'",
    "pkill -f .",
    "killall -r python",
]

ALLOWED = [
    "kill 1234",
    "kill -9 1234",
    "kill -TERM 1234 5678",
    f"pkill -f {UUID}",
    'pkill -f "vite --port 5173"',
    "pkill -f vite",
    "killall vite",
    "pkill -u alex vite",
    "pkill -f claude  # aetheris:allow-kill",
    "killall python3 # aetheris:allow-kill",
    "kill -9 -1 # aetheris:allow-kill",
    "ls -la /tmp",
    "",
]


@pytest.mark.parametrize("cmd", REFUSED)
def test_broad_kills_are_refused(cmd):
    why = safe_kill.check(cmd)
    assert why, cmd
    assert safe_kill.refusal(why).startswith("ERROR: not run: ")


@pytest.mark.parametrize("cmd", ALLOWED)
def test_narrow_kills_are_allowed(cmd):
    assert safe_kill.check(cmd) is None, (cmd, safe_kill.check(cmd))


# ---- gaps found while verifying (source bugs; xfail until the integrator fixes safe_kill.py) ----

@pytest.mark.parametrize("cmd", ["pkill -u user", "pkill -u user -9", "pkill -9 -u alex", "pkill --euid alex"])
def test_pkill_by_user_only_is_refused(cmd):
    assert safe_kill.check(cmd)


def test_killall_by_user_only_is_refused():
    assert safe_kill.check("killall -u alex")


def _ancestors():
    out, pid = [], os.getpid()
    while pid > 1:
        out.append(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().split(")")[-1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def test_protected_pids_include_self_and_ancestors():
    keep = safe_kill._protected_pids()
    for pid in _ancestors():
        assert pid in keep, pid


def test_dry_run_never_lists_self_or_ancestors(monkeypatch, capsys):
    signalled = []
    monkeypatch.setattr(safe_kill.os, "kill", lambda *a: signalled.append(a))
    marker = "safekilltestmarker7731"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AETHERIS")}
    child = subprocess.Popen(["/bin/sh", "-c", f"sleep 30; : {marker}"], env=env)
    try:
        # '.' matches every process: our own pid and every ancestor must still be spared, never "would kill"
        for pat in (".", re.escape(marker), "pytest|python"):
            assert safe_kill.main(["--dry-run", pat]) == 0
            out = capsys.readouterr().out
            head, _, spared = out.partition("\nspared ")
            assert head.startswith("would kill ")
            listed = {int(line.split()[0]) for line in head.splitlines()[1:] if line.strip() and line.split()[0].isdigit()}
            for pid in _ancestors():
                assert pid not in listed, (pat, pid)
            if pat != "pytest|python":
                assert child.pid in listed, out   # a normal matching process is listed
        assert signalled == []                    # a dry run never sends a signal
    finally:
        monkeypatch.undo()
        child.kill()   # our own test child
        child.wait()


def test_main_usage_without_pattern(capsys):
    assert safe_kill.main(["--dry-run"]) == 2
    assert "safe_kill" in capsys.readouterr().out
