"""Turn the ids of an impact into rows for the page and the command."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from dcim.models import Device, Interface, Rack
from django.db.models import QuerySet
from netbox.plugins import get_plugin_config

from .impact.engine import Impact
from .impact.network import DeviceLinks
from .impact.power import LoadChange, PowerTopology, is_last_supply

PLUGIN = "netbox_impact_simulation"


@dataclass(frozen=True, slots=True)
class LoadRow:
    """Load of one UPS or PDU before and after the failure."""

    device: Device
    before_kw: float
    after_kw: float
    capacity_kw: float | None
    warning_percent: float

    @property
    def before_percent(self) -> float | None:
        """Load before the failure as a share of the capacity."""
        return 100 * self.before_kw / self.capacity_kw if self.capacity_kw else None

    @property
    def after_percent(self) -> float | None:
        """Load after the failure as a share of the capacity."""
        return 100 * self.after_kw / self.capacity_kw if self.capacity_kw else None

    @property
    def is_warning(self) -> bool:
        """True above the warning threshold."""
        return (self.after_percent or 0) > self.warning_percent

    @property
    def is_overloaded(self) -> bool:
        """True above the capacity itself, where a breaker can trip."""
        return (self.after_percent or 0) > 100

    @property
    def bar_before(self) -> str:
        """Width of the "before" part of the bar, as a CSS number."""
        return f"{min(self.before_percent or 0, 100):.1f}"

    @property
    def bar_added(self) -> str:
        """Width of the "added by the failure" part of the bar, as a CSS number."""
        added = min(self.after_percent or 0, 100) - min(self.before_percent or 0, 100)
        return f"{max(added, 0):.1f}"


def load_row(device: Device, load: LoadChange) -> LoadRow | None:
    """Return the load of a UPS or PDU, or None for a type that is left out on purpose."""
    capacity = get_plugin_config(PLUGIN, "capacity_kw").get(device.device_type.slug, 0)
    if capacity is None:
        return None
    return LoadRow(
        device=device,
        before_kw=load.before_w / 1000,
        after_kw=load.after_w / 1000,
        capacity_kw=capacity or None,
        warning_percent=get_plugin_config(PLUGIN, "warning_percent"),
    )


@dataclass(frozen=True, slots=True)
class EquipmentRow:
    """One affected device and the power path devices that still feed it."""

    device: Device
    # The chassis of a blade; None when the user may not view it.
    parent: Device | None = None
    still_fed_by: list[Device] = field(default_factory=list)

    @property
    def rack(self) -> Rack | None:
        """The rack of the device; a blade is in the rack of its chassis."""
        return self.device.rack or (self.parent.rack if self.parent else None)


@dataclass(frozen=True, slots=True)
class PowerReport:
    """The power section of the page."""

    failed: list[Device]
    failed_without_feed: list[Device]
    path_unpowered: list[Device]
    path_lost_redundancy: list[Device]
    down: list[EquipmentRow]
    children_down: list[EquipmentRow]
    lost_redundancy: list[EquipmentRow]
    children_lost_redundancy: list[EquipmentRow]
    loads: list[LoadRow]
    # UPS and PDUs above their capacity that are the last supply of everything they feed.
    sole_supply_overloaded: list[Device]
    # Affected devices that the user has no permission to view.
    hidden: int
    # UPS and PDUs whose load rises, but that the user has no permission to view.
    hidden_loads: int
    # Equipment that has no draw value in NetBox and counts as 0 W.
    without_draw: int

    @property
    def unchecked_loads(self) -> int:
        """Loads that cannot be compared with a capacity, so "no warning" is not certain."""
        return self.hidden_loads + sum(row.capacity_kw is None for row in self.loads)

    @property
    def worst_load(self) -> LoadRow | None:
        """The surviving UPS or PDU that is closest to, or furthest above, its capacity."""
        known = [row for row in self.loads if row.capacity_kw]
        return max(known, key=lambda row: row.after_percent, default=None)

    @property
    def is_incomplete(self) -> bool:
        """True when something is affected that the page cannot show or does not know."""
        return bool(self.hidden or self.failed_without_feed)

    @property
    def is_path_affected(self) -> bool:
        """True when a UPS, busway or PDU loses its power, or one of its inputs."""
        return bool(self.path_unpowered or self.path_lost_redundancy)

    @property
    def down_text(self) -> str:
        """What goes down, in words; empty when nothing does."""
        return _count_text(self.down, self.children_down, " device", ("goes", "go"), "down")

    @property
    def risk_text(self) -> str:
        """What runs on without backup, in words; empty when nothing does."""
        return _count_text(
            self.lost_redundancy,
            self.children_lost_redundancy,
            "",
            ("keeps", "keep"),
            "running without backup",
        )

    @property
    def is_equipment_affected(self) -> bool:
        """True when any equipment goes down or loses a feed."""
        return bool(
            self.down or self.children_down or self.lost_redundancy or self.children_lost_redundancy
        )

    @property
    def warnings(self) -> list[LoadRow]:
        """Loads above the warning threshold."""
        return [row for row in self.loads if row.is_warning]

    @property
    def is_empty(self) -> bool:
        """True when the failure has no effect on any other device."""
        return not (
            self.failed_without_feed
            or self.path_unpowered
            or self.path_lost_redundancy
            or self.down
            or self.children_down
            or self.lost_redundancy
            or self.children_lost_redundancy
            or self.loads
            or self.hidden
        )


def _count_text(
    devices: Sequence[object],
    blades: Sequence[object],
    noun: str,
    verbs: tuple[str, str],
    rest: str,
) -> str:
    """Return e.g. "5 devices go down, plus 2 blades"; the verb is given for one and for many."""

    def count(rows: Sequence[object], noun: str) -> str:
        """Return the number with its noun."""
        return f"{len(rows)}{noun}{'s' if noun and len(rows) != 1 else ''}"

    if not devices and not blades:
        return ""
    verb = verbs[len(devices or blades) != 1]
    if not devices:
        return f"{count(blades, ' blade')} {verb} {rest}"
    text = f"{count(devices, noun)} {verb} {rest}"
    return f"{text}, plus {count(blades, ' blade')}" if blades else text


def _sorted_devices(ids: Iterable[int], devices: Mapping[int, Device]) -> list[Device]:
    """Return the viewable devices of these ids, by rack and then by name."""
    found = [devices[i] for i in ids if i in devices]
    return sorted(found, key=lambda d: (d.rack.name if d.rack else "", d.name or ""))


def build_power_report(
    impact: Impact, topology: PowerTopology, viewable: QuerySet[Device]
) -> PowerReport:
    """Build the report with one query, showing only devices from `viewable`."""
    power = impact.power
    # The surviving side: what still runs and has to carry more than before.
    changed = {
        device_id: load
        for device_id, load in power.loads.items()
        if device_id not in power.out_of_service and load.after_w > load.before_w
    }
    affected = (
        power.out_of_service
        | power.lost_redundancy
        | power.children_lost_redundancy
        | power.path_lost_redundancy
        | changed.keys()
        | frozenset().union(*power.still_fed_by.values())
    )
    parents = {
        child: topology.parents[child]
        for child in power.children_down | power.children_lost_redundancy
    }
    related = viewable.filter(pk__in=affected | frozenset(parents.values())).select_related(
        "role", "rack", "device_type__manufacturer"
    )
    devices = {device.pk: device for device in related}

    def equipment(ids: Iterable[int]) -> list[EquipmentRow]:
        """Build the rows of one equipment table."""
        return [
            EquipmentRow(
                device=device,
                parent=devices.get(parents.get(device.pk)),
                still_fed_by=_sorted_devices(power.still_fed_by.get(device.pk, ()), devices),
            )
            for device in _sorted_devices(ids, devices)
        ]

    rows = (load_row(device, changed[device.pk]) for device in _sorted_devices(changed, devices))
    loads = [row for row in rows if row]
    # The UPS first, then the PDUs by rack.
    loads.sort(key=lambda row: -(row.capacity_kw or 0))

    return PowerReport(
        failed=_sorted_devices(impact.failed, devices),
        sole_supply_overloaded=[
            row.device
            for row in loads
            if row.is_overloaded and is_last_supply(topology, power, impact.failed, row.device.pk)
        ],
        failed_without_feed=_sorted_devices(power.failed_without_feed, devices),
        path_lost_redundancy=_sorted_devices(power.path_lost_redundancy, devices),
        path_unpowered=_sorted_devices(power.path_unpowered, devices),
        down=equipment(power.down),
        children_down=equipment(power.children_down),
        lost_redundancy=equipment(power.lost_redundancy),
        children_lost_redundancy=equipment(power.children_lost_redundancy),
        loads=loads,
        hidden=len(affected - devices.keys()),
        hidden_loads=len(changed.keys() - devices.keys()),
        without_draw=len(power.without_draw),
    )


@dataclass(frozen=True, slots=True)
class LinkRow:
    """One link that fell."""

    # The side that is out of service comes first, if there is one.
    near: Interface
    # None when the link leaves the site.
    far: Interface | None
    through: list[Device]
    # The devices on this link that are out of service.
    causes: list[Device]


@dataclass(frozen=True, slots=True)
class OpenPathRow:
    """An interface whose cables end before they reach another interface."""

    interface: Interface
    through: list[Device]


@dataclass(frozen=True, slots=True)
class LinkCountRow:
    """A surviving device and its number of links."""

    device: Device
    links: DeviceLinks


@dataclass(frozen=True, slots=True)
class NetworkReport:
    """The network section of the page."""

    links_down: list[LinkRow]
    isolated: list[LinkCountRow]
    reduced: list[LinkCountRow]
    open_paths: list[OpenPathRow]
    # Links and devices that the user has no permission to view in full.
    hidden_links: int
    hidden_open_paths: int
    hidden_devices: int

    @property
    def last_link(self) -> list[LinkCountRow]:
        """Devices that run on one last link."""
        return [row for row in self.reduced if row.links.after == 1]

    @property
    def is_incomplete(self) -> bool:
        """True when a fallen link or an affected device is not shown."""
        return bool(self.hidden_links or self.hidden_devices)

    @property
    def is_visible(self) -> bool:
        """True when the page has a fallen link or an affected device to show."""
        return bool(self.links_down or self.isolated or self.reduced)

    @property
    def is_empty(self) -> bool:
        """True when no link fell."""
        return not (self.links_down or self.hidden_links)


def build_network_report(
    impact: Impact, viewable: QuerySet[Device], viewable_interfaces: QuerySet[Interface]
) -> NetworkReport:
    """Build the report with two queries, showing only what the user may view.

    A link or path is left out and counted when any device or interface on it
    is hidden, because the rest of the row would tell where the hidden one is.
    """
    network = impact.network
    out_of_service = impact.power.out_of_service
    affected = network.isolated.keys() | network.reduced.keys()
    on_paths = frozenset().union(
        *(link.devices for link in network.links_down),
        *(path.devices for path in network.open_paths),
    )
    related = viewable.filter(pk__in=affected | on_paths).select_related(
        "role", "rack", "device_type__manufacturer"
    )
    devices = {device.pk: device for device in related}
    interface_ids = {
        port.id for link in network.links_down for port in (link.a, link.b) if port
    } | {path.port.id for path in network.open_paths}
    interfaces = {
        interface.pk: interface for interface in viewable_interfaces.filter(pk__in=interface_ids)
    }
    for interface in interfaces.values():
        # Reuse the loaded device, so that the page needs no query per row.
        if interface.device_id in devices:
            interface.device = devices[interface.device_id]

    links_down = []
    for link in network.links_down:
        ends = [port for port in (link.a, link.b) if port]
        if link.devices - devices.keys() or any(port.id not in interfaces for port in ends):
            continue
        ends.sort(
            key=lambda port: (
                port.device_id not in out_of_service,
                devices[port.device_id].name or "",
                interfaces[port.id]._name,
            )
        )
        shown = [interfaces[port.id] for port in ends]
        links_down.append(
            LinkRow(
                near=shown[0],
                far=shown[1] if len(shown) > 1 else None,
                # The cables are listed from a to b; follow them from the near side.
                through=[
                    devices[i] for i in (link.through if ends[0] == link.a else link.through[::-1])
                ],
                causes=_sorted_devices(link.devices & out_of_service, devices),
            )
        )
    links_down.sort(key=lambda row: (row.near.device.name or "", row.near._name))

    open_paths = [
        OpenPathRow(interfaces[path.port.id], [devices[i] for i in path.through])
        for path in network.open_paths
        if not path.devices - devices.keys() and path.port.id in interfaces
    ]
    open_paths.sort(key=lambda row: (row.interface.device.name or "", row.interface._name))

    def counts(rows: Mapping[int, DeviceLinks]) -> list[LinkCountRow]:
        """Build the rows of one table, fewest links left first."""
        found = [LinkCountRow(device, rows[device.pk]) for device in _sorted_devices(rows, devices)]
        return sorted(found, key=lambda row: row.links.after)

    return NetworkReport(
        links_down=links_down,
        isolated=counts(network.isolated),
        reduced=counts(network.reduced),
        open_paths=open_paths,
        hidden_links=len(network.links_down) - len(links_down),
        hidden_open_paths=len(network.open_paths) - len(open_paths),
        hidden_devices=len(affected - devices.keys()),
    )
