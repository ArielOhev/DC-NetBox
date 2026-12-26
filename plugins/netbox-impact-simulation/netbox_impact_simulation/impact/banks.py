"""Split the load of a rack over the banks of its rack PDUs, for the rack editor.

Knows nothing about NetBox. The result has the shape that netbox-rack-design
expects from a distribution script.

A device is counted in full on every PDU that feeds it, not half on each. That is
the load the bank has to carry when the other side fails, which is the question
in a 2N rack.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

# Bank of a PDU without banks: the whole PDU is one bank.
WHOLE_PDU = "1"


@dataclass(frozen=True, slots=True)
class Pdu:
    """One rack PDU."""

    # name as shown above the banks.
    name: str
    # capacity_w is what the whole PDU can carry; the banks share it equally.
    capacity_w: float
    # banks from the first to the last, such as "1 L1" (bank 1 on phase L1).
    banks: tuple[str, ...]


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
    # ports is shown by the editor as it is.
    ports: Sequence[Mapping] = field(default_factory=tuple)


def bank_units(banks: Sequence[str], height: int) -> dict[str, list[int]]:
    """Divide the rack units over the banks, with the first bank at the top."""
    units = list(range(height, 0, -1))
    size, extra = divmod(len(units), len(banks))
    result = {}
    for index, bank in enumerate(banks):
        count = size + (index < extra)
        result[bank], units = sorted(units[:count]), units[count:]
    return result


def side_letters(names: Iterable[str]) -> dict[str, str]:
    """Return a letter per PDU: left is a, right is b, any other the next free one."""
    letters: dict[str, str] = {}
    free = list("cdefghijklmnopqrstuvwxyz")
    for name in sorted(names):
        side = next((s for word, s in (("left", "a"), ("right", "b")) if word in name.lower()), "")
        letters[name] = side if side and side not in letters.values() else free.pop(0)
    return letters


def distribute(
    pdus: Sequence[Pdu],
    consumers: Iterable[Consumer],
    height: int,
    warning_percent: float,
) -> dict | None:
    """Return the load of every bank, or None when the rack has no PDU."""
    if not pdus:
        return None
    letters = side_letters(pdu.name for pdu in pdus)
    result = {}
    for pdu in sorted(pdus, key=lambda pdu: letters[pdu.name]):
        units = bank_units(pdu.banks, height)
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

    total = 0.0
    for consumer in consumers:
        total += consumer.draw_w
        for name, bank_name, watts in _shares(consumer, result):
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


def _shares(consumer: Consumer, pdus: Mapping[str, dict]) -> list[tuple[str, str, float]]:
    """Return (PDU, bank, watts) for one device.

    With cables: the real banks. Several supplies on one PDU share the load.
    Without: the bank next to the device, on one side or on two, which is only an
    estimate until somebody chooses an outlet.
    """
    plugs = [
        plug for plug in consumer.plugs if plug[0] in pdus and plug[1] in pdus[plug[0]]["banks"]
    ]
    if plugs:
        per_pdu = Counter(name for name, _ in plugs)
        return [(name, bank, consumer.draw_w / per_pdu[name]) for name, bank in plugs]
    sides = list(pdus)[: min(consumer.supplies, 2)]
    return [
        (name, bank_name, consumer.draw_w)
        for name in sides
        for bank_name, bank in pdus[name]["banks"].items()
        if consumer.unit in bank["units"]
    ]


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
