# SPDX-License-Identifier: GPL-2.0-or-later
"""Network settings: the proxy for everything LinDVB downloads, and the
network interface for multicast (Preferences ▸ Network, issue #207).

Proxy modes (setting ``network_proxy``):

* ``system``: the desktop's proxy, as before. GStreamer asks GIO (GNOME
  settings, KDE through libproxy, the desktop portal in a Flatpak); the
  downloads through urllib (programme guides, logos, playlists, DVB-I,
  update check) now ask GIO too instead of only the environment variables,
  so both follow the same proxy. Variables like ``http_proxy`` set before
  LinDVB started still win, as they do for GStreamer.
* ``none``: every connection goes direct. GIO is given its "dummy" resolver
  (``GIO_USE_PROXY_RESOLVER``, read once when GIO first needs it, so this
  part needs a restart).
* ``manual``: the address in ``network_proxy_url`` (``http://host:3128``,
  ``socks5://user:pass@host:1080``) for HTTP and HTTPS, except the hosts in
  ``network_proxy_ignore``. GStreamer's HTTP source and the HLS/DASH
  downloader read ``http_proxy``/``no_proxy``, so these are set for the
  process; urllib gets its own handler, which also speaks SOCKS.

Loopback addresses never go through a proxy: LinDVB's own local servers
(the DASH manifest rewriter, the HbbTV companion endpoint) live there.

``network_interface`` names the interface multicast IPTV joins its groups
on and SAT>IP searches for servers on; empty lets the routing table decide.
"""

import fcntl
import ipaddress
import os
import socket
import ssl
import struct
import threading
import urllib.parse
import urllib.request
from http import client as http_client

MODES = ("system", "none", "manual")
DEFAULT_IGNORE = ("localhost, 127.0.0.0/8, ::1, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, "
                  "fe80::/10, .local")
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4", "socks4a", "socks")
SOCKS_TIMEOUT = 20

# the variables LinDVB sets in manual mode and clears in "none"
_ENV_PROXY = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY")
_ENV_NO_PROXY = ("no_proxy", "NO_PROXY")

_lock = threading.Lock()
_state = {"mode": "system", "url": "", "ignore": [], "interface": "", "env": None}


# -- the settings ------------------------------------------------------------------

def normalise_proxy(text):
    """The proxy URL of what was typed (``host:port`` becomes
    ``http://host:port``), or "" for an empty entry. Raises ValueError for
    one that cannot be a proxy."""
    text = (text or "").strip()
    if not text:
        return ""
    if "://" not in text:
        # "host:port" is an HTTP proxy, the usual kind
        parts = urllib.parse.urlsplit("//" + text)._replace(scheme="http")
    else:
        parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() not in PROXY_SCHEMES:
        raise ValueError(f"unknown proxy type {parts.scheme!r}")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("the port is not a number") from None
    if not parts.hostname:
        raise ValueError("no host name")
    if port is None and parts.scheme.lower().startswith("socks"):
        raise ValueError("a SOCKS proxy needs a port")
    scheme = "socks5" if parts.scheme.lower() == "socks" else parts.scheme.lower()
    return urllib.parse.urlunsplit((scheme, parts.netloc, "", "", ""))


def parse_ignore(text):
    """The patterns of the "no proxy for" entry: comma, semicolon or space
    separated host names, ``*.domain`` / ``.domain``, addresses and networks."""
    out = []
    for item in (text or "").replace(";", ",").replace(" ", ",").split(","):
        item = item.strip()
        if item and item not in out:
            out.append(item)
    return out


def _host_of(host):
    host = (host or "").strip().lower()
    if host.startswith("[") and "]" in host:
        return host[1:host.index("]")]
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host


def bypassed(host, patterns):
    """True when *host* goes direct: loopback, or one of *patterns*."""
    host = _host_of(host)
    if not host:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if host == "localhost" or (addr is not None and addr.is_loopback):
        return True
    for pat in patterns:
        p = pat.strip().lower()
        if not p:
            continue
        if p in ("*", "<local>") and (p == "*" or "." not in host):
            return True
        if addr is not None:
            try:
                if addr in ipaddress.ip_network(p.strip("[]"), strict=False):
                    return True
            except ValueError:
                pass
            continue
        if p.startswith("*."):
            p = p[1:]
        if p.startswith("."):
            if host.endswith(p) or host == p[1:]:
                return True
        elif host == p or host.endswith("." + p):
            return True
    return False


def interfaces():
    """The network interfaces of this computer, loopback left out."""
    try:
        names = [n for _i, n in socket.if_nameindex()]
    except OSError:
        return []
    return [n for n in names if n != "lo"]


def interface_address(name):
    """The IPv4 address of interface *name*, or None."""
    if not name:
        return None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), 0x8915,            # SIOCGIFADDR
                             struct.pack("256s", name[:15].encode()))
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        s.close()


def interface():
    """The interface chosen for multicast, "" for automatic."""
    return _state["interface"]


def multicast_address():
    """The IPv4 address multicast leaves and joins from, or None (automatic)."""
    return interface_address(_state["interface"])


# -- applying them ---------------------------------------------------------------

def apply(settings, environ=None, startup=False):
    """Make the settings take effect: environment for GStreamer and GIO,
    urllib's default opener. *startup* also chooses GIO's proxy resolver,
    which GIO reads only once."""
    env = os.environ if environ is None else environ
    with _lock:
        if _state["env"] is None:
            # what the user's own environment held, for going back to "system"
            _state["env"] = {k: env[k] for k in _ENV_PROXY + _ENV_NO_PROXY if k in env}
        mode = settings.get("network_proxy", "system")
        if mode not in MODES:
            mode = "system"
        try:
            url = normalise_proxy(settings.get("network_proxy_url", ""))
        except ValueError:
            url = ""
        if mode == "manual" and not url:
            mode = "system"
        ignore = parse_ignore(settings.get("network_proxy_ignore", DEFAULT_IGNORE))
        _state.update(mode=mode, url=url, ignore=ignore,
                      interface=(settings.get("network_interface") or "").strip())
        for k in _ENV_PROXY + _ENV_NO_PROXY:
            env.pop(k, None)
        if mode == "system":
            env.update(_state["env"])
        elif mode == "manual":
            for k in _ENV_PROXY:
                env[k] = url
            no = ",".join(["localhost", "127.0.0.0/8", "::1"] +
                          [p for p in ignore if p not in ("localhost", "127.0.0.0/8", "::1")])
            for k in _ENV_NO_PROXY:
                env[k] = no
        if startup and mode == "none":
            env["GIO_USE_PROXY_RESOLVER"] = "dummy"
    if environ is None:
        urllib.request.install_opener(build_opener())


def mode():
    return _state["mode"]


def proxy_settings():
    """(mode, proxy URL, hosts that go direct) for a browser engine."""
    ignore = ["localhost", "127.0.0.0/8", "::1"]
    ignore += [p for p in _state["ignore"] if p not in ignore]
    return _state["mode"], _state["url"], ignore


def proxy_for(url):
    """The proxy URL for *url*, or None for a direct connection."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    host = parts.hostname or ""
    m = _state["mode"]
    if m == "none":
        return None
    if m == "manual":
        return None if bypassed(host, _state["ignore"]) else _state["url"]
    if bypassed(host, ()):
        return None
    env = urllib.request.getproxies_environment()
    if env.get(parts.scheme) or env.get("all"):
        if urllib.request.proxy_bypass_environment(host, env):
            return None
        return env.get(parts.scheme) or env.get("all")
    return _gio_proxy(url)


def _gio_proxy(url):
    """The desktop's proxy for *url* (GIO), None for direct."""
    try:
        from gi.repository import Gio
        found = Gio.ProxyResolver.get_default().lookup(url, None)
    except Exception:                    # noqa: BLE001 - no GIO, a broken PAC
        return None
    for p in found or ():
        scheme = p.split("://", 1)[0].lower()
        if scheme == "direct":
            return None
        if scheme in PROXY_SCHEMES:
            return p
    return None


def gst_proxy(url):
    """What a GStreamer HTTP source's "proxy" property gets for *url*:
    ``direct://`` for an address the manual proxy leaves out (the
    environment variable would send it through), else None (leave it)."""
    if _state["mode"] == "manual" and proxy_for(url) is None:
        return "direct://"
    return None


# -- urllib ------------------------------------------------------------------------

def _socks_connect(proxy, host, port, timeout):
    """A socket to *host*:*port* through the SOCKS proxy *proxy*."""
    p = urllib.parse.urlsplit(proxy)
    scheme = p.scheme.lower()
    t = timeout if isinstance(timeout, (int, float)) else SOCKS_TIMEOUT
    sock = socket.create_connection((p.hostname, p.port or 1080), timeout=t)
    try:
        if scheme in ("socks4", "socks4a"):
            _socks4(sock, host, port, scheme == "socks4a", urllib.parse.unquote(p.username or ""))
        else:
            # host names are resolved by the proxy for socks5 too (as GIO does
            # for GStreamer and WebKit): no DNS query leaves this computer
            _socks5(sock, host, port, True,
                    urllib.parse.unquote(p.username or ""), urllib.parse.unquote(p.password or ""))
    except Exception:
        sock.close()
        raise
    return sock


def _recv(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise OSError("SOCKS proxy closed the connection")
        data += chunk
    return data


def _socks5(sock, host, port, remote_dns, user, password):
    methods = b"\x00\x02" if user else b"\x00"
    sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
    ver, method = _recv(sock, 2)
    if ver != 5 or method == 0xFF:
        raise OSError("SOCKS proxy refused the login methods")
    if method == 2:
        u, pw = user.encode(), password.encode()
        sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
        if _recv(sock, 2)[1] != 0:
            raise OSError("SOCKS proxy refused the user name or password")
    try:
        addr = ipaddress.ip_address(host)
        dest = (b"\x01" if addr.version == 4 else b"\x04") + addr.packed
    except ValueError:
        if remote_dns:
            h = host.encode("idna")
            dest = b"\x03" + bytes([len(h)]) + h
        else:
            info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
            addr = ipaddress.ip_address(info[4][0])
            dest = (b"\x01" if addr.version == 4 else b"\x04") + addr.packed
    sock.sendall(b"\x05\x01\x00" + dest + struct.pack(">H", port))
    ver, rep, _r, atyp = _recv(sock, 4)
    if rep != 0:
        raise OSError(f"SOCKS proxy could not connect (error {rep})")
    _recv(sock, {1: 4, 4: 16}.get(atyp) or _recv(sock, 1)[0])
    _recv(sock, 2)


def _socks4(sock, host, port, remote_dns, user):
    try:
        ip = socket.inet_aton(host)
        tail = b""
    except OSError:
        if remote_dns:
            ip, tail = b"\x00\x00\x00\x01", host.encode("idna") + b"\x00"
        else:
            ip, tail = socket.inet_aton(socket.gethostbyname(host)), b""
    sock.sendall(b"\x04\x01" + struct.pack(">H", port) + ip + user.encode() + b"\x00" + tail)
    if _recv(sock, 8)[1] != 0x5A:
        raise OSError("SOCKS proxy could not connect")


class _SocksHTTPConnection(http_client.HTTPConnection):
    proxy = ""

    def connect(self):
        self.sock = _socks_connect(self.proxy, self.host, self.port, self.timeout)


class _SocksHTTPSConnection(http_client.HTTPSConnection):
    proxy = ""

    def connect(self):
        sock = _socks_connect(self.proxy, self.host, self.port, self.timeout)
        # the server's certificate is checked as for a direct connection
        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        self.sock = ctx.wrap_socket(sock, server_hostname=self.host)


class ProxyHandler(urllib.request.AbstractHTTPHandler):
    """urllib's proxy, from the network settings at each request: an HTTP
    proxy the standard way, a SOCKS proxy through its own connections."""

    handler_order = 100                  # before HTTPHandler and HTTPSHandler

    def __init__(self, resolve=None):
        super().__init__()
        self.resolve = resolve or proxy_for

    def _open(self, req):
        if getattr(req, "_lindvb_proxy_done", False):
            return None
        req._lindvb_proxy_done = True
        proxy = self.resolve(req.full_url)
        if not proxy:
            return None
        scheme = proxy.split("://", 1)[0].lower()
        if scheme.startswith("socks"):
            if req.type == "https":
                cls = type("SocksHTTPS", (_SocksHTTPSConnection,), {"proxy": proxy})
                return self.do_open(cls, req)
            cls = type("SocksHTTP", (_SocksHTTPConnection,), {"proxy": proxy})
            return self.do_open(cls, req)
        # an HTTP proxy: urllib's own handler sets it (with its login)
        handler = urllib.request.ProxyHandler({req.type: proxy})
        handler.parent = self.parent
        return handler.proxy_open(req, proxy, req.type)

    def http_open(self, req):
        return self._open(req)

    def https_open(self, req):
        return self._open(req)


def build_opener(*handlers):
    """urllib.request.build_opener with LinDVB's proxy handler first. The
    standard ProxyHandler is replaced by an empty one, so only ours decides."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), ProxyHandler(), *handlers)


# -- GStreamer -----------------------------------------------------------------------

def setup_source(src):
    """A GStreamer source element as it is set up: an HTTP source the
    manual proxy leaves out goes direct, a UDP source joins its multicast
    group on the chosen interface."""
    try:
        if src.find_property("multicast-iface") is not None and _state["interface"]:
            src.set_property("multicast-iface", _state["interface"])
        if src.find_property("proxy") is not None and src.find_property("location") is not None:
            proxy = gst_proxy(src.get_property("location") or "")
            if proxy:
                src.set_property("proxy", proxy)
    except (TypeError, ValueError):     # pragma: no cover - an odd source element
        pass
