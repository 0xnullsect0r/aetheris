# Configuration and environment reference

Precedence, lowest to highest: built-in defaults (`DEFAULTS` in `aetheris/config.py`) → `config.yaml` → environment
variables. `python -m aetheris.config show` prints the merged result, `python -m aetheris.config check` validates it,
`python -m aetheris.config get <dotted.key>` prints one value.

**Every `config.yaml` key is documented inline in [config.example.yaml](../config.example.yaml)**, which a test keeps
in sync with the defaults (`tests/test_config.py`). This page lists the sections, then every environment variable.

## Files

| File | Holds | Found at |
|---|---|---|
| `config.yaml` | everything that isn't secret | `$AETHERIS_CONFIG`, else `~/.config/aetheris/config.yaml`, else `./config.yaml` |
| env file | secrets (API keys, tokens, Discord ids) | `$AETHERIS_ENV`, else `~/.config/aetheris/aetheris.env`, else `./.env` |
| `pass.env` | Proton Pass agent tokens (`deploy/pass-setup.sh` writes it) | `secrets_vault.env_file` |
| private terms | your own regexes for `scripts/check_public.py` | `$AETHERIS_PRIVATE_TERMS`, else `~/.config/aetheris/private-terms.txt` |

## config.yaml sections

| Section | What it controls | More |
|---|---|---|
| `assistant` | the assistant's name and persona | |
| `owner` | your name, timezone, `about` text | |
| `environment` | free-text description of your machines, standing rules, desktop notes | |
| `discord` | on/off, `mode` (full / reply_only), bridged channels, quiet DM | [setup.md](setup.md#discord-optional) |
| `branding` | the bot's Discord name/avatar, server icon | |
| `models` | brain / small model ids, tool rounds | |
| `budget` | hard daily and monthly API caps (USD), enforced before every call | |
| `workers` | worker host, remote checkout, Claude binary and model, builder notes, desktop MCP, the failover standby | [workers.md](workers.md) |
| `api` | the brain's HTTP API bind address and the URL workers use | |
| `app` | app event retention, thinking stream | [repos.md](repos.md) |
| `groups` | guests: the worker hook on/off, wake credentials for guests' AIs | [groups.md](groups.md) |
| `behaviour` | the built-in rules (answer first, fact check, act first, acks, slow tools) | [behaviour.md](behaviour.md) |
| `proactive` | the audit loop: interval, auto-resume, digests, alerts | [workers.md](workers.md#proactive-loop) |
| `promises` | tracking "I'll report back" | |
| `memory` | memory lifetimes and how many are in context | |
| `threads` | Discord project threads, archive directory | |
| `voice` | TTS/STT providers, voices, models, cleanup, the phone assistant profile (`voice.assistant.*` runtime settings) | [voice.md](voice.md) |
| `ssh` | the `ssh` tool: key and hosts | [integrations.md](integrations.md#ssh) |
| `proxmox` | the `proxmox` tool | [integrations.md](integrations.md#proxmox-ve) |
| `sunshine` | the `sunshine` tool | [integrations.md](integrations.md#sunshine--moonlight) |
| `secrets_vault` | the `pass` tool (Proton Pass), vital pattern, local mode, write notes | [integrations.md](integrations.md#proton-pass) |
| `monitors` | site and disk health checks | |
| `community_watch` | the read-only community watcher | [integrations.md](integrations.md#community-watcher) |
| `self_evolve` | the `self_evolve` tool | [upgrading.md](upgrading.md) |
| `recall` | long-term memory index | |
| `verify` | how worker starts are verified | |
| `brain` | compaction, the subscription backend, the voice side session | [setup.md](setup.md) |
| `selfcheck` | the self-correction audit | [SELF_CORRECTION.md](SELF_CORRECTION.md) |
| `deploy` | self-deploy target, API URL, waits, unit | [upgrading.md](upgrading.md) |
| `mirror` | continuous copy of the worker host onto a standby | [workers.md](workers.md#failover) |
| `governor` | pacing of the weekly Claude subscription usage | [workers.md](workers.md#usage-governor) |
| `limbo` | the "no suspended limbo" rule for open projects | [workers.md](workers.md#the-limbo-rule) |
| `share` | the `share` tool: publishing on your Share server | [integrations.md](integrations.md#share-publishing-files-and-papers) |
| `home_assistant` | the `device` tool's `ha_*` actions | [integrations.md](integrations.md#home-assistant) |
| `devices` | paired desktops/phones, consent timeout | [integrations.md](integrations.md#devices-desktops-and-phones) |
| `storage` | one-time renames when upgrading an old database | [upgrading.md](upgrading.md) |

## Environment variables

### Secrets (env file only)

| Variable | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` | the brain on the API (and as fallback for the subscription backend). Never given to workers. |
| `CLAUDE_CODE_OAUTH_TOKEN` | the brain on the subscription (`brain.backend: subscription`) or workers in a container; from `claude setup-token` |
| `AETHERIS_API_TOKEN` | workers ↔ brain API; required when `api.host` isn't loopback |
| `AETHERIS_APP_TOKEN` | the app's web server ↔ `/app/v1`; unset = the app routes don't exist |
| `DISCORD_TOKEN`, `DISCORD_APP_ID`, `DISCORD_GUILD_ID`, `DISCORD_OWNER_ID` | Discord (optional) |
| `PROXMOX_URL`, `PROXMOX_TOKEN_ID`, `PROXMOX_TOKEN_SECRET` | the `proxmox` tool |
| `ELEVENLABS_API_KEY`, `DEEPGRAM_API_KEY`, `OPENAI_API_KEY` | cloud TTS/STT providers |
| `PROTON_PASS_AGENT_TOKEN` / `PROTON_PASS_WRITER_TOKEN` (+ `_EXPIRES`) | in `pass.env`, not the env file: read-only and write agent tokens |

### Overrides of config.yaml keys

Kept so existing env files keep working; each wins over the key it names.

| Variable | Key |
|---|---|
| `AETHERIS_TZ` | `owner.timezone` |
| `AETHERIS_BRAIN_MODEL`, `AETHERIS_SMALL_MODEL` | `models.brain`, `models.small` |
| `AETHERIS_DAILY_CAP_USD`, `AETHERIS_MONTHLY_CAP_USD` | `budget.daily_usd`, `budget.monthly_usd` |
| `AETHERIS_CLAUDE_BIN`, `AETHERIS_WORKER_MODEL` | `workers.claude_bin`, `workers.model` |
| `AETHERIS_WORKER_HOST`, `AETHERIS_REMOTE_DIR` | `workers.host`, `workers.remote_dir` |
| `AETHERIS_API_HOST`, `AETHERIS_API_PORT`, `AETHERIS_WORKER_API_URL` | `api.host`, `api.port`, `api.worker_url` |
| `AETHERIS_VOICE`, `AETHERIS_TTS_VOICE`, `AETHERIS_STT_MODEL`, `AETHERIS_TTS_PROVIDER`, `AETHERIS_STT_PROVIDER` | `voice.*` |
| `AETHERIS_DISCORD` | `discord.enabled` |
| `AETHERIS_IGNORE_CHANNELS` | `discord.bridged_channels` (comma-separated ids) |
| `AETHERIS_ARCHIVE`, `AETHERIS_THREAD_IDLE_HOURS`, `AETHERIS_THREAD_STOPPED_HOURS` | `threads.*` |
| `AETHERIS_RECALL_THREADS` | `recall.threads` |
| `AETHERIS_DEPLOY_TARGET` | `deploy.target` |

### Paths and runtime

| Variable | What |
|---|---|
| `AETHERIS_CONFIG`, `AETHERIS_ENV` | where `config.yaml` and the env file are |
| `AETHERIS_DATA` | data directory (database, attachments, models, work files); default `~/.local/share/aetheris` |
| `AETHERIS_TRANSCRIPTS` | where compaction transcripts are kept |
| `AETHERIS_REMOTE_HOME` | the worker host's home, when it differs from the brain host's |
| `AETHERIS_RECALL_DB`, `AETHERIS_RECALL_MODEL`, `AETHERIS_RECALL_REMOTE`, `AETHERIS_RECALL_SECRET_FILES` | long-term memory index overrides |
| `AETHERIS_SPOKEN_MAX_CHARS` | cap on text spoken in one reply |
| `AETHERIS_PRIVATE_TERMS` | your private-terms list for `scripts/check_public.py` |

### Set by Aetheris for its workers (don't set these yourself)

`AETHERIS_WORKER_ID`, `AETHERIS_API_URL`, `AETHERIS_API_PORT`, `AETHERIS_OWNER`, `AETHERIS_NAME`,
`AETHERIS_MCP_FEATURES` (the worker MCP server's settings), `HA_TOKEN` (only inside a Home Assistant call, injected by
`pass-cli run`).

### Deploy script (`deploy/self-deploy.sh`)

`AETHERIS_DEPLOY_TARGET`, `AETHERIS_DEPLOY_API_URL`, `AETHERIS_DEPLOY_WAIT`, `AETHERIS_SRC` (the source checkout), `AETHERIS_DEPLOY_CONFIG` (the local
`config.yaml` to ship), `AETHERIS_WORKER_COPY` (the worker host's checkout to refresh); see the script's header.
