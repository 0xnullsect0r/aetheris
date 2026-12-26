#!/bin/bash
# Memory safety for the brain's VM (run once as root on the VM; idempotent, safe to run again):
#   1. zram swap (compressed RAM): ZRAM_GB (default: half the RAM, at least 4, at most 8 GB), zstd. Through
#      zram-generator when it is available (installed with apt/dnf if missing), else a small oneshot unit of our
#      own (aetheris-zram.service, zramctl). If zram can't be set up at all: a swapfile of SWAPFILE_GB (default 4).
#   2. vm.swappiness / page-cluster tuned for zram (sysctl.d/90-aetheris-zram.conf).
#   3. earlyoom: kill the agents' and the brain's Claude Code processes (claude/node) and browsers first, and avoid
#      the brain itself (comm "aetheris"), the control service ("aetheris-ctl"), sshd and system daemons.
#      earlyoom matches these regexes against the process name (/proc/PID/comm). A blanket --avoid on python3 would
#      also shield the agents' MCP servers, so it is not used: the brain runs as `aetheris`, not `python3`.
#      The previous /etc/default/earlyoom is kept once as /etc/default/earlyoom.aetheris-bak.
#   4. journald caps (journald.conf.d/90-aetheris.conf): 1 GB on disk, 128 MB in /run, a rate limit per service.
# Usage: sudo bash deploy/vm-memory.sh [--dry-run]
set -euo pipefail
DRY=; [ "${1:-}" = "--dry-run" ] && DRY=1
run() { if [ -n "$DRY" ]; then echo "+ $*"; else "$@"; fi; }
say() { echo "[vm-memory] $*"; }
[ "$(id -u)" = 0 ] || [ -n "$DRY" ] || { echo "run as root (sudo bash $0)"; exit 1; }

ram_kb=$(awk '/^MemTotal:/{print $2}' /proc/meminfo)
ram_gb=$(( (ram_kb + 1048575) / 1048576 ))
if [ -n "${ZRAM_GB:-}" ]; then zgb=$ZRAM_GB; else zgb=$(( ram_gb / 2 )); [ "$zgb" -lt 4 ] && zgb=4; [ "$zgb" -gt 8 ] && zgb=8; fi
say "RAM ${ram_gb} GB; zram target ${zgb} GB"

pkg_install() {
  if command -v apt-get >/dev/null; then run env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@"
  elif command -v dnf >/dev/null; then run dnf install -y -q "$@"
  elif command -v pacman >/dev/null; then run pacman -S --noconfirm --needed "$@"
  else return 1; fi
}

zram_active() { grep -q '^/dev/zram' /proc/swaps 2>/dev/null; }
gen_present() { ls /usr/lib/systemd/system-generators/zram-generator /lib/systemd/system-generators/zram-generator >/dev/null 2>&1; }

# ---------------------------------------------------------------- 1. zram
if zram_active; then
  say "zram swap already active: $(grep '^/dev/zram' /proc/swaps | awk '{printf "%s %d MB; ", $1, $3/1024}')"
else
  gen_present || pkg_install systemd-zram-generator 2>/dev/null || pkg_install zram-generator 2>/dev/null || true
  if gen_present; then
    say "configuring zram-generator (/etc/systemd/zram-generator.conf)"
    conf="[zram0]
zram-size = min(ram / 2, $((zgb * 1024)))
compression-algorithm = zstd
swap-priority = 100
"
    if [ -n "$DRY" ]; then echo "$conf"; else printf '%s' "$conf" > /etc/systemd/zram-generator.conf; fi
    run systemctl daemon-reload
    run systemctl start systemd-zram-setup@zram0.service || true
  else
    say "no zram-generator: installing aetheris-zram.service (zramctl)"
    unit="[Unit]
Description=zram swap for the Aetheris VM (deploy/vm-memory.sh)
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=-/sbin/modprobe zram
ExecStart=/bin/sh -c 'd=\$(zramctl --find --size ${zgb}G --algorithm zstd 2>/dev/null || zramctl --find --size ${zgb}G); mkswap \$d && swapon -p 100 \$d'
ExecStop=/bin/sh -c 'for d in \$(awk \"/^\\\\/dev\\\\/zram/{print \\\$1}\" /proc/swaps); do swapoff \$d; zramctl --reset \$d; done'

[Install]
WantedBy=multi-user.target
"
    if [ -n "$DRY" ]; then echo "$unit"; else printf '%s' "$unit" > /etc/systemd/system/aetheris-zram.service; fi
    run systemctl daemon-reload
    run systemctl enable --now aetheris-zram.service || true
  fi
  if [ -z "$DRY" ] && ! zram_active; then
    sf=/swapfile-aetheris; sgb=${SWAPFILE_GB:-4}
    say "zram did not come up; falling back to a ${sgb} GB swapfile at $sf"
    if ! grep -q "^$sf " /proc/swaps; then
      [ -f "$sf" ] || { fallocate -l "${sgb}G" "$sf" || dd if=/dev/zero of="$sf" bs=1M count=$((sgb * 1024)); chmod 600 "$sf"; mkswap "$sf"; }
      swapon "$sf"
    fi
    grep -q "^$sf " /etc/fstab || echo "$sf none swap sw,pri=10 0 0" >> /etc/fstab
  fi
fi

# ---------------------------------------------------------------- 2. sysctl for zram
sc=/etc/sysctl.d/90-aetheris-zram.conf
want="# deploy/vm-memory.sh: swap to compressed RAM early rather than evicting page cache; no readahead on zram
vm.swappiness = 150
vm.page-cluster = 0
"
if [ "$(cat "$sc" 2>/dev/null)" != "$(printf '%s' "$want")" ]; then
  say "writing $sc"
  if [ -n "$DRY" ]; then echo "$want"; else printf '%s' "$want" > "$sc"; sysctl -q -p "$sc" || sysctl -q vm.swappiness=100; fi
fi

# ---------------------------------------------------------------- 3. earlyoom
PREFER='(^|/)(claude|node|chrome|chromium|headless_shell|ffmpeg)$'
AVOID='(^|/)(aetheris|aetheris-ctl|sshd|systemd|systemd-.*|earlyoom|tailscaled|dbus-daemon|dbus-broker|init)$'
# no quotes inside: systemd splits $EARLYOOM_ARGS on whitespace and passes quote characters through literally
ARGS="-r 3600 -m 6,3 -s 10,5 --prefer $PREFER --avoid $AVOID"
command -v earlyoom >/dev/null || pkg_install earlyoom || say "WARNING: earlyoom is not installed and could not be"
if command -v earlyoom >/dev/null || [ -n "$DRY" ]; then
  f=/etc/default/earlyoom
  if [ -f "$f" ]; then say "earlyoom before: $(grep -E '^EARLYOOM_ARGS=' "$f" || echo '(no EARLYOOM_ARGS)')"; fi
  [ -f "$f" ] && [ ! -f "$f.aetheris-bak" ] && run cp -a "$f" "$f.aetheris-bak"
  line="EARLYOOM_ARGS=\"$ARGS\""
  if ! grep -qxF "$line" "$f" 2>/dev/null; then
    say "earlyoom after:  $line"
    if [ -z "$DRY" ]; then
      { grep -v '^EARLYOOM_ARGS=' "$f" 2>/dev/null || true; echo "$line"; } > "$f.new" && mv "$f.new" "$f"
    fi
    run systemctl enable earlyoom >/dev/null 2>&1 || true
    run systemctl restart earlyoom
  else
    say "earlyoom already configured"
  fi
fi

# ---------------------------------------------------------------- 4. journald caps
# The journal stays bounded on disk and in RAM (/run), and one runaway logger is rate-limited instead of filling it
# (measured 2026-12-26: 1.4 GB on disk, ~2.4k lines/h, mostly sshd sessions; the brain ~200 lines/h).
jd=/etc/systemd/journald.conf.d/90-aetheris.conf
jwant="# deploy/vm-memory.sh
[Journal]
SystemMaxUse=1G
SystemKeepFree=2G
RuntimeMaxUse=128M
MaxRetentionSec=1month
RateLimitIntervalSec=30s
RateLimitBurst=20000
"
if [ "$(cat "$jd" 2>/dev/null)" != "$(printf '%s' "$jwant")" ]; then
  say "writing $jd"
  if [ -n "$DRY" ]; then echo "$jwant"; else mkdir -p "$(dirname "$jd")"; printf '%s' "$jwant" > "$jd"; systemctl restart systemd-journald; journalctl --vacuum-size=1G >/dev/null 2>&1 || true; fi
fi

say "done. Swap now:"; cat /proc/swaps; free -h | sed -n '1,3p'
