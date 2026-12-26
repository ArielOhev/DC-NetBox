<h1 align="center">DC NetBox</h1>

<p align="center">
  <strong>A data center server room, modeled in NetBox down to the last power cable.</strong><br>
  Built by code, compared with a running Cisco switch, and able to answer "what happens if this UPS fails?"
</p>

<p align="center">
  <img src="https://img.shields.io/badge/NetBox-4.7-00857D?style=flat-square" alt="NetBox 4.7">
  <img src="https://img.shields.io/badge/Python-pynetbox-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python with pynetbox">
  <img src="https://img.shields.io/badge/Ansible-netbox.netbox-EE0000?style=flat-square&logo=ansible&logoColor=white" alt="Ansible with netbox.netbox">
  <img src="https://img.shields.io/badge/SNMP-pysnmp-5B4B8A?style=flat-square" alt="SNMP with pysnmp">
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose">
</p>

<p align="center">
  <img src="docs/images/3d-server-room.png" alt="3D view of the server room, with 16 racks in two pods" width="100%">
</p>

## What this is

This lab documents one server room: 16 equipment racks in two pods, plus one rack of fiber panels. It holds 188 devices and 392 cables. Each of the 16 racks has two independent power paths, from the building's main boards to the power supplies of each server.

**NetBox is the single source of truth.** In many data centers the rack plan is in a spreadsheet, the power plan is in a drawing, and the network is in someone's head. They drift apart, and nobody knows which one is right. Here, every tool reads the same record:

- The **scripts** build it from files in this repository.
- The **reports**, the **3D view** and the **failure simulation** are calculated from it.
- **Network Comparison** shows where the running switch is different, and a person approves each update.

The room is a model. One Cisco switch really runs, in the EVE-NG emulator, and it is used to test discovery and comparison.

## What it can do

### See what a failure would affect

**Simulate Impact** is a NetBox plugin written for this lab. Choose a UPS, a PDU, a switch or a fiber panel, and it follows the cables: what goes down, what keeps running without backup, whether the other side can carry the load, and which network links are lost. It only reads.

**A UPS fails.** 14 racks lose one power side. Ten KVM consoles that have a single power supply go down, and every other device stays up. The picture shows the first ten racks:

<p align="center"><img src="docs/images/simulate-impact-ups.png" alt="Simulated failure of UPS-A: 10 devices go down, 76 keep running without backup, and UPS-B carries the load" width="100%"></p>

**One PDU in rack B05 fails.** Nothing goes down, and the PDU on the other side can carry the load:

<p align="center"><img src="docs/images/simulate-impact-pdu.png" alt="Simulated failure of one PDU in rack B05: no device goes down, and 7 keep running without backup" width="100%"></p>

### Find undocumented changes

**Network Comparison** scans an address range, logs in to the lab switch, and lists what is different from NetBox: name, model, serial number, ports, IPv4 addresses and cables. Here somebody renamed the switch. NetBox is updated only after a person approves, and nothing is ever changed on the switch.

<p align="center"><img src="docs/images/network-comparison.gif" alt="A renamed switch is found, approved and updated in NetBox" width="100%"></p>

### Switch an outlet from NetBox

Pick a server and one of its power supplies. The script follows the power cable in NetBox to the right PDU outlet, and switches that outlet **over SNMP**. This is the only part of the lab that controls equipment. A second form works on the PDU directly, by outlet number or name, and can also reboot an outlet.

<p align="center"><img src="docs/images/pdu-outlet.gif" alt="Turning a PDU outlet off and on from NetBox" width="100%"></p>

The SNMP side is written in Python with [`pysnmp`](https://pypi.org/project/pysnmp/), over SNMP v2c. It talks to the outlet table of APC rack PDUs (PowerNet-MIB, `rPDU2`):

| Step | SNMP request | What it does |
| :--- | :--- | :--- |
| **1. Find** | `WALK` outlet names | Makes sure the outlet really exists on the PDU |
| **2. Read** | `GET` outlet state | Records whether it is on or off now |
| **3. Switch** | `SET` outlet command | Writes one integer: `1` on, `2` off, `3` reboot |
| **4. Confirm** | `GET` outlet state, every half second | Waits up to 15 seconds for the new state. A reboot gets more time, and must be seen off and then on. Without that proof, the job fails |

It was tested against a **simulated** APC PDU, not a physical one. The code is in [`pdu_outlet_control.py`](netbox_scripts/pdu_outlet_control.py).

<details>
<summary><strong>How it avoids mistakes</strong></summary>

<br>

- **Dry run first.** Without **Commit changes** it stops after step 2 and only says what would change.
- **Never sent twice.** Reads are retried, but a `SET` is not. A lost reply must not reboot a server a second time.
- **Only the chosen device.** The script refuses any device without the PDU role. In this lab one PDU has it: `A02-right-PDU`.
- **Only the chosen power supply.** Off cuts the power without shutting down the operating system. A server with a second live supply stays on.
- **The community string stays out of Git.** It comes from an environment variable, and is not written to the log. SNMP v2c does not encrypt it, so this is for a lab network only.

</details>

### Plan a change, and follow a cable

<table>
<tr>
<td width="56%"><img src="docs/images/rack-editor.png" alt="Rack A02 in the rack editor, with device pictures and the load of each PDU bank"></td>
<td width="44%"><img src="docs/images/cable-trace.png" alt="Cable trace between two switches, through two fiber panels"></td>
</tr>
<tr>
<td valign="top"><strong>Rack editor.</strong> Move equipment by drag and drop in a draft, and leave the live data alone. This lab adds two things to the <a href="docs/design.md#rack-editor-netbox-rack-design"><code>netbox-rack-design</code></a> plugin: pictures of the devices, and the load of every PDU bank if the other side fails. Red is a bank that would be overloaded.</td>
<td valign="top"><strong>Cable trace.</strong> Every link is recorded from end to end. This one runs between two switches in different racks, through two fiber panels.</td>
</tr>
</table>

### Look inside every rack

Every device is in its rack position, and NetBox calculates the space and the power in use:

<p align="center">
  <img src="docs/images/rack-a02-use.png" alt="Rack A02: 35.7% of the space and 33.6% of the power are used" width="85%"><br>
  <img src="docs/images/rack-a02.png" alt="Rack A02 in NetBox, front and rear" width="70%">
</p>

The same data in 3D, drawn by net3d. The colors here are not those of the power drawing below: side A is orange and side B is blue.

<p align="center"><img src="docs/images/3d-tour.gif" alt="Moving through the 3D view: the whole room, one rack, and the room from another angle" width="85%"></p>

### Ask in plain language

A read-only [MCP server](docs/design.md#mcp-server-scriptsnetbox_mcpsh) lets an AI client answer questions from the live NetBox. Ask `trace the power of dc1-p1-a3-dell-srv01`, and it follows every cable on both sides:

<p align="center"><img src="docs/images/mcp-question.gif" alt="Typing the question, the calls to NetBox, and the answer: both power paths of the server, cable by cable, from the main boards to the power supplies" width="100%"></p>

## How it fits together

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.png">
  <img src="docs/images/architecture-light.png" alt="Python builds NetBox from files. Orb and Diode add what is found on the network. Ansible, the 3D view and the MCP server read NetBox." width="100%">
</picture>

| Part | What it does here | Where |
| :--- | :--- | :--- |
| **Python** (`pynetbox`) | Builds the room from YAML, Excel and CSV. A second run changes nothing. | [`scripts/`](scripts), [`data/`](data) |
| **Ansible** | Uses NetBox as its inventory. Reports on power redundancy, rack weight and missing data, and reads facts from the switch over SSH. | [`playbooks/`](playbooks), [`inventory/`](inventory) |
| **Orb and Diode** | Orb scans the lab range and reads the switch. Diode writes the result to NetBox. | [`discovery/`](discovery), [`docker/diode.sh`](docker/diode.sh) |
| **NetBox plugin** | Simulate Impact, plus PDU banks and device pictures for the rack editor. | [`plugins/`](plugins/netbox-impact-simulation) |
| **NetBox scripts** | Network Comparison, and PDU outlet control over SNMP (`pysnmp`). | [`netbox_scripts/`](netbox_scripts) |
| **net3d** | Draws the room in 3D from NetBox. | [`docker/net3d.sh`](docker/net3d.sh) |

## The server room and its power

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/power-and-hall-dark.png">
  <img src="docs/images/power-and-hall-light.png" alt="Two pods with 16 racks. Side A feeds the left PDU of every rack and side B feeds the right PDU." width="100%">
</picture>

The power is **2N**: side A and side B are complete and separate, so equipment with two power supplies keeps running when one side fails or is serviced. The exceptions are ten KVM consoles with one power supply, and rack `A02`, whose right PDU is smaller on purpose and cannot carry the full load. Each step in the drawing is a real cable in NetBox, which is why a failure can be calculated and not guessed.

Racks `A01` and `A02` skip the UPS on purpose. NetBox shows the power utilization of a rack only when a power feed belongs to that rack, so these two show how that looks.

## Run it

You need a Linux server with Docker and a recent Docker Compose, Git, `curl` and `jq`.

```bash
git clone https://github.com/ArielOhev/DC-NetBox.git
cd DC-NetBox

./docker/netbox.sh install      # download netbox-docker and create random passwords
./docker/netbox.sh build        # build the image with the plugins
./docker/netbox.sh up           # start, and wait until NetBox is healthy
./docker/netbox.sh superuser    # create your admin user
```

This starts an empty NetBox on port `8000`. The addresses in the settings belong to my lab, and the guide says where to put your own. The [installation guide](docs/install.md) continues from there: building the server room, discovering the switch, the reports and the 3D view.

## What is where

```text
DC-NetBox/
├── data/             Source files: site, racks, Excel plan, cables, device types
├── scripts/          Python that builds and checks the model
├── playbooks/        Ansible reports and switch facts
├── inventory/        NetBox as an Ansible inventory
├── discovery/        Orb agent settings, and the comparison with the live switch
├── plugins/          The Simulate Impact plugin, with its tests
├── netbox_scripts/   Scripts that run inside NetBox
├── docker/           Install and run NetBox, Diode and net3d
└── docs/             Installation, design, security, and example reports
```

## What is not here yet

- **VLANs and routing.** The data cables are physical links only.
- **Network cables for most servers.** Four servers are cabled to switches. The others have no link to a switch.
- **Live power readings.** Loads are planned values from NetBox, not measurements.
- **High availability.** Everything runs on one server, and the backups are on it too.
- **Automatic tests on GitHub.** `verify.sh` is run by hand, because it needs the live NetBox.
- **A plugin instead of the custom scripts.** NetBox 4.7 marks custom scripts as deprecated, so Network Comparison and PDU outlet control have to move.

## Read more

- [Installation](docs/install.md): every step and command, in order
- [Design](docs/design.md): the data model, the decisions behind it, and how each tool works
- [Security](docs/SECURITY.md): where the secrets are kept, and what each tool may change
- [Product](docs/PRODUCT.md): who it is for, and what it is not

Secrets stay in files that Git ignores. The repository has only [placeholders](.env.example).
