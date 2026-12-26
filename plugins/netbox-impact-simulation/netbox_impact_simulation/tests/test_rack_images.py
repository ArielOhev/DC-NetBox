"""Tests of the device pictures in the rack editor, in a NetBox container.

They also check the names in netbox-rack-design that the pictures depend on, so run
them after every upgrade of that plugin.
"""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from core.models import ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Rack, Site
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse
from netbox_rack_design.models import Design
from PIL import Image
from users.models import ObjectPermission
from utilities.testing import TestCase

from netbox_impact_simulation.rack_images import WIDTH, css_string


def picture(width: int, height: int) -> ContentFile:
    """Return a PNG file."""
    output = BytesIO()
    Image.new("RGB", (width, height), "red").save(output, "PNG")
    return ContentFile(output.getvalue())


class RackImagesTest(TestCase):
    """A rack with one device whose model has a front picture and no rear one."""

    def setUp(self) -> None:
        """Create the rack, and keep the picture files out of the real folder."""
        super().setUp()
        cache.clear()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        media = override_settings(MEDIA_ROOT=folder.name)
        media.enable()
        self.addCleanup(media.disable)
        self.folder = Path(folder.name)

        site = Site.objects.create(name="Lab", slug="lab")
        rack = Rack.objects.create(site=site, name="R1")
        maker = Manufacturer.objects.create(name="Maker", slug="maker")
        self.type = DeviceType(manufacturer=maker, model='A/1 "x"</style>', slug="a1", u_height=1)
        self.type.front_image.save("front.png", picture(3000, 300), save=False)
        self.type.save()
        role = DeviceRole.objects.create(name="Server", slug="server")
        place = {"site": site, "rack": rack, "position": 5, "face": "front"}
        Device.objects.create(name="srv", device_type=self.type, role=role, **place)
        self.design = Design.objects.create(title="Plan")
        self.design.sites.add(site)
        self.design.racks.add(rack)

    def image_url(self, face: str = "front") -> str:
        """Return the address of the small picture."""
        name = "plugins:netbox_impact_simulation:device_type_image"
        return reverse(name, args=[self.type.pk, face])

    def editor(self) -> str:
        """Return the HTML of the editor page."""
        name = "plugins:netbox_rack_design:design_editor_default"
        response = self.client.get(reverse(name, args=[self.design.pk]))
        self.assertHttpStatus(response, 200)
        return response.content.decode()

    def test_editor_page(self) -> None:
        """The editor gets the pictures that exist, for a user who may see the model."""
        self.add_permissions("netbox_rack_design.view_design")
        self.assertNotIn(self.image_url(), self.editor())
        self.add_permissions("dcim.view_devicetype")
        page = self.editor()
        self.assertIn("netbox_impact_simulation/rack_images.js", page)
        self.assertIn(f'--rack-image: url("{self.image_url()}?v=', page)
        self.assertNotIn(self.image_url("rear"), page)
        # The name of the model cannot close the style element.
        self.assertIn(css_string(self.type.model), page)
        self.assertNotIn('"x"</style>', page)

    def test_other_pages(self) -> None:
        """No other page is changed."""
        self.add_permissions("netbox_rack_design.view_design", "dcim.view_devicetype")
        for url in (self.design.get_absolute_url(), self.type.get_absolute_url()):
            self.assertNotContains(self.client.get(url), "rack_images")

    def test_names_in_the_rack_design_plugin(self) -> None:
        """Everything that rack_images.css and rack_images.js look for still exists."""
        self.add_permissions("netbox_rack_design.view_design")
        page = self.editor()
        for name in (
            'id="rd-editor"',
            "data-rd-bank-zones",
            "nbx-rd-rack-block",
            "nbx-rd-state-existing",
            "nbx-rd-drawer",
            "nbx-rd-label",
            "data-device-type-name=",
        ):
            self.assertIn(name, page)
        files = {
            "css/editor.css": (
                "nbx-rd-heatmap",
                "nbx-rd-displaced",
                "nbx-rd-opposite-conflict",
                "nbx-rd-name-display",
            ),
            "css/rack_design.css": (
                "nbx-rd-state-add",
                "nbx-rd-state-move_in",
                "nbx-rd-state-move_out_ghost",
                "nbx-rd-state-remove",
            ),
            "js/editor/palette.js": ("nbx-rd-palette-item", '"data-model"'),
            "js/editor/rack.js": ('"data-device-type-name", model', "nbx-rd-opposite"),
        }
        for file, names in files.items():
            text = Path(finders.find(f"netbox_rack_design/{file}")).read_text(encoding="utf-8")
            for name in names:
                self.assertIn(name, text, file)

    def test_small_picture(self) -> None:
        """The picture is made smaller, and only for a user who may see this model."""
        self.assertHttpStatus(self.client.get(self.image_url()), 404)
        permission = ObjectPermission.objects.create(
            name="other models", actions=["view"], constraints={"slug": "other"}
        )
        permission.object_types.add(ObjectType.objects.get_for_model(DeviceType))
        permission.users.add(self.user)
        self.assertHttpStatus(self.client.get(self.image_url()), 404)

        self.add_permissions("dcim.view_devicetype")
        response = self.client.get(self.image_url())
        self.assertHttpStatus(response, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertEqual(Image.open(BytesIO(response.content)).size, (WIDTH, WIDTH // 10))
        self.assertHttpStatus(self.client.get(self.image_url("rear")), 404)
        # Kept in the cache, but not for a user without the permission.
        self.client.logout()
        self.assertNotEqual(self.client.get(self.image_url()).status_code, 200)

    def test_broken_file(self) -> None:
        """A file that is missing or is not a picture gives no error page."""
        self.add_permissions("dcim.view_devicetype")
        file = self.folder / self.type.front_image.name
        file.write_text("not a picture", encoding="utf-8")
        self.assertHttpStatus(self.client.get(self.image_url()), 404)
        file.unlink()
        self.assertHttpStatus(self.client.get(self.image_url()), 404)
