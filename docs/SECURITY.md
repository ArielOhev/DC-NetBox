# Security

## Secrets

| Secret | Where it lives |
| :--- | :--- |
| NetBox API token, switch login, Diode client ID and secret of the Orb agent | `.env` in the repo root |
| Database and Redis passwords, NetBox secret key and token pepper | `docker/netbox-docker/env/` |
| Diode client credentials | `/opt/diode/` (outside the repo) and `docker/netbox-docker/env/` |

- None of these paths is in Git. `.env.example` has placeholders only.
- `docker/netbox.sh install` creates random passwords; the upstream defaults are never used.
- Scripts never print a secret, and an error message never contains one.
- If a secret reaches Git, replace the secret first. Removing it from the history comes second.

## NetBox API tokens

- Version 2 tokens only (`nbt_...`), one per tool, so that one can be revoked without breaking the others.
- A tool that only reads gets a token without write permission.

## Network scope

- Everything runs on the home LAN `192.168.1.0/24`. No port is forwarded from the internet.
- The lab uses `192.168.1.80`-`.99` only, and discovery scans only that range, so home devices are never scanned or stored.
- NetBox is served over plain HTTP inside the LAN. Put a TLS proxy in front of it before using it anywhere else.

## Simulate Impact plugin

- Read-only: no models, no migrations, no POST, and no connection to any device.
- The tab requires view permission on devices, cables, power ports, power outlets, power feeds, interfaces, front ports and rear ports.
- The calculation always uses all power connections, because a hidden feed would give a wrong "down". Devices that the user may not view are never named; the page only says how many there are. A link with a hidden device or interface on it is left out as a whole, and counted. Their load is part of the totals.

## Backups

`docker/netbox.sh backup` writes database dumps to `docker/backups/`, which is git-ignored. A dump contains user accounts and hashed passwords, so treat it like a secret.
