"""Load the power and data connections from NetBox, in a fixed number of queries."""

from collections.abc import Iterable

from core.models import ObjectType
from dcim.choices import DeviceStatusChoices, PowerFeedStatusChoices, PowerOutletStatusChoices
from dcim.models import (
    Device,
    DeviceBay,
    FrontPort,
    Interface,
    PowerFeed,
    PowerOutlet,
    PowerPort,
    RearPort,
)
from dcim.utils import decompile_path_node

from .impact.engine import Topology
from .impact.network import Link, NetworkTopology, OpenPath, Port
from .impact.power import Inlet, Outlet, PowerTopology

# Devices with one of these statuses are not in operation. All others are,
# also "staged" and "decommissioning", which are normally still switched on.
INACTIVE_STATUSES = (
    DeviceStatusChoices.STATUS_FAILED,
    DeviceStatusChoices.STATUS_INVENTORY,
    DeviceStatusChoices.STATUS_OFFLINE,
    DeviceStatusChoices.STATUS_PLANNED,
)


def load_topology() -> Topology:
    """Read the whole site.

    This is on purpose not limited to what the user may view: a feed that is
    left out would make equipment look down while it is not. The view only
    shows devices that the user may view.
    """
    inactive = frozenset(
        Device.objects.filter(status__in=INACTIVE_STATUSES).values_list("pk", flat=True)
    )
    return Topology(power=_load_power(inactive), network=_load_network(inactive))


def _load_power(inactive: frozenset[int]) -> PowerTopology:
    """Read ports, outlets, feeds and device bays with one query each."""
    outlet_type = ObjectType.objects.get_for_model(PowerOutlet).pk
    feed_type = ObjectType.objects.get_for_model(PowerFeed).pk
    active_feeds = set(
        PowerFeed.objects.filter(status=PowerFeedStatusChoices.STATUS_ACTIVE).values_list(
            "pk", flat=True
        )
    )

    inlets = []
    ports = PowerPort.objects.order_by("pk").values_list(
        "pk",
        "device_id",
        "allocated_draw",
        "maximum_draw",
        "_path__path",
        "_path__is_active",
        "_path__is_complete",
    )
    for pk, device_id, allocated, maximum, path, is_active, is_complete in ports:
        # NetBox has already traced the cables; the last step is the far end.
        connected = path and is_active and is_complete
        far_end = [decompile_path_node(node) for node in path[-1]] if connected else []
        inlets.append(
            Inlet(
                id=pk,
                device_id=device_id,
                draw_w=maximum if allocated is None else allocated,
                outlet_ids=tuple(object_id for ct, object_id in far_end if ct == outlet_type),
                feed_ids=tuple(
                    object_id
                    for ct, object_id in far_end
                    if ct == feed_type and object_id in active_feeds
                ),
            )
        )

    outlets = [
        Outlet(
            id=pk,
            device_id=device_id,
            inlet_id=power_port_id,
            enabled=status == PowerOutletStatusChoices.STATUS_ENABLED,
        )
        for pk, device_id, power_port_id, status in PowerOutlet.objects.order_by("pk").values_list(
            "pk", "device_id", "power_port_id", "status"
        )
    ]
    parents = dict(
        DeviceBay.objects.filter(installed_device__isnull=False).values_list(
            "installed_device_id", "device_id"
        )
    )
    return PowerTopology(inlets=inlets, outlets=outlets, parents=parents, inactive=inactive)


def _load_network(inactive: frozenset[int]) -> NetworkTopology:
    """Read the paths that NetBox has traced from the interfaces.

    NetBox already follows the front port of a panel to its rear port, so the
    last step of a path is the real far end, whatever is in between.
    """
    interface_type = ObjectType.objects.get_for_model(Interface).pk
    panel_types = {ObjectType.objects.get_for_model(m).pk: m for m in (FrontPort, RearPort)}

    # Interface id -> its path as (content type, object id) nodes, step by step.
    paths = {
        pk: ([[decompile_path_node(node) for node in step] for step in path], up, complete)
        for pk, path, up, complete in Interface.objects.filter(_path__isnull=False)
        .order_by("pk")
        .values_list("pk", "_path__path", "_path__is_active", "_path__is_complete")
    }
    nodes = {node for steps, _, _ in paths.values() for step in steps for node in step}
    ports = {
        pk: (Port(pk, device_id), enabled)
        for pk, device_id, enabled in Interface.objects.filter(
            pk__in={pk for ct, pk in nodes if ct == interface_type}
        ).values_list("pk", "device_id", "enabled")
    }
    panels = {
        (content_type, pk): device_id
        for content_type, model in panel_types.items()
        for pk, device_id in model.objects.filter(
            pk__in={pk for ct, pk in nodes if ct == content_type}
        ).values_list("pk", "device_id")
    }

    def through(steps: Iterable[list[tuple[int, int]]]) -> tuple[int, ...]:
        """Return the panels on a path once each, in the order of the cables."""
        found = (panels[node] for step in steps for node in step if node in panels)
        return tuple(dict.fromkeys(found))

    # Both ends of a link have a path, so the pair of ends is the key.
    links: dict[frozenset[int], Link] = {}
    open_paths = []
    for pk, (steps, is_active, is_complete) in paths.items():
        port, enabled = ports[pk]
        if not is_complete:
            open_paths.append(OpenPath(port, through(steps)))
            continue
        # A cable that is only planned, or a port that is switched off, is not a link.
        if not is_active or not enabled:
            continue
        # A breakout cable has several far ends: each of them is a link.
        for content_type, far_id in steps[-1]:
            if content_type != interface_type:
                links[frozenset((pk,))] = Link(port, None, through(steps))
            elif ports[far_id][1]:
                links.setdefault(
                    frozenset((pk, far_id)), Link(port, ports[far_id][0], through(steps))
                )
    return NetworkTopology(links=list(links.values()), open_paths=open_paths, inactive=inactive)
