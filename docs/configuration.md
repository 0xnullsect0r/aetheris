# Configuration

Two files, both outside the repo:

- **`config.yaml`**: everything about *your* installation that isn't secret. Start from
  [`config.example.yaml`](../config.example.yaml), which lists every key with its default.
- **`.env`**: secrets only. Start from [`.env.example`](../.env.example).

```bash
python -m aetheris.config check      # validate (exit 1 on problems)
python -m aetheris.config show       # print the merged settings and which files were used
python -m aetheris.config get owner.name
```

Precedence: defaults in `aetheris/config.py` < `config.yaml` < environment variables. The environment overrides
(`AETHERIS_TZ`, `AETHERIS_WORKER_HOST`, `AETHERIS_API_HOST`, `AETHERIS_WORKER_API_URL`, `AETHERIS_DAILY_CAP_USD`, ...) are
listed in `ENV_OVERRIDES` in `aetheris/config.py`.

## The parts that make it yours

```yaml
assistant: {name: Aetheris, persona: "...", wake_word: aetheris}
owner: {name: Alex, timezone: Europe/Berlin}
environment:
  description: |
    The workstation (Arch, RTX card) runs workers. The NAS holds backups; never reboot it during a backup.
    You yourself run on a small VM called "brain".
  standing_rules:
    - "Ask before spending money."
```

`environment.description` and `standing_rules` go into the system prompt verbatim. That is where knowledge about
your machines belongs; the code never assumes any.

## Features

Each integration is off until you enable it, and its tool is only offered to the model when it is on.

| Feature | Keys | Also needs |
|---|---|---|
| SSH to your hosts | `ssh.enabled`, `ssh.hosts`, `ssh.key` | the key authorized on each host |
| Proxmox VE | `proxmox.enabled`, `proxmox.description` | `PROXMOX_URL`, `PROXMOX_TOKEN_ID`, `PROXMOX_TOKEN_SECRET` in `.env` |
| Sunshine/Moonlight | `sunshine.*` | Sunshine on the worker host |
| Proton Pass | `secrets_vault.provider: proton-pass` | `pass-cli` on the worker host, then `bash deploy/pass-setup.sh` |
| Community watcher | `community_watch.*` | the bot invited to that server with View Channels + Read Message History |
| Desktop control for builders | `workers.desktop_mcp.*` | e.g. kwin-mcp plus `deploy/kwin-mcp-aetheris` |
| Desktop devices (`device` tool) | `devices.*` (on by default; nothing happens until a desktop connects) | the app's device channel (`aetheris/device_hub.py`: the web server relays `GET /app/v1/device/channel` and `POST /app/v1/device/results` with `X-Aetheris-Device-*` headers); every action needs the owner's consent on the device |
| Home Assistant (`device` tool, `ha_*` actions) | `home_assistant.*` (`url`, `lan_url`, `token_ref`) | the Proton Pass integration holding a long-lived HA token (`token_ref: pass://Vault/Item/password`); calls run on the worker host under `pass-cli run`; locks, alarms, garage/gate covers and open/unlock/disarm need `confirm` |
| Self-evolution | `self_evolve.*`, `deploy.*` | a git checkout at `self_evolve.repo`, `deploy/self-deploy.sh` |
| Health monitors | `monitors.sites`, `monitors.disks` | - |
| ElevenLabs TTS | `voice.tts_provider: elevenlabs`, `voice.elevenlabs.*` | `ELEVENLABS_API_KEY` in `.env` |
| Deepgram / OpenAI STT | `voice.stt_provider: deepgram` or `openai`, `voice.deepgram.model` / `voice.openai.model` | `DEEPGRAM_API_KEY` / `OPENAI_API_KEY` in `.env` |
| Dictation cleanup (Wispr Flow-style) | `voice.stt_cleanup: true` | - (one small-model call per utterance) |
| Bot name, avatar, server icon | `branding.*` | an image path or https URL |

## Worker host vs brain host

With `workers.host: ""` everything runs on one machine. To keep the brain always on while workers use your
desktop:

```yaml
workers: {host: desktop, host_label: the desktop, remote_dir: /home/alex/aetheris}
api: {host: 192.0.2.40, port: 8787, worker_url: "http://192.0.2.40:8787"}   # the brain's private address
```

and set `AETHERIS_API_TOKEN` in `.env`. `desktop` must be an ssh alias the brain's user can reach without a
password, and `remote_dir` a checkout of this repo with its venv (`uv sync`), because the worker MCP runs from it.

## Project threads

`threads.families` folds related project labels into one thread:

```yaml
threads:
  families:
    - {pattern: '^(old-name|new-name)\b', key: new-name, title: New Name}
```

## Voice

Voice notes in the DM are transcribed and can be answered aloud; in the voice channel the assistant listens and
talks live. The defaults are local and free: Kokoro for speech and faster-whisper for transcription, both on CPU.
Switch either side to an API with one key: `voice.tts_provider: elevenlabs` (voice id and model under
`voice.elevenlabs`), `voice.stt_provider: deepgram | openai`. When an API call fails the local engine takes over
(`voice.fallback_local`). Wispr Flow, the dictation app, has no public API; `voice.stt_cleanup: true` gives the
same kind of result: each transcript is tidied by the small model (filler words, self-corrections, punctuation)
before the brain reads it.

The brain can change these at runtime through its memory tool (`action: voice`, `text: "stt_provider=deepgram"`;
`"stt_provider="` returns to config.yaml; no text shows the status) and say something aloud with `action: speak`.
