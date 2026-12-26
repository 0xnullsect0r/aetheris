#!/bin/bash
# Prove the five Dec-26 fix branches work together (plus fix/ops-tests), without touching any of them:
#   1. a throwaway worktree off main (under $INTEG_DIR, default ~/.cache/aetheris-integ), a local branch integ/five-<ts>
#   2. merges, in order: connection, worker-stability, responsiveness, stop-control, chat-hygiene, ops-tests
#      (committed tips only: uncommitted work in their worktrees is NOT included, and the script says which have some)
#   3. the full offline suite, tests/test_ops_integration.py with AETHERIS_INTEGRATION_STRICT=1, and a 60 s soak
#      (scripts/soak.py) with thresholds
# Report: per-branch merge result (clean / conflict + files), suite result, the integration test, the soak JSON.
# Exit 0 only when every merge was clean and every check passed. Never pushes, never deploys.
# --ours: resolve conflicting hunks in favour of the branch merged earlier (non-conflicting hunks still merge), then
#   lint for names that no longer exist (ruff F821; a dropped module attribute is caught by the tests instead, e.g.
#   db.kv_set calling threads.drop_alias_cache() fails tests/test_ops_integration.py): connection, worker-stability and responsiveness each fixed the
#   thread list their own way, so a plain merge conflicts. Inspect the result (--keep) before trusting it.
# Usage: scripts/integrate-five.sh [--keep] [--ours] [--soak SECONDS] [branch ...]   (default branches: the six above)
set -uo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PY:-$SRC/.venv/bin/python}"; [ -x "$PY" ] || PY="$HOME/aetheris/.venv/bin/python"; [ -x "$PY" ] || PY=python3
KEEP=; SOAK=60; BR=(); XOURS=()
while [ $# -gt 0 ]; do
  case "$1" in --keep) KEEP=1;; --soak) SOAK="$2"; shift;; --ours) XOURS=(-X ours);; *) BR+=("$1");; esac; shift
done
[ ${#BR[@]} -eq 0 ] && BR=(fix/connection fix/worker-stability fix/responsiveness fix/stop-control fix/chat-hygiene fix/ops-tests)
TS=$(date +%Y%m%d-%H%M%S)
BASE="${INTEG_DIR:-$HOME/.cache/aetheris-integ}"; WT="$BASE/five-$TS"; B="integ/five-$TS"
mkdir -p "$BASE"
# /tmp on a full tmpfs fails tests with ENOSPC; move off it then (a home-path TMPDIR trips test_config's privacy check,
# so only when needed: expect that one failure in that case)
if [ -z "${TMPDIR:-}" ] && [ "$(df --output=avail -k /tmp 2>/dev/null | tail -1)" -lt 1048576 ] 2>/dev/null; then
  export TMPDIR="$BASE/tmp"; echo "[integrate] /tmp is nearly full: TMPDIR=$TMPDIR (test_config's home-path check will fail)"
fi
mkdir -p "${TMPDIR:=/tmp}"
REPORT="$BASE/five-$TS.report"
say() { echo "$*" | tee -a "$REPORT"; }
cleanup() { [ -n "$KEEP" ] && return; git -C "$SRC" worktree remove --force "$WT" >/dev/null 2>&1; git -C "$SRC" branch -D "$B" >/dev/null 2>&1; }
trap cleanup EXIT

git -C "$SRC" worktree add -q -b "$B" "$WT" main || { echo "worktree add failed"; exit 2; }
say "integration $B at $(git -C "$WT" rev-parse --short HEAD) (main), report $REPORT"
ok=1
for b in "${BR[@]}"; do
  if ! git -C "$SRC" rev-parse -q --verify "$b" >/dev/null; then say "  $b: MISSING"; ok=0; continue; fi
  n=$(git -C "$SRC" rev-list --count "main..$b")
  wip=""
  wtp=$(git -C "$SRC" worktree list --porcelain | awk -v b="refs/heads/$b" '/^worktree /{w=$2} $0=="branch "b{print w}')
  [ -n "$wtp" ] && [ -n "$(git -C "$wtp" status --porcelain --untracked-files=no 2>/dev/null)" ] && wip=" (its worktree has UNCOMMITTED changes, not included)"
  if [ "$n" = 0 ]; then say "  $b: no commits beyond main$wip"; [ -n "$wip" ] && ok=0; continue; fi
  if git -C "$WT" merge -q --no-ff --no-edit "${XOURS[@]}" -m "integ: merge $b" "$b" >/dev/null 2>&1; then
    say "  $b: merged clean ($n commits)$wip"
  else
    say "  $b: CONFLICT in: $(git -C "$WT" diff --name-only --diff-filter=U | tr '\n' ' ')$wip"
    git -C "$WT" merge --abort; ok=0
  fi
  [ -n "$wip" ] && ok=0
done

cd "$WT" || exit 2
unset PYTHONPATH
if command -v uvx >/dev/null; then
  if uvx ruff check -q --no-cache --select F821 aetheris/ > "$TMPDIR/ruff-$TS.log" 2>&1; then say "  undefined names: none"
  else say "  undefined names (a merge kept a call to something it dropped):"; tee -a "$REPORT" < "$TMPDIR/ruff-$TS.log"; ok=0; fi
fi
say "--- offline suite"
if bash scripts/test.sh "$PY" > "$TMPDIR/suite-$TS.log" 2>&1; then say "  suite: PASS"; else
  say "  suite: FAIL"; grep -E "^FAIL" "$TMPDIR/suite-$TS.log" | tee -a "$REPORT"; ok=0; fi
say "--- integration (strict)"
if AETHERIS_INTEGRATION_STRICT=1 "$PY" -m pytest -q -p no:cacheprovider tests/test_ops_integration.py > "$TMPDIR/integ-$TS.log" 2>&1; then
  say "  test_ops_integration: PASS"
else
  say "  test_ops_integration: FAIL"; grep -E "Failed:|Error|assert" "$TMPDIR/integ-$TS.log" | head -5 | tee -a "$REPORT"; ok=0
fi
if [ "$SOAK" != 0 ]; then
  say "--- soak ${SOAK}s"
  if "$PY" scripts/soak.py --duration "$SOAK" > "$TMPDIR/soak-$TS.json" 2> "$TMPDIR/soak-$TS.err"; then say "  soak: PASS"; else say "  soak: FAIL"; ok=0; fi
  tail -1 "$TMPDIR/soak-$TS.err" | tee -a "$REPORT"; cat "$TMPDIR/soak-$TS.json" >> "$REPORT"
fi
say "--- result: $([ $ok = 1 ] && echo READY || echo NOT READY)"
[ $ok = 1 ]
