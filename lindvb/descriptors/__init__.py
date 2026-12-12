# SPDX-License-Identifier: GPL-2.0-or-later
"""The descriptors of a programme: what a guide says about a programme
beyond its title and times, from the signal to the symbol on screen.

The work runs in three stages, each in its own place:

1. Sources (one module per standard) read what their guide sends:

   * :mod:`.dvb`: DVB EIT (EN 300 468): component (0x50), parental rating (0x55)
   * :mod:`.arib`: ISDB EIT (ARIB STD-B10, ABNT NBR 15603): component
     (0x50), audio component (0xC4), data content (0xC7); and the ARIB
     marks Japanese guides put into titles (ARIB STD-B24)
   * :mod:`.atsc`: ATSC PSIP EIT (A/65): caption service (0x86), AC-3
     (0x81), content advisory (0x87), genre (0xAB)
   * :mod:`.xmltv`: XMLTV <audio>, <subtitles>, <video>, <rating>
   * :mod:`.dvbi`: the accessibility attributes of the DVB-I content guide

   Which reader a broadcast's EIT gets is a fact of its delivery system
   (lindvb.delivery, ``Delivery.descriptors``), not a check in the code.

2. The model (:mod:`.features`, :mod:`.ratings`): the same keys for every
   source, stored in epg.Event: ``features`` (sound, subtitles, sign
   language, HD ...), the flags ``premiere``, ``repeat``, ``final``,
   ``live`` and ``ratings`` ([country, age, label]).

3. The presentation (:mod:`.styles`): how a country writes the model,
   as marks with a text, a shape and a legend. The OSD, the programme
   guide and the programme magazine all take their marks from here.
   Which style applies: the preferences, the region of the desktop's
   locale, the delivery system's fallback (``Delivery.symbols``).

docs/DESCRIPTORS.md describes the pipeline and how to add a standard or
a country.
"""
