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
import ipaddress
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

# Libraries are imported where they are used: a missing one must end with exit code 2
# like any other failure, and not with Python's own 1, which here means "differences".

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS = REPO_ROOT / "reports"
PAGE_SIZE = 200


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


def read_netbox(name: str) -> tuple[switch_drift.Device, str]:
    """Return the documented side, and the management address of the switch."""
    netbox = NetBox()
    devices = netbox.get("dcim/devices", name=name)
    if len(devices) != 1:
        raise DriftError(f"NetBox has {len(devices)} devices named {name!r}, expected one.")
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


def require_lab_address(host: str) -> None:
    """Refuse any address outside LAB_RANGE, because the login would be sent to it."""
    spec = setting("LAB_RANGE")
    first, _, last = (part.strip() for part in spec.partition("-"))
    if last and "." not in last:  # the short form 192.168.1.80-99
        last = f"{first.rpartition('.')[0]}.{last}"
    try:
        start, end = ipaddress.IPv4Address(first), ipaddress.IPv4Address(last or first)
    except ValueError as exc:
        raise DriftError(f"LAB_RANGE in .env is not an address range: {spec}") from exc
    try:
        inside = start <= ipaddress.IPv4Address(host) <= end
    except ValueError as exc:
        raise DriftError(f"{host!r} is not an IPv4 address.") from exc
    if not inside:
        raise DriftError(f"{host} is outside the lab range {spec}, so no login was sent to it.")


def read_switch(host: str) -> Mapping[str, str]:
    """Return the raw output of the show commands. It is kept in memory only."""
    username, password = setting("SWITCH_USERNAME"), setting("SWITCH_PASSWORD")

    from netmiko import (
        ConnectHandler,
        NetmikoAuthenticationException,
        NetmikoBaseException,
        NetmikoTimeoutException,
    )
    from paramiko import SSHException

    try:
        # IOSvL2 offers only SHA-1 key exchange and ssh-rsa host keys, like in
        # discovery/ssh_config. The pinned paramiko still has both.
        with ConnectHandler(
            device_type="cisco_ios",
            host=host,
            username=username,
            password=password,
            conn_timeout=8,
            auth_timeout=10,
            banner_timeout=10,
        ) as switch:
            return {
                command: str(switch.send_command(command, read_timeout=15))
                for command in switch_drift.COMMANDS
            }
    except NetmikoAuthenticationException as exc:
        raise DriftError(
            f"{host} refused the login. Check SWITCH_USERNAME and SWITCH_PASSWORD in .env."
        ) from exc
    except NetmikoTimeoutException as exc:
        raise DriftError(f"{host} cannot be reached over SSH. Is the switch running?") from exc
    except (NetmikoBaseException, SSHException, OSError, ValueError) as exc:
        kind = type(exc).__name__
        raise DriftError(f"The SSH session with {host} failed ({kind}).") from exc


def run(args: argparse.Namespace) -> int:
    """Read both sides, report the differences and return the exit code."""
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
    documented, address = read_netbox(args.device)
    host = args.host or address
    if not host:
        raise DriftError(f"{args.device} has no management address in NetBox. Use --host.")
    require_lab_address(host)
    live = switch_drift.parse_switch(read_switch(host))

    result = switch_drift.compare(documented, live)
    now = datetime.now().astimezone()
    title = f"{args.device} ({host}) compared with NetBox, {now:%Y-%m-%d %H:%M}"
    print(switch_drift.to_text(title, result))

    REPORTS.mkdir(exist_ok=True)
    safe_name = re.sub(r"[^\w-]", "_", args.device)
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
        "--device", default="Switch_Test", help="name in NetBox (default: Switch_Test)"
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
