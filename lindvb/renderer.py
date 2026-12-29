# SPDX-License-Identifier: GPL-2.0-or-later
"""GTK's renderer in virtual machines.

GTK 4.14 draws with its new OpenGL renderer ("ngl"). On the virtual graphics
cards of virtual machines (virtio-gpu/virgl in QEMU, UTM and Parallels,
VMware's SVGA, VirtualBox) it leaves out every symbolic icon: the buttons
are there, but empty, while pictures such as channel logos still show. GTK
draws those icons as masks, which these drivers get wrong. The older OpenGL
renderer ("gl") draws them. The Snap and the AppImage bring GTK 4.14, so it is
chosen there before the first window opens. GTK 4.16 and later changed that
renderer and are left alone, as is a GSK_RENDERER the user set.

See https://bugs.launchpad.net/ubuntu/+source/mesa/+bug/2061118 and
https://discussion.fedoraproject.org/t/missing-application-icons-on-raspberry-pi-4-400-and-vmware/109088.
"""

import os
from pathlib import Path

RENDERER = "gl"

# kernel drivers of virtual graphics cards (/sys/class/drm/card*/device/driver)
VIRTUAL_DRM = {"virtio_gpu", "virtio-gpu", "vmwgfx", "vboxvideo", "vboxsvga",
               "qxl", "bochs", "bochs-drm", "cirrus", "cirrus-qemu", "hyperv_drm",
               "prl_vid", "prlvideo"}
# makers of virtual machines (/sys/class/dmi/id/sys_vendor), for when the
# graphics driver cannot be read
VIRTUAL_VENDORS = ("qemu", "vmware", "innotek", "parallels", "red hat", "xen", "bochs")

_reason = ""         # why the renderer was chosen, for the debug log


def _read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def drm_drivers(sysfs="/sys/class/drm"):
    """The kernel drivers of the graphics cards ("i915", "virtio_gpu")."""
    drivers = set()
    try:
        cards = sorted(Path(sysfs).glob("card[0-9]*"))
    except OSError:
        return drivers
    for card in cards:
        if "-" in card.name:          # card0-HDMI-A-1: a connector, not a card
            continue
        dev = card / "device"
        try:
            drivers.add(os.path.basename(os.readlink(dev / "driver")))
            continue
        except OSError:
            pass
        for line in _read(dev / "uevent").splitlines():
            if line.startswith("DRIVER="):
                drivers.add(line[7:])
    return drivers


def virtual_machine(sysfs="/sys/class/drm", dmi="/sys/class/dmi/id"):
    """What shows a virtual graphics card ("virtio_gpu", "QEMU"), or ""."""
    drivers = drm_drivers(sysfs)
    virtual = sorted(drivers & VIRTUAL_DRM)
    if virtual:
        return virtual[0]
    if drivers:                       # a real graphics card (also passed through)
        return ""
    vendor = _read(Path(dmi) / "sys_vendor")
    product = _read(Path(dmi) / "product_name")
    if vendor and any(v in vendor.lower() for v in VIRTUAL_VENDORS):
        return vendor
    if vendor.lower().startswith("microsoft") and "virtual" in product.lower():
        return f"{vendor} {product}"
    return ""


def choose(gtk_version, environ=None, detect=virtual_machine):
    """Set GSK_RENDERER in *environ* for GTK *gtk_version* ((major, minor))
    in a virtual machine; returns the renderer set, or None."""
    global _reason
    env = os.environ if environ is None else environ
    if env.get("GSK_RENDERER"):
        _reason = f"GSK_RENDERER={env['GSK_RENDERER']} (set outside LinDVB)"
        return None
    if tuple(gtk_version[:2]) != (4, 14):
        return None
    vm = detect()
    if not vm:
        return None
    env["GSK_RENDERER"] = RENDERER
    _reason = f"GSK_RENDERER={RENDERER}: virtual machine ({vm}), GTK 4.14 left out icons"
    return RENDERER


def describe():
    """For the debug log, "" when GTK chose its renderer itself."""
    return _reason
