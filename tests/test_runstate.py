"""Offline: two states only (aetheris.runstate). Every project is running or archived; an agent never sits suspended,
idle, orphaned or waiting. The only valid reasons not to run are the owner's pause/hold, compute and the weekly
budget. Questions never block an agent (ask_human returns, pending questions are auto-answered with the
recommendation). A violation is fixed in the same tick, and one that survives two ticks is detected."""
import asyncio
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, limbo, proactive, runstate  # noqa: E402

NOW = 1_800_000_000.0


def reset():
    config.C["runstate"] = {"enabled": True, "auto_answer_minutes": 10, "revive_under_pace": True}
    config.C["limbo"] = {"enabled": True, "idle_minutes": 5, "resume_cap": 8, "window_hours": 6,
                         "head_max_age_days": 0, "exempt_projects": [], "live_urls": {}}
    for k in (runstate.KV_RUN, runstate.KV_VIOL, runstate.KV_RESTORE, runstate.KV_OWNER, runstate.KV_DETACHED,
              "project_state", limbo.KV, limbo.KV_QUESTIONS):
        db.kv_set(k, {})
    db.ex("DELETE FROM questions")


# ---------------------------------------------------------------- pure classification
def test_only_valid_reasons_are_not_violations():
    c = runstate.classify
    assert c({"busy": True})[0] == "running"
    assert c({"archived": True})[0] == "archived"
    assert c({"paused": True})[0] == "paused"
    assert c({"held": True})[0] == "held"
    assert c({"started": True})[0] == "starting"
    assert c({"refused": "mars is loaded (9.0 on 4 CPUs)"})[0] == "compute"
    assert c({"refused": "at the auto-resume cap (6/6 agents live)"})[0] == "compute"
    assert c({"refused": "weekly usage budget is red"})[0] == "budget"
    assert c({"refused": "3 agents already running (budget orange: cap 2, week 80% used vs 50% pace)"})[0] == "budget"
    assert c({"refused": "focus mode: the owner asked for only x"})[0] == "paused"
    assert c({"refused": "another agent is working in the same repo"})[0] == "running"
    # everything else is a violation, including every flavour of waiting
    for why in ("", "waiting on the owner's answer", "resume backoff: next automatic resume in 30 min",
                "auto-restarted 3x in 6h", "just went idle", "standby", "planner idle, waiting on the owner",
                "start failed: RuntimeError: boom"):
        assert c({"refused": why})[0] == "violation", why
    assert runstate.violations({"a": {"busy": True}, "b": {"refused": "waiting"}, "c": {"archived": True}}) == ["b"]


def test_limbo_never_decides_a_third_state():
    reset()
    rnd = random.Random(7)
    for _ in range(500):
        kind = rnd.choice(["done", "owner", "unfinished"])
        verdict = rnd.choice([None, "pass", "fail", "inconclusive", "ci_wait"])
        resumes = [NOW - rnd.uniform(0, 8 * 3600) for _ in range(rnd.randint(0, 12))]
        out = limbo.decide(kind, verdict, resumes, rnd.uniform(0, 7200), NOW, rnd.random() < 0.5)
        assert out in ("archive", "owner_continue", "ci_resume", "resume", "cap"), out
    assert limbo.decide("unfinished", None, [], 30, NOW) == "resume"        # no idle wait: within one tick
    assert limbo.decide("done", "pass", [], 0, NOW, True) == "archive"     # pinned or not: done is archived
    assert limbo.decide("owner", None, [], 0, NOW) == "owner_continue"


# ---------------------------------------------------------------- questions never block
def _q(qid, created, options=(), guest=0, wid="w1"):
    db.ex("INSERT INTO questions(id,worker_id,question,options,urgency,status,created,by_guest) "
          "VALUES(?,?,?,?,?,?,?,?)", qid, wid, f"question {qid}?", json.dumps(list(options)), "normal", "pending",
          created, guest)


def test_pending_questions_are_auto_answered_with_the_recommendation():
    reset()
    _q("qold1", NOW - 11 * 60, ["Ship it (recommended)", "Hold"])
    _q("qold2", NOW - 30 * 60)
    _q("qnew", NOW - 60, ["A", "B"])
    _q("qguest", NOW - 3600, ["approve", "decline"], guest=1)
    done = runstate.auto_answer(NOW)
    assert sorted(done) == ["qold1", "qold2"]
    r = {x["id"]: x for x in db.q("SELECT id, status, answer, answered_by FROM questions")}
    assert r["qold1"]["answer"] == "Ship it (recommended)" and r["qold1"]["answered_by"] == "aetheris"
    assert r["qold2"]["answer"] == "Go with your recommendation."
    assert r["qnew"]["status"] == "pending" and r["qguest"]["status"] == "pending"
    assert db.kv_get(runstate.KV_OWNER)        # the owner is told in the bundle


def test_ask_human_returns_without_an_answer_and_detaches():
    import importlib
    try:
        wm = importlib.import_module("aetheris.worker_mcp")
    except ModuleNotFoundError:
        import pytest
        pytest.skip("mcp not installed")
    posts = []
    out = wm._await_answer("qabc", "Use Postgres", wait_s=0.05, get=lambda p: {"status": "pending"},
                           post=lambda p, d: posts.append((p, d)) or {"ok": True})
    assert "Don't stop" in out and '"Use Postgres"' in out and posts[0][0] == "/ask_detach"
    out = wm._await_answer("qabc", None, wait_s=5, get=lambda p: {"status": "answered", "answer": "B"},
                           post=lambda p, d: posts.append(p))
    assert out == "Answer: B"


def test_detached_answer_is_delivered_as_a_message():
    reset()
    _q("qd1", NOW)
    runstate.detach("qd1", "w1")
    sent = []

    class Wk:
        id = "w1"

        async def send(self, text):
            sent.append(text)

    class M:
        def get(self, wid):
            return Wk()
    assert asyncio.run(runstate.deliver_detached(M())) == []       # not answered yet: nothing sent
    db.ex("UPDATE questions SET status='answered', answer='Use B', answered_by='owner' WHERE id='qd1'")
    assert asyncio.run(runstate.deliver_detached(M())) == ["qd1"] and "Use B" in sent[0]
    assert asyncio.run(runstate.deliver_detached(M())) == []       # once


def test_junk_answers_are_refused():
    from aetheris import app_api
    for junk in ("?", "/", " ... ", "!!", "-"):
        assert app_api.junk_answer(junk), junk
    for ok in ("K", "n", "Fix it", "2", "Ship"):
        assert not app_api.junk_answer(ok), ok


# ---------------------------------------------------------------- waiting is neutralised
def test_waiting_is_never_stored():
    reset()
    proactive.mark_project("alpha", "waiting", "needs the DNS login", by="brain")
    st = db.kv_get("project_state")["alpha"]
    assert st["state"] == "active" and "needs the DNS login" in db.kv_get(runstate.KV_OWNER)["alpha"]["items"]
    db.kv_set("project_state", {"beta": {"state": "waiting", "note": "asked q1", "ts": NOW}})
    assert runstate.neutralise_waiting() == ["beta"]
    assert db.kv_get("project_state")["beta"]["state"] == "active"


# ---------------------------------------------------------------- chaos: the tick fixes every violation
class FakeW:
    def __init__(self, wid, project):
        self.id, self.project, self.cwd, self.kind = wid, project, f"/tmp/{project}", "builder"
        self.busy = False
        self.last_activity = NOW - 3600


class FakeManager:
    def __init__(self, ws):
        self.workers = {w.id: w for w in ws}

    def get(self, wid):
        return self.workers.get(wid)

    get_or_load = get


def _row(w, result):
    return {"id": w.id, "last_result": result, "status": "idle", "project": w.project}


def _tick(monkeypatch, ws, results, refuse=None, verdict="pass", now=NOW):
    """One run-state pass over idle projects; refuse: project -> refusal text from the start path."""
    refuse = refuse or {}

    async def resume(w, why, a, manager, prompt=None, sessions=None, next_step=False):
        if refuse.get(w.project):
            a.refused[w.id] = refuse[w.project]
            return False
        w.busy = True       # the next step started a turn
        a.started.append(w)
        return True

    async def verify(cwd, key, result, now_, on=None):
        return verdict, ([] if verdict == "pass" else ["1 uncommitted file(s)"]), "head abc"

    async def next_step(w, result):
        return runstate.next_step_message(runstate.open_items("", result))
    monkeypatch.setattr(proactive, "_resume", resume)
    monkeypatch.setattr(limbo, "verify", verify)
    monkeypatch.setattr(runstate, "next_step", next_step)
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    a = proactive.Audit()
    open_keys = {w.project: _row(w, results[w.project]) for w in ws}
    busy = {w.project for w in ws if w.busy}
    out = asyncio.run(runstate.enforce(open_keys, busy, FakeManager(ws), a, now))
    return out, a


def test_chaos_idle_agents_are_all_running_or_archived_after_one_tick(monkeypatch):
    reset()
    rnd = random.Random(11)
    kinds = {"done": "DONE: shipped and pushed", "unfinished": "Wrote the parser; next step is the UI",
             "owner": "Built it.\nOWNER-ONLY: approve the store listing", "waiting": "All set; waiting on you",
             "blank": ""}
    ws, results = [], {}
    for i in range(40):
        k = rnd.choice(list(kinds))
        w = FakeW(f"w{i}", f"p{i}")
        w.busy = rnd.random() < 0.2
        ws.append(w)
        results[w.project] = kinds[k]
    out, a = _tick(monkeypatch, ws, results)
    assert not [k for k, (s, _) in out.items() if s == "violation"]
    for w in ws:
        s = out[w.project][0]
        assert s in ("running", "starting", "archived"), (w.project, s)
        if results[w.project].startswith("DONE"):
            assert s in ("archived", "running")
    # owner-only items went into the bundle, and the agent was told to carry on
    assert db.kv_get(runstate.KV_OWNER) or not any("OWNER-ONLY" in r for r in results.values())
    # second tick: everything that started is busy now; still no violation
    for w in ws:
        if out[w.project][0] == "starting":
            w.busy = True
    out2, _ = _tick(monkeypatch, [w for w in ws if out[w.project][0] != "archived"], results, now=NOW + 600)
    assert not [k for k, (s, _) in out2.items() if s == "violation"]


def test_compute_and_budget_are_the_only_accepted_refusals(monkeypatch):
    reset()
    ws = [FakeW("w1", "comp"), FakeW("w2", "budg"), FakeW("w3", "bad")]
    results = {w.project: "Wrote half; next step is the rest" for w in ws}
    refuse = {"comp": "proxmox is loaded (12.0 on 8 CPUs)", "budg": "weekly usage budget is red",
              "bad": "resume backoff: next automatic resume in 40 min"}
    out, a = _tick(monkeypatch, ws, results, refuse=refuse)
    assert out["comp"][0] == "compute" and out["budg"][0] == "budget" and out["bad"][0] == "violation"
    assert runstate.run_of("comp")["state"] == "compute"
    assert not a.alerts or not any("invariant" in x for x in a.alerts)
    # the same bad cause a second tick: detected as a stuck violation (alerted), never silently tolerated
    out, a = _tick(monkeypatch, ws, results, refuse=refuse, now=NOW + 600)
    assert any("run-state invariant" in x and "bad" in x.lower() for x in a.alerts)
    assert set(db.kv_get(runstate.KV_VIOL)) == {"bad"}


def test_no_suspended_agent_survives_two_ticks_without_a_valid_cause(monkeypatch):
    """The hard requirement: with no compute/budget refusal, after two ticks nothing is idle."""
    reset()
    ws = [FakeW(f"w{i}", f"s{i}") for i in range(12)]   # 11+ agents sat idle after DONE reports
    results = {w.project: ("DONE: report written" if i % 2 else "Paused here; will continue later")
               for i, w in enumerate(ws)}
    _tick(monkeypatch, ws, results, verdict="fail")      # DONE but the check fails: sent back with the evidence
    live = [w for w in ws if not db.kv_get("project_state", {}).get(w.project, {}).get("state") == "done"]
    out, a = _tick(monkeypatch, live, results, verdict="fail", now=NOW + 600)
    assert all(s in ("running", "starting", "archived") for s, _ in out.values())
    assert not db.kv_get(runstate.KV_VIOL)


def test_publish_emits_only_on_change(monkeypatch):
    reset()
    events = []
    from aetheris import app_hub
    monkeypatch.setattr(app_hub, "enabled", lambda: True)
    monkeypatch.setattr(app_hub, "emit", lambda t, k, d=None, **kw: events.append((t, k, d)))
    monkeypatch.setattr(app_hub, "threads_changed", lambda: None)
    assert runstate.publish("p", "compute", "host loaded", NOW)
    assert not runstate.publish("p", "compute", "host loaded", NOW + 1)
    assert runstate.publish("p", "running", "an agent is working", NOW + 2)
    assert [e[1] for e in events] == ["run_state", "run_state"] and events[0][0] == "project:p"
    assert events[0][2]["state"] == "compute"


def test_open_items_come_from_notes_then_the_result():
    items = runstate.open_items("HANDOFF.md:12:- [ ] wire the API\nPLAN.md:3:TODO tests", "Built it; still need docs.")
    assert items[0].endswith("wire the API") and any("still need docs" in i for i in items)
    msg = runstate.next_step_message(items)
    assert "wire the API" in msg and "OWNER-ONLY" in msg and "DONE:" in msg


def test_governor_revives_archived_unfinished_projects_under_pace(monkeypatch):
    reset()
    w = FakeW("wr", "revive")
    db.ex("DELETE FROM workers")
    db.ex("INSERT INTO workers(id, project, cwd, status, created) VALUES(?,?,?,?,?)", "wr", "revive", "/tmp/r",
          "idle", NOW)
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)
    runstate.archive("revive", "cap", "budget and compute free", revive=True)
    runstate.archive("doneproj", "done", "new work", revive=False)
    monkeypatch.setattr(runstate, "budget_state", lambda now=None: ("under", "week 40% used vs 60% pace"))

    async def room(manager):
        return True, "headroom"
    monkeypatch.setattr(runstate, "compute_state", room)

    async def start_next(w_, latest, key, a, manager, sessions, why, prompt=None):
        a.started.append(w_)
        return True, ""
    monkeypatch.setattr(runstate, "start_next", start_next)
    a = proactive.Audit()
    assert asyncio.run(runstate.govern(FakeManager([w]), a, now=NOW)) == ["revive"]
    assert db.kv_get("project_state")["revive"]["state"] == "active"
    assert "doneproj" in db.kv_get(runstate.KV_RESTORE)       # done work is not revived
    monkeypatch.setattr(runstate, "budget_state", lambda now=None: ("over", "week 70% used vs 60% pace"))
    runstate.archive("revive", "cap", "x", revive=True)
    assert asyncio.run(runstate.govern(FakeManager([w]), proactive.Audit(), now=NOW)) == []


def test_a_crash_looping_agent_is_archived_unfinished_not_restarted_forever(monkeypatch):
    reset()
    w = FakeW("wc", "loop")
    db.kv_set(limbo.KV, {"loop": {"resumes": [NOW - 60 * i for i in range(1, 9)]}})    # 8 next steps this window
    out, a = _tick(monkeypatch, [w], {"loop": "Crashed again; will continue"})
    assert out["loop"][0] == "archived" and not w.busy
    assert db.kv_get(runstate.KV_RESTORE)["loop"]["revive"] is True


# ---------------------------------------------------------------- overload: newest agents pulled back
def _hosts(monkeypatch, loads, cap=6):
    from aetheris import placement
    hs = {hid: placement.Host(hid, "", "/x", "/h", hid.upper(), cap) for hid in loads}
    monkeypatch.setattr(placement, "hosts", lambda: hs)
    monkeypatch.setattr(placement, "host_id", lambda w: w.host)
    monkeypatch.setattr(placement, "host_of", lambda w: hs[w.host])

    async def load(h, run=None, max_age=20):
        return loads[h.id]
    monkeypatch.setattr(placement, "host_load", load)
    config.C.setdefault("workers", {}).update(max_load_per_cpu=0.85, max_mem_percent=85)
    return hs


class RunW(FakeW):
    def __init__(self, wid, project, host, started):
        super().__init__(wid, project)
        self.host, self.started_at, self.busy, self.halted = host, started, True, None

    def proc_alive(self):
        return self.busy

    async def halt(self, why):
        self.busy, self.halted = False, why


def test_overload_has_hysteresis():
    config.C.setdefault("workers", {}).update(max_load_per_cpu=0.85, max_mem_percent=85)
    assert runstate.overloaded({"load1": 10, "cpus": 8, "mem_percent": 50}) is None      # 1.25/CPU: starts stop only
    assert runstate.overloaded({"load1": 12, "cpus": 8, "mem_percent": 50})              # 1.5/CPU > 1.275
    assert runstate.overloaded({"load1": 1, "cpus": 8, "mem_percent": 95})
    assert runstate.overloaded({}) is None


def test_the_newest_least_important_agent_is_pulled_back_one_per_host(monkeypatch):
    reset()
    _hosts(monkeypatch, {"pc": {"load1": 40, "cpus": 16, "mem_percent": 60},
                         "srv": {"load1": 2, "cpus": 8, "mem_percent": 40}})
    config.C.setdefault("governor", {})["priority_projects"] = ["vip"]
    ws = [RunW("a", "old", "pc", NOW - 7200), RunW("b", "new", "pc", NOW - 600),
          RunW("c", "vip", "pc", NOW - 300), RunW("d", "fresh", "pc", NOW - 30),     # started 30 s ago: left
          RunW("e", "calm", "srv", NOW - 100)]
    a = proactive.Audit()
    out = asyncio.run(runstate.throttle(FakeManager(ws), a, NOW))
    assert out == ["b"] and ws[1].halted and not ws[0].halted and not ws[2].halted and ws[4].busy
    assert "PC" in db.kv_get(runstate.KV_THROTTLED)["b"]["why"]
    assert runstate.classify({"refused": db.kv_get(runstate.KV_THROTTLED)["b"]["why"]})[0] == "compute"
    config.C["governor"]["priority_projects"] = []


def test_a_pulled_back_agent_waits_for_headroom_on_its_own_host(monkeypatch):
    reset()
    _hosts(monkeypatch, {"pc": {"load1": 15, "cpus": 16, "mem_percent": 60},
                         "srv": {"load1": 1, "cpus": 8, "mem_percent": 40}})
    w = RunW("b", "new", "pc", NOW - 600)
    w.busy = False
    ok, why = asyncio.run(runstate.host_room(FakeManager([w]), w))
    assert not ok and "PC" in why and runstate.cause_of(why) == "compute"
    _hosts(monkeypatch, {"pc": {"load1": 4, "cpus": 16, "mem_percent": 60}})
    assert asyncio.run(runstate.host_room(FakeManager([w]), w))[0]


# ---------------------------------------------------------------- under pace: spare work
def test_spare_work_restores_archived_projects_with_open_items(monkeypatch):
    reset()
    db.ex("DELETE FROM workers")
    ws = []
    for i, (p, by) in enumerate((("todo", "rule"), ("mine", "owner"), ("clean", "rule"))):
        db.ex("INSERT INTO workers(id, project, cwd, status, created) VALUES(?,?,?,?,?)", f"w{i}", p, f"/tmp/{p}",
              "idle", NOW)
        ws.append(FakeW(f"w{i}", p))
    db.kv_set("project_state", {p: {"state": "done", "by": by, "ts": NOW - 3600 * (i + 1)}
                                for i, (p, by) in enumerate((("todo", "rule"), ("mine", "owner"), ("clean", "rule")))})
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)

    async def items(w):
        return ["HANDOFF.md:3:- [ ] wire the export"] if w.project == "todo" else []
    started = []

    async def start_next(w_, latest, key, a, manager, sessions, why, prompt=None):
        started.append((key, prompt))
        return True, ""
    monkeypatch.setattr(runstate, "start_next", start_next)
    a = proactive.Audit()
    out = asyncio.run(runstate.spare_work(FakeManager(ws), a, now=NOW, slots=2, items_fn=items))
    assert out == ["todo"] and "wire the export" in started[0][1]
    ps = db.kv_get("project_state")
    assert ps["todo"]["state"] == "active" and ps["mine"]["state"] == "done" and ps["clean"]["state"] == "done"
    # nothing is looked at again within a day
    assert asyncio.run(runstate.spare_work(FakeManager(ws), proactive.Audit(), now=NOW + 600, slots=2,
                                           items_fn=items)) == []


def test_govern_spawns_spare_work_only_with_budget_margin(monkeypatch):
    reset()
    from aetheris import governor
    monkeypatch.setattr(runstate, "budget_state", lambda now=None: ("under", "week 40% used vs 60% pace"))

    async def room(manager):
        return True, "headroom"
    monkeypatch.setattr(runstate, "compute_state", room)
    calls = []

    async def spare(manager, a, sessions=None, now=None, slots=1, items_fn=None):
        calls.append(slots)
        return ["x"]
    monkeypatch.setattr(runstate, "spare_work", spare)
    monkeypatch.setattr(governor, "state", lambda now=None: {"known": True, "used": 40.0, "budget": 60.0})
    assert asyncio.run(runstate.govern(FakeManager([]), proactive.Audit(), now=NOW)) == ["x"] and calls == [2]
    monkeypatch.setattr(governor, "state", lambda now=None: {"known": True, "used": 59.0, "budget": 60.0})
    assert asyncio.run(runstate.govern(FakeManager([]), proactive.Audit(), now=NOW)) == []


def test_spare_work_never_restarts_excluded_projects(monkeypatch):
    """Scrapped / given-up / kept-closed projects (config list), owner archives (app, now or earlier) and projects a
    memory note calls scrapped are never restored, even with open items."""
    reset()
    db.ex("DELETE FROM workers")
    db.ex("DELETE FROM memories")
    db.ex("DELETE FROM audit")
    names = ["listed", "noted", "ownerold", "closedtest", "ok"]
    ws = []
    for i, p in enumerate(names):
        db.ex("INSERT INTO workers(id, project, cwd, status, created) VALUES(?,?,?,?,?)", f"w{i}", p, f"/tmp/{p}",
              "idle", NOW)
        ws.append(FakeW(f"w{i}", p))
    db.kv_set("project_state", {p: {"state": "done", "by": "brain", "ts": NOW - 60 * (i + 1)}
                                for i, p in enumerate(names)})
    config.C["runstate"]["never_restart"] = ["Listed"]
    db.ex("INSERT INTO memories(kind, text, active, created) VALUES('note', 'Owner 12-23: SCRAPPED the noted "
          "project. Do not restart it.', 1, 0)")
    db.ex("INSERT INTO memories(kind, text, active, created) VALUES('pref', 'keep closedtest CLOSED, testing only for now', 1, 0)")
    db.ex("INSERT INTO memories(kind, text, active, created) VALUES('note', 'ok is going well', 1, 0)")
    db.audit("aetheris", "project_mark", "ownerold: done by app ")
    monkeypatch.setattr(proactive, "tell_archived", lambda *a, **k: True)

    async def items(w):
        return ["PLAN.md:1:- [ ] more"]
    started = []

    async def start_next(w_, latest, key, a, manager, sessions, why, prompt=None):
        started.append(key)
        return True, ""
    monkeypatch.setattr(runstate, "start_next", start_next)
    out = asyncio.run(runstate.spare_work(FakeManager(ws), proactive.Audit(), now=NOW, slots=5, items_fn=items))
    assert out == ["ok"] and started == ["ok"]
    assert runstate.never_restart("listed") and runstate.never_restart("noted").startswith("memory")
    assert runstate.never_restart("ownerold") and runstate.never_restart("closedtest")
    assert runstate.never_restart("ok") is None
    # the governor's revival of archived-unfinished projects honours the same guard
    runstate.note_restore("noted", "x", revive=True)
    monkeypatch.setattr(runstate, "budget_state", lambda now=None: ("under", "w"))

    async def room(manager):
        return True, ""
    monkeypatch.setattr(runstate, "compute_state", room)
    monkeypatch.setattr(runstate, "budget_margin_ok", lambda now=None: False)
    started.clear()
    assert asyncio.run(runstate.govern(FakeManager(ws), proactive.Audit(), now=NOW)) == [] and started == []
    config.C["runstate"]["never_restart"] = []


def test_open_items_ignore_report_prose_and_ledgers():
    """Live 12-26: a finished report ("4 projects got their next step", "Each next step now also checks ...") and an
    old ledger line were sent back to the agent as its open items."""
    report = ("On the first tick after the restart, 4 projects got their next step. Each next step now also checks "
              "the agent's own host, not just whether any host has room.")
    assert runstate.open_items("", report) == []
    assert runstate.open_items("", "Shipped v2. Next step: wire the export.") == ["Next step: wire the export"]
    assert "private/LEDGER.md" not in runstate.OPEN_FILES


def test_a_done_line_at_the_end_counts_and_quoted_markers_are_not_items():
    """Live 12-26: a report ending in "DONE: ..." was read as unfinished, and its sentence describing the markers
    ('"next step:" or "still need" in a result') came back as an open item."""
    report = ("Long report first.\n" * 40 + 'It now reads only real to-do markers: unchecked boxes and "next step:" '
              'or "still need" in a result.\n\nDONE: guard deployed (a009db7)')
    assert limbo.classify(report) == "done"
    assert runstate.open_items("", report) == []
    assert runstate.open_items("", "Shipped. Next step: docs.") == ["Next step: docs"]
