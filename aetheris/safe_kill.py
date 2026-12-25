"""Safe process killing: a broad `pkill -f claude` (or killall python, kill -9 -1, ...) run by the brain on a host
would also end the brain's own Claude Code session, every agent and the orchestrator itself.

check(cmd) -> None when the command is fine, else why it was refused (brain run_shell / ssh call this first).
Narrow it (a PID, a session id, a full path) or use the helper, which never kills itself, its ancestors, the
orchestrator or any agent/brain session:

    python -m aetheris.safe_kill [--signal TERM] [--dry-run] PATTERN

A command that really means it can say so with the marker `# aetheris:allow-kill`.
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import sys
from pathlib import Path

ALLOW = "aetheris:allow-kill"
# what a careless pattern must never match: the brain's/agents' Claude Code sessions, the orchestrator, ssh links
PROTECTED = [
    "claude -p --input-format stream-json --output-format stream-json --resume SESSION",
    "/home/user/.local/bin/claude --output-format stream-json --verbose --input-format stream-json",
    "node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js",
    "/home/user/aetheris/.venv/bin/python -m aetheris.main",
    "/home/user/aetheris/.venv/bin/python -m aetheris.agent_runner serve w1234 1",
    "python3 -m aetheris.worker_mcp",
    "ssh -o BatchMode=yes -o ServerAliveInterval=15 workstation exec python -m aetheris.agent_runner attach",
    "sshd: user@notty", "/usr/bin/sshd -D", "tmux new-session -d -s agents", "systemd --user",
]
PROTECTED_NAMES = {"claude", "node", "python", "python3", "ssh", "sshd", "bash", "sh", "systemd", "tmux", "aetheris"}
KILL_RX = re.compile(r"(?:^|[\s;&|(`'\"])(pkill|killall|kill)\b([^;&|\n`)]*)")
# options that take a value (the value is not a pattern)
VALUE_OPTS = {"pkill": {"-u", "-U", "-g", "-G", "-P", "-s", "-t", "-F", "--euid", "--uid", "--group", "--pgroup",
                        "--parent", "--session", "--terminal", "--pidfile", "--signal", "--ns", "--nslist"},
              "killall": {"-u", "--user", "-s", "--signal", "-o", "--older-than", "-y", "--younger-than",
                          "-n", "--ns"}}
USER_OPTS = {"-u", "-U", "--euid", "--uid", "--user"}


def check(cmd: str) -> str | None:
    if not cmd or ALLOW in cmd:
        return None
    for m in KILL_RX.finditer(cmd):
        tool, rest = m.group(1), m.group(2)
        try:
            args = shlex.split(rest)
        except ValueError:   # an unbalanced quote (the kill sat inside bash -c "..."): split plainly
            args = [a.strip("'\"") for a in rest.split()]
        if tool == "kill":
            if any(a in ("-1", "0") or a == "-9" and "-1" in args for a in args) and "-1" in args:
                return "`kill ... -1` would kill every process of the user, including this session"
            continue
        full = "-f" in args or "--full" in args or any(a.startswith("-") and not a.startswith("--") and "f" in a[1:]
                                                        and a not in VALUE_OPTS.get(tool, ()) for a in args)
        pats, by_user, skip = [], False, False
        for a in args:
            if skip:
                skip = False
                continue
            if a in VALUE_OPTS.get(tool, ()):
                skip = True
                by_user = by_user or a in USER_OPTS
                continue
            if a.startswith("--") and "=" in a:
                by_user = by_user or a.split("=")[0] in USER_OPTS
                continue
            if a.startswith("-") or re.fullmatch(r"\d+|[A-Z]+", a):
                continue
            pats.append(a)
        if by_user and not pats:
            return f"{tool} by user only would kill every process of that user, including this session"
        for p in pats:
            if tool == "killall" or not full:
                if p.lower() in PROTECTED_NAMES or any(p.lower() in n for n in PROTECTED_NAMES if len(p) >= 3):
                    return (f"`{tool} {p}` matches processes named like '{p}', which includes the brain's own "
                            "session, the agents or the orchestrator")
                continue
            try:
                rx = re.compile(p)
            except re.error:
                rx = re.compile(re.escape(p))
            hit = next((s for s in PROTECTED if rx.search(s)), None)
            if hit:
                return (f"`pkill -f {p}` also matches protected processes (e.g. \"{hit[:60]}\"): the brain's own "
                        "Claude session, the agents or the orchestrator")
    return None


def refusal(why: str) -> str:
    return (f"ERROR: not run: {why}. Kill by PID or a narrower pattern (a session id, a full path), or use "
            "`python -m aetheris.safe_kill PATTERN` on that host (it never kills itself, the orchestrator or any "
            f"agent/brain session). Add `# {ALLOW}` only if you truly mean every match.")


def _protected_pids() -> set[int]:
    out = set()
    pid = os.getpid()
    while pid > 1:   # ourselves and our ancestors (the shell, sshd, the session running us)
        out.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            env = (p / "environ").read_bytes() if os.access(p / "environ", os.R_OK) else b""
        except OSError:
            continue
        if "aetheris" in cmd or b"AETHERIS_WORKER_ID=" in env or re.search(r"(^|/)claude(\s|$)", cmd) \
                or "claude-code" in cmd:
            out.add(int(p.name))
    return out


def _children() -> dict[int, list[int]]:
    kids: dict[int, list[int]] = {}
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            ppid = int((p / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        kids.setdefault(ppid, []).append(int(p.name))
    return kids


def _ancestors() -> set[int]:
    out, pid = set(), os.getpid()
    while pid > 1:
        out.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def tree(*roots: int) -> list[int]:
    """roots and every live descendant of them (collected before anything is killed: a killed parent's children
    are re-parented to init and could no longer be found). Never ourselves or one of our ancestors."""
    kids, keep = _children(), _ancestors()
    seen: list[int] = []
    todo = [r for r in roots if r and r > 1]
    while todo:
        pid = todo.pop()
        if pid in seen or pid in keep:
            continue
        seen.append(pid)
        todo += kids.get(pid, [])
    return seen


def kill_tree(*roots: int, sig: int = signal.SIGKILL) -> list[int]:
    """Send sig (default SIGKILL: no handler can delay it) to roots and all their descendants. -> pids signalled."""
    done = []
    for pid in tree(*roots):
        try:
            os.kill(pid, sig)
            done.append(pid)
        except OSError:
            pass
    return done


def main(argv: list[str]) -> int:
    sig, dry, pats = signal.SIGTERM, False, []
    it = iter(argv)
    for a in it:
        if a == "--signal":
            sig = getattr(signal, "SIG" + next(it).upper().removeprefix("SIG"))
        elif a == "--dry-run":
            dry = True
        else:
            pats.append(a)
    if len(pats) != 1:
        print(__doc__)
        return 2
    rx = re.compile(pats[0])
    keep = _protected_pids()
    killed, spared = [], []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        if not cmd or not rx.search(cmd):
            continue
        pid = int(p.name)
        if pid in keep:
            spared.append(f"{pid} {cmd[:80]}")
            continue
        if not dry:
            try:
                os.kill(pid, sig)
            except OSError:
                continue
        killed.append(f"{pid} {cmd[:80]}")
    print(("would kill" if dry else "killed") + f" {len(killed)}:\n" + "\n".join(killed)
          + (f"\nspared {len(spared)} protected:\n" + "\n".join(spared) if spared else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
