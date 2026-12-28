"""Move-path fixes from the live 2026-12-27 moves to the Grace worker VM (aetheris.placement): ssh's own warnings
never reach parsed output, a session path is read from its own line, and a repo directly in the home can move."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

import pytest  # noqa: E402

from aetheris import placement  # noqa: E402

SID = "1988c75e-97e9-458e-ac49-571661df3d84"
NOISE = ("ControlSocket /home/aetheris/.cache/aetheris-ssh/f6383f624ac5c9d00ba4ca42f81512ed81e0e48a already "
         "exists, disabling multiplexing\r\n")


def _host(home="/home/aetheris", remote_dir="/home/aetheris/aetheris"):
    return placement.Host("grace", "aetheris@10.83.6.42", remote_dir, home, "the Grace worker VM", 30)


def test_ssh_noise_dropped_from_remote_output(monkeypatch):
    async def fake_exec(argv, timeout):
        return 0, NOISE + "held=0\n"
    monkeypatch.setattr(placement, "_exec", fake_exec)
    rc, out = asyncio.run(placement.sh("aripc", "true"))
    assert (rc, out) == (0, "held=0\n")


def test_local_output_left_alone(monkeypatch):
    async def fake_exec(argv, timeout):
        return 0, NOISE
    monkeypatch.setattr(placement, "_exec", fake_exec)
    assert asyncio.run(placement.sh("", "true"))[1] == NOISE


def test_find_session_ignores_ssh_warning_line():
    path = f"/home/aric/.claude/projects/-home-aric-Projects-soc2-tenancy/{SID}.jsonl"

    async def run(target, cmd, timeout):
        return 0, NOISE + path + "\n"
    assert asyncio.run(placement._find_session(run, _host("/home/aric"), SID)) == path


def test_find_session_missing():
    async def run(target, cmd, timeout):
        return 0, NOISE
    assert asyncio.run(placement._find_session(run, _host("/home/aric"), SID)) is None


@pytest.mark.parametrize("p", ["/home/aetheris/INISOnline", "/home/aetheris/Projects/x",
                               "/home/aetheris/.claude/projects/-home-aetheris-x/x"])
def test_safe_paths(p):
    assert placement._safe_path(p, _host()) == p


@pytest.mark.parametrize("p", ["/home/aetheris", "/home/aetheris/", "/home/aetheris/.ssh", "/home/aetheris/.claude",
                               "/home/aetheris/Projects", "/home/aetheris/aetheris", "/home/other/x/y",
                               "/home/aetheris/../x/y", "relative/x"])
def test_unsafe_paths(p):
    with pytest.raises(placement._Fail):
        placement._safe_path(p, _host())
