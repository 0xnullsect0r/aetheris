"""Offline tests for agent capacity (aetheris/workers.py Manager): the cap on live agents (workers.max_agents,
workers.max_agents_standby on the standby), starts in waves (wave_size per wave_seconds), no start while the worker
host is loaded (load per CPU, memory) as read by host_load from host.sh, and capacity_wait giving up with
workers.Capacity after capacity_wait_minutes with exactly one app notice."""
LEGACY_RUNSTATE = True
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, failover, host, workers  # noqa: E402

HOST_OUT = "1.0 0.5 0.3 1/100 123\n32\n40.5"


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def time(self):
        return self.t


class FakeW:
    def __init__(self, wid="w1", alive=True, relay=False, project="Proj"):
        self.id, self.project, self._alive, self._relay = wid, project, alive, relay

    def proc_alive(self):
        return self._alive

    def relaying(self):
        return self._relay


@pytest.fixture
def env(monkeypatch):
    saved = dict(config.C.get("workers", {}))
    config.C["workers"] = dict(saved)
    clock = Clock()
    monkeypatch.setattr(workers, "time", clock)
    monkeypatch.setattr(failover, "on_standby", lambda: False)
    calls = {"sh": [], "emit": [], "sleep": []}

    async def fake_sh(cmd, timeout=60, local=False):
        calls["sh"].append(cmd)
        return 0, HOST_OUT
    monkeypatch.setattr(host, "sh", fake_sh)
    monkeypatch.setattr(workers.app_hub, "emit", lambda *a, **k: calls["emit"].append((a, k)))

    async def fake_sleep(s):
        calls["sleep"].append(s)
        clock.t += s
    monkeypatch.setattr(workers, "asyncio", types.SimpleNamespace(sleep=fake_sleep))
    m = workers.Manager()
    yield types.SimpleNamespace(m=m, clock=clock, calls=calls, cfg=config.C["workers"])
    config.C["workers"] = saved


def run(coro):
    return asyncio.run(coro)


# ---- cap

def test_cap_defaults_and_config(env, monkeypatch):
    assert env.m.cap() == 20
    env.cfg["max_agents"] = 3
    assert env.m.cap() == 3
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    assert env.m.cap() == 8
    env.cfg["max_agents_standby"] = 2
    assert env.m.cap() == 2


def test_cap_blocks_and_excludes_self(env):
    env.cfg["max_agents"] = 2
    a, b = FakeW("a"), FakeW("b")
    env.m.workers = {"a": a, "b": b, "dead": FakeW("dead", alive=False)}
    why = run(env.m.capacity_reason())
    assert why and "2 agents are running (cap 2)" in why
    # the worker asking is not counted against itself
    assert run(env.m.capacity_reason(a)) is None
    # a relaying worker counts as live
    env.m.workers["r"] = FakeW("r", alive=False, relay=True)
    assert "cap 2" in run(env.m.capacity_reason(a))


def test_cap_on_standby(env, monkeypatch):
    env.cfg.update(max_agents=10, max_agents_standby=1)
    env.m.workers = {"a": FakeW("a")}
    assert run(env.m.capacity_reason()) is None
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    assert "cap 1" in run(env.m.capacity_reason())


# ---- waves

def test_waves(env):
    env.cfg.update(wave_size=2, wave_seconds=30)
    env.m.note_start()
    assert run(env.m.capacity_reason()) is None
    env.m.note_start()
    why = run(env.m.capacity_reason())
    assert why == "2 agents started in the last 30 s (waves of 2)"
    env.clock.t += 31
    assert run(env.m.capacity_reason()) is None


def test_note_start_prunes_after_an_hour(env):
    env.m.note_start()
    env.clock.t += 3601
    env.m.note_start()
    assert len(env.m._starts) == 1


# ---- host load

def test_host_load_parses_and_caches(env):
    ld = run(env.m.host_load())
    assert ld == {"load1": 1.0, "cpus": 32, "mem_percent": 40.5}
    run(env.m.host_load())
    assert len(env.calls["sh"]) == 1          # cached
    env.clock.t += 21
    run(env.m.host_load())
    assert len(env.calls["sh"]) == 2


def test_host_load_unreadable(env, monkeypatch):
    async def bad(cmd, timeout=60, local=False):
        return 1, "ssh: connect failed"
    monkeypatch.setattr(host, "sh", bad)
    assert run(env.m.host_load()) == {}

    async def boom(cmd, timeout=60, local=False):
        raise OSError("no ssh")
    monkeypatch.setattr(host, "sh", boom)
    env.clock.t += 30
    assert run(env.m.host_load()) == {}
    # unreadable load never blocks a start
    assert run(env.m.capacity_reason()) is None


def test_load_limits(env, monkeypatch):
    out = {"v": "28.0 1 1 1/1 1\n32\n40.5"}   # 0.875 per CPU > 0.85 default

    async def sh(cmd, timeout=60, local=False):
        return 0, out["v"]
    monkeypatch.setattr(host, "sh", sh)
    why = run(env.m.capacity_reason())
    assert why == "the worker host is loaded (28.0 on 32 CPUs)"
    env.cfg["max_load_per_cpu"] = 1.0
    assert run(env.m.capacity_reason()) is None
    out["v"] = "1.0 1 1 1/1 1\n32\n91.2"
    env.clock.t += 30
    assert run(env.m.capacity_reason()) == "the worker host's memory is 91% used"
    env.cfg["max_mem_percent"] = 95
    assert run(env.m.capacity_reason()) is None


def test_mock_output_is_under_limits(env):
    assert run(env.m.capacity_reason()) is None


# ---- capacity_wait

def test_capacity_wait_returns_when_room(env):
    run(env.m.capacity_wait(FakeW("me", alive=False)))
    assert env.calls["emit"] == [] and env.calls["sleep"] == []


def test_capacity_wait_raises_after_deadline_one_notice(env):
    env.cfg.update(max_agents=1, capacity_wait_minutes=2)
    env.m.workers = {"a": FakeW("a")}
    me = FakeW("me", alive=False, project="Proj")
    t0 = env.clock.t
    with pytest.raises(workers.Capacity) as ei:
        run(env.m.capacity_wait(me))
    assert "Proj's agent can't start now" in str(ei.value) and "cap 1" in str(ei.value)
    assert len(env.calls["emit"]) == 1
    (thread, kind, data), _ = env.calls["emit"][0]
    assert kind == "notice" and data["text"].startswith("Waiting to start: 1 agents are running (cap 1)")
    assert 120 <= env.clock.t - t0 <= 140
    assert all(s == 10 for s in env.calls["sleep"])
    rows = db.q("SELECT detail FROM audit WHERE action='capacity_wait' AND detail LIKE 'me (Proj)%'")
    assert len(rows) == 1


def test_capacity_wait_starts_once_room_frees(env):
    env.cfg.update(max_agents=1, capacity_wait_minutes=5)
    a = FakeW("a")
    env.m.workers = {"a": a}
    real = env.calls["sleep"]

    async def sleep_and_free(s):
        real.append(s)
        env.clock.t += s
        if len(real) == 3:
            a._alive = False
    workers.asyncio.sleep = sleep_and_free
    run(env.m.capacity_wait(FakeW("me", alive=False)))
    assert len(real) == 3 and len(env.calls["emit"]) == 1


def test_concurrent_waiters_respect_wave(env):
    env.cfg.update(wave_size=2, wave_seconds=60, capacity_wait_minutes=1)
    started = []

    async def ensure_running(w):
        # mirrors Worker.ensure_running: capacity_wait, then an awaited spawn, then note_start
        await env.m.capacity_wait(w)
        await real_asyncio.sleep(0)
        env.m.note_start()
        started.append((w.id, env.clock.t))

    async def main():
        ws = [FakeW(f"w{i}", alive=False) for i in range(5)]
        res = await real_asyncio.gather(*(ensure_running(w) for w in ws), return_exceptions=True)
        return res
    real_asyncio = asyncio
    t0 = env.clock.t
    run(main())
    # only one wave (2) may start at once; the rest must wait for the next wave window
    assert len([1 for _, t in started if t == t0]) <= 2
