// logger.cpp
//
// Files under /logs:
//   current.log              being appended to
//   NNNNNNNN-EEEEEEEEEE.log  closed: sequence number + epoch of its last line
//                            (0 if the clock wasn't synced when it closed)
// The closing epoch in the name lets retention work without relying on
// LittleFS mtime support.
#include "logger.h"
#include "config.h"
#include <LittleFS.h>
#include <Preferences.h>
#include <esp_system.h>
#include <sys/time.h>
#include <time.h>
#include <algorithm>

static const char* LOG_DIR = "/logs";
static const char* CUR_LOG = "/logs/current.log";

static portMUX_TYPE      s_bufMux  = portMUX_INITIALIZER_UNLOCKED;
static char*             s_buf     = nullptr;   // pending lines (PSRAM)
static char*             s_out     = nullptr;   // flush snapshot of s_buf (PSRAM)
static size_t            s_len     = 0;
static uint32_t          s_dropped = 0;         // lines lost to a full buffer
static SemaphoreHandle_t s_fsLock  = nullptr;   // flush vs. web reads vs. clear
static volatile bool     s_hold    = false;
static bool              s_fsOk    = false;
static uint32_t          s_seq     = 0;         // highest closed-file sequence
static uint32_t          s_curOpenedMs = 0;     // when current.log started (this boot)

bool log_time_synced() { return time(nullptr) > 1700000000; }

static int stamp(char* out, size_t n) {
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  if (tv.tv_sec > 1700000000) {
    struct tm tm;
    localtime_r(&tv.tv_sec, &tm);
    return snprintf(out, n, "%04d-%02d-%02d %02d:%02d:%02d.%03d ",
                    tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                    tm.tm_hour, tm.tm_min, tm.tm_sec, (int)(tv.tv_usec / 1000));
  }
  uint32_t ms = millis();      // no wall clock yet: uptime
  return snprintf(out, n, "+%lu.%03lu ", (unsigned long)(ms / 1000), (unsigned long)(ms % 1000));
}

void log_line(const char* msg) {
  // one line per call: trim surrounding newlines, fold any inner ones
  while (*msg == '\n' || *msg == '\r') msg++;
  char line[288];
  int tl = stamp(line, sizeof(line));
  size_t m = strlen(msg);
  while (m && (msg[m - 1] == '\n' || msg[m - 1] == '\r')) m--;
  if (m > sizeof(line) - tl - 2) m = sizeof(line) - tl - 2;
  for (size_t i = 0; i < m; i++) line[tl + i] = (msg[i] == '\n') ? ' ' : msg[i];
  size_t n = tl + m;
  line[n++] = '\n';

  Serial.write((const uint8_t*)line + tl, n - tl);

  if (!s_buf) return;
  portENTER_CRITICAL(&s_bufMux);
  if (s_len + n <= LOG_BUF_BYTES) { memcpy(s_buf + s_len, line, n); s_len += n; }
  else                            s_dropped++;
  portEXIT_CRITICAL(&s_bufMux);
}

void applog(const char* fmt, ...) {
  char msg[256];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(msg, sizeof(msg), fmt, ap);
  va_end(ap);
  log_line(msg);
}

void log_hold(bool hold) { s_hold = hold; }

// ---- file bookkeeping (call with s_fsLock held) ----------------------------
struct ClosedLog { uint32_t seq; uint32_t end; String name; size_t size; };

static std::vector<ClosedLog> closedLogs() {
  std::vector<ClosedLog> v;
  File dir = LittleFS.open(LOG_DIR);
  if (!dir) return v;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    unsigned long seq = 0, end = 0;
    String name = f.name();
    if (sscanf(name.c_str(), "%lu-%lu.log", &seq, &end) == 2)
      v.push_back({(uint32_t)seq, (uint32_t)end, name, f.size()});
  }
  std::sort(v.begin(), v.end(), [](const ClosedLog& a, const ClosedLog& b) { return a.seq < b.seq; });
  return v;
}

static size_t currentSize() {
  File f = LittleFS.open(CUR_LOG, "r");
  return f ? f.size() : 0;
}

static void prune() {
  auto v = closedLogs();
  size_t total = currentSize();
  for (auto& c : v) total += c.size;
  time_t now = time(nullptr);
  for (auto& c : v) {
    bool tooOld = log_time_synced() && c.end && (now - (time_t)c.end) > (time_t)LOG_KEEP_HOURS * 3600;
    if (!tooOld && total <= LOG_TOTAL_BYTES) break;     // oldest-first, so the rest are newer
    LittleFS.remove(String(LOG_DIR) + "/" + c.name);
    total -= c.size;
  }
}

static void rotate() {
  uint32_t end = log_time_synced() ? (uint32_t)time(nullptr) : 0;
  char name[48];
  snprintf(name, sizeof(name), "%s/%08lu-%lu.log", LOG_DIR, (unsigned long)++s_seq, (unsigned long)end);
  LittleFS.rename(CUR_LOG, name);
  s_curOpenedMs = millis();
  prune();
}

static void flushNow() {
  xSemaphoreTake(s_fsLock, portMAX_DELAY);
  portENTER_CRITICAL(&s_bufMux);           // swap buffers; writers continue into the empty one
  size_t   n       = s_len;
  uint32_t dropped = s_dropped;
  char*    full    = s_buf;
  s_buf = s_out;
  s_out = full;
  s_len = 0;
  s_dropped = 0;
  portEXIT_CRITICAL(&s_bufMux);

  if (n || dropped) {
    File f = LittleFS.open(CUR_LOG, "a");
    if (f) {
      f.write((const uint8_t*)s_out, n);
      if (dropped) f.printf("[log] %lu lines dropped (buffer full)\n", (unsigned long)dropped);
      size_t sz = f.size();
      f.close();
      if (sz >= LOG_FILE_BYTES ||
          millis() - s_curOpenedMs >= (uint32_t)LOG_FILE_HOURS * 3600UL * 1000UL)
        rotate();
    }
  }
  xSemaphoreGive(s_fsLock);
}

static void flushTask(void*) {
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(LOG_FLUSH_MS));
    if (!s_hold) flushNow();
  }
}

static const char* resetReason() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON:   return "power-on";
    case ESP_RST_SW:        return "software";
    case ESP_RST_PANIC:     return "PANIC";
    case ESP_RST_INT_WDT:   return "INTERRUPT WDT";
    case ESP_RST_TASK_WDT:  return "TASK WDT";
    case ESP_RST_WDT:       return "WDT";
    case ESP_RST_BROWNOUT:  return "BROWNOUT";
    case ESP_RST_DEEPSLEEP: return "deep-sleep";
    case ESP_RST_USB:       return "usb";
    case ESP_RST_EXT:       return "external";
    default:                return "other";
  }
}

void log_begin() {
  s_buf = (char*)heap_caps_malloc(LOG_BUF_BYTES, MALLOC_CAP_SPIRAM);
  s_out = (char*)heap_caps_malloc(LOG_BUF_BYTES, MALLOC_CAP_SPIRAM);
  s_fsLock = xSemaphoreCreateMutex();

  Preferences p;
  p.begin("grindbw_log", false);
  uint32_t boots = p.getUInt("boots", 0) + 1;
  p.putUInt("boots", boots);
  p.end();

  // First boot formats the partition (it was never LittleFS before).
  s_fsOk = s_buf && s_out && LittleFS.begin(true);
  if (s_fsOk) {
    LittleFS.mkdir(LOG_DIR);
    auto v = closedLogs();
    if (!v.empty()) s_seq = v.back().seq;
    s_curOpenedMs = millis();
    xTaskCreatePinnedToCore(flushTask, "logflush", 4096, nullptr, 1, nullptr, 0);
  } else {
    free(s_buf); free(s_out);
    s_buf = s_out = nullptr;      // serial-only from here on
  }

  applog("=== GRIND-BW boot #%lu, reset: %s, built %s %s ===",
         (unsigned long)boots, resetReason(), __DATE__, __TIME__);
  if (s_fsOk)
    applog("[log] LittleFS %u / %u KB used",
           (unsigned)(LittleFS.usedBytes() / 1024), (unsigned)(LittleFS.totalBytes() / 1024));
  else
    applog("[log] LittleFS mount FAILED - logging to serial only");
}

// ---- reading back ----------------------------------------------------------
std::vector<LogFileInfo> log_files() {
  std::vector<LogFileInfo> out;
  if (!s_fsOk) return out;
  xSemaphoreTake(s_fsLock, portMAX_DELAY);
  for (auto& c : closedLogs()) out.push_back({c.name, c.size});
  size_t cur = currentSize();
  if (cur) out.push_back({"current.log", cur});
  xSemaphoreGive(s_fsLock);
  return out;
}

size_t log_pending() {
  portENTER_CRITICAL(&s_bufMux);
  size_t n = s_len;
  portEXIT_CRITICAL(&s_bufMux);
  return n;
}

// Send [skip..] of a file to the sink in chunks. Waits out a grind between
// chunks: flash reads stall the UI core too, so they shouldn't land mid-dose.
static size_t sendFile(const String& path, size_t skip, LogSink sink, void* ctx) {
  File f = LittleFS.open(path, "r");
  if (!f) return 0;
  size_t sz = f.size();
  if (skip >= sz) return sz;
  f.seek(skip);
  static char chunk[1024];
  int r;
  while (true) {
    while (s_hold) vTaskDelay(pdMS_TO_TICKS(50));
    if ((r = f.read((uint8_t*)chunk, sizeof(chunk))) <= 0) break;
    sink(chunk, r, ctx);
  }
  return sz;
}

void log_read(size_t tailBytes, LogSink sink, void* ctx) {
  if (!s_fsOk) return;
  xSemaphoreTake(s_fsLock, portMAX_DELAY);

  // snapshot the RAM buffer so its size is fixed for the tail arithmetic
  size_t pend = log_pending();
  char*  snap = pend ? (char*)heap_caps_malloc(pend, MALLOC_CAP_SPIRAM) : nullptr;
  if (snap) {
    portENTER_CRITICAL(&s_bufMux);
    if (pend > s_len) pend = s_len;
    memcpy(snap, s_buf, pend);
    portEXIT_CRITICAL(&s_bufMux);
  } else {
    pend = 0;
  }

  std::vector<String> paths;
  size_t total = pend;
  for (auto& c : closedLogs()) { paths.push_back(String(LOG_DIR) + "/" + c.name); total += c.size; }
  paths.push_back(CUR_LOG);
  total += currentSize();

  size_t skip = (tailBytes && tailBytes < total) ? total - tailBytes : 0;
  for (auto& p : paths) {
    size_t sz = sendFile(p, skip, sink, ctx);
    skip = skip > sz ? skip - sz : 0;
  }
  if (pend > skip) sink(snap + skip, pend - skip, ctx);
  free(snap);
  xSemaphoreGive(s_fsLock);
}

bool log_read_file(const String& name, LogSink sink, void* ctx) {
  if (!s_fsOk || name.indexOf('/') >= 0 || !name.endsWith(".log")) return false;
  xSemaphoreTake(s_fsLock, portMAX_DELAY);
  String path = String(LOG_DIR) + "/" + name;
  bool ok = LittleFS.exists(path);
  if (ok) sendFile(path, 0, sink, ctx);
  xSemaphoreGive(s_fsLock);
  return ok;
}

void log_clear() {
  if (!s_fsOk) return;
  xSemaphoreTake(s_fsLock, portMAX_DELAY);
  for (auto& c : closedLogs()) LittleFS.remove(String(LOG_DIR) + "/" + c.name);
  LittleFS.remove(CUR_LOG);
  s_curOpenedMs = millis();
  xSemaphoreGive(s_fsLock);
  applog("[log] cleared via web");
}
