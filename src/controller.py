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

import bleak
from bleak import BleakScanner, BleakClient, BleakGATTCharacteristic, BleakError
from bleak.backends.device import BLEDevice
import asyncio
BLE_CONNECTION_LOCK = asyncio.Lock()
import logging
import bluetooth
import win32api
import win32con
from dataclasses import dataclass
import ctypes
import time
import threading
import functools
import math
import struct
from windows_ble_parameters import preferred_connection_parameters_supported
import imufusion
import numpy as np
import os
import sys
_PERF_DIAGNOSTICS = os.environ.get('SWITCH2_PERF_DIAGNOSTICS', '0') == '1'


def _fit_full_soft_iron_calibration(samples):
    """Fit a full ellipsoid and return a bias/matrix only when well-conditioned."""
    quality = {"model": "full-ellipsoid-v1", "valid": False}
    try:
        points = np.asarray(samples, dtype=np.float64)
        if points.ndim != 2 or points.shape[1] != 3 or len(points) < 500:
            quality["reason"] = "insufficient-samples"
            quality["sample_count"] = int(len(points)) if points.ndim else 0
            return None, None, quality
        points = points[np.all(np.isfinite(points), axis=1)]
        quality["sample_count"] = int(len(points))
        if len(points) < 500:
            quality["reason"] = "insufficient-finite-samples"
            return None, None, quality

        minimum = np.min(points, axis=0)
        maximum = np.max(points, axis=0)
        midpoint = (minimum + maximum) * 0.5
        radii = (maximum - minimum) * 0.5
        if np.min(radii) <= 25.0:
            quality["reason"] = "insufficient-axis-range"
            return None, None, quality
        scale = float(np.mean(radii))
        u = (points - midpoint) / scale
        x, y, z = u[:, 0], u[:, 1], u[:, 2]
        design = np.column_stack((
            x * x, y * y, z * z,
            2.0 * x * y, 2.0 * x * z, 2.0 * y * z,
            x, y, z,
        ))
        parameters, _, rank, _ = np.linalg.lstsq(
            design, np.ones(len(u)), rcond=None)
        if rank < 9:
            quality["reason"] = "rank-deficient"
            return None, None, quality
        quadratic = np.array((
            (parameters[0], parameters[3], parameters[4]),
            (parameters[3], parameters[1], parameters[5]),
            (parameters[4], parameters[5], parameters[2]),
        ), dtype=np.float64)
        linear = parameters[6:9]
        center_u = -0.5 * np.linalg.solve(quadratic, linear)
        denominator = 1.0 + float(center_u @ quadratic @ center_u)
        if not math.isfinite(denominator) or denominator <= 1e-9:
            quality["reason"] = "invalid-ellipsoid-scale"
            return None, None, quality
        shape = (quadratic / denominator + quadratic.T / denominator) * 0.5
        eigenvalues, eigenvectors = np.linalg.eigh(shape)
        if np.min(eigenvalues) <= 1e-9:
            quality["reason"] = "non-positive-ellipsoid"
            return None, None, quality
        matrix_condition = math.sqrt(float(np.max(eigenvalues) / np.min(eigenvalues)))
        if matrix_condition > 3.0:
            quality["reason"] = "ill-conditioned"
            quality["matrix_condition"] = matrix_condition
            return None, None, quality

        center = midpoint + scale * center_u
        unit_correction = eigenvectors @ np.diag(np.sqrt(eigenvalues)) @ eigenvectors.T
        target_radius = float(np.mean(radii))
        correction = unit_correction * (target_radius / scale)
        corrected = (points - center) @ correction.T
        magnitudes = np.linalg.norm(corrected, axis=1)
        median_magnitude = float(np.median(magnitudes))
        relative = magnitudes / max(1e-9, median_magnitude) - 1.0
        rms_residual = float(math.sqrt(np.mean(relative * relative)))
        p95_residual = float(np.percentile(np.abs(relative), 95.0))
        centered = points - center
        octants = set(tuple(row >= 0.0) for row in centered)
        quality.update({
            "matrix_condition": matrix_condition,
            "reference_magnitude_lsb": median_magnitude,
            "rms_relative_residual": rms_residual,
            "p95_relative_residual": p95_residual,
            "octant_count": len(octants),
            "axis_radii": radii.tolist(),
        })
        if len(octants) < 7:
            quality["reason"] = "insufficient-orientation-coverage"
            return None, None, quality
        if rms_residual > 0.08 or p95_residual > 0.15:
            quality["reason"] = "excessive-fit-residual"
            return None, None, quality
        quality["valid"] = True
        quality["reason"] = None
        return center.tolist(), correction.tolist(), quality
    except (ArithmeticError, ValueError, TypeError, np.linalg.LinAlgError) as exc:
        quality["reason"] = f"fit-error:{type(exc).__name__}"
        return None, None, quality
# Temporary hardware diagnostics for comparing a Joy-Con in the magnetic grip
# with normal IR Mouse use. Enabled by default for the measurement build; set
# SWITCH2_IR_DIAGNOSTICS=0 before launch to silence it.
_IR_SENSOR_DIAGNOSTICS = os.environ.get('SWITCH2_IR_DIAGNOSTICS', '0') != '0'
import timer_resolution
from config import IN_APP_GYRO_TOKEN, GYRO_ALWAYS_ACTIVE_KEY, CONFIG, SWITCH_BUTTONS, GYRO_LOCK_TOKEN, MODE_SHIFT_TOKEN, normalize_dampening_inputs, MOUSE_CLICK_BACK_BUTTON_TOKENS, TRACKPAD_CLICK_MODE_BASE
from trackpad_click import TrackpadClickSequencer
import power_saving
power_saving.notify_mode_changed()
from utils import (
    apply_calibration_to_axis, apply_radial_deadzone, get_stick_xy, press_or_release_mouse_button,
    reverse_bits, signed_looping_difference_16bit, to_hex, decodeu, decodes, 
    convert_mac_string_to_value, vector_normalize, vector_cross,
    quaternion_rotate_vector,
    show_notification, force_ui_update, trigger_change_profile,
    trigger_switch_profile
)
import utils
import raw_input_mouse
import keyboard_output
from gyro import (
    GYRO_PHASE0_RECORDER,
    IN_APP_HORIZON_PIPELINE_MODE,
    INAPP_MOTION_MAG_CLOSURE_MODE,
    PASSTHROUGH_MOTION_MAG_CLOSURE_MODE,
    S2_ACCEL_LSB_PER_G,
    S2_GYRO_LSB_PER_DPS_JOYCON,
    S2_GYRO_LSB_PER_DPS_PRO,
    MotionMagneticClosureConsumer,
    PassthroughHeadingOutputFilter,
    PassthroughMovingYawBiasConsumer,
    V2AhrsShadow,
    V2_OUTPUT_MODES,
    apply_passthrough_heading_correction,
    apply_world_yaw_bias_correction,
    apply_world_yaw_rate_correction,
    build_v2_accelerometer_output,
    build_v2_gyro_output,
    build_in_app_horizon_output,
    canonicalize_sensor_frame,
    quaternion_heading_deg,
    select_motion_magnetic_closure,
    validate_soft_iron_matrix,
)
from ir_mouse_activation import (
    IR_MOUSE_FREE_SECONDS, IR_MOUSE_VERIFY_BINS,
    IrMouseActivationState, advance_ir_mouse_activation,
)

# Non-blocking logging: every thread's logger call only enqueues a record (O(1), no
# I/O), and a dedicated listener thread does the actual console write.  A synchronous
# StreamHandler holds the handler lock across the console write, so when the Windows
# console stalls (full-screen game starving redraws, or QuickEdit text-selection
# freezing all writers), ANY thread's emit blocks — including the single USBIP recv
# thread, which then stops reading ISO OUT submits and the audio endpoint halt-storms.
import atexit as _atexit
import queue as _queue
from logging.handlers import (
    QueueHandler as _QueueHandler,
    QueueListener as _QueueListener,
)

_log_queue = _queue.SimpleQueue()          # unbounded; put() never blocks
_console_handler = logging.StreamHandler()
_console_handler.setFormatter(logging.Formatter(
    fmt='%(asctime)s.%(msecs)03d %(levelname)s:%(name)s:%(message)s',
    datefmt='%H:%M:%S'))


_root_logger = logging.getLogger()
for _h in list(_root_logger.handlers):
    _root_logger.removeHandler(_h)
_root_logger.addHandler(_QueueHandler(_log_queue))
_root_logger.setLevel(logging.INFO)
_log_listener = _QueueListener(_log_queue, _console_handler, respect_handler_level=True)
_log_listener.start()
_atexit.register(_log_listener.stop)
# Bleak's WinRT scanner logs every received advertisement at DEBUG and is extremely
# noisy; keep it quiet even if the root level is lowered for debugging (matches 0.10.1).
logging.getLogger("bleak").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def toggle_in_app_gyro_tap_latches(latches, edge_keys, now):
    """Flip each Tap trigger's own latch ((mapping_key, side) -> time it turned on)."""
    for edge_key in edge_keys:
        if edge_key in latches:
            del latches[edge_key]
        else:
            latches[edge_key] = now


def select_in_app_gyro_source(tap_latches, hold_since):
    """Return the (mapping_key, side) of the trigger that most recently turned on and is
    still on (a latched Tap trigger / Always Active, or a held Hold trigger), or None."""
    best = None
    best_time = None
    for source_map in (tap_latches, hold_since):
        for source_key, since in (source_map or {}).items():
            if best_time is None or since >= best_time:
                best, best_time = source_key, since
    return best

# --- IMU raw-scale measurement probe -----------------------------------------
# Diagnostic only, off unless S2_IMU_SCALE_PROBE is set in the environment:
#   set S2_IMU_SCALE_PROBE=rest   -> accelerometer LSB/g
#   set S2_IMU_SCALE_PROBE=gyro   -> gyroscope LSB/dps
# Exists because the codebase currently holds three mutually contradictory
# assumptions about the accelerometer scale (16384 LSB/g in the fusion path,
# 4096 in the Cemuhook path, 8192 implied by the DualSense calibration report).
# At most one can be right; this measures which.
_IMU_SCALE_PROBE_MODE = (os.environ.get("S2_IMU_SCALE_PROBE") or "").strip().lower()
# Candidate full-scale ranges for a 16-bit accelerometer.
_IMU_ACCEL_CANDIDATES = ((4096, "+-8g"), (8192, "+-4g"), (16384, "+-2g"))
_IMU_PROBE_LOG_INTERVAL = 1.0   # seconds between report lines
_IMU_PROBE_REST_WINDOW = 3.0    # seconds of samples averaged in 'rest' mode
_IMU_PROBE_BIAS_SECONDS = 2.0   # 'gyro' mode: still-hold before integration starts
_IMU_PROBE_REFERENCE_ROTATION = 360.0   # degrees the operator is asked to rotate

# --- Sensor scale: single source of truth -------------------------------------
# All values below were measured with the probe above, not assumed.
#
# Accelerometer: 4096 LSB/g (+-8g full scale) on BOTH families -- measured
# |a| = 4104 on a Pro 2 and 4090 on a Joy-Con 2 R while resting flat.
# Gyroscope, both confirmed by integrating a known 360 deg rotation on each axis:
# - Pro Controller: ST standard +-2000 dps (70 mdps/LSB -> 1000/70 = 14.285714 LSB/dps)
#   measured 14.111 / 14.325 / 14.266 (Z/Y/X), mean 14.234
# - Joy-Cons: Nintendo standard +-2000 dps (0.06103 dps/LSB -> 16.384 LSB/dps)
#   measured 16.213 / 16.418 / 16.372 (Z/Y/X), mean 16.334

# What the emulated Sony device tells the host its int16 motion fields mean, keyed by
# (driver_type, mode).  Two candidate scales exist in the wild, both from real
# calibration feature reports:
#     16.384 LSB/dps + 8192 LSB/g   (gyro/acc +-8192,  speed 500 -> 0.061035 dps/LSB)
#     20.000 LSB/dps + 10000 LSB/g  (gyro/acc +-10000, speed 500 -> 0.050000 dps/LSB)
#
# DO NOT re-derive this table by reading the calibration reports in
# WinUHid-main/WinUHidDevs/WinUHidPS4.cpp / WinUHidPS5.cpp.  That was tried and gave the
# wrong answer, because those files say what is *advertised*, not what SDL does with it.
# Every value below is MEASURED end-to-end instead:
#
#   gyro  -- rotate the physical controller exactly 360 deg, read the angle the virtual
#            pad reports.  accel -- rest it flat and still, read the magnitude a tester
#            shows in m/s2 (9.8 means that row is correct).
#
#     backend/mode   gyro: 360deg ->   implied   | accel: rest ->  implied
#     USBIP   PS5    360 deg           16.384    | 9.8 m/s2         8192
#     ViGEm   PS4    435-450 deg       16.271    | 10  m/s2         8000
#     WinUHid PS4    450-460 deg       15.824    | 8.0 m/s2        10000
#     WinUHid PS5    300 deg           19.661    | 9.8 m/s2        10000   (old DLL)
#
# The WinUHid PS5 row was measured with an earlier WinUHidDevs.dll that advertised
# +-10000.  The current DLL (built 2026-08-30) advertises +-8192 at speed 500, read from
# feature report 0x05 of the live virtual pad on 2026-12-23.  With 20.0 every pad turned
# 20 / 16.384 = 1.22x too fast, so that entry is now 8192 / 16.384, the same as USBIP.
#
# Pro 2 and Joy-Con 2 gave identical accel readings on every backend, as expected: the
# target is a property of the host's assumption, not of the controller.
#
# ViGEmBus PS4's 8000 is the odd one out.  It was measured, not guessed: with the target
# at 8192 that row read 10 m/s2 on both controllers across two sessions while every other
# row read 9.8, and 8000 is the only round value that reproduces it (8192 -> 10.06).
# The mechanism is unexplained -- ViGEmBus serves the DS4 calibration from its own kernel
# driver (Ds4Pdo.cpp), whose source is not vendored here, so it could not be checked.
#
# The self-consistent model behind the rest of the numbers, for whoever extends this:
#   - WinUHid advertises +-10000 in PS4 mode; WinUHid PS5 and USBIP advertise +-8192.
#   - SDL's DS5 driver derives accel AND gyro from the advertised values.
#   - SDL's DS4 driver derives accel from them but its gyro path effectively IGNORES
#     them, which is why both PS4 backends land on 16.384 despite advertising
#     different calibration.
DS_MOTION_TARGET = {
    #                          accel LSB/g, gyro LSB/dps
    ("USBIP",     "PS5"):      (8192.0,  16.384),
    ("ViGEmBus",  "PS4"):      (8000.0,  16.384),
    ("WinUHid",   "PS4"):      (10000.0, 16.384),
    ("WinUHid",   "PS5"):      (8192.0,  16.384),
}
# Used when driver_type is unknown; 16.384 LSB/dps is what every backend wants.
DS_MOTION_TARGET_DEFAULT = (8192.0, 16.384)


def s2_gyro_lsb_per_dps(controller):
    """Native gyroscope scale of this controller, in LSB per degree/second."""
    return S2_GYRO_LSB_PER_DPS_PRO if controller.is_pro_controller() else S2_GYRO_LSB_PER_DPS_JOYCON


def ds_motion_scale(controller, driver_type, mode):
    """(accel, gyro) multipliers converting native LSBs into DS4/DualSense LSBs.

    Without these the host under-reports motion: a physical 360 deg rotation came
    back as 300 deg on WinUHid PS5 and the accelerometer read ~4 m/s2 instead of
    9.8 on every backend.
    """
    ds_accel, ds_gyro = DS_MOTION_TARGET.get((driver_type, mode), DS_MOTION_TARGET_DEFAULT)
    return (ds_accel / S2_ACCEL_LSB_PER_G,
            ds_gyro / s2_gyro_lsb_per_dps(controller))

def _set_current_thread_priority(level):
    try:
        if os.name == "nt" and not power_saving.is_full():
            kernel32 = ctypes.windll.kernel32
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(level))
    except Exception:
        pass
JOYCON2_LEFT_PID = 0x2067

USBIP_AUDIO_HAPTIC_RUMBLE_INTERVAL = 0.0166
USBIP_PS5_CONCURRENT_RUMBLE_TEST = True

# Ceiling on a single System-Bluetooth rumble GATT write. The scheduler offers a
# frame every ~7 ms, so anything still outstanding after this has already missed
# several frames and is stalling input delivery on the shared loop rather than
# producing useful haptics.
BT_RUMBLE_WRITE_TIMEOUT = 0.1
# Healthy links complete a rumble write in 11-38 ms; sustained times above this
# mean the BLE write queue is backing up, which is what precedes an input freeze.
# Kept under the timeout above so a degraded-but-completing write still reports.
BT_RUMBLE_WRITE_SLOW_WARN = 0.05
# Seconds between slow-write warnings, so a degraded link reports the problem
# without the logging itself adding load to an already-struggling session.
BT_RUMBLE_WRITE_WARN_INTERVAL = 5.0
# Minimum spacing between System-Bluetooth rumble writes when pacing is enabled.
# One command already carries 3 frames spanning about this long, so holding to it
# costs no haptic coverage while freeing BLE connection events for input.
BT_RUMBLE_MIN_INTERVAL = 0.015
# Seconds between rumble write-rate reports. Logged in both paced and unpaced mode
# so the two can be compared directly from a user's terminal output.
BT_RUMBLE_RATE_LOG_INTERVAL = 1.0

# Controller identification info
NINTENDO_VENDOR_ID = 0x057e
JOYCON2_RIGHT_PID = 0x2066
PRO_CONTROLLER2_PID = 0x2069
NSO_GAMECUBE_CONTROLLER_PID = 0x2073
PRO_CONTROLLER_PID = 0x2009
JOYCON_L_PID = 0x2006
JOYCON_R_PID = 0x2007

def joystick_deadzone_family(product_id):
    if product_id in (JOYCON_L_PID, JOYCON_R_PID, JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID):
        return "joycon"
    if product_id == NSO_GAMECUBE_CONTROLLER_PID:
        return "nso_gamecube_controller"
    return "pro_controller"

def resolve_joystick_deadzone(product_id, joystick_key):
    """Current Profile × Emu Mode physical-stick threshold, independent of layer."""
    side = "left" if joystick_key == "l_joystick" else "right"
    try:
        return CONFIG.get_joystick_deadzone_percent(joystick_deadzone_family(product_id), side) / 100.0
    except Exception:
        return 0.03

CONTROLER_NAMES = {
    JOYCON2_RIGHT_PID: "Joy-con 2 (Right)",
    JOYCON2_LEFT_PID: "Joy-con 2 (Left)",
    PRO_CONTROLLER2_PID: "Pro Controller 2",
    NSO_GAMECUBE_CONTROLLER_PID: "NSO GameCube Controller",
    PRO_CONTROLLER_PID: "Pro Controller",
    JOYCON_L_PID: "Joy-con (Left)",
    JOYCON_R_PID: "Joy-con (Right)"
}

_gc_debug_counter = 0

_GCN_ABXY_LAYOUTS = {
    # Values are internal Switch button names for physical GCN (A, B, X, Y).
    ("xbox", "Xbox"): ("A", "X", "B", "Y"),
    ("xbox", "Switch"): ("A", "B", "X", "Y"),
    ("ps", "Xbox"): ("B", "Y", "A", "X"),
    ("ps", "Switch"): ("B", "A", "Y", "X"),
    ("switch", "Xbox"): ("B", "Y", "A", "X"),
    ("switch", "Switch"): ("A", "B", "X", "Y"),
}


def _gcn_emu_group(simulation_mode):
    if simulation_mode in ("Switch1", "Switch2"):
        return "switch"
    if simulation_mode in ("PS4", "PS5"):
        return "ps"
    return "xbox"


def _gcn_abxy_bits(
    raw_right_pressed,
    raw_down_pressed,
    raw_up_pressed,
    raw_left_pressed,
    simulation_mode,
    abxy_mode,
):
    layout = "Switch" if abxy_mode == "Switch" else "Xbox"
    targets = _GCN_ABXY_LAYOUTS[(_gcn_emu_group(simulation_mode), layout)]
    pressed = (raw_right_pressed, raw_down_pressed, raw_up_pressed, raw_left_pressed)
    buttons = 0
    for is_pressed, target in zip(pressed, targets):
        if is_pressed:
            buttons |= SWITCH_BUTTONS[target]
    return buttons


def _vib_map_y700_to_ble(value: int, direct_gain: float) -> int:
    """Map a y700 raw02 physical amplitude (0..29000) to a BLE 10-bit amplitude (0..1023).

    Extracted from set_vibration() so it is not redefined on every rumble tick.
    Mirrors the original map_y700_switch_amp_to_ble() closure exactly.
    """
    mapped = float(max(0, int(value))) * 1023.0 * direct_gain / 29000.0
    return min(1023, max(0, int(round(mapped))))


def _vib_convert_y700_frame(v, direct_gain: float):
    """Convert a y700 raw02 VibrationData frame through the BLE Switch rumble encoding.

    Matches the original convert_y700_audio_haptic_frame() closure exactly.
    Returns a new VibrationData with BLE-scaled fields.
    """
    high_freq = int(v.hf_freq) & 0x03ff
    low_freq  = int(v.lf_freq) & 0x03ff
    high_amp  = int(v.hf_amp)  & 0xffc0
    low_amp   = int(v.lf_amp)  & 0xffc0

    frame = bytearray(5)
    frame[0] = high_freq & 0xff
    frame[1] = ((high_freq >> 8) & 0x03) | ((high_amp >> 4) & 0xfc)
    frame[2] = ((high_amp >> 12) & 0x0f) | ((low_freq & 0x0f) << 4)
    frame[3] = ((low_freq >> 4) & 0x3f) | (low_amp & 0xc0)
    frame[4] = (low_amp >> 8) & 0xff

    decoded_high_freq = frame[0] | ((frame[1] & 0x03) << 8)
    decoded_high_amp  = ((frame[1] & 0xfc) << 4) | ((frame[2] & 0x0f) << 12)
    decoded_low_freq  = ((frame[2] & 0xf0) >> 4) | ((frame[3] & 0x3f) << 4)
    decoded_low_amp   = (frame[3] & 0xc0) | (frame[4] << 8)

    return VibrationData(
        lf_freq=decoded_low_freq  & 0x01ff,
        lf_amp=_vib_map_y700_to_ble(decoded_low_amp, direct_gain),
        hf_freq=decoded_high_freq & 0x01ff,
        hf_amp=_vib_map_y700_to_ble(decoded_high_amp, direct_gain),
    )


def _vib_merge_ble(*sources) -> "VibrationData":
    """Merge multiple VibrationData sources: summed amplitude, winner frequency.

    Extracted from merge_ble_vibrations() closure. Identical logic.
    """
    active_sources = [s for s in sources if s is not None]
    lf_sources = [s for s in active_sources if int(getattr(s, 'lf_amp', 0)) > 0]
    hf_sources = [s for s in active_sources if int(getattr(s, 'hf_amp', 0)) > 0]
    lf_winner  = max(lf_sources, key=lambda s: int(s.lf_amp)) if lf_sources else None
    hf_winner  = max(hf_sources, key=lambda s: int(s.hf_amp)) if hf_sources else None
    return VibrationData(
        lf_freq=lf_winner.lf_freq if lf_winner is not None else 0x0e1,
        lf_en_tone=lf_winner.lf_en_tone if lf_winner is not None else 0,
        lf_amp=min(1023, max(0, sum(int(getattr(s, 'lf_amp', 0)) for s in active_sources))),
        hf_freq=hf_winner.hf_freq if hf_winner is not None else 0x1e1,
        hf_en_tone=hf_winner.hf_en_tone if hf_winner is not None else 0,
        hf_amp=min(1023, max(0, sum(int(getattr(s, 'hf_amp', 0)) for s in active_sources))),
    )


def _vib_merge_ble_source_aware(base=None, trigger=None, audio=None) -> "VibrationData":
    """Merge amplitudes as before, but choose frequency by source priority.

    Priority per band: trigger, traditional/base, audio. This preserves the
    overlay amplitude behavior while keeping event sources from losing their
    frequency identity to a stronger audio-haptic frame.
    """
    sources = [s for s in (base, trigger, audio) if s is not None]

    def band_winner(attr):
        for source in (trigger, base, audio):
            if source is not None and int(getattr(source, attr, 0)) > 0:
                return source
        return None

    lf_winner = band_winner('lf_amp')
    hf_winner = band_winner('hf_amp')
    return VibrationData(
        lf_freq=lf_winner.lf_freq if lf_winner is not None else 0x0e1,
        lf_en_tone=lf_winner.lf_en_tone if lf_winner is not None else 0,
        lf_amp=min(1023, max(0, sum(int(getattr(s, 'lf_amp', 0)) for s in sources))),
        hf_freq=hf_winner.hf_freq if hf_winner is not None else 0x1e1,
        hf_en_tone=hf_winner.hf_en_tone if hf_winner is not None else 0,
        hf_amp=min(1023, max(0, sum(int(getattr(s, 'hf_amp', 0)) for s in sources))),
    )


# ---------------------------------------------------------------------------
# Derived vibration-config cache
# ---------------------------------------------------------------------------
# Key: (strength, freq_setting, rumble_mode, simulation_mode, is_pro,
#       ignore_freq_scaling, direct_amplitude)
# Value: (lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain)
#
# The cache is per-Controller-instance to avoid cross-instance aliasing, but
# the computation is pure (no side effects) so a module-level helper is fine.

def _compute_vibration_config(
    strength, freq_setting, rumble_mode, simulation_mode, is_pro,
    ignore_freq_scaling, direct_amplitude
):
    """Compute the (lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain)
    tuple for the given controller/config settings.

    This is the exact same logic that was previously inlined at the top of set_vibration()
    on every call.  Moving it here lets callers cache the result by a settings tuple.
    """
    is_switch1 = simulation_mode == "Switch1"

    if ignore_freq_scaling:
        lf_multiplier = 1.3
        hf_multiplier = 1.0 if is_pro else 0.6
    elif is_switch1:
        if is_pro:
            if rumble_mode == "Switch":
                lf_at_5 = 1.0 * (2.6 / 2.6)
                hf_at_5 = 1.2 * (4.0 / 4.0)
                if strength <= 5.0:
                    lf_multiplier = (strength / 5.0) * lf_at_5
                    hf_multiplier = (strength / 5.0) * hf_at_5
                else:
                    t = (strength - 5.0) / 5.0
                    lf_multiplier = lf_at_5 + (2.6 - lf_at_5) * t
                    hf_multiplier = hf_at_5 + (4.0 - hf_at_5) * t
                lf_multiplier = min(2.6, lf_multiplier)
                hf_multiplier = min(4.0, hf_multiplier)
            else:
                target_lf_mult  = (strength / 5.0) * 2.0
                target_hf_scale = (strength / 5.0) * 1.0
                target_lf_mult  *= (2.6 / 2.6)
                target_hf_scale *= (2.0 / 2.0)
                lf_multiplier = min(2.6, target_lf_mult)
                hf_multiplier = min(2.0, target_hf_scale)
        else:
            if rumble_mode == "Switch":
                if strength <= 5.0:
                    lf_multiplier = (strength / 5.0) * 0.504
                    hf_multiplier = (strength / 5.0) * 0.336
                else:
                    t = (strength - 5.0) / 5.0
                    lf_multiplier = 0.504 + (0.84 - 0.504) * t
                    hf_multiplier = 0.336 + (0.56 - 0.336) * t
                lf_multiplier = min(0.84, lf_multiplier)
                hf_multiplier = min(0.56, hf_multiplier)
            else:
                target_lf_mult  = (strength / 5.0) * 2.0
                target_hf_scale = (strength / 5.0) * 1.0
                target_lf_mult  *= 1.0
                target_hf_scale *= 0.5
                lf_multiplier = min(0.84, target_lf_mult)
                hf_multiplier = min(0.56, target_hf_scale)
    elif rumble_mode in ("Switch", "PS5"):
        if is_pro:
            if strength <= 5.0:
                lf_multiplier = (strength / 5.0)
                hf_multiplier = (strength / 5.0) * 0.6
            else:
                t = (strength - 5.0) / 5.0
                lf_multiplier = 1.0 + (2.6 - 1.0) * t
                hf_multiplier = 0.6 + (2.0 - 0.6) * t
            lf_multiplier = min(2.6, lf_multiplier)
            hf_multiplier = min(2.0, hf_multiplier)
        else:
            if strength <= 5.0:
                lf_multiplier = (strength / 5.0) * 0.504
                hf_multiplier = (strength / 5.0) * 0.672
            else:
                t = (strength - 5.0) / 5.0
                lf_multiplier = 0.504 + (0.84 - 0.504) * t
                hf_multiplier = 0.672 + (1.12 - 0.672) * t
            lf_multiplier = min(0.84, lf_multiplier)
            hf_multiplier = min(1.12, hf_multiplier)
    else:
        target_lf_mult  = (strength / 5.0) * 2.0
        target_hf_scale = (strength / 5.0) * 1.0
        if is_pro:
            target_lf_mult  *= (2.6 / 2.6)
            target_hf_scale *= (2.0 / 2.0)
def _hf_mask_at_strength5(hf_mapped, is_pro):
    """High-frequency dynamic mask at Strength=5 (PS5 Emu Mode / Xbox Rumble curve).

    hf_mapped is the 1..10 normalized high-frequency position.  Used by both the Xbox
    rumble path and the Audio-Haptics direct path so the two never diverge.
    """
    if is_pro:
        if hf_mapped <= 5.0:
            return 0.25 - 0.0375 * (hf_mapped - 1.0)
        return 0.1 + 0.028 * (hf_mapped - 5.0)
    if hf_mapped <= 5.0:
        return 0.19 - 0.02375 * (hf_mapped - 1.0)
    return 0.095 + 0.00164 * (hf_mapped - 5.0)


def _vib_map_y700_to_ble(value: int, direct_gain: float) -> int:
    """Map a y700 raw02 physical amplitude (0..29000) to a BLE 10-bit amplitude (0..1023).

    Extracted from set_vibration() so it is not redefined on every rumble tick.
    Mirrors the original map_y700_switch_amp_to_ble() closure exactly.
    """
    mapped = float(max(0, int(value))) * 1023.0 * direct_gain / 29000.0
    return min(1023, max(0, int(round(mapped))))


def _vib_convert_y700_frame(v, direct_gain: float):
    """Convert a y700 raw02 VibrationData frame through the BLE Switch rumble encoding.

    Matches the original convert_y700_audio_haptic_frame() closure exactly.
    Returns a new VibrationData with BLE-scaled fields.
    """
    high_freq = int(v.hf_freq) & 0x03ff
    low_freq  = int(v.lf_freq) & 0x03ff
    high_amp  = int(v.hf_amp)  & 0xffc0
    low_amp   = int(v.lf_amp)  & 0xffc0

    frame = bytearray(5)
    frame[0] = high_freq & 0xff
    frame[1] = ((high_freq >> 8) & 0x03) | ((high_amp >> 4) & 0xfc)
    frame[2] = ((high_amp >> 12) & 0x0f) | ((low_freq & 0x0f) << 4)
    frame[3] = ((low_freq >> 4) & 0x3f) | (low_amp & 0xc0)
    frame[4] = (low_amp >> 8) & 0xff

    decoded_high_freq = frame[0] | ((frame[1] & 0x03) << 8)
    decoded_high_amp  = ((frame[1] & 0xfc) << 4) | ((frame[2] & 0x0f) << 12)
    decoded_low_freq  = ((frame[2] & 0xf0) >> 4) | ((frame[3] & 0x3f) << 4)
    decoded_low_amp   = (frame[3] & 0xc0) | (frame[4] << 8)

    return VibrationData(
        lf_freq=decoded_low_freq  & 0x01ff,
        lf_amp=_vib_map_y700_to_ble(decoded_low_amp, direct_gain),
        hf_freq=decoded_high_freq & 0x01ff,
        hf_amp=_vib_map_y700_to_ble(decoded_high_amp, direct_gain),
    )


def _vib_merge_ble(*sources) -> "VibrationData":
    """Merge multiple VibrationData sources: summed amplitude, winner frequency.

    Extracted from merge_ble_vibrations() closure. Identical logic.
    """
    active_sources = [s for s in sources if s is not None]
    lf_sources = [s for s in active_sources if int(getattr(s, 'lf_amp', 0)) > 0]
    hf_sources = [s for s in active_sources if int(getattr(s, 'hf_amp', 0)) > 0]
    lf_winner  = max(lf_sources, key=lambda s: int(s.lf_amp)) if lf_sources else None
    hf_winner  = max(hf_sources, key=lambda s: int(s.hf_amp)) if hf_sources else None
    return VibrationData(
        lf_freq=lf_winner.lf_freq if lf_winner is not None else 0x0e1,
        lf_en_tone=lf_winner.lf_en_tone if lf_winner is not None else 0,
        lf_amp=min(1023, max(0, sum(int(getattr(s, 'lf_amp', 0)) for s in active_sources))),
        hf_freq=hf_winner.hf_freq if hf_winner is not None else 0x1e1,
        hf_en_tone=hf_winner.hf_en_tone if hf_winner is not None else 0,
        hf_amp=min(1023, max(0, sum(int(getattr(s, 'hf_amp', 0)) for s in active_sources))),
    )


def _vib_merge_ble_source_aware(base=None, trigger=None, audio=None) -> "VibrationData":
    """Merge amplitudes as before, but choose frequency by source priority.

    Priority per band: trigger, traditional/base, audio. This preserves the
    overlay amplitude behavior while keeping event sources from losing their
    frequency identity to a stronger audio-haptic frame.
    """
    sources = [s for s in (base, trigger, audio) if s is not None]

    def band_winner(attr):
        for source in (trigger, base, audio):
            if source is not None and int(getattr(source, attr, 0)) > 0:
                return source
        return None

    lf_winner = band_winner('lf_amp')
    hf_winner = band_winner('hf_amp')
    return VibrationData(
        lf_freq=lf_winner.lf_freq if lf_winner is not None else 0x0e1,
        lf_en_tone=lf_winner.lf_en_tone if lf_winner is not None else 0,
        lf_amp=min(1023, max(0, sum(int(getattr(s, 'lf_amp', 0)) for s in sources))),
        hf_freq=hf_winner.hf_freq if hf_winner is not None else 0x1e1,
        hf_en_tone=hf_winner.hf_en_tone if hf_winner is not None else 0,
        hf_amp=min(1023, max(0, sum(int(getattr(s, 'hf_amp', 0)) for s in sources))),
    )


# ---------------------------------------------------------------------------
# Derived vibration-config cache
# ---------------------------------------------------------------------------
# Key: (strength, freq_setting, rumble_mode, simulation_mode, is_pro,
#       ignore_freq_scaling, direct_amplitude)
# Value: (lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain)
#
# The cache is per-Controller-instance to avoid cross-instance aliasing, but
# the computation is pure (no side effects) so a module-level helper is fine.

def _compute_vibration_config(
    strength, freq_setting, rumble_mode, simulation_mode, is_pro,
    ignore_freq_scaling, direct_amplitude
):
    """Compute the (lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain)
    tuple for the given controller/config settings.

    This is the exact same logic that was previously inlined at the top of set_vibration()
    on every call.  Moving it here lets callers cache the result by a settings tuple.
    """
    is_switch1 = simulation_mode == "Switch1"

    if ignore_freq_scaling:
        lf_multiplier = 1.3
        hf_multiplier = 1.0 if is_pro else 0.6
    elif is_switch1:
        if is_pro:
            if rumble_mode == "Switch":
                lf_at_5 = 1.0 * (2.6 / 2.6)
                hf_at_5 = 1.2 * (4.0 / 4.0)
                if strength <= 5.0:
                    lf_multiplier = (strength / 5.0) * lf_at_5
                    hf_multiplier = (strength / 5.0) * hf_at_5
                else:
                    t = (strength - 5.0) / 5.0
                    lf_multiplier = lf_at_5 + (2.6 - lf_at_5) * t
                    hf_multiplier = hf_at_5 + (4.0 - hf_at_5) * t
                lf_multiplier = min(2.6, lf_multiplier)
                hf_multiplier = min(4.0, hf_multiplier)
            else:
                target_lf_mult  = (strength / 5.0) * 2.0
                target_hf_scale = (strength / 5.0) * 1.0
                target_lf_mult  *= (2.6 / 2.6)
                target_hf_scale *= (2.0 / 2.0)
                lf_multiplier = min(2.6, target_lf_mult)
                hf_multiplier = min(2.0, target_hf_scale)
        else:
            if rumble_mode == "Switch":
                if strength <= 5.0:
                    lf_multiplier = (strength / 5.0) * 0.504
                    hf_multiplier = (strength / 5.0) * 0.336
                else:
                    t = (strength - 5.0) / 5.0
                    lf_multiplier = 0.504 + (0.84 - 0.504) * t
                    hf_multiplier = 0.336 + (0.56 - 0.336) * t
                lf_multiplier = min(0.84, lf_multiplier)
                hf_multiplier = min(0.56, hf_multiplier)
            else:
                target_lf_mult  = (strength / 5.0) * 2.0
                target_hf_scale = (strength / 5.0) * 1.0
                target_lf_mult  *= 1.0
                target_hf_scale *= 0.5
                lf_multiplier = min(0.84, target_lf_mult)
                hf_multiplier = min(0.56, target_hf_scale)
    elif rumble_mode in ("Switch", "PS5"):
        if is_pro:
            if strength <= 5.0:
                lf_multiplier = (strength / 5.0)
                hf_multiplier = (strength / 5.0) * 0.6
            else:
                t = (strength - 5.0) / 5.0
                lf_multiplier = 1.0 + (2.6 - 1.0) * t
                hf_multiplier = 0.6 + (2.0 - 0.6) * t
            lf_multiplier = min(2.6, lf_multiplier)
            hf_multiplier = min(2.0, hf_multiplier)
        else:
            if strength <= 5.0:
                lf_multiplier = (strength / 5.0) * 0.504
                hf_multiplier = (strength / 5.0) * 0.672
            else:
                t = (strength - 5.0) / 5.0
                lf_multiplier = 0.504 + (0.84 - 0.504) * t
                hf_multiplier = 0.672 + (1.12 - 0.672) * t
            lf_multiplier = min(0.84, lf_multiplier)
            hf_multiplier = min(1.12, hf_multiplier)
    else:
        target_lf_mult  = (strength / 5.0) * 2.0
        target_hf_scale = (strength / 5.0) * 1.0
        if is_pro:
            target_lf_mult  *= (2.6 / 2.6)
            target_hf_scale *= (2.0 / 2.0)
            lf_multiplier = min(2.6, target_lf_mult)
            hf_multiplier = min(2.0, target_hf_scale)
        else:
            lf_multiplier = min(0.84, target_lf_mult)
            hf_multiplier = min(1.12, target_hf_scale)

    freq_factor_lf = 1.0
    freq_factor_hf = (freq_setting - 1) * 4 / 81.0
    direct_gain = 1.0
    if direct_amplitude:
        direct_gain = max(0.0, min(8.0, float(strength) / 5.0 * 4.0))

    return lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain


XBOX_HF_MASK_MIN_FREQUENCY = 0x0e1  # 225: Xbox low-frequency reference.
XBOX_HF_MASK_MAX_FREQUENCY = 369    # Xbox Frequency=10 HF ceiling.
IMPULSE_HF_MASK_MAX_FREQUENCY = 481 # Tuned Xbox Impulse Trigger High frequency.
IMPULSE_HF_MASK_MIN_FREQUENCY = 300 # Tuned Xbox Impulse Trigger Low frequency.
IMPULSE_RAW_MIN = 1
IMPULSE_RAW_MAX = 100
IMPULSE_HF_AMP_MAX = 1023
IMPULSE_RAW100_SCALE = 0.6           # Preserve the existing Pro raw=100 ceiling (~614).
IMPULSE_STRENGTH1_RAW1_RATIO = 0.1   # 新 S1 的 raw=1 = 新 S10 的 raw=1 × 0.1
IMPULSE_ROLLOFF_KNEE_RAW = 60        # raw<=60 建立 ×0.5 基準（rolloff 校正）
IMPULSE_ROLLOFF_LOW_SCALE = 0.5      # 低/中段振幅乘數
JOYCON_IMPULSE_DYNAMIC_LOW_SCALE = 0.1
HF_SOURCE_SCALE = 800  # 對應 virtual_controller 解碼 int(800*small_motor/256) 的滿載來源 HF
JOYCON_PHYSICAL_AMPLITUDE_CAP = 1023

_SWITCH_STR10_HF_CAP_CACHE = {}


def _switch_strength10_hf_cap(is_pro):
    """Impulse HF ceiling = Switch Rumble Mode Strength=10 時的 HF 上限（依 is_pro 區分）。"""
    key = bool(is_pro)
    cap = _SWITCH_STR10_HF_CAP_CACHE.get(key)
    if cap is None:
        # hf_multiplier 僅依 strength/is_pro，simulation_mode/freq 不影響
        hf_mult = _compute_vibration_config(10, 10, "Switch", False, is_pro, False, False)[1]
        cap = min(1023, int(HF_SOURCE_SCALE * hf_mult))  # Joy-Con ~896、Pro 1023
        _SWITCH_STR10_HF_CAP_CACHE[key] = cap
    return cap


def _impulse_raw100_scale(is_pro: bool) -> float:
    """Use the Joy-Con Switch/S10 HF ceiling while preserving Pro tuning."""
    if is_pro:
        return IMPULSE_RAW100_SCALE
    return _switch_strength10_hf_cap(False) / IMPULSE_HF_AMP_MAX


def _merge_hf_with_impulse(ordinary_hf: int, impulse_hf: int, is_pro: bool) -> int:
    """Merge the two HF sources under their controller-specific HF ceiling."""
    return min(
        _switch_strength10_hf_cap(is_pro),
        max(0, int(ordinary_hf)) + max(0, int(impulse_hf)),
    )


def _xbox_hf_mask_position(hf_frequency: int) -> float:
    """Project an HF frequency into the existing 225..369 Xbox mask domain."""
    frequency = min(511, max(1, int(hf_frequency)))
    span = max(1, XBOX_HF_MASK_MAX_FREQUENCY - XBOX_HF_MASK_MIN_FREQUENCY)
    position = 1.0 + ((frequency - XBOX_HF_MASK_MIN_FREQUENCY) / span) * 9.0
    return min(10.0, max(1.0, position))


def _xbox_hf_mask_at_frequency(hf_frequency: int, is_pro: bool) -> float:
    """Return the unchanged Xbox Rumble HF mask at an actual 225..369 frequency."""
    return _hf_mask_at_strength5(_xbox_hf_mask_position(hf_frequency), is_pro)


def _extended_impulse_hf_mask_at_frequency(hf_frequency: int, is_pro: bool) -> float:
    """Extend the physical Xbox HF mask from 369 through Impulse High at 481.

    Frequencies through 369 use the existing Xbox Rumble curve unchanged.  The
    370..481 segment continues that curve's final physical-frequency slope;
    this preserves continuity at 369 without remapping the 225..369 domain.
    """
    frequency = min(IMPULSE_HF_MASK_MAX_FREQUENCY, max(1, int(hf_frequency)))
    if frequency <= XBOX_HF_MASK_MAX_FREQUENCY:
        return _xbox_hf_mask_at_frequency(frequency, is_pro)

    tail_start_position = 5.0
    tail_start_frequency = (
        XBOX_HF_MASK_MIN_FREQUENCY
        + (XBOX_HF_MASK_MAX_FREQUENCY - XBOX_HF_MASK_MIN_FREQUENCY)
        * (tail_start_position - 1.0) / 9.0
    )
    tail_start_mask = _hf_mask_at_strength5(tail_start_position, is_pro)
    tail_end_mask = _hf_mask_at_strength5(10.0, is_pro)
    tail_slope = (tail_end_mask - tail_start_mask) / max(
        1.0, XBOX_HF_MASK_MAX_FREQUENCY - tail_start_frequency)
    return tail_end_mask + tail_slope * (frequency - XBOX_HF_MASK_MAX_FREQUENCY)


def _apply_xbox_impulse_hf_mask(v, is_pro: bool):
    """Apply Xbox HF physical-frequency strength ratios to an Impulse frame.

    The complete 225..481 physical-frequency curve is normalized against the
    tuned Impulse High reference at 481.  Raw=100 therefore remains at the
    physical 10-bit ceiling (1023); the mask supplies only the relative
    strength ratio for each lower frequency.
    """
    base_amp = min(1023, max(0, int(getattr(v, 'hf_amp', 0))))
    if base_amp == 0:
        return VibrationData(lf_amp=0, hf_amp=0)

    hf_frequency = min(511, max(1, int(getattr(v, 'hf_freq', 0))))
    mask = _extended_impulse_hf_mask_at_frequency(hf_frequency, is_pro)
    high_reference = _extended_impulse_hf_mask_at_frequency(
        IMPULSE_HF_MASK_MAX_FREQUENCY, is_pro)
    if high_reference <= 0:
        masked_amp = 0
    else:
        masked_amp = int((base_amp * mask / high_reference) + 0.5)

    return VibrationData(
        lf_freq=getattr(v, 'lf_freq', 0x0e1),
        lf_en_tone=getattr(v, 'lf_en_tone', False),
        lf_amp=0,
        hf_freq=hf_frequency,
        hf_en_tone=getattr(v, 'hf_en_tone', False),
        hf_amp=min(1023, max(0, masked_amp)),
    )


def _round_half_up_ratio(numerator: int, denominator: int) -> int:
    return (numerator + denominator // 2) // denominator


def _impulse_dynamic_hf_frequency(raw: int) -> int:
    """Match the raw=1..100 -> 300..481 dynamic-frequency mapping."""
    raw = min(IMPULSE_RAW_MAX, max(IMPULSE_RAW_MIN, int(raw)))
    return _round_half_up_ratio(
        IMPULSE_HF_MASK_MIN_FREQUENCY * (IMPULSE_RAW_MAX - IMPULSE_RAW_MIN)
        + (raw - IMPULSE_RAW_MIN)
          * (IMPULSE_HF_MASK_MAX_FREQUENCY - IMPULSE_HF_MASK_MIN_FREQUENCY),
        IMPULSE_RAW_MAX - IMPULSE_RAW_MIN)


def _joycon_impulse_dynamic_mask_scale(raw: int) -> float:
    """Perceptual correction for Joy-Con's dynamic-frequency response.

    Hardware feedback shows both an over-strong low end and raw=60 at ~408 Hz
    feeling nearly as strong as raw=100 at ~481 Hz.  Retain the low-end ramp to
    the raw=60 knee, then weight it by the requested raw fraction.  Raw=100 keeps
    the calibrated 896 ceiling.
    """
    raw = min(IMPULSE_RAW_MAX, max(IMPULSE_RAW_MIN, int(raw)))
    if raw >= IMPULSE_ROLLOFF_KNEE_RAW:
        low_end_scale = 1.0
    else:
        low_end_scale = JOYCON_IMPULSE_DYNAMIC_LOW_SCALE + (
            1.0 - JOYCON_IMPULSE_DYNAMIC_LOW_SCALE
        ) * ((raw - IMPULSE_RAW_MIN) / (IMPULSE_ROLLOFF_KNEE_RAW - IMPULSE_RAW_MIN))
    return low_end_scale * (raw / IMPULSE_RAW_MAX)


def _impulse_base_hf_amplitude(raw: int, dynamic_frequency: bool, is_pro: bool) -> int:
    """Return the pre-Strength physical HF amplitude for an Impulse raw value."""
    raw = min(IMPULSE_RAW_MAX, max(IMPULSE_RAW_MIN, int(raw)))
    base_amp = _round_half_up_ratio(IMPULSE_HF_AMP_MAX * raw, IMPULSE_RAW_MAX)
    if not dynamic_frequency:
        return base_amp

    hf_frequency = _impulse_dynamic_hf_frequency(raw)
    mask = _extended_impulse_hf_mask_at_frequency(hf_frequency, is_pro)
    high_reference = _extended_impulse_hf_mask_at_frequency(
        IMPULSE_HF_MASK_MAX_FREQUENCY, is_pro)
    if high_reference <= 0:
        return 0
    dynamic_scale = 1.0 if is_pro else _joycon_impulse_dynamic_mask_scale(raw)
    return min(IMPULSE_HF_AMP_MAX, max(
        0, int((base_amp * mask / high_reference * dynamic_scale) + 0.5)))


def _impulse_rolloff(raw: int) -> float:
    """Low/mid-raw amplitude correction: raw<=knee is halved to counter the
    over-strong felt intensity there; ramps back to 1.0 by raw=100 (so raw=100
    keeps its full ceiling)."""
    raw = min(IMPULSE_RAW_MAX, max(IMPULSE_RAW_MIN, int(raw)))
    if raw <= IMPULSE_ROLLOFF_KNEE_RAW:
        return IMPULSE_ROLLOFF_LOW_SCALE
    return IMPULSE_ROLLOFF_LOW_SCALE + (1.0 - IMPULSE_ROLLOFF_LOW_SCALE) * (
        (raw - IMPULSE_ROLLOFF_KNEE_RAW) / (IMPULSE_RAW_MAX - IMPULSE_ROLLOFF_KNEE_RAW))


@functools.lru_cache(maxsize=512)
def _impulse_s10_headroom_curve(raw: int, dynamic_frequency: bool, is_pro: bool) -> int:
    """Strength=10 base amplitude for an Impulse raw value.

    Combines the dynamic-frequency mask shape, the low/mid rolloff correction and
    the raw=100 top-scale, then applies the 10-bit headroom pass (previous+1 plus a
    per-raw ceiling) so a smaller raw never exceeds a larger raw and every raw keeps
    a distinct 10-bit level.  Shared by Joy-Con and Pro (is_pro only selects the mask).
    """
    raw100_scale = _impulse_raw100_scale(is_pro)
    top = IMPULSE_HF_AMP_MAX * raw100_scale
    previous = 0
    out = 0.0
    for sr in range(IMPULSE_RAW_MIN, raw + 1):
        target = (_impulse_base_hf_amplitude(sr, dynamic_frequency, is_pro)
                  * _impulse_rolloff(sr) * raw100_scale)
        headroom_max = top - (IMPULSE_RAW_MAX - sr)
        out = min(headroom_max, max(target, previous + 1))
        previous = out
    return int(out + 0.5)


def _apply_xbox_impulse_strength(raw: int, dynamic_frequency: bool, is_pro: bool,
                                 strength: int) -> int:
    """Map an Impulse raw value to its HF amplitude under the re-ranged Strength model.

    The Strength=10 base curve (mask shape x rolloff x top-scale, headroom-limited)
    is scaled by an overall Strength multiplier: S1 -> 0.1x, S10 -> 1.0x (linear).
    """
    raw = min(IMPULSE_RAW_MAX, max(0, int(raw)))
    if raw == 0:
        return 0
    strength = min(10, max(1, int(strength)))

    s10 = _impulse_s10_headroom_curve(raw, bool(dynamic_frequency), bool(is_pro))
    strength_scale = IMPULSE_STRENGTH1_RAW1_RATIO + (1.0 - IMPULSE_STRENGTH1_RAW1_RATIO) * (
        (strength - 1) / 9.0)
    return min(IMPULSE_HF_AMP_MAX, max(0, int(s10 * strength_scale + 0.5)))


def _scale_impulse_release_amplitude(amplitude: int, release_scale: float) -> int:
    """Apply the time-domain release after all non-linear Impulse tuning."""
    scale = min(1.0, max(0.0, float(release_scale)))
    return max(0, int((max(0, int(amplitude)) * scale) + 0.5))



def normalize_calibration_key(key):
    if not key:
        return ""
    return "".join(ch for ch in str(key).upper() if ch in "0123456789ABCDEF")

def controller_calibration_keys(controller):
    keys = []
    for value in (
        getattr(getattr(controller, 'device', None), 'address', None),
        getattr(getattr(controller, 'controller_info', None), 'mac_address', None),
        getattr(getattr(controller, 'controller_info', None), 'serial_number', None),
    ):
        if value and value not in keys:
            keys.append(value)
        normalized = normalize_calibration_key(value)
        if len(normalized) == 12 and normalized not in keys:
            keys.append(normalized)
    normalized_keys = {normalize_calibration_key(key) for key in keys}
    aliases = getattr(CONFIG, "controller_calibration_aliases", {}) or {}
    if isinstance(aliases, dict):
        for src, targets in aliases.items():
            target_list = targets if isinstance(targets, list) else [targets]
            src_norm = normalize_calibration_key(src)
            target_norms = {normalize_calibration_key(target) for target in target_list}
            if src_norm in normalized_keys:
                for target in target_list:
                    if target and target not in keys:
                        keys.append(target)
                    target_norm = normalize_calibration_key(target)
                    if len(target_norm) == 12 and target_norm not in keys:
                        keys.append(target_norm)
            elif normalized_keys.intersection(target_norms):
                if src and src not in keys:
                    keys.append(src)
                if len(src_norm) == 12 and src_norm not in keys:
                    keys.append(src_norm)
    return keys

def get_calibration_entry(store, controller):
    if not isinstance(store, dict):
        return None
    keys = controller_calibration_keys(controller)
    for key in keys:
        if key in store:
            return store[key]
    normalized_keys = {normalize_calibration_key(key) for key in keys}
    normalized_keys.discard("")
    for stored_key, value in store.items():
        if normalize_calibration_key(stored_key) in normalized_keys:
            return value
    return None

def set_calibration_entry(store, controller, value):
    if not isinstance(store, dict):
        return
    for key in controller_calibration_keys(controller):
        store[key] = value


def apply_magnetometer_calibration_entry(controller, entry) -> bool:
    """Apply legacy or Mag V2 calibration data to any controller transport."""
    if entry is None:
        return False

    if isinstance(entry, dict):
        bias = entry.get("bias", (0.0, 0.0, 0.0))
        try:
            bias = tuple(float(value) for value in bias)
        except (TypeError, ValueError):
            return False
        if len(bias) != 3 or not all(math.isfinite(value) for value in bias):
            return False

        matrix = entry.get("soft_iron_matrix")
        matrix_valid, _matrix_quality = validate_soft_iron_matrix(matrix)
        reference = entry.get("reference_magnitude_lsb")
        if not isinstance(reference, (int, float)):
            fit_quality = entry.get("full_ellipsoid_fit_quality") or {}
            reference = fit_quality.get("reference_magnitude_lsb")
        if not isinstance(reference, (int, float)):
            radii = entry.get("axis_radii") or []
            try:
                finite_radii = [
                    float(value) for value in radii
                    if math.isfinite(float(value)) and float(value) > 1e-6]
                reference = (
                    sum(finite_radii) / len(finite_radii)
                    if len(finite_radii) == 3 else None)
            except (TypeError, ValueError):
                reference = None

        controller.mag_bias = bias
        controller.mag_soft_iron_matrix = matrix if matrix_valid else None
        controller.mag_soft_iron_model = entry.get("soft_iron_model")
        controller.mag_reference_magnitude = (
            float(reference)
            if isinstance(reference, (int, float))
            and math.isfinite(float(reference)) and float(reference) > 1e-6
            else None)
    else:
        try:
            bias = tuple(float(value) for value in entry)
        except (TypeError, ValueError):
            return False
        if len(bias) != 3 or not all(math.isfinite(value) for value in bias):
            return False
        controller.mag_bias = bias
        controller.mag_soft_iron_matrix = None
        controller.mag_soft_iron_model = None
        controller.mag_reference_magnitude = None

    controller.mag_calibration_valid = True
    return True

def ensure_wired_controller_calibration_alias(controller):
    if not getattr(controller, "is_wired_usb", False):
        return
    current_keys = controller_calibration_keys(controller)
    current_norms = {normalize_calibration_key(key) for key in current_keys}
    aliases = getattr(CONFIG, "controller_calibration_aliases", {}) or {}
    if isinstance(aliases, dict):
        for src, targets in aliases.items():
            all_keys = [src] + (targets if isinstance(targets, list) else [targets])
            if current_norms.intersection(normalize_calibration_key(key) for key in all_keys):
                return

    joystick_store = getattr(CONFIG, "joystick_calibration_data", {}) or {}
    candidates = {}
    for key, value in joystick_store.items():
        if not isinstance(value, dict) or "left" not in value or "right" not in value:
            continue
        norm = normalize_calibration_key(key)
        if len(norm) != 12 or norm in current_norms:
            continue
        candidates[norm] = key
    if len(candidates) == 1:
        target_key = next(iter(candidates.values()))
        source_key = current_keys[0] if current_keys else getattr(controller.device, "address", "")
        CONFIG.controller_calibration_aliases[source_key] = target_key
        CONFIG.save_config()
        logger.info("Auto-linked wired controller calibration alias %s -> %s", source_key, target_key)

# BLE GATT Characteristics UUID
INPUT_REPORT_UUID = "ab7de9be-89fe-49ad-828f-118f09df7fd2"
SW2_SERVICE_UUID = "ab7de9be-89fe-49ad-828f-118f09df7fd0"
VIBRATION_WRITE_JOYCON_R_UUID = "fa19b0fb-cd1f-46a7-84a1-bbb09e00c149"
VIBRATION_WRITE_JOYCON_L_UUID = "289326cb-a471-485d-a8f4-240c14f18241"
VIBRATION_WRITE_PRO_CONTROLLER_UUID = "cc483f51-9258-427d-a939-630c31f72b05"

COMMAND_WRITE_UUID = "649d4ac9-8eb7-4e6c-af44-1ea54fe5f005"
COMMAND_RESPONSE_UUID = "c765a961-d9d8-4d36-a20a-5315b111836a"
M12_SESSION_SERVICE_UUID = "00c5af5d-1964-4e30-8f51-1956f96bd280"
M12_SESSION_CHAR_UUID = "00c5af5d-1964-4e30-8f51-1956f96bd282"
M12_NATIVE_INPUT_UUID_L = "cc1bbbb5-7354-4d32-a716-a81cb241a32a"
M12_NATIVE_INPUT_UUID_R = "d5a9e01e-2ffc-4cca-b20c-8b67142bf442"
M12_NATIVE_ENABLE_DESC_UUID = "679d5510-5a24-4dee-9557-95df80486ecb"


class M12BridgeSetupError(RuntimeError):
    """The ESP32-S3 bridge could not switch an M12 Pro to its native protocol."""

# Commands and subcommands
COMMAND_LEDS = 0x09
SUBCOMMAND_LEDS_SET_PLAYER = 0x07
COMMAND_VIBRATION = 0x0A
SUBCOMMAND_VIBRATION_PLAY_PRESET = 0x02
COMMAND_HAPTICS_INIT = 0x03
SUBCOMMAND_HAPTICS_ENABLE = 0x0A
COMMAND_MEMORY = 0x02
SUBCOMMAND_MEMORY_READ = 0x04
COMMAND_PAIR = 0x15
SUBCOMMAND_PAIR_SET_MAC = 0x01
SUBCOMMAND_PAIR_LTK1 = 0x04
SUBCOMMAND_PAIR_LTK2 = 0x02
SUBCOMMAND_PAIR_FINISH = 0x03
COMMAND_FEATURE = 0x0c
SUBCOMMAND_FEATURE_INIT = 0x02
SUBCOMMAND_FEATURE_ENABLE = 0x04

FEATURE_MOTION = 0x04
FEATURE_MOUSE = 0x10
FEATURE_MAGNOMETER = 0x80

# Addresses in controller memory
ADDRESS_CONTROLLER_INFO = 0x00013000
CALIBRATION_JOYSTICK_1 = 0x0130A8
CALIBRATION_JOYSTICK_2 = 0x0130E8
CALIBRATION_USER_JOYSTICK_1 = 0x1fc042
CALIBRATION_USER_JOYSTICK_2 = 0x1fc062

LED_PATTERN = {
    1: 0x01, 2: 0x03, 3: 0x07, 4: 0x0F,
    5: 0x09, 6: 0x05, 7: 0x0D, 8: 0x06,
}

### Dataclasses ###

@dataclass
class MouseState:
    x: int
    y: int
    lb: bool
    mb: bool 
    rb: bool
    ir_active: bool = False

@dataclass
class StickCalibrationData:
    center: tuple[int, int]
    max: tuple[int, int]
    min: tuple[int, int]

    def __init__(self, data: bytes):
        # True when the raw data decoded to a plausible calibration; False when we
        # had to fall back to centered defaults. Lets callers (e.g. the GameCube
        # path) decide to use a different fallback instead.
        self.valid = False
        if len(data) >= 9:
            self.center = get_stick_xy(data[0:3])
            # Max/min are absolute offsets from center
            self.max = get_stick_xy(data[6:9])
            self.min = get_stick_xy(data[3:6])

            # Sanity check: all-zeros/FF, OR a center far from the ~2048 mid-point,
            # means the calibration read returned garbage (e.g. an intermittently
            # failed bridge read). Fall back to centered defaults so the stick can't
            # get stuck at an extreme, which shows up as continuous joystick input.
            cx, cy = self.center
            mx, my = self.max
            nx, ny = self.min
            invalid_center = (
                (self.center == (0, 0) and self.max == (0, 0))
                or (self.center == (4095, 4095) and self.max == (4095, 4095))
                or not (1024 <= cx <= 3072) or not (1024 <= cy <= 3072)
            )
            invalid_range = (
                mx <= 0 or my <= 0 or nx <= 0 or ny <= 0
                or mx > (4095 - cx) or my > (4095 - cy)
                or nx > cx or ny > cy
            )
            if invalid_center or invalid_range:
                self.center = (2048, 2048)
                self.max = (1500, 1500)
                self.min = (1500, 1500)
            else:
                self.valid = True
        else:
            self.center = (2048, 2048)
            self.max = (1500, 1500)
            self.min = (1500, 1500)

    @classmethod
    def from_values(cls, values):
        cal = cls(b'')
        cal.center = tuple(int(v) for v in values["center"])
        cal.max = tuple(max(1, int(v)) for v in values["max"])
        cal.min = tuple(max(1, int(v)) for v in values["min"])
        cal.valid = True
        cal.in_app = True
        return cal

    def apply_calibration(self, raw_values: tuple[int, int], gain: float = 1.0, deadzone: float = 0.03):
        x = max(-1.0, min(1.0, apply_calibration_to_axis(raw_values[0], self.center[0], self.max[0], self.min[0]) * gain))
        y = max(-1.0, min(1.0, apply_calibration_to_axis(raw_values[1], self.center[1], self.max[1], self.min[1]) * gain))
        return apply_radial_deadzone(x, y, deadzone)

def make_fixed_stick_calibration() -> StickCalibrationData:
    """Build a fixed, centered stick calibration (center 2048, full range).

    The NSO GameCube controller does not expose Joy-Con/Pro-style stick
    calibration at the SW2 SPI addresses. Reading those addresses back returns
    unrelated data that, depending on transport, either pins a stick to an
    extreme (stuck bottom-left) or collapses its range (no response). The
    reference NSO pairing app sidesteps this entirely by normalizing against a
    fixed center of 2048 with a full 0-4095 range, so we do the same here.
    """
    cal = StickCalibrationData(b'')
    cal.center = (2048, 2048)
    cal.max = (2047, 2047)
    cal.min = (2047, 2047)
    return cal

@dataclass
class ControllerInputData:
    raw_data: bytes
    time: int
    buttons: int
    left_stick: tuple[int, int]
    right_stick: tuple[int, int]
    mouse_coords: tuple[int, int]
    mouse_roughness: int
    mouse_distance: int
    magnometer: tuple[int, int, int]
    battery_voltage: float
    battery_current: float
    temperature: float
    accelerometer: tuple[int, int, int]
    gyroscope: tuple[int, int, int]
    left_trigger: int = 0
    right_trigger: int = 0
    left_trigger_raw: int = 0
    right_trigger_raw: int = 0
    custom_buttons_mask: int = 0

    def __init__(self, data: bytes, left_stick_calibration: StickCalibrationData,
                 right_stick_calibration: StickCalibrationData, product_id: int = 0,
                 gc_trigger_calib: list = None, joystick_deadzones=None):
        self.raw_data = data
        
        if product_id == NSO_GAMECUBE_CONTROLLER_PID:
            self.time = data[0]

            b1 = data[2]
            b2 = data[3]
            b3 = data[4]

            buttons_val = 0
            if b1 & 0x01: buttons_val |= 0x00000004 # B
            if b1 & 0x02: buttons_val |= 0x00000008 # A
            if b1 & 0x04: buttons_val |= 0x00000001 # Y
            if b1 & 0x08: buttons_val |= 0x00000002 # X
            if b1 & 0x10: buttons_val |= 0x00000080 # R (digital click) -> map to ZR
            if b1 & 0x20: buttons_val |= 0x00000040 # Z -> map to R
            if b1 & 0x40: buttons_val |= 0x00000200 # Start -> PLUS
            
            if b2 & 0x01: buttons_val |= 0x00010000 # D-Down
            if b2 & 0x02: buttons_val |= 0x00040000 # D-Right
            if b2 & 0x04: buttons_val |= 0x00080000 # D-Left
            if b2 & 0x08: buttons_val |= 0x00020000 # D-Up
            if b2 & 0x10: buttons_val |= 0x00800000 # L (digital click) -> map to ZL
            if b2 & 0x20: buttons_val |= 0x00400000 # ZL -> map to L
            
            if b3 & 0x01: buttons_val |= 0x00001000 # Home
            if b3 & 0x02: buttons_val |= 0x00002000 # Capture
            if b3 & 0x10: buttons_val |= 0x00004000 # Chat (C Button)
            
            self.buttons = buttons_val
            
            self.left_stick = get_stick_xy(data[5:8])
            self.right_stick = get_stick_xy(data[8:11])
            
            if not gc_trigger_calib or len(gc_trigger_calib) < 6:
                if gc_trigger_calib and len(gc_trigger_calib) == 4:
                    # Upgrade from 4 to 6: min, max -> min, max, max
                    gc_trigger_calib = [gc_trigger_calib[0], gc_trigger_calib[1], gc_trigger_calib[1], gc_trigger_calib[2], gc_trigger_calib[3], gc_trigger_calib[3]]
                else:
                    gc_trigger_calib = [36, 190, 240, 36, 190, 240]
            
            mode = getattr(CONFIG, 'gc_trigger_mode', '100% at Bump')
            l_max = gc_trigger_calib[1] if mode == '100% at Bump' else gc_trigger_calib[2]
            r_max = gc_trigger_calib[4] if mode == '100% at Bump' else gc_trigger_calib[5]
                
            def remap_trigger_value(value: int, min_in: int, max_in: int) -> int:
                min_out, max_out = 0, 255
                clamped_value = max(min_in, min(value, max_in))
                if max_in > min_in:
                    percentage = (clamped_value - min_in) / (max_in - min_in)
                else:
                    percentage = 0.0
                return int(percentage * (max_out - min_out)) + min_out
                
            self.left_trigger_raw = data[12] if len(data) > 12 else 0
            self.right_trigger_raw = data[13] if len(data) > 13 else 0
            
            if mode == 'Hair Trigger':
                l_thresh = gc_trigger_calib[0] + (gc_trigger_calib[2] - gc_trigger_calib[0]) * 0.05
                r_thresh = gc_trigger_calib[3] + (gc_trigger_calib[5] - gc_trigger_calib[3]) * 0.05
                self.left_trigger = 255 if self.left_trigger_raw >= l_thresh else 0
                self.right_trigger = 255 if self.right_trigger_raw >= r_thresh else 0
            else:
                self.left_trigger = remap_trigger_value(self.left_trigger_raw, gc_trigger_calib[0], l_max)
                self.right_trigger = remap_trigger_value(self.right_trigger_raw, gc_trigger_calib[3], r_max)
            
            # Map analog triggers to digital ZL/ZR bits if pressed past 50% (128)
            # This ensures Switch 1 mode (which only reads digital bits) gets a responsive trigger
            # without requiring the user to physically bottom-out the controller.
            if self.left_trigger >= 128:
                self.buttons |= 0x00800000 # ZL
            if self.right_trigger >= 128:
                self.buttons |= 0x00000080 # ZR
                
            if mode != '100% at Max':
                if b1 & 0x10: self.buttons |= 0x80000000 # R (digital click) -> GC_R_CLICK
                if b2 & 0x10: self.buttons |= 0x40000000 # L (digital click) -> GC_L_CLICK
            else:
                if b1 & 0x10: self.buttons |= 0x00000080 # R (digital click) -> ZR
                if b2 & 0x10: self.buttons |= 0x00800000 # L (digital click) -> ZL
            
            self.mouse_coords = (0, 0)
            self.mouse_roughness = 0
            self.mouse_distance = 0
            self.magnometer = (0, 0, 0)
            self.battery_voltage = 3.7
            self.battery_current = 0.0
            self.temperature = 25.0
            
            # Explicitly mask out missing physical buttons on the NSO GameCube Controller
            # Missing: MINUS (0x0100), L3 (0x0800), R3 (0x0400), SL/SR etc.
            self.buttons &= ~(0x00000100 | 0x00000400 | 0x00000800)

            # NSO GameCube Protocol: IMU data actually starts at offset 34 based on raw data analysis
            if len(data) >= 46:
                global _gc_debug_counter
                _gc_debug_counter += 1
                if _gc_debug_counter % 125 == 0:
                    import logging
                self.accelerometer = (decodes(data[34:36]), decodes(data[36:38]), decodes(data[38:40]))
                self.gyroscope = (decodes(data[40:42]), decodes(data[42:44]), decodes(data[44:46]))
                self.magnometer = (0, 0, 0)
            else:
                self.accelerometer = (0, 0, 0)
                self.gyroscope = (0, 0, 0)
                self.magnometer = (0, 0, 0)
        else:
            self.time = decodeu(data[0:4])
            self.buttons = decodeu(data[4:8])
            self.left_stick = get_stick_xy(data[10:13])
            self.right_stick = get_stick_xy(data[13:16])
            self.mouse_coords = decodeu(data[16:18]), decodeu(data[18:20])
            self.mouse_roughness = decodeu(data[20:22])
            self.mouse_distance = decodeu(data[22:24])
            self.magnometer = decodes(data[25:27]), decodes(data[27:29]), decodes(data[29:31])
            self.battery_voltage = decodeu(data[31:33]) / 1000.0
            self.battery_current = decodeu(data[33:35]) / 100.0
            self.temperature = 25 + decodeu(data[46:48]) / 127.0
            self.accelerometer = decodes(data[48:50]), decodes(data[50:52]), decodes(data[52:54])
            self.gyroscope = decodes(data[54:56]), decodes(data[56:58]), decodes(data[58:60])

        self.raw_left_stick = self.left_stick
        self.raw_right_stick = self.right_stick

        joycon_gain = 1.05 if product_id in (JOYCON_L_PID, JOYCON_R_PID, JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID) else 1.0
        if joystick_deadzones is None:
            joystick_deadzones = (
                resolve_joystick_deadzone(product_id, "l_joystick"),
                resolve_joystick_deadzone(product_id, "r_joystick"),
            )
        if left_stick_calibration:
            left_gain = 1.0 if getattr(left_stick_calibration, "in_app", False) else joycon_gain
            self.left_stick = left_stick_calibration.apply_calibration(
                self.left_stick, gain=left_gain,
                deadzone=joystick_deadzones[0])
        if right_stick_calibration:
            right_gain = 1.0 if getattr(right_stick_calibration, "in_app", False) else joycon_gain
            self.right_stick = right_stick_calibration.apply_calibration(
                self.right_stick, gain=right_gain,
                deadzone=joystick_deadzones[1])
            
    

@dataclass
class ControllerInfo:
    serial_number: str
    vendor_id: int
    product_id: int
    color1: bytes
    color2: bytes
    color3: bytes
    color4: bytes

    def __init__(self, data: bytes):
        self.raw_data = bytes(data)
        self.serial_number = data[2:16].decode()
        self.vendor_id = decodeu(data[18:20])
        self.product_id = decodeu(data[20:22])
        self.color1 = data[25:28]
        self.color2 = data[28:31]
        self.color3 = data[31:34]
        self.color4 = data[34:37]

@dataclass
class VibrationData:
    lf_freq: int = 0x0e1
    lf_en_tone: bool = False
    lf_amp: int = 0x000
    hf_freq: int = 0x1e1
    hf_en_tone : int = False
    hf_amp: int = 0x000
    # Populated only for Xbox Impulse Trigger overlays; excluded from HID bytes.
    impulse_raw: int = 0
    impulse_scale: float = 1.0

    def get_bytes(self):
        value = 0x0000000000
        value |= (self.lf_freq & 0x1FF)        
        value |= int(self.lf_en_tone) << 9     
        value |= (self.lf_amp & 0x3FF) << 10   
        value |= (self.hf_freq & 0x1FF) << 20  
        value |= int(self.hf_en_tone) << 29    
        value |= (self.hf_amp & 0x3FF) << 30   
        return value.to_bytes(byteorder='little', length=5)


def _limit_joycon_total_amplitude(v):
    """Keep the combined LF/HF waveform inside the Joy-Con 10-bit budget."""
    lf_amp = min(JOYCON_PHYSICAL_AMPLITUDE_CAP, max(0, int(v.lf_amp)))
    hf_amp = min(JOYCON_PHYSICAL_AMPLITUDE_CAP, max(0, int(v.hf_amp)))
    total = lf_amp + hf_amp
    if total > JOYCON_PHYSICAL_AMPLITUDE_CAP:
        # Scale both bands together so limiting does not change their balance.
        lf_amp = min(
            JOYCON_PHYSICAL_AMPLITUDE_CAP,
            max(0, int((lf_amp * JOYCON_PHYSICAL_AMPLITUDE_CAP / total) + 0.5)),
        )
        hf_amp = JOYCON_PHYSICAL_AMPLITUDE_CAP - lf_amp
    v.lf_amp = lf_amp
    v.hf_amp = hf_amp
    return v


# --- Native Rumble (Switch 2 Emu Mode) -------------------------------------
# SDL3 (SDL_hidapi_switch2.c) scales every amplitude by RUMBLE_MAX / 65535
# with RUMBLE_MAX = 29000 "so the controller is not damaged".  In the 10-bit
# HD Rumble amplitude field that is 29000 >> 6 = 453.  Native Rumble forwards
# frames unchanged and only clamps each band to this value, so SDL3 traffic is
# passed through bit-exact while any other host can never exceed SDL3's level.
NATIVE_RUMBLE_AMP_CAP = 29000 >> 6  # 453


# --- SDL3 Native resampler -------------------------------------------------
# SDL3 sends one HD Rumble frame every 12 ms; a BLE packet carries 3 frames of
# 5 ms each and is sent every 15 ms.  Taking only the newest frame per packet
# drops about one SDL3 frame in five.  Instead each packet covers the next
# 15 ms of the host timeline (contiguous windows, NATIVE_RESAMPLE_MARGIN behind
# real time so every frame in the window has already arrived) and each 5 ms
# slot carries the frame active at the slot centre.  A 12 ms frame therefore
# always lands in 2 or 3 slots (2.4 on average) and none is skipped.
NATIVE_PACKET_INTERVAL = 0.015
NATIVE_SLOTS_PER_PACKET = 3
NATIVE_RESAMPLE_MARGIN = 0.003
NATIVE_TICK_TOLERANCE = 0.0015  # one rumble scheduler tick
NATIVE_HOST_TIMEOUT = 0.500  # host silent this long -> treat as gone


def _native_window(start, now):
    """Window to send next, given the start of the next unsent window.

    Returns (start, end, dropped).  Windows are 15 ms on one timeline grid.
    Whole windows already complete before the newest complete one are stale
    (a slow write held the sender back) and are dropped rather than queued.
    The window may still be incomplete (end > now - MARGIN): the caller waits.
    """
    target_end = now - NATIVE_RESAMPLE_MARGIN
    dropped = int((target_end - (start + NATIVE_PACKET_INTERVAL)) // NATIVE_PACKET_INTERVAL)
    dropped = max(0, dropped)
    start += dropped * NATIVE_PACKET_INTERVAL
    return start, start + NATIVE_PACKET_INTERVAL, dropped


def _native_resample(log, start, end, side):
    """Fill the 3 slots of [start, end) from a Native frame log.

    log: [(arrival_time, left, right), ...] in arrival order.  side: 0 = left
    block, 1 = right block.  A frame is held until the next one arrives (an
    SDL3 stop is itself a silent frame).  Returns 3 VibrationData (copies).
    """
    slots = []
    width = (end - start) / NATIVE_SLOTS_PER_PACKET
    for k in range(NATIVE_SLOTS_PER_PACKET):
        tc = start + (k + 0.5) * width
        chosen = None
        for entry in log:
            if entry[0] <= tc:
                chosen = entry[1 + side]
            else:
                break
        if chosen is None:
            slots.append(_native_silent_frame(log[0][1 + side]) if log else VibrationData())
            continue
        slots.append(_copy_native_frame(chosen))
    return slots


def _native_frames_silent(frames):
    return all(int(f.lf_amp) == 0 and int(f.hf_amp) == 0 for f in frames)


def _copy_native_frame(v) -> "VibrationData":
    if v is None:
        return VibrationData()
    return VibrationData(lf_freq=v.lf_freq, lf_en_tone=v.lf_en_tone, lf_amp=v.lf_amp,
                         hf_freq=v.hf_freq, hf_en_tone=v.hf_en_tone, hf_amp=v.hf_amp)


def _native_silent_frame(v) -> "VibrationData":
    """Same frequencies as v, zero amplitude (SDL3-style neutral frame)."""
    if v is None:
        v = VibrationData()
    return VibrationData(
        lf_freq=int(v.lf_freq) & 0x1FF,
        lf_en_tone=bool(getattr(v, 'lf_en_tone', False)),
        lf_amp=0,
        hf_freq=int(v.hf_freq) & 0x1FF,
        hf_en_tone=bool(getattr(v, 'hf_en_tone', False)),
        hf_amp=0,
    )


def _native_rumble_frame(v) -> "VibrationData":
    """Return a bit-exact copy of an HD Rumble frame with amplitudes capped."""
    if v is None:
        v = VibrationData()
    return VibrationData(
        lf_freq=int(v.lf_freq) & 0x1FF,
        lf_en_tone=bool(getattr(v, 'lf_en_tone', False)),
        lf_amp=min(NATIVE_RUMBLE_AMP_CAP, max(0, int(v.lf_amp))),
        hf_freq=int(v.hf_freq) & 0x1FF,
        hf_en_tone=bool(getattr(v, 'hf_en_tone', False)),
        hf_amp=min(NATIVE_RUMBLE_AMP_CAP, max(0, int(v.hf_amp))),
    )


def _collect_interpolation_sources(controller):
    """Snapshot all mouse producers routed to this controller's output worker.

    A merged Joy-Con pair assigns both controllers to one owner. Non-owners keep
    parsing input and updating targets, but never run a competing 1 kHz mouse
    output loop.
    """
    owner = getattr(controller, "_merged_mouse_output_owner", controller)
    if owner is not controller:
        return False, False, 0.0, 0.0, 0.0, 0.0, None

    sources = getattr(controller, "_merged_mouse_sources", (controller,))
    gyro_active = False
    other_active = False
    gyro_vx = gyro_vy = 0.0
    other_vx = other_vy = 0.0
    raw_mouse = getattr(controller, "_raw_mouse", None)
    for source in sources:
        source_gyro_active = bool(
            getattr(source, "gyro_mouse_enabled", False)
            and not getattr(source, "_skip_gyro_mouse", False)
            and getattr(source, "gyro_active", True))
        if source_gyro_active:
            gyro_active = True
            gyro_vx += float(getattr(source, "gyro_target_vx", 0.0))
            gyro_vy += float(getattr(source, "gyro_target_vy", 0.0))

        source_other_active = bool(
            getattr(source, "jc_mouse_active", False)
            or getattr(source, "joystick_mouse_active", False))
        if source_other_active:
            other_active = True
            # IR Mouse and Joystick Mouse are independent producers. They must not
            # share a target field: leaving the In-App Gyro mapping scope clears
            # the joystick vector on every report and used to overwrite a fresh IR
            # delta with zero before this worker could sample it.
            other_vx += (
                float(getattr(source, "jc_target_vx", 0.0))
                + float(getattr(source, "js_target_vx", 0.0)))
            other_vy += (
                float(getattr(source, "jc_target_vy", 0.0))
                + float(getattr(source, "js_target_vy", 0.0)))
            source_raw_mouse = getattr(source, "_raw_mouse", None)
            if source_raw_mouse is not None:
                raw_mouse = source_raw_mouse

    return (gyro_active, other_active, gyro_vx, gyro_vy,
            other_vx, other_vy, raw_mouse)

class Controller:
    def __init__(self, device: BLEDevice, advertised_product_id: int | None = None,
                 paired_connection: bool = False):
        self.device: BLEDevice = device
        self.client: BleakClient = None
        self.controller_info: ControllerInfo = None
        # Direct WinRT connections have the verified Nintendo PID in the accepted
        # advertisement. Retain it so reconnect cache lookup can be safe before
        # the controller-info memory read has completed.
        self.advertised_product_id = advertised_product_id
        self.paired_connection = bool(paired_connection)
        # Mobapad M12 Pro pads advertise the Joy-Con 2 PIDs, so the PID alone can't
        # tell them apart from real Joy-Con 2s. This is set True only when the
        # connect sequence actually switches to the M12 console protocol (see
        # enable_input_notify_callback) and only drives which artwork the GUI
        # shows; all input handling still goes by PID.
        self.is_m12 = False
        self.input_report_callback = None
        self.disconnected_callback = None
        self.left_stick_calibration: StickCalibrationData = None
        self.right_stick_calibration: StickCalibrationData = None
        self.previous_mouse_state: MouseState = None
        self.connected_at = None
        self.last_input_time = time.time()
        self.side_buttons_pressed = False
        self.response_future = None
        self.vibration_packet_id = 0
        self.battery_voltage = None
        # A newly-connected controller has no trustworthy power reading until its
        # first accepted input report.  Keep that distinct from a low battery so
        # reconnect UI can render an unknown state instead of a false warning.
        self.battery_display_state = "unknown"
        self.battery_state_callback = None
        # Audio Haptic uses one persistent, latest-only sender for the lifetime
        # of this controller.  Initialise it before the rumble scheduler starts:
        # the scheduler may publish on its first tick.
        self._audio_haptic_send_condition = threading.Condition()
        self._audio_haptic_rumble_task_running = False
        self._pending_audio_haptic_rumble = None
        self._pending_audio_haptic_rumble_interval = USBIP_AUDIO_HAPTIC_RUMBLE_INTERVAL
        self._pending_audio_haptic_rumble_priority = False
        self._audio_haptic_sender_stop = False
        self._audio_haptic_sender_thread = None
        self._rumble_scheduler_event = threading.Event()
        self._rumble_inflight_lock = threading.Lock()
        self._rumble_task_running = False
        self._last_slow_rumble_write_warn = 0.0
        self._rumble_scheduler_running = True
        self._rumble_scheduler_thread = threading.Thread(
            target=self._rumble_scheduler_loop,
            daemon=True,
            name=f"RumbleScheduler-{getattr(device, 'address', 'unknown')}"
        )
        self._rumble_scheduler_thread.start()
        
        self.gyro_mouse_enabled = False
        self.gr_was_pressed = False
        self.prev_zr = False
        self.prev_zl = False
        
        self.residual_x = 0.0
        self.residual_y = 0.0
        self.smooth_dx = 0.0
        self.smooth_dy = 0.0
        
        self.prev_screenshot = False
        self.prev_key_c = False
        self._keyboard_source_prefix = str(getattr(device, "address", id(self)))
        self._mouse_device_key = f"{self._keyboard_source_prefix}:{id(self):x}"
        self.last_click_event_time = 0.0
        
        self.gyro_target_vx = 0.0
        self.gyro_target_vy = 0.0
        self._gyro_rstick_out = (0.0, 0.0)
        self.jc_target_vx = 0.0
        self.jc_target_vy = 0.0    
        self.jc_mouse_active = False
        self.js_target_vx = 0.0
        self.js_target_vy = 0.0
        self.joystick_mouse_active = False
        # IR Mouse alone uses a timed gate: during its initial free window it
        # follows per-report displacement, then motion-only verification must
        # succeed before it latches. Other IR functions use _ir_sensor_active*
        # directly.
        self._ir_mouse_activation_state = IrMouseActivationState()
        self._ir_diag_previous_coords = None
        self._ir_diag_last_log_time = 0.0
        self._ir_diag_last_signature = None
        self.current_vx = 0.0
        self.current_vy = 0.0
        self.interp_residual_x = 0.0
        self.interp_residual_y = 0.0
        # Runtime callbacks only request a reset. The interpolation worker is the
        # sole runtime owner of current_v* and interp_residual_* so a gyro callback
        # cannot erase an IR Mouse delta between the worker's read and write steps.
        self._interp_reset_event = threading.Event()
        self.interp_task = None
        self._interp_wake_event = threading.Event()
        self.virtual_controller = None

        # Profile-wide Mouse Raw Input: every connected controller owns a distinct
        # WinUHid virtual mouse used by gyro, joystick, IR and mapped mouse actions.
        self._raw_mouse = None
        self._raw_mouse_key = None
        self._raw_mouse_generation = -1
        self._raw_mouse_buttons = (False, False, False)
        self._raw_mouse_button_owners = {}
        self._standard_mouse_button_owners = {}
        self._raw_mouse_lock = threading.RLock()
        
        self.is_calibrating = False
        self.calibration_end_time = 0
        
        self.is_calibration_counting_down = False
        self.calibration_countdown_end = 0.0
        self.last_remaining_sec = None
        self.is_mag_calibration_waiting = False
        self.is_joystick_calibrating = False
        self.back_button_calibration_active = False
        self.prev_calibration = False
        
        # Set defaults, will load actual calibration offsets after connecting and getting device info
        self.gyro_bias = (0.0, 0.0, 0.0)
            
        self.calibration_samples_gyro = []
        self.hold_mode = "Vertical"
        
        # Sensor fusion state
        self.ahrs = imufusion.Ahrs()
        # Convention NWU, gain=0.1, range=2000 dps, accRejection=10 deg, magRejection=20 deg, recoveryTrigger=60000 samples
        self.ahrs.settings = imufusion.Settings(
            imufusion.CONVENTION_NWU,
            0.1,
            2000.0,
            10.0,
            20.0,
            60000
        )
        self.last_fusion_time = 0
        self.gyro_bias_integral = (0.0, 0.0, 0.0)
        self.gyro_start_time = 0
        self.gyro_steering_origin_accel = None
        
        self.is_mag_calibrating = False
        self.mag_bias = (0.0, 0.0, 0.0)
        self.mag_soft_iron_matrix = None
        self.mag_soft_iron_model = None
        self.mag_reference_magnitude = None
        self.mag_calibration_samples = []
        self.mag_full_calibration_valid = False
        self.mag_calibration_valid = False
        self.mag_min = [32767, 32767, 32767]
        self.mag_max = [-32768, -32768, -32768]
        
        self.q_world_offset = None 
        self.gyro_moving_envelope = 0.0
        self._suspended = False
        self._gyro_buf = np.empty(3, dtype=np.float64)
        self._accel_buf = np.empty(3, dtype=np.float64)
        self._mag_buf = np.empty(3, dtype=np.float64)
        self._accel_blend_buf = np.empty(3, dtype=np.float64)
        # Dedicated scratch for the gravity blend.  This used to alias _mag_buf,
        # which was correct only because the blend was fully consumed before the
        # magnetometer was written into the same three floats.
        self._gravity_buf = np.empty(3, dtype=np.float64)
        self._gyro_config_generation = -1
        self._gyro_config_snapshot = {}
        # Created lazily; drives output when the V2 pipeline is selected
        # (9-axis Assist ON), and is observation-only in Shadow mode.
        # Both estimators run continuously.  Consumers independently select the
        # quality-gated 9-axis state or the pure gyro+accelerometer 6-axis state,
        # so neither UI switch can mutate the other path's fusion state.
        self._gyro_v2_9axis = None
        self._gyro_v2_6axis = None
        self._v2_fusion_9axis = None
        self._v2_fusion_6axis = None
        self.latest_magnetometer_sample = (0, 0, 0)
        self.latest_magnetometer_sample_time = 0.0
        self._pass_heading_output_filter = PassthroughHeadingOutputFilter()
        self._pass_moving_yaw_bias_consumer = PassthroughMovingYawBiasConsumer()
        self._pass_motion_mag_consumer = MotionMagneticClosureConsumer()
        self._in_app_motion_mag_consumer = MotionMagneticClosureConsumer()
        
    @property
    def suspended(self):
        return self._suspended
        
    @suspended.setter
    def suspended(self, value):
        self._suspended = value
        if value:
            logger.info(f"Controller {self.device.address}: Input processing SUSPENDED.")
        else:
            logger.info(f"Controller {self.device.address}: Input processing RESUMED.")
            
    @property
    def orientation(self):
        q = self.ahrs.quaternion
        return (q.w, q.x, q.y, q.z)

    @orientation.setter
    def orientation(self, value):
        if value is None:
            self.ahrs.reset()
        
    def __repr__(self):
        return f"{CONTROLER_NAMES[self.controller_info.product_id]} : {self.device.address}"

    def start_calibration(self):
        self.is_calibrating = True
        self.calibration_end_time = time.perf_counter() + 5.0
        self.calibration_samples_gyro = []

        logger.info(f"Calibration started for {self.device.address}. Please keep the controller stationary...")
    
    def start_mag_calibration(self):
        self.is_mag_calibrating = True
        self.mag_min = [32767, 32767, 32767]
        self.mag_max = [-32768, -32768, -32768]
        self.mag_calibration_samples = []
        logger.info(f"Magnetometer calibration started for {self.device.address}. Please rotate the controller in all directions...")

    def stop_mag_calibration(self):
        if not self.is_mag_calibrating: return
        self.is_mag_calibrating = False
        
        # Keep the diagonal min/max result as a reversible fallback, but prefer
        # a full ellipsoid fit when sample coverage and residual checks pass.
        bx = (self.mag_min[0] + self.mag_max[0]) / 2.0
        by = (self.mag_min[1] + self.mag_max[1]) / 2.0
        bz = (self.mag_min[2] + self.mag_max[2]) / 2.0
        self.mag_bias = (bx, by, bz)
        radii = [max(0.0, (self.mag_max[i] - self.mag_min[i]) / 2.0)
                 for i in range(3)]
        mean_radius = sum(radii) / 3.0
        candidate_matrix = [
            [mean_radius / radii[0] if radii[0] > 1e-6 else 0.0, 0.0, 0.0],
            [0.0, mean_radius / radii[1] if radii[1] > 1e-6 else 0.0, 0.0],
            [0.0, 0.0, mean_radius / radii[2] if radii[2] > 1e-6 else 0.0],
        ]
        matrix_valid, matrix_quality = validate_soft_iron_matrix(candidate_matrix)
        fitted_bias, fitted_matrix, fit_quality = (
            _fit_full_soft_iron_calibration(self.mag_calibration_samples))
        fitted_valid, fitted_matrix_quality = validate_soft_iron_matrix(
            fitted_matrix)
        if fitted_bias is not None and fitted_valid and fit_quality.get("valid"):
            self.mag_bias = tuple(fitted_bias)
            self.mag_soft_iron_matrix = fitted_matrix
            self.mag_soft_iron_model = "full-ellipsoid-shadow-v1"
            self.mag_full_calibration_valid = True
            self.mag_reference_magnitude = fit_quality.get(
                "reference_magnitude_lsb")
            matrix_quality = fitted_matrix_quality
        else:
            self.mag_soft_iron_matrix = candidate_matrix if matrix_valid else None
            self.mag_soft_iron_model = "diagonal-minmax-v1" if matrix_valid else None
            self.mag_full_calibration_valid = False
            self.mag_reference_magnitude = (
                mean_radius if matrix_valid and mean_radius > 1e-6 else None)
        self.mag_calibration_valid = True
        
        logger.info(
            "Magnetometer calibration complete for %s. Bias: (%.1f, %.1f, %.1f), model=%s, fit=%s",
            self.device.address,
            self.mag_bias[0], self.mag_bias[1], self.mag_bias[2],
            self.mag_soft_iron_model, fit_quality.get("reason"),
        )
        
        # Store in config
        set_calibration_entry(CONFIG.mag_calibration_data, self, {
            "bias": list(self.mag_bias),
            "soft_iron_matrix": self.mag_soft_iron_matrix,
            "soft_iron_model": self.mag_soft_iron_model,
            "reference_magnitude_lsb": self.mag_reference_magnitude,
            "axis_radii": radii,
            "soft_iron_quality": matrix_quality,
            "full_ellipsoid_fit_quality": fit_quality,
        })
        CONFIG.save_config()

        # Calibration changes the magnetic coordinate frame.  Recreate both V2
        # estimators so a deferred heading reference cannot survive that change.
        self._gyro_v2_9axis = None
        self._gyro_v2_6axis = None
        self._v2_fusion_9axis = None
        self._v2_fusion_6axis = None

        # Reset orientation filter state to prevent continuous sensor fusion skew/direction issues
        ax, ay, az = getattr(self, 'last_accel', (0.0, 16384.0, 0.0))
        self._reset_orientation_from_accel(ax, ay, az)

    def _handle_calibration_button_pressed(self):
        vc = getattr(self, 'virtual_controller', None)
        if vc and len(vc.controllers) == 2:
            # Find the gyro-active controller in the merged pair
            gyro_ctrl = None
            for c in vc.controllers:
                if getattr(c, 'gyro_active', False):
                    gyro_ctrl = c
                    break
            if not gyro_ctrl:
                gyro_ctrl = self
                
            is_active = (getattr(gyro_ctrl, 'is_calibrating', False) or 
                         getattr(gyro_ctrl, 'is_mag_calibrating', False) or 
                         getattr(gyro_ctrl, 'is_calibration_counting_down', False) or
                         getattr(gyro_ctrl, 'is_mag_calibration_waiting', False) or
                         getattr(gyro_ctrl, 'is_joystick_calibrating', False))
                         
            if is_active:
                if getattr(gyro_ctrl, 'is_joystick_calibrating', False):
                    utils.cancel_joystick_calibration(vc)
                elif getattr(gyro_ctrl, 'is_mag_calibration_waiting', False):
                    # Start Mag Calibration ONLY on the gyro active controller!
                    gyro_ctrl.is_mag_calibration_waiting = False
                    gyro_ctrl.start_mag_calibration()
                    show_notification("Switch 2 Controller", "Magnetometer calibration started. Please rotate the controller in all directions (figure-8 pattern), and press the Calibration button again to end.")
                elif getattr(gyro_ctrl, 'is_mag_calibrating', False):
                    # Stop Mag Calibration ONLY on the gyro active controller!
                    gyro_ctrl.stop_mag_calibration()
                    should_start_joystick_cal = getattr(gyro_ctrl, 'back_button_calibration_active', False)
                    # Clear states on all controllers in the merged pair
                    for c in vc.controllers:
                        c.back_button_calibration_active = False
                        c.is_calibration_counting_down = False
                        c.is_calibrating = False
                        c.is_mag_calibration_waiting = False
                        c.is_mag_calibrating = False
                    if should_start_joystick_cal:
                        utils.trigger_joystick_calibration(vc)
                    else:
                        message = (
                            "Full 3D magnetometer center calibration complete. The 3x3 matrix remains in safety Shadow mode."
                            if gyro_ctrl.mag_full_calibration_valid else
                            "Magnetometer coverage was insufficient for full 3D calibration. Previous-safe diagonal fallback was saved; rotate through more orientations and retry."
                        )
                        show_notification("Switch 2 Controller", message)
                else:
                    # Cancel active countdown/gyro calibration on ALL controllers in the merged pair
                    for c in vc.controllers:
                        c.is_calibration_counting_down = False
                        c.is_calibrating = False
                        c.is_mag_calibration_waiting = False
                        c.is_mag_calibrating = False
                        c.is_joystick_calibrating = False
                        c.back_button_calibration_active = False
                    show_notification("Switch 2 Controller", "Calibration cancelled.")
            else:
                # Start Gyro countdown on BOTH controllers!
                for c in vc.controllers:
                    c.back_button_calibration_active = True
                    c.is_calibration_counting_down = True
                    c.calibration_countdown_end = time.perf_counter() + 5.0
                    c.last_remaining_sec = 5
                show_notification("Switch 2 Controller", "Gyro calibration starts in 5 seconds. Please keep the controllers stationary.")
            
            force_ui_update()
            return

        is_active = (getattr(self, 'is_calibrating', False) or 
                     getattr(self, 'is_mag_calibrating', False) or 
                     getattr(self, 'is_calibration_counting_down', False) or
                     getattr(self, 'is_mag_calibration_waiting', False) or
                     getattr(self, 'is_joystick_calibrating', False))
        
        if is_active:
            if getattr(self, 'is_joystick_calibrating', False):
                utils.cancel_joystick_calibration(getattr(self, 'virtual_controller', None))
            elif getattr(self, 'is_mag_calibration_waiting', False):
                self.is_mag_calibration_waiting = False
                self.start_mag_calibration()
                show_notification("Switch 2 Controller", "Magnetometer calibration started. Please rotate the controller in all directions (figure-8 pattern), and press the Calibration button again to end.")
            elif getattr(self, 'is_mag_calibrating', False):
                self.stop_mag_calibration()
                should_start_joystick_cal = getattr(self, 'back_button_calibration_active', False)
                self.back_button_calibration_active = False
                if should_start_joystick_cal:
                    utils.trigger_joystick_calibration(getattr(self, 'virtual_controller', None))
                else:
                    message = (
                        "Full 3D magnetometer center calibration complete. The 3x3 matrix remains in safety Shadow mode."
                        if self.mag_full_calibration_valid else
                        "Magnetometer coverage was insufficient for full 3D calibration. Previous-safe diagonal fallback was saved; rotate through more orientations and retry."
                    )
                    show_notification("Switch 2 Controller", message)
            else:
                self.is_calibration_counting_down = False
                self.is_calibrating = False
                self.is_mag_calibration_waiting = False
                self.is_joystick_calibrating = False
                self.back_button_calibration_active = False
                show_notification("Switch 2 Controller", "Calibration cancelled.")
        else:
            self.back_button_calibration_active = True
            self.is_calibration_counting_down = True
            self.calibration_countdown_end = time.perf_counter() + 5.0
            self.last_remaining_sec = 5
            show_notification("Switch 2 Controller", "Gyro calibration starts in 5 seconds. Please keep the controllers stationary.")
        
        force_ui_update()

    def cancel_back_button_calibration_state(self):
        self.is_calibration_counting_down = False
        self.is_calibrating = False
        self.is_mag_calibration_waiting = False
        self.is_mag_calibrating = False
        self.is_joystick_calibrating = False
        self.back_button_calibration_active = False
        self.prev_calibration = False
        self.last_remaining_sec = None
    
    def _system_bt_diag(self, stage, **details):
        """Emit opt-in diagnostics only when the System-Bluetooth discoverer attached one."""
        callback = getattr(self, "_system_bt_diag_callback", None)
        if callable(callback):
            try:
                callback(stage, **details)
            except Exception:
                pass

    async def _windows_unpair_if_paired(self):
        """Remove a leftover Windows-level Bluetooth pairing for this controller.

        A real Joy-Con 2 that worked once and then only exposes the generic GAP/GATT
        services on the next connect is consistent with a stale OS bond (the same effect
        as "Remove device" in Windows Bluetooth settings). Returns a short status string
        for logging; never raises.
        """
        if os.name != "nt":
            return "not-windows"
        try:
            try:
                import winrt.windows.devices.enumeration  # noqa: F401  (projection must be loaded)
            except ImportError:
                import bleak_winrt.windows.devices.enumeration  # noqa: F401
            try:
                from winrt.windows.devices.bluetooth import BluetoothLEDevice
            except ImportError:
                from bleak_winrt.windows.devices.bluetooth import BluetoothLEDevice

            addr_int = int(str(self.device.address).replace(":", "").replace("-", ""), 16)
            ble_dev = await BluetoothLEDevice.from_bluetooth_address_async(addr_int)
            if ble_dev is None:
                return "device-not-found"
            try:
                pairing = ble_dev.device_information.pairing
                if not pairing.is_paired:
                    return "not-paired-in-windows"
                result = await pairing.unpair_async()
                status = getattr(result, "status", result)
                return "unpaired:" + str(getattr(status, "name", status))
            finally:
                try:
                    ble_dev.close()
                except Exception:
                    pass
        except Exception as e:
            logger.debug("Windows unpair check failed", exc_info=True)
            return f"check-failed:{type(e).__name__}"

    async def connect_ble(self):
        try:
            if (self.client is not None):
                raise Exception("Already connected")
        
            def disconnected_callback(client: BleakClient):
                if (self.disconnected_callback is not None):
                    asyncio.create_task(self.disconnected_callback(self))
        
            switch2_pids = {
                JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID,
                PRO_CONTROLLER2_PID, NSO_GAMECUBE_CONTROLLER_PID,
            }
            use_service_filter = getattr(self, "advertised_product_id", None) in switch2_pids

            def make_client(services=None, cached_services=False, fresh_services=False):
                kwargs = {"disconnected_callback": disconnected_callback}
                if services is not None:
                    kwargs["services"] = services
                if cached_services:
                    kwargs["winrt"] = {"use_cached_services": True}
                elif fresh_services:
                    # Force Windows to re-read the GATT table from the device instead
                    # of trusting a possibly stale/partial cached copy.
                    kwargs["winrt"] = {"use_cached_services": False}
                try:
                    return BleakClient(self.device, **kwargs), cached_services
                except TypeError:
                    # Bleak 1.0 installations that predate the WinRT argument keep
                    # service filtering but let Windows choose its cache policy.
                    if cached_services or fresh_services:
                        kwargs.pop("winrt", None)
                        logger.info("Bleak backend does not support WinRT cached services; using OS default.")
                        return BleakClient(self.device, **kwargs), False
                    # Older backends that do not support service filters retain the
                    # legacy full-discovery connection behavior.
                    if services is None:
                        raise
                    logger.info("Bleak backend does not support service filtering; using full discovery.")
                    return BleakClient(self.device, disconnected_callback=disconnected_callback), False

            async def release_client():
                if self.client is not None:
                    try:
                        await self.client.disconnect()
                    except Exception:
                        pass

            async def connect_variant(services, cached_services=False, fresh_services=False):
                self.client, cache_applied = make_client(services, cached_services, fresh_services)
                await self.client.connect(timeout=20.0)
                return cache_applied

            # Mobapad M12 Pro pads advertise the Joy-Con 2 PIDs and need their session
            # service in the filtered GATT table; other Switch 2 pads keep the original filter.
            if not use_service_filter:
                requested_services = None
            elif getattr(self, "advertised_product_id", None) in (JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID):
                requested_services = [SW2_SERVICE_UUID, M12_SESSION_SERVICE_UUID]
            else:
                requested_services = [SW2_SERVICE_UUID]
            use_cached_services = bool(
                requested_services
                and getattr(self, "paired_connection", False)
                and getattr(CONFIG, "winrt_cached_services", True)
            )
            try:
                self._system_bt_diag(
                    "connect_variant_started", filtered=bool(requested_services),
                    cached=use_cached_services)
                cached_services_active = await connect_variant(requested_services, use_cached_services)
            except Exception as initial_error:
                self._system_bt_diag(
                    "connect_variant_failed", variant="cached_filtered",
                    error=f"{type(initial_error).__name__}: {initial_error}")
                if not requested_services:
                    raise
                await release_client()
                try:
                    self._system_bt_diag("connect_variant_started", filtered=True, cached=False)
                    cached_services_active = await connect_variant(requested_services, False)
                except Exception as filtered_error:
                    self._system_bt_diag(
                        "connect_variant_failed", variant="uncached_filtered",
                        error=f"{type(filtered_error).__name__}: {filtered_error}")
                    await release_client()
                    self._system_bt_diag("connect_variant_started", filtered=False, cached=False)
                    cached_services_active = await connect_variant(None, False)

            services = getattr(self.client, "services", None)
            # BleakGATTServiceCollection is iterable on WinRT but deliberately
            # does not implement __len__(). Materialize it once for the SW2-service
            # presence check.
            service_list = list(services) if services else []
            self._system_bt_diag("gatt_services_ready", count=len(service_list),
                                 cached=cached_services_active)

            def has_sw2_service():
                return any(SW2_SERVICE_UUID in str(getattr(service, "uuid", "")).lower()
                           for service in service_list)

            if requested_services and not has_sw2_service() and cached_services_active:
                await release_client()
                try:
                    cached_services_active = await connect_variant(requested_services, False)
                except Exception as cached_retry_error:
                    await release_client()
                    cached_services_active = await connect_variant(None, False)
                services = getattr(self.client, "services", None)
                service_list = list(services) if services else []

            if requested_services and not has_sw2_service():
                # Windows sometimes returns a stale or partial GATT table (seen on a
                # Joy-Con 2 reconnecting after a disconnect in the same session), which
                # has no Switch 2 service and makes initialize() fail. Re-discover with
                # the OS cache bypassed, a few times at most, before giving up.
                def describe_services():
                    parts = []
                    for svc in service_list:
                        try:
                            chars = ",".join(str(ch.uuid)[:8] for ch in svc.characteristics)
                        except Exception:
                            chars = "?"
                        parts.append(f"{str(svc.uuid)}[{chars}]")
                    return "; ".join(parts) if parts else "none"

                logger.warning("Switch 2 GATT service missing on %s; services returned: %s",
                               self.device.address, describe_services())
                await release_client()
                unpair_status = await self._windows_unpair_if_paired()
                logger.warning("Windows pairing state for %s: %s", self.device.address, unpair_status)
                if unpair_status.startswith("unpaired"):
                    await asyncio.sleep(1.0)
                for sw2_attempt in range(1, 3):
                    await release_client()
                    if sw2_attempt > 1:
                        await asyncio.sleep(1.0)
                    cached_services_active = await connect_variant(None, False, True)
                    services = getattr(self.client, "services", None)
                    service_list = list(services) if services else []
                    if has_sw2_service():
                        break
                    logger.warning(
                        "Switch 2 GATT service still missing on %s (uncached discovery %d/2); services returned: %s",
                        self.device.address, sw2_attempt, describe_services())
                if not has_sw2_service():
                    # Every Switch 2 pad exposes this service. Fail now with a clear
                    # reason instead of letting initialize() burn seconds on notify
                    # retries for a characteristic that does not exist.
                    raise BleakError(
                        f"Switch 2 service not exposed by {self.device.address} "
                        f"(services: {describe_services()})")

            logger.info(f"Connected to {self.device.address}")
        
        except Exception as e:
            logger.error(f"Error occured during connection phase: {e}")
            if self.client:
                try:
                    await self.client.disconnect()
                except:
                    pass
            raise e

        import sys
        if sys.platform == "win32":
            preferred_supported, preferred_reason = (
                preferred_connection_parameters_supported())
            if not preferred_supported:
                logger.info(
                    "Preferred connection parameters unavailable for %s: %s",
                    self.device.address, preferred_reason)
                return

            wd_bluetooth = None
            try:
                import winrt.windows.devices.bluetooth as wd_bluetooth
            except ImportError:
                try:
                    import bleak_winrt.windows.devices.bluetooth as wd_bluetooth
                except ImportError:
                    logger.info("Windows Bluetooth WinRT components not found. Skipping throughput optimization.")

            if wd_bluetooth:
                try:
                    if hasattr(wd_bluetooth, 'BluetoothLEPreferredConnectionParameters'):
                        params = wd_bluetooth.BluetoothLEPreferredConnectionParameters.throughput_optimized
                        native_device = getattr(self.client, "_device", None)
                        if native_device is None and hasattr(self.client, "_backend"):
                            native_device = getattr(self.client._backend, "_device", None)
                        if native_device is None and hasattr(self.client, "_backend"):
                            native_device = getattr(self.client._backend, "_requester", None)

                        if native_device and (hasattr(native_device, 'request_preferred_connection_parameters_async') or hasattr(native_device, 'request_preferred_connection_parameters')):
                            request_result = None
                            if hasattr(native_device, 'request_preferred_connection_parameters_async'):
                                request_result = await native_device.request_preferred_connection_parameters_async(params)
                            elif hasattr(native_device, 'request_preferred_connection_parameters'):
                                request_result = native_device.request_preferred_connection_parameters(params)
                                
                            status_val = getattr(request_result, 'status', getattr(request_result, 'Status', request_result))
                            try:
                                status_name = status_val.name if hasattr(status_val, 'name') else str(status_val)
                            except Exception:
                                status_name = str(status_val)
                            
                            logger.info(
                                "Controller %s: Preferred connection parameters request status=%s retained=False",
                                self.device.address, status_name)
                        else:
                            logger.warning(f"Could not extract valid WinRT BluetoothLEDevice for {self.device.address}, optimization skipped.")
                    else:
                        logger.info("ThroughputOptimized not available on this Windows version.")
                except Exception as e:
                    logger.warning(f"Failed to apply ThroughputOptimized (non-fatal): {e}")

    @staticmethod
    def _stick_cache_value(calibration):
        if calibration is None or not getattr(calibration, "valid", False):
            return None
        return {
            "center": list(calibration.center),
            "max": list(calibration.max),
            "min": list(calibration.min),
        }

    @staticmethod
    def _stick_from_cache_value(value):
        if not isinstance(value, dict):
            return None
        try:
            cal = StickCalibrationData(b"")
            cal.center = tuple(int(v) for v in value["center"])
            cal.max = tuple(max(1, int(v)) for v in value["max"])
            cal.min = tuple(max(1, int(v)) for v in value["min"])
            if len(cal.center) != 2 or len(cal.max) != 2 or len(cal.min) != 2:
                return None
            cx, cy = cal.center
            if not (1024 <= cx <= 3072 and 1024 <= cy <= 3072):
                return None
            cal.valid = True
            return cal
        except (KeyError, TypeError, ValueError):
            return None

    def _load_fast_connection_cache(self):
        """Load immutable controller metadata only for a known, matching PID.

        The ESP32 route and accepted WinRT Nintendo advertisements supply a PID
        before initialize(), allowing the reconnect fast path without ever
        applying a cache entry to a different controller model.
        """
        if not getattr(CONFIG, "controller_fast_cache", True):
            return False
        address = getattr(self.device, "address", None)
        expected_pid = getattr(getattr(self, "controller_info", None), "product_id", None)
        if expected_pid is None:
            expected_pid = getattr(self, "advertised_product_id", None)
        if not address or expected_pid is None:
            return False
        entry = (getattr(CONFIG, "controller_fast_cache_entries", {}) or {}).get(str(address).upper())
        if not isinstance(entry, dict) or entry.get("schema") != 1:
            return False
        if int(entry.get("product_id", -1)) != int(expected_pid):
            return False
        try:
            raw_info = bytes.fromhex(entry["controller_info_hex"])
            info = ControllerInfo(raw_info)
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            return False
        if info.product_id != expected_pid:
            return False
        primary = self._stick_from_cache_value(entry.get("stick_primary"))
        secondary = self._stick_from_cache_value(entry.get("stick_secondary"))
        is_joycon_left = info.product_id == JOYCON2_LEFT_PID
        is_joycon_right = info.product_id == JOYCON2_RIGHT_PID
        if is_joycon_left:
            if primary is None:
                return False
        elif is_joycon_right:
            if primary is None:
                return False
        elif primary is None or secondary is None:
            return False
        self.controller_info = info
        if is_joycon_right:
            self.stick_calibration, self.second_stick_calibration = None, primary
        else:
            self.stick_calibration, self.second_stick_calibration = primary, secondary
        return True

    def _save_fast_connection_cache(self):
        if not getattr(CONFIG, "controller_fast_cache", True):
            return
        address = getattr(self.device, "address", None)
        info = getattr(self, "controller_info", None)
        raw_info = getattr(info, "raw_data", None)
        if not address or not info or not raw_info:
            return
        primary = self._stick_cache_value(self.stick_calibration)
        secondary = self._stick_cache_value(self.second_stick_calibration)
        if self.is_joycon_right():
            primary, secondary = secondary, None
        if primary is None or (not self.is_joycon() and secondary is None):
            return
        entries = getattr(CONFIG, "controller_fast_cache_entries", None)
        if not isinstance(entries, dict):
            entries = {}
            CONFIG.controller_fast_cache_entries = entries
        key = str(address).upper()
        entry = {
            "schema": 1,
            "product_id": int(info.product_id),
            "controller_info_hex": bytes(raw_info).hex(),
            "stick_primary": primary,
            "stick_secondary": secondary,
        }
        if entries.get(key) == entry:
            return
        entries[key] = entry
        # A cache miss should improve later launches too, not only reconnects in
        # this process. Config persistence is asynchronous and therefore never
        # blocks the BLE critical path.
        try:
            CONFIG.save_config()
        except Exception as e:
            logger.debug(f"Failed to persist controller fast cache: {e}")

    async def initialize(self):
        try:
            # Notifications/services are the readiness signal.  The legacy fixed
            # settle is retained behind a flag for adapters/firmware that need it,
            # but must not penalise the normal successful path.
            if not getattr(CONFIG, "ready_driven_controller_init", True):
                await asyncio.sleep(0.5)
            
            # Explicit check before starting notification
            if not self.client.is_connected:
                logger.error(f"Device {self.device.address} disconnected before notify")
                raise BleakError("Disconnected during setup")

            self.response_future = None
            def command_response_callback(sender: BleakGATTCharacteristic, data: bytearray):
                future = self.response_future
                if future and not future.done():
                    expected = getattr(self, 'expected_command_id', None)
                    if expected is not None and len(data) > 0 and data[0] != expected:
                        logger.debug(f"Ignoring unexpected command response for cmd {data[0]}, expected {expected}")
                        return
                    try:
                        loop = future.get_loop()
                        loop.call_soon_threadsafe(future.set_result, bytearray(data))
                    except Exception:
                        pass
            
            # Dynamic UUID discovery for SW2 Protocol (e.g. GameCube Controller)
            self.command_write_uuid = COMMAND_WRITE_UUID
            self.command_response_uuid = COMMAND_RESPONSE_UUID
            is_sw2_device = False

            # WinRT may report the link before its service cache is available.
            # Retry only that observed transient state; the normal successful path
            # has no artificial settle delay.
            services = self.client.services
            if (not services and not getattr(self, "is_esp32s3_bridge", False)
                    and getattr(CONFIG, "ready_driven_controller_init", True)):
                for delay_s in (0.02, 0.04, 0.08, 0.16):
                    await asyncio.sleep(delay_s)
                    services = self.client.services
                    if services:
                        break
            if not services:
                raise BleakError("GATT services unavailable after connect")

            for service in services:
                if "ab7de9be" in str(service.uuid).lower():
                    is_sw2_device = True
                    wnr_chars = []
                    notify_chars = []
                    for char in service.characteristics:
                        props = char.properties
                        if "write-without-response" in props or "write" in props:
                            wnr_chars.append(char)
                        if "notify" in props:
                            notify_chars.append(char)
                    
                    wnr_chars.sort(key=lambda c: c.handle)
                    notify_chars.sort(key=lambda c: c.handle)
                    
                    # For SW2, the command channel is typically the 2nd WriteNoResp char (handle 0x0014)
                    if len(wnr_chars) >= 2:
                        self.command_write_uuid = wnr_chars[1].uuid
                    elif len(wnr_chars) == 1:
                        self.command_write_uuid = wnr_chars[0].uuid
                        
                    # Command response is typically the 3rd Notify char (handle 0x001A)
                    if len(notify_chars) >= 3:
                        self.command_response_uuid = notify_chars[2].uuid
                    elif len(notify_chars) > 0:
                        self.command_response_uuid = notify_chars[-1].uuid
                    
                    logger.info(f"SW2 Service detected. Using Write: {self.command_write_uuid}, Notify: {self.command_response_uuid}")
                    break

            logger.info(f"Starting command response notification for {self.device.address} on {self.command_response_uuid}...")
            self._system_bt_diag("command_notify_started", uuid=self.command_response_uuid)
            for notify_attempt in range(3):
                if not self.client.is_connected:
                    raise BleakError("Connection lost during notify retry")
                try:
                    await self.client.start_notify(self.command_response_uuid, command_response_callback)
                    self._system_bt_diag("command_notify_ready", attempt=notify_attempt + 1)
                    break
                except Exception as e:
                    if notify_attempt == 2: raise
                    logger.warning(f"Notify failed, retry {notify_attempt+1}: {e}")
                    await asyncio.sleep(2.0)

            if is_sw2_device:
                logger.info(f"Running SW2 Device specific init sequence for {self.device.address}")
                sw2_init_commands = [
                    (0x03, 0x0d, b"\x01\x00\xff\xff\xff\xff\xff\xff"),
                    (0x07, 0x01, b""),
                    (0x16, 0x01, b""),
                    (0x15, 0x03, b"\x00"),
                    # FEATSEL: enable ONLY motion(0x04)+mouse(0x10)+magnetometer(0x80)=0x94,
                    # matching the known-good 0.10.1 build. Enabling all features (0xFF)
                    # turns on extra report fields that make the Joy-Con stream phantom
                    # ZL/ZR bits, firing those triggers continuously.
                    (0x0c, 0x02, b"\x94\x00\x00\x00"),
                    (0x11, 0x03, b""),
                    (0x0a, 0x08, b"\x01\xff\xff\xff\xff\xff\xff\xff\xff\x35\x00\x46\x00\x00\x00\x00\x00\x00\x00\x00"),
                    (0x0c, 0x04, b"\x94\x00\x00\x00"),
                    (0x03, 0x0a, b"\x09\x00\x00\x00"),
                    (0x10, 0x01, b""),
                    (0x01, 0x0c, b""),
                    (0x01, 0x01, b"\x00\x00\x00\x00"),
                    (0x09, 0x07, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                ]
                initial_pid = getattr(self, "advertised_product_id", None)
                if initial_pid is None:
                    initial_pid = getattr(getattr(self, "controller_info", None), "product_id", None)
                if (initial_pid == PRO_CONTROLLER2_PID
                        and getattr(CONFIG, "winrt_skip_pro2_unsupported_init_0101", True)
                        and not getattr(self, "is_esp32s3_bridge", False)):
                    # Pro Controller 2 consistently returns status=4 to 01:01 on
                    # both WinRT and the bridge, while all required input, motion
                    # and haptic initialization succeeds without it.
                    sw2_init_commands = [
                        command for command in sw2_init_commands
                        if command[:2] != (0x01, 0x01)
                    ]
                is_esp32_gamecube_init = bool(
                    getattr(self, "is_esp32s3_bridge", False)
                    and callable(getattr(self.client, "is_gamecube_channel", None))
                    and self.client.is_gamecube_channel()
                )
                _sw2_consec_fail = 0
                for cmd_id, subcmd_id, data in sw2_init_commands:
                    try:
                        await self.write_command(cmd_id, subcmd_id, data)
                        _sw2_consec_fail = 0
                        # Commands remain strictly serialised by write_command().
                        # The old post-ACK 10 ms sleep added ~120 ms to every SW2
                        # reconnect without providing a protocol completion signal.
                        if (is_esp32_gamecube_init
                                or not getattr(CONFIG, "sw2_zero_command_pacing", True)):
                            await asyncio.sleep(0.01)
                    except Exception as e:
                        logger.warning(f"SW2 Init command {cmd_id:02x}:{subcmd_id:02x} failed: {e}")
                        _sw2_consec_fail += 1
                        if _sw2_consec_fail >= 3:
                            raise Exception(
                                f"SW2 init aborted: {_sw2_consec_fail} consecutive command failures "
                                f"(last: {cmd_id:02x}:{subcmd_id:02x})"
                            )

            cache_hit = self._load_fast_connection_cache()
            if not cache_hit:
                for _ri_attempt in range(3):
                    try:
                        self.controller_info = await self.read_controller_info()
                        self._system_bt_diag(
                            "controller_info_ready",
                            product_id=f"{self.controller_info.product_id:04x}")
                        break
                    except Exception as e:
                        if _ri_attempt == 2:
                            raise
                        logger.warning(f"read_controller_info attempt {_ri_attempt + 1} failed: {e}; retrying in 0.5s")
                        await asyncio.sleep(0.5)

            # GameCube AND Joy-Con 2 need input report Format 3 (0x30), like the
            # known-good 0.10.1 build. In the default format the Joy-Con's high
            # status byte (and the Left's bit-23) leak into the button field as
            # phantom ZL/ZR. Format 3 + the 0x03FFFFFF processing mask (non-GameCube)
            # together clear them. Pro Controller 2 streams a compatible format via
            # the SW2 init sequence and is left as-is.
            if self.controller_info.product_id in (
                NSO_GAMECUBE_CONTROLLER_PID, JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID
            ):
                logger.info(f"Setting Input Mode to 0x30 (Format 3) for {self.device.address}")
                try:
                    set_input_mode_cmd = bytearray([
                        0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x30
                    ])
                    await self.client.write_gatt_char(self.command_write_uuid, set_input_mode_cmd)
                except Exception as e:
                    logger.warning(f"Failed to set Input Mode: {e}")
            
            # After getting controller info, prioritize loading specific calibration from MAC address
            addr = self.device.address
            gyro_cal_data = get_calibration_entry(getattr(CONFIG, "calibration_data", {}) or {}, self)
            if gyro_cal_data is not None:
                self.gyro_bias = tuple(gyro_cal_data)
                logger.info(f"Loaded per-device calibration for {addr}")
            elif self.is_joycon_left():
                self.gyro_bias = tuple(getattr(CONFIG, "gyro_bias_l", [0.0, 0.0, 0.0]))
            else:
                self.gyro_bias = tuple(getattr(CONFIG, "gyro_bias_r", [0.0, 0.0, 0.0]))
                
            mag_cal_data = getattr(CONFIG, "mag_calibration_data", {}) or {}
            mag_entry = get_calibration_entry(mag_cal_data, self)
            if apply_magnetometer_calibration_entry(self, mag_entry):
                logger.info(f"Loaded per-device mag calibration for {addr}")

            if not cache_hit:
                try:
                    self.stick_calibration, self.second_stick_calibration = await self.read_calibration_data()
                except Exception as e:
                    logger.warning(f"Failed to read calibration data; using centered defaults: {e}")
                    # Use centered defaults rather than None. With None the raw 0-4095 stick
                    # value is passed straight through (uncalibrated), which the rest of the
                    # pipeline reads as a stick pinned to an extreme -> continuous joystick
                    # input. A failed read happens intermittently over the bridge; centered
                    # defaults keep the stick neutral until a clean reconnect re-reads it.
                    self.stick_calibration = StickCalibrationData(b'')
                    self.second_stick_calibration = StickCalibrationData(b'')
                self._save_fast_connection_cache()
            self.apply_in_app_joystick_calibration()

            await self.enable_input_notify_callback()
            self._system_bt_diag("input_notify_ready", uuid=INPUT_REPORT_UUID)
            
            # Arm the connection settle gate (see input_report_callback): suppress input
            # until the first neutral frame or this deadline, so connect-moment garbage /
            # a held wake-button can't fire mapped actions.
            self._input_settled = False
            self._input_settle_deadline = time.time() + 1.0

            if getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
                await self.enableFeatures(0x27)
            elif not is_sw2_device:
                await self.enableFeatures(FEATURE_MOTION | FEATURE_MOUSE | FEATURE_MAGNOMETER)
            self._system_bt_diag("features_ready")

            self.interp_running = True
            self.interp_thread = threading.Thread(target=self._interpolation_thread_loop, daemon=True)
            self.interp_thread.start()
        except Exception:
            await self.disconnect()
            raise

        logger.info(f"Successfully initialized {self.device.address} ({self.controller_info.product_id:04x}) : {self.controller_info}")
        self.connected_at = time.time()
        self.last_input_time = time.time()

    async def trigger_connection_haptics(self):
        stop_vibration = VibrationData()
        try:
            bass_thump = VibrationData(lf_freq=0x060, lf_amp=0x350, hf_freq=0x0c0, hf_amp=0x250)
            sharp_click = VibrationData(hf_freq=0x1e2, hf_amp=0x300, lf_amp=0x030)

            await self.set_vibration(
                bass_thump, ignore_freq_scaling=True, pair_sustain=False)
            await asyncio.sleep(0.2) 
            
            await self.set_vibration(
                stop_vibration, ignore_freq_scaling=True, pair_sustain=False)
            await asyncio.sleep(0.01) 
            
            await self.set_vibration(
                sharp_click, ignore_freq_scaling=True, pair_sustain=False)
            await asyncio.sleep(1.0) 
            
            logger.info(f"Controller {self.device.address}: Connection haptic feedback triggered.")
        except Exception as e:
            logger.warning(f"Failed to trigger haptic feedback for {self.device.address}: {e}")
        finally:
            # Do not leave a hold-last payload behind if the effect task is
            # cancelled or one of its sleeps/writes fails.
            try:
                await asyncio.shield(
                    self.set_vibration(
                        stop_vibration, ignore_freq_scaling=True,
                        pair_sustain=False))
            except Exception as e:
                logger.warning(
                    f"Failed to stop connection haptic for {self.device.address}: {e}")

    async def connect(self):
        async with BLE_CONNECTION_LOCK:
            await self.connect_ble()
            await asyncio.sleep(0.3) 
            
            await self.initialize()
            await self.trigger_connection_haptics()
            
            await asyncio.sleep(0.1)

    @classmethod
    async def create_from_device(cls, device: BLEDevice):
        controller = cls(device)
        await controller.connect()
        return controller
    
    @classmethod
    async def create_from_mac_address(cls, mac_address):
        device = await BleakScanner.find_device_by_address(mac_address)
        return await cls.create_from_device(device)
        
    def _stop_worker_threads(self):
        """Stop the always-on background threads started in __init__.

        Kept separate from disconnect() so subclasses that override disconnect() (the wired
        USB pad does) can still shut these down. Missing this leaks one ~666 Hz rumble
        scheduler thread per connect/disconnect cycle, which is why repeated reconnects got
        progressively slower and more failure-prone.
        """
        self._rumble_scheduler_running = False
        self._poke_rumble_scheduler()
        if hasattr(self, '_rumble_scheduler_thread') and self._rumble_scheduler_thread.is_alive():
            self._rumble_scheduler_thread.join(timeout=0.2)

        # Wake and stop the persistent Audio Haptic sender before its controller
        # client/event-loop is torn down.
        with self._audio_haptic_send_condition:
            self._audio_haptic_sender_stop = True
            self._pending_audio_haptic_rumble = None
            self._audio_haptic_send_condition.notify_all()
        sender_thread = self._audio_haptic_sender_thread
        if sender_thread and sender_thread.is_alive():
            sender_thread.join(timeout=0.25)

    def on_power_saving_mode_changed(self, previous_mode, new_mode):
        """Reconfigure only runtime motion workers; never reconnect the controller."""
        self.gyro_target_vx = 0.0
        self.gyro_target_vy = 0.0
        self.jc_target_vx = 0.0
        self.jc_target_vy = 0.0
        self.js_target_vx = 0.0
        self.js_target_vy = 0.0
        self._request_interpolation_reset()

        thread = getattr(self, "interp_thread", None)
        thread_alive = bool(thread and thread.is_alive())
        if new_mode == "Full":
            # A Profile-selected Raw Input device represents a connected physical
            # controller and stays enumerated even while motion processing sleeps.
            self._power_saving_release_raw_mouse = False
        elif previous_mode == "Full":
            # Recover controllers whose worker was killed by the former event-name bug.
            if not thread_alive:
                try:
                    self._release_raw_input_device()
                except Exception:
                    logger.debug("Failed to release stale Raw Input mouse", exc_info=True)
                if getattr(self, "interp_running", False):
                    self.interp_thread = threading.Thread(
                        target=self._interpolation_thread_loop, daemon=True)
                    self.interp_thread.start()
            self._power_saving_resync_raw_mouse = True
        self._interp_wake_event.set()

    async def disconnect(self):
        if not getattr(self, 'interp_running', False) and not self.client:
            self._close_merged_pair_connection_parameter_request()
            return

        logger.info(f"Controller {self.device.address}: Suspending interpolation...")
        self.interp_running = False
        self._interp_wake_event.set()
        self._stop_worker_threads()
        # Only merged System-BT pair sessions ever create this attribute.
        self._close_merged_pair_connection_parameter_request()

        # Join the interpolation thread if it exists and is running
        if hasattr(self, 'interp_thread') and self.interp_thread.is_alive():
            logger.info(f"Controller {self.device.address}: Joining interpolation thread...")
            self.interp_thread.join(timeout=0.5)

        # Only safe once the interpolation thread (the sole caller of
        # _sync_raw_input_device) has stopped, so it cannot re-acquire behind us.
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
            if self.client.is_connected:
                logger.info(f"Controller {self.device.address}: Disconnecting Bluetooth...")
                try:
                    # Explicitly stop notifications to prevent WinRT background callbacks from firing 
                    # after the event loop is closed, which causes RuntimeError.
                    # Each step is bounded: a hung Bluetooth stack never answers.
                    try:
                        await asyncio.wait_for(self.client.stop_notify(getattr(self, "_active_input_uuid", INPUT_REPORT_UUID)), timeout=1.0)
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(self.client.stop_notify(COMMAND_RESPONSE_UUID), timeout=1.0)
                    except Exception:
                        pass
                        
                    # Faster timeout for sleep-time disconnection
                    await asyncio.wait_for(self.client.disconnect(), timeout=2.0)
                except Exception as e:
                    logger.debug(f"Bluetooth disconnect error (ignored): {e}")
            self.client = None
        logger.info(f"Controller {self.device.address}: Disconnected.")

    ### Commands & Features ###

    # Subclasses (e.g. ESP32S3Controller) can override this to tolerate slower
    # BLE round-trips through the bridge when other controllers are active.
    COMMAND_TIMEOUT: float = 2.0

    async def write_command(self, command_id: int, subcommand_id: int, command_data = b''):
        self.expected_command_id = command_id
        command_buffer = command_id.to_bytes() + b"\x91\x01" + subcommand_id.to_bytes() + b"\x00" + len(command_data).to_bytes() + b"\x00\x00" + command_data
        self.response_future = asyncio.get_running_loop().create_future()
        write_uuid = getattr(self, 'command_write_uuid', COMMAND_WRITE_UUID)
        try:
            await self.client.write_gatt_char(write_uuid, command_buffer)
            response_buffer = await asyncio.wait_for(self.response_future, timeout=self.COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            raise Exception(f"Command response timeout for {command_id}")
        except Exception as exc:
            raise

        response_status = response_buffer[1] if len(response_buffer) > 1 else None
        if len(response_buffer) < 8 or response_buffer[0] != command_id or response_status != 0x01:
            raise Exception(f"Unexpected response : {response_buffer}")
        return response_buffer[8:]

    async def enableFeatures(self, feature_flags: int):
        await self.write_command(COMMAND_FEATURE, SUBCOMMAND_FEATURE_INIT, feature_flags.to_bytes().ljust(4, b'\0'))
        
        if getattr(self, 'controller_info', None) and getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
            try:
                # Command 0x11, SubCmd 0x03
                cmd_11 = bytes([0x11, 0x91, 0x01, 0x03, 0x00, 0x00, 0x00, 0x00])
                await self.client.write_gatt_char(getattr(self, 'command_write_uuid', COMMAND_WRITE_UUID), cmd_11)
                await asyncio.sleep(0.05)
                
                # Command 0x0A, SubCmd 0x08
                cmd_0A = bytes([
                    0x0A, 0x91, 0x01, 0x08, 0x00, 0x14, 0x00, 0x00,
                    0x01, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 
                    0x35, 0x00, 0x46, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
                ])
                await self.client.write_gatt_char(getattr(self, 'command_write_uuid', COMMAND_WRITE_UUID), cmd_0A)
            except Exception as e:
                logger.warning(f"Failed to send GameCube SW2 IMU init sequence: {e}")
                
        await self.write_command(COMMAND_FEATURE, SUBCOMMAND_FEATURE_ENABLE, feature_flags.to_bytes().ljust(4, b'\0'))

    def _uses_bt_rumble_pacing(self):
        """Return whether this controller needs the System-Bluetooth rumble gate.

        The gate exists for merged Joy-Con pairs, whose two controllers share a
        constrained Bluetooth budget. ESP32 bridges have their own 7.5 ms cadence,
        wired USB is paced by _UsbHidClient, and a single Bluetooth controller does
        not need this additional layer.
        """
        if getattr(self, 'is_esp32s3_bridge', False):
            return False
        if getattr(self, 'is_wired_usb', False):
            return False
        return bool(getattr(self, 'is_merged', False))

    def _uses_system_bt_single_flight(self):
        """Reserve one rumble-write slot for every System Bluetooth device."""
        if getattr(self, 'is_esp32s3_bridge', False):
            return False
        if getattr(self, 'is_wired_usb', False):
            return False
        return True

    def _merged_system_bt_scope(self):
        """True only for an established System-BT Left+Right Joy-Con pair."""
        vc = getattr(self, 'virtual_controller', None)
        predicate = getattr(vc, '_is_system_bt_merged_joycon_pair', None)
        return bool(predicate and predicate())

    def _close_merged_pair_connection_parameter_request(self):
        request = getattr(self, '_merged_pair_conn_param_request', None)
        if request is None:
            return
        self._merged_pair_conn_param_request = None
        try:
            close = getattr(request, 'close', None)
            if callable(close):
                close()
            else:
                dispose = getattr(request, 'dispose', None)
                if callable(dispose):
                    dispose()
            logger.info(
                "Released merged System-BT preferred-parameters request address=%s",
                getattr(self.device, 'address', 'unknown'),
                extra={"system_bt_merged": True},
            )
        except Exception as exc:
            logger.warning(
                "Failed to release merged System-BT preferred-parameters request address=%s: %s",
                getattr(self.device, 'address', 'unknown'),
                exc,
                extra={"system_bt_merged": True},
            )

    async def _create_merged_pair_connection_parameter_request(self, session_id, side):
        """Create and retain one request for an established System-BT pair side."""
        self._close_merged_pair_connection_parameter_request()
        address = getattr(self.device, 'address', 'unknown')
        request = None
        retained = False
        status_name = "UNAVAILABLE"
        try:
            if (sys.platform != "win32" or
                    getattr(self, 'is_esp32s3_bridge', False) or
                    getattr(self, 'is_wired_usb', False) or
                    self.client is None):
                return False

            preferred_supported, preferred_reason = (
                preferred_connection_parameters_supported())
            if not preferred_supported:
                logger.info(
                    "Merged System-BT preferred request unavailable session=%s side=%s address=%s reason=%s",
                    session_id, side, address, preferred_reason,
                    extra={"system_bt_merged": True})
                return False

            try:
                import winrt.windows.devices.bluetooth as wd_bluetooth
            except ImportError:
                try:
                    import bleak_winrt.windows.devices.bluetooth as wd_bluetooth
                except ImportError:
                    wd_bluetooth = None
            if wd_bluetooth is None or not hasattr(
                    wd_bluetooth, 'BluetoothLEPreferredConnectionParameters'):
                return False

            native_device = getattr(self.client, "_device", None)
            if native_device is None and hasattr(self.client, "_backend"):
                native_device = getattr(self.client._backend, "_device", None)
            if native_device is None and hasattr(self.client, "_backend"):
                native_device = getattr(self.client._backend, "_requester", None)
            if native_device is None:
                return False

            params = wd_bluetooth.BluetoothLEPreferredConnectionParameters.throughput_optimized
            if hasattr(native_device, 'request_preferred_connection_parameters_async'):
                request = await native_device.request_preferred_connection_parameters_async(params)
            elif hasattr(native_device, 'request_preferred_connection_parameters'):
                request = native_device.request_preferred_connection_parameters(params)
            else:
                return False

            status = getattr(request, 'status', getattr(request, 'Status', request))
            status_name = getattr(status, 'name', str(status))
            try:
                status_value = int(status)
            except (TypeError, ValueError):
                status_value = None
            succeeded = str(status_name).upper() == "SUCCESS" or status_value == 1
            if succeeded:
                self._merged_pair_conn_param_request = request
                retained = True
                request = None
            logger.info(
                "Merged System-BT preferred request session=%s side=%s address=%s status=%s retained=%s",
                session_id, side, address, status_name, retained,
                extra={"system_bt_merged": True})
            return retained
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to create merged System-BT preferred request session=%s side=%s address=%s: %s",
                session_id, side, address, exc,
                extra={"system_bt_merged": True})
            return False
        finally:
            # Failed/non-successful requests are never left to projection GC.
            if request is not None:
                try:
                    close = getattr(request, 'close', None)
                    if callable(close):
                        close()
                    else:
                        dispose = getattr(request, 'dispose', None)
                        if callable(dispose):
                            dispose()
                except Exception as exc:
                    logger.warning(
                        "Failed to close unretained preferred request session=%s side=%s address=%s: %s",
                        session_id, side, address, exc,
                        extra={"system_bt_merged": True})

    def _bridge_rumble_due(self):
        """Rate-gate only transports that require their own rumble cadence.

        The ESP32-S3 bridge keeps its existing ~7.5 ms gate. Merged Joy-Con pairs
        using System Bluetooth use BT_RUMBLE_MIN_INTERVAL so rumble writes do not
        starve input notifications. All other transports retain their native pacing.
        Separate timestamps ensure the bridge and Bluetooth gates cannot interfere.
        """
        if getattr(self, 'is_esp32s3_bridge', False):
            now_rt = time.perf_counter()
            if (now_rt - getattr(self, '_last_rumble_send_rt', 0.0)) >= 0.0075:
                self._last_rumble_send_rt = now_rt
                return True
            return False
        if self._uses_bt_rumble_pacing():
            now_rt = time.perf_counter()
            if (now_rt - getattr(self, '_last_bt_rumble_send_rt', 0.0)) >= BT_RUMBLE_MIN_INTERVAL:
                self._last_bt_rumble_send_rt = now_rt
                return True
            return False
        return True

    def _dispatch_rumble_coro(self, loop, coro):
        """Queue a rumble send with transport-appropriate in-flight semantics.

        Every System-Bluetooth controller reserves its slot on the scheduler
        thread. ESP32-S3 and wired USB retain direct submission and their existing
        worker-owned running flag. This changes ownership only, not pacing.
        """
        if loop is None or loop.is_closed():
            coro.close()
            return False

        if not self._uses_system_bt_single_flight():
            try:
                asyncio.run_coroutine_threadsafe(coro, loop)
            except Exception:
                coro.close()
                return False
            return True

        if not self._begin_rumble_dispatch():
            coro.close()
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:
            self._end_rumble_dispatch()
            coro.close()
            return False
        # Released here rather than in the worker's own finally: releasing in both
        # places would let the previous send's completion clear a slot the next one
        # had already reserved, reopening the pile-up this guard exists to stop.
        future.add_done_callback(lambda _f: self._end_rumble_dispatch())
        return True

    def _count_rumble_write(self, merged_session=None, side=None):
        """Report how many rumble writes actually reach the link, once per second.

        This is the number that separates a saturated link from a blocked driver: issuing
        more writes per second than the BLE connection interval has events for leaves none
        spare for input notifications. It is the only such measurement available from a
        user's terminal output.
        """
        now = time.perf_counter()
        self._rumble_write_count = getattr(self, '_rumble_write_count', 0) + 1
        window_start = getattr(self, '_rumble_write_window_start', 0.0)
        if window_start == 0.0:
            self._rumble_write_window_start = now
            return
        elapsed = now - window_start
        if elapsed >= BT_RUMBLE_RATE_LOG_INTERVAL:
            extra = {"system_bt_merged": True} if merged_session is not None else None
            logger.info(
                "Rumble writes: %.0f/s on %s%s",
                self._rumble_write_count / elapsed,
                getattr(self.device, 'address', 'unknown'),
                (f" session={merged_session} side={side}" if merged_session is not None else ""),
                extra=extra)
            self._rumble_write_count = 0
            self._rumble_write_window_start = now

    def _warn_slow_rumble_write(self, elapsed, timed_out=False, merged_session=None, side=None):
        """Report a backing-up BLE write queue, at most once every few seconds.

        Write latency is the signal that separates a healthy session from a frozen
        one: captured traces show 11-38 ms per write when input is fine and over a
        second once the queue runs away. Note this is only visible on a build with a
        console attached (Switch2Connect_v1.7_log.spec); the shipped spec sets
        console=False, where there is no stderr to write to.
        """
        now = time.perf_counter()
        if now - getattr(self, '_last_slow_rumble_write_warn', 0.0) < BT_RUMBLE_WRITE_WARN_INTERVAL:
            return
        self._last_slow_rumble_write_warn = now
        logger.warning(
            "Bluetooth rumble write %s after %.0f ms on %s -- the BLE write queue is "
            "backing up and input delivery may stutter%s",
            "timed out" if timed_out else "was slow",
            elapsed * 1000, getattr(self.device, 'address', 'unknown'),
            (f" session={merged_session} side={side}" if merged_session is not None else ""),
            extra=({"system_bt_merged": True} if merged_session is not None else None))

    async def _write_merged_system_bt_rumble(self, uuid, payload, pair_session_id, side):
        """Perform one pair-coordinator-granted GATT write for this side."""
        started = time.perf_counter()
        self._count_rumble_write(pair_session_id, side)
        try:
            await asyncio.wait_for(
                self.client.write_gatt_char(uuid, payload, response=False),
                timeout=BT_RUMBLE_WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            self._warn_slow_rumble_write(
                BT_RUMBLE_WRITE_TIMEOUT, timed_out=True,
                merged_session=pair_session_id, side=side)
            return "timeout"
        except Exception as exc:
            now = time.perf_counter()
            if now - getattr(self, '_last_merged_rumble_failure_warn', 0.0) >= BT_RUMBLE_WRITE_WARN_INTERVAL:
                self._last_merged_rumble_failure_warn = now
                logger.warning(
                    "Merged System-BT rumble write failed session=%s side=%s address=%s: %s",
                    pair_session_id, side, getattr(self.device, 'address', 'unknown'), exc,
                    extra={"system_bt_merged": True})
            return "error"
        else:
            elapsed = time.perf_counter() - started
            if elapsed >= BT_RUMBLE_WRITE_SLOW_WARN:
                self._warn_slow_rumble_write(
                    elapsed, merged_session=pair_session_id, side=side)
            return "ok"

    def _count_merged_pair_input_notification(self):
        if not self._merged_system_bt_scope():
            return
        now = time.perf_counter()
        vc = getattr(self, 'virtual_controller', None)
        coordinator = getattr(vc, '_system_bt_pair_rumble_coordinator', None)
        if coordinator is not None:
            coordinator.record_notification(self, now)
        previous = getattr(self, '_merged_input_last_rt', 0.0)
        gap = now - previous if previous else 0.0
        self._merged_input_last_rt = now
        self._merged_input_count = getattr(self, '_merged_input_count', 0) + 1
        self._merged_input_max_gap = max(getattr(self, '_merged_input_max_gap', 0.0), gap)
        start = getattr(self, '_merged_input_window_start', 0.0)
        if start == 0.0:
            self._merged_input_window_start = now
            return
        elapsed = now - start
        if elapsed >= 1.0:
            session_id = getattr(vc, '_system_bt_pair_session_id', 'unknown')
            side = 'Left' if self.is_joycon_left() else 'Right'
            logger.info(
                "Input notifications: %.0f/s max_gap=%.1fms session=%s side=%s address=%s",
                self._merged_input_count / elapsed,
                self._merged_input_max_gap * 1000.0,
                session_id, side, getattr(self.device, 'address', 'unknown'),
                extra={"system_bt_merged": True})
            self._merged_input_count = 0
            self._merged_input_max_gap = 0.0
            self._merged_input_window_start = now

    def _begin_rumble_dispatch(self):
        with self._rumble_inflight_lock:
            if self._rumble_task_running:
                return False
            self._rumble_task_running = True
            return True

    def _end_rumble_dispatch(self):
        with self._rumble_inflight_lock:
            self._rumble_task_running = False

    def _run_native_rumble_scheduler_once(self, vc):
        """Native Rumble (Switch 2 Emu Mode) scheduler tick.

        Returns False when Native Rumble does not apply so the caller keeps its
        existing path.  The NSO GameCube controller is intentionally left on the
        existing path for now.  A Pro Controller gets SDL3's left block on its
        left motor and the right block on its right motor; a Joy-Con (single or
        merged) gets its own side's block.

        Timeline playback: each packet carries the next 15 ms of the SDL3
        timeline (three 5 ms slots, _native_resample).  A packet is sent once
        its whole window lies NATIVE_RESAMPLE_MARGIN in the past, so windows go
        out every 15 ms and every frame in them has already arrived.  Playback
        starts at the first active frame's arrival, and an SDL3 stop is played
        in order like any other frame, so short pulses keep their full length.
        Only a host that went quiet for 500 ms is silenced at once.
        """
        if getattr(vc, 'mode', None) != "Switch2":
            return False
        if getattr(CONFIG, "rumble_mode", "Xbox") != "Native":
            return False
        if getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
            return False

        if getattr(self, '_rumble_task_running', False):
            return True

        now = time.perf_counter()
        snapshot = getattr(vc, 'native_frame_log_snapshot', None)
        log = snapshot() if callable(snapshot) else []
        is_pro = self.is_pro_controller()
        sides = (0, 1) if is_pro else ((0,) if self.is_joycon_left() else (1,))

        def dispatch(coro):
            return self._dispatch_rumble_coro(getattr(vc, 'loop', None), coro)

        def send(per_side):
            frames = per_side[0]
            frames_r = per_side[1] if len(per_side) > 1 else None
            dispatch(self._native_rumble_send_worker(tuple(frames), frames_r))

        def is_active(entry):
            return not all(_native_frames_silent((entry[1 + side],)) for side in sides)

        def slot_ready(earliest):
            # Every Native packet (timeline, trailing silence or host-gone
            # silence) sits on one 15 ms send grid per controller.  `target`
            # is the grid time this packet belongs to; it is never closer than
            # 15 ms (minus one scheduler tick) to the previous actual send, so
            # a late write cannot cause a burst of catch-up packets.
            target = max(earliest, getattr(self, '_native_next_send_at', 0.0))
            return now >= target, target

        def mark_sent(target):
            self._native_next_send_at = max(
                target + NATIVE_PACKET_INTERVAL,
                now + NATIVE_PACKET_INTERVAL - NATIVE_TICK_TOLERANCE)

        idle_at = getattr(self, '_native_idle_at', 0.0)
        host_gone = not log or now - log[-1][0] > NATIVE_HOST_TIMEOUT
        pending = [e for e in log if e[0] > idle_at]
        first_active = next((e for e in pending if is_active(e)), None)

        if host_gone or first_active is None:
            # Nothing left to play: send silence a few times, then idle.
            if host_gone and log:
                self._native_idle_at = log[-1][0]
            elif pending:
                self._native_idle_at = pending[-1][0]
            self._native_window_end = None
            if not getattr(self, 'rumble_stopped', False):
                # Silence stays on the 15 ms grid too: a packet sent right after
                # the last timeline packet would replace it on the controller
                # before it finished playing and cut the ending.
                ready, target = slot_ready(0.0)
                if not ready:
                    return True
                mark_sent(target)
                self._zero_count = getattr(self, '_zero_count', 0) + 1
                if log:
                    per_side = [[_native_silent_frame(log[-1][1 + side])] * 3 for side in sides]
                else:
                    per_side = [[VibrationData() for _ in range(3)] for _ in sides]
                send(per_side)
                if self._zero_count >= 3:
                    self.rumble_stopped = True
            return True

        # Timeline still to play: keep the scheduler ticking until it is done.
        self.rumble_stopped = False
        self._zero_count = 0
        start = getattr(self, '_native_window_end', None)
        if start is None:
            start = first_active[0]
        # A slow write (or a stall) can leave whole windows waiting: those are
        # dropped and only the newest complete one is played, so no backlog
        # builds up.  Windows stay on the same 15 ms timeline grid.
        start, end, dropped = _native_window(start, now)
        ready, target = slot_ready(end + NATIVE_RESAMPLE_MARGIN)
        if not ready:
            return True  # window not complete yet, or not this grid slot yet
        mark_sent(target)
        if dropped:
            self._native_dropped_windows = getattr(self, '_native_dropped_windows', 0) + dropped
        self._native_window_end = end
        per_side = [_native_resample(log, start, end, side) for side in sides]
        send(per_side)
        newest = log[-1]
        if not is_active(newest) and end >= newest[0]:
            # Played through the stop: go idle (silence follows on next ticks).
            self._native_idle_at = newest[0]
            self._native_window_end = None
        return True

    async def _native_rumble_send_worker(self, frames, frames_r=None):
        """Native Rumble send worker; same running-flag semantics as the simple worker."""
        # pair_sustain=False: the merged System-BT pair coordinator sends each
        # Native packet once instead of replaying it on its own cadence.
        kwargs = {'native': True, 'pair_sustain': False}
        if frames_r is not None:
            kwargs.update(vibration_r1=frames_r[0], vibration_r2=frames_r[1],
                          vibration_r3=frames_r[2])
        if self._uses_system_bt_single_flight():
            await self.set_vibration(frames[0], frames[1], frames[2], **kwargs)
            return
        self._rumble_task_running = True
        try:
            await self.set_vibration(frames[0], frames[1], frames[2], **kwargs)
        finally:
            self._rumble_task_running = False

    async def _simple_rumble_send_worker(self, v1, v2, v3):
        """Single-shot rumble send worker (non-audio-haptic path).

        Promoted from the per-tick inline `safe_send_single` closure so that no
        coroutine *function* object is created on every input report. System
        Bluetooth owns its slot in _dispatch_rumble_coro; every other transport
        retains its worker-owned running flag.
        """
        if self._uses_system_bt_single_flight():
            await self.set_vibration(v1, v2, v3)
            return
        self._rumble_task_running = True
        try:
            await self.set_vibration(v1, v2, v3)
        finally:
            self._rumble_task_running = False


    def _audio_haptic_send_worker_thread(self):
        """Persistent latest-only Audio Haptic sender.

        The thread and its asyncio loop are created at most once per controller
        session.  A Condition provides cadence waits and priority wake-ups while
        producers overwrite a single pending payload, preventing queue latency.
        """
        vc = getattr(self, 'virtual_controller', None)
        loop = getattr(vc, 'loop', None) if vc else None
        if not loop:
            with self._audio_haptic_send_condition:
                self._audio_haptic_rumble_task_running = False
                self._audio_haptic_sender_thread = None
            return

        local_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(local_loop)

        next_send_time = 0.0
        try:
            while True:
                with self._audio_haptic_send_condition:
                    while (not self._audio_haptic_sender_stop and
                           self._pending_audio_haptic_rumble is None):
                        self._audio_haptic_send_condition.wait()
                    if self._audio_haptic_sender_stop:
                        break

                    # Normal PCM updates retain the cadence.  Priority updates
                    # (traditional/trigger changes and zero flushes) wake now.
                    while not self._pending_audio_haptic_rumble_priority:
                        remaining = next_send_time - time.perf_counter()
                        if remaining <= 0:
                            break
                        self._audio_haptic_send_condition.wait(timeout=remaining)
                        if self._audio_haptic_sender_stop:
                            break
                    if self._audio_haptic_sender_stop:
                        break

                    payload_to_send = self._pending_audio_haptic_rumble
                    interval = self._pending_audio_haptic_rumble_interval
                    self._pending_audio_haptic_rumble = None
                    self._pending_audio_haptic_rumble_priority = False

                send_started = time.perf_counter()

                (
                    v1_c_l, v2_c_l, v3_c_l, v1_c_r, v2_c_r, v3_c_r,
                    t1_c_l, t2_c_l, t3_c_l, t1_c_r, t2_c_r, t3_c_r,
                    a1_c_l, a2_c_l, a3_c_l, a1_c_r, a2_c_r, a3_c_r
                ) = payload_to_send
                
                coros = []
                if self.is_pro_controller():
                    coros.append(self.set_vibration(
                        v1_c_l, v2_c_l, v3_c_l, False,
                        v1_c_r, v2_c_r, v3_c_r,
                        audio_overlay=(a1_c_l, a2_c_l, a3_c_l),
                        audio_overlay_r=(a1_c_r, a2_c_r, a3_c_r),
                        trigger_overlay=(t1_c_l, t2_c_l, t3_c_l),
                        trigger_overlay_r=(t1_c_r, t2_c_r, t3_c_r)))
                elif self.is_joycon_left():
                    coros.append(self.set_vibration(
                        v1_c_l, v2_c_l, v3_c_l,
                        audio_overlay=(a1_c_l, a2_c_l, a3_c_l),
                        trigger_overlay=(t1_c_l, t2_c_l, t3_c_l)))
                    # One scheduler owns both sides of an ESP32 merged pair.
                    # Preserve independent left/right payloads by sending the
                    # right half through its physical peer.
                    if (getattr(self, 'is_merged', False) and
                            getattr(self, 'is_esp32s3_bridge', False)):
                        peer = next((c for c in getattr(vc, 'controllers', ())
                                     if c is not self and c.is_joycon_right()), None)
                        if peer is not None:
                            peer._esp32_audio_present = self._esp32_audio_present
                            coros.append(peer.set_vibration(
                                v1_c_r, v2_c_r, v3_c_r,
                                audio_overlay=(a1_c_r, a2_c_r, a3_c_r),
                                trigger_overlay=(t1_c_r, t2_c_r, t3_c_r)))
                else:
                    coros.append(self.set_vibration(
                        v1_c_r, v2_c_r, v3_c_r,
                        audio_overlay=(a1_c_r, a2_c_r, a3_c_r),
                        trigger_overlay=(t1_c_r, t2_c_r, t3_c_r)))

                if not loop.is_closed():
                    for coro in coros:
                        try:
                            local_loop.run_until_complete(coro)
                        except Exception as e:
                            logger.debug(f"Audio haptic local loop error: {e}")

                next_send_time = send_started + interval
        finally:
            with self._audio_haptic_send_condition:
                self._audio_haptic_rumble_task_running = False
                self._audio_haptic_sender_thread = None
            try:
                local_loop.close()
            except Exception:
                pass

    async def _stereo_rumble_send_worker(
        self, v1_l, v2_l, v3_l, v1_r, v2_r, v3_r,
        t1_l, t2_l, t3_l, t1_r, t2_r, t3_r
    ):
        """Stereo (non-audio-haptic) rumble send worker.

        Non-System-Bluetooth transports retain their worker-owned running flag.
        System Bluetooth already owns the slot in _dispatch_rumble_coro.
        """
        reserved = self._uses_system_bt_single_flight()
        if not reserved:
            self._rumble_task_running = True
        try:
            if self.is_pro_controller():
                await self.set_vibration(
                    v1_l, v2_l, v3_l, False,
                    v1_r, v2_r, v3_r,
                    trigger_overlay=(t1_l, t2_l, t3_l),
                    trigger_overlay_r=(t1_r, t2_r, t3_r))
            elif self.is_joycon_left():
                await self.set_vibration(
                    v1_l, v2_l, v3_l,
                    trigger_overlay=(t1_l, t2_l, t3_l))
            else:
                await self.set_vibration(
                    v1_r, v2_r, v3_r,
                    trigger_overlay=(t1_r, t2_r, t3_r))
        finally:
            if not reserved:
                self._rumble_task_running = False

    async def _xbox_impulse_rumble_send_worker(
        self, v1_l, v2_l, v3_l, v1_r, v2_r, v3_r,
        i1_l, i2_l, i3_l, i1_r, i2_r, i3_r
    ):
        """Sends ordinary mono rumble plus final, side-specific Xbox impulse HF."""
        reserved = self._uses_system_bt_single_flight()
        if not reserved:
            self._rumble_task_running = True
        try:
            if self.is_pro_controller():
                await self.set_vibration(
                    v1_l, v2_l, v3_l, False,
                    v1_r, v2_r, v3_r,
                    impulse_overlay=(i1_l, i2_l, i3_l),
                    impulse_overlay_r=(i1_r, i2_r, i3_r))
            elif self.is_joycon_left():
                await self.set_vibration(
                    v1_l, v2_l, v3_l,
                    impulse_overlay=(i1_l, i2_l, i3_l))
            else:
                await self.set_vibration(
                    v1_r, v2_r, v3_r,
                    impulse_overlay=(i1_r, i2_r, i3_r))
        finally:
            if not reserved:
                self._rumble_task_running = False

    def _poke_rumble_scheduler(self, activate=False):
        try:
            if activate and power_saving.is_auto():
                self.rumble_stopped = False
            self._rumble_scheduler_event.set()
        except Exception:
            pass

    def _rumble_scheduler_loop(self):
        timer_acquired = False
        try:
            while getattr(self, '_rumble_scheduler_running', False):
                if power_saving.is_off():
                    if not timer_acquired:
                        timer_acquired = timer_resolution.acquire()
                    timeout = 0.0015
                elif power_saving.is_full():
                    if timer_acquired:
                        timer_resolution.release()
                        timer_acquired = False
                    timeout = None
                else:
                    active = not getattr(self, 'rumble_stopped', True)
                    if active:
                        if not timer_acquired:
                            timer_acquired = timer_resolution.acquire()
                    elif timer_acquired:
                        timer_resolution.release()
                        timer_acquired = False
                    timeout = 0.0015 if active else None
                self._rumble_scheduler_event.wait(timeout=timeout)
                self._rumble_scheduler_event.clear()
                if power_saving.is_full():
                    continue
                try:
                    self._run_rumble_scheduler_once()
                except Exception as e:
                    logger.debug(f"Async rumble scheduler failed: {e}")
        finally:
            if timer_acquired:
                timer_resolution.release()

    def _run_xbox_impulse_scheduler_once(self, vc):
        """Preserve Impulse Trigger without changing v0.12.11 Audio scheduling."""
        if not (getattr(vc, 'mode', None) == "Xbox One" and
                getattr(vc, 'driver_type', None) == "WinUHid" and
                hasattr(vc, 'get_xbox_impulse_state') and
                hasattr(vc, 'get_current_xbox_impulse_frames')):
            return False
        state = vc.get_xbox_impulse_state()
        if self.is_pro_controller():
            changed = (state['sequence_l'] != getattr(self, '_last_xbox_impulse_sequence_sent_l', state['sequence_l']) or
                       state['sequence_r'] != getattr(self, '_last_xbox_impulse_sequence_sent_r', state['sequence_r']))
            stop_changed = (state['stop_sequence_l'] != getattr(self, '_last_xbox_impulse_stop_sequence_sent_l', state['stop_sequence_l']) or
                            state['stop_sequence_r'] != getattr(self, '_last_xbox_impulse_stop_sequence_sent_r', state['stop_sequence_r']))
            active = state['left_active'] or state['right_active']
        elif self.is_joycon_left():
            changed = state['sequence_l'] != getattr(self, '_last_xbox_impulse_sequence_sent_l', state['sequence_l'])
            stop_changed = state['stop_sequence_l'] != getattr(self, '_last_xbox_impulse_stop_sequence_sent_l', state['stop_sequence_l'])
            active = state['left_active']
        else:
            changed = state['sequence_r'] != getattr(self, '_last_xbox_impulse_sequence_sent_r', state['sequence_r'])
            stop_changed = state['stop_sequence_r'] != getattr(self, '_last_xbox_impulse_stop_sequence_sent_r', state['stop_sequence_r'])
            active = state['right_active']
        if not (active or changed or stop_changed):
            return False
        if self.is_pro_controller():
            v1_l, v2_l, v3_l, zero_l = vc.get_current_vibration_frames(is_left=True)
            v1_r, v2_r, v3_r, zero_r = vc.get_current_vibration_frames(is_left=False)
        elif self.is_joycon_left():
            v1_l, v2_l, v3_l, zero_l = vc.get_current_vibration_frames(is_left=True)
            v1_r = v2_r = v3_r = VibrationData(); zero_r = True
        else:
            v1_r, v2_r, v3_r, zero_r = vc.get_current_vibration_frames(is_left=False)
            v1_l = v2_l = v3_l = VibrationData(); zero_l = True
        i1_l, i2_l, i3_l, izero_l = vc.get_current_xbox_impulse_frames(is_left=True)
        i1_r, i2_r, i3_r, izero_r = vc.get_current_xbox_impulse_frames(is_left=False)
        impulse_zero = ((izero_l and izero_r) if self.is_pro_controller()
                        else (izero_l if self.is_joycon_left() else izero_r))
        pending_impulse = getattr(self, '_pending_xbox_impulse_frames', None)
        if not impulse_zero and pending_impulse is None:
            pending_impulse = (i1_l, i2_l, i3_l, izero_l,
                               i1_r, i2_r, i3_r, izero_r)
            self._pending_xbox_impulse_frames = pending_impulse
            self._pending_xbox_impulse_sequences = (
                state['sequence_l'], state['sequence_r'],
                state['stop_sequence_l'], state['stop_sequence_r'])
        if pending_impulse is not None:
            (i1_l, i2_l, i3_l, izero_l,
             i1_r, i2_r, i3_r, izero_r) = pending_impulse
        is_zero = ((zero_l and izero_l and zero_r and izero_r) if self.is_pro_controller()
                   else (zero_l and izero_l if self.is_joycon_left() else zero_r and izero_r))
        if getattr(self, '_rumble_task_running', False):
            return True
        should_send = False
        if is_zero:
            if changed or stop_changed or not getattr(self, 'rumble_stopped', False):
                self._zero_count = getattr(self, '_zero_count', 0) + 1
                should_send = True
                if self._zero_count >= 3:
                    self.rumble_stopped = True
        else:
            self.rumble_stopped = False
            self._zero_count = 0
            should_send = self._bridge_rumble_due()
        if should_send:
            loop = getattr(vc, 'loop', None)
            if self._dispatch_rumble_coro(
                    loop,
                    self._xbox_impulse_rumble_send_worker(
                        v1_l, v2_l, v3_l, v1_r, v2_r, v3_r,
                        i1_l, i2_l, i3_l, i1_r, i2_r, i3_r)):
                sent_sequences = getattr(
                    self, '_pending_xbox_impulse_sequences', None)
                if sent_sequences is None:
                    sent_sequences = (
                        state['sequence_l'], state['sequence_r'],
                        state['stop_sequence_l'], state['stop_sequence_r'])
                (self._last_xbox_impulse_sequence_sent_l,
                 self._last_xbox_impulse_sequence_sent_r,
                 self._last_xbox_impulse_stop_sequence_sent_l,
                 self._last_xbox_impulse_stop_sequence_sent_r) = sent_sequences
                self._pending_xbox_impulse_frames = None
                self._pending_xbox_impulse_sequences = None
        return True



    def _run_rumble_scheduler_once(self):
        if not power_saving.rumble_allowed():
            return
        vc = getattr(self, 'virtual_controller', None)
        if vc is None:
            return
        current_time = time.perf_counter()
        last_rumble_time = getattr(self, 'last_rumble_time', 0)
        if current_time - last_rumble_time < 0.007:
            return
        self.last_rumble_time = current_time

        # Cache for diagnostics and cheap non-critical checks.  The ESP32 routing
        # decision re-checks the live timestamp at the send point to close the
        # first-PCM-packet race.
        self._esp32_audio_present = bool(vc._usbip_audio_stream_recent(current_time))

        # Tell the wired-USB client whether an audio-haptic PCM stream is engaged (any
        # form, including all-zero frames -- the stream keeps flowing while silent). The
        # client's write loop caps at 40 Hz while this is True, else 60 Hz for pure
        # traditional rumble. Only the wired _UsbHidClient exposes this attribute.
        client = getattr(self, 'client', None)
        if client is not None and hasattr(client, 'is_audio_haptic_active'):
            try:
                client.is_audio_haptic_active = vc._usbip_audio_stream_recent(current_time)
            except Exception:
                pass

        if getattr(vc, 'rumble_force_clear', False):
            self.rumble_stopped = False
            self._zero_count = 0
            vc.rumble_force_clear = False

        use_dualsense_stereo = (
            getattr(vc, 'mode', None) == "PS5" and
            getattr(vc, 'driver_type', None) == "USBIP"
        )

        # A merged ESP32 pair shares one DualSense Audio source.  Left owns the
        # cadence and sends both physical halves; Right must not duplicate it.
        if (use_dualsense_stereo and self.is_joycon_right() and
                getattr(self, 'is_merged', False) and
                getattr(self, 'is_esp32s3_bridge', False) and
                getattr(self, 'shared_client', None) is not None):
            return

        if not use_dualsense_stereo and self._run_native_rumble_scheduler_once(vc):
            return

        if not use_dualsense_stereo and self._run_xbox_impulse_scheduler_once(vc):
            return

        def dispatch_rumble_task(coro):
            return self._dispatch_rumble_coro(getattr(vc, 'loop', None), coro)

        if not use_dualsense_stereo:
            v1, v2, v3, is_zero = vc.get_current_vibration_frames(is_left=self.is_joycon_left())

            if not getattr(self, '_rumble_task_running', False):

                if is_zero:
                    if not getattr(self, 'rumble_stopped', False):
                        self._zero_count = getattr(self, '_zero_count', 0) + 1
                        dispatch_rumble_task(self._simple_rumble_send_worker(v1, v2, v3))
                        if self._zero_count >= 3:
                            self.rumble_stopped = True
                else:
                    self.rumble_stopped = False
                    self._zero_count = 0
                    if self._bridge_rumble_due():
                        dispatch_rumble_task(self._simple_rumble_send_worker(v1, v2, v3))
            return

        source_state = vc.get_usbip_ps5_rumble_source_state()
        if self.is_pro_controller():
            trigger_active = source_state['trigger_active_l'] or source_state['trigger_active_r']
            audio_active = source_state['audio_active_l'] or source_state['audio_active_r']
        elif self.is_joycon_left():
            trigger_active = source_state['trigger_active_l']
            audio_active = source_state['audio_active_l']
        else:
            trigger_active = source_state['trigger_active_r']
            audio_active = source_state['audio_active_r']

        traditional_active = source_state['traditional_active']
        traditional_seq = source_state['traditional_seq']
        traditional_stop_seq = source_state['traditional_stop_seq']
        trigger_seq = source_state['trigger_seq']
        audio_seq = source_state['audio_seq']
        traditional_changed = traditional_seq != getattr(self, '_last_usbip_traditional_seq_sent', -1)
        traditional_stop_changed = traditional_stop_seq != getattr(self, '_last_usbip_traditional_stop_seq_sent', -1)
        trigger_changed = trigger_seq != getattr(self, '_last_usbip_trigger_seq_sent', -1)
        audio_changed = audio_seq != getattr(self, '_last_usbip_audio_seq_seen', -1)
        non_audio_due = (
            traditional_active or trigger_active or
            traditional_changed or traditional_stop_changed or trigger_changed
        )
        is_zero_state = not (traditional_active or trigger_active or audio_active)
        send_due = False
        send_interval = USBIP_AUDIO_HAPTIC_RUMBLE_INTERVAL
        send_priority = False
        send_reason = None

        if is_zero_state:
            if not getattr(self, 'rumble_stopped', False) or traditional_stop_changed:
                send_due = True
                send_interval = 0.0075 if getattr(self, 'is_esp32s3_bridge', False) else 0.0
                send_priority = True
                send_reason = 'zero_flush'
        elif non_audio_due:
            if self._bridge_rumble_due():
                send_due = True
                send_interval = 0.0075 if getattr(self, 'is_esp32s3_bridge', False) else 0.0
                send_priority = True
                if trigger_changed or trigger_active:
                    send_reason = 'trigger_seq'
                elif traditional_stop_changed:
                    send_reason = 'traditional_stop'
                else:
                    send_reason = 'traditional_seq'
        elif audio_active and (
            audio_changed or
            current_time - getattr(self, '_last_usbip_audio_haptic_rumble_rt', 0.0) >= USBIP_AUDIO_HAPTIC_RUMBLE_INTERVAL
        ):
            send_due = current_time - getattr(self, '_last_usbip_audio_haptic_rumble_rt', 0.0) >= USBIP_AUDIO_HAPTIC_RUMBLE_INTERVAL
            send_reason = 'audio_interval' if send_due else None

        self._last_usbip_audio_seq_seen = audio_seq

        if not send_due:
            return

        v1_l, v2_l, v3_l, is_zero_l = vc.get_current_vibration_frames(is_left=True)
        v1_r, v2_r, v3_r, is_zero_r = vc.get_current_vibration_frames(is_left=False)
        t1_l, t2_l, t3_l, trigger_zero_l = vc.get_current_adaptive_trigger_frames(is_left=True)
        t1_r, t2_r, t3_r, trigger_zero_r = vc.get_current_adaptive_trigger_frames(is_left=False)
        a1_l, a2_l, a3_l, audio_zero_l = vc.get_current_audio_haptic_frames(is_left=True)
        a1_r, a2_r, a3_r, audio_zero_r = vc.get_current_audio_haptic_frames(is_left=False)

        if self.is_pro_controller():
            is_zero = is_zero_l and is_zero_r and trigger_zero_l and trigger_zero_r and audio_zero_l and audio_zero_r
        elif self.is_joycon_left():
            is_zero = is_zero_l and trigger_zero_l and audio_zero_l
        else:
            is_zero = is_zero_r and trigger_zero_r and audio_zero_r

        pending_payload = (
            v1_l, v2_l, v3_l, v1_r, v2_r, v3_r,
            t1_l, t2_l, t3_l, t1_r, t2_r, t3_r,
            a1_l, a2_l, a3_l, a1_r, a2_r, a3_r)

        if is_zero:
            if not getattr(self, 'rumble_stopped', False):
                self._zero_count = getattr(self, '_zero_count', 0) + 1
                if self._zero_count >= 3:
                    self.rumble_stopped = True
        else:
            self.rumble_stopped = False
            self._zero_count = 0

        self._last_usbip_traditional_seq_sent = traditional_seq
        self._last_usbip_traditional_stop_seq_sent = traditional_stop_seq
        self._last_usbip_trigger_seq_sent = trigger_seq
        self._last_usbip_audio_haptic_rumble_rt = current_time

        start_worker = False
        with self._audio_haptic_send_condition:
            self._pending_audio_haptic_rumble = pending_payload
            self._pending_audio_haptic_rumble_interval = send_interval
            if send_priority:
                self._pending_audio_haptic_rumble_priority = True
            self._audio_haptic_send_condition.notify()
            if not self._audio_haptic_rumble_task_running:
                self._audio_haptic_rumble_task_running = True
                self._audio_haptic_sender_stop = False
                start_worker = True

        if start_worker:
            sender_thread = threading.Thread(
                target=self._audio_haptic_send_worker_thread,
                daemon=True,
                name=f"AudioHapticSender-{getattr(self.device, 'address', 'unknown')}",
            )
            self._audio_haptic_sender_thread = sender_thread
            sender_thread.start()

    async def set_vibration(self, vibration: VibrationData, vibration2 = VibrationData(), vibration3 = VibrationData(), ignore_freq_scaling = False, vibration_r1 = None, vibration_r2 = None, vibration_r3 = None, direct_amplitude = False, audio_overlay = None, audio_overlay_r = None, trigger_overlay = None, trigger_overlay_r = None, impulse_overlay = None, impulse_overlay_r = None, pair_sustain = True, native = False):
        strength = getattr(CONFIG, "vibration_strength", 5)
        freq_setting = getattr(CONFIG, "vibration_frequency", 10)
        is_pro = self.is_pro_controller()
        is_switch1 = getattr(CONFIG, "simulation_mode", "PS5") == "Switch1"
        rumble_mode = getattr(CONFIG, "rumble_mode", "Xbox")
        simulation_mode = getattr(CONFIG, "simulation_mode", "PS5")

        # Use direct_amplitude from the audio-haptics path to determine whether
        # the direct_gain needs to be included in the cache key.
        _use_direct = bool(direct_amplitude or audio_overlay is not None or audio_overlay_r is not None)
        self.is_audio_haptic_active = _use_direct

        # Derived-config cache: keyed on all settings that influence multipliers/factors.
        # A settings change produces a new key -> automatic cache miss.
        _cache_key = (strength, freq_setting, rumble_mode, simulation_mode, is_pro,
                      ignore_freq_scaling, _use_direct)
        _cfg_cache = getattr(self, '_vibration_config_cache', None)
        if _cfg_cache is None:
            self._vibration_config_cache = {}
            _cfg_cache = self._vibration_config_cache
        if _cache_key not in _cfg_cache:
            _cfg_cache[_cache_key] = _compute_vibration_config(
                strength, freq_setting, rumble_mode, simulation_mode, is_pro,
                ignore_freq_scaling, _use_direct)
            # Evict if cache grows too large (settings changed repeatedly).
            if len(_cfg_cache) > 32:
                _cfg_cache.clear()
                _cfg_cache[_cache_key] = _compute_vibration_config(
                    strength, freq_setting, rumble_mode, simulation_mode, is_pro,
                    ignore_freq_scaling, _use_direct)
        lf_multiplier, hf_multiplier, freq_factor_lf, freq_factor_hf, direct_gain = _cfg_cache[_cache_key]

        def map_y700_switch_amp_to_ble(value):
            # Thin wrapper so existing in-function references continue to work;
            # actual logic lives in the module-level _vib_map_y700_to_ble().
            return _vib_map_y700_to_ble(value, direct_gain)

        def convert_y700_audio_haptic_frame(v: VibrationData) -> VibrationData:
            return _vib_convert_y700_frame(v, direct_gain)

        def merge_ble_vibrations(*sources: VibrationData) -> VibrationData:
            return _vib_merge_ble(*sources)

        def scale_and_clamp(v: VibrationData, force_direct_amplitude = None) -> VibrationData:
            use_direct_amplitude = direct_amplitude if force_direct_amplitude is None else force_direct_amplitude
            is_switch1 = getattr(CONFIG, "simulation_mode", "PS5") == "Switch1"

            is_pure_switch_rumble = rumble_mode in ("Switch", "PS5")

            if use_direct_amplitude:
                lf_f = min(511, max(1, int(v.lf_freq)))
                hf_f = min(511, max(1, int(v.hf_freq)))
                # Apply the PS5 Emu Mode / Xbox Rumble Strength=5 high-frequency dynamic
                # mask so Audio-Haptics HF amplitude tracks frequency like ordinary
                # rumble.  The mask is fixed at the S=5 curve; overall strength scaling
                # (S10 = 2x S5, linear) is supplied by direct_gain at encode time, so LF
                # is untouched here.  Mirrors the Xbox-path hf_mapped computation exactly.
                if v.hf_freq > 0:
                    max_hf_freq = min(511, max(1, int(256.0 + 255.0 * (4.0 / 9.0))))
                    min_hf_freq = lf_f
                    denom = max(1.0, max_hf_freq - min_hf_freq)
                    hf_mapped = 1.0 + ((hf_f - min_hf_freq) / denom) * 9.0
                    hf_mapped = min(10.0, max(1.0, hf_mapped))
                    hf_mask = _hf_mask_at_strength5(hf_mapped, is_pro)
                else:
                    hf_mask = 1.0
                lf_scaled = v.lf_amp * lf_multiplier
                hf_scaled = v.hf_amp * hf_mask * hf_multiplier
                return VibrationData(
                    lf_freq=lf_f,
                    lf_en_tone=v.lf_en_tone,
                    lf_amp=min(29000, max(0, int(lf_scaled))),
                    hf_freq=hf_f,
                    hf_en_tone=v.hf_en_tone,
                    hf_amp=min(29000, max(0, int(hf_scaled)))
                )

            if ignore_freq_scaling or (is_pure_switch_rumble and not is_switch1):
                scaled_lf_freq = min(511, max(1, int(v.lf_freq)))
                scaled_hf_freq = min(511, max(1, int(v.hf_freq)))
                lf_mask = 1.0
                hf_mask = 1.0
            else:
                if is_pure_switch_rumble:
                    scaled_lf_freq = min(511, max(1, int(v.lf_freq)))
                    scaled_hf_freq = min(511, max(1, int(v.hf_freq)))
                    
                    if is_switch1 and is_pro:
                        # Artificial Frequency Expander: Switch OS compresses Pro Controller frequencies.
                        # Map 0-24% frequency evenly to 0-100% (0-511). Cap at 511.
                        scaled_hf_freq = min(511, int(scaled_hf_freq * 4.167))
                        
                        # Map 98% LF (approx 501) to Xbox Rumble LF (0x0e1 / 225) to deepen bass within limits
                        if scaled_lf_freq <= 501:
                            scaled_lf_freq = 0x0e1
                        else:
                            scaled_lf_freq = min(511, int(0x0e1 + ((scaled_lf_freq - 501) / 10.0) * (511 - 0x0e1)))
                    elif is_switch1 and not is_pro:
                        # Joy-Con Frequency:
                        # HF: Map 0-73% frequency evenly to 0-100% (0-511). Cap at 511.
                        scaled_hf_freq = min(511, int(scaled_hf_freq * 1.369863))
                        
                        # LF: Map 0-100% (0-511) evenly to the new 0-100% output range (225-511). Cap at 511.
                        scaled_lf_freq = 225 + (scaled_lf_freq / 511.0) * (511 - 225)
                        scaled_lf_freq = min(511, max(225, int(scaled_lf_freq)))
                else:
                    # 1. First apply the frequency expansion mask (if Pro)
                    if is_pro:
                        expanded_lf_freq = v.lf_freq
                        expanded_hf_freq = v.hf_freq
                        
                        # Map 98% LF (approx 501) to Xbox Rumble LF (0x0e1 / 225) to deepen bass within limits
                        if expanded_lf_freq <= 501:
                            expanded_lf_freq = 0x0e1
                        else:
                            expanded_lf_freq = min(511, int(0x0e1 + ((expanded_lf_freq - 501) / 10.0) * (511 - 0x0e1)))
                    else:
                        expanded_lf_freq = v.lf_freq
                        expanded_hf_freq = v.hf_freq
                        
                    # 2. Then apply the Xbox Rumble frequency reduction mask on top of the expanded frequencies

                    new_min_lf = 0.5 * expanded_lf_freq + 0.5
                    temp_lf_freq = new_min_lf + (expanded_lf_freq - new_min_lf) * freq_factor_lf

                    new_min_hf = 0.5 * expanded_hf_freq + 0.5
                    temp_hf_freq = new_min_hf + (expanded_hf_freq - new_min_hf) * freq_factor_hf

                    # Clamped actual output frequencies
                    scaled_lf_freq = min(511, max(1, int(temp_lf_freq)))
                    scaled_hf_freq = min(511, max(1, int(temp_hf_freq)))

                # LF (large motor thumps) is not targeted for high-frequency small motor simulation masking
                lf_mask = 1.0

                # Determine if the target is mid-high frequency simulating small motor (using original frequency v.hf_freq)
                if v.hf_freq > 0 and not (not is_pro and is_switch1 and is_pure_switch_rumble):
                    # Calculate the dynamic range limits of the high-frequency channel
                    # Upper limit (for max hf_freq = 511) when slider is at maximum F=10 (non-stretching):
                    freq_factor_hf_at_10 = 4.0 / 9.0
                    max_hf_freq = min(511, max(1, int(256.0 + 255.0 * freq_factor_hf_at_10)))
                    # Lower limit is the current output low frequency (scaled_lf_freq)
                    min_hf_freq = scaled_lf_freq

                    denom = max(1.0, max_hf_freq - min_hf_freq)
                    hf_mapped = 1.0 + ((scaled_hf_freq - min_hf_freq) / denom) * 9.0
                    hf_mapped = min(10.0, max(1.0, hf_mapped))

                    # Calculate base mask values at Strength=5 (F=1 -> 0.25, F=5 -> 0.1, F=10 -> 0.24 for Pro; F=1 -> 0.19, F=5 -> 0.095, F=10 -> 0.06 for Joy-Con)
                    mask_at_5 = _hf_mask_at_strength5(hf_mapped, is_pro)

                    # Calculate target mask values at Strength=10 (F=1 -> 0.34375, F=5 -> 0.1375, F=10 -> 0.33 for Pro; F=1 -> 0.8, F=5 -> 0.4, F=10 -> 0.4 for Joy-Con)
                    if is_pro:
                        if hf_mapped <= 5.0:
                            mask_at_10 = 0.34375 - 0.0515625 * (hf_mapped - 1.0)
                        else:
                            mask_at_10 = 0.1375 + 0.0385 * (hf_mapped - 5.0)
                    else:
                        if hf_mapped <= 5.0:
                            mask_at_10 = 0.391875 - 0.048984375 * (hf_mapped - 1.0)
                        else:
                            mask_at_10 = 0.1959375 + 0.0088125 * (hf_mapped - 5.0)

                    # Linearly interpolate mask between Strength=5 and Strength=10 curves
                    if strength >= 5:
                        t = (strength - 5.0) / 5.0
                        t = min(1.0, max(0.0, t))
                        hf_mask = mask_at_5 + (mask_at_10 - mask_at_5) * t
                    else:
                        hf_mask = mask_at_5
                        
                    # Scale the mask for the new intensity limits
                    if is_pro:
                        if is_switch1 and is_pure_switch_rumble:
                            hf_mask *= 2.0  # 4.0 / 2.0
                        elif is_switch1 or not is_pure_switch_rumble:
                            hf_mask *= 1.0  # 2.0 / 2.0
                    elif not is_pro and is_switch1:
                        hf_mask *= 1.0
                else:
                    hf_mask = 1.0
            scaled_lf = min(1023, max(0, int(v.lf_amp * lf_multiplier * lf_mask)))
            scaled_hf = min(1023, max(0, int(v.hf_amp * hf_multiplier * hf_mask)))
            
            return VibrationData(
                lf_freq=scaled_lf_freq,
                lf_en_tone=v.lf_en_tone,
                lf_amp=scaled_lf,
                hf_freq=scaled_hf_freq,
                hf_en_tone=v.hf_en_tone,
                hf_amp=scaled_hf
            )

        def scaled_audio_frame(v):
            return convert_y700_audio_haptic_frame(scale_and_clamp(v, True))

        def merge_scaled_frame(base, trigger=None, audio=None, impulse=None):
            if native:
                # Native Rumble: no strength/frequency processing and no overlay
                # merging; only the SDL3-equivalent amplitude cap.
                return _native_rumble_frame(base)
            scaled_base = scale_and_clamp(base, force_direct_amplitude=False)
            scaled_trigger = scale_and_clamp(trigger, force_direct_amplitude=False) if trigger is not None else None
            scaled_audio = scaled_audio_frame(audio) if audio is not None else None
            if scaled_trigger is not None or scaled_audio is not None:
                final_vib = _vib_merge_ble_source_aware(scaled_base, scaled_trigger, scaled_audio)
            else:
                final_vib = merge_ble_vibrations(scaled_base)
                
                
            # Impulse Trigger remains an independent HF overlay on top of the
            # v0.12.11 Audio Haptic mix; it never changes Audio cadence/routing.
            if impulse is not None and int(getattr(impulse, 'hf_amp', 0)) > 0:
                dynamic_frequency = getattr(CONFIG, 'impulse_trigger_dynamic_frequency', True)
                output_impulse = (_apply_xbox_impulse_hf_mask(impulse, is_pro)
                                  if dynamic_frequency else impulse)
                output_impulse.hf_amp = min(
                    _switch_strength10_hf_cap(is_pro),
                    _scale_impulse_release_amplitude(_apply_xbox_impulse_strength(
                        getattr(impulse, 'impulse_raw', 0), dynamic_frequency, is_pro,
                        getattr(CONFIG, 'impulse_trigger_strength', 5)),
                        getattr(impulse, 'impulse_scale', 1.0)))
                # Ordinary HF and Impulse share the same physical HF actuator.
                final_vib.hf_amp = _merge_hf_with_impulse(
                    final_vib.hf_amp, output_impulse.hf_amp, is_pro)
                final_vib.hf_freq = output_impulse.hf_freq
            if not is_pro:
                final_vib = _limit_joycon_total_amplitude(final_vib)
            return final_vib

        v1 = merge_scaled_frame(
            vibration,
            trigger_overlay[0] if trigger_overlay is not None else None,
            audio_overlay[0] if audio_overlay is not None else None,
            impulse_overlay[0] if impulse_overlay is not None else None)
        v2 = merge_scaled_frame(
            vibration2,
            trigger_overlay[1] if trigger_overlay is not None else None,
            audio_overlay[1] if audio_overlay is not None else None,
            impulse_overlay[1] if impulse_overlay is not None else None)
        v3 = merge_scaled_frame(
            vibration3,
            trigger_overlay[2] if trigger_overlay is not None else None,
            audio_overlay[2] if audio_overlay is not None else None,
            impulse_overlay[2] if impulse_overlay is not None else None)

        encode_frame = lambda v: v.get_bytes()
        motor_vibrations = (0x50 + (self.vibration_packet_id & 0x0F)).to_bytes(1, 'little') + encode_frame(v1) + encode_frame(v2) + encode_frame(v3)
        
        try:
            if getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
                # Use the SW2 command channel for GameCube rumble instead of hardcoded 0x0012
                uuid_to_use = getattr(self, 'command_write_uuid', COMMAND_WRITE_UUID)
                is_on = vibration.lf_amp > 0 or vibration.hf_amp > 0
                payload = bytearray([0x0A, 0x91, 0x01, 0x02, 0x00, 0x04, 0x00, 0x00, 0x01 if is_on else 0x00, 0x00, 0x00, 0x00])
            else:
                uuid_to_use = VIBRATION_WRITE_PRO_CONTROLLER_UUID if self.is_pro_controller() else (
                    VIBRATION_WRITE_JOYCON_L_UUID if self.is_joycon_left() else VIBRATION_WRITE_JOYCON_R_UUID
                )
                
                if self.is_pro_controller() and vibration_r1 is not None:
                    v1_r = merge_scaled_frame(
                        vibration_r1,
                        trigger_overlay_r[0] if trigger_overlay_r is not None else None,
                        audio_overlay_r[0] if audio_overlay_r is not None else None,
                        impulse_overlay_r[0] if impulse_overlay_r is not None else None)
                    v2_r = merge_scaled_frame(
                        vibration_r2,
                        trigger_overlay_r[1] if trigger_overlay_r is not None else None,
                        audio_overlay_r[1] if audio_overlay_r is not None else None,
                        impulse_overlay_r[1] if impulse_overlay_r is not None else None)
                    v3_r = merge_scaled_frame(
                        vibration_r3,
                        trigger_overlay_r[2] if trigger_overlay_r is not None else None,
                        audio_overlay_r[2] if audio_overlay_r is not None else None,
                        impulse_overlay_r[2] if impulse_overlay_r is not None else None)
                    motor_vibrations_r = (0x50 + (self.vibration_packet_id & 0x0F)).to_bytes(1, 'little') + encode_frame(v1_r) + encode_frame(v2_r) + encode_frame(v3_r)
                    # Match y700/Switch2 raw02 layout: left motor block first,
                    # then right motor block.  Reversing these makes DualSense
                    # Ch2 drive the right motor and Ch3 drive the left motor.
                    payload = b'\x00' + motor_vibrations + motor_vibrations_r
                else:
                    payload = (b'\x00' + motor_vibrations + motor_vibrations) if self.is_pro_controller() else (b'\x00' + motor_vibrations)

                # ESP32 bridge + merged Joy-Con pair rumble routing.
                # Default "shadow" mode pushes the latest payload to the firmware
                # rumble shadow; a firmware task re-sends it to BLE at a steady,
                # hardware-timed cadence (no Windows/asyncio jitter, no per-host
                # re-send loop).  Other modes are kept for A/B testing:
                #   "shadow" (default) -- firmware-driven sustain (smoothest)
                #   "pair" / "mirror"  -- host-driven wrpair dispatcher
                #   "single"           -- direct per-controller write (original)
                shared = getattr(self, 'shared_client', None)
                vc = getattr(self, 'virtual_controller', None)
                audio_present = bool(
                    vc is not None and
                    vc._usbip_audio_stream_recent(time.perf_counter())
                )

                # A Pro Controller has no merged-pair branch below, but the same
                # Audio ownership rule applies: never issue immediate BLE writes
                # while PCM is streaming.
                if (self.is_pro_controller()
                        and getattr(self, 'is_esp32s3_bridge', False)
                        and shared is not None
                        and audio_present):
                    shared.send_rumble_shadow(self.channel, payload)
                    self.vibration_packet_id += 1
                    return

                if (not self.is_pro_controller()
                        and getattr(self, 'is_esp32s3_bridge', False)
                        and getattr(self, 'is_merged', False)
                        and shared is not None):

                    # PCM ownership overrides every A/B pair-mode setting.  This
                    # prevents "single" or "pair" from issuing immediate writes
                    # during Audio Haptics and reproducing the 0.12.2 lock-up.
                    if audio_present:
                        shared.send_rumble_shadow(self.channel, payload)
                        self.vibration_packet_id += 1
                        return

                    try:
                        _pair_mode = getattr(__import__('config', fromlist=['CONFIG']).CONFIG,
                                             'esp32_bridge_pair_mode', 'shadow')
                    except Exception:
                        _pair_mode = 'shadow'

                    if _pair_mode == 'single':
                        # Fall through to direct write below for A/B comparison.
                        pass
                    elif _pair_mode == 'shadow':
                        # Audio owns the entire physical rumble transport while PCM
                        # is streaming, including silent PCM and ordinary motor
                        # reports.  Only after the 0.5s inactivity grace may ordinary
                        # rumble use the immediate 0.12.2-style path.
                        if not shared.send_rumble_direct(self.channel, payload):
                            # Old/unknown firmware: remain on the Audio-safe path.
                            shared.send_rumble_shadow(self.channel, payload)
                        self.vibration_packet_id += 1
                        return
                    else:
                        dispatcher = shared.get_or_create_rumble_dispatcher()
                        if not dispatcher._running:
                            dispatcher.start()
                        if self.is_joycon_left():
                            dispatcher.submit_left(self.channel, uuid_to_use, payload)
                        else:
                            dispatcher.submit_right(self.channel, uuid_to_use, payload)
                        self.vibration_packet_id += 1
                        return

            vc = getattr(self, 'virtual_controller', None)
            publish_pair = getattr(vc, '_publish_system_bt_pair_rumble', None)
            if publish_pair is not None and self._merged_system_bt_scope():
                active = any(
                    int(getattr(frame, 'lf_amp', 0)) > 0 or
                    int(getattr(frame, 'hf_amp', 0)) > 0
                    for frame in (v1, v2, v3)
                )
                if publish_pair(
                        self, uuid_to_use, payload, active,
                        sustain=pair_sustain):
                    # The pair coordinator stamps and advances the rolling packet id
                    # only when a physical write is actually dispatched.
                    return

            if self._uses_bt_rumble_pacing():
                # Backstop only for merged Joy-Con on System Bluetooth. Those two
                # links share the event budget and a stalled write can freeze input.
                write_started = time.perf_counter()
                self._count_rumble_write()
                try:
                    await asyncio.wait_for(
                        self.client.write_gatt_char(uuid_to_use, payload, response=False),
                        timeout=BT_RUMBLE_WRITE_TIMEOUT)
                except asyncio.TimeoutError:
                    self._warn_slow_rumble_write(BT_RUMBLE_WRITE_TIMEOUT, timed_out=True)
                else:
                    elapsed = time.perf_counter() - write_started
                    if elapsed >= BT_RUMBLE_WRITE_SLOW_WARN:
                        self._warn_slow_rumble_write(elapsed)
            else:
                # Exact v1.7 transport semantics: let the native Bluetooth/USB
                # implementation complete the write without an upper-layer timeout.
                await self.client.write_gatt_char(uuid_to_use, payload, response=False)
        except Exception as e:
            logger.debug(f"Vibration write failed: {e}")

        self.vibration_packet_id += 1

    async def set_leds(self, player_number: int, reversed=False):
        if player_number > 8: player_number = 8
        value = LED_PATTERN[player_number]
        if reversed: value = reverse_bits(value, 4)
        data = value.to_bytes().ljust(4, b'\0')
        await self.write_command(COMMAND_LEDS, SUBCOMMAND_LEDS_SET_PLAYER, data)

    async def play_vibration_preset(self, preset_id: int):
        await self.write_command(COMMAND_VIBRATION, SUBCOMMAND_VIBRATION_PLAY_PRESET, preset_id.to_bytes().ljust(4, b'\0'))

    async def read_memory(self, length: int, address: int):
        if length > 0x4F: raise Exception("Maximum read size is 0x4F bytes")
        data = await self.write_command(COMMAND_MEMORY, SUBCOMMAND_MEMORY_READ, length.to_bytes() + b'\x7e\0\0' + address.to_bytes(length=4,byteorder='little'))
        if (data[0] != length or decodeu(data[4:8]) != address):
            raise Exception(f"Unexpected response from read commmand : {data}")
        return data[8:]

    async def read_controller_info(self):
        info = await self.read_memory(0x40, ADDRESS_CONTROLLER_INFO)
        return ControllerInfo(info)

    async def read_calibration_data(self):
        # Stick calibration lives in factory data (primary 0x130A8 / secondary
        # 0x130E8, 9 bytes each) with an optional user override in the user
        # calibration region (0x1FC040 / 0x1FC060, prefixed by a 2-byte magic, so
        # the real data starts +2 at 0x1FC042 / 0x1FC062). Verified against
        # switch2_controller_research memory_layout.md. Prefer the user override
        # when present, else fall back to factory.
        calibration_data_1 = await self.read_memory(0x0b, CALIBRATION_USER_JOYSTICK_1)
        if (decodeu(calibration_data_1[:3]) == 0xFFFFFF):
            calibration_data_1 = await self.read_memory(0x0b, CALIBRATION_JOYSTICK_1)
        calibration_data_2 = await self.read_memory(0x0b, CALIBRATION_USER_JOYSTICK_2)
        if (decodeu(calibration_data_2[:3]) == 0xFFFFFF):
            calibration_data_2 = await self.read_memory(0x0b, CALIBRATION_JOYSTICK_2)

        if self.is_joycon_left():
            return StickCalibrationData(calibration_data_1), None
        if self.is_joycon_right():
            return None, StickCalibrationData(calibration_data_1)

        cal_1 = StickCalibrationData(calibration_data_1)
        cal_2 = StickCalibrationData(calibration_data_2)

        # The NSO GameCube controller doesn't always populate usable stick
        # calibration at these addresses (the research docs note not all factory
        # fields are initialised per controller type), and a partial read over the
        # ESP32-S3 bridge can return garbage that pins a stick to an extreme
        # (stuck bottom-left) or collapses its range (no response). Use the real
        # calibration when the read is valid; otherwise fall back to the reference
        # pairing app's fixed centered calibration.
        if getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
            if not cal_1.valid:
                cal_1 = make_fixed_stick_calibration()
            if not cal_2.valid:
                cal_2 = make_fixed_stick_calibration()
        return cal_1, cal_2

    def apply_in_app_joystick_calibration(self):
        cal_data = get_calibration_entry(getattr(CONFIG, "joystick_calibration_data", {}) or {}, self)
        if not isinstance(cal_data, dict):
            return
        try:
            if self.is_joycon_left():
                if "left" in cal_data:
                    self.stick_calibration = StickCalibrationData.from_values(cal_data["left"])
                    logger.info(f"Loaded in-app left joystick calibration for {self.device.address}")
                return
            if self.is_joycon_right():
                if "right" in cal_data:
                    self.second_stick_calibration = StickCalibrationData.from_values(cal_data["right"])
                    logger.info(f"Loaded in-app right joystick calibration for {self.device.address}")
                return
            if "left" in cal_data:
                self.stick_calibration = StickCalibrationData.from_values(cal_data["left"])
            if "right" in cal_data:
                self.second_stick_calibration = StickCalibrationData.from_values(cal_data["right"])
            logger.info(f"Loaded in-app joystick calibration for {self.device.address}")
        except Exception as e:
            logger.warning(f"Invalid in-app joystick calibration for {self.device.address}: {e}")

    async def pair(self, host_mac_value=None):
        # host_mac_value lets callers pair the controller to a host other than the
        # local PC Bluetooth adapter -- the ESP32-S3 bridge passes its own BLE MAC so
        # the controller bonds to the bridge and reconnects to it on a button press.
        if host_mac_value is None:
            from utils import get_local_mac_value
            host_mac_value = get_local_mac_value()
        mac_value = host_mac_value
        await self.write_command(COMMAND_PAIR, SUBCOMMAND_PAIR_SET_MAC,b"\x00\x02" +  mac_value.to_bytes(6, 'little') + mac_value.to_bytes(6, 'little'))
        ltk1 = bytes([0x00, 0xea, 0xbd, 0x47, 0x13, 0x89, 0x35, 0x42, 0xc6, 0x79, 0xee, 0x07, 0xf2, 0x53, 0x2c, 0x6c, 0x31])
        await self.write_command(COMMAND_PAIR, SUBCOMMAND_PAIR_LTK1, ltk1)
        ltk2 = bytes([0x00, 0x40, 0xb0, 0x8a, 0x5f, 0xcd, 0x1f, 0x9b, 0x41, 0x12, 0x5c, 0xac, 0xc6, 0x3f, 0x38, 0xa0, 0x73])
        await self.write_command(COMMAND_PAIR, SUBCOMMAND_PAIR_LTK2, ltk2)
        await self.write_command(COMMAND_PAIR, SUBCOMMAND_PAIR_FINISH, b'\0')

    async def enable_input_notify_callback(self):
        # Immutable for a connected controller; avoid repeated attribute walks on
        # every wired report while leaving all live profile/config reads untouched.
        product_id = getattr(self.controller_info, 'product_id', 0)
        device_address = self.device.address
        input_phase_diagnostics = os.environ.get(
            "SWITCH2_INPUT_RATE_DIAGNOSTICS", "0").lower() in (
                "1", "true", "yes", "on")
        phase_stats = {
            "start": time.perf_counter(), "count": 0,
            "totals": [0.0, 0.0, 0.0, 0.0, 0.0],
        }

        def input_report_callback(sender, data):
            if getattr(self, 'suspended', False) or getattr(self, '_is_suspending', False):
                return

            phase_t0 = time.perf_counter_ns() if input_phase_diagnostics else 0

            self._count_merged_pair_input_notification()

            # Debug log for the first few packets to see what's being sent on wake
            if not hasattr(self, '_packet_count'): self._packet_count = 0
            if self._packet_count < 5:
                self._packet_count += 1
                logger.debug(f"[{time.strftime('%H:%M:%S')}] Controller {device_address} pid=0x{product_id:04x} pkt#{self._packet_count} raw[0:16]={to_hex(data[0:16])}")

            gc_trigger_calib = getattr(CONFIG, 'gc_trigger_calibration_data', {}).get(device_address, [36, 190, 240, 36, 190, 240])
            # Cached per pad; also notices an Emu Mode, driver or profile-table change.
            deadzones = (self._joystick_deadzone("l_joystick"),
                         self._joystick_deadzone("r_joystick"))
            inputData = ControllerInputData(
                data, self.stick_calibration, self.second_stick_calibration,
                product_id, gc_trigger_calib, deadzones)
            phase_t1 = time.perf_counter_ns() if input_phase_diagnostics else 0

            # Connection settle gate: right after (re)connection the controller can
            # emit transient/garbage frames (or the wake button is still held), which
            # would otherwise be forwarded as real input the instant we start
            # listening ??firing mapped actions like screenshot or spamming keys
            # (IME freeze). Ignore input until the first neutral (no-buttons) frame
            # arrives or a short timeout elapses, establishing a clean baseline.
            if not getattr(self, '_input_settled', True):
                phys_buttons = inputData.buttons & 0x03FFFFFF
                if phys_buttons == 0 or time.time() >= getattr(self, '_input_settle_deadline', 0):
                    self._input_settled = True
                else:
                    return

            # Phase 0 diagnostics are opt-in and observational.  With the default
            # disabled recorder this is a single boolean check; when enabled it
            # copies parsed sensors before Legacy processing mutates inputData.
            full_power_saving = power_saving.is_full()
            gyro_phase0_trace = (None if full_power_saving else
                                 GYRO_PHASE0_RECORDER.begin_sample(self, inputData))
            v2_fusion = None

            self.last_input_data = inputData

            # Reset inactivity timer if there is physical input change
            current_buttons = inputData.buttons & 0x03FFFFFF
            if not hasattr(self, '_prev_idle_buttons'):
                self._prev_idle_buttons = current_buttons
                self._prev_idle_lx = inputData.left_stick[0]
                self._prev_idle_ly = inputData.left_stick[1]
                self._prev_idle_rx = inputData.right_stick[0]
                self._prev_idle_ry = inputData.right_stick[1]
                self.last_input_time = time.time()
            elif current_buttons != self._prev_idle_buttons or \
                 abs(inputData.left_stick[0] - self._prev_idle_lx) > 0.05 or \
                 abs(inputData.left_stick[1] - self._prev_idle_ly) > 0.05 or \
                 abs(inputData.right_stick[0] - self._prev_idle_rx) > 0.05 or \
                 abs(inputData.right_stick[1] - self._prev_idle_ry) > 0.05:
                
                self.last_input_time = time.time()
                self._prev_idle_buttons = current_buttons
                self._prev_idle_lx = inputData.left_stick[0]
                self._prev_idle_ly = inputData.left_stick[1]
                self._prev_idle_rx = inputData.right_stick[0]
                self._prev_idle_ry = inputData.right_stick[1]

            self._update_battery_voltage(inputData.battery_voltage)
            self.last_accel = inputData.accelerometer
            # Preserve the newest real magnetic sample independently from report
            # cadence.  Wired Pro 2 deliberately disables live magnetic reporting
            # in its high-rate mode, so zero-filled frames must not erase the last
            # sample or its acquisition time.
            if any(inputData.magnometer):
                self.latest_magnetometer_sample = tuple(inputData.magnometer)
                self.latest_magnetometer_sample_time = time.perf_counter()

            is_left = self.is_joycon_left()
            is_right = self.is_joycon_right()
            is_pro = self.is_pro_controller()
            raw_left_pressed  = bool(inputData.buttons & 0x01)
            raw_up_pressed    = bool(inputData.buttons & 0x02)
            raw_down_pressed  = bool(inputData.buttons & 0x04)
            raw_right_pressed = bool(inputData.buttons & 0x08)

            # Filter out virtual/garbage bits. The top byte of a Joy-Con/Pro report is a
            # STATUS byte (e.g. 0xE0), so bits 24-31 must be discarded (0x03FFFFFF) ??as
            # in 0.10.1 ??or they leak in as phantom GC_L/R_CLICK (0x40000000/0x80000000)
            # which the mapping turns into permanent ZL/ZR. Only the NSO GameCube
            # controller legitimately uses bits 30/31 (its digital trigger clicks), so it
            # keeps the wider 0xC3FFFFFF mask.
            if product_id == NSO_GAMECUBE_CONTROLLER_PID:
                inputData.buttons &= 0xC3FFFFFF
            else:
                inputData.buttons &= 0x03FFFFFF
            self.raw_buttons = inputData.buttons

            if not getattr(self, 'is_calibrating', False) and not getattr(self, 'is_mag_calibrating', False) and not getattr(self, 'is_joystick_calibrating', False):
                self.simulate_mouse(inputData)
            else:
                # Calibration suppresses simulate_mouse entirely, so explicitly
                # tear down both activation stages and any held mouse buttons.
                self._deactivate_ir_mouse(reset_activation=True)
            phase_t2 = time.perf_counter_ns() if input_phase_diagnostics else 0

            # 9-Axis continuous sensor fusion and stabilized gyro synthesis
            if (not full_power_saving
                    and not getattr(self, 'is_calibrating', False)
                    and not getattr(self, 'is_mag_calibrating', False)
                    and not getattr(self, 'is_calibration_counting_down', False)
                    and not getattr(self, 'is_mag_calibration_waiting', False)
                    and not getattr(self, 'is_joystick_calibrating', False)):
                bx, by, bz = self.gyro_bias
                raw_gx, raw_gy, raw_gz = inputData.gyroscope
                gyro_x = raw_gx - bx
                gyro_y = raw_gy - by
                gyro_z = raw_gz - bz

                now = time.perf_counter()
                fusion_is_initial = getattr(self, 'last_fusion_time', 0) == 0
                if fusion_is_initial:
                    dt = 0.015
                else:
                    dt = now - self.last_fusion_time
                self.last_fusion_time = now
                if dt < 1e-5:
                    dt = 0.015
                self._last_dt = dt

                ax, ay, az = inputData.accelerometer
                self.true_accel = (ax, ay, az)
                mx, my, mz = inputData.magnometer
                # Raw, pre-bias values and the fusion dt, so the probe measures the
                # sensor and cannot disagree with the fusion path about timing.
                if _IMU_SCALE_PROBE_MODE:
                    self._imu_scale_probe(inputData.accelerometer, (raw_gx, raw_gy, raw_gz), dt)
                v2_mode = str(getattr(CONFIG, "experimental_9axis_v2_mode", "Legacy"))
                run_v2 = gyro_phase0_trace is not None or v2_mode in ("Shadow", "V2")
                if run_v2:
                    try:
                        canonical_frame = canonicalize_sensor_frame(
                            inputData.accelerometer,
                            (raw_gx, raw_gy, raw_gz),
                            inputData.magnometer,
                            None if fusion_is_initial else dt,
                            is_pro_controller=is_pro,
                        )
                        if gyro_phase0_trace is not None:
                            GYRO_PHASE0_RECORDER.capture_v2_canonical(
                                gyro_phase0_trace, canonical_frame.to_dict())
                        def make_v2_estimator():
                            return V2AhrsShadow(
                                imufusion.Ahrs(),
                                buffer_factory=lambda: np.empty(3, dtype=np.float64),
                                settings_factory=imufusion.Settings,
                                convention=imufusion.CONVENTION_NWU,
                                heading_function=lambda accel, mag: imufusion.compass(
                                    imufusion.CONVENTION_NWU, accel, mag),
                            )
                        if self._gyro_v2_9axis is None:
                            self._gyro_v2_9axis = make_v2_estimator()
                        if self._gyro_v2_6axis is None:
                            self._gyro_v2_6axis = make_v2_estimator()
                        gyro_scale = canonical_frame.gyro_lsb_per_dps
                        common_v2 = dict(
                            persistent_gyro_bias_dps=tuple(
                                value / gyro_scale for value in self.gyro_bias),
                            magnetometer_bias_lsb=self.mag_bias,
                            soft_iron_matrix=getattr(
                                self, "mag_soft_iron_matrix", None),
                            soft_iron_model=getattr(
                                self, "mag_soft_iron_model", None),
                            movement_hint_dps=getattr(self, "gyro_moving_envelope", None),
                            magnetometer_calibration_valid=getattr(
                                self, "mag_calibration_valid", False),
                            magnetometer_reference_magnitude_lsb=getattr(
                                self, "mag_reference_magnitude", None))
                        pass_9axis = bool(getattr(
                            CONFIG, "gyro_passthrough_9axis_enabled", False))
                        orientation_consumer_active = bool(
                            pass_9axis
                            or
                            getattr(CONFIG, "horizon_lock_v2_enabled", False)
                            or getattr(self, "gyro_mouse_enabled", False))
                        self._v2_fusion_6axis = self._gyro_v2_6axis.update(
                            canonical_frame, magnetometer_enabled=False, **common_v2)
                        six_axis_heading_deg = quaternion_heading_deg(
                            self._v2_fusion_6axis["orientation_wxyz"])
                        self._v2_fusion_9axis = self._gyro_v2_9axis.update(
                            canonical_frame, magnetometer_enabled=True,
                            orientation_consumer_active=orientation_consumer_active,
                            closure_reference_heading_deg=six_axis_heading_deg,
                            closure_reference_orientation_wxyz=(
                                self._v2_fusion_6axis["orientation_wxyz"]),
                            **common_v2)
                        v2_fusion = (self._v2_fusion_9axis if pass_9axis
                                     else self._v2_fusion_6axis)
                        if gyro_phase0_trace is not None:
                            fusion_record = dict(v2_fusion)
                            fusion_record["selected_axes"] = (
                                "9-axis" if pass_9axis else "6-axis")
                            fusion_record["consumers"] = {
                                "pass_through": (
                                    "9-axis" if pass_9axis else "6-axis"),
                                "in_app": (
                                    "9-axis" if getattr(CONFIG, "gyro_mode", "World")
                                    == "World" else "6-axis"),
                                "in_app_horizon_lock": True,
                                "in_app_orientation_source": (
                                    "v2-9-axis" if getattr(CONFIG, "gyro_mode", "World")
                                    == "World" else "v2-6-axis"),
                                "in_app_output_active": bool(
                                    getattr(self, "gyro_mouse_enabled", False)),
                            }
                            fusion_record["alternate_fusion"] = dict(
                                self._v2_fusion_6axis if pass_9axis
                                else self._v2_fusion_9axis)
                            GYRO_PHASE0_RECORDER.capture_v2_fusion(
                                gyro_phase0_trace, fusion_record)
                    except Exception:
                        # Diagnostics must never interrupt the Legacy hot path.
                        self._gyro_v2_9axis = None
                        self._gyro_v2_6axis = None
                        self._v2_fusion_9axis = None
                        self._v2_fusion_6axis = None
                        pass
                self._mahony_update(gyro_x, gyro_y, gyro_z, ax, ay, az, mx, my, mz, dt)
                if gyro_phase0_trace is not None:
                    gyro_settings = self._get_gyro_config_snapshot()
                    GYRO_PHASE0_RECORDER.capture_fusion(
                        gyro_phase0_trace,
                        self,
                        dt,
                        {
                            "gyro_mode": gyro_settings["gyro_mode"],
                            "gyro_control_mode": gyro_settings["gyro_control_mode"],
                            "stabilized_gyro": gyro_settings["stabilized_gyro"],
                            "gyro_passthrough_9axis_enabled": gyro_settings[
                                "gyro_passthrough_9axis_enabled"],
                            "horizon_lock": bool(getattr(CONFIG, "steam_roll_compensation", False)),
                            "virtual_gyro_soft_deadzone": gyro_settings["virtual_gyro_soft_deadzone"],
                            "gyro_passthrough_mode": str(getattr(CONFIG, "gyro_passthrough_mode", "Default")),
                        },
                    )
            phase_t3 = time.perf_counter_ns() if input_phase_diagnostics else 0

            btn_states = {
                "GL": bool(inputData.buttons & 0x02000000) if is_pro else False,
                "GR": bool(inputData.buttons & 0x01000000) if is_pro else False,
                "C":  bool(inputData.buttons & 0x00004000),
                "HOME": bool(inputData.buttons & 0x00001000),
                "CAPT": bool(inputData.buttons & 0x00002000),
                "SL_L": bool(inputData.buttons & 0x00200000) if is_left else False,
                "SR_L": bool(inputData.buttons & 0x00100000) if is_left else False,
                "SL_R": bool(inputData.buttons & 0x00000020) if is_right else False,
                "SR_R": bool(inputData.buttons & 0x00000010) if is_right else False,
                "GC_L_CLICK": bool(inputData.buttons & 0x40000000),
                "GC_R_CLICK": bool(inputData.buttons & 0x80000000),
                "PLUS": bool(inputData.buttons & SWITCH_BUTTONS["PLUS"]),
                "MINUS": bool(inputData.buttons & SWITCH_BUTTONS["MINUS"]),
                "A": raw_right_pressed,
                "B": raw_down_pressed,
                "X": raw_up_pressed,
                "Y": raw_left_pressed,
                "UP": bool(inputData.buttons & SWITCH_BUTTONS["UP"]),
                "DOWN": bool(inputData.buttons & SWITCH_BUTTONS["DOWN"]),
                "LEFT": bool(inputData.buttons & SWITCH_BUTTONS["LEFT"]),
                "RIGHT": bool(inputData.buttons & SWITCH_BUTTONS["RIGHT"]),
                "ZL": bool(inputData.buttons & SWITCH_BUTTONS["ZL"]),
                "L": bool(inputData.buttons & SWITCH_BUTTONS["L"]),
                "ZR": bool(inputData.buttons & SWITCH_BUTTONS["ZR"]),
                "R": bool(inputData.buttons & SWITCH_BUTTONS["R"]),
                "L_STK": bool(inputData.buttons & SWITCH_BUTTONS["L_STK"]),
                "R_STK": bool(inputData.buttons & SWITCH_BUTTONS["R_STK"]),
            }
            self._profile_combo_btn_states = dict(btn_states)
            try:
                utils.record_profile_combo_controller_buttons(btn_states)
            except Exception:
                pass

            # Manual Change Profile selection: while active (and while "draining" after
            # confirm/cancel until A/B is released), read navigation from this controller
            # and suppress all virtual output (neutral report). Draining prevents the
            # confirm/cancel A/B press from leaking into the virtual controller.
            if utils.profile_selection_active or getattr(self, "_ps_drain", False):
                self._handle_profile_selection_input(inputData, btn_states, utils.profile_selection_active)
                inputData.buttons = 0
                inputData.left_stick = (0.0, 0.0)
                inputData.right_stick = (0.0, 0.0)
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                try:
                    inputData.left_trigger = 0
                    inputData.right_trigger = 0
                except Exception:
                    pass
                GYRO_PHASE0_RECORDER.finish_sample(
                    gyro_phase0_trace, self, inputData, "profile-selection-suppressed")
                if self.input_report_callback is not None:
                    self.input_report_callback(inputData, self)
                return
            elif getattr(self, "_ps_was_active", False):
                self._ps_was_active = False

            inputData.buttons &= ~(0x03FFFFFF)
            if product_id == NSO_GAMECUBE_CONTROLLER_PID:
                inputData.buttons &= ~(0xC0000000)

            trigger_gyro = False
            trigger_djg = False
            trigger_screenshot = False
            trigger_key_c = False
            trigger_game_bar = False
            trigger_hdr_toggle = False
            trigger_sys_manager = False
            trigger_on_screen_keyboard = False
            trigger_media_action = None
            trigger_change_profile_btn = False
            cp_map = {
                "home_mapping": "HOME",
                "capt_mapping": "CAPT",
                "plus_mapping": "PLUS",
                "minus_mapping": "MINUS",
                "up_mapping": "UP",
                "down_mapping": "DOWN",
                "left_mapping": "LEFT",
                "right_mapping": "RIGHT",
                "l_stk": "L_STK",
                "r_stk": "R_STK",
                "sll_mapping": "SL_L",
                "srl_mapping": "SR_L",
                "slr_mapping": "SL_R",
                "srr_mapping": "SR_R"
            }
            for mkey, bkey in cp_map.items():
                if btn_states.get(bkey) and CONFIG.get_mapping_setting_scoped(mkey, "Default", self._in_app_gyro_mapping_scope()) == "Change Profile":
                    trigger_change_profile_btn = True
                    break
            
            if not trigger_change_profile_btn:
                for j_key, stick in [("l_joystick", inputData.left_stick), ("r_joystick", inputData.right_stick)]:
                    if CONFIG.get_mapping_setting_scoped(j_key, "Default", self._in_app_gyro_mapping_scope()) == "Custom":
                        dirs, _ = self._stick_sector_state(stick, self._joystick_deadzone(j_key))
                        for d in dirs:
                            if CONFIG.get_joystick_custom_scoped(j_key, self._in_app_gyro_mapping_scope()).get(d, "Default") == "Change Profile":
                                trigger_change_profile_btn = True
                                break
                    if trigger_change_profile_btn:
                        break

            mapping_pairs = [
                # (is_pressed, mapping_key, original_bit, default_action, btn_id)
                (btn_states["GL"], "gl", 0x02000000, None, "gl"),
                (btn_states["GR"], "gr", 0x01000000, None, "gr"),
                (btn_states["HOME"], "home", 0x00001000, "Home", "home"),
                (btn_states["CAPT"], "capt", 0x00002000, "Capture" if getattr(CONFIG, "simulation_mode", "PS5") in ("Switch1", "Switch2") else "PrtSc", "capt"),
                (btn_states["C"], "c", 0x00004000, "Chat" if getattr(CONFIG, "simulation_mode", "PS5") == "Switch2" else "Mute", "c"),
                (btn_states["SL_L"], "sll", 0x00200000, None, "sll"),
                (btn_states["SR_L"], "srl", 0x00100000, None, "srl"),
                (btn_states["SL_R"], "slr", 0x00000020, None, "slr"),
                (btn_states["SR_R"], "srr", 0x00000010, None, "srr"),
                (btn_states["GC_L_CLICK"], "gc_l_click", 0x40000000, "ZL", "gc_l_click"),
                (btn_states["GC_R_CLICK"], "gc_r_click", 0x80000000, "ZR", "gc_r_click"),
                (btn_states["PLUS"], "plus", SWITCH_BUTTONS["PLUS"], None, "plus"),
                (btn_states["MINUS"], "minus", SWITCH_BUTTONS["MINUS"], None, "minus"),
                (btn_states["A"], "a", SWITCH_BUTTONS["A"], None, "a"),
                (btn_states["B"], "b", SWITCH_BUTTONS["B"], None, "b"),
                (btn_states["X"], "x", SWITCH_BUTTONS["X"], None, "x"),
                (btn_states["Y"], "y", SWITCH_BUTTONS["Y"], None, "y"),
                (btn_states["UP"], "up", SWITCH_BUTTONS["UP"], None, "up"),
                (btn_states["DOWN"], "down", SWITCH_BUTTONS["DOWN"], None, "down"),
                (btn_states["LEFT"], "left", SWITCH_BUTTONS["LEFT"], None, "left"),
                (btn_states["RIGHT"], "right", SWITCH_BUTTONS["RIGHT"], None, "right"),
                (btn_states["ZL"], "zl", SWITCH_BUTTONS["ZL"], None, "zl"),
                (btn_states["L"], "l", SWITCH_BUTTONS["L"], None, "l"),
                (btn_states["ZR"], "zr", SWITCH_BUTTONS["ZR"], None, "zr"),
                (btn_states["R"], "r", SWITCH_BUTTONS["R"], None, "r"),
                (btn_states["L_STK"], "l_stk", SWITCH_BUTTONS["L_STK"], None, "l_stk"),
                (btn_states["R_STK"], "r_stk", SWITCH_BUTTONS["R_STK"], None, "r_stk"),
            ]
            if self.is_joycon():
                ir_side = "left" if self.is_joycon_left() else "right"
                _ir_snap = self._get_ir_sensor_snapshot(ir_side)
                ir_function = _ir_snap["base"].get("function", "Default")
                ir_scoped_function = _ir_snap["mode_mappings"].get("function", "Default")
                if ir_function not in ("Default", "None") or ir_scoped_function not in ("Default", "None"):
                    mapping_pairs.append((bool(getattr(self, "_ir_sensor_active", False)), "joycon_ir_sensor", 0, None, f"ir_{ir_side}"))

            def _profile_combo_token_pressed(token):
                if not token:
                    return False
                if token.startswith("BTN_"):
                    name = token[4:]
                    aliases = {
                        "Capture": "CAPT",
                        "PLUS": "PLUS",
                        "MINUS": "MINUS",
                    }
                    name = aliases.get(name, name)
                    return bool(profile_combo_btn_states.get(name, False))
                if token.startswith("VK_"):
                    name = token[3:]
                    try:
                        if len(name) == 1:
                            vk = ord(name)
                        else:
                            vk = getattr(win32con, f"VK_{name}", None)
                        return bool(vk and (win32api.GetAsyncKeyState(vk) & 0x8000))
                    except Exception:
                        return False
                if token.startswith("MB_"):
                    try:
                        btn_num = int(token[3:])
                    except ValueError:
                        return False
                    vk_map = {1: win32con.VK_LBUTTON, 2: win32con.VK_MBUTTON, 3: win32con.VK_RBUTTON,
                              4: win32con.VK_XBUTTON1, 5: win32con.VK_XBUTTON2}
                    vk = vk_map.get(btn_num)
                    try:
                        return bool(vk and (win32api.GetAsyncKeyState(vk) & 0x8000))
                    except Exception:
                        return False
                return False

            def _profile_combo_pressed(value):
                if not value:
                    return False
                if value.startswith("Custom[Tap]:"):
                    value = value[12:]
                elif value.startswith("Custom[Hold]:"):
                    value = value[13:]
                elif value.startswith("Custom:"):
                    value = value[7:]
                tokens = [token for token in value.split("+") if token]
                return bool(tokens) and all(_profile_combo_token_pressed(token) for token in tokens)

            profile_combo_trigger = getattr(CONFIG, "profile_switching_combo_trigger", "")
            profile_combo_target = None
            vc = getattr(self, "virtual_controller", None)
            profile_combo_btn_states = btn_states
            profile_combo_signature_owner = self
            if vc and len(getattr(vc, "controllers", [])) == 2:
                merged_profile_states = {}
                for c in getattr(vc, "controllers", []):
                    states = btn_states if c is self else getattr(c, "_profile_combo_btn_states", {})
                    for key, pressed in states.items():
                        merged_profile_states[key] = bool(merged_profile_states.get(key, False) or pressed)
                profile_combo_btn_states = merged_profile_states
                profile_combo_signature_owner = vc
            if _profile_combo_pressed(profile_combo_trigger):
                for profile_name, profile_data in getattr(CONFIG, "profiles", {}).items():
                    combo_value = profile_data.get("profile_switching_combo", "")
                    if profile_name != getattr(CONFIG, "active_profile", "") and _profile_combo_pressed(combo_value):
                        profile_combo_target = profile_name
                        break
            if profile_combo_target:
                signature = (profile_combo_trigger, profile_combo_target)
                suppressed_now = {
                    btn_id for is_pressed, _mapping_key, _original_bit, _default_action, btn_id in mapping_pairs
                    if is_pressed
                }
                existing_suppressed = getattr(profile_combo_signature_owner, "_profile_switch_suppressed_btn_ids", set())
                profile_combo_signature_owner._profile_switch_suppressed_btn_ids = set(existing_suppressed) | suppressed_now
                if getattr(profile_combo_signature_owner, "_prev_profile_combo_signature", None) != signature:
                    trigger_switch_profile(profile_combo_target)
                profile_combo_signature_owner._prev_profile_combo_signature = signature
            else:
                profile_combo_signature_owner._prev_profile_combo_signature = None

            suppressed_btn_ids = getattr(profile_combo_signature_owner, "_profile_switch_suppressed_btn_ids", set())
            if suppressed_btn_ids:
                pressed_by_id = {btn_id: bool(is_pressed) for is_pressed, _mapping_key, _original_bit, _default_action, btn_id in mapping_pairs}
                if profile_combo_signature_owner is vc:
                    btn_id_to_state = {
                        "gl": "GL", "gr": "GR", "home": "HOME", "capt": "CAPT", "c": "C",
                        "sll": "SL_L", "srl": "SR_L", "slr": "SL_R", "srr": "SR_R",
                        "gc_l_click": "GC_L_CLICK", "gc_r_click": "GC_R_CLICK",
                        "plus": "PLUS", "minus": "MINUS", "a": "A", "b": "B", "x": "X", "y": "Y",
                        "up": "UP", "down": "DOWN", "left": "LEFT", "right": "RIGHT",
                        "zl": "ZL", "l": "L", "zr": "ZR", "r": "R", "l_stk": "L_STK", "r_stk": "R_STK",
                    }
                    pressed_by_id = {
                        btn_id: bool(profile_combo_btn_states.get(state_name, False))
                        for btn_id, state_name in btn_id_to_state.items()
                    }
                suppressed_btn_ids = {btn_id for btn_id in suppressed_btn_ids if pressed_by_id.get(btn_id, False)}
                profile_combo_signature_owner._profile_switch_suppressed_btn_ids = suppressed_btn_ids
            profile_switch_input_suppressed = bool(suppressed_btn_ids)

            if not hasattr(self, 'active_custom_keys'):
                self.active_custom_keys = {}
            if not hasattr(self, 'active_custom_mouse_wheel'):
                self.active_custom_mouse_wheel = {}

            if not getattr(self, "_ps_drain", False) and not getattr(utils, "profile_selection_active", False):
                for j_key, stick in [("l_joystick", inputData.left_stick), ("r_joystick", inputData.right_stick)]:
                    # Emit per-direction pairs when EITHER layer maps this stick to Custom.
                    # The shifted (Mode Shift) layer needs them too: while Mode Shift is Off
                    # the layers are independent, so a direction set to In-app Gyro (or any
                    # Custom OS-key sequence) only in the shifted layer would otherwise have
                    # no pair to resolve, and never trigger.
                    if (CONFIG.get_mapping_setting_scoped(j_key, "Default", None) == "Custom"
                            or CONFIG.get_mapping_setting_scoped(j_key, "Default", "in_app_gyro_mode_mappings") == "Custom"):
                        directions, _ = self._stick_sector_state(stick, self._joystick_deadzone(j_key))
                        for d in ("up", "down", "left", "right"):
                            mapping_pairs.append((d in directions, f"{j_key}_{d}", 0, None, f"{j_key}_{d}"))

            def get_base_mapping_action(mapping_key):
                if mapping_key == "joycon_ir_sensor":
                    side = "left" if self.is_joycon_left() else "right"
                    return self._get_ir_sensor_snapshot(side)["base"].get("function", "None")
                if mapping_key == "gc_l_click" and getattr(CONFIG, "gc_trigger_mode", "100% at Bump") == "100% at Max":
                    return "ZL"
                if mapping_key == "gc_r_click" and getattr(CONFIG, "gc_trigger_mode", "100% at Bump") == "100% at Max":
                    return "ZR"
                if mapping_key.startswith("l_joystick_") or mapping_key.startswith("r_joystick_"):
                    j_key, d = mapping_key.rsplit("_", 1)
                    if CONFIG.get_mapping_setting(j_key, "Default") == "Custom":
                        return CONFIG.get_joystick_custom(j_key).get(d, "Default")
                if mapping_key == "l_stk" and CONFIG.get_mapping_setting("l_joystick_mapping", "Default") == "Custom":
                    return CONFIG.get_joystick_custom("l_joystick").get("click", "Default")
                if mapping_key == "r_stk" and CONFIG.get_mapping_setting("r_joystick_mapping", "Default") == "Custom":
                    return CONFIG.get_joystick_custom("r_joystick").get("click", "Default")
                return CONFIG.get_mapping_setting(mapping_key, "Default")

            def get_scoped_mapping_action(mapping_key):
                # Same resolution as get_base_mapping_action, but against the shifted
                # (Mode Shift) In-app Gyro layer. Used only to detect a shifted-layer-only
                # In-app Gyro activation button while Mode Shift is Off (the two layers are
                # independent then, so such a button is invisible to the base pre-pass).
                if mapping_key == "joycon_ir_sensor" and self.is_joycon():
                    return self._get_ir_sensor_snapshot(joycon_ir_side())["mode_mappings"].get("function", "None")
                if mapping_key == "gc_l_click" and getattr(CONFIG, "gc_trigger_mode", "100% at Bump") == "100% at Max":
                    return "ZL"
                if mapping_key == "gc_r_click" and getattr(CONFIG, "gc_trigger_mode", "100% at Bump") == "100% at Max":
                    return "ZR"
                if mapping_key.startswith("l_joystick_") or mapping_key.startswith("r_joystick_"):
                    j_key, d = mapping_key.rsplit("_", 1)
                    if in_app_gyro_scope_dict.get(f"{j_key}_mapping", "Default") == "Custom":
                        return CONFIG.get_joystick_custom_scoped(j_key, "in_app_gyro_mode_mappings").get(d, "Default")
                    return "Default"
                if mapping_key == "l_stk" and in_app_gyro_scope_dict.get("l_joystick_mapping", "Default") == "Custom":
                    return CONFIG.get_joystick_custom_scoped("l_joystick", "in_app_gyro_mode_mappings").get("click", "Default")
                if mapping_key == "r_stk" and in_app_gyro_scope_dict.get("r_joystick_mapping", "Default") == "Custom":
                    return CONFIG.get_joystick_custom_scoped("r_joystick", "in_app_gyro_mode_mappings").get("click", "Default")
                return in_app_gyro_scope_dict.get(f"{mapping_key}_mapping", "Default")

            def joycon_ir_side():
                return "left" if self.is_joycon_left() else "right"

            def get_in_app_gyro_aux(mapping_key, setting, default=None):
                if mapping_key == "joycon_ir_sensor" and self.is_joycon():
                    side = joycon_ir_side()
                    scope = self._in_app_gyro_mapping_scope()
                    val = CONFIG.get_joycon_ir_in_app_gyro_setting_scoped(side, setting, default, scope=scope)
                    # In-App Gyro can auto-apply the Mode Shift layer, so the active scope
                    # may not be where the user authored the setting (base / Controller
                    # Mapping). Fall back to base when the active scope only holds the
                    # default, so Simultaneous Input (and deadzone/dampening) still fire.
                    if scope is not None and val in (None, default):
                        val = CONFIG.get_joycon_ir_in_app_gyro_setting_scoped(side, setting, default, scope=None)
                    return val
                return CONFIG.get_mapping_setting_scoped(f"{mapping_key}_in_app_gyro_{setting}", default, None)

            # Single pre-pass over the base (Controller Mapping) actions to resolve both
            # the In-app Gyro activation trigger and the "Mode Shift" back button state.
            # The Mode Shift trigger lives in the base layer so it can switch INTO the
            # shifted layer; it supports Hold (while held) and Tap (toggle).
            # Tap and Hold share one armed pool so every Mode Shift button can
            # participate in the same enter/exit state machine.
            trigger_gyro = False
            mode_shift_hold_pressed = False
            if not hasattr(self, "_mode_shift_armed"):
                self._mode_shift_armed = set(getattr(self, "_mode_shift_tap_held", set()))
            mode_shift_pressed_ids = set()
            mode_shift_tap_edge = False

            in_app_gyro_hold_pressed = False
            if not hasattr(self, "_in_app_gyro_armed"):
                self._in_app_gyro_armed = set(getattr(self, "_in_app_gyro_tap_held", set()))
            in_app_gyro_pressed_ids = set()
            in_app_gyro_tap_edge = False

            in_app_gyro_newly_pressed_key = None
            in_app_gyro_newly_held_key = None
            # Per-trigger bookkeeping for the Deadzone/Dampening settings source (see
            # select_in_app_gyro_source): every Tap edge and every held Hold trigger.
            in_app_gyro_tap_edge_keys = []
            in_app_gyro_held_keys = set()
            scoped_in_app_gyro_tap_edge_keys = []
            scoped_in_app_gyro_held_keys = set()

            # Shifted-layer (Mode Shift) In-app Gyro activation, collected only while Mode
            # Shift is Off (On keeps the layers synced, so the base pre-pass already sees
            # it). Folded into the trigger below only while the shifted layer is active.
            mode_shift_enabled = CONFIG.mode_shift_enabled
            in_app_gyro_scope_dict = CONFIG.get_mapping_scope_dict("in_app_gyro_mode_mappings") if not mode_shift_enabled else None
            scoped_in_app_gyro_hold_pressed = False
            scoped_in_app_gyro_pressed_ids = set()
            scoped_in_app_gyro_tap_edge = False
            scoped_in_app_gyro_newly_pressed_key = None
            scoped_in_app_gyro_newly_held_key = None

            for is_pressed, mapping_key, _ms_bit, default_action, btn_id in mapping_pairs:
                if btn_id in suppressed_btn_ids:
                    is_pressed = False
                base_is_pressed = is_pressed
                scoped_is_pressed = is_pressed
                if mapping_key == "joycon_ir_sensor" and self.is_joycon():
                    if btn_id in suppressed_btn_ids:
                        base_is_pressed = False
                        scoped_is_pressed = False
                    else:
                        base_is_pressed = bool(getattr(self, "_ir_sensor_active_base", getattr(self, "_ir_sensor_active", False)))
                        scoped_is_pressed = bool(getattr(self, "_ir_sensor_active_scoped", getattr(self, "_ir_sensor_active", False)))
                base_action = get_base_mapping_action(mapping_key)
                base_resolved = default_action if base_action == "Default" else base_action
                if base_is_pressed and base_resolved in ("Gyro", "In-app Gyro"):
                    in_app_gyro_hold_pressed = True
                    in_app_gyro_held_keys.add(mapping_key)
                
                if isinstance(base_resolved, str) and base_resolved.startswith("Custom") and CONFIG._is_in_app_gyro_value(base_resolved):
                    if base_is_pressed:
                        in_app_gyro_pressed_ids.add(btn_id)
                    if base_resolved.startswith("Custom[Tap]:"):
                        if base_is_pressed and btn_id not in self._in_app_gyro_armed:
                            in_app_gyro_tap_edge = True
                            in_app_gyro_newly_pressed_key = mapping_key
                            in_app_gyro_tap_edge_keys.append(mapping_key)
                    else:  # Hold
                        if base_is_pressed:
                            in_app_gyro_hold_pressed = True
                            in_app_gyro_held_keys.add(mapping_key)
                            if btn_id not in self._in_app_gyro_armed:
                                in_app_gyro_newly_held_key = mapping_key
                if isinstance(base_resolved, str) and base_resolved.startswith("Custom") and base_resolved.endswith(":" + MODE_SHIFT_TOKEN):
                    if base_is_pressed:
                        mode_shift_pressed_ids.add(btn_id)
                    if base_resolved.startswith("Custom[Tap]:"):
                        if base_is_pressed and btn_id not in self._mode_shift_armed:
                            mode_shift_tap_edge = True
                    else:  # Hold
                        if base_is_pressed:
                            mode_shift_hold_pressed = True

                if not mode_shift_enabled:
                    scoped_action = get_scoped_mapping_action(mapping_key)
                    scoped_resolved = default_action if scoped_action == "Default" else scoped_action
                    if scoped_is_pressed and scoped_resolved in ("Gyro", "In-app Gyro"):
                        scoped_in_app_gyro_hold_pressed = True
                        scoped_in_app_gyro_held_keys.add(mapping_key)
                    if isinstance(scoped_resolved, str) and scoped_resolved.startswith("Custom") and CONFIG._is_in_app_gyro_value(scoped_resolved):
                        if scoped_is_pressed:
                            scoped_in_app_gyro_pressed_ids.add(btn_id)
                        if scoped_resolved.startswith("Custom[Tap]:"):
                            if scoped_is_pressed and btn_id not in self._in_app_gyro_armed:
                                scoped_in_app_gyro_tap_edge = True
                                scoped_in_app_gyro_newly_pressed_key = mapping_key
                                scoped_in_app_gyro_tap_edge_keys.append(mapping_key)
                        else:  # Hold
                            if scoped_is_pressed:
                                scoped_in_app_gyro_hold_pressed = True
                                scoped_in_app_gyro_held_keys.add(mapping_key)
                                if btn_id not in self._in_app_gyro_armed:
                                    scoped_in_app_gyro_newly_held_key = mapping_key
            is_merged = getattr(self, "is_merged", False)
            if mode_shift_tap_edge and not is_merged:
                self._mode_shift_toggle = not getattr(self, "_mode_shift_toggle", False)
            self._mode_shift_armed = mode_shift_pressed_ids
            # Compatibility for any older runtime state readers.
            self._mode_shift_tap_held = self._mode_shift_armed

            # Base (Controller Mapping) In-app Gyro trigger. Finalized (and _own_* fields
            # published) only after the Mode Shift layer is resolved below, so a
            # shifted-layer-only In-app Gyro button can be folded in first. The base
            # result is computed here because the Mode Shift reset block needs it (that
            # block only matters while Mode Shift is On, where base == shifted anyway).
            local_in_app_gyro_toggle = bool(getattr(self, "_in_app_gyro_toggle", False))
            if in_app_gyro_tap_edge and not is_merged:
                local_in_app_gyro_toggle = not local_in_app_gyro_toggle
                self._in_app_gyro_toggle = local_in_app_gyro_toggle
            in_app_gyro_armed = set(in_app_gyro_pressed_ids)
            new_trigger_key = in_app_gyro_newly_pressed_key or in_app_gyro_newly_held_key
            # Gyro panel "Always Active": a UI-driven virtual Tap trigger sharing the same
            # In-app Gyro trigger pool (Tap latch). A new UI request sets the latch to the
            # selected state; physical In-app Gyro buttons keep flipping it afterwards.
            # Merged Joy-Cons apply it to the shared latch in virtual_controller.
            always_active_request = CONFIG.gyro_always_active_request
            if (not is_merged
                    and always_active_request != getattr(self, "_gyro_always_active_seen", None)):
                self._gyro_always_active_seen = always_active_request
                always_active_on = bool(always_active_request[1])
                if always_active_on:
                    # Always Active On is the Trigger Deadzone/Dampening source even when
                    # the pool was already on, so its own popup settings apply. Commit it
                    # directly (the edge-based commit below only fires on an off->on
                    # transition that coincides with a fresh press).
                    commit_time = time.perf_counter()
                    self._last_in_app_gyro_trigger_key = GYRO_ALWAYS_ACTIVE_KEY
                    self._last_in_app_gyro_trigger_time = commit_time
                    self._last_in_app_gyro_trigger_side = None
                    self._pending_in_app_gyro_trigger_key = None
                    self._pending_in_app_gyro_trigger_side = None
                    new_trigger_key = None
                # Always Active takes the Tap pool over: earlier Tap latches are cleared
                # and Always Active becomes the only latched trigger while On.
                self._in_app_gyro_tap_latches = (
                    {(GYRO_ALWAYS_ACTIVE_KEY, None): time.perf_counter()} if always_active_on else {})
                local_in_app_gyro_toggle = always_active_on
                self._in_app_gyro_toggle = always_active_on
                logger.info("Gyro Always Active applied: pool=%s source=%s", "On" if always_active_on else "Off", GYRO_ALWAYS_ACTIVE_KEY if always_active_on else "unchanged")
            trigger_gyro = local_in_app_gyro_toggle != in_app_gyro_hold_pressed

            local_mode_shift_toggle = bool(getattr(self, "_mode_shift_toggle", False))
            # Share the Mode Shift back-button state across a merged Joy-Con pair so pressing
            # it on EITHER Joy-Con applies the Mode Shift layer to BOTH sides. Publish the
            # toggle and hold components separately because Hold must temporarily invert a
            # Tap-entered Mode Shift, not be ORed with it.
            self._own_mode_shift_toggle = local_mode_shift_toggle
            self._own_mode_shift_tap_edge = mode_shift_tap_edge
            self._own_mode_shift_hold_pressed = mode_shift_hold_pressed
            if is_merged:
                shared_mode_shift_toggle = bool(getattr(self, "_shared_mode_shift_toggle", False))
                shared_mode_shift_hold_pressed = bool(getattr(self, "_shared_mode_shift_hold_pressed", False))
                mode_shift_toggle = (not shared_mode_shift_toggle) if mode_shift_tap_edge else shared_mode_shift_toggle
            else:
                shared_mode_shift_hold_pressed = False
                mode_shift_toggle = local_mode_shift_toggle
            mode_shift_button_active = mode_shift_toggle != (mode_shift_hold_pressed or shared_mode_shift_hold_pressed)
            self._own_mode_shift_active = local_mode_shift_toggle != mode_shift_hold_pressed
            # In-app Gyro auto-applies the Mode Shift layer only when the per-(profile,
            # Gyro Control) Mode Shift toggle is On; the back button applies it regardless.
            in_app_gyro_active = getattr(self, "gyro_mouse_enabled", False) or trigger_gyro
            in_app_gyro_mode_shift = bool(in_app_gyro_active and mode_shift_enabled)

            prev_in_app_gyro_mode_shift = getattr(self, "_prev_in_app_gyro_mode_shift", False)
            if prev_in_app_gyro_mode_shift and not in_app_gyro_mode_shift:
                self._mode_shift_toggle = False
                mode_shift_toggle = False
                if is_merged:
                    self._shared_mode_shift_toggle = False
                    mode_shift_button_active = mode_shift_toggle != (mode_shift_hold_pressed or False)
                else:
                    mode_shift_button_active = mode_shift_toggle != mode_shift_hold_pressed
            self._prev_in_app_gyro_mode_shift = in_app_gyro_mode_shift
            
            mapping_scope_active = in_app_gyro_mode_shift != mode_shift_button_active
            self._mode_shift_active = mapping_scope_active

            # Fold in an In-app Gyro activation button that lives only in the shifted
            # (Mode Shift) layer. With Mode Shift Off the two layers are independent, so
            # such a button is invisible to the base pre-pass and would never activate
            # gyro; mirror it into the trigger while its layer is active. Hold: gyro stays
            # on only while the button is held inside the layer. Tap: toggles the same
            # In-app Gyro latch as a base-layer Tap button.
            if mapping_scope_active and not mode_shift_enabled:
                if scoped_in_app_gyro_tap_edge and not is_merged:
                    local_in_app_gyro_toggle = not local_in_app_gyro_toggle
                    self._in_app_gyro_toggle = local_in_app_gyro_toggle
                in_app_gyro_hold_pressed = in_app_gyro_hold_pressed or scoped_in_app_gyro_hold_pressed
                in_app_gyro_tap_edge = in_app_gyro_tap_edge or scoped_in_app_gyro_tap_edge
                in_app_gyro_armed |= scoped_in_app_gyro_pressed_ids
                in_app_gyro_held_keys |= scoped_in_app_gyro_held_keys
                in_app_gyro_tap_edge_keys.extend(scoped_in_app_gyro_tap_edge_keys)
                if not new_trigger_key:
                    new_trigger_key = scoped_in_app_gyro_newly_pressed_key or scoped_in_app_gyro_newly_held_key
                trigger_gyro = local_in_app_gyro_toggle != in_app_gyro_hold_pressed

            # Publish the (possibly folded) In-app Gyro trigger state. Merged Joy-Cons
            # aggregate these _own_* fields in virtual_controller.
            self._in_app_gyro_armed = in_app_gyro_armed
            self._in_app_gyro_tap_held = self._in_app_gyro_armed
            # The Trigger Dampening / Trigger Deadzone settings follow the button that last
            # ACTIVATED In-app Gyro (turned it off->on), not merely the last In-app Gyro
            # button pressed. So only commit the trigger key when gyro transitions off->on
            # with a fresh press this report. A Tap that closes gyro, or a second In-app Gyro
            # button pressed while gyro is already active, must not change the settings source.
            # Merged Joy-Cons defer the commit to virtual_controller (which owns the shared
            # activation edge); here we just expose the candidate for it to consume.
            # Keep the pending key alive for the whole duration In-app Gyro is active, not
            # just the single newly-pressed/held edge report. Merged Joy-Cons only consume
            # this at the shared off->on edge (virtual_controller), which -- because of
            # cross-thread timing and IR-activation flicker -- is frequently observed on a
            # report AFTER the one-frame edge, when a plain assignment would already have
            # reverted it to None (so Trigger Deadzone/Dampening lost the IR source). Reset
            # only once In-app Gyro is no longer active.
            if new_trigger_key:
                self._pending_in_app_gyro_trigger_key = new_trigger_key
                # Record which physical side produced this activation. For the IR sensor
                # the pending "joycon_ir_sensor" key is set on the side whose own IR sensor
                # fired, so self's side IS the triggering side. Deadzone/Dampening (applied
                # by the dominant gyro side, which may differ) uses this to read the
                # TRIGGERING side's per-side IR tuning instead of its own -- matching the
                # side-independence physical buttons already get from category-level keys.
                self._pending_in_app_gyro_trigger_side = "left" if self.is_joycon_left() else "right"
            elif not (in_app_gyro_hold_pressed or local_in_app_gyro_toggle):
                self._pending_in_app_gyro_trigger_key = None
                self._pending_in_app_gyro_trigger_side = None
            if not is_merged:
                prev_trigger_active = getattr(self, "_prev_in_app_gyro_trigger_state", False)
                if new_trigger_key and trigger_gyro and not prev_trigger_active:
                    self._last_in_app_gyro_trigger_key = new_trigger_key
                    self._last_in_app_gyro_trigger_time = time.perf_counter()
                    self._last_in_app_gyro_trigger_side = getattr(self, "_pending_in_app_gyro_trigger_side", None)
                self._prev_in_app_gyro_trigger_state = trigger_gyro
            self._own_in_app_gyro_tap_edge = in_app_gyro_tap_edge
            self._own_last_in_app_gyro_trigger_key = getattr(self, "_last_in_app_gyro_trigger_key", None)
            self._own_last_in_app_gyro_trigger_time = getattr(self, "_last_in_app_gyro_trigger_time", 0.0)
            self._own_last_in_app_gyro_trigger_side = getattr(self, "_last_in_app_gyro_trigger_side", None)
            self._own_in_app_gyro_hold_pressed = in_app_gyro_hold_pressed
            self._own_in_app_gyro_toggle = local_in_app_gyro_toggle

            # Deadzone/Dampening settings source = the trigger that most recently turned
            # on and is still keeping the pool on (Tap latches, held Hold buttons, Always
            # Active). E.g. Always Active On -> Tap A (off) -> Tap A (on) goes back to
            # Always Active, because A's own latch is off again.
            source_side = "left" if self.is_joycon_left() else "right"
            source_now = time.perf_counter()
            hold_since = self.__dict__.get("_in_app_gyro_hold_since")
            if hold_since is None:
                hold_since = {}
                self._in_app_gyro_hold_since = hold_since
            current_held = {(k, source_side) for k in in_app_gyro_held_keys}
            for held_key in list(hold_since):
                if held_key not in current_held:
                    del hold_since[held_key]
            for held_key in current_held:
                hold_since.setdefault(held_key, source_now)
            self._own_in_app_gyro_held_since = dict(hold_since)
            self._own_in_app_gyro_tap_edge_keys = tuple((k, source_side) for k in in_app_gyro_tap_edge_keys)
            if not is_merged:
                tap_latches = self.__dict__.get("_in_app_gyro_tap_latches")
                if tap_latches is None:
                    tap_latches = {}
                    self._in_app_gyro_tap_latches = tap_latches
                toggle_in_app_gyro_tap_latches(tap_latches, self._own_in_app_gyro_tap_edge_keys, source_now)
                if trigger_gyro:
                    source = select_in_app_gyro_source(tap_latches, hold_since)
                    if source is not None and source != (
                            getattr(self, "_last_in_app_gyro_trigger_key", None),
                            getattr(self, "_last_in_app_gyro_trigger_side", None)):
                        self._last_in_app_gyro_trigger_key = source[0]
                        self._last_in_app_gyro_trigger_side = source[1]
                        self._last_in_app_gyro_trigger_time = source_now
                        self._own_last_in_app_gyro_trigger_key = source[0]
                        self._own_last_in_app_gyro_trigger_side = source[1]
                        self._own_last_in_app_gyro_trigger_time = source_now

            # Resolve the active In-app Gyro mapping dict once per report and index it
            # directly below, instead of calling a resolving getter for every button.
            mapping_scope_dict = CONFIG.get_mapping_scope_dict("in_app_gyro_mode_mappings") if mapping_scope_active else None
            trigger_calibration = False
            gyro_lock_hold_pressed = False
            if not hasattr(self, "_gyro_lock_tap_held"):
                self._gyro_lock_tap_held = set()
            for is_pressed, mapping_key, original_bit, default_action, btn_id in mapping_pairs:
                if btn_id in suppressed_btn_ids:
                    is_pressed = False
                base_is_pressed = is_pressed
                scoped_is_pressed = is_pressed
                if mapping_key == "joycon_ir_sensor" and self.is_joycon():
                    if btn_id in suppressed_btn_ids:
                        base_is_pressed = False
                        scoped_is_pressed = False
                    else:
                        base_is_pressed = bool(getattr(self, "_ir_sensor_active_base", getattr(self, "_ir_sensor_active", False)))
                        scoped_is_pressed = bool(getattr(self, "_ir_sensor_active_scoped", getattr(self, "_ir_sensor_active", False)))
                base_action = get_base_mapping_action(mapping_key)
                base_resolved = default_action if base_action == "Default" else base_action
                if base_is_pressed and base_resolved in ("Gyro", "In-app Gyro"):
                    pass # Handled in pre-pass
                # it doesn't also emit whatever the shifted layer maps that button to.
                if isinstance(base_resolved, str) and base_resolved.startswith("Custom") and base_resolved.endswith(":" + MODE_SHIFT_TOKEN):
                    continue
                if mapping_scope_dict is not None:
                    if mapping_key == "joycon_ir_sensor" and self.is_joycon():
                        action = self._get_ir_sensor_snapshot(joycon_ir_side())["dynamic"].get("function", "None")
                        # Match the In-App Gyro activation gate, which uses base_is_pressed
                        # (the base-scope activate_threshold, i.e. the user's setting). The
                        # per-scope activate_threshold is not synced to the Mode Shift layer,
                        # so gating simul on scoped_is_pressed alone would use the scoped
                        # default threshold and require closer/moving IR -- making
                        # Simultaneous Input trigger inconsistently with In-App Gyro. OR-ing
                        # base fires whenever either scope's threshold is met.
                        is_pressed = base_is_pressed or scoped_is_pressed
                    elif mapping_key.startswith("l_joystick_") or mapping_key.startswith("r_joystick_"):
                        j_key, d = mapping_key.rsplit("_", 1)
                        if mapping_scope_dict.get(f"{j_key}_mapping", "Default") == "Custom":
                            action = CONFIG.get_joystick_custom_scoped(j_key, self._in_app_gyro_mapping_scope()).get(d, "Default")
                        else:
                            action = mapping_scope_dict.get(f"{mapping_key}_mapping", "Default")
                    elif mapping_key == "l_stk" and mapping_scope_dict.get("l_joystick_mapping", "Default") == "Custom":
                        action = CONFIG.get_joystick_custom_scoped("l_joystick", self._in_app_gyro_mapping_scope()).get("click", "Default")
                    elif mapping_key == "r_stk" and mapping_scope_dict.get("r_joystick_mapping", "Default") == "Custom":
                        action = CONFIG.get_joystick_custom_scoped("r_joystick", self._in_app_gyro_mapping_scope()).get("click", "Default")
                    else:
                        action = mapping_scope_dict.get(f"{mapping_key}_mapping", "Default")
                else:
                    action = base_action
                    is_pressed = base_is_pressed
                resolved = default_action if action == "Default" else action

                # Mouse Click back-button presets run through the existing Custom mouse
                # path (Hold = held while pressed), so a single stored token drives real
                # mouse down/up via _trigger_custom_os_key.
                if isinstance(resolved, str) and resolved in MOUSE_CLICK_BACK_BUTTON_TOKENS:
                    resolved = "Custom[Hold]:" + MOUSE_CLICK_BACK_BUTTON_TOKENS[resolved]

                # In-app Gyro Lock: pause gyro control while staying in In-app Gyro mode.
                # Stored as a Custom-form pseudo-mapping "Custom[Hold|Tap]:GYRO_LOCK".
                if isinstance(resolved, str) and resolved.endswith(":" + GYRO_LOCK_TOKEN) and resolved.startswith("Custom"):
                    if resolved.startswith("Custom[Tap]:"):
                        was_held = btn_id in self._gyro_lock_tap_held
                        if is_pressed and not was_held:
                            self._gyro_lock_toggle = not getattr(self, "_gyro_lock_toggle", False)
                            self._gyro_lock_tap_held.add(btn_id)
                        elif not is_pressed and was_held:
                            self._gyro_lock_tap_held.discard(btn_id)
                    else:  # Hold
                        if is_pressed:
                            gyro_lock_hold_pressed = True
                    continue

                # A "Mode Shift" mapping that ended up inside the shifted layer is a no-op
                # here (the trigger is resolved from the base layer in the pre-pass); skip
                # it so it isn't dispatched as a literal "MODE_SHIFT" key sequence.
                if isinstance(resolved, str) and resolved.startswith("Custom") and resolved.endswith(":" + MODE_SHIFT_TOKEN):
                    continue

                if isinstance(resolved, str) and resolved.startswith("Custom") and CONFIG._is_in_app_gyro_value(resolved):
                    simul_action = get_in_app_gyro_aux(mapping_key, "simul", "None")
                    resolved = default_action if simul_action == "Default" else simul_action
                    
                if isinstance(resolved, str) and resolved.startswith("Custom"):
                    is_joystick_dir = mapping_key.startswith("l_joystick_") or mapping_key.startswith("r_joystick_")
                    is_custom = not is_joystick_dir
                    
                    if CONFIG._is_in_app_gyro_value(resolved) or resolved.endswith(":" + GYRO_LOCK_TOKEN):
                        is_custom = False

                    if resolved.startswith("Custom[Tap]:"):
                        seq_str = resolved[12:]
                        mode = "Tap"
                        is_internal_action = seq_str in ("CALIBRATE",)
                        if is_internal_action: is_custom = True
                    elif resolved.startswith("Custom[Hold]:"):
                        seq_str = resolved[13:]
                        mode = "Hold"
                        is_internal_action = seq_str in ("CALIBRATE",)
                        if is_internal_action: is_custom = True
                    elif resolved.startswith("Custom:"):
                        seq_str = resolved[7:]
                        mode = "Hold"
                    else:
                        is_custom = False
                        
                    if is_custom:
                        if not hasattr(self, 'active_tap_keys'): self.active_tap_keys = {}
                        if not hasattr(self, 'physical_tap_held'): self.physical_tap_held = set()
                        
                        # was_pressed tracks if we have processed this physical button press yet
                        was_pressed = btn_id in self.active_custom_keys or btn_id in self.physical_tap_held
                        
                        if is_pressed and not was_pressed:
                            seq = seq_str.split("+") if seq_str else []
                            if mode == "Tap":
                                self.physical_tap_held.add(btn_id)
                                self.active_tap_keys[btn_id] = (seq, time.perf_counter())
                                for k in seq:
                                    self._trigger_custom_os_key(k, True, f"mapping:{btn_id}:{k}")
                            else:
                                self.active_custom_keys[btn_id] = (seq, time.perf_counter(), time.perf_counter())
                                for k in seq:
                                    self._trigger_custom_os_key(k, True, f"mapping:{btn_id}:{k}")
                        elif not is_pressed and was_pressed:
                            if btn_id in self.active_custom_keys:
                                seq, _, _ = self.active_custom_keys.pop(btn_id)
                                for k in reversed(seq):
                                    self._trigger_custom_os_key(k, False, f"mapping:{btn_id}:{k}")
                            # For Tap mode, we release after timeout, but we clear the physical held state here
                            if hasattr(self, 'physical_tap_held') and btn_id in self.physical_tap_held:
                                self.physical_tap_held.remove(btn_id)
                                
                elif btn_id in self.active_custom_keys or (hasattr(self, 'physical_tap_held') and btn_id in getattr(self, 'physical_tap_held', set())):
                    if btn_id in self.active_custom_keys:
                        seq, _, _ = self.active_custom_keys.pop(btn_id)
                        for k in reversed(seq):
                            self._trigger_custom_os_key(k, False, f"mapping:{btn_id}:{k}")
                    if hasattr(self, 'physical_tap_held') and btn_id in self.physical_tap_held:
                        self.physical_tap_held.remove(btn_id)
                
                if isinstance(resolved, str) and resolved in TRACKPAD_CLICK_MODE_BASE:
                    # Trackpad L/R Click in Click mode: a press edge starts a timed one-shot.
                    if mapping_key.startswith(("l_joystick_", "r_joystick_")) and btn_id not in suppressed_btn_ids:
                        is_pressed = self._joystick_direction_pressed(mapping_key, inputData)
                    sequencer = self.__dict__.get("_trackpad_click_sequencer")
                    if sequencer is None:
                        sequencer = self._trackpad_click_sequencer = TrackpadClickSequencer()
                    sequencer.update(btn_id, resolved, is_pressed, time.perf_counter())
                    continue

                if is_pressed and not (isinstance(resolved, str) and resolved.startswith("Custom")):
                    if resolved in ("Gyro", "In-app Gyro"): pass # Handled in pre-pass
                    elif resolved == "DJG": trigger_djg = True
                    elif resolved == "Home": inputData.buttons |= SWITCH_BUTTONS["HOME"]
                    elif resolved == "PrtSc": trigger_screenshot = True
                    elif resolved == "Chat":
                        inputData.buttons |= SWITCH_BUTTONS.get("C", 0x00004000)
                    elif resolved == "Mute": inputData.buttons |= 0x10000000
                    elif resolved == "Calibration": trigger_calibration = True
                    elif resolved == "Game Bar": trigger_game_bar = True
                    elif resolved == "HDR Toggle": trigger_hdr_toggle = True
                    elif resolved == "On-Screen Keyboard": trigger_on_screen_keyboard = True
                    elif resolved in ("Sys Manager", "Task Manager"): trigger_sys_manager = True
                    elif resolved in ("Play/Pause", "Stop", "Next Track", "Previous Track", "Volume Up", "Volume Down", "Media Mute"):
                        trigger_media_action = resolved
                    elif resolved == "Change Profile": trigger_change_profile_btn = True
                    elif resolved == "None":
                        pass
                    elif resolved is None:
                        inputData.buttons |= original_bit
                    elif resolved in SWITCH_BUTTONS:
                        inputData.buttons |= SWITCH_BUTTONS[resolved]
                        inputData.custom_buttons_mask |= SWITCH_BUTTONS[resolved]

            # Running Trackpad Click sequences finish on their own clock, whatever the
            # button or its mapping does meanwhile.
            trackpad_click_sequencer = self.__dict__.get("_trackpad_click_sequencer")
            if trackpad_click_sequencer is not None:
                trackpad_click_bits = trackpad_click_sequencer.buttons(time.perf_counter())
                inputData.buttons |= trackpad_click_bits
                inputData.custom_buttons_mask |= trackpad_click_bits

            # In-app Gyro Lock state for this report (Hold = while held, Tap = toggled).
            self.gyro_lock_active = gyro_lock_hold_pressed or getattr(self, "_gyro_lock_toggle", False)

            # Apply active controller buttons and continuous mouse wheel
            now = time.perf_counter()
            
            if hasattr(self, 'active_tap_keys'):
                expired_taps = []
                for btn_id, (seq, trigger_time) in self.active_tap_keys.items():
                    if now - trigger_time >= 0.05: # 50ms tap duration
                        for k in reversed(seq):
                            self._trigger_custom_os_key(k, False, f"mapping:{btn_id}:{k}")
                        expired_taps.append(btn_id)
                for btn_id in expired_taps:
                    del self.active_tap_keys[btn_id]
                    
            # Handle Hold auto-repeat (500ms initial delay, 30ms repeat interval)
            for btn_id, (seq, initial_time, last_repeat) in self.active_custom_keys.items():
                if now - initial_time >= 0.5:
                    if now - last_repeat >= 0.03:
                        for k in seq:
                            if (k.startswith("VK_")
                                    and keyboard_output.effective_mode() == keyboard_output.STANDARD):
                                self._trigger_custom_os_key(k, True, f"mapping:{btn_id}:{k}")
                        self.active_custom_keys[btn_id] = (seq, initial_time, now)
            
            # Combine both hold and tap keys for continuous hardware button injection (so console doesn't drop 1-frame taps)
            all_active_seqs = [seq for seq, _, _ in self.active_custom_keys.values()]
            if hasattr(self, 'active_tap_keys'):
                for btn_id, (seq, _) in self.active_tap_keys.items():
                    all_active_seqs.append(seq)

            for seq in all_active_seqs:
                for k in seq:
                    if k.startswith("BTN_"):
                        btn_name = k[4:]
                        if btn_name in SWITCH_BUTTONS:
                            inputData.buttons |= SWITCH_BUTTONS[btn_name]
                            inputData.custom_buttons_mask |= SWITCH_BUTTONS[btn_name]
                    elif k.startswith("MW_"):
                        # Mouse wheel only works in Hold mode due to its continuous nature, but we allow it here if they put it in Tap mode
                        # However, for Tap mode, it will keep scrolling while held, which is acceptable behavior.
                        pass

            for btn_id, (seq, _, _) in self.active_custom_keys.items():
                for k in seq:
                    if k.startswith("MW_"):
                        last_scroll = self.active_custom_mouse_wheel.get(btn_id, 0)
                        if now - last_scroll > 0.05: # 20 ticks per second
                            delta = 120 if k[3:] == "UP" else -120
                            self._emit_mouse_scroll(delta)
                            self.active_custom_mouse_wheel[btn_id] = now

            if profile_switch_input_suppressed:
                self.prev_calibration = False
            elif not trigger_calibration and getattr(self, 'prev_calibration', False):
                self._handle_calibration_button_pressed()
                self.prev_calibration = False
            else:
                self.prev_calibration = trigger_calibration

            if getattr(self, 'is_calibration_counting_down', False):
                inputData.left_stick = (0.0, 0.0)
                inputData.right_stick = (0.0, 0.0)
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                
                remaining = int(math.ceil(self.calibration_countdown_end - time.perf_counter()))
                if remaining <= 0:
                    remaining = 0
                
                vc = getattr(self, 'virtual_controller', None)
                is_merged = vc and len(vc.controllers) == 2
                is_gyro_active = not is_merged or getattr(self, 'gyro_active', False)
                
                if getattr(self, 'last_remaining_sec', None) != remaining and remaining > 0:
                    self.last_remaining_sec = remaining
                    if is_gyro_active:
                        show_notification("Switch 2 Controller", f"Gyro calibration starts in {remaining} seconds. Please keep the controller stationary.")

                if time.perf_counter() >= self.calibration_countdown_end:
                    
                    self.is_calibration_counting_down = False
                    self.start_calibration()
                    if is_gyro_active:
                        show_notification("Switch 2 Controller", "Gyro calibration in progress... Please keep the controller stationary.")
                
                GYRO_PHASE0_RECORDER.finish_sample(
                    gyro_phase0_trace, self, inputData, "gyro-calibration-countdown")
                if self.input_report_callback is not None:
                    self.input_report_callback(inputData, self)
                return

            if getattr(self, 'is_mag_calibration_waiting', False):
                inputData.left_stick = (0.0, 0.0)
                inputData.right_stick = (0.0, 0.0)
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                GYRO_PHASE0_RECORDER.finish_sample(
                    gyro_phase0_trace, self, inputData, "mag-calibration-waiting")
                if self.input_report_callback is not None:
                    self.input_report_callback(inputData, self)
                return

            if getattr(self, 'is_joystick_calibrating', False):
                inputData.buttons = 0
                inputData.left_stick = (0.0, 0.0)
                inputData.right_stick = (0.0, 0.0)
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                GYRO_PHASE0_RECORDER.finish_sample(
                    gyro_phase0_trace, self, inputData, "joystick-calibration")
                if self.input_report_callback is not None:
                    self.input_report_callback(inputData, self)
                return

            active_mapping_scope = "in_app_gyro_mode_mappings" if mapping_scope_dict is not None else None
            active_scope_dict = CONFIG.get_mapping_scope_dict(active_mapping_scope)
            if active_scope_dict.get("y_mapping", "Default") != "Default": raw_left_pressed = False
            if active_scope_dict.get("x_mapping", "Default") != "Default": raw_up_pressed = False
            if active_scope_dict.get("b_mapping", "Default") != "Default": raw_down_pressed = False
            if active_scope_dict.get("a_mapping", "Default") != "Default": raw_right_pressed = False
            inputData.buttons &= ~0x0F
            
            abxy_mode = getattr(CONFIG, "abxy_mode", "Xbox")
            is_switch_emu = getattr(CONFIG, "simulation_mode", "PS5") in ["Switch2", "Switch1"]
            if is_switch_emu:
                should_swap = (abxy_mode == "Xbox")
            else:
                should_swap = (abxy_mode == "Switch")
            
            if should_swap:
                if raw_down_pressed:  inputData.buttons |= 0x08
                if raw_right_pressed: inputData.buttons |= 0x04
                if raw_left_pressed:  inputData.buttons |= 0x02
                if raw_up_pressed:    inputData.buttons |= 0x01
            else:
                if raw_right_pressed: inputData.buttons |= 0x08
                if raw_down_pressed:  inputData.buttons |= 0x04
                if raw_up_pressed:    inputData.buttons |= 0x02
                if raw_left_pressed:  inputData.buttons |= 0x01

            # NSO GameCube Controller: raw_right=A, raw_down=B, raw_up=X, raw_left=Y.
            # Convert to the internal Switch button bits expected by each emu backend.
            if (getattr(self, 'controller_info', None) and
                    getattr(self.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID):
                inputData.buttons &= ~0x0F
                inputData.buttons |= _gcn_abxy_bits(
                    raw_right_pressed,
                    raw_down_pressed,
                    raw_up_pressed,
                    raw_left_pressed,
                    getattr(CONFIG, "simulation_mode", "PS5"),
                    abxy_mode,
                )

            inputData.buttons |= getattr(inputData, 'custom_buttons_mask', 0)

            if trigger_screenshot and not getattr(self, 'prev_screenshot', False):
                self._trigger_custom_os_key("VK_LWIN", True, "screenshot")
                self._trigger_custom_os_key("VK_SNAPSHOT", True, "screenshot")
            elif not trigger_screenshot and getattr(self, 'prev_screenshot', False):
                self._trigger_custom_os_key("VK_SNAPSHOT", False, "screenshot")
                self._trigger_custom_os_key("VK_LWIN", False, "screenshot")
            self.prev_screenshot = trigger_screenshot

            if trigger_key_c and not getattr(self, 'prev_key_c', False):
                self._trigger_custom_os_key("VK_C", True, "chat")
            elif not trigger_key_c and getattr(self, 'prev_key_c', False):
                self._trigger_custom_os_key("VK_C", False, "chat")
            self.prev_key_c = trigger_key_c

            if trigger_game_bar and not getattr(self, 'prev_game_bar', False):
                self._tap_os_tokens("game_bar", "VK_LWIN", "VK_G")
            self.prev_game_bar = trigger_game_bar

            if trigger_hdr_toggle and not getattr(self, 'prev_hdr_toggle', False):
                self._tap_os_tokens("hdr_toggle", "VK_LWIN", "VK_MENU", "VK_B")
            self.prev_hdr_toggle = trigger_hdr_toggle

            if trigger_sys_manager and not getattr(self, 'prev_sys_manager', False):
                self._tap_os_tokens("task_manager", "VK_CONTROL", "VK_SHIFT", "VK_ESCAPE")
            self.prev_sys_manager = trigger_sys_manager

            if trigger_on_screen_keyboard and not getattr(self, 'prev_on_screen_keyboard', False):
                self._tap_os_tokens("on_screen_keyboard", "VK_LWIN", "VK_CONTROL", "VK_O")
            self.prev_on_screen_keyboard = trigger_on_screen_keyboard

            if trigger_media_action and trigger_media_action != getattr(self, 'prev_media_action', None):
                self._tap_media_action(trigger_media_action)
            self.prev_media_action = trigger_media_action

            if trigger_change_profile_btn and not profile_combo_target and not getattr(self, 'prev_change_profile_btn', False):
                trigger_change_profile()
            self.prev_change_profile_btn = trigger_change_profile_btn

            self._in_app_gyro_mapping_active_this_frame = mapping_scope_active
            self._apply_shared_joystick_mapping(inputData)
            phase_t4 = time.perf_counter_ns() if input_phase_diagnostics else 0

            if inputData.buttons & (SWITCH_BUTTONS.get("SR_R", 0) | SWITCH_BUTTONS.get("SL_R", 0) | SWITCH_BUTTONS.get("SL_L", 0) | SWITCH_BUTTONS.get("SR_L", 0)):
                self.side_buttons_pressed = True

            if full_power_saving:
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                if self.input_report_callback is not None:
                    self.input_report_callback(inputData, self)
                return

            if getattr(self, 'gyro_fusion_callback', None):
                self.gyro_fusion_callback(inputData, self)

            if getattr(self, 'is_calibrating', False) or getattr(self, 'is_mag_calibrating', False) or getattr(self, 'is_joystick_calibrating', False):
                self.simulate_gyro_mouse(inputData, False, False, False)
            else:
                # Record own trigger state and use shared trigger (for combined mode cross-controller activation)
                self._own_gyro_trigger = trigger_gyro
                self._own_zr_pressed = bool(current_buttons & SWITCH_BUTTONS.get("ZR", 0))
                self._own_zl_pressed = bool(current_buttons & SWITCH_BUTTONS.get("ZL", 0))
                
                effective_gyro_trigger = trigger_gyro or getattr(self, '_shared_gyro_trigger', False)
                effective_zr = self._own_zr_pressed or getattr(self, '_shared_zr_pressed', False)
                effective_zl = self._own_zl_pressed or getattr(self, '_shared_zl_pressed', False)
                
                self.simulate_gyro_mouse(inputData, effective_gyro_trigger, effective_zr, effective_zl)

            # Snapshot the calibrated Legacy rate before optional Horizon Lock and
            # the final virtual-controller deadzone rewrite it.
            GYRO_PHASE0_RECORDER.capture_pre_horizon(gyro_phase0_trace, self, inputData)

            v2_applied = False
            v2_mode = str(getattr(CONFIG, "experimental_9axis_v2_mode", "Legacy"))
            pass_horizon_enabled = bool(getattr(
                CONFIG, "horizon_lock_v2_enabled", False))
            if v2_mode not in V2_OUTPUT_MODES:
                v2_mode = "Legacy"
            legacy_candidate = None
            if gyro_phase0_trace is not None:
                legacy_candidate = build_v2_gyro_output(
                    inputData.gyroscope,
                    self.orientation,
                    gyro_lsb_per_dps=1.0,
                    is_pro_controller=is_pro,
                    hold_mode=getattr(self, "hold_mode", "Vertical"),
                    horizon_lock=bool(
                        getattr(CONFIG, "steam_roll_compensation", False)),
                    orientation_valid=True,
                    heading_constrained=True,
                    soft_deadzone_lsb=float(
                        getattr(CONFIG, "virtual_gyro_soft_deadzone", 0.0)),
                )
            if v2_fusion is not None:
                quality = v2_fusion.get("magnetometer_quality", {})
                bias_state = v2_fusion.get("runtime_bias", {})
                try:
                    pass_closure = select_motion_magnetic_closure(
                        v2_fusion.get("motion_magnetic_closure"),
                        mode=PASSTHROUGH_MOTION_MAG_CLOSURE_MODE,
                        eligible=pass_9axis,
                        consumer=self._pass_motion_mag_consumer,
                        dt_seconds=getattr(self, "_last_dt", 0.015),
                    )
                    post_motion_heading_allowed = (
                        PASSTHROUGH_MOTION_MAG_CLOSURE_MODE != "V2")
                    heading_filter = self._pass_heading_output_filter.update(
                        quality.get("heading_correction_rate_dps", 0.0),
                        getattr(self, "_last_dt", 0.015),
                        eligible=(pass_9axis and not pass_horizon_enabled
                                  and post_motion_heading_allowed),
                        correction_authorized=(
                            v2_fusion.get("update_mode") == "9-axis"
                            and bool(quality.get("direction_valid", False))
                            and bool(quality.get("magnitude_valid", False))),
                    )
                    observer = dict(v2_fusion.get("moving_yaw_bias", {}))
                    moving_consumer = self._pass_moving_yaw_bias_consumer.update(
                        observer.get("filtered_candidate_dps", 0.0),
                        getattr(self, "_last_dt", 0.015),
                        assist_enabled=pass_9axis,
                        authorized=bool(
                            observer.get("confidence", False)
                            and quality.get("magnitude_valid", False)
                            and not quality.get("recovering", False)),
                        heading_output_rate_dps=heading_filter["output_rate_dps"],
                    )
                    moving_correction = apply_world_yaw_bias_correction(
                        bias_state.get("corrected_gyro_dps", (0.0, 0.0, 0.0)),
                        v2_fusion.get("orientation_wxyz", (1.0, 0.0, 0.0, 0.0)),
                        moving_consumer["applied_dps"],
                    )
                    closure_correction = apply_world_yaw_rate_correction(
                        moving_correction["gyroscope_dps"],
                        v2_fusion.get("orientation_wxyz", (1.0, 0.0, 0.0, 0.0)),
                        pass_closure["applied_rate_dps"],
                    )
                    pass_closure["correction_vector_body_dps"] = (
                        closure_correction["correction_vector_body_dps"])
                    heading_output = apply_passthrough_heading_correction(
                        closure_correction["gyroscope_dps"],
                        heading_filter["output_rate_dps"],
                        assist_enabled=pass_9axis,
                        horizon_lock=pass_horizon_enabled,
                    )
                    heading_output["filter"] = heading_filter
                    observer.update(moving_consumer)
                    observer.update({
                        "candidate_vector_body_dps": moving_correction[
                            "candidate_vector_body_dps"],
                        "applied_dps": moving_consumer["applied_dps"],
                    })
                    v2_candidate = build_v2_gyro_output(
                        heading_output["gyroscope_dps"],
                        v2_fusion.get("orientation_wxyz", (1.0, 0.0, 0.0, 0.0)),
                        gyro_lsb_per_dps=(
                            S2_GYRO_LSB_PER_DPS_PRO if is_pro
                            else S2_GYRO_LSB_PER_DPS_JOYCON),
                        is_pro_controller=is_pro,
                        hold_mode=getattr(self, "hold_mode", "Vertical"),
                        horizon_lock=pass_horizon_enabled,
                        orientation_valid=bool(quality.get("orientation_valid", False)),
                        heading_constrained=bool(quality.get("direction_valid", False)),
                        soft_deadzone_lsb=float(
                            getattr(CONFIG, "virtual_gyro_soft_deadzone", 0.0)),
                    )
                    v2_candidate["heading_output_assist"] = heading_output
                    v2_candidate["moving_yaw_bias"] = observer
                    v2_candidate["motion_magnetic_closure"] = pass_closure
                    # Keep the accelerometer in the same basis as the projected
                    # gyroscope; otherwise Steam Input reads a pre-rotated gyro
                    # against raw local gravity and the mouse axes come out
                    # rotated by the horizon projection angle.
                    accel_candidate = build_v2_accelerometer_output(
                        inputData.accelerometer,
                        v2_fusion.get("orientation_wxyz", (1.0, 0.0, 0.0, 0.0)),
                        is_pro_controller=is_pro,
                        hold_mode=getattr(self, "hold_mode", "Vertical"),
                        horizon_lock=pass_horizon_enabled,
                        orientation_valid=bool(quality.get("orientation_valid", False)),
                    )
                    if accel_candidate.get("available"):
                        v2_candidate["accelerometer"] = list(
                            accel_candidate["accelerometer"])
                except (TypeError, ValueError):
                    v2_candidate = {
                        "available": False,
                        "reason": "candidate-error",
                        "horizon_lock": bool(
                            pass_horizon_enabled),
                    }
            else:
                v2_candidate = {
                    "available": False,
                    "reason": "v2-not-running",
                    "horizon_lock": bool(
                        pass_horizon_enabled),
                }
            v2_candidate["selected_mode"] = v2_mode
            if v2_candidate.get("available"):
                v2_candidate["target_gyroscope"] = list(
                    v2_candidate.get("gyroscope", (0.0, 0.0, 0.0)))
                if "accelerometer" in v2_candidate:
                    v2_candidate["target_accelerometer"] = list(
                        v2_candidate["accelerometer"])
            if v2_mode == "V2" and v2_candidate.get("available"):
                pass_axes = ("9-axis" if pass_9axis else "6-axis")
                handover_key = (pass_axes, bool(v2_candidate.get("horizon_lock")))
                if handover_key != getattr(self, "_pass_v2_handover_key", None):
                    self._pass_v2_handover_key = handover_key
                    self._pass_v2_handover_progress = 0.0
                    self._pass_v2_handover_gyro = tuple(getattr(
                        self, "_pass_output_last_gyro", inputData.gyroscope))
                    self._pass_v2_handover_accel = tuple(getattr(
                        self, "_pass_output_last_accel", inputData.accelerometer))
                self._pass_v2_handover_progress = min(
                    1.0, getattr(self, "_pass_v2_handover_progress", 0.0)
                    + max(0.001, float(getattr(self, "_last_dt", 0.015))) / 0.35)
                blend = self._pass_v2_handover_progress
                target_gyro = tuple(v2_candidate["gyroscope"])
                source_gyro = self._pass_v2_handover_gyro
                inputData.gyroscope = tuple(
                    source_gyro[i] + (target_gyro[i] - source_gyro[i]) * blend
                    for i in range(3))
                if "accelerometer" in v2_candidate:
                    target_accel = tuple(v2_candidate["accelerometer"])
                    source_accel = self._pass_v2_handover_accel
                    inputData.accelerometer = tuple(
                        source_accel[i] + (target_accel[i] - source_accel[i]) * blend
                        for i in range(3))
                v2_candidate["fusion_axes"] = pass_axes
                v2_candidate["handover_progress"] = blend
                v2_candidate["handover_source_gyroscope"] = list(source_gyro)
                v2_candidate["applied_gyroscope"] = list(inputData.gyroscope)
                v2_candidate["applied_accelerometer"] = list(
                    inputData.accelerometer)
                v2_applied = True
            v2_candidate["applied_to_output"] = v2_applied
            GYRO_PHASE0_RECORDER.capture_v2_output(
                gyro_phase0_trace, v2_candidate, legacy_candidate)

            if trigger_djg != getattr(self, 'prev_djg', False):
                vc = getattr(self, 'virtual_controller', None)
                if vc is not None:
                    vc.handle_djg_trigger(self, pressed=trigger_djg)
            self.prev_djg = trigger_djg

            # If Steam roll compensation is enabled, apply built-in anti-roll projection to gyroscope and accelerometer
            if not getattr(self, 'is_calibrating', False) and not getattr(self, 'is_mag_calibrating', False) and not getattr(self, 'is_joystick_calibrating', False):
                if getattr(CONFIG, 'steam_roll_compensation', False) and not v2_applied:
                    # 1. Extract current gyroscope and accelerometer vectors
                    gx, gy, gz = inputData.gyroscope
                    ax, ay, az = inputData.accelerometer
                    
                    # 2. Calculate decoupled Pitch and Yaw using the built-in world-space projection algorithm
                    if getattr(self, 'hold_mode', 'Vertical') == 'Horizontal':
                        g_local = (0.0, gy, gz)
                    else:
                        g_local = (gx, 0.0, gz)
                    
                    g_world_abs = quaternion_rotate_vector(self.orientation, g_local)
                    
                    if self.is_pro_controller() or getattr(self, 'hold_mode', 'Vertical') == 'Vertical':
                        f_local = (0, 1, 0)
                    else:
                        f_local = (1, 0, 0)
                    
                    f_world = quaternion_rotate_vector(self.orientation, f_local)
                    
                    fh_x, fh_y = f_world[0], f_world[1]
                    fh_mag = math.sqrt(fh_x**2 + fh_y**2)
                    if fh_mag < 0.01:
                        r_h = (1, 0, 0)
                    else:
                        r_h = (fh_y / fh_mag, -fh_x / fh_mag, 0)
                    
                    decoupled_pitch = g_world_abs[0] * r_h[0] + g_world_abs[1] * r_h[1]
                    decoupled_yaw = g_world_abs[2]
                    
                    # 3. Calculate roll angle directly from local gravity vector to completely avoid Euler gimbal lock
                    q = self.orientation
                    q_inv = (q[0], -q[1], -q[2], -q[3])
                    gx_g, gy_g, gz_g = quaternion_rotate_vector(q_inv, (0.0, 0.0, -1.0))
                    
                    # 4. Apply accelerometer roll compensation using quaternion rotation in synchronization
                    if getattr(self, 'hold_mode', 'Vertical') == 'Horizontal':
                        # Horizontal mode: Roll is around X-axis (in Y-Z plane)
                        roll_rad = math.atan2(-gy_g, -gz_g)
                        # Construct roll quaternion (rotation around local X-axis)
                        q_roll = (math.cos(roll_rad / 2.0), math.sin(roll_rad / 2.0), 0.0, 0.0)
                        
                        ax_comp, ay_comp, az_comp = quaternion_rotate_vector(q_roll, (ax, ay, az))
                        
                        # Overwrite gyroscope with mapped decoupled values
                        gx_comp = 0.0
                        gy_comp = -decoupled_pitch
                        gz_comp = decoupled_yaw
                    else:
                        # Vertical / Pro Controller mode: Roll is around Y-axis (in X-Z plane)
                        roll_rad = math.atan2(gx_g, -gz_g)
                        # Construct roll quaternion (rotation around local Y-axis)
                        q_roll = (math.cos(roll_rad / 2.0), 0.0, math.sin(roll_rad / 2.0), 0.0)
                        
                        ax_comp, ay_comp, az_comp = quaternion_rotate_vector(q_roll, (ax, ay, az))
                        
                        # Overwrite gyroscope with mapped decoupled values
                        gx_comp = decoupled_pitch
                        gy_comp = 0.0
                        gz_comp = decoupled_yaw
                    
                    # 5. Overwrite inputData with compensated values
                    inputData.gyroscope = (gx_comp, gy_comp, gz_comp)
                    inputData.accelerometer = (ax_comp, ay_comp, az_comp)

            # Apply flat static deadzone (base_dz) to the final virtual controller gyroscope data
            if (not getattr(self, 'is_calibrating', False)
                    and not getattr(self, 'is_mag_calibrating', False)
                    and not getattr(self, 'is_joystick_calibrating', False)
                    and not v2_applied):
                base_dz = float(getattr(CONFIG, 'virtual_gyro_soft_deadzone', 0.0))
                if base_dz > 0.0:
                    gx_dz, gy_dz, gz_dz = inputData.gyroscope
                    
                    if getattr(self, 'hold_mode', 'Vertical') == 'Horizontal':
                        # Apply base deadzone to Yaw (index 2)
                        if gz_dz > base_dz: gz_dz -= base_dz
                        elif gz_dz < -base_dz: gz_dz += base_dz
                        else: gz_dz = 0.0
                        
                        # Apply base deadzone to Pitch (index 1)
                        if gy_dz > base_dz: gy_dz -= base_dz
                        elif gy_dz < -base_dz: gy_dz += base_dz
                        else: gy_dz = 0.0
                    else:
                        # Apply base deadzone to Yaw (index 2)
                        if gz_dz > base_dz: gz_dz -= base_dz
                        elif gz_dz < -base_dz: gz_dz += base_dz
                        else: gz_dz = 0.0
                        
                        # Apply base deadzone to Pitch (index 0)
                        if gx_dz > base_dz: gx_dz -= base_dz
                        elif gx_dz < -base_dz: gx_dz += base_dz
                        else: gx_dz = 0.0
                    
                    inputData.gyroscope = (gx_dz, gy_dz, gz_dz)

            self._pass_output_last_gyro = tuple(inputData.gyroscope)
            self._pass_output_last_accel = tuple(inputData.accelerometer)
            GYRO_PHASE0_RECORDER.finish_sample(gyro_phase0_trace, self, inputData)
            if self.input_report_callback is not None:
                self.input_report_callback(inputData, self)

            if power_saving.is_off():
                self._poke_rumble_scheduler()

            if input_phase_diagnostics:
                phase_t5 = time.perf_counter_ns()
                points = (phase_t0, phase_t1, phase_t2, phase_t3, phase_t4, phase_t5)
                totals = phase_stats["totals"]
                for index in range(5):
                    totals[index] += (points[index + 1] - points[index]) / 1_000_000.0
                phase_stats["count"] += 1
                now = time.perf_counter()
                elapsed = now - phase_stats["start"]
                if elapsed >= 1.0:
                    count = max(1, phase_stats["count"])
                    averages = [value / count for value in totals]
                    logger.info(
                        "Controller callback phases: parse=%.3fms mouse=%.3fms "
                        "fusion=%.3fms mapping=%.3fms motion_output=%.3fms "
                        "total=%.3fms samples=%d",
                        averages[0], averages[1], averages[2], averages[3],
                        averages[4], sum(averages), phase_stats["count"])
                    phase_stats["start"] = now
                    phase_stats["count"] = 0
                    phase_stats["totals"] = [0.0, 0.0, 0.0, 0.0, 0.0]

        if product_id == NSO_GAMECUBE_CONTROLLER_PID:
            # GCN input callback: filter out short packets (command acks, Format 0) and
            # only process the 63-byte Format 3 input reports.
            def gc_input_report_callback(sender: BleakGATTCharacteristic, data: bytearray):
                if len(data) < 30:
                    return
                input_report_callback(sender, data)

            # The GCN controller may deliver input on any notify char in the SW2 service.
            # ESP32-S3 exposes firmware-discovered SW2 characteristics through its mock
            # GATT service, so WinRT and ESP32 use the same all-notify subscription path.
            try:
                notify_chars = []
                for service in self.client.services:
                    if "ab7de9be" in str(service.uuid).lower():
                        for char in service.characteristics:
                            if "notify" in char.properties:
                                notify_chars.append(char)
                
                if not notify_chars:
                    logger.warning("No notify characteristics found for GameCube! Falling back.")
                    await self.client.start_notify(INPUT_REPORT_UUID, gc_input_report_callback)
                else:
                    for char in notify_chars:
                        try:
                            logger.info(f"Subscribing to GameCube notify characteristic: {char.uuid}")
                            await self.client.start_notify(char.uuid, gc_input_report_callback)
                        except Exception as e:
                            logger.warning(f"Failed to subscribe to {char.uuid}: {e}")
            except Exception as e:
                logger.warning(f"Error subscribing to GameCube characteristics: {e}")
                await self.client.start_notify(INPUT_REPORT_UUID, gc_input_report_callback)
        else:
            self._active_input_uuid = INPUT_REPORT_UUID
            self._std_input_seen = False

            def _std_input_callback(sender, data):
                self._std_input_seen = True
                input_report_callback(sender, data)

            await self.client.start_notify(INPUT_REPORT_UUID, _std_input_callback)

            # ESP32-S3 bridge: the firmware runs the M12 GATT writes ("m12" command,
            # firmware feature "m12"); older firmware keeps the previous behaviour.
            is_bridge = bool(getattr(self, "is_esp32s3_bridge", False))
            bridge_m12 = is_bridge and bool(getattr(self.client, "supports_m12", False))
            if (product_id in (JOYCON2_LEFT_PID, JOYCON2_RIGHT_PID)
                    and (not is_bridge or bridge_m12)
                    and not getattr(self, "is_wired_usb", False)):
                # Start every connect as "not an M12"; only the protocol switch below
                # can mark it. GATT UUID presence alone is NOT used: real Joy-Con 2s
                # expose some of the same characteristics (that mislabelled them).
                self.is_m12 = False
                self._log_m12_gatt_presence(device_address)
                for _ in range(12):
                    if self._std_input_seen or not self.client or not self.client.is_connected:
                        break
                    await asyncio.sleep(0.05)

                if not self._std_input_seen and self.client and self.client.is_connected:
                    is_left_pad = (product_id == JOYCON2_LEFT_PID)
                    native_uuid = M12_NATIVE_INPUT_UUID_L if is_left_pad else M12_NATIVE_INPUT_UUID_R
                    native_char = None
                    session_char = None
                    for svc in self.client.services:
                        for ch in svc.characteristics:
                            cu = str(ch.uuid).lower()
                            if cu == native_uuid:
                                native_char = ch
                            elif cu == M12_SESSION_CHAR_UUID:
                                session_char = ch

                    if native_char is not None:
                        logger.info("Standard input silent on %s; switching to M12 Pro console protocol (%s)", device_address, native_uuid)
                        self.is_m12 = True
                        logger.info("Controller %s classified as Mobapad M12 Pro", device_address)
                        try:
                            await asyncio.wait_for(self.client.stop_notify(INPUT_REPORT_UUID), timeout=1.0)
                        except Exception:
                            pass

                        if is_bridge:
                            # FD2 CCCD off + session char 01 00, done by the firmware.
                            res = await self.client.m12_prepare_session()
                            if not res.get("ok"):
                                # Same outcome as a failed WinRT setup: fail the
                                # connect so the controller is retried.
                                self.is_m12 = False
                                raise M12BridgeSetupError(
                                    f"M12 Pro session setup failed on bridge {device_address}: {res}")
                            if res.get("warn"):
                                logger.warning("M12 Pro session setup on bridge %s: %s", device_address, res)
                            await asyncio.sleep(0.05)
                        elif session_char is not None:
                            try:
                                use_resp = "write" in session_char.properties
                                await self.client.write_gatt_char(session_char.uuid, b"\x01\x00", response=use_resp)
                                await asyncio.sleep(0.05)
                            except Exception as e:
                                logger.warning("M12 Pro session enable failed on %s: %s", device_address, e)

                        for sub_cmd in (SUBCOMMAND_FEATURE_INIT, SUBCOMMAND_FEATURE_ENABLE):
                            try:
                                await self.write_command(COMMAND_FEATURE, sub_cmd, b"\x37\x00\x00\x00")
                            except Exception as e:
                                logger.debug("M12 Pro feature 0x37 sub %02x note: %s", sub_cmd, e)

                        if is_bridge:
                            # Descriptor 85 00 + native CCCD on; the firmware then
                            # forwards the native char as handle-tagged frames.
                            res = await self.client.m12_enable_native(is_left_pad)
                            if not res.get("ok"):
                                # Without the native stream the pad has no input at
                                # all; fail the connect (like WinRT start_notify) so
                                # it is retried instead of staying connected silent.
                                self.is_m12 = False
                                raise M12BridgeSetupError(
                                    f"M12 Pro native input setup failed on bridge {device_address}: {res}")
                            if res.get("warn"):
                                logger.warning("M12 Pro native input setup on bridge %s: %s", device_address, res)
                        for d in (() if is_bridge else getattr(native_char, "descriptors", ())):
                            if str(d.uuid).lower() == M12_NATIVE_ENABLE_DESC_UUID:
                                try:
                                    await self.client.write_gatt_descriptor(d.handle, b"\x85\x00")
                                except Exception as e:
                                    logger.warning("M12 Pro native descriptor write failed: %s", e)
                                break

                        self._m12_quat_state = None
                        self._m12_mouse_x = 0
                        self._m12_mouse_y = 0
                        self._m12_mouse_last_active = 0.0

                        def _m12_native_callback(sender, data):
                            translated = self._translate_m12pro_native_report(bytes(data), is_left_pad)
                            if translated is not None:
                                input_report_callback(sender, translated)

                        await self.client.start_notify(native_uuid, _m12_native_callback)
                        self._active_input_uuid = native_uuid

    def _log_m12_gatt_presence(self, device_address):
        """Diagnostics only: log which M12-related GATT UUIDs this peripheral exposes."""
        client = getattr(self, "client", None)
        if client is None:
            return
        wanted = {
            "session_service": M12_SESSION_SERVICE_UUID,
            "session_char": M12_SESSION_CHAR_UUID,
            "native_L": M12_NATIVE_INPUT_UUID_L,
            "native_R": M12_NATIVE_INPUT_UUID_R,
        }
        found = set()
        try:
            for svc in client.services:
                found.add(str(svc.uuid).lower())
                for ch in svc.characteristics:
                    found.add(str(ch.uuid).lower())
        except Exception:
            logger.debug("M12 GATT presence check failed", exc_info=True)
            return
        logger.info("M12 GATT presence on %s: %s", device_address,
                    ", ".join(f"{name}={'yes' if uuid in found else 'no'}" for name, uuid in wanted.items()))

    def _translate_m12pro_native_report(self, buf: bytes, is_left: bool) -> bytearray | None:
        if len(buf) < 8:
            return None
        g = bytearray(63)
        g[0] = buf[0]
        g[1] = buf[1]
        if is_left:
            g[10:13] = buf[5:8]
            g[13:16] = b"\x00\x08\x80"
        else:
            g[10:13] = b"\x00\x08\x80"
            g[13:16] = buf[5:8]

        nb = buf[2] | (buf[3] << 8)
        if is_left:
            b5 = 0
            b6 = 0
            if nb & (1 << 0):  b6 |= 0x01
            if nb & (1 << 3):  b6 |= 0x02
            if nb & (1 << 1):  b6 |= 0x04
            if nb & (1 << 2):  b6 |= 0x08
            if nb & (1 << 14): b6 |= 0x10
            if nb & (1 << 15): b6 |= 0x20
            if nb & (1 << 4):  b6 |= 0x40
            if nb & (1 << 5):  b6 |= 0x80
            if nb & (1 << 6):  b5 |= 0x01
            if nb & (1 << 7):  b5 |= 0x08
            if nb & (1 << 8):  b5 |= 0x20
            g[5] = b5
            g[6] = b6
        else:
            b4 = 0
            b5 = 0
            if nb & (1 << 2):  b4 |= 0x01
            if nb & (1 << 3):  b4 |= 0x02
            if nb & (1 << 0):  b4 |= 0x04
            if nb & (1 << 1):  b4 |= 0x08
            if nb & (1 << 14): b4 |= 0x10
            if nb & (1 << 15): b4 |= 0x20
            if nb & (1 << 4):  b4 |= 0x40
            if nb & (1 << 5):  b4 |= 0x80
            if nb & (1 << 6):  b5 |= 0x02
            if nb & (1 << 7):  b5 |= 0x04
            if nb & (1 << 8):  b5 |= 0x10
            if nb & (1 << 12): b5 |= 0x40
            g[4] = b4
            g[5] = b5

        if len(buf) >= 0x0D:
            mdx, mdy = struct.unpack_from("<hh", buf, 0x09)
            self._m12_mouse_x = (getattr(self, "_m12_mouse_x", 0) + mdx) & 0xFFFF
            self._m12_mouse_y = (getattr(self, "_m12_mouse_y", 0) + mdy) & 0xFFFF
            struct.pack_into("<HH", g, 16, self._m12_mouse_x, self._m12_mouse_y)
            now_m = time.perf_counter()
            if mdx != 0 or mdy != 0:
                self._m12_mouse_last_active = now_m
            if now_m - getattr(self, "_m12_mouse_last_active", 0.0) <= 1.5:
                struct.pack_into("<HH", g, 20, 100, 100)

        struct.pack_into("<H", g, 31, 3850)

        base = 0x0F if is_left else 0x10
        if len(buf) >= base + 0x1C and buf[base - 1] >= 0x1C:
            ax = struct.unpack_from("<h", buf, base + 0x12)[0]
            ay = struct.unpack_from("<h", buf, base + 0x16)[0]
            az = struct.unpack_from("<h", buf, base + 0x1A)[0]
            struct.pack_into("<hhh", g, 48, ax, ay, az)

            if buf[base + 3] == 0x0C:
                ts12 = ((buf[base + 1] & 0x0F) << 8) | buf[base]
                idx = buf[base + 4] & 0x03
                w0, w1, w2 = struct.unpack_from("<III", buf, base + 5)
                f0 = (w0 >> 1) & 0x01FFFFFF
                f1 = w1 & 0x01FFFFFF
                f2 = ((w2 << 1) | (w1 >> 31)) & 0x01FFFFFF
                scale = 16777216.0 * 1.4142135623730951
                v0 = (f0 - 0x01000000) / scale
                v1 = (f1 - 0x01000000) / scale
                v2 = (f2 - 0x01000000) / scale
                sum_sq = v0 * v0 + v1 * v1 + v2 * v2
                if sum_sq <= 1.05:
                    d = math.sqrt(max(0.0, 1.0 - sum_sq))
                    q = [
                        (d, v0, v1, v2),
                        (v2, d, v0, v1),
                        (v1, v2, d, v0),
                        (v0, v1, v2, d),
                    ][idx]
                    st = getattr(self, "_m12_quat_state", None)
                    if st is None:
                        self._m12_quat_state = (ts12, q, (0, 0, 0))
                    else:
                        prev_ts, prev_q, prev_lsb = st
                        dticks = (ts12 - prev_ts) & 0x0FFF
                        if dticks == 0:
                            struct.pack_into("<hhh", g, 54, *prev_lsb)
                        elif dticks > 400:
                            self._m12_quat_state = (ts12, q, (0, 0, 0))
                        else:
                            dt = dticks / 800.0
                            dot = prev_q[0]*q[0] + prev_q[1]*q[1] + prev_q[2]*q[2] + prev_q[3]*q[3]
                            if dot < 0.0:
                                q = (-q[0], -q[1], -q[2], -q[3])
                            pw, px, py, pz = prev_q[0], -prev_q[1], -prev_q[2], -prev_q[3]
                            dw = pw*q[0] - px*q[1] - py*q[2] - pz*q[3]
                            dx = pw*q[1] + px*q[0] + py*q[3] - pz*q[2]
                            dy = pw*q[2] - px*q[3] + py*q[0] + pz*q[1]
                            dz = pw*q[3] + px*q[2] - py*q[1] + pz*q[0]
                            vn = math.sqrt(dx*dx + dy*dy + dz*dz)
                            if vn > 1e-7:
                                ang = 2.0 * math.atan2(vn, max(-1.0, min(1.0, dw)))
                                k = (ang / (dt * vn)) * 57.29577951308232 * S2_GYRO_LSB_PER_DPS_JOYCON
                                gx_lsb = max(-32768, min(32767, int(round(dx * k))))
                                gy_lsb = max(-32768, min(32767, int(round(dy * k))))
                                gz_lsb = max(-32768, min(32767, int(round(dz * k))))
                            else:
                                gx_lsb = gy_lsb = gz_lsb = 0
                            self._m12_quat_state = (ts12, q, (gx_lsb, gy_lsb, gz_lsb))
                            struct.pack_into("<hhh", g, 54, gx_lsb, gy_lsb, gz_lsb)
        return g

    def set_input_report_callback(self, callback):
        self.input_report_callback = callback

    @staticmethod
    def _get_battery_display_state(voltage):
        """Map a validated battery voltage to the UI's three display bands."""
        if voltage > 3.25:
            return "high"
        if voltage > 3.125:
            return "medium"
        return "low"

    def _update_battery_voltage(self, voltage):
        """Store a valid reading and notify only when its visible state changes.

        Input notifications may arrive on a BLE callback thread.  The registered
        callback must therefore be a thread-safe queueing function and must not
        manipulate GUI widgets directly.
        """
        try:
            voltage = float(voltage)
        except (TypeError, ValueError):
            logger.debug("Ignoring non-numeric battery voltage from %s: %r", self.device.address, voltage)
            return False
        if not math.isfinite(voltage) or not 2.5 <= voltage <= 5.0:
            logger.debug("Ignoring invalid battery voltage from %s: %.3f V", self.device.address, voltage)
            return False

        previous_state = self.battery_display_state
        current_state = self._get_battery_display_state(voltage)
        self.battery_voltage = voltage
        self.battery_display_state = current_state
        if current_state == previous_state:
            return False

        callback = self.battery_state_callback
        if callback is not None:
            try:
                callback(self, current_state)
            except Exception:
                logger.debug("Battery UI refresh callback failed for %s", self.device.address, exc_info=True)
        return True

    def set_battery_state_callback(self, callback):
        """Install the non-blocking callback used for visible battery changes."""
        self.battery_state_callback = callback

    def _reset_orientation_from_accel(self, ax, ay, az, mx=None, my=None, mz=None):
        norm = math.sqrt(ax*ax + ay*ay + az*az)
        if norm > 0.001:
            vx, vy, vz = ax / norm, ay / norm, az / norm
            if 1.0 + vz > 0.0001:
                q_raw = [1.0 + vz, vy, -vx, 0.0]
                q_norm = math.sqrt(q_raw[0]**2 + q_raw[1]**2 + q_raw[2]**2)
                q = [q_raw[0]/q_norm, q_raw[1]/q_norm, q_raw[2]/q_norm, 0.0]
            else:
                # Upside down
                q = [0.0, 1.0, 0.0, 0.0]
        else:
            q = [1.0, 0.0, 0.0, 0.0]
        
        self.ahrs.quaternion = imufusion.Quaternion(np.array(q))
        self.gyro_bias_integral = (0.0, 0.0, 0.0)
        self.q_world_offset = None
        self.gyro_moving_envelope = 0.0
        self.last_fusion_time = time.perf_counter()

    def _get_gyro_config_snapshot(self):
        generation = int(getattr(CONFIG, "settings_generation", 0))
        snap = getattr(self, "_gyro_config_snapshot", None)
        if generation == getattr(self, "_gyro_config_generation", -1) and snap:
            return snap
        gyro_control_mode = getattr(CONFIG, "gyro_control_mode", "Mouse")
        gyro_sensitivity = float(getattr(CONFIG, "gyro_sensitivity", 0.3))
        rstick_sensitivity = float(getattr(CONFIG, "r_joystick_gyro_sensitivity", 5.0))
        snap = {
            "gyro_mode": getattr(CONFIG, "gyro_mode", "World"),
            "gyro_control_mode": gyro_control_mode,
            "gyro_sensitivity": gyro_sensitivity,
            "gyro_sensitivity_mouse": gyro_sensitivity * 2.0,
            "gyro_sensitivity_roll": gyro_sensitivity * 2.0,
            "rstick_conv_scaled": rstick_sensitivity * 8.0 * 0.002,
            # Recorder/backward-compatibility metadata only.  This legacy key
            # no longer selects either V2 consumer.
            "stabilized_gyro": bool(getattr(CONFIG, "stabilized_gyro", False)),
            "gyro_passthrough_9axis_enabled": bool(getattr(
                CONFIG, "gyro_passthrough_9axis_enabled", False)),
            "virtual_gyro_soft_deadzone": float(getattr(CONFIG, "virtual_gyro_soft_deadzone", 0.0)),
        }
        self._gyro_config_snapshot = snap
        self._gyro_config_generation = generation
        return snap

    def _get_ir_sensor_snapshot(self, side):
        # Resolve the Joy-con IR Sensor settings once per settings change instead of
        # re-normalizing them on every input report. The IR getters used to be called
        # 5+ times per report (base + active scope + Mode Shift scope, across
        # simulate_mouse and both mapping-resolution passes); with a Mode Shift Layer
        # active that doubled the work and caused severe input lag. Mirrors the
        # settings_generation caching pattern used by _get_gyro_config_snapshot.
        generation = int(getattr(CONFIG, "settings_generation", 0))
        dyn_scope = self._in_app_gyro_mapping_scope() if self.is_joycon() else None
        # These settings are stored per (profile, Emu Mode), and the GUI can switch the
        # mode without moving settings_generation.
        mode_key = (getattr(CONFIG, "active_profile", None),
                    getattr(CONFIG, "simulation_mode", None),
                    getattr(CONFIG, "driver_type", None))
        profiles = getattr(CONFIG, "profiles", None)
        snap = getattr(self, "_ir_sensor_snapshot", None)
        if (snap is not None
                and generation == getattr(self, "_ir_sensor_snapshot_generation", -1)
                and snap.get("mode_key") == mode_key
                and snap.get("profiles") is profiles
                and snap.get("side") == side
                and snap.get("dyn_scope") == dyn_scope):
            return snap
        snap = {
            "generation": generation,
            "mode_key": mode_key,
            "profiles": profiles,
            "side": side,
            "dyn_scope": dyn_scope,
            # Live references into CONFIG; the hot path only reads them.
            "base": CONFIG.get_joycon_ir_sensor_settings(side),
            "mode_mappings": CONFIG.get_joycon_ir_sensor_settings_scoped(side, scope="in_app_gyro_mode_mappings"),
            "dynamic": CONFIG.get_joycon_ir_sensor_settings_scoped(side, scope=dyn_scope),
        }
        self._ir_sensor_snapshot = snap
        self._ir_sensor_snapshot_generation = generation
        return snap

    def _imu_family(self):
        """Short label for the sensor-scale branch this controller falls under."""
        if self.is_pro_controller():
            return "pro"
        if self.is_joycon_left():
            return "joycon-L"
        if self.is_joycon_right():
            return "joycon-R"
        return "other"

    def _imu_scale_probe(self, accel, gyro, dt):
        """Measure the controller's true accelerometer/gyroscope LSB scale.

        Fed the raw report values *before* bias subtraction or fusion, so it
        characterises the sensor rather than the filter.  Reports to the console
        logger; enabled only via the S2_IMU_SCALE_PROBE environment variable.
        """
        if not _IMU_SCALE_PROBE_MODE:
            return
        try:
            st = self._imu_probe_state
        except AttributeError:
            st = self._imu_probe_state = {
                "start": time.perf_counter(), "last_log": 0.0,
                "samples": [], "integral": [0.0, 0.0, 0.0],
                "bias": None, "bias_acc": [0.0, 0.0, 0.0], "bias_n": 0,
                "announced": False,
            }
            logger.info("IMU-PROBE mode=%s family=%s -- diagnostic build, not for release",
                        _IMU_SCALE_PROBE_MODE, self._imu_family())

        now = time.perf_counter()
        elapsed = now - st["start"]
        due = (now - st["last_log"]) >= _IMU_PROBE_LOG_INTERVAL

        if _IMU_SCALE_PROBE_MODE == "rest":
            st["samples"].append((now, float(accel[0]), float(accel[1]), float(accel[2])))
            cutoff = now - _IMU_PROBE_REST_WINDOW
            while st["samples"] and st["samples"][0][0] < cutoff:
                st["samples"].pop(0)
            if not due or len(st["samples"]) < 10:
                return
            st["last_log"] = now

            n = len(st["samples"])
            mx = sum(s[1] for s in st["samples"]) / n
            my = sum(s[2] for s in st["samples"]) / n
            mz = sum(s[3] for s in st["samples"]) / n
            mags = [math.sqrt(s[1] * s[1] + s[2] * s[2] + s[3] * s[3]) for s in st["samples"]]
            mean_mag = sum(mags) / n
            var = sum((m - mean_mag) ** 2 for m in mags) / n
            sd = math.sqrt(var)

            # A large spread means the controller was moving; the sample is then
            # meaningless for scale determination and must not be trusted.
            still = sd < (mean_mag * 0.005)
            ratios = " ".join("%d->%.4f" % (c, mean_mag / c) for c, _ in _IMU_ACCEL_CANDIDATES)
            best, best_label = min(_IMU_ACCEL_CANDIDATES,
                                   key=lambda c: abs(mean_mag / c[0] - 1.0))
            off_by = abs(mean_mag / best - 1.0)
            verdict = ("nearest=%d (%s)" % (best, best_label) if off_by < 0.05
                       else "NO CANDIDATE MATCHES (closest %d, off by %.1f%%) "
                            "-- re-check the parsing offsets before trusting this" % (best, off_by * 100))
            logger.info(
                "IMU-PROBE[rest] %s n=%d mean=(%.1f, %.1f, %.1f) |a|=%.1f sd=%.2f %s | %s | ratio %s",
                self._imu_family(), n, mx, my, mz, mean_mag, sd,
                "STILL" if still else "*** MOVING - DISCARD ***", verdict, ratios)
            return

        if _IMU_SCALE_PROBE_MODE != "gyro":
            return

        if st["bias"] is None:
            # Resting bias must be removed first: over a slow rotation an
            # unsubtracted bias integrates into a large angle error.
            st["bias_acc"][0] += float(gyro[0])
            st["bias_acc"][1] += float(gyro[1])
            st["bias_acc"][2] += float(gyro[2])
            st["bias_n"] += 1
            if elapsed < _IMU_PROBE_BIAS_SECONDS:
                if due:
                    st["last_log"] = now
                    logger.info("IMU-PROBE[gyro] %s HOLD STILL - measuring bias (%.1fs left)",
                                self._imu_family(), _IMU_PROBE_BIAS_SECONDS - elapsed)
                return
            if st["bias_n"] < 10:
                return
            st["bias"] = tuple(v / st["bias_n"] for v in st["bias_acc"])
            logger.info("IMU-PROBE[gyro] %s bias locked = (%.2f, %.2f, %.2f) LSB -- "
                        "now rotate the controller through exactly %.0f degrees about ONE axis, then stop",
                        self._imu_family(), st["bias"][0], st["bias"][1], st["bias"][2],
                        _IMU_PROBE_REFERENCE_ROTATION)
            st["last_log"] = now
            return

        bias = st["bias"]
        for i in range(3):
            st["integral"][i] += (float(gyro[i]) - bias[i]) * dt
        if not due:
            return
        st["last_log"] = now

        ix, iy, iz = st["integral"]
        # sum(raw * dt) accumulated over a known rotation gives LSB/dps directly.
        lsb_per_dps = [v / _IMU_PROBE_REFERENCE_ROTATION for v in (ix, iy, iz)]
        claimed = 14.285714 if self.is_pro_controller() else 16.384
        ratios = " ".join("%.4f" % (v / claimed) for v in lsb_per_dps)
        logger.info(
            "IMU-PROBE[gyro] %s t=%.1fs sum(LSB*s)=(%.1f, %.1f, %.1f) | "
            "LSB/dps@%.0fdeg=(%.3f, %.3f, %.3f) | claimed=%.6f ratio=(%s)",
            self._imu_family(), elapsed, ix, iy, iz, _IMU_PROBE_REFERENCE_ROTATION,
            lsb_per_dps[0], lsb_per_dps[1], lsb_per_dps[2], claimed, ratios)

    def _mahony_update(self, gx, gy, gz, ax, ay, az, mx, my, mz, dt):
        cfg = self._get_gyro_config_snapshot()
        current_mode = cfg["gyro_mode"]
        
        # 1. Convert raw gyroscope and accelerometer values into standard physical units
        # Deduct static bias and dynamic bias integral (dynamic bias is in rad/s, convert to dps)
        # - Pro Controller uses ST standard +-2000 dps (70 mdps/LSB -> 1000/70 = 14.285714 LSB/dps)
        # - Joy-Cons use Nintendo standard +-2000 dps (0.06103 dps/LSB -> 1/0.06103 = 16.384 LSB/dps)
        GYRO_SCALE = 14.285714 if self.is_pro_controller() else 16.384
        gx_dps = (gx / GYRO_SCALE) - math.degrees(self.gyro_bias_integral[0])
        gy_dps = (gy / GYRO_SCALE) - math.degrees(self.gyro_bias_integral[1])
        gz_dps = (gz / GYRO_SCALE) - math.degrees(self.gyro_bias_integral[2])

        # Accelerometer to g unit.
        # DO NOT "correct" 16384.0 to the measured 4096 LSB/g.  The sensor really is
        # +-8g at 4096 (see S2_ACCEL_LSB_PER_G), but this whole In-App Gyro path is
        # tuned around 16384 and changing it wrecked the controls -- see the note on
        # G_REF below.  The constant is load-bearing, not a bug to fix.
        ax_g = ax / 16384.0
        ay_g = ay / 16384.0
        az_g = az / 16384.0
        
        # 2. Perform sensor fusion using C-extension imufusion
        gyro_arr = self._gyro_buf
        gyro_arr[0] = gx_dps
        gyro_arr[1] = gy_dps
        gyro_arr[2] = gz_dps
        accel_arr = self._accel_buf
        accel_arr[0] = ax_g
        accel_arr[1] = ay_g
        accel_arr[2] = az_g
        
        # Single smooth rational formula to dynamically scale blend_factor based on movement intensity.
        # This addresses centripetal acceleration (proportional to omega^2), which introduces a DC bias during waving.
        # - When still (envelope=0), blend_factor = 0.0 (100% raw accelerometer, effective Gain=0.1).
        # - For slow movements (envelope=5 dps), blend_factor = 0.95 (5% correction active, safe coordinate drift prevention).
        # - For high velocities (envelope>=50 dps), blend_factor approaches 0.995+ (completely locking out massive centripetal noise).
        envelope = getattr(self, 'gyro_moving_envelope', 0.0)
        blend_factor = (envelope / 0.26) / (1.0 + (envelope / 0.26))
        accel_blended = self._accel_blend_buf
        np.multiply(accel_arr, 1.0 - blend_factor, out=accel_blended)
        gravity_scaled = self._gravity_buf
        np.multiply(self.ahrs.gravity, blend_factor, out=gravity_scaled)
        np.add(accel_blended, gravity_scaled, out=accel_blended)
        
        if current_mode == "World" and (mx != 0 or my != 0 or mz != 0):
            mx_cal = mx - self.mag_bias[0]
            my_cal = my - self.mag_bias[1]
            mz_cal = mz - self.mag_bias[2]
            mag_arr = self._mag_buf
            mag_arr[0] = mx_cal
            mag_arr[1] = my_cal
            mag_arr[2] = mz_cal
            self.ahrs.update(gyro_arr, accel_blended, mag_arr, float(dt))
        else:
            self.ahrs.update_no_magnetometer(gyro_arr, accel_blended, float(dt))
            
        # 3. Dynamic On-the-fly Gyro Bias Calibration (Background PI loop)
        # To completely eliminate pullback/drift when stopping or still, we immediately cut off
        # the correction (integration) when movement stops (envelope < 0.25 or gyro_mag < 45)
        # OR when the controller is accelerating/decelerating (accel_err_total >= 150 LSB).
        # Any dynamic compensation is performed strictly during steady, non-accelerating movement states.
        raw_mag = math.sqrt(ax*ax + ay*ay + az*az)
        # DO NOT "correct" this to the measured 4096 LSB/g.  It looks like a 4x bug --
        # raw_mag is really ~4096 at rest, so accel_err_total sits near 12288 and the
        # guard below can never be true, leaving this branch and the desk auto-calibration
        # at :5203 permanently dead.  That dead state is what the In-App Gyro path was
        # tuned against.  Setting G_REF to 4096 activates both loops for the first time,
        # on thresholds that have never been exercised, and it made the controls extremely
        # erratic on device.  Tried, reverted; leave it.
        G_REF = 16384.0
        accel_err_total = abs(raw_mag - G_REF)
        gyro_mag = math.sqrt(gx**2 + gy**2 + gz**2)
        
        if accel_err_total < 150 and gyro_mag >= 45 and getattr(self, 'gyro_moving_envelope', 0.0) >= 0.25:
            g_est = self.ahrs.gravity
            v_pred = (g_est[0], g_est[1], g_est[2])
            v_meas = vector_normalize((ax, ay, az))
            error_accel = vector_cross(v_meas, v_pred)
            
            # Scale bias accumulation using dynamic tapering to prevent vibration leakage
            q_wxyz = self.ahrs.quaternion.wxyz
            q = (q_wxyz[0], q_wxyz[1], q_wxyz[2], q_wxyz[3])
            raw_world = quaternion_rotate_vector(q, (ax, ay, az))
            h_shake = math.sqrt(raw_world[0]**2 + raw_world[1]**2)
            v_shake_err = abs(raw_world[2] - G_REF)
            
            kp_scale = 1.0 / (1.0 + (h_shake / 1000.0)**4 + (v_shake_err / 8000.0)**2 + (gyro_mag / 4000.0)**4)
            ki_base = 30.0
            
            self.gyro_bias_integral = (
                self.gyro_bias_integral[0] + error_accel[0] * ki_base * dt * kp_scale,
                self.gyro_bias_integral[1] + error_accel[1] * ki_base * dt * kp_scale,
                self.gyro_bias_integral[2] + error_accel[2] * ki_base * dt * kp_scale
            )
        
    def simulate_mouse(self, inputData: ControllerInputData):
        mouse_config = CONFIG.mouse_config
        side = "left" if self.is_joycon_left() else "right"
        if self.is_joycon():
            _ir_snap = self._get_ir_sensor_snapshot(side)
            ir_settings = _ir_snap["dynamic"]
            ir_base_settings = _ir_snap["base"]
            ir_scoped_settings = _ir_snap["mode_mappings"]
        else:
            ir_settings = ir_base_settings = ir_scoped_settings = None
        ir_mouse = ir_settings.get("ir_mouse", {}) if ir_settings else {}
        ir_mouse_enabled = bool(ir_settings and ir_settings.get("function") == "Default")
        joycon_ir_available = bool(self.is_joycon() and ir_settings)
        threshold_map = {1: (1000, 4000), 2: (1500, 5000), 3: (3000, 10000)}
        def ir_active_for(settings):
            if not settings:
                return False
            limit_distance, limit_roughness = threshold_map.get(settings.get("activate_threshold", 1), (1000, 4000))
            return bool(inputData.mouse_distance != 0 and inputData.mouse_distance < limit_distance and inputData.mouse_roughness < limit_roughness)
        if joycon_ir_available:
            self._ir_sensor_active_base = ir_active_for(ir_base_settings)
            self._ir_sensor_active_scoped = ir_active_for(ir_scoped_settings)
            self._ir_sensor_active = ir_active_for(ir_settings)
        else:
            self._ir_sensor_active_base = False
            self._ir_sensor_active_scoped = False
            self._ir_sensor_active = False
        if ir_mouse_enabled and self.is_joycon():
            # During the initial free window, displacement controls IR Mouse
            # report-by-report. Afterward, temporal and spatial motion evidence
            # must pass verification; Grip jitter remains unlatched.
            self._ir_mouse_activation_state, activation_origin, verification_event = advance_ir_mouse_activation(
                self._ir_sensor_active,
                inputData.mouse_coords,
                time.perf_counter(),
                getattr(self, "_ir_mouse_activation_state", IrMouseActivationState()),
            )
            if verification_event is not None:
                self._log_ir_verification(side, verification_event)
            ir_active = self._ir_mouse_activation_state.mode_active

            if activation_origin is not None:
                # Seed the normal delta path with the armed coordinate so the
                # movement that confirms stage two is emitted immediately.
                self.previous_mouse_state = MouseState(
                    activation_origin[0], activation_origin[1],
                    False, False, False, True,
                )

            if ir_active:
                self.jc_mouse_active = True 
                self._wake_interpolation_output()
                
                # Each IR mouse click can be bound to multiple physical inputs.  The
                # config loader normalizes old scalar values to ordered lists, but keep
                # this local coercion so a live/reloaded config cannot break input.
                def input_mask(value):
                    if isinstance(value, str):
                        value = [] if value in ("", "None", "Default") else [value]
                    if not isinstance(value, (list, tuple, set)):
                        return 0
                    result = 0
                    for token in value:
                        result |= SWITCH_BUTTONS.get(token, 0)
                    return result

                left_mask = input_mask(ir_mouse.get("left_click", []))
                middle_mask = input_mask(ir_mouse.get("middle_click", []))
                right_mask = input_mask(ir_mouse.get("right_click", []))
                
                # Extract current button states
                lb = bool(inputData.buttons & left_mask) if left_mask else False
                mb = bool(inputData.buttons & middle_mask) if middle_mask else False
                rb = bool(inputData.buttons & right_mask) if right_mask else False
                
                # Consume/Clear these buttons so they don't trigger virtual controller outputs
                clear_mask = 0
                clear_mask = left_mask | middle_mask | right_mask
                inputData.buttons &= ~clear_mask

                x, y = inputData.mouse_coords
                if getattr(self, 'previous_mouse_state', None) is not None and self.previous_mouse_state.ir_active:
                    dx = signed_looping_difference_16bit(self.previous_mouse_state.x, x)
                    dy = signed_looping_difference_16bit(self.previous_mouse_state.y, y)

                    if dx != 0 or dy != 0:
                        self.jc_target_vx = dx * float(ir_mouse.get("sensitivity", 4.0)) * 0.009
                        self.jc_target_vy = dy * float(ir_mouse.get("sensitivity", 4.0)) * 0.009
                    else:
                        self.jc_target_vx = 0.0
                        self.jc_target_vy = 0.0
                else:
                    self.jc_target_vx = 0.0
                    self.jc_target_vy = 0.0

                # Get previous button states
                prev_lb = self.previous_mouse_state.lb if getattr(self, 'previous_mouse_state', None) is not None else False
                prev_mb = self.previous_mouse_state.mb if getattr(self, 'previous_mouse_state', None) is not None else False
                prev_rb = self.previous_mouse_state.rb if getattr(self, 'previous_mouse_state', None) is not None else False

                # Inject mouse clicks immediately
                raw_mouse = self._raw_mouse
                if raw_mouse is not None:
                    self._report_raw_mouse_buttons(raw_mouse, lb, mb, rb)
                else:
                    mx, my = win32api.GetCursorPos()
                    press_or_release_mouse_button(lb, prev_lb, win32con.MOUSEEVENTF_LEFTDOWN, mx, my)
                    press_or_release_mouse_button(mb, prev_mb, win32con.MOUSEEVENTF_MIDDLEDOWN, mx, my)
                    press_or_release_mouse_button(rb, prev_rb, win32con.MOUSEEVENTF_RIGHTDOWN, mx, my)

                # Scroll wheel handling
                if self.is_joycon_right():
                    scroll_value = inputData.right_stick[1]
                else:
                    scroll_value = inputData.left_stick[1]

                if abs(scroll_value) > 0.2:
                    # WinUHidMouseReportScroll counts in 1/120ths of a detent, the same
                    # scale as WHEEL_DELTA, so the magnitude carries over unchanged.
                    scroll_amount = int(scroll_value * 60 * mouse_config.scroll_sensitivity)
                    self._emit_mouse_scroll(scroll_amount)

                self.previous_mouse_state = MouseState(x, y, lb, mb, rb, ir_active)
            else:
                # Keep the latest stage-one coordinate while stopping output;
                # the next displaced report can immediately re-enter stage two.
                self._deactivate_ir_mouse(reset_activation=False)
        else:
            self._deactivate_ir_mouse(reset_activation=True)

        if self.is_joycon():
            self._log_ir_sensor_diagnostics(inputData, side, ir_mouse_enabled)

    def _log_ir_sensor_diagnostics(self, inputData, side, ir_mouse_enabled):
        """Log moving IR samples only while the activation threshold is met."""
        if not _IR_SENSOR_DIAGNOSTICS:
            return

        now = time.perf_counter()
        coords = (int(inputData.mouse_coords[0]), int(inputData.mouse_coords[1]))
        previous = getattr(self, "_ir_diag_previous_coords", None)
        if previous is None:
            dx = dy = 0
        else:
            dx = signed_looping_difference_16bit(previous[0], coords[0])
            dy = signed_looping_difference_16bit(previous[1], coords[1])
        self._ir_diag_previous_coords = coords

        state = getattr(self, "_ir_mouse_activation_state", IrMouseActivationState())
        threshold_active = bool(getattr(self, "_ir_sensor_active", False))
        moving = dx != 0 or dy != 0
        if not threshold_active or not moving:
            return

        if state.latched:
            phase = "latched"
            started = state.threshold_since if state.threshold_since is not None else now
            elapsed_ms = int(max(0.0, now - started) * 1000)
        else:
            started = state.threshold_since if state.threshold_since is not None else now
            elapsed_ms = int(max(0.0, now - started) * 1000)
            phase = "free" if elapsed_ms < int(IR_MOUSE_FREE_SECONDS * 1000) else "verifying"

        signature = (threshold_active, bool(state.mode_active), bool(state.latched), phase)
        last_time = getattr(self, "_ir_diag_last_log_time", 0.0)
        last_signature = getattr(self, "_ir_diag_last_signature", None)
        if signature != last_signature or now - last_time >= 0.100:
            logger.info(
                "[IR-DIAG] side=%s function=%s phase=%s elapsed_ms=%d "
                "threshold=%d mouse=%d latched=%d distance=%d roughness=%d "
                "x=%d y=%d dx=%d dy=%d moving=%d",
                side,
                "IR Mouse" if ir_mouse_enabled else "Other",
                phase,
                elapsed_ms,
                int(threshold_active),
                int(bool(state.mode_active)),
                int(bool(state.latched)),
                int(inputData.mouse_distance),
                int(inputData.mouse_roughness),
                coords[0],
                coords[1],
                dx,
                dy,
                int(moving),
            )
            self._ir_diag_last_log_time = now
            self._ir_diag_last_signature = signature

    def _log_ir_verification(self, side, event):
        """Log one motion-only summary for each completed verification window."""
        if not _IR_SENSOR_DIAGNOSTICS:
            return
        logger.info(
            "[IR-VERIFY] side=%s result=%s reason=%s samples=%d moving=%d "
            "bins=%d/%d path=%d span_x=%d span_y=%d max_delta=%d streak=%d",
            side, event.result, event.reason, event.samples, event.moving_samples,
            event.active_bins, IR_MOUSE_VERIFY_BINS, event.path, event.span_x, event.span_y,
            event.max_delta, event.streak,
        )

    def _deactivate_ir_mouse(self, reset_activation=False):
        """Stop IR Mouse output and release every latched mouse button."""
        if reset_activation:
            self._ir_mouse_activation_state = IrMouseActivationState()
        self.jc_mouse_active = False
        self.jc_target_vx = 0.0
        self.jc_target_vy = 0.0
        previous = getattr(self, 'previous_mouse_state', None)
        if previous is not None:
            raw_mouse = self._raw_mouse
            if raw_mouse is not None:
                self._report_raw_mouse_buttons(raw_mouse, False, False, False)
            else:
                mx, my = win32api.GetCursorPos()
                press_or_release_mouse_button(False, previous.lb, win32con.MOUSEEVENTF_LEFTDOWN, mx, my)
                press_or_release_mouse_button(False, previous.mb, win32con.MOUSEEVENTF_MIDDLEDOWN, mx, my)
                press_or_release_mouse_button(False, previous.rb, win32con.MOUSEEVENTF_RIGHTDOWN, mx, my)
        self.previous_mouse_state = None

    def _report_raw_mouse_buttons(self, raw_mouse, lb, mb, rb):
        """Edge-detect the three IR Mouse buttons onto this controller's VMouse.

        previous_mouse_state cannot be used for this: it is cleared on every exit
        from IR Mouse mode and is not updated when Raw Input is toggled mid-press,
        so the virtual device tracks its own latched state.
        """
        prev_lb, prev_mb, prev_rb = self._raw_mouse_buttons
        if lb != prev_lb:
            self._mouse_button_event(raw_mouse.BTN_LEFT, lb, "ir:left")
        if mb != prev_mb:
            self._mouse_button_event(raw_mouse.BTN_MIDDLE, mb, "ir:middle")
        if rb != prev_rb:
            self._mouse_button_event(raw_mouse.BTN_RIGHT, rb, "ir:right")
        self._raw_mouse_buttons = (lb, mb, rb)

    # How long a matched In-App Gyro modifier button keeps counting as "pressed" after it
    # is physically released (Trigger Dampening / Trigger Deadzone release-latch).
    IN_APP_GYRO_INPUT_LATCH_SECONDS = 0.200

    # How long Gyro control is fully frozen after a Trigger Deadzone button's press or
    # release edge (kills cursor drift from the hand jolt of pressing/releasing the button).
    IN_APP_GYRO_DZ_FREEZE_SECONDS = 0.100

    def _in_app_gyro_raw_tokens_pressed(self, tokens, zr_pressed, zl_pressed):
        # Return the frozenset of tokens whose PHYSICAL button is pressed RIGHT NOW (no
        # release-latch). Matches against _profile_combo_btn_states (the raw pre-remap
        # snapshot) rather than post-remap virtual bits, so a remapped button never causes a
        # wrong match. ZL/ZR fold in their dedicated merged-aware pressed state. Used both for
        # the latched Dampening/Deadzone matching and for edge-detecting the Deadzone freeze.
        states = dict(getattr(self, "_profile_combo_btn_states", {}) or {})
        if getattr(self, "is_merged", False):
            shared_states = getattr(self, "_shared_dampening_btn_states", None)
            if shared_states:
                states = dict(shared_states)
            else:
                vc = getattr(self, "virtual_controller", None)
                for c in (getattr(vc, "controllers", []) if vc else []):
                    if c is not self:
                        for k, v in (getattr(c, "_profile_combo_btn_states", {}) or {}).items():
                            states[k] = bool(states.get(k, False) or v)
        token_alias = {"Capture": "CAPT", "Home": "HOME", "Chat": "C"}

        pressed = set()
        for token in tokens:
            raw = bool(states.get(token_alias.get(token, token), False))
            if token == "ZR":
                raw = raw or zr_pressed
            elif token == "ZL":
                raw = raw or zl_pressed
            if raw:
                pressed.add(token)
        return frozenset(pressed)

    def _in_app_gyro_inputs_pressed(self, tokens, zr_pressed, zl_pressed, latch_seconds=None):
        # True if any token is pressed now OR within the release-latch window after release,
        # so brief gaps in the button state don't drop the effect. Shared by Trigger
        # Dampening and Trigger Deadzone.
        raw_pressed = self._in_app_gyro_raw_tokens_pressed(tokens, zr_pressed, zl_pressed)
        now = time.perf_counter()
        latch = self.__dict__.get("_in_app_gyro_input_latch")
        if latch is None:
            latch = {}
            self._in_app_gyro_input_latch = latch
        if latch_seconds is None:
            latch_seconds = self.IN_APP_GYRO_INPUT_LATCH_SECONDS

        for token in tokens:
            if token in raw_pressed:
                latch[token] = now
                return True
        return any((now - latch.get(token, 0.0)) <= latch_seconds for token in tokens)

    def simulate_gyro_mouse(self, inputData: ControllerInputData, trigger_pressed: bool = False, zr_pressed: bool = False, zl_pressed: bool = False):
        cfg = self._get_gyro_config_snapshot()

        if getattr(self, 'is_calibrating', False):
            if time.perf_counter() < self.calibration_end_time:
                self.calibration_samples_gyro.append(inputData.gyroscope)
                # Ensure ALL output variables are zeroed during calibration to stop leakage
                inputData.left_stick = (0.0, 0.0)
                inputData.right_stick = (0.0, 0.0)
                inputData.gyroscope = (0.0, 0.0, 0.0)
                inputData.accelerometer = (0.0, 0.0, 0.0)
                return
            else:
                self.is_calibrating = False

                if len(self.calibration_samples_gyro) > 0:
                    gx = sum(s[0] for s in self.calibration_samples_gyro) / len(self.calibration_samples_gyro)
                    gy = sum(s[1] for s in self.calibration_samples_gyro) / len(self.calibration_samples_gyro)
                    gz = sum(s[2] for s in self.calibration_samples_gyro) / len(self.calibration_samples_gyro)
                    self.gyro_bias = (gx, gy, gz)
                    
                    logger.info(f"Calibration complete for {self.device.address}. Gyro bias: ({gx:.1f}, {gy:.1f}, {gz:.1f})")
                    
                    # Store device-specific calibration data
                    set_calibration_entry(CONFIG.calibration_data, self, list(self.gyro_bias))
                    
                    if self.is_joycon_left():
                        CONFIG.gyro_bias_l = list(self.gyro_bias)
                    else:
                        CONFIG.gyro_bias_r = list(self.gyro_bias)
                    CONFIG.save_config()

                    if getattr(self, 'back_button_calibration_active', False):
                        vc = getattr(self, 'virtual_controller', None)
                        is_merged = vc and len(vc.controllers) == 2
                        is_gyro_active = not is_merged or getattr(self, 'gyro_active', False)
                        
                        if is_gyro_active:
                            self.is_mag_calibration_waiting = True
                            show_notification("Switch 2 Controller", "Gyro calibration complete! Press the Calibration button again to start Magnetometer calibration.")
                        else:
                            self.back_button_calibration_active = False

        if getattr(self, 'is_mag_calibrating', False):
            mx, my, mz = inputData.magnometer
            if len(self.mag_calibration_samples) < 20000:
                self.mag_calibration_samples.append((mx, my, mz))
            self.mag_min[0] = min(self.mag_min[0], mx)
            self.mag_min[1] = min(self.mag_min[1], my)
            self.mag_min[2] = min(self.mag_min[2], mz)
            self.mag_max[0] = max(self.mag_max[0], mx)
            self.mag_max[1] = max(self.mag_max[1], my)
            self.mag_max[2] = max(self.mag_max[2], mz)
            # Suppress all output during mag calibration
            inputData.left_stick = (0.0, 0.0)
            inputData.right_stick = (0.0, 0.0)
            inputData.gyroscope = (0.0, 0.0, 0.0)
            inputData.accelerometer = (0.0, 0.0, 0.0)
            return

        if getattr(self, 'is_joystick_calibrating', False):
            inputData.left_stick = (0.0, 0.0)
            inputData.right_stick = (0.0, 0.0)
            inputData.gyroscope = (0.0, 0.0, 0.0)
            inputData.accelerometer = (0.0, 0.0, 0.0)
            return

        current_gyro_active = getattr(self, 'gyro_active', True)
        if current_gyro_active and not getattr(self, 'prev_gyro_active', True):
            if hasattr(self, 'true_accel'):
                self._reset_orientation_from_accel(*self.true_accel)
            else:
                ax_t, ay_t, az_t = inputData.accelerometer
                self._reset_orientation_from_accel(ax_t, ay_t, az_t)
        self.prev_gyro_active = current_gyro_active

        if getattr(self, '_skip_gyro_mouse', False) or not current_gyro_active:
            if hasattr(self, 'gyro_moving_envelope'):
                self.gyro_moving_envelope *= 0.88

            self.gyro_target_vx = 0.0
            self.gyro_target_vy = 0.0
            self._gyro_rstick_out = (0.0, 0.0)
            if not trigger_pressed:
                self.gyro_mouse_enabled = False
                self.gr_was_pressed = False
            # Do not touch current_v* or interp_residual_* here.  Those fields
            # belong to the interpolation worker and may currently carry IR Mouse
            # motion from this same (non-dominant) Joy-Con.
            return

        # Mapping already resolves Custom[Tap] into a latch and Custom[Hold]
        # into a level.  Applying the old Toggle/Hold state machine again here
        # caused double toggles, so the resolved mapping state is authoritative.
        if not trigger_pressed:
            self._in_app_motion_mag_consumer.reset()
            self.gyro_mouse_enabled = False
            self._in_app_closure_activation_elapsed = 0.0
            inactive_mode = cfg.get("gyro_mode", "World")
            self._in_app_v2_metadata = {
                "pipeline_mode": IN_APP_HORIZON_PIPELINE_MODE,
                "axes": "9-axis" if inactive_mode == "World" else "6-axis",
                "horizon_lock": True,
                "orientation_source": (
                    "v2-9-axis" if inactive_mode == "World" else "v2-6-axis"),
                "orientation_valid": bool(
                    self._v2_fusion_9axis if inactive_mode == "World"
                    else self._v2_fusion_6axis),
                "output_active": False,
                "motion_magnetic_closure": {
                    "consumer_mode": INAPP_MOTION_MAG_CLOSURE_MODE,
                    "eligible": False,
                    "applied_rate_dps": 0.0,
                    "stop_zero_enforced": True,
                },
            }
            self.gr_was_pressed = False
            self.gyro_target_vx = 0.0
            self.gyro_target_vy = 0.0
            self._gyro_rstick_out = (0.0, 0.0)
            return

        raw_gx, raw_gy, raw_gz = inputData.gyroscope
        ax, ay, az = inputData.accelerometer
        current_mode = cfg["gyro_mode"]
        in_app_fusion = (self._v2_fusion_9axis if current_mode == "World"
                         else self._v2_fusion_6axis)
        orientation_for_in_app = self.orientation
        
        # Continuous Desk-Only Auto-Calibration:
        # Bias creep is instantly cut off (alpha = 0) whenever the controller is hand-held
        # or during movement/stopping states to prevent any cursor pullback.
        # It is allowed to slowly run (alpha = 0.001) ONLY when the controller is placed
        # absolutely still on a flat desk surface (moving_env < 0.05).
        accel_mag = math.sqrt(ax**2 + ay**2 + az**2)
        # Load-bearing at 16384.0 -- see the note on G_REF in _mahony_update.
        accel_err = abs(accel_mag - 16384.0)
        bx, by, bz = self.gyro_bias
        gyro_sub_mag = math.sqrt((raw_gx - bx)**2 + (raw_gy - by)**2 + (raw_gz - bz)**2)
        moving_env = getattr(self, 'gyro_moving_envelope', 0.0)
        
        if accel_err < 100 and gyro_sub_mag < 15 and moving_env < 0.05:
            alpha = 0.001
            self.gyro_bias = (
                (1.0 - alpha) * self.gyro_bias[0] + alpha * raw_gx,
                (1.0 - alpha) * self.gyro_bias[1] + alpha * raw_gy,
                (1.0 - alpha) * self.gyro_bias[2] + alpha * raw_gz
            )
            bx, by, bz = self.gyro_bias

        gyro_scale = 14.285714 if self.is_pro_controller() else 16.384
        if isinstance(in_app_fusion, dict):
            corrected = in_app_fusion.get("runtime_bias", {}).get(
                "corrected_gyro_dps")
            quaternion = in_app_fusion.get("orientation_wxyz")
        else:
            corrected = quaternion = None
        if isinstance(corrected, (list, tuple)) and len(corrected) == 3:
            gyro_x, gyro_y, gyro_z = (
                float(corrected[0]) * gyro_scale,
                float(corrected[1]) * gyro_scale,
                float(corrected[2]) * gyro_scale,
            )
        else:
            # Explicit safety fallback while a V2 estimator is unavailable.
            gyro_x, gyro_y, gyro_z = raw_gx - bx, raw_gy - by, raw_gz - bz
        if isinstance(quaternion, (list, tuple)) and len(quaternion) == 4:
            orientation_for_in_app = tuple(float(value) for value in quaternion)

        inputData.gyroscope = (gyro_x, gyro_y, gyro_z)

        # Always extract decoupled movements and calculate soft deadzones
        # so that they can be applied to both the gyro mouse and virtual controller data.
        self.soft_dz_h = 0.0
        self.soft_dz_v = 0.0
        self.eff_h_final = 0.0
        self.eff_v_final = 0.0

        # Trigger Deadzone (resolved mode-independently so both effects work in every gyro
        # mode). Two effects:
        #  1) Freeze: on any assigned button's press OR release edge, fully stop gyro for
        #     IN_APP_GYRO_DZ_FREEZE_SECONDS to kill the cursor drift from the hand jolt of
        #     pressing/releasing the button. Edge detection uses the RAW (unlatched) pressed
        #     set; applied at the suppression gate inside the gyro_mouse_enabled block below.
        #  2) Deadzone amount override (World/Yaw only, where a soft deadzone exists): while a
        #     button is held or within the release-latch window, raise the soft deadzone.
        # Resolve the IR In-App Gyro tuning block ONCE per report. get_joycon_ir_in_app_gyro_
        # setting_scoped fully re-normalizes the IR settings tree per call, so the ~10-16
        # calls the deadzone/dampening blocks make below are what make the IR trigger path
        # lag (a physical button uses flat category lookups). Read fields from these local
        # dicts. Merged pair: use the side whose IR sensor actually fired (this method runs
        # on the dominant gyro side, which may differ), so Deadzone/Dampening apply
        # regardless of which side supplies gyro data or holds the trigger.
        _ir_aux_scoped = None
        _ir_aux_base = None
        if self.is_joycon():
            _ir_aux_side = "left" if self.is_joycon_left() else "right"
            if getattr(self, "is_merged", False):
                _ir_aux_side = getattr(self, "_shared_last_in_app_gyro_trigger_side", None) or _ir_aux_side
            _ir_aux_scope = self._in_app_gyro_mapping_scope()
            _ir_aux_scoped = CONFIG.get_joycon_ir_sensor_settings_scoped(_ir_aux_side, scope=_ir_aux_scope).get("in_app_gyro", {})
            if _ir_aux_scope is not None:
                _ir_aux_base = CONFIG.get_joycon_ir_sensor_settings_scoped(_ir_aux_side, scope=None).get("in_app_gyro", {})

        def in_app_aux_setting(trigger_key, setting, default=None):
            if trigger_key == "joycon_ir_sensor" and self.is_joycon() and _ir_aux_scoped is not None:
                val = _ir_aux_scoped.get(setting, default)
                # Fall back to the base scope when the auto-applied Mode Shift scope only
                # holds the default, so a value authored on Controller Mapping still applies.
                if _ir_aux_base is not None and val in (None, default):
                    val = _ir_aux_base.get(setting, default)
                return val
            return CONFIG.get_mapping_setting_scoped(f"{trigger_key}_in_app_gyro_{setting}", default, None)

        def in_app_aux_ms(trigger_key, setting, default_ms):
            try:
                return max(0.0, float(in_app_aux_setting(trigger_key, setting, default_ms)) / 1000.0)
            except (TypeError, ValueError):
                return float(default_ms) / 1000.0

        in_app_soft_dz = float(getattr(CONFIG, 'in_app_gyro_soft_deadzone', 0.0))
        dz_trigger_key = getattr(self, "_own_last_in_app_gyro_trigger_key", None)
        if getattr(self, "is_merged", False):
            dz_trigger_key = getattr(self, "_shared_last_in_app_gyro_trigger_key", dz_trigger_key)
        dz_active = False
        if trigger_pressed and dz_trigger_key:
            dz_inputs = normalize_dampening_inputs(in_app_aux_setting(dz_trigger_key, "deadzone_mode", []))
            if dz_inputs:
                dz_active = True
                raw_pressed = self._in_app_gyro_raw_tokens_pressed(dz_inputs, zr_pressed, zl_pressed)
                prev_pressed = getattr(self, "_dz_freeze_prev_pressed", None)
                now = time.perf_counter()
                if prev_pressed is None:
                    newly_pressed = bool(raw_pressed)
                    newly_released = False
                else:
                    newly_pressed = bool(raw_pressed - prev_pressed)
                    newly_released = bool(prev_pressed - raw_pressed)
                if newly_pressed:
                    freeze_seconds = in_app_aux_ms(dz_trigger_key, "deadzone_pause_after_pressed_ms", 100)
                    self._gyro_freeze_until = now + freeze_seconds
                elif newly_released:
                    freeze_seconds = in_app_aux_ms(dz_trigger_key, "deadzone_pause_after_released_ms", 100)
                    self._gyro_freeze_until = now + freeze_seconds
                self._dz_freeze_prev_pressed = raw_pressed
                dz_latch_seconds = in_app_aux_ms(dz_trigger_key, "deadzone_effect_after_released_ms", 200)
                if self._in_app_gyro_inputs_pressed(dz_inputs, zr_pressed, zl_pressed, dz_latch_seconds):
                    in_app_soft_dz = float(in_app_aux_setting(dz_trigger_key, "deadzone_amount", 15.0))
        if not dz_active:
            # Reset the edge baseline so re-entering (button reassigned / gyro re-triggered)
            # only records the first frame instead of firing a spurious freeze.
            self._dz_freeze_prev_pressed = None

        if current_mode in ["World", "Yaw"]:
            if self.is_pro_controller() or self.hold_mode == "Vertical":
                g_local = (gyro_x, 0.0, gyro_z)
            else:
                g_local = (0.0, gyro_y, gyro_z)
            
            if getattr(self, 'q_world_offset', None) is None:
                q_abs = orientation_for_in_app
                f_world = quaternion_rotate_vector(q_abs, (0, 1, 0))
                yaw_angle = math.atan2(f_world[0], f_world[1])
                self.q_world_offset = -yaw_angle
            
            g_world_abs = quaternion_rotate_vector(orientation_for_in_app, g_local)
            
            if self.is_pro_controller() or self.hold_mode == "Vertical":
                f_local = (0, 1, 0)
            else:
                f_local = (1, 0, 0)
            
            f_world = quaternion_rotate_vector(orientation_for_in_app, f_local)
            
            fh_x, fh_y = f_world[0], f_world[1]
            fh_mag = math.sqrt(fh_x**2 + fh_y**2)
            if fh_mag < 0.01:
                r_h = (1, 0, 0)
            else:
                r_h = (fh_y / fh_mag, -fh_x / fh_mag, 0)
            
            eff_h = -g_world_abs[2]
            eff_v = g_world_abs[0] * r_h[0] + g_world_abs[1] * r_h[1]
            in_app_candidate = build_in_app_horizon_output(
                (gyro_x, gyro_y, gyro_z),
                orientation_for_in_app,
                is_pro_controller=self.is_pro_controller(),
                hold_mode=getattr(self, "hold_mode", "Vertical"),
            )
            legacy_eff_h, legacy_eff_v = eff_h, eff_v
            if IN_APP_HORIZON_PIPELINE_MODE == "V2":
                eff_h = in_app_candidate["horizontal_lsb"]
                eff_v = in_app_candidate["vertical_lsb"]
            self._in_app_v2_metadata = {
                "pipeline_mode": IN_APP_HORIZON_PIPELINE_MODE,
                "axes": "9-axis" if current_mode == "World" else "6-axis",
                "horizon_lock": True,
                "orientation_source": (
                    "v2-9-axis" if current_mode == "World" else "v2-6-axis"),
                "orientation_valid": isinstance(in_app_fusion, dict),
                "output_active": bool(trigger_pressed),
                "legacy_horizon_output_lsb": [legacy_eff_h, legacy_eff_v],
                "candidate_horizon_output_lsb": [
                    in_app_candidate["horizontal_lsb"],
                    in_app_candidate["vertical_lsb"],
                ],
                "applied_horizon_output_lsb": [eff_h, eff_v],
                "shadow_only": IN_APP_HORIZON_PIPELINE_MODE == "Shadow",
            }
            
            gyro_scale = 14.285714 if self.is_pro_controller() else 16.384
            omega = math.sqrt(eff_h**2 + eff_v**2) / gyro_scale
            
            if not hasattr(self, 'gyro_moving_envelope'):
                self.gyro_moving_envelope = 0.0
            self.gyro_moving_envelope = 0.88 * self.gyro_moving_envelope + 0.12 * omega
            
            
            # in_app_soft_dz (incl. any active Trigger Deadzone override) resolved above.
            base_dz = (2.0 if self.is_joycon() else 1.0) + in_app_soft_dz

            # Decay deadzone to 0 quickly (at 3.0 dps) to prevent asymmetric deadzone subtraction during slow turnarounds
            soft_dz = base_dz * (1.0 - min(1.0, self.gyro_moving_envelope / 3.0))
            
            self.soft_dz_h = soft_dz
            self.soft_dz_v = soft_dz
            
            if eff_h > soft_dz: self.eff_h_final = eff_h - soft_dz
            elif eff_h < -soft_dz: self.eff_h_final = eff_h + soft_dz
            
            if eff_v > soft_dz: self.eff_v_final = eff_v - soft_dz
            elif eff_v < -soft_dz: self.eff_v_final = eff_v + soft_dz

            closure_dt = max(0.0, float(getattr(self, "_last_dt", 0.015)))
            if trigger_pressed and self.gr_was_pressed:
                self._in_app_closure_activation_elapsed = min(
                    1.0,
                    getattr(self, "_in_app_closure_activation_elapsed", 0.0)
                    + closure_dt,
                )
            else:
                self._in_app_closure_activation_elapsed = 0.0
            in_app_activation_authority = min(
                1.0,
                self._in_app_closure_activation_elapsed,
            )
            in_app_closure = select_motion_magnetic_closure(
                (in_app_fusion or {}).get("motion_magnetic_closure")
                if isinstance(in_app_fusion, dict) else None,
                mode=INAPP_MOTION_MAG_CLOSURE_MODE,
                eligible=bool(trigger_pressed and current_mode == "World"),
                authority_scale=in_app_activation_authority,
                consumer=self._in_app_motion_mag_consumer,
                dt_seconds=closure_dt,
            )
            closure_horizontal_lsb = (
                -in_app_closure["applied_rate_dps"] * gyro_scale)
            self.eff_h_final += closure_horizontal_lsb
            self._in_app_closure_angle_deg = getattr(
                self, "_in_app_closure_angle_deg", 0.0
            ) + in_app_closure["applied_rate_dps"] * closure_dt
            in_app_closure.update({
                "candidate_horizontal_lsb": (
                    -in_app_closure["candidate_rate_dps"] * gyro_scale),
                "applied_horizontal_lsb": closure_horizontal_lsb,
                "accumulated_correction_angle_deg": (
                    self._in_app_closure_angle_deg),
                "emitted_mouse_counts_from_anchor": [
                    int(getattr(self, "_in_app_emitted_mouse_x", 0)),
                    int(getattr(self, "_in_app_emitted_mouse_y", 0)),
                ],
            })
            self._in_app_v2_metadata["motion_magnetic_closure"] = (
                in_app_closure)
        
        rx, ry = inputData.right_stick

        ax, ay, az = inputData.accelerometer

        if trigger_pressed and not self.gr_was_pressed:
            # Keep the continuous V2 estimators untouched.  Activation only
            # resets this consumer's interpolation/reference state.
            self.gyro_start_time = time.perf_counter()
            self.gyro_steering_origin_accel = (ax, ay, az)
            self.q_world_offset = None
            self._in_app_closure_anchor_orientation = tuple(
                orientation_for_in_app)
            self._in_app_closure_angle_deg = 0.0
            self._in_app_closure_mouse_integral = 0.0
            self._in_app_emitted_mouse_x = 0
            self._in_app_emitted_mouse_y = 0
            self._wake_interpolation_output()
        self.gyro_mouse_enabled = bool(trigger_pressed)
                
        self.gr_was_pressed = trigger_pressed

        if not self.gyro_mouse_enabled:
            self.gyro_steering_origin_accel = None

        if self.gyro_mouse_enabled:
            if getattr(self, 'gyro_steering_origin_accel', None) is None:
                self.gyro_steering_origin_accel = (ax, ay, az)
            # Dynamically extract and rotate stick inputs for Stick Assist
            is_merged = getattr(self, "is_merged", False)
            if is_merged:
                # In merge mode, restrict stick assist to the right stick
                sx, sy = getattr(self, '_shared_right_stick', inputData.right_stick)
            else:
                # In single mode
                if self.is_joycon_left():
                    sx, sy = inputData.left_stick
                    if getattr(self, 'hold_mode', 'Vertical') == 'Horizontal':
                        sx, sy = -sy, sx
                elif self.is_joycon_right():
                    sx, sy = inputData.right_stick
                    if getattr(self, 'hold_mode', 'Vertical') == 'Horizontal':
                        sx, sy = sy, -sx
                else:
                    sx, sy = inputData.right_stick
            
            target_vx = 0.0
            target_vy = 0.0
            
            now = time.perf_counter()
            current_mode = cfg["gyro_mode"]
            gyro_control_mode = cfg["gyro_control_mode"]
            if gyro_control_mode == "Steering":
                current_mode = "Roll"

            # Suppress movement during gyro startup (Auto-Leveling period) OR while the
            # Trigger Deadzone freeze window (set on a button press/release edge above) is
            # active, fully stopping gyro output.
            if now - self.gyro_start_time < 0.05 or now < getattr(self, "_gyro_freeze_until", 0.0):
                self.gyro_target_vx = 0.0
                self.gyro_target_vy = 0.0
                self._gyro_rstick_out = (0.0, 0.0)
                return
            
            gyro_dampening_multiplier = 1.0
            trigger_key = getattr(self, "_own_last_in_app_gyro_trigger_key", None)
            is_merged = getattr(self, "is_merged", False)
            if is_merged:
                trigger_key = getattr(self, "_shared_last_in_app_gyro_trigger_key", trigger_key)
            
            if trigger_pressed and trigger_key:
                damp_inputs = normalize_dampening_inputs(in_app_aux_setting(trigger_key, "dampening_mode", []))
                damp_latch_seconds = in_app_aux_ms(trigger_key, "dampening_effect_after_released_ms", 200)
                if damp_inputs and self._in_app_gyro_inputs_pressed(damp_inputs, zr_pressed, zl_pressed, damp_latch_seconds):
                    damp_amount = in_app_aux_setting(trigger_key, "dampening_amount", 90)
                    gyro_dampening_multiplier = (100.0 - float(damp_amount)) / 100.0
            
            if current_mode in ["World", "Yaw"]:
                sensitivity = cfg["gyro_sensitivity_mouse"] * gyro_dampening_multiplier
                accel_factor = 0.002
                
                # Determine vertical sign (invert for Right Joycon in H-mode if needed)
                v_sign = -1.0
                if self.is_joycon_right() and self.hold_mode == "Horizontal":
                    v_sign = 1.0
                
                # Decoupled gyro mouse movement with 20ms click stabilization
                # Bypasses gyro coordinate changes for 20ms after click press-down to eliminate finger shake.
                if (now - getattr(self, "last_click_event_time", 0.0)) >= 0.02:
                    target_vx += self.eff_h_final * sensitivity * accel_factor
                    target_vy += self.eff_v_final * v_sign * sensitivity * accel_factor 
                    closure_velocity = (
                        closure_horizontal_lsb * sensitivity * accel_factor)
                    self._in_app_closure_mouse_integral = getattr(
                        self, "_in_app_closure_mouse_integral", 0.0
                    ) + closure_velocity * max(
                        0.0, float(getattr(self, "_last_dt", 0.015)))
                    self._in_app_v2_metadata[
                        "motion_magnetic_closure"].update({
                            "candidate_mouse_velocity": closure_velocity,
                            "accumulated_mouse_count_proxy": (
                                self._in_app_closure_mouse_integral),
                        })
            elif current_mode == "Roll":
                ax, ay, az = inputData.accelerometer
                
                # Selection of the correct tilt axis based on orientation
                is_horizontal = (getattr(self, "hold_mode", "Horizontal") == "Horizontal")
                if is_horizontal:
                    # In H-mode, tilt is measured on the Y axis
                    # Correcting signs: CCW tilt should be Left (Negative Virtual X)
                    if self.is_joycon_right():
                        tilt_value = ay # Right Joycon CCW -> Y points Down -> ay negative. So Positive steer? No.
                    else:
                        tilt_value = -ay # Left Joycon CCW -> Y points Up -> ay positive. -ay negative.
                else:
                    # In V-mode or Pro Controller, tilt is on the X axis
                    tilt_value = ax
                
                # Adjust tilt_value based on the posture at the moment of activation (origin)
                if getattr(self, "gyro_steering_origin_accel", None) is not None:
                    orig_ax, orig_ay, orig_az = self.gyro_steering_origin_accel
                    if is_horizontal:
                        if self.is_joycon_right():
                            orig_tilt = orig_ay
                        else:
                            orig_tilt = -orig_ay
                    else:
                        orig_tilt = orig_ax
                    tilt_value -= orig_tilt
                
                tilt_normalized = tilt_value / 4000.0
                sensitivity = cfg["gyro_sensitivity_roll"] * gyro_dampening_multiplier
                # Sensitivity * 1.0 (Inverted sign based on user feedback)
                steer_value = max(-1.0, min(1.0, -tilt_normalized * sensitivity))
                
                # Store for virtual controller to apply to correct virtual axis
                self._own_steer_value = steer_value


            # Gyro Control == "R Joystick": map gyro angular velocity to a right-stick
            # deflection (push toward motion, recenter when still) instead of mouse motion.
            # The Sensitivity slider scales the velocity->deflection conversion; the result
            # is clamped to the right stick's maximum (unit magnitude).
            if gyro_control_mode == "R Joystick":
                gyro_scale = 14.285714 if self.is_pro_controller() else 16.384
                rstick_conv = cfg["rstick_conv_scaled"] * gyro_dampening_multiplier
                if current_mode in ["World", "Yaw"]:
                    v_sign = -1.0
                    if self.is_joycon_right() and self.hold_mode == "Horizontal":
                        v_sign = 1.0
                    rx = (self.eff_h_final / gyro_scale) * rstick_conv
                    ry = -((self.eff_v_final * v_sign) / gyro_scale) * rstick_conv
                elif current_mode == "Roll":
                    rx = getattr(self, "_own_steer_value", 0.0)
                    ry = 0.0
                else:
                    rx = ry = 0.0
                self._gyro_rstick_out = (rx, ry)
                # Suppress mouse motion while driving the stick.
                target_vx = 0.0
                target_vy = 0.0
            else:
                self._gyro_rstick_out = (0.0, 0.0)

            # In-app Gyro Lock: pause gyro motion output but stay in In-app Gyro mode.
            if getattr(self, "gyro_lock_active", False):
                target_vx = 0.0
                target_vy = 0.0
                self._gyro_rstick_out = (0.0, 0.0)

            self.gyro_target_vx = target_vx
            self.gyro_target_vy = target_vy
            if target_vx != 0.0 or target_vy != 0.0 or self._gyro_rstick_out != (0.0, 0.0):
                self._wake_interpolation_output()

        else:
            self.gyro_target_vx = 0.0
            self.gyro_target_vy = 0.0
            self._gyro_rstick_out = (0.0, 0.0)
            self._own_steer_value = 0.0
            self._gyro_lock_toggle = False
            self.gyro_steering_origin_accel = None
            if getattr(self, 'prev_l_click', False): self._mouse_button_event(0, False, "gyro:left")
            if getattr(self, 'prev_r_click', False): self._mouse_button_event(1, False, "gyro:right")
            self.prev_l_click = self.prev_r_click = False
            self.gyro_residual_x = self.gyro_residual_y = 0.0

    def _action_to_joystick_tokens(self, action, default_token=None):
        if action == "Default":
            return ([default_token] if default_token else []), []
        if not action:
            return [], []
        if isinstance(action, str) and action.startswith("Custom"):
            if action.startswith("Custom[Tap]:"):
                seq_str = action[12:]
                return [], [k for k in seq_str.split("+") if k]
            elif action.startswith("Custom[Hold]:"):
                seq_str = action[13:]
            elif action.startswith("Custom:"):
                seq_str = action[7:]
            else:
                seq_str = ""
            return [k for k in seq_str.split("+") if k], []
        if action in SWITCH_BUTTONS:
            return [f"BTN_{action}"], []
        named = {
            "Home": "BTN_HOME",
            "Capture": "BTN_CAPT",
            "Chat": "BTN_C",
            "PrtSc": "VK_SNAPSHOT",
            "Media Mute": "VK_VOLUME_MUTE",
            "Play/Pause": "VK_MEDIA_PLAY_PAUSE",
            "Stop": "VK_MEDIA_STOP",
            "Next Track": "VK_MEDIA_NEXT_TRACK",
            "Previous Track": "VK_MEDIA_PREV_TRACK",
            "Volume Up": "VK_VOLUME_UP",
            "Volume Down": "VK_VOLUME_DOWN",
        }
        if action in MOUSE_CLICK_BACK_BUTTON_TOKENS:
            return [MOUSE_CLICK_BACK_BUTTON_TOKENS[action]], []
        token = named.get(action)
        return ([token] if token else []), []

    def _in_app_gyro_mapping_scope(self):
        # Follows the resolved Mode Shift state for this report (auto-apply when the
        # toggle is On during In-app Gyro, or while the Mode Shift back button is held).
        active = getattr(self, "_mode_shift_active", False) or getattr(self, "_in_app_gyro_mapping_active_this_frame", False)
        return "in_app_gyro_mode_mappings" if active else None

    def _handle_profile_selection_input(self, inputData, btn_states, selection_active):
        # Navigation for Manual Change Profile selection. Up = cycle back, Down = cycle
        # forward; A/B confirm/cancel. Mirrors the per-controller hold-orientation /
        # layout remapping that the virtual controller applies, so the buttons match
        # what the user sees. Single Joy-Cons use their directional buttons as ABXY,
        # so they navigate by stick only; Pro/merged also navigate by the real D-pad.
        TH = 0.6
        lx, ly = inputData.left_stick
        rx, ry = inputData.right_stick
        hold = getattr(self, "hold_mode", "Vertical")
        is_left = self.is_joycon_left()
        is_right = self.is_joycon_right()

        vc = getattr(self, "virtual_controller", None)
        merged = bool(getattr(self, "is_merged", False) or (vc and len(getattr(vc, "controllers", [])) == 2))
        pUP, pDOWN = bool(btn_states.get("UP")), bool(btn_states.get("DOWN"))
        pLEFT, pRIGHT = bool(btn_states.get("LEFT")), bool(btn_states.get("RIGHT"))
        pA, pB = bool(btn_states.get("A")), bool(btn_states.get("B"))
        pX, pY = bool(btn_states.get("X")), bool(btn_states.get("Y"))

        # Held-orientation vertical stick value (mirror virtual_controller rotations).
        # A merged pair is always held vertically: left Joy-Con contributes the left
        # stick/D-pad, right Joy-Con contributes the right stick.
        if merged and is_left:
            up = ly > TH
            down = ly < -TH
        elif merged and is_right:
            up = ry > TH
            down = ry < -TH
        elif not (is_left or is_right):
            up = ly > TH or ry > TH
            down = ly < -TH or ry < -TH
        elif is_left:
            held_v = lx if hold == "Horizontal" else ly
            up = held_v > TH
            down = held_v < -TH
        elif is_right:
            held_v = -rx if hold == "Horizontal" else ry
            up = held_v > TH
            down = held_v < -TH

        # Confirm/Cancel: first apply the V/H-mode mapping to find the physical buttons
        # at the bottom and right face positions, then apply the Switch/Xbox layout to
        # decide which is A (confirm) and which is B (cancel).
        layout = getattr(CONFIG, "abxy_mode", "Xbox")
        nav_button_now = False
        if merged and is_left:
            dpad_up, dpad_down = pUP, pDOWN
            up = up or dpad_up
            down = down or dpad_down
            nav_button_now = dpad_up or dpad_down
            bottom_pos, right_pos = False, False
        elif merged or not (is_left or is_right):
            # Pro / merged right Joy-Con: real D-pad is navigation, ABXY are physical.
            bottom_pos, right_pos = pB, pA
            up = up or pUP
            down = down or pDOWN
            nav_button_now = pUP or pDOWN
        elif is_left and hold == "Vertical":
            bottom_pos, right_pos = pDOWN, pRIGHT
        elif is_left and hold == "Horizontal":
            bottom_pos, right_pos = pLEFT, pDOWN
        elif is_right and hold == "Horizontal":
            if layout == "Switch":
                confirm, cancel = pX, pA
            else:
                confirm, cancel = pA, pX
            bottom_pos = right_pos = None
        else:  # right Joy-Con vertical
            bottom_pos, right_pos = pB, pA

        if not (is_right and hold == "Horizontal" and not merged):
            if layout == "Switch":
                confirm, cancel = right_pos, bottom_pos
            else:
                confirm, cancel = bottom_pos, right_pos

        # A Change Profile button press also cycles to the next profile (like Auto).
        # Buttons mapped to A or B are excluded since they are used for confirm/cancel.
        cp_now = False
        cp_map = {
            "gl": "GL", "gr": "GR", "sll": "SL_L", "srl": "SR_L", "slr": "SL_R", "srr": "SR_R",
            "gc_l_click": "GC_L_CLICK", "gc_r_click": "GC_R_CLICK",
            "home": "HOME", "capt": "CAPT", "c": "C", "plus": "PLUS", "minus": "MINUS",
            "x": "X", "y": "Y", "up": "UP", "down": "DOWN", "left": "LEFT", "right": "RIGHT",
            "zl": "ZL", "l": "L", "zr": "ZR", "r": "R", "l_stk": "L_STK", "r_stk": "R_STK",
        }
        for mkey, bkey in cp_map.items():
            if btn_states.get(bkey) and CONFIG.get_mapping_setting_scoped(mkey, "Default", None) == "Change Profile":
                cp_now = True
                break
        
        if not cp_now:
            for j_key, j_stick in [("l_joystick", (lx, ly)), ("r_joystick", (rx, ry))]:
                if CONFIG.get_mapping_setting_scoped(j_key, "Default", None) == "Custom":
                    dirs, _ = self._stick_sector_state(j_stick, self._joystick_deadzone(j_key))
                    for d in dirs:
                        if CONFIG.get_joystick_custom(j_key).get(d, "Default") == "Change Profile":
                            cp_now = True
                            break
                if cp_now:
                    break

        if nav_button_now:
            cp_now = False

        if not selection_active:
            # Draining after confirm/cancel: keep output suppressed until A and B are
            # released so the press doesn't leak into the virtual controller.
            if not confirm and not cancel:
                self._ps_drain = False
                self._ps_was_active = False
            self._ps_confirm_prev, self._ps_cancel_prev = confirm, cancel
            self._ps_cp_prev = cp_now
            return

        if not getattr(self, "_ps_was_active", False):
            # Just entered: seed prev states so a held button doesn't fire immediately.
            self._ps_up_prev, self._ps_down_prev = up, down
            self._ps_confirm_prev, self._ps_cancel_prev = confirm, cancel
            self._ps_cp_prev = cp_now
            self._ps_was_active = True
            self._ps_drain = False
            return

        if up and not self._ps_up_prev:
            utils.profile_nav(-1)
        if down and not self._ps_down_prev:
            utils.profile_nav(1)
        if cp_now and not getattr(self, "_ps_cp_prev", False):
            utils.profile_nav(1)
        if confirm and not self._ps_confirm_prev:
            utils.profile_confirm()
            self._ps_drain = True
        if cancel and not self._ps_cancel_prev:
            utils.profile_cancel()
            self._ps_drain = True

        self._ps_up_prev, self._ps_down_prev = up, down
        self._ps_confirm_prev, self._ps_cancel_prev = confirm, cancel
        self._ps_cp_prev = cp_now

    def _joystick_direction_tokens(self, key, direction_names):
        scope_dict = CONFIG.get_mapping_scope_dict(self._in_app_gyro_mapping_scope())
        mode = CONFIG.get_mapping_setting_scoped(key, "Default", self._in_app_gyro_mapping_scope())
        if mode == "KB Arrow Keys":
            defaults = {"up": "VK_UP", "down": "VK_DOWN", "left": "VK_LEFT", "right": "VK_RIGHT"}
        else:
            defaults = {"up": "VK_W", "down": "VK_S", "left": "VK_A", "right": "VK_D"}
        custom = CONFIG.get_joystick_custom_scoped(key, self._in_app_gyro_mapping_scope()) if mode == "Custom" else {}
        hold_tokens = []
        tap_tokens_by_direction = {}
        for direction in direction_names:
            if mode == "Custom":
                action = scope_dict.get(f"{key}_{direction}_mapping", "Default")
                if action == "Default" and custom.get(direction, "Default") != "Default":
                    action = custom.get(direction)
            else:
                action = "Default"
            hold, tap = self._action_to_joystick_tokens(action, defaults.get(direction))
            
            if isinstance(action, str) and action.startswith("Custom") and CONFIG._is_in_app_gyro_value(action):
                simul_action = CONFIG.get_mapping_setting(f"{key}_{direction}_in_app_gyro_simul", "None")
                if simul_action not in ("None", "Default"):
                    if isinstance(simul_action, str) and simul_action.startswith("Custom"):
                        simul_hold, simul_tap = self._action_to_joystick_tokens(simul_action)
                        hold.extend(simul_hold)
                        tap.extend(simul_tap)
                    elif simul_action in SWITCH_BUTTONS:
                        hold.append(f"BTN_{simul_action}")
                    elif simul_action == "Home": hold.append("BTN_HOME")
                    elif simul_action == "Capture": hold.append("BTN_CAPT")
                    elif simul_action == "PrtSc": hold.append("VK_SNAPSHOT")
                    
            hold_tokens.extend(hold)
            if tap:
                tap_tokens_by_direction[direction] = tap
        return hold_tokens, tap_tokens_by_direction

    def _joystick_deadzone(self, key):
        product_id = getattr(getattr(self, "controller_info", None), "product_id", 0)
        # Resolved once per settings change. The profile and Emu Mode are part of the
        # key because the GUI can switch the mode without moving settings_generation.
        # The key is read before the value, so a concurrent change is never cached
        # under the new generation.
        cache_key = (int(getattr(CONFIG, "settings_generation", 0)), id(CONFIG),
                     getattr(CONFIG, "active_profile", None),
                     getattr(CONFIG, "simulation_mode", None),
                     getattr(CONFIG, "driver_type", None), product_id)
        # load_config() replaces the profile table without moving the generation.
        profiles = getattr(CONFIG, "profiles", None)
        cache = getattr(self, "_joystick_deadzone_cache", None)
        if cache is None or cache[0] != cache_key or cache[1] is not profiles:
            cache = (cache_key, profiles, {})
            self._joystick_deadzone_cache = cache
        values = cache[2]
        if key not in values:
            values[key] = resolve_joystick_deadzone(product_id, key)
        return values[key]

    def _joystick_direction_pressed(self, mapping_key, inputData):
        """Whether a "<stick>_joystick_<direction>" mapping is pushed, in the user's
        orientation (same Horizontal rotation as _apply_shared_joystick_mapping)."""
        key, direction = mapping_key.rsplit("_", 1)
        x, y = inputData.left_stick if key == "l_joystick" else inputData.right_stick
        if getattr(self, "hold_mode", "Vertical") == "Horizontal":
            if key == "l_joystick" and self.is_joycon_left():
                x, y = -y, x
            elif key == "r_joystick" and self.is_joycon_right():
                x, y = y, -x
        return direction in self._stick_sector_directions((x, y), key)

    def _stick_sector_directions(self, stick, key="l_joystick"):
        directions, _ = self._stick_sector_state(stick, self._joystick_deadzone(key))
        return directions

    def _stick_sector_state(self, stick, center_deadzone):
        x, y = stick
        magnitude = math.sqrt(x * x + y * y)
        if magnitude < center_deadzone:
            return [], None
        sector = int(round((math.atan2(y, x) - math.pi / 2) / (math.pi / 4))) % 8
        sectors = [
            (["up"], "up"),
            (["up", "left"], "up_left"),
            (["left"], "left"),
            (["left", "down"], "left_down"),
            (["down"], "down"),
            (["down", "right"], "down_right"),
            (["right"], "right"),
            (["right", "up"], "right_up"),
        ]
        return sectors[sector]

    def _apply_joystick_tokens(self, key, hold_tokens, tap_tokens_by_direction, inputData, active_directions=None, input_state=None, center_reset=False):
        if not hasattr(self, "active_joystick_tokens"):
            self.active_joystick_tokens = {}
        if not hasattr(self, "joystick_tap_armed_inputs"):
            self.joystick_tap_armed_inputs = {}
        if not hasattr(self, "joystick_tap_armed_triggered_dirs"):
            self.joystick_tap_armed_triggered_dirs = {}
        if not hasattr(self, "joystick_tap_releases"):
            self.joystick_tap_releases = {}
        if not hasattr(self, "active_joystick_mouse_wheel"):
            self.active_joystick_mouse_wheel = {}

        now = time.perf_counter()
        active_directions = set(active_directions or [])
        old_tokens = self.active_joystick_tokens.get(key, set())
        new_tokens = set(hold_tokens)
        for token in old_tokens - new_tokens:
            if token.startswith("VK_") or token.startswith("MB_"):
                self._trigger_custom_os_key(token, False, f"joystick:{key}:{token}")
            elif token.startswith("MW_"):
                self.active_joystick_mouse_wheel.pop((key, token), None)
        for token in new_tokens - old_tokens:
            if token.startswith("VK_") or token.startswith("MB_"):
                self._trigger_custom_os_key(token, True, f"joystick:{key}:{token}")
        self.active_joystick_tokens[key] = new_tokens
        for token in new_tokens:
            if token.startswith("MW_"):
                wheel_key = (key, token)
                last_scroll = self.active_joystick_mouse_wheel.get(wheel_key, 0.0)
                if now - last_scroll > 0.05:
                    self._trigger_mouse_wheel_token(token)
                    self.active_joystick_mouse_wheel[wheel_key] = now

        armed_inputs = self.joystick_tap_armed_inputs.get(key, set())
        if not isinstance(armed_inputs, set):
            armed_inputs = {armed_inputs} if armed_inputs else set()
        previous_armed_inputs = set(armed_inputs)
        if center_reset:
            armed_inputs = set()
            previous_armed_inputs = set()
            self.joystick_tap_armed_triggered_dirs[key] = set()
        previous_triggered_dirs = set(self.joystick_tap_armed_triggered_dirs.get(key, set()))
        should_tap = input_state is not None and input_state not in armed_inputs
        if should_tap:
            # Keep only the actual input sector that just triggered; this clears all
            # other armed sectors without marking diagonal sectors as cardinal arms.
            trigger_directions = set(active_directions)
            if input_state and "_" in input_state:
                for previous_input in previous_armed_inputs:
                    if previous_input in ("up", "down", "left", "right") and previous_input in trigger_directions:
                        trigger_directions.discard(previous_input)
            elif input_state in ("up", "down", "left", "right"):
                for previous_input in previous_armed_inputs:
                    if isinstance(previous_input, str) and "_" in previous_input and input_state in previous_triggered_dirs:
                        trigger_directions.discard(input_state)
            armed_inputs = {input_state}
            self.joystick_tap_armed_triggered_dirs[key] = set(trigger_directions)
            for direction in trigger_directions:
                for token in tap_tokens_by_direction.get(direction, []):
                    if token.startswith("VK_") or token.startswith("MB_"):
                        self._trigger_custom_os_key(
                            token, True, f"joystick-tap:{key}:{input_state}:{direction}:{token}")
                    elif token.startswith("BTN_"):
                        btn_name = token[4:]
                        if btn_name in SWITCH_BUTTONS:
                            inputData.buttons |= SWITCH_BUTTONS[btn_name]
                            inputData.custom_buttons_mask |= SWITCH_BUTTONS[btn_name]
                    elif token.startswith("MW_"):
                        self._trigger_mouse_wheel_token(token)
                        continue
                    self.joystick_tap_releases[(key, input_state, direction, token)] = now + 0.08
        self.joystick_tap_armed_inputs[key] = armed_inputs

        expired_taps = []
        for tap_key, release_time in list(self.joystick_tap_releases.items()):
            tap_owner = tap_key[0]
            token = tap_key[-1]
            if now >= release_time:
                if token.startswith("VK_") or token.startswith("MB_"):
                    direction = tap_key[-2]
                    input_name = tap_key[1]
                    self._trigger_custom_os_key(
                        token, False, f"joystick-tap:{tap_owner}:{input_name}:{direction}:{token}")
                expired_taps.append(tap_key)
                continue
            if token.startswith("BTN_"):
                btn_name = token[4:]
                if btn_name in SWITCH_BUTTONS:
                    inputData.buttons |= SWITCH_BUTTONS[btn_name]
                    inputData.custom_buttons_mask |= SWITCH_BUTTONS[btn_name]
        for tap_key in expired_taps:
            self.joystick_tap_releases.pop(tap_key, None)

        for token in new_tokens:
            if token.startswith("BTN_"):
                btn_name = token[4:]
                if btn_name in SWITCH_BUTTONS:
                    inputData.buttons |= SWITCH_BUTTONS[btn_name]
                    inputData.custom_buttons_mask |= SWITCH_BUTTONS[btn_name]

    def _clear_joystick_input_state(self, key):
        if not hasattr(self, "active_joystick_tokens"):
            self.active_joystick_tokens = {}
        for token in self.active_joystick_tokens.pop(key, set()):
            if token.startswith("VK_") or token.startswith("MB_"):
                self._trigger_custom_os_key(token, False, f"joystick:{key}:{token}")
        if hasattr(self, "joystick_tap_armed_inputs"):
            self.joystick_tap_armed_inputs.pop(key, None)
        if hasattr(self, "joystick_tap_armed_triggered_dirs"):
            self.joystick_tap_armed_triggered_dirs.pop(key, None)
        if hasattr(self, "joystick_tap_releases"):
            for tap_key in list(self.joystick_tap_releases.keys()):
                if tap_key[0] == key:
                    token = tap_key[-1]
                    if token.startswith("VK_") or token.startswith("MB_"):
                        self._trigger_custom_os_key(
                            token, False,
                            f"joystick-tap:{key}:{tap_key[1]}:{tap_key[-2]}:{token}")
                    self.joystick_tap_releases.pop(tap_key, None)
        if hasattr(self, "active_joystick_mouse_wheel"):
            for wheel_key in list(self.active_joystick_mouse_wheel.keys()):
                if wheel_key[0] == key:
                    self.active_joystick_mouse_wheel.pop(wheel_key, None)
        if hasattr(self, "joystick_scroll_tap_armed"):
            self.joystick_scroll_tap_armed.pop(key, None)
        if hasattr(self, "joystick_scroll_last_time"):
            self.joystick_scroll_last_time.pop(key, None)
        if hasattr(self, "joystick_mouse_vectors"):
            self.joystick_mouse_vectors.pop(key, None)
            self._update_joystick_mouse_target()

    def _update_joystick_mouse_target(self):
        vectors = getattr(self, "joystick_mouse_vectors", {})
        self.js_target_vx = sum(v[0] for v in vectors.values())
        self.js_target_vy = sum(v[1] for v in vectors.values())
        self.joystick_mouse_active = any(abs(v[0]) > 0.001 or abs(v[1]) > 0.001 for v in vectors.values())
        if self.joystick_mouse_active:
            self._wake_interpolation_output()

    def _apply_joystick_mouse(self, key, stick):
        if not hasattr(self, "joystick_mouse_vectors"):
            self.joystick_mouse_vectors = {}
        stick_deadzone = self._joystick_deadzone(key)
        stick_magnitude = math.sqrt(stick[0] * stick[0] + stick[1] * stick[1])
        if stick_magnitude <= stick_deadzone:
            self.joystick_mouse_vectors[key] = (0.0, 0.0)
        else:
            scope = self._in_app_gyro_mapping_scope()
            stick_sens = float(CONFIG.get_joystick_setting_scoped(key, "mouse_sensitivity", 5.0, scope)) * 0.66
            normalized_mag = (stick_magnitude - stick_deadzone) / (1.0 - stick_deadzone)
            normalized_sx = (stick[0] / stick_magnitude) * normalized_mag
            normalized_sy = (stick[1] / stick_magnitude) * normalized_mag
            self.joystick_mouse_vectors[key] = (normalized_sx * stick_sens, normalized_sy * -stick_sens)
        self._update_joystick_mouse_target()

    def _apply_joystick_scroll_wheel(self, key, stick):
        now = time.perf_counter()
        if not hasattr(self, "joystick_scroll_last_time"):
            self.joystick_scroll_last_time = {}
        if not hasattr(self, "joystick_scroll_tap_armed"):
            self.joystick_scroll_tap_armed = {}
        if now - self.joystick_scroll_last_time.get(key, 0.0) < 0.03:
            return
        magnitude = math.sqrt(stick[0] * stick[0] + stick[1] * stick[1])
        deadzone = self._joystick_deadzone(key)
        if magnitude <= deadzone:
            self.joystick_scroll_tap_armed.pop(key, None)
            return
        normalized_mag = (magnitude - deadzone) / (1.0 - deadzone)
        scope = self._in_app_gyro_mapping_scope()
        mode = CONFIG.get_joystick_setting_scoped(key, "scroll_mode", "Up/Down", scope)
        activation = CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", scope)
        vertical = 0
        horizontal = 0
        step = max(30, int(150 * normalized_mag))
        directions, _ = self._stick_sector_state(stick, center_deadzone=deadzone)
        input_state = "_".join(directions) if directions else None
        if activation == "Tap":
            if input_state is None or self.joystick_scroll_tap_armed.get(key) == input_state:
                return
            self.joystick_scroll_tap_armed[key] = input_state
        if mode == "Up/Down":
            if "up" in directions:
                vertical = step
            elif "down" in directions:
                vertical = -step
        else:
            if "up" in directions:
                vertical = step
            elif "down" in directions:
                vertical = -step
            if "right" in directions:
                horizontal = step
            elif "left" in directions:
                horizontal = -step
        if vertical:
            self._emit_mouse_scroll(vertical)
        if horizontal:
            self._emit_mouse_scroll(horizontal, horizontal=True)
        if vertical or horizontal:
            self.joystick_scroll_last_time[key] = now

    def _trigger_mouse_wheel_token(self, token):
        if token == "MW_UP":
            self._emit_mouse_scroll(120)
        elif token == "MW_DOWN":
            self._emit_mouse_scroll(-120)

    def _tap_os_tokens(self, source, *tokens):
        for token in tokens:
            self._trigger_custom_os_key(token, True, source)
        for token in reversed(tokens):
            self._trigger_custom_os_key(token, False, source)

    def _tap_media_action(self, action):
        vk_map = {
            "Play/Pause": getattr(win32con, "VK_MEDIA_PLAY_PAUSE", 0xB3),
            "Stop": getattr(win32con, "VK_MEDIA_STOP", 0xB2),
            "Next Track": getattr(win32con, "VK_MEDIA_NEXT_TRACK", 0xB0),
            "Previous Track": getattr(win32con, "VK_MEDIA_PREV_TRACK", 0xB1),
            "Volume Up": win32con.VK_VOLUME_UP,
            "Volume Down": win32con.VK_VOLUME_DOWN,
            "Media Mute": win32con.VK_VOLUME_MUTE,
        }
        vk = vk_map.get(action)
        if vk:
            token_map = {
                getattr(win32con, "VK_MEDIA_PLAY_PAUSE", 0xB3): "VK_MEDIA_PLAY_PAUSE",
                getattr(win32con, "VK_MEDIA_STOP", 0xB2): "VK_MEDIA_STOP",
                getattr(win32con, "VK_MEDIA_NEXT_TRACK", 0xB0): "VK_MEDIA_NEXT_TRACK",
                getattr(win32con, "VK_MEDIA_PREV_TRACK", 0xB1): "VK_MEDIA_PREV_TRACK",
                win32con.VK_VOLUME_UP: "VK_VOLUME_UP",
                win32con.VK_VOLUME_DOWN: "VK_VOLUME_DOWN",
                win32con.VK_VOLUME_MUTE: "VK_VOLUME_MUTE",
            }
            self._tap_os_tokens("media_action", token_map[vk])

    def _apply_shared_joystick_mapping(self, inputData):
        left_mode = CONFIG.get_mapping_setting_scoped("l_joystick", "Default", self._in_app_gyro_mapping_scope())
        right_mode = CONFIG.get_mapping_setting_scoped("r_joystick", "Default", self._in_app_gyro_mapping_scope())
        original_left = inputData.left_stick
        original_right = inputData.right_stick
        output_left = original_left
        output_right = original_right
        process_left = not self.is_joycon_right()
        process_right = not self.is_joycon_left()
        is_dual_stick_controller = not self.is_joycon()

        def rotate_stick_for_mapping(key, stick):
            if getattr(self, "hold_mode", "Vertical") != "Horizontal":
                return stick
            x, y = stick
            if key == "l_joystick" and self.is_joycon_left():
                return (-y, x)
            if key == "r_joystick" and self.is_joycon_right():
                return (y, -x)
            return stick

        def consume_stick(key, mode, stick):
            mapped_stick = rotate_stick_for_mapping(key, stick)
            if mode != "Mouse" and hasattr(self, "joystick_mouse_vectors"):
                self.joystick_mouse_vectors.pop(key, None)
                self._update_joystick_mouse_target()
            if mode == "Mouse":
                self._apply_joystick_mouse(key, mapped_stick)
                self._apply_joystick_tokens(key, [], {}, inputData, center_reset=True)
                return True
            if mode == "Scroll Wheel":
                self._apply_joystick_scroll_wheel(key, mapped_stick)
                self._apply_joystick_tokens(key, [], {}, inputData, center_reset=True)
                return True
            deadzone = self._joystick_deadzone(key)
            directions, input_state = self._stick_sector_state(mapped_stick, deadzone)
            magnitude = math.sqrt(mapped_stick[0] * mapped_stick[0] + mapped_stick[1] * mapped_stick[1])
            hold_tokens, tap_tokens = self._joystick_direction_tokens(key, directions) if mode in ("WASD", "KB Arrow Keys", "Custom") else ([], {})
            self._apply_joystick_tokens(
                key,
                hold_tokens,
                tap_tokens,
                inputData,
                active_directions=directions,
                input_state=input_state,
                center_reset=magnitude < deadzone,
            )
            return mode in ("WASD", "KB Arrow Keys", "Custom")

        active_modes = {
            "l_joystick": left_mode if process_left else None,
            "r_joystick": right_mode if process_right else None,
        }
        if not hasattr(self, "joystick_mapping_active_modes"):
            self.joystick_mapping_active_modes = {}
        for key, mode in active_modes.items():
            if self.joystick_mapping_active_modes.get(key) != mode:
                self._clear_joystick_input_state(key)
                self.joystick_mapping_active_modes[key] = mode

        if process_left and left_mode == "R Joystick":
            if not is_dual_stick_controller:
                output_left = (0.0, 0.0)
                output_right = original_left
                inputData.custom_joystick_mapping = {"source": "left", "target": "right", "stick": original_left}
            self._apply_joystick_tokens("l_joystick", [], {}, inputData, center_reset=True)
        elif process_left and left_mode == "L Joystick":
            if not is_dual_stick_controller:
                inputData.custom_joystick_mapping = {"source": "left", "target": "left", "stick": original_left}
            self._apply_joystick_tokens("l_joystick", [], {}, inputData, center_reset=True)
        elif process_left and consume_stick("l_joystick", left_mode, original_left):
            output_left = (0.0, 0.0)
        else:
            self._apply_joystick_tokens("l_joystick", [], {}, inputData, center_reset=True)

        if process_right and right_mode == "L Joystick":
            if not is_dual_stick_controller:
                output_right = (0.0, 0.0)
                output_left = original_right
                inputData.custom_joystick_mapping = {"source": "right", "target": "left", "stick": original_right}
            self._apply_joystick_tokens("r_joystick", [], {}, inputData, center_reset=True)
        elif process_right and right_mode == "R Joystick":
            if not is_dual_stick_controller:
                inputData.custom_joystick_mapping = {"source": "right", "target": "right", "stick": original_right}
            self._apply_joystick_tokens("r_joystick", [], {}, inputData, center_reset=True)
        elif process_right and consume_stick("r_joystick", right_mode, original_right):
            output_right = (0.0, 0.0)
        else:
            self._apply_joystick_tokens("r_joystick", [], {}, inputData, center_reset=True)

        if process_left and left_mode == "L Joystick":
            output_left = original_left
        if process_right and right_mode == "R Joystick":
            output_right = original_right

        inputData.left_stick = output_left
        inputData.right_stick = output_right

    def _trigger_custom_os_key(self, k, is_down, source_id=None):
        if k.startswith("VK_"):
            suffix = source_id if source_id is not None else f"direct:{k}"
            owner = f"{self._keyboard_source_prefix}:{suffix}"
            keyboard_output.key_event(k, is_down, owner)
        elif k.startswith("MB_"):
            btn = k[3:]
            try:
                button_index = {1: 0, 2: 2, 3: 1, 4: 3, 5: 4}.get(int(btn), -1)
            except ValueError:
                return
            if 0 <= button_index <= 4:
                source = source_id if source_id is not None else f"direct:{k}"
                self._mouse_button_event(button_index, is_down, source)

    @staticmethod
    def _win32_mouse_button_args(button_index, down):
        if button_index == 0:
            return (win32con.MOUSEEVENTF_LEFTDOWN if down else win32con.MOUSEEVENTF_LEFTUP, 0)
        if button_index == 1:
            return (win32con.MOUSEEVENTF_RIGHTDOWN if down else win32con.MOUSEEVENTF_RIGHTUP, 0)
        if button_index == 2:
            return (win32con.MOUSEEVENTF_MIDDLEDOWN if down else win32con.MOUSEEVENTF_MIDDLEUP, 0)
        if button_index in (3, 4):
            return (0x0080 if down else 0x0100, 1 if button_index == 3 else 2)
        return (0, 0)

    def _mouse_button_event(self, button_index, down, source_id):
        """Submit one owned mouse-button transition through this controller's sink."""
        with self._raw_mouse_lock:
            return self._mouse_button_event_locked(button_index, down, source_id)

    def _mouse_button_event_locked(self, button_index, down, source_id):
        if (raw_input_mouse.requested_mode() == "Raw Input"
                and self._raw_mouse is None):
            self._sync_raw_input_device()
        raw_mouse = self._raw_mouse
        if raw_mouse is not None:
            owners = self._raw_mouse_button_owners.setdefault(button_index, set())
            was_down = bool(owners)
            if down:
                owners.add(str(source_id))
            else:
                owners.discard(str(source_id))
                if not owners:
                    self._raw_mouse_button_owners.pop(button_index, None)
            now_down = bool(self._raw_mouse_button_owners.get(button_index))
            if was_down == now_down:
                return True
            return bool(raw_mouse.report_button(button_index, now_down))

        owners = self._standard_mouse_button_owners.setdefault(button_index, set())
        was_down = bool(owners)
        if down:
            owners.add(str(source_id))
        else:
            owners.discard(str(source_id))
            if not owners:
                self._standard_mouse_button_owners.pop(button_index, None)
        now_down = bool(self._standard_mouse_button_owners.get(button_index))
        if was_down == now_down:
            return True
        flags, mouse_data = self._win32_mouse_button_args(button_index, now_down)
        if flags:
            win32api.mouse_event(flags, 0, 0, mouse_data, 0)
            return True
        return False

    def _emit_mouse_scroll(self, value, horizontal=False):
        with self._raw_mouse_lock:
            return self._emit_mouse_scroll_locked(value, horizontal)

    def _emit_mouse_scroll_locked(self, value, horizontal=False):
        if (raw_input_mouse.requested_mode() == "Raw Input"
                and self._raw_mouse is None):
            self._sync_raw_input_device()
        if self._raw_mouse is not None:
            return bool(self._raw_mouse.report_scroll(value, horizontal))
        flag = getattr(win32con, "MOUSEEVENTF_HWHEEL", 0x01000) if horizontal else win32con.MOUSEEVENTF_WHEEL
        win32api.mouse_event(flag, 0, 0, int(value), 0)
        return True

    def _sync_raw_input_device(self):
        """Create or destroy this controller's dedicated Raw Input virtual mouse.

        Mouse output is a Profile-wide preference managed by WinUHid Manager, so
        engaging a Mode Shift layer never re-enumerates the HID device mid-game.

        Cheap to call every loop iteration - it returns immediately unless the config
        generation moved, mirroring the _get_ir_sensor_snapshot caching pattern.
        """
        with self._raw_mouse_lock:
            generation = int(getattr(CONFIG, "settings_generation", 0))
            if generation == self._raw_mouse_generation:
                return
            self._raw_mouse_generation = generation

            wanted_key = None
            # disconnect() releases the device after joining this thread, but the join
            # has a timeout - never re-acquire once teardown has begun.
            if (getattr(self, "interp_running", False)
                    and raw_input_mouse.requested_mode() == "Raw Input"
                    and raw_input_mouse.available()):
                wanted_key = self._mouse_device_key

            if wanted_key == self._raw_mouse_key:
                return

            if wanted_key is not None:
                self._release_standard_mouse_buttons()
            self._release_raw_input_device()
            if wanted_key is not None:
                mouse = raw_input_mouse.acquire(wanted_key)
                if mouse is not None:
                    self._raw_mouse = mouse
                    self._raw_mouse_key = wanted_key

    def _release_raw_input_device(self):
        """Release this controller's dedicated virtual mouse and held buttons."""
        with self._raw_mouse_lock:
            device_key = self._raw_mouse_key
            mouse = self._raw_mouse
            if mouse is not None:
                for button_index, owners in list(self._raw_mouse_button_owners.items()):
                    if owners:
                        mouse.report_button(button_index, False)
            self._raw_mouse_button_owners.clear()
            self._raw_mouse_buttons = (False, False, False)
            self._raw_mouse = None
            self._raw_mouse_key = None
            self._raw_mouse_generation = -1
            if device_key is not None:
                raw_input_mouse.release(device_key)

    def _release_standard_mouse_buttons(self):
        for button_index, owners in list(self._standard_mouse_button_owners.items()):
            if not owners:
                continue
            flags, mouse_data = self._win32_mouse_button_args(button_index, False)
            if flags:
                win32api.mouse_event(flags, 0, 0, mouse_data, 0)
        self._standard_mouse_button_owners.clear()

    def _wake_interpolation_output(self):
        """Wake this controller's output worker, or the merged pair owner."""
        owner = getattr(self, "_merged_mouse_output_owner", self)
        owner._interp_wake_event.set()

    def _request_interpolation_reset(self):
        """Ask the interpolation worker to clear its private accumulator state."""
        self._interp_reset_event.set()
        self._interp_wake_event.set()

    def _interpolation_thread_loop(self):
        last_time = time.perf_counter()
        timer_acquired = False
        while self.interp_running:
            if self._interp_reset_event.is_set():
                # Clear before resetting so a concurrent request made during the
                # assignments remains set for the following iteration.
                self._interp_reset_event.clear()
                self.current_vx = 0.0
                self.current_vy = 0.0
                self.interp_residual_x = 0.0
                self.interp_residual_y = 0.0
            # Device enumeration follows connection/Profile state, not mouse
            # activity or power-saving mode: every connected controller gets one.
            self._sync_raw_input_device()
            if power_saving.is_full():
                if timer_acquired:
                    timer_resolution.release()
                    timer_acquired = False
                last_time = time.perf_counter()
                self._interp_wake_event.wait()
                self._interp_wake_event.clear()
                continue
            self._power_saving_resync_raw_mouse = False
            (gyro_output_active, other_mouse_active,
             gyro_vx, gyro_vy, other_vx, other_vy,
             output_raw_mouse) = _collect_interpolation_sources(self)
            if self.client and self.client.is_connected and (gyro_output_active or other_mouse_active):
                if not timer_acquired:
                    timer_acquired = timer_resolution.acquire()
                self._interp_wake_event.clear()
                if getattr(self, 'is_calibrating', False) or getattr(self, 'is_joystick_calibrating', False):
                    self.current_vx = 0.0
                    self.current_vy = 0.0
                else:
                    self.current_vx = gyro_vx + other_vx
                    self.current_vy = gyro_vy + other_vy

                now = time.perf_counter()
                dt = now - last_time
                last_time = now
                
                if dt > 0.05: dt = 0.015 

                time_scale = dt / 0.001
                step_x = self.current_vx * time_scale
                step_y = self.current_vy * time_scale

                total_dx = step_x + self.interp_residual_x
                total_dy = step_y + self.interp_residual_y

                move_x = int(total_dx)
                move_y = int(total_dy)

                if gyro_output_active:
                    self._in_app_emitted_mouse_x = getattr(
                        self, "_in_app_emitted_mouse_x", 0) + move_x
                    self._in_app_emitted_mouse_y = getattr(
                        self, "_in_app_emitted_mouse_y", 0) + move_y

                self.interp_residual_x = total_dx - move_x
                self.interp_residual_y = total_dy - move_y

                if move_x != 0 or move_y != 0:
                    # In Raw Input mode the whole combined delta goes through the
                    # virtual HID mouse, gyro contribution included: interp_residual_x/y
                    # is a single accumulator, and splitting it across two output sinks
                    # would produce jitter. Both paths drive the same system cursor.
                    raw_mouse = output_raw_mouse
                    if raw_mouse is not None:
                        raw_mouse.report_motion(move_x, move_y)
                    else:
                        win32api.mouse_event(win32con.MOUSEEVENTF_MOVE, move_x, move_y, 0, 0)
            else:
                if timer_acquired:
                    timer_resolution.release()
                    timer_acquired = False
                # Runtime ownership of the combined accumulator stays in this
                # worker. Clear it only when every mouse producer is inactive.
                self.current_vx = 0.0
                self.current_vy = 0.0
                self.interp_residual_x = 0.0
                self.interp_residual_y = 0.0
                last_time = time.perf_counter()
                self._interp_wake_event.wait(0.25)
                self._interp_wake_event.clear()
                continue

            time.sleep(0.001)
        if timer_acquired:
            timer_resolution.release()

    ### Info Helpers ###

    def is_joycon_right(self):
        return self.controller_info.product_id == JOYCON2_RIGHT_PID

    def is_joycon_left(self):
        return self.controller_info.product_id == JOYCON2_LEFT_PID
    
    def is_joycon(self):
        return self.is_joycon_left() or self.is_joycon_right()
    
    def is_m12_pro(self):
        """Mobapad M12 Pro half (still reports as a Joy-Con 2 left/right by PID)."""
        return bool(getattr(self, "is_m12", False))

    def is_pro_controller(self):
        return self.controller_info.product_id in (PRO_CONTROLLER2_PID, PRO_CONTROLLER_PID, NSO_GAMECUBE_CONTROLLER_PID)

    def has_second_stick(self):
        return self.controller_info.product_id in [PRO_CONTROLLER2_PID, PRO_CONTROLLER_PID, NSO_GAMECUBE_CONTROLLER_PID]
