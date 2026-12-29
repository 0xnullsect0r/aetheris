"""aetheris.procscan: finding and killing the agent processes that REALLY run on a host (not our records).

Fakes for the host round trip (parsing, reports, hosts, refusal under tests), the host-side script run for real on
this machine against throwaway processes tagged with test-only wids (zz*: never anyone's real agent), and one real
systemd --user unit (aetheris-agent-zzscan-1) scanned and killed through the public API, when user systemd exists.
Nothing here ever runs an unrestricted scan-kill."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401
import pytest  # noqa: E402

from aetheris import config, procscan  # noqa: E402

CALLS: list = []


def run(c):
    return asyncio.run(c)


@pytest.fixture
def fake(monkeypatch):
    out: dict = {}

    async def fake_run(target, cmd, timeout):
        mode = "kill" if " kill --names" in cmd else "scan"
        CALLS.append((mode, target, tail(cmd)))
        v = out.get((mode, target), "")
        if isinstance(v, BaseException):
            raise v
        if v == "HANG":
            await asyncio.sleep(30)
        return 0, v
    monkeypatch.setattr(procscan, "_run", fake_run)
    monkeypatch.setattr(procscan, "hosts", lambda: [("", "the workstation"), ("sb", "the standby")])
    CALLS.clear()
    return out


def tail(cmd):
    """The arguments after the quoted host script."""
    return cmd.rsplit("' ", 1)[1]


def jl(*ds):
    return "\n".join(json.dumps(d) for d in ds)


# ---------- the shell command

def test_commands_quote_and_restrict():
    c = procscan.scan_cmd()
    assert c.startswith("command -v python3") and "exec python3 -c " in c and " scan --names aetheris" in c
    assert "--only" not in tail(c)
    k = procscan.kill_cmd(only_wids=["w12", "bad;rm -rf"], exclude_wids=["w9"])
    assert " kill " in k and "--only w12,badrm-rf" not in k and "--only w12,badrmrf" in k and "--exclude w9" in k
    assert "--only wa,wb" in procscan.kill_cmd("wa,wb")
    assert "--only -" in procscan.kill_cmd(only_wids=[])          # an empty restriction matches nothing
    compile(procscan.HOST_PY, "host", "exec")


# ---------- parsing (fakes)

def test_scan_parses_procs_and_units_and_ignores_noise(fake):
    fake[("scan", "")] = "motd banner\n" + jl(
        {"kind": "proc", "pid": 10, "ppid": 1, "unit": "aetheris-agent-wa-1.service", "wid": "wa", "comm": "claude",
         "cmd": "claude -p"},
        {"kind": "proc", "pid": 11, "ppid": 10, "unit": "aetheris-agent-wa-1.service", "wid": "wa", "comm": "cargo",
         "cmd": "cargo build"},
        {"kind": "unit", "unit": "aetheris-agent-wb-2.service", "wid": "wb", "active": "failed"}) + "\n{broken"
    procs = run(procscan.scan(""))
    assert [p["pid"] for p in procs] == [10, 11] and procs[1]["comm"] == "cargo"
    full = run(procscan.scan_full(""))
    assert full["units"][0]["wid"] == "wb" and "error" not in full
    assert procscan.agents_found([{**full, "label": "the workstation"}]) == {"the workstation": ["wa", "wb"]}


def test_scan_errors_are_reported(fake):
    fake[("scan", "")] = '{"error": "no python3 on the host"}'
    assert run(procscan.scan_full(""))["error"] == "no python3 on the host"
    fake[("scan", "sb")] = OSError("ssh: connect refused")
    assert "connect refused" in run(procscan.scan_full("sb"))["error"]


def test_kill_report_and_summary(fake, monkeypatch):
    fake[("kill", "")] = jl({"units": ["aetheris-agent-wa-1.service", "aetheris-agent-wb-1.service"],
                             "killed": list(range(100, 131)), "left": [], "units_left": [], "by_wid": {"wa": 30, "wb": 1}})
    fake[("kill", "sb")] = jl({"units": [], "killed": [], "left": [], "units_left": [], "by_wid": {}})
    res = run(procscan.kill_everywhere())
    assert [r["host"] for r in res] == ["", "sb"] and res[0]["by_wid"] == {"wa": 30, "wb": 1}
    assert procscan.summary(res) == ("Stopped 31 processes in 2 agent units on the workstation; 0 left. "
                                     "The standby: none running.")
    assert all("--only" not in c[2] for c in CALLS)


def test_kill_left_and_timeouts_are_honest(fake, monkeypatch):
    monkeypatch.setattr(config, "C", {**config.C, "workers": {**config.C["workers"], "scan_timeout_s": 0.2}})
    fake[("kill", "")] = jl({"units": ["aetheris-agent-wa-1.service"], "killed": [5], "left": [5],
                             "units_left": ["aetheris-agent-wa-1.service"], "by_wid": {"wa": 1}})
    fake[("kill", "sb")] = "HANG"
    t0 = time.time()
    res = run(procscan.kill_everywhere())
    assert time.time() - t0 < 5
    assert res[1]["error"] == "timeout"
    assert procscan.summary(res) == ("Stopped 1 process in 1 agent unit on the workstation; 1 left (1 unit still "
                                     "up). The standby: couldn't check (timeout).")
    fake[("kill", "")] = "garbage"
    assert "no report" in run(procscan.kill_agents(""))["error"]


def test_hosts_cover_worker_standby_and_placement(monkeypatch):
    from aetheris import failover, placement
    monkeypatch.setattr(config, "WORKER_HOST", "ws")
    monkeypatch.setattr(config, "C", {**config.C, "workers": {**config.C["workers"],
                                                              "standby": {"host": "sb"}}})
    monkeypatch.setattr(failover, "on_standby", lambda: False)

    class H:
        def __init__(s, t, lab, default=False, enabled=True):
            s.target, s.label, s.default, s.enabled = t, lab, default, enabled
    monkeypatch.setattr(placement, "hosts", lambda: {"main": H("ws", "x", True), "lab": H("lab1", "the lab"),
                                                     "dup": H("sb", "dup"), "off": H("off1", "off", enabled=False)})
    assert [t for t, _ in procscan.hosts()] == ["ws", "sb", "lab1"]
    monkeypatch.setattr(failover, "on_standby", lambda: True)
    monkeypatch.setattr(failover, "PRIMARY_HOST", "ws")
    monkeypatch.setattr(config, "WORKER_HOST", "sb")
    assert [t for t, _ in procscan.hosts()][:2] == ["ws", "sb"]


def test_real_host_refused_under_tests_unless_test_wids(monkeypatch):
    monkeypatch.setattr(procscan, "_run", procscan._REAL_RUN)
    assert "refused" in run(procscan.kill_agents(""))["error"]
    assert "refused" in run(procscan.scan_full(""))["error"]
    assert "refused" in run(procscan.kill_agents("", only_wids=["zzok", "wreal"]))["error"]
    assert all("refused" in r["error"] for r in run(procscan.kill_everywhere()))


# ---------- the host-side script, for real on this machine (zz* wids only)

def _host(mode, *args, env=None):
    r = subprocess.run([sys.executable, "-c", procscan.HOST_PY, mode, "--names", "aetheris", "--wait", "3", *args],
                       capture_output=True, text=True, timeout=30, env=env)
    return [json.loads(x) for x in r.stdout.splitlines() if x.startswith("{")]


def _spawn(script, wid=None):
    env = {**os.environ}
    env.pop("AETHERIS_WORKER_ID", None)
    if wid:
        env["AETHERIS_WORKER_ID"] = wid
    return subprocess.Popen(["bash", "-c", script], env=env, start_new_session=True)


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except OSError:
        return False


def _cleanup(*ps):
    for p in ps:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
        p.wait(timeout=5)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_host_script_finds_tagged_trees_and_claude_but_never_itself_or_the_brain():
    a = _spawn("sleep 300 & sleep 300 & wait", wid="zzpa")                  # env-tagged tree
    b = _spawn("exec -a claude python3 -c 'import subprocess,time; subprocess.Popen([\"sleep\",\"300\"]); "
               "time.sleep(300)' -n aetheris-demo-builder --mcp-config /tmp/aetheris-zzpb-mcp.json")
    c = _spawn("exec -a aetheris.main sleep 300", wid="zzpa")              # looks like the brain: never
    d = _spawn("sleep 300 & wait")                                          # untagged: never
    try:
        time.sleep(0.8)
        env = {**os.environ, "AETHERIS_WORKER_ID": "zzpa"}                 # the scanner itself carries the tag
        rows = _host("scan", "--only", "zzpa,zzpb", env=env)
        procs = [r for r in rows if r["kind"] == "proc"]
        pids = {r["pid"] for r in procs}
        assert a.pid in pids and b.pid in pids
        assert sum(1 for r in procs if r["wid"] == "zzpa" and r["comm"] == "sleep") == 2
        assert any(r["wid"] == "zzpb" and r["comm"] == "sleep" for r in procs)   # the claude's child inherits it
        assert c.pid not in pids and d.pid not in pids
        assert os.getpid() not in pids                                       # the caller's ancestors: never
        assert not _host("scan", "--only", "zzpa", "--exclude", "zzpa", env=env)
        rep = _host("kill", "--only", "zzpa,zzpb", env=env)[-1]
        assert set(rep["killed"]) == pids and rep["left"] == [] and rep["by_wid"] == {"zzpa": 3, "zzpb": 2}
        time.sleep(0.2)
        assert all(not _alive(p) for p in pids)
        assert _alive(c.pid) and _alive(d.pid)                               # brain-alike and untagged untouched
    finally:
        _cleanup(a, b, c, d)


def _user_systemd() -> bool:
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    return subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                          timeout=10).stdout.strip() in ("running", "degraded")


@pytest.mark.skipif(not _user_systemd(), reason="needs a user systemd")
def test_live_systemd_unit_is_scanned_and_killed_whole():
    unit = "aetheris-agent-zzscan-1"
    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=20)
    # env -u: run from inside an agent, the unit would inherit that agent's AETHERIS_WORKER_ID and every untagged
    # process here would be counted as the outer agent's, not zzscan's
    r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", "env",
                        "-u", "AETHERIS_WORKER_ID", "bash", "-c",
                        "sleep 300 & sleep 300 & AETHERIS_WORKER_ID=zzscan sleep 300; wait"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    try:
        time.sleep(1)
        full = run(procscan.scan_full("", only_wids=["zzscan"]))
        assert "error" not in full, full
        assert [u["unit"] for u in full["units"]] == [unit + ".service"]
        assert len(full["procs"]) == 4 and {p["comm"] for p in full["procs"]} == {"bash", "sleep"}
        assert all(p["wid"] == "zzscan" and p["unit"] == unit + ".service" for p in full["procs"])
        pids = [p["pid"] for p in full["procs"]]
        rep = run(procscan.kill_agents("", only_wids=["zzscan"]))
        assert "error" not in rep, rep
        assert sorted(rep["killed"]) == sorted(pids) and rep["left"] == [] and rep["units_left"] == []
        assert rep["units"] == [unit + ".service"] and rep["by_wid"] == {"zzscan": 4}
        assert all(not _alive(p) for p in pids)
        assert run(procscan.scan("", only_wids=["zzscan"])) == []
    finally:
        subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", unit], capture_output=True, timeout=20)
        subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=20)


@pytest.mark.skipif(not _user_systemd(), reason="needs a user systemd")
def test_live_agent_jobs_outside_the_agents_slice_are_found_and_killed(tmp_path):
    """aetheris.lanes: a lane/shim job unit aetheris-job-<wid>-* (no tag in its environment), a run-p<pid> scope
    whose <pid> is an agent's (its other process untagged), and a unit the shim recorded for the agent (same
    InvocationID) are all the agent's; a scope holding a foreign process is never killed as a unit."""
    n = os.getpid()
    clean = {k: v for k, v in os.environ.items() if k != "AETHERIS_WORKER_ID"}
    job, reg, foreign = f"aetheris-job-zzjob-zzemu-{n}", f"zzreg-{n}", f"zzforeign2-{n}"
    tagged = _spawn("exec sleep 300", wid="zzjob")
    runp = f"run-p{tagged.pid}-i{n}"
    units = [job + ".service", reg + ".service", runp + ".scope", foreign + ".scope"]
    st = tmp_path / "lanes"
    try:
        for argv in (["systemd-run", "--user", "--quiet", "--collect", f"--unit={job}", "sleep", "301"],
                     ["systemd-run", "--user", "--quiet", "--collect", f"--unit={reg}", "sleep", "302"]):
            r = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=clean)
            assert r.returncode == 0, r.stderr
        subprocess.Popen(["systemd-run", "--user", "--quiet", "--scope", f"--unit={runp}", "sleep", "303"], env=clean,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.Popen(["systemd-run", "--user", "--quiet", "--scope", f"--unit={foreign}", "bash", "-c",
                          "AETHERIS_WORKER_ID=zzjob sleep 304 & sleep 305; wait"], env=clean,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        inv = subprocess.run(["systemctl", "--user", "show", "-p", "InvocationID", "--value", reg + ".service"],
                             capture_output=True, text=True).stdout.strip()
        (st / "units").mkdir(parents=True)
        (st / "units" / "r.json").write_text(json.dumps({"unit": reg + ".service", "wid": "zzjob", "invocation": inv}))
        env = {**os.environ, "AETHERIS_LANES_DIR": str(st)}
        rows = _host("scan", "--only", "zzjob", env=env)
        procs = [r for r in rows if r["kind"] == "proc"]
        cmds = {os.path.basename(r["cmd"]): r for r in procs}
        assert {"sleep 301", "sleep 302", "sleep 303", "sleep 304"} <= set(cmds), cmds
        assert "sleep 305" not in cmds                                     # foreign, in the same scope
        assert cmds["sleep 301"]["unit"] == job + ".service" and cmds["sleep 302"]["unit"] == reg + ".service"
        assert cmds["sleep 303"]["unit"] == runp + ".scope" and all(r["wid"] == "zzjob" for r in procs)
        assert cmds["sleep 304"]["unit"] == ""                             # a shared unit is never killed whole
        us = {r["unit"] for r in rows if r["kind"] == "unit"}
        assert {job + ".service", reg + ".service", runp + ".scope"} <= us and foreign + ".scope" not in us
        rep = _host("kill", "--only", "zzjob", env=env)[-1]
        assert rep["left"] == [] and foreign + ".scope" not in rep["units"]
        time.sleep(0.3)
        live = subprocess.run(["pgrep", "-f", "^(/usr/bin/)?sleep 30[1-5]$"], capture_output=True, text=True).stdout.split()
        cmd = {p: os.path.basename(open(f"/proc/{p}/cmdline").read().replace("\0", " ").strip()) for p in live
               if os.path.exists(f"/proc/{p}")}
        assert "sleep 305" in cmd.values() and not {"sleep 301", "sleep 302", "sleep 303", "sleep 304"} & set(cmd.values())
    finally:
        _cleanup(tagged)
        for u in units:
            subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", u], capture_output=True, timeout=20)
            subprocess.run(["systemctl", "--user", "stop", u], capture_output=True, timeout=20)


def test_live_a_timer_an_agent_installed_survives_its_archive(tmp_path):
    """Live 12-28: archiving projects stopped the timers/services their agents had set up for the owner
    (inbox-cleaner.timer, ha-watch.timer, a GitHub runner). An agent's kill takes only its own units: a timer (or
    an enabled unit) it recorded stays."""
    if not _user_systemd():
        pytest.skip("no systemd --user here")
    n = os.getpid()
    clean = {k: v for k, v in os.environ.items() if k != "AETHERIS_WORKER_ID"}
    t = f"zztimer-{n}"
    try:
        r = subprocess.run(["systemd-run", "--user", "--quiet", f"--unit={t}", "--on-active=1h", "true"],
                           capture_output=True, text=True, timeout=30, env=clean)
        assert r.returncode == 0, r.stderr
        inv = subprocess.run(["systemctl", "--user", "show", "-p", "InvocationID", "--value", t + ".timer"],
                             capture_output=True, text=True).stdout.strip()
        st = tmp_path / "lanes"
        (st / "units").mkdir(parents=True)
        (st / "units" / "t.json").write_text(json.dumps({"unit": t + ".timer", "wid": "zztim", "invocation": inv}))
        env = {**os.environ, "AETHERIS_LANES_DIR": str(st)}
        rep = _host("kill", "--only", "zztim", env=env)[-1]
        assert t + ".timer" not in rep["units"] and t + ".timer" in rep.get("protected", [])
        act = subprocess.run(["systemctl", "--user", "is-active", t + ".timer"], capture_output=True, text=True)
        assert act.stdout.strip() == "active"
    finally:
        subprocess.run(["systemctl", "--user", "stop", t + ".timer"], capture_output=True, timeout=20)
