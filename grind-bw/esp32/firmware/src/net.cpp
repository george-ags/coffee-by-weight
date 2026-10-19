// net.cpp
#include "net.h"
#include "config.h"
#include "logger.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <vector>
#include <algorithm>

static Preferences s_prefs;
static String   s_ssid, s_pass;
static bool     s_enabled      = true;
static bool     s_started      = false;   // STA mode up
static uint32_t s_lastAttempt  = 0;
static bool     s_attempted    = false;
static volatile uint8_t s_lastReason = 0; // last disconnect reason (event task)
static volatile bool    s_gotIp      = false;
static bool     s_timeCfg      = false;
static bool     s_mdns         = false;
static bool     s_web          = false;
static bool     s_wasSynced    = false;

static std::vector<WifiNet> s_nets;
static bool     s_scanning = false;
static bool     s_busy     = false;   // grind running (from net_update)
static uint32_t s_scanGen  = 0;

static void onEvent(arduino_event_id_t ev, arduino_event_info_t info) {
  switch (ev) {
    case ARDUINO_EVENT_WIFI_STA_CONNECTED:
      applog("[wifi] associated with %s (ch %d)", s_ssid.c_str(), info.wifi_sta_connected.channel);
      break;
    case ARDUINO_EVENT_WIFI_STA_GOT_IP:
      s_gotIp = true;
      s_lastReason = 0;
      applog("[wifi] got IP %s, rssi %d dBm",
             IPAddress(info.got_ip.ip_info.ip.addr).toString().c_str(), WiFi.RSSI());
      break;
    case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
      s_gotIp = false;
      // 8 = ASSOC_LEAVE, i.e. our own disconnect(); keep the previous reason
      // so a "wrong password?" hint survives the retry cycle.
      if (info.wifi_sta_disconnected.reason != 8) s_lastReason = info.wifi_sta_disconnected.reason;
      applog("[wifi] disconnected, reason %u", (unsigned)info.wifi_sta_disconnected.reason);
      break;
    default:
      break;
  }
}

static void startSta() {
  if (s_started) return;
  WiFi.persistent(false);              // we own the credentials (NVS "grindbw_wifi")
  WiFi.setHostname(WIFI_HOSTNAME);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(false);        // reconnects are paced in net_update()
  s_started = true;
}

static void attempt() {
  if (!s_ssid.length()) return;
  applog("[wifi] connecting to %s", s_ssid.c_str());
  WiFi.disconnect();
  WiFi.begin(s_ssid.c_str(), s_pass.c_str());
  s_lastAttempt = millis();
  s_attempted   = true;
}

void net_begin() {
  s_prefs.begin("grindbw_wifi", false);
  s_ssid    = s_prefs.getString("ssid", "");
  s_pass    = s_prefs.getString("pass", "");
  s_enabled = s_prefs.getUChar("on", 1) == 1;
  WiFi.onEvent(onEvent);
  applog("[wifi] %s, saved network: %s", s_enabled ? "enabled" : "disabled",
         s_ssid.length() ? s_ssid.c_str() : "(none)");
  if (s_enabled) {
    startSta();
    attempt();
  }
}

void net_update(bool busy) {
  s_busy = busy;
  if (!s_enabled || !s_started) return;

  // First IP: start NTP, the web server and mDNS. lwIP must be up before configTzTime on core 3.x,
  // so this is done here rather than at boot.
  if (s_gotIp && !s_timeCfg) {
    configTzTime(LOG_TIMEZONE, NTP_SERVER_1, NTP_SERVER_2);
    s_timeCfg = true;
  }
  if (s_gotIp && !s_web) {
    web_begin();
    s_web = true;
  }
  if (s_gotIp && !s_mdns) {
    s_mdns = MDNS.begin(WIFI_HOSTNAME);
    if (s_mdns) MDNS.addService("http", "tcp", 80);
  }
  if (!s_wasSynced && log_time_synced()) {
    s_wasSynced = true;
    applog("[wifi] clock synced via NTP (uptime %lus)", (unsigned long)(millis() / 1000));
  }

  // async scan results
  if (s_scanning) {
    int n = WiFi.scanComplete();
    if (n >= 0 || n == WIFI_SCAN_FAILED) {
      s_nets.clear();
      for (int i = 0; i < n; i++) {
        String ssid = WiFi.SSID(i);
        if (!ssid.length()) continue;                     // hidden
        auto it = std::find_if(s_nets.begin(), s_nets.end(),
                               [&](const WifiNet& w) { return w.ssid == ssid; });
        int rssi = WiFi.RSSI(i);
        if (it != s_nets.end()) { if (rssi > it->rssi) it->rssi = rssi; continue; }
        s_nets.push_back({ssid, rssi, WiFi.encryptionType(i) == WIFI_AUTH_OPEN});
      }
      std::sort(s_nets.begin(), s_nets.end(),
                [](const WifiNet& a, const WifiNet& b) { return a.rssi > b.rssi; });
      if (s_nets.size() > 12) s_nets.resize(12);         // keeps the LVGL list small
      WiFi.scanDelete();
      s_scanning = false;
      s_scanGen++;
      applog("[wifi] scan: %d networks%s", (int)s_nets.size(), n < 0 ? " (scan failed)" : "");
    }
    return;                                              // no reconnects mid-scan
  }

  // paced reconnect, never while grinding
  if (!busy && s_ssid.length() && WiFi.status() != WL_CONNECTED &&
      (!s_attempted || millis() - s_lastAttempt >= (uint32_t)WIFI_RETRY_MS))
    attempt();
}

bool   net_enabled()   { return s_enabled; }
String net_ssid()      { return s_ssid; }
bool   net_connected() { return s_enabled && WiFi.status() == WL_CONNECTED; }
String net_ip()        { return net_connected() ? WiFi.localIP().toString() : String(""); }
int    net_rssi()      { return net_connected() ? WiFi.RSSI() : 0; }

void net_set_enabled(bool on) {
  if (on == s_enabled) return;
  s_enabled = on;
  s_prefs.putUChar("on", on ? 1 : 0);
  applog("[wifi] %s by user", on ? "enabled" : "disabled");
  if (on) {
    startSta();
    s_attempted = false;                 // connect on the next net_update()
  } else {
    if (s_mdns) { MDNS.end(); s_mdns = false; }
    WiFi.disconnect(true);
    WiFi.mode(WIFI_OFF);
    s_started = false;
    s_scanning = false;
    s_gotIp = false;
  }
}

const char* net_status() {
  if (!s_enabled)               return "off";
  if (!s_ssid.length())         return "no network set";
  if (net_connected())          return "connected";
  switch (s_lastReason) {       // esp_wifi wifi_err_reason_t
    case 15: case 202: case 204: return "wrong password?";
    case 201:                            return "network not found";
    default:                             return "connecting...";
  }
}

void net_connect(const String& ssid, const String& pass) {
  s_ssid = ssid;
  s_pass = pass;
  s_prefs.putString("ssid", ssid);
  s_prefs.putString("pass", pass);
  s_lastReason = 0;
  applog("[wifi] new network saved: %s", ssid.c_str());   // never log the password
  if (!s_enabled) { s_enabled = true; s_prefs.putUChar("on", 1); }
  startSta();
  s_scanning = false;
  attempt();
}

void net_forget() {
  applog("[wifi] forgetting %s", s_ssid.c_str());
  s_ssid = "";
  s_pass = "";
  s_prefs.remove("ssid");
  s_prefs.remove("pass");
  WiFi.disconnect();
}

void net_scan_start() {
  if (!s_enabled || s_scanning || s_busy) return;
  startSta();
  // An in-progress connect attempt makes the scan fail; stop it, net_update()
  // reconnects once the scan is in.
  if (WiFi.status() != WL_CONNECTED) WiFi.disconnect();
  if (WiFi.scanNetworks(true /*async*/) == WIFI_SCAN_FAILED) {
    applog("[wifi] scan failed to start");
    return;
  }
  s_scanning = true;
}

bool     net_scan_busy()  { return s_scanning; }
uint32_t net_scan_gen()   { return s_scanGen; }
int      net_scan_count() { return (int)s_nets.size(); }
bool     net_scan_at(int i, WifiNet& out) {
  if (i < 0 || i >= (int)s_nets.size()) return false;
  out = s_nets[i];
  return true;
}
