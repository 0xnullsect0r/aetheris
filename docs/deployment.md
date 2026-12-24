# Deployment

The step-by-step guide is [setup.md](setup.md); upgrades and rollback are in [upgrading.md](upgrading.md).

## Single machine

See the quick start in the README. The systemd user unit is `deploy/aetheris.service` (it runs
`~/aetheris/.venv/bin/aetheris`); `deploy/aetheris-recall.timer` reindexes long-term memory every 15 minutes.

```bash
.venv/bin/aetheris-recall setup     # download the embedding model once (~400 MB)
.venv/bin/aetheris-recall index
```

## Brain on a VM, workers on a workstation

1. On the VM: clone to `~/aetheris`, `uv sync`, put `config.yaml` and `aetheris.env` in `~/.config/aetheris/`.
2. Give the VM's user an ssh key that can log in to the workstation (`ssh desktop true` must work non-interactively)
   and set `workers.host: desktop`.
3. On the workstation: clone to the path in `workers.remote_dir` and `uv sync` (the worker MCP runs from it), and
   log in to Claude Code (`claude`). Workers never see `ANTHROPIC_API_KEY`; they use that login.
4. Bind the API to an address the workstation can reach (`api.host`, `api.worker_url`) and set
   `AETHERIS_API_TOKEN`. A tailnet address works well; don't expose the API to the internet.
5. Install and start the unit on the VM.

## Container

The [Dockerfile](../Dockerfile) builds a generic image: Python 3.13, the package, ffmpeg (`--build-arg WITH_FFMPEG=0`
to leave it out) and the Claude Code CLI for local workers (`--build-arg WITH_CLAUDE=0` when workers run on another
host). It runs as the non-root user `aetheris` (`--build-arg UID=...` to match a host user), binds the API to
`0.0.0.0:8787`, and keeps the database in `/data`. Settings come in the usual way, with the usual precedence
(defaults < `config.yaml` < environment):

| Path / variable | What |
|---|---|
| `/config/config.yaml` | your `config.yaml` (mount read-only; missing = defaults) |
| `/config/aetheris.env` | your `.env`; or pass the same variables with `-e` / `--env-file` |
| `/data` | database and worker scratch (`AETHERIS_DATA`) |
| `/home/aetheris` | the Claude Code login (`~/.claude`), project checkouts (`~/Projects`), archives |
| `AETHERIS_API_TOKEN` | required: the API is not on loopback inside a container |
| `AETHERIS_APP_TOKEN` | the app's token (required headless) |
| `AETHERIS_DISCORD=0` | headless: the app is the only surface, no `DISCORD_*` needed |

```bash
docker build -t aetheris .
docker run -d --name aetheris --restart unless-stopped -p 127.0.0.1:8787:8787 \
  -v "$PWD/config:/config:ro" -v aetheris-data:/data -v aetheris-home:/home/aetheris \
  -e AETHERIS_DISCORD=0 aetheris
docker exec -it aetheris claude          # once: log in to Claude Code for the workers (kept in aetheris-home)
docker logs -f aetheris
```

Publish the port only where the app's web server can reach it (loopback, a private network or a tailnet), never to
the internet; the web server is the only client of `/app/v1`. Workers in the container run Claude Code with
`bypassPermissions` inside it, so mount only what they should touch. With `workers.host` set, workers run over ssh
on that host instead: mount an ssh key into `/home/aetheris/.ssh` and set `api.worker_url` to an address of the
container that host can reach. The self-restart used by deploys (`systemctl --user`) does not exist in a container;
update by rebuilding the image and recreating the container.

## Self-deploy with automatic rollback

`deploy/self-deploy.sh` runs from a source checkout (normally `self_evolve.repo` on the workstation):

1. runs the test suite (refuses to deploy on failure),
2. snapshots the brain host's `~/aetheris` and `~/.config/aetheris/config.yaml`,
3. rsyncs the code (and your local `~/.config/aetheris/config.yaml`, if present) to `deploy.target`, refreshes the
   worker copy, `uv sync`, `aetheris.config check`,
4. waits until the brain is idle (`GET /busy`), restarts it, polls `GET /health`,
5. on failure restores the snapshot (code and config) and restarts the old version.

Set `deploy.target` (e.g. `aetheris@192.0.2.40`) and `deploy.api_url` (the API as seen from that host). With an empty
target it restarts the local service instead.

## Upgrading

`git pull && uv sync && systemctl --user restart aetheris`. Database migrations run at startup. If you are upgrading
an install that used older table or key names, map them with `storage.legacy_renames`.
