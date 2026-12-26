"""Tests of the switch comparison. They need no switch and no NetBox.

The files in samples/ follow the format of Cisco IOSvL2, with invented names,
addresses and serial numbers.

    .venv/bin/python -m unittest discover -s discovery/tests
"""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import check_switch_drift  # noqa: E402
from switch_drift import (  # noqa: E402
    COMMANDS,
    Device,
    Difference,
    DriftError,
    Peer,
    Port,
    Result,
    build_netbox,
    canonical,
    compare,
    parse_switch,
    to_markdown,
    to_text,
)

OUTPUTS = {
    command: (HERE / "samples" / f"{command.replace(' ', '_')}.txt").read_text(encoding="utf-8")
    for command in COMMANDS
}
TOR = Peer("TOR-A", "Gi1/0", "access-switch")

# What NetBox has to say for the samples to give no difference.
DOCUMENTED = Device(
    hostname="LAB-SW",
    serial="9TESTSERIAL",
    model="IOSv",
    ports=(
        Port("Gi0/0", description="Uplink"),
        Port("Gi0/1", peers=(TOR,)),
        Port("Gi0/2", enabled=False, description="Spare"),
        Port("Gi0/3"),
        Port(
            "Vlan10",
            description="Management",
            addresses=frozenset({"192.0.2.10/24", "198.51.100.10/24"}),
        ),
    ),
)


def with_port(device: Device, name: str, **changes: object) -> Device:
    """Return the device with one port changed."""
    ports = tuple(replace(p, **changes) if p.name == name else p for p in device.ports)
    return replace(device, ports=ports)


class CompareTest(unittest.TestCase):
    """Each test changes one thing and expects that one line, and nothing else."""

    def setUp(self) -> None:
        self.live = parse_switch(OUTPUTS)

    def check(self, documented: Device, *expected: tuple[str, str, str, str]) -> Result:
        """Compare with the samples and check all differences."""
        result = compare(documented, self.live)
        self.assertEqual(result.differences, [Difference(*line) for line in expected])
        return result

    def test_no_difference(self) -> None:
        """Short names in NetBox and long names on the switch are the same ports."""
        self.check(DOCUMENTED)

    def test_identity(self) -> None:
        self.check(
            replace(DOCUMENTED, hostname="OLD", serial="", model="C9300"),
            ("Switch", "Hostname", "OLD", "LAB-SW"),
            ("Switch", "Serial number", "empty", "9TESTSERIAL"),
            ("Switch", "Model", "C9300", "IOSv"),
        )

    def test_port_missing_in_netbox(self) -> None:
        ports = tuple(port for port in DOCUMENTED.ports if port.name != "Gi0/1")
        self.check(
            replace(DOCUMENTED, ports=ports),
            (
                "GigabitEthernet0/1",
                "Port",
                "not documented",
                "exists: enabled, connected to TOR-A.example.net GigabitEthernet1/0",
            ),
        )

    def test_port_missing_on_switch(self) -> None:
        self.check(
            replace(DOCUMENTED, ports=(*DOCUMENTED.ports, Port("Gi1/0"))),
            ("Gi1/0", "Port", "exists: enabled", "does not exist"),
        )

    def test_port_twice_in_netbox(self) -> None:
        """Two spellings of one port in NetBox do not hide each other."""
        self.check(
            replace(DOCUMENTED, ports=(*DOCUMENTED.ports, Port("GigabitEthernet0/3"))),
            (
                "GigabitEthernet0/3",
                "Port",
                "listed twice: Gi0/3 and GigabitEthernet0/3",
                "one port",
            ),
        )

    def test_port_state(self) -> None:
        """Only the administrative state counts. Gi0/3 has no link, and is not listed."""
        self.check(
            with_port(DOCUMENTED, "Gi0/2", enabled=True),
            ("GigabitEthernet0/2", "Port state", "enabled", "shut down"),
        )

    def test_description(self) -> None:
        self.check(
            with_port(DOCUMENTED, "Gi0/2", description=""),
            ("GigabitEthernet0/2", "Description", "empty", "Spare"),
        )

    def test_ip_address(self) -> None:
        """A secondary address counts too."""
        self.check(
            with_port(DOCUMENTED, "Vlan10", addresses=frozenset({"192.0.2.10/24"})),
            ("Vlan10", "IP address", "192.0.2.10/24", "192.0.2.10/24, 198.51.100.10/24"),
        )

    def test_cable_missing_in_netbox(self) -> None:
        seen = "connected to TOR-A.example.net GigabitEthernet1/0"
        self.check(
            with_port(DOCUMENTED, "Gi0/1", peers=()),
            ("GigabitEthernet0/1", "Cable", "no cable", seen),
        )
        self.check(
            with_port(DOCUMENTED, "Gi0/1", peers=(), open_cable="ODF-1 3"),
            (
                "GigabitEthernet0/1",
                "Cable",
                "cable to ODF-1 3, with no equipment behind it",
                seen,
            ),
        )

    def test_cable_to_other_port_or_device(self) -> None:
        for peer in (Peer("TOR-A", "Gi1/1"), Peer("TOR-B", "Gi1/0")):
            with self.subTest(peer=str(peer)):
                self.check(
                    with_port(DOCUMENTED, "Gi0/1", peers=(peer,)),
                    (
                        "GigabitEthernet0/1",
                        "Cable",
                        f"cable to {peer}",
                        "connected to TOR-A.example.net GigabitEthernet1/0",
                    ),
                )

    def test_documented_switch_is_not_seen(self) -> None:
        self.check(
            with_port(DOCUMENTED, "Gi0/3", peers=(TOR,)),
            (
                "GigabitEthernet0/3",
                "Cable",
                "cable to TOR-A Gi1/0",
                "no neighbor seen, the link is down",
            ),
        )

    def test_documented_server_is_not_seen(self) -> None:
        """A server does not announce itself, so its silence is only a note."""
        server = Peer("srv01", "eth0", "rack-server")
        result = self.check(with_port(DOCUMENTED, "Gi0/3", peers=(server,)))
        self.assertIn("cannot be confirmed", "\n".join(result.notes))

    def test_port_that_is_shut_down_sees_nobody(self) -> None:
        """The cause is one line. The cable behind it is not a second one."""
        self.check(
            with_port(DOCUMENTED, "Gi0/2", enabled=True, peers=(TOR,)),
            ("GigabitEthernet0/2", "Port state", "enabled", "shut down"),
        )

    def test_shared_segment(self) -> None:
        """Two neighbors on Gi0/0 are not a cable, whatever NetBox says."""
        for peers in ((), (Peer("CORE-A", "Gi0/3", "core-switch"),)):
            with self.subTest(peers=peers):
                result = self.check(with_port(DOCUMENTED, "Gi0/0", peers=peers))
                self.assertEqual(len(result.notes), 1)
                self.assertIn("GigabitEthernet0/0: 2 neighbors", result.notes[0])
                self.assertIn("shared segment", result.notes[0])

    def test_marked_connected(self) -> None:
        result = self.check(with_port(DOCUMENTED, "Gi0/1", peers=(), marked_connected=True))
        self.assertIn("without naming the other end", "\n".join(result.notes))


class NameTest(unittest.TestCase):
    """Short and long interface names."""

    def test_same_port(self) -> None:
        for short, full in (
            ("Gi0/1", "GigabitEthernet0/1"),
            ("Gig 0/1", "GigabitEthernet0/1"),
            ("Te1/1/1", "TenGigabitEthernet1/1/1"),
            ("Twe1/0/1", "TwentyFiveGigE1/0/1"),
            ("Tw1/0/1", "TwoGigabitEthernet1/0/1"),
            ("Eth1/50", "Ethernet1/50"),
            ("Po1", "Port-channel1"),
            ("vlan197", "Vlan197"),
        ):
            with self.subTest(short=short):
                self.assertEqual(canonical(short), canonical(full))

    def test_other_port(self) -> None:
        self.assertNotEqual(canonical("Gi0/1"), canonical("Gi0/10"))
        self.assertNotEqual(canonical("Gi0/1"), canonical("Te0/1"))
        self.assertEqual(canonical("eno1"), "eno1")


class NeighborTest(unittest.TestCase):
    """CDP and LLDP together."""

    def peers(self, **outputs: str) -> tuple[Peer, ...]:
        """Return the neighbors on Gi0/1 with some of the outputs replaced."""
        changed = {f"show {name} neighbors detail": text for name, text in outputs.items()}
        device = parse_switch({**OUTPUTS, **changed})
        return next(p.peers for p in device.ports if p.name == "GigabitEthernet0/1")

    def test_one_device_over_both(self) -> None:
        self.assertEqual(len(self.peers()), 1)

    def test_lldp_only(self) -> None:
        self.assertEqual(
            self.peers(cdp="% CDP is not enabled"), (Peer("TOR-A.example.net", "Gi1/0"),)
        )

    def test_second_device_over_lldp(self) -> None:
        lldp = OUTPUTS["show lldp neighbors detail"].replace("TOR-A", "TOR-B")
        self.assertEqual(len(self.peers(lldp=lldp)), 2)

    def test_both_off(self) -> None:
        """Without neighbors no cable was checked, and that is never "no difference"."""
        off = {
            "show cdp neighbors detail": "% CDP is not enabled",
            "show lldp neighbors detail": "% LLDP is not enabled",
        }
        result = compare(DOCUMENTED, parse_switch({**OUTPUTS, **off}))
        self.assertEqual([line.what for line in result.differences], ["Neighbors"])


class BadOutputTest(unittest.TestCase):
    """Output that is not understood stops the comparison."""

    def test_refused_or_unknown(self) -> None:
        cases = {
            "show version": "",
            "show interfaces": "% Invalid input detected at '^' marker.",
            "show ip interface": "something else",
            "show cdp neighbors detail": "Device ID: X\nInterface: Gi0/1",
        }
        for command, text in cases.items():
            with self.subTest(command=command), self.assertRaises(DriftError):
                parse_switch({**OUTPUTS, command: text})


class NetBoxTest(unittest.TestCase):
    """The answers of the NetBox API."""

    def test_build(self) -> None:
        interface = {
            "id": 1,
            "name": "Gi0/1",
            "enabled": True,
            "description": "",
            "mark_connected": False,
            "cable": {"id": 5},
            "link_peers": [{"name": "3", "device": {"id": 8, "name": "ODF-1"}}],
            "connected_endpoints": [{"name": "Gi1/0", "device": {"id": 7, "name": "TOR-A"}}],
        }
        open_cable = {**interface, "id": 2, "name": "Gi0/2", "connected_endpoints": None}
        ip = {"assigned_object_type": "dcim.interface", "assigned_object_id": 1}
        device = build_netbox(
            {"name": "LAB-SW", "serial": "S", "device_type": {"model": "IOSv"}},
            [interface, open_cable],
            [{**ip, "address": "192.0.2.10/24"}, {**ip, "address": "2001:db8::1/64"}],
            {7: "access-switch"},
        )
        self.assertEqual(
            device.ports,
            (
                Port("Gi0/1", addresses=frozenset({"192.0.2.10/24"}), peers=(TOR,)),
                Port("Gi0/2", open_cable="ODF-1 3"),
            ),
        )


class ReportTest(unittest.TestCase):
    """The two forms of the report."""

    def test_formats(self) -> None:
        line = Difference("Gi0/1", "Description", "empty", "a|b\x1b[31m")
        result = Result([line], ["Gi0/0: shared"])
        text, markdown = to_text("Title", result), to_markdown("Title", result)
        self.assertIn("1 difference.", text)
        self.assertNotIn("\x1b", text + markdown)
        self.assertIn(r"a\|b", markdown)
        self.assertIn("Gi0/0: shared", text)
        self.assertIn("No differences", to_text("Title", Result()))


class ExitCodeTest(unittest.TestCase):
    """0 no difference, 1 differences, 2 not compared."""

    def exit_code(self, **patches: object) -> int:
        """Run the script with both sides replaced and without writing a report."""
        with (
            mock.patch.object(sys, "argv", ["check_switch_drift.py"]),
            mock.patch.object(Path, "write_text"),
            mock.patch.object(Path, "mkdir"),
            mock.patch.multiple(check_switch_drift, **patches),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return check_switch_drift.main()

    def test_exit_codes(self) -> None:
        changed = replace(DOCUMENTED, hostname="OLD")
        for expected, documented, switch in (
            (0, DOCUMENTED, {"return_value": OUTPUTS}),
            (1, changed, {"return_value": OUTPUTS}),
            (2, DOCUMENTED, {"side_effect": DriftError("unreachable")}),
            (2, DOCUMENTED, {"side_effect": RuntimeError("unexpected")}),
            (2, DOCUMENTED, {"side_effect": ImportError("netmiko")}),
        ):
            with self.subTest(expected=expected, switch=list(switch)):
                code = self.exit_code(
                    read_netbox=mock.Mock(return_value=(documented, "192.0.2.10")),
                    read_switch=mock.Mock(**switch),
                )
                self.assertEqual(code, expected)


if __name__ == "__main__":
    unittest.main()
