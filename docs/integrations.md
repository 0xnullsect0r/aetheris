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

## Monitors

`monitors.sites` (name → URL that must answer) and `monitors.disks` (mount point on the worker host → alert percent):
cheap checks every `interval_minutes`; alerts only on a change.
