"""Tests of the tab against a real database. Run them in a NetBox container:

manage.py test netbox_impact_simulation
"""

from core.models import ObjectType
from dcim.models import (
    Cable,
    Device,
    DeviceBay,
    PowerFeed,
    PowerOutlet,
    PowerPanel,
    PowerPort,
    Site,
)
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from users.models import ObjectPermission
from utilities.testing import TestCase, create_test_device

from netbox_impact_simulation.impact.engine import simulate
from netbox_impact_simulation.report import build_power_report
from netbox_impact_simulation.topology import load_topology

PERMISSIONS = (
    "dcim.view_cable",
    "dcim.view_device",
    "dcim.view_powerfeed",
    "dcim.view_poweroutlet",
    "dcim.view_powerport",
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
        cls.server = cls.add_equipment("server", "AB")
        cls.console = cls.add_equipment("console", "A")
        cls.blade = create_test_device("blade")
        # Set directly: the parent/child roles of the device types do not matter here.
        bay = DeviceBay(device=cls.server, name="Bay 1", installed_device=cls.blade)
        DeviceBay.objects.bulk_create([bay])

    @classmethod
    def add_equipment(cls, name: str, sides: str) -> Device:
        """Create a device with one 500 W power supply on each given side."""
        device = create_test_device(name)
        for side in sides:
            pdu = cls.pdus[side]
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

    def test_additional_failure(self) -> None:
        """A second device from the form joins the same simulation."""
        self.add_permissions(*PERMISSIONS)
        response = self.client.get(self.url(self.pdus["A"]), {"also_failed": [self.pdus["B"].pk]})
        power = response.context["power"]
        self.assertEqual({row.device for row in power.down}, {self.console, self.server})
        self.assertEqual([row.device for row in power.children_down], [self.blade])

    def test_invalid_additional_failure(self) -> None:
        """A device without outlets is refused, with a message and no result."""
        self.add_permissions(*PERMISSIONS)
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
        self.add_permissions(*(p for p in PERMISSIONS if p != "dcim.view_device"))
        permission = ObjectPermission.objects.create(
            name="only PDUs", actions=["view"], constraints={"name__startswith": "PDU"}
        )
        permission.object_types.add(ObjectType.objects.get_for_model(Device))
        permission.users.add(self.user)
        response = self.client.get(self.url(self.pdus["A"]))
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context["power"].hidden, 3)
        for device in (self.server, self.console, self.blade):
            self.assertNotContains(response, f">{device.name}<")
        self.assertHttpStatus(self.client.get(self.url(self.server)), 404)

    def test_tab_only_on_power_path_devices(self) -> None:
        """The tab is offered on a PDU, and does not exist on a server."""
        self.add_permissions(*PERMISSIONS)
        self.assertContains(self.client.get(self.pdus["A"].get_absolute_url()), "Simulate Impact")
        page = self.client.get(self.server.get_absolute_url())
        self.assertNotContains(page, "Simulate Impact")
        self.assertHttpStatus(self.client.get(self.url(self.server)), 404)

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
                impact = simulate(load_topology(), [self.pdus["A"].pk])
                report = build_power_report(impact, Device.objects.all())
                for row in report.lost_redundancy:
                    str((row.device, row.device.role, row.device.rack, row.device.device_type))
            return len(queries)

        few = count()
        for number in range(10):
            self.add_equipment(f"extra-{number}", "AB")
        self.assertEqual(count(), few)
