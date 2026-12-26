"""Network layer: which data links fall, and which devices lose their connections.

A link runs from one interface to another, end to end. It may pass through any
number of patch panels, and it falls when one of its ends or one of those
panels is out of service.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Port:
    """An interface that is cabled to something."""

    id: int
    device_id: int


@dataclass(frozen=True, slots=True)
class Link:
    """A working connection between two interfaces."""

    a: Port
    # None when the link leaves the site, e.g. to a circuit of a provider.
    b: Port | None
    # Devices that the cables pass through between the two ends, e.g. panels.
    through: tuple[int, ...] = ()

    @property
    def end_devices(self) -> frozenset[int]:
        """Return the devices that this link connects."""
        return frozenset(port.device_id for port in (self.a, self.b) if port)

    @property
    def devices(self) -> frozenset[int]:
        """Return every device that the link depends on."""
        return self.end_devices.union(self.through)


@dataclass(frozen=True, slots=True)
class OpenPath:
    """An interface whose cables do not reach another interface.

    It is not a link, so it is never counted as one. It is reported, because
    otherwise a device with incomplete documentation looks like it has no cables.
    """

    port: Port
    through: tuple[int, ...] = ()

    @property
    def devices(self) -> frozenset[int]:
        """Return every device that the path touches."""
        return frozenset((self.port.device_id, *self.through))


@dataclass(frozen=True, slots=True)
class NetworkTopology:
    """All data connections of the site."""

    # Every link is listed once.
    links: Sequence[Link] = ()
    open_paths: Sequence[OpenPath] = ()
    # Devices that are not in operation: their links are down to begin with.
    inactive: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class DeviceLinks:
    """Links of one surviving device, before and after the failure."""

    before: int
    after: int


@dataclass(frozen=True, slots=True)
class NetworkImpact:
    """Fallen links, and the surviving devices that used them."""

    links_down: tuple[Link, ...]
    # Device id -> its links. Both hold only devices that still run.
    isolated: Mapping[int, DeviceLinks]
    reduced: Mapping[int, DeviceLinks]
    # Incomplete paths through a device that is out of service.
    open_paths: tuple[OpenPath, ...]


def _links_per_device(links: Sequence[Link]) -> Counter[int]:
    """Count the links of every device that is an end of one."""
    return Counter(device_id for link in links for device_id in link.end_devices)


def simulate_network(topology: NetworkTopology, out_of_service: frozenset[int]) -> NetworkImpact:
    """Compare the links before and after the given devices go out of service."""
    working = [link for link in topology.links if not link.devices & topology.inactive]
    down = [link for link in working if link.devices & out_of_service]
    surviving = [link for link in working if not link.devices & out_of_service]

    before, after = _links_per_device(working), _links_per_device(surviving)
    changed = {
        device_id: DeviceLinks(before[device_id], after[device_id])
        for device_id in _links_per_device(down)
        if device_id not in out_of_service
    }
    return NetworkImpact(
        links_down=tuple(down),
        isolated={d: links for d, links in changed.items() if not links.after},
        reduced={d: links for d, links in changed.items() if links.after},
        open_paths=tuple(p for p in topology.open_paths if p.devices & out_of_service),
    )
