#!/bin/bash
# Run every test file in its own process (tests patch module globals, so they don't share one interpreter).
# Usage: scripts/test.sh [python]   (default: .venv/bin/python, else python3)
set -uo pipefail
cd "$(dirname "$0")/.."
PY=${1:-$( [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3 )}
fail=0
for t in tests/test_*.py; do
  if "$PY" -m pytest -q -p no:cacheprovider "$t" >/tmp/aetheris-test.$$ 2>&1; then
    echo "pass $t"
  else
    echo "FAIL $t"; tail -25 /tmp/aetheris-test.$$; fail=1
  fi
done
rm -f /tmp/aetheris-test.$$
exit $fail
