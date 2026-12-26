"""Compare what a switch reports with what NetBox documents.

Only parsing, comparing and formatting: no SSH and no NetBox access, so it can be
tested without a switch. Two programs read both sides and use it: the command line
(check_switch_drift.py) and the NetBox script (netbox_scripts/switch_comparison.py).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field

# The only commands sent to the switch. None of them shows the configuration.
COMMANDS = (
    "show version",
    "show interfaces",
    "show ip interface",
    "show cdp neighbors detail",
    "show lldp neighbors detail",
)

# Full interface names. A short name is the start of one of them ("Gi", "Gig");
# the first match wins, so "Tw" is TwoGigabitEthernet and "Twe" TwentyFiveGigE.
INTERFACE_TYPES = (
    "GigabitEthernet",
    "TenGigabitEthernet",
    "TwoGigabitEthernet",
    "TwentyFiveGigE",
    "FiveGigabitEthernet",
    "FastEthernet",
    "FortyGigabitEthernet",
    "HundredGigE",
    "Ethernet",
    "Vlan",
    "Loopback",
    "Port-channel",
    "Tunnel",
)

# Roles of devices that announce themselves over CDP or LLDP. When one of them is
# documented behind a port and is not seen there, that is a difference. A server or
# a patch panel is silent, so nothing can be concluded about it.
ANNOUNCING_ROLES = {"access-switch", "core-switch"}


# Longest port description that NetBox accepts. IOS allows longer ones.
MAX_DESCRIPTION = 200

# Status of a NetBox cable that is installed.
CONNECTED = "connected"

# A MAC address, as Cisco (0200.0000.0001) or as others write it (02:00:00:00:00:01).
MAC_ADDRESS = re.compile(r"[0-9a-f]{4}(\.[0-9a-f]{4}){2}|[0-9a-f]{2}([:-][0-9a-f]{2}){5}", re.I)


class DriftError(Exception):
    """One side could not be read, so there is no comparison to report."""


@dataclass(frozen=True)
class Peer:
    """The far end of a cable, as documented in NetBox or as seen by the switch."""

    device: str
    port: str
    role: str = ""  # slug of the NetBox role, empty for a neighbor of the switch
    alias: str = ""  # second name of the port, from the LLDP port description
    any_port: bool = False  # the neighbor does not say which port, only its MAC address

    def __str__(self) -> str:
        return f"{self.device} {self.port}".strip()

    def same_as(self, other: Peer) -> bool:
        """Say whether both name the same port of the same device."""
        if short_host(self.device) != short_host(other.device):
            return False
        if self.any_port or other.any_port:
            return True
        mine = {canonical(name) for name in (self.port, self.alias) if name}
        return any(canonical(name) in mine for name in (other.port, other.alias) if name)


@dataclass(frozen=True)
class Port:
    """One interface, on either side."""

    name: str
    enabled: bool = True
    description: str = ""
    addresses: frozenset[str] = frozenset()
    peers: tuple[Peer, ...] = ()
    link_up: bool = True  # switch only, used to explain a missing neighbor
    marked_connected: bool = False  # NetBox only: connected, without saying to what
    open_cable: str = ""  # NetBox only: a cable that does not reach another interface
    cable_status: str = CONNECTED  # NetBox only: planned or decommissioning is not installed


@dataclass(frozen=True)
class Device:
    """The facts of the switch, from either side."""

    hostname: str
    serial: str
    model: str
    ports: tuple[Port, ...]
    sees_neighbors: bool = True  # switch only: CDP or LLDP is on


@dataclass(frozen=True)
class Difference:
    """One line of the report."""

    where: str
    what: str
    netbox: str
    switch: str
    # What to write to NetBox to match the switch: the field of the device ("name") or of
    # the port ("description", "enabled"). Empty when only a person can decide what to do.
    update_field: str = ""
    update_value: str | bool = ""


@dataclass
class Result:
    """All differences, and what was seen but is not a difference."""

    differences: list[Difference] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)  # cables that nothing confirms

    @property
    def updates(self) -> list[Difference]:
        """The differences that can be copied from the switch to NetBox."""
        return [diff for diff in self.differences if diff.update_field]

    def code(self, address: str) -> str:
        """Return a short code of exactly these differences, on this switch.

        An update is approved with the code of the report. When anything changed since,
        the code is another one, so nothing is written that was not shown.
        """
        content = json.dumps([address, [asdict(diff) for diff in self.differences]])
        return hashlib.sha256(content.encode()).hexdigest()[:12]


# --- Names ---------------------------------------------------------------------


def canonical(name: str) -> str:
    """Return one spelling for the short and the long form of an interface name."""
    text = name.strip().lower()
    match = re.fullmatch(r"([a-z][a-z-]+)\s*(\d[\d/.:]*)", text)
    if match:
        for full in INTERFACE_TYPES:
            if full.lower().startswith(match[1]):
                return full.lower() + match[2]
    return text


def short_host(name: str) -> str:
    """Return a device name without its domain and the serial that NX-OS adds."""
    text = re.sub(r"\(.*\)$", "", name.strip()).lower()
    # The dots of an IP address or of a Cisco MAC address do not start a domain.
    if re.fullmatch(r"[\d.]+", text) or MAC_ADDRESS.fullmatch(text):
        return text
    return text.split(".")[0]


def natural(name: str) -> list[tuple[int, int, str]]:
    """Sort key that puts Gi0/2 before Gi0/10."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.split(r"(\d+)", canonical(name))
        if part
    ]


# --- Reading the switch output ---------------------------------------------------


def _parse(command: str, output: str) -> list[dict]:
    """Run the ntc-templates template of one command."""
    from ntc_templates.parse import ParsingException, parse_output
    from textfsm import TextFSMError

    if re.search(r"^\s*% (Invalid|Incomplete|Ambiguous|Unknown|Authorization)", output, re.M):
        raise DriftError(f"The switch refused '{command}'.")
    try:
        return parse_output(platform="cisco_ios", command=command, data=output)
    except (ParsingException, TextFSMError) as exc:
        raise DriftError(f"The output of '{command}' has an unknown format.") from exc


def _expect(command: str, output: str, marker: str, found: int) -> None:
    """Stop when the template skipped an entry, instead of reporting too little."""
    expected = len(re.findall(marker, output, re.M))
    if found != expected:
        raise DriftError(f"Only {found} of {expected} entries of '{command}' were understood.")


def _neighbors(outputs: Mapping[str, str]) -> tuple[dict[str, list[Peer]], bool]:
    """Return the neighbors by local port, and whether CDP or LLDP is on."""
    seen: dict[str, list[Peer]] = {}
    enabled = False

    command = "show cdp neighbors detail"
    if "CDP is not enabled" not in outputs[command]:
        enabled = True
        rows = [row for row in _parse(command, outputs[command]) if row["local_interface"]]
        _expect(command, outputs[command], r"^Device ID:", len(rows))
        for row in rows:
            peer = Peer(row["neighbor_name"], row["neighbor_interface"].strip())
            ports = seen.setdefault(canonical(row["local_interface"]), [])
            if not any(peer.same_as(other) for other in ports):
                ports.append(peer)

    command = "show lldp neighbors detail"
    if "LLDP is not enabled" not in outputs[command]:
        enabled = True
        rows = [row for row in _parse(command, outputs[command]) if row["local_interface"]]
        _expect(command, outputs[command], r"^Chassis id:", len(rows))
        by_cdp = {port: {short_host(peer.device) for peer in peers} for port, peers in seen.items()}
        for row in rows:
            port = canonical(row["local_interface"])
            name = row["neighbor_name"].strip()
            # The same device over both protocols is one neighbor. CDP names the port
            # more reliably, and a device without a name cannot be told apart from it.
            if port in by_cdp and (not name or short_host(name) in by_cdp[port]):
                continue
            port_id, label = row["neighbor_port_id"].strip(), row["neighbor_interface"].strip()
            # Many servers send a MAC address as port ID, and the name as description.
            only_mac = bool(MAC_ADDRESS.fullmatch(port_id))
            peer = Peer(
                name or row["chassis_id"].strip(),
                label if only_mac and label else port_id,
                alias="" if only_mac else label,
                any_port=only_mac,
            )
            ports = seen.setdefault(port, [])
            if not any(peer.same_as(other) for other in ports):
                ports.append(peer)

    return seen, enabled


def parse_switch(outputs: Mapping[str, str]) -> Device:
    """Build the switch side from the raw output of COMMANDS."""
    version = _parse("show version", outputs["show version"])
    if not version or not all(version[0][key] for key in ("hostname", "serial", "hardware")):
        raise DriftError("'show version' does not name the hostname, serial number and model.")

    status_line = r"^\S+ is .*line protocol is"
    addresses: dict[str, frozenset[str]] = {}
    ip_rows = _parse("show ip interface", outputs["show ip interface"])
    _expect("show ip interface", outputs["show ip interface"], status_line, len(ip_rows))
    for row in ip_rows:
        addresses[canonical(row["interface"])] = frozenset(
            f"{ip}/{length}" for ip, length in zip(row["ip_address"], row["prefix_length"])
        )

    rows = _parse("show interfaces", outputs["show interfaces"])
    _expect("show interfaces", outputs["show interfaces"], status_line, len(rows))
    if not rows:
        raise DriftError("The switch did not list any interface.")

    neighbors, sees_neighbors = _neighbors(outputs)
    ports = tuple(
        Port(
            name=row["interface"],
            enabled="administratively" not in row["link_status"],
            link_up=row["link_status"] == "up",
            description=_clean(row["description"]),
            addresses=addresses.get(canonical(row["interface"]), frozenset()),
            peers=tuple(neighbors.get(canonical(row["interface"]), ())),
        )
        for row in rows
    )
    return Device(
        hostname=version[0]["hostname"],
        serial=version[0]["serial"][0],
        model=version[0]["hardware"][0],
        ports=ports,
        sees_neighbors=sees_neighbors,
    )


# --- Comparing -------------------------------------------------------------------


def _join(values: Iterable[object], empty: str) -> str:
    return ", ".join(sorted(str(value) for value in values)) or empty


def _state(enabled: bool) -> str:
    return "enabled" if enabled else "shut down"


def _summary(port: Port) -> str:
    """Describe a port that the other side does not have at all."""
    parts = [_state(port.enabled)]
    if port.description:
        parts.append(f"description '{port.description}'")
    if port.addresses:
        parts.append(_join(port.addresses, ""))
    if port.peers:
        parts.append("connected to " + _join(port.peers, ""))
    return "exists: " + ", ".join(parts)


def _compare_cable(netbox: Port, switch: Port, sees_neighbors: bool, result: Result) -> None:
    """Compare the cable in NetBox with the neighbor that the switch sees."""
    where = switch.name
    installed = netbox.cable_status == CONNECTED
    shared = len(switch.peers) > 1
    matched = any(peer.same_as(seen) for peer in netbox.peers for seen in switch.peers)

    if netbox.peers:
        documented = "cable to " + _join(netbox.peers, "")
        if not installed:
            documented += f", marked {netbox.cable_status}"
    elif netbox.open_cable:
        documented = f"cable to {netbox.open_cable}, with no equipment behind it"
    else:
        documented = "no cable"

    if matched and netbox.cable_status == "planned":
        peers = _join(netbox.peers, "")
        result.differences.append(
            Difference(where, "Cable", documented, f"the cable to {peers} is in place")
        )
    elif matched and not installed:
        result.notes.append(f"{where}: {documented}, is still in place.")

    if shared:
        everyone = f"{len(switch.peers)} neighbors ({_join(switch.peers, '')})"
        if netbox.peers and installed and not matched:
            seen = f"{everyone}, none of them the documented one"
            result.differences.append(Difference(where, "Cable", documented, seen))
        else:
            result.notes.append(
                f"{where}: {everyone}. This is a shared segment, not a cable between two ports."
            )
        return

    if switch.peers:
        neighbor = switch.peers[0]
        if matched:
            return
        if netbox.marked_connected and not netbox.peers:
            result.notes.append(
                f"{where}: NetBox marks the port as connected without naming the other end. "
                f"The switch sees {neighbor}."
            )
            return
        result.differences.append(
            Difference(where, "Cable", documented, f"connected to {neighbor}")
        )
        return

    # No neighbor. That is as expected without a cable that should be installed.
    if not netbox.peers or not installed:
        return
    if not sees_neighbors:
        result.unchecked.append(f"{where}: {documented}. CDP and LLDP are both off.")
        return
    if not switch.enabled:
        result.unchecked.append(f"{where}: {documented}. The port is shut down.")
        return
    link = "up" if switch.link_up else "down"
    if any(peer.role in ANNOUNCING_ROLES for peer in netbox.peers):
        result.differences.append(
            Difference(where, "Cable", documented, f"no neighbor seen, the link is {link}")
        )
    else:
        result.unchecked.append(
            f"{where}: {documented}. This equipment does not announce itself. The link is {link}."
        )


def compare(netbox: Device, switch: Device) -> Result:
    """Return every difference between the documentation and the switch."""
    result = Result()
    add = result.differences.append

    for what, documented, live in (
        ("Hostname", netbox.hostname, switch.hostname),
        ("Serial number", netbox.serial, switch.serial),
        ("Model", netbox.model, switch.model),
    ):
        same = documented == live
        if what == "Model":
            same = documented.lower() == live.lower()
        if not same:
            update = ("name", live) if what == "Hostname" else ()
            add(Difference("Switch", what, documented or "empty", live or "empty", *update))

    if not switch.sees_neighbors:
        add(
            Difference(
                "Switch",
                "Neighbors",
                "cables are compared with the neighbors",
                "CDP and LLDP are both off, so no cable was checked",
            )
        )

    documented_ports: dict[str, Port] = {}
    for port in netbox.ports:
        key = canonical(port.name)
        if key in documented_ports:
            both = f"listed twice: {documented_ports[key].name} and {port.name}"
            add(Difference(port.name, "Port", both, "one port"))
        else:
            documented_ports[key] = port
    live_ports = {canonical(port.name): port for port in switch.ports}

    for key in sorted(documented_ports.keys() | live_ports.keys(), key=natural):
        documented_port, live_port = documented_ports.get(key), live_ports.get(key)
        if live_port is None:
            port = documented_ports[key]
            add(Difference(port.name, "Port", _summary(port), "does not exist"))
            continue
        if documented_port is None:
            add(Difference(live_port.name, "Port", "not documented", _summary(live_port)))
            continue

        where = live_port.name
        if documented_port.enabled != live_port.enabled:
            states = _state(documented_port.enabled), _state(live_port.enabled)
            add(Difference(where, "Port state", *states, "enabled", live_port.enabled))
        if documented_port.description.strip() != live_port.description.strip():
            texts = documented_port.description or "empty", live_port.description or "empty"
            # NetBox would refuse a longer text, and with it the whole update.
            fits = len(live_port.description) <= MAX_DESCRIPTION
            update = ("description", live_port.description) if fits else ()
            add(Difference(where, "Description", *texts, *update))
        if documented_port.addresses != live_port.addresses:
            lists = _join(documented_port.addresses, "none"), _join(live_port.addresses, "none")
            add(Difference(where, "IP address", *lists))
        _compare_cable(documented_port, live_port, switch.sees_neighbors, result)

    return result


# --- Building the NetBox side ------------------------------------------------------


def build_netbox(
    device: Mapping,
    interfaces: Sequence[Mapping],
    ips: Sequence[Mapping],
    roles: Mapping[int, str],
    cable_status: Mapping[int, str],
) -> Device:
    """Build the documented side from the answers of the NetBox API.

    `roles` holds the role slug of each device at the far end of a cable, by ID.
    `cable_status` holds the status of the cables that are not installed, by interface ID.
    """
    addresses: dict[int, set[str]] = {}
    for ip in ips:
        # The switch side reads IPv4 only, so IPv6 is left out here as well.
        if (
            ip["assigned_object_type"] == "dcim.interface"
            and ipaddress.ip_interface(ip["address"]).version == 4
        ):
            addresses.setdefault(ip["assigned_object_id"], set()).add(ip["address"])

    ports = []
    for item in interfaces:
        peers = tuple(
            Peer(end["device"]["name"] or "", end["name"], roles.get(end["device"]["id"], ""))
            for end in item["connected_endpoints"] or []
            if end.get("device")
        )
        nearest = [
            f"{end['device']['name']} {end['name']}"
            for end in item["link_peers"] or []
            if end.get("device")
        ]
        ports.append(
            Port(
                name=item["name"],
                enabled=item["enabled"],
                description=item["description"],
                addresses=frozenset(addresses.get(item["id"], ())),
                peers=peers,
                marked_connected=item["mark_connected"],
                open_cable=(_join(nearest, "an open end") if item["cable"] and not peers else ""),
                cable_status=cable_status.get(item["id"], CONNECTED),
            )
        )
    return Device(
        hostname=device["name"] or "",
        serial=device["serial"],
        model=device["device_type"]["model"],
        ports=tuple(ports),
    )


# --- Report ------------------------------------------------------------------------

HEADERS = ("Where", "What", "NetBox says", "The switch says")
SCAN_HEADERS = ("Address", "In NetBox", "On the network", "Result")


def _clean(text: str) -> str:
    """Drop control characters: names and descriptions come from outside."""
    return "".join(char if char.isprintable() else " " for char in text)


def _rows(result: Result) -> list[tuple[str, ...]]:
    return [
        tuple(_clean(value) for value in (diff.where, diff.what, diff.netbox, diff.switch))
        for diff in result.differences
    ]


def _verdict(result: Result) -> str:
    count, unchecked = len(result.differences), len(result.unchecked)
    if count:
        plural = "s" if count > 1 else ""
        verdict = f"{count} difference{plural}. A person decides which side is right."
    elif unchecked:
        verdict = "No differences in what was checked."
    else:
        verdict = "No differences: NetBox matches the switch."
    if unchecked:
        verdict += f" {unchecked} cable{'s' if unchecked > 1 else ''} could not be checked."
    return verdict


def text_table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    """Return the lines of a table with aligned columns."""
    table = [tuple(headers), *(tuple(_clean(value) for value in row) for row in rows)]
    widths = [max(len(row[column]) for row in table) for column in range(len(headers))]
    table.insert(1, tuple("-" * width for width in widths))
    return ["  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip() for row in table]


def markdown_table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    """Return the lines of a Markdown table."""
    lines = ["| " + " | ".join(headers) + " |", "| :--- " * len(headers) + "|"]
    return lines + ["| " + " | ".join(map(escape, row)) + " |" for row in rows]


def summary(result: Result) -> str:
    """Return the result of one switch in a few words. The name comes first."""
    renamed = any(diff.what == "Hostname" for diff in result.differences)
    others = len(result.differences) - renamed
    if others:
        rest = f"{others} other difference{'s' if others > 1 else ''}"
    else:
        rest = "no other differences" if renamed else "no differences"
        rest += " in what was checked" if result.unchecked else ""
    return f"{'different' if renamed else 'same'} name, {rest}"


def to_text(title: str, result: Result) -> str:
    """Format the report for the terminal."""
    lines = [_clean(title), ""]
    if result.differences:
        lines += [*text_table(HEADERS, _rows(result)), ""]
    if result.unchecked:
        lines += ["Not checked:", *(f"  - {_clean(line)}" for line in result.unchecked), ""]
    if result.notes:
        lines += ["Not a difference:", *(f"  - {_clean(note)}" for note in result.notes), ""]
    lines.append(_verdict(result))
    return "\n".join(lines)


def escape(text: str) -> str:
    """Return text that Markdown shows as it is."""
    return re.sub(r"([\\|`*_<>\[\]])", r"\\\1", _clean(text))


def to_markdown(title: str, result: Result) -> str:
    """Format the same report as Markdown. An empty title leaves out the heading."""

    lines = [f"# {escape(title)}", ""] if title else []
    lines += [_verdict(result), ""]
    if result.differences:
        lines += [*markdown_table(HEADERS, _rows(result)), ""]
    if result.unchecked:
        lines += ["## Not checked", "", *(f"- {escape(line)}" for line in result.unchecked), ""]
    if result.notes:
        lines += ["## Not a difference", "", *(f"- {escape(note)}" for note in result.notes), ""]
    return "\n".join(lines)
