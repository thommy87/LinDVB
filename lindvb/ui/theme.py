# SPDX-License-Identifier: GPL-2.0-or-later
"""LinDVB player theme: a minimal dark look with a blue accent.

Design notes (from the ui-ux-pro-max guidance for media/streaming apps):
"Dark Mode (OLED) + Minimalism": near-black surfaces so the picture stands
out, one vivid accent used sparingly, text at 4.5:1 contrast or better,
visible keyboard focus on every control, tooltips on icon-only buttons,
at least 8 px between controls and short (150-200 ms) hover transitions.
GTK switches transitions off on its own when animations are disabled.
"""

ACCENT = "#119CFF"

# Colour schemes: dark (the default) and light; "system" follows the desktop.
SCHEMES = ("dark", "light", "system")
PALETTES = {
    "dark": {"lv_bg": "#0A0A0C", "lv_surface": "#121215", "lv_surface_2": "#1B1B20",
             "lv_surface_3": "#26262D", "lv_text": "#F2F2F5", "lv_text_dim": "#A3A3AD",
             "lv_rec": "#FF453A", "lv_line": "white"},
    "light": {"lv_bg": "#F4F4F7", "lv_surface": "#FFFFFF", "lv_surface_2": "#ECECF0",
              "lv_surface_3": "#E0E0E6", "lv_text": "#17171C", "lv_text_dim": "#5B5B66",
              "lv_rec": "#D70015", "lv_line": "black"},
}

# The OSD (programme info and channel number over the picture) has its own
# colours: by default those of the colour scheme, but it can be set apart
# (Preferences › General › Appearance), e.g. a light OSD on a dark window.
# Light: a translucent light grey with dark text and icons.
OSD_SCHEMES = ("auto", "light", "dark")
OSD_PALETTES = {
    "dark": {"lv_osd_bg": "#121215", "lv_osd_text": "#F2F2F5", "lv_osd_dim": "#A3A3AD",
             "lv_osd_line": "white", "lv_osd_hdr": "#f0d27a", "lv_osd_hdr_line": "#d7b24a"},
    "light": {"lv_osd_bg": "#E4E4E9", "lv_osd_text": "#17171C", "lv_osd_dim": "#45454F",
              "lv_osd_line": "black", "lv_osd_hdr": "#7A5A00", "lv_osd_hdr_line": "#A8821E"},
}

CSS_BODY = """

/* ---------- window & header ---------- */
window.lindvb { background: @lv_bg; color: @lv_text; }
window.lindvb headerbar {
  background: @lv_surface; color: @lv_text; min-height: 40px; padding: 2px 6px;
  box-shadow: none; border-bottom: 1px solid alpha(@lv_line, 0.06);
}
window.lindvb headerbar .title { font-weight: 600; }
window.lindvb headerbar .subtitle { color: @lv_text_dim; font-size: 0.85em; }
window.lindvb headerbar button {
  min-width: 32px; min-height: 32px; border-radius: 8px; color: @lv_text_dim;
  background: none; box-shadow: none; border: none;
  transition: background 150ms ease, color 150ms ease;
}
window.lindvb headerbar button:hover { background: alpha(@lv_line, 0.07); color: @lv_text; }
window.lindvb headerbar button:checked { background: alpha(@lv_accent, 0.18); color: @lv_accent; }
window.lindvb headerbar windowcontrols button { min-width: 28px; min-height: 28px; }

/* ---------- focus ring (keyboard only) ---------- */
window.lindvb button:focus-visible, window.lindvb scale:focus-visible,
window.lindvb entry:focus-within, window.lindvb dropdown > button:focus-visible {
  outline: 2px solid alpha(@lv_accent, 0.85); outline-offset: 1px;
}

/* ---------- sidebar / channel list ---------- */
.lv-sidebar { background: @lv_surface; border-right: 1px solid alpha(@lv_line, 0.06); }
.lv-sidebar .lv-heading { font-weight: 700; font-size: 1.05em; }
.lv-sidebar .lv-count { color: @lv_text_dim; font-size: 0.85em; font-feature-settings: "tnum"; }
.lv-sidebar entry, .lv-sidebar dropdown > button {
  background: @lv_surface_2; color: @lv_text; border-radius: 8px;
  border: 1px solid alpha(@lv_line, 0.06); box-shadow: none; min-height: 32px;
}
.lv-sidebar entry:focus-within { border-color: alpha(@lv_accent, 0.6); }
.lv-sidebar scrolledwindow, .lv-sidebar listview { background: transparent; }
.lv-sidebar listview > row {
  border-radius: 8px; margin: 1px 6px; padding: 6px 8px; color: @lv_text;
  transition: background 150ms ease;
}
.lv-sidebar listview > row:hover { background: alpha(@lv_line, 0.05); }
.lv-sidebar listview > row:selected { background: alpha(@lv_accent, 0.20); color: @lv_text; }
.lv-sidebar listview > row:selected .lv-num { color: @lv_accent; }
.lv-num { color: @lv_text_dim; font-feature-settings: "tnum"; font-size: 0.9em; }
.lv-chan-icon { color: @lv_text_dim; }
.lv-pip { border: 2px solid alpha(@lv_accent, 0.7); border-radius: 6px; background: black; box-shadow: 0 4px 16px rgba(0,0,0,0.6); }
.lv-pip-bar { background: alpha(black, 0.55); }
.lv-mosaic-tile { background: black; border-radius: 4px; }
.lv-mosaic-name { background: alpha(black, 0.6); padding: 2px 6px; border-radius: 4px; }
.lv-rec-thumb { border-radius: 4px; background: @lv_surface_2; }
progressbar.lv-rec-progress trough, progressbar.lv-rec-progress progress { min-height: 3px; min-width: 0; }
progressbar.lv-rec-progress { min-width: 0; }
progressbar.lv-rec-progress progress { background: @lv_accent; }
.lv-badge { color: @lv_text_dim; }
.lv-fav { color: #FFC83D; }
.lv-locked { opacity: 0.4; }
/* TV / Radio switch */
.lv-mode { background: @lv_surface_2; border-radius: 10px; padding: 3px;
           border: 1px solid alpha(@lv_line, 0.06); }
.lv-mode > button {
  min-height: 28px; border-radius: 7px; background: none; box-shadow: none; border: none;
  color: @lv_text_dim; font-weight: 600; transition: background 150ms ease, color 150ms ease;
}
.lv-mode > button:hover { color: @lv_text; background: alpha(@lv_line, 0.05); }
.lv-mode > button:checked { background: @lv_accent; color: @lv_on_accent; }
/* the numbered filter steps of the channel list */
.lv-sidebar menubutton.lv-step > button {
  background: @lv_surface_2; color: @lv_text; border-radius: 8px; box-shadow: none;
  border: 1px solid alpha(@lv_line, 0.06); min-height: 32px; padding: 0 8px;
}
.lv-step-num {
  min-width: 18px; min-height: 18px; border-radius: 9px; font-size: 0.8em; font-weight: 700;
  background: alpha(@lv_accent, 0.22); color: @lv_accent;
}
.lv-step-head { font-weight: 700; font-size: 0.9em; color: @lv_text_dim; margin: 8px 4px 2px; }
.lv-step-head.lv-step-first { margin-top: 2px; }
.lv-visualizer { background: black; }
paned.lv-paned > separator { background: transparent; min-width: 1px; }

/* ---------- video & overlays ---------- */
.video { background: black; }
.osd {
  background: alpha(@lv_osd_bg, 0.86); color: @lv_osd_text; border-radius: 14px;
  padding: 14px 18px; border: 1px solid alpha(@lv_osd_line, 0.08);
}
.osd .lv-osd-num {
  background: @lv_accent; color: @lv_on_accent; font-weight: 800; border-radius: 6px;
  padding: 1px 8px; font-feature-settings: "tnum";
}
.osd .title { font-size: 1.35em; font-weight: 700; }
.osd .lv-osd-now { font-size: 1.05em; }
.osd .lv-osd-time { color: @lv_osd_dim; font-feature-settings: "tnum"; }
.osd .lv-osd-next { color: @lv_osd_dim; }
.osd .lv-osd-meta { color: @lv_osd_dim; font-size: 0.85em; }
.osd .lv-osd-tag {
  color: @lv_osd_dim; font-size: 0.75em; font-weight: 600; border-radius: 4px;
  padding: 0 5px; border: 1px solid alpha(@lv_osd_line, 0.22);
}
.osd .lv-osd-tag.lv-current { color: @lv_osd_text; border-color: @lv_accent; }
/* technical row: source, resolution, picture format | sound, languages, subtitles */
.osd .lv-osd-tech { border-top: 1px solid alpha(@lv_osd_line, 0.10); padding-top: 7px; margin-top: 2px; }
.osd .lv-osd-src {
  color: @lv_osd_text; background: alpha(@lv_accent, 0.28); font-size: 0.78em; font-weight: 700;
  border-radius: 4px; padding: 0 6px;
}
.osd .lv-osd-res { border: 1.5px solid alpha(@lv_osd_text, 0.85); border-radius: 4px; padding: 0 5px; }
.osd .lv-osd-res-class { font-size: 0.78em; font-weight: 800; }
.osd .lv-osd-res-lines { font-size: 0.7em; font-weight: 600; color: @lv_osd_dim; font-feature-settings: "tnum"; }
.osd .lv-osd-ar { font-feature-settings: "tnum"; }
.osd .lv-osd-hdr {
  color: @lv_osd_hdr; font-size: 0.72em; font-weight: 700; border-radius: 4px; padding: 0 5px;
  border: 1px solid @lv_osd_hdr_line;
}
.osd .lv-osd-audio.lv-off { opacity: 0.55; }
.osd .lv-osd-layout { font-size: 0.75em; font-weight: 700; }
.osd .lv-osd-codec {
  color: @lv_osd_dim; font-size: 0.7em; font-weight: 600; font-family: monospace;
  border-radius: 4px; padding: 0 4px; border: 1px solid alpha(@lv_osd_line, 0.22);
}
.osd .lv-osd-audio.lv-current .lv-osd-codec { color: @lv_osd_text; border-color: @lv_accent; }
.osd .lv-osd-icon { color: @lv_osd_dim; }
.osd .lv-osd-left { font-size: 0.85em; }
.osd progressbar trough { min-height: 4px; border-radius: 2px; background: alpha(@lv_osd_line, 0.12); }
.osd progressbar progress { min-height: 4px; border-radius: 2px; background: @lv_accent; }
/* signal quality strip: empty = no signal, then red, orange, yellow, green */
.osd progressbar.lv-osd-quality trough { min-height: 3px; border-radius: 2px; background: alpha(@lv_osd_line, 0.10); }
.osd progressbar.lv-osd-quality progress { min-height: 3px; border-radius: 2px; border: none; background: transparent; }
.osd progressbar.lv-osd-quality.lv-q-bad progress { background: #e5484d; }
.osd progressbar.lv-osd-quality.lv-q-poor progress { background: #f5891f; }
.osd progressbar.lv-osd-quality.lv-q-fair progress { background: #f2cc0c; }
.osd progressbar.lv-osd-quality.lv-q-good progress { background: #3fbf5f; }
.osd-num {
  background: alpha(@lv_osd_bg, 0.86); color: @lv_osd_text; font-size: 2.2em; font-weight: 800;
  border-radius: 12px; padding: 6px 18px; border: 1px solid alpha(@lv_osd_line, 0.08);
  font-feature-settings: "tnum";
}
.lv-keycap {
  background: alpha(@lv_text, 0.08); border: 1px solid alpha(@lv_text, 0.22);
  border-bottom-width: 2px; border-radius: 5px; padding: 0 7px; min-width: 14px;
  font-size: 0.9em; font-feature-settings: "tnum";
}
.ttxsub { background: rgba(0,0,0,0.75); color: white; font-size: 1.5em; font-weight: bold;
          border-radius: 4px; padding: 2px 10px; }

/* ---------- bottom control bar ---------- */
.lv-controls {
  background: @lv_surface; border-top: 1px solid alpha(@lv_line, 0.06);
  padding: 8px 12px;
}
.lv-floating .lv-controls {
  background: alpha(@lv_surface, 0.90); border: 1px solid alpha(@lv_line, 0.08);
  border-radius: 14px; margin: 0 24px 20px 24px;
}
.lv-controls button, .lv-controls menubutton > button {
  min-width: 34px; min-height: 34px; padding: 0; border-radius: 8px;
  background: none; box-shadow: none; border: none; color: @lv_text_dim;
  transition: background 150ms ease, color 150ms ease;
}
.lv-controls button:hover, .lv-controls menubutton > button:hover {
  background: alpha(@lv_line, 0.07); color: @lv_text;
}
.lv-controls button:active, .lv-controls menubutton > button:active { background: alpha(@lv_line, 0.12); }
.lv-controls button:checked, .lv-controls menubutton > button:checked {
  background: alpha(@lv_accent, 0.18); color: @lv_accent;
}
.lv-controls button:disabled { color: alpha(@lv_text_dim, 0.4); }
.lv-controls button.lv-play {
  min-width: 52px; min-height: 34px; border-radius: 10px;
  background: @lv_accent; color: @lv_on_accent;
}
.lv-controls button.lv-play:hover { background: @lv_accent_hover; color: @lv_on_accent; }
.lv-controls button.lv-play:active { background: @lv_accent_active; }
.lv-controls button.lv-rec:hover { color: @lv_rec; }
.lv-controls button.lv-rec:checked { background: alpha(@lv_rec, 0.18); color: @lv_rec; }
.lv-time { color: @lv_text_dim; font-size: 0.9em; font-feature-settings: "tnum"; min-width: 52px; }
.lv-controls button.lv-live {
  min-width: 0; padding: 0 10px; min-height: 24px; border-radius: 12px;
  font-size: 0.78em; font-weight: 800; letter-spacing: 1px;
  background: alpha(@lv_line, 0.08); color: @lv_text_dim;
}
.lv-controls button.lv-live.lv-at-live { background: alpha(@lv_accent, 0.18); color: @lv_accent; }
.lv-controls button.lv-live:hover { background: alpha(@lv_accent, 0.28); color: @lv_text; }
.lv-sep { background: alpha(@lv_line, 0.08); min-width: 1px; margin: 8px 6px; }

/* sliders: slim track, accent fill, pill knob */
.lv-controls scale { padding: 10px 0; }
.lv-controls scale trough {
  min-height: 6px; border-radius: 3px; background: alpha(@lv_line, 0.10); border: none;
}
.lv-controls scale highlight {
  background: @lv_accent; border-radius: 3px; border: none; min-height: 6px; margin: 0;
}
.lv-controls scale slider {
  min-width: 6px; min-height: 16px; margin: -5px 0; border-radius: 3px;
  background: @lv_accent; border: none; box-shadow: 0 0 0 2px alpha(@lv_bg, 0.6);
  transition: min-width 150ms ease;
}
.lv-controls scale:hover slider { background: @lv_text; }
.lv-controls scale.lv-volume highlight { background: @lv_text; }
.lv-controls scale.lv-volume slider { background: @lv_text; }
.lv-controls scale:disabled trough { background: alpha(@lv_line, 0.05); }
.lv-controls scale:disabled slider { background: transparent; box-shadow: none; }

/* ---------- status strip ---------- */
.statusbar {
  background: @lv_bg; color: @lv_text_dim; padding: 3px 14px; font-size: 0.82em;
  font-feature-settings: "tnum";
}
.rec { color: @lv_rec; font-weight: bold; }
button.lv-rec-status { padding: 0 6px; min-height: 0; border-radius: 5px; }
button.lv-rec-status:hover { background: alpha(@lv_rec, 0.12); }
.lv-rec-row { padding: 4px 6px; border-radius: 6px; }
.lv-signal { color: @lv_text_dim; }

/* ---------- menus ---------- */
window.lindvb popover > contents { background: @lv_surface_2; border-radius: 12px; }
window.lindvb popover modelbutton:hover, window.lindvb popover modelbutton:selected {
  background: alpha(@lv_accent, 0.18);
}
/* radio entries (audio track, subtitles, visualizer): a plain dot in a column
   of its own, so labels start at the same place whether picked or not */
window.lindvb popover.menu modelbutton radio {
  margin-right: 8px; min-width: 16px; min-height: 16px; -gtk-icon-size: 22px;
  border-color: transparent; background: none; box-shadow: none;
}
window.lindvb popover.menu modelbutton radio:not(:checked) { opacity: 0; }
"""

# ---------- dialogs (channel editor, preferences, ...) ----------
# Applies to every window of the app, not just the main one.
CSS_BODY += """
.lv-dialog-pane { background: alpha(@lv_line, 0.02); }
.lv-section-title { font-weight: 700; }
expander.lv-section > title { padding: 6px 4px; border-radius: 8px; }
expander.lv-section > title:hover { background: alpha(@lv_line, 0.05); }
.lv-section-body { margin: 2px 6px 10px 22px; }
.lv-field-label { color: @lv_text_dim; }
.lv-hint { color: @lv_text_dim; font-size: 0.85em; }
/* a country's mark for a programme feature (S, AD, 字 ...) and age ratings
   (lindvb.descriptors.styles): a short text in a box */
.lv-mark { font-size: 0.8em; font-weight: 800; border: 1.5px solid currentColor; border-radius: 3px;
           padding: 0 3px; }
.lv-mark-round { border-radius: 7px; padding: 0 5px; }
.lv-mark-disc { border-radius: 999px; padding: 0 4px; }
.lv-mark-disc, .lv-mark-inverted { background: @lv_text; color: @lv_bg; border-color: @lv_text; }
.lv-osd-icon.lv-mark-disc, .lv-osd-icon.lv-mark-inverted { background: @lv_osd_text; color: @lv_osd_bg;
                                                         border-color: @lv_osd_text; }
.lv-mark-text { border: none; font-weight: 400; font-style: italic; font-size: 0.9em; padding: 0; }
/* as high as the symbols beside them: 18 px in the OSD, 16 px in the guide */
.lv-osd-icon.lv-mark { font-size: 11px; min-height: 15px; }
.epg-chip .lv-mark { font-size: 10px; min-height: 13px; }
.lv-rating { font-weight: 800; }
.lv-rating-coloured { color: white; border-radius: 4px; padding: 0 6px; }
/* add channels: the channels of the frequency against the channel list */
columnview.tune-result cell.tune-same { background-color: alpha(#b4b4b4, 0.30); }
columnview.tune-result cell.tune-new { background-color: alpha(#2ec27e, 0.32); }
columnview.tune-result cell.tune-changed { background-color: alpha(#ff8c1a, 0.36); }
columnview.tune-result cell.tune-gone { background-color: alpha(#e01b24, 0.32); }
.lv-toolstrip {
  background: alpha(@lv_line, 0.03); border-left: 1px solid alpha(@lv_line, 0.06);
  padding: 8px 6px;
}
.lv-toolstrip button {
  min-width: 34px; min-height: 34px; padding: 0; border-radius: 8px;
  background: none; box-shadow: none; border: none;
}
.lv-toolstrip button:hover { background: alpha(@lv_line, 0.08); }
.lv-toolstrip button.lv-primary { background: @lv_accent; color: @lv_on_accent; }
.lv-toolstrip button.lv-primary:hover { background: @lv_accent_hover; }
.lv-toolstrip button.lv-danger:hover { background: alpha(@lv_rec, 0.18); color: @lv_rec; }
/* channel editor: where a dragged channel lands in the favourites list */
.lv-fav-list row .lv-drop-before { box-shadow: inset 0 2px @lv_accent; }
.lv-fav-list row .lv-drop-after { box-shadow: inset 0 -2px @lv_accent; }
.lv-toolstrip separator { margin: 6px 4px; background: alpha(@lv_line, 0.08); }
.lv-group {
  background: alpha(@lv_line, 0.04); border: 1px solid alpha(@lv_line, 0.06);
  border-radius: 12px; padding: 4px 14px;
}
.lv-group > .lv-row { padding: 8px 0; }
.lv-group > .lv-row + .lv-row { border-top: 1px solid alpha(@lv_line, 0.06); }
/* preferences: a section that holds one kind of tuners (hardware, SAT>IP) */
.lv-tuner-section {
  background: alpha(black, 0.22); border: 1px solid alpha(@lv_line, 0.05);
  border-radius: 14px; padding: 12px;
}
.lv-page-title { font-size: 1.25em; font-weight: 700; }
stacksidebar.lv-nav { background: alpha(@lv_line, 0.02); }
stacksidebar.lv-nav row { padding: 8px 12px; border-radius: 8px; margin: 1px 6px; }
"""

# Darker than the page in the light scheme too, but only a little.
_LIGHT_DIALOGS = """
.lv-tuner-section { background: alpha(black, 0.05); }
"""



def theme_css(scheme="dark", osd=None):
    """The player's CSS in the colour scheme "dark" or "light"; the OSD in
    its own scheme `osd` ("dark" or "light"), by default the same one."""
    scheme = "light" if scheme == "light" else "dark"
    osd = scheme if osd is None else ("light" if osd == "light" else "dark")
    pal = dict(PALETTES[scheme], **OSD_PALETTES[osd])
    defs = "".join(f"@define-color {k} {v};\n" for k, v in pal.items())
    return defs + CSS_BODY + (_LIGHT_DIALOGS if scheme == "light" else "")


CSS = theme_css("dark")


PORTAL = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
          "org.freedesktop.portal.Settings")
APPEARANCE = ("org.freedesktop.appearance", "color-scheme")


def portal_scheme(timeout_ms=1000):
    """"dark" or "light" as the desktop portal reports the user's choice
    (GNOME, KDE Plasma and others, also inside a sandbox), or None: no
    portal, or no preference."""
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        try:
            v = bus.call_sync(*PORTAL, "ReadOne", GLib.Variant("(ss)", APPEARANCE),
                              GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, timeout_ms, None)
            value = v.unpack()[0]
        except GLib.Error as e:
            # portals before version 2 only have Read (a variant in a variant);
            # anything else (a time-out, no portal) would only fail again
            if Gio.DBusError.get_remote_error(e) != "org.freedesktop.DBus.Error.UnknownMethod":
                raise
            v = bus.call_sync(*PORTAL, "Read", GLib.Variant("(ss)", APPEARANCE),
                              GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, timeout_ms, None)
            value = v.unpack()[0]
        return portal_value_scheme(value)
    except Exception:          # noqa: BLE001 - no session bus or no portal
        return None


def portal_value_scheme(value):
    """The portal's color-scheme value (1 dark, 2 light, 0 no preference)."""
    while isinstance(value, (tuple, list)) and len(value) == 1:
        value = value[0]
    return {1: "dark", 2: "light"}.get(value) if isinstance(value, int) else None


def system_scheme():
    """"light" or "dark" from the desktop: the desktop portal's colour
    scheme, else GNOME's, else the GTK theme name; "dark" when nothing says
    otherwise."""
    return portal_scheme() or _gnome_scheme() or "dark"


def _gnome_interface():
    """GNOME's org.gnome.desktop.interface settings and their keys, or (None, ())."""
    try:
        from gi.repository import Gio
        src = Gio.SettingsSchemaSource.get_default()
        if src is None or src.lookup("org.gnome.desktop.interface", True) is None:
            return None, ()
        gs = Gio.Settings.new("org.gnome.desktop.interface")
        return gs, gs.props.settings_schema.list_keys()
    except Exception:          # noqa: BLE001 - no GNOME settings
        return None, ()


def _gnome_scheme():
    """GNOME's colour scheme setting, else the GTK theme's; None when
    neither says."""
    gs, keys = _gnome_interface()
    v = gs.get_string("color-scheme") if "color-scheme" in keys else ""
    if v == "prefer-dark":
        return "dark"
    if v in ("prefer-light", "default"):
        name = gs.get_string("gtk-theme") if "gtk-theme" in keys else ""
        return "dark" if "dark" in name.lower() else "light"
    return _gtk_theme_scheme()


def _gtk_theme_scheme():
    """"dark" for a dark GTK theme, else None."""
    try:
        from gi.repository import Gtk
        name = Gtk.Settings.get_default().get_property("gtk-theme-name") or ""
        if name.lower().endswith("-dark") or ":dark" in name.lower():
            return "dark"
    except Exception:          # noqa: BLE001
        pass
    return None


def resolve_scheme(settings):
    mode = settings.get("theme", "dark")
    if mode == "system":
        return system_scheme()
    return "light" if mode == "light" else "dark"


def resolve_osd_scheme(settings, scheme=None):
    """"light" or "dark" for the OSD: the setting "osd_theme", or with
    "auto" (the default) the window's colour scheme `scheme`."""
    mode = settings.get("osd_theme", "auto")
    if mode in ("light", "dark"):
        return mode
    return scheme or resolve_scheme(settings)


_theme_provider = None


def apply_theme(settings_or_scheme):
    """Install or replace the player's CSS in the chosen colour scheme."""
    global _theme_provider
    from gi.repository import Gdk, Gtk
    if isinstance(settings_or_scheme, str):
        scheme = osd = settings_or_scheme
    else:
        scheme = resolve_scheme(settings_or_scheme)
        osd = resolve_osd_scheme(settings_or_scheme, scheme)
    Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme",
                                            scheme != "light")
    css = theme_css(scheme, osd)
    if _theme_provider is None:
        _theme_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), _theme_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    if hasattr(_theme_provider, "load_from_string"):
        _theme_provider.load_from_string(css)
    else:
        _theme_provider.load_from_data(css.encode())
    return scheme


# ---------- accent colour ----------------------------------------------------
# The accent is kept in its own style provider so it can be swapped at run
# time. Besides the LinDVB colour names it overrides the theme's accent, so
# stock widgets (selected rows, switches, focus rings...) in every window use
# it too; without that Ubuntu's Yaru theme shows its orange accent in dialogs.

ACCENT_MODES = ("default", "system", "custom")

# GNOME 47+ "accent-color" names, with libadwaita's colours.
_GNOME_ACCENTS = {
    "blue": "#3584E4", "teal": "#2190A4", "green": "#3A944A", "yellow": "#C88800",
    "orange": "#ED5B00", "red": "#E62D42", "pink": "#D56199", "purple": "#9141AC",
    "slate": "#6F8396",
}
# Ubuntu's Yaru colour variants (theme name "Yaru-<variant>[-dark]").
_YARU_ACCENTS = {
    "": "#E95420", "bark": "#787859", "sage": "#657B69", "olive": "#4B8501",
    "viridian": "#03875B", "prussiangreen": "#308280", "blue": "#0073E5",
    "purple": "#7764D8", "magenta": "#B34CB3", "red": "#DA3450",
}


def parse_hex(color):
    """'#RRGGBB' (or 'RRGGBB', '#RGB') -> (r, g, b) ints, or None."""
    c = str(color or "").strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return None
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def to_hex(rgb):
    return "#%02X%02X%02X" % tuple(max(0, min(255, round(v))) for v in rgb)


def _mix(rgb, other, t):
    return tuple(a + (b - a) * t for a, b in zip(rgb, other))


def _luminance(rgb):
    def lin(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def on_accent(rgb):
    """Text colour for labels drawn on the accent: near black or white."""
    lum = _luminance(rgb)
    dark = (lum + 0.05) / (_luminance((10, 10, 12)) + 0.05)
    light = 1.05 / (lum + 0.05)
    return "#0A0A0C" if dark >= light else "#FFFFFF"


def yaru_accent(theme_name):
    """Accent of an Ubuntu Yaru theme name, or None if it isn't Yaru."""
    name = (theme_name or "").lower()
    if not name.startswith("yaru"):
        return None
    parts = [p for p in name.split("-")[1:] if p not in ("dark", "light")]
    return _YARU_ACCENTS.get(parts[0] if parts else "", _YARU_ACCENTS[""])


def system_accent():
    """Best guess at the desktop's accent colour as '#RRGGBB', or None."""
    try:
        from gi.repository import Gtk
        theme = Gtk.Settings.get_default().get_property("gtk-theme-name")
    except Exception:  # noqa: BLE001 - no display or no GTK
        theme = None
    yaru = yaru_accent(theme)
    if yaru:
        return yaru
    try:
        from gi.repository import Gio
        src = Gio.SettingsSchemaSource.get_default()
        schema = src.lookup("org.gnome.desktop.interface", True) if src else None
        if schema and schema.has_key("accent-color"):
            name = Gio.Settings.new("org.gnome.desktop.interface").get_string("accent-color")
            if name in _GNOME_ACCENTS:
                return _GNOME_ACCENTS[name]
    except Exception:  # noqa: BLE001
        pass
    try:  # whatever the GTK theme itself calls its accent
        from gi.repository import Gtk
        ctx = Gtk.Label().get_style_context()
        for name in ("accent_bg_color", "theme_selected_bg_color", "selected_bg_color"):
            ok, rgba = ctx.lookup_color(name)
            if ok:
                return to_hex((rgba.red * 255, rgba.green * 255, rgba.blue * 255))
    except Exception:  # noqa: BLE001
        pass
    return None


def resolve_accent(settings):
    """The accent '#RRGGBB' for the user's settings."""
    mode = settings.get("accent_mode", "default")
    if mode == "custom" and parse_hex(settings.get("accent_custom")):
        return to_hex(parse_hex(settings["accent_custom"]))
    if mode == "system":
        return system_accent() or ACCENT
    return ACCENT


def accent_css(color, override_theme=True):
    """CSS defining the LinDVB accent colours (and, by default, the theme's)."""
    rgb = parse_hex(color) or parse_hex(ACCENT)
    acc = to_hex(rgb)
    hover = to_hex(_mix(rgb, (255, 255, 255), 0.18))
    active = to_hex(_mix(rgb, (0, 0, 0), 0.15))
    fg = on_accent(rgb)
    css = f"""
@define-color lv_accent {acc};
@define-color lv_accent_hover {hover};
@define-color lv_accent_active {active};
@define-color lv_on_accent {fg};
"""
    if not override_theme:
        return css
    return css + f"""
@define-color accent_color {acc};
@define-color accent_bg_color {acc};
@define-color accent_fg_color {fg};
@define-color theme_selected_bg_color {acc};
@define-color theme_selected_fg_color {fg};
@define-color selected_bg_color {acc};
@define-color selected_fg_color {fg};

row:selected, columnview > listview > row:selected, listview > row:selected,
gridview > child:selected, treeview.view:selected, calendar > grid > label.day-number:selected {{
  background-color: alpha(@lv_accent, 0.32); color: @lv_text;
}}
row:selected:hover, listview > row:selected:hover {{ background-color: alpha(@lv_accent, 0.40); }}
*:focus-visible {{ outline-color: alpha(@lv_accent, 0.80); }}
entry:focus-within, spinbutton:focus-within, searchbar entry:focus-within,
dropdown > button:focus-visible, textview:focus-within {{
  outline-color: alpha(@lv_accent, 0.80); border-color: alpha(@lv_accent, 0.80);
}}
selection, entry selection, text selection, label selection {{
  background-color: alpha(@lv_accent, 0.45);
}}
switch:checked {{ background-color: @lv_accent; border-color: @lv_accent; }}
switch:checked > slider {{ border-color: @lv_accent; }}
check:checked, check:indeterminate, radio:checked, radio:indeterminate {{
  background-color: @lv_accent; border-color: @lv_accent; color: @lv_on_accent;
}}
popover.menu modelbutton radio:checked {{
  background: none; border-color: transparent; color: inherit;
}}
button.suggested-action, button.suggested-action:checked {{
  background-color: @lv_accent; background-image: none; color: @lv_on_accent;
  border-color: @lv_accent_active;
}}
button.suggested-action:hover {{ background-color: @lv_accent_hover; }}
button.suggested-action:active {{ background-color: @lv_accent_active; }}
scale > trough > highlight, progressbar > trough > progress,
levelbar > trough > block.filled {{ background-color: @lv_accent; border-color: @lv_accent; }}
notebook > header > tabs > tab:checked {{ box-shadow: inset 0 -3px @lv_accent; }}
link, button.link {{ color: @lv_accent; }}
popover modelbutton:selected, popover modelbutton:hover {{
  background-color: alpha(@lv_accent, 0.18);
}}
"""


_provider = None


def apply_accent(settings_or_color):
    """Install or replace the accent provider for the whole display."""
    global _provider
    from gi.repository import Gdk, Gtk
    if isinstance(settings_or_color, str):
        color, override = settings_or_color, True
    else:
        s = settings_or_color
        override = s.get("accent_mode", "default") != "system"
        if _provider is not None and not override:
            # Look up the theme's own accent without our override in place.
            Gtk.StyleContext.remove_provider_for_display(Gdk.Display.get_default(), _provider)
            _provider = None
        color = resolve_accent(s)
    css = accent_css(color, override_theme=override)
    if _provider is None:
        _provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), _provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    if hasattr(_provider, "load_from_string"):
        _provider.load_from_string(css)
    else:
        _provider.load_from_data(css.encode())
    return color


# -- sizes set in the preferences (OSD, subtitles) ------------------------------------

OSD_WIDTH = 420           # px of the OSD box at 100 %
_display_provider = None


def _clamp_percent(value, lo=50, hi=300):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return 100


def display_css(settings):
    """CSS for the OSD size and the subtitle font from the preferences."""
    osd = _clamp_percent(settings.get("osd_scale", 100)) / 100
    sub = _clamp_percent(settings.get("subtitle_scale", 100)) / 100
    family = str(settings.get("subtitle_font") or "").replace('"', "").replace("\\", "").strip()
    css = (f".osd, .osd-num {{ font-size: {osd:.2f}em; }}\n"
           f".ttxsub {{ font-size: {1.5 * sub:.2f}em; }}\n")
    if family:
        css += f'.ttxsub {{ font-family: "{family}"; }}\n'
    return css


def apply_display(settings):
    """Install or replace the provider for the OSD and subtitle sizes."""
    global _display_provider
    from gi.repository import Gdk, Gtk
    css = display_css(settings)
    if _display_provider is None:
        _display_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), _display_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
    if hasattr(_display_provider, "load_from_string"):
        _display_provider.load_from_string(css)
    else:
        _display_provider.load_from_data(css.encode())
