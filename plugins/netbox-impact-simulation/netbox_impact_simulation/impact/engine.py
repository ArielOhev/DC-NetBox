"""Entry point of the calculation: failed devices in, affected devices out.

Each kind of impact is a layer in its own module. Power is the first one. The
network layer takes `power.out_of_service` as its starting point, since a
switch without power also takes its links down.
"""

from collections.abc import Collection
from dataclasses import dataclass, field

from .network import NetworkImpact, NetworkTopology, simulate_network
from .power import PowerImpact, PowerTopology, simulate_power


@dataclass(frozen=True, slots=True)
class Topology:
    """Everything the layers need to know about the site, one field per layer."""

    power: PowerTopology
    network: NetworkTopology = field(default_factory=NetworkTopology)


@dataclass(frozen=True, slots=True)
class Impact:
    """Result of one simulation, one field per layer."""

    failed: frozenset[int]
    power: PowerImpact
    network: NetworkImpact


def simulate(topology: Topology, failed: Collection[int]) -> Impact:
    """Return what happens when all the given device ids fail at the same time."""
    failed = frozenset(failed)
    power = simulate_power(topology.power, failed)
    network = simulate_network(topology.network, power.out_of_service)
    return Impact(failed=failed, power=power, network=network)
