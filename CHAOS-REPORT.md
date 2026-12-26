# Chaos report: brain + app backend

Date: 2026-12-26 · branch `fix/chaos` · everything ran against a **local** copy (throwaway data dir from
`tests/_setup.py`, loopback ports). The live brain VM was not touched, deployed or restarted.

## How it was run

- `tests/chaos/harness.py`: the real aiohttp app (`api.make_app`) on a real socket, the real `Brain`, inbox, hold
  and app hub. Only the model is fake (`FakeModel` replaces `Brain._dispatch_turn`: answer / block / hang in a tool
  call / slow). It also has a TCP `Proxy` (adds latency, stalls, cuts every connection) and an SSE client that
  timestamps every event Ari's app would get.
- `tests/chaos/backend.py`: the same thing as a standalone process, used for SIGKILL / SIGTERM / SIGSTOP / memory cap.
- `tests/chaos/test_chaos_inprocess.py` (12 scenarios) and `tests/chaos/test_chaos_process.py` (4 scenarios).
  `scripts/test.sh` (and CI) now runs `tests/chaos/test_*.py` too. About 35 s in total.

"Ack" means the inbox's `Got it — …` notice on the app stream. "Leak" means text that reaches the chat without
context (a killed or background turn speaking, sentinel `SHOULD-NEVER-REACH-CHAT`).

## Results

| # | Scenario | What Ari would see | Ack < 5 s | Stop worked | Leak | Recovered by itself | Status |
|---|----------|--------------------|-----------|-------------|------|---------------------|--------|
| 1 | 200 worker events + 50 proactive ticks in flight, Ari sends 5 messages | Ack at once for each one; one reply that batches the messages; background turns are preempted, then run quietly | yes (ms) | n/a | none | yes | OK |
| 2 | Owner turn stuck in a tool call that never returns, plus 20 worker events, then Stop | Ack, then Stop kills the turn and the hung tool in < 2 s; worker events are skipped while stopped; the next message gets an ack and a reply | yes | **yes** | none | yes | OK |
| 3 | 300 ms latency per chunk between app and backend | Ack well inside 5 s, then the reply | yes | n/a | none | yes | OK |
| 4 | Network drops while Aetheris is answering; app reconnects with Last-Event-ID | The reply is replayed on reconnect | yes | n/a | none | yes | OK |
| 5 | Network drops just as Ari sends (POST gets through, stream is down) | **Before:** no ack ever (it was live-only), so the chat looked dead for the whole turn. **Now:** the ack shows again on reconnect | **was no** → yes | n/a | none | yes | **FIXED** |
| 6 | 20 fake workers hammer the worker API (500 requests) and each posts an event while Ari writes | API keeps answering; ack, then the reply | yes | n/a | none | yes | OK |
| 7 | A frozen SSE reader plus 10 000 events (memory) | The frozen subscriber is dropped (queue capped at 2000), not buffered forever; other clients keep streaming | yes | n/a | none | yes | OK |
| 8 | App token rotated/expired while a stream is open | New requests get 401. **Before:** the open stream kept sending the chat to whoever held the old token. **Now:** it closes on the next event or ping (≤ 15 s) | n/a | n/a | n/a | yes | **FIXED** |
| 9 | Claude login expired (subscription and API both refuse) | **Before:** "Something went wrong on my side: RuntimeError: Error code: 401 …". **Now:** "my Claude login was refused (expired or invalid token). Log the brain in again (`claude login` …)". The next message works once the login does | yes | n/a | none | yes (once logged in) | **FIXED** (wording) |
| 10 | An exception escapes the turn (a bug below `_dispatch_turn`) | **Before:** the ack, then the turn ends `interrupted` with nothing said: silence. **Now:** an error message ending "Your message wasn't answered: send it again." | yes | n/a | none | yes | **FIXED** |
| 11 | Stop / preemption after fix 10 | A killed turn still ends `interrupted` and says nothing | yes | yes | none | yes | OK (regression guard) |
| 12 | 20 workers (10 mid-turn) die during a brain restart | All come back `suspended` (none claims a live process); the 10 mid-turn ones are queued for resumption; no "running" ghost in the thread list | n/a | n/a | none | yes | OK |
| 13 | **SIGKILL mid-turn** (OOM kill, crash) | **Before:** the message was never answered. Restart recovery only covered Discord messages; app messages were lost. **Now:** the next process says "Back after a restart — answering your message from before." and answers it | yes (before the kill) | n/a | none | **was no** → yes | **FIXED** |
| 14 | SIGTERM restart mid-turn (deploy/systemd) | Same as 13. A cancelled turn used to be lost the same way | yes | n/a | none | **was no** → yes | **FIXED** |
| 15 | SIGSTOP for 3 s, then SIGCONT | While frozen, the POST hangs and no ack can come (nothing runs). After thawing, the ack and reply come by themselves and nothing is lost | **no while frozen** (late by the freeze time) | n/a | none | yes | Expected; see note |
| 16 | 30 messages of 100 kB under a 1.5 GB address-space cap, plus one over the limit | All accepted (202), the oversize one is refused with 422, the process stays up and answers | yes | n/a | none | yes | OK |

## Fixes on this branch (minimal)

1. **App messages survive a crash or restart** (`aetheris/app_api.py`: `_inflight_track`, `recover_inflight`;
   hooked from `api.make_app` on startup). Each app message to main is kept in kv `inflight_app` until its turn ends.
   A turn the process cut off (killed, or cancelled by shutdown) stays recorded. On the next start those messages are
   re-read once, together (the inbox batches them), with a notice. The list is cleared first, so a crash loop can't
   repeat them. Messages older than 3 h are dropped (same limit as Discord's `RECOVER_MAX_AGE`).
2. **Ack after reconnect** (`app_api` stream): if Ari is still waiting for a reply when the app (re)connects, the
   stream sends a `notice` with `ack: true, replayed: true`. Nothing new is stored in history.
3. **Open streams die with the token** (`app_api.token_still_valid`): the SSE loop checks the token before every
   event or ping. Today the token comes from the environment, so this matters for runtime rotation, not normal use.
4. **Escaped errors are never silent** (`brain._locked_turn`): a real exception (not Stop or preemption) ends the
   app turn with `status: error` and a message. Background turns still say nothing.
5. **Login errors say what to do** (`brain.failure_text`, used by `_turn`'s error path too).

## Not fixed / notes

- **SIGSTOP or a starved event loop**: nothing in-process can ack while frozen. `sd_notify` + `WatchdogSec`
  already restarts a starved brain, and fix 1 now answers the message after that restart. The app's web server
  (other repo, not tested here) should show "sending…" and retry on timeout, not drop the POST.
- **Ack is still live-only by design** (`persist=False`). Fix 2 covers reconnects. A client that never reconnects
  while the turn runs still sees the ack only after the reply.
- **Real worker processes** were not killed (no worker host or SDK in a local test). Scenario 12 covers the brain
  side (`manager.load`). `reattach_detached` on a real host was not exercised.
- **The real model or CLI hanging** (rather than a tool) was covered only through the fake: Stop cancels the turn
  task and `sub_brain.kill_cli`. Killing a real CLI process is in `tests/test_stop_aetheris.py`.
- **Chaos backends turn voice off**: with it on, startup downloads and loads the speech model from Hugging Face,
  which held the GIL long enough to delay restart recovery by seconds in a test. Production preloads it on purpose.
