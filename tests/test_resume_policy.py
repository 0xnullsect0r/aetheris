"""Offline: the proactive loop's resume policy (aetheris.resume_policy) and the startup stall it was fixed with.
Live 12-26 01:10-01:20: the brain was SIGKILLed three times by the control service's watchdog (the app's thread list
froze its event loop at 100% CPU), and at each restart the loop resumed every idle, unfinished project together."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: F401
from test_proactive import add, probes, reset, run

from aetheris import config, db, proactive, resume_policy, threads
from aetheris.workers import Manager


def setup_function(_):
    reset()
    for k in (resume_policy.KV_FOCUS, resume_policy.KV_POLICY, resume_policy.KV_BACKOFF):
        db.kv_set(k, {})


def _exited(m, project):
    w = add(m, project, status="exited")
    return w


def test_focus_mode_resumes_only_the_named_projects_and_leaves_the_rest_alone():
    m = Manager()
    keep, other = _exited(m, "keep-me"), _exited(m, "not-now")
    resume_policy.set_focus(["keep-me"], by="owner")
    a = run(proactive.audit(m, **probes()))
    assert len(keep.sent) == 1 and other.sent == []
    assert any("outside the owner's focus" in x for x in a.info)
    assert not db.one("SELECT 1 FROM questions")            # never asked about: focus is an explanation
    resume_policy.set_focus(None)
    other.busy = False
    run(proactive.audit(m, **probes()))
    assert len(other.sent) == 1


def test_focus_from_config_only_projects():
    config.C.setdefault("proactive", {})["resume"] = {"only_projects": ["Keep-Me"]}
    try:
        assert resume_policy.in_focus("keep-me") and not resume_policy.in_focus("other")
    finally:
        config.C["proactive"].pop("resume")
    assert resume_policy.in_focus("other")


def test_paused_project_never_auto_resumed_even_via_resume_directly():
    m = Manager()
    w = _exited(m, "held")
    proactive.mark_project("held", "paused", by="owner")
    a = proactive.Audit()
    assert run(proactive._resume(w, "mass stop: x", a, m)) is False
    assert w.sent == [] and "paused" in a.held[w.id]


def test_per_project_backoff_doubles_and_resets_after_the_window():
    t0 = 1_000_000.0
    e1 = resume_policy.note("p", now=t0)
    e2 = resume_policy.note("p", now=t0 + 1)
    e3 = resume_policy.note("p", now=t0 + 2)
    assert [e1["next"] - t0, e2["next"] - t0 - 1, e3["next"] - t0 - 2] == [600, 1200, 2400]
    assert resume_policy.backoff_left("p", now=t0 + 2) == 2400
    late = t0 + 2 + 7 * 3600                                 # past resume_window_hours (6): starts over
    assert resume_policy.note("p", now=late)["n"] == 1
    for _ in range(12):
        e = resume_policy.note("q", now=t0)
    assert e["next"] - t0 == 360 * 60                        # capped at backoff_max_minutes


def test_backoff_holds_a_crash_looping_project_between_ticks():
    m = Manager()
    w = _exited(m, "crashy")
    run(proactive.audit(m, **probes()))
    assert len(w.sent) == 1
    w.busy = False
    w.set_status("exited")
    a = run(proactive.audit(m, **probes()))
    assert len(w.sent) == 1 and "resume backoff" in a.held[w.id]
    assert db.one("SELECT 1 FROM audit WHERE action='auto_resume_held'")
    assert not db.one("SELECT 1 FROM questions")


def test_wave_size_and_concurrency_cap_from_config_and_runtime_override():
    m = Manager()
    ws = [_exited(m, f"p{i}") for i in range(5)]
    resume_policy.set_policy(wave_size=3, max_concurrent=10)
    run(proactive.audit(m, **probes()))
    assert sum(len(w.sent) for w in ws) == 3                 # one wave
    # cap: 3 busy now; with max_concurrent 4 only one more may start, whatever the wave
    resume_policy.set_policy(wave_size=10, max_concurrent=4)
    a = run(proactive.audit(m, **probes()))
    assert sum(len(w.sent) for w in ws) == 4
    assert any("auto-resume cap" in v for v in a.held.values())
    assert resume_policy.set_policy(wave_size=None, max_concurrent=None)["wave_size"] == resume_policy.DEFAULTS["wave_size"]


def test_unknown_policy_key_refused():
    try:
        resume_policy.set_policy(bogus=1)
    except ValueError:
        return
    raise AssertionError("accepted an unknown setting")


def test_thread_list_reads_the_workers_table_once_not_per_lookup():
    """The startup stall: thread_list did projects x 4 x workers SQL reads (73k for 91 projects / 196 workers)."""
    from aetheris import app_api
    now = time.time()
    for i in range(120):
        p = f"proj-{i % 40}"
        db.ex("INSERT INTO workers(id,project,cwd,kind,status,created,task) VALUES(?,?,?,?,?,?,?)",
              f"x{i:04x}", p, f"/tmp/{p}", "builder", "stopped", now - 1000 + i, "t")
    st = db.kv_get("project_state", {}) or {}
    st.update({f"proj-{i}": {"state": "active"} for i in range(40)})
    db.kv_set("project_state", st)
    n = [0]
    db.conn().set_trace_callback(lambda _s: n.__setitem__(0, n[0] + 1))
    try:
        out = app_api.thread_list()
    finally:
        db.conn().set_trace_callback(None)
    assert len([t for t in out if t["id"].startswith("project:proj-")]) == 40
    assert n[0] < 40 * 12, n[0]                              # a handful per project, not per worker
    assert app_api._SNAP is None
    assert app_api.title("proj-3") == threads.title("proj-3")


def test_alias_cache_drops_on_write():
    db.kv_set("project_aliases", {"old-thing": "new-thing"})
    assert threads.canonical("old-thing") == "new-thing"
    db.kv_set("project_aliases", {})
    assert threads.canonical("old-thing") == "old-thing"


def test_brain_tool_commands():
    from aetheris import brain
    name, inp = brain._g_workers({"action": "focus", "text": "a, b"})
    assert name == "focus"
    assert "only a, b" in resume_policy.command("focus", inp["text"])
    assert "off" in resume_policy.command("focus", "off") and resume_policy.focus() is None
    assert "at most 3 live" in resume_policy.command("resume_policy", "max_concurrent=3 wave_size=1")
    assert resume_policy.settings()["wave_size"] == 1
    assert resume_policy.command("resume_policy", "bogus=1").startswith("ERROR")
    assert "at most 6 live" in resume_policy.command("resume_policy", "max_concurrent=default")


def test_sdk_agents_without_a_session_flag_count_as_live():
    """live 12-26: no running Agent SDK session had --resume/--session-id on its claude command line, so after a
    restart every agent we weren't re-attached to yet was listed 'suspended' (the 5 running -> all suspended flip)."""
    from aetheris import bgprobe
    db.ex("INSERT INTO workers(id,project,cwd,kind,status,created,session_id) VALUES(?,?,?,?,?,?,?)",
          "wab12", "live-one", "/tmp/x", "builder", "running", time.time(), "11111111-2222-3333-4444-555555555555")
    procs = ("/home/u/.local/bin/claude --output-format stream-json --verbose\n"
             "AETHERIS_WORKER_ID=wab12\n"
             "/home/u/.local/bin/claude --resume 99999999-2222-3333-4444-555555555555 -p\n")
    assert proactive.sessions_in(procs) == {"11111111-2222-3333-4444-555555555555",
                                            "99999999-2222-3333-4444-555555555555"}
    ps = ("  10     1 /venv/bin/python -m aetheris.agent_runner serve wab12 1798277386660\n"
          "  11    10 /home/u/.local/bin/claude --output-format stream-json --verbose\n"
          "  20     1 /home/u/.local/bin/claude --output-format stream-json\n")   # no runner: not ours
    found = bgprobe.parse_ps(ps)
    assert found == {"wid:wab12": []}
    assert bgprobe.by_session(found, []) == {"11111111-2222-3333-4444-555555555555": []}


def test_restart_keeps_detached_records_running_and_not_interrupted():
    """A brain restart: a detached agent (runner position known) keeps its running record and is not queued for a
    'restarted mid-turn' resume; a non-detached one is suspended and remembered as interrupted (as before)."""
    from aetheris import workers
    now = time.time()
    for wid, st in (("wdet1", "running"), ("wdet2", "idle"), ("wold1", "running")):
        db.ex("INSERT INTO workers(id,project,cwd,kind,status,created,session_id) VALUES(?,?,?,?,?,?,?)",
              wid, "p-" + wid, "/tmp/x", "builder", st, now, "sid-" + wid)
    db.kv_set(workers.KV_RUNNER_POS, {"wdet1": ["1", 10], "wdet2": ["1", 20]})
    db.kv_set("interrupted_workers", {})
    m = Manager()
    m.load()
    status = {r["id"]: r["status"] for r in db.q("SELECT id, status FROM workers")}
    assert status == {"wdet1": "running", "wdet2": "idle", "wold1": "suspended"}
    assert set(db.kv_get("interrupted_workers")) == {"wold1"}
    db.kv_set("interrupted_workers", {"wdet1": now})
    workers._not_interrupted("wdet1")                       # what a successful re-attach does
    assert db.kv_get("interrupted_workers") == {}
