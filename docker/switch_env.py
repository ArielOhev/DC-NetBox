"""Print the switch settings of a .env file as an env file for netbox-worker.

docker/netbox.sh runs it inside our NetBox image, with .env on the standard input. It
uses python-dotenv like the command line scripts, so quotes, comments and spaces mean
the same in both places. The output has one plain NAME=value per line, without quotes
(Compose reads it as "raw").
"""

import io
import sys

from dotenv import dotenv_values

NAMES = ("SWITCH_USERNAME", "SWITCH_PASSWORD", "LAB_RANGE", "SCAN_RANGE")

values = dotenv_values(stream=io.StringIO(sys.stdin.read()))
# What may be scanned is the lab, unless .env says more.
values["SCAN_RANGE"] = values.get("SCAN_RANGE") or values.get("LAB_RANGE")
for name in NAMES:
    value = values.get(name) or ""
    if "\n" in value or "\r" in value:
        sys.exit(f"{name} in .env has more than one line.")
    print(f"{name}={value}")
