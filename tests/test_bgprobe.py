"""Background work between turns: parse the worker host's ps, worker_state 'background', no idle-suspend."""
import asyncio
import time
import types

from tests import _setup  # noqa: F401
from aetheris import app_stream, bgprobe

SID = "5c3974d1-7c54-4c85-a29f-13382c3e58f2"
PS = f"""\
  100     1 /usr/bin/claude -p --output-format stream-json --resume {SID} --mcp-config /tmp/x.json
  101   100 /home/me/aetheris/.venv/bin/python -m aetheris.worker_mcp
  102   100 /bin/bash -c source /home/me/.claude/shell-snapshots/snapshot-bash-1-a.sh 2>/dev/null || true && eval 'gh run watch 1'
  103   102 /usr/bin/gh run watch 49169187919 --exit-status
  104   100 /bin/bash -c source /home/me/.claude/shell-snapshots/snapshot-bash-1-a.sh 2>/dev/null || true && eval 'cargo test'
  105   104 cargo test -q -p my-crate
  106   100 /bin/bash -c source /home/me/.claude/shell-snapshots/snapshot-bash-1-a.sh && while :; do sleep 30; done
  200     1 claude --session-id 11111111-2222-3333-4444-555555555555
  300     1 /usr/bin/vim notes
"""


def test_parse_ps_finds_background_shells_per_session():
    got = bgprobe.parse_ps(PS)
    assert got[SID] == ["gh run", "cargo test", "shell"]
    assert got["11111111-2222-3333-4444-555555555555"] == []
    assert len(got) == 2


def test_short_names():
    assert bgprobe.short_name("sleep 30") == "sleep"
    assert bgprobe.short_name("timeout 600 ./gradlew assembleRelease") == "gradlew assembleRelease"
    assert bgprobe.short_name("python3 /tmp/poll.py --x") == "python3 poll.py"
    assert bgprobe.short_name("") == "shell"


class W:
    def __init__(self, alive=True, busy=False, la=0.0, sid=SID):
        self.id, self.project, self.session_id = "w1", "p", sid
        self.busy, self._alive, self.last_activity = busy, alive, la
        self.bg_waiting, self.status, self.steps, self.turns = [], "idle", 0, 0
        self.announced = 0

    def proc_alive(self):
        return self._alive

    def activity(self):
        return "3 steps this turn"

    def _app_state(self):
        self.announced += 1


def test_worker_state_background_vs_idle():
    w = W(la=time.time() - 3600)
    assert app_stream.worker_state(w) == "idle"
    w.bg_waiting = ["gh run", "gh run"]
    assert app_stream.worker_state(w) == "background"          # quiet, genuinely waiting on a background job
    assert app_stream.state_activity(w, "background") == "Waiting on gh run"
    assert app_stream.background_obj(w) == {"jobs": 2, "waiting_on": ["gh run"]}
    w.bg_waiting = []
    w.last_activity = time.time() - 30
    assert app_stream.worker_state(w) == "running"             # output in the last minute: working
    w.last_activity = time.time() - 90
    assert app_stream.worker_state(w) == "idle"                # quiet for over a minute, nothing in flight
    w.busy = True
    assert app_stream.worker_state(w) == "running"
    assert app_stream.worker_state(W(alive=False)) in ("suspended", "exited", "new", "stopped")


def test_a_reattached_worker_typing_after_a_restart_shows_running_not_suspended():
    """After a restart a worker still running on the host has no process of ours and a DB status of
    'suspended'; the app showed SUSPENDED while it was visibly typing."""
    w = W(alive=False, la=time.time() - 5)
    w.status = "suspended"
    w.relaying = lambda: True
    assert app_stream.worker_state(w) == "running"
    w.last_activity = time.time() - 600                       # its session still runs on the host: mid-turn
    assert app_stream.worker_state(w) == "running"
    w.relaying = lambda: False
    assert app_stream.worker_state(w) == "suspended"          # no process anywhere


def test_apply_and_probe_announce_changes(monkeypatch):
    w = W(la=0)
    mgr = types.SimpleNamespace(workers={"w1": w})

    async def fake_ps():
        return PS
    monkeypatch.setattr(bgprobe, "run_ps", fake_ps)
    asyncio.run(bgprobe.probe_once(mgr))
    assert w.bg_waiting == ["gh run", "cargo test", "shell"] and w.announced == 1
    asyncio.run(bgprobe.probe_once(mgr))
    assert w.announced == 1          # unchanged: no event
    w.busy = True                    # a turn runs: background list cleared without a ps
    asyncio.run(bgprobe.probe_once(mgr))
    assert w.bg_waiting == [] and w.announced == 2


def test_idle_suspend_spares_background_work():
    from aetheris.workers import Manager
    m = Manager()
    w = W(la=0)
    w.proc = types.SimpleNamespace(returncode=None)
    w.bg_waiting = ["gh run"]
    hit = []

    async def suspend():
        hit.append(1)
    w.suspend = suspend
    m.workers = {"w1": w}
    asyncio.run(m.suspend_idle(60))
    assert hit == []
    w.bg_waiting = []
    asyncio.run(m.suspend_idle(60))
    assert hit == [1]


def test_orphaned_session_still_on_the_host_is_working_not_suspended():
    w = W(alive=False, la=0)
    w.status = "idle"
    bgprobe.live, bgprobe.live_at = {}, 0.0                  # nothing probed yet
    assert app_stream.worker_state(w) == "suspended"
    bgprobe.apply([w], {SID: []})
    assert app_stream.worker_state(w) == "running"          # its session runs on: a turn it was cut off in
    bgprobe.apply([w], {SID: ["gh run"]})
    assert app_stream.worker_state(w) == "background"
    bgprobe.apply([w], {})
    assert app_stream.worker_state(w) == "suspended"
    bgprobe.live_at = 0                                       # a stale probe proves nothing
    bgprobe.apply([w], {SID: []})
    bgprobe.live_at = time.time() - 3600
    assert app_stream.worker_state(w) == "suspended"


def test_thread_shows_the_worker_whose_session_still_runs():
    """A project whose canonical record is a suspended planner, while its builder's session (cut off by a restart)
    still runs on the worker host: the thread shows the builder, working."""
    import time as _t
    from aetheris import app_api, db
    from aetheris.workers import manager
    db.ex("DELETE FROM workers")
    manager.workers.clear()
    now = _t.time()
    for wid, kind, sid, created in (("wplan", "planner", "11111111-aaaa-bbbb-cccc-000000000001", now - 100),
                                    ("wbld", "builder", "11111111-aaaa-bbbb-cccc-000000000002", now - 50)):
        db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "ghost-kit-app", "/tmp/ghost-kit-app", kind, sid, None, "suspended",
              created, "t", 1)
    bgprobe.live, bgprobe.live_at = {}, 0.0
    before = app_api.project_worker("ghost-kit-app")
    bgprobe.live, bgprobe.live_at = {"11111111-aaaa-bbbb-cccc-000000000002": []}, _t.time()
    w = app_api.project_worker("ghost-kit-app")
    assert w is not None and w.id == "wbld"
    assert app_stream.worker_state(w) == "running"
    assert before is None or before.id in ("wplan", "wbld")
    bgprobe.live, bgprobe.live_at = {}, 0.0
