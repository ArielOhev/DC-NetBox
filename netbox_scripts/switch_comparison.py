"""NetBox custom script "Network Comparison": scan an address range, compare it with NetBox.

- The first run only reports: what answers in the range, under which name, and what is
  different from NetBox. Every switch with a difference gets its own link to approve it.
- The link opens the same form for that switch, with "Yes" chosen and the code of its report.
  Running it copies the hostname, the port descriptions and the port states from the switch to
  NetBox. When anything changed since the report, nothing is written and the new report is shown.
- Everything else (serial number, model, addresses, ports, cables, unknown devices) stays with
  a person.

Nothing is ever changed on a switch: it gets only show commands. What may be scanned is
SCAN_RANGE of .env. The login is sent only to addresses that are also inside LAB_RANGE, and
only when the SSH banner is of a Cisco switch. Runs inside netbox-worker, which has the login
(docker/netbox.sh writes it to env/switch.env) and the modules of discovery/
(docker/Dockerfile-Plugins).
"""

import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from ipaddress import IPv4Address
from urllib.parse import urlencode

from dcim.models import Cable, Device, Interface
from django.core.exceptions import ValidationError
from django.urls import reverse
from extras.scripts import ChoiceVar, Script, StringVar, get_module_and_script
from ipam.models import IPAddress
from network_scan import addresses_in, scan
from switch_drift import (
    CONNECTED,
    SCAN_HEADERS,
    DriftError,
    Peer,
    Port,
    Result,
    canonical,
    compare,
    escape,
    markdown_table,
    parse_switch,
    summary,
    text_table,
    to_markdown,
    to_text,
)
from switch_drift import Device as SwitchFacts
from switch_ssh import in_lab, read_switch
from utilities.exceptions import AbortScript

# Switches that are read at the same time.
LOGINS = 8

# Seconds for reading all switches together. With the scan before it, this stays below
# job_timeout, because a job that is stopped there loses its whole report.
READ_SECONDS = 120


@dataclass(frozen=True)
class Documented:
    """What NetBox has at one address."""

    # For the report.
    text: str
    # The device to compare: the only one with this address, which is its management address.
    device: Device | None = None
    # Whether a device should answer there. Not for an address that is only written down.
    expected: bool = True
    # Whether the user may view all of it.
    visible: bool = True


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


def documented_at(hosts: Sequence[str], user: object) -> dict[str, Documented]:
    """Return what NetBox has at each address. An address that it does not have is left out."""
    owners: dict[str, list[object]] = {}
    management: dict[str, set[int]] = {}
    for ip in IPAddress.objects.filter(address__net_in=list(hosts)).order_by("pk"):
        host = str(ip.address.ip)
        management.setdefault(host, set()).add(ip.pk)
        found = owners.setdefault(host, [])
        port = ip.assigned_object
        owner = getattr(port, "parent_object", port)
        if owner is not None and owner not in found:
            found.append(owner)

    documented = {}
    for host, found in owners.items():
        if not found:
            documented[host] = Documented("address only", expected=False)
        elif not all(
            type(owner).objects.restrict(user, "view").filter(pk=owner.pk).exists()
            for owner in found
        ):
            documented[host] = Documented("something that you may not view", visible=False)
        else:
            device = found[0] if len(found) == 1 and isinstance(found[0], Device) else None
            if device and not management[host] & {device.oob_ip_id, device.primary_ip4_id}:
                device = None
            documented[host] = Documented(" and ".join(str(owner) for owner in found), device)
    return documented


def ranges(hosts: Sequence[str]) -> str:
    """Return sorted addresses in a short form: 192.168.1.82-192.168.1.98."""
    runs: list[list[IPv4Address]] = []
    for address in map(IPv4Address, hosts):
        if runs and address == runs[-1][-1] + 1:
            runs[-1].append(address)
        else:
            runs.append([address])
    return ", ".join(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs)


class SwitchComparison(Script):
    """Report what is different on the network, and copy approved changes to NetBox.

    The class and the file keep their old name, because NetBox finds the address and the
    past results of the script by them.
    """

    class Meta:
        """Form settings. "Commit" is ticked, because the first run writes nothing anyway."""

        name = "Network Comparison"
        description = (
            "Scans an address range, says what is there, and shows what is different from "
            "NetBox: names, ports and cables of the switches, and unknown devices. "
            "The first run only reports, and then asks whether to update NetBox."
        )
        commit_default = True
        scheduling_enabled = False
        job_timeout = 300
        field_order = ("addresses", "update", "code")

    addresses = StringVar(
        label="Address range",
        default=os.environ.get("LAB_RANGE", ""),
        max_length=40,
        description=(
            "First and last address (192.168.1.80-192.168.1.99), a network (192.168.1.80/28) or "
            f"one address. Allowed: {os.environ.get('SCAN_RANGE') or 'SCAN_RANGE of .env'}."
        ),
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
            return self._run(data["addresses"], data["update"] == "yes", data.get("code") or "")
        except DriftError as err:
            raise AbortScript(f"Not compared: {err} Nothing was changed.") from err
        except ValidationError as err:
            reasons = " ".join(err.messages)
            raise AbortScript(f"NetBox refused the update: {reasons} Nothing was changed.") from err

    def _run(self, addresses: str, wants_update: bool, code: str) -> str:
        """Scan and compare, and update only the switch whose report was approved."""
        lab = setting("LAB_RANGE")
        hosts = addresses_in(addresses, setting("SCAN_RANGE"))
        network = scan(hosts)
        documented = documented_at(hosts, self.request.user)
        # The switches are read before anything in NetBox is locked.
        switches = self._read(
            [
                host
                for host in hosts
                if network[host].is_cisco
                and in_lab(host, lab)
                and (host not in documented or documented[host].visible)
            ]
        )

        rows: list[tuple[str, str, str, str]] = []
        silent: list[str] = []
        compared: list[tuple[str, Device, Result]] = []
        updated = False
        for host in hosts:
            known, found, live = documented.get(host), network[host], switches.get(host)
            if known is None and not found.exists:
                silent.append(host)
                continue
            in_netbox = known.text if known else "nothing"
            if known and not known.visible:
                # Nothing of the live side either, because it would show the same names.
                status = "in use" if found.exists else "no answer"
                rows.append((host, in_netbox, status, "not compared: no permission"))
                continue
            if isinstance(live, SwitchFacts) and known and known.device:
                # Locked until the script ends, so nobody changes it between check and update.
                locked = Device.objects.select_for_update(of=("self",))
                device = locked.get(pk=known.device.pk)
                result = self._compare(device, live)
                if wants_update and result.updates and code == result.code(host):
                    self._update(device, result)
                    result, updated = self._compare(device, live), True
                compared.append((host, device, result))
                rows.append((host, device.name or "", live.hostname, summary(result)))
            elif isinstance(live, SwitchFacts):
                name = f"{live.hostname} ({live.model}, serial number {live.serial})"
                reason = "this is not the management address of exactly one device"
                why = f"not compared: {reason}" if known else "not in NetBox"
                self._warn_missing(host, known, reason)
                rows.append((host, in_netbox, name, why))
            elif isinstance(live, DriftError):
                self.log_failure(f"{host} was not compared: {escape(str(live))}")
                rows.append((host, in_netbox, "a Cisco switch", f"name not read: {live}"))
            elif not found.exists:
                self._warn_missing(host, known, "there is no answer")
                rows.append((host, in_netbox, "no answer", "not reachable, not compared"))
            else:
                name = "a Cisco switch" if found.is_cisco else str(found)
                if found.is_cisco:
                    reason = "no login outside LAB_RANGE"
                elif known:
                    reason = "not a Cisco switch" if found.banner else "no answer over SSH"
                else:
                    reason = "" if found.name else "name unknown"
                why = "not compared" if known else "not in NetBox"
                self._warn_missing(host, known, reason)
                rows.append((host, in_netbox, name, ": ".join(filter(None, (why, reason)))))

        if wants_update and not updated:
            self.log_warning(
                "**Nothing was updated.** The approved report does not match the differences that "
                "exist now, so something changed since, or there was no report. This is the new one:"
            )
        # NetBox cuts a long log message, so the switches that are different come first.
        different = {host for host, _, result in compared if result.differences}
        rows.sort(key=lambda row: row[0] not in different)
        if silent:
            rows.append((ranges(silent), "nothing", "no answer", "no answer"))
        return self._report(addresses, rows, compared)

    def _warn_missing(self, host: str, known: Documented | None, reason: str) -> None:
        """Log a device of NetBox that was not compared, so the job does not look clean."""
        if known and known.expected:
            name = escape(known.text)
            self.log_warning(f"{name} ({host}) was not compared: {reason}.", obj=known.device)

    def _read(self, hosts: list[str]) -> dict[str, SwitchFacts | DriftError]:
        """Read the switches at the same time. One that fails does not stop the others."""
        if not hosts:
            return {}
        username, password = setting("SWITCH_USERNAME"), setting("SWITCH_PASSWORD")

        def read(host: str) -> SwitchFacts | DriftError:
            try:
                return parse_switch(read_switch(host, username, password))
            except DriftError as err:
                return err
            except Exception as err:  # an unexpected answer must not stop the other switches
                return DriftError(f"Unexpected error ({type(err).__name__}).")

        # Not a "with" block, because that would wait for a switch that hangs.
        pool = ThreadPoolExecutor(max_workers=LOGINS)
        futures = {host: pool.submit(read, host) for host in hosts}
        wait(futures.values(), timeout=READ_SECONDS)
        late = DriftError(f"It was not read within {READ_SECONDS} seconds.")
        answers = {
            host: future.result() if future.done() else late for host, future in futures.items()
        }
        pool.shutdown(wait=False, cancel_futures=True)
        return answers

    def _report(
        self,
        addresses: str,
        rows: list[tuple[str, str, str, str]],
        compared: list[tuple[str, Device, Result]],
    ) -> str:
        """Log the list of addresses and then every difference. Returns the same as text."""
        different = sum(1 for _, _, result in compared if result.differences)
        title = f"Scan of {addresses}"
        counts = f"Switches compared with NetBox: {len(compared)}. Different: {different}."
        table = markdown_table(SCAN_HEADERS, rows)
        heading = f"**{escape(title)}.** {counts} The full list is under Output."
        self.log_info("\n".join([heading, "", *table]))
        parts = ["\n".join([title, "", *text_table(SCAN_HEADERS, rows), "", counts])]
        for host, device, result in compared:
            self._show(device, result, host)
            parts.append(to_text(f"{device.name} ({host}) compared with NetBox", result))
        return "\n\n\n".join(parts)

    def _compare(self, device: Device, live: SwitchFacts) -> Result:
        """Compare, but do not offer a name that NetBox already uses for another device.

        The report does not say why, because the user may not be allowed to view that device.
        """
        result = compare(self._documented(device), live)
        others = Device.objects.filter(name__iexact=live.hostname).exclude(pk=device.pk)
        if others.exists():
            result.differences = [
                replace(
                    diff,
                    switch=f"{diff.switch} (NetBox cannot take this name)",
                    update_field="",
                    update_value="",
                )
                if diff.what == "Hostname"
                else diff
                for diff in result.differences
            ]
        return result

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
        # Only this address, so the approval does not wait for a scan of the whole range.
        query = {"addresses": host, "update": "yes", "code": result.code(host)}
        link = f"{reverse('extras:script', args=[script.pk])}?{urlencode(query)}"
        lines = [
            f"- {escape(diff.where)}, {diff.what}: {escape(diff.netbox)} → {escape(diff.switch)}"
            for diff in result.updates
        ]
        if len(result.updates) < len(result.differences):
            lines.append("\nThe other differences are not copied. A person has to check them.")
        self.log_info(
            f"**Update NetBox to match the switch at {host}?** This will change:\n\n"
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
            target._changelog_message = f"{self.name}: copied from the live switch"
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
