"""Offline tests: one canonical worker per repo. Starting work in a repo resumes its existing worker instead of
spawning a duplicate, a busy repo refuses a second agent with an error naming the existing one, the assistant's
own repo queues the task for the builder already on it (never retires it mid-task), superseded records are retired
automatically, and the brain's workers view only shows running / idle / suspended-to-resume.

Root cause (live): every restart/resume/start created a NEW worker record (busy_in only saw in-memory workers with a
turn in flight, so orphaned sessions and suspended workers didn't count), and open_worker retired whatever builder
was in the repo, including one mid-task, to make room for the new one."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
from test_proactive import add, reset  # noqa: E402

from aetheris import bot as bot_mod, config, db  # noqa: E402
from aetheris.workers import Manager  # noqa: E402


def run(c):
    return asyncio.run(c)


def five_dupes(m):
    old = [add(m, "proj", status=s, turns=0) for s in ("suspended", "new", "idle")]
    real = add(m, "proj", status="suspended", turns=7)        # the one with real work
    newest_empty = add(m, "proj", status="new", turns=0)
    return old, real, newest_empty


def test_canonical_is_the_worker_with_real_work():
    reset()
    m = Manager()
    _, real, _ = five_dupes(m)
    assert m.canonical("/tmp/proj").id == real.id


def test_duplicates_retired_idempotently_but_never_an_active_orphan():
    reset()
    m = Manager()
    old, real, newest = five_dupes(m)
    assert run(m.retire_duplicates(None)) == []                # host unchecked: an orphan might be mid-task
    live = {old[0].session_id}                                 # this one is still running on the worker host
    out = run(m.retire_duplicates(live, "test"))
    assert {o for o, _ in out} == {old[1].id, old[2].id, newest.id} and all(k == real.id for _, k in out)
    assert run(m.retire_duplicates(live, "test")) == []        # idempotent
    open_ids = {r["id"] for r in db.q("SELECT id FROM workers WHERE status NOT IN ('stopped','gone')")}
    assert open_ids == {real.id, old[0].id}


def test_spawn_guard_names_the_existing_worker():
    reset()
    m = Manager()
    w = add(m, "proj", status="running", busy=True)
    err = m.spawn_guard("/tmp/proj")
    assert err.startswith("ERROR") and w.id in err and "nothing was started" in err
    assert m.spawn_guard("/tmp/other") is None
    orphan = add(m, "proj2", status="running")                 # no turn here, but its session runs on the host
    assert m.spawn_guard("/tmp/proj2", sessions={orphan.session_id})
    assert m.spawn_guard("/tmp/proj2", sessions=set()) is None


def test_view_has_no_unknown_and_hides_duplicates():
    reset()
    m = Manager()
    five_dupes(m)
    add(m, "other", status="running", busy=True)
    for sessions in (None, set()):
        v = m.view(sessions)
        assert not any("unknown" in ln for ln in v), v
        assert sum("proj " in ln or "proj (" in ln for ln in v) == 1, v   # only the canonical one
        assert "superseded duplicate" in v[-1]
        assert any("running" in ln and "other" in ln for ln in v)


def make_bot(m):
    b = bot_mod.AetherisBot.__new__(bot_mod.AetherisBot)

    async def worker_thread(w, recreate=True):
        return None

    async def nothing(*a, **k):
        return False
    b.worker_thread, b.ensure_owner_in_thread = worker_thread, nothing
    return b


def with_manager(m, coro_fn):
    orig_m = bot_mod.manager

    async def verify(w, t):
        return True, "turn in flight"
    m.verify_started = verify
    orig_sh = bot_mod.host.sh

    async def sh(cmd, timeout=60):
        return 0, ""
    bot_mod.manager, bot_mod.host.sh = m, sh
    try:
        return run(coro_fn())
    finally:
        bot_mod.manager, bot_mod.host.sh = orig_m, orig_sh


def test_start_resumes_the_canonical_worker_instead_of_spawning():
    reset()
    m = Manager()
    _, real, _ = five_dupes(m)
    n = db.one("SELECT COUNT(*) c FROM workers")["c"]
    b = make_bot(m)
    out = with_manager(m, lambda: b.open_worker("builder", "proj", "/tmp/proj", "new task", None))
    assert out.startswith(f"resumed existing builder {real.id}"), out
    assert real.sent == ["new task"]
    assert db.one("SELECT COUNT(*) c FROM workers")["c"] == n     # no new record


def test_start_in_busy_repo_is_refused_never_superseded():
    reset()
    m = Manager()
    w = add(m, "proj", status="running", busy=True)
    out = with_manager(m, lambda: make_bot(m).open_worker("builder", "proj", "/tmp/proj", "x", None))
    assert out.startswith("ERROR") and w.id in out
    assert db.one("SELECT status FROM workers WHERE id=?", w.id)["status"] == "running"


def test_self_evolve_queues_for_the_running_builder_instead_of_retiring_it():
    reset()
    m = Manager()
    me = config.NAME.lower()
    w = add(m, me, status="running", busy=True)
    out = with_manager(m, lambda: make_bot(m).open_worker("builder", me, f"/tmp/{me}", "capability X", None))
    assert out.startswith("queued") and w.id in out, out
    assert db.one("SELECT status FROM workers WHERE id=?", w.id)["status"] == "running"
    assert m.take_queued(w.id) == ["capability X"]


def test_on_the_standby_a_start_whose_repo_is_not_there_waits_for_the_failback():
    """A builder was started on the standby in an empty directory (its repo is primary-only): such starts now
    queue and run on the primary right after the failback."""
    from aetheris import failover, governor
    reset()
    m = Manager()
    db.kv_set(governor.KV_QUEUE, [])
    orig = (failover.on_standby, failover.present_on_standby)
    failover.on_standby = lambda: True

    async def present(paths):
        return set()
    failover.present_on_standby = present
    try:
        out = with_manager(m, lambda: make_bot(m).open_worker("builder", "bigrepo", "/tmp/bigrepo", "task", None))
        assert out.startswith("queued (not started)") and "not on the standby" in out
        q = governor.queue()
        assert len(q) == 1 and q[0]["after_failback"] and q[0]["cwd"] == "/tmp/bigrepo"
        assert governor.due() == []                       # still on the standby: waits
        failover.on_standby = lambda: False
        assert [x["project"] for x in governor.due()] == ["bigrepo"]   # back on the primary: runs
    finally:
        failover.on_standby, failover.present_on_standby = orig
        db.kv_set(governor.KV_QUEUE, [])
