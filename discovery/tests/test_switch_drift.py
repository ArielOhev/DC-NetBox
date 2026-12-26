"""Tests of the switch comparison. They need no switch and no NetBox.

The files in samples/ follow the format of Cisco IOSvL2, with invented names,
addresses and serial numbers.

    .venv/bin/python -m unittest discover -s discovery/tests
"""

from __future__ import annotations

import contextlib
import io
import socket
import subprocess
import sys
import threading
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
from switch_ssh import (  # noqa: E402
    is_cisco,
    lab_addresses,
    require_lab_address,
    ssh_banner,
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
        lines = [(diff.where, diff.what, diff.netbox, diff.switch) for diff in result.differences]
        self.assertEqual(lines, list(expected))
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
        self.assertIn("does not announce itself", "\n".join(result.unchecked))
        self.assertIn("No differences in what was checked. 1 cable", to_text("Title", result))
        self.assertNotIn("matches", to_text("Title", result))

    def test_port_that_is_shut_down_sees_nobody(self) -> None:
        """The cause is one line. The cable behind it is not a second one."""
        self.check(
            with_port(DOCUMENTED, "Gi0/2", enabled=True, peers=(TOR,)),
            ("GigabitEthernet0/2", "Port state", "enabled", "shut down"),
        )

    def test_shared_segment(self) -> None:
        """Two neighbors on Gi0/0 are only a note, without a cable or with one of them."""
        for peers in ((), (Peer("CORE-A", "Gi0/3", "core-switch"),)):
            with self.subTest(peers=peers):
                result = self.check(with_port(DOCUMENTED, "Gi0/0", peers=peers))
                self.assertEqual(len(result.notes), 1)
                self.assertIn("GigabitEthernet0/0: 2 neighbors", result.notes[0])
                self.assertIn("shared segment", result.notes[0])

    def test_shared_segment_without_the_documented_peer(self) -> None:
        """The documented device is not among the neighbors, so the cable is wrong."""
        self.check(
            with_port(DOCUMENTED, "Gi0/0", peers=(TOR,)),
            (
                "GigabitEthernet0/0",
                "Cable",
                "cable to TOR-A Gi1/0",
                "2 neighbors (CORE-A.example.net GigabitEthernet0/3, "
                "CORE-B.example.net GigabitEthernet0/3), none of them the documented one",
            ),
        )

    def test_planned_cable(self) -> None:
        """A planned cable is a difference only when it is already in place."""
        self.check(with_port(DOCUMENTED, "Gi0/3", peers=(TOR,), cable_status="planned"))
        self.check(
            with_port(DOCUMENTED, "Gi0/1", cable_status="planned"),
            (
                "GigabitEthernet0/1",
                "Cable",
                "cable to TOR-A Gi1/0, marked planned",
                "the cable to TOR-A Gi1/0 is in place",
            ),
        )

    def test_decommissioning_cable(self) -> None:
        """Until it is removed it may still be seen, and after that it may not."""
        result = self.check(with_port(DOCUMENTED, "Gi0/1", cable_status="decommissioning"))
        self.assertIn("is still in place", "\n".join(result.notes))
        self.check(with_port(DOCUMENTED, "Gi0/3", peers=(TOR,), cable_status="decommissioning"))

    def test_marked_connected(self) -> None:
        result = self.check(with_port(DOCUMENTED, "Gi0/1", peers=(), marked_connected=True))
        self.assertIn("without naming the other end", "\n".join(result.notes))


class UpdateTest(unittest.TestCase):
    """What an approved update may copy to NetBox."""

    def setUp(self) -> None:
        self.live = parse_switch(OUTPUTS)

    def test_only_name_description_and_state(self) -> None:
        """Everything else stays with a person."""
        documented = replace(DOCUMENTED, hostname="OLD", serial="OTHER", model="C9300")
        documented = replace(documented, ports=(*documented.ports, Port("Gi1/0")))
        documented = with_port(documented, "Gi0/2", enabled=True, description="Old")
        documented = with_port(documented, "Vlan10", addresses=frozenset())
        documented = with_port(documented, "Gi0/1", peers=())
        result = compare(documented, self.live)
        self.assertEqual(len(result.differences), 8)
        self.assertEqual(
            [(diff.where, diff.update_field, diff.update_value) for diff in result.updates],
            [
                ("Switch", "name", "LAB-SW"),
                ("GigabitEthernet0/2", "enabled", False),
                ("GigabitEthernet0/2", "description", "Spare"),
            ],
        )

    def test_removed_description(self) -> None:
        """A description that was removed on the switch is an update to an empty text."""
        documented = with_port(DOCUMENTED, "Gi0/3", description="Old")
        (update,) = compare(documented, self.live).updates
        self.assertEqual((update.update_field, update.update_value), ("description", ""))

    def test_description_that_netbox_refuses(self) -> None:
        """It is shown but not offered, so it cannot block the other updates."""
        for length, offered in ((200, True), (201, False)):
            with self.subTest(length=length):
                live = with_port(self.live, "GigabitEthernet0/3", description="x" * length)
                result = compare(replace(DOCUMENTED, hostname="OLD"), live)
                self.assertEqual(len(result.differences), 2)
                self.assertEqual(len(result.updates), 2 if offered else 1)

    def test_code(self) -> None:
        """The code is stable, and is another one after any change or on another switch."""

        def code(address: str = "192.0.2.10", **changes: str) -> str:
            documented = replace(DOCUMENTED, **{"hostname": "OLD", **changes})
            return compare(documented, self.live).code(address)

        others = {code(hostname="OLDER"), code(serial="OTHER"), code("192.0.2.11")}
        self.assertEqual(code(), code())
        self.assertEqual(len(others - {code()}), 3)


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
            self.peers(cdp="% CDP is not enabled"),
            (Peer("TOR-A.example.net", "Gi1/0", alias="GigabitEthernet1/0"),),
        )

    def test_second_device_over_lldp(self) -> None:
        lldp = OUTPUTS["show lldp neighbors detail"].replace("TOR-A", "TOR-B")
        self.assertEqual(len(self.peers(lldp=lldp)), 2)

    def test_server_port_over_lldp(self) -> None:
        """The interface name of a server is in the port ID or in the description."""
        lldp = OUTPUTS["show lldp neighbors detail"].replace("TOR-A.example.net", "srv01")
        lldp = lldp.replace("Description: GigabitEthernet1/0", "Description: eth0")
        eth0, eth1 = Peer("srv01", "eth0"), Peer("srv01", "eth1")
        for port_id, same in (
            ("Gi1/0", [True, False]),
            ("0200.0000.0101", [True, True]),  # only a MAC address: the device decides
            ("02:00:00:00:01:01", [True, True]),
        ):
            with self.subTest(port_id=port_id):
                text = lldp.replace("Port id: Gi1/0", f"Port id: {port_id}")
                (seen,) = self.peers(cdp="% CDP is not enabled", lldp=text)
                self.assertEqual([eth0.same_as(seen), eth1.same_as(seen)], same)
                self.assertFalse(Peer("srv02", "eth0").same_as(seen))

    def test_no_neighbors(self) -> None:
        """CDP is on and nobody answers: the documented switch is missing."""
        outputs = {
            "show cdp neighbors detail": "\nTotal cdp entries displayed : 0",
            "show lldp neighbors detail": "% LLDP is not enabled",
        }
        result = compare(DOCUMENTED, parse_switch({**OUTPUTS, **outputs}))
        self.assertEqual(
            [(line.where, line.switch) for line in result.differences],
            [("GigabitEthernet0/1", "no neighbor seen, the link is up")],
        )

    def test_both_off(self) -> None:
        """Without neighbors no cable was checked, and that is never "no difference"."""
        off = {
            "show cdp neighbors detail": "% CDP is not enabled",
            "show lldp neighbors detail": "% LLDP is not enabled",
        }
        result = compare(DOCUMENTED, parse_switch({**OUTPUTS, **off}))
        self.assertEqual([line.what for line in result.differences], ["Neighbors"])
        self.assertIn("1 cable could not be checked", to_text("Title", result))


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
            {1: "planned"},
        )
        self.assertEqual(
            device.ports,
            (
                Port(
                    "Gi0/1",
                    addresses=frozenset({"192.0.2.10/24"}),
                    peers=(TOR,),
                    cable_status="planned",
                ),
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
            mock.patch.dict(
                "os.environ",
                LAB_RANGE="192.0.2.1-192.0.2.20",
                SWITCH_USERNAME="user",
                SWITCH_PASSWORD="secret",
            ),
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

    def test_address_outside_the_lab(self) -> None:
        """The login is never sent to an address outside LAB_RANGE."""
        for address, expected in (
            ("192.0.2.20", 0),
            ("192.0.2.21", 2),
            ("198.51.100.1", 2),
            ("switch.example.net", 2),
        ):
            with self.subTest(address=address):
                read_switch = mock.Mock(return_value=OUTPUTS)
                code = self.exit_code(
                    read_netbox=mock.Mock(return_value=(DOCUMENTED, address)),
                    read_switch=read_switch,
                )
                self.assertEqual(code, expected)
                self.assertEqual(read_switch.called, expected == 0)

    def test_range_forms(self) -> None:
        """LAB_RANGE may be written short, and a missing or broken one refuses everything."""
        for spec, accepted in (("192.0.2.1-20", True), ("", False), ("lab", False)):
            with (
                self.subTest(spec=spec),
                contextlib.nullcontext() if accepted else self.assertRaises(DriftError),
            ):
                require_lab_address("192.0.2.10", spec)


class ScanTest(unittest.TestCase):
    """Which addresses are scanned, and what is learned before a login."""

    LAB = "192.0.2.1-192.0.2.20"

    def test_addresses_of_a_range(self) -> None:
        for spec, first, last, count in (
            ("192.0.2.1-192.0.2.20", 1, 20, 20),
            (" 192.0.2.8 - 9 ", 8, 9, 2),
            ("192.0.2.8/30", 8, 11, 4),
            ("192.0.2.9/30", 8, 11, 4),
            ("192.0.2.7", 7, 7, 1),
        ):
            with self.subTest(spec=spec):
                hosts = lab_addresses(spec, self.LAB)
                expected = (f"192.0.2.{first}", f"192.0.2.{last}", count)
                self.assertEqual((hosts[0], hosts[-1], len(hosts)), expected)

    def test_refused_ranges(self) -> None:
        for spec in (
            "192.0.2.0-5",
            "192.0.2.15-21",
            "192.0.2.0/24",
            "0.0.0.0/0",
            "198.51.100.1",
            "192.0.2.9-5",
            "192.0.2.5-",
            "192.0.2.1-300",
            "192.0.2.1,192.0.2.5",
            "",
        ):
            with self.subTest(spec=spec), self.assertRaises(DriftError):
                lab_addresses(spec, self.LAB)
        with self.assertRaisesRegex(DriftError, "more than 256"):
            lab_addresses("192.0.0.0/16", "192.0.0.0/8")

    def banner_of(self, answer: bytes, close: bool = True) -> str | None:
        """Return the banner of a local server that sends this answer."""
        with socket.create_server(("127.0.0.1", 0)) as server:
            done = threading.Event()

            def serve() -> None:
                connection, _ = server.accept()
                with connection:
                    connection.sendall(answer)
                    if not close:
                        done.wait(5)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                return ssh_banner("127.0.0.1", server.getsockname()[1], timeout=0.5)
            finally:
                done.set()
                thread.join()

    def test_banner(self) -> None:
        for answer, close, expected in (
            (b"SSH-2.0-Cisco-1.25\n", False, "SSH-2.0-Cisco-1.25"),
            (b"Welcome\r\nSSH-2.0-OpenSSH_10.2\r\n", False, "SSH-2.0-OpenSSH_10.2"),
            (b"220 mail server\r\n", True, ""),
            (b"", False, ""),
            (b"SSH-2.0-Cisco", True, ""),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(self.banner_of(answer, close), expected)

    def test_closed_port_and_no_answer(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        self.assertEqual(ssh_banner("127.0.0.1", port), "")
        with mock.patch("socket.create_connection", side_effect=TimeoutError):
            self.assertIsNone(ssh_banner("192.0.2.1"))

    def test_only_cisco_gets_the_login(self) -> None:
        for banner, expected in (
            ("SSH-2.0-Cisco-1.25", True),
            ("SSH-1.99-Cisco-1.25", True),
            ("SSH-2.0-OpenSSH_10.2 Cisco-1", False),
            ("", False),
            (None, False),
        ):
            with self.subTest(banner=banner):
                self.assertEqual(is_cisco(banner), expected)


class SwitchEnvTest(unittest.TestCase):
    """docker/switch_env.py reads .env by the same rules as the command line."""

    def test_forms_of_a_value(self) -> None:
        script = HERE.parents[1] / "docker" / "switch_env.py"
        for line, password in (
            ("SWITCH_PASSWORD=secret", "secret"),
            ("SWITCH_PASSWORD=secret  # lab", "secret"),
            ("SWITCH_PASSWORD=sec#ret   ", "sec#ret"),
            ("export SWITCH_PASSWORD='se$cret # x'", "se$cret # x"),
            ('SWITCH_PASSWORD = "sec\\"ret" # lab', 'sec"ret'),
            ("", ""),
        ):
            with self.subTest(line=line):
                result = subprocess.run(
                    [sys.executable, script],
                    input=f"SWITCH_USERNAME=user\n{line}\nLAB_RANGE=192.0.2.1-20\nOTHER=x\n",
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(
                    result.stdout,
                    f"SWITCH_USERNAME=user\nSWITCH_PASSWORD={password}\nLAB_RANGE=192.0.2.1-20\n",
                )


class CableStatusTest(unittest.TestCase):
    """The status of a cable path in NetBox."""

    def test_first_status_that_is_not_connected(self) -> None:
        settings = {"NETBOX_URL": "http://netbox.invalid", "NETBOX_TOKEN": "x"}
        with mock.patch.dict("os.environ", settings):
            netbox = check_switch_drift.NetBox()
        for statuses in (["connected", "planned"], ["planned"]):
            path = [[[], {"status": status}, []] for status in statuses]
            with mock.patch.object(netbox, "_get", return_value=path):
                self.assertEqual(netbox.cable_status(1), "planned")


if __name__ == "__main__":
    unittest.main()
