# ARIB caption decoder

The decoder of [libaribcaption](https://github.com/xqq/libaribcaption) 1.1.2 by
magicxqq (MIT licence, see [LICENSE](LICENSE)), unchanged. It turns the closed
captions of ISDB (ARIB STD-B24 in Japan, ABNT NBR 15606-1 in Brazil and other
countries, UTF-8 in the Philippines) into text; `lindvb/aribcap.py` loads it.

Left out: the renderer (LinDVB draws the text itself) with its FreeType and
Fontconfig dependencies, the tests and upstream's CMake files. LinDVB's own:
`meson.build` and `include/aribcaption/aribcc_config.h`.

Build it with `packaging/build-aribcaption.sh`. Without it LinDVB uses an
installed `libaribcaption.so`, else ARIB captions are not offered.
