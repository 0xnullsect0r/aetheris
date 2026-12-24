# Aetheris Orchestrator

A proactive personal orchestrator. You talk to it from a web app, your phone (text, voice, or a hands-free wake
word), your desktop, or Discord. It remembers what matters, works out how and when it may reach you, acts on your
machines, your house and your devices, and hands the real work to **Claude Code agents** that run on your Claude
subscription.

The brain itself is thin. It is a tool loop (on the Anthropic API with hard daily and monthly caps, or on your Claude
subscription) that routes, remembers, checks and delegates. Planning and building happen in long-lived Claude Code
sessions (planners and builders) that ask you only what they must and report back when they finish.

Everything specific to one installation lives in two files: `config.yaml` (who you are, your machines, which features
are on) and an env file (secrets). A fresh clone runs after editing those two files; no code changes are needed.

**Set it up:** [docs/setup.md](docs/setup.md) (from zero: container, VM + workstation, or one machine).

## What it does

- **One conversation, every surface.** The [Aetheris app](https://github.com/0xnullsect0r/aetheris-app) (web +
  Android) shows the main conversation and one thread per project, with each turn's thinking, tool calls and commands
  Claude Code-style, agents' questions with one-tap answers, and controls (interrupt, pause, resume, stop, archive).
  The same conversation is reachable from Discord (optional), the eDEX-DE desktop sidebar and the eDEX Launcher. Every
  message says where it came from (`surface`), and replies fit it: spoken for the voice assistant, three plain
  sentences for a launcher search, compact for the sidebar.
- **Planner → builder agents.** "Help me plan X" opens a planner that writes `PLAN.md` with you; a builder then builds,
  tests and commits on its own, asks only what it must (`ask_human`) and posts milestones (`tell_owner`). One agent per
  repository, enforced in code; a message to a busy agent is queued for the end of its turn.
- **Keeps work moving.** A deterministic proactive loop resumes crashed or cut-off agents, checks hosts, nags about
  open promises and reports only changes. The **limbo rule** keeps every open project running, archived (done and
  verified against git and CI) or waiting on you. A **usage governor** paces the weekly subscription usage (green to
  red) and keeps your priority projects running.
- **Never loses work.** A **mirror** copies the workstation's repos and Claude sessions to a standby every two minutes;
  if the workstation disappears, the agents fail over to the standby and come back (with a backup of anything replaced)
  as soon as it answers again. Restarts never cut a turn off.
- **Acts instead of asking.** It fixes things and reports afterwards (even restarting its own service), asking only
  for money that isn't granted or for irreversible steps. Every claim about state must come from a tool result in the
  same turn (a fact check enforced in code).
- **Memory with lifetimes and a searchable past.** Facts, preferences and grants last until revoked; notes expire;
  availability directives are timed or recurring. Hybrid semantic + keyword search (BM25 + dense vectors) covers every
  conversation, transcript, worker session, audit entry and repo doc, with citations; secrets are scrubbed first.
- **Availability engine.** Every outgoing message is routed as DM, queue or silent; urgent and critical can break
  through; queued messages arrive as a short brief afterwards. Phone pushes pause while you are chatting at a desktop.
- **Voice.** Local and free by default (Kokoro, faster-whisper), ElevenLabs, Deepgram or OpenAI one setting away, all
  changeable at runtime. The phone assistant has its own voice profile and answers spoken turns at once in a side
  session, so it never waits for a long turn in the main conversation. [docs/voice.md](docs/voice.md).
- **Devices.** The `device` tool runs commands, opens apps, takes screenshots and drives the eDEX-DE interface on paired
  desktops, and sets timers, makes calls or sends texts on a paired phone; every action needs your consent on the device.
- **Integrations, each off until configured:** SSH to your hosts, Proton Pass (secrets injected into commands, values
  never shown to the model; a separate one-vault write token), Home Assistant (status, scenes, services; locks, alarms
  and garage doors need your explicit OK), Proxmox VE, Sunshine/Moonlight, desktop control for builders (KWin MCP), a
  read-only community watcher that triages bug reports into builders, and **self-evolution** (a builder extends
  Aetheris's own code and deploys it with automatic rollback). [docs/integrations.md](docs/integrations.md).
- **Safety rails in code.** Spend caps, read-only access to every Discord server but your own, redaction of secrets
  from everything posted, vault items gated on grants, consent gates on devices and the house, and a startup check
  against the API's strict-tool limits. [docs/security.md](docs/security.md).

## Documentation

| | |
|---|---|
| [docs/setup.md](docs/setup.md) | Full setup from zero: container, VM + workstation, single machine; Claude login, Tailscale, the app, Discord, pairing |
| [docs/reference.md](docs/reference.md) | Every config section and environment variable ([config.example.yaml](config.example.yaml) documents every key) |
| [docs/workers.md](docs/workers.md) | Planners and builders, the proactive loop, limbo rule, usage governor, restarts, failover and failback |
| [docs/tools.md](docs/tools.md) | Every brain tool and worker MCP tool (generated from the code) |
| [docs/integrations.md](docs/integrations.md) | SSH, Proton Pass, Home Assistant, devices, Proxmox, Sunshine, desktop control, community watcher, self-evolution |
| [docs/voice.md](docs/voice.md) | Voice engines, the assistant profile, surfaces, the phone assistant and wake word, the desktop |
| [docs/architecture.md](docs/architecture.md) | How the pieces fit: brain, workers, delivery, loop, memory, guards, the app |
| [docs/behaviour.md](docs/behaviour.md) | The built-in behaviour rules and which are enforced in code |
| [docs/security.md](docs/security.md) | The security model; [SECURITY.md](SECURITY.md) for reporting problems |
| [docs/deployment.md](docs/deployment.md), [docs/upgrading.md](docs/upgrading.md) | Deployment layouts, the container, self-deploy, upgrades and rollback |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Symptoms and fixes |
| [docs/repos.md](docs/repos.md) | The sibling repositories and which you need |
| [CHANGELOG.md](CHANGELOG.md) | Every build |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to work on it |

## The repositories

| Repository | Needed for |
|---|---|
| [0xnullsect0r/aetheris](https://github.com/0xnullsect0r/aetheris) (this one): the orchestrator | every install |
| [0xnullsect0r/aetheris-app](https://github.com/0xnullsect0r/aetheris-app): web + Android app, the all-in-one `docker compose`, the app protocol | the app, the phone assistant (recommended) |
| [eDEX-OS/eDEX-DE](https://github.com/eDEX-OS/eDEX-DE): desktop environment with the Aetheris sidebar | desktop sidebar and desktop actions |
| [eDEX-OS/edex-launcher](https://github.com/eDEX-OS/edex-launcher): Android launcher with "Ask Aetheris" | asking from the home screen |

More in [docs/repos.md](docs/repos.md).

## Quick start (one machine, Discord or app)

Requirements: Python 3.13, [uv](https://docs.astral.sh/uv/), the [Claude Code CLI](https://docs.claude.com/en/docs/claude-code)
logged in on the machine that runs agents, `ffmpeg` for voice.

```bash
git clone https://github.com/0xnullsect0r/aetheris.git ~/aetheris && cd ~/aetheris
uv sync
mkdir -p ~/.config/aetheris
cp config.example.yaml ~/.config/aetheris/config.yaml     # edit: owner, timezone, environment, features
cp .env.example ~/.config/aetheris/aetheris.env && chmod 600 ~/.config/aetheris/aetheris.env   # edit: keys and tokens
.venv/bin/python -m aetheris.config check                 # validates both files
mkdir -p ~/.config/systemd/user && cp deploy/aetheris.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now aetheris
loginctl enable-linger "$USER"
systemctl --user is-active aetheris      # a *user* unit: plain `systemctl` checks the system scope
```

Then connect the app ([docs/setup.md](docs/setup.md#layout-b-brain-on-a-vm-agents-on-your-workstation), step 6) or a
Discord bot ([docs/setup.md](docs/setup.md#discord-optional)). For the all-in-one container, see
[docs/setup.md](docs/setup.md#layout-a-the-all-in-one-container).

## Architecture

```
 app / phone / desktop ─▶ aetheris-app web ─app token─▶ app_api.py  /app/v1: threads, stream, messages, tts, stt,
 Discord (optional) ───────────────────────────────────▶ bot.py      device channel (device_hub.py), usage, search
                                                           │
   brain.py      tool loop on the API (capped) or the subscription (sub_brain.py); prompts.py renders the rules
   surface.py    where each message came from and the reply style
   availability  memories with lifetimes, directives, routing           proactive.py  audit loop, promises, auto-resume
   workers.py    Claude Code workers (`claude -p --input-format stream-json`), one per project
     └─ worker_mcp.py  ask_human, tell_owner, send_image, memory_search, ssh, ... → api.py
   governor.py   weekly usage pacing              limbo.py     running / archived / waiting rule
   failover.py   standby takeover and failback    mirror.py    continuous copy to the standby (on the worker host)
   recall.py     long-term hybrid search          jobs.py      background jobs for long commands
   devices.py    the device tool on paired devices                 home.py + ha_remote.py  Home Assistant
   pass_vault.py Proton Pass                      voice*.py    TTS/STT engines, the assistant profile, Discord voice
   community.py  read-only watcher (guard.py: read-only everywhere else)
```

More in [docs/architecture.md](docs/architecture.md).

## Slash commands (Discord)

`/status` (availability, budget, workers) · `/rules` (active memories) · `/forget <id>` · `/stop [worker|all]` · `/voicechat join|leave` · `/say <text>`

Things to say anywhere: "don't call me for the next hour", "I have class weekdays 8 to 3, just DM me unless it's an
emergency", "you can use the NAS login", "help me plan X", "build it", "what's running?", "how's the house?".

## Development

```bash
uv sync                           # includes pytest (dev group)
scripts/test.sh                   # each test file in its own process (they patch module globals)
python3 scripts/check_public.py   # privacy check: no private IPs, Discord ids or home paths in tracked files
python3 scripts/gen_docs.py       # regenerate docs/tools.md and CHANGELOG.md
```

CI runs the tests, the privacy check, the tools reference check and gitleaks on every push. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Known gaps

- The share/publish system is not built yet; it will be documented here when it lands.
- `deploy/sunshine/sunshine-headless` needs a small KWin virtual-output helper that isn't published yet;
  `sunshine-resolution` works without it.
- The wake-word model and the Android voice assistant live in the [app repo](https://github.com/0xnullsect0r/aetheris-app),
  not here.

## License

Aetheris is free software: [GNU Affero General Public License v3.0 or later](LICENSE) (AGPL-3.0-or-later). If you run a
modified version as a network service, the AGPL requires you to offer its source to its users. Copyright © 2026 the
Aetheris contributors.
