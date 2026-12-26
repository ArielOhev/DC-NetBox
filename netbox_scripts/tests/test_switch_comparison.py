"""Tests of the script Network Comparison. They need no switch.

They need a NetBox with the image of docker/netbox.sh and a database user that may
create a test database, so they are not part of scripts/verify.sh. On a separate copy:

    docker cp netbox_scripts <container>:/tmp/t
    docker cp discovery/tests/samples <container>:/tmp/t/samples
    docker exec -w /tmp/t/tests <container> /opt/netbox/venv/bin/python \
        /opt/netbox/netbox/manage.py test .
"""

import logging
import sys
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.models import ObjectChange, ObjectType
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import RequestFactory, TestCase
from ipam.models import IPAddress
from netbox.context_managers import event_tracking
from users.models import ObjectPermission, User
from utilities.exceptions import AbortScript

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import switch_comparison  # noqa: E402
from network_scan import Found  # noqa: E402
from switch_drift import COMMANDS, DriftError  # noqa: E402

# The saved output of discovery/tests: LAB-SW with four ports and Vlan10.
SAMPLES = next(
    path
    for path in (HERE.parent / "samples", HERE.parents[1] / "discovery" / "tests" / "samples")
    if path.is_dir()
)
OUTPUTS = {
    command: (SAMPLES / f"{command.replace(' ', '_')}.txt").read_text(encoding="utf-8")
    for command in COMMANDS
}
CISCO = Found(True, "SSH-2.0-Cisco-1.25")
LINUX = Found(True, "SSH-2.0-OpenSSH_10.2")
ENVIRONMENT = {
    "SWITCH_USERNAME": "the-user",
    "SWITCH_PASSWORD": "the-secret",
    "LAB_RANGE": "192.0.2.1-20",
    "SCAN_RANGE": "192.0.2.1-30",
}


class SwitchComparisonTest(TestCase):
    """The report, the approval and the update."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Document the switch of the samples with four differences."""
        logging.disable(logging.CRITICAL)
        cls.addClassCleanup(logging.disable, logging.NOTSET)
        site = Site.objects.create(name="Lab", slug="lab")
        role = DeviceRole.objects.create(name="Access Switch", slug="access-switch")
        cisco = Manufacturer.objects.create(name="Cisco", slug="cisco")
        model = DeviceType.objects.create(manufacturer=cisco, model="IOSv", slug="iosv")
        common = {"site": site, "role": role, "device_type": model}
        cls.device = Device.objects.create(name="OLD", serial="OTHER", **common)
        tor = Device.objects.create(name="TOR-A", **common)

        def port(device: Device, name: str, **fields: object) -> Interface:
            fields = {"type": "1000base-t", **fields}
            return Interface.objects.create(device=device, name=name, **fields)

        port(cls.device, "Gi0/0", description="Uplink")
        uplink = port(cls.device, "Gi0/1")
        cls.spare = port(cls.device, "Gi0/2", description="Old text")
        port(cls.device, "Gi0/3")
        vlan = port(cls.device, "Vlan10", type="virtual", description="Management")
        Cable(a_terminations=[uplink], b_terminations=[port(tor, "Gi1/0")]).save()
        for address in ("192.0.2.10/24", "198.51.100.10/24"):
            IPAddress.objects.create(address=address, assigned_object=vlan)
        cls.device.oob_ip = IPAddress.objects.get(address="192.0.2.10/24")
        cls.device.save()

        cls.user = User.objects.create_user(username="technician")
        cls.allow("view", Device, Interface)

    @classmethod
    def allow(cls, action: str, *models: type, **constraints: object) -> None:
        """Give the user a permission on some models, limited by the constraints."""
        permission = ObjectPermission.objects.create(
            name=action, actions=[action], constraints=constraints or None
        )
        permission.object_types.set(ObjectType.objects.get_for_model(model) for model in models)
        permission.users.add(cls.user)

    def run_script(
        self,
        update: str = "no",
        code: str = "",
        outputs: dict | Exception | Callable = OUTPUTS,
        addresses: str = "192.0.2.10",
        network: dict[str, Found] | None = None,
    ) -> tuple[str, str]:
        """Run the script like NetBox does. Returns the output and the job log.

        Without a network, every address of the range answers like a Cisco switch.
        """
        request = RequestFactory().post("/")
        request.id = uuid.uuid4()
        # A new user object, because NetBox caches the permissions on it.
        request.user = User.objects.get(pk=self.user.pk)
        self.script = script = switch_comparison.SwitchComparison()
        script.request = request
        kind = "return_value" if isinstance(outputs, dict) else "side_effect"
        answer = {kind: outputs}
        data = {"addresses": addresses, "update": update, "code": code}
        with (
            mock.patch.dict("os.environ", ENVIRONMENT),
            mock.patch.object(
                switch_comparison,
                "scan",
                side_effect=lambda hosts: {
                    host: CISCO if network is None else network.get(host, Found(False))
                    for host in hosts
                },
            ) as self.scan,
            mock.patch.object(switch_comparison, "read_switch", **answer) as self.read_switch,
            mock.patch.object(
                switch_comparison,
                "get_module_and_script",
                return_value=(None, SimpleNamespace(pk=1)),
            ),
            event_tracking(request),
            transaction.atomic(),
        ):
            output = script.run(data, True)
        return output, "\n".join(message["message"] for message in script.messages)

    def shown_code(self, log: str) -> str:
        """Return the code in the link of the report."""
        return log.split("code=")[1].split(")")[0]

    def assert_unchanged(self) -> None:
        """Check that NetBox still has the old values and no change was logged."""
        self.device.refresh_from_db()
        self.spare.refresh_from_db()
        self.assertEqual(self.device.name, "OLD")
        self.assertEqual((self.spare.enabled, self.spare.description), (True, "Old text"))
        self.assertFalse(ObjectChange.objects.exists())

    def assert_no_success(self) -> None:
        """Check that the log of a failed run does not claim an update."""
        self.assertNotIn("Updated", "".join(line["message"] for line in self.script.messages))

    def test_report_changes_nothing(self) -> None:
        """All differences are shown, and the question lists only the three safe ones."""
        self.allow("change", Device, Interface)
        output, log = self.run_script()
        self.assertIn("4 differences", output)
        report, question = log.split("**Update NetBox")
        self.assertIn("Serial number", report)
        self.assertNotIn("Serial number", question)
        self.assertEqual(question.count("→"), 3)
        self.assertIn("The other differences are not copied", question)
        self.assert_unchanged()

    def test_approved_update(self) -> None:
        """The three values are copied, and the change log names the user."""
        self.allow("change", Device, Interface)
        _, log = self.run_script()
        output, log = self.run_script("yes", self.shown_code(log))
        self.device.refresh_from_db()
        self.spare.refresh_from_db()
        self.assertEqual((self.device.name, self.device.serial), ("LAB-SW", "OTHER"))
        self.assertEqual((self.spare.enabled, self.spare.description), (False, "Spare"))
        self.assertIn("1 difference.", output)
        self.assertNotIn("**Update NetBox", log)

        changes = ObjectChange.objects.all()
        self.assertEqual({change.user for change in changes}, {self.user})
        types = ContentType.objects.get_for_models(Device, Interface)
        self.assertEqual(
            sorted(change.changed_object_type_id for change in changes),
            sorted(content_type.pk for content_type in types.values()),
        )
        device_change = changes.get(changed_object_type=types[Device])
        self.assertEqual(device_change.prechange_data["name"], "OLD")
        self.assertEqual(device_change.postchange_data["name"], "LAB-SW")

    def test_yes_without_report(self) -> None:
        """A yes without the code of the current report shows the report instead."""
        self.allow("change", Device, Interface)
        for code in ("", "000000000000"):
            with self.subTest(code=code):
                _, log = self.run_script("yes", code)
                self.assertIn("Nothing was updated", log)
                self.assertIn("**Update NetBox", log)
                self.assert_unchanged()

    def test_switch_changed_since_the_report(self) -> None:
        """What was not shown is not written."""
        self.allow("change", Device, Interface)
        code = self.shown_code(self.run_script()[1])
        version = OUTPUTS["show version"].replace("LAB-SW uptime", "NEWER uptime")
        _, log = self.run_script("yes", code, {**OUTPUTS, "show version": version})
        self.assertIn("Nothing was updated", log)
        self.assertIn("NEWER", log)
        self.assertNotEqual(self.shown_code(log), code)
        self.assert_unchanged()

    def test_netbox_changed_since_the_report(self) -> None:
        """The same for a change on the NetBox side, also in a field that is not copied."""
        self.allow("change", Device, Interface)
        code = self.shown_code(self.run_script()[1])
        Device.objects.filter(pk=self.device.pk).update(serial="ANOTHER")
        _, log = self.run_script("yes", code)
        self.assertIn("Nothing was updated", log)
        self.assert_unchanged()

    def test_permissions(self) -> None:
        """Without the permission for all changes, none of them is made."""
        code = self.shown_code(self.run_script()[1])
        with self.assertRaisesMessage(AbortScript, "You may not change"):
            self.run_script("yes", code)
        self.assert_unchanged()
        self.allow("change", Device)
        with self.assertRaisesMessage(AbortScript, "You may not change Gi0/2"):
            self.run_script("yes", code)
        self.assert_unchanged()

    def test_range_outside_the_lab(self) -> None:
        """Nothing is sent at all, also when only a part of the range is outside."""
        for addresses in ("192.0.2.1-31", "192.0.2.0/28", "192.0.2.31", "192.0.2.9-5", "lab", ""):
            with (
                self.subTest(addresses=addresses),
                self.assertRaisesMessage(AbortScript, "Not compared"),
            ):
                self.run_script(addresses=addresses)
            self.scan.assert_not_called()
            self.read_switch.assert_not_called()
        with self.assertRaisesMessage(AbortScript, "Allowed: 192.0.2.1-30. To change it"):
            self.run_script(addresses="192.0.2.1-31")

    def test_every_address_is_in_one_line(self) -> None:
        """Each kind of answer, and the login goes once, only to the Cisco switches."""
        for address in ("192.0.2.2/32", "192.0.2.4/24", "192.0.2.22/24"):
            IPAddress.objects.create(address=address)
        network = {
            "192.0.2.1": LINUX,
            "192.0.2.2": LINUX,
            "192.0.2.3": Found(True, ports=(9100,), name="PRINTER"),
            "192.0.2.5": CISCO,
            "192.0.2.6": CISCO,
            "192.0.2.10": CISCO,
            "192.0.2.21": CISCO,
            "192.0.2.22": CISCO,
        }

        def answer(host: str, *_: str) -> dict[str, str]:
            if host == "192.0.2.6":
                raise DriftError("no login.")
            return OUTPUTS

        output, log = self.run_script(outputs=answer, addresses="192.0.2.1-23", network=network)
        rows = {
            line.split("  ")[0]: line for line in output.split("\n\n\n")[0].splitlines()[4:-2]
        }
        expected = {
            "192.0.2.1": "nothing OpenSSH_10.2 not in NetBox: name unknown",
            "192.0.2.2": "address only OpenSSH_10.2 not compared: not a Cisco switch",
            "192.0.2.3": "nothing PRINTER, looks like a printer not in NetBox",
            "192.0.2.4": "address only no answer not reachable, not compared",
            "192.0.2.5": "nothing LAB-SW (IOSv, serial number 9TESTSERIAL) not in NetBox",
            "192.0.2.6": "nothing a Cisco switch name not read: no login.",
            "192.0.2.10": "OLD LAB-SW different name, 3 other differences",
            "192.0.2.21": "nothing a Cisco switch not in NetBox: no login outside LAB_RANGE",
            "192.0.2.22": "address only a Cisco switch not compared: no login outside LAB_RANGE",
            "192.0.2.7-192.0.2.9, 192.0.2.11-192.0.2.20, 192.0.2.23": "nothing no answer "
            "no answer",
        }
        self.assertEqual(
            {key: " ".join(row.split()[key.count(" ") + 1 :]) for key, row in rows.items()},
            expected,
        )
        self.assertEqual(next(iter(rows)), "192.0.2.10")
        self.assertEqual(
            sorted(call.args[0] for call in self.read_switch.call_args_list),
            ["192.0.2.10", "192.0.2.5", "192.0.2.6"],
        )
        self.assertEqual(log.count("**[Yes, update NetBox]"), 1)
        self.assertEqual(Device.objects.count(), 2)

    def test_documented_switch_that_does_not_answer(self) -> None:
        """It gets a warning of its own, unlike an address without a device."""
        IPAddress.objects.create(address="192.0.2.11/24")
        for found, reason in (
            (Found(False), "there is no answer"),
            (Found(True), "no answer over SSH"),
            (LINUX, "not a Cisco switch"),
        ):
            with self.subTest(reason=reason):
                network = {"192.0.2.10": found}
                _, log = self.run_script(addresses="192.0.2.10-11", network=network)
                self.assertIn(f"OLD (192.0.2.10) was not compared: {reason}", log)
                self.assertNotIn("(192.0.2.11)", log)
                self.assertIn("warning", [line["status"] for line in self.script.messages])

    def test_slow_switch(self) -> None:
        """It is listed as not read, and the others are still compared."""
        release = threading.Event()
        self.addCleanup(release.set)

        def answer(host: str, *_: str) -> dict[str, str]:
            if host == "192.0.2.11":
                release.wait(20)
            return OUTPUTS

        with mock.patch.object(switch_comparison, "READ_SECONDS", 2):
            output, _ = self.run_script(outputs=answer, addresses="192.0.2.10-11")
        self.assertIn("different name, 3 other differences", output)
        self.assertIn("name not read: It was not read within 2 seconds.", output)
        self.assertTrue(self.script.failed)

    def test_same_name(self) -> None:
        """A switch with the documented name is shown as such, not as identical."""
        Device.objects.filter(pk=self.device.pk).update(name="LAB-SW")
        self.assertIn("same name, 3 other differences", self.run_script()[0])

    def test_device_that_is_not_visible(self) -> None:
        """Its name is not shown, and it is not compared."""
        ObjectPermission.objects.all().delete()
        output, log = self.run_script()
        self.assertIn("something that you may not view", output)
        self.assertNotIn("LAB-SW", output + log)
        self.assertNotIn("9TESTSERIAL", output + log)
        self.read_switch.assert_not_called()
        self.assertNotIn("OLD", output + log)
        self.assertNotIn("code=", log)

    def test_address_of_two_devices(self) -> None:
        """It is not clear which one answers, so none is compared."""
        port = Interface.objects.get(device__name="TOR-A")
        IPAddress.objects.create(address="192.0.2.10/25", assigned_object=port)
        output, log = self.run_script()
        self.assertIn("OLD and TOR-A", output)
        self.assertIn("not compared", output)
        self.assertNotIn("code=", log)

    def test_address_that_is_not_for_management(self) -> None:
        """A device is found only by its management address."""
        Device.objects.filter(pk=self.device.pk).update(oob_ip=None)
        output, log = self.run_script()
        self.assertIn("not the management address", output)
        self.assertNotIn("code=", log)

    def test_approval_is_for_one_switch(self) -> None:
        """The code of one switch does not update another one with the same differences."""
        self.allow("change", Device, Interface)
        other = Device.objects.create(
            name="OTHER",
            site=self.device.site,
            role=self.device.role,
            device_type=self.device.device_type,
        )
        port = Interface.objects.create(device=other, name="Vlan10", type="virtual")
        ip = IPAddress.objects.create(address="192.0.2.11/24", assigned_object=port)
        other.oob_ip = ip
        other.save()
        _, log = self.run_script(addresses="192.0.2.10-11")
        self.assertEqual(log.count("**[Yes, update NetBox]"), 2)
        self.assertIn("addresses=192.0.2.10&update=yes", log)
        self.run_script("yes", self.shown_code(log), addresses="192.0.2.10-11")
        self.device.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((self.device.name, other.name), ("LAB-SW", "OTHER"))

    def test_name_of_another_device(self) -> None:
        """It is shown, but not offered."""
        self.allow("change", Device, Interface)
        Device.objects.filter(name="TOR-A").update(name="lab-sw")
        output, log = self.run_script()
        self.assertIn("LAB-SW (NetBox cannot take this name)", output)
        self.assertNotIn("Hostname", log.split("**Update NetBox")[1])
        self.run_script("yes", self.shown_code(log))
        self.device.refresh_from_db()
        self.spare.refresh_from_db()
        self.assertEqual((self.device.name, self.spare.description), ("OLD", "Spare"))

    def test_failure_changes_nothing(self) -> None:
        """A failed login or unclear output is an error, and never "no difference"."""
        self.allow("change", Device, Interface)
        code = self.shown_code(self.run_script()[1])
        unclear = {**OUTPUTS, "show version": "something else"}
        for outputs in (DriftError("no login."), KeyError("x"), unclear):
            with self.subTest(outputs=type(outputs)):
                output, log = self.run_script("yes", code, outputs)
                self.assertIn("name not read", output)
                self.assertNotIn("same name", output)
                self.assertIn("Nothing was updated", log)
                self.assertTrue(self.script.failed)
                self.assert_unchanged()

    def test_name_that_netbox_refuses(self) -> None:
        """A rule of NetBox about the name rolls back everything."""
        self.allow("change", Device, Interface)
        code = self.shown_code(self.run_script()[1])
        with (
            mock.patch.object(Device, "clean", side_effect=ValidationError("Bad name.")),
            self.assertRaisesMessage(AbortScript, "NetBox refused the update"),
        ):
            self.run_script("yes", code)
        self.assert_unchanged()
        self.assert_no_success()

    def test_permission_that_the_change_would_bypass(self) -> None:
        """The user may change ports only while they are enabled, so not shut one down."""
        self.allow("change", Device)
        self.allow("change", Interface, enabled=True)
        code = self.shown_code(self.run_script()[1])
        with self.assertRaisesMessage(AbortScript, "You may not change Gi0/2"):
            self.run_script("yes", code)
        self.assert_unchanged()
        self.assert_no_success()

    def test_long_description_does_not_block_the_rename(self) -> None:
        """IOS accepts a longer description than NetBox."""
        self.allow("change", Device, Interface)
        interfaces = OUTPUTS["show interfaces"].replace("Spare", "x" * 230)
        outputs = {**OUTPUTS, "show interfaces": interfaces}
        code = self.shown_code(self.run_script(outputs=outputs)[1])
        output, _ = self.run_script("yes", code, outputs)
        self.device.refresh_from_db()
        self.spare.refresh_from_db()
        self.assertEqual((self.device.name, self.spare.description), ("LAB-SW", "Old text"))
        self.assertIn("x" * 230, output)

    def test_planned_cable_behind_a_bridge(self) -> None:
        """Only the cable of the port itself counts, not one behind a bridged far end."""
        far = Interface.objects.get(device__name="TOR-A", name="Gi1/0")
        fields = {"device": far.device, "type": "1000base-t"}
        bridge = Interface.objects.create(name="br0", **fields)
        other = Interface.objects.create(name="Gi1/1", **fields)
        Cable(a_terminations=[bridge], b_terminations=[other], status="planned").save()
        Interface.objects.filter(pk=far.pk).update(bridge=bridge)
        output, _ = self.run_script()
        self.assertNotIn("planned", output)
        Cable.objects.get(terminations__interface=far).delete()
        near = Interface.objects.get(device=self.device, name="Gi0/1")
        far.refresh_from_db()
        Cable(a_terminations=[near], b_terminations=[far], status="planned").save()
        output, _ = self.run_script()
        self.assertIn("marked planned", output)

    def test_login_is_never_shown(self) -> None:
        """Neither the user name nor the password is in the output or the log."""
        output, log = self.run_script()
        for secret in ("the-user", "the-secret"):
            self.assertNotIn(secret, output + log)
