"""What is running: <major.minor from pyproject>.<build> (+commit), written at deploy time to aetheris/BUILD by
deploy/self-deploy.sh (the deployed copy has no .git). Falls back to the installed package version."""
import json
from pathlib import Path

BUILD = Path(__file__).with_name("BUILD")


_LOADED: dict | None = None


def info() -> dict:
    """{version, commit, built} of the RUNNING code: read once, when this process first asks (at startup), so a
    deploy that has written a new BUILD but not restarted yet never reports the new version."""
    global _LOADED
    if _LOADED is None:
        _LOADED = _read()
    return dict(_LOADED)


def _read() -> dict:
    try:
        d = json.loads(BUILD.read_text())
        if d.get("version"):
            return d
    except Exception:
        pass
    try:
        from importlib.metadata import version
        return {"version": version("aetheris"), "commit": "", "built": ""}
    except Exception:
        return {"version": "0", "commit": "", "built": ""}


def version() -> str:
    i = info()
    return i["version"] + (f"+{i['commit']}" if i.get("commit") else "")


def build_info(src: str) -> dict:
    """Computed from a git checkout at deploy time: major.minor from pyproject.toml, build = commit count, so every
    deploy of a new commit has a higher version, automatically."""
    import re
    import subprocess
    import time
    py = Path(src, "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"(\d+)\.(\d+)', py, re.M)
    major, minor = (m.group(1), m.group(2)) if m else ("0", "0")
    git = lambda *a: subprocess.run(["git", "-C", src, *a], capture_output=True, text=True).stdout.strip()  # noqa: E731
    count = git("rev-list", "--count", "HEAD") or "0"
    commit = git("rev-parse", "--short", "HEAD")
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    return {"version": f"{major}.{minor}.{count}", "commit": commit + ("-dirty" if dirty else ""),
            "built": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


if __name__ == "__main__":   # python -m aetheris.version write <src>  (self-deploy)  |  python -m aetheris.version
    import sys
    if sys.argv[1:2] == ["write"]:
        d = build_info(sys.argv[2] if len(sys.argv) > 2 else ".")
        BUILD.write_text(json.dumps(d) + "\n")
        print(d["version"] + "+" + d["commit"])
    else:
        print(version())
