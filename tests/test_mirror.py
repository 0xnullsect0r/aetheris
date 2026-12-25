"""Offline tests for the standby mirror: state paths and small repos are copied whole (uncommitted and untracked
work included, build artefacts not), large repos as work in progress (changed files + unpushed-commit bundle),
files that stop being work in progress leave the copy, and a takeover marker naming another host pauses it."""
import json
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, mirror  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def make_repo(path: Path, remote: Path | None = None) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("one\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "first")
    if remote:
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "origin", "main")
    return path


def setup(full_max_mb: int):
    src = Path(tempfile.mkdtemp())
    dest = Path(tempfile.mkdtemp())
    state = src / "state"
    (state / "projects").mkdir(parents=True)
    (state / "projects/s1.jsonl").write_text('{"x":1}\n')
    (state / ".credentials.json").write_text("rotating-login")
    (state / "node_modules").mkdir()
    (state / "node_modules/junk.js").write_text("x")
    old = dict(config.C.get("mirror", {}))
    config.C["mirror"] = {**old, "enabled": True, "dest": str(dest), "dest_root": "", "host_id": "src",
                          "state_paths": [str(state)], "repo_roots": [str(src / "projects")], "extra_repos": [],
                          "skip_repos": [], "full_repo_max_mb": full_max_mb, "max_file_mb": 1,
                          "exclude": ["node_modules", "build"], "state_exclude": [".credentials.json"]}
    mirror.STATE_DIR = src / ".mirror-state"
    return src, dest, state, old


def test_full_copy_includes_uncommitted_and_skips_artefacts():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/app")
        (repo / "a.txt").write_text("edited, not committed\n")
        (repo / "new.txt").write_text("untracked\n")
        (repo / "build").mkdir()
        (repo / "build/out.bin").write_text("artefact")
        (repo / "big.bin").write_bytes(b"0" * (2 * 1048576))
        res = mirror.run_pass()
        assert res["ok"], res
        copy = Path(str(dest) + str(repo))
        assert (copy / "a.txt").read_text() == "edited, not committed\n"
        assert (copy / "new.txt").exists() and (copy / ".git/HEAD").exists()
        assert not (copy / "build").exists() and not (copy / "big.bin").exists()
        scopy = Path(str(dest) + str(state))
        assert (scopy / "projects/s1.jsonl").exists() and not (scopy / "node_modules").exists()
        assert not (scopy / ".credentials.json").exists()
        st = json.loads((dest / ".cache/aetheris-mirror/status.json").read_text())
        assert st["host"] == "src" and st["failed"] == []
        # deletions on the source reach the copy
        (repo / "new.txt").unlink()
        assert mirror.run_pass()["ok"]
        assert not (copy / "new.txt").exists()
    finally:
        config.C["mirror"] = old


def test_path_excludes_like_agent_worktrees_are_left_out_of_size_and_copy():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/app")
        (repo / ".claude/worktrees/agent-1").mkdir(parents=True)
        for i in range(3):    # each under max_file_mb, together over 2 MB
            (repo / f".claude/worktrees/agent-1/big{i}.bin").write_bytes(b"0" * 900_000)
        (repo / ".claude/skills").mkdir()
        (repo / ".claude/skills/s.md").write_text("keep")
        config.C["mirror"]["exclude"] = ["node_modules", ".claude/worktrees"]
        assert mirror.size_mb(repo) == 0
        assert mirror.run_pass()["ok"]
        copy = Path(str(dest) + str(repo))
        assert (copy / ".claude/skills/s.md").exists() and not (copy / ".claude/worktrees").exists()
    finally:
        config.C["mirror"] = old


def test_protected_paths_are_excluded_but_never_deleted_on_the_destination():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/game")
        (repo / "Content/Fab").mkdir(parents=True)
        (repo / "Content/Fab/pack.uasset").write_text("big pack")
        (repo / "Content/Hero.uasset").write_text("tracked")
        config.C["mirror"]["exclude"] = ["node_modules", "Content/Fab", "Saved"]
        config.C["mirror"]["protect"] = ["Content/Fab"]
        copy = Path(str(dest) + str(repo))
        (copy / "Content/Fab").mkdir(parents=True)
        (copy / "Content/Fab/pack.uasset").write_text("put there by the bulk job")
        (copy / "Saved").mkdir()
        (copy / "Saved/log.txt").write_text("standby artefact")
        assert mirror.run_pass()["ok"]
        assert (copy / "Content/Hero.uasset").exists()
        assert (copy / "Content/Fab/pack.uasset").read_text() == "put there by the bulk job"   # kept, not sent
        assert not (copy / "Saved").exists()          # an excluded, unprotected path is still cleaned up
    finally:
        config.C["mirror"] = old


def test_snapshot_paths_are_sent_from_a_local_snapshot():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        (state / "Local Storage").mkdir()
        (state / "Local Storage/000003.log").write_text("leveldb")
        config.C["mirror"]["snapshot_paths"] = [str(state)]
        assert mirror.run_pass()["ok"]
        snap = mirror.STATE_DIR / "snap" / str(state).lstrip("/")
        assert (snap / "Local Storage/000003.log").exists() and not (snap / "node_modules").exists()
        assert (Path(str(dest) + str(state)) / "Local Storage/000003.log").read_text() == "leveldb"
    finally:
        config.C["mirror"] = old


def test_large_repo_copies_work_in_progress_and_unpushed_commits():
    src, dest, state, old = setup(full_max_mb=0)
    config.C["mirror"]["full_repo_max_mb"] = -1      # every repo counts as large
    try:
        repo = make_repo(src / "projects/big", remote=src / "remote.git")
        (repo / "local.txt").write_text("committed but not pushed\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "unpushed")
        (repo / "a.txt").write_text("wip edit\n")
        (repo / "scratch.txt").write_text("untracked\n")
        res = mirror.run_pass()
        assert res["ok"], res
        assert not Path(str(dest) + str(repo)).exists()           # not copied whole
        wip = next((dest / ".cache/aetheris-mirror/wip").iterdir())
        assert (wip / "files/a.txt").read_text() == "wip edit\n"
        assert (wip / "files/scratch.txt").exists() and not (wip / "files/local.txt").exists()
        meta = json.loads((wip / "meta.json").read_text())
        assert meta["branch"] == "main" and "remote.git" in meta["remotes"]
        # the bundle restores the unpushed commit on top of a fresh clone
        clone = src / "restore"
        subprocess.run(["git", "clone", "-q", str(src / "remote.git"), str(clone)], check=True)
        git(clone, "fetch", "-q", str(wip / "unpushed.bundle"), "main:recovered")
        out = subprocess.run(["git", "-C", str(clone), "log", "--format=%s", "recovered"], capture_output=True,
                             text=True).stdout
        assert "unpushed" in out
        # a file that is no longer work in progress leaves the copy; pushing drops the bundle
        (repo / "scratch.txt").unlink()
        git(repo, "push", "-q", "origin", "main")
        assert mirror.run_pass()["ok"]
        assert not (wip / "files/scratch.txt").exists() and (wip / "files/a.txt").exists()
        assert not (wip / "unpushed.bundle").exists()
    finally:
        config.C["mirror"] = old


def test_paused_while_another_host_holds_the_work():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        (dest / ".cache/aetheris-mirror").mkdir(parents=True)
        (dest / ".cache/aetheris-mirror/active").write_text("standby\n")
        res = mirror.run_pass()
        assert res == {"ok": False, "paused_for": "standby"}
        assert not Path(str(dest) + str(state)).exists()
        (dest / ".cache/aetheris-mirror/active").write_text("src\n")    # this host holds it again
        assert mirror.run_pass()["ok"]
        assert Path(str(dest) + str(state)).exists()
    finally:
        config.C["mirror"] = old


def test_pull_brings_standby_work_back_newer_wins_with_backup():
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/app")
        (repo / "keep.txt").write_text("primary only, newer\n")
        assert mirror.run_pass()["ok"]
        copy = Path(str(dest) + str(repo))
        now = time.time()
        (copy / "a.txt").write_text("changed on the standby\n")
        os.utime(copy / "a.txt", (now + 60, now + 60))
        (copy / "made-there.txt").write_text("new on the standby\n")
        (Path(str(dest) + str(state)) / "projects/s2.jsonl").write_text('{"standby":1}\n')
        (copy / "keep.txt").write_text("stale standby copy\n")
        os.utime(copy / "keep.txt", (now - 3600, now - 3600))
        newrepo = Path(str(dest) + str(src / "projects/fresh"))
        (newrepo / ".git").mkdir(parents=True)
        (newrepo / "f.txt").write_text("project started on the standby\n")
        res = mirror.pull()
        assert res["ok"], res
        assert (repo / "a.txt").read_text() == "changed on the standby\n"
        assert (repo / "made-there.txt").exists() and (state / "projects/s2.jsonl").exists()
        assert (repo / "keep.txt").read_text() == "primary only, newer\n"       # newer here: kept
        assert (src / "projects/fresh/f.txt").exists()
        assert res["replaced"] == 1
        assert (Path(res["backup_dir"] + str(repo)) / "a.txt").read_text() == "one\n"
    finally:
        config.C["mirror"] = old


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_fence_ends_local_workers_when_cut_off_or_when_the_standby_holds_the_work():
    import subprocess as sp
    src, dest, state, old = setup(full_max_mb=100)
    config.C["mirror"]["fence_after_s"] = 150
    import socket
    config.C["mirror"]["host_id"] = socket.gethostname()      # fencing only runs on the worker host itself
    workers_cfg = dict(config.C.get("workers", {}))
    config.C["workers"] = {**workers_cfg, "standby": {"host": "u@standby"}}
    procs = []
    # a unique mark: the test must never match (and kill) the real workers running on this machine
    real_mark = mirror.WORKER_MARK
    mark = f"--mcp-config /tmp/aetheris-fencetest-{os.getpid()}-{int(time.time())}"
    mirror.WORKER_MARK = mark
    stand_in = ["bash", "-c", f'exec -a claude python3 -c "import time; time.sleep(300)" {mark}-mcp.json']
    mirrored = make_repo(src / "projects/mirrored")    # workers here can continue on the standby
    try:
        assert mirror.worker_pids() == []
        # a stand-in worker: argv carries the worker mark; and an unrelated process that must survive
        w = sp.Popen(stand_in, cwd=mirrored)
        other = sp.Popen(["sleep", "300"])
        procs += [w, other]
        time.sleep(0.3)
        assert w.pid in mirror.worker_pids() and other.pid not in mirror.worker_pids()
        t0 = time.time()
        assert mirror.fence(t0)["fenced"] == []                       # reachable, nobody else holds it
        orig = mirror.active_elsewhere

        def down():
            raise ConnectionError("unreachable")
        mirror.active_elsewhere = down
        try:
            assert mirror.fence(t0 + 60)["fenced"] == []              # cut off, but not long enough
            config.C["workers"] = {**workers_cfg, "standby": {"host": ""}}
            assert mirror.fence(t0 + 200)["fenced"] == []             # failover off: nobody takes over, keep it
            config.C["workers"] = {**workers_cfg, "standby": {"host": "u@standby"}}
            assert mirror.fence(t0 + 200)["fenced"] == [w.pid]        # cut off past fence_after_s
        finally:
            mirror.active_elsewhere = orig
        w.wait(5)
        assert other.poll() is None
        w2 = sp.Popen(stand_in, cwd=mirrored)
        procs.append(w2)
        time.sleep(0.3)
        (dest / ".cache/aetheris-mirror").mkdir(parents=True, exist_ok=True)
        (dest / ".cache/aetheris-mirror/active").write_text("standby\n")
        pc_only = make_repo(src / "projects/pc-only-repo")
        w3 = sp.Popen(stand_in, cwd=pc_only)              # a worker in a repo the standby never gets
        not_repo = src / "projects/scratch"
        not_repo.mkdir()
        w4 = sp.Popen(stand_in, cwd=not_repo)             # a worker in a directory that is no mirrored repo
        procs += [w3, w4]
        time.sleep(0.3)
        config.C["mirror"]["skip_repos"] = [str(pc_only)]
        res = mirror.fence(t0 + 210)
        assert res["fenced"] == [w2.pid] and "standby holds the work" in res["why"]
        assert w3.poll() is None and w4.poll() is None    # spared: they can't continue on the standby
        config.C["mirror"]["host_id"] = "some-other-machine"           # e.g. the standby reading the same config
        assert "skipped" in mirror.fence(t0 + 220)
    finally:
        mirror.WORKER_MARK = real_mark
        config.C["workers"] = workers_cfg
        for p in procs:
            if p.poll() is None:
                p.kill()
        config.C["mirror"] = old


def test_a_dropped_connection_is_retried_on_the_alternate_address(monkeypatch):
    src, dest, state, old = setup(full_max_mb=100)
    calls = []
    try:
        config.C["mirror"]["dest"] = "u@primary-addr"
        config.C["mirror"]["dest_alt"] = ["u@other-addr"]
        mirror._DEST_I = 0
        monkeypatch.setattr(mirror.time, "sleep", lambda s: None)

        def once(src_, dst, extra, timeout):
            calls.append(mirror.dest())
            return (255, "ssh: connect: Connection timed out") if len(calls) == 1 else (0, "ok")
        monkeypatch.setattr(mirror, "_rsync_once", once)
        assert mirror.rsync("/a/", "/a/") == (0, "ok")
        assert calls == ["u@primary-addr", "u@other-addr"]
        assert mirror.target("/x") == "u@other-addr:/x"           # the rest of the pass uses the working one
    finally:
        mirror._DEST_I = 0
        config.C["mirror"] = old


def test_fence_tries_every_address_before_calling_the_standby_unreachable(monkeypatch):
    src, dest, state, old = setup(full_max_mb=100)
    import socket
    try:
        config.C["mirror"].update(dest="u@lan", dest_alt=["u@tailnet"], fence_after_s=150,
                                  host_id=socket.gethostname())
        mirror._DEST_I = 0
        seen = []

        def ae():
            seen.append(mirror.dest())
            if mirror.dest() == "u@lan":
                raise ConnectionError("lan down")
            return ""
        monkeypatch.setattr(mirror, "active_elsewhere", ae)
        monkeypatch.setattr(mirror, "worker_pids", lambda: [999999])
        res = mirror.fence(1000.0)
        assert res["fenced"] == [] and seen == ["u@lan", "u@tailnet"]
        assert mirror._load("fence.json")["last_contact"] == 1000.0     # reached: not cut off
    finally:
        mirror._DEST_I = 0
        config.C["mirror"] = old


def test_a_pass_running_at_a_takeover_stops_before_the_next_item(monkeypatch):
    src, dest, state, old = setup(full_max_mb=100)
    try:
        make_repo(src / "projects/a")
        make_repo(src / "projects/b")
        calls = []

        def ae():
            calls.append(1)
            return "" if len(calls) == 1 else "standby"     # free at the start, taken over right after
        monkeypatch.setattr(mirror, "active_elsewhere", ae)
        monkeypatch.setattr(mirror, "MARKER_RECHECK_S", 0)
        res = mirror.run_pass()
        assert res == {"ok": False, "paused_for": "standby", "stopped_mid_pass": True}
        assert not Path(str(dest) + str(state)).exists()                      # nothing more was sent
        assert not Path(str(dest) + str(src / "projects/a")).exists()
    finally:
        config.C["mirror"] = old


def test_ssh_moves_to_the_alternate_address_when_the_first_cannot_connect(monkeypatch):
    src, dest, state, old = setup(full_max_mb=100)
    seen = []
    try:
        config.C["mirror"]["dest"] = "u@lan"
        config.C["mirror"]["dest_alt"] = ["u@tailnet"]
        mirror._DEST_I = 0

        def run(argv, **kw):
            seen.append(argv[-2])
            rc = 255 if argv[-2] == "u@lan" else 0
            return types.SimpleNamespace(returncode=rc, stdout="vm\n" if rc == 0 else "", stderr="")
        monkeypatch.setattr(mirror.subprocess, "run", run)
        assert mirror._ssh("cat x") == (0, "vm")
        assert seen == ["u@lan", "u@tailnet"] and mirror.dest() == "u@tailnet"
    finally:
        mirror._DEST_I = 0
        config.C["mirror"] = old


def test_unchanged_items_are_skipped_and_changed_ones_synced(monkeypatch):
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/app")
        other = make_repo(src / "projects/other")
        assert mirror.run_pass()["ok"]

        def stamp(t):
            st = mirror._load("status.json")
            st["synced"] = {k: t for k in st["synced"]}
            mirror._save("status.json", st)
        sent = []
        real = mirror.rsync
        monkeypatch.setattr(mirror, "rsync", lambda s, d, *a, **k: (sent.append(s), real(s, d, *a, **k))[1])
        time.sleep(2.5)
        stamp(time.time())                     # everything was synced just now
        time.sleep(2.5)
        assert mirror.run_pass()["ok"] and sent == []            # nothing changed: nothing is sent
        stamp(time.time())
        time.sleep(2.5)
        (repo / "a.txt").unlink()                                # a deletion counts (directory time)
        assert mirror.run_pass()["ok"]
        assert [x.rstrip("/") for x in sent] == [str(repo)]      # only the changed repo goes
        assert not (Path(str(dest) + str(repo)) / "a.txt").exists()
        st = mirror._load("status.json")                         # and everything at least every FULL_RESYNC_S
        st["synced"] = {k: v - mirror.FULL_RESYNC_S - 5 for k, v in st["synced"].items()}
        mirror._save("status.json", st)
        sent.clear()
        assert mirror.run_pass()["ok"] and str(other) in [x.rstrip("/") for x in sent]
    finally:
        config.C["mirror"] = old


def test_pull_with_files_it_cannot_write_is_partial_not_failed():
    """Live (12-24): root-owned build output in one repo made rsync exit 23 and the whole failback failed, so the
    workers stayed on the standby. Now the rest comes back and that repo is reported as partial."""
    src, dest, state, old = setup(full_max_mb=100)
    try:
        repo = make_repo(src / "projects/app")
        assert mirror.run_pass()["ok"]
        real = mirror.subprocess.run

        def run(argv, **kw):
            p = real(argv, **kw)
            if argv and argv[0] == "rsync" and str(repo) in " ".join(argv[-2:]):
                return types.SimpleNamespace(returncode=23, stdout=p.stdout,
                                             stderr='rsync: [generator] chown "out/x" failed: Operation not permitted')
            return p
        mirror.subprocess.run = run
        try:
            res = mirror.pull()
        finally:
            mirror.subprocess.run = real
        assert res["ok"] and not res["failed"], res
        assert any("Operation not permitted" in x for x in res["partial"])
    finally:
        config.C["mirror"] = old
