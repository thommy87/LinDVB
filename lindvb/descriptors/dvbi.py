# SPDX-License-Identifier: GPL-2.0-or-later
"""The DVB-I content guide (TV-Anytime, lindvb.contentguide): its
accessibility attributes as features. The ScheduleEvent flags Live,
Repeat, FirstShowing and LastShowing go straight into epg.Event's flags
(lindvb.contentguide.parse_tva)."""

from .features import DESCRIPTION, SIGN, SUBTITLES


def access_features(access):
    """The features of a programme's DVB-I accessibility attributes."""
    from ..contentguide import AUDIO_DESCRIPTION, SIGN_LANGUAGE
    from ..contentguide import SUBTITLES as DVBI_SUBTITLES
    access = set(access or ())
    return {f for a, f in ((AUDIO_DESCRIPTION, DESCRIPTION), (DVBI_SUBTITLES, SUBTITLES),
                           (SIGN_LANGUAGE, SIGN)) if a in access}
