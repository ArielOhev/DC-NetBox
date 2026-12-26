#!/usr/bin/env bash
# Check that the lab works: first the automated tests, then the live NetBox.
# Read-only. Exits with 1 if anything differs from the expected result.
#
# Usage (from anywhere, no venv needed):
#   ./scripts/verify.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

failed=0

echo "== Simulate Impact: tests of the calculation"
python3 -m unittest discover -s plugins/netbox-impact-simulation/tests || failed=1

echo ""
echo "== Simulate Impact: live NetBox against the expected results"
python3 scripts/verify_simulate_impact.py || failed=1

echo ""
if [[ "${failed}" -ne 0 ]]; then
  echo "Verification FAILED, see above."
  exit 1
fi
echo "Verification passed."
