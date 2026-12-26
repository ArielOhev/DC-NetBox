"""Tests of the power calculation. They need only Python, no NetBox:

python3 -m unittest discover -s plugins/netbox-impact-simulation/tests
"""

import sys
import types
import unittest
from dataclasses import replace
from pathlib import Path

# The plugin package imports NetBox, so load the calculation as its own package.
ROOT = Path(__file__).resolve().parent.parent / "netbox_impact_simulation" / "impact"
package = types.ModuleType("impact")
package.__path__ = [str(ROOT)]
sys.modules["impact"] = package

from impact.engine import Impact, Topology, simulate  # noqa: E402
from impact.power import Inlet, Outlet, PowerTopology, is_last_supply  # noqa: E402


class Site:
    """Builds a topology from device names, and gives results back as names."""

    def __init__(self) -> None:
        """Start with an empty site."""
        self.ids: dict[str, int] = {}
        self.inlets: list[Inlet] = []
        self.outlets: list[Outlet] = []
        self.parents: dict[int, int] = {}
        self.inactive: set[int] = set()

    def id(self, name: str) -> int:
        """Return the id of a device, creating it on first use."""
        return self.ids.setdefault(name, len(self.ids) + 1)

    def add(self, name: str, *sources: str | None, draw: float | None = 0) -> None:
        """Add a device with one inlet per source: a device, "feed", or None if not cabled."""
        for source in sources:
            outlet_ids: tuple[int, ...] = ()
            if source not in (None, "feed"):
                parent = self.id(source)
                inlet = next(i for i in self.inlets if i.device_id == parent)
                self.outlets.append(Outlet(len(self.outlets) + 1, parent, inlet.id))
                outlet_ids = (len(self.outlets),)
            self.inlets.append(
                Inlet(
                    len(self.inlets) + 1,
                    self.id(name),
                    draw,
                    outlet_ids,
                    (self.id(name),) if source == "feed" else (),
                )
            )

    def fail(self, *names: str) -> Impact:
        """Simulate the failure of the named devices."""
        topology = Topology(
            PowerTopology(self.inlets, self.outlets, self.parents, frozenset(self.inactive))
        )
        return simulate(topology, [self.id(name) for name in names])

    def names(self, ids: frozenset[int]) -> set[str]:
        """Translate ids back to names."""
        return {name for name, device_id in self.ids.items() if device_id in ids}


def two_sided_site() -> Site:
    """Two UPS, two busways, one rack with two PDUs, and a blade chassis."""
    site = Site()
    for side in "AB":
        # The rating on the UPS input must never be counted as load.
        site.add(f"UPS-{side}", "feed", draw=200_000)
        site.add(f"Busway-{side}", f"UPS-{side}")
        site.add(f"PDU-{side}", f"Busway-{side}")
    site.add("server", "PDU-A", "PDU-B", draw=700)
    site.add("chassis", "PDU-A", "PDU-B", draw=1250)
    site.add("console", "PDU-A")
    site.parents[site.id("blade")] = site.id("chassis")
    site.id("patch-panel")
    return site


class PowerImpactTest(unittest.TestCase):
    """What goes down, what loses redundancy, and where the load goes."""

    def setUp(self) -> None:
        """Use the same two-sided site in every test."""
        self.site = two_sided_site()

    def load(self, impact: Impact, name: str) -> tuple[float, float]:
        """Return the load of one device as (before, after) in watts."""
        change = impact.power.loads[self.site.id(name)]
        return change.before_w, change.after_w

    def test_ups_failure(self) -> None:
        """Single-corded equipment goes down, dual-corded equipment stays up."""
        impact = self.site.fail("UPS-A")
        power = impact.power
        self.assertEqual(self.site.names(power.down), {"console"})
        self.assertEqual(self.site.names(power.lost_redundancy), {"server", "chassis"})
        self.assertEqual(self.site.names(power.path_unpowered), {"Busway-A", "PDU-A"})
        self.assertEqual(self.site.names(power.children_lost_redundancy), {"blade"})
        self.assertEqual(power.children_down, frozenset())
        self.assertEqual(self.load(impact, "UPS-A"), (1950, 0))
        self.assertEqual(self.load(impact, "UPS-B"), (1950, 3900))
        self.assertEqual(self.load(impact, "PDU-B"), (1950, 3900))
        still_fed_by = power.still_fed_by[self.site.id("server")]
        self.assertEqual(self.site.names(still_fed_by), {"PDU-B"})

    def test_side_without_single_corded_equipment(self) -> None:
        """Nothing goes down when only the second side of dual-corded gear fails."""
        power = self.site.fail("UPS-B").power
        self.assertEqual(power.down, frozenset())
        self.assertEqual(self.site.names(power.lost_redundancy), {"server", "chassis"})

    def test_double_failure_across_levels(self) -> None:
        """A UPS plus a PDU on the other side takes the whole rack down."""
        impact = self.site.fail("UPS-A", "PDU-B")
        power = impact.power
        self.assertEqual(self.site.names(power.down), {"server", "chassis", "console"})
        self.assertEqual(power.lost_redundancy, frozenset())
        self.assertEqual(self.site.names(power.children_down), {"blade"})
        self.assertEqual(self.load(impact, "UPS-B"), (1950, 0))
        self.assertEqual(
            self.site.names(power.out_of_service),
            set(self.site.ids) - {"patch-panel", "UPS-B", "Busway-B"},
        )

    def test_failed_device_is_not_also_affected(self) -> None:
        """Two devices of the same path: both failed, neither listed as unpowered."""
        power = self.site.fail("UPS-A", "Busway-A").power
        self.assertEqual(self.site.names(power.path_unpowered), {"PDU-A"})

    def test_no_failure(self) -> None:
        """Without a failure nothing is affected and the load stays the same."""
        impact = self.site.fail()
        self.assertEqual(impact.power.out_of_service, frozenset())
        self.assertEqual(impact.power.lost_redundancy, frozenset())
        self.assertEqual(self.load(impact, "UPS-A"), (1950, 1950))

    def test_equipment_failure_takes_its_children_down(self) -> None:
        """The engine accepts any device, not only power path devices."""
        impact = self.site.fail("chassis")
        self.assertEqual(self.site.names(impact.power.children_down), {"blade"})
        self.assertEqual(self.load(impact, "UPS-A"), (1950, 700))

    def test_pdu_fed_directly_from_the_building(self) -> None:
        """A PDU that bypasses the UPS keeps running: cables count, names do not."""
        self.site.add("PDU-A-bypass", "feed")
        self.site.add("other-console", "PDU-A-bypass")
        self.assertNotIn(self.site.id("other-console"), self.site.fail("UPS-A").power.down)

    def is_last_supply(self, pdu: str, *failed: str) -> bool:
        """Tell if the PDU is the last supply of what it feeds, after a failure."""
        power = PowerTopology(self.site.inlets, self.site.outlets, self.site.parents)
        impact = self.site.fail(*failed)
        return is_last_supply(power, impact.power, impact.failed, self.site.id(pdu))

    def test_last_supply(self) -> None:
        """The other side is the last supply, on every level of it."""
        self.assertFalse(self.is_last_supply("PDU-B"))
        for name in ("PDU-B", "Busway-B", "UPS-B"):
            self.assertTrue(self.is_last_supply(name, "UPS-A"))
        self.assertFalse(self.is_last_supply("PDU-A", "UPS-A"), "it feeds nothing any more")

    def test_last_supply_next_to_a_building_feed(self) -> None:
        """Equipment that also has its own building feed does not go down."""
        self.site.add("cooler", "PDU-B", "feed")
        self.assertFalse(self.is_last_supply("PDU-B", "UPS-A"))

    def test_last_supply_of_a_transfer_switch(self) -> None:
        """A transfer switch with a second input keeps running, one without it does not."""
        self.site.add("switch-1", "PDU-B")
        self.site.add("router", "switch-1")
        self.assertTrue(self.is_last_supply("PDU-B", "UPS-A"))
        self.site.add("switch-2", "PDU-B", "feed")
        self.assertFalse(self.is_last_supply("PDU-B", "UPS-A"))

    def test_equipment_without_power_before_is_not_reported(self) -> None:
        """A device that was never cabled is not a result of the failure."""
        self.site.add("spare-PDU", None)
        self.site.add("spare-server", "spare-PDU", draw=500)
        power = self.site.fail("UPS-A", "UPS-B").power
        self.assertTrue(
            {"spare-PDU", "spare-server"}.isdisjoint(self.site.names(power.out_of_service))
        )

    def test_uncabled_power_supply(self) -> None:
        """One cable out of two power supplies: down with it, and it carries the full draw."""
        self.site.add("half-cabled", "PDU-A", None, draw=100)
        impact = self.site.fail("PDU-A")
        self.assertIn(self.site.id("half-cabled"), impact.power.down)
        self.assertEqual(self.load(impact, "PDU-A"), (2150, 0))

    def test_unequal_power_supplies(self) -> None:
        """The surviving power supply takes over exactly the share of the lost one."""
        site = Site()
        for side in "AB":
            site.add(f"PDU-{side}", "feed")
        site.add("switch", "PDU-A", draw=513)
        site.add("switch", "PDU-B", draw=512)
        change = site.fail("PDU-A").power.loads[site.id("PDU-B")]
        self.assertEqual((change.before_w, change.after_w), (512, 1025))

    def test_outlet_that_is_switched_off(self) -> None:
        """A disabled outlet feeds nothing, so its equipment runs on the other side only."""
        site = Site()
        for side in "AB":
            site.add(f"PDU-{side}", "feed")
        site.add("server", "PDU-A", "PDU-B", draw=100)
        site.outlets[0] = replace(site.outlets[0], enabled=False)
        impact = site.fail("PDU-B")
        self.assertEqual(site.names(impact.power.down), {"server"})
        self.assertEqual(impact.power.loads[site.id("PDU-B")].before_w, 200)

    def test_inlet_on_two_outlets(self) -> None:
        """One outlet of the two belongs to a device without power ports: no crash, no power."""
        inlets = [Inlet(1, 1, feed_ids=(1,)), Inlet(2, 3, 50, (1, 2))]
        outlets = [Outlet(1, 1, 1), Outlet(2, 2)]
        impact = simulate(Topology(PowerTopology(inlets, outlets, {})), [1])
        self.assertEqual(impact.power.down, {3})
        self.assertEqual(impact.power.loads[1].before_w, 50)
        self.assertEqual(impact.power.loads[2].before_w, 0)

    def test_failed_device_without_feed(self) -> None:
        """Equipment on a PDU without a live feed is unknown, not unaffected."""
        self.site.add("dead-PDU", None)
        self.site.add("dead-server", "dead-PDU")
        power = self.site.fail("dead-PDU").power
        self.assertEqual(self.site.names(power.failed_without_feed), {"dead-PDU"})
        self.assertEqual(self.site.fail("PDU-A").power.failed_without_feed, frozenset())

    def test_chassis_with_outlets(self) -> None:
        """Blades follow a chassis that also has power outlets of its own."""
        self.site.add("fan-tray", "chassis")
        self.assertEqual(
            self.site.names(self.site.fail("PDU-A").power.children_lost_redundancy), {"blade"}
        )
        power = self.site.fail("PDU-A", "PDU-B").power
        self.assertEqual(self.site.names(power.children_down), {"blade"})
        self.assertEqual(self.site.names(power.path_unpowered), {"chassis"})

    def test_blade_with_uncabled_power_port(self) -> None:
        """A power port that is not cabled does not separate a blade from its chassis."""
        self.site.add("blade", None)
        power = self.site.fail("PDU-A", "PDU-B").power
        self.assertEqual(self.site.names(power.children_down), {"blade"})

    def test_transfer_switch(self) -> None:
        """A power path device that loses one of two inputs is reported, and keeps feeding."""
        self.site.add("transfer-switch", "PDU-A", "PDU-B")
        self.site.add("router", "transfer-switch", draw=100)
        # Its outlet runs on whichever input has power.
        self.site.outlets[-1] = replace(self.site.outlets[-1], inlet_id=None)
        impact = self.site.fail("UPS-A")
        power = impact.power
        self.assertEqual(self.site.names(power.path_lost_redundancy), {"transfer-switch"})
        self.assertNotIn(self.site.id("router"), power.down)
        self.assertEqual(self.load(impact, "PDU-B"), (2000, 4000))

    def test_inactive_device(self) -> None:
        """A PDU that is offline supplies nothing, so its equipment runs on one side."""
        self.site.inactive = {self.site.id("PDU-B")}
        power = self.site.fail("UPS-A").power
        self.assertEqual(self.site.names(power.down), {"server", "chassis", "console"})

    def test_missing_draw(self) -> None:
        """Equipment without a draw value counts as 0 W and is reported."""
        self.site.add("switch", "PDU-A", "PDU-B", draw=None)
        impact = self.site.fail("UPS-A")
        self.assertEqual(self.site.names(impact.power.without_draw), {"switch"})
        self.assertEqual(self.load(impact, "UPS-B"), (1950, 3900))

    def test_cabling_loop(self) -> None:
        """Two PDUs that feed each other have no power and do not hang the calculation."""
        inlets = [Inlet(1, 1, 0, (2,)), Inlet(2, 2, 0, (1,)), Inlet(3, 3, 50, (1,))]
        outlets = [Outlet(1, 1, 1), Outlet(2, 2, 2)]
        power = simulate(Topology(PowerTopology(inlets, outlets, {})), [1]).power
        self.assertEqual(power.down, frozenset())


if __name__ == "__main__":
    unittest.main()
