"""Guard: workers run only on the Claude Agent SDK. The Claude Code CLI backend (`claude -p` / `--print`) is gone and
must not come back: workers.assert_no_cli refuses such an argv on every spawn, _attach_argv without an SDK session
spec raises CLIBackendRemoved, agent_runner.start refuses claude in print mode without --sdk, workers.backend() is
sdk whatever the config says, and no source in aetheris/ builds a claude -p argv (a static scan)."""
import ast
import os
import re
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import agent_runner, config, db, worker_sdk, workers  # noqa: E402

SRC = Path(__file__).resolve().parent.parent / "aetheris"


def mkworker(wid, cwd):
    db.ex("DELETE FROM workers WHERE id=?", wid)
    db.ex("INSERT INTO workers(id,project,cwd,kind,session_id,thread_id,status,created,task,turns) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)", wid, "guardproj", cwd, "builder",
          "bbbbbbbb-2222-3333-4444-555555555555", None, "new", time.time(), "t", 0)
    return workers.Worker(db.one("SELECT * FROM workers WHERE id=?", wid))


def spec(w):
    return worker_sdk.spec_for(w, "m", "sys", w.mcp_cfg_path(), None, w.started_once, False)


# ------------------------------------------------------------------ (a) assert_no_cli

@pytest.mark.parametrize("argv", [
    ["claude", "-p", "--input-format", "stream-json"],
    ["/x/claude", "--print"],
    ["/home/user/.local/bin/claude", "--model", "m", "-p"],
    ["ssh", "-o", "BatchMode=yes", "box", "cd /r && PATH=$HOME/.local/bin:$PATH exec claude -p --verbose"],
    ["bash", "-c", "exec /usr/bin/claude --print --output-format stream-json"],
])
def test_assert_no_cli_refuses_claude_in_print_mode(argv):
    with pytest.raises(workers.CLIBackendRemoved):
        workers.assert_no_cli(argv)


@pytest.mark.parametrize("argv", [
    [],
    ["ssh", "-p", "2222", "box", "true"],                          # -p of something else
    ["systemctl", "--user", "show", "-p", "Id"],
    ["claude", "--version"],
])
def test_assert_no_cli_passes_other_argv(argv):
    workers.assert_no_cli(argv)


def test_assert_no_cli_passes_the_sdk_attach_argv(monkeypatch, tmp_path):
    w = mkworker("wguard1", str(tmp_path / "repo"))
    argv, _ = w._attach_argv(w._env(), sdk=spec(w))
    assert "--sdk" in argv
    workers.assert_no_cli(argv)
    monkeypatch.setattr(workers.Worker, "wh", lambda self: ("u@box", "/r"))
    monkeypatch.setattr(config, "WORKER_HOST", "box")
    argv, _ = w._attach_argv(w._env(), sdk=spec(w))
    assert argv[0] == "ssh" and " --sdk " in argv[-1]
    workers.assert_no_cli(argv)


def test_spawn_runs_the_guard_before_any_process(monkeypatch, tmp_path):
    import asyncio

    async def no_exec(*a, **k):
        raise AssertionError("spawned")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_exec)
    w = mkworker("wguard2", str(tmp_path / "repo"))
    with pytest.raises(workers.CLIBackendRemoved):
        asyncio.run(w._spawn(["claude", "-p", "--verbose"], None, {}))


# ------------------------------------------------------------------ (b) _attach_argv needs a session spec

def test_attach_argv_without_sdk_raises(monkeypatch, tmp_path):
    w = mkworker("wguard3", str(tmp_path / "repo"))
    with pytest.raises(workers.CLIBackendRemoved):
        w._attach_argv(w._env())
    argv, _ = w._attach_argv(w._env(), attach_only=True)       # attaching to a running agent starts nothing
    assert "--reap" not in argv and "--" not in argv
    monkeypatch.setattr(workers.Worker, "wh", lambda self: ("u@box", "/r"))
    with pytest.raises(workers.CLIBackendRemoved):
        w._attach_argv(w._env())


def test_worker_has_no_cli_argv_builder():
    assert not hasattr(workers.Worker, "_cmd")


# ------------------------------------------------------------------ (c) static scan of aetheris/*.py

PRINT = {"-p", "--print"}
# not worker argvs, each with its reason (matched by a substring of the line, so a new occurrence still fails)
ALLOWED = {
    ("governor.py", '[cli, "-p", "Reply with just: ok"'),     # a one-shot call that lets Claude Code refresh its login
    ("safe_kill.py", '"claude -p --input-format stream-json'),  # a sample command line kill patterns must never match
}
SHELL = re.compile(r"(^|\bexec\s+|&&\s*|;\s*|\|\s*)\S*claude\s+(\S+\s+)*?(-p|--print)(\s|$)")


def _claudeish(node) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.rsplit("/", 1)[-1] == "claude"
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return "claude" in name.lower() or name == "cli"


def _hits(path: Path) -> list[tuple[int, str]]:
    src = path.read_text()
    tree = ast.parse(src)
    lines = src.splitlines()
    guards = set()
    for fn in ast.walk(tree):                                   # the guards themselves name -p/--print
        if isinstance(fn, ast.FunctionDef) and fn.name in ("assert_no_cli", "cli_print_mode"):
            guards.update(range(fn.lineno, (fn.end_lineno or fn.lineno) + 1))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
            for i, e in enumerate(elts):
                if _claudeish(e) and any(isinstance(x, ast.Constant) and x.value in PRINT for x in elts[i + 1:]):
                    out.append(node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and SHELL.search(node.value):
            out.append(node.lineno)
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "X" for v in node.values)
            if SHELL.search(text):
                out.append(node.lineno)
    res = []
    for ln in sorted(set(out)):
        line = lines[ln - 1]
        if ln in guards or any(path.name == f and s in line for f, s in ALLOWED):
            continue
        res.append((ln, line.strip()))
    return res


def test_no_source_builds_a_claude_print_argv():
    hits = {p.name: h for p in sorted(SRC.glob("*.py")) if (h := _hits(p))}
    assert hits == {}, f"a claude -p / --print argv is back: {hits}"


def test_the_scan_catches_what_it_should(tmp_path):
    f = tmp_path / "bad.py"
    f.write_text('import shlex\n'
                 'A = [CLAUDE_BIN, "-p", "--verbose"]\n'
                 'B = ("claude", "--model", "m", "--print")\n'
                 'C = f"cd {d} && exec claude -p --resume {s}"\n'
                 'D = "the backend (`claude -p`) is gone"\n'
                 'E = ["ssh", "-p", "22", "box"]\n')
    assert [ln for ln, _ in _hits(f)] == [2, 3, 4]


# ------------------------------------------------------------------ (d) agent_runner.start refuses claude -p

def test_agent_runner_start_refuses_claude_print_without_sdk(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "BASE", tmp_path / "agents")
    for argv in (["claude", "-p", "--input-format", "stream-json"], ["/x/claude", "--print"]):
        assert agent_runner.cli_print_mode(argv)
        with pytest.raises(RuntimeError, match="removed"):
            agent_runner.start("wguard4", argv, str(tmp_path))
    assert not agent_runner.cli_print_mode(["claude"]) and not agent_runner.cli_print_mode(["ssh", "-p", "2"])
    assert not (tmp_path / "agents" / "wguard4").exists()        # refused before anything was set up


# ------------------------------------------------------------------ (e) backend() is sdk whatever the config says

def test_backend_is_sdk_even_with_backend_cli(monkeypatch):
    wcfg = dict(config.C.get("workers") or {})
    monkeypatch.setitem(config.C, "workers", {**wcfg, "backend": "cli", "backend_overrides": {"guardproj": "cli"}})
    assert workers.backend() == "sdk" and workers.backend("guardproj") == "sdk"
    assert config.DEFAULTS["workers"]["backend"] == "sdk"
    assert "backend_overrides" not in config.DEFAULTS["workers"]


def test_detached_is_true_even_with_detached_off(monkeypatch, tmp_path):
    wcfg = dict(config.C.get("workers") or {})
    monkeypatch.setitem(config.C, "workers", {**wcfg, "detached": False})
    assert mkworker("wguard5", str(tmp_path / "repo")).detached() is True


def test_shlex_roundtrip_of_the_remote_attach_has_no_print_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(workers.Worker, "wh", lambda self: ("u@box", "/r"))
    monkeypatch.setattr(config, "WORKER_HOST", "box")
    w = mkworker("wguard6", str(tmp_path / "repo"))
    argv, _ = w._attach_argv(w._env(), sdk=spec(w))
    tail = shlex.split(argv[-1].split(" exec ", 1)[1])
    assert tail[-2:] == ["--", "claude"] and not PRINT & set(tail)
