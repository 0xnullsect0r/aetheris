# Integrations

Each integration is off until configured, and its tool (or action) is offered to the model only when it is on. Keys
are documented in [config.example.yaml](../config.example.yaml); the tools in [tools.md](tools.md).

## SSH

`ssh.enabled: true`, `ssh.key` (a private key on the brain host) and `ssh.hosts` (alias → `user`, `address`, optional
`port`, `description`). The key must be authorized on each host. Builders get the same reach through the worker MCP
(`ssh` tool). Every command is audit-logged.

## Proton Pass

The `pass` tool runs commands with secrets injected as environment variables by `pass-cli run`; the model only ever
sees item names, never values, and output is masked.

1. Install `pass-cli` on the worker host (or on the brain host with `secrets_vault.local: true`, so secrets keep working
   while the worker host is down).
2. Run `bash deploy/pass-setup.sh` on that host, in a terminal: it gives Aetheris its own Proton Pass *agent*
   identity (auditable, renewable, revocable), stores its token in `secrets_vault.env_file` (mode 600) and logs in.
   `bash deploy/pass-renew.sh` renews the agent token for another year (it logs in as you once, then logs out).
3. `secrets_vault.provider: proton-pass`.

Items matching `secrets_vault.vital_pattern` (banks, identity, email, 2FA, the vault account) need a grant you give in
chat ("you can use X"). Sessions heal themselves (re-login, backups of a broken session).

**Writing items:** the agent session is read-only. For writes, create a second agent token with editor rights on **one**
vault, add `PROTON_PASS_WRITER_TOKEN` to `pass.env`, and install [deploy/pass-cli-writer](../deploy/pass-cli-writer)
(`install -m 700 deploy/pass-cli-writer ~/.local/bin/`). Tell the agents how to use it with `secrets_vault.write_notes`
(shown to the brain and every builder).

## Home Assistant

The `device` tool's `ha_*` actions: `ha_summary` (a plain-text status of the house), `ha_list` (areas; entities by
`area=`, `domain=`, `name=`, `state=`; devices), `ha_state`, `ha_call` (any service: lights, switches, scenes, climate,
media players, covers, scripts, automations, notify), `ha_history` (state changes and logbook), `ha_scenes`,
`ha_scene`, `ha_assist` (Home Assistant's Assist).

1. In Home Assistant, create a long-lived access token (your profile → Security) and store it in Proton Pass.
2. Configure `home_assistant.enabled`, `url` (tried first), `lan_url` (fallback) and `token_ref`
   (`pass://<Vault>/<Item>/password`). The Pass integration is required: the token is read at call time inside
   `pass-cli run` on the host that runs pass-cli, and never enters the brain's process or logs.

Safety in code: locks, alarm panels, garage/gate/door covers, any open/unlock/disarm service, cover calls without
explicit entities and Assist text that would do any of that are refused unless `confirm=true`, which the brain is told to
set only after you agreed in chat. Answers are capped (`max_chars`, `max_lines`).

## Devices: desktops and phones

Paired devices keep a channel open through the app's web server (`/app/v1/device/channel`); the `device` tool asks
them to act and **blocks until the device answers or `devices.consent_timeout_s` passes**. Nothing runs without the
device's answer; "always allow" patterns live on the device, never on the server. Every request and result is
audit-logged.

| Action | Channel action | Scope the device needs | What happens |
|---|---|---|---|
| `exec` | `exec` | `exec` | an approval card with the full command; on approval it runs in a shell and returns output and exit code |
| `open` | `open_url` | `exec` | opens a URL or an app after approval |
| `screenshot` | `screenshot` | `context` | captures and uploads; the image is shown in the main thread |
| `ui` | `ui` | `ui` | an eDEX-DE IPC command (e.g. `state`, `toggle settings`), JSON reply; program/power/quit refused on the desktop |
| `phone` | `phone` | `phone` | phone assistant actions: timer, alarm, call, text, open_app, media, navigate, flashlight, volume, dnd, settings_panel, read_notifications, contacts (calls and texts confirmed by voice on the phone) |
| `voice` | `voice` | `chat` | steer the running voice conversation: end, open_thread, ask_unlock |

Scopes are granted per device in the web app (Settings → Devices). The protocol is in the app repo's
[docs/protocol.md](https://github.com/0xnullsect0r/aetheris-app/blob/main/docs/protocol.md) ("Device channel").

## Proxmox VE

`proxmox.enabled: true`, `proxmox.description` (what's on the host), and in the env file `PROXMOX_URL`,
`PROXMOX_TOKEN_ID`, `PROXMOX_TOKEN_SECRET` (an API token with the privileges you want it to have). The `proxmox` tool
calls `/api2/json` directly.

## Sunshine / Moonlight

`sunshine.enabled: true`, `sunshine.api_url`, `sunshine.user` and `sunshine.password_file` (a file on the worker
host holding the Sunshine web UI password). The `sunshine` tool (brain and
builders) reads status, calls the Sunshine REST API, restarts it or wakes the display. Optional helpers for a KDE Plasma
worker host are in [deploy/sunshine/](../deploy/sunshine/): matching the display to the Moonlight client's resolution,
and keeping Sunshine streamable while the monitor is off.

## Desktop control for builders

`workers.desktop_mcp`: an MCP server that drives the worker host's desktop (e.g. KWin MCP on Plasma), added to every
builder. [deploy/kwin-mcp-aetheris](../deploy/kwin-mcp-aetheris) is a wrapper; `workers.desktop_mcp.notes` tells
builders when to use an isolated session and when the live desktop.

## Community watcher

`community_watch.*`: a silent, read-only watcher on another Discord server. It triages every message, saves bug
reports and dispatches builders to the configured project. It can never post there: every non-GET request to any
server other than your own is refused inside the Discord client (`guard.py`).

## Self-evolution

`self_evolve.enabled: true` and `self_evolve.repo` (a checkout of Aetheris on the worker host). The `self_evolve` tool
starts a builder in that repo that implements a capability, tests it, commits, pushes and runs
`deploy/self-deploy.sh` (automatic rollback if unhealthy). See [upgrading.md](upgrading.md).

## Share (publishing files and papers)

Share is a separate service that hosts what the owner asks to put online: papers (Markdown, PDF, Word), HTML pages,
images, video, code and plain downloads, each on a page with a copy-link button, a download button and name-only
comments. It runs at an address of your own (e.g. `https://share.example.com`); the server lives in the owner's site
repository (`docs/share.md` there), the client in the `share` repository (an MCP server and a CLI in one file,
`dist/share.mjs`, Node 22, no runtime dependencies).

**Only Aetheris publishes.** There is one API token, held in the secrets vault (item `Share API token (Aetheris)`);
visitors only read, download and comment, and the site has no upload form anywhere. Builders never get the token: when
a builder produces something worth publishing, it tells the brain the file path, and the brain publishes it when the
owner asks.

1. Install the client on the brain host: copy `dist/share.mjs` and `bin/share-launch` from the `share` repository
   (`/opt/share/dist/share.mjs`, `/opt/share/bin/share-launch`, a link in `/usr/local/bin`). `share-launch` reads the
   token from the vault with `pass-cli` when `SHARE_TOKEN` is not set, and never prints it. `SHARE_URL` points it at
   another server.
2. Check it: `share-launch token check` answers `ok` with the storage quota.
3. Configure the brain's `share` tool: `share.enabled: true`, `share.url` (your server), `share.token_ref`
   (`pass://Aetheris/Share API token (Aetheris)/password` or wherever you keep it) and optionally `share.command`
   and `share.default_visibility`. Each call runs `share-launch` inside `pass-cli run` on the host that runs pass-cli,
   so the token never enters the brain's process; paths are local to that host (inline `content` + `filename` works
   from anywhere). Actions: `publish`, `list`, `get`, `delete`, `restore`, `comments`, `stats`, `check`. The prompt
   rule: when the owner asks to put something online, share, host, upload or "send me a link", publish and reply with
   the URL; unlisted for anything personal or private (ask when unsure); never secrets; passwords by DM only. For
   other MCP clients, `share-launch mcp` is a stdio MCP server with the same operations.

`share_publish` takes a path (a file or a directory, which becomes a bundle), several paths, or inline `content` plus
a `filename`, and returns the page URL, the download URL, the id, the visibility, the expiry and the SHA-256. Public
items get a readable address (`/my-paper`); unlisted and password items a random 12-character one. Large files go up
resumably (tus, 50 MB chunks). A client-side secret guard refuses files that look like keys or tokens (`.env`,
private keys, `*.pem`, Anthropic/OpenAI/GitHub/AWS/Discord/Stripe/Slack tokens) unless `allow_secret_risk` is set.
The `share` repository's README documents every tool and CLI command.

## Monitors

`monitors.sites` (name → URL that must answer) and `monitors.disks` (mount point on the worker host → alert percent):
cheap checks every `interval_minutes`; alerts only on a change.
