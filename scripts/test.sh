#!/bin/bash
# Run every test file in its own process (tests patch module globals, so they don't share one interpreter).
# Usage: scripts/test.sh [python]   (default: .venv/bin/python, else python3)
set -uo pipefail
cd "$(dirname "$0")/.."
# test this checkout, never a deployed copy a stale PYTHONPATH points at (aetheris is a namespace package: both merge)
unset PYTHONPATH
PY=${1:-$( [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3 )}
fail=0
export AETHERIS_REGRESSION_STRICT=1   # every catalogued failure (tests/regression) must have its guard
for t in tests/test_*.py tests/chaos/test_*.py tests/regression/test_*.py; do
  if "$PY" -m pytest -q -p no:cacheprovider "$t" >/tmp/aetheris-test.$$ 2>&1; then
    echo "pass $t"
  else
    echo "FAIL $t"; tail -25 /tmp/aetheris-test.$$; fail=1
  fi
done
rm -f /tmp/aetheris-test.$$
exit $fail
