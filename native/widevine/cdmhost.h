// SPDX-License-Identifier: GPL-2.0-or-later
// LinDVB: the host side of a Widevine Content Decryption Module.
#ifndef LINDVB_CDMHOST_H
#define LINDVB_CDMHOST_H

#include <condition_variable>
#include <functional>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <vector>

#include "cdm_api.h"

namespace lindvb {

typedef std::vector<uint8_t> Bytes;
// Sends a message of the CDM (license request, renewal) to the licence
// server; true and the server's answer in |response|, or false.
typedef std::function<bool(const Bytes &message, Bytes &response)> LicenseFunc;

class WidevineHost : public cdm::Host_10 {
 public:
  // The CDM of the process, loaded on first use from $LINDVB_WIDEVINE_CDM
  // (the path of libwidevinecdm.so); nullptr and |error| if that fails.
  static WidevineHost *get(std::string &error);
  const std::string &version() const { return version_; }

  // Opens a session for |init_data| (one or more PSSH boxes) and runs the
  // licence exchange through |func|. Returns once the licence is in place
  // (true) or failed (false, |error|). The same init data is only fetched
  // once per process.
  bool open_session(const Bytes &init_data, LicenseFunc func, std::string &error);
  // Waits up to |timeout_ms| for the key |kid| to become usable.
  bool wait_for_key(const Bytes &kid, int timeout_ms);
  // Lets the next open_session() for |init_data| fetch a new licence.
  void forget_session(const Bytes &init_data);
  // What the CDM said about the key |kid|, for error messages.
  std::string key_report(const Bytes &kid);
  cdm::Status decrypt(const cdm::InputBuffer_2 &in, Bytes &out);
  std::vector<Bytes> usable_keys();

  // cdm::Host_10
  cdm::Buffer *Allocate(uint32_t capacity) override;
  void SetTimer(int64_t delay_ms, void *context) override;
  cdm::Time GetCurrentWallTime() override;
  void OnInitialized(bool success) override;
  void OnResolveKeyStatusPromise(uint32_t promise_id, cdm::KeyStatus key_status) override;
  void OnResolveNewSessionPromise(uint32_t promise_id, const char *session_id,
                                  uint32_t session_id_size) override;
  void OnResolvePromise(uint32_t promise_id) override;
  void OnRejectPromise(uint32_t promise_id, cdm::Exception exception, uint32_t system_code,
                       const char *error_message, uint32_t error_message_size) override;
  void OnSessionMessage(const char *session_id, uint32_t session_id_size,
                        cdm::MessageType message_type, const char *message,
                        uint32_t message_size) override;
  void OnSessionKeysChange(const char *session_id, uint32_t session_id_size,
                           bool has_additional_usable_key, const cdm::KeyInformation *keys_info,
                           uint32_t keys_info_count) override;
  void OnExpirationChange(const char *session_id, uint32_t session_id_size,
                          cdm::Time new_expiry_time) override;
  void OnSessionClosed(const char *session_id, uint32_t session_id_size) override;
  void SendPlatformChallenge(const char *service_id, uint32_t service_id_size,
                             const char *challenge, uint32_t challenge_size) override;
  void EnableOutputProtection(uint32_t desired_protection_mask) override;
  void QueryOutputProtectionStatus() override;
  void OnDeferredInitializationDone(cdm::StreamType stream_type,
                                    cdm::Status decoder_status) override;
  cdm::FileIO *CreateFileIO(cdm::FileIOClient *client) override;
  void RequestStorageId(uint32_t version) override;

  // for FileIO and timers: runs |fn| with the CDM locked
  void with_cdm(const std::function<void(cdm::ContentDecryptionModule_10 *)> &fn);
  const std::string &storage_dir() const { return storage_dir_; }

 private:
  WidevineHost() {}
  bool load(std::string &error);
  struct Promise {
    bool done = false;
    bool ok = false;
    std::string session_id;
    std::string error;
  };
  struct Message {
    std::string session_id;
    cdm::MessageType type;
    Bytes data;
  };
  uint32_t new_promise();
  bool wait_promise(uint32_t id, Promise &result, int timeout_ms);
  bool exchange(const std::string &session_id, LicenseFunc &func, std::string &error,
                int first_wait_ms = 0);

  std::recursive_mutex cdm_mutex_;      // every call into the CDM
  cdm::ContentDecryptionModule_10 *cdm_ = nullptr;
  void *lib_ = nullptr;
  std::string version_;
  std::string storage_dir_;

  std::mutex state_mutex_;              // everything below
  std::condition_variable state_cv_;
  int initialized_ = 0;                 // 0 waiting, 1 ok, -1 failed
  uint32_t next_promise_ = 1;
  std::map<uint32_t, Promise> promises_;
  std::vector<Message> messages_;
  std::set<Bytes> usable_keys_;
  std::map<Bytes, int> key_status_;     // key id -> its last cdm::KeyStatus
  int licences_ = 0;                    // licence answers the CDM took
  std::map<Bytes, int> sessions_;       // init data -> 0 pending, 1 ok, -1 failed
  std::map<std::string, LicenseFunc> renewals_;  // session id -> its licence route
};

}  // namespace lindvb

#endif
