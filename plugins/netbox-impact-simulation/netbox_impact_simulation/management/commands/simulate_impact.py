"""Run a simulation from the command line and print it as JSON.

manage.py simulate_impact UPS-A B05-right-PDU
"""

import json
import time

from dcim.models import Device, Interface
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.test.utils import CaptureQueriesContext

from ...impact.engine import simulate
from ...report import EquipmentRow, build_network_report, build_power_report
from ...topology import load_topology


def _names(rows: list[EquipmentRow]) -> list[str]:
    """Return the device names of a table."""
    return [str(row.device) for row in rows]


def _port(interface: Interface) -> str:
    """Return one end of a link as device and port."""
    return f"{interface.device} {interface.name}"


class Command(BaseCommand):
    """Read-only; used by scripts/verify.sh to check the live data."""

    help = "Simulate the failure of one or more devices and print the impact as JSON"

    def add_arguments(self, parser: CommandParser) -> None:
        """Take the names of the failed devices."""
        parser.add_argument("devices", nargs="+", metavar="DEVICE")

    def handle(self, *args: object, **options: object) -> None:
        """Run the same code as the tab, and measure it."""
        names = set(options["devices"])
        matches = Device.objects.filter(name__in=names).values_list("name", "pk")
        found = dict(matches)
        if len(matches) > len(found):
            raise CommandError("More than one device has one of these names")
        if missing := names - found.keys():
            raise CommandError(f"No such device: {', '.join(sorted(missing))}")

        started = time.perf_counter()
        with CaptureQueriesContext(connection) as queries:
            topology = load_topology()
            impact = simulate(topology, found.values())
            report = build_power_report(impact, topology.power, Device.objects.all())
            network = build_network_report(impact, Device.objects.all(), Interface.objects.all())
        seconds = time.perf_counter() - started

        result = {
            "failed": [str(device) for device in report.failed],
            "path_unpowered": [str(device) for device in report.path_unpowered],
            "down": _names(report.down),
            "children_down": _names(report.children_down),
            "lost_redundancy": _names(report.lost_redundancy),
            "children_lost_redundancy": _names(report.children_lost_redundancy),
            "loads_kw": {
                str(row.device): [round(row.before_kw, 3), round(row.after_kw, 3)]
                for row in report.loads
            },
            "links_down": [
                [_port(row.near), _port(row.far) if row.far else None] for row in network.links_down
            ],
            "isolated": [str(row.device) for row in network.isolated],
            "reduced": {
                str(row.device): [row.links.before, row.links.after] for row in network.reduced
            },
            "open_paths": [_port(row.interface) for row in network.open_paths],
            "queries": len(queries),
            "seconds": round(seconds, 3),
        }
        self.stdout.write(json.dumps(result, indent=2))
