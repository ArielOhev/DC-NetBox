"""Tests of the network calculation. They need only Python, no NetBox."""

import unittest

# Loads the calculation without NetBox, so it has to be the first import.
from test_power import two_sided_site

from impact.engine import Topology, simulate  # isort: skip
from impact.network import Link, NetworkImpact, NetworkTopology, OpenPath, Port  # isort: skip
from impact.power import PowerTopology  # isort: skip


class NetworkImpactTest(unittest.TestCase):
    """Two switches with a panel between them, on a site with two power sides."""

    def setUp(self) -> None:
        """Cable the server to both switches; switch-2 has power from side A only."""
        self.site = two_sided_site()
        self.site.add("switch-1", "PDU-A", "PDU-B")
        self.site.add("switch-2", "PDU-A")
        self.links = [
            self.link("switch-1", "switch-2", "panel-1", "panel-2"),
            self.link("server", "switch-1"),
            self.link("server", "switch-2", "panel-1"),
        ]
        self.open_paths: list[OpenPath] = []
        self.inactive: set[str] = set()

    def port(self, name: str) -> Port:
        """Return a new port of a device; the engine does not compare port ids."""
        return Port(0, self.site.id(name))

    def link(self, a: str, b: str | None, *through: str) -> Link:
        """Return a link between two devices, or to the outside."""
        panels = tuple(self.site.id(name) for name in through)
        return Link(self.port(a), self.port(b) if b else None, panels)

    def fail(self, *names: str) -> NetworkImpact:
        """Simulate the failure of the named devices."""
        inactive = frozenset(self.site.id(name) for name in self.inactive)
        topology = Topology(
            PowerTopology(self.site.inlets, self.site.outlets, self.site.parents, inactive),
            NetworkTopology(self.links, self.open_paths, inactive),
        )
        return simulate(topology, [self.site.id(name) for name in names]).network

    def counts(self, rows: dict) -> dict[str, tuple[int, int]]:
        """Return device name -> links before and after."""
        names = {device_id: name for name, device_id in self.site.ids.items()}
        return {names[i]: (links.before, links.after) for i, links in rows.items()}

    def test_switch_failure(self) -> None:
        """Its links fall, and the neighbours keep the links to the other switch."""
        network = self.fail("switch-1")
        self.assertEqual(network.links_down, (self.links[0], self.links[1]))
        self.assertEqual(self.counts(network.reduced), {"switch-2": (2, 1), "server": (2, 1)})
        self.assertEqual(network.isolated, {})

    def test_panel_failure(self) -> None:
        """Every link through the panel falls, also when the panel is not an end."""
        network = self.fail("panel-1")
        self.assertEqual(network.links_down, (self.links[0], self.links[2]))
        self.assertEqual(self.counts(network.isolated), {"switch-2": (2, 0)})
        self.assertEqual(self.counts(network.reduced), {"switch-1": (2, 1), "server": (2, 1)})

    def test_server_failure(self) -> None:
        """The failed device itself is not listed as a device without links."""
        network = self.fail("server")
        self.assertEqual(network.links_down, (self.links[1], self.links[2]))
        self.assertEqual(self.counts(network.reduced), {"switch-1": (2, 1), "switch-2": (2, 1)})

    def test_isolated_by_two_failures(self) -> None:
        """A server that loses both switches has no link left."""
        network = self.fail("switch-1", "switch-2")
        self.assertEqual(self.counts(network.isolated), {"server": (2, 0)})

    def test_power_failure_takes_links_down(self) -> None:
        """A switch that loses its only feed takes its links with it."""
        network = self.fail("PDU-A")
        self.assertEqual(network.links_down, (self.links[0], self.links[2]))
        self.assertEqual(self.counts(network.reduced), {"switch-1": (2, 1), "server": (2, 1)})

    def test_blade_follows_chassis(self) -> None:
        """A blade that goes down with its chassis takes its own links down."""
        self.links.append(self.link("blade", "switch-1"))
        network = self.fail("chassis")
        self.assertEqual(network.links_down, (self.links[3],))

    def test_link_to_the_outside(self) -> None:
        """A link to a provider counts for the one device that it has."""
        self.links = [self.link("switch-1", None, "panel-1")]
        self.assertEqual(self.counts(self.fail("panel-1").isolated), {"switch-1": (1, 0)})

    def test_link_within_one_device(self) -> None:
        """A loop cable is one link of its device, not two."""
        self.links = [self.link("switch-1", "switch-1", "panel-1")]
        self.assertEqual(self.counts(self.fail("panel-1").isolated), {"switch-1": (1, 0)})

    def test_inactive_device(self) -> None:
        """A link to a switch that is offline was down already, so it cannot fall."""
        self.inactive = {"switch-2"}
        network = self.fail("switch-1")
        self.assertEqual(network.links_down, (self.links[1],))
        self.assertEqual(self.counts(network.isolated), {"server": (1, 0)})

    def test_open_path(self) -> None:
        """An incomplete path is reported, but it is not a link."""
        self.open_paths = [OpenPath(self.port("console"), (self.site.id("panel-2"),))]
        network = self.fail("panel-2")
        self.assertEqual(network.open_paths, tuple(self.open_paths))
        self.assertNotIn(self.site.id("console"), network.isolated)
        self.assertEqual(self.fail("panel-1").open_paths, ())


if __name__ == "__main__":
    unittest.main()
