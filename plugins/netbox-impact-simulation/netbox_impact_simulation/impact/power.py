"""Power layer: which devices lose power, and where their load moves to.

Power flows feed -> inlet -> outlet -> inlet -> ... along the real cables. A
device with outlets (UPS, busway, PDU) is part of the power path; any other
device with inlets is equipment that consumes power.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Inlet:
    """A power port."""

    id: int
    device_id: int
    # Planned draw in watts. Ignored on power path devices, where NetBox users
    # often store the rating of the device and not a consumption.
    # None when NetBox has no value, which counts as 0.
    draw_w: float | None = 0
    # Outlets at the far end of the cable.
    outlet_ids: tuple[int, ...] = ()
    # Active building power feeds at the far end of the cable.
    feed_ids: tuple[int, ...] = ()

    @property
    def has_feed(self) -> bool:
        """True when a building power feed supplies this inlet."""
        return bool(self.feed_ids)


@dataclass(frozen=True, slots=True)
class Outlet:
    """A power outlet."""

    id: int
    device_id: int
    # Inlet that supplies this outlet. None means any inlet of the device.
    inlet_id: int | None = None
    # False when the outlet is switched off or faulty.
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class PowerTopology:
    """All power connections of the site."""

    inlets: Sequence[Inlet]
    outlets: Sequence[Outlet]
    # Child device id -> parent device id, e.g. a blade and its chassis.
    parents: Mapping[int, int]
    # Devices that are not in operation: they neither supply nor use power.
    inactive: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class LoadChange:
    """Load of one power path device in watts, before and after the failure."""

    before_w: float
    after_w: float


@dataclass(frozen=True, slots=True)
class PowerImpact:
    """Affected device ids. A device that had no power to begin with is never listed."""

    # Failed power path devices that had no live feed to begin with. What hangs
    # on them cannot be judged, so "nothing affected" would be misleading.
    failed_without_feed: frozenset[int]
    # Power path devices that did not fail themselves but lost their supply.
    path_unpowered: frozenset[int]
    # Power path devices with several inputs that lost one, e.g. a transfer switch.
    path_lost_redundancy: frozenset[int]
    # Equipment that lost every feed.
    down: frozenset[int]
    # Equipment that lost at least one feed and still runs on what is left.
    lost_redundancy: frozenset[int]
    # Child devices, which share the fate of their parent.
    children_down: frozenset[int]
    children_lost_redundancy: frozenset[int]
    # Every power path device id -> its load.
    loads: Mapping[int, LoadChange]
    # Equipment in lost_redundancy -> power path devices that still feed it.
    still_fed_by: Mapping[int, frozenset[int]]
    # All devices without power or failed: the starting point for other layers.
    out_of_service: frozenset[int]
    # Inlets that still get power after the failure.
    live_inlets: frozenset[int]
    # Powered equipment with a power port that has no draw value, so the loads
    # are too low by an unknown amount.
    without_draw: frozenset[int]


class _PowerGraph:
    """Lookup tables over a PowerTopology, shared by the before and after passes."""

    def __init__(self, topology: PowerTopology) -> None:
        """Index the topology once."""
        self.inlets = {inlet.id: inlet for inlet in topology.inlets}
        self.outlets = {outlet.id: outlet for outlet in topology.outlets}
        self.path_devices = {outlet.device_id for outlet in topology.outlets}
        # Plain dicts read with .get(): a lookup must never add a key.
        self.device_inlets: dict[int, list[Inlet]] = {}
        self.device_outlets: dict[int, list[Outlet]] = {}
        self.outlet_consumers: dict[int, list[int]] = {}
        for inlet in topology.inlets:
            self.device_inlets.setdefault(inlet.device_id, []).append(inlet)
            for outlet_id in inlet.outlet_ids:
                self.outlet_consumers.setdefault(outlet_id, []).append(inlet.id)
        for outlet in topology.outlets:
            self.device_outlets.setdefault(outlet.device_id, []).append(outlet)

    def live_inlets(self, dead: frozenset[int]) -> set[int]:
        """Return the inlets that get power, following it down from the feeds.

        Working down from the feeds means a loop in the cabling cannot power itself.
        """
        live: set[int] = set()
        queue = [inlet.id for inlet in self.inlets.values() if inlet.has_feed]
        while queue:
            inlet_id = queue.pop()
            inlet = self.inlets[inlet_id]
            if inlet_id in live or inlet.device_id in dead:
                continue
            live.add(inlet_id)
            for outlet in self.device_outlets.get(inlet.device_id, ()):
                if outlet.enabled and outlet.inlet_id in (None, inlet_id):
                    queue.extend(self.outlet_consumers.get(outlet.id, ()))
        return live

    def powered_devices(self, live: set[int]) -> set[int]:
        """Return the devices with at least one live inlet."""
        return {self.inlets[inlet_id].device_id for inlet_id in live}

    def supplies(self, outlet: Outlet, live: set[int]) -> list[Inlet]:
        """Return the live inlets behind an outlet; empty means it is dead."""
        if not outlet.enabled:
            return []
        return [
            inlet
            for inlet in self.device_inlets.get(outlet.device_id, ())
            if inlet.id in live and outlet.inlet_id in (None, inlet.id)
        ]

    def live_sources(self, inlet: Inlet, live: set[int]) -> list[Outlet]:
        """Return the outlets that really supply an inlet right now."""
        outlets = (self.outlets[i] for i in inlet.outlet_ids if i in self.outlets)
        return [outlet for outlet in outlets if self.supplies(outlet, live)]

    def loads(self, live: set[int]) -> dict[int, float]:
        """Return the watts that flow through each power path device.

        A device keeps drawing the same total: the share of a dead inlet moves
        in equal parts to the inlets that are still live.
        """
        loads: dict[int, float] = defaultdict(float)
        for device_id, inlets in self.device_inlets.items():
            if device_id in self.path_devices:
                continue
            alive = [inlet for inlet in inlets if inlet.id in live]
            if not alive:
                continue
            moved = sum(inlet.draw_w or 0 for inlet in inlets if inlet.id not in live) / len(alive)
            for inlet in alive:
                self._add_upstream(inlet, (inlet.draw_w or 0) + moved, live, loads, frozenset())
        return loads

    def _add_upstream(
        self,
        inlet: Inlet,
        watts: float,
        live: set[int],
        loads: dict[int, float],
        visited: frozenset[int],
    ) -> None:
        """Add a load to every device between this inlet and the building feeds."""
        # A feed takes its own share when an inlet has both kinds of source.
        sources = [s for s in self.live_sources(inlet, live) if s.device_id not in visited]
        for outlet in sources:
            share = watts / (len(sources) + inlet.has_feed)
            loads[outlet.device_id] += share
            supplies = self.supplies(outlet, live)
            for supply in supplies:
                self._add_upstream(
                    supply, share / len(supplies), live, loads, visited | {outlet.device_id}
                )


def simulate_power(topology: PowerTopology, failed: frozenset[int]) -> PowerImpact:
    """Compare the power state before and after the given devices fail."""
    graph = _PowerGraph(topology)
    live_before = graph.live_inlets(topology.inactive)
    live_after = graph.live_inlets(topology.inactive | failed)
    powered_after = graph.powered_devices(live_after)
    powered_before = graph.powered_devices(live_before)
    unpowered = powered_before - powered_after - failed

    lost_a_feed = {graph.inlets[i].device_id for i in live_before - live_after}
    still_running = lost_a_feed & powered_after
    lost_redundancy = still_running - graph.path_devices

    # A child that gets power through its own ports is judged by those, like any device.
    children = {c: p for c, p in topology.parents.items() if c not in powered_before | failed}
    children_down = {c for c, p in children.items() if p in unpowered | failed}
    children_lost = {c for c, p in children.items() if p in still_running}

    before, after = graph.loads(live_before), graph.loads(live_after)
    return PowerImpact(
        failed_without_feed=frozenset((failed & graph.path_devices) - powered_before),
        path_unpowered=frozenset(unpowered & graph.path_devices),
        path_lost_redundancy=frozenset(still_running & graph.path_devices),
        down=frozenset(unpowered - graph.path_devices),
        lost_redundancy=frozenset(lost_redundancy),
        children_down=frozenset(children_down),
        children_lost_redundancy=frozenset(children_lost),
        loads={d: LoadChange(before.get(d, 0), after.get(d, 0)) for d in graph.path_devices},
        still_fed_by={
            device_id: frozenset(
                outlet.device_id
                for inlet in graph.device_inlets[device_id]
                if inlet.id in live_after
                for outlet in graph.live_sources(inlet, live_after)
            )
            for device_id in lost_redundancy
        },
        out_of_service=frozenset(failed | unpowered | children_down),
        live_inlets=frozenset(live_after),
        without_draw=frozenset(
            inlet.device_id
            for inlet in topology.inlets
            if inlet.draw_w is None and inlet.device_id in powered_before - graph.path_devices
        ),
    )


def is_last_supply(
    topology: PowerTopology, impact: PowerImpact, failed: Set[int], pdu: int
) -> bool:
    """Tell if everything that a UPS or PDU still feeds goes down when it fails as well."""
    after = simulate_power(topology, frozenset(failed | {pdu})).live_inlets
    device = {inlet.id: inlet.device_id for inlet in topology.inlets}
    losing = {device[i] for i in impact.live_inlets - after} - {pdu}
    return bool(losing) and losing.isdisjoint(device[i] for i in after)
