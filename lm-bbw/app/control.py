import math
import logging
import pickle
import queue
import time
import copy
import threading
import os
from collections import deque
from timeit import default_timer as timer
from typing import Optional, Callable

from gpiozero import Button, DigitalOutputDevice

from common.scales import Scale, find_all_scales, find_all_devices, DEFAULT_VENDOR

# How long a finished manual shot (and its final time) stays on screen.
MANUAL_RESULT_SECONDS = 20.0

default_target = 36.0
default_overshoot = 1.0
memory_save_file = "memory.save"

# --- Tare verification (issued on every shot start, for any scale) ---
# After the hardware tare is sent we confirm the scale actually reaches zero.
# TARE_VERIFY_TIMEOUT is how long we wait (roughly the pre-infusion window, so
# confirmation happens before espresso reaches the cup). A sudden downward step
# of at least TARE_STEP_MIN grams is taken as the tare landing; if by the
# timeout the scale is still reading more than TARE_CONFIRM_EPSILON grams the
# tare is treated as failed (tare_failed flag -> display). All tunable via env.
try:
    TARE_VERIFY_TIMEOUT = float(os.environ.get('TARE_VERIFY_TIMEOUT', '2.0'))
except (TypeError, ValueError):
    TARE_VERIFY_TIMEOUT = 2.0
try:
    TARE_CONFIRM_EPSILON = float(os.environ.get('TARE_CONFIRM_EPSILON', '0.8'))
except (TypeError, ValueError):
    TARE_CONFIRM_EPSILON = 0.8
try:
    TARE_STEP_MIN = float(os.environ.get('TARE_STEP_MIN', '3.0'))
except (TypeError, ValueError):
    TARE_STEP_MIN = 3.0

# User-selected scale MAC (relative to WorkingDirectory, i.e. /opt/lm-bbw).
# When present, only this scale is connected; others are ignored.
pinned_scale_file = "scale.pinned"

# --- Overshoot learning (adaptive "cut early" margin) ---
OVERSHOOT_LEARNING_RATE = 0.5    # fraction of each shot's error absorbed (EMA gain)
MAX_OVERSHOOT_ERROR     = 5.0    # ignore shots that miss by more than this (anomaly)
MIN_OVERSHOOT           = 0.0    # never cut after the target
MAX_OVERSHOOT           = 5.0    # physical ceiling on drip-out margin

# Weight delta (g) that counts as user activity for the auto-sleep timer
ACTIVITY_WEIGHT_THRESHOLD = float(os.environ.get('ACTIVITY_WEIGHT_THRESHOLD', '0.3'))

# How long after relay-off we keep recording flow samples. Tied to the
# display's drip-out window (same env var) plus a margin, so the graph captures
# the flow decaying to zero before it freezes.
try:
    DRIP_OUT_CAPTURE_SECONDS = float(os.environ.get('DRIP_OUT_WINDOW', '3.5')) + 0.5
except (TypeError, ValueError):
    DRIP_OUT_CAPTURE_SECONDS = 4.0

# --- GPIO callback instrumentation / BLE command offloading ---
# gpiozero dispatches EVERY pin's edge callbacks from a single shared background
# thread. One callback that blocks therefore kills every button at once, while
# polled reads (the paddle watchdog, the scale-connect switch) keep working --
# which is exactly the failure seen on 2026-09-21: the memory and tare buttons
# were dead while the connect switch was still honoured. Two defences:
#
#   1. Every callback announces itself on the way in and on the way out
#      (_button_event), so a press that does nothing leaves a trace and a
#      callback that hangs is obvious from the missing "done" line.
#   2. Nothing that can block runs on that thread. BLE writes go to a dedicated
#      worker (_submit_ble), so a wedged write can never take the buttons down
#      with it.
try:
    BUTTON_SLOW_WARN_SECONDS = float(os.environ.get('BUTTON_SLOW_WARN_SECONDS', '0.5'))
except (TypeError, ValueError):
    BUTTON_SLOW_WARN_SECONDS = 0.5
try:
    BLE_CMD_SLOW_WARN_SECONDS = float(os.environ.get('BLE_CMD_SLOW_WARN_SECONDS', '2.0'))
except (TypeError, ValueError):
    BLE_CMD_SLOW_WARN_SECONDS = 2.0
# How long a momentary button may read "pressed" before we call the line stuck.
# No human holds the memory or target button this long, so a level that stays
# low past this is the wiring, not a finger. See _button_health_loop.
try:
    STUCK_BUTTON_WARN_SECONDS = float(os.environ.get('STUCK_BUTTON_WARN_SECONDS', '10.0'))
except (TypeError, ValueError):
    STUCK_BUTTON_WARN_SECONDS = 10.0
# Bound on queued BLE commands. Small on purpose: if the worker is stuck there
# is no point piling up tares, and the drop warning names the problem.
try:
    BLE_CMD_QUEUE_DEPTH = int(os.environ.get('BLE_CMD_QUEUE_DEPTH', '4'))
except (TypeError, ValueError):
    BLE_CMD_QUEUE_DEPTH = 4


class TargetMemory:
    def __init__(self, name: str, color="#ff1303"):
        self.name: str = name
        self.target: float = default_target
        self.overshoot: float = default_overshoot
        self.color: str = color
        self.shot_count: int = 0

    def target_minus_overshoot(self) -> float:
        return self.target - self.overshoot

    def update_overshoot(self, weight: float):
        error = weight - self.target

        # 1. Reject anomalous shots — guard the ERROR, not the accumulated value.
        #    A huge miss means a bumped scale / wrong basket / missed cutoff, not
        #    a real change in drip-out, so we refuse to learn from it.
        if abs(error) > MAX_OVERSHOOT_ERROR:
            logging.error(
                "Shot ended %.2fg off target (%.2f vs %.2f) - outside sanity range, not learning"
                % (error, weight, self.target))
            return

        # 2. Adaptive rate: trust the first shot fully, then settle to a smoothing
        #    gain so a single odd shot can't yank the value around.
        #    getattr() guards memories pickled before shot_count existed.
        self.shot_count = getattr(self, 'shot_count', 0) + 1
        alpha = max(OVERSHOOT_LEARNING_RATE, 1.0 / self.shot_count)

        # 3. Move a fraction of the way toward correcting the error (EMA).
        new_overshoot = self.overshoot + alpha * error

        # 4. Clamp the RESULT to a physically sensible range.
        new_overshoot = min(MAX_OVERSHOOT, max(MIN_OVERSHOOT, new_overshoot))

        logging.info("Overshoot %s: %.2f -> %.2f (err %.2fg, a=%.2f, shot #%d)"
                     % (self.name, self.overshoot, new_overshoot, error, alpha, self.shot_count))
        self.overshoot = new_overshoot


class ControlManager:
    TARE_GPIO = 4
    MEM_GPIO = 21
    SCALE_CONNECT_GPIO = 5
    TGT_INC_GPIO = 12
    TGT_DEC_GPIO = 16
    PADDLE_GPIO = 20
    RELAY_GPIO = 26

    def __init__(self, max_flow_points=500):
        self.flow_rate_data = deque([])
        self.flow_rate_max_points = max_flow_points
        self.relay_off_time = timer()
        self.shot_timer_start: Optional[float] = None
        self.image_needs_save = False
        self.running = True

        # Serializes all relay state transitions (start vs stop) across the
        # paddle callback thread, the watchdog thread, and the main loop.
        self._relay_lock = threading.Lock()

        # Tare callback, wired up later via add_tare_handler().
        self._tare_callback: Optional[Callable] = None

        # Queue of BLE commands to run off the GPIO callback thread. Must exist
        # before any Button is constructed, since a callback can fire the
        # instant the pin is claimed. See _submit_ble / _ble_cmd_loop.
        self._ble_queue: "queue.Queue" = queue.Queue(maxsize=BLE_CMD_QUEUE_DEPTH)

        # Reads the scale's current raw weight; wired via add_weight_reader().
        self._weight_reader: Optional[Callable] = None
        self._ready_reader: Optional[Callable] = None
        # Software tare baseline: the platter load captured at the instant a
        # shot starts. Subtracted from every shot-critical weight reading so the
        # tracked shot weight starts at 0 regardless of whether/when the
        # hardware tare lands. See net_weight() / in_shot_window().
        self.shot_tare_offset: float = 0.0
        # True only when the current shot started with the scale ready, so
        # shot_tare_offset is a real baseline. A shot started without the scale
        # has no zero reference: if the scale connects mid-shot its raw reading
        # includes the cup, and must never be compared to the target.
        self.shot_has_baseline: bool = False

        # Hardware-tare verification state (see update_tare_verification).
        self.tare_failed: bool = False          # read by the display
        self._tare_verify_active: bool = False
        self._tare_verify_deadline: float = 0.0
        self._tare_prev_raw: float = 0.0

        # --- AUTO-SLEEP CONFIG ---
        self.idle_timeout = int(os.environ.get('IDLE_TIMEOUT', 300))
        self.sleep_pause = int(os.environ.get('SLEEP_PAUSE', 360))

        # Seconds of inactivity after which the screen reverts to the Ready/logo
        # view (softer than full sleep: stays connected and the screen stays on).
        # Should be <= idle_timeout to be visible before the system sleeps.
        self.ready_screen_timeout = int(os.environ.get('READY_SCREEN_TIMEOUT', 180))

        self.last_activity = timer()
        self.is_sleeping = False
        self.sleep_end_time = 0.0
        self.last_weight_check = 0.0

        # Latched Ready/logo state. Set True once READY_SCREEN_TIMEOUT of idle
        # passes; stays True (sticky) through weight wiggle and button presses,
        # and is only cleared when a new shot starts. This keeps the logo on
        # screen until the next pour rather than flipping back to the old graph.
        self.ready_screen_active = False

        # --- WATCHDOG LATCH ---
        # If True, we ignore the paddle until it is toggled OFF and back ON.
        self.paddle_release_required = False

        # ASYNC SCANNER VARIABLES
        self.discovered_mac: Optional[str] = None
        self.discovered_vendor: Optional[str] = None
        self.scale_is_connected_flag = False

        # --- SCALE SELECTION (pinning) ---
        # When pinned_mac is set, ONLY that scale is connected; other scales
        # nearby are ignored. None = automatic (connect to first found).
        # pinned_vendor records which driver (e.g. 'acaia' / 'bookoo') to use.
        self.pinned_mac: Optional[str] = None
        self.pinned_vendor: Optional[str] = None
        # (Adapter scan serialization now lives in lib.ble.adapter_scan_lock,
        # which every scan_for() call holds — see scales.py and the drivers.)
        self._ble_scan_lock = threading.Lock()
        # Results + state for the web "scan & select" page.
        self._scan_state_lock = threading.Lock()
        self.scan_results = []          # list of (name, address, vendor)
        self.scan_in_progress = False
        self.scan_completed_at = 0.0
        self._load_pinned_mac()

        self.load_memory()

        self.relay = DigitalOutputDevice(ControlManager.RELAY_GPIO)

        # TARGET BUTTONS
        # The held callbacks repeat for as long as the button is down, so they
        # trace at DEBUG; everything else traces at INFO (see _button_event).
        self.tgt_inc_button = Button(ControlManager.TGT_INC_GPIO, hold_time=0.5, hold_repeat=True, pull_up=True, bounce_time=0.02)
        self.tgt_inc_button.when_released = self._button_event(
            "target+ released", lambda: (self._activity_detected(), self._change_target(0.1)))
        self.tgt_inc_button.when_held = self._button_event(
            "target+ held", lambda: (self._activity_detected(), self._change_target_held(1)), level=logging.DEBUG)

        self.tgt_dec_button = Button(ControlManager.TGT_DEC_GPIO, hold_time=0.5, hold_repeat=True, pull_up=True, bounce_time=0.02)
        self.tgt_dec_button.when_released = self._button_event(
            "target- released", lambda: (self._activity_detected(), self._change_target(-0.1)))
        self.tgt_dec_button.when_held = self._button_event(
            "target- held", lambda: (self._activity_detected(), self._change_target_held(-1)), level=logging.DEBUG)

        # PADDLE SWITCH
        self.paddle_switch = Button(ControlManager.PADDLE_GPIO, pull_up=True, bounce_time=0.05)
        self.paddle_switch.when_pressed = self._button_event(
            "paddle closed", lambda: (self._activity_detected(), self._start_shot()))

        # --- TARE BUTTON (5s long-press restarts the service) ---
        self.tare_button = Button(ControlManager.TARE_GPIO, pull_up=True, hold_time=5.0)
        self.tare_button.when_held = self._button_event("tare held 5s", self._restart_service)

        self.memory_button = Button(ControlManager.MEM_GPIO, pull_up=True, bounce_time=0.05)
        self.memory_button.when_pressed = self._button_event(
            "memory", lambda: (self._activity_detected(), self._rotate_memory()))

        self.scale_connect_button = Button(ControlManager.SCALE_CONNECT_GPIO, pull_up=True)
        self.scale_connect_button.when_pressed = self._button_event(
            "scale-connect switch ON", self._activity_detected)

        self.tgt_button_was_held = False

        # --- BUTTON LINE HEALTH ---
        # Every momentary button, by name, so the health poller can read raw
        # levels. gpiozero only delivers an edge: if a line latches low (sticky
        # contact, moisture bridging the switch, a damaged input) the press
        # event fires once and then the button is dead forever, with nothing in
        # the log to say so -- the memory-bank failure seen on 2026-10-06.
        # Polling the level is the one check that tells a dead line apart from
        # a dead callback.
        self._health_buttons = {
            "memory":  self.memory_button,
            "tare":    self.tare_button,
            "target+": self.tgt_inc_button,
            "target-": self.tgt_dec_button,
            "paddle":  self.paddle_switch,
        }
        self._stuck_buttons = set()
        logging.info("Button lines at startup: %s" % self.button_levels())

        # START THREADS
        self.wd_thread = threading.Thread(target=self._watchdog_loop)
        self.wd_thread.daemon = True
        self.wd_thread.start()

        self.scan_thread = threading.Thread(target=self._bg_scan_loop)
        self.scan_thread.daemon = True
        self.scan_thread.start()

        self.ble_cmd_thread = threading.Thread(target=self._ble_cmd_loop)
        self.ble_cmd_thread.daemon = True
        self.ble_cmd_thread.start()

        self.health_thread = threading.Thread(target=self._button_health_loop)
        self.health_thread.daemon = True
        self.health_thread.start()

    # --- GPIO CALLBACK PLUMBING ---
    def _button_event(self, name: str, action: Callable, level=logging.INFO) -> Callable:
        """
        Wrap a GPIO edge callback so that it traces itself and can never wedge
        gpiozero's shared callback thread.

        Logs "button X" on entry and "button X done" on exit. A press that does
        nothing then still leaves a trace, and a callback that never returns is
        identifiable by the entry line with no matching exit -- the one clue
        that was missing when every button went dead on 2026-09-21. Handlers
        slower than BUTTON_SLOW_WARN_SECONDS are flagged, because on that shared
        thread one slow handler delays every other button. Exceptions are
        swallowed (after logging) so a bad handler can't kill the dispatcher.
        """
        def handler():
            logging.log(level, "button %s" % name)
            start = timer()
            try:
                action()
            except Exception as ex:
                logging.exception("button %s: handler raised: %s" % (name, ex))
            elapsed = timer() - start
            if elapsed >= BUTTON_SLOW_WARN_SECONDS:
                logging.warning("button %s done in %.2fs - SLOW, this blocks every other button"
                                % (name, elapsed))
            else:
                logging.log(level, "button %s done (%.3fs)" % (name, elapsed))
        return handler

    def button_levels(self) -> str:
        """
        Raw level of every momentary button, e.g. "memory=PRESSED tare=open ...".

        "PRESSED" means the GPIO reads low (pull_up=True). Nobody is touching
        the buttons most of the time, so anything other than "open" here is a
        line that is shorted, wet, or on a damaged input.
        """
        parts = []
        for name, button in self._health_buttons.items():
            try:
                parts.append("%s=%s" % (name, "PRESSED" if button.is_pressed else "open"))
            except Exception as ex:
                parts.append("%s=?(%s)" % (name, ex))
        return " ".join(parts)

    def _button_health_loop(self):
        """
        Watch for a button line that latches in the pressed state.

        gpiozero fires when_pressed on the falling edge only. A line that goes
        low and stays low therefore produces exactly one event and then nothing,
        for as long as it stays low -- the button looks dead while the rest of
        the system (and every other pin) keeps working. That is indistinguish-
        able from a dead callback in the log unless somebody reads the level,
        which is what this does: one WARNING when a line latches, one INFO when
        it lets go, and the elapsed time in between.
        """
        logging.info("Button Health Monitor Started")
        pressed_since = {}

        while self.running:
            now = timer()
            for name, button in self._health_buttons.items():
                try:
                    is_pressed = button.is_pressed
                except Exception as ex:
                    logging.warning("Button health: cannot read %s: %s" % (name, ex))
                    continue

                if is_pressed:
                    pressed_since.setdefault(name, now)
                    held = now - pressed_since[name]
                    if held >= STUCK_BUTTON_WARN_SECONDS and name not in self._stuck_buttons:
                        self._stuck_buttons.add(name)
                        logging.warning(
                            "Button line '%s' has read PRESSED for %.0fs - the line is stuck "
                            "low. No further press events can fire on this pin until it "
                            "releases. Check the switch/wiring (all lines: %s)"
                            % (name, held, self.button_levels()))
                else:
                    if name in self._stuck_buttons:
                        logging.info("Button line '%s' released after %.0fs stuck low - "
                                     "presses work again"
                                     % (name, now - pressed_since.get(name, now)))
                        self._stuck_buttons.discard(name)
                    pressed_since.pop(name, None)

            time.sleep(0.2)

    def stuck_buttons(self) -> str:
        """Comma-separated names of latched-low button lines, or "" if none."""
        return ",".join(sorted(self._stuck_buttons))

    def _submit_ble(self, name: str, command: Callable):
        """
        Hand a BLE command to the worker thread.

        Callers are GPIO callbacks and the main loop; a BLE write can block for
        an unbounded time inside BlueZ, so neither may run one inline. If the
        worker is already stuck the queue fills and we drop the command with a
        warning rather than growing a backlog nobody wants executed later.
        """
        try:
            self._ble_queue.put_nowait((name, command))
        except queue.Full:
            logging.warning("BLE command queue full - dropping '%s' (an earlier command is stuck)"
                            % name)

    def _ble_cmd_loop(self):
        logging.info("BLE Command Worker Started")
        while self.running:
            try:
                name, command = self._ble_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            start = timer()
            try:
                command()
            except Exception as ex:
                logging.error("BLE command '%s' failed: %s" % (name, str(ex)))
            elapsed = timer() - start
            if elapsed >= BLE_CMD_SLOW_WARN_SECONDS:
                logging.warning("BLE command '%s' took %.2fs" % (name, elapsed))
            else:
                logging.debug("BLE command '%s' done (%.3fs)" % (name, elapsed))

    def _restart_service(self):
        logging.warning("Tare button held for 5 seconds! Force restarting service...")
        # Service runs as root, so we can restart it directly. The '&' backgrounds
        # the command so it doesn't block python while systemd kills us.
        os.system("systemctl restart lm-bbw &")

    # --- AUTO-SLEEP LOGIC ---
    def _activity_detected(self):
        self.last_activity = timer()
        if self.is_sleeping:
            logging.info("Activity Detected -> Waking Up from Sleep Mode")
            self.is_sleeping = False

    def check_auto_sleep(self, scale: Scale):
        now = timer()

        # Check for weight change (Activity)
        if scale.connected:
            if abs(scale.weight - self.last_weight_check) > ACTIVITY_WEIGHT_THRESHOLD:
                self._activity_detected()
            self.last_weight_check = scale.weight

            # Logic: Enter Sleep
            if not self.is_sleeping:
                if (now - self.last_activity) > self.idle_timeout:
                    logging.info(f"No activity for {self.idle_timeout}s -> Sleep Mode Active (Scanner Paused)")
                    self.is_sleeping = True
                    self.sleep_end_time = now + self.sleep_pause

                    # Disconnect scale if connected
                    logging.info("Disconnecting scale for sleep...")
                    scale.disconnect()

        # Logic: Auto-Wake after pause
        elif self.is_sleeping:
            if now > self.sleep_end_time:
                logging.info("Sleep Pause Timeout Reached -> Auto-Waking System")
                self._activity_detected()  # Resets flags and timers
    # ------------------------

    def should_show_ready_screen(self) -> bool:
        """
        Returns the latched Ready/logo state.

        Becomes True once there has been no activity for READY_SCREEN_TIMEOUT
        seconds (and not mid-shot). Once latched it STAYS True through weight
        changes and button presses — it is only cleared when a new shot starts
        (see _start_shot). This makes the logo sticky until the next pour rather
        than reverting to the previous flow graph on any activity.
        """
        if self.relay_on():
            # Mid-shot: never show the ready screen. (The latch is cleared at
            # shot start anyway; this is just belt-and-suspenders.)
            return False

        if not self.ready_screen_active:
            if (timer() - self.last_activity) > self.ready_screen_timeout:
                self.ready_screen_active = True
                logging.info("Idle for %ds -> reverting to Ready/logo screen" % self.ready_screen_timeout)

        return self.ready_screen_active

    def _watchdog_loop(self):
        logging.info("Paddle Watchdog Started")

        OPEN_CONFIRM_READS = 4      # consecutive open reads needed to stop
        OPEN_READ_INTERVAL = 0.04   # ~160 ms total confirmation window

        while self.running:

            # 1. HANDLE MANUAL STOP (Paddle moved to OFF)
            #    Require the paddle to read open across several samples so a brief
            #    electrical transient (e.g. pump spin-up coupling) can't kill a shot.
            if self.relay_on() and not self.paddle_switch.is_pressed:
                confirmed_open = True
                for _ in range(OPEN_CONFIRM_READS - 1):
                    time.sleep(OPEN_READ_INTERVAL)
                    if self.paddle_switch.is_pressed:
                        confirmed_open = False   # glitch — paddle came back
                        break
                # re-check relay too, in case the target-weight stop already ran
                if confirmed_open and self.relay_on() and not self.paddle_switch.is_pressed:
                    logging.info("Watchdog detected paddle OPEN - Stopping shot")
                    self.disable_relay()

            # 2. HANDLE LATCH RESET (Paddle is OFF)
            #    If paddle is OFF, we are allowed to start a new shot next time.
            if not self.paddle_switch.is_pressed:
                self.paddle_release_required = False

            # 3. HANDLE START (Paddle CLOSED)
            if not self.relay_on() and self.paddle_switch.is_pressed:

                # Safety latch: paddle is ON but we haven't seen it go OFF yet.
                # Ignore it to prevent an auto-restart loop after an auto-stop.
                if self.paddle_release_required:
                    time.sleep(0.05)
                    continue

                time.sleep(0.05)  # Debounce
                if self.paddle_switch.is_pressed:
                    if not self.relay_on():
                        logging.info("Watchdog detected paddle CLOSED - Force Starting shot")
                        self._activity_detected()
                        self._start_shot()

            time.sleep(0.05)

    def _bg_scan_loop(self):
        logging.info("Bluetooth Background Scanner Started")
        while self.running:

            # --- PAUSE SCANNING IF SLEEPING ---
            if self.is_sleeping:
                time.sleep(1)
                continue
            # ----------------------------------

            if self.should_scale_connect() and not self.scale_is_connected_flag and self.discovered_mac is None:

                # If a scale is pinned, target ONLY it — never scan for or
                # auto-pick a different device.
                if self.pinned_mac:
                    self.discovered_mac = self.pinned_mac
                    self.discovered_vendor = self.pinned_vendor
                    time.sleep(1)
                    continue

                try:
                    devices = find_all_scales(timeout=1)
                    if devices:
                        name, addr, vendor = devices[0]
                        self.discovered_mac = addr
                        self.discovered_vendor = vendor
                        logging.info("Scanner found Scale: %s [%s] (%s) (Handing over to Main Thread)" % (name, addr, vendor))
                        time.sleep(1)
                    else:
                        time.sleep(6)
                except Exception as e:
                    # --- SAFETY NET: AUTO-RESTART IF D-BUS IS DEAD ---
                    err_str = str(e)
                    if "AccessDenied" in err_str or "registered" in err_str or "Hello" in err_str:
                        logging.fatal(f"CRITICAL: D-Bus Connection Limit Reached. Restarting Service... Error: {err_str}")
                        # Failsafe: never leave the pump energised across a hard exit.
                        try:
                            self.relay.off()
                        except Exception:
                            pass
                        os._exit(1)  # Kill Process. Systemd will restart it.
                    # -------------------------------------------------

                    logging.error("Scanner Error: %s" % e)
                    time.sleep(10)
            else:
                time.sleep(1)

    def save_memory(self):
        self._save_worker(self.memories)

    def _save_worker(self, data_to_save):
        try:
            with open(memory_save_file, 'wb') as savefile:
                pickle.dump(data_to_save, savefile)
                logging.info("Saved shot data to memory")
        except Exception as e:
            logging.error("Error persisting memory: %s" % e)

    def load_memory(self):
        # Read colors from env, falling back to the current defaults.
        color_a = os.environ.get('MEMORY_A_COLOR', '#ff0000')  # Red
        color_b = os.environ.get('MEMORY_B_COLOR', '#00ff00')  # Green
        color_c = os.environ.get('MEMORY_C_COLOR', '#0000ff')  # Blue

        def fresh_memories():
            return deque([TargetMemory("A", color_a),
                          TargetMemory("B", color_b),
                          TargetMemory("C", color_c)])

        if not os.path.exists(memory_save_file):
            logging.info("No saved memory found - initializing defaults")
            self.memories = fresh_memories()
            return

        try:
            with open(memory_save_file, 'rb') as savefile:
                self.memories = pickle.load(savefile)
        except Exception as e:
            # The file exists but couldn't be read/unpickled. Don't silently
            # discard it — preserve it for inspection, then start fresh.
            logging.error("Failed to load memory (%s). Backing up and resetting to defaults." % e)
            try:
                backup = memory_save_file + ".corrupt"
                os.replace(memory_save_file, backup)
                logging.error("Moved unreadable memory file to %s" % backup)
            except Exception as be:
                logging.error("Could not back up bad memory file: %s" % be)
            self.memories = fresh_memories()
            return

        # Backfill new fields on objects pickled by older versions, and apply
        # color overrides from env (lets colors change without wiping memory).
        for mem in self.memories:
            if not hasattr(mem, 'shot_count'):
                mem.shot_count = 0
            if mem.name == "A":
                mem.color = color_a
            elif mem.name == "B":
                mem.color = color_b
            elif mem.name == "C":
                mem.color = color_c

    def add_tare_handler(self, callback: Callable):
        # Store the callback and wire the physical button to it (with activity).
        self._tare_callback = callback
        self.tare_button.when_pressed = self._button_event(
            "tare", lambda: (self._activity_detected(), self._do_tare()))

    def _do_tare(self):
        # The tare is a BLE write, so it runs on the worker rather than on the
        # caller's thread: _do_tare() is reached both from the tare button and
        # from _start_shot() (paddle callback), and both of those sit on
        # gpiozero's shared dispatch thread. See _submit_ble.
        if self._tare_callback is not None:
            self._submit_ble("tare", self._tare_callback)

    def add_weight_reader(self, callback: Callable):
        """Wire a zero-arg callable that returns the scale's current raw weight."""
        self._weight_reader = callback

    def add_ready_reader(self, callback: Callable):
        """Wire a zero-arg callable: is the scale delivering real weights?"""
        self._ready_reader = callback

    def _scale_is_ready(self) -> bool:
        """
        Read live rather than cached by the main loop. A BLE link alone is not
        enough: no weight arrives until the driver has subscribed.
        """
        return self._ready_reader is not None and bool(self._ready_reader())

    def _read_scale_weight(self) -> float:
        """Current raw scale weight (last notification), or 0.0 if unavailable."""
        if self._weight_reader is not None:
            try:
                return float(self._weight_reader())
            except Exception:
                return 0.0
        return 0.0

    def net_weight(self, raw_weight: float) -> float:
        """Raw scale weight minus this shot's software tare baseline."""
        return raw_weight - self.shot_tare_offset

    def in_shot_window(self) -> bool:
        """
        True while a shot is pouring or still inside the drip-out capture
        window. Used to decide when the software tare offset applies to the
        displayed weight (outside this window the raw reading is shown, so an
        idle scale and its own display stay in agreement).
        """
        return self.relay_on() or (self.relay_off_time + DRIP_OUT_CAPTURE_SECONDS > timer())

    def update_tare_verification(self):
        """
        Called once per main-loop iteration during a shot. Reconciles the
        software tare baseline with the hardware tare issued at shot start.

        Rule: the instant the scale physically reads ~0, the hardware tare has
        done its job -- TRUST IT and re-anchor the software baseline to the live
        reading (offset = raw), discarding the start-of-shot snapshot. This holds
        whichever way the reading reached zero:
          - a positive platter load (cup + residue) steps DOWN to zero, or
          - a negative reading (e.g. the previous cup was lifted off between
            shots) rises UP to zero.

        Re-anchoring to the live reading is what makes the shot accurate. The old
        signed `offset -= drop` reconciliation only fired on a downward step, so a
        negative (or stale) start baseline was left baked into the offset and
        net_weight() over-read by that amount for the whole shot -- stopping the
        pour early. That shortfall was invisible in the logs because the overshoot
        error is measured from the same inflated net.

        If the confirm window closes and the scale is still off zero, flag
        tare_failed for the display but KEEP verifying for the rest of the shot,
        so a late-landing tare (common right after the BLE link wakes) is still
        absorbed instead of dropping net_weight() by the whole platter load and
        over-pouring.
        """
        # Scope verification to the shot (and its drip-out tail); outside that
        # the display shows the raw reading anyway, so there is nothing to do.
        if not self._tare_verify_active or not self.in_shot_window():
            return

        raw = self._read_scale_weight()

        if abs(raw) <= TARE_CONFIRM_EPSILON:
            self.shot_tare_offset = raw
            self._tare_verify_active = False
            self.tare_failed = False
            logging.info("Hardware tare confirmed: scale at %.2f g; baseline re-anchored "
                         "(net %.2f g)" % (raw, self.net_weight(raw)))
            return

        if not self.tare_failed and timer() >= self._tare_verify_deadline:
            self.tare_failed = True
            logging.warning(
                "TARE not confirmed after %.1fs (scale reading %.2f g). Pouring on the "
                "software baseline %.2f g; still watching for a late tare -- check the "
                "scale is in weight mode and connected."
                % (TARE_VERIFY_TIMEOUT, raw, self.shot_tare_offset))

    def should_scale_connect(self) -> bool:
        return self.scale_connect_button.value

    # ---------------- Scale selection / pinning ----------------

    def _load_pinned_mac(self):
        """
        Load a previously selected scale, if any. File format is "vendor,mac";
        a bare "mac" (legacy) is treated as the default vendor.
        """
        try:
            if os.path.exists(pinned_scale_file):
                with open(pinned_scale_file, 'r') as f:
                    raw = f.read().strip()
                if ',' in raw:
                    vendor, mac = raw.split(',', 1)
                    vendor = vendor.strip()
                    mac = mac.strip()
                else:
                    vendor, mac = DEFAULT_VENDOR, raw
                if len(mac) > 10:
                    self.pinned_mac = mac
                    self.pinned_vendor = vendor
                    self.discovered_mac = mac
                    self.discovered_vendor = vendor
                    logging.info("Loaded pinned scale: %s [%s]" % (mac, vendor))
        except Exception as e:
            logging.error("Failed to load pinned scale: %s" % e)

    def _persist_pinned_mac(self, mac, vendor=None):
        """Write the selection ("vendor,mac") to disk, or remove to clear."""
        try:
            if mac:
                with open(pinned_scale_file, 'w') as f:
                    f.write("%s,%s" % (vendor or DEFAULT_VENDOR, mac))
            elif os.path.exists(pinned_scale_file):
                os.remove(pinned_scale_file)
        except Exception as e:
            logging.error("Failed to persist pinned scale: %s" % e)

    def select_scale(self, mac: str, vendor: str = None):
        """
        Pin a specific scale. From now on only this MAC is connected; other
        scales are ignored. Persists across restarts.
        """
        mac = (mac or "").strip()
        if len(mac) <= 10:
            logging.warning("select_scale ignored invalid MAC: %r" % mac)
            return
        vendor = (vendor or DEFAULT_VENDOR).strip()
        self.pinned_mac = mac
        self.pinned_vendor = vendor
        self.discovered_mac = mac          # target it on the next connect cycle
        self.discovered_vendor = vendor
        self._persist_pinned_mac(mac, vendor)
        self._activity_detected()
        logging.info("Scale pinned: %s [%s]" % (mac, vendor))

    def clear_pinned_scale(self):
        """Forget the pinned scale and return to automatic discovery."""
        self.pinned_mac = None
        self.pinned_vendor = None
        self._persist_pinned_mac(None)
        self._activity_detected()
        logging.info("Scale selection cleared -> automatic discovery")

    def scan_for_scales(self, timeout=4):
        """
        Perform a one-shot BLE scan and cache results for the setup page.
        Returns ALL discovered devices as (name, address, vendor), where vendor
        is None for unrecognized devices (so a scale can still be selected even
        if its advertised name isn't matched). Every scan is serialized on the
        adapter by the shared scan lock inside find_all_devices(). Blocking for
        roughly 'timeout' seconds.
        """
        with self._scan_state_lock:
            self.scan_in_progress = True
        results = []
        try:
            results = find_all_devices(timeout=timeout)
        except Exception as e:
            logging.error("Manual scan failed: %s" % e)
        with self._scan_state_lock:
            self.scan_results = results
            self.scan_in_progress = False
            self.scan_completed_at = timer()
        recognized = sum(1 for _n, _a, v in results if v)
        logging.info("Manual scan found %d device(s), %d recognized scale(s)" % (len(results), recognized))
        return results

    def get_scan_results(self):
        """Cached results of the last manual scan: [(name, mac, vendor_or_None), ...]."""
        with self._scan_state_lock:
            return list(self.scan_results)

    # -----------------------------------------------------------

    def relay_on(self) -> bool:
        return self.relay.value

    def add_flow_rate_data(self, data_point: float):
        # Keep accepting samples through the whole drip-out window (plus a small
        # margin) so the graph can show the flow decaying to zero before it
        # freezes. This must not be shorter than the display's DRIP_OUT_WINDOW,
        # otherwise the tail of the decay is dropped and the frozen graph ends
        # mid-flow.
        if self.relay_on() or self.relay_off_time + DRIP_OUT_CAPTURE_SECONDS > timer():
            self.flow_rate_data.append(data_point)
            if len(self.flow_rate_data) > self.flow_rate_max_points:
                self.flow_rate_data.popleft()

    def disable_relay(self):
        # Take the lock only around the state transition. The memory save and the
        # thread start happen afterwards so we never hold the lock across I/O.
        do_save = False
        memories_snapshot = None

        with self._relay_lock:
            if not self.relay_on():
                return
            logging.info("disable relay")
            self.relay_off_time = timer()

            # If the paddle is still ON when we stop (i.e. target-weight auto-stop),
            # require it to be released before another shot can start.
            if self.paddle_switch.is_pressed:
                self.paddle_release_required = True

            self.relay.off()

            do_save = self.scale_is_connected_flag
            if do_save:
                memories_snapshot = copy.deepcopy(self.memories)

        if do_save:
            save_thread = threading.Thread(target=self._save_worker, args=(memories_snapshot,))
            save_thread.start()
        else:
            logging.info("Scale disconnected - Skipping memory save")

    def current_memory(self):
        return self.memories[0]

    def shot_time_elapsed(self):
        if self.shot_timer_start is None:
            return 0.0
        elif self.relay_on():
            return timer() - self.shot_timer_start
        else:
            # Clamped: _start_shot() sets the start an instant before the relay.
            return max(0.0, self.relay_off_time - self.shot_timer_start)

    def manual_shot_on_screen(self) -> bool:
        """
        True while a shot without a weight cutoff is pouring, and for
        MANUAL_RESULT_SECONDS afterwards so its final time can be read.
        """
        if self.shot_timer_start is None or self.shot_has_baseline:
            return False
        return bool(self.relay_on()) or (timer() - self.relay_off_time) < MANUAL_RESULT_SECONDS

    def _change_target(self, amount):
        if not self.tgt_button_was_held:
            self.memories[0].target += amount
        else:
            self.tgt_button_was_held = False

    def _change_target_held(self, amount):
        self.tgt_button_was_held = True
        if amount > 0:
            self.memories[0].target = math.floor(self.memories[0].target) + math.floor(amount)
        if amount < 0:
            self.memories[0].target = math.ceil(self.memories[0].target) + math.ceil(amount)

    def _rotate_memory(self):
        prev = self.memories[0].name
        self.memories.rotate(-1)
        new = self.memories[0]
        logging.info("Switched memory bank %s -> %s (target %.1fg, overshoot %.2fg)"
                      % (prev, new.name, new.target, new.overshoot))

    def reset_to_first_memory(self):
        """
        Rotate the banks so the first profile ("A") is active. Called when a
        scale connects, so every session starts from the first profile
        regardless of which bank was active before the last disconnect.
        """
        if not self.memories:
            return
        first_name = "A"
        if self.memories[0].name == first_name:
            return
        for _ in range(len(self.memories)):
            if self.memories[0].name == first_name:
                break
            self.memories.rotate(-1)
        logging.info("Scale connected -> resetting to first memory bank %s (target %.1fg)"
                     % (self.memories[0].name, self.memories[0].target))

    def _start_shot(self):
        # Take the lock only around the relay transition. The auto-tare (a BLE
        # write that can block) happens AFTER releasing the lock, so a slow or
        # hung tare can never delay an emergency stop on disable_relay().
        with self._relay_lock:
            if self.relay_on() or self.paddle_release_required:
                return

            logging.info("Start shot")
            self.flow_rate_data = deque([])

            # Leaving the Ready/logo screen for a live shot.
            self.ready_screen_active = False

            # Decide the shot's mode before the relay turns on, so the main loop
            # never sees a running shot with the previous shot's baseline. These
            # are plain attribute reads and cost the pour nothing.
            has_baseline = self._scale_is_ready()
            self.shot_tare_offset = self._read_scale_weight() if has_baseline else 0.0
            self.shot_has_baseline = has_baseline
            self._tare_verify_active = False
            self.tare_failed = False

            # Priority to relay (coffee first), then tare.
            self.shot_timer_start = timer()
            self.relay.on()

        if has_baseline:
            # Two-part tare, coffee-first (relay is already on above):
            #
            # 1. Software baseline: the platter load (cup + any residue) was
            #    snapshotted above as this shot's zero (see net_weight()).
            #    Applied instantly and immune to BLE/tare latency, so the shot is
            #    accurate no matter what the hardware tare does.
            # 2. Hardware tare + verify: still issue the scale's own tare so its
            #    display zeroes too, then confirm it actually reached zero within
            #    a short window (see update_tare_verification()). If it lands we
            #    absorb it cleanly; if it never lands we raise tare_failed so the
            #    display can flag it. (Per the vendor doc a BooKoo in automatic
            #    mode ignores the tare entirely, which this will surface.)
            self._do_tare()
            self._tare_verify_deadline = timer() + TARE_VERIFY_TIMEOUT
            self._tare_prev_raw = self.shot_tare_offset
            self._tare_verify_active = True
            logging.info("Shot start: software baseline %.2f g; hardware tare sent, verifying zero..."
                         % self.shot_tare_offset)
        else:
            logging.info("Scale %s -> Skipping Tare"
                         % ("Connected But Not Ready" if self.scale_is_connected_flag
                            else "Not Connected"))


def try_connect_scale(scale: Scale, mgr: ControlManager) -> bool:
    try:
        was_connected = mgr.scale_is_connected_flag
        mgr.scale_is_connected_flag = scale.connected

        # On the disconnected -> connected edge, always start the session from
        # the first memory profile, regardless of which was active before.
        if scale.connected and not was_connected:
            mgr.reset_to_first_memory()

        if not mgr.should_scale_connect():
            if scale.connected:
                logging.info("Scale connect switch detected OFF -> Disconnecting...")
                scale.disconnect()
            return False

        if scale.connected:
            return True

        if mgr.discovered_mac:
            logging.debug("Main Thread connecting to found MAC: %s [%s]" % (mgr.discovered_mac, mgr.discovered_vendor or DEFAULT_VENDOR))

            # Reset idle timer immediately on a connect attempt.
            mgr._activity_detected()

            # Point the wrapper at the right vendor backend + MAC.
            scale.prepare(mgr.discovered_mac, mgr.discovered_vendor or DEFAULT_VENDOR)

            logging.debug("Clearing old shot data (Preparing to Connect)")
            mgr.flow_rate_data.clear()

            # Under the relay lock: this runs on every reconnect attempt, and
            # must not wipe the timer of a shot that is starting right now.
            with mgr._relay_lock:
                # Only reset the shot timer if we are NOT mid-shot and a manual
                # shot's final time is not still being shown.
                if not mgr.relay_on() and not mgr.manual_shot_on_screen():
                    mgr.shot_timer_start = None

                # Check for ghost relay state (safety).
                if mgr.relay_on() and not mgr.paddle_switch.is_pressed:
                    logging.warning("Ghost Start detected during connection. Forcing Relay OFF.")
                    mgr.relay_off_time = timer()   # the shot timer stops here
                    mgr.relay.off()

            scale.connect()

            mgr.discovered_mac = None
            # connect() only starts the background attempt; the scale is not
            # connected yet. Returning True here made the caller treat every
            # retry as a live link (and the heartbeat report "connected").
            return False

        return False

    except Exception as ex:
        logging.error("Failed to connect to found device:%s" % str(ex))
        mgr.discovered_mac = None
        return False