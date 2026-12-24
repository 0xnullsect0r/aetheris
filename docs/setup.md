# Setting up Aetheris from zero

This guide takes you from nothing to a running Aetheris that you talk to from a browser, your phone and (optionally)
Discord, with Claude Code agents doing the work. Pick a layout first:

| Layout | Good for | How |
|---|---|---|
| **A. All-in-one container** | Trying it, a single always-on box | `docker compose` from [aetheris-app](https://github.com/0xnullsect0r/aetheris-app) (web + orchestrator + updater) |
| **B. Brain on a small VM, agents on your workstation** | Daily use: the brain is always up, the agents use your desktop's tools, repos and screen | systemd user unit on the VM, workers over ssh |
| **C. Everything on one machine without containers** | A workstation that is always on | systemd user unit, `workers.host` empty |

Every layout uses the same two files: `config.yaml` (who you are, your machines, which features are on; every key is
documented in [config.example.yaml](../config.example.yaml)) and an env file with the secrets
([.env.example](../.env.example)). Nothing installation-specific ever goes into the code.

## What you need

- A **Claude subscription** (Pro/Max) for the agents, and optionally an **Anthropic API key** for the brain (capped
  per day and month in code). The brain can also run on the subscription (`brain.backend: subscription`, below), in
  which case the API key is only its fallback.
- A Linux machine for the brain (2 vCPUs and 4 GB RAM are enough; 8 GB if you enable local speech and the
  long-term memory index on it), Python 3.13 and [uv](https://docs.astral.sh/uv/), or Docker.
- The [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) on the machine that runs the agents.
- `ffmpeg` for voice.
- Optional: a private network between your machines ([Tailscale](https://tailscale.com) works well), a reverse proxy
  with HTTPS for the web app, a Discord bot, Proton Pass, Home Assistant, a Proxmox host, Sunshine.

## Layout A: the all-in-one container

```sh
mkdir aetheris && cd aetheris
curl -fsSLO https://github.com/0xnullsect0r/aetheris-app/releases/latest/download/docker-compose.yml
curl -fsSL https://github.com/0xnullsect0r/aetheris-app/releases/latest/download/default.env.example -o .env
mkdir config && curl -fsSL https://raw.githubusercontent.com/0xnullsect0r/aetheris/main/config.example.yaml -o config/config.yaml
```

1. Edit `.env`: `PUBLIC_URL` (the address you'll open), and generate `SECRET_KEY`, `AETHERIS_APP_TOKEN` and
   `AETHERIS_API_TOKEN` with `openssl rand -hex 32` each. Add `ANTHROPIC_API_KEY`, and `CLAUDE_CODE_OAUTH_TOKEN` from
   `claude setup-token` (run it anywhere Claude Code is installed; it prints a long-lived subscription token).
2. Edit `config/config.yaml`: at least `owner.name`, `owner.timezone`, `environment.description`, and the budget.
3. `docker compose up -d`, then put a reverse proxy with HTTPS in front of the web service (turn response buffering
   off for `/api/a/stream`: it is Server-Sent Events).
4. Open `PUBLIC_URL`, create the owner on `/setup` (before the proxy is public, or set `SETUP_TOKEN`), and go on with
   [Pair your phone](#pair-your-phone-and-desktop).

What to expect (tested from a fresh clone, Dec 2026): the image is about 4 GB (Python, the Claude Code CLI, ffmpeg,
the speech and memory libraries; `--build-arg WITH_CLAUDE=0` / `WITH_FFMPEG=0` slim it). On first start the brain
downloads the local Kokoro voice (~300 MB from Hugging Face) in the background; set `voice.enabled: false` if you don't
want voice. Inside a container `GET /app/v1/info` reports the version as `major.minor` only (there is no git checkout
to count builds from); the image tag says which release it is.

The agents run inside the container with the subscription token. To run them on another machine instead, use layout
B for the orchestrator and run only the `web` service from the compose file (`AETHERIS_API_URL` pointing at the
orchestrator, the same `AETHERIS_APP_TOKEN` on both).

## Layout B: brain on a VM, agents on your workstation

### 1. The VM

A small Debian/Ubuntu VM (or LXC container) with a user for Aetheris, e.g. `aetheris`:

```sh
sudo apt install -y git curl ffmpeg rsync
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/0xnullsect0r/aetheris.git ~/aetheris && cd ~/aetheris
uv sync
mkdir -p ~/.config/aetheris
cp config.example.yaml ~/.config/aetheris/config.yaml
cp .env.example ~/.config/aetheris/aetheris.env && chmod 600 ~/.config/aetheris/aetheris.env
```

### 2. A private network

The workstation's agents call back into the brain's HTTP API, and the brain reaches the workstation over ssh. Put
both on a private network: install Tailscale on both (`tailscale up`) and use the tailnet addresses below. Never
expose the API to the internet.

### 3. The workstation (where agents run)

```sh
git clone https://github.com/0xnullsect0r/aetheris.git ~/aetheris && cd ~/aetheris && uv sync   # the worker MCP runs from here
claude          # log Claude Code in with your subscription (once)
```

On the VM, give the Aetheris user an ssh key that logs in to the workstation without a prompt:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ''
ssh-copy-id you@workstation        # then: ssh you@workstation true   must work non-interactively
```

Add a `Host workstation` entry to `~/.ssh/config` on the VM if you want a short alias.

### 4. config.yaml and the env file

In `~/.config/aetheris/config.yaml` on the VM:

```yaml
owner: {name: Alex, timezone: Europe/Berlin}
workers:
  host: workstation                 # ssh alias of the workstation ("" = run agents on this machine)
  host_label: the workstation
  remote_dir: ~/aetheris            # the checkout from step 3
api:
  host: 192.0.2.40                 # the VM's tailnet address (the API binds here)
  worker_url: http://192.0.2.40:8787   # how the workstation reaches it
discord:
  enabled: false                    # app only; see "Discord (optional)" below
```

The app routes (`/app/v1`) are on whenever `AETHERIS_APP_TOKEN` is set.

In `~/.config/aetheris/aetheris.env`: `ANTHROPIC_API_KEY`, `AETHERIS_API_TOKEN` and `AETHERIS_APP_TOKEN` (generate
both with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`). Check both files:

```sh
.venv/bin/python -m aetheris.config check
```

**The brain on your subscription (optional).** `brain.backend: subscription` runs brain turns through the Claude Agent
SDK on your subscription instead of the API: put `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) in the env file,
or set `brain.subscription_host` to an ssh host whose `claude` is already logged in (e.g. the workstation). If the
subscription can't serve a turn (limit, auth), the API key takes over within its caps (`brain.fallback_to_api`).

### 5. Run it

```sh
mkdir -p ~/.config/systemd/user
cp deploy/aetheris.service deploy/aetheris-recall.service deploy/aetheris-recall.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aetheris aetheris-recall.timer
loginctl enable-linger "$USER"            # keep it running while you're logged out
systemctl --user is-active aetheris       # a *user* unit: plain `systemctl` looks at the system scope
journalctl --user -u aetheris -f
.venv/bin/aetheris-recall setup           # once: the long-term memory embedding model (~400 MB)
```

Optional: override the API spend caps with a drop-in instead of `config.yaml`
([deploy/aetheris-caps.conf.example](../deploy/aetheris-caps.conf.example)).

### 6. The web app

Run only the `web` service from the [aetheris-app](https://github.com/0xnullsect0r/aetheris-app) compose file, on the
VM or anywhere that reaches the API, with `AETHERIS_API_URL=http://<api.host>:<api.port>` and the same
`AETHERIS_APP_TOKEN`. Put HTTPS in front of it, open it and create the owner on `/setup`.

If you build the orchestrator image from this repository yourself (instead of the published one):

```sh
git clone https://github.com/0xnullsect0r/aetheris.git && cd aetheris
mkdir -p config && cp config.example.yaml config/config.yaml && cp .env.example config/aetheris.env   # edit both
docker compose up -d --build          # this repo's docker-compose.yml: headless, API on 127.0.0.1:8787
curl -s -H "Authorization: Bearer $AETHERIS_APP_TOKEN" http://127.0.0.1:8787/app/v1/info
docker compose exec aetheris claude   # once: log Claude Code in for the agents (or set CLAUDE_CODE_OAUTH_TOKEN)
```

## Layout C: one machine

As layout B, but leave `workers.host` empty and `api.host: 127.0.0.1`; skip the ssh and network steps. The agents run
as your user on the same machine (`claude` logged in there).

## Pair your phone and desktop

- **Android:** install the app (GitHub releases of aetheris-app, or its Play listing), enter your `PUBLIC_URL`, then in
  the web app **Settings → Devices → Pair a phone** and scan the code. Notifications use
  [UnifiedPush](https://unifiedpush.org) (e.g. the ntfy app), no Google services; see the app's `docs/push.md`.
- **Voice assistant and wake word:** in the Android app, Settings → Voice. See [voice.md](voice.md).
- **Desktop (eDEX-DE):** Settings → Aetheris on the desktop, pair with a code from the web app. Grant its scopes in
  Settings → Devices (`exec`, `context`, `ui` are off until you grant them per device).
- **Launcher:** eDEX Launcher's "Ask Aetheris" uses the paired phone app.

## Discord (optional)

Discord is a second way to talk to Aetheris (DMs, a `#projects` thread per project, voice channel). In the Developer
Portal, create an application with a bot, enable the **Message Content** and **Server Members** intents, invite it to
a private server with the `bot` and `applications.commands` scopes, and put `DISCORD_TOKEN`, `DISCORD_APP_ID`,
`DISCORD_GUILD_ID` (your server) and `DISCORD_OWNER_ID` (you) in the env file. Set `discord.enabled: true` (or
`AETHERIS_DISCORD=1`). `discord.mode: reply_only` keeps it as a reply-only backup next to the app.

## Integrations

Each is off until configured; its tool appears only when it is on. Details in [integrations.md](integrations.md):
SSH to your hosts, Proton Pass (secrets injected into commands; `deploy/pass-setup.sh`, the write helper
`deploy/pass-cli-writer`), Home Assistant, Proxmox VE, Sunshine/Moonlight (with `deploy/sunshine/`), desktop control for
builders (KWin MCP, `deploy/kwin-mcp-aetheris`), the community watcher, self-evolution.

## Keep it running

- **Self-deploy with rollback:** `bash deploy/self-deploy.sh` from a checkout tests, deploys to `deploy.target`,
  restarts when idle and rolls back if unhealthy. See [upgrading.md](upgrading.md).
- **Failover:** a standby host can take over the agents when the workstation goes away (`mirror.*`, `workers.standby.*`,
  the `aetheris-mirror` and `aetheris-fence` units). See [workers.md](workers.md#failover).

## Check that it works

```sh
systemctl --user is-active aetheris
curl -s -H "Authorization: Bearer $AETHERIS_APP_TOKEN" http://<api.host>:<api.port>/app/v1/info   # version, owner
```

Then say hello in the web app; ask it to "list my workers" or "start a builder in ~/Projects/hello to make a hello world
script". If something is off, see [troubleshooting.md](troubleshooting.md).
