# Tool layer and output paths: audit (2026-12-26)

Goal: the brain can't hit these failure modes because the code won't let it, not because the prompt asks it not to.
Everything lives in `aetheris/enforce.py`, which hooks into the few chokepoints that every path goes through.
Each row has a test in `tests/test_enforce.py`, unless the row names another file. Those tests feed in the inputs
that used to get around the old rule.

## Chokepoints

| Chokepoint | What passes through it |
|---|---|
| `Brain._run_tool` | every brain tool call, API path and subscription path (the SDK MCP handlers call `_checked_tool` → `_run_tool`) |
| `Brain._checked_tool` | every outgoing text inside a tool (`notify`, `workers send`) and every on-behalf action |
| `Brain._turn` / `sub_brain._turn_once` end | the final reply text and the progress lines of every turn |
| `Brain.handle` | every turn: `enforce.turn(key, owner)` marks it as owner or background |
| `AetherisBot.deliver` | everything the main conversation sends to the owner (DM or app) except the reply to the owner's own message |
| `guard.py` HTTP layer | every Discord request (backstop) |
| `Worker._ensure_running`, `WorkerManager.create` | every agent start or creation |

## Capability table

| # | Capability | Before | Enforcement now | Test proving it can't be bypassed |
|---|---|---|---|---|
| 1a | `run_shell` | ran in the foreground for up to `tools.background_after_s` (config, could be 0 = unlimited). Self-jobbed: `background:false` in worker keys and timeouts ≤ 5 s waited forever | outer cap in `_run_tool`: `enforce.fg_window` ≤ `FG_MAX_S` = 5 s no matter what the config, input or key says, then `jobs.adopt` | `test_no_tool_input_or_name_escapes_the_foreground_cap[run_shell]`, `test_bg_tools.py::test_self_jobbed_tools_are_capped` |
| 1b | `ssh` | same as run_shell (in SELF_JOBBED, so exempt from the outer cap) | same cap | `…[ssh]` |
| 1c | `pass` / `pass_run` | same (SELF_JOBBED) | same cap | `…[pass]` |
| 1d | `workers` (list/hold/stop/stop_all/answer) | explicitly exempt: always inline, no limit | exemption removed, same cap | `…[workers-*]`, `test_bg_tools.py::test_workers_control_actions_are_capped` |
| 1e | `workers` (start/send/move/...) | after background_after_s | same cap, counts toward the per-turn limit | `test_workers_other_action_can_go_background` |
| 1f | WebSearch / WebFetch (subscription brain) | Claude Code built-ins inside the turn: never backgrounded, no cap | removed (`tools=[]`, also listed in `disallowed_tools`). Replaced by Aetheris's `web` tool | `test_sub_brain_offers_no_builtin_tools`, `test_sub_brain.py::test_the_brains_tools_run_through_checked_tool` |
| 1g | `web_search` server tool (API brain) | ran inside the model call (up to 3 searches), never backgrounded | removed from `TOOLS`. The new `web` tool is in `ALWAYS_BACKGROUND` (window 0 → job at once) | `test_web_is_always_background` |
| 1h | `never_background` config (memory/notify/job_status + any tool) | listed tools always waited inline | ignored by the cap (local tools still finish in ms) | `test_never_background_from_config_is_ignored`, `…[memory/notify/job_status]` |
| 1i | foreground calls per turn | unlimited | slow tools (shell, ssh, pass, workers, web, proxmox, self_evolve, share, device, sunshine, community) get `FG_MAX_CALLS` = 3 foreground calls per turn, shared. After that a call is a job at once | `test_foreground_calls_per_turn_are_capped` |
| 1j | `tools.background_after_s` | could be 0 (cap off) or any size | can only lower the cap (0, negative or junk → 5 s) | `test_cap_cannot_be_raised_by_config`, `test_bg_tools.py::test_background_after_zero_or_huge_cannot_lift_the_cap` |
| 2a | `notify` in a background turn (worker events, proactive, fact-check reruns) | `bot.deliver` → DM straight away | `_tool` notify: outside a live owner turn → `enforce.bundle` | `test_background_notify_goes_to_the_bundle` |
| 2b | worker-events reply (`_main_reports`) | `deliver` per batch | `deliver` redirects to the bundle by itself | `test_real_deliver_bundles_outside_an_owner_turn`, `test_owner_dm_guard.py::test_non_main_paths_never_write_to_the_owner_dm` |
| 2c | proactive digest | `deliver` | same redirect (`proactive` counts `Bundled` as handed over, so no retry loop) | same |
| 2d | brainless relay (`retry_undelivered`), welcome-back brief, job results (`job_finished` → report_to_main → events turn) | `deliver` | same redirect | same |
| 2e | owner right leaking into tasks that outlive the turn (adopted jobs, done callbacks, `report_to_main`'s task created inside an owner turn) | n/a (there was no right to leak) | the owner right is a `TurnState` object marked dead when the turn ends, so inherited contexts lose it. The flush task starts in an empty context | `test_task_that_outlives_the_owner_turn_loses_the_right`, `test_background_contexts_cannot_deliver_directly` |
| 2f | backstop | guard only checked source=main* | guard also refuses a `main:deliver` DM outside an owner turn or the flush | `test_owner_dm_guard.py::test_http_guard_blocks_non_main_dm_and_audits_every_message`, `test_guard_backstop_refuses_background_deliver_source` |
| 2g | the bundle itself | n/a | `bundle()`: pre-send check, dropped unless `stands_alone`, deduped. `flush()`: ONE message, at most one per 15 min (urgent/critical wait 10 s), the only `deliver` caller outside owner turns (static test allowlist) | `test_bundle_is_one_standalone_message_with_gap`, `test_owner_dm_guard.py::test_dm_primitives_only_in_allowlisted_functions` |
| 3 | `workers answer/send/mark/ping` then a reply | the reply could say "Done, answered" with no agent named | `note_action` records the agent (project; worker id → project; question id → its worker's project). `presend` puts "About <agent>:" in front of any outgoing text that doesn't name it (reply, progress, notify, bundle) | `test_on_behalf_reply_always_names_the_agent`, `test_checked_tool_records_on_behalf_actions` |
| 4a | message starting with the owner's name | allowed | `presend` strips it ("Alex, …", "Hey Alex: …", "Alex — …", with the configured owner name) | `test_leading_owner_name_is_stripped`, `test_bundle_is_one_standalone_message_with_gap` |
| 4b | bare "Done." / "OK" / "Got it" | `_turn` returned "Done." when there was no text. Background replies were filtered, owner turns weren't | `presend` → "" (nothing sent). `_turn` / `sub_brain` never fill in "Done." | `test_bare_acks_are_dropped`, `test_turn_never_returns_bare_done` |
| 4c | facts with no tool evidence this turn | post-hoc nudge loop: the model was sent back to rewrite (extra round trips, sometimes sent anyway or labelled) | pre-send check: each sentence with an unsupported status claim is removed. Nothing left → dropped silently (audited `presend_*`). No rewrite loop on either backend | `test_unsupported_claim_removed_supported_kept`, `test_fact_check.py::test_unchecked_claim_dropped_silently_no_rewrite_loop`, `test_unchecked_sentence_removed_rest_kept` |
| 4d | `notify` / `workers send` text | sent back once with CLAIM_TOOL_NUDGE | fixed by `presend` before the tool runs, or not sent | `test_notify_text_is_fixed_before_it_is_sent` |
| 5 | starting an agent while the owner's "only these agents" rule is set | no such rule existed | `workers action=only` (owner turn only; a background turn can't set, loosen or clear it) stores the rule. `Worker._ensure_running` (before reattach, capacity wait and `_start`) and `WorkerManager.create` raise `AgentNotAllowed` for anything not on the list | `test_only_these_agents_blocks_every_start`, `test_worker_start_path_calls_the_rule` |

## Other capabilities reviewed (no change needed)

- `voice_speak`, `voice_note`: speak only from `main`. Another key hands off through `report_to_main`, which lands in a background turn and then in the bundle.
- `send_reply` (the reply to the owner's own DM, source `main`): this is the owner turn's answer. It goes through `presend` in `_turn` / `sub_brain` before being returned.
- Question cards (`post_question`, `deliver_question`) and `audit_post`: these go to threads and #audit, not the owner DM, and the existing static and runtime DM tests cover them.
- `proxmox`, `share`, `device`, `sunshine`, `self_evolve`, `community`: covered by the generic cap in `_run_tool` (every tool goes through it) and counted as slow.
- Worker-side `WebFetch`/`WebSearch` (`workers.py`): these are the workers' own Claude Code tools, not the brain's, so they are out of scope.

## Limits of this change

- Before this, the fact-check could ask the model to go check things. Now an unsupported sentence just disappears. That is the trade-off that was asked for: fix or drop silently.
- The subscription SDK runs tool handlers in its own tasks. The handler sets the turn's `TurnState` again by hand (`sub_brain.make`), so this depends on that code path staying the only way MCP tools run.
- Nothing here is deployed. The brain picks it up on its next restart.
