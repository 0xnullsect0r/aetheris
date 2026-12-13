# Aetheris Orchestrator

A proactive personal orchestrator that lives in your Discord. You talk to it by DM, in channels, in per-project threads, or by voice. It remembers what matters (every memory has a lifetime), works out how and when it may reach you, and hands the real work to **Claude Code workers** that run on your Claude subscription.

The brain itself is thin and cheap. It is a Claude API tool loop with hard daily and monthly spend caps that routes, remembers and delegates. Planning and building happen in long-lived `claude` CLI sessions (planners and builders), which can ask you questions through Discord buttons and report back when they finish.

Everything specific to one installation lives in two files: `config.yaml` (who you are, your machines, which features are on) and `.env` (secrets). A fresh clone runs after editing those two files. No code changes are needed.

## What it does

- **Conversation everywhere.** The DM is the main chat with the brain. Each project gets one thread in `#projects`, where you talk straight to that project's worker; start a message with the wake word ("Aetheris, ...") to reach the brain instead. Voice messages are transcribed and answered. In the voice channel, Aetheris listens and talks back. Speech is local and free by default (Kokoro TTS, faster-whisper STT); ElevenLabs TTS and Deepgram or OpenAI STT are one setting away, with optional Wispr Flow-style dictation cleanup.
- **Memory with lifetimes.** Standing facts, preferences and grants ("you can use the NAS login") last until revoked. Notes expire after a default lifetime. Availability directives are timed ("don't call me for an hour") or recurring ("DM only during work, weekdays 8-3", as an RRULE).
- **Availability engine.** Every outgoing message is routed as DM, queue or silent (it never calls you; voice chat is live only when you join the voice channel yourself). The most specific directive wins, and urgent or critical messages can break through. Messages queued during quiet hours arrive afterwards as a short "welcome back" brief.
- **Planner → builder workers.** "Help me plan X" opens a planner thread that writes `PLAN.md` with you. A **Build it** button then hands the plan to a builder, which builds, tests and commits on its own, asks you only what it must (`ask_human`, with buttons), and posts milestones (`tell_owner`). Only one agent works in a repository at a time, and the code enforces it.
- **Proactive loop.** Every few minutes a deterministic audit runs, and the LLM is called only when something needs judgement. It checks projects without a running worker, resumes crashed or mass-stopped workers (and records the root cause), checks host reachability and worker-host load, and nags about open promises. The DM digest is sent only when something changed.
- **Promises.** "I'll report back when it's done" is captured from replies automatically and tracked until it is delivered or dropped.
- **Never silent.** Replies start with what is about to happen. A slow tool call the model didn't announce gets an automatic "On it: ..." line. Long shell or ssh jobs detach into background jobs, and you are told when they finish. A restart mid-reply re-runs your message.
- **Long-term memory.** Hybrid semantic and keyword search (SQLite FTS5 BM25, dense `snowflake-arctic-embed-m-v1.5` vectors, reciprocal-rank fusion) covers every conversation, compaction transcript, archived thread, worker session, audit entry and repo doc, with citations. Secrets are scrubbed before indexing.
- **Safety rails in code.** Spend caps, an HTTP-level guard that makes every other Discord server read-only, redaction of secret-looking strings from everything posted to Discord, vault items gated on explicit grants, and a startup check against the API's strict-tool limits.
- **Optional integrations,** each off until configured: SSH to your hosts, the Proxmox VE API, Sunshine/Moonlight control, Proton Pass (secrets injected into commands, with values never shown to the model, and self-healing sessions), a read-only **community watcher** that triages bug reports from another Discord server into builders, desktop control for builders (KWin MCP), and **self-evolution** (a builder extends Aetheris's own code, deploys it, and rolls back automatically if it is unhealthy).

## Quick start

Requirements: Python 3.13, [uv](https://docs.astral.sh/uv/), the [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) logged in on the machine that will run workers, `ffmpeg` (voice), and a Discord bot.

```bash
git clone https://github.com/0xnullsect0r/aetheris.git ~/aetheris && cd ~/aetheris
uv sync
mkdir -p ~/.config/aetheris
cp config.example.yaml ~/.config/aetheris/config.yaml     # edit: owner.name, timezone, environment, features
cp .env.example ~/.config/aetheris/aetheris.env && chmod 600 ~/.config/aetheris/aetheris.env   # edit: keys and ids
.venv/bin/python -m aetheris.config check                 # validates both files
.venv/bin/aetheris                                        # or install the systemd unit below
```

On first start it creates an **Aetheris** category in your server with `#projects`, `#audit` and a voice channel. DM the bot to talk to it.

Run it as a service:

```bash
mkdir -p ~/.config/systemd/user && cp deploy/aetheris.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now aetheris
loginctl enable-linger "$USER"        # keep it running when you're logged out
journalctl --user -u aetheris -f
systemctl --user is-active aetheris   # it is a *user* unit: plain `systemctl is-active aetheris` checks the
                                      # system scope and reports "inactive" even while it runs
```

Creating the Discord bot: in the Developer Portal, create an application and add a bot. Enable the **Message Content** and **Server Members** intents, then invite it to your private server with the `bot` and `applications.commands` scopes and Administrator, or at least channel management and messaging permissions. Put the token, application id, server id and your user id in `.env`.

## Configuration

| File | Holds | Default location |
|---|---|---|
| `config.yaml` | persona, owner name and timezone, a free-text description of your environment, standing rules, machines, feature switches, loop tuning | `$AETHERIS_CONFIG`, else `~/.config/aetheris/config.yaml`, else `./config.yaml` |
| `.env` | `ANTHROPIC_API_KEY`, `DISCORD_*`, `AETHERIS_API_TOKEN`, `AETHERIS_APP_TOKEN` (the app), optional `PROXMOX_*` | `$AETHERIS_ENV`, else `~/.config/aetheris/aetheris.env`, else `./.env` |

[`config.example.yaml`](config.example.yaml) documents every key, and [docs/configuration.md](docs/configuration.md) explains the important ones. Precedence is built-in defaults, then `config.yaml`, then environment variables. `python -m aetheris.config show` prints the merged result.

Two common layouts:

- **Everything on one machine.** Leave `workers.host` empty. The brain, the workers and `run_shell` all run locally.
- **Always-on brain, separate workstation.** Run the brain on a small VM and the workers on your desktop. Set `workers.host` to the ssh alias of the desktop, `api.host` and `api.worker_url` to an address the desktop can reach (e.g. a Tailscale IP), and `AETHERIS_API_TOKEN`. See [docs/deployment.md](docs/deployment.md).

## Architecture

```
Discord ⇄ bot.py ─┬─ brain.py      Claude API tool loop (capped), prompts.py (rules rendered from config)
                  ├─ availability  memories with lifetimes, directives, routing
                  ├─ proactive.py  deterministic audit loop, promises, auto-resume, digests
                  ├─ workers.py    `claude -p --input-format stream-json`, one long-lived process per worker
                  │    └─ worker_mcp.py  ask_human / tell_owner / ssh / memory_search → api.py
                  ├─ jobs.py       background jobs for long commands
                  ├─ recall.py     long-term hybrid search index (+ aetheris-recall CLI and timer)
                  ├─ community.py  optional read-only watcher (guard.py: read-only everywhere else)
                  └─ voice*.py     Kokoro TTS, faster-whisper STT, DAVE receive patch for discord-ext-voice-recv
```

More in [docs/architecture.md](docs/architecture.md). The built-in behaviour rules, and which of them are enforced in code, are listed in [docs/behaviour.md](docs/behaviour.md).

## The app

[Aetheris app](https://github.com/0xnullsect0r/aetheris-app) (Android + web) is a second surface next to Discord, or the only
one. It shows the main conversation and every project thread with the work behind each turn: streamed thinking,
every tool call and bash command with its input and output, worker questions with their options, and controls
(interrupt, stop, pause, resume). Its web server talks to `/app/v1/*` on the API with `AETHERIS_APP_TOKEN`; the
contract is the app repo's `docs/protocol.md`.

- **With Discord:** set `AETHERIS_APP_TOKEN` in `.env` and point the app's web server at the API (bind `api.host` to an
  address it can reach; that needs `AETHERIS_API_TOKEN` too). Both surfaces see the same conversation.
- **Without Discord (headless):** `discord.enabled: false` (or `AETHERIS_DISCORD=0`). No `DISCORD_*` settings are
  needed; replies, worker questions and deliveries reach you through the app. The [Dockerfile](Dockerfile) runs
  this way; see [docs/deployment.md](docs/deployment.md#container).

Without `AETHERIS_APP_TOKEN` the app routes do not exist and nothing is recorded for it.

## Slash commands

`/status` (availability, budget, workers) · `/rules` (active memories) · `/forget <id>` · `/stop [worker|all]` · `/voicechat join|leave` · `/say <text>`

Things to say: "don't call me for the next hour", "I have class weekdays 8 to 3, just DM me unless it's an emergency", "quiet till I say so", "you can use the NAS login", "help me plan X", "build it", "what's running?".

## Development

```bash
uv sync                      # includes pytest (dev group)
scripts/test.sh              # each test file in its own process (they patch module globals)
python3 scripts/check_public.py   # privacy check: no private IPs, Discord ids or home paths in tracked files
```

CI runs the tests, the privacy check and gitleaks on every push. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Security notes

Aetheris is built to act autonomously on your machines. Run it in a private Discord server: it only takes orders from `DISCORD_OWNER_ID`, and every other server is read-only at the HTTP layer. Workers run Claude Code with `--permission-mode bypassPermissions`, so give the worker user only the access you want it to have. Read [docs/security.md](docs/security.md) before enabling ssh, the vault, or self-evolution.

## License

[AGPL-3.0-or-later](LICENSE)
