# Programme descriptors

What a guide says about a programme beyond its title and times: sound,
subtitles, sign language, audio description, black and white, HD, whether
it is new, a repeat, the last episode or live, and its age rating. LinDVB
reads this from every guide it knows and shows it in the OSD, the
programme guide and the programme magazine. All of it lives in the package
`lindvb/descriptors/`, in three stages.

```
 broadcast EIT ─┐
 ATSC PSIP ─────┤  1. sources        2. model                    3. presentation
 XMLTV ─────────┼─► dvb, arib,  ──►  epg.Event                ──► styles.marks(style, ev)
 DVB-I guide ───┘   atsc, xmltv,     .features  (features.py)      ─► OSD, guide, magazine
                    dvbi             .premiere .repeat .final .live
                                     .ratings   (ratings.py)
```

## 1. Sources

One module per standard. Each turns its own descriptors into the keys of
the model and knows nothing about how they are shown.

| Module | Standard | Reads |
|---|---|---|
| `dvb.py` | DVB EIT (EN 300 468), also DTMB | component 0x50, content 0x54 (black and white), parental rating 0x55 |
| `arib.py` | ISDB EIT (ARIB STD-B10, ABNT NBR 15603) | component 0x50 with ARIB video types, audio component 0xC4, data content 0xC7 (captions); the ARIB marks in titles (ARIB STD-B24: 字, 再, 🈑, "[字]") |
| `atsc.py` | ATSC PSIP EIT (A/65) | caption service 0x86, AC-3 0x81, content advisory 0x87, genre 0xAB (live, premiere, repeat) |
| `xmltv.py` | XMLTV | `<audio>`, `<subtitles>`, `<video>`, `<rating>` (also the export) |
| `dvbi.py` | DVB-I content guide (TV-Anytime) | the accessibility attributes; the Live, Repeat, FirstShowing and LastShowing flags are read in `lindvb/contentguide.py` |

Which reader a broadcast EIT gets is a fact of the delivery system, kept
with the other per-system facts in `lindvb/delivery.py`
(`Delivery.descriptors`: `"dvb"`, `"arib"`, `"psip"`). The tuner asks the
table.

## 2. Model

The same keys for every source, stored in `epg.Event`:

* `features` (`features.py`): `mono`, `stereo`, `5.1`, `7.1`, `original`,
  `clear_speech`, `description`, `subtitles`, `sign`, `bw`, `hd`, `4:3`.
  `features.event_features(ev)` adds what the title marks and the DVB-I
  attributes say.
* flags: `premiere`, `repeat`, `final`, `live`;
  `features.event_flags(ev)` adds the title's marks (`[再]`, `(Wdh.)`).
* `ratings` (`ratings.py`): `[country, age, label]` per rating, for example
  `["DEU", 12, ""]` (DVB), `["USA", 14, "TV-14"]` (ATSC, XMLTV VCHIP),
  `["GBR", 15, "15"]` (XMLTV BBFC), `["", 12, "12"]` (unknown system).
  `min_age` stays the age that youth protection and HbbTV applications
  are told (`ratings.max_age`).

## 3. Presentation

`styles.py` holds one table of marks per country style. A `Mark` has a
text, a shape (`frame`, `round`, `disc`, `inverted`, `text`) and a legend:

| Style | Marks |
|---|---|
| LinDVB | LinDVB's symbols only |
| United Kingdom and Ireland | S, SL, AD |
| Spain | Dual, LSE, AD |
| France | VM, ST, LSF, AD |
| Italy | 777, LIS, AD |
| Brazil | CC, LSB, AD, ORG |
| USA | NEW (inverted), CC, S (disc), 5.1, 7.1, DVS, SAP, HD (rounded), rating (frame), (B&W), (Live), (R) |
| Japan (ARIB) | 字, 二, 解, 手, S, SS, HV, 再, 新 and 終 (inverted), 生 |

Where a style has no mark for a feature, LinDVB's symbol stays.

* `styles.mark(style, key)`: the mark of one feature or flag.
  The OSD and the programme guide use it through `ui.common.feature_sign`.
* `styles.marks(style, ev, country)`: all marks of a programme in the order
  the country prints them. The programme magazine uses it, and
  `ui.guidebook.mark_block` draws a mark in its shape.
* `styles.legend(style)`: the marks with what they mean.

**Which style applies** (`styles.app_style`), the same for all channels:

1. the preference "Programme symbols";
2. the region of the desktop's locale (en_GB and en_US differ; the
   language does not count: an Arabic desktop in Japan is `ar_JP`);
3. the receiving country set in LinDVB (the HbbTV country once it was
   chosen, else the DVB-I list's country): someone in Japan whose desktop
   says `ar_SA` gets Japan's marks;
4. the delivery system of most channels (`Delivery.symbols`: ATSC → USA,
   ISDB-T → Brazil, ISDB-S → Japan);
5. LinDVB's symbols.

A region or country without a style of its own goes on to the next step.

The programme magazine picks its layout from the same style (USA → US
grid, Japan → Japanese page, everything else → the European magazine).
The internet stream's origin plays no part.

**Age ratings** follow the broadcaster's country, not the style
(`ratings.rating_badge`): FSK 12, -12, +12, VM14, PG/12A/15 (UK), GA/PS/MA
(Ireland), the ClassInd colours (Brazil), TV-PG (USA), PG12/R15+ (Japan).
The UK and Ireland get neutral text badges, never the BBFC's registered
symbols.

## Adding a standard or a country

Every difference between countries and systems is data in one place, so a
new one is an entry, not code spread over the program:

* **A new country's marks:** one `register(Style(...))` in
  `lindvb/descriptors/styles.py`: its code, its name (N_), its locale
  regions and receiving countries, its marks in print order and, if it has one, its programme
  magazine layout. The preference, the automatic choice by locale, the
  OSD, the programme guide, the magazine and the legend pick it up from
  there. A plugin can call `styles.register()` too.
* **A new country's age ratings:** one `Scale` in `SCALES` in
  `lindvb/descriptors/ratings.py` (steps, the text below them or a
  template, its own names, colours). Its rating names go into
  `_LABEL_AGES` when they are not a number.
* **A new delivery system:** an entry in `lindvb/delivery.py` with its
  `descriptors` reader and its `symbols` fallback style.
* **A new descriptor format:** a module in `lindvb/descriptors/` that
  returns the model's keys; nothing in the presentation changes.
