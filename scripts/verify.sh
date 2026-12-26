#!/usr/bin/env bash
# Check that the lab works: first the automated tests, then the live NetBox,
# then the rack editor and the MCP server.
# The live comparison of a switch is not part of it, because EVE-NG is usually off:
#   .venv/bin/python discovery/check_switch_drift.py
# Read-only. Exits with 1 if anything differs from the expected result.
#
# Usage (from anywhere, no venv needed):
#   ./scripts/verify.sh
# Only the switch comparison tests and the MCP part use .venv; without it they fail and
# the rest still runs.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

failed=0

echo "== Simulate Impact: tests of the calculation"
python3 -m unittest discover -s plugins/netbox-impact-simulation/tests || failed=1

echo ""
echo "== Simulate Impact: live NetBox against the expected results"
python3 scripts/verify_simulate_impact.py || failed=1

echo ""
echo "== Rack editor: plugin, example design and projected power"
python3 scripts/verify_rack_design.py || failed=1

echo ""
echo "== Switch comparison: tests with saved output, without a switch"
if [[ -x .venv/bin/python ]]; then
  .venv/bin/python -m unittest discover -s discovery/tests || failed=1
else
  echo "[FAIL] .venv not found. Create it and install requirements.txt."
  failed=1
fi

echo ""
echo "== MCP server: answers against a direct read of NetBox"
if [[ -x .venv/bin/python ]]; then
  .venv/bin/python scripts/verify_mcp.py || failed=1
else
  echo "[FAIL] .venv not found. Create it and install requirements.txt."
  failed=1
fi

echo ""
if [[ "${failed}" -ne 0 ]]; then
  echo "Verification FAILED, see above."
  exit 1
fi
echo "Verification passed."
