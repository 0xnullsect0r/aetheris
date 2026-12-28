"""The placement hooks in workers / host / failover: an agent placed on another host runs, reaps, reads its session
and counts capacity there; agents on the default host behave exactly as before (no target passed, failover gates);
nothing starts an agent while it is being moved; failover leaves agents on other hosts alone."""
LEGACY_RUNSTATE = True
import asyncio
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, failover, host, placement, workers  # noqa: E402
from aetheris.workers import manager  # noqa: E402


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    saved = copy.deepcopy(config.C.get("workers", {}))
    config.C["workers"]["hosts"] = {"gpu": {"target": "u@gpu", "remote_dir": "/users/u/aetheris", "max_agents": 1}}
    config.C["workers"]["detached"] = True
    monkeypatch.setattr(config, "WORKER_HOST", "box")
    monkeypatch.setattr(config, "REMOTE_AETHERIS_DIR", "/users/you/aetheris")
    monkeypatch.setattr(failover, "on_standby", lambda: True)    # the default host is failed over to the standby
    db.kv_set(placement.KV, {})
    calls = []

    async def fake_sh(cmd, timeout=60, local=False, **kw):
        calls.append((cmd, kw))
        return 0, "{}\n"
    monkeypatch.setattr(host, "sh", fake_sh)
    yield calls
    config.C["workers"] = saved
    db.kv_set(placement.KV, {})
    placement._MOVING.clear()


def mk(host_id=None, cwd="/users/u/Projects/app"):
    return manager.create("PlaceProj", cwd, "builder", None, "t", host=host_id)


def spec(w):
    """The Agent SDK session spec the detached start passes to _attach_argv (workers have no CLI argv)."""
    from aetheris import worker_sdk
    return worker_sdk.spec_for(w, "m", "", w.mcp_cfg_path(), None, w.started_once, False)


def test_create_assigns_and_the_agent_runs_on_its_host(env):
    w = mk("gpu")
    assert placement.host_id(w) == "gpu" and w.wh() == ("u@gpu", "/users/u/aetheris")
    argv, cwd = w._attach_argv(w._env(), sdk=spec(w))
    assert cwd is None and argv[0] == "ssh" and argv[-2] == "u@gpu"
    remote = argv[-1]
    assert "/users/u/aetheris/.venv/bin/python -m aetheris.agent_runner attach" in remote
    assert " --sdk " in remote and remote.endswith(" -- claude")            # the SDK session, claude on that host
    assert "mkdir -p" in remote and "not on the standby host" not in remote   # the standby gate is the default's
    assert w._runner_py() == ("/users/u/aetheris/.venv/bin/python", "/users/u/aetheris")
    assert w._mcp_cfg_dict()["mcpServers"]


def test_default_agent_is_unchanged(env):
    w = mk(None, cwd="/users/you/Projects/app")
    assert placement.on_default(w) and w.wh() == ("box", "/users/you/aetheris") and w._on() == {}
    remote = w._attach_argv(w._env(), sdk=spec(w))[0][-1]
    assert "not on the standby host" in remote                               # still gated while failed over
    asyncio.run(w.runner("status"))
    assert env[-1][1] == {}                                                  # host.sh called exactly as before


def test_host_calls_go_to_the_agents_host(env):
    w = mk("gpu")
    asyncio.run(w.runner("status"))
    asyncio.run(w.session_log())
    assert [kw for _, kw in env] == [{"target": "u@gpu"}, {"target": "u@gpu"}]
    assert host.argv("true", target="u@gpu")[-2] == "u@gpu" and host.argv("true", target="")[0] == "bash"
    assert host.argv("true")[-2] == "box"


def test_capacity_is_counted_per_host(env, monkeypatch):
    a, b = mk("gpu"), mk("gpu", cwd="/users/u/Projects/b")

    class P:
        returncode = None
    a.proc = P()
    try:
        assert "cap 1" in asyncio.run(manager.capacity_reason(b))
        assert manager.live_count() == 0                                     # not counted on the default host
    finally:
        a.proc = None


def test_nothing_starts_while_moving(env):
    w = mk("gpu")
    placement._MOVING[w.id] = "main"
    with pytest.raises(RuntimeError, match="being moved"):
        asyncio.run(w.ensure_running())


def test_failover_leaves_other_hosts_alone(env, monkeypatch):
    a, b = mk("gpu"), mk(None, cwd="/users/you/Projects/b")
    a.busy = True                                  # busy on gpu: not a reason to wait for the standby to drain

    async def sessions():
        return set()
    monkeypatch.setattr(failover, "standby_sessions", sessions)
    try:
        assert asyncio.run(failover._standby_busy(manager)) is False
        b.busy = True
        assert asyncio.run(failover._standby_busy(manager)) is True
    finally:
        a.busy = b.busy = False
