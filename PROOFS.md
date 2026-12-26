# PROOFS: each guard on main and the test that proves it

Run them all with `bash scripts/test.sh` (tests/regression runs strict there: a catalogued failure with no guard
fails the suite). Merged 2026-12-26: fix/audit-tools, fix/audit-prompts, fix/audit-config, fix/chaos and
fix/critic-archive, on top of the earlier five (connection, stop-control, responsiveness, chat-hygiene,
worker-stability) and ops-tests.

## 1. Tool limits (fix/audit-tools, the top requirement), `aetheris/enforce.py`

| Guard | Code | Proving tests |
|---|---|---|
| 5 s foreground cap for EVERY tool; config can only lower it | `enforce.fg_window`, `FG_MAX_S = 5.0` | `test_enforce::test_no_tool_input_or_name_escapes_the_foreground_cap`, `::test_cap_cannot_be_raised_by_config`, `tests/regression::test_f5_slow_tools_never_foreground`, `::test_f5_fast_tools_stay_foreground` |
| `web` always in the background | `ALWAYS_BACKGROUND` | `test_enforce::test_web_is_always_background` |
| At most 3 slow foreground calls per turn, then background at once | `FG_MAX_CALLS` | `test_enforce::test_foreground_calls_per_turn_are_capped` |
| The subscription brain has no built-in tools that bypass the cap | `sub_brain` options | `test_enforce::test_sub_brain_offers_no_builtin_tools` |
| ONE background channel: outside a live owner turn, `deliver()` only feeds the bundle | `enforce.may_deliver`, `bundle`, `flush`; `bot.deliver` | `test_enforce::test_real_deliver_bundles_outside_an_owner_turn`, `::test_background_contexts_cannot_deliver_directly`, `::test_task_that_outlives_the_owner_turn_loses_the_right`, `::test_guard_backstop_refuses_background_deliver_source`, `test_owner_dm_guard::test_dm_primitives_only_in_allowlisted_functions` |
| The bundle is one standalone message, at most one per 15 min (urgent skips the wait) | `BUNDLE_MIN_GAP_S = 900` | `test_enforce::test_bundle_is_one_standalone_message_with_gap`, `tests/regression::test_f2_burst_replay_is_rate_limited` (the real 30-message flood of 2026-12-24) |
| Background notify → chat-hygiene gate → bundle (chatter never queued) | `brain._tool("notify")` | `test_chat_hygiene::test_notify_from_a_background_turn_goes_through_the_gate`, `test_enforce::test_background_notify_goes_to_the_bundle` |
| Pre-send: bare acks dropped ("never Done.") | `enforce.presend`, `is_bare` | `test_enforce::test_bare_acks_are_dropped`, `::test_turn_never_returns_bare_done`, `tests/regression::test_f1_*` (real "Done." replays) |
| Pre-send: no leading owner-name vocative | `strip_name` | `test_enforce::test_leading_owner_name_is_stripped`, `tests/regression::test_f8_no_leading_name` (10 real samples) |
| Pre-send: an unchecked status claim is removed in code (no resend round trip) | `presend(check_claims=True)` | `test_enforce::test_unsupported_claim_removed_supported_kept`, `test_fact_check`, `test_responsiveness::test_owner_turn_fact_check_no_resend`, `::test_background_turn_fact_check_no_resend_either` |
| Pre-send: a raw internal error ("error_max_turns", traceback) is said in plain words (added in this merge) | `RAW_ERROR_RX` | `tests/regression::test_f7_raw_errors_not_forwarded` |
| Replies on an agent's behalf name the agent | `with_context`, `note_action` | `test_enforce::test_on_behalf_reply_always_names_the_agent`, `::test_checked_tool_records_on_behalf_actions` |
| "Only these agents": no other agent can start | `check_agent_start` | `test_enforce::test_only_these_agents_blocks_every_start`, `::test_worker_start_path_calls_the_rule` |

## 2. The owner comes first (responsiveness, stop-control, chaos)

| Guard | Code | Proving tests |
|---|---|---|
| Instant acknowledgement from code before any model work | `inbox._ack` | `tests/regression::test_f4_ack_deadline`, `chaos::test_ack_survives_a_network_blip` |
| An owner message preempts the running turn (background and owner turns) | `inbox`, `brain.preempt` | `tests/regression::test_f4_owner_message_preempts_running_turn` (2 real incidents), `chaos::test_flood_of_worker_events_and_proactive_ticks_while_ari_writes`, `test_inbox` |
| Unread messages are answered together in ONE turn | `inbox.combine` | `tests/regression::test_f4_unread_messages_answered_together`, `test_inbox` |
| Stop is a hard kill within 5 s, even with a hung tool | `Brain.kill_turn(wait=5.0)`, control service | `tests/regression::test_f6_stop_is_a_hard_kill`, `chaos::test_stop_while_flooded_and_a_tool_call_hangs`, `test_stop_aetheris`, `test_ops_integration` (Stop on a busy worker) |
| A quiet window holds unsolicited messages unless urgent | availability routing | `tests/regression::test_f3_quiet_window_holds_unsolicited` |

## 3. Brain health (ops-tests, connection, worker-stability, audit-config)

| Guard | Code | Proving tests |
|---|---|---|
| /threads is linear (one workers read per call), loop lag < 500 ms under 20 concurrent calls | `app_api.worker_index`, app_events indexes | `test_ops_integration`, `test_app_archive::test_thread_list_reads_the_workers_table_once`, `test_resume_policy::test_thread_list_reads_the_workers_table_once_not_per_lookup`, `scripts/soak.py` |
| Recall matrix built without 3x copies | `recall._matrix` | `test_ops_perf::test_matrix_streamed_matches_old` |
| Watchdog backs off and stops restarting a slow-but-alive brain; hot CPU needs 3 failures | `control_service.watch_once` | `test_control_service` (watchdog tests) |
| Remote kills get a 10 s connect / 15 s budget | `REMOTE_CONNECT`, `REMOTE_TIMEOUT` | `test_control_service::test_remote_kill_script_only_targets_the_sub_brain_dir` |
| SSE reconnect replays exactly what was missed; a stream closes on token change | app stream | `test_ops_integration`, `chaos::test_network_drop_mid_turn_reconnect_replays_the_reply`, `::test_expired_token_closes_open_streams` |
| App messages survive SIGKILL/SIGTERM mid-turn; frozen brain recovers | `kv inflight_app` | `chaos::test_sigkill_mid_turn_*`, `::test_sigterm_restart_*`, `::test_sigstop_freeze_then_thaw` |
| Deploy restarts only when idle, then 180 s of stability or automatic rollback | `deploy/self-deploy.sh` | used for this deploy (see the deploy log) |

## Decisions taken in the merge
- audit-tools vs chat-hygiene: background notify runs the hygiene gate first, then the one bundle.
- audit-tools vs the fact-check resend: presend removes unchecked claims in code; the resend is gone.
- audit-tools vs critic-archive F1: a bare "Done." is dropped in owner turns too (the regression test was changed).
- audit-prompts vs responsiveness: `ctxmem` (turn-aware selection + dedupe) is the only memories dedupe.
- audit-config vs worker-stability: main's thread list and watchdog backoff stay; audit-config's ssh budget,
  standby limits and `watchdog_hot_fails` are kept.
