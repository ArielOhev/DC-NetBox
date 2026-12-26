"""Load the power connections from NetBox, in a fixed number of queries."""

from core.models import ObjectType
from dcim.choices import PowerFeedStatusChoices, PowerOutletStatusChoices
from dcim.models import DeviceBay, PowerFeed, PowerOutlet, PowerPort
from dcim.utils import decompile_path_node

from .impact.engine import Topology
from .impact.power import Inlet, Outlet, PowerTopology


def load_topology() -> Topology:
    """Read the whole site.

    This is on purpose not limited to what the user may view: a feed that is
    left out would make equipment look down while it is not. The view only
    shows devices that the user may view.
    """
    return Topology(power=_load_power())


def _load_power() -> PowerTopology:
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
                draw_w=(maximum if allocated is None else allocated) or 0,
                outlet_ids=tuple(object_id for ct, object_id in far_end if ct == outlet_type),
                has_feed=any(ct == feed_type and pk in active_feeds for ct, pk in far_end),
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
    return PowerTopology(inlets=inlets, outlets=outlets, parents=parents)
