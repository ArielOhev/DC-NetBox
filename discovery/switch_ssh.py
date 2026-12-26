"""Read a lab switch over SSH, only with the show commands of switch_drift.COMMANDS.

Used by the command line (check_switch_drift.py) and by the NetBox script
(netbox_scripts/switch_comparison.py). The caller brings the login and the lab range.
"""

from __future__ import annotations

import ipaddress

from switch_drift import COMMANDS, DriftError


def require_lab_address(host: str, lab_range: str) -> None:
    """Refuse any address outside the lab range, because the login would be sent to it."""
    first, _, last = (part.strip() for part in lab_range.partition("-"))
    if last and "." not in last:  # the short form 192.168.1.80-99
        last = f"{first.rpartition('.')[0]}.{last}"
    try:
        start, end = ipaddress.IPv4Address(first), ipaddress.IPv4Address(last or first)
    except ValueError as exc:
        raise DriftError(f"LAB_RANGE is not an address range: {lab_range!r}") from exc
    try:
        inside = start <= ipaddress.IPv4Address(host) <= end
    except ValueError as exc:
        raise DriftError(f"{host!r} is not an IPv4 address.") from exc
    if not inside:
        raise DriftError(f"{host} is outside the lab range {lab_range}. No login was sent to it.")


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
