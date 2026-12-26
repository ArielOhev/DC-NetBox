"""Turn the ids of a power impact into rows for the page and the command."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from dcim.models import Device
from django.db.models import QuerySet
from netbox.plugins import get_plugin_config

from .impact.engine import Impact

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
    def bar_before(self) -> str:
        """Width of the "before" part of the bar, as a CSS number."""
        return f"{min(self.before_percent or 0, 100):.1f}"

    @property
    def bar_added(self) -> str:
        """Width of the "added by the failure" part of the bar, as a CSS number."""
        added = min(self.after_percent or 0, 100) - min(self.before_percent or 0, 100)
        return f"{max(added, 0):.1f}"


@dataclass(frozen=True, slots=True)
class EquipmentRow:
    """One affected device and the power path devices that still feed it."""

    device: Device
    still_fed_by: list[Device] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PowerReport:
    """The power section of the page."""

    failed: list[Device]
    path_unpowered: list[Device]
    down: list[EquipmentRow]
    children_down: list[EquipmentRow]
    lost_redundancy: list[EquipmentRow]
    children_lost_redundancy: list[EquipmentRow]
    loads: list[LoadRow]
    # Affected devices that the user has no permission to view.
    hidden: int

    @property
    def warnings(self) -> list[LoadRow]:
        """Loads above the warning threshold."""
        return [row for row in self.loads if row.is_warning]

    @property
    def is_empty(self) -> bool:
        """True when the failure has no effect on any other device."""
        return not (
            self.path_unpowered or self.down or self.lost_redundancy or self.loads or self.hidden
        )


def _sorted_devices(ids: Iterable[int], devices: Mapping[int, Device]) -> list[Device]:
    """Return the viewable devices of these ids, by rack and then by name."""
    found = [devices[i] for i in ids if i in devices]
    return sorted(found, key=lambda d: (d.rack.name if d.rack else "", d.name or ""))


def build_power_report(impact: Impact, viewable: QuerySet[Device]) -> PowerReport:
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
        | changed.keys()
        | frozenset().union(*power.still_fed_by.values())
    )
    related = viewable.filter(pk__in=affected).select_related(
        "role", "rack", "device_type__manufacturer", "parent_bay__device"
    )
    devices = {device.pk: device for device in related}

    def equipment(ids: Iterable[int]) -> list[EquipmentRow]:
        """Build the rows of one equipment table."""
        return [
            EquipmentRow(device, _sorted_devices(power.still_fed_by.get(device.pk, ()), devices))
            for device in _sorted_devices(ids, devices)
        ]

    capacities = get_plugin_config(PLUGIN, "capacity_kw")
    loads = []
    for device in _sorted_devices(changed, devices):
        capacity = capacities.get(device.device_type.slug, 0)
        if capacity is None:
            continue
        loads.append(
            LoadRow(
                device=device,
                before_kw=changed[device.pk].before_w / 1000,
                after_kw=changed[device.pk].after_w / 1000,
                capacity_kw=capacity or None,
                warning_percent=get_plugin_config(PLUGIN, "warning_percent"),
            )
        )
    # The UPS first, then the PDUs by rack.
    loads.sort(key=lambda row: -(row.capacity_kw or 0))

    return PowerReport(
        failed=_sorted_devices(impact.failed, devices),
        path_unpowered=_sorted_devices(power.path_unpowered, devices),
        down=equipment(power.down),
        children_down=equipment(power.children_down),
        lost_redundancy=equipment(power.lost_redundancy),
        children_lost_redundancy=equipment(power.children_lost_redundancy),
        loads=loads,
        hidden=len(affected - devices.keys()),
    )
