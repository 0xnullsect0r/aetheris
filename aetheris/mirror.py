"""Continuous mirror of the worker host's work and state onto a standby host (config `mirror`).

Runs on the worker host (the source), from a systemd user timer every couple of minutes:

    python -m aetheris.mirror run        # one pass (the timer calls this)
    python -m aetheris.mirror status     # what the last pass did
    python -m aetheris.mirror pull       # failback: bring the standby's newer work back here
    python -m aetheris.mirror fence      # every ~30 s: end local workers when the standby holds the work

What it copies, over rsync+ssh to `mirror.dest`:
  * state paths (Claude Code sessions, memory, skills, CLAUDE.md, gh/git credentials, ssh keys ...), whole;
  * every git repository under `mirror.repo_roots` (default: workers.project_roots) that fits
    `mirror.full_repo_max_mb`: the whole working tree incl. .git, uncommitted and untracked files, minus
    rebuildable build artefacts and files over `mirror.max_file_mb`;
  * larger repositories in "work in progress" form: every changed or untracked file (size-capped) plus a
    git bundle of commits not on any remote, and the remote URL / branch / HEAD needed to rebuild them.

Files land on the destination under the same absolute path (prefixed by `mirror.dest_root`), so a worker
started there with the same HOME resumes the same Claude Code sessions.

Direction guard: when `<dest>:.cache/aetheris-mirror/active` names a host other than this one (the
standby took over the work), the pass does nothing, so the standby's newer work is never overwritten.
"""
from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config

log = logging.getLogger("aetheris.mirror")
STATE_DIR = Path.home() / ".cache/aetheris-mirror"
REMOTE_DIR = ".cache/aetheris-mirror"      # relative to the destination user's home
SIZE_TTL_S = 6 * 3600
MARKER_RECHECK_S = 15     # a running pass re-checks the takeover marker this often (between items)


def cfg(key: str, default=None):
    return config.get(f"mirror.{key}", default)


def host_id() -> str:
    return str(cfg("host_id") or socket.gethostname())


_DEST_I = 0      # which of [mirror.dest, *mirror.dest_alt] this pass uses (switches on connection failures)
NET_RC = {10, 12, 30, 35, 255}   # rsync/ssh: socket I/O, protocol stream, I/O timeout, daemon timeout, ssh failed


def dests() -> list[str]:
    return [str(cfg("dest") or "")] + [str(x) for x in cfg("dest_alt") or []]


def dest() -> str:
    """The destination in use: mirror.dest, or an alternative address of the same host after it failed."""
    ds = dests()
    return ds[_DEST_I % len(ds)]


def next_dest() -> bool:
    """Switch to the next address of the destination. -> whether there is another one."""
    global _DEST_I
    if len(dests()) < 2:
        return False
    _DEST_I += 1
    log.warning("mirror: switching to %s", dest())
    return True


def _ssh_opts() -> list[str]:
    from . import host
    return host.ssh_opts()      # shared connection: one slow login per 10 min, not one per item


def _rsh() -> str:
    return "ssh " + " ".join(_ssh_opts())


def local_dest() -> str:
    """mirror.dest given as an absolute directory (e.g. a mounted disk): copy there, no ssh."""
    d = str(cfg("dest") or "")
    return d.rstrip("/") if d.startswith("/") else ""


def target(path: str) -> str:
    """rsync destination spec for a path on the destination (relative = under its home)."""
    if local_dest():
        return path if path.startswith("/") else f"{local_dest()}/{path}"
    return f"{dest()}:{path}"


def _ssh(cmd: str, timeout: int = 60) -> tuple[int, str]:
    """Run cmd on the destination. ssh failing to connect (255) moves to the next address of the destination
    (mirror.dest_alt) and retries; the rest of this process then uses the address that works."""
    for _ in range(len(dests())):
        argv = ["bash", "-c", f"cd {shlex.quote(local_dest())} && {cmd}"] if local_dest() else \
            ["ssh", *_ssh_opts(), dest(), cmd]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            rc, out = 124, "timeout"
        else:
            rc, out = p.returncode, (p.stdout + p.stderr).strip()
        if local_dest() or rc not in (255, 124) or not next_dest():
            return rc, out
    return rc, out


def dest_path(local: str | Path) -> str:
    """Absolute path on the destination for a local absolute path."""
    root = str(cfg("dest_root") or local_dest()).rstrip("/")
    return root + str(Path(local))


def expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def excludes() -> list[str]:
    out = []
    for e in cfg("exclude") or []:
        out += ["--exclude", e]
    return out


def rsync(src: str, dst: str, extra: list[str] | None = None, timeout: int | None = None) -> tuple[int, str]:
    """rsync src -> dest:dst (archive, deletes mirrored, partial-safe). Returns rc, tail of output. A dropped
    connection is retried once (on the next destination address, if mirror.dest_alt has one)."""
    rc, out = _rsync_once(src, dst, extra, timeout)
    if rc in NET_RC or (rc == 124 and "timeout" in out and not out.startswith("item")):
        time.sleep(15)
        next_dest()
        rc, out = _rsync_once(src, dst, extra, timeout)
    return rc, out


def _rsync_once(src: str, dst: str, extra: list[str] | None, timeout: int | None) -> tuple[int, str]:
    timeout = timeout or int(float(cfg("item_timeout_minutes") or 360) * 60)
    # protect rules come first: excluded here, but carried by something else (e.g. a slow bulk copy), so the
    # destination's copy must never be deleted by --delete-excluded
    protect = [f"--filter=P {x}" for x in cfg("protect") or []]
    argv = ["rsync", "-a", "--delete", "--delete-excluded", "--partial", "--mkpath", "--info=stats1",
            "--timeout=120",       # a dead link fails in 2 min instead of hanging until the item limit
            "-e", _rsh(), *protect, *(extra or []), src, target(dst)]
    max_mb = cfg("max_file_mb")
    if max_mb:
        argv.insert(1, f"--max-size={int(max_mb)}m")
    # the destination is the brain's host: the copy must never starve the brain's own disk (live 12-29: the mirror
    # pass pushed I/O pressure to ~29 % on the standby/brain host, every database call on the brain's event loop
    # stalled 5-15 s, and two deploys were rolled back on /health). Idle I/O class and low CPU priority on the
    # receiving side (honoured with the bfq scheduler) and a bandwidth cap.
    if cfg("remote_ionice", True):
        argv.insert(1, "--rsync-path=ionice -c3 nice -n19 rsync")
    bw = cfg("bwlimit_kbps", 30000)
    if bw:
        argv.insert(1, f"--bwlimit={int(bw)}")
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"item time limit ({timeout // 60} min) reached; the next pass continues where it stopped"
    out = (p.stdout + p.stderr).strip().splitlines()
    # 24 = some source files vanished mid-copy: normal for live session logs and build dirs
    return (0 if p.returncode == 24 else p.returncode), "\n".join(out[-3:])


# ---- repository discovery and sizing

def repos() -> list[Path]:
    roots = cfg("repo_roots") or config.get("workers.project_roots") or ["~"]
    skip = {str(expand(s)) for s in cfg("skip_repos") or []}
    found = set()
    for r in roots:
        base = expand(r)
        if not base.is_dir():
            continue
        for child in base.iterdir():
            try:
                if child.is_dir() and not child.is_symlink() and (child / ".git").exists() and str(child) not in skip:
                    found.add(child)
            except OSError:
                continue
    for extra in cfg("extra_repos") or []:
        p = expand(extra)
        if (p / ".git").exists():
            found.add(p)
    return sorted(found)


def _load(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / name).read_text())
    except (OSError, ValueError):
        return {}


def _save(name: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / (name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(STATE_DIR / name)


FULL_RESYNC_S = 6 * 3600   # every item is synced at least this often, changed or not


def changed_since(p: Path, t: float, extra_names: list[str] | None = None) -> bool:
    """Has anything under p (files, and directories: a deletion changes its directory) changed since t? Excluded
    names are ignored. Returns at the first change: a local walk is quick, an rsync over a slow link isn't."""
    try:
        if not p.is_dir():
            st = os.lstat(p)
            return max(st.st_mtime, st.st_ctime) > t
    except OSError:
        return True
    names = {e for e in (cfg("exclude") or []) + (extra_names or []) if "/" not in e and "*" not in e}
    for dirpath, dirnames, filenames in os.walk(p):
        try:
            st = os.lstat(dirpath)
            if max(st.st_mtime, st.st_ctime) > t:
                return True
        except OSError:
            return True
        dirnames[:] = [d for d in dirnames if d not in names]
        for f in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, f))
            except OSError:
                continue
            if max(st.st_mtime, st.st_ctime) > t:
                return True
    return False


def size_mb(repo: Path) -> int:
    """Mirrorable size (excluded artefacts and oversized files left out), cached for SIZE_TTL_S."""
    cache = _load("sizes.json")
    hit = cache.get(str(repo))
    if hit and time.time() - hit["at"] < SIZE_TTL_S:
        return hit["mb"]
    pats = list(cfg("exclude") or [])
    names = {p for p in pats if "/" not in p}
    paths = [p.strip("/") for p in pats if "/" in p]     # e.g. .claude/worktrees: matched on the relative path
    cap = int(cfg("max_file_mb") or 0) * 1048576
    total = 0
    for dirpath, dirnames, filenames in os.walk(repo):
        rel = os.path.relpath(dirpath, repo)
        dirnames[:] = [d for d in dirnames if d not in names and not any(
            fnmatch.fnmatch(os.path.normpath(os.path.join(rel, d)), x) or
            fnmatch.fnmatch(os.path.normpath(os.path.join(rel, d)), "*/" + x) for x in paths)]
        for f in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, f))
            except OSError:
                continue
            if not cap or st.st_size <= cap:
                total += st.st_size
    mb = total // 1048576
    cache[str(repo)] = {"mb": mb, "at": time.time()}
    _save("sizes.json", cache)
    return mb


# ---- work-in-progress form for repositories too large to mirror whole

def _git(repo: Path, *args: str, timeout: int = 300) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, ""
    return p.returncode, p.stdout


def wip_files(repo: Path) -> list[str]:
    """Changed (not deleted) and untracked, non-ignored files, relative to the repo, within the size cap."""
    rc, out = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if rc != 0:
        return []
    entries = out.split("\0")
    files, i = [], 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        xy, path = e[:2], e[3:]
        if xy[0] in "RC":     # rename/copy: the next entry is the old path
            i += 1
        if "D" in xy:
            continue
        files.append(path)
    cap = int(cfg("max_file_mb") or 0) * 1048576
    names = set(cfg("exclude") or [])
    keep = []
    for f in files:
        p = repo / f
        if any(part in names for part in Path(f).parts):
            continue
        try:
            if p.is_file() and (not cap or p.stat().st_size <= cap):
                keep.append(f)
        except OSError:
            continue
    return keep


def wip_meta(repo: Path) -> dict:
    meta = {"path": str(repo)}
    for key, args in {"head": ("rev-parse", "HEAD"), "branch": ("rev-parse", "--abbrev-ref", "HEAD"),
                      "remotes": ("remote", "-v")}.items():
        rc, out = _git(repo, *args, timeout=30)
        meta[key] = out.strip() if rc == 0 else ""
    rc, out = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", timeout=30)
    meta["refs"] = out.strip()
    return meta


def mirror_wip(repo: Path, status: dict) -> dict:
    """Push changed/untracked files, unpushed commits (bundle) and metadata to <dest>:.cache/aetheris-mirror/wip/."""
    key = hashlib.sha1(str(repo).encode()).hexdigest()[:10]
    remote = f"{REMOTE_DIR}/wip/{repo.name}-{key}/"
    meta = wip_meta(repo)
    files = wip_files(repo)
    meta["wip_files"] = len(files)
    with tempfile.TemporaryDirectory(prefix="aetheris-mirror-") as td:
        tdir = Path(td)
        (tdir / "meta.json").write_text(json.dumps(meta, indent=1))
        prev = status.get("wip_refs", {}).get(str(repo))
        new_refs = meta["refs"]
        bundle_note = "unchanged"
        if prev != new_refs:
            rc, _ = _git(repo, "bundle", "create", str(tdir / "unpushed.bundle"), "--branches", "--not", "--remotes")
            bundle_note = "written" if rc == 0 and (tdir / "unpushed.bundle").exists() else "none"
        rc1, out1 = rsync(str(tdir) + "/", remote, ["--exclude", "files/"] + ([] if bundle_note == "written" else
                                                                             ["--exclude", "unpushed.bundle"]))
        if bundle_note == "none":     # nothing unpushed any more: drop a stale bundle
            _ssh(f"rm -f {shlex.quote(remote + 'unpushed.bundle')}", 30)
        lst = tdir / "files.lst"
        lst.write_text("\n".join(files) + ("\n" if files else ""))
        rc2, out2 = rsync(str(repo) + "/", remote + "files/", ["--files-from", str(lst)])
    # files no longer changed (committed, reverted, deleted) leave the copy too
    gone = sorted(set(status.get("wip_files", {}).get(str(repo), [])) - set(files))
    if gone and rc2 == 0:
        _ssh("cd " + shlex.quote(remote + "files") + " && rm -f -- " + " ".join(shlex.quote(g) for g in gone), 60)
    ok = rc1 == 0 and rc2 == 0
    if ok:
        status.setdefault("wip_refs", {})[str(repo)] = new_refs if bundle_note != "unchanged" else prev
        status.setdefault("wip_files", {})[str(repo)] = files
    return {"mode": "wip", "ok": ok, "files": len(files), "bundle": bundle_note,
            "err": "" if ok else (out1 if rc1 else out2)}


# ---- one pass

def active_elsewhere() -> str:
    """The host named in the destination's active marker when it is not this one ("" = go ahead)."""
    rc, out = _ssh(f"cat {REMOTE_DIR}/active 2>/dev/null || true", 75)
    if rc != 0:
        raise ConnectionError(out or f"ssh rc {rc}")
    name = out.strip().splitlines()[0].strip() if out.strip() else ""
    return name if name and name != host_id() else ""


def run_pass() -> dict:
    if not cfg("dest"):
        return {"ok": False, "skipped": "mirror.dest is not set"}
    started = time.time()
    status = _load("status.json")
    try:
        other = active_elsewhere()
    except ConnectionError as e:
        status.update(last_attempt=started, last_error=f"destination unreachable: {e}"[:300])
        _save("status.json", status)
        return {"ok": False, "error": status["last_error"]}
    if other:
        status.update(last_attempt=started, last_error=f"paused: {other} holds the work")
        _save("status.json", status)
        return {"ok": False, "paused_for": other}

    items: dict[str, dict] = {}
    last_check = [time.time()]

    def taken_over() -> str:
        """Re-check the takeover marker between items (at most every 15 s): once the standby holds the work, not
        one more item may land on it (a pass already running at the takeover overwrote the standby's newer work)."""
        if time.time() - last_check[0] < MARKER_RECHECK_S:
            return ""
        last_check[0] = time.time()
        try:
            return active_elsewhere()
        except ConnectionError:
            return ""

    def stop(other: str) -> dict:
        status.update(last_attempt=started, last_error=f"stopped mid-pass: {other} took over the work")
        _save("status.json", status)
        return {"ok": False, "paused_for": other, "stopped_mid_pass": True}

    synced = status.setdefault("synced", {})    # item -> start of the last pass that synced it

    def unchanged(path: Path, extra: list[str] | None = None) -> bool:
        last = synced.get(str(path))
        return bool(last) and started - last < FULL_RESYNC_S and not changed_since(path, last - 2, extra)

    for sp in cfg("state_paths") or []:
        p = expand(sp)
        if not p.exists():
            continue
        other = taken_over()
        if other:
            return stop(other)
        if unchanged(p, list(cfg("state_exclude") or [])):
            items[str(p)] = {"mode": "state", "ok": True, "skipped": "unchanged"}
            continue
        src = str(p) + ("/" if p.is_dir() else "")
        ex = excludes() + [x for e in cfg("state_exclude") or [] for x in ("--exclude", e)] if p.is_dir() else []
        if p.is_dir() and str(p) in {str(expand(x)) for x in cfg("snapshot_paths") or []}:
            # a live database dir (e.g. a browser profile: LevelDB, SQLite): copied over a slow link it changes
            # under rsync and arrives inconsistent. A local snapshot first takes a moment; then send the snapshot.
            snap = STATE_DIR / "snap" / str(p).lstrip("/")
            snap.mkdir(parents=True, exist_ok=True)
            sp = subprocess.run(["rsync", "-a", "--delete", "--delete-excluded", *ex, src, str(snap) + "/"],
                                capture_output=True, text=True, timeout=600)
            if sp.returncode not in (0, 24):
                items[str(p)] = {"mode": "state", "ok": False, "err": (sp.stdout + sp.stderr).strip()[-300:]}
                continue
            src = str(snap) + "/"
        rc, out = rsync(src, dest_path(p) + ("/" if p.is_dir() else ""), ex)
        items[str(p)] = {"mode": "state", "ok": rc == 0, "err": "" if rc == 0 else out}
        if rc == 0:
            synced[str(p)] = started

    limit = int(cfg("full_repo_max_mb") or 0)
    for repo in repos():
        other = taken_over()
        if other:
            return stop(other)
        try:
            mb = size_mb(repo)
            if limit and mb > limit:
                items[str(repo)] = {**mirror_wip(repo, status), "mb": mb}
            elif unchanged(repo):
                items[str(repo)] = {"mode": "full", "ok": True, "mb": mb, "skipped": "unchanged"}
            else:
                rc, out = rsync(str(repo) + "/", dest_path(repo) + "/", excludes())
                items[str(repo)] = {"mode": "full", "ok": rc == 0, "mb": mb, "err": "" if rc == 0 else out}
                if rc == 0:
                    synced[str(repo)] = started
        except Exception as e:     # one bad repo must not stop the rest
            items[str(repo)] = {"mode": "?", "ok": False, "err": f"{type(e).__name__}: {e}"[:300]}

    failed = [k for k, v in items.items() if not v["ok"]]
    status.update(host=host_id(), last_attempt=started, took_s=round(time.time() - started, 1), items=items,
                  failed=failed, last_error="" if not failed else f"{len(failed)} item(s) failed")
    if not failed:
        status["last_ok"] = started
    _save("status.json", status)
    summary = {k: status[k] for k in ("host", "last_attempt", "last_ok", "took_s", "failed") if k in status}
    _push_status(summary)
    return {"ok": not failed, **summary}


def _push_status(summary: dict) -> None:
    """Leave the pass summary on the destination so the standby knows how fresh its copy is."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(summary, f)
        tmp = f.name
    try:
        subprocess.run(["rsync", "-e", _rsh(), "--mkpath", tmp, target(f"{REMOTE_DIR}/status.json")],
                       capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        pass
    finally:
        os.unlink(tmp)


def source(path: str) -> str:
    """rsync source spec for a path on the destination (the reverse of target)."""
    if local_dest():
        return path
    return f"{dest()}:{path}"


def standby_repos() -> list[str]:
    """Absolute local paths of git repos the destination holds under the repo roots (incl. ones made there)."""
    roots = cfg("repo_roots") or config.get("workers.project_roots") or ["~"]
    dirs = " ".join(shlex.quote(dest_path(expand(r))) for r in roots)
    rc, out = _ssh(f"for r in {dirs}; do for g in \"$r\"/*/.git; do [ -e \"$g\" ] && dirname \"$g\"; done; done; true",
                   60)
    if rc != 0:
        raise ConnectionError(out or f"ssh rc {rc}")
    prefix = str(cfg("dest_root") or local_dest()).rstrip("/")
    return sorted(p[len(prefix):] for p in out.splitlines() if p.startswith(prefix + "/"))


def _classify(targets: list[str], since: float | None) -> dict[str, str]:
    """One round trip for every target: 'd' (directory), 'f' (file) or absent; with since, a directory with no file
    changed after it (minus 120 s of clock slack) is 'same' (nothing to bring back)."""
    if not targets:
        return {}
    t_ = f"@{int(since) - 120}" if since else ""
    script = []
    for t in targets:
        q = shlex.quote(dest_path(t))
        chk = (f"if n=$(find {q} -newermt {t_} \\( -type f -o -type d -o -type l \\) -not -path '*/node_modules/*' "
               f"-print -quit 2>/dev/null) && [ -z \"$n\" ]; then echo same; else echo d; fi" if since else "echo d")
        script.append(f"if test -d {q}; then {chk}; elif test -e {q}; then echo f; else echo -; fi")
    rc, out = _ssh("; ".join(script), 300)
    kinds = out.split() if rc == 0 else []
    if len(kinds) != len(targets):   # unexpected output: check them all (the slow, sure way)
        return {t: "d?" for t in targets}
    return dict(zip(targets, kinds))


def pull(since: float | None = None, parallel: int | None = None) -> dict:
    """Failback: bring the work done on the destination (while it held the work) back here. Newer files win
    (-u), nothing here is deleted, and every file replaced here is kept under a timestamped backup dir.
    since: the failover time; directories with nothing changed there since are skipped (the copy-back used to
    rsync every repo one after the other and crawled). Up to `parallel` (mirror.pull_parallel, 4) at once."""
    if not cfg("dest"):
        return {"ok": False, "error": "mirror.dest is not set"}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = STATE_DIR / f"failback-{stamp}"
    limit = int(cfg("full_repo_max_mb") or 0)
    paths = [expand(sp) for sp in cfg("state_paths") or []]
    try:
        remote_repos = standby_repos()
    except ConnectionError as e:
        return {"ok": False, "error": f"destination unreachable: {e}"[:300]}
    local_full = [r for r in repos() if not (limit and size_mb(r) > limit)]
    targets = sorted({str(p) for p in paths} | set(remote_repos))
    # a large local repo exists there only as wip, never as a tree: never pull a partial tree over it
    targets = [t for t in targets if t in {str(p) for p in paths} or t in remote_repos and
               (Path(t) in local_full or not Path(t).exists())]
    kinds = _classify(targets, since)
    state_set = {str(p) for p in paths}
    skipped = [t for t in targets if kinds.get(t) == "same"]

    def one(t: str) -> dict:
        kind = kinds.get(t, "-")
        if kind == "d?":
            rc0, out0 = _ssh(f"test -d {shlex.quote(dest_path(t))} && echo d || {{ test -e {shlex.quote(dest_path(t))} "
                             f"&& echo f; }}; true", 30)
            kind = out0.strip()
        if kind not in ("d", "f"):
            return {}
        slash = "/" if kind == "d" else ""
        ex = excludes() if kind == "d" else []
        if t in state_set and kind == "d":
            ex += [x for e in cfg("state_exclude") or [] for x in ("--exclude", e)]
        if kind == "d":
            Path(t).mkdir(parents=True, exist_ok=True)
        argv = ["rsync", "-a", "-u", "--backup", f"--backup-dir={backup}{t if kind == 'd' else str(Path(t).parent)}",
                "--itemize-changes", "-e", _rsh(), *ex, source(dest_path(t) + slash), t + slash]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=3600)
            rc = 0 if p.returncode == 24 else p.returncode
        except subprocess.TimeoutExpired:
            rc, p = 124, None
        r: dict = {"t": t}
        if rc == 23 and p is not None:
            # some files couldn't be written (e.g. root-owned build output): everything else came back. One such
            # file used to fail the whole failback, so the workers stayed on the standby for good
            err = " | ".join(ln for ln in p.stderr.splitlines() if ln.strip())[-300:]
            r["partial"] = f"{t}: {err or 'some files or attributes were not transferred (rsync 23)'}"
        elif rc != 0:
            err = ((p.stderr.strip() or p.stdout.strip()) if p else "timeout")[-300:]
            r["failed"] = f"{t}: rsync exit {rc}: {err or '(no output)'}"
            return r
        # '>f.st' = an existing file updated (it went to the backup dir); '>f+++' = new here
        r["replaced"] = sum(1 for ln in p.stdout.splitlines() if ln.startswith(">f") and "+++++" not in ln[:12])
        r["done"] = True
        return r

    from concurrent.futures import ThreadPoolExecutor
    n = max(1, int(parallel or cfg("pull_parallel") or 4))
    todo = [t for t in targets if t not in skipped]
    with ThreadPoolExecutor(max_workers=n) as ex_:
        results = list(ex_.map(one, todo))
    failed = [r["failed"] for r in results if r.get("failed")]
    partial = [r["partial"] for r in results if r.get("partial")]
    replaced = sum(r.get("replaced", 0) for r in results)
    done = [r["t"] for r in results if r.get("done")]
    res = {"ok": not failed, "pulled": len(done), "skipped_unchanged": len(skipped), "replaced": replaced,
           "failed": failed, "partial": partial, "backup_dir": str(backup) if replaced else ""}
    _save("last_pull.json", {**res, "at": time.time()})
    return res


def run_locked() -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "previous pass still running"}
        return run_pass()


WORKER_MARK = "--mcp-config /tmp/aetheris-"     # in the argv of every Claude Code worker Aetheris starts


def worker_pids() -> list[int]:
    """Claude Code processes Aetheris started on this host (its workers), never anything else."""
    out = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            argv = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if WORKER_MARK in argv and "claude" in argv.split(" ", 1)[0]:
            out.append(int(d.name))
    return out


def fence(now: float | None = None) -> dict:
    """Never two copies of a session: when the standby holds the work (its takeover marker names another host),
    or this host has been cut off from it for `fence_after_s` (shorter than the standby's failover delay, so
    this happens first), end the workers Aetheris started here. Their sessions resume on the standby from the
    mirror; whatever they did since the last mirror pass is the loss. Run every ~30 s on the worker host."""
    import signal
    now = now or time.time()
    st = _load("fence.json")
    after = float(cfg("fence_after_s") or 0)
    if not cfg("dest") or after <= 0:
        return {"ok": True, "skipped": "fencing off"}
    if cfg("host_id") and socket.gethostname().lower() != str(cfg("host_id")).lower():
        return {"ok": True, "skipped": "not the worker host (mirror.host_id is another machine)"}
    why = ""
    try:
        other = ""
        for i in range(len(dests())):     # every address of the standby before calling it cut off
            try:
                other = active_elsewhere()
                break
            except ConnectionError:
                if i == len(dests()) - 1 or not next_dest():
                    raise
        st["last_contact"] = now
        if other:
            why = f"{other} holds the work"
    except ConnectionError:
        last = st.get("last_contact") or now
        st.setdefault("last_contact", last)
        # only when failover is on: otherwise nobody takes the work over, and a flaky path must not end it
        if now - last >= after and config.get("workers.standby.host"):
            why = f"cut off from the standby for {int(now - last)} s"
    killed = []
    if why:
        # workers in repos the standby never gets (skip_repos) can't continue there: ending them loses work for
        # nothing, so they keep running here
        # only workers whose repo the standby has can continue there; the rest (skip_repos, directories that are
        # not mirrored git repos) keep running here: ending them would lose their work for nothing
        mirrored = [str(r) for r in repos()]
        for pid in worker_pids():
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = ""
            if not any(cwd == x or cwd.startswith(x + "/") for x in mirrored):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except OSError:
                pass
        if killed:
            st["last_fence"] = {"at": now, "why": why, "pids": killed}
    _save("fence.json", st)
    return {"ok": True, "fenced": killed, "why": why}


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "run":
        if not config.enabled("mirror"):
            print(json.dumps({"ok": True, "skipped": "mirror.enabled is false"}))
            return 0
        res = run_locked()
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if cmd == "fence":
        res = fence() if config.enabled("mirror") else {"ok": True, "skipped": "mirror.enabled is false"}
        if res.get("fenced") or res.get("why"):
            print(json.dumps(res))
        return 0
    if cmd == "pull":
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)     # wait out a running pass
            since = None
            if "--since" in argv:
                try:
                    since = float(argv[argv.index("--since") + 1])
                except (IndexError, ValueError):
                    since = None
            res = pull(since)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if cmd == "status":
        print(json.dumps(_load("status.json"), indent=1))
        return 0
    if cmd == "repos":
        limit = int(cfg("full_repo_max_mb") or 0)
        for r in repos():
            mb = size_mb(r)
            print(f"{mb:>8} MB  {'wip ' if limit and mb > limit else 'full'}  {r}")
        return 0
    print("usage: python -m aetheris.mirror run|pull|fence|status|repos", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
