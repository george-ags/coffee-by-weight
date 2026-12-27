import copy
import logging
import math
import os
import time
import traceback
import pandas as pd
from datetime import datetime
from enum import Enum
from multiprocessing import Process, Queue
from queue import Empty
from typing import Optional

from PIL import Image, ImageFont, ImageDraw

# --- SHARED ASSET LOCATIONS ---
# Fonts and shared images (e.g. vendor badges) live in the shared `common`
# package; app-specific images (logos, icons) live next to this file in
# app/img/. Both are resolved from module locations so they work regardless
# of the working directory.
import common as _common_pkg
_COMMON_DIR = os.path.dirname(os.path.abspath(_common_pkg.__file__))
_FONT_DIR = os.path.join(_COMMON_DIR, "font")
_COMMON_IMG_DIR = os.path.join(_COMMON_DIR, "img")
_APP_IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "img")

# --- FONT CONFIGURATION ---
try:
    _mono = os.path.join(_FONT_DIR, "LiberationMono-Regular.ttf")
    _quick = os.path.join(_FONT_DIR, "Quicksand-Regular.ttf")
    _quick_bold = os.path.join(_FONT_DIR, "Quicksand-Bold.ttf")
    label_font = ImageFont.truetype(_mono, 16)
    label_font_sml = ImageFont.truetype(_mono, 12)
    label_font_mid = ImageFont.truetype(_mono, 20)
    label_font_lg = ImageFont.truetype(_mono, 24)
    value_font = ImageFont.truetype(_quick, 24)
    value_font_med = ImageFont.truetype(_quick, 28)
    value_font_lg = ImageFont.truetype(_quick, 36)
    value_font_lg_bold = ImageFont.truetype(_quick_bold, 36)
    timer_font_xl = ImageFont.truetype(_quick_bold, 60)
except Exception as e:
    # If the font files are missing, fall back to PIL's built-in font so the
    # display degrades gracefully instead of crashing later with NameError on
    # the first draw.text() call.
    logging.error(f"Error loading fonts, falling back to default: {e}")
    _default = ImageFont.load_default()
    label_font = label_font_sml = label_font_mid = label_font_lg = _default
    value_font = value_font_med = value_font_lg = value_font_lg_bold = timer_font_xl = _default

# --- GRAPH CONFIGURATION ---
Graph_Max_Display_Value = 4
Graph_Density_Threshold = 6
Drip_Out_Window = float(os.environ.get('DRIP_OUT_WINDOW', '3.5'))

# --- FLOW CURVE SMOOTHING ---
# FLOW_SMOOTHING_MODE picks how raw flow samples become the drawn curve:
#
#   causal   (default) Append-only: point i is the mean of the last
#            FLOW_SMOOTHING_SECONDS of samples up to and including i. Nothing
#            looks forward, so a point that has been drawn keeps its height for
#            the rest of the shot -- only the right edge of the curve moves.
#
#   centered The old behaviour: a rolling mean FLOW_SMOOTHING_FACTOR wide
#            centred on each point. No lag, but every new sample re-averages
#            its neighbours, so the whole visible curve shifts frame after
#            frame.
#
# The cost of never redrawing is lag: a trailing mean sits about half a window
# behind the truth. That is the trade. It cannot be avoided by being clever
# with single samples -- one raw sample is far too noisy to draw as-is. At
# REFRESH_RATE=0.3 with a 0.1 g scale, one quantisation step is 0.33 g/s, so
# the raw curve hashes up and down by a third of a gram per second even while
# the flow is perfectly steady. Averaging is what removes that, and a causal
# filter can only average backwards.
FLOW_SMOOTHING_MODE = os.environ.get('FLOW_SMOOTHING_MODE', 'causal').strip().lower()

# Causal window, in SECONDS of flow history rather than a sample count, so the
# smoothing (and its lag) stay put when REFRESH_RATE changes. ~3 s cuts the
# quantisation noise to roughly a third while trailing the truth by ~1.5 s,
# which is a small slice of a 25-30 s espresso graph.
try:
    FLOW_SMOOTHING_SECONDS = float(os.environ.get('FLOW_SMOOTHING_SECONDS', '3.0'))
except (TypeError, ValueError):
    FLOW_SMOOTHING_SECONDS = 3.0
# Fallback window (in samples) for the first frames of a shot, before the loop
# has measured its own interval.
FLOW_CAUSAL_WINDOW_FALLBACK = 10

# --- SCREEN CONFIGURATION ---
display_brightness = int(os.environ.get('DISPLAY_BRIGHTNESS', '100'))

# --- BREW TIMER TICK ---
# The brew timer is drawn to 0.1s, but frames only arrive at the control loop's
# REFRESH_RATE, so at REFRESH_RATE=0.3 the tenths digit jumps in steps of 3.
# While a shot is pouring the display therefore ticks on its own: if no new
# frame arrives within TIMER_TICK_SECONDS it redraws the last one with the
# elapsed time extrapolated from a monotonic anchor. This is purely a display
# concern -- sampling, flow smoothing and the graph buffer all stay on
# REFRESH_RATE and are untouched.
try:
    Timer_Tick_Seconds = float(os.environ.get('TIMER_TICK_SECONDS', '0.1'))
except (TypeError, ValueError):
    Timer_Tick_Seconds = 0.1
# Stop self-ticking if the producer goes quiet for this long, so a dead control
# process can't keep the screen awake forever on a stale frame.
TICK_GIVE_UP_SECONDS = 2.0

# --- MEMORY BANK DISPLAY NAMES ---
# Optional human-readable names per bank. If set, the header shows the name
# (e.g. "Espresso") instead of "TARGET A". Blank/unset falls back to "TARGET X".
MEMORY_NAMES = {
    'A': os.environ.get('MEMORY_A_NAME', '').strip(),
    'B': os.environ.get('MEMORY_B_NAME', '').strip(),
    'C': os.environ.get('MEMORY_C_NAME', '').strip(),
}

def memory_label(bank_name: str) -> str:
    """Human name for a bank if configured, else the default 'TARGET X'."""
    custom = MEMORY_NAMES.get(bank_name, '')
    return custom if custom else ("TARGET %s" % bank_name)

# --- LOGO CONFIGURATION ---
# App-specific images (La Marzocco logo, lion, cup, warning) in app/img/.
IMG_DIR = _APP_IMG_DIR + os.sep

logo_img = None
coffee_cup_img = None
warning_img = None
lion_img = None

try:
    # Load Main Logo
    logo_path = IMG_DIR + "lamarzocco.png"
    if os.path.exists(logo_path):
        raw_img = Image.open(logo_path).convert("RGBA")
        resize_factor = 0.7
        new_w = int(raw_img.width * resize_factor)
        new_h = int(raw_img.height * resize_factor)
        logo_img = raw_img.resize((new_w, new_h))

    # Load Lion Logo (shown in the idle "Ready" area)
    lion_path = IMG_DIR + "LM-lion-logo.png"
    if os.path.exists(lion_path):
        raw_lion_img = Image.open(lion_path).convert("RGBA")
        # Scale to fit a target height while preserving aspect ratio.
        lion_target_h = 120
        lion_w = int(lion_target_h * (raw_lion_img.width / raw_lion_img.height))
        lion_img = raw_lion_img.resize((lion_w, lion_target_h))
        
    # Load Coffee Cup Icon
    cup_path = IMG_DIR + "coffee-cup.png"
    if os.path.exists(cup_path):
        raw_cup_img = Image.open(cup_path).convert("RGBA")
        # Resize cup to perfectly match the main value font height (24px)
        cup_h = 24
        cup_w = int(cup_h * (raw_cup_img.width / raw_cup_img.height))
        coffee_cup_img = raw_cup_img.resize((cup_w, cup_h))

    # Load Warning Icon (shown when shot is stopped by timeout)
    warn_path = IMG_DIR + "warning.png"
    if os.path.exists(warn_path):
        raw_warn_img = Image.open(warn_path).convert("RGBA")
        warn_target_h = 120
        warn_w = int(warn_target_h * (raw_warn_img.width / raw_warn_img.height))
        warning_img = raw_warn_img.resize((warn_w, warn_target_h))

except Exception as e:
    logging.error(f"Error loading images: {e}")

# --- VENDOR BADGE CONFIGURATION ---
# Small "logo" shown in the top-left of the main area indicating which scale
# brand is connected (mirrors the vendor badges on the web scan page). If an
# image asset exists at img/<vendor>.png it is used; otherwise a text pill is
# drawn. Kept local (no import of lib.scales) to avoid coupling the display.
VENDOR_LABELS = {'acaia': 'Acaia', 'bookoo': 'BooKoo'}
VENDOR_COLORS = {'acaia': '#6FB7E8', 'bookoo': '#E8913A'}

vendor_logos = {}
try:
    for _v in VENDOR_LABELS:
        # Vendor badges are shared brand assets: common/img/<vendor>.png
        _p = os.path.join(_COMMON_IMG_DIR, "%s.png" % _v)
        if os.path.exists(_p):
            _raw = Image.open(_p).convert("RGBA")
            # Match the logo height to the framed text-pill badge drawn in the
            # no-png fallback (draw_vendor_badge): its outer box is
            # label_font_sml.size + pad_y*2 tall (pad_y=3), so the image badge
            # and the text-pill badge are the same size.
            _target_h = label_font_sml.size + 3 * 2
            _w = int(_target_h * (_raw.width / _raw.height))
            vendor_logos[_v] = _raw.resize((_w, _target_h))
except Exception as e:
    logging.error(f"Error loading vendor logos: {e}")

# --- COLORS ---
bg_color = "BLACK"
light_bg_color = "DIMGREY"
fg_color = "WHITE"
manual_color = "#ffa500"

# --- HELPER: Draw Vendor Badge ---
def draw_vendor_badge(draw, img, xy, vendor):
    """
    Draw a small vendor 'logo' in the top-left of the main area. Uses an image
    asset (img/<vendor>.png) if loaded, otherwise a compact text pill. Has a
    solid background so it stays legible on top of the flow graph.
    """
    if not vendor:
        return
    x, y = int(xy[0]), int(xy[1])

    logo = vendor_logos.get(vendor)
    if logo is not None:
        img.paste(logo, (x, y), logo)
        return

    label = VENDOR_LABELS.get(vendor, str(vendor).title())
    accent = VENDOR_COLORS.get(vendor, fg_color)
    pad_x, pad_y = 6, 3
    tw = draw.textlength(label, label_font_sml)
    th = label_font_sml.size
    x2 = x + tw + pad_x * 2
    y2 = y + th + pad_y * 2
    try:
        draw.rounded_rectangle((x, y, x2, y2), radius=5, fill=bg_color, outline=accent, width=2)
    except AttributeError:
        # Older Pillow without rounded_rectangle.
        draw.rectangle((x, y, x2, y2), fill=bg_color, outline=accent, width=2)
    draw.text((x + pad_x, y + pad_y), label, accent, label_font_sml)


# --- HELPER: Draw Battery Icon ---
def draw_battery(draw, xy, level, scale=1.0):
    x, y = xy
    w = int(24 * scale)
    h = int(12 * scale)
    terminal_w = int(3 * scale)
    padding = 2
    
    if level < 20: fill_color = "RED"
    elif level < 50: fill_color = "YELLOW"
    else: fill_color = "GREEN"

    draw.rectangle((x, y, x + w, y + h), outline=fill_color, fill=bg_color, width=2)
    
    term_y_start = y + int(h * 0.25)
    term_y_end = y + int(h * 0.75)
    draw.rectangle((x + w, term_y_start, x + w + terminal_w, term_y_end), fill=fill_color)
    
    max_fill_w = w - (padding * 2)
    current_fill_w = int(max_fill_w * (level / 100.0))
    if level > 0 and current_fill_w < 1: current_fill_w = 1
        
    if current_fill_w > 0:
        draw.rectangle((x + padding, y + padding, x + padding + current_fill_w, y + h - padding), fill=fill_color)

# --- HELPER: Draw Paddle/Toggle Switch ---
def draw_paddle_switch(draw, xy, is_on, color, scale=1.0):
    x, y = xy
    y -= 1
    w = int(32 * scale)
    h = int(14 * scale)
    padding = 2
    knob_dia = h - (padding * 2)
    
    # Draw Track
    draw.rectangle((x, y, x + w, y + h), outline=fg_color, fill=bg_color, width=2)

    if is_on:
        knob_color = color
        knob_x = x + padding
    else:
        knob_color = color
        knob_x = x + w - padding - knob_dia

    # Draw Knob
    knob_y = y + padding
    draw.ellipse((knob_x, knob_y, knob_x + knob_dia, knob_y + knob_dia), fill=knob_color, outline=fg_color, width=1)

# --- FIX: HELPER Calculate Smart Average ---
def calculate_smart_average(data) -> float:
    """
    Calculates average flow from the first drop (>0.2g/s) until the end.
    Falls back to simple average if calculation fails to ensure summary always displays.
    """
    if data.shot_time_elapsed <= 0:
        return 0.0
        
    start_index = 0
    threshold = 0.2
    
    raw_flow = list(data.flow_data)
    
    if not raw_flow:
        return data.weight / data.shot_time_elapsed
        
    # Find start of flow
    for i, val in enumerate(raw_flow):
        if val > threshold:
            start_index = i
            break
    
    total_samples = len(raw_flow)
    active_samples = total_samples - start_index
    
    if active_samples > 0:
        effective_duration = data.shot_time_elapsed * (active_samples / total_samples)
        if effective_duration > 0.5:
            return data.weight / effective_duration
            
    # Fallback to simple average
    return data.weight / data.shot_time_elapsed

# --- CLASS: Flow Graph Renderer ---
class FlowGraph:
    def __init__(self, flow_data: list, series_color="BLUE", label_color="#c7c7c7", line_color="#5a5a5a", max_value=Graph_Max_Display_Value,
                 width_pixels=240, height_pixels=160, avg_flow=None, grid_step=1, final_weight=None):
        self.flow_data = flow_data
        self.max_value = int(os.environ.get('GRAPH_MAX_VALUE', max_value))
        self.value_density_threshold = int(os.environ.get('GRAPH_MAX_DENSITY_THRESHOLD', Graph_Density_Threshold))
        self.series_color = series_color
        self.label_color = label_color
        self.line_color = line_color
        self.y_pix = height_pixels
        self.x_pix = width_pixels
        self.avg_flow = avg_flow
        self.final_weight = final_weight
        self.grid_step = grid_step
        self.y_pix_interval = height_pixels / self.max_value
        if len(flow_data) > 0:
            self.x_pix_interval = width_pixels / len(flow_data)
        else:
            self.x_pix_interval = width_pixels / 1


    def generate_graph(self) -> Image:
        points = list()
        i = 0
        for y in self.flow_data:
            x_coord = i * self.x_pix_interval if i * self.x_pix_interval < self.x_pix else self.x_pix
            y_coord = y * self.y_pix_interval + 2 if y * self.y_pix_interval < self.y_pix else self.y_pix
            y_coord = abs(y_coord - self.y_pix)
            points.append((x_coord, y_coord))
            i += 1

        # Collapse points that land on the same x pixel (keep mean y) so the line
        # isn't over-tessellated into visible facets.
        if len(points) > self.x_pix:
            collapsed = {}
            for (px, py) in points:
                key = int(round(px))
                if key in collapsed:
                    collapsed[key] = (collapsed[key] + py) / 2.0
                else:
                    collapsed[key] = py
            points = [(x, collapsed[x]) for x in sorted(collapsed)]

        img = Image.new("RGBA", (self.x_pix, self.y_pix), "BLACK")
        draw = ImageDraw.Draw(img)

        # Draw a line for every 'grid_step' from 0 to max_value
        for v in range(0, self.max_value + 1, self.grid_step):
            # Calculate pixel Y position (inverted)
            y_pos = self.y_pix - (v * self.y_pix_interval)
            
            # Adjust edges to keep lines visible
            if v == 0: y_pos -= 1 
            
            # Determine Color (Top/Bottom = Bright, Middle = Dim)
            color = self.line_color
            if v == 0 or v == self.max_value:
                color = self.label_color
                
            # Draw horizontal line
            self.__draw_y_line(draw, y_pos, color)

            # Draw Labels (Only Even numbers if max_value > MAX_GRAPH_DENSITY_THRESHOLD to avoid clutter)
            if v > 0 and v < self.max_value and (self.max_value < self.value_density_threshold or v % 2 == 0):
                draw.text((2, y_pos - 8), str(v), self.label_color, label_font)

        draw.line(points, fill=self.series_color, width=2)

        # Logic: If we have a frozen/sticky average AND weight, show them side-by-side
        if self.avg_flow is not None and self.final_weight is not None:
            display_val = self.avg_flow
            lbl_top = "avg"
            lbl_bot = "g/s"
            
            fmt_flow = "{:0.1f}".format(display_val)
            fmt_weight = "{:0.1f}g".format(self.final_weight)
            
            w_weight = draw.textlength(fmt_weight, value_font)
            w_separator = draw.textlength(" | ", label_font)
            w_flow = draw.textlength(fmt_flow, value_font)
            
            # Measure widths to perfectly center the stacked text
            w_lbl_top = draw.textlength(lbl_top, label_font_sml)
            w_lbl_bot = draw.textlength(lbl_bot, label_font_sml)
            w_label_block = max(w_lbl_top, w_lbl_bot)
            
            padding_labels = 4 # Small gap between the number and stacked text
            
            # Space needed for cup image + a small padding gap
            w_cup = coffee_cup_img.width + 6 if coffee_cup_img else 0
            
            total_w = w_cup + w_weight + w_separator + w_flow + padding_labels + w_label_block
            start_x = self.x_pix - 4 - total_w
            
            y_base = (self.y_pix * .25) - value_font.size - 4
            y_label_base = (self.y_pix * .25) - label_font.size - 4
            
            curr_x = start_x
            
            # Draw Cup Image
            if coffee_cup_img:
                cup_y = int(y_base + (value_font.size - coffee_cup_img.height) / 2) + 2
                img.paste(coffee_cup_img, (int(curr_x), cup_y), coffee_cup_img)
                curr_x += w_cup

            # Draw weight
            draw.text((curr_x, y_base), fmt_weight, fg_color, value_font)
            curr_x += w_weight
            
            # Draw separator
            draw.text((curr_x, y_label_base), " | ", fg_color, label_font)
            curr_x += w_separator
            
            # Draw flow
            draw.text((curr_x, y_base), fmt_flow, fg_color, value_font)
            curr_x += w_flow + padding_labels
            
            # Draw stacked labels (size 12 + size 12 = size 24 value height)
            x_top = curr_x + (w_label_block - w_lbl_top) / 2
            x_bot = curr_x + (w_label_block - w_lbl_bot) / 2
            
            draw.text((x_top, y_base), lbl_top, fg_color, label_font_sml)
            draw.text((x_bot, y_base + 12), lbl_bot, fg_color, label_font_sml)

        else:
            # Fallback to real-time last value
            display_val = self.flow_data[-1] if len(self.flow_data) > 0 else 0
            label = "g/s"

            fmt_flow = "{:0.1f}".format(display_val)
            w = draw.textlength(fmt_flow, value_font)
            wl = draw.textlength(label, label_font)
            draw.text(((self.x_pix - 4 - w - wl), (self.y_pix * .25) - value_font.size - 4), fmt_flow, fg_color, value_font)
            draw.text(((self.x_pix - wl), (self.y_pix * .25) - label_font.size - 4), label, fg_color, label_font)
            
        return img

    def __draw_y_line(self, draw: ImageDraw, y, color):
        draw.line((0, y, self.x_pix, y), fill=color, width=1)


# --- CLASS: Data Container ---
class DisplayData:
    def __init__(self, weight: float, sample_rate: float, memory, flow_data: list, battery: int,
                 paddle_on: bool, shot_time_elapsed: float, save_image: bool = False,
                 flow_smooth_factor: int = 10, timeout_stop: bool = False, force_ready: bool = False,
                 vendor: str = None, tare_failed: bool = False, connecting: bool = False,
                 manual: bool = False, manual_timeout: bool = False):
        self.weight = weight
        self.sample_rate = sample_rate
        self.memory = memory
        self.flow_data = flow_data
        self.battery = battery
        self.paddle_on = paddle_on
        self.shot_time_elapsed = shot_time_elapsed
        self.save_image = save_image
        self.flow_smooth_factor = flow_smooth_factor
        self.timeout_stop = timeout_stop
        # When True, the display reverts to the Ready/logo screen (clears the
        # post-shot summary and graph). Set after READY_SCREEN_TIMEOUT of idle.
        self.force_ready = force_ready
        # Connected scale vendor key ('acaia' / 'bookoo'); drives the badge.
        self.vendor = vendor
        # True when the hardware tare could not be confirmed for this shot.
        self.tare_failed = tare_failed
        # True while the scale is linked but has not sent a weight yet.
        self.connecting = connecting
        # A shot without a weight cutoff is pouring or has just finished.
        self.manual = manual
        # ...and it was stopped by the shot timeout.
        self.manual_timeout = manual_timeout
        # When shot_time_elapsed was measured. The monotonic clock is shared
        # between processes, so the display can account for queueing delay.
        self.created_mono = time.monotonic()

    def flow_rate_display_curve(self) -> list:
        """
        The flow values the graph draws, one per raw sample.

        Dispatches on FLOW_SMOOTHING_MODE; see the notes beside that constant.
        """
        if not self.flow_data:
            return []
        if FLOW_SMOOTHING_MODE == 'centered':
            return self._flow_rate_moving_avg()
        return self._flow_rate_causal()

    def _causal_window(self) -> int:
        """Causal window as a sample count, from FLOW_SMOOTHING_SECONDS."""
        # sample_rate is the measured loop interval and is 0.0 on the very
        # first frame, so fall back rather than divide by zero.
        if self.sample_rate and self.sample_rate > 0:
            return max(1, round(FLOW_SMOOTHING_SECONDS / self.sample_rate))
        return FLOW_CAUSAL_WINDOW_FALLBACK

    def _flow_rate_causal(self) -> list:
        """
        Append-only curve: point i is the mean of the last W samples ending at
        i, and never looks at i+1 or beyond.

        That is the whole requirement. The renderer rebuilds this list from
        scratch every frame, but since no point depends on a later sample, the
        prefix comes out identical every time -- a point that has been drawn
        stays exactly where it was drawn for the rest of the shot, and only the
        newest point is ever decided. No state has to survive between frames,
        which matters because the display runs in its own process.

        The window grows into place at the start (point 0 is the raw sample,
        point 1 the mean of two, and so on), so the curve begins at the origin
        instead of waiting W samples to appear.
        """
        data = list(self.flow_data)
        window = self._causal_window()
        out = []
        running = 0.0
        for i, value in enumerate(data):
            running += value
            if i >= window:
                running -= data[i - window]
            out.append(running / min(i + 1, window))
        return out

    def _flow_rate_moving_avg(self) -> list:
        data = list(self.flow_data)
        s = pd.Series(data)
        # Centered rolling mean: averages flow_smooth_factor//2 samples on each
        # side. A mean (unlike a median) preserves the peak/plateau amplitude of
        # the flow envelope, and center=True avoids lag/left-shift. min_periods=1
        # keeps the curve full-length (no leading NaNs to drop).
        out = s.rolling(self.flow_smooth_factor, min_periods=1, center=True).mean().to_list()
        # Near the ends the centered window degrades into a one-sided mean: the
        # final point becomes the mean of the last ~W/2 samples, which biases
        # the post-shot tail upward (the curve appears to stop at ~0.5 g/s even
        # though the raw flow decayed to zero). Recompute the first/last W/2
        # points with a window that shrinks symmetrically, so the endpoints
        # converge to the raw samples and the tail visibly reaches zero.
        n = len(data)
        half = max(1, self.flow_smooth_factor // 2)
        for i in range(n):
            near_start = i < half
            near_end = i >= n - half
            if not (near_start or near_end):
                continue
            # While the pour is LIVE, leave the newest (right-edge) points as the
            # centered rolling mean produced them - a ~W/2 trailing average that
            # stays smooth. Converging the right edge down to the raw sample (as
            # below) is what makes the leading edge jump up and down before it
            # settles, because the newest single-sample flow reading is noisy.
            # We still converge the right edge once the pour has STOPPED (so the
            # post-shot tail decays visibly to zero), and always converge the
            # left (oldest) edge.
            if near_end and not near_start and self.paddle_on:
                continue
            k = min(i, n - 1 - i, half)
            lo, hi = i - k, i + k + 1
            out[i] = sum(data[lo:hi]) / (hi - lo)
        return out

class DisplaySize(Enum):
    SIZE_2_4 = 1
    SIZE_2_0 = 2

class DisplayOrientation(str, Enum):
    PORTRAIT = "PORTRAIT"
    LANDSCAPE = "LANDSCAPE"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            value_upper = value.upper()
            for member in cls:
                if member.value == value_upper:
                    return member
        return None

# --- CLASS: Hardware Controller ---
class Display:
    def __init__(self, data_queue: Queue, display_size: DisplaySize = DisplaySize.SIZE_2_0, image_save_dir: str = None):
        self.data_queue: Queue[DisplayData] = data_queue
        self.display_size = display_size
        self.image_save_dir = image_save_dir
        self.display_orientation = DisplayOrientation(os.environ.get('DISPLAY_ORIENTATION', DisplayOrientation.LANDSCAPE))
        
        self.lcd = None
        self.process = None
        
        self.last_paddle_state = False
        self.frozen_avg = None
        self.frozen_weight = None
        self.shot_stop_time = 0.0
        self.drip_out_locked = True
        
        # --- End-to-End Tracking ---
        self.first_drop_time = None
        self.shot_duration = 0.0

        # --- Timeout-Stop Warning ---
        self.show_warning = False
        self.warn_flash_state = False
        self.warn_flash_time = 0.0

        # --- Render gating ---
        # Signature of the last frame actually drawn. When idle, identical
        # frames are skipped so we don't redraw 10x/sec and peg the CPU.
        self.last_render_sig = None

    def start(self):
        self.process = Process(target=self.__update_display)
        self.process.start()

    def stop(self):
        if self.process is not None:
            self.process.kill()
        self.display_off()

    def display_off(self):
        pass

    def display_on(self):
        pass

    def put_data(self, data: DisplayData):
        self.data_queue.put_nowait(data)

    def save_image(self, img: Image):
        if self.image_save_dir is None:
            logging.info("no directory set to save image")
            return
        if not os.path.exists(self.image_save_dir):
            return
        date = datetime.now().strftime("%Y-%m-%d_%I:%M:%S_%p")
        absolute_path = "{basedir}/{date}.png".format(basedir=self.image_save_dir, date=date)
        try:
            img.save(absolute_path)
        except Exception as ex:
            logging.error("Failed to save image: %s", str(ex))
            
    def _compute_avg(self, weight: float) -> float:
        """ Calculates accurate average completely independent of Graph History limit """
        if self.shot_duration <= 0:
            return 0.0
            
        if self.first_drop_time is not None and self.first_drop_time < self.shot_duration:
            effective_duration = self.shot_duration - self.first_drop_time
            if effective_duration > 0.5:
                return weight / effective_duration
                
        return weight / self.shot_duration

    def __update_display(self):
        # Hardware init
        try:
            from common.lcd import LCD_2inch4, LCD_2inch
            if self.display_size == DisplaySize.SIZE_2_4:
                self.lcd = LCD_2inch4.LCD_2inch4()
            elif self.display_size == DisplaySize.SIZE_2_0:
                self.lcd = LCD_2inch.LCD_2inch()
            else:
                raise Exception("unknown display size configured: %s" % self.display_size.name)
            
            self.lcd.Init()
            self.lcd.clear()
            
            # --- CLEAN STARTUP: Force Black Frame ---
            w, h = (self.lcd.width, self.lcd.height) if self.display_orientation == DisplayOrientation.PORTRAIT else (self.lcd.height, self.lcd.width)
            img = Image.new("RGBA", (w, h), "BLACK")
            self.lcd.ShowImage(img, 0, 0)
            
            # --- Force Backlight OFF immediately on start ---
            try:
                self.lcd.bl_DutyCycle(0)
                self.lcd._pwm.stop()
            except Exception as e:
                logging.warning(f"Failed to kill backlight on init: {e}")
            
            logging.info("Display Hardware Initialized (Clean Start)")
        except Exception as e:
            logging.error(f"Display Hardware Init Failed: {e}")
            return

        screen_is_on = False

        # --- BREW TIMER TICK STATE (see Timer_Tick_Seconds) ---
        # tick_frame holds a synthesized frame to process instead of blocking on
        # the queue. The anchor pins the last real frame's elapsed time to a
        # monotonic reading so ticks advance the timer by true wall time rather
        # than by a fixed increment.
        tick_frame = None
        last_good_data = None
        next_tick_mono = 0.0
        tick_anchor_mono = 0.0
        tick_anchor_elapsed = 0.0
        ticking = False
        last_real_frame_mono = time.monotonic()
        render_count = 0
        render_total = 0.0
        render_max = 0.0

        while True:
            try:
                is_tick = tick_frame is not None
                if is_tick:
                    data, tick_frame = tick_frame, None
                else:
                    # Only poll fast while a shot is actually pouring; idle stays
                    # on the 2s timeout that drives the screen-sleep path below.
                    # Waiting until the next tick BOUNDARY (rather than a fixed
                    # sleep) keeps the period at Timer_Tick_Seconds instead of
                    # tick + render time. Resyncing here -- after the previous
                    # render has finished -- means a panel slower than the tick
                    # simply draws as fast as it can, and never busy-spins.
                    if ticking:
                        now_mono = time.monotonic()
                        if next_tick_mono <= now_mono:
                            next_tick_mono = now_mono + Timer_Tick_Seconds
                        wait = next_tick_mono - now_mono
                    else:
                        wait = 2.0
                    data = self.data_queue.get(timeout=wait)

                # --- DRAIN STALE FRAMES ---
                # The producer pushes at the main-loop rate (~10 Hz). If a render
                # (PIL draw + SPI push) takes longer than that interval, frames
                # pile up and every update — including button presses — shows up
                # seconds late. Discard everything queued behind us and keep only
                # the newest frame so the screen always reflects current state.
                # The "save this shot image" flag rides on a single frame, so we
                # carry it forward onto the frame we actually render rather than
                # dropping it with the stale frames.
                pending_save = data.save_image
                while True:
                    try:
                        data = self.data_queue.get_nowait()
                        pending_save = pending_save or data.save_image
                    except Empty:
                        break
                data.save_image = pending_save
                # --------------------------

                # --- TIMER TICK ANCHOR ---
                # Done after the drain so the anchor pins the frame we actually
                # render. The control loop's elapsed time is authoritative;
                # ticks only fill the gaps between frames.
                if not is_tick:
                    last_good_data = data
                    last_real_frame_mono = time.monotonic()
                    if data.paddle_on:
                        # Anchor to when the time was measured, not when it was
                        # received, and draw the time as of now. Otherwise the
                        # timer lags by the queue delay and can step backwards.
                        tick_anchor_mono = data.created_mono
                        tick_anchor_elapsed = data.shot_time_elapsed
                        data.shot_time_elapsed += last_real_frame_mono - tick_anchor_mono
                    ticking = bool(data.paddle_on) and Timer_Tick_Seconds > 0
                # -------------------------

                # Wake Logic
                just_woke = False
                if not screen_is_on:
                    try:
                        self.lcd._pwm.start(display_brightness) 
                    except:
                        pass
                    self.lcd.bl_DutyCycle(display_brightness)
                    screen_is_on = True
                    just_woke = True

                if data.battery is None:
                    data.battery = 0
                if data.weight is None:
                    data.weight = 0.0

                # 1. Reset if new shot starts (OFF -> ON)
                if data.paddle_on and not self.last_paddle_state:
                    self.frozen_avg = None
                    self.frozen_weight = None
                    self.shot_stop_time = 0.0
                    self.drip_out_locked = True
                    self.first_drop_time = None
                    self.shot_duration = 0.0
                    self.show_warning = False
                    self.warn_flash_state = False
                    self.warn_flash_time = 0.0
                
                # 1.5 Track end-to-end timing metrics while paddle is ON
                if data.paddle_on:
                    self.shot_duration = data.shot_time_elapsed
                    # Log the exact time the first solid drop hits the cup
                    if self.first_drop_time is None and len(data.flow_data) > 0 and data.flow_data[-1] > 0.2:
                        self.first_drop_time = data.shot_time_elapsed
                
                # 2. Latch Average and start drip-out timer if shot stops (ON -> OFF)
                if not data.paddle_on and self.last_paddle_state:
                    # One line per shot: says whether this hardware can actually
                    # sustain the timer tick rate. avg well under the tick budget
                    # means the timer really is updating every tick; avg above it
                    # means the display is render-bound and the timer advances as
                    # fast as the panel allows, no faster.
                    if render_count:
                        logging.info("Shot render: %d frames, avg %.0fms, max %.0fms "
                                     "(tick budget %.0fms)"
                                     % (render_count, 1000.0 * render_total / render_count,
                                        1000.0 * render_max, 1000.0 * Timer_Tick_Seconds))
                    render_count = 0
                    render_total = 0.0
                    render_max = 0.0

                    # monotonic, not wall clock: the Pi has no RTC, so the
                    # system clock can step by hours the moment NTP first
                    # answers. That would instantly expire the drip-out window
                    # and freeze the warning flash mid-shot.
                    self.shot_stop_time = time.monotonic()
                    
                    # --- FIX: Average is computed right now and NEVER updated again ---
                    self.frozen_avg = self._compute_avg(data.weight)
                    
                    self.frozen_weight = data.weight
                    self.drip_out_locked = False
                
                # 3. Catch Drip-Out (Safeguarded by lock)
                if not data.paddle_on and not self.drip_out_locked:
                    if (time.monotonic() - self.shot_stop_time) <= Drip_Out_Window:
                        # --- FIX: Only the weight is updated here ---
                        self.frozen_weight = data.weight
                    else:
                        self.drip_out_locked = True

                # 4. Activate timeout-stop warning. It ends when the logo returns;
                # timeout_stop itself stays set until the next shot.
                if data.force_ready:
                    self.show_warning = False
                    self.warn_flash_state = False
                elif data.timeout_stop and not self.show_warning:
                    self.show_warning = True
                    self.warn_flash_state = True
                    self.warn_flash_time = time.monotonic()

                # 5. Update flash state (toggle every 0.5s)
                if self.show_warning:
                    now_t = time.monotonic()
                    if (now_t - self.warn_flash_time) >= 0.5:
                        self.warn_flash_state = not self.warn_flash_state
                        self.warn_flash_time = now_t
                
                self.last_paddle_state = data.paddle_on
                # ---------------------------------

                w, h = (self.lcd.width, self.lcd.height) if self.display_orientation == DisplayOrientation.PORTRAIT else (self.lcd.height, self.lcd.width)
                
                # Revert to the Ready/logo screen after READY_SCREEN_TIMEOUT of
                # idle: drop the finished-shot summary and clear the local frozen
                # state, and below we skip the graph by blanking flow_data.
                if data.force_ready:
                    self.frozen_avg = None
                    self.frozen_weight = None
                    self.drip_out_locked = True
                    data.flow_data = []   # empty graph -> draw_frame shows the logo

                # Hide summary line during drip-out (Only pass to renderer if lock has fully engaged)
                # Also hide if this is a timeout shot - data is not meaningful.
                # EXCEPTION: on the save frame, always include the summary so the
                # shot-history snapshot shows the cup/weight/avg. The save frame
                # arrives ~3s after stop (inside the drip-out window), when the
                # lock is still open, so without this the saved image omits it.
                show_summary = (self.drip_out_locked or data.save_image) and not data.timeout_stop and not data.force_ready
                display_avg = self.frozen_avg if show_summary else None
                display_weight = self.frozen_weight if show_summary else None

                # --- RENDER GATING ---
                # The state machine above runs every cycle, but the expensive part
                # (draw_frame + SPI push) only needs to happen when the picture
                # actually changes. Two cases force a render:
                #   1. "animating" — paddle on (live weight/timer/graph), the
                #      drip-out window (graph + weight still settling), or a
                #      flashing warning. Here something changes every frame.
                #   2. The change signature differs from the last drawn frame —
                #      catches discrete idle changes (memory/target button,
                #      battery, paddle edge, a cup placed on the scale).
                # Also always render on wake (screen was just cleared) and on a
                # save frame (the finished-shot snapshot must be drawn to be saved).
                animating = data.paddle_on or (not self.drip_out_locked) or self.show_warning
                # The flow buffer keeps capturing the decay slightly past the
                # drip-out lock (control's capture window is DRIP_OUT_WINDOW +
                # 0.5s). Keep rendering through that settle margin so the final
                # near-zero samples reach the screen even when no save frame
                # follows (short or off-target shots are never saved).
                if (not animating) and self.shot_stop_time:
                    animating = (time.monotonic() - self.shot_stop_time) <= (Drip_Out_Window + 0.6)
                render_sig = (
                    round(data.weight, 1),
                    round(data.memory.target, 1),
                    data.memory.name,
                    data.memory.color,
                    round(data.shot_time_elapsed, 1),
                    data.battery,
                    data.paddle_on,
                    self.warn_flash_state,
                    # Include summary visibility so the frame where the summary
                    # line first appears (drip-out lock closing) isn't skipped by
                    # the gate for having an otherwise-unchanged signature.
                    show_summary,
                    # Include force_ready so the transition TO the logo screen
                    # renders even though nothing else in the signature changed.
                    data.force_ready,
                    # Vendor badge identity (redraw if the connected brand changes).
                    getattr(data, 'vendor', None),
                    # Tare-failure indicator visibility.
                    getattr(data, 'tare_failed', False),
                    # "Connecting..." -> Ready, even if the first weight is 0.0.
                    data.connecting,
                    data.manual,
                    data.manual_timeout,
                )

                if animating or just_woke or data.save_image or render_sig != self.last_render_sig:
                    render_start = time.monotonic()
                    img = draw_frame(w, h, data, self.display_orientation, display_avg, display_weight,
                                     self.show_warning and self.warn_flash_state)

                    if data.save_image and img is not None:
                        self.save_image(img)
                    self.lcd.ShowImage(img, 0, 0)
                    self.last_render_sig = render_sig

                    # Cost of a full frame (PIL draw + SPI push). Summarised once
                    # per shot below; it is what decides whether the tick rate is
                    # actually achievable on this hardware.
                    if data.paddle_on:
                        render_elapsed = time.monotonic() - render_start
                        render_count += 1
                        render_total += render_elapsed
                        render_max = max(render_max, render_elapsed)
                # ---------------------
                
            except Empty:
                # --- BREW TIMER TICK ---
                # No new frame within the tick budget while a shot is pouring:
                # redraw the last one with the elapsed time advanced by real
                # time. Nothing else in the frame changes, so the state machine
                # and the graph see exactly what the control loop last sent.
                if ticking and last_good_data is not None:
                    if (time.monotonic() - last_real_frame_mono) < TICK_GIVE_UP_SECONDS:
                        tick = copy.copy(last_good_data)
                        tick.shot_time_elapsed = (tick_anchor_elapsed +
                                                  (time.monotonic() - tick_anchor_mono))
                        # A tick must never re-trigger the shot-history snapshot.
                        tick.save_image = False
                        tick_frame = tick
                        continue
                    # Producer has gone quiet mid-shot; stop ticking and fall
                    # through to the normal idle/sleep handling.
                    logging.warning("No display data for %.0fs during a shot - stopping timer tick"
                                    % TICK_GIVE_UP_SECONDS)
                    ticking = False

                # Sleep Logic
                if screen_is_on:
                    try:
                        self.lcd.bl_DutyCycle(0)
                        self.lcd._pwm.stop() 
                    except:
                        pass
                    w, h = (self.lcd.width, self.lcd.height) if self.display_orientation == DisplayOrientation.PORTRAIT else (self.lcd.height, self.lcd.width)
                    black_img = Image.new("RGBA", (w, h), "BLACK")
                    self.lcd.ShowImage(black_img, 0, 0)
                    
                    logging.info("Display Entering Deep Sleep (PWM Stopped)")
                    screen_is_on = False
                    # Cleared to black; force a fresh draw on next wake.
                    self.last_render_sig = None

                    # Clear transient shot state so a reconnect/wake starts fresh
                    # (logo screen) rather than resuming a stale flashing timeout
                    # warning or a leftover summary line from the previous shot.
                    self.show_warning = False
                    self.warn_flash_state = False
                    self.frozen_avg = None
                    self.frozen_weight = None
                    self.drip_out_locked = True

            except Exception as e:
                logging.error(f"CRASH IN DISPLAY LOOP: {e}")
                traceback.print_exc()
                time.sleep(1)


def draw_manual_shot(draw: ImageDraw, width: int, top: int, bottom: int, data: DisplayData):
    """Manual-mode screen: a banner, a large shot timer and what to do next."""
    def centered(y, text, font, color):
        draw.text(((width - draw.textlength(text, font)) / 2, y), text, color, font)

    draw.rectangle((0, top + 2, width, top + 32), fill=manual_color)
    centered(top + 6, "MANUAL MODE", label_font_mid, "BLACK")

    if data.paddle_on:
        lines = ("No weight stop", "Stop with the paddle")
    else:
        lines = ("Time limit reached" if data.manual_timeout else "Shot ended",
                 "Scale not ready" if data.connecting else "Scale ready")
    lines_y = bottom - 42
    centered(lines_y, lines[0], label_font, manual_color)
    centered(lines_y + 19, lines[1], label_font, fg_color)

    # Timer centred in the space between the banner and the text.
    centered((top + 32 + lines_y) / 2 - 38, "{:0.1f}".format(data.shot_time_elapsed),
             timer_font_xl, fg_color)


def draw_frame(width: int, height: int, data: DisplayData, orientation: DisplayOrientation, frozen_avg: float = None, frozen_weight: float = None, show_warning: bool = False) -> Image:
    # --- 1. CONFIGURATION ---
    is_landscape = (orientation == DisplayOrientation.LANDSCAPE)
    
    if is_landscape:
        header_h = 60 
        col_w = 106
        graph_y = 60
        ready_y = 110 
        has_header_batt = False 
        footer_line_y = height - 35
        header_val_font = value_font_med 
    else:
        header_h = 96
        col_w = 120
        graph_y = 98
        ready_y = 164
        has_header_batt = False
        footer_line_y = 285 
        header_val_font = value_font_lg
        
    background = bg_color
    if data.paddle_on:
        background = light_bg_color
        
    img = Image.new("RGBA", (width, height), background)
    draw = ImageDraw.Draw(img)

    # --- 2. GRID LINES ---
    draw.line([(0, header_h), (width, header_h)], fill=fg_color, width=2)
    draw.line([(col_w, 0), (col_w, header_h)], fill=fg_color, width=2)
    if is_landscape:
        draw.line([(col_w * 2, 0), (col_w * 2, header_h)], fill=fg_color, width=2)
        # Footer Line for Landscape
        draw.line([(0, footer_line_y), (width, footer_line_y)], fill=fg_color, width=2)
    else:
        # Footer Line for Portrait
        draw.line([(0, 285), (240, 285)], fill=fg_color, width=2)

    # --- 3. HEADER LABELS & VALUES ---
    # Common Offsets
    lbl_x_1 = 24 if is_landscape else 30
    lbl_x_2 = 120 if is_landscape else 140
    lbl_y = 8 if is_landscape else 16
    
    # Column 1: Weight
    draw.text((lbl_x_1, lbl_y), "WEIGHT", fg_color, label_font)
    fmt_weight = "--" if data.connecting else "{:0.1f}".format(data.weight)
    w = draw.textlength(fmt_weight, header_val_font)
    h = header_val_font.size
    draw.text(((col_w - w) / 2, (header_h + 12 - h) / 2), fmt_weight, fg_color, header_val_font)
    
    # Column 2: Target
    target_label = memory_label(data.memory.name)
    # Drop to the smaller font if the name is too wide for the column so it
    # can't overflow into the next column.
    label_max_w = col_w - 8
    lbl_font = label_font
    if draw.textlength(target_label, lbl_font) > label_max_w:
        lbl_font = label_font_sml
    # Center the label within column 2 (spans col_w .. col_w*2).
    w_label = draw.textlength(target_label, lbl_font)
    draw.text(((col_w - w_label) / 2 + col_w, lbl_y), target_label, data.memory.color, lbl_font)
    fmt_target = "{:0.1f}".format(data.memory.target)
    # Use same font size for target
    w = draw.textlength(fmt_target, header_val_font)
    draw.text(((col_w - w) / 2 + col_w, (header_h + 12 - h) / 2), fmt_target, data.memory.color, header_val_font)

    # Column 3: Logic varies
    if is_landscape:
        # LANDSCAPE HEADER COL 3: BREW TIMER
        timer_label = "TIMER"
        w_label = draw.textlength(timer_label, label_font)
        # Centered label: Use same offset logic as value
        draw.text(((col_w - w_label)/2 + (col_w * 2) + 2, 8), timer_label, fg_color, label_font)
        
        fmt_timer = "{:0.1f}".format(data.shot_time_elapsed)
        w = draw.textlength(fmt_timer, header_val_font)
        # Center in 3rd col (start ~212)
        draw.text(((col_w - w)/2 + (col_w * 2) + 2, (header_h + 12 - h) / 2), fmt_timer, fg_color, header_val_font)
    
    # --- 4. FOOTER (Battery, Paddle, & Logo) ---
    p_text = ""
    if data.paddle_on:
        p_color = "BLUE" 
    else:
        p_color = "RED"
        
    fmt_batt = "%d%%" % data.battery
    w_batt_text = draw.textlength(fmt_batt, label_font)
    
    if is_landscape:
        footer_icon_y = footer_line_y + 11 
        footer_text_y = footer_line_y + 9
        
        # --- Right: Battery ---
        padding_right = 8
        icon_width = 27 
        batt_icon_x = width - padding_right - icon_width
        batt_text_x = batt_icon_x - 4 - w_batt_text
        
        draw_battery(draw, (batt_icon_x, footer_icon_y), data.battery, scale=1.0)
        draw.text((batt_text_x, footer_text_y), fmt_batt, fg_color, label_font)
        
        # --- Left: Paddle ---
        paddle_icon_x = 8
        draw_paddle_switch(draw, (paddle_icon_x, footer_icon_y), data.paddle_on, color=p_color, scale=1.0)
        # draw.text((paddle_icon_x + 42, footer_text_y), p_text, p_color, label_font)

        # --- Center: Logo ---
        if logo_img is not None:
            # Center relative to entire screen width
            footer_height = 35 
            logo_x = int((width - logo_img.width) // 2)
            logo_y = int(footer_line_y + (footer_height - logo_img.height) // 2)
            
            img.paste(logo_img, (logo_x, logo_y), logo_img)
            
    else:
        # PORTRAIT FOOTER
        # Right Side: Battery
        padding_right = 8
        icon_width = 27 
        batt_icon_x = width - padding_right - icon_width
        batt_text_x = batt_icon_x - 4 - w_batt_text
        
        draw_battery(draw, (batt_icon_x, 296), data.battery, scale=1.0)
        
        # Left Side: Paddle
        draw_paddle_switch(draw, (8, 294), data.paddle_on, color=p_color, scale=1.0)
        
        # Center: Logo (Optional support for portrait)
        if logo_img is not None:
             # Basic centering for portrait footer (starts at 285, height 35)
             logo_x = int((width - logo_img.width) // 2)
             logo_y = int(285 + (35 - logo_img.height) // 2)
             img.paste(logo_img, (logo_x, logo_y), logo_img)

    # --- 5. READY STATE (Lion Logo, or "Ready" text fallback) ---
    if data.manual:
        draw_manual_shot(draw, width, header_h, footer_line_y, data)
    elif data.connecting:
        # Not ready: a shot started now would run without the weight cutoff.
        msg = "Connecting..."
        w = draw.textlength(msg, value_font_med)
        draw.text(((width - w) / 2, (header_h + footer_line_y - value_font_med.size) / 2),
                  msg, fg_color, value_font_med)
    elif lion_img is not None:
        # Center the lion in the idle band between the header line and the
        # footer line, so it stays centered regardless of lion_target_h.
        band_top = header_h
        band_bottom = footer_line_y
        lion_x = (width - lion_img.width) // 2
        lion_y = int(band_top + (band_bottom - band_top - lion_img.height) // 2)
        if lion_y < band_top:
            lion_y = band_top  # don't overrun the header if the image is tall
        img.paste(lion_img, (lion_x, lion_y), lion_img)
    else:
        fmt_ready = "Ready"
        # Use main font for Ready text
        w = draw.textlength(fmt_ready, value_font_lg)
        h = value_font_lg.size + value_font_lg.size // 2
        center_x = width // 2

        draw.rectangle((center_x - w / 2 - 4, ready_y, center_x + w / 2 + 4, ready_y + h), bg_color, data.memory.color, 4)
        draw.text((center_x - w / 2, ready_y), fmt_ready, fg_color, value_font_lg)

    # --- 6. GRAPH ---
    if not data.manual and not data.connecting and data.flow_data is not None and len(data.flow_data) > 0:
        flow_rate_data = data.flow_rate_display_curve()
        
        # Determine average value: Prefer sticky frozen val, else calculate on fly (rare)
        final_avg_val = frozen_avg
        final_weight_val = frozen_weight

        if is_landscape:
            g_w, g_h = 320, 145 
            flow_image = FlowGraph(flow_rate_data, data.memory.color, width_pixels=g_w, height_pixels=g_h, avg_flow=final_avg_val, final_weight=final_weight_val).generate_graph()
            img.paste(flow_image, (0, header_h))
            
            # Draw Time Axis Labels (bottom of graph area). The graph always
            # scales the whole buffer to the full width — i.e. the entire brew
            # (the buffer is cleared at shot start) — so label it as the shot
            # timeline: 0s at the left (shot start) to the total span at the
            # right, growing dynamically as the shot runs.
            total_span = data.sample_rate * float(len(data.flow_data))
            axis_y = footer_line_y - 20
            mid_txt = "%ds" % round(total_span / 2)
            end_txt = "%ds" % math.ceil(total_span)
            draw.text((4, axis_y), "0s", fg_color, label_font_sml)
            draw.text((width / 2 - draw.textlength(mid_txt, label_font_sml) / 2, axis_y), mid_txt, fg_color, label_font_sml)
            draw.text((width - 4 - draw.textlength(end_txt, label_font_sml), axis_y), end_txt, fg_color, label_font_sml)
            
        else:
            g_w, g_h = 240, 160
            timer_y = 262
            timer_font = label_font
            
            flow_image = FlowGraph(flow_rate_data, data.memory.color, width_pixels=g_w, height_pixels=g_h, avg_flow=final_avg_val, final_weight=final_weight_val).generate_graph()
            img.paste(flow_image, (0, graph_y))
            
            total_span = data.sample_rate * float(len(data.flow_data))
            axis_y = timer_y
            end_txt = "%ds" % math.ceil(total_span)
            draw.text((4, axis_y), "0s", fg_color, label_font_sml)
            draw.text((width - 4 - draw.textlength(end_txt, label_font_sml), axis_y), end_txt, fg_color, label_font_sml)

            fmt_shot_time = "timer:{:0.1f}s".format(data.shot_time_elapsed)
            w = draw.textlength(fmt_shot_time, timer_font)
            draw.text(((width - w) / 2, timer_y), fmt_shot_time, fg_color, timer_font)

    # --- 7. TIMEOUT-STOP WARNING OVERLAY ---
    if show_warning and warning_img is not None:
        # Centre the warning icon inside the graph band.
        if is_landscape:
            graph_center_y = graph_y + (145 // 2)
        else:
            graph_center_y = graph_y + (160 // 2)
        warn_x = (width - warning_img.width) // 2
        warn_y = graph_center_y - warning_img.height // 2
        if warn_y < graph_y:
            warn_y = graph_y  # keep it below the header if the icon is tall
        img.paste(warning_img, (warn_x, warn_y), warning_img)

    # --- 7b. TARE-FAILURE INDICATOR ---
    # The hardware tare could not be confirmed for this shot (e.g. scale in
    # automatic mode, or tare dropped). The pour still proceeds on the software
    # baseline, so this is a warning, not a stop. Static (no flash) red label
    # centred just under the header; hidden on the Ready/logo screen.
    if getattr(data, 'tare_failed', False) and not data.force_ready:
        tf_msg = "TARE?"
        tf_w = draw.textlength(tf_msg, label_font)
        draw.text(((width - tf_w) / 2, header_h + 4), tf_msg, "#ff3030", label_font)

    # --- 8. VENDOR BADGE (top-left of main area, always shown) ---
    # Drawn last so it sits on top of the graph during brewing; on the ready
    # screen the lion is centered, so the top-left corner is clear.
    if not data.manual:   # the manual banner occupies that corner
        draw_vendor_badge(draw, img, (4, header_h + 4), getattr(data, 'vendor', None))

    return img