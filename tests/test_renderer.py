"""GTK 4.14 leaves out symbolic icons on the graphics cards of virtual
machines; LinDVB picks GTK's older OpenGL renderer there (lindvb.renderer)."""

import os

import pytest

from lindvb import renderer


def _card(root, name, driver, link=True):
    dev = root / name / "device"
    dev.mkdir(parents=True)
    if link:
        target = root / "drivers" / driver
        target.mkdir(parents=True, exist_ok=True)
        os.symlink(target, dev / "driver")
    else:
        (dev / "uevent").write_text(f"MAJOR=226\nDRIVER={driver}\n")


@pytest.mark.parametrize("driver", ["virtio_gpu", "vmwgfx", "vboxvideo", "qxl"])
def test_a_virtual_graphics_card_is_a_virtual_machine(tmp_path, driver):
    _card(tmp_path / "drm", "card0", driver)
    assert renderer.virtual_machine(tmp_path / "drm", tmp_path / "dmi") == driver


def test_the_driver_from_uevent_when_the_link_cannot_be_read(tmp_path):
    _card(tmp_path / "drm", "card1", "virtio_gpu", link=False)
    assert renderer.virtual_machine(tmp_path / "drm", tmp_path / "dmi") == "virtio_gpu"


def test_a_real_card_wins_over_the_maker(tmp_path):
    _card(tmp_path / "drm", "card0", "i915")
    (tmp_path / "drm" / "card0-HDMI-A-1").mkdir()          # a connector, no card
    dmi = tmp_path / "dmi"
    dmi.mkdir()
    (dmi / "sys_vendor").write_text("QEMU\n")               # graphics card passed through
    assert renderer.virtual_machine(tmp_path / "drm", dmi) == ""


@pytest.mark.parametrize("vendor, product, vm", [
    ("QEMU", "Standard PC (Q35 + ICH9, 2009)", True),
    ("Parallels International GmbH.", "Parallels ARM Virtual Machine", True),
    ("VMware, Inc.", "VMware20,1", True),
    ("innotek GmbH", "VirtualBox", True),
    ("Microsoft Corporation", "Virtual Machine", True),
    ("Microsoft Corporation", "Surface Laptop 5", False),
    ("LENOVO", "20XW", False),
])
def test_the_maker_when_no_graphics_driver_can_be_read(tmp_path, vendor, product, vm):
    dmi = tmp_path / "dmi"
    dmi.mkdir()
    (dmi / "sys_vendor").write_text(vendor + "\n")
    (dmi / "product_name").write_text(product + "\n")
    assert bool(renderer.virtual_machine(tmp_path / "drm", dmi)) is vm


def test_nothing_readable_is_no_virtual_machine(tmp_path):
    assert renderer.virtual_machine(tmp_path / "drm", tmp_path / "dmi") == ""


def test_gtk_4_14_in_a_virtual_machine_gets_the_older_renderer():
    env = {}
    assert renderer.choose((4, 14), env, detect=lambda: "virtio_gpu") == "gl"
    assert env["GSK_RENDERER"] == "gl"
    assert "virtio_gpu" in renderer.describe()


@pytest.mark.parametrize("version", [(4, 12), (4, 16), (4, 20)])
def test_other_gtk_versions_are_left_alone(version):
    env = {}
    assert renderer.choose(version, env, detect=lambda: "virtio_gpu") is None
    assert env == {}


def test_real_hardware_is_left_alone():
    env = {}
    assert renderer.choose((4, 14), env, detect=lambda: "") is None
    assert env == {}


def test_the_users_choice_wins():
    env = {"GSK_RENDERER": "vulkan"}
    assert renderer.choose((4, 14), env, detect=lambda: "virtio_gpu") is None
    assert env == {"GSK_RENDERER": "vulkan"}
    assert "vulkan" in renderer.describe()
