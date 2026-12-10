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
assistant: {name: Jarvis}
owner: {name: Alex, timezone: America/Los_Angeles}
workers: {host_label: the workstation}
discord: {bridged_channels: [4242]}
ssh:
  enabled: true
  hosts:
    web: {user: root, address: 192.0.2.10, description: web server}
    db: {user: root, address: 192.0.2.11, port: 2222}
    laptop: {user: alex, address: 192.0.2.12}
proactive: {probe_hosts: [laptop, web, db], quiet_hosts: [laptop]}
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

if not os.environ.get("JARVIS_TEST_SETUP"):
    os.environ["JARVIS_TEST_SETUP"] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-test-"))
    (tmp / "config.yaml").write_text(CONFIG)
    os.environ["JARVIS_CONFIG"] = str(tmp / "config.yaml")
    os.environ["JARVIS_ENV"] = "/nonexistent"
    os.environ.setdefault("JARVIS_DATA", tempfile.mkdtemp())
    os.environ.setdefault("JARVIS_ARCHIVE", tempfile.mkdtemp())
    os.environ.setdefault("JARVIS_TRANSCRIPTS", tempfile.mkdtemp())
    os.environ.update(DISCORD_GUILD_ID="1", DISCORD_OWNER_ID="9", JARVIS_WORKER_HOST="", DISCORD_APP_ID="1234")
    for k in ("JARVIS_API_HOST", "JARVIS_WORKER_API_URL", "JARVIS_REMOTE_DIR", "JARVIS_IGNORE_CHANNELS"):
        os.environ.pop(k, None)
