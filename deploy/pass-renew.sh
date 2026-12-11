#!/bin/bash
# Renew Aetheris's Proton Pass agent token for another year. An agent session can't renew itself, so this logs in
# as you (web login link), renews, records the new expiry, and logs your session out again.
# Run on the worker host in a terminal: bash deploy/pass-renew.sh [agent-name]
set -euo pipefail
export PROTON_PASS_KEY_PROVIDER=fs PROTON_PASS_DISABLE_TELEMETRY=1
NAME=${1:-Aetheris}
ENV=~/.config/aetheris/pass.env
pass-cli logout --force >/dev/null 2>&1 || true
pass-cli login
OUT=$(pass-cli agent renew "$NAME" --expiration 1y)
TOKEN=$(grep -oE 'pst_[A-Za-z0-9_-]+::[A-Za-z0-9_+/=-]+' <<<"$OUT" | head -1 || true)
umask 077
if [ -n "$TOKEN" ]; then
  sed -i '/^PROTON_PASS_AGENT_TOKEN=/d' "$ENV"
  echo "PROTON_PASS_AGENT_TOKEN=$TOKEN" >> "$ENV"
fi
sed -i '/^PROTON_PASS_AGENT_EXPIRES=/d' "$ENV"
echo "PROTON_PASS_AGENT_EXPIRES=$(date -d '+1 year' +%F)" >> "$ENV"
pass-cli logout >/dev/null 2>&1 || true
echo "Renewed '$NAME' until $(grep ^PROTON_PASS_AGENT_EXPIRES= "$ENV" | cut -d= -f2). Aetheris picks it up on its next Pass call."
