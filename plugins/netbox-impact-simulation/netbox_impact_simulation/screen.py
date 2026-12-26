"""Turn the layout of the power diagram into what the template shows."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from os.path import commonprefix

from dcim.models import Device, PowerFeed, Rack
from django.db.models import QuerySet

from .impact.diagram import Box, Diagram, Node, Side, State, build_diagram
from .impact.engine import Impact
from .impact.power import PowerTopology
from .report import load_row


@dataclass(frozen=True, slots=True)
class NodeView:
    """A feed, UPS, busway or rack PDU in the diagram."""

    label: str
    # What is written next to the name, so the color is never the only sign.
    text: str
    # CSS state: on, off, failed or over.
    state: str
    # The page of the device; None for a feed, or without permission.
    device: Device | None = None

    @property
    def line(self) -> str:
        """CSS state of the line that leaves this node."""
        return "on" if self.state in ("on", "over") else "off"


@dataclass(frozen=True, slots=True)
class SideView:
    """One supply side."""

    sources: list[NodeView]
    bar: NodeView


@dataclass(frozen=True, slots=True)
class MemberView:
    """One device in the list that opens under the diagram."""

    device: Device
    state: str
    blades: list[Device] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BoxView:
    """A rack or a device between the two sides."""

    label: str
    # CSS state: ok, risk or down.
    state: str
    # Lines of text in the box.
    risk: str
    down: str
    failed: str
    note: str
    # CSS state of the line to each side: on, off or none.
    top: str
    bottom: str
    # Rack PDUs that failed, or lost their power, then the equipment.
    members: list[MemberView]


@dataclass(frozen=True, slots=True)
class DiagramView:
    """Everything the template needs."""

    by_rack: bool
    top: SideView
    bottom: SideView | None
    boxes: list[BoxView]


# How the states of a device are written in the list under the diagram.
FAILED, DOWN, RISK, OK = "Failed", "Down", "Without backup", "Not affected"


class _Builder:
    """Holds what every part of the diagram needs."""

    def __init__(
        self,
        impact: Impact,
        topology: PowerTopology,
        devices: Mapping[int, Device],
        feeds: Mapping[int, PowerFeed],
    ) -> None:
        """Remember the result and the objects that the user may view."""
        self.impact = impact
        self.power = impact.power
        self.devices = devices
        self.feeds = feeds
        self.blades: dict[int, list[Device]] = {}
        for child, parent in topology.parents.items():
            if child in devices and child in (
                self.power.children_down | self.power.children_lost_redundancy
            ):
                self.blades.setdefault(parent, []).append(devices[child])

    def node(self, node: Node, powered_text: str = "Powered") -> NodeView:
        """Return one node; a device that may not be viewed has no name and no load."""
        if node.feed_id is not None:
            feed = self.feeds.get(node.feed_id)
            return NodeView(str(feed.power_panel) if feed else "Power", "Building feed", "on")
        device = self.devices.get(node.device_id)
        label = str(device) if device else "Hidden device"
        if node.state is State.FAILED:
            return NodeView(label, "Failed", "failed", device)
        if node.state is State.OFF:
            return NodeView(label, "No power", "off", device)
        load = load_row(device, self.power.loads[node.device_id]) if device else None
        if load is None:
            return NodeView(label, powered_text, "on", device)
        if load.capacity_kw is None:
            return NodeView(label, f"{load.after_kw:.2f} kW", "on", device)
        text = f"{load.after_kw:.2f} of {load.capacity_kw:g} kW ({load.after_percent:.0f}%)"
        if load.is_overloaded:
            return NodeView(label, f"{text}, overloaded", "over", device)
        if load.is_warning:
            return NodeView(label, f"{text}, above the safe load", "over", device)
        return NodeView(label, text, "on", device)

    def side(self, side: Side, powered_text: str) -> SideView:
        """Return one side."""
        return SideView(
            [self.node(node) for node in side.sources], self.node(side.bar, powered_text)
        )

    def member(self, device: Device) -> MemberView:
        """Return one device with its state in words."""
        if device.pk in self.impact.failed:
            state = FAILED
        elif device.pk in self.power.down | self.power.path_unpowered:
            state = DOWN
        elif device.pk in self.power.lost_redundancy:
            state = RISK
        else:
            state = OK
        return MemberView(device, state, self.blades.get(device.pk, []))

    def box(self, box: Box, label: str, by_rack: bool) -> BoxView:
        """Return one rack or device."""
        equipment = [self.member(d) for d in self._viewable(box.device_ids)]
        # PDUs that lost their power are expected here, so only failed ones are listed.
        pdus = [self.member(d) for d in self._viewable(box.pdu_ids & self.impact.failed)]
        count = {s: sum(m.state == s for m in equipment) for s in (FAILED, DOWN, RISK)}
        failed = [m.device for m in pdus + equipment if m.state == FAILED]
        if count[RISK]:
            state = "risk"
        else:
            state = "down" if count[DOWN] or failed else "ok"

        risk = down = note = failed_text = ""
        if by_rack:
            risk = f"{count[RISK]} at risk" if count[RISK] else ""
            down = f"{count[DOWN]} down" if count[DOWN] else ""
            if len(failed) == 1:
                failed_text = f"{_without_prefix(str(failed[0]), label)} failed"
            elif failed:
                failed_text = f"{len(failed)} failed"
            if state == "ok":
                note = "Direct feed" if box.is_direct and not any(box.taps) else OK
        else:
            risk = "Without backup" if count[RISK] else ""
            down = DOWN if count[DOWN] else ""
            failed_text = FAILED if failed else ""
            blades = sum(len(m.blades) for m in equipment)
            if blades:
                note = f"+ {blades} blade{'s' if blades > 1 else ''}"
            elif state == "ok":
                note = OK

        taps = [tap or "none" for tap in box.taps] + ["none"]
        return BoxView(
            label, state, risk, down, failed_text, note, taps[0], taps[1], pdus + equipment
        )

    def _viewable(self, ids: frozenset[int]) -> list[Device]:
        """Return the devices of these ids that the user may view, by name."""
        return sorted((self.devices[i] for i in ids if i in self.devices), key=str)


def _without_prefix(name: str, prefix: str) -> str:
    """Shorten "A02-left-PDU" to "left-PDU" in the box of rack A02."""
    return name.removeprefix(f"{prefix}-") or name


def _short_names(devices: list[Device]) -> dict[int, str]:
    """Drop what all names have in common up to a dash, e.g. "dc1-p1-a2-"."""
    names = [str(device) for device in devices]
    # The names are text, not paths, so a prefix per character is right here.
    cut = commonprefix(names).rfind("-") + 1 if len(names) > 1 else 0  # noqa: RUF071
    return {device.pk: str(device)[cut:] for device in devices}


def build_diagram_view(
    impact: Impact,
    topology: PowerTopology,
    viewable: QuerySet[Device],
    viewable_feeds: QuerySet[PowerFeed],
) -> DiagramView | None:
    """Return the diagram, or None when the failure affects no power or it does not fit.

    The page names the panel of each feed, so leave out the feeds of hidden panels.
    """
    if not (impact.power.down or impact.power.lost_redundancy):
        return None
    involved = {inlet.device_id for inlet in topology.inlets} | topology.parents.keys()
    devices = {
        device.pk: device
        for device in viewable.filter(pk__in=involved).select_related("rack", "device_type")
    }
    layout: Diagram | None = build_diagram(
        topology,
        impact,
        racks={pk: device.rack_id for pk, device in devices.items()},
        names={pk: str(device) for pk, device in devices.items()},
    )
    if layout is None:
        return None

    feed_ids = {n.feed_id for side in layout.sides for n in side.sources if n.feed_id is not None}
    feeds = {
        feed.pk: feed
        for feed in viewable_feeds.filter(pk__in=feed_ids).select_related("power_panel")
    }
    builder = _Builder(impact, topology, devices, feeds)

    if layout.by_rack:
        racks: dict[int, Rack] = {d.rack_id: d.rack for d in devices.values() if d.rack_id}
        labels = {rack_id: rack.name for rack_id, rack in racks.items()} | {None: "No rack"}
    else:
        labels = _short_names([devices[box.id] for box in layout.boxes])
    boxes = [builder.box(box, labels[box.id], layout.by_rack) for box in layout.boxes]
    boxes.sort(key=lambda box: (box.label == "No rack", box.label))

    sides = []
    for index, side in enumerate(layout.sides):
        carried = sum(box.taps[index] is State.ON for box in layout.boxes)
        alone = any(other.bar.state is not State.ON for other in layout.sides if other is not side)
        text = f"Carries {carried} racks" if layout.by_rack and alone else "Powered"
        sides.append(builder.side(side, text))
    return DiagramView(layout.by_rack, sides[0], sides[1] if len(sides) > 1 else None, boxes)
