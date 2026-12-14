"""Offline: the reported version reflects what runs. self-deploy writes aetheris/BUILD (major.minor from
pyproject + commit count + commit); the app's /info and /health_info read it (fallback: the package version)."""
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import version as V  # noqa: E402


def test_build_info_from_a_git_checkout():
    d = tempfile.mkdtemp()
    open(os.path.join(d, "pyproject.toml"), "w").write('[project]\nname = "x"\nversion = "1.4.0"\n')
    run = lambda *a: subprocess.run(["git", "-C", d, *a], capture_output=True, check=True)  # noqa: E731
    run("init", "-q")
    for i in range(3):
        open(os.path.join(d, "f"), "w").write(str(i))
        run("add", "-A")
        run("-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", f"c{i}")
    info = V.build_info(d)
    assert info["version"] == "1.4.3" and len(info["commit"]) >= 7 and not info["commit"].endswith("-dirty")


def test_running_version_prefers_the_build_file():
    orig = V.BUILD
    p = tempfile.mktemp()
    V.BUILD = __import__("pathlib").Path(p)
    try:
        open(p, "w").write(json.dumps({"version": "0.3.99", "commit": "abc1234", "built": "now"}))
        V._LOADED = None
        assert V.version() == "0.3.99+abc1234" and V.info()["built"] == "now"
        # a deploy writes a new BUILD before the restart: the running process still reports what it loaded
        open(p, "w").write(json.dumps({"version": "0.3.100", "commit": "def5678", "built": "later"}))
        assert V.version() == "0.3.99+abc1234"
        os.unlink(p)
        V._LOADED = None
        assert V.version()                                    # falls back to the package version
    finally:
        V.BUILD = orig
        V._LOADED = None


def test_self_deploy_writes_the_build_version():
    src = open(os.path.join(os.path.dirname(__file__), "..", "deploy", "self-deploy.sh")).read()
    assert "-m aetheris.version write" in src
