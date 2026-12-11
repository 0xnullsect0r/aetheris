# Deployment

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
