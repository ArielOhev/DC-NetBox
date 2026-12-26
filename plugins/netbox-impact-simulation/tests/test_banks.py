"""Tests of the load per PDU bank. They need only Python, no NetBox."""

import sys
import types
import unittest
from pathlib import Path

# The plugin package imports NetBox, so load the calculation as its own package.
ROOT = Path(__file__).resolve().parent.parent / "netbox_impact_simulation" / "impact"
if "impact" not in sys.modules:
    package = types.ModuleType("impact")
    package.__path__ = [str(ROOT)]
    sys.modules["impact"] = package

from impact.banks import (  # noqa: E402
    Consumer,
    Pdu,
    bank_names,
    bank_units,
    distribute,
    side_letters,
    unique_name,
)

BANKS = ("1 L1", "2 L1", "3 L2", "4 L2", "5 L3", "6 L3")
LEFT = Pdu("R1-left-PDU", 22000, BANKS)
RIGHT = Pdu("R1-right-PDU", 22000, BANKS)
SMALL = Pdu("R1-right-PDU", 3700, ("1",))


def loads(result: dict) -> dict[tuple[str, str], float]:
    """Return the watts of every bank that carries something."""
    return {
        (name, bank_name): bank["allocated_power"] + bank["planned_power"]
        for name, pdu in result["pdus"].items()
        for bank_name, bank in pdu["banks"].items()
        if bank["devices"]
    }


class BankTests(unittest.TestCase):
    """The load per bank."""

    def test_no_pdu(self) -> None:
        """A rack without a PDU has nothing to show."""
        self.assertIsNone(distribute([], [Consumer("srv", 100, 5, 2)], 42, 80))

    def test_every_unit_has_one_bank(self) -> None:
        """The banks cover the rack without a gap, with bank 1 at the top."""
        units = bank_units(BANKS, 42)
        self.assertEqual(units["1 L1"], list(range(36, 43)))
        self.assertEqual(units["6 L3"], list(range(1, 8)))
        for height in (42, 45, 48):
            covered = [unit for bank in bank_units(BANKS, height).values() for unit in bank]
            self.assertEqual(sorted(covered), list(range(1, height + 1)))

    def test_cable_wins_over_position(self) -> None:
        """A cabled device counts in full on the bank of each of its cables."""
        plugs = (("R1-left-PDU", "1 L1"), ("R1-right-PDU", "3 L2"))
        result = distribute([LEFT, RIGHT], [Consumer("srv", 1400, 1, 2, plugs=plugs)], 42, 80)
        self.assertEqual(
            loads(result), {("R1-left-PDU", "1 L1"): 1400, ("R1-right-PDU", "3 L2"): 1400}
        )

    def test_moved_device_uses_the_bank_beside_it(self) -> None:
        """Without a cable the position decides: U8 is beside bank 5."""
        result = distribute([LEFT, RIGHT], [Consumer("srv", 1400, 8, 2)], 42, 80)
        self.assertEqual(
            loads(result), {("R1-left-PDU", "5 L3"): 1400, ("R1-right-PDU", "5 L3"): 1400}
        )

    def test_one_supply_uses_one_side(self) -> None:
        """A device with one supply does not load the other PDU."""
        result = distribute([LEFT, RIGHT], [Consumer("lcd", 50, 8, 1)], 42, 80)
        self.assertEqual(loads(result), {("R1-left-PDU", "5 L3"): 50})

    def test_two_supplies_on_one_pdu_share(self) -> None:
        """Four supplies, two on each side: a PDU carries the device once, not twice."""
        plugs = tuple((pdu.name, bank) for pdu in (LEFT, RIGHT) for bank in ("1 L1", "3 L2"))
        result = distribute([LEFT, RIGHT], [Consumer("srv", 2000, 1, 4, plugs=plugs)], 42, 80)
        self.assertEqual(set(loads(result).values()), {1000})
        self.assertEqual(len(loads(result)), 4)

    def test_cable_to_another_rack_is_ignored(self) -> None:
        """A PDU that is not in this rack must not break the picture."""
        plugs = (("R9-left-PDU", "1 L1"),)
        result = distribute([LEFT], [Consumer("srv", 100, 42, 1, plugs=plugs)], 42, 80)
        self.assertEqual(loads(result), {("R1-left-PDU", "1 L1"): 100})

    def test_device_without_a_unit(self) -> None:
        """Nothing is invented for a device that is not in a unit."""
        self.assertEqual(loads(distribute([LEFT], [Consumer("x", 100, None, 1)], 42, 80)), {})

    def test_states_and_warning(self) -> None:
        """Up to 80% is fine, then a warning, and above the limit an overload."""
        for watts, state in ((2900, "ok"), (2960, "warn"), (3700, "warn"), (3701, "overload")):
            result = distribute([SMALL], [Consumer("srv", watts, 1, 1)], 42, 80)
            self.assertEqual(result["pdus"][SMALL.name]["banks"]["1"]["state"], state)
            self.assertEqual(result["rack"]["alarm"], state == "overload")

    def test_phases_and_capacity(self) -> None:
        """Six banks on three phases, and a PDU without banks."""
        result = distribute([SMALL, LEFT], [], 42, 80)["pdus"]
        self.assertEqual([pdu["phase"] for pdu in result.values()], [3, 1])
        self.assertEqual(result["R1-left-PDU"]["banks"]["1 L1"]["max_power"], 3667)
        self.assertEqual(result["R1-right-PDU"]["banks"]["1"]["max_power"], 3700)

    def test_planned_device_is_counted_apart(self) -> None:
        """The editor shows planned load apart from the load of today."""
        result = distribute([SMALL], [Consumer("new", 500, 1, 1, planned=True)], 42, 80)
        bank = result["pdus"][SMALL.name]["banks"]["1"]
        self.assertEqual((bank["planned_power"], bank["allocated_power"]), (500, 0))

    def test_side_letters(self) -> None:
        """Left is always A and right always B, also when a side has two PDUs."""
        self.assertEqual(side_letters(["x-right-PDU"]), {"x-right-PDU": "b"})
        self.assertEqual(
            side_letters(["x-right-PDU", "x-left-PDU", "x-left-PDU2", "z"]),
            {"x-left-PDU": "a", "x-left-PDU2": "c", "x-right-PDU": "b", "z": "d"},
        )
        self.assertEqual(side_letters(["AP8886", "x-left-PDU"]), {"x-left-PDU": "a", "AP8886": "b"})

    def test_added_pdu_takes_over_the_free_supply(self) -> None:
        """Replace the right PDU: the server is still cabled to the left one only."""
        new = Pdu("AP8886", 22000, BANKS, planned=True)
        cabled = Consumer("srv", 1400, 8, 2, plugs=(("R1-left-PDU", "1 L1"),))
        self.assertEqual(
            loads(distribute([LEFT, new], [cabled], 42, 80)),
            {("R1-left-PDU", "1 L1"): 1400, ("AP8886", "5 L3"): 1400},
        )
        # On a PDU that is already there, the missing cable is a fact.
        self.assertEqual(
            loads(distribute([LEFT, RIGHT], [cabled], 42, 80)), {("R1-left-PDU", "1 L1"): 1400}
        )

    def test_added_pdu_gets_nothing_without_a_free_supply(self) -> None:
        """One supply, or both on the same PDU: there is nothing left to connect."""
        new = Pdu("AP8886", 22000, BANKS, planned=True)
        for supplies in (1, 2):
            plugs = (("R1-left-PDU", "1 L1"),) * supplies
            result = distribute([LEFT, new], [Consumer("x", 100, 8, supplies, plugs=plugs)], 42, 80)
            self.assertEqual({name for name, _ in loads(result)}, {"R1-left-PDU"})

    def test_chosen_side(self) -> None:
        """The side chosen in the editor counts, unless there is a real cable."""
        for sides, names in ((("b",), {RIGHT.name}), (("a", "b"), {LEFT.name, RIGHT.name})):
            result = distribute([LEFT, RIGHT], [Consumer("x", 100, 8, 1, sides=sides)], 42, 80)
            self.assertEqual({name for name, _ in loads(result)}, names)
        cabled = Consumer("x", 100, 8, 1, plugs=((LEFT.name, "1 L1"),), sides=("b",))
        self.assertEqual(
            loads(distribute([LEFT, RIGHT], [cabled], 42, 80)), {(LEFT.name, "1 L1"): 100}
        )

    def test_pdus_with_the_same_name_stay_apart(self) -> None:
        """Two added PDUs without a name are both called after their model."""
        names: list[str] = []
        for _ in range(3):
            names.append(unique_name("AP8886", names))
        self.assertEqual(names, ["AP8886", "AP8886 (2)", "AP8886 (3)"])
        pdus = [Pdu(name, 22000, BANKS, planned=True) for name in names[:2]]
        result = distribute(pdus, [Consumer("srv", 1400, 8, 2)], 42, 80)
        self.assertEqual([pdu["feed_letter"] for pdu in result["pdus"].values()], ["a", "b"])
        self.assertEqual(len(loads(result)), 2)

    def test_edited_outlet_text_is_not_a_bank(self) -> None:
        """One outlet with another text does not lower the limit of the banks."""
        texts = [f"Bank {bank.replace(' ', ' / ')}" for bank in BANKS]
        self.assertEqual(bank_names([*texts, "reserved", ""]), BANKS)
        self.assertEqual(bank_names(["", "reserved"]), ("1",))
        self.assertEqual(bank_names([]), ())
        # A device on that outlet stays on its PDU, on the bank beside it.
        device = Consumer("srv", 100, 8, 1, plugs=((RIGHT.name, "1"),))
        self.assertEqual(
            loads(distribute([LEFT, RIGHT], [device], 42, 80)), {(RIGHT.name, "5 L3"): 100}
        )

    def test_rack_that_starts_at_another_unit(self) -> None:
        """The banks follow the unit numbers of the rack."""
        units = bank_units(BANKS, 42, 10)
        self.assertEqual((max(units["1 L1"]), min(units["6 L3"])), (51, 10))


if __name__ == "__main__":
    unittest.main()
