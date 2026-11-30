from lindvb.channels import Channel
from lindvb import chansort


def ch(name, **kw):
    return Channel(name=name, **kw)


def test_quality_and_values():
    a = ch("Das Erste HD", category="ARD", frequency=11494000, polarity="h")
    b = ch("arte", category="ARD", frequency=10743750, polarity="h")
    c = ch("ZDF UHD", category="ZDFvision", frequency=11954000, polarity="h")
    r = ch("Radio 1", radio=True, category="ARD")
    assert [chansort.quality(x) for x in (a, b, c, r)] == ["HD", "SD", "UHD", ""]
    assert chansort.values([a, b, c], "provider") == ["ARD", "ZDFvision"]
    assert chansort.values([a, b, c], "quality") == ["UHD", "HD", "SD"]
    assert chansort.values([a, b, c], "transponder") == ["10744 H", "11494 H", "11954 H"]
    assert chansort.sort_key(a, "number") is None


def test_quality_seen_before_service_type_before_name():
    named = ch("Das Erste HD")
    assert chansort.quality(named) == "HD"
    named.service_type = 0x01                    # MPEG-2 SD, whatever the name says
    assert chansort.quality(named) == "SD"
    sd_name = ch("arte", service_type=0x19)      # H.264 HD
    assert chansort.quality(sd_name) == "HD"
    assert chansort.quality(ch("ZDF", service_type=0x20)) == "UHD"
    # HEVC is HD or better: the name tells UHD apart
    assert [chansort.quality(ch(n, service_type=chansort.HEVC)) for n in ("RTL", "RTL UHD")] \
        == ["HD", "UHD"]
    assert chansort.quality(ch("Teleshopping", service_type=0x0C)) == "SD"   # data: the name
    sd_name.seen_video = "SD"                    # seen while watching: counts first
    assert chansort.quality(sd_name) == "SD"


def test_one_seg():
    # ISDB-T service ids with the service type bits 4-3 = 3 are 1seg services
    phone = ch("NHK 1seg", delsys="isdb-t", sid=0x0598)
    assert chansort.is_one_seg(phone) and chansort.quality(phone) == "1seg"
    assert not chansort.is_one_seg(ch("NHK", delsys="isdb-t", sid=0x0400))
    assert not chansort.is_one_seg(ch("X", delsys="dvb-t2", sid=0x0598))
    assert chansort.values([phone, ch("NHK HD", delsys="isdb-t", sid=0x0400)], "quality") \
        == ["HD", "1seg"]


def test_learn_video():
    c = ch("Das Erste HD")
    assert not chansort.learn_video(c, 1920, 1080)      # HD, as the name said
    assert c.seen_video == "HD"
    assert chansort.learn_video(c, 720, 576)            # now SD
    assert chansort.quality(c) == "SD"
    assert not chansort.learn_video(c, 0, 0)            # no picture yet
    assert not chansort.learn_video(c, 720, 576) and c.seen_video == "SD"
    r = ch("Radio 1", radio=True)
    assert not chansort.learn_video(r, 1920, 1080) and r.seen_video == ""


def test_sort_orders():
    xs = [ch("b", category="Y"), ch("A", category="X"), ch("c", category="")]
    by = lambda s: [c.name for c in sorted(xs, key=lambda c: chansort.sort_key(c, s))]  # noqa: E731
    assert by("az") == ["A", "b", "c"]
    assert by("provider") == ["A", "b", "c"]      # without a provider last
    iptv = ch("Web", delsys="iptv", url="http://x")
    assert chansort.transponder(iptv) == ""


def test_sources():
    s1 = ch("Das Erste", delsys="dvb-s2", diseqc=0, root="Astra 19.2°E")
    s2 = ch("Rai 1", delsys="dvb-s2", diseqc=1, root="Hotbird 13.0°E")
    cab = ch("ZDF", delsys="dvb-c-a", root="Vodafone")
    web = ch("Web", delsys="iptv", url="http://x", root="List 1")
    assert chansort.sources([s1, cab]) == [("src:sat", "Satellite"), ("src:cable", "Cable")]
    assert chansort.sources([s1, s2]) == [("src:sat:0", "Satellite · DiSEqC port 1"),
                                         ("src:sat:1", "Satellite · DiSEqC port 2")]
    keys = [k for k, _l in chansort.sources([s1, s2, cab, web])]
    assert keys == ["src:sat", "src:sat:0", "src:sat:1", "src:cable", "src:iptv"]
    assert chansort.sources([s1]) == [] and chansort.sources([web]) == []
    assert chansort.in_source(s2, "src:sat") and chansort.in_source(s2, "src:sat:1")
    assert not chansort.in_source(s1, "src:sat:1") and not chansort.in_source(cab, "src:sat")
    assert chansort.in_source(web, "src:iptv")
    assert chansort.source_kind(ch("T", delsys="dvb-t2")) == "terr"


def test_source_icon_per_reception():
    icon = chansort.source_icon
    for delsys in ("dvb-t", "dvb-t2", "isdb-t", "atsc", "dtmb"):
        assert icon(ch("T", delsys=delsys)) == "lindvb-source-terrestrial-symbolic"
    for delsys in ("dvb-s", "dvb-s2", "turbo", "isdb-s"):
        assert icon(ch("S", delsys=delsys)) == "lindvb-source-satellite-symbolic"
    for delsys in ("dvb-c", "dvb-c-a", "dvb-c-b", "dvb-c2"):
        assert icon(ch("C", delsys=delsys)) == "lindvb-source-cable-symbolic"
    assert icon(ch("I", delsys="iptv", url="https://example.org/a.m3u8")) == \
        "lindvb-source-iptv-symbolic"
    assert icon(ch("R", delsys="iptv", radio=True, url="http://example.org/radio.mp3")) == \
        "lindvb-source-iptv-symbolic"
    assert icon(ch("H", delsys="iptv", tvh_server="tvh1", url="http://tvh:9981/stream/1")) == \
        "lindvb-source-tvheadend-symbolic"
    # Xtream: the archive is asked for with its API, or a /live/ stream address
    assert icon(ch("X", delsys="iptv", url="http://p.example:8080/live/u/pw/123.ts")) == \
        "lindvb-source-xtream-symbolic"
    assert icon(ch("X", delsys="iptv", catchup="xc", url="http://p.example:8080/u/pw/123")) == \
        "lindvb-source-xtream-symbolic"
    # any other path of three parts is not taken for Xtream
    assert icon(ch("I", delsys="iptv", url="http://cdn.example/hls/ch/123")) == \
        "lindvb-source-iptv-symbolic"


def test_source_icons_are_shipped():
    from pathlib import Path
    import lindvb
    folder = Path(lindvb.__file__).parent / "icons/hicolor/scalable/actions"
    names = [*chansort.SOURCE_ICONS.values(), chansort.TVHEADEND_ICON, chansort.XTREAM_ICON,
             chansort.SATIP_ICON]
    for name in names:
        svg = (folder / f"{name}.svg").read_text()
        # symbolic: one colour, fills only (GTK recolours fills, not strokes)
        assert 'fill="#222222"' in svg and "stroke" not in svg
