# SPDX-License-Identifier: GPL-2.0-or-later
"""Widevine: internet channels protected with Google's DRM (MPEG-DASH with CENC).

LinDVB decrypts them with its GStreamer element ``lindvbwidevinedec``
(native/widevine) and Google's Widevine Content Decryption Module (CDM),
the ``libwidevinecdm.so`` that Chrome and Firefox use. LinDVB does not
ship the CDM, it may not: it uses the one of an installed Chrome, Chromium
or Firefox, or, if the user agrees, downloads it from Google once (the same
download Chrome's and Firefox's component updater makes) into
``$XDG_DATA_HOME/lindvb/widevine``.

The licence of a channel comes from its licence server. Where that is and
what it wants (headers, a token, a wrapped request) is the channel's
business; LinDVB takes it in Kodi's form (``inputstream.adaptive.license_key``
in an M3U playlist, see ``parse_license_key``) and keeps it in
``Channel.drm_license``. A DASH manifest that names its licence server
(``dashif:Laurl``, ``ms:laurl``) needs none.

On Linux the CDM is Widevine L3 (software). Many services give it only SD
or 720p keys, and some refuse it altogether.
"""

import base64
import glob
import hashlib
import io
import json
import os
import platform
import re
import shutil
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from .config import DATA_DIR
from .i18n import _

SYSTEM_ID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
KEY_SYSTEM = "com.widevine.alpha"
ELEMENT = "lindvbwidevinedec"
PLUGIN_FILE = "libgstlindvbwidevine.so"
CDM_FILE = "libwidevinecdm.so"
OWN_DIR = DATA_DIR / "widevine"
STORAGE_DIR = OWN_DIR / "storage"

# Chrome's component updater: the Widevine CDM component
UPDATE_URL = "https://update.googleapis.com/service/update2/json"
COMPONENT_ID = "oimompecagnajdejgnnjijobebaeigek"
# the Chrome version the request claims (the server wants one)
CHROME_VERSION = "131.0.6778.85"
DOWNLOAD_TIMEOUT = 120
LICENSE_TIMEOUT = 20
MAX_CDM_SIZE = 64 * 1024 * 1024

# machine -> (updater arch, platform folder in the component)
_ARCHES = {"x86_64": ("x64", "linux_x64"), "amd64": ("x64", "linux_x64"),
           "aarch64": ("arm64", "linux_arm64"), "arm64": ("arm64", "linux_arm64")}


class WidevineError(Exception):
    pass


def arch():
    """('x64', 'linux_x64') for this machine, or None where Google has no CDM."""
    return _ARCHES.get(platform.machine().lower())


# -- the CDM -------------------------------------------------------------------

def _home(*parts):
    return os.path.join(os.path.expanduser("~"), *parts)


def _versioned(pattern):
    """The paths matching *pattern*, the newest version (by path) first."""
    def key(p):
        return [int(x) if x.isdigit() else 0 for x in re.findall(r"\d+", p)]
    return sorted(glob.glob(pattern), key=key, reverse=True)


def candidates():
    """Where a Widevine CDM may be, as (path, where) pairs, in order of
    preference: LinDVB's own download, then Chrome, Chromium, Firefox."""
    a = arch()
    plat = a[1] if a else "linux_x64"
    out = []
    env = os.environ.get("LINDVB_WIDEVINE_CDM_PATH")
    if env:
        out.append((env, "LINDVB_WIDEVINE_CDM_PATH"))
    for p in _versioned(str(OWN_DIR / "*" / CDM_FILE)):
        out.append((p, _("downloaded from Google")))
    chrome_like = (
        ("/opt/google/chrome", "Google Chrome"),
        ("/opt/google/chrome-beta", "Google Chrome"),
        ("/opt/google/chrome-unstable", "Google Chrome"),
        ("/usr/lib/chromium", "Chromium"),
        ("/usr/lib/chromium-browser", "Chromium"),
        ("/usr/lib64/chromium-browser", "Chromium"),
        ("/opt/brave.com/brave", "Brave"),
        ("/opt/microsoft/msedge", "Microsoft Edge"),
        ("/opt/vivaldi", "Vivaldi"),
    )
    for base, name in chrome_like:
        out.append((os.path.join(base, "WidevineCdm", "_platform_specific", plat, CDM_FILE), name))
    # the copies Chrome's component updater keeps in the user's profile
    for prof, name in ((".config/google-chrome", "Google Chrome"),
                       (".config/chromium", "Chromium"),
                       (".config/BraveSoftware/Brave-Browser", "Brave")):
        for p in _versioned(_home(prof, "WidevineCdm", "*", "_platform_specific", plat, CDM_FILE)):
            out.append((p, name))
    # Firefox keeps it per profile (gmp-widevinecdm/<version>)
    for root in (".mozilla/firefox", "snap/firefox/common/.mozilla/firefox",
                 ".var/app/org.mozilla.firefox/.mozilla/firefox",
                 ".librewolf", ".var/app/io.gitlab.librewolf-community/.librewolf"):
        for p in _versioned(_home(root, "*", "gmp-widevinecdm", "*", CDM_FILE)):
            out.append((p, "Firefox"))
    # distribution packages (Asahi's widevine-installer, the AUR)
    for p in ("/usr/lib/chromium/WidevineCdm/_platform_specific/%s/%s" % (plat, CDM_FILE),
              "/var/lib/widevine/" + CDM_FILE, "/usr/lib/widevine/" + CDM_FILE):
        out.append((p, _("system package")))
    return out


def _elf_machine(path):
    """The ELF machine of *path* (62 x86-64, 183 aarch64), or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    return int.from_bytes(head[18:20], "little")


def _fits(path):
    want = {"x64": 62, "arm64": 183}.get((arch() or ("",))[0])
    return want is not None and _elf_machine(path) == want


def find_cdm():
    """(path, where, version) of the first usable Widevine CDM, or None."""
    seen = set()
    for path, where in candidates():
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        if _fits(real):
            return path, where, cdm_version(path)
    return None


def cdm_version(path):
    """The version from the manifest.json beside the CDM (Chrome, LinDVB's
    download) or its folder name (Firefox), else ''."""
    d = os.path.dirname(path)
    for m in (os.path.join(d, "manifest.json"),
              os.path.join(d, "..", "..", "manifest.json")):
        try:
            with open(m, encoding="utf-8") as f:
                return str(json.load(f).get("version", ""))
        except (OSError, ValueError):
            continue
    base = os.path.basename(d)
    return base if re.fullmatch(r"[\d.]+", base) else ""


def own_cdm():
    """The path of LinDVB's own download, or None."""
    found = _versioned(str(OWN_DIR / "*" / CDM_FILE))
    return found[0] if found else None


def remove_own():
    """Deletes LinDVB's own download (and the CDM's stored state)."""
    if OWN_DIR.exists():
        shutil.rmtree(OWN_DIR, ignore_errors=True)


def _post_json(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    # the answer starts with an XSSI guard: )]}'
    return json.loads(text[text.find("{"):])


def component_info(timeout=30):
    """Asks Chrome's component updater for the current Widevine CDM:
    {"version", "urls", "sha256", "size", "name"}."""
    a = arch()
    if a is None:
        raise WidevineError(_("Google offers no Widevine module for this processor ({m}).")
                            .format(m=platform.machine()))
    machine = "x86_64" if a[0] == "x64" else "aarch64"
    body = {"request": {
        "@os": "linux", "@updater": "chrome", "acceptformat": "crx3",
        "app": [{"appid": COMPONENT_ID, "version": "0.0.0.0", "updatecheck": {}}],
        "arch": a[0], "nacl_arch": "x86-64" if a[0] == "x64" else "arm64",
        "os": {"arch": machine, "platform": "Linux", "version": platform.release()},
        "prodversion": CHROME_VERSION, "protocol": "3.1",
        "requestid": "{00000000-0000-0000-0000-000000000000}",
        "updaterversion": CHROME_VERSION}}
    data = _post_json(UPDATE_URL, body, timeout)
    try:
        app = data["response"]["app"][0]
        check = app["updatecheck"]
        pkg = check["manifest"]["packages"]["package"][0]
        urls = [u["codebase"] + pkg["name"] for u in check["urls"]["url"]
                if u.get("codebase", "").startswith("https://")]
        return {"version": check["manifest"]["version"], "urls": urls,
                "sha256": pkg["hash_sha256"].lower(), "size": int(pkg.get("size", 0)),
                "name": pkg["name"]}
    except (KeyError, IndexError, TypeError, ValueError):
        raise WidevineError(_("Google's update server sent no Widevine module ({s}).")
                            .format(s=(data.get("response", {}).get("app") or [{}])[0]
                                    .get("status", "?")))


def download(progress=None, timeout=DOWNLOAD_TIMEOUT, root=None):
    """Downloads the Widevine CDM from Google into OWN_DIR/<version>/ (or
    *root*/<version>/) and returns the path of the library. The download is checked against the
    SHA-256 the update server gives. *progress(done, total)* is called from
    this thread. Raises WidevineError or OSError."""
    info = component_info()
    a = arch()
    blob, last = None, None
    for url in info["urls"]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LinDVB"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                buf = io.BytesIO()
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    buf.write(chunk)
                    if buf.tell() > MAX_CDM_SIZE:
                        raise WidevineError(_("The download is too large."))
                    if progress is not None:
                        progress(buf.tell(), info["size"])
                blob = buf.getvalue()
            break
        except OSError as e:
            last = e
    if blob is None:
        raise last or WidevineError(_("No download address worked."))
    if hashlib.sha256(blob).hexdigest() != info["sha256"]:
        raise WidevineError(_("The downloaded file is damaged (checksum mismatch)."))
    # a CRX3 file is a zip archive behind a signed header
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
        lib = f"_platform_specific/{a[1]}/{CDM_FILE}"
        names = set(zf.namelist())
        if lib not in names:
            raise WidevineError(_("The download has no Widevine module for this processor."))
        base = OWN_DIR if root is None else Path(root)
        dest = base / re.sub(r"[^0-9.]", "", info["version"])
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / CDM_FILE).write_bytes(zf.read(lib))
        for extra in ("manifest.json", "LICENSE"):
            if extra in names:
                (tmp / extra).write_bytes(zf.read(extra))
    except zipfile.BadZipFile:
        raise WidevineError(_("The download is not a Widevine component."))
    os.chmod(tmp / CDM_FILE, 0o700)   # only the user loads it
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    # older downloads go
    for old in base.iterdir():
        if old.is_dir() and old != dest and old.name != STORAGE_DIR.name:
            shutil.rmtree(old, ignore_errors=True)
    return str(dest / CDM_FILE)


# -- the GStreamer element ----------------------------------------------------

_plugin_lock = threading.Lock()
_plugin_tried = False
plugin_problems = []    # why the decryptor could not be loaded, for the self-check


def _plugin_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    out = []
    env = os.environ.get("LINDVB_WIDEVINE_PLUGIN")
    if env:
        out.append(env)
    out.append(os.path.join(here, "native", PLUGIN_FILE))
    return out


def element_available():
    """True when the decryptor element is known to GStreamer; loads it from
    LinDVB's package folder when the GStreamer plugin path does not have it."""
    global _plugin_tried
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    if not Gst.is_initialized():
        Gst.init(None)
    if Gst.ElementFactory.find(ELEMENT) is not None:
        return True
    with _plugin_lock:
        if not _plugin_tried:
            _plugin_tried = True
            for path in _plugin_paths():
                if not os.path.isfile(path):
                    plugin_problems.append(f"{path}: not there")
                    continue
                try:
                    plugin = Gst.Plugin.load_file(path)
                except Exception as e:  # noqa: BLE001 - GLib.Error, a broken file
                    plugin_problems.append(f"{path}: {getattr(e, 'message', e)}")
                    continue
                Gst.Registry.get().add_plugin(plugin)
                break
    return Gst.ElementFactory.find(ELEMENT) is not None


def prepare():
    """Points the decryptor at the CDM to use, before a pipeline is built.
    The decryptor loads the CDM with the first protected stream and keeps it
    for the life of the process. Returns the path of the CDM or None."""
    try:
        element_available()
    except (ImportError, ValueError):
        return None
    path = os.environ.get("LINDVB_WIDEVINE_CDM")
    if path:
        return path
    found = find_cdm()
    if found is None:
        return None
    os.environ["LINDVB_WIDEVINE_CDM"] = found[0]
    try:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        os.environ["LINDVB_WIDEVINE_STORAGE"] = str(STORAGE_DIR)
    except OSError:
        pass                        # the CDM then keeps nothing between runs
    return found[0]


def status():
    """What the settings show: {"element": bool, "cdm": (path, where, version) or None,
    "own": bool, "arch": bool}."""
    found = find_cdm()
    return {"element": element_available(), "cdm": found,
            "own": bool(found and _is_own(found[0])), "arch": arch() is not None}


def _is_own(path):
    try:
        return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(OWN_DIR))
    except (OSError, ValueError):
        return False


# -- licences ------------------------------------------------------------------

_licenses = {}                 # stream address -> licence spec (Channel.drm_license)
_manifest_laurl = {}           # manifest address -> licence server named in it
_lock = threading.Lock()
_lookup = None                 # url -> licence spec, from the channel list (set_lookup)
_problems = {}                 # stream address -> why its last licence request failed


def set_lookup(fn):
    """*fn(url)*: the licence spec of the channel with that address, or ''."""
    global _lookup
    _lookup = fn


def register(url, spec):
    """The licence spec of the channel that plays *url* ('' forgets it)."""
    with _lock:
        if spec:
            _licenses[url] = spec
        else:
            _licenses.pop(url, None)


def register_channels(channels):
    """register() for every channel with a licence spec."""
    for c in channels:
        if getattr(c, "drm_license", "") and getattr(c, "url", ""):
            register(c.url, c.drm_license)


def spec_for(url):
    with _lock:
        spec = _licenses.get(url, "")
    if not spec and _lookup is not None:
        try:
            spec = _lookup(url) or ""
        except Exception:        # noqa: BLE001 - the channel list changing meanwhile
            spec = ""
    return spec


def parse_license_key(spec):
    """Kodi's ``license_key``: ``URL|HEADERS|POSTDATA|RESPONSE``.

    HEADERS: ``Name=value&Name2=value2`` (URL-encoded values).
    POSTDATA: ``R{SSM}`` the licence request as it is (the default),
    ``b{SSM}`` base64, ``B{SSM}`` base64 and URL-encoded; text around it is
    sent too, so a JSON body such as ``{"challenge":"b{SSM}"}`` works.
    RESPONSE: '' the answer as it is, ``B`` base64, ``JBfield`` (or
    ``JBfield.sub``) a base64 value in a JSON answer.
    Returns (url, headers, postdata, response)."""
    parts = (spec or "").split("|")
    parts += [""] * (4 - len(parts))
    url, head, post, resp = (p.strip() for p in parts[:4])
    headers = {}
    if head:
        for k, v in urllib.parse.parse_qsl(head, keep_blank_values=True):
            headers[k] = v
    return url, headers, post or "R{SSM}", resp


def _body(template, challenge):
    if "{SSM}" not in template:
        return challenge
    pre, _sep, post = template.partition("{SSM}")
    kind = pre[-1:] if pre[-1:] in ("R", "b", "B") else "R"
    pre = pre[:-1] if pre[-1:] in ("R", "b", "B") else pre
    if kind == "R":
        payload = challenge
    else:
        payload = base64.b64encode(challenge)
        if kind == "B":
            payload = urllib.parse.quote(payload.decode()).encode()
    return pre.encode() + payload + post.encode()


def _answer(kind, data):
    if not kind:
        return data
    if kind == "B":
        return base64.b64decode(data.strip())
    if kind.startswith("JB"):
        value = json.loads(data.decode("utf-8", "replace"))
        for key in kind[2:].split("."):
            if key:
                value = value[int(key)] if isinstance(value, list) else value[key]
        return base64.b64decode(value)
    return data


def laurl_from_manifest(text):
    """The Widevine licence server a DASH manifest names, or ''."""
    for m in re.finditer(r"<(?:\w+:)?ContentProtection\b(.*?)</(?:\w+:)?ContentProtection>",
                         text, re.S | re.I):
        block = m.group(0)
        if SYSTEM_ID not in block.lower():
            continue
        u = re.search(r"<(?:\w+:)?(?:Laurl|la_url|licenseAcquisitionUrl)\b[^>]*>\s*([^<\s]+)\s*<",
                      block, re.I)
        if u:
            return u.group(1).replace("&amp;", "&")
        u = re.search(r'\b(?:licenseUrl|Laurl|la_url)="([^"]+)"', block, re.I)
        if u:
            return u.group(1).replace("&amp;", "&")
    return ""


def _manifest_license(url):
    with _lock:
        if url in _manifest_laurl:
            return _manifest_laurl[url]
    found = ""
    if url.lower().startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LinDVB"})
            with urllib.request.urlopen(req, timeout=LICENSE_TIMEOUT) as r:
                found = laurl_from_manifest(r.read(4 * 1024 * 1024).decode("utf-8", "replace"))
        except (OSError, ValueError):
            found = ""
    with _lock:
        _manifest_laurl[url] = found
    return found


def fetch_license(spec, challenge, timeout=LICENSE_TIMEOUT):
    """Sends the CDM's *challenge* to the licence server of *spec* and
    returns its answer (bytes). Raises WidevineError or OSError."""
    url, headers, post, resp = parse_license_key(spec)
    if not url.lower().startswith(("http://", "https://")):
        raise WidevineError(_("No licence server is set for this channel."))
    headers = {"Content-Type": "application/octet-stream", "User-Agent": "LinDVB", **headers}
    req = urllib.request.Request(url, data=_body(post, challenge), method="POST",
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    try:
        return _answer(resp, data)
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise WidevineError(_("The licence server's answer could not be read: {e}").format(e=e))


def attach(element, url, log=None):
    """Lets the decryptor *element* (playing *url*) get its licences: from
    the licence spec registered for *url*, else from the manifest."""
    def on_request(_el, challenge):
        spec = spec_for(url) or _manifest_license(url)
        if not spec:
            if log is not None:
                log(f"Widevine: no licence server for {url}")
            _problems[url] = _("No licence server is known for this channel. Enter it as "
                               "the channel's licence (an M3U playlist gives it with "
                               "#KODIPROP:inputstream.adaptive.license_key=…).")
            return None
        try:
            answer = fetch_license(spec, bytes(challenge.get_data() or b""))
        except (OSError, WidevineError) as e:
            if log is not None:
                log(f"Widevine: licence request failed: {e}")
            _problems[url] = _("The licence server refused the licence: {e}").format(e=e)
            return None
        _problems.pop(url, None)
        from gi.repository import GLib
        return GLib.Bytes.new(answer)
    element.connect("license-request", on_request)


def is_decrypt_error(err):
    """True for the GStreamer errors of the decryptor (no CDM, no licence, no key)."""
    from gi.repository import Gst
    return bool(err is not None and (err.matches(Gst.StreamError.quark(), Gst.StreamError.DECRYPT) or
                err.matches(Gst.StreamError.quark(), Gst.StreamError.DECRYPT_NOKEY)))


def failure(msg):
    """The text of the decryptor's "lindvb-widevine-error" element message
    (see native/widevine: the adaptive demuxers keep its errors to
    themselves), or None for any other message."""
    s = msg.get_structure() if msg is not None else None
    if s is None or s.get_name() != "lindvb-widevine-error":
        return None
    return s.get_string("message") or "Widevine"


def describe(message, url=""):
    """The user's text for a decryptor error message ('Widevine: ...') of
    the stream *url*."""
    text = message or ""
    if "licence server refused" in text and _problems.get(url):
        return _problems[url]
    if "LINDVB_WIDEVINE_CDM" in text or "cannot load the Widevine CDM" in text:
        return _("This channel is protected with Widevine. LinDVB needs Google's Widevine "
                 "module for it: install Chrome or Firefox, or download it under "
                 "Preferences › Internet › Widevine.")
    if "licence server refused" in text:
        return _("The licence server of this channel refused the licence. The channel may "
                 "need a login, or may not be available for Linux (Widevine L3).")
    if "no key" in text:
        return _("The licence has no key for this picture quality. Services often allow "
                 "Linux (Widevine L3) only SD or 720p.")
    return text

