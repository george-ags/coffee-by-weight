#!/usr/bin/env python3
import logging
import os
import signal
import sys
import time

from concurrent.futures import ThreadPoolExecutor
from logging import handlers
from multiprocessing import Queue
from timeit import default_timer as timer
from typing import Optional

from app import control
from app.control import ControlManager
from app.display import Display, DisplayData, DisplaySize
from common.scales import Scale
from app.webserver import WebServer

WEB_PORT = 80
WEB_DIR = '/opt/lm-bbw/web'
MIN_GOOD_SHOT_DURATION = 10
MAC_SAVE_FILE = '/opt/lm-bbw/mac.save'

# A finished shot whose final weight is off the target by this many grams or
# more (in either direction) is treated as a bad pour: it is not saved to the
# shot history and is not used to update overshoot learning. Configurable via
# the OFF_TARGET_REJECT_GRAMS env var; default 1.0 g.
try:
    OFF_TARGET_REJECT_GRAMS = float(os.environ.get('OFF_TARGET_REJECT_GRAMS', '1.0'))
except (TypeError, ValueError):
    OFF_TARGET_REJECT_GRAMS = 1.0

# How often the main loop states that it is alive, in seconds (0 disables).
# Idle steady state is otherwise completely silent in the journal, so a hung
# loop and a quiet machine look identical after the fact -- which is exactly
# what made the 2026-09-21 incident hard to read. The line also carries the
# achieved loop rate, so a loop that is merely crawling is visible too.
try:
    LOOP_HEARTBEAT_SECONDS = float(os.environ.get('LOOP_HEARTBEAT_SECONDS', '60'))
except (TypeError, ValueError):
    LOOP_HEARTBEAT_SECONDS = 60.0

stop = False
overshoot_update_executor = ThreadPoolExecutor(max_workers=1)

logLevel = os.environ.get('LOGLEVEL', 'INFO').upper()
logPath = os.environ.get('LOGFILE', '/var/log/lm-bbw.log')

# --- CONFIGURATION SPLIT ---
# 1. Main Loop Speed (Heartbeat)
refreshRate = float(os.environ.get('REFRESH_RATE', '0.1'))

# 2. Graph History Duration (in Seconds)
# Default: 60 seconds. Increase this if you want a longer timeline on screen.
graph_history_seconds = int(os.environ.get('GRAPH_HISTORY_SECONDS', '60'))

# 3. Flow Smoothing Factor (Window Size)
# Default: Calculate dynamically (1 second worth of samples).
# Set 'FLOW_SMOOTHING_FACTOR=5' in env to override manually.
smoothing_env = os.environ.get('FLOW_SMOOTHING_FACTOR')
if smoothing_env:
    smoothing = int(smoothing_env)
else:
    smoothing = round(1 / refreshRate)
# ---------------------------

stdout_handler = logging.StreamHandler(stream=sys.stdout)
stdout_handler.setLevel(logging.INFO)
file_handler = handlers.TimedRotatingFileHandler(filename=logPath, when='midnight', backupCount=4)
file_handler.setLevel(logLevel)
handlers = [stdout_handler, file_handler]
logging.basicConfig(
    level=logLevel,
    format='[%(asctime)s] {%(filename)s:%(lineno)d} %(levelname)s - %(message)s',
    handlers=handlers
)

def save_mac_address(mac, vendor=None):
    try:
        with open(MAC_SAVE_FILE, 'w') as f:
            f.write("%s,%s" % (vendor or 'acaia', mac))
            logging.info(f"Saved Scale {mac} [{vendor}] to disk")
    except Exception as e:
        logging.error(f"Failed to save MAC: {e}")

def load_last_mac():
    """Returns (mac, vendor) or (None, None). Accepts legacy bare-MAC files."""
    try:
        if os.path.exists(MAC_SAVE_FILE):
            with open(MAC_SAVE_FILE, 'r') as f:
                raw = f.read().strip()
            if ',' in raw:
                vendor, mac = raw.split(',', 1)
                vendor, mac = vendor.strip(), mac.strip()
            else:
                vendor, mac = 'acaia', raw
            if len(mac) > 10:
                logging.info(f"Loaded Last Known Scale: {mac} [{vendor}]")
                return mac, vendor
    except Exception as e:
        logging.error(f"Failed to load MAC: {e}")
    return None, None

def update_overshoot(scale, mgr: ControlManager):
    if mgr.shot_time_elapsed() < MIN_GOOD_SHOT_DURATION:
        logging.info("Declining to consider short shot as a good shot. Not updating overshoot value or saving image")
        return
    # Wait until the drip-out flow capture window (see control.add_flow_rate_data)
    # has fully closed before reading the final weight and flagging the image for
    # save. The buffer keeps recording the flow decaying to zero for
    # DRIP_OUT_CAPTURE_SECONDS after relay-off; if we save earlier the frozen
    # graph ends mid-decay ("cut at the end" / never reaching zero). The small
    # margin guarantees the final near-zero sample is already in the buffer when
    # the save frame is rendered. max(3, ...) preserves the original settle time
    # if the drip-out window is configured shorter.
    time.sleep(max(3.0, control.DRIP_OUT_CAPTURE_SECONDS + 0.3))
    target = mgr.current_memory().target
    final_weight = mgr.net_weight(scale.weight)
    logging.debug("over scale weight is %.2f, target was %.2f" % (final_weight, target))

    # Reject shots that landed too far off target (in either direction): don't
    # learn from them and don't save them to the shot history.
    if OFF_TARGET_REJECT_GRAMS > 0 and abs(final_weight - target) >= OFF_TARGET_REJECT_GRAMS:
        logging.info(
            "Shot off target by %.2f g (>= %.2f g threshold): final %.2f g vs target %.2f g. "
            "Not updating overshoot value or saving image."
            % (abs(final_weight - target), OFF_TARGET_REJECT_GRAMS, final_weight, target)
        )
        return

    mgr.current_memory().update_overshoot(final_weight)
    mgr.image_needs_save = True
    logging.info("new overshoot on memory %s is %.2f" %(mgr.current_memory().name, mgr.current_memory().overshoot))


SHOT_TIMEOUT_SECONDS = 60.0

def check_shot_timeout(mgr: ControlManager):
    """Hard stop for every shot, whatever the scale is doing."""
    if mgr.relay_on() and mgr.shot_time_elapsed() >= SHOT_TIMEOUT_SECONDS:
        logging.warning("Shot reached %.0fs timeout - disabling relay, skipping memory update"
                        % SHOT_TIMEOUT_SECONDS)
        mgr.disable_relay()


def check_target_disable_relay(scale: Scale, mgr: ControlManager):
    if mgr.shot_time_elapsed() < 1.5:
        return

    # A shot started before the scale was ready stays manual to the end, even if
    # it becomes ready part-way through: with no baseline the raw reading is the
    # cup plus the coffee, which would trip the cutoff on the first sample.
    if not mgr.shot_has_baseline:
        return

    if mgr.relay_on() and mgr.net_weight(scale.weight) > mgr.current_memory().target_minus_overshoot():
        mgr.disable_relay()
        overshoot_update_executor.submit(update_overshoot, scale, mgr)
        logging.debug("Scheduling overshoot check and update")


def main():
    display_data_queue: Queue[DisplayData] = Queue()
    display = Display(display_data_queue, display_size=DisplaySize.SIZE_2_0, image_save_dir=WEB_DIR)
    display.start()

    # --- Flow buffer sizing ---
    # The graph scales the whole buffer to the full screen width, so as long as
    # the buffer can hold the longest possible shot, the display always shows
    # the complete brew. Lower-bound the buffer by the shot timeout plus the
    # drip-out capture window so a configured GRAPH_HISTORY_SECONDS shorter
    # than a shot can never pop the brew's beginning off the graph.
    buffer_seconds = max(graph_history_seconds, SHOT_TIMEOUT_SECONDS + 5)
    max_points = round(buffer_seconds / refreshRate)
    mgr = ControlManager(max_flow_points=max_points)
    # ----------------------------------------------------------

    scale = Scale()

    # Scale selection: a pinned scale (chosen via the web setup page) wins and
    # is the only device we connect to. Otherwise fall back to the last-known
    # auto-remembered scale (MAC + vendor).
    last_mac = None
    if mgr.pinned_mac:
        logging.info("Pinned scale in use: %s [%s]" % (mgr.pinned_mac, mgr.pinned_vendor))
        last_mac = mgr.pinned_mac
    else:
        last_mac, last_vendor = load_last_mac()
        if last_mac:
            mgr.discovered_mac = last_mac
            mgr.discovered_vendor = last_vendor

    mgr.add_tare_handler(lambda: scale.tare())
    # Lets the manager snapshot the current raw weight when a shot starts, for
    # the software tare baseline (see ControlManager._start_shot / net_weight).
    mgr.add_weight_reader(lambda: scale.weight)
    mgr.add_ready_reader(lambda: scale.ready)

    # Start the web server now that mgr + scale exist, so the setup page can
    # trigger scans and pin a scale.
    web_server = WebServer(WEB_DIR, WEB_PORT, control_manager=mgr, scale=scale)
    web_server.start()
    logging.info("Started web server")

    last_sample_time: Optional[float] = None
    last_weight: Optional[float] = None
    
    last_relay_state = False

    hb_last = timer()
    hb_iterations = 0
    hb_logged_state = None   # what the last INFO heartbeat reported
    hb_logged_rate = None

    while not stop:
        hb_iterations += 1

        # Check Auto-Sleep Status
        mgr.check_auto_sleep(scale)
        
        is_connected = control.try_connect_scale(scale, mgr)
        
        if is_connected and scale.mac and scale.mac != last_mac:
            save_mac_address(scale.mac, scale.vendor)
            last_mac = scale.mac

        relay_is_on = mgr.relay_on()

        if relay_is_on and not last_relay_state:
            if mgr.shot_has_baseline:
                logging.info("Shot Started in GRAVIMETRIC Mode")
            else:
                logging.info("Shot Started in MANUAL Mode (Scale not ready)")

        # Before the weight cutoff, so a timed-out shot never updates overshoot.
        check_shot_timeout(mgr)

        if is_connected:
            mgr.update_tare_verification()
            check_target_disable_relay(scale, mgr)
        
        elif relay_is_on:
            if mgr.shot_has_baseline:
                logging.warning("LOST SCALE CONNECTION DURING SHOT - EMERGENCY STOP")
                mgr.disable_relay()
            else:
                pass 

        # Detect timeout: shot has been brewing for 60s or more
        timeout_stop = mgr.shot_time_elapsed() >= SHOT_TIMEOUT_SECONDS

        # Suppress image save if this is a timeout shot
        if timeout_stop:
            mgr.image_needs_save = False

        last_relay_state = relay_is_on

        # A manual shot keeps the screen on even with no scale at all.
        if scale is not None and (scale.connected or mgr.manual_shot_on_screen()):
            force_ready = mgr.should_show_ready_screen()
            (last_sample_time, last_weight) = update_display(scale, mgr, display, last_sample_time, last_weight, timeout_stop, force_ready)
        else:
            display.display_off()
            # Reset timing variables on disconnect
            last_sample_time = None
            last_weight = None

        # Proof of life, checked every LOOP_HEARTBEAT_SECONDS. Printed at INFO
        # only when the reported state changed; repeats are DEBUG.
        if LOOP_HEARTBEAT_SECONDS > 0:
            now = timer()
            hb_elapsed = now - hb_last
            if hb_elapsed >= LOOP_HEARTBEAT_SECONDS:
                state = "brewing" if relay_is_on else ("asleep" if mgr.is_sleeping else "idle")
                is_ready = is_connected and scale.ready
                scale_state = (("connected (%.1fg)" % scale.weight) if is_ready
                               else "connected, no weight yet" if is_connected
                               else "disconnected")
                # Naming a stuck line here means the heartbeat alone explains a
                # button that "does nothing": a latched-low pin fires no edges.
                stuck = mgr.stuck_buttons()
                stuck_state = (", STUCK BUTTON LINES: %s" % stuck) if stuck else ""
                # Log at INFO once, then only when something changed: the scale
                # link, the bank, the machine state, a stuck line, or a loop
                # rate that moved by more than 30%. Unchanged heartbeats go to
                # DEBUG so the journal is not filled with identical lines. The
                # weight is deliberately not part of the comparison.
                hb_rate = hb_iterations / hb_elapsed
                hb_state = (is_connected, is_ready, mgr.current_memory().name, state, stuck)
                rate_moved = (hb_logged_rate is None
                              or abs(hb_rate - hb_logged_rate) > 0.3 * hb_logged_rate)
                changed = hb_state != hb_logged_state or rate_moved
                logging.log(logging.INFO if changed else logging.DEBUG,
                            "Alive: %.1f loops/s, scale %s, bank %s, %s%s"
                            % (hb_rate, scale_state,
                               mgr.current_memory().name, state, stuck_state))
                if changed:
                    hb_logged_state = hb_state
                    hb_logged_rate = hb_rate
                hb_last = now
                hb_iterations = 0

        time.sleep(refreshRate)
        
    if scale.connected:
        try:
            scale.disconnect()
        except Exception as ex:
            logging.error("Error during shutdown: %s" % str(ex))
    if display is not None:
        display.stop()
    logging.info("Exiting on stop")


TARE_SETTLE_SECONDS = 1.5

def update_display(scale: Scale, mgr: ControlManager, display: Display, last_time: float, last_weight: float, timeout_stop: bool = False, force_ready: bool = False) -> (float, float):
    now = timer()
    ready = scale.ready
    # During a shot (and its drip-out window) show the software-tared weight so
    # the reading starts at 0 and reflects the poured amount; when idle show the
    # raw reading so the display agrees with the scale's own readout.
    weight = mgr.net_weight(scale.weight) if mgr.in_shot_window() else scale.weight
    sample_rate = 0.0
    if last_time is not None and last_weight is not None:
        sample_rate = now - last_time
        changed = weight - last_weight
        g_per_s = round(1 / sample_rate * changed, 1)

        shot_elapsed = mgr.shot_time_elapsed()
        if mgr.relay_on() and shot_elapsed < TARE_SETTLE_SECONDS:
            # Shot just started: the auto-tare lands asynchronously a moment
            # later and steps the weight down (e.g. cup weight -> 0), which
            # would register as a large negative flow spike. Skip these samples
            # and let the post-tare weight become the new baseline.
            pass
        else:
            # During a shot, weight only increases; a negative reading here is
            # scale noise or a late tare step, so clamp it to zero.
            if mgr.relay_on() and g_per_s < 0:
                g_per_s = 0.0
            # No graph for a manual shot: the scale may join part-way through, so
            # the curve and its time axis would not match the shot timer.
            if mgr.shot_has_baseline:
                mgr.add_flow_rate_data(g_per_s)
    manual = mgr.manual_shot_on_screen()
    data = DisplayData(weight, sample_rate, mgr.current_memory(), mgr.flow_rate_data,
                       scale.battery, mgr.relay_on(), mgr.shot_time_elapsed(),
                       mgr.image_needs_save, smoothing,
                       # A manual shot reports its timeout on its own screen.
                       timeout_stop=timeout_stop and mgr.shot_has_baseline, force_ready=force_ready,
                       vendor=getattr(scale, 'vendor', None), tare_failed=mgr.tare_failed,
                       connecting=not ready, manual=manual, manual_timeout=manual and timeout_stop)
    display.display_on()
    display.put_data(data)
    mgr.image_needs_save = False
    if not ready:
        # No real weight yet. Returning a placeholder 0 would make the first real
        # reading (the cup) look like a huge flow spike.
        return None, None
    return now, weight


def shutdown(sig, frame):
    global stop
    stop = True


if __name__ == '__main__':
    signal.signal(signal.SIGINT, shutdown)
    main()