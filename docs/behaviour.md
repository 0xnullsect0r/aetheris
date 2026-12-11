# Built-in behaviour rules

These are the default rules every installation gets. Persona, owner name and the description of your
environment come from `config.yaml`; you can add your own with `environment.standing_rules`.

| Rule | Prompt | Enforced in code | Config |
|---|---|---|---|
| Never leave the owner waiting: say what you're about to do before slow tools | yes | an unannounced slow tool call gets an automatic `On it: ...` line (not in the quiet DM) | `behaviour.ack_first`, `behaviour.auto_ack_tools`, `behaviour.slow_tools` |
| Quiet DM: only the typing indicator there | yes | no reactions / status lines in the DM | `discord.quiet_dm` |
| Only the main conversation writes to the owner | worker brief, events brief | worker questions/notes and system events are input to the main context (`bot.report_to_main`), sanitized by `relay.py`; one main turn per batch writes the one DM; no other model call composes for the owner; near-identical deliveries within the window are dropped; the HTTP guard refuses any DM message not tagged as the main conversation and audits every outgoing message with its source (`discord_out`); worker output shows in a project thread only once the owner opens it | `discord.dm_dedupe_seconds`, `discord.relay_worker_text` |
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
