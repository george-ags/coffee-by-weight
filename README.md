# coffee-by-weight

Weight-based coffee automation with Bluetooth scales (Acaia, BooKoo and Timemore). One repo, two controllers:

| App | Runs on | Controls |
|-----|---------|----------|
| [LM-BBW](./lm-bbw/README.md) | Raspberry Pi (Python) | La Marzocco Linea Micra: stops the shot at the target weight |
| [GRIND-BW](./grind-bw/esp32/README.md) | ESP32-S3 touch display (C++) | Eureka Mignon grinder: stops at the target dose |

## Apps

### ☕ [LM-BBW — Brew-by-Weight](./lm-bbw/README.md)

Adds brew-by-weight to the La Marzocco Linea Micra: reads a Bluetooth scale, shows the live shot on a 2" display, and proxies the paddle switch to stop the shot at the target weight. Adaptive overshoot learning, memory banks, shot-history web gallery, web configuration, and a Bluetooth scale setup page. When the scale isn't ready, it says so on screen and runs the shot in manual mode with a timer. See the [full LM-BBW README](./lm-bbw/README.md) and the [architecture overview](./doc/lm-bbw/LM-BBW_Architecture.md).

▶️ **[Watch the demo](./doc/lm-bbw/lm-bbw.mp4)** — LM-BBW landing a shot on target.

### ⚙️ [GRIND-BW — Grind-by-Weight](./grind-bw/esp32/README.md)

Grind-by-weight controller for a Eureka Mignon, built on a Waveshare ESP32-S3 board with a 1.64" touch screen. Grinds to a target dose from a Bluetooth scale (precise pulses, or a single self-learning run) or for a fixed time without one. Still in development, but working end to end. See the [full GRIND-BW README](./grind-bw/esp32/README.md) for wiring, flashing and tuning, and the [architecture overview](./doc/grind-bw/GRIND-BW_Architecture.md).

## Repository layout

```
coffee-by-weight/
├── common/            Python package for Raspberry Pi apps: scale drivers (Acaia, BooKoo,
│                      Timemore), vendor-neutral Scale interface, BLE scan lock, WaveShare
│                      LCD drivers, fonts, images
├── doc/
│   ├── lm-bbw/        LM-BBW docs: architecture, wiring photos, enclosure STLs, demo video
│   ├── grind-bw/      GRIND-BW docs: architecture
│   └── BT_Scales/     Bluetooth scale protocol specs (Acaia, BooKoo Ultra/Mini, Timemore)
├── lm-bbw/            espresso controller: entry point, app modules, service files, web assets
├── grind-bw/esp32/    grinder controller: ESP32-S3 firmware (PlatformIO), wiring, printable mount
└── deploy.sh          assembles and deploys LM-BBW to /opt/lm-bbw on a Pi
```

In the repo, `common/` sits beside the apps; at deploy time it is copied inside the app's directory on the Pi (`/opt/lm-bbw/common/`) so imports resolve from the service working directory. GRIND-BW doesn't use it: the firmware has its own C++ scale driver in `grind-bw/esp32/firmware/lib/scale/`, so a protocol fix has to be made in both places.

## Supported scales

Acaia (Lunar, Pyxis, Umbra), BooKoo (Ultra, Mini) and Timemore (Black Mirror), behind one common interface. The Timemore drivers follow the vendor spec but haven't been verified on a real scale yet.

For LM-BBW, new vendors can be added with a small driver module registered in `common/scales.py`; the protocol references collected under [`doc/BT_Scales/`](./doc/BT_Scales/) document the Acaia, BooKoo and Timemore wire protocols.

A Python driver owns its own BLE session: `connect()` mints a fresh stop event, so threads left from a previous session exit instead of adopting the new connection, and every `write_command()` goes through a per-scale lock. Callers must never issue a BLE write from a GPIO callback — see the [LM-BBW architecture doc](./doc/lm-bbw/LM-BBW_Architecture.md).

## Installing

### LM-BBW (Raspberry Pi)

On the target Pi, from a checkout of this repo:

```bash
git clone https://github.com/george-ags/coffee-by-weight.git
cd coffee-by-weight
./deploy.sh lm-bbw --install     # first time: copies code, installs systemd unit + env
./deploy.sh lm-bbw               # afterwards: update + restart
```

`--install` also installs and enables `fake-hwclock`. The Pi has no RTC, so without it a boot starts on the previous shutdown's timestamp and then jumps forward when NTP first answers — which makes journals from that boot read as if they happened hours earlier.

Do the Pi setup first (SPI, dependencies, wiring): see the [LM-BBW README](./lm-bbw/README.md#software-installation).

### GRIND-BW (ESP32-S3)

Built and flashed over USB with PlatformIO from your computer, not with `deploy.sh`:

```bash
cd grind-bw/esp32
./build.sh
```

See the [GRIND-BW README](./grind-bw/esp32/README.md#firmware) for details.

> **Note:** This is a hobby project — provided as-is, with **no support**. Contributions are welcome, but it is built around my own needs; for customization, forking and making it your own is the best path.

## Credits & license

> Licensed under the [GNU GPL v3](./LICENSE).

> LM-BBW was inspired by and originally based on [Apollo](https://github.com/mlsorensen/apollo) by Marcus Sorensen.

> BooKoo scale support is based on BooKoo's published protocol specs in [BooKoo team's GitHub](https://github.com/BooKooCode/OpenSource)

> The WaveShare LCD drivers (`common/lcd/`) are by the WaveShare team and retain their original MIT license.

> If you are a commercial organization and want to use this project please contact me