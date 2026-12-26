#!/usr/bin/env python3
"""Show what changed on a live switch without being documented in NetBox.

Logs in to the switch over SSH, reads the same facts from NetBox, and lists every
difference: hostname, serial number, model, ports, descriptions, IPv4 addresses and
cables. Read-only on both sides: only the "show" commands of switch_drift.COMMANDS
go to the switch, and only GET requests go to NetBox. It reports and never fixes.

The report is printed, and saved as Markdown in reports/ (git-ignored).

Exit code: 0 no difference, 1 differences, 2 the comparison could not be made.

Usage (from the repo root, with the venv active):
    python discovery/check_switch_drift.py
    python discovery/check_switch_drift.py --device Switch_Test --host 192.168.1.99
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import traceback
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import switch_drift
from switch_drift import DriftError
from switch_ssh import read_switch, require_lab_address

# Libraries are imported where they are used: a missing one must end with exit code 2
# like any other failure, and not with Python's own 1, which here means "differences".

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS = REPO_ROOT / "reports"
PAGE_SIZE = 200

# Management address of the only live switch in the lab. It is looked up by address,
# because its name is one of the things that may change.
LAB_SWITCH = "192.168.1.99"


def setting(name: str) -> str:
    """Return a value from .env, or stop when it is missing."""
    value = os.getenv(name, "").strip()
    if not value or "replace_with" in value:
        raise DriftError(f"{name} is not set in .env.")
    return value


class NetBox:
    """The few reads that are needed. It can only send GET requests."""

    def __init__(self) -> None:
        import requests

        self._url = setting("NETBOX_URL").rstrip("/")
        self._session = requests.Session()
        token = setting("NETBOX_TOKEN").removeprefix("Bearer ").strip()
        self._session.headers["Authorization"] = f"Bearer {token}"
        self._session.verify = os.getenv("NETBOX_SSL_VERIFY", "false").lower() == "true"

    def _get(self, path: str, params: Mapping[str, object]) -> Any:
        """Return one answer of the API."""
        import requests

        try:
            answer = self._session.get(f"{self._url}/api/{path}/", params=params, timeout=15)
            answer.raise_for_status()
            return answer.json()
        except requests.HTTPError as exc:
            raise DriftError(f"NetBox answered {exc.response.status_code} for {path}.") from exc
        except requests.RequestException as exc:
            raise DriftError(f"NetBox cannot be reached at {self._url}.") from exc

    def cable_status(self, interface_id: int) -> str:
        """Return the status of the first cable on the way that is not installed."""
        path = self._get(f"dcim/interfaces/{interface_id}/trace", {})
        statuses = [str(cable["status"]) for _, cable, _ in path if cable]
        return next((s for s in statuses if s != switch_drift.CONNECTED), switch_drift.CONNECTED)

    def get(self, path: str, **params: object) -> list[dict]:
        """Return all results of one list, over as many pages as it has."""
        results: list[dict] = []
        while True:
            page = self._get(path, {**params, "limit": PAGE_SIZE, "offset": len(results)})
            results += page["results"]
            if not page["next"] or not page["results"]:
                return results


def read_netbox(name: str | None) -> tuple[switch_drift.Device, str]:
    """Return the documented side, and the management address of the switch.

    Without a name, the device that has the address LAB_SWITCH is used.
    """
    netbox = NetBox()
    if name:
        devices, wanted = netbox.get("dcim/devices", name=name), f"named {name!r}"
    else:
        ips = netbox.get("ipam/ip-addresses", address=LAB_SWITCH)
        owners = {
            ip["assigned_object"]["device"]["id"]
            for ip in ips
            if ip["assigned_object_type"] == "dcim.interface"
        }
        devices = netbox.get("dcim/devices", id=sorted(owners)) if owners else []
        wanted = f"with the address {LAB_SWITCH}"
    if len(devices) != 1:
        raise DriftError(f"NetBox has {len(devices)} devices {wanted}, expected one.")
    device = devices[0]

    interfaces = netbox.get("dcim/interfaces", device_id=device["id"])
    ips = netbox.get("ipam/ip-addresses", device_id=device["id"])
    peer_ids = {
        end["device"]["id"]
        for interface in interfaces
        for end in interface["connected_endpoints"] or []
        if end.get("device")
    }
    peers = netbox.get("dcim/devices", id=sorted(peer_ids)) if peer_ids else []
    roles = {peer["id"]: peer["role"]["slug"] for peer in peers}

    # NetBox names the far end of a planned or decommissioning cable like that of any
    # other, and only says that it is not reachable.
    cable_status = {
        interface["id"]: netbox.cable_status(interface["id"])
        for interface in interfaces
        if interface["connected_endpoints"] and not interface["connected_endpoints_reachable"]
    }

    address = device["oob_ip"] or device["primary_ip"]
    return (
        switch_drift.build_netbox(device, interfaces, ips, roles, cable_status),
        address["address"].split("/")[0] if address else "",
    )


def run(args: argparse.Namespace) -> int:
    """Read both sides, report the differences and return the exit code."""
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
    documented, address = read_netbox(args.device)
    host = args.host or address
    if not host:
        raise DriftError(f"{documented.hostname} has no management address in NetBox. Use --host.")
    require_lab_address(host, setting("LAB_RANGE"))
    outputs = read_switch(host, setting("SWITCH_USERNAME"), setting("SWITCH_PASSWORD"))
    live = switch_drift.parse_switch(outputs)

    result = switch_drift.compare(documented, live)
    now = datetime.now().astimezone()
    title = f"{documented.hostname} ({host}) compared with NetBox, {now:%Y-%m-%d %H:%M}"
    print(switch_drift.to_text(title, result))

    REPORTS.mkdir(exist_ok=True)
    safe_name = re.sub(r"[^\w-]", "_", documented.hostname)
    report = REPORTS / f"switch_drift_{safe_name}_{now:%Y-%m-%d_%H%M%S}.md"
    report.write_text(switch_drift.to_markdown(title, result), encoding="utf-8")
    print(f"Report: {report.relative_to(REPO_ROOT)}")
    return 1 if result.differences else 0


def main() -> int:
    """Run the check. Every failure ends with 2, never with "no difference"."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--device", help=f"name in NetBox (default: the device with the address {LAB_SWITCH})"
    )
    parser.add_argument(
        "--host", help="address of the switch, inside LAB_RANGE (default: the one in NetBox)"
    )
    args = parser.parse_args()
    try:
        return run(args)
    except DriftError as exc:
        print(f"[FAIL] Not compared: {exc}", file=sys.stderr)
    except ImportError as exc:
        print(f"[FAIL] Not compared: {exc}. Install requirements.txt.", file=sys.stderr)
    except Exception:  # an unexpected error would otherwise exit with 1, "differences"
        traceback.print_exc()
        print("[FAIL] Not compared: unexpected error, see above.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
