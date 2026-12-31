#!/bin/bash
# Assemble an AppDir for LinDVB from the packages of the build system
# (meant for Ubuntu 24.04). The AppImage brings its own C library too (see
# glibc-launcher.c), so it also runs on older distributions such as Ubuntu
# 22.04 or Debian 12. Usage: packaging/build-appdir.sh [AppDir]
set -euo pipefail
[ -n "${CI:-}" ] && set -x

SRC="$(cd "$(dirname "$0")/.." && pwd)"
APPDIR="$(realpath -m "${1:-$SRC/build/LinDVB.AppDir}")"
PY="${PY:-python3}"
PYVER="$($PY -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
ARCH_LIB="/usr/lib/$(gcc -dumpmachine 2>/dev/null || echo x86_64-linux-gnu)"
GSTVER=1.0

rm -rf "$APPDIR"
mkdir -p "$APPDIR"/usr/{bin,lib,share}

echo "== Python $PYVER"
cp -L "$(command -v python$PYVER)" "$APPDIR/usr/bin/python3"
mkdir -p "$APPDIR/usr/lib/python$PYVER"
tar -C "/usr/lib/python$PYVER" \
    --exclude=test --exclude=tests --exclude=idlelib --exclude=tkinter --exclude=turtledemo \
    --exclude=ensurepip --exclude=lib2to3 --exclude=__pycache__ --exclude='config-*' \
    -cf - . | tar -C "$APPDIR/usr/lib/python$PYVER" -xf -
SITE="$APPDIR/usr/lib/python$PYVER/site-packages"
mkdir -p "$SITE"
for mod in gi cairo; do
    for base in /usr/lib/python3/dist-packages /usr/lib/python$PYVER/dist-packages; do
        if [ -d "$base/$mod" ]; then cp -r "$base/$mod" "$SITE/"; break; fi
    done
done
cp -r "$SRC/lindvb" "$SITE/"
# the Widevine decryptor (native/widevine), into lindvb/native where LinDVB
# loads it from; Google's Widevine module itself is never part of the package
rm -f "$SITE/lindvb/native/"*.so
"$SRC/packaging/build-widevine.sh" "$SITE/lindvb/native" "$SRC/build/widevine-appimage" >/dev/null
# the ARIB caption decoder (native/aribcaption)
"$SRC/packaging/build-aribcaption.sh" "$SITE/lindvb/native" "$SRC/build/aribcaption-appimage" >/dev/null
# Which package this is, for the update check (lindvb/updatecheck.py): a
# release when it is built for the tag of the version (RELEASE_TAG, set by
# the Release workflow, whose draft has no tag yet) or the commit carries
# that tag, else a build of a later commit ("nightly"), which is not
# compared with the releases.
VER="$(sed -n 's/^version = "\(.*\)"/\1/p' "$SRC/pyproject.toml")"
COMMIT="$(git -C "$SRC" rev-parse --short=12 HEAD 2>/dev/null || true)"
CHANNEL=nightly
if [ "${RELEASE_TAG:-}" = "v$VER" ] || \
        git -C "$SRC" tag --points-at HEAD 2>/dev/null | grep -qx "v$VER"; then
    CHANNEL=release
fi
printf '{"package": "appimage", "channel": "%s", "commit": "%s"}\n' "$CHANNEL" "$COMMIT" \
    > "$SITE/lindvb/_build.json"
echo "== build stamp: $(cat "$SITE/lindvb/_build.json")"
find "$SITE" -name __pycache__ -prune -exec rm -rf {} +

echo "== GObject introspection typelibs"
mkdir -p "$APPDIR/usr/lib/girepository-1.0"
for t in GLib-2.0 GObject-2.0 Gio-2.0 GModule-2.0 Gtk-4.0 Gdk-4.0 Gsk-4.0 Graphene-1.0 \
         Pango-1.0 PangoCairo-1.0 cairo-1.0 HarfBuzz-0.0 freetype2-2.0 GdkPixbuf-2.0 \
         Gst-1.0 GstBase-1.0 GstVideo-1.0 GstGL-1.0 GstAudio-1.0 GstTag-1.0 GstMpegts-1.0 GstPbutils-1.0 \
         PangoFT2-1.0 Fontconfig-2.0 GioUnix-2.0 GLibUnix-2.0 \
         WebKit-6.0 JavaScriptCore-6.0 Soup-3.0; do
    if [ -f "$ARCH_LIB/girepository-1.0/$t.typelib" ]; then
        cp "$ARCH_LIB/girepository-1.0/$t.typelib" "$APPDIR/usr/lib/girepository-1.0/"
    fi
done

echo "== GStreamer plugins"
mkdir -p "$APPDIR/usr/lib/gstreamer-$GSTVER"
# Only the plugins LinDVB uses: tuning, demuxing, decoding, network sources, output.
# level: the loudness meter; debug: capssetter (recordings); closedcaption:
# ccextractor (closed captions; cc708overlay only with LINDVB_CC708OVERLAY=1).
# lindvb --self-check fails when one is missing.
PLUGINS="coreelements playback typefindfunctions app autodetect audioconvert audioresample
  volume audiorate videoconvertscale videoconvert videoscale videorate videofilter deinterlace videocrop
  equalizer spectrum level debug closedcaption pbtypes gio subparse subenc audiofx audiomixer interleave pango overlaycomposition dvb mpegtsdemux mpegtsmux teletext
  dvbsuboverlay dvdspu libav audioparsers videoparsersbad mpegpsdemux mpeg2dec mpg123 a52dec
  dtsdec faad opus vorbis ogg flac isomp4 matroska id3demux icydemux soup hls dash
  adaptivedemux2 udp rtp rtpmanager rtpmanagerbad rtsp tcp multifile png alsa pulseaudio
  pipewire gtk4 opengl ximagesink
  va nvcodec vulkan v4l2codecs video4linux2"
# va, nvcodec, vulkan, v4l2codecs, video4linux2: hardware video decoding
# (lindvb/hwaccel.py). They load the host's libva, CUDA/NVDEC, Vulkan and V4L2
# drivers, so those libraries are left out below.
for p in $PLUGINS; do
    f="$ARCH_LIB/gstreamer-$GSTVER/libgst$p.so"
    if [ -f "$f" ]; then cp "$f" "$APPDIR/usr/lib/gstreamer-$GSTVER/"; fi
done
# gtk4paintablesink: Ubuntu 24.04 has only its Rust sources, so it is built
# from them when the system has no plugin (packaging/build-gtk4sink.sh). LinDVB
# uses it in the AppImage only when switched on (Preferences > Debug) while it
# is tested; lindvb --self-check fails when it is missing.
if [ ! -f "$APPDIR/usr/lib/gstreamer-$GSTVER/libgstgtk4.so" ]; then
    if GTK4SINK="$("$SRC/packaging/build-gtk4sink.sh" "$SRC/build")"; then
        cp "$GTK4SINK" "$APPDIR/usr/lib/gstreamer-$GSTVER/"
    else
        echo "== gtk4paintablesink not built: the AppImage copies every video frame"
    fi
fi
SCANNER="$(ls "$ARCH_LIB"/gstreamer$GSTVER/gstreamer-$GSTVER/gst-plugin-scanner 2>/dev/null || true)"
[ -n "$SCANNER" ] && cp "$SCANNER" "$APPDIR/usr/lib/gst-plugin-scanner"

echo "== WebKitGTK (HbbTV)"
# The web, network and GPU processes and the injected bundle. libwebkitgtk
# finds them at a path compiled in; it is rewritten below to one relative to
# AppRun's working directory (usr/lib), which WebKit's sandbox also sees
# because it is on LD_LIBRARY_PATH.
WEBKIT_DIR="$ARCH_LIB/webkitgtk-6.0"
if [ -d "$WEBKIT_DIR" ] && [ -f "$ARCH_LIB/girepository-1.0/WebKit-6.0.typelib" ]; then
    mkdir -p "$APPDIR/usr/lib/$(basename "$ARCH_LIB")"
    cp -a "$WEBKIT_DIR" "$APPDIR/usr/lib/$(basename "$ARCH_LIB")/"
    rm -f "$APPDIR/usr/lib/$(basename "$ARCH_LIB")/webkitgtk-6.0/MiniBrowser"
    cp -L "$ARCH_LIB"/libwebkitgtk-6.0.so.4 "$ARCH_LIB"/libjavascriptcoregtk-6.0.so.1 "$APPDIR/usr/lib/"
    HAVE_WEBKIT=1
else
    echo "== WebKitGTK 6 not installed (gir1.2-webkit-6.0): the AppImage will have no HbbTV"
    HAVE_WEBKIT=0
fi

echo "== GTK runtime data"
mkdir -p "$APPDIR/usr/share/glib-2.0/schemas"
cp /usr/share/glib-2.0/schemas/org.gtk.gtk4.*.xml "$APPDIR/usr/share/glib-2.0/schemas/" 2>/dev/null || true
glib-compile-schemas "$APPDIR/usr/share/glib-2.0/schemas"
mkdir -p "$APPDIR/usr/share/icons"
cp -r /usr/share/icons/Adwaita "$APPDIR/usr/share/icons/"
cp -r /usr/share/icons/hicolor "$APPDIR/usr/share/icons/" 2>/dev/null || true
PIXBUF_DIR="$(ls -d "$ARCH_LIB"/gdk-pixbuf-2.0/2.10.0 2>/dev/null || true)"
if [ -n "$PIXBUF_DIR" ]; then
    mkdir -p "$APPDIR/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders"
    cp "$PIXBUF_DIR"/loaders/*.so "$APPDIR/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/"
fi
GIO_MOD="$ARCH_LIB/gio/modules"
mkdir -p "$APPDIR/usr/lib/gio/modules"
cp "$GIO_MOD"/libgiognutls.so "$APPDIR/usr/lib/gio/modules/" 2>/dev/null || true

echo "== dvbv5 tools"
for tool in dvbv5-scan dvbv5-zap; do
    if command -v $tool >/dev/null; then cp "$(command -v $tool)" "$APPDIR/usr/bin/"; fi
done
for d in /usr/share/dvb /usr/share/dvbv5; do
    if [ -d "$d" ]; then cp -r "$d" "$APPDIR/usr/share/"; fi
done

echo "== shared libraries"
# Libraries that must come from the host system (C library, graphics drivers, audio servers).
EXCLUDE='^(libc|libm|libdl|libpthread|librt|libresolv|libutil|libnsl|ld-linux|libGL|libGLX|libGLdispatch|libEGL|libOpenGL|libgbm|libdrm|libva|libva-drm|libva-x11|libva-wayland|libvulkan|libcuda|libnvcuvid|libstdc\+\+|libgcc_s|libasound|libpulse|libjack|libpipewire|libudev|libsystemd|libdbus-1|libX11-xcb|libxcb|libX11|libwayland-client|libwayland-egl|libwayland-cursor|libexpat|libfontconfig|libfreetype|libz)\.so'
collect() {
    find "$APPDIR" -type f \( -name '*.so*' -o -path '*/usr/bin/*' -o -name gst-plugin-scanner \
                           -o -path '*/webkitgtk-6.0/WebKit*' \) |
        while read -r f; do ldd "$f" 2>/dev/null || true; done |
        awk '/=> \//{print $3}' | sort -u
}
# libva and ALSA stay with the host (the drivers have to match its libva), but
# libavcodec, and with it avdec_h264, cannot load without libva.so.2, and the
# alsa plugin not without libasound.so.2. A system without them (a minimal
# install, a VM, the AppImage catalog's test) gets these copies: AppRun adds
# a group's directory to the library path only when the host lacks its library.
for group in "va:libva.so.2 libva-drm.so.2 libva-x11.so.2 libva-wayland.so.2" "asound:libasound.so.2"; do
    dir="$APPDIR/usr/lib/fallback/${group%%:*}"
    mkdir -p "$dir"
    for lib in ${group#*:}; do
        if [ -e "$ARCH_LIB/$lib" ]; then cp -L "$ARCH_LIB/$lib" "$dir/"; fi
    done
done
for _ in 1 2 3 4; do
    collect | while read -r lib; do
        name="$(basename "$lib")"
        if [[ "$name" =~ $EXCLUDE ]] || [ -e "$APPDIR/usr/lib/$name" ]; then continue; fi
        cp -L "$lib" "$APPDIR/usr/lib/$name"
    done
done
# libdvbcsa: loaded with ctypes for softcam descrambling (lindvb.ca), so no
# ldd finds it; without it the picture of a softcam channel stays scrambled.
if [ -e "$ARCH_LIB/libdvbcsa.so.1" ]; then
    cp -L "$ARCH_LIB/libdvbcsa.so.1" "$APPDIR/usr/lib/"
else
    echo "libdvbcsa.so.1 is missing (apt install libdvbcsa1)" >&2
    exit 1
fi
# Python extension modules and GObject typelibs reference libraries by soname.
for t in "$ARCH_LIB"/libgtk-4.so.1 "$ARCH_LIB"/libgstmpegts-1.0.so.0 "$ARCH_LIB"/libgstvideo-1.0.so.0 \
         "$ARCH_LIB"/libgstpbutils-1.0.so.0 "$ARCH_LIB"/libgraphene-1.0.so.0 "$ARCH_LIB"/libgirepository-1.0.so.1; do
    if [ -e "$t" ] && [ ! -e "$APPDIR/usr/lib/$(basename "$t")" ]; then cp -L "$t" "$APPDIR/usr/lib/"; fi
done

if [ "$HAVE_WEBKIT" = 1 ]; then
    # "/usr/lib/<triplet>/webkitgtk-6.0" -> "././././/<triplet>/webkitgtk-6.0": the same
    # length, so every other string in the library stays where it is
    "$PY" - "$APPDIR/usr/lib/libwebkitgtk-6.0.so.4" "$ARCH_LIB/webkitgtk-6.0" <<'PYEOF'
import sys
path, old = sys.argv[1], sys.argv[2].encode()
assert old.startswith(b"/usr/lib/")
new = b"././././/" + old[len(b"/usr/lib/"):]
assert len(new) == len(old)
data = open(path, "rb").read()
n = data.count(old)
if not n:
    sys.exit("WebKit's process path not found in " + path)
open(path, "wb").write(data.replace(old, new))
print(f"patched {n} occurrence(s) of {old.decode()}")
PYEOF
fi

echo "== C library"
# glibc with its loader, and the C++ runtime built against it, in a directory of
# their own: only the programs of the AppImage use them, through
# glibc-launcher.c (installed at the end), and only when the host's glibc is
# older than this one. The other libraries that come from the host stay
# excluded above: they work with a newer C library than they were built for.
GLIBC_DIR="$APPDIR/usr/lib/glibc"
mkdir -p "$GLIBC_DIR"
for lib in ld-linux-x86-64.so.2 libc.so.6 libm.so.6 libmvec.so.1 libpthread.so.0 libdl.so.2 \
           librt.so.1 libresolv.so.2 libutil.so.1 libanl.so.1 libnss_dns.so.2 libnss_files.so.2 \
           libBrokenLocale.so.1 libc_malloc_debug.so.0 libthread_db.so.1 \
           libstdc++.so.6 libgcc_s.so.1; do
    cp -L "$ARCH_LIB/$lib" "$GLIBC_DIR/"
done
chmod +x "$GLIBC_DIR/ld-linux-x86-64.so.2"

echo "== licences of the bundled packages"
# The licence and copyright files of every Ubuntu package the AppImage takes
# files from, and a list of those packages with their source versions, so the
# corresponding sources can be found (see THIRD-PARTY-NOTICES.md).
DOC="$APPDIR/usr/share/doc"
mkdir -p "$DOC/LinDVB"
cp "$SRC/LICENSE" "$SRC/THIRD-PARTY-NOTICES.md" "$DOC/LinDVB/"
if command -v dpkg-query >/dev/null; then
    PKGS="$( { find "$APPDIR/usr" -type f \( -name '*.so*' -o -path '*/usr/bin/*' \
                    -o -path '*/webkitgtk-6.0/*' -o -name gst-plugin-scanner \) -printf '*/%f\n' |
                 sort -u | xargs -r dpkg -S 2>/dev/null | grep -v '^diversion' |
                 cut -d: -f1 | tr ',' '\n'
               echo "python$PYVER python3-gi python3-gi-cairo python3-cairo dtv-scan-tables"
               echo "adwaita-icon-theme hicolor-icon-theme"; } | tr ' ' '\n' | sed '/^$/d' | sort -u || true)"
    : > "$DOC/LinDVB/PACKAGES.txt"
    for pkg in $PKGS; do
        dpkg-query -W "$pkg" >/dev/null 2>&1 || continue
        dpkg-query -W -f='${Package} ${Version} (source: ${source:Package} ${source:Version})\n' "$pkg" \
            >> "$DOC/LinDVB/PACKAGES.txt"
        if [ -e "/usr/share/doc/$pkg/copyright" ]; then
            mkdir -p "$DOC/$pkg"
            cp -L "/usr/share/doc/$pkg/copyright" "$DOC/$pkg/copyright"
        fi
    done
    echo "licences of $(wc -l < "$DOC/LinDVB/PACKAGES.txt") packages"
fi

echo "== desktop integration"
cp "$SRC/data/io.github.thommy87.LinDVB.desktop" "$APPDIR/"
sed -i 's/^Icon=.*/Icon=lindvb/' "$APPDIR/io.github.thommy87.LinDVB.desktop"
cp "$SRC/data/lindvb.png" "$APPDIR/lindvb.png"
ln -sf lindvb.png "$APPDIR/.DirIcon"
mkdir -p "$APPDIR/usr/share/applications"
cp "$APPDIR/io.github.thommy87.LinDVB.desktop" "$APPDIR/usr/share/applications/"
cp -r "$SRC/data/icons/hicolor/." "$APPDIR/usr/share/icons/hicolor/"
mkdir -p "$APPDIR/usr/share/icons/hicolor/scalable/apps"
cp "$SRC/data/lindvb.svg" "$APPDIR/usr/share/icons/hicolor/scalable/apps/lindvb.svg"
mkdir -p "$APPDIR/usr/share/metainfo"
cp "$SRC/data/io.github.thommy87.LinDVB.metainfo.xml" "$APPDIR/usr/share/metainfo/"
cp "$SRC/LICENSE" "$APPDIR/usr/share/LICENSE.LinDVB"

# The oldest C library the bundled programs and libraries run on: the build system's.
MIN_GLIBC="$(getconf GNU_LIBC_VERSION | awk '{print $2}')"
[ -n "$MIN_GLIBC" ]
cat > "$APPDIR/AppRun" <<EOF
#!/bin/bash
HERE="\$(dirname "\$(readlink -f "\$0")")"
# the AppImage runtime sets APPDIR; an extracted AppImage (squashfs-root/AppRun,
# as the CI self-check runs it) must count as the AppImage too (compat.bundled)
export APPDIR="\${APPDIR:-\$HERE}"
# Built on glibc $MIN_GLIBC, which the AppImage brings along (usr/lib/glibc):
# on an older system, or one without glibc, its programs use that one; on a
# system with this glibc or a newer one, the host's (see glibc-launcher.c).
MIN_GLIBC=$MIN_GLIBC
HOST_GLIBC="\$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print \$2}')"
if [ -n "\$HOST_GLIBC" ] && [ "\$(printf '%s\\n' "\$MIN_GLIBC" "\$HOST_GLIBC" | sort -V | head -n1)" = "\$MIN_GLIBC" ]; then
    export LINDVB_HOST_GLIBC=1
else
    export LINDVB_HOST_GLIBC=0
fi
# WebKit finds its helper processes relative to the working directory (see
# build-appdir.sh); LinDVB resolves relative file arguments against the old one.
export LINDVB_ORIG_CWD="\$PWD"
cd "\$HERE/usr/lib"
export PYTHONHOME="\$HERE/usr"
export PYTHONPATH="\$HERE/usr/lib/python$PYVER/site-packages"
export PYTHONDONTWRITEBYTECODE=1
# The programs of the AppImage get their library path from glibc-launcher.c,
# not from the environment, so programs of the host started from LinDVB keep
# their own libraries. WebKit binds the directories on LD_LIBRARY_PATH into its
# sandbox: usr has the bundled libraries below it but none directly in it.
export LD_LIBRARY_PATH="\$HERE/usr\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
# Libraries left to the host, with copies for a host without them (see
# build-appdir.sh): libva for avdec_h264, libasound for the alsa plugin.
host_has() {
    { /sbin/ldconfig -p 2>/dev/null || ldconfig -p 2>/dev/null; } |
        grep -q "^[[:space:]]*\$1 (.*x86-64" && return 0
    for d in /lib/x86_64-linux-gnu /usr/lib/x86_64-linux-gnu /lib64 /usr/lib64; do
        [ -e "\$d/\$1" ] && return 0
    done
    return 1
}
host_has libva.so.2 || LD_LIBRARY_PATH="\$LD_LIBRARY_PATH:\$HERE/usr/lib/fallback/va"
host_has libasound.so.2 || LD_LIBRARY_PATH="\$LD_LIBRARY_PATH:\$HERE/usr/lib/fallback/asound"
export GI_TYPELIB_PATH="\$HERE/usr/lib/girepository-1.0"
export GST_PLUGIN_SYSTEM_PATH_1_0="\$HERE/usr/lib/gstreamer-1.0"
export GST_PLUGIN_PATH_1_0=""
export GST_PLUGIN_SCANNER_1_0="\$HERE/usr/lib/gst-plugin-scanner"
export GST_REGISTRY_1_0="\${XDG_CACHE_HOME:-\$HOME/.cache}/lindvb/gst-registry-appimage.bin"
export GSETTINGS_SCHEMA_DIR="\$HERE/usr/share/glib-2.0/schemas"
export GIO_MODULE_DIR="\$HERE/usr/lib/gio/modules"
export XDG_DATA_DIRS="\$HERE/usr/share:\${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export PATH="\$HERE/usr/bin:\$PATH"
# The bundled OpenSSL and GnuTLS look for the CA certificates where Ubuntu keeps
# them; point them at the host's bundle (Fedora, openSUSE … keep it elsewhere).
if [ -z "\${SSL_CERT_FILE:-}" ]; then
    for f in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt \\
             /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/ca-bundle.pem \\
             /etc/ssl/cert.pem /etc/pki/tls/cacert.pem; do
        if [ -r "\$f" ]; then export SSL_CERT_FILE="\$f"; break; fi
    done
fi
if [ -n "\${SSL_CERT_FILE:-}" ] && [ -z "\${GTLS_SYSTEM_CA_FILE:-}" ]; then
    export GTLS_SYSTEM_CA_FILE="\$SSL_CERT_FILE"
fi
if [ -d "\$HERE/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders" ]; then
    export GDK_PIXBUF_MODULEDIR="\$HERE/usr/lib/gdk-pixbuf-2.0/2.10.0/loaders"
    export GDK_PIXBUF_MODULE_FILE="\${XDG_CACHE_HOME:-\$HOME/.cache}/lindvb/loaders-appimage.cache"
    mkdir -p "\$(dirname "\$GDK_PIXBUF_MODULE_FILE")"
    "\$HERE/usr/bin/gdk-pixbuf-query-loaders" > "\$GDK_PIXBUF_MODULE_FILE" 2>/dev/null || true
fi
exec "\$HERE/usr/bin/python3" -m lindvb "\$@"
EOF
chmod +x "$APPDIR/AppRun"
QL="$(ls "$ARCH_LIB"/gdk-pixbuf-2.0/gdk-pixbuf-query-loaders 2>/dev/null || command -v gdk-pixbuf-query-loaders || true)"
[ -n "$QL" ] && cp "$QL" "$APPDIR/usr/bin/gdk-pixbuf-query-loaders"

echo "== glibc launcher"
# Every program of the AppImage moves to .real/ next to it, and the launcher
# takes its place (one file, hard-linked).
LAUNCHER="$APPDIR/usr/lib/glibc/glibc-launcher"
gcc -O2 -Wall -static -s -o "$LAUNCHER" "$SRC/packaging/glibc-launcher.c"
find "$APPDIR/usr/bin" "$APPDIR/usr/lib" -path '*/.real' -prune -o -type f -perm -u+x -print |
    while read -r f; do
        file -b "$f" | grep -q '^ELF.*\(executable\|pie executable\)' || continue
        case "$f" in "$GLIBC_DIR"/*) continue ;; esac
        mkdir -p "$(dirname "$f")/.real"
        mv "$f" "$(dirname "$f")/.real/"
        ln "$LAUNCHER" "$f"
        echo "launcher for ${f#"$APPDIR"/}"
    done

du -sh "$APPDIR"
echo "AppDir ready: $APPDIR"
