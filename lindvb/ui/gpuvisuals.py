# SPDX-License-Identifier: GPL-2.0-or-later
"""GPU (OpenGL) renderers for the built-in radio visualisations.

Every built-in style in :mod:`lindvb.visuals` has a renderer here that draws
the same picture with shaders at the full resolution of the window, so the
CPU only computes a few numbers per frame. Text and other parts that never
move (station name, VU meter faces) are still drawn with cairo, but only when
they change, and kept as textures. A plugin style can bring a fragment
shader of its own (``shader``, see :class:`ShaderRenderer`); styles without a
renderer are drawn with cairo as before.
"""

import math
from array import array

import cairo

from .. import visuals
from . import gl as G

TAU = math.tau

VERTEX = """
in vec2 a_pos;
out vec2 v_uv;
void main() {
    v_uv = vec2(a_pos.x, 1.0 - a_pos.y);          // 0..1, origin top left
    gl_Position = vec4(a_pos * 2.0 - 1.0, 0.0, 1.0);
}
"""

PRELUDE = """
in vec2 v_uv;
out vec4 fragColor;
uniform vec2 u_res;
// sample a texture we rendered ourselves (GL rows go bottom to top)
vec4 tap(sampler2D t, vec2 uv) { return texture(t, vec2(uv.x, 1.0 - uv.y)); }
float dither() {
    return (fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453) - 0.5) / 255.0;
}
vec3 bg(vec3 inner, vec3 outer) {
    vec2 px = v_uv * u_res;
    float t = clamp(length(px - u_res * 0.5) / (max(u_res.x, u_res.y) * 0.75), 0.0, 1.0);
    return mix(inner, outer, t) + dither();
}
"""

BACKGROUND = PRELUDE + """
uniform vec3 u_inner, u_outer;
void main() { fragColor = vec4(bg(u_inner, u_outer), 1.0); }
"""

OVERLAY = PRELUDE + """
uniform sampler2D u_tex;
void main() { fragColor = texture(u_tex, v_uv).bgra; }   // cairo ARGB32, premultiplied
"""

SHAPE_EMIT = """
uniform vec2 u_res;          // size of the target in units
uniform float u_unit;        // screen pixels per unit
out vec2 v_px;
flat out vec4 v_p;
flat out vec4 v_s;
flat out vec4 v_c0;
flat out vec4 v_c1;
flat out vec4 v_c2;
in vec2 a_corner;
// p: x0 y0 x1 y1 (top left origin), s: radius / half width, kind, middle stop, -
void emit(vec4 p, vec4 s, vec4 c0, vec4 c1, vec4 c2) {
    int kind = int(s.y + 0.5);
    float r = s.x;
    float e = r + 1.0 / u_unit;
    vec2 pos;
    if (kind == 0) {
        pos = mix(p.xy, p.zw, a_corner);
    } else if (kind == 1) {
        vec2 d = p.zw - p.xy;
        float len = length(d);
        vec2 dir = len > 1e-4 ? d / len : vec2(1.0, 0.0);
        vec2 nrm = vec2(-dir.y, dir.x);
        pos = p.xy - dir * e + dir * (len + 2.0 * e) * a_corner.x + nrm * e * (a_corner.y * 2.0 - 1.0);
    } else {
        pos = p.xy + (a_corner * 2.0 - 1.0) * e;
    }
    v_px = pos; v_p = p; v_s = s; v_c0 = c0; v_c1 = c1; v_c2 = c2;
    vec2 ndc = pos / u_res * 2.0 - 1.0;
    gl_Position = vec4(ndc.x, -ndc.y, 0.0, 1.0);
}
void hide() { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); v_s = vec4(0.0); }
"""

SHAPES_VERTEX = SHAPE_EMIT + """
in vec4 a_p;
in vec4 a_s;
in vec4 a_c0;
in vec4 a_c1;
in vec4 a_c2;
void main() { emit(a_p, a_s, a_c0, a_c1, a_c2); }
"""

SHAPES_FRAGMENT = """
in vec2 v_px;
flat in vec4 v_p;
flat in vec4 v_s;
flat in vec4 v_c0;
flat in vec4 v_c1;
flat in vec4 v_c2;
out vec4 fragColor;
uniform float u_unit;
vec4 pm(vec4 c) { return vec4(c.rgb * c.a, c.a); }
void main() {
    int kind = int(v_s.y + 0.5);
    float r = v_s.x;
    if (kind == 0) { fragColor = pm(v_c0); return; }
    if (kind == 1) {                                  // line with round caps
        vec2 pa = v_px - v_p.xy, ba = v_p.zw - v_p.xy;
        float h = clamp(dot(pa, ba) / max(dot(ba, ba), 1e-6), 0.0, 1.0);
        float d = length(pa - ba * h);
        fragColor = pm(v_c0) * clamp((r - d) * u_unit + 0.5, 0.0, 1.0);
        return;
    }
    float d = length(v_px - v_p.xy);
    float t = clamp(d / max(r, 1e-3), 0.0, 1.0);
    if (kind == 2) {                                  // disc with a 3-stop radial gradient
        float m = clamp(v_s.z, 1e-4, 1.0 - 1e-4);
        vec4 c = t < m ? mix(pm(v_c0), pm(v_c1), t / m) : mix(pm(v_c1), pm(v_c2), (t - m) / (1.0 - m));
        fragColor = c * clamp((r - d) * u_unit + 0.5, 0.0, 1.0);
    } else {                                          // soft glow
        float g = 1.0 - t;
        fragColor = pm(v_c0) * g * g;
    }
}
"""

GLOW = PRELUDE + """
uniform vec3 u_inner, u_outer;
uniform float u_lw;
uniform int u_count;
uniform vec3 u_col[5];
uniform vec4 u_wave[5];      // centre, width, frequency, phase
uniform float u_amp[5];
const float PI = 3.14159265;
void main() {
    vec2 px = v_uv * u_res;
    float w = u_res.x, cy = u_res.y * 0.5;
    vec3 col = bg(u_inner, u_outer);
    float u = px.x / w;
    // centre line, fading towards the ends
    float ga = u < 0.15 ? u / 0.15 * 0.75 : (u > 0.85 ? (1.0 - u) / 0.15 * 0.75 : 0.75);
    float cov = clamp(u_lw * 0.5 - abs(px.y - cy) + 0.5, 0.0, 1.0)
              * step(0.08 * w, px.x) * step(px.x, 0.92 * w);
    col = mix(col, vec3(1.0), ga * cov);
    for (int k = 0; k < 5; k++) {
        if (k >= u_count) break;
        float amp = u_amp[k];
        vec4 p = u_wave[k];
        vec3 wc = u_col[k];
        vec3 mid = mix(wc, vec3(1.0), 0.35);
        float g = clamp((px.y - (cy - amp)) / (2.0 * amp), 0.0, 1.0);
        for (int pass = 0; pass < 2; pass++) {
            float scale = pass == 0 ? 1.3 : 1.0;
            float alpha = pass == 0 ? 0.10 : 0.45;
            float e = (u - p.x) / (p.y * scale);
            float yv = amp * scale * exp(-e * e) * sin(u * p.z * PI + p.w);
            float inside = clamp(abs(yv) - abs(px.y - cy) + 0.5, 0.0, 1.0);
            vec3 c3; float a;
            if (g < 0.5) { c3 = mix(wc, mid, g * 2.0); a = mix(alpha * 0.5, alpha, g * 2.0); }
            else { c3 = mix(mid, wc, g * 2.0 - 1.0); a = mix(alpha, alpha * 0.5, g * 2.0 - 1.0); }
            vec3 s = c3 * a * inside;
            col = s + col - s * col;                  // screen
        }
    }
    fragColor = vec4(col, 1.0);
}
"""

BARS = PRELUDE + """
uniform vec3 u_inner, u_outer;
uniform sampler2D u_data;    // row 0: bands, row 1: peaks
uniform int u_n;
uniform vec4 u_box;          // margin x, top, area width, area height
uniform vec2 u_bar;          // gap, bar width
uniform vec3 u_seg;          // segment height, segments, gap between segments
const vec3 GREEN = vec3(0.239, 0.863, 0.518);
const vec3 YELLOW = vec3(1.0, 0.824, 0.247);
const vec3 RED = vec3(1.0, 0.271, 0.227);
vec3 seg_colour(float pos) { return pos > 0.85 ? RED : (pos > 0.62 ? YELLOW : GREEN); }
void main() {
    vec2 px = v_uv * u_res;
    vec3 col = bg(u_inner, u_outer);
    float gap = u_bar.x, bw = u_bar.y;
    float fx = px.x - u_box.x;
    int i = int(floor(fx / (bw + gap)));
    float lx = fx - float(i) * (bw + gap);
    if (i >= 0 && i < u_n && lx >= gap * 0.5 && lx < gap * 0.5 + bw) {
        float segh = u_seg.x, segs = u_seg.y, sgap = u_seg.z;
        float yb = u_box.y + u_box.w - px.y;
        float s = floor(yb / segh);
        float ly = yb - s * segh;
        if (yb >= 0.0 && ly >= sgap * 0.5 && ly < segh - sgap * 0.5) {
            float v = texelFetch(u_data, ivec2(i, 0), 0).r;
            float lit = floor(v * segs + 0.5);
            if (s < segs) col = mix(col, seg_colour(s / segs), s < lit ? 0.95 : 0.07);
            float pk = floor(texelFetch(u_data, ivec2(i, 1), 0).r * segs);
            if (pk > 0.0 && s == pk) col = mix(seg_colour(pk / segs), vec3(1.0), 0.4);
        }
    }
    fragColor = vec4(col, 1.0);
}
"""

SCOPE = PRELUDE + """
uniform sampler2D u_wave;
uniform int u_n;
uniform float u_amp;
const vec3 PHOSPHOR = vec3(0.224, 1.0, 0.533);
float cover(float d, float width) { return clamp(width * 0.5 - d + 0.5, 0.0, 1.0); }
float wy(int i) {
    return u_res.y * 0.5 - clamp(texelFetch(u_wave, ivec2(i, 0), 0).r, -1.0, 1.0) * u_amp;
}
void main() {
    vec2 px = v_uv * u_res;
    float w = u_res.x, h = u_res.y;
    vec3 col = bg(vec3(0.02, 0.06, 0.04), vec3(0.0, 0.02, 0.01));
    // graticule
    float gx = abs(px.x - floor(px.x / (w / 10.0) + 0.5) * (w / 10.0));
    float gy = abs(px.y - floor(px.y / (h / 8.0) + 0.5) * (h / 8.0));
    float grid = max(cover(gx, 1.0) * step(1.0, floor(px.x / (w / 10.0) + 0.5)),
                     cover(gy, 1.0) * step(1.0, floor(px.y / (h / 8.0) + 0.5)));
    col = mix(col, PHOSPHOR, 0.08 * grid);
    col = mix(col, PHOSPHOR, 0.18 * cover(abs(px.y - h * 0.5), 1.0));
    // waveform: distance to the nearest segment of the polyline
    float dx = w / float(u_n - 1);
    int i0 = int(floor(px.x / dx));
    int k = min(48, int(ceil(6.0 / dx)) + 1);
    float d = 1e6;
    for (int j = -48; j <= 48; j++) {
        if (j < -k || j > k) continue;
        int a = clamp(i0 + j, 0, u_n - 2);
        vec2 p0 = vec2(float(a) * dx, wy(a));
        vec2 p1 = vec2(float(a + 1) * dx, wy(a + 1));
        vec2 pa = px - p0, ba = p1 - p0;
        float t = clamp(dot(pa, ba) / max(dot(ba, ba), 1e-6), 0.0, 1.0);
        d = min(d, length(pa - ba * t));
    }
    col = mix(col, PHOSPHOR, 0.06 * cover(d, 9.0));
    col = mix(col, PHOSPHOR, 0.18 * cover(d, 4.0));
    col = mix(col, PHOSPHOR, 0.95 * cover(d, 1.6));
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Goom HD ---------------------------------------------------------------------------
# GOOM's zoom filter (filters.c zoomVector) as a displacement field: each texel holds
# how far (in 0..1 screen units) the picture moves in one GOOM frame at that point.
GOOM_FIELD = PRELUDE + """
uniform vec2 u_vres;         // GOOM's screen (width x 200)
uniform vec2 u_middle;       // 0..1
uniform float u_speed, u_seed;
uniform int u_mode, u_hypercos, u_noisify;
uniform vec2 u_plane;        // hPlaneEffect, vPlaneEffect
uniform float u_scale;       // GOOM's unit (half its width) in screen heights
float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7)) + u_seed * 91.7) * 43758.5453); }
void main() {
    float ratio = 2.0 / (u_scale * u_vres.y);
    vec2 vpx = v_uv * u_vres;
    float X = (vpx.x - u_middle.x * u_vres.x) * ratio;
    float Y = (vpx.y - u_middle.y * u_vres.y) * ratio;
    float sq = X * X + Y * Y;
    float coef = (1.0 + u_speed) / 50.0;
    if (u_mode == 2) coef -= (sq - 0.3) / 15.0;          // crystal ball
    else if (u_mode == 4) coef += sq * 3.5;              // amulette
    else if (u_mode == 1) coef += sin(sq * 20.0) / 100.0; // wave
    else if (u_mode == 3) coef += sq / 10.0;             // scrunch
    else if (u_mode == 9) coef *= 4.0 * Y;               // speedway
    coef = clamp(coef, -2.01, 2.01);
    vec2 v = coef * vec2(X, Y);
    if (u_noisify != 0) {
        vec2 cell = gl_FragCoord.xy;
        v += (vec2(hash(cell), hash(cell + 17.3)) - 0.5) / 50.0;
    }
    if (u_hypercos != 0) v += vec2(sin(Y * 10.0), sin(X * 10.0)) / 120.0;
    v += vec2(Y * 0.0025 * u_plane.x, X * 0.0025 * u_plane.y);
    float lo = ratio / 16.0;
    if (abs(v.x) < lo) v.x = v.x < 0.0 ? -lo : lo;
    if (abs(v.y) < lo) v.y = v.y < 0.0 ? -lo : lo;
    fragColor = vec4(v / ratio / u_vres, 0.0, 1.0);
}
"""

GOOM_FIELD_MIX = PRELUDE + """
uniform sampler2D u_src, u_dst;
uniform float u_blend;
void main() { fragColor = mix(tap(u_src, v_uv), tap(u_dst, v_uv), u_blend); }
"""

# fields as parameters, for GL implementations without float render targets
GOOM_FIELD_FN = """
uniform vec2 u_vres;
uniform float u_scale;
float hash(vec2 p, float seed) { return fract(sin(dot(p, vec2(127.1, 311.7)) + seed * 91.7) * 43758.5453); }
vec2 field(vec2 uv, vec4 a, vec4 b, vec2 plane) {
    // a: middle x, middle y, speed, seed   b: mode, hypercos, noisify, -
    float ratio = 2.0 / (u_scale * u_vres.y);
    vec2 vpx = uv * u_vres;
    float X = (vpx.x - a.x * u_vres.x) * ratio;
    float Y = (vpx.y - a.y * u_vres.y) * ratio;
    float sq = X * X + Y * Y;
    float coef = (1.0 + a.z) / 50.0;
    int mode = int(b.x + 0.5);
    if (mode == 2) coef -= (sq - 0.3) / 15.0;
    else if (mode == 4) coef += sq * 3.5;
    else if (mode == 1) coef += sin(sq * 20.0) / 100.0;
    else if (mode == 3) coef += sq / 10.0;
    else if (mode == 9) coef *= 4.0 * Y;
    coef = clamp(coef, -2.01, 2.01);
    vec2 v = coef * vec2(X, Y);
    if (b.z > 0.5) {
        vec2 cell = floor(uv * 1024.0);
        v += (vec2(hash(cell, a.w), hash(cell + 17.3, a.w)) - 0.5) / 50.0;
    }
    if (b.y > 0.5) v += vec2(sin(Y * 10.0), sin(X * 10.0)) / 120.0;
    v += vec2(Y * 0.0025 * plane.x, X * 0.0025 * plane.y);
    float lo = ratio / 16.0;
    if (abs(v.x) < lo) v.x = v.x < 0.0 ? -lo : lo;
    if (abs(v.y) < lo) v.y = v.y < 0.0 ? -lo : lo;
    return v / ratio / u_vres;
}
"""

# one GOOM frame of the zoom filter: move, blur (bilinear) and fade the picture
GOOM_WARP = PRELUDE + """
uniform sampler2D u_prev, u_src, u_dst;
uniform float u_blend, u_keep;
uniform int u_textures;      // 1: fields in textures, 0: computed here
uniform vec4 u_fa0, u_fb0, u_fa1, u_fb1;
uniform vec4 u_planes;
uniform float u_frozen;      // blend frozen into the parameter source (fallback)
""" + GOOM_FIELD_FN + """
void main() {
    vec2 d;
    if (u_textures == 1) {
        d = mix(tap(u_src, v_uv).xy, tap(u_dst, v_uv).xy, u_blend);
    } else {
        d = mix(field(v_uv, u_fa0, u_fb0, u_planes.xy), field(v_uv, u_fa1, u_fb1, u_planes.zw), u_blend);
    }
    vec2 s = v_uv - d;
    vec3 c = vec3(0.0);
    if (s.x >= 0.0 && s.y >= 0.0 && s.x < 1.0 - 1.0 / u_vres.x && s.y < 1.0 - 1.0 / u_vres.y)
        c = tap(u_prev, s).rgb;
    // GOOM's coefficients add up to ~252/256, it subtracts 5 and truncates to 8 bits
    c = floor(max(c * 255.0 * u_keep - 5.0 / 256.0, 0.0)) / 255.0;
    fragColor = vec4(c, 1.0);
}
"""

GOOM_COPY = PRELUDE + """
uniform sampler2D u_tex;
void main() { fragColor = vec4(tap(u_tex, v_uv).rgb, 1.0); }
"""

# ifs.c: the points of the fractal, one instance per point (levels breadth first)
GOOM_IFS_VERTEX = SHAPE_EMIT + """
uniform int u_nb, u_depth, u_per, u_incr;
uniform vec4 u_sim[5];       // centre x, centre y, r, r2
uniform vec4 u_ang[5];       // cos A, sin A, cos A2, sin A2
uniform vec2 u_l;            // Lx, Ly
uniform vec4 u_col;
uniform float u_rad;
vec2 T(int k, vec2 o) {
    vec4 s = u_sim[k]; vec4 a = u_ang[k];
    vec2 c = s.xy;
    float xo = (o.x - c.x) * s.z;
    float yo = (o.y - c.y) * s.z;
    float xx = (xo - c.x) * s.w;
    float yy = (-yo - c.y) * s.w;
    return vec2(xo * a.x - yo * a.y + xx * a.z - yy * a.w + c.x,
                xo * a.y + yo * a.x + xx * a.w + yy * a.z + c.y);
}
bool moves(vec2 d) {      // ((x - xo) >> 4) && ((y - yo) >> 4) in GOOM's 12-bit fixed point
    float q = 16.0 / 4096.0;
    return (d.x < 0.0 || d.x >= q) && (d.y < 0.0 || d.y >= q);
}
void main() {
    int id = gl_InstanceID * u_incr;
    int start = id / u_per;
    int rem = id - start * u_per;
    int level = 1;
    int count = u_nb;
    for (int k = 0; k < 12; k++) {
        if (rem < count || level > u_depth) break;
        rem -= count; level++; count *= u_nb;
    }
    int i = start / (u_nb - 1);
    int j = start - i * (u_nb - 1);
    if (j >= i) j++;
    vec2 p = T(j, u_sim[i].xy);
    int div = count / u_nb;
    bool ok = true;
    for (int k = 0; k < 12; k++) {
        if (k >= level) break;
        int digit = (rem / div) - (rem / div / u_nb) * u_nb;
        vec2 q = T(digit, p);
        if (k < level - 1 && !moves(q - p)) ok = false;
        p = q;
        div = max(1, div / u_nb);
    }
    vec2 pos = vec2(u_l.x + p.x * u_l.x * 0.5, u_l.y - p.y * u_l.y * 0.5);
    if (!ok || pos.x <= 0.0 || pos.y <= 0.0 || pos.x >= u_res.x || pos.y >= u_res.y) { hide(); return; }
    emit(vec4(pos, pos), vec4(u_rad, 2.0, 0.5, 0.0), u_col, u_col, u_col);
}
"""

# tentacle3d.c / surf3d.c: the six meshes, one instance per segment
GOOM_TENTACLE_VERTEX = SHAPE_EMIT + """
uniform sampler2D u_y;       // vertex heights: x across, rows of all grids down
uniform vec4 u_grid[6];      // sizex, sizez, defz, first row
uniform vec4 u_cam[6];       // camera x, y, z, first instance
uniform vec2 u_rot;          // sin, cos of the rotation
uniform float u_dist, u_width;
uniform vec4 u_col;
const int DEFX = 15;
vec2 project(int g, int x, int z, out bool ok) {
    vec4 gr = u_grid[g];
    int defz = int(gr.z + 0.5);
    float vx = float(x - DEFX / 2) * gr.x / float(DEFX);
    float vz = float(z - defz / 2) * gr.y / float(defz);
    float vy = texelFetch(u_y, ivec2(x, int(gr.w + 0.5) + z), 0).r;
    vec3 c = u_cam[g].xyz;
    float sx = vx * u_rot.x - vz * u_rot.y + c.x;
    float sz = vx * u_rot.y + vz * u_rot.x + c.z;
    float sy = vy + c.y;
    ok = sz > 2.0;
    if (!ok) return vec2(0.0);
    // GOOM rounds the projection to its 320x200 pixels; unrounded the tentacles are smooth
    vec2 v = u_dist * vec2(sx, sy) / sz;
    vec2 p = vec2(v.x + u_res.x * 0.5, -v.y + u_res.y * 0.5);
    ok = p.x >= 0.0 && p.y >= 0.0 && p.x < u_res.x && p.y < u_res.y;
    return p;
}
void main() {
    int id = gl_InstanceID;
    int g = 0;
    for (int k = 1; k < 6; k++) if (id >= int(u_cam[k].w + 0.5)) g = k;
    int local = id - int(u_cam[g].w + 0.5);
    int defz = int(u_grid[g].z + 0.5);
    int x = local / (defz - 1);
    int z = local - x * (defz - 1) + 1;
    bool ok0, ok1;
    vec2 a = project(g, x, z - 1, ok0);
    vec2 b = project(g, x, z, ok1);
    if (!ok0 || !ok1) { hide(); return; }
    emit(vec4(a, b), vec4(u_width * 0.5, 1.0, 0.0, 0.0), u_col, u_col, u_col);
}
"""

# --- Light ribbons ---------------------------------------------------------------------
SPECTRUM_FN = """
uniform float u_spec[48];
float spec(float m) {            // m: 0 (bass) .. 1 (treble), interpolated
    float x = clamp(m, 0.0, 1.0) * 47.0;
    int i = int(floor(x));
    int j = min(i + 1, 47);
    return mix(u_spec[i], u_spec[j], x - float(i));
}
float hash21(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
"""

RIBBONS = PRELUDE + SPECTRUM_FN + """
uniform float u_t, u_unit, u_horizon, u_mirror, u_glow;
uniform int u_count;
uniform vec4 u_ra[4];        // y0, amplitude, frequency, phase
uniform vec4 u_rb[4];        // width, twist frequency, twist phase, spectrum gain
uniform vec3 u_front[4];
uniform vec3 u_back[4];
const float TAU = 6.2831853;
const int LINES = 24;
void ribbon(int k, float x, out float c, out float wd, out float phi) {
    vec4 a = u_ra[k]; vec4 b = u_rb[k];
    float u = x / u_res.x;
    c = a.x + a.y * (0.7 * sin(TAU * a.z * u + a.w) + 0.3 * sin(TAU * a.z * 2.3 * u - 1.3 * a.w))
        - b.w * spec(abs(2.0 * u - 1.0));
    wd = b.x * (0.6 + 0.4 * sin(TAU * 0.7 * u + 0.5 * b.z));
    phi = TAU * b.y * u + b.z;
}
// light of all ribbons at p; blur widens the threads (the reflection), stride skips some
vec3 ribbons(vec2 p, float blur, int stride) {
    vec3 acc = vec3(0.0);
    float u = p.x / u_res.x;
    float env = 0.35 + 0.65 * smoothstep(0.0, 0.2, u) * smoothstep(1.0, 0.8, u);
    float lw = max(1.0, 1.05 * u_unit);
    for (int k = 0; k < 4; k++) {
        if (k >= u_count) break;
        float c0, w0, f0, c1, w1, f1;
        ribbon(k, p.x, c0, w0, f0);
        ribbon(k, p.x + 1.0, c1, w1, f1);
        float cs0 = cos(f0), sn0 = sin(f0), cs1 = cos(f1), sn1 = sin(f1);
        vec3 col = mix(u_back[k], u_front[k], smoothstep(-0.35, 0.35, cs0));
        float dc = p.y - c0;
        float halo = abs(w0) * 1.6 + u_res.y * 0.02;
        acc += col * (0.07 + 0.10 * u_glow) * exp(-dc * dc / (halo * halo)) * env;
        // the translucent sheet between the outer threads
        float ya = c0 + w0 * (-cs0 + 0.15 * sn0), yb = c0 + w0 * (cs0 + 0.15 * sn0);
        float lo = min(ya, yb), hi = max(ya, yb);
        acc += col * 0.07 * clamp(p.y - lo + 0.5, 0.0, 1.0) * clamp(hi - p.y + 0.5, 0.0, 1.0) * env;
        float reach = abs(w0) * 1.2 + lw + blur * 2.0 + 2.0;
        if (abs(dc) > reach) continue;
        float threads = 0.0;
        for (int j = 0; j < LINES; j += stride) {
            float s = -1.0 + 2.0 * float(j) / float(LINES - 1);
            float y0 = c0 + w0 * (s * cs0 + 0.15 * s * s * sn0);
            float y1 = c1 + w1 * (s * cs1 + 0.15 * s * s * sn1);
            float slope = y1 - y0;
            float d = abs(p.y - y0) * inversesqrt(1.0 + slope * slope);
            threads += clamp((lw * 0.5 - d) / blur + 0.5, 0.0, 1.0);
        }
        acc += col * threads * 0.26 * float(stride) / sqrt(blur) * env;
    }
    return acc;
}
void main() {
    vec2 px = v_uv * u_res;
    float h = u_res.y, yh = h * u_horizon;
    // night sky with two soft spotlights from above
    vec3 col = mix(vec3(0.004, 0.01, 0.05), vec3(0.02, 0.05, 0.17), smoothstep(0.0, yh, px.y));
    vec2 l1 = (px - vec2(0.13 * u_res.x, -0.05 * h)) / h;
    vec2 l2 = (px - vec2(0.86 * u_res.x, -0.05 * h)) / h;
    col += vec3(0.03, 0.08, 0.28) * (exp(-dot(l1, l1) * 6.0) + exp(-dot(l2, l2) * 6.0)) * (0.7 + 0.5 * u_glow);
    if (px.y < yh) {
        col += 1.0 - exp(-ribbons(px, 1.0, 1) * 1.2);
    } else {
        float depth = (px.y - yh) / max(1.0, h - yh);
        col = mix(vec3(0.02, 0.05, 0.17), vec3(0.0, 0.004, 0.02), sqrt(depth));
        col += vec3(0.1, 0.25, 0.8) * exp(-(px.y - yh) / (3.0 * u_unit)) * 0.25;
        // ripples, finer towards the horizon as seen in perspective; they bend the
        // mirrored picture softly sideways instead of cutting it into rows
        float z = sqrt((px.y - yh) / u_unit + 4.0), xx = px.x / u_unit;
        float rip = 0.6 * sin(z * 5.0 - u_t * 1.3 + 1.6 * sin(xx * 0.004 + u_t * 0.27))
                  + 0.4 * sin(z * 8.3 + u_t * 1.7 + xx * 0.0023 + 1.1 * sin(xx * 0.0017 - u_t * 0.4));
        // mirrored about the horizon and squashed, as seen at a low angle
        vec2 q = vec2(px.x + rip * (3.0 + 30.0 * depth) * u_unit,
                      yh - (px.y - yh) * u_mirror + rip * (1.0 + 6.0 * depth) * u_unit);
        // blurred more the further it is from the horizon: the threads melt into
        // a soft glow
        vec3 lit = ribbons(q, (4.0 + 18.0 * depth) * u_unit * u_mirror, 2);
        // broad, slowly drifting patches of light instead of hard streaks
        float shimmer = 0.8 + 0.2 * sin(xx * 0.007 + z * 1.9 - u_t * 0.8 + 2.0 * sin(xx * 0.0031 + u_t * 0.35));
        vec3 refl = 1.0 - exp(-lit * 1.1);
        col += refl * 1.15 * pow(1.0 - depth, 1.4) * shimmer;
        col += 1.0 - exp(-ribbons(px, 1.0, 1) * 1.2);       // ribbons dipping into the water
    }
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Pulsar ----------------------------------------------------------------------------
PULSAR = PRELUDE + SPECTRUM_FN + """
uniform float u_t, u_unit, u_r0, u_pulse, u_level, u_spin;
uniform int u_layers;
uniform vec4 u_layer[5];     // turn offset, gain (px), opacity, sharpness
uniform vec3 u_lcol[5];
uniform vec4 u_orbit[3];     // centre x, centre y, radius, phase 2
uniform vec4 u_orbit2[3];    // a2, a3, phase 3, -
uniform vec3 u_ocol[3];
uniform vec2 u_aura;         // radius, phase
const float TAU = 6.2831853;
const float SPOKES = 144.0;
float specm(float turns) { return spec(1.0 - abs(2.0 * fract(turns) - 1.0)); }
vec3 screen(vec3 a, vec3 b) { return a + b - a * b; }
vec3 stars(vec2 px, float cell, float density, float t) {
    vec2 c = floor(px / cell);
    float h = hash21(c);
    if (h > density) return vec3(0.0);
    vec2 pos = (c + vec2(hash21(c + 3.1), hash21(c + 7.7))) * cell;
    float d = length(px - pos) / u_unit;
    float tw = 0.55 + 0.45 * sin(t * (1.0 + 3.0 * hash21(c + 1.3)) + h * 40.0);
    vec3 col = mix(vec3(0.6, 0.75, 1.0), vec3(1.0, 0.9, 0.5), step(0.5, hash21(c + 9.4)));
    return col * tw * exp(-d * d * 1.2);
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 q = px - u_res * 0.5;
    float r = length(q);
    float ang = fract(atan(q.x, -q.y) / TAU);          // turns, 0 at the top, clockwise
    float lw = max(1.0, 1.1 * u_unit);
    vec3 col = vec3(0.0, 0.0, 0.012) + stars(px, 26.0 * u_unit, 0.16, u_t);
    // purple waves at the edges
    float ph = u_aura.y;
    float ra = u_aura.x * (1.0 + 0.05 * sin(3.0 * TAU * ang + ph) + 0.035 * sin(5.0 * TAU * ang - 1.3 * ph)
                          + 0.02 * sin(2.0 * TAU * ang + 0.7 * ph));
    vec3 aura = mix(vec3(0.42, 0.18, 1.0), vec3(1.0, 0.15, 0.78), 0.5 + 0.5 * sin(ang * TAU * 2.0 + ph * 0.5));
    float gap = 6.0 * u_unit;
    float t = (r - ra) / gap;
    if (t > -0.5 && t < 11.5) {
        float d = abs(t - floor(t + 0.5)) * gap;
        col += aura * clamp(lw * 0.5 - d + 0.5, 0.0, 1.0) * 0.55 * (1.0 - t / 14.0);
    }
    col += aura * 0.45 * smoothstep(ra + 8.0 * gap, ra + 40.0 * gap, r);
    col += aura * 0.08 * exp(-abs(r - ra) / (30.0 * u_unit));
    // colour flames around the core
    for (int k = 0; k < 5; k++) {
        if (k >= u_layers) break;
        vec4 L = u_layer[k];
        float R = u_r0 + L.y * pow(specm(ang - L.x), L.w) + u_r0 * 0.04 * sin(ang * TAU * 5.0 + u_t + float(k));
        float fill = clamp((R - r) / (1.5 * u_unit) + 0.5, 0.0, 1.0);
        float m = smoothstep(u_r0, u_r0 + max(R - u_r0, 1.0) * 0.12 + 2.0 * u_unit, r);
        vec3 c = mix(vec3(1.0, 0.9, 0.95), u_lcol[k], m) * (1.0 - 0.3 * smoothstep(u_r0, R, r));
        col = mix(col, mix(c, screen(col, c), 0.35), fill * L.z);
        col += u_lcol[k] * 0.18 * L.z * exp(-max(r - R, 0.0) / (10.0 * u_unit)) * step(R, r);
    }
    // light spokes
    float sa = ang - u_spin;
    float idx = floor(sa * SPOKES + 0.5);
    float sl = u_r0 * (1.3 + 1.9 * specm(idx / SPOKES + u_spin));
    float sd = r * abs(sin((sa - idx / SPOKES) * TAU));
    float spoke = clamp(lw * 0.5 - sd + 0.5, 0.0, 1.0) * step(u_r0, r) * (1.0 - smoothstep(sl * 0.6, sl, r));
    col += vec3(0.55, 0.95, 1.0) * spoke * 0.3;
    // the dark core with star dust inside, a cyan rim and a white glow
    if (r < u_r0) {
        col = vec3(0.0, 0.008, 0.03) + stars(px, 9.0 * u_unit, 0.35, u_t * 2.0) * vec3(0.6, 1.0, 0.6);
        col += vec3(0.1, 0.3, 0.9) * 0.15 * smoothstep(u_r0 * 0.5, u_r0, r);
    } else {
        col += vec3(1.0) * exp(-(r - u_r0) / ((5.0 + 6.0 * u_pulse) * u_unit)) * (0.6 + 0.4 * u_pulse);
    }
    float rim = (r - u_r0) / (1.8 * u_unit);
    col += vec3(0.35, 0.9, 1.0) * exp(-rim * rim);
    // orbiting curves, three strands each
    for (int k = 0; k < 3; k++) {
        vec4 o = u_orbit[k]; vec4 o2 = u_orbit2[k];
        vec2 v = px - o.xy;
        float rv = max(length(v), 1.0);
        float a = atan(v.y, v.x);
        vec3 oc = mix(u_ocol[k], u_ocol[k].gbr, 0.25 + 0.25 * sin(a + o.w));
        for (int s = 0; s < 3; s++) {
            float fs = float(s);
            float p2 = o.w + fs * 0.25, p3 = o2.z - fs * 0.18;
            float rad = o.z * (1.0 + 0.015 * fs);
            float R = rad * (1.0 + o2.x * sin(2.0 * a + p2) + o2.y * sin(3.0 * a + p3));
            float dR = rad * (2.0 * o2.x * cos(2.0 * a + p2) + 3.0 * o2.y * cos(3.0 * a + p3));
            float d = abs(rv - R) * inversesqrt(1.0 + dR * dR / (rv * rv));
            float k2 = (s == 0) ? 0.85 : 0.3;
            col += oc * (clamp(lw * 0.6 - d + 0.5, 0.0, 1.0) * k2 + 0.05 * exp(-d * d / (40.0 * u_unit * u_unit)));
        }
    }
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- painted scenes: supernova, sunset, aurora -----------------------------------------
# Everything is computed per pixel from noise; the CPU only passes the music, smoothed.
SCENE_FN = SPECTRUM_FN + """
uniform float u_t, u_clock, u_unit, u_pulse;   // u_t and u_clock only run with the music
uniform vec4 u_energy;       // bass, mid, treble, level (smoothed)
const float TAU = 6.2831853;
float hash12(vec2 p) {       // without sin: stable for large inputs
    vec3 p3 = fract(vec3(p.xyx) * 0.1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return fract((p3.x + p3.y) * p3.z);
}
float vnoise(vec2 p) {
    vec2 i = floor(p), f = fract(p);
    vec2 u = f * f * (3.0 - 2.0 * f);
    return mix(mix(hash12(i), hash12(i + vec2(1.0, 0.0)), u.x),
               mix(hash12(i + vec2(0.0, 1.0)), hash12(i + vec2(1.0, 1.0)), u.x), u.y);
}
const mat2 OCT = mat2(1.6, 1.2, -1.2, 1.6);
float fbm(vec2 p, int octaves) {
    float s = 0.0, a = 0.5;
    for (int i = 0; i < 6; i++) {
        if (i >= octaves) break;
        s += a * vnoise(p);
        p = OCT * p + 17.1;
        a *= 0.5;
    }
    return s;
}
float ridged(vec2 p, int octaves) {   // thin bright creases: filaments
    float s = 0.0, a = 0.55;
    for (int i = 0; i < 6; i++) {
        if (i >= octaves) break;
        float n = 1.0 - abs(2.0 * vnoise(p) - 1.0);
        s += a * n * n;
        p = OCT * p + 9.7;
        a *= 0.5;
    }
    return s;
}
vec3 starfield(vec2 px, float cell, float density, float t, float size) {
    vec2 c = floor(px / cell);
    float h = hash12(c);
    if (h > density) return vec3(0.0);
    vec2 pos = (c + 0.15 + 0.7 * vec2(hash12(c + 3.1), hash12(c + 7.7))) * cell;
    float d = length(px - pos) / (u_unit * size);
    float tw = 0.65 + 0.35 * sin(t * (0.6 + 2.0 * hash12(c + 1.3)) + h * 40.0);
    vec3 col = mix(vec3(0.65, 0.78, 1.0), vec3(1.0, 0.88, 0.7), hash12(c + 9.4));
    return col * tw * exp(-d * d) * (0.4 + 0.6 * hash12(c + 5.5));
}
vec3 tonemap(vec3 c) { return 1.0 - exp(-c); }
"""

SUPERNOVA = PRELUDE + SCENE_FN + """
float specm(float turns) { return spec(1.0 - abs(2.0 * fract(turns) - 1.0)); }
mat2 rot(float a) { float c = cos(a), s = sin(a); return mat2(c, s, -s, c); }
const int VEILS = 9;
uniform float u_flow;        // how far the veils have travelled (one unit: one veil's life)
uniform float u_veil[9];     // the strength each veil got from the music when it was born
uniform float u_hue[9];      // and its tone: 0 bass-heavy (warm) .. 1 bright (cool)
uniform float u_presence;    // 1 while music plays, sinks to 0 when it stops
uniform float u_wall;        // seconds of wall time, only for the lone star left in silence
const vec3 PAL[6] = vec3[6](vec3(1.0, 0.48, 0.10),     // orange       (warm: bass)
                            vec3(1.0, 0.82, 0.28),     // yellow
                            vec3(1.0, 0.32, 0.68),     // pink
                            vec3(0.62, 0.30, 1.0),     // violet
                            vec3(0.22, 0.45, 1.0),     // blue
                            vec3(0.18, 0.92, 0.88));   // turquoise    (cool: treble)
// stars that slowly light up and go out again, each at its own pace
vec3 blinking(vec2 px, float cell, float density, float size) {
    vec2 c = floor(px / cell);
    float h = hash12(c);
    if (h > density) return vec3(0.0);
    vec2 pos = (c + 0.15 + 0.7 * vec2(hash12(c + 3.1), hash12(c + 7.7))) * cell;
    vec2 d = (px - pos) / (u_unit * size);
    float rate = 0.15 + 0.6 * hash12(c + 1.3);
    float on = pow(max(0.0, sin(u_t * rate + h * 97.0)), 5.0);
    float k = exp(-dot(d, d));
    float big = step(0.85, hash12(c + 2.9));                  // a few with light spikes
    k += big * (0.5 * exp(-abs(d.x) / 0.6) * exp(-abs(d.y) / 14.0) + 0.5 * exp(-abs(d.y) / 0.6) * exp(-abs(d.x) / 14.0));
    vec3 col = mix(vec3(0.70, 0.80, 1.0), vec3(1.0, 0.85, 0.60), hash12(c + 9.4));
    return col * k * on * (0.6 + 0.8 * hash12(c + 5.5));
}
void main() {
    vec2 px = v_uv * u_res;
    float S = min(u_res.x, u_res.y);
    vec2 q = (px - 0.5 * u_res) / S;
    float r = length(q);
    vec2 dir = q / max(r, 1e-4);
    float ang = fract(atan(q.x, -q.y) / TAU);
    float c = u_clock;
    float bass = u_energy.x, mid = u_energy.y, treble = u_energy.z, level = u_energy.w;
    // when the music stops: the veils thin out, a last flash fills the screen,
    // then all goes dark and a single star twinkles where the supernova was
    float gone = 1.0 - u_presence;
    float veils_left = smoothstep(0.62, 0.0, gone);
    float flash = smoothstep(0.50, 0.70, gone) * smoothstep(0.86, 0.70, gone);
    float scene = 1.0 - smoothstep(0.68, 0.80, gone);
    vec3 col = vec3(0.0, 0.0, 0.012);
    vec3 bgcol = col;
    col += starfield(px, 6.0 * u_unit, 0.10, u_t, 0.8) * 0.6;            // faint, steady
    col += blinking(px, 21.0 * u_unit, 0.45, 1.3) * (1.0 + 0.8 * treble);
    col += blinking(px + 57.0, 70.0 * u_unit, 0.30, 1.8) * 1.3;
    // the spiral galaxy behind, seen at an angle and turning slowly
    vec2 g = rot(0.45) * q;
    g.y *= 1.9;
    g = rot(-c * 0.15) * g;
    float gr = length(g);
    float ga = atan(g.y, g.x);
    float arms = pow(0.5 + 0.5 * cos(2.0 * ga - 5.0 * log(gr + 0.06)), 3.0);
    float gn = fbm(g * 7.0 + 3.0, 4);
    float galaxy = arms * smoothstep(1.25, 0.25, gr) * smoothstep(0.08, 0.35, gr) * (0.35 + gn);
    float dust = smoothstep(0.45, 0.75, fbm(g * 11.0 - 7.0, 3)) * arms;
    vec3 gcol = mix(vec3(0.50, 0.54, 0.68), vec3(0.78, 0.58, 0.72), smoothstep(0.5, 0.8, gn));
    col += gcol * galaxy * 0.45 * (1.0 - 0.7 * dust);
    col += starfield(px + 5.0, 9.0 * u_unit, 0.25, u_t, 1.6) * vec3(1.0, 0.45, 0.75) * galaxy * 1.6;
    col += starfield(px + 71.0, 4.0 * u_unit, 0.35, u_t, 0.7) * galaxy * 1.6;
    // veils: born somewhere in the white core, they drift outwards, grow and fade,
    // and a new one is born as an old one vanishes, so the picture keeps its size
    float flow = u_flow;
    vec3 neb = vec3(0.0);
    for (int k = 0; k < VEILS; k++) {
        float fk = float(k);
        float life = flow + fk / float(VEILS);
        float s = fract(life);                                   // 0: born, 1: gone
        float seed = floor(life) * 7.31 + fk * 3.17;
        float R = 0.03 * pow(18.0, s);                          // its radius grows exponentially
        float strength = u_veil[k];
        float alpha = smoothstep(0.0, 0.22, s) * pow(1.0 - s, 1.0) * strength * veils_left;
        // wider than high, like the screen, and turning a little as it travels
        vec2 u = rot(seed + s * 0.35) * (q * vec2(0.78, 1.0)) / R;
        float ur = length(u);
        if (ur > 2.6) continue;
        // where on the ring this veil lies (it is born at a random place, not all around)
        vec2 ud = u / max(ur, 1e-4);
        float place = smoothstep(0.30, 0.65, fbm(ud * 1.6 + seed * 1.37, 3));
        float rag = 0.45 * (fbm(ud * 2.5 + seed * 2.1, 3) - 0.5);
        float width = 0.30 + 0.16 * min(strength, 1.5);                // strong veils are thicker
        float ring = exp(-pow((ur - 1.0 - rag) / width, 2.0)) + 0.3 * exp(-ur * 1.6);
        float m = ring * mix(0.35, 1.0, place) * alpha;
        if (m < 0.004) continue;
        // the veil itself: creased, swirled noise with fine fibres along the radius
        // the veil itself; the swirl keeps changing as it drifts, so its shape morphs
        vec2 w = u * 1.8 + seed;
        vec2 morph = vec2(s * 1.6, -s * 1.3);
        w += 0.9 * vec2(fbm(w * 0.7 + 1.7 + morph, 3), fbm(w * 0.7 + 5.2 - morph.yx, 3));
        float fil = pow(ridged(w, 5), 3.0) * 4.0 + pow(ridged(w * 2.7 + 9.0, 3), 4.0) * 2.0;
        float fib = 0.7 + 0.6 * vnoise(ud * 30.0 + seed * 11.0 + ur * 1.5);
        float wisp = fbm(w * 0.6 - 3.0, 3);
        // colours: two neighbours on the palette, chosen by the tone of the music
        // when the veil was born; white while it is still near the core
        float hue = clamp(u_hue[k] * 5.0 + 1.6 * (hash12(vec2(seed, 1.0)) - 0.5), 0.0, 5.0);
        int i0 = int(floor(hue));
        int i1 = min(5, i0 + 1 + int(step(0.6, hash12(vec2(seed, 2.0)))));
        vec3 vc = mix(PAL[i0], PAL[i1], smoothstep(0.3, 0.7, wisp));
        vc = mix(vec3(1.0, 0.95, 0.88), vc, smoothstep(0.0, 0.18, s));
        float gain = 0.85 + 0.3 * specm(ang + seed * 0.1);
        neb += vc * m * (fil * fib + 0.22 * wisp * wisp) * gain;
    }
    col += neb * 2.6;
    // the white-hot core, glowing with the music and flaring on the beat
    float core = 0.028 + 0.012 * level + 0.010 * u_pulse;
    col += vec3(1.0, 0.97, 0.92) * exp(-r / core) * (1.5 + 0.6 * level + 0.5 * u_pulse);
    col += vec3(1.0, 0.80, 0.55) * exp(-r / (core * 4.0)) * (0.5 + 0.4 * level + 0.4 * u_pulse);
    col += vec3(1.0, 0.70, 0.45) * exp(-r / 0.22) * 0.25;
    float lum = dot(col, vec3(0.3, 0.55, 0.15));
    col = max(mix(vec3(lum), col, 1.3), 0.0);                 // a little more colour
    // the last flash grows from the core over the whole screen, then the dark
    float reach = mix(0.05, 2.5, smoothstep(0.50, 0.66, gone));
    col += vec3(1.0, 0.97, 0.92) * 6.0 * flash * smoothstep(reach, reach * 0.4, r);
    col = mix(bgcol, col, scene);
    if (gone > 0.7) {                                          // the lone star
        float tw = 0.75 + 0.25 * sin(u_wall * 2.3) * sin(u_wall * 0.77 + 1.0);
        vec2 sd = q / (0.0035 * tw);
        float star = exp(-dot(sd, sd)) * 1.6
                   + 0.35 * exp(-abs(sd.x) / 0.8) * exp(-abs(sd.y) / 18.0)
                   + 0.35 * exp(-abs(sd.y) / 0.8) * exp(-abs(sd.x) / 18.0);
        col += vec3(1.0, 0.95, 0.88) * star * tw * smoothstep(0.72, 0.9, gone);
    }
    fragColor = vec4(tonemap(col * 1.1) + dither(), 1.0);
}
"""

SUNSET = PRELUDE + SCENE_FN + """
uniform vec2 u_sun;          // 0..1 of the width and the height; it sets when the music stops
const float HORIZON = 0.86;  // the hazy horizon the sun sinks behind
uniform float u_cloud[40];   // how cloudy each column is, grown from the music (newest on the left)
uniform float u_cfrac;       // fraction of a column the clouds have moved to the right
uniform float u_drift;       // how far the clouds have drifted, in screen widths
uniform float u_presence;    // 1 while music plays, sinks to 0 when it stops
const float COLUMNS = 32.0;
float cloudiness(float x) {
    float fx = clamp(x, 0.0, 1.0) * COLUMNS + 1.0 - u_cfrac;
    int i = int(floor(fx));
    float t = fx - float(i);
    t = t * t * (3.0 - 2.0 * t);
    return mix(u_cloud[clamp(i, 0, 39)], u_cloud[clamp(i + 1, 0, 39)], t);
}
// a quick estimate of the near clouds at a point, for the shadows they cast into the rays
float cloud_shadow(vec2 p, float aspect) {
    vec2 cp = vec2((p.x - u_drift) * aspect, p.y * 4.0);
    float band = smoothstep(0.92, 0.25, p.y);
    float cover = mix(0.84, 0.46, band) - 0.30 * (cloudiness(p.x) - 0.5) + 0.6 * (1.0 - u_presence);
    return clamp((fbm(cp + 0.25, 3) - cover) * 3.2, 0.0, 1.0);
}
vec3 aces(vec3 x) {          // filmic tone curve: soft highlights, rich mid tones
    return clamp((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0);
}
vec3 sky(float y, float dist) {
    // greyish violet high up, warm peach, glowing orange, deep red-orange at the horizon
    vec3 top = vec3(0.16, 0.12, 0.24), high = vec3(0.55, 0.28, 0.30);
    vec3 low = vec3(1.00, 0.40, 0.10), hor = vec3(0.90, 0.20, 0.05);
    vec3 c = mix(top, high, smoothstep(0.0, 0.45, y));
    c = mix(c, low, smoothstep(0.35, 0.80, y));
    c = mix(c, hor, smoothstep(0.80, 1.0, y));
    return c;
}
float density(vec2 p, float c) {
    // soft, wispy cloud density: warped fbm, thinned towards the sun's horizon
    float amp = 0.45 + 0.25 * u_energy.y + 0.12 * u_pulse;     // the music stirs the shapes
    vec2 w = p + amp * vec2(fbm(p * 0.6 + vec2(c * 0.10, 1.3), 3), fbm(p * 0.6 + vec2(5.1, c * 0.08), 3));
    float n = fbm(w, 5);
    n += 0.10 * (vnoise(w * 7.0) - 0.5) + 0.05 * (vnoise(w * 17.0) - 0.5);   // frayed edges
    return n;
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 p = v_uv;                                    // 0..1, top left
    float aspect = u_res.x / u_res.y;
    float c = u_clock;
    float bass = u_energy.x, mid = u_energy.y, treble = u_energy.z, level = u_energy.w;
    vec2 d = (p - u_sun) * vec2(aspect, 1.0);          // in screen heights
    float dist = length(d);
    vec3 col = sky(p.y, dist);
    // light scattered around the sun at several scales (a camera's bloom)
    float glow = 0.55 + 0.30 * bass;
    col += vec3(1.00, 0.55, 0.22) * exp(-dist / 0.45) * 0.45 * glow;
    col += vec3(1.00, 0.70, 0.35) * exp(-dist / 0.16) * 0.55 * glow;
    col += vec3(1.00, 0.88, 0.62) * exp(-dist / 0.05) * 0.9;
    // a bright band of haze along the horizon
    col += vec3(1.0, 0.62, 0.25) * exp(-abs(p.y - HORIZON) / 0.05) * 0.25 * exp(-abs(d.x) / 0.9)
           * (0.3 + 0.7 * u_presence);
    // soft rays, turning slowly around the sun; the spectrum from left (bass) to right
    float th = atan(d.x, -d.y);
    float m = clamp(th / 3.1 + 0.5, 0.0, 1.0);
    float spin = c * 0.12;
    vec2 rd = d / max(dist, 1e-4);
    vec2 r1 = vec2(cos(spin) * rd.x - sin(spin) * rd.y, sin(spin) * rd.x + cos(spin) * rd.y);
    vec2 r2 = vec2(cos(-spin * 0.6) * rd.x - sin(-spin * 0.6) * rd.y, sin(-spin * 0.6) * rd.x + cos(-spin * 0.6) * rd.y);
    float rays = vnoise(r1 * 4.0 + 11.0) * 0.6 + vnoise(r2 * 9.0 + 31.0) * 0.4;
    float sp = spec(m);
    rays = pow(rays, 1.3) * (0.35 + 1.1 * sp) * (0.7 + 0.5 * mid + 0.5 * u_pulse);
    float raymask = smoothstep(0.02, 0.2, dist) * exp(-dist / (0.5 + 0.35 * sp + 0.15 * bass))
                    * smoothstep(1.0, 0.9, p.y);
    // light shafts: the rays reach this point only where no cloud stands between it and the sun
    float lit = 1.0;
    for (int i = 1; i <= 6; i++) {
        vec2 sp = mix(p, u_sun, float(i) / 7.0);
        lit *= 1.0 - 0.85 * cloud_shadow(sp, aspect);
    }
    vec3 rayc = vec3(1.0, 0.72, 0.42) * rays * raymask * 1.05 * lit * u_presence * u_presence;   // gone in silence
    // two layers of clouds drifting from left to right; each lit through its own
    // thickness towards the sun, dark underneath, glowing at thin, sunward edges
    vec2 toSun = normalize(-d + vec2(0.0, 0.001));
    float shade_all = 0.0;
    for (int j = 0; j < 2; j++) {
        int k = 1 - j;                                  // the far, lower layer first
        float fk = float(k);
        float scale = k == 0 ? 1.0 : 1.8;
        // drifting from left to right (the far layer slower); the music decides how
        // cloudy each new stretch of sky coming in from the left is
        vec2 cp = vec2((p.x - u_drift * (1.0 - 0.3 * fk)) * aspect * scale + fk * 7.0, p.y * (4.0 + 2.0 * fk) * scale);
        float band = k == 0 ? smoothstep(0.92, 0.25, p.y) : smoothstep(0.99, 0.66, p.y) * smoothstep(0.40, 0.62, p.y);
        // in silence no new clouds form and the ones there dissolve
        float cover = mix(0.84, 0.46, band) - 0.30 * (cloudiness(p.x) - 0.5) + 0.6 * (1.0 - u_presence);
        float n = density(cp, c);
        float dens = clamp((n - cover) * 3.2, 0.0, 1.0);
        if (dens <= 0.0) continue;
        // optical depth towards the sun
        float od = 0.0;
        vec2 stepv = toSun * vec2(scale * aspect * 0.0 + 1.0, (4.0 + 2.0 * fk) * scale) * 0.025;
        for (int i = 1; i <= 3; i++) od += clamp((fbm(cp + stepv * float(i) * 1.33, 3) - cover) * 3.2, 0.0, 1.0);
        float T = exp(-od * 1.2);
        float forward = exp(-dist / 0.35);              // light shines through near the sun
        vec3 ambient = mix(sky(p.y, dist) * 0.5, vec3(0.32, 0.16, 0.24), 0.5) * (1.0 - 0.35 * dens);
        vec3 sunlit = vec3(1.0, 0.55, 0.25) * (0.45 + 1.5 * forward) * (0.9 + 0.4 * treble);
        vec3 cc = ambient + sunlit * T * (0.35 + 0.65 * (1.0 - dens));
        // silver lining: thin edges right around the sun
        cc += vec3(1.0, 0.82, 0.55) * pow(1.0 - dens, 3.0) * forward * 0.9;
        // far clouds sink into the haze
        cc = mix(cc, sky(p.y, dist) + vec3(0.20, 0.08, 0.02), 0.35 * smoothstep(0.55, 0.95, p.y));
        float alpha = 1.0 - exp(-dens * 3.0);
        col = mix(col, cc, alpha);
        shade_all = max(shade_all, alpha);
    }
    col += rayc * (1.0 - shade_all);              // and never through a cloud
    // the sun: a small disc, a little darker at its rim, behind thin cloud
    float sr = 0.022;
    float disc = smoothstep(sr, sr - 2.0 / u_res.y, dist);
    vec3 sunc = mix(vec3(1.0, 0.80, 0.55), vec3(1.0, 0.98, 0.93), smoothstep(sr, 0.0, dist));
    col = mix(col, sunc * 1.6, disc * (1.0 - 0.6 * shade_all));
    col += vec3(1.0, 0.85, 0.6) * exp(-max(dist - sr, 0.0) / 0.015) * 0.5;
    // after sunset: the sky turns to dusk, deep violet blue above a last red glow
    vec3 dusk = mix(vec3(0.03, 0.03, 0.10), vec3(0.32, 0.10, 0.10), smoothstep(0.3, 1.0, p.y));
    col = mix(col, dusk + col * 0.15, 0.85 * (1.0 - u_presence));
    // a slight vignette, as through a lens
    vec2 vq = v_uv - 0.5;
    col *= 1.0 - 0.25 * dot(vq, vq);
    float lum = dot(col, vec3(0.3, 0.55, 0.15));
    col = max(mix(vec3(lum), col, 1.2), 0.0);
    fragColor = vec4(aces(col * 0.95) + dither(), 1.0);
}
"""

AURORA = PRELUDE + SCENE_FN + """
const int SAMPLES = 90;
uniform float u_ridge[48];   // mountain heights (0..1 above the bottom), the newest on the right
uniform float u_scroll;      // fraction of a point already scrolled to the left
uniform float u_world;       // points scrolled in total, moves the snow's texture along
uniform float u_presence;    // 1 while music plays, sinks to 0 when it stops
const float VISIBLE = 40.0;
float ridge_at(int i) { return u_ridge[clamp(i, 0, 47)]; }
float ridge_y(float x) {      // Catmull-Rom through the points, plus rocky detail
    float fx = x * VISIBLE + u_scroll;
    int i = int(floor(fx));
    float t = fx - float(i);
    float a = ridge_at(i - 1), b = ridge_at(i), c = ridge_at(i + 1), d = ridge_at(i + 2);
    float h = b + 0.5 * t * (c - a + t * (2.0 * a - 5.0 * b + 4.0 * c - d + t * (3.0 * (b - c) + d - a)));
    float wx = (x * VISIBLE + u_world) / VISIBLE;
    h += 0.018 * (fbm(vec2(wx * 9.0, 0.5), 4) - 0.5) + 0.008 * (ridged(vec2(wx * 45.0, 2.0), 3) - 0.4);
    float pr = smoothstep(0.0, 1.0, u_presence);          // in silence the mountains sink away
    return 1.0 - h * pr + 0.04 * (1.0 - pr);
}
// stars that light up at random places and fade away again; new ones appear elsewhere
vec3 blinking(vec2 px, float cell, float density, float size, float pace) {
    vec2 c = floor(px / cell);
    float h = hash12(c);
    float life = u_t * pace * (0.5 + hash12(c + 4.4)) + h * 13.0;
    float gen = floor(life);
    if (hash12(c + gen * 1.7) > density) return vec3(0.0);       // this cell is dark this time
    vec2 pos = (c + 0.15 + 0.7 * vec2(hash12(c + gen + 3.1), hash12(c + gen + 7.7))) * cell;
    vec2 d = (px - pos) / (u_unit * size);
    float on = sin(3.14159 * fract(life));
    vec3 col = mix(vec3(0.75, 0.85, 1.0), vec3(1.0, 0.95, 0.85), hash12(c + gen + 9.4));
    return col * exp(-dot(d, d)) * on * on * (0.5 + 0.8 * hash12(c + gen + 5.5));
}
// the curtain's lower edge: a free curve across the sky, slowly changing its shape
vec2 path(float t, float c, float aspect, float seed) {
    // the sideways terms are strong enough to fold the band back on itself at times
    float x = mix(0.0, 1.0, t) + 0.20 * sin(TAU * (1.1 * t + c * 0.11) + seed) * (0.6 + 0.4 * sin(c * 0.05 + seed))
              + 0.12 * sin(TAU * (0.45 * t - c * 0.07) + 2.0 * seed) + 0.15 * sin(c * 0.04 + seed * 3.0);
    float y = 0.58 + 0.16 * sin(TAU * (0.7 * t + c * 0.09) + seed)
              + 0.09 * sin(TAU * (1.6 * t - c * 0.13) + 3.0 * seed)
              + 0.05 * sin(TAU * (2.9 * t + c * 0.17) + 5.0 * seed);
    return vec2(x * aspect, y);
}
vec3 curtain(vec2 p, float aspect, float c, float seed, float gain, float height) {
    float bass = u_energy.x;
    // where it glows most: one end, wandering slowly along the band
    float peak = 0.5 + 0.45 * sin(c * 0.13 + seed);
    float second = 0.5 + 0.5 * sin(c * 0.07 + seed * 2.0);       // pink or violet at the far end
    vec3 far = mix(vec3(1.0, 0.25, 0.65), vec3(0.55, 0.25, 1.0), second);
    vec3 acc = vec3(0.0);
    vec2 prev = path(0.0, c, aspect, seed);
    for (int i = 1; i <= SAMPLES; i++) {
        float t = float(i) / float(SAMPLES);
        vec2 q = path(t, c, aspect, seed);
        float seg = max(length(q - prev), 1e-3);
        vec2 a = prev, mid = 0.5 * (prev + q);
        prev = q;
        // each piece of the edge sends a ray straight up
        float dx = abs(p.x * aspect - mid.x);
        vec2 pa = vec2(p.x * aspect, p.y) - a, ba = q - a;
        float dseg = length(pa - ba * clamp(dot(pa, ba) / dot(ba, ba), 0.0, 1.0));
        float w = seg * 0.9 + 0.004;
        float side = exp(-dx * dx / (w * w));
        float rim = exp(-dseg / 0.008);
        if (side < 0.01 && rim < 0.01) continue;
        float h = mid.y - p.y;                                     // above the edge
        float H = height * (0.75 + 0.5 * vnoise(vec2(t * 9.0, c * 0.4 + seed)) + 0.45 * bass + 0.2 * u_pulse);
        float prof = smoothstep(-0.015, 0.006, h) * exp(-max(h, 0.0) / H) * smoothstep(H * 3.2, H * 1.1, h);
        float along = abs(t - peak);
        float bright = gain * (0.25 + 2.2 * exp(-along * along / 0.05)) * (0.4 + 1.2 * spec(t)) * (1.0 + 0.5 * u_pulse);
        // colour: yellow-green at the bright end and the lower rim, turquoise, then pink or violet
        float k = clamp(along * 1.4 + max(h, 0.0) / (H * 2.5), 0.0, 1.0);
        vec3 col = mix(vec3(0.75, 1.0, 0.30), vec3(0.25, 1.0, 0.55), smoothstep(0.0, 0.25, k));
        col = mix(col, vec3(0.15, 0.85, 0.85), smoothstep(0.25, 0.55, k));
        col = mix(col, far, smoothstep(0.55, 0.95, k));
        acc += col * bright * (side * prof * (seg / w) + 0.35 * rim);
    }
    // fine rays running upwards
    float rays = 0.65 + 0.55 * vnoise(vec2(p.x * aspect * 120.0 + c * 0.6, seed))
                      * (0.6 + 0.4 * vnoise(vec2(p.x * aspect * 31.0 - c * 0.3, seed + 4.0)));
    return acc * rays * 0.6;
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 p = v_uv;
    float aspect = u_res.x / u_res.y;
    float c = u_clock;
    // deep blue sky, lighter towards the horizon; in silence all deep blue, as at the top
    float pr = u_presence;
    vec3 col = mix(vec3(0.01, 0.06, 0.22), vec3(0.05, 0.22, 0.48), smoothstep(0.0, 1.0, p.y) * pr);
    col += vec3(0.0, 0.18, 0.22) * 0.25 * pr * fbm(vec2(p.x * aspect * 1.5, p.y * 1.5) + c * 0.03, 3);
    // a realistic number of stars: a few faint steady ones, others come and go;
    // in silence they dim to 40 %
    float sdim = 0.4 + 0.6 * pr;
    col += starfield(px, 13.0 * u_unit, 0.06, u_t, 0.7) * 0.5 * sdim;
    col += blinking(px, 34.0 * u_unit, 0.35, 1.1, 0.05) * 1.2 * sdim;
    col += blinking(px + 91.0, 90.0 * u_unit, 0.45, 1.6, 0.03) * 1.4 * sdim;
    // the band of light, and a fainter one further away; it fades out in silence
    vec3 au = vec3(0.0);
    if (pr > 0.002) {
        au = curtain(p, aspect, c, 1.3, 1.0, 0.17);
        au += curtain(p * vec2(1.0, 1.25) - vec2(0.0, 0.32), aspect, c * 0.8, 4.7, 0.35, 0.10);
        au *= pr * pr;
    }
    col += au;
    col += vec3(0.1, 0.6, 0.45) * 0.10 * smoothstep(0.0, 1.5, dot(au, vec3(0.33))) ;
    // a yellow-green glow behind the mountains on the right
    float ry = ridge_y(p.x);
    float glow = exp(-max(ry - p.y, 0.0) / 0.20) * smoothstep(0.30, 0.95, p.x);
    col += vec3(0.65, 0.90, 0.35) * glow * (0.45 + 0.30 * u_energy.w) * pr;
    // the snowy mountains, gently shimmering, with drifting blown snow
    if (p.y > ry - 0.02) {
        float depth = max(p.y - ry, 0.0);
        vec2 sp = vec2((p.x + u_world / VISIBLE) * aspect, p.y);     // the texture moves with the hills
        float slope = fbm(sp * vec2(8.0, 14.0), 5);
        float lightdir = clamp(0.5 + (fbm(sp * vec2(8.0, 14.0) + vec2(0.02, -0.01), 5) - slope) * 18.0, 0.0, 1.0);
        vec3 snow = mix(vec3(0.42, 0.55, 0.70), vec3(0.82, 0.90, 0.98), lightdir);
        snow *= 0.80 + 0.25 * slope;
        float rock = smoothstep(0.60, 0.72, fbm(sp * vec2(60.0, 90.0) + 5.0, 4)) * smoothstep(0.0, 0.10, depth);
        float trees = smoothstep(0.55, 0.68, fbm(sp * vec2(140.0, 200.0) + 9.0, 3)) * smoothstep(0.04, 0.2, depth);
        vec3 m = mix(snow, vec3(0.10, 0.16, 0.22), rock * 0.85);
        m = mix(m, vec3(0.04, 0.08, 0.10), trees * 0.7);
        m *= 1.0 - 0.35 * smoothstep(0.0, 0.25, depth);
        m += vec3(0.2, 0.9, 0.55) * 0.10 * (0.4 + u_energy.w);         // lit by the aurora
        // glitter on the snow and blown snow drifting along the slope
        vec2 g = floor((px + vec2(u_world / VISIBLE * u_res.x, 0.0)) / (3.0 * u_unit));
        float tw = step(0.996, hash12(g)) * pow(max(0.0, sin(u_t * (1.0 + 2.0 * hash12(g + 1.0)) + hash12(g) * 50.0)), 8.0);
        m += vec3(0.9, 0.95, 1.0) * tw * 0.8 * (1.0 - rock);
        float drift = fbm(vec2(sp.x * 4.0 - u_t * 0.05, sp.y * 12.0 + u_t * 0.01), 4);
        m = mix(m, vec3(0.75, 0.85, 0.95), smoothstep(0.55, 0.85, drift) * 0.25 * exp(-depth / 0.06));
        col = mix(col, m, smoothstep(ry, ry + 1.5 / u_res.y, p.y));
    }
    // drifting mist along the ridge
    float mist = fbm(vec2(p.x * aspect * 3.0 - u_t * 0.03, p.y * 9.0), 3);
    col += vec3(0.55, 0.75, 0.85) * 0.10 * mist * exp(-abs(p.y - ry) / 0.035) * pr;
    fragColor = vec4(tonemap(col * 1.2) + dither(), 1.0);
}
"""

# --- Op art ----------------------------------------------------------------------------
OPART = PRELUDE + """
uniform int u_rings;
uniform vec4 u_ring[24];     // radius, centre offset x, y, amplitude of the 7th harmonic
uniform vec4 u_amp[24];      // amplitudes of the 2nd, 3rd, 4th and 5th harmonic
uniform vec3 u_rcol[24];
uniform vec4 u_phase;        // phases of the harmonics 2..5, and their twist from ring to ring
uniform vec4 u_twist;
uniform vec2 u_phase7;       // phase and twist of the 7th
uniform vec4 u_moire;        // centre x, y, pitch, line width
uniform float u_moires;
uniform vec3 u_disc;         // radius, turn, pulse
uniform vec3 u_cream, u_ink, u_dot;
const float TAU = 6.2831853;
void main() {
    vec2 px = v_uv * u_res;
    vec2 c = u_res * 0.5;
    vec3 col = u_cream;
    // the rings, outermost first, each over the ones outside it
    for (int k = 23; k >= 0; k--) {
        if (k >= u_rings) continue;
        vec2 q = px - c - u_ring[k].yz;
        float a = atan(q.y, q.x);
        float fk = float(k);
        vec4 ph = u_phase + u_twist * fk;
        float d = 1.0 + u_amp[k].x * sin(2.0 * a + ph.x) + u_amp[k].y * sin(3.0 * a + ph.y)
                + u_amp[k].z * sin(4.0 * a + ph.z) + u_amp[k].w * sin(5.0 * a + ph.w)
                + u_ring[k].w * sin(7.0 * a + u_phase7.x + u_phase7.y * fk);
        float e = length(q) - u_ring[k].x * d;
        col = mix(col, u_rcol[k], clamp(0.5 - e, 0.0, 1.0));
    }
    // the moiré: thin black rings around a drifting centre
    float dm = length(px - u_moire.xy);
    if (dm < u_moire.z * (u_moires + 0.5)) {
        float r = u_moire.z * max(1.0, floor(dm / u_moire.z + 0.5));
        float line = clamp(u_moire.w * 0.5 - abs(dm - r) + 0.5, 0.0, 1.0);
        col = mix(col, u_ink, 0.55 * line);
    }
    // the checkered disc in the middle
    vec2 q = px - c;
    float dd = length(q);
    float rd = u_disc.x;
    if (dd < rd + 1.0) {
        float row = min(2.0, floor(dd / rd * 3.0));
        float dir = mod(row, 2.0) > 0.5 ? 1.0 : -1.0;
        float a = atan(q.y, q.x) / TAU - u_disc.y * dir;
        float field = floor(fract(a) * 16.0);
        bool dark = mod(field + row, 2.0) > 0.5;
        float edge = clamp(rd - dd + 0.5, 0.0, 1.0);
        col = mix(col, dark ? u_ink : u_cream, edge);
        col = mix(col, u_dot, clamp(rd * 0.18 * (1.0 + u_disc.z) - dd + 0.5, 0.0, 1.0));
    }
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Radio tower: colour fields and radio waves ------------------------------------------
TOWER = PRELUDE + """
uniform vec3 u_ground;
uniform vec4 u_field[3];     // x, y, radius
uniform vec3 u_fcol[3];
uniform vec2 u_tip;
uniform int u_waves;
uniform vec4 u_wave[64];     // radius, alpha, line width
uniform vec3 u_cream;
void main() {
    vec2 px = v_uv * u_res;
    vec3 col = u_ground;
    for (int i = 0; i < 3; i++)
        col = mix(col, u_fcol[i], clamp(u_field[i].z - length(px - u_field[i].xy) + 0.5, 0.0, 1.0));
    float d = length(px - u_tip);
    for (int i = 0; i < 64; i++) {
        if (i >= u_waves) break;
        vec4 wv = u_wave[i];
        float line = clamp(wv.z * 0.5 - abs(d - wv.x) + 0.5, 0.0, 1.0);
        col = mix(col, u_cream, wv.y * line);
    }
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Spirograph: the pens' lines, one instanced segment per pair of points ---------------
TRAIL_VERTEX = """
in vec2 a_corner;
in vec2 a_p0;
in vec2 a_p1;
uniform vec2 u_res;
uniform float u_half, u_flare, u_count;
out vec2 v_px;
flat out vec4 v_seg;
flat out float v_age;
void main() {
    vec2 d = a_p1 - a_p0;
    float len = length(d);
    vec2 dir = len > 1e-4 ? d / len : vec2(1.0, 0.0);
    vec2 nrm = vec2(-dir.y, dir.x);
    float e = u_half * (1.0 + u_flare) + 1.0;
    vec2 pos = a_p0 + dir * len * a_corner.x + nrm * e * (a_corner.y * 2.0 - 1.0);
    v_px = pos;
    v_seg = vec4(a_p0, a_p1);
    v_age = float(gl_InstanceID) / u_count;      // 0: the newest point
    vec2 ndc = pos / u_res * 2.0 - 1.0;
    gl_Position = vec4(ndc.x, -ndc.y, 0.0, 1.0);
}
"""

TRAIL_FRAGMENT = """
in vec2 v_px;
flat in vec4 v_seg;
flat in float v_age;
out vec4 fragColor;
uniform float u_half, u_alpha, u_flare;
uniform vec3 u_pen, u_fresh;
void main() {
    vec2 ba = v_seg.zw - v_seg.xy;
    float len = max(length(ba), 1e-4);
    vec2 nrm = vec2(-ba.y, ba.x) / len;
    float d = abs(dot(v_px - v_seg.xy, nrm));          // no round caps: no bright joints
    float half_width = u_half * (1.0 + u_flare * (1.0 - v_age));
    float a = u_alpha * pow(max(0.0, 1.0 - v_age), 1.6) * clamp(half_width - d + 0.5, 0.0, 1.0);
    vec3 c = mix(u_fresh, u_pen, min(1.0, v_age * 3.0));
    fragColor = vec4(c * a, a);
}
"""

# --- Stripe fan --------------------------------------------------------------------------
STRIPES = PRELUDE + """
uniform vec3 u_night;
uniform int u_stripes;
uniform vec4 u_sa[15];       // side, r_in, r_out, gain
uniform vec4 u_sb[15];       // l_in, l_out, end
uniform vec3 u_scol[15];
uniform vec4 u_geo;          // axis, knee, bend above, bend below
uniform int u_streaks;
uniform vec4 u_streak[64];   // stripe, x from, x to
float edge(float x, vec4 a, float r, float l) {
    float s = pow(max(0.0, (u_geo.y - x) / u_geo.y), a.x < 0.0 ? u_geo.z : u_geo.w);
    float q = min(1.0, s / 0.7);
    float blend = q * q * (3.0 - 2.0 * q);
    return u_geo.x + a.x * (r + (l - r) * blend + l * s * a.w);
}
void main() {
    vec2 px = v_uv * u_res;
    vec3 col = u_night;
    int hit = -1;
    float best = 0.0;
    for (int i = 0; i < 15; i++) {
        if (i >= u_stripes) break;
        vec4 a = u_sa[i], b = u_sb[i];
        float y0 = edge(px.x, a, a.y, b.x), y1 = edge(px.x, a, a.z, b.y);
        float lo = min(y0, y1), hi = max(y0, y1);
        float fl = 1.0 + abs(dFdx(lo)), fh = 1.0 + abs(dFdx(hi));
        float cov = clamp((px.y - lo) / fl + 0.5, 0.0, 1.0) * clamp((hi - px.y) / fh + 0.5, 0.0, 1.0)
                  * clamp(b.z - px.x + 0.5, 0.0, 1.0);
        col = mix(col, u_scol[i], cov);
        if (cov > best) { best = cov; hit = i; }
    }
    if (hit >= 0) {
        vec3 hi = mix(u_scol[hit], vec3(1.0), 0.55);
        for (int k = 0; k < 64; k++) {
            if (k >= u_streaks) break;
            vec4 s = u_streak[k];
            if (int(s.x + 0.5) == hit && px.x >= s.y && px.x <= s.z)
                col = mix(col, hi, 0.8 * (px.x - s.y) / max(1.0, s.z - s.y) * best);
        }
    }
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Ray wreath: pleated rays around a yellow core -----------------------------------
RAYWREATH = PRELUDE + """
uniform vec3 u_night, u_deep, u_main, u_pale, u_core;
uniform vec4 u_geo;          // centre x, y, reach, core radius
uniform int u_rays;
uniform vec4 u_ray[64];      // start angle (0..TAU), width, level
const float TAU = 6.2831853;
vec4 grad(float t, float light) {
    // colour and opacity along a ray, as the cairo gradient
    vec4 s0 = vec4(u_core, 0.0);
    vec4 s1 = vec4(u_core, 0.9 * light);
    vec4 s2 = vec4(mix(u_pale, u_core, 0.3 * light), 0.85 * light + 0.1);
    vec4 s3 = vec4(mix(u_main, u_pale, 0.5 * light), 0.9);
    vec4 s4 = vec4(u_deep, 0.0);
    if (t < 0.06) return mix(s0, s1, t / 0.06);
    if (t < 0.22) return mix(s1, s2, (t - 0.06) / 0.16);
    if (t < 0.5) return mix(s2, s3, (t - 0.22) / 0.28);
    return mix(s3, s4, clamp((t - 0.5) / 0.5, 0.0, 1.0));
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 q = px - u_geo.xy;
    float r = length(q);
    float th = atan(q.y, q.x);
    vec3 col = u_night;
    for (int i = 0; i < 64; i++) {
        if (i >= u_rays) break;
        vec4 ray = u_ray[i];
        float span = ray.y;
        float d = mod(th - ray.x, TAU);
        float r1 = u_geo.z * (0.55 + 0.45 * ray.z);
        float cov = clamp(min(d, span - d) * r + 0.5, 0.0, 1.0) * clamp(r1 - r + 0.5, 0.0, 1.0);
        if (cov <= 0.0) continue;
        float light = 0.35 + 0.65 * ray.z;
        vec4 g = grad(r / r1, light);
        col = mix(col, g.rgb, g.a * cov);
        float shade = clamp((span * 0.4 - d) * r + 0.5, 0.0, 1.0);
        col = mix(col, u_night, 0.45 * shade * cov);
        float lit = clamp((d - span * 0.88) * r + 0.5, 0.0, 1.0);
        col = mix(col, vec3(1.0), 0.10 * light * lit * cov);
    }
    // the core
    float t = r / max(1.0, u_geo.w);
    vec4 c = t < 0.4 ? mix(vec4(1.0, 0.98, 0.8, 0.95), vec4(u_core, 0.4), t / 0.4)
                     : mix(vec4(u_core, 0.4), vec4(u_core, 0.0), clamp((t - 0.4) / 0.6, 0.0, 1.0));
    col = mix(col, c.rgb, c.a);
    // vignette
    float v = clamp((r - u_res.y * 0.3) / (length(u_res) * 0.6 - u_res.y * 0.3), 0.0, 1.0);
    col = mix(col, vec3(0.0, 0.0, 0.05), 0.6 * v);
    fragColor = vec4(col + dither(), 1.0);
}
"""

# a layer drawn with cairo, scaled about a point (cairo ARGB32, premultiplied)
ZOOM_OVERLAY = PRELUDE + """
uniform sampler2D u_tex;
uniform vec3 u_zoom;         // centre x, y (0..1), scale
void main() {
    vec2 uv = u_zoom.xy + (v_uv - u_zoom.xy) / u_zoom.z;
    fragColor = texture(u_tex, uv).bgra;
}
"""

# --- Resonance: rays, the dark inside of the loops, the loops and the core -----------
RESONANCE = PRELUDE + """
uniform vec3 u_inner, u_outer, u_line, u_hot;
uniform vec4 u_geo;          // centre x, y, tilt, core radius
uniform float u_rv[120];     // brightness of each ray, from the top clockwise
uniform float u_rr[120];     // and how far out it reaches
uniform int u_loops;
uniform vec4 u_loop[32];     // size, brightness, line width
uniform vec3 u_lcol[32];
uniform vec4 u_look;         // shadow size, shade, halo, ray width
const float TAU = 6.2831853;
const int RAYS = 120;
vec3 tint(float v) { return mix(u_line, u_hot, pow(clamp((v - 0.35) / 0.65, 0.0, 1.0), 1.5)); }
void main() {
    vec2 px = v_uv * u_res;
    vec3 col = bg(u_inner, u_outer);
    vec2 q = px - u_geo.xy;
    float ca = cos(u_geo.z), sa = sin(u_geo.z);
    vec2 m = vec2(q.x * ca + q.y * sa, -q.x * sa + q.y * ca);    // in the magnet's frame
    float r = length(q);
    float core = u_geo.w;
    // the rays
    float a = fract(atan(m.x, -m.y) / TAU) * float(RAYS);
    int j = int(floor(a + 0.5)) % RAYS;
    float spacing = TAU * r / float(RAYS);
    float dpx = abs(a - floor(a + 0.5)) * spacing;
    float cov = clamp(u_look.w * 0.5 - dpx + 0.5, 0.0, 1.0);
    cov = mix(min(1.0, u_look.w / max(spacing, 1e-3)), cov, smoothstep(1.5, 3.0, spacing));
    float v = u_rv[j];
    float d = max(0.0, r - core * 1.3);
    float alpha = min(1.0, 0.06 + 0.6 * v * exp(-d / u_rr[j]));
    col = mix(col, tint(v), cov * alpha * step(core * 1.3, r));
    // the dark inside of the loops: a field line r = size * sin^2(theta) has x^2 / r^3 = 1 / size
    // (in this form the distance to it stays right near the axis, where no line runs)
    float g = m.x * m.x / max(r * r * r, 1e-6);
    float fw = max(fwidth(g), 1e-12);
    col = mix(col, u_outer, u_look.y * clamp((g - 1.0 / u_look.x) / (fw * 3.0) + 0.5, 0.0, 1.0));
    // the loops and the beat's field lines
    for (int k = 0; k < 32; k++) {
        if (k >= u_loops) break;
        vec4 l = u_loop[k];
        float line = clamp(l.z * 0.5 - abs(g - 1.0 / l.x) / fw + 0.5, 0.0, 1.0);
        col = mix(col, u_lcol[k], line * min(1.0, 0.2 + 0.65 * l.y));
    }
    // the core: a black disc in a blue halo
    float t = clamp((r - core) / (core * 1.4), 0.0, 1.0);
    vec3 hc = t < 0.25 ? mix(u_hot, u_line, t / 0.25) : u_line;
    float ha = t < 0.25 ? mix(0.55, 0.45, t / 0.25) : mix(0.45, 0.0, (t - 0.25) / 0.75);
    col = mix(col, hc, min(1.0, ha * u_look.z) * step(core, r) * step(r, core * 2.4));
    col = mix(col, vec3(0.0, 0.0, 0.01), clamp(core - r + 0.5, 0.0, 1.0));
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Kaleidoscope: the frame's wavy lines and the rings of wavy lines -----------------------
KALEIDOSCOPE = PRELUDE + """
uniform vec3 u_ground;
uniform vec2 u_centre;
uniform vec4 u_frame;        // half width, half height, power, line width
uniform vec4 u_fcol;         // colour, opacity
uniform int u_lines;
uniform vec4 u_line[24];     // lobes, centre, depth, phase
uniform float u_mod[24];     // phase of the slow modulation
uniform int u_rings;
uniform vec4 u_ra[5];        // radius, sides, roundness, turn
uniform vec4 u_rb[5];        // lobes n1, n2, n3, blend
uniform vec4 u_rc[5];        // depth a1, phase p1, depth a2, phase p2
uniform vec4 u_rd[5];        // lines, opacity, width, twist
uniform vec3 u_c0[5], u_c1[5];
const float TAU = 6.2831853;
float shape(float a, float sides, float roundness) {
    float seg = TAU / sides;
    float poly = cos(seg * 0.5) / cos(mod(a, seg) - seg * 0.5);
    return mix(poly, 1.0, roundness);
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 q = px - u_centre;
    vec3 col = u_ground;
    float rho = length(q);
    float ang = atan(q.y, q.x);
    // the frame: wavy lines in the frame's own coordinate (1: its edge)
    float fq = pow(pow(abs(q.x / u_frame.x), u_frame.z) + pow(abs(q.y / u_frame.y), u_frame.z), 1.0 / u_frame.z);
    for (int i = 0; i < 24; i++) {
        if (i >= u_lines) break;
        vec4 l = u_line[i];
        float d = fq - (l.y + l.z * sin(l.x * ang + l.w) * (0.75 + 0.25 * sin(3.0 * ang + u_mod[i])));
        float fw = max(fwidth(d), 1e-6);
        col += u_fcol.rgb * u_fcol.a * clamp(u_frame.w * 0.5 - abs(d) / fw + 0.5, 0.0, 1.0);
    }
    // the rings: line j of a ring is the same wave, TAU * j / lines further on
    float half_w = u_frame.w * 0.4;
    for (int k = 0; k < 5; k++) {
        if (k >= u_rings) break;
        vec4 ra = u_ra[k], rb = u_rb[k], rc = u_rc[k];
        float depth = rc.x + rc.z;
        float width = u_rd[k].z, twist = u_rd[k].w;
        if (rho < ra.x * (1.0 - width) * 0.55 * (1.0 - depth) - 2.0 || rho > ra.x * (1.0 + depth) + 2.0) continue;
        float a = mod(ang - ra.w, TAU);
        float seg = TAU / ra.y;
        // the three waves as rotating (sin, cos) pairs
        vec2 w1 = vec2(sin(rb.x * a + rc.y), cos(rb.x * a + rc.y));
        vec2 w2 = vec2(sin(rb.y * a + rc.y), cos(rb.y * a + rc.y));
        vec2 w3 = vec2(sin(rb.z * a + rc.w), cos(rb.z * a + rc.w));
        int n = int(u_rd[k].x + 0.5);
        float dd = 3.1415927 / u_rd[k].x;
        float du = 1.0 / max(1.0, u_rd[k].x - 1.0);
        vec2 r1 = vec2(sin(dd), cos(dd));
        vec2 r3 = vec2(sin(-2.0 * dd), cos(-2.0 * dd));
        vec2 light = vec2(0.0);
        for (int j = 0; j < 64; j++) {
            if (j >= n) break;
            float wave = rc.x * mix(w1.x, w2.x, rb.w) + rc.z * w3.x;
            float dwave = rc.x * mix(rb.x * w1.y, rb.y * w2.y, rb.w) + rc.z * rb.z * w3.y;
            // line j: smaller by width and turned by twist over the ring
            float u = float(j) * du;
            float x = mod(a - twist * u, seg) - seg * 0.5;
            float poly = cos(seg * 0.5) / cos(x);
            float base = ra.x * (1.0 - width * u) * mix(poly, 1.0, ra.z);
            float slope = ra.x * (1.0 - width * u) * (1.0 - ra.z) * poly * tan(x);
            float r = base * (1.0 + wave);
            float dr = slope * (1.0 + wave) + base * dwave;
            float dist = abs(rho - r) / sqrt(1.0 + dr * dr / max(rho * rho, 1.0));
            float cov = clamp(half_w - dist + 0.5, 0.0, 1.0);
            if ((j & 1) == 0) light.x += cov; else light.y += cov;
            w1 = vec2(w1.x * r1.y + w1.y * r1.x, w1.y * r1.y - w1.x * r1.x);
            w2 = vec2(w2.x * r1.y + w2.y * r1.x, w2.y * r1.y - w2.x * r1.x);
            w3 = vec2(w3.x * r3.y + w3.y * r3.x, w3.y * r3.y - w3.x * r3.x);
        }
        col += (u_c0[k] * light.x + u_c1[k] * light.y) * u_rd[k].y;
    }
    fragColor = vec4(min(col, vec3(1.0)) + dither(), 1.0);
}
"""

# --- Mandala: the ornaments, drawn once with cairo into an atlas (one tile per
#     ornament, a cell wide), laid around the rings in log-polar coordinates ---------------
MANDALA = PRELUDE + """
uniform sampler2D u_atlas;
uniform vec4 u_geo;          // centre x, y, unit (pixels), aspect
uniform vec4 u_core;         // radius, rim brightness, depth of a ring (log), -
uniform vec3 u_rim;
uniform vec3 u_tiles;        // tile height, padding, atlas height (texels)
uniform int u_rings;
uniform vec4 u_ra[24];       // inner radius, repeats, tile, turn
uniform vec4 u_rb[24];       // brightness, light, opacity, fill
uniform vec3 u_rcol[24];
const float TAU = 6.2831853;
vec3 tone(vec3 c, float t) {
    return t < 0.5 ? c * (0.25 + 1.5 * t) : mix(c, vec3(1.0), (t - 0.5) * 0.9);
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 q = (px - u_geo.xy) / u_geo.z;
    q.x /= u_geo.w;
    float rho2 = max(dot(q, q), 1e-8);
    float lr = 0.5 * log(rho2);
    float ang = atan(q.y, q.x);
    // derivatives of the angle and the log radius without the jump of atan
    vec2 qx = dFdx(q), qy = dFdy(q);
    vec2 dang = vec2(q.x * qx.y - q.y * qx.x, q.x * qy.y - q.y * qy.x) / rho2;
    vec2 dlr = vec2(dot(q, qx), dot(q, qy)) / rho2;
    float ln = u_core.z;
    vec3 col = vec3(0.0);
    for (int k = 0; k < 24; k++) {
        if (k >= u_rings) break;
        vec4 ra = u_ra[k], rb = u_rb[k];
        float v = (lr - log(ra.x)) / ln;
        // the ring's colour thinly inside it, over the rings beneath
        float inside = clamp(0.5 - v * ln / max(length(dlr), 1e-6), 0.0, 1.0);
        col = mix(col, min(u_rcol[k] * rb.x, vec3(1.0)), rb.w * inside);
        if (v < 0.0 || v > 1.0 || rb.x <= 0.005 || rb.z <= 0.003) continue;
        float x = (ang - ra.w) * ra.y / TAU;                 // in cells, the texture repeats
        float y = (ra.z * (u_tiles.x + u_tiles.y) + 0.5 * u_tiles.y + v * u_tiles.x) / u_tiles.z;
        float sy = u_tiles.x / (ln * u_tiles.z);
        vec4 t = textureGrad(u_atlas, vec2(x, y), vec2(dang.x * ra.y / TAU, dlr.x * sy),
                             vec2(dang.y * ra.y / TAU, dlr.y * sy));
        if (t.a <= 0.001) continue;
        float shade = t.r / t.a;
        vec3 c = min(tone(u_rcol[k], min(1.0, shade * (1.0 + rb.y))) * rb.x, vec3(1.0));
        col = mix(col, c, t.a * rb.z);
    }
    // the hole: almost black, with a dark red rim that flashes on the beat
    float r = sqrt(rho2) / (u_core.x * 1.25);
    vec3 hole = vec3(0.03, 0.0, 0.02);
    vec4 g = r < 0.42 ? vec4(hole, 1.0)
           : r < 0.62 ? mix(vec4(hole, 1.0), vec4(u_rim, min(1.0, u_core.y)), (r - 0.42) / 0.2)
           : mix(vec4(u_rim, min(1.0, u_core.y)), vec4(u_rim, 0.0), clamp((r - 0.62) / 0.38, 0.0, 1.0));
    col = mix(col, g.rgb, g.a);
    fragColor = vec4(col + dither(), 1.0);
}
"""

# --- Tile flight: tiles as instanced quads with a glow around them -----------------------
QUAD_VERTEX = """
in vec2 a_corner;
in vec4 a_q0;                // corners 0 and 1
in vec4 a_q1;                // corners 2 and 3
in vec4 a_col;               // colour, opacity
in vec4 a_glow;              // glow width, glow strength
uniform vec2 u_res;
out vec2 v_px;
flat out vec4 v_q0;
flat out vec4 v_q1;
flat out vec4 v_col;
flat out vec4 v_glow;
void main() {
    vec2 lo = min(min(a_q0.xy, a_q0.zw), min(a_q1.xy, a_q1.zw)) - a_glow.x * 2.0 - 1.0;
    vec2 hi = max(max(a_q0.xy, a_q0.zw), max(a_q1.xy, a_q1.zw)) + a_glow.x * 2.0 + 1.0;
    vec2 pos = mix(lo, hi, a_corner);
    v_px = pos; v_q0 = a_q0; v_q1 = a_q1; v_col = a_col; v_glow = a_glow;
    vec2 ndc = pos / u_res * 2.0 - 1.0;
    gl_Position = vec4(ndc.x, -ndc.y, 0.0, 1.0);
}
"""

QUAD_FRAGMENT = """
in vec2 v_px;
flat in vec4 v_q0;
flat in vec4 v_q1;
flat in vec4 v_col;
flat in vec4 v_glow;
out vec4 fragColor;
// distance to a convex quad, negative inside
float edge(vec2 p, vec2 a, vec2 b, float s) {
    vec2 e = b - a;
    float l = max(length(e), 1e-4);
    return s * (e.x * (p.y - a.y) - e.y * (p.x - a.x)) / l;
}
float quad(vec2 p) {
    vec2 c0 = v_q0.xy, c1 = v_q0.zw, c2 = v_q1.xy, c3 = v_q1.zw;
    vec2 e = c1 - c0, g = c2 - c0;
    float s = (e.x * g.y - e.y * g.x) > 0.0 ? -1.0 : 1.0;    // either winding
    return max(max(edge(p, c0, c1, s), edge(p, c1, c2, s)), max(edge(p, c2, c3, s), edge(p, c3, c0, s)));
}
void main() {
    float d = quad(v_px);
    float fill = clamp(0.5 - d, 0.0, 1.0);
    float glow = v_glow.x > 0.5 ? v_glow.y * exp(-3.0 * max(d, 0.0) / v_glow.x) * (1.0 - fill) : 0.0;
    vec3 gc = mix(v_col.rgb, vec3(1.0), 0.3);
    float a = v_col.a;
    // premultiplied: the tile over what lies behind, its glow added
    fragColor = vec4(v_col.rgb * fill * a + gc * glow * a, fill * a);
}
"""

# --- World clock: the turning relief map and the light rays -------------------------------
WORLD = PRELUDE + """
uniform sampler2D u_map;
uniform vec4 u_geo;          // map offset x, top y, width, height
uniform int u_rays;
uniform vec4 u_ray[28];      // x, y, angle, half width
uniform vec4 u_rlen[28];     // length, alpha, where the light starts, has faded to 45 % (0..1 of it)
uniform vec4 u_halo;         // x, y, inner radius, alpha
uniform vec3 u_vig;          // inner radius, outer radius, strength
const float PI = 3.14159265;
float along(float t, vec4 l) {
    float peak = min(0.95, l.z + (1.0 - l.z) * 0.15);
    if (t <= l.z || t >= 1.0) return 0.0;
    if (t < peak) { float u = (t - l.z) / (peak - l.z); return u * u * (3.0 - 2.0 * u); }
    if (t < l.w) return mix(1.0, 0.45, (t - peak) / (l.w - peak));
    return mix(0.45, 0.0, (t - l.w) / (1.0 - l.w));
}
void main() {
    vec2 px = v_uv * u_res;
    vec2 m = vec2(fract((px.x - u_geo.x) / u_geo.z), clamp((px.y - u_geo.y) / u_geo.w, 0.0, 1.0));
    vec3 col = texture(u_map, m).bgr;
    float hd = length(px - u_halo.xy) / u_halo.z;
    float light = 0.0;
    if (hd > 0.9 && hd < 1.7) {
        float t = (hd - 0.9) / 0.8;
        light += u_halo.w * (t < 0.25 ? t / 0.25 : 1.0 - (t - 0.25) / 0.75);
    }
    for (int i = 0; i < 28; i++) {
        if (i >= u_rays) break;
        vec4 r = u_ray[i];
        vec2 q = px - r.xy;
        float d = max(1.0, length(q));
        float f = along(d / u_rlen[i].x, u_rlen[i]) * u_rlen[i].y;
        if (f <= 0.0) continue;
        float da = abs(mod(atan(q.y, q.x) - r.z + PI, 2.0 * PI) - PI) / r.w;
        light += f * exp(-1.6 * da * da);   // a soft, bell-shaped cross-section
    }
    col += light;                            // bright rays burn out to white
    float v = clamp((length(px - u_res * 0.5) - u_vig.x) / (u_vig.y - u_vig.x), 0.0, 1.0);
    col *= 1.0 - u_vig.z * v;
    fragColor = vec4(min(col, 1.0) + dither(), 1.0);
}
"""

FLOATS_PER_SHAPE = 20


class Context:
    """GL state shared by all renderers of one GLArea."""

    def __init__(self, es):
        self.gl = gl = G.GL(es)
        self._programs = {}
        # one quad: fullscreen passes and the corners of instanced shapes
        self.quad_vao = gl.vertex_array()
        gl.glBindVertexArray(self.quad_vao)
        self.quad_buf = gl.buffer()
        gl.glBindBuffer(G.ARRAY_BUFFER, self.quad_buf)
        quad = array("f", (0, 0, 1, 0, 0, 1, 1, 1))
        gl.glBufferData(G.ARRAY_BUFFER, len(quad) * 4, quad.buffer_info()[0], G.STATIC_DRAW)
        gl.glEnableVertexAttribArray(0)
        gl.glVertexAttribPointer(0, 2, G.FLOAT, 0, 8, None)
        # instanced shapes
        self.shape_vao = gl.vertex_array()
        gl.glBindVertexArray(self.shape_vao)
        gl.glBindBuffer(G.ARRAY_BUFFER, self.quad_buf)
        gl.glEnableVertexAttribArray(0)
        gl.glVertexAttribPointer(0, 2, G.FLOAT, 0, 8, None)
        self.shape_buf = gl.buffer()
        gl.glBindBuffer(G.ARRAY_BUFFER, self.shape_buf)
        for k in range(5):
            gl.glEnableVertexAttribArray(1 + k)
            gl.glVertexAttribPointer(1 + k, 4, G.FLOAT, 0, FLOATS_PER_SHAPE * 4, k * 16)
            gl.glVertexAttribDivisor(1 + k, 1)
        gl.glBindVertexArray(0)
        self.quads_vao = self.quads_buf = None    # made on first use (draw_quads)
        self.layers = {}                 # name -> [key, texture]
        self.width = self.height = 1
        self.fbo = 0

    def program(self, name, fragment, vertex=VERTEX,
                attributes=("a_pos",)):
        prog = self._programs.get(name)
        if prog is None:
            prog = self._programs[name] = self.gl.program(vertex, fragment, attributes)
        return prog

    def shapes_program(self):
        return self.program("shapes", SHAPES_FRAGMENT, SHAPES_VERTEX,
                            ("a_corner", "a_p", "a_s", "a_c0", "a_c1", "a_c2"))

    # -- drawing helpers ----------------------------------------------------------------
    def begin(self, width, height, fbo):
        self.width, self.height, self.fbo = width, height, fbo
        gl = self.gl
        for _ in range(16):              # errors left behind by others
            if gl.glGetError() == G.NO_ERROR:
                break
        gl.glViewport(0, 0, width, height)
        gl.glDisable(G.DEPTH_TEST)
        gl.glDisable(G.BLEND)

    def fullscreen(self, prog):
        prog.set("u_res", self.width, self.height)
        self.gl.glBindVertexArray(self.quad_vao)
        self.gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)

    def background(self, inner=(0.07, 0.07, 0.085), outer=(0.02, 0.02, 0.03)):
        prog = self.program("background", BACKGROUND).use()
        prog.set("u_inner", *inner)
        prog.set("u_outer", *outer)
        self.gl.glDisable(G.BLEND)
        self.fullscreen(prog)

    def blend(self, mode):
        gl = self.gl
        if mode is None:
            gl.glDisable(G.BLEND)
            return
        gl.glEnable(G.BLEND)
        gl.glBlendEquation(G.MAX if mode == "max" else G.FUNC_ADD)
        if mode in ("add", "max"):
            gl.glBlendFunc(G.ONE, G.ONE)
        elif mode == "screen":
            gl.glBlendFunc(G.ONE, G.ONE_MINUS_SRC_COLOR)
        else:
            gl.glBlendFunc(G.ONE, G.ONE_MINUS_SRC_ALPHA)

    def layer(self, name, key, draw):
        """A texture drawn with cairo (``draw(cr, w, h)``) at the current size,
        redrawn only when ``key`` or the size changes."""
        w, h = self.width, self.height
        full_key = (key, w, h)
        entry = self.layers.get(name)
        if entry is None:
            entry = self.layers[name] = [None, self.gl.texture()]
        if entry[0] != full_key:
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            cr = cairo.Context(surf)
            draw(cr, w, h)
            surf.flush()
            self.gl.upload_rgba(entry[1], w, h, surf.get_data())
            entry[0] = full_key
        return entry[1]

    def composite(self, tex):
        prog = self.program("overlay", OVERLAY).use()
        self.gl.bind_texture(0, tex)
        prog.set_int("u_tex", 0)
        self.blend("over")
        self.fullscreen(prog)
        self.blend(None)

    def footer(self, caption, family="Sans"):
        if caption:
            self.composite(self.layer("footer", (caption, family),
                                      lambda cr, w, h: visuals.footer(cr, w, h, caption, family)))

    def draw_shapes(self, data, mode="over", res=None, unit=1.0):
        """Draw instanced shapes; ``res`` is the target size in shape units
        (default: pixels), ``unit`` the screen pixels per unit."""
        n = len(data) // FLOATS_PER_SHAPE
        if not n:
            return
        gl = self.gl
        prog = self.shapes_program().use()
        prog.set("u_res", *(res or (self.width, self.height)))
        prog.set("u_unit", unit)
        gl.glBindVertexArray(self.shape_vao)
        gl.glBindBuffer(G.ARRAY_BUFFER, self.shape_buf)
        gl.glBufferData(G.ARRAY_BUFFER, len(data) * 4, data.buffer_info()[0], G.STREAM_DRAW)
        self.blend(mode)
        gl.glDrawArraysInstanced(G.TRIANGLE_STRIP, 0, 4, n)
        self.blend(None)

    def draw_quads(self, data):
        """Draw instanced convex quads, 16 floats each: four corners, colour
        and opacity, glow width and strength, two unused (see QUAD_VERTEX)."""
        n = len(data) // 16
        if not n:
            return
        gl = self.gl
        if self.quads_vao is None:
            self.quads_vao = gl.vertex_array()
            gl.glBindVertexArray(self.quads_vao)
            gl.glBindBuffer(G.ARRAY_BUFFER, self.quad_buf)
            gl.glEnableVertexAttribArray(0)
            gl.glVertexAttribPointer(0, 2, G.FLOAT, 0, 8, None)
            self.quads_buf = gl.buffer()
            gl.glBindBuffer(G.ARRAY_BUFFER, self.quads_buf)
            for k in range(4):
                gl.glEnableVertexAttribArray(1 + k)
                gl.glVertexAttribPointer(1 + k, 4, G.FLOAT, 0, 64, k * 16)
                gl.glVertexAttribDivisor(1 + k, 1)
        prog = self.program("quads", QUAD_FRAGMENT, QUAD_VERTEX,
                            ("a_corner", "a_q0", "a_q1", "a_col", "a_glow")).use()
        prog.set("u_res", self.width, self.height)
        gl.glBindVertexArray(self.quads_vao)
        gl.glBindBuffer(G.ARRAY_BUFFER, self.quads_buf)
        gl.glBufferData(G.ARRAY_BUFFER, len(data) * 4, data.buffer_info()[0], G.STREAM_DRAW)
        self.blend("over")
        gl.glDrawArraysInstanced(G.TRIANGLE_STRIP, 0, 4, n)
        self.blend(None)
        gl.glBindVertexArray(0)

    def free(self):
        gl = self.gl
        for prog in self._programs.values():
            prog.free()
        for _key, tex in self.layers.values():
            gl.delete_texture(tex)
        gl.delete_buffer(self.quad_buf)
        gl.delete_buffer(self.shape_buf)
        gl.delete_vertex_array(self.quad_vao)
        gl.delete_vertex_array(self.shape_vao)
        if self.quads_vao is not None:
            gl.delete_buffer(self.quads_buf)
            gl.delete_vertex_array(self.quads_vao)
            self.quads_vao = self.quads_buf = None
        self._programs, self.layers = {}, {}


class Shapes:
    """Collects instanced shapes: rectangles, round-capped lines and discs."""

    def __init__(self):
        self.data = array("f")

    def rect(self, x0, y0, x1, y1, rgba):
        self.data.extend((x0, y0, x1, y1, 0, 0, 0, 0, *rgba, 0, 0, 0, 0, 0, 0, 0, 0))

    def line(self, x0, y0, x1, y1, width, rgba):
        self.data.extend((x0, y0, x1, y1, width / 2, 1, 0, 0, *rgba, 0, 0, 0, 0, 0, 0, 0, 0))

    def disc(self, x, y, r, inner, outer=None, middle=None, mid=0.5):
        if outer is None:
            outer = middle = inner
        elif middle is None:
            middle = tuple((a + b) / 2 for a, b in zip(inner, outer))
        self.data.extend((x, y, x, y, r, 2, mid, 0, *inner, *middle, *outer))

    def glow(self, x, y, r, rgba):
        self.data.extend((x, y, x, y, r, 3, 0, 0, *rgba, 0, 0, 0, 0, 0, 0, 0, 0))


class Renderer:
    """Draws one style; ``render`` is called with the GL context current."""

    def __init__(self, ctx, style):
        self.ctx, self.style, self.gl = ctx, style, ctx.gl

    def render(self, f):
        raise NotImplementedError

    def free(self):
        pass


class BlankRenderer(Renderer):
    def render(self, f):
        self.ctx.background()
        if f.caption:
            self.ctx.composite(self.ctx.layer(
                "caption", f.caption,
                lambda cr, w, h: visuals.caption(cr, w, h, f.caption, alpha=0.35)))


class GlowRenderer(Renderer):
    def render(self, f):
        ctx = self.ctx
        h = ctx.height
        waves = self.style.params(f, h)
        prog = ctx.program("glow", GLOW).use()
        prog.set("u_inner", 0.06, 0.08, 0.13)
        prog.set("u_outer", 0.02, 0.025, 0.04)
        prog.set("u_lw", max(1.5, h / 300))
        prog.set_int("u_count", len(waves))
        if waves:
            prog.set_array("u_col", [c for wv in waves for c in wv[0]], 3)
            prog.set_array("u_wave", [v for wv in waves for v in wv[1:5]], 4)
            prog.set_array("u_amp", [wv[5] for wv in waves], 1)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)


class BarsRenderer(Renderer):
    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.tex = self.gl.texture(G.NEAREST)

    def render(self, f):
        ctx, gl = self.ctx, self.gl
        w, h = ctx.width, ctx.height
        n = len(f.bands)
        margin_x, top, bottom = w * 0.06, h * 0.08, h * 0.14
        area_w, area_h = w - 2 * margin_x, h - top - bottom
        gap = max(1.0, area_w / n * 0.18)
        bw = area_w / n - gap
        seg_h = max(3.0, area_h / 32)
        segs = max(4, int(area_h / seg_h))
        seg_gap = max(1.0, seg_h * 0.25)
        gl.upload_floats(self.tex, list(f.bands) + list(f.peaks), n, 2)
        prog = ctx.program("bars", BARS).use()
        prog.set("u_inner", 0.07, 0.07, 0.085)
        prog.set("u_outer", 0.02, 0.02, 0.03)
        gl.bind_texture(0, self.tex)
        prog.set_int("u_data", 0)
        prog.set_int("u_n", n)
        prog.set("u_box", margin_x, top, area_w, area_h)
        prog.set("u_bar", gap, bw)
        prog.set("u_seg", seg_h, segs, seg_gap)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)

    def free(self):
        self.gl.delete_texture(self.tex)


class ScopeRenderer(Renderer):
    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.tex = self.gl.texture(G.NEAREST)

    def render(self, f):
        ctx, gl = self.ctx, self.gl
        wave = f.wave if len(f.wave) >= 2 else [0.0, 0.0]
        gl.upload_floats(self.tex, wave, len(wave), 1)
        prog = ctx.program("scope", SCOPE).use()
        gl.bind_texture(0, self.tex)
        prog.set_int("u_wave", 0)
        prog.set_int("u_n", len(wave))
        prog.set("u_amp", ctx.height * 0.38)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)

    def free(self):
        self.gl.delete_texture(self.tex)


class NebulaRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        ctx.background(*st.BG)
        ctx.footer(f.caption, self.style.font)
        cx, cy, scale = w / 2, h / 2, min(w, h)
        sh = Shapes()
        for x, y, nx, ny, size, col, fade in st.step(f):
            sh.line(cx + x * scale, cy + y * scale,
                    cx + (nx + (nx - x) * 4) * scale, cy + (ny + (ny - y) * 4) * scale,
                    max(0.6, size * 0.7), (*col, 0.35 * fade))
            sh.disc(cx + nx * scale, cy + ny * scale, size, (*col, 0.8 * fade))
        for ox, oy, r in st.orbs(f, w, h):
            sh.disc(ox, oy, r, (1.0, 0.75, 0.85, 0.35), (1.0, 0.75, 0.85, 0.0))
        sh.disc(cx, cy, st.core(f, w, h), (1, 1, 1, 0.95), (*f.accent, 0.0),
                middle=(1.0, 0.80, 0.90, 0.55), mid=0.15)
        ctx.draw_shapes(sh.data, "add")


class VURenderer(Renderer):
    def render(self, f):
        ctx, st, gl = self.ctx, self.style, self.gl
        w, h = ctx.width, ctx.height
        meters = st.meters(w, h)

        def faces(cr, w, h):
            visuals.background(cr, w, h)
            for x, y, mw, mh, _ch, name in meters:
                st.face(cr, x, y, mw, mh, name)

        def glass(cr, w, h):
            for x, y, mw, mh, _ch, _name in meters:
                st.glass(cr, x, y, mw, mh)
            visuals.footer(cr, w, h, f.caption)

        ctx.composite(ctx.layer("vu-faces", "faces", faces))
        for x, y, mw, mh, ch, _name in meters:
            sh = Shapes()
            lx, ly, lr, lit = st.led(x, y, mw, mh, f.peak_db[ch] > -1.0)
            sh.disc(lx, ly, lr, (*lit, 1.0))
            ctx.draw_shapes(sh.data)
            cx, cy, ex, ey, width = st.needle(x, y, mw, mh, f.vu[ch] - st.REF_DBFS)
            sh = Shapes()
            sh.line(cx + 3, cy + 3, ex + 3, ey + 3, max(1.5, mh / 70), (0, 0, 0, 0.18))
            sh.line(cx, cy, ex, ey, width, (0.08, 0.06, 0.05, 1.0))
            gl.glEnable(G.SCISSOR_TEST)
            gl.glScissor(int(x), int(h - (y + mh)), int(math.ceil(mw)), int(math.ceil(mh)))
            ctx.draw_shapes(sh.data)
            gl.glDisable(G.SCISSOR_TEST)
        ctx.composite(ctx.layer("vu-glass", f.caption, glass))


class RibbonsRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        h = ctx.height
        ribbons = st.params(f, h)
        prog = ctx.program("ribbons", RIBBONS).use()
        prog.set("u_t", f.t)
        prog.set("u_unit", h / 1080)
        prog.set("u_horizon", st.HORIZON)
        prog.set("u_mirror", st.MIRROR)
        prog.set("u_glow", st.glow)
        prog.set_array("u_spec", st.spectrum.values, 1)
        prog.set_int("u_count", len(ribbons))
        prog.set_array("u_ra", [v for r in ribbons for v in r[0:4]], 4)
        prog.set_array("u_rb", [v for r in ribbons for v in r[4:8]], 4)
        prog.set_array("u_front", [c for r in ribbons for c in r[8]], 3)
        prog.set_array("u_back", [c for r in ribbons for c in r[9]], 3)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)


class PulsarRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        p = st.params(f, w, h)
        prog = ctx.program("pulsar", PULSAR).use()
        prog.set("u_t", f.t)
        prog.set("u_unit", min(w, h) / 1080)
        prog.set("u_r0", p["r0"])
        prog.set("u_pulse", p["pulse"])
        prog.set("u_level", p["level"])
        prog.set("u_spin", p["spin"])
        prog.set("u_aura", *p["aura"])
        prog.set_array("u_spec", st.spectrum.values, 1)
        layers = p["layers"]
        prog.set_int("u_layers", len(layers))
        prog.set_array("u_layer", [v for ly in layers for v in ly[0:4]], 4)
        prog.set_array("u_lcol", [c for ly in layers for c in ly[4]], 3)
        orbits = p["orbits"]
        prog.set_array("u_orbit", [v for o in orbits for v in o[0:4]], 4)
        prog.set_array("u_orbit2", [v for o in orbits for v in (o[4], o[5], o[6], 0.0)], 4)
        prog.set_array("u_ocol", [c for o in orbits for c in o[7]], 3)
        ctx.fullscreen(prog)
        cx, cy = w / 2, h / 2
        sh = Shapes()
        for x, y, size, col, fade in st.step(f, p["r0"], min(w, h)):
            sh.disc(cx + x, cy + y, size, (*col, 0.9 * fade), (*col, 0.0), mid=0.4)
        ctx.draw_shapes(sh.data, "add")
        ctx.footer(f.caption, self.style.font)


class SceneRenderer(Renderer):
    """The painted scenes: one fullscreen shader, the music as a few uniforms."""
    SHADERS = {}

    def render(self, f):
        ctx, st = self.ctx, self.style
        clock, bass, mid, treble, pulse, level = st.params(f)
        prog = ctx.program(st.id, self.SHADERS[type(st)]).use()
        prog.set("u_t", st.motion)               # music time: stands still in silence
        prog.set("u_clock", clock)
        prog.set("u_unit", min(ctx.width, ctx.height) / 1080)
        prog.set("u_pulse", pulse)
        prog.set("u_energy", bass, mid, treble, level)
        prog.set_array("u_spec", st.spectrum.values or [0.0] * 48, 1)
        if isinstance(st, visuals.OccasusSolis):
            prog.set("u_sun", *st.sun)
            prog.set_array("u_cloud", st.clouds, 1)
            prog.set("u_cfrac", st.cfrac)
            prog.set("u_drift", st.drift)
            prog.set("u_presence", st.presence)
        if isinstance(st, visuals.AuroraBorealis):
            prog.set_array("u_ridge", st.ridge, 1)
            prog.set("u_scroll", st.scroll)
            prog.set("u_world", st.world)
            prog.set("u_presence", st.presence)
        if isinstance(st, visuals.Supernova):
            prog.set("u_flow", st.flow)
            prog.set_array("u_veil", st.veils, 1)
            prog.set_array("u_hue", st.hues, 1)
            prog.set("u_presence", st.presence)
            prog.set("u_wall", f.t)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)


SceneRenderer.SHADERS = {
    visuals.Supernova: SUPERNOVA,
    visuals.OccasusSolis: SUNSET,
    visuals.AuroraBorealis: AURORA,
}


class GoomRenderer(Renderer):
    """Goom HD: GOOM's frames (lindvb.goom) drawn at the screen's resolution.

    Per GOOM frame, like goom_core.c: the IFS and the dots go into the picture
    (A), the zoom filter moves A into B along a blend of two displacement fields,
    the shown frame is A plus the fireworks and the bright tentacles, and the
    dim tentacles and the scope lines go into B, which becomes the next A.
    """

    FIELD_MAX = (1280, 720)          # the fields are smooth, they need no more
    KEEP = 252.0 / 256.0             # light kept by GOOM's bilinear coefficients
    # GOOM measures its effects in half widths, so on a wide screen the "ball" of
    # the amulette and crystal modes is cut off at the top and bottom. Measured in
    # screen heights instead (1.1 = 220 of GOOM's 200 lines, instead of its width) it fits with a margin.
    SCALE = 1.1

    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.size = None
        self.pic = [0, 0]            # A, B (feedback)
        self.pic_fbo = [0, 0]
        self.shown = self.shown_fbo = 0
        self.ifs_tex = self.ifs_fbo = 0
        self.fields = []             # [source, dest, temp] float textures
        self.field_fbos = []
        self.fsize = (1, 1)
        self.float_fields = True
        self.params = [None, None]   # source / dest Field (fallback without textures)
        self.frozen = 0.0
        self.ytex = self.gl.texture(G.NEAREST)
        self.vres = (320, 200)

    # -- resources ----------------------------------------------------------------------
    def _target(self, w, h, internal=G.RGBA8, fmt=G.RGBA, kind=G.UNSIGNED_BYTE):
        gl = self.gl
        tex = gl.texture(G.LINEAR)
        gl.glBindTexture(G.TEXTURE_2D, tex)
        gl.glTexImage2D(G.TEXTURE_2D, 0, internal, w, h, 0, fmt, kind, None)
        fbo = gl.framebuffer(tex)
        gl.glClearColor(0, 0, 0, 1)
        gl.glClear(G.COLOR_BUFFER_BIT)
        return tex, fbo

    def _resize(self, w, h):
        self.free()
        for k in range(2):
            self.pic[k], self.pic_fbo[k] = self._target(w, h)
        self.shown, self.shown_fbo = self._target(w, h)
        self.ifs_tex, self.ifs_fbo = self._target(w, h)
        f = min(1.0, self.FIELD_MAX[0] / w, self.FIELD_MAX[1] / h)
        self.fsize = (max(16, int(w * f)), max(16, int(h * f)))
        self.fields, self.field_fbos = [], []
        if self.float_fields:
            try:
                for _ in range(3):
                    tex, fbo = self._target(*self.fsize, G.RGBA16F, G.RGBA, G.HALF_FLOAT)
                    self.fields.append(tex)
                    self.field_fbos.append(fbo)
            except G.GLError:
                for tex, fbo in zip(self.fields, self.field_fbos):
                    self.gl.delete_framebuffer(fbo)
                    self.gl.delete_texture(tex)
                self.fields, self.field_fbos = [], []
                self.float_fields = False
        self.size = (w, h)
        core = self.style.core
        if core is not None:
            init = core.zoom.initial
            self.params = [init, init]
            if self.fields:
                self._make_field(init, 0)
                self._make_field(init, 1)

    def free(self):
        gl = self.gl
        for k in range(2):
            gl.delete_framebuffer(self.pic_fbo[k])
            gl.delete_texture(self.pic[k])
            self.pic_fbo[k] = self.pic[k] = 0
        for fbo, tex in ((self.shown_fbo, self.shown), (self.ifs_fbo, self.ifs_tex)):
            gl.delete_framebuffer(fbo)
            gl.delete_texture(tex)
        self.shown = self.shown_fbo = self.ifs_tex = self.ifs_fbo = 0
        for tex, fbo in zip(self.fields, self.field_fbos):
            gl.delete_framebuffer(fbo)
            gl.delete_texture(tex)
        self.fields, self.field_fbos = [], []
        self.size = None

    # -- fields -------------------------------------------------------------------------
    def _make_field(self, fd, slot):
        gl, ctx = self.gl, self.ctx
        gl.glBindFramebuffer(G.FRAMEBUFFER, self.field_fbos[slot])
        gl.glViewport(0, 0, *self.fsize)
        prog = ctx.program("goom-field", GOOM_FIELD).use()
        prog.set("u_res", *self.fsize)
        prog.set("u_vres", *self.vres)
        prog.set("u_scale", self.SCALE)
        prog.set("u_middle", *fd.middle)
        prog.set("u_speed", fd.speed)
        prog.set("u_seed", fd.seed)
        prog.set_int("u_mode", fd.mode)
        prog.set_int("u_hypercos", fd.hypercos)
        prog.set_int("u_noisify", fd.noisify)
        prog.set("u_plane", fd.h_plane, fd.v_plane)
        gl.glBindVertexArray(ctx.quad_vao)
        gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)

    def _new_field(self, fd, freeze):
        if not self.fields:
            # without float textures: keep the parameters, snap to the nearer one
            self.params = [self.params[1] if freeze >= 0.5 else self.params[0], fd]
            return
        gl, ctx = self.gl, self.ctx
        # temp = mix(source, dest, freeze); source <- temp; dest <- new field
        gl.glBindFramebuffer(G.FRAMEBUFFER, self.field_fbos[2])
        gl.glViewport(0, 0, *self.fsize)
        prog = ctx.program("goom-field-mix", GOOM_FIELD_MIX).use()
        prog.set("u_res", *self.fsize)
        gl.bind_texture(0, self.fields[0])
        gl.bind_texture(1, self.fields[1])
        prog.set_int("u_src", 0)
        prog.set_int("u_dst", 1)
        prog.set("u_blend", freeze)
        gl.glBindVertexArray(ctx.quad_vao)
        gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)
        self.fields[0], self.fields[2] = self.fields[2], self.fields[0]
        self.field_fbos[0], self.field_fbos[2] = self.field_fbos[2], self.field_fbos[0]
        self._make_field(fd, 1)

    # -- drawing ------------------------------------------------------------------------
    def _bind(self, fbo):
        self.gl.glBindFramebuffer(G.FRAMEBUFFER, fbo)
        self.gl.glViewport(0, 0, *self.size)

    def _ifs(self, ifs, unit):
        sims, depth, colour, incr = ifs
        nb = len(sims)
        if nb < 2:
            return
        ctx, gl = self.ctx, self.gl
        per = sum(nb ** lv for lv in range(1, depth + 2))
        total = nb * (nb - 1) * per
        prog = ctx.program("goom-ifs", SHAPES_FRAGMENT, GOOM_IFS_VERTEX, ("a_corner",)).use()
        vw, vh = self.vres
        prog.set("u_res", vw, vh)
        prog.set("u_unit", unit)
        prog.set_int("u_nb", nb)
        prog.set_int("u_depth", depth)
        prog.set_int("u_per", per)
        prog.set_int("u_incr", max(1, incr))
        prog.set_array("u_sim", [v for s in sims for v in (s[0], s[1], s[2], s[3])], 4)
        prog.set_array("u_ang", [v for s in sims for v in (math.cos(s[4]), math.sin(s[4]),
                                                          math.cos(s[5]), math.sin(s[5]))], 4)
        prog.set("u_l", (vw - 1) // 2, (vh - 1) // 2)
        prog.set("u_col", *(c / 255 for c in colour), 1.0)
        prog.set("u_rad", 0.55)
        # GOOM sets each point once (picture + colour): overlapping points must
        # not add up, so take the brightest in a layer and add that layer once
        self._bind(self.ifs_fbo)
        gl.glClearColor(0, 0, 0, 1)
        gl.glClear(G.COLOR_BUFFER_BIT)
        gl.glBindVertexArray(ctx.quad_vao)
        ctx.blend("max")
        gl.glDrawArraysInstanced(G.TRIANGLE_STRIP, 0, 4, (total + incr - 1) // max(1, incr))
        self._layer_onto(self.pic_fbo[0])

    def _tentacles(self, tent, unit, low, target):
        grids, rot, dist, colour, colour_low = tent
        ctx, gl = self.ctx, self.gl
        ys, grid_u, cam_u = [], [], []
        row = first = 0
        for g in grids:
            ys.extend(g.y)
            grid_u.extend((g.sizex, g.sizez, g.defz, row))
            cam_u.extend((*g.cam, first))
            row += g.defz
            first += g.defx * (g.defz - 1)
        gl.upload_floats(self.ytex, ys, grids[0].defx, row)
        prog = ctx.program("goom-tentacles", SHAPES_FRAGMENT, GOOM_TENTACLE_VERTEX,
                           ("a_corner",)).use()
        prog.set("u_res", *self.vres)
        prog.set("u_unit", unit)
        gl.bind_texture(0, self.ytex)
        prog.set_int("u_y", 0)
        prog.set_array("u_grid", grid_u, 4)
        prog.set_array("u_cam", cam_u, 4)
        prog.set("u_rot", math.sin(rot), math.cos(rot))
        prog.set("u_dist", dist)
        prog.set("u_width", max(1.0, 1.3 / unit) if low else max(0.9, 1.2 / unit))
        prog.set("u_col", *(c / 255 for c in (colour_low if low else colour)), 1.0)
        # segments overlap at their joints: take the brightest in a layer and add
        # that once, or every joint would show as a brighter bead
        self._bind(self.ifs_fbo)
        gl.glClearColor(0, 0, 0, 1)
        gl.glClear(G.COLOR_BUFFER_BIT)
        gl.glBindVertexArray(ctx.quad_vao)
        ctx.blend("max")
        gl.glDrawArraysInstanced(G.TRIANGLE_STRIP, 0, 4, first)
        self._layer_onto(target)

    def _layer_onto(self, target):
        ctx, gl = self.ctx, self.gl
        self._bind(target)
        ctx.blend("add")
        prog = ctx.program("goom-copy", GOOM_COPY).use()
        prog.set("u_res", *self.size)
        gl.bind_texture(0, self.ifs_tex)
        prog.set_int("u_tex", 0)
        gl.glBindVertexArray(ctx.quad_vao)
        gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)
        ctx.blend(None)

    def _step(self, fr, unit):
        ctx, gl = self.ctx, self.gl
        vw, vh = self.vres
        a_tex, b_tex = self.pic
        a_fbo, b_fbo = self.pic_fbo
        line_w = max(0.6, 1.4 / unit)
        # 1. IFS and dots into the picture, before the zoom
        self._bind(a_fbo)
        if fr.ifs is not None:
            self._ifs(fr.ifs, unit)
        if fr.points:
            sh = Shapes()
            for x, y, col in fr.points:
                rgba = (col[0] / 255, col[1] / 255, col[2] / 255, 1.0)
                for dx, dy in ((1, 0), (0, 1), (2, 1), (1, 2)):
                    sh.disc(x + dx + 0.5, y + dy + 0.5, 0.6, rgba)
                sh.disc(x + 1.5, y + 1.5, 0.6, (1.0, 1.0, 1.0, 1.0))
            ctx.draw_shapes(sh.data, "over", (vw, vh), unit)
        # 2. zoom filter: A -> B
        if fr.new_field is not None:
            self._new_field(fr.new_field, fr.freeze_blend)
        self._bind(b_fbo)
        prog = ctx.program("goom-warp", GOOM_WARP).use()
        prog.set("u_res", *self.size)
        prog.set("u_vres", vw, vh)
        prog.set("u_scale", self.SCALE)
        gl.bind_texture(0, a_tex)
        prog.set_int("u_prev", 0)
        prog.set("u_blend", fr.blend)
        prog.set("u_keep", self.KEEP)
        if self.fields:
            gl.bind_texture(1, self.fields[0])
            gl.bind_texture(2, self.fields[1])
            prog.set_int("u_src", 1)
            prog.set_int("u_dst", 2)
            prog.set_int("u_textures", 1)
        else:
            prog.set_int("u_textures", 0)
            for k, fd in enumerate(self.params):
                prog.set(f"u_fa{k}", fd.middle[0], fd.middle[1], fd.speed, fd.seed)
                prog.set(f"u_fb{k}", fd.mode, fd.hypercos, fd.noisify, 0)
            p0, p1 = self.params
            prog.set("u_planes", p0.h_plane, p0.v_plane, p1.h_plane, p1.v_plane)
        gl.glBindVertexArray(ctx.quad_vao)
        gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)
        # 3. the shown frame: A + fireworks + bright tentacles
        self._bind(self.shown_fbo)
        prog = ctx.program("goom-copy", GOOM_COPY).use()
        prog.set("u_res", *self.size)
        gl.bind_texture(0, a_tex)
        prog.set_int("u_tex", 0)
        gl.glDrawArrays(G.TRIANGLE_STRIP, 0, 4)
        if fr.tentacles is not None:
            self._tentacles(fr.tentacles, unit, low=False, target=self.shown_fbo)
        if fr.stars:
            sh = Shapes()
            for x0, y0, x1, y1, col in fr.stars:
                if 0 <= x0 < vw and 0 <= x1 < vw and 0 <= y0 < vh and 0 <= y1 < vh:
                    sh.line(x0 + 0.5, y0 + 0.5, x1 + 0.5, y1 + 0.5, line_w,
                            (col[0] / 255, col[1] / 255, col[2] / 255, 1.0))
            ctx.draw_shapes(sh.data, "add", (vw, vh), unit)
        # 4. dim tentacles and scope lines into B
        self._bind(b_fbo)
        if fr.tentacles is not None:
            self._tentacles(fr.tentacles, unit, low=True, target=b_fbo)
        # one layer per line, so its joints don't add up into beads (two lines still do)
        for pts, col in fr.lines:
            sh = Shapes()
            rgba = (col[0] / 255, col[1] / 255, col[2] / 255, 1.0)
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                if 0 <= x0 < vw and 0 <= x1 < vw and 0 <= y0 < vh and 0 <= y1 < vh:
                    sh.line(x0 + 0.5, y0 + 0.5, x1 + 0.5, y1 + 0.5, line_w, rgba)
            if not sh.data:
                continue
            self._bind(self.ifs_fbo)
            gl.glClearColor(0, 0, 0, 1)
            gl.glClear(G.COLOR_BUFFER_BIT)
            ctx.draw_shapes(sh.data, "max", (vw, vh), unit)
            self._layer_onto(b_fbo)
        self.pic.reverse()
        self.pic_fbo.reverse()

    def render(self, f):
        ctx, gl = self.ctx, self.gl
        w, h, screen = ctx.width, ctx.height, ctx.fbo
        frames = self.style.steps(f, w, h)
        core = self.style.core
        self.vres = (core.w, core.h)
        if self.size != (w, h):
            self._resize(w, h)
        unit = h / core.h
        for fr in frames:
            self._step(fr, unit)
        gl.glBindFramebuffer(G.FRAMEBUFFER, screen)
        gl.glViewport(0, 0, w, h)
        prog = ctx.program("goom-copy", GOOM_COPY).use()
        gl.bind_texture(0, self.shown)
        prog.set_int("u_tex", 0)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)

    def release(self):
        self.free()
        self.gl.delete_texture(self.ytex)


class OpArtRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        rings, moire, disc = st.params(f, w, h)
        prog = ctx.program("opart", OPART).use()
        prog.set_int("u_rings", len(rings))
        prog.set_array("u_ring", [v for r in rings for v in (r[0], r[1], r[2], r[3][4])], 4)
        prog.set_array("u_amp", [v for r in rings for v in r[3][:4]], 4)
        prog.set_array("u_rcol", [c for r in rings for c in r[5]], 3)
        prog.set("u_phase", *st.phases[:4])
        prog.set("u_twist", *(wave[5] for wave in st.WAVES[:4]))
        prog.set("u_phase7", st.phases[4], st.WAVES[4][5])
        prog.set("u_moire", *moire)
        prog.set("u_moires", st.MOIRE)
        prog.set("u_disc", *disc)
        prog.set("u_cream", *st.CREAM)
        prog.set("u_ink", *st.INK)
        prog.set("u_dot", *st.COLOURS[0])
        ctx.fullscreen(prog)
        if f.caption:
            ctx.composite(ctx.layer("opart-label", f.caption,
                                    lambda cr, w, h: visuals.light_footer(cr, w, h, f.caption)))


class TowerRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        fields, waves, stars = st.params(f, w, h)
        prog = ctx.program("tower", TOWER).use()
        prog.set("u_ground", *st.ORANGE)
        prog.set_array("u_field", [v for x, y, r, _c in fields for v in (x, y, r, 0.0)], 4)
        prog.set_array("u_fcol", [c for *_p, col in fields for c in col], 3)
        prog.set("u_tip", *st.tip(w, h))
        prog.set_int("u_waves", len(waves))
        if waves:
            prog.set_array("u_wave", [v for r, a, lw in waves for v in (r, a, lw, 0.0)], 4)
        prog.set("u_cream", *st.CREAM)
        ctx.fullscreen(prog)
        sh = Shapes()
        lw = max(0.8, h / 900)
        for x, y, s, a in stars:
            sh.line(x - s, y, x + s, y, lw, (*st.CREAM, a))
            sh.line(x, y - s, x, y + s, lw, (*st.CREAM, a))
        ctx.draw_shapes(sh.data)
        ctx.composite(ctx.layer("tower-front", f.caption,
                                lambda cr, w, h: st.front(cr, w, h, f.caption)))
        lx, ly, lr, la = st.light(w, h)
        sh = Shapes()
        sh.disc(lx, ly, lr, (1.0, 0.3, 0.2, la), (1.0, 0.3, 0.2, 0.0))
        ctx.draw_shapes(sh.data)


class ClockRenderer(Renderer):
    """The clock only changes when a hand moves: it is drawn with cairo into a
    texture, again only when the hands have moved."""

    def render(self, f):
        ctx, st = self.ctx, self.style
        hands = st.hands()
        text = st.time_text()
        front = st.hands_in_front        # then the window draws them above the overlay
        key = (f.caption, text, front, None if front else tuple(round(v * 21600) for v in hands))

        def paint(cr, w, h):
            st.face(cr, w, h, f.caption)
            st.draw_time(cr, w, h, text)
            st.tube(cr, w, h)
            if not front:
                st.draw_hands(cr, w, h, *hands)
        ctx.composite(ctx.layer("clock", key, paint))


class WorldClockRenderer(Renderer):
    """The map is uploaded once per size as a texture and turned in the shader,
    which adds the rays and the vignette; the dial and the hands are drawn
    with cairo into a layer, again only when a hand has moved."""

    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.map_tex = None
        self.map_size = None

    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        offset, top, (mw, mh), rays = st.params(f, w, h)
        k = min(1.0, st.MAX_MAP / mw)
        size = (max(1, int(mw * k)), max(1, int(mh * k)))
        if self.map_tex is None:
            self.map_tex = ctx.gl.texture()
        if self.map_size != size:
            relief = st.relief(*size)
            ctx.gl.upload_rgba(self.map_tex, *size, relief.get_data())
            st._map = None                 # the texture holds it now
            self.map_size = size
        prog = ctx.program("world", WORLD).use()
        ctx.gl.bind_texture(0, self.map_tex)
        prog.set_int("u_map", 0)
        prog.set("u_geo", offset, top, mw, mh)
        prog.set_int("u_rays", len(rays))
        if rays:
            prog.set_array("u_ray", [v for x, y, ang, half, *_r in rays for v in (x, y, ang, half)], 4)
            rlen = []
            for *_r, length, alpha, start in rays:
                s0, _s1, s2 = st.ray_stops(start, length)
                rlen += [length, alpha, s0, s2]
            prog.set_array("u_rlen", rlen, 4)
        prog.set("u_halo", w / 2, h / 2, st.dial_radius(w, h) * st.GAP, 0.12 + 0.25 * st.level)
        prog.set("u_vig", min(w, h) * 0.45, math.hypot(w, h) * 0.6, 0.6)
        ctx.fullscreen(prog)
        hands = st.hands()
        text = st.time_text()
        front = st.hands_in_front        # then the window draws them above the overlay
        key = (f.caption, text, front, None if front else tuple(round(v * 21600) for v in hands))

        def paint(cr, w, h):
            st.face(cr, w, h, f.caption)
            st.draw_time(cr, w, h, text)
            if not front:
                st.draw_hands(cr, w, h, *hands)
        ctx.composite(ctx.layer("worldclock", key, paint))

    def free(self):
        if self.map_tex is not None:
            self.ctx.gl.delete_texture(self.map_tex)
            self.map_tex = None
            self.map_size = None


class SpirographRenderer(Renderer):
    """The pens' lines are drawn straight from their points: one instanced
    segment per pair of neighbouring points, its age (colour, fade) taken
    from its place in the line, so the CPU only uploads the points."""

    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        gl = self.gl
        self.vao = gl.vertex_array()
        gl.glBindVertexArray(self.vao)
        gl.glBindBuffer(G.ARRAY_BUFFER, ctx.quad_buf)
        gl.glEnableVertexAttribArray(0)
        gl.glVertexAttribPointer(0, 2, G.FLOAT, 0, 8, None)
        self.buf = gl.buffer()
        gl.glBindBuffer(G.ARRAY_BUFFER, self.buf)
        for k in (1, 2):                 # this point and the next one
            gl.glEnableVertexAttribArray(k)
            gl.glVertexAttribPointer(k, 2, G.FLOAT, 0, 8, (k - 1) * 8)
            gl.glVertexAttribDivisor(k, 1)
        gl.glBindVertexArray(0)

    def render(self, f):
        ctx, st, gl = self.ctx, self.style, self.gl
        w, h = ctx.width, ctx.height
        st.params(f)
        ctx.background(*st.BG)
        cx, cy = w / 2, h / 2
        R = min(w, h) * 0.44
        sh = Shapes()
        lw = max(1.0, R / 200)
        teeth = 144
        prev = None
        for i in range(teeth + 1):
            a = i / teeth * TAU + st.turn
            r1 = R * (1.02 if i % 2 else 1.05)
            p = (cx + math.cos(a) * r1, cy + math.sin(a) * r1)
            if prev:
                sh.line(*prev, *p, lw, (1, 0.85, 0.7, 0.10))
            prev = p
        ctx.draw_shapes(sh.data)
        prog = ctx.program("spiro-trail", TRAIL_FRAGMENT, TRAIL_VERTEX, ("a_corner", "a_p0", "a_p1")).use()
        prog.set("u_res", w, h)
        prog.set("u_flare", 0.8 * st.pulse)
        unit = max(1.0, R / 300)
        gl.glBindVertexArray(self.vao)
        gl.glBindBuffer(G.ARRAY_BUFFER, self.buf)
        ctx.blend("add")
        for pts, k, count, opacity, thin in st.strokes(w, h):
            if len(pts) < 2:
                continue
            data = array("f", [v for p in pts for v in p])
            gl.glBufferData(G.ARRAY_BUFFER, len(data) * 4, data.buffer_info()[0], G.STREAM_DRAW)
            prog.set("u_count", count)
            prog.set("u_pen", *st.PENS[k])
            prog.set("u_fresh", *st.FRESH[k])
            for width, alpha in ((5.0, 0.07), (1.3, 0.85)):
                prog.set("u_half", unit * width * thin / 2)
                prog.set("u_alpha", alpha * opacity)
                gl.glDrawArraysInstanced(G.TRIANGLE_STRIP, 0, 4, len(pts) - 1)
        ctx.blend(None)
        gl.glBindVertexArray(0)
        sh = Shapes()
        for k, (gx, gy, r, px, py) in enumerate(st.gears(R)):
            prev = None
            for i in range(49 if r > 0 else 0):
                a = i / 48 * TAU
                p = (cx + gx + math.cos(a) * r, cy + gy + math.sin(a) * r)
                if prev:
                    sh.line(*prev, *p, max(1.0, R / 250), (*st.PENS[k], 0.12))
                prev = p
            sh.disc(cx + px, cy + py, R * 0.05, (1, 1, 1, 0.9), (*st.PENS[k], 0.0),
                    middle=(*st.FRESH[k], 0.6), mid=0.2)
        ctx.draw_shapes(sh.data, "add")
        if f.caption:
            ctx.composite(ctx.layer("spiro-name", f.caption,
                                    lambda cr, w, h: st.name(cr, w, h, f.caption)))

    def free(self):
        self.gl.delete_buffer(self.buf)
        self.gl.delete_vertex_array(self.vao)


class StripesRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        axis, knee, stripes = st.params(f, w, h)
        prog = ctx.program("stripes", STRIPES).use()
        prog.set("u_night", *st.NIGHT)
        prog.set_int("u_stripes", len(stripes))
        prog.set_array("u_sa", [v for s in stripes for v in (s[2], s[3], s[4], s[7])], 4)
        prog.set_array("u_sb", [v for s in stripes for v in (s[5], s[6], s[8], 0.0)], 4)
        prog.set_array("u_scol", [c for s in stripes for c in s[1]], 3)
        prog.set("u_geo", axis, knee, *st.BEND)
        index = {s[0]: i for i, s in enumerate(stripes)}
        x0 = -w * 0.02
        streaks = []
        for j, pos, _speed, length in st.streaks:
            end = stripes[index[j]][8]
            u0, u1 = max(0.0, pos - length), min(1.0, pos)
            if u1 > u0:
                streaks += [index[j], x0 + (end - x0) * u0, x0 + (end - x0) * u1, 0.0]
        prog.set_int("u_streaks", len(streaks) // 4)
        if streaks:
            prog.set_array("u_streak", streaks, 4)
        ctx.fullscreen(prog)
        if f.caption:
            ctx.composite(ctx.layer("stripes-name", f.caption,
                                    lambda cr, w, h: st.name(cr, w, h, f.caption)))


class ResonanceRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        p = st.params(f, w, h)
        cx, cy = st.centre(w, h)
        lw = max(1.0, min(w, h) / 650)
        prog = ctx.program("resonance", RESONANCE).use()
        prog.set("u_inner", *st.INNER)
        prog.set("u_outer", *st.OUTER)
        prog.set("u_line", *st.LINE)
        prog.set("u_hot", *st.HOT)
        prog.set("u_geo", cx, cy, p["tilt"], p["core"])
        prog.set_array("u_rv", [v for v, _r in p["rays"]])
        prog.set_array("u_rr", [r for _v, r in p["rays"]])
        loops = (list(p["loops"]) + list(p["pulses"]))[:32]
        prog.set_int("u_loops", len(loops))
        prog.set_array("u_loop", [x for size, v, _c in loops for x in (size, v, lw * (0.7 + 0.6 * v), 0.0)], 4)
        prog.set_array("u_lcol", [c for _s, _v, col in loops for c in col], 3)
        prog.set("u_look", p["shadow"], st.SHADE, p["halo"], lw)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)


class KaleidoscopeRenderer(Renderer):
    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        rings, (hw, hh, power, _band, lines, fcol, fbright, lw) = st.params(f, w, h)
        prog = ctx.program("kaleidoscope", KALEIDOSCOPE).use()
        prog.set("u_ground", *st.GROUND)
        prog.set("u_centre", *st.centre(w, h))
        prog.set("u_frame", hw, hh, power, lw)
        prog.set("u_fcol", *fcol, min(1.0, 0.55 * fbright))
        lines = lines[:24]
        prog.set_int("u_lines", len(lines))
        prog.set_array("u_line", [v for line in lines for v in line[:4]], 4)
        prog.set_array("u_mod", [line[4] for line in lines])
        rings = rings[:5]
        prog.set_int("u_rings", len(rings))
        prog.set_array("u_ra", [v for r in rings for v in (r["radius"], r["sides"], r["roundness"], r["turn"])], 4)
        prog.set_array("u_rb", [v for r in rings for v in (*r["lobes"], r["blend"])], 4)
        prog.set_array("u_rc", [v for r in rings for v in (r["a1"], r["p1"], r["a2"], r["p2"])], 4)
        prog.set_array("u_rd", [v for r in rings for v in (min(64, r["lines"]), min(1.0, 0.45 * r["bright"]), r["width"], r["twist"])], 4)
        prog.set_array("u_c0", [c for r in rings for c in r["colours"][0]], 3)
        prog.set_array("u_c1", [c for r in rings for c in r["colours"][1]], 3)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)


class TilesRenderer(Renderer):
    """Stars, the eye's wire rings and its iris as instanced shapes; the tiles
    as instanced quads, the furthest first, each with its glow."""

    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        eye, tiles = st.params(f, w, h)
        cx, cy = st.centre(w, h)
        s = min(w, h)
        ctx.background(*st.GROUND)
        sh = Shapes()
        for x, y, r, a in st.star_field(w, h):
            sh.disc(x, y, r, (1, 1, 1, 0.8 * a))
        sh.glow(cx, cy, eye["width"] * 1.3, (*st.WIRE, 0.18 * eye["glow"]))
        ctx.draw_shapes(sh.data)
        sh = Shapes()                    # the wire rings: "max", so the joints do not add up
        lw = max(1.0, s / 500)
        for pts in st.eye_rings(cx, cy, eye):
            for p, q in zip(pts, pts[1:]):
                sh.line(*p, *q, lw, (*st.WIRE, 0.75))
        ctx.draw_shapes(sh.data, "max")
        sh = Shapes()
        ic = eye["iris_colour"]
        sh.disc(cx, cy, eye["iris"], (*ic, 0.9), (*ic, 0.0), middle=(*ic, 0.6), mid=0.7)
        sh.disc(cx, cy, eye["pupil"], (0, 0, 0, 1))
        ctx.draw_shapes(sh.data)
        data = array("f")
        for front, inner, colour, alpha, glow in tiles:
            lit = tuple(min(1.0, c * 1.25) for c in colour)
            data.extend((*inner[0], *inner[1], *inner[2], *inner[3], *lit, alpha, 0.0, 0.0, 0.0, 0.0))
            data.extend((*front[0], *front[1], *front[2], *front[3], *colour, alpha,
                         glow if glow > 1.5 else 0.0, 0.35, 0.0, 0.0))
        ctx.draw_quads(data)
        ctx.footer(f.caption, self.style.font)


class WaveRenderer(Renderer):
    """The rows of waves as round-capped line pieces on the cream ground."""

    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        st.params(f)
        pal = st.palette
        cream = pal.colour(0)
        ctx.background(cream, cream)
        sh = Shapes()
        for i in range(st.ROWS):
            pts, thick = st.row(i, w, h)
            rgba = (*pal.colour(i + 1), 1.0)
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                sh.line(x0, y0, x1, y1, thick, rgba)
        ctx.draw_shapes(sh.data)
        if f.caption:
            ctx.composite(ctx.layer("wave-name", f.caption,
                                    lambda cr, w, h: st.name(cr, w, h, f.caption)))


class RayWreathRenderer(Renderer):
    """The rays, the core and the vignette in one shader; the station name
    drawn with cairo once and swelling with the beat in the compositing."""

    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        rays, level = st.params(f)
        night, deep, main, pale = (st.palette.colour(k) for k in range(4))
        prog = ctx.program("raywreath", RAYWREATH).use()
        prog.set("u_night", *night)
        prog.set("u_deep", *deep)
        prog.set("u_main", *main)
        prog.set("u_pale", *pale)
        prog.set("u_core", *st.CORE)
        prog.set("u_geo", w * st.CENTRE[0], h * st.CENTRE[1], math.hypot(w, h),
                 h * (0.10 + 0.12 * level + 0.18 * st.pulse))
        prog.set_int("u_rays", len(rays))
        prog.set_array("u_ray", [v for a0, a1, lv in rays for v in (a0 % TAU, a1 - a0, lv, 0.0)], 4)
        ctx.fullscreen(prog)
        if f.caption:
            tex = ctx.layer("raywreath-title", f.caption,
                            lambda cr, w, h: st.title(cr, w, h, f.caption))
            zoom = ctx.program("zoom-overlay", ZOOM_OVERLAY).use()
            self.gl.bind_texture(0, tex)
            zoom.set_int("u_tex", 0)
            zoom.set("u_zoom", 0.5, st.TITLE_Y, st.title_scale())
            ctx.blend("over")
            ctx.fullscreen(zoom)
            ctx.blend(None)


class MandalaRenderer(Renderer):
    """The ornaments are drawn once with cairo into an atlas, the same
    outlines as the cairo version, one tile a cell wide per ornament; the
    shader lays them around the rings, so the edges stay as sharp."""

    TILE_W, TILE_H, PAD = 512, 768, 16

    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.atlas = None
        self.tiles = {}

    def _atlas(self):
        st, gl = self.style, self.gl
        names = list(st.ORNAMENTS)
        tw, th, pad = self.TILE_W, self.TILE_H, self.PAD
        height = len(names) * (th + pad)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, tw, height)
        cr = cairo.Context(surf)
        for m, name in enumerate(names):
            n, parts = st.ORNAMENTS[name]
            depth = st.depth(n)
            top = m * (th + pad) + pad / 2
            cr.save()
            cr.rectangle(0, top - pad / 4, tw, th + pad / 2)
            cr.clip()
            for outline, tone in parts:
                cr.set_source_rgb(tone, tone, tone)
                for shift in (-1, 0, 1):             # the texture repeats across: wrap the outlines
                    for j, (x, y) in enumerate(outline):
                        (cr.line_to if j else cr.move_to)((x + 0.5 + shift) * tw, top + y / depth * th)
                    cr.close_path()
                cr.fill()
            cr.restore()
            self.tiles[name] = m
        surf.flush()
        tex = gl.texture()
        gl.upload_rgba(tex, tw, height, surf.get_data())
        gl.glTexParameteri(G.TEXTURE_2D, G.TEXTURE_WRAP_S, G.REPEAT)
        gl.glTexParameteri(G.TEXTURE_2D, G.TEXTURE_MIN_FILTER, G.LINEAR_MIPMAP_LINEAR)
        gl.glGenerateMipmap(G.TEXTURE_2D)
        self.atlas_height = height
        return tex

    def render(self, f):
        ctx, st = self.ctx, self.style
        w, h = ctx.width, ctx.height
        if self.atlas is None:
            self.atlas = self._atlas()
        rings, (core, rim, rim_bright) = st.params(f)
        rings = rings[-24:]                 # the innermost, should there ever be more
        prog = ctx.program("mandala", MANDALA).use()
        self.gl.bind_texture(0, self.atlas)
        prog.set_int("u_atlas", 0)
        prog.set("u_geo", w / 2, h / 2, st.unit(w, h), st.ASPECT)
        prog.set("u_core", core, rim_bright, math.log(st.GROW), 0.0)
        prog.set("u_rim", *rim)
        prog.set("u_tiles", self.TILE_H, self.PAD, self.atlas_height)
        prog.set_int("u_rings", len(rings))
        prog.set_array("u_ra", [v for r in rings for v in (r["s"], r["n"], self.tiles[r["name"]], r["turn"])], 4)
        prog.set_array("u_rb", [v for r in rings for v in (r["bright"], r["light"], r["opacity"], r["fill"])], 4)
        prog.set_array("u_rcol", [c for r in rings for c in r["colour"]], 3)
        ctx.fullscreen(prog)
        ctx.footer(f.caption, self.style.font)

    def free(self):
        if self.atlas is not None:
            self.gl.delete_texture(self.atlas)
            self.atlas = None


RENDERERS = {
    visuals.Blank: BlankRenderer,
    visuals.GlowWaves: GlowRenderer,
    visuals.SpectrumBars: BarsRenderer,
    visuals.Oscilloscope: ScopeRenderer,
    visuals.Nebula: NebulaRenderer,
    visuals.VUMeters: VURenderer,
    visuals.LightRibbons: RibbonsRenderer,
    visuals.Pulsar: PulsarRenderer,
    visuals.Supernova: SceneRenderer,
    visuals.OccasusSolis: SceneRenderer,
    visuals.AuroraBorealis: SceneRenderer,
    visuals.OpArt: OpArtRenderer,
    visuals.RadioTower: TowerRenderer,
    visuals.StationClock: ClockRenderer,
    visuals.WorldClock: WorldClockRenderer,
    visuals.Spirograph: SpirographRenderer,
    visuals.StripeFan: StripesRenderer,
    visuals.Resonance: ResonanceRenderer,
    visuals.Kaleidoscope: KaleidoscopeRenderer,
    visuals.TileFlight: TilesRenderer,
    visuals.Wave: WaveRenderer,
    visuals.RayWreath: RayWreathRenderer,
    visuals.Mandala: MandalaRenderer,
    visuals.GoomHD: GoomRenderer,
}


# --- plugin shaders ----------------------------------------------------------------------
# What a plugin style's ``shader`` (the body of a fragment shader with a main())
# can use besides PRELUDE (v_uv, u_res, fragColor, bg(), dither()).
PLUGIN_PRELUDE = PRELUDE + """
uniform float u_time;        // seconds since the visualisation started
uniform float u_dt;          // seconds since the previous frame
uniform float u_beat;        // 0..1, jumps on bass hits and decays
uniform float u_bass, u_mid, u_treble;   // 0..1
uniform vec2 u_level;        // fast RMS left, right, 0..1
uniform vec3 u_accent;       // the theme's accent colour
uniform sampler2D u_spectrum;   // row 0: bands, row 1: peaks, 0..1
uniform int u_bands;            // number of bands (48)
uniform sampler2D u_wave;       // the latest waveform, -1..1
uniform int u_wave_n;           // its number of samples
float band(int i) { return texelFetch(u_spectrum, ivec2(clamp(i, 0, u_bands - 1), 0), 0).r; }
float peak(int i) { return texelFetch(u_spectrum, ivec2(clamp(i, 0, u_bands - 1), 1), 0).r; }
float band_at(float x) { return band(int(clamp(x, 0.0, 0.9999) * float(u_bands))); }
float wave_at(float x) {
    return texelFetch(u_wave, ivec2(int(clamp(x, 0.0, 0.9999) * float(u_wave_n)), 0), 0).r;
}
"""


class ShaderRenderer(Renderer):
    """A plugin style that brings a fragment shader (``style.shader``): drawn
    on the graphics card with the uniforms of PLUGIN_PRELUDE, the station name
    on top as the built-in styles draw it."""

    def __init__(self, ctx, style):
        super().__init__(ctx, style)
        self.name = f"plugin-shader-{type(style).__module__}.{type(style).__qualname__}"
        self.prog = ctx.program(self.name, PLUGIN_PRELUDE + style.shader)   # compiles now
        self.spectrum = self.gl.texture(G.NEAREST)
        self.wave = self.gl.texture(G.NEAREST)

    def render(self, f):
        ctx, gl = self.ctx, self.gl
        n = len(f.bands) or 1
        gl.upload_floats(self.spectrum, list(f.bands) + list(f.peaks), n, 2)
        wave = f.wave if len(f.wave) >= 2 else [0.0, 0.0]
        gl.upload_floats(self.wave, wave, len(wave), 1)
        prog = self.prog.use()
        prog.set("u_time", f.t)
        prog.set("u_dt", f.dt)
        prog.set("u_beat", f.beat)
        prog.set("u_bass", f.bass)
        prog.set("u_mid", f.mid)
        prog.set("u_treble", f.treble)
        level = list(f.level) + [0.0, 0.0]
        prog.set("u_level", level[0], level[1])
        prog.set("u_accent", *f.accent)
        gl.bind_texture(0, self.spectrum)
        prog.set_int("u_spectrum", 0)
        prog.set_int("u_bands", n)
        gl.bind_texture(1, self.wave)
        prog.set_int("u_wave", 1)
        prog.set_int("u_wave_n", len(wave))
        ctx.fullscreen(prog)
        if not getattr(self.style, "keeps_caption", False):
            ctx.footer(f.caption, getattr(self.style, "font", "Sans"))

    def free(self):
        self.gl.delete_texture(self.spectrum)
        self.gl.delete_texture(self.wave)


def renderer_class(style):
    """The GPU renderer for a style, or ``None`` (then it is drawn with cairo)."""
    cls = RENDERERS.get(type(style))
    if cls is None and isinstance(getattr(style, "shader", None), str) and style.shader \
            and not getattr(style, "shader_failed", False):
        return ShaderRenderer
    return cls
