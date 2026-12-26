"""Addresses of the plugin. The Simulate Impact tab registers itself in views.py."""

from django.urls import re_path

from .rack_images import DeviceTypeImageView

urlpatterns = [
    re_path(
        r"^device-type-image/(?P<pk>\d+)/(?P<face>front|rear)/$",
        DeviceTypeImageView.as_view(),
        name="device_type_image",
    ),
]
