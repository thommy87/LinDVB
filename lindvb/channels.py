# SPDX-License-Identifier: GPL-2.0-or-later
"""Channel model, channel database, and import/export of common list formats.

Supported formats:
  * dvbv5 channel files (output of dvbv5-scan, read/write)
  * VDR channels.conf (read)
  * Enigma2 lamedb version 4 (read)
  * M3U / M3U8 playlists for IPTV (read/write)
  * CSV (read/write, LinDVB's own column layout)
  * DVBViewer channel lists (*.ini, read) so existing lists can be migrated
  * LinDVB's own channel file (*.json, read/write): every channel with all
    its fields, also DVB-I services, and the favourites lists, so nothing is
    lost on the way to another computer or back
"""

import configparser
import csv
import html
import io
import json
import os
import re
import urllib.parse
from dataclasses import asdict, dataclass, field, fields

from .config import CONFIG_DIR

# Internet channels from a DVB-I list that name a content guide take their
# programme guide from it, ahead of XMLTV (the app sets this from the
# "dvbi_guide" setting).
DVBI_GUIDE_FIRST = True
# Internet TV channels go through a capture (lindvb.ipstream) for timeshift;
# set by the app from the setting "iptv_timeshift"
IPTV_TIMESHIFT = True

SAT_SYSTEMS = ("dvb-s", "dvb-s2", "turbo", "isdb-s")


TEXT_MAX = 200                   # characters at most of a channel's name, group or list


def short_text(text, limit=TEXT_MAX):
    """*text* cut to *limit* characters (with "…"), whitespace runs made one
    space when it is longer."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


@dataclass
class Channel:
    name: str
    delsys: str = "dvb-s2"          # dvbsrc nick, or "iptv"
    root: str = ""                   # e.g. satellite or network name
    category: str = ""               # provider / bouquet
    frequency: int = 0               # kHz
    polarity: str = ""               # "h" / "v" (satellite)
    symbol_rate: int = 0             # kBd
    modulation: str = "auto"         # dvbsrc nick
    fec: str = "auto"
    bandwidth_hz: int = 0
    stream_id: int = -1
    diseqc: int = -1                 # -1 = none, 0..3 = committed port
    sid: int = 0
    tsid: int = 0
    onid: int = 0
    nid: int = 0                     # network id (NIT actual of the transponder)
    pmt_pid: int = 0
    pcr_pid: int = 0
    video_pid: int = 0
    audio_pids: list = field(default_factory=list)
    teletext_pid: int = 0
    subtitle_pids: list = field(default_factory=list)
    ait_pid: int = 0                 # HbbTV application signalling (learnt from the PMT)
    data_pids: list = field(default_factory=list)  # other streams of the PMT (data services)
    # PIDs another PMT of the service moved its streams to (the regional windows
    # of SAT.1): filtered too, the capture puts them on the PIDs above (pmtfollow)
    alt_pids: list = field(default_factory=list)
    encrypted: bool = False
    radio: bool = False
    service_type: int = 0            # DVB service_type (SDT, or Tvheadend's), 0 = unknown
    seen_video: str = ""             # "UHD" / "HD" / "SD": the picture last seen on it
    url: str = ""                    # for IPTV
    tvg_id: str = ""                 # IPTV: tvg-id / tvg-name from the M3U
    tvg_name: str = ""
    xmltv_id: str = ""               # IPTV: matched XMLTV guide channel
    xmltv_manual: bool = False       # the match was chosen by the user
    spi_id: str = ""                 # radio: matched RadioDNS SPI station (lindvb.radiodns)
    favourite: bool = False
    number: int = 0
    vchannel: str = ""               # ATSC virtual channel "7.1" (major.minor)
    # DVB-I (see lindvb.dvbi): the service's unique identifier, its logical
    # channel number, the LCN flags, the logo and all service instances of
    # the service (the tuning fields above hold the instance in use)
    dvbi_id: str = ""
    lcn: int = 0
    selectable: bool = True
    visible: bool = True
    logo_url: str = ""
    logo: str = ""                   # downloaded logo file
    dvbi_instances: list = field(default_factory=list)
    dvbi_alt_names: list = field(default_factory=list)
    dvbi_cg: str = ""                # content guide service reference
    dvbi_guide: dict = field(default_factory=dict)   # content guide endpoints
    dvbi_periods: list = field(default_factory=list)  # availability (pop-up channel)
    dvbi_oos_logo: str = ""          # out-of-service banner image URL
    dvbi_apps: list = field(default_factory=list)    # linked HbbTV applications (url, type, role)
    dvbi_country: str = ""           # the country of its list (HbbTV country, youth protection)
    # the list block it comes from: "" the country's list, else the id of a
    # list the viewer added (settings "dvbi_own_lists", lindvb.dvbi_blocks)
    dvbi_block: str = ""
    tvh_server: str = ""             # Tvheadend: the server the channel comes from (lindvb.tvheadend)
    groups: list = field(default_factory=list)   # Tvheadend: all channel tags that are groups
    tvh_networks: list = field(default_factory=list)  # Tvheadend: the networks of its services
    # catch-up (lindvb.catchup): the provider's archive of the last days
    catchup: str = ""                # "", "default", "append", "shift", "flussonic", "xc"
    catchup_days: int = 0
    catchup_source: str = ""         # the address template ("default" / "append")
    # Widevine (lindvb.widevine): the licence server, in Kodi's license_key
    # form "URL|headers|body|answer"; "" if the stream is clear or its
    # manifest names the server
    drm_license: str = ""
    # IPTV: the other imported lists (their names) that have the same stream;
    # the channel is kept once, in the group ``root`` of the first of them
    # (lindvb.iptvsources), and the list filter shows it under each
    also_in: list = field(default_factory=list)

    @property
    def is_iptv(self):
        return self.delsys == "iptv"

    @property
    def via_url(self):
        """Played and recorded from its web address with GStreamer (internet
        streams), not through a tuner capture. Tvheadend channels are internet
        channels too, but their transport stream goes through a capture
        (timeshift, recordings, teletext, HbbTV) like a tuner's; so do
        internet TV channels with timeshift on (buffered)."""
        return self.is_iptv and not self.tvh_server and not self.buffered

    @property
    def takes_capture(self):
        """Watching or recording it takes a capture (a tuner, a SAT>IP or
        HDHomeRun tuner, a Tvheadend stream or LinDVB's own reader of an
        internet stream), which can run short. The capability the timers ask
        for instead of the kind of reception."""
        return not self.via_url

    @property
    def buffered(self):
        """An internet TV or radio channel that LinDVB reads into a capture
        itself (lindvb.ipstream) for timeshift. The song titles of a radio
        station go into the buffer with it (ipstream.META_PID)."""
        if not (IPTV_TIMESHIFT and self.is_iptv and self.url) or self.tvh_server:
            return False
        scheme = self.url.split("://", 1)[0].lower() if "://" in self.url else ""
        return scheme in ("http", "https", "udp", "rtp")

    def __post_init__(self):
        # a name of a list read wrongly (a web page taken for an M3U: a whole
        # line of HTML) is drawn as wide as it is long, a million pixels and
        # more: GTK cannot make the window's surface and crashes (28.11.2026)
        self.name = short_text(self.name)
        self.category = short_text(self.category)
        self.root = short_text(self.root)

    @property
    def plays_url(self):
        """Has an address a plain player can show (picture in picture, mosaic)."""
        return bool(self.is_iptv and self.url and not self.tvh_server)

    @property
    def is_sat(self):
        return self.delsys in SAT_SYSTEMS

    @property
    def key(self):
        """Stable identifier used for favourites, EPG and timers."""
        if self.dvbi_id:
            return "dvbi:" + self.dvbi_id
        if self.is_iptv:
            return "url:" + self.url
        return f"{self.delsys}:{self.frequency}:{self.polarity}:{self.sid}"

    @property
    def mux_key(self):
        return f"{self.delsys}:{self.frequency}:{self.polarity}:{self.stream_id}"

    @property
    def epg_key(self):
        if self.is_iptv:
            if self.dvbi_id and DVBI_GUIDE_FIRST and self.dvbi_guide.get("schedule"):
                return "dvbi:" + self.dvbi_id
            if self.xmltv_id:
                return "xmltv:" + self.xmltv_id
            if self.dvbi_id:
                return "dvbi:" + self.dvbi_id
            if self.spi_id:
                return "spi:" + self.spi_id
            return "iptv:" + self.name.lower()
        return f"{self.tsid}:{self.sid}"

    @property
    def tvh_eit_key(self):
        """Tvheadend: the store key of the broadcast EIT that came with the
        channel's stream (lindvb.tuner.Capture._tvh_eit_key)."""
        return "tvh:" + self.key

    @property
    def epg_links(self):
        """All guide keys of the channel, ``epg_key`` first: the broadcast EIT,
        the DVB-I content guide (when it is loaded) and XMLTV. The EPG store
        merges them by the source priority (lindvb.epgmerge)."""
        keys = [self.epg_key]
        if self.dvbi_id and DVBI_GUIDE_FIRST and self.dvbi_guide.get("schedule"):
            keys.append("dvbi:" + self.dvbi_id)
        if self.xmltv_id:
            keys.append("xmltv:" + self.xmltv_id)
        if self.spi_id:
            keys.append("spi:" + self.spi_id)
        if self.tvh_server:
            # Tvheadend passes the service's own EIT; the capture keeps it under
            # the channel's own key, the stream's ids can be the same on all channels
            keys.append(self.tvh_eit_key)
        return list(dict.fromkeys(keys))

    def has_stream_pids(self):
        """The channel list knows the picture or sound PIDs of the channel. A
        search that gave up before the PMT of a service came (big transponders)
        stores the PMT PID alone: such a channel needs the whole transponder."""
        return bool(self.video_pid or self.audio_pids)

    def pids(self):
        p = [0, 1, 16, 17, 18, 20, self.pmt_pid, self.pcr_pid, self.video_pid,
             self.teletext_pid, self.ait_pid, *self.audio_pids, *self.subtitle_pids,
             *self.data_pids, *self.alt_pids]
        return sorted({x for x in p if 0 <= x < 8191} | {0})

    @classmethod
    def from_dict(cls, d):
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


# the order of the number ranges when several sources bring numbers
_NUMBER_GROUPS = ("ter", "cab", "sat", "dvbi")


def number_group(c):
    """The numbering a channel's LCN belongs to: its DVB-I list, else the
    family of its broadcast network (lindvb.netinfo). Numbers count per group."""
    if c.dvbi_id:
        return "dvbi"
    from .delivery import info
    return info(c.delsys).family


def number_order(channels, manual=False):
    """*channels* in channel number order as (channel, number) pairs: 1, 2,
    3 ... in list order. Unless *manual*, channels with a logical channel
    number (LCN: from a DVB-I service list or from the NIT of their
    broadcast network, lindvb.netinfo) keep it and come first: the numbers
    count per source (antenna, cable, satellite, DVB-I), so each source
    keeps the numbers its network gives, one source after the other. The
    other channels follow after the highest LCN. Changes nothing."""
    lcn = [] if manual else [c for c in channels if c.lcn > 0]
    if not lcn:
        return [(c, i) for i, c in enumerate(channels, 1)]

    def rank(c):
        g = number_group(c)
        return _NUMBER_GROUPS.index(g) if g in _NUMBER_GROUPS else len(_NUMBER_GROUPS)

    lcn.sort(key=lambda c: (rank(c), c.lcn))
    rest = [c for c in channels if c.lcn <= 0]
    top = max(c.lcn for c in lcn)
    return [(c, c.lcn) for c in lcn] + [(c, i) for i, c in enumerate(rest, top + 1)]


def numbered(channels, manual=False):
    """*channels* in number order with ``number`` set (see ``number_order``)."""
    out = []
    for c, n in number_order(channels, manual):
        c.number = n
        out.append(c)
    return out


def _spares(channel, block):
    """The own instances of *channel* as spare instances from *block*."""
    return [dict(d, block=block) for d in channel.dvbi_instances if "block" not in d]


def _without_spares(instances, block):
    return [d for d in instances if d.get("block") != block]


def _keep_from(c, prev, block):
    """What the channel *c* of a list update keeps of the channel it
    replaces: favourite, guide match, logo, picture seen and the spare
    instances other blocks gave it."""
    c.favourite = prev.favourite
    if prev.xmltv_manual or not c.xmltv_id:
        c.xmltv_id, c.xmltv_manual = prev.xmltv_id, prev.xmltv_manual
    c.spi_id = c.spi_id or prev.spi_id
    if not c.logo:
        c.logo = prev.logo
    c.seen_video = c.seen_video or prev.seen_video
    if prev.dvbi_block == block:
        c.dvbi_instances += [d for d in prev.dvbi_instances
                             if d.get("block") not in (None, block)]


def _merge(c, prev, other, block, rank, displaced, fresh):
    """Merge the channel *c* of a list update of *block* (see
    ChannelDB.replace_dvbi): *prev* is the channel it replaces, *other* the
    copy of it in another block. Returns "added", "updated" or ""."""
    if other is not None and rank.get(other.dvbi_block, len(rank)) < rank[block]:
        # an earlier block has it: a spare instance there
        other.dvbi_instances += _spares(c, block)
        return "updated" if prev else ""
    if other is not None:
        # a later block had it: this one takes over
        displaced.add(other.key)
        c.dvbi_instances += _spares(other, other.dvbi_block)
        prev = prev or other
    if prev:
        _keep_from(c, prev, block)
    fresh.append(c)
    return "updated" if prev else "added"


class ChannelDB:
    path = CONFIG_DIR / "channels.json"
    # the user put the channels in an order of their own (channel editor):
    # the list order counts, the LCNs of a DVB-I list no longer
    manual_order = False

    def __init__(self):
        self.channels: list[Channel] = []
        self.load()

    def load(self):
        try:
            data = json.loads(self.path.read_text())
            self.channels = [Channel.from_dict(d) for d in data]
        except (OSError, ValueError):
            self.channels = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(c) for c in self.channels], indent=1))
        tmp.replace(self.path)

    def renumber(self):
        """Number the channels 1, 2, 3 ... in list order (see ``numbered``)."""
        self.channels[:] = numbered(self.channels, self.manual_order)

    def dvbi_channels(self):
        return [c for c in self.channels if c.dvbi_id]

    def replace_dvbi(self, new, block="", order=None):
        """Replace the channels of the DVB-I list block *block* ("" the
        country's list, else an added list) with *new* (a list update).
        Favourites and guide matches of services that stay are kept.

        *order* lists the block ids from the first to the last (the country's
        list first). A service that is in two blocks (same DVB-I identifier)
        is one channel, from the earlier block; the instances of the other
        copy are kept with it for failover (marked with their block).
        Returns (added, updated, removed)."""
        order = list(order) if order else [""]
        if block not in order:
            order.append(block)
        rank = {b: i for i, b in enumerate(order)}
        old = {c.key: c for c in self.channels if c.dvbi_id and c.dvbi_block == block}
        others = {c.key: c for c in self.channels if c.dvbi_id and c.dvbi_block != block}
        # this block's spare instances in other blocks' channels are made anew
        for o in others.values():
            o.dvbi_instances = _without_spares(o.dvbi_instances, block)
        displaced, fresh = set(), []
        added = updated = 0
        for c in new:
            c.dvbi_block = block
            kind = _merge(c, old.pop(c.key, None), others.get(c.key), block, rank,
                          displaced, fresh)
            added += kind == "added"
            updated += kind == "updated"
        self._place_block(fresh, block, displaced, rank)
        self.renumber()
        return added, updated, len(old)

    def _place_block(self, fresh, block, displaced, rank):
        """Put the new channels of *block* into the list (see replace_dvbi)."""
        def stays(c):
            return c.key not in displaced and (not c.dvbi_id or c.dvbi_block != block)
        if self.manual_order:
            # an order of the user's own: the channels that stay keep their
            # place, new ones come at the end
            byk = {c.key: c for c in fresh}
            out = []
            for c in self.channels:
                if stays(c):
                    out.append(c)
                elif c.key in byk:
                    out.append(byk.pop(c.key))
            self.channels[:] = out + list(byk.values())
            return
        # the blocks in their order, then the other channels
        rest = [c for c in self.channels if stays(c)]
        dv = fresh + [c for c in rest if c.dvbi_id]
        dv.sort(key=lambda c: rank.get(c.dvbi_block, len(rank)))
        self.channels[:] = dv + [c for c in rest if not c.dvbi_id]

    def remove_dvbi_block(self, block):
        """Remove the channels of one DVB-I list block (and its spare
        instances in the channels of other blocks). Returns how many."""
        n = len([c for c in self.channels if c.dvbi_id and c.dvbi_block == block])
        self.channels[:] = [c for c in self.channels
                            if not (c.dvbi_id and c.dvbi_block == block)]
        for c in self.channels:
            if c.dvbi_id:
                c.dvbi_instances = [d for d in c.dvbi_instances if d.get("block") != block]
        self.renumber()
        return n

    def by_key(self, key):
        for c in self.channels:
            if c.key == key:
                return c
        return None

    def merge(self, new, update_only=False, fta_only=False, update_names=True):
        """Add or update channels. Returns (added, updated)."""
        index = {c.key: c for c in self.channels}
        added = updated = 0
        for c in new:
            if fta_only and c.encrypted:
                continue
            old = index.get(c.key)
            if old:
                fav, name, num = old.favourite, old.name, old.number
                xid, xman, spi = old.xmltv_id, old.xmltv_manual, old.spi_id
                seen, stype, also = old.seen_video, old.service_type, old.also_in
                drm = old.drm_license
                # the programme number its network sent (lindvb.netinfo)
                # stays until the network says otherwise
                numbering = (old.lcn, old.visible, old.selectable) \
                    if not c.lcn and not c.dvbi_id else None
                old.__dict__.update(asdict(c))
                if numbering is not None:
                    old.lcn, old.visible, old.selectable = numbering
                old.drm_license = c.drm_license or drm     # one set by hand stays
                old.also_in = c.also_in or also       # the other IPTV lists it is in
                old.favourite, old.number = fav, num
                # what was seen while watching stays, unless the service
                # type changed (the channel went HD); so does a service type
                # the new source does not know
                same = c.service_type in (0, stype)
                old.seen_video = c.seen_video or (seen if same else "")
                old.service_type = c.service_type or stype
                if xman or not c.xmltv_id:       # keep the guide match
                    old.xmltv_id, old.xmltv_manual = xid, xman
                old.spi_id = old.spi_id or spi
                if not update_names:
                    old.name = name
                updated += 1
            elif not update_only:
                self.channels.append(c)
                index[c.key] = c
                added += 1
        self.renumber()
        return added, updated

    def roots(self):
        return sorted({c.root for c in self.channels if c.root})

    def categories(self, root=None):
        return sorted({c.category for c in self.channels
                       if c.category and (root is None or c.root == root)})


# --------------------------------------------------------------------------
# dvbv5 channel files
# --------------------------------------------------------------------------

DVBV5_DELSYS = {
    "DVBS": "dvb-s", "DVBS2": "dvb-s2", "DVBC/ANNEX_A": "dvb-c-a",
    "DVBC/ANNEX_B": "dvb-c-b", "DVBC/ANNEX_C": "dvb-c-c", "DVBT": "dvb-t",
    "DVBT2": "dvb-t2", "ATSC": "atsc", "ISDBT": "isdb-t", "ISDBS": "isdb-s",
    "DTMB": "dtmb", "TURBO": "turbo",
}
DVBV5_DELSYS_REV = {v: k for k, v in DVBV5_DELSYS.items()}

DVBV5_MOD = {
    "QPSK": "qpsk", "PSK/8": "8psk", "APSK/16": "16apsk", "APSK/32": "32apsk",
    "QAM/16": "qam-16", "QAM/32": "qam-32", "QAM/64": "qam-64",
    "QAM/128": "qam-128", "QAM/256": "qam-256", "QAM/AUTO": "auto",
    "VSB/8": "8vsb", "VSB/16": "16vsb", "DQPSK": "dqpsk", "AUTO": "auto",
}
DVBV5_MOD_REV = {v: k for k, v in DVBV5_MOD.items() if k != "AUTO"}


STARTUP_CHOICES = ("last", "first", "fixed", "none")


def startup_channel(settings, db, first=None):
    """The channel to tune when LinDVB starts, after the "startup_channel"
    setting: the last channel watched, *first* (the first channel of the list
    shown, given by the window), the chosen channel or none. None: tune
    nothing (a black screen), also when the chosen channel is no longer in
    the list."""
    mode = settings.get("startup_channel", "last")
    if mode == "none":
        return None
    if mode == "first":
        return first
    if mode == "fixed":
        key = settings.get("startup_channel_key")
        return db.by_key(key) if key else None
    key = settings.get("last_channel")
    return db.by_key(key) if key else None


def _ints(s):
    return [int(x) for x in s.split() if x.isdigit()]


def parse_dvbv5(text, root=""):
    """Parse a dvbv5 channel file (as written by dvbv5-scan -O DVBV5)."""
    out = []
    for block in re.split(r"^\[", text, flags=re.M)[1:]:
        head, _, body = block.partition("]")
        kv = {}
        for line in body.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                kv[k.strip().upper()] = v.strip()
        delsys = DVBV5_DELSYS.get(kv.get("DELIVERY_SYSTEM", ""), "dvb-t")
        sat = delsys in SAT_SYSTEMS
        freq = int(kv.get("FREQUENCY", 0) or 0)
        if not sat:
            freq //= 1000                       # Hz -> kHz
        vpid = (_ints(kv.get("VIDEO_PID", "")) or [0])[0]
        apids = _ints(kv.get("AUDIO_PID", ""))
        others = _ints(" ".join(v for k, v in kv.items() if k.startswith("PID_")))
        c = Channel(
            name=head.strip(), delsys=delsys, root=root,
            category=kv.get("PROVIDER", ""),
            frequency=freq,
            polarity=kv.get("POLARIZATION", "")[:1].lower() if sat else "",
            symbol_rate=int(kv.get("SYMBOL_RATE", 0) or 0) // 1000,
            modulation=DVBV5_MOD.get(kv.get("MODULATION", "AUTO"), "auto"),
            fec=kv.get("INNER_FEC", "AUTO").lower(),
            bandwidth_hz=int(kv.get("BANDWIDTH_HZ", 0) or 0),
            stream_id=int(kv.get("STREAM_ID", -1) or -1),
            diseqc=int(kv.get("SAT_NUMBER", -1) or -1),
            sid=int(kv.get("SERVICE_ID", 0) or 0),
            tsid=int(kv.get("TRANSPORT_ID", 0) or 0),
            onid=int(kv.get("NETWORK_ID", 0) or 0),
            vchannel=kv.get("VCHANNEL", "").strip(),
            video_pid=vpid, pcr_pid=vpid, audio_pids=apids,
            subtitle_pids=others, radio=vpid == 0 and bool(apids),
        )
        out.append(c)
    return out


def write_dvbv5(channels):
    """Write a dvbv5 channel file (usable with dvbv5-zap and GStreamer dvbbasebin)."""
    buf = io.StringIO()
    for c in channels:
        if c.is_iptv:
            continue
        buf.write(f"[{c.name}]\n")
        buf.write(f"\tSERVICE_ID = {c.sid}\n")
        if c.tsid:
            buf.write(f"\tTRANSPORT_ID = {c.tsid}\n")
        if c.onid:
            buf.write(f"\tNETWORK_ID = {c.onid}\n")
        if c.vchannel:
            buf.write(f"\tVCHANNEL = {c.vchannel}\n")
        if c.video_pid:
            buf.write(f"\tVIDEO_PID = {c.video_pid}\n")
        if c.audio_pids:
            buf.write(f"\tAUDIO_PID = {' '.join(map(str, c.audio_pids))}\n")
        if c.teletext_pid:
            buf.write(f"\tPID_06 = {c.teletext_pid}\n")
        buf.write(f"\tDELIVERY_SYSTEM = {DVBV5_DELSYS_REV.get(c.delsys, 'DVBT')}\n")
        if c.is_sat:
            buf.write(f"\tFREQUENCY = {c.frequency}\n")
            buf.write(f"\tPOLARIZATION = {'HORIZONTAL' if c.polarity == 'h' else 'VERTICAL'}\n")
            if c.diseqc >= 0:
                buf.write(f"\tSAT_NUMBER = {c.diseqc}\n")
        else:
            buf.write(f"\tFREQUENCY = {c.frequency * 1000}\n")
        if c.symbol_rate:
            buf.write(f"\tSYMBOL_RATE = {c.symbol_rate * 1000}\n")
        if c.bandwidth_hz:
            buf.write(f"\tBANDWIDTH_HZ = {c.bandwidth_hz}\n")
        if c.modulation in DVBV5_MOD_REV:
            buf.write(f"\tMODULATION = {DVBV5_MOD_REV[c.modulation]}\n")
        if c.fec not in ("", "auto"):
            buf.write(f"\tINNER_FEC = {c.fec.upper()}\n")
        if c.stream_id >= 0:
            buf.write(f"\tSTREAM_ID = {c.stream_id}\n")
        buf.write("\n")
    return buf.getvalue()


# --------------------------------------------------------------------------
# VDR channels.conf
#   Name;Provider:Freq:Params:Source:Srate:VPID:APID:TPID:CA:SID:NID:TID:RID
# --------------------------------------------------------------------------

def parse_vdr(text, root=""):
    out = []
    for line in text.splitlines():
        if not line or line.startswith(":") or line.count(":") < 12:
            continue
        p = line.split(":")
        name, _, prov = p[0].partition(";")
        name = name.split(",")[0]
        params, source = p[2].upper(), p[3]
        freq = int(p[1] or 0)
        m = dict(re.findall(r"([A-Z])(\d+)", params))
        if source.startswith("S"):
            delsys = "dvb-s2" if m.get("S") == "1" else "dvb-s"
            freq *= 1000                                     # MHz -> kHz
            pol = next((ch.lower() for ch in params if ch in "HVLR"), "h")
        else:
            delsys = {"C": "dvb-c-a", "T": "dvb-t2" if m.get("S") == "1" else "dvb-t",
                      "A": "atsc"}.get(source[:1], "dvb-t")
            pol = ""
            if freq < 1000000:            # VDR uses MHz, kHz or Hz depending on age
                freq *= 1000
            elif freq > 100000000:
                freq //= 1000
        vpid = int(re.split(r"[+=]", p[5])[0] or 0)
        apids = [int(re.split(r"=|@", a)[0]) for a in re.split(r"[,;]", p[6]) if a and a[0].isdigit()]
        mod = {"2": "qpsk", "5": "8psk", "6": "16apsk", "16": "qam-16", "64": "qam-64",
               "128": "qam-128", "256": "qam-256", "999": "auto"}.get(m.get("M", ""), "auto")
        out.append(Channel(
            name=name, delsys=delsys, root=root or source, category=prov,
            frequency=freq, polarity=pol, symbol_rate=int(p[4] or 0), modulation=mod,
            bandwidth_hz=int(m.get("B", 0)) * 1000000 if "B" in m else 0,
            sid=int(p[9] or 0), onid=int(p[10] or 0), tsid=int(p[11] or 0),
            video_pid=vpid, pcr_pid=vpid, audio_pids=apids,
            teletext_pid=int(p[7].split(";")[0] or 0),
            encrypted=p[8] not in ("0", ""), radio=vpid in (0, 1),
        ))
    return out


# --------------------------------------------------------------------------
# Enigma2 lamedb (version 4)
# --------------------------------------------------------------------------

def parse_lamedb(text, root="Enigma2"):
    lines = text.splitlines()
    tps, out = {}, []
    try:
        i = lines.index("transponders") + 1
        while lines[i] != "end":
            key = lines[i].strip()
            data = lines[i + 1].strip()
            tps[key] = data
            i += 3
        i = lines.index("services") + 1
        while lines[i] != "end":
            ref, name, prov = lines[i].split(":"), lines[i + 1], lines[i + 2]
            i += 3
            sid, ns, tsid, onid, stype = (int(x, 16) for x in ref[:5])
            tp = tps.get(f"{ns:08x}:{tsid:04x}:{onid:04x}", "")
            c = Channel(name=name, root=root, sid=sid, tsid=tsid, onid=onid,
                        category=dict(x.split(":", 1) for x in prov.split(",") if ":" in x).get("p", ""),
                        radio=stype == 2, service_type=stype)
            vals = tp[2:].split(":")
            if tp.startswith("s") and len(vals) >= 6:
                c.frequency, c.symbol_rate = int(vals[0]), int(vals[1]) // 1000
                c.polarity = "h" if vals[2] in ("0", "2") else "v"
                s2 = len(vals) > 6 and vals[6] == "1"
                c.delsys = "dvb-s2" if s2 else "dvb-s"
                c.modulation = "8psk" if s2 and len(vals) > 7 and vals[7] == "2" else "qpsk"
            elif tp.startswith("c") and len(vals) >= 3:
                c.delsys, c.frequency, c.symbol_rate = "dvb-c-a", int(vals[0]), int(vals[1]) // 1000
                c.modulation = {"1": "qam-16", "2": "qam-32", "3": "qam-64",
                                "4": "qam-128", "5": "qam-256"}.get(vals[3] if len(vals) > 3 else "", "auto")
            elif tp.startswith("t") and vals:
                c.delsys, c.frequency = "dvb-t", int(vals[0]) // 1000
            for item in prov.split(","):
                if item.startswith("c:"):
                    kind, pid = int(item[2:4], 16), int(item[4:], 16)
                    if kind == 0:
                        c.video_pid = pid
                    elif kind in (1, 4):
                        c.audio_pids.append(pid)
                    elif kind == 2:
                        c.teletext_pid = pid
                    elif kind == 3:
                        c.pcr_pid = pid
                elif item.startswith("C:"):
                    c.encrypted = True
            out.append(c)
    except (ValueError, IndexError):
        pass
    return out


# --------------------------------------------------------------------------
# M3U
# --------------------------------------------------------------------------

M3U_EXTENSIONS = (".m3u", ".m3u8", ".m3uplus", ".m3u8plus", ".m3u_plus", ".m3u8_plus")
_M3U_ATTR = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')


def _extinf(line):
    """The attributes and the title of an ``#EXTINF`` line. The title is
    what follows the first comma after the attributes, so attribute values
    and titles may contain commas (m3u_plus lists)."""
    body = line.split(":", 1)[1] if ":" in line else ""
    attrs = {k.lower(): v for k, v in _M3U_ATTR.findall(body)}
    last = None
    for last in _M3U_ATTR.finditer(body):
        pass
    tail = body[last.end():] if last else body
    title = tail.split(",", 1)[1].strip() if "," in tail else ""
    return attrs, title


class WebPageError(ValueError):
    """The list is a web page (HTML), not a channel list."""


class SavedLiveManifestError(ValueError):
    """A live MPEG-DASH manifest saved to a file, which cannot play from there."""


def is_web_page(text):
    """True when *text* is HTML: a web page that shows a list (GitHub's page
    of a file, say) and not the list itself."""
    head = text.lstrip()[:512].lower()
    return head.startswith(("<!doctype html", "<html")) or (
        head.startswith("<") and "<html" in head and "#extm3u" not in head)


def raw_url(url):
    """The address of the file itself for the address of the page that
    shows it on GitHub, GitLab or Codeberg ("…/blob/main/de.m3u"); any
    other address as it is."""
    parts = urllib.parse.urlsplit(url.strip())
    host, path = parts.netloc.lower(), parts.path
    seg = path.split("/")
    if host in ("github.com", "www.github.com") and len(seg) > 5 and seg[3] == "blob":
        # /owner/repo/blob/ref/path
        return urllib.parse.urlunsplit(("https", "raw.githubusercontent.com",
                                        "/".join(seg[:3] + seg[4:]), "", ""))
    if host in ("gitlab.com", "www.gitlab.com") and "/-/blob/" in path:
        return urllib.parse.urlunsplit(("https", "gitlab.com", path.replace("/-/blob/", "/-/raw/", 1),
                                        "", ""))
    if host == "codeberg.org" and len(seg) > 5 and seg[3] == "src":
        # /owner/repo/src/branch|tag|commit/ref/path
        return urllib.parse.urlunsplit(("https", "codeberg.org",
                                        "/".join(seg[:3] + ["raw"] + seg[4:]), "", ""))
    return url


def is_m3u(text, name=""):
    """True when *text* (called *name*) is an M3U / m3u_plus channel list."""
    if name.lower().endswith(M3U_EXTENSIONS):
        return True
    head = text.lstrip()
    return head.startswith("#EXTM3U") or head.startswith("#EXTINF")


def kodi_drm_license(props):
    """The Widevine licence spec (lindvb.widevine) from Kodi's
    ``#KODIPROP:inputstream.adaptive.*`` lines of an M3U entry, or ''."""
    key_system = props.get("inputstream.adaptive.license_type", "").strip().lower()
    legacy = props.get("inputstream.adaptive.drm_legacy", "").strip()
    if legacy:
        system, _sep, rest = legacy.partition("|")
        if "widevine" in system.lower() and rest:
            return rest
    drm = props.get("inputstream.adaptive.drm", "").strip()
    if drm.startswith("{"):
        try:
            entry = json.loads(drm).get("com.widevine.alpha") or {}
            lic = entry.get("license") or {}
            url = lic.get("server_url", "")
            if url:
                return "|".join((url, lic.get("req_headers", ""), "", "")).rstrip("|")
        except (ValueError, AttributeError):
            pass
    key = props.get("inputstream.adaptive.license_key", "").strip()
    if key and (not key_system or "widevine" in key_system) and \
            key.lower().startswith(("http://", "https://")):
        return key
    return ""


class ChannelList(list):
    """The channels of a playlist, with the guides its header names
    (``#EXTM3U url-tvg="…"``) in ``guides``."""
    guides = ()


def m3u_guides(line):
    """The guide addresses of an ``#EXTM3U`` header (url-tvg, x-tvg-url;
    several separated by commas)."""
    attrs = {k.lower(): v for k, v in _M3U_ATTR.findall(line[7:])}
    out = []
    for key in ("url-tvg", "x-tvg-url", "tvg-url"):
        for url in (attrs.get(key) or "").split(","):
            url = url.strip()
            if url and url not in out:
                out.append(url)
    return out


def parse_m3u(text, root="IPTV"):
    from .catchup import kind_from_attrs
    out, info, group, props = ChannelList(), {}, "", {}
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if line.upper().startswith("#EXTM3U"):
            out.guides = out.guides or m3u_guides(line)
            continue
        if line.upper().startswith("#KODIPROP:"):
            k, _sep, v = line[10:].partition("=")
            props[k.strip().lower()] = v.strip()
            continue
        if line.upper().startswith("#EXTINF"):
            attrs, title = _extinf(line)
            info = {"name": title or attrs.get("tvg-name", "").strip(),
                    "category": attrs.get("group-title", "").strip(),
                    "radio": attrs.get("radio", "").lower() == "true",
                    "tvg_id": attrs.get("tvg-id", "").strip(),
                    "tvg_name": attrs.get("tvg-name", "").strip(),
                    "logo_url": attrs.get("tvg-logo", "").strip(),
                    "catchup": kind_from_attrs(attrs)}
            group = ""
        elif line.upper().startswith("#EXTGRP:"):
            group = line.split(":", 1)[1].strip()
        elif line and not line.startswith("#"):
            # Kodi style "url|User-Agent=…": the player gets the plain address
            url = line.split("|", 1)[0].strip() if "://" in line else line
            out.append(Channel(name=info.get("name") or url, delsys="iptv", url=url,
                               root=root, category=info.get("category") or group,
                               radio=info.get("radio", False),
                               tvg_id=info.get("tvg_id", ""), tvg_name=info.get("tvg_name", ""),
                               logo_url=info.get("logo_url", "")))
            kind, days, source = info.get("catchup") or ("", 0, "")
            out[-1].catchup, out[-1].catchup_days, out[-1].catchup_source = kind, days, source
            out[-1].drm_license = kodi_drm_license(props)
            info, group, props = {}, "", {}
    return out


def write_m3u(channels):
    lines = ["#EXTM3U"]
    for c in channels:
        if c.is_iptv and c.url:
            tvg = c.xmltv_id or c.tvg_id
            attrs = f'tvg-id="{tvg}" ' if tvg else ""
            if c.tvg_name:
                attrs += f'tvg-name="{c.tvg_name}" '
            if c.logo_url:
                attrs += f'tvg-logo="{c.logo_url}" '
            if c.radio:
                attrs += 'radio="true" '
            if c.catchup:
                attrs += f'catchup="{c.catchup}" catchup-days="{c.catchup_days}" '
                if c.catchup_source:
                    attrs += f'catchup-source="{c.catchup_source}" '
            lines.append(f'#EXTINF:-1 {attrs}group-title="{c.category}",{c.name}')
            if c.drm_license:
                lines.append("#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha")
                lines.append(f"#KODIPROP:inputstream.adaptive.license_key={c.drm_license}")
            lines.append(c.url)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------

CSV_FIELDS = ["name", "delsys", "root", "category", "frequency", "polarity",
              "symbol_rate", "modulation", "sid", "video_pid", "audio_pids",
              "encrypted", "radio", "url"]


def parse_csv(text, root=""):
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        d = {k: v for k, v in row.items() if k in CSV_FIELDS}
        for k in ("frequency", "symbol_rate", "sid", "video_pid"):
            d[k] = int(d.get(k) or 0)
        d["audio_pids"] = [int(x) for x in (d.get("audio_pids") or "").split() if x.isdigit()]
        for k in ("encrypted", "radio"):
            d[k] = (d.get(k) or "").lower() in ("1", "true", "yes")
        d.setdefault("root", root)
        out.append(Channel.from_dict(d))
    return out


def write_csv(channels):
    buf = io.StringIO()
    w = csv.DictWriter(buf, CSV_FIELDS)
    w.writeheader()
    for c in channels:
        d = {k: getattr(c, k) for k in CSV_FIELDS}
        d["audio_pids"] = " ".join(map(str, c.audio_pids))
        w.writerow(d)
    return buf.getvalue()


# --------------------------------------------------------------------------
# LinDVB's own channel file (JSON)
# --------------------------------------------------------------------------

LINDVB_FORMAT = "lindvb-channels"
LINDVB_VERSION = 1
# fields that only make sense on the computer that wrote the file
_LOCAL_FIELDS = ("logo",)


def write_lindvb_json(channels, fav_lists=()):
    """LinDVB's own channel file: every channel with all its fields and the
    favourites lists (``[{"name": ..., "keys": [...]}]``). Only the keys of
    the channels in the file are kept and lists left empty are dropped."""
    chans = []
    for c in channels:
        d = asdict(c)
        for k in _LOCAL_FIELDS:
            d.pop(k, None)
        chans.append(d)
    keys = {c.key for c in channels}
    lists = []
    for fav in fav_lists:
        kept = [k for k in fav.get("keys", []) if k in keys]
        if kept:
            lists.append({"name": fav["name"], "keys": kept})
    data = {"format": LINDVB_FORMAT, "version": LINDVB_VERSION,
            "channels": chans, "favourites": lists}
    return json.dumps(data, indent=1, ensure_ascii=False) + "\n"


def is_lindvb_json(text):
    head = text.lstrip()[:200]
    return head.startswith("{") and f'"{LINDVB_FORMAT}"' in head


def parse_lindvb_json(text):
    """(channels, favourites lists) of a LinDVB channel file."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"Not a LinDVB channel file: {e}") from e
    if not isinstance(data, dict) or data.get("format") != LINDVB_FORMAT:
        raise ValueError("Not a LinDVB channel file.")
    chans = [Channel.from_dict(d) for d in data.get("channels", [])
             if isinstance(d, dict) and d.get("name")]
    lists = [{"name": str(f["name"]), "keys": [str(k) for k in f.get("keys", [])]}
             for f in data.get("favourites", [])
             if isinstance(f, dict) and f.get("name")]
    return chans, lists


# --------------------------------------------------------------------------
# Export: the formats a channel list can be saved in
# --------------------------------------------------------------------------

# (key, file extension) in the order the export dialog offers them
EXPORT_FORMATS = (("json", ".json"), ("m3u", ".m3u"), ("dvbv5", ".conf"), ("csv", ".csv"))


def export_fits(c, fmt):
    """True when channel *c* can be written in format *fmt*: M3U takes the
    channels with a stream address (IPTV and DVB-I over the internet), dvbv5
    the tuner channels, CSV and LinDVB's own file take every channel."""
    if fmt == "m3u":
        return c.is_iptv and bool(c.url)
    if fmt == "dvbv5":
        return not c.is_iptv
    return True


def export_channels(channels, fmt, fav_lists=()):
    """The text of *channels* in format *fmt* and the number of channels in it."""
    chans = [c for c in channels if export_fits(c, fmt)]
    if fmt == "json":
        text = write_lindvb_json(chans, fav_lists)
    elif fmt == "m3u":
        text = write_m3u(chans)
    elif fmt == "csv":
        text = write_csv(chans)
    else:
        text = write_dvbv5(chans)
    return text, len(chans)


# --------------------------------------------------------------------------
# DVBViewer channel lists (*.ini) for migration
# --------------------------------------------------------------------------

CABLE_QAM = {1: "qam-16", 2: "qam-32", 3: "qam-64", 4: "qam-128", 5: "qam-256"}


def dvbviewer_sat_flags(value):
    """Decode the satellite modulation flags used in DVBViewer lists.

    The low two bits carry the modulation (1 QPSK, 2 8PSK, 3 16APSK); any
    higher bit (roll-off / pilot) only exists for DVB-S2.
    """
    mod = {1: "qpsk", 2: "8psk", 3: "16apsk"}.get(value & 3, "auto")
    s2 = mod in ("8psk", "16apsk") or bool(value & 0xFC)
    return ("dvb-s2" if s2 else "dvb-s"), mod


def parse_dvbviewer_ini(text):
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string(text)
    out, seen = [], {}
    for sec in cp.sections():
        if not sec.lower().startswith("channel"):
            continue
        g = cp[sec]

        def num(k, d=0):
            try:
                return int(g.get(k, d))
            except ValueError:
                return d

        tuner = num("TunerType", -1)
        vpid, apid = num("VPID"), num("APID")
        c = Channel(name=g.get("Name", sec), root=g.get("Root", ""),
                    category=g.get("Category", ""), sid=num("SID"),
                    tsid=num("StreamID"), onid=num("NetworkID"),
                    pmt_pid=num("PMTPID"), pcr_pid=num("PCRPID"),
                    video_pid=vpid, audio_pids=[apid] if apid else [],
                    teletext_pid=num("TelePID"),
                    encrypted=bool(num("Encrypted") & 1), radio=vpid == 0)
        if tuner == 1:                                   # satellite
            c.delsys, c.modulation = dvbviewer_sat_flags(num("SatModulation"))
            c.frequency = num("Frequency") * 1000
            c.polarity = g.get("Polarity", "h").lower()[:1]
            c.symbol_rate = num("Symbolrate")
            # DVBViewer: 1/2 = simple A/B (tone burst), 3..6 = DiSEqC 1.0
            # ports 1..4 (PosA/OptA, PosB/OptA, PosA/OptB, PosB/OptB)
            c.diseqc = {1: 0, 2: 1, 3: 0, 4: 1, 5: 2, 6: 3}.get(num("DiseqC"), -1)
            sub = num("SubStreamID", -1)
            c.stream_id = sub if 0 <= sub < 256 else -1
        elif tuner == 0:                                 # cable
            c.delsys, c.frequency = "dvb-c-a", num("Frequency")
            c.symbol_rate = num("Symbolrate")
            c.modulation = CABLE_QAM.get(num("Polarity"), "auto")
        elif tuner == 2:                                 # terrestrial
            c.delsys, c.frequency = "dvb-t2", num("Frequency")
            c.bandwidth_hz = (num("Symbolrate") or 8) * 1000000
        elif tuner == 3:                                 # ATSC
            c.delsys, c.frequency, c.modulation = "atsc", num("Frequency"), "8vsb"
        elif g.get("URL"):                               # internet stream
            c.delsys, c.url = "iptv", g.get("URL")
        else:
            continue
        # DVBViewer stores extra audio tracks as separate entries of one service.
        prev = seen.get((c.root, c.key))
        if prev and not c.is_iptv:
            prev.audio_pids += [p for p in c.audio_pids if p not in prev.audio_pids]
            continue
        seen[(c.root, c.key)] = c
        out.append(c)
    return out


def decode_text(raw: bytes):
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def import_file(path):
    """Detect the format of *path* and return a list of channels."""
    with open(path, "rb") as f:
        return import_data(f.read(), str(path), source=str(path))


def download_name(url):
    """The file name a downloaded list is imported under: it picks the format
    and names the channel group (".../countries/de.m3u" → "de.m3u")."""
    parts = urllib.parse.urlsplit(url)
    name = parts.path.rstrip("/").rsplit("/", 1)[-1]
    return name or parts.netloc or "IPTV"


def is_hls_playlist(text):
    """True for the playlist of one HLS stream (a master or media playlist),
    which is a single channel and not a channel list."""
    return "#EXT-X-STREAM-INF" in text or "#EXT-X-TARGETDURATION" in text or \
        "#EXT-X-MEDIA-SEQUENCE" in text


_MPD_ROOT = re.compile(r"<(?:[\w.-]+:)?MPD[\s>/]")
_MPD_INFO = re.compile(r"<(?:[\w.-]+:)?ProgramInformation\b[^>]*>(.*?)</(?:[\w.-]+:)?ProgramInformation>",
                       re.S)
_MPD_TITLE = re.compile(r"<(?:[\w.-]+:)?Title\b[^>]*>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</", re.S)
# file names of DASH manifests that say nothing about the channel
_MPD_GENERIC = {"", "manifest", "index", "dash", "stream", "live", "master", "playlist",
                "main", "out", "mpd", "default"}


def is_dash_manifest(text):
    """True for an MPEG-DASH manifest (.mpd): the XML of one stream, which
    is a single channel and not a channel list."""
    head = text.lstrip("\ufeff \t\r\n")[:4096]
    return head.startswith("<") and bool(_MPD_ROOT.search(head))


def dash_title(text):
    """The title an MPEG-DASH manifest gives its programme (ProgramInformation)."""
    info = _MPD_INFO.search(text[:65536])
    m = _MPD_TITLE.search(info.group(1)) if info else None
    return html.unescape(m.group(1)).strip() if m else ""


def _single_stream_url(source):
    """The address a single stream (HLS playlist, DASH manifest) plays from."""
    if not source:
        raise ValueError("This is the playlist of a single stream; add its address instead.")
    return source if "://" in source else "file://" + urllib.parse.quote(
        os.path.abspath(source))


def import_data(raw, name, source=""):
    """Detect the format of *raw* (the bytes of a file or a download called
    *name*) and return a list of channels. *source* is the web address or
    the file path it came from (needed for a single HLS stream)."""
    text = decode_text(raw)
    if is_web_page(text):
        raise WebPageError("This is a web page, not a channel list.")
    low = name.lower()
    stem = re.sub(r"^\d{4}_", "", name.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    if is_hls_playlist(text):
        url = _single_stream_url(source)
        return [Channel(name=stem or "Stream", delsys="iptv", url=url, root=stem or "IPTV")]
    if is_dash_manifest(text):
        # MPEG-DASH: one channel, played by GStreamer's DASH demuxer
        url = _single_stream_url(source)
        if url.startswith("file://"):
            # a live manifest on disk runs out of segments: its own address
            from .dashlive import saved_live
            live, address = saved_live(text)
            if live and not address:
                raise SavedLiveManifestError(
                    "This is a live MPEG-DASH stream saved to a file; add its web address instead.")
            url = address or url
        title = dash_title(text)
        if not title and stem.lower() not in _MPD_GENERIC:
            title = stem
        if not title:
            host = urllib.parse.urlsplit(url).hostname if "://" in source else ""
            title = host or stem or "DASH"
        return [Channel(name=title, delsys="iptv", url=url, root=title)]
    if is_lindvb_json(text):
        return parse_lindvb_json(text)[0]
    if is_m3u(text, low):
        return parse_m3u(text, root=stem)
    if low.endswith(".csv"):
        return parse_csv(text, root=stem)
    if re.search(r"^\[channel0\]", text, re.M | re.I) or re.search(r"^TunerType=", text, re.M):
        return parse_dvbviewer_ini(text)
    if text.startswith("eDVB services"):
        return parse_lamedb(text)
    if re.search(r"^\s*DELIVERY_SYSTEM\s*=", text, re.M):
        return parse_dvbv5(text, root=stem)
    return parse_vdr(text, root="")
