#!/usr/bin/env python3
"""Check the Simulate Impact plugin against the live NetBox (read-only).

The expected results come from the design: the inventory file, the device types
and docs/design.md section 4: racks A01 and A02 are fed directly from the
building panels, all other racks through a UPS and a busway. A difference
therefore means that NetBox is not cabled like the design, or that the
calculation is wrong. The links that should fall are worked out here from
data/Inventory/data_cables.csv and the panel device types, without NetBox.

The script never changes either of them; it prints the
difference and the PDUs that are fed in another way than the design says.

Usage (from the repo root), normally through scripts/verify.sh:
    python3 scripts/verify_simulate_impact.py
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

CONTAINER = os.environ.get("NETBOX_CONTAINER", "netbox-docker-netbox-1")
REPO_ROOT = Path(__file__).resolve().parent.parent
CABLES_FILE = REPO_ROOT / "data" / "Inventory" / "data_cables.csv"
DEVICE_TYPES = REPO_ROOT / "data" / "device-types" / "device-types"
# The fiber panels (ODF and HDF) and the copper patch panel.
PANEL_TYPES = ("fibernet/*.yml", "rit/rit-modular-keystone-*.yml")
MANAGE = ["/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py"]

# The simulation has to be ready within this time, page rendering not included.
MAX_SECONDS = 2.0
# The number of queries is fixed by design, whatever fails and however big the
# site is. It is lower when nothing falls, as empty lookups are skipped.
MAX_QUERIES = 18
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

# Devices whose failure is checked against the cable file: an access switch, both
# core switches, a central HDF, a rack ODF, two switches at once, a server without
# a link, a switch that is the only link of a server, a server with two links, and
# the copper panel between them.
NETWORK_SCENARIOS = [
    ["dc1-p1-a3-acc-sw01"],
    ["dc1-p1-a4-core-sw01"],
    ["dc1-p2-a8-core-sw01"],
    ["dc1-z01-hdf01"],
    ["dc1-p1-a4-odf01"],
    ["dc1-p1-a3-acc-sw01", "dc1-p2-a7-acc-sw01"],
    ["dc1-p1-a2-dell-srv01"],
    ["dc1-p2-a8-acc-sw01"],
    ["dc1-p2-a7-dell-srv02"],
    ["dc1-p2-a8-pp03-from-a7"],
]

# A port in the cable file: device, port type and port name.
Port = tuple[str, str, str]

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


def check(counts: dict[str, int], loads: dict, result: dict) -> list[str]:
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


def read_panel_ports() -> tuple[dict[str, tuple[str, int]], dict[str, int]]:
    """Return front port -> (rear port, position), and rear port -> positions.

    The panel types agree on every port name, so one table serves all of them.
    Read with a pattern, so that this script needs nothing but Python.
    """
    fronts: dict[str, tuple[str, int]] = {}
    positions: dict[str, int] = {}
    paths = [path for pattern in PANEL_TYPES for path in DEVICE_TYPES.glob(pattern)]
    for path in sorted(paths):
        front_text, rear_text = path.read_text(encoding="utf-8").split("\nrear-ports:")
        for entry in re.split(r"\n\s*- name: ", front_text)[1:]:
            rear = re.search(r"rear_port: (.+)\n\s+rear_port_position: (\d+)", entry)
            fronts[entry.splitlines()[0]] = (rear[1], int(rear[2]))
        for entry in re.split(r"\n\s*- name: ", rear_text)[1:]:
            positions[entry.splitlines()[0]] = int(re.search(r"positions: (\d+)", entry)[1])
    return fronts, positions


def expected_links() -> list[tuple[Port, Port, set[str]]]:
    """Follow the cables in the file from every interface to the other end.

    Returns both ends and all devices on the way, once per link. Paths that do
    not end at an interface are left out.
    """
    fronts, positions = read_panel_ports()
    rears = {target: name for name, target in fronts.items()}
    peers: dict[Port, Port] = {}
    with CABLES_FILE.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            a, b = ((row[f"{s}_device"], row[f"{s}_type"], row[f"{s}_port"]) for s in "ab")
            peers[a], peers[b] = b, a

    links = {}
    for start in peers:
        if start[1] != "interface":
            continue
        port, devices, stack = peers[start], {start[0]}, []
        while port:
            device, kind, name = port
            devices.add(device)
            if kind == "interface":
                links[frozenset((start, port))] = (start, port, devices)
                break
            if kind == "frontport":
                rear, position = fronts[name]
                # The fiber keeps its position inside a trunk with several fibers.
                if positions[rear] > 1:
                    stack.append(position)
                port = peers.get((device, "rearport", rear))
            else:
                position = stack.pop() if positions[name] > 1 else 1
                port = peers.get((device, "frontport", rears[name, position]))
    return list(links.values())


def check_links(links: list[tuple[Port, Port, set[str]]], out: set[str], result: dict) -> list[str]:
    """Return one line per difference between the cable file and the result."""

    def count(rows: list[tuple[Port, Port, set[str]]]) -> Counter[str]:
        """Return device -> number of links."""
        return Counter(device for a, b, _ in rows for device in {a[0], b[0]})

    down = [link for link in links if link[2] & out]
    before, after = count(links), count([link for link in links if not link[2] & out])
    changed = {device for device in count(down) if device not in out}
    pairs = {frozenset((f"{a[0]} {a[2]}", f"{b[0]} {b[2]}")) for a, b, _ in down}
    checks = {
        "links_down": (pairs, {frozenset(pair) for pair in result["links_down"]}),
        "isolated": ({d for d in changed if not after[d]}, set(result["isolated"])),
        "reduced": (
            {d: [before[d], after[d]] for d in changed if after[d]},
            result["reduced"],
        ),
    }
    problems = [
        f"{key}: expected {expected}, got {real}"
        for key, (expected, real) in checks.items()
        if expected != real
    ]
    if len(result["links_down"]) != len(down):
        problems.append(f"links_down: expected {len(down)} rows, got {len(result['links_down'])}")
    return problems


def main() -> None:
    """Run all scenarios; exit 1 when any of them differs."""
    failures = 0
    queries = set()
    links = expected_links()
    print(f"Data links in the cable file, end to end: {len(links)}")
    if not links:
        sys.exit("[FAIL] No link found in the cable file, nothing to compare with.")
    network: list[tuple[list[str], dict, dict]] = [(names, {}, {}) for names in NETWORK_SCENARIOS]
    for devices, counts, loads in SCENARIOS + network:
        result = simulate(devices)
        queries.add(result["queries"])
        problems = check(counts, loads, result)
        # What lost power is checked above, and is the input for the links.
        no_power = (*result["path_unpowered"], *result["down"], *result["children_down"])
        problems += check_links(links, {*devices, *no_power}, result)
        failures += bool(problems)
        title = (
            f"{' + '.join(devices)}: {len(result['links_down'])} links down "
            f"({result['queries']} queries, {result['seconds']} s)"
        )
        print(f"[{'FAIL' if problems else 'OK'}] {title}")
        for problem in problems:
            print(f"       {problem}")

    if max(queries) > MAX_QUERIES:
        failures += 1
        print(f"[FAIL] {max(queries)} queries for one simulation, the limit is {MAX_QUERIES}")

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
