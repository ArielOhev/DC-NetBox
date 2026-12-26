"""NetBox plugin: simulate the failure of devices and show what it affects.

Strictly read-only: it has no models, no migrations and no write views.
"""

from netbox.plugins import PluginConfig

__version__ = "0.2.0"


class ImpactSimulationConfig(PluginConfig):
    """Registers the plugin; capacities can be overridden in PLUGINS_CONFIG."""

    name = "netbox_impact_simulation"
    verbose_name = "Impact Simulation"
    description = "Simulate Impact tab: what fails with a power, network or server device"
    version = __version__
    base_url = "impact-simulation"
    min_version = "4.7.0"
    max_version = "4.7.99"
    template_extensions = "rack_images.template_extensions"
    default_settings = {  # noqa: RUF012 - PluginConfig defines it as a plain class attribute
        # Capacity in kW by device type slug. None leaves a type out of the load
        # table; a type that is missing here is listed without a capacity.
        "capacity_kw": {},
        # Share of the capacity, in percent, above which a load is flagged.
        "warning_percent": 80,
    }

    def ready(self) -> None:
        """Import the views, so the tab is registered on the Device page."""
        super().ready()
        from . import views  # noqa: F401


config = ImpactSimulationConfig
