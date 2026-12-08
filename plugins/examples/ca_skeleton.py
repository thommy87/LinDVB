# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: the skeleton of a conditional-access provider.

A CA provider supplies control words for channels the user subscribes to,
with their own card (for example from a softcam that speaks a protocol other
than DVBAPI). This skeleton only counts the scrambled packets it sees and
leaves them untouched; a real provider would descramble them in place.

Once loaded, select it under Preferences -> Conditional access, or set
``"ca_provider": "example-skeleton"`` in settings.json.
"""

NAME = "Example CA provider skeleton"
VERSION = "1.0"


def _provider_class():
    from lindvb.ca import CAProvider

    class SkeletonProvider(CAProvider):
        name = "example-skeleton"

        def __init__(self, settings):
            self.settings = settings
            self.channel = None
            self.scrambled = 0

        def start(self, channel, pmt_section=None):
            # Called in the capture's setup for each tuned encrypted service.
            self.channel = channel
            self.scrambled = 0

        def set_pmt(self, pmt_section):
            # The PMT section (bytes, table_id 0x02) once seen in the stream:
            # parse its CA descriptors to learn the ECM PIDs to watch.
            pass

        def process_packet(self, packet):
            # Called in the streaming thread for every 188-byte packet (a
            # writable memoryview). Return True only if it was changed.
            if packet[3] & 0xC0:                # transport_scrambling_control
                self.scrambled += 1
            return False

        def stop(self):
            self.channel = None

        @property
        def status(self):
            return f"skeleton: {self.scrambled} scrambled packets seen"

    return SkeletonProvider


def register(api):
    api.add_ca_provider("example-skeleton", lambda settings: _provider_class()(settings))
