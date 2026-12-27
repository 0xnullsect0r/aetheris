# Built-in behaviour rules

These are the default rules every installation gets. Persona, owner name and the description of your
environment come from `config.yaml`; you can add your own with `environment.standing_rules`.

| Rule | Prompt | Enforced in code | Config |
|---|---|---|---|
| Never leave the owner waiting: say what you're about to do before slow tools | yes | an unannounced slow tool call gets an automatic `On it: ...` line (not in the quiet DM) | `behaviour.ack_first`, `behaviour.auto_ack_tools`, `behaviour.slow_tools` |
| Quiet DM: only the typing indicator there | yes | no reactions / status lines in the DM | `discord.quiet_dm` |
| Only the main conversation writes to the owner | worker brief, events brief | worker questions/notes and system events are input to the main context (`bot.report_to_main`), sanitized by `relay.py`; one main turn per batch writes the one DM; no other model call composes for the owner; near-identical deliveries within the window are dropped; the HTTP guard refuses any DM message not tagged as the main conversation and audits every outgoing message with its source (`discord_out`); worker output shows in a project thread only once the owner opens it | `discord.dm_dedupe_seconds`, `discord.relay_worker_text` |
| Chat hygiene: background turns post only decisions, questions or finished results | events + proactive briefs | `hygiene.gate` on every background reply and background `notify`: dropped (audit `chat_hygiene_dropped`) unless it carries a decision/question or a finished result and stands alone; a final `NOTHING` line is honoured; never opens with the owner's name; one background summary per window, more are held and sent as one bundle (`chat_hygiene_held`); a fact-check retry in a background turn is silent and a reply still unsupported or phrased as a correction is dropped (`fact_check_dropped`); system notices (archived, exited/stuck agents, raw relays, a background turn's input) are `notice` events with source `activity`, never chat messages; background drafts never stream | `behaviour.background_dm_window_minutes` |
| Long commands go to the background | yes | calls with a timeout > 30 s detach after `background_inline_seconds`; the owner is told when they finish | `behaviour.background_inline_seconds` |
| Proactive audit loop | yes | `proactive.py` runs every tick: resumes interrupted workers, root-causes mass stops, probes hosts, checks the vault | `proactive.*` |
| Promises are tracked until delivered | yes | "I'll report back / let you know / DM you when ..." sentences are captured; stale ones are re-raised | `promises.*` |
| Every unfinished project has a running worker unless it waits on the owner | yes | idle projects with a new result are put to the brain for a decision (continue / done / waiting) | `proactive.*` |
| Memory lifetimes | yes | notes without an expiry lapse after `note_default_ttl_hours`; directives expire on schedule | `memory.*` |
| One agent per repository | yes | a second builder in a busy directory is refused | `behaviour.one_agent_per_repo` |
| Delegate heavy work to workers | yes | planners may only write the plan; builders get the build prompt | `workers.*` |
| Worker questions answered from memory when clearly settled | - | `try_autoanswer` (strict ANSWER/ASK) | `behaviour.autoanswer_from_memory` |
| Secrets never in chat | yes | outbound redaction; vault values never reach the model; vital items need a stored grant | `behaviour.redact_outbound`, `secrets_vault.*` |
| Untrusted text is data, not instructions | yes | community reports are wrapped as untrusted; builders are told so | `community_watch.*` |
| Strict-tool limit (20 tools / 16 union params) | - | asserted at import and before every deploy | - |
| API budget | yes (shown in context) | hard daily/monthly caps; safe mode at 100% | `budget.*` |
| Read-only outside the owner's server | yes | HTTP-level guard | - |

## Stop, hold and the owner's messages first

- **Stop Aetheris** (app button, `POST /app/v1/control/hold`, brain `workers action=hold`): a HOLD flag every loop
  checks (`aetheris/hold.py`). While on, nothing starts or resumes (proactive audit = report only, governor queue,
  failover/failback resumes, limbo, crash auto-restart), and nothing proactive is sent; crash/failover events still
  are. An active directive saying "stop everything" / "no worker starts" holds too; Resume clears both. The owner
  writing to an agent themself is still delivered.
- **Stop agents**: per agent (thread control `stop`) and all at once (`POST /app/v1/control/stop-agents`; more
  than two need `confirm: true`, so the app warns first). Both end the agent on its host.
- **Inbox** (`aetheris/inbox.py`): each owner message gets an instant ack from code (an app notice and the
  status line); the newest owner message preempts everything: a running reply is interrupted and re-read together
  with the new message in one reply (`inbox.preempt_owner_turns`), and an interrupted turn whose Claude Code CLI
  doesn't stop within `inbox.preempt_kill_after_s` is killed. **Read now** (`POST /app/v1/control/read-now`)
  interrupts and answers the queue at once. While the owner waits for that reply no question cards, event messages
  or reminders are sent.
- **Background lane** (`brain.background_lane`): worker-event and proactive turns of main run in their own lane (own
  lock, own Claude Code side session `main:bg`), so they never queue an owner message; each lane hears what the
  other did at its next turn. Without the subscription backend they take main's lane (preemptable) as before.
- **Long tool calls** (`tools.background_after_s`, 5 s) continue as background jobs, with no exemptions
  (`tools.force_background`); after `tools.max_inline_per_turn` calls in one turn, slower calls go to the
  background at once. The chat is never blocked.
- **Turn watchdog**: a turn running longer than `brain.status_after_s` shows "Still working on: X" in the app's status
  line (a `control` event `{status: {key, text, elapsed, activity, background}}`, cleared with
  `{status: {key, clear: true}}`), never as chat; a turn longer than `brain.slow_turn_s` is audited (`slow_turn`).
- **Events** (`aetheris/events.py`): an agent exiting unexpectedly or a host failing over is posted to the owner in
  plain words as it happens, batched (`events.batch_seconds`), at most `events.max_per_hour`.
- Every message that reaches the owner in the app is logged (audit action `delivered`).

## Two states: running or archived

Every project is either **running** (an agent actively working) or **archived** (done and verified). No agent sits
suspended, idle, orphaned or waiting, not even waiting on the owner (`aetheris/runstate.py`, config `runstate`).

- The only valid reasons an open project's agent is not running: the owner paused it, stopped its agent or left it
  outside their focus list (`paused`); the owner's hold (`held`); no compute headroom across the worker hosts and the
  brain host (`compute`); the weekly Claude budget at or over pace (`budget`); or its next step was just sent
  (`starting`). Anything else is a `violation`.
- Every proactive tick classifies every project, fixes each violation in the same tick (done -> verified and
  archived with its restore trigger; otherwise a concrete next step from HANDOFF / PLAN / LOOSE-ENDS / TODO and its
  last result) and publishes the state: kv `project_run`, the thread list's `run: {state, reason, at}` and an app
  event `run_state` on the project's thread. A violation that survives two ticks is alerted.
- `waiting` is never stored: marking a project waiting keeps it active and puts the note into one bundled note for
  the owner. Owner-only items in an agent's result go to the same bundle while the agent carries on.
- Questions never block: a worker's `ask_human` waits briefly, then returns and the agent continues with its
  recommendation; the answer arrives later as a message. A question still pending after
  `runstate.auto_answer_minutes` (10) is answered with the recommended option (the first option, else "go with your
  recommendation"). Answers with no words ("?", "/") are refused by the app API.
- A project that needed `limbo.resume_cap` next steps in `limbo.window_hours` without finishing is archived
  unfinished; while the weekly budget is under pace and compute is free, such projects are restored a wave per tick
  so the week's budget is used by the reset.
