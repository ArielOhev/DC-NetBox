#!/usr/bin/env python3
"""Check the Simulate Impact plugin against the live NetBox (read-only).

The expected results come from the design: the inventory file, the device types
and docs/design.md section 4: racks A01 and A02 are fed directly from the
building panels, all other racks through a UPS and a busway. A difference
therefore means that NetBox is not cabled like the design, or that the
calculation is wrong. The script never changes either of them; it prints the
difference and the PDUs that are fed in another way than the design says.

Usage (from the repo root), normally through scripts/verify.sh:
    python3 scripts/verify_simulate_impact.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

CONTAINER = os.environ.get("NETBOX_CONTAINER", "netbox-docker-netbox-1")
MANAGE = ["/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py"]

# The simulation has to be ready within this time, page rendering not included.
MAX_SECONDS = 2.0
# Loads are compared in kW; the expected values are rounded.
TOLERANCE_KW = 0.05

# Failed devices -> expected counts, and expected (before, after) kW.
SCENARIOS: list[tuple[list[str], dict[str, int], dict[str, tuple[float, float]]]] = [
    (
        ["UPS-A"],
        {"down": 10, "children_down": 0, "lost_redundancy": 76, "children_lost_redundancy": 6},
        {"UPS-B": (29.75, 59.5)},
    ),
    (
        ["UPS-B"],
        {"down": 0, "children_down": 0, "lost_redundancy": 76, "children_lost_redundancy": 6},
        {"UPS-A": (29.75, 59.5)},
    ),
    (
        ["A02-left-PDU"],
        {"down": 1, "children_down": 0, "lost_redundancy": 5, "children_lost_redundancy": 2},
        {"A02-right-PDU": (2.98, 5.97)},
    ),
    (
        ["UPS-A", "UPS-B"],
        {"down": 86, "children_down": 6, "lost_redundancy": 0, "children_lost_redundancy": 0},
        {},
    ),
]

# Rack PDUs that a building feed supplies directly, by design.
DIRECT_PDUS = {"A01-left-PDU", "A01-right-PDU", "A02-left-PDU", "A02-right-PDU"}

# Prints every rack PDU that a building feed supplies directly.
DIRECT_QUERY = """
from dcim.models import PowerFeed, PowerPort
for feed in PowerFeed.objects.order_by("name"):
    for port in feed.connected_endpoints:
        if port.device.rack_id:
            print(f"DIRECT {port.device}")
"""


def manage(*args: str) -> str:
    """Run a manage.py command inside the NetBox container and return its output."""
    done = subprocess.run(
        ["docker", "exec", CONTAINER, *MANAGE, *args], check=False, capture_output=True, text=True
    )
    if done.returncode:
        last_line = (done.stderr.strip() or "no error text").splitlines()[-1]
        sys.exit(f"[FAIL] manage.py {args[0]} failed in {CONTAINER}: {last_line}")
    return done.stdout


def simulate(devices: list[str]) -> dict:
    """Run one simulation. NetBox prints its config banner before the JSON."""
    output = manage("simulate_impact", *devices)
    return json.loads(output[output.index("{\n") :])


def check(devices: list[str], counts: dict[str, int], loads: dict, result: dict) -> list[str]:
    """Return one line per difference between the expected and the real result."""
    problems = [
        f"{key}: expected {expected}, got {len(result[key])}"
        for key, expected in counts.items()
        if len(result[key]) != expected
    ]
    for name, expected in loads.items():
        real = result["loads_kw"].get(name)
        if real is None or any(
            abs(a - b) > TOLERANCE_KW for a, b in zip(real, expected, strict=True)
        ):
            shown = "no change" if real is None else f"{real[0]:.2f} -> {real[1]:.2f} kW"
            problems.append(f"{name}: expected {expected[0]} -> {expected[1]} kW, got {shown}")
    if result["seconds"] > MAX_SECONDS:
        problems.append(f"took {result['seconds']} s, the limit is {MAX_SECONDS} s")
    return problems


def main() -> None:
    """Run all scenarios; exit 1 when any of them differs."""
    failures = 0
    queries = set()
    for devices, counts, loads in SCENARIOS:
        result = simulate(devices)
        queries.add(result["queries"])
        problems = check(devices, counts, loads, result)
        failures += bool(problems)
        title = f"{' + '.join(devices)} ({result['queries']} queries, {result['seconds']} s)"
        print(f"[{'FAIL' if problems else 'OK'}] {title}")
        for problem in problems:
            print(f"       {problem}")

    if len(queries) > 1:
        failures += 1
        print(f"[FAIL] The number of queries depends on the simulation: {sorted(queries)}")

    if failures:
        lines = manage("shell", "-c", DIRECT_QUERY).splitlines()
        direct = {line.removeprefix("DIRECT ") for line in lines if line.startswith("DIRECT ")}
        for name in sorted(direct - DIRECT_PDUS):
            print(f"       {name} is fed directly by a building panel, the design says busway")
        for name in sorted(DIRECT_PDUS - direct):
            print(f"       {name} is not fed directly by a building panel, the design says it is")
        sys.exit(1)


if __name__ == "__main__":
    main()
