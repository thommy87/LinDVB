# LinDVB Widevine decryptor

`lindvbwidevinedec` is a small GStreamer element that decrypts
Widevine-protected MPEG-DASH streams (CENC or CBCS encryption)
through Google's Widevine Content Decryption Module, the same
`libwidevinecdm.so` that Chrome and Firefox use. GStreamer's own decoders do
the decoding.

The CDM is **not** part of LinDVB and is never shipped with it. LinDVB uses
the one an installed Chrome, Chromium, Brave, Edge, Vivaldi or Firefox
brings along, or downloads it from Google's update server when you ask for
it (Preferences ▸ Internet ▸ Widevine), after showing you where it comes
from. See `lindvb/widevine.py`.

Build: `packaging/build-widevine.sh` (meson, ninja, a C++17 compiler and the
GStreamer development files) puts `libgstlindvbwidevine.so` into
`lindvb/native/`, where LinDVB looks for it.

Widevine on Linux is software-only (security level L3): services that ask for
L1 (most HD streams of paid services) refuse the licence.

## Licences

* `cdmhost.*`, `gstwidevinedec.cpp`, `meson.build`: GPL-2.0-or-later with the
  additional permission below.
* `cdm_api.h` follows Chromium's `media/cdm/api/content_decryption_module.h`
  and is under the BSD 3-Clause licence in `LICENSE.chromium`.

Additional permission under GNU GPL version 3 section 7 and the
corresponding permission for version 2: if you modify this program, or any
covered work, by linking or combining it with a Content Decryption Module
(such as the Widevine CDM) through the CDM interface, the licensors of
LinDVB grant you additional permission to convey the resulting work. This
permission applies only to the CDM, which stays under its own terms; it does
not change the licence of any other part of LinDVB.
