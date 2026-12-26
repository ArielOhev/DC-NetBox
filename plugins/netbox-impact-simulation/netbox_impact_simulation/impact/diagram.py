"""Layout of the power diagram: two sides, and what they feed between them.

Everything is decided from the cables. The names are only used to put the sides
in a fixed order, so that side A is always on top.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

from .engine import Impact
from .power import PowerTopology


class State(StrEnum):
    """State of a device in the power path, or of the line that leaves it."""

    # ON has power.
    ON = "on"
    # OFF did not fail, but gets no power.
    OFF = "off"
    # FAILED is one of the simulated failures.
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Node:
    """A device in the power path, or a building feed."""

    state: State
    # Exactly one of the two is set.
    device_id: int | None = None
    feed_id: int | None = None


@dataclass(frozen=True, slots=True)
class Side:
    """One supply side."""

    # From the building feed down to the last device before the bar.
    sources: tuple[Node, ...]
    # The last device that all boxes of this side share: a busway or a rack PDU.
    bar: Node


@dataclass(frozen=True, slots=True)
class Box:
    """A rack, or a single device, between the two sides."""

    # Rack id or device id, depending on the diagram. None: devices without a rack.
    id: int | None
    # The equipment in the box, and the rack PDUs that are not drawn themselves.
    device_ids: frozenset[int]
    pdu_ids: frozenset[int]
    # One line per side. None when the box has no cable to that side.
    taps: tuple[State | None, ...]
    # True when a building feed supplies a PDU of the box, without a side between them.
    is_direct: bool = False


@dataclass(frozen=True, slots=True)
class Diagram:
    """The whole picture."""

    # True when the boxes are racks, False when they are devices.
    by_rack: bool
    sides: tuple[Side, ...]
    boxes: tuple[Box, ...]


class _DoesNotFit(Exception):
    """The cabling is not two simple chains, so it cannot be drawn this way."""


class _Cabling:
    """What feeds what, after the failure."""

    def __init__(self, topology: PowerTopology, impact: Impact) -> None:
        """Index the topology once."""
        self.failed = impact.failed
        outlet_device = {outlet.id: outlet.device_id for outlet in topology.outlets}
        self.path_devices = set(outlet_device.values())
        # Device -> the devices that feed it -> True when power really arrives.
        self.sources: dict[int, dict[int, bool]] = {}
        self.feeds: dict[int, set[int]] = {}
        self.powered = set()
        for inlet in topology.inlets:
            live = inlet.id in impact.power.live_inlets
            if live:
                self.powered.add(inlet.device_id)
            sources = self.sources.setdefault(inlet.device_id, {})
            for outlet_id in inlet.outlet_ids:
                if outlet_id in outlet_device:
                    source = outlet_device[outlet_id]
                    sources[source] = sources.get(source, False) or live
            self.feeds.setdefault(inlet.device_id, set()).update(inlet.feed_ids)

    def node(self, device_id: int) -> Node:
        """Return a device of the power path with its state."""
        if device_id in self.failed:
            state = State.FAILED
        else:
            state = State.ON if device_id in self.powered else State.OFF
        return Node(state, device_id=device_id)

    def side(self, bar: int) -> Side:
        """Follow the cables from the bar up to the building feed."""
        chain: list[Node] = []
        device_id, seen = bar, {bar}
        while True:
            sources, feeds = list(self.sources.get(device_id, ())), self.feeds.get(device_id, set())
            if len(sources) + len(feeds) > 1:
                raise _DoesNotFit
            if not sources:
                chain += [Node(State.ON, feed_id=feed_id) for feed_id in feeds]
                return Side(tuple(reversed(chain)), self.node(bar))
            device_id = sources[0]
            if device_id in seen:
                raise _DoesNotFit
            seen.add(device_id)
            chain.append(self.node(device_id))


def build_diagram(
    topology: PowerTopology,
    impact: Impact,
    racks: Mapping[int, int | None],
    names: Mapping[int, str],
) -> Diagram | None:
    """Return the diagram, or None when there is nothing to draw or it does not fit.

    Equipment that is not in `racks` is left out, e.g. because the user may not view it.
    """
    cabling = _Cabling(topology, impact)
    equipment = {
        device_id
        for device_id, sources in cabling.sources.items()
        if sources
        and device_id in racks
        and device_id not in cabling.path_devices
        and device_id not in topology.inactive
    }
    affected = equipment & (impact.power.down | impact.power.lost_redundancy)
    if not affected:
        return None
    try:
        if len({racks[device_id] for device_id in affected}) == 1:
            diagram = _by_device(cabling, equipment, affected, names)
            if diagram:
                return diagram
        return _by_rack(cabling, equipment, racks, names)
    except _DoesNotFit:
        return None


def _sides(cabling: _Cabling, bars: Collection[int], names: Mapping[int, str]) -> tuple[Side, ...]:
    """Return the one or two sides, in the order of their names."""
    if not 1 <= len(bars) <= 2:
        raise _DoesNotFit
    sides = tuple(cabling.side(bar) for bar in sorted(bars, key=lambda i: (names.get(i, ""), i)))
    # One bar above the other is a single chain, not two sides.
    if any(node.device_id in bars for side in sides for node in side.sources):
        raise _DoesNotFit
    return sides


def _by_device(
    cabling: _Cabling, equipment: set[int], affected: set[int], names: Mapping[int, str]
) -> Diagram | None:
    """Draw every device on the PDUs that feed the affected ones.

    Returns None when a failed device would be missing from the picture.
    """
    pdus = {source for device_id in affected for source in cabling.sources[device_id]}
    shown = {device_id for device_id in equipment if pdus & cabling.sources[device_id].keys()}
    pdus |= {source for device_id in shown for source in cabling.sources[device_id]}
    if len(pdus) > 2:
        return None
    sides = _sides(cabling, pdus, names)
    drawn = {node.device_id for side in sides for node in (*side.sources, side.bar)}
    if (cabling.failed & (cabling.path_devices | equipment)) - drawn - shown:
        return None

    boxes = []
    for device_id in sorted(shown, key=lambda i: (names.get(i, ""), i)):
        sources = cabling.sources[device_id]
        taps = tuple(
            (State.ON if sources[side.bar.device_id] else State.OFF)
            if side.bar.device_id in sources
            else None
            for side in sides
        )
        boxes.append(Box(device_id, frozenset((device_id,)), frozenset(), taps))
    return Diagram(False, sides, tuple(boxes))


def _by_rack(
    cabling: _Cabling,
    equipment: set[int],
    racks: Mapping[int, int | None],
    names: Mapping[int, str],
) -> Diagram:
    """Draw every rack, on the busways or whatever else feeds the rack PDUs."""
    devices: dict[int | None, set[int]] = {}
    pdus: dict[int | None, set[int]] = {}
    for device_id in equipment:
        rack = racks[device_id]
        devices.setdefault(rack, set()).add(device_id)
        pdus.setdefault(rack, set()).update(cabling.sources[device_id])

    # A device can have outlets and no power port, so no entry in the sources.
    above = {pdu: cabling.sources.get(pdu, {}) for group in pdus.values() for pdu in group}
    bars = {bar for sources in above.values() for bar in sources}
    sides = _sides(cabling, bars, names)

    def tap(rack: int | None, bar: int) -> State | None:
        """Return the line between a rack and a side."""
        lines = [above[pdu][bar] for pdu in pdus[rack] if bar in above[pdu]]
        return (State.ON if any(lines) else State.OFF) if lines else None

    return Diagram(
        True,
        sides,
        tuple(
            Box(
                rack,
                frozenset(devices[rack]),
                frozenset(pdus[rack]),
                tuple(tap(rack, side.bar.device_id) for side in sides),
                any(cabling.feeds.get(pdu) for pdu in pdus[rack]),
            )
            for rack in devices
        ),
    )
