# SPDX-License-Identifier: GPL-2.0-or-later
"""Is the channel that plays still scrambled?

An encrypted channel that nothing descrambles (no CA module, no softcam, or
one without the right entitlement) still fills the timeshift buffer: with
scrambled packets that no decoder can show. The seek bar then offered pause
and jumping back over a buffer with no picture in it. The capture looks at
the packets of the channel's picture and sound tracks after the descrambler
(the CA provider runs in front of tsparse) and tells when they stay
scrambled; the live view then treats the channel as one without timeshift.

Only a few buffers a second are looked at. A softcam or a CI module needs a
moment for its first control word, so the channel counts as scrambled only
when its tracks stayed scrambled for SCRAMBLED_AFTER seconds; one clear
stretch makes it clear again at once (a card that got its keys late).
"""

TS_PACKET = 188
SAMPLE_S = 0.25          # look at one buffer at most this often
WINDOW_S = 1.0           # judge the packets seen in this long
MIN_PACKETS = 20         # fewer track packets in a window: no verdict
SCRAMBLED_SHARE = 0.9    # this share scrambled: a scrambled window
CLEAR_SHARE = 0.1        # at most this share scrambled: a clear window
SCRAMBLED_AFTER = 3.0    # scrambled windows for this long: the channel is scrambled


def track_pids(channel):
    """The PIDs of the channel's picture and sound tracks."""
    pids = {getattr(channel, "video_pid", 0) or 0, *(getattr(channel, "audio_pids", ()) or ())}
    return frozenset(p for p in pids if 0x20 <= p < 0x1FFF)


def count(data, pids):
    """(scrambled, clear) packets with a payload of the PIDs in *pids* in
    *data*, whole TS packets (a leading partial packet is skipped)."""
    scrambled = clear = 0
    n = len(data)
    i = data.find(b"\x47") if isinstance(data, (bytes, bytearray)) else 0
    while 0 <= i and i + TS_PACKET <= n:
        if data[i] != 0x47:
            i += 1
            continue
        if ((data[i + 1] & 0x1F) << 8 | data[i + 2]) in pids and data[i + 3] & 0x10:
            if data[i + 3] & 0xC0:
                scrambled += 1
            else:
                clear += 1
        i += TS_PACKET
    return scrambled, clear


class ScrambleWatch:
    """Fed with buffers of the stream; :meth:`feed` returns True or False
    when the verdict changes (scrambled or not), else None."""

    def __init__(self, pids):
        self.pids = frozenset(pids)
        self.scrambled = False
        self._sampled_at = None
        self._window_at = None
        self._scr = self._clear = 0
        self._since = None               # when the scrambled windows began

    def due(self, now):
        """Is the next buffer to be looked at?"""
        return bool(self.pids) and (self._sampled_at is None or now - self._sampled_at >= SAMPLE_S)

    def feed(self, data, now):
        if not self.due(now):
            return None
        self._sampled_at = now
        if self._window_at is None:
            self._window_at = now
        scr, clear = count(data, self.pids)
        self._scr += scr
        self._clear += clear
        if now - self._window_at < WINDOW_S:
            return None
        scr, total = self._scr, self._scr + self._clear
        self._window_at, self._scr, self._clear = now, 0, 0
        if total < MIN_PACKETS:
            return None
        share = scr / total
        if share >= SCRAMBLED_SHARE:
            if self._since is None:
                self._since = now
            if not self.scrambled and now - self._since >= SCRAMBLED_AFTER:
                self.scrambled = True
                return True
        elif share <= CLEAR_SHARE:
            self._since = None
            if self.scrambled:
                self.scrambled = False
                return False
        return None
