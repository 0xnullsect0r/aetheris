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

`workers.Worker` wraps one `claude` CLI process speaking stream-json. Text is relayed to the project thread,
tool calls are batched into compact `-#` lines, results mark the worker idle. Sessions are resumable: a dead
process restarts with `--resume` on the next message; a nonzero exit within 30 s auto-restarts (twice). Idle
processes are suspended after `workers.idle_suspend_minutes`. When the brain lives on another machine, workers
are started over ssh and an orphaned process holding the same session is reaped first.

Planners may only write `PLAN.md`; their `PLAN READY:` line shows a **Build it** button that starts a builder.

## Delivery

`bot.deliver(text, urgency)` asks `availability.route()`: `voice` (DM + join the voice channel and speak), `dm`,
`post` (silent DM or the project thread, no ping), or `queue` (held in `outbox`, sent as one brief when the quiet period ends).
The owner DM is the only main chat surface (besides project threads, `#audit` and voice): there is no general
text channel, and a `#inbox` left by older versions is deleted on startup. A failed DM is retried (`DM_RETRIES`),
then logged and audited (`dm_failed` + a line in `#audit`); it never falls back to a mention in a channel.
Voice transcripts and replies, call notices and restart recovery all use the DM.
Worker questions (`ask_human`) and notes (`tell_owner`) never reach the DM raw: `relay.sanitize()` strips
`[project]` tags, "Pending question for ..." headers, Discord links and Options:/Recommendation: labels, and
`relay.question()` / `relay.update()` rewrite them with the small model as one concise DM in the assistant's voice
(cached per question for reminders). The project thread keeps the worker's full question and options.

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
