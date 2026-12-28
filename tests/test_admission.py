"""Offline: load/memory admission and spreading across N worker hosts (the owner's rule, 12-27: 'no compute' must
be impossible; the workstation sat at 20/20 agents with load ~8 on 32 CPUs). A fixed slot count never refuses a host with
room; a host without room sends the agent to the next host that admits it."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, placement  # noqa: E402


def host(hid, max_agents=3, **kw):
    return placement.Host(hid, "", "/x", "/h", hid.upper(), max_agents, **kw)


def test_admission_is_load_and_memory_based_not_a_slot_count():
    config.C.setdefault("workers", {}).update(max_load_per_cpu=0.85, admit_min_mem_gb=8, admit_hard_max_agents=32)
    pc = host("pc", max_agents=20)
    assert placement.admits(pc, 20, {"load1": 8, "cpus": 32, "mem_percent": 40, "mem_avail_gb": 60}) is None
    assert placement.admits(pc, 31, {"load1": 8, "cpus": 32, "mem_percent": 40, "mem_avail_gb": 60}) is None
    assert "ceiling" in placement.admits(pc, 32, {"load1": 8, "cpus": 32, "mem_percent": 40, "mem_avail_gb": 60})
    assert "loaded" in placement.admits(pc, 10, {"load1": 28, "cpus": 32, "mem_percent": 40, "mem_avail_gb": 60})
    assert "GB free" in placement.admits(pc, 10, {"load1": 2, "cpus": 32, "mem_percent": 90, "mem_avail_gb": 6})
    assert placement.admits(host("pc2", max_load=30), 5, {"load1": 29, "cpus": 32, "mem_percent": 40}) is None
    srv = host("srv", max_agents=3)
    assert placement.admits(srv, 3, {"load1": 1, "cpus": 16, "mem_percent": 20, "mem_avail_gb": 100}) is None


def test_overflow_spreads_across_n_hosts_most_headroom_first(monkeypatch):
    config.C.setdefault("workers", {}).update(max_load_per_cpu=0.85, admit_min_mem_gb=8, admit_hard_max_agents=32)
    hs = {"main": host("main", 20), "srv": host("srv", 3), "vm1": host("vm1", 4), "vm2": host("vm2", 4),
          "off": host("off", 4, enabled=False)}
    loads = {"main": {"load1": 30, "cpus": 32, "mem_percent": 50, "mem_avail_gb": 40},     # loaded
             "srv": {"load1": 6, "cpus": 16, "mem_percent": 40, "mem_avail_gb": 70},
             "vm1": {"load1": 1, "cpus": 10, "mem_percent": 10, "mem_avail_gb": 40},
             "vm2": {"load1": 2, "cpus": 10, "mem_percent": 90, "mem_avail_gb": 4}}     # no memory
    monkeypatch.setattr(placement, "hosts", lambda: hs)
    monkeypatch.setattr(placement, "mirror_conflict", lambda h: None)
    monkeypatch.setattr(placement, "live_on", lambda m, hid, exclude=None: {"main": 20, "srv": 3}.get(hid, 0))

    async def load(h, run=None, max_age=20):
        return loads.get(h.id, {})
    monkeypatch.setattr(placement, "host_load", load)
    order = [h.id for h in asyncio.run(placement.spread(types.SimpleNamespace(), None))]
    assert order == ["vm1", "srv"]               # main loaded, vm2 out of memory, off disabled


def test_load_reading_includes_free_memory():
    async def run(target, cmd, timeout):
        return 0, "8.00 7.5 7.0 3/900 1234\n32\n42.5 62914560\n"
    ld = asyncio.run(placement.host_load(host("probe"), run, max_age=0))
    assert ld["load1"] == 8.0 and ld["cpus"] == 32 and abs(ld["mem_avail_gb"] - 60.0) < 0.01


def test_light_work_goes_to_the_least_loaded_host_gpu_work_stays_on_the_default(monkeypatch):
    """The owner's policy (12-27): GPU/display work stays on the default host; everything else starts on whichever
    host has more real headroom (load and RAM), the default host included."""
    hs = {"main": host("main", 20), "vm2big": host("vm2big", 8)}
    loads = {"main": {"load1": 16, "cpus": 32, "mem_percent": 60, "mem_avail_gb": 50},
             "vm2big": {"load1": 4, "cpus": 32, "mem_percent": 20, "mem_avail_gb": 100}}
    monkeypatch.setattr(placement, "hosts", lambda: hs)
    monkeypatch.setattr(placement, "default_id", lambda: "main")
    monkeypatch.setattr(placement, "mirror_conflict", lambda h: None)
    monkeypatch.setattr(placement, "live_on", lambda m, hid, exclude=None: 0)

    async def load(h, run=None, max_age=20):
        return loads[h.id]
    monkeypatch.setattr(placement, "host_load", load)
    assert asyncio.run(placement.least_loaded(types.SimpleNamespace(), None)).id == "vm2big"
    loads["vm2big"] = {"load1": 28, "cpus": 32, "mem_percent": 80, "mem_avail_gb": 20}
    assert asyncio.run(placement.least_loaded(types.SimpleNamespace(), None)).id == "main"   # balanced both ways
    assert placement.balance_key({"load1": 8, "cpus": 32, "mem_percent": 50}) == 0.5
    assert placement.balance_key({}) == 1.0
