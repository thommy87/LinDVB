# SPDX-License-Identifier: GPL-2.0-or-later
"""Network settings: proxy modes, the bypass list, urllib through an HTTP and
a SOCKS proxy, GStreamer sources (lindvb.network, issue #207)."""

import http.server
import socket
import struct
import threading
import urllib.request

import pytest

from lindvb import network


@pytest.fixture(autouse=True)
def _reset():
    saved = dict(network._state)
    yield
    network._state.clear()
    network._state.update(saved)


# -- settings ----------------------------------------------------------------------

def test_normalise_proxy():
    assert network.normalise_proxy("") == ""
    assert network.normalise_proxy("proxy:3128") == "http://proxy:3128"
    assert network.normalise_proxy(" http://u:p@proxy:8080/ ") == "http://u:p@proxy:8080"
    assert network.normalise_proxy("SOCKS://host:1080") == "socks5://host:1080"
    assert network.normalise_proxy("socks5h://host:1080") == "socks5h://host:1080"
    for bad in ("ftp://host:21", "http://:3128", "host:port", "socks5://host"):
        with pytest.raises(ValueError):
            network.normalise_proxy(bad)


def test_parse_ignore():
    assert network.parse_ignore("a.example; .b.example  10.0.0.0/8,,a.example") == \
        ["a.example", ".b.example", "10.0.0.0/8"]


@pytest.mark.parametrize("host,patterns,direct", [
    ("localhost", [], True),
    ("127.0.0.5", [], True),
    ("[::1]", [], True),
    ("cdn.example", [], False),
    ("cdn.example", ["cdn.example"], True),
    ("a.cdn.example", ["cdn.example"], True),
    ("xcdn.example", ["cdn.example"], False),
    ("a.cdn.example", [".cdn.example"], True),
    ("a.cdn.example", ["*.cdn.example"], True),
    ("192.168.1.20", ["192.168.0.0/16"], True),
    ("192.169.1.20", ["192.168.0.0/16"], False),
    ("fe80::1", ["fe80::/10"], True),
    ("tvheadend", ["<local>"], True),
    ("tv.example", ["<local>"], False),
    ("anything.example", ["*"], True),
])
def test_bypassed(host, patterns, direct):
    assert network.bypassed(host, patterns) is direct


def test_apply_manual_none_system():
    env = {"http_proxy": "http://own:1", "PATH": "/bin"}
    network._state["env"] = None
    network.apply({"network_proxy": "manual", "network_proxy_url": "proxy:3128",
                   "network_proxy_ignore": "tv.example, 10.0.0.0/8"}, environ=env)
    assert env["http_proxy"] == env["https_proxy"] == env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["no_proxy"] == "localhost,127.0.0.0/8,::1,tv.example,10.0.0.0/8"
    assert network.proxy_for("https://cdn.example/a.m3u8") == "http://proxy:3128"
    assert network.proxy_for("http://tv.example:9981/stream") is None
    assert network.proxy_for("http://127.0.0.1:8080/x") is None
    assert network.proxy_for("udp://239.1.1.1:5000") is None

    network.apply({"network_proxy": "none"}, environ=env, startup=True)
    assert "http_proxy" not in env and "no_proxy" not in env
    assert env["GIO_USE_PROXY_RESOLVER"] == "dummy"
    assert network.proxy_for("https://cdn.example/") is None

    # back to the desktop's proxy: the user's own variables return
    network.apply({"network_proxy": "system"}, environ=env)
    assert env["http_proxy"] == "http://own:1"
    assert "https_proxy" not in env


def test_manual_without_address_is_system():
    env = {}
    network._state["env"] = None
    network.apply({"network_proxy": "manual", "network_proxy_url": "not a proxy://"},
                  environ=env)
    assert network.mode() == "system"
    assert "http_proxy" not in env


def test_system_mode_prefers_environment(monkeypatch):
    network._state.update(mode="system", ignore=[])
    monkeypatch.setenv("https_proxy", "http://envproxy:8080")
    monkeypatch.setenv("no_proxy", "skip.example")
    monkeypatch.setattr(network, "_gio_proxy", lambda url: pytest.fail("GIO asked"))
    assert network.proxy_for("https://cdn.example/") == "http://envproxy:8080"
    assert network.proxy_for("https://skip.example/") is None


def test_system_mode_asks_gio(monkeypatch):
    network._state.update(mode="system", ignore=[])
    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(network, "_gio_proxy", lambda url: "http://desktop:3128")
    assert network.proxy_for("https://cdn.example/") == "http://desktop:3128"


# -- GStreamer sources ---------------------------------------------------------------

class FakeSource:
    def __init__(self, props):
        self.props = dict(props)

    def find_property(self, name):
        return True if name in self.props else None

    def get_property(self, name):
        return self.props[name]

    def set_property(self, name, value):
        self.props[name] = value


def test_setup_source():
    network._state.update(mode="manual", url="http://proxy:3128", ignore=["tv.example"],
                          interface="eth1")
    src = FakeSource({"location": "http://tv.example/stream", "proxy": None})
    network.setup_source(src)
    assert src.props["proxy"] == "direct://"
    src = FakeSource({"location": "https://cdn.example/a.m3u8", "proxy": None})
    network.setup_source(src)
    assert src.props["proxy"] is None            # the environment variable sends it
    udp = FakeSource({"multicast-iface": None, "uri": "udp://239.0.0.1:1234"})
    network.setup_source(udp)
    assert udp.props["multicast-iface"] == "eth1"
    network._state.update(mode="system", interface="")
    src = FakeSource({"location": "http://tv.example/stream", "proxy": None})
    network.setup_source(src)
    assert src.props["proxy"] is None


def test_interfaces():
    assert "lo" not in network.interfaces()
    assert network.interface_address("lo") == "127.0.0.1"
    assert network.interface_address("no-such-if0") is None
    assert network.interface_address("") is None


# -- urllib through a proxy -----------------------------------------------------------

class _Origin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"origin {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def origin():
    srv = _serve(_Origin)
    yield srv.server_address[1]
    srv.shutdown()


def test_http_proxy(origin):
    seen = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # answers itself instead of forwarding: the request line shows
            # that urllib asked the proxy for the full address
            seen.append((self.path, self.headers.get("Proxy-Authorization")))
            body = b"proxied"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    proxy = _serve(Proxy)
    try:
        url = f"http://localhost:{origin}/guide.xml"
        purl = f"http://user:secret@127.0.0.1:{proxy.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             network.ProxyHandler(lambda u: purl))
        with opener.open(url, timeout=5) as r:
            assert r.read() == b"proxied"
        assert seen[0][0] == url
        assert seen[0][1].startswith("Basic ")
        # no proxy: straight to the origin
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             network.ProxyHandler(lambda u: None))
        with opener.open(url, timeout=5) as r:
            assert r.read() == b"origin /guide.xml"
        assert len(seen) == 1
    finally:
        proxy.shutdown()


def _socks5_server(log, login=None):
    """A minimal SOCKS5 server (CONNECT, optional user/password)."""
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(4)

    def pipe(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def client(c):
        n = c.recv(2)[1]
        methods = c.recv(n)
        if login:
            assert 2 in methods
            c.sendall(b"\x05\x02")
            c.recv(1)
            u = c.recv(c.recv(1)[0]).decode()
            p = c.recv(c.recv(1)[0]).decode()
            ok = (u, p) == login
            c.sendall(b"\x01" + (b"\x00" if ok else b"\x01"))
            if not ok:
                c.close()
                return
        else:
            c.sendall(b"\x05\x00")
        _v, _cmd, _r, atyp = c.recv(4)
        if atyp == 1:
            host = socket.inet_ntoa(c.recv(4))
        else:
            host = c.recv(c.recv(1)[0]).decode()
        port = struct.unpack(">H", c.recv(2))[0]
        log.append((host, port))
        up = socket.create_connection(("127.0.0.1" if host == "origin.test" else host, port))
        c.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack(">H", port))
        threading.Thread(target=pipe, args=(up, c), daemon=True).start()
        pipe(c, up)

    def accept():
        while True:
            try:
                c, _a = lsock.accept()
            except OSError:
                return
            threading.Thread(target=client, args=(c,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return lsock


@pytest.mark.parametrize("scheme,login", [("socks5", None), ("socks5h", ("tv", "pw"))])
def test_socks5_proxy(origin, scheme, login):
    log = []
    lsock = _socks5_server(log, login)
    try:
        auth = f"{login[0]}:{login[1]}@" if login else ""
        purl = f"{scheme}://{auth}127.0.0.1:{lsock.getsockname()[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             network.ProxyHandler(lambda u: purl))
        host = "origin.test"           # resolved by the proxy, never here
        with opener.open(f"http://{host}:{origin}/logo.png", timeout=5) as r:
            assert r.read() == b"origin /logo.png"
        assert log == [(host, origin)]
    finally:
        lsock.close()


def test_install_opener_follows_settings(origin, monkeypatch):
    """network.apply installs urllib's default opener: urlopen asks proxy_for."""
    asked = []
    monkeypatch.setattr(network, "proxy_for", lambda url: asked.append(url))
    env = {}
    network._state["env"] = None
    network.apply({"network_proxy": "system"}, environ=env)
    urllib.request.install_opener(network.build_opener())
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{origin}/x", timeout=5) as r:
            assert r.read() == b"origin /x"
    finally:
        urllib.request.install_opener(None)
    assert asked == [f"http://127.0.0.1:{origin}/x"]


def test_proxy_stays_out_of_logs():
    from lindvb import debuglog
    before = {"network_proxy": "system", "network_proxy_url": ""}
    after = {"network_proxy": "manual", "network_proxy_url": "socks5h://proxy.example:1080"}
    assert "proxy" not in debuglog.settings_changes(before, after)
    assert "proxy.example" not in debuglog.settings_summary(after)
