"""Find the lab switches and read them over SSH, only with switch_drift.COMMANDS.

Used by the command line (check_switch_drift.py) and by the NetBox script
(netbox_scripts/switch_comparison.py). The caller brings the login and the lab range.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from switch_drift import COMMANDS, DriftError


# Seconds to wait for an address to answer, and then for its SSH banner. A switch in the
# lab needs less than one, and most addresses of a range do not answer at all.
PROBE_TIMEOUT = 3.0
SSH_PORT = 22

# Addresses that are tried at the same time.
PROBES = 16

# Most addresses in one scan, so that a wrong LAB_RANGE cannot start a very long one.
MAX_ADDRESSES = 256


def _bounds(spec: str, name: str) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]:
    """Return the first and the last address of a range.

    It is written 192.168.1.80-192.168.1.99, 192.168.1.80-99, 192.168.1.80/28, or as one
    address.
    """
    first, dash, last = (part.strip() for part in spec.partition("-"))
    if last and "." not in last:
        last = f"{first.rpartition('.')[0]}.{last}"
    try:
        if "/" in first and not dash:
            network = ipaddress.IPv4Network(first, strict=False)
            return network.network_address, network.broadcast_address
        return ipaddress.IPv4Address(first), ipaddress.IPv4Address(last if dash else first)
    except ValueError as exc:
        raise DriftError(
            f"{name} cannot be read: {spec!r}. "
            "Write it like 192.168.1.80-192.168.1.99 or 192.168.1.80/28."
        ) from exc


def require_lab_address(host: str, lab_range: str) -> None:
    """Refuse any address outside the lab range, because the login would be sent to it."""
    start, end = _bounds(lab_range, "LAB_RANGE")
    try:
        inside = start <= ipaddress.IPv4Address(host) <= end
    except ValueError as exc:
        raise DriftError(f"{host!r} is not an IPv4 address.") from exc
    if not inside:
        raise DriftError(f"{host} is outside the lab range {lab_range}. No login was sent to it.")


def lab_addresses(spec: str, lab_range: str) -> list[str]:
    """Return the addresses of a range that a person typed. All must be inside the lab range."""
    start, end = _bounds(spec, "The address range")
    if end < start:
        raise DriftError(f"The range {spec} ends before it starts.")
    lab_start, lab_end = _bounds(lab_range, "LAB_RANGE")
    if start < lab_start or end > lab_end:
        raise DriftError(
            f"{spec} is not completely inside the lab range, so nothing was scanned. Allowed: "
            f"{lab_range}. To change it, edit LAB_RANGE in the .env file on the server and run "
            "./docker/netbox.sh up."
        )
    if int(end) - int(start) >= MAX_ADDRESSES:
        raise DriftError(f"{spec} has more than {MAX_ADDRESSES} addresses.")
    return [str(ipaddress.IPv4Address(number)) for number in range(int(start), int(end) + 1)]


def ssh_banner(host: str, port: int = SSH_PORT, timeout: float = PROBE_TIMEOUT) -> str | None:
    """Return the SSH version line of an address. No login is sent.

    The line is empty when something answers there, but not with SSH. None means that
    nothing answers.
    """
    try:
        connection = socket.create_connection((host, port), timeout)
    except ConnectionRefusedError:
        return ""
    except OSError:
        return None
    received = b""
    deadline = time.monotonic() + timeout
    with connection:
        # A server may send other lines before the version line (RFC 4253, 4.2). The limits
        # stop one that sends forever.
        while len(received) < 4096 and (left := deadline - time.monotonic()) > 0:
            connection.settimeout(left)
            try:
                part = connection.recv(1024)
            except OSError:
                break
            received += part
            for line in received.split(b"\n")[:-1]:
                if line.startswith(b"SSH-"):
                    return line[:255].decode("ascii", "replace").strip()
            if not part:
                break
    return ""


def scan(hosts: Sequence[str]) -> dict[str, str | None]:
    """Return the ssh_banner of every address, read at the same time."""
    with ThreadPoolExecutor(max_workers=PROBES) as pool:
        return dict(zip(hosts, pool.map(ssh_banner, hosts)))


def is_cisco(banner: str | None) -> bool:
    """Say whether the banner is of a Cisco switch. Only then may the login be sent."""
    return re.match(r"SSH-[\d.]+-Cisco-", banner or "") is not None


def read_switch(host: str, username: str, password: str) -> dict[str, str]:
    """Return the raw output of the show commands. It is kept in memory only."""
    # Imported here so that a missing library is reported by the caller, not at start.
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
                command: str(switch.send_command(command, read_timeout=15)) for command in COMMANDS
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
