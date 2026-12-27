# LM-BBW — Architecture & Flow

Diagrams describing how the brew-by-weight controller is structured and how a shot flows through it. All diagrams are [Mermaid](https://mermaid.js.org/) and render directly on GitHub.

---

## 1. Components, processes & threads

The system is one **main process** (with several background threads) plus a separate **display process**, communicating over a `multiprocessing.Queue`. The display is isolated in its own process so frame rendering and SPI writes never block control or Bluetooth logic.

```mermaid
flowchart TB
    subgraph HW["Hardware"]
        SCALE["Acaia (Lunar/Pyxis/Umbra),<br/>BooKoo (Ultra/Mini) or<br/>Timemore (Black Mirror) — Bluetooth LE"]
        PADDLE["Micra paddle switch<br/>GPIO 20"]
        BTNS["Buttons: tare, memory, connect,<br/>target up / down (GPIO)"]
        RELAY["Relay -> Micra brew circuit<br/>GPIO 26"]
        LCD["WaveShare 2in LCD<br/>(SPI)"]
    end

    subgraph MAIN["Main process — lm-bbw.py"]
        LOOP["Main loop<br/>REFRESH_RATE (0.3 s shipped)<br/>logs Alive: heartbeat"]
        OVER["Overshoot learner<br/>ThreadPoolExecutor (1 worker)"]

        subgraph CM["ControlManager — control.py"]
            WD["Watchdog thread<br/>paddle start / stop + safety latch"]
            SCAN["BLE scan thread<br/>find + classify scale"]
            CB["gpiozero button callbacks<br/>ONE shared dispatch thread<br/>traced, never blocks"]
            BLEW["BLE command worker<br/>tare off the callback thread"]
        end

        subgraph SC["Scale wrapper — scales.py"]
            DRV["Active driver: scale_acaia /<br/>scale_bookoo / scale_timemore"]
            CONN["connect thread"]
            HB["heartbeat / watchdog thread<br/>bound to one connection session"]
            NOTIF["BLE notify handler<br/>weight / battery"]
        end

        WEB["WebServer thread<br/>:80 — gallery + /config + /scan"]
    end

    subgraph DISP["Display process — display.py"]
        DLOOP["Render loop<br/>drain queue -> newest frame<br/>render-gated (skip idle dupes)<br/>self-ticks timer at TIMER_TICK_SECONDS"]
    end

    QUEUE(["DisplayData queue"])

    SCALE <-->|"BLE connect"| CONN
    SCALE -->|"weight notifications"| NOTIF
    HB -->|"heartbeat keepalive"| SCALE
    PADDLE --> WD
    PADDLE --> CB
    BTNS --> CB
    CB -->|"relay on/off"| RELAY
    CB -->|"tare request"| BLEW
    BLEW -->|"BLE write"| SCALE
    WD -->|"relay on/off"| RELAY
    NOTIF -.->|"latest weight"| LOOP
    SCAN -.->|"MAC handoff"| LOOP
    LOOP -->|"DisplayData"| QUEUE
    QUEUE --> DLOOP
    DLOOP -->|"frame over SPI"| LCD
    LOOP --> OVER
```

**Thread/process legend**

- **Main loop** orchestrates everything at `REFRESH_RATE` (code default 0.1 s; the shipped env file uses 0.3 s): checks sleep, keeps the scale connected, enforces the 60 s limit, evaluates the target cutoff, and pushes a `DisplayData` snapshot onto the queue. Every `LOOP_HEARTBEAT_SECONDS` it produces an `Alive:` line with the achieved loop rate, logged at INFO when something changed and at DEBUG otherwise.
- **Watchdog thread** polls the paddle to start/stop shots and enforces the debounce + release latch (the emergency stop path).
- **BLE scan thread** searches for a supported scale, classifies it by vendor, and hands it to the main thread to connect. Every BLE scan (discovery, the web scan, and each driver's connect-scan) is serialized through one lock in `common/ble.py` so the adapter is never scanned by two paths at once.
- **Button callbacks** all arrive on **one** gpiozero dispatch thread, so a handler that blocks takes every button down with it while polled inputs (the paddle watchdog, the scale-connect switch) keep working. Each callback is wrapped to log its entry and exit, flag slow handlers, and contain exceptions.
- **BLE command worker** runs anything that writes to the scale (currently the tare), because a `write_command()` can block inside BlueZ for an unbounded time and must never do so on the callback thread. Its queue is bounded: if a command is stuck, further ones are dropped with a warning instead of queueing.
- **Scale wrapper** (`scales.py`) holds the active vendor driver (`scale_acaia`, `scale_bookoo` or `scale_timemore`) behind a common interface; the driver's connect / heartbeat / notify threads update `weight`/`battery` asynchronously. `connected` means the link is up; `ready` means a real weight has also arrived since. Both `ready` and the old weight are cleared on each new connection. Each connection is a **session**: `connect()` mints a fresh stop event and passes it to those threads, so a thread left over from a previous session exits instead of adopting the new connection, and all writes are serialized by a per-scale lock.
- **Display process** is fully separate; it drains the queue to the latest frame and only redraws when the picture actually changes.

---

## 2. Shot lifecycle

A shot's mode is decided once, just before the relay turns on, and never changes during the shot. It runs **by weight** only if the scale was `ready`: connected, with a real weight received on this connection. Otherwise it is **manual** to the end, even if the scale becomes ready partway through, because with no starting weight the cup would be counted as coffee.

```mermaid
flowchart TD
    A["Paddle closed"] --> B{"already running, or paddle<br/>not released since auto-stop?"}
    B -->|"yes"| X["ignored"]
    B -->|"no"| R{"scale ready?"}
    R -->|"yes"| C["BY WEIGHT<br/>current weight = zero<br/>relay ON, start timer, tare"]
    R -->|"no"| M["MANUAL<br/>relay ON, start timer<br/>MANUAL MODE screen"]

    C --> D{"while pouring"}
    M --> N{"while pouring"}

    D -->|"weight > target - overshoot"| I["relay OFF"]
    D -->|"paddle open (~160 ms)"| P["relay OFF<br/>no learning, no saved image"]
    D -->|"60 s"| H["relay OFF, warning icon<br/>no learning, no saved image"]
    D -->|"scale lost"| O["EMERGENCY STOP<br/>relay OFF"]

    N -->|"paddle open (~160 ms)"| Q["relay OFF<br/>final time shown for 20 s"]
    N -->|"60 s"| Q

    I --> J{"at least 10 s long?"}
    J -->|"no"| K["no learning, no saved image"]
    J -->|"yes"| L["wait for drip-out"]
    L --> T{"within 1 g of target?"}
    T -->|"no"| K
    T -->|"yes"| U["update overshoot<br/>save shot image"]
```

**Key rules and thresholds** (in `lm-bbw.py` / `control.py`):

- `shot_has_baseline` holds the mode. It is set under the relay lock before the relay turns on, so the main loop never sees a running shot with the previous shot's mode.
- `target_minus_overshoot()` — cut point = target minus the learned drip-out margin. It is not checked in the first 1.5 s.
- `SHOT_TIMEOUT_SECONDS = 60` — hard limit on **every** shot (`check_shot_timeout()`), checked before the weight cutoff and whether or not a scale is connected.
- `MIN_GOOD_SHOT_DURATION = 10` — shorter shots don't update the learned overshoot.
- `OFF_TARGET_REJECT_GRAMS` (default 1.0) — shots this far off are neither learned from nor saved.
- Overshoot learning is an EMA: `overshoot += alpha * (final_weight - target)`, clamped to 0–5 g. Drip-out wait is `DRIP_OUT_WINDOW` + 0.8 s, at least 3 s.
- After an automatic stop the paddle must be opened before another shot can start.

**Tare.** The weight at the start of the shot is used as zero immediately, so accuracy doesn't depend on the scale's own tare. The tare is still sent; once the scale reads about zero, that reading becomes the new zero. If it hasn't within `TARE_VERIFY_TIMEOUT`, the screen shows `TARE?` and the shot continues on the starting weight.

**Shot timer.** It runs from relay on to relay off, on a clock that NTP can't change. Reconnect attempts take the relay lock before resetting it, so they can't clear the timer of a shot that is just starting. The 60 s limit depends on this timer.

---

## 3. Display screen state machine

What the LCD shows, and the transitions between states. The render loop applies these from the `DisplayData` stream plus its own timers.

```mermaid
stateDiagram-v2
    [*] --> Dark
    Dark --> Connecting: scale link up
    Connecting --> Logo: first weight received
    Logo --> LiveShot: paddle ON
    LiveShot --> DripOut: relay OFF
    LiveShot --> Warning: 60 s limit
    LiveShot --> Dark: scale lost
    DripOut --> Summary: drip-out window ends
    Summary --> LiveShot: paddle ON
    Summary --> Logo: idle > READY_SCREEN_TIMEOUT
    Warning --> LiveShot: paddle ON
    Warning --> Logo: idle > READY_SCREEN_TIMEOUT
    Logo --> Dark: idle > IDLE_TIMEOUT, or scale lost
    Summary --> Dark: idle > IDLE_TIMEOUT, or scale lost
    Warning --> Dark: idle > IDLE_TIMEOUT, or scale lost
    Dark --> Manual: paddle ON
    Connecting --> Manual: paddle ON
    Manual --> ManualResult: relay OFF
    ManualResult --> Manual: paddle ON, scale not ready
    ManualResult --> LiveShot: paddle ON, scale ready
    ManualResult --> Logo: 20 s, scale ready
    ManualResult --> Connecting: 20 s, linked but no weight
    ManualResult --> Dark: 20 s, no scale
```

**Notes**

- **Dark** = backlight off. The main loop sends frames only while a scale is connected or a manual shot is on screen, and the display turns off after 2 s without one. After `IDLE_TIMEOUT` (default 300 s) the scale is disconnected on purpose, which leads here.
- **Connecting** shows `Connecting...` and `--` for the weight. A shot started now would be manual.
- **Logo** is the LM lion screen (also the "ready" state). After a shot it returns here once `READY_SCREEN_TIMEOUT` (default 180 s) of inactivity passes — and it is **latched**: weight wiggle or button presses won't revert it; only the next shot start does.
- **Manual** shows a `MANUAL MODE` banner, a large timer and "Stop with the paddle", even with no scale. There is no flow graph, because its time axis would not match the timer if the scale joined partway through. **ManualResult** keeps the final time up for `MANUAL_RESULT_SECONDS` (20 s) and says whether the scale is ready.
- **Warning** is a flashing icon over the graph. It stops when the logo returns, the next shot starts or the screen goes dark. A manual shot shows "Time limit reached" instead.
- **DripOut** keeps the graph and weight updating for `DRIP_OUT_WINDOW` (default 3.5 s); the cup/avg summary line is hidden until the window closes (but it is force-shown on the saved snapshot).
- **LiveShot** and **Manual** redraw on every frame from the main loop, and additionally self-tick every `TIMER_TICK_SECONDS` (default 0.1 s) so the brew timer advances smoothly even though frames arrive at the slower `REFRESH_RATE`. A tick reuses the last frame with only the elapsed time advanced, so nothing else on screen — graph, weight, smoothing — is affected. Each frame carries the time it was measured, so queueing delay doesn't make the timer lag or step backwards. Ticking stops when the relay turns off, and gives up (with a warning) if no real frame arrives for 2 s. All display timing uses `time.monotonic()`, so an NTP clock step can't expire the drip-out window or freeze the warning flash mid-shot.
- Each finished shot logs one `Shot render:` line with the frame count, average and worst render time against the tick budget — the measurement that says whether this hardware can actually sustain the configured tick rate.

---

## 4. Configuration flow

Settings live in environment variables. The web UI edits the env file and restarts the service; values are read once at startup.

```mermaid
flowchart LR
    U["User browser"] -->|"POST /config"| W["WebServer (:80)"]
    W -->|"write key=value<br/>(preserves comments)"| ENV["/etc/default/lm-bbw.env"]
    W -->|"systemctl restart lm-bbw"| SYS["systemd"]
    SYS -->|"EnvironmentFile="| ENV
    SYS -->|"relaunch"| APP["lm-bbw.py + app/* + common/*"]
    ENV -.->|"os.environ at startup"| APP
```

> The web server's `ENV_FILE_PATH` and the unit's `EnvironmentFile=` must point at the **same** file (`/etc/default/lm-bbw.env`), or saved changes won't reach the running service.

---

## File map

Paths are relative to the `coffee-by-weight` repo root. `common/` is the shared package for Raspberry Pi apps (GRIND-BW runs on an ESP32 and has its own driver); on a deployed Pi it is copied into `/opt/lm-bbw/` next to `app/` by `deploy.sh`.

| File | Role |
|------|------|
| `lm-bbw/lm-bbw.py` | Entry point; main loop, shot cutoff logic, overshoot learning, wiring |
| `lm-bbw/app/control.py` | `ControlManager`: buttons, relay, watchdog, scale connectivity + selection/pinning, memory banks, sleep/ready timers |
| `common/scales.py` | Vendor-neutral layer: combined scan + classification, factory, and the `Scale` wrapper that delegates to a backend |
| `common/scale_acaia.py` | `AcaiaScale`: BLE scan/connect/heartbeat, Acaia protocol decode |
| `common/scale_bookoo.py` | `BookooScale`: BLE connect, BooKoo Ultra/Mini protocol decode |
| `common/scale_timemore.py` | `TimemoreScale`: BLE connect, Timemore Black Mirror (TES017) protocol decode |
| `common/ble.py` | Single lock serializing all BLE adapter scans |
| `lm-bbw/app/display.py` | Display process: frame rendering, graph, screen states, image saving |
| `lm-bbw/app/webserver.py` | Shot-history gallery + `/config` editor + `/scan` scale setup |
| `common/lcd/` | WaveShare SPI LCD drivers |
| `lm-bbw/service/lm-bbw.service` | systemd unit |
| `lm-bbw/service/lm-bbw.env` | default configuration |
| `lm-bbw/service/lm-bbw-mdns.service`, `lm-bbw/bin/mdns-alias.sh` | publish the `brew-bw.local` name |
| `lm-bbw/bin/restore-wifi.sh`, `cleanup_old_files.sh`, `crontab.txt` | optional maintenance scripts, run from root's crontab |