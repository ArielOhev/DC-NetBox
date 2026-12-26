"""Split the load of a rack over the banks of its rack PDUs, for the rack editor.

Knows nothing about NetBox. The result has the shape that netbox-rack-design
expects from a distribution script.

A device is counted in full on every PDU that feeds it, not half on each. That is
the load the bank has to carry when the other side fails, which is the question
in a 2N rack.
"""

import re
from collections import Counter
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from string import ascii_lowercase

# Bank of a PDU without banks: the whole PDU is one bank.
WHOLE_PDU = "1"

# How a device type describes the bank and the phase of an outlet.
BANK = re.compile(r"^Bank (\d+) / (L[123])$")


@dataclass(frozen=True, slots=True)
class Pdu:
    """One rack PDU."""

    # name as shown above the banks.
    name: str
    # capacity_w is what the whole PDU can carry; the banks share it equally.
    capacity_w: float
    # banks from the first to the last, such as "1 L1" (bank 1 on phase L1).
    banks: tuple[str, ...]
    # planned: the design adds it, so nothing is cabled to it yet.
    planned: bool = False


@dataclass(frozen=True, slots=True)
class Consumer:
    """One device that draws power."""

    # name as shown in the editor.
    name: str
    # draw_w of the whole device, all power supplies together.
    draw_w: float
    # unit is the lowest rack unit, or None when it is not in a unit.
    unit: int | None
    # supplies is the number of power supplies.
    supplies: int
    # planned devices are counted apart from the ones that are already there.
    planned: bool = False
    # plugs has one (PDU name, bank) for each cabled supply. Empty when the design
    # moves the device: its cables of today say nothing about the new place.
    plugs: tuple[tuple[str, str], ...] = ()
    # sides are the letters of the PDUs chosen in the editor. Empty is automatic.
    sides: tuple[str, ...] = ()
    # ports is shown by the editor as it is.
    ports: Sequence[Mapping] = field(default_factory=tuple)


def bank_of(description: str) -> str:
    """Return the bank and phase, such as "1 L1", or the one bank of a plain PDU."""
    match = BANK.match(description or "")
    return f"{match[1]} {match[2]}" if match else WHOLE_PDU


def bank_names(descriptions: Iterable[str]) -> tuple[str, ...]:
    """Return the banks of a PDU from its outlets, or nothing without outlets.

    An outlet with another text is not a bank of its own: that would lower the
    limit of all the real ones.
    """
    found = {bank_of(description) for description in descriptions}
    return tuple(sorted(found - {WHOLE_PDU} or found))


def unique_name(name: str, taken: Container[str]) -> str:
    """Return the name, with a number when another PDU of the rack already has it."""
    result, number = name, 2
    while result in taken:
        result, number = f"{name} ({number})", number + 1
    return result


def bank_units(banks: Sequence[str], height: int, first: int = 1) -> dict[str, list[int]]:
    """Divide the rack units over the banks, with the first bank at the top."""
    units = list(range(first + height - 1, first - 1, -1))
    size, extra = divmod(len(units), len(banks))
    result = {}
    for index, bank in enumerate(banks):
        count = size + (index < extra)
        result[bank], units = sorted(units[:count]), units[count:]
    return result


def side_letters(names: Iterable[str]) -> dict[str, str]:
    """Return a letter per PDU: left is a, right is b, any other the next free one.

    So a new PDU that has no name yet takes the side that is empty.
    """
    ordered = sorted(names)
    letters: dict[str, str] = {}
    for word, letter in (("left", "a"), ("right", "b")):
        side = next((n for n in ordered if word in n.lower() and n not in letters), None)
        if side is not None:
            letters[side] = letter
    free = (letter for letter in ascii_lowercase if letter not in set(letters.values()))
    return letters | {name: next(free) for name in ordered if name not in letters}


def distribute(
    pdus: Sequence[Pdu],
    consumers: Iterable[Consumer],
    height: int,
    warning_percent: float,
    first_unit: int = 1,
) -> dict | None:
    """Return the load of every bank, or None when the rack has no PDU."""
    if not pdus:
        return None
    letters = side_letters(pdu.name for pdu in pdus)
    result = {}
    for pdu in sorted(pdus, key=lambda pdu: letters[pdu.name]):
        units = bank_units(pdu.banks, height, first_unit)
        result[pdu.name] = {
            "feed_name": pdu.name,
            "feed_letter": letters[pdu.name],
            "feed_source": "real",
            "phase": 3 if len({bank.split()[-1] for bank in pdu.banks}) >= 3 else 1,
            "allocated_draw": round(pdu.capacity_w),
            "power_bank_count": len(pdu.banks),
            "banks": {
                bank: {
                    "max_power": round(pdu.capacity_w / len(pdu.banks)),
                    "allocated_power": 0.0,
                    "planned_power": 0.0,
                    "util_pct": 0.0,
                    "state": "ok",
                    "units": units[bank],
                    "devices": [],
                }
                for bank in pdu.banks
            },
        }

    planned = {pdu.name for pdu in pdus if pdu.planned}
    total = 0.0
    for consumer in consumers:
        total += consumer.draw_w
        for name, bank_name, watts in _shares(consumer, result, planned):
            bank = result[name]["banks"][bank_name]
            bank["planned_power" if consumer.planned else "allocated_power"] += watts
            bank["devices"].append(
                {
                    "name": consumer.name,
                    "ru": consumer.unit,
                    "draw_w": watts,
                    "status": "planned" if consumer.planned else "active",
                    "ports": list(consumer.ports),
                }
            )
    warnings = _rate(result, warning_percent)
    return {
        "scheme": "",
        "pdu_location": None,
        "pdus": result,
        "rack": {
            "power_limitation_w": None,
            "power_consumption_w": total,
            "alarm": bool(warnings),
            "warnings": warnings,
        },
    }


def _shares(
    consumer: Consumer, pdus: Mapping[str, dict], planned: Container[str]
) -> list[tuple[str, str, float]]:
    """Return (PDU, bank, watts) for one device.

    With cables: the real banks. Several supplies on one PDU share the load.
    Without: the bank beside the device, which is only an estimate until somebody
    chooses an outlet. A supply that is left over beside the cabled ones is
    estimated only on a PDU that the design adds; on a PDU that is already there,
    a missing cable is a fact.
    """
    plugs = [plug for plug in consumer.plugs if plug[0] in pdus]
    per_pdu = Counter(name for name, _ in plugs)
    shares = []
    for name, bank in plugs:
        # The text of this outlet names no bank, but its PDU is known.
        known = bank if bank in pdus[name]["banks"] else _bank_beside(consumer, pdus[name])
        if known:
            shares.append((name, known, consumer.draw_w / per_pdu[name]))

    free = min(consumer.supplies - len(plugs), 2 - len(per_pdu))
    names = [name for name in pdus if not plugs or (name in planned and name not in per_pdu)]
    if consumer.sides:
        names = [name for name in names if pdus[name]["feed_letter"] in consumer.sides]
        free = free if plugs else len(names)
    for name in names[: max(free, 0)]:
        bank = _bank_beside(consumer, pdus[name])
        if bank:
            shares.append((name, bank, consumer.draw_w))
    return shares


def _bank_beside(consumer: Consumer, pdu: Mapping) -> str | None:
    """Return the bank at the height of the device, or None when it has no unit."""
    return next(
        (name for name, bank in pdu["banks"].items() if consumer.unit in bank["units"]), None
    )


def _rate(pdus: Mapping[str, dict], warning_percent: float) -> list[str]:
    """Set the state of every bank and return a line for each one that is too full."""
    warnings = []
    for name, pdu in pdus.items():
        for bank_name, bank in pdu["banks"].items():
            load, limit = bank["allocated_power"] + bank["planned_power"], bank["max_power"]
            bank["util_pct"] = load / limit * 100 if limit else 0.0
            if load > limit:
                bank["state"] = "overload"
                warnings.append(
                    f"{name} bank {bank_name}: {load:.0f} W of {limit} W if the other side fails"
                )
            elif bank["util_pct"] >= warning_percent:
                bank["state"] = "warn"
    return warnings
