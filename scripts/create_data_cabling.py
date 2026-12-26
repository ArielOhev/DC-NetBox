#!/usr/bin/env python3
"""Create rack Z01 with its two HDF panels, and all data cables.

Reads data/Inventory/Z01.yml and data/Inventory/data_cables.csv. A cable is
identified by its two ends, in either direction. Existing objects are only
updated when they differ, and nothing is ever deleted: a data cable that is in
NetBox but not in the file is only reported.

Every port in the file is looked up and checked before the first write, also
with --dry-run, so a wrong row changes nothing.

Usage (from the repo root, with the venv active):
    python scripts/create_data_cabling.py --dry-run   # show what would change
    python scripts/create_data_cabling.py
    python scripts/create_data_cabling.py --export    # rewrite the CSV from NetBox
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

import pynetbox
import yaml
from dotenv import load_dotenv
from pynetbox.core.response import Record

REPO_ROOT = Path(__file__).resolve().parent.parent
Z01_FILE = REPO_ROOT / "data" / "Inventory" / "Z01.yml"
CABLES_FILE = REPO_ROOT / "data" / "Inventory" / "data_cables.csv"

COLUMNS = [
    "a_device", "a_type", "a_port",
    "b_device", "b_type", "b_port",
    "cable_type", "color", "status",
]  # fmt: skip

# Port type in the CSV -> pynetbox endpoint. Power cables are not listed, so
# they are skipped everywhere in this script.
ENDPOINTS = {
    "interface": "interfaces",
    "frontport": "front_ports",
    "rearport": "rear_ports",
}

# The same for the port templates of a device type.
TEMPLATES = {
    "interface": "interface_templates",
    "frontport": "front_port_templates",
    "rearport": "rear_port_templates",
}


class Port(NamedTuple):
    """One end of a cable."""

    device: str
    type: str
    name: str

    def __str__(self) -> str:
        """Return the short form used in messages."""
        return f"{self.device} {self.name}"


class Cable(NamedTuple):
    """One data cable, as in one row of the CSV."""

    a: Port
    b: Port
    type: str
    color: str
    status: str

    @property
    def ends(self) -> frozenset[Port]:
        """Return the identity of the cable, without a direction."""
        return frozenset((self.a, self.b))


class Counters:
    """Tallies how many objects were created, updated or left unchanged."""

    def __init__(self) -> None:
        """Start every counter at zero."""
        self.created = 0
        self.updated = 0
        self.unchanged = 0

    def report(self, label: str) -> None:
        """Print the label and its created/updated/unchanged summary."""
        print(
            f"{label}: {self.created} created, {self.updated} updated, {self.unchanged} unchanged."
        )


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
    if not url:
        fail("NETBOX_URL is empty in .env")
    if not token or "replace_with" in token:
        fail("NETBOX_TOKEN in .env is still the placeholder.")

    nb = pynetbox.api(url, token=token)
    nb.http_session.verify = os.getenv("NETBOX_SSL_VERIFY", "true").lower() == "true"
    return nb


def current_value(record: Record, key: str) -> Any:
    """Return a field as the plain value we compare against."""
    value = getattr(record, key)
    if isinstance(value, Record):
        return value.id if hasattr(value, "id") else value.value
    return value


def ensure(
    endpoint: Any,
    lookup: dict[str, Any],
    fields: dict[str, Any],
    counters: Counters,
    dry_run: bool,
) -> Record | None:
    """Get, create or update one object. Returns None if a dry run would create it."""
    record = endpoint.get(**lookup)
    if record is None:
        counters.created += 1
        print(f"  create {fields['name']}")
        return None if dry_run else endpoint.create(**fields)
    changed = {k: v for k, v in fields.items() if current_value(record, k) != v}
    if changed:
        counters.updated += 1
        print(f"  update {fields['name']}: {', '.join(changed)}")
        if not dry_run:
            record.update(changed)
    else:
        counters.unchanged += 1
    return record


def find(endpoint: Any, kind: str, **lookup: str) -> Record:
    """Get an object that has to exist already, or fail."""
    record = endpoint.get(**lookup)
    if record is None:
        fail(f"{kind} {next(iter(lookup.values()))!r} not found in NetBox")
    return record


class Z01(NamedTuple):
    """The content of Z01.yml, with the objects that it refers to."""

    spec: dict[str, Any]
    parent: Record
    rack_type: Record
    # Device name -> its type and its role.
    device_types: dict[str, Record]
    roles: dict[str, Record]


def read_z01(nb: pynetbox.api) -> Z01:
    """Read Z01.yml and find everything that has to be in NetBox already."""
    spec = yaml.safe_load(Z01_FILE.read_text(encoding="utf-8"))
    devices = spec["devices"]
    return Z01(
        spec,
        find(nb.dcim.locations, "Location", slug=spec["location"]["parent"]),
        find(nb.dcim.rack_types, "RackType", slug=spec["rack"]["rack_type"]),
        {
            device["name"]: find(nb.dcim.device_types, "DeviceType", slug=device["device_type"])
            for device in devices
        },
        {
            device["name"]: find(nb.dcim.device_roles, "DeviceRole", slug=device["role"])
            for device in devices
        },
    )


def ensure_z01(nb: pynetbox.api, z01: Z01, dry_run: bool) -> None:
    """Create or reconcile the location, the rack and its devices."""
    spec, parent, rack_type = z01.spec, z01.parent, z01.rack_type
    counters = Counters()

    location_spec = spec["location"]
    site_id = parent.site.id
    location = ensure(
        nb.dcim.locations,
        {"slug": location_spec["slug"], "site_id": site_id},
        {**location_spec, "parent": parent.id, "site": site_id},
        counters,
        dry_run,
    )

    rack_spec = spec["rack"]
    rack = ensure(
        nb.dcim.racks,
        {"name": rack_spec["name"], "site_id": site_id},
        {
            **rack_spec,
            "rack_type": rack_type.id,
            "site": site_id,
            "location": location.id if location else None,
        },
        counters,
        dry_run,
    )

    for device_spec in spec["devices"]:
        device_type = z01.device_types[device_spec["name"]]
        role = z01.roles[device_spec["name"]]
        ensure(
            nb.dcim.devices,
            {"name": device_spec["name"], "site_id": site_id},
            {
                **device_spec,
                "device_type": device_type.id,
                "role": role.id,
                "site": site_id,
                "location": location.id if location else None,
                "rack": rack.id if rack else None,
            },
            counters,
            dry_run,
        )
    counters.report("Z01")


def read_cables() -> list[Cable]:
    """Read the CSV and check that no port is used twice."""
    with CABLES_FILE.open(encoding="utf-8", newline="") as file:
        cables = [
            Cable(
                Port(row["a_device"], row["a_type"], row["a_port"]),
                Port(row["b_device"], row["b_type"], row["b_port"]),
                row["cable_type"],
                row["color"],
                row["status"],
            )
            for row in csv.DictReader(file)
        ]
    seen: set[Port] = set()
    for port in (port for cable in cables for port in (cable.a, cable.b)):
        if port.type not in ENDPOINTS:
            fail(f"{port}: unknown port type {port.type!r}")
        if port in seen:
            fail(f"{port} appears twice in {CABLES_FILE.name}")
        seen.add(port)
    return cables


def netbox_cables(nb: pynetbox.api) -> list[tuple[Cable, Record]]:
    """Return every data cable in NetBox with exactly one port on each end."""
    found = []
    for record in nb.dcim.cables.all():
        ends = [*record.a_terminations, *record.b_terminations]
        types = [end["object_type"].removeprefix("dcim.") for end in map(as_dict, ends)]
        if not all(kind in ENDPOINTS for kind in types):
            continue
        if len(record.a_terminations) != 1 or len(record.b_terminations) != 1:
            print(f"  skipped cable #{record.id}: more than one port on an end")
            continue
        a, b = (
            Port(end["object"]["device"]["name"], kind, end["object"]["name"])
            for end, kind in zip(map(as_dict, ends), types, strict=True)
        )
        status = record.status.value if record.status else ""
        found.append((Cable(a, b, record.type or "", record.color or "", status), record))
    return found


def as_dict(termination: Any) -> dict[str, Any]:
    """Return a cable termination as a plain dict, whatever pynetbox made of it."""
    return termination if isinstance(termination, dict) else dict(termination)


def natural(text: str) -> list[Any]:
    """Sort key that puts MTP2 before MTP10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def export(nb: pynetbox.api) -> None:
    """Write all data cables of NetBox to the CSV."""
    cables = sorted(
        (cable for cable, _ in netbox_cables(nb)),
        key=lambda c: (c.a.device, c.a.type, natural(c.a.name)),
    )
    with CABLES_FILE.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows([*c.a, *c.b, c.type, c.color, c.status] for c in cables)
    print(f"Wrote {len(cables)} cables to {CABLES_FILE.relative_to(REPO_ROOT)}")


def port_id(nb: pynetbox.api, port: Port) -> int:
    """Return the id of a port, or fail."""
    record = getattr(nb.dcim, ENDPOINTS[port.type]).get(device=port.device, name=port.name)
    if record is None:
        fail(f"{port} ({port.type}) not found in NetBox")
    return record.id


class CablePlan(NamedTuple):
    """The cables of the file and of NetBox, after all checks have passed."""

    wanted: list[Cable]
    # The ends of a cable -> the cable as it is in NetBox now.
    existing: dict[frozenset[Port], tuple[Cable, Record]]


def plan_cables(nb: pynetbox.api, z01: Z01) -> CablePlan:
    """Check that every new cable can be created, and list all problems at once.

    A port has to exist and be free. The ports of a Z01 device that is not in
    NetBox yet are checked against the port templates of its device type.
    """
    wanted = read_cables()
    existing = {cable.ends: (cable, record) for cable, record in netbox_cables(nb)}
    ports = [port for cable in wanted if cable.ends not in existing for port in (cable.a, cable.b)]

    names = sorted({port.device for port in ports})
    in_netbox = {device.name for device in nb.dcim.devices.filter(name=names)} if names else set()
    # Port name -> True when it is free, for each device and port type in use.
    found: dict[tuple[str, str], dict[str, bool]] = {}
    to_be_created = 0
    problems = []
    for port in ports:
        key = (port.device, port.type)
        if key not in found:
            if port.device in in_netbox:
                records = getattr(nb.dcim, ENDPOINTS[port.type]).filter(device=port.device)
                found[key] = {r.name: r.cable is None and not r.mark_connected for r in records}
            elif port.device in z01.device_types:
                templates = getattr(nb.dcim, TEMPLATES[port.type])
                type_id = z01.device_types[port.device].id
                found[key] = {t.name: True for t in templates.filter(device_type_id=type_id)}
            else:
                found[key] = {}
        free = found[key].get(port.name)
        if free is None:
            problems.append(f"{port} ({port.type}) not found in NetBox")
        elif not free:
            problems.append(f"{port} ({port.type}) is already in use in NetBox")
        elif port.device not in in_netbox:
            to_be_created += 1
    if problems:
        fail("nothing was changed:\n       " + "\n       ".join(problems))
    if to_be_created:
        print(f"  {to_be_created} ports of the new Z01 devices will be created with them")
    return CablePlan(wanted, existing)


def ensure_cables(nb: pynetbox.api, plan: CablePlan, dry_run: bool) -> None:
    """Create or reconcile the cables of the CSV."""
    wanted, existing = plan.wanted, dict(plan.existing)
    counters = Counters()

    for cable in wanted:
        fields = {"type": cable.type, "color": cable.color, "status": cable.status}
        if cable.ends not in existing:
            counters.created += 1
            print(f"  create cable {cable.a} <-> {cable.b}")
            if not dry_run:
                nb.dcim.cables.create(
                    a_terminations=[
                        {"object_type": f"dcim.{cable.a.type}", "object_id": port_id(nb, cable.a)}
                    ],
                    b_terminations=[
                        {"object_type": f"dcim.{cable.b.type}", "object_id": port_id(nb, cable.b)}
                    ],
                    **fields,
                )
            continue
        current, record = existing.pop(cable.ends)
        if (current.type, current.color, current.status) == tuple(fields.values()):
            counters.unchanged += 1
            continue
        counters.updated += 1
        print(f"  update cable {cable.a} <-> {cable.b}")
        if not dry_run:
            record.update(fields)

    counters.report("Data cables")
    for cable, _ in existing.values():
        print(f"  [WARN] in NetBox but not in the file: {cable.a} <-> {cable.b}")


def main() -> None:
    """Parse the arguments and run."""
    parser = argparse.ArgumentParser(description="Create rack Z01 and all data cables.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show changes, write nothing")
    mode.add_argument("--export", action="store_true", help="rewrite the CSV from NetBox")
    args = parser.parse_args()

    nb = connect()
    try:
        if args.export:
            export(nb)
            return
        if args.dry_run:
            print("Dry run: nothing is written to NetBox.")
        z01 = read_z01(nb)
        plan = plan_cables(nb, z01)
        ensure_z01(nb, z01, args.dry_run)
        ensure_cables(nb, plan, args.dry_run)
    except pynetbox.RequestError as exc:
        fail(f"NetBox API error: {exc}")


if __name__ == "__main__":
    main()
