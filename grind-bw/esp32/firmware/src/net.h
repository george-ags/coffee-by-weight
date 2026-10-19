// net.h — Wi-Fi station: credentials in NVS, auto-connect at boot, NTP time,
// mDNS name, and the log web server (web.cpp).
//
// Reconnects are driven from net_update() rather than the SDK's auto-reconnect
// so they can be held off while grinding: a Wi-Fi connect scans every channel,
// and radio coexistence would delay the BLE weight stream mid-dose.
#pragma once

#include <Arduino.h>

struct WifiNet { String ssid; int rssi; bool open; };

void net_begin();                 // call once at boot
void net_update(bool busy);       // call every loop; busy = grind running

bool        net_enabled();
void        net_set_enabled(bool on);      // persisted
String      net_ssid();                    // configured SSID ("" if none)
bool        net_connected();
String      net_ip();
int         net_rssi();
const char* net_status();                  // short human-readable state

void net_connect(const String& ssid, const String& pass);   // save + connect
void net_forget();                                          // clear saved network

void     net_scan_start();        // async; ignored while grinding
bool     net_scan_busy();
uint32_t net_scan_gen();          // bumps when fresh results are available
int      net_scan_count();
bool     net_scan_at(int i, WifiNet& out);

void web_begin();                 // web.cpp: start the HTTP server task
