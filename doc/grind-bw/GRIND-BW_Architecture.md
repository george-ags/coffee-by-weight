# GRIND-BW — Architecture & Flow

How the grind-by-weight firmware is structured and how a grind flows through it, in the same style as the [LM-BBW architecture doc](../lm-bbw/LM-BBW_Architecture.md). For wiring, flashing, usage and tuning see the [GRIND-BW README](../../grind-bw/esp32/README.md). All diagrams are [Mermaid](https://mermaid.js.org/) and render directly on GitHub.

> **Status: in development, working end to end.** GRIND-BW runs on a Waveshare ESP32-S3-Touch-AMOLED-1.64. It replaced an early Raspberry Pi skeleton and shares no code with `common/`: the firmware has its own C++ scale driver, ported from the same protocols.

---

## 1. Components & tasks

One firmware image, several FreeRTOS tasks. The grind state machine and the UI share the main loop on core 1; the firmware's background tasks are pinned to core 0, so a BLE scan or a log download can't stall a grind.

```mermaid
flowchart TB
    subgraph HW["Hardware"]
        SCALE["Acaia, BooKoo or Timemore scale<br/>(Bluetooth LE)"]
        MOTOR["Eureka Mignon motor<br/>GPIO 18, active-high"]
        PANEL["1.64in AMOLED + touch<br/>(QSPI / I2C)"]
        FLASH["Flash: NVS settings<br/>+ LittleFS logs"]
    end

    subgraph C1["Core 1: main loop (main.cpp)"]
        LVGL["LVGL + touch<br/>ui.cpp, board_display.cpp"]
        GRIND["Grind state machine<br/>grinder.cpp"]
        NET["Wi-Fi manager<br/>net.cpp"]
    end

    subgraph C0["Core 0: background tasks"]
        BLE["ble task<br/>scan, connect, heartbeat<br/>lib/scale"]
        LOGT["logflush task<br/>logger.cpp"]
        WEB["web task, port 80<br/>web.cpp"]
    end

    SCALE <-->|"connect, tare, weight"| BLE
    BLE -.->|"weight, connected"| GRIND
    GRIND -->|"motor on/off"| MOTOR
    PANEL <--> LVGL
    LVGL -->|"start, stop, target, mode"| GRIND
    GRIND -->|"targets, mode, learned offset"| FLASH
    GRIND -.->|"busy: hold flash writes"| LOGT
    GRIND -.->|"busy: hold reconnects and scans"| NET
    LOGT --> FLASH
    FLASH --> WEB
    NET -->|"starts once online"| WEB
```

- **Main loop** runs LVGL, then the grind state machine against the latest weight, then Wi-Fi upkeep and the screen refresh, with a 5 ms pause per pass.
- **BLE task** owns the scale connection. It publishes `weight`, `weightMs` (when that weight arrived), `battery` and `connected` as simple volatile values that the main loop reads.
- **Log flusher** writes lines buffered in PSRAM to flash every 2 s.
- **Web task** serves the logs. It starts the first time Wi-Fi gets an address.

**Keeping the motor cut on time.** A flash write briefly stalls both cores, and Wi-Fi shares the radio with Bluetooth. From tare until the grind ends, the main loop therefore sets a *busy* flag that holds back log writes, Wi-Fi reconnects and network scans.

---

## 2. Grind lifecycle

```mermaid
stateDiagram-v2
    [*] --> IDLE: boot, motor pin LOW
    IDLE --> TARING: start (weight modes, scale sending)
    IDLE --> GRINDING: start (Time mode)
    TARING --> GRINDING: after 1 s, motor ON
    GRINDING --> SETTLING: cut point reached, motor OFF
    GRINDING --> DONE: time elapsed (Time mode)
    SETTLING --> PULSING: still short (Pulse mode)
    PULSING --> SETTLING: burst finished, motor OFF
    SETTLING --> DONE: on target, or Learn result recorded
    DONE --> IDLE: after 10 s
```

The motor runs only in `GRINDING` and `PULSING`. Three exits apply on top of the diagram:

- **User stop:** motor off, back to `IDLE`, from any phase of a grind.
- **Scale lost** (weight modes): the link drops, or no weight arrives for `SCALE_STALE_MS` (2 s). Motor off, back to `IDLE`, and the screen shows "stopped: scale lost" until the next start.
- **Timeout:** `MAX_GRIND_SECONDS` (40 s) after the motor first starts, motor off, then `DONE` marked as timed out.

### The three modes

| Mode | Motor is cut when | Then |
|------|-------------------|------|
| **Pulse** (default) | weight reaches target − 0.9 g (`APPROACH_MARGIN_G`) | Settles, then short pulses, settling after each, until on target |
| **Learn** | weight reaches target − learned offset | Settles, then corrects the offset for next time |
| **Time** | the set time has elapsed | Done; no scale or tare involved |

**Settled** means at least 400 ms have passed and the weight has moved no more than 0.05 g for 300 ms. After 2 s the reading is used as it is.

### Pulse decisions

```mermaid
flowchart TD
    S["Weight settled"] --> A{"within 0.05 g of target,<br/>or over?"}
    A -->|"yes"| D["DONE"]
    A -->|"no"| B{"shortfall under half of what<br/>the last pulse added?"}
    B -->|"yes: another pulse<br/>would miss by more"| D
    B -->|"no"| C{"40 pulses used?"}
    C -->|"yes"| D
    C -->|"no"| P["Pulse 180 ms per missing gram,<br/>limited to 22 to 80 ms"]
    P --> S
```

### Learning

After a Learn grind settles, if the dose is more than 0.1 g off, half the error is added to the offset: an overshoot cuts earlier next time, an undershoot later. The offset is kept between 0 and 5 g, shared by all target doses, and saved to flash. Aborted, timed-out and scale-lost grinds never change it.

---

## 3. Scale connection

```mermaid
flowchart TD
    A["Scan for 4 s"] --> B{"scale already chosen?"}
    B -->|"yes"| C{"chosen scale in range?"}
    B -->|"no"| D{"any supported scale found?"}
    C -->|"no"| W["wait 1.2 s"]
    D -->|"no"| W
    W --> A
    C -->|"yes"| E["Connect + brand-specific setup"]
    D -->|"yes: adopt the first"| E
    E -->|"failed"| W
    E -->|"ok"| F["connected = true<br/>serviced every 200 ms"]
    F -->|"link lost"| W
    F -->|"another scale picked, or rescan"| A
```

- Once a scale is chosen, the firmware never switches to another on its own. The choice is saved as soon as it is made, not when it first connects.
- `connected` is set only after the brand-specific setup succeeds, and the weight is cleared on every disconnect, so an old reading is never carried into a new connection.
- **`connected` doesn't mean the weight is current.** A dropped link can take up to about 6 s to be noticed (the BLE supervision timeout, set long to avoid false drops), and a scale can stop sending while the link stays up. So a grind goes by `weightMs`: it can't start until a weight has arrived on this connection, and it stops after 2 s without one.

---

## 4. Safety summary

| Situation | Protection |
|-----------|------------|
| Reset or power-up | Motor pin is driven LOW first, before the display, Bluetooth or Wi-Fi start |
| Start without a scale, or before its first weight (weight modes) | Start button is disabled, and `start()` refuses |
| Scale disconnects or stops sending mid-grind (weight modes) | Motor off within about 2 s |
| Target never reached | 40 s limit |
| Target or mode changed mid-grind | Ignored unless idle |

---

## 5. Settings & storage

There is no configuration file. Tunables are compile-time constants in `config.h`; choices made on the device are saved in flash (NVS):

| NVS namespace | Holds |
|---------------|-------|
| `grindbw` | target dose, target time, mode, learned offset |
| `grindbw_ble` | chosen scale: address and brand |
| `grindbw_wifi` | Wi-Fi on/off, network name, password |

Logs are kept separately in LittleFS. Rotation and the web pages are described in the [README](../../grind-bw/esp32/README.md#wi-fi-and-logs). The log web server has no authentication.

---

## File map

Paths are relative to `grind-bw/esp32/firmware/`.

| File | Role |
|------|------|
| `src/main.cpp` | Startup order, main loop, saving the chosen scale |
| `src/config.h` | Pins and tunables |
| `src/grinder.cpp` | Grind state machine, motor control, learning |
| `src/ui.cpp` | Screens: main, settings, Wi-Fi, password |
| `src/board_display.cpp` | Panel, touch and LVGL glue |
| `src/net.cpp` | Wi-Fi, network time, `grind-bw.local` name |
| `src/web.cpp` | Log web server |
| `src/logger.cpp` | Buffered on-flash log and rotation |
| `lib/scale/` | Acaia, BooKoo and Timemore BLE driver |
| `platformio.ini` | Build configuration |
