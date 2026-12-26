# Our plugin list for DC-Netbox-Lab, built into the image by
# docker/Dockerfile-Plugins (see docker/netbox.sh build). Copied into
# docker/netbox-docker/configuration/ (overwriting the upstream placeholder)
# before every build/start, so this file - not that one - is the source of truth.
import os

PLUGINS = [
    "netbox_topology_views",
    "netbox_diode_plugin",
    "netbox_floorplan",
    "netbox_rack_design",
    # Our own plugin, see plugins/netbox-impact-simulation/.
    "netbox_impact_simulation",
]

PLUGINS_CONFIG = {
    "netbox_topology_views": {
        # Built-in static folder inside the plugin holding its 48 SVG icons
        # (ups.svg, pdu.svg, power-panel.svg, power-units.svg, server.svg, etc.).
        "static_image_directory": "netbox_topology_views/img",
        # Let a user (or scripts/configure_topology_views.py) save node positions.
        "allow_coordinates_saving": True,
        "always_save_coordinates": True,
    },
    "netbox_impact_simulation": {
        # Capacity in kW by device type slug. None = not in the load table.
        # AP8886: 32A three-phase. AP8959EU3: 16A single-phase, 3700 VA.
        "capacity_kw": {
            "apc-galaxy-vl-200kva": 200,
            "apc-ap8886": 22,
            "apc-ap8959eu3": 3.7,
            "starline-track-busway-400a": None,
        },
        "warning_percent": 80,
    },
    "netbox_rack_design": {
        # A rack without a NetBox Power Feed of its own has no capacity in NetBox.
        # 22 kW is what one AP8886 can carry, and in a 2N rack one PDU has to
        # carry everything. The default of the plugin is 1000 W.
        "power_capacity_default_w": 22000,
        # allocated_draw, or maximum_draw when it is empty, like our other tools.
        "power_draw_basis": "allocated",
        "power_warn_pct": 80,
        # They pass the power on and draw nothing themselves. Most of our rack PDUs
        # have the role "power"; the default of the plugin covers only "pdu".
        "power_exclude_roles": ["pdu", "power", "ups", "busway"],
        # Shows every rack PDU beside the rack with the load per bank and phase.
        # The function is in our own plugin, because the built-in way needs a Power
        # Feed on every PDU. The PDU capacities are the capacity_kw above.
        "distribution_mode": "script",
        "distribution_script": "netbox_impact_simulation.rack_banks.build",
    },
    "netbox_diode_plugin": {
        # Where the Diode server (its own Compose stack, see docker/diode.sh)
        # is reached from inside the netbox container. Defaults to dc-lab-srv's
        # fixed lab IP on port 8080; override via DIODE_TARGET_OVERRIDE in
        # docker/netbox-docker/env/netbox.env if needed.
        "diode_target_override": os.environ.get(
            "DIODE_TARGET_OVERRIDE", "grpc://192.168.1.80:8080/diode"
        ),
        "diode_username": "diode",
        # Read from NETBOX_TO_DIODE_CLIENT_SECRET in netbox.env (git-ignored),
        # populated by `./docker/diode.sh wire-netbox` from Diode's OAuth2
        # client-credentials.json so no secret is ever committed to Git.
        "netbox_to_diode_client_secret": os.environ.get(
            "NETBOX_TO_DIODE_CLIENT_SECRET", "CHANGE-ME-IN-STAGE-6"
        ),
    },
}
