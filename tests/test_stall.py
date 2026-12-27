"""Offline: the stall detector (aetheris.stall). Classification by cause (lane-queued, building, disk, starved,
sleep loop, network, idle, no process, capacity, unknown), the action per cause (left alone / extended / nudged,
then a hard restart in the same session if still silent), the lanes state file in its possible shapes, and the
batched owner report (one message per tick, nothing during a hold). Host scans are faked: nothing reaches a host."""
import asyncio
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, events, hold, stall  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402

LIM = stall.minutes() * 60


def P(pid, comm, state="S", cpu=0.0, args="", wchan="", start=None, ticks=100):
    return {"pid": pid, "comm": comm, "state": state, "cpu": cpu, "args": args or comm, "wchan": wchan,
            "start": start if start is not None else pid, "ticks": ticks}


AGENT = P(10, "claude", args="claude -p --output-format stream-json")


def diag(procs, lane=None, lpc=0.5, prog=None, **kw):
    return {"procs": procs, "lane": lane, "load_per_cpu": lpc, "progress_s": prog, "last_step": "`Bash` x", **kw}


# ---------------------------------------------------------------- classification
def test_classify_by_cause():
    gradle = P(20, "java", args="java -jar gradle-wrapper.jar test")
    assert stall.classify(diag([AGENT, P(20, "java", "S", 0.0, "gradlew test")]))[0] == "idle"
    c, what = stall.classify(diag([AGENT, P(20, "java", "R", 180.0, "gradlew test")]))
    assert c == "building" and "gradlew test" in what and "180%" in what
    assert stall.classify(diag([AGENT, gradle], prog=120.0))[0] == "building"   # CPU since the last tick
    assert stall.classify(diag([AGENT, gradle], prog=2.0))[0] == "idle"
    c, what = stall.classify(diag([AGENT, P(21, "rsync", "D", 0.0)]))
    assert c == "disk" and "disk wait" in what
    c, what = stall.classify(diag([AGENT, P(22, "cargo", "R", 1.0)], lpc=6.0))
    assert c == "starved" and "6.0 load per CPU" in what
    assert stall.classify(diag([AGENT, P(22, "cargo", "R", 1.0)], lpc=0.5))[0] == "idle"
    c, what = stall.classify(diag([AGENT, P(23, "bash", args="bash -c while true; do sleep 30; done"),
                                   P(24, "sleep", args="sleep 30")]))
    assert c == "sleep_loop" and "sleep" in what
    assert stall.classify(diag([AGENT, P(25, "curl", args="curl https://x")]))[0] == "network"
    assert stall.classify(diag([AGENT, P(26, "python3", wchan="sk_wait_data")]))[0] == "network"
    c, what = stall.classify(diag([AGENT]))
    assert c == "idle" and "last tool call" in what
    assert stall.classify(diag([]))[0] == "no_process"
    assert stall.classify(diag([], error="timed out"))[0] == "unknown"
    assert stall.classify(diag([], capacity="20 agents are running (cap 20)"))[0] == "capacity"


def test_lane_queued_from_the_state_file_or_a_stopped_process():
    c, what = stall.classify(diag([AGENT, gr := P(20, "java", "S")],
                                  lane={"queued": True, "lane": "gradle", "behind": "w1111", "running": 0}))
    assert c == "lane_queued" and "queued behind lane gradle" in what and "w1111" in what and gr
    c, what = stall.classify(diag([AGENT, P(20, "java", "T", 0.0, "gradlew build")]))
    assert c == "lane_queued" and "stopped" in what
    # queued wins over CPU: a SIGSTOPped build shows no CPU anyway, but another process may
    assert stall.classify(diag([AGENT, P(20, "java", "T"), P(30, "node", "R", 90.0)]))[0] == "lane_queued"


def test_lane_of_reads_every_plausible_shape():
    per_agent = {"agents": {"wa": {"lane": "gradle", "queued": [{"pid": 5, "behind": "wb"}], "running": []}}}
    assert stall.lane_of(per_agent, "wa") == {"queued": True, "lane": "gradle", "behind": "wb", "running": 0}
    top = {"wa": {"state": "queued", "lane": "cargo"}}
    assert stall.lane_of(top, "wa")["queued"] and stall.lane_of(top, "wa")["lane"] == "cargo"
    per_lane = {"lanes": {"heavy": {"running": [{"wid": "wb", "pid": 1}], "queued": [{"wid": "wa", "pid": 2}]}}}
    assert stall.lane_of(per_lane, "wa") == {"queued": True, "lane": "heavy", "behind": "wb", "running": 0}
    assert stall.lane_of(per_lane, "wb") == {"queued": False, "lane": "heavy", "behind": "", "running": 1}
    as_list = {"lanes": [{"name": "heavy", "queued": {"7": {"wid": "wa"}}, "running": []}]}
    assert stall.lane_of(as_list, "wa")["queued"]
    assert stall.lane_of(None, "wa") is None and stall.lane_of({"lanes": {}}, "wa") is None
    assert stall.lane_of("garbage", "wa") is None and stall.lane_of({"agents": {}}, "wa") is None


def test_action_per_cause():
    assert [stall.action_for(c) for c in ("lane_queued", "capacity", "starved", "unknown")] == ["leave"] * 4
    assert stall.action_for("building") == "extend"
    assert [stall.action_for(c) for c in ("idle", "sleep_loop", "network", "disk")] == ["nudge"] * 4
    assert stall.action_for("no_process") == "restart"


# ---------------------------------------------------------------- the tick
class A:
    def __init__(self):
        self.actions, self.alerts, self.info, self.review = [], [], [], []


class FW(Worker):
    async def send(self, text, images=None):
        self.sent.append(text)
        self.busy = True

    async def halt(self, why):
        self.halted.append(why)
        self.busy = False


def mkw(m, project="kit-app"):
    wid = "zz" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, project, f"/tmp/{project}", "builder", str(uuid.uuid4()), 5,
          "running", time.time(), "t", 3)
    w = FW(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.sent, w.halted, w.busy = [], [], True
    w.last_step = "`Bash` ./gradlew test"
    m.workers[wid] = w
    return w


def scanner(procs_by_wid, load=8.0, cpus=32, lanes=None, calls=None):
    async def scan(on, wids):
        if calls is not None:
            calls.append(list(wids))
        return {"load1": load, "cpus": cpus, "hz": 100, "mem_percent": 41.0, "lanes": lanes,
                "agents": {w: list(procs_by_wid.get(w, [])) for w in wids}}
    return scan


def setup_function(_f):
    db.ex("DELETE FROM workers")
    db.ex("DELETE FROM audit")
    db.kv_set(stall.KV, {})
    config.C.setdefault("stall", {})["enabled"] = True


def run(c):
    return asyncio.run(c)


def test_silent_idle_agent_is_nudged_then_restarted_in_the_same_session():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    hung = {w.id: [AGENT, P(20, "java", "S", 0.0, "./gradlew test")]}
    resumed = []

    async def resume(w_, why, a, manager, prompt=None, sessions=None, **kw):
        resumed.append((w_.id, why, prompt))
        return True
    calls = []
    # first look: the silence counts from now (a turn may just have started): nothing yet, no scan
    assert run(stall.check(m, A(), resume_fn=resume, scan_fn=scanner(hung, calls=calls), now=T)) == []
    assert calls == [] and w.sent == []
    a = A()
    lines = run(stall.check(m, a, resume_fn=resume, scan_fn=scanner(hung, calls=calls), now=T + LIM + 1))
    assert calls == [[w.id]] and len(w.sent) == 1
    assert w.sent[0].startswith(f"({config.NAME}) No output for ") and "./gradlew test" in w.sent[0]
    assert "Ship what you have or explain in one line; don't build labs" in w.sent[0]
    assert lines and lines[0].startswith("kit-app: no output for") and "nudged it" in lines[0]
    assert "host load 8 on 32 CPUs" in lines[0] and "last tool call" in lines[0]
    assert db.one("SELECT 1 FROM audit WHERE action='stall_nudge'")
    # still silent a whole stall period after the nudge: hard restart (halt) + resume with the note
    a = A()
    lines = run(stall.check(m, a, resume_fn=resume, scan_fn=scanner(hung), now=T + 2 * LIM + 2))
    assert w.halted and resumed and resumed[0][0] == w.id
    assert "You were restarted" in resumed[0][2] and "Same session" in resumed[0][2]
    assert lines and "restarted it in the same session" in lines[0]
    assert db.one("SELECT 1 FROM audit WHERE action='stall_restart'")


def test_output_after_the_nudge_ends_the_episode():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    hung = {w.id: [AGENT]}
    run(stall.check(m, A(), scan_fn=scanner(hung), now=T))
    run(stall.check(m, A(), scan_fn=scanner(hung), now=T + LIM + 1))
    assert len(w.sent) == 1
    w.last_activity = T + LIM + 30          # it answered
    lines = run(stall.check(m, A(), scan_fn=scanner(hung), now=T + 2 * LIM + 2))
    assert lines == [] and not w.halted


def test_lane_queued_agent_is_left_alone_and_reported_once():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    lanes = {"agents": {w.id: {"lane": "gradle", "queued": [{"pid": 20, "behind": "w9999"}]}}}
    procs = {w.id: [AGENT, P(20, "java", "T", 0.0, "./gradlew assemble")]}
    run(stall.check(m, A(), scan_fn=scanner(procs, lanes=lanes), now=T))
    a = A()
    lines = run(stall.check(m, a, scan_fn=scanner(procs, lanes=lanes), now=T + LIM + 1))
    assert w.sent == [] and not w.halted
    assert lines and "queued behind lane gradle" in lines[0] and "left alone" in lines[0]
    assert db.one("SELECT 1 FROM audit WHERE action='stall_leave'")
    lines = run(stall.check(m, A(), scan_fn=scanner(procs, lanes=lanes), now=T + 2 * LIM + 2))
    assert lines == [] and w.sent == [] and not w.halted     # same cause: not reported again, never nudged


def test_building_agent_is_extended_not_nudged():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    procs = {w.id: [AGENT, P(20, "java", "R", 250.0, "./gradlew test")]}
    run(stall.check(m, A(), scan_fn=scanner(procs), now=T))
    a = A()
    lines = run(stall.check(m, a, scan_fn=scanner(procs), now=T + LIM + 1))
    assert w.sent == [] and lines and "making CPU progress" in lines[0]
    st = db.kv_get(stall.KV)[w.id]
    assert st["next"] == T + LIM + 1 + LIM
    calls = []
    run(stall.check(m, A(), scan_fn=scanner(procs, calls=calls), now=T + LIM + 60))
    assert calls == []                      # extended: not looked at again before the new deadline


def test_no_process_is_restarted_at_once():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    resumed = []

    async def resume(w_, why, a, manager, prompt=None, sessions=None, **kw):
        resumed.append(w_.id)
        return False                        # e.g. refused by the resume limit
    run(stall.check(m, A(), resume_fn=resume, scan_fn=scanner({}), now=T))
    a = A()
    lines = run(stall.check(m, a, resume_fn=resume, scan_fn=scanner({}), now=T + LIM + 1))
    assert w.sent == [] and w.halted and resumed == [w.id]
    assert "did not go through" in lines[0] and a.alerts


def test_report_only_mode_never_acts():
    m = Manager()
    w = mkw(m)
    T = time.time()
    w.last_activity = T - 3 * LIM
    run(stall.check(m, A(), act=False, scan_fn=scanner({w.id: [AGENT]}), now=T))
    a = A()
    lines = run(stall.check(m, a, act=False, scan_fn=scanner({w.id: [AGENT]}), now=T + LIM + 1))
    assert lines == [] and w.sent == [] and any("would nudge" in x for x in a.info)


def test_waiting_to_start_reports_its_place_in_the_capacity_queue():
    m = Manager()
    T = time.time()
    ws = []
    for p in ("share", "job-board"):
        w = mkw(m, p)
        w.busy = False
        w._start_lock = asyncio.Lock()
        ws.append(w)

    async def reason(w=None):
        return "the worker host is loaded (197.0 on 32 CPUs)"
    m.capacity_reason = reason

    async def go():
        for w in ws:
            await w._start_lock.acquire()
        await stall.check(m, A(), scan_fn=scanner({}), now=T)
        return await stall.check(m, A(), scan_fn=scanner({}), now=T + LIM + 1)
    lines = run(go())
    assert len(lines) == 2 and all("waiting to start" in x and "loaded (197.0 on 32 CPUs)" in x for x in lines)
    assert "place 1 of 2" in lines[0] and "place 2 of 2" in lines[1]
    assert all("left alone" in x for x in lines) and not any(w.sent for w in ws)


def test_disabled_does_nothing():
    m = Manager()
    w = mkw(m)
    w.last_activity = time.time() - 10 * LIM
    config.C["stall"]["enabled"] = False
    try:
        assert run(stall.check(m, A(), scan_fn=scanner({}), now=time.time() + 5 * LIM)) == []
    finally:
        config.C["stall"]["enabled"] = True


def test_scan_never_touches_real_agents_under_tests():
    assert run(stall.scan_host({}, ["w1234"])) == {"error": "not scanned under tests"}
    assert "aetheris-agent-" in stall.HOST_PY and "zz12" in stall.scan_cmd(["zz12", "x;rm"])
    assert ";rm" not in stall.scan_cmd(["x;rm"])


# ---------------------------------------------------------------- the owner report
def test_owner_report_is_one_message_by_thread_name_and_held_during_a_hold(monkeypatch):
    posted = []
    monkeypatch.setattr(events, "post", lambda kind, w=None, text="", key=None, urgency="normal":
                        posted.append((kind, text, key)))
    lines = ["share: no output for 22 min; waiting on `./gradlew test` at 0% CPU, sleeping; nudged it",
             "job-board: no output for 31 min; waiting on queued behind lane gradle; left alone"]
    text = stall.report_owner(lines)
    assert len(posted) == 1 and posted[0][0] == "stall" and posted[0][1] == text
    assert text.startswith("Stuck or cut-off agents:\n• share: no output for 22 min")
    assert "• job-board:" in text and "w" + "1234" not in text
    assert stall.format_report(lines[:1]) == "Stuck agent: " + lines[0]
    assert stall.report_owner([]) == "" and len(posted) == 1
    monkeypatch.setattr(hold, "active", lambda: True)
    assert stall.report_owner(lines) == "" and len(posted) == 1
    assert db.one("SELECT 1 FROM audit WHERE action='owner_event_held:stall'")
    many = [f"p{i}: x" for i in range(12)]
    monkeypatch.setattr(hold, "active", lambda: False)
    assert "…and 4 more" in stall.report_owner(many)
