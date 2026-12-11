"""Offline tests: Proton Pass self-healing. A fake `pass-cli` (state kept in files) runs the real heal preamble
in a throwaway HOME. Run: .venv/bin/python tests/test_pass_heal.py"""
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import db, pass_vault  # noqa: E402

# Fake pass-cli. Modes (file $HOME/mode):
#   ok        everything works
#   corrupt   session db is unreadable (hmac failure) until the .session dir is replaced; the PAT is fine
#   relogin   vault list fails until one login --pat has run
#   rejected  the PAT is refused by the server
#   broken    login always fails with a non-PAT error
FAKE = r'''#!/bin/bash
H="$HOME"; S="${XDG_DATA_HOME:-$HOME/.local/share}/proton-pass-cli/.session"; mode=$(cat "$H/mode")
echo "$*" >> "$H/calls"
[ "$PROTON_PASS_KEY_PROVIDER" = fs ] || { echo "key provider not fs" >&2; exit 9; }
case "$1" in
  vault)
    case "$mode" in
      ok) exit 0;;
      corrupt) [ -f "$S/fresh" ] && exit 0; echo "Error: hmac check failed for pgno=1" >&2; exit 1;;
      relogin) [ -f "$H/loggedin" ] && exit 0; echo "Error: This operation requires an authenticated client" >&2; exit 1;;
      *) echo "Error: This operation requires an authenticated client" >&2; exit 1;;
    esac;;
  login)
    case "$mode" in
      corrupt) if [ -f "$S/pass-cli.db" ] && [ ! -f "$S/fresh" ]; then echo "Error: sqlcipher: file is not a database (hmac check failed)" >&2; exit 1; fi
               mkdir -p "$S"; touch "$S/fresh"; exit 0;;
      relogin) touch "$H/loggedin"; exit 0;;
      rejected) printf 'Error: Error in personal access token login flow\n\nCaused by:\n    0: Personal access token has expired\n' >&2; exit 1;;
      broken) echo "Error: network unreachable" >&2; exit 1;;
      *) exit 0;;
    esac;;
esac
exit 0
'''


def sandbox(mode: str, backups: int = 0) -> Path:
    h = Path(tempfile.mkdtemp())
    (h / "bin").mkdir()
    (h / "bin/pass-cli").write_text(FAKE)
    (h / "bin/pass-cli").chmod(0o755)
    (h / "mode").write_text(mode)
    (h / ".config/aetheris").mkdir(parents=True)
    (h / ".config/aetheris/pass.env").write_text("PROTON_PASS_AGENT_TOKEN=pst_x::y\nPROTON_PASS_AGENT_EXPIRES=2099-01-01\n")
    s = h / ".local/share/proton-pass-cli/.session"
    s.mkdir(parents=True)
    (s / "pass-cli.db").write_text("old")
    for i in range(backups):
        b = h / f".local/share/pass-session.bak.{1000 + i}"
        b.mkdir()
        os.utime(b, (1000 + i, 1000 + i))
    return h


def heal(h: Path, mode_env: dict | None = None) -> tuple[int, dict, str]:
    env = {"HOME": str(h), "PATH": f"{h}/bin:/usr/bin:/bin", **(mode_env or {})}
    env.pop("XDG_DATA_HOME", None)
    p = subprocess.run(["bash", "-c", pass_vault._prefix("test") + "echo payload"], env=env, cwd=h,
                       capture_output=True, text=True, timeout=30)
    info, rest = pass_vault.parse(p.stdout)
    return p.returncode, info, rest


def test_ok_untouched():
    h = sandbox("ok")
    rc, info, rest = heal(h)
    assert rc == 0 and info["status"] == "ok" and rest.strip() == "payload", (rc, info, rest)
    assert info["expires"] == "2099-01-01"
    assert (h / ".local/share/proton-pass-cli/.session/pass-cli.db").exists()


def test_relogin():
    h = sandbox("relogin")
    rc, info, _ = heal(h)
    assert rc == 0 and info["status"] == "relogin", info
    assert not list((h / ".local/share").glob("pass-session.bak.*"))  # nothing moved


def test_corrupt_session_is_moved_and_relogged():
    h = sandbox("corrupt", backups=3)
    rc, info, rest = heal(h)
    assert rc == 0 and info["status"] == "repaired", (rc, info)
    assert "hmac" in info["detail"]
    assert rest.strip() == "payload"
    baks = sorted((h / ".local/share").glob("pass-session.bak.*"))
    assert len(baks) == pass_vault.BACKUP_KEEP, baks          # pruned to the last 3
    assert Path(info["backup"]) in baks and (Path(info["backup"]) / "pass-cli.db").read_text() == "old"
    assert (h / ".local/share/proton-pass-cli/.session/fresh").exists()
    assert pass_vault.failure(rc, info) is None


def test_rejected_pat_needs_owner_and_keeps_session():
    h = sandbox("rejected")
    rc, info, rest = heal(h)
    assert rc == pass_vault.RC_REJECTED and info["status"] == "rejected", (rc, info)
    assert "payload" not in rest
    assert (h / ".local/share/proton-pass-cli/.session/pass-cli.db").exists()  # not a session problem: untouched
    msg = pass_vault.failure(rc, info)
    assert "rejected or has expired" in msg and "renew" in msg


def test_broken_is_not_blamed_on_the_owner():
    h = sandbox("broken")
    rc, info, _ = heal(h)
    assert rc == pass_vault.RC_BROKEN and info["status"] == "broken", (rc, info)
    msg = pass_vault.failure(rc, info)
    assert "self-repair failed" in msg and "rejected" not in msg
    assert len(list((h / ".local/share").glob("pass-session.bak.*"))) == 1  # moved once, retried once


def test_key_provider_always_fs():
    h = sandbox("ok")
    rc, info, _ = heal(h, {"PROTON_PASS_KEY_PROVIDER": "keyring"})
    assert rc == 0 and info["status"] == "ok", info  # the preamble overrides a foreign key provider


def test_command_exit_97_is_not_a_heal_failure():
    assert pass_vault.failure(97, {"status": "ok", "detail": ""}) is None


def test_health_alerts_on_change_and_expiry():
    db.ex("DELETE FROM kv")
    seq = []

    async def fake_configured():
        return True

    async def fake_repair(reason=""):
        return seq.pop(0)
    orig = pass_vault.configured, pass_vault.repair
    pass_vault.configured, pass_vault.repair = fake_configured, fake_repair
    try:
        base = {"detail": "", "backup": "", "expires": "", "days_left": None}
        seq[:] = [{**base, "status": "ok"}, {**base, "status": "rejected", "detail": "expired"},
                  {**base, "status": "rejected"}, {**base, "status": "repaired", "detail": "hmac", "backup": "/b"},
                  {**base, "status": "ok", "expires": "2030-01-01", "days_left": 12},
                  {**base, "status": "ok", "expires": "2030-01-01", "days_left": 11}]
        run = asyncio.run
        assert run(pass_vault.health()) == []
        a = run(pass_vault.health())
        assert len(a) == 1 and "rejected" in a[0]
        assert run(pass_vault.health()) == []            # same state: no repeat
        a = run(pass_vault.health())
        assert any("works again" in x for x in a) and any("repaired automatically" in x for x in a)
        a = run(pass_vault.health())
        assert len(a) == 1 and "expires in 12 days" in a[0]
        assert run(pass_vault.health()) == []            # expiry warning at most weekly
    finally:
        pass_vault.configured, pass_vault.repair = orig


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
