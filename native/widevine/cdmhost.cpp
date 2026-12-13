// SPDX-License-Identifier: GPL-2.0-or-later
// LinDVB: the host side of a Widevine Content Decryption Module.
//
// The CDM (Google's libwidevinecdm.so, the same file Chrome and Firefox use)
// is not part of LinDVB: it is loaded at run time from the path in
// $LINDVB_WIDEVINE_CDM. Every call into it is made with one lock held, as
// the CDM expects one caller at a time. Its callbacks (Host_10) only record
// what happened; the licence exchange itself runs outside the lock.

#include "cdmhost.h"

#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#include <chrono>
#include <thread>

namespace lindvb {

static const char KEY_SYSTEM[] = "com.widevine.alpha";
static const int PROMISE_TIMEOUT_MS = 15000;
static const int MAX_EXCHANGES = 8;

// -- buffers -------------------------------------------------------------------

class HostBuffer : public cdm::Buffer {
 public:
  explicit HostBuffer(uint32_t capacity)
      : data_(static_cast<uint8_t *>(malloc(capacity ? capacity : 1))), capacity_(capacity) {}
  void Destroy() override { delete this; }
  uint32_t Capacity() const override { return capacity_; }
  uint8_t *Data() override { return data_; }
  void SetSize(uint32_t size) override { size_ = size <= capacity_ ? size : capacity_; }
  uint32_t Size() const override { return size_; }

 private:
  ~HostBuffer() override { free(data_); }
  uint8_t *data_;
  uint32_t capacity_;
  uint32_t size_ = 0;
};

class HostDecryptedBlock : public cdm::DecryptedBlock {
 public:
  ~HostDecryptedBlock() override {
    if (buffer_) buffer_->Destroy();
  }
  void SetDecryptedBuffer(cdm::Buffer *buffer) override {
    if (buffer_ && buffer_ != buffer) buffer_->Destroy();
    buffer_ = buffer;
  }
  cdm::Buffer *DecryptedBuffer() override { return buffer_; }
  void SetTimestamp(int64_t timestamp) override { timestamp_ = timestamp; }
  int64_t Timestamp() const override { return timestamp_; }

 private:
  cdm::Buffer *buffer_ = nullptr;
  int64_t timestamp_ = 0;
};

// -- storage (the CDM keeps its device certificate there) ----------------------

class HostFileIO : public cdm::FileIO {
 public:
  HostFileIO(WidevineHost *host, cdm::FileIOClient *client) : host_(host), client_(client) {}

  void Open(const char *name, uint32_t size) override {
    std::string file(name, size);
    bool ok = !file.empty() && file.find('/') == std::string::npos && file[0] != '_' &&
              !host_->storage_dir().empty();
    if (ok) path_ = host_->storage_dir() + "/" + file;
    later([this, ok](cdm::FileIOClient *c) {
      c->OnOpenComplete(ok ? cdm::FileIOClient::Status::kSuccess
                           : cdm::FileIOClient::Status::kError);
    });
  }

  void Read() override {
    Bytes data;
    bool ok = !path_.empty();
    if (ok) {
      FILE *f = fopen(path_.c_str(), "rb");
      if (f) {
        uint8_t chunk[16384];
        size_t n;
        while ((n = fread(chunk, 1, sizeof chunk, f)) > 0) data.insert(data.end(), chunk, chunk + n);
        fclose(f);
      }
    }
    later([ok, data](cdm::FileIOClient *c) {
      c->OnReadComplete(ok ? cdm::FileIOClient::Status::kSuccess
                           : cdm::FileIOClient::Status::kError,
                        data.data(), static_cast<uint32_t>(data.size()));
    });
  }

  void Write(const uint8_t *data, uint32_t size) override {
    bool ok = !path_.empty();
    if (ok && size == 0) {
      unlink(path_.c_str());
    } else if (ok) {
      std::string tmp = path_ + ".tmp";
      FILE *f = fopen(tmp.c_str(), "wb");
      ok = f && fwrite(data, 1, size, f) == size;
      if (f) ok = (fclose(f) == 0) && ok;
      ok = ok && rename(tmp.c_str(), path_.c_str()) == 0;
    }
    later([ok](cdm::FileIOClient *c) {
      c->OnWriteComplete(ok ? cdm::FileIOClient::Status::kSuccess
                            : cdm::FileIOClient::Status::kError);
    });
  }

  void Close() override {
    std::lock_guard<std::mutex> l(mutex_);
    closed_ = true;
    if (!pending_) delete this;
  }

 private:
  ~HostFileIO() override {}
  // the CDM wants its answers after the call returned, as in a browser
  void later(std::function<void(cdm::FileIOClient *)> fn) {
    {
      std::lock_guard<std::mutex> l(mutex_);
      pending_++;
    }
    std::thread([this, fn]() {
      host_->with_cdm([this, &fn](cdm::ContentDecryptionModule_10 *) {
        bool closed;
        {
          std::lock_guard<std::mutex> l(mutex_);
          closed = closed_;
        }
        if (!closed) fn(client_);
      });
      bool gone;
      {
        std::lock_guard<std::mutex> l(mutex_);
        gone = --pending_ == 0 && closed_;
      }
      if (gone) delete this;
    }).detach();
  }

  WidevineHost *host_;
  cdm::FileIOClient *client_;
  std::string path_;
  std::mutex mutex_;
  int pending_ = 0;
  bool closed_ = false;
};

// -- loading -------------------------------------------------------------------

static void *get_host(int version, void *user_data) {
  if (version != cdm::Host_10::kVersion) return nullptr;
  return static_cast<cdm::Host_10 *>(static_cast<WidevineHost *>(user_data));
}

static void make_dirs(const std::string &path) {
  for (size_t i = 1; i <= path.size(); i++) {
    if (i == path.size() || path[i] == '/') mkdir(path.substr(0, i).c_str(), 0700);
  }
}

WidevineHost *WidevineHost::get(std::string &error) {
  static std::mutex mutex;
  static WidevineHost *host = nullptr;
  static std::string load_error, tried;
  std::lock_guard<std::mutex> l(mutex);
  const char *env = getenv("LINDVB_WIDEVINE_CDM");
  std::string path = env ? env : "";
  // a failed attempt is tried again once the application names another CDM
  // (the user installed one meanwhile); a loaded CDM stays for the process
  if (!host && (load_error.empty() || path != tried)) {
    tried = path;
    load_error.clear();
    WidevineHost *h = new WidevineHost();
    if (h->load(load_error)) host = h;
    // a failed instance is left alone: the CDM may still hold it
  }
  error = load_error;
  return host;
}

bool WidevineHost::load(std::string &error) {
  const char *path = getenv("LINDVB_WIDEVINE_CDM");
  if (!path || !*path) {
    error = "no Widevine CDM set up (LINDVB_WIDEVINE_CDM)";
    return false;
  }
  const char *storage = getenv("LINDVB_WIDEVINE_STORAGE");
  if (storage && *storage) {
    storage_dir_ = storage;
    make_dirs(storage_dir_);
  }
  lib_ = dlopen(path, RTLD_NOW | RTLD_LOCAL);
  if (!lib_) {
    const char *e = dlerror();
    error = std::string("cannot load the Widevine CDM: ") + (e ? e : path);
    return false;
  }
  auto init = reinterpret_cast<InitializeCdmModuleFunc>(dlsym(lib_, "InitializeCdmModule_4"));
  auto create = reinterpret_cast<CreateCdmInstanceFunc>(dlsym(lib_, "CreateCdmInstance"));
  auto get_version = reinterpret_cast<GetCdmVersionFunc>(dlsym(lib_, "GetCdmVersion"));
  if (!init || !create) {
    error = "not a Widevine CDM of module version 4: " + std::string(path);
    return false;
  }
  init();
  if (get_version && get_version()) version_ = get_version();
  {
    std::lock_guard<std::recursive_mutex> l(cdm_mutex_);
    cdm_ = static_cast<cdm::ContentDecryptionModule_10 *>(
        create(cdm::ContentDecryptionModule_10::kVersion, KEY_SYSTEM, sizeof KEY_SYSTEM - 1,
               get_host, this));
    if (!cdm_) {
      error = "the Widevine CDM " + version_ + " does not offer interface 10";
      return false;
    }
    cdm_->Initialize(false, !storage_dir_.empty(), false);
  }
  std::unique_lock<std::mutex> l(state_mutex_);
  if (!state_cv_.wait_for(l, std::chrono::milliseconds(PROMISE_TIMEOUT_MS),
                          [this] { return initialized_ != 0; }) ||
      initialized_ < 0) {
    error = "the Widevine CDM did not start";
    return false;
  }
  return true;
}

void WidevineHost::with_cdm(const std::function<void(cdm::ContentDecryptionModule_10 *)> &fn) {
  std::lock_guard<std::recursive_mutex> l(cdm_mutex_);
  if (cdm_) fn(cdm_);
}

// -- sessions ------------------------------------------------------------------

uint32_t WidevineHost::new_promise() {
  std::lock_guard<std::mutex> l(state_mutex_);
  uint32_t id = next_promise_++;
  promises_[id] = Promise();
  return id;
}

bool WidevineHost::wait_promise(uint32_t id, Promise &result, int timeout_ms) {
  std::unique_lock<std::mutex> l(state_mutex_);
  bool done = state_cv_.wait_for(l, std::chrono::milliseconds(timeout_ms),
                                 [this, id] { return promises_[id].done; });
  result = promises_[id];
  promises_.erase(id);
  if (!done) result.error = "no answer from the Widevine CDM";
  return done && result.ok;
}

// Sends the session's licence messages to the licence server and their
// answers to the CDM. With |first_wait_ms| it waits that long for the first
// message: the CDM may resolve the new session's promise before it has
// generated the licence request (from another thread), and a session
// without a licence leaves every sample without its key.
bool WidevineHost::exchange(const std::string &session_id, LicenseFunc &func,
                            std::string &error, int first_wait_ms) {
  for (int round = 0; round < MAX_EXCHANGES; round++) {
    Message msg;
    {
      std::unique_lock<std::mutex> l(state_mutex_);
      auto pending = [this, &session_id] {
        auto it = messages_.begin();
        while (it != messages_.end() && it->session_id != session_id) ++it;
        return it;
      };
      if (round == 0 && first_wait_ms > 0 &&
          !state_cv_.wait_for(l, std::chrono::milliseconds(first_wait_ms),
                              [&] { return pending() != messages_.end(); })) {
        error = "the Widevine CDM made no licence request";
        return false;
      }
      auto it = pending();
      if (it == messages_.end()) return true;
      msg = *it;
      messages_.erase(it);
    }
    Bytes response;
    if (!func(msg.data, response) || response.empty()) {
      error = "the licence server refused the licence request";
      return false;
    }
    uint32_t pid = new_promise();
    {
      std::lock_guard<std::recursive_mutex> l(cdm_mutex_);
      cdm_->UpdateSession(pid, session_id.data(), static_cast<uint32_t>(session_id.size()),
                          response.data(), static_cast<uint32_t>(response.size()));
    }
    Promise p;
    if (!wait_promise(pid, p, PROMISE_TIMEOUT_MS)) {
      error = "the Widevine CDM rejected the licence: " + p.error;
      return false;
    }
    {
      std::lock_guard<std::mutex> l(state_mutex_);
      licences_++;
    }
  }
  error = "too many licence messages";
  return false;
}

bool WidevineHost::open_session(const Bytes &init_data, LicenseFunc func, std::string &error) {
  {
    std::unique_lock<std::mutex> l(state_mutex_);
    auto it = sessions_.find(init_data);
    if (it != sessions_.end()) {
      state_cv_.wait(l, [this, &init_data] { return sessions_[init_data] != 0; });
      if (sessions_[init_data] > 0) return true;
      sessions_.erase(init_data);   // a failed one may be tried again
    }
    sessions_[init_data] = 0;
  }
  uint32_t pid = new_promise();
  {
    std::lock_guard<std::recursive_mutex> l(cdm_mutex_);
    cdm_->CreateSessionAndGenerateRequest(pid, cdm::kTemporary, cdm::kCenc, init_data.data(),
                                          static_cast<uint32_t>(init_data.size()));
  }
  Promise p;
  bool ok = wait_promise(pid, p, PROMISE_TIMEOUT_MS);
  if (!ok) error = "the Widevine CDM refused the stream's PSSH data: " + p.error;
  if (ok) ok = exchange(p.session_id, func, error, PROMISE_TIMEOUT_MS);
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    sessions_[init_data] = ok ? 1 : -1;
    if (ok) renewals_[p.session_id] = func;
  }
  state_cv_.notify_all();
  return ok;
}

void WidevineHost::forget_session(const Bytes &init_data) {
  std::lock_guard<std::mutex> l(state_mutex_);
  auto it = sessions_.find(init_data);
  if (it != sessions_.end() && it->second != 0) sessions_.erase(it);
}

std::string WidevineHost::key_report(const Bytes &kid) {
  static const char *names[] = {"usable", "internal error", "expired", "output restricted",
                                "output downscaled", "pending", "released"};
  std::string hex;
  for (auto b : kid) {
    char two[3];
    snprintf(two, sizeof two, "%02x", b);
    hex += two;
  }
  std::lock_guard<std::mutex> l(state_mutex_);
  std::string where = std::to_string(licences_) + " licence(s), " +
                      std::to_string(key_status_.size()) + " key(s)";
  auto it = key_status_.find(kid);
  if (it == key_status_.end()) return "key " + hex + " is not in the licence; " + where;
  int st = it->second;
  std::string name = st >= 0 && st < 7 ? names[st] : std::to_string(st);
  return "key " + hex + " is " + name + "; " + where;
}

bool WidevineHost::wait_for_key(const Bytes &kid, int timeout_ms) {
  std::unique_lock<std::mutex> l(state_mutex_);
  return state_cv_.wait_for(l, std::chrono::milliseconds(timeout_ms),
                            [this, &kid] { return usable_keys_.count(kid) > 0; });
}

cdm::Status WidevineHost::decrypt(const cdm::InputBuffer_2 &in, Bytes &out) {
  HostDecryptedBlock block;
  cdm::Status status;
  {
    std::lock_guard<std::recursive_mutex> l(cdm_mutex_);
    status = cdm_->Decrypt(in, &block);
  }

  if (status == cdm::kSuccess) {
    cdm::Buffer *b = block.DecryptedBuffer();
    if (!b) return cdm::kDecryptError;
    out.assign(b->Data(), b->Data() + b->Size());
  }
  return status;
}

std::vector<Bytes> WidevineHost::usable_keys() {
  std::lock_guard<std::mutex> l(state_mutex_);
  return std::vector<Bytes>(usable_keys_.begin(), usable_keys_.end());
}

// -- Host_10 -------------------------------------------------------------------

cdm::Buffer *WidevineHost::Allocate(uint32_t capacity) { return new HostBuffer(capacity); }

void WidevineHost::SetTimer(int64_t delay_ms, void *context) {
  std::thread([this, delay_ms, context]() {
    std::this_thread::sleep_for(std::chrono::milliseconds(delay_ms));
    with_cdm([context](cdm::ContentDecryptionModule_10 *c) { c->TimerExpired(context); });
    // a renewal the timer asked for goes to the licence server
    std::vector<std::pair<std::string, LicenseFunc>> due;
    {
      std::lock_guard<std::mutex> l(state_mutex_);
      for (auto &m : messages_) {
        auto r = renewals_.find(m.session_id);
        if (r != renewals_.end()) due.emplace_back(m.session_id, r->second);
      }
    }
    for (auto &d : due) {
      std::string error;
      if (!exchange(d.first, d.second, error)) fprintf(stderr, "LinDVB Widevine: %s\n", error.c_str());
    }
  }).detach();
}

cdm::Time WidevineHost::GetCurrentWallTime() {
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  return tv.tv_sec + tv.tv_usec / 1e6;
}

void WidevineHost::OnInitialized(bool success) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    initialized_ = success ? 1 : -1;
  }
  state_cv_.notify_all();
}

void WidevineHost::OnResolveKeyStatusPromise(uint32_t promise_id, cdm::KeyStatus) {
  OnResolvePromise(promise_id);
}

void WidevineHost::OnResolveNewSessionPromise(uint32_t promise_id, const char *session_id,
                                              uint32_t session_id_size) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    Promise &p = promises_[promise_id];
    p.done = p.ok = true;
    p.session_id.assign(session_id, session_id_size);
  }
  state_cv_.notify_all();
}

void WidevineHost::OnResolvePromise(uint32_t promise_id) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    Promise &p = promises_[promise_id];
    p.done = p.ok = true;
  }
  state_cv_.notify_all();
}

void WidevineHost::OnRejectPromise(uint32_t promise_id, cdm::Exception exception,
                                   uint32_t system_code, const char *error_message,
                                   uint32_t error_message_size) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    Promise &p = promises_[promise_id];
    p.done = true;
    p.ok = false;
    p.error = std::string(error_message ? error_message : "", error_message_size) +
              " (exception " + std::to_string(exception) + ", code " +
              std::to_string(system_code) + ")";
  }
  state_cv_.notify_all();
}

void WidevineHost::OnSessionMessage(const char *session_id, uint32_t session_id_size,
                                    cdm::MessageType message_type, const char *message,
                                    uint32_t message_size) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    Message m;
    m.session_id.assign(session_id, session_id_size);
    m.type = message_type;
    m.data.assign(message, message + message_size);
    messages_.push_back(m);
  }
  state_cv_.notify_all();
}

void WidevineHost::OnSessionKeysChange(const char *, uint32_t, bool,
                                       const cdm::KeyInformation *keys_info,
                                       uint32_t keys_info_count) {
  {
    std::lock_guard<std::mutex> l(state_mutex_);
    for (uint32_t i = 0; i < keys_info_count; i++) {
      Bytes kid(keys_info[i].key_id, keys_info[i].key_id + keys_info[i].key_id_size);
      key_status_[kid] = keys_info[i].status;
      if (keys_info[i].status == cdm::kUsable || keys_info[i].status == cdm::kOutputDownscaled)
        usable_keys_.insert(kid);
      else
        usable_keys_.erase(kid);
    }
  }
  state_cv_.notify_all();
}

void WidevineHost::OnExpirationChange(const char *, uint32_t, cdm::Time) {}
void WidevineHost::OnSessionClosed(const char *, uint32_t) {}
void WidevineHost::SendPlatformChallenge(const char *, uint32_t, const char *, uint32_t) {}
void WidevineHost::EnableOutputProtection(uint32_t) {}

void WidevineHost::QueryOutputProtectionStatus() {
  // A desktop has no output protection; say so, from the CDM's own thread order.
  std::thread([this]() {
    with_cdm([](cdm::ContentDecryptionModule_10 *c) {
      c->OnQueryOutputProtectionStatus(cdm::kQuerySucceeded, cdm::kLinkTypeNone,
                                       cdm::kProtectionNone);
    });
  }).detach();
}

void WidevineHost::OnDeferredInitializationDone(cdm::StreamType, cdm::Status) {}

cdm::FileIO *WidevineHost::CreateFileIO(cdm::FileIOClient *client) {
  return new HostFileIO(this, client);
}

void WidevineHost::RequestStorageId(uint32_t version) {
  std::thread([this, version]() {
    with_cdm([version](cdm::ContentDecryptionModule_10 *c) { c->OnStorageId(version, nullptr, 0); });
  }).detach();
}

}  // namespace lindvb
