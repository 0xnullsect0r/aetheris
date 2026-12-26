# HANDOFF: brain VM health, load/soak harness, five-branch integration, safe deploy (branch `fix/ops-tests`)

Not deployed. The brain was not restarted. No other agent's worktree was touched (only read).

## 1. What eats the brain (measured 2026-12-26 01:35–01:45 on VM 60640, 24 GB, live brain pid 118220)

| | measured |
|---|---|
| brain RSS | 4.5 GB **5 minutes after a start** (RssAnon 4.4 GB, VmHWM 4.5 GB); every restart tonight peaked 4.2–5.6 GB within minutes |
| brain CPU | 60–87 % of a core, steady |
| restarts | 01:10, 01:13, 01:16, 01:30: `SIGKILL on client request` (the control service's watchdog: "/health failed 2 times, brain ~100 % CPU", see fix/stop-control's HANDOFF) |
| VM | 5.8 GB used + 16 GB page cache; zram0 4 GB active (0 used); earlyoom active with the vm-memory.sh rules; memory PSI 0 |
| journald | 1.4 GB on disk, ~2.4k lines/h (sshd sessions 1000, logind 600, brain only ~180/h): **not** a factor |
| subprocesses / fds | 77 tasks, 74 fds (30 pipes, 13 pidfds, 16 sockets): one `ssh … agent_runner attach` per live worker, one SDK `claude`; **no leak** |
| DB | aetheris.db 294 MB (201 workers, 96 projects, 190 760 app_events); recall.db 2.6 GB (289 975 chunks, 191 024 vectors) |

**CPU: the app's thread list.** py-spy (25 s, 50 Hz, on the live brain): **97 % of event-loop samples in
`GET /app/v1/threads` → `thread_list` → `_worker_rows` / `threads.canonical` / `db.kv_get`**. Each call re-read the
whole workers table ~4x per project and canonicalized every row through a kv read + JSON decode:
**79 240 SQLite reads per call** (96 projects x 201 workers, counted in tests/test_ops_integration.py). Every app
client polls it (and refetches on each `threads_changed`), so the loop was pinned, /health timed out, and the watchdog
restarted the brain, which then spun again after the 120 s grace. The same per-thread `last_message` / `last_ts`
scanned each thread's events (temp B-tree sort).
→ Fixed on **fix/responsiveness** (uncommitted when I looked: per-generation cache of the workers rows and aliases,
debounced `threads_changed`) and **fix/connection** (commit 44f64f5: the two app_events indexes, kv-version alias
cache). I wrote the same fixes here first, then dropped them to avoid merge conflicts; the integration test checks them.

**Memory: the recall vector matrix** (`recall._matrix`, loaded by `recall.warm()` at every start and rebuilt at
every reindex generation). It did `fetchall()` (290k rows of 3 KB blobs) + `b"".join()` + the array: **~3 copies
of an 891 MB matrix at once (~2.7 GB transient)**, in small heap blocks that glibc doesn't return, which is
where the start-up RSS jump comes from. → **Fixed here** (commit 1, `aetheris/recall.py`): the old matrix is dropped,
then one array is preallocated and filled with `fetchmany(4096)`, malformed vectors are skipped, and the heap is
trimmed afterwards (`malloc_trim`). Bench, 120k chunks / 351 MB matrix: **peak 772 MB → 404 MB** (same result row
for row, tests/test_ops_perf.py). At the VM's size that's about 1.9 GB → 0.9 GB peak per build.
Expected steady brain RSS after both fixes: about 2–2.5 GB (0.9 GB matrix, ONNX embedder + Kokoro + whisper ~1 GB,
Python). Further option if needed: a float16 matrix (−450 MB, slightly lower recall precision).

## 2. Swap / zram / earlyoom / limits

Already on the VM: zram0 4 GB (priority 100), earlyoom preferring `claude|node|chrome…` and avoiding
`aetheris|aetheris-ctl|sshd|systemd…` (`-m 6,3 -s 10,5`), the unit's `MemoryHigh=60% MemoryMax=75%
OOMPolicy=continue OOMScoreAdjust=100`. Added: **journald caps** in `deploy/vm-memory.sh` (1 GB disk, 2 GB keep-free,
128 MB runtime, 1-month retention, per-service rate limit). Run on the VM: `sudo bash deploy/vm-memory.sh` (idempotent;
`--dry-run` first).
Recommended (Ari's config, not changed here): `deploy.memory_high: 6G`, `deploy.memory_max: 9G` in config.yaml.
60 % of 24 GB (14 GB) is too lax to degrade gracefully: the brain should be throttled long before it can starve
the VM. self-deploy writes them as a drop-in.

## 3. Load and soak harness: `scripts/soak.py`

A throwaway brain API (test config, temp data dir) runs in a child process, seeded like production. W worker
streams emit step/message events, C SSE clients reconnect with Last-Event-ID like the app, and P pollers hit /threads.
The harness reports loop lag, /threads latency, RSS, events delivered vs emitted, reconnects, server drops, resets,
dupes and HTTP errors. It exits 1 on a threshold miss. `--url/--token` runs read-only clients against a live brain.

Measured (96 projects, 201 workers, 50k events, 12 streams at 20 ev/s, 20 SSE clients, 10 pollers every 2 s, 40 s):

| | main (pre-fix) | **five merged** (`integ/five-resolved`) |
|---|---|---|
| /threads p50 / p99 | **4 298 / 4 773 ms** | **8.5 / 9.6 ms** |
| event-loop lag p99 / max | **8 593 / 8 593 ms** | **6.8 / 15.5 ms** |
| SSE events delivered (20 clients) | 1 635 (stalled) | 16 140 |
| emitted by worker streams | 110 (the loop starved them) | 827 |
| reconnects / drops / dupes / HTTP errors | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| harness brain RSS peak | 407 MB | 408 MB |

(40 s runs on AriPC while other agents were busy. The harness RSS is the API process alone, without the
recall/voice models.)

## 4. Integration of the five branches

`tests/test_ops_integration.py`: one scenario on a production-sized in-process brain. It checks /threads reads are
linear, loop lag stays < 500 ms under 20 concurrent /threads, `last_message` uses an index, and a DB status change
shows in the next list (no stale cache). It checks SSE drop → reconnect with Last-Event-ID → exactly the missed
events in order with no dupes, then live; too far behind → `reset`. It checks the square Stop on a busy worker
hard-stops it within 5 s and the stream shows it. Last, chat-hygiene notices go to the activity feed and NOTHING is
recognised. With `AETHERIS_INTEGRATION_STRICT=1` a missing fix fails; on a lone branch it xfails (so test.sh stays
green). On this branch alone it xfails with exactly: no index, 79 240 reads, 10.4 s loop lag, no hygiene module.

`scripts/integrate-five.sh`: throwaway worktree off main (under ~/.cache/aetheris-integ). It merges connection,
worker-stability, responsiveness, stop-control, chat-hygiene and ops-tests (committed tips only, and flags worktrees
with uncommitted work), then runs the full suite, the strict integration test and a soak. It says READY / NOT READY
and leaves nothing behind.

### Integration run (02:00–02:05)
- **Plain merge** (`scripts/integrate-five.sh`): connection, stop-control, chat-hygiene and ops-tests merge clean.
  **worker-stability and responsiveness conflict with connection** in `app_api.py` / `threads.py` (+ `db.py`):
  all three fixed the same thread-list hot spot their own way. With the two left out, the strict integration test
  and a 30 s soak **pass** (connection's fix alone is enough for /threads).
- **Resolved tree**: local branch **`integ/five-resolved`** (worktree `~/.cache/aetheris-integ/five-resolved`,
  not pushed). All six merged with `-X ours` (connection's thread-list version wins; every non-conflicting hunk of
  the others is kept). It needed two fix-ups, both committed there:
  1. worker-stability's `db.kv_set` called `threads.drop_alias_cache()`, which the merge dropped (AttributeError
     on every alias write). Removed it; connection's `KV_VERSION` invalidates the alias cache instead.
  2. worker-stability's `test_resume_policy` asserted its `_SNAP` internals. That assertion is removed; its
     bounded-reads assertion stays and passes.
  Result: **strict test_ops_integration PASS**, **soak PASS** (table above), full suite PASS except
  `test_procscan::test_live_systemd_unit_is_scanned_and_killed_whole`. That one **fails on plain main on AriPC too**
  (a live-systemd test that depends on the host), so it isn't from these branches.
- Re-run any time: `scripts/integrate-five.sh --ours --keep` (it lints for undefined names; the tests catch dropped
  attributes).
- Owners should agree on **one** implementation. My suggestion: connection's `worker_index()` + `KV_VERSION`,
  plus responsiveness's debounced `threads_changed` and the owner-message-first pipeline, plus worker-stability's
  resume policy and watchdog backoff. `integ/five-resolved` is exactly that.

### Deploy checklist (in order)
1. All five are committed (true at 02:00). Review `integ/five-resolved` (or rebuild it:
   `scripts/integrate-five.sh --ours --keep`): suite + strict integration + soak must pass. It keeps **one**
   thread-list cache: connection's `worker_index()` + `KV_VERSION`.
3. Merge the integration branch to main, push, CI green.
4. On the VM, once: `sudo bash deploy/vm-memory.sh --dry-run`, then for real (journald caps); set
   `deploy.memory_high/memory_max` (section 2).
5. `AETHERIS_DEPLOY_DRY_RUN=1 deploy/self-deploy.sh`: shows the target, the brain's pid/restarts/memory and `/busy`.
6. `deploy/self-deploy.sh` (or `AETHERIS_DEPLOY_TRUST_CI=1 …`). It restarts only when the brain says idle,
   requires 180 s of stability, and rolls back otherwise.
7. After: py-spy is in `/tmp/pyspy/v` on the VM: `sudo /tmp/pyspy/v/bin/py-spy dump --pid $(pgrep -x aetheris)`.
   Check RSS ≈ 2–2.5 GB after warm-up and CPU < 20 % idle. Run
   `scripts/soak.py --url … --token … --duration 120 --sse 5 --pollers 2` against the live brain. Then
   `journalctl --user -u aetheris | grep -c "Killed unit"` should stay 0.

## 5. Safe deploy: `deploy/self-deploy.sh` (extended, not replaced)

It already restarted only when idle (the brain's own `POST /restart`, idle check and restart in one loop step,
never forced, the deploying builder excluded) and rolled back code + config + unit on a failed health check.
Added:
- **Stability window** (`AETHERIS_DEPLOY_SOAK`, default 180 s): after the first ok, every 10 s it checks /health
  within 3 s, same MainPID, same NRestarts, memory under MemoryHigh, and at the end average CPU below
  `AETHERIS_DEPLOY_MAX_CPU` (90 %). Any miss → the existing automatic rollback. A single ok /health didn't catch
  tonight's failure mode (healthy at first, wedged after the grace period).
- `AETHERIS_DEPLOY_DRY_RUN=1`: preflight and status only; nothing copied or restarted.

## Not done / open
- The stability window and dry run were syntax-checked only, not run against the VM (no deploys allowed in this task).
- `integ/five-resolved` is local and unpushed. If any of the five branches gets new commits, rebuild it.
- `db.gen()` (responsiveness) also came along in the merge but nothing calls it after the resolution: dead code to
  drop when the owners settle on one cache.
- AriPC's /tmp tmpfs (31 GB) was full at 01:42 (/tmp/calatest 11 GB, /tmp/aa-cell-* ~10 GB, not mine). Tests
  failed with ENOSPC until I moved TMPDIR. I reported it, but nothing was deleted.
