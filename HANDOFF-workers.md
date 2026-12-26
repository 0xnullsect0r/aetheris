# HANDOFF: worker stability (branch fix/worker-stability)

Not deployed and the brain was not restarted. Every finding below comes from the brain VM's journal
(`journalctl --user -u aetheris -u aetheris-control`), its audit table and a live `py-spy dump` of the running
brain, all taken on 2026-12-26 between 01:30 and 01:45 (PST).

## 1. What kills the brain: the control service's watchdog, set off by a frozen event loop

The 01:10, 01:13 and 01:16 kills (plus a fourth one at about 01:30) all show the same thing:

```
01:10:02 control_service: brain health check failed (1 in a row, cpu 99.1%)
01:10:23 control_service: brain health check failed (2 in a row, cpu 97.0%)
01:10:23 systemd: aetheris.service: Sent signal SIGKILL to main process 115532 on client request.
```
The rule (`control.watchdog_cpu_percent`) restarts the brain after 2 failed `/health` checks with the brain over 90%
CPU. None of these was a deploy. The only planned restart, at 01:04:34, was the brain's own idle restart
("new long-lived Claude token in the env").

**Why the loop froze.** `py-spy dump` of the brain at 100% CPU, about 2 minutes after a restart (taken 5 times, the
same stack every time):
```
MainThread (active+gil)
    kv_get (db.py) <- canonical (threads.py:37) <- _worker_rows (app_api.py:54) <- title / project_worker
    <- thread_obj <- thread_list (app_api.py:189) <- threads_route (app_api.py:445)   # GET /app/v1/threads
```
`thread_list()` runs synchronously on the event loop. For every project (91 of them) it called `_worker_rows` 4
times. Each call read the whole workers table (196 rows) and ran `threads.canonical()` on every row, and each
`canonical()` was a SQL read plus a JSON parse of kv `project_aliases`. On top of that, `last_ts` and
`last_message` had no index for their per-thread `ORDER BY ts` / `MAX(ts)`. A benchmark with the live sizes gave
73,289 SQL statements and 1.05 s per call on a fast desktop, several times that on the loaded VM. Every app client
refetches the list on each `threads_changed`, and a startup emits many of them (one re-attach after another). The
loop starved, `/health` timed out, the watchdog SIGKILLed the brain, and the next startup did the same thing:
a restart loop.

**Fixed:**
- `app_api.thread_list` reads the workers table once per answer (a snapshot), `threads.canonical` caches the alias
  map for 1 s (dropped on `db.kv_set`), and there is a new index `ix_app_events_thread_ts`. Result: 582 statements and
  0.02 s for the same data (about 50 times faster). Test: `test_thread_list_reads_the_workers_table_once_not_per_lookup`.
- Watchdog restart-loop backoff (`control_service.watch_once`): each watchdog restart in the last
  `control.watchdog_loop_window_seconds` (1800) doubles both the startup grace and the failures needed. After
  `control.watchdog_loop_max` (3) restarts it only reports (audit `brain_restart_suppressed` plus a notice) and does
  not kill. Test: `test_watchdog_backs_off_in_a_restart_loop_then_only_reports`.

## 2. Why a brain restart seemed to take the agents with it

Workers already run detached: `agent_runner serve <wid> <gen>` runs in its own systemd unit on the worker host.
The brain's cgroup holds only the ssh attach links (checked with `systemctl --user status aetheris`), so a SIGKILL of
the brain kills the links and not the agents. The audit confirms it: after each kill, `resync_adopt` re-attached
the same agents with their turns still open (for example 01:11:30 to 01:13:10: w3dc1, w43f9, w447b, we1a6, we53e
and wf3e4 all "turn open").

What made it look like the agents died:
1. **`Manager.load()` set every open record to 'suspended'** at startup and added every 'running' one to
   `interrupted_workers`. The list showed them as suspended until the re-attach reached each one. Later the loop
   "resumed" agents that had never stopped: at 01:42:55, `auto_resume w4fe9 (fix-stop-control): Aetheris restarted
   mid-turn`, although w4fe9 was re-attached with its turn open at 01:31:27.
   **Fixed:** detached records (those with a runner position) keep running/idle at load and are not marked
   interrupted (the startup resync marks them exited if nothing runs on the host). A successful re-attach also clears
   any interrupted entry (`workers._not_interrupted`, audit `interrupted_cleared`).
2. **The live-session probe never saw SDK agents.** `proactive.LIVE_CMD` and `bgprobe.parse_ps` look for
   `--resume` or `--session-id` on the claude command line. Fresh Agent SDK sessions have neither: on AriPC at 01:44,
   none of the 12 running agents had one. So `live_state()` and the app's `worker_state()` reported "suspended" for any
   agent the brain wasn't attached to at that moment.
   **Fixed:** the probe also reads the `AETHERIS_WORKER_ID` the runner exports (`proactive.sessions_in`), and
   `bgprobe` finds the parent `agent_runner serve <wid>` process (`_runner_wid`, `by_session`). Checked on the real
   host: all 12 agents found by both paths. Test: `test_sdk_agents_without_a_session_flag_count_as_live`.
3. **The re-attach ran one agent at a time**, about 10 to 15 s each on a loaded host (01:11:30 to 01:13:18 for 10
   agents), with the agents listed as not running meanwhile. Each brain lived only about 3 minutes, so many never
   got re-attached. **Fixed:** `resync` and `reattach_detached` re-attach 4 at a time (`workers.reattach_parallel`).
4. **Legitimate kills:** `01:11:10 orphan agent killed: w1626 on AriPC (startup): project ironkey is archived`.
   The brain's own limbo rule had archived ironkey at 01:07:04 ("done verified"), and archived projects may not run.
   This is working as designed.

## 3. Why the audit resumed agents, and the resume policy

- The `interrupted_workers` bookkeeping described in 2.1 (fixed).
- The loop restarts every idle, unfinished project on its own. Its only limit was `resume_max` (3 per worker in 6 h).
  It had no per-project backoff, no cap, no waves, and no way to say "only these agents". At 01:29:43 Ari's
  instruction "run ONLY the six Aetheris fixer agents" was stored as **memory #209**, which the loop never reads.
  To enforce it, the brain paused 17 projects one by one (01:26 to 01:28).
- A guest's message woke a paused project anyway: at 01:40:32 and 01:41:45, `cei` was resumed by a message from
  Andrew's Claude (the group has `new_work: allow`).

**New: `aetheris/resume_policy.py`.** Every automatic resume (`proactive._resume`) asks it first:
- **Focus mode ("only these agents"):** kv `agent_focus`, set with the brain's workers tool
  `action=focus, text="a, b"` or `off`, or from config `proactive.resume.only_projects`. The loop never resumes,
  nudges or reviews a project outside it (status line "outside the owner's focus"). The governor's budget-resume skips
  such projects, and a guest's message needs Ari's approval to wake one, even with `new_work: allow`.
- **Paused / archived:** checked again inside `_resume` itself, so the mass-stop and stall paths respect it too.
- **Per-project backoff:** each automatic resume pushes the next one out by `backoff_minutes` x 2^(n-1)
  (10, 20, 40 minutes and so on, up to `backoff_max_minutes` = 360). It starts over after `resume_window_hours` with
  no resume.
- **Cap and waves:** no automatic resume while `max_concurrent` (6) agents are live, and at most `wave_size` (2) per
  tick. A held mass-stop resume is remembered as interrupted, so a later tick picks it up.
- A held resume is recorded (`a.held`, audit `auto_resume_held`) and counts as explained, so the closing invariant
  does not ask Ari "what next?" about it.
- Runtime override of the owner's budget: workers tool `action=resume_policy, text="max_concurrent=4 wave_size=1"`
  (`key=default` drops an override). The settings are stored in kv `resume_policy`, with defaults in `config.py` and
  documentation in `config.example.yaml`.

## 4. Why each worker state flip happened (running to suspended), with evidence

| when | flip | cause (log line) |
|---|---|---|
| 01:04:35 | all open records shown as suspended | Planned idle restart for the new token (`restart_now: waited 304s`). `load()` set every record to 'suspended'. They were re-attached one at a time from 01:04:49 (wb039) to 01:07:19 (`runner_reattach_all`: 8 agents). |
| 01:06:58 | w55f0 to suspended | `worker_halt w55f0 (usb-stick): its project is archived` (archived 00:54:32). |
| 01:10:23 | all agents to suspended (as listed) | Watchdog SIGKILL (section 1). Re-attached 01:10:58 to 01:13:18 (`records_resync: adopted [10]`). |
| 01:11:10 | w1626 killed | `orphan_unit_killed`: ironkey archived at 01:07:04. |
| 01:13:49 | all to suspended | Watchdog SIGKILL. The 01:14:22 resync could not scan AriPC (`scan failed (rc 124) timed out after 10s`), so only wb039 was adopted. The rest went through `reattach_detached` one by one (01:14:33 to 01:16:39). |
| 01:15:59, 01:16:10 | w03e1 and wc5f9 resumed | `auto_resume ...: Aetheris restarted mid-turn`, the stale `interrupted_workers` entries from `load()` (2.1). |
| 01:16:44 | all to suspended | Watchdog SIGKILL. The resync scan of AriPC timed out again (`errors ['AriPC: timeout']`). |
| 01:18:06 to 01:18:41 | 6 records to stopped | **Ari pressed Stop all agents, then Stop** in the app (`control_stop_agents`, `stop_all_agents: 5 record(s) stopped`, `hold_on: Stop pressed in the app`). This was deliberate. |
| 01:26:33 to 01:28:37 | 17 projects to paused | The brain carried out "only the six fixers" by pausing each project (`project_mark ...: paused by system`). |
| about 01:30:47 | the 6 fixers shown as suspended | A fourth watchdog SIGKILL (the same stall; NRestarts=4). All of them re-attached by 01:32:02 (`runner_reattach_all`). |
| 01:42:55 | w4fe9 "resumed" | A stale interrupted entry (2.1). Fixed. |

## Not done / next

- The AriPC process scan times out at 10 s under load (`procscan`, rc 124). When it does, the startup resync adopts
  nothing on that host, and `reattach_detached` covers it one agent at a time (now 4 at a time). Raising that timeout
  or making it adaptive is worth a look.
- `thread_list` still runs on the event loop. It is now cheap (about 20 ms), but a 1 to 2 s result cache, or moving
  it to a thread, would make it safe for good as the number of threads grows.
- After deploying, the brain should set focus mode from memory #209: workers tool `focus` with the six fixer project
  keys. The memory alone is not enforced.
- Test baseline: full suite 1051 passed, 6 failed. The same failures happen on the untouched base commit on this host: `test_config::test_defaults_are_generic`, `test_feed_quiet::test_question_card...`, `test_headless`, two in `test_owner_informed`,
  `test_procscan::test_live_systemd_unit...` and the order-dependent `test_reliability::test_restart_waits...`
  (after `test_detached_worker`) also fail on the untouched base commit on this host. They were already failing
  before this branch.
