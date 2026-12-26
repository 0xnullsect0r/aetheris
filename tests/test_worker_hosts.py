"""Offline: worker hosts as first-class SDK hosts. The login health check (aetheris.worker_hosts: parse, alert loudly
once per window, report recovery), the host's worker env file (agent_runner.worker_env: only the login key), per-host
agent limits (workers.agent_limits_json with a host override), and the provisioning script's syntax."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import agent_runner, config, db, events, host, worker_hosts, workers  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_parse_login_status():
    assert worker_hosts.parse('{"loggedIn": true, "authMethod": "oauth_token"}') == (True, "oauth_token")
    ok, d = worker_hosts.parse('{\n  "loggedIn": false\n}')
    assert not ok and "not logged in" in d
    assert worker_hosts.parse("NO_CLAUDE")[0] is False
    assert worker_hosts.parse("")[0] is False
    assert worker_hosts.parse("Error: login expired")[0] is False


@pytest.fixture
def two_hosts(monkeypatch):
    workers_cfg = config.C.setdefault("workers", {})
    monkeypatch.setitem(workers_cfg, "hosts", {"srv": {"target": "user@192.0.2.30", "label": "the server",
                                                       "limits": {"memory_max": "4G"}}})
    monkeypatch.setattr(config, "WORKER_HOST", "box")
    db.kv_set(worker_hosts.KV, {})
    posted = []
    monkeypatch.setattr(events, "post", lambda kind, w=None, text="", key=None, urgency="normal": posted.append(
        (kind, text, key, urgency)))
    return posted


def test_audit_alerts_loudly_once_then_reports_recovery(two_hosts, monkeypatch):
    posted = two_hosts
    state = {"srv": '{"loggedIn": false}', "box": '{"loggedIn": true, "authMethod": "claude.ai"}'}

    async def fake_sh(cmd, timeout=60, local=False, target=None):
        return 0, state["srv" if target == "user@192.0.2.30" else "box"]
    monkeypatch.setattr(host, "sh", fake_sh)
    lines = asyncio.run(worker_hosts.audit(force=True))
    assert any("NO Claude login" in x and "the server" in x for x in lines)
    assert len(posted) == 1 and posted[0][0] == "login" and posted[0][3] == "urgent" and posted[0][2] == "login:srv"
    asyncio.run(worker_hosts.audit(force=True))            # still broken: no second alert inside the window
    assert len(posted) == 1
    state["srv"] = '{"loggedIn": true, "authMethod": "oauth_token"}'
    lines = asyncio.run(worker_hosts.audit(force=True))
    assert any("login back" in x for x in lines) and len(posted) == 1


def test_audit_runs_only_when_due(two_hosts, monkeypatch):
    calls = []

    async def fake_sh(cmd, timeout=60, local=False, target=None):
        calls.append(target)
        return 0, '{"loggedIn": true}'
    monkeypatch.setattr(host, "sh", fake_sh)
    asyncio.run(worker_hosts.audit(force=True))
    n = len(calls)
    asyncio.run(worker_hosts.audit())                       # just checked: not due yet
    assert len(calls) == n


def test_unreachable_host_is_reported(two_hosts, monkeypatch):
    async def fake_sh(cmd, timeout=60, local=False, target=None):
        return 124, "(timed out)"
    monkeypatch.setattr(host, "sh", fake_sh)
    res = asyncio.run(worker_hosts.check_all())
    assert all(not r["ok"] for r in res.values()) and "timed out" in res["srv"]["detail"]


def test_worker_env_takes_only_the_login_key(tmp_path, monkeypatch):
    f = tmp_path / "worker.env"
    f.write_text("CLAUDE_CODE_OAUTH_TOKEN=placeholder-value-for-tests\nOTHER=nope\n# comment\n")
    monkeypatch.setenv("AETHERIS_WORKER_ENV", str(f))
    assert agent_runner.worker_env() == {"CLAUDE_CODE_OAUTH_TOKEN": "placeholder-value-for-tests"}
    monkeypatch.setenv("AETHERIS_WORKER_ENV", str(tmp_path / "missing"))
    assert agent_runner.worker_env() == {}


def test_agent_env_carries_the_hosts_login(tmp_path, monkeypatch):
    f = tmp_path / "worker.env"
    f.write_text("CLAUDE_CODE_OAUTH_TOKEN=placeholder-value-for-tests\n")
    monkeypatch.setenv("AETHERIS_WORKER_ENV", str(f))
    env = agent_runner.agent_env({"PATH": "/usr/bin"}, str(ROOT))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "placeholder-value-for-tests"


def test_per_host_limits_override_the_global_ones(two_hosts, monkeypatch):
    import json
    monkeypatch.setitem(config.C["workers"], "limits", {"memory_max": "12G", "tasks_max": 2048})
    assert json.loads(workers.agent_limits_json()) == {"memory_max": "12G", "tasks_max": 2048}
    assert json.loads(workers.agent_limits_json("srv")) == {"memory_max": "4G", "tasks_max": 2048}
    assert json.loads(workers.agent_limits_json("nope"))["memory_max"] == "12G"


def test_standby_limits_apply_only_while_failed_over(monkeypatch):
    """The standby is the brain VM: its agents get workers.standby.limits so the brain keeps its headroom."""
    import json
    from aetheris import failover
    monkeypatch.setitem(config.C["workers"], "limits", {"memory_max": "12G", "slice_memory_high": "70%"})
    monkeypatch.setitem(config.C["workers"], "standby", {"host": "x@y", "limits": {"slice_memory_high": "6G",
                                                                                  "slice_memory_max": "8G"}})
    monkeypatch.setattr(failover, "on_standby", lambda: False)
    assert json.loads(workers.agent_limits_json())["slice_memory_high"] == "70%"
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    assert json.loads(workers.agent_limits_json()) == {"memory_max": "12G", "slice_memory_high": "6G",
                                                       "slice_memory_max": "8G"}


def test_provisioning_script_is_valid_bash_and_never_puts_the_token_on_argv():
    script = ROOT / "scripts/provision-worker-host.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    assert "printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\\n' \"$TOKEN\" | U" in text   # over stdin to the host
    assert "umask 077" in text
