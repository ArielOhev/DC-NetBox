"""The Simulate Impact tab on the Device page."""

from dcim.models import Device, Interface, PowerFeed, PowerPanel
from django.http import Http404, HttpRequest
from netbox.views import generic
from utilities.views import ViewTab, register_model_view

from .forms import SimulationForm
from .impact.engine import simulate
from .report import build_network_report, build_power_report
from .screen import build_diagram_view
from .topology import load_topology


def can_simulate(device: Device) -> bool:
    """Tell if a device has anything that a failure can take down.

    Uses the counters on the device, so the tab costs no query on any page.
    """
    return bool(
        device.power_outlet_count
        or device.interface_count
        or device.front_port_count
        or device.rear_port_count
        or device.device_bay_count
    )


@register_model_view(Device, "simulate_impact", path="simulate-impact")
class DeviceSimulateImpactView(generic.ObjectView):
    """Show what happens when this device fails. GET only, nothing is stored."""

    queryset = Device.objects.all()
    template_name = "netbox_impact_simulation/simulate_impact.html"
    # The result is derived from all of these, so all of them are required.
    additional_permissions = (
        "dcim.view_cable",
        "dcim.view_frontport",
        "dcim.view_interface",
        "dcim.view_powerfeed",
        "dcim.view_poweroutlet",
        "dcim.view_powerport",
        "dcim.view_rearport",
    )
    tab = ViewTab(
        label="Simulate Impact",
        visible=can_simulate,
        permission="dcim.view_cable",
        weight=2050,
    )

    def get_extra_context(self, request: HttpRequest, instance: Device) -> dict[str, object]:
        """Run the simulation for this device plus the ones added in the form."""
        if not can_simulate(instance):
            raise Http404
        form = SimulationForm(request.GET, user=request.user)
        context: dict[str, object] = {"form": form}
        if form.is_valid():
            failed = {instance.pk, *(device.pk for device in form.cleaned_data["also_failed"])}
            topology = load_topology()
            impact = simulate(topology, failed)
            viewable = Device.objects.restrict(request.user, "view")
            context["power"] = build_power_report(impact, topology.power, viewable)
            feeds = PowerFeed.objects.restrict(request.user, "view").filter(
                power_panel__in=PowerPanel.objects.restrict(request.user, "view")
            )
            context["diagram"] = build_diagram_view(impact, topology.power, viewable, feeds)
            context["network"] = build_network_report(
                impact, viewable, Interface.objects.restrict(request.user, "view")
            )
        return context
