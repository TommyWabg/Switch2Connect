# Switch2Connect - A Python and ESP32-S3 bridge utility for Switch 2 controller inputs.
# Copyright (C) 2026 TommyWabg
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# Contact Information:
# Electronic Mail: tommyw9318@gmail.com

import asyncio
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import ctypes
from dataclasses import dataclass

import win32com.client
import serial
import keyboard_output

from config import get_driver_path, CONFIG
_PERF_DIAGNOSTICS = os.environ.get('SWITCH2_PERF_DIAGNOSTICS', '0') == '1'
from controller import (
    Controller,
    ControllerInfo,
    PRO_CONTROLLER2_PID,
    NINTENDO_VENDOR_ID,
    COMMAND_WRITE_UUID,
    COMMAND_RESPONSE_UUID,
    INPUT_REPORT_UUID,
    VIBRATION_WRITE_PRO_CONTROLLER_UUID,
    VIBRATION_WRITE_JOYCON_L_UUID,
    VIBRATION_WRITE_JOYCON_R_UUID,
    StickCalibrationData,
    VibrationData,
)
NINTENDO_INPUT_REPORT_ID = 0x05

logger = logging.getLogger(__name__)
MANAGER_COMMAND_LOCK = threading.Lock()
ACTIVE_CLIENTS = []

# Set True only after "scan on" is sent and the bridge is fully armed.
# GUI reads this to show "Initializing" vs "Ready"; bridge_event_callback
# uses it to gate controller connections until the session is ready.
BRIDGE_SCAN_ACTIVE = False

CDC_WAKE_DELAY_SECONDS = 0.1
CDC_WRITE_TIMEOUT_SECONDS = 0.003
STATUS_WRITE_TIMEOUT_SECONDS = 0.25
SERIAL_OPERATION_LOCK = threading.RLock()
FLASH_OPERATION_ACTIVE = threading.Event()

def _set_current_thread_priority(level):
    try:
        import power_saving
        if os.name == "nt" and not power_saving.is_full():
            kernel32 = ctypes.windll.kernel32
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(level))
    except Exception:
        pass
STATUS_PROBE_ATTEMPTS = 3
STATUS_PROBE_RETRY_DELAY_SECONDS = 0.15
STARTUP_STATUS_WAKE_DELAY_SECONDS = 0.5
STARTUP_STATUS_READ_WINDOW_SECONDS = 0.5

ESP32S3_LABEL = "ESP32-S3 CDC"
APP_FIRMWARE_VERSION = "4.0"
EXPECTED_FIRMWARE_PROFILE = "tinyusb_direct"
EXPECTED_FIRMWARE_BUILD = "cdc_bridge_3"
MAX_ESP32S3_CHANNELS = 8
MAX_ESP32S3_GROUPS = 4
NINTENDO_REPORT_SIZE = 64
# Prefix of the SW2 input-report characteristic UUID. Frames flagged as command/ack
# responses (channel byte high bit set) are routed away from this characteristic's
# callback so they aren't misparsed as controller input.
INPUT_UUID_PREFIX = "ab7de9be"
NSO_GAMECUBE_INPUT_UUID = "8261cba1-9435-420c-84d6-f0c75a2c8e4d"
# Mobapad M12 Pro setup over the bridge ("m12 <ch> session|native <l|r>").  The
# firmware answers with {"cmd":"m12","channel":N,"stage":...,"ok":0|1,...}.
M12_STAGE_TIMEOUT_S = 2.0
DEFAULT_STICK_CALIBRATION = bytes.fromhex("00 08 80 dc c5 5d dc c5 5d")

@dataclass
class PortInfo:
    port: str
    name: str
    manufacturer: str
    device_id: str
    likely_ch343: bool
    is_otg: bool = False
    confidence: int = 0
    serial_number: str = ""
    location: str = ""

@dataclass
class BridgeStatus:
    serial_port: PortInfo | None
    firmware_installed: bool
    status_text: str = ""
    firmware_version: str = ""
    firmware_mode: str = ""
    firmware_profile: str = ""
    expected_version: str = ""
    firmware_current: bool = False
    firmware_update_required: bool = False
    bridge_ready: bool = False
    usb_present: bool = False
    hid_path: str | None = None # For compatibility with discoverer.py
    otg_only: bool = False  # True when only native OTG/VID-303A port detected, no CH343P
    unverified_candidate: bool = False

    @property
    def board_present(self):
        return bool((self.serial_port is not None or self.usb_present)
                    and not self.unverified_candidate)

    @property
    def flash_candidate_present(self):
        return self.serial_port is not None or self.usb_present

class DummyBleDevice:
    def __init__(self, address: str, name: str):
        self.address = address
        self.name = name

def _wake_serial_port(handle):
    handle.dtr = True
    handle.rts = True
    time.sleep(CDC_WAKE_DELAY_SECONDS)
    try:
        handle.reset_input_buffer()
    except Exception:
        pass
    try:
        handle.reset_output_buffer()
    except Exception:
        pass

class ESP32S3SerialClient:
    def __init__(self, port: str):
        self.port = port
        self.handle = None
        self.is_connected = False
        self._read_thread = None
        self._read_stop = threading.Event()
        self.event_callback = None
        self._notify_callbacks = {}
        self._notify_lock = threading.RLock()
        # The serial reader only frames and publishes. Controller input work is
        # isolated on a latest-only consumer so a slow mapping/gyro/USBIP callback
        # can never stop CDC draining. Command/ACK/event callbacks keep FIFO order
        # on a separate low-volume dispatcher.
        self._input_condition = threading.Condition()
        self._input_slots = {}
        self._input_consumer_stop = False
        self._input_consumer_threads = {}
        # Compatibility alias for diagnostics/tests that tracked the original
        # shared consumer. It points at channel 0's worker.
        self._input_consumer_thread = None
        self._input_sequence = 0
        self._input_rr_cursor = None
        self._input_diag_t0 = time.perf_counter()
        self._input_diag = {}
        self._control_dispatch_queue = queue.Queue(maxsize=256)
        self._control_dispatch_stop = False
        self._control_dispatch_thread = None
        self._control_dispatch_drop = 0
        self._cdc_diag_t0 = time.perf_counter()
        self._cdc_diag_bytes = 0
        self._cdc_diag_reads = 0
        self._cdc_diag_input = 0
        self._cdc_diag_command = 0
        self._cdc_diag_text = 0
        self._cdc_diag_resync = 0
        self._cdc_diag_backlog_max = 0
        self._cdc_diag_gap_us = 0.0
        self._cdc_diag_gap_count = 0
        self._cdc_diag_gap_max_us = 0.0
        self._cdc_last_drain_end = time.perf_counter()
        self._gatt_lock = threading.RLock()
        self._gatt_chars = {}
        self._gatt_done_channels = set()
        # Latest "m12" setup reply per (channel, stage); see m12_setup_stage().
        self._m12_condition = threading.Condition()
        self._m12_results = {}
        self._write_lock = threading.Lock()
        # Shadow rumble publication must never block an Audio Haptic cadence
        # thread on USB CDC.  Keep one latest payload per channel and let a
        # persistent bridge-level worker perform the serial writes.
        self._rumble_tx_condition = threading.Condition()
        self._rumble_tx_slots = {}
        self._rumble_tx_stop = False
        self._rumble_tx_thread = None
        self._write_count = 0
        # Link diagnostics (always on, one INFO line per 5 s while traffic flows):
        # rumble serial writes and input packets per channel, so a BLE backlog
        # (input rate drops / gaps grow while rumble writes stay at full rate)
        # can be seen in a user's log.
        self._link_diag_lock = threading.Lock()
        self._link_diag_t0 = time.perf_counter()
        self._link_diag = {}
        self._link_diag_backlog_max = 0
        self._response_queue = queue.Queue()
        self._closed_by_error = False
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread = None
        self._quiescing = False
        self.firmware_features = {}
        ACTIVE_CLIENTS.append(self)

    @property
    def supports_direct_rumble(self) -> bool:
        return bool(self.firmware_features.get("direct_rumble"))

    @property
    def supports_latest_rumble_shadow(self) -> bool:
        return bool(self.firmware_features.get("shadow_latest"))

    @property
    def supports_m12(self) -> bool:
        """Firmware can run the Mobapad M12 Pro setup ("m12" command)."""
        return bool(self.firmware_features.get("m12"))

    def _update_firmware_features(self, text) -> None:
        try:
            data = json.loads(text)
            if data.get("cmd") == "status" and isinstance(data.get("features"), dict):
                self.firmware_features = dict(data["features"])
        except Exception:
            pass

    def open(self, fast=False):
        if self.is_connected:
            return
        if self._closed_by_error:
            raise OSError(f"ESP32-S3 port {self.port} was closed after a hardware disconnect; reconnect required")
        try:
            self.handle = serial.Serial(
                self.port, baudrate=2000000, timeout=0.1,
                write_timeout=CDC_WRITE_TIMEOUT_SECONDS)
            if fast:
                # The startup probe verified this bridge moments ago. Avoid a
                # second fixed CDC wake delay; the first manager command remains
                # the transport validation point.
                self.handle.dtr = True
                self.handle.rts = True
                try:
                    self.handle.reset_input_buffer()
                    self.handle.reset_output_buffer()
                except Exception:
                    pass
            else:
                _wake_serial_port(self.handle)
            self.is_connected = True
            self._start_heartbeat()
        except Exception as e:
            raise OSError(f"Unable to open ESP32-S3 serial port {self.port}: {e}")

    def _start_heartbeat(self):
        self._heartbeat_stop.clear()
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            return
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True,
            name=f"ESP32Heartbeat-{self.port}")
        self._heartbeat_thread.start()

    def _heartbeat_loop(self):
        # The firmware arms its host lease only after receiving this command.  If
        # Windows sleeps, shuts down, or the process dies, the missing heartbeat
        # makes the independently-powered bridge release every BLE controller.
        while not self._heartbeat_stop.wait(1.0):
            if self._quiescing or not self.is_connected or not self.handle:
                continue
            with self._write_lock:
                try:
                    self.handle.write(b"heartbeat\n")
                except Exception:
                    pass

    def _try_reopen(self) -> bool:
        """Retry reopening the port indefinitely until success or _read_stop is set.
        Must only be called from the read thread.

        Acquires _write_lock around each serial.Serial() call so that concurrent
        send_ble_write calls either block briefly while we swap the handle or find
        is_connected=True after we succeed and return immediately.

        Returns True if the port was recovered, False only when _read_stop is set
        (graceful shutdown) — never returns False due to retry exhaustion.
        """
        if self.handle:
            try:
                self.handle.close()
            except Exception:
                pass
            self.handle = None
        self.is_connected = False
        with self._input_condition:
            self._input_slots.clear()
            self._input_rr_cursor = None

        attempt = 0
        while not self._read_stop.is_set():
            # A concurrent thread (e.g. send_manager_command) may have already
            # recovered the port while we were sleeping.
            if self.is_connected:
                return True
            if attempt > 0:
                time.sleep(0.12)
            attempt += 1
            try:
                with self._write_lock:
                    if self.is_connected:
                        return True
                    new_handle = serial.Serial(
                        self.port, baudrate=2000000, timeout=0.1,
                        write_timeout=CDC_WRITE_TIMEOUT_SECONDS)
                    _wake_serial_port(new_handle)
                    self.handle = new_handle
                    self.is_connected = True
                return True
            except Exception:
                pass

        return self.is_connected  # _read_stop set — check if another thread recovered

    def _ensure_read_thread(self):
        self._read_stop.clear()
        if self._read_thread and self._read_thread.is_alive():
            return
        self._read_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._read_thread.start()

    def _ensure_input_consumer(self, channel):
        channel = int(channel)
        with self._input_condition:
            self._input_consumer_stop = False
            thread = self._input_consumer_threads.get(channel)
            if thread and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._input_consumer_loop, args=(channel,), daemon=True,
                name=f"ESP32InputConsumer-{self.port}-ch{channel}")
            self._input_consumer_threads[channel] = thread
            if channel == 0:
                self._input_consumer_thread = thread
            thread.start()

    def _ensure_control_dispatch_worker(self):
        if not self._control_dispatch_thread or not self._control_dispatch_thread.is_alive():
            self._control_dispatch_stop = False
            self._control_dispatch_thread = threading.Thread(
                target=self._control_dispatch_loop, daemon=True,
                name=f"ESP32ControlDispatch-{self.port}")
            self._control_dispatch_thread.start()

    def _drain_response_queue(self):
        while True:
            try:
                self._response_queue.get_nowait()
            except queue.Empty:
                break

    async def disconnect(self):
        self.close_sync()

    def close_sync(self):
        self._heartbeat_stop.set()
        self._read_stop.set()
        with self._input_condition:
            self._input_consumer_stop = True
            self._input_slots.clear()
            self._input_condition.notify_all()
        self._control_dispatch_stop = True
        try:
            self._control_dispatch_queue.put_nowait(("stop",))
        except queue.Full:
            pass
        with self._rumble_tx_condition:
            self._rumble_tx_stop = True
            self._rumble_tx_slots.clear()
            self._rumble_tx_condition.notify_all()
        self.is_connected = False
        if self.handle:
            try:
                self.handle.close()
            except Exception:
                pass
            self.handle = None
                
        if self._read_thread and self._read_thread.is_alive():
            self._read_thread.join(timeout=0.5)
        for thread in tuple(self._input_consumer_threads.values()):
            if thread.is_alive():
                thread.join(timeout=0.5)
        self._input_consumer_threads.clear()
        self._input_consumer_thread = None
        if self._control_dispatch_thread and self._control_dispatch_thread.is_alive():
            self._control_dispatch_thread.join(timeout=0.5)
        if self._rumble_tx_thread and self._rumble_tx_thread.is_alive():
            self._rumble_tx_thread.join(timeout=0.5)
        if (self._heartbeat_thread and self._heartbeat_thread.is_alive()
                and self._heartbeat_thread is not threading.current_thread()):
            self._heartbeat_thread.join(timeout=0.5)
        while True:
            try:
                self._control_dispatch_queue.get_nowait()
            except queue.Empty:
                break
            
        if self in ACTIVE_CLIENTS:
            ACTIVE_CLIENTS.remove(self)

    def _ensure_rumble_tx_worker(self):
        with self._rumble_tx_condition:
            if self._rumble_tx_thread and self._rumble_tx_thread.is_alive():
                return
            self._rumble_tx_stop = False
            self._rumble_tx_thread = threading.Thread(
                target=self._rumble_tx_loop,
                daemon=True,
                name=f"ESP32RumbleTx-{self.port}",
            )
            self._rumble_tx_thread.start()

    def _rumble_tx_loop(self):
        """Write only the newest shadow payloads outside Audio/input workers."""
        while True:
            with self._rumble_tx_condition:
                while not self._rumble_tx_stop and not self._rumble_tx_slots:
                    self._rumble_tx_condition.wait()
                if self._rumble_tx_stop:
                    return
                slots = self._rumble_tx_slots
                self._rumble_tx_slots = {}

            # Preserve publication order between channels within this snapshot.
            # A newer value arriving during a write remains in the next snapshot
            # and supersedes any intermediate frame for that channel.
            for channel, data in slots.items():
                self._write_rumble_shadow(channel, data)

    def _write_rumble_shadow(self, channel: int, data) -> bool:
        hexd = bytes(data).hex()
        cmd = f"rs {int(channel)} {hexd}\n"
        with self._write_lock:
            try:
                self.open()
                self._ensure_read_thread()
                _t0 = time.perf_counter()
                self.handle.write(cmd.encode("ascii"))
                self._note_rumble_write("rs", (channel,), time.perf_counter() - _t0)
                return True
            except Exception as e:
                logger.debug("Failed to write ESP32-S3 rs payload: %s", e)
                return False








    async def stop_notify(self, _uuid):
        self._read_stop.set()

    @staticmethod
    def _norm_uuid(uuid):
        return str(uuid).lower()

    def _handle_gatt_event(self, event):
        try:
            channel = int(event.get("channel", 0))
        except Exception:
            return
        cmd = event.get("cmd")
        with self._gatt_lock:
            if cmd == "gatt_char":
                handle = int(event.get("handle", 0))
                uuid = self._norm_uuid(event.get("uuid", ""))
                props_text = str(event.get("props", "") or "")
                if not handle or not uuid:
                    return
                properties = []
                if "n" in props_text:
                    properties.append("notify")
                if "w" in props_text:
                    properties.append("write-without-response")
                if "W" in props_text:
                    properties.append("write")
                if "r" in props_text:
                    properties.append("read")
                service = self._norm_uuid(event.get("service", "ab7de9be-89fe-49ad-828f-118f09df7fd0"))
                if channel in self._gatt_done_channels:
                    # First characteristic of a new discovery on this channel: drop
                    # the previous controller's characteristics.
                    self._gatt_done_channels.discard(channel)
                    self._gatt_chars.pop(channel, None)
                self._gatt_chars.setdefault(channel, {})[handle] = {
                    "uuid": uuid,
                    "properties": properties,
                    "service": service,
                    "handle": handle,
                }
            elif cmd == "gatt_done":
                self._gatt_done_channels.add(channel)

    def get_channel_services(self, channel):
        channel = int(channel)
        with self._gatt_lock:
            chars = list((self._gatt_chars.get(channel) or {}).values())
        if not chars:
            return [MockService("ab7de9be-89fe-49ad-828f-118f09df7fd2")]

        by_service = {}
        for char in sorted(chars, key=lambda c: c.get("handle", 0)):
            by_service.setdefault(char["service"], []).append(
                MockCharacteristic(char["uuid"], char["properties"], handle=char["handle"])
            )
        return [MockService(service_uuid, characteristics) for service_uuid, characteristics in by_service.items()]

    def _uuid_for_handle(self, channel, handle):
        with self._gatt_lock:
            char = (self._gatt_chars.get(int(channel)) or {}).get(int(handle))
        return char.get("uuid") if char else None

    def _handle_m12_event(self, event):
        try:
            channel = int(event.get("channel", -1))
        except Exception:
            return
        stage = str(event.get("stage", ""))
        with self._m12_condition:
            self._m12_results[(channel, stage)] = dict(event)
            self._m12_condition.notify_all()

    def _wait_m12_result(self, channel, stage, timeout):
        deadline = time.monotonic() + timeout
        key = (int(channel), stage)
        with self._m12_condition:
            while key not in self._m12_results:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._m12_condition.wait(remaining)
            return self._m12_results.pop(key)

    async def m12_setup_stage(self, channel, stage, side=None, timeout=M12_STAGE_TIMEOUT_S):
        """Run one Mobapad M12 Pro setup stage on the firmware and wait for its reply.

        stage "session": FD2 CCCD off + session char 01 00.
        stage "native":  vendor descriptor 85 00 + native CCCD on; afterwards the
                         firmware forwards the native char (handle-tagged frames).
        Returns the firmware's reply dict, or {"ok": 0, "reason": ...} on a timeout
        or when the firmware has no M12 support.
        """
        channel = int(channel)
        if not self.supports_m12:
            return {"cmd": "m12", "channel": channel, "stage": stage, "ok": 0,
                    "reason": "firmware_without_m12"}
        command = f"m12 {channel} {stage}"
        if stage == "native":
            command += " l" if side == "l" else " r"
        with self._m12_condition:
            self._m12_results.pop((channel, stage), None)
        if not self.send_command_line(command):
            return {"cmd": "m12", "channel": channel, "stage": stage, "ok": 0,
                    "reason": "write_failed"}
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, self._wait_m12_result, channel, stage, float(timeout))
        if result is None:
            return {"cmd": "m12", "channel": channel, "stage": stage, "ok": 0,
                    "reason": "timeout"}
        return result

    def channel_is_gamecube(self, channel):
        """Identify only the bridged NSO GameCube path from discovered GATT metadata."""
        with self._gatt_lock:
            chars = (self._gatt_chars.get(int(channel)) or {}).values()
            return any(char.get("uuid") == NSO_GAMECUBE_INPUT_UUID for char in chars)

    async def start_channel_notify(self, channel, uuid, callback):
        self.open()
        channel = int(channel)
        key = self._norm_uuid(uuid)
        with self._notify_lock:
            if channel not in self._notify_callbacks:
                self._notify_callbacks[channel] = {}
            callbacks = self._notify_callbacks[channel].setdefault(key, [])
            if callback not in callbacks:
                callbacks.append(callback)
        self._ensure_read_thread()
        
    async def stop_channel_notify(self, channel, uuid):
        channel = int(channel)
        key = self._norm_uuid(uuid)
        with self._notify_lock:
            if channel in self._notify_callbacks:
                self._notify_callbacks[channel].pop(key, None)
        with self._input_condition:
            self._input_slots.pop((channel, key), None)

    async def write_gatt_char(self, _uuid, data, response=False):
        await self.write_channel_gatt_char(0, _uuid, data, response=response)

    async def write_channel_gatt_char(self, channel, _uuid, data, response=False, mirror_channel=None):
        del response
        self.send_ble_write(int(channel), _uuid, data, mirror_channel=mirror_channel)
        return

    def write_output_report(self, data, report_id=1):
        del data, report_id
        return

    def send_manager_command(self, command: str, timeout=2.0):
        with MANAGER_COMMAND_LOCK:
            try:
                self.open()
            except OSError as e:
                logger.debug(f"ESP32-S3 port not available for command '{command}': {e}")
                return ""
            self._ensure_read_thread()
            self._drain_response_queue()

            # Only the atomic line write needs _write_lock (shared with vibration
            # writes). The response wait below must NOT hold it, otherwise a status
            # poll blocks all vibration writes for up to `timeout` — which in merge
            # mode (busier firmware -> slower status reply) shows up as periodic
            # vibration drop-outs. MANAGER_COMMAND_LOCK still serialises command
            # request/response cycles so responses can't get mixed up.
            with self._write_lock:
                try:
                    self.handle.write((command + "\n").encode("utf-8"))
                except Exception as e:
                    logger.debug(f"Failed to write manager command: {e}")
                    return ""

            try:
                response = self._response_queue.get(timeout=timeout)
                self._update_firmware_features(response)
                return response
            except queue.Empty:
                return ""

    def connect_mac(self, mac_str: str, addr_type: int = 0, timeout=10.0):
        with MANAGER_COMMAND_LOCK:
            self.open()
            self._ensure_read_thread()
            self._drain_response_queue()
            
            cmd = f"conn {addr_type} {mac_str}\n"
            try:
                self.handle.write(cmd.encode("ascii"))
            except Exception as e:
                logger.debug(f"Failed to write conn command: {e}")
                return None

            deadline = time.time() + timeout
            while time.time() < deadline:
                if not self.handle or not self.is_connected:
                    return None
                try:
                    text = self._response_queue.get(timeout=0.1)
                    if '"cmd":"connected"' in text:
                        try:
                            data = json.loads(text)
                            if data.get("mac", "").lower() == mac_str.lower():
                                return int(data.get("channel", -1))
                        except Exception:
                            pass
                    elif '"cmd":"connect_fail"' in text:
                        try:
                            data = json.loads(text)
                            if data.get("mac", "").lower() == mac_str.lower():
                                logger.debug(f"Firmware reported connect_fail for {mac_str}")
                                return None
                        except Exception:
                            pass
                except queue.Empty:
                    continue
            return None

    def send_command_line(self, command: str) -> bool:
        """Fire-and-forget manager command (no response expected).

        Used for commands like 'inputsrc <ch> legacy' whose firmware reply is a
        debug JSON that never enters the response queue; send_manager_command
        would always block until its timeout for those. Uses the lightweight
        _write_lock (like send_ble_write) so it cannot stall rumble/status polls.
        """
        with self._write_lock:
            self.open()
            self._ensure_read_thread()
            try:
                self.handle.write((command.strip() + "\n").encode("ascii"))
                return True
            except Exception as e:
                logger.debug("Failed to write ESP32-S3 command line %r: %s", command, e)
                return False

    def send_fire_and_forget(self, command: str) -> bool:
        """Write a manager command that has no response contract.

        This intentionally does not wait for the manager response queue.  Lifecycle
        completion is reported through bridge events, while status remains the only
        request/response manager operation.
        """
        return self.send_command_line(command)

    def quiesce_and_disconnect(self, timeout=2.0) -> bool:
        """Stop bridge activity and wait until firmware confirms all BLE links are down."""
        self._quiescing = True
        self._heartbeat_stop.set()
        with self._rumble_tx_condition:
            self._rumble_tx_slots.clear()
        reply = self.send_manager_command("host shutdown", timeout=timeout)
        try:
            data = json.loads(reply) if reply else {}
            return data.get("cmd") == "shutdown_ack" and int(data.get("ble_channels", -1)) == 0
        except Exception:
            return False

    def send_ble_write(self, channel: int, uuid: str, data, mirror_channel=None):
        uuid_text = str(uuid).lower()
        if uuid_text == COMMAND_WRITE_UUID.lower():
            kind = "c"
        elif uuid_text in {
            VIBRATION_WRITE_PRO_CONTROLLER_UUID.lower(),
            VIBRATION_WRITE_JOYCON_L_UUID.lower(),
            VIBRATION_WRITE_JOYCON_R_UUID.lower(),
        }:
            kind = "r"
        else:
            logger.debug("ESP32-S3 write ignored for unsupported UUID %s", uuid)
            return False

        payload = bytes(data).hex()
        # A merged Joy-Con pair fans the SAME rumble frame to both channels in ONE command
        # ("ch,mirror") so the firmware writes both motors in-phase from a single dispatch.
        if mirror_channel is not None and kind == "r":
            chan_field = f"{int(channel)},{int(mirror_channel)}"
        else:
            chan_field = f"{int(channel)}"
        # Use the lightweight write lock (atomic line write) rather than the heavy
        # command lock, so vibration writes are never stalled by a status poll
        # waiting on its response. This removes the periodic merge-mode rumble gaps.
        with self._write_lock:
            self.open()
            self._ensure_read_thread()
            try:
                _t0 = time.perf_counter()
                self.handle.write(f"wr {chan_field} {kind} {payload}\n".encode("ascii"))
                if kind == "r":
                    _chs = [channel] + ([mirror_channel] if mirror_channel is not None else [])
                    self._note_rumble_write("wr", _chs, time.perf_counter() - _t0)
                return True
            except Exception as e:
                logger.debug("Failed to write ESP32-S3 BLE payload: %s", e)
                return False

    def send_ble_write_pair(self, left_channel: int, right_channel: int, kind: str,
                            left_data, right_data) -> bool:
        """Send different rumble payloads to left and right channels in one 'wrpair' command.

        The firmware processes both payloads in a single command-handling cycle,
        queueing both BLE writes together and preventing the ~30 Hz L/R alternation
        that occurs when the two writes are sent as separate 'wr' commands.
        Falls back gracefully: returns False if the write fails so the caller can
        fall back to individual send_ble_write() calls.
        """
        left_hex = bytes(left_data).hex()
        right_hex = bytes(right_data).hex()
        cmd = f"wrpair {int(left_channel)} {int(right_channel)} {kind} {left_hex} {right_hex}\n"
        with self._write_lock:
            self.open()
            self._ensure_read_thread()
            try:
                _t0 = time.perf_counter()
                self.handle.write(cmd.encode("ascii"))
                self._note_rumble_write("pair", (left_channel, right_channel),
                                        time.perf_counter() - _t0)
                return True
            except Exception as e:
                logger.debug("Failed to write ESP32-S3 wrpair payload: %s", e)
                return False

    def send_rumble_shadow(self, channel: int, data) -> bool:
        """Publish the latest rumble payload without waiting for USB CDC.

        Format: 'rs <ch> <hex>'.  The firmware stores this as the channel's latest
        rumble and a dedicated firmware task re-sends it to BLE at a steady,
        hardware-timed cadence (stamping a fresh packet-id each write).  The host
        therefore only sends when the rumble value CHANGES; the firmware owns the
        sustain, so rumble smoothness no longer depends on host/OS scheduling jitter.
        Requires firmware with the 'shadow' feature (v0.11.3+).
        """
        self._ensure_rumble_tx_worker()
        with self._rumble_tx_condition:
            self._rumble_tx_slots[int(channel)] = bytes(data)
            self._rumble_tx_condition.notify()
        return True

    def send_rumble_direct(self, channel: int, data) -> bool:
        """Write one rumble payload straight to the controller's BLE rumble char.

        Format: 'rd <ch> <hex>'.  Unlike 'rs' (which queues into the firmware's shared
        15ms audio-haptics FIFO), 'rd' writes immediately -- the 0.12.2 behaviour -- so
        ordinary rumble stays smooth.  The host uses this for ESP32-S3 merged Joy-Con
        rumble whenever no audio-haptic stream is present.
        """
        if not self.supports_direct_rumble:
            return False
        hexd = bytes(data).hex()
        cmd = f"rd {int(channel)} {hexd}\n"
        with self._write_lock:
            self.open()
            self._ensure_read_thread()
            try:
                _t0 = time.perf_counter()
                self.handle.write(cmd.encode("ascii"))
                self._note_rumble_write("rd", (channel,), time.perf_counter() - _t0)
                return True
            except Exception as e:
                logger.debug("Failed to write ESP32-S3 rd payload: %s", e)
                return False

    def get_or_create_rumble_dispatcher(self):
        """Return (creating on first call) the shared rumble dispatcher for this bridge.

        The dispatcher is created lazily and shared between the Left and Right
        Joy-Con controllers that share this serial client in merged mode.
        """
        if not hasattr(self, '_rumble_dispatcher') or self._rumble_dispatcher is None:
            from esp32_rumble_dispatcher import ESP32BridgeRumbleDispatcher
            self._rumble_dispatcher = ESP32BridgeRumbleDispatcher(self)
        return self._rumble_dispatcher

    def stop_rumble_dispatcher(self):
        """Stop and discard the rumble dispatcher (called on bridge disconnect)."""
        disp = getattr(self, '_rumble_dispatcher', None)
        if disp is not None:
            disp.stop()
            self._rumble_dispatcher = None

    def _enqueue_control_dispatch(self, item):
        self._ensure_control_dispatch_worker()
        try:
            self._control_dispatch_queue.put_nowait(item)
            return True
        except queue.Full:
            self._control_dispatch_drop += 1
            return False

    def _control_dispatch_loop(self):
        while not self._control_dispatch_stop:
            try:
                item = self._control_dispatch_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if not item or item[0] == "stop":
                continue
            kind = item[0]
            try:
                if kind == "notify":
                    _, callbacks, payload, channel, uuid_text = item
                    for callback in callbacks:
                        try:
                            callback(None, bytearray(payload))
                        except Exception:
                            logger.exception(
                                "ESP32-S3 control callback failed channel=%d uuid=%s",
                                channel, uuid_text)
                elif kind == "event":
                    _, callback, event = item
                    callback(event)
            except Exception:
                logger.exception("ESP32-S3 control dispatcher failed")

    def _link_diag_channel_locked(self, channel):
        d = self._link_diag.get(channel)
        if d is None:
            d = self._link_diag[channel] = {
                "in": 0, "in_last": 0.0, "in_gap_max": 0.0, "in_overwrite": 0,
                "wr": 0, "rd": 0, "rs": 0, "pair": 0, "write_max": 0.0,
            }
        return d

    def _note_rumble_write(self, kind, channels, write_s):
        try:
            with self._link_diag_lock:
                for ch in channels:
                    d = self._link_diag_channel_locked(int(ch))
                    d[kind] += 1
                    if write_s > d["write_max"]:
                        d["write_max"] = write_s
            self._maybe_log_link_diag()
        except Exception:
            pass

    def _note_input(self, channel, now, overwritten):
        try:
            with self._link_diag_lock:
                d = self._link_diag_channel_locked(int(channel))
                d["in"] += 1
                if d["in_last"]:
                    gap = now - d["in_last"]
                    if gap > d["in_gap_max"]:
                        d["in_gap_max"] = gap
                d["in_last"] = now
                if overwritten:
                    d["in_overwrite"] += 1
            self._maybe_log_link_diag()
        except Exception:
            pass

    def _maybe_log_link_diag(self):
        now = time.perf_counter()
        with self._link_diag_lock:
            elapsed = now - self._link_diag_t0
            if elapsed < 5.0:
                return
            parts = []
            for ch in sorted(self._link_diag):
                d = self._link_diag[ch]
                writes = d["wr"] + d["rd"] + d["rs"] + d["pair"]
                if not d["in"] and not writes:
                    continue
                parts.append(
                    "ch%d in %d (%.1f/s, max gap %.1fms, overwritten %d) "
                    "rumble %d (%.1f/s: wr %d rd %d rs %d pair %d, serial write max %.2fms)" % (
                        ch, d["in"], d["in"] / elapsed, d["in_gap_max"] * 1000.0,
                        d["in_overwrite"], writes, writes / elapsed, d["wr"], d["rd"],
                        d["rs"], d["pair"], d["write_max"] * 1000.0))
                last = d["in_last"]
                d.update({"in": 0, "in_gap_max": 0.0, "in_overwrite": 0, "wr": 0,
                          "rd": 0, "rs": 0, "pair": 0, "write_max": 0.0, "in_last": last})
            backlog = self._link_diag_backlog_max
            self._link_diag_backlog_max = 0
            self._link_diag_t0 = now
        # Periodic statistics are for diagnosis only (RUN ESP32 DEBUG.bat sets DEBUG).
        if parts and logger.isEnabledFor(logging.DEBUG):
            try:
                mode = "%s/%s" % (getattr(CONFIG, "simulation_mode", "?"),
                                  getattr(CONFIG, "rumble_mode", "?"))
            except Exception:
                mode = "?"
            logger.info("ESP32 link stats %s (%.1fs, %s, CDC backlog max %dB): %s",
                        self.port, elapsed, mode, backlog, "; ".join(parts))

    def _publish_input(self, channel, source_uuid, payload, callbacks):
        self._ensure_input_consumer(channel)
        key = (int(channel), self._norm_uuid(source_uuid or INPUT_REPORT_UUID))
        now = time.perf_counter()
        with self._input_condition:
            self._input_sequence += 1
            if _PERF_DIAGNOSTICS:
                diag = self._input_diag.setdefault(int(channel), {
                    "publish": 0, "overwrite": 0, "dispatch": 0, "error": 0,
                    "age_us": 0.0, "max_age_us": 0.0,
                    "callback_us": 0.0, "max_callback_us": 0.0,
                })
                diag["publish"] += 1
                if key in self._input_slots:
                    diag["overwrite"] += 1
            overwritten = key in self._input_slots
            self._input_slots[key] = (
                now, self._input_sequence, tuple(callbacks), bytes(payload))
            # Consumers are channel-affine; wake all so the matching channel is
            # never left asleep behind an unrelated consumer.
            self._input_condition.notify_all()
        self._note_input(channel, now, overwritten)

    def _take_next_input_locked(self, channel):
        keys = [key for key in self._input_slots if key[0] == channel]
        if not keys:
            return None
        keys.sort()
        key = keys[0]
        if self._input_rr_cursor is not None:
            for candidate in keys:
                if candidate > self._input_rr_cursor:
                    key = candidate
                    break
        self._input_rr_cursor = key
        return key, self._input_slots.pop(key)

    def _input_consumer_loop(self, channel):
        # Keep input above normal but below USB audio workers (priority 2).
        _set_current_thread_priority(1)
        while True:
            with self._input_condition:
                while (not self._input_consumer_stop and
                       not any(key[0] == channel for key in self._input_slots)):
                    self._input_condition.wait(timeout=0.5)
                if self._input_consumer_stop:
                    return
                selected = self._take_next_input_locked(channel)
            if selected is None:
                continue
            (channel, uuid_text), (published, _sequence, callbacks, payload) = selected
            callback_started = time.perf_counter() if _PERF_DIAGNOSTICS else 0.0
            callback_errors = 0
            for callback in callbacks:
                try:
                    callback(None, bytearray(payload))
                except Exception:
                    callback_errors += 1
                    logger.exception(
                        "ESP32-S3 input callback failed channel=%d uuid=%s",
                        channel, uuid_text)
            if _PERF_DIAGNOSTICS:
                callback_finished = time.perf_counter()
                with self._input_condition:
                    diag = self._input_diag.setdefault(channel, {
                        "publish": 0, "overwrite": 0, "dispatch": 0, "error": 0,
                        "age_us": 0.0, "max_age_us": 0.0,
                        "callback_us": 0.0, "max_callback_us": 0.0,
                    })
                    age_us = (callback_started - published) * 1_000_000.0
                    callback_us = (callback_finished - callback_started) * 1_000_000.0
                    diag["dispatch"] += 1
                    diag["error"] += callback_errors
                    diag["age_us"] += age_us
                    diag["max_age_us"] = max(diag["max_age_us"], age_us)
                    diag["callback_us"] += callback_us
                    diag["max_callback_us"] = max(diag["max_callback_us"], callback_us)
                    snapshots = self._maybe_log_input_diagnostics_locked()
                self._emit_input_diagnostics(snapshots)
            # Bound bursts and give priority-2 audio workers an immediate chance
            # to run when both Joy-Con channels are continuously active.
            time.sleep(0)

    def _maybe_log_input_diagnostics_locked(self):
        if not _PERF_DIAGNOSTICS:
            return None
        now = time.perf_counter()
        if now - self._input_diag_t0 < 1.0:
            return None
        snapshots = []
        for channel, diag in sorted(self._input_diag.items()):
            dispatch = max(1, diag["dispatch"])
            snapshots.append((
                channel, diag["publish"], diag["overwrite"], diag["dispatch"],
                diag["age_us"] / dispatch, diag["max_age_us"],
                diag["callback_us"] / dispatch, diag["max_callback_us"],
                diag["error"],
            ))
        self._input_diag.clear()
        self._input_diag_t0 = now
        return snapshots

    def _emit_input_diagnostics(self, snapshots):
        if not snapshots:
            return
        for snapshot in snapshots:
            (channel, publish, overwrite, dispatch, avg_age_us, max_age_us,
             avg_callback_us, max_callback_us, errors) = snapshot
            logger.info(
                "ESP32-INPUT ch=%d publish=%d overwrite=%d dispatch=%d "
                "age_avg=%.0fus age_max=%.0fus callback_avg=%.0fus "
                "callback_max=%.0fus errors=%d",
                channel, publish, overwrite, dispatch, avg_age_us, max_age_us,
                avg_callback_us, max_callback_us, errors)

    def _queue_text_response(self, data):
        if not data:
            return
        text = bytes(data).decode("utf-8", errors="ignore")
        text = re.sub(r"\x1b\[[0-9;]*m", "", text).strip()
        if "{" not in text and "}" not in text:
            logger.debug("ESP32-S3 raw: %s", text)
            return
        start = text.find("{")
        if start < 0:
            start = 0
        end = text.rfind("}")
        if end >= start:
            text = text[start:end + 1]
        else:
            text = text[start:]
        if text:
            if '"cmd":"m12"' in text:
                try:
                    self._handle_m12_event(json.loads(text))
                except Exception:
                    logger.debug("Failed to parse ESP32-S3 M12 reply: %s", text, exc_info=True)
                return
            if ('"cmd":"gatt_char"' in text or '"cmd":"gatt_done"' in text):
                try:
                    self._handle_gatt_event(json.loads(text))
                except Exception:
                    logger.debug("Failed to parse ESP32-S3 GATT metadata: %s", text, exc_info=True)
                return
            if ('"cmd":"scan_result"' in text or '"cmd":"connected"' in text
                    or '"cmd":"link_up"' in text or '"cmd":"gatt_ready"' in text
                    or '"cmd":"connect_fail"' in text or '"cmd":"connect_busy"' in text
                    or '"cmd":"disconnected"' in text):
                if self.event_callback:
                    try:
                        self._enqueue_control_dispatch(
                            ("event", self.event_callback, json.loads(text)))
                    except Exception:
                        pass
                # These are event-only; never go into the command response queue
                return
            if '"cmd":"debug"' in text:
                # Firmware debug messages must not pollute the status response queue:
                # send_manager_command("status lite") would return the debug JSON, parse
                # ble_channels=0, and falsely trigger a multi-controller disconnect.
                try:
                    debug_data = json.loads(text)
                    message = str(debug_data.get('msg') or '')
                    if message.startswith('QOS '):
                        logger.debug("ESP32-S3 firmware status: %s", message)
                    else:
                        logger.debug("ESP32-S3 firmware debug: %s", message)
                except Exception:
                    logger.debug("ESP32-S3 firmware debug parse failed: %s", text)
                return
            if '"cmd":"qos"' in text:
                try:
                    qos = json.loads(text)
                    logger.debug("ESP32-S3 firmware status: %s", qos)
                except Exception:
                    logger.debug("ESP32-S3 firmware QoS parse failed: %s", text)
                return
            self._response_queue.put(text)

    def _dispatch_binary_packet(self, data):
        if not data:
            return

        self.last_input_time = time.time()

        # High bit flags command/ack frames. 0x40 flags v2 handle-routed notify
        # frames: <0x40|channel> <handle_le16> <payload...>.
        is_command = bool(data[0] & 0x80)
        has_handle = bool(data[0] & 0x40) and not is_command
        chan_id = data[0] & (0x3F if has_handle else 0x7F)

        if 1 <= chan_id <= MAX_ESP32S3_CHANNELS:
            channel = chan_id - 1
            source_uuid = None
            if has_handle:
                if len(data) < 3:
                    return
                handle = data[1] | (data[2] << 8)
                source_uuid = self._uuid_for_handle(channel, handle)
                report_payload = data[3:]
            else:
                report_payload = data[1:]

            with self._notify_lock:
                channel_callbacks = {
                    uuid: tuple(callbacks)
                    for uuid, callbacks in self._notify_callbacks.get(channel, {}).items()
                }
            for uuid, callbacks in list(channel_callbacks.items()):
                uuid_text = str(uuid).lower()
                if source_uuid is not None and uuid_text != source_uuid:
                    continue
                if is_command and uuid_text.startswith(INPUT_UUID_PREFIX):
                    continue
                if not is_command and source_uuid is None and not uuid_text.startswith(INPUT_UUID_PREFIX):
                    continue
                if is_command:
                    # ACK/command notifications are ordered and must never be
                    # coalesced.  Keep them off the CDC reader nonetheless.
                    self._enqueue_control_dispatch(
                        ("notify", callbacks, bytes(report_payload), channel, uuid_text))
                else:
                    # Ordinary input is state, not an event stream.  Publish only
                    # the latest state so CDC/UDP stalls cannot replay stale input.
                    self._publish_input(
                        channel, source_uuid or uuid_text, report_payload, callbacks)
            return

        if data[0] == NINTENDO_INPUT_REPORT_ID:
            data = data[1:]
        
        with self._notify_lock:
            callbacks = tuple(
                callback
                for uuid, registered in self._notify_callbacks.get(0, {}).items()
                if str(uuid).lower().startswith(INPUT_UUID_PREFIX)
                for callback in registered
            )
        if callbacks:
            self._publish_input(0, INPUT_REPORT_UUID, data, callbacks)

    def _read_loop(self):
        _set_current_thread_priority(2)
        buf = bytearray()
        while not self._read_stop.is_set() and self.is_connected and self.handle:
            try:
                waiting = self.handle.in_waiting
                if waiting:
                    now = time.perf_counter()
                    gap_us = (now - self._cdc_last_drain_end) * 1_000_000.0
                    self._cdc_diag_gap_us += gap_us
                    self._cdc_diag_gap_count += 1
                    self._cdc_diag_gap_max_us = max(self._cdc_diag_gap_max_us, gap_us)
                    self._cdc_diag_backlog_max = max(self._cdc_diag_backlog_max, waiting)
                    if waiting > self._link_diag_backlog_max:
                        self._link_diag_backlog_max = waiting
                    chunk = self.handle.read(waiting or 1024)
                    if chunk:
                        buf.extend(chunk)
                else:
                    chunk = self.handle.read(1)
                    if chunk:
                        buf.extend(chunk)
                if chunk:
                    self._cdc_diag_bytes += len(chunk)
                    self._cdc_diag_reads += 1
                self._cdc_last_drain_end = time.perf_counter()
            except serial.SerialException as e:
                logger.warning("ESP32-S3 Serial read loop error on %s: %s — retrying until recovered", self.port, e)
                if self._try_reopen():
                    logger.info("ESP32-S3 Serial port %s recovered", self.port)
                    buf = bytearray()
                    # Continue the outer while loop with the new handle
                else:
                    # _read_stop was set (graceful shutdown) — exit cleanly
                    if self in ACTIVE_CLIENTS:
                        ACTIVE_CLIENTS.remove(self)
                    break
            except OSError as e:
                logger.warning("ESP32-S3 Serial read loop OS error on %s: %s — retrying until recovered", self.port, e)
                if self._try_reopen():
                    logger.info("ESP32-S3 Serial port %s recovered", self.port)
                    buf = bytearray()
                else:
                    if self in ACTIVE_CLIENTS:
                        ACTIVE_CLIENTS.remove(self)
                    break
            except Exception as e:
                logger.debug("ESP32-S3 Serial read loop transient error on %s: %s", self.port, e)
                time.sleep(0.01)
                continue

            while True:
                nl_idx = buf.find(b"\n")
                hdr_idx = buf.find(b"\xaa\x55")

                if nl_idx != -1 and (hdr_idx == -1 or nl_idx < hdr_idx):
                    line = bytes(buf[:nl_idx + 1])
                    buf = buf[nl_idx + 1:]
                    self._cdc_diag_text += 1
                    self._queue_text_response(line)
                    continue

                if hdr_idx > 0:
                    self._cdc_diag_resync += hdr_idx
                    buf = buf[hdr_idx:]
                    continue

                if hdr_idx == 0:
                    if len(buf) < 3:
                        break

                    frame_len = buf[2]

                    if frame_len >= 2 and len(buf) >= 4 and 1 <= (buf[3] & 0x7F) <= MAX_ESP32S3_CHANNELS:
                        # buf[3] is (channel+1) with the high bit flagging command/ack;
                        # mask 0x7F only for the range check, keep the flag in `data`.
                        total_size = 3 + frame_len
                        if len(buf) < total_size:
                            break
                        data = bytes(buf[3:total_size])
                    elif frame_len <= NINTENDO_REPORT_SIZE and len(buf) >= 4 and 0 <= buf[3] < MAX_ESP32S3_CHANNELS:
                        total_size = 4 + frame_len
                        if len(buf) < total_size:
                            break
                        data = bytes([buf[3] + 1]) + bytes(buf[4:total_size])
                    else:
                        total_size = 2 + 1 + frame_len
                        if len(buf) < total_size:
                            break
                        data = bytes(buf[3:total_size])

                    buf = buf[total_size:]
                    self._dispatch_binary_packet(data)
                    continue

                break

    def _maybe_log_cdc_diagnostics(self):
        return

class MockCharacteristic:
    def __init__(self, uuid, properties, handle=1):
        self.uuid = uuid
        self.properties = properties
        self.handle = int(handle)

class MockService:
    def __init__(self, uuid, characteristics=None):
        self.uuid = uuid
        self.characteristics = characteristics if characteristics is not None else [
            MockCharacteristic(COMMAND_WRITE_UUID, ["write-without-response"], handle=1),
            MockCharacteristic(INPUT_REPORT_UUID, ["notify"], handle=2),
            MockCharacteristic(COMMAND_RESPONSE_UUID, ["notify"], handle=3),
        ]

class ESP32S3ChannelClient:
    def __init__(self, shared_client: ESP32S3SerialClient, channel: int):
        self.shared_client = shared_client
        self.channel = int(channel)
        # When set (merged Joy-Con pair), rumble writes fan out to both channels in one
        # command so both motors fire in-phase from a single dispatch.
        self.mirror_channel = None
        self._fallback_services = [MockService("ab7de9be-89fe-49ad-828f-118f09df7fd2")]

    @property
    def services(self):
        services = self.shared_client.get_channel_services(self.channel)
        return services or self._fallback_services

    @property
    def is_connected(self):
        return self.shared_client.is_connected

    def is_gamecube_channel(self):
        return self.shared_client.channel_is_gamecube(self.channel)

    @property
    def supports_m12(self):
        return self.shared_client.supports_m12

    async def m12_prepare_session(self):
        """M12 Pro: stop the silent FD2 stream and write 01 00 to the session char."""
        return await self.shared_client.m12_setup_stage(self.channel, "session")

    async def m12_enable_native(self, is_left):
        """M12 Pro: write 85 00 to the native descriptor and subscribe the native char."""
        return await self.shared_client.m12_setup_stage(
            self.channel, "native", "l" if is_left else "r")

    async def disconnect(self):
        return

    async def stop_notify(self, _uuid):
        await self.shared_client.stop_channel_notify(self.channel, _uuid)

    async def start_notify(self, _uuid, callback):
        await self.shared_client.start_channel_notify(self.channel, _uuid, callback)

    async def write_gatt_char(self, _uuid, data, response=False):
        await self.shared_client.write_channel_gatt_char(self.channel, _uuid, data, response=response)

    def send_manager_command(self, command: str, timeout=2.0):
        return self.shared_client.send_manager_command(command, timeout=timeout)

    def send_fire_and_forget(self, command: str) -> bool:
        return self.shared_client.send_fire_and_forget(command)

    def send_command_line(self, command: str) -> bool:
        return self.shared_client.send_command_line(command)

def scan_serial_ports():
    ports_by_name = {}

    def port_confidence(name: str, manufacturer: str, device_id: str):
        haystack = " ".join([name, manufacturer, device_id]).upper()
        if any(marker in haystack for marker in (
                "VID_303A&PID_1001", "VID_303A&PID_4001",
                "VID:PID=303A:1001", "VID:PID=303A:4001",
                "303A:1001", "303A:4001")):
            return 90
        if "ESP32" in haystack or "USB JTAG" in haystack:
            return 85
        if "CH343" in haystack or "VID_1A86&PID_55D3" in haystack:
            return 80
        # WCH makes many unrelated UART chips.  In particular, CH340 LED
        # controllers must not be treated as ESP32-S3 boards.
        if "CH340" in haystack:
            return 0
        if "USB SERIAL DEVICE" in haystack or "USB-SERIAL" in haystack:
            return 20
        return 10

    def is_otg_port(name: str, manufacturer: str, device_id: str):
        # Native USB/OTG port (ESP32-S3 built-in, VID 303A) — cannot be auto-flash via esptool DTR/RTS
        haystack = " ".join([name, manufacturer, device_id]).upper()
        return (
            "VID_303A&PID_1001" in haystack
            or "VID_303A&PID_4001" in haystack
            or "VID:PID=303A:1001" in haystack
            or "VID:PID=303A:4001" in haystack
            or "303A:1001" in haystack
            or "303A:4001" in haystack
            or ("USB JTAG" in haystack and "CH343" not in haystack)
        )

    def add_port(port: str, name: str, manufacturer: str, device_id: str,
                 serial_number: str = "", location: str = ""):
        if not port:
            return
        port = port.upper()
        confidence = port_confidence(name, manufacturer, device_id)
        likely = confidence >= 80
        otg = is_otg_port(name, manufacturer, device_id)
        existing = ports_by_name.get(port)
        if existing:
            merged_name = existing.name or name
            merged_manufacturer = existing.manufacturer or manufacturer
            merged_device_id = existing.device_id or device_id
            merged_confidence = port_confidence(
                " ".join(filter(None, (existing.name, name))),
                " ".join(filter(None, (existing.manufacturer, manufacturer))),
                " ".join(filter(None, (existing.device_id, device_id))),
            )
            ports_by_name[port] = PortInfo(
                port,
                merged_name,
                merged_manufacturer,
                merged_device_id,
                merged_confidence >= 80,
                existing.is_otg or otg,
                merged_confidence,
                existing.serial_number or serial_number,
                existing.location or location,
            )
        else:
            ports_by_name[port] = PortInfo(
                port, name, manufacturer, device_id, likely, otg,
                confidence, serial_number, location)

    # pyserial provides the COM path and hardware ID for normal CDC/CH343 boards.
    # Prefer it at startup: WMI's full PnP traversal is comparatively expensive.
    try:
        from serial.tools import list_ports
        for item in list_ports.comports():
            port = str(getattr(item, "device", "") or getattr(item, "name", "") or "")
            name = str(getattr(item, "description", "") or port)
            manufacturer = str(getattr(item, "manufacturer", "") or "")
            device_id = str(getattr(item, "hwid", "") or "")
            serial_number = str(getattr(item, "serial_number", "") or "")
            location = str(getattr(item, "location", "") or "")
            add_port(port, name, manufacturer, device_id, serial_number, location)
    except Exception as e:
        logger.debug(f"ESP32-S3 pyserial port scan failed: {e}")
    # Always enrich pyserial results with WMI.  A low-numbered WCH peripheral
    # must not prevent a generic "USB Serial Device" ESP32 port being seen.
    try:
        wmi = win32com.client.GetObject("winmgmts://./root/cimv2")
        for item in wmi.ExecQuery("SELECT Name,Manufacturer,DeviceID FROM Win32_PnPEntity"):
            name = str(getattr(item, "Name", "") or "")
            match = re.search(r"\((COM\d+)\)", name, re.IGNORECASE)
            if not match:
                continue
            manufacturer = str(getattr(item, "Manufacturer", "") or "")
            device_id = str(getattr(item, "DeviceID", "") or "")
            add_port(match.group(1), name, manufacturer, device_id)
    except Exception as e:
        logger.debug(f"ESP32-S3 serial scan failed: {e}")
    saved_id = str(getattr(CONFIG, "esp32_serial_device_id", "") or "").upper()
    saved_serial = str(getattr(CONFIG, "esp32_serial_number", "") or "").upper()
    saved_location = str(getattr(CONFIG, "esp32_serial_location", "") or "").upper()

    def sort_key(info):
        identity_match = bool(
            (saved_id and saved_id == info.device_id.upper())
            or (saved_serial and saved_serial == info.serial_number.upper())
            or (saved_location and saved_location == info.location.upper()))
        return (-int(identity_match), -info.confidence,
                int(re.sub(r"\D", "", info.port) or "9999"))

    return sorted(ports_by_name.values(), key=sort_key)

def close_all_clients():
    """Close all active ESP32-S3 serial clients so COM port is released for reflashing or replug."""
    for client in list(ACTIVE_CLIENTS):
        try:
            client.close_sync()
        except Exception:
            pass


def shutdown_all_bridges(timeout=2.0):
    """Bring every active ESP32-S3 bridge to a fully idle state before the app exits.

    Stops scanning, disables firmware auto-connect, and drops all BLE links so no
    controller stays connected after the main program closes. The firmware will not
    resume scanning on the resulting disconnect events because scan_mode is now off.
    """
    for client in list(ACTIVE_CLIENTS):
        try:
            if not client.quiesce_and_disconnect(timeout=timeout):
                # Backward-compatible fallback for pre-2.2 firmware.
                client.send_fire_and_forget("scan off")
                client.send_fire_and_forget("auto off")
                client.send_fire_and_forget("ble disconnect")
        except Exception:
            pass

def _active_client_for_port(port: str):
    port = (port or "").upper()
    for client in list(ACTIVE_CLIENTS):
        if getattr(client, "port", "").upper() == port and getattr(client, "is_connected", False):
            return client
    return None

def _send_serial_command_impl(port: str, command="status lite", timeout=1.2):
    active_client = _active_client_for_port(port)
    if active_client is not None:
        return active_client.send_manager_command(command, timeout=timeout)

    handle = None
    try:
        handle = serial.Serial(
            port, baudrate=2000000, timeout=0.1,
            write_timeout=STATUS_WRITE_TIMEOUT_SECONDS)
        payload = (command.strip() + "\n").encode("utf-8")
        deadline = time.monotonic() + max(0.05, float(timeout))

        # A healthy, already-running CDC bridge replies immediately.  The legacy
        # path always slept 500 ms after every temporary COM open, and startup
        # performed that probe repeatedly.  Try once right away, retaining the
        # wake/retry path below for a board that is still enumerating.
        handle.dtr = True
        handle.rts = True
        try:
            handle.reset_output_buffer()
        except Exception:
            pass

        def read_until(read_deadline, chunks):
            while time.monotonic() < read_deadline:
                if handle.in_waiting:
                    text = handle.read(handle.in_waiting).decode("utf-8", errors="replace")
                    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
                    chunks.append(text)
                    combined = "".join(chunks)
                    if '"version"' in combined and '"cmd"' in combined:
                        return combined
                time.sleep(0.01)
            return ""

        chunks = []
        handle.write(payload)
        immediate_reply = read_until(
            min(deadline, time.monotonic() + min(0.12, max(0.0, float(timeout)))),
            chunks,
        )
        if immediate_reply:
            return immediate_reply

        # Preserve the firmware boot/CDC settle allowance only after the fast
        # probe missed.  A single monotonic deadline now bounds all retries.
        wake_remaining = STARTUP_STATUS_WAKE_DELAY_SECONDS - 0.12
        if wake_remaining > 0 and time.monotonic() < deadline:
            time.sleep(min(wake_remaining, max(0.0, deadline - time.monotonic())))

        for attempt in range(STATUS_PROBE_ATTEMPTS):
            if time.monotonic() >= deadline:
                break
            try:
                handle.reset_input_buffer()
            except Exception:
                pass

            handle.write(payload)
            reply = read_until(
                min(deadline, time.monotonic() + STARTUP_STATUS_READ_WINDOW_SECONDS),
                chunks,
            )
            if reply:
                return reply

            if attempt < STATUS_PROBE_ATTEMPTS - 1 and time.monotonic() < deadline:
                time.sleep(min(STATUS_PROBE_RETRY_DELAY_SECONDS, max(0.0, deadline - time.monotonic())))
        return "".join(chunks)
    except Exception as e:
        logger.debug(f"ESP32-S3 serial command failed on {port}: {e}")
        return ""
    finally:
        if handle:
            try:
                handle.close()
            except Exception:
                pass

def send_serial_command(port: str, command="status lite", timeout=1.2):
    # Do not let periodic status polling steal or reset a COM handle while
    # esptool owns it.  This is especially visible in packaged builds where
    # process startup takes longer.
    if FLASH_OPERATION_ACTIVE.is_set():
        return ""
    with SERIAL_OPERATION_LOCK:
        if FLASH_OPERATION_ACTIVE.is_set():
            return ""
        return _send_serial_command_impl(port, command, timeout)

def get_serial_status(port_info: PortInfo | None):
    if not port_info:
        return ""
    text = send_serial_command(port_info.port, "status lite", timeout=1.2)
    if '"version"' in text and '"cmd"' in text:
        return text
    return ""

def _read_json_string(text: str, name: str):
    if not text:
        return ""
    try:
        data = json.loads(text)
        value = data.get(name, "")
        return str(value) if value is not None else ""
    except Exception:
        pass
    matches = re.findall(r'"' + re.escape(name) + r'"\s*:\s*"([^"]*)"', text, re.IGNORECASE)
    return matches[-1] if matches else ""

def _normalize_firmware_version(version: str):
    match = re.search(r"\d+(?:\.\d+){1,3}", version or "")
    return match.group(0) if match else (version or "").strip().lower()

def _app_firmware_version(version: str):
    return _normalize_firmware_version(version)

def get_expected_firmware_version():
    return APP_FIRMWARE_VERSION

def parse_firmware_identity(status_text: str):
    raw_version = _read_json_string(status_text, "version")
    return {
        "version": _app_firmware_version(raw_version),
        "mode": _read_json_string(status_text, "mode"),
        "profile": _read_json_string(status_text, "profile"),
        "build": _read_json_string(status_text, "build"),
    }

def is_expected_firmware(status_text: str, expected_version: str | None = None):
    identity = parse_firmware_identity(status_text)
    version = identity["version"]
    expected = expected_version if expected_version is not None else get_expected_firmware_version()
    return bool(
        version
        and _app_firmware_version(version) == _app_firmware_version(expected)
        and identity["profile"] == EXPECTED_FIRMWARE_PROFILE
        and identity["build"] == EXPECTED_FIRMWARE_BUILD
    )


def is_bridge_firmware(status_text: str):
    """Accept this application's bridge builds, including an older version."""
    identity = parse_firmware_identity(status_text)
    return bool(
        _read_json_string(status_text, "cmd").lower() == "status"
        and identity["profile"] == EXPECTED_FIRMWARE_PROFILE
        and identity["build"] == EXPECTED_FIRMWARE_BUILD
    )

def format_port_label(port_info: PortInfo, verified=False):
    details = port_info.name or port_info.manufacturer or "Serial device"
    if verified:
        suffix = " - Verified ESP32-S3"
    elif port_info.confidence >= 80:
        suffix = " - ESP32-S3 flashing candidate"
    elif port_info.confidence >= 20:
        suffix = " - Unverified flashing candidate"
    else:
        suffix = " - Not an automatic ESP32-S3 candidate"
    return f"{port_info.port} - {details}{suffix}"


def list_bridge_port_candidates():
    """Return every detected COM port in ESP32-likelihood order for the UI."""
    return scan_serial_ports()


def _configured_port(serials, preferred_port=None):
    requested = str(preferred_port or "").upper()
    if not requested and getattr(CONFIG, "esp32_serial_port_mode", "auto") == "manual":
        requested = str(getattr(CONFIG, "esp32_serial_port", "") or "").upper()
    if requested:
        exact = next((item for item in serials if item.port.upper() == requested), None)
        if exact:
            return exact, True
        # Native USB can receive a new COM number while switching between the
        # running CDC firmware and ROM Boot mode.  Follow only the same saved
        # physical USB serial identity; never fall through to an unrelated port.
        saved_serial = str(getattr(CONFIG, "esp32_serial_number", "") or "").upper()
        saved_location = str(getattr(CONFIG, "esp32_serial_location", "") or "").upper()
        same_device = next((item for item in serials
                            if ((saved_serial and item.serial_number.upper() == saved_serial)
                                or (saved_location and item.location.upper() == saved_location))), None)
        return same_device, True

    saved_id = str(getattr(CONFIG, "esp32_serial_device_id", "") or "").upper()
    saved_serial = str(getattr(CONFIG, "esp32_serial_number", "") or "").upper()
    saved_location = str(getattr(CONFIG, "esp32_serial_location", "") or "").upper()
    saved = next((item for item in serials if
                  (saved_id and item.device_id.upper() == saved_id)
                  or (saved_serial and item.serial_number.upper() == saved_serial)
                  or (saved_location and item.location.upper() == saved_location)), None)
    return saved, False


def _remember_verified_port(port_info):
    if port_info is None:
        return
    changed = False
    for key, value in (
            ("esp32_serial_port", port_info.port.upper()),
            ("esp32_serial_device_id", port_info.device_id),
            ("esp32_serial_number", port_info.serial_number),
            ("esp32_serial_location", port_info.location)):
        if getattr(CONFIG, key, "") != value:
            setattr(CONFIG, key, value)
            changed = True
    if changed:
        CONFIG.save_config()


def detect_bridge(preferred_port=None, allow_unverified=False):
    """Detect a running bridge, optionally exposing blank-board flash candidates.

    Normal discovery must leave ``allow_unverified`` false.  Generic serial
    devices are only surfaced inside the user-initiated firmware UI and never
    become controller transports merely because they are the only COM port.
    """
    serials = scan_serial_ports()
    logger.info(
        "ESP32-S3 port candidates: %s",
        ", ".join(
            f"{item.port}[confidence={item.confidence}, otg={item.is_otg}, "
            f"name={item.name or item.manufacturer or 'unknown'}]"
            for item in serials
        ) or "none",
    )
    configured, manual = _configured_port(serials, preferred_port)
    # Manual selection probes exactly one port.  Auto mode probes the remembered
    # device first, then high-confidence boards and finally generic USB serial
    # devices.  Explicit CH340 peripherals are never auto-probed.
    if manual:
        candidates = [configured] if configured else []
    else:
        candidates = []
        if configured:
            candidates.append(configured)
        candidates.extend(p for p in serials
                          if p not in candidates and p.confidence >= 20)
    # Prefer CH343P (UART) ports for flashing; OTG ports cannot be auto-flashed via DTR/RTS
    ch343_candidates = [p for p in candidates if not p.is_otg]
    otg_candidates = [p for p in candidates if p.is_otg]
    otg_only = bool(otg_candidates and not ch343_candidates)

    flash_candidates = ch343_candidates + [p for p in candidates if p not in ch343_candidates]
    serial_port = None
    serial_status_text = ""

    for candidate in flash_candidates:
        status_text = get_serial_status(candidate)
        if status_text and is_bridge_firmware(status_text):
            serial_port = candidate
            serial_status_text = status_text
            _remember_verified_port(candidate)
            break

    unverified_candidate = False
    if serial_port is None and allow_unverified:
        # A manually selected port or a high-confidence ESP32/CH343 may be in
        # bootloader mode and therefore unable to answer the firmware status command.
        # A factory-blank ESP32-S3 cannot answer our firmware status command.  When
        # there is exactly one eligible generic USB serial device, retain it as an
        # unverified flashing candidate.  This is intentionally uniqueness-based:
        # explicit CH340 devices have confidence 0 and multiple generic devices
        # require a manual selection, so an LED controller is never chosen merely
        # because it has a lower COM number.
        if manual and configured:
            serial_port = configured
            unverified_candidate = True
        else:
            high_confidence = [p for p in flash_candidates if p.confidence >= 80]
            generic_candidates = [p for p in flash_candidates if 20 <= p.confidence < 80]
            if high_confidence:
                serial_port = high_confidence[0]
                unverified_candidate = True
            elif len(generic_candidates) == 1:
                serial_port = generic_candidates[0]
                unverified_candidate = True
                logger.info(
                    "Using unique unverified serial device %s as a factory-blank "
                    "ESP32-S3 flashing candidate",
                    serial_port.port,
                )

    expected_version = get_expected_firmware_version()
    identity = parse_firmware_identity(serial_status_text)

    firmware_installed = bool(serial_status_text)
    firmware_current = bool(firmware_installed and is_expected_firmware(serial_status_text, expected_version))
    # OTG CDC port is a valid bridge transport; only auto-flashing is restricted for OTG
    bridge_ready = bool(serial_port and firmware_current)
    usb_present = bool(serial_port)
    firmware_update_required = bool(serial_port and firmware_installed and not firmware_current)
    return BridgeStatus(
        serial_port,
        firmware_installed,
        serial_status_text,
        identity["version"],
        identity["mode"],
        identity["profile"],
        expected_version,
        firmware_current,
        firmware_update_required,
        bridge_ready,
        usb_present,
        serial_port.port if serial_port else None,
        otg_only,
        unverified_candidate,
    )

class ESP32S3Controller(Controller):
    # Bridge round-trips (PC → USB serial → ESP32 → BLE → controller → BLE → ESP32 →
    # USB serial → PC) are slower than direct BLE, especially when other controllers
    # are active. Use a longer command timeout to reduce spurious init failures.
    COMMAND_TIMEOUT: float = 4.0

    def __init__(self, port: str, channel: int = 0, shared_client: ESP32S3SerialClient | None = None):
        channel = int(channel)
        super().__init__(DummyBleDevice(f"ESP32-S3-N16R8-CH{channel + 1}", ESP32S3_LABEL))
        self.port = port
        self.hid_path = port
        self.channel = channel
        self.shared_client = shared_client
        self._owns_client = shared_client is None
        self.client = ESP32S3SerialClient(port) if shared_client is None else ESP32S3ChannelClient(shared_client, channel)
        self.controller_info = ControllerInfo.__new__(ControllerInfo)
        self.controller_info.serial_number = f"ESP32S3-N16R8-CH{channel + 1}"
        self.controller_info.vendor_id = NINTENDO_VENDOR_ID
        self.controller_info.product_id = PRO_CONTROLLER2_PID
        self.controller_info.color1 = b"\x00\x00\x00"
        self.controller_info.color2 = b"\xff\xff\xff"
        self.controller_info.color3 = b"\x00\xc3\xe3"
        self.controller_info.color4 = b"\xff\xff\xff"
        self.stick_calibration = StickCalibrationData(DEFAULT_STICK_CALIBRATION)
        self.second_stick_calibration = StickCalibrationData(DEFAULT_STICK_CALIBRATION)
        self.left_stick_calibration = self.stick_calibration
        self.right_stick_calibration = self.second_stick_calibration
        self.side_buttons_pressed = False
        self.battery_voltage = 3.7
        self.is_esp32s3_bridge = True

    def _read_stopped(self):
        client = self.shared_client if self.shared_client is not None else self.client
        read_stop = getattr(client, "_read_stop", None)
        return bool(read_stop and read_stop.is_set())

    async def initialize(self):
        if hasattr(self.client, "open"):
            self.client.open()
        elif self.shared_client:
            self.shared_client.open()
            
        await super().initialize()
        
    async def connect(self, quit_event=None):
        await self.initialize()
        self.polling_task = asyncio.create_task(self._poll_status())

    async def _poll_status(self):
        while self.interp_running and self.client and not self._read_stopped():
            await asyncio.sleep(1.0)
            if not self.client or not self.interp_running:
                break
            if getattr(self, 'last_input_time', 0) > 0 and time.time() - self.last_input_time < 3.0:
                continue
            
            try:
                reply = await asyncio.to_thread(self.client.send_manager_command, "status lite", timeout=0.5)
            except Exception:
                reply = ""
            try:
                status = json.loads(reply) if reply else {}
                channel_mask = int(status.get("ble_channels", 0))
            except Exception:
                channel_mask = 0
            if not reply or not (channel_mask & (1 << self.channel)):
                if getattr(self, "disconnected_callback", None):
                    logger.info("ESP32-S3 BLE controller disconnected from bridge.")
                    asyncio.create_task(self.disconnected_callback(self))
                break

    async def disconnect(self):
        self.interp_running = False
        if hasattr(self, "polling_task") and self.polling_task:
            self.polling_task.cancel()
        if hasattr(self, "interp_thread") and self.interp_thread.is_alive():
            self.interp_thread.join(timeout=0.5)
        # This class overrides Controller.disconnect() entirely, and a bridged Joy-Con
        # can hold an IR Mouse Raw Input device, so release it here too.
        try:
            self._release_raw_input_device()
            self._release_standard_mouse_buttons()
        except Exception:
            logger.exception("Failed to release the Raw Input virtual mouse")
        try:
            keyboard_output.release_source(self._keyboard_source_prefix)
        except Exception:
            logger.exception("Failed to release virtual keyboard inputs")
        if self.client:
            try:
                if self._owns_client:
                    # Standalone single-controller client owns the whole bridge.
                    self.client.send_fire_and_forget("auto off")
                    self.client.send_fire_and_forget("ble disconnect")
                else:
                    # Shared bridge client: drop only THIS controller's BLE channel so
                    # the firmware actually disconnects the physical controller instead
                    # of keeping it connected (the channel is then free to be re-detected).
                    self.shared_client.send_fire_and_forget(f"disc {self.channel}")
            except Exception:
                logger.debug("ESP32-S3 BLE disconnect command failed", exc_info=True)
            if self._owns_client:
                await self.client.disconnect()
            self.client = None


    async def set_vibration(self, vibration: VibrationData, *args, **kwargs):
        return await Controller.set_vibration(self, vibration, *args, **kwargs)

    async def play_vibration_preset(self, preset_id: int):
        del preset_id
        return


async def create_esp32s3_controller(quit_event=None):
    bridge = detect_bridge()
    if not bridge or not bridge.serial_port:
        raise RuntimeError("ESP32-S3 N16R8 firmware COM port was not detected.")
    controller = ESP32S3Controller(bridge.serial_port.port)
    await controller.connect(quit_event)
    return controller

import subprocess

_STAGED_ESP32S3_ROOT = None

def _esp32s3_root():
    """Return the folder that holds the esp32s3 tools/firmware to run from.

    Standalone .exe build: the bundled location (get_driver_path).

    MSIX-packaged build: a writable copy under %LOCALAPPDATA%. The package installs
    to C:\\Program Files\\WindowsApps\\... which is read-only with restrictive ACLs;
    launching the bundled PyInstaller-onefile esptool.exe from there is unreliable
    under the MSIX container (self-extraction/startup delay makes esptool miss the
    reset->sync window -> "Could not enter flashing mode"). Staging the whole tree to
    a normal writable dir and running from there avoids that. Copied once per process.
    """
    global _STAGED_ESP32S3_ROOT
    try:
        from utils import is_packaged
        packaged = is_packaged()
    except Exception:
        packaged = False
    if not packaged:
        return get_driver_path("esp32s3")

    if _STAGED_ESP32S3_ROOT and os.path.exists(os.path.join(_STAGED_ESP32S3_ROOT, "tools", "esptool.exe")):
        return _STAGED_ESP32S3_ROOT

    import shutil
    src = get_driver_path("esp32s3")
    version_seed = os.path.join(src, "firmware", "v5.9", "firmware_manifest.json")
    digest = hashlib.sha256()
    for fingerprint_path in (version_seed, os.path.join(src, "tools", "esptool.exe")):
        with open(fingerprint_path, "rb") as fingerprint_file:
            for chunk in iter(lambda: fingerprint_file.read(1024 * 1024), b""):
                digest.update(chunk)
    base = os.path.join(
        os.environ.get("LOCALAPPDATA", os.environ.get("TEMP", os.path.expanduser("~"))),
        "Switch 2 Connect", "esp32s3_runtime",
    )
    target = os.path.join(base, f"fw-{APP_FIRMWARE_VERSION}-{digest.hexdigest()[:12]}")
    staged_tool = os.path.join(target, "tools", "esptool.exe")
    staged_manifest = os.path.join(target, "firmware", "v5.9", "firmware_manifest.json")
    try:
        if not (os.path.isfile(staged_tool) and os.path.isfile(staged_manifest)):
            os.makedirs(base, exist_ok=True)
            temporary = target + f".tmp-{os.getpid()}-{threading.get_ident()}"
            shutil.rmtree(temporary, ignore_errors=True)
            shutil.copytree(src, temporary)
            if not (os.path.isfile(os.path.join(temporary, "tools", "esptool.exe"))
                    and os.path.isfile(os.path.join(temporary, "firmware", "v5.9", "firmware_manifest.json"))):
                raise RuntimeError("staged ESP32-S3 assets failed validation")
            try:
                os.replace(temporary, target)
            except FileExistsError:
                shutil.rmtree(temporary, ignore_errors=True)
        _STAGED_ESP32S3_ROOT = target
        logger.info("ESP32-S3 packaged runtime: source=%s staged=%s", src, target)
        return target
    except Exception as e:
        # Fall back to the bundled location; flashing may still work in some setups.
        logger.error("Failed to stage ESP32-S3 assets to %s: %s", target, e)
        return src

def get_firmware_root():
    return os.path.join(_esp32s3_root(), "firmware", "v5.9")

def get_esptool_path():
    return os.path.join(_esp32s3_root(), "tools", "esptool.exe")

def get_flash_log_path():
    base = os.path.join(
        os.environ.get("LOCALAPPDATA", os.environ.get("TEMP", os.path.expanduser("~"))),
        "Switch 2 Connect", "logs",
    )
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        pass
    return os.path.join(base, "esp32_flash.log")

# Start the flash log again above this size; it is appended to on every flash.
FLASH_LOG_MAX_BYTES = 256 * 1024

def flash_log(message):
    """Append a line to the ESP32-S3 flash log so the actual esptool output can be
    inspected after a failure (the GUI error dialog hides esptool's detail, and
    there is no console in the windowed/MSIX build). Best-effort; never raises."""
    try:
        path = get_flash_log_path()
        full = os.path.exists(path) and os.path.getsize(path) > FLASH_LOG_MAX_BYTES
        with open(path, "w" if full else "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass

def load_firmware_manifest():
    manifest_path = os.path.join(get_firmware_root(), "firmware_manifest.json")
    with open(manifest_path, "r", encoding="utf-8-sig") as f:
        return json.load(f)

def _run_esptool(args, progress=None, timeout=None):
    esptool = get_esptool_path()
    try:
        from utils import is_packaged
        packaged = is_packaged()
    except Exception:
        packaged = False
    flash_log(f"--- run esptool (packaged={packaged}) ---")
    flash_log(f"exe: {esptool} (exists={os.path.exists(esptool)})")
    flash_log("cmd: esptool " + " ".join(args))
    if not os.path.exists(esptool):
        flash_log(f"ERROR: Missing esptool.exe: {esptool}")
        raise FileNotFoundError(f"Missing esptool.exe: {esptool}")
    cmd = [esptool] + args
    if progress:
        progress("esptool " + " ".join(args))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
    )
    lines = []
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            lines.append(line)
            flash_log("  " + line)
            if progress:
                progress(line)
                lower_line = line.lower()
                if "connecting" in lower_line:
                    progress({"percent": 15, "message": line})
                elif "chip is esp32-s3" in lower_line:
                    progress({"percent": 22, "message": line})
                elif "erasing flash" in lower_line:
                    progress({"percent": 35, "message": line})
                elif "chip erase completed successfully" in lower_line:
                    progress({"percent": 95, "message": line})
                match = re.search(r"\((\d{1,3})\s*%\)", line)
                if match:
                    percent = max(0, min(100, int(match.group(1))))
                    progress({"write_percent": percent, "message": line})
        proc.wait(timeout=timeout)
    except Exception as e:
        flash_log(f"EXCEPTION while running esptool: {e}")
        try:
            proc.kill()
        except Exception:
            pass
        raise
    output = "\n".join(lines)
    flash_log(f"exit code: {proc.returncode}")
    if proc.returncode != 0:
        raise RuntimeError(f"esptool failed with exit code {proc.returncode}\n{output}")
    return output

def _common_esptool_args(port: str, baud: int, no_stub: bool, command: str, before="default_reset", after="hard_reset"):
    args = ["--chip", "esp32s3"]
    if no_stub:
        args.append("--no-stub")
    args += ["-p", port, "-b", str(baud), "--before", before, "--after", after, command]
    return args

def _serial_recovery_hint(port: str, detail: str):
    detail_upper = detail.upper()
    if "WRITE TIMEOUT" in detail_upper:
        reason = (
            "The selected serial port did not respond. It may be the wrong device, "
            "busy in another application, or still re-enumerating in Boot mode."
        )
    elif "ACCESS IS DENIED" in detail_upper or "PERMISSION" in detail_upper:
        reason = "The selected serial port is in use by another application."
    else:
        reason = "The ESP32-S3 ROM bootloader did not answer on the selected port."
    return (
        f"Could not communicate with ESP32-S3 N16R8 on {port}.\n\n"
        f"{reason}\n\n"
        "Try these steps:\n"
        "1. Use the CH343P/UART Type-C port for flashing, not the native USB/OTG HID port.\n"
        "2. Unplug and reconnect the board, then try Repair.\n"
        "3. If it still times out: hold BOOT/IO0, tap RESET/EN once, release BOOT after the log shows Connecting.\n"
        "4. Check that no serial monitor, ESP-IDF monitor, or other app is using the same COM port.\n\n"
        f"Last esptool output:\n{detail}"
    )

def _run_esptool_attempts(attempts, progress=None):
    last_error = None
    for label, args in attempts:
        if progress:
            progress(f"{ESP32S3_LABEL}: {label}")
        try:
            return _run_esptool(args, progress=progress)
        except Exception as e:
            last_error = e
            if progress:
                progress(f"{ESP32S3_LABEL}: {label} failed: {str(e).splitlines()[0]}")
            time.sleep(0.5)
    raise last_error

def _validate_firmware_assets(manifest, firmware_root, profile):
    """Return verified flash assets and fail before esptool can modify a device."""
    root = os.path.realpath(firmware_root)
    assets = profile.get("assets", [])
    if not isinstance(assets, list) or not assets:
        raise RuntimeError(f"Firmware profile has no assets: {profile.get('id', '<unknown>')}")

    expected_offsets = {0x0, 0x8000, 0x10000}
    offsets = set()
    verified = []
    for asset in assets:
        relative_path = asset.get("path")
        expected_hash = str(asset.get("sha256", "")).lower()
        try:
            offset = int(str(asset.get("offset", "")), 0)
        except ValueError as e:
            raise RuntimeError(f"Invalid firmware asset offset: {asset.get('offset')}") from e
        if not relative_path or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise RuntimeError(f"Invalid firmware asset metadata at offset 0x{offset:X}")
        path = os.path.realpath(os.path.join(root, relative_path.replace("/", os.sep)))
        try:
            if os.path.commonpath([root, path]) != root:
                raise RuntimeError(f"Firmware asset is outside the firmware directory: {relative_path}")
        except ValueError as e:
            raise RuntimeError(f"Invalid firmware asset path: {relative_path}") from e
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        digest = hashlib.sha256()
        with open(path, "rb") as binary:
            for chunk in iter(lambda: binary.read(1024 * 1024), b""):
                digest.update(chunk)
        actual_hash = digest.hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"Firmware asset checksum mismatch: {relative_path} "
                f"(expected {expected_hash}, got {actual_hash})"
            )
        if offset in offsets:
            raise RuntimeError(f"Duplicate firmware asset offset: 0x{offset:X}")
        offsets.add(offset)
        verified.append({"offset": asset["offset"], "path": path})

    if profile.get("id") == EXPECTED_FIRMWARE_PROFILE and offsets != expected_offsets:
        raise RuntimeError("Production firmware profile must contain 0x0, 0x8000, and 0x10000 assets")
    return verified


def _write_flash_args(manifest, firmware_root, profile, port, baud, no_stub,
                      before="default_reset", verified_assets=None):
    args = _common_esptool_args(port, baud, no_stub, "write_flash", before=before)
    args += ["--flash_mode", manifest.get("flashMode", "dio")]
    args += ["--flash_freq", manifest.get("flashFreq", "80m")]
    args += ["--flash_size", manifest.get("flashSize", "16MB")]
    for asset in verified_assets if verified_assets is not None else _validate_firmware_assets(manifest, firmware_root, profile):
        path = asset["path"]
        args += [asset["offset"], path]
    return args


def release_port(port: str):
    logger.info(f"Releasing COM port {port} before flashing...")
    for client in list(ACTIVE_CLIENTS):
        if client.port == port:
            try:
                client.close_sync()
            except Exception as e:
                logger.debug(f"Failed to close client on {port}: {e}")


def _same_flash_device(candidate, reference):
    """Match a re-enumerated COM port to a previously observed physical board."""
    if candidate is None or reference is None:
        return False
    for field in ("serial_number", "location", "device_id"):
        expected = str(getattr(reference, field, "") or "").upper()
        actual = str(getattr(candidate, field, "") or "").upper()
        if expected and actual and expected == actual:
            return True
    return False


def resolve_flash_port(preferred_port=None, manual=False, preferred_info=None,
                       timeout=2.5, poll_interval=0.15):
    """Resolve a flash port while tolerating Windows USB re-enumeration.

    ESP32-S3 native USB Serial/JTAG ports (VID 303A) are valid esptool ports in
    ROM Boot mode and, on supported boards, can also be reset automatically.
    ``is_otg`` therefore controls UI boot-mode guidance only; it must not remove
    the port from the flashing candidate set.
    """
    preferred = str(preferred_port or getattr(preferred_info, "port", "") or "").upper()
    deadline = time.monotonic() + max(0.0, float(timeout))
    final_error = "Could not find a CH343/USB serial flashing port."

    while True:
        all_serials = scan_serial_ports()
        # Auto mode accepts recognized ESP/CH343 identities and generic USB
        # serial descriptions. Explicit CH340/legacy ports remain available only
        # when the user selected one manually; esptool then verifies ESP32-S3 ROM.
        candidates = [item for item in all_serials if item.confidence >= 20]
        snapshot = [
            (item.port, item.confidence, item.is_otg, item.device_id,
             item.serial_number, item.location)
            for item in all_serials
        ]
        logger.info(
            "ESP32-S3 flash-port resolution: mode=%s preferred=%s ports=%s",
            "manual" if manual else "auto", preferred or "<none>", snapshot,
        )
        try:
            flash_log(
                "flash-port resolution: "
                f"mode={'manual' if manual else 'auto'} "
                f"preferred={preferred or '<none>'} ports={snapshot}"
            )
        except Exception:
            pass

        # Preserve the candidate already shown in the firmware dialog. It is the
        # strongest evidence available for a factory-blank board, which cannot
        # answer the application firmware status command.
        if preferred_info is not None:
            exact = next(
                (item for item in all_serials if item.port.upper() == preferred), None)
            if exact is not None:
                return exact
            physical_matches = [
                item for item in all_serials
                if _same_flash_device(item, preferred_info)
            ]
            if len(physical_matches) == 1:
                logger.info("ESP32-S3 candidate re-enumerated from %s to %s",
                            preferred or "<unknown>", physical_matches[0].port)
                return physical_matches[0]

        if manual:
            match = next(
                (item for item in all_serials if item.port.upper() == preferred), None)
            if match is not None:
                return match
            saved_serial = str(getattr(CONFIG, "esp32_serial_number", "") or "").upper()
            saved_location = str(getattr(CONFIG, "esp32_serial_location", "") or "").upper()
            same_device = [item for item in all_serials if (
                (saved_serial and item.serial_number.upper() == saved_serial)
                or (saved_location and item.location.upper() == saved_location)
            )]
            if len(same_device) == 1:
                logger.info("ESP32-S3 selected device moved from %s to %s",
                            preferred, same_device[0].port)
                return same_device[0]
            final_error = (
                f"The selected flashing port {preferred or '<none>'} is no longer available. "
                "Select its current COM port from Flashing Port."
            )
        else:
            saved_serial = str(getattr(CONFIG, "esp32_serial_number", "") or "").upper()
            saved_location = str(getattr(CONFIG, "esp32_serial_location", "") or "").upper()
            identity_matches = [item for item in candidates if (
                (saved_serial and item.serial_number.upper() == saved_serial)
                or (saved_location and item.location.upper() == saved_location)
            )]
            if len(identity_matches) == 1:
                return identity_matches[0]

            high_confidence = [item for item in candidates if item.confidence >= 80]
            if len(high_confidence) == 1:
                return high_confidence[0]
            if (len(high_confidence) > 1
                    and high_confidence[0].confidence > high_confidence[1].confidence):
                return high_confidence[0]
            if len(candidates) == 1:
                return candidates[0]
            if candidates:
                final_error = (
                    "More than one possible flashing port was found. Select the ESP32-S3 port "
                    "manually from Flashing Port before continuing."
                )
            else:
                final_error = "Could not find a CH343/USB serial flashing port."

        if time.monotonic() >= deadline:
            raise RuntimeError(final_error)
        time.sleep(max(0.01, float(poll_interval)))


def stabilize_flash_port(selected, timeout=2.5):
    """Follow the same USB device when Windows changes its COM number in Boot mode."""
    deadline = time.monotonic() + timeout
    stable_port = None
    stable_count = 0
    while time.monotonic() < deadline:
        # Native USB Serial/JTAG is a valid esptool target in ROM Boot mode.
        # Do not repeat the old resolver bug by filtering it out here.
        candidates = [item for item in scan_serial_ports() if item.confidence > 0]
        match = None
        for field in ("serial_number", "location", "device_id"):
            value = str(getattr(selected, field, "") or "").upper()
            matches = [item for item in candidates if value and str(getattr(item, field, "") or "").upper() == value]
            if len(matches) == 1:
                match = matches[0]
                break
        if match is None:
            match = next((item for item in candidates if item.port.upper() == selected.port.upper()), None)
        if match:
            if stable_port == match.port:
                stable_count += 1
            else:
                stable_port, stable_count = match.port, 1
            selected = match
            if stable_count >= 2:
                logger.info("ESP32-S3 flash port stabilized on %s", match.port)
                return match
        time.sleep(0.15)
    logger.info("ESP32-S3 flash port stabilization timed out; using %s", selected.port)
    return selected


def _flash_firmware_impl(port: str, mode="install", profile_id=EXPECTED_FIRMWARE_PROFILE, progress=None):
    # Snapshot identity before esptool resets/re-enumerates the USB device.  It is
    # deliberately not trusted or persisted unless ROM validation and writing
    # complete successfully below.
    selected_port_info = next(
        (item for item in scan_serial_ports() if item.port.upper() == port.upper()),
        None,
    )
    release_port(port)
    time.sleep(0.5) # Give the OS time to release the handle completely
    
    manifest = load_firmware_manifest()
    firmware_root = get_firmware_root()
    baud = 115200 if mode == "repair" else 460800
    no_stub = mode == "repair"

    if mode in ("delete", "erase"):
        if progress:
            progress({"percent": 8, "message": f"Connecting to ESP32-S3 on {port}"})
        if progress:
            progress(f"{ESP32S3_LABEL}: erasing flash")
        try:
            _run_esptool_attempts([
                ("erase using automatic reset (stub)", _common_esptool_args(port, 460800, False, "erase_flash")),
                ("erase using manual bootloader mode (stub)", _common_esptool_args(port, 115200, False, "erase_flash", before="no_reset")),
                ("erase using 115200 baud recovery (stub)", _common_esptool_args(port, 115200, False, "erase_flash")),
            ], progress=progress)
        except Exception as e:
            raise RuntimeError(_serial_recovery_hint(port, str(e))) from e
        if progress:
            progress({"percent": 100, "message": "Erase completed"})
        return

    profile = next((p for p in manifest.get("profiles", []) if p.get("id") == profile_id), None)
    if profile is None:
        raise RuntimeError(f"Firmware profile not found: {profile_id}")
    verified_assets = _validate_firmware_assets(manifest, firmware_root, profile)

    if progress:
        progress({"percent": 8, "message": f"Connecting to ESP32-S3 on {port}"})
        progress(f"{ESP32S3_LABEL}: flashing {profile.get('label', profile_id)}")
    # Do not run a separate chip_id command here.  --chip esp32s3 makes esptool
    # verify the ROM target before writing, in the same process and bootloader
    # session.  The former chip_id process hard-reset the board on exit and forced
    # factory-blank/MSIX installs to find and enter Boot mode a second time.
    try:
        _run_esptool_attempts([
            ("write flash using automatic reset", _write_flash_args(manifest, firmware_root, profile, port, baud, no_stub, verified_assets=verified_assets)),
            ("write flash using 115200 baud recovery", _write_flash_args(manifest, firmware_root, profile, port, 115200, False, verified_assets=verified_assets)),
            ("write flash using manual bootloader mode", _write_flash_args(manifest, firmware_root, profile, port, 115200, False, before="no_reset", verified_assets=verified_assets)),
        ], progress=progress)
    except Exception as e:
        raise RuntimeError(_serial_recovery_hint(port, str(e))) from e
    # A successful --chip esp32s3 write is authoritative ROM-level validation.
    # Persist hardware identity only now (or when bridge firmware answered above),
    # never when the user merely selected an unverified serial device.
    verified_port = next(
        (item for item in scan_serial_ports() if item.port.upper() == port.upper()),
        selected_port_info,
    )
    if verified_port is not None:
        _remember_verified_port(verified_port)
    if progress:
        # Deliberately match the 1.1 completion boundary: a successful esptool write
        # is installation success. CDC identity is checked after the user re-plugs,
        # when Windows has finished re-enumerating the device.
        progress({"percent": 100, "message": "Firmware flashing completed"})


def flash_firmware(port: str, mode="install", profile_id=EXPECTED_FIRMWARE_PROFILE, progress=None):
    with SERIAL_OPERATION_LOCK:
        FLASH_OPERATION_ACTIVE.set()
        try:
            return _flash_firmware_impl(port, mode=mode, profile_id=profile_id, progress=progress)
        finally:
            FLASH_OPERATION_ACTIVE.clear()
