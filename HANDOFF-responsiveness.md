# HANDOFF: brain responsiveness (branch fix/responsiveness)

**Not deployed. The brain was not restarted.** Deploying this branch needs a brain restart. Do it when Ari agrees.

## Symptoms (2026-12-25/26)
- Ari's messages sat for about 20 min with no acknowledgement and no tool calls.
- One message took about 8 min just to send.
- About 30 foreground tool calls ran in a single turn.
- The brain process sat at 60–100 % CPU.

## Root causes found
1. **The event loop was pinned at about 100 % CPU by `GET /app/v1/threads`.** This was measured with py-spy on the live
   process, read-only: 99.5 % of main-thread samples were in `app_api.thread_list()`.
   - `threads.canonical()` ran a SQLite `kv_get` plus a JSON decode on every call.
   - `_worker_rows()` re-read all 196 worker rows, canonicalising each one, about 4× per project across about 70 projects. That came to about 55k kv reads per build.
   - Every worker state change emitted `threads_changed`, and all 8+ connected app clients refetched the list.
   - While the loop was busy, nothing else ran: no ack, no HTTP and no Discord. This is why Ari saw the 8 min "send" and the silent ack.
2. **One serialized lane.** Worker-event and proactive turns took main's lock and main's Claude Code session. An owner
   message preempted a background turn, but then waited for the cancelled turn to close its CLI.
3. **No preemption between owner turns** (`inbox.preempt_owner_turns: false`). A new message queued behind a long
   owner turn, such as the one with 30 tool calls.
4. **Tool exemptions.** `memory`/`notify`/`job_status`, SELF_JOBBED tools and `workers list/hold/stop/answer` never went to
   the background, and there was no cap on how many tool calls ran in the foreground in one turn.
5. **The fact-check gate re-sent owner turns.** Each resend is another full model round trip while Ari waits.
6. **Prompts were huge.** The whole `<context>` block, with about 60 memories, was prepended to every message of a *resumed* Claude
   Code session, so the session grew by the full memory list every turn and compacted mid-turn more often. The
   mirrored history also stored a full copy per turn, so every `_load`/`json.dumps`/compaction carried dozens of them.

## What changed
- **CPU / event loop** (`threads.py`, `app_api.py`, `db.py`, `app_hub.py`)
  - `canonical()` caches the alias map. Worker rows are read and grouped once per DB write generation (`db.gen()`, based on sqlite `total_changes`).
  - The thread-list sort reuses the worker that has already been resolved.
  - `threads_changed` is debounced to at most one event per second (trailing edge).
- **Background lane** (`brain.background_lane`, default on, subscription backend only)
  - Worker-event and proactive turns run through `Brain._handle_background`: their own lock and their own side session `main:bg`.
  - They never touch main's lock. The exchange is mirrored into main's history.
  - Each lane learns what the other did at its next turn (`lane_notes` → `<other-lane>` block).
  - If the subscription is unavailable, the turn falls back to the old main-lane path (preemptable).
  - Stop (`kill_turn`) covers the bg lane too.
- **Newest owner message preempts everything.**
  - `inbox.preempt_owner_turns` now defaults to true: the running reply is cancelled and re-read together with the new message.
  - `Brain.preempt` kills the cancelled turn's CLI if it hasn't stopped within `inbox.preempt_kill_after_s` (2 s).
  - The ack is now also sent as a `control` status, not only as a live notice.
- **Tools** (`Brain._run_tool`)
  - `tools.force_background` (default true): every call still running after 5 s becomes a job, with no exemptions.
  - `tools.max_inline_per_turn` (8): after 8 calls in one turn, slower calls become jobs immediately, and the model is told to answer Ari now.
  - Calls are counted per lane via the `TURN_KEY` contextvar.
- **Turn watchdog** (`Brain._watchdog_loop`, started lazily on the first `handle`)
  - A turn running longer than `brain.status_after_s` (10 s) emits the control event `{status: {key, text: "Still working on: X (N s)", elapsed, activity, background}}`. It never posts to chat.
  - The status clears with `{status: {key, clear: true}}`.
  - A turn running longer than `brain.slow_turn_s` (120 s) is logged and audited once (`slow_turn`).
- **Guards**
  - Owner turns label an unverified claim (`-# (not verified this turn: …)`) instead of re-sending (`brain.fact_check_resend_owner: false`).
  - No guard resend happens after `brain.nudge_deadline_s` (45 s).
  - Background turns still re-send.
  - This applies to both the API path and the subscription path.
- **Prompt size**
  - A Claude Code session gets the full memories list only when it changed, on a fresh session, after a pre-compaction, or every `brain.context_full_every` (10) turns. Otherwise it gets a one-line "unchanged" stub.
  - History (the mirror and the API path) stores a short `<context>` stub per turn.

All new keys are in `config.py` DEFAULTS, `config.example.yaml` and `docs/behaviour.md`.

## Tests
- New: `tests/test_responsiveness.py` (15 tests) covers:
  - lane isolation, fallback and notes
  - owner preempting an owner turn
  - CLI kill on preempt
  - watchdog status events
  - memory diffing and the context stub
  - the alias cache and its invalidation
  - the `threads_changed` debounce
  - labelling vs resending
- `tests/test_bg_tools.py` has new tests for no exemptions and the per-turn cap. The old exemption tests now run with `force_background: false`.
- `test_inbox`/`test_stop_aetheris` pin the queue mode, which those tests exercise. `test_fact_check` pins resend mode.
- Full suite: 1063 passed. The remaining failures also fail on `main` in the same order or timing:
  - `test_owner_informed` ×2 (fail when run after `test_headless`)
  - `test_procscan` live systemd test
  - `test_headless` boot (downloads a whisper model, so it is timing-flaky)
  - `test_feed_quiet` card test (order-dependent; passes alone)

## Not done / follow-ups
- The app client must render `control.status` in its status line. The server emits it, but the app repo was not touched.
- `Hub.last_message`/`last_ts` still sort `app_events` (190k rows) per thread. Adding an index on `(thread, kind, ts)` would cut the
  remaining thread-list cost by about 25 %.
- The CLI's own WebSearch/WebFetch calls (built into Claude Code) can't be forced to the background from our side.
- After deploy, check `slow_turn`, `bg_lane_turn`, `preempt_cli_killed` and `fact_check_labelled` in the audit log, and the brain's CPU.

## Rollback
Set `brain.background_lane: false`, `inbox.preempt_owner_turns: false`, `tools.force_background: false`, and
`brain.fact_check_resend_owner: true` in config. Or revert the branch's commits.
