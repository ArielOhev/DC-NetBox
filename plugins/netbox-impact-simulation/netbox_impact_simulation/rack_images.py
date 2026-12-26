"""Show the pictures of the device types in the rack editor of netbox-rack-design.

That plugin draws every device as a plain box and has no option for pictures. This
adds a style sheet and a checkbox to its editor page, and changes nothing in its
code or in what it saves. It relies on names in the HTML of its version 1.2.2:
see rack_images.css and the test, which has to pass after every upgrade.
"""

import re
from collections.abc import Iterable
from io import BytesIO

from dcim.models import DeviceType
from django.core.cache import cache
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import reverse
from django.views.generic import View
from netbox.plugins import PluginTemplateExtension
from PIL import Image
from utilities.views import ConditionalLoginRequiredMixin

from . import __version__

# The pages with the editor. The chassis layer has its own page and no pictures.
EDITOR_PAGES = {
    "plugins:netbox_rack_design:design_editor",
    "plugins:netbox_rack_design:design_editor_default",
}

# A rack is 220 pixels wide in the editor, so this is sharp on a high-density screen.
# The originals are up to 8 MB each, and a rack has many of them.
WIDTH = 480
# How long a small picture is kept, by NetBox and by the browser. Its address changes
# when the device type changes, so an old one is never shown.
KEEP_SECONDS = 7 * 24 * 3600


def css_string(text: str) -> str:
    """Return a quoted CSS string. A model name can hold anything, also </style>."""
    return '"' + re.sub(r"[^A-Za-z0-9]", lambda match: f"\\{ord(match[0]):x} ", text) + '"'


def version_of(device_type: DeviceType) -> int:
    """Return a number that changes with the device type, so with its pictures too."""
    changed = device_type.last_updated
    return int(changed.timestamp()) if changed else 0


def build_css(device_types: Iterable[DeviceType]) -> str:
    """Return the rules that connect the model name on a tile to its pictures.

    A device shows its front, and on the other side of the rack its rear, whichever
    side it is mounted on. Only the pictures of tiles on the page are downloaded.
    """
    rules = []
    for device_type in device_types:
        model = f"[data-device-type-name={css_string(device_type.model)}]"
        row = f".nbx-rd-palette-item[data-model={css_string(device_type.model)}]"
        for face, selector in (
            ("front", f".grid-stack-item:not(.nbx-rd-opposite) > {model}, {row}"),
            ("rear", f".nbx-rd-opposite > {model}"),
        ):
            if getattr(device_type, f"{face}_image"):
                url = reverse(
                    "plugins:netbox_impact_simulation:device_type_image",
                    args=[device_type.pk, face],
                )
                rules.append(
                    f'{selector} {{ --rack-image: url("{url}?v={version_of(device_type)}"); '
                    f"--rack-image-text: #fff; --rack-image-units: {device_type.u_height}; }}"
                )
    return "\n".join(rules)


class RackEditorImages(PluginTemplateExtension):
    """Adds the pictures to the head of the editor page, and to no other page."""

    def head(self) -> str:
        """Return the style sheets and the script, or nothing on another page."""
        request = self.context["request"]
        match = getattr(request, "resolver_match", None)
        if match is None or match.view_name not in EDITOR_PAGES:
            return ""
        device_types = DeviceType.objects.restrict(request.user, "view")
        return self.render(
            "netbox_impact_simulation/inc/rack_images_head.html",
            {
                "rack_image_css": build_css(device_types.exclude(front_image="", rear_image="")),
                "version": __version__,
            },
        )


class DeviceTypeImageView(ConditionalLoginRequiredMixin, View):
    """A small copy of a device type picture. The original is not changed."""

    def get(self, request: HttpRequest, pk: int, face: str) -> HttpResponse:
        """Return the picture for a user who may view the device type."""
        device_type = DeviceType.objects.restrict(request.user, "view").filter(pk=pk).first()
        original = device_type and getattr(device_type, f"{face}_image")
        if not original:
            raise Http404
        key = f"rack-image:{pk}:{face}:{original.name}:{version_of(device_type)}"
        picture = cache.get(key)
        if picture is None:
            try:
                with original.open("rb") as file, Image.open(file) as image:
                    picture = shrink(image)
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                # The file is missing or is not a picture: the tile stays a plain box.
                raise Http404 from error
            cache.set(key, picture, KEEP_SECONDS)
        response = HttpResponse(picture, content_type="image/webp")
        response["Cache-Control"] = f"private, max-age={KEEP_SECONDS}"
        response["X-Content-Type-Options"] = "nosniff"
        return response


def shrink(image: Image.Image) -> bytes:
    """Return the picture as WebP, not wider than needed."""
    # Lets a large JPEG be read in a smaller size, which is much faster.
    image.draft("RGB", (WIDTH, WIDTH))
    small = image.convert("RGBA")
    small.thumbnail((WIDTH, small.height))
    output = BytesIO()
    small.save(output, "WEBP", quality=80)
    return output.getvalue()


template_extensions = [RackEditorImages]
