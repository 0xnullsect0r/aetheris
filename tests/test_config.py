"""Config layer and the generic rules enforced in code: defaults < config.yaml < env, prompt rendering, feature-
gated tools, the strict-tool guard, auto-acks, note lifetimes, outbound redaction, legacy-name DB
migration. Run: .venv/bin/python -m pytest -q tests/test_config.py"""
import asyncio
import os
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as brain_mod, config, db, prompts, ssh_access  # noqa: E402


def test_yaml_overrides_defaults_and_env_overrides_yaml():
    f = Path(tempfile.mkdtemp()) / "c.yaml"
    f.write_text("owner: {name: Sam}\nbudget: {daily_usd: 2}\nworkers: {model: sonnet}\n")
    os.environ["AETHERIS_WORKER_MODEL"] = "haiku"
    try:
        c = config.load(f)
    finally:
        del os.environ["AETHERIS_WORKER_MODEL"]
    assert c["owner"]["name"] == "Sam" and c["owner"]["timezone"] == "America/Los_Angeles"  # merged, not replaced
    assert c["budget"]["daily_usd"] == 2 and c["budget"]["monthly_usd"] == 50
    assert c["workers"]["model"] == "haiku"  # env wins


def test_defaults_are_generic():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import check_public
    c = config.load(Path("/nonexistent"))
    assert check_public.check_text("defaults", repr(c), []) == []   # no private IPs, ids or home paths
    assert c["ssh"]["hosts"] == {} and not c["community_watch"]["enabled"] and not c["self_evolve"]["enabled"]


def test_render_and_possessive():
    assert config.render("{owner_possessive} {name} on {workstation}, {Owner}") == \
        "Alex's Aetheris on the workstation, Alex"
    assert config.possessive("Chris") == "Chris'"
    assert config.render("{unknown} {owner}") == "{unknown} Alex"


def test_system_prompt_is_built_from_config():
    s = prompts.system_prompt()
    assert s.startswith("You are Aetheris Orchestrator, Alex's personal orchestrator agent (\"Aetheris\" for short)")
    for rule in ("HARD RULE: never leave Alex waiting", "Proactive", "memory action=promise", "Memory lifetimes",
                 "One agent per repository", "Never paste secrets", "lapses after 72 hours"):
        assert rule in s, rule
    assert "web (web server)" in s                      # ssh hosts from config
    assert "Community watcher" in s and "Testers" in s  # enabled in the test config
    assert "Proxmox" not in s and "Sunshine" not in s and "password vault" not in s  # disabled features


def test_tools_follow_features_and_strict_limits():
    names = [t["name"] for t in brain_mod.TOOLS]
    assert {"memory", "workers", "run_shell", "ssh", "community", "self_evolve"} <= set(names)
    assert "proxmox" not in names and "sunshine" not in names and "pass" not in names
    n, u = brain_mod.tool_limits()
    assert n <= brain_mod.STRICT_TOOL_MAX and u <= brain_mod.STRICT_UNION_MAX
    ssh = next(t for t in brain_mod.TOOLS if t["name"] == "ssh")
    assert "db | laptop | web" in ssh["description"]


def test_ssh_hosts_from_config():
    assert ssh_access.hosts()["db"] == ("root", "192.0.2.11", 2222)
    out = asyncio.run(ssh_access.run("nope", "true"))
    assert out.startswith("ERROR: unknown host") and "web" in out


def test_auto_ack_line():
    use = types.SimpleNamespace(name="ssh", input={"host": "web", "command": "uptime"})
    quick = types.SimpleNamespace(name="memory", input={"action": "list"})
    assert brain_mod.auto_ack_line([quick, use], True) == "-# On it: ssh web: uptime"
    assert brain_mod.auto_ack_line([quick], True) == ""
    assert brain_mod.auto_ack_line([use], False) == ""  # quiet channels


def test_note_default_lifetime():
    out = asyncio.run(brain_mod.brain._tool("memory", {"action": "remember", "kind": "note", "text": "deploy tonight",
                                                      "expires": None}, "test"))
    assert "expires" in out
    r = db.one("SELECT end_ts, created FROM memories ORDER BY id DESC LIMIT 1")
    assert abs((r["end_ts"] - r["created"]) - 72 * 3600) < 5
    out = asyncio.run(brain_mod.brain._tool("memory", {"action": "remember", "kind": "fact", "text": "likes tea",
                                                      "expires": None}, "test"))
    assert "expires" not in out


def test_outbound_redaction():
    from aetheris import bot
    t = "token ghp_abcdefghijklmnopqrstuvwxyz0123456789 and https://u:pw12345@x.example/ and commit 3f9a2b1"
    out = "\n".join(bot.chunks(t))
    assert "ghp_" not in out and "pw12345" not in out and "3f9a2b1" in out


def test_legacy_table_and_kv_migrate():
    p = Path(tempfile.mkdtemp()) / "old.db"
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE oldname_reports (id INTEGER PRIMARY KEY, summary TEXT);"
                    "INSERT INTO oldname_reports(summary) VALUES('boom');"
                    "CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT);"
                    "INSERT INTO kv VALUES('oldname_paused','true'),('oldname_seen:5','1'),('other','2');")
    db._migrate(c, {"tables": {"oldname_reports": "community_reports"}, "kv_prefixes": {"oldname_": "community_"}})
    assert c.execute("SELECT summary FROM community_reports").fetchone()[0] == "boom"
    keys = {r[0] for r in c.execute("SELECT k FROM kv")}
    assert keys == {"community_paused", "community_seen:5", "other"}, keys


def test_config_cli_get():
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert config.main(["get", "owner.name"]) == 0
    assert buf.getvalue().strip() == "Alex"


def test_example_config_matches_defaults():
    import yaml
    ex = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.example.yaml").read_text())

    def keys(d, pre=""):
        out = set()
        for k, v in d.items():
            out.add(pre + k)
            if isinstance(v, dict) and k not in ("hosts", "sites", "disks", "channels"):
                out |= keys(v, pre + k + ".")
        return out
    unknown = keys(ex) - keys(config.DEFAULTS)
    assert not unknown, f"example keys missing from DEFAULTS: {unknown}"
    missing = {k for k in keys(config.DEFAULTS) - keys(ex) if not k.startswith("secrets_vault.vital")}
    assert not missing, f"DEFAULTS keys not documented in config.example.yaml: {missing}"
