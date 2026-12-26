#!/usr/bin/env python3
"""Check the NetBox MCP server through a real MCP connection (read-only).

Starts scripts/netbox_mcp.sh the way an MCP client does, and checks that:
- only the known read-only tools are exposed;
- the token of the server cannot write;
- the facts behind the example questions in docs/design.md are the same through
  MCP and in a separate read of the NetBox API.

The two reads take different ways on purpose. MCP reads the ports and devices;
the direct read uses the cables, the rack elevations and the role counters.

Usage (from the repo root), normally through scripts/verify.sh:
    .venv/bin/python scripts/verify_mcp.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values

try:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
except ImportError:
    sys.exit(
        "[FAIL] netbox-mcp-server is not installed. Run: .venv/bin/pip install -r requirements.txt"
    )

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "scripts" / "netbox_mcp.sh"
MAX_SECONDS = 30
PAGE_SIZE = 100

TOOLS = {
    "netbox_get_objects",
    "netbox_get_object_by_id",
    "netbox_get_changelogs",
    "netbox_search_objects",
    "netbox_get_available_prefixes",
}

# The objects that the example questions ask about.
PDU = "A02-left-PDU"
SERVER = "dc1-p1-a3-dell-srv01"
PANEL = "dc1-z01-hdf01"
UPS = {"UPS-A", "UPS-B"}

Facts = dict[str, Any]


def fail(message: str) -> None:
    """Print the message and stop."""
    sys.exit(f"[FAIL] {message}")


def read_token(env: dict[str, str | None], name: str) -> str:
    """Return a token from .env, or an empty string for a placeholder."""
    token = (env.get(name) or "").strip().removeprefix("Bearer ").strip()
    return "" if "replace_with" in token else token


def open_session(token: str, verify: bool) -> requests.Session:
    """Return a session for the NetBox API."""
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"
    session.verify = verify
    return session


# --- Through MCP -----------------------------------------------------------


async def mcp_read(client: Client, object_type: str, fields: list[str], **filters: Any) -> list:
    """Return all objects of a type, page by page."""
    rows: list[dict] = []
    while True:
        result = await client.call_tool(
            "netbox_get_objects",
            {
                "object_type": object_type,
                "filters": filters,
                "fields": fields,
                "limit": PAGE_SIZE,
                "offset": len(rows),
                "ordering": "id",
            },
        )
        page = json.loads(result.content[0].text)
        rows += page["results"]
        if not page["results"] or len(rows) >= page["count"]:
            return rows


async def mcp_power_path(client: Client, port_id: int) -> list[str]:
    """Follow one power port up to the last device, by the ports of each device."""
    path: list[str] = []
    next_port: int | None = port_id
    while next_port and len(path) < 10:
        [port] = await mcp_read(client, "dcim.powerport", ["id", "link_peers"], id=next_port)
        peers = [peer for peer in port["link_peers"] if peer.get("device")]
        if not peers:
            break
        path.append(f"{peers[0]['device']['name']} {peers[0]['name']}")
        outlets = await mcp_read(
            client, "dcim.poweroutlet", ["id", "power_port"], id=peers[0]["id"]
        )
        next_port = (outlets[0]["power_port"] or {}).get("id") if outlets else None
    return path


async def mcp_facts(client: Client) -> Facts:
    """Collect the facts through the MCP tools."""
    racks = await mcp_read(client, "dcim.rack", ["id", "name", "u_height"])
    devices = await mcp_read(
        client,
        "dcim.device",
        ["id", "name", "role", "rack", "position", "face", "device_type"],
    )
    types = {
        row["id"]: row
        for row in await mcp_read(client, "dcim.devicetype", ["id", "u_height", "is_full_depth"])
    }
    ids = {device["name"]: device["id"] for device in devices}

    outlets = await mcp_read(client, "dcim.poweroutlet", ["name", "link_peers"], device_id=ids[PDU])
    supplies = await mcp_read(client, "dcim.powerport", ["id", "name"], device_id=ids[SERVER])

    panel: dict[str, set[int]] = defaultdict(set)
    for kind in ("dcim.frontport", "dcim.rearport", "dcim.interface"):
        ports = await mcp_read(client, kind, ["cable", "link_peers"], device_id=ids[PANEL])
        for port in ports:
            for peer in port["link_peers"]:
                panel[peer["device"]["name"]].add(port["cable"]["id"])

    # A rack unit is free when no device is in it, not from the front nor from the rear.
    used: dict[int, set[float]] = defaultdict(set)
    for device in devices:
        if device["rack"] and device["position"]:
            height = types[device["device_type"]["id"]]["u_height"]
            used[device["rack"]["id"]] |= {
                device["position"] + half / 2 for half in range(int(height * 2))
            }

    return {
        "roles": (len(racks), Counter(device["role"]["name"] for device in devices)),
        "pdu": {
            (outlet["name"], peer["device"]["name"], peer["name"])
            for outlet in outlets
            for peer in outlet["link_peers"]
        },
        "power": {
            supply["name"]: await mcp_power_path(client, supply["id"]) for supply in supplies
        },
        "panel": {name: len(cables) for name, cables in panel.items()},
        "free": {rack["name"]: rack["u_height"] - len(used[rack["id"]]) / 2 for rack in racks},
    }


# --- Direct read of the API ------------------------------------------------


def direct_facts(url: str, session: requests.Session) -> Facts:
    """Collect the same facts straight from the NetBox API."""

    def read(endpoint: str, **params: Any) -> list[dict]:
        rows: list[dict] = []
        while True:
            page = {"limit": 1000, "offset": len(rows), "ordering": "id", **params}
            response = session.get(f"{url}/api/{endpoint}/", params=page, timeout=20)
            response.raise_for_status()
            body = response.json()
            rows += body["results"]
            if not body["next"]:
                return rows

    # (type, port id) -> (cable id, type and port at the other end)
    far: dict[tuple[str, int], tuple[int, list[tuple[str, dict]]]] = {}
    for cable in read("dcim/cables"):
        ends = [
            [(end["object_type"], end["object"]) for end in cable[f"{side}_terminations"]]
            for side in "ab"
        ]
        for near, other in (ends, ends[::-1]):
            for kind, port in near:
                far[kind, port["id"]] = (cable["id"], other)
    feeding_port = {
        outlet["id"]: (outlet["power_port"] or {}).get("id")
        for outlet in read("dcim/power-outlets")
    }

    def power_path(port_id: int | None) -> list[str]:
        path: list[str] = []
        while port_id and len(path) < 10:
            _, other = far.get(("dcim.powerport", port_id), (0, []))
            if not other or other[0][0] != "dcim.poweroutlet":
                break
            outlet = other[0][1]
            path.append(f"{outlet['device']['name']} {outlet['name']}")
            port_id = feeding_port[outlet["id"]]
        return path

    # The counter of a role includes the devices of its child roles.
    roles = read("dcim/device-roles")
    counts = {role["id"]: role["device_count"] for role in roles}
    for role in roles:
        if role["parent"]:
            counts[role["parent"]["id"]] -= role["device_count"]

    pdu, panel = set(), defaultdict(set)
    for cable in read("dcim/cables", device=[PDU, PANEL]):
        a, b = ([end["object"] for end in cable[f"{side}_terminations"]] for side in "ab")
        for near, other in ((a, b), (b, a)):
            names = {port["device"]["name"] for port in near if port.get("device")}
            for peer in other:
                if PANEL in names:
                    panel[peer["device"]["name"]].add(cable["id"])
                if PDU in names and near[0]["url"].count("/power-outlets/"):
                    pdu |= {(port["name"], peer["device"]["name"], peer["name"]) for port in near}

    free = {}
    racks = read("dcim/racks")
    for rack in racks:
        # The elevation has half units.
        units = [
            {
                unit["id"]
                for unit in read(f"dcim/racks/{rack['id']}/elevation", face=face)
                if not unit["device"]
            }
            for face in ("front", "rear")
        ]
        free[rack["name"]] = len(units[0] & units[1]) / 2

    return {
        "roles": (
            len(racks),
            {role["name"]: counts[role["id"]] for role in roles if counts[role["id"]]},
        ),
        "pdu": pdu,
        "power": {
            port["name"]: power_path(port["id"]) for port in read("dcim/power-ports", device=SERVER)
        },
        "panel": {name: len(cables) for name, cables in panel.items()},
        "free": free,
    }


# --- Checks ----------------------------------------------------------------


def check_no_write(url: str, token: str, mcp: requests.Session, main: requests.Session) -> str:
    """Return a problem if the MCP token can write, else an empty string.

    First its write flag, read with the main token: a 403 alone can also mean
    that only the permission to add tags is missing. Then a real request. Its
    body is empty, so NetBox cannot create anything from it: it answers 403
    when the token may not write, and 400 when it may.
    """
    can_write = "NETBOX_MCP_TOKEN can write. Switch off Write enabled on this token in NetBox"
    # NetBox also answers 403 to an invalid token, so check first that it can read.
    status = mcp.get(f"{url}/api/dcim/sites/?limit=1", timeout=10).status_code
    if status != 200:
        return f"NETBOX_MCP_TOKEN cannot read from NetBox (HTTP {status})"

    # A v2 token is nbt_<public key>.<secret>; only the public key is sent here.
    public_key = token.removeprefix("nbt_").partition(".")[0]
    answer = main.get(f"{url}/api/users/tokens/", params={"key": public_key}, timeout=10)
    rows = answer.json()["results"] if answer.ok else []
    flags = [row.get("write_enabled") for row in rows if row.get("key") == public_key]
    if flags == [True]:
        return can_write
    if flags != [False]:
        return "The write flag of NETBOX_MCP_TOKEN could not be read with the main token"

    status = mcp.post(f"{url}/api/extras/tags/", json={}, timeout=10).status_code
    if status == 400:
        return can_write
    return "" if status == 403 else f"Unexpected answer to the write test (HTTP {status})"


async def read_through_mcp() -> tuple[dict[str, bool], Facts, float]:
    """Start the server like a client does; return its tools, the facts and the seconds."""
    started = time.monotonic()
    with tempfile.TemporaryFile("w+") as log:
        transport = StdioTransport(
            command=str(LAUNCHER),
            args=[],
            # The script has to ignore both: a wrong token here, and our .env in this folder.
            env={**os.environ, "NETBOX_TOKEN": "must-not-be-used"},
            cwd=str(REPO_ROOT),
            keep_alive=False,
            log_file=log,
        )
        try:
            async with asyncio.timeout(MAX_SECONDS), Client(transport) as client:
                tools = {
                    tool.name: bool(tool.annotations and tool.annotations.read_only_hint)
                    for tool in await client.list_tools()
                }
                facts = await mcp_facts(client)
            return tools, facts, time.monotonic() - started
        except TimeoutError:
            fail(f"The MCP server did not finish within {MAX_SECONDS} s.")
        except Exception as error:
            log.seek(0)
            fail(f"The MCP connection failed: {error}\n{log.read().strip()}")


def describe(facts: Facts) -> dict[str, str]:
    """Return the answer to each example question, as text."""
    most = max(facts["free"].values())
    emptiest = sorted(name for name, free in facts["free"].items() if free == most)
    racks, by_role = facts["roles"]
    roles = sorted(by_role.items(), key=lambda item: (-item[1], item[0]))
    return {
        "Racks and devices by role": (
            f"{racks} racks, {sum(by_role.values())} devices: "
            + ", ".join(f"{name} {count}" for name, count in roles)
        ),
        f"Fed directly by {PDU}": ", ".join(
            f"{outlet} > {device} {port}"
            for outlet, device, port in sorted(facts["pdu"], key=lambda row: (len(row[0]), row))
        ),
        f"Power of {SERVER}": "; ".join(
            " > ".join([supply, *path]) for supply, path in sorted(facts["power"].items())
        ),
        f"Cabled directly to {PANEL}": ", ".join(
            f"{name} ({count} cables)" for name, count in sorted(facts["panel"].items())
        ),
        "Most free rack units": f"{most:g}U in {', '.join(emptiest)}",
    }


def main() -> None:
    """Run all checks; exit 1 when any of them fails."""
    env = dotenv_values(REPO_ROOT / ".env")
    url = (env.get("NETBOX_URL") or "").rstrip("/")
    mcp_token, main_token = (read_token(env, n) for n in ("NETBOX_MCP_TOKEN", "NETBOX_TOKEN"))
    if not mcp_token:
        fail(
            "NETBOX_MCP_TOKEN is missing in .env, so the MCP was not checked. "
            "Create a NetBox token without write permission and put it there."
        )
    if not url or not main_token:
        fail("NETBOX_URL and NETBOX_TOKEN are needed in .env for the direct read.")

    # The same default as the other scripts when the line is missing.
    verify = (env.get("NETBOX_SSL_VERIFY") or "true").lower() == "true"
    main_session = open_session(main_token, verify)

    failures = 0

    def report(title: str, problem: str = "") -> None:
        nonlocal failures
        failures += bool(problem)
        print(f"[{'FAIL' if problem else 'OK'}] {title}" + (f": {problem}" if problem else ""))

    try:
        report(
            "The MCP token cannot write",
            check_no_write(url, mcp_token, open_session(mcp_token, verify), main_session),
        )
        tools, through_mcp, seconds = asyncio.run(read_through_mcp())
        direct = direct_facts(url, main_session)
    except requests.RequestException as error:
        fail(f"The direct read of NetBox failed: {error}")

    difference = set(tools) ^ TOOLS | {name for name, read_only in tools.items() if not read_only}
    report(
        f"{len(tools)} tools, all read-only",
        f"not as expected: {', '.join(sorted(difference))}" if difference else "",
    )

    expected, answers = describe(direct), describe(through_mcp)
    for key, title in zip(("roles", "pdu", "power", "panel", "free"), expected, strict=True):
        same = through_mcp[key] == direct[key]
        report(title, "" if same else "MCP differs from the direct read")
        print(f"       {expected[title]}")
        if not same:
            print(f"       MCP: {answers[title]}")

    # The last hop has to be a UPS on each side, or the example question makes no sense.
    ends = {path[-1].split()[0] for path in direct["power"].values() if path}
    if ends != UPS:
        report(f"{SERVER} is fed by both UPS", f"it ends at {', '.join(sorted(ends)) or 'nothing'}")

    report(
        f"MCP read in {seconds:.1f} s",
        f"the limit is {MAX_SECONDS} s" if seconds > MAX_SECONDS else "",
    )
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
