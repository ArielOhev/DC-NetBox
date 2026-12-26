"""Tests of the diagram layout. They need only Python, no NetBox."""

import unittest

# Loads the calculation without NetBox, so it has to be the first import.
from test_power import Site

from impact.diagram import Diagram, State, build_diagram  # isort: skip
from impact.engine import Topology, simulate  # isort: skip
from impact.power import Inlet, Outlet, PowerTopology  # isort: skip


class DiagramTest(unittest.TestCase):
    """Two racks behind busways, and rack R3 fed straight from the building."""

    def setUp(self) -> None:
        """Build the site; every rack has a server on both PDUs and a console on A."""
        self.site = Site()
        self.racks: dict[int, int | None] = {}
        for side in "AB":
            self.site.add(f"UPS-{side}", "feed")
            self.site.add(f"Busway-{side}", f"UPS-{side}")
        for rack in (1, 2, 3):
            for side in "AB":
                self.site.add(f"R{rack}-{side}", "feed" if rack == 3 else f"Busway-{side}")
            self.site.add(f"server-{rack}", f"R{rack}-A", f"R{rack}-B", draw=100)
            self.site.add(f"console-{rack}", f"R{rack}-A")
            for name in (f"server-{rack}", f"console-{rack}"):
                self.racks[self.site.id(name)] = rack

    def draw(self, *failed: str) -> Diagram | None:
        """Return the diagram of a failure."""
        power = PowerTopology(self.site.inlets, self.site.outlets, self.site.parents)
        impact = simulate(Topology(power), [self.site.id(name) for name in failed])
        names = {device_id: name for name, device_id in self.site.ids.items()}
        return build_diagram(power, impact, self.racks, names)

    def bars(self, diagram: Diagram) -> list[tuple[str, State]]:
        """Return the name and state of the bar of each side."""
        names = {device_id: name for name, device_id in self.site.ids.items()}
        return [(names[side.bar.device_id], side.bar.state) for side in diagram.sides]

    def taps(self, diagram: Diagram) -> dict[int | None, tuple[State | None, ...]]:
        """Return the lines of every box."""
        return {box.id: box.taps for box in diagram.boxes}

    def test_ups(self) -> None:
        """A UPS failure is drawn by rack, on the busways, with side A on top."""
        diagram = self.draw("UPS-A")
        self.assertTrue(diagram.by_rack)
        self.assertEqual(self.bars(diagram), [("Busway-A", State.OFF), ("Busway-B", State.ON)])
        self.assertEqual([n.state for n in diagram.sides[0].sources], [State.ON, State.FAILED])
        self.assertIsNotNone(diagram.sides[0].sources[0].feed_id)
        on_both = (State.OFF, State.ON)
        self.assertEqual(self.taps(diagram), {1: on_both, 2: on_both, 3: (None, None)})

    def test_side_order(self) -> None:
        """Side A stays on top when side B fails."""
        self.assertEqual(self.bars(self.draw("UPS-B"))[0], ("Busway-A", State.ON))

    def test_pdu(self) -> None:
        """A PDU failure is drawn by device, with the whole chain above the PDU."""
        diagram = self.draw("R1-A")
        self.assertFalse(diagram.by_rack)
        self.assertEqual(self.bars(diagram), [("R1-A", State.FAILED), ("R1-B", State.ON)])
        self.assertEqual(len(diagram.sides[0].sources), 3)
        self.assertEqual(
            self.taps(diagram),
            {
                self.site.id("server-1"): (State.OFF, State.ON),
                self.site.id("console-1"): (State.OFF, None),
            },
        )

    def test_direct_feed(self) -> None:
        """A PDU without a busway has only the building feed above it."""
        [feed] = self.draw("R3-B").sides[1].sources
        self.assertIsNotNone(feed.feed_id)

    def test_two_racks(self) -> None:
        """PDUs in two racks are drawn by rack, and each rack keeps its failed PDU."""
        diagram = self.draw("R1-A", "R3-B")
        self.assertTrue(diagram.by_rack)
        pdus = {box.id: box.pdu_ids for box in diagram.boxes}
        self.assertIn(self.site.id("R1-A"), pdus[1])
        self.assertIn(self.site.id("R3-B"), pdus[3])
        self.assertEqual(self.taps(diagram)[1], (State.OFF, State.ON))

    def test_failure_elsewhere_is_drawn(self) -> None:
        """A failed server in another rack forces the view by rack, or it would be missing."""
        self.assertTrue(self.draw("R1-A", "server-2").by_rack)

    def test_both_sides(self) -> None:
        """Without any side, no box has a live line."""
        taps = self.taps(self.draw("UPS-A", "UPS-B"))
        self.assertEqual(taps[1], (State.OFF, State.OFF))

    def test_no_power_effect(self) -> None:
        """A failed server has no power diagram."""
        self.assertIsNone(self.draw("server-1"))

    def test_hidden_equipment(self) -> None:
        """Equipment that the caller leaves out is not in any box."""
        del self.racks[self.site.id("server-1")]
        drawn = {i for box in self.draw("UPS-A").boxes for i in box.device_ids}
        self.assertNotIn(self.site.id("server-1"), drawn)

    def test_three_sides(self) -> None:
        """A third supply side does not fit, so nothing is drawn."""
        self.site.add("Busway-C", "feed")
        self.site.add("R2-C", "Busway-C")
        self.site.add("router", "R2-C")
        self.racks[self.site.id("router")] = 2
        self.assertIsNone(self.draw("UPS-A"))

    def test_source_without_power_port(self) -> None:
        """Equipment on a device with outlets and no power port does not stop the drawing."""
        strip = self.site.id("strip")
        self.site.outlets.append(Outlet(len(self.site.outlets) + 1, strip))
        lamp = self.site.id("lamp")
        outlet_id = self.site.outlets[-1].id
        self.site.inlets.append(Inlet(len(self.site.inlets) + 1, lamp, outlet_ids=(outlet_id,)))
        self.racks[lamp] = 4
        boxes = {box.id: box for box in self.draw("UPS-A").boxes}
        self.assertEqual(boxes[4].taps, (None, None))
        self.assertFalse(boxes[4].is_direct)
        self.assertTrue(boxes[3].is_direct)
        self.assertFalse(boxes[1].is_direct)

    def test_one_bar_above_the_other(self) -> None:
        """A server plugged straight into a busway does not turn one chain into two sides."""
        site = self.site = Site()
        site.add("UPS-A", "feed")
        site.add("Busway-A", "UPS-A")
        site.add("R1-A", "Busway-A")
        site.add("server-1", "R1-A")
        site.add("server-2", "Busway-A")
        self.racks = {site.id("server-1"): 1, site.id("server-2"): 2}
        self.assertIsNone(self.draw("UPS-A"))

    def test_two_supplies_in_the_chain(self) -> None:
        """A busway with two inputs is not a simple chain, so nothing is drawn."""
        busway = self.site.id("Busway-A")
        self.site.inlets.append(Inlet(len(self.site.inlets) + 1, busway, feed_ids=(99,)))
        self.assertIsNone(self.draw("UPS-B"))


if __name__ == "__main__":
    unittest.main()
