# LM-BBW — Brew-by-Weight for the La Marzocco Micra

LM-BBW adds **brew-by-weight** to the La Marzocco Linea Micra using a Bluetooth coffee scale. A small Raspberry Pi controller reads the scale over Bluetooth, displays the live shot, and acts as a proxy for the paddle switch — automatically stopping the shot when the cup reaches your target weight.

It works with **Acaia** scales (Lunar, Pyxis, Umbra), **BooKoo** scales (Ultra, Mini), and **Timemore** scales (Black Mirror), and can be adapted to almost any espresso machine + Bluetooth scale combination. Support for additional vendors can be added with a small driver module (see [Development](#development)). The Timemore driver follows the vendor spec but hasn't been verified on a real scale yet.

> **Note:** This is a hobby project — a proof of concept being beaten into shape — so there is **no support**. Contributions are welcome, but it is built around my own needs; for customization, forking and making it your own is the best path.

This project was inspired by and originally based on Marcus Sorensen's [Apollo](https://github.com/mlsorensen/apollo) project — with deep gratitude and appreciation.

## Demo

▶️ **[Watch the demo video](../doc/lm-bbw/lm-bbw.mp4)** — LM-BBW landing a shot on target.


---

## Table of contents

- [Demo](#demo)
- [Features](#features)
- [How it works](#how-it-works)
- [Hardware](#hardware)
- [Software installation](#software-installation)
- [Configuration](#configuration)
- [Web interface](#web-interface)
- [Troubleshooting](#troubleshooting)
- [Project notes](#project-notes)
- [Development](#development)
- [Credits & license](#credits--license)

---

## Features

- **Brew-by-weight** — stops the shot automatically when the scale reaches the target weight (minus a learned drip-out margin).
- **Adaptive overshoot learning** — after each good shot, the controller self-calibrates the drip-out margin so future shots land closer to target. Each memory bank learns independently.
- **Three memory banks (A / B / C)** — each with its own target, learned overshoot, custom on-screen name, and accent color.
- **Live display** — weight, target, timer, battery, and a smoothed real-time flow-rate graph on a 2" SPI screen.
- **Shot history** — an image of every completed shot is saved and browsable through a built-in web gallery.
- **Multi-vendor scales** — works with Acaia (Lunar / Pyxis / Umbra), BooKoo (Ultra / Mini), and Timemore (Black Mirror); each brand has its own driver behind a common interface.
- **Scan & select** — a Bluetooth setup page scans for nearby scales and lets you pin a specific one; once pinned, only that scale is used and others are ignored. Unrecognized devices can be picked by address and assigned a brand.
- **Web configuration** — change settings from a browser; no SSH required.
- **Auto-connect / auto-sleep** — reconnects to the last known (or pinned) scale and idles gracefully (especially handy with the display-less Umbra).
- **Safety first** — paddle watchdog, emergency stop if the scale drops mid-shot, and a 60-second hard timeout on every shot, with or without the scale.
- **Honest ready screen** — shows `Connecting...` until the scale has sent its first weight. A shot started before then runs in manual mode: no weight cutoff, stop it with the paddle. The screen then shows a `MANUAL MODE` banner and a large shot timer, even with no scale connected, and keeps the final time up for 20 seconds.
- **Portrait or landscape** display orientation; supports the WaveShare 2.0" and 2.4" modules.

---

## How it works

The controller runs as a single main process (with background threads for the paddle watchdog, Bluetooth scanning, the scale connection, and a BLE command worker) plus a separate display process fed over a queue. It reads the paddle position, drives a relay that proxies the paddle circuit, streams weight from the scale, and decides when to cut the shot.

A shot is stopped by weight only if the scale was **ready** (connected and sending weights) when the paddle closed:

| Scale when the shot starts | Mode | What stops the shot |
|---|---|---|
| Ready | By weight | Target weight, paddle, the 60 s limit, or losing the scale |
| Off, or still `Connecting...` | Manual, to the end | Paddle or the 60 s limit |

The 60 s limit applies to anything run with the paddle, including flushes and backflushing. It is `SHOT_TIMEOUT_SECONDS` in `lm-bbw.py`.

Button presses arrive as gpiozero edge callbacks, which all share **one** dispatch thread — so a handler that blocks would kill every button at once. Nothing that can block runs there: BLE writes (the tare) are handed to the command worker, and every callback logs its entry and exit so a press that does nothing still leaves a trace.

For a detailed breakdown of the processes, the shot lifecycle, the display state machine, and the configuration flow, see [**LM-BBW_Architecture.md**](../doc/lm-bbw/LM-BBW_Architecture.md).

---

## Hardware

### Bill of materials

> External links may not age well.

- Raspberry Pi Zero 2 W with soldered header (a Pi 3/4/5 also works)
- 5 V relay with 3.3 V-compatible logic control
- 5 V 2 A power supply
- 2.1 mm barrel-jack connector / wiring harness
- 2 × pushbutton switches
- 1 × toggle switch
- 1 × up/down rocker switch (or two more pushbuttons)
- 2" WaveShare 240×320 SPI display (or compatible)
- Screws: M2.0 / M2.5 4 mm, or #3-24 in 1/4", depending on your printer tolerances
- 24 AWG silicone hook-up wire
- Soldering tool and/or 2.54 mm crimping set
- 3D-printed enclosure, or your own alternative

### Controller

A Raspberry Pi was chosen so existing Python libraries can be reused without porting to a microcontroller. It also leaves plenty of room to expand functionality. I run the Lite Raspberry Pi OS image since no desktop GUI is needed. In my build I moved from a Pi Zero 2 W to a Pi 5 (overkill, underclocked to 1600 MHz) purely for smoother frame rates — a Pi 3 or 4 would be fine.

### Display

The software supports either the [WaveShare 2.0" display](https://www.waveshare.com/2inch-lcd-module.htm) or the [2.4" display](https://www.waveshare.com/2.4inch-lcd-module.htm). The 2.4" has worse viewing angles and is less sharp, and `display_size` must be updated in `main()`. **For compatibility with the included enclosure, use the 2" display.**

### Relay

There is no single specific relay. Any 5 V Arduino/Pi/ESP32-style relay should work — it will have common/NC/NO terminals on the load side and 5 V/GND/control on the logic side.

### Buttons

I use momentary pushbuttons for tare and memory, a toggle switch for "scale connect", and an up/down rocker for adjusting the target. The rocker behaves as two momentary switches sharing a common ground, so two separate buttons work equally well.

For the included enclosure, buttons should be 12 mm, and the rocker should be rectangular fitting a 19 mm × 13 mm opening. Rocker-switch quality varied a lot — some bounced badly — so I tried several and settled on the `MXU1-2-123`.

| Button | Function |
|--------|----------|
| Tare | Short press: tare the scale. Long press (5 s): restart the lm-bbw service |
| Memory | Rotate through memory banks A / B / C |
| Scale Connect | Connect / disconnect the scale |
| Target Inc | Short press: +0.1 g. Hold: up in whole grams |
| Target Dec | Short press: −0.1 g. Hold: down in whole grams |
| Paddle | Start / stop the shot |

### Wiring

![Wiring diagram](../doc/lm-bbw/wiring_diagram.png)

I crimped standard Dupont 2.54 mm connectors for easy wiring to the Pi header. To simplify power and control between the Micra and the controller, I built a custom harness that keeps the relay/switch ground and power inside the Micra, leaving just 4 pins back to the controller (5 V, GND, and one wire per IO).

![Internal harness](../doc/lm-bbw/internal_harness.jpg)

The Micra paddle is reached by removing the four screws above the group head, exposing a bundle with black and white wires on bullet connectors. Insert the relay and Pi into this circuit to read the paddle state and control the machine.

![Paddle connectors](../doc/lm-bbw/paddle_connectors.jpeg)

### Enclosure

The enclosure STL is [here](../doc/lm-bbw/LM-top-full.stl). It may need fine-tuning for your printer's tolerances.

For smaller 3D printers you can use the 2-piece design:

[Enclosure part 1](../doc/lm-bbw/LM-top-small.stl)

[Enclosure part 2](../doc/lm-bbw/LM-top-big-square.stl)

[Enclosure part 2 - another option](../doc/lm-bbw/LM-top-big-round.stl)

The display mounts with four screws, alongside the buttons.

![Top cover with wiring](../doc/lm-bbw/lm-bbw-top-cover-wiring.png)

![Top cover mounted](../doc/lm-bbw/lm-bbw-gray-top.png)

---

## Software installation

Assumes a Raspberry Pi Debian OS is already installed. **Debian 13 (or newer), flashed with Raspberry Pi Imager, is recommended.**

### 1. Enable SPI and configure the Pi

Enable the SPI bus that drives the display:

```bash
sudo raspi-config
```

Choose **Interfacing Options → SPI → Yes**.

Free GPU memory for system use by setting it to 16 MB:

```bash
sudo nano /boot/firmware/config.txt
```

Add or modify the following line at the bottom (ideally under `[all]`):

```ini
gpu_mem=16
```

Disable the login UI:

```bash
sudo raspi-config
```

Under **System Options → Boot / Auto Login**, choose **Console**.

Reboot if you have not already:

```bash
sudo reboot
```

### 2. Install dependencies

```bash
sudo apt install -y git python3-pip python3-pandas python3-pil \
    python3-numpy python3-spidev python3-gpiozero python3-rpi.gpio libglib2.0-dev
sudo pip3 install simplepyble --break-system-packages
```

The Pi has no battery-backed clock. Without `fake-hwclock` it boots believing it
is still the moment of the previous shutdown, then jumps forward by however long
it was switched off as soon as NTP answers — which makes every log from that
boot read as if it happened hours ago. `deploy.sh --install` installs it for you;
to do it by hand:

```bash
sudo apt install -y fake-hwclock
sudo systemctl enable fake-hwclock
sudo fake-hwclock save
```

### 3. Install and start the service

LM-BBW lives in the [coffee-by-weight](https://github.com/george-ags/coffee-by-weight) monorepo, which also contains the shared `common/` package (scale drivers, display drivers) and other apps. The `deploy.sh` script assembles everything into `/opt/lm-bbw`:

```bash
git clone https://github.com/george-ags/coffee-by-weight.git
cd coffee-by-weight
./deploy.sh lm-bbw --install
```

`--install` copies the code (the `lm-bbw/` app plus `common/`) to `/opt/lm-bbw`, installs the systemd unit and the default env file, sets up the `brew-bw.local` name (see [Web interface](#web-interface)), and enables + starts the service. It is only needed the first time.

By default the software scans for any supported scale nearby and connects to the first one found, then remembers its address and reconnects on subsequent starts. To force a specific scale (recommended when more than one is in range), use the Bluetooth setup page — see [Web interface](#web-interface).

To update an existing install, pull and redeploy:

```bash
git pull && ./deploy.sh lm-bbw
```

### 4. Optional: scheduled maintenance

Two helper scripts in `lm-bbw/bin/` run from root's crontab. Neither is set up by `deploy.sh`.

- `cleanup_old_files.sh`: weekly, moves shot images older than 7 days to `web/archive` and **deletes** those older than 60 days.
- `restore-wifi.sh`: at boot and daily, restores a missing or empty Wi-Fi profile from a backup and reconnects. It expects a NetworkManager connection named `home-wifi`.

Copy the scripts to where the crontab expects them:

```bash
mkdir -p /home/pi/bin/logs
cp lm-bbw/bin/cleanup_old_files.sh lm-bbw/bin/restore-wifi.sh /home/pi/bin/
sudo mkdir -p /opt/lm-bbw/web/archive      # must exist before the first cleanup
```

For the Wi-Fi script, back up the profile while it is working:

```bash
sudo cp /etc/NetworkManager/system-connections/home-wifi.nmconnection /root/
```

Then run `sudo crontab -e` and add the entries you want from [`bin/crontab.txt`](./bin/crontab.txt). Wi-Fi recovery logs to the journal: `journalctl -t wifi-restore`.

---

## Configuration

Settings are environment variables read at startup from `/etc/default/lm-bbw.env` (the repo copy is `lm-bbw/service/lm-bbw.env`). Edit them either by hand or, more easily, through the [web interface](#web-interface). Either way, the service must restart for changes to take effect — the web UI does this automatically.

The defaults below apply when a variable is not set at all. The shipped env file sets most of them, some to different values (for example `REFRESH_RATE=0.3` and `READY_SCREEN_TIMEOUT=60`), so a fresh install starts with the env file's values.

| Variable | Default | Description |
|----------|---------|-------------|
| `LOGLEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, …) |
| `LOGFILE` | `/var/log/lm-bbw.log` | Log file, rotated daily. Not on the web page by default; add it to the env file by hand |
| `DISPLAY_ORIENTATION` | `landscape` | Screen orientation: `landscape` or `portrait` |
| `DISPLAY_BRIGHTNESS` | `100` | Backlight brightness, percent |
| `REFRESH_RATE` | `0.1` | Main-loop interval in seconds: weight sampling, flow-rate calculation, graph buffer and the target cutoff. Does **not** set the on-screen timer rate (see `TIMER_TICK_SECONDS`) and has no effect on button responsiveness, which is interrupt-driven |
| `GRAPH_HISTORY_SECONDS` | `60` | Seconds of flow history kept for the graph. Values below 65 are raised to 65, so a full-length shot always fits |
| `GRAPH_MAX_VALUE` | `4` | Top of the graph's y-axis, in g/s |
| `GRAPH_MAX_DENSITY_THRESHOLD` | `6` | Above this max value, only even gridlines are labelled |
| `FLOW_SMOOTHING_MODE` | `causal` | How raw flow samples become the drawn curve: `causal` (append-only — a drawn point never moves again) or `centered` (the old rolling mean, which redraws the curve every frame) |
| `FLOW_SMOOTHING_SECONDS` | `3.0` | `causal` mode only: seconds of flow history averaged into each point. The line trails the truth by about half this |
| `FLOW_SMOOTHING_FACTOR` | `1 / REFRESH_RATE` | `centered` mode only: window size, in samples, of the centered moving average applied to the flow line |
| `DRIP_OUT_WINDOW` | `3.5` | Seconds after the shot stops during which weight/graph keep updating for drip-out |
| `READY_SCREEN_TIMEOUT` | `180` | Idle seconds after which the screen reverts to the logo/ready view (stays connected) |
| `IDLE_TIMEOUT` | `300` | Idle seconds before full sleep: disconnect the scale and turn the screen off |
| `SLEEP_PAUSE` | `360` | Seconds to pause Bluetooth scanning after sleeping (lets the scale power off) |
| `ACTIVITY_WEIGHT_THRESHOLD` | `0.3` | Weight change (g) that counts as user activity for the idle timers |
| `OFF_TARGET_REJECT_GRAMS` | `1.0` | A finished shot this far off target (either way) is not saved and not used for overshoot learning; `0` accepts every shot |
| `TARE_VERIFY_TIMEOUT` | `2.0` | Seconds to wait for the hardware tare to zero the scale before showing `TARE?` |
| `TARE_CONFIRM_EPSILON` | `0.8` | Reading (g) at or below which the scale counts as zeroed when that window closes |
| `TARE_STEP_MIN` | `3.0` | Sudden weight drop (g) taken as the hardware tare landing |
| `MEMORY_A_NAME` / `B` / `C` | *(blank)* | Optional label shown instead of `TARGET A/B/C` (e.g. `Espresso`) |
| `MEMORY_A_COLOR` / `B` / `C` | `#ff0000` / `#00ff00` / `#0000ff` | Accent color per memory bank (the shipped env file overrides all three) |
| `TIMER_TICK_SECONDS` | `0.1` | How often the on-screen brew timer redraws during a shot, independent of `REFRESH_RATE`; `0` disables |
| `LOOP_HEARTBEAT_SECONDS` | `60` | How often the main loop checks whether to log an `Alive:` line (INFO once, then only on change; repeats at DEBUG); `0` disables |
| `BUTTON_SLOW_WARN_SECONDS` | `0.5` | Warn when a button handler takes longer than this (it delays every other button) |
| `BLE_CMD_SLOW_WARN_SECONDS` | `2.0` | Warn when a BLE command (tare) takes longer than this |
| `BLE_CMD_QUEUE_DEPTH` | `4` | BLE commands allowed to queue behind a stuck one before further ones are dropped |
| `STUCK_BUTTON_WARN_SECONDS` | `10` | Warn when a button line keeps reading *pressed* for this long — the line is stuck low and no further presses can fire on that pin |

> Keep `READY_SCREEN_TIMEOUT` ≤ `IDLE_TIMEOUT` so the ready screen appears before the system fully sleeps.

---

## Web interface

The controller serves a small web app on **port 80** at **`http://brew-bw.local/`** (or `http://<pi-address>/`):

- **Shot history** — a gallery of saved shot images, newest first.
- **Bluetooth scale setup** — the 📶 icon opens `/scan`. It shows the currently connected scale, lets you scan for nearby scales, and pin a specific one to use (others are then ignored). A scale that's already connected appears separately (it stops advertising once connected, so it won't show in the scan list), and unrecognized devices can be selected by address with a brand chosen from a dropdown.
- **Configuration editor** — the gear icon (⚙️) opens `/config`, where the settings
in the table above can be edited. Saving writes the env file and restarts the service automatically.

**The `brew-bw.local` name.** `deploy.sh lm-bbw --install` installs a small
companion service, `lm-bbw-mdns`, that publishes `brew-bw.local` through avahi
in addition to the Pi's own `<hostname>.local`. The hostname is left alone, so
SSH and anything else that uses it keep working. The service follows IP changes
(DHCP, Wi-Fi ↔ Ethernet). To use a different name, edit `MDNS_ALIAS` in
`/etc/systemd/system/lm-bbw-mdns.service`, then run
`sudo systemctl daemon-reload && sudo systemctl restart lm-bbw-mdns`. On an
existing install, re-run `./deploy.sh lm-bbw --install` once to add it; your env
file is left as it is.

If the name doesn't resolve:

```bash
systemctl status lm-bbw-mdns            # should say "Publishing brew-bw.local -> <ip>"
avahi-resolve -n brew-bw.local          # resolve from the Pi itself
```

`.local` names work on macOS, iOS, Linux, Windows 10+ and recent Android. Some
mesh or guest Wi-Fi networks block mDNS; in that case use the IP address.

---

## Troubleshooting

### Service fails to start — check Bluetooth

Confirm the adapter is found and powered on:

```bash
bluetoothctl show
```

You should see `Powered: yes`. If not, work through the steps below.

### Force the Bluetooth adapter on

Linux remembers a previous "blocked" state across reboots; clear it and force the adapter on:

```bash
sudo rfkill unblock all
sudo systemctl enable bluetooth
sudo systemctl start bluetooth
sudo bluetoothctl power on
```

Add a boot rule that forces power on as soon as the chip wakes up:

```bash
sudo nano /etc/udev/rules.d/10-local.rules
```

Add this exact line:

```
ACTION=="add", KERNEL=="hci0", RUN+="/usr/bin/bluetoothctl power on"
```

Save, exit, and reboot:

```bash
sudo reboot
```

Wait ~30 seconds, then verify again with `bluetoothctl show` (expect `Powered: yes`).

If it still says `Powered: no`, the Pi's UART driver is likely failing to load. Check the hardware-attach service:

```bash
sudo systemctl status hciuart
```

### Scanning stops working / scale won't connect

If the logs fill with `org.bluez` errors (e.g. `Path /org/bluez/... does not contain interface org.bluez.Adapter1`) and `bluetoothctl show` reports `Powered: no`, the Bluetooth controller has dropped. Bring it back up:

```bash
sudo systemctl stop lm-bbw
sudo rfkill unblock all
sudo hciconfig hci0 up 2>/dev/null || sudo systemctl restart bluetooth
sleep 3
bluetoothctl power on
bluetoothctl show | grep Powered     # expect: Powered: yes
sudo systemctl start lm-bbw
```

Having several scales (or other BLE devices) powered on at once increases connect/scan churn; pinning one scale on the setup page makes startup more predictable.

### A shot didn't stop at the target weight

Check which mode it ran in:

```bash
sudo journalctl -u lm-bbw | grep -E "Shot Started|Skipping Tare|ready: first weight|timeout"
```

* `MANUAL Mode` → the scale wasn't ready when the paddle closed. `Scale Not Connected` means there was no link; `Connected But Not Ready` means no weight had arrived yet. Wait for `Connecting...` to clear before starting.
* `GRAVIMETRIC Mode` followed by the 60 s timeout → the weight never reached the target. Check the target, and that the cup was on the scale.

A `Button line 'paddle' has read PRESSED` warning is normal here: the paddle stays closed for the whole shot.

### Buttons stop responding (screen and scale still live)

gpiozero dispatches every button's callback from one shared thread, so a single
handler that blocks kills *all* the buttons at once. The tell-tale sign is that
polled inputs keep working while callback-driven ones do not: the paddle still
starts a shot and the scale-connect switch is still honoured, but tare, memory
and the ± target buttons do nothing.

Every callback now logs on the way in and on the way out, so the journal says
exactly what happened:

```bash
sudo journalctl -u lm-bbw | grep button
```

* `button memory` with no matching `button memory done` → that handler hung, and
  it is what took the other buttons down with it.
* No `button …` line at all when you press → the edge never reached gpiozero
  (wiring, or the pin was never claimed); restart the service.
* `SLOW, this blocks every other button` → the handler returned, but took long
  enough to delay everything else.

BLE writes (the tare) run on a separate worker thread precisely so they can
never be the handler that hangs; look for `BLE command 'tare' took …` warnings.

### Reading a journal from a boot with no network

Check for a clock jump before trusting any timestamp:

```bash
sudo journalctl | grep -E "System time advanced|Initial clock synchronization"
```

If `Initial clock synchronization` lands hours after the boot, every entry
before it is stamped with the *previous* shutdown's time, and the boot is not
where the timestamps say it is. The `Alive:` lines from the main loop are the
easiest way to tell a genuinely idle stretch from a hung one. At INFO they
appear only when the reported state changes; with `LOGLEVEL=DEBUG` the log file
has one every `LOOP_HEARTBEAT_SECONDS` regardless of what the clock says.

---

## Project notes

### Umbra support

The Acaia Umbra is very similar to the Lunar but has no display or onboard controls, which makes it ideal for integrations — it's cheaper, there are no controls to bump, and the blank slab looks clean. It also has a sleep mode, so LM-BBW can connect only when needed and let the scale sleep when disconnected; you rarely need to touch it except to charge or clean.

To support this, the former "target lock" toggle was repurposed as a **scale connect** button (I never used the lock in over a year). Engaged, it connects to the scale and turns the screen on; disengaged, it disconnects and turns the screen off (a shot pulled this way still lights the screen, in manual mode). For a regular Lunar, just leave the toggle engaged and continue powering the scale on/off as before.

---

## Development

A high-level architecture overview — processes, threads, the shot lifecycle, the display state machine, and the configuration flow — is in [LM-BBW_Architecture.md](../doc/lm-bbw/LM-BBW_Architecture.md).

### ControlManager (`app/control.py`)

Owns the physical devices: defines the buttons, holds state (targets, memory banks, relay), runs the paddle watchdog, and maintains scale connectivity.

Two rules hold the button path together. Every callback is wrapped by `_button_event()`, which logs entry and exit, flags handlers slower than `BUTTON_SLOW_WARN_SECONDS`, and swallows exceptions so a bad handler can't kill gpiozero's shared dispatch thread. And no callback may block: anything that talks to the scale goes through `_submit_ble()` onto the BLE command worker, whose queue is bounded so a stuck command is dropped with a warning rather than piling up.

### Display (`app/display.py`)

Defines how the screen is drawn, updates the physical display, and saves images of finished shots. It runs in a separate process so rendering never blocks control or Bluetooth logic — the main loop pushes the latest data onto a queue, which the display process drains each refresh.

The brew timer is drawn to 0.1 s, but frames only arrive at `REFRESH_RATE`. So while a shot is pouring the display ticks on its own: if no frame arrives within `TIMER_TICK_SECONDS` it redraws the last one with the elapsed time advanced from a monotonic anchor. Ticks are inert — a shallow copy with only the timer changed and the image-save flag cleared — so sampling, smoothing and the graph stay entirely on `REFRESH_RATE`. If a panel can't render that fast it simply draws as fast as it can (no busy-spin), and each shot logs one `Shot render:` line with the average and worst frame time so you can tell which case you are in. Graph rendering uses simple lines (a deliberate choice after matplotlib proved too CPU-heavy and other libraries had their own drawbacks).

Each frame carries the time it was measured, so the timer doesn't lag by the time spent in the queue. Manual shots get their own screen (`draw_manual_shot()`) and no flow graph: the scale can join partway through, so the graph's time axis wouldn't match the timer.

**Flow curve (`FLOW_SMOOTHING_MODE`).** In the default `causal` mode each point is the mean of the last `FLOW_SMOOTHING_SECONDS` of samples *ending at that point*. Nothing looks forward, so a point that has been drawn keeps its height for the rest of the shot and only the newest point is ever decided. The curve is rebuilt from scratch every frame, but since no point depends on a later sample the prefix comes out identical each time — which is why no state has to cross into the display process. The window grows into place at the start, so the line begins at the origin rather than appearing a window late.

The price of never redrawing is lag: a trailing mean sits about half a window behind the truth. That trade is unavoidable, not an implementation detail. A single raw sample is far too noisy to draw as-is — at `REFRESH_RATE=0.3` with a 0.1 g scale, one quantisation step is 0.33 g/s, so the raw curve hashes by a third of a gram per second even while the flow is perfectly steady (≈14 px on the landscape graph). Averaging is what removes it, and a causal filter can only average backwards. At the default 3 s that hash drops to ≈3 px for ≈1.5 s of lag on a 25–30 s shot.

`FLOW_SMOOTHING_MODE=centered` restores the previous behaviour: a mean taken from both sides of each point, `FLOW_SMOOTHING_FACTOR` wide. No lag, but every new sample re-averages its neighbours, so the already-drawn curve shifts under itself frame after frame.

### Button lines

gpiozero only fires on the falling edge, so a line that goes low and *stays* low (sticky switch, moisture bridging the contacts, a damaged input) produces exactly one press event and then nothing — the button looks dead while every other pin keeps working, and the log says nothing at all. `_button_health_loop()` in `app/control.py` polls the raw level of the buttons and the paddle and logs one warning naming any line that has read pressed for longer than `STUCK_BUTTON_WARN_SECONDS`, plus one line when it releases. While a line is latched the `Alive:` heartbeat carries `STUCK BUTTON LINES: <name>`. Startup logs all levels once (`Button lines at startup: ...`). The paddle triggers this warning on every shot longer than the threshold, which is harmless.

### Main loop (`lm-bbw.py`)

Sets up the Display and ControlManager, then orchestrates data collection, the target-weight cutoff, overshoot learning, and state updates.

### Scale drivers (`common/scales.py`, `common/scale_acaia.py`, `common/scale_bookoo.py`, `common/scale_timemore.py`)

These live in the repo's shared `common/` package (used by the Raspberry Pi apps; the ESP32 grinder has its own C++ driver). Each vendor has its own driver exposing a common interface (`connect`, `disconnect`, `tare`, and `mac` / `connected` / `ready` / `weight` / `battery` / `units`). `scales.py` is the vendor-neutral layer: a combined scanner that tags each device with its brand, a factory, and a `Scale` wrapper that delegates to the right backend and can switch vendors in place. To add a new vendor, write a driver with the same interface and register its advertised-name prefix and constructor in `scales.py`. `connected` means the Bluetooth link is up; `ready` means a real weight has also arrived on this connection, and is what decides whether a shot can stop by weight. Drivers must clear `ready` and `weight` on every new connection. Two more conventions every driver follows: `connect()` mints a **fresh** stop event per connection session and passes it to the connect/heartbeat threads, so a thread left over from a previous session sees its own (already set) event and exits rather than adopting the new connection; and `_write_sync()` holds a per-scale write lock, because simplepyble calls into BlueZ and is not safe to enter concurrently. All BLE scans are serialized through a single lock in `common/ble.py` so the adapter is never scanned by two code paths at once.

---

## Credits & license

>Inspired by and originally based on [Apollo](https://github.com/mlsorensen/apollo) by Marcus Sorensen.

>This is a personal hobby project provided as-is, without warranty. 

>Licensed under the [GNU GPL v3](../LICENSE).

>If you are a commercial organization and want to use this project please contact me.