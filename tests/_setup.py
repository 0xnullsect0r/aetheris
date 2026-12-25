"""Shared test environment: a throwaway data dir and a generic test config (never the real one).
Import it first: `import _setup  # noqa: F401` (tests/ is on sys.path when run as a script or under pytest)."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG = """
assistant: {name: Aetheris}
owner: {name: Alex, timezone: America/Los_Angeles}
workers: {host_label: the workstation, backend: cli}   # tests drive the CLI path unless they opt in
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
