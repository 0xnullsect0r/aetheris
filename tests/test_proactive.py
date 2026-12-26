"""Offline tests: the proactive loop (deterministic audit, auto-resume, mass-stop root cause, hosts, promises,
digest only on change) and the tool-cap guard. Run: .venv/bin/python tests/test_proactive.py"""
import asyncio
import os
import sys
import tempfile
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, config, db, proactive  # noqa: E402
from aetheris.workers import Manager, Worker  # noqa: E402

DELIVERY_MECHANICS = True   # runs inside an owner turn (conftest); the gate itself: test_enforce.py


class FakeProc:
    returncode = None


class FW(Worker):
    """A worker whose send() is recorded instead of launching claude."""
    sent: list

    async def send(self, text):
        self.sent.append(text)
        self.busy = True
        self.set_status("running")


def reset(limbo_rule: bool = False):
    for t in ("workers", "kv", "promises", "questions", "memories", "audit"):
        db.ex(f"DELETE FROM {t}")
    # these tests cover the judged path the brain reviews; the deterministic limbo rule (on by default) is
    # tested in test_limbo.py and in the integration test below
    config.C.setdefault("limbo", {})["enabled"] = limbo_rule


def add(m: Manager, project, status="idle", turns=1, kind="builder", result="did things", busy=False,
        proc=False) -> FW:
    wid = "w" + uuid.uuid4().hex[:4]
    while db.one("SELECT 1 FROM workers WHERE id=?", wid):   # 4 hex like real ids: avoid a random collision
        wid = "w" + uuid.uuid4().hex[:4]
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns,last_result) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wid, project, f"/tmp/{project}", kind, str(uuid.uuid4()), 100,
          status, time.time(), "task " + project, turns, result)
    w = FW(db.one("SELECT * FROM workers WHERE id=?", wid))
    w.sent, w.busy = [], busy
    w.proc = FakeProc() if proc else None
    m.workers[wid] = w
    time.sleep(0.002)  # created ordering
    return w


def probes(sessions=(), load=1.0, ok=True, hosts=None, state=None):
    async def pc():
        if state:
            return {"ok": False, "state": state}
        return {"ok": ok, "load": load, "cpus": 16, "top": "x", "sessions": set(sessions)} if ok else {"ok": False}

    async def ph(h):
        return (hosts or {}).get(h, True)
    async def pv():
        return []
    return dict(probe_worker_host_fn=pc, probe_host_fn=ph, pass_health_fn=pv)


def run(c):
    return asyncio.run(c)


def test_interrupted_worker_resumed_unless_session_still_alive():
    reset()
    m = Manager()
    w = add(m, "relay")
    orphan = add(m, "engine")
    db.kv_set("interrupted_workers", {w.id: time.time(), orphan.id: time.time()})
    a = run(proactive.audit(m, **probes(sessions=[orphan.session_id])))
    assert len(w.sent) == 1 and "interrupted" in w.sent[0] and "DONE:" in w.sent[0]
    assert orphan.sent == []  # still running on the worker host (orphaned by a restart): never reaped/duplicated
    assert any("resumed " + w.id in x for x in a.actions)
    assert w.id not in (db.kv_get("interrupted_workers") or {})


def test_idle_project_reviewed_once_then_backoff():
    """A project whose worker says DONE is judged by the brain once, then backs off."""
    reset()
    m = Manager()
    add(m, "widget", result="DONE: Built the nav screen.")
    a = run(proactive.audit(m, **probes()))
    assert len(a.review) == 1 and "Built the nav screen" in a.review[0] and "widget" in a.review[0]
    assert "DONE" in a.review[0] and "confirm" in a.review[0].lower()
    a2 = run(proactive.audit(m, **probes()))
    assert a2.review == [] and any("reviewed" in x for x in a2.info)


def test_idle_unfinished_project_is_restarted_and_verified():
    reset()
    m = Manager()
    w = add(m, "widget", result="Built the nav screen; next the settings page.")
    a = run(proactive.audit(m, **probes()))
    assert w.sent == [] and any("idle" in x and "restarted if still idle" in x for x in a.info)
    w.last_activity = time.time() - proactive.NUDGE_IDLE_S - 5
    a = run(proactive.audit(m, **probes()))
    assert len(w.sent) == 1 and "unfinished" in w.sent[0] and "ask_human" in w.sent[0]
    assert any(x.startswith("resumed " + w.id) for x in a.actions)
    # FW.send leaves no real process: verification must catch it (busy -> alive; not busy -> dead)
    assert db.one("SELECT 1 FROM audit WHERE action='auto_resume_verified'")
    w2 = add(m, "gizmo", result="Halfway through.")
    w2.last_activity = time.time() - proactive.NUDGE_IDLE_S - 5

    async def dead_send(text):
        w2.sent.append(text)
    w2.send = dead_send
    a = run(proactive.audit(m, **probes()))
    assert any("gizmo" in x.lower() and "not running" in x for x in a.alerts), a.alerts
    assert db.one("SELECT 1 FROM audit WHERE action='auto_resume_dead'")


def test_worker_waiting_on_owner_goes_to_main_not_nudged():
    reset()
    m = Manager()
    w = add(m, "shop", result="Play Console upload is ready. Waiting for you to approve the listing text.")
    w.last_activity = time.time() - 99999
    a = run(proactive.audit(m, **probes()))
    assert w.sent == [] and len(a.review) == 1 and "ask the owner yourself" in a.review[0]


def test_orphan_waits_window_then_resumed_and_superseded_retired():
    reset()
    m = Manager()
    old = add(m, "app")
    new = add(m, "app")
    retired = []

    async def retire(w, why):
        retired.append(w.id)
        w.set_status("stopped")
    m.retire = retire
    m.reattach_orphans = lambda sessions: []   # fallback path: no relay could attach (e.g. no session log)
    db.kv_set("interrupted_workers", {new.id: time.time()})
    a = run(proactive.audit(m, **probes(sessions=[new.session_id])))
    assert retired == [old.id] and new.sent == []
    assert any("orphaned by a restart" in x for x in a.info)
    db.kv_set("interrupted_workers", {new.id: time.time() - proactive.ORPHAN_GRACE_S - 5})
    a = run(proactive.audit(m, **probes(sessions=[new.session_id])))
    assert len(new.sent) == 1 and any("orphaned" in x for x in a.actions)


def test_archived_thread_worker_reloaded_not_skipped():
    reset()
    m = Manager()
    w = add(m, "lost", result="half done")
    m.workers.pop(w.id)  # what archive_project_thread does
    db.ex("UPDATE workers SET created=? WHERE id=?", time.time() - 99999, w.id)
    a = run(proactive.audit(m, **probes()))
    assert m.get(w.id) is not None and any("lost" in x.lower() for x in a.actions + a.info)


def test_one_deliberate_stop_does_not_gag_mass_stop_resume():
    reset()
    m = Manager()
    ws = [add(m, f"q{i}", status="running", busy=True) for i in range(3)]
    run(proactive.audit(m, **probes()))
    for w in ws:
        w.busy = False
        w.set_status("idle")
    ws[0].set_status("stopped")
    db.kv_set("last_deliberate_stop", time.time())
    a = run(proactive.audit(m, **probes()))
    assert ws[0].sent == [] and len(ws[1].sent) == 1 and len(ws[2].sent) == 1


def test_promise_linked_to_project_reviewed_on_change_and_escalated():
    reset()
    m = Manager()
    w = add(m, "inisonline", result="Signing in to App Store Connect.")
    w.last_activity = time.time()
    pid = proactive.promise_add("message the owner when the inisonline builder is at the 2FA prompt")
    a = run(proactive.audit(m, **probes()))
    assert not any(f"P{pid}" in x for x in a.review)  # fresh
    db.ex("UPDATE workers SET turns=2, last_result='At the Apple 2FA code prompt now.' WHERE id=?", w.id)
    a = run(proactive.audit(m, **probes()))
    line = next(x for x in a.review if f"P{pid}" in x)
    assert "2FA code prompt" in line and "changed" in line
    db.ex("UPDATE promises SET nags=2, created=? WHERE id=?", time.time() - 7200, pid)
    db.kv_set("promise_sigs", {})
    a = run(proactive.audit(m, **probes()))
    assert any(x.startswith("ESCALATED") and f"P{pid}" in x for x in a.review)
    # past the escalation with nothing moving in its project: dropped with a record, never nagged forever
    db.ex("UPDATE promises SET nags=3, last_review=0 WHERE id=?", pid)
    a = run(proactive.audit(m, **probes()))
    assert any(f"dropped promise P{pid}" in x for x in a.actions)
    assert db.one("SELECT status FROM promises WHERE id=?", pid)["status"] == "dropped"


def test_tick_logs_outcome_and_watchdog_alerts():
    reset()

    class Bot:
        def __init__(self):
            self.events, self._proactive = [], None

        async def report_to_main(self, e, u="normal"):
            self.events.append(e)

        async def audit_post(self, t):
            pass

    b = Bot()
    db.kv_set("proactive_last_tick_done", time.time() - proactive.STALE_ALERT_S - 60)
    proactive.STARTED = time.time() - 99999
    msg = run(_wd(b))
    assert msg and "has not completed a tick" in msg and b.events and "self-health" in b.events[0]
    assert db.one("SELECT 1 FROM audit WHERE action='proactive_stale'")
    assert run(_wd(b)) is None  # restarted loop gets a fresh window; no second alert
    b._proactive.cancel()


def test_watchdog_allows_the_longer_ticks_the_usage_governor_asks_for(monkeypatch):
    """At RED the governor stretches ticks 3x (30 min); the watchdog called that 'stuck' every 20 min."""
    from aetheris import governor
    reset()

    class Bot:
        def __init__(self):
            self.events, self._proactive = [], None

        async def report_to_main(self, e, u="normal"):
            self.events.append(e)

        async def audit_post(self, t):
            pass
    monkeypatch.setattr(governor, "tick_factor", lambda now=None: 3.0)
    b = Bot()
    db.kv_set("proactive_last_tick_done", time.time() - proactive.STALE_ALERT_S - 60)   # 21 min: fine at 3x
    proactive.STARTED = time.time() - 99999
    assert run(_wd(b)) is None and not b.events
    db.kv_set("proactive_last_tick_done", time.time() - 3 * proactive.STALE_ALERT_S - 60)
    assert run(_wd(b)) and b.events
    b._proactive.cancel()


async def _wd(b):
    r = await proactive.watchdog(b)
    return r


def test_skips_running_waiting_done_stopped_planner():
    reset()
    m = Manager()
    add(m, "running", busy=True)
    add(m, "stopped", status="stopped")
    add(m, "plan", kind="planner")
    q = add(m, "asking")
    db.ex("INSERT INTO questions(id,worker_id,question,status,created) VALUES('q1',?,?,'pending',?)",
          q.id, "which?", time.time())
    add(m, "waits")
    proactive.mark_project("waits", "waiting", "needs the owner's Play Console login")
    add(m, "finished")
    proactive.mark_project("finished", "done")
    a = run(proactive.audit(m, **probes()))
    # marked waiting without a question, and a stopped agent in a project that isn't archived: the owner is asked
    # once each (nothing open may hang silently); nothing else acts
    assert a.review == [] and len(a.actions) == 2, a.actions
    assert "waits: marked waiting without a question" in a.actions[0] and "stopped: idle with no next step" in a.actions[1]
    a = run(proactive.audit(m, **probes()))
    assert a.review == [] and a.actions == [], (a.review, a.actions)      # asked once, not every tick
    info = "\n".join(a.info)
    assert "running: working (" in info and "waiting on the owner's answer" in info and "Play Console" in info
    assert "planner idle" in info


def test_mass_stop_root_cause_and_resume():
    reset()
    m = Manager()
    ws = [add(m, f"p{i}", status="running", busy=True) for i in range(3)]
    run(proactive.audit(m, **probes()))  # snapshot: 3 working
    for w in ws:
        w.busy = False
        w.set_status("exited")
    proactive.STARTED = time.time() + 1  # as if Aetheris restarted since the snapshot
    a = run(proactive.audit(m, **probes()))
    alert = next(x for x in a.alerts if x.startswith("mass stop"))
    assert "Aetheris restarted" in alert and "3 workers" in alert
    # resumed in waves (proactive.resume.wave_size 2 per tick): two now, the third on the next tick
    assert sorted(len(w.sent) for w in ws) == [0, 1, 1]
    assert db.one("SELECT 1 FROM audit WHERE action='mass_stop'")
    for w in ws:
        w.busy = False
    a = run(proactive.audit(m, **probes()))
    assert all(len(w.sent) == 1 for w in ws), a.info + a.review + a.actions


def test_mass_stop_deliberate_not_resumed():
    reset()
    m = Manager()
    ws = [add(m, f"d{i}", status="running", busy=True) for i in range(3)]
    run(proactive.audit(m, **probes()))
    proactive.STARTED = 0
    for w in ws:
        w.busy = False
        w.set_status("stopped")
    db.kv_set("last_deliberate_stop", time.time())
    a = run(proactive.audit(m, **probes()))
    assert any("deliberate" in x for x in a.alerts) and all(w.sent == [] for w in ws)


def test_resume_limit_then_tell_ari_once():
    reset()
    m = Manager()
    w = add(m, "flaky", status="exited")
    for _ in range(proactive.RESUME_MAX):
        db.kv_set("resume_backoff", {})   # the per-project backoff (test_resume_policy) is not what this tests
        w.sent.clear()
        w.busy = False
        w.set_status("exited")
        run(proactive.audit(m, **probes()))
        assert len(w.sent) == 1
    w.busy = False
    w.set_status("exited")
    db.kv_set("resume_backoff", {})
    a = run(proactive.audit(m, **probes()))
    assert any("keeps stopping" in x for x in a.alerts)
    a = run(proactive.audit(m, **probes()))
    assert not any("keeps stopping" in x for x in a.alerts)


def test_hosts_alert_on_change_laptop_quiet():
    reset()
    m = Manager()
    a = run(proactive.audit(m, **probes(hosts={"laptop": False})))
    assert a.alerts == []                                  # quiet host: never alerted
    for _ in range(proactive.DOWN_TICKS - 1):              # a TCP blip is not "down"
        a = run(proactive.audit(m, **probes(hosts={"web": False})))
        assert a.alerts == [], a.alerts
    a = run(proactive.audit(m, **probes(hosts={"web": False})))
    assert a.alerts == [f"web is DOWN (no connection for {proactive.DOWN_TICKS} checks in a row)"], a.alerts
    a = run(proactive.audit(m, **probes(hosts={"web": False})))
    assert a.alerts == []                                  # said once
    a = run(proactive.audit(m, **probes()))
    assert a.alerts == ["web is reachable again"], a.alerts


def test_slow_host_is_never_unreachable_and_alerts_late():
    reset()
    m = Manager()
    t0 = time.time()
    for i in range(3):
        a = run(proactive.audit(m, **probes(hosts={"db": "slow"}, state="slow")))
        assert a.alerts == [], a.alerts                    # TCP fine, commands time out: not "unreachable"
        assert any("db slow" in x for x in a.info) and any("the workstation slow" in x for x in a.info)
    st = db.kv_get("proactive_hoststate")
    for h in ("db", "the workstation"):
        st[h]["slow_since"] = t0 - proactive.SLOW_ALERT_S - 60   # pretend it has been slow for 31 minutes
    db.kv_set("proactive_hoststate", st)
    a = run(proactive.audit(m, **probes(hosts={"db": "slow"}, state="slow")))
    assert sorted(a.alerts) == sorted([f"{h} is up but overloaded (disk-bound?): commands have been timing out "
                                       f"for 31 min" for h in ("db", "the workstation")]), a.alerts
    a = run(proactive.audit(m, **probes(hosts={"db": "slow"}, state="slow")))
    assert a.alerts == []
    a = run(proactive.audit(m, **probes()))
    assert sorted(a.alerts) == ["db is reachable again", "the workstation is reachable again"], a.alerts


def test_classify_tcp_blip_keeps_state():
    st, al = proactive.classify("h", "slow", {}, 1000.0)
    assert st["state"] == "slow" and al is None
    st, al = proactive.classify("h", "unreachable", st, 1600.0)
    assert st["state"] == "slow" and st["tcp_fail"] == 1 and al is None   # one failed connect: unchanged
    st, al = proactive.classify("h", "up", st, 1700.0)
    assert st["state"] == "up" and st["tcp_fail"] == 0 and st["slow_since"] is None and al is None


def test_two_stage_probe():
    calls = []

    async def fake_resolve(alias):
        return ("192.0.2.10", 22)

    async def tcp(addr, port, timeout=5):
        calls.append(("tcp", addr, port))
        return tcp.ok
    orig = proactive.resolve, proactive.tcp_ok
    proactive.resolve, proactive.tcp_ok = fake_resolve, tcp
    try:
        results = iter([False, True])

        async def flaky():
            calls.append("cmd")
            return next(results)
        tcp.ok = True
        assert run(proactive._two_stage("web", flaky)) == "up" and calls.count("cmd") == 2   # retried once

        async def stuck():
            return False
        assert run(proactive._two_stage("web", stuck)) == "slow"
        tcp.ok = False
        assert run(proactive._two_stage("web", stuck)) == "unreachable"
        assert run(proactive._two_stage(None, stuck)) == "slow"     # local machine: no TCP stage
    finally:
        proactive.resolve, proactive.tcp_ok = orig


def test_overload_alert():
    reset()
    a = run(proactive.audit(Manager(), **probes(load=40)))
    assert any("overloaded" in x for x in a.alerts)
    a = run(proactive.audit(Manager(), **probes(load=40)))
    assert not any("overloaded" in x for x in a.alerts)  # at most hourly


def test_promises_capture_review_resolve():
    reset()
    ids = proactive.capture_promises("Done. I'll DM you when the build is finished. Nothing else.", "main")
    assert len(ids) == 1
    assert proactive.capture_promises("I'll DM you when the build is finished.", "main") == ids  # dedupe
    assert proactive.capture_promises("The build passed.", "main") == []
    a = run(proactive.audit(Manager(), **probes()))
    assert a.review == [] and any("P%d" % ids[0] in x for x in a.info)  # too fresh to nag
    db.ex("UPDATE promises SET created=?", time.time() - 3600)
    a = run(proactive.audit(Manager(), **probes()))
    assert any(x.startswith("open promise P") for x in a.review)
    a = run(proactive.audit(Manager(), **probes()))
    assert any(x.startswith("open promise P") for x in a.review)  # not judged yet (deferred): still owed
    proactive.note_nags(a.nag_ids)  # the brain saw it
    a = run(proactive.audit(Manager(), **probes()))
    assert a.review == []  # backoff
    assert proactive.promise_resolve(ids[0], "sent") and not proactive.open_promises()
    due = proactive.promise_add("check the backup", time.time() - 5)
    a = run(proactive.audit(Manager(), **probes()))
    assert any(f"P{due}" in x for x in a.review)


def test_todo_memory_note_reviewed_with_backoff():
    reset()
    db.ex("INSERT INTO memories(kind,text,created,active) VALUES('note','DM him when the resize is done',?,1)",
          time.time())
    a = run(proactive.audit(Manager(), **probes()))
    assert any("memory todo" in x for x in a.review)
    a = run(proactive.audit(Manager(), **probes()))
    assert not any("memory todo" in x for x in a.review)


class FakeBot:
    def __init__(self):
        self.delivered, self.audits = [], []

    async def deliver(self, text, urgency="normal", **k):
        self.delivered.append(text)

    async def report_to_main(self, text, urgency="normal", **k):
        self.reported = getattr(self, "reported", []) + [text]

    async def audit_post(self, text):
        self.audits.append(text)


def test_tick_digest_only_when_something_changed():
    reset()
    bot = FakeBot()
    orig = proactive.audit
    calls = []

    async def fake_handle(key, text, where, **k):
        calls.append(text)
        return "NOTHING"
    oh = brain_mod.brain.handle
    brain_mod.brain.handle = fake_handle
    try:
        async def quiet(m):
            return proactive.Audit()
        proactive.audit = quiet
        run(proactive.tick(bot))
        assert bot.delivered == [] and calls == []  # nothing to do: no LLM, no DM

        async def review(m):
            a = proactive.Audit()
            a.review.append("project x idle")
            return a
        proactive.audit = review
        run(proactive.tick(bot))
        assert len(calls) == 1 and "proactive loop" in calls[0] and bot.delivered == []  # brain said NOTHING

        async def alert(m):
            a = proactive.Audit()
            a.alerts.append("web is UNREACHABLE")
            return a
        proactive.audit = alert
        run(proactive.tick(bot))
        run(proactive.tick(bot))
        # never a standalone digest: the alert is handed to the main conversation once (not repeated)
        assert bot.delivered == [] and bot.reported == ["the proactive audit raised: web is UNREACHABLE"]

        brain_mod.brain.inflight["main"] = time.time()  # owner mid-turn: judgement deferred
        calls.clear()
        proactive.audit = review
        run(proactive.tick(bot))
        assert calls == []
        brain_mod.brain.inflight.pop("main")
    finally:
        proactive.audit, brain_mod.brain.handle = orig, oh


def test_tools_wired_without_new_tools():
    names = [t["name"] for t in brain_mod.TOOLS]
    assert len(names) == len(set(names)) and len(names) <= 20
    n_strict, n_union = brain_mod.tool_limits()
    assert n_strict <= brain_mod.STRICT_TOOL_MAX and n_union <= brain_mod.STRICT_UNION_MAX
    assert not any(n in names for n in ("promise", "proactive", "audit", "todo"))
    mem = next(t for t in brain_mod.TOOLS if t["name"] == "memory")
    wk = next(t for t in brain_mod.TOOLS if t["name"] == "workers")
    assert {"promise", "promises", "resolve"} <= set(mem["input_schema"]["properties"]["action"]["enum"])
    assert {"audit", "mark"} <= set(wk["input_schema"]["properties"]["action"]["enum"])
    assert "Proactive" in brain_mod.SYSTEM and "never wait to be asked" in brain_mod.SYSTEM
    reset()
    B = brain_mod.brain
    out = run(B._tool("memory", {"action": "promise", "text": "report the resize", "expires": None}, "main"))
    pid = int(out.split()[1][1:])
    assert "report the resize" in run(B._tool("memory", {"action": "promises"}, "main"))
    assert run(B._tool("memory", {"action": "resolve", "id": pid, "text": "told him", "kind": "dropped"},
                       "main")) == "resolved"
    assert db.one("SELECT status FROM promises WHERE id=?", pid)["status"] == "dropped"
    import inspect
    from aetheris import worker_mcp
    assert "aetheris_status" in inspect.getsource(worker_mcp)



def test_long_deliveries_are_chunked():
    """Discord rejects messages over 2000 chars: digests and worker notes must be split."""
    from aetheris import bot as bot_mod
    import types
    sent = []

    class Owner:
        async def send(self, t):
            assert len(t) <= 2000
            sent.append(t)
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)

    async def owner():
        return Owner()
    b.owner = owner
    orig = bot_mod.av.route
    bot_mod.av.route = lambda u: "dm"
    try:
        run(b.deliver("x" * 4500, "normal"))
    finally:
        bot_mod.av.route = orig
    assert len(sent) == 3 and sum(map(len, sent)) == 4500  # plain text, no divider
    sent.clear()
    b._connection = types.SimpleNamespace(user=None)

    async def get_thread(tid):
        return Owner()
    b.get_thread = get_thread
    m = Manager()
    w = add(m, "longnote")
    orig_mgr = bot_mod.manager.workers
    bot_mod.manager.workers = m.workers
    from aetheris import threads
    threads.open_thread(w.thread_id)
    try:
        run(b.worker_note(w.id, "y" * 3000, "low"))
    finally:
        bot_mod.manager.workers = orig_mgr
    assert len(sent) == 2


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)


def test_auto_resume_alone_never_dms_ari():
    """Routine resumes/restarts go to #audit silently, not to the owner's DMs."""
    reset()
    bot = FakeBot()
    orig = proactive.audit

    async def resumed(m):
        a = proactive.Audit()
        a.actions.append("resumed w123 (Aetheris): exited")
        return a
    proactive.audit = resumed
    try:
        run(proactive.tick(bot, use_llm=False))
    finally:
        proactive.audit = orig
    assert bot.delivered == []
    assert any("resumed w123" in x for x in bot.audits)


def test_thread_start_notice_has_no_mention_and_is_silent():
    import inspect
    from aetheris import bot as botmod
    txt = botmod.thread_start_text("Builder", "wcab3", "aetheris", "~/aetheris-src")
    assert "<@" not in txt and txt.startswith("Builder **wcab3** for **aetheris**")
    src = inspect.getsource(botmod.AetherisBot.open_worker)
    assert "<@{config.DISCORD_OWNER_ID}> {role}" not in inspect.getsource(botmod)
    assert botmod.QUIET["allowed_mentions"].users is False
    assert "silent=True" in src


def test_limbo_rule_runs_in_the_audit_and_resumes_an_idle_unfinished_project(monkeypatch):
    """Integration: with the limbo rule on, the audit handles an idle, unfinished project deterministically
    (no 'needs judgement' review) and records the outcome."""
    from aetheris import limbo
    reset(limbo_rule=True)
    config.C["limbo"].update(idle_minutes=20, resume_cap=3, window_hours=6, cooldown_minutes=30)
    m = Manager()
    w = add(m, "stuck", result="Wrote half the parser; next step is the tests")
    w.last_activity = time.time() - 3600
    sent = []

    async def resume(w_, why, a_, manager, prompt=None, sessions=None):
        sent.append((w_.id, prompt))
        return True
    monkeypatch.setattr(proactive, "_resume", resume)
    a = run(proactive.audit(m, **probes()))
    assert sent and sent[0][0] == w.id and "Continue with the next concrete step" in sent[0][1]
    assert not any("stuck" in r for r in a.review)
    assert (db.kv_get(limbo.KV) or {}).get("stuck", {}).get("outcome") == "resumed"


def _quiet_send(w):
    """A send that is recorded but leaves the agent idle (as a real worker looks right after the call)."""
    async def send(text):
        w.sent.append(text)
    w.send = send


def test_answered_owner_question_is_delivered_without_a_second_what_next_question():
    """Live 12-25: a project waiting on an owner-only item whose question triage had just answered got a second
    owner question ("idle with no next step; asked the owner what next") in the same tick the answer was delivered:
    the closing invariant ran before the answers were delivered and didn't count the answered question."""
    from aetheris import limbo
    reset(limbo_rule=True)
    m = Manager()
    w = add(m, "shop", result="Built and tested.\nOWNER-ONLY: enter the 2FA code")
    _quiet_send(w)
    a = run(proactive.audit(m, **probes()))
    qs = db.q("SELECT id FROM questions")
    assert len(qs) == 1 and (db.kv_get("project_state") or {})["shop"]["state"] == "waiting", a.actions
    q1 = qs[0]["id"]
    # triage answers it (later: out of this tick's same-tick guard)
    db.ex("UPDATE questions SET created=?, status='answered', answer='the code is in the vault', answered=?, "
          "answered_by='aetheris' WHERE id=?", time.time() - 900, time.time() - 5, q1)
    a = run(proactive.audit(m, **probes()))
    assert len(w.sent) == 1 and "the code is in the vault" in w.sent[0]
    assert db.one("SELECT COUNT(*) n FROM questions")["n"] == 1, (a.actions, [
        r["question"] for r in db.q("SELECT question FROM questions")])
    assert not any("asked the owner what next" in x for x in a.actions), a.actions
    assert not db.one("SELECT 1 FROM audit WHERE action='proactive_invariant'")
    # the next tick (agent still idle, answer just given): still no "what next?" question
    a = run(proactive.audit(m, **probes()))
    assert db.one("SELECT COUNT(*) n FROM questions")["n"] == 1 and limbo.just_delivered("shop", time.time(), 60)


def test_triage_archive_answer_never_archives_a_project():
    """Live 12-25: triage answered the audit's own "what next?" with "Archive it…" and the next tick archived the
    project by itself. Only the owner archives: from triage it waits on the owner, who is told once."""
    from aetheris import limbo
    reset(limbo_rule=True)
    m = Manager()
    w = add(m, "shop", result="Shipped the page.")
    _quiet_send(w)
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,answer,answered,answered_by) "
          "VALUES('qarc001',?,'shop has no agent working. What next: give it a task, or archive it?','[]','normal',"
          "'answered',?,'Archive it, nothing is left to do',?,'aetheris')", w.id, time.time() - 900, time.time())
    db.kv_set(limbo.KV_QUESTIONS, {"qarc001": {"key": "shop", "wid": w.id}})
    proactive.mark_project("shop", "waiting", "asked what next (qarc001)", by="rule")
    ps = db.kv_get("project_state")
    ps["shop"]["asked"] = "qarc001"
    db.kv_set("project_state", ps)
    a = run(proactive.audit(m, **probes()))
    st = (db.kv_get("project_state") or {})["shop"]
    assert st["state"] == "waiting" and st.get("archive_refused") == "qarc001", st
    assert sum("only" in x and "archives a project" in x for x in a.alerts) == 1, a.alerts
    assert not w.sent and db.one("SELECT COUNT(*) n FROM questions")["n"] == 1      # no new question either
    for _ in range(2):                                                               # told once; stays waiting
        a = run(proactive.audit(m, **probes()))
        assert (db.kv_get("project_state") or {})["shop"]["state"] == "waiting"
        assert not any("archives a project" in x for x in a.alerts) and not a.actions, (a.alerts, a.actions)
    assert db.one("SELECT COUNT(*) n FROM questions")["n"] == 1
    # the owner's own "archive it" does archive
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,answer,answered,answered_by) "
          "VALUES('qarc002',?,'archive shop?','[]','normal','answered',?,'archive it',?,'owner')", w.id,
          time.time() - 900, time.time())
    db.kv_set(limbo.KV_QUESTIONS, {"qarc002": {"key": "shop", "wid": w.id}})
    run(proactive.audit(m, **probes()))
    assert (db.kv_get("project_state") or {})["shop"]["state"] == "done"


def test_audit_cancels_pending_questions_of_an_archived_project():
    reset()
    m = Manager()
    w = add(m, "gone")
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created) "
          "VALUES('qgone01',?,'which colour?','[]','normal','pending',?)", w.id, time.time() - 7200)
    db.kv_set("project_state", {"gone": {"state": "done", "by": "rule", "ts": time.time()}})   # archived earlier
    a = run(proactive.audit(m, **probes()))
    assert db.one("SELECT status FROM questions WHERE id='qgone01'")["status"] == "cancelled"
    assert any("cancelled 1 pending question" in x for x in a.actions), a.actions
