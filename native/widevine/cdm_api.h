// SPDX-License-Identifier: BSD-3-Clause
//
// The part of the Content Decryption Module interface (module version 4,
// CDM interface 10, host interface 10) that LinDVB's decryptor uses.
// Declarations follow Chromium's media/cdm/api/content_decryption_module.h,
// Copyright 2012 The Chromium Authors, under the BSD 3-Clause licence that
// is in native/widevine/LICENSE.chromium. Types LinDVB never touches are
// left incomplete; the order of the virtual methods is the ABI and must not
// change.

#ifndef LINDVB_CDM_API_H
#define LINDVB_CDM_API_H

#include <stdint.h>

#define CDM_CLASS_API __attribute__((visibility("default")))

extern "C" {
typedef void *(*GetCdmHostFunc)(int host_interface_version, void *user_data);
typedef void (*InitializeCdmModuleFunc)();
typedef void (*DeinitializeCdmModuleFunc)();
typedef void *(*CreateCdmInstanceFunc)(int cdm_interface_version, const char *key_system,
                                       uint32_t key_system_size,
                                       GetCdmHostFunc get_cdm_host_func, void *user_data);
typedef const char *(*GetCdmVersionFunc)();
}

namespace cdm {

enum Status : uint32_t {
  kSuccess = 0,
  kNeedMoreData,
  kNoKey,
  kInitializationError,
  kDecryptError,
  kDecodeError,
  kDeferredInitialization
};

enum Exception : uint32_t {
  kExceptionTypeError,
  kExceptionNotSupportedError,
  kExceptionInvalidStateError,
  kExceptionQuotaExceededError
};

enum class EncryptionScheme : uint32_t { kUnencrypted = 0, kCenc, kCbcs };

struct Pattern {
  uint32_t crypt_byte_block;
  uint32_t skip_byte_block;
};

typedef double Time;

struct SubsampleEntry {
  uint32_t clear_bytes;
  uint32_t cipher_bytes;
};

struct InputBuffer_2 {
  const uint8_t *data;
  uint32_t data_size;
  EncryptionScheme encryption_scheme;
  const uint8_t *key_id;
  uint32_t key_id_size;
  uint32_t : 32;
  const uint8_t *iv;
  uint32_t iv_size;
  uint32_t : 32;
  const struct SubsampleEntry *subsamples;
  uint32_t num_subsamples;
  uint32_t : 32;
  Pattern pattern;
  int64_t timestamp;
};
static_assert(sizeof(InputBuffer_2) == (sizeof(void *) == 8 ? 80 : 64), "InputBuffer_2 size");

struct AudioDecoderConfig_2;
struct VideoDecoderConfig_2;
struct PlatformChallengeResponse;
class VideoFrame;
class AudioFrames;

enum StreamType : uint32_t { kStreamTypeAudio = 0, kStreamTypeVideo = 1 };

enum KeyStatus : uint32_t {
  kUsable = 0,
  kInternalError = 1,
  kExpired = 2,
  kOutputRestricted = 3,
  kOutputDownscaled = 4,
  kStatusPending = 5,
  kReleased = 6
};

struct KeyInformation {
  const uint8_t *key_id;
  uint32_t key_id_size;
  KeyStatus status;
  uint32_t system_code;
};

enum OutputProtectionMethods : uint32_t { kProtectionNone = 0, kProtectionHDCP = 1 << 0 };
enum OutputLinkTypes : uint32_t { kLinkTypeNone = 0, kLinkTypeUnknown = 1 << 0,
                                  kLinkTypeInternal = 1 << 1 };
enum QueryResult : uint32_t { kQuerySucceeded = 0, kQueryFailed };
enum InitDataType : uint32_t { kCenc = 0, kKeyIds = 1, kWebM = 2 };
enum SessionType : uint32_t { kTemporary = 0, kPersistentLicense = 1,
                              kPersistentUsageRecord = 2 };
enum MessageType : uint32_t { kLicenseRequest = 0, kLicenseRenewal = 1, kLicenseRelease = 2,
                              kIndividualizationRequest = 3 };
enum HdcpVersion : uint32_t { kHdcpVersionNone };

struct Policy {
  HdcpVersion min_hdcp_version;
};

class CDM_CLASS_API Buffer {
 public:
  virtual void Destroy() = 0;
  virtual uint32_t Capacity() const = 0;
  virtual uint8_t *Data() = 0;
  virtual void SetSize(uint32_t size) = 0;
  virtual uint32_t Size() const = 0;

 protected:
  Buffer() {}
  virtual ~Buffer() {}
};

class CDM_CLASS_API DecryptedBlock {
 public:
  virtual void SetDecryptedBuffer(Buffer *buffer) = 0;
  virtual Buffer *DecryptedBuffer() = 0;
  virtual void SetTimestamp(int64_t timestamp) = 0;
  virtual int64_t Timestamp() const = 0;

 protected:
  DecryptedBlock() {}
  virtual ~DecryptedBlock() {}
};

class CDM_CLASS_API FileIO {
 public:
  virtual void Open(const char *file_name, uint32_t file_name_size) = 0;
  virtual void Read() = 0;
  virtual void Write(const uint8_t *data, uint32_t data_size) = 0;
  virtual void Close() = 0;

 protected:
  FileIO() {}
  virtual ~FileIO() {}
};

class CDM_CLASS_API FileIOClient {
 public:
  enum class Status : uint32_t { kSuccess = 0, kInUse, kError };
  virtual void OnOpenComplete(Status status) = 0;
  virtual void OnReadComplete(Status status, const uint8_t *data, uint32_t data_size) = 0;
  virtual void OnWriteComplete(Status status) = 0;

 protected:
  FileIOClient() {}
  virtual ~FileIOClient() {}
};

class CDM_CLASS_API ContentDecryptionModule_10 {
 public:
  static const int kVersion = 10;
  virtual void Initialize(bool allow_distinctive_identifier, bool allow_persistent_state,
                          bool use_hw_secure_codecs) = 0;
  virtual void GetStatusForPolicy(uint32_t promise_id, const Policy &policy) = 0;
  virtual void SetServerCertificate(uint32_t promise_id, const uint8_t *data,
                                    uint32_t size) = 0;
  virtual void CreateSessionAndGenerateRequest(uint32_t promise_id, SessionType session_type,
                                               InitDataType init_data_type,
                                               const uint8_t *init_data,
                                               uint32_t init_data_size) = 0;
  virtual void LoadSession(uint32_t promise_id, SessionType session_type,
                           const char *session_id, uint32_t session_id_size) = 0;
  virtual void UpdateSession(uint32_t promise_id, const char *session_id,
                             uint32_t session_id_size, const uint8_t *response,
                             uint32_t response_size) = 0;
  virtual void CloseSession(uint32_t promise_id, const char *session_id,
                            uint32_t session_id_size) = 0;
  virtual void RemoveSession(uint32_t promise_id, const char *session_id,
                             uint32_t session_id_size) = 0;
  virtual void TimerExpired(void *context) = 0;
  virtual Status Decrypt(const InputBuffer_2 &encrypted_buffer,
                         DecryptedBlock *decrypted_buffer) = 0;
  virtual Status InitializeAudioDecoder(const AudioDecoderConfig_2 &config) = 0;
  virtual Status InitializeVideoDecoder(const VideoDecoderConfig_2 &config) = 0;
  virtual void DeinitializeDecoder(StreamType decoder_type) = 0;
  virtual void ResetDecoder(StreamType decoder_type) = 0;
  virtual Status DecryptAndDecodeFrame(const InputBuffer_2 &encrypted_buffer,
                                       VideoFrame *video_frame) = 0;
  virtual Status DecryptAndDecodeSamples(const InputBuffer_2 &encrypted_buffer,
                                         AudioFrames *audio_frames) = 0;
  virtual void OnPlatformChallengeResponse(const PlatformChallengeResponse &response) = 0;
  virtual void OnQueryOutputProtectionStatus(QueryResult result, uint32_t link_mask,
                                             uint32_t output_protection_mask) = 0;
  virtual void OnStorageId(uint32_t version, const uint8_t *storage_id,
                           uint32_t storage_id_size) = 0;
  virtual void Destroy() = 0;

 protected:
  ContentDecryptionModule_10() {}
  virtual ~ContentDecryptionModule_10() {}
};

class CDM_CLASS_API Host_10 {
 public:
  static const int kVersion = 10;
  virtual Buffer *Allocate(uint32_t capacity) = 0;
  virtual void SetTimer(int64_t delay_ms, void *context) = 0;
  virtual Time GetCurrentWallTime() = 0;
  virtual void OnInitialized(bool success) = 0;
  virtual void OnResolveKeyStatusPromise(uint32_t promise_id, KeyStatus key_status) = 0;
  virtual void OnResolveNewSessionPromise(uint32_t promise_id, const char *session_id,
                                          uint32_t session_id_size) = 0;
  virtual void OnResolvePromise(uint32_t promise_id) = 0;
  virtual void OnRejectPromise(uint32_t promise_id, Exception exception,
                               uint32_t system_code, const char *error_message,
                               uint32_t error_message_size) = 0;
  virtual void OnSessionMessage(const char *session_id, uint32_t session_id_size,
                                MessageType message_type, const char *message,
                                uint32_t message_size) = 0;
  virtual void OnSessionKeysChange(const char *session_id, uint32_t session_id_size,
                                   bool has_additional_usable_key,
                                   const KeyInformation *keys_info,
                                   uint32_t keys_info_count) = 0;
  virtual void OnExpirationChange(const char *session_id, uint32_t session_id_size,
                                  Time new_expiry_time) = 0;
  virtual void OnSessionClosed(const char *session_id, uint32_t session_id_size) = 0;
  virtual void SendPlatformChallenge(const char *service_id, uint32_t service_id_size,
                                     const char *challenge, uint32_t challenge_size) = 0;
  virtual void EnableOutputProtection(uint32_t desired_protection_mask) = 0;
  virtual void QueryOutputProtectionStatus() = 0;
  virtual void OnDeferredInitializationDone(StreamType stream_type,
                                            Status decoder_status) = 0;
  virtual FileIO *CreateFileIO(FileIOClient *client) = 0;
  virtual void RequestStorageId(uint32_t version) = 0;

 protected:
  Host_10() {}
  virtual ~Host_10() {}
};

}  // namespace cdm

#endif
