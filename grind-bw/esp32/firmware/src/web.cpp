// web.cpp — log viewer on port 80, served from its own task so a slow
// download never blocks the UI/grind loop.
//
//   /                  status + log file list
//   /log               whole log as text (?kb=N: last N KB, ?dl=1: download)
//   /file?name=X       one log file
//   POST /clear        delete all log files
//
// No authentication — meant for a home LAN only.
#include "net.h"
#include "logger.h"
#include "config.h"
#include <WebServer.h>
#include <WiFi.h>
#include <time.h>

static WebServer s_srv(80);

static void sinkToClient(const char* data, size_t len, void*) { s_srv.sendContent(data, len); }

static void beginChunked(const char* type) {
  s_srv.setContentLength(CONTENT_LENGTH_UNKNOWN);
  s_srv.send(200, type, "");
}

static void handleRoot() {
  String h;
  h.reserve(4096);
  h += F("<!doctype html><html><head><meta charset=utf-8>"
         "<meta name=viewport content='width=device-width,initial-scale=1'>"
         "<title>GRIND-BW</title><style>"
         "body{font:15px system-ui,sans-serif;margin:16px;background:#0b0b0e;color:#eee}"
         "a{color:#2e9bff}td{padding:2px 12px 2px 0}h1{font-size:20px}"
         "button{font:inherit;padding:6px 14px;margin-top:12px}"
         "</style></head><body><h1>GRIND-BW</h1><table>");
  char row[160];
  uint32_t up = millis() / 1000;
  snprintf(row, sizeof(row), "<tr><td>uptime</td><td>%lud %02lu:%02lu:%02lu</td></tr>",
           (unsigned long)(up / 86400), (unsigned long)(up / 3600 % 24),
           (unsigned long)(up / 60 % 60), (unsigned long)(up % 60));
  h += row;
  if (log_time_synced()) {
    time_t now = time(nullptr);
    struct tm tm;
    localtime_r(&now, &tm);
    strftime(row, sizeof(row), "<tr><td>time</td><td>%Y-%m-%d %H:%M:%S</td></tr>", &tm);
    h += row;
  }
  snprintf(row, sizeof(row), "<tr><td>heap</td><td>%u free (internal %u, min %u)</td></tr>",
           (unsigned)ESP.getFreeHeap(), (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
           (unsigned)ESP.getMinFreeHeap());
  h += row;
  snprintf(row, sizeof(row), "<tr><td>wifi</td><td>%s, %d dBm</td></tr>",
           net_ssid().c_str(), net_rssi());
  h += row;
  h += F("</table><p><a href='/log?kb=64'>Last 64 KB</a> &middot; <a href='/log'>Full log</a>"
         " &middot; <a href='/log?dl=1'>Download</a></p><table>");
  for (auto& f : log_files()) {
    snprintf(row, sizeof(row), "<tr><td><a href='/file?name=%s'>%s</a></td><td>%u KB</td></tr>",
             f.name.c_str(), f.name.c_str(), (unsigned)((f.size + 1023) / 1024));
    h += row;
  }
  snprintf(row, sizeof(row), "<tr><td>(in RAM, not yet on flash)</td><td>%u B</td></tr>",
           (unsigned)log_pending());
  h += row;
  h += F("</table><form method=post action=/clear onsubmit=\"return confirm('Delete all logs?')\">"
         "<button>Clear logs</button></form></body></html>");
  s_srv.send(200, "text/html; charset=utf-8", h);
}

static void handleLog() {
  size_t kb = s_srv.hasArg("kb") ? (size_t)s_srv.arg("kb").toInt() : 0;
  if (s_srv.hasArg("dl"))
    s_srv.sendHeader("Content-Disposition", "attachment; filename=grind-bw.log");
  beginChunked("text/plain; charset=utf-8");
  log_read(kb * 1024, sinkToClient, nullptr);
  s_srv.sendContent("");
}

static void handleFile() {
  String name = s_srv.arg("name");
  bool exists = false;
  for (auto& f : log_files()) if (f.name == name) { exists = true; break; }
  if (!exists) { s_srv.send(404, "text/plain", "no such log file"); return; }
  beginChunked("text/plain; charset=utf-8");
  log_read_file(name, sinkToClient, nullptr);
  s_srv.sendContent("");
}

static void handleClear() {
  log_clear();
  s_srv.sendHeader("Location", "/");
  s_srv.send(303);
}

static void webTask(void*) {
  for (;;) {
    s_srv.handleClient();
    vTaskDelay(pdMS_TO_TICKS(5));
  }
}

void web_begin() {
  s_srv.on("/", HTTP_GET, handleRoot);
  s_srv.on("/log", HTTP_GET, handleLog);
  s_srv.on("/file", HTTP_GET, handleFile);
  s_srv.on("/clear", HTTP_POST, handleClear);
  s_srv.begin();
  // core 0 next to the BLE task; the UI/grind loop keeps core 1 to itself
  xTaskCreatePinnedToCore(webTask, "web", 8192, nullptr, 1, nullptr, 0);
}
