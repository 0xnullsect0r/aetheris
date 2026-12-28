"""Rebalance on resume (aetheris.placement.rebalance): a light, idle agent on the default host moves to the light
host (git mode only) before an automatic resume; anything else resumes where it is."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import placement  # noqa: E402

LIGHT = placement.Host("light", "user@192.0.2.42", "/srv/worker/aetheris", "/srv/worker", "the light host", 30)
MAIN = placement.Host("main", "", "/srv/main/aetheris", "/srv/main", "the workstation", 20)


class W:
    def __init__(self, busy=False, alive=False):
        self.id, self.project, self.cwd, self.busy, self._alive = "w1", "site", "/srv/main/Projects/site", busy, alive

    def proc_alive(self):
        return self._alive


class M:
    workers = {}


@pytest.fixture
def env(monkeypatch):
    st = {"heavy": False, "admit": None, "mode": "classify", "default": True, "moved": [], "ok": True}
    monkeypatch.setattr(placement, "mode", lambda: st["mode"])
    monkeypatch.setattr(placement, "pcfg", lambda k, d=None: d)
    monkeypatch.setattr(placement, "on_default", lambda w: st["default"])
    monkeypatch.setattr(placement, "light_host", lambda: LIGHT)
    monkeypatch.setattr(placement, "mirror_conflict", lambda h: None)
    monkeypatch.setattr(placement, "live_on", lambda m, hid, exclude=None: 0)

    async def load(h, run=None, max_age=20):
        return {"load1": 1.0, "cpus": 32, "mem_percent": 5.0}
    monkeypatch.setattr(placement, "host_load", load)
    monkeypatch.setattr(placement, "admits", lambda h, live, ld: st["admit"])

    async def classify(run, cwd, project="", brief="", requested=None):
        return placement.Decision(MAIN if st["heavy"] else LIGHT, st["heavy"], "light work")
    monkeypatch.setattr(placement, "classify", classify)

    async def least(manager, run=None):
        return st.get("least", LIGHT)
    monkeypatch.setattr(placement, "least_loaded", least)
    placement._LAST_REBALANCE[0] = 0.0

    async def move(w, target, **kw):
        st["moved"].append((target, kw))
        return placement.MoveResult(st["ok"], w.id, "main", target, "x")
    st["move"] = move
    return st


def _run(env, w=None, now=1000.0):
    return asyncio.run(placement.rebalance(M(), w or W(), run=None, move=env["move"], now=now))


def test_light_idle_agent_moves_by_git(env):
    assert _run(env).startswith("moved to the light host")
    assert env["moved"] == [("light", {"sync_tree": False, "resume": False, "by": "aetheris"})]


@pytest.mark.parametrize("change", [{"heavy": True}, {"mode": "pinned"}, {"default": False},
                                    {"admit": "load 40 over 30"}, {"least": MAIN}])
def test_stays(env, change):
    env.update(change)
    assert _run(env) is None and env["moved"] == []


@pytest.mark.parametrize("w", [W(busy=True), W(alive=True)])
def test_running_agent_never_moved(env, w):
    assert _run(env, w) is None and env["moved"] == []


def test_refused_move_resumes_in_place(env):
    env["ok"] = False
    assert _run(env) is None and len(env["moved"]) == 1


def test_one_move_per_gap(env):
    assert _run(env, now=1000.0)
    assert _run(env, now=1000.0 + placement.REBALANCE_GAP_S - 1) is None
    assert _run(env, now=1000.0 + placement.REBALANCE_GAP_S + 1)
