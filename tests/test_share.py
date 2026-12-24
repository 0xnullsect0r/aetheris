"""Offline: the brain's `share` tool. CLI arguments per action with validation; inline content goes through a temp
file; the publish JSON becomes a compact answer with the URL first; the call runs through pass_vault.run_with_secrets
with the token reference (the brain never holds the token), end to end against a stand-in share-launch."""
import asyncio
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import config, share  # noqa: E402

FAKE = r"""#!/bin/sh
# stand-in share-launch: prints its arguments, the token's length (never the token) and a publish result
echo "args: $*" >&2
for a in "$@"; do case "$a" in /*) [ -f "$a" ] && echo "file: $(cat "$a")" >&2;; esac; done
if [ "$1" = put ]; then
  echo '{"url":"https://share.example.com/s/abc123def456","download_url":"https://share.example.com/d/abc","id":"abc123def456","visibility":"unlisted","sha256":"00ff"}'
else
  echo "ok ${#SHARE_TOKEN}"
fi
"""


def setup_module(_):
    config.C["share"] = {"enabled": True, "url": "https://share.example.com", "command": "share-launch",
                         "token_ref": "pass://Vault/Share API token/password", "default_visibility": "unlisted"}
    config.C.setdefault("secrets_vault", {})["provider"] = "proton-pass"


def test_argv_and_validation():
    assert share.argv("check", {}) == ["token", "check"]
    assert share.argv("list", {"query": "paper"}) == ["ls", "paper", "--limit", "30"]
    assert share.argv("delete", {"item": "abc"}) == ["rm", "abc"]
    assert share.argv("get", {}).startswith("ERROR")
    assert share.argv("publish", {}).startswith("ERROR")
    assert share.argv("publish", {"content": "# hi"}).startswith("ERROR")          # needs a filename
    assert share.argv("publish", {"paths": "a.md", "visibility": "secret"}).startswith("ERROR")
    assert share.argv("publish", {"paths": "/x/a.md, /x/b.pdf", "title": "Notes", "expires": "7d"}) == [
        "put", "/x/a.md", "/x/b.pdf", "--visibility", "unlisted", "--json", "--title", "Notes", "--expires", "7d"]
    assert share.argv("publish", {"paths": "a", "visibility": "password", "password": "pw"})[-2:] == ["--password", "pw"]


def test_summarize_puts_the_url_first():
    out = share.summarize("publish", 'note\n{"url":"https://s/x","id":"x","visibility":"password","password":"p1"}')
    assert out.splitlines()[0] == "published: https://s/x" and "DM only" in out and "p1" in out


def test_call_runs_through_pass_with_the_token_ref(monkeypatch):
    d = tempfile.mkdtemp()
    fake = os.path.join(d, "share-launch")
    with open(fake, "w") as f:
        f.write(FAKE)
    os.chmod(fake, 0o755)
    config.C["share"]["command"] = fake
    from aetheris import pass_vault
    seen = {}

    async def run_with_secrets(command, refs, reason, timeout=120):
        seen.update(refs=refs, reason=reason, command=command)
        r = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                           env={**os.environ, "SHARE_TOKEN": "secret-token-value"})
        seen["stderr"] = r.stderr
        return f"exit {r.returncode}\n{r.stdout}"
    monkeypatch.setattr(pass_vault, "run_with_secrets", run_with_secrets)
    out = asyncio.run(share.call("publish", {"content": "# Hello's \"world\"", "filename": "hello note.md",
                                             "title": "A note"}))
    assert out.splitlines()[0] == "published: https://share.example.com/s/abc123def456", out
    assert seen["refs"] == {"SHARE_TOKEN": "pass://Vault/Share API token/password"}
    assert "secret-token-value" not in seen["command"] and "--title A note" in seen["stderr"]
    assert "file: # Hello's \"world\"" in seen["stderr"] and "hello_note.md" in seen["stderr"]   # content survived quoting
    assert asyncio.run(share.call("check", {})) == "ok 18"                                       # token length only


def test_off_unless_configured():
    old = dict(config.C["share"])
    config.C["share"]["enabled"] = False
    try:
        assert asyncio.run(share.call("check", {})).startswith("ERROR: Share isn't configured")
    finally:
        config.C["share"] = old
