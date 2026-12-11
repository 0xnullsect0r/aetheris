# Architecture

```
            ┌──────────────────────────── brain host (always on) ─────────────────────────────┐
 Discord ⇄  │ bot.py      gateway: owner DM, #projects threads, #audit, voice, slash commands      │
            │ brain.py    Claude API tool loop (models.brain), capped by llm.py (budget.*)          │
            │ prompts.py  system/planner/builder prompts rendered from config                       │
            │ availability.py  memories + directives → voice | dm | queue | silent                  │
            │ proactive.py     audit loop, promises, auto-resume, digest                            │
            │ jobs.py     background jobs     threads.py  one thread per project + archive          │
            │ recall.py   long-term index     transcripts.py  verbatim history before compaction    │
            │ api.py      HTTP API for workers (127.0.0.1, or a private address + token)            │
            └───────────────┬─────────────────────────────────────────────────────────────────────┘
                            │ ssh (or local) — host.py
            ┌───────────────▼──────────── worker host (workers.host) ─────────────────────────────┐
            │ claude -p --input-format stream-json ...   one long-lived process per worker         │
            │   └─ MCP "aetheris" (worker_mcp.py): ask_human, tell_owner, ssh, job_status,           │
            │      archive_search, memory_search, aetheris_status  → api.py                          │
            │   └─ optional desktop MCP (e.g. kwin-mcp)                                            │
            └─────────────────────────────────────────────────────────────────────────────────────┘
```

## The brain

`brain.Brain.handle(key, text, where)` runs one turn for a conversation key (`main` for the DM and voice,
`thread:<id>` for a thread). Each turn prepends a `<context>` block: the current time in the owner's zone,
availability, budget, active memories, workers, background jobs and open promises. Tools are grouped (one tool per
area with an `action` field) to stay under the API's strict-tool limits; `brain.py` asserts the limits at import.

History is compacted in the background at 60% of the limits: the full verbatim history is saved first
(`transcripts.py`), a summary replaces it, and the transcript stays searchable.

## Workers

`workers.Worker` wraps one `claude` CLI process speaking stream-json. Its text and tool lines (batched into compact
`-#` lines) are shown in the project thread only once the owner opened it (wrote there, a planner thread, or
`workers action=watch`; `discord.relay_worker_text: true` = always); otherwise they stay in the transcript. Results
mark the worker idle. Sessions are resumable: a dead
process restarts with `--resume` on the next message; a nonzero exit within 30 s auto-restarts (twice). Idle
processes are suspended after `workers.idle_suspend_minutes`. When the brain lives on another machine, workers
are started over ssh and an orphaned process holding the same session is reaped first.

Planners may only write `PLAN.md`; their `PLAN READY:` line shows a **Build it** button that starts a builder.

## Delivery

`bot.deliver(text, urgency)` (main-context text only) asks `availability.route()`: `dm`,
`post` (silent DM or the project thread, no ping), or `queue` (held in `outbox`, sent as one brief when the quiet period ends).
DMs are plain text: no footer/divider and no join-voice line. There is no voice/call route: the owner is never invited
to or called in the voice channel; a stored `voice` directive reads as `dm`. Live voice conversation happens only when
the owner joins the voice channel and speaks.
The owner DM is the only main chat surface (besides project threads, `#audit` and voice): there is no general
text channel, and a `#inbox` left by older versions is deleted on startup. A failed DM is retried (`DM_RETRIES`),
then logged and audited (`dm_failed` + a line in `#audit`); it never falls back to a mention in a channel.
Voice transcripts and replies, call notices and restart recovery all use the DM.
Only the main conversation writes to the owner. Worker questions (`ask_human`), worker notes (`tell_owner`),
plan-ready, finished background jobs, monitor and audit alerts and community reports are *events*:
`bot.report_to_main()` queues them (after `relay.sanitize()` strips `[project]` tags, "Pending question for ..."
headers, Discord links and Options:/Recommendation: labels), and one main-context turn per batch
(`prompts.EVENTS_BRIEF`, events within `EVENT_BATCH_SECONDS` share a turn) decides what to say; its reply is the one
DM, with the question's buttons when the batch holds a single question. No separate model call phrases anything for
the owner; if the main turn fails nothing is sent (questions are retried by the reminder loop). While the owner is
unavailable, events wait in the outbox for the main context's welcome-back message. `deliver()` drops a
near-identical delivery within `discord.dm_dedupe_seconds` as a safety net. The main context can answer a question
itself with `workers action=answer`. An opened project thread also gets the worker's full question and options.
A DM reply/number that answers a question gets a ✅ reaction (no receipt message); an ambiguous or stale one goes to
the main conversation. A thread conversation's `notify` / voice is handed to the main conversation too.

Enforcement: `guard.py` wraps discord.py's HTTP client. A new message in the owner DM is refused (`SendBlocked`,
audit `dm_blocked`) unless the sender is tagged as the main conversation (`outgoing.source("main:...")`, set only
around the main context's own send calls; `bot.dm_send(source=...)` requires it). Every outgoing message, including
interaction and webhook posts, is audited as `discord_out` with `src=` (explicit tag, else `auto:<module.function>`
from the call stack) and `dest=`. `tests/test_owner_dm_guard.py` fails if a non-main path reaches the DM.

## Proactive loop

`proactive.audit()` is deterministic and cheap: worker-host probe (load, live `claude` sessions), ssh probes of
`proactive.probe_hosts`, mass-stop detection with root cause, per-project state (running / waiting on the owner /
interrupted → resumed / idle with an unreviewed result), open promises, todo-style notes, and the secrets-vault
health check. Only items that need judgement wake the brain, on the main conversation; its reply is the digest,
sent only if it changed.

## Long-term memory

`recall.py` indexes local sources (the database, transcripts, archived threads) and, over ssh, a stdlib-only
export from the worker host (Claude Code session logs, repo docs, git logs). Chunks are scrubbed, embedded once
per unique text, and searched with BM25 + cosine + reciprocal-rank fusion. `aetheris-recall.timer` reindexes every
15 minutes at nice 19.

## Guards

- `guard.py` wraps discord.py's HTTP client: any non-GET request to a guild other than `DISCORD_GUILD_ID` is
  refused (fail closed), and interactions from other guilds are dropped.
- `bot.chunks()` scrubs secret-looking strings from everything sent (`behaviour.redact_outbound`).
- `llm.py` checks the daily and monthly caps before every call and records spend after.
- `main.py` refuses to start a second instance on the same host.
