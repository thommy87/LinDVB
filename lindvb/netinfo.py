# SPDX-License-Identifier: GPL-2.0-or-later
"""What a broadcast network says about its own channel list (the NIT).

Section 11 of the stream concept ("Senderliste aus dem Netz"). The network
information table names the programme number (logical channel number, LCN)
of each service, whether the service shows in the list, which number a HD
copy of a service takes, the regions a transport stream is meant for and,
in the Nordic countries, several channel lists to choose from:

* logical_channel_descriptor 0x83: E-Book/EACEM, UK D-Book, Italy, France,
  Spain, Australia, New Zealand ... (10-bit numbers; NorDig v1: 14-bit)
* NorDig logical_channel_descriptor v2 0x87: named lists per country/region
* HD_simulcast_logical_channel_descriptor 0x88 (D-Book, NorDig)
* service_attribute_descriptor 0x86 (D-Book): numeric selection, visibility
* target_region_descriptor and target_region_name_descriptor (extension
  descriptors 0x09 and 0x0A, EN 300 468 6.4.12/6.4.13)

The private descriptors count only after a private_data_specifier_descriptor
(0x5F) in the same loop that allows them. Kept free of GTK and GStreamer, and
free of any question about how the channel is received: it moves unchanged
into the DVB profile (stage G of the concept).
"""

from dataclasses import dataclass, field

LCN = 0x83
SERVICE_ATTRIBUTE = 0x86
NORDIG_LCN_V2 = 0x87
HD_SIMULCAST = 0x88
PRIVATE_DATA_SPECIFIER = 0x5F
NETWORK_NAME = 0x40
EXTENSION = 0x7F
TARGET_REGION = 0x09
TARGET_REGION_NAME = 0x0A

PDS_EACEM = 0x00000028           # EACEM / E-Book (also Italy, France, Spain ...)
PDS_NORDIG = 0x00000029
PDS_DTG = 0x0000233A              # UK Digital TV Group (D-Book)
PDS_AUSTRALIA = 0x00003200        # Free TV Australia operational practice

# The logical channel descriptor 0x83 under these specifiers (and without
# any): other specifiers use tag 0x83 for something else.
_LCN_SPECIFIERS = {0, PDS_EACEM, PDS_NORDIG, PDS_DTG, PDS_AUSTRALIA, 0x00000037}

# numbers that lose a conflict start here (Italy 850-999, UK 800+)
OVERFLOW = 850


def _u16(b, i):
    return (b[i] << 8) | b[i + 1]


def _text(data):
    from .epgsources import dvb_text
    try:
        return dvb_text(bytes(data))
    except Exception:  # noqa: BLE001 - a name is never worth a failed table
        return ""


@dataclass
class Service:
    """What the network says of one service."""
    lcn: int = 0
    visible: bool = True
    selectable: bool = True            # can be chosen by its number
    hd_lcn: int = 0                    # HD simulcast: the number it takes instead
    hd_visible: bool = True
    shown: bool = True                 # service_attribute_descriptor's visible flag
    lists: dict = field(default_factory=dict)   # NorDig v2: list id -> [lcn, visible]


@dataclass
class Network:
    network_id: int
    name: str = ""
    # (onid, tsid) -> [(country, depth, primary, secondary, tertiary), ...]
    regions: dict = field(default_factory=dict)
    # "onid:tsid:sid" -> Service
    services: dict = field(default_factory=dict)
    # NorDig v2: list id -> [name, country]
    lists: dict = field(default_factory=dict)
    # "country:depth:primary:secondary:tertiary" -> name
    region_names: dict = field(default_factory=dict)
    # "table:section" -> version, the sections taken
    versions: dict = field(default_factory=dict)

    def service(self, onid, tsid, sid):
        return self.services.setdefault(f"{onid}:{tsid}:{sid}", Service())


def region_key(country, depth, primary=0, secondary=0, tertiary=0):
    return f"{country}:{depth}:{primary}:{secondary}:{tertiary}"


def parse_target_regions(body):
    """[(country, depth, primary, secondary, tertiary)] of a
    target_region_descriptor body (after the extension tag)."""
    if len(body) < 3:
        return []
    default = body[:3].decode("latin-1", "replace").upper()
    out, i = [], 3
    while i < len(body):
        flags = body[i]
        i += 1
        country = default
        if flags & 0x04:
            if i + 3 > len(body):
                break
            country = body[i:i + 3].decode("latin-1", "replace").upper()
            i += 3
        depth = flags & 0x03
        p = s = t = 0
        need = {0: 0, 1: 1, 2: 2, 3: 4}[depth]
        if i + need > len(body):
            break
        if depth >= 1:
            p = body[i]
        if depth >= 2:
            s = body[i + 1]
        if depth == 3:
            t = _u16(body, i + 2)
        i += need
        out.append((country, depth, p, s, t))
    return out


def parse_target_region_names(body):
    """(language, [(country, depth, primary, secondary, tertiary, name)]) of
    a target_region_name_descriptor body (after the extension tag)."""
    if len(body) < 6:
        return "", []
    country = body[:3].decode("latin-1", "replace").upper()
    lang = body[3:6].decode("latin-1", "replace").lower()
    out, i = [], 6
    while i < len(body):
        depth, ln = body[i] >> 6, body[i] & 0x3F
        i += 1
        name = _text(body[i:i + ln])
        i += ln
        need = {1: 1, 2: 2, 3: 4}.get(depth, 0)
        if not depth or i + need > len(body):
            break
        p = body[i]
        s = body[i + 1] if depth >= 2 else 0
        t = _u16(body, i + 2) if depth == 3 else 0
        i += need
        out.append((country, depth, p, s, t, name))
    return lang, out


def _descriptors(data):
    """(tag, body, private_data_specifier) of a descriptor loop."""
    i, pds = 0, 0
    while i + 2 <= len(data):
        tag, ln = data[i], data[i + 1]
        body = data[i + 2:i + 2 + ln]
        i += 2 + ln
        if len(body) < ln:
            return
        if tag == PRIVATE_DATA_SPECIFIER and ln >= 4:
            pds = int.from_bytes(body[:4], "big")
            continue
        yield tag, body, pds


def _numbers(body, bits=10):
    """[(service_id, visible, number)] of a 4-byte-per-service loop."""
    mask = (1 << bits) - 1
    return [(_u16(body, k), bool(body[k + 2] & 0x80), _u16(body, k + 2) & mask)
            for k in range(0, len(body) - 3, 4)]


def _nordig_lists(body):
    """[(list id, name, country, [(sid, visible, lcn)])] of a 0x87 body."""
    out, i = [], 0
    while i + 2 <= len(body):
        list_id, nl = body[i], body[i + 1]
        name = _text(body[i + 2:i + 2 + nl])
        i += 2 + nl
        if i + 4 > len(body):
            break
        country = body[i:i + 3].decode("latin-1", "replace").upper()
        dl = body[i + 3]
        entries = _numbers(body[i + 4:i + 4 + dl])
        i += 4 + dl
        out.append((list_id, name, country, entries))
    return out


def _ts_descriptors(net, onid, tsid, data):
    for tag, body, pds in _descriptors(data):
        if tag == LCN and pds in _LCN_SPECIFIERS:
            bits = 14 if pds == PDS_NORDIG else 10
            for sid, visible, lcn in _numbers(body, bits):
                s = net.service(onid, tsid, sid)
                s.lcn, s.visible = lcn, visible
        elif tag == NORDIG_LCN_V2 and pds == PDS_NORDIG:
            for list_id, name, country, entries in _nordig_lists(body):
                net.lists[str(list_id)] = [name, country]
                for sid, visible, lcn in entries:
                    net.service(onid, tsid, sid).lists[str(list_id)] = [lcn, visible]
        elif tag == HD_SIMULCAST and pds in (PDS_DTG, PDS_NORDIG, PDS_EACEM):
            for sid, visible, lcn in _numbers(body):
                s = net.service(onid, tsid, sid)
                s.hd_lcn, s.hd_visible = lcn, visible
        elif tag == SERVICE_ATTRIBUTE and pds == PDS_DTG:
            for k in range(0, len(body) - 2, 3):
                s = net.service(onid, tsid, _u16(body, k))
                s.selectable = bool(body[k + 2] & 0x02)
                s.shown = bool(body[k + 2] & 0x01)
        elif tag == EXTENSION and body and body[0] == TARGET_REGION:
            net.regions[f"{onid}:{tsid}"] = [list(r) for r in parse_target_regions(body[1:])]


def _network_descriptors(net, data):
    for tag, body, _pds in _descriptors(data):
        if tag == NETWORK_NAME:
            net.name = _text(body) or net.name
        elif tag == EXTENSION and body and body[0] == TARGET_REGION_NAME:
            _lang, names = parse_target_region_names(body[1:])
            for country, depth, p, s, t, name in names:
                net.region_names[region_key(country, depth, p, s, t)] = name


class NetInfo:
    """The NIT sections seen, network by network. ``feed`` takes a raw NIT
    section (actual 0x40 or other 0x41) and says whether it told anything new."""

    def __init__(self):
        self.networks = {}            # network id -> Network

    def feed(self, section):
        section = bytes(section)
        if len(section) < 16 or section[0] not in (0x40, 0x41) or not section[1] & 0x80:
            return False
        length = ((section[1] & 0x0F) << 8) | section[2]
        end = 3 + length - 4
        if end > len(section) or length < 13:
            return False
        from .epgsources import crc_ok
        if not crc_ok(section[:3 + length]):
            return False
        nid = _u16(section, 3)
        version = (section[5] >> 1) & 0x1F
        tag = f"{section[0]}:{section[6]}"
        net = self.networks.get(nid)
        if net is not None and net.versions.get(tag) == version:
            return False
        if net is None:
            net = self.networks[nid] = Network(nid)
        try:
            nl = ((section[8] & 0x0F) << 8) | section[9]
            _network_descriptors(net, section[10:10 + nl])
            i = 10 + nl
            tl = ((section[i] & 0x0F) << 8) | section[i + 1]
            i += 2
            stop = min(end, i + tl)
            while i + 6 <= stop:
                tsid, onid = _u16(section, i), _u16(section, i + 2)
                dl = ((section[i + 4] & 0x0F) << 8) | section[i + 5]
                _ts_descriptors(net, onid, tsid, section[i + 6:min(stop, i + 6 + dl)])
                i += 6 + dl
        except IndexError:
            return False
        net.versions[tag] = version
        return True

    def covers(self, onid, tsid):
        """A NIT seen names the transport stream (onid, tsid)."""
        prefix = f"{onid}:{tsid}:"
        return any(k.startswith(prefix) for n in self.networks.values() for k in n.services) \
            or any(f"{onid}:{tsid}" in n.regions for n in self.networks.values())

    def lists(self):
        """NorDig v2 channel lists: [(network id, list id, name, country)]."""
        return [(n.network_id, lid, name, country)
                for n in self.networks.values() for lid, (name, country) in sorted(n.lists.items())]

    def regions(self):
        """The target regions named: [(region key, name)], most general first."""
        out = {}
        for n in self.networks.values():
            out.update(n.region_names)
        for n in self.networks.values():
            for regs in n.regions.values():
                for r in regs:
                    out.setdefault(region_key(*r), "")
        return sorted(out.items(), key=lambda kv: (int(kv[0].split(":")[1]), kv[1], kv[0]))

    # -- storage ----------------------------------------------------------------------

    def to_dict(self):
        from dataclasses import asdict
        return {str(k): asdict(n) for k, n in self.networks.items()}

    @classmethod
    def from_dict(cls, d):
        info = cls()
        for k, v in (d or {}).items():
            try:
                services = {sk: Service(**sv) for sk, sv in v.get("services", {}).items()}
                info.networks[int(k)] = Network(**dict(v, services=services))
            except (TypeError, ValueError):
                continue
        return info


# -- numbering ---------------------------------------------------------------------------

@dataclass
class Number:
    lcn: int
    visible: bool
    selectable: bool
    hd: bool = False                   # the number comes from the HD simulcast descriptor
    region: object = None              # True / False: in the chosen region, None: not said


def _in_region(regions, chosen):
    """A transport stream meant for *regions* is in the region *chosen* (a
    region key): one of its regions is the chosen one or contains it."""
    if not regions or not chosen:
        return None
    c = chosen.split(":")
    for country, depth, p, s, t in regions:
        want = [country, p, s, t][:depth + 1]
        have = [c[0], int(c[2]), int(c[3]), int(c[4])][:depth + 1]
        if int(c[1]) >= depth and want == have:
            return True
    return False


def numbers(info, region="", lists=None):
    """{"onid:tsid:sid": Number} from what the networks said. *region* is the
    chosen region key, *lists* {network id: NorDig list id} the chosen lists
    (else the first of each network)."""
    lists = lists or {}
    out = {}
    for net in info.networks.values():
        pick = str(lists.get(str(net.network_id), lists.get(net.network_id, "")))
        if net.lists and pick not in net.lists:
            pick = sorted(net.lists)[0]
        for key, s in net.services.items():
            lcn, visible = s.lcn, s.visible
            if pick and pick in s.lists:
                lcn, visible = s.lists[pick][0], bool(s.lists[pick][1])
            hd = bool(s.hd_lcn)
            if hd:
                lcn, visible = s.hd_lcn, s.hd_visible
            visible = visible and s.shown
            if not lcn:
                continue
            onid, tsid, _sid = key.split(":")
            out[key] = Number(lcn, visible, s.selectable, hd,
                              _in_region(net.regions.get(f"{onid}:{tsid}"), region))
    return out


def lookup(table, channel):
    """The Number of *channel* (onid, tsid, sid) in *table*, or None. Without
    an original network id the transport stream and service decide."""
    n = table.get(f"{channel.onid}:{channel.tsid}:{channel.sid}")
    if n is not None or channel.onid:
        return n
    hits = [v for k, v in table.items() if k.endswith(f":{channel.tsid}:{channel.sid}")]
    return hits[0] if len(hits) == 1 else None


def assign(channels, table, group_of, quality=None, overrides=None):
    """Give the *channels* their programme numbers from *table* (``numbers``).

    Numbers count per group (``group_of(channel)``: antenna, cable,
    satellite): the same number in two groups is no conflict. Two services
    of a group asking for one number: a channel the user picked for it
    (*overrides* {channel key: number}) wins, then the HD simulcast copy, then
    the one in the chosen region, then the better signal (*quality*
    {frequency kHz: C/N dB}), then the one that had it. The others move to
    the first free numbers from OVERFLOW. Channels without a number in
    *table* stay as they are. Sets lcn, visible and selectable; returns the conflicts
    [(group, number, winner, [losers])]."""
    quality, overrides = quality or {}, overrides or {}
    groups = {}
    for c in channels:
        groups.setdefault(group_of(c), []).append(c)
    conflicts = []
    for group, chans in groups.items():
        wants = {}
        for c in chans:
            n = lookup(table, c)
            if n is None:
                continue
            c.visible, c.selectable = n.visible, n.selectable
            want = overrides.get(c.key, n.lcn)
            wants.setdefault(want, []).append((c, n))
        taken = set(wants)
        free = OVERFLOW
        for lcn in sorted(wants):
            cands = sorted(wants[lcn], key=lambda cn: (
                overrides.get(cn[0].key) != lcn, not cn[1].hd, cn[1].region is False,
                -quality.get(cn[0].frequency, 0.0), cn[0].lcn != lcn, cn[0].key))
            cands[0][0].lcn = lcn
            if len(cands) > 1:
                losers = []
                for c, _n in cands[1:]:
                    while free in taken:
                        free += 1
                    c.lcn = free
                    taken.add(free)
                    losers.append(c)
                conflicts.append((group, lcn, cands[0][0], losers))
    return conflicts


# -- the channel list ---------------------------------------------------------------------

# where the numbers of the networks apply by default: antenna only. Cable and
# satellite lists keep their order unless the user switches them on
# (Preferences ▸ Channels), so that an update renumbers nobody's list.
DEFAULT_SOURCES = ("ter",)


def numbered_family(channel):
    """The source family ("sat", "cab", "ter") whose numbers *channel* takes
    from the NIT, or "" when its standard numbers channels otherwise (ATSC,
    ISDB) or it is no broadcast channel (internet, DVB-I, Tvheadend)."""
    from . import delivery
    if getattr(channel, "dvbi_id", "") or getattr(channel, "tvh_server", "") or \
            getattr(channel, "is_iptv", False):
        return ""
    d = delivery.info(getattr(channel, "delsys", ""))
    return d.family if d.numbers == "nit" else ""


def apply(channels, info, settings, quality=None):
    """Number the broadcast *channels* as their networks say (*info*: NetInfo),
    with the user's choices from *settings*: the sources it applies to
    ("lcn_sources"), the region ("lcn_region"), the NorDig lists
    ("lcn_lists") and the numbers picked in a conflict ("lcn_overrides").
    Channels of a source it does not apply to lose a number given before.
    Returns the conflicts (see ``assign``)."""
    sources = set(settings.get("lcn_sources", DEFAULT_SOURCES) or ())
    mine, off = [], []
    for c in channels:
        fam = numbered_family(c)
        if not fam:
            continue
        (mine if fam in sources else off).append(c)
    def from_network(c):
        # a number the network gave (its transport stream is known), not
        # one the user typed into the channel editor for a channel without
        return info.covers(c.onid, c.tsid) and c.key not in overrides

    overrides = settings.get("lcn_overrides", {}) or {}
    for c in off:
        if from_network(c):
            c.lcn, c.visible, c.selectable = 0, True, True
    if not mine:
        return []
    table = numbers(info, settings.get("lcn_region", ""), settings.get("lcn_lists", {}))
    for c in mine:
        if lookup(table, c) is None and from_network(c):
            # the network no longer numbers it
            c.lcn, c.visible, c.selectable = 0, True, True
    return assign(mine, table, numbered_family, quality, overrides)


class Store:
    """The networks seen, kept between sessions (networks.json beside the
    channel list), so that numbers learnt while watching stay."""

    def __init__(self, path=None):
        if path is None:
            from .config import CONFIG_DIR
            path = CONFIG_DIR / "networks.json"
        self.path = path
        self.info = NetInfo()
        self.load()

    def load(self):
        import json
        try:
            self.info = NetInfo.from_dict(json.loads(self.path.read_text()))
        except (OSError, ValueError):
            self.info = NetInfo()

    def save(self):
        import json
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.info.to_dict()))
        tmp.replace(self.path)

    def feed(self, section):
        return self.info.feed(section)
