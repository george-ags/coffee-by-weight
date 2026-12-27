#!/usr/bin/env python
# -*- coding: utf-8 -*-

# Acaia Bluetooth scale driver (SimplePyBLE).
#
# Exposes the common scale interface used across the app, so any vendor driver
# (e.g. lib.scale_bookoo.BookooScale) is interchangeable:
#   attributes: mac, connected, weight, battery, units
#   methods:    connect(), disconnect(), tare()
#
# Protocol reference:
#   doc/BT_Scales/AcaiaCode/protocols.md
#
# Supports Acaia "Lunar", "Pyxis", "Umbra", and "Pro"-class scales. Two
# characteristic layouts exist and are auto-detected after connecting:
#   - Old style:   characteristic 00002a80-0000-1000-8000-00805f9b34fb
#   - New style:   characteristic 49535343-8841-43f4-a8d4-ecbe34729bb3
#                  (Pyxis / Lunar 2021 / Umbra)
# The enclosing service UUID is not fixed; the driver scans the connected
# device's services and uses whichever one contains the matching characteristic.
#
# Messages use Acaia's variable-length framing: a 0xEF 0xDD header, a type byte,
# a length byte, the payload, and two trailing checksum bytes (separate running
# sums over even- and odd-indexed payload bytes). The scale requires an initial
# handshake (ID + notification request) and a periodic heartbeat (~2 s) to keep
# streaming weight. Battery/units arrive in a separate settings frame.
#
# Scales are recognized during scanning by advertised-name prefix:
#   ACAIA, PYXIS, UMBRA, LUNAR, PROCH  (see ACAIA_NAME_PREFIXES)

__version__ = "0.7.3-simplepyble-fixed"

import logging
import time
import threading
import struct
import gc
from typing import Optional, List, Tuple

from common.ble import adapter_scan_lock

try:
    import simplepyble
except ImportError:
    logging.fatal("SimplePyBLE not installed. Run: pip3 install simplepyble")
    raise

root = logging.getLogger()
root.setLevel(logging.INFO)

HEADER1 = 0xef
HEADER2 = 0xdd
# Acaia UUIDs
OLD_CHAR_UUID = "00002a80-0000-1000-8000-00805f9b34fb"
PYXIS_CMD_UUID = "49535343-8841-43f4-a8d4-ecbe34729bb3"

def normalize_uuid(uuid_str):
    return uuid_str.lower().replace('-', '')

# Name prefixes Acaia scales advertise with.
ACAIA_NAME_PREFIXES = ['ACAIA', 'PYXIS', 'UMBRA', 'LUNAR', 'PROCH']

# --- SCANNING FUNCTION ---
def find_acaia_devices(timeout=1) -> List[Tuple[str, str]]:
    """
    Scans for Acaia devices using SimplePyBLE.
    Blocking call for 'timeout' seconds.
    Returns a list of (name, address) tuples, deduplicated by address.
    """
    found_devs = []
    seen_addrs = set()
    target_names = ACAIA_NAME_PREFIXES
    
    try:
        adapters = simplepyble.Adapter.get_adapters()
        if not adapters:
            logging.warning("No Bluetooth Adapters found")
            return []

        adapter = adapters[0]
        
        # SimplePyBLE scan is blocking
        with adapter_scan_lock:
            adapter.scan_for(timeout * 1000)
            peripherals = adapter.scan_get_results()
        
        for p in peripherals:
            try:
                name = p.identifier()
                addr = p.address()
                if name and any(name.upper().startswith(t) for t in target_names):
                    if addr in seen_addrs:
                        continue
                    seen_addrs.add(addr)
                    logging.info(f"Scan Found: {name} [{addr}]")
                    found_devs.append((name, addr))
            except Exception:
                continue
                
    except Exception as e:
        if "InProgress" not in str(e):
            logging.error(f"SimplePyBLE Scan Error: {e}")

    return found_devs


# --- PROTOCOL HELPERS (Unchanged) ---

class Message(object):
    def __init__(self, msgType, payload):
        self.msgType = msgType
        self.payload = payload
        self.value = None
        self.button = None
        self.time = None
        if self.msgType == 5:
            self.value = self._decode_weight(payload)
        elif self.msgType == 11:
            if payload[2] == 5:
                self.value = self._decode_weight(payload[3:])
            elif payload[2] == 7:
                self.time = self._decode_time(payload[3:])
        elif self.msgType == 7:
            self.time = self._decode_time(payload)
        elif self.msgType == 8:
            if payload[0] == 0 and payload[1] == 5:
                self.button = 'tare'
                self.value = self._decode_weight(payload[2:])
            elif payload[0] == 8 and payload[1] == 5:
                self.button = 'start'
                self.value = self._decode_weight(payload[2:])
            elif payload[0] == 10 and payload[1] == 7:
                self.button = 'stop'
                self.time = self._decode_time(payload[2:])
                self.value = self._decode_weight(payload[6:])
            elif payload[0] == 9 and payload[1] == 7:
                self.button = 'reset'
                self.time = self._decode_time(payload[2:])
                self.value = self._decode_weight(payload[6:])
            else:
                self.button = 'unknownbutton'

    def _decode_weight(self, payload: bytes) -> float:
         if len(payload) < 6: return 0.0
         unit = payload[4] & 0xFF
         scales = {1:10.0, 2:100.0, 3:1000.0, 4:10000.0}
         divisor = scales.get(unit, 10.0)
         sign = -1 if (payload[5] & 0x02) else 1
         raw = struct.unpack('>I', payload[0:4])[0]
         w = sign * (raw / divisor)
         if 0 <= abs(w) <= 4000: return w
         raw = struct.unpack('<I', payload[0:4])[0]
         return sign * (raw / divisor)

    def _decode_time(self, time_payload):
        if len(time_payload) < 3: return 0.0
        value = (time_payload[0] & 0xff) * 60
        value = value + (time_payload[1])
        value = value + (time_payload[2] / 10.0)
        return value

class Settings(object):
    def __init__(self, payload):
        self.battery = payload[1] & 0x7F
        if payload[2] == 2: self.units = 'grams'
        elif payload[2] == 5: self.units = 'ounces'
        else: self.units = None
        self.auto_off = payload[4] * 5
        self.beep_on = payload[6] == 1

def encode(msgType, payload):
    bytes_arr = bytearray(5 + len(payload))
    bytes_arr[0] = HEADER1
    bytes_arr[1] = HEADER2
    bytes_arr[2] = msgType
    cksum1 = 0
    cksum2 = 0
    for i in range(len(payload)):
        val = payload[i] & 0xff
        bytes_arr[3 + i] = val
        if (i % 2 == 0): cksum1 += val
        else: cksum2 += val
    bytes_arr[len(payload) + 3] = (cksum1 & 0xFF)
    bytes_arr[len(payload) + 4] = (cksum2 & 0xFF)
    return bytes_arr

def decode(bytes_arr):
    messageStart = -1
    for i in range(len(bytes_arr) - 1):
        if bytes_arr[i] == HEADER1 and bytes_arr[i + 1] == HEADER2:
            messageStart = i
            break
    if messageStart < 0 or len(bytes_arr) - messageStart < 6:
        return (None, bytes_arr)
    try:
        payload_len = bytes_arr[messageStart + 3]
        messageEnd = messageStart + payload_len + 5
        if messageEnd > len(bytes_arr): return (None, bytes_arr)
        cmd = bytes_arr[messageStart + 2]
        if cmd == 12:
            msgType = bytes_arr[messageStart + 4]
            payloadIn = bytes_arr[messageStart + 5:messageEnd]
            return (Message(msgType, payloadIn), bytes_arr[messageEnd:])
        if cmd == 8:
            return (Settings(bytes_arr[messageStart + 3:]), bytes_arr[messageEnd:])
        return (None, bytes_arr[messageEnd:])
    except Exception:
        return (None, bytes_arr)

def encodeEventData(payload):
    bytes_arr = bytearray(len(payload) + 1)
    bytes_arr[0] = len(payload) + 1
    for i in range(len(payload)): bytes_arr[i + 1] = payload[i] & 0xff
    return encode(12, bytes_arr)

def encodeNotificationRequest(): return encodeEventData([0, 1, 1, 2, 2, 5, 3, 4])
def encodeId(isPyxisStyle=False):
    if isPyxisStyle: payload = bytearray([0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x30, 0x31, 0x32, 0x33, 0x34])
    else: payload = bytearray([0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d, 0x2d])
    return encode(11, payload)
def encodeHeartbeat(): return encode(0, [2, 0])
def encodeTare(): return encode(4, [0])

# --- ACAIA SCALE CLASS (SimplePyBLE Port) ---

# While the scale is off / out of range the connect loop retries every few
# seconds. Log the first miss, then stay quiet until it reappears. A reminder
# at this interval (seconds) is logged at DEBUG only, so a long outage does
# not fill the journal.
SEARCH_REMINDER_INTERVAL = 300.0


class AcaiaScale(object):
    def __init__(self, mac=None):
        self.mac = mac
        self.connected = False
        # connected = the BLE link is up. ready = this connection has also
        # delivered a real weight; until then `weight` means nothing.
        self.ready = False
        self.weight = 0.0
        self.battery = 0 
        self.units = 'grams'
        
        self.adapter = None 
        self._peripheral = None
        self._service_uuid = None
        self._char_uuid = None
        self.isPyxisStyle = False
        
        # Threading for non-blocking operations.
        # _stop_event is REPLACED (not cleared) on every connect: it identifies
        # one connection session. Threads from an older session hold the old
        # event, which disconnect() left set, so they exit instead of adopting
        # the new connection. Clearing a shared event let a heartbeat thread
        # that was mid-sleep() across a disconnect/reconnect survive, leaving
        # two heartbeat threads writing to the same peripheral.
        self._connect_thread = None
        self._heartbeat_thread = None
        self._stop_event = threading.Event()
        # Serializes every write_command(): simplepyble calls into BlueZ, which
        # is not safe to enter concurrently from the heartbeat thread, the tare
        # worker and the handshake at once.
        self._write_lock = threading.Lock()

        self.packet = bytearray()

        # Connect-retry log throttling (see SEARCH_REMINDER_INTERVAL). Counts
        # consecutive failed scans since the scale was last connected; reset to 0
        # on a successful connection so the next disappearance logs fresh.
        self._search_miss_count = 0
        self._search_last_reminder = 0.0

    def connect(self):
        """
        Starts the connection process in a background thread.
        Returns immediately (non-blocking).
        """
        if self.connected: return
        
        # Ensure only one connection thread runs
        if self._connect_thread and self._connect_thread.is_alive():
            return

        # New session token; anything still running from the previous one keeps
        # the old (set) event and stops.
        session = threading.Event()
        self._stop_event = session
        self._connect_thread = threading.Thread(
            target=self._connect_sync, args=(session,), daemon=True)
        self._connect_thread.start()
        # First attempt of an episode logs normally; quiet retries drop to DEBUG.
        if self._search_miss_count == 0:
            logging.info("Starting Connection Thread (SimplePyBLE)...")
        else:
            logging.debug("Starting Connection Thread (SimplePyBLE)... (retry)")

    def _connect_sync(self, stop_event: threading.Event):
        """
        Synchronous connection logic (running in background thread).
        Includes retry logic for busy BlueZ adapters.

        stop_event identifies this connection session (see connect()); it is
        checked at each step so a session abandoned mid-scan -- the scale-connect
        switch flipped off, say -- does not go on to claim the peripheral.
        """
        try:
            time.sleep(0.5)
            adapters = simplepyble.Adapter.get_adapters()
            if not adapters:
                logging.error("No Bluetooth adapters found")
                return
            
            self.adapter = adapters[0] 
            
            # Retry Loop for Scan
            target = None
            for attempt in range(3):
                try:
                    logging.debug(f"Scanning to acquire peripheral {self.mac} (Attempt {attempt+1})...")
                    with adapter_scan_lock:
                        self.adapter.scan_for(2000)
                        peripherals = self.adapter.scan_get_results()
                    
                    for p in peripherals:
                        if p.address() == self.mac:
                            target = p
                            break
                    
                    if target: break 
                        
                except Exception as e:
                    if "InProgress" in str(e):
                        logging.warning("BlueZ busy, waiting...")
                        time.sleep(1.0)
                    else:
                        logging.error(f"Scan Error: {e}")
                        break
            
            if not target:
                self._search_miss_count += 1
                now = time.monotonic()
                if self._search_miss_count == 1:
                    logging.warning("Device %s not found in scan; will keep retrying "
                                    "quietly until it reappears." % self.mac)
                    self._search_last_reminder = now
                elif now - self._search_last_reminder >= SEARCH_REMINDER_INTERVAL:
                    logging.debug("Still searching for Acaia %s (%d attempts since it "
                                 "went missing)." % (self.mac, self._search_miss_count))
                    self._search_last_reminder = now
                else:
                    logging.debug("Acaia %s not found (attempt %d)."
                                  % (self.mac, self._search_miss_count))
                return

            if stop_event.is_set():
                logging.info("Connection session cancelled during scan - not connecting.")
                return

            self._peripheral = target
            logging.info(f"Connecting to {self.mac}...")
            self._peripheral.connect()

            if self._peripheral.is_connected():
                logging.info(f"Connected to {self.mac}")
                # Drop the previous connection's reading before announcing the link.
                self.ready = False
                self.weight = 0.0
                self.packet = bytearray()
                self.connected = True
                if self._search_miss_count:
                    logging.info("Acaia %s reconnected after %d missed scan(s)."
                                 % (self.mac, self._search_miss_count))
                self._search_miss_count = 0
                self._search_last_reminder = 0.0
                
                # Small pause after connect to let MTU/Services settle
                time.sleep(1.0)
                
                # Setup Services (Find correct UUIDs)
                if self._setup_services():
                    # Subscribe
                    try:
                        self._peripheral.notify(self._service_uuid, self._char_uuid, self._notification_handler)
                        logging.info("Subscribed to notifications")
                    except Exception as e:
                        logging.error(f"Notify failed: {e}")
                        # No notifications means no weight, ever: drop the link
                        # so the scan loop retries.
                        self.disconnect()
                        return

                    # Handshake
                    self._perform_handshake()

                    # Start Heartbeat Loop (bound to THIS session's stop event)
                    self._heartbeat_thread = threading.Thread(
                        target=self._heartbeat_loop, args=(stop_event,), daemon=True)
                    self._heartbeat_thread.start()
                else:
                    logging.error("Failed to find Acaia Service/Char UUIDs")
                    self.disconnect()
            else:
                logging.error("Failed to connect.")

        except Exception as e:
            logging.error(f"Connection Error: {e}")
            self.connected = False
            self._peripheral = None

    def _setup_services(self) -> bool:
        try:
            services = self._peripheral.services()
            for service in services:
                for char in service.characteristics():
                    u_norm = normalize_uuid(char.uuid())
                    if u_norm == normalize_uuid(PYXIS_CMD_UUID):
                        self._service_uuid = service.uuid()
                        self._char_uuid = char.uuid()
                        self.isPyxisStyle = True
                        logging.info("Detected Pyxis/Lunar 2021 Style")
                        return True
                    elif u_norm == normalize_uuid(OLD_CHAR_UUID):
                        self._service_uuid = service.uuid()
                        self._char_uuid = char.uuid()
                        self.isPyxisStyle = False
                        logging.info("Detected Old Style")
                        return True
        except Exception as e:
            logging.error(f"Service Discovery Error: {e}")
        return False

    def _perform_handshake(self):
        logging.info("Performing Handshake...")
        # Acaia handshake sequence
        self._write_sync(encodeId(self.isPyxisStyle))
        time.sleep(0.5)
        self._write_sync(encodeNotificationRequest())
        time.sleep(0.5)
        self._write_sync(encodeNotificationRequest())
        time.sleep(0.5)
        self._write_sync(encodeHeartbeat())
        logging.info("Handshake Sent.")

    def _heartbeat_loop(self, stop_event: threading.Event):
        count = 0
        missed_packets = 0

        # Send one immediate heartbeat
        self._write_sync(encodeHeartbeat())

        # stop_event belongs to the connection session this thread was started
        # for. Re-checked after every sleep so a disconnect that happens mid-
        # sleep ends this thread even if a new session has meanwhile set
        # self.connected back to True.
        while self.connected and not stop_event.is_set():
            try:
                time.sleep(2.0)

                if not self.connected or stop_event.is_set(): break

                # --- FIX: Trust 'Write' success over 'is_connected' flag ---
                success = self._write_sync(encodeHeartbeat())

                if success:
                    missed_packets = 0 # Reset counter on success
                else:
                    missed_packets += 1
                    logging.warning(f"Heartbeat write failed ({missed_packets}/3)")
                    
                if missed_packets >= 3:
                    logging.error("Too many failed heartbeats. Disconnecting.")
                    self.disconnect()
                    break

                count += 1
                if count >= 10: 
                    self._write_sync(encodeId(self.isPyxisStyle))
                    self._write_sync(encodeNotificationRequest())
                    count = 0
            except Exception as e:
                logging.error(f"Heartbeat Error: {e}")
                self.disconnect()
                break

    def _notification_handler(self, payload):
        self.packet += payload
        while True:
            (msg, self.packet) = decode(self.packet)
            if not msg: break
            if isinstance(msg, Settings):
                self.battery = msg.battery
                self.units = msg.units
                self.auto_off = msg.auto_off
                self.beep_on = msg.beep_on
            elif isinstance(msg, Message):
                if msg.msgType == 5:
                    self.weight = msg.value
                    if self.connected and not self.ready:
                        self.ready = True
                        logging.info("Acaia ready: first weight %.1f g" % self.weight)

    def _write_sync(self, data):
        # One writer at a time (see _write_lock). Callers must not be on a GPIO
        # callback thread -- ControlManager routes tares through its BLE worker.
        with self._write_lock:
            peripheral = self._peripheral
            if self.connected and peripheral:
                try:
                    peripheral.write_command(self._service_uuid, self._char_uuid, bytes(data))
                    return True # Success
                except Exception as e:
                    logging.error(f"Write CMD failed: {e}")
                    return False # Failed
        return False

    def disconnect(self):
        logging.info("Disconnecting...")
        self.connected = False
        self.ready = False
        self._stop_event.set()
        
        if self._peripheral:
            # --- FIX: Non-blocking disconnect to prevent deadlocks ---
            def _bg_disconnect(peri):
                try:
                    peri.disconnect()
                except Exception:
                    pass # We don't care if it fails, we're dropping it anyway

            # Fire and forget in a background thread
            threading.Thread(target=_bg_disconnect, args=(self._peripheral,), daemon=True).start()
            # ---------------------------------------------------------

            self._peripheral = None

    def tare(self):
        self._write_sync(encodeTare())
        return True