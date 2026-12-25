"""Offline: the wake credentials are read from the vault at service start into the process environment (the names
wake.py uses), never logged; read_secret decodes the value pass-cli printed and refuses bad references."""
import asyncio
import base64
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, pass_vault, wake, wake_secrets  # noqa: E402

TOKEN = "fake-routine-value-123"


def test_load_all_sets_env_and_never_logs(monkeypatch, caplog):
    config.C.setdefault("groups", {})["wake_secrets"] = {
        "alex-claude": {"token": "pass://V/Alex routine/password", "fire_url": "pass://V/Alex routine/fire_url"}}
    monkeypatch.setattr(pass_vault, "enabled", lambda: True)
    seen = []

    async def read_secret(ref, reason):
        seen.append(ref)
        return TOKEN if ref.endswith("/password") else "https://routines.example/fire/1"
    monkeypatch.setattr(pass_vault, "read_secret", read_secret)
    started = []
    monkeypatch.setattr(wake, "startup", lambda: started.append(1))
    with caplog.at_level(logging.DEBUG):
        ready = asyncio.run(wake_secrets.load_all())
    assert ready == ["alex-claude"] and started == [1]
    assert os.environ["ALEX_CLAUDE_TOKEN"] == TOKEN
    assert os.environ["ALEX_CLAUDE_FIRE_URL"] == "https://routines.example/fire/1"
    assert TOKEN not in caplog.text
    config.C["groups"]["wake_secrets"] = {}


def test_read_secret_decodes_and_validates(monkeypatch):
    out = "AETHERIS_PASS_STATUS=ok\nAETHERIS_VALUE " + base64.b64encode(TOKEN.encode()).decode() + "\n"

    async def sh(script, timeout):
        assert TOKEN not in script
        return 0, out
    monkeypatch.setattr(pass_vault, "_sh", sh)
    assert asyncio.run(pass_vault.read_secret("pass://V/Item/password", "test")) == TOKEN
    assert asyncio.run(pass_vault.read_secret("not-a-ref", "test")) is None

    async def sh_err(script, timeout):
        return 0, "AETHERIS_VALUE_ERR no such field"
    monkeypatch.setattr(pass_vault, "_sh", sh_err)
    assert asyncio.run(pass_vault.read_secret("pass://V/Item/nope", "test")) is None
