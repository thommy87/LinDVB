# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a stream filter.

Drops the null packets (PID 0x1FFF, stuffing that carries nothing) from the
stream before it is buffered and recorded, so recordings get a little smaller.
Switch it off under Plugins -> Stream filters.
"""

NAME = "Example null packet filter"
VERSION = "1.0"
MIN_API = (1, 1)                # add_stream_filter

NULL_PID = 0x1FFF


class NullPacketFilter:
    def __init__(self):
        self.dropped = 0

    def process(self, packet):
        """``packet``: one 188-byte packet as a writable memoryview, called in
        the streaming thread. False drops it, True says it was changed in
        place, None leaves it as it is."""
        if ((packet[1] & 0x1F) << 8 | packet[2]) == NULL_PID:
            self.dropped += 1
            return False
        return None

    def close(self):
        pass


def register(api):
    api.add_stream_filter("Drop null packets", lambda channel, settings: NullPacketFilter())
