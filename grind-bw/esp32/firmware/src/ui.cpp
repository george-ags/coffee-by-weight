// ui.cpp — GRIND-BW screen.
//
// Layout (portrait 280x456):
//   • [ - ]   live weight (big) + "g"   [ + ]   <- readout and target adjust, one row
//   • ( big round red target = START/STOP )     <- tap the circle to grind
//   • [ BT WiFi ]  [ battery % ]      [ gear ]   <- status + settings
//   • message line
//
// The gear opens a modal with the grind mode, every scale discovered in the
// last BLE scan (tapping one selects it; the scale library reconnects to the
// chosen device) and a Wi-Fi entry. The Wi-Fi screen lists nearby networks;
// tapping a secured one opens a password screen with an on-screen keyboard.
//
// Every tap is logged ([ui] lines) next to the raw touch edges from
// board_display.cpp.
#include "ui.h"
#include "config.h"
#include <scale.h>
#include "grinder.h"
#include "logger.h"
#include "net.h"
#include <lvgl.h>

// ---- palette ----
static lv_color_t COL_BG, COL_FG, COL_DIM, COL_ACCENT, COL_RED, COL_RED_DK,
                  COL_GREEN, COL_YELLOW, COL_BLUE, COL_TEETH;

// ---- main-screen widgets ----
static lv_obj_t *lbl_weight, *lbl_weight_u;
static lv_obj_t *btn_minus, *btn_plus;
static lv_obj_t *btn_start, *lbl_start;          // round target / start-stop
static lv_obj_t *lbl_conn, *lbl_wifi, *lbl_batt, *btn_gear;
static lv_obj_t *lbl_msg;

// Start/stop circle + the gear teeth around it — small gray squares that spin
// while the motor is turning (grinding / pulsing). The teeth are children of
// the button, so their radius/size scale with START_BTN_PX.
#define START_BTN_PX     198     // round start/stop button (was 132, +50%)
#define GEAR_TEETH       12
#define GEAR_RADIUS      87      // centre-to-tooth; keeps the whole tooth inside the rim
#define GEAR_TOOTH_PX    18
#define GEAR_DEG_PER_MS  0.24f   // ~one revolution every 1.5 s
static lv_obj_t *teeth[GEAR_TEETH];
static float     gear_angle   = 0;
static uint32_t  gear_last_ms = 0;

// ---- settings modal ----
static lv_obj_t *modal = nullptr;
static lv_obj_t *modal_list = nullptr;
static lv_obj_t *btn_mode_pulse = nullptr, *btn_mode_learn = nullptr, *btn_mode_time = nullptr;
static uint32_t  modal_gen = 0;
static lv_obj_t *lbl_wifi_btn = nullptr;         // Wi-Fi summary inside settings

// ---- Wi-Fi screen + password screen ----
#define WIFI_LIST_MAX    12
static lv_obj_t *wmodal = nullptr, *wlist = nullptr, *wstatus = nullptr, *wswitch = nullptr;
static uint32_t  wgen = 0;
static String    wssids[WIFI_LIST_MAX];          // SSIDs behind the list buttons
static bool      wopen[WIFI_LIST_MAX];
static lv_obj_t *pmodal = nullptr, *pta = nullptr;
static String    pssid;                          // network the password is for

static lv_color_t batt_color(int pct) {
  if (pct >= 50) return COL_GREEN;
  if (pct >= 20) return COL_YELLOW;
  return COL_RED;
}
static const char* batt_glyph(int p) {
  if (p >= 80) return LV_SYMBOL_BATTERY_FULL;
  if (p >= 55) return LV_SYMBOL_BATTERY_3;
  if (p >= 30) return LV_SYMBOL_BATTERY_2;
  if (p >= 10) return LV_SYMBOL_BATTERY_1;
  return LV_SYMBOL_BATTERY_EMPTY;
}

static const char* state_name(GrindState s) {
  switch (s) {
    case GrindState::IDLE:     return "idle";
    case GrindState::TARING:   return "taring";
    case GrindState::GRINDING: return "grinding";
    case GrindState::SETTLING: return "settling";
    case GrindState::PULSING:  return "pulsing";
    case GrindState::DONE:     return "done";
  }
  return "?";
}
static const char* mode_name() {
  if (g_grinder.mode() == GrindMode::TIME) return "time";
  return g_grinder.approach() == ApproachMode::LEARN ? "learn" : "pulse";
}
static void log_target(const char* what) {
  if (g_grinder.mode() == GrindMode::TIME) applog("[ui] %s -> %.1f s", what, g_grinder.targetTime());
  else                                     applog("[ui] %s -> %.1f g", what, g_grinder.target());
}

// ---------- callbacks ----------
static void minus_cb(lv_event_t*) { g_grinder.adjustTarget(-1); log_target("minus"); }
static void plus_cb (lv_event_t*) { g_grinder.adjustTarget(+1); log_target("plus"); }
static void start_cb(lv_event_t*) {
  GrindState s = g_grinder.state();
  if (s != GrindState::IDLE && s != GrindState::DONE) {
    applog("[ui] STOP tapped (%s)", state_name(s));
    g_grinder.stop();
  } else {
    applog("[ui] START tapped (%s mode, target %.1f)", mode_name(),
           g_grinder.mode() == GrindMode::TIME ? g_grinder.targetTime() : g_grinder.target());
    g_grinder.start();
  }
}

static void modal_open();
static void modal_close();
static void modal_populate();
static void wifi_open();

static void gear_cb  (lv_event_t*) { applog("[ui] settings opened"); modal_open(); }
static void close_cb (lv_event_t*) { applog("[ui] settings closed"); modal_close(); }
static void rescan_cb(lv_event_t*) { applog("[ui] scale rescan"); g_scale.rescan(); }
static void pick_cb  (lv_event_t* e) {
  int idx = (int)(intptr_t)lv_event_get_user_data(e);
  String name, mac; Vendor v;
  if (g_scale.discoveredAt(idx, name, mac, v)) {
    applog("[ui] scale picked: %s %s", name.c_str(), mac.c_str());
    g_scale.selectScale(mac, v);
  }
  modal_close();
}
static void wifi_cb(lv_event_t*) { modal_close(); wifi_open(); }

// highlight the active grind-mode button (Pulse / Learn are weight-mode
// strategies; Time is the timer mode)
static void refresh_mode_btns() {
  if (!btn_mode_pulse || !btn_mode_learn || !btn_mode_time) return;
  bool timeMode = (g_grinder.mode() == GrindMode::TIME);
  bool learn    = (!timeMode && g_grinder.approach() == ApproachMode::LEARN);
  bool pulse    = (!timeMode && g_grinder.approach() == ApproachMode::PULSE);
  lv_obj_set_style_bg_color(btn_mode_pulse, pulse    ? COL_BLUE : COL_ACCENT, 0);
  lv_obj_set_style_bg_color(btn_mode_learn, learn    ? COL_BLUE : COL_ACCENT, 0);
  lv_obj_set_style_bg_color(btn_mode_time,  timeMode ? COL_BLUE : COL_ACCENT, 0);
}
static void mode_pulse_cb(lv_event_t*) {
  g_grinder.setMode(GrindMode::WEIGHT); g_grinder.setApproach(ApproachMode::PULSE); refresh_mode_btns();
  applog("[ui] mode -> %s", mode_name());
}
static void mode_learn_cb(lv_event_t*) {
  g_grinder.setMode(GrindMode::WEIGHT); g_grinder.setApproach(ApproachMode::LEARN); refresh_mode_btns();
  applog("[ui] mode -> %s", mode_name());
}
static void mode_time_cb(lv_event_t*) {
  g_grinder.setMode(GrindMode::TIME); refresh_mode_btns();
  applog("[ui] mode -> %s", mode_name());
}

// ---------- helper ----------
static lv_obj_t* mk_btn(lv_obj_t* parent, const char* txt, lv_event_cb_t cb,
                        lv_coord_t w, lv_coord_t h, lv_color_t bg,
                        const lv_font_t* font, lv_obj_t** out_lbl, void* ud = nullptr) {
  lv_obj_t* b = lv_btn_create(parent);
  lv_obj_set_size(b, w, h);
  lv_obj_set_style_bg_color(b, bg, 0);
  lv_obj_set_style_radius(b, 12, 0);
  lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, ud);
  lv_obj_t* l = lv_label_create(b);
  lv_label_set_text(l, txt);
  if (font) lv_obj_set_style_text_font(l, font, 0);
  lv_obj_center(l);
  if (out_lbl) *out_lbl = l;
  return b;
}

// Position tooth i around the gear centre, offset by rot_deg.
static void place_tooth(int i, float rot_deg) {
  float a = (360.0f / GEAR_TEETH) * (float)i + rot_deg;
  float r = a * 0.01745329f;                 // degrees -> radians
  lv_coord_t x = (lv_coord_t)lroundf(GEAR_RADIUS * cosf(r));
  lv_coord_t y = (lv_coord_t)lroundf(GEAR_RADIUS * sinf(r));
  lv_obj_align(teeth[i], LV_ALIGN_CENTER, x, y);
}

void ui_create() {
  COL_BG     = lv_color_hex(0x0B0B0E);
  COL_FG     = lv_color_hex(0xF2F2F2);
  COL_DIM    = lv_color_hex(0x8A8A93);
  COL_ACCENT = lv_color_hex(0x2A2A33);
  COL_RED    = lv_color_hex(0xE03B3B);
  COL_RED_DK = lv_color_hex(0x8E2020);
  COL_GREEN  = lv_color_hex(0x1FB55F);
  COL_YELLOW = lv_color_hex(0xE0B020);
  COL_BLUE   = lv_color_hex(0x2E9BFF);
  COL_TEETH  = lv_color_hex(0x9AA0AA);

  lv_obj_t* scr = lv_scr_act();
  lv_obj_set_style_bg_color(scr, COL_BG, 0);
  lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
  lv_obj_set_flex_flow(scr, LV_FLEX_FLOW_COLUMN);
  lv_obj_set_flex_align(scr, LV_FLEX_ALIGN_SPACE_AROUND, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_all(scr, 10, 0);

  // --- top row: [-]   live weight   [+] ---
  // -/+ sit next to the readout so both thumb targets are in the upper half.
  lv_obj_t* trow = lv_obj_create(scr);
  lv_obj_remove_style_all(trow);
  lv_obj_set_size(trow, LV_PCT(100), LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(trow, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(trow, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);

  btn_minus = mk_btn(trow, LV_SYMBOL_MINUS, minus_cb, 60, 88, COL_ACCENT, &lv_font_montserrat_28, nullptr);
  lv_obj_set_style_radius(btn_minus, LV_RADIUS_CIRCLE, 0);

  lv_obj_t* wbox = lv_obj_create(trow);
  lv_obj_remove_style_all(wbox);
  lv_obj_set_height(wbox, LV_SIZE_CONTENT);
  lv_obj_set_flex_grow(wbox, 1);                 // takes whatever -/+ leave (~140 px)
  lv_obj_set_flex_flow(wbox, LV_FLEX_FLOW_COLUMN);
  lv_obj_set_flex_align(wbox, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lbl_weight = lv_label_create(wbox);
  lv_label_set_long_mode(lbl_weight, LV_LABEL_LONG_CLIP);   // never wrap onto 2 lines
  lv_obj_set_style_text_color(lbl_weight, COL_FG, 0);
  lv_obj_set_style_text_font(lbl_weight, &lv_font_montserrat_48, 0);
  lv_label_set_text(lbl_weight, "0.0");
  lbl_weight_u = lv_label_create(wbox);
  lv_obj_set_style_text_color(lbl_weight_u, COL_DIM, 0);
  lv_obj_set_style_text_font(lbl_weight_u, &lv_font_montserrat_20, 0);
  lv_label_set_text(lbl_weight_u, "g");

  btn_plus = mk_btn(trow, LV_SYMBOL_PLUS, plus_cb, 60, 88, COL_ACCENT, &lv_font_montserrat_28, nullptr);
  lv_obj_set_style_radius(btn_plus, LV_RADIUS_CIRCLE, 0);

  // --- big start/stop circle, centred on its own row ---
  // The gray gear teeth are children of the button, so they sit on top of the
  // red fill, just inside the rim, and spin while the motor is running.
  btn_start = mk_btn(scr, "0", start_cb, START_BTN_PX, START_BTN_PX, COL_RED,
                     &lv_font_montserrat_48, &lbl_start);
  lv_obj_set_style_radius(btn_start, LV_RADIUS_CIRCLE, 0);
  for (int i = 0; i < GEAR_TEETH; i++) {
    lv_obj_t* t = lv_obj_create(btn_start);
    lv_obj_remove_style_all(t);
    lv_obj_set_size(t, GEAR_TOOTH_PX, GEAR_TOOTH_PX);
    lv_obj_set_style_bg_color(t, COL_TEETH, 0);
    lv_obj_set_style_bg_opa(t, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(t, 3, 0);
    lv_obj_clear_flag(t, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_clear_flag(t, LV_OBJ_FLAG_SCROLLABLE);
    teeth[i] = t;
  }
  for (int i = 0; i < GEAR_TEETH; i++) place_tooth(i, 0);   // static start position

  // --- bottom bar: conn | battery | gear ---
  lv_obj_t* bar = lv_obj_create(scr);
  lv_obj_remove_style_all(bar);
  lv_obj_set_size(bar, LV_PCT(100), LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(bar, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(bar, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);

  lv_obj_t* icons = lv_obj_create(bar);
  lv_obj_remove_style_all(icons);
  lv_obj_set_size(icons, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(icons, LV_FLEX_FLOW_ROW);
  lv_obj_set_style_pad_column(icons, 8, 0);
  lbl_conn = lv_label_create(icons);
  lv_obj_set_style_text_font(lbl_conn, &lv_font_montserrat_20, 0);
  lv_label_set_text(lbl_conn, LV_SYMBOL_BLUETOOTH);
  lbl_wifi = lv_label_create(icons);
  lv_obj_set_style_text_font(lbl_wifi, &lv_font_montserrat_20, 0);
  lv_label_set_text(lbl_wifi, LV_SYMBOL_WIFI);

  lbl_batt = lv_label_create(bar);
  lv_obj_set_style_text_font(lbl_batt, &lv_font_montserrat_20, 0);
  lv_label_set_text(lbl_batt, LV_SYMBOL_BATTERY_EMPTY " --");

  btn_gear = mk_btn(bar, LV_SYMBOL_SETTINGS, gear_cb, 72, 60, COL_ACCENT, &lv_font_montserrat_28, nullptr);

  // --- message ---
  lbl_msg = lv_label_create(scr);
  lv_obj_set_style_text_color(lbl_msg, COL_DIM, 0);
  lv_obj_set_style_text_font(lbl_msg, &lv_font_montserrat_20, 0);
  lv_label_set_text(lbl_msg, "");
}

// ---------- overlays ----------
// Full-screen dimmed layer that swallows taps meant for the screen below.
static lv_obj_t* overlay_create(lv_opa_t opa) {
  lv_obj_t* o = lv_obj_create(lv_layer_top());
  lv_obj_set_size(o, LV_PCT(100), LV_PCT(100));
  lv_obj_set_style_bg_color(o, lv_color_hex(0x000000), 0);
  lv_obj_set_style_bg_opa(o, opa, 0);
  lv_obj_set_style_border_width(o, 0, 0);
  lv_obj_set_style_radius(o, 0, 0);
  lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
  lv_obj_add_flag(o, LV_OBJ_FLAG_CLICKABLE);
  return o;
}

static lv_obj_t* panel_create(lv_obj_t* parent, lv_coord_t w, lv_coord_t h, const char* title) {
  lv_obj_t* panel = lv_obj_create(parent);
  lv_obj_set_size(panel, w, h);
  lv_obj_center(panel);
  lv_obj_set_style_bg_color(panel, COL_BG, 0);
  lv_obj_set_style_border_color(panel, COL_ACCENT, 0);
  lv_obj_set_style_border_width(panel, 1, 0);
  lv_obj_set_flex_flow(panel, LV_FLEX_FLOW_COLUMN);
  lv_obj_set_flex_align(panel, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_all(panel, 10, 0);
  lv_obj_set_style_pad_row(panel, 8, 0);
  if (title) {
    lv_obj_t* t = lv_label_create(panel);
    lv_obj_set_style_text_color(t, COL_FG, 0);
    lv_obj_set_style_text_font(t, &lv_font_montserrat_20, 0);
    lv_label_set_text(t, title);
  }
  return panel;
}

static lv_obj_t* row_create(lv_obj_t* parent) {
  lv_obj_t* row = lv_obj_create(parent);
  lv_obj_remove_style_all(row);
  lv_obj_set_size(row, LV_PCT(100), LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  return row;
}

static lv_obj_t* scroll_list_create(lv_obj_t* parent, lv_coord_t h) {
  lv_obj_t* l = lv_obj_create(parent);
  lv_obj_set_size(l, LV_PCT(100), h);
  lv_obj_set_flex_flow(l, LV_FLEX_FLOW_COLUMN);
  lv_obj_set_style_pad_row(l, 6, 0);
  lv_obj_set_style_bg_opa(l, LV_OPA_TRANSP, 0);
  lv_obj_set_style_border_width(l, 0, 0);
  return l;
}

static lv_obj_t* dim_label(lv_obj_t* parent, const char* txt) {
  lv_obj_t* l = lv_label_create(parent);
  lv_obj_set_style_text_color(l, COL_DIM, 0);
  lv_obj_set_style_text_font(l, &lv_font_montserrat_14, 0);
  lv_label_set_text(l, txt);
  return l;
}

// One-line Wi-Fi summary for the settings button.
static void wifi_summary(char* out, size_t n) {
  if (net_connected())
    snprintf(out, n, LV_SYMBOL_WIFI "  %s  %s", net_ssid().c_str(), net_ip().c_str());
  else if (net_enabled() && net_ssid().length())
    snprintf(out, n, LV_SYMBOL_WIFI "  %s: %s", net_ssid().c_str(), net_status());
  else
    snprintf(out, n, LV_SYMBOL_WIFI "  Wi-Fi: %s", net_status());
}

// ---------- settings modal ----------
static void modal_populate() {
  if (!modal_list) return;
  lv_obj_clean(modal_list);
  int n = g_scale.discoveredCount();
  if (n == 0) {
    lv_obj_t* l = lv_label_create(modal_list);
    lv_obj_set_style_text_color(l, COL_DIM, 0);
    lv_label_set_text(l, "no scales found —\npower one on, then Rescan");
    return;
  }
  String cur = g_scale.macAddress();
  for (int i = 0; i < n; i++) {
    String name, mac; Vendor v;
    if (!g_scale.discoveredAt(i, name, mac, v)) continue;
    const char* vn = (v == Vendor::ACAIA) ? "Acaia"
                   : (v == Vendor::BOOKOO) ? "BooKoo"
                   : (v == Vendor::TIMEMORE) ? "Timemore" : "?";
    char txt[72];
    snprintf(txt, sizeof(txt), "%s  (%s)", name.c_str(), vn);
    lv_obj_t* b = lv_btn_create(modal_list);
    lv_obj_set_size(b, LV_PCT(100), 46);
    lv_obj_set_style_bg_color(b, mac.equalsIgnoreCase(cur) ? COL_GREEN : COL_ACCENT, 0);
    lv_obj_add_event_cb(b, pick_cb, LV_EVENT_CLICKED, (void*)(intptr_t)i);
    lv_obj_t* l = lv_label_create(b);
    lv_obj_set_style_text_font(l, &lv_font_montserrat_14, 0);
    lv_label_set_text(l, txt);
    lv_obj_center(l);
  }
}

static void modal_open() {
  if (modal) return;
  modal = overlay_create(LV_OPA_70);
  lv_obj_t* panel = panel_create(modal, 250, 410, "Settings");

  // grind-mode selector
  dim_label(panel, "Grind mode");
  lv_obj_t* mrow = row_create(panel);
  // Pulse + Learn are the two weight-mode strategies; Time is the timer mode.
  btn_mode_pulse = mk_btn(mrow, "Pulse", mode_pulse_cb, 70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  btn_mode_learn = mk_btn(mrow, "Learn", mode_learn_cb, 70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  btn_mode_time  = mk_btn(mrow, "Time",  mode_time_cb,  70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  refresh_mode_btns();

  // scale picker (shorter than before to make room for the Wi-Fi row)
  dim_label(panel, "Scale");
  modal_list = scroll_list_create(panel, 116);

  // Wi-Fi entry — the label is refreshed live in ui_update()
  char ws[64];
  wifi_summary(ws, sizeof(ws));
  lv_obj_t* wb = mk_btn(panel, ws, wifi_cb, LV_PCT(100), 46, COL_ACCENT, &lv_font_montserrat_14, &lbl_wifi_btn);
  lv_label_set_long_mode(lbl_wifi_btn, LV_LABEL_LONG_DOT);
  lv_obj_set_width(lbl_wifi_btn, LV_PCT(100));
  (void)wb;

  lv_obj_t* row = row_create(panel);
  mk_btn(row, LV_SYMBOL_REFRESH " Rescan", rescan_cb, 108, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  mk_btn(row, LV_SYMBOL_CLOSE  " Close",  close_cb,  108, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);

  modal_gen = g_scale.scanGeneration();
  modal_populate();
}

static void modal_close() {
  if (!modal) return;
  lv_obj_del(modal);
  modal = nullptr;
  modal_list = nullptr;
  lbl_wifi_btn = nullptr;
}

// ---------- Wi-Fi screen ----------
static void wifi_close();
static void pwd_open(const String& ssid);

static void wifi_populate() {
  if (!wlist) return;
  lv_obj_clean(wlist);
  int n = net_scan_count();
  if (!net_enabled())            { dim_label(wlist, "Wi-Fi is off"); return; }
  if (n == 0 && net_scan_busy()) { dim_label(wlist, "scanning..."); return; }
  if (n == 0)                    { dim_label(wlist, "no networks found -\ntap Scan"); return; }
  String cur = net_ssid();
  for (int i = 0; i < n && i < WIFI_LIST_MAX; i++) {
    WifiNet w;
    if (!net_scan_at(i, w)) continue;
    wssids[i] = w.ssid;
    wopen[i]  = w.open;
    char txt[64];
    snprintf(txt, sizeof(txt), "%s  %d%s", w.ssid.c_str(), w.rssi, w.open ? "  open" : "");
    lv_obj_t* b = lv_btn_create(wlist);
    lv_obj_set_size(b, LV_PCT(100), 46);
    lv_obj_set_style_bg_color(b, w.ssid == cur ? COL_GREEN : COL_ACCENT, 0);
    lv_obj_add_event_cb(b, [](lv_event_t* e) {
      int i = (int)(intptr_t)lv_event_get_user_data(e);
      applog("[ui] wifi network tapped: %s", wssids[i].c_str());
      if (wopen[i]) net_connect(wssids[i], "");
      else          pwd_open(wssids[i]);
    }, LV_EVENT_CLICKED, (void*)(intptr_t)i);
    lv_obj_t* l = lv_label_create(b);
    lv_obj_set_style_text_font(l, &lv_font_montserrat_14, 0);
    lv_label_set_long_mode(l, LV_LABEL_LONG_DOT);
    lv_obj_set_width(l, LV_PCT(100));
    lv_label_set_text(l, txt);
    lv_obj_center(l);
  }
}

static void wifi_refresh_status() {
  if (!wstatus) return;
  char s[160];
  if (!net_enabled())
    snprintf(s, sizeof(s), "Wi-Fi is off");
  else if (net_connected())
    snprintf(s, sizeof(s), "Connected to %s\n%s  (%d dBm)\nlogs: http://%s.local",
             net_ssid().c_str(), net_ip().c_str(), net_rssi(), WIFI_HOSTNAME);
  else if (net_ssid().length())
    snprintf(s, sizeof(s), "%s\n%s", net_ssid().c_str(), net_status());
  else
    snprintf(s, sizeof(s), "Pick a network below");
  lv_label_set_text(wstatus, s);
  if (net_enabled()) lv_obj_add_state(wswitch, LV_STATE_CHECKED);
  else               lv_obj_clear_state(wswitch, LV_STATE_CHECKED);
}

static void wifi_open() {
  if (wmodal) return;
  applog("[ui] wifi screen opened");
  wmodal = overlay_create(LV_OPA_70);
  lv_obj_t* panel = panel_create(wmodal, 250, 410, nullptr);

  lv_obj_t* hrow = row_create(panel);
  lv_obj_t* title = lv_label_create(hrow);
  lv_obj_set_style_text_color(title, COL_FG, 0);
  lv_obj_set_style_text_font(title, &lv_font_montserrat_20, 0);
  lv_label_set_text(title, "Wi-Fi");
  wswitch = lv_switch_create(hrow);
  lv_obj_add_event_cb(wswitch, [](lv_event_t* e) {
    bool on = lv_obj_has_state(lv_event_get_target(e), LV_STATE_CHECKED);
    applog("[ui] wifi switch -> %s", on ? "on" : "off");
    net_set_enabled(on);
    if (on) net_scan_start();
    wifi_populate();
  }, LV_EVENT_VALUE_CHANGED, nullptr);

  wstatus = dim_label(panel, "");
  lv_obj_set_width(wstatus, LV_PCT(100));
  lv_label_set_long_mode(wstatus, LV_LABEL_LONG_WRAP);

  wlist = scroll_list_create(panel, 196);

  lv_obj_t* row = row_create(panel);
  mk_btn(row, LV_SYMBOL_REFRESH " Scan", [](lv_event_t*) {
    applog("[ui] wifi scan");
    net_scan_start();
    wifi_populate();
  }, 70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  mk_btn(row, "Forget", [](lv_event_t*) {
    applog("[ui] wifi forget");
    net_forget();
    wifi_populate();
  }, 70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);
  mk_btn(row, LV_SYMBOL_LEFT " Back", [](lv_event_t*) {
    wifi_close();
    modal_open();
  }, 70, 52, COL_ACCENT, &lv_font_montserrat_14, nullptr);

  wifi_refresh_status();
  wgen = net_scan_gen();
  net_scan_start();
  wifi_populate();
}

static void wifi_close() {
  if (!wmodal) return;
  applog("[ui] wifi screen closed");
  lv_obj_del_async(wmodal);        // may be called from one of its own buttons
  wmodal = wlist = wstatus = wswitch = nullptr;
}

// ---------- password screen ----------
// Full-screen so the keyboard gets the whole 280 px width. The password is
// shown in clear text: on a 1.6" panel catching typos matters more.
static void pwd_close() {
  if (!pmodal) return;
  lv_obj_del_async(pmodal);
  pmodal = pta = nullptr;
}

static void pwd_done(lv_event_t* e) {
  if (!pmodal) return;             // OK fires READY on both keyboard and textarea
  lv_event_code_t code = lv_event_get_code(e);
  bool ok = (code == LV_EVENT_READY) || (code == LV_EVENT_CLICKED &&
            (intptr_t)lv_event_get_user_data(e) == 1);
  if (ok) {
    String pass = lv_textarea_get_text(pta);
    applog("[ui] wifi password entered for %s (%u chars)", pssid.c_str(), (unsigned)pass.length());
    net_connect(pssid, pass);
  } else {
    applog("[ui] wifi password cancelled");
  }
  pwd_close();
}

static void pwd_open(const String& ssid) {
  if (pmodal) return;
  pssid  = ssid;
  pmodal = overlay_create(LV_OPA_COVER);
  lv_obj_set_style_bg_color(pmodal, COL_BG, 0);

  lv_obj_t* t = lv_label_create(pmodal);
  lv_obj_set_width(t, 260);
  lv_label_set_long_mode(t, LV_LABEL_LONG_DOT);
  lv_obj_set_style_text_align(t, LV_TEXT_ALIGN_CENTER, 0);
  lv_obj_set_style_text_color(t, COL_DIM, 0);
  lv_obj_set_style_text_font(t, &lv_font_montserrat_14, 0);
  lv_label_set_text_fmt(t, "Password for %s", ssid.c_str());
  lv_obj_align(t, LV_ALIGN_TOP_MID, 0, 14);

  pta = lv_textarea_create(pmodal);
  lv_textarea_set_one_line(pta, true);
  lv_textarea_set_placeholder_text(pta, "password");
  lv_obj_set_width(pta, 260);
  lv_obj_set_style_text_font(pta, &lv_font_montserrat_20, 0);
  lv_obj_align(pta, LV_ALIGN_TOP_MID, 0, 40);
  lv_obj_add_state(pta, LV_STATE_FOCUSED);       // show the cursor
  lv_obj_add_event_cb(pta, pwd_done, LV_EVENT_READY, nullptr);

  lv_obj_t* row = lv_obj_create(pmodal);
  lv_obj_remove_style_all(row);
  lv_obj_set_size(row, 260, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(row, LV_FLEX_ALIGN_SPACE_BETWEEN, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_align(row, LV_ALIGN_TOP_MID, 0, 104);
  mk_btn(row, LV_SYMBOL_CLOSE " Cancel", pwd_done, 120, 48, COL_ACCENT, &lv_font_montserrat_14, nullptr, (void*)0);
  mk_btn(row, LV_SYMBOL_OK " Connect",  pwd_done, 120, 48, COL_BLUE,   &lv_font_montserrat_14, nullptr, (void*)1);

  lv_obj_t* kb = lv_keyboard_create(pmodal);
  lv_obj_set_size(kb, LCD_WIDTH, 260);
  lv_obj_align(kb, LV_ALIGN_BOTTOM_MID, 0, 0);
  lv_keyboard_set_textarea(kb, pta);
  lv_obj_add_event_cb(kb, pwd_done, LV_EVENT_READY, nullptr);
  lv_obj_add_event_cb(kb, pwd_done, LV_EVENT_CANCEL, nullptr);
}

// ---------- per-loop refresh ----------
void ui_update() {
  GrindState st   = g_grinder.state();
  GrindMode  mode = g_grinder.mode();
  bool       conn = g_scale.connected;
  bool       ready = conn && g_scale.weightMs != 0;   // linked and sending weights

  // top readout + unit + middle target depend on the mode
  if (mode == GrindMode::TIME) {
    // top is a countdown from the target time to zero once grinding starts
    float rem = (st == GrindState::GRINDING) ? (g_grinder.targetTime() - g_grinder.elapsed())
              : (st == GrindState::DONE     ? 0.0f
                                            : g_grinder.targetTime());
    if (rem < 0) rem = 0;
    char w[12]; snprintf(w, sizeof(w), "%.1f", rem);
    lv_label_set_text(lbl_weight, w);
    lv_label_set_text(lbl_weight_u, "seconds");
    char t[12]; snprintf(t, sizeof(t), "%.1f", g_grinder.targetTime());  // middle = target time
    lv_label_set_text(lbl_start, t);
  } else {
    // During the DONE hold (the green flash) freeze the readout on the final
    // dose instead of tracking the live scale, so lifting the cup/portafilter
    // doesn't move the number. Resumes live weight once DONE -> IDLE.
    float shown = (st == GrindState::DONE) ? g_grinder.finalWeight() : g_scale.weight;
    char w[16]; snprintf(w, sizeof(w), "%.1f", shown);
    lv_label_set_text(lbl_weight, w);
    lv_label_set_text(lbl_weight_u, "gram");
    char t[12]; snprintf(t, sizeof(t), "%.1f", g_grinder.target());      // middle = target dose
    lv_label_set_text(lbl_start, t);
  }

  // round start/stop button — active during tare, coarse, settle and pulse
  bool grinding = (st == GrindState::GRINDING || st == GrindState::TARING ||
                   st == GrindState::SETTLING || st == GrindState::PULSING);
  if (grinding) {
    lv_obj_set_style_bg_color(btn_start, COL_RED_DK, 0);
    lv_obj_clear_state(btn_start, LV_STATE_DISABLED);
    lv_obj_add_state(btn_minus, LV_STATE_DISABLED);
    lv_obj_add_state(btn_plus,  LV_STATE_DISABLED);
  } else {
    lv_obj_set_style_bg_color(btn_start, COL_RED, 0);
    lv_obj_clear_state(btn_minus, LV_STATE_DISABLED);
    lv_obj_clear_state(btn_plus,  LV_STATE_DISABLED);
    if (mode == GrindMode::TIME || ready) lv_obj_clear_state(btn_start, LV_STATE_DISABLED);
    else                                 lv_obj_add_state(btn_start, LV_STATE_DISABLED);
  }

  // spin the gear teeth while the motor is actually turning
  uint32_t now = millis();
  if (gear_last_ms == 0) gear_last_ms = now;
  uint32_t dt = now - gear_last_ms;
  gear_last_ms = now;
  if (st == GrindState::GRINDING || st == GrindState::PULSING) {
    gear_angle += dt * GEAR_DEG_PER_MS;
    while (gear_angle >= 360.0f) gear_angle -= 360.0f;
    for (int i = 0; i < GEAR_TEETH; i++) place_tooth(i, gear_angle);
  }

  // "done" celebration: flash the readout + teeth green for the DONE hold,
  // then everything restores to normal once the grind returns to idle.
  bool flashGreen = (st == GrindState::DONE) && !g_grinder.timedOut() &&
                    (((now / 350) % 2) == 0);
  lv_obj_set_style_text_color(lbl_weight, flashGreen ? COL_GREEN : COL_FG, 0);
  lv_color_t tcol = flashGreen ? COL_GREEN : COL_TEETH;
  for (int i = 0; i < GEAR_TEETH; i++) lv_obj_set_style_bg_color(teeth[i], tcol, 0);

  // connectivity icons
  lv_obj_set_style_text_color(lbl_conn, conn ? COL_BLUE : COL_DIM, 0);
  lv_obj_set_style_text_color(lbl_wifi,
      net_connected() ? COL_BLUE
    : (net_enabled() && net_ssid().length()) ? COL_YELLOW : COL_DIM, 0);

  // battery (color-coded)
  if (conn) {
    int b = g_scale.battery;
    char bs[16]; snprintf(bs, sizeof(bs), "%s %d%%", batt_glyph(b), b);
    lv_label_set_text(lbl_batt, bs);
    lv_obj_set_style_text_color(lbl_batt, batt_color(b), 0);
  } else {
    lv_label_set_text(lbl_batt, LV_SYMBOL_BATTERY_EMPTY " --");
    lv_obj_set_style_text_color(lbl_batt, COL_DIM, 0);
  }

  // message line (default dim; a successful finish turns it green)
  lv_obj_set_style_text_color(lbl_msg, COL_DIM, 0);
  if (st == GrindState::DONE && !g_grinder.timedOut()) {
    lv_obj_set_style_text_color(lbl_msg, COL_GREEN, 0);
    lv_label_set_text(lbl_msg, "HERE YOU GO");
  } else if (mode == GrindMode::TIME) {
    if (st == GrindState::GRINDING)  lv_label_set_text(lbl_msg, "grinding...");
    else if (st == GrindState::DONE) lv_label_set_text(lbl_msg, "stopped (max time)");
    else                             lv_label_set_text(lbl_msg, "ready - tap to grind");
  } else if (st == GrindState::TARING) {
    lv_label_set_text(lbl_msg, "taring...");
  } else if (st == GrindState::GRINDING) {
    char m[40]; snprintf(m, sizeof(m), "grinding  %.1fs", g_grinder.elapsed());
    lv_label_set_text(lbl_msg, m);
  } else if (st == GrindState::SETTLING || st == GrindState::PULSING) {
    lv_label_set_text(lbl_msg, g_grinder.approach() == ApproachMode::LEARN
                                 ? "settling..." : "approaching target...");
  } else if (st == GrindState::DONE) {   // timed out (failure)
    char m[48]; snprintf(m, sizeof(m), "timed out at %.1f g", g_grinder.finalWeight());
    lv_label_set_text(lbl_msg, m);
  } else if (g_grinder.scaleFault()) {   // stays until the next start
    lv_obj_set_style_text_color(lbl_msg, COL_RED, 0);
    lv_label_set_text(lbl_msg, "stopped: scale lost");
  } else {
    lv_label_set_text(lbl_msg, ready ? "ready - tap to grind"
                             : conn  ? "waiting for weight..." : "scanning for scale...");
  }

  // live-refresh the picker if a new scan completed while it's open
  if (modal && g_scale.scanGeneration() != modal_gen) {
    modal_gen = g_scale.scanGeneration();
    modal_populate();
  }
  if (lbl_wifi_btn) {
    char ws[64];
    wifi_summary(ws, sizeof(ws));
    lv_label_set_text(lbl_wifi_btn, ws);
  }
  if (wmodal) {
    wifi_refresh_status();
    if (net_scan_gen() != wgen) {
      wgen = net_scan_gen();
      wifi_populate();
    }
  }
}