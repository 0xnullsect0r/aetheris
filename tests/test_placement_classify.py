"""Placement mode classify (aetheris.placement): heavy work on the default host, light work on the light host.

The classifier is pure text/marker logic; mode behaviour and fallbacks run choose() with a scripted fake shell; the
repo flow (clone / fetch / keep newer / tree copy / no remote access) runs the real shell plumbing between "hosts"
that are directories on this machine with their own homes."""
import asyncio
import copy
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import config, db, placement  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
HOME = "/users/ws"          # the default host's home in the fake-shell tests
LHOME = "/users/lt"         # the light host's home


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    saved = copy.deepcopy(config.C.get("workers", {}))
    saved_env = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    os.environ.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    db.kv_set(placement.KV, {})
    placement._LOAD.clear()
    monkeypatch.setattr(placement, "default_host",
                        lambda: placement.Host("main", "u@ws", HOME + "/aetheris", HOME, "Workstation", 20))
    config.C.setdefault("workers", {})["max_load_per_cpu"] = 0.85
    config.C["workers"]["max_mem_percent"] = 85
    yield
    config.C["workers"] = saved
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    db.kv_set(placement.KV, {})
    placement._LOAD.clear()


def setup(mode="classify", hosts=None, **pl):
    config.C["workers"]["hosts"] = hosts if hosts is not None else {
        "lite": {"target": "u@lite", "home": LHOME, "label": "Lightbox", "max_agents": 2}}
    config.C["workers"]["placement"] = {"mode": mode, "balance": False, **pl}   # balance: test_admission.py


class W:
    def __init__(self, wid, cwd, alive=False, status="idle"):
        self.id, self.cwd, self._alive, self.status, self.project = wid, cwd, alive, status, "p"

    def proc_alive(self):
        return self._alive


class M:
    def __init__(self, *ws):
        self.workers = {w.id: w for w in ws}

    def in_repo(self, cwd):
        key = placement.repo_keyer()
        return [w for w in self.workers.values() if key(w.cwd) == key(cwd)]


# ---- the classifier

def test_heavy_words_and_negation():
    hw = placement.heavy_words
    assert hw("Build the release APK and test it on the emulator")[0].startswith("Android SDK/emulator")
    assert any("GPU" in x for x in hw("train it with CUDA"))
    assert any("display" in x for x in hw("take a screenshot of the KWin effect"))
    assert any("Unreal" in x for x in hw("fix the Unreal level")) and any("hardware" in x for x in hw("flash via USB"))
    assert hw("write the research notes and a docs page") == []
    assert hw("a responsive web page for desktop and mobile") == []          # 'desktop' alone is web wording
    assert hw("this needs no GPU at all") == [] and hw("a non-Android backend") == []
    assert hw("Minecraft Paper plugin, build it with gradle") == []         # Gradle for Minecraft is light
    assert hw("gradle build of the app")                                     # without Minecraft words: heavy


def test_owner_words_name_a_host():
    setup()
    oh = placement.owner_host
    assert oh("please do it on the workstation").default
    assert oh("Run it on Workstation, it needs the SDK").default
    assert oh("start it on the lightbox host").id == "lite" and oh("use lite for this").id == "lite"
    assert oh("do not run it on the workstation") is None
    assert oh("the workstation is busy") is None and oh("") is None


def test_repo_markers_parse():
    out = ("exists=1\noverride=heavy\nmarker=./Game.uproject\nmarker=./Content/x.uplugin\nandroid=./app/build.gradle"
           "\nelectron=1\ngpu=requirements.txt\n")
    ov, why = placement.repo_heavy(out)
    assert ov == "heavy"
    assert why[0] == "an Unreal project (Game.uproject)" and "an Unreal plugin (Content/x.uplugin)" in why
    assert "an Android Gradle build (app/build.gradle)" in why and "a desktop (Electron) app" in why
    assert placement.repo_heavy("exists=1\n") == ("", [])


def test_markers_cmd_on_a_real_tree(tmp_path):
    (tmp_path / "mod").mkdir()
    (tmp_path / "mod/build.gradle").write_text("plugins { id 'fabric-loom' }\n")     # a Minecraft mod: light
    out = subprocess.run(["bash", "-c", placement.markers_cmd(str(tmp_path))], capture_output=True, text=True).stdout
    assert placement.repo_heavy(out) == ("", [])
    (tmp_path / "app").mkdir()
    (tmp_path / "app/build.gradle.kts").write_text('plugins { id("com.android.application") }\n')
    (tmp_path / ".aetheris-host").write_text("lite\n")
    out = subprocess.run(["bash", "-c", placement.markers_cmd(str(tmp_path))], capture_output=True, text=True).stdout
    ov, why = placement.repo_heavy(out)
    assert ov == "lite" and why == ["an Android Gradle build (app/build.gradle.kts)"]
    out = subprocess.run(["bash", "-c", placement.markers_cmd(str(tmp_path / "nope"))], capture_output=True,
                         text=True).stdout
    assert out.strip() == "exists=0"


# ---- a scripted fake shell for choose()

class Shell:
    """Hosts by ssh target: present paths with their repo state (inspect kv), markers, readiness, load, remote
    access. git clone/fetch copy the source state; a tree copy (pipe) does too."""

    def __init__(self):
        self.repos = {}           # (target, path) -> inspect dict
        self.markers = {}         # (target, path) -> markers_cmd output lines
        self.down, self.unready, self.no_remote = set(), set(), set()
        self.loads = {}
        self.calls = []
        self.src = None           # (target, path) git clone copies from

    async def run(self, target, cmd, timeout=60):
        self.calls.append((target, cmd))
        if target in self.down:
            return 255, "ssh: connect failed"
        if "echo probe-ok" in cmd:
            return 0, ("" if target in self.unready else "venv-ok\nclaude-ok\n") + "probe-ok\n"
        if cmd == placement.LOAD_CMD:
            l1, cpus, mem = self.loads.get(target, (0.5, 24, 20))
            return 0, f"{l1} 0 0 1/1 1\n{cpus}\n{mem}\n"
        if "git ls-remote" in cmd:
            return 0, "remote-fail\n" if target in self.no_remote else "remote-ok\n"
        if "git clone" in cmd or "git fetch" in cmd:
            part = cmd.split(" && cd ")[1] if "git clone" in cmd else cmd.split("; cd ", 1)[1]
            self.repos[(target, part.split(" && ")[0].strip("'"))] = dict(self.repos[self.src])
            return 0, ""
        m = self._match(target, cmd)
        if m is not None:
            return m
        return 0, ""

    def _match(self, target, cmd):
        for p in self._paths(target):
            if cmd == placement.present_cmd(p):
                st = self.repos.get((target, p))
                return 0, "present\n" if st and st.get("nonempty") else "missing\n"
            if cmd == placement.markers_cmd(p):
                if (target, p) not in self.repos:
                    return 0, "exists=0\n"
                return 0, "exists=1\n" + "".join(x + "\n" for x in self.markers.get((target, p), []))
            if cmd.startswith(f"if ! cd {placement._q(p)} 2>/dev/null"):     # inspect_cmd
                st = self.repos.get((target, p)) or {"exists": 0}
                return 0, "".join(f"{k}={v}\n" for k, v in st.items())
        return None

    def _paths(self, target):
        return {HOME + "/Projects/app", LHOME + "/Projects/app", HOME + "/Projects/new", LHOME + "/Projects/new"}

    async def pipe(self, st, scmd, dt, dcmd, timeout):
        self.calls.append(("pipe", st, dt))
        dst = dcmd.split("mkdir -p ")[1].split(" && ")[0].strip("'")
        self.repos[(dt, dst)] = dict(self.repos[(st, HOME + "/Projects/app")])
        return 0, ""


CLEAN = {"exists": 1, "nonempty": 1, "git": 1, "top": 1, "head": "a" * 40, "branch": "main",
         "upstream": "origin/main", "remote_url": "git@example.com:o/app.git", "dirty": 0, "unpushed": 0,
         "stashes": 0, "fp": "f" * 64}
APP, LAPP, NEW = HOME + "/Projects/app", LHOME + "/Projects/app", HOME + "/Projects/new"


def choose(sh, cwd=APP, requested=None, manager=None, brief="", project="app"):
    audits, told = [], []
    res = asyncio.run(placement.choose(manager or M(), cwd, requested, sh.run, project=project, brief=brief,
                                       tell=lambda k, t: told.append((k, t)), audit=lambda a, d: audits.append(d),
                                       pipe_fn=sh.pipe))
    return res, audits, told


def test_pinned_default_is_unchanged():
    setup(mode="pinned")
    sh = Shell()
    res, audits, _ = choose(sh, brief="write docs")
    assert res.host.default and res.cwd == APP and sh.calls == []
    assert audits == [f"app ({APP}) -> main: placement mode pinned"]
    assert config.DEFAULTS["workers"]["placement"]["mode"] == "pinned"      # the public default stays pinned


def test_light_new_project_goes_to_the_light_host():
    setup()
    sh = Shell()
    (h, cwd), audits, told = choose(sh, cwd=NEW, brief="research Minecraft server plugins and write a summary")
    assert h.id == "lite" and cwd == LHOME + "/Projects/new" and not told
    assert "light: light work" in audits[0] and "a new project" in audits[0]


def test_light_existing_repo_is_cloned_there():
    setup()
    sh = Shell()
    sh.repos[("u@ws", APP)] = dict(CLEAN)
    sh.src = ("u@ws", APP)
    res, audits, told = choose(sh, brief="add a REST endpoint to the backend")
    assert res.host.id == "lite" and res.cwd == LAPP
    assert sh.repos[("u@lite", LAPP)]["head"] == "a" * 40
    assert any("git clone" in c for t, c in sh.calls if t == "u@lite")
    assert "cloned on Lightbox at main aaaaaaaaaaaa" in audits[0]
    assert "you run on Lightbox, not on Workstation" in res.note and ".env" in res.note


def test_heavy_by_repo_files_and_by_words():
    setup()
    sh = Shell()
    sh.repos[("u@ws", APP)] = dict(CLEAN)
    sh.markers[("u@ws", APP)] = ["marker=./Game.uproject"]
    res, audits, _ = choose(sh, brief="fix a typo in the README")
    assert res.host.default and "heavy: the repo has an Unreal project" in audits[0]
    sh.markers.clear()
    res, audits, _ = choose(sh, brief="build the APK and run it on the emulator")
    assert res.host.default and "the task needs Android SDK/emulator" in audits[0]
    assert not any(t == "u@lite" for t, _c in sh.calls)                      # heavy never touches the light host


def test_overrides_config_file_and_owner_words():
    setup(projects={"app": "heavy"})
    sh = Shell()
    sh.repos[("u@ws", APP)] = dict(CLEAN)
    sh.src = ("u@ws", APP)
    res, audits, _ = choose(sh, brief="write docs")
    assert res.host.default and "workers.placement.projects says heavy" in audits[0]
    setup()
    sh.markers[("u@ws", APP)] = ["override=workstation"]
    res, audits, _ = choose(sh, brief="write docs")
    assert res.host.default and ".aetheris-host says workstation" in audits[0]
    res, audits, _ = choose(sh, brief="write docs, run it on the Lightbox host")     # the owner's words win
    assert res.host.id == "lite" and "the owner's words name Lightbox" in audits[0]
    sh.markers.clear()
    res, audits, _ = choose(sh, brief="research only, but run it on the workstation")
    assert res.host.default and "the owner's words name Workstation" in audits[0]


def test_fallbacks_unreachable_unready_full_loaded():
    setup()
    sh = Shell()
    sh.down.add("u@lite")
    res, audits, _ = choose(sh, cwd=NEW, brief="write docs")
    assert res.host.default and "fallback to Workstation" in audits[0] and "isn't answering" in audits[0]
    sh.down.clear()
    sh.unready.add("u@lite")
    res, audits, _ = choose(sh, cwd=NEW, brief="write docs")
    assert res.host.default and "no Aetheris checkout" in audits[0]
    sh.unready.clear()
    busy = [W(f"wl{i}", f"{LHOME}/Projects/o{i}", alive=True) for i in range(2)]
    for w in busy:
        placement.assign(w.id, "lite")
    res, audits, _ = choose(sh, cwd=NEW, brief="write docs", manager=M(*busy))
    assert res.host.id == "lite"          # a slot count never refuses a host with room (load/memory admission)
    placement._LOAD.clear()
    sh.loads["u@lite"] = (40.0, 24, 20)
    res, audits, _ = choose(sh, cwd=NEW, brief="write docs")
    assert res.host.default and "loaded" in audits[0]


def test_no_github_access_falls_back_and_tells_the_owner_once():
    setup()
    sh = Shell()
    sh.repos[("u@ws", APP)] = dict(CLEAN)
    sh.no_remote.add("u@lite")
    res, audits, told = choose(sh, brief="write docs")
    assert res.host.default and "no GitHub access there yet" in audits[0]
    assert told and told[0][0] == "placement-git-access:lite" and "Set up GitHub access on Lightbox" in told[0][1]
    assert ("u@lite", LAPP) not in sh.repos                                   # nothing was cloned
    # named explicitly: an error instead of a silent fallback
    with pytest.raises(placement.PlacementError, match="no GitHub access"):
        choose(sh, requested="lite", brief="write docs")


def test_uncommitted_work_stays_on_the_workstation_unless_the_owner_names_the_host():
    setup()
    sh = Shell()
    sh.repos[("u@ws", APP)] = {**CLEAN, "dirty": 3}
    res, audits, _ = choose(sh, brief="write docs")
    assert res.host.default and "3 uncommitted change(s)" in audits[0] and "fallback" in audits[0]
    res, audits, _ = choose(sh, brief="write docs on the lightbox")
    assert res.host.id == "lite" and ("pipe", "u@ws", "u@lite") in sh.calls
    assert "copied from Workstation as it is" in audits[0]


def test_repo_only_on_the_light_host():
    setup()
    sh = Shell()
    sh.repos[("u@lite", LAPP)] = dict(CLEAN)
    res, audits, _ = choose(sh, brief="write docs")
    assert res.host.id == "lite" and "the repo is on Lightbox already" in audits[0]
    sh.markers[("u@lite", LAPP)] = ["marker=./x.blend"]                    # heavy, but the repo isn't on the ws
    with pytest.raises(placement.PlacementError, match="only on Lightbox"):
        choose(sh, brief="write docs")


def test_running_agents_are_not_moved_and_pin_the_repo():
    setup()
    sh = Shell()
    sh.repos[("u@ws", APP)] = dict(CLEAN)
    old = W("wo001", APP)                                   # an open agent on the workstation in this repo
    res, audits, _ = choose(sh, brief="write docs", manager=M(old))
    assert res.host.default and "wo001 already works in this repo" in audits[0]
    assert placement.host_id(old) == "main" and sh.calls == []
    lt = W("wo002", LAPP)                                   # one on the light host (other home) pins it there
    placement.assign(lt.id, "lite")
    res, _, _ = choose(sh, brief="build the APK", manager=M(lt))
    assert res.host.id == "lite" and res.cwd == LAPP


def test_repo_keyer_maps_homes():
    setup()
    key = placement.repo_keyer()
    assert key(LAPP) == APP and key(APP) == APP and key("/srv/x") == "/srv/x"
    assert key(LHOME + "x/y") == LHOME + "x/y"


def test_light_host_choice():
    setup(hosts={"a": {"target": "u@a", "home": "/users/a", "auto": False},
                 "b": {"target": "u@b", "home": "/users/b"}})
    assert placement.light_host().id == "b"                  # the first enabled auto host
    config.C["workers"]["placement"]["light_host"] = "a"
    assert placement.light_host().id == "a"
    config.C["workers"]["placement"]["light_host"] = "main"
    assert placement.light_host() is None
    assert placement.mode() == "classify"


# ---- the repo flow with real shells

def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def rig(tmp_path):
    src = placement.Host("ws", "", str(tmp_path / "hw/aetheris"), str(tmp_path / "hw"), "WS", 20)
    dst = placement.Host("lt", "", str(tmp_path / "hl/aetheris"), str(tmp_path / "hl"), "LT", 3)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=GIT_ENV)
    repo = tmp_path / "hw/Projects/app"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("print(1)\n")
    (repo / ".env").write_text("SECRET=1\n")
    (repo / ".gitignore").write_text(".env\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "one")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "-u", "origin", "main")
    config.C["workers"]["placement"] = {"mode": "classify", "tree_exclude": ["node_modules"]}

    class R:
        pass
    r = R()
    r.src, r.dst, r.repo, r.origin, r.dpath = src, dst, repo, origin, tmp_path / "hl/Projects/app"
    r.told = []
    r.place = lambda forced=False: asyncio.run(placement.place_light(
        placement.sh, placement.pipe, src, dst, str(repo), forced, lambda k, t: r.told.append(k)))
    return r


def test_clone_then_fetch_then_keep_newer(rig):
    why, note = rig.place()
    assert why is None and "cloned on LT at main" in note
    assert git(rig.dpath, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "HEAD")
    assert git(rig.dpath, "rev-parse", "--abbrev-ref", "@{u}").strip() == "origin/main"
    assert not (rig.dpath / ".env").exists()                                 # gitignored files aren't cloned
    why, note = rig.place()
    assert why is None and "already at" in note
    (rig.repo / "app.py").write_text("print(2)\n")                          # the workstation moves ahead (pushed)
    git(rig.repo, "commit", "-qam", "two")
    git(rig.repo, "push", "-q")
    why, note = rig.place()
    assert why is None and "fetched on LT" in note
    assert (rig.dpath / "app.py").read_text() == "print(2)\n"
    (rig.dpath / "b.py").write_text("x\n")                                  # the light copy moves ahead (pushed)
    git(rig.dpath, "add", ".")
    git(rig.dpath, "commit", "-qm", "three")
    git(rig.dpath, "push", "-q")
    why, note = rig.place()
    assert why is None and "newer commits on main" in note and (rig.dpath / "b.py").exists()


def test_refusals_keep_both_copies(rig):
    (rig.repo / "app.py").write_text("dirty\n")
    why, _ = rig.place()
    assert "1 uncommitted change(s)" in why and not rig.dpath.exists()
    why, note = rig.place(forced=True)                                       # the owner named the host
    assert why is None and "copied from WS as it is" in note
    assert (rig.dpath / "app.py").read_text() == "dirty\n" and (rig.dpath / ".env").exists()
    git(rig.repo, "checkout", "app.py")
    (rig.dpath / "app.py").write_text("their own work\n")
    why, _ = rig.place()
    assert "its own uncommitted" in why and (rig.dpath / "app.py").read_text() == "their own work\n"


def test_no_remote_access_cleans_nothing_and_tells(rig):
    git(rig.repo, "remote", "set-url", "origin", str(rig.origin) + "-missing")
    git(rig.repo, "update-ref", "refs/remotes/origin/main", "HEAD")          # still counts as pushed
    why, _ = rig.place()
    assert "can't read the repo's remote" in why and rig.told == ["placement-git-access:lt"]
    assert not rig.dpath.exists()


def test_no_remote_and_plain_directories_are_tree_copied(rig):
    git(rig.repo, "remote", "remove", "origin")
    why, note = rig.place()
    assert why is None and "no git remote: the whole tree was copied" in note
    assert git(rig.dpath, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "HEAD")
    why, note = rig.place()                                                  # same copy already there
    assert why is None and "already the same" in note
    (rig.repo / "new.txt").write_text("n\n")
    git(rig.repo, "add", ".")
    git(rig.repo, "commit", "-qm", "n")
    why, _ = rig.place()
    assert "already holds a different copy" in why
