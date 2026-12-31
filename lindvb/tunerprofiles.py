# SPDX-License-Identifier: GPL-2.0-or-later
"""Tuner profiles and the choice of a tuner for a channel.

A profile describes one DVB frontend LinDVB may use::

    {"adapter": 0, "frontend": 0, "name": "TBS 6903", "systems": ["dvb-s", "dvb-s2"],
     "enabled": True, "priority": 0, "group": "", "lnb": [9750000, 10600000, 11700000]}

* ``systems``: the delivery systems the frontend reports (DTV_ENUM_DELSYS).
  Empty means unknown: the tuner is then offered every channel.
* ``priority``: higher numbers are used first.
* ``group``: tuners with the same non-empty group hang on one antenna cable
  (loop-through, or a single LNB output behind a splitter). They can only
  receive the same satellite band, polarisation and DiSEqC port at a time,
  unless they use Unicable / JESS: then each needs a user band of its own.
* ``unicable``: the single-cable setup (see lindvb.unicable), or missing.
* ``diseqc``: the DiSEqC switch, "1.1" or "1.1u" (see lindvb.diseqc), or
  missing for DiSEqC 1.0 (up to 4 satellites).
* ``lnb``: the tuner's own LNB oscillators (low, high, switch frequency in kHz),
  or missing for the global LNB settings.
* ``port``: where the tuner is connected (:func:`frontend_ports`), such as
  ``"pci0000:00/0000:00:1c.0/0000:03:00.0#0"``. Linux numbers the adapters in
  the order the drivers start, which can change from one start to the next;
  the profile follows its port to the adapter number it has now. Missing in
  profiles saved by older versions and where sysfs cannot be read.
* ``type``: ``"satip"`` for a tuner of a SAT>IP server on the network
  (lindvb.satip), with ``host``, ``port`` and ``transport``; ``"hdhomerun"``
  for a tuner of an HDHomeRun (lindvb.hdhomerun), with ``host`` and ``tuner``;
  missing for a local DVB frontend.

The module has no GStreamer dependency so the tuner choice can be tested
without hardware. :class:`lindvb.tuner.TunerManager` applies it.
"""

import ctypes
import fcntl
import os
import re

from .channels import SAT_SYSTEMS

# the profile types of tuners on the network (not /dev/dvb)
NETWORK_TYPES = ("satip", "hdhomerun")

# the cable name of tuners switched to "shared antenna cable" without a name of their own
DEFAULT_GROUP = "1"

# enum fe_delivery_system (linux/dvb/frontend.h) -> dvbsrc nick
DELSYS_NAMES = {
    1: "dvb-c-a", 2: "dvb-c-b", 3: "dvb-t", 4: "dss", 5: "dvb-s", 6: "dvb-s2", 7: "dvb-h",
    8: "isdb-t", 9: "isdb-s", 10: "isdb-c", 11: "atsc", 12: "atsc-mh", 13: "dtmb",
    14: "cmmb", 15: "dab", 16: "dvb-t2", 17: "turbo", 18: "dvb-c-c", 19: "dvb-c2",
}

# A channel of the key's system also plays on a tuner of these systems.
COMPATIBLE = {
    "dvb-s": ("dvb-s", "dvb-s2"),
    "dvb-t": ("dvb-t", "dvb-t2"),
    "dvb-c": ("dvb-c-a", "dvb-c-c"),
    "dvb-c-a": ("dvb-c-a", "dvb-c-c"),
    "dvb-c-c": ("dvb-c-c", "dvb-c-a"),
}

LABELS = {"dvb-s": "DVB-S", "dvb-s2": "DVB-S2", "dvb-c-a": "DVB-C", "dvb-c-b": "DVB-C (Annex B)",
          "dvb-c-c": "DVB-C (Annex C)", "dvb-c2": "DVB-C2", "dvb-t": "DVB-T", "dvb-t2": "DVB-T2",
          "atsc": "ATSC", "isdb-t": "ISDB-T", "isdb-s": "ISDB-S", "dtmb": "DTMB",
          "turbo": "Turbo", "dss": "DSS"}

# Two channel list entries of one transponder can differ by a few MHz
# (rounding of the satellite frequency, offsets in cable lists).
SAT_TOLERANCE_KHZ = 3000
TOLERANCE_KHZ = 500

# -- delivery systems of a frontend (DVB API v5) ---------------------------------

DTV_ENUM_DELSYS = 44


class _Buffer(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("data", ctypes.c_uint8 * 32), ("len", ctypes.c_uint32),
                ("reserved1", ctypes.c_uint32 * 3), ("reserved2", ctypes.c_void_p)]


class _Stat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("scale", ctypes.c_uint8), ("value", ctypes.c_int64)]


class _Stats(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("len", ctypes.c_uint8), ("stat", _Stat * 4)]


class _Value(ctypes.Union):
    _fields_ = [("data", ctypes.c_uint32), ("st", _Stats), ("buffer", _Buffer)]


class _Property(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("cmd", ctypes.c_uint32), ("reserved", ctypes.c_uint32 * 3),
                ("u", _Value), ("result", ctypes.c_int)]


class _Properties(ctypes.Structure):
    _fields_ = [("num", ctypes.c_uint32), ("props", ctypes.POINTER(_Property))]


def _ior(kind, nr, size):
    return (2 << 30) | (size << 16) | (ord(kind) << 8) | nr


FE_GET_PROPERTY = _ior("o", 83, ctypes.sizeof(_Properties))


def probe_delivery_systems(adapter, frontend=0):
    """The delivery systems (dvbsrc nicks) the frontend supports, [] if unknown.

    Opens the frontend read-only, which works while another program tunes it.
    The ioctl waits while the driver tunes, with some drivers for up to a
    minute, so it runs in a thread and the caller waits at most a moment
    (lindvb.feasync.bounded); the answer is kept for this device node.
    """
    from . import feasync
    key = feasync.device_key(adapter, frontend)
    if key is None:
        return []
    return list(feasync.bounded(("delsys", adapter, frontend, key),
                                lambda: _probe_delivery_systems(adapter, frontend), []))


def _probe_delivery_systems(adapter, frontend=0):
    prop = _Property(cmd=DTV_ENUM_DELSYS)
    props = _Properties(num=1, props=ctypes.pointer(prop))
    try:
        fd = os.open(f"/dev/dvb/adapter{adapter}/frontend{frontend}", os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        fcntl.ioctl(fd, FE_GET_PROPERTY, props)
    except OSError:
        return []
    finally:
        os.close(fd)
    n = min(int(prop.u.buffer.len), 32)
    return [DELSYS_NAMES[v] for v in prop.u.buffer.data[:n] if v in DELSYS_NAMES]


def systems_label(systems):
    """"DVB-S, DVB-S2, DVB-C" for a list of delivery systems."""
    return ", ".join(LABELS.get(s, s.upper()) for s in systems)


# -- profiles --------------------------------------------------------------------

def new_profile(adapter, frontend=0, name="", systems=(), enabled=True):
    return {"adapter": int(adapter), "frontend": int(frontend), "name": name or f"Adapter {adapter}",
            "systems": list(systems), "enabled": bool(enabled), "priority": 0, "group": ""}


def legacy_profiles(settings):
    """Profiles from the older settings: a list of adapters and one frontend."""
    fe = int(settings.get("frontend", 0) or 0)
    return [new_profile(a, fe) for a in (settings.get("adapters") or [0])]


# -- where a tuner is connected -----------------------------------------------------

def frontend_ports(root="/sys"):
    """{(adapter, frontend): port} for the DVB frontends present now.

    The port is the frontend's device below /sys/devices (the PCI slot, the
    USB port, without the USB bus number: :func:`_without_usb_bus`), which stays the same when Linux numbers the adapters in another
    order after a restart. A card with several adapters on one device (one PCI
    chip for two tuners) gets "#0", "#1" ... in the order of its adapter
    numbers: the driver registers its own tuners in a fixed order, only the
    order between the devices changes. {} where sysfs cannot be read.
    """
    base = os.path.join(root, "class", "dvb")
    devices = os.path.realpath(os.path.join(root, "devices"))
    by_device = {}
    try:
        names = os.listdir(base)
    except OSError:
        return {}
    for name in names:
        if not name.startswith("dvb") or ".frontend" not in name:
            continue
        a, _, f = name[3:].partition(".frontend")
        if not (a.isdigit() and f.isdigit()):
            continue
        dev = os.path.realpath(os.path.join(base, name, "device"))
        if not os.path.isdir(dev):
            continue
        rel = os.path.relpath(dev, devices) if dev.startswith(devices + os.sep) else dev
        rel = _without_usb_bus(rel)
        by_device.setdefault((rel, int(f)), []).append(int(a))
    out = {}
    for (rel, f), adapters in by_device.items():
        for rank, a in enumerate(sorted(adapters)):
            out[(a, f)] = f"{rel}#{rank}"
    return out


def _without_usb_bus(path):
    """*path* without the USB bus numbers, which the kernel hands out anew at
    every start: "pci0000:00/0000:00:1c.5/0000:06:00.1/usb2/2-1/2-1:1.0" ->
    "pci0000:00/0000:00:1c.5/0000:06:00.1/usb/1/1:1.0". The USB controller
    (its PCI address) and the chain of ports below it stay."""
    parts = []
    for part in path.split("/"):
        if re.fullmatch(r"usb\d+", part):
            part = "usb"
        else:
            m = re.fullmatch(r"\d+-([\d.]+(?::[\d.]+)?)", part)
            if m:
                part = m.group(1)
        parts.append(part)
    return "/".join(parts)


def detect_tuners(probe=probe_delivery_systems, ports=frontend_ports):
    """Profiles for the frontends present now (disabled flags left to the caller)."""
    from .scan import find_adapters
    where = ports()
    out = []
    for a, f, name in find_adapters():
        p = new_profile(a, f, name, probe(a, f))
        if where.get((a, f)):
            p["port"] = where[(a, f)]
        out.append(p)
    return out


def _pair(saved, detected):
    """{index in *saved*: detected profile} for the local tuners.

    A saved tuner with a port finds the frontend at that port first, whatever
    its adapter number is now. A tuner saved before the port was kept finds
    the frontend with its device name, when exactly one saved tuner and one
    frontend have that name (the two halves of a dual card often have names
    of their own: "Dual Port 1", "Dual Port 2"). The rest (identical tuners
    saved without a port, a stick moved to another USB port) take the
    frontend at their adapter number, if no saved tuner found it before.
    """
    pairs = {}
    free = list(detected)
    for i, p in enumerate(saved):
        if is_network(p) or not p.get("port"):
            continue
        for d in free:
            if d.get("port") == p["port"]:
                pairs[i] = d
                free.remove(d)
                break
    unported = [i for i, p in enumerate(saved)
                if not is_network(p) and not p.get("port") and i not in pairs]
    for i in unported:
        name = (saved[i].get("name") or "").strip()
        if not name or name == f"Adapter {saved[i].get('adapter', 0)}":
            continue
        same = [d for d in free if (d.get("name") or "").strip() == name]
        if len(same) == 1 and sum((saved[j].get("name") or "").strip() == name
                                  for j in unported) == 1:
            pairs[i] = same[0]
            free.remove(same[0])
    for i, p in enumerate(saved):
        if is_network(p) or i in pairs:
            continue
        for d in free:
            if (d["adapter"], d.get("frontend", 0)) == (p["adapter"], p.get("frontend", 0)):
                pairs[i] = d
                free.remove(d)
                break
    return pairs


def _take(profile, found):
    """*profile* moved to where *found* (a detected frontend) is now."""
    profile["adapter"], profile["frontend"] = found["adapter"], found.get("frontend", 0)
    if found.get("port"):
        profile["port"] = found["port"]


def merge_profiles(saved, detected, legacy_adapters=None):
    """The saved profiles, completed with the frontends found now.

    Saved profiles keep the user's choices and take the detected adapter
    number, name and systems (see :func:`_pair` for how they are found); a
    frontend seen for the first time is added, enabled when it is in
    *legacy_adapters* (or when there is no such list). Saved profiles of
    hardware that is missing now are kept, with ``present`` False.
    """
    out = []
    pairs = _pair(saved, detected)
    found = {(p["adapter"], p["frontend"]): p for p in detected
             if not any(p is d for d in pairs.values())}
    for i, p in enumerate(saved):
        q = dict(p)
        if is_network(q):                    # a network tuner (SAT>IP, HDHomeRun)
            q["present"] = True
            out.append(q)
            continue
        d = pairs.get(i)
        q["present"] = d is not None
        if d is not None:
            _take(q, d)
            q["name"] = d["name"]
            q["systems"] = d["systems"] or q.get("systems", [])
        out.append(q)
    for key, d in found.items():
        q = dict(d)
        q["present"] = True
        if legacy_adapters is not None and not uses_default_adapters(legacy_adapters):
            q["enabled"] = d["adapter"] in legacy_adapters
        out.append(q)
    out.sort(key=lambda p: (p["adapter"], p["frontend"]))
    return out


def follow_ports(saved, ports, drop_missing=True, names=None):
    """The local tuners of *saved* at the adapter numbers they have now.

    *ports* is :func:`frontend_ports`, *names* {(adapter, frontend): device
    name} helps to find tuners saved without a port (see :func:`_pair`). A
    tuner that is not found is left out when another tuner has its adapter
    number now, so it does not tune that one (kept as it is with
    *drop_missing* False). Without ports (no sysfs) nothing changes.
    """
    if not ports:
        return [dict(p) for p in saved]
    names = names or {}
    detected = [{"adapter": a, "frontend": f, "port": port, "name": names.get((a, f), "")}
                for (a, f), port in sorted(ports.items())]
    pairs = _pair(saved, detected)
    out = []
    for i, p in enumerate(saved):
        q = dict(p)
        if i in pairs:
            _take(q, pairs[i])
        elif drop_missing and not is_network(q) and \
                (q["adapter"], q.get("frontend", 0)) in ports:
            continue                         # not found; the number is another tuner's now
        out.append(q)
    return out


def remember_ports(settings, ports=None, detect=None):
    """Keep where the tuners are connected, so that the choice of a tuner
    survives a restart that numbers the adapters in another order.

    Saved tuner profiles take the port of the frontend they use now (those
    saved before the port was kept, found by their device name or else by
    their adapter number, see :func:`_pair`; *detect()* gives the names) and
    their current adapter number; the
    older adapter list (only numbers) becomes tuner profiles as long as it
    still names the tuners the user chose. Returns True if *settings* changed.
    """
    ports = frontend_ports() if ports is None else ports
    if not ports:
        return False
    tuners = settings.get("tuners") or []
    if not tuners:
        adapters = settings.get("adapters")
        if uses_default_adapters(adapters):
            return False                     # every tuner is used: nothing to keep
        found = (detect or detect_tuners)()
        if not found:
            return False
        new = merge_profiles([], found, list(adapters))
        for p in new:
            p.pop("present", None)
        settings["tuners"] = new
        return True
    names = {}
    if detect is not None and any(not is_network(p) and not p.get("port") for p in tuners):
        names = {(d["adapter"], d.get("frontend", 0)): d.get("name", "") for d in detect()}
    # a tuner found now takes its port; one not found keeps none, so that it
    # cannot claim the port of another tuner
    new = follow_ports(tuners, ports, drop_missing=False, names=names)
    if new == list(tuners):
        return False
    settings["tuners"] = new
    on = [p for p in new if p.get("enabled", True) and not is_network(p)]
    settings["adapters"] = sorted({p["adapter"] for p in on}) or [0]
    return True


def is_placeholder(profile):
    """True for a tuner LinDVB only assumed and never saw: the older default
    "Adapter 0" kept in the settings while no hardware was connected. It has
    no reception types, no name of the device and no name of the user's own."""
    if is_network(profile) or profile.get("present", True):
        return False
    if profile.get("systems") or (profile.get("label") or "").strip():
        return False
    return (profile.get("name") or "").strip() in ("", f"Adapter {profile.get('adapter', 0)}")


def hardware_tuners(settings, detected):
    """The local DVB tuners for the preferences: (connected, not connected).

    *detected* are the frontends found now (:func:`detect_tuners`). Saved
    tuners that are missing now keep their settings; tuners that were never
    seen (:func:`is_placeholder`) and the SAT>IP tuners are left out.
    """
    saved = [p for p in settings.get("tuners") or [] if not is_network(p)]
    legacy = None if settings.get("tuners") else list(settings.get("adapters") or [0])
    merged = [p for p in merge_profiles(saved, detected, legacy) if not is_placeholder(p)]
    return ([p for p in merged if p.get("present", True)],
            [p for p in merged if not p.get("present", True)])


def no_tuner_reason(env=None, dvb_dir="/dev/dvb"):
    """Why no tuner is seen: "snap" (the dvb interface is not connected),
    "driver" (no /dev/dvb: driver or firmware missing) or "" (unknown)."""
    env = os.environ if env is None else env
    if not os.path.isdir(dvb_dir):
        # the snap sees the host's /dev too, so a missing /dev/dvb is the driver
        # there as well (dvb connects automatically from the Snap Store)
        return "driver"
    if env.get("SNAP_NAME") or env.get("SNAP"):
        return "snap"
    return ""


def uses_default_adapters(adapters):
    """True for the untouched older adapter setting ([0]): then every tuner found is used."""
    return list(adapters or []) in ([], [0])


def configured_profiles(settings, detect=None, ports=frontend_ports):
    """The profiles in the settings, else ones made from the older adapter list.

    With the untouched older setting, *detect()* (the tuners present) is used
    when it finds any, so a second tuner works without setting anything up.
    The tuners of the SAT>IP servers (lindvb.satip) and of the HDHomeRun
    devices (lindvb.hdhomerun) are always included. Saved tuners with a port
    take the adapter number they have now (*ports()*, see :func:`follow_ports`).
    """
    tuners = settings.get("tuners") or []
    if tuners:
        if any(p.get("port") for p in tuners):
            tuners = follow_ports(tuners, ports() if ports else {})
        return network_profiles([dict(p) for p in tuners], settings)
    if detect is not None and uses_default_adapters(settings.get("adapters")):
        found = detect()
        if found or settings.get("satip_servers") or settings.get("hdhomerun_devices"):
            return network_profiles(found, settings)
    return network_profiles(legacy_profiles(settings), settings)


def disabled_frontends(settings):
    """{(adapter, frontend)}: the local tuners switched off in the tuner settings,
    which the channel search does not offer either."""
    return {(p["adapter"], p.get("frontend", 0)) for p in configured_profiles(settings)
            if not is_network(p) and not p.get("enabled", True)}


def is_network(profile):
    """True for a tuner on the network (SAT>IP server, HDHomeRun)."""
    return bool(profile) and profile.get("type") in NETWORK_TYPES


def network_profiles(saved, settings):
    """*saved* with the tuners of the SAT>IP servers and HDHomeRun devices
    brought up to date (lindvb.satip.merge_profiles, lindvb.hdhomerun.merge_profiles)."""
    from . import hdhomerun, satip
    return hdhomerun.merge_profiles(satip.merge_profiles(saved, settings), settings)


def current_systems(profile, probe=probe_delivery_systems):
    """The delivery systems of the tuner as it is connected now.

    For a local tuner the frontend is asked (*probe(adapter, frontend)*): the
    device at an adapter number can be another one than when the profile was
    saved, such as a DVB-S2 stick plugged in where a DVB-C/T stick was, and
    then the stored systems are the old stick's. The stored ones are kept for
    a network tuner and when the frontend does not answer (not connected).
    """
    stored = list((profile or {}).get("systems") or [])
    if not profile or is_network(profile):
        return stored
    found = probe(profile["adapter"], profile.get("frontend", 0))
    return list(found) if found else stored


def active_profiles(settings, systems_for=None, detect=None, ports=frontend_ports):
    """Enabled profiles, highest priority first (then by adapter).

    *systems_for(adapter, frontend)* gives the delivery systems a local tuner
    reports now; they replace the stored ones (see :func:`current_systems`).
    """
    out = []
    for i, p in enumerate(configured_profiles(settings, detect, ports)):
        if not p.get("enabled", True):
            continue
        if systems_for is not None:
            p["systems"] = current_systems(p, systems_for)
        out.append((-int(p.get("priority", 0) or 0), i, p))
    return [p for _, _, p in sorted(out, key=lambda t: t[:2])]


# the reception types a combined tuner can be set to (profile["use"])
FAMILIES = {
    "sat": ("dvb-s", "dvb-s2", "turbo", "dss", "isdb-s"),
    "ter": ("dvb-t", "dvb-t2", "isdb-t", "atsc", "dtmb"),
    "cab": ("dvb-c", "dvb-c-a", "dvb-c-b", "dvb-c-c", "dvb-c2"),
}


def family_of(delsys):
    """"sat", "ter" or "cab" for a delivery system, "" if none."""
    for fam, systems in FAMILIES.items():
        if delsys in systems:
            return fam
    return ""


def families(profile):
    """The reception types the tuner's systems cover, in FAMILIES order."""
    have = {family_of(s) for s in profile.get("systems") or []}
    return [f for f in FAMILIES if f in have]


def display_name(profile):
    """The user's own name for the tuner, else the detected one."""
    return (profile.get("label") or "").strip() or profile.get("name") or \
        f"Adapter {profile.get('adapter', 0)}"


def supports(profile, delsys):
    """True if the tuner can receive channels of *delsys*.

    A combined tuner set to one reception type (``use``) only takes that one.
    """
    use = profile.get("use") or ""
    if use and len(families(profile)) > 1 and family_of(delsys) not in ("", use):
        return False
    systems = profile.get("systems") or []
    if not systems:
        return True
    return any(s in systems for s in COMPATIBLE.get(delsys, (delsys,)))


def tuner_lnb(profile, settings):
    """(LOF low, LOF high, switch frequency) in kHz for this tuner."""
    lnb = (profile or {}).get("lnb")
    if lnb and len(lnb) == 3 and all(lnb):
        return tuple(int(x) for x in lnb)
    return (int(settings["lnb_lof1"]), int(settings["lnb_lof2"]), int(settings["lnb_slof"]))


# -- transponders and shared cables ----------------------------------------------

def _family(delsys):
    if delsys in SAT_SYSTEMS:
        return "sat"
    for prefix in ("dvb-c", "dvb-t", "isdb-t", "atsc", "dtmb"):
        if delsys.startswith(prefix):
            return prefix
    return delsys


def same_transponder(a, b):
    """True if channels *a* and *b* are on one transponder (one tuner gets both)."""
    if a.is_iptv or b.is_iptv or _family(a.delsys) != _family(b.delsys):
        return False
    if a.tsid and b.tsid and a.onid and b.onid and (a.tsid, a.onid) != (b.tsid, b.onid):
        return False
    tol = SAT_TOLERANCE_KHZ if a.is_sat else TOLERANCE_KHZ
    if abs(a.frequency - b.frequency) > tol or a.stream_id != b.stream_id:
        return False
    if a.is_sat and ((a.polarity or "h").lower() != (b.polarity or "h").lower() or
                     a.diseqc != b.diseqc):
        return False
    return True


def sat_state(channel, lnb):
    """What a satellite channel asks of the cable: (DiSEqC port, band, polarisation)."""
    band = "high" if channel.frequency >= lnb[2] else "low"
    return (channel.diseqc, band, (channel.polarity or "h").lower())


def cable_conflict(profile, channel, busy, settings):
    """The busy tuner on the same cable that keeps *profile* from tuning *channel*.

    *busy* holds (profile, channel) pairs of the tuners in use. Returns the
    blocking pair, or None when the tuner is free to tune.
    """
    group = (profile.get("group") or "").strip()
    if not group or not channel.is_sat:
        return None
    from . import unicable
    uc = unicable.config(profile)
    want = sat_state(channel, tuner_lnb(profile, settings))
    for other, ch in busy:
        if other.get("adapter") == profile.get("adapter") or \
                (other.get("group") or "").strip() != group or not ch.is_sat:
            continue
        other_uc = unicable.config(other)
        if uc is not None or other_uc is not None:
            # single cable: every tuner has its own user band, only one per band
            if uc is not None and other_uc is not None and \
                    int(uc.get("slot", 0)) == int(other_uc.get("slot", 0)):
                return other, ch
            continue
        if sat_state(ch, tuner_lnb(other, settings)) != want:
            return other, ch
    return None


# -- the choice ------------------------------------------------------------------

ANALYSIS = "analysis"           # the user of a capture for a channel analysis


class NoTuner(RuntimeError):
    pass


def choose(channel, user, profiles, captures, settings, can_share=True):
    """Decide how to receive *channel* for *user* ("live" or a recording key).

    *captures* maps adapter -> capture (with ``channel``, ``channels``, ``users``
    and ``tuner``). Returns one of

    * ``("join", capture)``: the capture already carries the channel,
    * ``("share", capture)``: the capture's tuner is on the channel's transponder,
    * ``("tune", profile, preempt)``: tune *profile*; *preempt* is the capture
      of the live view or of a background channel analysis to stop first, or None.

    A channel analysis (*user* ``ANALYSIS``) only takes a free tuner.

    Raises :class:`NoTuner` with a message for the user.
    """
    for cap in captures.values():
        if channel.key in getattr(cap, "channels", {cap.channel.key}):
            return ("join", cap)
    if can_share:
        for cap in captures.values():
            if same_transponder(cap.channel, channel):
                return ("share", cap)

    suitable = [p for p in profiles if supports(p, channel.delsys)]
    if not suitable:
        raise NoTuner(f"No tuner for {systems_label([channel.delsys]) or channel.delsys} channels.")

    def busy(without=None):
        return [(c.tuner, c.channel) for a, c in captures.items() if a != without]

    for p in suitable:
        if p["adapter"] not in captures and not cable_conflict(p, channel, busy(), settings):
            return ("tune", p, None)

    if user == ANALYSIS:
        raise NoTuner("No free tuner for the analysis.")
    # Take a tuner from a channel analysis in the background, else from the
    # live view (a recording always may; the live view gives up its own tuner
    # when it switches channel). Stopping it may also free a tuner on its cable.
    for only in ({ANALYSIS}, {"live"}):
        for a, cap in captures.items():
            if cap.users != only:
                continue
            for p in suitable:
                if p["adapter"] in captures and p["adapter"] != a:
                    continue
                if not cable_conflict(p, channel, busy(without=a), settings):
                    return ("tune", p, cap)
    if user == "live":
        raise NoTuner("All tuners are busy recording.")
    raise NoTuner("No free tuner for the recording.")
