# Configuration

Two files, both outside the repo:

- **`config.yaml`**: everything about *your* installation that isn't secret. Start from
  [`config.example.yaml`](../config.example.yaml), which lists every key with its default.
- **`.env`**: secrets only. Start from [`.env.example`](../.env.example).

```bash
python -m jarvis.config check      # validate (exit 1 on problems)
python -m jarvis.config show       # print the merged settings and which files were used
python -m jarvis.config get owner.name
```

Precedence: defaults in `jarvis/config.py` < `config.yaml` < environment variables. The environment overrides
(`JARVIS_TZ`, `JARVIS_WORKER_HOST`, `JARVIS_API_HOST`, `JARVIS_WORKER_API_URL`, `JARVIS_DAILY_CAP_USD`, ...) are
listed in `ENV_OVERRIDES` in `jarvis/config.py`.

## The parts that make it yours

```yaml
assistant: {name: Jarvis, persona: "...", wake_word: jarvis}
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
| Desktop control for builders | `workers.desktop_mcp.*` | e.g. kwin-mcp plus `deploy/kwin-mcp-jarvis` |
| Self-evolution | `self_evolve.*`, `deploy.*` | a git checkout at `self_evolve.repo`, `deploy/self-deploy.sh` |
| Health monitors | `monitors.sites`, `monitors.disks` | - |

## Worker host vs brain host

With `workers.host: ""` everything runs on one machine. To keep the brain always on while workers use your
desktop:

```yaml
workers: {host: desktop, host_label: the desktop, remote_dir: /home/alex/jarvis}
api: {host: 192.0.2.40, port: 8787, worker_url: "http://192.0.2.40:8787"}   # the brain's private address
```

and set `JARVIS_API_TOKEN` in `.env`. `desktop` must be an ssh alias the brain's user can reach without a
password, and `remote_dir` a checkout of this repo with its venv (`uv sync`), because the worker MCP runs from it.

## Project threads

`threads.families` folds related project labels into one thread:

```yaml
threads:
  families:
    - {pattern: '^(old-name|new-name)\b', key: new-name, title: New Name}
```
