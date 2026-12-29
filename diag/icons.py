import os, sys, glob
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib
for k in ("XDG_DATA_DIRS","GDK_PIXBUF_MODULE_FILE","GDK_PIXBUF_MODULEDIR","GTK_PATH","LD_LIBRARY_PATH","GSK_RENDERER","XDG_DATA_HOME","GTK_THEME"):
    print(k, "=", os.environ.get(k))
print("GTK", Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version())
print("GdkPixbuf", GdkPixbuf.PIXBUF_VERSION)
mf = os.environ.get("GDK_PIXBUF_MODULE_FILE")
if mf and os.path.exists(mf):
    print(open(mf).read()[:3000])
else:
    print("module file missing")
for f in GdkPixbuf.Pixbuf.get_formats():
    print("format", f.get_name(), f.get_mime_types())
Gtk.init()
theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
print("theme", theme.get_theme_name(), theme.get_search_path())
for name in ("media-playback-start-symbolic", "go-next-symbolic", "emblem-system-symbolic", "starred-symbolic"):
    p = theme.lookup_icon(name, None, 16, 1, Gtk.TextDirection.NONE, 0)
    f = p.get_file()
    path = f.get_path() if f else None
    print(name, theme.has_icon(name), p.get_icon_name(), path)
    if path:
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_size(path, 16, 16)
            print("  pixbuf ok", pb.get_width())
        except Exception as e:
            print("  pixbuf FAIL", e)
# render through GTK
win = Gtk.Window()
img = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
img.set_pixel_size(64)
win.set_child(img); win.present()
ctx = GLib.MainContext.default()
import time
t=time.monotonic()
while time.monotonic()-t<2: ctx.iteration(False); time.sleep(0.01)
paint = Gtk.WidgetPaintable.new(img)
snap = Gtk.Snapshot()
paint.snapshot(snap, 64, 64)
node = snap.to_node()
print("node", node)
if node:
    r = win.get_renderer()
    tex = r.render_texture(node, None)
    data = tex.save_to_png_bytes().get_data()
    open(sys.argv[1] if len(sys.argv)>1 else "/tmp/icon.png","wb").write(data)
    # count non-transparent pixels
    dl = Gdk.TextureDownloader.new(tex); dl.set_format(Gdk.MemoryFormat.R8G8B8A8)
    b, stride = dl.download_bytes(); raw=b.get_data()
    print("nontransparent pixels", sum(1 for i in range(3, len(raw), 4) if raw[i]>0))
