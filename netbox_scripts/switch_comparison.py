"""NetBox custom script: compare a live switch with NetBox, and update NetBox after a yes.

- The first run only reports. It lists every difference and gives a link to approve them.
- The link opens the same form with "Yes" chosen and the code of that report. Running it
  copies the hostname, the port descriptions and the port states from the switch to NetBox.
  When anything changed since the report, nothing is written and the new report is shown.
- Everything else (serial number, model, addresses, ports, cables) stays with a person.

Nothing is ever changed on the switch: it gets only show commands. Runs inside
netbox-worker, which has the login of the switch (docker/netbox.sh writes it to
env/switch.env) and the modules of discovery/ (docker/Dockerfile-Plugins).
"""

import os
from urllib.parse import urlencode

from dcim.models import Cable, Device, Interface
from django.core.exceptions import ValidationError
from django.urls import reverse
from extras.scripts import ChoiceVar, ObjectVar, Script, StringVar, get_module_and_script
from switch_drift import (
    CONNECTED,
    DriftError,
    Peer,
    Port,
    Result,
    canonical,
    compare,
    escape,
    parse_switch,
    to_markdown,
    to_text,
)
from switch_drift import Device as SwitchFacts
from switch_ssh import read_switch, require_lab_address
from utilities.exceptions import AbortScript

# Tag of the devices that were discovered live. All other switches exist only in NetBox.
LIVE_TAG = "diode-discovered"


def setting(name: str) -> str:
    """Return a variable of netbox-worker, or stop without showing any value."""
    value = os.environ.get(name, "")
    if not value:
        raise AbortScript(f"{name} is not set in netbox-worker. Nothing was compared.")
    return value


def cable_status(interface: Interface) -> str:
    """Return the status of the first cable on the way that is not installed."""
    # An active path has only installed cables. trace() must not run for it, because it
    # goes on through a bridged far end into cables that belong to another path.
    if interface.path is None or interface.path.is_active:
        return CONNECTED
    for _, links, _ in interface.trace():
        for link in links:
            if isinstance(link, Cable) and link.status != CONNECTED:
                return link.status
    return CONNECTED


def documented_port(interface: Interface) -> Port:
    """Return one port as NetBox documents it, like build_netbox does from the API."""
    ends = [end for end in interface.connected_endpoints if getattr(end, "device", None)]
    nearest = [f"{end.device} {end.name}" for end in interface.link_peers if hasattr(end, "device")]
    return Port(
        name=interface.name,
        enabled=interface.enabled,
        description=interface.description,
        addresses=frozenset(
            str(ip.address) for ip in interface.ip_addresses.all() if ip.address.version == 4
        ),
        peers=tuple(Peer(end.device.name or "", end.name, end.device.role.slug) for end in ends),
        marked_connected=interface.mark_connected,
        open_cable=(
            ", ".join(sorted(nearest)) or "an open end" if interface.cable and not ends else ""
        ),
        cable_status=cable_status(interface) if ends else CONNECTED,
    )


class SwitchComparison(Script):
    """Report what changed on a switch, and copy approved changes to NetBox."""

    class Meta:
        """Form settings. "Commit" is ticked, because the first run writes nothing anyway."""

        name = "Switch Comparison"
        description = (
            "Shows what changed on a live switch without being documented. "
            "The first run only reports, and then asks whether to update NetBox."
        )
        commit_default = True
        scheduling_enabled = False
        job_timeout = 120
        field_order = ("switch", "update", "code")

    switch = ObjectVar(
        model=Device,
        label="Switch",
        query_params={"tag": LIVE_TAG},
        description="Switches that are running in the lab",
    )
    update = ChoiceVar(
        label="Update NetBox?",
        choices=(
            ("no", "No, only show the differences"),
            ("yes", "Yes, update NetBox to match the switch"),
        ),
        default="no",
        description="Nothing is ever changed on the switch",
    )
    code = StringVar(
        label="Report code",
        required=False,
        max_length=12,
        description='Filled in by the link in the report. "Yes" works only with it.',
    )

    def run(self, data: dict, commit: bool) -> str:
        """Entry point called by NetBox; returns the text of the Output tab."""
        # Without "Commit changes" NetBox rolls everything back after the run.
        self._done = "Updated in NetBox" if commit else "Dry run, would be updated in NetBox"
        try:
            return self._run(data["switch"], data["update"] == "yes", data.get("code") or "")
        except DriftError as err:
            raise AbortScript(f"Not compared: {err} Nothing was changed.") from err
        except ValidationError as err:
            reasons = " ".join(err.messages)
            raise AbortScript(f"NetBox refused the update: {reasons} Nothing was changed.") from err

    def _run(self, device: Device, wants_update: bool, code: str) -> str:
        """Compare, and update only what the approved report showed."""
        # The form only filters the drop-down, so check the device again.
        visible = Device.objects.restrict(self.request.user, "view").filter(tags__slug=LIVE_TAG)
        if not visible.filter(pk=device.pk).exists():
            raise AbortScript("This device is not a live lab switch, or you may not view it.")

        address = device.oob_ip or device.primary_ip
        if address is None:
            raise AbortScript(f"{device} has no management address in NetBox.")
        host = str(address.address.ip)
        require_lab_address(host, setting("LAB_RANGE"))
        outputs = read_switch(host, setting("SWITCH_USERNAME"), setting("SWITCH_PASSWORD"))
        live = parse_switch(outputs)

        # Locked until the script ends, so nobody changes them between check and update.
        device = Device.objects.select_for_update(of=("self",)).get(pk=device.pk)
        result = compare(self._documented(device), live)
        title = f"{device.name} ({host}) compared with NetBox"

        if wants_update and result.updates and code == result.code(host):
            self._update(device, result)
            result = compare(self._documented(device), live)
            title = f"{device.name} ({host}) compared with NetBox, after the update"
        elif wants_update:
            self.log_warning(
                "**Nothing was updated.** The approved report does not match the differences that "
                "exist now, so something changed since, or there was no report. This is the new one:"
                if result.updates
                else "**Nothing was updated.** There is nothing to copy from the switch."
            )

        self._show(device, result, host)
        return to_text(title, result)

    def _documented(self, device: Device) -> SwitchFacts:
        """Return the NetBox side."""
        return SwitchFacts(
            hostname=device.name or "",
            serial=device.serial,
            model=device.device_type.model,
            ports=tuple(documented_port(interface) for interface in self._interfaces(device)),
        )

    def _interfaces(self, device: Device) -> list[Interface]:
        """Return the interfaces, locked and always in the same order."""
        locked = Interface.objects.select_for_update(of=("self",))
        return list(locked.filter(device=device).order_by("pk"))

    def _show(self, device: Device, result: Result, host: str) -> None:
        """Log the report, and the question when NetBox can be updated."""
        log = self.log_warning if result.differences else self.log_success
        log(to_markdown("", result), obj=device)
        if not result.updates:
            return

        _, script = get_module_and_script(self.module, self.class_name)
        query = {"switch": device.pk, "update": "yes", "code": result.code(host)}
        link = f"{reverse('extras:script', args=[script.pk])}?{urlencode(query)}"
        lines = [
            f"- {escape(diff.where)}, {diff.what}: {escape(diff.netbox)} → {escape(diff.switch)}"
            for diff in result.updates
        ]
        if len(result.updates) < len(result.differences):
            lines.append("\nThe other differences are not copied. A person has to check them.")
        self.log_info(
            "**Update NetBox to match the switch?** This will change:\n\n"
            + "\n".join(lines)
            + f"\n\n**[Yes, update NetBox]({link})** (then press Run Script). "
            "If the switch is the wrong side, do nothing here and fix the switch.",
            obj=device,
        )

    def _update(self, device: Device, result: Result) -> None:
        """Copy the approved differences to NetBox, all of them or none."""
        interfaces: dict[str, Interface] = {}
        for interface in self._interfaces(device):
            interfaces.setdefault(canonical(interface.name), interface)

        changed: dict[Device | Interface, list[str]] = {}
        for diff in result.updates:
            target = device if diff.update_field == "name" else interfaces[canonical(diff.where)]
            if target not in changed:
                self._require_change_permission(target)
                target.snapshot()  # the change log shows the old values from here
                changed[target] = []
            setattr(target, diff.update_field, diff.update_value)
            changed[target].append(f"{diff.what}: {escape(diff.netbox)} → {escape(diff.switch)}")

        for target in changed:
            target.full_clean()
        for target in changed:
            target._changelog_message = "Switch Comparison: copied from the live switch"
            target.save()
            # Again, because a permission can depend on the values that were just changed.
            self._require_change_permission(target)
        # Logged only now: an error above rolls back everything, but not the log.
        for target, lines in changed.items():
            self.log_success(f"{self._done}. " + ", ".join(lines), obj=target)

    def _require_change_permission(self, target: Device | Interface) -> None:
        """Scripts run without the permissions of the user, so they are checked here."""
        allowed = type(target).objects.restrict(self.request.user, "change")
        if not allowed.filter(pk=target.pk).exists():
            raise AbortScript(f"You may not change {target} in NetBox. Nothing was changed.")
