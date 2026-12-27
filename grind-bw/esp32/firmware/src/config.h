// config.h — all pins and tunables for GRIND-BW on ESP32-S3.
//
// Two groups of settings:
//   1. VERIFIED      — motor wiring and grind behaviour. These are correct for
//                      your described setup and safe to trust.
//   2. BOARD-SPECIFIC — the AMOLED + touch pins for the Waveshare
//                      ESP32-S3-Touch-AMOLED-1.64. The values below are a best
//                      guess; you MUST confirm them against Waveshare's wiki /
//                      schematic / Arduino demo for this exact board. They are
//                      isolated in board_display.cpp so a mismatch never
//                      affects the scale or motor logic.
#pragma once

// ===========================================================================
// 1. MOTOR  (VERIFIED — matches your wiring)
// ===========================================================================
// Grinder Pin 3 (motor control signal) -> ESP32-S3 GPIO 18.
// Active-high: the motor RUNS while this pin is driven to ~3.3 V.
#define MOTOR_PIN              18
#define MOTOR_ACTIVE_HIGH      1     // 1 = HIGH runs the motor (your case)

// ===========================================================================
// 2. GRIND BEHAVIOUR  (VERIFIED — tune to taste)
// ===========================================================================
#define TARGET_DEFAULT_G       18.0f  // startup target dose
#define TARGET_MIN_G            1.0f
#define TARGET_MAX_G           60.0f
#define TARGET_STEP_G           0.5f   // +/- button step

// Time-based dosing (alternative mode, selected in the settings screen): grind
// for a fixed number of seconds. Doesn't need a scale.
#define TIME_DEFAULT_S          8.0f
#define TIME_MIN_S              0.5f
#define TIME_MAX_S             30.0f
#define TIME_STEP_S             0.1f   // +/- button step, 0.1 s resolution

// --- Fine-approach dosing -------------------------------------------------
// Coarse phase runs the motor until APPROACH_MARGIN_G *before* the target, then
// stops and lets the weight settle. If still below target, the motor is pulsed
// in short bursts — settle, check, repeat — until the target is reached.
//
// APPROACH_MARGIN_G must be LARGER than the "coast" — the extra coffee that lands
// after the motor stops (scale latency + grinder/chute retention). Measured coast
// was ~0.8 g, so 1.0 g lands the coarse stop ~0.2 g under target.
//
// Fine pulses TAPER with the remaining deficit so the endgame doesn't overshoot:
//   burst_ms = clamp(remaining_g * PULSE_MS_PER_G, PULSE_MIN_MS, PULSE_MS)
// and the grind stops one step early when another pulse would overshoot more than
// stopping now undershoots (judged from the measured gain of the previous pulse).
// If you still land slightly over, lower PULSE_MS_PER_G or PULSE_MIN_MS; if it
// takes too many pulses or lands under, raise them.
#define APPROACH_MARGIN_G       0.9f    // coarse cut this far below target
#define PULSE_MS                 80     // longest fine pulse (far from target)
#define PULSE_MIN_MS             22     // shortest fine pulse (final nudges)
#define PULSE_MS_PER_G          180     // ms of burst per gram remaining (lower = gentler)
#define TARGET_EPSILON_G        0.05f   // target counts as reached within this
#define MAX_FINE_PULSES         40      // safety cap on number of pulses

// --- Learn (adaptive-cutoff) dosing ---------------------------------------
// Alternative to the pulse approach, selectable in the settings screen. Instead
// of creeping up with pulses, the grinder runs once and cuts the motor when the
// scale reads LEARN_STOP_OFFSET_G *below* target, lets the dose settle, then
// adapts: if the settled weight is off target by more than LEARN_DEADBAND_G, it
// shifts the cut point by LEARN_RATE x the error for next time. The offset
// converges on the "coast" (coffee that lands after the motor stops) and is
// remembered across reboots. Because the coast is roughly dose-independent, a
// single learned offset is shared across targets.
#define LEARN_STOP_OFFSET_G     0.8f    // initial cut this far below target (fresh units only;
                                        // a unit that has already learned keeps its stored offset)
#define LEARN_RATE              0.5f    // next-time correction = this x (final - target)
#define LEARN_DEADBAND_G        0.1f    // only correct when |final - target| exceeds this
#define LEARN_OFFSET_MIN_G      0.0f    // clamp the learned offset to a sane range
#define LEARN_OFFSET_MAX_G      5.0f

// "Settled" detection between stops/pulses: wait at least PULSE_SETTLE_MIN_MS,
// then treat the reading as stable once it hasn't moved more than
// SETTLE_STABLE_DELTA_G for SETTLE_STABLE_HOLD_MS (capped at SETTLE_MAX_MS).
#define PULSE_SETTLE_MIN_MS     400
#define SETTLE_STABLE_DELTA_G   0.05f
#define SETTLE_STABLE_HOLD_MS   300
#define SETTLE_MAX_MS           2000

// Safety: hard ceiling on a whole grind (coarse + all pulses). If the target is
// never reached, the motor is cut and the grind is marked timed-out.
#define MAX_GRIND_SECONDS      40.0f

// Safety (weight modes): stop if no weight reading has arrived for this long
// during a grind, even if the Bluetooth link still looks up. Scales send about
// 10 readings a second. Also catches a lost link sooner than Bluetooth itself,
// which can take ~6 s. Lower = less overshoot when the scale dies, but more
// risk of a false stop on a brief radio hiccup.
#define SCALE_STALE_MS          2000

// How long the DONE result (green flash + "HERE YOU GO") is shown before idle.
#define DONE_HOLD_MS           10000

// On START: tare the scale, then wait this long before running the motor, so
// the tare settles and the dose is counted from a true zero.
#define PRE_GRIND_TARE_MS       1000

// ===========================================================================
// 3. BLE SCALE   (passed into the standalone `scale` library via begin())
// ===========================================================================
#define BLE_DEVICE_NAME        "grind-bw"
#define SCAN_SECONDS            4      // per scan attempt while searching
// (The Acaia heartbeat interval is a protocol constant and lives inside the
//  scale library, not here.)

// ===========================================================================
// 3b. WI-FI + LOG WEB PAGE
// ===========================================================================
// Credentials are entered on the device (gear -> Wi-Fi) and kept in NVS. Once
// connected the log is served at http://<WIFI_HOSTNAME>.local/ (or the IP
// shown on the Wi-Fi screen).
#define WIFI_HOSTNAME          "grind-bw"
#define WIFI_RETRY_MS          30000   // reconnect attempt interval while disconnected
// POSIX TZ string for log timestamps (synced over NTP once Wi-Fi is up).
// Israel shown; e.g. "UTC0", "CET-1CEST,M3.5.0,M10.5.0/3", "EST5EDT,M3.2.0,M11.1.0".
#define LOG_TIMEZONE           "IST-2IDT,M3.4.4/26,M10.5.0"
#define NTP_SERVER_1           "pool.ntp.org"
#define NTP_SERVER_2           "time.google.com"

// ===========================================================================
// 3c. ON-FLASH LOG  (LittleFS on the 3.4 MB "spiffs" partition)
// ===========================================================================
// Lines are buffered in PSRAM and appended to /logs/current.log every
// LOG_FLUSH_MS — never while the motor phase of a grind is running, since a
// flash write stalls both cores for a few ms and would delay the motor cut.
// current.log rolls over at LOG_FILE_BYTES or after LOG_FILE_HOURS of uptime;
// closed files older than LOG_KEEP_HOURS are deleted (needs NTP time), and the
// oldest are always deleted once the total passes LOG_TOTAL_BYTES.
#define LOG_BUF_BYTES          (32 * 1024)
#define LOG_FLUSH_MS            2000
#define LOG_FILE_BYTES         (64 * 1024)
#define LOG_FILE_HOURS          6
#define LOG_KEEP_HOURS          48
#define LOG_TOTAL_BYTES        (1024 * 1024)
#define LOG_HEARTBEAT_MS       (10 * 60 * 1000)   // periodic uptime/heap/RSSI line

// ===========================================================================
// 4. AMOLED DISPLAY  (BOARD-SPECIFIC — *** VERIFY AGAINST WAVESHARE ***)
// ===========================================================================
// Waveshare ESP32-S3-Touch-AMOLED-1.64: 280 x 456 CO5300 QSPI panel.
// Portrait orientation assumed (tall). If your demo uses a rotation, set it in
// board_display.cpp.
#define LCD_WIDTH              280
#define LCD_HEIGHT             456

// QSPI pins for the CO5300 — PLACEHOLDERS. Copy the real values from the
// Arduino_ESP32QSPI(...) / Arduino_CO5300(...) constructor in Waveshare's demo.
#define LCD_CS                 9
#define LCD_SCK                10
#define LCD_SDIO0              11
#define LCD_SDIO1              12
#define LCD_SDIO2              13
#define LCD_SDIO3              14
#define LCD_RST                21
#define LCD_TE                 -1     // tearing-effect line, -1 if unused
#define LCD_BL                 -1     // backlight/EN; AMOLED often has none, -1

// ===========================================================================
// 5. CAPACITIVE TOUCH  (BOARD-SPECIFIC — *** VERIFY ***)
// ===========================================================================
// FocalTech FT3168 over I2C — values confirmed against a known build for this
// exact board (jaapp/smart-grind-by-weight). Talks directly over Wire, no I/O
// expander or reset line needed.
#define TOUCH_I2C_ADDR         0x38
#define TOUCH_SDA              47
#define TOUCH_SCL              48
#define TOUCH_RST              -1
#define TOUCH_INT              -1
// Set to 1 if X/Y come out mirrored/swapped once you can see the panel.
#define TOUCH_SWAP_XY          0
#define TOUCH_INVERT_X         0
#define TOUCH_INVERT_Y         0