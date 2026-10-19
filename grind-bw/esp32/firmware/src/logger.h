// logger.h — timestamped log on serial + LittleFS, readable over Wi-Fi.
//
// applog() is safe from any task (UI loop, BLE task, NimBLE callbacks, Wi-Fi
// events). Each line is echoed to Serial immediately and buffered in PSRAM; a
// background task appends the buffer to flash every LOG_FLUSH_MS, except while
// log_hold() is set (the grinder's motor phases). Rotation and retention are
// described in config.h.
#pragma once

#include <Arduino.h>
#include <vector>

void log_begin();                 // mount LittleFS, start the flush task, write the boot banner
void applog(const char* fmt, ...) __attribute__((format(printf, 1, 2)));
void log_line(const char* msg);   // same, pre-formatted (used as the scale library's hook)

void log_hold(bool hold);         // true = keep lines in RAM, don't touch flash
bool log_time_synced();           // wall-clock time available (NTP)

// --- reading back (web server) ----------------------------------------------
struct LogFileInfo { String name; size_t size; };
typedef void (*LogSink)(const char* data, size_t len, void* ctx);

std::vector<LogFileInfo> log_files();     // oldest -> newest, current.log last
size_t log_pending();                     // bytes buffered in RAM, not yet on flash
// Stream every file plus the RAM buffer, oldest first. tailBytes > 0 sends only
// the last tailBytes of that stream.
void log_read(size_t tailBytes, LogSink sink, void* ctx);
bool log_read_file(const String& name, LogSink sink, void* ctx);
void log_clear();
