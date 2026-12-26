# Aetheris config / runtime audit — 2026-12-26

Scope: the brain VM (`aetheris`, 10.83.6.40 / 100.104.112.17), AriPC (primary worker host, 100.110.178.75) and the
Proxmox home server (`proxmox`, 100.115.168.13, light worker host). I read the units, drop-ins, env files (names
only), config.yaml, journals, timers/cron, memory/swap/disk and the Tailscale paths, and sampled the live brain with
py-spy (read-only attach). I did not restart or deploy anything. There is one live change, on AriPC (F5).

Branch `fix/audit-config` has three commits (not deployed; they take effect at the next self-deploy):

| commit | fix |
|---|---|
| `152372c` | app thread list: reads the workers table once per call (F1) |
| `e9e869c` | control watchdog: backs off, then stops restarting a brain that is slow but alive (F2) |
| `2b8e401` | control service: remote kills get a 10 s ssh connect timeout and a 15 s budget (F4) |

Tests: `tests/test_control_service.py`, `tests/test_control.py`, `tests/test_app_archive.py`,
`tests/test_app_api.py`, `tests/test_agent_threads.py`, `tests/test_groups.py` and `tests/test_config*.py` pass
(new tests: `test_thread_list_reads_the_workers_table_once`,
`test_watchdog_backs_off_and_then_stops_restarting_a_slow_brain`, plus an extended remote-kill test). I did not run
the full suite: AriPC's /tmp was almost full (F6).

---

## F1. CRITICAL: the app's thread-list endpoint keeps the brain's event loop busy at 100% CPU (root cause of the kills)

**Evidence.** In a 30 s `py-spy record` of the live brain (PID 118220), 561 of 570 busy samples on the main thread
were in `threads_route` (`GET /app/v1/threads`, app_api.py:445), which runs `thread_list`, then `thread_obj`, then
`project_worker`/`title`/`_worker_rows`, ending in `db.one`/`kv_get`. Its main thread had averaged 67% CPU since
start. The unit used 10 min of CPU in 14 min of uptime. The cause is that every project re-read the whole `workers`
table (201 rows) about 4 times, and `threads.canonical()` did a kv read plus a JSON parse for every row. With
around 60 projects that is about 50k synchronous SQLite queries per request, all on the event loop. The app
refetches the list on every `threads_changed`.

**Risk.** /health (5 s timeout) fails while a request is in progress, so the control watchdog kills the brain (F2).
Discord, the API and voice also stall for seconds at a time.

**Fix (repo, `152372c`).** `thread_list()` groups all worker rows by canonical key once and keeps them in a memo
for the duration of the call. The function is synchronous, so nothing else can interleave on the loop.
`threads.canonical(project, al)` now takes the alias map, so loops read it once (`known_projects`,
`_pending_by_project`, `_rows_by_key`).

**Verified.** The new test asserts one workers-table read per `thread_list`, fewer than 400 kv reads for 30
workers and 10 projects (was thousands), that aliases still fold, and that the memo is cleared afterwards. The
existing app/thread tests pass. It is **not deployed yet**, so the live brain still has the problem.
**Follow-up:** move the app API's DB work off the loop (`asyncio.to_thread`) or cache the list per
`threads_changed` generation.

## F2. CRITICAL: the control watchdog was killing the brain every ~3 minutes

**Evidence** (VM journal, `aetheris-control` and `aetheris`):

```
01:10:02 brain health check failed (1 in a row, cpu 99.1%)
01:10:23 brain health check failed (2 in a row, cpu 97.0%)
01:10:23 aetheris.service: Sent signal SIGKILL to main process 115532 (aetheris) on client request.
01:10:23 aetheris.service: Killed unit cgroup with SIGKILL on client request.
... same at 01:13:49, 01:16:44, and again at 01:30:42 (NRestarts=4)
```

"On client request" means `systemctl --user kill -s KILL aetheris`, which is `Control.restart_brain()` called by
the watchdog. These were not OOM kills (no OOM in the journal, peak memory 4.2–5.6G against MemoryHigh 14G) and
not systemd's WatchdogSec (no SIGABRT; the loop kept pinging). The trigger was the "hot shortcut": 2 failed checks
at more than 90% CPU right after the 120 s startup grace. A cold start itself runs at 100% CPU, so every restart set
up the next one. Each restart also killed the brain's sub-brain CLI and in-flight tools (KillMode=control-group).

**Risk.** Restart storm. Owner messages are lost or cut off, startup work repeats, and the problem never clears.

**Fix (repo, `e9e869c`).** The hot shortcut needs 3 failures (`control.watchdog_hot_fails`, minimum 2). Each
watchdog restart within `control.watchdog_window_seconds` (1800) doubles the failures the next restart needs. After
`control.watchdog_max_restarts` (3) in the window, the watchdog stops restarting, writes a `brain_restart_withheld`
audit row and queues one notice to the owner. systemd's `WatchdogSec=90` still restarts a truly starved loop.
Documented in `config.example.yaml`, `config.py` defaults and `docs/deployment.md`.

**Verified.** New test: restarts happen after 3, 6 and 12 failures, then "withheld" with a single audit row and a
single notice, and restarts resume once the window has passed. Existing watchdog tests pass (the hot-CPU test was
updated from 2 to 3 failures). **Not deployed.** Until self-deploy restarts `aetheris-control`, the live watchdog
keeps the old behaviour. If storms recur before then, the stop-gap is to set `control.watchdog_cpu_percent: 1000`
(disables the hot shortcut) in config.yaml and restart only `aetheris-control`. I did not do this: the task said
not to touch the brain's control plane live.

## F3. HIGH: AriPC ↔ VM Tailscale is relayed through DERP (nyc / sea); no direct path

**Evidence.** `tailscale ping 100.104.112.17` from AriPC: `via DERP(nyc) in 883ms … direct connection not
established`. On the VM, `tailscale netcheck` shows public IP 23.161.184.9, **MappingVariesByDestIP: true** (hard
NAT at the VM's network edge), no port mapping, and nearest DERP nyc. The VM reports AriPC as `relay "sea"`, with
8.4 GB received from AriPC over the relay (that's the mirror). Fresh ssh logins measured 10.5–20.3 s from AriPC to
the VM and 4.2–6.4 s from the VM to AriPC. An `ssh -vvv` trace shows the time is all round trips (KEX ~1.8 s, each
auth step ~1 s). AriPC to Proxmox is direct (`via 192.168.0.200:41641 in 1ms`).

**Risk.** This explains "ssh from AriPC to the VM timed out twice". Any ssh with ConnectTimeout under ~20 s from
AriPC, or under ~8 s from the VM, fails intermittently. That affects the mirror, failover probes (10–20 s), the
control service (F4), and orchestrator tools that don't reuse the ControlMaster. All mirror traffic goes through a
relay.

**Fix: not done (network change, Ari's call).** Give the VM an endpoint that isn't hard-NATed: either a static
outbound NAT / port-forward of UDP 41641 to 10.83.6.40 at the VM's gateway (10.83.6.1), or a Tailscale peer relay
on a host with a direct path to both machines. The brain side already reuses connections (`host.ssh_opts`,
ControlMaster with ControlPersist=600), which hides most of this for the brain's own commands.

## F4. HIGH: the control service's remote kills could never succeed over the relay

**Evidence.** `kill_remote_sub_brain` / `kill_remote_tools` used `ConnectTimeout=3` with a 4 s budget. A fresh
login from the VM to AriPC takes 4–6 s (F3). The control service can't share the brain's ControlMaster, because
it dies with the brain's cgroup on a hard restart.

**Risk.** The owner's forced Stop leaves remote brain tool commands and the sub-brain running on AriPC.

**Fix (repo, `2b8e401`).** `REMOTE_CONNECT=10`, `REMOTE_TIMEOUT=15` (the kills run in parallel). **Verified** by
test. Side effect: a forced Stop can now take up to ~15 s to return. Whatever calls `AETHERIS_CONTROL_URL` (the web
app, not in this repo) should allow at least 20 s.

## F5. MEDIUM: the mirror wasted ~30 s per pass on a dead LAN address. FIXED LIVE on AriPC

**Evidence.** `mirror.dest: aric@10.83.6.40`, but AriPC has had no route to 10.83.6.0/24 since 2026-12-16 (noted
in `~/.ssh/config`; `ip route get 10.83.6.40` goes out the default gateway, ping times out). The journal shows
`mirror: switching to aric@100.104.112.17` 39 times in 3 h. Every pass (timer every 2 min) waited 30 s first, and
some passes failed outright with `destination unreachable: ssh rc 255`.

**Change (AriPC, live).** In `~/.config/aetheris/config.yaml`, `mirror.dest` and `mirror.dest_alt` are swapped:
Tailscale first, LAN address kept as the fallback. Backup: `~/.config/aetheris/config.yaml.bak-20261226-audit-mirror`.
**Rollback:** `cp -p ~/.config/aetheris/config.yaml.bak-20261226-audit-mirror ~/.config/aetheris/config.yaml`.
**Verified:** the YAML parses (`dest aric@100.104.112.17, dest_alt ['aric@10.83.6.40']`). Each mirror pass is a
new process, so the next pass picks it up; nothing was restarted. Note: self-deploy ships this file to the VM as
its config.yaml, which is harmless (the VM doesn't run the mirror sender).

## F6. MEDIUM: AriPC /tmp (tmpfs, RAM-backed) is 98% full

**Evidence.** `tmpfs 31G 31G 833M 98% /tmp`; `free` shows 23 GiB "shared" and 8.2 GiB in zram swap. Largest
directories: `/tmp/calatest` 11G (modified today 01:11), `/tmp/aa-cell-*` about 10G in total (agent scratch from
2026-12-25 10:34–14:03). A test run here failed to write 145 MB into /tmp.

**Risk.** It holds RAM away from agents and pushes the system into swap. Any agent or tool that writes to /tmp
fails with ENOSPC.

**Fix: not done.** These belong to other agents' work, and the task said not to touch other agents. Recommendation:
delete `/tmp/aa-cell-*` once their projects are confirmed finished, move large test scratch to disk (`TMPDIR`
under `~/.cache`), and add a `tmpfiles.d` age rule for `/tmp/aa-cell-*`.

## F7. MEDIUM: spend caps are configured in three places and disagree

**Evidence.** VM `config.yaml` has `budget: {daily_usd: 5, monthly_usd: 50}`. VM `aetheris.env` has `DAILY=5,
MONTHLY=500`. The drop-in `aetheris.service.d/caps.conf` has `DAILY=100000, MONTHLY=500`. `config._load_env` uses
`os.environ.setdefault`, so the systemd drop-in wins over aetheris.env, and the environment wins over config.yaml.
**Effective caps: daily none (100000), monthly $500.** The `caps.conf.bak-*` history shows this was set on purpose
(100000/100000, then /70, then /500).

**Risk.** Anyone reading config.yaml or aetheris.env sees a $5 daily cap that doesn't apply.

**Fix: not done (money).** Pick one source. Recommendation: keep caps only in `caps.conf` and delete the two
`AETHERIS_*_CAP_USD` lines from aetheris.env and the `budget:` line from config.yaml (or set them to the same
values).

## F8. MEDIUM: memory overcommit if failover puts workers on the VM

**Evidence.** The VM has 23 GiB RAM and 4 GiB swap. The brain unit allows `MemoryHigh=60%` (14G) and
`MemoryMax=75%` (17.6G); there is no `50-limits.conf` drop-in, so these are the unit defaults. When the standby
takes over (`workers.standby`, user `aric@` on the same VM), agents use the AriPC host's limits, which here are the
defaults (`slice_memory_high 70%`, `max 80%`, about 16.5G/18.8G of VM RAM). Together that can reach 35G on a 23G
machine. earlyoom (`-m 6,3`, prefers claude/node, avoids `aetheris`) is the only safeguard. The control service's
process name is `python`, so earlyoom's avoid list doesn't cover it (it is small: MemoryMax 192M).

**Fix: recommendation.** Give the standby its own `limits:` in `workers.standby` (for example `slice_memory_high:
6G, slice_memory_max: 8G`), so the brain keeps its headroom. Brain peak use today was 5.6G, so `deploy.memory_high:
8G / memory_max: 12G` would also be reasonable. Neither is applied.

## F9. LOW: journald rate limiting hit by a log flood (already fixed in code)

**Evidence.** VM, 2026-12-24 23:57: `Suppressed 356731 messages from user@1000.service`, from `worker w5200 read
error readuntil() called while another coroutine is waiting` in a tight loop. The current code caps it
(`workers.py:1148–1151`, gives up after N errors in a row); there were 0 such lines on 12-25 and 12-26. Journal
disk use is 1.4G on the VM (default caps; 92G free) and 44M on AriPC. **No change needed.** Default journald limits
are fine; while a flood lasts it does hide other log lines.

## F10. LOW: units and timers per host

- **VM.** The live `aetheris.service` and `aetheris-control.service` match the repo exactly. `aetheris-recall.timer`
  runs every 30 min (Nice 19, CPUQuota 200%, 3 h timeout). There is a stale `aetheris-recall.timer.d/override.conf.retired-20261211`
  (not loaded: wrong suffix, harmless). No crontab binary, no failed units. `StartLimitIntervalSec=0` with
  `Restart=always` means no start limit at all: a real crash loop restarts forever every 5 s. That is acceptable
  now that F2's backoff covers the watchdog side. Swap 4G, 0 used. CPU/memory pressure is about 0.
- **AriPC.** `aetheris-fence.timer` (30 s) and `aetheris-mirror.timer` (2 min after the previous pass) are healthy
  apart from F5. Two stale failed units, `aetheris-agent-w6de1-…` and `linkd-test.service` (`systemctl --user
  reset-failed` clears them; left alone). `aripc-keyring-watchdog.timer` runs every minute (60 runs/h of journal
  noise, harmless). The agents slice is `MemoryHigh 70% / Max 80% / CPUQuota 2560% / TasksMax 16384` (28G in use).
  zram swap is 62G with swappiness 133. **earlyoom and systemd-oomd are both active** (oomd watches
  user@1000.service at 80% pressure for 20 s). No kills in 7 days; two killers is redundant but not harmful so far.
- **Proxmox.** User `aetheris` lingers. `aetheris-lanes` is running; the agents slice is `MemoryHigh 10G / Max 12G /
  CPUQuota 960%`, matching config. No user timers (the mirror/fence run only on the primary, as designed). The host
  has 99G of 125G RAM used and load around 8 (other VMs; enough headroom for 3 agents). Root cron.d: vzdump,
  ha-backup-pull, zfsutils, e2scrub. Nothing Aetheris-specific.

## F11. LOW: deploy path

`deploy/self-deploy.sh`: runs preflight tests and the privacy check, takes a lock, snapshots code and config,
restarts only when idle via `POST /restart`, health-checks, rolls back code + config + unit on failure, and restarts
`aetheris-control` on every deploy (which picks up F2/F4). Findings:

- The rsync to the VM has no `--delete` (`self-deploy.sh:70`), so files deleted in the repo stay on the VM and stay
  importable. Low risk, but stale modules can mask import errors that only fail on a fresh install. The standby
  sync in `failover.sync_code` does use `--delete`.
- `~/aetheris` on the VM is not a git checkout, so the only record of what's deployed is `/health_info`. Writing a
  `DEPLOYED` file with the commit hash would help.
- The deploy's own brain restarts don't count toward the watchdog's restart budget (correct).

## Not covered / not changed

- The VM's `aric` user units (standby) weren't readable as `aetheris`.
- The web app's control-call timeout (F4) is in the app repo, not here.
- Live stop-gaps for F2 (hot shortcut) and F6 (/tmp cleanup) are left for Ari.

---

## Follow-up (2026-12-26, after Ari's decisions, relayed by Aetheris)

| item | decision | done | rollback |
|---|---|---|---|
| deploy `fix/audit-config` | Aetheris deploys it with self-deploy; the worker doesn't touch the brain | not deployed by me | - |
| F3 UDP 41641 forward | skipped: needs firewall access Ari doesn't have yet; the relay works | **open, handoff item** | - |
| F7 spend caps | one source: VM `aetheris.service.d/caps.conf` (daily 100000 = no cap, monthly $500); `aetheris.env` and `config.yaml` `budget:` now mirror it | VM `aetheris.env` DAILY 5 -> 100000; `budget: {daily_usd: 100000, monthly_usd: 500}` in VM and AriPC `config.yaml` (AriPC's is what self-deploy ships). Effective caps unchanged, so no restart needed | VM: `~/.config/aetheris/aetheris.env.bak-20261226-audit-caps`, `config.yaml.bak-20261226-audit-standby-caps`; AriPC: `~/.config/aetheris/config.yaml.bak-20261226-audit-standby-caps` |
| F6 AriPC /tmp | delete stale scratch no process has open | removed `/tmp/aa-cell-{audit,hardening,hooks,image,master-api,recall,retention}` and `/tmp/calatest` (QEMU test disk). Before deleting I checked that no process had a cwd, open fd or mmap in them, nothing had been modified in the last 30 min, and none was a git worktree. `/tmp` went from 97% to 31% (21G freed); RAM `free` went from 1.1G to 23G | none (scratch) |
| F8 standby limits | 6G/8G | new `workers.standby.limits` (commit `e15061f`, with test): an override that applies only while failed over. Set to `{slice_memory_high: 6G, slice_memory_max: 8G}` in AriPC and VM `config.yaml`. Takes effect once the code is deployed | same backups as F7 |
