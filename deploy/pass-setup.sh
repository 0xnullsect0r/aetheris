#!/bin/bash
# One-time: connect Aetheris to Proton Pass with its own *agent* identity (auditable, renewable, revocable).
# Run on the worker host as the normal user, in a terminal (not over a bare ssh pipe): bash deploy/pass-setup.sh
set -euo pipefail
export PROTON_PASS_KEY_PROVIDER=fs PROTON_PASS_DISABLE_TELEMETRY=1
ENV=~/.config/aetheris/pass.env
mkdir -p ~/.config/aetheris; touch "$ENV"; chmod 600 "$ENV"

echo "1/4 Logging in as you (opens a Proton web login link). Sign in with the account that owns your Pass vault."
pass-cli logout --force >/dev/null 2>&1 || true
pass-cli login

echo "2/4 Your vaults:"
pass-cli vault list
read -rp "Vaults Aetheris may use (space-separated, Enter = Personal Shared): " VAULTS
VAULTS=${VAULTS:-"Personal Shared"}
ARGS=()
for v in $VAULTS; do ARGS+=(--vault "$v"); done

echo "3/4 Creating agent 'Aetheris' (1 year, renew with: pass-cli agent renew)"
OUT=$(pass-cli agent create Aetheris --expiration 1y "${ARGS[@]}")
TOKEN=$(grep -oE 'pst_[A-Za-z0-9_-]+::[A-Za-z0-9_+/=-]+' <<<"$OUT" | head -1)
if [ -z "$TOKEN" ]; then echo "Couldn't find the token in:"; echo "$OUT"; exit 1; fi
umask 077
sed -i '/^PROTON_PASS_AGENT_TOKEN=/d; /^PROTON_PASS_AGENT_EXPIRES=/d' "$ENV"
echo "PROTON_PASS_AGENT_TOKEN=$TOKEN" >> "$ENV"
echo "PROTON_PASS_AGENT_EXPIRES=$(date -d '+1 year' +%F)" >> "$ENV"   # Aetheris warns 30 days before

echo "4/4 Logging your user session out (Aetheris only keeps its agent token)"
pass-cli logout >/dev/null 2>&1 || true
echo "Done. See what Aetheris accessed any time: pass-cli agent monitor Aetheris  (after logging in as you)"
