# SPDX-License-Identifier: GPL-2.0-or-later
"""Test helper: EBU-TT-D subtitles in fragmented MP4 ("stpp"), as DASH
channels send them (ONE HD), and a DASH presentation with them beside the
picture and sound that ffmpeg makes."""
import os
import re
import struct
import subprocess

TIMESCALE = 90000


def box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + kind.encode() + body


def full(kind, version, flags, *parts):
    return box(kind, struct.pack(">I", (version << 24) | flags), *parts)


def init_segment(lang="deu", track=1):
    mvhd = full("mvhd", 0, 0, struct.pack(">IIII", 0, 0, TIMESCALE, 0),
                struct.pack(">IH", 0x00010000, 0x0100), b"\0" * 10,
                struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000),
                b"\0" * 24, struct.pack(">I", track + 1))
    tkhd = full("tkhd", 0, 7, struct.pack(">IIIII", 0, 0, track, 0, 0), b"\0" * 8,
                struct.pack(">hhhH", 0, 0, 0, 0),
                struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000),
                struct.pack(">II", 0, 0))
    code = 0
    for c in lang[:3]:
        code = (code << 5) | (ord(c) - 0x60)
    mdhd = full("mdhd", 0, 0, struct.pack(">IIII", 0, 0, TIMESCALE, 0), struct.pack(">HH", code, 0))
    hdlr = full("hdlr", 0, 0, struct.pack(">I", 0), b"subt", b"\0" * 12, b"subtitles\0")
    stpp = box("stpp", b"\0" * 6, struct.pack(">H", 1),
               b"http://www.w3.org/ns/ttml http://www.w3.org/ns/ttml#metadata\0", b"\0", b"\0")
    stbl = box("stbl", full("stsd", 0, 0, struct.pack(">I", 1), stpp),
               full("stts", 0, 0, struct.pack(">I", 0)), full("stsc", 0, 0, struct.pack(">I", 0)),
               full("stsz", 0, 0, struct.pack(">II", 0, 0)), full("stco", 0, 0, struct.pack(">I", 0)))
    dinf = box("dinf", full("dref", 0, 0, struct.pack(">I", 1), full("url ", 0, 1)))
    minf = box("minf", full("sthd", 0, 0), dinf, stbl)
    trak = box("trak", tkhd, box("mdia", mdhd, hdlr, minf))
    mvex = box("mvex", full("trex", 0, 0, struct.pack(">IIIII", track, 1, 0, 0, 0)))
    return box("ftyp", b"iso6", struct.pack(">I", 0), b"iso6dash") + box("moov", mvhd, trak, mvex)


def ttml(cues, base=0.0):
    """An EBU-TT-D document of *cues* [(begin s, end s, text)], its times
    less *base* (0: on the track's timeline)."""
    def t(s):
        s -= base
        h, rest = divmod(s, 3600)
        m, sec = divmod(rest, 60)
        return f"{int(h):02d}:{int(m):02d}:{sec:06.3f}"
    ps = "".join(f'<tt:p begin="{t(b)}" end="{t(e)}"><tt:span>{x.replace(chr(10), "<tt:br/>")}'
                 f'</tt:span></tt:p>' for b, e, x in cues)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<tt:tt xmlns:tt="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter" '
            'ttp:timeBase="media" xml:lang="de"><tt:body><tt:div>' + ps +
            '</tt:div></tt:body></tt:tt>').encode()


def media_segment(seq, start, duration, doc, track=1):
    """One fragment: one sample (a TTML document) from *start* for
    *duration* s."""
    def moof(offset):
        tfhd = full("tfhd", 0, 0x020000, struct.pack(">I", track))
        tfdt = full("tfdt", 1, 0, struct.pack(">Q", round(start * TIMESCALE)))
        trun = full("trun", 0, 0x000301, struct.pack(">Ii", 1, offset),
                    struct.pack(">II", round(duration * TIMESCALE), len(doc)))
        return box("moof", full("mfhd", 0, 0, struct.pack(">I", seq)), box("traf", tfhd, tfdt, trun))
    size = len(moof(0))
    return box("styp", b"msdh", struct.pack(">I", 0), b"msdhmsix") + moof(size + 8) + box("mdat", doc)


def dash_with_subtitles(folder, cues, seconds=12, seg=2, relative=False, live_since=None):
    """A DASH presentation in *folder*: ffmpeg's picture and sound, and an
    EBU-TT-D AdaptationSet of *cues* (times relative to each sample with
    *relative*). With *live_since* (s) it is a live one (type dynamic, as
    ONE HD's) that began that long ago. Returns the manifest's path."""
    os.makedirs(folder, exist_ok=True)
    mpd = os.path.join(folder, "out.mpd")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
                    "-f", "lavfi", "-i", "sine", "-t", str(seconds), "-map", "0", "-map", "1",
                    "-c:v", "libx264", "-g", str(25 * seg), "-c:a", "aac",
                    "-f", "dash", "-seg_duration", str(seg), "-use_template", "1",
                    "-use_timeline", "0", mpd], check=True, cwd=folder)
    with open(os.path.join(folder, "sub-init.mp4"), "wb") as f:
        f.write(init_segment())
    n = 0
    while n * seg < seconds:
        a, b = n * seg, (n + 1) * seg
        inside = [(max(x, a), min(y, b), t) for x, y, t in cues if x < b and y > a]
        with open(os.path.join(folder, f"sub-{n + 1}.mp4"), "wb") as f:
            f.write(media_segment(n + 1, a, seg, ttml(inside, a if relative else 0.0)))
        n += 1
    text = open(mpd).read()
    sub = (f'<AdaptationSet id="9" mimeType="application/mp4" lang="de">'
           f'<Role schemeIdUri="urn:mpeg:dash:role:2011" value="subtitle"/>'
           f'<Representation id="7" bandwidth="256" codecs="stpp">'
           f'<SegmentTemplate timescale="{TIMESCALE}" duration="{seg * TIMESCALE}" '
           f'initialization="sub-init.mp4" media="sub-$Number$.mp4" startNumber="1"/>'
           f'</Representation></AdaptationSet>')
    text = re.sub(r"(\s*</Period>)", sub + r"\1", text, count=1)
    if live_since is not None:
        import datetime
        began = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=live_since)
        stamp = began.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        text = re.sub(r'type="static"\s+mediaPresentationDuration="[^"]*"',
                      f'type="dynamic" availabilityStartTime="{stamp}" publishTime="{stamp}" '
                      f'minimumUpdatePeriod="PT{seg}S" timeShiftBufferDepth="PT30S" '
                      f'suggestedPresentationDelay="PT{2 * seg}S"', text)
    with open(mpd, "w") as f:
        f.write(text)
    return mpd
