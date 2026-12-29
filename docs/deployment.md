# Deployment

The step-by-step guide is [setup.md](setup.md); upgrades and rollback are in [upgrading.md](upgrading.md).

## Single machine

See the quick start in the README. The systemd user unit is `deploy/aetheris.service` (it runs
`~/aetheris/.venv/bin/aetheris`); `deploy/aetheris-recall.timer` reindexes long-term memory every 2 hours. It runs at idle I/O priority, which
only takes effect with the `bfq` I/O scheduler: on the brain host set it (`echo bfq | sudo tee
/sys/block/<disk>/queue/scheduler`, plus a udev rule to keep it). Under `mq-deadline` the reindex saturated the
disk and every database call on the event loop stalled 1-9 s.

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
5. Install and start the units on the VM (see "Control service and memory safety" below).

## Control service and memory safety

The brain's own controls live on its single event loop, so a starved loop (or a VM out of memory) takes Stop down
with it. Three layers keep the owner in control:

- **Control service** (`aetheris/control_service.py`, unit `deploy/aetheris-control.service`): a tiny separate process
  on `api.host:api.control_port` (default 8788) with the app's Bearer token (`AETHERIS_APP_TOKEN`). It serves
  `POST /app/v1/control/hold` (stop / resume), `POST /app/v1/control/stop-agents` and `GET /app/v1/control/health`.
  Stop asks the brain first (3 s); if it doesn't answer, or its turn is still running 5 s later, it SIGKILLs the
  brain's own Claude Code CLI processes (here and on `brain.subscription_host`), sets the hold in the database and,
  when the brain is unresponsive (3 failed health checks in 6 s), restarts it hard. Stop all agents asks the brain,
  then kills agent processes on every host itself (`aetheris.procscan`) and marks the records stopped. Its watchdog
  restarts the brain after 4 failed health checks 15 s apart (3 when the brain spins a CPU) and posts a notice
  once the brain is back. It backs off: each of its restarts in the last 30 min doubles the failures the next one
  needs, and after 3 it stops restarting and tells the owner once (a slow-but-alive brain isn't helped by a cold
  start every 3 minutes; a starved loop is still caught by the systemd watchdog below). The web app sends its control calls here first (`AETHERIS_CONTROL_URL`, default
  `AETHERIS_API_URL` on port 8788) and falls back to the brain's own routes.
  It also answers `GET /app/v1/control` (the brain's answer, or the hold from the database while the brain is wedged),
  so the app keeps its Stop buttons. **Out of band** (the app can't reach anything): `scripts/stop-aetheris` from the
  workstation (ssh to the VM, retries every 5 s), or on the VM `cd ~/aetheris && .venv/bin/python -m
  aetheris.control_service stop` (also `stop-agents --yes`, `resume`, `status`): the same stop code, in its own
  process, needing neither the brain nor the control service.
- **systemd watchdog** (`deploy/aetheris.service`): `WatchdogSec=90`; the brain pings from its event loop
  (`aetheris/sd_notify.py`), so a loop starved for 90 s is aborted (stack traces in the journal) and restarted. The
  unit also sets `RestartSec=5`, `MemoryHigh=60%` / `MemoryMax=75%` / `TasksMax=4096` (override with
  `deploy.memory_high` / `memory_max` / `tasks_max`, written as a drop-in by the deploy), `OOMScoreAdjust=100`
  (the lowest a user unit may ask for) and `OOMPolicy=continue` (an OOM-killed child doesn't stop the brain).
- **VM memory** (`deploy/vm-memory.sh`, run once with sudo; idempotent): zram swap (4-8 GB, zstd; a swapfile if
  zram is impossible), swappiness for zram, and earlyoom set to prefer `claude`/`node`/browsers and avoid the brain
  (`aetheris`), the control service (`aetheris-ctl`), sshd and system daemons.

`deploy/self-deploy.sh` installs or refreshes both units before the brain's one restart (daemon-reload never
restarts a running service; the new unit applies from that restart), then (re)starts `aetheris-control`. A rollback
puts the previous brain unit back. By hand:

```bash
cp ~/aetheris/deploy/aetheris.service ~/aetheris/deploy/aetheris-control.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aetheris-control
systemctl --user restart aetheris          # only when the brain is idle: picks up the watchdog and limits
sudo bash ~/aetheris/deploy/vm-memory.sh   # once; --dry-run shows what it would do
```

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
