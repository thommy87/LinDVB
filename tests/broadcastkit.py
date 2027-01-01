# SPDX-License-Identifier: GPL-2.0-or-later
"""Test helper: transport streams as broadcast channels send them, by
delivery system (DVB, ATSC, ISDB, DTMB), whose picture flashes white and
whose sound beeps at the same moments (every FLASH_EVERY s), with the
subtitles and captions of that system, and what a recording made of them
holds."""

import struct

import streamkit as sk

FPS = 25
RATE = 48000
FLASH_EVERY = 2.0
FLASH = 0.12                    # three pictures: MPEG-2 at a low rate keeps it
W, H = 352, 288

VIDEO = {
    "h264": ("x264enc key-int-max=50 bframes=2 speed-preset=ultrafast ! h264parse", 0x1B),
    # broadcasters repeat VPS/SPS/PPS at every key frame; x265 sends them once
    "hevc": ("x265enc key-int-max=50 speed-preset=ultrafast tune=zerolatency ! "
             "h265parse config-interval=-1", 0x24),
    "mpeg2": ("avenc_mpeg2video gop-size=12 max-bframes=2 bitrate=1500000 ! mpegvideoparse", 0x02),
}
AUDIO = {
    # name: (encoder, PMT stream type, descriptors)
    "mp2": ("avenc_mp2 ! mpegaudioparse", 0x03, b""),
    "ac3-dvb": ("avenc_ac3 ! ac3parse", 0x06, bytes([0x6A, 1, 0])),
    "ac3-atsc": ("avenc_ac3 ! ac3parse", 0x81, bytes([0x05, 4]) + b"AC-3"),
    "aac": ("avenc_aac ! aacparse ! audio/mpeg,stream-format=adts", 0x0F, b""),
}

# the delivery systems: video, sounds, subtitle streams, captions in the video
SYSTEMS = {
    "dvb-hd": dict(video="h264", audio=["mp2", "ac3-dvb"], teletext=True, dvbsub=True),
    "dvb-hevc": dict(video="hevc", audio=["mp2", "ac3-dvb"], teletext=True, dvbsub=True),
    "dvb-sd": dict(video="mpeg2", audio=["mp2"], teletext=True),
    "atsc": dict(video="mpeg2", audio=["ac3-atsc"], captions=True),
    "atsc-h264": dict(video="h264", audio=["ac3-atsc", "ac3-atsc"], captions=True),
    "isdb": dict(video="h264", audio=["aac"], arib=True),
    "dtmb": dict(video="h264", audio=["mp2", "ac3-dvb"], dvbsub=True),
}
VIDEO_PID, FIRST_AUDIO = 0x100, 0x101
TELETEXT_PID, DVBSUB_PID, ARIB_PID = 0x120, 0x121, 0x122
TELETEXT_PAGE = 0x150


def _arib_pes(n):
    """The caption PES payload of second *n*, as Brazilian stations send
    them: the management data (Portuguese) in even, a statement in odd ones."""
    return arib_management("por") if n % 2 == 0 else arib_statement(f"Legenda {n}".encode())


def _arib_group(group_id, body):
    """The PES payload with one data group (ARIB STD-B24 vol. 1 part 3, 9.2)."""
    group = bytes([group_id << 2, 0, 0]) + len(body).to_bytes(2, "big") + body
    return bytes([0x80, 0xFF, 0xF0]) + group + _crc16(group).to_bytes(2, "big")


def _crc16(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1 ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def arib_management(*languages):
    """The caption management data that names the *languages* (ISO 639-2)."""
    body = bytes([0x3F, len(languages)])
    for tag, code in enumerate(languages):
        body += bytes([tag << 5 | 0x10]) + code.encode() + bytes([8 << 4])    # 960x540
    return _arib_group(0, body + bytes(3))


def arib_statement(text, language=1):
    """A caption statement: the screen cleared, then *text* (coded bytes)."""
    data = b"\x0c" + text
    unit = bytes([0x1F, 0x20]) + len(data).to_bytes(3, "big") + data
    return _arib_group(language, bytes([0x3F]) + len(unit).to_bytes(3, "big") + unit)


def make(path, system, seconds=24):
    """The TS of *system* (SYSTEMS) in *path*; returns the channel list
    entry for it (lindvb.channels.Channel)."""
    from lindvb.channels import Channel
    spec = SYSTEMS[system]
    _GLib, Gst = sk.gst("appsrc", "mpegtsmux", "videoconvert", "audioconvert", "x264enc",
                        "avenc_mpeg2video", "avenc_mp2", "avenc_ac3", "avenc_aac",
                        *(["x265enc"] if spec["video"] == "hevc" else []))
    venc, vtype = VIDEO[spec["video"]]
    cc = ""
    if spec.get("captions"):
        cc = " ! cccombiner name=c ! "
    parts = [f"appsrc name=v format=time caps=video/x-raw,format=GRAY8,width={W},height={H},"
             f"framerate={FPS}/1 ! videoconvert ! video/x-raw,format=I420"
             + (f"{cc}{venc}" if cc else f" ! {venc}") + f" ! queue ! mux.sink_{VIDEO_PID}"]
    if cc:
        parts.append("appsrc name=cc format=time caps=closedcaption/x-cea-708,format=cc_data,"
                     f"framerate={FPS}/1 ! c.caption")
    for i, a in enumerate(spec["audio"]):
        parts.append(f"appsrc name=a{i} format=time caps=audio/x-raw,format=S16LE,rate={RATE},"
                     f"channels=2,layout=interleaved ! audioconvert ! {AUDIO[a][0]} ! queue ! "
                     f"mux.sink_{FIRST_AUDIO + i}")
    if spec.get("teletext"):
        parts.append(f"appsrc name=ttx format=time caps=application/x-teletext ! queue ! "
                     f"mux.sink_{TELETEXT_PID}")
    if spec.get("dvbsub"):
        parts.append(f"appsrc name=sub format=time caps=subpicture/x-dvb ! queue ! "
                     f"mux.sink_{DVBSUB_PID}")
    if spec.get("arib"):
        parts.append(f"appsrc name=arib format=time caps=subpicture/x-dvb ! queue ! "
                     f"mux.sink_{ARIB_PID}")
    desc = " ".join(parts) + f" mpegtsmux name=mux ! filesink location={path}"

    def push(src, data, t, dur):
        buf = Gst.Buffer.new_wrapped(data)
        buf.pts, buf.duration = round(t * Gst.SECOND), round(dur * Gst.SECOND)
        src.emit("push-buffer", buf)

    def feed(pl):
        black, white = bytes(W * H), bytes([235]) * (W * H)
        v = pl.get_by_name("v")
        for i in range(seconds * FPS):
            t = i / FPS
            push(v, white if (t % FLASH_EVERY) < FLASH - 0.01 else black, t, 1 / FPS)
        v.emit("end-of-stream")
        if cc:
            src = pl.get_by_name("cc")
            for i, data in enumerate(sk.caption_frames(seconds, cc608="CC")):
                push(src, data, i / FPS, 1 / FPS)
            src.emit("end-of-stream")
        chunk = RATE // 50
        pcm = []
        for i in range(seconds * 50):
            samples = []
            for k in range(chunk):
                t = (i * chunk + k) / RATE
                on = (t % FLASH_EVERY) < FLASH
                s = int(12000 * ((k // 12) % 2 * 2 - 1)) if on else 0
                samples += [s, s]
            pcm.append(struct.pack(f"<{2 * chunk}h", *samples))
        for n in range(len(spec["audio"])):
            src = pl.get_by_name(f"a{n}")
            for i, data in enumerate(pcm):
                push(src, data, i * chunk / RATE, chunk / RATE)
            src.emit("end-of-stream")
        if spec.get("teletext"):
            src = pl.get_by_name("ttx")
            for i in range(seconds):
                push(src, sk._ttx_page(f"Untertitel {i}", TELETEXT_PAGE), i, 1)
            src.emit("end-of-stream")
        if spec.get("dvbsub"):
            src = pl.get_by_name("sub")
            for i in range(seconds):
                push(src, sk.dvbsub_display_set((100, 200, 120, 20), 1, version=2 * i), i, 0.5)
                push(src, sk.dvbsub_display_set(None, 1, version=2 * i + 1, state=0), i + 0.5, 0.5)
            src.emit("end-of-stream")
        if spec.get("arib"):
            src = pl.get_by_name("arib")
            for i in range(seconds):
                push(src, _arib_pes(i), i, 1)
            src.emit("end-of-stream")
    sk._pipeline(desc, feed=feed)
    data = bytearray(path.read_bytes())
    streams = [(vtype, VIDEO_PID, b"")]
    for i, a in enumerate(spec["audio"]):
        lang = bytes([0x0A, 4]) + (b"deu" if i == 0 else b"eng") + b"\0"
        streams.append((AUDIO[a][1], FIRST_AUDIO + i, AUDIO[a][2] + lang))
    subs = []
    if spec.get("teletext"):
        mag = TELETEXT_PAGE // 0x100 % 8
        streams.append((0x06, TELETEXT_PID, bytes([0x56, 5]) + b"deu" +
                        bytes([(2 << 3) | mag, TELETEXT_PAGE & 0xFF])))
    if spec.get("dvbsub"):
        streams.append((0x06, DVBSUB_PID, bytes([0x59, 8]) + b"deu" + bytes([0x10, 0, 1, 0, 1])))
        subs.append(DVBSUB_PID)
    if spec.get("arib"):
        streams.append((0x06, ARIB_PID, bytes([0xFD, 3, 0x00, 0x08, 0x3D])))
        subs.append(ARIB_PID)
    pmt_pid = _pmt_pid(data)
    _set_pmt(data, pmt_pid, streams)
    path.write_bytes(bytes(data))
    delsys = {"dvb-hd": "dvb-t2", "dvb-hevc": "dvb-t2", "dvb-sd": "dvb-s", "atsc": "atsc", "atsc-h264": "atsc",
              "isdb": "isdb-t", "dtmb": "dtmb"}[system]
    return Channel(name=f"Test {system}", delsys=delsys, sid=1, pmt_pid=pmt_pid,
                   pcr_pid=VIDEO_PID, video_pid=VIDEO_PID,
                   audio_pids=[FIRST_AUDIO + i for i in range(len(spec["audio"]))],
                   teletext_pid=TELETEXT_PID if spec.get("teletext") else 0,
                   subtitle_pids=subs)


def _set_pmt(data, pmt_pid, streams):
    """Every PMT of TS *data* (a bytearray) replaced by one for *streams*,
    in packets without adaptation field (mpegtsmux pads its PMT with one,
    and names private streams without their descriptors)."""
    section = bytes([0]) + sk._pmt_section(1, streams)
    assert len(section) <= 184
    for i in range(0, len(data) - 187, 188):
        p = data[i:i + 188]
        if ((p[1] & 0x1F) << 8 | p[2]) == pmt_pid and p[1] & 0x40:
            data[i + 3] = 0x10 | (p[3] & 0x0F)
            data[i + 4:i + 188] = section + b"\xff" * (184 - len(section))


def _pmt_pid(data):
    for i in range(0, len(data), 188):
        p = data[i:i + 188]
        if ((p[1] & 0x1F) << 8 | p[2]) == 0 and p[1] & 0x40:
            off = sk._payload_start(p)
            off += 1 + p[off]
            return ((p[off + 10] & 0x1F) << 8) | p[off + 11]
    return 0


def pids(data):
    """{PID: packets} of TS *data*."""
    out = {}
    for i in range(0, len(data) - 187, 188):
        pid = ((data[i + 1] & 0x1F) << 8) | data[i + 2]
        out[pid] = out.get(pid, 0) + 1
    return out
