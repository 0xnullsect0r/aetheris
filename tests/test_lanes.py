"""aetheris.lanes: heavy-process lanes (classification, ownership, caps, SIGSTOP/SIGCONT queueing, the PATH shim).

Fakes for everything that decides (a fake host: processes, cgroups, environments, moves and signals recorded), and
one REAL run on this machine with throwaway processes only: a copy of `sleep` named zzfake-emulator, started through
the shim under the test wid zzlane and inside a throwaway agent unit aetheris-agent-zzlane-<n>, a test-only lane
"zzemu" (cap 1). The real enforcer pass is restricted to zz* wids (lanes.Enforcer refuses anything else under
pytest), so no real agent's job and none of the owner's processes is ever moved or signalled."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import config, lanes  # noqa: E402
from aetheris.lanes import Proc  # noqa: E402

U = "/user.slice/user-1000.slice/user@1000.service"
AG = U + "/aetheris.slice/aetheris-agents.slice/aetheris-agent-{w}-17.service"
APP = U + "/app.slice/{u}"


def L():
    return lanes.lanes_of(config.DEFAULTS["lanes"])


def cfg(**kw):
    c = json.loads(json.dumps(config.DEFAULTS["lanes"]))
    c.update(kw)
    return c


# ---------- config and classification

def test_defaults_parse_to_the_briefed_caps():
    ls = {ln.name: ln for ln in L()}
    assert {n: ls[n].cap for n in ls} == {"emulator": 1, "unreal": 1, "blender": 1, "gradle": 2, "java_server": 1,
                                         "browser": 2}
    assert ls["unreal"].group == ls["blender"].group == "3d" and lanes.groups_of(config.DEFAULTS["lanes"]) == {"3d": 1}
    assert not ls["gradle"].queue and not ls["browser"].queue and ls["emulator"].queue
    assert not ls["gradle"].bind and ls["emulator"].bind
    assert ls["emulator"].slice == "aetheris-lane-emulator.slice"
    assert ls["java_server"].slice == "aetheris-lane-java_server.slice"
    assert lanes.sname("java-server") == "java_server"        # a '-' would nest the slice a level deeper
    assert ls["emulator"].props == {"MemoryHigh": "12G", "MemoryMax": "16G"}


def test_override_file_merges_per_lane(tmp_path, monkeypatch):
    f = tmp_path / "lanes.json"
    f.write_text(json.dumps({"lanes": {"emulator": {"cap": 2}}, "interval_s": 5}))
    monkeypatch.setattr(lanes, "OVERRIDE_FILE", f)
    c = lanes.load_config(config.DEFAULTS["lanes"])
    assert c["interval_s"] == 5 and c["lanes"]["emulator"]["cap"] == 2
    assert c["lanes"]["emulator"]["match"] == config.DEFAULTS["lanes"]["lanes"]["emulator"]["match"]
    f.write_text("{broken")
    assert lanes.load_config({"enabled": True}) == {"enabled": True}


@pytest.mark.parametrize("argv,comm,want", [
    (["/home/user/Android/Sdk/emulator/emulator", "-avd", "a"], "emulator", ("emulator", False)),
    (["/sdk/emulator/qemu/linux-x86_64/qemu-system-x86_64-headless", "-x"], "qemu-system-x86", ("emulator", False)),
    (["/sdk/emulator/netsimd", "-s"], "netsimd", ("emulator", True)),
    (["/opt/UE_5.8.4/Engine/Binaries/Linux/UnrealEditor", "/p/G.uproject"], "UnrealEditor", ("unreal", False)),
    (["/home/user/Tools/blender-5/blender", "--background"], "blender", ("blender", False)),
    (["/usr/lib/jvm/j21/bin/java", "-cp", "g.jar", "org.gradle.launcher.daemon.bootstrap.GradleDaemon", "8.10"],
     "java", ("gradle", False)),
    (["java", "-Xmx1500M", "-jar", "server.jar", "nogui"], "java", ("java_server", False)),
    (["java", "-jar", "/srv/mc/minecraft_server.1.21.jar"], "java", ("java_server", False)),
    (["/opt/brave.com/brave/brave", "--headless"], "brave", ("browser", False)),
    (["/home/user/.cache/ms-playwright/chromium-1/chrome-linux/headless_shell", "--x"], "headless_shell",
     ("browser", False)),
    (["python3", "scripts/blender/build_kit.py"], "python3", None),
    (["java", "-cp", "w.jar", "org.gradle.wrapper.GradleWrapperMain", "build"], "java", None),   # the client
    (["/bin/bash", "/p/scripts/ue_editor_python.sh", "x.py"], "bash", None),
    (["flock", "/tmp/game-blender.lock", "scripts/build.sh"], "flock", None),
])
def test_classify(argv, comm, want):
    got = lanes.classify(L(), argv, comm)
    assert (got[0].name, got[1]) == want if want else got is None


def test_classify_cmd_looks_inside_wrappers():
    ls = L()
    assert lanes.classify_cmd(ls, ["/bin/sh", "-c", "/sdk/emulator/emulator -avd e -port 5640 >/tmp/l 2>&1"]).name \
        == "emulator"
    assert lanes.classify_cmd(ls, ["env", "A=1", "/t/blender", "-b"]).name == "blender"
    assert lanes.classify_cmd(ls, ["flock", "/tmp/game-blender.lock", "scripts/build.sh"]) is None
    assert lanes.classify_cmd(ls, ["/sdk/netsimd"]) is None           # a companion alone is no lane of its own
    assert lanes.classify_cmd(ls, ["java", "-jar", "server.jar"]).name == "java_server"


# ---------- the systemd-run shim (pure rewrite)

def test_rewrite_forces_lane_slice_tag_unit_and_binding():
    out, lane, unit = lanes.rewrite_run(
        ["--user", "--slice=app.slice", "--slice-inherit", "-p", "Slice=x.slice", "-E", "AETHERIS_WORKER_ID=evil",
         "--collect", "/sdk/emulator/emulator", "-avd", "a", "--slice=kept"], "w12", L(),
        "aetheris-agent-w12-1.service", rand="abc")
    assert lane.name == "emulator" and unit == "aetheris-job-w12-emulator-abc"
    i = out.index("--")
    opts, cmd = out[:i], out[i + 1:]
    assert cmd == ["/sdk/emulator/emulator", "-avd", "a", "--slice=kept"]          # the command is untouched
    assert "--slice=app.slice" not in opts and "--slice-inherit" not in opts and "Slice=x.slice" not in opts
    assert "AETHERIS_WORKER_ID=evil" not in opts
    assert opts.count("--slice=aetheris-lane-emulator.slice") == 1
    assert "--setenv=AETHERIS_WORKER_ID=w12" in opts and "--unit=aetheris-job-w12-emulator-abc" in opts
    assert "--property=BindsTo=aetheris-agent-w12-1.service" in opts and "--collect" in opts


def test_rewrite_light_work_keeps_its_unit_and_goes_to_the_agents_slice():
    out, lane, unit = lanes.rewrite_run(["--user", "-qG", "-u", "soak", "--scope", "make", "test"], "w1", L(),
                                        "aetheris-agent-w1-1.service")
    assert lane is None and unit == "soak"
    assert out[:4] == ["--user", "-qG", "-u", "soak"] and "--slice=aetheris-agents.slice" in out
    assert not any(a.startswith("--unit=") for a in out) and out[-3:] == ["--", "make", "test"]


def test_rewrite_short_bundles_and_attached_values():
    out, lane, _ = lanes.rewrite_run(["--user", "-pMemoryMax=1G", "-Ep", "--uni=x", "--on-active=5", "blender"],
                                     "w1", L(), "aetheris-agent-w1-1.service")
    assert lane.name == "blender" and "-pMemoryMax=1G" in out and "--uni=x" in out
    assert not any("BindsTo" in a for a in out)                         # a timer: never bound
    assert out[out.index("--") + 1:] == ["blender"]


def test_rewrite_passes_through_system_remote_and_keep():
    for args in (["--scope", "blender"], ["--user", "-H", "box", "blender"], ["--user", "--version"]):
        assert lanes.rewrite_run(args, "w1", L(), "u.service")[0] == args
    out, _, _ = lanes.rewrite_run(["--user", "blender"], "w1", L(), "aetheris-agent-w1-1.service", keep=True)
    assert not any("BindsTo" in a for a in out)
    out, lane, _ = lanes.rewrite_run(["--user", "blender"], "w1", [], "", enabled=False)   # lanes off: agents slice
    assert lane is None and "--slice=aetheris-agents.slice" in out


def test_install_shim_and_path(tmp_path):
    d = lanes.install_shim("/py/bin/python", "/src/ae", tmp_path / "bin")
    for name in ("systemd-run", "systemctl"):
        t = (d / name).read_text()
        assert os.access(d / name, os.X_OK) and "aetheris.lanes" in t and "PYTHONPATH=/src/ae" in t
        assert 'exec "$REAL" "$@"' in t and "AETHERIS_WORKER_ID" in t
        real = t.split("REAL=", 1)[1].split("\n", 1)[0]
        assert str(d) not in real                                       # never itself
    assert lanes.shim_path("/a:/b", d) == f"{d}:/a:/b" and lanes.shim_path(f"{d}:/a", d) == f"{d}:/a"


def test_shim_without_a_worker_id_is_the_real_program(tmp_path):
    d = lanes.install_shim(sys.executable, str(Path(lanes.__file__).resolve().parents[1]), tmp_path / "bin")
    env = {k: v for k, v in os.environ.items() if k != "AETHERIS_WORKER_ID"}
    r = subprocess.run([str(d / "systemd-run"), "--version"], capture_output=True, text=True, env=env, timeout=30)
    if shutil.which("systemd-run"):
        assert r.returncode == 0 and "systemd" in r.stdout


def test_ensure_slices_writes_refreshes_and_removes(tmp_path):
    calls = []
    run = lambda argv, **kw: calls.append(argv)   # noqa: E731
    c = cfg()
    assert lanes.ensure_slices(c, run=run, unit_dir=tmp_path) is True
    t = (tmp_path / "aetheris-lane-emulator.slice").read_text()
    assert "MemoryMax=16G" in t and "[Slice]" in t and t.startswith(lanes.HEADER)
    assert "CPUWeight=10" in (tmp_path / "aetheris-lane.slice").read_text()
    assert calls == [["systemctl", "--user", "daemon-reload"]]
    assert lanes.ensure_slices(c, run=run, unit_dir=tmp_path) is False and len(calls) == 1
    (tmp_path / "aetheris-lane-mine.slice").write_text("[Slice]\n")             # not ours: kept
    del c["lanes"]["browser"]
    assert lanes.ensure_slices(c, run=run, unit_dir=tmp_path) is True
    assert not (tmp_path / "aetheris-lane-browser.slice").exists() and (tmp_path / "aetheris-lane-mine.slice").exists()


# ---------- the fake host

class Fake:
    def __init__(self):
        self.p: dict[int, Proc] = {}
        self.moves, self.attaches, self.sigs = [], [], []
        self.units = {}
        self.reg = {}
        self.t = 1000.0
        self.fail = ""

    def add(self, pid, ppid, argv, cg, env="", start=None, cpu=0, comm=None):
        self.p[pid] = Proc(pid, ppid, comm or os.path.basename(argv[0])[:15], argv, start or pid, "S", cpu, cg, env)
        return self.p[pid]

    def procs(self):
        return {k: Proc(v.pid, v.ppid, v.comm, v.argv, v.start, v.state, v.cpu, v.cg, v.env) for k, v in self.p.items()}

    def cgroup(self, p):
        if p.cg is None:
            p.cg = self.p[p.pid].cg
        return p.cg

    def envwid(self, p):
        return p.env or ""

    def start_scope(self, name, slice_, pids, desc, bind=""):
        if self.fail:
            return self.fail
        self.moves.append((name, slice_, sorted(pids), bind))
        for q in pids:
            self.p[q].cg = f"{U}/aetheris.slice/aetheris-lane.slice/{slice_}/{name}"
        return None

    def attach(self, unit, pids):
        self.attaches.append((unit, sorted(pids)))
        return None

    def signal(self, pid, sig):
        if pid not in self.p:
            return False
        self.sigs.append((pid, sig))
        self.p[pid].state = "T" if sig == signal.SIGSTOP else ("S" if sig == signal.SIGCONT else self.p[pid].state)
        return True

    def alive_start(self, pid):
        return self.p[pid].start if pid in self.p else 0

    def agent_unit(self, wid):
        return self.units.get(wid, "")

    def registry(self):
        return dict(self.reg)

    def now(self):
        return self.t


def emu(h, pid, wid=None, cg=None, start=None):
    """An emulator with its qemu child (one job)."""
    h.add(pid, 1, ["/sdk/emulator/emulator", "-avd", f"a{pid}"], cg or APP.format(u=f"run-p{pid}-i1.scope"),
          env=wid or "", start=start)
    h.add(pid + 1, pid, ["/sdk/emulator/qemu/qemu-system-x86_64-headless"], cg or APP.format(u=f"run-p{pid}-i1.scope"),
          env=wid or "", start=(start or pid) + 1)


def enf(h, tmp_path, logs=None):
    return lanes.Enforcer(h, tmp_path, log=(logs.append if logs is not None else (lambda s: None)),
                          ensure=lambda c: False)


def stopped(h):
    return {p for p, v in h.p.items() if v.state == "T"}


# ---------- ownership and jobs

def test_owner_rules():
    h = Fake()
    h.add(10, 1, ["x"], APP.format(u="a.scope"), env="w1")
    h.add(11, 1, ["x"], AG.format(w="w2"))
    h.add(12, 1, ["x"], U + "/aetheris.slice/aetheris-lane.slice/aetheris-lane-emulator.slice/"
                             "aetheris-job-w3-emulator-12.scope")
    h.add(13, 1, ["x"], APP.format(u="soak-emu.service"))
    h.add(14, 1, ["x"], APP.format(u="run-p10-i5.scope"))            # its run-p pid is w1's
    h.add(15, 11, ["x"], APP.format(u="other.scope"))                 # its parent is in w2's unit
    h.add(16, 1, ["UnrealEditor"], APP.format(u="app-ue.scope"))      # the owner's own: unknown
    h.add(17, 1, ["x"], APP.format(u="run-p16-i5.scope"))
    procs = h.procs()
    own = lambda pid, reg={}: lanes.owner(h, procs, pid, reg)   # noqa: E731
    assert [own(p) for p in (10, 11, 12, 13, 14, 15, 16, 17)] == ["w1", "w2", "w3", None, "w1", "w2", None, None]
    assert own(13, {"soak-emu.service": "w4"}) == "w4"


def test_find_jobs_one_emulator_per_tree_and_companions():
    h = Fake()
    emu(h, 100, "w1")
    h.add(102, 101, ["/sdk/emulator/netsimd"], APP.format(u="run-p100-i1.scope"), env="w1")   # under qemu: same job
    h.add(200, 1, ["/sdk/emulator/netsimd"], APP.format(u="x.scope"), env="w1")               # alone: a companion
    h.add(300, 1, ["java", "org.gradle.launcher.daemon.bootstrap.GradleDaemon"], AG.format(w="w2"))
    h.add(301, 300, ["java", "worker.org.gradle.process.internal.worker.GradleWorkerMain"], AG.format(w="w2"))
    jobs = lanes.find_jobs(h, h.procs(), L(), {})
    by = {j.root: j for j in jobs}
    assert set(by) == {100, 200, 300}
    assert sorted(by[100].pids) == [100, 101, 102] and not by[100].companion and by[100].lane.name == "emulator"
    assert by[200].companion and by[300].wid == "w2" and sorted(by[300].pids) == [300, 301]


# ---------- the enforcer (fakes)

def test_moves_agent_jobs_into_their_lane_bound_to_the_agent(tmp_path):
    h = Fake()
    h.units["w1"] = "aetheris-agent-w1-9.service"
    emu(h, 100, "w1")
    h.add(300, 1, ["java", "org.gradle.launcher.daemon.bootstrap.GradleDaemon"], AG.format(w="w2"))
    h.add(400, 1, ["/opt/brave.com/brave/brave"], APP.format(u="app-brave.scope"))           # the owner's Brave
    e = enf(h, tmp_path)
    e.step(cfg())
    assert ("aetheris-job-w1-emulator-100.scope", "aetheris-lane-emulator.slice", [100, 101],
            "aetheris-agent-w1-9.service") in h.moves
    assert ("aetheris-job-w2-gradle-300.scope", "aetheris-lane-gradle.slice", [300], "") in h.moves   # gradle unbound
    assert not any(400 in m[2] for m in h.moves) and not h.sigs
    n = len(h.moves)
    e.step(cfg())
    assert len(h.moves) == n                                           # in the lane now: never moved twice


def test_stragglers_follow_into_the_delegated_scope(tmp_path):
    h = Fake()
    emu(h, 100, "w1", cg=AG.format(w="w1"))
    e = enf(h, tmp_path)
    e.step(cfg())
    h.add(105, 100, ["/sdk/emulator/crashpad"], AG.format(w="w1"), env="w1")   # forked meanwhile, left behind
    e.step(cfg())
    assert h.attaches == [("aetheris-job-w1-emulator-100.scope", [105])]


def test_over_cap_newest_stopped_then_resumed_when_a_slot_frees(tmp_path):
    h = Fake()
    logs = []
    emu(h, 100, "w1", start=100)
    emu(h, 200, "w2", start=200)
    emu(h, 300, None, start=50)                                        # the owner's own: never counted or touched
    e = enf(h, tmp_path, logs)
    st = e.step(cfg())
    assert stopped(h) == {200, 201}
    lane = st["lanes"]["emulator"]
    assert [r["wid"] for r in lane["running"]] == ["w1"] and [r["wid"] for r in lane["queued"]] == ["w2"]
    assert lane["foreign"] == 1 and any("queued emulator job of w2" in x for x in logs)
    assert json.loads((tmp_path / "state.json").read_text())["lanes"]["emulator"]["queued"][0]["pid"] == 200
    e.step(cfg())
    assert stopped(h) == {200, 201}                                     # stays queued, w1 keeps running
    del h.p[100], h.p[101]                                              # w1's emulator ends
    st = e.step(cfg())
    assert stopped(h) == set() and [r["wid"] for r in st["lanes"]["emulator"]["running"]] == ["w2"]
    assert any("resumed emulator job of w2" in x for x in logs) and not e.queued
    assert all(p not in (300, 301) for p, _ in h.sigs)


def test_shared_group_cap_and_forked_children_are_stopped_too(tmp_path):
    h = Fake()
    h.add(10, 1, ["/t/blender", "-b"], APP.format(u="run-p10-i1.scope"), env="w1", start=10)
    h.add(20, 1, ["/ue/UnrealEditor", "p"], APP.format(u="run-p20-i1.scope"), env="w2", start=20)
    e = enf(h, tmp_path)
    st = e.step(cfg())
    assert stopped(h) == {20} and st["lanes"]["unreal"]["queued"][0]["wid"] == "w2"
    h.add(21, 20, ["ShaderCompileWorker"], h.p[20].cg, env="w2", start=21)
    e.step(cfg())
    assert stopped(h) == {20, 21}


def test_queue_off_lanes_report_over_cap_and_never_stop(tmp_path):
    h = Fake()
    logs = []
    for i, w in enumerate(("w1", "w2", "w3")):
        h.add(10 + i, 1, ["java", "x.GradleDaemon"], AG.format(w=w), start=10 + i)
    st = enf(h, tmp_path, logs).step(cfg())
    assert not h.sigs and [r["wid"] for r in st["lanes"]["gradle"]["over_cap"]] == ["w3"]
    assert sum("over cap" in x for x in logs) == 1


def test_an_idle_job_lends_its_slot(tmp_path):
    h = Fake()
    emu(h, 100, "w1", start=100)
    e = enf(h, tmp_path)
    c = cfg(idle_cpu_percent=3, idle_s=60)
    e.step(c)
    for _ in range(3):                                                   # no CPU for 90 s
        h.t += 30
        e.step(c)
    emu(h, 200, "w2", start=200)
    h.p[200].cpu = 0
    e.step(c)
    assert stopped(h) == set()                                           # w1 idle: w2 runs at once


def test_a_resumed_job_is_not_taken_for_idle(tmp_path):
    h = Fake()
    emu(h, 100, "w1", start=100)
    emu(h, 200, "w2", start=200)
    e = enf(h, tmp_path)
    c = cfg(idle_cpu_percent=3, idle_s=60)
    for _ in range(5):                                                   # w2 queued (no CPU) for 150 s; w1 busy
        h.p[100].cpu += 3000
        e.step(c)
        h.t += 30
    assert stopped(h) == {200, 201}
    del h.p[100], h.p[101]
    e.step(c)                                                            # w2 resumed
    emu(h, 300, "w3", start=300)
    e.step(c)
    assert stopped(h) == {300, 301}                                      # w2 holds the slot, w3 waits


def test_disabled_and_restart_resume_what_was_stopped(tmp_path):
    h = Fake()
    emu(h, 100, "w1", start=100)
    emu(h, 200, "w2", start=200)
    e = enf(h, tmp_path)
    e.step(cfg())
    assert stopped(h) == {200, 201}
    e2 = enf(h, tmp_path)                                                 # a restart: the record survives
    assert set(e2.queued) == {"200:200"}
    del h.p[100], h.p[101]
    e2.step(cfg())
    assert stopped(h) == set()
    e2.step(cfg())
    emu(h, 300, "w3", start=300)
    e2.step(cfg())
    assert stopped(h) == {300, 301}
    st = e2.step(cfg(enabled=False))
    assert stopped(h) == set() and st == {**st, "enabled": False, "stopped": {}}


def test_queue_off_globally_and_failed_moves_are_logged(tmp_path):
    h = Fake()
    logs = []
    emu(h, 100, "w1", start=100)
    emu(h, 200, "w2", start=200)
    h.fail = "Access denied"
    enf(h, tmp_path, logs).step(cfg(queue=False))
    assert not h.sigs and any("could not move emulator job of w1" in x and "Access denied" in x for x in logs)


def test_real_host_enforcer_refused_under_tests_without_a_zz_filter(tmp_path):
    with pytest.raises(RuntimeError):
        lanes.Enforcer(lanes.Host(), tmp_path)
    with pytest.raises(RuntimeError):
        lanes.Enforcer(lanes.Host(), tmp_path, only=lambda w: True)
    lanes.Enforcer(lanes.Host(), tmp_path, only=lambda w: w.startswith("zz"))


def test_registry_keeps_only_the_same_invocation(tmp_path, monkeypatch):
    monkeypatch.setattr(lanes, "STATE_DIR", tmp_path)
    lanes.record_unit("a.service", "w1", "inv1", "systemctl")
    lanes.record_unit("b.service", "w2", "inv2", "systemctl")
    lanes.record_unit("c.service", "w3", "inv3", "systemctl")
    cur = {"a.service": "inv1", "b.service": "other", "c.service": ""}
    assert lanes.load_registry(lambda us: cur) == {"a.service": "w1"}
    assert sorted(p.name for p in (tmp_path / "units").iterdir()) == ["a.service.json", "b.service.json"]


# ---------- REAL: throwaway processes on this machine (zz* wids only)

def _user_systemd() -> bool:
    if not all(shutil.which(x) for x in ("systemd-run", "systemctl", "busctl")):
        return False
    return subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                          timeout=10).stdout.strip() in ("running", "degraded")


def _cg(pid):
    try:
        return Path(f"/proc/{pid}/cgroup").read_text().strip().split("::", 1)[1]
    except OSError:
        return ""


def _state(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return "gone"


def _pids_of(name):
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if (d / "cmdline").read_bytes().split(b"\0")[0].endswith(name.encode()) and _state(int(d.name)) != "Z":
                    out.append(int(d.name))
            except OSError:
                pass
    return sorted(out)


def _with(arg):
    """The zzfake-emulator processes started with this argument."""
    out = []
    for p in _pids_of("zzfake-emulator"):
        try:
            if Path(f"/proc/{p}/cmdline").read_bytes().split(b"\0")[1:2] == [arg.encode()]:
                out.append(p)
        except OSError:
            pass
    return out


def _wait(fn, t=10.0):
    t0 = time.time()
    while time.time() - t0 < t:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    return fn()


def _fake_sleeper(path: Path) -> Path:
    """A sleeping program whose own name is `path` (argv[0] = it, argv[1] = seconds). A renamed copy of sleep, unless
    sleep is a multicall binary that goes by its name (uutils coreutils, e.g. on Ubuntu 26.04): then a tiny C one."""
    shutil.copy("/usr/bin/sleep" if os.path.exists("/usr/bin/sleep") else shutil.which("sleep"), path)
    if subprocess.run([str(path), "0"], capture_output=True, timeout=10).returncode == 0:
        return path
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("sleep is a multicall binary and no C compiler is available for a fake emulator")
    src = path.with_suffix(".c")
    src.write_text("#include <stdlib.h>\n#include <unistd.h>\nint main(int c, char **v) "
                   "{ sleep(c > 1 ? atoi(v[1]) : 1); return 0; }\n")
    path.unlink()
    subprocess.run([cc, "-O1", "-o", str(path), str(src)], check=True, capture_output=True, timeout=60)
    return path


def _lanes_capable() -> bool:
    """A user systemd whose manager has the cpu and memory controllers delegated (lane slices need them). CI runners
    often have a user systemd without delegation: the moves can't happen there."""
    if not _user_systemd():
        return False
    uid = os.getuid()
    f = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.controllers")
    try:
        ctl = f.read_text().split()
    except OSError:
        return False
    return "cpu" in ctl and "memory" in ctl


@pytest.mark.skipif(not _lanes_capable(), reason="needs a user systemd with cpu+memory delegated (lane slices)")
def test_real_shim_lane_move_queue_resume_bind_and_stop_all(tmp_path, monkeypatch):
    from aetheris import procscan
    import asyncio
    n = os.getpid()
    fake = _fake_sleeper(tmp_path / "zzfake-emulator")
    over = tmp_path / "lanes.json"
    test_lane = {"cap": 1, "match": ["zzfake-emulator"], "memory_max": "256M", "cpu_weight": 5}
    over.write_text(json.dumps({"lanes": {"zzemu": test_lane}}))
    agent = f"aetheris-agent-zzlane-{n}"
    root = str(Path(lanes.__file__).resolve().parents[1])
    shim = lanes.install_shim(sys.executable, root, tmp_path / "bin")
    env = {**{k: v for k, v in os.environ.items() if k not in ("AETHERIS_WORKER_ID", "PYTHONPATH")},
           "AETHERIS_WORKER_ID": "zzlane", "AETHERIS_LANES_FILE": str(over), "AETHERIS_LANES_DIR": str(tmp_path / "st"),
           "AETHERIS_SYSTEMD_USER_DIR": str(tmp_path / "units"), "AETHERIS_DATA": str(tmp_path / "data"),
           "PATH": lanes.shim_path(os.environ.get("PATH", ""), shim)}
    units = [agent + ".service"]
    try:
        # 1. through the shim: a heavy job lands in its lane, tagged, under a job unit name
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--slice=app.slice", str(fake), "301"],
                           env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        first = _wait(lambda: _with("301"))
        assert len(first) == 1
        a = first[0]
        assert "/aetheris-lane.slice/aetheris-lane-zzemu.slice/aetheris-job-zzlane-zzemu-" in _cg(a), _cg(a)
        assert b"AETHERIS_WORKER_ID=zzlane" in Path(f"/proc/{a}/environ").read_bytes()
        units.append(lanes.unit_of(_cg(a)))
        # 2. inside a throwaway agent unit, started plainly (as an agent's shell would): the enforcer moves it
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={agent}", "/bin/sh", "-c",
                            f"{fake} 302 & exec sleep 300"], capture_output=True, text=True, timeout=60,
                           env={k: v for k, v in os.environ.items() if k != "AETHERIS_WORKER_ID"})
        assert r.returncode == 0, r.stderr
        b = _wait(lambda: _with("302"))[0]
        assert agent in _cg(b)
        # 3. a foreign one (no tag, its own scope, the real systemd-run): never moved, never stopped
        fscope = f"zzforeign-{n}"
        subprocess.Popen(["systemd-run", "--user", "--quiet", "--scope", f"--unit={fscope}", str(fake), "303"],
                         env={k: v for k, v in os.environ.items() if k != "AETHERIS_WORKER_ID"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        units.append(fscope + ".scope")
        c = _wait(lambda: _with("303"))[0]
        fcg = _cg(c)
        c_cfg = {"enabled": True, "move": True, "queue": True, "bind_to_agent": True, "groups": {},
                 "lanes": {"zzemu": test_lane}}
        logs = []
        e = lanes.Enforcer(lanes.Host(), tmp_path / "st", log=logs.append, ensure=lambda c: False,
                           only=lambda w: w.startswith("zz"))
        st = e.step(c_cfg)
        assert _wait(lambda: "/aetheris-lane-zzemu.slice/aetheris-job-zzlane-zzemu-" in _cg(b)), (_cg(b), logs)
        units.append(lanes.unit_of(_cg(b)))
        bound = subprocess.run(["systemctl", "--user", "show", "-p", "BindsTo", units[-1]], capture_output=True,
                               text=True).stdout
        assert agent in bound
        assert _wait(lambda: _state(b) == "T", 3) and _state(a) != "T"    # cap 1: the newest is queued
        assert [r["pid"] for r in st["lanes"]["zzemu"]["queued"]] == [b]
        assert _cg(c) == fcg and _state(c) != "T"                          # the foreign one: untouched
        # 4. the running one ends: the queued one is resumed
        subprocess.run(["systemctl", "--user", "stop", units[1]], capture_output=True, timeout=30)
        _wait(lambda: _state(a) == "gone", 10)
        e.step(c_cfg)
        assert _state(b) != "T" and not e.queued
        # 5. Stop all (procscan, zz only) sees the lane job outside the agents' slice
        full = asyncio.run(procscan.scan_full("", only_wids=["zzlane"]))
        assert b in {p["pid"] for p in full["procs"]} and c not in {p["pid"] for p in full["procs"]}
        # 6. the agent's unit ends: its bound lane job ends with it
        subprocess.run(["systemctl", "--user", "stop", agent + ".service"], capture_output=True, timeout=30)
        assert _wait(lambda: _state(b) == "gone", 15)
        assert _state(c) != "gone" and _state(c) != "T"
    finally:
        for u in units:
            subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", u], capture_output=True, timeout=20)
            subprocess.run(["systemctl", "--user", "stop", u], capture_output=True, timeout=20)
        for p in _pids_of("zzfake-emulator"):
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        subprocess.run(["systemctl", "--user", "stop", "aetheris-lane-zzemu.slice"], capture_output=True, timeout=20)
