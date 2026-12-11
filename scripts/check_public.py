#!/usr/bin/env python3
"""Privacy check for a public repo: fail if tracked files contain installation-specific data.

Generic checks (always): private/tailnet IPv4 addresses (RFC 1918, 100.64/10; RFC 5737 documentation ranges are
fine), Discord-style snowflake ids (17-20 digits), and /home/<user> paths other than placeholder users.
Personal checks (optional): every line of the denylist file ($AETHERIS_PRIVATE_TERMS, default
~/.config/aetheris/private-terms.txt) is a case-insensitive regex that must not appear: your names, hostnames,
domains, ids. Keep that file private.

Usage: python3 scripts/check_public.py [--staged]      exit 1 on findings
"""
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {"uv.lock", "check_public.py"}
ALLOW_USERS = {"alex", "you", "user", "aetheris", "runner", "<user>", "me"}
IP_RX = re.compile(r"(?<![\d.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\d.])")
SNOWFLAKE_RX = re.compile(r"(?<![\w.])\d{17,20}(?![\w])")
HOME_RX = re.compile(r"/home/([A-Za-z0-9_.-]+)")
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
PRIV_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]


def files() -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True).stdout
    return [ROOT / f for f in out.split("\0") if f and Path(f).name not in SKIP]


def terms() -> list[re.Pattern]:
    p = Path(os.environ.get("AETHERIS_PRIVATE_TERMS", Path.home() / ".config/aetheris/private-terms.txt"))
    if not p.exists():
        return []
    rx = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            rx.append(re.compile(line, re.I))
    return rx


def check_text(name: str, text: str, personal: list[re.Pattern]) -> list[str]:
    bad = []
    for i, line in enumerate(text.splitlines(), 1):
        for m in IP_RX.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            if any(ip in n for n in PRIV_NETS) and not any(ip in n for n in DOC_NETS) and not ip.is_loopback:
                bad.append(f"{name}:{i}: private/tailnet IP {ip}")
        for m in SNOWFLAKE_RX.finditer(line):
            bad.append(f"{name}:{i}: snowflake-like id {m.group(0)}")
        for m in HOME_RX.finditer(line):
            if m.group(1).lower() not in ALLOW_USERS:
                bad.append(f"{name}:{i}: home path {m.group(0)}")
        for rx in personal:
            if rx.search(line):
                bad.append(f"{name}:{i}: private term /{rx.pattern}/")
    return bad


def main() -> int:
    personal = terms()
    bad = []
    for f in files():
        try:
            text = f.read_text()
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        bad += check_text(str(f.relative_to(ROOT)), text, personal)
    for b in bad:
        print(b)
    print(f"check_public: {len(bad)} finding(s){'' if personal else ' (no private terms file; generic checks only)'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
