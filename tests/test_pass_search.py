"""Offline tests: pass search/run never report "not connected" because of a transport hiccup, a missing token is
reported by the heal preamble itself, and run lists the item's real field names when a field doesn't exist."""
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import host, pass_vault  # noqa: E402

FAKE = r'''#!/bin/bash
echo "$*" >> "$HOME/calls"
case "$1 $2" in
  "vault list") [ "$3" = --output ] && echo '{"vaults":[{"name":"Personal"},{"name":"Shared"}]}'; exit 0;;
  "item list") [ "$3" = Personal ] && echo '{"items":[{"title":"Host Password","item_type":"note"},{"title":"Other","item_type":"login"}]}' || echo '{"items":[]}'; exit 0;;
  "item view") echo '{"item":{"content":{"title":"Host Password","note":"secret-note-value","extra_fields":[{"name":"pin","content":{}}],"content":{"Login":{"username":"","password":"s3cret","email":"a@b","totp_uri":"otpauth://x"}}}}}'; exit 0;;
  "run --env-file") grep -q bogus "$3" && { printf "Error: Failed to resolve secrets\n\nCaused by:\n    2: Field 'bogus' not found in item 'Host Password'\n" >&2; exit 1; }; shift 4; exec "$@";;
esac
exit 0
'''


def sandbox(token: bool = True) -> Path:
    h = Path(tempfile.mkdtemp())
    (h / "bin").mkdir()
    (h / "bin/pass-cli").write_text(FAKE)
    (h / "bin/pass-cli").chmod(0o755)
    (h / ".config/aetheris").mkdir(parents=True)
    if token:
        (h / ".config/aetheris/pass.env").write_text("PROTON_PASS_AGENT_TOKEN=pst_x::y\n")
    return h


def fake_host(h: Path, fail_first: int = 0):
    """host.sh replacement: runs locally in the sandbox HOME; the first `fail_first` calls act like ssh failing."""
    state = {"n": 0}

    async def sh(cmd, timeout=60):
        state["n"] += 1
        if state["n"] <= fail_first:
            return 255, "ssh: connect to host worker port 22: Connection timed out\n"
        env = {"HOME": str(h), "PATH": f"{h}/bin:/usr/bin:/bin"}
        p = subprocess.run(["bash", "-c", cmd], env=env, cwd=h, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout + p.stderr
    return sh, state


def with_host(sh, coro_fn):
    orig = host.sh
    host.sh = sh
    try:
        return asyncio.run(coro_fn())
    finally:
        host.sh = orig


def test_search_finds_item():
    sh, _ = fake_host(sandbox())
    out = with_host(sh, lambda: pass_vault.search("host password", "t"))
    assert "pass://Personal/Host Password" in out, out


def test_search_survives_one_ssh_failure():
    sh, st = fake_host(sandbox(), fail_first=1)
    out = with_host(sh, lambda: pass_vault.search("host password", "t"))
    assert "pass://Personal/Host Password" in out and st["n"] == 2, out


def test_unreachable_host_is_not_reported_as_not_connected():
    sh, _ = fake_host(sandbox(), fail_first=9)
    out = with_host(sh, lambda: pass_vault.search("x", "t"))
    assert "couldn't reach the worker host" in out and "isn't connected" not in out, out
    out = with_host(sh, lambda: pass_vault.run_with_secrets("true", {}, "t"))
    assert "couldn't reach the worker host" in out, out


def test_missing_token_is_not_connected():
    sh, _ = fake_host(sandbox(token=False))
    assert with_host(sh, lambda: pass_vault.search("x", "t")) == pass_vault.NOT_CONNECTED
    assert with_host(sh, lambda: pass_vault.run_with_secrets("true", {}, "t")) == pass_vault.NOT_CONNECTED


def test_run_lists_field_names_on_missing_field():
    sh, _ = fake_host(sandbox())
    out = with_host(sh, lambda: pass_vault.run_with_secrets(
        "echo hi", {"X": "pass://Personal/Host Password/bogus"}, "t"))
    assert out.startswith("exit 1") and "Available fields:" in out, out
    for f in ("note", "password", "email", "totp", "pin"):
        assert f in out.split("Available fields:")[1], out
    assert "s3cret" not in out and "secret-note-value" not in out   # names only, never values
    assert "username" not in out.split("Available fields:")[1]       # empty fields are not offered


def test_run_ok():
    sh, _ = fake_host(sandbox())
    out = with_host(sh, lambda: pass_vault.run_with_secrets("echo hi", {"X": "pass://Personal/Other/password"}, "t"))
    assert out.startswith("exit 0") and "hi" in out, out
