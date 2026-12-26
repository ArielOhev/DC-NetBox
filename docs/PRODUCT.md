# Product

**DC-Netbox-Lab** models a small data center (`DC01`, Tel Aviv: 16 racks, about 190 devices) in NetBox, and automates the work around it. NetBox is the single source of truth: what is installed, where it stands, what feeds it and how it is connected.

## Who it is for

- **Data center teams**, who want to see what a DCIM tool built on open source can do before they buy or replace one.
- **Engineers who review the project**, who want readable automation and a data model they can check.

## What it does

| Question | Answered by |
| :--- | :--- |
| Where is a device, and what is in this rack? | NetBox racks, locations and device types |
| Which PDU, busway and UPS feed a device? | Real power cables, end to end |
| What happens if a UPS, a PDU, a switch, a fiber panel or a server fails? | **Simulate Impact** tab on the device page |
| Which racks are over the safe load? | `scripts/rack_utilization_alert.py` |
| Is every device redundant, documented and within the rack weight? | `playbooks/report_*.yml` |
| Is there something on the network that nobody documented? | NetBox Diode and Orb discovery |

## What it is not

- Not a monitoring system: loads are planned values from NetBox, not live measurements.
- Not a production data center: only five switches really run, in EVE-NG. All other devices exist in NetBox only.
- Not highly available: one server runs everything, with database backups next to it.

## How we know it works

`./scripts/verify.sh` runs the automated tests and compares the live NetBox with the expected results. It fails when NetBox and the documented design differ.
