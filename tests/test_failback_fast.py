"""Offline tests for the fast failback copy-back: mirror.pull(since, parallel) classifies every target in one round
trip to the destination, skips directories with nothing changed there since the failover (skipped_unchanged),
rsyncs the rest in parallel, and falls back to per-target checks when the classification is malformed; and
failover.failback passes `--since <failover time>` to `aetheris.mirror pull`."""
import asyncio
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, db, failover, mirror  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("one\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "first")
    return path


def backdate(root: Path, t: float) -> None:
    """Every file and directory under root gets mtime t (files the mirror copied keep the source's mtimes)."""
    for dp, dns, fns in os.walk(root):
        for n in fns:
            p = os.path.join(dp, n)
            if not os.path.islink(p):
                os.utime(p, (t, t))
        os.utime(dp, (t, t))


@pytest.fixture
def env():
    """Local mirror (mirror.dest = absolute dir): a state dir and three small repos, mirrored, then every copy on
    the destination backdated to an hour before 'now'. The failover time is 10 min ago."""
    src = Path(tempfile.mkdtemp())
    dest = Path(tempfile.mkdtemp())
    state = src / "state"
    (state / "projects").mkdir(parents=True)
    (state / "projects/s1.jsonl").write_text('{"x":1}\n')
    old = dict(config.C.get("mirror", {}))
    old_state_dir = mirror.STATE_DIR
    config.C["mirror"] = {**old, "enabled": True, "dest": str(dest), "dest_root": "", "host_id": "src",
                          "state_paths": [str(state)], "repo_roots": [str(src / "projects")], "extra_repos": [],
                          "skip_repos": [], "full_repo_max_mb": 100, "max_file_mb": 1,
                          "exclude": ["node_modules", "build"], "state_exclude": [], "pull_parallel": 4}
    mirror.STATE_DIR = src / ".mirror-state"
    repos = [make_repo(src / f"projects/r{i}") for i in range(3)]
    assert mirror.run_pass()["ok"]
    now = time.time()
    backdate(dest / src.relative_to("/"), now - 3600)
    copy = lambda p: Path(str(dest) + str(p))  # noqa: E731
    try:
        yield {"src": src, "dest": dest, "state": state, "repos": repos, "copy": copy, "since": now - 600}
    finally:
        config.C["mirror"] = old
        mirror.STATE_DIR = old_state_dir


def spy_ssh(monkeypatch):
    calls = []
    real = mirror._ssh

    def ssh(cmd, timeout=60):
        calls.append(cmd)
        return real(cmd, timeout)
    monkeypatch.setattr(mirror, "_ssh", ssh)
    return calls


def spy_rsync(monkeypatch, delay=0.0):
    """Records pull's rsync calls (target = last argv item) and the most that ran at once."""
    real = subprocess.run
    seen = {"targets": [], "running": 0, "max": 0}
    lock = threading.Lock()

    def run(argv, **kw):
        if argv and argv[0] == "rsync" and "-u" in argv:
            with lock:
                seen["targets"].append(argv[-1].rstrip("/"))
                seen["running"] += 1
                seen["max"] = max(seen["max"], seen["running"])
            try:
                time.sleep(delay)
                return real(argv, **kw)
            finally:
                with lock:
                    seen["running"] -= 1
        return real(argv, **kw)
    monkeypatch.setattr(mirror.subprocess, "run", run)
    return seen


# ---- mirror.pull(since)

def test_unchanged_directories_are_skipped_and_changed_ones_pulled(env, monkeypatch):
    r0, r1, r2 = env["repos"]
    c0, c1 = env["copy"](r0), env["copy"](r1)
    (c0 / "made-there.txt").write_text("new on the standby\n")          # mtime now: after the failover
    (c1 / "old-there.txt").write_text("from before the failover\n")     # backdated: counts as unchanged
    os.utime(c1 / "old-there.txt", (env["since"] - 3600,) * 2)
    os.utime(c1, (env["since"] - 3600,) * 2)
    calls = spy_ssh(monkeypatch)
    seen = spy_rsync(monkeypatch)
    res = mirror.pull(env["since"])
    assert res["ok"], res
    assert res["pulled"] == 1 and res["skipped_unchanged"] == 3, res      # r1, r2 and the state dir
    assert (r0 / "made-there.txt").read_text() == "new on the standby\n"
    assert not (r1 / "old-there.txt").exists()                            # skipped: not copied back
    assert seen["targets"] == [str(r0)]
    # one round trip classifies every target (plus the repo listing); no per-target checks
    assert len(calls) == 2, calls
    assert sum("-newermt" in c for c in calls) == 1
    assert not any("echo d ||" in c for c in calls)


def test_a_change_deep_in_a_tree_and_in_a_state_dir_both_count(env, monkeypatch):
    r2 = env["repos"][2]
    deep = env["copy"](r2) / "src/pkg/mod"
    deep.mkdir(parents=True)
    (deep / "x.py").write_text("print(1)\n")
    (env["copy"](env["state"]) / "projects/s2.jsonl").write_text('{"standby":1}\n')
    res = mirror.pull(env["since"])
    assert res["ok"] and res["pulled"] == 2 and res["skipped_unchanged"] == 2, res
    assert (r2 / "src/pkg/mod/x.py").exists() and (env["state"] / "projects/s2.jsonl").exists()


def test_a_change_only_under_node_modules_does_not_count(env):
    nm = env["copy"](env["repos"][0]) / "node_modules/dep"
    nm.mkdir(parents=True)
    (nm / "i.js").write_text("x")
    for d in (nm.parent, nm.parent.parent):     # only the contents under node_modules are new
        os.utime(d, (env["since"] - 3600,) * 2)
    res = mirror.pull(env["since"])
    assert res["ok"] and res["pulled"] == 0 and res["skipped_unchanged"] == 4, res


def test_without_since_everything_is_pulled(env, monkeypatch):
    seen = spy_rsync(monkeypatch)
    res = mirror.pull()
    assert res["ok"] and res["skipped_unchanged"] == 0 and res["pulled"] == 4, res
    assert sorted(seen["targets"]) == sorted([str(env["state"])] + [str(r) for r in env["repos"]])


def test_changed_targets_rsync_in_parallel_up_to_the_limit(env, monkeypatch):
    for r in env["repos"]:
        (env["copy"](r) / "n.txt").write_text("new\n")
    seen = spy_rsync(monkeypatch, delay=0.4)
    t = time.time()
    res = mirror.pull(env["since"], parallel=3)
    assert res["ok"] and res["pulled"] == 3 and res["skipped_unchanged"] == 1, res
    assert seen["max"] == 3 and time.time() - t < 1.1, seen
    for r in env["repos"]:
        (env["copy"](r) / "n2.txt").write_text("newer\n")
    seen = spy_rsync(monkeypatch, delay=0.05)
    assert mirror.pull(env["since"], parallel=1)["pulled"] == 3
    assert seen["max"] == 1


def test_parallel_defaults_to_the_config_value(env, monkeypatch):
    for r in env["repos"]:
        (env["copy"](r) / "n.txt").write_text("new\n")
    config.C["mirror"]["pull_parallel"] = 2
    seen = spy_rsync(monkeypatch, delay=0.3)
    assert mirror.pull(env["since"])["pulled"] == 3
    assert seen["max"] == 2


@pytest.mark.parametrize("reply", [(0, "d same"), (0, "garbage"), (0, ""), (1, "d same same same"),
                                   (124, "timeout")])
def test_a_malformed_classification_falls_back_to_per_target_checks(env, monkeypatch, reply):
    real = mirror._ssh
    calls = []

    def ssh(cmd, timeout=60):
        calls.append(cmd)
        if "-newermt" in cmd:
            return reply
        return real(cmd, timeout)
    monkeypatch.setattr(mirror, "_ssh", ssh)
    seen = spy_rsync(monkeypatch)
    res = mirror.pull(env["since"])
    assert res["ok"] and res["skipped_unchanged"] == 0 and res["pulled"] == 4, res   # nothing skipped on a guess
    assert sum("echo d ||" in c for c in calls) == 4            # one check per target
    assert len(seen["targets"]) == 4


def test_classify_kinds_without_and_with_since(env):
    r0 = env["repos"][0]
    f = env["src"] / "afile"
    Path(str(env["dest"]) + str(f)).write_text("x")
    gone = env["src"] / "missing"
    assert mirror._classify([], env["since"]) == {}
    assert mirror._classify([str(r0), str(f), str(gone)], None) == {str(r0): "d", str(f): "f", str(gone): "-"}
    assert mirror._classify([str(r0), str(f), str(gone)], env["since"]) == \
        {str(r0): "same", str(f): "f", str(gone): "-"}
    (env["copy"](r0) / "new").write_text("y")
    assert mirror._classify([str(r0)], env["since"]) == {str(r0): "d"}


def test_clock_slack_counts_a_change_just_before_the_failover_time(env):
    r0 = env["repos"][0]
    p = env["copy"](r0) / "edge.txt"
    p.write_text("x")
    os.utime(p, (env["since"] - 60,) * 2)       # within the 120 s slack
    os.utime(p.parent, (env["since"] - 3600,) * 2)
    assert mirror._classify([str(r0)], env["since"]) == {str(r0): "d"}
    os.utime(p, (env["since"] - 300,) * 2)
    assert mirror._classify([str(r0)], env["since"]) == {str(r0): "same"}


def test_a_failing_find_never_skips_a_directory(env, monkeypatch):
    fake = Path(tempfile.mkdtemp())
    (fake / "find").write_text("#!/bin/sh\necho \"find: unknown predicate\" >&2\nexit 1\n")
    (fake / "find").chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    r0 = env["repos"][0]
    (env["copy"](r0) / "work.txt").write_text("done on the standby\n")
    res = mirror.pull(env["since"])
    assert (r0 / "work.txt").exists(), res


def test_a_rename_on_the_standby_is_brought_back(env):
    r0 = env["repos"][0]
    c0 = env["copy"](r0)
    (c0 / "a.txt").rename(c0 / "renamed.txt")
    res = mirror.pull(env["since"])
    assert (r0 / "renamed.txt").exists(), res


def test_cli_parses_since(monkeypatch, tmp_path):
    got = []
    monkeypatch.setattr(mirror, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mirror, "pull", lambda since=None, parallel=None: got.append(since) or {"ok": True})
    assert mirror.main(["m", "pull", "--since", "1700000000"]) == 0
    assert mirror.main(["m", "pull", "--since", "nope"]) == 0
    assert mirror.main(["m", "pull"]) == 0
    assert got == [1700000000.0, None, None]


# ---- failover.failback -> `aetheris.mirror pull --since <ts>`

class _Mgr:
    workers: dict = {}


@pytest.fixture
def fb(monkeypatch):
    calls = []

    async def ssh(target, cmd, timeout=60):
        calls.append((target, cmd))
        if "mirror pull" in cmd:
            return 0, '{"ok": true, "replaced": 0, "pulled": 1, "skipped_unchanged": 3}'
        return 0, ""

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(failover, "ssh", ssh)
    monkeypatch.setattr(failover, "_drain_queue_soon", noop)
    monkeypatch.setattr(failover, "_resume_moved", noop)
    monkeypatch.setattr(failover, "PRIMARY_HOST", "pc")
    monkeypatch.setattr(failover, "PRIMARY_DIR", "/srv/w/aetheris")
    monkeypatch.setattr(config, "WORKER_HOST", "u@standby")
    monkeypatch.setattr(config, "REMOTE_AETHERIS_DIR", "/opt/aetheris")
    old = dict(config.C.get("workers", {}))
    config.C.setdefault("workers", {})["standby"] = {"host": "u@standby", "remote_dir": "/opt/aetheris",
                                                     "id": "standby", "primary_id": "pc"}
    try:
        yield calls
    finally:
        config.C["workers"] = old
        db.kv_set(failover.KV, {})


def _pull_cmd(calls):
    cmds = [c for t, c in calls if "mirror pull" in c]
    assert len(cmds) == 1 and calls[[c for _, c in calls].index(cmds[0])][0] == "pc"
    return cmds[0]


def test_failback_passes_the_failover_time_as_since(fb):
    db.kv_set(failover.KV, {"active": "standby", "since": 1766500000.75})
    assert asyncio.run(failover.failback(None, _Mgr())) is True
    cmd = _pull_cmd(fb)
    assert cmd.endswith("-m aetheris.mirror pull --since 1766500000"), cmd
    assert failover.state()["active"] == "primary" and config.WORKER_HOST == "pc"


def test_failback_without_a_recorded_failover_time_pulls_everything(fb):
    db.kv_set(failover.KV, {"active": "standby"})
    assert asyncio.run(failover.failback(None, _Mgr())) is True
    assert "--since" not in _pull_cmd(fb)
