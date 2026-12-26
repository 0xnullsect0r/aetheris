#!/bin/bash
# Self-deploy, run from the source checkout (self_evolve.repo) after a builder has committed and pushed.
# Ships the code (and the private config.yaml) to the brain host, restarts the brain once it is idle, health-checks
# it, and rolls the code AND config back automatically if it comes up unhealthy.
#
# Settings (env wins, else config.yaml via `python -m aetheris.config get`):
#   AETHERIS_DEPLOY_TARGET   ssh target of the brain host, e.g. aetheris@203.0.113.5 (deploy.target).
#                          Empty = the brain runs on this machine: restart the local service only.
#   AETHERIS_DEPLOY_API_URL  the brain's API as seen from the target host (deploy.api_url), default http://127.0.0.1:8787
#   AETHERIS_DEPLOY_CONFIG   local config.yaml to ship (default ~/.config/aetheris/config.yaml; skipped if missing)
#   AETHERIS_DEPLOY_TRUST_CI =1: a green CI run for exactly this commit replaces the local test run (clean tree only)
#   AETHERIS_WORKER_COPY     local worker copy to refresh (default ~/aetheris, used by the worker MCP; "" = skip)
#   AETHERIS_DEPLOY_WAIT     max seconds to wait for the brain to go idle (deploy.wait_seconds, default 900)
#   AETHERIS_DEPLOY_SOAK     seconds the new brain must stay healthy after its restart, else rollback (default 180)
#   AETHERIS_DEPLOY_MAX_CPU  average CPU percent allowed over that window (default 90)
#   AETHERIS_DEPLOY_DRY_RUN  =1: preflight and print what would happen; nothing is copied or restarted
set -uo pipefail
SRC="${AETHERIS_SRC:-$(cd "$(dirname "$0")/.." && pwd)}"
PY="$SRC/.venv/bin/python"; [ -x "$PY" ] || PY=python3
cfg() { (cd "$SRC" && "$PY" -m aetheris.config get "$1" 2>/dev/null); }
VM="${AETHERIS_DEPLOY_TARGET:-$(cfg deploy.target)}"
API="${AETHERIS_DEPLOY_API_URL:-$(cfg deploy.api_url)}"; API="${API:-http://127.0.0.1:8787}"
WAIT="${AETHERIS_DEPLOY_WAIT:-$(cfg deploy.wait_seconds)}"; WAIT="${WAIT:-900}"
WCAP="$(cfg deploy.wait_for_workers_minutes)"; WCAP="${WCAP:-10}"
# the brain also waits up to WCAP minutes for worker turns: wait at least that long (plus slack) for its restart
[ "$WAIT" -lt $((WCAP * 60 + 120)) ] && WAIT=$((WCAP * 60 + 120))
CONF="${AETHERIS_DEPLOY_CONFIG:-$HOME/.config/aetheris/config.yaml}"
WORKER_COPY="${AETHERIS_WORKER_COPY-$HOME/aetheris}"
EX="--exclude .venv --exclude .git --exclude __pycache__ --exclude config.yaml --exclude .env"

if [ -n "$VM" ]; then
  R() { ssh -o BatchMode=yes "$VM" "$@"; }
else
  R() { bash -c "$*"; }
fi
# one deploy at a time (two builders deploying back to back restarted the brain twice in two minutes)
exec 9>"${XDG_RUNTIME_DIR:-/tmp}/aetheris-self-deploy.lock"
flock -w 3600 9 || { echo "[self-deploy] another deploy is still running"; exit 6; }
echo "[self-deploy] source $SRC -> ${VM:-this machine}${WORKER_COPY:+ + worker copy $WORKER_COPY}"

# preflight: offline tests (incl. the API's strict-tool limits, which /health can't catch) and the privacy check
# AETHERIS_DEPLOY_TRUST_CI=1: a green CI run for exactly this commit (clean tree) stands in for the local run, for a
# source host too loaded to run the suite in time (a swarm of agents); otherwise the full suite runs here
CI_OK=""
if [ "${AETHERIS_DEPLOY_TRUST_CI:-}" = 1 ] && command -v gh >/dev/null && [ -z "$(git -C "$SRC" status --porcelain)" ]; then
  HEAD_SHA=$(git -C "$SRC" rev-parse HEAD)
  if [ "$(cd "$SRC" && gh run list --commit "$HEAD_SHA" --workflow CI --json conclusion -q '.[0].conclusion' 2>/dev/null)" = success ]; then
    CI_OK=1; echo "[self-deploy] CI passed for $HEAD_SHA: using it instead of the local test run"
  else
    echo "[self-deploy] no green CI run for $HEAD_SHA: running the tests here"
  fi
fi
if [ -z "$CI_OK" ] && ! bash "$SRC/scripts/test.sh" "$PY" >/tmp/aetheris-deploy-tests.log 2>&1; then
  grep -E "^FAIL" /tmp/aetheris-deploy-tests.log; echo "[self-deploy] tests failed — not deploying"; exit 3
fi
TOK=$(R 'grep -h ^AETHERIS_API_TOKEN= ~/.config/aetheris/aetheris.env 2>/dev/null | cut -d= -f2') || true
if [ "${AETHERIS_DEPLOY_DRY_RUN:-}" = 1 ]; then
  echo "[self-deploy] DRY RUN: would ship $(git -C "$SRC" rev-parse --short HEAD 2>/dev/null) to ${VM:-this machine}"
  echo "[self-deploy] brain now: $(R "systemctl --user show aetheris -p MainPID -p NRestarts -p MemoryCurrent -p MemoryHigh -p MemoryMax --value | tr '\n' ' '" 2>/dev/null)"
  echo "[self-deploy] in flight: $(R "curl -sk -m5 -H 'X-Aetheris-Token: $TOK' $API/busy" 2>/dev/null || echo unreachable)"
  echo "[self-deploy] would wait up to ${WAIT}s for idle, then require ${AETHERIS_DEPLOY_SOAK:-180}s of stability; nothing changed"
  exit 0
fi

# version of what is about to run: major.minor from pyproject + build (commit count) + commit, in aetheris/BUILD
VERSION=$(cd "$SRC" && "$PY" -m aetheris.version write "$SRC") && echo "[self-deploy] version $VERSION" \
  || echo "[self-deploy] WARNING: could not write the build version"

# snapshot code + config for rollback
R 'rm -rf ~/aetheris.bak && cp -a ~/aetheris ~/aetheris.bak && { [ -f ~/.config/aetheris/config.yaml ] && cp -a ~/.config/aetheris/config.yaml ~/.config/aetheris/config.yaml.bak || rm -f ~/.config/aetheris/config.yaml.bak; }' \
  || { echo "[self-deploy] snapshot failed"; exit 2; }

if [ -n "$WORKER_COPY" ] && [ "$(realpath -m "$WORKER_COPY")" != "$(realpath -m "$SRC")" ]; then
  rsync -a $EX "$SRC"/ "$WORKER_COPY/"
  # its .venv runs the agents (the Agent SDK lives there): it follows every deploy, or no worker can start here
  (cd "$WORKER_COPY" && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; }) \
    || { echo "[self-deploy] uv sync of the worker copy failed (agents need claude-agent-sdk there)"; exit 2; }
fi
if [ -n "$VM" ]; then
  rsync -a $EX "$SRC"/ "$VM:aetheris/" || { echo "[self-deploy] rsync to $VM failed"; exit 2; }
  if [ -f "$CONF" ]; then
    R 'mkdir -p ~/.config/aetheris' && rsync -a --chmod=F600 "$CONF" "$VM:.config/aetheris/config.yaml" \
      || { echo "[self-deploy] config copy failed"; exit 2; }
  fi
else
  [ "$(realpath -m "$SRC")" != "$(realpath -m ~/aetheris)" ] && rsync -a $EX "$SRC"/ ~/aetheris/
fi
R 'cd ~/aetheris && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; }' || { echo "[self-deploy] uv sync failed"; exit 2; }
# extra worker hosts (workers.hosts, aetheris/placement.py): their Aetheris checkout and .venv follow every deploy
# (the agent runtime there must speak the same protocol). Copied from the brain host, which has the ssh access.
HOSTS_LIST="$( (cd "$SRC" && "$PY" -c 'import json
from aetheris import config
for h in (config.get("workers.hosts") or {}).values():
    if isinstance(h, dict) and h.get("target") and h.get("enabled", True):
        print(h["target"], h.get("remote_dir") or "aetheris")' 2>/dev/null) )"
if [ -n "$HOSTS_LIST" ]; then
  while read -r HT HD; do
    [ -n "$HT" ] || continue
    if R "rsync -a $EX ~/aetheris/ $HT:$HD/ && ssh -o BatchMode=yes $HT 'cd $HD && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; }'"; then
      echo "[self-deploy] worker host $HT refreshed"
    else
      echo "[self-deploy] WARNING: worker host $HT not refreshed (its agents keep the previous code)"
    fi
  done <<< "$HOSTS_LIST"
fi
# heavy-process lanes enforcer (aetheris/lanes.py) on every worker host: the local worker copy and workers.hosts.
# The brain's lanes block goes to each host's ~/.config/aetheris/lanes.json (the enforcer and the agents' shim read
# it there); lanes.enabled false = the unit is stopped and disabled (it resumes anything it had stopped).
LANES_B64="$( (cd "$SRC" && "$PY" -c 'import base64, json
from aetheris import config
print(base64.b64encode(json.dumps(config.get("lanes") or {}).encode()).decode())' 2>/dev/null) )"
LANES_ON="$( (cd "$SRC" && "$PY" -c 'from aetheris import config
print(1 if (config.get("lanes") or {}).get("enabled", True) else 0)' 2>/dev/null) )"
lanes_script() {   # $1 = the Aetheris checkout on that host (absolute, or relative to its home)
  local D="$1" U
  case "$D" in /*) U="$D";; *) D="${D#\~/}"; U="%h/$D"; D="\$HOME/$D";; esac
  echo "set -e; mkdir -p ~/.config/systemd/user ~/.config/aetheris; cd \"$D\"; \
echo '$LANES_B64' | base64 -d > ~/.config/aetheris/lanes.json.tmp; mv ~/.config/aetheris/lanes.json.tmp ~/.config/aetheris/lanes.json; \
if [ '$LANES_ON' = 0 ]; then systemctl --user disable --now aetheris-lanes >/dev/null 2>&1 || true; exit 0; fi; \
sed 's#%h/aetheris#$U#g' deploy/aetheris-lanes.service > ~/.config/systemd/user/aetheris-lanes.service.tmp; \
mv ~/.config/systemd/user/aetheris-lanes.service.tmp ~/.config/systemd/user/aetheris-lanes.service; \
systemctl --user daemon-reload; systemctl --user enable aetheris-lanes >/dev/null 2>&1; systemctl --user restart aetheris-lanes"
}
if [ -n "$LANES_B64" ] && [ -n "$WORKER_COPY" ] && systemctl --user show-environment >/dev/null 2>&1; then
  bash -c "$(lanes_script "$WORKER_COPY")" && echo "[self-deploy] lanes enforcer installed on this machine" \
    || echo "[self-deploy] WARNING: lanes enforcer not installed on this machine"
fi
if [ -n "$LANES_B64" ] && [ -n "$HOSTS_LIST" ]; then
  while read -r HT HD; do
    [ -n "$HT" ] || continue
    if R "ssh -o BatchMode=yes $HT $(printf %q "$(lanes_script "$HD")")"; then
      echo "[self-deploy] lanes enforcer installed on $HT"
    else
      echo "[self-deploy] WARNING: lanes enforcer not installed on $HT"
    fi
  done <<< "$HOSTS_LIST"
fi
R 'cd ~/aetheris && .venv/bin/python -m aetheris.config check' || echo "[self-deploy] WARNING: config check reported problems (see above)"

# systemd units (before the restart, so the brain's one restart picks up its new unit; daemon-reload alone never
# restarts a running service, and a new WatchdogSec only applies from its next start). The previous brain unit is
# kept as aetheris.service.prev for the rollback. Memory/task limits from config go in a drop-in.
LIM=""
for kv in "MemoryHigh=$(cfg deploy.memory_high)" "MemoryMax=$(cfg deploy.memory_max)" "TasksMax=$(cfg deploy.tasks_max)"; do
  [ -n "${kv#*=}" ] && [ "${kv#*=}" != None ] && LIM="$LIM$kv\n"
done
R "U=~/.config/systemd/user; mkdir -p \$U/aetheris.service.d && \
   { [ -f \$U/aetheris.service ] && cp -a \$U/aetheris.service \$U/aetheris.service.prev || rm -f \$U/aetheris.service.prev; } && \
   for u in aetheris.service aetheris-control.service; do cmp -s ~/aetheris/deploy/\$u \$U/\$u || cp ~/aetheris/deploy/\$u \$U/\$u; done && \
   if [ -n '$LIM' ]; then printf '[Service]\n%b' '$LIM' > \$U/aetheris.service.d/50-limits.conf; else rm -f \$U/aetheris.service.d/50-limits.conf; fi && \
   systemctl --user daemon-reload" || echo "[self-deploy] WARNING: could not install the systemd units"

# Restart only when nothing is in flight, so no reply is ever cut off. The brain does the restart itself
# (POST /restart): it checks idle and asks systemd to restart in the same event-loop step, so no message can
# slip in between a poll and the restart. If it is still busy after WAIT seconds the restart stays queued in
# the brain; we never force it. Old builds without /restart: wait on /busy, and an unanswered /busy (frozen
# event loop, timeout) means busy, never idle.
curl_api() { R "curl -sk -m5 -H 'X-Aetheris-Token: $TOK' $API$1" 2>/dev/null; }
# the builder running this deploy is never waited for (its turn can't end while it waits): the brain matches it by
# AETHERIS_WORKER_ID or by working in this source checkout
SRC_ABS=$(realpath -m "$SRC")
before=$(curl_api /health_info)
r=$(R "curl -sk -m5 -o /dev/null -w '%{http_code}' -X POST -H 'X-Aetheris-Token: $TOK' -H 'Content-Type: application/json' -d '{\"reason\":\"self-deploy\",\"source\":\"$SRC_ABS\",\"exclude_workers\":[\"${AETHERIS_WORKER_ID:-}\"]}' $API/restart" 2>/dev/null)
if [ "$r" = 200 ]; then
  echo "[self-deploy] restart queued in the brain (runs when idle)"
  waited=0; restarted=
  while [ "$waited" -lt "$WAIT" ]; do
    sleep 5; waited=$((waited+5))
    now=$(curl_api /health_info)
    if [ -n "$now" ] && [ "$now" != "$before" ]; then restarted=1; break; fi
    [ $((waited % 60)) -eq 0 ] && echo "[self-deploy] waiting for the brain to go idle: $(curl_api /busy)"
  done
  if [ -z "$restarted" ]; then
    echo "[self-deploy] brain still busy after ${WAIT}s; restart stays queued (new code is in place, backup kept at ~/aetheris.bak). Not forcing it."
    exit 5
  fi
else
  waited=0; idle_n=0; down_n=0
  while :; do
    code=$(R "curl -sk -m5 -o /dev/null -w '%{http_code}' -H 'X-Aetheris-Token: $TOK' $API/busy" 2>/dev/null)
    b=$(curl_api /busy)
    if [ "$code" = 404 ]; then break; fi                                    # very old build: no gate
    if [ -z "$b" ] || [ "$code" != 200 ]; then                              # frozen or down
      if curl_api /health | grep -q '"ok"'; then down_n=0; else down_n=$((down_n+1)); fi
      [ "$down_n" -ge 6 ] && { echo "[self-deploy] brain is down; restarting"; break; }  # nothing to cut off
      idle_n=0
    elif echo "$b" | grep -q '"idle": true'; then
      idle_n=$((idle_n+1)); [ "$idle_n" -ge 2 ] && break
    else
      idle_n=0
    fi
    sleep 3; waited=$((waited+3))
    if [ "$waited" -ge "$WAIT" ]; then
      echo "[self-deploy] brain still busy after ${WAIT}s; NOT restarting mid-turn. New code is in place (backup kept); restart later."
      exit 5
    fi
  done
  R 'systemctl --user restart aetheris'
fi

ok=
for i in $(seq 1 24); do
  sleep 5
  if curl_api /health | grep -q '"ok"'; then ok=1; break; fi
done

# Stability window (AETHERIS_DEPLOY_SOAK seconds, default 180; 0 = off). A brain can answer /health once and then
# wedge: on 2026-12-26 each restart came up healthy, then spun at 100% CPU once the 120 s startup allowance ended (the
# app's /threads polls) and the watchdog restarted it again and again. So the new build must stay up for the window:
# /health answering within 3 s, no systemd restart (NRestarts unchanged, same MainPID), memory under MemoryHigh and
# average CPU under AETHERIS_DEPLOY_MAX_CPU percent (default 90). Any miss is UNHEALTHY: the rollback below runs.
SOAK_S="${AETHERIS_DEPLOY_SOAK:-180}"; MAXCPU="${AETHERIS_DEPLOY_MAX_CPU:-90}"
if [ -n "$ok" ] && [ "$SOAK_S" -gt 0 ]; then
  svc() { R "systemctl --user show aetheris -p $1 --value" 2>/dev/null; }
  pid0=$(svc MainPID); nr0=$(svc NRestarts); cpu0=$(svc CPUUsageNSec); t0=$(date +%s)
  high=$(svc MemoryHigh)
  echo "[self-deploy] stability window ${SOAK_S}s (pid $pid0)"
  el=0
  while [ "$el" -lt "$SOAK_S" ]; do
    sleep 10; el=$(( $(date +%s) - t0 ))
    why=
    h=$(R "curl -sk -m3 -H 'X-Aetheris-Token: $TOK' $API/health" 2>/dev/null)
    echo "$h" | grep -q '"ok"' || why="/health did not answer ok within 3 s"
    [ "$(svc MainPID)" = "$pid0" ] && [ "$(svc NRestarts)" = "$nr0" ] || why="the brain restarted during the window"
    mem=$(svc MemoryCurrent)
    if [ -z "$why" ] && [ "${mem:-0}" -gt 0 ] 2>/dev/null && [ "${high:-infinity}" != infinity ] && [ "$mem" -ge "$high" ]; then
      why="memory $((mem / 1048576)) MB reached MemoryHigh"
    fi
    if [ -n "$why" ]; then echo "[self-deploy] stability window failed after ${el}s: $why"; ok=; break; fi
  done
  if [ -n "$ok" ]; then
    cpu1=$(svc CPUUsageNSec); el=$(( $(date +%s) - t0 ))
    pc=$(( (cpu1 - cpu0) / 10000000 / (el > 0 ? el : 1) ))
    echo "[self-deploy] window: average CPU ${pc}%, memory $(( $(svc MemoryCurrent) / 1048576 )) MB"
    if [ "$pc" -ge "$MAXCPU" ]; then echo "[self-deploy] stability window failed: CPU ${pc}% >= ${MAXCPU}%"; ok=; fi
  fi
fi

if [ -n "$ok" ]; then
  R 'rm -rf ~/aetheris.bak ~/.config/aetheris/config.yaml.bak'
  # long-term memory reindex timer (idempotent)
  R 'mkdir -p ~/.config/systemd/user && cp ~/aetheris/deploy/aetheris-recall.service ~/aetheris/deploy/aetheris-recall.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now aetheris-recall.timer' \
    || echo "[self-deploy] WARNING: could not install aetheris-recall.timer"
  # the control service (Stop / watchdog that work while the brain is wedged): tiny, restarted on every deploy
  R 'systemctl --user enable aetheris-control >/dev/null 2>&1; systemctl --user restart aetheris-control && rm -f ~/.config/systemd/user/aetheris.service.prev' \
    || echo "[self-deploy] WARNING: could not (re)start aetheris-control"
  echo "[self-deploy] OK — brain healthy on new version"
  exit 0
fi

echo "[self-deploy] UNHEALTHY after restart — rolling back"
# the old unit back first (the old code may not ping the systemd watchdog), then the old control service or none
R 'U=~/.config/systemd/user; rm -rf ~/aetheris && mv ~/aetheris.bak ~/aetheris && { [ -f ~/.config/aetheris/config.yaml.bak ] && mv ~/.config/aetheris/config.yaml.bak ~/.config/aetheris/config.yaml || true; } && cd ~/aetheris && { command -v uv >/dev/null && uv sync -q || ~/.local/bin/uv sync -q; } && { [ -f $U/aetheris.service.prev ] && mv $U/aetheris.service.prev $U/aetheris.service; systemctl --user daemon-reload; true; } && systemctl --user restart aetheris; if [ -f ~/aetheris/aetheris/control_service.py ]; then systemctl --user restart aetheris-control; else systemctl --user disable --now aetheris-control 2>/dev/null; fi; true'
echo "[self-deploy] rolled back. The new code is pushed to git but NOT live; report what failed."
exit 1
