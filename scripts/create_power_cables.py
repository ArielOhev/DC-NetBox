#!/usr/bin/env python3
"""Stage 4: cable the real Cable links in the power chain, per
docs/design.md section 4 (building feed -> UPS -> Busway -> Rack PDU).

Creates, idempotently:

- 2 cables, building feed <-> its side's UPS's "Input" power-port
  (Power-To-UPS-A <-> UPS-A, Power-To-UPS-B <-> UPS-B).
- 2 cables, UPS's "Output" power-outlet <-> its side's Busway's "Input"
  power-port (UPS-A <-> Busway-A, UPS-B <-> Busway-B).
- 4 cables, one per PDU of the racks in DIRECT_FEED_RACKS (A01 and A02):
  the rack's own building feed ("<rack>-L" on Power-A, "<rack>-R" on
  Power-B) <-> the PDU's power port. These PDUs do not use the busway.
- 28 cables, one per side for each of the other 14 racks: that rack's
  tap-off PowerOutlet on the feeding Busway (Busway-A's "<rack>-L", Busway-B's "<rack>-R",
  created by scripts/create_power_infrastructure.py) <-> the matching
  "<rack>-<left/right>-PDU"'s power port (looked up by querying the
  PDU's own power-ports, not hardcoded, since AP8886's single port isn't
  named "Input"/"Output").

A cable that is already there is left alone. A PDU or UPS that is cabled to
something else is reported, not moved.

PDU -> server cabling is scripts/create_server_power_cables.py.

Usage (from the repo root, with the venv active):
    python scripts/create_power_cables.py --dry-run
    python scripts/create_power_cables.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pynetbox
from create_power_infrastructure import (
    BUILDING_PANELS,
    DIRECT_FEED_RACKS,
    RACK_NAMES,
    SIDE_LETTERS,
    SIDE_PDUS,
)
from dotenv import load_dotenv
from pynetbox.core.response import Record

REPO_ROOT = Path(__file__).resolve().parent.parent


class Counters:
    """Tallies how many cables were created vs. already in place."""

    def __init__(self) -> None:
        """Start both counters at zero."""
        self.created = 0
        self.unchanged = 0

    def report(self, label: str) -> None:
        """Print the label and its created/unchanged summary."""
        print(f"{label}: {self.created} created, {self.unchanged} unchanged.")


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


def power_outlet(nb: pynetbox.api, device: Record, name: str) -> Record:
    """Get a Device's PowerOutlet by name, or fail."""
    outlet = nb.dcim.power_outlets.get(device_id=device.id, name=name)
    if outlet is None:
        fail(f"{device.name} has no power-outlet named {name!r}")
    return outlet


def power_port(nb: pynetbox.api, device: Record, name: str | None = None) -> Record:
    """Get a Device's PowerPort by name, or its one PowerPort if name is
    omitted - for device types like AP8886 whose port isn't named a fixed
    string. Fails if there isn't exactly one match."""
    if name is not None:
        port = nb.dcim.power_ports.get(device_id=device.id, name=name)
        if port is None:
            fail(f"{device.name} has no power-port named {name!r}")
        return port

    ports = list(nb.dcim.power_ports.filter(device_id=device.id))
    if len(ports) != 1:
        fail(f"{device.name} has {len(ports)} power-ports, expected exactly 1")
    return ports[0]


def power_feed(nb: pynetbox.api, panel_name: str, name: str) -> Record:
    """Get a building panel's PowerFeed by name, or fail."""
    panel = nb.dcim.power_panels.get(name=panel_name)
    feed = panel and nb.dcim.power_feeds.get(power_panel_id=panel.id, name=name)
    if feed is None:
        fail(f"feed {panel_name}/{name} not found - run create_power_infrastructure.py first")
    return feed


def endpoint_label(side: Record) -> str:
    """Describe a termination endpoint for logging: a Device-owned
    component is "<device>/<name>", a PowerFeed is "<panel>/<name>"."""
    parent = getattr(side, "device", None) or side.power_panel
    return f"{parent.name}/{side.name}"


def ensure_cable(
    nb: pynetbox.api,
    a_side: Record,
    a_type: str,
    b_side: Record,
    b_type: str,
    counters: Counters,
    dry_run: bool,
) -> None:
    """Get or create the Cable between `a_side` and `b_side`, identified by
    whether `a_side` already has a Cable attached."""
    if a_side.cable is not None:
        counters.unchanged += 1
        return
    if b_side.cable is not None:
        fail(
            f"{endpoint_label(b_side)} should be cabled to {endpoint_label(a_side)}, but it "
            f"already has cable #{b_side.cable.id}. Delete that cable and run this again"
        )
    if not dry_run:
        nb.dcim.cables.create(
            a_terminations=[{"object_type": a_type, "object_id": a_side.id}],
            b_terminations=[{"object_type": b_type, "object_id": b_side.id}],
            status="connected",
        )
    counters.created += 1
    print(f"  created cable {endpoint_label(a_side)} <-> {endpoint_label(b_side)}")


def main() -> None:
    """Cable feed<->UPS<->Busway and feed or tap-off<->PDU, idempotently."""
    parser = argparse.ArgumentParser(description="Cable the building feeds down to the rack PDUs.")
    parser.add_argument("--dry-run", action="store_true", help="show changes, write nothing")
    args = parser.parse_args()

    nb = connect()
    counters = Counters()
    if args.dry_run:
        print("Dry run: nothing is written to NetBox.")

    try:
        busways: dict[str, Record] = {}
        for side in ("A", "B"):
            ups = nb.dcim.devices.get(name=f"UPS-{side}")
            busway = nb.dcim.devices.get(name=f"Busway-{side}")
            if ups is None or busway is None:
                fail(
                    f"UPS-{side} or Busway-{side} not found - "
                    "run create_power_infrastructure.py first"
                )
            busways[side] = busway
            ensure_cable(
                nb,
                power_feed(nb, BUILDING_PANELS[side], f"Power-To-UPS-{side}"),
                "dcim.powerfeed",
                power_port(nb, ups, "Input"),
                "dcim.powerport",
                counters,
                args.dry_run,
            )
            ensure_cable(
                nb,
                power_outlet(nb, ups, "Output"),
                "dcim.poweroutlet",
                power_port(nb, busway, "Input"),
                "dcim.powerport",
                counters,
                args.dry_run,
            )

        # A feeds every rack's left PDU (outlet suffix "L"), B feeds right ("R")
        for rack_name in RACK_NAMES:
            for side, letter in SIDE_LETTERS.items():
                pdu_side = SIDE_PDUS[side]
                busway = busways[side]
                feed_name = f"{rack_name}-{letter}"
                outlet = nb.dcim.power_outlets.get(device_id=busway.id, name=feed_name)
                pdu = nb.dcim.devices.get(name=f"{rack_name}-{pdu_side}-PDU")
                if outlet is None or pdu is None:
                    fail(
                        f"{busway.name}/{feed_name} or {rack_name}-{pdu_side}-PDU "
                        "not found - run create_power_infrastructure.py first"
                    )
                if rack_name in DIRECT_FEED_RACKS:
                    source = power_feed(nb, BUILDING_PANELS[side], feed_name)
                    source_type = "dcim.powerfeed"
                else:
                    source, source_type = outlet, "dcim.poweroutlet"
                ensure_cable(
                    nb,
                    source,
                    source_type,
                    power_port(nb, pdu),
                    "dcim.powerport",
                    counters,
                    args.dry_run,
                )
    except pynetbox.RequestError as exc:
        fail(f"NetBox API error: {exc}")

    counters.report("Cable")


if __name__ == "__main__":
    main()
