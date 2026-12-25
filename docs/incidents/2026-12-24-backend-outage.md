# Incident: backend unreachable for about 22 minutes (2026-12-24 23:40 to 2026-12-25 00:02, US Pacific)

Status: resolved. The code fix is in commit `69847ef` (branch `fix-stops`; it was running on the brain VM from about 23:58).

## Summary

The web app still loaded, but it said it could not reach Aetheris. The orchestrator process ("the brain") was still running.
Its asyncio event loop was stuck in a busy loop and never yielded, so the HTTP API, health checks, chat, audit writes and
everything else on that loop stopped answering.

The busy loop came from a race. Two messages were queued for the same agent while the workstation was over its load limit. When
capacity came back, both messages started that agent at the same moment. That gave two detached agent units and two readers on
one stdout stream. The second `StreamReader.readline()` raises `RuntimeError: readuntil() called while another coroutine is
already waiting for incoming data` immediately and without awaiting anything. The read loop caught it as a generic
"read error", logged a warning and ran `continue`, so it never yielded back to the event loop.

Two things happened at the same time, but neither caused the outage:

- The workstation (the worker host) was badly overloaded, with load in the hundreds and systemd-oomd killing agents.
- The brain VM's memory looked full in the hypervisor's view.

The brain VM itself had plenty of free memory and CPU headroom, and SSH to it kept working.

The recovery had one more problem. A minute after the fixed build came up, the brain read a stale journal and rebooted its own
VM through the hypervisor API. That added about a minute of downtime.

## Root causes, ranked

### 1. The event loop starved on a duplicate stream reader (primary)

Evidence from the brain VM's user journal for the service:

```
23:39:56,420 INFO  aetheris.workers: worker <A> started detached pid=...551
23:39:56,436 INFO  aetheris.workers: worker <A> started detached pid=...554      <- same agent, second start 16 ms later
23:39:56,440 INFO  aetheris.workers: worker <B> started detached pid=...558      <- a second agent, also started twice
23:39:56,455 WARNING aetheris.workers: worker <A> read error readuntil() called while another coroutine is already waiting for incoming data
... repeated 1,424,992 times (stored) until 23:58:28
```

- journald stored exactly 75,000 lines a minute from 23:40 to 23:56 because it was rate-limiting. It also logged
  `Suppressed NNN messages from user@1000.service` every 30 s, 37 times, for 14,260,529 dropped messages in total. Stored
  plus dropped comes to about 15.7 M log lines in 18.5 minutes, roughly 14,000 a second, all from one coroutine.
- Every flood line names the same agent (A). Agent B was also started twice, and two units for each of A and B are visible on the
  workstation. B's second reader did not spin.
- The audit table has **0 rows between 23:39:57 and 23:58:35**. The previous 30 minutes averaged about 26 rows a minute. Every
  actor writes through the same loop, so nothing was recorded at all: no worker deliveries, no API calls, no owner input.
- Why the start ran twice: at 23:32 to 23:35 the brain started or resumed several agents. The workstation was over its load
  limit, so each one went into `capacity_wait`, for example `the worker host is loaded (82.5 on 32 CPUs)`. The brain then also
  sent each waiting agent a second "start now" message. At 23:39:56 the capacity wave released all the waiting messages at once.
  Each message called `Worker.ensure_running()`, and nothing serialised those calls, so both started the agent.
- The same race already happened at 23:35:56. One agent was started twice and logged `link to its detached agent dropped (rc=1);
  re-attaching`. It got through that time because its second reader hit the re-attach path instead of the error loop.

### 2. The recovery was slowed by a stale journal and the brain rebooting its own VM (secondary, about 1 extra minute)

- The fixed build was copied to the VM (file mtime 23:47:42) and the service restarted at about 23:58:30. The old process's last
  flood line is at 23:58:28, and the new process loaded its credentials at 23:58:36. The new process's own startup lines, and
  systemd's stop and start lines for the restart, **never reached the journal**: the next stored line for the unit is at 00:00:19.
- The new process spent its first two minutes re-attaching to 15 running agents by replaying their stream files from saved byte
  offsets (`runner_reattach … from byte 13815330` and similar, 23:58:40 to 00:00:59). During that time it ran at more than 100%
  CPU with about 3.8 GB RSS and its health check timed out. Its unit later reported a `5.3G memory peak` over a 2.5-minute life.
- At 23:58:47 the brain ran `journalctl --user -u aetheris.service -n 25`. The newest entries were still the old process's flood
  lines. At 23:59:35 it read the VM's status from the hypervisor API, and at **00:00:57 it called `POST …/qemu/<vm>/status/reboot`**
  (audit `brain|tool:proxmox`). The hypervisor task log shows the matching `qmreboot` made with the brain's API token. The guest
  logged `guest-shutdown called` at 00:01:05 and powered off at 00:01:14. A minute earlier, at 00:00:34, an agent working on
  Aetheris had already concluded "the new process is working … journald was most likely rate-limiting".
- The VM came back at 00:01:31, the service started at 00:01:34, the API was listening at 00:01:42, and failover reported
  `primary up` at 00:01:53.

## Contributing factors (not causes)

- **Workstation overload.** At 23:33 every active agent was told to run the maximum number of parallel subagents ("20+"), and six
  more builders were resumed. About 20 agent units were running at once with no per-unit memory or CPU limits
  (`MemoryMax=infinity`). Peak memory per unit reached 14.5 G, 14.0 G, 13.8 G, 13.4 G, 12.2 G and 11.2 G on a host with 62 GB of
  RAM. Available memory fell to 5.7% at 23:41. earlyoom's SIGTERM to a Gradle JVM failed (`process … did not exit`).
  systemd-oomd killed one whole agent unit at 23:41:08 (`killed 1383 process(es) in this unit`), another at 23:56:51 and a third at
  00:06:13. The kernel logged hung tasks (`dockerd … blocked for more than 122 seconds`) at 23:43 and 23:46. Agents reported load
  632 shortly before midnight, and 224 was measured at 00:04. The brain VM's watcher logged the workstation "went down" at 23:40,
  23:44 and 23:57, and the VM's tailscaled timed out opening SSH to it at 23:40:59. **The SSH timeouts seen during the incident
  were most likely to the workstation**: the brain VM's sshd accepted logins every minute through the whole outage. The overload
  is what put agents into `capacity_wait`, which caused the duplicate messages and the wave that triggered cause 1.
- **The brain VM's memory looked full but was not.** The VM had 16 GiB (guest `MemTotal` 16425 MiB). Its earlyoom reported about
  5.6 GB available (47 to 48%) every minute through the outage, with no OOM and no earlyoom action. The hypervisor's "used"
  figure of 13.4 to 15.9 GB counts guest page cache, so "almost no free memory" in the hypervisor UI was cache. That cache comes
  from the journal flood and from the workstation's mirror, which copies agent sessions and repos to the VM every 30 to 60 s. The
  VM's RAM was raised to 24 GiB by a configuration change made outside Aetheris (there is no audit row and no hypervisor task for
  it). The 00:01 reboot applied it. The "about 12 GB" in earlyoom lines is earlyoom's "user mem total", not the VM's size.
- **The brain VM's CPU was busy before the incident.** The hypervisor reported 75 to 95% of 8 vCPUs from 23:18. A memory reindex
  job (`aetheris-recall`) had been embedding at about 1 item a second since 22:05 and used 3 h 53 min of CPU before the reboot.
- **journald rate-limits per unit.** The brain runs as a user unit, so its flood exhausted the `user@1000.service` budget. That
  hid the restart itself and the new process's startup, and anyone reading the journal tail, human or AI, saw stale data.
- **No watchdog, no memory cap.** The unit has `Restart=always` but no `WatchdogSec=` and no `MemoryMax=`. A process that is alive
  but wedged is never restarted. On Dec 16 the kernel OOM killer twice killed the brain (17:19 `anon-rss:2498612kB`, 17:37
  `anon-rss:2312872kB`, both with `oom_score_adj` 200). Its memory is unbounded, and the startup replay showed a 5.3 G peak.
- **Failover did not fire, and that was correct.** Failover moves agents off the workstation, not the brain. There are no failover
  rows in the window (the last one was at 20:10). The fence logged no kills, and the mirror kept syncing to the VM as usual. It
  briefly switched to the VM's LAN address during the reboot.

## Timeline (US Pacific)

| Time | Event |
|---|---|
| 23:17 | The workstation rebooted after earlier overload. |
| 23:32–23:35 | Six builders were started or resumed and all went to `capacity_wait` (load 36 to 82 on 32 CPUs). The brain also sent each one "start now". |
| 23:33 | Every active agent was told to use 20+ parallel subagents. |
| 23:35:56 | First capacity wave. One agent started twice, re-attached and recovered. |
| 23:39:56 | Second wave. Agents A and B were each started twice. A's second reader began spinning. **The outage starts** (API, health and audit all stop). |
| 23:40:26 | journald began suppressing about 380 k messages every 30 s. |
| 23:40–23:41 | Workstation available memory fell to 5.7%. earlyoom's kill failed, and oomd killed an agent unit (23:41:08). |
| 23:43–23:46 | Hung-task warnings on the workstation. |
| 23:47:42 | The fixed `workers.py` was placed on the VM. |
| 23:53–23:55 | Console login attempts on the VM's serial console failed on passwords (not hangs). |
| 23:56:51 | oomd killed a second agent unit on the workstation. |
| 23:56:56 | Fix committed (`69847ef`). |
| ~23:58:30 | Brain service restarted on the fixed code. The last flood line is at 23:58:28. The restart is not in the journal. |
| 23:58:40–00:00:59 | The new process re-attached 15 agents by replaying their streams, and its health check timed out. The owner's Discord message sent during the outage was recovered. |
| 23:58:47 | The brain read the journal tail, which still showed only the old flood. |
| 00:00:19 | The new process's first stored log line. |
| 00:00:57 | **The brain called the hypervisor API to reboot its own VM.** |
| 00:01:14 | The VM powered off. The RAM change to 24 GiB was applied on the way back up. |
| 00:01:42 | API listening. Failover reported `primary up` at 00:01:53. **The outage ends.** |
| 00:02–00:06 | Owner pressed Stop and Resume. Agents were hard-stopped. A third oomd kill on the workstation came at 00:06:13. |

## What fixed it

- Commit `69847ef`:
  - `Worker.ensure_running()` now takes a per-worker `asyncio.Lock`, so two messages cannot start the same agent twice.
  - `_read_stream` treats `RuntimeError` (a second reader) as fatal for that reader. The reader logs it, writes the audit row
    `worker_reader_duplicate`, and returns without spinning.
  - Any other read error now sleeps 50 ms before retrying and gives up after 50 errors in a row.
  - New tests are in `tests/test_detached_worker.py`.
- Restarting the service on that code. The reboot did not contribute to the fix.

## Remaining fixes

1. **Brain unit hardening.** Add `MemoryHigh=`/`MemoryMax=` (for example 6G/8G) and keep `Restart=always`. Add `WatchdogSec=`
   with an `sd_notify` heartbeat sent from a thread that checks event-loop lag, so a loop wedged for more than about 60 s is
   killed and restarted by systemd. Set per-unit journald limits for the brain (`LogRateLimitIntervalSec=`/`LogRateLimitBurst=`)
   so its flood cannot use the shared user budget. Log a repeated warning once with a count instead of on every iteration.
2. **A control and health service separate from the event loop.** Run a small thread or sidecar process that answers `/health`
   with the loop's lag and the last tick, and accepts Stop and restart even when the main loop is wedged. The web app can then
   say "the brain is wedged" instead of "can't reach Aetheris", and recovery does not depend on the wedged loop.
3. **The brain VM.** Add a swap file or zram so memory spikes degrade instead of triggering an OOM kill. Keep earlyoom and set
   it to prefer agent and build processes over the brain. Give the brain a lower `oom_score_adj` than its children. Schedule the
   memory reindex job at low CPU priority (`Nice=`, `CPUWeight=`) or outside busy hours.
4. **Per-agent cgroup limits on the workstation.** Set `MemoryMax=`, `MemoryHigh=`, `CPUWeight=` and `TasksMax=` on every
   `aetheris-agent-*` transient unit, plus a parent slice that keeps headroom for the desktop, sshd and the mirror. Cap
   parallel subagents per agent, and make the capacity governor count memory as well as load.
5. **Resync records from live units.** On startup and periodically, list the running `aetheris-agent-*` units on each host. Keep
   one unit per worker, stop extras, and repair the brain's records, so a duplicate start that slips through is found and removed.
6. **The brain never reboots, powers off or resets its own VM (or the host it runs on) without a human.** The hypervisor tool
   should refuse `status/reboot|shutdown|stop|reset` for the brain's own VM unless an owner approval is attached. Before any
   restart, the brain should check the live process (PID, start time, loop lag) rather than the journal tail. Restarting the
   service is the most it may do without asking.
7. **Do not send a second "start" to agents in `capacity_wait`.** The brain should see that the agent is queued and send nothing.
