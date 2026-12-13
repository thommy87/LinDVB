// SPDX-License-Identifier: GPL-2.0-or-later
// LinDVB: a GStreamer decryptor for Widevine-protected (CENC / CBCS) streams.
//
// The adaptive demuxers and qtdemux give encrypted samples the caps
// "application/x-cenc, protection-system=<Widevine>" with a GstProtectionMeta
// per sample, and send the stream's PSSH data as protection events.
// decodebin / parsebin plug this element in for such caps. It asks the
// application for the licence with the "license-request" signal (the
// licence server, its headers and tokens are the application's business)
// and decrypts every sample through the Widevine CDM (cdmhost.cpp).
// Decoding stays with GStreamer's own decoders.

#include <gst/base/gstbasetransform.h>
#include <gst/base/gstbytereader.h>
#include <gst/gst.h>
#include <string.h>

#include <algorithm>
#include <memory>
#include <string>
#include <vector>

#include "cdmhost.h"

#define WIDEVINE_UUID "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
#define KEY_WAIT_MS 10000
#define KEY_RETRY_MS 50
#define PLUGIN_VERSION "1.0"

GST_DEBUG_CATEGORY_STATIC(widevinedec_debug);
#define GST_CAT_DEFAULT widevinedec_debug

G_BEGIN_DECLS
#define LINDVB_TYPE_WIDEVINE_DEC (lindvb_widevine_dec_get_type())
G_DECLARE_FINAL_TYPE(LinDVBWidevineDec, lindvb_widevine_dec, LINDVB, WIDEVINE_DEC,
                     GstBaseTransform)
G_END_DECLS

struct _LinDVBWidevineDec {
  GstBaseTransform parent;
  GMutex lock;
  std::vector<lindvb::Bytes> *init_data;   // PSSH data seen, in order
  std::vector<lindvb::Bytes> *opened;      // ... of which a licence was got
  gboolean relicensed;                     // the licence was fetched again once
};

enum { SIGNAL_LICENSE_REQUEST, N_SIGNALS };
enum { PROP_0, PROP_CDM_VERSION };
static guint signals[N_SIGNALS];

G_DEFINE_TYPE(LinDVBWidevineDec, lindvb_widevine_dec, GST_TYPE_BASE_TRANSFORM)

static const char *FIELDS_TO_DROP[] = {"protection-system", "original-media-type",
                                       "encryption-algorithm", "encoding-scope",
                                       "cipher-mode", NULL};

static GstStaticPadTemplate sink_template = GST_STATIC_PAD_TEMPLATE(
    "sink", GST_PAD_SINK, GST_PAD_ALWAYS,
    GST_STATIC_CAPS("application/x-cenc, original-media-type=(string)video/x-h264, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)video/x-h265, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)video/x-vp9, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)video/x-av1, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)audio/mpeg, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)audio/x-ac3, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)audio/x-eac3, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)audio/x-opus, "
                    "protection-system=(string)" WIDEVINE_UUID "; "
                    "application/x-cenc, original-media-type=(string)audio/x-flac, "
                    "protection-system=(string)" WIDEVINE_UUID));

static GstStaticPadTemplate src_template = GST_STATIC_PAD_TEMPLATE(
    "src", GST_PAD_SRC, GST_PAD_ALWAYS,
    GST_STATIC_CAPS("video/x-h264; video/x-h265; video/x-vp9; video/x-av1; audio/mpeg; "
                    "audio/x-ac3; audio/x-eac3; audio/x-opus; audio/x-flac"));

// -- caps ----------------------------------------------------------------------

static GstCaps *transform_caps(GstBaseTransform *, GstPadDirection direction, GstCaps *caps,
                               GstCaps *filter) {
  GstCaps *out = gst_caps_new_empty();
  for (guint i = 0; i < gst_caps_get_size(caps); i++) {
    const GstStructure *in = gst_caps_get_structure(caps, i);
    GstStructure *s;
    if (direction == GST_PAD_SINK) {
      const char *original = gst_structure_get_string(in, "original-media-type");
      if (!original) continue;
      s = gst_structure_copy(in);
      gst_structure_set_name(s, original);
      for (int f = 0; FIELDS_TO_DROP[f]; f++) gst_structure_remove_field(s, FIELDS_TO_DROP[f]);
    } else {
      s = gst_structure_copy(in);
      gst_structure_set(s, "original-media-type", G_TYPE_STRING, gst_structure_get_name(in),
                        "protection-system", G_TYPE_STRING, WIDEVINE_UUID, NULL);
      gst_structure_set_name(s, "application/x-cenc");
    }
    gst_caps_append_structure(out, s);
  }
  if (filter) {
    GstCaps *tmp = gst_caps_intersect_full(filter, out, GST_CAPS_INTERSECT_FIRST);
    gst_caps_unref(out);
    out = tmp;
  }
  return out;
}

// -- PSSH data -----------------------------------------------------------------

// The <cenc:pssh> of a DASH ContentProtection element (origin "dash/mpd").
static bool pssh_from_mpd(const std::string &xml, lindvb::Bytes &out) {
  size_t start = xml.find("pssh>");
  if (start == std::string::npos) return false;
  start += 5;
  size_t end = xml.find('<', start);
  if (end == std::string::npos) return false;
  std::string text = xml.substr(start, end - start);
  gsize len = 0;
  guchar *raw = g_base64_decode(text.c_str(), &len);
  if (!raw || len < 32) {
    g_free(raw);
    return false;
  }
  out.assign(raw, raw + len);
  g_free(raw);
  return true;
}

static void add_init_data(LinDVBWidevineDec *self, const lindvb::Bytes &data) {
  g_mutex_lock(&self->lock);
  bool known = false;
  for (auto &d : *self->init_data) known = known || d == data;
  if (!known) self->init_data->push_back(data);
  g_mutex_unlock(&self->lock);
}

static gboolean sink_event(GstBaseTransform *trans, GstEvent *event) {
  LinDVBWidevineDec *self = LINDVB_WIDEVINE_DEC(trans);
  if (GST_EVENT_TYPE(event) == GST_EVENT_PROTECTION) {
    const gchar *system_id = NULL, *origin = NULL;
    GstBuffer *data = NULL;
    gst_event_parse_protection(event, &system_id, &data, &origin);
    if (system_id && g_ascii_strcasecmp(system_id, WIDEVINE_UUID) == 0 && data) {
      GstMapInfo map;
      if (gst_buffer_map(data, &map, GST_MAP_READ)) {
        lindvb::Bytes bytes(map.data, map.data + map.size);
        gst_buffer_unmap(data, &map);
        if (origin && g_str_has_prefix(origin, "dash/mpd")) {
          lindvb::Bytes pssh;
          if (pssh_from_mpd(std::string(bytes.begin(), bytes.end()), pssh)) add_init_data(self, pssh);
        } else if (bytes.size() >= 32) {
          add_init_data(self, bytes);
        }
        GST_DEBUG_OBJECT(self, "PSSH data from %s (%" G_GSIZE_FORMAT " bytes)",
                         origin ? origin : "?", (gsize)map.size);
      }
    }
    gst_event_unref(event);   // the decrypted stream needs it no more
    return TRUE;
  }
  return GST_BASE_TRANSFORM_CLASS(lindvb_widevine_dec_parent_class)->sink_event(trans, event);
}

// -- failures ------------------------------------------------------------------

// The adaptive demuxers run this element inside their own parsebin and keep
// its error messages to themselves (they retry, then the stream stands
// still). So the application also gets an element message, which they pass
// on: "lindvb-widevine-error" with the text.
static void post_failure(LinDVBWidevineDec *self, const std::string &text) {
  gst_element_post_message(
      GST_ELEMENT(self),
      gst_message_new_element(GST_OBJECT(self),
                              gst_structure_new("lindvb-widevine-error", "message",
                                                G_TYPE_STRING, text.c_str(), NULL)));
}

// -- licence -------------------------------------------------------------------

static bool ask_license(LinDVBWidevineDec *self, const lindvb::Bytes &message,
                        lindvb::Bytes &response) {
  GBytes *challenge = g_bytes_new(message.data(), message.size());
  GBytes *answer = NULL;
  g_signal_emit(self, signals[SIGNAL_LICENSE_REQUEST], 0, challenge, &answer);
  g_bytes_unref(challenge);
  if (!answer) return false;
  gsize size = 0;
  const guint8 *data = static_cast<const guint8 *>(g_bytes_get_data(answer, &size));
  response.assign(data, data + size);
  g_bytes_unref(answer);
  return size > 0;
}

// Gets the licence for every PSSH not yet opened; false and |error| if none works.
// Stops as soon as the key |kid| is usable: a second session for the same
// keys would only make the CDM wait for it.
static bool ensure_license(LinDVBWidevineDec *self, lindvb::WidevineHost *host,
                           const lindvb::Bytes &kid, std::string &error) {
  std::vector<lindvb::Bytes> todo;
  g_mutex_lock(&self->lock);
  for (auto &d : *self->init_data) {
    bool done = false;
    for (auto &o : *self->opened) done = done || o == d;
    if (!done) todo.push_back(d);
  }
  bool have_any = !self->opened->empty();
  g_mutex_unlock(&self->lock);
  if (todo.empty()) {
    if (!have_any) error = "the stream carries no Widevine PSSH data";
    return have_any;
  }
  // The CDM keeps the route for licence renewals, which may come after this
  // element is gone: it holds the element weakly.
  std::shared_ptr<GWeakRef> ref(g_new0(GWeakRef, 1), [](GWeakRef *r) {
    g_weak_ref_clear(r);
    g_free(r);
  });
  g_weak_ref_init(ref.get(), self);
  lindvb::LicenseFunc func = [ref](const lindvb::Bytes &msg, lindvb::Bytes &resp) {
    gpointer obj = g_weak_ref_get(ref.get());
    if (!obj) return false;
    bool ok = ask_license(LINDVB_WIDEVINE_DEC(obj), msg, resp);
    g_object_unref(obj);
    return ok;
  };
  bool any = have_any;
  for (auto &d : todo) {
    if (!kid.empty() && host->wait_for_key(kid, 0)) return true;
    std::string e;
    if (host->open_session(d, func, e)) {
      g_mutex_lock(&self->lock);
      self->opened->push_back(d);
      g_mutex_unlock(&self->lock);
      any = true;
    } else if (error.empty()) {
      error = e;
    }
  }
  return any;
}

// -- samples -------------------------------------------------------------------

static bool buffer_bytes(const GValue *value, lindvb::Bytes &out) {
  if (!value || !GST_VALUE_HOLDS_BUFFER(value)) return false;
  GstBuffer *b = gst_value_get_buffer(value);
  GstMapInfo map;
  if (!gst_buffer_map(b, &map, GST_MAP_READ)) return false;
  out.assign(map.data, map.data + map.size);
  gst_buffer_unmap(b, &map);
  return true;
}

static GstFlowReturn transform_ip(GstBaseTransform *trans, GstBuffer *buf) {
  LinDVBWidevineDec *self = LINDVB_WIDEVINE_DEC(trans);
  GstProtectionMeta *meta = reinterpret_cast<GstProtectionMeta *>(
      gst_buffer_get_meta(buf, GST_PROTECTION_META_API_TYPE));
  if (!meta) return GST_FLOW_OK;   // a clear sample
  GstStructure *info = meta->info;
  gboolean encrypted = TRUE;
  gst_structure_get_boolean(info, "encrypted", &encrypted);
  if (!encrypted) {
    gst_buffer_remove_meta(buf, reinterpret_cast<GstMeta *>(meta));
    return GST_FLOW_OK;
  }

  std::string error;
  lindvb::WidevineHost *host = lindvb::WidevineHost::get(error);
  if (!host) {
    post_failure(self, "Widevine: " + error);
    GST_ELEMENT_ERROR(self, STREAM, DECRYPT_NOKEY, ("Widevine: %s", error.c_str()), (NULL));
    return GST_FLOW_ERROR;
  }
  lindvb::Bytes kid, iv, subs_raw;
  buffer_bytes(gst_structure_get_value(info, "kid"), kid);
  if (!buffer_bytes(gst_structure_get_value(info, "iv"), iv))
    buffer_bytes(gst_structure_get_value(info, "constant_iv"), iv);
  if (!host->wait_for_key(kid, 0) && !ensure_license(self, host, kid, error)) {
    post_failure(self, "Widevine: " + error);
    GST_ELEMENT_ERROR(self, STREAM, DECRYPT_NOKEY, ("Widevine: %s", error.c_str()), (NULL));
    return GST_FLOW_ERROR;
  }
  guint subsample_count = 0;
  gst_structure_get_uint(info, "subsample_count", &subsample_count);
  std::vector<cdm::SubsampleEntry> subsamples;
  if (subsample_count && buffer_bytes(gst_structure_get_value(info, "subsamples"), subs_raw)) {
    GstByteReader r;
    gst_byte_reader_init(&r, subs_raw.data(), subs_raw.size());
    for (guint i = 0; i < subsample_count; i++) {
      guint16 clear;
      guint32 cipher;
      if (!gst_byte_reader_get_uint16_be(&r, &clear) || !gst_byte_reader_get_uint32_be(&r, &cipher))
        break;
      subsamples.push_back({clear, cipher});
    }
  }
  // A sample whose subsamples are all clear (H.264 filler, SEI) has nothing
  // to decrypt; the CDM refuses such samples (as "no key").
  if (!subsamples.empty()) {
    guint64 cipher_bytes = 0;
    for (auto &e : subsamples) cipher_bytes += e.cipher_bytes;
    if (cipher_bytes == 0) {
      gst_buffer_remove_meta(buf, reinterpret_cast<GstMeta *>(meta));
      return GST_FLOW_OK;
    }
  }
  const char *mode = gst_structure_get_string(info, "cipher-mode");
  bool cbcs = mode && strcmp(mode, "cbcs") == 0;
  guint crypt = 0, skip = 0;
  gst_structure_get_uint(info, "crypt_byte_block", &crypt);
  gst_structure_get_uint(info, "skip_byte_block", &skip);
  if (iv.size() == 8) iv.resize(16, 0);   // 8-byte IVs are the counter's upper half

  GstMapInfo map;
  if (!gst_buffer_map(buf, &map, GST_MAP_READWRITE)) {
    GST_ELEMENT_ERROR(self, STREAM, DECRYPT, ("Widevine: cannot map a sample"), (NULL));
    return GST_FLOW_ERROR;
  }
  cdm::InputBuffer_2 in;
  memset(&in, 0, sizeof in);
  in.data = map.data;
  in.data_size = static_cast<uint32_t>(map.size);
  in.encryption_scheme = cbcs ? cdm::EncryptionScheme::kCbcs : cdm::EncryptionScheme::kCenc;
  in.key_id = kid.data();
  in.key_id_size = static_cast<uint32_t>(kid.size());
  in.iv = iv.data();
  in.iv_size = static_cast<uint32_t>(iv.size());
  in.subsamples = subsamples.empty() ? nullptr : subsamples.data();
  in.num_subsamples = static_cast<uint32_t>(subsamples.size());
  in.pattern.crypt_byte_block = crypt;
  in.pattern.skip_byte_block = skip;
  in.timestamp = GST_BUFFER_PTS_IS_VALID(buf) ? GST_BUFFER_PTS(buf) / 1000 : 0;

  GST_LOG_OBJECT(self, "sample pts %" GST_TIME_FORMAT " %s %" G_GSIZE_FORMAT " bytes, %s, iv %u, %u subsamples, pattern %u/%u",
                 GST_TIME_ARGS(GST_BUFFER_PTS(buf)), GST_BUFFER_FLAG_IS_SET(buf, GST_BUFFER_FLAG_DELTA_UNIT) ? "delta" : "KEY", (gsize)map.size, cbcs ? "cbcs" : "cenc", in.iv_size, in.num_subsamples, crypt, skip);
  // The CDM reads the clear bytes of a sample too and takes a NAL length of
  // 256 to 511 bytes (00 00 01 xx) for an Annex B start code; after that it
  // refuses the sample, and every later one, as "no key". It gets a copy
  // whose clear bytes are 0xFF instead; only the decrypted bytes come back.
  lindvb::Bytes masked;
  if (!subsamples.empty()) {
    masked.assign(map.data, map.data + map.size);
    size_t pos = 0;
    for (auto &e : subsamples) {
      size_t clear = std::min<size_t>(e.clear_bytes, map.size - std::min(pos, map.size));
      memset(masked.data() + pos, 0xFF, clear);
      pos += size_t(e.clear_bytes) + e.cipher_bytes;
    }
    in.data = masked.data();
  }
  lindvb::Bytes out;
  cdm::Status status = host->decrypt(in, out);
  // a key that is on its way (another stream's licence exchange still runs)
  for (int waited = 0; status == cdm::kNoKey && waited < KEY_WAIT_MS; waited += KEY_RETRY_MS) {
    g_usleep(KEY_RETRY_MS * 1000);
    status = host->decrypt(in, out);
  }
  // Still no key: fetch the licence once more (a licence server sometimes
  // answers without all keys), then wait again.
  if (status == cdm::kNoKey && !self->relicensed) {
    self->relicensed = TRUE;
    g_mutex_lock(&self->lock);
    std::vector<lindvb::Bytes> old_sessions = *self->opened;
    self->opened->clear();
    g_mutex_unlock(&self->lock);
    for (auto &d : old_sessions) host->forget_session(d);
    std::string again;
    GST_WARNING_OBJECT(self, "no key after the licence (%s), asking again",
                       host->key_report(kid).c_str());
    if (ensure_license(self, host, kid, again)) {
      status = host->decrypt(in, out);
      for (int waited = 0; status == cdm::kNoKey && waited < KEY_WAIT_MS; waited += KEY_RETRY_MS) {
        g_usleep(KEY_RETRY_MS * 1000);
        status = host->decrypt(in, out);
      }
    }
  }
  bool ok = status == cdm::kSuccess && out.size() == map.size;
  if (ok && subsamples.empty()) {
    memcpy(map.data, out.data(), out.size());
  } else if (ok) {
    size_t pos = 0;
    for (auto &e : subsamples) {
      pos += e.clear_bytes;
      size_t n = std::min<size_t>(e.cipher_bytes, map.size - std::min(pos, map.size));
      memcpy(map.data + pos, out.data() + pos, n);
      pos += e.cipher_bytes;
    }
  }
  gst_buffer_unmap(buf, &map);
  if (!ok) {
    GST_WARNING_OBJECT(self, "decrypt status %d for %" GST_PTR_FORMAT, status, info);
    if (status == cdm::kNoKey) {
      std::string report = host->key_report(kid);
      post_failure(self, "Widevine: the licence has no key for this stream (" + report + ")");
      GST_ELEMENT_ERROR(self, STREAM, DECRYPT_NOKEY,
                        ("Widevine: the licence has no key for this stream"), ("%s", report.c_str()));
    } else {
      post_failure(self, "Widevine: decryption failed (" + std::to_string(status) + ")");
      GST_ELEMENT_ERROR(self, STREAM, DECRYPT, ("Widevine: decryption failed (%d)", status),
                        (NULL));
    }
    return GST_FLOW_ERROR;
  }
  gst_buffer_remove_meta(buf, reinterpret_cast<GstMeta *>(meta));
  return GST_FLOW_OK;
}

// -- GObject -------------------------------------------------------------------

static void get_property(GObject *object, guint prop_id, GValue *value, GParamSpec *pspec) {
  switch (prop_id) {
    case PROP_CDM_VERSION: {
      std::string error;
      lindvb::WidevineHost *host = lindvb::WidevineHost::get(error);
      g_value_set_string(value, host ? host->version().c_str() : NULL);
      break;
    }
    default:
      G_OBJECT_WARN_INVALID_PROPERTY_ID(object, prop_id, pspec);
  }
}

static void finalize(GObject *object) {
  LinDVBWidevineDec *self = LINDVB_WIDEVINE_DEC(object);
  delete self->init_data;
  delete self->opened;
  g_mutex_clear(&self->lock);
  G_OBJECT_CLASS(lindvb_widevine_dec_parent_class)->finalize(object);
}

static void lindvb_widevine_dec_init(LinDVBWidevineDec *self) {
  g_mutex_init(&self->lock);
  self->init_data = new std::vector<lindvb::Bytes>();
  self->opened = new std::vector<lindvb::Bytes>();
  gst_base_transform_set_in_place(GST_BASE_TRANSFORM(self), TRUE);
  gst_base_transform_set_passthrough(GST_BASE_TRANSFORM(self), FALSE);
  gst_base_transform_set_gap_aware(GST_BASE_TRANSFORM(self), FALSE);
}

static void lindvb_widevine_dec_class_init(LinDVBWidevineDecClass *klass) {
  GObjectClass *gobject_class = G_OBJECT_CLASS(klass);
  GstElementClass *element_class = GST_ELEMENT_CLASS(klass);
  GstBaseTransformClass *trans_class = GST_BASE_TRANSFORM_CLASS(klass);

  gobject_class->finalize = finalize;
  gobject_class->get_property = get_property;
  g_object_class_install_property(
      gobject_class, PROP_CDM_VERSION,
      g_param_spec_string("cdm-version", "CDM version",
                          "Version of the Widevine CDM (loads it); NULL if it cannot load", NULL,
                          static_cast<GParamFlags>(G_PARAM_READABLE | G_PARAM_STATIC_STRINGS)));

  // GBytes *license_request(element, GBytes *challenge): the licence
  // server's answer to |challenge|, or NULL. Emitted from a streaming thread.
  signals[SIGNAL_LICENSE_REQUEST] = g_signal_new(
      "license-request", G_TYPE_FROM_CLASS(klass), G_SIGNAL_RUN_LAST, 0,
      g_signal_accumulator_first_wins, NULL, NULL, G_TYPE_BYTES, 1, G_TYPE_BYTES);

  gst_element_class_add_static_pad_template(element_class, &sink_template);
  gst_element_class_add_static_pad_template(element_class, &src_template);
  gst_element_class_set_static_metadata(
      element_class, "LinDVB Widevine decryptor", "Decryptor/Video/Audio",
      "Decrypts Widevine-protected CENC and CBCS samples with the Widevine CDM",
      "LinDVB");

  trans_class->transform_caps = GST_DEBUG_FUNCPTR(transform_caps);
  trans_class->transform_ip = GST_DEBUG_FUNCPTR(transform_ip);
  trans_class->sink_event = GST_DEBUG_FUNCPTR(sink_event);
  trans_class->transform_ip_on_passthrough = FALSE;
}

static gboolean plugin_init(GstPlugin *plugin) {
  GST_DEBUG_CATEGORY_INIT(widevinedec_debug, "lindvbwidevinedec", 0, "LinDVB Widevine decryptor");
  return gst_element_register(plugin, "lindvbwidevinedec", GST_RANK_PRIMARY,
                              LINDVB_TYPE_WIDEVINE_DEC);
}

#define PACKAGE "lindvb"
GST_PLUGIN_DEFINE(GST_VERSION_MAJOR, GST_VERSION_MINOR, lindvbwidevine,
                  "Widevine decryption for LinDVB", plugin_init, PLUGIN_VERSION, "GPL",
                  "LinDVB", "https://github.com/thommy87/LinDVB")
