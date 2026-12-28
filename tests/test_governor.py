"""Offline: the weekly usage governor. Pacing is a straight line from the weekly reset (plus a burst allowance);
levels by ratio; the policy table caps running agents, queues new starts, pauses auto-resume, picks a cheaper
builder model; priority projects, overrides and the owner's own requests always run; the queue drains when the
level allows or one item per new day (not at red); the owner's own figure wins while newer; off = no limits."""
LEGACY_RUNSTATE = True
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, governor as G  # noqa: E402

H = 3600
D = 86400
START = 1_797_000_000.0            # a window start
END = START + 7 * D


def setup(enabled=True, **gov):
    config.C["governor"] = {"enabled": enabled, "refresh_minutes": 10, "burst_points": 5,
                            "thresholds": {"yellow": 1.0, "orange": 1.3, "red": 1.6, "red_total": 85},
                            "policies": {}, "priority_projects": [], **gov}
    for k in (G.KV_USAGE, G.KV_QUEUE, G.KV_OVERRIDES, G.KV_TOLD, G.KV_PRIORITY, G.KV_ASKED, G.KV_PAUSED):
        db.kv_set(k, None)
    G.OWNER.set(False)


def usage(used, at):
    db.kv_set(G.KV_USAGE, {"claude": {"used": used, "resets_at": END, "window_start": START, "fable": 0.0,
                                      "source": "claude", "at": at}})


def test_pace_is_a_straight_line_plus_burst():
    p = G.pace(26, START, END, START + D, 5)
    assert abs(p["budget"] - (100 / 7 + 5)) < 1e-6 and p["day"] == 2 and p["day_index"] == 1
    assert G.pace(0, START, END, END + D, 5)["budget"] == 100.0


def test_levels_match_the_owner_example():
    setup()
    # day 1 evening (15.5 h in), 26% used: about 1.8x the line -> red
    now = START + 15.5 * H
    usage(25.7, now)
    st = G.state(now)
    assert st["level"] == "red" and st["policy"]["max_running"] == 10     # configurable, high by default
    usage(9, now)                                  # under pace
    assert G.state(now)["level"] == "green"
    usage(15, now)                                 # ratio ~1.07 -> yellow
    assert G.state(now)["level"] == "yellow"
    usage(19, now)                                 # ~1.36 -> orange
    assert G.state(now)["level"] == "orange"
    usage(86, END - H)                             # over the red total but under pace: green (use the week up)
    assert G.state(END - H)["level"] == "green"


def test_policy_table_overrides_from_config():
    setup(policies={"orange": {"max_running": 3, "builder_model": ""}})
    assert G.policy("orange")["max_running"] == 3 and G.policy("orange")["new_projects"] == "queue"
    assert G.policy("red")["max_running"] == 10
    assert G.policy("green")["max_running"] == 60 and G.policy("yellow")["max_running"] == 40
    setup(max_running={"green": 99})
    assert G.policy("green")["max_running"] == 99 and G.policy("yellow")["max_running"] == 40


class W:
    def __init__(self, wid, project, busy=False, kind="builder"):
        self.id, self.project, self.busy, self.kind, self.session_id = wid, project, busy, kind, ""


def test_cap_starts_resume_and_model_by_level_with_exemptions():
    setup(priority_projects=["Keeper"], max_running={"red": 1})
    now = START + 15.5 * H
    usage(25.7, now)                                         # red: cap 1
    a, b, c = W("w1", "alpha", busy=True), W("w2", "beta"), W("w3", "keeper")
    m = types.SimpleNamespace(workers={x.id: x for x in (a, b, c)})
    assert G.may_run(a, m, now)[0]                           # already running
    ok, why = G.may_run(b, m, now)
    assert not ok and "cap 1" in why
    assert G.may_run(c, m, now)[0]                           # priority project
    assert G.may_start("newthing", now)[0] == "queue" and G.may_start("keeper", now)[0] == "allow"
    assert not G.may_auto_resume("beta", now) and G.may_auto_resume("keeper", now)
    assert G.builder_model("builder", "beta", now) == "sonnet" and G.builder_model("builder", "keeper", now) == ""
    assert G.tick_factor(now) == 3.0
    G.set_override("beta", 2, now=now)                       # the owner: "override budget for beta"
    assert G.may_run(b, m, now)[0] and G.may_start("beta", now)[0] == "allow"
    tok = G.OWNER.set(True)                                  # the owner's explicit request always wins
    try:
        assert G.may_run(W("w4", "gamma"), m, now)[0]
        rule, why = G.may_start("gamma", now)
        assert rule == "allow" and "red" in why               # runs, the budget state is mentioned
    finally:
        G.OWNER.reset(tok)


def test_queue_drains_when_allowed_or_one_per_new_day_not_at_red():
    setup()
    t1 = START + 15.5 * H
    usage(19, t1)                                            # orange: starts queue
    G.enqueue({"kind": "start", "project": "p1", "why": "x"}, now=t1)
    G.enqueue({"kind": "start", "project": "p2", "why": "x"}, now=t1 + 60)
    assert len(G.queue()) == 2 and G.due(t1) == []
    t2 = START + D + 2 * H                                   # next day, still over pace (orange)
    usage(30, t2)
    due = G.due(t2)
    assert [x["project"] for x in due] == ["p1"]              # one per day, oldest first
    usage(60, t2)                                            # red: nothing from the queue
    assert G.due(t2) == []
    usage(5, t2)                                             # green: everything that waits
    assert [x["project"] for x in G.due(t2)] == ["p1", "p2"]


def test_drain_starts_and_tells_once():
    setup()
    now = START + D + 2 * H
    usage(5, now)
    G.enqueue({"kind": "start", "worker_kind": "builder", "project": "p1", "cwd": "/x", "brief": "b",
               "thread_id": None, "why": "x"}, now=now)
    started, told = [], []

    class Bot:
        async def open_worker(self, kind, project, cwd, brief, thread_id, from_queue=False):
            started.append((project, from_queue))
            return "started"

        async def report_to_main(self, text, urgency="normal"):
            told.append(text)

    async def go():
        out = await G.drain(Bot(), types.SimpleNamespace(workers={}, get=lambda i: None), now)
        await asyncio.sleep(0)
        return out
    out = asyncio.run(go())
    assert started == [("p1", True)] and G.queue() == [] and len(out) == 1 and len(told) == 1


def test_owner_figure_wins_while_newer_and_a_past_week_resets():
    setup()
    now = START + 2 * D
    usage(40, now - H)
    G.set_manual(20, resets_at=END, now=now)
    assert G.usage(now)["used"] == 20 and G.usage(now)["source"] == "owner"
    usage(45, now + H)                                       # a newer reading
    assert G.usage(now + 2 * H)["used"] == 45
    u = G.usage(END + H)                                     # the week has reset since
    assert u["used"] == 0 and u["window_start"] == END


def test_parse_usage_from_claude_codes_usage_data():
    d = {"limits": [{"kind": "weekly_all", "percent": 26, "percent_precise": 25.7,
                     "resets_at": "2026-12-20T15:00:00.603216+00:00"},
                    {"kind": "weekly_scoped", "percent": 0, "percent_precise": 0.0,
                     "resets_at": "2026-12-20T15:00:00+00:00", "scope": {"model": {"display_name": "Fable"}}}],
         "window_started_at": "2026-12-13T15:00:00.603216+00:00"}
    u = G.parse_usage(d, now=1.0)
    assert u["used"] == 25.7 and u["fable"] == 0.0 and u["resets_at"] - u["window_start"] == 7 * D
    assert G.parse_usage({"seven_day": {"utilization": 30, "resets_at": "2026-12-20T15:00:00+00:00"}})["used"] == 30
    assert G.parse_usage({"error": "x"}) is None


def test_commands_and_off_switch():
    setup()
    assert "set to 30%" in asyncio.run(G.command("set week usage to 30%"))
    assert G.usage()["used"] == 30
    assert "override" in asyncio.run(G.command("override 3", "Alpha"))
    assert "alpha" in G.overrides()
    assert asyncio.run(G.command("bogus")).startswith("ERROR")
    setup(enabled=False)
    usage(99, START + H)
    st = G.state(START + H)
    assert not st["enabled"] and st["level"] == "green"
    assert G.may_start("x", START + H)[0] == "allow" and G.tick_factor(START + H) == 1.0
    assert G.status_line() == "usage governor: off"


def test_priority_list_per_instance_and_the_one_time_question():
    setup()
    now = START + 15.5 * H
    usage(25.7, now)                                       # red
    assert G.priorities() == [] and not G.priority_set()
    asked = []

    class Bot:
        async def report_to_main(self, text, urgency="normal"):
            asked.append(text)

    async def go():
        a1 = G.maybe_ask_priorities(Bot(), now)
        a2 = G.maybe_ask_priorities(Bot(), now)              # never asked twice
        await asyncio.sleep(0)
        return a1, a2
    assert asyncio.run(go()) == (True, False) and len(asked) == 1 and "priority" in asked[0]
    assert "set: blindspot, night-owl" in asyncio.run(G.command("priority Blindspot, Night-Owl"))
    assert G.priority_set() and G.exempt("blindspot", now) and not G.exempt("other", now)
    assert G.status_obj(now)["priority_projects"] == ["blindspot", "night-owl"]
    assert "(none)" in asyncio.run(G.command("priority none"))
    assert G.priority_set() and G.priorities() == []         # an empty choice is a choice: not asked again
    usage(5, now)
    setup()
    usage(5, now)                                           # green: never asks
    assert G.maybe_ask_priorities(Bot(), now) is False


def test_ordered_priorities_pause_the_rest_until_green_and_resume_by_rank():
    pause = {"non_priority": "pause"}
    setup(priority_projects=["aetheris", "aetheris-app"],
          throttle_order=["night-owl", "blindspot", "kite"],     # first = throttled first
          policies={"yellow": pause, "orange": pause, "red": pause})
    assert [G.rank(p) for p in ("aetheris", "aetheris-app")] == [0, 1]
    assert G.by_rank(["night-owl", "other", "kite", "blindspot", "aetheris-app"]) == \
        ["aetheris-app", "kite", "blindspot", "night-owl", "other"]
    now = START + 15.5 * H
    usage(25.7, now)                                            # red, cap 1
    me, app, lap = W("w1", "aetheris", busy=True), W("w2", "aetheris-app"), W("w3", "kite")
    m = types.SimpleNamespace(workers={x.id: x for x in (me, app, lap)})
    assert G.may_run(app, m, now)[0]                            # priority: runs past the cap
    ok, why = G.may_run(lap, m, now)
    assert not ok and "paused" in why                           # the rest wait for green
    assert G.may_start("kite", now)[0] == "queue" and not G.may_auto_resume("kite", now)
    assert G.may_auto_resume("aetheris-app", now)
    tok = G.OWNER.set(True)
    try:
        assert G.may_run(lap, m, now)[0]                        # the owner asked: it runs
    finally:
        G.OWNER.reset(tok)
    # queued items drain most important first
    usage(5, now)
    G.enqueue({"kind": "start", "project": "night-owl", "why": "x"}, now=now)
    G.enqueue({"kind": "start", "project": "kite", "why": "x"}, now=now + 1)
    assert [x["project"] for x in G.due(now)] == ["kite", "night-owl"]
    # paused for the budget: resumed at green, by rank, within the cap
    G.add_budget_paused(["night-owl", "blindspot", "kite"])
    resumed = []

    class Bot:
        async def resume_project(self, p, text=None):
            resumed.append(p)
            return "resumed"

        async def report_to_main(self, text, urgency="normal"):
            pass
    idle = types.SimpleNamespace(workers={})
    usage(30, now)                                              # not green: nothing resumes
    assert asyncio.run(G.resume_at_green(Bot(), idle, now)) == [] and resumed == []
    usage(5, now)

    async def go():
        out = await G.resume_at_green(Bot(), idle, now)
        await asyncio.sleep(0)
        return out
    asyncio.run(go())
    assert resumed == ["kite", "blindspot", "night-owl"] and G.budget_paused() == []


def test_starts_held_by_the_failover_run_after_it_even_at_red():
    from aetheris import failover
    setup()
    now = START + 15.5 * H
    usage(25.7, now)                                         # red: normal starts stay queued
    G.enqueue({"kind": "start", "project": "pc-only", "after_failback": True, "why": "repo not on standby"}, now=now)
    G.enqueue({"kind": "start", "project": "other", "why": "budget"}, now=now)
    orig = failover.on_standby
    try:
        failover.on_standby = lambda: True
        assert G.due(now) == []
        failover.on_standby = lambda: False
        assert [x["project"] for x in G.due(now)] == ["pc-only"]
    finally:
        failover.on_standby = orig


def test_on_the_standby_usage_is_read_with_the_primarys_login(monkeypatch):
    from aetheris import failover, host
    setup()
    calls = []

    async def fake_ssh(target, cmd, timeout=60):
        calls.append(target)
        return 0, '{"limits": [{"kind": "weekly_all", "percent_precise": 48.6, "resets_at": "2026-12-20T15:00:00+00:00"}]}'

    async def no_sh(cmd, timeout=60, local=False):
        raise AssertionError("read on the standby's own token")
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    monkeypatch.setattr(failover, "ssh", fake_ssh)
    monkeypatch.setattr(failover, "PRIMARY_HOST", "primary-host")
    monkeypatch.setattr(host, "sh", no_sh)
    u = asyncio.run(G.refresh(force=True))
    assert u["used"] == 48.6 and calls == ["primary-host"]


def test_subagents_inside_one_worker_count_once():
    setup()
    w = W("w9", "alpha", busy=True)
    m = types.SimpleNamespace(workers={"w9": w, "w9-dup": w})   # the same worker seen twice (its sub-agents)
    assert len(G.running(m)) == 1


def test_under_pace_is_green_even_late_in_the_week():
    """Live 12-26 day 7: 85% used vs 99% pace went red (red_total 85 regardless of pace), capping agents at 10."""
    from aetheris import governor as g
    assert g.level_for(85, 99) == "green"
    assert g.level_for(98, 99.5) == "green"
    assert g.level_for(99, 99.5) == "green"
    assert g.level_for(100, 99) == "red"                                      # the week is used up
    assert g.level_for(90, 50) == "red"                                       # far over pace
    assert g.policy(g.level_for(85, 99))["max_running"] == 60
