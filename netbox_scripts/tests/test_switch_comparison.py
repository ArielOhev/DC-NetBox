"""Tests of the Switch Comparison script. They need no switch.

They need a NetBox with the image of docker/netbox.sh and a database user that may
create a test database, so they are not part of scripts/verify.sh. On a separate copy:

    docker cp netbox_scripts <container>:/tmp/t
    docker cp discovery/tests/samples <container>:/tmp/t/samples
    docker exec -w /tmp/t/tests <container> /opt/netbox/venv/bin/python \
        /opt/netbox/netbox/manage.py test .
"""

import logging
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.models import ObjectChange, ObjectType
from dcim.models import Cable, Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.test import RequestFactory, TestCase
from extras.models import Tag
from ipam.models import IPAddress
from netbox.context_managers import event_tracking
from users.models import ObjectPermission, User
from utilities.exceptions import AbortScript

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import switch_comparison  # noqa: E402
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
ENVIRONMENT = {
    "SWITCH_USERNAME": "the-user",
    "SWITCH_PASSWORD": "the-secret",
    "LAB_RANGE": "192.0.2.1-20",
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
        cls.device.tags.add(Tag.objects.create(name="live", slug=switch_comparison.LIVE_TAG))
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
        self, update: str = "no", code: str = "", outputs: dict | Exception = OUTPUTS, **env: str
    ) -> tuple[str, str]:
        """Run the script like NetBox does. Returns the output and the job log."""
        request = RequestFactory().post("/")
        request.id = uuid.uuid4()
        # A new user object, because NetBox caches the permissions on it.
        request.user = User.objects.get(pk=self.user.pk)
        self.script = script = switch_comparison.SwitchComparison()
        script.request = request
        kind = "side_effect" if isinstance(outputs, Exception) else "return_value"
        answer = {kind: outputs}
        data = {"switch": self.device, "update": update, "code": code}
        with (
            mock.patch.dict("os.environ", {**ENVIRONMENT, **env}),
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

    def test_device_that_is_not_live_or_not_visible(self) -> None:
        """No login is sent for it."""
        ObjectPermission.objects.all().delete()
        with self.assertRaisesMessage(AbortScript, "not a live lab switch"):
            self.run_script()
        self.read_switch.assert_not_called()

    def test_address_outside_the_lab(self) -> None:
        """No login is sent to it."""
        with self.assertRaisesMessage(AbortScript, "outside the lab range"):
            self.run_script(LAB_RANGE="192.0.2.11-20")
        self.read_switch.assert_not_called()

    def test_failure_changes_nothing(self) -> None:
        """A failed login or unclear output is an error, and never "no difference"."""
        self.allow("change", Device, Interface)
        code = self.shown_code(self.run_script()[1])
        for outputs in (DriftError("no login."), {**OUTPUTS, "show version": "something else"}):
            with self.subTest(outputs=type(outputs)):
                with self.assertRaisesMessage(AbortScript, "Nothing was changed"):
                    self.run_script("yes", code, outputs)
                self.assert_unchanged()

    def test_name_that_netbox_refuses(self) -> None:
        """A name that another device has rolls back everything."""
        self.allow("change", Device, Interface)
        Device.objects.filter(name="TOR-A").update(name="LAB-SW")
        code = self.shown_code(self.run_script()[1])
        with self.assertRaisesMessage(AbortScript, "NetBox refused the update"):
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
