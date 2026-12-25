"""Per-agent host placement and move-agent (aetheris.placement).

Unit tests drive host selection and the tree plan with fakes; the move tests run the real shell plumbing (inspect,
tar relay, git, checksums, undo) between two "hosts" that are directories on this machine with their own homes."""
import asyncio
import copy
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, placement  # noqa: E402

SID = "0f1e2d3c-4b5a-4968-8776-655443322110"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture(autouse=True)
def _cfg():
    saved = copy.deepcopy(config.C.get("workers", {})), copy.deepcopy(config.C.get("mirror", {}))
    saved_env = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    os.environ.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    db.kv_set(placement.KV, {})
    placement._LOAD.clear()
    placement._MOVING.clear()
    yield
    config.C["workers"], config.C["mirror"] = saved
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    db.kv_set(placement.KV, {})


def set_hosts(hosts: dict, **pl):
    config.C.setdefault("workers", {})["hosts"] = hosts
    config.C["workers"]["placement"] = pl


class W:
    """A worker as placement sees it."""

    def __init__(self, wid="wa001", cwd="/srv/x", busy=False, alive=False, status="idle"):
        self.id, self.cwd, self.busy, self.project = wid, cwd, busy, "proj"
        self.session_id, self.started_once, self._status = SID, True, status
        self._alive = alive

    @property
    def status(self):
        return self._status

    def proc_alive(self):
        return self._alive


class M:
    def __init__(self, *ws):
        self.workers = {w.id: w for w in ws}

    def in_repo(self, cwd):
        return [w for w in self.workers.values() if w.cwd == cwd]


# ---- hosts and the record

def test_hosts_config_and_resolve():
    set_hosts({"gpu": {"target": "u@gpu", "remote_dir": "/users/u/aetheris", "label": "GPU box", "max_agents": 3},
               "lab": {"target": "u@lab", "home": "/users/lab/", "auto": False},
               "Bad Id": {"target": "x"}, "nohome": {"target": "y", "remote_dir": "~/aetheris"}})
    hs = placement.hosts()
    assert list(hs) == [placement.default_id(), "gpu", "lab"]
    g = hs["gpu"]
    assert (g.target, g.home, g.remote_dir, g.max_agents, g.auto) == ("u@gpu", "/users/u", "/users/u/aetheris", 3, True)
    lab = hs["lab"]
    assert (lab.home, lab.remote_dir, lab.max_agents, lab.auto) == ("/users/lab", "/users/lab/aetheris", 8, False)
    assert placement.resolve("gpu box").id == "gpu" and placement.resolve("LAB").id == "lab"
    assert placement.resolve(None).default and placement.resolve("nope") is None


def test_record_assign_and_fallback():
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u"}})
    w = W()
    assert placement.on_default(w) and placement.target_of(w) == (config.WORKER_HOST or "",
                                                                  placement.default_host().remote_dir)
    placement.assign(w.id, "gpu")
    assert placement.host_id(w) == "gpu" and placement.target_of(w) == ("u@gpu", "/users/u/aetheris")
    set_hosts({})                                   # the host was removed from the config: the default host
    assert placement.host_of(w).default
    placement.assign(w.id, placement.default_id())  # default = no entry
    assert w.id not in (db.kv_get(placement.KV, {}) or {})


def test_paths():
    assert placement.map_path("/users/a/Projects/x", "/users/a", "/users/b") == "/users/b/Projects/x"
    assert placement.map_path("/srv/x", "/users/a", "/users/b") == "/srv/x"
    assert placement.map_path("/users/ab/x", "/users/a", "/users/b") == "/users/ab/x"
    assert placement.encode_project("/users/a/Pro.jects/x_y") == "-users-a-Pro-jects-x-y"
    a = placement.Host("a", "", "/h/a/ae", "/h/a", "a", 4)
    b = placement.Host("b", "", "/h/b/ae", "/h/b", "b", 4)
    c = placement.Host("c", "", "/h/a/ae", "/h/a", "c", 4)
    assert placement.session_dir_on(c, a, "-weird-name", "/h/a/x") == "/h/a/.claude/projects/-weird-name"
    assert placement.session_dir_on(b, a, "-h-a-x", "/h/b/x") == "/h/b/.claude/projects/-h-b-x"


def test_mirror_standby_is_not_a_placement_host():
    config.C["workers"]["standby"] = {**config.C["workers"].get("standby", {}), "host": "u@standby"}
    set_hosts({"sb": {"target": "u@standby", "home": "/users/u"}, "ok": {"target": "u@ok", "home": "/users/u"}})
    assert "standby" in placement.mirror_conflict(placement.resolve("sb"))
    assert placement.mirror_conflict(placement.resolve("ok")) is None


# ---- the tree plan

CLEAN = {"exists": 1, "nonempty": 1, "git": 1, "top": 1, "head": "a" * 40, "branch": "main", "dirty": 0,
         "unpushed": 0, "stashes": 0, "remote_url": "git@x:y.git"}
NONE = {"exists": 0}


def test_plan_tree():
    P, R = placement.plan_tree, placement.Refused
    assert P(CLEAN, NONE, False) == "git"
    assert P(CLEAN, dict(CLEAN), False) == "none"
    assert P(CLEAN, {**CLEAN, "head": "b" * 40}, False) == "git"
    for bad in ({"dirty": 2}, {"unpushed": 1}, {"stashes": 1}):
        with pytest.raises(R, match="sync_tree"):
            P({**CLEAN, **bad}, NONE, False)
        assert P({**CLEAN, **bad}, NONE, True) == "sync"
    with pytest.raises(R, match="target already holds"):
        P(CLEAN, {**CLEAN, "dirty": 1}, False)
    with pytest.raises(R, match="target already holds"):
        P(CLEAN, {"exists": 1, "nonempty": 1, "git": 0}, False)
    assert P(CLEAN, {"exists": 1, "nonempty": 0, "git": 0}, False) == "git"
    with pytest.raises(R, match="isn't a git repo"):
        P({"exists": 1, "nonempty": 1, "git": 0}, NONE, False)
    with pytest.raises(R, match="no remote"):
        P({**CLEAN, "remote_url": ""}, NONE, False)
    with pytest.raises(R, match="inside a bigger"):
        P({**CLEAN, "top": 0}, NONE, True)
    with pytest.raises(R, match="doesn't exist"):
        P(NONE, NONE, True)


# ---- choosing a host

def fake_run(present: dict, loads: dict, down=()):
    """present: target -> set of present paths; loads: target -> (load1, cpus, mem%)."""
    calls = []

    async def run(target, cmd, timeout=60):
        calls.append((target, cmd))
        if target in down:
            return 255, "ssh: connect failed"
        if cmd == placement.LOAD_CMD:
            l1, cpus, mem = loads.get(target, (0.1, 8, 10))
            return 0, f"{l1} 0 0 1/1 1\n{cpus}\n{mem}\n"
        for p in present.get(target, ()):
            if placement.present_cmd(p) == cmd:
                return 0, "present\n"
        return 0, "missing\n"
    run.calls = calls
    return run


def test_choose_pinned_never_probes():
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u"}}, mode="pinned")
    run = fake_run({}, {})
    h, cwd = asyncio.run(placement.choose(M(), "/srv/x", None, run))
    assert h.default and cwd == "/srv/x" and run.calls == []


def test_choose_explicit_and_errors():
    home = config.work_home()
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u"}, "lab": {"target": "u@lab", "home": "/users/u"}})
    cwd = home + "/Projects/new"
    h, c = asyncio.run(placement.choose(M(), cwd, "gpu", fake_run({}, {})))
    assert h.id == "gpu" and c == "/users/u/Projects/new"
    with pytest.raises(placement.PlacementError, match="no worker host"):
        asyncio.run(placement.choose(M(), cwd, "nope", fake_run({}, {})))
    # the repo lives on lab: an explicit gpu start would open an empty directory
    with pytest.raises(placement.PlacementError, match="this repo is on lab"):
        asyncio.run(placement.choose(M(), cwd, "gpu", fake_run({"u@lab": {"/users/u/Projects/new"}}, {})))
    with pytest.raises(placement.PlacementError, match="isn't answering"):
        asyncio.run(placement.choose(M(), cwd, "gpu", fake_run({}, {}, down=("u@gpu",))))


def test_choose_open_agent_pins_the_repo():
    set_hosts({"gpu": {"target": "u@gpu", "home": config.work_home()}}, mode="auto")
    other = W("wb002", cwd="/srv/repo")
    placement.assign(other.id, "gpu")
    h, _ = asyncio.run(placement.choose(M(other), "/srv/repo", None, fake_run({}, {})))
    assert h.id == "gpu"
    with pytest.raises(placement.PlacementError, match="already works in this repo"):
        asyncio.run(placement.choose(M(other), "/srv/repo", placement.default_id(), fake_run({}, {})))
    other._status = "stopped"                      # a stopped one doesn't pin it
    h, _ = asyncio.run(placement.choose(M(other), "/srv/repo", placement.default_id(),
                                        fake_run({}, {})))
    assert h.default


def test_choose_auto_least_loaded_and_presence():
    tgt = config.WORKER_HOST or ""
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u", "max_agents": 4},
               "lab": {"target": "u@lab", "home": "/users/u", "max_agents": 4},
               "manual": {"target": "u@man", "home": "/users/u", "auto": False}}, mode="auto")
    loads = {tgt: (7.0, 8, 50), "u@gpu": (0.5, 8, 20), "u@lab": (2.0, 8, 30), "u@man": (0.0, 64, 1)}
    h, _ = asyncio.run(placement.choose(M(), "/srv/new", None, fake_run({}, loads)))
    assert h.id == "gpu"                         # new repo: the most headroom; never the manual-only host
    placement._LOAD.clear()
    busy = [W(f"wg{i}", cwd=f"/srv/g{i}", alive=True) for i in range(4)]
    for w in busy:
        placement.assign(w.id, "gpu")
    h, _ = asyncio.run(placement.choose(M(*busy), "/srv/new", None, fake_run({}, loads)))
    assert h.id == "lab"                         # gpu is full (4/4 agents)
    placement._LOAD.clear()
    h, _ = asyncio.run(placement.choose(M(), "/srv/old", None, fake_run({tgt: {"/srv/old"}}, loads)))
    assert h.default                             # an existing repo stays where it is, even on the busiest host
    placement._LOAD.clear()
    h, _ = asyncio.run(placement.choose(M(), "/srv/new", None, fake_run({}, loads, down=("u@gpu",))))
    assert h.id == "lab"                         # an unreachable host is no candidate


def test_capacity_reason_on_extra_host():
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u", "max_agents": 1}})
    a, b = W("wc001", alive=True), W("wc002")
    for w in (a, b):
        placement.assign(w.id, "gpu")
    assert "cap 1" in asyncio.run(placement.capacity_reason(M(a, b), b, fake_run({}, {})))
    assert asyncio.run(placement.capacity_reason(M(a, b), a, fake_run({}, {"u@gpu": (0.1, 8, 10)}))) is None
    placement._LOAD.clear()
    assert "memory" in asyncio.run(placement.capacity_reason(M(b), b, fake_run({}, {"u@gpu": (0.1, 8, 99)})))
    assert asyncio.run(placement.capacity_reason(M(), W("wc003"), fake_run({}, {}))) is None   # default host
    assert any("1/1 live" in x for x in placement.describe(M(a, b)))


# ---- moving: real shells between two local "hosts"

def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True)


class Rig:
    def __init__(self, tmp: Path, extra_cfg: dict | None = None):
        self.a, self.b = tmp / "ha", tmp / "hb"
        for h in (self.a, self.b):
            (h / "aetheris/.venv/bin").mkdir(parents=True)
            (h / ".local/bin").mkdir(parents=True)
            for x in (h / "aetheris/.venv/bin/python", h / ".local/bin/claude"):
                x.write_text("#!/bin/sh\n")
                x.chmod(0o755)
        set_hosts({"ha": {"target": "", "home": str(self.a), "label": "host A"},
                   "hb": {"target": "", "home": str(self.b), "label": "host B", **(extra_cfg or {})}},
                  tree_exclude=["node_modules"])
        self.origin = tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=GIT_ENV)
        self.src = self.a / "Projects/app"
        self.src.mkdir(parents=True)
        git(self.src, "init", "-q", "-b", "main")
        (self.src / "app.py").write_text("print(1)\n")
        git(self.src, "add", ".")
        git(self.src, "commit", "-q", "-m", "one")
        git(self.src, "remote", "add", "origin", str(self.origin))
        git(self.src, "push", "-q", "-u", "origin", "main")
        self.sdir = self.a / ".claude/projects" / placement.encode_project(str(self.src))
        (self.sdir / SID / "subagents").mkdir(parents=True)
        (self.sdir / f"{SID}.jsonl").write_text('{"type":"user"}\n{"type":"assistant"}\n')
        (self.sdir / SID / "subagents/agent-1.jsonl").write_text("{}\n")
        self.dst = self.b / "Projects/app"
        self.ddir = self.b / ".claude/projects" / placement.encode_project(str(self.dst))
        self.w = W("wm001", cwd=str(self.src), busy=True, alive=True)
        placement.assign(self.w.id, "ha")
        self.log = []
        self.resume_ok = True

    def deps(self, **kw):
        async def stop(w):
            self.log.append("stop")
            w.busy, w._alive = False, False

        async def resume(w, prompt):
            assert placement.moving(w.id) is None     # the real resume (ensure_running) refuses a moving agent
            self.log.append(("resume", placement.host_id(w), prompt))

        async def verify(w):
            return (True, "process alive") if self.resume_ok else (False, "process exited (rc=1)")
        base = dict(stop=stop, resume=resume, verify=verify, archived=lambda w: False, held=lambda: False,
                    owner_stopped=lambda w: False, siblings=lambda w: [],
                    audit=lambda a, d: self.log.append(("audit", a, d)))
        base.update(kw)
        return placement.Deps(**base)

    def move(self, **kw):
        deps = kw.pop("deps", None) or self.deps()
        return asyncio.run(placement.move_agent(self.w, "hb", deps=deps, **kw))


def test_move_clean_repo_by_git(tmp_path):
    r = Rig(tmp_path)
    res = r.move()
    assert res.ok, res.text
    assert res.mode == "git" and not res.rolled_back
    assert placement.host_id(r.w) == "hb" and r.w.cwd == str(r.dst)      # the record follows (cwd under B's home)
    assert (r.dst / "app.py").read_text() == "print(1)\n"
    out = subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=r.dst, capture_output=True, text=True)
    assert out.stdout.strip() == "origin/main"
    assert (r.ddir / f"{SID}.jsonl").read_text().count("\n") == 2
    assert (r.ddir / SID / "subagents/agent-1.jsonl").exists()
    assert not (r.sdir / f"{SID}.jsonl").exists()                         # archived on the source
    assert list((r.a / ".cache/aetheris-moved").glob(f"{SID}-*/{SID}.jsonl"))
    assert (r.src / "app.py").exists()                                     # the source tree is left alone
    kinds = [x if isinstance(x, str) else x[0] for x in r.log]
    assert kinds.index("stop") < kinds.index("resume")
    resume = next(x for x in r.log if x[0] == "resume")
    assert resume[1] == "hb" and "moved from host A to host B" in resume[2] and "was cut by the move" in resume[2]
    assert any(x[0] == "audit" and x[1] == "agent_move" for x in r.log if isinstance(x, tuple))


def test_move_refuses_uncommitted_work_without_touching_anything(tmp_path):
    r = Rig(tmp_path)
    (r.src / "app.py").write_text("print(2)\n")
    res = r.move()
    assert not res.ok and res.refused and "uncommitted" in res.text and "sync_tree" in res.text
    assert "stop" not in r.log and placement.host_id(r.w) == "ha"
    assert not r.dst.exists() and not r.ddir.exists()


def test_move_unpushed_commit_refused(tmp_path):
    r = Rig(tmp_path)
    (r.src / "b.py").write_text("x\n")
    git(r.src, "add", ".")
    git(r.src, "commit", "-q", "-m", "local only")
    res = r.move()
    assert res.refused and "unpushed" in res.text


def test_move_sync_tree_carries_uncommitted_work_and_backs_up_target(tmp_path):
    r = Rig(tmp_path)
    (r.src / "app.py").write_text("print(2)\n")                 # modified
    (r.src / "new.txt").write_text("untracked\n")              # untracked
    (r.src / "node_modules/pkg").mkdir(parents=True)           # excluded (and not part of the fingerprint)
    (r.src / ".gitignore").write_text("node_modules/\n")
    (r.src / "node_modules/pkg/i.js").write_text("x")
    git(r.src, "stash", "list")
    r.dst.mkdir(parents=True)
    (r.dst / "theirs.txt").write_text("target's own file\n")   # must survive in a backup
    res = r.move(sync_tree=True)
    assert res.ok, res.text
    assert res.mode == "sync"
    assert (r.dst / "app.py").read_text() == "print(2)\n" and (r.dst / "new.txt").exists()
    assert not (r.dst / "node_modules").exists()
    st = subprocess.run(["git", "status", "--porcelain"], cwd=r.dst, capture_output=True, text=True).stdout
    assert " M app.py" in st and "?? new.txt" in st
    backups = list(r.b.glob("Projects/app.aetheris-move-*"))
    assert len(backups) == 1 and (backups[0] / "theirs.txt").read_text() == "target's own file\n"
    assert any("app.aetheris-move-" in b for b in res.backups)


def test_move_rolls_back_when_resume_fails(tmp_path):
    r = Rig(tmp_path)
    (r.src / "app.py").write_text("print(3)\n")
    r.ddir.mkdir(parents=True)
    (r.ddir / f"{SID}.jsonl").write_text("older copy from the mirror\n")   # backed up, then put back
    r.resume_ok = False
    res = r.move(sync_tree=True)
    assert not res.ok and res.rolled_back and "didn't start on host B" in res.text
    assert placement.host_id(r.w) == "ha" and r.w.cwd == str(r.src)
    assert not r.dst.exists()                                               # the copied tree is gone
    assert (r.ddir / f"{SID}.jsonl").read_text() == "older copy from the mirror\n"
    assert not (r.ddir / SID).exists()
    assert (r.sdir / f"{SID}.jsonl").exists()                               # the source session untouched
    resumes = [x for x in r.log if isinstance(x, tuple) and x[0] == "resume"]
    assert [x[1] for x in resumes] == ["hb", "ha"] and "failed and was undone" in resumes[1][2]
    assert r.log.count("stop") == 2                                         # source, then the failed target start


def test_move_new_work_after_the_stop_is_caught(tmp_path):
    r = Rig(tmp_path)
    d = r.deps()
    inner = d.stop

    async def stop_late_edit(w):
        await inner(w)
        (r.src / "late.txt").write_text("written in the last second of the turn\n")
    d.stop = stop_late_edit
    res = r.move(deps=d)
    assert not res.ok and res.refused and res.rolled_back and "uncommitted" in res.text
    assert placement.host_id(r.w) == "ha" and not r.dst.exists()
    resumes = [x for x in r.log if isinstance(x, tuple) and x[0] == "resume"]
    assert [x[1] for x in resumes] == ["ha"]                                # it was working: it goes on there


def test_move_owner_stopped_is_moved_not_started(tmp_path):
    r = Rig(tmp_path)
    res = r.move(deps=r.deps(owner_stopped=lambda w: True))
    assert res.ok and "resumes there on its next message" in res.text
    assert not [x for x in r.log if isinstance(x, tuple) and x[0] == "resume"]
    assert placement.host_id(r.w) == "hb"


def test_move_preflight_refusals(tmp_path):
    r = Rig(tmp_path)
    assert "already runs on" in asyncio.run(placement.move_agent(r.w, "ha", deps=r.deps())).text
    assert "no worker host" in asyncio.run(placement.move_agent(r.w, "zz", deps=r.deps())).text
    assert "other agents" in r.move(deps=r.deps(siblings=lambda w: [W("wz999")])).text
    assert "archived" in r.move(deps=r.deps(archived=lambda w: True)).text
    assert "hold" in r.move(deps=r.deps(held=lambda: True)).text
    (r.b / "aetheris/.venv/bin/python").unlink()
    assert "no Aetheris checkout" in r.move().text
    assert "stop" not in r.log and placement.host_id(r.w) == "ha"


def test_move_session_missing_refused(tmp_path):
    r = Rig(tmp_path)
    (r.sdir / f"{SID}.jsonl").unlink()
    res = r.move()
    assert res.refused and "session" in res.text


def test_move_aborts_when_the_session_survives_the_stop(tmp_path):
    r = Rig(tmp_path)
    d = r.deps()

    async def run(target, cmd, timeout=60):
        if cmd == placement.count_cmd(SID):
            return 0, "held=1\n"
        if "aetheris-reap" in cmd:
            return 0, ""
        return await placement.sh(target, cmd, timeout)
    d.sh = run
    res = r.move(deps=d)
    assert not res.ok and res.rolled_back and "still runs on host A" in res.text
    assert placement.host_id(r.w) == "ha" and not r.dst.exists()


def test_move_to_existing_clean_clone_checks_out_same_commit(tmp_path):
    r = Rig(tmp_path)
    subprocess.run(["git", "clone", "-q", str(r.origin), str(r.dst)], check=True, env=GIT_ENV)
    (r.src / "two.py").write_text("2\n")
    git(r.src, "add", ".")
    git(r.src, "commit", "-q", "-m", "two")
    git(r.src, "push", "-q")
    res = r.move()
    assert res.ok and res.mode == "git", res.text
    head = lambda p: subprocess.run(["git", "rev-parse", "HEAD"], cwd=p, capture_output=True, text=True).stdout
    assert head(r.dst) == head(r.src)


def test_set_record_resets_runner_position():
    from aetheris.workers import KV_RUNNER_POS
    set_hosts({"gpu": {"target": "u@gpu", "home": "/users/u"}})
    w = W("wr001", cwd="/srv/a")
    db.kv_set(KV_RUNNER_POS, {"wr001": ["gen1", 999], "other": ["g", 1]})
    placement.set_record(w, "gpu", "/users/u/a")
    assert placement.host_id(w) == "gpu" and w.cwd == "/users/u/a"
    assert db.kv_get(KV_RUNNER_POS) == {"other": ["g", 1]} and (w._rt_gen, w._rt_offset) == ("", 0)


def test_default_stop_keeps_an_owner_stop_and_lifts_its_own(monkeypatch):
    from aetheris import control, workers
    killed = []

    async def kill_agent(w, by="owner", wait=8):
        killed.append((w.id, by))
        workers.mark_owner_stopped(w.id, by)      # what the real hard kill does
        w.set_status("stopped")

    monkeypatch.setattr(control, "kill_agent", kill_agent)

    class SW(W):
        def set_status(self, s):
            self._status = s
    a, b = SW("wd001"), SW("wd002")
    workers.mark_owner_stopped(b.id, "owner")
    asyncio.run(placement._stop(a))
    asyncio.run(placement._stop(b))
    assert killed == [("wd001", "move"), ("wd002", "move")]
    assert a.status == "suspended" and a.id not in workers.owner_stopped()
    assert b.status == "stopped" and b.id in workers.owner_stopped()
    workers.clear_owner_stopped(b.id)


def test_fill_keeps_injected_and_defaults_the_rest():
    async def stop(w):
        return None
    d = placement._fill(placement.Deps(stop=stop), "owner")
    assert d.stop is stop and d.resume is placement._resume and d.set_record is placement.set_record
