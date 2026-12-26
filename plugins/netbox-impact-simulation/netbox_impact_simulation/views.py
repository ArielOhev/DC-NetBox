"""The Simulate Impact tab on the Device page."""

from dcim.models import Device
from django.http import Http404, HttpRequest
from netbox.views import generic
from utilities.views import ViewTab, register_model_view

from .forms import SimulationForm
from .impact.engine import simulate
from .report import build_power_report
from .topology import load_topology


@register_model_view(Device, "simulate_impact", path="simulate-impact")
class DeviceSimulateImpactView(generic.ObjectView):
    """Show what happens when this device fails. GET only, nothing is stored."""

    queryset = Device.objects.all()
    template_name = "netbox_impact_simulation/simulate_impact.html"
    # The result is derived from all of these, so all of them are required.
    additional_permissions = (
        "dcim.view_cable",
        "dcim.view_powerfeed",
        "dcim.view_poweroutlet",
        "dcim.view_powerport",
    )
    tab = ViewTab(
        label="Simulate Impact",
        # Anything with power outlets is part of the power path: UPS, busway, PDU.
        visible=lambda device: device.power_outlet_count > 0,
        permission="dcim.view_poweroutlet",
        weight=2050,
    )

    def get_extra_context(self, request: HttpRequest, instance: Device) -> dict[str, object]:
        """Run the simulation for this device plus the ones added in the form."""
        if not instance.power_outlet_count:
            raise Http404
        form = SimulationForm(request.GET, user=request.user)
        context: dict[str, object] = {"form": form}
        if form.is_valid():
            failed = {instance.pk, *(device.pk for device in form.cleaned_data["also_failed"])}
            topology = load_topology()
            impact = simulate(topology, failed)
            viewable = Device.objects.restrict(request.user, "view")
            context["power"] = build_power_report(impact, topology.power, viewable)
        return context
