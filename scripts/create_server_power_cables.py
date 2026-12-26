#!/usr/bin/env python3
"""Stage 4: cable every server/switch/chassis Device to its rack PDUs,
per data/Inventory/DC1_ROW_A_B_Inventory_Plan-v1.xlsx's "Left PDU Outlet"
and "Right PDU Outlet" columns (rows with "-" in both are skipped - those
are Devices with no power cords to model, e.g. Patch Panels and ODFs).

For each row with a real outlet value, cables the Device's power port(s)
to the named outlet on its rack's left/right PDU:

- A dual-corded Device (power ports PSU1 + PSU2, or the PowerEdge R640's
  own Power 1 + Power 2) gets 2 cables: PSU1/Power 1 <-> Left PDU Outlet,
  PSU2/Power 2 <-> Right PDU Outlet.
- A single-corded Device (just one power port, e.g. the AP5719 KVM
  Console's "PSU") gets 1 cable, to the Left PDU Outlet only - there's no
  second cord for the Right Outlet column's (identical) value.

PDU outlets are looked up by the exact name in the sheet (e.g.
"7") on "<rack>-left-PDU"/"<rack>-right-PDU".

An existing cable is left alone, also when the sheet names another outlet.
To move the cables of a PDU to the outlets in the sheet, name it with --move.
The outlets of a three-phase PDU belong to a phase (feed leg), so this is how
a change in the balance between the phases gets into NetBox.

All changes are worked out and checked before the first one is written, so a
sheet that cannot be applied leaves NetBox as it was. Cables that swap outlets
with each other are refused: move one of them to a free outlet first.

To undo a move, run it again with the previous version of the sheet:
--inventory takes the path of another copy of it. Only the racks of the PDUs
named with --move are then handled, so an old sheet cannot touch another rack.

Usage (from the repo root, with the venv active):
    python scripts/create_server_power_cables.py
    python scripts/create_server_power_cables.py --move A01-left-PDU --dry-run
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, NamedTuple

import openpyxl
import pynetbox
from dotenv import load_dotenv
from pynetbox.core.response import Record

REPO_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_XLSX = REPO_ROOT / "data" / "Inventory" / "DC1_ROW_A_B_Inventory_Plan-v1.xlsx"
SHEET_NAME = "All_Devices_Master"
NO_OUTLET_VALUES = {None, "—", "-", "", "TBD"}


class Counters:
    """Tallies how many cables were created, moved or already in place."""

    def __init__(self) -> None:
        """Start every counter at zero."""
        self.created = 0
        self.moved = 0
        self.unchanged = 0

    def report(self, label: str) -> None:
        """Print the label and its created/moved/unchanged summary."""
        print(f"{label}: {self.created} created, {self.moved} moved, {self.unchanged} unchanged.")


def fail(message: str) -> None:
    """Print a one-line failure reason and exit non-zero."""
    print(f"[FAIL] {message}")
    sys.exit(1)


def connect() -> pynetbox.api:
    """Build a pynetbox client from the token and URL in .env."""
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        fail(".env not found. Run: cp .env.example .env   and put your token in it.")
    load_dotenv(env_file)

    url = os.getenv("NETBOX_URL", "").rstrip("/")
    token = os.getenv("NETBOX_TOKEN", "").strip().removeprefix("Bearer ").strip()
    verify = os.getenv("NETBOX_SSL_VERIFY", "true").lower() == "true"

    if not url:
        fail("NETBOX_URL is empty in .env")
    if not token or "replace_with" in token:
        fail("NETBOX_TOKEN in .env is still the placeholder.")

    nb = pynetbox.api(url, token=token)
    nb.http_session.verify = verify
    return nb


def clean_rack_name(name: str) -> str:
    """Strip and upper-case a rack name for comparison (already zero-padded in the sheet)."""
    return str(name).strip().upper()


def read_inventory_rows(path: Path) -> list[dict[str, Any]]:
    """Read every device row from the inventory sheet, keyed by column header."""
    workbook = openpyxl.load_workbook(path, data_only=True)
    if SHEET_NAME not in workbook.sheetnames:
        fail(f"{path}: no {SHEET_NAME!r} sheet (found {workbook.sheetnames})")
    worksheet = workbook[SHEET_NAME]

    header: tuple[Any, ...] | None = None
    rows: list[dict[str, Any]] = []
    for raw_row in worksheet.iter_rows(values_only=True):
        if header is None:
            if raw_row and "Rack Name" in raw_row:
                header = raw_row
            continue
        if not raw_row or raw_row[0] in (None, "TOTAL"):
            continue
        rows.append(dict(zip(header, raw_row)))

    if header is None:
        fail(f"{path}: couldn't find the header row (expected a 'Rack Name' column)")
    return rows


def psu_ports(device: Record, nb: pynetbox.api) -> tuple[Record, Record | None]:
    """Return (left-side port, right-side port or None) for `device`,
    resolving its actual power-port names: PSU1/PSU2 is the usual case,
    the PowerEdge R640's own Power 1/Power 2 is treated the same way, and
    a single-ported Device (e.g. the AP5719 KVM Console's "PSU") only
    gets a left-side port."""
    by_name = {port.name: port for port in nb.dcim.power_ports.filter(device_id=device.id)}

    if "PSU1" in by_name and "PSU2" in by_name:
        return by_name["PSU1"], by_name["PSU2"]
    if "Power 1" in by_name and "Power 2" in by_name:
        return by_name["Power 1"], by_name["Power 2"]
    if len(by_name) == 1:
        return next(iter(by_name.values())), None

    fail(f"{device.name}: can't resolve its power ports from {sorted(by_name)!r}")
    raise AssertionError("unreachable")


def power_outlet(nb: pynetbox.api, pdu: Record, name: str) -> Record:
    """Get a PDU's PowerOutlet by name, or fail."""
    outlet = nb.dcim.power_outlets.get(device_id=pdu.id, name=name)
    if outlet is None:
        fail(f"{pdu.name} has no power-outlet named {name!r}")
    return outlet


class Change(NamedTuple):
    """One cable to create, or to move to another outlet of the same PDU."""

    port: Record
    outlet: Record
    # The outlet that the cable leaves; None for a new cable.
    old_outlet: Record | None

    @property
    def route(self) -> str:
        """Return both ends, as shown in messages."""
        port, outlet = self.port, self.outlet
        return f"{port.device.name}/{port.name} <-> {outlet.device.name}/{outlet.name}"


def plan_cable(port: Record, outlet: Record, move: bool) -> Change | None:
    """Return the change that brings a power port to its outlet in the sheet,
    or None when it stays as it is. A port that already has a Cable is only
    changed with `move`, and only within the same PDU."""
    if port.cable is None:
        return Change(port, outlet, None)
    ends = port.connected_endpoints or []
    if not move or [end.id for end in ends] == [outlet.id]:
        return None
    if [end.device.id for end in ends] != [outlet.device.id]:
        fail(
            f"{Change(port, outlet, None).route}: the port is cabled to another PDU, not moving it"
        )
    return Change(port, outlet, ends[0])


def order_changes(changes: list[Change]) -> list[Change]:
    """Return the changes in an order in which every outlet is free when its
    new cable arrives, or fail. Nothing has been written at this point."""
    targets: dict[int, Change] = {}
    for change in changes:
        other = targets.setdefault(change.outlet.id, change)
        if other is not change:
            fail(f"{change.route}: the sheet also gives this outlet to {other.port.device.name}")

    leaving = {change.old_outlet.id for change in changes if change.old_outlet}
    for change in changes:
        if change.outlet.cable is not None and change.outlet.id not in leaving:
            fail(f"{change.route}: the outlet is in use")

    ordered: list[Change] = []
    waiting = list(changes)
    while waiting:
        occupied = {change.old_outlet.id for change in waiting if change.old_outlet}
        ready = [change for change in waiting if change.outlet.id not in occupied]
        if not ready:
            routes = "; ".join(change.route for change in waiting)
            fail(
                f"these cables swap outlets with each other: {routes}. "
                "Move one of them to a free outlet first"
            )
        ordered += ready
        waiting = [change for change in waiting if change.outlet.id in occupied]
    return ordered


def apply_change(nb: pynetbox.api, change: Change) -> None:
    """Write one change to NetBox."""
    if change.old_outlet is not None:
        move_cable(nb, change.port, change.outlet)
        return
    nb.dcim.cables.create(
        a_terminations=[{"object_type": "dcim.powerport", "object_id": change.port.id}],
        b_terminations=[{"object_type": "dcim.poweroutlet", "object_id": change.outlet.id}],
        status="connected",
    )


def move_cable(nb: pynetbox.api, port: Record, outlet: Record) -> None:
    """Change the outlet end of a port's Cable, so the Cable itself is kept."""
    cable = dict(nb.dcim.cables.get(port.cable.id))
    side = next(
        side
        for side in ("a_terminations", "b_terminations")
        if cable[side][0]["object_type"] == "dcim.poweroutlet"
    )
    nb.dcim.cables.update(
        [
            {
                "id": cable["id"],
                side: [{"object_type": "dcim.poweroutlet", "object_id": outlet.id}],
            }
        ]
    )


def main() -> None:
    """Cable every Device with a real PDU outlet to its rack's PDUs."""
    parser = argparse.ArgumentParser(description="Cable the devices to their rack PDUs.")
    parser.add_argument(
        "--move", action="append", default=[], metavar="PDU", help="move cables on this PDU"
    )
    parser.add_argument(
        "--inventory", type=Path, help="read another copy of the sheet, only for racks in --move"
    )
    parser.add_argument("--dry-run", action="store_true", help="show changes, write nothing")
    args = parser.parse_args()
    if args.inventory and not args.inventory.is_file():
        fail(f"--inventory: no such file: {args.inventory}")
    if args.inventory and not args.move:
        fail("--inventory needs --move, to name the PDUs to change")

    nb = connect()
    if args.dry_run:
        print("Dry run: nothing is written to NetBox.")

    rows = read_inventory_rows(args.inventory or INVENTORY_XLSX)
    racks = {clean_rack_name(row["Rack Name"]) for row in rows}
    pdus = {f"{rack}-{side}-PDU" for rack in racks for side in ("left", "right")}
    if unknown := sorted(set(args.move) - pdus):
        fail(f"--move: no such PDU in the sheet: {', '.join(unknown)} (e.g. A01-left-PDU)")
    if args.inventory:
        chosen = {name.split("-")[0] for name in args.move}
        rows = [row for row in rows if clean_rack_name(row["Rack Name"]) in chosen]

    counters = Counters()
    planned: list[Change | None] = []
    for row in rows:
        left_outlet_name = row.get("Left PDU Outlet")
        right_outlet_name = row.get("Right PDU Outlet")
        if left_outlet_name in NO_OUTLET_VALUES and right_outlet_name in NO_OUTLET_VALUES:
            continue

        device_name = row["Device Name"]
        device = nb.dcim.devices.get(name=device_name)
        if device is None:
            fail(f"Device {device_name!r} not found - run create_devices.py first")

        rack_name = clean_rack_name(row["Rack Name"])
        left_pdu = nb.dcim.devices.get(name=f"{rack_name}-left-PDU")
        right_pdu = nb.dcim.devices.get(name=f"{rack_name}-right-PDU")
        if left_pdu is None or right_pdu is None:
            fail(
                f"{rack_name}-left-PDU or {rack_name}-right-PDU not found - "
                "run create_power_infrastructure.py first"
            )

        left_port, right_port = psu_ports(device, nb)

        if left_outlet_name not in NO_OUTLET_VALUES:
            outlet = power_outlet(nb, left_pdu, left_outlet_name)
            planned.append(plan_cable(left_port, outlet, left_pdu.name in args.move))

        if right_outlet_name not in NO_OUTLET_VALUES and right_port is not None:
            outlet = power_outlet(nb, right_pdu, right_outlet_name)
            planned.append(plan_cable(right_port, outlet, right_pdu.name in args.move))

    counters.unchanged = planned.count(None)
    for change in order_changes([change for change in planned if change]):
        if not args.dry_run:
            apply_change(nb, change)
        if change.old_outlet is None:
            counters.created += 1
            print(f"  created cable {change.route}")
        else:
            counters.moved += 1
            print(f"  moved cable {change.route} (was outlet {change.old_outlet.name})")

    counters.report("Cable")


if __name__ == "__main__":
    main()
