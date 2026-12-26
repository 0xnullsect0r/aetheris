# Handoff: the app's constant "reconnecting" (branch fix/connection)

## Root cause

Every `GET /app/v1/threads` request ran `app_api.thread_list()` on the brain's asyncio event loop, and its cost
grew as projects × workers. `threads.canonical()` did a `kv_get("project_aliases")` (a SQLite query plus a JSON
parse) for **every worker row**. `_worker_rows()` reread the whole `workers` table and canonicalised every row,
and that happened once per project, four times over (`project_worker`, `thread_obj`, `title`, and the activity
sort). On the live DB (83 threads, 196 workers) that came to about 65,000 kv reads and **2.55 s of blocked event
loop per call**.

The web app calls `/threads` every 20 s per open client, plus 800 ms after almost every `message`,
`worker_state`, `turn_start` or `turn_end` event (and `worker_state` fires about 340 times an hour). With a few
clients open, the loop was blocked a large share of the time. That matches the brain's ~60% CPU, and the journal
shows the same stack directly: "discord heartbeat blocked for more than 10 seconds" with the loop inside
`threads_route → thread_list → _worker_rows → canonical → kv_get`. While the loop was blocked, SSE frames and
pings stopped, and the web server's forwarded stream errored. When a browser EventSource retry is answered with
an error (502), it gives up **for good**, so the app showed offline/reconnecting until a page refresh and missed
the latest messages.

## Fix

- **aetheris-src `fix/connection`** (`44f64f5`):
  - `threads.aliases()` caches the alias map. Any kv write in this process invalidates it (`db.KV_VERSION`); a
    write from another process shows within 2 s.
  - `thread_list` reads the workers table once (`worker_index()`), reuses the worker it finds for the activity
    sort, and gets every thread's newest time in one query (`last_ts_all`).
  - Two new indexes: `(thread, kind, ts)` and `(thread, ts)`. SQLite builds them once at startup, which takes
    about a second on 190k events.
  - The stream now sends `retry: 1000`. With `ping=1`, keep-alives are `event: ping` frames that EventSource can
    see.
- **aetheris-app `fix/connection`** (`75bb945`, worktree `~/aetheris-wt/app-connection`):
  - New `lib/live-stream.ts`. It reopens a stream the browser closed for good, with backoff from 1 s up to 10 s,
    and always from the last event id.
  - It reopens a stream that delivered no frame for 40 s, and reopens on `online` (and checks on
    `visibilitychange`).
  - It refetches the thread list after a reopen. "live" shows exactly while the stream is open and delivering.
  - The web server's proxy forwards `ping`, and `docs/protocol.md` is updated.
  - **Merge and deploy it together with the backend change.** Against an older backend, the 40 s check would
    harmlessly reopen an idle stream every 40 s.

## Measurements (snapshot of the live DB, run on VM 60640, read-only, live service untouched)

| | before | after |
|---|---|---|
| `thread_list()` per `/threads` call | 2555 ms (65,770 SQLite queries) | 86 ms (412 queries) |

Tests:
- New tests in `tests/test_app_api.py`: the retry hint, the named ping, and one workers read per list, with
  alias invalidation.
- New `apps/web/test/live-stream.test.ts`: 4 tests covering the 502 give-up, backoff, stall reopen, and the
  CONNECTING case.
- The full Python suite has the same 5 failures as the untouched baseline (`test_feed_quiet`, `test_headless`,
  two in `test_owner_informed`, `test_procscan`); nothing new fails.

## Not done / seen but out of scope

- **The 3 SIGKILLs at 01:10/01:13/01:16** were "on client request", meaning an explicit `systemctl kill` or
  restart (a deploy, restart_self, or another agent), not the systemd watchdog.
- **Two other heartbeat stalls** in the last 24 h were SQLite writes waiting on the lock (`workers._save_pos →
  kv_set`, `brain._save`). Another connection holds the write lock (up to the 10 s busy timeout) on the asyncio
  thread. This is worth a follow-up: find who holds long write transactions (recall indexing? control_service?).
- **About 5 GB RSS** was not investigated.
- **The Android client** (`ThreadsScreen.kt`) still has its own reconnect logic and was not changed.
- The guest web stream (`useGuestAetheris.ts`) was not changed either.
