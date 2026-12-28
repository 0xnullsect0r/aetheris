"""Offline tests for worker-host failover: the primary must fail `fail_after` probes in a row; failover writes
the takeover marker, points the worker host at the standby, cuts the dead links and parks workers whose repo
isn't on the standby; failback waits for the primary to stay up, never cuts a turn, pulls the work back first
and only then points at the primary again."""
LEGACY_ARCHIVE_SETUP = True
LEGACY_RUNSTATE = True
import asyncio
import types
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, failover  # noqa: E402


_ORIG = (config.WORKER_HOST, config.REMOTE_AETHERIS_DIR, failover.PRIMARY_HOST, failover.PRIMARY_DIR,
         failover.probe, failover.ssh, failover.sync_code, failover.mirror_age, failover.present_on_standby,
         failover._tick_soon, dict(config.C.get("workers", {})), failover._resume_moved, failover._drain_queue_soon)


def teardown_module(module=None):
    (config.WORKER_HOST, config.REMOTE_AETHERIS_DIR, failover.PRIMARY_HOST, failover.PRIMARY_DIR, failover.probe,
     failover.ssh, failover.sync_code, failover.mirror_age, failover.present_on_standby, failover._tick_soon,
     workers, failover._resume_moved, failover._drain_queue_soon) = _ORIG
    config.C["workers"] = workers
    db.kv_set(failover.KV, {})
    db.kv_set(failover.KV_RESUME, [])


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.killed = False

    def kill(self):
        self.killed, self.returncode = True, -9


class FakeWorker:
    def __init__(self, wid, cwd, busy=False):
        self.id, self.cwd, self.busy, self.status = wid, cwd, busy, "running" if busy else "idle"
        self.proc, self.project = FakeProc(), wid
        self.session_id = {"w1": "11111111-aaaa", "w2": "22222222-bbbb"}.get(wid, "33333333-cccc")
        import time as _t
        self.last_activity = _t.time() if busy else 0

    def set_status(self, s):
        self.status = s

    async def suspend(self):
        self.proc.returncode = 0
        self.status = "suspended"


class FakeManager:
    def __init__(self, *ws):
        self.workers = {w.id: w for w in ws}


RESUMED = []


PULL_RC: list = []      # set to override the copy-back's exit code mid-test


def rig(primary_up, standby_up=True, pull_rc=0, failback_after_s=600):
    calls = []
    PULL_RC.clear()
    pull_rc0 = pull_rc
    RESUMED.clear()

    async def resume_moved(bot, manager, ids, prompt, delay):
        RESUMED.append((list(ids), "standby" if "standby host" in prompt else "back"))
        return ids
    failover._resume_moved = resume_moved
    failover.PRIMARY_HOST, failover.PRIMARY_DIR = "pc", "/srv/w/aetheris"
    config.WORKER_HOST, config.REMOTE_AETHERIS_DIR = "pc", "/srv/w/aetheris"
    config.C.setdefault("workers", {})["standby"] = {"host": "u@standby", "remote_dir": "/opt/aetheris",
                                                     "id": "standby", "primary_id": "pc", "fail_after": 3,
                                                     "failback_after_s": failback_after_s}
    db.kv_set(failover.KV, {})
    import time as _t
    db.ex("DELETE FROM workers WHERE id IN ('w1','w2')")
    for wid, la in (("w1", _t.time()), ("w2", 0)):     # w1 worked just now (persisted), w2 long idle
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_activity) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, wid, "/x", "builder", wid, None, "idle", _t.time(), "t", 0, la)

    async def probe(target):
        return primary_up[0] if target == "pc" else standby_up

    async def ssh(target, cmd, timeout=60):
        calls.append((target, cmd))
        if "mirror pull" in cmd:
            pull_rc = PULL_RC[0] if PULL_RC else pull_rc0
            return pull_rc, '{"ok": true, "replaced": 2, "backup_dir": "/b"}' if pull_rc == 0 else "boom"
        return 0, ""

    async def sync_code():
        calls.append(("sync", ""))
        return True, ""

    async def mirror_age():
        return 180.0

    async def present(paths):
        return {p for p in paths if p.startswith("/srv/w/small")}

    async def tick_soon(bot):
        return None

    async def drain_soon(bot, manager):
        return None
    failover._drain_queue_soon = drain_soon
    failover.probe, failover.ssh, failover.sync_code = probe, ssh, sync_code
    failover.mirror_age, failover.present_on_standby, failover._tick_soon = mirror_age, present, tick_soon
    return calls


def test_failover_after_consecutive_failures_and_failback_after_stable_up():
    up = [False]
    calls = rig(up)
    small, big = FakeWorker("w1", "/srv/w/small", busy=True), FakeWorker("w2", "/srv/w/huge")
    m = FakeManager(small, big)
    t0 = 1_000_000.0
    assert asyncio.run(failover.check(None, m, t0)) == "primary down (1)"
    assert asyncio.run(failover.check(None, m, t0 + 60)) == "primary down (2)"
    assert config.WORKER_HOST == "pc"
    assert asyncio.run(failover.check(None, m, t0 + 120)) == "failed over"
    assert config.WORKER_HOST == "u@standby" and config.REMOTE_AETHERIS_DIR == "/opt/aetheris"
    assert failover.on_standby()
    assert ("sync", "") in calls and any("standby > .cache/aetheris-mirror/active" in c for _, c in calls)
    assert small.proc.killed and big.proc.killed            # dead links cut
    assert big.status == "suspended" and small.status != "suspended"   # repo not on the standby: parked
    assert RESUMED == [(["w1"], "standby")]          # the mid-task session resumes there; the parked one doesn't
    # restart while on the standby keeps the standby
    config.WORKER_HOST = "pc"
    failover.apply_saved()
    assert config.WORKER_HOST == "u@standby"

    up[0] = True
    small.busy, small.proc = True, FakeProc()
    assert asyncio.run(failover.check(None, m, t0 + 200)) == "on standby, primary up (waiting)"
    assert asyncio.run(failover.check(None, m, t0 + 900)) == "on standby, draining for failback"  # a turn in flight
    assert config.WORKER_HOST == "u@standby"
    small.busy = False
    assert asyncio.run(failover.check(None, m, t0 + 960)) == "failed back"
    assert config.WORKER_HOST == "pc" and config.REMOTE_AETHERIS_DIR == "/srv/w/aetheris"
    assert RESUMED[-1][1] == "back" and "w2" not in RESUMED[-1][0]
    order = [c for _, c in calls]
    pull_i = next(i for i, c in enumerate(order) if "mirror pull" in c)
    mark_i = next(i for i, c in enumerate(order) if c.startswith("echo pc >"))
    assert pull_i < mark_i                          # work comes back before the marker is handed back
    assert any("aetheris-reap" in c for c in order[:pull_i])     # stale sessions on the primary reaped first
    reaps = " ".join(c for c in order[:pull_i] if "aetheris-reap" in c)
    assert "11111111-aaaa" in reaps                  # moved to the standby: its stale copy on the primary is reaped
    assert "22222222-bbbb" not in reaps              # parked (repo not on the standby): left running on the primary
    standby_reaps = " ".join(c for t, c in calls if t == "u@standby" and "aetheris-reap" in c)
    assert "11111111-aaaa" in standby_reaps          # and its copy on the standby is ended too (no twin sessions)
    assert not failover.on_standby()


def test_flapping_primary_resets_the_count_and_failed_pull_keeps_standby():
    up = [False]
    rig(up, pull_rc=1)
    m = FakeManager(FakeWorker("w1", "/srv/w/small"))
    t0 = 2_000_000.0
    asyncio.run(failover.check(None, m, t0))
    asyncio.run(failover.check(None, m, t0 + 60))
    up[0] = True
    assert asyncio.run(failover.check(None, m, t0 + 120)) == "primary up"
    up[0] = False
    assert asyncio.run(failover.check(None, m, t0 + 180)) == "primary down (1)"
    asyncio.run(failover.check(None, m, t0 + 240))
    assert asyncio.run(failover.check(None, m, t0 + 300)) == "failed over"
    up[0] = True
    asyncio.run(failover.check(None, m, t0 + 400))
    assert asyncio.run(failover.check(None, m, t0 + 1100)) == "on standby, failback deferred"
    assert config.WORKER_HOST == "u@standby"            # pull failed: the work stays where it is


def test_standby_down_too_means_no_failover():
    up = [False]
    rig(up, standby_up=False)
    m = FakeManager()
    for i in range(4):
        r = asyncio.run(failover.check(None, m, 3_000_000.0 + 60 * i))
    assert r == "primary down, standby down too" and config.WORKER_HOST == "pc"


# ---- moved sessions beyond the standby's agent cap wait in a persistent queue (never dropped)

class CapWorker:
    def __init__(self, wid, mgr):
        self.id, self.project, self.status, self.busy, self.proc, self.mgr = wid, wid, "idle", False, None, mgr
        self.sent = []

    async def send(self, text):
        self.sent.append(text)
        self.proc = FakeProc()          # a live agent now: counts against the cap
        self.mgr.order.append(self.id)


class CapManager:
    def __init__(self, n, cap):
        self.workers = {}
        self.order, self._cap = [], cap
        for i in range(n):
            w = CapWorker(f"m{i}", self)
            self.workers[w.id] = w

    def get(self, wid):
        return self.workers.get(wid)

    def cap(self):
        return self._cap

    def live_count(self, exclude=None):
        return sum(1 for w in self.workers.values() if w.proc is not None and w.proc.returncode is None)


def _standby_rig():
    rig([False])
    db.kv_set(failover.KV, {"active": "standby", "since": 1.0})
    db.kv_set(failover.KV_RESUME, [])
    db.kv_set("project_state", {})


def test_overflow_beyond_the_standby_cap_is_queued_not_dropped():
    _standby_rig()
    real = _ORIG[-2]
    m = CapManager(11, cap=8)
    ids = list(m.workers)
    out = asyncio.run(real(None, m, ids, "continue on standby host", 0))
    assert out == ids[:8] and m.order == ids[:8]
    q = failover.resume_queue()
    assert [x["id"] for x in q] == ids[8:] and all(x["prompt"] == "continue on standby host" for x in q)
    # persisted (kv): a restart keeps it
    assert [x["id"] for x in db.kv_get(failover.KV_RESUME)] == ids[8:]
    # no slot yet: nothing more resumes
    assert asyncio.run(failover.pump_resumes(None, m)) == [] and len(m.order) == 8
    db.kv_set(failover.KV_RESUME, [])


def test_queued_sessions_resume_as_slots_free_up():
    _standby_rig()
    real = _ORIG[-2]
    m = CapManager(11, cap=8)
    ids = list(m.workers)
    asyncio.run(real(None, m, ids, "go", 0))
    m.workers["m0"].proc.returncode = 0                # one agent finished: one slot
    assert asyncio.run(failover.pump_resumes(None, m)) == ["m8"]
    assert [x["id"] for x in failover.resume_queue()] == ["m9", "m10"]
    for wid in ("m1", "m2", "m3"):                     # three more free: the rest go (only once each)
        m.workers[wid].proc.returncode = 0
    assert asyncio.run(failover.pump_resumes(None, m)) == ["m9", "m10"]
    assert failover.resume_queue() == []
    assert m.workers["m9"].sent == ["go"] and m.workers["m10"].sent == ["go"]
    assert asyncio.run(failover.pump_resumes(None, m)) == []


def test_a_queued_session_already_running_again_is_dropped_not_resumed_twice():
    _standby_rig()
    m = CapManager(2, cap=8)
    db.kv_set(failover.KV_RESUME, [{"id": "m0", "prompt": "go", "at": 1}, {"id": "m1", "prompt": "go", "at": 1}])
    m.workers["m0"].busy = True                        # the owner wrote to it meanwhile
    assert asyncio.run(failover.pump_resumes(None, m)) == ["m1"]
    assert m.workers["m0"].sent == [] and failover.resume_queue() == []


def test_nothing_resumes_during_the_owners_hold_and_all_resume_after():
    from aetheris import hold
    _standby_rig()
    real = _ORIG[-2]
    m = CapManager(3, cap=8)
    ids = list(m.workers)
    hold.set_hold("owner", "test hold")
    try:
        assert asyncio.run(real(None, m, ids, "go", 0)) == []
        assert m.order == [] and [x["id"] for x in failover.resume_queue()] == ids   # queued, not dropped
        assert asyncio.run(failover.pump_resumes(None, m)) == [] and m.order == []
    finally:
        hold.clear("owner")
    assert asyncio.run(failover.pump_resumes(None, m)) == ids
    assert failover.resume_queue() == []


def test_nothing_is_pumped_while_draining_for_failback():
    _standby_rig()
    m = CapManager(1, cap=8)
    db.kv_set(failover.KV, {**failover.state(), "draining": True})
    db.kv_set(failover.KV_RESUME, [{"id": "m0", "prompt": "go", "at": 1}])
    assert asyncio.run(failover.pump_resumes(None, m)) == [] and m.order == []
    db.kv_set(failover.KV_RESUME, [])


def test_a_capacity_timeout_keeps_the_session_queued():
    from aetheris.workers import Capacity
    _standby_rig()
    real = _ORIG[-2]
    m = CapManager(2, cap=8)

    async def full(text):
        raise Capacity("no room")
    m.workers["m0"].send = full
    assert asyncio.run(real(None, m, ["m0", "m1"], "go", 0)) == []
    assert [x["id"] for x in failover.resume_queue()] == ["m0", "m1"]
    db.kv_set(failover.KV_RESUME, [])


def test_failback_resumes_the_queued_sessions_on_the_primary_once():
    up = [False]
    rig(up)
    db.kv_set(failover.KV_RESUME, [])
    w1, w3 = FakeWorker("w1", "/srv/w/small", busy=True), FakeWorker("w3", "/srv/w/small")
    m = FakeManager(w1, w3)
    t0 = 8_000_000.0
    for i in range(3):
        asyncio.run(failover.check(None, m, t0 + 60 * i))
    assert failover.on_standby()
    # w3 didn't fit the standby; w1 (resumed there, still active) is also queued by a stale entry
    db.kv_set(failover.KV_RESUME, [{"id": "w3", "prompt": "p", "at": 1}, {"id": "w1", "prompt": "p", "at": 1}])
    up[0] = True
    w1.busy, w1.proc = False, FakeProc()
    asyncio.run(failover.check(None, m, t0 + 200))
    assert asyncio.run(failover.check(None, m, t0 + 900)) == "failed back"
    ids, kind = RESUMED[-1]
    assert kind == "back" and sorted(ids) == ["w1", "w3"] and len(ids) == len(set(ids))   # no duplicates
    assert failover.resume_queue() == []                                                  # the queue is taken over


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    teardown_module()


def test_resume_moved_skips_paused_and_archived_projects_only():
    from aetheris import governor
    real = _ORIG[-2]
    sent = []

    class Wk:
        def __init__(self, wid, project, status="idle"):
            self.id, self.project, self.status = wid, project, status

        def scope(self):
            return self.project

        async def send(self, text):
            sent.append((self.id, text))
    ws = {w.id: w for w in (Wk("a", "alpha"), Wk("b", "beta"), Wk("c", "gamma", status="stopped"))}
    m = types.SimpleNamespace(get=ws.get)
    db.kv_set("project_state", {"beta": {"state": "paused"}})
    orig = governor.may_auto_resume
    governor.may_auto_resume = lambda p, now=None: False   # the governor never stops work already running
    try:
        out = asyncio.run(real(None, m, ["a", "b", "c", "missing"], "continue", 0))
    finally:
        governor.may_auto_resume = orig
        db.kv_set("project_state", {})
    assert out == ["a"] and sent == [("a", "continue")]


def test_a_failed_failback_is_reported_once_and_retried_with_growing_pauses():
    up = [False]
    rig(up, pull_rc=1)
    reports = []
    orig = failover._report
    failover._report = lambda bot, text, urgency="normal": reports.append(text)
    try:
        m = FakeManager(FakeWorker("w1", "/srv/w/small"))
        t0 = 4_000_000.0
        for i in range(4):
            asyncio.run(failover.check(None, m, t0 + 60 * i))
        assert failover.on_standby()
        up[0] = True
        asyncio.run(failover.check(None, m, t0 + 300))                       # up: wait 10 min
        assert asyncio.run(failover.check(None, m, t0 + 1000)) == "on standby, failback deferred"
        assert asyncio.run(failover.check(None, m, t0 + 1030)) == "on standby, failback backing off"
        assert asyncio.run(failover.check(None, m, t0 + 1065)) == "on standby, failback deferred"
        assert sum("copying the standby's work back" in r for r in reports) == 1   # once, not every probe
        st = failover.state()
        assert st["failback_fails"] == 2 and st["failback_next"] >= t0 + 1065 + 119  # 1 min, then 2 min
    finally:
        failover._report = orig


def test_failback_drains_new_turns_until_the_running_ones_finish():
    from aetheris import governor
    up = [False]
    rig(up)
    reports = []
    orig = failover._report
    failover._report = lambda bot, text, urgency="normal": reports.append(text)
    try:
        busy, idle = FakeWorker("w1", "/srv/w/small", busy=True), FakeWorker("w2", "/srv/w/small")
        m = FakeManager(busy, idle)
        t0 = 5_000_000.0
        for i in range(4):
            asyncio.run(failover.check(None, m, t0 + 60 * i))
        assert failover.on_standby() and not failover.draining()
        busy.busy = True
        up[0] = True
        asyncio.run(failover.check(None, m, t0 + 300))
        assert asyncio.run(failover.check(None, m, t0 + 1000)) == "on standby, draining for failback"
        assert failover.draining() and sum("moving the work back" in r for r in reports) == 1
        ok, why = governor.may_run(idle, m)
        assert not ok and "moving back" in why                       # new turns wait
        assert governor.may_run(busy, m)[0]                          # the running one finishes
        assert governor.may_start("newthing")[0] == "queue"
        tok = governor.OWNER.set(True)
        try:
            assert governor.may_run(idle, m)[0]                      # the owner still wins
        finally:
            governor.OWNER.reset(tok)
        assert asyncio.run(failover.check(None, m, t0 + 1060)) == "on standby, draining for failback"
        busy.busy = False                                            # the last turn ended
        assert asyncio.run(failover.check(None, m, t0 + 1120)) == "failed back"
        assert not failover.draining() and not failover.on_standby()
    finally:
        failover._report = orig


def test_failback_failure_notice_once_per_distinct_error_and_again_after_it_clears():
    up = [True]
    rig(up)
    reports = []
    orig = failover._report
    failover._report = lambda bot, text, urgency="normal": reports.append(text)
    try:
        db.kv_set(failover.KV, {"active": "standby", "since": 1.0})
        e1 = 'The workstation is back, but copying failed: {"error": "ssh: connect to host standby.example port 22: Connection timed out"}'
        for i in range(30):                                     # the same failure, every retry (details vary)
            failover._failback_failed(None, e1.replace("22", str(22 + i % 2)), now=1000.0 + i)
        assert len(reports) == 1
        e2 = "The workstation is back, but copying failed: rsync error: No space left on device (28)"
        failover._failback_failed(None, e2, now=2000.0)         # a different error: reported
        failover._failback_failed(None, e2, now=2100.0)
        assert len(reports) == 2
        up[0] = False                                           # the primary drops: the episode ends
        m = FakeManager()
        for i in range(3):                                      # fail_after misses in a row = gone again
            asyncio.run(failover.check(None, m, 3000.0 + 60 * i))
        assert failover.state().get("failback_sig") is None
        failover._failback_failed(None, e2, now=4000.0)         # the same error recurring later: reported again
        assert len(reports) == 3
        db.kv_set(failover.KV, {"active": "primary", "since": 5.0})   # a successful failback resets the state
        db.kv_set(failover.KV, {"active": "standby", "since": 6.0})
        failover._failback_failed(None, e1, now=6000.0)
        assert len(reports) == 4
    finally:
        failover._report = orig


def test_sessions_still_running_on_the_standby_block_failback_even_when_no_worker_is_busy():
    """After a restart the standby's agents are cut-off sessions (busy False) that keep running there; a
    failback then copied their work mid-flight and would have resumed them on the primary as second copies."""
    up = [False]
    calls = rig(up)
    live = ["11111111-aaaa-bbbb-cccc-111111111111"]
    real_ssh = failover.ssh

    async def ssh(target, cmd, timeout=60):
        if cmd == failover.STANDBY_SESSIONS_CMD:
            return 0, "\n".join(live)
        return await real_ssh(target, cmd, timeout)
    failover.ssh = ssh
    reports = []
    orig = failover._report
    failover._report = lambda bot, text, urgency="normal": reports.append(text)
    try:
        m = FakeManager(FakeWorker("w1", "/srv/w/small"))          # nobody busy as far as the manager knows
        t0 = 6_000_000.0
        for i in range(4):
            asyncio.run(failover.check(None, m, t0 + 60 * i))
        up[0] = True
        asyncio.run(failover.check(None, m, t0 + 300))
        assert asyncio.run(failover.check(None, m, t0 + 1000)) == "on standby, draining for failback"
        assert not any("mirror pull" in c for _, c in calls)         # no copy-back while sessions run there
        w = m.workers["w1"]                                         # our own idle process doesn't block
        w.proc = FakeProc()
        live[:] = [w.session_id]
        assert asyncio.run(failover.check(None, m, t0 + 1060)) == "failed back"
    finally:
        failover._report = orig


def test_a_flaky_link_does_not_reset_the_primarys_up_time():
    """Over a relayed link single probes time out; each one reset the 10-minute up-time, so the failback
    never came (2026-12-16). Only fail_after misses in a row count as the primary being down again."""
    up = [False]
    rig(up)
    m = FakeManager(FakeWorker("w1", "/srv/w/small"))
    t0 = 7_000_000.0
    for i in range(4):
        asyncio.run(failover.check(None, m, t0 + 60 * i))
    assert failover.on_standby()
    seq = [True, False, True, True, False, True, False, True, True, True, True, True]   # flapping
    results = []
    for i, ok in enumerate(seq):
        up[0] = ok
        results.append(asyncio.run(failover.check(None, m, t0 + 300 + 60 * i)))
    assert "on standby, primary flaky" in results and "on standby, primary down" not in results
    assert results.index("failed back") == 10        # 10 min after it first answered: no miss reset the clock


def test_failback_at_once_when_the_primary_answers_and_quick_retry():
    """The primary answering two probes in a row is enough: the work moves back at once (queued work starts there),
    and a failed copy-back is retried within minutes, not after 15-120 min."""
    up = [False]
    rig(up, pull_rc=1, failback_after_s=0)
    m = FakeManager(FakeWorker("w1", "/srv/w/small"))
    t0 = 3_000_000.0
    for i in range(3):
        asyncio.run(failover.check(None, m, t0 + 60 * i))
    assert failover.on_standby()
    up[0] = True
    assert asyncio.run(failover.check(None, m, t0 + 300)) == "on standby, primary up (waiting)"
    assert asyncio.run(failover.check(None, m, t0 + 360)) == "on standby, failback deferred"   # 2nd probe: moves
    assert failover.state()["failback_next"] <= t0 + 360 + 60 + 5
    assert asyncio.run(failover.check(None, m, t0 + 390)) == "on standby, failback backing off"
    PULL_RC.append(0)                                        # the copy-back works now
    assert asyncio.run(failover.check(None, m, t0 + 430)) == "failed back"
    assert not failover.on_standby()


def test_a_drain_that_takes_too_long_cuts_the_running_turns_and_fails_back():
    """Live (12-24 18:56): a turn kept running on the standby (or a worker stayed busy=True) and the failback waited
    forever. After drain_max_s the running turns are suspended (they resume on the primary) and the move goes ahead."""
    up = [False]
    rig(up)
    orig = failover._report
    failover._report = lambda bot, text, urgency="normal": None
    try:
        busy = FakeWorker("w1", "/srv/w/small", busy=True)
        m = FakeManager(busy)
        t0 = 6_000_000.0
        for i in range(4):
            asyncio.run(failover.check(None, m, t0 + 60 * i))
        assert failover.on_standby()
        busy.busy, busy.proc = True, FakeProc()
        up[0] = True
        asyncio.run(failover.check(None, m, t0 + 300))
        assert asyncio.run(failover.check(None, m, t0 + 1000)) == "on standby, draining for failback"
        assert asyncio.run(failover.check(None, m, t0 + 1100)) == "on standby, draining for failback"
        out = asyncio.run(failover.check(None, m, t0 + 1000 + failover.DRAIN_MAX_S + 5))
        assert out.startswith("failed back (drain timed out") and busy.status == "suspended" and not busy.busy
        assert not failover.on_standby()
    finally:
        failover._report = orig


def test_a_stale_draining_state_without_a_start_time_is_repaired():
    up = [False]
    rig(up, failback_after_s=0)
    busy = FakeWorker("w1", "/srv/w/small", busy=True)
    m = FakeManager(busy)
    t0 = 7_000_000.0
    for i in range(4):
        asyncio.run(failover.check(None, m, t0 + 60 * i))
    busy.busy, busy.proc = True, FakeProc()
    up[0] = True
    asyncio.run(failover.check(None, m, t0 + 300))
    st = failover.state()
    db.kv_set(failover.KV, {**st, "draining": True, "draining_since": None})     # as saved by an older build
    assert asyncio.run(failover.check(None, m, t0 + 400)) == "on standby, draining for failback"
    assert failover.state()["draining_since"] == t0 + 400                      # now it can time out
