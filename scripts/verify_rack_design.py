#!/usr/bin/env python3
"""Check the rack editor plugin and its example design (read-only).

Checks that:
- netbox-rack-design is installed in the pinned version;
- the example design exists once, is a draft, and plans only the expected move;
- the server in it is still where it was before the design;
- the power that the plugin projects for both racks equals a separate sum of the
  power ports in NetBox, and the capacity is the one described in docs/design.md.

Usage (from the repo root), normally through scripts/verify.sh:
    python3 scripts/verify_rack_design.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

CONTAINER = os.environ.get("NETBOX_CONTAINER", "netbox-docker-netbox-1")
MANAGE = ["/opt/netbox/venv/bin/python", "/opt/netbox/netbox/manage.py"]

VERSION = "1.2.2"
DESIGN = "DEMO-A02-to-B01"
SERVER = "dc1-p1-a2-dell-srv02"
SOURCE, TARGET = "A02", "B01"
# Where the server really is, and where the design puts it.
LIVE_PLACE = [SOURCE, 1.0, "front", "active"]
PLANNED_MOVE = ["move", SERVER, TARGET, 8.0, "front"]

# A02: its two Power Feeds together (400 V, 32 A, three-phase, 40% each).
# B01: no feed of its own, so power_capacity_default_w from plugins.py.
CAPACITY_W = {SOURCE: 17736, TARGET: 22000}
WARN_PERCENT = 80
# They pass the power on, so counting them would count the load twice.
DISTRIBUTION_ROLES = {"pdu", "power", "ups", "busway"}
TOLERANCE_W = 1

# Reads everything in one go. "devices" is the raw data for our own sum.
QUERY = f"""
import json
from importlib.metadata import version
from dcim.models import Device, Rack
from netbox_rack_design.models import Design
from netbox_rack_design.projection import project_rack

racks = list(Rack.objects.filter(name__in={[SOURCE, TARGET]!r}, site__name="Tel Aviv"))
server = Device.objects.get(name={SERVER!r})
designs = Design.objects.filter(title={DESIGN!r})
print("RESULT " + json.dumps({{
    "version": version("netbox-rack-design"),
    "server": [server.rack.name, float(server.position or 0), server.face, server.status],
    "designs": [{{
        "status": design.status,
        "moves": [
            [
                move.kind,
                str(move.device),
                str(move.target_rack),
                float(move.target_position or 0),
                move.target_face,
            ]
            for move in design.placements.all()
        ],
        "power": {{rack.name: project_rack(design, rack).power for rack in racks}},
    }} for design in designs],
    "devices": [{{
        "name": device.name,
        "rack": device.rack.name,
        "role": device.role.slug,
        "blade": hasattr(device, "parent_bay"),
        "ports": [[p.allocated_draw, p.maximum_draw] for p in device.powerports.all()],
    }} for device in Device.objects.filter(rack__in=racks)],
}}, default=str))
"""


def read_netbox() -> dict:
    """Run the query inside the NetBox container and return its result."""
    done = subprocess.run(
        ["docker", "exec", CONTAINER, *MANAGE, "shell", "-c", QUERY],
        check=False,
        capture_output=True,
        text=True,
    )
    for line in done.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line.removeprefix("RESULT "))
    last_line = (done.stderr.strip() or "no error text").splitlines()[-1]
    sys.exit(f"[FAIL] Cannot read the rack design from {CONTAINER}: {last_line}")


def expected_load(devices: list[dict], rack: str) -> int:
    """Return the watts of a rack after the move, from the raw power ports.

    Blades have no ports of their own; they draw through their chassis.
    """
    total = 0
    for device in devices:
        place = TARGET if device["name"] == SERVER else device["rack"]
        if place == rack and device["role"] not in DISTRIBUTION_ROLES and not device["blade"]:
            total += sum(allocated or maximum or 0 for allocated, maximum in device["ports"])
    return total


def main() -> None:
    """Run all checks; exit 1 when any of them differs."""
    data = read_netbox()
    designs = data["designs"]
    checks: list[tuple[str, object, object]] = [
        ("plugin version", VERSION, data["version"]),
        (f"{SERVER} in the live data", LIVE_PLACE, data["server"]),
        (f"designs named {DESIGN}", 1, len(designs)),
    ]
    if designs:
        design = designs[0]
        checks += [
            ("design status", "draft", design["status"]),
            ("planned moves", [PLANNED_MOVE], design["moves"]),
        ]
        for rack, capacity in CAPACITY_W.items():
            power = design["power"][rack]
            load = expected_load(data["devices"], rack)
            real = power["draw_w"]
            shown = load if abs(real - load) <= TOLERANCE_W else real
            checks += [
                (f"{rack} projected load in W", load, shown),
                (f"{rack} capacity in W", capacity, round(power["capacity_w"])),
                (f"{rack} warning level in %", WARN_PERCENT, power["warn_pct"]),
            ]

    failures = 0
    for name, expected, real in checks:
        good = expected == real
        failures += not good
        detail = f"{real}" if good else f"expected {expected}, got {real}"
        print(f"[{'OK' if good else 'FAIL'}] {name}: {detail}")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
