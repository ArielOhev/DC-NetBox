"""Tests of the tab against a real database. Run them in a NetBox container:

manage.py test netbox_impact_simulation
"""

from collections.abc import Mapping
from unittest.mock import patch

from core.models import ObjectType
from dcim.models import (
    Cable,
    Device,
    DeviceBay,
    FrontPort,
    Interface,
    PortMapping,
    PowerFeed,
    PowerOutlet,
    PowerPanel,
    PowerPort,
    Rack,
    RearPort,
    Site,
)
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from users.models import ObjectPermission
from utilities.testing import TestCase, create_test_device

from netbox_impact_simulation.impact.engine import simulate
from netbox_impact_simulation.report import build_network_report, build_power_report
from netbox_impact_simulation.screen import build_diagram_view
from netbox_impact_simulation.topology import load_topology

PERMISSIONS = (
    "dcim.view_cable",
    "dcim.view_device",
    "dcim.view_frontport",
    "dcim.view_interface",
    "dcim.view_powerfeed",
    "dcim.view_poweroutlet",
    "dcim.view_powerport",
    "dcim.view_rearport",
)


class SimulateImpactViewTest(TestCase):
    """Two PDUs on their own feeds, one server on both, one console on A."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Build and cable the devices."""
        cls.pdus = {side: create_test_device(f"PDU-{side}") for side in "AB"}
        cls.panel = PowerPanel.objects.create(site=Site.objects.first(), name="Panel")
        for side, pdu in cls.pdus.items():
            inlet = PowerPort.objects.create(device=pdu, name="Input")
            feed = PowerFeed.objects.create(power_panel=cls.panel, name=f"Feed-{side}")
            Cable(a_terminations=[feed], b_terminations=[inlet]).save()
        cls.server = cls.add_equipment("server", cls.pdus)
        cls.console = cls.add_equipment("console", {"A": cls.pdus["A"]})
        cls.blade = create_test_device("blade")
        # Set directly: the parent/child roles of the device types do not matter here.
        bay = DeviceBay(device=cls.server, name="Bay 1", installed_device=cls.blade)
        DeviceBay.objects.bulk_create([bay])

    @classmethod
    def add_equipment(cls, name: str, pdus: Mapping[str, Device]) -> Device:
        """Create a device with one 500 W power supply on each given PDU."""
        device = create_test_device(name)
        for side, pdu in pdus.items():
            outlet = PowerOutlet.objects.create(
                device=pdu, name=f"to {name}", power_port=pdu.powerports.first()
            )
            port = PowerPort.objects.create(device=device, name=f"PSU-{side}", allocated_draw=500)
            # From either end, as cables in NetBox go both ways.
            ends = ([port], [outlet]) if side == "A" else ([outlet], [port])
            Cable(a_terminations=ends[0], b_terminations=ends[1]).save()
        return device

    def url(self, device: Device) -> str:
        """Return the address of the tab."""
        return reverse("dcim:device_simulate_impact", args=[device.pk])

    def allow_only_devices(self, constraints: dict[str, object]) -> None:
        """Give all permissions, but only for the devices that match."""
        self.add_permissions(*(p for p in PERMISSIONS if p != "dcim.view_device"))
        permission = ObjectPermission.objects.create(
            name="some devices", actions=["view"], constraints=constraints
        )
        permission.object_types.add(ObjectType.objects.get_for_model(Device))
        permission.users.add(self.user)

    def test_result(self) -> None:
        """The page shows the right devices, loads and blades."""
        self.add_permissions(*PERMISSIONS)
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertHttpStatus(response, 200)
        power = response.context["power"]
        self.assertEqual([row.device for row in power.down], [self.console])
        self.assertEqual([row.device for row in power.lost_redundancy], [self.server])
        self.assertEqual(power.lost_redundancy[0].still_fed_by, [self.pdus["B"]])
        self.assertEqual([row.device for row in power.children_lost_redundancy], [self.blade])
        self.assertEqual([(r.before_kw, r.after_kw) for r in power.loads], [(0.5, 1.0)])
        self.assertEqual(power.hidden, 0)

    def test_diagram(self) -> None:
        """The diagram shows both sides, with the devices between them."""
        self.add_permissions(*PERMISSIONS)
        response = self.client.get(self.url(self.pdus["A"]))
        diagram = response.context["diagram"]
        self.assertFalse(diagram.by_rack)
        self.assertEqual((diagram.top.bar.label, diagram.top.bar.state), ("PDU-A", "failed"))
        self.assertEqual((diagram.bottom.bar.label, diagram.bottom.bar.state), ("PDU-B", "on"))
        # The panel is only named for a user who may view it.
        self.assertEqual([node.label for node in diagram.top.sources], ["Power"])
        self.assertNotContains(response, "Panel<")
        self.add_permissions("dcim.view_powerpanel")
        diagram = self.client.get(self.url(self.pdus["A"])).context["diagram"]
        self.assertEqual([node.label for node in diagram.top.sources], ["Panel"])
        boxes = {b.label: (b.state, b.top, b.bottom, b.note) for b in diagram.boxes}
        self.assertEqual(
            boxes,
            {
                "console": ("down", "off", "none", ""),
                "server": ("risk", "off", "on", "+ 1 blade"),
            },
        )
        self.assertContains(response, "1 device goes down")
        self.assertContains(response, "1 keeps running without backup")

    def test_diagram_by_rack(self) -> None:
        """With several racks each box is a rack, and a failed PDU is named in it."""
        self.add_permissions(*PERMISSIONS)
        busway = create_test_device("Busway")
        inlet = PowerPort.objects.create(device=busway, name="Input")
        feed = PowerFeed.objects.create(power_panel=self.panel, name="Feed-C")
        Cable(a_terminations=[feed], b_terminations=[inlet]).save()
        site = Site.objects.first()
        for name in ("R1", "R2"):
            rack = Rack.objects.create(site=site, name=name)
            pdu = create_test_device(f"{name}-PDU", rack=rack)
            port = PowerPort.objects.create(device=pdu, name="Input")
            tap = PowerOutlet.objects.create(device=busway, name=name, power_port=inlet)
            Cable(a_terminations=[tap], b_terminations=[port]).save()
            self.pdus[name] = pdu
            device = self.add_equipment(f"{name}-server", {name: pdu})
            Device.objects.filter(pk=device.pk).update(rack=rack)

        diagram = self.client.get(self.url(busway)).context["diagram"]
        self.assertTrue(diagram.by_rack)
        self.assertIsNone(diagram.bottom)
        boxes = {b.label: (b.state, b.down, b.note, b.top) for b in diagram.boxes}
        self.assertEqual(
            boxes,
            {
                "R1": ("down", "1 down", "", "off"),
                "R2": ("down", "1 down", "", "off"),
                "No rack": ("ok", "", "Direct feed", "none"),
            },
        )
        failed = {"also_failed": [self.pdus["R2"].pk]}
        diagram = self.client.get(self.url(self.pdus["R1"]), failed).context["diagram"]
        self.assertEqual([b.failed for b in diagram.boxes], ["PDU failed", "PDU failed", ""])
        self.assertEqual(diagram.top.bar.state, "on")

    def test_additional_failure(self) -> None:
        """A second device from the form joins the same simulation."""
        self.add_permissions(*PERMISSIONS)
        response = self.client.get(self.url(self.pdus["A"]), {"also_failed": [self.pdus["B"].pk]})
        power = response.context["power"]
        self.assertEqual({row.device for row in power.down}, {self.console, self.server})
        self.assertEqual([row.device for row in power.children_down], [self.blade])

    def test_invalid_additional_failure(self) -> None:
        """A device that the user may not view is refused, with a message and no result."""
        self.allow_only_devices({"name__startswith": "PDU"})
        response = self.client.get(self.url(self.pdus["A"]), {"also_failed": [self.server.pk]})
        self.assertHttpStatus(response, 200)
        self.assertNotIn("power", response.context)

    def test_missing_permission(self) -> None:
        """Every model behind the result is required."""
        for missing in PERMISSIONS:
            with self.subTest(missing=missing):
                ObjectPermission.objects.all().delete()
                self.add_permissions(*(p for p in PERMISSIONS if p != missing))
                self.assertHttpStatus(self.client.get(self.url(self.pdus["A"])), 403)

    def test_hidden_devices(self) -> None:
        """Devices outside the user's permission are counted but never named."""
        self.allow_only_devices({"name__startswith": "PDU"})
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context["power"].hidden, 3)
        for device in (self.server, self.console, self.blade):
            self.assertNotContains(response, f">{device.name}<")
        self.assertContains(response, "The result is incomplete")
        self.assertNotContains(response, "No equipment goes down")
        self.assertHttpStatus(self.client.get(self.url(self.server)), 404)

    def test_hidden_chassis(self) -> None:
        """A blade that the user may view does not reveal the name of its chassis."""
        self.allow_only_devices({"name__in": ["PDU-A", "blade"]})
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertContains(response, ">blade<")
        self.assertNotContains(response, ">server<")
        self.assertEqual(response.context["power"].down_text, "")
        self.assertContains(response, "1 blade keeps running without backup")
        self.assertContains(response, "More may be affected")

    def test_transfer_switch(self) -> None:
        """A transfer switch that loses one input is named, though its equipment runs on."""
        self.add_permissions(*PERMISSIONS)
        self.add_equipment("ats", self.pdus)
        ats = Device.objects.get(name="ats")
        self.add_equipment("router", {"C": ats})
        # The outlets of a transfer switch get their power from either input.
        PowerOutlet.objects.filter(device=ats).update(power_port=None)
        Device.objects.filter(pk__in=[self.console.pk, self.server.pk]).update(status="offline")
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertEqual(response.context["power"].path_lost_redundancy, [ats])
        self.assertContains(response, "No equipment goes down")
        self.assertContains(response, "Running on fewer power inputs")
        self.assertContains(response, "Lost a power input, still running")
        self.assertContains(response, "imp-sum risk")

    def test_unpowered_pdu(self) -> None:
        """A PDU that feeds nothing is listed when it loses its power."""
        self.add_permissions(*PERMISSIONS)
        self.add_equipment("strip", {"A": self.pdus["A"]})
        strip = Device.objects.get(name="strip")
        PowerOutlet.objects.create(device=strip, name="1", power_port=strip.powerports.first())
        Device.objects.filter(pk__in=[self.console.pk, self.server.pk]).update(status="offline")
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertEqual(response.context["power"].path_unpowered, [strip])
        self.assertContains(response, "1 UPS, busway or PDU device without power")
        self.assertContains(response, "<td>No power</td>")

    def test_failed_device_without_feed(self) -> None:
        """The page says that the result is unknown, not that nothing is affected."""
        self.add_permissions(*PERMISSIONS)
        PowerFeed.objects.update(status="offline")
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertContains(response, "No active power feed was found")
        self.assertNotContains(response, "No other device is affected")
        self.assertNotContains(response, "No equipment goes down")
        self.assertContains(response, "The result is incomplete")
        self.assertContains(response, "imp-sum risk")
        self.assertIsNone(response.context["diagram"])

    def test_unchecked_loads(self) -> None:
        """Without a capacity the page does not claim that there is no overload."""
        self.add_permissions(*PERMISSIONS)
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertEqual(response.context["power"].unchecked_loads, 1)
        self.assertContains(response, "could not be checked")

    def test_overload_warning(self) -> None:
        """The surviving PDU is flagged above 80% of its capacity."""
        self.add_permissions(*PERMISSIONS)
        capacity = {self.pdus["B"].device_type.slug: 1.2}
        with patch.dict(settings.PLUGINS_CONFIG["netbox_impact_simulation"], capacity_kw=capacity):
            power = self.client.get(self.url(self.pdus["A"])).context["power"]
            page = self.client.get(self.url(self.pdus["A"]))
        self.assertEqual([row.device for row in power.warnings], [self.pdus["B"]])
        self.assertEqual(page.context["diagram"].bottom.bar.state, "over")
        # 1.0 of 1.2 kW is above the safe load, but a breaker does not trip on it.
        self.assertContains(page, "above the safe load at 83%")
        self.assertNotContains(page, "If its breaker trips")
        self.assertEqual(power.unchecked_loads, 0)

    def test_overloaded_sole_supply(self) -> None:
        """The page warns about the breaker when nothing else feeds the equipment."""
        self.add_permissions(*PERMISSIONS)
        capacity = {self.pdus["B"].device_type.slug: 0.8}
        with patch.dict(settings.PLUGINS_CONFIG["netbox_impact_simulation"], capacity_kw=capacity):
            response = self.client.get(self.url(self.pdus["A"]))
        self.assertContains(response, "overloaded at 125%")
        self.assertContains(response, "If its breaker trips")

    def test_offline_pdu(self) -> None:
        """A PDU with status offline is not a second feed."""
        Device.objects.filter(pk=self.pdus["B"].pk).update(status="offline")
        impact = simulate(load_topology(), [self.pdus["A"].pk])
        self.assertIn(self.server.pk, impact.power.down)

    def test_command_with_duplicate_name(self) -> None:
        """The command refuses to guess between two devices of the same name."""
        other_site = Site.objects.create(name="Other", slug="other")
        Device.objects.filter(pk=self.console.pk).update(name="PDU-A", site=other_site)
        with self.assertRaisesMessage(CommandError, "More than one device"):
            call_command("simulate_impact", "PDU-A")

    def test_tab_only_where_something_can_fail(self) -> None:
        """The tab is offered on a PDU, and does not exist on a device without ports."""
        self.add_permissions(*PERMISSIONS)
        self.assertContains(self.client.get(self.pdus["A"].get_absolute_url()), "Simulate Impact")
        page = self.client.get(self.blade.get_absolute_url())
        self.assertNotContains(page, "Simulate Impact")
        self.assertHttpStatus(self.client.get(self.url(self.blade)), 404)

    def test_read_only(self) -> None:
        """The tab has no POST."""
        self.add_permissions(*PERMISSIONS)
        self.assertHttpStatus(self.client.post(self.url(self.pdus["A"])), 405)

    def test_inactive_feed(self) -> None:
        """Only an active feed supplies power."""
        PowerFeed.objects.filter(name="Feed-B").update(status="failed")
        impact = simulate(load_topology(), [self.pdus["A"].pk])
        self.assertIn(self.server.pk, impact.power.down)

    def test_queries_do_not_grow(self) -> None:
        """Ten times more equipment takes the same number of queries."""

        def count() -> int:
            """Simulate PDU-A and return the number of queries."""
            with CaptureQueriesContext(connection) as queries:
                topology = load_topology()
                impact = simulate(topology, [self.pdus["A"].pk])
                report = build_power_report(impact, topology.power, Device.objects.all())
                diagram = build_diagram_view(
                    impact, topology.power, Device.objects.all(), PowerFeed.objects.all()
                )
                self.assertIsNotNone(diagram)
                for row in report.lost_redundancy:
                    str((row.device, row.device.role, row.device.rack, row.device.device_type))
            return len(queries)

        few = count()
        for number in range(10):
            self.add_equipment(f"extra-{number}", self.pdus)
        self.assertEqual(count(), few)


class SimulateImpactNetworkTest(TestCase):
    """Three switches: 1 and 2 through two panels, 2 and 3 with a direct cable."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Build and cable the devices."""
        cls.switches = [create_test_device(f"switch-{number}") for number in (1, 2, 3)]
        cls.panels = [create_test_device(f"panel-{number}") for number in (1, 2)]
        fronts, rears = [], []
        for panel in cls.panels:
            rear = RearPort.objects.create(device=panel, name="Rear", type="mpo", positions=2)
            front = FrontPort.objects.create(device=panel, name="Front", type="lc")
            PortMapping.objects.create(
                device=panel,
                front_port=front,
                front_port_position=1,
                rear_port=rear,
                rear_port_position=1,
            )
            fronts.append(front)
            rears.append(rear)
        cls.cable(cls.port(0, "Uplink"), fronts[0])
        cls.cable(rears[0], rears[1])
        cls.cable(fronts[1], cls.port(1, "Uplink"))
        cls.direct = cls.cable(cls.port(1, "Direct"), cls.port(2, "Direct"))

    @staticmethod
    def cable(a: object, b: object) -> Cable:
        """Connect two ports."""
        cable = Cable(a_terminations=[a], b_terminations=[b])
        cable.save()
        return cable

    @classmethod
    def port(cls, switch: int, name: str, **fields: object) -> Interface:
        """Create an interface on one of the switches."""
        return Interface.objects.create(
            device=cls.switches[switch], name=name, type="10gbase-x-sfpp", **fields
        )

    def simulate(self, device: Device) -> object:
        """Open the tab and return its response."""
        response = self.client.get(reverse("dcim:device_simulate_impact", args=[device.pk]))
        self.assertHttpStatus(response, 200)
        return response

    def rows(self, device: Device) -> list[tuple[str, str]]:
        """Return the names of both ends of every fallen link."""
        network = self.simulate(device).context["network"]
        return [(row.near.device.name, row.far.device.name) for row in network.links_down]

    def test_panel(self) -> None:
        """The link through the panel is found once, with its real ends."""
        self.add_permissions(*PERMISSIONS)
        response = self.simulate(self.panels[0])
        network = response.context["network"]
        [row] = network.links_down
        self.assertEqual((row.near.device, row.far.device), (self.switches[0], self.switches[1]))
        self.assertEqual(row.through, self.panels)
        self.assertEqual(row.causes, [self.panels[0]])
        self.assertEqual([r.device for r in network.isolated], [self.switches[0]])
        self.assertEqual([r.device for r in network.last_link], [self.switches[1]])
        self.assertContains(response, "1 network link goes down")
        self.assertIsNone(response.context["diagram"])
        self.assertNotContains(response, "Running without backup")

    def test_failed_side_comes_first(self) -> None:
        """Links are listed from the failed switch, with the panels in that order."""
        self.add_permissions(*PERMISSIONS)
        self.assertEqual(
            self.rows(self.switches[1]), [("switch-2", "switch-3"), ("switch-2", "switch-1")]
        )
        network = self.simulate(self.switches[1]).context["network"]
        self.assertEqual(network.links_down[1].through, self.panels[::-1])

    def test_planned_cable_and_disabled_port(self) -> None:
        """Neither of them carries a link."""
        self.add_permissions(*PERMISSIONS)
        self.direct.status = "planned"
        self.direct.save()
        Interface.objects.filter(device=self.switches[0]).update(enabled=False)
        response = self.simulate(self.switches[1])
        self.assertTrue(response.context["network"].is_empty)
        self.assertContains(response, "No link goes down")

    def test_incomplete_cabling(self) -> None:
        """A port that is cabled only up to a panel is listed, but not as a link."""
        self.add_permissions(*PERMISSIONS)
        front = FrontPort.objects.create(device=self.panels[0], name="Front 2", type="lc")
        self.cable(self.port(2, "Lonely"), front)
        network = self.simulate(self.panels[0]).context["network"]
        self.assertEqual([row.interface.name for row in network.open_paths], ["Lonely"])
        self.assertEqual(len(network.links_down), 1)

    def test_hidden(self) -> None:
        """A link with a hidden device or port is counted, and nothing on it is named."""
        self.add_permissions(*(p for p in PERMISSIONS if p != "dcim.view_device"))
        permission = ObjectPermission.objects.create(
            name="some devices", actions=["view"], constraints={"name__in": ["switch-2"]}
        )
        permission.object_types.add(ObjectType.objects.get_for_model(Device))
        permission.users.add(self.user)
        response = self.simulate(self.switches[1])
        network = response.context["network"]
        self.assertEqual((network.links_down, network.hidden_links), ([], 2))
        self.assertEqual(network.hidden_devices, 2)
        self.assertFalse(network.is_empty)
        self.assertContains(response, "The result is incomplete")
        self.assertNotContains(response, "0 network links")
        self.assertNotContains(response, "No equipment goes down")
        for name in ("switch-1", "switch-3", "panel-1", "panel-2"):
            self.assertNotContains(response, f">{name}<")

    def test_queries_do_not_grow(self) -> None:
        """Ten times more links take the same number of queries, page included."""
        self.add_permissions(*PERMISSIONS)

        def count() -> int:
            """Load, simulate and render every row."""
            with CaptureQueriesContext(connection) as queries:
                impact = simulate(load_topology(), [self.switches[1].pk])
                report = build_network_report(impact, Device.objects.all(), Interface.objects.all())
                for row in report.links_down:
                    str((row.near, row.far, row.near.device, row.far.device, row.through))
            return len(queries)

        few = count()
        for number in range(10):
            self.cable(self.port(1, f"More {number}"), self.port(2, f"More {number}"))
        self.assertEqual(count(), few)
