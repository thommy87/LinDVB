"""Widevine: licence specs, Kodi properties in M3U lists, CDM lookup."""
import base64
import json

from lindvb import channels as channels_mod
from lindvb import widevine


def test_parse_license_key_url_only():
    url, headers, post, resp = widevine.parse_license_key("https://lic.example/wv")
    assert url == "https://lic.example/wv"
    assert headers == {} and post == "R{SSM}" and resp == ""


def test_parse_license_key_full():
    spec = "https://lic.example/wv?x=1|Content-Type=application%2Fjson&X-Token=a%20b|" \
           '{"challenge":"b{SSM}"}|JBlicense'
    url, headers, post, resp = widevine.parse_license_key(spec)
    assert url == "https://lic.example/wv?x=1"
    assert headers == {"Content-Type": "application/json", "X-Token": "a b"}
    assert post == '{"challenge":"b{SSM}"}'
    assert resp == "JBlicense"


def test_body_kinds():
    ch = b"\x08\x04+/="
    assert widevine._body("R{SSM}", ch) == ch
    assert widevine._body("", ch) == ch
    assert widevine._body("b{SSM}", ch) == base64.b64encode(ch)
    assert widevine._body("B{SSM}", ch) == b"CAQrLz0%3D"
    assert widevine._body('{"c":"b{SSM}"}', ch) == b'{"c":"' + base64.b64encode(ch) + b'"}'


def test_answer_kinds():
    lic = b"\x01\x02licence"
    b64 = base64.b64encode(lic)
    assert widevine._answer("", lic) == lic
    assert widevine._answer("B", b64 + b"\n") == lic
    data = json.dumps({"license": b64.decode(), "x": [{"y": b64.decode()}]}).encode()
    assert widevine._answer("JBlicense", data) == lic
    assert widevine._answer("JBx.0.y", data) == lic


def test_laurl_from_manifest():
    mpd = """<MPD><Period><AdaptationSet>
      <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>
      <ContentProtection schemeIdUri="urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95">
        <mspr:la_url>https://playready.example/</mspr:la_url></ContentProtection>
      <ContentProtection schemeIdUri="urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-27DCD51D21ED">
        <dashif:Laurl>https://wv.example/lic?a=1&amp;b=2</dashif:Laurl>
      </ContentProtection></AdaptationSet></Period></MPD>"""
    assert widevine.laurl_from_manifest(mpd) == "https://wv.example/lic?a=1&b=2"
    assert widevine.laurl_from_manifest("<MPD/>") == ""


def test_kodi_drm_license_variants():
    k = channels_mod.kodi_drm_license
    assert k({}) == ""
    assert k({"inputstream.adaptive.license_type": "com.widevine.alpha",
              "inputstream.adaptive.license_key": "https://lic/|A=1||"}) == "https://lic/|A=1||"
    # another DRM system's licence is not Widevine's
    assert k({"inputstream.adaptive.license_type": "com.microsoft.playready",
              "inputstream.adaptive.license_key": "https://pr/"}) == ""
    assert k({"inputstream.adaptive.drm_legacy": "com.widevine.alpha|https://lic/|X=1"}) == \
        "https://lic/|X=1"
    drm = json.dumps({"com.widevine.alpha": {"license": {
        "server_url": "https://lic/", "req_headers": "X=1"}}})
    assert k({"inputstream.adaptive.drm": drm}) == "https://lic/|X=1"


def test_m3u_roundtrip_keeps_licence():
    text = """#EXTM3U
#EXTINF:-1 tvg-id="one",One
#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha
#KODIPROP:inputstream.adaptive.license_key=https://lic.example/wv|X-Token=1
https://cdn.example/one.mpd
#EXTINF:-1,Two
https://cdn.example/two.m3u8
"""
    chans = channels_mod.parse_m3u(text)
    assert [c.drm_license for c in chans] == ["https://lic.example/wv|X-Token=1", ""]
    again = channels_mod.parse_m3u(channels_mod.write_m3u(chans))
    assert [c.drm_license for c in again] == ["https://lic.example/wv|X-Token=1", ""]


def test_spec_for_uses_lookup():
    widevine.set_lookup(lambda url: "https://lic/" if url == "https://a/x.mpd" else "")
    try:
        assert widevine.spec_for("https://a/x.mpd") == "https://lic/"
        assert widevine.spec_for("https://b/y.mpd") == ""
    finally:
        widevine.set_lookup(None)


def test_describe_texts():
    assert "Chrome or Firefox" in widevine.describe(
        "Widevine: cannot load the Widevine CDM (LINDVB_WIDEVINE_CDM not set)")
    assert "refused" in widevine.describe("Widevine: the licence server refused the licence")
    assert widevine.describe("something else") == "something else"


def test_find_cdm_from_env(tmp_path, monkeypatch):
    # not an ELF file of this machine: not taken
    fake = tmp_path / widevine.CDM_FILE
    fake.write_bytes(b"not an elf")
    monkeypatch.setenv("LINDVB_WIDEVINE_CDM_PATH", str(fake))
    assert (str(fake), "LINDVB_WIDEVINE_CDM_PATH") in [(str(p), w) for p, w in widevine.candidates()]
    found = widevine.find_cdm()
    assert found is None or str(found[0]) != str(fake)
