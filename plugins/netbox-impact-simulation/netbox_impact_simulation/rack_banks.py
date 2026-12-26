"""Show the rack PDUs with their banks and phases in the rack editor.

netbox-rack-design calls build() for every rack it draws, also while something is
dragged. Set in PLUGINS_CONFIG["netbox_rack_design"]:

    "distribution_mode": "script",
    "distribution_script": "netbox_impact_simulation.rack_banks.build",

Its built-in way does not fit here: it needs a Power Feed on every PDU, and a bank
in the outlet name. Our PDUs are mostly fed from a busway, and the bank and phase
are in the description of the outlet ("Bank 1 / L1"), from the device type.
"""

from collections.abc import Iterable, Mapping, Sequence

from core.models import ObjectType
from dcim.models import Device, PowerOutlet, PowerPort, Rack
from dcim.utils import decompile_path_node
from netbox.plugins import get_plugin_config

from .impact.banks import Consumer, Pdu, bank_names, bank_of, distribute, unique_name


def build(rack: Rack, devices: Sequence[Mapping]) -> dict | None:
    """Return the load per bank of the planned rack. Reads only, never writes."""
    capacities = get_plugin_config("netbox_impact_simulation", "capacity_kw")
    pdus: dict[str, Pdu] = {}
    pdu_ids: dict[int, str] = {}
    consumers = []
    for entry in devices:
        capacity = _capacity(entry, capacities)
        if capacity is None:
            consumers.append(entry)
            continue
        device = entry["device"]
        name = (device.name if device else "") or entry["name"] or str(entry["device_type"])
        name = unique_name(name, pdus)
        # A planned PDU has no outlets yet, only its device type has them.
        outlets = device.poweroutlets if device else entry["device_type"].poweroutlettemplates
        banks = bank_names(outlets.values_list("description", flat=True))
        if not banks:
            continue
        pdus[name] = Pdu(name, capacity * 1000, banks, planned=not device or entry["moved"])
        if device:
            pdu_ids[device.pk] = name

    plugs = _plugs([entry["device"] for entry in consumers], pdu_ids)
    return distribute(
        list(pdus.values()),
        [_consumer(entry, plugs) for entry in consumers if entry["draw_w"]],
        int(rack.u_height),
        get_plugin_config("netbox_impact_simulation", "warning_percent"),
        # A rack that the design adds has no first unit of its own.
        int(getattr(rack, "starting_unit", 1)),
    )


def _capacity(entry: Mapping, capacities: Mapping[str, float | None]) -> float | None:
    """Return the capacity in kW when the entry is a rack PDU, else None."""
    device_type = entry["device_type"] or (entry["device"] and entry["device"].device_type)
    return capacities.get(device_type.slug) if device_type else None


def _plugs(devices: Iterable[Device | None], pdu_ids: Mapping[int, str]) -> dict[int, list]:
    """Return device id -> (PDU name, bank) for every supply cabled to these PDUs."""
    outlet_type = ObjectType.objects.get_for_model(PowerOutlet).pk
    ends = []
    for device_id, path in PowerPort.objects.filter(
        device_id__in=[device.pk for device in devices if device],
        _path__is_active=True,
        _path__is_complete=True,
    ).values_list("device_id", "_path__path"):
        nodes = [decompile_path_node(node) for node in path[-1]]
        ends += [(device_id, pk) for content_type, pk in nodes if content_type == outlet_type]
    outlets = {
        pk: (pdu_ids[pdu_id], bank_of(description))
        for pk, pdu_id, description in PowerOutlet.objects.filter(
            pk__in=[pk for _, pk in ends], device_id__in=pdu_ids
        ).values_list("pk", "device_id", "description")
    }
    plugs: dict[int, list] = {}
    for device_id, outlet_id in ends:
        if outlet_id in outlets:
            plugs.setdefault(device_id, []).append(outlets[outlet_id])
    return plugs


def _consumer(entry: Mapping, plugs: Mapping[int, list]) -> Consumer:
    """Translate one device of the editor."""
    device = entry["device"]
    stays = device is not None and not entry["moved"]
    return Consumer(
        name=entry["name"],
        draw_w=float(entry["draw_w"]),
        unit=int(entry["u_position"]) if entry["u_position"] else None,
        supplies=len(entry["power_ports"]),
        planned=entry["status"] == "planned",
        plugs=tuple(plugs.get(device.pk, ())) if stays else (),
        # Without a choice for a supply the editor sends an empty text for it.
        sides=tuple(letter for letter in entry["preferred_feed_legs"] or () if letter),
        ports=entry["power_ports"],
    )
