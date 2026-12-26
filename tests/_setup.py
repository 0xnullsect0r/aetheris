"""Shared test environment: a throwaway data dir and a generic test config (never the real one).
Import it first: `import _setup  # noqa: F401` (tests/ is on sys.path when run as a script or under pytest)."""
import os
# tests never load this host's real worker login (agent_runner.worker_env): it must not reach a test or a log
os.environ["AETHERIS_WORKER_ENV"] = "/nonexistent/aetheris-worker.env"
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pin_checkout():
    """Make this checkout's `aetheris` the only one importable. It is a namespace package (no __init__.py), so any
    other sys.path entry holding an aetheris/ dir (e.g. PYTHONPATH pointing at a deployed copy) merges into it and
    can shadow or add modules: the tests would then silently test the wrong code."""
    def foreign(entry):
        try:
            d = Path(entry or ".").resolve()
        except OSError:
            return False
        return d != ROOT and (d / "aetheris").is_dir()
    sys.path[:] = [e for e in sys.path if not foreign(e)]
    while str(ROOT) in sys.path:
        sys.path.remove(str(ROOT))
    sys.path.insert(0, str(ROOT))
    for name, mod in list(sys.modules.items()):   # anything already imported from elsewhere is dropped
        if name == "aetheris" or name.startswith("aetheris."):
            f = getattr(mod, "__file__", None)
            if f and not Path(f).resolve().is_relative_to(ROOT):
                del sys.modules[name]
    import aetheris
    paths = [Path(p).resolve() for p in aetheris.__path__]
    if set(paths) != {ROOT / "aetheris"}:   # the checkout only (it may be listed twice: tests/ and the editable install)
        raise SystemExit(f"tests/_setup.py: `aetheris` resolves to {paths}, not this checkout ({ROOT / 'aetheris'}). "
                         "Unset PYTHONPATH (scripts/test.sh does).")


_pin_checkout()

CONFIG = """
assistant: {name: Aetheris}
owner: {name: Alex, timezone: America/Los_Angeles}
workers: {host_label: the workstation, backend: sdk, login_check: false}   # SDK only; login check off (tests opt in)
discord: {bridged_channels: [4242]}
ssh:
  enabled: true
  hosts:
    web: {user: root, address: 192.0.2.10, description: web server}
    db: {user: root, address: 192.0.2.11, port: 2222}
    laptop: {user: alex, address: 192.0.2.12}
proactive: {probe_hosts: [laptop, web, db], quiet_hosts: [laptop], verify_seconds: 0, judgement_wait_seconds: 0}
threads:
  families:
    - {pattern: '^(the-)?(old-?name|new-?name)\\b', key: new-name, title: New Name}
community_watch:
  enabled: true
  guild_id: 2
  name: Testers
  description: the test community
  project: TestProject
  repo: ~/TestProject
  reports_dir: ~/Projects/community-reports
self_evolve: {enabled: true}
"""

if not os.environ.get("AETHERIS_TEST_SETUP"):
    os.environ["AETHERIS_TEST_SETUP"] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="aetheris-test-"))
    (tmp / "config.yaml").write_text(CONFIG)
    os.environ["AETHERIS_CONFIG"] = str(tmp / "config.yaml")
    os.environ["AETHERIS_ENV"] = "/nonexistent"
    made = [tmp]
    for var in ("AETHERIS_DATA", "AETHERIS_ARCHIVE", "AETHERIS_TRANSCRIPTS"):
        if not os.environ.get(var):
            os.environ[var] = tempfile.mkdtemp(prefix="aetheris-test-")
            made.append(Path(os.environ[var]))

    def _cleanup(paths=tuple(made)):
        # each test file runs in its own process (scripts/test.sh): without this every run left ~6 MB-0.5 GB of
        # databases and models in /tmp (a RAM-backed /tmp filled up)
        import shutil
        for p in paths:
            shutil.rmtree(p, ignore_errors=True)
    import atexit
    atexit.register(_cleanup)
    os.environ.update(DISCORD_GUILD_ID="1", DISCORD_OWNER_ID="9", AETHERIS_WORKER_HOST="", DISCORD_APP_ID="1234")
    for k in ("AETHERIS_API_HOST", "AETHERIS_WORKER_API_URL", "AETHERIS_REMOTE_DIR", "AETHERIS_IGNORE_CHANNELS"):
        os.environ.pop(k, None)
