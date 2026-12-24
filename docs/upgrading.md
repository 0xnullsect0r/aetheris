# Upgrading and rolling back

Versions are `<major.minor from pyproject.toml>.<commit count>`: every commit on `main` is a build. The running version
is in `GET /app/v1/info` and `GET /health_info`. What changed: [CHANGELOG.md](../CHANGELOG.md).

## Container (layout A)

The aetheris-app compose file runs an updater that follows the published images (`AETHERIS_TAG`, default `latest`).
To update by hand: `docker compose pull && docker compose up -d`. To go back, pin `AETHERIS_TAG` to an older release in
`.env` and `docker compose up -d`. Database migrations run at startup and are additive.

## systemd install, by hand

```sh
cd ~/aetheris && git pull && uv sync
.venv/bin/python -m aetheris.config check
systemctl --user restart aetheris
```

To go back: `git checkout <older commit> && uv sync && systemctl --user restart aetheris`. If you upgrade an install that
used older table or key names, map them with `storage.legacy_renames`.

## Self-deploy with automatic rollback (recommended for layout B)

`bash deploy/self-deploy.sh`, from a source checkout on the workstation (normally `self_evolve.repo`), with
`deploy.target` (ssh target of the brain host, e.g. `aetheris@192.0.2.40`) and `deploy.api_url` set:

1. runs the whole test suite (`scripts/test.sh`); refuses to deploy on a failure (exit 3),
2. writes the build version into `aetheris/BUILD`,
3. snapshots the brain host's `~/aetheris` and `~/.config/aetheris/config.yaml` (to `~/aetheris.bak`, `config.yaml.bak`),
4. rsyncs the code (and your local `~/.config/aetheris/config.yaml`, if present) to the brain host and refreshes the
   worker host's checkout, `uv sync`, `aetheris.config check`,
5. asks the brain to restart itself (`POST /restart`): it restarts as soon as no brain turn, owner message or compaction
   is in flight, waiting up to `deploy.wait_for_workers_minutes` for worker turns (never for the builder running the
   deploy). `GET /busy` shows what holds it. If the brain stays busy past the script's wait, the restart stays queued in
   the brain and happens when it is idle (exit 5; the new code is in place, the snapshot is kept),
6. polls `/health` for two minutes; healthy → removes the snapshot and refreshes the recall timer (exit 0); unhealthy →
   **restores the snapshot (code and config) and restarts the old version** (exit 1).

With an empty `deploy.target` it restarts the local service instead. Builders started by `self_evolve` use this script.

**Rolling back a healthy deploy later:** the snapshot is removed once the new version is healthy, so roll back through
git: `git checkout <older commit> && bash deploy/self-deploy.sh` (it tests and deploys that tree), then return to `main`
and fix forward.

## Keep secrets out of a public fork

Before pushing your own fork, install the pre-push hook (`ln -sf ../../scripts/pre-push .git/hooks/pre-push`): it runs
`scripts/check_public.py` (private IPs, Discord-style ids, home paths, plus your own `private-terms.txt`) and gitleaks.
