"""Form of the Simulate Impact tab."""

from dcim.models import Device
from django import forms
from users.models import User
from utilities.forms.fields import DynamicModelMultipleChoiceField


class SimulationForm(forms.Form):
    """Lets the user add more failed devices to the same simulation."""

    also_failed = DynamicModelMultipleChoiceField(
        queryset=Device.objects.none(),
        required=False,
        label="Also failed",
        query_params={"power_outlets": "true"},
    )

    def __init__(self, *args: object, user: User, **kwargs: object) -> None:
        """Accept only power path devices that this user may view."""
        super().__init__(*args, **kwargs)
        self.fields["also_failed"].queryset = Device.objects.restrict(user, "view").filter(
            power_outlet_count__gt=0
        )
