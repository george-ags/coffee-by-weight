// main.cpp — GRIND-BW on ESP32-S3.
//
// Boot order matters for safety: the grinder's begin() drives the motor pin
// LOW before anything else can run, so a reset never leaves the burrs spinning.
//
// Concurrency: BLE scan/connect/heartbeat live on their own task (see
// scale.cpp, core 0), as do the log flusher and the web server. This loop
// (core 1) runs LVGL, refreshes the UI, and runs the grind state machine
// against the latest scale weight.

#include <Arduino.h>
#include <Preferences.h>
#include <lvgl.h>

#include "config.h"
#include "board_display.h"
#include <scale.h>
#include "grinder.h"
#include "ui.h"
#include "logger.h"
#include "net.h"

static Preferences s_scalePrefs;

// Last MAC written to NVS. Seeded in setup() from the stored value so the boot
// load doesn't immediately write the same string back.
static String s_lastSavedMac;

static Vendor vendorFromStr(const String& s) {
  if (s.equalsIgnoreCase("bookoo"))   return Vendor::BOOKOO;
  if (s.equalsIgnoreCase("acaia"))    return Vendor::ACAIA;
  if (s.equalsIgnoreCase("timemore")) return Vendor::TIMEMORE;
  return Vendor::NONE;
}
static const char* vendorToStr(Vendor v) {
  switch (v) {
    case Vendor::BOOKOO:   return "bookoo";
    case Vendor::ACAIA:    return "acaia";
    case Vendor::TIMEMORE: return "timemore";
    default:               return "";
  }
}

void setup() {
  Serial.begin(115200);
  delay(100);

  // 1. Motor safe-low + load saved target/overshoot.
  g_grinder.begin();

  // 1b. On-flash log (boot banner with reset reason), as early as possible.
  log_begin();

  // 2. Display + touch + LVGL, then build the UI.
  board_display_init();
  ui_create();
  ui_update();

  // 3. Load the last scale (MAC + vendor) so we reconnect directly; otherwise
  //    the BLE task scans for any supported scale and adopts the first found.
  s_scalePrefs.begin("grindbw_ble", false);
  String   savedMac    = s_scalePrefs.getString("mac", "");
  Vendor   savedVendor = vendorFromStr(s_scalePrefs.getString("vendor", ""));
  s_lastSavedMac = savedMac;                 // don't rewrite what we just read
  applog("[main] saved scale: %s", savedMac.length() ? savedMac.c_str() : "(none)");
  g_scale.setLogger(log_line);
  g_scale.begin(savedMac, savedVendor, BLE_DEVICE_NAME, SCAN_SECONDS);

  // 4. Wi-Fi (saved network, if any) -> NTP time + log web server.
  net_begin();
}

static void heartbeat() {
  static uint32_t last = 0;
  uint32_t now = millis();
  if (now - last < (uint32_t)LOG_HEARTBEAT_MS) return;
  last = now;
  applog("[sys] up %lus, heap %u (internal %u, min %u), psram %u, scale %s, wifi %s %d dBm",
         (unsigned long)(now / 1000), (unsigned)ESP.getFreeHeap(),
         (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL), (unsigned)ESP.getMinFreeHeap(),
         (unsigned)ESP.getFreePsram(), g_scale.connected ? "up" : "down",
         net_status(), net_rssi());
}

void loop() {
  lv_timer_handler();

  // Run the grind state machine against the freshest weight + link status.
  // Read the timestamp first: if a reading lands in between, it only looks
  // older than it is.
  uint32_t weightMs = g_scale.weightMs;
  g_grinder.update(g_scale.weight, g_scale.connected, weightMs);

  // Keep flash (log writes) and the radio (Wi-Fi reconnects/scans) quiet while
  // the motor phases run — both could delay the cut.
  GrindState gs = g_grinder.state();
  bool busy = (gs == GrindState::TARING || gs == GrindState::GRINDING ||
               gs == GrindState::SETTLING || gs == GrindState::PULSING);
  log_hold(busy);
  net_update(busy);
  heartbeat();

  // Refresh the screen.
  ui_update();

  // Persist the scale identity as soon as one is chosen — not only once it
  // connects. Saving on connect means picking a new scale that then fails to
  // link is forgotten across a reboot, leaving the firmware hunting for the
  // old scale forever.
  String curMac = g_scale.macAddress();
  if (curMac.length() && curMac != s_lastSavedMac) {
    s_scalePrefs.putString("mac", curMac);
    s_scalePrefs.putString("vendor", vendorToStr(g_scale.vendor));
    s_lastSavedMac = curMac;
    applog("[main] saved scale %s (%s)\n", curMac.c_str(), g_scale.vendorName());
  }

  delay(5);   // keep LVGL responsive without starving the BLE task
}