#!/usr/bin/env python3
"""Create the Power button (On / Off) on server pages in NetBox.

Adds two Custom Links that open the "Server Power Control" custom script
(netbox_scripts/pdu_outlet_control.py) with the server and action filled in;
the power supply is chosen in the form.
The button only opens the form; nothing is switched until the script is run
with "Commit changes" ticked.

Usage (from the repo root, with the venv active):
    python scripts/create_server_power_links.py
"""

from __future__ import annotations

import pynetbox
from import_device_types import connect, fail

# Shown only on a rack server with at least one PSU cabled to a device that has
# the PDU role and a primary or OOB IP, which is what the script can switch.
LINK_TEXT = """\
{%% if object.role.slug == 'rack-server' %%}\
{%% set feeds = namespace(found=false) %%}\
{%% for port in object.powerports.all() %%}\
{%% if port.cable and port.cable.status == 'connected' %%}\
{%% for end in port.connected_endpoints or [] %%}\
{%% if end.device and end.device.role.slug == 'pdu' \
and (end.device.primary_ip or end.device.oob_ip) %%}\
{%% set feeds.found = true %%}{%% endif %%}\
{%% endfor %%}{%% endif %%}{%% endfor %%}\
{%% if feeds.found %%}%s{%% endif %%}\
{%% endif %%}"""

# The script is addressed by name, so the link survives a reinstall of it.
LINK_URL = "/extras/scripts/pdu_outlet_control.ServerPowerControl/?server={{ object.pk }}&action=%s"

# (link name, menu text, script action, position in the menu)
LINKS = (
    ("Server Power On", "On", "on", 100),
    ("Server Power Off", "Off", "off", 110),
)


def main() -> None:
    """Create each link, or bring an existing one back to this definition."""
    nb = connect()
    try:
        for name, text, action, weight in LINKS:
            fields = {
                "object_types": ["dcim.device"],
                "enabled": True,
                "group_name": "Power",
                "button_class": "red",
                "weight": weight,
                "link_text": LINK_TEXT % text,
                "link_url": LINK_URL % action,
            }
            link = nb.extras.custom_links.get(name=name)
            if link is None:
                nb.extras.custom_links.create(name=name, **fields)
                print(f"  created Custom Link {name}")
            else:
                print(f"  {name}: {'updated' if link.update(fields) else 'unchanged'}")
    except pynetbox.RequestError as exc:
        fail(f"NetBox API error: {exc}")


if __name__ == "__main__":
    main()
