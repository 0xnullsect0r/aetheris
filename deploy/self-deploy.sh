#!/bin/bash
# Self-deploy, run from the source checkout (self_evolve.repo) after a builder has committed and pushed.
# Ships the code (and the private config.yaml) to the brain host, restarts the brain once it is idle, health-checks
# it, and rolls the code AND config back automatically if it comes up unhealthy.
#
# Settings (env wins, else config.yaml via `python -m jarvis.config get`):
#   JARVIS_DEPLOY_TARGET   ssh target of the brain host, e.g. jarvis@203.0.113.5 (deploy.target).
#                          Empty = the brain runs on this machine: restart the local service only.
#   JARVIS_DEPLOY_API_URL  the brain's API as seen from the target host (deploy.api_url), default http://127.0.0.1:8787
#   JARVIS_DEPLOY_CONFIG   local config.yaml to ship (default ~/.config/jarvis/config.yaml; skipped if missing)
#   JARVIS_WORKER_COPY     local worker copy to refresh (default ~/jarvis, used by the worker MCP; "" = skip)
#   JARVIS_DEPLOY_WAIT     max seconds to wait for the brain to go idle (deploy.wait_seconds, default 900)
set -uo pipefail
SRC="${JARVIS_SRC:-$(cd "$(dirname "$0")/.." && pwd)}"
PY="$SRC/.venv/bin/python"; [ -x "$PY" ] || PY=python3
cfg() { (cd "$SRC" && "$PY" -m jarvis.config get "$1" 2>/dev/null); }
VM="${JARVIS_DEPLOY_TARGET:-$(cfg deploy.target)}"
API="${JARVIS_DEPLOY_API_URL:-$(cfg deploy.api_url)}"; API="${API:-http://127.0.0.1:8787}"
WAIT="${JARVIS_DEPLOY_WAIT:-$(cfg deploy.wait_seconds)}"; WAIT="${WAIT:-900}"
CONF="${JARVIS_DEPLOY_CONFIG:-$HOME/.config/jarvis/config.yaml}"
WORKER_COPY="${JARVIS_WORKER_COPY-$HOME/jarvis}"
EX="--exclude .venv --exclude .git --exclude __pycache__ --exclude config.yaml --exclude .env"

if [ -n "$VM" ]; then
  R() { ssh -o BatchMode=yes "$VM" "$@"; }
else
  R() { bash -c "$*"; }
fi
echo "[self-deploy] source $SRC -> ${VM:-this machine}${WORKER_COPY:+ + worker copy $WORKER_COPY}"

# preflight: offline tests (incl. the API's strict-tool limits, which /health can't catch) and the privacy check
if ! bash "$SRC/scripts/test.sh" "$PY" >/tmp/jarvis-deploy-tests.log 2>&1; then
  grep -E "^FAIL" /tmp/jarvis-deploy-tests.log; echo "[self-deploy] tests failed — not deploying"; exit 3
fi
TOK=$(R 'grep -h ^JARVIS_API_TOKEN= ~/.config/jarvis/jarvis.env 2>/dev/null | cut -d= -f2') || true

# snapshot code + config for rollback
R 'rm -rf ~/jarvis.bak && cp -a ~/jarvis ~/jarvis.bak && { [ -f ~/.config/jarvis/config.yaml ] && cp -a ~/.config/jarvis/config.yaml ~/.config/jarvis/config.yaml.bak || rm -f ~/.config/jarvis/config.yaml.bak; }' \
  || { echo "[self-deploy] snapshot failed"; exit 2; }

if [ -n "$WORKER_COPY" ] && [ "$(realpath -m "$WORKER_COPY")" != "$(realpath -m "$SRC")" ]; then
  rsync -a $EX "$SRC"/ "$WORKER_COPY/"
fi
if [ -n "$VM" ]; then
  rsync -a $EX "$SRC"/ "$VM:jarvis/" || { echo "[self-deploy] rsync to $VM failed"; exit 2; }
  if [ -f "$CONF" ]; then
    R 'mkdir -p ~/.config/jarvis' && rsync -a --chmod=F600 "$CONF" "$VM:.config/jarvis/config.yaml" \
      || { echo "[self-deploy] config copy failed"; exit 2; }
  fi
else
  [ "$(realpath -m "$SRC")" != "$(realpath -m ~/jarvis)" ] && rsync -a $EX "$SRC"/ ~/jarvis/
fi
R 'cd ~/jarvis && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; }' || { echo "[self-deploy] uv sync failed"; exit 2; }
R 'cd ~/jarvis && .venv/bin/python -m jarvis.config check' || echo "[self-deploy] WARNING: config check reported problems (see above)"

# Restart only when no brain turn / owner message / compaction is in flight, so no reply is dropped.
# (Messages cut off anyway are re-run on startup.)
curl_api() { R "curl -sk -m3 -H 'X-Jarvis-Token: $TOK' $API$1" 2>/dev/null; }
waited=0; idle_n=0
while [ "$waited" -lt "$WAIT" ]; do
  b=$(curl_api /busy)
  if [ -z "$b" ] || ! echo "$b" | grep -q '"idle"'; then break; fi   # old build without /busy, or down
  if echo "$b" | grep -q '"idle": true'; then
    idle_n=$((idle_n+1)); [ "$idle_n" -ge 2 ] && break   # idle on two polls 3s apart
  else
    idle_n=0; [ $((waited % 30)) -eq 0 ] && echo "[self-deploy] waiting for the brain to go idle: $b"
  fi
  sleep 3; waited=$((waited+3))
done
[ "$waited" -ge "$WAIT" ] && echo "[self-deploy] still busy after ${WAIT}s; restarting anyway (cut-off messages are re-run on startup)"
R 'systemctl --user restart jarvis'

ok=
for i in $(seq 1 24); do
  sleep 5
  if curl_api /health | grep -q '"ok"'; then ok=1; break; fi
done

if [ -n "$ok" ]; then
  R 'rm -rf ~/jarvis.bak ~/.config/jarvis/config.yaml.bak'
  # long-term memory reindex timer (idempotent)
  R 'mkdir -p ~/.config/systemd/user && cp ~/jarvis/deploy/jarvis-recall.service ~/jarvis/deploy/jarvis-recall.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now jarvis-recall.timer' \
    || echo "[self-deploy] WARNING: could not install jarvis-recall.timer"
  echo "[self-deploy] OK — brain healthy on new version"
  exit 0
fi

echo "[self-deploy] UNHEALTHY after restart — rolling back"
R 'rm -rf ~/jarvis && mv ~/jarvis.bak ~/jarvis && { [ -f ~/.config/jarvis/config.yaml.bak ] && mv ~/.config/jarvis/config.yaml.bak ~/.config/jarvis/config.yaml || true; } && cd ~/jarvis && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; } && systemctl --user restart jarvis'
echo "[self-deploy] rolled back. The new code is pushed to git but NOT live; report what failed."
exit 1
