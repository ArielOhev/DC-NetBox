# Install and run

The full setup, from an empty server to the finished room. Run every command from the root of the repository.

You need a Linux server with Docker and a recent Docker Compose, Git, Python 3 with `venv`, `curl` and `jq`. EVE-NG with a Cisco IOSvL2 switch is needed only for step 4 and for Network Comparison.

> [!IMPORTANT]
> The addresses in this repository belong to my lab. Before you start, put your own in [`discovery/agent.yaml`](../discovery/agent.yaml), [`docker/configuration/plugins.py`](../docker/configuration/plugins.py) and [`check_switch_drift.py`](../discovery/check_switch_drift.py). The ones in `.env` come in step 2.

## 1. Start NetBox

```bash
git clone https://github.com/ArielOhev/DC-NetBox.git
cd DC-NetBox

./docker/netbox.sh install      # download netbox-docker and create random passwords
./docker/netbox.sh build        # build the image with the plugins
./docker/netbox.sh up           # start, and wait until NetBox is healthy
./docker/netbox.sh superuser    # create your admin user
```

NetBox is now on port `8000`. Create an API token there (version 2, it starts with `nbt_`).

## 2. Connect Python and Ansible

```bash
cp .env.example .env            # then put your address and token in .env
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
ansible-galaxy collection install -r requirements.yml

python scripts/check_netbox.py
ansible-playbook playbooks/check_netbox.yml
```

## 3. Build the server room

```bash
python scripts/create_hierarchy.py              # region, site, pods, rows and racks
python scripts/import_device_types.py           # device types with their ports
python scripts/upload_device_type_images.py     # front and rear pictures
python scripts/create_device_roles.py           # device roles and colors
python scripts/assign_rack_types.py             # rack models
python scripts/assign_tia942_tags.py            # TIA-942 area of each rack
python scripts/create_devices.py                # all devices, from the Excel plan
python scripts/create_power_infrastructure.py   # UPS, busways and rack PDUs
python scripts/create_power_cables.py           # UPS to busway to PDU
```

The building side is done by hand in NetBox. Create the two main boards and their six power feeds, with the names and values from [the design document](design.md#4-power-chain--audit-model). Then delete the four cables from the busways to `A01` and `A02`, and connect the six feeds. After that:

```bash
python scripts/sync_device_components.py        # panel ports and power draw
python scripts/create_server_power_cables.py    # PDU to every power supply
python scripts/assign_management_ips.py         # management interfaces and addresses
python scripts/create_data_cabling.py           # fiber and copper data cables
python scripts/configure_topology_views.py      # icons, colors and layouts
```

## 4. Discover the live switch

```bash
./docker/diode.sh install       # set up the Diode server
./docker/diode.sh up
./docker/diode.sh wire-netbox   # connect it to NetBox
```

In NetBox, open **Diode > Client Credentials** and create credentials for the agent. Put them in `.env` with the login of the switch, and run:

```bash
./discovery/run_orb.sh                       # scan the lab range and read the switch
python discovery/check_discovery_gaps.py     # is anything on the network undocumented?
python discovery/check_switch_drift.py       # compare the switch with NetBox, read-only

source scripts/load_env.sh
ansible-playbook playbooks/gather_switch_facts.yml
```

## 5. Reports, 3D view and checks

```bash
source scripts/load_env.sh
ansible-inventory --graph
python scripts/rack_utilization_alert.py --csv reports/rack_power_audit.csv
ansible-playbook playbooks/report_power_redundancy.yml
ansible-playbook playbooks/report_rack_weight.yml
ansible-playbook playbooks/report_data_quality.yml
```

A report ends with an error when it finds a problem, so it can also run as a check. Examples of the output are in [`docs/examples/`](examples).

```bash
./docker/net3d.sh install       # download net3d and prepare the floor plan
./docker/net3d.sh up            # 3D view on port 9000

./scripts/verify.sh             # tests, and the live NetBox against the design
```

`verify.sh` also checks the MCP server, so it needs a read-only token in `NETBOX_MCP_TOKEN` in `.env`.

The NetBox scripts and the MCP server have their own short setup in the [design document](design.md).
