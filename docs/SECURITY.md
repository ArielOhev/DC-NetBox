# Security

## Secrets

| Secret | Where it lives |
| :--- | :--- |
| NetBox API tokens (main and MCP), switch login, Diode client ID and secret of the Orb agent | `.env` in the repo root |
| Database and Redis passwords, NetBox secret key and token pepper, a copy of the switch login for `netbox-worker` | `docker/netbox-docker/env/` |
| Diode client credentials | `/opt/diode/` (outside the repo) and `docker/netbox-docker/env/` |

- None of these paths is in Git. `.env.example` has placeholders only.
- `docker/netbox.sh install` creates random passwords; the upstream defaults are never used.
- Scripts never print a secret, and an error message never contains one.
- If a secret reaches Git, replace the secret first. Removing it from the history comes second.

## NetBox API tokens

- Version 2 tokens only (`nbt_...`), one per tool, so that one can be revoked without breaking the others.
- A tool that only reads gets a token without write permission.

## MCP server

- **Own token.** `NETBOX_MCP_TOKEN` is created without write permission. The server has no tools that write, but the token is what guarantees it: NetBox refuses the write, whatever the client asks for. `scripts/verify.sh` checks the write flag of the token, and sends an empty request that cannot create anything.
- **The main token is kept away from it.** The server looks for its token under the name `NETBOX_TOKEN`, which is the name of our main token, and it also reads a `.env` file from the folder it runs in. `scripts/netbox_mcp.sh` therefore empties the environment, passes only the URL, the certificate setting and the MCP token, and runs the server outside the repo. If the MCP token is missing, the script stops; it never falls back to the main one.
- **What is read leaves the lab.** Every answer from NetBox is sent to the AI service behind the MCP client: names, IP addresses, serial numbers, comments, and also the change log and user names, as far as the owner of the token may view them. Do not connect it to a NetBox with data that may not leave the organization.
- **No open port.** The client starts the server on `dc-lab-srv` and talks to it over stdio. The client configuration holds the path of the script and no token.

## Network scope

- Everything runs on the home LAN `192.168.1.0/24`. No port is forwarded from the internet.
- The lab uses `192.168.1.80`-`.99` only, and discovery scans only that range, so home devices are never stored. Only the NetBox script [Network Comparison](#switch-comparison) can look at more, when `SCAN_RANGE` in `.env` allows it.
- NetBox is served over plain HTTP inside the LAN. Put a TLS proxy in front of it before using it anywhere else.

## Simulate Impact plugin

- Read-only: no models, no migrations, no POST, and no connection to any device.
- The tab requires view permission on devices, cables, power ports, power outlets, power feeds, interfaces, front ports and rear ports. The diagram names a power panel only for a user who may view it.
- The calculation always uses all power connections, because a hidden feed would give a wrong "down". Devices that the user may not view are never named; the page only says how many there are. A link with a hidden device or interface on it is left out as a whole, and counted. Their load is part of the totals.

## Rack editor

- Planning and applying are separate permissions. A planner needs view permission on the racks and devices, and add, change and delete on the designs and placements of the plugin. Apply also needs the NetBox permissions to add, change or delete devices, depending on the plan, so give those only to people who may change the live data.
- A planner can approve their own design: the status is an ordinary field. The device permissions are the real gate, not the approval.
- When two designs claim the same unit, name or device, the message names the other design, also to a user who may not view it.
- The small device pictures need view permission on the device type, also when they come from the cache. They are made again as WebP, so nothing else in an uploaded file reaches the browser.

## PDU outlet control

- The scripts change the state of a real outlet, so give the permission to run them only to people who may cut power. They are the only part of the lab that writes to a device over SNMP.
- The SNMP community comes from the `PDU_SNMP_COMMUNITY` variable. It is never in the code, the log or an error message.
- SNMP v2c sends the community unencrypted, so use it only inside the lab network, and prefer SNMP v3 anywhere else.
- Without **Commit changes** no command is sent and no outlet changes. The dry run does read the PDU over SNMP, so it sends the community too. Only devices with the PDU role can be switched.

## Switch comparison

Two programs use the same code: the command line `discovery/check_switch_drift.py`, and the NetBox script **Network Comparison** (`netbox_scripts/switch_comparison.py`).

- **Nothing is ever changed on the switch.** Both send only five `show` commands (`COMMANDS` in `discovery/switch_drift.py`). The SSH library also sets the terminal width and turns off paging, for its own session only.
- **The command line only reads NetBox.** It uses the main NetBox token, but its code has no way to send anything except a GET.
- **The NetBox script can write to NetBox**, and only after an approval: hostname, port description and port state. It needs the approval code of the current report, and the user needs the NetBox permission to change that device and those interfaces. NetBox itself runs scripts without checking object permissions, so the script checks them. The changes are in the change log under that user.
- **The login** is `SWITCH_USERNAME` and `SWITCH_PASSWORD` from `.env`. `docker/netbox.sh up` copies them to `docker/netbox-docker/env/switch.env` (git-ignored, readable only by its owner), and only the `netbox-worker` container gets it. The web container gets only the two ranges, for the form. They are never in a script field, the job log, the change log or an error message. Every custom script runs in that container and could read them, so give the permission to add scripts only to administrators.
- **The scan sends the login only to Cisco switches in the lab.** The NetBox script reads the SSH banner before any login. Only an address that is inside `LAB_RANGE` and whose banner names Cisco gets the login, once per run. A banner can be faked, so a machine inside `LAB_RANGE` could collect the login. This is accepted only inside the lab, where every address belongs to it, and is one more reason for a switch user with privilege level 1.
- **What may be scanned** is `SCAN_RANGE` in `.env`, by default the lab range. Any other range is refused before anything is sent, and only someone who can edit `.env` on the server can allow more. A wider range does not widen the login or the discovery agent.
- **A scan of a home network is private.** The result holds the addresses and names of personal devices. NetBox keeps it with the job, so it is also in the database backups, and everyone who may view the jobs can read it. Delete the job afterwards if it should not stay, and do not publish a screenshot of it. Nothing from it is added to NetBox as a device.
- The commands need no enable mode, so use a switch user with privilege level 1. The login then cannot change the switch even if it leaks.
- **The running configuration is never requested, printed or stored**, because it holds password hashes. The output of the `show` commands stays in memory. The report in `reports/` (git-ignored) and the job result in NetBox hold names, addresses, descriptions and serial numbers.
- Cisco IOSvL2 offers only old SSH algorithms (SHA-1 key exchange, `ssh-rsa` host keys), and the host key is not checked. Both programs therefore refuse any address outside `LAB_RANGE` from `.env` before it connects, so the password is never sent outside the lab. `paramiko` is pinned to 4.0.0, the last version with these algorithms. Accept this only for the switches inside the lab.

## Backups

`docker/netbox.sh backup` writes database dumps to `docker/backups/`, which is git-ignored. A dump contains user accounts and hashed passwords, so treat it like a secret.
