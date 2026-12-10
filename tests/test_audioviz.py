"""Tests for the audio analysis and the drawn radio visualisations (no GTK)."""

import math
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb.audioviz import (AudioAnalysis, Smoother, analyse_samples, log_bands,  # noqa: E402
                             parse_spectrum)


def _sine(freq=1000, amp=0.5, rate=48000, frames=1024, channels=2):
    vals = []
    for i in range(frames):
        v = amp * math.sin(2 * math.pi * freq * i / rate)
        vals += [v] * channels
    return vals


def test_parse_spectrum_message():
    text = ("spectrum, endtime=(guint64)50000000, timestamp=(guint64)0, "
            "magnitude=(float){ -60, -59.5, -12.25 };")
    assert parse_spectrum(text) == [-60.0, -59.5, -12.25]
    assert parse_spectrum("spectrum, timestamp=(guint64)0;") == []


def test_log_bands_take_the_loudest_bin():
    mags = [-80.0] * 256
    mags[10] = -6.0                      # 10 * 93.75 Hz ~ 940 Hz
    bands = log_bands(mags, 48000, n=48)
    assert len(bands) == 48
    assert max(bands) == -6.0
    loud = bands.index(-6.0)
    assert 0 < loud < 47


@pytest.mark.parametrize("fmt,code,scale", [("F32LE", "f", 1), ("S16LE", "h", 32767)])
def test_analyse_samples_levels(fmt, code, scale):
    vals = _sine(amp=0.5)
    if code == "h":
        vals = [int(v * scale) for v in vals]
    data = struct.pack(f"<{len(vals)}{code}", *vals)
    rms, peak, wave = analyse_samples(data, fmt, 2)
    assert rms[0] == pytest.approx(0.5 / math.sqrt(2), rel=0.05)
    assert peak[0] == pytest.approx(0.5, rel=0.05)
    assert wave and max(wave) == pytest.approx(0.5, rel=0.05)


def test_analyse_unknown_format():
    assert analyse_samples(b"\0" * 64, "U8", 2) is None


def test_smoother_rises_and_falls():
    an = AudioAnalysis()
    sm = Smoother()
    data = struct.pack("<2048f", *_sine())
    an.feed_buffer(data, "F32LE", 2, 48000)
    an.feed_spectrum([-10.0] * 256)
    f = sm.update(an, now=an.stamp)
    assert max(f.bands) > 0.8 and not f.silent
    for k in range(1, 30):                       # audio stops: everything falls back
        f = sm.update(an, now=an.stamp + k * 0.1)
    assert max(f.bands) < 0.1 and f.silent
    assert f.vu[0] < -40


def test_styles_draw():
    cairo = pytest.importorskip("cairo")
    from lindvb.visuals import STYLES
    an = AudioAnalysis()
    an.feed_buffer(struct.pack("<2048f", *_sine()), "F32LE", 2, 48000)
    an.feed_spectrum([-20.0 - k * 0.2 for k in range(256)])
    sm = Smoother()
    for style_cls in STYLES:
        style = style_cls()
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 180)
        cr = cairo.Context(surf)
        for k in range(5):
            frame = sm.update(an, now=an.stamp + k / 30)
            frame.caption = "Radio Test"
            style.draw(cr, 320, 180, frame)
        assert style.id and style.label


@pytest.mark.parametrize("style_id", ["supernova", "sunset", "aurora"])
def test_scenes_follow_the_music_without_opengl(style_id):
    """With "Draw on the graphics card" off the scenes are drawn with cairo:
    they must move with the music, not stand still as in silence."""
    cairo = pytest.importorskip("cairo")
    from lindvb.visuals import style_by_id

    def picture(loud):
        an, sm, style = AudioAnalysis(), Smoother(), style_by_id(style_id)()
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 160, 90)
        for k in range(90):                     # three seconds at 30 fps
            now = 1000.0 + k / 30
            if loud:
                amp = 0.8 if k % 8 < 2 else 0.3
                an.feed_buffer(struct.pack("<2048f", *_sine(freq=80, amp=amp)), "F32LE", 2, 48000)
                an.feed_spectrum([(-10.0 if k % 8 < 2 else -25.0) - j * 0.1 for j in range(256)])
                an.stamp = now
            style.draw(cairo.Context(surf), 160, 90, sm.update(an, now=now))
        return bytes(surf.get_data())

    music, silence = picture(True), picture(False)
    diff = sum(abs(x - y) for x, y in zip(music, silence)) / len(music)
    assert diff > 5, diff


def test_every_builtin_style_has_a_gpu_renderer():
    pytest.importorskip("cairo")
    from lindvb.ui.gpuvisuals import renderer_class
    from lindvb.visuals import STYLES
    for style_cls in STYLES:
        assert renderer_class(style_cls()) is not None, style_cls.id

    class PluginStyle(STYLES[0]):          # subclasses (plugins) are drawn with cairo
        pass
    assert renderer_class(PluginStyle()) is None


def _goom_pcm(k, loud):
    amp = 24000 if loud else 3000
    return [int(amp * math.sin(i * 0.07 + k) * math.sin(i * 0.011)) for i in range(512)]


def test_goom_core_follows_the_original():
    from lindvb.goom import STEP_RATE, VH, GoomCore
    core = GoomCore(width=356, seed=3)
    assert (core.w, core.h) == (356, VH) and STEP_RATE == 30
    modes, gooms, fields = set(), 0, 0
    for k in range(int(STEP_RATE) * 60):               # a minute of GOOM frames
        loud = k % 20 < 2                           # a beat every 2/3 s
        fr = core.update(_goom_pcm(k, loud), _goom_pcm(k + 1, loud))
        assert 0.0 <= fr.blend <= 1.0 and 0.0 <= fr.freeze_blend <= 1.0
        gooms += fr.goom
        if fr.new_field is not None:
            fields += 1
            modes.add(fr.new_field.mode)
            mx, my = fr.new_field.middle
            assert 0.0 <= mx <= 1.0 and 0.0 <= my <= 1.0
        for pts, colour in fr.lines:
            assert len(pts) == 512 and all(0 <= c <= 255 for c in colour)
        for x0, y0, x1, y1, colour in fr.stars:
            assert len(colour) == 3
        if fr.ifs is not None:
            sims, depth, colour, incr = fr.ifs
            assert 2 <= len(sims) <= 5 and depth >= 1 and incr >= 1
        if fr.tentacles is not None:
            grids = fr.tentacles[0]
            assert len(grids) == 6
            assert all(len(g.y) == g.defx * g.defz for g in grids)
    assert gooms >= 10 and fields >= 5 and len(modes) >= 3


def test_goom_core_is_deterministic_with_a_seed():
    from lindvb.goom import GoomCore
    a, b = GoomCore(320, seed=7), GoomCore(320, seed=7)
    for k in range(200):
        d = _goom_pcm(k, k % 15 == 0)
        fa, fb = a.update(d, d), b.update(d, d)
        assert fa.blend == fb.blend and fa.stars == fb.stars and fa.lines == fb.lines


def test_goom_hd_steps_at_goom_rate():
    from lindvb.visuals import GoomHD
    an = AudioAnalysis()
    sm = Smoother()
    style = GoomHD(seed=3)
    steps = 0
    for k in range(120):                            # 2 s at 60 fps
        an.feed_buffer(struct.pack("<2048f", *_sine(amp=0.4)), "F32LE", 2, 48000)
        an.stamp = now = 1000.0 + k / 60
        steps += len(style.steps(sm.update(an, now=now), 2560, 1440))
    assert 55 <= steps <= 62                        # 30 GOOM frames a second
    assert style.core.w == round(200 * 2560 / 1440) and style.core.h == 200


def test_pcm_block():
    from lindvb.audioviz import pcm_block
    vals = []
    for i in range(600):
        vals += [i / 1000, -i / 1000]
    left, right = pcm_block(struct.pack(f"<{len(vals)}f", *vals), "F32LE", 2)
    assert len(left) == len(right) == 512
    assert left[10] == pytest.approx(0.01) and right[10] == pytest.approx(-0.01)
    left, right = pcm_block(struct.pack("<4h", 16384, -16384, 0, 0), "S16LE", 2)
    assert left[0] == pytest.approx(0.5) and right[0] == pytest.approx(-0.5)


def _frames(n, amp, spectrum_db):
    an, sm = AudioAnalysis(), Smoother()
    for k in range(n):
        an.feed_buffer(struct.pack("<2048f", *_sine(freq=80, amp=amp)), "F32LE", 2, 48000)
        an.feed_spectrum([spectrum_db - j * 0.1 for j in range(256)])
        an.stamp = now = 1000.0 + k / 60
        yield sm.update(an, now=now)


def test_light_ribbons_follow_the_music():
    from lindvb.visuals import LightRibbons
    quiet, loud = LightRibbons(), LightRibbons()
    for f in _frames(60, 0.01, -78.0):
        rq = quiet.params(f, 1080)
    for f in _frames(60, 0.6, -15.0):
        rl = loud.params(f, 1080)
    assert len(rl) == len(LightRibbons.RIBBONS)
    for q, lo in zip(rq, rl):
        assert lo[1] > q[1] and lo[4] > q[4]          # louder: higher waves, wider ribbons
    assert max(loud.spectrum.values) > 0.5 > max(quiet.spectrum.values)
    assert all(0.0 <= loud.spec_at(u / 10) <= 1.0 for u in range(11))


def test_pulsar_bursts_with_the_music():
    from lindvb.visuals import Pulsar
    style = Pulsar()
    for f in _frames(120, 0.6, -15.0):
        p = style.params(f, 1920, 1080)
        dust = style.step(f, p["r0"], 1080)
    assert dust and len(style.parts) <= Pulsar.MAX
    assert len(p["layers"]) == 5 and len(p["orbits"]) == 3
    assert 0.1 * 1080 < p["r0"] < 0.25 * 1080
    for turn, gain, alpha, sharp, col in p["layers"]:
        assert gain > 0 and 0 < alpha <= 1 and len(col) == 3
    assert all(0.0 <= style.spec_at(a / 16) <= 1.0 for a in range(-16, 33))


def test_painted_scenes_move_only_with_the_music():
    from lindvb.visuals import AuroraBorealis, OccasusSolis, Supernova
    for cls in (Supernova, OccasusSolis, AuroraBorealis):
        quiet, loud = cls(), cls()
        for f in _frames(120, 0.0, -90.0):
            pq = quiet.params(f)
        for f in _frames(120, 0.6, -15.0):
            pl = loud.params(f)
        assert pl[5] > pq[5]                       # louder: more energy ...
        assert pq[0] == 0.0 and quiet.motion == 0.0   # silence: nothing moves at all
        assert 0.0 < pl[0] < 2 * 0.6               # music: it drifts, slowly
        assert loud.motion > 1.0
        assert len(loud.spectrum.values) == 48 and max(loud.spectrum.values) <= 1.0


def test_scene_shaders_declare_what_the_renderer_sets():
    pytest.importorskip("cairo")
    from lindvb.ui.gpuvisuals import SceneRenderer
    for shader in SceneRenderer.SHADERS.values():
        for name in ("u_t", "u_clock", "u_unit", "u_pulse", "u_energy", "u_spec"):
            assert f" {name}" in shader, name


def test_supernova_veils_take_their_strength_from_the_music_at_birth():
    from lindvb.visuals import Supernova
    quiet, loud = Supernova(), Supernova()
    for f in _frames(600, 0.01, -78.0):
        quiet.params(f)
    for f in _frames(600, 0.6, -15.0):
        loud.params(f)
    assert len(loud.veils) == Supernova.VEILS and all(0.0 <= h <= 1.0 for h in loud.hues)
    assert min(loud.veils) > max(quiet.veils)
    before, flow = list(loud.veils), loud.flow
    for f in _frames(1, 0.0, -90.0):            # a single quiet frame changes no living veil
        loud.params(f)
    assert loud.flow >= flow and sum(a != b for a, b in zip(before, loud.veils)) <= 1


def test_aurora_mountains_scroll_left_and_grow_from_the_music():
    from lindvb.visuals import AuroraBorealis
    style = AuroraBorealis(seed=5)
    first = list(style.ridge)
    for f in _frames(600, 0.6, -15.0):              # 10 s
        style.params(f)
    assert len(style.ridge) == AuroraBorealis.RIDGE
    assert 0.0 <= style.scroll < 1.0 and style.world > 5
    shifted = int(style.world)
    assert style.ridge[:AuroraBorealis.RIDGE - shifted] == first[shifted:]   # moved to the left
    assert all(0.02 <= h <= 0.26 for h in style.ridge)


def test_supernova_burns_out_when_the_music_stops():
    pytest.importorskip("cairo")
    from lindvb.visuals import Supernova
    from lindvb.ui.gpuvisuals import SUPERNOVA
    style = Supernova()
    for f in _frames(300, 0.6, -15.0):
        style.params(f)
    assert style.presence == 1.0
    for f in _frames(660, 0.0, -90.0):               # 11 s of silence: burnt out
        style.params(f)
    assert style.presence == 0.0
    assert "u_presence" in SUPERNOVA and "u_wall" in SUPERNOVA    # the flash and the lone star


def test_aurora_fades_away_when_the_music_stops():
    from lindvb.visuals import AuroraBorealis
    style = AuroraBorealis(seed=3)
    for f in _frames(300, 0.6, -15.0):               # 5 s of music
        style.params(f)
    assert style.presence == 1.0
    for f in _frames(300, 0.0, -90.0):               # 5 s of silence: fading ...
        style.params(f)
    assert 0.0 < style.presence < 0.6
    for f in _frames(300, 0.0, -90.0):               # ... and gone
        style.params(f)
    assert style.presence == 0.0


def test_sun_sets_when_the_music_stops():
    from lindvb.visuals import OccasusSolis
    style = OccasusSolis(seed=1)
    for f in _frames(300, 0.6, -15.0):
        style.params(f)
    assert style.sun == OccasusSolis.SUN
    for f in _frames(600, 0.0, -90.0):               # 10 s of silence
        style.params(f)
    assert style.presence == 0.0 and style.sun[1] > 1.05     # below the bottom edge


def test_sunset_clouds_drift_right_and_grow_from_the_music():
    from lindvb.visuals import OccasusSolis
    quiet, loud = OccasusSolis(seed=2), OccasusSolis(seed=2)
    for f in _frames(1800, 0.01, -78.0):            # 30 s
        quiet.params(f)
    for f in _frames(1800, 0.6, -15.0):
        loud.params(f)
    assert len(loud.clouds) == OccasusSolis.COLUMNS + 8 and 0.0 <= loud.cfrac < 1.0
    assert loud.drift > 0.5 > 0.05 > quiet.drift      # music: over half a screen in 30 s; silence: still
    assert sum(loud.clouds[:16]) > sum(quiet.clouds[:16])   # newest (left) columns: louder, cloudier


@pytest.mark.parametrize("style_id", ["resonance", "kaleidoscope", "tiles", "wave", "raywreath", "mandala"])
def test_new_styles_follow_the_music_and_rest_in_silence(style_id):
    """Resonance, kaleidoscope, tile flight, wave, ray wreath and mandala
    move with the music and stand still in silence."""
    cairo = pytest.importorskip("cairo")
    from lindvb.visuals import style_by_id

    def pictures(loud):
        an, sm, style = AudioAnalysis(), Smoother(), style_by_id(style_id)()
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 160, 90)
        out = []
        for k in range(60):
            now = 1000.0 + k / 30
            if loud:
                amp = 0.8 if k % 8 < 2 else 0.3
                an.feed_buffer(struct.pack("<2048f", *_sine(freq=80, amp=amp)), "F32LE", 2, 48000)
                an.feed_spectrum([(-10.0 if k % 8 < 2 else -25.0) - j * 0.1 for j in range(256)])
                an.stamp = now
            style.draw(cairo.Context(surf), 160, 90, sm.update(an, now=now))
            if k in (50, 59):
                out.append(bytes(surf.get_data()))
        return out

    def diff(a, b):
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)

    music, silence = pictures(True), pictures(False)
    assert diff(music[1], silence[1]) > 3
    assert diff(music[0], music[1]) > 0.5        # it moves
    assert diff(silence[0], silence[1]) == 0     # and stands still in silence


def test_clock_hands_can_move_to_the_front_layer():
    """With hands_in_front the clocks leave their hands out, and draw_front
    draws only the hands on a transparent layer."""
    import cairo

    from lindvb import visuals
    from lindvb.audioviz import Frame

    w, h = 320, 200
    for cls in (visuals.StationClock, visuals.WorldClock):
        def centre(front):
            st = cls(clock=lambda: 1765013773.0)
            st.level = 0.0
            st.hands_in_front = front
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            st.draw(cairo.Context(surf), w, h, Frame())
            surf.flush()
            data = surf.get_data()
            i = (h // 2) * surf.get_stride() + (w // 2) * 4
            return bytes(data[i:i + 4])
        assert centre(False) != centre(True)     # the hub of the hands is gone
        st = cls(clock=lambda: 1765013773.0)
        layer = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        st.draw_front(cairo.Context(layer), w, h)
        layer.flush()
        data = layer.get_data()
        assert data[3] == 0                       # transparent in the corner
        i = (h // 2) * layer.get_stride() + (w // 2) * 4
        assert data[i + 3] > 200                  # the hub is drawn


def test_wave_rows_roll_with_their_own_part_of_the_spectrum():
    """A row whose part of the spectrum is loud rolls faster than a quiet one,
    and its waves are higher."""
    from lindvb.audioviz import Frame
    from lindvb.visuals import Wave
    style = Wave()
    for _k in range(90):
        f = Frame(dt=1 / 30, silent=False)
        f.bands = [1.0 if i < len(f.bands) // 4 else 0.1 for i in range(len(f.bands))]   # loud bass
        style.params(f)
    assert style.phases[-1] > 3 * style.phases[0]        # bass row (bottom) rolls faster
    def height(i):
        ys = [y for _x, y in style.row(i, 320, 180)[0]]
        return max(ys) - min(ys)
    assert height(5) > 2 * height(0)


@pytest.mark.parametrize("style_id", ["wave", "raywreath"])
def test_palette_changes_with_every_new_song(style_id):
    from lindvb.audioviz import Frame
    from lindvb.visuals import style_by_id
    style = style_by_id(style_id)()
    first = None
    for song in ("A – One", "A – One", "B – Two"):
        f = Frame(dt=5.0, song=song)
        style.palette.update(f)
        if first is None:
            first = style.palette.index
    assert first == 0 and style.palette.index == 1
    assert style.palette.colour(0) == style.palette.palettes[1][0]   # after the cross-fade


def test_mandala_rings_come_with_sound_in_order_and_fade_out_in_silence():
    """No ring without sound; with sound they come out of the hole in the
    original's order at one steady pace, whatever the bass, and fade in; when
    the sound stops they fade out and are gone; with sound again the order
    starts anew."""
    from lindvb.audioviz import Frame
    from lindvb.visuals import Mandala

    def run(style, seconds, silent, bass=0.5):
        for _k in range(int(seconds * 30)):
            f = Frame(dt=1 / 30, silent=silent)
            f.bands = [0.0 if silent else bass] * len(f.bands)
            f.bass = 0.0 if silent else bass
            out = style.params(f)
        return out

    style = Mandala()
    rings, _core = run(style, 3, True)
    assert rings == []
    rings, _core = run(style, 4, False)
    names = [r["name"] for r in rings]                     # outermost (oldest) first
    assert names == [n for n, _c in Mandala.SEQUENCE[:len(names)]]
    assert rings[0]["colour"] == Mandala.SEQUENCE[0][1]
    assert rings[0]["opacity"] == pytest.approx(Mandala.ALPHA)
    assert rings[-1]["opacity"] < Mandala.ALPHA - 0.05     # the newest is still fading in
    soft, loud = Mandala(), Mandala()
    a, _ = run(soft, 4, False, bass=0.05)
    b, _ = run(loud, 4, False, bass=1.0)
    assert [r["s"] for r in a] == pytest.approx([r["s"] for r in b])    # the bass does not drive the zoom
    rings, _core = run(style, 1, True)
    assert rings and all(r["opacity"] < 0.8 * Mandala.ALPHA for r in rings)
    rings, _core = run(style, 2, True)
    assert rings == []
    rings, _core = run(style, 0.2, False)
    assert [r["name"] for r in rings] == [Mandala.SEQUENCE[0][0]]


def test_mandala_atlas_holds_every_ornament():
    """The GPU draws the same outlines as cairo, from one atlas tile per ornament."""
    pytest.importorskip("cairo")
    from lindvb.ui.gpuvisuals import MANDALA, MandalaRenderer
    from lindvb.visuals import Mandala

    class FakeGL:
        def texture(self):
            return 1

        def upload_rgba(self, tex, w, h, data):
            self.size, self.data = (w, h), bytes(data)

        def glTexParameteri(self, *args):
            pass

        def glGenerateMipmap(self, *args):
            pass

    class Ctx:
        gl = FakeGL()

    r = MandalaRenderer(Ctx(), Mandala())
    r._atlas()
    w, h = Ctx.gl.size
    assert sorted(r.tiles.values()) == list(range(len(Mandala.ORNAMENTS)))
    step = MandalaRenderer.TILE_H + MandalaRenderer.PAD
    for name, m in r.tiles.items():                  # every tile has something drawn in it
        rows = Ctx.gl.data[m * step * w * 4:(m + 1) * step * w * 4]
        assert any(rows[3::4]), name
    assert "textureGrad" in MANDALA and "u_atlas" in MANDALA
