# DC1 Lab Design

Engineering reference for `DC-Netbox-Lab`: facility hierarchy, rack and device model, the end-to-end 2N power chain, tooling roles, lab addressing, and the verification stages used to build `DC01` under Site `Tel Aviv`.

---

## 1. Scope

`DC-Netbox-Lab` models `DC01` in `Tel Aviv` with NetBox v4.7 as the Source of Truth:

- **Site & Location tree:** `Site: Tel Aviv` → `Location: DC01` → `Server-Room-01` → `POD-1` & `POD-2` → `ROW-A` & `ROW-B`, across **16 racks** (`A01`–`A08`, `B01`–`B08`).
- **Facility layout:** a single server room (`Server-Room-01`) housing the racks, UPS units, busways, and all distribution gear. There is no separate electrical room, as in many small/edge data centers.
- **2N power architecture:** two fully independent paths (A and B), from building switchboards and feeds through UPS units and busways down to rack PDUs and dual-PSU devices.
- **Automation & discovery:** Python (`pynetbox`) for bulk provisioning and power utilization auditing, Ansible (`netbox.netbox`) for dynamic inventory, compliance reports and SSH fact checks, and **NetBox Diode** + **Orb** for live discovery against `EVE-NG`.
- **Out of scope:** VLAN segmentation and routing. The data cables between the switches are modeled as physical links only (see [Data cabling](#data-cabling)); no server has a documented network link.

---

## 2. Location Hierarchy

A Rack's name is just its own number (`A01`, `B05`, …): it does not repeat the Row or POD name, because NetBox already records that through the Rack's own Location field. The same applies one level up: a Row is named just `ROW-A` / `ROW-B`, and which POD it belongs to is its parent Location, not part of its name.

```mermaid
graph TD
    S[Site: Tel Aviv] --> DC[Location: DC01]
    DC --> SR[Location: Server-Room-01]
    SR --> P1[Location: POD-1]
    SR --> P2[Location: POD-2]
    P1 --> P1A[Location: ROW-A]
    P1 --> P1B[Location: ROW-B]
    P2 --> P2A[Location: ROW-A]
    P2 --> P2B[Location: ROW-B]
    P1A --> R1["Rack: A01..A04"]
    P1B --> R2["Rack: B01..B04"]
    P2A --> R3["Rack: A05..A08"]
    P2B --> R4["Rack: B05..B08"]
```

A larger, multi-building site would add `BLD-A` → `FL-01` locations between the Site and the rooms; `DC01` is small enough that one Location directly under the Site holds everything.

---

## 3. Racks, Devices & Naming

- **16 racks total:** `POD-1` holds `A01`–`A04` and `B01`–`B04`; `POD-2` holds `A05`–`A08` and `B05`–`B08`. Rack numbers are sequential across the whole site, not reset per POD.
- **Equipment layout:** a Top-of-Rack switch (U42, front), 2–3 rack servers (U10–U20), and two vertical 0U rack PDUs (left and right, rear) in every rack; Core switches only in `A01` (POD-1) and `A05` (POD-2), so losing one POD never takes down both Cores. Every ToR has two uplinks, one to each Core (32 uplink cables total), giving full redundancy without a spine layer.
- **TIA-942 tags:** `MDA` on the two Core racks, `EDA` on all the others (Tags on the Rack, not separate Locations).

| Object | Naming Pattern | Example |
| :--- | :--- | :--- |
| Site | City name | `Tel Aviv` |
| Facility / Room / POD / Row | Nested `Location` objects | `DC01` → `Server-Room-01` → `POD-1` → `ROW-A` |
| Rack | `<A/B><01-08>`, sequential site-wide | `A01`, `B05` |
| Rack PDU | `<rack>-<left/right>-PDU` | `A01-left-PDU`, `A01-right-PDU` |
| Power Panel | `Power-<A/B>` | `Power-A`, `Power-B` |
| Power Feed | `Power-To-UPS-<A/B>` | `Power-To-UPS-A`, `Power-To-UPS-B` |
| UPS | `UPS-<A/B>` | `UPS-A`, `UPS-B` |
| Busway | `Busway-<A/B>` | `Busway-A`, `Busway-B` |
| Busway Tap-Off (`PowerOutlet`) | `<rack>-<L/R>` | `A01-L`, `A01-R` |

---

## 4. Power Chain & Audit Model

Side A (`Power-A` → `Power-To-UPS-A` → `UPS-A` → `Busway-A` → `<rack>-L` → `<rack>-left-PDU`) feeds the left side of every rack; Side B (`Power-B` → `Power-To-UPS-B` → `UPS-B` → `Busway-B` → `<rack>-R` → `<rack>-right-PDU`) feeds the right side. Racks `A01` and `A02` are the exception, see [below](#two-ways-to-feed-a-rack). This follows how a real track busway (e.g. Starline) distributes power: the busway is a continuous Device, and each rack gets its own tap-off box clipped onto it, modeled as a **PowerOutlet directly on the Busway Device** (one per rack per side, 16 each) so the Busway → PDU link is a real Cable like every other hop in the chain.

```mermaid
graph LR
    PA[Power-A] --> PFA[Power-To-UPS-A] --> UPSA[UPS-A] --> BWA[Busway-A] --> TLA["&lt;rack&gt;-L"] --> PDUL["&lt;rack&gt;-left-PDU"] --> PSUL[Device PSUs L]
    PB[Power-B] --> PFB[Power-To-UPS-B] --> UPSB[UPS-B] --> BWB[Busway-B] --> TRR["&lt;rack&gt;-R"] --> PDUR["&lt;rack&gt;-right-PDU"] --> PSUR[Device PSUs R]
```

### Two ways to feed a rack

The power is modeled in two ways on purpose, to show both of them in NetBox:

| Racks | Path to each rack PDU | What it shows |
| :--- | :--- | :--- |
| `A03`-`A08`, `B01`-`B08` | Building panel → UPS → busway tap-off → PDU | The full 2N chain, end to end |
| `A01`, `A02` | Building panel → one Power Feed per PDU (`A01-L`, `A01-R`, `A02-L`, `A02-R`) → PDU | **Power Utilization** on the rack page |

NetBox calculates a rack's Power Utilization only from Power Feeds that are assigned to that rack. A PDU behind a busway has no such feed, so its rack always shows 0%. `A01` and `A02` have their own feeds (three-phase, 400V, 32A), so their pages show the real figure.

The consequence: `A01` and `A02` do not depend on a UPS or a busway. A simulated UPS failure does not affect them.

`A02-right-PDU` is a different model on purpose: a single-phase `AP8959EU3` instead of an `AP8886`. It was used to test switching an outlet off and on over SNMP. Its outlet numbers in NetBox differ from the inventory sheet, so do not run `create_server_power_cables.py --move A02-right-PDU`.

#### Balance between the phases

An `AP8886` has six banks of outlets, two on each phase, and each bank has its own 16A breaker (3,667 W). When one side of a rack fails, the PDU on the other side carries every device in full, so that is the load a bank must be able to take.

In the racks with several servers (`A03`, `A05`-`A07`, `B02`, `B03`, `B05`-`B07`) and in `B01` the outlets in the inventory sheet spread the devices over L1, L2 and L3 as evenly as the devices allow. With one side failed, the fullest bank is at 68% (the UCS chassis in `B01` and in `B02`) and the others are at 57% or less. A device uses the same outlet number on the left and the right PDU. What remains uneven comes from the devices: a UCS chassis (2,500 W) is one load that cannot be split, and it needs a C19 outlet. The access switches in `A03`, `A07`, `B03` and `B07` have no power draw in NetBox and count as 0 W; they are on L1, which has the lowest load in those racks.

To change the balance, edit the outlet columns in the sheet and run the script for the PDUs that changed, first with `--dry-run`:

```bash
python scripts/create_server_power_cables.py --move A03-left-PDU --move A03-right-PDU --dry-run
```

To undo it, run the same command with the sheet from before the change. With `--inventory` the script handles only the racks of the PDUs in `--move`:

```bash
git show <commit>:data/Inventory/DC1_ROW_A_B_Inventory_Plan-v1.xlsx > /tmp/previous.xlsx
python scripts/create_server_power_cables.py --inventory /tmp/previous.xlsx --move A03-left-PDU --move A03-right-PDU
```

### Modeling decisions

- **Building supply is a Power Panel + Power Feed, separate from the UPS.** Each side has its own main switchboard (`Power-A`, `Power-B`) at Location `DC01` (building level, not the server room), each with one Power Feed cabled into its UPS's `Input` power port, and one for the PDU on its side of `A01` and of `A02`. Two separate switchboards, rather than one panel with two feeds, means there is no single point of failure above the UPS, as in a real 2N / Tier III-IV design. The building panels, feeds and their 6 cables are set up by hand in the NetBox UI, not by a script; `scripts/create_power_infrastructure.py` knows their names only so its old-model teardown never deletes them.
- **Feed spec:** AC, 3-phase, 400V, 630A breaker. The `UPS-A/B` DeviceType (Galaxy VL 200kVA) draws ~289A at 400V three-phase (200,000W / (400V × √3)), so the breaker is sized with roughly 2.2x headroom over that draw, to cover battery charging and inrush, at a max utilization of 80%. NetBox requires a feed type: A is `primary`, B is `redundant`, which is only NetBox's label; both sides stay Active-Active.
- **Feed utilization comes from `allocated_draw`.** NetBox 4.7 shows a feed's load by walking the chain down from the UPS `Input` port and summing each device power port's `allocated_draw` (any port with its own draw values set stops the walk there). Until the end devices' power ports have `allocated_draw` set, the feeds show 0VA, which is missing data, not a broken chain.
- **Device power draw** is split evenly across each device's power ports (one value per PSU for dual-PSU devices) and set on both `maximum_draw` and `allocated_draw`. Passive gear (ODFs, patch panels, KVM consoles) and blade servers (which draw through their chassis, not their own port) stay at 0/unset.
- **UPS and Busway are Devices**, giving them a device type, power ports, and power outlets, so the UPS → Busway link is a real power cable. NetBox has no dedicated busway object, so the busway is a Device with role `busway`.
- **Each tap-off is a Device-level PowerOutlet** on the Busway (not from the shared Busway DeviceType template, since `Busway-A` and `Busway-B` each need their own different set of 16 outlets), with `power_port` set to that Busway's own `Input` port.

### Audit model (`scripts/rack_utilization_alert.py`)

- **Per-PSU draw & exclusions:** active device power draw (`allocated_draw`, with `maximum_draw` as fallback) is summed per PDU in kW. Blades (`blade`/`parent_device`) and passive/console roles (`patch-panel`, `odf`, `kvm-console`) are excluded from load totals; an active device missing draw data is reported as an informational note, not an error.
- **2N capacity & threshold:** the reference capacity is the smallest PDU in the rack, because each PDU has to carry the whole rack when the other one fails: `22.00 kW` for an `AP8886`, `3.70 kW` for the single-phase `AP8959EU3`. The overload threshold is 80% of it. `NO REDUNDANCY` is flagged when fewer than two PDUs are present on a rack, and `OVERLOAD (>80%)` sets a non-zero exit code (`--strict` also fails on `NO REDUNDANCY`).
- **Dynamic hierarchy & power path tracing:** the script climbs each rack's real `Location` chain (row, pod, room, with `N/A` fallback) and Site, traces power paths up to the connected UPS (showing a partial chain, or an empty value, when unconnected), and writes the full report to `--csv`.

### Data cabling

161 fiber cables connect the switches through the fiber panels: switch, `ODF` in the rack, the two central `HDF` panels in rack `Z01`, `ODF` in the other rack, switch. Together they form 21 complete links between switches; most of the other cables are trunks between panels that no equipment uses yet. The `iDRAC` port of `dc1-p1-a2-dell-srv01` is cabled too, but ends at an open panel port.

15 copper cables (Cat6) connect four servers to the access switches of racks `A07` and `A08`:

| Server | First link | Second link |
| :--- | :--- | :--- |
| `dc1-p2-a7-dell-srv02`, `dc1-p2-a7-ucs-srv01`, `dc1-p2-a7-ucs-srv02` | `dc1-p2-a7-acc-sw01`, patched inside the rack | `dc1-p2-a8-acc-sw01`, through `dc1-p2-a7-pp01` and `dc1-p2-a8-pp03-from-a7` |
| `dc1-p2-a6-dell-srv02` | `dc1-p2-a8-acc-sw01`, through `dc1-p2-a6-pp01` and `dc1-p2-a8-pp02-from-a6` | None, on purpose: it shows a server that one switch failure disconnects |

These server cables are a **design**, chosen to show redundancy in Simulate Impact. They were not measured or copied from a real rack. All ports are RJ45; the 10GBASE-T ports of the UCS servers run at 1 Gb/s on these switches. The other servers have no network cable in NetBox.

The cables are listed in `data/Inventory/data_cables.csv` and rack `Z01` in `data/Inventory/Z01.yml`. `scripts/create_data_cabling.py` creates them; `--export` rewrites the cable file from NetBox.

### Simulate Impact (`plugins/netbox-impact-simulation`)

Our own small NetBox plugin. It adds a **Simulate Impact** tab to the page of every device that has power outlets, interfaces, panel ports or device bays (UPS, busway, rack PDU, switch, server, chassis, HDF, ODF), and shows what happens if that device fails. More failed devices can be added to the same simulation, e.g. `UPS-A` and `B05-right-PDU`.

The page answers in this order:

1. **Summary:** how many devices go down, how many keep running without backup, and whether the surviving side can carry the load. A UPS or PDU above 80% of its capacity is shown in red. When something cannot be shown or judged, the summary says that the result is incomplete.
2. **Diagram:** the power chain of both sides, with the affected racks between them, or the devices when a single rack is affected. Click a box to see its devices. The state is always written in words, not only shown in color.
3. **Details:** tables that open on a click.

| Details | Meaning |
| :--- | :--- |
| Down | Equipment that lost every power feed |
| Running without backup | Equipment that lost a feed and still runs, with the PDU that still feeds it |
| UPS, busway and PDUs | The ones that lost their power, and a transfer switch that lost one of its inputs |
| Load on the surviving side | kW before and after for each UPS and rack PDU that takes over load, with a warning above 80% |
| Network links down | Every data link that fell, from interface to interface, with the panels between them. Also the devices that still run but lost all or some of their links; a device on its last link is marked |
| Incomplete cabling | Ports that are cabled through a failed device, but whose cables do not reach another interface in NetBox. They are not counted as links |

- **Read-only.** No models, no migrations, no writes. See [SECURITY.md](SECURITY.md) for permissions.
- **A plugin, not a Custom Script:** Custom Scripts are deprecated in NetBox 4.7.
- **Follows the cables, not the names.** Power is followed from the building feeds down through ports, cables and the `power_port` of each outlet. A PDU that is cabled straight to a building feed is not affected by a UPS failure, whatever it is called. Feeds that are not active, outlets that are not enabled, cables that are not connected, and devices that are offline, planned, failed or in inventory supply nothing.
- **Load:** the sum of `allocated_draw` (or `maximum_draw`) of the equipment. When one power supply loses its feed, its share moves to the others. The draw on the UPS `Input` is a rating and is not counted.
- **Capacity** comes from `PLUGINS_CONFIG` in `docker/configuration/plugins.py`, by device type: UPS 200 kW, `AP8886` rack PDU 22 kW, `AP8959EU3` (16A single-phase, `A02-right-PDU`) 3.7 kW.
- **Blades** follow their chassis and are counted separately. Passive gear without power ports is never reported.
- **Links** come from the paths that NetBox traces from each interface, so a panel is followed from its front port to its rear port. A link needs connected cables, enabled ports, and devices that are in operation all the way.
- **Direct links only.** The page does not say whether a device can still reach the core through its neighbours.
- **Layers:** the calculation (`impact/`) does not import Django or NetBox. `engine.py` takes the failed devices and runs one module per layer. `network.py` starts from the `out_of_service` result of `power.py`, so a switch that loses power also takes its links down.
- **The diagram follows the cables too.** A rack that is not fed from the busway is marked "Direct feed". The diagram is drawn only when the power is affected and the site has at most two supply sides, each a simple chain. Otherwise the page shows the summary and the details without it.
- **No cascade.** When a surviving PDU is overloaded, the page warns what its breaker would take down, but does not simulate it.
- **Speed:** the number of database queries is fixed, however many devices there are.

`./scripts/verify.sh` runs the tests of the calculation and compares the live NetBox with the results expected from this design. The expected links are worked out from the cable file, separately from the plugin. The tests of the page need a NetBox with permission to create a test database: `manage.py test netbox_impact_simulation`.

### Rack editor (`netbox-rack-design`)

A drag-and-drop rack editor for planning. A planner moves, adds or removes equipment in a draft, sees the projected power of each rack, and changes nothing in the live data. It is a community plugin, pinned to `1.2.2`.

1. **Draft:** under **Rack Design > Designs**, create a design with its racks and drag the equipment in **Open editor**. **Save** stores the plan in the tables of the plugin only. The real server keeps its rack, position and cables.
2. **Approve:** set the status of the design to `Approved`. The plan is then locked, and only an approved design can be applied.
3. **Apply:** writes the plan to NetBox. For a move it creates a second device at the new position with the status `planned` and without cables; the real server stays where it is until the work is done. Before that, a GET on `/api/plugins/rack-design/designs/<id>/apply/` lists what Apply would do and writes nothing.

The example design `DEMO-A02-to-B01` moves `dc1-p1-a2-dell-srv02` (1.4 kW, 2U, 27.7 kg) from `A02` to `B01` U8. It stays a draft: do not apply it, because the device counts in this document and in the checks would change.

| Rack | Load now | Load in the design | Capacity in the editor |
| :--- | :--- | :--- | :--- |
| `A02` | 5,966 W | 4,566 W | 17,736 W, the two Power Feeds of the rack together |
| `B01` | 2,896 W | 4,296 W | 22,000 W, from `power_capacity_default_w` |

- **Load:** `allocated_draw`, or `maximum_draw` when it is empty, with a warning at 80%, like the other tools here. PDUs add nothing (`power_exclude_roles`), and blades are counted through their chassis.
- **Capacity:** a rack with its own Power Feeds (`A01`, `A02`) gets the available power of both feeds together. Each feed is limited to 40% of its breaker (8,868 W), to leave room for the other side, so the sum of 17,736 W is what **one** side can carry at 80% of its breaker. It is not the limit of `A02`, because `A02-right-PDU` itself can carry only 3,700 W. All other racks have no feed, so they get 22 kW: what one `AP8886` can carry, since one side of a 2N rack has to carry everything.
- **Banks and phases:** the strips beside the rack and the bars above it show every rack PDU, `A` on the left and `B` on the right. `B2 L1: 1400/3667 W` is bank 2, on phase L1. They follow the equipment while it is dragged. The numbers come from `rack_banks.py` in our own plugin.
  - **Load:** a device counts in full on each PDU that feeds it, not half on each. So the bar shows what the bank has to carry **if the other side fails**, and adding up the two sides gives double the load of the rack.
  - **Which bank:** the outlet of the power cable in NetBox. A device without a cable to a PDU of the rack is put on the bank beside its units, on one side or on two like its power supplies. This is always so for a device that the design moves or adds, and also for one that stays but is not cabled. The side can be chosen in the attributes of a planned device. When the design adds a PDU, the free power supplies of the cabled devices are put on it the same way. All of this is an **estimate** until an outlet is chosen. The drawing puts bank 1 at the top; it does not show where the outlets really are.
  - **Limit of a bank:** an `AP8886` has six banks, two on each phase, each with its own 16A breaker. That is 22 kW / 6 = 3,667 W. Green is below 80%, red is above the limit.
  - **`A02-right-PDU`:** a different model (`AP8959EU3`), single-phase and without banks in NetBox. Its one bar, `B1`, is therefore the **whole PDU** with its limit of 3,700 W, and has no phase. Do not compare it with bank 1 of the other PDUs. If `A02-left-PDU` fails it would have to carry 5,966 W today (161%), and still 4,566 W (123%) after the move in the example, so it is red in both. [Simulate Impact](#simulate-impact-pluginsnetbox-impact-simulation) shows the same for the live data.
- **Two different answers:** the bar of the whole rack can be green while a bank is red, because the capacity of the rack does not know the limits of its PDUs. The banks decide.
- **Device images:** the **Device images** checkbox in the toolbar shows the front and rear pictures of the device types, in the racks and in the catalog. `netbox-rack-design` has no pictures itself; our own plugin adds them (`rack_images.py`), without changing its code or its data. Each picture keeps its marks: green is added, blue is moved in, red is removed, and the place that a device leaves is faded with a cross. A model without a picture stays a plain box, and the power heatmap hides the pictures.
  - **Size:** the originals are up to 8 MB each. The editor gets a copy of 480 pixels wide, which NetBox makes once and keeps in its cache for a week.
  - **Upgrade:** this depends on names in the HTML of version `1.2.2`. After an upgrade of `netbox-rack-design`, run `manage.py test netbox_impact_simulation` on a separate copy; it fails when one of these names is gone. If that happens, only the pictures are affected.
- **Backups:** the plugin adds tables to the database. `./docker/netbox.sh restore` empties the database and loads the backup in one transaction, so a backup from before the installation also works: NetBox creates the missing tables again when it starts, and the designs are gone. If the restore fails, the data stays as it was.

`./scripts/verify.sh` checks the plugin version. When the example design exists it also checks that it is still a draft, that its server is still in `A02`, and the projected power, of the rack and of every bank, against a separate sum of the power ports and cables.

### PDU outlet control (`netbox_scripts/pdu_outlet_control.py`)

Two NetBox custom scripts switch the outlets of a rack PDU over SNMP v2c:

- **PDU Outlet Control:** one outlet of one PDU: on, off or reboot.
- **Server Power Control:** the outlet that feeds one power supply of a server. The script finds it by following the power cable in NetBox. `scripts/create_server_power_links.py` adds a **Power** button for it to the server pages.

Without **Commit changes** they only read the outlet and say what would happen. With it, they send one command and read the outlet again until the new state is confirmed.

`A02-right-PDU` is an `AP8959EU3`, not an `AP8886` like the other rack PDUs, because this was tested on it. The model is single-phase, 16A, with 24 outlets that can be switched.

It also has its own role, `PDU` (the others have `Power`), because the scripts switch only devices with that role. `scripts/create_power_infrastructure.py` keeps both differences (`SWITCHED_PDUS`).

The scripts use the primary IP of the PDU, or its OOB IP when it has none. They work from the NetBox UI only, not through the REST API. A power cable that is not `connected` in NetBox is refused.

Setup: put `PDU_SNMP_COMMUNITY` in `docker/netbox-docker/env/netbox.env` (git-ignored), rebuild the image (it needs `pysnmp`), and upload the script under **Customization > Scripts**. Custom Scripts are deprecated in NetBox 4.7, so this has to move to a plugin before an upgrade that removes them.

### Quantities

| Component | Qty | Split |
| :--- | :--- | :--- |
| Building main switchboard (Power Panel) | 2 | One per side (`Power-A`, `Power-B`), at Location `DC01` |
| Building feed (Power Feed) | 6 | One per UPS, and one per PDU in `A01` and `A02` |
| UPS | 2 | One per side, in `Server-Room-01` |
| Busway | 2 | One per side, spans the whole server room |
| Busway tap-off (PowerOutlet) | 32 | One per rack per side (16 racks × 2), 16 on each Busway |
| Rack PDU | 32 | Two per rack, 32A 3-phase (16 racks × 2) |

---

## 5. Lab Environment & Addressing

The full lab runs on one desktop in VMware Workstation, bridged (`VMnet0`) onto the home LAN `192.168.1.0/24`. There is no live demo; the deliverable is this repository and a recorded demo video.

All lab components use fixed addresses in **`192.168.1.80`–`192.168.1.99`**, reserved on the home router (outside the DHCP pool) so no home device can take a lab address. Diode's Network Discovery is scoped to the same range only, so home phones and PCs are never scanned or reach NetBox.

| Component | Platform | Resources | Network | IP |
| :--- | :--- | :--- | :--- | :--- |
| Home router | Physical | – | Gateway | `192.168.1.1` |
| `dc-lab-srv` | Ubuntu Server 26.04 LTS | Docker host (NetBox `:8000`, Diode `:8080`, net3d `:9000`) | Bridged LAN | `192.168.1.80` |
| `EVE-NG` | VM | 8 vCPU, 16 GB | Bridged `VMnet0`, `pnet0` = `Cloud0` | `192.168.1.81` |
| `CORE-01` (rack `A01`) / `CORE-02` (rack `A05`) | Cisco IOSvL2 in EVE-NG | ~1 GB each | `Vlan197` → `Cloud0` | `.91` / `.92` |
| `TOR-01` (rack `A01`) / `TOR-02` (rack `A02`) | Cisco IOSvL2 | ~1 GB each | `Vlan197` | `.93` / `.94` |
| `Switch_Test` | Cisco IOSvL2 | ~1 GB | `Vlan197` | `.99` |

> [!NOTE]
> Only these 5 switches actually run in EVE-NG. The rest of `DC1` (16 racks' worth) exists only in NetBox, as in a real data center where most documented gear is rarely touched. `Switch_Test` is intentionally **not** in NetBox: it is the undocumented device Diode must find.

**Containers on `dc-lab-srv`:**

- **NetBox**, from the official `netbox-docker` project (pinned `5.1.2`, NetBox v4.7), on port `8000`.
- **NetBox Diode server** (self-hosted, Community tier): accepts discovered data and writes it into NetBox through the `netboxlabs-diode-netbox-plugin`.
- **Orb agent** (NetBox Discovery): runs Network Discovery against `192.168.1.80`–`.99` (finds any live IP, no credentials needed) and Device Discovery with the `ios` NAPALM driver against the known Cisco IOSvL2 switches (SSH login, pulling real facts like hostname and serial straight into NetBox).

Adding the Diode plugin and Topology View means the NetBox image is no longer pulled as-is: it is built from a small `Dockerfile` in `docker/` that starts from the pinned upstream image and adds `plugin-requirements.txt` + `configuration/plugins.py`.

**API access:** NetBox API token v2 (prefix `nbt_`, sent as `Authorization: Bearer <token>`), stored only in `.env`.

---

## 6. Python vs. Ansible

Python builds `DC1` from scratch and reconciles discovery data. Ansible uses NetBox as the Source of Truth for day-2 operations and reporting. Both read the same data files in `data/` and the same token from `.env`.

| Task | Tool | Why |
| :--- | :--- | :--- |
| Load all of `DC1` from YAML (site, racks, devices, power, cables) | Python (`pynetbox`) | Many objects with dependencies; easy to show idempotency with a created/updated/unchanged summary |
| Review what Diode discovered and reconcile it into `DC1` | Python / NetBox UI | Diode writes to a staging area; a human or script decides what to merge |
| VLANs, prefixes, management IPs | Ansible (`netbox.netbox`) | Small, readable day-to-day changes |
| Onboard a single device from a template | Ansible | How a DC engineer adds a device on day 2 |
| Dynamic inventory and audit reports | Ansible (`nb_inventory`) | Pulls devices by site, role and model, with no static hosts file |

### MCP server (`scripts/netbox_mcp.sh`)

An MCP client can answer questions about the lab in plain language from the live NetBox. It uses the official [`netbox-mcp-server`](https://github.com/netboxlabs/netbox-mcp-server) from NetBox Labs, pinned to `1.6.0`. It is read-only, runs over stdio on `dc-lab-srv`, and has its own token. See [SECURITY.md](SECURITY.md#mcp-server) for the token and for what leaves the lab.

Setup: install `requirements.txt` in `.venv`, put a token without write permission in `.env` as `NETBOX_MCP_TOKEN`, and add the script to the user settings of the MCP client:

```json
{"mcpServers": {"netbox": {"command": "/home/ariel/DC-Netbox-Lab/scripts/netbox_mcp.sh"}}}
```

Example questions:

1. How many racks and devices are there, by role?
2. What does `A02-left-PDU` feed directly?
3. Trace the power of `dc1-p1-a3-dell-srv01`, from its power supplies up to both UPS.
4. Which devices are cabled directly to `dc1-z01-hdf01`?
5. Which rack has the most free U, and how many? (A unit counts as free when it is empty from the front and from the rear. More than one rack can share the first place.)

`./scripts/verify.sh` reads the facts behind these questions through MCP and compares them with a separate read of the NetBox API. It checks the data, not the wording of the client: an AI model can still draw a wrong conclusion from correct data, so check an answer in NetBox before acting on it.

### Switch comparison (`discovery/check_switch_drift.py`)

Shows what changed on a live switch without being documented. The script logs in to `Switch_Test` over SSH, reads the same facts from NetBox, and lists every difference. The command below is read-only on both sides and never decides which side is right; [the NetBox script](#in-the-netbox-ui-with-an-update-after-approval-netbox_scriptsswitch_comparisonpy) can also update NetBox after an approval. See [SECURITY.md](SECURITY.md#switch-comparison) for the login.

```bash
.venv/bin/python discovery/check_switch_drift.py          # EVE-NG and Switch_Test must be running
```

An example of the report, with invented names. The same report is saved as Markdown in `reports/`:

```text
Where               What         NetBox says  The switch says
------------------  -----------  -----------  -------------------------------------------------
GigabitEthernet0/1  Cable        no cable     connected to TOR-A.example.net GigabitEthernet1/0
GigabitEthernet0/2  Port state   enabled      shut down
GigabitEthernet0/2  Description  empty        Spare

Not a difference:
  - GigabitEthernet0/0: 2 neighbors (CORE-A.example.net GigabitEthernet0/3, CORE-B.example.net GigabitEthernet0/3). This is a shared segment, not a cable between two ports.

3 differences. A person decides which side is right.
```

- **Compared:** hostname, serial number, model, and for each port whether it exists, enabled or shut down, description, IPv4 addresses and cable. Short and long port names (`Gi0/1`, `GigabitEthernet0/1`) are the same port.
- **Cables** are compared with the neighbors that the switch sees over CDP, and LLDP when it is on. NetBox follows a cable through the patch panels, so both sides name the equipment at the far end.
- **More than one neighbor** on a port means a shared segment, such as the uplink to `Cloud0`. It is listed under "Not a difference", unless NetBox has a cable there to a device that is not one of them. When only one of its neighbors is running, it looks like a cable, so start all the switches first.
- **No neighbor** on a port with a cable in NetBox is a difference only when the far end is a switch. Most servers do not announce themselves, so such a cable is listed under "Not checked" and counted in the last line.
- **Planned and decommissioning cables** are not expected on the switch. A planned cable that is already in place is a difference.
- **Servers over LLDP** may send only a MAC address as their port. Then only the device is compared.
- **Not reported:** VLANs, IPv6, counters, and a link that is down by itself.
- **Exit code:** `0` no difference, `1` differences, `2` not compared, for example when the switch or NetBox cannot be reached, an answer is not understood, or the address is outside `LAB_RANGE`.

Without `--device`, the switch is found by its address `192.168.1.99`, so the script still works after the switch gets another name.

#### In the NetBox UI, with an update after approval (`netbox_scripts/switch_comparison.py`)

A custom script, under **Customization > Scripts > Network Comparison**. It scans an address range, says what is at every address, compares every switch that it finds in the same way as above, and can copy the changes to NetBox:

1. **Report:** type the range and press **Run Script**. The form starts with `LAB_RANGE` from `.env`. A range can be `192.168.1.80-192.168.1.99`, `192.168.1.80-99`, `192.168.1.80/28` or one address. Nothing is changed.
2. **Question:** for every switch that is different, the result asks "Update NetBox to match the switch?", lists what would change, and has a link **Yes, update NetBox**.
3. **Approval:** the link opens the form for that one switch, with the answer "Yes" and the code of its report. **Run Script** updates NetBox.

The report starts with a list of the addresses. An example with invented names:

```text
Address               In NetBox  On the network                            Result
--------------------  ---------  ----------------------------------------  -----------------------------------
192.0.2.2             ACCESS-1   LAB-SW                                    different name, 1 other difference
192.0.2.1             nothing    looks like a router or DNS server         not in NetBox: name unknown
192.0.2.3             ACCESS-2   no answer                                 not reachable, not compared
192.0.2.4             nothing    NEW-SW (IOSv, serial number 9TESTSERIAL)  not in NetBox
192.0.2.5             nothing    OFFICE-PRINTER, looks like a printer      not in NetBox
192.0.2.6-192.0.2.20  nothing    no answer                                 no answer
```

- **What may be scanned** is `SCAN_RANGE` in `.env`. Without it, that is the lab range. A range that is not completely inside is refused before anything is sent. To allow more, change it and run `./docker/netbox.sh up`. The discovery agent does not read this setting, so it never stores a home device in NetBox.
- **Which login:** the switch login goes only to an address that is inside `LAB_RANGE` and whose SSH banner is of a Cisco switch. Everything else is asked without a login (`discovery/network_scan.py`): a ping, a few well-known TCP ports, the name over mDNS, NetBIOS and a DNS server in the scanned range, and the title of the first web page.
- **What stays unknown:** many devices, phones above all, do not say what they are. "Looks like" is a guess from an open port, and a name is whatever the device says. The manufacturer is not known, because the hardware address does not reach the container. A device that is off or asleep looks like "no answer".
- **"No answer"** means that nothing at the address answered a connection, a ping or one of the well-known ports. Almost always the address is free. A device with a firewall that ignores all of them looks the same.
- **In NetBox** means that the address is the management address (`oob_ip` or primary IPv4) of exactly one device. Otherwise nothing is compared, and the report says so. An unknown device is only reported; adding it is the work of the discovery agent.
- **What can be copied:** the hostname, the description of a port, and whether a port is enabled. Serial number, model, IP addresses, missing ports and cables are only shown, because each of them can also mean that the wrong equipment was found. A name that NetBox cannot take, because another device has it, is only shown too.
- **Only what was shown:** the approval reads the switch and NetBox again. The code stands for the address and the exact list of differences. If the list is another one now, nothing is written and the new report is shown.
- **All or nothing:** if one of the changes fails, none is saved. Every change is in the change log under the user who approved it.
- **A switch that cannot be read** does not stop the others, and is never reported as equal. That includes one that does not finish within the 2 minutes for all switches. A device of NetBox that does not answer gets a warning.
- **Never on the switch:** when the switch is the wrong side, a person fixes it there.

Setup: `./docker/netbox.sh build` and `up` (the image needs `netmiko`, and `up` passes the switch login and both ranges from `.env` to `netbox-worker`, and only the ranges to the web container). Then upload `netbox_scripts/switch_comparison.py` under **Customization > Scripts**. After a change in this repository, do both again: the image has the shared code, and NetBox has the script. Custom Scripts are deprecated in NetBox 4.7, so this has to move to a plugin before an upgrade that removes them, like the PDU scripts.

The comparison (`discovery/switch_drift.py`) is separate from the SSH and NetBox access, and both programs use it. `./scripts/verify.sh` tests it with saved output. The live comparison is not part of `verify.sh`, because EVE-NG is usually off. The tests of the NetBox script need a NetBox with permission to create a test database; the command is in `netbox_scripts/tests/test_switch_comparison.py`.

---

## 7. Stages & Gates

Each stage closes only when its gate check passes on the lab server.

<details>
<summary><strong>Stage 0 — Environment & repo</strong></summary>

Reserve `192.168.1.80`–`.99` on the router, install `dc-lab-srv` (bridged, `.80`) with Docker and git, give EVE-NG the fixed address `.81`, and create this repository.
- [x] `ping 192.168.1.1` and `ping 192.168.1.99` work from `dc-lab-srv`
- [x] `docker compose version` and `git --version` work
- [x] The repository exists with the folder structure and README

</details>

<details>
<summary><strong>Stage 1 — NetBox & API</strong></summary>

NetBox in Docker, API token v2, Python environment and the Ansible collection.
- [x] NetBox UI is up at `http://192.168.1.80:8000`
- [x] A Python check script prints the NetBox version using the token from `.env`
- [x] An Ansible check playbook connects to NetBox

</details>

<details>
<summary><strong>Stage 2 — Hierarchy & racks</strong></summary>

Region, Site (`Tel Aviv`), Location (`DC01`, `Server-Room-01`, PODs, rows) and 16 racks, from YAML via Python.
- [x] The NetBox tree matches the hierarchy diagram in [section 2](#2-location-hierarchy)
- [x] A second run reports `0 created, 0 updated`

</details>

<details>
<summary><strong>Stage 3 — Devices</strong></summary>

Manufacturers, device types from the NetBox Device Type Library, roles, ToRs, Cores and servers at exact U positions.
- [x] All 16 rack elevations are populated, front and rear

Known gaps, left open on purpose:
- MAC addresses and management IPs for Blades, Blade Chassis and KVM Console/Switch, deferred to be handled separately.
- Two DeviceTypes (`UCSB-5108-AC2`, `UCSB-B200-M5`) still missing a final weight value.
- A handful of DeviceTypes still missing or have mismatched catalog images.
- The two HDF panels in `Z01` have no serial number, and their DeviceType has no weight: no datasheet for this panel was found, and no value was made up. Until then `report_data_quality.yml` lists both panels and `report_rack_weight.yml` flags `Z01`.

</details>

<details>
<summary><strong>Stage 4 — Power & cabling</strong></summary>

The full power chain described in [section 4](#4-power-chain--audit-model), every hop a real Cable. Both sides are Active-Active.
- [x] Power trace from a device's power port reaches its rack's `-left-PDU`/`-right-PDU`, and from there to its feeding Busway's tap-off outlet
- [x] A second run of every Stage 4 script reports 0 created/updated

</details>

<details>
<summary><strong>Stage 5 — Ansible inventory & reports</strong></summary>

`DC1`'s Devices are a model: none of their `10.10.x.x` management IPs exist on the real network, so Stage 5 does not connect to anything. It's NetBox as a dynamic Ansible inventory, plus three audit reports built entirely from NetBox's own REST API.

- **`inventory/netbox.yml`** (`netbox.netbox.nb_inventory`): reads `api_endpoint`/`token` from `NETBOX_API`/`NETBOX_TOKEN` (`source scripts/load_env.sh` first). `oob_ip_as_primary_ip: true` is required, since every Device's management address here is its `oob_ip`, not `primary_ip4/6`.
- **Three report playbooks** (`playbooks/report_*.yml`): each writes a dated CSV to the git-ignored `reports/` directory and fails (non-zero exit) if it finds a problem.
  - `report_power_redundancy.yml` — flags any active Device with power ports whose left/right PDU split is missing or uneven.
  - `report_rack_weight.yml` — flags a rack at/over 80% of its `max_weight`, or holding a Device whose DeviceType has no weight at all.
  - `report_data_quality.yml` — one row per active Device, OK/MISSING for every field its DeviceRole requires (per `data/report_rules.yml`), N/A for one it doesn't.

```bash
source scripts/load_env.sh
ansible-inventory --graph
ansible-playbook playbooks/report_power_redundancy.yml
ansible-playbook playbooks/report_rack_weight.yml
ansible-playbook playbooks/report_data_quality.yml
```

- [x] `ansible-inventory --graph` shows the groups from NetBox
- [x] All 3 report playbooks run against the real NetBox, with correct pass/fail behavior

</details>

<details>
<summary><strong>Stage 6 — Discovery with NetBox Diode</strong></summary>

Diode server + Orb agent (Network Discovery on `192.168.1.80-99`, Device Discovery with the `ios` driver on `Switch_Test`), reconciled into `DC1`.

- **`docker/diode.sh`**: deploys the self-hosted Diode Server stack and injects the Diode client secret into NetBox's environment, with zero secrets in Git.
- **`discovery/agent.yaml` + `discovery/run_orb.sh`**: runs `netboxlabs/orb-agent` with Network Discovery (scoped to `.80`–`.99`) and Device Discovery (`driver: ios`) against `Switch_Test`.
- **`discovery/check_discovery_gaps.py`**: audits every IP in `192.168.1.80-99`, failing if any live IP is undocumented, and optionally mirroring `primary_ip4` onto `oob_ip` (`--reconcile-oob`).
- **`playbooks/gather_switch_facts.yml`**: connects to `Switch_Test` over SSH and asserts the live IOS hostname/serial match NetBox.

- [x] Diode's Network Discovery detects `Switch_Test` is alive and not in NetBox
- [x] Device Discovery with the `ios` driver logs into `Switch_Test` over SSH and pulls real facts into NetBox automatically
- [x] A re-scan after reconciling reports 0 gaps in `.80`–`.99`

</details>

<details>
<summary><strong>Stage 7 — Documentation, Visual Topologies & Demo</strong></summary>

Screenshots, SVG architecture & 2N power-chain diagrams, automated Topology Views layouts, an optional 3D visualization via `net3d`, this README, and the demo cue sheet.
- [x] Someone new to the project understands it from the README within a minute
- [x] Architecture & power diagrams, live NetBox screenshots, Topology Views layouts, `net3d` runner, and demo run-of-show committed

</details>

---

## 8. Plugins

| Plugin | Added? | Why |
| :--- | :--- | :--- |
| **Topology View** | Yes, in Stage 4 | Visualizes the UPS→Busway→PDU→device power chain (every hop a real Cable) and ToR↔Core cabling. |
| **NetBox Diode** | Yes, in Stage 6 | Native NetBox discovery; no second scanning tool to run. |
| **Rack Design** | Yes, after Stage 7 | Plans rack changes by drag and drop as a draft, with the projected power. See [section 4](#rack-editor-netbox-rack-design). |
| **Impact Simulation** (our own) | Yes, after Stage 7 | Shows what fails with a power, network or server device. See [section 4](#simulate-impact-pluginsnetbox-impact-simulation). |
