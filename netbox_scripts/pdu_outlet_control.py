"""NetBox custom scripts: switch APC rack PDU outlets over SNMP v2c.

- PDU Outlet Control: one outlet, chosen by PDU and outlet number or name.
- Server Power Control: the outlet that feeds one chosen PSU of a server, found
  by following its power cable in NetBox. Opened by the Power button on a
  server page (scripts/create_server_power_links.py).

Without "Commit changes" they only read the outlet and report what would
happen. With it, they read the state, send one SNMP SET, then read again until
the change is confirmed or the wait runs out.

Runs inside netbox-worker, which needs pysnmp (docker/plugin-requirements.txt)
and the PDU_SNMP_COMMUNITY variable (docker/netbox-docker/env/netbox.env).

For the NetBox UI only: the form turns the chosen devices into objects. The REST
API passes plain ids, which these scripts do not handle.
"""

import asyncio
import os
import time
from enum import IntEnum

from dcim.choices import LinkStatusChoices
from dcim.models import Device, PowerOutlet, PowerPort
from extras.scripts import ChoiceVar, ObjectVar, Script, StringVar
from pysnmp.error import PySnmpError
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    Udp6TransportTarget,
    UdpTransportTarget,
    get_cmd,
    set_cmd,
    walk_cmd,
)
from pysnmp.proto.rfc1902 import Integer32
from pysnmp.proto.rfc1905 import EndOfMibView, NoSuchInstance, NoSuchObject
from utilities.exceptions import AbortScript

# Devices must have this role slug: it keeps UPS and busway devices, which
# also have power outlets, out of reach of the script.
PDU_ROLE = "pdu"

# Role slug of the devices that Server Power Control may switch.
SERVER_ROLE = "rack-server"

# The community is a credential, so it comes from the environment and is never
# written to the code, the log or an error message.
COMMUNITY_ENV = "PDU_SNMP_COMMUNITY"

# Standard SNMP agent port.
SNMP_PORT = 161

# Per-request timeout in seconds. Reads are retried; a SET never is, because a
# lost reply would otherwise make the PDU reboot an outlet twice.
SNMP_TIMEOUT = 3
READ_RETRIES = 2

# APC PowerNet-MIB, rPDU2 outlet columns; the outlet number is appended.
OID_REBOOT_DURATION = "1.3.6.1.4.1.318.1.1.26.9.2.1.1.7"
OID_NAME = "1.3.6.1.4.1.318.1.1.26.9.2.3.1.3"
OID_STATE = "1.3.6.1.4.1.318.1.1.26.9.2.3.1.5"
OID_COMMAND = "1.3.6.1.4.1.318.1.1.26.9.2.4.1.5"

# How long to wait for the outlet to reach the wanted state, and how often to
# look. A reboot also gets the off time that is configured on the PDU.
CONFIRM_SECONDS = 15
POLL_SECONDS = 0.5

# Upper limit for the configured off time we are willing to wait for, so the
# job always ends well before its own timeout.
MAX_REBOOT_SECONDS = 60


class OutletState(IntEnum):
    """Outlet state as read from the PDU. Not the same numbers as a command."""

    OFF = 1
    ON = 2


class OutletCommand(IntEnum):
    """Value written to the PDU. Not the same numbers as a state."""

    ON = 1
    OFF = 2
    REBOOT = 3


# Form value -> SNMP command.
COMMANDS = {
    "on": OutletCommand.ON,
    "off": OutletCommand.OFF,
    "reboot": OutletCommand.REBOOT,
}

# State the outlet must end in after each command.
EXPECTED_STATE = {
    OutletCommand.ON: OutletState.ON,
    OutletCommand.OFF: OutletState.OFF,
    OutletCommand.REBOOT: OutletState.ON,
}


class SnmpError(Exception):
    """An SNMP request failed; the message is safe to show in the job log."""


class SnmpNoReplyError(SnmpError):
    """The PDU did not answer, so the result of the request is unknown."""


class PduClient:
    """Blocking SNMP v2c access to one PDU, since NetBox scripts are not async."""

    def __init__(self, host: str, community: str) -> None:
        """Remember the target; no traffic is sent until the first request."""
        self._host = host
        self._community = community

    def get(self, oid: str) -> object | None:
        """Return the value of one OID, or None when the PDU does not have it."""
        value = asyncio.run(self._request(oid))
        if isinstance(value, NoSuchInstance | NoSuchObject | EndOfMibView):
            return None
        return value

    def set_integer(self, oid: str, value: int) -> None:
        """Write one integer, in a single attempt."""
        asyncio.run(self._request(oid, Integer32(value)))

    def walk(self, oid: str) -> dict[int, str]:
        """Return one table column as {outlet number: text}."""
        return asyncio.run(self._walk(oid))

    async def _target(self, retries: int) -> UdpTransportTarget | Udp6TransportTarget:
        """Build the IPv4 or IPv6 transport for this PDU."""
        transport = Udp6TransportTarget if ":" in self._host else UdpTransportTarget
        return await transport.create(
            (self._host, SNMP_PORT), timeout=SNMP_TIMEOUT, retries=retries
        )

    def _check(self, indication: object, status: object, answer: tuple) -> None:
        """Raise SnmpError if the reply reports a timeout or an SNMP error."""
        if indication:
            raise SnmpNoReplyError(f"no valid SNMP answer from {self._host}: {indication}")
        if status:
            text = status.prettyPrint() if hasattr(status, "prettyPrint") else status
            raise SnmpError(f"{self._host} rejected the SNMP request: {text}")
        if not answer:
            raise SnmpError(f"{self._host} sent an empty SNMP answer")

    async def _request(self, oid: str, value: Integer32 | None = None) -> object:
        """Send one GET, or one SET when a value is given."""
        engine = SnmpEngine()
        try:
            command = get_cmd if value is None else set_cmd
            binding = (
                ObjectType(ObjectIdentity(oid))
                if value is None
                else ObjectType(ObjectIdentity(oid), value)
            )
            indication, status, _, answer = await command(
                engine,
                CommunityData(self._community, mpModel=1),
                await self._target(READ_RETRIES if value is None else 0),
                ContextData(),
                binding,
                lookupMib=False,
            )
            self._check(indication, status, answer)
            return answer[0][1]
        except PySnmpError as err:
            raise SnmpError(f"SNMP request to {self._host} failed") from err
        finally:
            engine.close_dispatcher()

    async def _walk(self, oid: str) -> dict[int, str]:
        """Read every row below one column OID."""
        engine = SnmpEngine()
        rows: dict[int, str] = {}
        try:
            async for indication, status, _, answer in walk_cmd(
                engine,
                CommunityData(self._community, mpModel=1),
                await self._target(READ_RETRIES),
                ContextData(),
                ObjectType(ObjectIdentity(oid)),
                lookupMib=False,
                lexicographicMode=False,
            ):
                self._check(indication, status, answer)
                name, value = answer[0]
                rows[int(str(name).rsplit(".", 1)[1])] = value.prettyPrint()
            return rows
        except PySnmpError as err:
            raise SnmpError(f"SNMP request to {self._host} failed") from err
        finally:
            engine.close_dispatcher()


class OutletSwitchMixin:
    """Steps shared by both scripts.

    Not a Script subclass, because NetBox would list it as a script of its own.
    """

    def run(self, data: dict, commit: bool) -> str:
        """Entry point called by NetBox; returns the text of the Output tab."""
        # Tells an SNMP failure before the command from one after it.
        self._command_sent = False
        try:
            return self._run(data, commit)
        except SnmpError as err:
            outcome = (
                "The command was sent, but its result is NOT confirmed."
                if self._command_sent
                else "No command was sent."
            )
            raise AbortScript(f"{err}. {outcome}") from err

    def _connect(self, pdu: Device) -> PduClient:
        """Check the device and settings, and return a client for its IP."""
        # The form only filters the drop-down, so check the device again.
        if pdu.role.slug != PDU_ROLE:
            raise AbortScript(f"{pdu.name} does not have the PDU role. No command was sent.")
        # Management addresses in this lab are normally stored as the OOB IP.
        address = pdu.primary_ip or pdu.oob_ip
        if address is None:
            raise AbortScript(
                f"{pdu.name} has no primary or OOB IP in NetBox. No command was sent."
            )
        community = os.environ.get(COMMUNITY_ENV, "")
        if not community:
            raise AbortScript(f"{COMMUNITY_ENV} is not set in netbox-worker. No command was sent.")
        host = str(address.address.ip)
        kind = "primary" if pdu.primary_ip else "OOB"
        self.log_info(f"Using {kind} IP {host}", obj=pdu)
        return PduClient(host, community)

    def _find_outlet(self, client: PduClient, wanted: str) -> tuple[int, str]:
        """Resolve a number or a name to one existing outlet on the PDU."""
        names = client.walk(OID_NAME)
        if not names:
            raise AbortScript("The PDU reports no switchable outlets. No command was sent.")
        if wanted.isascii() and wanted.isdigit():
            matches = [int(wanted)] if int(wanted) in names else []
        else:
            matches = [n for n, name in names.items() if name.lower() == wanted.lower()]
        if not matches:
            raise AbortScript(
                f"Outlet '{wanted}' does not exist on the PDU "
                f"(it has outlets {min(names)}-{max(names)}). No command was sent."
            )
        if len(matches) > 1:
            raise AbortScript(
                f"Name '{wanted}' matches outlets {matches}; use a number. No command was sent."
            )
        return matches[0], names[matches[0]]

    def _read_state(self, client: PduClient, number: int) -> OutletState:
        """Read one outlet state, refusing values we do not understand."""
        value = client.get(f"{OID_STATE}.{number}")
        try:
            return OutletState(int(value))
        except (TypeError, ValueError) as err:
            raise SnmpError(f"outlet {number} returned an unknown state: {value}") from err

    def _reboot_seconds(self, client: PduClient, number: int) -> int:
        """Return how long the PDU keeps this outlet off during a reboot."""
        value = client.get(f"{OID_REBOOT_DURATION}.{number}")
        seconds = 0 if value is None else int(value)
        if seconds > MAX_REBOOT_SECONDS:
            raise AbortScript(
                f"Outlet {number} is set to stay off for {seconds}s in a reboot, more than "
                f"the {MAX_REBOOT_SECONDS}s this script can wait for. No command was sent."
            )
        return seconds

    def _wait_for(
        self, client: PduClient, number: int, command: OutletCommand, wait: int
    ) -> tuple[OutletState, bool]:
        """Poll until the command is confirmed or time runs out.

        Returns the last state and whether OFF was seen. A reboot starts and
        ends ON, so seeing OFF in between is the only proof that it happened.
        """
        deadline = time.monotonic() + wait
        seen_off = False
        while True:
            state = self._read_state(client, number)
            seen_off = seen_off or state is OutletState.OFF
            done = state is EXPECTED_STATE[command] and (
                command is not OutletCommand.REBOOT or seen_off
            )
            if done or time.monotonic() >= deadline:
                return state, seen_off
            time.sleep(POLL_SECONDS)

    def _switch(self, pdu: Device, outlet: str, command: OutletCommand, commit: bool) -> str:
        """Validate everything first, so an invalid request sends no command."""
        client = self._connect(pdu)
        number, name = self._find_outlet(client, outlet)
        target = f"{pdu.name} outlet {number} ({name})"

        before = self._read_state(client, number)
        self.log_info(f"State before: {before.name}", obj=pdu)
        expected = EXPECTED_STATE[command]

        if not commit:
            if command is OutletCommand.REBOOT:
                plan = f"would be rebooted (now {before.name}, ends {expected.name})"
            elif before is expected:
                plan = f"is already {before.name}, nothing would change"
            else:
                plan = f"would change from {before.name} to {expected.name}"
            self.log_info(f"DRY RUN: {target} {plan}. No command was sent.", obj=pdu)
            return f"DRY RUN: {target} {plan}"

        # The off time is read before the SET, so a failure here sends nothing.
        wait = CONFIRM_SECONDS
        if command is OutletCommand.REBOOT:
            wait += self._reboot_seconds(client, number)

        self.log_info(f"Sending {command.name} to {target}", obj=pdu)
        self._command_sent = True
        try:
            client.set_integer(f"{OID_COMMAND}.{number}", command.value)
        except SnmpNoReplyError as err:
            # The PDU may still have acted on it, so the state decides.
            self.log_warning(f"The command was not acknowledged: {err}", obj=pdu)

        after, seen_off = self._wait_for(client, number, command, wait)
        self.log_info(f"State after: {after.name}", obj=pdu)
        return self._report(pdu, target, command, before, after, seen_off)

    def _report(
        self,
        pdu: Device,
        target: str,
        command: OutletCommand,
        before: OutletState,
        after: OutletState,
        seen_off: bool,
    ) -> str:
        """Log the verdict; an unconfirmed command makes the job fail."""
        if after is not EXPECTED_STATE[command]:
            raise AbortScript(
                f"{target} did NOT reach {EXPECTED_STATE[command].name} after "
                f"{command.name}; it is {after.name}."
            )
        if command is OutletCommand.REBOOT:
            if not seen_off:
                raise AbortScript(f"{target} was never seen OFF, so the reboot is NOT confirmed.")
            result = f"{target} rebooted: {before.name} -> OFF -> ON"
        elif before is after:
            result = f"{target} was already {after.name}; nothing changed"
            self.log_warning(result, obj=pdu)
            return result
        else:
            result = f"{target} changed: {before.name} -> {after.name}"
        self.log_success(result, obj=pdu)
        return result


class PDUOutletControl(OutletSwitchMixin, Script):
    """Turn one PDU outlet on or off, or reboot it, and verify the result."""

    class Meta:
        """Form settings. Commit starts unticked so a plain run is a dry run."""

        name = "PDU Outlet Control"
        description = (
            "Turns an APC PDU outlet on or off, or reboots it, over SNMP. "
            "Dry run unless 'Commit changes' is ticked."
        )
        commit_default = False
        scheduling_enabled = False
        job_timeout = 180
        field_order = ("pdu", "outlet", "action")

    pdu = ObjectVar(
        model=Device,
        label="PDU",
        query_params={"role": PDU_ROLE},
        description="Devices with the PDU role. The device needs a primary or OOB IP.",
    )
    outlet = StringVar(
        label="Outlet",
        max_length=64,
        description="Outlet number (e.g. 5), or its exact name on the PDU",
    )
    action = ChoiceVar(
        label="Action",
        choices=(("on", "On"), ("off", "Off"), ("reboot", "Reboot")),
    )

    def _run(self, data: dict, commit: bool) -> str:
        """Switch the outlet exactly as chosen in the form."""
        return self._switch(data["pdu"], data["outlet"].strip(), COMMANDS[data["action"]], commit)


class ServerPowerControl(OutletSwitchMixin, Script):
    """Switch the one outlet that feeds the chosen PSU of a server."""

    class Meta:
        """Form settings. Commit starts unticked so a plain run is a dry run."""

        name = "Server Power Control"
        description = (
            "Finds the PDU outlet that feeds one PSU of a server from its power cable, and "
            "turns it on or off. Off cuts the power without shutting down the OS. "
            "Dry run unless 'Commit changes' is ticked."
        )
        commit_default = False
        scheduling_enabled = False
        job_timeout = 180
        field_order = ("server", "psu", "action")

    server = ObjectVar(
        model=Device,
        label="Server",
        query_params={"role": SERVER_ROLE},
        description="The server to switch",
    )
    psu = ObjectVar(
        model=PowerPort,
        label="Power supply",
        query_params={"device_id": "$server"},
        description="Only this PSU is switched. It must be cabled to a device with the PDU role.",
    )
    action = ChoiceVar(label="Action", choices=(("on", "On"), ("off", "Off")))

    def _run(self, data: dict, commit: bool) -> str:
        """Find the outlet of the chosen PSU and switch only that one."""
        server, psu = data["server"], data["psu"]
        if server.role.slug != SERVER_ROLE:
            raise AbortScript(f"{server.name} is not a rack server. No command was sent.")
        # The form only filters the drop-down, so check the PSU again.
        if psu.device != server:
            raise AbortScript(f"{psu.name} does not belong to {server.name}. No command was sent.")

        outlet = self._trace_outlet(server, psu)
        self.log_info(f"{psu.name} is fed by {outlet.device.name} outlet {outlet.name}", obj=server)
        others = [port.name for port in server.powerports.all() if port != psu]
        if others:
            self.log_info(f"Not touched: {', '.join(others)}", obj=server)

        result = self._switch(outlet.device, outlet.name, COMMANDS[data["action"]], commit)
        return f"{server.name} {psu.name}: {result}"

    def _trace_outlet(self, server: Device, psu: PowerPort) -> PowerOutlet:
        """Follow the power cable to its outlet, refusing anything unexpected."""
        where = f"{server.name} {psu.name}"
        if psu.cable is None:
            raise AbortScript(f"{where} has no power cable in NetBox. No command was sent.")
        # A planned or decommissioning cable says nothing about what is plugged in
        # today, so its outlet could be feeding other equipment.
        if psu.cable.status != LinkStatusChoices.STATUS_CONNECTED:
            raise AbortScript(
                f"The cable of {where} has status {psu.cable.status!r}, not 'connected'. "
                "No command was sent."
            )
        endpoints = psu.connected_endpoints or []
        if len(endpoints) != 1 or not isinstance(endpoints[0], PowerOutlet):
            raise AbortScript(
                f"The cable of {where} does not end at one outlet. No command was sent."
            )
        outlet = endpoints[0]
        if outlet.device.role.slug != PDU_ROLE:
            raise AbortScript(
                f"{where} is fed by {outlet.device.name}, which does not have the PDU role. "
                "No command was sent."
            )
        others = {str(port) for port in outlet.connected_endpoints or [] if port != psu}
        if others:
            raise AbortScript(
                f"Outlet {outlet.name} on {outlet.device.name} also feeds "
                f"{', '.join(sorted(others))}. No command was sent."
            )
        return outlet
