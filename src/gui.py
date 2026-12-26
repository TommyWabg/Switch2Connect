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

import sys
import os

# The Ko-fi popup runs as a child of this same executable. Dispatching here,
# before the heavy imports below, keeps the child from loading the controller
# stack, numpy, pystray and PIL - none of which it uses. Measured on a warm
# cache: ~650 ms of process start-up down to ~320 ms.
if __name__ == "__main__" and "--show-kofi" in sys.argv:
    from kofi_webview import main as _kofi_main
    _kofi_main(sys.argv[1:])
    sys.exit(0)

# The interface is drawn by Qt (src/modern_ui). app_start loads this file again as the
# module "gui" with tkinter replaced, so nothing below runs twice. --old-ui skips it.
if __name__ == "__main__":
    import app_start
    if app_start.wanted(sys.argv[1:]):
        app_start.run()
        sys.exit(0)

import queue
import time
import json
import webbrowser
import threading
import weakref
import tkinter as tk
from tkinter import filedialog, ttk
import tkinter.font as tkFont
import yaml
import logging
import asyncio
import os
import re
import ctypes
import uuid
from controller import Controller, INPUT_REPORT_UUID, COMMAND_RESPONSE_UUID, NSO_GAMECUBE_CONTROLLER_PID, PRO_CONTROLLER2_PID, CONTROLER_NAMES, controller_calibration_keys, normalize_calibration_key
from discoverer import (
    start_discoverer,
    set_shutting_down,
    set_suspending,
    emergency_cleanup,
    request_wired_rescan,
    set_wired_auto_scan_enabled,
)
from config import get_resource, CONFIG, WINUHID_EMU_MODES, BACK_BUTTON_OPTIONS, JOYSTICK_OPTIONS, SWITCH_BUTTONS, get_driver_path, GYRO_LOCK_TOKEN, GYRO_LOCK_LABEL, MODE_SHIFT_TOKEN, MODE_SHIFT_LABEL, IN_APP_GYRO_TOKEN, IN_APP_GYRO_LABEL, GYRO_ALWAYS_ACTIVE_KEY, _YamlLoader, _YamlDumper, SWITCH_INPUT_DAMPENING_OPTIONS, MOUSE_CLICK_BACK_BUTTON_TOKENS, TRACKPAD_CLICK_MODE_BASE, TRACKPAD_CLICK_MODE_BY_BASE, back_button_label, normalize_dampening_inputs, packaged_winuhid_available, refresh_packaged_winuhid_capability, confirm_packaged_winuhid_capability
from cemuhook_udp import cemuhook_server
from virtual_controller import VirtualController
from discoverer import split_controller, merge_controllers, VIRTUAL_CONTROLLERS
from utils import set_startup, disable_power_throttling
import utils
import keyboard_output
import raw_input_mouse
from gyro import GYRO_PHASE0_RECORDER
from mag_tester import export_recorded_file, mag_tester_build_enabled
import pystray
from pystray import MenuItem as item
from PIL import Image, ImageTk
import win32gui
import win32con
from ctypes import wintypes
from driver_install_helper import (
    HIDHIDE_HEALTHY,
    HIDHIDE_PARTIAL,
    HIDHIDE_UNKNOWN,
    USBIP_HEALTHY,
    USBIP_PARTIAL,
    USBIP_UNKNOWN,
    VIGEMBUS_ABSENT,
    VIGEMBUS_HEALTHY,
    VIGEMBUS_PARTIAL,
    VIGEMBUS_UNKNOWN,
    WINUHID_ABSENT,
    WINUHID_HEALTHY,
    WINUHID_PARTIAL,
    WINUHID_UNKNOWN,
    invalidate_driver_status_cache,
    get_hidhide_status,
    get_usbip_status,
    get_winuhid_status,
    get_vigembus_status,
)

print("Switch 2 Connect  Copyright (C) 2026  TommyWabg")
print("This program comes with ABSOLUTELY NO WARRANTY; for details type `show w'.")
print("This is free software, and you are welcome to redistribute it")
print("under certain conditions; type `show c' for details.")

APP_VERSION = "v4.2"
MAG_TESTER_BUILD_ENABLED = mag_tester_build_enabled()

def _set_current_thread_priority(level):
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(level))
    except Exception:
        pass

def _get_current_thread_priority():
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            priority = int(kernel32.GetThreadPriority(kernel32.GetCurrentThread()))
            return None if priority == 0x7FFFFFFF else priority
    except Exception:
        pass
    return None

class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, value):
        parsed = uuid.UUID(str(value).strip("{}"))
        return cls.from_buffer_copy(parsed.bytes_le)


class DEV_BROADCAST_HDR(ctypes.Structure):
    _fields_ = [
        ("dbch_size", wintypes.DWORD),
        ("dbch_devicetype", wintypes.DWORD),
        ("dbch_reserved", wintypes.DWORD),
    ]


class DEV_BROADCAST_DEVICEINTERFACE_W(ctypes.Structure):
    _fields_ = [
        ("dbcc_size", wintypes.DWORD),
        ("dbcc_devicetype", wintypes.DWORD),
        ("dbcc_reserved", wintypes.DWORD),
        ("dbcc_classguid", GUID),
        ("dbcc_name", wintypes.WCHAR * 1),
    ]

# Explicitly set types for Win32 API to ensure compatibility
ctypes.windll.shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
ctypes.windll.shell32.ShellExecuteExW.restype = wintypes.BOOL

ctypes.windll.kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
ctypes.windll.kernel32.WaitForSingleObject.restype = wintypes.DWORD

ctypes.windll.kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
ctypes.windll.kernel32.GetExitCodeProcess.restype = wintypes.BOOL

ctypes.windll.user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
ctypes.windll.user32.GetWindowPlacement.restype = wintypes.BOOL
ctypes.windll.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
ctypes.windll.user32.GetAncestor.restype = wintypes.HWND
ctypes.windll.user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
ctypes.windll.user32.GetWindowRect.restype = wintypes.BOOL
ctypes.windll.user32.IsIconic.argtypes = [wintypes.HWND]
ctypes.windll.user32.IsIconic.restype = wintypes.BOOL
ctypes.windll.user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
ctypes.windll.user32.SetWindowPos.restype = wintypes.BOOL
ctypes.windll.user32.RegisterDeviceNotificationW.argtypes = [
    wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
]
ctypes.windll.user32.RegisterDeviceNotificationW.restype = wintypes.HANDLE
ctypes.windll.user32.UnregisterDeviceNotification.argtypes = [wintypes.HANDLE]
ctypes.windll.user32.UnregisterDeviceNotification.restype = wintypes.BOOL

ctypes.windll.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
ctypes.windll.kernel32.CloseHandle.restype = wintypes.BOOL

SEE_MASK_NOCLOSEPROCESS = 0x00000040
WAIT_TIMEOUT = 0x00000102
WAIT_OBJECT_0 = 0x00000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

ctypes.windll.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
ctypes.windll.kernel32.OpenProcess.restype = wintypes.HANDLE

ctypes.windll.kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
ctypes.windll.kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

ctypes.windll.user32.GetForegroundWindow.argtypes = []
ctypes.windll.user32.GetForegroundWindow.restype = wintypes.HWND

def normalize_app_path(path):
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.abspath(os.path.normpath(path)))
    except Exception:
        return os.path.normcase(os.path.normpath(path))

def get_exe_display_name(path):
    if not path:
        return "Choose App"
    try:
        import win32api
        info = win32api.GetFileVersionInfo(path, "\\")
        lang, codepage = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")[0]
        for key in ("FileDescription", "ProductName"):
            value = win32api.GetFileVersionInfo(path, f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\{key}")
            if value:
                return str(value)
    except Exception:
        pass
    return os.path.splitext(os.path.basename(path))[0] or "Choose App"

def check_driver_registry():
    return bool(get_winuhid_status(use_cache=True).registry_exists)

def check_driver_pnputil():
    return bool(get_winuhid_status(use_cache=True).present_instances)

def is_driver_installed():
    return get_winuhid_status(use_cache=True).installed


def verify_winuhid_runtime(attempts=10, delay_seconds=0.5):
    """Create, submit one neutral report to, and destroy a temporary WinUHid pad."""
    import winuhid_client
    for attempt in range(max(1, attempts)):
        pad = None
        try:
            pad = winuhid_client.VX360Gamepad()
            if getattr(pad, "device", None) and pad.update() is not False:
                return True
        except Exception as exc:
            logger.debug("WinUHid runtime smoke test attempt %d failed: %s", attempt + 1, exc)
        finally:
            if pad is not None:
                try:
                    pad.close()
                except Exception:
                    pass
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    logger.error("WinUHid runtime smoke test failed after %d attempts", attempts)
    return False

def hidhide_service_state():
    """HidHide service registration: True / False / None (undeterminable).

    Never raises. None must not be persisted as "not installed" - a registry key
    that exists but cannot be read would otherwise write a wrong answer into
    config.yaml that survives restarts.
    """
    try:
        import hidhide
        return hidhide.service_state()
    except Exception as exc:
        logger.debug("HidHide state could not be read: %s", exc)
        return None


def removal_verified(status, runtime_probe):
    """True when a driver can be considered gone.

    Normally every layer must read absent. When the layers cannot be read at all
    (older pnputil), fall back to the runtime probe: if a client can no longer be
    created, the driver is effectively removed.
    """
    if status.absent:
        return True
    if status.unknown:
        return not runtime_probe(attempts=2)
    return False


def check_vigembus_registry():
    status = get_vigembus_status(use_cache=True)
    return bool(status.service_exists) or bool(status.msi_entries)

def check_vigembus_pnputil():
    status = get_vigembus_status(use_cache=True)
    return bool(status.bound_instances and status.driver_packages)

def is_vigembus_installed():
    return get_vigembus_status(use_cache=True).installed


def verify_vigembus_runtime(attempts=10, delay_seconds=0.5):
    for attempt in range(max(1, attempts)):
        bus = None
        try:
            from virtual_controller import get_vigem
            vigem = get_vigem()
            bus = vigem.win.virtual_gamepad.VBus()
            return True
        except Exception as exc:
            logger.debug("ViGEmBus runtime smoke test attempt %d failed: %s", attempt + 1, exc)
        finally:
            if bus is not None:
                try:
                    del bus
                except Exception:
                    pass
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    return False


def verify_vigembus_ready(attempts=12, delay_seconds=0.5):
    """Wait for both PnP/service health and an actual client connection.

    When the PnP layers cannot be determined (pnputil without /properties), the
    runtime connection alone decides - it is what the app actually depends on.
    """
    for attempt in range(max(1, attempts)):
        invalidate_driver_status_cache("vigembus")
        status = get_vigembus_status()
        if (status.installed or status.unknown) and verify_vigembus_runtime(attempts=1):
            return True
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    return False

# Wired pads the USB watcher can adopt, mirrored here so the WM_DEVICECHANGE filter
# stays in sync without importing usb_hid_controller (and hidapi) at GUI import time.
try:
    from usb_hid_controller import WIRED_USB_PIDS as WIRED_USB_DEVICE_PIDS
except Exception:
    WIRED_USB_DEVICE_PIDS = (0x2069, 0x2073)


def wired_controller_label(product_ids, sentence=False):
    """Name the wired pad(s) currently connected, for UI text.

    Every wired string used to be hardcoded to "Pro Controller 2", so plugging in a
    GameCube controller produced buttons and prompts naming the wrong device. Names
    come from CONTROLER_NAMES so wired text matches what the rest of the app calls
    the same pad.

    ``sentence`` returns a subject phrase to open a sentence with ("A wired NSO
    GameCube Controller"), rather than the bare button label.
    """
    ids = [pid for pid in dict.fromkeys(product_ids or ()) if pid in CONTROLER_NAMES]
    if len(ids) > 1:
        # Mixed set (e.g. a Pro Controller 2 and a GameCube pad): naming one of them
        # would be wrong, so stay generic rather than pick a winner.
        return "Wired controllers were" if sentence else "Wired Controllers"
    if not ids:
        return "A wired controller was" if sentence else "Wired Controller"
    name = CONTROLER_NAMES[ids[0]]
    if sentence:
        return f"{'An' if name[0] in 'AEIOU' else 'A'} wired {name} was"
    return f"Wired {name}"


# No WinUSB status helper lives here any more. Nintendo's pads advertise the
# MS_COMP_WINUSB compatible id, so Windows binds its own inbox winusb.inf with no
# user action. The USB transport layer uses it automatically when available and
# falls back to HID without exposing a manual route selector. Input always remains
# on the HID interface. usb_hid_controller.winusb_binding_state() remains as the
# single implementation used for connection diagnostics.

logger = logging.getLogger(__name__)
logger.info(
    "GUI executable=%s frozen=%s",
    sys.executable, bool(getattr(sys, "frozen", False)))

try:
    # Break out of Windows terminal DPI virtualization cache to get TRUE physical resolution
    ctypes.windll.shcore.SetProcessDpiAwareness(2) # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

try:
    import tkinter as tk
    temp_root = tk.Tk()
    temp_root.withdraw()
    screen_height = temp_root.winfo_screenheight()
    temp_root.destroy()
except Exception:
    screen_height = 1440

# Baseline is 1440p physical height.
resolution_ratio = 1.0
window_resolution_ratio = 1.0
scaling_factor = 1.0
ui_dpi = 120
ui_dpi_scale = 1.25
controller_frame_size = 200
battery_height = 40
player_row_height = 40
player_led_width = 60
player_led_height = 8
BASE_WINDOW_WIDTH = 1270
BASE_WINDOW_HEIGHT = 1270

def _scaled_px(base_value, minimum=1, scale=None):
    if scale is None:
        scale = scaling_factor
    return max(minimum, int(base_value * scale))

def _normalized_user_ui_scale(value=None):
    """Return the persisted in-app scale on the slider's 0.1 grid."""
    if value is None:
        value = getattr(CONFIG, "ui_scale", 1.0)
    try:
        value = round(float(value) * 10.0) / 10.0
    except (TypeError, ValueError):
        value = 1.0
    return min(2.0, max(1.0, value))

def _monitor_content_ratio(current_screen_height, user_scale=1.0):
    """Resolution-only UI ratio anchored at the proven 1440p layout."""
    try:
        height = max(1, int(current_screen_height))
        scale = float(user_scale)
    except (TypeError, ValueError):
        height, scale = 1440, 1.0
    return (height / 1440.0) * scale

def _get_window_non_client_height():
    caption_height = ctypes.windll.user32.GetSystemMetrics(4)   # SM_CYCAPTION
    frame_height = ctypes.windll.user32.GetSystemMetrics(33)    # SM_CYFRAME
    padded_border = ctypes.windll.user32.GetSystemMetrics(92)   # SM_CXPADDEDBORDER
    return caption_height + (2 * frame_height) + (2 * padded_border)

class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _monitor_metrics(monitor):
    """Return physical monitor/work-area metrics for an HMONITOR."""
    if not monitor:
        return None
    try:
        get_monitor_info = ctypes.windll.user32.GetMonitorInfoW
        get_monitor_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        get_monitor_info.restype = wintypes.BOOL
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if not get_monitor_info(ctypes.c_void_p(int(monitor)), ctypes.byref(info)):
            return None
        return {
            "handle": int(monitor),
            "left": int(info.rcMonitor.left),
            "top": int(info.rcMonitor.top),
            "right": int(info.rcMonitor.right),
            "bottom": int(info.rcMonitor.bottom),
            "width": int(info.rcMonitor.right - info.rcMonitor.left),
            "height": int(info.rcMonitor.bottom - info.rcMonitor.top),
            "work_left": int(info.rcWork.left),
            "work_top": int(info.rcWork.top),
            "work_right": int(info.rcWork.right),
            "work_bottom": int(info.rcWork.bottom),
            "work_width": int(info.rcWork.right - info.rcWork.left),
            "work_height": int(info.rcWork.bottom - info.rcWork.top),
        }
    except Exception:
        return None


def _monitor_metrics_from_point(x, y):
    """Return the nearest display for a physical screen coordinate."""
    try:
        user32 = ctypes.windll.user32
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        monitor = user32.MonitorFromPoint(
            wintypes.POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
        return _monitor_metrics(monitor)
    except Exception:
        return None


def _monitor_metrics_from_window(hwnd):
    """Return the display containing most of a top-level window."""
    try:
        user32 = ctypes.windll.user32
        user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        monitor = user32.MonitorFromWindow(
            ctypes.c_void_p(int(hwnd)), 2)  # MONITOR_DEFAULTTONEAREST
        return _monitor_metrics(monitor)
    except Exception:
        return None


def _monitor_work_signature(monitor):
    if not monitor:
        return None
    return (
        monitor["width"], monitor["height"],
        monitor["work_left"], monitor["work_top"],
        monitor["work_right"], monitor["work_bottom"],
    )


def _top_level_hwnd(widget):
    """Return Tk's actual outer/root HWND, including title bar and borders."""
    try:
        raw_hwnd = int(widget.winfo_id())
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
        user32.GetAncestor.restype = ctypes.c_void_p
        outer_hwnd = user32.GetAncestor(
            ctypes.c_void_p(raw_hwnd), 2)  # GA_ROOT
        return int(outer_hwnd or raw_hwnd)
    except Exception:
        return None


def _get_window_dpi(hwnd):
    """Return a top-level window's live DPI without affecting UI scaling."""
    try:
        get_dpi = getattr(ctypes.windll.user32, "GetDpiForWindow", None)
        if get_dpi and hwnd:
            get_dpi.argtypes = [wintypes.HWND]
            get_dpi.restype = wintypes.UINT
            dpi = int(get_dpi(wintypes.HWND(int(hwnd))))
            return dpi if dpi > 0 else None
    except Exception:
        pass
    return None


def _fit_window_to_work_area(monitor, desired_client_width,
                             desired_client_height, hwnd=None, x=None, y=None):
    """Fit a decorated main window inside rcWork without changing its width rule."""
    desired_client_width = max(1, int(desired_client_width))
    desired_client_height = max(1, int(desired_client_height))
    non_client_width = 0
    non_client_height = 0
    try:
        if hwnd:
            outer = win32gui.GetWindowRect(int(hwnd))
            client = win32gui.GetClientRect(int(hwnd))
            non_client_width = max(
                0, (outer[2] - outer[0]) - (client[2] - client[0]))
            non_client_height = max(
                0, (outer[3] - outer[1]) - (client[3] - client[1]))
        else:
            user32 = ctypes.windll.user32
            non_client_width = 2 * (
                user32.GetSystemMetrics(32) + user32.GetSystemMetrics(92))
            non_client_height = _get_window_non_client_height()
    except Exception:
        non_client_width = 0
        non_client_height = 0

    if monitor:
        max_client_height = max(
            1, int(monitor["work_height"]) - non_client_height)
        client_height = min(desired_client_height, max_client_height)
    else:
        client_height = desired_client_height

    outer_width = desired_client_width + non_client_width
    outer_height = client_height + non_client_height
    target_x = int(x if x is not None else (monitor["work_left"] if monitor else 0))
    target_y = int(y if y is not None else (monitor["work_top"] if monitor else 0))
    if monitor:
        if outer_width <= monitor["work_width"]:
            target_x = min(
                max(target_x, monitor["work_left"]),
                monitor["work_right"] - outer_width)
        target_y = min(
            max(target_y, monitor["work_top"]),
            monitor["work_bottom"] - outer_height)

    return {
        "client_width": desired_client_width,
        "client_height": client_height,
        "outer_width": outer_width,
        "outer_height": outer_height,
        "x": target_x,
        "y": target_y,
    }


def _get_current_dpi_scale():
    try:
        get_dpi = getattr(ctypes.windll.user32, "GetDpiForSystem", None)
        if get_dpi:
            dpi = int(get_dpi())
            if dpi > 0:
                return dpi, dpi / 96.0
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hdc = user32.GetDC(0)
        if hdc:
            try:
                dpi = int(gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
                if dpi > 0:
                    return dpi, dpi / 96.0
            finally:
                user32.ReleaseDC(0, hdc)
    except Exception:
        pass
    return 120, 1.25

def refresh_ui_scaling(current_screen_height=None, current_work_height=None):
    global screen_height, resolution_ratio, window_resolution_ratio, scaling_factor
    global ui_dpi, ui_dpi_scale
    global controller_frame_size, battery_height, player_row_height
    global player_led_width, player_led_height

    if current_screen_height:
        screen_height = current_screen_height

    ui_scale = _normalized_user_ui_scale()
    CONFIG.ui_scale = ui_scale
    ui_dpi, ui_dpi_scale = _get_current_dpi_scale()
    # Content size depends only on physical display resolution and the in-app
    # slider. rcWork/taskbar height is handled by the window fit + scroll
    # viewport and must never make widgets smaller. This removes the old
    # discontinuity where exactly 1440p used a different formula.
    resolution_ratio = _monitor_content_ratio(screen_height, ui_scale)
    # The monitor ratio owns window height. The in-app scale is applied only
    # to width at the geometry call sites below.
    window_resolution_ratio = screen_height / 1440.0
    scaling_factor = 1.2 * resolution_ratio
    controller_frame_size = _scaled_px(200)
    battery_height = _scaled_px(40)
    player_row_height = _scaled_px(40)
    player_led_width = _scaled_px(60)
    player_led_height = _scaled_px(8)

refresh_ui_scaling()

def scale_font(font_tuple):
    if not font_tuple:
        return font_tuple
    if isinstance(font_tuple, tuple) and len(font_tuple) >= 2:
        family, size = font_tuple[0], font_tuple[1]
        weight = font_tuple[2] if len(font_tuple) > 2 else ""
        # Convert Tkinter points to physical pixels (1 point = 96/72 pixels)
        base_pixel_size = size * (96.0 / 72.0)
        scaled_pixel_size = max(8, int(base_pixel_size * scaling_factor))
        
        # Negative size tells Tkinter to use exact physical pixels, preventing DPI double-scaling
        return (family, -scaled_pixel_size, weight)
    return font_tuple


# Keyboard modifier tokens that keep their bare name on screen (no "KB" prefix), so a
# combo reads e.g. "CONTROL+KBC" rather than "KBCONTROL+KBC".
_INPUT_MODIFIER_TOKENS = {
    "VK_CONTROL", "VK_CONTROL_L", "VK_CONTROL_R", "VK_LCONTROL", "VK_RCONTROL",
    "VK_SHIFT", "VK_SHIFT_L", "VK_SHIFT_R", "VK_LSHIFT", "VK_RSHIFT",
    "VK_MENU", "VK_ALT", "VK_ALT_L", "VK_ALT_R", "VK_LMENU", "VK_RMENU",
    "VK_WIN", "VK_LWIN", "VK_RWIN", "VK_WIN_L", "VK_WIN_R",
}


def format_input_display(text):
    """Human-readable form of a recorded Custom input token string. Mouse buttons are
    shown as M1/M2/M3 (left/right/middle), keyboard keys as KB<key> (e.g. KB1, KBA),
    keyboard modifiers keep their bare name (CONTROL, SHIFT, ...), and controller buttons
    keep their bare name. The stored config value still uses the raw MB_/VK_/BTN_ tokens;
    this only affects what the recorder entry displays."""
    parts = []
    for token in text.split("+"):
        if token in _INPUT_MODIFIER_TOKENS:
            parts.append(token[3:])          # strip "VK_", keep modifier name as-is
        elif token.startswith("VK_"):
            parts.append("KB" + token[3:])
        elif token.startswith("MB_"):
            parts.append({"MB_1": "M1", "MB_2": "M3", "MB_3": "M2"}.get(token, "M" + token[3:]))
        elif token.startswith("BTN_"):
            parts.append(token[4:])
        else:
            parts.append(TRACKPAD_CLICK_MODE_BASE.get(token, token))
    return "+".join(parts)


MOUSE_CLICK_CUSTOM_TOKENS = {v: k for k, v in MOUSE_CLICK_BACK_BUTTON_TOKENS.items()}


def parse_mouse_click_mapping(value):
    if not isinstance(value, str):
        return None
    if value in MOUSE_CLICK_BACK_BUTTON_TOKENS:
        return value, "Hold"
    if value.startswith("Custom[Tap]:"):
        mode = "Tap"
        payload = value[12:]
    elif value.startswith("Custom[Hold]:"):
        mode = "Hold"
        payload = value[13:]
    elif value.startswith("Custom:"):
        mode = "Hold"
        payload = value[7:]
    else:
        return None
    if "+" in payload:
        return None
    option_token = MOUSE_CLICK_CUSTOM_TOKENS.get(payload)
    if option_token is None:
        return None
    return option_token, mode


class Tooltip:
    """Lightweight hover tooltip. Shows the widget's full text in a small borderless
    window just below it, so content that is visually clipped (e.g. a long Custom
    recording in a fixed-width entry) can still be read in full. The text is resolved
    lazily through text_getter on each hover so it always reflects the current value."""

    def __init__(self, widget, text_getter, delay_ms=350, position_adjust=None):
        self.widget = widget
        self.text_getter = text_getter
        self.delay_ms = delay_ms
        self.position_adjust = position_adjust if position_adjust is not None else (2, -2)
        self.tip = None
        self.after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, event=None):
        self._cancel()
        try:
            self.after_id = self.widget.after(self.delay_ms, self._show)
        except Exception:
            self.after_id = None

    def _cancel(self):
        if self.after_id is not None:
            try:
                self.widget.after_cancel(self.after_id)
            except Exception:
                pass
            self.after_id = None

    def _show(self):
        self.after_id = None
        if self.tip is not None or not self.widget.winfo_exists():
            return
        try:
            text = self.text_getter()
        except Exception:
            text = ""
        if not text:
            return
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-topmost", True)
        except Exception:
            pass
        tk.Label(
            tip, text=text, bg="#1E1E1E", fg="white",
            font=scale_font(("Arial", 10, "bold")), justify=tk.LEFT,
            bd=1, relief=tk.SOLID, padx=int(6 * scaling_factor), pady=int(3 * scaling_factor),
        ).pack()
        tip.update_idletasks()

        # Same boundary-aware placement as the Back Button Options popup
        # (_place_popup_within_root_bounds): prefer below-left of the widget, but flip to
        # the right edge / above when there isn't room inside the toplevel's bounds.
        root = self.widget.winfo_toplevel()
        anchor_x = self.widget.winfo_rootx()
        anchor_right = anchor_x + self.widget.winfo_width()
        anchor_top = self.widget.winfo_rooty()
        anchor_bottom = anchor_top + self.widget.winfo_height()
        root_right = root.winfo_rootx() + root.winfo_width()
        root_bottom = root.winfo_rooty() + root.winfo_height()
        tip_w = tip.winfo_reqwidth()
        tip_h = tip.winfo_reqheight()
        x_offset = int(3 * scaling_factor)
        y_offset = int(2 * scaling_factor)

        enough_right = anchor_x - x_offset + tip_w <= root_right
        enough_bottom = anchor_bottom + y_offset + tip_h <= root_bottom

        x = (anchor_x - x_offset) if enough_right else (anchor_right + x_offset - tip_w)
        y = (anchor_bottom + y_offset) if enough_bottom else (anchor_top - y_offset - tip_h)
        x += self.position_adjust[0]
        y += self.position_adjust[1]

        tip.wm_geometry(f"+{int(x)}+{int(y)}")
        self.tip = tip

    def _hide(self, event=None):
        self._cancel()
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


class RecordingEntry(tk.Text):
    """Single-line, read-only display of a recorded Custom input. It is a drop-in for the
    tk.Entry it replaces (entry-style get/insert/delete, and config(state=...) is accepted
    and ignored since it is always read-only), but renders the leading M/KB prefix of each
    token two font sizes smaller than the rest via text tags.

    The default "Text" bindtag is removed so the widget can't be typed into and never
    consumes keystrokes; while it holds focus during recording, key events still bubble up
    to the root recorder binding exactly as the old readonly Entry allowed."""

    def __init__(self, parent, normal_font, prefix_font, width, bg, fg):
        super().__init__(parent, height=1, width=width, font=normal_font, bg=bg, fg=fg,
                         bd=0, highlightthickness=0, wrap="none", cursor="arrow",
                         insertwidth=0, padx=0, pady=0, takefocus=1, exportselection=0)
        self.is_custom_recording_entry = True
        self.tag_configure("normal", font=normal_font, justify="center")
        self.tag_configure("prefix", font=prefix_font, justify="center")
        self._prefix_ratio = prefix_font[1] / normal_font[1]
        self.bindtags(tuple(t for t in self.bindtags() if t != "Text"))
        # tk.Text top-aligns its single line; when fill=Y stretches it to the row height,
        # split the leftover space into equal top/bottom padding so the text is centered.
        self.bind("<Configure>", self._recenter, add="+")

    def _recenter(self, event=None):
        try:
            # Ask the widget itself for its line height: the font can change after
            # creation (UI scale) and a Font copy is rounded to whole points. A value
            # that is too small would make the row grow without end.
            # The -1 keeps the entry's own request below the row height, so the entry never
            # holds the row open and it can shrink again when the UI scale is lowered.
            current = int(str(self.cget("pady")))
            line = self.winfo_reqheight() - 2 * current
            pad = max(0, (self.winfo_height() - line - 1) // 2)
            if pad != current:
                super().configure(pady=pad)
        except Exception:
            pass

    @staticmethod
    def _split_prefix(segment):
        # Leading prefix to shrink: "M" before mouse-button digits, "KB" before a key name.
        if len(segment) > 1 and segment[0] == "M" and segment[1:].isdigit():
            return "M", segment[1:]
        if len(segment) > 2 and segment.startswith("KB"):
            return "KB", segment[2:]
        return "", segment

    def get(self, *args):
        if args:
            return super().get(*args)
        return super().get("1.0", "end-1c")

    def delete(self, *args):
        super().delete("1.0", "end")

    def insert(self, index, text="", *args):
        for i, seg in enumerate(str(text).split("+")):
            if i:
                super().insert("end", "+", ("normal",))
            prefix, rest = self._split_prefix(seg)
            if prefix:
                super().insert("end", prefix, ("prefix",))
            if rest:
                super().insert("end", rest, ("normal",))

    def config(self, cnf=None, **kwargs):
        if cnf:
            kwargs.update(cnf)
        kwargs.pop("state", None)
        if kwargs:
            super().configure(**kwargs)
        # The text is drawn with the fonts of its tags: a new widget font (UI scale) must reach them too.
        font = kwargs.get("font")
        if font:
            family, size, *style = font
            size = int(size)
            prefix = int(round(size * self._prefix_ratio)) or size
            self.tag_configure("normal", font=(family, size, *style))
            self.tag_configure("prefix", font=(family, prefix, *style))

    configure = config


class PowerListener:
    def __init__(self, callback):
        self.callback = callback
        self.hwnd = None

    def start(self):
        def _listen():
            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = self.wndproc
            wc.lpszClassName = "PowerListenerWindow"
            hInstance = win32gui.GetModuleHandle(None)
            wc.hInstance = hInstance
            try:
                class_atom = win32gui.RegisterClass(wc)
                self.hwnd = win32gui.CreateWindow(class_atom, "PowerListener", 0, 0, 0, 0, 0, 0, 0, hInstance, None)
                win32gui.PumpMessages()
            except Exception as e:
                logger.error(f"PowerListener failed: {e}")
            
        threading.Thread(target=_listen, daemon=True).start()

    def wndproc(self, hwnd, msg, wparam, lparam):
        if msg == win32con.WM_POWERBROADCAST:
            self.callback(wparam)
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

class WiredDeviceChangeListener:
    """Watches for wired controller arrival/removal, and for Bluetooth radios.

    Both live on one hidden window: RegisterDeviceNotificationW can be called more than
    once for the same hwnd, and the two interfaces are told apart in _wndproc. The radio
    notification lets the wireless route sit idle until a radio actually appears instead
    of retrying on a timer.
    """

    WM_DEVICECHANGE = 0x0219
    DBT_DEVICEARRIVAL = 0x8000
    DBT_DEVICEREMOVECOMPLETE = 0x8004
    DBT_DEVTYP_DEVICEINTERFACE = 0x00000005
    DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
    HID_INTERFACE_GUID = "{4D1E55B2-F16F-11CF-88CB-001111000030}"
    BLUETOOTH_RADIO_GUID = "{0850302A-B344-4FDA-9BE9-90576B8D46F0}"

    def __init__(self, event_queue):
        self.event_queue = event_queue
        self.hwnd = None
        self.thread = None
        self._stop_event = threading.Event()
        self._class_name = f"Switch2WiredDeviceChangeWindow_{id(self)}"
        self.notification_handle = None
        self.bluetooth_notification_handle = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self._stop_event.clear()
        self.thread = threading.Thread(target=self._listen, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop_event.set()
        hwnd = self.hwnd
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.0)
        self.thread = None
        self.hwnd = None

    def _listen(self):
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = self._wndproc
        wc.lpszClassName = self._class_name
        hinstance = win32gui.GetModuleHandle(None)
        wc.hInstance = hinstance
        try:
            class_atom = win32gui.RegisterClass(wc)
            self.hwnd = win32gui.CreateWindow(class_atom, self._class_name, 0, 0, 0, 0, 0, 0, 0, hinstance, None)
            device_filter = DEV_BROADCAST_DEVICEINTERFACE_W()
            device_filter.dbcc_size = ctypes.sizeof(DEV_BROADCAST_DEVICEINTERFACE_W)
            device_filter.dbcc_devicetype = self.DBT_DEVTYP_DEVICEINTERFACE
            device_filter.dbcc_classguid = GUID.from_string(self.HID_INTERFACE_GUID)
            self.notification_handle = ctypes.windll.user32.RegisterDeviceNotificationW(
                self.hwnd,
                ctypes.byref(device_filter),
                self.DEVICE_NOTIFY_WINDOW_HANDLE,
            )
            if not self.notification_handle:
                raise ctypes.WinError(ctypes.get_last_error())
            logger.info("Wired HID device notification registered.")

            # Second registration on the same window for Bluetooth radios.
            try:
                radio_filter = DEV_BROADCAST_DEVICEINTERFACE_W()
                radio_filter.dbcc_size = ctypes.sizeof(DEV_BROADCAST_DEVICEINTERFACE_W)
                radio_filter.dbcc_devicetype = self.DBT_DEVTYP_DEVICEINTERFACE
                radio_filter.dbcc_classguid = GUID.from_string(self.BLUETOOTH_RADIO_GUID)
                self.bluetooth_notification_handle = ctypes.windll.user32.RegisterDeviceNotificationW(
                    self.hwnd,
                    ctypes.byref(radio_filter),
                    self.DEVICE_NOTIFY_WINDOW_HANDLE,
                )
                if self.bluetooth_notification_handle:
                    logger.info("Bluetooth radio device notification registered.")
                else:
                    logger.warning("Bluetooth radio notification could not be registered; "
                                   "the wireless route will fall back to its periodic check.")
            except Exception as e:
                logger.warning("Bluetooth radio notification setup failed: %s", e)

            win32gui.PumpMessages()
        except Exception as e:
            logger.error("Wired device change listener failed: %s", e)
        finally:
            for attr in ("notification_handle", "bluetooth_notification_handle"):
                handle = getattr(self, attr, None)
                if handle:
                    try:
                        ctypes.windll.user32.UnregisterDeviceNotification(handle)
                    except Exception:
                        pass
                    setattr(self, attr, None)
            self.hwnd = None
            try:
                win32gui.UnregisterClass(self._class_name, hinstance)
            except Exception:
                pass

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == self.WM_DEVICECHANGE:
            reason = None
            if int(wparam) == self.DBT_DEVICEARRIVAL:
                reason = "device_arrival"
            elif int(wparam) == self.DBT_DEVICEREMOVECOMPLETE:
                reason = "device_removal"
            path = None
            if reason and lparam:
                try:
                    header = ctypes.cast(
                        lparam, ctypes.POINTER(DEV_BROADCAST_HDR)).contents
                    if header.dbch_devicetype == self.DBT_DEVTYP_DEVICEINTERFACE:
                        path = ctypes.wstring_at(
                            lparam + DEV_BROADCAST_DEVICEINTERFACE_W.dbcc_name.offset)
                except Exception:
                    path = None
            target_path = (path or "").upper()
            if reason and any(f"VID_057E&PID_{pid:04X}" in target_path
                              for pid in WIRED_USB_DEVICE_PIDS):
                try:
                    self.event_queue.put_nowait({
                        "kind": "wired",
                        "reason": reason,
                        "path": path,
                        "timestamp": time.time(),
                    })
                except Exception:
                    pass
            elif reason and self.BLUETOOTH_RADIO_GUID.strip("{}") in target_path:
                # A Bluetooth radio came or went. The wireless route is parked waiting for
                # exactly this instead of retrying an adapter that is not there.
                try:
                    self.event_queue.put_nowait({
                        "kind": "bluetooth_radio",
                        "reason": reason,
                        "path": path,
                        "timestamp": time.time(),
                    })
                except Exception:
                    pass
        elif msg == win32con.WM_CLOSE:
            try:
                win32gui.DestroyWindow(hwnd)
            except Exception:
                pass
            return 0
        elif msg == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

# Current Color Scheme (Space Gray / Cyan Accent)
background_color = "#2D2D2D"
tab_black = "#1E1E1E"
block_color = "#3C3C3C"
player_number_bg_color = "#2D2D2D"
highlight_color = "#00C3E3"
text_color = "#FFFFFF"
button_gray = "#4B4B4B"

# Top-level config.yaml keys that describe *this* machine rather than the user's
# preferences.  A config file imported from another PC must never overwrite them
# or the local driver/window state would be corrupted.  Calibration data is
# intentionally NOT in this list - it travels with the exported settings.
MACHINE_LOCAL_CONFIG_KEYS = frozenset({
    "driver_installed",
    "vigembus_installed",
    "hidhide_installed",
    "hidhide_install_prompt_suppressed",
    "window_width",
    "window_height",
    "window_x",
    "window_y",
    "ui_scale",
    "controller_fast_cache",
    "controller_fast_cache_entries",
    "winrt_cached_services",
    "power_saving_mode",
    "power_saving_auto_warning_suppressed",
    "power_saving_full_warning_suppressed",
    "esp32_serial_port_mode",
    "esp32_serial_port",
    "esp32_serial_device_id",
    "esp32_serial_number",
    "esp32_serial_location",
})

# Everything bound to a specific physical controller (calibration blobs plus every
# section keyed by a controller MAC), gated by the "Import/Export Controller Related
# Data" checkbox in the profile import/export dialogs.
CONTROLLER_RELATED_CONFIG_KEYS = frozenset({
    "calibration_data",
    "joystick_calibration_data",
    "mag_calibration_data",
    "mag_v2_calibration_data",
    "gc_trigger_calibration_data",
    "controller_calibration_aliases",
    "cemuhook_mac_to_pad",
    "merged_gyro_side",
    "joycon_hold_mode",
    "controller_fast_cache_entries",
    "gyro_bias_l",
    "gyro_bias_r",
    "stick_r_bias",
})

# Only the MAC-keyed sections decide whether the checkbox is worth showing; the bias
# values always exist, so they would make it visible even with no controller data.
CONTROLLER_RELATED_PRESENCE_KEYS = (
    "calibration_data",
    "joystick_calibration_data",
    "mag_calibration_data",
    "mag_v2_calibration_data",
    "gc_trigger_calibration_data",
    "controller_calibration_aliases",
    "cemuhook_mac_to_pad",
    "merged_gyro_side",
    "joycon_hold_mode",
    "controller_fast_cache_entries",
)

# ``joycon_hold_mode`` is keyed by controller address and appears both directly on a
# profile-shaped mapping and inside each of its emulation-mode category dicts.
CONTROLLER_RELATED_NESTED_KEYS = ("joycon_hold_mode",)


def strip_controller_related_from_profile(profile):
    """Empty the MAC-keyed entries inside one profile-shaped mapping."""
    if not isinstance(profile, dict):
        return
    for key in CONTROLLER_RELATED_NESTED_KEYS:
        if isinstance(profile.get(key), dict):
            profile[key] = {}
        for value in profile.values():
            if isinstance(value, dict) and isinstance(value.get(key), dict):
                value[key] = {}


def strip_controller_related(config_data):
    """Remove every controller-bound entry from a whole config mapping.

    Covers the top-level MAC-keyed blobs, the per-profile category dicts and the
    legacy ``button_remaps`` block, which is profile-shaped and still carries
    ``joycon_hold_mode`` entries keyed by controller address.
    """
    if not isinstance(config_data, dict):
        return
    for key in CONTROLLER_RELATED_CONFIG_KEYS:
        config_data.pop(key, None)
    strip_controller_related_from_profile(config_data.get("button_remaps"))
    profiles = config_data.get("profiles")
    if isinstance(profiles, dict):
        for profile_data in profiles.values():
            strip_controller_related_from_profile(profile_data)


def _profile_has_controller_related_data(profile):
    if not isinstance(profile, dict):
        return False
    for key in CONTROLLER_RELATED_NESTED_KEYS:
        if profile.get(key):
            return True
        if any(isinstance(value, dict) and value.get(key) for value in profile.values()):
            return True
    return False


def has_controller_related_data(data):
    """True when ``data`` (a config mapping) carries controller-bound entries."""
    if not isinstance(data, dict):
        return False
    if any(data.get(key) for key in CONTROLLER_RELATED_PRESENCE_KEYS):
        return True
    if _profile_has_controller_related_data(data.get("button_remaps")):
        return True
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        return any(_profile_has_controller_related_data(p) for p in profiles.values())
    return False

CONTROLLER_UPDATED_EVENT = '<<ControllersUpdated>>'
pending_merge_vc_index = None

class FocusOutline:
    def __init__(self, root):
        self.root = root
        self.lines = [tk.Frame(root, bg="white") for _ in range(4)]
        self.active = False
        self.target_widget = None

    def update(self, widget):
        if not widget or not widget.winfo_exists():
            self.hide()
            return
            
        self.target_widget = widget
        try:
            w = widget.winfo_width()
            h = widget.winfo_height()
            
            pad = 2
            t = 2 # thickness
            
            is_toggle_switch = False
            is_standard_btn = False
            is_dropdown_or_slider = False
            
            try:
                if isinstance(widget, (ttk.Combobox, tk.Scale)):
                    is_dropdown_or_slider = True
                elif isinstance(widget, tk.Button):
                    if hasattr(widget.master, 'master') and hasattr(widget.master.master, 'buttons'):
                        is_toggle_switch = True
                    else:
                        is_standard_btn = True
            except:
                pass
            
            if is_dropdown_or_slider:
                shift = 0
            elif is_toggle_switch:
                shift = 1
            elif is_standard_btn:
                shift = 2
            else:
                shift = 0
            
            start_x = -pad - t - shift
            start_y = -pad - t - shift
            
            right_x = w + pad - shift
            bottom_y = h + pad - shift
            
            self.lines[0].place(in_=widget, x=start_x, y=start_y, width=w+2*pad+2*t, height=t)
            self.lines[1].place(in_=widget, x=start_x, y=bottom_y, width=w+2*pad+2*t, height=t)
            self.lines[2].place(in_=widget, x=start_x, y=start_y, width=t, height=h+2*pad+2*t)
            self.lines[3].place(in_=widget, x=right_x, y=start_y, width=t, height=h+2*pad+2*t)
            
            for line in self.lines:
                line.lift()
            self.active = True
        except Exception:
            self.hide()
            
    def hide(self):
        if self.active:
            for line in self.lines:
                line.place_forget()
            self.active = False
            self.target_widget = None

    def refresh(self):
        if self.target_widget:
            self.update(self.target_widget)


class BackButtonSelector(tk.Button):
    """Drop-in replacement for the Back Button Option combobox. It looks like the old
    readonly combobox (flat gray button) but opens a categorized floating popup instead
    of a native dropdown. It exposes the small slice of the ttk.Combobox API the mapping
    code relies on: get()/set() plus a <<ComboboxSelected>> event fired when the user
    picks an option, so on_combo_selected and the refresh paths keep working unchanged."""

    def __init__(self, parent, gui, font=None, auto_fit=True, display_overrides=None, reset_value="Default"):
        self._gui = gui
        self._reset_value = reset_value
        self._value = "Default"
        self._font = font or scale_font(("Arial", 11, "bold"))
        self._auto_fit = auto_fit
        self._display_overrides = display_overrides or {}
        # Width auto-fits each label so it is never clipped, but never shrinks below the
        # width of the "Default" label. tk.Button width is in character units, so both the
        # minimum and the per-label widths are derived from the font's character width.
        self._fnt = tkFont.Font(font=self._font)
        self._char_px = self._fnt.measure("0") or 1
        self._min_chars = max(1, self._fit_chars("Default"))
        super().__init__(
            parent,
            text="Default",
            width=self._min_chars,
            font=self._font,
            bg=button_gray,
            fg="white",
            relief=tk.FLAT,
            bd=0,
            activebackground=button_gray,
            activeforeground="white",
            command=self._open_popup,
        )
        self._normal_pady = self.cget("pady")
        # Trackpad L/R Click is shown like a Mode Shift mapping:
        # [Hold/Click] [Trackpad L/R Click] [X]. Both buttons stay hidden otherwise.
        # Meanwhile the selector itself is only a label: X is the way back to the options.
        self._button_bindtags = self.bindtags()
        self._label_bindtags = tuple(t for t in self._button_bindtags if t != "Button")
        self.click_mode_btn = tk.Button(parent, text="Hold", bg=button_gray, fg="white",
                                        font=scale_font(("Arial", 9, "bold")), bd=0, relief=tk.FLAT,
                                        command=self._toggle_click_mode, width=4)
        self.click_close_btn = tk.Button(parent, text="X", bg="#ff4444", fg="white",
                                         font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT,
                                         command=self._close_click_mapping)

    def _is_trackpad_click(self):
        return self._value in TRACKPAD_CLICK_MODE_BASE or self._value in TRACKPAD_CLICK_MODE_BY_BASE

    def _toggle_click_mode(self):
        value = TRACKPAD_CLICK_MODE_BY_BASE.get(self._value) or TRACKPAD_CLICK_MODE_BASE.get(self._value)
        if value is not None:
            self._commit_value(value)

    def _close_click_mapping(self):
        self._commit_value(self._reset_value)
        # The X is hidden now; keep the controller-navigation outline on the selector.
        outline = getattr(self._gui, "focus_outline", None)
        if getattr(outline, "target_widget", None) == self.click_close_btn:
            try:
                outline.update(self)
            except tk.TclError:
                pass

    def _sync_click_mode_btn(self):
        if not self._is_trackpad_click():
            self.click_mode_btn.pack_forget()
            self.click_close_btn.pack_forget()
            self.config(pady=self._normal_pady)
            self.bindtags(self._button_bindtags)
            return
        self.config(pady=0, state=tk.NORMAL)  # pady: same row height as a Mode Shift mapping
        self.bindtags(self._label_bindtags)  # no press effect or keyboard activation
        self.click_mode_btn.config(text="Click" if self._value in TRACKPAD_CLICK_MODE_BASE else "Hold")
        # Both must precede the selector in the packing order: in fixed-size cells the
        # selector expands and would leave no room for anything packed after it.
        order = {"before": self} if self.winfo_manager() == "pack" else {}
        gap = int(2 * scaling_factor)
        self.click_mode_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(0, gap), **order)
        self.click_close_btn.pack(side=tk.RIGHT, fill=tk.Y, padx=(gap, 0), **order)

    def click_mode_width(self):
        """Width needed for [Hold/Click] + the full label + [X]; 0 when they are hidden."""
        if not self._is_trackpad_click():
            return 0
        # the font of now: the UI scale may have changed since this selector was made
        font = tkFont.Font(font=self.cget("font"))
        return (font.measure(self.display_label(self._value)) + int(14 * scaling_factor)
                + self.click_mode_btn.winfo_reqwidth() + self.click_close_btn.winfo_reqwidth()
                + 2 * int(2 * scaling_factor))

    def _fit_chars(self, label):
        # Smallest character-unit width whose button is at least as wide as the label.
        return -(-self._fnt.measure(label) // self._char_px)

    def _open_popup(self):
        if self._is_trackpad_click():
            return  # controller navigation still calls invoke()
        self._gui.open_back_button_popup(self)

    def get(self):
        return self._value

    def display_label(self, value):
        return self._display_overrides.get(value, back_button_label(value))

    def set(self, value):
        label = self.display_label(value)
        self._value = value
        if self._auto_fit:
            self.config(text=label, width=max(self._min_chars, self._fit_chars(label)))
        else:
            self.config(text=label)
        self._sync_click_mode_btn()

    def select_value(self, value):
        self._commit_value(value)

    def _commit_value(self, value):
        # Picking an option in the popup updates the value and fires the same event the
        # old combobox fired, so on_combo_selected runs the existing selection logic.
        self.set(value)
        self.event_generate("<<ComboboxSelected>>")



class ToggleSwitch(tk.Frame):
    def __init__(self, parent, labels, values, initial_value, command, bg_color, widths=None):
        super().__init__(parent, bg=bg_color)
        self.labels = labels  
        self.values = values  
        self.command = command
        self.bg_color = bg_color
        self.buttons = []

        for i, label in enumerate(labels):
            # Create a wrapper frame to simulate the border/outline
            frame = tk.Frame(self, bg=bg_color)
            frame.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
            
            w = widths[i] if widths else 8
            btn = tk.Button(frame, text=label, width=w, font=scale_font(("Arial", 11, "bold")),
                            bd=0, relief=tk.FLAT, highlightthickness=0,
                            command=lambda idx=i: self._on_click(idx))
            btn.pack(padx=0, pady=0) # Base state: no padding
            self.buttons.append((btn, frame))

        try:
            self.current_index = values.index(initial_value)
        except ValueError:
            self.current_index = 0
        self._update_ui()

    def _on_click(self, index):
        if self.current_index != index:
            self.current_index = index
            self._update_ui()
            self.command(self.values[index])

    def _update_ui(self):
        for i, (btn, frame) in enumerate(self.buttons):
            if i == self.current_index:
                # Active: Show Cyan Frame Border
                frame.config(bg=highlight_color)
            else:
                # Inactive: Border matches button color
                frame.config(bg=button_gray)
            btn.config(bg=button_gray, fg="#FFFFFF", padx=0, pady=0)
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor)) # Consistent size

    def set_value(self, value):
        try:
            self.current_index = self.values.index(value)
            self._update_ui()
        except ValueError:
            pass

    def update_options(self, labels, values, current_value, widths=None):
        # Destroy all old buttons and frames
        for btn, frame in self.buttons:
            try:
                btn.destroy()
            except:
                pass
            try:
                frame.destroy()
            except:
                pass
        self.buttons.clear()
        
        self.labels = labels
        self.values = values
        
        for i, label in enumerate(labels):
            # Create a wrapper frame to simulate the border/outline
            frame = tk.Frame(self, bg=self.bg_color)
            frame.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
            
            w = widths[i] if widths else 8
            btn = tk.Button(frame, text=label, width=w, font=scale_font(("Arial", 11, "bold")),
                            bd=0, relief=tk.FLAT, highlightthickness=0,
                            command=lambda idx=i: self._on_click(idx))
            btn.pack(padx=0, pady=0) # Base state: no padding
            self.buttons.append((btn, frame))
            
        try:
            self.current_index = values.index(current_value)
        except ValueError:
            self.current_index = 0
        self._update_ui()

class PlayerInfoBlock:
    def __init__(self, parent, window):
        self.parent = parent
        self.window = window
        self.controller_label = None
        self.player_led_label = None
        self.current_vc = None
        self.mag_btn_single = None
        self.mag_frame_single = None
        self.mag_btn_l = None
        self.mag_frame_l = None
        self.mag_btn_r = None
        self.mag_frame_r = None
        self.joystick_cal_btn = None
        self.joystick_cal_frame = None

        self.load_pictures()
        self.init_interface()

    def get_left_controller(self):
        if self.current_vc is None: return None
        for c in self.current_vc.controllers:
            if c.is_joycon_left():
                return c
        return None

    def get_right_controller(self):
        if self.current_vc is None: return None
        for c in self.current_vc.controllers:
            if c.is_joycon_right():
                return c
        return None

    def get_single_controller(self):
        if self.current_vc is None or not self.current_vc.controllers: return None
        return self.current_vc.controllers[0]

    def _on_mag_clicked(self, controller, btn, frame):
        if controller is None: return
        if not getattr(controller, 'is_mag_calibrating', False):
            controller.start_mag_calibration()
            btn.config(text="Stop Cal", fg="white")
            frame.config(bg="#FF8C00")
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        else:
            controller.stop_mag_calibration()
            btn.config(text="Mag Cal", fg="white")
            frame.config(bg=button_gray)
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

    def _on_joystick_cal_clicked(self):
        if self.current_vc is not None and self.current_vc.controllers:
            self.window.start_joystick_calibration_from_callback(self.current_vc)

    def _on_split_clicked(self):
        if self.current_vc is not None:
            vc_index = self.current_vc.player_number - 1
            split_controller(vc_index)

    def _on_merge_clicked(self):
        global pending_merge_vc_index
        if self.current_vc is not None:
            vc_index = self.current_vc.player_number - 1
            if pending_merge_vc_index is None:
                pending_merge_vc_index = vc_index
            elif pending_merge_vc_index == vc_index:
                pending_merge_vc_index = None
            else:
                v1 = VIRTUAL_CONTROLLERS[pending_merge_vc_index]
                v2 = self.current_vc
                is_opposite = (v1.is_single_joycon_left() and v2.is_single_joycon_right()) or \
                              (v1.is_single_joycon_right() and v2.is_single_joycon_left())

                if is_opposite:
                    merge_controllers(pending_merge_vc_index, vc_index)
                    pending_merge_vc_index = None
                else:
                    pending_merge_vc_index = vc_index

            self.window.update(list(VIRTUAL_CONTROLLERS))

    def _on_vibrate_clicked(self):
        from controller import VibrationData
        if self.current_vc is not None and getattr(self.current_vc, 'loop', None):
            vib = VibrationData(lf_amp=800, hf_amp=800)
            off = VibrationData(lf_amp=0, hf_amp=0)
            for controller in self.current_vc.controllers:
                asyncio.run_coroutine_threadsafe(controller.set_vibration(vib, vib, vib, ignore_freq_scaling=True, pair_sustain=False), self.current_vc.loop)
                self.parent.after(100, lambda c=controller, loop=self.current_vc.loop, o=off: 
                    asyncio.run_coroutine_threadsafe(c.set_vibration(o, o, o, ignore_freq_scaling=True, pair_sustain=False), loop))
                self.parent.after(200, lambda c=controller, loop=self.current_vc.loop, v=vib: 
                    asyncio.run_coroutine_threadsafe(c.set_vibration(v, v, v, ignore_freq_scaling=True, pair_sustain=False), loop))
                self.parent.after(300, lambda c=controller, loop=self.current_vc.loop, o=off: 
                    asyncio.run_coroutine_threadsafe(c.set_vibration(o, o, o, ignore_freq_scaling=True, pair_sustain=False), loop))
            
            # Brief UI feedback (consistent size)
            if getattr(self, 'vibrate_frame', None):
                self.vibrate_frame.config(bg=highlight_color)
                self.vibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                self.parent.after(400, lambda: (self.vibrate_frame.config(bg=button_gray), self.vibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))))

    def _on_hold_mode_toggled(self, val):
        if self.current_vc is not None:
            self.current_vc.hold_mode = val
            self._update_controller_image()
            
            # Save hold mode mapped by MAC address for single joycons
            if self.current_vc.is_single() and len(self.current_vc.controllers) > 0:
                c = self.current_vc.controllers[0]
                if c.is_joycon():
                    addr = c.device.address
                    CONFIG.joycon_hold_mode[addr] = val
                    CONFIG.save_config()

    def _on_gyro_side_toggled(self, val):
        if self.current_vc is not None:
            djg_enabled = getattr(CONFIG, "djg_enabled", False)
            djg_mode = getattr(CONFIG, "djg_mode", "Single Side Toggle")

            if djg_enabled and djg_mode != "Switch Gyro Side":
                if val == "Left":
                    self.current_vc.djg_left_active = not getattr(self.current_vc, 'djg_left_active', True)
                elif val == "Right":
                    self.current_vc.djg_right_active = not getattr(self.current_vc, 'djg_right_active', True)
            else:
                self.current_vc.active_gyro_side = val
                if djg_mode == "Switch Gyro Side":
                    CONFIG.djg_dominant_side = val
                    CONFIG.save_config()
                
                if not self.current_vc.is_single() and len(self.current_vc.controllers) == 2:
                    left_mac = None
                    right_mac = None
                    for c in self.current_vc.controllers:
                        if c.is_joycon_left():
                            left_mac = c.device.address
                        elif c.is_joycon_right():
                            right_mac = c.device.address
                    if left_mac and right_mac:
                        key = f"{left_mac}+{right_mac}"
                        CONFIG.merged_gyro_side[key] = val
                        CONFIG.save_config()
            self.window.force_refresh_player_slots()

    @staticmethod
    def _is_m12(controller):
        """True for a Mobapad M12 Pro half (same PID as a Joy-Con 2, flagged at connect time)."""
        return controller is not None and bool(getattr(controller, "is_m12", False))

    @staticmethod
    def _first_image(*candidates):
        for img in candidates:
            if img is not None:
                return img
        return None

    def _update_controller_image(self):
        if self.current_vc is None: return
        horizontal = self.current_vc.hold_mode == "Horizontal"
        if not self.current_vc.is_single():
            left_m12 = self._is_m12(self.get_left_controller())
            right_m12 = self._is_m12(self.get_right_controller())
            if left_m12 and right_m12:
                image = self._first_image(self.m12leftandright, self.joycon2leftandright)
            elif left_m12:
                image = self._first_image(self.m12leftjoycon2right, self.joycon2leftandright)
            elif right_m12:
                image = self._first_image(self.m12rightjoycon2left, self.joycon2leftandright)
            else:
                image = self.joycon2leftandright
        elif self.current_vc.is_single_joycon_right():
            if self._is_m12(self.current_vc.controllers[0]):
                image = self._first_image(
                    self.m12right_sideway if horizontal else self.m12right_vertical,
                    self.joycon2right_sideway if horizontal else self.joycon2right_vertical)
            else:
                image = self.joycon2right_sideway if horizontal else self.joycon2right_vertical
        elif self.current_vc.is_single_joycon_left():
            if self._is_m12(self.current_vc.controllers[0]):
                image = self._first_image(
                    self.m12left_sideway if horizontal else self.m12left_vertical,
                    self.joycon2left_sideway if horizontal else self.joycon2left_vertical)
            else:
                image = self.joycon2left_sideway if horizontal else self.joycon2left_vertical
        elif len(self.current_vc.controllers) > 0 and getattr(self.current_vc.controllers[0].controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
            image = self.gamecubecontroller
        else:
            image = self.procontroller2
        if image:
            self.controller_label.configure(image=image)

    def init_interface(self):
        self.main_frame = tk.Frame(self.parent, width=controller_frame_size, height=controller_frame_size + int(8 * scaling_factor) + battery_height, bg=player_number_bg_color)
        self.main_frame.pack_propagate(False)
        self.controllers_frame = tk.Frame(self.main_frame, width=controller_frame_size, height=controller_frame_size - battery_height, bg=block_color)
        self.controllers_frame.pack()
        self.controllers_frame.pack_propagate(False)
        self.battery_frame = tk.Frame(self.main_frame, width=controller_frame_size, height=battery_height, bg=block_color)
        self.battery_frame.pack()
        self.battery_frame.pack_propagate(False)
        self.player_row = None
        self.controller_label = None
        self.player_led_label = None

    async def _disconnect_merged_sequential(self, vc):
        async with vc._disconnect_lock:
            if not getattr(vc, 'running', False) and vc.vg_controller is None and not vc.controllers:
                return
                
            vc.running = False
            import time
            import gc
            current_time = time.strftime("%H:%M:%S")
            logger.info(f"[{current_time}] Player {vc.player_number} (Merged): Starting safe sequential disconnect sequence...")
            
            # Wait for the update thread to finish before proceeding with handle cleanup
            if hasattr(vc, 'update_thread') and vc.update_thread.is_alive():
                logger.info(f"Player {vc.player_number}: Waiting for update thread to exit...")
                vc.update_thread.join(timeout=0.5)
                if vc.update_thread.is_alive():
                    logger.warning(f"Player {vc.player_number}: Update thread did not exit in time!")
            
            if not vc.controllers and vc.vg_controller is None:
                return

            logger.info(f"Player {vc.player_number}: Cleaning up virtual device and physical connections sequentially...")
            
            with vc.state_lock:
                if hasattr(vc, 'vg_controller') and vc.vg_controller is not None:
                    logger.info(f"Player {vc.player_number}: Unregistering notifications and clearing vg_controller")
                    try:
                        vc.vg_controller.unregister_notification()
                    except Exception as e:
                        logger.debug(f"Unregister notification failed: {e}")
                    if hasattr(vc.vg_controller, 'cmp_func'):
                        vc.vg_controller.cmp_func = None
                    if hasattr(vc.vg_controller, 'close'):
                        try:
                            vc.vg_controller.close()
                        except Exception:
                            pass
                    vc.vg_controller = None
            
            gc.collect()
            
            # Disconnect each physical controller sequentially with a delay to prevent Windows BLE driver bottlenecks
            for c in list(vc.controllers):
                c.interp_running = False
                if hasattr(c, 'interp_thread') and c.interp_thread.is_alive():
                    logger.info(f"Controller {c.device.address}: Joining interpolation thread (non-blocking)...")
                    try:
                        await asyncio.to_thread(c.interp_thread.join, 0.5)
                    except Exception as e:
                        logger.warning(f"Failed to join interpolation thread: {e}")
                        
                if hasattr(c, 'client') and c.client and c.client.is_connected:
                    logger.info(f"Safe Disconnect: Disconnecting {c.device.address}...")
                    # Each step is bounded: a hung Bluetooth stack never answers.
                    try:
                        await asyncio.wait_for(c.client.stop_notify(getattr(c, "_active_input_uuid", INPUT_REPORT_UUID)), timeout=1.0)
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(c.client.stop_notify(COMMAND_RESPONSE_UUID), timeout=1.0)
                    except Exception:
                        pass
                        
                    try:
                        await asyncio.wait_for(c.client.disconnect(), timeout=2.5)
                    except Exception as e:
                        logger.debug(f"Bluetooth disconnect error (ignored): {e}")
                        
                # Call the disconnect callback while c.client is still not None to completely avoid AttributeError
                if vc.on_disconnected_callback:
                    try:
                        await asyncio.wait_for(vc.on_disconnected_callback(c), timeout=5.0)
                    except asyncio.TimeoutError:
                        logger.warning(f"Player {vc.player_number}: disconnect callback timed out")
                    except Exception as e:
                        logger.error(f"Error in on_disconnected_callback: {e}")
                        
                c.client = None
                await asyncio.sleep(0.3)
                
            vc.controllers.clear()
            logger.info(f"Player {vc.player_number} (Merged): Safe sequential disconnect complete.")

    # X button watchdog. The disconnect runs on the discovery loop; when a Bluetooth chip
    # locks up, that loop can wait on a WinRT call forever and the slot would never leave
    # the UI. After CLOSE_FORCE_REMOVE_MS the slot is removed without the loop; if the
    # disconnect still has not answered after CLOSE_BT_FAULT_MS the Bluetooth stack is
    # treated as hung: BLE scan/reconnect is paused and the user is told how to recover.
    CLOSE_FORCE_REMOVE_MS = 5000
    CLOSE_BT_FAULT_MS = 15000

    def _on_close_clicked(self):
        vc = self.current_vc
        if vc is None:
            return
        if hasattr(self, 'close_btn') and self.close_btn:
            self.close_btn.config(state=tk.DISABLED)

        future = None
        if not vc.is_single():
            # Merge mode close button: run the highly safe sequential disconnect
            if vc.loop and vc.loop.is_running():
                future = asyncio.run_coroutine_threadsafe(self._disconnect_merged_sequential(vc), vc.loop)
            else:
                logger.error("Event loop not found or not running for merged controller.")
        else:
            # Single mode: standard trigger disconnect
            future = vc.trigger_disconnect()

        # Scheduled on the root window: this block's frames are destroyed as soon as the
        # last slot leaves the UI, which would silently drop the later fault check.
        root = self.window.root
        root.after(self.CLOSE_FORCE_REMOVE_MS,
                   lambda: self._check_close_progress(vc, future))
        root.after(self.CLOSE_BT_FAULT_MS,
                   lambda: self._check_close_bt_fault(vc, future))

    @staticmethod
    def _close_answered(future):
        return future is not None and future.done()

    @staticmethod
    def _uses_system_bluetooth(vc):
        for c in list(getattr(vc, 'controllers', ()) or ()):
            if c.__class__.__name__ not in ("USBHidController", "ESP32S3Controller"):
                return True
        return False

    def _check_close_progress(self, vc, future):
        import discoverer
        if vc not in discoverer.VIRTUAL_CONTROLLERS:
            return
        if self._close_answered(future) and not getattr(vc, 'controllers', None):
            return
        logger.warning(f"Player {getattr(vc, 'player_number', '?')}: X button got no answer "
                       f"in {self.CLOSE_FORCE_REMOVE_MS / 1000:.0f}s; forcing removal")
        # Remember the transport before the slot is torn down.
        vc._close_used_system_bt = self._uses_system_bluetooth(vc)
        discoverer.force_remove_virtual_controller(vc)

    def _check_close_bt_fault(self, vc, future):
        if self._close_answered(future):
            return
        used_bt = getattr(vc, '_close_used_system_bt', None)
        if used_bt is None:
            # The slot left normally before the first check but the disconnect future
            # is still pending: only Bluetooth pads can be stuck in WinRT.
            used_bt = self._uses_system_bluetooth(vc)
        if not used_bt:
            return
        import discoverer
        if discoverer.is_bluetooth_radio_faulted():
            return
        discoverer.mark_bluetooth_radio_fault(
            f"X button disconnect unanswered after {self.CLOSE_BT_FAULT_MS / 1000:.0f}s")
        try:
            self.window.show_centered_message(
                "Bluetooth not responding",
                "The controller was removed, but Windows Bluetooth stopped responding.\n\n"
                "Automatic Bluetooth reconnection is paused so the adapter is not stressed further.\n\n"
                "If Bluetooth settings are missing or Device Manager shows unknown USB devices:\n"
                "1. Shut down the PC.\n"
                "2. Switch off the power supply (or unplug it) for about a minute.\n"
                "3. Start the PC again.\n\n"
                "Installing the latest Bluetooth driver from the chip vendor may also help.")
        except Exception:
            logger.exception("Failed to show the Bluetooth not responding message")

    def load_pictures(self):
        sf = scaling_factor
        
        def load_img(path, w=None, h=None):
            try:
                img = Image.open(get_resource(path))
                if w is None or h is None:
                    orig_w, orig_h = img.size
                    w = _scaled_px(orig_w, scale=sf)
                    h = _scaled_px(orig_h, scale=sf)
                else:
                    w = max(1, int(w))
                    h = max(1, int(h))
                img = img.resize((w, h), Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.ANTIALIAS)
                return ImageTk.PhotoImage(img)
            except Exception as e:
                logger.error(f"Error scaling image {path}: {e}")
                return tk.PhotoImage(file=get_resource(path))
        
        self.joycon2leftandright = load_img("images/joycon2leftandright.png")
        self.joycon2right_sideway = load_img("images/joycon2right_sideway.png")
        self.joycon2left_sideway = load_img("images/joycon2left_sideway.png")
        try:
            self.joycon2right_vertical = load_img("images/joycon2right.png")
            self.joycon2left_vertical = load_img("images/joycon2left.png")
        except Exception:
            self.joycon2right_vertical = self.joycon2right_sideway
            self.joycon2left_vertical = self.joycon2left_sideway
        self.procontroller2 = load_img("images/procontroller2.png")
        self.gamecubecontroller = load_img("images/nsogamecubecontroller.png")

        # Mobapad M12 Pro artwork. The full-size M12 PNGs are ~930px tall, so they are
        # fitted to the same on-screen footprint as the Joy-Con images (130 base px on
        # the long edge) instead of being scaled by the usual 1:1 factor. If any file is
        # missing the attribute is None and _update_controller_image falls back to the
        # regular Joy-Con picture.
        def load_m12_img(path, fit="height", base=130):
            try:
                img = Image.open(get_resource(path))
                orig_w, orig_h = img.size
                if fit == "width":
                    w = _scaled_px(base, scale=sf)
                    h = max(1, int(round(orig_h * w / orig_w)))
                else:
                    h = _scaled_px(base, scale=sf)
                    w = max(1, int(round(orig_w * h / orig_h)))
                img = img.resize((w, h), Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.ANTIALIAS)
                return ImageTk.PhotoImage(img)
            except Exception as e:
                logger.warning(f"M12 image {path} unavailable, using Joy-Con artwork instead: {e}")
                return None

        self.m12left_vertical = load_m12_img("images/m12left.png")
        self.m12right_vertical = load_m12_img("images/m12right.png")
        self.m12left_sideway = load_m12_img("images/m12left_sideway.png", fit="width")
        self.m12right_sideway = load_m12_img("images/m12right_sideway.png", fit="width")
        self.m12leftandright = load_m12_img("images/m12leftandright.png")
        # Mixed merged pairs, named after which half is the M12:
        #   m12leftjoycon2right = M12 left + normal Joy-Con 2 right
        #   m12rightjoycon2left = normal Joy-Con 2 left + M12 right
        self.m12leftjoycon2right = load_m12_img("images/m12leftjoycon2right.png")
        self.m12rightjoycon2left = load_m12_img("images/m12rightjoycon2left.png")
        
        bat_w, bat_h = _scaled_px(28, scale=sf), _scaled_px(14, scale=sf)
        self.battery_h = load_img("images/battery_h.png", bat_w, bat_h)
        self.battery_m = load_img("images/battery_m.png", bat_w, bat_h)
        self.battery_l = load_img("images/battery_l.png", bat_w, bat_h)
        
        self.player_leds = {
            nb: load_img(f"images/player{nb}.png", player_led_width, player_led_height)
            for nb in range(1,5)
        }

    def clearControllerInfo(self):
        for attr in ['controller_label', 'player_led_label', 'close_btn', 'split_btn', 'split_frame', 'merge_btn', 'merge_frame', 'mode_switch', 'gyro_btn_l', 'gyro_btn_r', 'gyro_frame_l', 'gyro_frame_r', 'vibrate_btn', 'vibrate_frame', 'player_row', 'battery_label', 'battery_label2', 'mag_btn_single', 'mag_frame_single', 'mag_btn_l', 'mag_frame_l', 'mag_btn_r', 'mag_frame_r', 'joystick_cal_btn', 'joystick_cal_frame']:
            widget = getattr(self, attr, None)
            if widget is not None:
                if attr in ['controller_label', 'player_row']: widget.pack_forget()
                else: widget.place_forget()

    def get_image_for_battery_level(self, controller: Controller):
        # No accepted input report yet is an unknown state, not low battery.
        # Return None so a reconnect cannot retain a stale icon from a previous
        # controller in this player slot.
        if controller.battery_voltage is None: return None
        if controller.battery_voltage > 3.25: return self.battery_h
        if controller.battery_voltage > 3.125: return self.battery_m
        return self.battery_l

    def _set_battery_image(self, label, controller: Controller):
        image = self.get_image_for_battery_level(controller)
        label.config(image="" if image is None else image)

    def displayControllersInfo(self, virtualController : VirtualController):
        self.current_vc = virtualController
        if not self.controller_label:
            self.controller_label = tk.Label(self.controllers_frame, bg=block_color)
        self.controller_label.pack(fill="none", expand=True)
        self._update_controller_image()

        if not getattr(self, 'close_btn', None):
            self.close_btn = tk.Button(self.controllers_frame, text="X", bg=block_color, fg="#FFFFFF", bd=0, 
                                       relief=tk.FLAT, highlightthickness=0,
                                       font=scale_font(("Arial", 14, "bold")), activebackground="#ff4444", activeforeground="white", 
                                       command=self._on_close_clicked)
        self.close_btn.place(x=controller_frame_size - int(30 * scaling_factor), y=int(5 * scaling_factor), width=int(25 * scaling_factor), height=int(25 * scaling_factor))
        if self.close_btn.cget("state") == tk.DISABLED: self.close_btn.config(state=tk.NORMAL)

        if not getattr(self, 'joystick_cal_btn', None):
            self.joystick_cal_frame = tk.Frame(self.controllers_frame, bg=button_gray)
            self.joystick_cal_btn = tk.Button(
                self.joystick_cal_frame, text="Joysticks Cal",
                font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT,
                highlightthickness=0, bg=button_gray, fg="white",
                command=self._on_joystick_cal_clicked
            )
            self.joystick_cal_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        self.joystick_cal_frame.place(relx=0.5, y=int(125 * scaling_factor), anchor=tk.N)

        if virtualController.is_single():
            if not getattr(self, 'battery_label', None): self.battery_label = tk.Label(self.battery_frame, bg=block_color)
            self.battery_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
            if virtualController.controllers: self._set_battery_image(self.battery_label, virtualController.controllers[0])
            if getattr(self, 'battery_label2', None): self.battery_label2.place_forget()

            if getattr(self, 'mag_frame_l', None): self.mag_frame_l.place_forget()
            if getattr(self, 'mag_frame_r', None): self.mag_frame_r.place_forget()

            c = self.get_single_controller()
            if c is not None and getattr(c.controller_info, 'product_id', 0) != NSO_GAMECUBE_CONTROLLER_PID:
                if not getattr(self, 'mag_btn_single', None):
                    self.mag_frame_single = tk.Frame(self.controllers_frame, bg=button_gray)
                    self.mag_btn_single = tk.Button(self.mag_frame_single, text="Mag Cal", font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT, highlightthickness=0,
                                                    command=lambda: self._on_mag_clicked(self.get_single_controller(), self.mag_btn_single, self.mag_frame_single))
                    self.mag_btn_single.pack()
                
                if getattr(c, 'is_mag_calibrating', False):
                    self.mag_btn_single.config(text="Stop Cal", bg=button_gray, fg="white")
                    self.mag_frame_single.config(bg="#FF8C00")
                else:
                    self.mag_btn_single.config(text="Mag Cal", bg=button_gray, fg="white")
                    self.mag_frame_single.config(bg=button_gray)
                self.mag_btn_single.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                self.mag_frame_single.place(x=int(150 * scaling_factor), y=int(125 * scaling_factor))
            else:
                if getattr(self, 'mag_frame_single', None): self.mag_frame_single.place_forget()
        else:
            if not getattr(self, 'battery_label', None): self.battery_label = tk.Label(self.battery_frame, bg=block_color)
            if not getattr(self, 'battery_label2', None): self.battery_label2 = tk.Label(self.battery_frame, bg=block_color)
            self.battery_label.place(relx=0.4, rely=0.5, anchor=tk.CENTER)
            if len(virtualController.controllers) > 0: self._set_battery_image(self.battery_label, virtualController.controllers[0])
            self.battery_label2.place(relx=0.6, rely=0.5, anchor=tk.CENTER)
            if len(virtualController.controllers) > 1: self._set_battery_image(self.battery_label2, virtualController.controllers[1])

            if getattr(self, 'mag_frame_single', None): self.mag_frame_single.place_forget()

            lc = self.get_left_controller()
            if lc is not None:
                if not getattr(self, 'mag_btn_l', None):
                    self.mag_frame_l = tk.Frame(self.controllers_frame, bg=button_gray)
                    self.mag_btn_l = tk.Button(self.mag_frame_l, text="Mag Cal", font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT, highlightthickness=0,
                                                command=lambda: self._on_mag_clicked(self.get_left_controller(), self.mag_btn_l, self.mag_frame_l))
                    self.mag_btn_l.pack()
                
                if getattr(lc, 'is_mag_calibrating', False):
                    self.mag_btn_l.config(text="Stop Cal", bg=button_gray, fg="white")
                    self.mag_frame_l.config(bg="#FF8C00")
                else:
                    self.mag_btn_l.config(text="Mag Cal", bg=button_gray, fg="white")
                    self.mag_frame_l.config(bg=button_gray)
                self.mag_btn_l.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                self.mag_frame_l.place(x=int(5 * scaling_factor), y=int(125 * scaling_factor))
            else:
                if getattr(self, 'mag_frame_l', None): self.mag_frame_l.place_forget()

            rc = self.get_right_controller()
            if rc is not None:
                if not getattr(self, 'mag_btn_r', None):
                    self.mag_frame_r = tk.Frame(self.controllers_frame, bg=button_gray)
                    self.mag_btn_r = tk.Button(self.mag_frame_r, text="Mag Cal", font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT, highlightthickness=0,
                                                command=lambda: self._on_mag_clicked(self.get_right_controller(), self.mag_btn_r, self.mag_frame_r))
                    self.mag_btn_r.pack()
                
                if getattr(rc, 'is_mag_calibrating', False):
                    self.mag_btn_r.config(text="Stop Cal", bg=button_gray, fg="white")
                    self.mag_frame_r.config(bg="#FF8C00")
                else:
                    self.mag_btn_r.config(text="Mag Cal", bg=button_gray, fg="white")
                    self.mag_frame_r.config(bg=button_gray)
                self.mag_btn_r.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                self.mag_frame_r.place(x=int(150 * scaling_factor), y=int(125 * scaling_factor))
            else:
                if getattr(self, 'mag_frame_r', None): self.mag_frame_r.place_forget()

        global pending_merge_vc_index
        if not virtualController.is_single():
            if not getattr(self, 'split_btn', None):
                self.split_frame = tk.Frame(self.controllers_frame, bg=button_gray)
                self.split_btn = tk.Button(self.split_frame, text="Split", bg=button_gray, fg="white", bd=0,
                                           relief=tk.FLAT, highlightthickness=0,
                                           font=scale_font(("Arial", 10, "bold")), command=self._on_split_clicked)
                self.split_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            self.split_frame.place(x=int(5 * scaling_factor), y=int(5 * scaling_factor))
            if getattr(self, 'merge_btn', None): self.merge_frame.place_forget()
            if getattr(self, 'mode_switch', None): self.mode_switch.place_forget()

            if virtualController.mode != "Switch1":
                if not getattr(self, 'gyro_btn_l', None):
                    self.gyro_frame_l = tk.Frame(self.battery_frame, bg=block_color)
                    self.gyro_frame_r = tk.Frame(self.battery_frame, bg=block_color)
                    self.gyro_btn_l = tk.Button(self.gyro_frame_l, text="L Gyro", font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT, command=lambda: self._on_gyro_side_toggled("Left"))
                    self.gyro_btn_r = tk.Button(self.gyro_frame_r, text="R Gyro", font=scale_font(("Arial", 8, "bold")), bd=0, relief=tk.FLAT, command=lambda: self._on_gyro_side_toggled("Right"))
                    self.gyro_btn_l.pack(); self.gyro_btn_r.pack()
    
                self.gyro_frame_l.place(relx=0.04, rely=0.5, anchor=tk.W)
                self.gyro_frame_r.place(relx=0.96, rely=0.5, anchor=tk.E)
                if getattr(CONFIG, "djg_enabled", False) and getattr(CONFIG, "djg_mode", "Single Side Toggle") != "Switch Gyro Side":
                    self.gyro_frame_l.config(bg=highlight_color if getattr(virtualController, 'djg_left_active', True) else button_gray)
                    self.gyro_frame_r.config(bg=highlight_color if getattr(virtualController, 'djg_right_active', True) else button_gray)
                elif virtualController.active_gyro_side == "Left":
                    self.gyro_frame_l.config(bg=highlight_color)
                    self.gyro_frame_r.config(bg=button_gray)
                else:
                    self.gyro_frame_l.config(bg=button_gray)
                    self.gyro_frame_r.config(bg=highlight_color)
                self.gyro_btn_l.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                self.gyro_btn_r.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                for b in [self.gyro_btn_l, self.gyro_btn_r]: b.config(bg=button_gray, fg="#FFFFFF")
            else:
                if getattr(self, 'gyro_btn_l', None):
                    self.gyro_frame_l.place_forget()
                    self.gyro_frame_r.place_forget()
        else:
            if getattr(self, 'split_frame', None): self.split_frame.place_forget()
            if getattr(self, 'gyro_btn_l', None):
                self.gyro_frame_l.place_forget()
                self.gyro_frame_r.place_forget()

            vc_index = virtualController.player_number - 1
            is_left = virtualController.is_single_joycon_left()
            is_right = virtualController.is_single_joycon_right()

            if is_left or is_right:
                has_opposite = any(vc for vc in VIRTUAL_CONTROLLERS if vc is not None and vc != self.current_vc and 
                                   ((is_left and vc.is_single_joycon_right()) or (is_right and vc.is_single_joycon_left())))

                if has_opposite or pending_merge_vc_index == vc_index:
                    if not getattr(self, 'merge_btn', None):
                        self.merge_frame = tk.Frame(self.controllers_frame, bg=block_color)
                        self.merge_btn = tk.Button(self.merge_frame, fg="white", bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=self._on_merge_clicked)
                        self.merge_btn.pack()
                    self.merge_frame.place(x=int(5 * scaling_factor), y=int(5 * scaling_factor))

                    m_text = "Merge"; m_color = "white"; m_border = block_color; m_pad = 0
                    if pending_merge_vc_index == vc_index:
                        m_text = "Selecting"; m_color = "#FFFFFF"; m_border = highlight_color; m_pad = 2
                    elif pending_merge_vc_index is not None:
                        p_vc = VIRTUAL_CONTROLLERS[pending_merge_vc_index]
                        if p_vc and ((is_left and p_vc.is_single_joycon_right()) or (is_right and p_vc.is_single_joycon_left())):
                            m_text = "Merge"; m_color = "#FFFFFF"; m_border = "#FF8C00"; m_pad = 2

                    self.merge_btn.config(text=m_text, bg=button_gray, fg=m_color)
                    self.merge_frame.config(bg=m_border)
                    self.merge_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor)) # Consistent size
                elif getattr(self, 'merge_btn', None): self.merge_frame.place_forget()

                if virtualController.mode != "Switch1":
                    if not getattr(self, 'mode_switch', None):
                        self.mode_switch = ToggleSwitch(self.battery_frame, ["V", "H"], ["Vertical", "Horizontal"], virtualController.hold_mode, self._on_hold_mode_toggled, block_color)
                        for btn_data in self.mode_switch.buttons:
                            btn_data[0].config(font=scale_font(("Arial", 9, "bold")), width=2, padx=0, pady=0)
                    self.mode_switch.place(relx=0.98, rely=0.5, anchor=tk.E)
                    self.mode_switch.set_value(virtualController.hold_mode)
                else:
                    if getattr(self, 'mode_switch', None): self.mode_switch.place_forget()
            else:
                if getattr(self, 'merge_btn', None): self.merge_frame.place_forget()
                if getattr(self, 'mode_switch', None): self.mode_switch.place_forget()

        if not getattr(self, 'player_row', None):
            self.player_row = tk.Frame(self.main_frame, bg=player_number_bg_color, width=controller_frame_size, height=player_row_height)
            self.player_row.pack_propagate(False)
            self.player_led_label = tk.Label(self.player_row, bg=player_number_bg_color)
            self.vibrate_frame = tk.Frame(self.player_row, bg=button_gray)
            self.vibrate_btn = tk.Button(self.vibrate_frame, text="Ping", bg=button_gray, fg="white", bd=0, relief=tk.FLAT, font=scale_font(("Arial", 9, "bold")), width=5, command=self._on_vibrate_clicked)
            self.vibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        self.player_row.pack(pady=int(10 * scaling_factor))
        self.player_led_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        self.vibrate_frame.place(relx=0.96, rely=0.5, anchor=tk.E)
        self.player_led_label.config(image=self.player_leds[virtualController.player_number])

class CalibrationOverlay:
    def __init__(self, root):
        self.root = root
        self.window = None
        self.lbl_title = None
        self.lbl_msg = None
        self.close_timer = None
        self.profile_window = None
        self.profile_close_timer = None

    def update(self, title, message):
        # We must run this on the main thread. If we are called from a background thread,
        # we schedule it via self.root.after
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.update, title, message)
            return
            
        if self.window is None or not self.window.winfo_exists():
            self._create_window()
            
        # Highlight colors depending on status
        if "started" in message.lower() or "progress" in message.lower() or "stationary" in message.lower():
            color = "#ff9f0a" # Orange
        elif "complete" in message.lower() or "success" in message.lower():
            color = "#30d158" # Green
        elif "cancelled" in message.lower():
            color = "#ff453a" # Red
        else:
            color = "#0a84ff" # Blue
            
        self.lbl_title.config(text=title, fg=color)
        self.lbl_msg.config(text=message)
        
        # Cancel any pending auto-close timer
        if self.close_timer:
            self.root.after_cancel(self.close_timer)
            self.close_timer = None
            
        # Auto close after 3 seconds for final completion / cancellation
        # We do not auto-close on Gyro completion because it has instructions waiting for Mag start
        is_final_complete = "magnetometer calibration complete" in message.lower()
        is_cancelled = "cancelled" in message.lower()
        is_profile = "profile" in title.lower()
        if is_final_complete or is_cancelled or is_profile:
            self.close_timer = self.root.after(3000, self.close)

    def _create_window(self):
        self.window = tk.Toplevel(self.root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.attributes("-alpha", 0.95)
        self.window.configure(bg="#1c1c1e")
        
        screen_width = self.window.winfo_screenwidth()
        screen_height = self.window.winfo_screenheight()
        w, h = int(500 * scaling_factor), int(110 * scaling_factor)
        x = screen_width - w - int(30 * scaling_factor)
        y = screen_height - h - int(70 * scaling_factor) # Bottom-right, staying above the taskbar
        self.window.geometry(f"{w}x{h}+{x}+{y}")
        
        frame = tk.Frame(self.window, bg="#1c1c1e", highlightbackground="#3a3a3c", highlightthickness=2, bd=0)
        frame.pack(fill="both", expand=True)
        
        self.lbl_title = tk.Label(frame, text="Switch 2 Connect", fg="#0a84ff", bg="#1c1c1e", font=scale_font(("Segoe UI", 11, "bold")))
        self.lbl_title.pack(anchor="w", padx=int(20 * scaling_factor), pady=(int(12 * scaling_factor), int(2 * scaling_factor)))
        
        self.lbl_msg = tk.Label(frame, text="", fg="#ffffff", bg="#1c1c1e", font=scale_font(("Segoe UI", 11)), justify="left", wraplength=int(460 * scaling_factor))
        self.lbl_msg.pack(anchor="w", padx=int(20 * scaling_factor), pady=(0, int(12 * scaling_factor)))

    def close(self):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.close)
            return
            
        if self.window and self.window.winfo_exists():
            self.window.destroy()
        self.window = None

    def show_profile_selection(self, prev_name, selected_name, next_name, manual, layout_label, auto_close_ms=None, name_px=0):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.show_profile_selection, prev_name, selected_name, next_name, manual, layout_label, auto_close_ms, name_px)
            return

        CYAN = "#00e5ff"
        GREEN = "#30d158"
        RED = "#ff453a"
        WHITE = "#ffffff"
        BG = "#1c1c1e"

        # Rebuild the window/content only when it doesn't exist or the mode/layout
        # changed. During cycling we only update the three profile-name labels so the
        # window doesn't flicker (title, background and instructions stay put).
        rebuild = (self.profile_window is None or not self.profile_window.winfo_exists()
                   or not hasattr(self, "_profile_sel_lbl")
                   or getattr(self, "_profile_manual", None) != manual
                   or getattr(self, "_profile_layout", None) != layout_label)

        if rebuild:
            if self.profile_window is not None and self.profile_window.winfo_exists():
                self.profile_window.destroy()
            self.profile_window = tk.Toplevel(self.root)
            self.profile_window.overrideredirect(True)
            self.profile_window.attributes("-topmost", True)
            self.profile_window.attributes("-alpha", 0.95)
            self.profile_window.configure(bg=BG)
            self._profile_manual = manual
            self._profile_layout = layout_label

            pad = int(14 * scaling_factor)
            frame = tk.Frame(self.profile_window, bg=BG, highlightbackground="#3a3a3c", highlightthickness=2, bd=0)
            frame.pack(fill="both", expand=True)

            tk.Label(frame, text="Change Profile To", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 11, "bold"))).pack(padx=pad, pady=(int(10 * scaling_factor), int(6 * scaling_factor)))

            self._profile_prev_lbl = tk.Label(frame, text=" ", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 11)))
            self._profile_prev_lbl.pack(padx=pad)

            sel_wrap = tk.Frame(frame, bg=BG, highlightbackground=CYAN, highlightcolor=CYAN, highlightthickness=2, bd=0)
            sel_wrap.pack(pady=int(2 * scaling_factor))
            self._profile_sel_lbl = tk.Label(sel_wrap, text=" ", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 11, "bold")))
            self._profile_sel_lbl.pack(padx=int(6 * scaling_factor), pady=int(1 * scaling_factor))

            self._profile_next_lbl = tk.Label(frame, text=" ", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 11)))
            self._profile_next_lbl.pack(padx=pad)

            if manual:
                tk.Label(frame, text=f"Press {layout_label} Layout", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 10))).pack(pady=(int(8 * scaling_factor), 0))
                row = tk.Frame(frame, bg=BG)
                row.pack(pady=(0, int(10 * scaling_factor)))
                tk.Label(row, text="A button to SELECT", fg=GREEN, bg=BG, font=scale_font(("Segoe UI", 10, "bold"))).pack(side=tk.LEFT)
                tk.Label(row, text=" or ", fg=WHITE, bg=BG, font=scale_font(("Segoe UI", 10))).pack(side=tk.LEFT)
                tk.Label(row, text="B button to CANCEL", fg=RED, bg=BG, font=scale_font(("Segoe UI", 10, "bold"))).pack(side=tk.LEFT)
            else:
                tk.Frame(frame, bg=BG, height=int(8 * scaling_factor)).pack()

            self._profile_prev_lbl.config(text=prev_name or " ")
            self._profile_sel_lbl.config(text=selected_name or " ")
            self._profile_next_lbl.config(text=next_name or " ")

            # Width: 2/3 of the old notification width as a lower bound, widened to fit
            # the longest profile name in the change list (name_px) so cycling never
            # clips or resizes; height fits the content.
            target_w = int(500 * scaling_factor * 2 / 3)
            self.profile_window.update_idletasks()
            w = max(target_w, self.profile_window.winfo_reqwidth(), int(name_px) + int(40 * scaling_factor))
            h = self.profile_window.winfo_reqheight()
            sw = self.profile_window.winfo_screenwidth()
            sh = self.profile_window.winfo_screenheight()
            x = sw - w - int(30 * scaling_factor)
            y = sh - h - int(70 * scaling_factor)
            self.profile_window.geometry(f"{w}x{h}+{x}+{y}")
        else:
            self._profile_prev_lbl.config(text=prev_name or " ")
            self._profile_sel_lbl.config(text=selected_name or " ")
            self._profile_next_lbl.config(text=next_name or " ")

        self.profile_window.lift()

        if self.profile_close_timer:
            self.root.after_cancel(self.profile_close_timer)
            self.profile_close_timer = None
        if auto_close_ms:
            self.profile_close_timer = self.root.after(auto_close_ms, self.close_profile_selection)

    def close_profile_selection(self):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.close_profile_selection)
            return
        if self.profile_close_timer:
            try:
                self.root.after_cancel(self.profile_close_timer)
            except Exception:
                pass
            self.profile_close_timer = None
        if self.profile_window and self.profile_window.winfo_exists():
            self.profile_window.destroy()
        self.profile_window = None

class JoystickCalibrationWizard:
    ROTATE_SECONDS = 10.0
    RELEASE_SECONDS = 3.0
    STILL_BEFORE_COUNTDOWN = 2.0
    MOVE_THRESHOLD = 10
    TOUCH_THRESHOLD = 45

    def __init__(self, root, virtual_controller, on_closed=None):
        self.root = root
        self.virtual_controller = virtual_controller
        self.on_closed = on_closed
        self.closed = False
        self.completed = False
        self.sources = self._build_sources(virtual_controller)
        if not self.sources:
            utils.show_notification("Joysticks Calibration", "No joystick found for this player slot.")
            return
        if any(getattr(source["controller"], "last_input_data", None) is None for source in self.sources):
            utils.show_notification("Joysticks Calibration", "Waiting for joystick input data. Please try again in a moment.")
            return

        self.stage = "rotate"
        self.last_tick = time.perf_counter()
        self.auto_close_timer = None
        self.data = {}
        for source in self.sources:
            sample = self._read_raw(source)
            self.data[source["key"]] = {
                "source": source,
                "rotate_elapsed": 0.0,
                "release_elapsed": 0.0,
                "observed_min": list(sample),
                "observed_max": list(sample),
                "prev": sample,
                "still_since": None,
                "anchor": sample,
                "idle_samples": [],
                "rotate_done": False,
                "release_done": False,
            }
        self._set_controller_flags(True)

        self.window = tk.Toplevel(root)
        self.window.title("Joysticks Calibration")
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.attributes("-alpha", 0.95)
        self.window.resizable(False, False)
        self.window.configure(bg="#1c1c1e")
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        self.frame = tk.Frame(self.window, bg="#1c1c1e", highlightbackground="#3a3a3c", highlightthickness=2, bd=0)
        self.frame.pack(fill="both", expand=True)
        self.title_label = tk.Label(self.frame, text="Joysticks Calibration", fg="#0a84ff", bg="#1c1c1e", font=scale_font(("Segoe UI", 12, "bold")))
        self.title_label.pack(anchor="w", padx=int(20 * scaling_factor), pady=(int(12 * scaling_factor), int(4 * scaling_factor)))
        self.message_label = tk.Label(self.frame, text="", fg="white", bg="#1c1c1e", font=scale_font(("Segoe UI", 11)), justify="center")
        self.message_label.pack(padx=int(20 * scaling_factor), pady=(0, int(10 * scaling_factor)))
        self.grid_frame = tk.Frame(self.frame, bg="#1c1c1e")
        self.grid_frame.pack(padx=int(20 * scaling_factor), pady=(0, int(14 * scaling_factor)))
        self.value_labels = {}
        self._build_counter_grid()
        self._place_notification()
        self._refresh_text()
        self._tick()

    def _set_controller_flags(self, active):
        for controller in getattr(self.virtual_controller, "controllers", []) or []:
            controller.is_joystick_calibrating = active
            controller.back_button_calibration_active = active

    def _build_sources(self, vc):
        sources = []
        for controller in vc.controllers:
            if controller.is_joycon_left():
                sources.append({"controller": controller, "side": "left", "label": "L Joystick", "key": f"{controller.device.address}:left"})
            elif controller.is_joycon_right():
                sources.append({"controller": controller, "side": "right", "label": "R Joystick", "key": f"{controller.device.address}:right"})
            else:
                sources.append({"controller": controller, "side": "right", "label": "R Joystick", "key": f"{controller.device.address}:right"})
                sources.append({"controller": controller, "side": "left", "label": "L Joystick", "key": f"{controller.device.address}:left"})
        side_order = {"left": 0, "right": 1}
        return sorted(sources, key=lambda s: side_order.get(s["side"], 2))

    def _read_raw(self, source):
        input_data = getattr(source["controller"], "last_input_data", None)
        if input_data is None:
            return (2048, 2048)
        attr = "raw_left_stick" if source["side"] == "left" else "raw_right_stick"
        return tuple(int(v) for v in getattr(input_data, attr, (2048, 2048)))

    def _build_counter_grid(self):
        for child in self.grid_frame.winfo_children():
            child.destroy()
        self.value_labels.clear()
        col_count = len(self.sources)
        for idx, source in enumerate(self.sources):
            tk.Label(self.grid_frame, text=source["label"], fg="white", bg="#1c1c1e", font=scale_font(("Segoe UI", 11, "bold")), width=14).grid(row=0, column=idx, padx=int(12 * scaling_factor))
            value = tk.Label(self.grid_frame, text="10", fg="#30d158", bg="#1c1c1e", font=scale_font(("Segoe UI", 18, "bold")), width=8)
            value.grid(row=1, column=idx, padx=int(12 * scaling_factor), pady=(int(4 * scaling_factor), 0))
            self.value_labels[source["key"]] = value
        for idx in range(col_count):
            self.grid_frame.grid_columnconfigure(idx, weight=1)

    def _place_notification(self):
        self.window.update_idletasks()
        w = max(int(430 * scaling_factor), self.window.winfo_reqwidth())
        h = self.window.winfo_reqheight()
        sw = self.window.winfo_screenwidth()
        sh = self.window.winfo_screenheight()
        x = sw - w - int(30 * scaling_factor)
        y = sh - h - int(70 * scaling_factor)
        self.window.geometry(f"{w}x{h}+{x}+{y}")

    def _distance(self, a, b):
        return abs(a[0] - b[0]) + abs(a[1] - b[1])

    def _tick(self):
        if not self.window.winfo_exists():
            return
        now = time.perf_counter()
        dt = min(0.1, max(0.0, now - self.last_tick))
        self.last_tick = now

        if self.stage == "rotate":
            self._tick_rotate(dt)
            if all(item["rotate_done"] for item in self.data.values()):
                self.stage = "release"
                for item in self.data.values():
                    sample = self._read_raw(item["source"])
                    item["prev"] = sample
                    item["anchor"] = sample
                    item["still_since"] = now
                    item["idle_samples"] = []
                self._refresh_text()
        elif self.stage == "release":
            self._tick_release(dt, now)
            if all(item["release_done"] for item in self.data.values()):
                self._finish()
                return

        self._refresh_text()
        self.root.after(50, self._tick)

    def _tick_rotate(self, dt):
        for item in self.data.values():
            if item["rotate_done"]:
                continue
            sample = self._read_raw(item["source"])
            item["observed_min"][0] = min(item["observed_min"][0], sample[0])
            item["observed_min"][1] = min(item["observed_min"][1], sample[1])
            item["observed_max"][0] = max(item["observed_max"][0], sample[0])
            item["observed_max"][1] = max(item["observed_max"][1], sample[1])
            if self._distance(sample, item["prev"]) >= self.MOVE_THRESHOLD:
                item["rotate_elapsed"] += dt
            item["prev"] = sample
            if item["rotate_elapsed"] >= self.ROTATE_SECONDS:
                item["rotate_done"] = True

    def _tick_release(self, dt, now):
        for item in self.data.values():
            if item["release_done"]:
                continue
            sample = self._read_raw(item["source"])
            moved = self._distance(sample, item["prev"]) >= self.MOVE_THRESHOLD
            touched = self._distance(sample, item["anchor"]) >= self.TOUCH_THRESHOLD
            if moved or touched:
                item["still_since"] = None
                item["anchor"] = sample
            elif item["still_since"] is None:
                item["still_since"] = now
                item["anchor"] = sample

            if item["still_since"] is not None and now - item["still_since"] >= self.STILL_BEFORE_COUNTDOWN:
                item["release_elapsed"] += dt
                item["idle_samples"].append(sample)
            item["prev"] = sample
            if item["release_elapsed"] >= self.RELEASE_SECONDS:
                item["release_done"] = True

    def _refresh_text(self):
        if self.stage == "rotate":
            self.message_label.config(text="Please fully rotate both joysticks for 10 seconds each.")
            for key, item in self.data.items():
                text = "Done" if item["rotate_done"] else str(max(0, int(self.ROTATE_SECONDS - item["rotate_elapsed"] + 0.999)))
                self.value_labels[key].config(text=text)
        elif self.stage == "release":
            self.message_label.config(text="Please release and don't touch the joysticks for 3 seconds.")
            for key, item in self.data.items():
                text = "Done" if item["release_done"] else str(max(0, int(self.RELEASE_SECONDS - item["release_elapsed"] + 0.999)))
                self.value_labels[key].config(text=text)

    def _finish(self):
        self.completed = True
        updates_by_controller = {}
        for item in self.data.values():
            source = item["source"]
            samples = item["idle_samples"] or [self._read_raw(source)]
            cx = int(round(sum(s[0] for s in samples) / len(samples)))
            cy = int(round(sum(s[1] for s in samples) / len(samples)))
            cal = {
                "center": [cx, cy],
                "max": [max(1, item["observed_max"][0] - cx), max(1, item["observed_max"][1] - cy)],
                "min": [max(1, cx - item["observed_min"][0]), max(1, cy - item["observed_min"][1])],
            }
            controller = source["controller"]
            updates_by_controller.setdefault(controller, {})[source["side"]] = cal

        store = getattr(CONFIG, "joystick_calibration_data", {}) or {}
        for controller, sides in updates_by_controller.items():
            existing = {}
            keys = controller_calibration_keys(controller)
            normalized_keys = {normalize_calibration_key(key) for key in keys}
            for key in keys:
                if isinstance(store.get(key), dict):
                    existing.update(store[key])
            for key, value in store.items():
                if normalize_calibration_key(key) in normalized_keys and isinstance(value, dict):
                    existing.update(value)
            existing.update(sides)
            for key in keys:
                store[key] = existing
        CONFIG.joystick_calibration_data = store
        CONFIG.save_config()

        for controller in self.virtual_controller.controllers:
            try:
                controller.apply_in_app_joystick_calibration()
            except Exception as e:
                logger.warning(f"Failed to apply joystick calibration for {controller.device.address}: {e}")
        self._set_controller_flags(False)

        for child in self.grid_frame.winfo_children():
            child.destroy()
        self.message_label.config(text="Joysticks calibration done.")
        self.title_label.config(fg="#30d158")
        self._place_notification()
        self.auto_close_timer = self.root.after(3000, self.close)

    def cancel(self):
        self._set_controller_flags(False)
        utils.show_notification("Switch 2 Connect", "Calibration cancelled.")
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if not self.completed:
            self._set_controller_flags(False)
        if self.auto_close_timer:
            try:
                self.root.after_cancel(self.auto_close_timer)
            except Exception:
                pass
            self.auto_close_timer = None
        if getattr(self, "window", None) and self.window.winfo_exists():
            self.window.destroy()
        if self.on_closed is not None:
            self.on_closed(self)

class GCTriggerCalibrationWizard:
    def __init__(self, root, gc_controller):
        self.root = root
        self.gc_controller = gc_controller
        self.window = tk.Toplevel(root)
        self.window.title("GameCube Trigger Calibration")
        w, h = int(450 * scaling_factor), int(180 * scaling_factor)
        self.window.geometry(f"{w}x{h}")
        self.window.attributes("-topmost", True)
        self.window.configure(bg=background_color)
        
        self.step = 0
        self.min_l = 36
        self.bump_l = 190
        self.max_l = 240
        self.min_r = 36
        self.bump_r = 190
        self.max_r = 240

        self.title_label = tk.Label(self.window, text="Step 1: Base State", font=scale_font(("Arial", 14, "bold")), bg=background_color, fg=highlight_color)
        self.title_label.pack(pady=(int(10 * scaling_factor), 0))

        self.desc_label = tk.Label(self.window, text="Release both triggers completely and wait a moment.\nThen click Next.", font=scale_font(("Arial", 11)), bg=background_color, fg="white", wraplength=int(400 * scaling_factor))
        self.desc_label.pack(pady=int(10 * scaling_factor))

        self.val_label = tk.Label(self.window, text="L: 0 | R: 0", font=scale_font(("Arial", 10)), bg=background_color, fg="#888888")
        self.val_label.pack(pady=(0, int(10 * scaling_factor)))

        self.btn_frame = tk.Frame(self.window, bg=background_color)
        self.btn_frame.pack()

        self.cancel_btn = tk.Button(self.btn_frame, text="Cancel", font=scale_font(("Arial", 10)), bg=button_gray, fg="white", bd=0, command=self.close)
        self.cancel_btn.pack(side=tk.LEFT, padx=int(10 * scaling_factor))

        self.next_btn = tk.Button(self.btn_frame, text="Next", font=scale_font(("Arial", 10, "bold")), bg=highlight_color, fg="black", bd=0, command=self.on_next)
        self.next_btn.pack(side=tk.LEFT, padx=int(10 * scaling_factor))

        self.update_loop()

    def update_loop(self):
        if not self.window.winfo_exists():
            return
        if hasattr(self.gc_controller, 'last_input_data') and self.gc_controller.last_input_data:
            l = self.gc_controller.last_input_data.left_trigger_raw
            r = self.gc_controller.last_input_data.right_trigger_raw
            self.val_label.config(text=f"L: {l} | R: {r}")
            
            if self.step == 0:
                self.min_l = l
                self.min_r = r
            elif self.step == 1:
                if l > self.bump_l: self.bump_l = l
            elif self.step == 2:
                if l > self.max_l: self.max_l = l
            elif self.step == 3:
                if r > self.bump_r: self.bump_r = r
            elif self.step == 4:
                if r > self.max_r: self.max_r = r

        self.root.after(50, self.update_loop)

    def on_next(self):
        if self.step == 0:
            self.step = 1
            self.title_label.config(text="Step 2: Left Trigger (Bump)")
            self.desc_label.config(text="Press the LEFT trigger down just until you feel the click (bump).\nHold it there and click Next.")
            self.bump_l = 0
        elif self.step == 1:
            self.step = 2
            self.title_label.config(text="Step 3: Left Trigger (Max)")
            self.desc_label.config(text="Fully press the LEFT trigger all the way down past the click.\nWhile holding it down, click Next.")
            self.max_l = 0
        elif self.step == 2:
            self.step = 3
            self.title_label.config(text="Step 4: Right Trigger (Bump)")
            self.desc_label.config(text="Press the RIGHT trigger down just until you feel the click (bump).\nHold it there and click Next.")
            self.bump_r = 0
        elif self.step == 3:
            self.step = 4
            self.title_label.config(text="Step 5: Right Trigger (Max)")
            self.desc_label.config(text="Fully press the RIGHT trigger all the way down past the click.\nWhile holding it down, click Finish.")
            self.max_r = 0
            self.next_btn.config(text="Finish")
        elif self.step == 4:
            CONFIG.gc_trigger_calibration_data[self.gc_controller.device.address] = [self.min_l, self.bump_l, self.max_l, self.min_r, self.bump_r, self.max_r]
            CONFIG.save_config()
            logger.info(f"Saved GC Trigger Calibration for {self.gc_controller.device.address}: {CONFIG.gc_trigger_calibration_data[self.gc_controller.device.address]}")
            from tkinter import messagebox
            messagebox.showinfo("Success", "GameCube Trigger Calibration saved successfully!")
            self.close()

    def close(self):
        if self.window and self.window.winfo_exists():
            self.window.destroy()

class ControllerWindow:
    def __init__(self):
        self._ui_base_thread_priority = _get_current_thread_priority()
        initial_power_saving_mode = getattr(CONFIG, "power_saving_mode", "Off")
        if initial_power_saving_mode in ("Auto", "Full"):
            self._apply_power_saving_ui_priority(initial_power_saving_mode)
        self.root = None
        self.main_frame = None
        self.settings_frame = None
        self.no_controllers = True
        self.message_queue = queue.Queue()
        self.quit_event = threading.Event()
        self.discoverer_callback = None
        self.power_listener = PowerListener(self.handle_power_event)
        self.last_width = CONFIG.window_width
        self.last_height = CONFIG.window_height
        self.last_x = CONFIG.window_x
        self.last_y = CONFIG.window_y
        self._ui_monitor_handle = None
        self._ui_monitor_signature = None
        self._ui_window_dpi = None
        self._dpi_independent_client_size = None
        self._dpi_independent_outer_size = None
        self._dpi_independent_outer_position = None
        self._width_reconcile_after_id = None
        self._monitor_check_after_id = None
        self._dynamic_scale_in_progress = False
        self._dynamic_widget_baselines = weakref.WeakKeyDictionary()
        self.last_foreground_app_path = None
        self.app_profile_poll_suspended = False
        self.app_profile_switching = False
        self.mag_tester_window = None
        self.mag_tester_refresh_after_id = None
        self.mag_tester_values = {}
        self.mag_tester_last_recording = None
        self.mag_tester_stop_pending = False
        self.esp32s3_bridge_status = None
        self.esp32s3_detected = False
        # Wired USB Pro Controller 2 detection (drives the HidHide button visibility).
        self.wired_pro2_detected = False
        # PIDs of the wired pads currently connected, so every wired label names the
        # controller actually plugged in rather than assuming a Pro Controller 2.
        self.wired_controller_pids = []
        self._hidhide_installed_cached = False
        self._wired_pro2_refresh_running = False
        self._wired_pro2_prompt_shown = False
        self.wired_device_event_queue = queue.Queue()
        self.wired_device_listener = WiredDeviceChangeListener(self.wired_device_event_queue)
        self._wired_device_change_after_id = None
        self._esp32s3_refresh_running = False
        self._esp32s3_auto_firmware_running = False
        self._esp32s3_auto_firmware_attempted = set()
        self._esp32s3_current_seen = False
        # Mirrors esp32s3_detected as seen by the periodic status timer. Must be kept
        # in sync whenever detection state is set elsewhere (startup / post-flash
        # resume), otherwise the timer misreads the first poll as a fresh plug-in
        # event and needlessly restarts the discoverer, dropping a live controller.
        self._esp32s3_was_detected = False
        # True while a firmware flash + replug window is in progress. While set, the
        # periodic status timer must NOT open the COM port, otherwise it collides
        # with esptool during the flash and holds the port open during the replug,
        # forcing the user to restart the app to clear the occupancy.
        self._esp32s3_firmware_busy = False
        self.active_joystick_calibration_wizards = {}
        
        import utils
        utils.change_profile_callback = self.on_cycle_profile
        utils.switch_profile_callback = self.on_profile_combo_switch
        utils.profile_nav_callback = self.on_profile_nav
        utils.profile_confirm_callback = self.on_profile_confirm
        utils.profile_cancel_callback = self.on_profile_cancel
        utils.force_ui_update_callback = self.force_refresh_player_slots

    def center_window_on_root(self, window, width, height):
        """Center a child window over the main window in screen coordinates.

        Tk's ``winfo_x/y`` can be relative to the window-manager frame and a new
        Toplevel may be repositioned again when it is first mapped.  Driver
        install/uninstall dialogs are especially likely to hit that race because
        they are created immediately before an elevated process is launched.
        Use root screen coordinates, then repeat the placement after mapping.
        """
        width = max(1, int(width))
        height = max(1, int(height))
        anchor = {"x": None, "y": None}
        pixel_anchor = {"x": None, "y": None}

        def top_level_hwnd(widget):
            try:
                hwnd = widget.winfo_id()
                root_hwnd = ctypes.windll.user32.GetAncestor(hwnd, 2)  # GA_ROOT
                return root_hwnd or hwnd
            except (tk.TclError, AttributeError, OSError):
                return None

        def capture_physical_root_center():
            """Return the main-window center in Win32 physical screen pixels."""
            hwnd = top_level_hwnd(self.root)
            rect = wintypes.RECT()
            try:
                valid = (
                    hwnd and
                    not ctypes.windll.user32.IsIconic(hwnd) and
                    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)) and
                    rect.right > rect.left and rect.bottom > rect.top and
                    rect.left > -10000 and rect.top > -10000
                )
                if valid:
                    center = ((rect.left + rect.right) // 2,
                              (rect.top + rect.bottom) // 2)
                    self._last_main_window_center_px = center
                    return center
            except (AttributeError, OSError):
                pass
            return getattr(self, "_last_main_window_center_px", None)

        def place():
            try:
                if not window.winfo_exists() or not self.root.winfo_exists():
                    return
                self.root.update_idletasks()
                window.update_idletasks()

                if pixel_anchor["x"] is None:
                    physical_center = capture_physical_root_center()
                    if physical_center:
                        pixel_anchor["x"], pixel_anchor["y"] = physical_center

                # Capture the main-window centre once, before an elevation request
                # can temporarily minimize/deactivate it. During the UAC transition
                # Windows may report coordinates around -32000; recalculating from
                # those values moved the progress window to the desktop's top-left.
                if anchor["x"] is None:
                    rx = self.root.winfo_rootx()
                    ry = self.root.winfo_rooty()
                    rw = max(1, self.root.winfo_width())
                    rh = max(1, self.root.winfo_height())
                    try:
                        root_state = self.root.state()
                    except tk.TclError:
                        root_state = "withdrawn"

                    # Preserve the last known centre across the complete driver
                    # operation. Result dialogs are created only after the UAC
                    # process exits, when the root can still be iconic and report
                    # an unusable position. A per-dialog cache is not sufficient.
                    root_position_valid = (
                        root_state not in ("iconic", "withdrawn") and
                        rx > -10000 and ry > -10000 and rw > 1 and rh > 1
                    )
                    if root_position_valid:
                        anchor["x"] = rx + rw // 2
                        anchor["y"] = ry + rh // 2
                        self._last_main_window_center = (anchor["x"], anchor["y"])
                    else:
                        cached_center = getattr(self, "_last_main_window_center", None)
                        if cached_center:
                            anchor["x"], anchor["y"] = cached_center
                        else:
                            # Last-resort recovery for a first dialog opened while
                            # the root is already minimized: use the normal (restored)
                            # rectangle retained by the Windows window manager.
                            hwnd = self.get_root_hwnd()
                            placement = WINDOWPLACEMENT()
                            placement.length = ctypes.sizeof(WINDOWPLACEMENT)
                            if hwnd and ctypes.windll.user32.GetWindowPlacement(
                                    hwnd, ctypes.byref(placement)):
                                rect = placement.rcNormalPosition
                                anchor["x"] = (rect.left + rect.right) // 2
                                anchor["y"] = (rect.top + rect.bottom) // 2
                                self._last_main_window_center = (anchor["x"], anchor["y"])
                            else:
                                anchor["x"] = rx + rw // 2
                                anchor["y"] = ry + rh // 2
                x = anchor["x"] - width // 2
                y = anchor["y"] - height // 2

                # Keep the complete dialog visible on the same virtual desktop as
                # the main window while preserving its center whenever possible.
                try:
                    # Tk can report only the primary monitor as its vroot on
                    # Windows. System metrics cover the complete multi-monitor
                    # desktop, including monitors with negative coordinates.
                    virtual_x = ctypes.windll.user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
                    virtual_y = ctypes.windll.user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
                    virtual_w = ctypes.windll.user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
                    virtual_h = ctypes.windll.user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
                except (AttributeError, OSError):
                    virtual_x = self.root.winfo_vrootx()
                    virtual_y = self.root.winfo_vrooty()
                    virtual_w = self.root.winfo_vrootwidth()
                    virtual_h = self.root.winfo_vrootheight()
                if virtual_w > 1 and virtual_h > 1:
                    x = min(max(x, virtual_x), virtual_x + virtual_w - width)
                    y = min(max(y, virtual_y), virtual_y + virtual_h - height)

                window.geometry(f"{width}x{height}+{x}+{y}")
                window.lift(self.root)

                # Tk geometry coordinates can be logical pixels while Win32 window
                # rectangles use physical pixels. On mixed-DPI desktops that sent
                # dialogs to (0, 0). Apply the final position in one coordinate
                # system using the actual decorated dialog size.
                dialog_hwnd = top_level_hwnd(window)
                dialog_rect = wintypes.RECT()
                if (pixel_anchor["x"] is not None and dialog_hwnd and
                        ctypes.windll.user32.GetWindowRect(
                            dialog_hwnd, ctypes.byref(dialog_rect))):
                    outer_w = max(1, dialog_rect.right - dialog_rect.left)
                    outer_h = max(1, dialog_rect.bottom - dialog_rect.top)
                    physical_x = pixel_anchor["x"] - outer_w // 2
                    physical_y = pixel_anchor["y"] - outer_h // 2
                    ctypes.windll.user32.SetWindowPos(
                        dialog_hwnd, 0, physical_x, physical_y, 0, 0,
                        0x0001 | 0x0004 | 0x0010,  # NOSIZE | NOZORDER | NOACTIVATE
                    )
            except (tk.TclError, RuntimeError, OSError, ValueError, ctypes.ArgumentError):
                pass

        place()
        # The window manager may add borders or apply DPI scaling at first map.
        # Re-center on the next idle cycle and once more after that settles.
        try:
            window.after_idle(place)
            window.after(50, place)
        except (tk.TclError, RuntimeError):
            pass

    def start_joystick_calibration_from_callback(self, virtual_controller):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.start_joystick_calibration_from_callback, virtual_controller)
            return
        if virtual_controller is None or not getattr(virtual_controller, "controllers", None):
            utils.show_notification("Joysticks Calibration", "No joystick found for this player slot.")
            return
        if getattr(self, "calibration_overlay", None):
            self.calibration_overlay.close()
        key = id(virtual_controller)
        existing = self.active_joystick_calibration_wizards.get(key)
        if existing is not None and not getattr(existing, "closed", False):
            existing.cancel()
        wizard = JoystickCalibrationWizard(
            self.root,
            virtual_controller,
            on_closed=lambda w, k=key: self.active_joystick_calibration_wizards.pop(k, None)
        )
        if getattr(wizard, "window", None) is not None:
            self.active_joystick_calibration_wizards[key] = wizard

    def cancel_joystick_calibration_from_callback(self, virtual_controller):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.cancel_joystick_calibration_from_callback, virtual_controller)
            return
        key = id(virtual_controller) if virtual_controller is not None else None
        wizard = self.active_joystick_calibration_wizards.get(key)
        if wizard is not None and not getattr(wizard, "closed", False):
            wizard.cancel()
            return
        if virtual_controller is not None:
            for controller in getattr(virtual_controller, "controllers", []) or []:
                controller.is_joystick_calibrating = False
                controller.back_button_calibration_active = False
        utils.show_notification("Switch 2 Connect", "Calibration cancelled.")

    def cancel_all_calibration_after_profile_switch(self):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.cancel_all_calibration_after_profile_switch)
            return
        calibration_active = False
        for wizard in list(getattr(self, "active_joystick_calibration_wizards", {}).values()):
            if wizard is not None and not getattr(wizard, "closed", False):
                calibration_active = True
                wizard.cancel()
        getattr(self, "active_joystick_calibration_wizards", {}).clear()
        for vc in getattr(self, "current_controllers", []) or []:
            for controller in getattr(vc, "controllers", []) or []:
                if (getattr(controller, "is_calibration_counting_down", False) or
                        getattr(controller, "is_calibrating", False) or
                        getattr(controller, "is_mag_calibration_waiting", False) or
                        getattr(controller, "is_mag_calibrating", False) or
                        getattr(controller, "is_joystick_calibrating", False) or
                        getattr(controller, "back_button_calibration_active", False)):
                    calibration_active = True
                cancel = getattr(controller, "cancel_back_button_calibration_state", None)
                if callable(cancel):
                    cancel()
                else:
                    controller.is_calibration_counting_down = False
                    controller.is_calibrating = False
                    controller.is_mag_calibration_waiting = False
                    controller.is_mag_calibrating = False
                    controller.is_joystick_calibrating = False
                    controller.back_button_calibration_active = False
                    controller.prev_calibration = False
        if calibration_active and getattr(self, "calibration_overlay", None):
            self.calibration_overlay.close()

    def get_root_hwnd(self):
        return _top_level_hwnd(self.root)

    def show_centered_dialog(self, title, message, buttons=("OK",), default=None):
        if threading.current_thread() != threading.main_thread():
            done = threading.Event()
            result = {"value": default or buttons[-1]}

            def run_on_ui_thread():
                try:
                    result["value"] = self.show_centered_dialog(title, message, buttons, default)
                finally:
                    done.set()

            try:
                self.root.after(0, run_on_ui_thread)
                done.wait()
            except RuntimeError:
                pass
            return result["value"]

        dialog_w = int(500 * scaling_factor)
        extra_lines = message.count("\n") + max(0, len(message) // 70)
        dialog_h = max(int(150 * scaling_factor), min(int(280 * scaling_factor), int((135 + extra_lines * 18) * scaling_factor)))
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        dialog.grab_set()
        self.center_window_on_root(dialog, dialog_w, dialog_h)

        result = {"value": default or buttons[-1]}

        tk.Label(
            dialog,
            text=message,
            fg="white",
            bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")),
            justify=tk.CENTER,
            wraplength=int(440 * scaling_factor),
        ).pack(padx=int(24 * scaling_factor), pady=(int(24 * scaling_factor), int(12 * scaling_factor)), fill=tk.BOTH, expand=True)

        button_frame = tk.Frame(dialog, bg="#1E1E1E")
        button_frame.pack(pady=(0, int(18 * scaling_factor)))

        def close(value):
            result["value"] = value
            dialog.grab_release()
            dialog.destroy()

        for button_text in buttons:
            frame = tk.Frame(button_frame, bg=button_gray)
            frame.pack(side=tk.LEFT, padx=int(6 * scaling_factor))
            btn = tk.Button(
                frame,
                text=button_text,
                bg=button_gray,
                fg=text_color,
                bd=0,
                relief=tk.FLAT,
                font=scale_font(("Arial", 10, "bold")),
                width=8,
                command=lambda value=button_text: close(value),
            )
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            if button_text == (default or buttons[-1]):
                btn.focus_set()

        dialog.protocol("WM_DELETE_WINDOW", lambda: close(default or buttons[-1]))
        self.root.wait_window(dialog)
        return result["value"]

    def ask_centered_yes_no(self, title, message):
        return self.show_centered_dialog(title, message, ("Yes", "No"), "No") == "Yes"

    def show_centered_message(self, title, message):
        self.show_centered_dialog(title, message, ("OK",), "OK")

    def refresh_esp32s3_status(self):
        try:
            try:
                from usb_serial_bridge import detect_bridge
                status = detect_bridge()
                self.esp32s3_bridge_status = status
            except Exception:
                self.esp32s3_bridge_status = None
            self.esp32s3_detected = bool(self.esp32s3_bridge_status and self.esp32s3_bridge_status.board_present)
        except Exception as e:
            logger.debug(f"ESP32-S3 status refresh failed: {e}")
            self.esp32s3_bridge_status = None
            self.esp32s3_detected = False
        self.update_driver_buttons_visibility()
        return self.esp32s3_bridge_status

    def _run_poll_worker(self, fn):
        """Run a recurring background poll job on a small set of persistent daemon threads.

        Tcl allocates a per-thread Win32 event the first time a thread calls into Tk
        (e.g. ``root.after``) and never frees it when the thread exits. Spawning a fresh
        thread for every 5 s status poll therefore leaked ~0.4 event handles per second
        (100k+ after a few days). Reusing the same threads caps it at one per thread.
        """
        q = getattr(self, '_poll_job_queue', None)
        if q is None:
            q = self._poll_job_queue = queue.Queue()

            def _loop():
                while True:
                    job = q.get()
                    try:
                        job()
                    except Exception as e:
                        logger.debug(f"Background poll job failed: {e}")

            # Two threads so a slow ESP32-S3 COM probe can't stall the wired-pad poll.
            for i in range(2):
                threading.Thread(target=_loop, name=f"GuiPollWorker{i}", daemon=True).start()
        q.put(fn)

    def refresh_esp32s3_status_async(self):
        if getattr(self, '_esp32s3_refresh_running', False) or getattr(self, 'is_quitting', False):
            return
        # The completed-flash dialog owns unplug detection until it and the
        # ESP32-S3 button can be removed in one UI transaction.
        if getattr(self, '_esp32s3_waiting_for_removal', False):
            return
        # Never probe the COM port while a firmware flash / replug is in progress —
        # doing so collides with esptool and re-occupies the port during replug.
        if getattr(self, '_esp32s3_firmware_busy', False):
            return
        self._esp32s3_refresh_running = True

        def worker():
            status = None
            detected = False
            try:
                from usb_serial_bridge import detect_bridge
                status = detect_bridge()
                detected = bool(status and status.board_present)
            except Exception as e:
                logger.debug(f"ESP32-S3 async status refresh failed: {e}")

            def apply_status():
                self._esp32s3_refresh_running = False
                if getattr(self, 'is_quitting', False):
                    return
                was_current = self._esp32s3_current_seen
                was_detected = getattr(self, '_esp32s3_was_detected', False)

                # If the bridge was recently ready and the new probe returns
                # "no firmware" (board still physically present), this is almost
                # certainly a transient PermissionError because the discoverer's
                # shared_client is holding the COM port open. Discarding the
                # result keeps Boot-mode detection confined to the firmware-flash
                # UI and prevents it from disrupting any connection logic.
                # Exception: OTG-only boards have no CDC serial port for the
                # discoverer to hold open, so a firmware_installed=False probe
                # on OTG is a genuine boot+reset event and must not be discarded.
                if (was_current
                        and status
                        and getattr(status, 'board_present', False)
                        and not getattr(status, 'firmware_installed', False)
                        and not getattr(status, 'otg_only', False)):
                    return  # transient probe failure — keep previous state

                self.esp32s3_bridge_status = status
                self.esp32s3_detected = detected
                self._esp32s3_was_detected = detected
                self._esp32s3_current_seen = bool(status and getattr(status, "bridge_ready", False))
                self.update_driver_buttons_visibility()
                self.maybe_auto_update_esp32s3_firmware(status)
                discoverer_running = bool(
                    getattr(self, 'discoverer_thread', None)
                    and self.discoverer_thread
                    and self.discoverer_thread.is_alive()
                )
                # Never tear down a live bridge session: if a controller is already
                # connected, a restart would disconnect it. A transient status-probe
                # timeout can briefly drop bridge_ready and make it look like the
                # bridge "just became ready" again on the next poll — restarting then
                # would kick the user's controller mid-use.
                has_live_controllers = any(
                    vc is not None for vc in getattr(self, 'current_controllers', []) or []
                )

                # Restart discoverer if bridge became ready OR if board was just plugged
                # in — but only when no controller is currently connected.
                if (((self._esp32s3_current_seen and not was_current) or (detected and not was_detected))
                        and discoverer_running and not has_live_controllers):
                    logger.info("ESP32-S3 state changed. Restarting discoverer...")
                    # Pause this 5 s status timer while the discoverer (re)opens the
                    # bridge COM port. Otherwise a transient detect_bridge probe from a
                    # later tick races the discoverer's persistent open on the freshly
                    # hot-plugged port and one side gets "port occupied" — which is why
                    # plugging the ESP32-S3 in AFTER launch failed but before launch
                    # worked. Resume probing once the open window has passed.
                    self._esp32s3_firmware_busy = True

                    def _hotplug_restart():
                        try:
                            self.start_discoverer_thread()
                        finally:
                            self.root.after(4000, lambda: setattr(self, '_esp32s3_firmware_busy', False))

                    self.root.after(100, _hotplug_restart)

            try:
                self.root.after(0, apply_status)
            except RuntimeError:
                self._esp32s3_refresh_running = False

        self._run_poll_worker(worker)

    def maybe_auto_update_esp32s3_firmware(self, status, on_complete=None):
        # Never auto-flash via OTG: esptool requires manual BOOT button hold on native USB
        if getattr(status, "otg_only", False):
            return False
        if (
            not status
            or not getattr(status, "board_present", False)
            or not getattr(status, "firmware_update_required", False)
            or not getattr(status, "status_text", "")
            or not getattr(status, "firmware_version", "")
            or getattr(self, "_esp32s3_auto_firmware_running", False)
            or getattr(self, "is_quitting", False)
        ):
            return False

        serial_port = getattr(status, "serial_port", None)
        if not serial_port:
            logger.warning("ESP32-S3 firmware update is required, but CH343 flashing port was not detected.")
            return False

        attempt_key = (
            serial_port.port,
            getattr(status, "firmware_version", ""),
            getattr(status, "firmware_mode", ""),
            getattr(status, "expected_version", ""),
        )
        if attempt_key in self._esp32s3_auto_firmware_attempted:
            return False
        self._esp32s3_auto_firmware_attempted.add(attempt_key)
        self._esp32s3_auto_firmware_running = True

        discoverer_was_running = bool(
            getattr(self, 'discoverer_thread', None)
            and self.discoverer_thread
            and self.discoverer_thread.is_alive()
        )
        if discoverer_was_running:
            self.stop_discoverer_thread()

        def completed(ok):
            self._esp32s3_auto_firmware_running = False

            def resume():
                # Reopen the port only after the device re-enumerates post-replug.
                self._esp32s3_firmware_busy = False
                self.start_discoverer_thread()

            if on_complete:
                self._esp32s3_firmware_busy = False
                self.refresh_esp32s3_status_async()
                on_complete(ok)
            elif ok or discoverer_was_running:
                if ok:
                    # Keep the COM port free while the user replugs; resume once current.
                    self.root.after(1000, lambda: self.wait_for_current_esp32s3_then(resume))
                else:
                    self._esp32s3_firmware_busy = False
                    self.refresh_esp32s3_status_async()
                    self.root.after(0, self.start_discoverer_thread)
            else:
                self._esp32s3_firmware_busy = False
                self.refresh_esp32s3_status_async()

        logger.info(
            "ESP32-S3 firmware update required: current version=%s mode=%s expected=%s",
            getattr(status, "firmware_version", ""),
            getattr(status, "firmware_mode", ""),
            getattr(status, "expected_version", ""),
        )
        self.run_esp32s3_firmware_task("install", auto=True, status=status, on_complete=completed)
        return True

    def wait_for_current_esp32s3_then(self, callback, attempts=24):
        if getattr(self, "is_quitting", False):
            return

        def worker(remaining):
            status = None
            try:
                from usb_serial_bridge import detect_bridge
                status = detect_bridge()
            except Exception as e:
                logger.debug(f"Waiting for ESP32-S3 firmware HID failed: {e}")

            def apply_status():
                if getattr(self, "is_quitting", False):
                    return
                self.esp32s3_bridge_status = status
                board_present = bool(status and getattr(status, "board_present", False))
                self.esp32s3_detected = board_present
                self._esp32s3_was_detected = board_present
                self._esp32s3_current_seen = bool(status and getattr(status, "bridge_ready", False))
                self.update_driver_buttons_visibility()
                if self._esp32s3_current_seen or remaining <= 0:
                    callback()
                elif not board_present:
                    # ESP32 fully disconnected — clear state and fall back to System BLE immediately
                    self.esp32s3_bridge_status = None
                    self.esp32s3_detected = False
                    self._esp32s3_was_detected = False
                    self.update_driver_buttons_visibility()
                    callback()
                else:
                    self.root.after(500, lambda: self.wait_for_current_esp32s3_then(callback, remaining - 1))

            try:
                self.root.after(0, apply_status)
            except RuntimeError:
                pass

        threading.Thread(target=worker, args=(attempts,), daemon=True).start()

    def wait_for_esp32s3_removal_then(self, callback, should_continue=None,
                                      consecutive_missing=0, saw_absent=False):
        """Close the completed-flash dialog on unplug or replug initialization.

        Two consecutive absent samples avoid treating a transient detection failure
        during post-flash USB settling as a physical removal.  If the board returns
        after an observed absence, its first detected state is the replug
        initialization stage and closes the dialog immediately.
        """
        if getattr(self, "is_quitting", False):
            return
        if should_continue is not None and not should_continue():
            return

        def worker(previous_missing):
            status = None
            detection_failed = False
            try:
                from usb_serial_bridge import detect_bridge
                status = detect_bridge()
            except Exception as e:
                detection_failed = True
                logger.debug(f"Waiting for ESP32-S3 removal failed: {e}")

            def apply_status():
                if getattr(self, "is_quitting", False):
                    return
                if should_continue is not None and not should_continue():
                    return
                board_present = bool(status and getattr(status, "board_present", False))
                missing = previous_missing + 1 if not board_present else 0
                replug_initializing = bool(
                    not detection_failed and board_present and saw_absent)
                confirmed_removed = bool(
                    not detection_failed and not board_present and missing >= 2)
                if replug_initializing or confirmed_removed:
                    self._esp32s3_waiting_for_removal = False
                    self.esp32s3_bridge_status = status if replug_initializing else None
                    self.esp32s3_detected = replug_initializing
                    self._esp32s3_was_detected = replug_initializing
                    # bridge_ready only means the firmware answered its status probe.
                    # Runtime readiness is established later by discoverer after it
                    # opens CDC and sends "scan on"; keep this edge unconsumed here.
                    self._esp32s3_current_seen = False
                    self.update_driver_buttons_visibility()
                    callback("reinserted" if replug_initializing else "removed", status)
                    return
                self.root.after(
                    500,
                    lambda: self.wait_for_esp32s3_removal_then(
                        callback, should_continue, missing,
                        saw_absent or (not detection_failed and not board_present)))

            try:
                self.root.after(0, apply_status)
            except RuntimeError:
                pass

        threading.Thread(target=worker, args=(consecutive_missing,), daemon=True).start()

    def run_esp32s3_firmware_task(self, action, auto=False, status=None, on_complete=None):
        from tkinter import messagebox
        try:
            from usb_serial_bridge import ESP32S3_LABEL, flash_firmware
        except Exception:
            ESP32S3_LABEL = "ESP32-S3 CDC"
            flash_firmware = None
        
        # COM Port Release Protection Mechanism
        # Mark firmware busy BEFORE stopping discovery so the 5 s status timer can't
        # sneak in a COM-port probe between stop and flash (which would block esptool
        # or re-occupy the port across the replug).
        self._esp32s3_firmware_busy = True
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()

        # Run emergency cleanup to close all virtual controller handles
        from discoverer import emergency_cleanup
        emergency_cleanup()

        # Explicitly release every open serial client BEFORE flashing so esptool gets
        # exclusive access to the COM port. The discoverer's own shutdown should have
        # closed the shared client, but a lingering handle here is exactly what leaves
        # the port "occupied" after install and forces an app restart.
        try:
            from usb_serial_bridge import close_all_clients
            close_all_clients()
        except Exception:
            pass

        status = status or self.refresh_esp32s3_status()
        if not status or not status.serial_port:
            self._esp32s3_firmware_busy = False
            if discoverer_was_running:
                self.start_discoverer_thread()
            messagebox.showerror(
                ESP32S3_LABEL,
                "Could not find the ESP32-S3 N16R8 CH343/COM flashing port.\nConnect the flashing Type-C/CH343P port and try again."
            )
            return

        title_map = {
            "install": "Installing ESP32-S3 N16R8 Firmware",
            "repair": "Repairing ESP32-S3 N16R8 Firmware",
            "delete": "Deleting ESP32-S3 N16R8 Firmware",
        }
        verb_map = {
            "install": "installing",
            "repair": "repairing",
            "delete": "deleting",
        }

        progress_win = tk.Toplevel(self.root)
        progress_win.title(title_map.get(action, "ESP32-S3 N16R8 Firmware"))
        progress_win.geometry(f"{int(460 * scaling_factor)}x{int(150 * scaling_factor)}+180+180")
        progress_win.resizable(False, False)
        progress_win.config(bg="#1E1E1E")
        progress_win.transient(self.root)
        progress_win.grab_set()

        label = tk.Label(
            progress_win,
            text=f"{ESP32S3_LABEL}: {verb_map.get(action, 'working')} firmware on {status.serial_port.port}...",
            fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")),
            wraplength=int(420 * scaling_factor),
            justify=tk.CENTER
        )
        label.pack(pady=(int(18 * scaling_factor), int(10 * scaling_factor)), padx=int(16 * scaling_factor))

        progress_var = tk.DoubleVar(value=0)
        progress_bar = ttk.Progressbar(
            progress_win,
            orient=tk.HORIZONTAL,
            mode="determinate",
            maximum=100,
            variable=progress_var,
            length=int(380 * scaling_factor)
        )
        progress_bar.pack(padx=int(24 * scaling_factor), fill=tk.X)

        percent_label = tk.Label(
            progress_win,
            text="0%",
            fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold"))
        )
        percent_label.pack(pady=(int(8 * scaling_factor), 0))
        progress_win.protocol("WM_DELETE_WINDOW", lambda: None)

        done = {"ok": False, "error": None}
        progress_queue = queue.Queue()

        def progress(payload):
            progress_queue.put(("progress", payload))

        def worker():
            try:
                flash_firmware(status.serial_port.port, mode=action, progress=progress)
                done["ok"] = True
            except Exception as e:
                done["error"] = e
                logger.exception("ESP32-S3 firmware task failed")
            finally:
                progress_queue.put(("done", None))

        def finish():
            if progress_win.winfo_exists():
                progress_win.grab_release()
                progress_win.destroy()

            def resume_discovery():
                # Clear the busy flag only once we're ready to reopen the port, so the
                # 5 s status timer stays quiet through the whole flash + replug window.
                self._esp32s3_firmware_busy = False
                if discoverer_was_running:
                    self.start_discoverer_thread()

            if done["ok"]:
                # Release the COM port so replug is clean and Windows doesn't report a stale handle.
                try:
                    from usb_serial_bridge import close_all_clients
                    close_all_clients()
                except Exception:
                    pass

                if action == "delete":
                    # Uninstall succeeded — firmware is gone, no replug needed.
                    messagebox.showinfo(
                        ESP32S3_LABEL,
                        "ESP32-S3 N16R8 firmware uninstalled successfully.",
                    )
                elif not auto:
                    messagebox.showinfo(
                        ESP32S3_LABEL,
                        "ESP32-S3 N16R8 firmware installed successfully.\n\n"
                        "Please replug the ESP32-S3 USB cable (unplug then reinsert) "
                        "to complete initialization and avoid port conflicts.",
                    )
                else:
                    # Auto-update path: show a brief replug reminder in a non-blocking way.
                    messagebox.showinfo(
                        ESP32S3_LABEL,
                        "Firmware auto-updated. Please replug the ESP32-S3 USB cable.",
                    )

                if on_complete:
                    # Auto-update path manages its own busy-clear + delayed restart.
                    on_complete(done["ok"])
                elif action == "delete":
                    # Firmware removed: nothing to wait for, resume discovery now.
                    self.refresh_esp32s3_status()
                    resume_discovery()
                else:
                    # Manual install/repair: the user must replug. Keep the COM port
                    # free and wait until the device re-enumerates with current
                    # firmware before reopening it, then resume discovery. This is what
                    # stops the "port occupied" state that previously needed an app restart.
                    self.root.after(1500, lambda: self.wait_for_current_esp32s3_then(resume_discovery))
            else:
                self._esp32s3_firmware_busy = False
                error_str = str(done["error"])
                try:
                    from usb_serial_bridge import flash_log, get_flash_log_path
                    flash_log(f"flash failed: {error_str}")
                    _log_path = get_flash_log_path()
                except Exception:
                    _log_path = ""
                if ("Could not communicate with ESP32-S3" in error_str
                        or ("Could not put ESP32-S3" in error_str
                            and "into flashing mode" in error_str)):
                    messagebox.showerror(ESP32S3_LABEL, (
                        "Could not enter flashing mode.\n\n"
                        "To enter Boot mode manually:\n"
                        "  1. Hold the BOOT button\n"
                        "  2. Tap RESET once, then release BOOT\n"
                        "  3. Click Repair to retry\n\n"
                        f"Details logged to:\n{_log_path}"
                    ))
                else:
                    messagebox.showerror(ESP32S3_LABEL, f"ESP32-S3 N16R8 firmware operation failed:\n{done['error']}")
                self.refresh_esp32s3_status()
                if on_complete:
                    on_complete(done["ok"])
                elif discoverer_was_running:
                    self.start_discoverer_thread()

        def apply_progress(payload):
            current = float(progress_var.get())
            percent = None
            message = None
            if isinstance(payload, dict):
                if "percent" in payload:
                    percent = float(payload["percent"])
                elif "write_percent" in payload:
                    percent = 25.0 + (max(0.0, min(100.0, float(payload["write_percent"]))) * 0.70)
                message = payload.get("message")
            else:
                text = str(payload)
                match = re.search(r"\((\d{1,3})\s*%\)", text)
                if match:
                    percent = 25.0 + (max(0.0, min(100.0, float(match.group(1)))) * 0.70)

            if percent is None:
                # Plain esptool log lines are diagnostic text, not progress.  In
                # particular, retries during bootloader synchronization must not
                # appear as a misleading 16% partial flash.
                percent = current
            percent = max(current, min(100.0, percent))
            progress_var.set(percent)
            percent_label.config(text=f"{int(percent)}%")
            if message and progress_win.winfo_exists():
                label.config(text=message)

        def poll_progress_queue():
            should_finish = False
            while True:
                try:
                    kind, payload = progress_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "progress":
                    if progress_win.winfo_exists():
                        apply_progress(payload)
                elif kind == "done":
                    should_finish = True
            if should_finish:
                progress_var.set(100)
                percent_label.config(text="100%")
                finish()
            elif progress_win.winfo_exists():
                progress_win.after(50, poll_progress_queue)

        threading.Thread(target=worker, daemon=True).start()
        progress_win.after(50, poll_progress_queue)
        self.root.wait_window(progress_win)

    def on_esp32s3_btn_clicked(self):
        from tkinter import messagebox
        try:
            from usb_serial_bridge import ESP32S3_LABEL
        except Exception:
            ESP32S3_LABEL = "ESP32-S3 CDC"

        # Normal discovery intentionally excludes blank/generic serial devices.
        # The firmware dialog is the only scope allowed to expose an unverified
        # candidate, and doing so must not mark the global bridge as detected.
        self.refresh_esp32s3_status()
        try:
            from usb_serial_bridge import detect_bridge
            status = detect_bridge(allow_unverified=True)
        except Exception:
            status = self.esp32s3_bridge_status
        dialog_state = {"status": status, "operation_started": False, "probe_running": False}
        otg_only = bool(status and getattr(status, "otg_only", False))
        # OTG in Boot mode: firmware_installed=False means ROM bootloader is running → can flash directly
        otg_boot_mode = otg_only and not bool(status and getattr(status, "firmware_installed", False))

        if status and getattr(status, "bridge_ready", False):
            firmware_text = f"Installed ({getattr(status, 'firmware_version', '')})"
        elif status and getattr(status, "firmware_current", False):
            firmware_text = f"Installed ({getattr(status, 'firmware_version', '')}, waiting for USB transport)"
        elif status and getattr(status, "firmware_update_required", False):
            current = getattr(status, "firmware_version", "") or "unknown"
            expected = getattr(status, "expected_version", "") or "bundled"
            firmware_text = f"Update required ({current} -> {expected})"
        elif status and getattr(status, "board_present", False):
            firmware_text = "Detected, waiting for status"
        else:
            firmware_text = "Not installed"
        port_text = status.serial_port.port if status and status.serial_port else "CH343/COM not detected"

        dialog_w = int(560 * scaling_factor)
        dialog_h = int(330 * scaling_factor)
        dialog = tk.Toplevel(self.root)
        # Keep the native toplevel hidden until every child widget and the first
        # serial-port list are ready.  WMI enumeration can otherwise expose a
        # short-lived empty window while this function is still constructing it.
        dialog.withdraw()
        dialog.title(ESP32S3_LABEL)
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        # Center on main window
        self.root.update_idletasks()
        rx = self.root.winfo_x()
        ry = self.root.winfo_y()
        rw = self.root.winfo_width()
        rh = self.root.winfo_height()
        dx = rx + (rw - dialog_w) // 2
        dy = ry + (rh - dialog_h) // 2
        dialog.geometry(f"{dialog_w}x{dialog_h}+{dx}+{dy}")

        info_label = tk.Label(
            dialog,
            text=f"{ESP32S3_LABEL}\nFirmware: {firmware_text}",
            fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")),
            justify=tk.LEFT,
        )
        info_label.pack(pady=(int(16 * scaling_factor), int(4 * scaling_factor)), padx=int(16 * scaling_factor), anchor=tk.W)

        port_frame = tk.Frame(dialog, bg="#1E1E1E")
        port_frame.pack(fill=tk.X, padx=int(16 * scaling_factor), pady=(0, int(4 * scaling_factor)))
        tk.Label(port_frame, text="Flashing Port:", fg="white", bg="#1E1E1E",
                 font=scale_font(("Arial", 10, "bold"))).pack(side=tk.LEFT)
        port_choice = tk.StringVar()
        port_combo = ttk.Combobox(port_frame, textvariable=port_choice, state="readonly",
                                  width=40, font=scale_font(("Arial", 9)))
        port_combo.pack(side=tk.LEFT, padx=(int(8 * scaling_factor), 0), fill=tk.X, expand=True)
        port_lookup = {}

        def refresh_port_choices():
            try:
                from usb_serial_bridge import list_bridge_port_candidates, format_port_label
                ports = list_bridge_port_candidates()
            except Exception as e:
                logger.debug(f"ESP32-S3 port list refresh failed: {e}")
                ports = []
            values = ["Auto"]
            port_lookup.clear()
            for item in ports:
                verified = bool(status and status.serial_port
                                and status.serial_port.port.upper() == item.port.upper()
                                and getattr(status, "firmware_installed", False))
                label = format_port_label(item, verified=verified)
                values.append(label)
                port_lookup[label] = item.port
            port_combo["values"] = values
            configured = str(getattr(CONFIG, "esp32_serial_port", "") or "").upper()
            if getattr(CONFIG, "esp32_serial_port_mode", "auto") == "manual":
                selected = next((label for label, port in port_lookup.items()
                                 if port.upper() == configured), "Auto")
            else:
                selected = "Auto"
            port_choice.set(selected)

        def select_port(_event=None):
            label = port_choice.get()
            selected_port = port_lookup.get(label, "")
            CONFIG.esp32_serial_port_mode = "manual" if selected_port else "auto"
            CONFIG.esp32_serial_port = selected_port.upper()
            CONFIG.save_config()
            dialog_state["probe_running"] = True

            def worker():
                try:
                    from usb_serial_bridge import detect_bridge
                    selected_status = detect_bridge(
                        selected_port or None, allow_unverified=True)
                except Exception as e:
                    logger.debug(f"ESP32-S3 selected port probe failed: {e}")
                    selected_status = None
                def apply():
                    dialog_state["probe_running"] = False
                    if not dialog.winfo_exists():
                        return
                    self.esp32s3_bridge_status = selected_status
                    self.esp32s3_detected = bool(
                        selected_status and getattr(selected_status, "board_present", False))
                    render_status(selected_status)
                dialog.after(0, apply)
            threading.Thread(target=worker, daemon=True).start()

        port_combo.bind("<<ComboboxSelected>>", select_port)
        tk.Button(port_frame, text="Refresh", bg=button_gray, fg=text_color,
                  bd=0, relief=tk.FLAT, font=scale_font(("Arial", 9, "bold")),
                  command=refresh_port_choices).pack(side=tk.LEFT, padx=(int(6 * scaling_factor), 0))
        refresh_port_choices()

        boot_status_label = tk.Label(
            dialog, text="", fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 9, "bold")), justify=tk.LEFT,
            wraplength=int(440 * scaling_factor),
        )
        boot_status_label.pack(padx=int(16 * scaling_factor), anchor=tk.W)

        # Progress bar (hidden until operation starts)
        progress_var = tk.DoubleVar(value=0)
        progress_bar = ttk.Progressbar(
            dialog, orient=tk.HORIZONTAL, mode="determinate", maximum=100,
            variable=progress_var, length=int(380 * scaling_factor),
        )
        percent_label = tk.Label(dialog, text="0%", fg="white", bg="#1E1E1E",
                                 font=scale_font(("Arial", 11, "bold")))

        # Result label (hidden until done)
        result_label = tk.Label(
            dialog, text="", fg="lightgreen", bg="#1E1E1E",
            font=scale_font(("Arial", 10, "bold")),
            wraplength=int(440 * scaling_factor), justify=tk.CENTER,
        )

        # Phase 1: action selection buttons
        sel_frame = tk.Frame(dialog, bg="#1E1E1E")
        sel_frame.pack(pady=int(8 * scaling_factor))
        action_buttons = {}

        def close_dialog():
            self._esp32s3_waiting_for_removal = False
            resume_callback = getattr(dialog, "_esp32s3_resume_after_close", None)
            if resume_callback is not None:
                dialog._esp32s3_resume_after_close = None
                resume_callback()
            try:
                dialog.grab_release()
            except Exception:
                pass
            dialog.destroy()

        def render_status(new_status):
            dialog_state["status"] = new_status
            current_otg = bool(new_status and getattr(new_status, "otg_only", False))
            current_boot = current_otg and not bool(
                new_status and getattr(new_status, "firmware_installed", False))
            if new_status and getattr(new_status, "bridge_ready", False):
                firmware = f"Installed ({getattr(new_status, 'firmware_version', '')})"
            elif new_status and getattr(new_status, "firmware_current", False):
                firmware = (
                    f"Installed ({getattr(new_status, 'firmware_version', '')}, waiting for USB transport)")
            elif new_status and getattr(new_status, "firmware_update_required", False):
                current = getattr(new_status, "firmware_version", "") or "unknown"
                expected = getattr(new_status, "expected_version", "") or "bundled"
                firmware = f"Update required ({current} -> {expected})"
            elif new_status and getattr(new_status, "unverified_candidate", False):
                firmware = "Unverified flashing candidate"
            elif new_status and getattr(new_status, "board_present", False):
                if (getattr(CONFIG, "esp32_serial_port_mode", "auto") == "manual"
                        and not getattr(new_status, "firmware_installed", False)
                        and not current_boot):
                    firmware = "Selected port did not answer ESP32-S3 firmware status"
                else:
                    firmware = "Boot mode" if current_boot else "Detected, waiting for status"
            else:
                firmware = "Not installed"
            port = (new_status.serial_port.port
                    if new_status and new_status.serial_port else "CH343/COM not detected")
            info_label.config(text=f"{ESP32S3_LABEL}\nFirmware: {firmware}")
            if current_boot:
                boot_status_label.config(
                    text="OTG Boot mode detected — ready to install firmware.", fg="#55CC55")
            elif current_otg:
                boot_status_label.config(
                    text=("OTG port detected (firmware running). Please enter Boot mode first:\n"
                          "Hold BOOT, tap RESET once, release BOOT — then click Install."),
                    fg="#FF8800")
            else:
                boot_status_label.config(text="")
            flash_button_state = tk.NORMAL if (not current_otg or current_boot) else tk.DISABLED
            for action in ("install", "repair"):
                button = action_buttons.get(action)
                if button is not None:
                    button.config(state=flash_button_state)

        def poll_boot_status():
            if not dialog.winfo_exists() or dialog_state["operation_started"]:
                return
            if dialog_state["probe_running"]:
                # A manual selection/refresh may overlap this tick.  Do not let
                # that one overlap permanently stop the live OTG/Boot monitor.
                dialog.after(100, poll_boot_status)
                return
            dialog_state["probe_running"] = True

            def worker():
                detected_status = None
                succeeded = False
                try:
                    from usb_serial_bridge import detect_bridge
                    detected_status = detect_bridge(allow_unverified=True)
                    succeeded = True
                except Exception as e:
                    logger.debug(f"ESP32-S3 dialog status refresh failed: {e}")

                def apply():
                    dialog_state["probe_running"] = False
                    if not dialog.winfo_exists() or dialog_state["operation_started"]:
                        return
                    if succeeded:
                        self.esp32s3_bridge_status = detected_status
                        self.esp32s3_detected = bool(
                            detected_status and getattr(detected_status, "board_present", False))
                        render_status(detected_status)
                    dialog.after(500, poll_boot_status)

                try:
                    self.root.after(0, apply)
                except RuntimeError:
                    pass

            threading.Thread(target=worker, daemon=True).start()

        def choose(action):
            current_status = dialog_state["status"]
            current_otg = bool(current_status and getattr(current_status, "otg_only", False))
            current_boot = current_otg and not bool(
                current_status and getattr(current_status, "firmware_installed", False))
            if action == "delete":
                if not messagebox.askyesno(ESP32S3_LABEL, "Erase ESP32-S3 N16R8 firmware?", parent=dialog):
                    return

            # OTG port with firmware running — cannot flash until Boot mode is entered.
            # Show guidance in large red text; do NOT attempt to run esptool.
            if current_otg and not current_boot and action in ("install", "repair"):
                sel_frame.pack_forget()
                tk.Label(
                    dialog,
                    text=(
                        "ESP32 is not in Boot mode — firmware cannot be installed.\n\n"
                        "To enter Boot mode:\n"
                        "  1. Hold the BOOT button\n"
                        "  2. Tap RESET once, then release BOOT\n"
                        "  3. Wait for Status to show \"Boot\", then click Install"
                    ),
                    fg="#FF3333", bg="#1E1E1E",
                    font=scale_font(("Arial", 12, "bold")),
                    justify=tk.LEFT,
                    wraplength=int(440 * scaling_factor),
                ).pack(pady=int(10 * scaling_factor), padx=int(16 * scaling_factor), anchor=tk.W)
                close_btn_frame = tk.Frame(dialog, bg=button_gray)
                close_btn_frame.pack(pady=int(6 * scaling_factor))
                tk.Button(
                    close_btn_frame, text="Close", bg=button_gray, fg=text_color,
                    bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), width=8,
                    command=close_dialog,
                ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                dialog.protocol("WM_DELETE_WINDOW", close_dialog)
                return

            # Transition: hide buttons, show progress
            dialog_state["operation_started"] = True
            sel_frame.pack_forget()
            progress_bar.pack(padx=int(24 * scaling_factor), fill=tk.X)
            percent_label.pack(pady=(int(8 * scaling_factor), 0))
            dialog.protocol("WM_DELETE_WINDOW", lambda: None)

            def on_flash_done(ok, message):
                progress_bar.pack_forget()
                percent_label.pack_forget()
                is_boot_guidance = not ok and message.startswith("Could not enter flashing mode")
                result_label.config(
                    text=message,
                    fg="lightgreen" if ok else "#FF3333",
                    font=scale_font(("Arial", 12, "bold")) if is_boot_guidance else scale_font(("Arial", 10, "bold")),
                )
                result_label.pack(pady=int(8 * scaling_factor), padx=int(16 * scaling_factor))
                close_btn_frame = tk.Frame(dialog, bg=button_gray)
                close_btn_frame.pack(pady=int(6 * scaling_factor))
                tk.Button(
                    close_btn_frame, text="Close", bg=button_gray, fg=text_color,
                    bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), width=8,
                    command=close_dialog,
                ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
                dialog.protocol("WM_DELETE_WINDOW", close_dialog)

            self._run_flash_in_dialog(
                action, current_status, dialog, info_label, progress_var, percent_label, on_flash_done)

        for text, action in (("Install", "install"), ("Repair", "repair"), ("Delete", "delete")):
            frame = tk.Frame(sel_frame, bg=button_gray)
            frame.pack(side=tk.LEFT, padx=int(6 * scaling_factor))
            action_button = tk.Button(
                frame, text=text, bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT,
                font=scale_font(("Arial", 10, "bold")), width=8,
                command=lambda a=action: choose(a),
            )
            action_button.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            action_buttons[action] = action_button

        cancel_frame = tk.Frame(sel_frame, bg=button_gray)
        cancel_frame.pack(side=tk.LEFT, padx=int(6 * scaling_factor))
        tk.Button(
            cancel_frame, text="Cancel", bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")), width=8, command=close_dialog,
        ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        render_status(status)
        dialog.update_idletasks()
        dialog.deiconify()
        dialog.lift()
        dialog.grab_set()
        dialog.after(500, poll_boot_status)

    def _show_boot_mode_prompt(self, label="ESP32-S3 CDC"):
        dialog_w = int(480 * scaling_factor)
        dialog_h = int(220 * scaling_factor)
        dialog = tk.Toplevel(self.root)
        dialog.title(label)
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        dialog.grab_set()
        self.root.update_idletasks()
        rx = self.root.winfo_x()
        ry = self.root.winfo_y()
        rw = self.root.winfo_width()
        rh = self.root.winfo_height()
        dx = rx + (rw - dialog_w) // 2
        dy = ry + (rh - dialog_h) // 2
        dialog.geometry(f"{dialog_w}x{dialog_h}+{dx}+{dy}")

        tk.Label(
            dialog,
            text=(
                "ESP32-S3 is connected via OTG / native USB.\n\n"
                "Firmware cannot be flashed automatically on this port.\n\n"
                "To install firmware, please:\n"
                "  1. Hold the BOOT button on the ESP32-S3 board\n"
                "  2. Tap the RESET button once, then release BOOT\n"
                "  3. Connect the CH343P / UART Type-C port and retry."
            ),
            fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 10, "bold")),
            justify=tk.LEFT,
            wraplength=int(440 * scaling_factor),
        ).pack(pady=int(16 * scaling_factor), padx=int(16 * scaling_factor), anchor=tk.W)

        close_frame = tk.Frame(dialog, bg=button_gray)
        close_frame.pack(pady=int(6 * scaling_factor))
        tk.Button(
            close_frame, text="OK", bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")), width=8,
            command=lambda: (dialog.grab_release(), dialog.destroy()),
        ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

    def _run_flash_in_dialog(self, action, status, dialog, info_label, progress_var, percent_label, on_done):
        try:
            from usb_serial_bridge import (
                ESP32S3_LABEL, flash_firmware, resolve_flash_port,
                stabilize_flash_port,
            )
        except Exception:
            ESP32S3_LABEL = "ESP32-S3 CDC"
            flash_firmware = None

        self._esp32s3_firmware_busy = True
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()

        from discoverer import emergency_cleanup
        emergency_cleanup()

        try:
            from usb_serial_bridge import close_all_clients
            close_all_clients()
        except Exception:
            pass

        try:
            manual_port = getattr(CONFIG, "esp32_serial_port_mode", "auto") == "manual"
            requested_port = ""
            if manual_port:
                requested_port = str(getattr(CONFIG, "esp32_serial_port", "") or "")
            # Keep the exact candidate already detected by the firmware dialog.
            # Closing the active serial client can make Windows temporarily remove
            # and recreate the COM device, so the resolver also follows this saved
            # physical identity while it waits for re-enumeration.
            selected_hint = getattr(status, "serial_port", None) if status else None
            selected_port = resolve_flash_port(
                requested_port,
                manual=manual_port,
                preferred_info=selected_hint,
                timeout=3.0,
            )
            selected_port = stabilize_flash_port(selected_port)
        except Exception as e:
            self._esp32s3_firmware_busy = False
            if discoverer_was_running:
                self.start_discoverer_thread()
            on_done(False, str(e))
            return

        verb_map = {"install": "Installing", "repair": "Repairing", "delete": "Deleting"}
        if dialog.winfo_exists():
            info_label.config(
                text=f"{ESP32S3_LABEL}: {verb_map.get(action, 'Working')} firmware on {selected_port.port}..."
            )

        done = {"ok": False, "error": None}
        progress_queue_obj = queue.Queue()

        def progress(payload):
            progress_queue_obj.put(("progress", payload))

        def worker():
            try:
                flash_firmware(selected_port.port, mode=action, progress=progress)
                done["ok"] = True
            except Exception as e:
                done["error"] = e
                logger.exception("ESP32-S3 firmware task failed")
            finally:
                progress_queue_obj.put(("done", None))

        def apply_progress(payload):
            current = float(progress_var.get())
            percent = None
            if isinstance(payload, dict):
                if "percent" in payload:
                    percent = float(payload["percent"])
                elif "write_percent" in payload:
                    percent = 25.0 + (max(0.0, min(100.0, float(payload["write_percent"]))) * 0.70)
            else:
                text = str(payload)
                m = re.search(r"\((\d{1,3})\s*%\)", text)
                if m:
                    percent = 25.0 + (max(0.0, min(100.0, float(m.group(1)))) * 0.70)
            if percent is None:
                # Plain esptool log lines are diagnostic text, not progress.
                percent = current
            percent = max(current, min(100.0, percent))
            progress_var.set(percent)
            if dialog.winfo_exists():
                percent_label.config(text=f"{int(percent)}%")

        def finish():
            discovery_resumed = {"value": False}

            def resume_discovery(reinserted_status=None):
                if discovery_resumed["value"]:
                    return
                discovery_resumed["value"] = True
                self._esp32s3_firmware_busy = False
                if discoverer_was_running:
                    startup_context = None
                    if (reinserted_status
                            and getattr(reinserted_status, "bridge_ready", False)
                            and getattr(reinserted_status, "firmware_current", False)
                            and getattr(reinserted_status, "serial_port", None)):
                        startup_context = {
                            "status": reinserted_status,
                            "observed_mono": time.monotonic(),
                        }
                    self.start_discoverer_thread(startup_context)

            if done["ok"]:
                try:
                    from usb_serial_bridge import close_all_clients
                    close_all_clients()
                except Exception:
                    pass
                progress_var.set(100)
                if dialog.winfo_exists():
                    percent_label.config(text="100%")
                if action == "delete":
                    on_done(True, "ESP32-S3 N16R8 firmware uninstalled successfully.")
                    self.refresh_esp32s3_status()
                    resume_discovery()
                else:
                    on_done(
                        True,
                        "ESP32-S3 N16R8 firmware installed successfully.\n\n"
                        "Please replug the ESP32-S3 USB cable (unplug then reinsert) "
                        "to complete initialization and avoid port conflicts.",
                    )
                    def dialog_exists():
                        try:
                            return bool(dialog.winfo_exists())
                        except Exception:
                            return False

                    def close_after_replug_event(event, detected_status):
                        if not dialog_exists():
                            resume_discovery(
                                detected_status if event == "reinserted" else None)
                            return
                        try:
                            dialog.grab_release()
                        except Exception:
                            pass
                        dialog.destroy()
                        resume_discovery(
                            detected_status if event == "reinserted" else None)

                    # Let the esptool hard-reset/re-enumeration settle first, then
                    # close this completed-install dialog when the user unplugs it.
                    self._esp32s3_waiting_for_removal = True
                    dialog._esp32s3_resume_after_close = resume_discovery
                    self.root.after(
                        1500,
                        lambda: self.wait_for_esp32s3_removal_then(
                            close_after_replug_event, dialog_exists))
            else:
                self._esp32s3_firmware_busy = False
                error_str = str(done["error"])
                try:
                    from usb_serial_bridge import flash_log, get_flash_log_path
                    flash_log(f"flash failed: {error_str}")
                    _log_path = get_flash_log_path()
                except Exception:
                    _log_path = ""
                if ("Could not communicate with ESP32-S3" in error_str
                        or ("Could not put ESP32-S3" in error_str
                            and "into flashing mode" in error_str)):
                    on_done(False, (
                        "Could not enter flashing mode.\n\n"
                        "To enter Boot mode manually:\n"
                        "  1. Hold the BOOT button\n"
                        "  2. Tap RESET once, then release BOOT\n"
                        "  3. Click Repair to retry\n\n"
                        f"Details logged to:\n{_log_path}"
                    ))
                else:
                    on_done(False, f"ESP32-S3 N16R8 firmware operation failed:\n{done['error']}")
                self.refresh_esp32s3_status()
                if discoverer_was_running:
                    self.start_discoverer_thread()

        def poll():
            should_finish = False
            while True:
                try:
                    kind, payload = progress_queue_obj.get_nowait()
                except queue.Empty:
                    break
                if kind == "progress":
                    if dialog.winfo_exists():
                        apply_progress(payload)
                elif kind == "done":
                    should_finish = True
            if should_finish:
                progress_var.set(100)
                if dialog.winfo_exists():
                    percent_label.config(text="100%")
                finish()
            elif dialog.winfo_exists():
                dialog.after(50, poll)

        threading.Thread(target=worker, daemon=True).start()
        dialog.after(50, poll)

    def check_vigembus_installation(self, save=True):
        status = get_vigembus_status()
        if status.unknown:
            # The query failed (e.g. pnputil without /properties); asking the user to
            # repair a state we cannot read only nags them. The runtime bus connection
            # is the authoritative answer, so try that before prompting for anything.
            logger.warning("ViGEmBus status undetermined: %s", status.describe())
            if verify_vigembus_runtime(attempts=2):
                CONFIG.vigembus_installed = True
                if save:
                    CONFIG.save_config()
                return True

        if not status.installed:
            CONFIG.vigembus_installed = False
            if save:
                CONFIG.save_config()

            partial = status.state == VIGEMBUS_PARTIAL
            answer = self.ask_centered_yes_no(
                "Repair ViGEmBus Driver" if partial else "Install ViGEmBus Driver",
                (("ViGEmBus is partially installed and cannot start.\n\n"
                 f"{status.describe()}\n\nDo you want to clean it up and reinstall it now?\n")
                 if partial else
                 ("ViGEmBus driver is not installed.\n\nDo you want to "
                  + ("install" if utils.is_packaged() else "download and install")
                  + " it now?\n")) +
                "(Requires administrator privileges.)"
            )

            if answer:
                if partial and not self.run_vigembus_uninstall():
                    return False
                installed = self.install_vigembus_driver(show_success_msg=True)
                if installed:
                    CONFIG.vigembus_installed = True
                    if save:
                        CONFIG.save_config()
                    return True
            return False

        if verify_vigembus_runtime():
            CONFIG.vigembus_installed = True
            if save:
                CONFIG.save_config()
            return True

        self.show_centered_message(
            "ViGEmBus Connection Error",
            "ViGEmBus files and device are present, but the runtime bus connection failed.\n\n"
            f"{status.describe()}\n\nUse Repair ViGEmBus Driver to cleanly reinstall it."
        )
        if utils.is_packaged():
            # WinUHid is not shipped by the Store build.  Do not silently switch
            # to a driver that the package deliberately cannot install.
            CONFIG.vigembus_installed = False
            if save:
                CONFIG.save_config()
            self.update_driver_button()
            return False
        CONFIG.driver_type = "WinUHid"
        CONFIG.simulation_mode = CONFIG.winuhid_sim_mode
        CONFIG.vigembus_installed = False
        if save:
            CONFIG.save_config()
        if hasattr(self, 'driver_switch'):
            self.driver_switch.set_value("WinUHid")
        self.update_driver_button()
        return False

    def _show_checked_driver(self, options):
        """Bring the controls to the driver the startup check settled on."""
        driver = getattr(CONFIG, "driver_type", options[0])
        shown = self.driver_switch.values[self.driver_switch.current_index]
        self.driver_switch.update_options(options, options, driver)
        if shown == driver:
            return
        modes = {"ViGEmBus": ["Xbox360", "PS4"],
                 "USBIP": ["Switch1", "Switch2", "PS5"]}.get(driver, ["Xbox One", "PS4", "PS5"])
        self.sim_mode_switch.update_options(modes, modes, CONFIG.simulation_mode)
        self.update_driver_button()
        self.update_dynamic_rumble_mode_options()
        self.refresh_joycon_ir_sensor_buttons()
        self._refresh_mapping_comboboxes()
        self.force_refresh_player_slots()

    def check_driver_installation(self, save=True):
        # MSIX may consume a separately installed WinUHid, but it never installs
        # or repairs one.  Refresh the live capability silently before choosing
        # a driver so a stale config/profile cannot re-enable unavailable paths.
        if utils.is_packaged():
            previous = bool(getattr(CONFIG, "driver_installed", False))
            available = bool(refresh_packaged_winuhid_capability())
            preferred = getattr(
                CONFIG, "preferred_driver_type",
                getattr(CONFIG, "driver_type", "WinUHid"))
            # PnP enumeration can transiently miss WinUHid during startup. A
            # successful native report submission is definitive and prevents a
            # false early downgrade from becoming the session's driver choice.
            if (not available and preferred == "WinUHid"
                    and verify_winuhid_runtime(
                        attempts=4, delay_seconds=0.25)):
                available = bool(
                    confirm_packaged_winuhid_capability(True))
            CONFIG.driver_installed = available
            if available and preferred == "WinUHid":
                was_fallback = bool(getattr(
                    CONFIG, "driver_fallback_active", False))
                CONFIG.driver_type = "WinUHid"
                CONFIG.simulation_mode = getattr(
                    CONFIG, "winuhid_sim_mode", "PS5")
                CONFIG.driver_fallback_active = False
                if was_fallback:
                    logger.info(
                        "WinUHid startup revalidation succeeded; restored configured driver")
            elif (not available and get_winuhid_status().absent
                  and CONFIG.replace_stale_v40_driver()):
                logger.info("Settings left by v4.0 selected WinUHid, which is not installed; saved USBIP PS5")
            elif (not available
                  and getattr(CONFIG, "driver_type", "WinUHid") == "WinUHid"):
                # Effective fallback for this process only. save_config()
                # serializes preferred_driver_type while this flag is active.
                CONFIG.driver_type, CONFIG.simulation_mode = CONFIG.begin_winuhid_fallback()
                logger.warning(
                    "WinUHid startup revalidation failed; using %s %s for now",
                    CONFIG.driver_type, CONFIG.simulation_mode)
            if save and previous != available:
                CONFIG.save_config()
            if hasattr(self, "driver_switch"):
                options = (["WinUHid", "ViGEmBus", "USBIP"]
                           if available else ["ViGEmBus", "USBIP"])
                self.root.after(0, lambda opts=options: self._show_checked_driver(opts))
            if available and CONFIG.driver_type == "WinUHid":
                # The refreshed stack check or native smoke test already proved
                # this packaged-session path. Do not immediately reinterpret a
                # stale PnP cache below as a missing installation.
                return
        # If driver type is USBIP, check USBIP driver instead
        if getattr(CONFIG, "driver_type", "") == "USBIP":
            if getattr(self, "_usbip_restart_pending", False):
                return
            usbip_status = get_usbip_status()
            if usbip_status.unknown:
                # Undetermined is not "missing": fall back to the executable the
                # rest of the app invokes rather than nagging on every launch.
                logger.warning("USBIP status undetermined: %s", usbip_status.describe())
            usbip_ready = usbip_status.installed or (
                usbip_status.unknown
                and os.path.exists("C:\\Program Files\\USBip\\usbip.exe"))
            if not usbip_ready:
                partial = usbip_status.state == USBIP_PARTIAL
                mode = getattr(CONFIG, "simulation_mode", "PS5")
                mode = {"Switch1": "Switch 1", "Switch2": "Switch 2"}.get(mode, mode)
                answer = self.ask_centered_yes_no(
                    "Repair USBIP Driver" if partial else "Install USBIP Driver",
                    (("USBIP is partially installed and cannot be used reliably.\n\n"
                      f"{usbip_status.describe()}\n\nDo you want to remove it now? "
                      "Restart Windows before installing USBIP again.\n")
                     if partial else
                     f"{mode} emulation is selected, but the USBIP driver is not installed.\n\n"
                     "Do you want to install it now?\n") +
                    "(Requires administrator privileges and will temporarily reset USB connections.)"
                )
                if answer:
                    if partial:
                        self.run_usbip_uninstall()
                        return
                    self.run_usbip_install(show_success_msg=False)
            return

        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        if (driver_type != "WinUHid"
                or (utils.is_packaged() and not packaged_winuhid_available())):
            self.close_winuhid_driver_manager()
        if driver_type == "ViGEmBus":
            self.check_vigembus_installation(save=save)
            return

        # 憒?yaml鋆⊥?撌脣?鋆?蝝????app???炎?交?行?摰?嚗璇辣??app
        winuhid_status = get_winuhid_status()
        if winuhid_status.unknown:
            # Undetermined is not broken: fall back to the runtime smoke test rather
            # than prompting for a repair that this machine's pnputil cannot perform.
            logger.warning("WinUHid status undetermined: %s", winuhid_status.describe())
            if verify_winuhid_runtime(attempts=2):
                CONFIG.driver_installed = True
                if save:
                    CONFIG.save_config()
                return

        if winuhid_status.installed:
            # 憒?瑼Ｘ蝯??臬歇摰?嚗???yaml鋆?
            CONFIG.driver_installed = True
            if save:
                CONFIG.save_config()
            return

        if getattr(CONFIG, 'driver_installed', False):
            CONFIG.driver_installed = False
            if save:
                CONFIG.save_config()
            self.update_driver_button()
            
        partial = winuhid_status.state == WINUHID_PARTIAL
        if partial:
            prompt = (
                "WinUHid is only partially installed and cannot be used reliably.\n\n"
                f"{winuhid_status.describe()}\n\n"
                "Do you want to clean up and reinstall it now?\n(Requires administrator privileges.)"
            )
        else:
            prompt = "WinUHid driver is not installed.\n\nDo you want to install it now?\n(Requires administrator privileges.)"
        answer = self.ask_centered_yes_no(
            "Repair WinUHid Driver" if partial else "Install WinUHid Driver", prompt)
        
        if answer:
            if winuhid_status.state == WINUHID_PARTIAL and not self.run_driver_uninstall():
                return
            self.run_driver_install(show_success_msg=False)

    def _launch_elevated(self, lp_file, lp_params, progress_win=None, lp_dir=None, hide=True):
        """Launch a process elevated (UAC runas), bringing the consent prompt to the
        foreground and hiding the child window. Used for every driver install/uninstall
        so the PowerShell console never pops up (progress is shown in the app's own
        dialog) and the UAC prompt doesn't just flash in the taskbar.
        Returns hProcess (int) or None if the launch failed / UAC was declined.
        """
        info = SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = SEE_MASK_NOCLOSEPROCESS
        info.hwnd = self.get_root_hwnd()
        info.lpVerb = "runas"
        info.lpFile = lp_file
        info.lpParameters = lp_params
        info.lpDirectory = lp_dir
        info.nShow = 0 if hide else 1  # SW_HIDE vs SW_SHOWNORMAL
        # Grant foreground rights + drop any modal grab so the UAC consent prompt comes
        # to the front instead of only flashing in the taskbar.
        try:
            if progress_win is not None:
                progress_win.grab_release()
            self.root.focus_force()
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:
            pass
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
            return None
        return info.hProcess

    @staticmethod
    def _ps_hidden_args(script_path):
        """PowerShell args that run a script with no visible console window."""
        return f'-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{script_path}"'

    @staticmethod
    def _read_winuhid_operation_log(operation="uninstall"):
        filename = ("Switch2Connect_WinUHid_install.log" if operation == "install"
                    else "Switch2Connect_WinUHid_uninstall.log")
        log_path = os.path.join(os.environ.get("TEMP", ""), filename)
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as stream:
                content = stream.read().strip()
            lines = content.splitlines()
            keywords = ("error", "failed", "incomplete", "not recognized",
                        "could not be resolved", "fallback")
            important = [line for line in lines if any(word in line.lower() for word in keywords)]
            # Preserve order while suppressing repeated PowerShell command-not-found
            # blocks that otherwise fill the application error dialog.
            summary = []
            for line in important or lines:
                if line not in summary:
                    summary.append(line)
            return "\n".join(summary[-6:])[-900:] + f"\nLog: {log_path}"
        except Exception:
            return f"Operation log was not available.\nLog: {log_path}"

    @staticmethod
    def _read_winuhid_uninstall_log():
        return ControllerWindow._read_winuhid_operation_log("uninstall")

    @staticmethod
    def _read_vigembus_uninstall_log():
        log_path = os.path.join(os.environ.get("TEMP", ""), "Switch2Connect_ViGEmBus_uninstall.log")
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as stream:
                lines = stream.read().strip().splitlines()
            keywords = ("error", "failed", "incomplete", "does not exist")
            important = [line for line in lines if any(word in line.lower() for word in keywords)]
            return "\n".join((important or lines)[-12:])[-1400:]
        except Exception:
            return "Uninstaller log was not available."

    def install_vigembus_driver(self, show_success_msg=True):
        """Install ViGEmBus. The packaged build installs from the bundled vgamepad
        ViGEmBus MSI (no download); the standalone .exe build downloads the official
        installer (unchanged). Returns True once ViGEmBus is verified working."""
        if utils.is_packaged():
            return self.run_vigembus_install(show_success_msg=show_success_msg)
        return self.download_and_install_driver("ViGEmBus", verify_vigembus_ready, show_success_msg)

    def run_vigembus_install(self, show_success_msg=True):
        """Install ViGEmBus from the ViGEmBus MSI bundled inside the package (vgamepad),
        elevated and silent — no network access. Used by the MSIX/packaged build."""
        import os, glob
        # Locate the bundled ViGEmBusSetup MSI (vgamepad ships it under win/vigem/install).
        roots = []
        base = getattr(sys, "_MEIPASS", None)
        if base:
            roots.append(base)
        roots.append(os.path.dirname(os.path.abspath(__file__)))
        try:
            import vgamepad
            roots.append(os.path.dirname(os.path.abspath(vgamepad.__file__)))
        except Exception:
            pass
        msi = None
        for root in roots:
            hits = glob.glob(os.path.join(root, "vgamepad", "win", "vigem", "install", "x64", "ViGEmBusSetup_x64.msi"))
            hits += glob.glob(os.path.join(root, "**", "ViGEmBusSetup_x64.msi"), recursive=True)
            if hits:
                msi = hits[0]
                break
        if not msi or not os.path.exists(msi):
            self.show_centered_message("Error", "Could not find the bundled ViGEmBus installer. Please verify the application files.")
            return False

        progress_win = tk.Toplevel(self.root)
        progress_win.title("Install ViGEmBus Driver")
        progress_win.resizable(False, False)
        progress_win.config(bg="#1E1E1E")
        progress_win.transient(self.root)
        progress_win.grab_set()
        self.center_window_on_root(progress_win, int(450 * scaling_factor), int(130 * scaling_factor))
        tk.Label(progress_win, text="Installing ViGEmBus driver...\nPlease authorize the UAC prompt if asked.",
                 fg="white", bg="#1E1E1E", font=scale_font(("Arial", 11, "bold"))).pack(pady=int(40 * scaling_factor))

        hProcess = self._launch_elevated("msiexec.exe", f'/i "{msi}" /qn /norestart', progress_win=progress_win)
        if not hProcess:
            progress_win.grab_release()
            progress_win.destroy()
            self.show_centered_message("Error", "ViGEmBus install was cancelled or failed to start (UAC prompt declined).")
            return False

        def check_process():
            if hProcess and ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0) == WAIT_TIMEOUT:
                progress_win.after(200, check_process)
                return
            if hProcess:
                ctypes.windll.kernel32.CloseHandle(hProcess)
            progress_win.grab_release()
            progress_win.destroy()
        progress_win.after(200, check_process)
        self.root.wait_window(progress_win)

        invalidate_driver_status_cache("vigembus")
        ok = verify_vigembus_ready()
        if ok:
            if show_success_msg:
                self.show_centered_message("Success", "ViGEmBus driver installed successfully.")
        else:
            self.show_centered_message(
                "Error",
                "ViGEmBus installation was not completed. A system restart may be required; please try again if the issue persists.")
        return ok

    def download_and_install_driver(self, driver_key, verify_fn, show_success_msg=True):
        """Download a driver installer and run it silently with UAC elevation.

        Standalone .exe build only: used for the ViGEmBus one-click install (the
        packaged build installs ViGEmBus from the bundled MSI instead, and all other
        drivers are installed from bundled files in both builds).
        Returns True if verify_fn() reports the driver installed afterwards.
        """
        return self._download_and_run_driver_action(driver_key, verify_fn, "install", show_success_msg)

    def _download_and_run_driver_action(self, driver_key, verify_fn, action, show_success_msg=True):
        """Download ViGEmBus's installer and run it silently with UAC elevation, with a
        progress dialog. Standalone .exe build only (the packaged build never downloads).
        verify_fn() returns True once ViGEmBus is installed."""
        from driver_install_helper import DRIVER_SPECS, make_download_dir, download_spec_files

        spec = DRIVER_SPECS.get(driver_key)
        if spec is None:
            self.show_centered_message("Error", f"Unknown driver: {driver_key}")
            return False

        # Present-tense / past-tense words for dialog and result messages.
        gerund = "Installing" if action == "install" else "Uninstalling"
        past = "installed" if action == "install" else "uninstalled"
        title_verb = "Install" if action == "install" else "Uninstall"
        dl_key = driver_key if action == "install" else f"{driver_key}_uninstall"

        # Tracks whether the elevated installer/uninstaller actually started (vs a
        # download failure or a declined UAC prompt). Callers can read it afterwards.
        self._last_driver_action_launched = True

        # Stop discoverer and release virtual controller handles first.
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()
        from discoverer import emergency_cleanup
        emergency_cleanup()

        progress_win = tk.Toplevel(self.root)
        progress_win.title(f"{title_verb} {spec.display_name} Driver")
        progress_w = int(460 * scaling_factor)
        progress_h = int(140 * scaling_factor)
        progress_win.resizable(False, False)
        progress_win.config(bg="#1E1E1E")
        progress_win.transient(self.root)
        progress_win.grab_set()
        self.center_window_on_root(progress_win, progress_w, progress_h)

        label = tk.Label(
            progress_win,
            text=f"Downloading {spec.display_name} driver...",
            fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")),
            justify="center"
        )
        label.pack(pady=int(45 * scaling_factor))

        state = {"result": None, "installer_path": None, "error": None, "exit_code": None}

        def set_label(text):
            try:
                label.config(text=text)
            except Exception:
                pass

        def progress_cb(filename, downloaded, total):
            if total and total > 0:
                pct = int(downloaded * 100 / total)
                self.root.after(0, set_label, f"Downloading {spec.display_name} driver... {pct}%")
            else:
                mb = downloaded / (1024 * 1024)
                self.root.after(0, set_label, f"Downloading {spec.display_name} driver... {mb:.1f} MB")

        def do_download():
            try:
                dest_dir = make_download_dir(dl_key)
                installer = download_spec_files(spec, dest_dir, progress_cb)
                state["installer_path"] = installer
            except Exception as e:
                state["error"] = str(e)
            self.root.after(0, after_download)

        def after_download():
            if state["error"]:
                self._last_driver_action_launched = False
                progress_win.grab_release()
                progress_win.destroy()
                self.show_centered_message(
                    "Download Error",
                    f"Failed to download the {spec.display_name} {action} script:\n{state['error']}\n\n"
                    "Please check your internet connection and try again."
                )
                if discoverer_was_running:
                    self.start_discoverer_thread()
                return
            set_label(f"{gerund} {spec.display_name} driver...\nPlease authorize the UAC prompt if asked.")
            self.root.after(50, launch_installer)

        def launch_installer():
            kind = spec.run[0]
            installer_path = state["installer_path"]
            if kind == "exe":
                lp_file = installer_path
                lp_params = spec.run[2]
            else:  # ps1
                lp_file = "powershell.exe"
                lp_params = self._ps_hidden_args(installer_path)

            hProcess = self._launch_elevated(
                lp_file, lp_params, progress_win=progress_win,
                lp_dir=os.path.dirname(installer_path))
            if not hProcess:
                self._last_driver_action_launched = False
                progress_win.grab_release()
                progress_win.destroy()
                self.show_centered_message(
                    "Error",
                    f"{spec.display_name} {action} was cancelled or failed to start (UAC prompt declined)."
                )
                if discoverer_was_running:
                    self.start_discoverer_thread()
                return

            def check_process():
                if hProcess:
                    res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                    if res == WAIT_TIMEOUT:
                        progress_win.after(200, check_process)
                        return
                    exit_code = wintypes.DWORD()
                    ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                    state["exit_code"] = exit_code.value
                    ctypes.windll.kernel32.CloseHandle(hProcess)
                progress_win.grab_release()
                progress_win.destroy()

            progress_win.after(200, check_process)

        threading.Thread(target=do_download, daemon=True).start()
        self.root.wait_window(progress_win)

        action_ok = False
        try:
            action_ok = state["exit_code"] == 0 and bool(verify_fn())
        except Exception as e:
            logger.error(f"Driver verification failed for {driver_key} ({action}): {e}")

        if action_ok:
            if show_success_msg:
                self.show_centered_message("Success", f"{spec.display_name} driver {past} successfully.")
        elif state["error"] is None:
            detail = ""
            if driver_key == "WinUHid" and action == "uninstall":
                detail = "\n\n" + self._read_winuhid_uninstall_log()
            elif driver_key == "ViGEmBus" and action == "uninstall":
                detail = "\n\n" + self._read_vigembus_uninstall_log()
            self.show_centered_message(
                "Error",
                f"{spec.display_name} {action} was not completed or failed "
                f"(exit code: {state['exit_code']}).\n"
                "A system restart may be required. Please try again if the issue persists."
                f"{detail}"
            )

        if discoverer_was_running:
            self.start_discoverer_thread()
        return action_ok

    def run_driver_install(self, show_success_msg=True):
        if utils.is_packaged():
            self.show_centered_message(
                "Unavailable",
                "WinUHid Driver Mode is not available in the Microsoft Store version."
            )
            return False
        # Drivers are bundled in the package (both builds); install from the local
        # files below — never downloaded (Store policy 10.2.10.1 / 10.1.5).
        import sys
        import os
        from tkinter import messagebox

        # Stop discoverer before installation
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()
            
        # Run emergency cleanup to close all virtual controller handles immediately
        from discoverer import emergency_cleanup
        emergency_cleanup()

        install_ps1 = get_driver_path("install_driver.ps1")
        if os.path.exists(install_ps1):
            try:
                progress_win = tk.Toplevel(self.root)
                progress_win.title("Driver Installation")
                progress_w = int(450 * scaling_factor)
                progress_h = int(130 * scaling_factor)
                progress_win.resizable(False, False)
                progress_win.config(bg="#1E1E1E")
                progress_win.transient(self.root)
                progress_win.grab_set()
                self.center_window_on_root(progress_win, progress_w, progress_h)
                
                label = tk.Label(
                    progress_win,
                    text="Installing WinUHid Driver...\nPlease authorize the UAC prompt if asked.",
                    fg="white", bg="#1E1E1E",
                    font=scale_font(("Arial", 11, "bold"))
                )
                label.pack(pady=int(40 * scaling_factor))
                
                # Bypassing CMD and launching powershell directly via ShellExecuteExW (runas verb)
                hProcess = self._launch_elevated("powershell.exe", self._ps_hidden_args(install_ps1), progress_win=progress_win)
                if not hProcess:
                    # User cancelled the UAC prompt or it failed
                    progress_win.grab_release()
                    progress_win.destroy()
                    self.show_centered_message("Error", "Driver installation was cancelled or failed to start (UAC prompt declined).")
                    if discoverer_was_running:
                        self.start_discoverer_thread()
                    return

                proc_exit_code = [0]

                def check_process():
                    if hProcess:
                        res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                        if res == WAIT_TIMEOUT:
                            progress_win.after(200, check_process)
                        else:
                            exit_code = wintypes.DWORD()
                            ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                            ctypes.windll.kernel32.CloseHandle(hProcess)
                            proc_exit_code[0] = exit_code.value
                            progress_win.grab_release()
                            progress_win.destroy()
                    else:
                        progress_win.grab_release()
                        progress_win.destroy()
                            
                progress_win.after(200, check_process)
                self.root.wait_window(progress_win)
                
                logger.info(f"Driver installer process exited with code: {proc_exit_code[0]}")
                
                invalidate_driver_status_cache("winuhid")
                driver_status = get_winuhid_status()
                # When the layers cannot be read, the runtime smoke test is the verdict;
                # otherwise a Win10 install that actually succeeded reports as failed.
                runtime_ok = ((driver_status.installed or driver_status.unknown)
                              and verify_winuhid_runtime())
                driver_installed_ok = proc_exit_code[0] == 0 and runtime_ok
                if driver_installed_ok:
                    CONFIG.driver_installed = True
                    # Device creation follows the active Profile, never Driver Mode.
                    keyboard_output.initialize()
                    CONFIG._bump_settings_generation()
                    CONFIG.save_config()
                    self.wake_controller_mouse_output_reconcile()
                    self.refresh_profile_switching_combo_trigger_ui()
                    if show_success_msg:
                        self.show_centered_message("Success", "WinUHid driver installed successfully.")
                else:
                    install_log = self._read_winuhid_operation_log("install")
                    self.show_centered_message(
                        "Error",
                        "Driver installation was not completed or failed.\n\n"
                        f"Exit code: {proc_exit_code[0]}\nRuntime smoke test: {runtime_ok}\n"
                        f"{driver_status.describe()}\n\nInstaller details:\n{install_log}"
                    )
                    if getattr(CONFIG, "keyboard_output_mode", None) == keyboard_output.RAW_INPUT:
                        keyboard_output.activate_raw_input(save=False)
                self.update_driver_button()
            except Exception as e:
                self.show_centered_message("Error", f"Failed to start the installer: {e}")
        else:
            self.show_centered_message("Error", "Could not find install_driver.ps1. Please verify the integrity of the application files.")

        if discoverer_was_running:
            self.start_discoverer_thread()
        return bool(locals().get('driver_installed_ok', False))

    def run_driver_uninstall(self):
        # MSIX may remove an externally installed WinUHid, but it must never
        # install or repair one.  The uninstall script is bundled locally so
        # this path does not download or acquire software at runtime.
        import sys
        import os
        from tkinter import messagebox

        # Stop discoverer before uninstallation
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()

        # Run emergency cleanup to close all virtual controller handles immediately
        from discoverer import emergency_cleanup
        emergency_cleanup()

        uninstall_ps1 = get_driver_path("uninstall_driver.ps1")
        if os.path.exists(uninstall_ps1):
            try:
                progress_win = tk.Toplevel(self.root)
                progress_win.title("Driver Uninstallation")
                progress_w = int(450 * scaling_factor)
                progress_h = int(130 * scaling_factor)
                progress_win.resizable(False, False)
                progress_win.config(bg="#1E1E1E")
                progress_win.transient(self.root)
                progress_win.grab_set()
                self.center_window_on_root(progress_win, progress_w, progress_h)
                
                label = tk.Label(
                    progress_win,
                    text="Uninstalling WinUHid Driver...\nPlease authorize the UAC prompt if asked.",
                    fg="white", bg="#1E1E1E",
                    font=scale_font(("Arial", 11, "bold"))
                )
                label.pack(pady=int(40 * scaling_factor))
                
                # Bypassing CMD and launching powershell directly via ShellExecuteExW (runas verb)
                hProcess = self._launch_elevated("powershell.exe", self._ps_hidden_args(uninstall_ps1), progress_win=progress_win)
                if not hProcess:
                    # User cancelled the UAC prompt or it failed
                    progress_win.grab_release()
                    progress_win.destroy()
                    self.show_centered_message("Error", "Driver uninstallation was cancelled or failed to start (UAC prompt declined).")
                    if discoverer_was_running:
                        self.start_discoverer_thread()
                    return

                proc_exit_code = [0]

                def check_process():
                    if hProcess:
                        res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                        if res == WAIT_TIMEOUT:
                            progress_win.after(200, check_process)
                        else:
                            exit_code = wintypes.DWORD()
                            ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                            ctypes.windll.kernel32.CloseHandle(hProcess)
                            proc_exit_code[0] = exit_code.value
                            progress_win.grab_release()
                            progress_win.destroy()
                    else:
                        progress_win.grab_release()
                        progress_win.destroy()
                            
                progress_win.after(200, check_process)
                self.root.wait_window(progress_win)
                
                logger.info(f"Driver uninstaller process exited with code: {proc_exit_code[0]}")
                
                # Now that progress_win is destroyed, check if it was removed
                invalidate_driver_status_cache("winuhid")
                driver_status = get_winuhid_status()
                driver_removed_ok = proc_exit_code[0] == 0 and removal_verified(
                    driver_status, verify_winuhid_runtime)
                if driver_removed_ok:
                    CONFIG.driver_installed = False
                    keyboard_output.activate_standard(save=False)
                    raw_input_mouse.shutdown()
                    # Preserve each Profile's requested modes.  With the driver
                    # absent their effective output is Win32 API; reinstalling
                    # restores the saved Profile preference.
                    CONFIG._bump_settings_generation()
                    CONFIG.save_config()
                    self.wake_controller_mouse_output_reconcile()
                    self.refresh_profile_switching_combo_trigger_ui()
                    if utils.is_packaged():
                        refresh_packaged_winuhid_capability()
                        # A removed active WinUHid cannot keep virtual devices
                        # alive.  Its stand-in takes over; the normal
                        # driver-change path performs its readiness check and
                        # recreates the virtual controller safely.
                        if getattr(CONFIG, "driver_type", "") == "WinUHid":
                            stand_in = CONFIG.begin_winuhid_fallback()[0]
                            if stand_in == "USBIP" and (
                                    getattr(self, "_usbip_restart_pending", False)
                                    or not self._usbip_ready_or_install()):
                                stand_in = "ViGEmBus"
                            self.update_driver_type_setting(stand_in, persist_preference=False)
                    self.show_centered_message("Success", "WinUHid driver uninstalled successfully.")
                else:
                    uninstall_log = self._read_winuhid_uninstall_log()
                    self.show_centered_message(
                        "Error",
                        "Driver uninstallation failed or left WinUHid components behind.\n\n"
                        f"Exit code: {proc_exit_code[0]}\n{driver_status.describe()}"
                        f"\n\nUninstaller details:\n{uninstall_log}"
                    )
                    if getattr(CONFIG, "keyboard_output_mode", None) == keyboard_output.RAW_INPUT:
                        keyboard_output.activate_raw_input(save=False)
                self.update_driver_button()
            except Exception as e:
                self.show_centered_message("Error", f"Failed to start the uninstaller: {e}")
        else:
            self.show_centered_message("Error", "Could not find uninstall_driver.ps1. Please verify the integrity of the application files.")

        if discoverer_was_running:
            self.start_discoverer_thread()
        return bool(locals().get('driver_removed_ok', False))

    def stop_discoverer_thread(self):
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            logger.info("Stopping discoverer thread...")
            self.quit_event.set()
            self.discoverer_thread.join(timeout=5.0)
            self.discoverer_thread = None

    def start_discoverer_thread(self, startup_bridge_context=None):
        self.stop_discoverer_thread()
        self.quit_event.clear()
        
        def run():
            _set_current_thread_priority(1)
            from discoverer import start_discoverer
            start_discoverer(self.discoverer_callback, self.quit_event, startup_bridge_context)
            
        logger.info("Starting discoverer thread...")
        self.discoverer_thread = threading.Thread(target=run, daemon=True)
        self.discoverer_thread.start()

    def run_vigembus_uninstall(self):
        # Uninstall from the bundled script (both builds); nothing downloaded.
        import sys
        import os
        from tkinter import messagebox

        # Stop discoverer before uninstallation
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()
            
        # Run emergency cleanup to close all virtual controller handles immediately
        from discoverer import emergency_cleanup
        emergency_cleanup()

        uninstall_ps1 = get_driver_path("uninstall_vigembus.ps1")
        if os.path.exists(uninstall_ps1):
            try:
                progress_win = tk.Toplevel(self.root)
                progress_win.title("ViGEmBus Uninstallation")
                progress_w = int(450 * scaling_factor)
                progress_h = int(130 * scaling_factor)
                progress_win.resizable(False, False)
                progress_win.config(bg="#1E1E1E")
                progress_win.transient(self.root)
                progress_win.grab_set()
                self.center_window_on_root(progress_win, progress_w, progress_h)
                
                label = tk.Label(
                    progress_win,
                    text="Uninstalling ViGEmBus Driver...\nPlease authorize the UAC prompt if asked.",
                    fg="white", bg="#1E1E1E",
                    font=scale_font(("Arial", 11, "bold"))
                )
                label.pack(pady=int(40 * scaling_factor))
                
                # Bypassing CMD and launching powershell directly via ShellExecuteExW (runas verb)
                hProcess = self._launch_elevated("powershell.exe", self._ps_hidden_args(uninstall_ps1), progress_win=progress_win)
                if not hProcess:
                    # User cancelled the UAC prompt or it failed
                    progress_win.grab_release()
                    progress_win.destroy()
                    self.show_centered_message("Error", "ViGEmBus uninstallation was cancelled or failed to start (UAC prompt declined).")
                    if discoverer_was_running:
                        self.start_discoverer_thread()
                    return

                proc_exit_code = [0]

                def check_process():
                    if hProcess:
                        res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                        if res == WAIT_TIMEOUT:
                            progress_win.after(200, check_process)
                        else:
                            exit_code = wintypes.DWORD()
                            ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                            ctypes.windll.kernel32.CloseHandle(hProcess)
                            proc_exit_code[0] = exit_code.value
                            progress_win.grab_release()
                            progress_win.destroy()
                    else:
                        progress_win.grab_release()
                        progress_win.destroy()
                            
                progress_win.after(200, check_process)
                self.root.wait_window(progress_win)
                
                logger.info(f"ViGEmBus uninstaller process exited with code: {proc_exit_code[0]}")
                
                invalidate_driver_status_cache("vigembus")
                status = get_vigembus_status()
                driver_removed_ok = proc_exit_code[0] == 0 and removal_verified(
                    status, verify_vigembus_runtime)
                if driver_removed_ok:
                    CONFIG.vigembus_installed = False
                    CONFIG.save_config()
                    self.show_centered_message("Success", "ViGEmBus driver uninstalled successfully. A system reboot is highly recommended.")
                else:
                    self.show_centered_message(
                        "Error",
                        "ViGEmBus uninstallation failed or left components behind.\n\n"
                        f"Exit code: {proc_exit_code[0]}\n{status.describe()}\n\n"
                        f"Uninstaller details:\n{self._read_vigembus_uninstall_log()}"
                    )
                self.update_driver_button()
            except Exception as e:
                self.show_centered_message("Error", f"Failed to start the uninstaller: {e}")
        else:
            self.show_centered_message("Error", "Could not find uninstall_vigembus.ps1. Please verify the integrity of the application files.")

        if discoverer_was_running:
            self.start_discoverer_thread()
        return bool(locals().get('driver_removed_ok', False))

    def on_driver_btn_clicked(self):
        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        if driver_type == "ViGEmBus":
            vigem_status = get_vigembus_status()
            if vigem_status.state == VIGEMBUS_HEALTHY:
                if self.ask_centered_yes_no("Uninstall Driver", "Are you sure you want to uninstall the ViGEmBus driver?\n(Requires administrator privileges.)"):
                    self.run_vigembus_uninstall()
            elif vigem_status.state == VIGEMBUS_PARTIAL:
                if self.ask_centered_yes_no(
                    "Repair Driver",
                    "ViGEmBus is partially installed. Clean up all broken nodes and reinstall it?\n\n"
                    f"{vigem_status.describe()}\n\n(Requires administrator privileges.)"
                ):
                    if self.run_vigembus_uninstall():
                        installed = self.install_vigembus_driver(show_success_msg=True)
                        if installed:
                            CONFIG.vigembus_installed = True
                            CONFIG.save_config()
                        self.update_driver_button()
            else:
                installed = self.install_vigembus_driver(show_success_msg=True)
                if installed:
                    CONFIG.vigembus_installed = True
                    CONFIG.save_config()
                self.update_driver_button()
        else:
            self.on_winuhid_manager_driver_action()

    def close_winuhid_driver_manager(self):
        popup = getattr(self, "winuhid_manager_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.winuhid_manager_popup = None
        self.winuhid_manager_popup_anchor = None
        bind_id = getattr(self, "winuhid_manager_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass
            self.winuhid_manager_popup_bind_id = None

    def bind_winuhid_driver_manager_outside_click(self):
        popup = getattr(self, "winuhid_manager_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        bind_id = getattr(self, "winuhid_manager_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass

        def close_if_outside(event):
            current = getattr(self, "winuhid_manager_popup", None)
            if current is None or not current.winfo_exists():
                self.close_winuhid_driver_manager()
                return
            if self._event_in_widget(current, event):
                return
            if self._event_in_widget(getattr(self, "winuhid_manager_popup_anchor", None), event):
                return
            self.close_winuhid_driver_manager()

        self.winuhid_manager_popup_bind_id = self.root.bind(
            "<ButtonPress>", close_if_outside, add="+")

    def open_winuhid_driver_manager(self, anchor_widget=None):
        anchor_widget = anchor_widget or getattr(self, "driver_frame", None)
        existing = getattr(self, "winuhid_manager_popup", None)
        if (existing is not None and existing.winfo_exists()
                and getattr(self, "winuhid_manager_popup_anchor", None) is anchor_widget):
            self.close_winuhid_driver_manager()
            return
        self.close_winuhid_driver_manager()

        spacing = int(8 * scaling_factor)
        popup = tk.Frame(
            self.root, bg=background_color, bd=1, relief=tk.SOLID,
            padx=spacing, pady=spacing)
        self.winuhid_manager_popup = popup
        self.winuhid_manager_popup_anchor = anchor_widget

        self.winuhid_manager_keyboard_button = tk.Button(
            popup, text="", bg=button_gray, fg=text_color,
            activebackground=button_gray, activeforeground=text_color,
            bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")),
            command=self.toggle_winuhid_keyboard_output,
        )
        self.winuhid_manager_keyboard_button.pack(
            fill=tk.X, padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        self.winuhid_manager_mouse_button = tk.Button(
            popup, text="", bg=button_gray, fg=text_color,
            activebackground=button_gray, activeforeground=text_color,
            bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")),
            command=self.toggle_winuhid_mouse_output,
        )
        self.winuhid_manager_mouse_button.pack(
            fill=tk.X, padx=int(2 * scaling_factor), pady=(spacing, int(2 * scaling_factor)))

        self.winuhid_manager_driver_button = tk.Button(
            popup, text="", bg=button_gray, fg=text_color,
            activebackground=button_gray, activeforeground=text_color,
            bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")),
            command=self.on_winuhid_manager_driver_action,
        )
        self.winuhid_manager_driver_button.pack(
            fill=tk.X, padx=int(2 * scaling_factor), pady=(spacing, int(2 * scaling_factor)))

        popup.place(in_=self.root, x=-10000, y=-10000)
        popup.update_idletasks()
        self._place_popup_within_root_bounds(
            popup, anchor_widget, position_adjust=(2, -2))
        self.root.after(100, self.bind_winuhid_driver_manager_outside_click)
        self.refresh_winuhid_driver_manager(initialize_keyboard=True)

    def refresh_winuhid_driver_manager(self, initialize_keyboard=False):
        popup = getattr(self, "winuhid_manager_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        invalidate_driver_status_cache("winuhid")
        status = get_winuhid_status(use_cache=False)
        self._winuhid_manager_status = status
        if status.state == WINUHID_HEALTHY:
            action_text = "Uninstall WinUHid Driver"
        else:
            action_text = "Install WinUHid Driver"
        if initialize_keyboard:
            keyboard_output.initialize()
        self.winuhid_manager_driver_button.config(text=action_text, state=tk.NORMAL)
        keyboard_label = ("WinUHid Virtual HID"
                          if keyboard_output.effective_mode() == keyboard_output.RAW_INPUT
                          else "Win32 API")
        mouse_raw = (raw_input_mouse.requested_mode() == "Raw Input"
                     and status.state == WINUHID_HEALTHY)
        self.winuhid_manager_keyboard_button.config(
            text=f"Keyboard: {keyboard_label}", state=tk.NORMAL)
        self.winuhid_manager_mouse_button.config(
            text=f"Mouse: {'WinUHid Virtual HID' if mouse_raw else 'Win32 API'}", state=tk.NORMAL)

    def on_winuhid_manager_driver_action(self):
        status = get_winuhid_status(use_cache=False)
        if status.state == WINUHID_HEALTHY:
            if self.ask_centered_yes_no(
                    "Uninstall WinUHid Driver",
                    "Uninstall WinUHid and use Win32 API output until it is reinstalled?\n"
                    "(Requires administrator privileges.)"):
                self.run_driver_uninstall()
        elif status.state == WINUHID_PARTIAL:
            if self.ask_centered_yes_no(
                    "Repair WinUHid Driver",
                    "WinUHid is partially installed. Clean up the broken installation "
                    "and reinstall it?\n\n" + status.describe()
                    + "\n\n(Requires administrator privileges.)"):
                if self.run_driver_uninstall():
                    self.run_driver_install()
        else:
            self.run_driver_install()
        self.refresh_winuhid_driver_manager()

    def toggle_winuhid_keyboard_output(self):
        button = getattr(self, "profile_keyboard_output_btn", None)
        if button is not None:
            button.config(state=tk.DISABLED)
        try:
            if keyboard_output.effective_mode() == keyboard_output.RAW_INPUT:
                keyboard_output.activate_standard(save=True)
            else:
                status = get_winuhid_status(use_cache=False)
                if status.state != WINUHID_HEALTHY:
                    return
                if not keyboard_output.activate_raw_input(save=True):
                    self.show_centered_message(
                        "Keyboard Raw Input Error",
                        "The WinUHid driver is present, but the virtual keyboard could not "
                        "be created. Keyboard output remains Standard.")
        finally:
            self.refresh_profile_switching_combo_trigger_ui()

    def toggle_winuhid_mouse_output(self):
        button = getattr(self, "profile_mouse_output_btn", None)
        if button is not None:
            button.config(state=tk.DISABLED)
        try:
            status = get_winuhid_status(use_cache=False)
            effective_raw = (raw_input_mouse.requested_mode() == "Raw Input"
                             and status.state == WINUHID_HEALTHY)
            if effective_raw:
                CONFIG.mouse_output_mode = "Standard"
            else:
                if status.state != WINUHID_HEALTHY:
                    return
                CONFIG.mouse_output_mode = "Raw Input"
            CONFIG.save_config()
            self.wake_controller_mouse_output_reconcile()
        finally:
            self.refresh_profile_switching_combo_trigger_ui()

    def wake_controller_mouse_output_reconcile(self):
        """Wake every physical controller, including Full power-saving sleepers."""
        seen = set()
        for vc in VIRTUAL_CONTROLLERS:
            for controller in (getattr(vc, "controllers", ()) or ()):
                identity = id(controller)
                if identity in seen:
                    continue
                seen.add(identity)
                wake = getattr(controller, "_interp_wake_event", None)
                if wake is not None:
                    wake.set()

    def wired_controller_label(self, sentence=False):
        """UI name for the wired pad(s) currently connected."""
        return wired_controller_label(
            getattr(self, "wired_controller_pids", ()) or (), sentence=sentence)

    def update_driver_buttons_visibility(self):
        if not hasattr(self, 'top_btn_frame'):
            return
        scaling_factor = getattr(self, 'scaling_factor', 1.0)
        
        # First, unpack all frames from top_btn_frame to preserve order
        if hasattr(self, 'driver_frame'): self.driver_frame.pack_forget()
        if hasattr(self, 'wired_pro_settings_frame'): self.wired_pro_settings_frame.pack_forget()
        if hasattr(self, 'power_saving_frame'): self.power_saving_frame.pack_forget()
        if hasattr(self, 'esp32s3_frame'): self.esp32s3_frame.pack_forget()
        if hasattr(self, 'hidhide_frame'): self.hidhide_frame.pack_forget()
        if hasattr(self, 'usbip_frame'): self.usbip_frame.pack_forget()
        if hasattr(self, 'startup_frame'): self.startup_frame.pack_forget()
        if hasattr(self, 'min_frame'): self.min_frame.pack_forget()
        if hasattr(self, 'hide_frame'): self.hide_frame.pack_forget()
        
        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        if (driver_type != "WinUHid"
                or (utils.is_packaged() and not packaged_winuhid_available())):
            self.close_winuhid_driver_manager()
        
        # Pack the active driver button.  MSIX exposes WinUHid's uninstall
        # operation only when a healthy external copy is present; installation
        # remains an external Manager responsibility.
        if driver_type == "USBIP":
            if hasattr(self, 'usbip_frame'):
                self.usbip_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        elif not (utils.is_packaged()
                  and driver_type == "WinUHid"
                  and not packaged_winuhid_available()):
            if hasattr(self, 'driver_frame'):
                self.driver_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        # Firmware management must remain reachable for a factory-state board.
        # Detection controls the label/color only; hiding this entry creates a
        # deadlock because unverified candidates are intentionally discovered
        # only inside the firmware dialog.
        if hasattr(self, 'esp32s3_frame'):
            esp_status = getattr(self, 'esp32s3_bridge_status', None)
            update_needed = bool(esp_status and getattr(esp_status, 'firmware_update_required', False))
            not_installed = bool(esp_status and not getattr(esp_status, 'firmware_installed', True))
            otg_only = bool(esp_status and getattr(esp_status, 'otg_only', False))
            # Orange "Install ESP32-S3 Driver" when OTG connected with wrong/missing firmware
            if otg_only and (update_needed or not_installed):
                btn_color = "#CC5500"
                btn_text = "Install ESP32-S3 Driver"
            elif update_needed:
                btn_color = "#CC5500"
                btn_text = "ESP32-S3: Update Available"
            else:
                btn_color = button_gray
                btn_text = "ESP32-S3 N16R8 Driver"
            if hasattr(self, 'esp32s3_frame'):
                self.esp32s3_frame.config(bg=btn_color)
            if hasattr(self, 'esp32s3_btn'):
                self.esp32s3_btn.config(text=btn_text, bg=btn_color)
            self.esp32s3_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        if hasattr(self, 'wired_pro_settings_frame'):
            # Name the button after whatever is actually plugged in.
            if hasattr(self, 'wired_pro_settings_btn'):
                self.wired_pro_settings_btn.config(text=self.wired_controller_label())
            self.wired_pro_settings_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        if hasattr(self, 'power_saving_frame'):
            self.power_saving_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        # Pack the rest of the buttons
        if hasattr(self, 'startup_frame'): self.startup_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        if hasattr(self, 'min_frame'): self.min_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        if hasattr(self, 'hide_frame'): self.hide_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        self.update_header_status()

    def _kofi_anchor(self):
        """Return (center_x, bottom_y) in screen pixels just below the Ko-fi button."""
        self.root.update_idletasks()
        button = getattr(self, "kofi_button", None)
        if button is not None and button.winfo_exists():
            return (
                button.winfo_rootx() + button.winfo_width() // 2,
                button.winfo_rooty() + button.winfo_height(),
            )
        return (
            self.root.winfo_rootx() + self.root.winfo_width() // 2,
            self.root.winfo_rooty(),
        )

    def _open_kofi_window(self):
        """Toggle the Ko-fi donation popup.

        The widget runs in a separate pywebview process (mirrors the DualSense
        server child) so pywebview owns its own main thread/event loop and does
        not collide with the Tkinter main loop. The process is kept alive across
        opens: dismissing only *hides* the window so the Ko-fi page never
        reloads. Clicking the button toggles show/hide; clicking elsewhere in the
        app hides it. Falls back to the system browser if the child cannot be
        launched, so the donation link never breaks.
        """
        process = getattr(self, "_kofi_process", None)
        if process is not None and process.poll() is None and getattr(
                self, "_kofi_closing", False):
            # Preserve the click while the previous WebView2 process completes
            # its graceful shutdown; never write to its already-closed stdin.
            self._kofi_reopen_after_close = True
            return
        if process is not None and process.poll() is None:
            # The button toggles: hide when shown, show when hidden. (Clicks that
            # land on the button are excluded from the outside-click dismissal by
            # _click_on_kofi_button, so this handler alone drives the toggle.)
            if getattr(self, "_kofi_visible", False):
                self._hide_kofi_window()
            else:
                self._show_kofi_window()
            return
        self._spawn_kofi_window()

    def _begin_kofi_placeholder_handoff(self):
        """Show the stand-in now and hand over once the child window arrives.

        Skipped when the child's window already exists on screen, where showing a
        placeholder would only add a flash before an already-instant open.
        """
        if getattr(self, "_kofi_window_ready", False):
            return
        self._show_kofi_placeholder()
        self._cancel_kofi_ready_poll()
        self._poll_kofi_window_ready()

    def _kofi_root_dpi_ratio(self):
        """Windows' own DPI scale for the monitor the main window is on."""
        try:
            get_dpi = getattr(ctypes.windll.user32, "GetDpiForWindow", None)
            root_hwnd = self.get_root_hwnd()
            if get_dpi is not None and root_hwnd:
                dpi = int(get_dpi(int(root_hwnd)))
                if dpi > 0:
                    return dpi / 96.0
        except Exception:
            pass
        return 1.0

    # Never shrink the popup past this, even on a very short work area; below it
    # the Ko-fi form stops being usable and a scrollbar is the better trade.
    _KOFI_MIN_SCALE = 0.55

    def _kofi_scale(self, anchor_bottom_y=None):
        """Scale for the popup, on the app's own scaling rule rather than raw DPI.

        The rest of the UI is sized by `scaling_factor`, which is deliberately
        DPI-independent and already tracks the usable work area. Sizing the popup
        by the raw DPI ratio instead made it disagree with the app on every
        display whose scale did not happen to match, and at the current design
        height it ran off the bottom of a 1080p screen entirely.

        The result is additionally clamped so the panel always fits between the
        button and the bottom of the work area - that is what keeps the whole
        Ko-fi page reachable on short screens.
        """
        from kofi_webview import _VIEW_WIDTH, _VIEW_HEIGHT

        scale = float(scaling_factor) if scaling_factor else 1.0
        if anchor_bottom_y is None:
            anchor_bottom_y = self._kofi_anchor()[1]
        try:
            work_area = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(
                    0x0030, 0, ctypes.byref(work_area), 0):
                available_height = work_area.bottom - int(anchor_bottom_y)
                available_width = work_area.right - work_area.left
                if available_height > 0:
                    scale = min(scale, available_height / float(_VIEW_HEIGHT))
                if available_width > 0:
                    scale = min(scale, available_width / float(_VIEW_WIDTH))
        except Exception:
            pass
        return max(self._KOFI_MIN_SCALE, scale)

    def _kofi_popup_geometry(self):
        """(width, height, left, top) the Ko-fi popup will occupy, in screen pixels.

        Must match _position_native_window in kofi_webview.py exactly, or the
        hand-off from this placeholder to the real window is visible as a jump.
        Tk's own screen coordinates are physical pixels here (verified against
        GetWindowRect), which is the same space the child positions itself in.
        """
        from kofi_webview import _VIEW_WIDTH, _VIEW_HEIGHT

        anchor_center_x, anchor_bottom_y = self._kofi_anchor()
        # While a child is running it keeps the scale it was launched with, so
        # the expected geometry has to use that too. Recomputing it here would
        # disagree the moment the main window is dragged, and the hand-off waits
        # on the two agreeing exactly.
        scale = getattr(self, "_kofi_active_scale", None)
        if not scale:
            scale = self._kofi_scale(anchor_bottom_y)
        width = int(round(_VIEW_WIDTH * scale))
        height = int(round(_VIEW_HEIGHT * scale))
        # Same rounding as the child: `- width // 2` would drift by a pixel.
        left = int(round(anchor_center_x - width / 2.0))
        return width, height, left, int(anchor_bottom_y)

    def _show_kofi_placeholder(self):
        """Put a stand-in window under the button immediately.

        Starting the child costs about a second (process start-up plus WebView2
        initialisation), which is long enough for the button to feel broken. This
        Tk window takes single-digit milliseconds and looks identical to the
        loading state the child shows, so the click always produces a window at
        once and the real one takes over silently.
        """
        from kofi_webview import _PAGE_BG

        width, height, left, top = self._kofi_popup_geometry()
        placeholder = getattr(self, "_kofi_placeholder", None)
        try:
            if placeholder is None or not placeholder.winfo_exists():
                placeholder = tk.Toplevel(self.root)
                # Borderless and out of the taskbar, matching the child's
                # tool-window style; overrideredirect also keeps focus put.
                placeholder.overrideredirect(True)
                placeholder.configure(bg=_PAGE_BG)
                placeholder.transient(self.root)
                tk.Label(
                    placeholder,
                    text="Loading Ko-fi…",
                    bg=_PAGE_BG,
                    fg="#8a8a8a",
                    font=scale_font(("Segoe UI", 11)),
                ).place(relx=0.5, rely=0.5, anchor=tk.CENTER)
                # Clicking the placeholder must not dismiss it, the same way
                # clicking the real popup does not.
                placeholder.bind("<ButtonPress>", lambda _e: "break")
                self._kofi_placeholder = placeholder
                self._own_placeholder_to_main_window(
                    placeholder, self.get_root_hwnd())
                self._round_placeholder_corners(placeholder)
            placeholder.geometry(f"{width}x{height}+{left}+{top}")
            placeholder.deiconify()
            placeholder.lift()
            placeholder.update_idletasks()
        except Exception as e:
            logger.debug(f"Failed to show Ko-fi placeholder: {e}")

    @staticmethod
    def _own_placeholder_to_main_window(placeholder, owner_hwnd):
        """Make the stand-in an owned window of the main GUI window.

        Tk's transient() does not establish a Win32 owner for an overrideredirect
        window, so the main window would sit in front of it - and clicking the
        Ko-fi button is itself what activates and raises the main window, so the
        stand-in was being covered the instant it appeared. Windows always keeps
        an owned window above its owner, which is the same mechanism the real
        popup already uses (see _set_owner in kofi_webview.py).
        """
        if not owner_hwnd or sys.platform != "win32":
            return
        try:
            # wm_frame() is the top-level handle and is only valid once realized;
            # winfo_id() would give the inner Tk window instead.
            placeholder.update_idletasks()
            hwnd = int(placeholder.wm_frame(), 16)
            user32 = ctypes.windll.user32
            GWLP_HWNDPARENT = -8
            set_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
            set_long(wintypes.HWND(hwnd), GWLP_HWNDPARENT,
                     wintypes.HWND(int(owner_hwnd)))
        except Exception as e:
            # Falling back to the previous behaviour is survivable: the popup
            # still opens, it just may be covered by the main window.
            logger.debug(f"Could not own the Ko-fi placeholder to the main window: {e}")

    @staticmethod
    def _round_placeholder_corners(placeholder):
        """Round the stand-in's corners to match the real popup.

        Windows 11 rounds ordinary top-level windows itself, which is why the
        Ko-fi window has rounded corners, but an overrideredirect window has no
        frame for it to round - so the stand-in came out square and the hand-off
        changed shape. Asking DWM for rounded corners explicitly fixes that.
        On Windows 10 the attribute does not exist and the call simply fails,
        which is correct: nothing is rounded there, including the real popup.
        """
        if sys.platform != "win32":
            return
        try:
            placeholder.update_idletasks()
            hwnd = int(placeholder.wm_frame(), 16)
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_ROUND = 2
            preference = ctypes.c_int(DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), DWMWA_WINDOW_CORNER_PREFERENCE,
                ctypes.byref(preference), ctypes.sizeof(preference))
        except Exception as e:
            logger.debug(f"Could not round the Ko-fi placeholder corners: {e}")

    def _hide_kofi_placeholder(self):
        """Remove the stand-in, either on hand-off or when the popup is dismissed."""
        self._cancel_kofi_ready_poll()
        placeholder = getattr(self, "_kofi_placeholder", None)
        self._kofi_placeholder = None
        if placeholder is None:
            return
        try:
            placeholder.destroy()
        except Exception:
            pass

    def _reposition_kofi_placeholder(self):
        placeholder = getattr(self, "_kofi_placeholder", None)
        if placeholder is None:
            return
        try:
            if not placeholder.winfo_exists():
                self._kofi_placeholder = None
                return
            width, height, left, top = self._kofi_popup_geometry()
            placeholder.geometry(f"{width}x{height}+{left}+{top}")
        except Exception:
            pass

    # The child's window may be a couple of pixels off if Windows clamps it.
    _KOFI_MATCH_TOLERANCE = 2

    def _kofi_child_window_in_place(self):
        """True once the child's real window sits exactly where we expect it.

        Matching the expected rectangle rather than just "visible somewhere" is
        deliberate. The child process owns several top-level windows (WebView2
        helpers), and pywebview's own window is briefly visible at its default
        position - on a secondary monitor, at that monitor's scale - before it is
        moved under the button. Handing over to that would flash a misplaced
        window, so the geometry has to agree before the placeholder goes away.
        """
        process = getattr(self, "_kofi_process", None)
        if process is None or process.poll() is not None:
            return False
        try:
            expected_w, expected_h, expected_l, expected_t = self._kofi_popup_geometry()
            user32 = ctypes.windll.user32
            target_pid = process.pid
            tolerance = self._KOFI_MATCH_TOLERANCE
            found = []

            enum_proc = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def visit(hwnd, _lparam):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value != target_pid or not user32.IsWindowVisible(hwnd):
                    return True
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    if (abs(rect.left - expected_l) <= tolerance
                            and abs(rect.top - expected_t) <= tolerance
                            and abs((rect.right - rect.left) - expected_w) <= tolerance
                            and abs((rect.bottom - rect.top) - expected_h) <= tolerance):
                        found.append(True)
                return True

            user32.EnumWindows(enum_proc(visit), 0)
            return bool(found)
        except Exception:
            return False

    # Give up waiting for the child after this long and drop the placeholder
    # rather than leaving it stuck over the app.
    _KOFI_READY_TIMEOUT_MS = 8000

    def _cancel_kofi_ready_poll(self):
        poll_id = getattr(self, "_kofi_ready_poll_id", None)
        self._kofi_ready_poll_id = None
        if poll_id:
            try:
                self.root.after_cancel(poll_id)
            except Exception:
                pass

    def _poll_kofi_window_ready(self, deadline=None):
        """Swap the placeholder out as soon as the real window is on screen."""
        self._kofi_ready_poll_id = None
        if getattr(self, "_kofi_placeholder", None) is None:
            return
        if deadline is None:
            deadline = time.time() + self._KOFI_READY_TIMEOUT_MS / 1000.0
        if self._kofi_child_window_in_place():
            self._kofi_window_ready = True
            self._hide_kofi_placeholder()
            return
        if time.time() >= deadline:
            logger.debug("Ko-fi child window did not appear before the timeout.")
            self._hide_kofi_placeholder()
            return
        try:
            self._kofi_ready_poll_id = self.root.after(
                50, lambda: self._poll_kofi_window_ready(deadline))
        except Exception:
            self._kofi_ready_poll_id = None

    def _prewarm_kofi_window(self):
        """Start the Ko-fi child while the pointer rests on the button.

        The window is created parked off-screen and the page loads straight away,
        so the click that usually follows only has to move it on-screen. Most of
        the open cost is process start-up plus the page load, and hovering buys
        enough time to absorb it. No-op when a child is already running, so a
        user who never touches the button never pays for this.
        """
        process = getattr(self, "_kofi_process", None)
        if process is not None and process.poll() is None:
            return
        self._spawn_kofi_window(prewarm=True)

    def _spawn_kofi_window(self, prewarm=False):
        """Launch the Ko-fi child process for the first time and show it.

        With prewarm=True the child is started but left parked off-screen; the
        window only appears when a later `show` command arrives.
        """
        existing = getattr(self, "_kofi_process", None)
        if existing is not None and existing.poll() is None:
            return
        self._finalize_kofi_process(existing)
        if not prewarm:
            # Put something under the button before doing any of the slow work,
            # so the click always produces a window immediately.
            self._begin_kofi_placeholder_handoff()
        try:
            import subprocess
            anchor_center_x, anchor_bottom_y = self._kofi_anchor()
            # Size the popup on the app's own scaling rule, and zoom the page by
            # the same amount so the content scales with the window instead of
            # just being cropped differently. physical px = design px * zoom * DPI,
            # so zoom = scale / dpi_ratio makes design px land on `scale` px.
            scale = self._kofi_scale(anchor_bottom_y)
            zoom = scale / (self._kofi_root_dpi_ratio() or 1.0)
            # Pin it for this child's lifetime; see _kofi_popup_geometry.
            self._kofi_active_scale = scale
            position_args = [
                "--anchor-center-x", str(anchor_center_x),
                "--anchor-bottom-y", str(anchor_bottom_y),
                "--scale", f"{scale:.6f}",
                "--zoom", f"{zoom:.6f}",
            ]
            if prewarm:
                position_args.append("--prewarm")
            # Own the popup to the main window so Windows always keeps it above
            # the main window (a background child process cannot otherwise raise
            # itself above the foreground app via SetWindowPos).
            owner_hwnd = self.get_root_hwnd()
            if owner_hwnd:
                position_args += ["--owner-hwnd", str(int(owner_hwnd))]
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--show-kofi", *position_args]
            else:
                cmd = [
                    sys.executable,
                    os.path.join(os.path.dirname(os.path.abspath(__file__)), "gui.py"),
                    "--show-kofi",
                    *position_args,
                ]
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            # stdin is our command channel for later hide/show/quit requests.
            self._kofi_process = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, creationflags=flags
            )
            self._assign_kofi_process_job(self._kofi_process)
            self._kofi_process_generation = getattr(
                self, "_kofi_process_generation", 0) + 1
            self._kofi_closing = False
            self._poll_kofi_process()
            if prewarm:
                # Nothing is on screen yet, so there is no popup to dismiss.
                # Reuse the idle timer so a hover that never becomes a click
                # still releases the child.
                self._kofi_visible = False
                self._schedule_kofi_idle_close()
                return
            self._kofi_visible = True
            self._kofi_shown_at = time.time()
            self._bind_kofi_outside_click()
        except Exception as e:
            self._close_kofi_window()
            self._hide_kofi_placeholder()
            logger.error(f"Failed to open Ko-fi webview window, falling back to browser: {e}")
            try:
                webbrowser.open("https://ko-fi.com/tagayama")
            except Exception:
                pass

    def _send_kofi_command(self, command):
        """Write a single command line to the Ko-fi child's stdin."""
        process = getattr(self, "_kofi_process", None)
        if process is None or process.poll() is not None or process.stdin is None:
            return False
        try:
            process.stdin.write((command + "\n").encode("utf-8"))
            process.stdin.flush()
            return True
        except Exception as e:
            logger.debug(f"Failed to send Ko-fi command '{command}': {e}")
            return False

    def _show_kofi_window(self):
        """Reveal the already-loaded Ko-fi window under the button (no reload)."""
        anchor_center_x, anchor_bottom_y = self._kofi_anchor()
        # A pre-warmed child that has not finished starting cannot show anything
        # yet, so cover the gap exactly as a cold open does.
        self._begin_kofi_placeholder_handoff()
        if self._send_kofi_command(f"show {anchor_center_x} {anchor_bottom_y}"):
            self._kofi_visible = True
            self._kofi_shown_at = time.time()
            self._cancel_kofi_idle_close()
            self._bind_kofi_outside_click()
        else:
            # The child is gone (e.g. crashed); start a fresh one.
            self._spawn_kofi_window()

    def _hide_kofi_window(self):
        """Hide the Ko-fi window but keep the process alive for the next open."""
        self._send_kofi_command("hide")
        self._hide_kofi_placeholder()
        self._kofi_visible = False
        # After staying hidden a while, fully close the child to free its
        # resources; the next open re-spawns (and reloads) it.
        self._schedule_kofi_idle_close()

    # Auto-close the popup process after it has been hidden this long (ms).
    _KOFI_IDLE_CLOSE_MS = 180000  # 3 minutes

    def _schedule_kofi_idle_close(self):
        self._cancel_kofi_idle_close()
        try:
            self._kofi_idle_close_id = self.root.after(
                self._KOFI_IDLE_CLOSE_MS, self._close_kofi_window
            )
        except Exception:
            self._kofi_idle_close_id = None

    def _cancel_kofi_idle_close(self):
        idle_id = getattr(self, "_kofi_idle_close_id", None)
        self._kofi_idle_close_id = None
        if idle_id:
            try:
                self.root.after_cancel(idle_id)
            except Exception:
                pass

    def _reposition_kofi_window(self):
        """Keep the popup anchored under its button as the main window moves."""
        if not getattr(self, "_kofi_visible", False):
            return
        anchor_center_x, anchor_bottom_y = self._kofi_anchor()
        self._reposition_kofi_placeholder()
        anchor = (anchor_center_x, anchor_bottom_y)
        if anchor == getattr(self, "_kofi_last_anchor", None):
            return
        self._kofi_pending_anchor = anchor
        if getattr(self, "_kofi_move_idle_id", None) is None:
            try:
                self._kofi_move_idle_id = self.root.after_idle(
                    self._flush_kofi_move)
            except Exception:
                self._kofi_move_idle_id = None

    def _flush_kofi_move(self):
        """Send only the newest position while retaining frame-synchronous motion."""
        self._kofi_move_idle_id = None
        anchor = getattr(self, "_kofi_pending_anchor", None)
        self._kofi_pending_anchor = None
        if anchor is None or not getattr(self, "_kofi_visible", False):
            return
        if anchor == getattr(self, "_kofi_last_anchor", None):
            return
        if self._send_kofi_command(f"move {anchor[0]} {anchor[1]}"):
            self._kofi_last_anchor = anchor

    def _close_kofi_window(self):
        """Gracefully close WebView2; force termination only after a timeout."""
        process = getattr(self, "_kofi_process", None)
        self._kofi_visible = False
        # The next open starts a new child, so its window is not ready any more
        # and will be sized for wherever the button is by then.
        self._kofi_window_ready = False
        self._kofi_active_scale = None
        self._hide_kofi_placeholder()
        self._cancel_kofi_idle_close()
        self._cancel_kofi_move()
        self._unbind_kofi_outside_click()
        if process is None or process.poll() is not None:
            self._finalize_kofi_process(process)
            return
        if getattr(self, "_kofi_closing", False):
            return
        self._kofi_closing = True
        try:
            if process.stdin is not None:
                process.stdin.write(b"quit\n")
                process.stdin.flush()
                process.stdin.close()
        except Exception as e:
            logger.debug(f"Failed to request Ko-fi shutdown: {e}")
        generation = getattr(self, "_kofi_process_generation", 0)
        deadline = time.monotonic() + 5.0
        self._poll_kofi_shutdown(process, generation, deadline)

    def _poll_kofi_shutdown(self, process, generation, deadline):
        if process.poll() is not None:
            self._finalize_kofi_process(process)
            return
        if time.monotonic() >= deadline:
            try:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except Exception:
                    process.kill()
                    process.wait(timeout=2)
            except Exception as e:
                logger.debug(f"Failed to force-close Ko-fi webview process: {e}")
            self._finalize_kofi_process(process)
            return
        try:
            self._kofi_shutdown_poll_id = self.root.after(
                100, lambda: self._poll_kofi_shutdown(process, generation, deadline))
        except Exception:
            # Tk is already shutting down. Do not leave the child unmanaged.
            try:
                process.terminate()
            except Exception:
                pass
            self._finalize_kofi_process(process)

    def _assign_kofi_process_job(self, process):
        """Put the host and WebView2 descendants in a kill-on-close Windows job."""
        if sys.platform != "win32" or process is None:
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            kernel32.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE, wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount",
                    "OtherOperationCount", "ReadTransferCount",
                    "WriteTransferCount", "OtherTransferCount")]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
            configured = kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info))
            assigned = configured and kernel32.AssignProcessToJobObject(
                job, wintypes.HANDLE(int(process._handle)))
            if not assigned:
                kernel32.CloseHandle(job)
                return
            old_job = getattr(self, "_kofi_job_handle", None)
            self._kofi_job_handle = job
            self._kofi_job_process = process
            if old_job:
                kernel32.CloseHandle(old_job)
        except Exception as e:
            logger.debug(f"Could not assign Ko-fi process job: {e}")

    def _finalize_kofi_process(self, process):
        if process is not None:
            try:
                process.wait(timeout=0)
            except Exception:
                pass
        if getattr(self, "_kofi_process", None) is process:
            self._kofi_process = None
        self._kofi_closing = False
        self._kofi_shutdown_poll_id = None
        job = None
        if getattr(self, "_kofi_job_process", None) is process:
            job = getattr(self, "_kofi_job_handle", None)
            self._kofi_job_handle = None
            self._kofi_job_process = None
        if job and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(job)
            except Exception:
                pass
        if getattr(self, "_kofi_reopen_after_close", False):
            self._kofi_reopen_after_close = False
            try:
                self.root.after_idle(self._spawn_kofi_window)
            except Exception:
                pass

    def _cancel_kofi_move(self):
        move_id = getattr(self, "_kofi_move_idle_id", None)
        self._kofi_move_idle_id = None
        self._kofi_pending_anchor = None
        self._kofi_last_anchor = None
        if move_id:
            try:
                self.root.after_cancel(move_id)
            except Exception:
                pass

    def _click_on_kofi_button(self, button, event):
        """DPI-safe test for whether a <ButtonPress> landed on the Ko-fi button.

        Prefers Tk's own hit-testing (winfo_containing) at the click's screen
        coordinates, which stays correct under per-monitor DPI scaling where the
        manual winfo_* vs event-coordinate rectangle math can disagree. Walks up
        the widget's parents so a click on any child of the button still counts.
        Falls back to the bounding-box check if hit-testing is unavailable.
        """
        if button is None or not button.winfo_exists():
            return False
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            widget = None
        walker = widget
        while walker is not None:
            if walker is button:
                return True
            walker = getattr(walker, "master", None)
        return self._event_in_widget(button, event)

    def _unbind_kofi_outside_click(self):
        bind_id = getattr(self, "_kofi_outside_click_bind_id", None)
        self._kofi_outside_click_bind_id = None
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass

    def _bind_kofi_outside_click(self):
        """Make Ko-fi behave like an in-window popup owned by its header button.

        Bound once and left in place for the popup's lifetime (unbound in
        _close_kofi_window). The handler consults the live visibility state and a
        short grace period, so the click that *opens* the popup can never be
        misjudged as an outside click and immediately hide it — even when clicking
        the button first activates the main window and the coordinates are scaled
        by DPI awareness.
        """
        if getattr(self, "_kofi_outside_click_bind_id", None):
            return

        def hide_on_other_main_window_click(event):
            # Nothing to dismiss unless the popup is currently shown.
            if not getattr(self, "_kofi_visible", False):
                return
            # Clicking the Ko-fi button (or anything inside it) must never close
            # the popup. Use Tk's own hit-testing (winfo_containing) as the
            # primary check because manual rect math with winfo_* vs event coords
            # can disagree under per-monitor DPI scaling; keep the rect check as a
            # fallback.
            button = getattr(self, "kofi_button", None)
            if self._click_on_kofi_button(button, event):
                return
            self._hide_kofi_window()

        self._kofi_outside_click_bind_id = self.root.bind(
            "<ButtonPress>", hide_on_other_main_window_click, add="+"
        )

    def _poll_kofi_process(self):
        """Clear stale state if the WebView is closed externally (for example Alt+F4)."""
        process = getattr(self, "_kofi_process", None)
        if process is None:
            return
        generation = getattr(self, "_kofi_process_generation", 0)
        if process.poll() is not None:
            self._finalize_kofi_process(process)
            return
        poll_id = getattr(self, "_kofi_process_poll_id", None)
        if poll_id:
            try:
                self.root.after_cancel(poll_id)
            except Exception:
                pass
        self._kofi_process_poll_id = self.root.after(
            500, lambda: self._poll_kofi_process_generation(process, generation))

    def _poll_kofi_process_generation(self, process, generation):
        self._kofi_process_poll_id = None
        if (process is not getattr(self, "_kofi_process", None)
                or generation != getattr(self, "_kofi_process_generation", 0)):
            return
        if process.poll() is not None:
            self._finalize_kofi_process(process)
            return
        self._poll_kofi_process()

    def update_header_status(self):
        if not hasattr(self, 'header_label'):
            return
        status = getattr(self, 'esp32s3_bridge_status', None)
        esp32_detected = getattr(self, 'esp32s3_detected', False)

        conn_method = "ESP32-S3" if esp32_detected else "System BLE"

        if status and esp32_detected:
            otg_only = getattr(status, 'otg_only', False)
            fw_installed = getattr(status, 'firmware_installed', False)
            was_ready = getattr(self, '_esp32_header_was_ready', False)
            if getattr(status, 'bridge_ready', False):
                try:
                    import usb_serial_bridge as _usb_sb
                    scan_active = _usb_sb.BRIDGE_SCAN_ACTIVE
                except Exception:
                    scan_active = True
                if scan_active:
                    conn_status = "Ready"
                    status_color = "#55CC55"
                else:
                    conn_status = "Initializing"
                    status_color = "#888888"
            elif otg_only and not fw_installed:
                if was_ready:
                    # Firmware was running but just stopped responding → brief disconnect transition
                    conn_status = "Disconnect"
                    status_color = "#888888"
                else:
                    # OTG in ROM bootloader (no version reported) — ready for manual flash
                    conn_status = "Boot"
                    status_color = "#FF8800"
            elif getattr(status, 'firmware_update_required', False):
                conn_status = "Error"
                status_color = "#FF4444"
            elif getattr(status, 'board_present', False):
                conn_status = "Initializing"
                status_color = "#888888"
            else:
                conn_status = "Initializing"
                status_color = "#888888"
        else:
            try:
                from discoverer import is_system_bluetooth_available
                bt_ok = is_system_bluetooth_available()
            except Exception:
                bt_ok = True
            if bt_ok:
                conn_status = "Ready"
                status_color = "#55CC55"
            else:
                # No Bluetooth radio (or it was switched off): the app keeps running in
                # wired-only mode, so report the USB route rather than a bare "Disconnect"
                # that made it look like nothing could connect at all.
                conn_method = "USB"
                if getattr(self, 'wired_pro2_detected', False):
                    conn_status = "USB Connected"
                    status_color = "#55CC55"
                else:
                    conn_status = "Pending USB Connection"
                    status_color = "#888888"

        self.header_label.config(
            text=f"Connecting Via: {conn_method}  |  Status: {conn_status}",
            fg=status_color,
        )
        # Track whether we were in bridge_ready for next poll's disconnect detection
        self._esp32_header_was_ready = (conn_status == "Ready" and esp32_detected)
        self._esp32_last_rendered_status = conn_status

        # When transitioning to Disconnect, start fast-polling so Boot mode is detected
        # within ~500ms instead of waiting up to 5s for the regular timer.
        if conn_status == "Disconnect" and not getattr(self, '_esp32_fast_poll_active', False):
            self._esp32_fast_poll_active = True
            self._esp32_fast_poll_count = 0
            self.root.after(500, self._esp32_fast_poll)

    def _esp32_fast_poll(self):
        """Poll at 500ms intervals after a Disconnect event until status stabilises."""
        if getattr(self, 'is_quitting', False):
            self._esp32_fast_poll_active = False
            return

        self.refresh_esp32s3_status_async()

        count = getattr(self, '_esp32_fast_poll_count', 0) + 1
        self._esp32_fast_poll_count = count

        # Stop if the last rendered status is no longer "Disconnect", or after 30 polls (15s).
        last_status = getattr(self, '_esp32_last_rendered_status', 'Disconnect')
        if last_status != 'Disconnect' or count >= 30:
            self._esp32_fast_poll_active = False
            self._esp32_fast_poll_count = 0
        else:
            self.root.after(500, self._esp32_fast_poll)

    def update_driver_button(self):
        if not hasattr(self, 'driver_btn') or not self.driver_btn:
            return
        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        # Only a genuinely half-installed driver offers "Repair"; VIGEMBUS_UNKNOWN /
        # WINUHID_UNKNOWN must fall through to "Install", which is idempotent (the
        # install script cleans up first) and cannot dead-end like repair does.
        if driver_type == "ViGEmBus":
            vigem_state = get_vigembus_status(use_cache=True).state
            text = ("Uninstall ViGEmBus Driver" if vigem_state == VIGEMBUS_HEALTHY
                    else "Repair ViGEmBus Driver" if vigem_state == VIGEMBUS_PARTIAL
                    else "Install ViGEmBus Driver")
        else:
            winuhid_state = get_winuhid_status(use_cache=True).state
            text = ("Uninstall WinUHid Driver" if winuhid_state == WINUHID_HEALTHY
                    else "Install WinUHid Driver")
        self.driver_btn.config(text=text)
        self.update_driver_buttons_visibility()

    def update_usbip_button(self):
        if not hasattr(self, 'usbip_btn') or not self.usbip_btn:
            return
        if getattr(self, "_usbip_restart_pending", False):
            self.usbip_btn.config(text="Restart Required")
            self.update_driver_buttons_visibility()
            return
        # Only a genuinely half-installed driver offers "Repair"; USBIP_UNKNOWN
        # falls through to "Install", which cleans up first and cannot dead-end.
        usbip_state = get_usbip_status(use_cache=True).state
        text = ("Uninstall USBIP Driver" if usbip_state == USBIP_HEALTHY
                else "Repair USBIP Driver" if usbip_state == USBIP_PARTIAL
                else "Install USBIP Driver")
        self.usbip_btn.config(text=text)
        self.update_driver_buttons_visibility()

    def on_usbip_btn_clicked(self):
        if getattr(self, "_usbip_restart_pending", False):
            self._prompt_usbip_restart_required()
            return
        install_warning = (
            "WARNING: During the installation of USBIP-win2, Windows USB hubs will restart briefly, "
            "which will temporarily disconnect other USB peripherals (mice, keyboards, etc.).\n\n"
            "Do you want to proceed?\n(Requires administrator privileges.)"
        )
        status = get_usbip_status()
        if status.state == USBIP_HEALTHY:
            if self.ask_centered_yes_no("Uninstall USBIP Driver", "Are you sure you want to uninstall the USBIP driver?\n(Requires administrator privileges.)"):
                self.run_usbip_uninstall()
        elif status.state == USBIP_PARTIAL:
            if self.ask_centered_yes_no(
                "Repair USBIP Driver",
                "USBIP is partially installed. Remove the broken installation now?\n\n"
                f"{status.describe()}\n\nWindows must be restarted before USBIP can be installed again.\n\n"
                "Removing USBIP requires administrator privileges."
            ):
                self.run_usbip_uninstall()
        else:
            if status.unknown:
                logger.warning("USBIP status undetermined: %s", status.describe())
            if self.ask_centered_yes_no(
                "Install USBIP Driver",
                "Are you sure you want to install the USBIP driver?\n\n" + install_warning
            ):
                self.run_usbip_install()

    def run_usbip_install(self, show_success_msg=True):
        # Install USBIP from the bundled installer (both builds); nothing downloaded.
        import os

        # Stop discoverer before installation
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()

        # Run emergency cleanup to close all virtual controller handles immediately
        from discoverer import emergency_cleanup
        emergency_cleanup()

        packaged_install = utils.is_packaged()
        install_payload = get_driver_path(
            "USBip-0.9.7.7-x64.exe" if packaged_install else "install_usbip.ps1")
        if os.path.exists(install_payload):
            try:
                progress_win = tk.Toplevel(self.root)
                progress_win.title("USBIP Driver Installation")
                progress_w = int(450 * scaling_factor)
                progress_h = int(130 * scaling_factor)
                progress_win.resizable(False, False)
                progress_win.config(bg="#1E1E1E")
                progress_win.transient(self.root)
                progress_win.grab_set()
                self.center_window_on_root(progress_win, progress_w, progress_h)
                
                label = tk.Label(
                    progress_win,
                    text="Installing USBIP-win2 Driver...\nPlease authorize the UAC prompt if asked.",
                    fg="white", bg="#1E1E1E",
                    font=scale_font(("Arial", 11, "bold"))
                )
                label.pack(pady=int(40 * scaling_factor))
                
                if packaged_install:
                    # Match the packaged ViGEmBus path: elevate the installer itself.
                    # The former PowerShell -> Start-Process nesting could fail when
                    # its payload lived under the protected WindowsApps directory.
                    usbip_args = (
                        '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART '
                        '/MERGETASKS="!desktopicon"'
                    )
                    hProcess = self._launch_elevated(
                        install_payload,
                        usbip_args,
                        progress_win=progress_win,
                        lp_dir=os.path.dirname(install_payload),
                    )
                else:
                    # Preserve the established standalone .exe installation path.
                    hProcess = self._launch_elevated(
                        "powershell.exe",
                        self._ps_hidden_args(install_payload),
                        progress_win=progress_win,
                    )
                if not hProcess:
                    # User cancelled the UAC prompt or it failed
                    progress_win.grab_release()
                    progress_win.destroy()
                    self.show_centered_message("Error", "USBIP driver installation was cancelled or failed to start (UAC prompt declined).")
                    if discoverer_was_running:
                        self.start_discoverer_thread()
                    return

                proc_exit_code = [0]
                verified_status = [None]
                verify_delays_ms = (0, 1000, 1000, 2000, 4000)  # cumulative 0, 1, 2, 4, 8 s

                def finish_verification(attempt=0):
                    installed = False
                    try:
                        invalidate_driver_status_cache("usbip")
                        status = get_usbip_status()
                        verified_status[0] = status
                        installed = status.installed or (
                            status.unknown
                            and os.path.exists("C:\\Program Files\\USBip\\usbip.exe"))
                    except Exception as exc:
                        logger.warning(
                            "USBIP post-install verification attempt %s failed: %s",
                            attempt + 1,
                            exc,
                        )
                    if installed or attempt >= len(verify_delays_ms) - 1:
                        progress_win.grab_release()
                        progress_win.destroy()
                        return
                    progress_win.after(
                        verify_delays_ms[attempt + 1],
                        lambda: finish_verification(attempt + 1),
                    )

                def check_process():
                    if hProcess:
                        res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                        if res == WAIT_TIMEOUT:
                            progress_win.after(200, check_process)
                        else:
                            exit_code = wintypes.DWORD()
                            ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                            ctypes.windll.kernel32.CloseHandle(hProcess)
                            proc_exit_code[0] = exit_code.value
                            label.config(text="Finalizing USBIP-win2 Driver installation...")
                            finish_verification()
                    else:
                        progress_win.grab_release()
                        progress_win.destroy()
                            
                progress_win.after(200, check_process)
                self.root.wait_window(progress_win)
                
                logger.info(f"USBIP driver installer process exited with code: {proc_exit_code[0]}")
                
                usbip_status = verified_status[0]
                if usbip_status is None:
                    invalidate_driver_status_cache("usbip")
                    usbip_status = get_usbip_status()
                usbip_installed_ok = usbip_status.installed or (
                    usbip_status.unknown
                    and os.path.exists("C:\\Program Files\\USBip\\usbip.exe"))
                if usbip_installed_ok:
                    self._usbip_restart_pending = False
                    if proc_exit_code[0] != 0:
                        logger.warning(
                            "USBIP installer returned code %s but final verification succeeded",
                            proc_exit_code[0],
                        )
                    if show_success_msg:
                        self.show_centered_message("Success", "USBIP-win2 driver installed successfully.")
                else:
                    self.show_centered_message(
                        "Error",
                        "USBIP driver installation was not completed or failed.\n\n"
                        f"Exit code: {proc_exit_code[0]}\n{usbip_status.describe()}"
                    )
                self.update_usbip_button()
            except Exception as e:
                self.show_centered_message("Error", f"Failed to start the USBIP installer: {e}")
        else:
            self.show_centered_message(
                "Error",
                f"Could not find {os.path.basename(install_payload)}. "
                "Please verify the integrity of the application files.",
            )

        if discoverer_was_running:
            self.start_discoverer_thread()

    def _prompt_usbip_restart_required(self):
        """Remind the user that USBIP remains pending removal until reboot."""
        if not self.ask_centered_yes_no(
            "Restart Required",
            "A restart is required to finish removing USBIP.\n\nRestart now?",
        ):
            return
        try:
            import subprocess
            subprocess.Popen(["shutdown", "/r", "/t", "0"])
        except Exception as exc:
            self.show_centered_message(
                "Error",
                f"Could not restart automatically: {exc}\nPlease restart manually.",
            )

    def run_usbip_uninstall(self):
        # Prefer the registered uninstaller. A broken installation may have lost
        # it, in which case the bundled recovery script removes only USBIP.
        import os

        # Stop discoverer before uninstallation
        discoverer_was_running = False
        if hasattr(self, 'discoverer_thread') and self.discoverer_thread and self.discoverer_thread.is_alive():
            discoverer_was_running = True
            self.stop_discoverer_thread()
            
        # Run emergency cleanup to close all virtual controller handles immediately
        from discoverer import emergency_cleanup
        emergency_cleanup()

        uninstaller_exe = "C:\\Program Files\\USBip\\unins000.exe"
        recovery_script = None
        if os.path.exists(uninstaller_exe):
            uninstall_file = uninstaller_exe
            uninstall_args = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART"
            uninstall_dir = os.path.dirname(uninstaller_exe)
        else:
            recovery_script = get_driver_path("uninstall_usbip.ps1")
            uninstall_file = "powershell.exe"
            uninstall_args = self._ps_hidden_args(recovery_script)
            uninstall_dir = os.path.dirname(recovery_script)
        if recovery_script is not None and not os.path.isfile(recovery_script):
            self.show_centered_message(
                "Error",
                "The USBIP uninstaller and bundled recovery script are missing. "
                "Please restore the application files, then retry Repair USBIP Driver.",
            )
            if discoverer_was_running:
                self.start_discoverer_thread()
            return False

        proc_exit_code = [None]
        try:
            progress_win = tk.Toplevel(self.root)
            progress_win.title("USBIP Driver Uninstallation")
            progress_w = int(450 * scaling_factor)
            progress_h = int(130 * scaling_factor)
            progress_win.resizable(False, False)
            progress_win.config(bg="#1E1E1E")
            progress_win.transient(self.root)
            progress_win.grab_set()
            self.center_window_on_root(progress_win, progress_w, progress_h)

            tk.Label(
                progress_win,
                text=("Recovering incomplete USBIP installation..." if recovery_script
                      else "Running USBIP-win2 Uninstaller...")
                     + "\nPlease authorize the UAC prompt if asked.",
                fg="white", bg="#1E1E1E",
                font=scale_font(("Arial", 11, "bold"))
            ).pack(pady=int(40 * scaling_factor))

            hProcess = self._launch_elevated(
                uninstall_file, uninstall_args,
                progress_win=progress_win, lp_dir=uninstall_dir)
            if not hProcess:
                progress_win.grab_release()
                progress_win.destroy()
                self.show_centered_message("Error", "USBIP driver uninstallation was cancelled or failed to start (UAC prompt declined).")
                if discoverer_was_running:
                    self.start_discoverer_thread()
                return False

            def check_process():
                if hProcess:
                    res = ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0)
                    if res == WAIT_TIMEOUT:
                        progress_win.after(200, check_process)
                    else:
                        exit_code = wintypes.DWORD()
                        ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(exit_code))
                        ctypes.windll.kernel32.CloseHandle(hProcess)
                        proc_exit_code[0] = exit_code.value
                        progress_win.grab_release()
                        progress_win.destroy()
                else:
                    progress_win.grab_release()
                    progress_win.destroy()

            progress_win.after(200, check_process)
            self.root.wait_window(progress_win)

            logger.info(f"USBIP driver uninstaller process exited with code: {proc_exit_code[0]}")
        except Exception as e:
            self.show_centered_message("Error", f"Failed to start the USBIP uninstaller: {e}")
            if discoverer_was_running:
                self.start_discoverer_thread()
            return False

        if proc_exit_code[0] != 0 and not (
            recovery_script is not None and proc_exit_code[0] == 3010
        ):
            recovery_detail = ""
            if recovery_script is not None:
                recovery_detail = "\nRecovery log: " + os.path.join(
                    os.environ.get("TEMP", ""), "Switch2Connect_USBIP_uninstall.log")
            self.show_centered_message(
                "Error",
                "USBIP uninstallation failed.\n\n"
                f"Exit code: {proc_exit_code[0]}{recovery_detail}",
            )
            if discoverer_was_running:
                self.start_discoverer_thread()
            return False

        # Do not call get_usbip_status/update_usbip_button here. The loaded USBIP
        # driver, services and device node are expected to remain until reboot.
        self._usbip_restart_pending = True
        if hasattr(self, "usbip_btn") and self.usbip_btn:
            self.usbip_btn.config(text="Restart Required")

        if discoverer_was_running:
            self.start_discoverer_thread()
        self.show_centered_message(
            "Success",
            "USBIP removal started. A restart is required to complete the uninstall.",
        )
        self._prompt_usbip_restart_required()
        return True

    @staticmethod
    def _mag_tester_value_color(value):
        normalized = str(value).strip().lower()
        blocking_terms = (
            "blocked", "rejected", "missing", "not available",
            "unavailable", "interference", "recovering", "suspended",
            "invalid", "waiting", "collecting", "frozen", "reset",
            "mismatch", "noise", "error", "failed", "adapting",
        )
        if any(term in normalized for term in blocking_terms):
            return "#ff9f0a"
        if re.search(r"\b(valid|accepted|allowed|ready)\b", normalized):
            return "#30d158"
        return text_color

    def open_mag_tester(self):
        if not MAG_TESTER_BUILD_ENABLED:
            return
        if (self.mag_tester_window is not None
                and self.mag_tester_window.winfo_exists()):
            self.mag_tester_window.lift()
            self.mag_tester_window.focus_force()
            return

        GYRO_PHASE0_RECORDER.set_monitoring(True)
        popup = tk.Toplevel(self.root)
        self.mag_tester_window = popup
        popup.title("Mag Tester")
        popup.configure(bg=background_color)
        popup.resizable(False, False)
        popup.transient(self.root)
        popup.protocol("WM_DELETE_WINDOW", self._close_mag_tester)

        content = tk.Frame(popup, bg=background_color)
        content.pack(fill=tk.BOTH, expand=True, padx=int(14 * scaling_factor),
                     pady=int(12 * scaling_factor))

        indicators = tk.LabelFrame(
            content, text="Real-time Indicators", bg=background_color,
            fg=text_color, bd=1, relief=tk.GROOVE,
            font=scale_font(("Arial", 11, "bold")))
        indicators.pack(fill=tk.X)

        tk.Label(indicators, text="Controller:", bg=background_color,
                 fg=text_color, font=scale_font(("Arial", 10, "bold"))).grid(
                     row=0, column=0, sticky="e", padx=8, pady=(8, 4))
        self.mag_tester_controller_var = tk.StringVar(value="")
        self.mag_tester_controller_combo = ttk.Combobox(
            indicators, textvariable=self.mag_tester_controller_var,
            state="readonly", width=34)
        self.mag_tester_controller_combo.grid(
            row=0, column=1, sticky="w", padx=8, pady=(8, 4))

        rows = (
            ("status", "Magnetometer Status"),
            ("magnitude", "Magnitude / Reference / Ratio"),
            ("motion", "Motion State"),
            ("confidence", "Model Confidence / Effective Authority / Eligibility"),
            ("confidence_state", "Confidence State"),
            ("heading", "Model State"),
            ("bias", "Bias Observation / Estimate"),
            ("correction", "Candidate / Pass / In-App Correction"),
            ("budget", "Pass / In-App Correction Debt Remaining | Used"),
            ("accumulated", "Pass / In-App Epoch | Session Correction"),
            ("blocked", "Blocked Reason"),
        )
        self.mag_tester_values = {}
        for row_index, (key, title) in enumerate(rows, start=1):
            tk.Label(indicators, text=f"{title}:", bg=background_color,
                     fg=text_color,
                     font=scale_font(("Arial", 10, "bold"))).grid(
                         row=row_index, column=0, sticky="e", padx=8, pady=2)
            value = tk.Label(
                indicators, text="Waiting for controller data",
                bg=background_color, fg="#AAAAAA", anchor="w",
                justify=tk.LEFT, width=68,
                font=scale_font(("Consolas", 10)))
            value.grid(row=row_index, column=1, sticky="w", padx=8, pady=2)
            self.mag_tester_values[key] = value

        controls = tk.Frame(content, bg=background_color)
        controls.pack(fill=tk.X, pady=(12, 0))
        self.mag_tester_record_border = tk.Frame(
            controls, bg=background_color, highlightbackground="#ff453a",
            highlightcolor="#ff453a", highlightthickness=0, bd=0)
        self.mag_tester_record_border.pack(side=tk.LEFT)
        self.mag_tester_record_button = tk.Button(
            self.mag_tester_record_border, text="Start Recording",
            command=self._toggle_mag_tester_recording,
            bg=button_gray, fg="white", bd=0, relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")))
        self.mag_tester_record_button.pack(padx=2, pady=2)
        self.mag_tester_export_button = tk.Button(
            controls, text="Export Recorded File",
            command=self._export_mag_tester_recording,
            bg=button_gray, fg="white", bd=0, relief=tk.FLAT,
            state=(tk.NORMAL if self.mag_tester_last_recording else tk.DISABLED),
            font=scale_font(("Arial", 10, "bold")))
        self.mag_tester_export_button.pack(side=tk.LEFT, padx=(10, 0))

        self.mag_tester_file_label = tk.Label(
            content, text="No recording in this session.",
            bg=background_color, fg="#888888", anchor="w",
            justify=tk.LEFT, height=2,
            wraplength=int(930 * scaling_factor),
            font=scale_font(("Arial", 9)))
        self.mag_tester_file_label.pack(fill=tk.X, pady=(8, 0))

        popup.update_idletasks()
        # Size from the actual widgets so the long diagnostic values are not
        # clipped and the popup does not retain the old fixed empty area below
        # the recording controls.
        requested_width = popup.winfo_reqwidth()
        requested_height = popup.winfo_reqheight()
        popup_width = max(
            requested_width + int(8 * scaling_factor),
            int(980 * scaling_factor))
        popup_height = requested_height + int(8 * scaling_factor)
        popup_width = min(
            popup_width, max(1, int(popup.winfo_screenwidth() * 0.95)))
        popup_height = min(
            popup_height, max(1, int(popup.winfo_screenheight() * 0.90)))
        self.center_window_on_root(
            popup, popup_width, popup_height)
        self._set_mag_tester_recording_ui(GYRO_PHASE0_RECORDER.is_recording)
        self._refresh_mag_tester()

    def _set_mag_tester_recording_ui(self, recording):
        button = getattr(self, "mag_tester_record_button", None)
        border = getattr(self, "mag_tester_record_border", None)
        if button is None or border is None:
            return
        button.config(text=("Stop Recording" if recording
                            else "Start Recording"))
        border.config(highlightthickness=(2 if recording else 0))
        export = getattr(self, "mag_tester_export_button", None)
        if export is not None:
            export.config(state=(
                tk.NORMAL if not recording and self.mag_tester_last_recording
                else tk.DISABLED))

    def _toggle_mag_tester_recording(self):
        if self.mag_tester_stop_pending:
            return
        if GYRO_PHASE0_RECORDER.is_recording:
            self.mag_tester_stop_pending = True
            self.mag_tester_record_button.config(state=tk.DISABLED)

            def stop_worker():
                path = GYRO_PHASE0_RECORDER.stop_recording(timeout=5.0)
                try:
                    self.root.after(0, self._finish_mag_tester_stop, path)
                except RuntimeError:
                    pass

            threading.Thread(target=stop_worker, daemon=True).start()
            return

        directory = os.path.dirname(CONFIG.config_file_path)
        filename = f"mag-tester-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        path = os.path.join(directory, filename)
        started = GYRO_PHASE0_RECORDER.start_recording(
            path, text_mode=True,
            metadata={
                "App_Version": APP_VERSION,
                "Format": "tab-separated values",
                "Config_Directory": directory,
            })
        if not started:
            self.show_centered_message(
                "Mag Tester", "Unable to start recording. Check the console log for details.")
            return
        self.mag_tester_last_recording = None
        self.mag_tester_file_label.config(text=f"Recording: {path}")
        self._set_mag_tester_recording_ui(True)

    def _finish_mag_tester_stop(self, path):
        self.mag_tester_stop_pending = False
        button = getattr(self, "mag_tester_record_button", None)
        if button is not None:
            button.config(state=tk.NORMAL)
        path = os.fspath(path) if path is not None else ""
        if path and os.path.isfile(path):
            self.mag_tester_last_recording = path
            self.mag_tester_file_label.config(text=f"Recorded: {path}")
        else:
            self.mag_tester_file_label.config(text="Recording did not create a file.")
        error = GYRO_PHASE0_RECORDER.writer_error
        if error is not None:
            self.mag_tester_file_label.config(text=f"Recording error: {error}")
        self._set_mag_tester_recording_ui(False)

    def _export_mag_tester_recording(self):
        source = self.mag_tester_last_recording
        if not source or not os.path.isfile(source):
            self.show_centered_message("Mag Tester", "No completed recording is available.")
            return
        self.app_profile_poll_suspended = True
        try:
            destination = filedialog.asksaveasfilename(
                parent=self.mag_tester_window or self.root,
                title="Choose Export Location",
                defaultextension=".txt",
                filetypes=[("Text files", "*.txt")],
                initialfile=os.path.basename(source))
        finally:
            self.app_profile_poll_suspended = False
        if not destination:
            return
        if not destination.lower().endswith(".txt"):
            destination = os.path.splitext(destination)[0] + ".txt"
        try:
            exported = export_recorded_file(source, destination)
            self.mag_tester_last_recording = None
            self.mag_tester_export_button.config(state=tk.DISABLED)
            self.mag_tester_file_label.config(
                text=f"Exported: {exported}\nTemporary recording removed.")
        except Exception as exc:
            self.show_centered_message("Mag Tester", f"Export failed: {exc}")

    def _refresh_mag_tester(self):
        popup = self.mag_tester_window
        if popup is None or not popup.winfo_exists():
            return
        snapshots = GYRO_PHASE0_RECORDER.latest_snapshots()
        choices = sorted(snapshots)
        combo = self.mag_tester_controller_combo
        if list(combo.cget("values")) != choices:
            combo.config(values=choices)
        selected = self.mag_tester_controller_var.get()
        if selected not in snapshots and choices:
            selected = choices[0]
            self.mag_tester_controller_var.set(selected)
        item = snapshots.get(selected)
        if item:
            robust_bias_mode = item["correction_law"] == "RobustBiasRate"
            model_confidence = (
                item["robust_bias_confidence"] if robust_bias_mode
                else item["consistency_confidence"])
            if robust_bias_mode:
                if item["robust_bias_valid_buckets"] < 10:
                    model_state = "Warming Up"
                elif item["robust_bias_decay_active"]:
                    model_state = "Observation Aging / Estimate Decaying"
                else:
                    model_state = "Bias Tracking"
                heading_text = (
                    f'{model_state} / bias age '
                    f'{item["robust_bias_observation_age_seconds"]:.2f} s / '
                    f'transient {item["transient_event_error_deg"]:+.2f} deg')
                bias_text = (
                    f'{item["robust_bias_raw_observation_dps"]:+.3f} / '
                    f'{item["robust_bias_bounded_observation_dps"]:+.3f} / '
                    f'{item["robust_bias_estimate_dps"]:+.3f} dps'
                    f' ({item["robust_bias_valid_buckets"]} samples)')
                budget_text = (
                    f'{item["pass_transient_debt_remaining_deg"]:+.3f} / '
                    f'{item["in_app_transient_debt_remaining_deg"]:+.3f} | '
                    f'{item["pass_transient_debt_used_deg"]:.3f} / '
                    f'{item["in_app_transient_debt_used_deg"]:.3f} deg '
                    '(Transient)')
            else:
                heading_text = (
                    f'{item["committed_heading_error_deg"]:+.3f} deg / '
                    f'{item["residual_state"]}')
                bias_text = (
                    f'{item["observed_bias_rate_dps"]:+.3f} dps / '
                    f'{"Accepted" if item["bias_rate_valid"] and item["commit_scale_valid"] else "Rejected"}')
                budget_text = (
                    f'{item["pass_repayment_budget_remaining_deg"]:.3f} / '
                    f'{item["in_app_repayment_budget_remaining_deg"]:.3f} | '
                    f'{item["pass_repayment_budget_used_deg"]:.3f} / '
                    f'{item["in_app_repayment_budget_used_deg"]:.3f} deg')
            values = {
                "calibration": ("Accepted" if item["calibration_accepted"]
                                else "Not Available"),
                "status": (
                    f'{item["mag_status"]} / '
                    f'{"Calibration Accepted" if item["calibration_accepted"] else "Calibration Missing"}'),
                "model": item.get("calibration_model") or "Unavailable",
                "magnitude": (f'{item["magnitude"]:.3f} / '
                              f'{item["reference_magnitude"]:.3f} LSB / '
                              f'{item["magnitude_ratio"]:.4f}'),
                "ratio": f'{item["magnitude_ratio"]:.4f}',
                "direction": "Yes" if item["direction_valid"] else "No",
                "heading": heading_text,
                "bias": bias_text,
                "filtered_heading": (
                    f'{item["consumer_measurement_deg"]:+.3f} deg'),
                "delta_gate": (
                    f'{item["relative_delta_innovation_deg"]:+.3f} deg / '
                    f'{"Yes" if item["relative_delta_rejected"] else "No"}'),
                "gyro_relative": (
                    f'{item["gyro_relative_heading_deg"]:+.3f} deg'),
                "mag_relative": (
                    f'{item["magnetic_relative_heading_deg"]:+.3f} deg'),
                "raw_mag_delta": (
                    f'{item["raw_magnetic_heading_delta_deg"]:+.6f} deg'),
                "norm_mag_delta": (
                    f'{item["normalized_magnetic_heading_delta_deg"]:+.6f} deg'),
                "gyro_yaw_delta": (
                    f'{item["gyro_world_yaw_delta_deg"]:+.6f} deg'),
                "gyro_heading_delta": (
                    f'{item["gyro_reference_heading_delta_deg"]:+.6f} deg'),
                "direction_agreement": (
                    "Yes" if item["heading_delta_direction_agreement"]
                    else "No"),
                "absolute_innovation": (
                    f'{item["absolute_heading_innovation_deg"]:+.3f} deg'),
                "motion": item["motion_state"],
                "rate": f'{item["gyro_yaw_rate_dps"]:+.3f} dps',
                "confidence": (
                    f'{model_confidence * 100.0:.1f}% / '
                    f'{item["confidence"] * 100.0:.1f}% / '
                    f'{"Allowed" if item["correction_eligible"] else "Blocked"}'),
                "confidence_state": (
                    f'{item["confidence_state"]} / '
                    f'{"Authority Suspended" if item["authority_suspended"] else "Authority Available"}'),
                "correction": (
                    f'{item["candidate_correction_dps"]:+.6f} / '
                    f'{item["pass_applied_correction_dps"]:+.6f} / '
                    f'{item["in_app_applied_correction_dps"]:+.6f} dps'),
                "budget": budget_text,
                "accumulated": (
                    f'{item["pass_accumulated_correction_deg"]:+.3f} / '
                    f'{item["in_app_accumulated_correction_deg"]:+.3f} | '
                    f'{item["pass_session_accumulated_correction_deg"]:+.3f} / '
                    f'{item["in_app_session_accumulated_correction_deg"]:+.3f} deg'),
                "consistency": (
                    f'{item["consistency_correlation"]:.3f} / '
                    f'{item["consistency_scale"]:.3f} / '
                    f'{item["consistency_confidence"] * 100.0:.1f}%'),
                "epoch": (
                    f'{item["measurement_epoch"]} / '
                    f'{item["heading_gravity_source"]}'),
                "window": (
                    f'{item["residual_state"]} / '
                    f'{item["window_magnetic_delta_deg"]:+.3f} / '
                    f'{item["window_gyro_delta_deg"]:+.3f} deg'),
                "committed": (
                    f'{item["committed_heading_error_deg"]:+.3f} deg'),
                "eligible": ("Allowed" if item["correction_eligible"]
                             else "Blocked"),
                "law": item["correction_law"],
                "raw_target": (
                    f'{item["raw_correction_demand_dps"]:+.6f} dps'),
                "target": f'{item["confidence_target_dps"]:+.6f} dps',
                "cap": f'{item["dynamic_safety_cap_dps"]:.6f} dps',
                "slew": (f'{item["attack_slew_dps_per_second"]:.6f} '
                         'dps/s'),
                "limit": item["limiting_reason"],
                "candidate": f'{item["candidate_correction_dps"]:+.6f} dps',
                "pass": f'{item["pass_applied_correction_dps"]:+.6f} dps',
                "pass_feedback": (
                    f'{item["pass_consumer_residual_deg"]:+.3f} / '
                    f'{item["pass_accumulated_correction_deg"]:+.3f} deg / '
                    f'{item["pass_reentry_ramp_progress"] * 100.0:.0f}% / '
                    f'Inv {"OK" if item["pass_invariant_valid"] else "FAIL"}'),
                "inapp": f'{item["in_app_applied_correction_dps"]:+.6f} dps',
                "inapp_feedback": (
                    f'{item["in_app_consumer_residual_deg"]:+.3f} / '
                    f'{item["in_app_accumulated_correction_deg"]:+.3f} deg / '
                    f'{item["in_app_reentry_ramp_progress"] * 100.0:.0f}% / '
                    f'Inv {"OK" if item["in_app_invariant_valid"] else "FAIL"}'),
                "blocked": ", ".join(item["blocked_reasons"]) or "None",
            }
            for key, label in self.mag_tester_values.items():
                value = values[key]
                label.config(
                    text=value, fg=self._mag_tester_value_color(value))
        self.mag_tester_refresh_after_id = popup.after(
            150, self._refresh_mag_tester)

    def _close_mag_tester(self):
        if self.mag_tester_stop_pending:
            self.root.after(100, self._close_mag_tester)
            return
        if GYRO_PHASE0_RECORDER.is_recording:
            path = GYRO_PHASE0_RECORDER.stop_recording(timeout=5.0)
            if path is not None and os.path.isfile(path):
                self.mag_tester_last_recording = os.fspath(path)
        popup = self.mag_tester_window
        if popup is not None and self.mag_tester_refresh_after_id is not None:
            try:
                popup.after_cancel(self.mag_tester_refresh_after_id)
            except tk.TclError:
                pass
        self.mag_tester_refresh_after_id = None
        GYRO_PHASE0_RECORDER.set_monitoring(False)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.mag_tester_window = None


    def init_interface(self):
        # 1. Enable Windows High DPI Mode
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except:
                pass

        try: ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('Switch 2 Connect')
        except: pass
        self.root = tk.Tk()
        self.root.tk.call('tk', 'scaling', 1.3333333333333333)
        self.root.withdraw() # Hide while building the UI, then show from start().

        # 2. Re-apply the existing resolution-based scaling rule for the display
        # that owns the saved window position.  DPI deliberately does not enter
        # this calculation: two displays with the same physical resolution must
        # produce the same application scale regardless of Windows' DPI setting.
        x = CONFIG.window_x if CONFIG.window_x is not None else 50
        y = CONFIG.window_y if CONFIG.window_y is not None else 50
        initial_monitor = _monitor_metrics_from_point(x, y)
        try:
            if initial_monitor:
                refresh_ui_scaling(
                    initial_monitor["height"], initial_monitor["work_height"])
                self._ui_monitor_handle = initial_monitor["handle"]
                self._ui_monitor_signature = _monitor_work_signature(
                    initial_monitor)
            else:
                refresh_ui_scaling(self.root.winfo_screenheight())
        except Exception:
            refresh_ui_scaling()

        self.calibration_overlay = CalibrationOverlay(self.root)
        import utils
        utils.show_notification_callback = self.calibration_overlay.update
        utils.joystick_calibration_callback = self.start_joystick_calibration_from_callback
        utils.joystick_calibration_cancel_callback = self.cancel_joystick_calibration_from_callback

        def safe_ui_update():
            if getattr(self, 'discoverer_callback', None):
                self.discoverer_callback(list(VIRTUAL_CONTROLLERS))
        utils.force_ui_update_callback = safe_ui_update
        try:
            photo = tk.PhotoImage(file=get_resource('images/icon.png'))
            self.root.wm_iconphoto(False, photo)
        except: pass
        # Window title is always the branded name (the executable file name stays
        # Switch2Connect.exe; the MSIX Store DisplayName is also "Switch 2 Connect").
        self.root.title("Switch 2 Connect")
        
        # 3. Handle window geometry & minsize (remembering position)
        desired_w = int(
            BASE_WINDOW_WIDTH * window_resolution_ratio
            * _normalized_user_ui_scale())
        desired_h = int(BASE_WINDOW_HEIGHT * window_resolution_ratio)
        initial_fit = _fit_window_to_work_area(
            initial_monitor, desired_w, desired_h, x=x, y=y)
        if (CONFIG.window_x is None or CONFIG.window_y is None) and initial_monitor:
            # No saved position (first start of a packaged build): centre the window in the
            # work area of the main display, worked out on this computer.
            initial_fit = _fit_window_to_work_area(
                initial_monitor, desired_w, desired_h,
                x=initial_monitor["work_left"] + (initial_monitor["work_width"] - initial_fit["outer_width"]) // 2,
                y=initial_monitor["work_top"] + (initial_monitor["work_height"] - initial_fit["outer_height"]) // 2)
        default_w = initial_fit["client_width"]
        default_h = initial_fit["client_height"]
        x, y = initial_fit["x"], initial_fit["y"]
        self.root.geometry(f"{default_w}x{default_h}+{x}+{y}")
        self.root.minsize(default_w, default_h)
        self.root.config(bg=background_color, padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        self.root.bind("<Configure>", self.on_configure)
        
        # Set title bar color to match background
        try:
            self.root.update()
            hwnd = _top_level_hwnd(self.root)
            if not hwnd:
                raise RuntimeError("Could not resolve Tk top-level HWND")
            logger.info(
                "Tk HWND resolved: widget=%s top_level=%s rect=%s state=%s",
                self.root.winfo_id(), hwnd, win32gui.GetWindowRect(hwnd),
                self.root.state())
            color = background_color.lstrip('#')
            r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
            color_int = (b << 16) | (g << 8) | r # BGR format
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(ctypes.c_int(color_int)), 4) # Caption color
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(ctypes.c_int(0xFFFFFF)), 4)  # Title text color (White)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)         # Immersive dark mode
            
            # Force the geometry, minsize, and scaling factor back to defaults to overwrite any initial scaling applied during update()
            self.root.tk.call('tk', 'scaling', 1.3333333333333333)
            self.root.geometry(f"{default_w}x{default_h}+{x}+{y}")
            self.root.minsize(default_w, default_h)
            self.root.update()
            actual_monitor = _monitor_metrics_from_window(hwnd) or initial_monitor
            actual_fit = _fit_window_to_work_area(
                actual_monitor, desired_w, desired_h, hwnd=hwnd, x=x, y=y)
            default_w = actual_fit["client_width"]
            default_h = actual_fit["client_height"]
            x, y = actual_fit["x"], actual_fit["y"]
            self.root.minsize(default_w, default_h)
            self.root.geometry(f"{default_w}x{default_h}+{x}+{y}")
            win32gui.SetWindowPos(
                int(hwnd), 0, x, y,
                actual_fit["outer_width"], actual_fit["outer_height"],
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            self.root.update_idletasks()
            stable_rect = win32gui.GetWindowRect(hwnd)
            self._ui_window_dpi = _get_window_dpi(hwnd)
            self._dpi_independent_client_size = (default_w, default_h)
            self._dpi_independent_outer_size = (
                stable_rect[2] - stable_rect[0],
                stable_rect[3] - stable_rect[1],
            )
            self._dpi_independent_outer_position = (
                stable_rect[0], stable_rect[1])
        except Exception as e:
            logger.debug(f"Failed to initialize native window appearance: {e}")

        # Dropdown (Combobox) Styling
        style = ttk.Style()
        style.theme_use('clam')
        style.configure("TCombobox", 
                        fieldbackground=button_gray, 
                        background=button_gray, 
                        foreground="white", 
                        arrowcolor="white",
                        borderwidth=0,
                        relief="flat",
                        bordercolor=button_gray,
                        darkcolor=button_gray,
                        lightcolor=button_gray,
                        font=scale_font(("Arial", 11, "bold")))
        style.map("TCombobox", 
                  fieldbackground=[('readonly', button_gray)],
                  background=[('readonly', button_gray), ('active', button_gray), ('pressed', button_gray)],
                  foreground=[('readonly', 'white')],
                  bordercolor=[('readonly', button_gray)],
                  lightcolor=[('readonly', button_gray)],
                  darkcolor=[('readonly', button_gray)])
        
        self.root.option_add("*TCombobox*Listbox.background", button_gray)
        self.root.option_add("*TCombobox*Listbox.foreground", "white")
        self.root.option_add("*TCombobox*Listbox.selectBackground", highlight_color)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "white")
        self.root.option_add("*TCombobox*Listbox.font", scale_font(("Arial", 11, "bold")))
        self.root.option_add("*TCombobox*Listbox.borderwidth", 0)
        self.root.option_add("*TCombobox*Listbox.highlightthickness", 0)
        self.root.option_add("*TCombobox*Listbox.relief", "flat")

        # Modern Scrollbar Styling for Dropdowns
        style.configure("Vertical.TScrollbar", 
                        gripcount=0,
                        background=button_gray,
                        troughcolor=background_color,
                        borderwidth=0,
                        arrowsize=0,
                        relief="flat")
        style.map("Vertical.TScrollbar",
                  background=[('pressed', highlight_color), ('active', highlight_color)],
                  troughcolor=[('pressed', background_color), ('active', background_color)])

        self.font = tkFont.Font(family="Arial", size=int(15 * scaling_factor), weight="bold")
        
        try:
            hint_img = Image.open(get_resource("images/pairing_hint.png"))
            hw, hh = hint_img.size
            hint_img = hint_img.resize((int(hw * scaling_factor), int(hh * scaling_factor)), Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.ANTIALIAS)
            self.pairing_hint_image = ImageTk.PhotoImage(hint_img)
        except Exception as e:
            logger.error(f"Failed to load/scale pairing hint image: {e}")
            self.pairing_hint_image = tk.PhotoImage(file=get_resource("images/pairing_hint.png"))

        # Header bar — connection method + status (packed at TOP before content panels)
        self.header_frame = tk.Frame(self.root, bg=background_color, height=int(24 * scaling_factor))
        self.header_frame.pack(side=tk.TOP, fill=tk.X, pady=(0, int(2 * scaling_factor)))
        self.header_frame.pack_propagate(False)
        self.version_label = tk.Label(
            self.header_frame,
            text=APP_VERSION,
            fg="#FFFFFF",
            bg=background_color,
            font=scale_font(("Arial", 9, "bold")),
            anchor=tk.W,
        )
        self.version_label.pack(side=tk.LEFT, padx=(int(12 * scaling_factor), 0), fill=tk.Y)
        if MAG_TESTER_BUILD_ENABLED:
            self.mag_tester_button = tk.Button(
                self.header_frame,
                text="Mag Tester",
                command=self.open_mag_tester,
                bg=button_gray,
                fg="white",
                activebackground=highlight_color,
                activeforeground="white",
                bd=0,
                relief=tk.FLAT,
                padx=int(6 * scaling_factor),
                font=scale_font(("Arial", 9, "bold")),
            )
            self.mag_tester_button.pack(
                side=tk.LEFT, padx=(int(8 * scaling_factor), 0), fill=tk.Y)

        self.header_label = tk.Label(
            self.header_frame,
            text="Connecting Via: System BLE  |  Status: Ready",
            fg="#888888",
            bg=background_color,
            font=scale_font(("Arial", 9, "bold")),
            anchor=tk.E,
        )
        self.header_label.pack(side=tk.RIGHT, padx=int(12 * scaling_factor), fill=tk.Y)

        # Ko-fi donation button — centered in the header, vertically aligned with
        # the header text. Placed on the root (not packed) so it stays independent
        # and never displaces the version/status labels. Its height is 1.5× the
        # header height (24 -> 36), so it slightly overflows the header bar.
        try:
            kofi_target_h = int(30 * scaling_factor)  # half of the previous 1.5× header height
            kofi_img = Image.open(get_resource("images/support_me_on_kofi_dark.png"))
            _kw, _kh = kofi_img.size
            kofi_target_w = max(1, int(round(_kw * (kofi_target_h / _kh))))
            kofi_img = kofi_img.resize(
                (kofi_target_w, kofi_target_h),
                Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.ANTIALIAS,
            )
            self.kofi_image = ImageTk.PhotoImage(kofi_img)
            self.kofi_button = tk.Label(
                self.root,
                image=self.kofi_image,
                bg=background_color,
                cursor="hand2",
                borderwidth=0,
                highlightthickness=0,
            )
            # Centered horizontally; vertically centered on the header text.
            self.kofi_button.place(relx=0.5, y=int(12 * scaling_factor), anchor=tk.CENTER)
            self.kofi_button.bind("<Button-1>", lambda e: self._open_kofi_window())
            # Start the popup process on hover so the click that follows is
            # near-instant. add="+" because the tooltip helper also binds <Enter>.
            self.kofi_button.bind(
                "<Enter>", lambda e: self._prewarm_kofi_window(), add="+")
        except Exception as e:
            logger.error(f"Failed to load/scale Ko-fi button image: {e}")

        self.main_frame = tk.Frame(self.root, bg=background_color)
        self.main_frame.pack(side=tk.TOP, pady=(10, 5), fill=tk.Y)
        self.players_info = None

        # Header and player slots remain root children.  Only the controls below
        # them live in the canvas, while the scale footer is pinned at the bottom.
        self._init_ui_scale_footer()
        self._init_scrollable_content()

        # Keep the Ko-fi button on top so its slight overflow below the header
        # bar is not hidden behind subsequently-packed frames.
        if hasattr(self, 'kofi_button'):
            self.kofi_button.lift()

        self.init_settings_panel()
        self.init_compensation_panel(parent=self.tab_content_frame)
        self.init_djg_panel(parent=self.tab_content_frame)
        self.init_gyro_settings_panel(parent=self.tab_content_frame)
        self.show_settings_tab("controller_mapping")
        self.init_auto_disconnect_panel()

        # New centralized button row above Gyro Settings
        self.top_btn_frame = tk.Frame(self.scroll_content_frame, bg=background_color)
        self.top_btn_frame.pack(side=tk.BOTTOM, pady=(0, int(5 * scaling_factor)))

        # Driver Install/Uninstall Button
        self.driver_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.driver_btn = tk.Button(self.driver_frame, text="", bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=self.on_driver_btn_clicked)
        self.driver_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # USBIP Driver Button
        self.usbip_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.usbip_btn = tk.Button(self.usbip_frame, text="", bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=self.on_usbip_btn_clicked)
        self.usbip_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # Wired controller settings button (re-labelled per connected pad by
        # update_driver_buttons_visibility).
        self.wired_pro_settings_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.wired_pro_settings_btn = tk.Button(
            self.wired_pro_settings_frame,
            text=self.wired_controller_label(),
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")),
            command=lambda: self.open_wired_pro_controller_settings_popup(self.wired_pro_settings_frame)
        )
        self.wired_pro_settings_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        self.power_saving_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.power_saving_btn = tk.Button(
            self.power_saving_frame,
            text=f"Power Saving: {getattr(CONFIG, 'power_saving_mode', 'Off')}",
            bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")),
            command=self.cycle_power_saving_mode)
        self.power_saving_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # ESP32-S3 N16R8 Firmware Button
        self.esp32s3_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.esp32s3_btn = tk.Button(
            self.esp32s3_frame,
            text="ESP32-S3 N16R8 Driver",
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")),
            command=self.on_esp32s3_btn_clicked
        )
        self.esp32s3_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # Wired controller driver button (only shown when detected)
        self.hidhide_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.hidhide_btn = tk.Button(
            self.hidhide_frame,
            text=f"{self.wired_controller_label()} Driver",
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 10, "bold")),
            command=self.on_wired_usb_driver_button
        )
        self.hidhide_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # Startup Button
        self.startup_frame = tk.Frame(self.top_btn_frame, bg=highlight_color if CONFIG.open_when_startup else button_gray)
        self.startup_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        startup_text = f"Run At Startup: {'ON' if CONFIG.open_when_startup else 'OFF'}"
        self.startup_btn = tk.Button(self.startup_frame, text=startup_text, bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=lambda: self.update_startup_setting(not CONFIG.open_when_startup))
        self.startup_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # Minimized Button
        self.min_frame = tk.Frame(self.top_btn_frame, bg=highlight_color if CONFIG.start_minimized else button_gray)
        self.min_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        minimized_text = f"Start Minimized: {'ON' if CONFIG.start_minimized else 'OFF'}"
        self.minimized_btn = tk.Button(self.min_frame, text=minimized_text, bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=lambda: self.update_minimized_setting(not CONFIG.start_minimized))
        self.minimized_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        # Hide Button
        self.hide_frame = tk.Frame(self.top_btn_frame, bg=button_gray)
        self.hide_frame.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        self.hide_btn = tk.Button(self.hide_frame, text="Hide to System Tray", bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), command=self.hide_to_tray)
        self.hide_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))


        self.pack_controls_under_player()

        self.update_driver_button()
        self.update_usbip_button()
        self.update_driver_buttons_visibility()

        self.update([None])

        def get_focusable_widgets(parent, lst=None):
            if lst is None:
                lst = []
            if parent.winfo_ismapped():
                if isinstance(parent, (tk.Button, ttk.Combobox, tk.Scale, tk.Entry, tk.Checkbutton, tk.Radiobutton)) or getattr(parent, 'is_custom_recording_entry', False):
                    try:
                        if parent.cget('state') != 'disabled' and parent.cget('state') != tk.DISABLED:
                            lst.append(parent)
                    except:
                        lst.append(parent)
                for child in parent.winfo_children():
                    get_focusable_widgets(child, lst)
            return lst
            
        def spatial_navigate(current_widget, direction):
            # Modal scoping: a grabbed dialog Toplevel wins over Frame popups; while either
            # is open restrict navigation to it so focus can't escape into the main window.
            _dialog = self._nav_top_dialog()
            in_dialog = _dialog is not None
            if in_dialog:
                # FocusOutline draws on self.root (behind the Toplevel), so use native
                # focus_set for every dialog widget instead.
                widgets = get_focusable_widgets(_dialog)
            else:
                _attr, _top_frame, _top_anchor = self._nav_top_popup()
                if _top_frame is not None:
                    widgets = get_focusable_widgets(_top_frame)
                    if isinstance(_top_anchor, tk.Widget):
                        try:
                            if (_top_anchor.winfo_exists() and _top_anchor.winfo_ismapped()
                                    and _top_anchor not in widgets):
                                widgets.append(_top_anchor)
                        except Exception:
                            pass
                else:
                    widgets = get_focusable_widgets(self.root)
            if not widgets: return

            def _select(target):
                if isinstance(target, tk.Button) and not in_dialog:
                    self.root.focus_set()
                    try: self.focus_outline.update(target)
                    except Exception: pass
                else:
                    target.focus_set()
                if not in_dialog:
                    self.root.after_idle(
                        self._ensure_scrolled_widget_visible, target)

            if not current_widget or current_widget not in widgets:
                # Resume at the position we exited from (change: re-entry starts where the
                # user last left off), falling back to the first widget if it's gone.
                resume = getattr(self, "_nav_last_widget", None)
                target = resume if (isinstance(resume, tk.Widget) and resume.winfo_exists() and resume in widgets) else widgets[0]
                _select(target)
                return

            cx = current_widget.winfo_rootx() + current_widget.winfo_width() / 2
            cy = current_widget.winfo_rooty() + current_widget.winfo_height() / 2

            candidates = []
            for w in widgets:
                if w == current_widget: continue
                wx = w.winfo_rootx() + w.winfo_width() / 2
                wy = w.winfo_rooty() + w.winfo_height() / 2
                dx = wx - cx
                dy = wy - cy
                
                # Filter candidates by strictly checking direction
                if direction == "UP" and dy >= -5: continue
                if direction == "DOWN" and dy <= 5: continue
                if direction == "LEFT" and dx >= -5: continue
                if direction == "RIGHT" and dx <= 5: continue
                
                candidates.append((w, dx, dy))
                
            if not candidates: return
            
            best_widget = None
            
            if direction in ("UP", "DOWN"):
                # Sort by vertical distance first to find the closest row
                candidates.sort(key=lambda item: abs(item[2]))
                min_dy = abs(candidates[0][2])
                # Filter candidates that belong to this closest row (within 15px)
                row_candidates = [c for c in candidates if abs(abs(c[2]) - min_dy) < 15]
                # Within this row, pick the one with smallest horizontal distance
                row_candidates.sort(key=lambda item: abs(item[1]))
                best_widget = row_candidates[0][0]
                
            else: # LEFT, RIGHT
                # For Left/Right, prefer staying on the same row.
                candidates.sort(key=lambda item: abs(item[2]))
                same_row_candidates = [c for c in candidates if abs(c[2]) < 15]
                
                if same_row_candidates:
                    same_row_candidates.sort(key=lambda item: abs(item[1]))
                    best_widget = same_row_candidates[0][0]
                else:
                    # If nothing on the same row, find the next closest column overall
                    candidates.sort(key=lambda item: abs(item[1]))
                    min_dx = abs(candidates[0][1])
                    col_candidates = [c for c in candidates if abs(abs(c[1]) - min_dx) < 15]
                    col_candidates.sort(key=lambda item: abs(item[2]))
                    best_widget = col_candidates[0][0]

            if best_widget:
                # For standard buttons (outside a dialog), hide the native dashed focus and
                # draw the FocusOutline instead; in a dialog, use native focus (the outline
                # would be hidden behind the Toplevel).
                _select(best_widget)

        self.focus_outline = FocusOutline(self.root)

        def on_mouse_click(e):
            if getattr(self, 'ui_navigation_active', False):
                self.ui_navigation_active = False
                if hasattr(self, 'focus_outline'):
                    self.focus_outline.hide()
                    
        self.root.bind_all("<Button-1>", on_mouse_click, add='+')

        def on_global_focus_in(e):
            if getattr(self, 'ui_navigation_active', False):
                if isinstance(e.widget, (tk.Button, ttk.Combobox, tk.Scale, tk.Entry, tk.Checkbutton, tk.Radiobutton)) or getattr(e.widget, 'is_custom_recording_entry', False):
                    self.focus_outline.update(e.widget)

        self.root.bind_all("<FocusIn>", on_global_focus_in)
        
        def poll_ui_navigation():
            if not getattr(self, 'root', None) or not self.root.winfo_exists():
                return

            self.root.after(50, poll_ui_navigation)

            # Flush the deferred gamepad-edit save once the numeric hold has stopped. Runs
            # every tick (before the focus/state guards below) so suppression never sticks.
            import time as _flush_time
            if getattr(self, "_nav_save_suppressed", False) and (_flush_time.time() - getattr(self, "_nav_num_last_active", 0.0)) > self.NUM_REPEAT_RELEASE_GAP:
                self._nav_save_suppressed = False
                try: CONFIG.suppress_saves(False)
                except Exception: pass

            if getattr(self, 'recording_controllers', False):
                return

            def safe_focus_get():
                try:
                    return self.root.focus_get()
                except KeyError:
                    return None

            # Check if OS active window is our app
            try:
                import win32process
                import os
                import ctypes
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid != os.getpid():
                    return
            except:
                pass

                
            if self.root.state() != 'normal' and self.root.state() != 'zoomed':
                return
                
            from config import SWITCH_BUTTONS
            import time
            current_time = time.time()
            
            if not hasattr(self, 'nav_last_move_time'): self.nav_last_move_time = 0
            if not hasattr(self, 'nav_last_click_time'): self.nav_last_click_time = 0
            if not hasattr(self, 'nav_last_cancel_time'): self.nav_last_cancel_time = 0
            if not hasattr(self, 'ui_navigation_active'): self.ui_navigation_active = False
            if not hasattr(self, 'debug_print_count'): self.debug_print_count = 0
                
            if not hasattr(self, 'nav_last_right_time'): self.nav_last_right_time = 0

            # A modal dialog (grabbed Toplevel, e.g. the reset-confirm) is open: pull
            # gamepad control into it and make sure one of its buttons is selected.
            _dlg = self._nav_top_dialog()
            if _dlg is not None:
                self.ui_navigation_active = True
                _dfocused = safe_focus_get()
                _dbtns = get_focusable_widgets(_dlg)
                if _dbtns and (not isinstance(_dfocused, tk.Widget) or _dfocused not in _dbtns):
                    try: _dbtns[0].focus_set()
                    except Exception: pass

            nav_dir = None
            right_nav_dir = None
            click_pressed = False
            cancel_pressed = False
            
            up_mask = SWITCH_BUTTONS.get("UP", 0x00020000)
            down_mask = SWITCH_BUTTONS.get("DOWN", 0x00010000)
            left_mask = SWITCH_BUTTONS.get("LEFT", 0x00080000)
            right_mask = SWITCH_BUTTONS.get("RIGHT", 0x00040000)
            a_mask = SWITCH_BUTTONS.get("A", 0x00000008) # Physical A button (Right)
            b_mask = SWITCH_BUTTONS.get("B", 0x00000004) # Physical B button (Down)

            # NOTE: CONFIG is the module-level import (top of file). Do NOT re-import it
            # locally here -- a local `from config import CONFIG` would make CONFIG a local
            # for the whole function, breaking the earlier flush (UnboundLocalError) and
            # leaving save suppression stuck on.
            if getattr(CONFIG, 'abxy_mode', 'Switch') == 'Xbox':
                click_mask = b_mask
                cancel_mask = a_mask
            else:
                click_mask = a_mask
                cancel_mask = b_mask
            
            vcs = getattr(self, 'current_controllers', [])
            
            for vc in vcs:
                if vc is None: continue
                for c in vc.controllers:
                    last_data = getattr(c, 'last_input_data', None)
                    if last_data:
                        if not getattr(c, 'is_joycon_right', lambda: False)():
                            lx, ly = last_data.left_stick
                            if lx > 0.5: nav_dir = "RIGHT"
                            elif lx < -0.5: nav_dir = "LEFT"
                            elif ly > 0.5: nav_dir = "UP"
                            elif ly < -0.5: nav_dir = "DOWN"
                        
                        if not getattr(c, 'is_joycon_left', lambda: False)():
                            rx, ry = last_data.right_stick
                            if rx > 0.5: right_nav_dir = "RIGHT"
                            elif rx < -0.5: right_nav_dir = "LEFT"
                            elif ry > 0.5: right_nav_dir = "UP"
                            elif ry < -0.5: right_nav_dir = "DOWN"
                    
                    buttons = getattr(c, 'raw_buttons', 0)
                    if buttons & up_mask: nav_dir = "UP"
                    if buttons & down_mask: nav_dir = "DOWN"
                    if buttons & left_mask: nav_dir = "LEFT"
                    if buttons & right_mask: nav_dir = "RIGHT"
                    if buttons & click_mask: click_pressed = True
                    if buttons & cancel_mask: cancel_pressed = True
                        
            if nav_dir or click_pressed or cancel_pressed or right_nav_dir:
                
                # Definitively check if we are currently inside an open combobox popdown via Tcl
                popdown_is_open = False
                popdown = None
                listbox = None
                cb = None
                
                if hasattr(self, 'focus_outline') and self.focus_outline.target_widget:
                    cb = self.focus_outline.target_widget
                    if isinstance(cb, ttk.Combobox):
                        try:
                            popdown = self.root.tk.call('ttk::combobox::PopdownWindow', cb)
                            if self.root.tk.call('winfo', 'exists', popdown) and self.root.tk.call('winfo', 'ismapped', popdown):
                                popdown_is_open = True
                                listbox = f"{popdown}.f.l"
                        except Exception:
                            pass

                if popdown_is_open and listbox:
                    try:
                        # Both Right Stick and Left Stick (D-Pad) can navigate the list
                        if right_nav_dir in ("UP", "DOWN") or nav_dir in ("UP", "DOWN"):
                            if current_time - self.nav_last_right_time > 0.2:
                                self.nav_last_right_time = current_time
                                self.nav_last_move_time = current_time
                                try:
                                    size = int(self.root.tk.call(listbox, 'size'))
                                    if size > 0:
                                        selected = self.root.tk.call(listbox, 'curselection')
                                        if not selected:
                                            curr = 0
                                        else:
                                            curr = int(selected[0]) if isinstance(selected, (tuple, list)) else int(selected)
                                            
                                        if right_nav_dir == "UP" or nav_dir == "UP":
                                            curr -= 1
                                        else:
                                            curr += 1
                                            
                                        if curr < 0: curr = 0
                                        if curr >= size: curr = size - 1
                                        
                                        self.root.tk.call(listbox, 'selection', 'clear', 0, 'end')
                                        self.root.tk.call(listbox, 'selection', 'set', curr)
                                        self.root.tk.call(listbox, 'activate', curr)
                                        self.root.tk.call(listbox, 'see', curr)
                                except Exception as listbox_e:
                                    import logging
                                    logging.getLogger(__name__).error(f"Listbox nav error: {listbox_e}")
                        elif click_pressed and current_time - self.nav_last_click_time > 0.3:
                            self.nav_last_click_time = current_time
                            self.nav_last_cancel_time = current_time # Sync to prevent A/B swap bounce
                            self.root.tk.call('event', 'generate', listbox, '<Return>')
                        elif cancel_pressed and current_time - self.nav_last_cancel_time > 0.3:
                            self.nav_last_cancel_time = current_time
                            self.nav_last_click_time = current_time # Sync to prevent A/B swap bounce
                            self.root.tk.call('event', 'generate', listbox, '<Escape>')
                            
                        # Prevent spatial navigation from taking place while menu is open
                        nav_dir = None
                        click_pressed = False
                        cancel_pressed = False
                        right_nav_dir = None
                    except Exception as e:
                        import logging
                        logging.getLogger(__name__).error(f"Dropdown error: {e}")

            if nav_dir or click_pressed or cancel_pressed:
                import logging
                logging.getLogger(__name__).info(f"Input detected: dir={nav_dir}, click={click_pressed}, cancel={cancel_pressed}")

            if cancel_pressed and self.ui_navigation_active and current_time - self.nav_last_cancel_time > 0.3:
                self.nav_last_cancel_time = current_time
                self.nav_last_click_time = current_time # Sync
                _dlg_b = self._nav_top_dialog()
                if _dlg_b is not None:
                    # Close the modal dialog (destroy releases the grab; both dialog helpers
                    # return their safe default -> treated as cancel). Stay in control mode.
                    try: _dlg_b.destroy()
                    except Exception: pass
                elif self._nav_close_top_popup():
                    pass  # closed the top-most floating window; stay in UI-control mode
                else:
                    # True exit: remember the current selection so re-entry resumes here.
                    self._nav_last_widget = (getattr(self.focus_outline, "target_widget", None) or safe_focus_get())
                    self.ui_navigation_active = False
                    if hasattr(self, 'focus_outline'):
                        self.focus_outline.hide()
                    self.root.focus_set()

            # Numeric text entries use an independent accelerating hold-to-repeat (not the
            # fixed 0.2s throttle). Intercept here and consume the direction so the throttled
            # blocks below don't also adjust the entry or move focus off it.
            if self.ui_navigation_active:
                _nfocus = safe_focus_get()
                if (not _nfocus or _nfocus == self.root) and getattr(getattr(self, "focus_outline", None), "target_widget", None):
                    _nfocus = self.focus_outline.target_widget
                _nup = None
                if self._is_numeric_entry(_nfocus):
                    if right_nav_dir:
                        _nup = right_nav_dir in ("UP", "RIGHT")
                    elif nav_dir and click_pressed:
                        _nup = nav_dir in ("UP", "RIGHT")
                if _nup is not None:
                    # Defer disk saves while actively adjusting; flush once on release (top
                    # of poll). In-memory value + settings_generation still update, so the
                    # runtime effect is immediate -- only the frequent disk write is coalesced.
                    self._nav_num_last_active = current_time
                    if not getattr(self, "_nav_save_suppressed", False):
                        try: CONFIG.suppress_saves(True)
                        except Exception: pass
                        self._nav_save_suppressed = True
                    if self._nav_numeric_hold_should_step(_nfocus, _nup, current_time):
                        self._nav_adjust_numeric_entry(_nfocus, _nup)
                    if right_nav_dir:
                        right_nav_dir = None
                    if nav_dir and click_pressed:
                        nav_dir = None

            if nav_dir and current_time - self.nav_last_move_time > 0.2:
                self.nav_last_move_time = current_time
                self.ui_navigation_active = True
                focused = safe_focus_get()
                if (not focused or focused == self.root) and hasattr(self, 'focus_outline') and self.focus_outline.target_widget:
                    focused = self.focus_outline.target_widget
                
                if click_pressed and isinstance(focused, tk.Scale):
                    try:
                        val = float(focused.get())
                        res = float(focused.cget('resolution')) or 1.0
                        if nav_dir in ("UP", "RIGHT"):
                            val += res
                        else:
                            val -= res
                        focused.set(val)
                    except: pass
                elif click_pressed and isinstance(focused, tk.Entry) and self._nav_adjust_numeric_entry(focused, nav_dir in ("UP", "RIGHT")):
                    pass
                else:
                    spatial_navigate(focused, nav_dir)
                
            if right_nav_dir and self.ui_navigation_active and current_time - self.nav_last_right_time > 0.2:
                self.nav_last_right_time = current_time
                focused = safe_focus_get()
                if (not focused or focused == self.root) and hasattr(self, 'focus_outline') and self.focus_outline.target_widget:
                    focused = self.focus_outline.target_widget
                
                if focused:
                    if isinstance(focused, tk.Entry):
                        self._nav_adjust_numeric_entry(focused, right_nav_dir in ("UP", "RIGHT"))
                    elif isinstance(focused, tk.Scale):
                        try:
                            val = float(focused.get())
                            res = float(focused.cget('resolution')) or 1.0
                            if right_nav_dir in ("UP", "RIGHT"):
                                val += res
                            else:
                                val -= res
                            focused.set(val)
                        except: pass
                    elif isinstance(focused, ttk.Combobox):
                        try:
                            vals = focused['values']
                            if vals:
                                try:
                                    idx = vals.index(focused.get())
                                except ValueError:
                                    idx = 0
                                if right_nav_dir in ("UP", "LEFT"):
                                    idx = (idx - 1) % len(vals)
                                else:
                                    idx = (idx + 1) % len(vals)
                                focused.set(vals[idx])
                                focused.event_generate("<<ComboboxSelected>>")
                        except: pass
                
            if click_pressed and self.ui_navigation_active and current_time - self.nav_last_click_time > 0.3:
                self.nav_last_click_time = current_time
                self.nav_last_cancel_time = current_time # Sync
                focused = safe_focus_get()
                if (not focused or focused == self.root) and hasattr(self, 'focus_outline') and self.focus_outline.target_widget:
                    focused = self.focus_outline.target_widget
                    
                if focused:
                    if isinstance(focused, ttk.Combobox):
                        focused.focus_set() # Regain native focus before trying to open popdown
                        focused.event_generate('<Down>')
                    elif getattr(focused, 'is_custom_recording_entry', False):
                        if callable(getattr(focused, 'restart_custom_recording_fn', None)):
                            focused.restart_custom_recording_fn()
                    elif hasattr(focused, 'invoke') and callable(getattr(focused, 'invoke')):
                        try:
                            focused.invoke()
                        except:
                            pass
                    elif isinstance(focused, tk.Entry):
                        # A on a text entry must NOT type a space (numeric entries are
                        # adjusted via A+direction / right-stick instead). No-op.
                        pass
                    else:
                        try:
                            focused.event_generate('<space>')
                            focused.event_generate('<Return>')
                        except:
                            pass
                            
        # All lazy-independent panels now exist, so perform the first natural
        # width measurement before the withdrawn window is revealed.
        self._reconcile_main_window_width()
        poll_ui_navigation()
        self.root.after(1000, self._poll_monitor_work_area)


    def _init_ui_scale_footer(self):
        """Create the pinned in-app scaling control."""
        self.ui_scale_footer = tk.Frame(
            self.root, bg=background_color,
            padx=0, pady=0,
            height=1)
        self.ui_scale_footer.pack(
            side=tk.BOTTOM, fill=tk.X, padx=0, pady=0, ipadx=0, ipady=0)
        self.ui_scale_footer.pack_propagate(False)
        row = tk.Frame(self.ui_scale_footer, bg=background_color, padx=0, pady=0)
        row.pack(expand=True, padx=0, pady=0, ipadx=0, ipady=0)
        tk.Label(
            row, text="UI Scaling:", bg=background_color, fg=text_color,
            font=scale_font(("Arial", 10, "bold"))).pack(
                side=tk.LEFT, padx=0, pady=0)
        self.ui_scale_value_label = tk.Label(
            row, text=f"{_normalized_user_ui_scale():.1f}",
            width=3, bg=background_color, fg=text_color,
            font=scale_font(("Arial", 10, "bold")))
        self._initializing_ui_scale = True
        self.ui_scale_slider = tk.Scale(
            row, from_=1.0, to=2.0, resolution=0.1,
            orient=tk.HORIZONTAL, showvalue=False,
            length=max(1, int(220 * scaling_factor)),
            sliderlength=max(1, int(18 * scaling_factor)),
            width=max(1, int(14 * scaling_factor)),
            bg=background_color, fg=text_color, troughcolor=button_gray,
            activebackground=highlight_color, highlightthickness=0, bd=0,
            sliderrelief=tk.FLAT, command=self._on_ui_scale_slider)
        self.ui_scale_slider.pack(side=tk.LEFT, padx=0, pady=0)
        self.ui_scale_value_label.pack(side=tk.LEFT, padx=0, pady=0)
        self.ui_scale_slider.set(_normalized_user_ui_scale())
        self.ui_scale_slider.bind(
            "<ButtonPress-1>", self._on_ui_scale_press, add="+")
        self.ui_scale_slider.bind(
            "<ButtonRelease-1>", self._on_ui_scale_release, add="+")
        self._initializing_ui_scale = False
        self._ui_scale_mouse_dragging = False
        self._ui_scale_apply_after_id = None
        self._ui_scale_save_after_id = None
        self.root.after_idle(self._sync_ui_scale_footer_height)

    def _sync_ui_scale_footer_height(self):
        """Pin the footer to one physical pixel above/below its text.

        A Tk Scale requests substantially more vertical space than its visible
        trough.  Deliberately ignore that request so it cannot make the pinned
        footer taller than its labels.
        """
        try:
            font = tkFont.Font(
                root=self.root, font=self.ui_scale_value_label.cget("font"))
            text_height = max(1, int(font.metrics("linespace")))
            self.ui_scale_footer.configure(height=text_height + 2)
        except (AttributeError, tk.TclError, TypeError, ValueError):
            pass

    def _init_scrollable_content(self):
        """Create the vertically scrolling middle area below the pinned slots."""
        self.scroll_viewport = tk.Frame(self.root, bg=background_color)
        self.scroll_viewport.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.content_scrollbar = ttk.Scrollbar(
            self.scroll_viewport, orient=tk.VERTICAL)
        self.content_canvas = tk.Canvas(
            self.scroll_viewport, bg=background_color,
            highlightthickness=0, bd=0,
            yscrollcommand=self.content_scrollbar.set)
        self.content_scrollbar.configure(command=self.content_canvas.yview)
        self.content_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.content_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scroll_content_frame = tk.Frame(
            self.content_canvas, bg=background_color)
        self._scroll_content_window = self.content_canvas.create_window(
            (0, 0), window=self.scroll_content_frame, anchor=tk.NW)
        self.scroll_content_frame.bind(
            "<Configure>", self._update_content_scrollregion, add="+")
        self.content_canvas.bind(
            "<Configure>", self._resize_scroll_content_width, add="+")
        self.root.bind("<MouseWheel>", self._on_content_mousewheel, add="+")
        self.root.bind("<Button-4>", self._on_content_mousewheel, add="+")
        self.root.bind("<Button-5>", self._on_content_mousewheel, add="+")

    def _update_content_scrollregion(self, _event=None):
        try:
            self.content_canvas.configure(
                scrollregion=self.content_canvas.bbox("all"))
            needed = (self.scroll_content_frame.winfo_reqheight()
                      > self.content_canvas.winfo_height())
            mapped = bool(self.content_scrollbar.winfo_manager())
            if needed and not mapped:
                self.content_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
            elif not needed and mapped:
                self.content_scrollbar.pack_forget()
                self.content_canvas.yview_moveto(0.0)
        except (AttributeError, tk.TclError):
            pass

    def _resize_scroll_content_width(self, event):
        try:
            required = self._measure_scroll_content_width()
            self.content_canvas.itemconfigure(
                self._scroll_content_window,
                width=max(1, event.width, required))
            self._update_content_scrollregion()
        except tk.TclError:
            pass

    def _measure_scroll_content_width(self):
        """Natural width of the widest middle-area panel in physical pixels."""
        widths = []
        try:
            for child in self.scroll_content_frame.winfo_children():
                widths.append(child.winfo_reqwidth())
            # DJG can be hidden inside the selected tab, but it remains the
            # widest supported row and must still participate in measurement.
            for name in ("djg_frame", "gyro_frame", "comp_frame",
                         "auto_disconnect_frame", "settings_frame"):
                widget = getattr(self, name, None)
                if widget is not None and widget.winfo_exists():
                    widths.append(widget.winfo_reqwidth())
        except (AttributeError, tk.TclError):
            pass
        return max([1, *widths])

    def _measure_required_client_width(self):
        """Minimum client width that keeps every fixed and scroll panel inside."""
        try:
            self.root.update_idletasks()
            root_pad = self.root.winfo_pixels(self.root.cget("padx"))
            scrollbar_width = self.content_scrollbar.winfo_reqwidth()
            middle_width = (
                self._measure_scroll_content_width() + scrollbar_width)
            widths = [middle_width]
            for name in ("header_frame", "main_frame", "ui_scale_footer"):
                widget = getattr(self, name, None)
                if widget is not None and widget.winfo_exists():
                    widths.append(widget.winfo_reqwidth())
            # Two root-side paddings plus a small border/rounding allowance.
            return max(widths) + (2 * root_pad) + 4
        except (AttributeError, tk.TclError, TypeError, ValueError):
            return 1

    def _queue_width_reconcile(self, delay=0):
        try:
            if self._width_reconcile_after_id is not None:
                self.root.after_cancel(self._width_reconcile_after_id)
            self._width_reconcile_after_id = self.root.after(
                delay, self._reconcile_main_window_width)
        except (AttributeError, tk.TclError):
            self._width_reconcile_after_id = None

    def _reconcile_main_window_width(self):
        """Expand the main window only when real content requires more width."""
        self._width_reconcile_after_id = None
        if getattr(self, "is_quitting", False):
            return
        if getattr(self, "_dynamic_scale_in_progress", False):
            self._queue_width_reconcile(100)
            return
        self._dynamic_scale_in_progress = True
        try:
            hwnd = _top_level_hwnd(self.root)
            if not hwnd or self.root.state() not in ("normal", "withdrawn"):
                return
            monitor = _monitor_metrics_from_window(hwnd)
            rect = win32gui.GetWindowRect(hwnd)
            formula_width = int(
                BASE_WINDOW_WIDTH * window_resolution_ratio
                * _normalized_user_ui_scale())
            required_width = self._measure_required_client_width()
            width = max(formula_width, required_width)
            desired_height = int(BASE_WINDOW_HEIGHT * window_resolution_ratio)
            fitted = _fit_window_to_work_area(
                monitor, width, desired_height, hwnd=hwnd,
                x=rect[0], y=rect[1])
            self.root.minsize(
                fitted["client_width"], fitted["client_height"])
            self.root.geometry(
                f"{fitted['client_width']}x{fitted['client_height']}"
                f"+{fitted['x']}+{fitted['y']}")
            win32gui.SetWindowPos(
                int(hwnd), 0, fitted["x"], fitted["y"],
                fitted["outer_width"], fitted["outer_height"],
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            self.root.update_idletasks()
            applied = win32gui.GetWindowRect(hwnd)
            self._dpi_independent_client_size = (
                fitted["client_width"], fitted["client_height"])
            self._dpi_independent_outer_size = (
                applied[2] - applied[0], applied[3] - applied[1])
            self._dpi_independent_outer_position = (applied[0], applied[1])
            self.content_canvas.itemconfigure(
                self._scroll_content_window,
                width=max(self.content_canvas.winfo_width(),
                          self._measure_scroll_content_width()))
            self._update_content_scrollregion()
            logger.info(
                "Main window width reconciled: formula=%d required=%d "
                "applied_client=%d", formula_width, required_width,
                fitted["client_width"])
        except Exception:
            logger.exception("Failed to reconcile main window content width")
        finally:
            self._dynamic_scale_in_progress = False

    def _on_content_mousewheel(self, event):
        try:
            if not self.content_scrollbar.winfo_manager():
                return
            if getattr(event, "num", None) == 4:
                units = -3
            elif getattr(event, "num", None) == 5:
                units = 3
            else:
                units = -int(event.delta / 120) * 3
            if units:
                self.content_canvas.yview_scroll(units, "units")
                return "break"
        except (AttributeError, tk.TclError, TypeError, ValueError):
            pass

    def _on_ui_scale_slider(self, value):
        value = _normalized_user_ui_scale(value)
        try:
            self.ui_scale_value_label.configure(text=f"{value:.1f}")
        except (AttributeError, tk.TclError):
            pass
        if getattr(self, "_initializing_ui_scale", False):
            return
        # A mouse drag is preview-only.  Applying here would rebuild the whole
        # widget tree at every 0.1 step and make the thumb fight the resize.
        if getattr(self, "_ui_scale_mouse_dragging", False):
            return
        self._schedule_user_ui_scale(value, apply_delay=120)

    def _on_ui_scale_press(self, _event=None):
        self._ui_scale_mouse_dragging = True
        try:
            if self._ui_scale_apply_after_id is not None:
                self.root.after_cancel(self._ui_scale_apply_after_id)
                self._ui_scale_apply_after_id = None
        except tk.TclError:
            pass

    def _on_ui_scale_release(self, _event=None):
        self._ui_scale_mouse_dragging = False
        try:
            value = _normalized_user_ui_scale(self.ui_scale_slider.get())
            self.ui_scale_value_label.configure(text=f"{value:.1f}")
            self._schedule_user_ui_scale(value, apply_delay=0)
        except (AttributeError, tk.TclError):
            pass

    def _schedule_user_ui_scale(self, value, apply_delay=120):
        value = _normalized_user_ui_scale(value)
        try:
            if self._ui_scale_apply_after_id is not None:
                self.root.after_cancel(self._ui_scale_apply_after_id)
            self._ui_scale_apply_after_id = self.root.after(
                apply_delay, self._apply_user_ui_scale, value)
            if self._ui_scale_save_after_id is not None:
                self.root.after_cancel(self._ui_scale_save_after_id)
            self._ui_scale_save_after_id = self.root.after(
                450, self._save_user_ui_scale, value)
        except tk.TclError:
            pass

    def _save_user_ui_scale(self, value):
        self._ui_scale_save_after_id = None
        CONFIG.ui_scale = _normalized_user_ui_scale(value)
        CONFIG.save_config()

    def _apply_user_ui_scale(self, value):
        global scaling_factor
        self._ui_scale_apply_after_id = None
        value = _normalized_user_ui_scale(value)
        if self._dynamic_scale_in_progress:
            self._on_ui_scale_slider(value)
            return
        old_scale = float(scaling_factor)
        if abs(value - _normalized_user_ui_scale()) < 0.0001:
            return
        self._dynamic_scale_in_progress = True
        try:
            CONFIG.ui_scale = value
            hwnd = _top_level_hwnd(self.root)
            monitor = _monitor_metrics_from_window(hwnd) if hwnd else None
            if monitor:
                refresh_ui_scaling(monitor["height"], monitor["work_height"])
            else:
                refresh_ui_scaling()
            new_scale = float(scaling_factor)
            self._rescale_widget_tree(old_scale, new_scale)
            self._refresh_resolution_scaled_images()
            self.force_refresh_player_slots()
            self.root.update_idletasks()
            formula_width = int(
                BASE_WINDOW_WIDTH * window_resolution_ratio * value)
            required_width = self._measure_required_client_width()
            width = max(formula_width, required_width)
            # User scaling deliberately never changes the monitor-owned height.
            desired_height = int(BASE_WINDOW_HEIGHT * window_resolution_ratio)
            rect = win32gui.GetWindowRect(hwnd) if hwnd else (0, 0, 0, 0)
            fitted = _fit_window_to_work_area(
                monitor, width, desired_height, hwnd=hwnd,
                x=rect[0], y=rect[1])
            width = fitted["client_width"]
            height = fitted["client_height"]
            self.root.minsize(width, height)
            self.root.geometry(
                f"{width}x{height}+{fitted['x']}+{fitted['y']}")
            if hwnd:
                win32gui.SetWindowPos(
                    int(hwnd), 0, fitted["x"], fitted["y"],
                    fitted["outer_width"], fitted["outer_height"],
                    win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            self.root.update_idletasks()
            if hwnd:
                stable_rect = win32gui.GetWindowRect(hwnd)
                self._dpi_independent_client_size = (width, height)
                self._dpi_independent_outer_size = (
                    stable_rect[2] - stable_rect[0],
                    stable_rect[3] - stable_rect[1],
                )
                self._dpi_independent_outer_position = (
                    stable_rect[0], stable_rect[1])
                self._ui_window_dpi = _get_window_dpi(hwnd)
            self.content_canvas.itemconfigure(
                self._scroll_content_window,
                width=max(self.content_canvas.winfo_width(),
                          self._measure_scroll_content_width()))
            self.root.after_idle(self._update_content_scrollregion)
            logger.info(
                "In-app UI scale applied: %.1f; content %.4f -> %.4f; "
                "window=%dx%d formula_width=%d required_width=%d",
                value, old_scale, new_scale, width, height,
                formula_width, required_width)
        except Exception:
            logger.exception("Failed to apply in-app UI scaling")
        finally:
            self._dynamic_scale_in_progress = False

    def _ensure_scrolled_widget_visible(self, widget):
        try:
            current = widget
            while current is not None and current != self.scroll_content_frame:
                current = current.master
            if current != self.scroll_content_frame:
                return
            self.root.update_idletasks()
            top = widget.winfo_rooty() - self.scroll_content_frame.winfo_rooty()
            bottom = top + widget.winfo_height()
            visible_top = self.content_canvas.canvasy(0)
            visible_bottom = visible_top + self.content_canvas.winfo_height()
            total = max(1, self.scroll_content_frame.winfo_reqheight())
            if top < visible_top:
                self.content_canvas.yview_moveto(max(0.0, top / total))
            elif bottom > visible_bottom:
                self.content_canvas.yview_moveto(
                    min(1.0, max(0.0, (bottom - self.content_canvas.winfo_height()) / total)))
        except (AttributeError, tk.TclError):
            pass


    def pack_controls_under_player(self):
        for frame in (getattr(self, "top_btn_frame", None), getattr(self, "auto_disconnect_frame", None), getattr(self, "settings_frame", None)):
            if frame is not None:
                frame.pack_forget()

        if getattr(self, "top_btn_frame", None) is not None:
            self.top_btn_frame.pack(side=tk.TOP, pady=(0, int(5 * scaling_factor)))
        if getattr(self, "auto_disconnect_frame", None) is not None:
            self.auto_disconnect_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        if getattr(self, "settings_frame", None) is not None:
            self.settings_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(int(5 * scaling_factor), 0))


    @staticmethod
    def _scaled_layout_value(base_value, target_scale, allow_negative=False):
        values = tuple(int(round(value * target_scale))
                       for value in base_value)
        if not allow_negative:
            values = tuple(max(0, value) for value in values)
        return values[0] if len(values) == 1 else values

    def _pixel_layout_value(self, widget, value, source_scale):
        """Normalize a Tk distance (including two-sided padding) to scale 1.0."""
        try:
            parts = widget.tk.splitlist(value)
        except Exception:
            parts = (value,)
        if not parts:
            return None
        pixels = []
        for part in parts:
            if part in (None, ""):
                return None
            try:
                pixels.append(float(widget.winfo_pixels(part)) / source_scale)
            except Exception:
                try:
                    pixels.append(float(part) / source_scale)
                except (TypeError, ValueError):
                    return None
        return tuple(pixels)

    def _rescale_widget_tree(self, old_scale, new_scale):
        """Apply a new absolute scale to the already-created Tk widget tree.

        Widget construction throughout this module deliberately uses physical
        pixels.  Tk has no per-window transform for existing child widgets, so
        retain each widget's first-seen scale-1.0 dimensions and reapply them.
        Character-count widths on labels, buttons and entries are intentionally
        excluded; their pixel size follows their font and geometry manager.
        """
        if old_scale <= 0 or new_scale <= 0:
            return

        common_options = (
            "padx", "pady", "borderwidth", "highlightthickness",
            "insertwidth", "selectborderwidth", "wraplength",
        )
        pixel_sized_classes = {
            "Frame", "Labelframe", "TFrame", "TLabelframe", "Canvas",
            "Scale", "Scrollbar", "TScrollbar", "Panedwindow",
        }

        def visit(widget):
            try:
                children = widget.winfo_children()
            except tk.TclError:
                return
            try:
                baseline = self._dynamic_widget_baselines.get(widget)
                manager = widget.winfo_manager()
                if baseline is None:
                    baseline = {"options": {}, "manager": manager, "layout": {}}
                    option_names = list(common_options)
                    if widget.winfo_class() in pixel_sized_classes:
                        option_names.extend(("width", "height"))
                    if isinstance(widget, tk.Scale):
                        option_names.extend(("length", "sliderlength"))
                    # Some custom Tk subclasses in this module intentionally
                    # override configure() as a write-only convenience method and
                    # return None when called without options. Misc.keys() queries
                    # Tcl directly and therefore remains reliable for introspection.
                    available = set(widget.keys())
                    for option in dict.fromkeys(option_names):
                        if option not in available:
                            continue
                        normalized = self._pixel_layout_value(
                            widget, widget.cget(option), old_scale)
                        if normalized is not None:
                            baseline["options"][option] = normalized

                    if manager in ("pack", "grid", "place"):
                        info = getattr(widget, manager + "_info")()
                        layout_names = (
                            ("padx", "pady", "ipadx", "ipady")
                            if manager in ("pack", "grid")
                            else ("x", "y", "width", "height")
                        )
                        for option in layout_names:
                            value = info.get(option)
                            if value in (None, ""):
                                continue
                            normalized = self._pixel_layout_value(
                                widget, value, old_scale)
                            if normalized is not None:
                                baseline["layout"][option] = normalized

                    if "font" in available:
                        try:
                            font_parts = list(widget.tk.splitlist(widget.cget("font")))
                            if len(font_parts) >= 2:
                                font_size = int(font_parts[1])
                                baseline["font"] = (
                                    font_parts,
                                    abs(font_size) / old_scale,
                                    -1 if font_size < 0 else 1,
                                )
                        except (tk.TclError, TypeError, ValueError):
                            pass
                    self._dynamic_widget_baselines[widget] = baseline

                updates = {
                    option: self._scaled_layout_value(value, new_scale)
                    for option, value in baseline["options"].items()
                }
                if updates:
                    widget.configure(**updates)

                font_data = baseline.get("font")
                if font_data:
                    parts, base_size, sign = font_data
                    parts = list(parts)
                    parts[1] = sign * max(1, int(round(base_size * new_scale)))
                    widget.configure(font=tuple(parts))

                if baseline.get("manager") == manager and baseline["layout"]:
                    layout = {
                        option: self._scaled_layout_value(
                            value, new_scale,
                            allow_negative=manager == "place" and option in ("x", "y"))
                        for option, value in baseline["layout"].items()
                    }
                    getattr(widget, manager + "_configure")(**layout)

            except (tk.TclError, RuntimeError):
                # One unsupported option must not prevent the rest of that
                # container's descendants from being scaled.
                pass
            for child in children:
                visit(child)

        for child in self.root.winfo_children():
            visit(child)

        # This named font is shared by the main action buttons and therefore does
        # not appear as a numeric font tuple on each individual widget.
        try:
            self.font.configure(size=max(1, int(15 * new_scale)))
        except (AttributeError, tk.TclError):
            pass

        try:
            style = ttk.Style(self.root)
            style.configure(
                "TCombobox", font=scale_font(("Arial", 11, "bold")))
            self.root.option_add(
                "*TCombobox*Listbox.font", scale_font(("Arial", 11, "bold")))
        except tk.TclError:
            pass
        self._sync_ui_scale_footer_height()

    def _replace_widget_image(self, parent, old_image, new_image):
        if old_image is None or new_image is None:
            return
        old_name = str(old_image)
        for widget in parent.winfo_children():
            try:
                if "image" in widget.keys() and str(widget.cget("image")) == old_name:
                    widget.configure(image=new_image)
                self._replace_widget_image(widget, old_image, new_image)
            except tk.TclError:
                pass

    def _refresh_resolution_scaled_images(self):
        old_hint = getattr(self, "pairing_hint_image", None)
        try:
            hint_img = Image.open(get_resource("images/pairing_hint.png"))
            width, height = hint_img.size
            hint_img = hint_img.resize(
                (max(1, int(width * scaling_factor)),
                 max(1, int(height * scaling_factor))),
                Image.Resampling.LANCZOS if hasattr(Image, "Resampling")
                else Image.ANTIALIAS)
            self.pairing_hint_image = ImageTk.PhotoImage(hint_img)
            self._replace_widget_image(
                self.root, old_hint, self.pairing_hint_image)
        except Exception as exc:
            logger.debug("Failed to refresh pairing image after display change: %s", exc)

        if getattr(self, "kofi_button", None) is not None:
            try:
                image = Image.open(get_resource("images/support_me_on_kofi_dark.png"))
                source_width, source_height = image.size
                target_height = max(1, int(30 * scaling_factor))
                target_width = max(
                    1, int(round(source_width * target_height / source_height)))
                image = image.resize(
                    (target_width, target_height),
                    Image.Resampling.LANCZOS if hasattr(Image, "Resampling")
                    else Image.ANTIALIAS)
                self.kofi_image = ImageTk.PhotoImage(image)
                self.kofi_button.configure(image=self.kofi_image)
            except Exception as exc:
                logger.debug("Failed to refresh Ko-fi image after display change: %s", exc)

    def _queue_monitor_scale_check(self, delay=80):
        if not getattr(self, "root", None) or getattr(self, "is_quitting", False):
            return
        try:
            if self._monitor_check_after_id is not None:
                self.root.after_cancel(self._monitor_check_after_id)
            self._monitor_check_after_id = self.root.after(
                delay, self._apply_monitor_scaling_if_needed)
        except tk.TclError:
            self._monitor_check_after_id = None

    def _poll_monitor_work_area(self):
        """Notice taskbar/work-area changes even when Tk emits no Configure."""
        if getattr(self, "is_quitting", False) or not getattr(self, "root", None):
            return
        try:
            hwnd = _top_level_hwnd(self.root)
            monitor = _monitor_metrics_from_window(hwnd) if hwnd else None
            signature = _monitor_work_signature(monitor)
            dpi = _get_window_dpi(hwnd) if hwnd else None
            if (signature != self._ui_monitor_signature
                    or (dpi is not None and dpi != self._ui_window_dpi)):
                self._queue_monitor_scale_check(0)
            self.root.after(1000, self._poll_monitor_work_area)
        except (tk.TclError, RuntimeError):
            pass

    def _commit_dynamic_window_size(self, monitor_handle, client_width,
                                    client_height, outer_width, outer_height):
        """Commit size once more after the monitor-change callback has unwound."""
        if (getattr(self, "is_quitting", False)
                or monitor_handle != self._ui_monitor_handle):
            return
        try:
            if self.root.state() != "normal":
                logger.info(
                    "Deferred dynamic window resize skipped: state=%s",
                    self.root.state())
                return
            hwnd = _top_level_hwnd(self.root)
            if not hwnd:
                raise RuntimeError("Could not resolve Tk top-level HWND")
            rect = win32gui.GetWindowRect(hwnd)
            self.root.geometry(f"{client_width}x{client_height}")
            win32gui.MoveWindow(
                hwnd, rect[0], rect[1], outer_width, outer_height, True)
            self.root.update_idletasks()
            applied = win32gui.GetWindowRect(hwnd)
            logger.info(
                "Deferred dynamic window resize committed: outer=%dx%d",
                applied[2] - applied[0], applied[3] - applied[1])
        except Exception:
            logger.exception("Failed to commit deferred dynamic window size")

    def _restore_dpi_independent_window_size(self, expected_dpi=None):
        """Undo Windows' automatic WM_DPICHANGED top-level window resize."""
        if getattr(self, "is_quitting", False):
            return
        try:
            hwnd = _top_level_hwnd(self.root)
            if not hwnd or self.root.state() != "normal":
                return
            if expected_dpi is not None and _get_window_dpi(hwnd) != expected_dpi:
                return
            client_size = self._dpi_independent_client_size
            outer_size = self._dpi_independent_outer_size
            outer_position = self._dpi_independent_outer_position
            if not client_size or not outer_size or not outer_position:
                return
            monitor = _monitor_metrics_from_window(hwnd)
            current_outer = win32gui.GetWindowRect(hwnd)
            current_client = win32gui.GetClientRect(hwnd)
            non_client_height = max(
                0, (current_outer[3] - current_outer[1])
                - (current_client[3] - current_client[1]))
            target_outer_width = int(outer_size[0])
            target_outer_height = int(outer_size[1])
            target_x, target_y = outer_position
            if monitor:
                target_outer_height = min(
                    target_outer_height, monitor["work_height"])
                if target_outer_width <= monitor["work_width"]:
                    target_x = min(
                        max(target_x, monitor["work_left"]),
                        monitor["work_right"] - target_outer_width)
                target_y = min(
                    max(target_y, monitor["work_top"]),
                    monitor["work_bottom"] - target_outer_height)
            target_client_height = max(
                1, target_outer_height - non_client_height)
            self.root.minsize(client_size[0], target_client_height)
            self.root.geometry(
                f"{client_size[0]}x{target_client_height}"
                f"+{int(target_x)}+{int(target_y)}")
            win32gui.SetWindowPos(
                int(hwnd), 0, int(target_x), int(target_y),
                target_outer_width, target_outer_height,
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            self.root.update_idletasks()
            applied = win32gui.GetWindowRect(hwnd)
            logger.info(
                "DPI-only window size restored: dpi=%s client=%dx%d "
                "outer=%dx%d", expected_dpi, client_size[0], target_client_height,
                applied[2] - applied[0], applied[3] - applied[1])
            self._dpi_independent_client_size = (
                client_size[0], target_client_height)
            self._dpi_independent_outer_size = (
                applied[2] - applied[0], applied[3] - applied[1])
            self._dpi_independent_outer_position = (
                applied[0], applied[1])
        except Exception:
            logger.exception("Failed to restore DPI-independent window size")

    def _apply_monitor_scaling_if_needed(self):
        global scaling_factor
        self._monitor_check_after_id = None
        if self._dynamic_scale_in_progress or getattr(self, "is_quitting", False):
            return
        try:
            hwnd = _top_level_hwnd(self.root)
            if not hwnd:
                raise RuntimeError("Could not resolve Tk top-level HWND")
            monitor = _monitor_metrics_from_window(hwnd)
            if not monitor:
                return
            current_dpi = _get_window_dpi(hwnd)
            previous_dpi = self._ui_window_dpi
            signature = _monitor_work_signature(monitor)
            scale_changed = signature != self._ui_monitor_signature
            dpi_only_changed = (
                current_dpi is not None
                and previous_dpi is not None
                and current_dpi != previous_dpi
                and self._ui_monitor_signature is not None
                and monitor["height"] == self._ui_monitor_signature[1]
            )
            logger.info(
                "Monitor scale check: widget_hwnd=%s top_hwnd=%s monitor=%s "
                "signature=%s previous=%s rect=%s state=%s",
                self.root.winfo_id(), hwnd, monitor["handle"], signature,
                self._ui_monitor_signature, win32gui.GetWindowRect(hwnd),
                self.root.state())
            self._ui_monitor_handle = monitor["handle"]
            self._ui_monitor_signature = signature
            self._ui_window_dpi = current_dpi
            if dpi_only_changed:
                # A DPI change can also alter rcWork by changing the native
                # taskbar thickness.  Resolution is still identical, so this
                # must win over the work-area signature comparison.
                logger.info(
                    "DPI-only change detected: %s -> %s; preserving app size",
                    previous_dpi, current_dpi)
                self._dynamic_scale_in_progress = True
                try:
                    self._restore_dpi_independent_window_size(current_dpi)
                    self.root.after(
                        120, self._restore_dpi_independent_window_size,
                        current_dpi)
                finally:
                    self._dynamic_scale_in_progress = False
                return
            if not scale_changed:
                # A normal user move (same monitor/DPI) becomes the next stable
                # position.  This runs only after the DPI-only branch above, so
                # Windows' suggested WM_DPICHANGED position is never accepted.
                stable_rect = win32gui.GetWindowRect(hwnd)
                self._dpi_independent_outer_position = (
                    stable_rect[0], stable_rect[1])
                return

            old_scale = float(scaling_factor)
            refresh_ui_scaling(monitor["height"], monitor["work_height"])
            new_scale = float(scaling_factor)
            content_scale_changed = abs(new_scale - old_scale) >= 0.0001

            self._dynamic_scale_in_progress = True
            if content_scale_changed:
                logger.info(
                    "Display change detected: %sp work area %sp; "
                    "UI scale %.4f -> %.4f",
                    monitor["height"], monitor["work_height"],
                    old_scale, new_scale)
                self._rescale_widget_tree(old_scale, new_scale)
                self._refresh_resolution_scaled_images()
            else:
                logger.info(
                    "Monitor work area changed without content scaling: %s",
                    signature)

            if content_scale_changed:
                self.force_refresh_player_slots()
            self.root.update_idletasks()
            formula_width = int(
                BASE_WINDOW_WIDTH * window_resolution_ratio
                * _normalized_user_ui_scale())
            required_width = self._measure_required_client_width()
            width = max(formula_width, required_width)
            desired_height = int(BASE_WINDOW_HEIGHT * window_resolution_ratio)

            # Tk may defer root.geometry() until after this callback returns, so
            # synchronously resize the native top-level HWND as well.  The window
            # procedure deliberately does not override WM_WINDOWPOSCHANGING; doing
            # so would lock the window to its previous display's outer dimensions.
            outer_rect = win32gui.GetWindowRect(int(hwnd))
            fitted = _fit_window_to_work_area(
                monitor, width, desired_height, hwnd=hwnd,
                x=outer_rect[0], y=outer_rect[1])
            width = fitted["client_width"]
            height = fitted["client_height"]
            target_outer_width = fitted["outer_width"]
            target_outer_height = fitted["outer_height"]
            self.root.minsize(width, height)
            self.root.geometry(
                f"{width}x{height}+{fitted['x']}+{fitted['y']}")
            win32gui.SetWindowPos(
                int(hwnd), 0,
                fitted["x"], fitted["y"],
                target_outer_width, target_outer_height,
                win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            self.root.configure(
                padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
            self.root.update_idletasks()

            applied_rect = win32gui.GetWindowRect(int(hwnd))
            applied_width = applied_rect[2] - applied_rect[0]
            applied_height = applied_rect[3] - applied_rect[1]
            if (applied_width != target_outer_width
                    or applied_height != target_outer_height):
                # MoveWindow is a deliberately independent fallback for window
                # managers/Tk builds that coalesce the preceding SetWindowPos.
                win32gui.MoveWindow(
                    int(hwnd), fitted["x"], fitted["y"],
                    target_outer_width, target_outer_height, True)
                self.root.update_idletasks()
                applied_rect = win32gui.GetWindowRect(int(hwnd))
                applied_width = applied_rect[2] - applied_rect[0]
                applied_height = applied_rect[3] - applied_rect[1]
            logger.info(
                "Dynamic window resize: client=%dx%d outer_target=%dx%d "
                "outer_applied=%dx%d state=%s",
                width, height, target_outer_width, target_outer_height,
                applied_width, applied_height, self.root.state())
            self._dpi_independent_client_size = (width, height)
            self._dpi_independent_outer_size = (
                applied_width, applied_height)
            self._dpi_independent_outer_position = (
                applied_rect[0], applied_rect[1])
            self._ui_window_dpi = current_dpi

            self.content_canvas.itemconfigure(
                self._scroll_content_window,
                width=max(self.content_canvas.winfo_width(),
                          self._measure_scroll_content_width()))
            self.root.after_idle(self._update_content_scrollregion)
            self.root.after(
                0, self._commit_dynamic_window_size,
                monitor["handle"], width, height,
                target_outer_width, target_outer_height)
        except Exception:
            logger.exception("Failed to apply dynamic monitor UI scaling")
        finally:
            self._dynamic_scale_in_progress = False


    def on_configure(self, event):
        if event.widget == self.root:
            try:
                if self.root.state() == 'normal':
                    w = self.root.winfo_width()
                    h = self.root.winfo_height()
                    rx = self.root.winfo_x()
                    ry = self.root.winfo_y()
                    if w > 100 and h > 100:
                        self.last_width = w
                        self.last_height = h
                        self.last_x = rx
                        self.last_y = ry
            except Exception:
                pass
            # Keep the Ko-fi popup glued under its button as the window moves.
            if getattr(self, "_kofi_visible", False):
                try:
                    self._reposition_kofi_window()
                except Exception:
                    pass
            if not getattr(self, "_dynamic_scale_in_progress", False):
                self._queue_monitor_scale_check(120)

    def init_compensation_panel(self, parent=None):
        parent = parent or self.root
        panel_bg = parent.cget("bg") if parent is not self.root else background_color
        self.comp_frame = tk.LabelFrame(parent, text=" Gyro Pass-Through ", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")), padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        if parent is self.root:
            self.comp_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(5 * scaling_factor))
        
        tk.Label(self.comp_frame, text="9-axis Assist:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=0, padx=int(5 * scaling_factor), sticky="e")
        self.stabilized_gyro_switch = ToggleSwitch(self.comp_frame, labels=["ON", "OFF"], values=[True, False], initial_value=getattr(CONFIG, "gyro_passthrough_9axis_enabled", False), command=self.update_stabilized_gyro_setting, bg_color=panel_bg)
        self.stabilized_gyro_switch.grid(row=0, column=1, columnspan=2, padx=int(5 * scaling_factor), sticky="w")
        tk.Label(self.comp_frame, text="Horizon Lock:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        self.steam_roll_comp_switch = ToggleSwitch(self.comp_frame, labels=["ON", "OFF"], values=[True, False], initial_value=getattr(CONFIG, "steam_roll_compensation", False), command=self.update_steam_roll_comp_setting, bg_color=panel_bg)
        self.steam_roll_comp_switch.grid(row=0, column=4, columnspan=2, padx=int(5 * scaling_factor), sticky="w")

        tk.Label(self.comp_frame, text="Deadzone:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=6, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        self.deadzone_scale = tk.Scale(
            self.comp_frame,
            from_=0.0,
            to=100.0,
            resolution=0.5,
            orient=tk.HORIZONTAL,
            length=int(120 * scaling_factor),
            bg=panel_bg,
            fg=text_color,
            troughcolor=button_gray,
            activebackground=highlight_color,
            highlightthickness=0,
            bd=0,
            sliderrelief=tk.FLAT,
            sliderlength=int(15 * scaling_factor),
            width=int(15 * scaling_factor),
            font=scale_font(("Arial", 11, "bold")),
            command=self.update_virtual_gyro_soft_deadzone_setting
        )
        self.deadzone_scale.set(getattr(CONFIG, "virtual_gyro_soft_deadzone", 0.0))
        self.deadzone_scale.grid(row=0, column=7, columnspan=2, padx=int(5 * scaling_factor), sticky="w")

        tk.Label(self.comp_frame, text="Mode:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=1, column=0, padx=int(5 * scaling_factor), pady=(int(5 * scaling_factor), 0), sticky="e")
        self.passthrough_mode_switch = ToggleSwitch(self.comp_frame, labels=["Default", "Cemuhook"], values=["Default", "Cemuhook"], 
initial_value=getattr(CONFIG, "gyro_passthrough_mode", "Default"), command=self.update_passthrough_mode, 
bg_color=panel_bg, widths=[8, 10])
        self.passthrough_mode_switch.grid(row=1, column=1, columnspan=2, padx=int(5 * scaling_factor), pady=(int(5 * scaling_factor), 0), sticky="w")

        self.sens_label = tk.Label(self.comp_frame, text="Sensitivity:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.cemuhook_sens_scale = tk.Scale(
            self.comp_frame,
            from_=1,
            to=5,
            resolution=1,
            orient=tk.HORIZONTAL,
            length=int(120 * scaling_factor),
            bg=panel_bg,
            fg=text_color,
            troughcolor=button_gray,
            activebackground=highlight_color,
            highlightthickness=0,
            bd=0,
            sliderrelief=tk.FLAT,
            sliderlength=int(15 * scaling_factor),
            width=int(15 * scaling_factor),
            font=scale_font(("Arial", 11, "bold")),
            command=self.update_cemuhook_sensitivity
        )
        self.cemuhook_sens_scale.set(getattr(CONFIG, "cemuhook_sensitivity", 1))
        
        self.update_sens_visibility(getattr(CONFIG, "gyro_passthrough_mode", "Default"))

        if getattr(CONFIG, "gyro_passthrough_mode", "Default") == "Cemuhook":
            cemuhook_server.start()

    def update_sens_visibility(self, mode):
        if mode == "Cemuhook":
            self.sens_label.grid(row=1, column=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(5 * scaling_factor), 0), sticky="e")
            self.cemuhook_sens_scale.grid(row=1, column=4, columnspan=2, padx=int(5 * scaling_factor), pady=(int(5 * scaling_factor), 0), sticky="w")
        else:
            self.sens_label.grid_forget()
            self.cemuhook_sens_scale.grid_forget()

    def update_passthrough_mode(self, mode):
        CONFIG.gyro_passthrough_mode = mode
        CONFIG.save_config()
        if mode == "Cemuhook":
            cemuhook_server.start()
        else:
            cemuhook_server.stop()
        self.update_sens_visibility(mode)
        logger.info(f"Gyro Passthrough Mode updated to {mode}")

    def update_cemuhook_sensitivity(self, val):
        val = int(float(val))
        CONFIG.cemuhook_sensitivity = val
        CONFIG.save_config()
        logger.info(f"Cemuhook Sensitivity updated to {val}")

    def init_djg_panel(self, parent=None):
        parent = parent or self.root
        panel_bg = parent.cget("bg") if parent is not self.root else background_color
        self.djg_frame = tk.LabelFrame(parent, text=" Dual Joy-con Gyro (DJG) ", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")), padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        if parent is self.root:
            self.djg_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(5 * scaling_factor))
        
        tk.Label(self.djg_frame, text="DJG:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=0, padx=int(5 * scaling_factor), sticky="e")
        self.djg_enabled_switch = ToggleSwitch(self.djg_frame, labels=["ON", "OFF"], values=[True, False], initial_value=getattr(CONFIG, "djg_enabled", False), command=self.update_djg_enabled_setting, bg_color=panel_bg)
        self.djg_enabled_switch.grid(row=0, column=1, columnspan=2, padx=int(5 * scaling_factor), sticky="w")
        
        self.djg_dominant_label = tk.Label(self.djg_frame, text="Dominant Side:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.djg_dominant_label.grid(row=0, column=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        djg_dominant = getattr(CONFIG, "djg_dominant_side", "Right")
        self.djg_dominant_switch = ToggleSwitch(
            self.djg_frame, labels=["Left", "Right"], values=["Left", "Right"],
            initial_value=djg_dominant if djg_dominant in ("Left", "Right") else "Right",
            command=self.update_djg_dominant_setting, bg_color=panel_bg)
        self.djg_dominant_switch.grid(row=0, column=4, columnspan=2, padx=int(5 * scaling_factor), sticky="w")
        self.djg_dominant_var = tk.StringVar(value=djg_dominant)
        self.djg_dominant_combo = ttk.Combobox(
            self.djg_frame, textvariable=self.djg_dominant_var,
            values=["Left", "Right", "None"], state="readonly",
            font=scale_font(("Arial", 11, "bold")), width=6, justify="center")
        self.djg_dominant_combo.grid(row=0, column=4, columnspan=2, padx=int(5 * scaling_factor), sticky="w")
        self.djg_dominant_combo.bind(
            "<<ComboboxSelected>>",
            lambda e: self.update_djg_dominant_setting(self.djg_dominant_var.get()))
        
        tk.Label(self.djg_frame, text="Mode:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=6, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        
        self.djg_mode_var = tk.StringVar(value=getattr(CONFIG, "djg_mode", "Single Side Toggle"))
        djg_modes = ["Switch Dominant Side", "Switch Gyro Side", "Single Side Toggle"]
        
        # Calculate max width for dropdown
        max_mode_len = max(len(m) for m in djg_modes)
        
        self.djg_mode_combo = ttk.Combobox(self.djg_frame, textvariable=self.djg_mode_var, values=djg_modes, state="readonly", font=scale_font(("Arial", 11, "bold")), width=max_mode_len, justify="center")
        self.djg_mode_combo.grid(row=0, column=7, padx=int(5 * scaling_factor), sticky="w")
        self.djg_mode_combo.bind("<<ComboboxSelected>>", lambda e: self.update_djg_mode_setting(self.djg_mode_var.get()))

        self.djg_activation_label = tk.Label(self.djg_frame, text="Activation:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.djg_activation_label.grid(row=0, column=8, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        self.djg_activation_switch = ToggleSwitch(self.djg_frame, labels=["Hold", "Toggle"], values=["Hold", "Toggle"], initial_value=getattr(CONFIG, "djg_activation", "Toggle"), command=self.update_djg_activation_setting, bg_color=panel_bg)
        self.djg_activation_switch.grid(row=0, column=9, columnspan=2, padx=int(5 * scaling_factor), sticky="w")

        self._apply_djg_mode_ui_state()
        self._update_djg_panel_visibility()

    def _apply_djg_mode_ui_state(self):
        if not hasattr(self, 'djg_mode_var'):
            return
        single_side_toggle = self.djg_mode_var.get() == "Single Side Toggle"
        dominant_combo = getattr(self, "djg_dominant_combo", None)
        dominant_switch = getattr(self, "djg_dominant_switch", None)
        if dominant_combo is not None:
            if single_side_toggle:
                dominant_combo.grid()
            else:
                dominant_combo.grid_remove()
        if dominant_switch is not None:
            if single_side_toggle:
                dominant_switch.grid_remove()
            else:
                dominant_switch.grid()
        if getattr(self, "root", None) is not None:
            self._queue_width_reconcile(0)

    def _update_djg_panel_visibility(self):
        if not hasattr(self, 'djg_frame'):
            return
        self._apply_djg_mode_ui_state()
        if hasattr(self, "settings_active_tab"):
            self.show_settings_tab(self.settings_active_tab)
        elif getattr(CONFIG, 'simulation_mode', '') == "Switch1":
            self.djg_frame.pack_forget()
        elif not self.djg_frame.winfo_ismapped():
            self.djg_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(5 * scaling_factor))
        try:
            self.root.update_idletasks()
        except Exception:
            pass

    def update_djg_activation_setting(self, val):
        CONFIG.djg_activation = val
        CONFIG.save_config()
        logger.info(f"DJG Activation: {val}")

    def update_djg_mode_setting(self, val):
        legacy_direct_merge = val == "Direct Merge"
        if legacy_direct_merge:
            # The config setter performs the atomic legacy migration so None is
            # not rejected against the previously selected non-Single mode.
            CONFIG.djg_mode = "Direct Merge"
            val = CONFIG.djg_mode
            if hasattr(self, "djg_dominant_var"):
                self.djg_dominant_var.set(CONFIG.djg_dominant_side)
        elif val != "Single Side Toggle" and getattr(CONFIG, "djg_dominant_side", "Right") == "None":
            CONFIG.djg_dominant_side = "Right"
            if hasattr(self, "djg_dominant_var"):
                self.djg_dominant_var.set("Right")
            if hasattr(self, "djg_dominant_switch"):
                self.djg_dominant_switch.set_value("Right")
        if not legacy_direct_merge:
            CONFIG.djg_mode = val
        CONFIG.save_config()
        logger.info(f"DJG Mode: {val}")
        if hasattr(self, "djg_mode_var"):
            self.djg_mode_var.set(val)
        self._apply_djg_mode_ui_state()
        self.force_refresh_player_slots()


    def update_djg_enabled_setting(self, val):
        CONFIG.djg_enabled = val
        CONFIG.save_config()
        logger.info(f"DJG Enabled: {val}")
        if not val:
            for vc in VIRTUAL_CONTROLLERS:
                if vc:
                    side = getattr(CONFIG, "djg_dominant_side", "Right")
                    vc.active_gyro_side = side if side in ("Left", "Right") else "Right"
        self.force_refresh_player_slots()

    def update_djg_dominant_setting(self, val):
        if val not in ("Left", "Right", "None"):
            val = "Right"
        if val == "None" and getattr(CONFIG, "djg_mode", "Single Side Toggle") != "Single Side Toggle":
            val = "Right"
        if hasattr(self, "djg_dominant_var"):
            self.djg_dominant_var.set(val)
        if val in ("Left", "Right") and hasattr(self, "djg_dominant_switch"):
            self.djg_dominant_switch.set_value(val)
        CONFIG.djg_dominant_side = val
        CONFIG.save_config()
        logger.info(f"DJG Dominant Side: {val}")
        if not getattr(CONFIG, "djg_enabled", False):
            for vc in VIRTUAL_CONTROLLERS:
                if vc:
                    vc.active_gyro_side = val if val in ("Left", "Right") else "Right"
        else:
            mode = getattr(CONFIG, "djg_mode", "Single Side Toggle")
            if mode == "Switch Dominant Side":
                for vc in VIRTUAL_CONTROLLERS:
                    if vc:
                        vc.djg_left_active = True
                        vc.djg_right_active = True
            elif mode == "Switch Gyro Side":
                for vc in VIRTUAL_CONTROLLERS:
                    if vc:
                        vc.active_gyro_side = val
        self.force_refresh_player_slots()


    def init_gyro_settings_panel(self, parent=None):
        parent = parent or self.root
        panel_bg = parent.cget("bg") if parent is not self.root else background_color
        self.gyro_frame = tk.LabelFrame(parent, text=" In-app Gyro Mode ", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")), padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        if parent is self.root:
            self.gyro_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(5 * scaling_factor))

        # ---- Shared calibration controls ----
        gyro_calib_row = tk.Frame(self.gyro_frame, bg=panel_bg)
        self.calib_frame = tk.Frame(gyro_calib_row, bg=panel_bg)
        self.calib_frame.pack(side=tk.LEFT)
        self.calib_button_frame = tk.Frame(self.calib_frame, bg=button_gray)
        self.calib_button_frame.pack(side=tk.LEFT)
        self.calibrate_btn = tk.Button(self.calib_button_frame, text="Calibrate Gyro", command=self.on_calibrate_clicked, bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")))
        self.calibrate_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        self.calib_hint_label = tk.Label(self.calib_frame, text="Keep controller stationary\nbefore calibrating.", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")), justify=tk.LEFT)
        self.calib_hint_label.pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(2 * scaling_factor)), pady=int(2 * scaling_factor))

        mag_hint_frame = tk.Frame(self.gyro_frame, bg=panel_bg)

        l1 = tk.Frame(mag_hint_frame, bg=panel_bg)
        l1.pack(side=tk.TOP, anchor="w")
        tk.Label(l1, text="Calibrate Mag (Mag Cal): Move controller in a", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT)

        l2 = tk.Frame(mag_hint_frame, bg=panel_bg)
        l2.pack(side=tk.TOP, anchor="w")

        lnk = tk.Label(l2, text="'figure 8'", bg=panel_bg, fg=highlight_color, font=scale_font(("Arial", 11, "bold", "underline")), cursor="hand2")
        lnk.pack(side=tk.LEFT)
        lnk.bind("<Button-1>", lambda e: (logger.info(f"Opening YouTube link via webbrowser..."), webbrowser.open("https://youtu.be/J_cZnPcW-Yw?si=ID2vdzURiOph8x77&t=6")))

        tk.Label(l2, text=" pattern during calibration.", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT)

        # ---- Row 1: Gyro Control + Sensitivity + Calibrate Gyro ----
        tk.Label(self.gyro_frame, text="Gyro Control:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=1, column=0, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="e")
        initial_gyro_control = "Steering" if getattr(CONFIG, "gyro_mode", "World") == "Roll" else getattr(CONFIG, "gyro_control_mode", "Mouse")
        self.gyro_control_switch = ToggleSwitch(self.gyro_frame, labels=["Mouse", "R Joystick", "Steering"], values=["Mouse", "R Joystick", "Steering"], initial_value=initial_gyro_control, command=self.update_gyro_control_mode, bg_color=panel_bg)
        self.gyro_control_switch.grid(row=1, column=1, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")
        tk.Label(self.gyro_frame, text="Sensitivity:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=1, column=2, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="e")
        self.sens_scale = tk.Scale(self.gyro_frame, from_=1, to=10, resolution=0.2, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=panel_bg, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=self.on_gyro_setting_changed)
        self.sens_scale.set(self._current_gyro_control_sensitivity())
        self.sens_scale.grid(row=1, column=3, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")
        gyro_calib_row.grid(row=1, column=4, columnspan=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="w")

        # ---- Row 2: Mode + Deadzone + Mag Cal hint ----
        tk.Label(self.gyro_frame, text="Mode:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=2, column=0, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="e")
        self.gyro_mode_switch = ToggleSwitch(self.gyro_frame, labels=["9-Axis", "6-Axis"], values=["World", "Yaw"], initial_value=(CONFIG.gyro_mode if CONFIG.gyro_mode in ("World", "Yaw") else "World"), command=self.update_mode_setting, bg_color=panel_bg)
        self.gyro_mode_switch.grid(row=2, column=1, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")
        tk.Label(self.gyro_frame, text="Deadzone:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=2, column=2, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="e")
        mag_hint_frame.grid(row=2, column=4, columnspan=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="w")

        # ---- Row 3: Mode Shift + Stick Assist ----
        tk.Label(self.gyro_frame, text="Mode Shift:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=3, column=0, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="e")
        self.mode_shift_switch = ToggleSwitch(self.gyro_frame, labels=["On", "Off"], values=[True, False], initial_value=CONFIG.mode_shift_enabled, command=self.update_mode_shift_setting, bg_color=panel_bg)
        self.mode_shift_switch.grid(row=3, column=1, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")

        self.in_app_deadzone_scale = tk.Scale(
            self.gyro_frame,
            from_=0.0,
            to=100.0,
            resolution=0.5,
            orient=tk.HORIZONTAL,
            length=int(120 * scaling_factor),
            bg=panel_bg,
            fg=text_color,
            troughcolor=button_gray,
            activebackground=highlight_color,
            highlightthickness=0,
            bd=0,
            sliderrelief=tk.FLAT,
            sliderlength=int(15 * scaling_factor),
            width=int(15 * scaling_factor),
            font=scale_font(("Arial", 11, "bold")),
            command=self.update_in_app_gyro_soft_deadzone_setting
        )
        self.in_app_deadzone_scale.set(getattr(CONFIG, "in_app_gyro_soft_deadzone", 0.0))
        self.in_app_deadzone_scale.grid(row=2, column=3, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")

        self.stick_assist_label = tk.Label(self.gyro_frame, text="Stick Assist:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.stick_assist_label.grid(row=3, column=2, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="e")
        self.stick_scale = tk.Scale(self.gyro_frame, from_=0, to=10, resolution=0.2, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=panel_bg, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=self.on_gyro_setting_changed)
        self.stick_scale.set(getattr(CONFIG, "stick_mouse_sensitivity", 5.0))
        self.stick_scale.grid(row=3, column=3, padx=int(5 * scaling_factor), pady=(int(10 * scaling_factor), 0), sticky="w")

        # ---- Row 3 (right, below the Mag Cal hint): Always Active ----
        # On = one extra In-app Gyro Tap trigger in the shared trigger pool; pressing On
        # also opens the In-app Gyro settings popup (Deadzone / Dampening) for it.
        always_active_frame = tk.Frame(self.gyro_frame, bg=panel_bg)
        tk.Label(always_active_frame, text="Always Active:", bg=panel_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(0, int(5 * scaling_factor)))
        self.gyro_always_active_switch = ToggleSwitch(always_active_frame, labels=["On", "Off"], values=[True, False], initial_value=bool(getattr(CONFIG, "gyro_always_active", False)), command=self.update_gyro_always_active_setting, bg_color=panel_bg)
        self.gyro_always_active_switch.pack(side=tk.LEFT)
        # Pressing On must always open the popup (and re-assert On), even when On is
        # already selected, so route the On button around ToggleSwitch's same-value guard.
        self.gyro_always_active_on_btn = self.gyro_always_active_switch.buttons[0][0]
        self.gyro_always_active_on_btn.config(command=self.on_gyro_always_active_on_clicked)
        always_active_frame.grid(row=3, column=4, columnspan=3, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), pady=(int(10 * scaling_factor), 0), sticky="w")

        self._update_gyro_control_visibility(initial_gyro_control)


    def init_auto_disconnect_panel(self):
        parent = getattr(self, "scroll_content_frame", self.root)
        self.auto_disconnect_frame = tk.LabelFrame(parent, text=" Auto Disconnect ", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold")), padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        self.auto_disconnect_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(5 * scaling_factor))
        
        tk.Label(self.auto_disconnect_frame, text="Auto Disconnect:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=0, padx=int(5 * scaling_factor), sticky="e")
        self.auto_disconnect_switch = ToggleSwitch(self.auto_disconnect_frame, labels=["OFF", "Inactive", "Absolute"], values=["OFF", "Inactive", "Absolute"], initial_value=getattr(CONFIG, "auto_disconnect_mode", "OFF"), command=self.update_auto_disconnect_mode, bg_color=background_color)
        self.auto_disconnect_switch.grid(row=0, column=1, padx=int(5 * scaling_factor), sticky="w")
        
        tk.Label(self.auto_disconnect_frame, text="Disconnect after:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=2, padx=(int(20 * scaling_factor), int(5 * scaling_factor)), sticky="e")
        
        # Validation to only allow digits in time entries
        def validate_numeric(char):
            return char.isdigit() or char == ""
        vcmd = (self.root.register(validate_numeric), '%S')
        
        # Day Entry
        self.day_entry = tk.Entry(self.auto_disconnect_frame, width=4, bg=button_gray, fg=text_color, insertbackground=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")), justify=tk.CENTER, validate="key", validatecommand=vcmd)
        self.day_entry.insert(0, str(getattr(CONFIG, "auto_disconnect_days", 0)))
        self.day_entry.grid(row=0, column=3, padx=int(2 * scaling_factor))
        self.day_entry.is_time_entry = True
        tk.Label(self.auto_disconnect_frame, text="Day", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=4, padx=(0, int(10 * scaling_factor)), sticky="w")
        
        # Hour Entry
        self.hour_entry = tk.Entry(self.auto_disconnect_frame, width=4, bg=button_gray, fg=text_color, insertbackground=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")), justify=tk.CENTER, validate="key", validatecommand=vcmd)
        self.hour_entry.insert(0, str(getattr(CONFIG, "auto_disconnect_hours", 0)))
        self.hour_entry.grid(row=0, column=5, padx=int(2 * scaling_factor))
        self.hour_entry.is_time_entry = True
        tk.Label(self.auto_disconnect_frame, text="Hour", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=6, padx=(0, int(10 * scaling_factor)), sticky="w")
        
        # Minute Entry
        self.minute_entry = tk.Entry(self.auto_disconnect_frame, width=4, bg=button_gray, fg=text_color, insertbackground=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")), justify=tk.CENTER, validate="key", validatecommand=vcmd)
        self.minute_entry.insert(0, str(getattr(CONFIG, "auto_disconnect_minutes", 0)))
        self.minute_entry.grid(row=0, column=7, padx=int(2 * scaling_factor))
        self.minute_entry.is_time_entry = True
        tk.Label(self.auto_disconnect_frame, text="Minute", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).grid(row=0, column=8, padx=(0, int(10 * scaling_factor)), sticky="w")
        
        # Bind events
        self.day_entry.bind("<KeyRelease>", self.on_auto_disconnect_time_changed)
        self.hour_entry.bind("<KeyRelease>", self.on_auto_disconnect_time_changed)
        self.minute_entry.bind("<KeyRelease>", self.on_auto_disconnect_time_changed)

    def update_auto_disconnect_mode(self, val):
        CONFIG.auto_disconnect_mode = val
        CONFIG.save_config()

    def on_auto_disconnect_time_changed(self, event=None):
        try:
            days_str = self.day_entry.get()
            hours_str = self.hour_entry.get()
            minutes_str = self.minute_entry.get()
            
            days = int(days_str) if days_str else 0
            hours = int(hours_str) if hours_str else 0
            minutes = int(minutes_str) if minutes_str else 0
            
            CONFIG.auto_disconnect_days = days
            CONFIG.auto_disconnect_hours = hours
            CONFIG.auto_disconnect_minutes = minutes
            CONFIG.save_config()
        except Exception as e:
            logger.error(f"Failed to save auto disconnect settings: {e}")

    def on_rumble_delay_changed(self, event=None):
        val_str = getattr(self, "rumble_delay_entry", tk.Entry(self.root)).get().strip()
        if not val_str:
            val = 0
        else:
            try:
                val = int(val_str)
            except ValueError:
                val = 0
        CONFIG.rumble_delay_ms = val
        CONFIG.save_config()

    def update_mode_setting(self, val):
        CONFIG.gyro_mode = val
        self.on_gyro_setting_changed()

    def update_stabilized_gyro_setting(self, val):
        # Pass-through only: ON selects the quality-gated V2 9-axis estimator;
        # OFF selects the independent pure V2 6-axis estimator.
        CONFIG.gyro_passthrough_9axis_enabled = val
        CONFIG._bump_settings_generation()
        CONFIG.save_config()
        logger.info(f"Pass-through V2 9-axis Assist: {val}")

    def update_steam_roll_comp_setting(self, val):
        # Drives V2 Horizon while V2 is active, Legacy Horizon Lock otherwise.
        CONFIG.steam_roll_compensation = val
        CONFIG._bump_settings_generation()
        CONFIG.save_config()
        logger.info(f"Horizon Lock: {val}")

    def update_virtual_gyro_soft_deadzone_setting(self, val):
        val = float(val)
        CONFIG.virtual_gyro_soft_deadzone = val
        CONFIG.save_config()
        logger.info(f"Gyro Pass-Through Deadzone: {val}")

    def update_in_app_gyro_soft_deadzone_setting(self, val):
        val = float(val)
        CONFIG.in_app_gyro_soft_deadzone = val
        CONFIG.save_config()
        logger.info(f"In-app Gyro Deadzone: {val}")

    def update_mouse_setting(self, val):
        CONFIG.mouse_config.enabled = val
        try:
            with open(CONFIG.config_file_path, 'r', encoding='utf-8') as f: data = yaml.load(f, Loader=_YamlLoader) or {}
            if 'mouse' not in data: data['mouse'] = {}
            data['mouse']['enabled'] = val
            with open(CONFIG.config_file_path, 'w', encoding='utf-8') as f: yaml.dump(data, f, Dumper=_YamlDumper, default_flow_style=False)
        except Exception as e: logger.error(f"Failed to save mouse settings: {e}")

    def update_act_setting(self, val):
        CONFIG.gyro_activation_mode = val
        self.on_gyro_setting_changed()

    def update_gyro_always_active_setting(self, val):
        """Always Active On/Off. Every selection sets the shared In-app Gyro trigger
        pool to that state (like a Tap trigger); physical In-app Gyro buttons can still
        flip the pool afterwards."""
        val = bool(val)
        CONFIG.gyro_always_active = val
        CONFIG.save_config()
        logger.info(f"Gyro Always Active: {'On' if val else 'Off'}")
        if hasattr(self, "gyro_always_active_switch"):
            self.gyro_always_active_switch.set_value(val)
        if not val:
            anchor = getattr(self, "gyro_always_active_on_btn", None)
            if anchor is not None and getattr(self, "in_app_gyro_popup_anchor", None) is anchor:
                self.close_in_app_gyro_popup()

    def on_gyro_always_active_on_clicked(self):
        self.update_gyro_always_active_setting(True)
        anchor = getattr(self, "gyro_always_active_on_btn", None)
        if anchor is None:
            return
        try:
            self.open_gyro_always_active_settings(anchor)
        except Exception:
            logger.exception("Failed to open the Always Active In-app Gyro popup")

    def open_gyro_always_active_settings(self, anchor_widget):
        """Open the existing In-app Gyro settings popup for Always Active.

        Reuses the popup builder through a hidden bridge mapping widget (same approach
        as the Joy-con IR sensor). Settings are stored under
        gyro_always_active_in_app_gyro_* mapping keys, which the controller path reads
        when Always Active is the In-app Gyro trigger source."""
        existing = getattr(self, "in_app_gyro_popup", None)
        if (existing is not None and existing.winfo_exists()
                and getattr(self, "in_app_gyro_popup_anchor", None) is anchor_widget):
            self.close_in_app_gyro_popup()
            return

        self.close_in_app_gyro_popup()
        # Mark the pseudo key as a Tap In-app Gyro trigger so the bridge widget shows its
        # In-app Gyro button. Written directly (no Controller Mapping <-> Mode Shift
        # mirroring): it is not a physical button and never enters the mapping pre-pass.
        cat = CONFIG.get_current_category()
        CONFIG.button_remaps.setdefault(cat, {})[f"{GYRO_ALWAYS_ACTIVE_KEY}_mapping"] = f"Custom[Tap]:{IN_APP_GYRO_TOKEN}"

        self.root.update_idletasks()
        anchor_x = anchor_widget.winfo_rootx() - self.root.winfo_rootx()
        anchor_y = anchor_widget.winfo_rooty() - self.root.winfo_rooty()
        width = max(1, anchor_widget.winfo_width())
        height = max(1, anchor_widget.winfo_height())
        bridge = tk.Frame(self.root, bg=background_color, width=width, height=height)
        bridge.place(in_=self.root, x=anchor_x, y=anchor_y, width=width, height=height)
        try:
            bridge.lower()
        except Exception:
            pass
        # close_in_app_gyro_popup() already destroys this bridge attribute.
        self.joycon_ir_in_app_gyro_bridge = bridge
        self.joycon_ir_in_app_gyro_anchor = None

        self.create_mapping_widget(
            bridge,
            GYRO_ALWAYS_ACTIVE_KEY,
            "",
            None,
            compact=True,
            fixed_size=(width, height),
        )
        suffix = self._mapping_scope_suffix(None)
        attr_key = self._mapping_attr(GYRO_ALWAYS_ACTIVE_KEY, suffix)
        in_app_button = getattr(self, f"{attr_key}_in_app_gyro_btn", None)
        if in_app_button is not None and in_app_button.winfo_exists():
            in_app_button.invoke()
            popup = getattr(self, "in_app_gyro_popup", None)
            if popup is not None and popup.winfo_exists():
                self.in_app_gyro_popup_anchor = anchor_widget
                popup.in_app_visible_anchor = anchor_widget
                self._place_popup_within_root_bounds(
                    popup,
                    anchor_widget,
                    requested_size=getattr(popup, "in_app_full_requested_size", None),
                )
                popup.lift()

    def update_mode_shift_setting(self, val):
        # Stored per (profile, Gyro Control mode). Controls only whether In-app Gyro
        # auto-applies the Mode Shift Mapping; the mapping tab stays visible regardless.
        CONFIG.mode_shift_enabled = bool(val)
        # Turning Mode Shift On re-engages the In-app Gyro activation-button sync between
        # Controller Mapping and the Mode Shift Mapping store (Off leaves them independent).
        if val:
            CONFIG.sync_active_in_app_gyro_activation()
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()
        # The Joy-con IR Sensor 'function' is cross-synced by the toggle too; refresh
        # its buttons so both the base and Mode Shift labels reflect the new state.
        self.refresh_joycon_ir_sensor_buttons()

    def _current_gyro_control_sensitivity(self):
        if getattr(CONFIG, "gyro_control_mode", "Mouse") == "R Joystick":
            return getattr(CONFIG, "r_joystick_gyro_sensitivity", 5.0)
        return getattr(CONFIG, "gyro_sensitivity", 0.3)

    def _save_current_gyro_control_sensitivity(self):
        if not hasattr(self, 'sens_scale'):
            return
        if getattr(CONFIG, "gyro_control_mode", "Mouse") == "R Joystick":
            CONFIG.r_joystick_gyro_sensitivity = float(self.sens_scale.get())
        else:
            CONFIG.gyro_sensitivity = float(self.sens_scale.get())

    def update_gyro_control_mode(self, val):
        self._save_current_gyro_control_sensitivity()
        CONFIG.gyro_control_mode = val
        if val == "Steering":
            CONFIG.gyro_mode = "Roll"
        elif getattr(CONFIG, "gyro_mode", "World") == "Roll":
            CONFIG.gyro_mode = self.gyro_mode_switch.values[self.gyro_mode_switch.current_index] if hasattr(self, "gyro_mode_switch") else "World"
        if hasattr(self, 'sens_scale'):
            self._updating_gyro_control_sensitivity = True
            self.sens_scale.set(self._current_gyro_control_sensitivity())
            self._updating_gyro_control_sensitivity = False
        # Mode Shift is stored per (profile, Gyro Control mode): reload its state for the
        # newly selected mode so the toggle and the mapping tab reflect that mode.
        if hasattr(self, 'mode_shift_switch'):
            self.mode_shift_switch.set_value(CONFIG.mode_shift_enabled)
        self._update_gyro_control_visibility(val)
        # The active In-app Gyro store switches with the mode; re-sync its In-app Gyro
        # activation buttons with Controller Mapping, then refresh the mapping tab so it
        # shows the mappings (and synced In-app Gyro buttons) for the selected mode.
        CONFIG.sync_active_in_app_gyro_activation()
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()
        # The active In-app Gyro scope changed with the mode; refresh the IR buttons
        # so their labels reflect the reconciled function for the selected mode.
        self.refresh_joycon_ir_sensor_buttons()

    def _update_gyro_control_visibility(self, val):
        # Stick Assist only applies to gyro Mouse control; hide it for R Joystick/Steering.
        if not hasattr(self, 'stick_scale') or not hasattr(self, 'stick_assist_label'):
            return
        if val in ("R Joystick", "Steering"):
            self.stick_assist_label.grid_remove()
            self.stick_scale.grid_remove()
        else:
            self.stick_assist_label.grid()
            self.stick_scale.grid()
        self._update_in_app_gyro_mapping_tab_visibility()

    def _update_in_app_gyro_mapping_tab_visibility(self):
        # The Mode Shift Mapping tab is always visible. The Mode Shift On/Off toggle only
        # controls whether the mapping is applied at runtime (auto-applied on In-app Gyro
        # when On; otherwise applied only via the Mode Shift back button) -- it no longer
        # shows/hides this tab.
        widgets = getattr(self, "settings_tab_buttons", {}).get("in_app_gyro_mode_mapping")
        if not widgets:
            return
        btn, frame = widgets
        if not frame.winfo_ismapped():
            before_widgets = getattr(self, "settings_tab_buttons", {}).get("gyro_passthrough")
            pack_kwargs = {"side": tk.LEFT, "padx": (int(2 * scaling_factor), int(2 * scaling_factor))}
            if before_widgets:
                pack_kwargs["before"] = before_widgets[1]
            frame.pack(**pack_kwargs)

    def _sync_active_mode_shift_mapping_ui(self, save=False):
        try:
            CONFIG.sync_active_in_app_gyro_activation()
            if save:
                CONFIG.save_config()
        except Exception:
            logger.exception("Failed to sync active Mode Shift mapping state")

    def update_mouse_sensitivity(self, val):
        new_sens = float(val)
        CONFIG.mouse_config.sensitivity = new_sens
        try:
            with open(CONFIG.config_file_path, 'r', encoding='utf-8') as f: data = yaml.load(f, Loader=_YamlLoader) or {}
            if 'mouse' not in data: data['mouse'] = {}
            data['mouse']['sensitivity'] = new_sens
            with open(CONFIG.config_file_path, 'w', encoding='utf-8') as f: yaml.dump(data, f, Dumper=_YamlDumper, default_flow_style=False)
        except Exception as e: logger.error(f"Failed to save mouse sensitivity: {e}")

    def update_ir_activate_threshold(self, val):
        new_val = int(float(val))
        CONFIG.mouse_config.ir_activate_threshold = new_val
        try:
            with open(CONFIG.config_file_path, 'r', encoding='utf-8') as f: data = yaml.load(f, Loader=_YamlLoader) or {}
            if 'mouse' not in data: data['mouse'] = {}
            data['mouse']['ir_activate_threshold'] = new_val
            with open(CONFIG.config_file_path, 'w', encoding='utf-8') as f: yaml.dump(data, f, Dumper=_YamlDumper, default_flow_style=False)
        except Exception as e: logger.error(f"Failed to save IR activate threshold: {e}")

    def on_gyro_setting_changed(self, *args):
        if not hasattr(self, 'sens_scale') or not hasattr(self, 'stick_scale'):
            return
        if not getattr(self, '_updating_gyro_control_sensitivity', False):
            if getattr(CONFIG, "gyro_control_mode", "Mouse") == "R Joystick":
                CONFIG.r_joystick_gyro_sensitivity = float(self.sens_scale.get())
            else:
                CONFIG.gyro_sensitivity = float(self.sens_scale.get())
        CONFIG.stick_mouse_sensitivity = float(self.stick_scale.get())
        CONFIG.set_joystick_setting_scoped("l_joystick", "mouse_sensitivity", CONFIG.stick_mouse_sensitivity, "in_app_gyro_mode_mappings")
        CONFIG.set_joystick_setting_scoped("r_joystick", "mouse_sensitivity", CONFIG.stick_mouse_sensitivity, "in_app_gyro_mode_mappings")
        CONFIG.save_config()

    def on_calibrate_clicked(self):
        if not hasattr(self, 'current_controllers') or self.no_controllers: return
        
        self.calibrate_btn.config(state=tk.DISABLED, text="Starting in 3..", fg="#ffffff", disabledforeground="#ffffff")
        self.calib_button_frame.config(bg=highlight_color)
        self.calibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        
        self.root.after(1000, lambda: self.calibrate_btn.config(text="Starting in 2..", fg="#ffffff", disabledforeground="#ffffff"))
        self.root.after(2000, lambda: self.calibrate_btn.config(text="Starting in 1..", fg="#ffffff", disabledforeground="#ffffff"))
        
        def start_actual_calibration():
            for vc in self.current_controllers:
                if vc is not None: vc.start_calibration()
                
            self.calibrate_btn.config(text="Calibrating 5..", fg="#ffffff", disabledforeground="#ffffff")
            self.calib_button_frame.config(bg=highlight_color)
            self.calibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            
            self.root.after(1000, lambda: self.calibrate_btn.config(text="Calibrating 4..", fg="#ffffff", disabledforeground="#ffffff"))
            self.root.after(2000, lambda: self.calibrate_btn.config(text="Calibrating 3..", fg="#ffffff", disabledforeground="#ffffff"))
            self.root.after(3000, lambda: self.calibrate_btn.config(text="Calibrating 2..", fg="#ffffff", disabledforeground="#ffffff"))
            self.root.after(4000, lambda: self.calibrate_btn.config(text="Calibrating 1..", fg="#ffffff", disabledforeground="#ffffff"))
            
            self.root.after(5000, lambda: (
                self.calibrate_btn.config(state=tk.NORMAL, text="Calibration Done"), 
                self.calib_button_frame.config(bg=button_gray), 
                self.calibrate_btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            ))
            
        self.root.after(3000, start_actual_calibration)



    def _mapping_scope_suffix(self, mapping_scope=None):
        return "_in_app_gyro_mode" if mapping_scope == "in_app_gyro_mode_mappings" else ""

    def _mapping_attr(self, key, suffix):
        return f"{key}{suffix}"

    def start_custom_recording(self, key, entry, combo, custom_frame, mode_var, mapping_scope=None, prefix=None,
                               value_writer=None, empty_writer=None, complete_callback=None):
        entry.config(state="normal")
        entry.delete(0, tk.END)
        entry.insert(0, "Recording...")
        entry.config(state="readonly")
        entry.focus_set()
        
        pressed_keys = set()
        recorded_seq = []
        recording_cancelled = {"value": False}
        recording_bind_ids = {}
        restore_in_app_outside_click = {"value": False}
        restore_joystick_outside_click = {"value": False}
        self.recording_controllers = True
        self.recorded_controller_buttons = set()
        self.waiting_for_controller_release = True

        in_app_bind_id = getattr(self, "in_app_gyro_popup_bind_id", None)
        if in_app_bind_id:
            try:
                self.root.unbind("<ButtonPress>", in_app_bind_id)
            except tk.TclError:
                pass
            self.in_app_gyro_popup_bind_id = None
            restore_in_app_outside_click["value"] = True

        joystick_bind_id = getattr(self, "joystick_custom_popup_bind_id", None)
        if joystick_bind_id:
            try:
                self.root.unbind("<ButtonPress>", joystick_bind_id)
            except tk.TclError:
                pass
            self.joystick_custom_popup_bind_id = None
            restore_joystick_outside_click["value"] = True

        def unbind_recording_events():
            for sequence, bind_id in list(recording_bind_ids.items()):
                try:
                    self.root.unbind(sequence, bind_id)
                except tk.TclError:
                    pass
            recording_bind_ids.clear()

        def restore_popup_outside_clicks(delay_ms=100):
            if restore_joystick_outside_click["value"] and getattr(self, "joystick_custom_popup", None) is not None:
                self.root.after(delay_ms, self.bind_joystick_custom_popup_outside_click)
            if restore_in_app_outside_click["value"] and getattr(self, "in_app_gyro_popup", None) is not None:
                self.root.after(delay_ms, self.bind_in_app_gyro_popup_outside_click)

        def cancel_recording_without_commit():
            recording_cancelled["value"] = True
            pressed_keys.clear()
            recorded_seq.clear()
            self.recording_controllers = False
            self.recorded_controller_buttons = set()
            self.waiting_for_controller_release = False
            unbind_recording_events()
            if getattr(self, "_cancel_custom_recording_without_commit", None) is cancel_recording_without_commit:
                self._cancel_custom_recording_without_commit = None
            restore_popup_outside_clicks(delay_ms=0)

        self._cancel_custom_recording_without_commit = cancel_recording_without_commit

        def end_recording():
            if recording_cancelled["value"]:
                return
            self.recording_controllers = False
            unbind_recording_events()
            if getattr(self, "_cancel_custom_recording_without_commit", None) is cancel_recording_without_commit:
                self._cancel_custom_recording_without_commit = None
            raw_seq = recorded_seq
            
            normalized_seq = []
            for k in raw_seq:
                if k in ("VK_CONTROL", "VK_CONTROL_L", "VK_CONTROL_R", "VK_LCONTROL", "VK_RCONTROL"):
                    nk = "VK_CONTROL"
                elif k in ("VK_SHIFT", "VK_SHIFT_L", "VK_SHIFT_R", "VK_LSHIFT", "VK_RSHIFT"):
                    nk = "VK_SHIFT"
                elif k in ("VK_MENU", "VK_ALT", "VK_ALT_L", "VK_ALT_R", "VK_LMENU", "VK_RMENU"):
                    nk = "VK_MENU"
                elif k in ("VK_WIN", "VK_LWIN", "VK_RWIN", "VK_WIN_L", "VK_WIN_R"):
                    nk = "VK_LWIN"
                else:
                    nk = k
                if nk not in normalized_seq:
                    normalized_seq.append(nk)
            
            final_seq = normalized_seq

            def sync_joystick_direction(value):
                base_key, sep, direction = key.rpartition("_")
                if sep and base_key in ("l_joystick", "r_joystick") and direction in ("up", "down", "left", "right", "click"):
                    current = CONFIG.get_joystick_custom_scoped(base_key, mapping_scope)
                    current[direction] = value
                    CONFIG.set_joystick_custom_scoped(base_key, current, mapping_scope)
            
            if not final_seq:
                if empty_writer is not None:
                    empty_writer()
                else:
                    custom_frame.pack_forget()
                    combo.pack(side=tk.LEFT)
                    combo.set("Default")
                    CONFIG.set_mapping_setting_scoped(key, "Default", mapping_scope)
                    self._joycon_ir_live_save(key, "Default")
                    sync_joystick_direction("Default")
            else:
                mode = mode_var.get()
                val_content = "+".join(final_seq)
                if prefix:
                    val = f"Custom[{mode}]:{prefix}+{val_content}"
                else:
                    val = f"Custom[{mode}]:{val_content}"
                if value_writer is not None:
                    value_writer(val)
                else:
                    CONFIG.set_mapping_setting_scoped(key, val, mapping_scope)
                    self._joycon_ir_live_save(key, val)
                    sync_joystick_direction(val)
                entry.config(state="normal")
                entry.delete(0, tk.END)
                display_val = format_input_display(val_content)
                entry.insert(0, display_val)
                entry.config(state="readonly")
            if complete_callback is not None:
                complete_callback(None if not final_seq else val)
            else:
                self.on_setting_changed()
            restore_popup_outside_clicks(delay_ms=100)

        def check_release():
            if not pressed_keys and not getattr(self, 'controller_buttons_pressed', False):
                if not recorded_seq and not self.recorded_controller_buttons:
                    return
                end_recording()

        def on_key_press(e):
            vk = e.keysym.upper()
            pressed_keys.add(f"VK_{vk}")
            if f"VK_{vk}" not in recorded_seq:
                recorded_seq.append(f"VK_{vk}")
            return "break"

        def on_key_release(e):
            vk = e.keysym.upper()
            if f"VK_{vk}" in pressed_keys:
                pressed_keys.remove(f"VK_{vk}")
            check_release()
            return "break"

        def on_mouse_press(e):
            btn = f"MB_{e.num}"
            pressed_keys.add(btn)
            if btn not in recorded_seq:
                recorded_seq.append(btn)
            return "break"

        def on_mouse_release(e):
            btn = f"MB_{e.num}"
            if btn in pressed_keys:
                pressed_keys.remove(btn)
            check_release()
            return "break"

        def on_mouse_wheel(e):
            dir_str = "UP" if e.delta > 0 else "DOWN"
            if f"MW_{dir_str}" not in recorded_seq:
                recorded_seq.append(f"MW_{dir_str}")
            self.root.after(100, check_release)
            return "break"

        recording_bind_ids["<KeyPress>"] = self.root.bind("<KeyPress>", on_key_press, add="+")
        recording_bind_ids["<KeyRelease>"] = self.root.bind("<KeyRelease>", on_key_release, add="+")
        recording_bind_ids["<ButtonPress>"] = self.root.bind("<ButtonPress>", on_mouse_press, add="+")
        recording_bind_ids["<ButtonRelease>"] = self.root.bind("<ButtonRelease>", on_mouse_release, add="+")
        recording_bind_ids["<MouseWheel>"] = self.root.bind("<MouseWheel>", on_mouse_wheel, add="+")
        
        def on_focus_out(e):
            if e.widget == self.root and getattr(self, 'recording_controllers', False):
                try:
                    if self.root.focus_get():
                        return
                except: pass
                import ctypes
                import win32con
                vk_map = {}
                for name in dir(win32con):
                    if name.startswith("VK_"):
                        val = getattr(win32con, name)
                        if val not in vk_map:
                            vk_map[val] = name[3:]
                for vk in range(8, 255):
                    if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000:
                        if vk in vk_map:
                            if f"VK_{vk_map[vk]}" not in recorded_seq:
                                recorded_seq.append(f"VK_{vk_map[vk]}")
                        elif (65 <= vk <= 90) or (48 <= vk <= 57):
                            if f"VK_{chr(vk)}" not in recorded_seq:
                                recorded_seq.append(f"VK_{chr(vk)}")
                end_recording()
        recording_bind_ids["<FocusOut>"] = self.root.bind("<FocusOut>", on_focus_out, add="+")
        

        def poll_controller():
            if not getattr(self, 'recording_controllers', False):
                return
            from config import SWITCH_BUTTONS
            any_pressed = False
            reverse_map = {v: k for k, v in SWITCH_BUTTONS.items() if k not in ["Capture", "PS_C_Click", "PS_L_Click", "PS_R_Click"]}
            
            for vc in getattr(self, 'current_controllers', []):
                if vc is None: continue
                for c in vc.controllers:
                    raw = getattr(c, 'raw_buttons', 0)
                    if raw:
                        any_pressed = True
                        if not getattr(self, 'waiting_for_controller_release', False):
                            for bit, btn_name in reverse_map.items():
                                if raw & bit:
                                    self.recorded_controller_buttons.add(f"BTN_{btn_name}")
                                    if f"BTN_{btn_name}" not in recorded_seq:
                                        recorded_seq.append(f"BTN_{btn_name}")
            
            if getattr(self, 'waiting_for_controller_release', False):
                if not any_pressed:
                    self.waiting_for_controller_release = False
            else:
                self.controller_buttons_pressed = any_pressed
                if not any_pressed and self.recorded_controller_buttons and not pressed_keys:
                    end_recording()
                    return
            self.root.after(50, poll_controller)
            
        poll_controller()

    def create_mapping_widget(self, parent, key, label_text, mapping_scope=None, compact=False, fixed_size=None):
        suffix = self._mapping_scope_suffix(mapping_scope)
        attr_key = self._mapping_attr(key, suffix)
        is_in_app_simul = key.endswith("_in_app_gyro_simul")
        parent_bg = parent.cget("bg") if hasattr(parent, "cget") else background_color
        if label_text:
            tk.Label(parent, text=label_text, bg=parent_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(5 * scaling_factor), int(2 * scaling_factor)))
        container = tk.Frame(parent, bg=parent_bg)
        if fixed_size is not None:
            container.config(width=fixed_size[0], height=fixed_size[1])
            container.pack(side=tk.LEFT)
            container.pack_propagate(False)
        else:
            container.pack(side=tk.LEFT, padx=0 if compact else int(2 * scaling_factor))

        def pack_combo():
            if fixed_size is not None:
                combo.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            else:
                combo.pack(side=tk.LEFT, fill=tk.Y)

        def sync_joystick_direction(value):
            base_key, sep, direction = key.rpartition("_")
            if sep and base_key in ("l_joystick", "r_joystick") and direction in ("up", "down", "left", "right", "click"):
                current = CONFIG.get_joystick_custom_scoped(base_key, mapping_scope)
                current[direction] = value
                CONFIG.set_joystick_custom_scoped(base_key, current, mapping_scope)

        def set_mapping_value(value):
            """Write a Mapping value and mirror Joy-Con IR bridge controls live."""
            CONFIG.set_mapping_setting_scoped(key, value, mapping_scope)
            self._joycon_ir_live_save(key, value)
        
        combo = BackButtonSelector(
            container,
            self,
            font=scale_font(("Arial", 10 if fixed_size is not None else 11, "bold")),
            auto_fit=fixed_size is None,
            reset_value="None" if is_in_app_simul else "Default",
        )

        custom_frame = tk.Frame(container, bg=parent_bg)
        
        mode_var = tk.StringVar(value="Hold")
        def toggle_mode():
            new_mode = "Tap" if mode_var.get() == "Hold" else "Hold"
            mode_var.set(new_mode)
            mode_btn.config(text=new_mode)
            current_val = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
            mouse_click_mapping = parse_mouse_click_mapping(current_val)
            if mouse_click_mapping:
                option_token, _mode = mouse_click_mapping
                new_val = f"Custom[{new_mode}]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[option_token]}"
                set_mapping_value(new_val)
                sync_joystick_direction(new_val)
                self.on_setting_changed()
            elif isinstance(current_val, str) and current_val.startswith("Custom"):
                if current_val.startswith("Custom[Tap]:") or current_val.startswith("Custom[Hold]:"):
                    new_val = f"Custom[{new_mode}]:{current_val.split(':', 1)[1]}"
                else:
                    new_val = f"Custom[{new_mode}]:{current_val[7:]}"
                set_mapping_value(new_val)
                sync_joystick_direction(new_val)
                self.on_setting_changed()

        mode_btn = tk.Button(custom_frame, text="Hold", bg=button_gray, fg="white", font=scale_font(("Arial", 9, "bold")), bd=0, relief=tk.FLAT, command=toggle_mode, width=4)
        mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y)
        
        entry = RecordingEntry(custom_frame, normal_font=scale_font(("Arial", 11, "bold")), prefix_font=scale_font(("Arial", 8, "bold")), width=14 if is_in_app_simul else 11, bg=button_gray, fg="white")
        entry.pack(side=tk.LEFT, fill=tk.Y)
        # Hovering the (fixed-width, often clipped) recording shows its full content.
        Tooltip(entry, entry.get)
        
        entry.restart_custom_recording_fn = lambda: self.start_custom_recording(key, entry, combo, custom_frame, mode_var, mapping_scope)
        # Gyro Lock / Mode Shift are fixed tokens, not recorded inputs, so don't re-record on click.
        entry.bind("<Button-1>", lambda e: None if combo.get() in (GYRO_LOCK_LABEL, MODE_SHIFT_LABEL) else entry.restart_custom_recording_fn())
        
        in_app_gyro_btn = tk.Button(custom_frame, bg=button_gray, fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT, command=lambda: show_in_app_gyro_popup())
        mouse_click_btn = tk.Button(custom_frame, bg=button_gray, fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT)

        def select_mouse_click_popup_value(value):
            apply_back_button_selection(value)

        mouse_click_btn._mouse_click_token = "Default"
        mouse_click_btn.get = lambda: getattr(mouse_click_btn, "_mouse_click_token", "Default")
        mouse_click_btn.display_label = back_button_label
        mouse_click_btn.select_value = select_mouse_click_popup_value
        mouse_click_btn.config(command=lambda: self.open_back_button_popup(mouse_click_btn))

        def clear_mouse_click_state(reset_mode=False):
            mouse_click_btn._mouse_click_token = "Default"
            mouse_click_btn.pack_forget()
            if reset_mode:
                mode_var.set("Hold")
                mode_btn.config(text="Hold")

        def request_in_app_simul_reflow(force_base=False):
            if not is_in_app_simul:
                return
            popup_for_reflow = getattr(self, "in_app_gyro_popup", None)
            if popup_for_reflow is None:
                return
            if force_base:
                reflow_now = getattr(popup_for_reflow, "in_app_reflow_simultaneous_input", None)
                if callable(reflow_now):
                    try:
                        reflow_now(force_base=True)
                        return
                    except tk.TclError:
                        pass
            def do_reflow():
                try:
                    if popup_for_reflow.winfo_exists():
                        popup_for_reflow.event_generate("<<InAppGyroSimulReflow>>")
                except tk.TclError:
                    pass
            self.root.after_idle(do_reflow)

        def reset_custom_mapping_widgets(reset_mouse=False):
            if reset_mouse:
                mouse_click_btn._mouse_click_token = "Default"
            for widget in (mode_btn, entry, in_app_gyro_btn, mouse_click_btn, close_btn):
                try:
                    widget.pack_forget()
                except tk.TclError:
                    pass

        def render_custom_mapping(include_close=True):
            reset_custom_mapping_widgets(reset_mouse=True)
            mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y)
            entry.pack(side=tk.LEFT, fill=tk.Y)
            if include_close:
                close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)
            custom_frame.pack(side=tk.LEFT)
            request_in_app_simul_reflow()

        def render_action_button_mapping(button, include_close=True, expand_button=False):
            reset_custom_mapping_widgets(reset_mouse=(button is not mouse_click_btn))
            mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y)
            button.pack(side=tk.LEFT, fill=tk.BOTH if expand_button else tk.Y, expand=expand_button)
            if include_close:
                close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)
            custom_frame.pack(side=tk.LEFT)
            request_in_app_simul_reflow()

        def clear_in_app_gyro_settings():
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_simul", "None", None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_dampening_mode", "Off", None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_dampening_amount", 90, None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_dampening_effect_after_released_ms", 200, None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_deadzone_mode", [], None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_deadzone_amount", 15.0, None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_deadzone_pause_after_pressed_ms", 100, None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_deadzone_pause_after_released_ms", 100, None)
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_deadzone_effect_after_released_ms", 200, None)

        def on_close():
            reset_value = "None" if is_in_app_simul else "Default"
            cancel_recording = getattr(self, "_cancel_custom_recording_without_commit", None)
            if callable(cancel_recording):
                cancel_recording()
            reset_custom_mapping_widgets(reset_mouse=True)
            custom_frame.pack_forget()
            cp_frame.pack_forget()
            mode_var.set("Hold")
            mode_btn.config(text="Hold")
            pack_combo()
            combo.set(reset_value)
            set_mapping_value(reset_value)
            sync_joystick_direction(reset_value)
            if reset_value == "Default":
                clear_in_app_gyro_settings()
            self.on_setting_changed()
            request_in_app_simul_reflow(force_base=True)
            if is_in_app_simul and getattr(self, "in_app_gyro_popup", None) is not None:
                self.root.after_idle(self.bind_in_app_gyro_popup_outside_click)
            if hasattr(self, 'focus_outline') and getattr(self.focus_outline, 'target_widget', None) == close_btn:
                try:
                    self.focus_outline.update(combo)
                except: pass

        close_btn = tk.Button(custom_frame, text="X", bg="#ff4444", fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT, command=on_close)
        def cancel_recording_on_close_press(_event=None):
            cancel_recording = getattr(self, "_cancel_custom_recording_without_commit", None)
            if callable(cancel_recording):
                cancel_recording()
        close_btn.bind("<ButtonPress-1>", cancel_recording_on_close_press, add="+")

        def show_close_button():
            if not close_btn.winfo_ismapped():
                close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)

        def hide_close_button():
            if close_btn.winfo_ismapped():
                close_btn.pack_forget()

        # "Change Profile" shows a button (opens an Auto/Manual popup) + X, like a
        # Joystick Custom mapping, instead of a plain combo selection.
        cp_frame = tk.Frame(container, bg=parent_bg)
        cp_btn = tk.Button(cp_frame, text="Change Profile", bg=button_gray, fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT)
        cp_btn.pack(side=tk.LEFT, fill=tk.Y)
        cp_btn.config(command=lambda: self.open_change_profile_popup(cp_btn))

        def cp_close():
            cp_frame.pack_forget()
            clear_mouse_click_state(reset_mode=True)
            pack_combo()
            combo.set("Default")
            set_mapping_value("Default")
            sync_joystick_direction("Default")
            clear_in_app_gyro_settings()
            self.on_setting_changed()

        cp_close_btn = tk.Button(cp_frame, text="X", bg="#ff4444", fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT, command=cp_close)
        cp_close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)

        def show_change_profile(event=None):
            set_mapping_value("Change Profile")
            sync_joystick_direction("Change Profile")
            combo.pack_forget()
            custom_frame.pack_forget()
            clear_mouse_click_state(reset_mode=True)
            cp_frame.pack(side=tk.LEFT)
            self.on_setting_changed(event)

        def show_mouse_click_mapping(option_token, event=None, mode=None, preserve_mode=False, write_config=True):
            custom_token = MOUSE_CLICK_BACK_BUTTON_TOKENS.get(option_token)
            if custom_token is None:
                return
            if mode not in ("Hold", "Tap"):
                mode = mode_var.get() if preserve_mode and mode_var.get() in ("Hold", "Tap") else "Hold"
            mode_var.set(mode)
            mode_btn.config(text=mode)
            value = f"Custom[{mode}]:{custom_token}"
            mouse_click_btn._mouse_click_token = option_token
            mouse_click_btn.config(text=back_button_label(option_token))
            combo.pack_forget()
            render_action_button_mapping(
                mouse_click_btn,
                include_close=not is_in_app_simul,
                expand_button=is_in_app_simul,
            )
            combo.set(option_token)
            if write_config:
                set_mapping_value(value)
                sync_joystick_direction(value)
                self.on_setting_changed(event)

        def show_current():
            base_key, sep, direction = key.rpartition("_")
            if sep and base_key in ("l_joystick", "r_joystick") and direction in ("up", "down", "left", "right", "click"):
                current_val = CONFIG.get_joystick_custom_scoped(base_key, mapping_scope).get(direction, "Default")
            else:
                current_val = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)

            mouse_click_mapping = parse_mouse_click_mapping(current_val)
            if mouse_click_mapping:
                option_token, mode = mouse_click_mapping
                if current_val == option_token:
                    value = f"Custom[{mode}]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[option_token]}"
                    set_mapping_value(value)
                    sync_joystick_direction(value)
                show_mouse_click_mapping(option_token, mode=mode, write_config=False)
                return
            
            if isinstance(current_val, str) and current_val.startswith("Custom") and IN_APP_GYRO_TOKEN in current_val:
                combo.pack_forget()
                
                simul_val = CONFIG.get_mapping_setting_scoped(f"{key}_in_app_gyro_simul", "None", None)
                display_str = IN_APP_GYRO_LABEL
                if simul_val not in ("None", "Default"):
                    if isinstance(simul_val, str) and simul_val.startswith("Custom"):
                        if "]:" in simul_val:
                            display_str += " + " + format_input_display(simul_val.split("]:")[1])
                        elif ":" in simul_val:
                            display_str += " + " + format_input_display(simul_val.split(":")[1])
                    else:
                        if simul_val == "HOME": display_str += " + Home"
                        elif simul_val == "CAPTURE": display_str += " + Capture"
                        elif simul_val == "PRTSC": display_str += " + PrtSc"
                        else: display_str += f" + {format_input_display(simul_val)}"
                
                in_app_gyro_btn.config(text=display_str)
                render_action_button_mapping(in_app_gyro_btn, include_close=True)
                combo.set(IN_APP_GYRO_LABEL)
                return

            if isinstance(current_val, str) and current_val.startswith("Custom"):
                render_custom_mapping(include_close=True)
                entry.config(state="normal")
                entry.delete(0, tk.END)

                if current_val.startswith("Custom[Tap]:"):
                    mode_var.set("Tap")
                    mode_btn.config(text="Tap")
                    display_val = current_val[12:]
                elif current_val.startswith("Custom[Hold]:"):
                    mode_var.set("Hold")
                    mode_btn.config(text="Hold")
                    display_val = current_val[13:]
                else:
                    mode_var.set("Hold")
                    mode_btn.config(text="Hold")
                    display_val = current_val[7:]

                if display_val == GYRO_LOCK_TOKEN:
                    entry.insert(0, GYRO_LOCK_LABEL)
                    combo.set(GYRO_LOCK_LABEL)
                elif display_val == MODE_SHIFT_TOKEN:
                    entry.insert(0, MODE_SHIFT_LABEL)
                    combo.set(MODE_SHIFT_LABEL)
                else:
                    display_val = format_input_display(display_val)
                    entry.insert(0, display_val)
                    combo.set("Custom")
                entry.config(state="readonly")
            elif current_val == "Change Profile":
                combo.set("Change Profile")
                custom_frame.pack_forget()
                clear_mouse_click_state(reset_mode=True)
                cp_frame.pack(side=tk.LEFT)
            else:
                combo.set(current_val)
                custom_frame.pack_forget()
                clear_mouse_click_state(reset_mode=True)
                pack_combo()

        show_current()

        def show_token_mapping(token, label, event=None):
            try:
                mode = mode_var.get() if mode_var.get() in ("Hold", "Tap") else "Hold"
            except tk.TclError:
                return
            mode_var.set(mode)
            mode_btn.config(text=mode)
            set_mapping_value(f"Custom[{mode}]:{token}")
            sync_joystick_direction(f"Custom[{mode}]:{token}")
            if in_app_gyro_btn:
                in_app_gyro_btn.pack_forget()
            render_custom_mapping(include_close=True)
            entry.config(state="normal")
            entry.delete(0, tk.END)
            entry.insert(0, label)
            entry.config(state="readonly")
            combo.pack_forget()
            self.on_setting_changed(event)

        def show_in_app_gyro_popup(event=None):
            # A click can be queued while its owning Mapping popup is being rebuilt.
            # Never let a stale command closure configure widgets that Tk has already
            # destroyed; the newly-created control owns subsequent interactions.
            try:
                if not in_app_gyro_btn.winfo_exists() or not mode_btn.winfo_exists():
                    return
            except tk.TclError:
                return
            # A Simultaneous Input button is a descendant of the In-app Gyro popup
            # which owns it.  Replacing that owner would destroy mode_btn midway
            # through this callback; leave the owner alive instead of recursing.
            existing_popup = getattr(self, "in_app_gyro_popup", None)
            if existing_popup is not None and existing_popup.winfo_exists():
                try:
                    ancestor = in_app_gyro_btn
                    while ancestor is not None:
                        if ancestor is existing_popup:
                            return
                        parent_name = ancestor.winfo_parent()
                        if not parent_name:
                            break
                        ancestor = ancestor.nametowidget(parent_name)
                except (tk.TclError, KeyError):
                    return
            if self._toggle_in_app_gyro_popup(in_app_gyro_btn): return
            if existing_popup is not None and existing_popup.winfo_exists():
                self.close_in_app_gyro_popup()
            
            mode = mode_var.get() if mode_var.get() in ("Hold", "Tap") else "Hold"
            mode_var.set(mode)
            try:
                if not mode_btn.winfo_exists():
                    return
                mode_btn.config(text=mode)
            except tk.TclError:
                return
            
            spacing = int(10 * scaling_factor)
            row_gap = int(8 * scaling_factor)
            section_gap = int(10 * scaling_factor)
            popup_padding = spacing
            popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=popup_padding, pady=popup_padding)
            self.in_app_gyro_popup = popup
            self.in_app_gyro_popup_anchor = in_app_gyro_btn

            content_frame = tk.Frame(popup, bg=background_color)
            content_frame.pack(side=tk.TOP, anchor=tk.CENTER)
            popup_control_font = scale_font(("Arial", 10, "bold"))
            popup_control_measure = tkFont.Font(font=popup_control_font)
            popup_control_width = popup_control_measure.measure("0" * 14) + int(18 * scaling_factor)
            base_popup_control_width = popup_control_width
            simul_control_width = base_popup_control_width
            popup_control_height = popup_control_measure.metrics("linespace") + int(10 * scaling_factor)
            placement_state = {"anchor_coords": None, "full_size": None, "ready": False}
            popup_rows = []
            popup_row_meta = {}
            popup_separators = []
            numeric_committers = []
            numeric_commit_state = {"done": False}

            def create_aligned_popup_row(label_text, pady_top=0, pack_now=True):
                row = tk.Frame(content_frame, bg=background_color)
                row_index = len(popup_rows) + len(popup_separators)
                label_widget = tk.Label(
                    content_frame,
                    text=label_text,
                    bg=background_color,
                    fg=text_color,
                    font=scale_font(("Arial", 11, "bold")),
                    anchor="e",
                )
                control_cell = tk.Frame(content_frame, bg=background_color, width=popup_control_width, height=popup_control_height)
                control_cell.grid_propagate(False)
                meta = {
                    "row": row,
                    "row_index": row_index,
                    "label": label_widget,
                    "control_cell": control_cell,
                    "pady_top": int(pady_top * scaling_factor),
                    "visible": False,
                }
                popup_rows.append(meta)
                popup_row_meta[row] = meta
                if pack_now:
                    show_popup_row(row)
                return row, control_cell

            def create_popup_separator(pady_top=None, pack_now=True):
                row_index = len(popup_rows) + len(popup_separators)
                line = tk.Frame(content_frame, bg=button_gray, height=1)
                meta = {
                    "row_index": row_index,
                    "line": line,
                    "pady_top": section_gap if pady_top is None else int(pady_top * scaling_factor),
                    "visible": False,
                }
                popup_separators.append(meta)
                if pack_now:
                    show_popup_separator(meta)
                return meta

            def show_popup_separator(meta):
                meta["line"].grid(row=meta["row_index"], column=0, columnspan=2, sticky=tk.EW, pady=(meta["pady_top"], 0))
                meta["visible"] = True

            def show_popup_row(row):
                meta = popup_row_meta[row]
                pady = (meta["pady_top"], 0)
                meta["label"].grid(row=meta["row_index"], column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)), pady=pady)
                meta["control_cell"].grid(row=meta["row_index"], column=1, sticky=tk.W, pady=pady)
                meta["visible"] = True

            def hide_popup_row(row):
                meta = popup_row_meta[row]
                meta["label"].grid_remove()
                meta["control_cell"].grid_remove()
                meta["visible"] = False

            def sync_in_app_popup_layout(force_all=False):
                active_rows = popup_rows if force_all else [meta for meta in popup_rows if meta["visible"]]
                if not active_rows:
                    return
                popup.update_idletasks()
                label_col_width = max(meta["label"].winfo_reqwidth() for meta in active_rows)
                content_frame.grid_columnconfigure(0, minsize=label_col_width)
                content_frame.grid_columnconfigure(1, minsize=popup_control_width)
                content_width = label_col_width + int(5 * scaling_factor) + popup_control_width
                for meta in popup_rows:
                    meta["label"].config(width=0)
                    cell_width = simul_control_width if meta["control_cell"] is simul_cell else base_popup_control_width
                    meta["control_cell"].config(width=cell_width, height=popup_control_height)
                for meta in popup_separators:
                    meta["line"].config(width=content_width, height=1)
                popup.update_idletasks()

            def estimate_full_requested_size():
                popup.update_idletasks()
                label_col_width = max((meta["label"].winfo_reqwidth() for meta in popup_rows), default=0)
                width = label_col_width + int(5 * scaling_factor) + popup_control_width + popup_padding * 2 + 2
                height = popup_padding * 2 + 2
                for meta in popup_rows:
                    height += meta["pady_top"] + max(meta["label"].winfo_reqheight(), popup_control_height)
                for meta in popup_separators:
                    height += meta["pady_top"] + 1
                return (max(1, width), max(1, height))

            def _place_in_app_gyro_popup():
                if not placement_state["ready"]:
                    return
                # sync_in_app_popup_layout() ends with update_idletasks and
                # _place_popup_within_root_bounds does its own, so an extra pass here is
                # redundant reflow on every row show/hide.
                sync_in_app_popup_layout()
                anchor = getattr(popup, "in_app_visible_anchor", in_app_gyro_btn)
                self._place_popup_within_root_bounds(
                    popup,
                    anchor,
                    fallback_coords=placement_state["anchor_coords"],
                    requested_size=placement_state["full_size"],
                )
                for menu_attr, anchor_attr in (
                    ("deadzone_input_popup", "deadzone_input_popup_anchor"),
                    ("dampening_input_popup", "dampening_input_popup_anchor"),
                ):
                    menu = getattr(self, menu_attr, None)
                    anchor = getattr(self, anchor_attr, None)
                    if menu is not None and menu.winfo_exists():
                        if anchor is not None and anchor.winfo_exists():
                            self._place_popup_within_root_bounds(menu, anchor)
                        menu.lift()

            _row, simul_cell = create_aligned_popup_row("Simultaneous Input:", pady_top=0)
            simul_inner = tk.Frame(simul_cell, bg=background_color)
            simul_inner.pack(side=tk.LEFT)
            
            simul_key = f"{key}_in_app_gyro_simul"
            self.create_mapping_widget(
                simul_inner,
                simul_key,
                "",
                None,
                compact=True,
                fixed_size=(popup_control_width, popup_control_height),
            )
            
            suffix = self._mapping_scope_suffix(None)
            simul_combo = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_combo", None)
            simul_container = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_container", None)
            simul_entry = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_entry", None)
            simul_custom_frame = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_custom_frame", None)
            simul_mode_btn = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_mode_btn", None)
            simul_mode_var = getattr(self, f"{self._mapping_attr(simul_key, suffix)}_mode_var", None)
            
            s_val = CONFIG.get_mapping_setting_scoped(simul_key, "None", None)
            if simul_combo:
                simul_combo.set(s_val)
                Tooltip(simul_combo, lambda: simul_combo.cget("text"))
            
            if isinstance(s_val, str) and s_val.startswith("Custom") and simul_combo and simul_custom_frame and simul_entry:
                simul_combo.pack_forget()
                simul_custom_frame.pack(side=tk.LEFT)
                simul_entry.config(state="normal")
                simul_entry.delete(0, tk.END)
                if s_val.startswith("Custom[Tap]:"):
                    if simul_mode_var: simul_mode_var.set("Tap")
                    if simul_mode_btn: simul_mode_btn.config(text="Tap")
                    display_val = s_val[12:]
                elif s_val.startswith("Custom[Hold]:"):
                    if simul_mode_var: simul_mode_var.set("Hold")
                    if simul_mode_btn: simul_mode_btn.config(text="Hold")
                    display_val = s_val[13:]
                else:
                    if simul_mode_var: simul_mode_var.set("Hold")
                    if simul_mode_btn: simul_mode_btn.config(text="Hold")
                    display_val = s_val[7:]
                simul_entry.insert(0, format_input_display(display_val))
                simul_entry.config(state="readonly")

            def reflow_simultaneous_input(*_args, force_base=False):
                """Let the compound Mapping control widen the In-app Gyro popup.

                A fixed standard control column is sufficient for a selector, but not
                for Hold/Tap + a full action label + X.  The requested width grows to
                the actual compound control width; placement then preferentially
                extends right from the anchor and clamps only at the root boundary.
                """
                nonlocal popup_control_width, simul_control_width
                try:
                    popup.update_idletasks()
                    current_value = CONFIG.get_mapping_setting_scoped(simul_key, "None", None)
                    required = base_popup_control_width
                    if (not force_base
                            and simul_custom_frame is not None
                            and isinstance(current_value, str)
                            and current_value.startswith("Custom")):
                        required = max(required, simul_custom_frame.winfo_reqwidth() + int(2 * scaling_factor))
                    elif not force_base and simul_combo is not None:
                        required = max(required, simul_combo.click_mode_width())
                except Exception:
                    return
                if required == simul_control_width:
                    return
                simul_control_width = required
                popup_control_width = max(base_popup_control_width, simul_control_width)
                simul_cell.config(width=simul_control_width, height=popup_control_height)
                simul_inner.config(width=simul_control_width, height=popup_control_height)
                if simul_container is not None:
                    simul_container.config(width=simul_control_width, height=popup_control_height)
                if simul_custom_frame is not None:
                    simul_custom_frame.update_idletasks()
                placement_state["full_size"] = estimate_full_requested_size()
                popup.in_app_full_requested_size = placement_state["full_size"]
                sync_in_app_popup_layout()
                popup.update_idletasks()
                anchor = getattr(popup, "in_app_visible_anchor", in_app_gyro_btn)
                self._place_popup_within_root_bounds(
                    popup,
                    anchor,
                    fallback_coords=placement_state["anchor_coords"],
                    requested_size=placement_state["full_size"],
                )

            popup.in_app_reflow_simultaneous_input = reflow_simultaneous_input

            def schedule_simultaneous_reflow(*_args):
                self.root.after_idle(reflow_simultaneous_input)

            if simul_combo is not None:
                simul_combo.bind("<<ComboboxSelected>>", schedule_simultaneous_reflow, add="+")
            if simul_custom_frame is not None:
                simul_custom_frame.bind("<Configure>", schedule_simultaneous_reflow, add="+")
                simul_custom_frame.bind("<ButtonRelease-1>", schedule_simultaneous_reflow, add="+")
            for widget in (simul_inner, simul_container, simul_entry, simul_mode_btn):
                if widget is not None:
                    widget.bind("<ButtonRelease-1>", schedule_simultaneous_reflow, add="+")
                    widget.bind("<KeyRelease>", schedule_simultaneous_reflow, add="+")
            popup.bind("<<InAppGyroSimulReflow>>", schedule_simultaneous_reflow, add="+")
            self.root.after_idle(reflow_simultaneous_input)

            # Always Active has no physical button press, so Simultaneous Input has no
            # meaning there: drop that row (and its separator) from the popup layout.
            if key == GYRO_ALWAYS_ACTIVE_KEY:
                hide_popup_row(_row)
                popup_rows.remove(popup_row_meta.pop(_row))
            else:
                create_popup_separator()
            dz_row, dz_control_cell = create_aligned_popup_row("Trigger Deadzone:", pady_top=(0 if key == GYRO_ALWAYS_ACTIVE_KEY else section_gap / scaling_factor))

            dz_mode_key = f"{key}_in_app_gyro_deadzone_mode"
            dz_button_group = tk.Frame(dz_control_cell, bg=background_color, width=popup_control_width, height=popup_control_height)
            dz_button_group.pack(side=tk.LEFT)
            dz_button_group.pack_propagate(False)
            dz_button = tk.Button(
                dz_button_group,
                bg=button_gray,
                fg="white",
                font=popup_control_font,
                bd=0,
                relief=tk.FLAT,
                width=14,
            )
            dz_button.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            def create_numeric_setting_row(label_text, setting_key, default_value, min_value=0.0, max_value=None, integer=False, suffix_text=""):
                row, control_cell = create_aligned_popup_row(label_text, pady_top=row_gap / scaling_factor, pack_now=False)
                try:
                    initial_value = float(CONFIG.get_mapping_setting_scoped(setting_key, default_value, None))
                except Exception:
                    initial_value = float(default_value)
                if integer:
                    initial_text = str(int(round(initial_value)))
                elif initial_value.is_integer():
                    initial_text = str(int(initial_value))
                else:
                    initial_text = str(initial_value)
                var = tk.StringVar(value=initial_text)
                input_group = tk.Frame(control_cell, bg=background_color, width=popup_control_width, height=popup_control_height)
                input_group.pack(side=tk.LEFT)
                input_group.pack_propagate(False)
                entry_widget = tk.Entry(
                    input_group,
                    textvariable=var,
                    bg=button_gray,
                    fg=text_color,
                    insertbackground=text_color,
                    relief=tk.FLAT,
                    bd=0,
                    font=popup_control_font,
                    justify=tk.CENTER,
                )
                # Metadata for gamepad numeric adjust (_nav_adjust_numeric_entry) so it steps
                # and clamps precisely; commit still flows through the textvariable trace.
                entry_widget.num_min = min_value
                entry_widget.num_max = max_value
                entry_widget.num_integer = integer
                if suffix_text:
                    suffix_label = tk.Label(input_group, text=suffix_text, bg=background_color, fg=text_color, font=popup_control_font)
                    suffix_label.pack(side=tk.RIGHT, fill=tk.Y, padx=(int(4 * scaling_factor), 0))
                    entry_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                else:
                    entry_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

                def commit_value(event=None, normalize_text=True, save=True):
                    # Re-entrancy guard: the var.set(...) normalization below re-fires the
                    # write-trace commit_on_change, which would save again (save defaults
                    # True) -- that cascade was the residual save when the popup closes
                    # (commit_numeric_settings / FocusOut both trigger it). Suppress the
                    # trace-driven commit while we are inside commit_value.
                    if getattr(self, "_in_app_numeric_committing", False):
                        return
                    # An empty / non-numeric var is a transient state (widget teardown, a
                    # <FocusOut> during re-navigation, or mid-edit). Keep the last committed
                    # value instead of collapsing to default_value -- that fallback was the
                    # only source of the "jumps to default" on gamepad re-adjust after reopen.
                    try:
                        raw = (var.get() or "").strip()
                    except Exception:
                        raw = ""
                    if raw == "":
                        return
                    try:
                        value = float(raw)
                    except (TypeError, ValueError):
                        return
                    self._in_app_numeric_committing = True
                    try:
                        value = max(float(min_value), value)
                        if max_value is not None:
                            value = min(float(max_value), value)
                        stored = int(round(value)) if integer else float(value)
                        CONFIG.set_mapping_setting_scoped(setting_key, stored, None)
                        self._joycon_ir_live_save(setting_key, stored)
                        if save:
                            CONFIG.save_config()
                        if normalize_text:
                            if isinstance(stored, float) and stored.is_integer():
                                var.set(str(int(stored)))
                            else:
                                var.set(str(stored))
                    finally:
                        self._in_app_numeric_committing = False

                def commit_on_change(*_args):
                    if getattr(self, "_in_app_numeric_committing", False):
                        return
                    try:
                        float(var.get())
                    except Exception:
                        return
                    commit_value(normalize_text=False)

                # FocusOut fires when the popup is closed (focus leaves the entry); the value
                # is already persisted live by commit_on_change per keystroke, so don't save
                # again here -- that was the residual save on window close.
                entry_widget.bind("<FocusOut>", lambda e: commit_value(e, save=False))
                entry_widget.bind("<Return>", commit_value)
                var.trace_add("write", commit_on_change)
                numeric_committers.append(commit_value)
                return row, commit_value

            def commit_numeric_settings():
                if numeric_commit_state["done"]:
                    return
                numeric_commit_state["done"] = True
                # Runs only on close: a final (harmless) commit of each numeric value with
                # NO save -- every edit already persisted live per keystroke / FocusOut (and
                # live-saved into the IR store via _joycon_ir_live_save), so closing does no
                # extra save.
                for commit in numeric_committers:
                    try:
                        commit(save=False)
                    except Exception:
                        pass

            self.in_app_gyro_popup_commit_numeric = commit_numeric_settings

            dz_amt_key = f"{key}_in_app_gyro_deadzone_amount"
            dz_pause_pressed_key = f"{key}_in_app_gyro_deadzone_pause_after_pressed_ms"
            dz_pause_released_key = f"{key}_in_app_gyro_deadzone_pause_after_released_ms"
            dz_effect_released_key = f"{key}_in_app_gyro_deadzone_effect_after_released_ms"

            dz_amt_row, _commit_dz_amt = create_numeric_setting_row("Deadzone:", dz_amt_key, 15.0, 0.0, None, False)
            dz_pause_pressed_row, _commit_dz_pause_pressed = create_numeric_setting_row("Gyro Pause After Pressed:", dz_pause_pressed_key, 100, 0, None, True, "ms")
            dz_pause_released_row, _commit_dz_pause_released = create_numeric_setting_row("Gyro Pause After Released:", dz_pause_released_key, 100, 0, None, True, "ms")
            dz_effect_released_row, _commit_dz_effect_released = create_numeric_setting_row("Deadzone Effect After Released:", dz_effect_released_key, 200, 0, None, True, "ms")
            dz_setting_rows = [
                dz_amt_row,
                dz_pause_pressed_row,
                dz_pause_released_row,
                dz_effect_released_row,
            ]

            def dz_display_text():
                selected = normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(dz_mode_key, [], None))
                if not selected:
                    return "None"
                return " | ".join(back_button_label(token) for token in selected)

            def refresh_dz_button():
                selected = normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(dz_mode_key, [], None))
                dz_button.config(text=dz_display_text())
                if selected:
                    for setting_row in dz_setting_rows:
                        show_popup_row(setting_row)
                else:
                    for setting_row in dz_setting_rows:
                        hide_popup_row(setting_row)
                _place_in_app_gyro_popup()

            Tooltip(dz_button, dz_display_text)

            def close_deadzone_input_popup():
                dz_popup = getattr(self, "deadzone_input_popup", None)
                if dz_popup is not None and dz_popup.winfo_exists():
                    dz_popup.destroy()
                self.deadzone_input_popup = None
                self.deadzone_input_popup_anchor = None

            def open_deadzone_input_popup():
                existing = getattr(self, "deadzone_input_popup", None)
                if existing is not None and existing.winfo_exists() and getattr(self, "deadzone_input_popup_anchor", None) is dz_button:
                    close_deadzone_input_popup()
                    return
                close_deadzone_input_popup()
                selected = set(normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(dz_mode_key, [], None)))
                from config import BACK_BUTTON_CATEGORIES

                spacing2 = int(10 * scaling_factor)
                column_gap = int(8 * scaling_factor)
                btn_gap = int(5 * scaling_factor)
                btn_font = scale_font(("Arial", 9, "bold"))
                measure = tkFont.Font(font=btn_font)
                max_label_w = 0
                for _title, rows in BACK_BUTTON_CATEGORIES:
                    for row_values in rows:
                        for token in row_values:
                            max_label_w = max(max_label_w, measure.measure(back_button_label(token)))
                btn_w = max_label_w + int(16 * scaling_factor)
                btn_h = measure.metrics("linespace") + int(10 * scaling_factor)

                dz_popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=column_gap, pady=spacing2)
                self.deadzone_input_popup = dz_popup
                self.deadzone_input_popup_anchor = dz_button
                button_refs = {}

                def set_button_state(token):
                    frame, btn = button_refs[token]
                    is_selected = token in selected
                    bd = int(2 * scaling_factor) if is_selected else 0
                    frame.config(bg=highlight_color if is_selected else background_color)
                    btn.place(x=bd, y=bd, width=btn_w - 2 * bd, height=btn_h - 2 * bd)

                def toggle_token(token):
                    if token in selected:
                        selected.remove(token)
                    else:
                        selected.add(token)
                    ordered = [token for token in SWITCH_INPUT_DAMPENING_OPTIONS if token in selected]
                    CONFIG.set_mapping_setting_scoped(dz_mode_key, ordered, None)
                    self._joycon_ir_live_save(dz_mode_key, ordered)
                    CONFIG.save_config()
                    set_button_state(token)
                    refresh_dz_button()

                cats = dict(BACK_BUTTON_CATEGORIES)
                block = tk.Frame(dz_popup, bg=background_color)
                block.pack(side=tk.TOP, anchor=tk.W)
                for c_idx, col in enumerate(cats["Switch Input"]):
                    for r_idx, token in enumerate(col):
                        cell = tk.Frame(block, bg=background_color, width=btn_w, height=btn_h)
                        cell.grid(row=r_idx, column=c_idx, padx=(0, btn_gap), pady=(0, btn_gap), sticky="nsew")
                        cell.grid_propagate(False)
                        btn = tk.Button(cell, text=back_button_label(token), font=btn_font,
                                        bg=button_gray, fg="white", relief=tk.FLAT, bd=0,
                                        highlightthickness=0, takefocus=0,
                                        activebackground=highlight_color, activeforeground="white",
                                        command=lambda t=token: toggle_token(t))
                        button_refs[token] = (cell, btn)
                        set_button_state(token)

                dz_popup.place(in_=self.root, x=-10000, y=-10000)
                dz_popup.update_idletasks()
                self._place_popup_within_root_bounds(dz_popup, dz_button)

            dz_button.config(command=open_deadzone_input_popup)
            refresh_dz_button()

            create_popup_separator()
            damp_row, damp_control_cell = create_aligned_popup_row("Trigger Dampening:", pady_top=section_gap / scaling_factor)
            
            damp_mode_key = f"{key}_in_app_gyro_dampening_mode"
            damp_button_width = 14
            damp_button_group = tk.Frame(damp_control_cell, bg=background_color, width=popup_control_width, height=popup_control_height)
            damp_button_group.pack(side=tk.LEFT)
            damp_button_group.pack_propagate(False)
            damp_button = tk.Button(
                damp_button_group,
                bg=button_gray,
                fg="white",
                font=popup_control_font,
                bd=0,
                relief=tk.FLAT,
                width=damp_button_width,
            )
            damp_button.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    
            damp_amt_row, damp_amt_control_cell = create_aligned_popup_row("Dampening Amount %:", pady_top=row_gap / scaling_factor, pack_now=False)
            
            damp_amt_key = f"{key}_in_app_gyro_dampening_amount"
            damp_amt_val = CONFIG.get_mapping_setting_scoped(damp_amt_key, 90, None)
            
            def on_damp_amt_change(val):
                CONFIG.set_mapping_setting_scoped(damp_amt_key, int(float(val)), None)
                self._joycon_ir_live_save(damp_amt_key, int(float(val)))
                CONFIG.save_config()
                
            damp_scale = tk.Scale(damp_amt_control_cell, from_=0, to=100, resolution=1, orient=tk.HORIZONTAL, length=popup_control_width, bg=background_color, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=popup_control_font, command=on_damp_amt_change)
            damp_scale.set(damp_amt_val)
            damp_scale.pack(side=tk.LEFT)

            damp_effect_released_key = f"{key}_in_app_gyro_dampening_effect_after_released_ms"
            damp_effect_released_row, _commit_damp_effect_released = create_numeric_setting_row(
                "Dampening Effect After Released:",
                damp_effect_released_key,
                200,
                0,
                None,
                True,
                "ms",
            )
            damp_setting_rows = [damp_amt_row, damp_effect_released_row]

            def damp_display_text():
                selected = normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(damp_mode_key, [], None))
                if not selected:
                    return "None"
                return " | ".join(back_button_label(token) for token in selected)

            def refresh_damp_button():
                selected = normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(damp_mode_key, [], None))
                damp_button.config(text=damp_display_text())
                if selected:
                    for setting_row in damp_setting_rows:
                        show_popup_row(setting_row)
                else:
                    for setting_row in damp_setting_rows:
                        hide_popup_row(setting_row)
                _place_in_app_gyro_popup()

            Tooltip(damp_button, damp_display_text)

            def close_dampening_input_popup():
                damp_popup = getattr(self, "dampening_input_popup", None)
                if damp_popup is not None and damp_popup.winfo_exists():
                    damp_popup.destroy()
                self.dampening_input_popup = None
                self.dampening_input_popup_anchor = None

            def open_dampening_input_popup():
                existing = getattr(self, "dampening_input_popup", None)
                if existing is not None and existing.winfo_exists() and getattr(self, "dampening_input_popup_anchor", None) is damp_button:
                    close_dampening_input_popup()
                    return
                close_dampening_input_popup()
                selected = set(normalize_dampening_inputs(CONFIG.get_mapping_setting_scoped(damp_mode_key, [], None)))
                from config import BACK_BUTTON_CATEGORIES

                spacing2 = int(10 * scaling_factor)
                column_gap = int(8 * scaling_factor)
                btn_gap = int(5 * scaling_factor)
                btn_font = scale_font(("Arial", 9, "bold"))
                measure = tkFont.Font(font=btn_font)
                max_label_w = 0
                for _title, rows in BACK_BUTTON_CATEGORIES:
                    for row_values in rows:
                        for token in row_values:
                            max_label_w = max(max_label_w, measure.measure(back_button_label(token)))
                btn_w = max_label_w + int(16 * scaling_factor)
                btn_h = measure.metrics("linespace") + int(10 * scaling_factor)

                damp_popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=column_gap, pady=spacing2)
                self.dampening_input_popup = damp_popup
                self.dampening_input_popup_anchor = damp_button
                button_refs = {}

                def set_button_state(token):
                    frame, btn = button_refs[token]
                    is_selected = token in selected
                    bd = int(2 * scaling_factor) if is_selected else 0
                    frame.config(bg=highlight_color if is_selected else background_color)
                    btn.place(x=bd, y=bd, width=btn_w - 2 * bd, height=btn_h - 2 * bd)

                def toggle_token(token):
                    if token in selected:
                        selected.remove(token)
                    else:
                        selected.add(token)
                    ordered = [token for token in SWITCH_INPUT_DAMPENING_OPTIONS if token in selected]
                    CONFIG.set_mapping_setting_scoped(damp_mode_key, ordered, None)
                    self._joycon_ir_live_save(damp_mode_key, ordered)
                    CONFIG.save_config()
                    set_button_state(token)
                    refresh_damp_button()

                cats = dict(BACK_BUTTON_CATEGORIES)
                block = tk.Frame(damp_popup, bg=background_color)
                block.pack(side=tk.TOP, anchor=tk.W)
                for c_idx, col in enumerate(cats["Switch Input"]):
                    for r_idx, token in enumerate(col):
                        cell = tk.Frame(block, bg=background_color, width=btn_w, height=btn_h)
                        cell.grid(row=r_idx, column=c_idx, padx=(0, btn_gap), pady=(0, btn_gap), sticky="nsew")
                        cell.grid_propagate(False)
                        btn = tk.Button(cell, text=back_button_label(token), font=btn_font,
                                        bg=button_gray, fg="white", relief=tk.FLAT, bd=0,
                                        highlightthickness=0, takefocus=0,
                                        activebackground=highlight_color, activeforeground="white",
                                        command=lambda t=token: toggle_token(t))
                        button_refs[token] = (cell, btn)
                        set_button_state(token)

                damp_popup.place(in_=self.root, x=-10000, y=-10000)
                damp_popup.update_idletasks()
                self._place_popup_within_root_bounds(damp_popup, damp_button)

            damp_button.config(command=open_dampening_input_popup)
            refresh_damp_button()

            def on_popup_destroy(e):
                if str(e.widget) == str(popup):
                    commit_numeric_settings()
                    close_deadzone_input_popup()
                    close_dampening_input_popup()
                    final_val = CONFIG.get_mapping_setting_scoped(simul_key, "None", None)
                    display_str = IN_APP_GYRO_LABEL
                    if final_val == "None":
                        pass
                    elif final_val == "Default":
                        def get_key_name(k):
                            return {"home": "Home", "capt": "Capture", "c": "Chat", "plus": "Plus", "minus": "Minus", "up": "Dpad Up", "down": "Dpad Down", "left": "Dpad Left", "right": "Dpad Right", "l_stk": "L Joystick Click", "r_stk": "R Joystick Click", "sll": "SL_L", "srl": "SR_L", "slr": "SL_R", "srr": "SR_R"}.get(k, k.upper())
                        display_str += f" + {get_key_name(key)}"
                    else:
                        if isinstance(final_val, str) and final_val.startswith("Custom"):
                            if "]:" in final_val:
                                display_str += " + " + format_input_display(final_val.split("]:")[1])
                            elif ":" in final_val:
                                display_str += " + " + format_input_display(final_val.split(":")[1])
                        else:
                            if final_val == "HOME": display_str += " + Home"
                            elif final_val == "CAPTURE": display_str += " + Capture"
                            elif final_val == "PRTSC": display_str += " + PrtSc"
                            else: display_str += f" + {format_input_display(final_val)}"
                    if in_app_gyro_btn and in_app_gyro_btn.winfo_exists():
                        in_app_gyro_btn.config(text=display_str)
            
            popup.bind("<Destroy>", on_popup_destroy, add="+")
            
            try:
                ax = in_app_gyro_btn.winfo_rootx()
                ay = in_app_gyro_btn.winfo_rooty()
                aw = in_app_gyro_btn.winfo_width()
                ah = in_app_gyro_btn.winfo_height()
                anchor_coords = (ax, ay, aw, ah)
            except Exception:
                anchor_coords = None

            placement_state["anchor_coords"] = anchor_coords
            placement_state["full_size"] = estimate_full_requested_size()
            popup.in_app_full_requested_size = placement_state["full_size"]

            # The live popup is never expanded just to measure placement; otherwise Tk can
            # paint the hidden rows for one frame before they are collapsed.
            refresh_dz_button()
            refresh_damp_button()
            sync_in_app_popup_layout()

            placement_state["ready"] = True
            self._place_popup_within_root_bounds(
                popup,
                in_app_gyro_btn,
                fallback_coords=anchor_coords,
                requested_size=placement_state["full_size"],
            )

            popup.lift()
            
            self.root.after(100, self.bind_in_app_gyro_popup_outside_click)

        def apply_back_button_selection(selected, event=None):
            combo.set(selected)
            if selected != IN_APP_GYRO_LABEL:
                clear_in_app_gyro_settings()
                
            if selected == "Custom":
                combo.pack_forget()
                render_custom_mapping(include_close=True)
                if is_in_app_simul and getattr(self, "in_app_gyro_popup", None) is not None:
                    set_mapping_value("Custom")
                    entry.config(state="normal")
                    entry.delete(0, tk.END)
                    entry.insert(0, "Recording...")
                    entry.config(state="readonly")
                    def start_after_reflow():
                        request_in_app_simul_reflow()
                        self.root.after_idle(lambda: self.start_custom_recording(key, entry, combo, custom_frame, mode_var, mapping_scope))
                    self.root.after_idle(start_after_reflow)
                else:
                    self.start_custom_recording(key, entry, combo, custom_frame, mode_var, mapping_scope)
            elif selected == GYRO_LOCK_LABEL:
                show_token_mapping(GYRO_LOCK_TOKEN, GYRO_LOCK_LABEL, event)
            elif selected == MODE_SHIFT_LABEL:
                show_token_mapping(MODE_SHIFT_TOKEN, MODE_SHIFT_LABEL, event)
            elif selected == IN_APP_GYRO_LABEL:
                mode = mode_var.get() if mode_var.get() in ("Hold", "Tap") else "Hold"
                mode_var.set(mode)
                mode_btn.config(text=mode)
                set_mapping_value(f"Custom[{mode}]:{IN_APP_GYRO_TOKEN}")
                sync_joystick_direction(f"Custom[{mode}]:{IN_APP_GYRO_TOKEN}")
                self.on_setting_changed(event)
                
                in_app_gyro_btn.config(text=IN_APP_GYRO_LABEL)
                combo.pack_forget()
                render_action_button_mapping(in_app_gyro_btn, include_close=True)
                show_in_app_gyro_popup(event)
            elif selected == "Change Profile":
                show_change_profile(event)
            elif selected in MOUSE_CLICK_BACK_BUTTON_TOKENS:
                show_mouse_click_mapping(selected, event, preserve_mode=True)
            else:
                custom_frame.pack_forget()
                cp_frame.pack_forget()
                clear_mouse_click_state(reset_mode=True)
                combo.set(selected)
                pack_combo()
                set_mapping_value(selected)
                sync_joystick_direction(selected)
                self.on_setting_changed(event)

        def on_combo_selected(event):
            apply_back_button_selection(combo.get(), event)

        combo.bind("<<ComboboxSelected>>", on_combo_selected)
        setattr(self, f"{attr_key}_combo", combo)
        setattr(self, f"{attr_key}_container", container)
        setattr(self, f"{attr_key}_custom_frame", custom_frame)
        setattr(self, f"{attr_key}_entry", entry)
        setattr(self, f"{attr_key}_in_app_gyro_btn", in_app_gyro_btn)
        setattr(self, f"{attr_key}_mouse_click_btn", mouse_click_btn)
        setattr(self, f"{attr_key}_mode_btn", mode_btn)
        setattr(self, f"{attr_key}_mode_var", mode_var)
        setattr(self, f"{attr_key}_cp_frame", cp_frame)
        setattr(self, f"{attr_key}_close_btn", close_btn)

    def create_joystick_mapping_widget(self, parent, key, label_text, mapping_scope=None):
        suffix = self._mapping_scope_suffix(mapping_scope)
        attr_key = self._mapping_attr(key, suffix)
        parent_bg = parent.cget("bg") if hasattr(parent, "cget") else background_color
        tk.Label(parent, text=label_text, bg=parent_bg, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(5 * scaling_factor), int(2 * scaling_factor)))
        container = tk.Frame(parent, bg=parent_bg)
        container.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        combo = ttk.Combobox(container, values=JOYSTICK_OPTIONS, font=scale_font(("Arial", 11, "bold")), state="readonly", width=11, justify="center")
        custom_frame = tk.Frame(container, bg=parent_bg)
        scroll_activation_var = tk.StringVar(value=CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", mapping_scope))

        def toggle_scroll_activation():
            new_mode = "Tap" if scroll_activation_var.get() == "Hold" else "Hold"
            scroll_activation_var.set(new_mode)
            scroll_mode_btn.config(text=new_mode)
            CONFIG.set_joystick_setting_scoped(key, "scroll_activation", new_mode, mapping_scope)
            CONFIG.save_config()

        scroll_mode_btn = tk.Button(custom_frame, text=scroll_activation_var.get(), bg=button_gray, fg="white", font=scale_font(("Arial", 9, "bold")), bd=0, relief=tk.FLAT, command=toggle_scroll_activation, width=4)
        custom_btn = tk.Button(custom_frame, text="Custom", bg=button_gray, fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT)
        custom_btn.pack(side=tk.LEFT, fill=tk.Y)

        def open_current_popup():
            mode = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
            if mode == "Mouse":
                self.root.after(50, lambda: self.open_joystick_mouse_popup(key, custom_btn, mapping_scope))
            elif mode == "Scroll Wheel":
                self.root.after(50, lambda: self.open_joystick_scroll_popup(key, custom_btn, mapping_scope))
            else:
                self.root.after(50, lambda: self.open_joystick_custom_popup(key, custom_btn, mapping_scope))

        custom_btn.config(command=open_current_popup)

        def close_custom():
            scroll_mode_btn.pack_forget()
            custom_frame.pack_forget()
            combo.pack(side=tk.LEFT)
            combo.set("Default")
            CONFIG.set_mapping_setting_scoped(key, "Default", mapping_scope)
            self.on_setting_changed()

        close_btn = tk.Button(custom_frame, text="X", bg="#ff4444", fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT, command=close_custom)
        close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)

        def show_current():
            current_val = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
            if current_val in ("Custom", "Mouse", "Scroll Wheel"):
                combo.pack_forget()
                custom_frame.pack(side=tk.LEFT)
                if current_val == "Scroll Wheel":
                    scroll_activation_var.set(CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", mapping_scope))
                    scroll_mode_btn.config(text=scroll_activation_var.get())
                    scroll_mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y, before=custom_btn)
                else:
                    scroll_mode_btn.pack_forget()
                custom_btn.config(text=current_val)
                combo.set(current_val)
            else:
                scroll_mode_btn.pack_forget()
                custom_frame.pack_forget()
                combo.pack(side=tk.LEFT)
                combo.set(current_val)

        def on_combo_selected(event):
            selected = combo.get()
            CONFIG.set_mapping_setting_scoped(key, selected, mapping_scope)
            CONFIG.save_config()
            if selected in ("Custom", "Mouse", "Scroll Wheel"):
                combo.pack_forget()
                custom_frame.pack(side=tk.LEFT)
                if selected == "Scroll Wheel":
                    scroll_activation_var.set(CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", mapping_scope))
                    scroll_mode_btn.config(text=scroll_activation_var.get())
                    scroll_mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y, before=custom_btn)
                else:
                    scroll_mode_btn.pack_forget()
                custom_btn.config(text=selected)
                self.root.update_idletasks()
                open_current_popup()
            else:
                self.on_setting_changed(event)

        combo.bind("<<ComboboxSelected>>", on_combo_selected)
        show_current()
        setattr(self, f"{attr_key}_combo", combo)
        setattr(self, f"{attr_key}_custom_frame", custom_frame)
        setattr(self, f"{attr_key}_custom_btn", custom_btn)
        setattr(self, f"{attr_key}_scroll_mode_btn", scroll_mode_btn)
        setattr(self, f"{attr_key}_scroll_activation_var", scroll_activation_var)

    def _event_in_widget(self, widget, event):
        # True if a <ButtonPress> landed inside the given widget (used so an outside-click
        # handler can ignore clicks on the button that owns the popup, letting that button's
        # own command toggle the popup closed instead of close-then-reopen flashing).
        if widget is None or not widget.winfo_exists():
            return False
        wx, wy = widget.winfo_rootx(), widget.winfo_rooty()
        return wx <= event.x_root <= wx + widget.winfo_width() and wy <= event.y_root <= wy + widget.winfo_height()

    def _toggle_joystick_popup(self, anchor_widget):
        # If the joystick popup is already open for this same anchor, close it and report
        # that the caller should abort (so re-clicking the anchor just closes the popup).
        existing = getattr(self, "joystick_custom_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "joystick_custom_popup_anchor", None) is anchor_widget:
            self.close_joystick_custom_popup()
            return True
        return False

    def close_joystick_custom_popup(self):
        self.close_joycon_ir_mouse_popup()
        self._close_joycon_ir_switch_input_popup()
        ir_change_popup = getattr(self, "joycon_ir_change_profile_popup", None)
        if ir_change_popup is not None and ir_change_popup.winfo_exists():
            ir_change_popup.destroy()
        self.joycon_ir_change_profile_popup = None
        commit_deadzone = getattr(self, "joystick_deadzone_popup_commit", None)
        if callable(commit_deadzone):
            try:
                commit_deadzone()
            except Exception:
                pass
        popup = getattr(self, "joystick_custom_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.joystick_custom_popup = None
        self.joystick_custom_popup_anchor = None
        self.joystick_deadzone_popup_commit = None
        bind_id = getattr(self, "joystick_custom_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.joystick_custom_popup_bind_id = None

    def bind_joystick_custom_popup_outside_click(self):
        popup = getattr(self, "joystick_custom_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        bind_id = getattr(self, "joystick_custom_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.joystick_custom_popup_bind_id = None

        def close_if_outside(event):
            current_popup = getattr(self, "joystick_custom_popup", None)
            if current_popup is None or not current_popup.winfo_exists():
                self.close_joystick_custom_popup()
                return
            if self._event_in_widget(current_popup, event):
                return
            # A Back Button Options popup opened from inside this popup is a separate frame
            # on the root, so clicks inside it must not be treated as "outside".
            if self._event_in_widget(getattr(self, "back_button_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "joycon_ir_mouse_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "joycon_ir_switch_input_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "joycon_ir_change_profile_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "in_app_gyro_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "deadzone_input_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "dampening_input_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "joycon_ir_in_app_gyro_bridge", None), event):
                return
            if self._event_in_widget(getattr(self, "joycon_ir_in_app_gyro_anchor", None), event):
                return
            # Leave clicks on the owning anchor to its command (toggles the popup closed).
            if self._event_in_widget(getattr(self, "joystick_custom_popup_anchor", None), event):
                return
            self.close_joystick_custom_popup()

        self.joystick_custom_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    # Gamepad numeric-entry hold-to-repeat acceleration (all easily tunable here).
    NUM_REPEAT_BASE_HZ = 5.0          # initial steps/sec while held (pre-accel speed = 0.2s)
    NUM_REPEAT_ACCEL_DELAY = 3.0      # seconds held before acceleration starts
    NUM_REPEAT_ACCEL_INTERVAL = 0.5   # seconds between each speed-up (reaches max ~6.5s in)
    NUM_REPEAT_ACCEL_FACTOR = 1.2     # frequency multiplier per interval
    NUM_REPEAT_MAX_HZ = 20.0          # max steps/sec cap (poll limit ~20/sec)
    NUM_REPEAT_RELEASE_GAP = 0.15     # no-input gap (s) that counts as release -> reset

    def _is_numeric_entry(self, w):
        if not isinstance(w, tk.Entry):
            return False
        try:
            if not w.winfo_exists():
                return False
            t = (w.get() or "").strip()
            if t == "":
                return True
            float(t)
            return True
        except (TypeError, ValueError, tk.TclError):
            return False

    def _nav_numeric_hold_should_step(self, entry, up, now):
        """Return True if the held numeric direction should fire a step this tick, using an
        accelerating repeat: BASE_HZ until ACCEL_DELAY, then x ACCEL_FACTOR every
        ACCEL_INTERVAL, capped at MAX_HZ. A gap > RELEASE_GAP restarts the ramp."""
        token = (id(entry), bool(up))
        prev = getattr(self, "_num_hold", None)  # (token, start, seen, next_fire)
        if prev is None or prev[0] != token or (now - prev[2]) > self.NUM_REPEAT_RELEASE_GAP:
            self._num_hold = (token, now, now, now + 1.0 / max(0.001, self.NUM_REPEAT_BASE_HZ))
            return True  # new hold -> immediate first step
        _tok, start, _seen, next_fire = prev
        if now >= next_fire:
            elapsed = now - start
            rate = self.NUM_REPEAT_BASE_HZ
            if elapsed >= self.NUM_REPEAT_ACCEL_DELAY:
                n = int((elapsed - self.NUM_REPEAT_ACCEL_DELAY) // self.NUM_REPEAT_ACCEL_INTERVAL) + 1
                rate = min(self.NUM_REPEAT_MAX_HZ, self.NUM_REPEAT_BASE_HZ * (self.NUM_REPEAT_ACCEL_FACTOR ** n))
            interval = 1.0 / max(0.001, rate)
            # Accumulate the phase (don't reset to now) so the average rate matches the
            # target even though poll ticks are quantized to 50ms; otherwise sub-poll
            # interval changes get rounded back up to the base rate (no perceived accel).
            nf = next_fire + interval
            if nf < now:  # fell behind (e.g. a poll stall) -> resync, avoid a burst
                nf = now + interval
            self._num_hold = (token, start, now, nf)
            return True
        self._num_hold = (token, start, now, next_fire)  # update "seen" so release is detected
        return False

    def _nav_adjust_numeric_entry(self, entry, up):
        """Gamepad numeric adjust for ANY text Entry holding a number. Steps the value and
        fires the entry's own commit bindings (Return/KeyRelease/textvariable-trace) so it
        clamps / re-displays / saves exactly like typing. Returns True if it adjusted a
        numeric entry, False otherwise (so callers can fall back to spatial navigation).

        Optional per-entry tuning via widget attributes (defaults suit every current entry):
        num_step (default 1), num_min (default 0), num_max (default None), num_integer."""
        if not isinstance(entry, tk.Entry):
            return False
        try:
            txt = (entry.get() or "").strip()
        except Exception:
            return False
        try:
            cur = float(txt) if txt else 0.0
        except (TypeError, ValueError):
            return False  # free-text entry -> not adjustable
        step = float(getattr(entry, "num_step", 1) or 1)
        new = cur + (step if up else -step)
        nmin = getattr(entry, "num_min", 0)
        nmax = getattr(entry, "num_max", None)
        if nmin is not None:
            new = max(float(nmin), new)
        if nmax is not None:
            new = min(float(nmax), new)
        integer = getattr(entry, "num_integer", None)
        if integer is None:
            integer = float(step).is_integer() and ("." not in txt)
        text = str(int(round(new))) if integer else ("%g" % new)
        try:
            varname = entry.cget("textvariable")
        except Exception:
            varname = ""
        if varname:
            try:
                entry.setvar(varname, text)  # single write -> textvariable trace commits
            except Exception:
                varname = ""
        if not varname:
            try:
                entry.delete(0, tk.END)
                entry.insert(0, text)
            except Exception:
                return False
        # Fire the entry's own commit bindings (clamp / normalize display / save). Whichever
        # is bound runs; the other is a harmless no-op.
        for seq in ("<KeyRelease>", "<Return>"):
            try:
                entry.event_generate(seq)
            except Exception:
                pass
        return True

    def _nav_top_dialog(self):
        """Return the top-most open modal dialog Toplevel (found via the Tk grab), or None.
        Only grabbed dialogs qualify, so non-modal transients/tooltips are ignored. These
        are custom Toplevels (custom_messagebox / show_centered_dialog) with navigable
        tk.Buttons; the gamepad nav targets them so dialogs like reset-confirm are usable."""
        try:
            g = self.root.grab_current()
        except Exception:
            g = None
        w = g
        while isinstance(w, tk.Widget) and not isinstance(w, tk.Toplevel):
            try:
                p = w.winfo_parent()
                w = self.root.nametowidget(p) if p else None
            except Exception:
                w = None
        if isinstance(w, tk.Toplevel) and w is not self.root:
            try:
                if w.winfo_exists() and w.winfo_ismapped():
                    return w
            except Exception:
                return None
        return None

    def _nav_top_popup(self):
        """Return (attr, frame, anchor) of the top-most open floating window (popup), or
        (None, None, None) if none is open. Popups are root-child tk.Frames stored in
        self.<name>_popup with the opener in self.<name>_popup_anchor. The top-most is the
        inner-most: a popup whose anchor lives inside another open popup's frame."""
        open_popups = []  # (attr, frame, anchor)
        for attr, w in list(vars(self).items()):
            if not attr.endswith("_popup") or not isinstance(w, tk.Widget):
                continue
            try:
                if not w.winfo_exists():
                    continue
            except Exception:
                continue
            open_popups.append((attr, w, getattr(self, f"{attr}_anchor", None)))
        if not open_popups:
            return (None, None, None)
        frames = {w for _, w, _ in open_popups}
        def anchor_inside_other(anchor, own):
            w, seen = anchor, 0
            while isinstance(w, tk.Widget) and w is not self.root and seen < 60:
                if w in frames and w is not own:
                    return True
                p = w.winfo_parent()
                w = self.root.nametowidget(p) if p else None
                seen += 1
            return False
        target = next((t for t in open_popups if t[2] is not None and anchor_inside_other(t[2], t[1])), None)
        return target or open_popups[0]

    def _nav_close_top_popup(self):
        """Gamepad UI-nav helper: close the top-most open floating window (popup) and
        re-highlight the button that opened it, staying in UI-control mode. Returns True
        if a popup was closed, else False (so the caller exits control mode instead)."""
        attr, frame, anchor = self._nav_top_popup()
        if frame is None:
            return False
        close_fn = getattr(self, f"close_{attr}", None)
        if callable(close_fn):
            try: close_fn()
            except Exception: pass
        else:
            try: frame.destroy()
            except Exception: pass
            setattr(self, attr, None)
        if isinstance(anchor, tk.Widget):
            try:
                if anchor.winfo_exists():
                    self.root.focus_set()
                    self.focus_outline.update(anchor)
            except Exception:
                pass
        return True

    def _toggle_in_app_gyro_popup(self, anchor_widget):
        existing = getattr(self, "in_app_gyro_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "in_app_gyro_popup_anchor", None) is anchor_widget:
            self.close_in_app_gyro_popup()
            return True
        return False

    def close_in_app_gyro_popup(self):
        commit_numeric = getattr(self, "in_app_gyro_popup_commit_numeric", None)
        if commit_numeric:
            try:
                commit_numeric()
            except Exception:
                pass
        # Every control persists at change time. Closing must not perform another
        # bulk transfer or disk save; it only finalizes no-save numeric state.
        self._joycon_ir_in_app_live_ctx = None
        # Hide every placed frame FIRST so they all vanish in a single repaint. These are
        # embedded root-child frames (not Toplevels); destroying them one-by-one repaints
        # the exposed root background in grid-cell strips -> the "bar-like segmented" close.
        # place_forget unmaps them atomically; the subsequent destroy() is then invisible.
        for _attr in ("deadzone_input_popup", "dampening_input_popup",
                      "in_app_gyro_popup", "joycon_ir_in_app_gyro_bridge"):
            _frame = getattr(self, _attr, None)
            if _frame is not None and _frame.winfo_exists():
                try:
                    _frame.place_forget()
                except Exception:
                    pass
        dz_popup = getattr(self, "deadzone_input_popup", None)
        if dz_popup is not None and dz_popup.winfo_exists():
            dz_popup.destroy()
        self.deadzone_input_popup = None
        self.deadzone_input_popup_anchor = None
        damp_popup = getattr(self, "dampening_input_popup", None)
        if damp_popup is not None and damp_popup.winfo_exists():
            damp_popup.destroy()
        self.dampening_input_popup = None
        self.dampening_input_popup_anchor = None
        popup = getattr(self, "in_app_gyro_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.in_app_gyro_popup = None
        self.in_app_gyro_popup_anchor = None
        self.in_app_gyro_popup_commit_numeric = None
        bridge = getattr(self, "joycon_ir_in_app_gyro_bridge", None)
        if bridge is not None and bridge.winfo_exists():
            bridge.destroy()
        self.joycon_ir_in_app_gyro_bridge = None
        self.joycon_ir_in_app_gyro_anchor = None
        bind_id = getattr(self, "in_app_gyro_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.in_app_gyro_popup_bind_id = None

    def bind_in_app_gyro_popup_outside_click(self):
        popup = getattr(self, "in_app_gyro_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        bind_id = getattr(self, "in_app_gyro_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.in_app_gyro_popup_bind_id = None

        def close_if_outside(event):
            current_popup = getattr(self, "in_app_gyro_popup", None)
            if current_popup is None or not current_popup.winfo_exists():
                self.close_in_app_gyro_popup()
                return

            # Auto-close an open Trigger Deadzone / Trigger Dampening sub-menu whenever the
            # click lands outside that sub-menu and outside its own toggle button (the
            # button's command handles clicks on itself). The sub-menus are separate frames
            # on the root, so this covers clicks elsewhere inside the main In-app Gyro popup.
            def _dismiss_sub_menu(attr):
                menu = getattr(self, attr, None)
                if menu is None or not menu.winfo_exists():
                    return
                if self._event_in_widget(menu, event):
                    return
                if self._event_in_widget(getattr(self, attr + "_anchor", None), event):
                    return
                menu.destroy()
                setattr(self, attr, None)
                setattr(self, attr + "_anchor", None)

            _dismiss_sub_menu("deadzone_input_popup")
            _dismiss_sub_menu("dampening_input_popup")

            if self._event_in_widget(current_popup, event):
                return
            if self._event_in_widget(getattr(self, "deadzone_input_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "dampening_input_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "back_button_popup", None), event):
                return
            if self._event_in_widget(getattr(self, "in_app_gyro_popup_anchor", None), event):
                return
            self.close_in_app_gyro_popup()

        self.in_app_gyro_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    def _joycon_ir_in_app_mapping_specs(self):
        return (
            ("simul", "joycon_ir_sensor_in_app_gyro_simul", "None"),
            ("deadzone_mode", "joycon_ir_sensor_in_app_gyro_deadzone_mode", []),
            ("deadzone_amount", "joycon_ir_sensor_in_app_gyro_deadzone_amount", 15.0),
            ("deadzone_pause_after_pressed_ms", "joycon_ir_sensor_in_app_gyro_deadzone_pause_after_pressed_ms", 100),
            ("deadzone_pause_after_released_ms", "joycon_ir_sensor_in_app_gyro_deadzone_pause_after_released_ms", 100),
            ("deadzone_effect_after_released_ms", "joycon_ir_sensor_in_app_gyro_deadzone_effect_after_released_ms", 200),
            ("dampening_mode", "joycon_ir_sensor_in_app_gyro_dampening_mode", []),
            ("dampening_amount", "joycon_ir_sensor_in_app_gyro_dampening_amount", 90),
            ("dampening_effect_after_released_ms", "joycon_ir_sensor_in_app_gyro_dampening_effect_after_released_ms", 200),
        )

    def _load_joycon_ir_in_app_mapping_scope(self, side, profile_name=None, category=None, mapping_scope=None):
        for ir_key, mapping_key, default in self._joycon_ir_in_app_mapping_specs():
            value = CONFIG.get_joycon_ir_in_app_gyro_setting_scoped(side, ir_key, default, profile_name, category, mapping_scope)
            CONFIG.set_mapping_setting_scoped(mapping_key, value, None)

    def _save_joycon_ir_in_app_mapping_scope(self, side, profile_name=None, category=None, mapping_scope=None):
        for ir_key, mapping_key, default in self._joycon_ir_in_app_mapping_specs():
            value = CONFIG.get_mapping_setting_scoped(mapping_key, default, None)
            CONFIG.set_joycon_ir_in_app_gyro_setting_scoped(side, ir_key, value, profile_name, category, mapping_scope)

    def _joycon_ir_live_save(self, mapping_key, value):
        """Mirror a transient `joycon_ir_sensor_in_app_gyro_*` mapping write straight into
        the per-side IR store so the change takes effect immediately (the runtime reads the
        IR store, not the mapping keys). Only fires while the Joy-con IR In-app Gyro bridge
        popup is open; the key-prefix guard keeps ordinary Joystick In-app Gyro popups from
        writing into the IR store. Removes the need for the close-time bulk transfer."""
        ctx = getattr(self, "_joycon_ir_in_app_live_ctx", None)
        prefix = "joycon_ir_sensor_in_app_gyro_"
        if not ctx or not isinstance(mapping_key, str) or not mapping_key.startswith(prefix):
            return
        side, profile_name, category, mapping_scope = ctx
        CONFIG.set_joycon_ir_in_app_gyro_setting_scoped(
            side, mapping_key[len(prefix):], value, profile_name, category, mapping_scope)

    def open_joycon_ir_in_app_gyro_settings(self, side, anchor_widget, profile_name=None, category=None, mode="Hold", mapping_scope=None):
        """Open the existing In-app Gyro settings popup for the Joy-con IR sensor.

        The full popup builder currently lives inside create_mapping_widget and is
        keyed by mapping name.  A tiny bridge widget lets the Joy-con Function button
        reuse that builder while storing the settings under joycon_ir_sensor_* keys,
        which the controller path already reads when the IR sensor activates In-app
        Gyro.
        """
        existing = getattr(self, "in_app_gyro_popup", None)
        if (existing is not None and existing.winfo_exists()
                and getattr(self, "joycon_ir_in_app_gyro_anchor", None) is anchor_widget):
            self.close_in_app_gyro_popup()
            return

        self.close_in_app_gyro_popup()
        mode = mode if mode in ("Hold", "Tap") else "Hold"
        self._load_joycon_ir_in_app_mapping_scope(side, profile_name, category, mapping_scope)
        CONFIG.set_mapping_setting_scoped("joycon_ir_sensor", f"Custom[{mode}]:{IN_APP_GYRO_TOKEN}", None)

        self.root.update_idletasks()
        anchor_x = anchor_widget.winfo_rootx() - self.root.winfo_rootx()
        anchor_y = anchor_widget.winfo_rooty() - self.root.winfo_rooty()
        bridge = tk.Frame(self.root, bg=background_color, width=max(1, anchor_widget.winfo_width()),
                          height=max(1, anchor_widget.winfo_height()))
        bridge.place(in_=self.root, x=anchor_x, y=anchor_y,
                     width=max(1, anchor_widget.winfo_width()),
                     height=max(1, anchor_widget.winfo_height()))
        try:
            bridge.lower()
        except Exception:
            pass
        self.joycon_ir_in_app_gyro_bridge = bridge
        self.joycon_ir_in_app_gyro_anchor = anchor_widget

        # Live-save context: every control change in the reused popup mirrors straight into
        # the per-side IR store (via _joycon_ir_live_save), so settings take effect
        # immediately and no bulk transfer is needed on close.
        self._joycon_ir_in_app_live_ctx = (side, profile_name, category, mapping_scope)

        self.create_mapping_widget(
            bridge,
            "joycon_ir_sensor",
            "",
            None,
            compact=True,
            fixed_size=(max(1, anchor_widget.winfo_width()), max(1, anchor_widget.winfo_height())),
        )
        suffix = self._mapping_scope_suffix(None)
        attr_key = self._mapping_attr("joycon_ir_sensor", suffix)
        in_app_button = getattr(self, f"{attr_key}_in_app_gyro_btn", None)
        if in_app_button is not None and in_app_button.winfo_exists():
            in_app_button.invoke()
            popup = getattr(self, "in_app_gyro_popup", None)
            if popup is not None and popup.winfo_exists():
                # No close-time save: each control change already live-saves into the IR
                # store via _joycon_ir_live_save, so closing does no extra (bulk) save.
                self.in_app_gyro_popup_anchor = anchor_widget
                popup.in_app_visible_anchor = anchor_widget
                self._place_popup_within_root_bounds(
                    popup,
                    anchor_widget,
                    requested_size=getattr(popup, "in_app_full_requested_size", None),
                )
                popup.lift()

    def open_joystick_custom_popup(self, key, anchor_widget, mapping_scope=None):
        if self._toggle_joystick_popup(anchor_widget):
            return
        self.close_joystick_custom_popup()

        spacing = int(10 * scaling_factor)
        cell_padx = int(2 * scaling_factor)  # container.pack padx inside create_mapping_widget
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=spacing - cell_padx, pady=spacing)
        self.joystick_custom_popup = popup
        self.joystick_custom_popup_anchor = anchor_widget

        self.root.update_idletasks()
        popup.place(in_=anchor_widget, relx=0, rely=1, x=-int(3 * scaling_factor), y=int(2 * scaling_factor), anchor=tk.NW)
        popup.lift()
        inner = tk.Frame(popup, bg=background_color)
        inner.pack(side=tk.TOP)

        values = CONFIG.get_joystick_custom_scoped(key, mapping_scope)
        # grid layout: col 0=left labels, col 1=left combos, col 2=right labels, col 3=right combos
        layout = [
            ("up",    "Up:",    0, 0),
            ("down",  "Down:",  0, 2),
            ("left",  "Left:",  1, 0),
            ("right", "Right:", 1, 2),
        ]
        row_pady = spacing
        col_gap  = int(8 * scaling_factor)

        for direction, label_text, grow, lcol in layout:
            pady = (0, row_pady) if grow == 0 else 0
            lpadx = (col_gap, cell_padx) if lcol == 2 else (0, cell_padx)
            tk.Label(inner, text=label_text, bg=background_color, fg=text_color,
                     font=scale_font(("Arial", 11, "bold")), anchor=tk.E).grid(
                         row=grow, column=lcol, sticky=tk.E, padx=lpadx, pady=pady)
            cell = tk.Frame(inner, bg=background_color)
            cell.grid(row=grow, column=lcol + 1, sticky=tk.W, pady=pady)
            self.create_mapping_widget(cell, f"{key}_{direction}", "", mapping_scope)

        def enable_outside_click_close():
            if popup.winfo_exists():
                self.bind_joystick_custom_popup_outside_click()

        popup.update_idletasks()
        self.root.after(100, enable_outside_click_close)

    def _create_joystick_option_popup(self, anchor_widget, defer_place=False):
        self.close_joystick_custom_popup()
        spacing = int(10 * scaling_factor)
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=spacing, pady=spacing)
        self.joystick_custom_popup = popup
        self.joystick_custom_popup_anchor = anchor_widget
        if not defer_place:
            self.root.update_idletasks()
            popup.place(in_=anchor_widget, relx=0, rely=1, x=-int(3 * scaling_factor), y=int(2 * scaling_factor), anchor=tk.NW)
            popup.lift()
        return popup

    def _place_popup_within_root_bounds(self, popup, anchor_widget, fallback_coords=None, requested_size=None, position_adjust=(0, 0)):
        self.root.update_idletasks()
        popup.update_idletasks()

        if anchor_widget and anchor_widget.winfo_exists():
            anchor_x = anchor_widget.winfo_rootx()
            anchor_y = anchor_widget.winfo_rooty()
            anchor_w = anchor_widget.winfo_width()
            anchor_h = anchor_widget.winfo_height()
            anchor_bottom = anchor_y + anchor_h
            use_anchor = True
        elif fallback_coords:
            anchor_x, anchor_y, anchor_w, anchor_h = fallback_coords
            anchor_bottom = anchor_y + anchor_h
            use_anchor = False
        else:
            return

        root_left = self.root.winfo_rootx()
        root_top = self.root.winfo_rooty()
        root_right = root_left + self.root.winfo_width()
        root_bottom = root_top + self.root.winfo_height()
        anchor_right = anchor_x + anchor_w

        if requested_size:
            popup_w, popup_h = requested_size
        else:
            popup_w = popup.winfo_reqwidth()
            popup_h = popup.winfo_reqheight()
        x_offset = int(3 * scaling_factor)
        y_offset = int(2 * scaling_factor)
        x_adjust, y_adjust = position_adjust

        # Prefer the four anchor-relative positions. Left-anchored (NW/SW) opens the popup
        # rightward from the anchor's left edge; right-anchored (NE/SE) opens leftward from
        # its right edge. If the popup is too wide to fit inside the window either way, fall
        # back to sliding it horizontally so it sits flush within the window bounds.
        fits_left_anchored = anchor_x - x_offset + popup_w <= root_right
        fits_right_anchored = anchor_right + x_offset - popup_w >= root_left
        enough_bottom = anchor_bottom + y_offset + popup_h <= root_bottom

        if fits_left_anchored:
            h_mode = "left"
        elif fits_right_anchored:
            h_mode = "right"
        else:
            h_mode = "clamp"

        if h_mode == "clamp":
            # Slide horizontally to stay inside the window while keeping the vertical
            # anchor identical to the normal below/above cases.
            clamped_left = max(root_left, root_right - popup_w)
            if use_anchor:
                x_from_anchor_left = clamped_left - anchor_x
                if enough_bottom:
                    popup.place(in_=anchor_widget, relx=0, rely=1, x=x_from_anchor_left + x_adjust, y=y_offset + y_adjust, anchor=tk.NW)
                else:
                    popup.place(in_=anchor_widget, relx=0, rely=0, x=x_from_anchor_left + x_adjust, y=-y_offset + y_adjust, anchor=tk.SW)
            else:
                x_rel = clamped_left - root_left
                if enough_bottom:
                    popup.place(in_=self.root, x=x_rel + x_adjust, y=anchor_bottom + y_offset - root_top + y_adjust, anchor=tk.NW)
                else:
                    popup.place(in_=self.root, x=x_rel + x_adjust, y=anchor_y - y_offset - root_top + y_adjust, anchor=tk.SW)
        elif use_anchor:
            if h_mode == "left" and enough_bottom:
                popup.place(in_=anchor_widget, relx=0, rely=1, x=-x_offset + x_adjust, y=y_offset + y_adjust, anchor=tk.NW)
            elif h_mode == "right" and enough_bottom:
                popup.place(in_=anchor_widget, relx=1, rely=1, x=x_offset + x_adjust, y=y_offset + y_adjust, anchor=tk.NE)
            elif h_mode == "left" and not enough_bottom:
                popup.place(in_=anchor_widget, relx=0, rely=0, x=-x_offset + x_adjust, y=-y_offset + y_adjust, anchor=tk.SW)
            else:
                popup.place(in_=anchor_widget, relx=1, rely=0, x=x_offset + x_adjust, y=-y_offset + y_adjust, anchor=tk.SE)
        else:
            rx = root_left
            ry = root_top
            if h_mode == "left" and enough_bottom:
                popup.place(in_=self.root, x=anchor_x - rx - x_offset + x_adjust, y=anchor_bottom - ry + y_offset + y_adjust, anchor=tk.NW)
            elif h_mode == "right" and enough_bottom:
                popup.place(in_=self.root, x=anchor_x + anchor_w - rx + x_offset + x_adjust, y=anchor_bottom - ry + y_offset + y_adjust, anchor=tk.NE)
            elif h_mode == "left" and not enough_bottom:
                popup.place(in_=self.root, x=anchor_x - rx - x_offset + x_adjust, y=anchor_y - ry - y_offset + y_adjust, anchor=tk.SW)
            else:
                popup.place(in_=self.root, x=anchor_x + anchor_w - rx + x_offset + x_adjust, y=anchor_y - ry - y_offset + y_adjust, anchor=tk.SE)
        popup.lift()

    def open_change_profile_popup(self, anchor_widget):
        existing = getattr(self, "change_profile_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "change_profile_popup_anchor", None) is anchor_widget:
            existing.destroy()
            return
        if existing is not None and existing.winfo_exists():
            existing.destroy()
            
        try:
            ax = anchor_widget.winfo_rootx()
            ay = anchor_widget.winfo_rooty()
            aw = anchor_widget.winfo_width()
            ah = anchor_widget.winfo_height()
            anchor_coords = (ax, ay, aw, ah)
        except Exception:
            anchor_coords = None
            
        spacing = int(10 * scaling_factor)
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=spacing, pady=spacing)
        self.change_profile_popup = popup
        self.change_profile_popup_anchor = anchor_widget
        
        row = tk.Frame(popup, bg=background_color)
        row.pack(side=tk.TOP, fill=tk.X)
        tk.Label(row, text="Select & Change Profile:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(0, int(5 * scaling_factor)))

        def set_change_profile_mode(val):
            CONFIG.change_profile_mode = val
            CONFIG.save_config()

        switch = ToggleSwitch(row, ["Auto", "Manual"], ["Auto", "Manual"], getattr(CONFIG, "change_profile_mode", "Manual"), set_change_profile_mode, background_color)
        switch.pack(side=tk.LEFT)
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget, fallback_coords=anchor_coords)
        
        def enable_outside_click_close():
            if popup.winfo_exists():
                bind_id = getattr(self, "change_profile_popup_bind_id", None)
                if bind_id:
                    try:
                        self.root.unbind("<ButtonPress>", bind_id)
                    except:
                        pass
                def close_if_outside(event):
                    current_popup = getattr(self, "change_profile_popup", None)
                    if current_popup and current_popup.winfo_exists():
                        x, y, w, h = current_popup.winfo_rootx(), current_popup.winfo_rooty(), current_popup.winfo_width(), current_popup.winfo_height()
                        if not (x <= event.x_root <= x + w and y <= event.y_root <= y + h):
                            anchor = getattr(self, "change_profile_popup_anchor", None)
                            if anchor and anchor.winfo_exists():
                                ax, ay, aw, ah = anchor.winfo_rootx(), anchor.winfo_rooty(), anchor.winfo_width(), anchor.winfo_height()
                                if ax <= event.x_root <= ax + aw and ay <= event.y_root <= ay + ah:
                                    return
                            current_popup.destroy()
                            bid = getattr(self, "change_profile_popup_bind_id", None)
                            if bid:
                                try: self.root.unbind("<ButtonPress>", bid)
                                except: pass
                                self.change_profile_popup_bind_id = None
                self.change_profile_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")
        
        self.root.after(100, enable_outside_click_close)

    def close_back_button_popup(self):
        popup = getattr(self, "back_button_popup", None)
        if popup is not None and popup.winfo_exists():
            try:
                popup.place_forget()
                self.root.update_idletasks()
            except Exception:
                pass
            popup.destroy()
        self.back_button_popup = None
        self.back_button_popup_anchor = None
        bind_id = getattr(self, "back_button_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.back_button_popup_bind_id = None
            if getattr(self, "in_app_gyro_popup", None) and self.in_app_gyro_popup.winfo_exists():
                self.bind_in_app_gyro_popup_outside_click()
            if getattr(self, "joystick_custom_popup", None) and self.joystick_custom_popup.winfo_exists():
                self.bind_joystick_custom_popup_outside_click()

    def bind_back_button_popup_outside_click(self):
        popup = getattr(self, "back_button_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        bind_id = getattr(self, "back_button_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.back_button_popup_bind_id = None

        def close_if_outside(event):
            current_popup = getattr(self, "back_button_popup", None)
            if current_popup is None or not current_popup.winfo_exists():
                self.close_back_button_popup()
                return
            px, py = current_popup.winfo_rootx(), current_popup.winfo_rooty()
            pw, ph = current_popup.winfo_width(), current_popup.winfo_height()
            if px <= event.x_root <= px + pw and py <= event.y_root <= py + ph:
                return
            # A click on the owning selector is left for its command to toggle the popup
            # closed, so it isn't closed here and immediately reopened (which would flash).
            anchor = getattr(self, "back_button_popup_anchor", None)
            if anchor is not None and anchor.winfo_exists():
                ax, ay = anchor.winfo_rootx(), anchor.winfo_rooty()
                aw, ah = anchor.winfo_width(), anchor.winfo_height()
                if ax <= event.x_root <= ax + aw and ay <= event.y_root <= ay + ah:
                    return
            self.close_back_button_popup()

        self.back_button_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    def open_back_button_popup(self, selector):
        # Floating, categorized replacement for the Back Button Option dropdown. Opened
        # by a BackButtonSelector; positioned like the Change Profile popup.
        from config import BACK_BUTTON_CATEGORIES, back_button_label

        # Clicking the selector whose popup is already open toggles it closed (the outside-
        # click handler leaves the selector alone so this command does the closing).
        existing = getattr(self, "back_button_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "back_button_popup_anchor", None) is selector:
            self.close_back_button_popup()
            return
        self.close_back_button_popup()

        spacing = int(10 * scaling_factor)
        column_gap = int(8 * scaling_factor)
        btn_gap = int(5 * scaling_factor)

        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=column_gap, pady=spacing)
        self.back_button_popup = popup
        self.back_button_popup_anchor = selector

        header_font = scale_font(("Arial", 9, "bold"))
        btn_font = scale_font(("Arial", 9, "bold"))
        measure = tkFont.Font(font=btn_font)
        display_label = getattr(selector, "display_label", back_button_label)

        # All option buttons share one size, wide enough for the longest label.
        max_label_w = 0
        for _title, rows in BACK_BUTTON_CATEGORIES:
            for row in rows:
                for token in row:
                    max_label_w = max(max_label_w, measure.measure(display_label(token)))
        btn_w = max_label_w + int(16 * scaling_factor)
        btn_h = measure.metrics("linespace") + int(10 * scaling_factor)

        current_value = selector.get()

        def choose(token):
            selector.select_value(token)
            self.close_back_button_popup()

        # Category blocks: each defined row becomes a vertical column of buttons. General
        # sits top-left with Switch Input directly beneath it; the remaining small
        # categories share the top row to its right. Inter-category spacing matches the
        # gap between buttons: every cell carries a trailing btn_gap on its right/bottom,
        # so packing the blocks flush leaves exactly one btn_gap between categories.
        cats = dict(BACK_BUTTON_CATEGORIES)
        body = tk.Frame(popup, bg=background_color)
        body.pack(side=tk.TOP, anchor=tk.N)

        def render_category(parent, title):
            cat_frame = tk.Frame(parent, bg=background_color)
            cat_frame.pack(side=tk.LEFT, anchor=tk.N)
            tk.Label(cat_frame, text=title, bg=background_color, fg=text_color,
                     font=header_font, anchor=tk.W).pack(side=tk.TOP, anchor=tk.W, pady=(0, btn_gap))
            block = tk.Frame(cat_frame, bg=background_color)
            block.pack(side=tk.TOP, anchor=tk.W)
            for c_idx, col in enumerate(cats[title]):
                for r_idx, token in enumerate(col):
                    is_sel = (token == current_value)
                    cell = tk.Frame(block, bg=highlight_color if is_sel else background_color,
                                    width=btn_w, height=btn_h)
                    cell.grid(row=r_idx, column=c_idx, padx=(0, btn_gap), pady=(0, btn_gap), sticky="nsew")
                    cell.grid_propagate(False)
                    bd = int(2 * scaling_factor) if is_sel else 0
                    btn = tk.Button(cell, text=display_label(token), font=btn_font,
                                    bg=button_gray, fg="white", relief=tk.FLAT, bd=0,
                                    highlightthickness=0, takefocus=0,
                                    activebackground=highlight_color, activeforeground="white",
                                    command=lambda t=token: choose(t))
                    btn.place(x=bd, y=bd, width=btn_w - 2 * bd, height=btn_h - 2 * bd)

        top_row = tk.Frame(body, bg=background_color)
        top_row.pack(side=tk.TOP, anchor=tk.W)
        for title in ("General", "In-app Gyro", "Windows", "Mouse Click"):
            render_category(top_row, title)

        bottom_row = tk.Frame(body, bg=background_color)
        bottom_row.pack(side=tk.TOP, anchor=tk.W)
        # PS Input only applies to PS4/PS5 emulation; hide it in every other Emu Mode.
        from config import PS_INPUT_SIMULATION_MODES
        bottom_titles = ["Switch Input", "Media Keys"]
        if getattr(CONFIG, "simulation_mode", "PS5") in PS_INPUT_SIMULATION_MODES:
            bottom_titles.append("PS Input")
        for title in bottom_titles:
            render_category(bottom_row, title)

        # Pre-realize and paint the popup off-screen so every button is already drawn with
        # its gray background before the popup appears at the anchor. Mapping the buttons
        # directly at their final spot is what makes them flash their default (white)
        # background for one frame; painting off-screen first avoids that.
        popup.place(in_=self.root, x=-10000, y=-10000)
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, selector)
        self.root.after(100, self.bind_back_button_popup_outside_click)

    def open_joystick_mouse_popup(self, key, anchor_widget, mapping_scope=None):
        if self._toggle_joystick_popup(anchor_widget):
            return
        popup = self._create_joystick_option_popup(anchor_widget)
        row = tk.Frame(popup, bg=background_color)
        row.pack(side=tk.TOP, fill=tk.X)
        tk.Label(row, text="Sensitivity:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(0, int(5 * scaling_factor)))
        def update_mouse_sensitivity(val):
            CONFIG.set_joystick_setting_scoped(key, "mouse_sensitivity", float(val), mapping_scope)
            if mapping_scope == "in_app_gyro_mode_mappings" and hasattr(self, "stick_scale"):
                self.stick_scale.set(float(val))
            CONFIG.save_config()
        scale = tk.Scale(
            row,
            from_=0,
            to=10,
            resolution=0.2,
            orient=tk.HORIZONTAL,
            length=int(120 * scaling_factor),
            bg=background_color,
            fg=text_color,
            troughcolor=button_gray,
            activebackground=highlight_color,
            highlightthickness=0,
            bd=0,
            sliderrelief=tk.FLAT,
            sliderlength=int(15 * scaling_factor),
            width=int(15 * scaling_factor),
            font=scale_font(("Arial", 11, "bold")),
            command=update_mouse_sensitivity
        )
        scale.set(float(CONFIG.get_joystick_setting_scoped(key, "mouse_sensitivity", 5.0, mapping_scope)))
        scale.pack(side=tk.LEFT)
        popup.update_idletasks()
        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def open_joystick_scroll_popup(self, key, anchor_widget, mapping_scope=None):
        if self._toggle_joystick_popup(anchor_widget):
            return
        popup = self._create_joystick_option_popup(anchor_widget)
        row = tk.Frame(popup, bg=background_color)
        row.pack(side=tk.TOP, fill=tk.X)
        tk.Label(row, text="Scroll Wheel Mode:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(0, int(5 * scaling_factor)))

        mode = CONFIG.get_joystick_setting_scoped(key, "scroll_mode", "Up/Down", mapping_scope)
        switch = ToggleSwitch(
            row,
            ["Up/Down", "Up/Down/Left/Right"],
            ["Up/Down", "Up/Down/Left/Right"],
            mode,
            lambda val: (CONFIG.set_joystick_setting_scoped(key, "scroll_mode", val, mapping_scope), CONFIG.save_config()),
            background_color,
            widths=[10, 20]
        )
        switch.pack(side=tk.LEFT)
        popup.update_idletasks()
        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def _format_profile_combo_input(self, value):
        if not value:
            return "None"
        display = value
        if display.startswith("Custom[Tap]:"):
            display = display[12:]
        elif display.startswith("Custom[Hold]:"):
            display = display[13:]
        elif display.startswith("Custom:"):
            display = display[7:]
        return format_input_display(display)

    def _set_profile_button_text(self):
        if hasattr(self, "profile_button"):
            self.profile_button.config(text=getattr(CONFIG, "active_profile", "Default"))

    def on_popup_profile_selected(self, profile_name, name_frame, name_btn, frame_w, frame_h):
        # Selecting a profile in the popup: 1) move the highlight border onto the new
        # profile, 2) close the popup cleanly, 3) then run the actual profile switch.
        if not profile_name or profile_name == getattr(CONFIG, "active_profile", ""):
            self.close_profile_popup()
            return
        border = 2
        try:
            name_frame.config(bg=highlight_color)
            name_btn.place_configure(
                x=border, y=border,
                width=max(1, frame_w - border * 2),
                height=max(1, frame_h - border * 2),
            )
            self.root.update_idletasks()
        except Exception:
            pass

        def _close_popup():
            # Close exactly like the outside-click path: just close and return to the
            # event loop so the OS paints the clean close with nothing competing.
            self.close_profile_popup()
            # Run the (heavier) switch only after the close has had a full cycle to
            # paint; running it in the same idle tick made the close tear down in
            # stripes as the switch's repaints interleaved.
            self.root.after(50, lambda: self.switch_to_profile(profile_name))

        # Brief delay so the new highlight is actually visible before the popup closes.
        self.root.after(50, _close_popup)

    def close_profile_popup(self):
        popup = getattr(self, "profile_popup", None)
        if popup is not None and popup.winfo_exists():
            # Unmap the whole popup in one step (and repaint the revealed area once)
            # before destroying it, so it disappears cleanly instead of tearing down
            # its child widgets piecewise (which looked like a striped/segmented close).
            try:
                popup.place_forget()
                self.root.update_idletasks()
            except Exception:
                pass
            popup.destroy()
        self.profile_popup = None
        self.profile_popup_anchor = None
        bind_id = getattr(self, "profile_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.profile_popup_bind_id = None

    def bind_profile_popup_outside_click(self):
        popup = getattr(self, "profile_popup", None)
        if popup is None or not popup.winfo_exists():
            return

        bind_id = getattr(self, "profile_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except:
                pass
            self.profile_popup_bind_id = None

        def close_if_outside(event):
            current_popup = getattr(self, "profile_popup", None)
            if current_popup is None or not current_popup.winfo_exists():
                self.close_profile_popup()
                return
            if self._event_in_widget(current_popup, event):
                return
            # Leave clicks on the Profile button to its command (toggles the popup closed).
            if self._event_in_widget(getattr(self, "profile_popup_anchor", None), event):
                return
            self.close_profile_popup()

        self.profile_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    def _record_profile_combo_input(self, button, clear_button, save_callback, unique_profile=None):
        import utils
        button.config(text="Recording...")
        button.focus_set()
        if clear_button:
            if not clear_button.winfo_ismapped():
                clear_button.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)

        pressed_keys = set()
        recorded_seq = []
        self.recording_controllers = True
        self.recorded_controller_buttons = set()
        self.controller_buttons_pressed = False
        self.waiting_for_controller_release = True

        def cleanup_recording_binds():
            self.recording_controllers = False
            if getattr(utils, "profile_combo_record_callback", None) is handle_controller_profile_combo:
                utils.profile_combo_record_callback = None
            self.root.unbind("<KeyPress>")
            self.root.unbind("<KeyRelease>")
            self.root.unbind("<ButtonPress>")
            self.root.unbind("<ButtonRelease>")
            self.root.unbind("<MouseWheel>")
            self.root.unbind("<FocusOut>")

        def restore_clear_button(value_exists):
            if clear_button:
                default_command = getattr(clear_button, "profile_combo_clear_command", None)
                if default_command:
                    clear_button.config(command=default_command)
                if value_exists:
                    if not clear_button.winfo_ismapped():
                        clear_button.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)
                else:
                    clear_button.pack_forget()

        def cancel_recording():
            if not getattr(self, 'recording_controllers', False):
                return
            cleanup_recording_binds()
            save_callback("")
            button.config(text="None")
            restore_clear_button(False)
            CONFIG.save_config()
            self.root.after(100, self.bind_profile_popup_outside_click)

        if clear_button:
            clear_button.config(command=cancel_recording)

        def set_recorded_value(seq):
            final_seq = []
            for k in seq:
                if k in ("VK_CONTROL", "VK_CONTROL_L", "VK_CONTROL_R", "VK_LCONTROL", "VK_RCONTROL"):
                    nk = "VK_CONTROL"
                elif k in ("VK_SHIFT", "VK_SHIFT_L", "VK_SHIFT_R", "VK_LSHIFT", "VK_RSHIFT"):
                    nk = "VK_SHIFT"
                elif k in ("VK_MENU", "VK_ALT", "VK_ALT_L", "VK_ALT_R", "VK_LMENU", "VK_RMENU"):
                    nk = "VK_MENU"
                elif k in ("VK_WIN", "VK_LWIN", "VK_RWIN", "VK_WIN_L", "VK_WIN_R"):
                    nk = "VK_LWIN"
                else:
                    nk = k
                if nk not in final_seq:
                    final_seq.append(nk)
            value = "+".join(final_seq)
            if unique_profile and value:
                for profile_name, profile_data in CONFIG.profiles.items():
                    if profile_name != unique_profile and profile_data.get("profile_switching_combo", "") == value:
                        self.root.after(100, lambda: self._record_profile_combo_input(button, clear_button, save_callback, unique_profile))
                        return
            save_callback(value)
            button.config(text=self._format_profile_combo_input(value))
            if clear_button:
                if value:
                    restore_clear_button(True)
                else:
                    restore_clear_button(False)

        def end_recording():
            cleanup_recording_binds()
            if not recorded_seq:
                save_callback("")
                button.config(text="None")
                restore_clear_button(False)
            else:
                set_recorded_value(recorded_seq)
            CONFIG.save_config()
            self.root.after(100, self.bind_profile_popup_outside_click)

        def check_release():
            if not pressed_keys and not getattr(self, 'controller_buttons_pressed', False):
                if not recorded_seq and not self.recorded_controller_buttons:
                    return
                end_recording()

        def handle_controller_profile_combo(states):
            if not getattr(self, 'recording_controllers', False):
                return
            any_pressed = any(bool(v) for v in states.values())
            if getattr(self, 'waiting_for_controller_release', False):
                if not any_pressed:
                    self.waiting_for_controller_release = False
                return
            if any_pressed:
                for btn_name, pressed in states.items():
                    if pressed:
                        token = f"BTN_{btn_name}"
                        self.recorded_controller_buttons.add(token)
                        if token not in recorded_seq:
                            recorded_seq.append(token)
            self.controller_buttons_pressed = any_pressed
            if not any_pressed and self.recorded_controller_buttons and not pressed_keys:
                end_recording()

        def on_key_press(e):
            if self.recorded_controller_buttons:
                return "break"
            vk = e.keysym.upper()
            pressed_keys.add(f"VK_{vk}")
            if f"VK_{vk}" not in recorded_seq:
                recorded_seq.append(f"VK_{vk}")
            return "break"

        def on_key_release(e):
            vk = e.keysym.upper()
            pressed_keys.discard(f"VK_{vk}")
            check_release()
            return "break"

        def on_mouse_press(e):
            # Clicking the [X] button during recording cancels and reverts to None
            # instead of recording the click as a mouse-button input.
            if clear_button is not None and e.widget is clear_button:
                cancel_recording()
                return "break"
            if self.recorded_controller_buttons:
                return "break"
            btn = f"MB_{e.num}"
            pressed_keys.add(btn)
            if btn not in recorded_seq:
                recorded_seq.append(btn)
            return "break"

        def on_mouse_release(e):
            btn = f"MB_{e.num}"
            pressed_keys.discard(btn)
            check_release()
            return "break"

        def on_mouse_wheel(e):
            if self.recorded_controller_buttons:
                return "break"
            dir_str = "UP" if e.delta > 0 else "DOWN"
            if f"MW_{dir_str}" not in recorded_seq:
                recorded_seq.append(f"MW_{dir_str}")
            self.root.after(100, check_release)
            return "break"

        self.root.bind("<KeyPress>", on_key_press)
        self.root.bind("<KeyRelease>", on_key_release)
        self.root.bind("<ButtonPress>", on_mouse_press)
        self.root.bind("<ButtonRelease>", on_mouse_release)
        self.root.bind("<MouseWheel>", on_mouse_wheel)
        utils.profile_combo_record_callback = handle_controller_profile_combo

        def on_focus_out(e):
            if e.widget == self.root and getattr(self, 'recording_controllers', False):
                try:
                    if self.root.focus_get():
                        return
                except:
                    pass
                if not self.recorded_controller_buttons:
                    for vk in range(8, 255):
                        try:
                            if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000:
                                if 65 <= vk <= 90 or 48 <= vk <= 57:
                                    token = f"VK_{chr(vk)}"
                                    if token not in recorded_seq:
                                        recorded_seq.append(token)
                        except:
                            pass
                end_recording()
        self.root.bind("<FocusOut>", on_focus_out)

        def poll_controller():
            if not getattr(self, 'recording_controllers', False):
                return
            any_pressed = False
            reverse_map = {v: k for k, v in SWITCH_BUTTONS.items() if k not in ["Capture", "PS_C_Click", "PS_L_Click", "PS_R_Click"]}
            for vc in getattr(self, 'current_controllers', []):
                if vc is None:
                    continue
                for c in vc.controllers:
                    raw = getattr(c, 'raw_buttons', 0)
                    if raw:
                        any_pressed = True
                        if not getattr(self, 'waiting_for_controller_release', False) and not self.recorded_controller_buttons:
                            for bit, btn_name in reverse_map.items():
                                if raw & bit:
                                    token = f"BTN_{btn_name}"
                                    self.recorded_controller_buttons.add(token)
                                    if token not in recorded_seq:
                                        recorded_seq.append(token)
            if getattr(self, 'waiting_for_controller_release', False):
                if not any_pressed:
                    self.waiting_for_controller_release = False
            else:
                self.controller_buttons_pressed = any_pressed
                if not any_pressed and self.recorded_controller_buttons and not pressed_keys:
                    end_recording()
                    return
            self.root.after(50, poll_controller)

        poll_controller()

    def _create_profile_combo_input_widget(self, parent, value_getter, value_setter, unique_profile=None, fill_width=False):
        frame = tk.Frame(parent, bg=background_color)
        btn = tk.Button(
            frame,
            text=self._format_profile_combo_input(value_getter()),
            font=scale_font(("Arial", 10, "bold")),
            bg=button_gray,
            fg="white",
            relief=tk.FLAT,
            bd=0,
            width=12 if not fill_width else 1,
            anchor=tk.CENTER
        )
        btn.pack(side=tk.LEFT, fill=tk.BOTH if fill_width else tk.Y, expand=fill_width)

        def save_value(value):
            value_setter(value)
            btn.config(text=self._format_profile_combo_input(value))

        def clear_value():
            save_value("")
            clear_btn.pack_forget()
            CONFIG.save_config()

        clear_btn = tk.Button(frame, text="X", bg="#ff4444", fg="white", font=scale_font(("Arial", 10, "bold")), bd=0, relief=tk.FLAT, command=clear_value)
        clear_btn.profile_combo_clear_command = clear_value
        if value_getter():
            clear_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)

        btn.config(command=lambda: self._record_profile_combo_input(btn, clear_btn, save_value, unique_profile))
        return frame

    def open_profile_popup(self):
        # Re-clicking the Profile button while its popup is open just closes it.
        existing = getattr(self, "profile_popup", None)
        if existing is not None and existing.winfo_exists():
            self.close_profile_popup()
            return
        self.close_profile_popup()
        self.profile_popup_anchor = getattr(self, "profile_button", None)
        spacing = int(10 * scaling_factor)
        column_gap = int(8 * scaling_factor)
        # Match the popup row/button height to the Add/Rename buttons.
        ref_btn = getattr(self, "add_profile_btn", None)
        try:
            row_height = ref_btn.winfo_reqheight() if ref_btn is not None else 0
        except Exception:
            row_height = 0
        if row_height < int(10 * scaling_factor):
            row_height = int(30 * scaling_factor)
        # Left/right gap between the text and the window border equals the gap between buttons.
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=column_gap, pady=spacing)
        self.profile_popup = popup
        self.root.update_idletasks()
        popup.place(in_=self.profile_button, relx=0, rely=1, x=-2, y=2, anchor=tk.NW)
        popup.lift()

        header = tk.Frame(popup, bg=background_color)
        header.pack(side=tk.TOP, fill=tk.X)
        profile_popup_header_font = scale_font(("Arial", 10, "bold"))
        profile_col_width = int(148 * scaling_factor)
        # Add a small margin so the header Label (which needs a few px of internal
        # padding beyond the raw glyph width) isn't clipped.
        combo_col_width = tkFont.Font(font=profile_popup_header_font).measure("Profile Switching Combo") + int(8 * scaling_factor)
        change_col_width = tkFont.Font(font=profile_popup_header_font).measure("Change Profile List") + int(8 * scaling_factor)
        header_row_height = int(22 * scaling_factor)

        def configure_profile_grid(parent):
            parent.grid_columnconfigure(0, minsize=profile_col_width)
            parent.grid_columnconfigure(1, minsize=combo_col_width)
            parent.grid_columnconfigure(2, minsize=change_col_width)

        configure_profile_grid(header)
        # Give the header the same fixed-width column cells as the rows so the columns
        # line up exactly (header and rows live in different containers, so relying on
        # label width vs minsize would let columns drift and misalign the combo button
        # and the Change Profile List checkbox under their titles).
        name_hdr = tk.Frame(header, bg=background_color, width=profile_col_width, height=header_row_height)
        name_hdr.grid(row=0, column=0, sticky=tk.W, padx=(0, column_gap))
        name_hdr.grid_propagate(False)
        name_hdr.pack_propagate(False)
        tk.Label(name_hdr, text="Profile Name", bg=background_color, fg=text_color, font=profile_popup_header_font, anchor=tk.W).pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        combo_hdr = tk.Frame(header, bg=background_color, width=combo_col_width, height=header_row_height)
        combo_hdr.grid(row=0, column=1, sticky=tk.W, padx=(0, column_gap))
        combo_hdr.grid_propagate(False)
        combo_hdr.pack_propagate(False)
        tk.Label(combo_hdr, text="Profile Switching Combo", bg=background_color, fg=text_color, font=profile_popup_header_font, anchor=tk.W).pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tk.Label(header, text="Change Profile List", bg=background_color, fg=text_color, font=profile_popup_header_font, anchor=tk.W).grid(row=0, column=2, sticky=tk.W)

        # Match the row spacing to the L/R Joystick Custom popup (10px gap between rows).
        row_pady = int(5 * scaling_factor)
        max_rows = 10
        canvas_height = (row_height + row_pady * 2) * max_rows
        container = tk.Frame(popup, bg=background_color)
        container.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(container, bg=background_color, highlightthickness=0, height=canvas_height)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        scrollable = tk.Frame(canvas, bg=background_color)
        canvas_window = canvas.create_window((0, 0), window=scrollable, anchor="nw")

        def update_scroll(event=None):
            bbox = canvas.bbox("all")
            if not bbox:
                return
            canvas.configure(scrollregion=bbox)
            canvas_width = canvas.winfo_width()
            canvas.itemconfig(canvas_window, width=canvas_width)
            if scrollable.winfo_reqheight() > canvas_height:
                if not scrollbar.winfo_ismapped():
                    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
            else:
                if scrollbar.winfo_ismapped():
                    scrollbar.pack_forget()

        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollable.bind("<Configure>", update_scroll)
        canvas.bind("<Configure>", update_scroll)

        def on_mousewheel(event):
            bbox = canvas.bbox("all")
            if not bbox:
                return "break"
            if (bbox[3] - bbox[1]) <= canvas.winfo_height():
                return "break"
            direction = -1 if event.delta > 0 else 1
            canvas.yview_scroll(direction, "units")
            return "break"

        def bind_profile_mousewheel(widget):
            widget.bind("<MouseWheel>", on_mousewheel)
            for child in widget.winfo_children():
                bind_profile_mousewheel(child)

        def refresh_popup_rows():
            for child in scrollable.winfo_children():
                child.destroy()
            for row_idx, profile_name in enumerate(self.get_sorted_profiles()):
                profile_data = CONFIG.profiles.get(profile_name, {})
                row = tk.Frame(scrollable, bg=background_color, height=row_height)
                row.pack(side=tk.TOP, fill=tk.X, pady=row_pady)
                row.pack_propagate(False)
                row.grid_propagate(False)
                configure_profile_grid(row)

                is_active_profile = profile_name == CONFIG.active_profile
                name_frame = tk.Frame(row, bg=highlight_color if is_active_profile else background_color, width=profile_col_width, height=row_height)
                name_frame.grid(row=0, column=0, sticky=tk.EW, padx=(0, column_gap))
                name_frame.grid_propagate(False)
                name_btn = tk.Button(name_frame, text=profile_name, font=scale_font(("Arial", 10, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, anchor=tk.W)
                active_border = 2 if is_active_profile else 0
                name_btn.place(
                    x=active_border,
                    y=active_border,
                    width=max(1, profile_col_width - active_border * 2),
                    height=max(1, row_height - active_border * 2)
                )
                name_btn.config(command=lambda p=profile_name, nf=name_frame, nb=name_btn, w=profile_col_width, h=row_height: self.on_popup_profile_selected(p, nf, nb, w, h))
                # Hovering shows the full profile name when the fixed-width button clips it.
                Tooltip(
                    name_btn,
                    lambda nb=name_btn: nb.cget("text"),
                    position_adjust=(0, 0) if is_active_profile else None,
                )

                combo_cell = tk.Frame(row, bg=background_color, width=combo_col_width, height=row_height)
                combo_cell.grid(row=0, column=1, sticky=tk.EW, padx=(0, column_gap))
                combo_cell.grid_propagate(False)
                combo_widget = self._create_profile_combo_input_widget(
                    combo_cell,
                    lambda p=profile_name: CONFIG.profiles.get(p, {}).get("profile_switching_combo", ""),
                    lambda value, p=profile_name: self.set_profile_switching_combo(p, value),
                    unique_profile=profile_name,
                    fill_width=True
                )
                combo_widget.place(x=0, y=0, width=combo_col_width, height=row_height)

                checked = bool(profile_data.get("change_profile_list", False))
                check_cell = tk.Frame(row, bg=background_color, width=row_height, height=row_height)
                check_cell.grid(row=0, column=2, sticky=tk.W)
                check_cell.grid_propagate(False)
                chk_btn = tk.Button(check_cell, text="V" if checked else "", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=lambda p=profile_name, cur=checked: self.on_profile_change_list_toggled(p, not cur, refresh_popup_rows))
                chk_btn.place(x=0, y=0, width=row_height, height=row_height)
                bind_profile_mousewheel(row)
            update_scroll()
            bind_profile_mousewheel(popup)

        self.refresh_profile_popup_rows = refresh_popup_rows
        refresh_popup_rows()
        popup.update_idletasks()
        self.root.after(100, self.bind_profile_popup_outside_click)

    def on_profile_change_list_toggled(self, profile_name, enabled, refresh_callback=None):
        if profile_name in CONFIG.profiles:
            CONFIG.profiles[profile_name]["change_profile_list"] = bool(enabled)
            CONFIG.save_config()
            if refresh_callback:
                refresh_callback()

    def set_profile_switching_combo(self, profile_name, value):
        if profile_name in CONFIG.profiles:
            CONFIG.profiles[profile_name]["profile_switching_combo"] = value
            CONFIG.save_config()

    def _open_profile_checklist_dialog(self, title, profile_names, action_text, show_keep_current=False, show_calibration=True, calibration_confirm_message=None):
        """Modal profile picker shared by Import and Export.

        Returns ``(selected_names, keep_current, include_calibration)``; all ``None``
        when the user cancels.  The title, Select All row, the optional Keep Current
        Profiles row, the calibration row and the action buttons are pinned outside
        the scrolling area.
        """
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=background_color)
        dialog.transient(self.root)
        dialog.resizable(False, False)

        spacing = int(10 * scaling_factor)
        column_gap = int(8 * scaling_factor)
        # Match the row/checkbox height to the Add/Rename buttons, like the profile popup.
        ref_btn = getattr(self, "add_profile_btn", None)
        try:
            row_height = ref_btn.winfo_reqheight() if ref_btn is not None else 0
        except Exception:
            row_height = 0
        if row_height < int(10 * scaling_factor):
            row_height = int(30 * scaling_factor)
        profile_col_width = int(148 * 1.5 * scaling_factor)
        row_pady = int(5 * scaling_factor)
        max_rows = 10
        canvas_height = (row_height + row_pady * 2) * max_rows

        names = list(profile_names)
        checked = {name: True for name in names}
        select_all_checked = [True]
        result = {"selected": None, "keep": None, "calibration": None}
        keep_current = [True]
        include_calibration = [True]

        tk.Label(
            dialog, text=title, bg=background_color, fg=text_color,
            font=scale_font(("Arial", 11, "bold")), anchor=tk.CENTER
        ).pack(side=tk.TOP, fill=tk.X, pady=(spacing, spacing))

        # Pack the pinned footer bottom-up so the scrolling list gets the leftovers.
        btn_frame = tk.Frame(dialog, bg=background_color)
        btn_frame.pack(side=tk.BOTTOM, pady=(row_pady, spacing))

        calibration_frame = None
        if show_calibration:
            calibration_frame = tk.Frame(dialog, bg=background_color)
            calibration_frame.pack(side=tk.BOTTOM, pady=row_pady)

        keep_frame = None
        if show_keep_current:
            keep_frame = tk.Frame(dialog, bg=background_color)
            keep_frame.pack(side=tk.BOTTOM, pady=row_pady)

        select_all_frame = tk.Frame(dialog, bg=background_color)
        select_all_frame.pack(side=tk.BOTTOM, pady=(row_pady, row_pady))

        container = tk.Frame(dialog, bg=background_color)
        container.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=column_gap)
        canvas = tk.Canvas(container, bg=background_color, highlightthickness=0, height=canvas_height)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        scrollable = tk.Frame(canvas, bg=background_color)
        canvas_window = canvas.create_window((0, 0), window=scrollable, anchor="nw")

        def update_scroll(event=None):
            bbox = canvas.bbox("all")
            if not bbox:
                return
            canvas.configure(scrollregion=bbox)
            canvas.itemconfig(canvas_window, width=canvas.winfo_width())
            if scrollable.winfo_reqheight() > canvas_height:
                if not scrollbar.winfo_ismapped():
                    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
            else:
                if scrollbar.winfo_ismapped():
                    scrollbar.pack_forget()

        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollable.bind("<Configure>", update_scroll)
        canvas.bind("<Configure>", update_scroll)

        def on_mousewheel(event):
            bbox = canvas.bbox("all")
            if not bbox:
                return "break"
            # Never scroll while everything already fits in view.
            if (bbox[3] - bbox[1]) <= canvas.winfo_height():
                return "break"
            canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
            return "break"

        def bind_mousewheel(widget):
            widget.bind("<MouseWheel>", on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel(child)

        check_buttons = {}

        def make_check_button(parent, is_checked, command):
            btn = tk.Button(
                parent, text="V" if is_checked else "",
                font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white",
                relief=tk.FLAT, bd=0, command=command
            )
            return btn

        def make_footer_check_row(parent, label_text, command):
            """A right-hand checkbox whose column lines up with the profile list's."""
            inner = tk.Frame(
                parent, bg=background_color,
                width=profile_col_width + column_gap + row_height, height=row_height
            )
            inner.pack(anchor=tk.CENTER)
            inner.pack_propagate(False)
            inner.grid_propagate(False)
            inner.grid_columnconfigure(0, minsize=profile_col_width)
            inner.grid_columnconfigure(1, minsize=row_height)

            label_cell = tk.Frame(inner, bg=background_color, width=profile_col_width, height=row_height)
            label_cell.grid(row=0, column=0, sticky=tk.EW, padx=(0, column_gap))
            label_cell.grid_propagate(False)
            tk.Label(
                label_cell, text=label_text, bg=background_color, fg=text_color,
                font=scale_font(("Arial", 10, "bold")), anchor=tk.E
            ).place(x=0, y=0, width=profile_col_width, height=row_height)

            box_cell = tk.Frame(inner, bg=background_color, width=row_height, height=row_height)
            box_cell.grid(row=0, column=1, sticky=tk.W)
            box_cell.grid_propagate(False)
            btn = make_check_button(box_cell, True, command)
            btn.place(x=0, y=0, width=row_height, height=row_height)
            return btn

        def sync_select_all_button():
            select_all_btn.config(text="V" if select_all_checked[0] else "")

        def on_profile_toggled(name):
            checked[name] = not checked[name]
            check_buttons[name].config(text="V" if checked[name] else "")
            # Only reflect the aggregate state here - toggling a single profile must
            # never cascade back onto the other rows.
            select_all_checked[0] = bool(names) and all(checked[n] for n in names)
            sync_select_all_button()

        def on_select_all_toggled():
            # This is the only entry point that cascades: checking it selects every
            # profile, unchecking it clears every profile.
            select_all_checked[0] = not select_all_checked[0]
            for name in names:
                checked[name] = select_all_checked[0]
                check_buttons[name].config(text="V" if checked[name] else "")
            sync_select_all_button()

        for name in names:
            row = tk.Frame(scrollable, bg=background_color, height=row_height)
            row.pack(side=tk.TOP, fill=tk.X, pady=row_pady)
            row.pack_propagate(False)
            # Keep the name + checkbox pair centered like the footer controls.
            row_inner = tk.Frame(row, bg=background_color, height=row_height)
            row_inner.pack(anchor=tk.CENTER, expand=True)
            row_inner.pack_propagate(False)
            row_inner.grid_propagate(False)
            row_inner.configure(width=profile_col_width + column_gap + row_height)
            row_inner.grid_columnconfigure(0, minsize=profile_col_width)
            row_inner.grid_columnconfigure(1, minsize=row_height)

            name_cell = tk.Frame(row_inner, bg=background_color, width=profile_col_width, height=row_height)
            name_cell.grid(row=0, column=0, sticky=tk.EW, padx=(0, column_gap))
            name_cell.grid_propagate(False)
            name_lbl = tk.Label(
                name_cell, text=name, font=scale_font(("Arial", 10, "bold")),
                bg=button_gray, fg="white", anchor=tk.CENTER, padx=int(5 * scaling_factor)
            )
            name_lbl.place(x=0, y=0, width=profile_col_width, height=row_height)
            # Hovering shows the full profile name when the fixed-width cell clips it.
            Tooltip(name_lbl, lambda n=name: n)

            check_cell = tk.Frame(row_inner, bg=background_color, width=row_height, height=row_height)
            check_cell.grid(row=0, column=1, sticky=tk.W)
            check_cell.grid_propagate(False)
            chk_btn = make_check_button(check_cell, True, lambda n=name: on_profile_toggled(n))
            chk_btn.place(x=0, y=0, width=row_height, height=row_height)
            check_buttons[name] = chk_btn

        select_all_btn = make_footer_check_row(select_all_frame, "Select All", on_select_all_toggled)

        if keep_frame is not None:
            def on_keep_toggled():
                keep_current[0] = not keep_current[0]
                keep_btn.config(text="V" if keep_current[0] else "")

            keep_btn = make_footer_check_row(keep_frame, "Keep Current Profiles", on_keep_toggled)

        if calibration_frame is not None:
            def on_calibration_toggled():
                include_calibration[0] = not include_calibration[0]
                calibration_btn.config(text="V" if include_calibration[0] else "")

            calibration_btn = make_footer_check_row(
                calibration_frame, f"{action_text} Controller Related Data", on_calibration_toggled
            )

        def on_action():
            selected = [name for name in names if checked[name]]
            calibration = include_calibration[0] if calibration_frame is not None else False
            # Profiles are optional: controller related data alone is a valid payload.
            if not selected and not calibration:
                self.custom_messagebox(
                    title,
                    "Please select at least one profile"
                    + (" or Controller Related Data." if calibration_frame is not None else "."),
                    type="warning",
                )
                dialog.grab_set()
                return
            if calibration and calibration_confirm_message:
                proceed = self.custom_messagebox(
                    title, calibration_confirm_message, type="yesno",
                    confirm_text="Proceed", cancel_text="Cancel"
                )
                dialog.grab_set()
                if not proceed:
                    # Cancel returns to this window with the option turned off.
                    include_calibration[0] = False
                    calibration_btn.config(text="")
                    return
            result["selected"] = selected
            result["keep"] = keep_current[0] if show_keep_current else None
            result["calibration"] = calibration
            dialog.destroy()

        def on_cancel(event=None):
            dialog.destroy()

        tk.Button(
            btn_frame, text=action_text, font=scale_font(("Arial", 11, "bold")),
            bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=on_action
        ).pack(side=tk.LEFT, padx=row_pady)
        tk.Button(
            btn_frame, text="Cancel", font=scale_font(("Arial", 11, "bold")),
            bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=on_cancel
        ).pack(side=tk.LEFT, padx=row_pady)

        dialog.bind("<Escape>", on_cancel)
        dialog.protocol("WM_DELETE_WINDOW", on_cancel)

        bind_mousewheel(dialog)
        dialog.update_idletasks()
        width = max(int(320 * scaling_factor), dialog.winfo_reqwidth() + column_gap * 2)
        height = dialog.winfo_reqheight()
        self.center_window_on_root(dialog, width, height)
        dialog.grab_set()
        update_scroll()
        self.root.wait_window(dialog)
        return result["selected"], result["keep"], result["calibration"]

    def init_settings_panel(self):
        parent = getattr(self, "scroll_content_frame", self.root)
        self.settings_frame = tk.Frame(parent, bg=background_color)
        self.settings_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(int(5 * scaling_factor), 0))

        def left_row(pady=None):
            row = tk.Frame(self.settings_frame, bg=background_color)
            if pady is None:
                pady = int(5 * scaling_factor)
            row.pack(side=tk.TOP, fill=tk.X, pady=pady)
            inner = tk.Frame(row, bg=background_color)
            inner.pack(side=tk.LEFT, anchor=tk.W)
            return inner

        def left_tab_row():
            row = tk.Frame(self.settings_frame, bg=background_color)
            row.pack(side=tk.TOP, fill=tk.X, pady=(int(18 * scaling_factor), 0))
            inner = tk.Frame(row, bg=background_color)
            inner.pack(side=tk.LEFT, anchor=tk.W)
            return inner

        row_profile = left_row(pady=(int(18 * scaling_factor), int(5 * scaling_factor)))
        tk.Label(row_profile, text="Profile:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        
        self.profile_button = tk.Button(
            row_profile,
            text=CONFIG.active_profile,
            font=scale_font(("Arial", 11, "bold")),
            bg=button_gray,
            fg="white",
            relief=tk.FLAT,
            bd=0,
            width=18,
            command=self.open_profile_popup
        )
        self.profile_button.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        # Hovering shows the full active-profile name when the fixed-width button clips it.
        Tooltip(self.profile_button, lambda b=self.profile_button: b.cget("text"))

        self.add_profile_btn = tk.Button(row_profile, text="Add", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_add_profile)
        self.add_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        self.rename_profile_btn = tk.Button(row_profile, text="Rename", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_rename_profile)
        self.rename_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
        
        self.import_profile_btn = tk.Button(row_profile, text="Import", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_import_profiles)
        self.import_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        self.export_profile_btn = tk.Button(row_profile, text="Export", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_export_profiles)
        self.export_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        self.reset_profile_btn = tk.Button(row_profile, text="Reset", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_reset_profile)
        self.reset_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        self.del_profile_btn = tk.Button(row_profile, text="Delete", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_delete_profile)
        self.del_profile_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
        self.assigned_apps_frame = tk.Frame(row_profile, bg=background_color)
        self.assigned_apps_frame.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
        self.refresh_assigned_apps_ui()

        self.profile_switch_trigger_frame = left_row(pady=int(5 * scaling_factor))
        self.refresh_profile_switching_combo_trigger_ui()

        row_global = left_row(pady=(int(18 * scaling_factor), int(5 * scaling_factor)))
        
        # Driver Switch
        tk.Label(row_global, text="Driver:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(2 * scaling_factor)))
        # MSIX can expose WinUHid only when a healthy copy was installed
        # separately.  It never bundles or installs the driver itself.
        _winuhid_available = packaged_winuhid_available()
        _driver_current = getattr(CONFIG, "driver_type", "WinUHid")
        _driver_preferred = getattr(
            CONFIG, "preferred_driver_type", _driver_current)
        # The first UI build happens before startup revalidation. Preserve a
        # configured WinUHid choice in the controls until that definitive check
        # completes; an early cached miss must not visually select ViGEmBus.
        _driver_opts = (["WinUHid", "ViGEmBus", "USBIP"]
                        if (not utils.is_packaged() or _winuhid_available
                            or _driver_preferred == "WinUHid")
                        else ["ViGEmBus", "USBIP"])
        if _driver_current not in _driver_opts:
            _driver_current = _driver_opts[0]
        self.driver_switch = ToggleSwitch(row_global, _driver_opts, _driver_opts, _driver_current, self.update_driver_type_setting, background_color)
        self.driver_switch.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        
        # Emu Mode
        tk.Label(row_global, text="Emu Mode:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
        
        initial_driver = getattr(CONFIG, "driver_type", "WinUHid")
        if initial_driver == "ViGEmBus":
            sim_options = ["Xbox360", "PS4"]
        elif initial_driver == "USBIP":
            sim_options = ["Switch1", "Switch2", "PS5"]
        else:
            sim_options = ["Xbox One", "PS4", "PS5"]
            
        self.sim_mode_switch = ToggleSwitch(row_global, sim_options, sim_options, getattr(CONFIG, "simulation_mode", "PS5"), self.update_sim_mode_setting, background_color)
        self.sim_mode_switch.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        
        # Layout
        tk.Label(row_global, text="Layout:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
        self.layout_switch = ToggleSwitch(row_global, ["Xbox", "Switch"], ["Xbox", "Switch"], CONFIG.abxy_mode, self.update_layout_setting, background_color)
        self.layout_switch.pack(side=tk.LEFT, padx=int(5 * scaling_factor))

        row_vibration = left_row()
        tk.Label(row_vibration, text="Rumble Mode:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(2 * scaling_factor)))
        self.rumble_mode_switch = ToggleSwitch(row_vibration, ["Xbox", "Switch"], ["Xbox", "Switch"], getattr(CONFIG, "rumble_mode", "Xbox"), self.update_rumble_mode_setting, background_color)
        self.rumble_mode_switch.pack(side=tk.LEFT, padx=int(5 * scaling_factor))
        self.audio_haptics_button = tk.Button(row_vibration, text="Audio Haptics Settings", command=lambda: self.open_audio_haptics_settings(self.audio_haptics_button), font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, activebackground=highlight_color, padx=int(10 * scaling_factor))
        self.audio_haptics_button.pack(side=tk.LEFT, padx=(int(10 * scaling_factor), 0))
        self.impulse_trigger_button = tk.Button(row_vibration, text="Impulse Trigger Settings", command=lambda: self.open_impulse_trigger_settings(self.impulse_trigger_button), font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, activebackground=highlight_color, padx=int(10 * scaling_factor))
        self.update_dynamic_rumble_mode_options()

        self.strength_label = tk.Label(row_vibration, text="Strength:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.strength_label.pack(side=tk.LEFT, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
        self.vibration_strength_scale = tk.Scale(row_vibration, from_=0, to=10, resolution=1, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=background_color, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=self.update_vibration_strength)
        self.vibration_strength_scale.set(getattr(CONFIG, "vibration_strength", 5))
        self.vibration_strength_scale.pack(side=tk.LEFT)

        self.vibration_frequency_label = tk.Label(row_vibration, text="Frequency:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.vibration_frequency_scale = tk.Scale(row_vibration, from_=1, to=10, resolution=1, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=background_color, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=self.update_vibration_frequency)
        self.vibration_frequency_scale.set(getattr(CONFIG, "vibration_frequency", 10))

        self.delay_label = tk.Label(row_vibration, text="Delay:", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.delay_label.pack(side=tk.LEFT, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
        
        def validate_numeric(char):
            return char.isdigit() or char == ""
        vcmd = (self.root.register(validate_numeric), '%S')
        
        self.rumble_delay_entry = tk.Entry(row_vibration, width=4, bg=button_gray, fg=text_color, insertbackground=text_color, bd=0, relief=tk.FLAT, font=scale_font(("Arial", 11, "bold")), justify=tk.CENTER, validate="key", validatecommand=vcmd)
        self.rumble_delay_entry.insert(0, str(getattr(CONFIG, "rumble_delay_ms", 0)))
        self.rumble_delay_entry.pack(side=tk.LEFT, padx=int(2 * scaling_factor))
        self.delay_ms_label = tk.Label(row_vibration, text="ms", bg=background_color, fg=text_color, font=scale_font(("Arial", 11, "bold")))
        self.delay_ms_label.pack(side=tk.LEFT, padx=(0, int(10 * scaling_factor)))
        
        self.rumble_delay_entry.bind("<KeyRelease>", self.on_rumble_delay_changed)
        self.update_rumble_mode_ui(getattr(CONFIG, "rumble_mode", "Xbox"))

        row_tabs = left_tab_row()
        self.settings_tab_buttons = {}
        self.settings_tab_specs = [
            ("controller_mapping", "Controller Mapping"),
            ("in_app_gyro_mode_mapping", "Mode Shift Mapping"),
            ("gyro_passthrough", "Gyro Settings"),
        ]
        for idx, (tab_id, label) in enumerate(self.settings_tab_specs):
            frame = tk.Frame(row_tabs, bg=button_gray)
            frame.pack(side=tk.LEFT, padx=(0 if idx == 0 else int(2 * scaling_factor), int(2 * scaling_factor)))
            btn = tk.Button(
                frame,
                text=label,
                width=max(8, len(label) + 1),
                font=scale_font(("Arial", 11, "bold")),
                bg=button_gray,
                fg=text_color,
                relief=tk.FLAT,
                bd=0,
                highlightthickness=0,
                command=lambda t=tab_id: self.show_settings_tab(t)
            )
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            self.settings_tab_buttons[tab_id] = (btn, frame)

        self.tab_content_frame = tk.Frame(self.settings_frame, bg=tab_black, padx=int(8 * scaling_factor), pady=int(3 * scaling_factor))
        self.tab_content_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.controller_mapping_frame = tk.Frame(self.tab_content_frame, bg=tab_black)
        self.in_app_gyro_mode_mapping_frame = tk.Frame(self.tab_content_frame, bg=tab_black)

        shared_frame = tk.LabelFrame(self.controller_mapping_frame, text=" Shared Buttons & Joysticks ", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold")), bd=1, relief=tk.GROOVE, padx=int(5 * scaling_factor), pady=int(5 * scaling_factor))
        shared_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor), padx=(int(5 * scaling_factor), 0))

        def shared_mapping_row():
            row = tk.Frame(shared_frame, bg=tab_black)
            row.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
            return row

        row_shared_1 = shared_mapping_row()
        for key, label in [("zl", "ZL:"), ("l", "L:"), ("zr", "ZR:"), ("r", "R:")]:
            self.create_mapping_widget(row_shared_1, key, label)

        row_shared_2 = shared_mapping_row()
        for key, label in [("minus", "Minus:"), ("plus", "Plus:"), ("capt", "Capture:"), ("home", "Home:"), ("c", "Chat:")]:
            self.create_mapping_widget(row_shared_2, key, label)

        row_shared_3 = shared_mapping_row()
        self.create_joystick_mapping_widget(row_shared_3, "l_joystick", "L Joystick:")
        self.create_mapping_widget(row_shared_3, "l_stk", "L Joystick Click:")
        self.create_joystick_mapping_widget(row_shared_3, "r_joystick", "R Joystick:")
        self.create_mapping_widget(row_shared_3, "r_stk", "R Joystick Click:")
        self.joystick_deadzone_button = tk.Button(
            row_shared_3, text="Joystick Deadzone Settings",
            command=lambda: self.open_joystick_deadzone_settings(self.joystick_deadzone_button),
            font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color,
            relief=tk.FLAT, bd=0, activebackground=highlight_color,
            padx=int(10 * scaling_factor))
        self.joystick_deadzone_button.pack(side=tk.LEFT, padx=(int(10 * scaling_factor), 0))

        row_shared_4 = shared_mapping_row()
        for key, label in [("a", "A:"), ("b", "B:"), ("x", "X:"), ("y", "Y:")]:
            self.create_mapping_widget(row_shared_4, key, label)

        row_shared_5 = shared_mapping_row()
        for key, label in [("up", "Up:"), ("down", "Down:"), ("left", "Left:"), ("right", "Right:")]:
            self.create_mapping_widget(row_shared_5, key, label)

        row_pro = tk.Frame(self.controller_mapping_frame, bg=tab_black); row_pro.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(row_pro, text="Pro Controller Back Buttons:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        for key, label in [("gl", "GL:"), ("gr", "GR:")]:
            self.create_mapping_widget(row_pro, key, label)

        row_jc = tk.Frame(self.controller_mapping_frame, bg=tab_black); row_jc.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(row_jc, text="Joy-con Rail Buttons:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        for key, label in [("sll", "Left SL:"), ("srl", "Left SR:"), ("slr", "Right SL:"), ("srr", "Right SR:")]:
            self.create_mapping_widget(row_jc, key, label)

        row_ir = tk.Frame(self.controller_mapping_frame, bg=tab_black); row_ir.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(row_ir, text="Joy-con IR Sensor:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        self.joycon_ir_left_button = tk.Button(row_ir, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, command=lambda: self.open_joycon_ir_sensor_settings("left", self.joycon_ir_left_button))
        self.joycon_ir_left_button.pack(side=tk.LEFT, padx=int(3 * scaling_factor))
        self.joycon_ir_right_button = tk.Button(row_ir, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, command=lambda: self.open_joycon_ir_sensor_settings("right", self.joycon_ir_right_button))
        self.joycon_ir_right_button.pack(side=tk.LEFT, padx=int(3 * scaling_factor))
        self.refresh_joycon_ir_sensor_buttons()

        row_gc = tk.Frame(self.controller_mapping_frame, bg=tab_black); row_gc.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(row_gc, text="GameCube Controller:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        
        self.gc_trigger_calib_btn = tk.Button(row_gc, text="Trigger Calibration", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_gc_trigger_calib_clicked)
        self.gc_trigger_calib_btn.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), int(10 * scaling_factor)))

        tk.Label(row_gc, text="Analog Trigger 100%:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(5 * scaling_factor), int(2 * scaling_factor)))
        
        self.gc_trigger_labels = ["Hair Trigger", "Before Click", "Fully Clicked"]
        self.gc_trigger_values = ["Hair Trigger", "100% at Bump", "100% at Max"]
        
        self.gc_trigger_combo = ttk.Combobox(row_gc, values=self.gc_trigger_labels, font=scale_font(("Arial", 11, "bold")), state="readonly", width=12, justify="center")
        
        current_val = getattr(CONFIG, "gc_trigger_mode", "100% at Bump")
        try:
            idx = self.gc_trigger_values.index(current_val)
            self.gc_trigger_combo.set(self.gc_trigger_labels[idx])
        except ValueError:
            self.gc_trigger_combo.set(self.gc_trigger_labels[1])
            
        self.gc_click_map_frame = tk.Frame(row_gc, bg=tab_black)
        self.create_mapping_widget(self.gc_click_map_frame, "gc_l_click", "L Click:")
        self.create_mapping_widget(self.gc_click_map_frame, "gc_r_click", "R Click:")

        def on_gc_trigger_combo_selected(event):
            selected_label = self.gc_trigger_combo.get()
            try:
                idx = self.gc_trigger_labels.index(selected_label)
                val = self.gc_trigger_values[idx]
                self.update_gc_trigger_mode_setting(val)
                if val == "100% at Max":
                    self.gc_click_map_frame.pack_forget()
                else:
                    self.gc_click_map_frame.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), 0))
            except ValueError:
                pass
                
        self.gc_trigger_combo.bind("<<ComboboxSelected>>", on_gc_trigger_combo_selected)
        self.gc_trigger_combo.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        if current_val != "100% at Max":
            self.gc_click_map_frame.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), 0))

        gyro_mapping_scope = "in_app_gyro_mode_mappings"
        gyro_actions_row = tk.Frame(self.in_app_gyro_mode_mapping_frame, bg=tab_black)
        gyro_actions_row.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Button(gyro_actions_row, text="Copy From Controller Mapping", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_use_default_controller_mapping_for_gyro_mode).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(2 * scaling_factor)))
        tk.Button(gyro_actions_row, text="Reset", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=self.on_reset_in_app_gyro_mode_mapping).pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        gyro_shared_frame = tk.LabelFrame(self.in_app_gyro_mode_mapping_frame, text=" Shared Buttons & Joysticks ", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold")), bd=1, relief=tk.GROOVE, padx=int(5 * scaling_factor), pady=int(5 * scaling_factor))
        gyro_shared_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor), padx=(int(5 * scaling_factor), 0))

        def gyro_shared_mapping_row():
            row = tk.Frame(gyro_shared_frame, bg=tab_black)
            row.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
            return row

        gyro_row_shared_1 = gyro_shared_mapping_row()
        for key, label in [("zl", "ZL:"), ("l", "L:"), ("zr", "ZR:"), ("r", "R:")]:
            self.create_mapping_widget(gyro_row_shared_1, key, label, gyro_mapping_scope)

        gyro_row_shared_2 = gyro_shared_mapping_row()
        for key, label in [("minus", "Minus:"), ("plus", "Plus:"), ("capt", "Capture:"), ("home", "Home:"), ("c", "Chat:")]:
            self.create_mapping_widget(gyro_row_shared_2, key, label, gyro_mapping_scope)

        gyro_row_shared_3 = gyro_shared_mapping_row()
        self.create_joystick_mapping_widget(gyro_row_shared_3, "l_joystick", "L Joystick:", gyro_mapping_scope)
        self.create_mapping_widget(gyro_row_shared_3, "l_stk", "L Joystick Click:", gyro_mapping_scope)
        self.create_joystick_mapping_widget(gyro_row_shared_3, "r_joystick", "R Joystick:", gyro_mapping_scope)
        self.create_mapping_widget(gyro_row_shared_3, "r_stk", "R Joystick Click:", gyro_mapping_scope)

        gyro_row_shared_4 = gyro_shared_mapping_row()
        for key, label in [("a", "A:"), ("b", "B:"), ("x", "X:"), ("y", "Y:")]:
            self.create_mapping_widget(gyro_row_shared_4, key, label, gyro_mapping_scope)

        gyro_row_shared_5 = gyro_shared_mapping_row()
        for key, label in [("up", "Up:"), ("down", "Down:"), ("left", "Left:"), ("right", "Right:")]:
            self.create_mapping_widget(gyro_row_shared_5, key, label, gyro_mapping_scope)

        gyro_row_pro = tk.Frame(self.in_app_gyro_mode_mapping_frame, bg=tab_black); gyro_row_pro.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(gyro_row_pro, text="Pro Controller Back Buttons:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        for key, label in [("gl", "GL:"), ("gr", "GR:")]:
            self.create_mapping_widget(gyro_row_pro, key, label, gyro_mapping_scope)

        gyro_row_jc = tk.Frame(self.in_app_gyro_mode_mapping_frame, bg=tab_black); gyro_row_jc.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(gyro_row_jc, text="Joy-con Rail Buttons:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        for key, label in [("sll", "Left SL:"), ("srl", "Left SR:"), ("slr", "Right SL:"), ("srr", "Right SR:")]:
            self.create_mapping_widget(gyro_row_jc, key, label, gyro_mapping_scope)

        gyro_row_ir = tk.Frame(self.in_app_gyro_mode_mapping_frame, bg=tab_black); gyro_row_ir.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(gyro_row_ir, text="Joy-con IR Sensor:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))
        self.gyro_joycon_ir_left_button = tk.Button(gyro_row_ir, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, command=lambda: self.open_joycon_ir_sensor_settings("left", self.gyro_joycon_ir_left_button, gyro_mapping_scope))
        self.gyro_joycon_ir_left_button.pack(side=tk.LEFT, padx=int(3 * scaling_factor))
        self.gyro_joycon_ir_right_button = tk.Button(gyro_row_ir, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg=text_color, relief=tk.FLAT, bd=0, command=lambda: self.open_joycon_ir_sensor_settings("right", self.gyro_joycon_ir_right_button, gyro_mapping_scope))
        self.gyro_joycon_ir_right_button.pack(side=tk.LEFT, padx=int(3 * scaling_factor))
        self.refresh_joycon_ir_sensor_buttons()

        gyro_row_gc = tk.Frame(self.in_app_gyro_mode_mapping_frame, bg=tab_black); gyro_row_gc.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        tk.Label(gyro_row_gc, text="GameCube Controller:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(5 * scaling_factor)))

        tk.Label(gyro_row_gc, text="Analog Trigger 100%:", bg=tab_black, fg=text_color, font=scale_font(("Arial", 11, "bold"))).pack(side=tk.LEFT, padx=(int(5 * scaling_factor), int(2 * scaling_factor)))
        self.gyro_gc_trigger_combo = ttk.Combobox(gyro_row_gc, values=self.gc_trigger_labels, font=scale_font(("Arial", 11, "bold")), state="readonly", width=12, justify="center")
        gyro_current_val = CONFIG.get_scoped_category_setting("gc_trigger_mode", "Hair Trigger", gyro_mapping_scope)
        try:
            idx = self.gc_trigger_values.index(gyro_current_val)
            self.gyro_gc_trigger_combo.set(self.gc_trigger_labels[idx])
        except ValueError:
            self.gyro_gc_trigger_combo.set(self.gc_trigger_labels[0])

        self.gyro_gc_click_map_frame = tk.Frame(gyro_row_gc, bg=tab_black)
        self.create_mapping_widget(self.gyro_gc_click_map_frame, "gc_l_click", "L Click:", gyro_mapping_scope)
        self.create_mapping_widget(self.gyro_gc_click_map_frame, "gc_r_click", "R Click:", gyro_mapping_scope)

        def on_gyro_gc_trigger_combo_selected(event):
            selected_label = self.gyro_gc_trigger_combo.get()
            try:
                idx = self.gc_trigger_labels.index(selected_label)
                val = self.gc_trigger_values[idx]
                CONFIG.set_scoped_category_setting("gc_trigger_mode", val, gyro_mapping_scope)
                CONFIG.save_config()
                if val == "100% at Max":
                    self.gyro_gc_click_map_frame.pack_forget()
                else:
                    self.gyro_gc_click_map_frame.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), 0))
            except ValueError:
                pass

        self.gyro_gc_trigger_combo.bind("<<ComboboxSelected>>", on_gyro_gc_trigger_combo_selected)
        self.gyro_gc_trigger_combo.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        if gyro_current_val != "100% at Max":
            self.gyro_gc_click_map_frame.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), 0))

    def on_use_default_controller_mapping_for_gyro_mode(self):
        CONFIG.copy_controller_mapping_to_in_app_gyro_mode_mapping()
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()

    def on_reset_in_app_gyro_mode_mapping(self):
        CONFIG.reset_in_app_gyro_mode_mapping()
        mapping_keys = [
            "home", "capt", "c", "plus", "minus", "a", "b", "x", "y",
            "up", "down", "left", "right", "zl", "l", "zr", "r",
            "l_stk", "r_stk", "gl", "gr", "sll", "srl", "slr", "srr",
            "gc_l_click", "gc_r_click"
        ]
        for key in mapping_keys:
            CONFIG.set_mapping_setting_scoped(f"{key}_in_app_gyro_simul", "None", None)
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()

    def show_settings_tab(self, tab_id):
        self.settings_active_tab = tab_id
        for key, widgets in getattr(self, "settings_tab_buttons", {}).items():
            btn, frame = widgets
            is_active = key == tab_id
            frame.config(bg=tab_black if is_active else button_gray)
            btn.config(bg=tab_black if is_active else button_gray, fg=text_color)

        for frame_name in ("controller_mapping_frame", "in_app_gyro_mode_mapping_frame", "djg_frame", "gyro_frame", "comp_frame"):
            frame = getattr(self, frame_name, None)
            if frame is not None:
                frame.pack_forget()

        if tab_id == "controller_mapping":
            self.controller_mapping_frame.pack(side=tk.TOP, fill=tk.X)
        elif tab_id == "in_app_gyro_mode_mapping":
            self.in_app_gyro_mode_mapping_frame.pack(side=tk.TOP, fill=tk.X)
        elif tab_id == "gyro_passthrough":
            # Top-to-bottom: In-app Gyro Mode, Dual Joy-con Gyro (DJG), Gyro Pass-Through
            self.gyro_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
            if getattr(CONFIG, 'simulation_mode', '') != "Switch1":
                self.djg_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
            self.comp_frame.pack(side=tk.TOP, fill=tk.X, pady=int(5 * scaling_factor))
        # Refresh the now-active mapping tab so In-app Gyro sync from the other
        # scope (synced at config level) is reflected in the comboboxes.
        if tab_id in ("controller_mapping", "in_app_gyro_mode_mapping"):
            self._refresh_mapping_comboboxes()
            self.refresh_joycon_ir_sensor_buttons()
        try:
            self.root.update_idletasks()
        except Exception:
            pass
        self._queue_width_reconcile(0)

    def open_audio_haptics_settings(self, anchor_widget):
        if self._toggle_joystick_popup(anchor_widget):
            return
        popup = self._create_joystick_option_popup(anchor_widget, defer_place=True)

        content_frame = tk.Frame(popup, bg=background_color)
        content_frame.pack(fill=tk.BOTH, expand=True, padx=int(5 * scaling_factor), pady=int(5 * scaling_factor))

        def update_audio_haptics(val):
            CONFIG.audio_haptics_enabled = val
            CONFIG.save_config()
            if hasattr(self, 'current_controllers'):
                for vc in getattr(self, 'current_controllers', []):
                    if vc is not None and getattr(vc, 'mode', '') == "PS5" and getattr(CONFIG, "driver_type", "WinUHid") == "USBIP":
                        try:
                            vc._setup_vg_controller()
                        except Exception as e:
                            pass

        def update_adaptive_triggers(val):
            CONFIG.adaptive_triggers_enabled = val
            CONFIG.save_config()

        # Use a shared, natural-width grid column instead of Label.width.
        # Label.width is character-cell based and created asymmetric visual
        # padding with proportional bold fonts.
        audio_label = tk.Label(content_frame, text="Audio Haptics:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        audio_label.grid(row=0, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)), pady=(0, int(15 * scaling_factor)))
        ToggleSwitch(content_frame, ["On", "Off"], [True, False], getattr(CONFIG, "audio_haptics_enabled", True), update_audio_haptics, background_color).grid(row=0, column=1, sticky=tk.W, pady=(0, int(15 * scaling_factor)))

        adaptive_label = tk.Label(content_frame, text="Adaptive Triggers:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        adaptive_label.grid(row=1, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)))
        ToggleSwitch(content_frame, ["On", "Off"], [True, False], getattr(CONFIG, "adaptive_triggers_enabled", True), update_adaptive_triggers, background_color).grid(row=1, column=1, sticky=tk.W)

        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget)
        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def open_impulse_trigger_settings(self, anchor_widget):
        if self._toggle_joystick_popup(anchor_widget):
            return
        popup = self._create_joystick_option_popup(anchor_widget, defer_place=True)

        content_frame = tk.Frame(popup, bg=background_color)
        content_frame.pack(fill=tk.BOTH, expand=True, padx=int(5 * scaling_factor), pady=int(5 * scaling_factor))

        def clear_active_xbox_impulses():
            for vc in VIRTUAL_CONTROLLERS:
                if (vc is not None and getattr(vc, 'mode', '') == "Xbox One"
                        and getattr(vc, 'driver_type', '') == "WinUHid"):
                    try:
                        vc.clear_xbox_impulse_triggers()
                    except Exception:
                        pass

        def update_impulse_enabled(value):
            CONFIG.impulse_trigger_enabled = value
            CONFIG.save_config()
            if not value:
                clear_active_xbox_impulses()

        def update_dynamic_frequency(value):
            CONFIG.impulse_trigger_dynamic_frequency = value
            CONFIG.save_config()
            refresh_frequency_visibility()

        def update_fixed_frequency(value):
            CONFIG.impulse_trigger_frequency = int(float(value))
            CONFIG.save_config()

        def update_impulse_strength(value):
            CONFIG.impulse_trigger_strength = int(float(value))
            CONFIG.save_config()

        def refresh_frequency_visibility():
            if getattr(CONFIG, 'impulse_trigger_dynamic_frequency', True):
                frequency_label.grid_remove()
                frequency_scale.grid_remove()
            else:
                frequency_label.grid()
                frequency_scale.grid()
            popup.update_idletasks()
            self._place_popup_within_root_bounds(popup, anchor_widget)

        # A shared two-column grid gives a natural-width title column: its
        # longest label starts at the real popup padding, while all titles
        # still share a right edge and all controls share a left edge.
        impulse_label = tk.Label(content_frame, text="Impulse Trigger:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        impulse_label.grid(row=0, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)), pady=(0, int(15 * scaling_factor)))
        ToggleSwitch(content_frame, ["On", "Off"], [True, False], getattr(CONFIG, 'impulse_trigger_enabled', True), update_impulse_enabled, background_color).grid(row=0, column=1, sticky=tk.W, pady=(0, int(15 * scaling_factor)))

        dynamic_label = tk.Label(content_frame, text="Dynamic Frequency:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        dynamic_label.grid(row=1, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)))
        ToggleSwitch(content_frame, ["On", "Off"], [True, False], getattr(CONFIG, 'impulse_trigger_dynamic_frequency', True), update_dynamic_frequency, background_color).grid(row=1, column=1, sticky=tk.W)

        strength_label = tk.Label(content_frame, text="Strength:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        strength_label.grid(row=2, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)), pady=(int(15 * scaling_factor), 0))
        strength_scale = tk.Scale(content_frame, from_=1, to=10, resolution=1, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=background_color, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=update_impulse_strength)
        strength_scale.set(getattr(CONFIG, 'impulse_trigger_strength', 5))
        strength_scale.grid(row=2, column=1, sticky=tk.W, pady=(int(15 * scaling_factor), 0))

        frequency_label = tk.Label(content_frame, text="Frequency:", font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, anchor="e")
        frequency_label.grid(row=3, column=0, sticky=tk.E, padx=(0, int(5 * scaling_factor)), pady=(int(15 * scaling_factor), 0))
        frequency_scale = tk.Scale(content_frame, from_=1, to=10, resolution=1, orient=tk.HORIZONTAL, length=int(120 * scaling_factor), bg=background_color, fg=text_color, troughcolor=button_gray, activebackground=highlight_color, highlightthickness=0, bd=0, sliderrelief=tk.FLAT, sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor), font=scale_font(("Arial", 11, "bold")), command=update_fixed_frequency)
        frequency_scale.set(getattr(CONFIG, 'impulse_trigger_frequency', 10))
        frequency_scale.grid(row=3, column=1, sticky=tk.W, pady=(int(15 * scaling_factor), 0))

        refresh_frequency_visibility()
        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def open_joystick_deadzone_settings(self, anchor_widget):
        """Open the Profile × Emu Mode physical joystick deadzone editor."""
        if self._toggle_joystick_popup(anchor_widget):
            return
        popup = self._create_joystick_option_popup(anchor_widget, defer_place=True)
        profile_name = CONFIG.active_profile
        category = CONFIG.get_current_category()
        content = tk.Frame(popup, bg=background_color)
        content.pack(fill=tk.BOTH, expand=True, padx=int(5 * scaling_factor), pady=int(5 * scaling_factor))
        syncing = {"value": False, "dirty": False}
        rows = {}
        # Keep the link icon at the exact former Entry-based size. Sliders are taller
        # than the old controls and must not enlarge this button.
        icon_images_by_height = {}
        popup.joystick_deadzone_icon_images = icon_images_by_height

        icon_size_reference = tk.Entry(
            content, width=3, font=scale_font(("Arial", 11, "bold")), bd=0)
        previous_entry_height = icon_size_reference.winfo_reqheight()
        icon_size_reference.destroy()

        def get_icon_images(entry_height):
            icon_height = max(1, int(round(entry_height * 0.8)))
            if icon_height not in icon_images_by_height:
                icon_images_by_height[icon_height] = {}
                for icon_name in ("link", "unlink"):
                    image = Image.open(get_resource(f"images/{icon_name}.png"))
                    image = image.resize((icon_height, icon_height), Image.Resampling.LANCZOS)
                    icon_images_by_height[icon_height][icon_name] = ImageTk.PhotoImage(image)
            return icon_images_by_height[icon_height]

        def commit_row(family, side=None):
            row = rows[family]
            selected = ("left", "right") if side is None else (side,)
            changed = False
            for current_side in selected:
                CONFIG.set_joystick_deadzone_percent(
                    family, current_side, row[current_side].get(), profile_name, category)
                changed = True
            values = CONFIG.get_joystick_deadzone_settings(profile_name, category)[family]
            syncing["value"] = True
            row["left"].set(values["left"])
            row["right"].set(values["right"])
            syncing["value"] = False
            syncing["dirty"] = syncing["dirty"] or changed
            return changed

        def sync_from_slider(family, side, value):
            if syncing["value"]:
                return
            CONFIG.set_joystick_deadzone_percent(family, side, int(float(value)), profile_name, category)
            values = CONFIG.get_joystick_deadzone_settings(profile_name, category)[family]
            if values["linked"]:
                other = "right" if side == "left" else "left"
                syncing["value"] = True
                rows[family][other].set(values[other])
                syncing["value"] = False
            syncing["dirty"] = True

        def toggle_link(family):
            values = CONFIG.get_joystick_deadzone_settings(profile_name, category)[family]
            values = CONFIG.set_joystick_deadzone_linked(family, not values["linked"], profile_name, category)
            syncing["value"] = True
            rows[family]["left"].set(values["left"])
            rows[family]["right"].set(values["right"])
            syncing["value"] = False
            rows[family]["refresh_link"]()
            syncing["dirty"] = True

        def commit_all():
            for family in rows:
                commit_row(family)
            if syncing["dirty"]:
                CONFIG.save_config()
                syncing["dirty"] = False

        for grid_row, (family, title) in enumerate((
                ("pro_controller", "Pro Controller:"),
                ("joycon", "Joy-Con:"),
                ("nso_gamecube_controller", "NSO GameCube Controller:"))):
            row_pady = (0, int(10 * scaling_factor)) if grid_row < 2 else (0, 0)
            values = CONFIG.get_joystick_deadzone_settings(profile_name, category)[family]
            tk.Label(content, text=title, bg=background_color, fg=text_color,
                     font=scale_font(("Arial", 11, "bold")), anchor=tk.E).grid(
                         row=grid_row, column=0, sticky=tk.E,
                         padx=(0, int(8 * scaling_factor)), pady=row_pady)
            tk.Label(content, text="L Joystick:", bg=background_color, fg=text_color,
                     font=scale_font(("Arial", 11, "bold")), anchor=tk.E).grid(row=grid_row, column=1, sticky=tk.E)
            left_var, right_var = tk.IntVar(value=values["left"]), tk.IntVar(value=values["right"])
            rows[family] = {"left": left_var, "right": right_var}
            slider_options = {
                "from_": 0, "to": 100, "resolution": 1, "orient": tk.HORIZONTAL,
                "length": int(120 * scaling_factor), "bg": background_color,
                "fg": text_color, "troughcolor": button_gray,
                "activebackground": highlight_color, "highlightthickness": 0,
                "bd": 0, "sliderrelief": tk.FLAT,
                "sliderlength": int(15 * scaling_factor), "width": int(15 * scaling_factor),
                "font": scale_font(("Arial", 10, "bold")),
            }
            left = tk.Scale(
                content, variable=left_var,
                command=lambda value, f=family: sync_from_slider(f, "left", value),
                **slider_options)
            left.grid(row=grid_row, column=2, sticky=tk.W, padx=(int(4 * scaling_factor), 0))
            icon_images = get_icon_images(previous_entry_height)
            link_button = tk.Button(content, image=icon_images["unlink"], bg=background_color,
                                    activebackground=background_color, relief=tk.FLAT, bd=0,
                                    highlightthickness=0, cursor="hand2", padx=0, pady=0)
            # grid's default placement is centered; sticky only accepts n/e/s/w.
            link_button.grid(row=grid_row, column=3, padx=int(8 * scaling_factor))
            tk.Label(content, text="R Joystick:", bg=background_color, fg=text_color,
                     font=scale_font(("Arial", 11, "bold")), anchor=tk.E).grid(row=grid_row, column=4, sticky=tk.E)
            right = tk.Scale(
                content, variable=right_var,
                command=lambda value, f=family: sync_from_slider(f, "right", value),
                **slider_options)
            right.grid(row=grid_row, column=5, sticky=tk.W, padx=(int(4 * scaling_factor), 0))
            def refresh_link(f=family, button=link_button):
                linked = CONFIG.get_joystick_deadzone_settings(profile_name, category)[f]["linked"]
                button.config(image=icon_images["link" if linked else "unlink"])
            rows[family]["refresh_link"] = refresh_link
            refresh_link()
            link_button.config(command=lambda f=family: toggle_link(f))
            # Every cell in this row must reserve the same vertical padding.
            # Otherwise only the controller label is shifted by the row gap.
            for widget in content.grid_slaves(row=grid_row):
                widget.grid_configure(pady=row_pady)

        self.joystick_deadzone_popup_commit = commit_all
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget)
        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def _joycon_ir_popup_layout(self, popup):
        """The same two-column geometry used by the In-app Gyro popup."""
        content = tk.Frame(popup, bg=background_color)
        content.pack(side=tk.TOP, anchor=tk.CENTER)
        control_font = scale_font(("Arial", 10, "bold"))
        measure = tkFont.Font(font=control_font)
        control_width = measure.measure("0" * 14) + int(18 * scaling_factor)
        control_height = measure.metrics("linespace") + int(10 * scaling_factor)
        rows = []

        def row(label_text, pady_top=0):
            index = len(rows)
            label = tk.Label(content, text=label_text, bg=background_color, fg=text_color,
                             font=scale_font(("Arial", 11, "bold")), anchor=tk.E)
            cell = tk.Frame(content, bg=background_color, width=control_width,
                            height=control_height)
            cell.grid_propagate(False)
            label.grid(row=index, column=0, sticky=tk.E,
                       padx=(0, int(5 * scaling_factor)), pady=(pady_top, 0))
            cell.grid(row=index, column=1, sticky=tk.W, pady=(pady_top, 0))
            rows.append(label)
            return cell

        def finalize():
            popup.update_idletasks()
            label_width = max((item.winfo_reqwidth() for item in rows), default=0)
            content.grid_columnconfigure(0, minsize=label_width)
            content.grid_columnconfigure(1, minsize=control_width)

        return row, finalize, control_font, control_width, control_height

    def _close_joycon_ir_switch_input_popup(self):
        popup = getattr(self, "joycon_ir_switch_input_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.joycon_ir_switch_input_popup = None
        self.joycon_ir_switch_input_popup_anchor = None
        bind_id = getattr(self, "joycon_ir_switch_input_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass
        self.joycon_ir_switch_input_popup_bind_id = None

    def _open_joycon_ir_switch_input_popup(self, anchor_widget, selected, on_change):
        """IR Mouse uses the exact multi-select behaviour of Trigger Deadzone."""
        existing = getattr(self, "joycon_ir_switch_input_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "joycon_ir_switch_input_popup_anchor", None) is anchor_widget:
            self._close_joycon_ir_switch_input_popup()
            return
        self._close_joycon_ir_switch_input_popup()
        spacing = int(10 * scaling_factor)
        gap = int(5 * scaling_factor)
        font = scale_font(("Arial", 9, "bold"))
        measure = tkFont.Font(font=font)
        selected = set(normalize_dampening_inputs(selected))
        button_width = max(measure.measure(back_button_label(token)) for token in SWITCH_INPUT_DAMPENING_OPTIONS) + int(16 * scaling_factor)
        button_height = measure.metrics("linespace") + int(10 * scaling_factor)
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID,
                         padx=int(8 * scaling_factor), pady=spacing)
        self.joycon_ir_switch_input_popup = popup
        self.joycon_ir_switch_input_popup_anchor = anchor_widget
        block = tk.Frame(popup, bg=background_color)
        block.pack(side=tk.TOP, anchor=tk.W)
        # Keep the Trigger Deadzone matrix and toggle semantics intact.  Empty is
        # represented by the anchor text "None", not by an extra option cell.
        from config import BACK_BUTTON_CATEGORIES
        columns = dict(BACK_BUTTON_CATEGORIES)["Switch Input"]
        button_refs = {}

        def set_button_state(token):
            cell, btn = button_refs[token]
            is_selected = token in selected
            border = int(2 * scaling_factor) if is_selected else 0
            cell.config(bg=highlight_color if is_selected else background_color)
            btn.place(x=border, y=border, width=button_width - border * 2,
                      height=button_height - border * 2)

        def toggle_token(token):
            if token in selected:
                selected.remove(token)
            else:
                selected.add(token)
            ordered = [item for item in SWITCH_INPUT_DAMPENING_OPTIONS if item in selected]
            on_change(ordered)
            set_button_state(token)

        for col_index, column in enumerate(columns):
            for row_index, token in enumerate(column):
                selected_now = token in selected
                cell = tk.Frame(block, bg=highlight_color if selected_now else background_color,
                                width=button_width, height=button_height)
                cell.grid(row=row_index, column=col_index, padx=(0, gap), pady=(0, gap), sticky="nsew")
                cell.grid_propagate(False)
                border = int(2 * scaling_factor) if selected_now else 0
                btn = tk.Button(cell, text=back_button_label(token), font=font, bg=button_gray,
                                fg="white", relief=tk.FLAT, bd=0, highlightthickness=0,
                                activebackground=highlight_color, activeforeground="white",
                                command=lambda value=token: toggle_token(value))
                button_refs[token] = (cell, btn)
                set_button_state(token)
        popup.place(in_=self.root, x=-10000, y=-10000)
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget)

        def close_if_outside(event):
            current = getattr(self, "joycon_ir_switch_input_popup", None)
            if current is None or not current.winfo_exists():
                self._close_joycon_ir_switch_input_popup()
                return
            if self._event_in_widget(current, event) or self._event_in_widget(anchor_widget, event):
                return
            # Clicking in the owning IR Mouse popup is not outside its parent, but it
            # should dismiss the previous selector before another control is used.
            self._close_joycon_ir_switch_input_popup()

        self.joycon_ir_switch_input_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    def refresh_joycon_ir_sensor_buttons(self):
        button_specs = (
            (None, "left", getattr(self, "joycon_ir_left_button", None)),
            (None, "right", getattr(self, "joycon_ir_right_button", None)),
            ("in_app_gyro_mode_mappings", "left", getattr(self, "gyro_joycon_ir_left_button", None)),
            ("in_app_gyro_mode_mappings", "right", getattr(self, "gyro_joycon_ir_right_button", None)),
        )
        for mapping_scope, side, button in button_specs:
            if button is not None:
                value = CONFIG.get_joycon_ir_sensor_settings_scoped(side, scope=mapping_scope).get("function", "Default")
                if value == "Default":
                    label = "IR Mouse"
                elif isinstance(value, str) and value.startswith("Custom"):
                    payload = value.split(":", 1)[-1]
                    label = {IN_APP_GYRO_TOKEN: IN_APP_GYRO_LABEL, MODE_SHIFT_TOKEN: MODE_SHIFT_LABEL,
                             GYRO_LOCK_TOKEN: GYRO_LOCK_LABEL}.get(
                                 payload,
                                 back_button_label(MOUSE_CLICK_CUSTOM_TOKENS[payload])
                                 if payload in MOUSE_CLICK_CUSTOM_TOKENS else "Custom")
                else:
                    label = back_button_label(value)
                button.config(text=f"{'Left' if side == 'left' else 'Right'} Joy-con: {label}")

    def open_joycon_ir_sensor_settings(self, side, anchor_widget, mapping_scope=None):
        if self._toggle_joystick_popup(anchor_widget):
            return
        # Freeze the edited scope for the entire parent/child popup lifetime.
        profile_name, category = CONFIG.active_profile, CONFIG.get_current_category()
        popup = self._create_joystick_option_popup(anchor_widget, defer_place=True)
        popup.joycon_ir_context = (side, profile_name, category, mapping_scope)
        settings = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope)
        create_row, finalize, control_font, control_width, control_height = self._joycon_ir_popup_layout(popup)
        function_cell = create_row("Function:")
        # Normal Function state must match Trigger Deadzone exactly.  Only a
        # compound special action grows this cell at runtime.
        compound_width = max(control_width, tkFont.Font(font=control_font).measure("In-app Gyro") + int(105 * scaling_factor))
        function_cell.config(width=control_width)
        holder = tk.Frame(function_cell, bg=background_color, width=control_width, height=control_height)
        holder.pack(side=tk.LEFT)
        holder.pack_propagate(False)
        selector = BackButtonSelector(holder, self, font=control_font, auto_fit=False,
                                      display_overrides={"Default": "Default (IR Mouse)"},
                                      reset_value="None")
        selector.config(width=14)

        def canonical(value):
            aliases = {"In-app Gyro": f"Custom[Hold]:{IN_APP_GYRO_TOKEN}",
                       "Gyro": f"Custom[Hold]:{IN_APP_GYRO_TOKEN}",
                       "Mode Shift": f"Custom[Hold]:{MODE_SHIFT_TOKEN}",
                       "Gyro Lock": f"Custom[Hold]:{GYRO_LOCK_TOKEN}"}
            if value in MOUSE_CLICK_BACK_BUTTON_TOKENS:
                return f"Custom[Hold]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[value]}"
            return aliases.get(value, value)

        mode_var = tk.StringVar(value="Hold")
        mode_btn = tk.Button(holder, text="Hold", bg=button_gray, fg="white",
                             font=scale_font(("Arial", 9, "bold")), relief=tk.FLAT, bd=0, width=4)
        action_btn = tk.Button(holder, bg=button_gray, fg="white", font=control_font,
                               relief=tk.FLAT, bd=0)
        close_btn = tk.Button(holder, text="X", bg="#ff4444", fg="white", font=control_font,
                              relief=tk.FLAT, bd=0)
        record_entry = RecordingEntry(holder, normal_font=scale_font(("Arial", 11, "bold")),
                                      prefix_font=scale_font(("Arial", 8, "bold")), width=11,
                                      bg=button_gray, fg="white")
        Tooltip(record_entry, record_entry.get)

        def custom_parts(value):
            if value.startswith("Custom[Tap]:"):
                return "Tap", value[12:]
            if value.startswith("Custom[Hold]:"):
                return "Hold", value[13:]
            return "Hold", value[7:] if value.startswith("Custom:") else ""

        def is_in_app_gyro_function(value):
            if not isinstance(value, str) or not value.startswith("Custom"):
                return False
            _mode, payload = custom_parts(value)
            return payload == IN_APP_GYRO_TOKEN

        def set_function(value, save=True):
            old_value = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope).get("function", "Default")
            value = canonical(value)
            leaving_in_app_gyro = is_in_app_gyro_function(old_value) and not is_in_app_gyro_function(value)
            if leaving_in_app_gyro:
                self.close_in_app_gyro_popup()
            CONFIG.set_joycon_ir_sensor_setting_scoped(side, "function", value, profile_name, category, mapping_scope)
            if leaving_in_app_gyro:
                CONFIG.reset_joycon_ir_in_app_gyro_settings_scoped(side, profile_name, category, mapping_scope)
            if save:
                CONFIG.save_config()
            self.refresh_joycon_ir_sensor_buttons()
            refresh_function(value)

        def clear_function():
            self.close_joycon_ir_mouse_popup()
            self._close_joycon_ir_switch_input_popup()
            selector.set("None")
            set_function("None")

        close_btn.config(command=clear_function)

        def toggle_mode():
            value = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope).get("function", "None")
            if not isinstance(value, str) or not value.startswith("Custom"):
                return
            old_mode, payload = custom_parts(value)
            new_mode = "Tap" if old_mode == "Hold" else "Hold"
            mode_var.set(new_mode)
            mode_btn.config(text=new_mode)
            set_function(f"Custom[{new_mode}]:{payload}")

        mode_btn.config(command=toggle_mode)

        def begin_custom_recording(_event=None):
            value = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope).get("function", "Custom")
            mode, _payload = custom_parts(value if isinstance(value, str) else "Custom")
            mode_var.set(mode)
            mode_btn.config(text=mode)
            self.start_custom_recording(
                "joycon_ir_sensor", record_entry, selector, holder, mode_var,
                value_writer=lambda recorded: CONFIG.set_joycon_ir_sensor_setting_scoped(side, "function", recorded, profile_name, category, mapping_scope),
                empty_writer=lambda: CONFIG.set_joycon_ir_sensor_setting_scoped(side, "function", "Default", profile_name, category, mapping_scope),
                complete_callback=lambda _value: (CONFIG.save_config(), self.refresh_joycon_ir_sensor_buttons(), refresh_function(), self.root.after(100, self.bind_joystick_custom_popup_outside_click)),
            )

        record_entry.bind("<Button-1>", begin_custom_recording)

        def open_action_popup():
            value = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope).get("function", "None")
            if value == "Default":
                self.open_joycon_ir_mouse_settings(side, action_btn, profile_name, category, mapping_scope)
            elif value == "Change Profile":
                self.open_change_profile_popup(action_btn)
                self.joycon_ir_change_profile_popup = getattr(self, "change_profile_popup", None)
            elif isinstance(value, str) and value.startswith("Custom"):
                mode, payload = custom_parts(value)
                if payload == IN_APP_GYRO_TOKEN:
                    self.open_joycon_ir_in_app_gyro_settings(side, action_btn, profile_name, category, mode, mapping_scope)

        action_btn.config(command=open_action_popup)

        def select_function_popup_value(token, button=action_btn):
            if token in MOUSE_CLICK_BACK_BUTTON_TOKENS:
                button._mouse_click_token = token
            set_function(token)

        def refresh_function(value=None):
            value = value if value is not None else CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope).get("function", "Default")
            selector.pack_forget(); mode_btn.pack_forget(); action_btn.pack_forget(); record_entry.pack_forget(); close_btn.pack_forget()
            action_btn._mouse_click_token = "None"
            action_btn.get = lambda button=action_btn: getattr(button, "_mouse_click_token", "None")
            action_btn.display_label = back_button_label
            action_btn.select_value = select_function_popup_value
            is_compound = isinstance(value, str) and value.startswith("Custom")
            active_width = compound_width if is_compound else control_width
            if not is_compound and value not in ("Default", "Change Profile"):
                selector.set(value)
                active_width = max(active_width, selector.click_mode_width())
            function_cell.config(width=active_width, height=control_height)
            holder.config(width=active_width, height=control_height)
            popup.update_idletasks()
            self._place_popup_within_root_bounds(popup, anchor_widget)
            if value == "Default":
                action_btn.config(text="IR Mouse")
                action_btn.config(command=open_action_popup)
                action_btn.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                close_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(int(2 * scaling_factor), 0))
            elif value == "Change Profile":
                action_btn.config(text="Change Profile")
                action_btn.config(command=open_action_popup)
                action_btn.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                close_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(int(2 * scaling_factor), 0))
            elif isinstance(value, str) and value.startswith("Custom"):
                mode, payload = custom_parts(value)
                mode_var.set(mode)
                mode_btn.config(text=mode)
                mode_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(0, int(2 * scaling_factor)))
                special_text = {IN_APP_GYRO_TOKEN: IN_APP_GYRO_LABEL,
                                MODE_SHIFT_TOKEN: MODE_SHIFT_LABEL,
                                GYRO_LOCK_TOKEN: GYRO_LOCK_LABEL}.get(payload)
                mouse_token = MOUSE_CLICK_CUSTOM_TOKENS.get(payload)
                if special_text or mouse_token:
                    action_btn.config(text=special_text or back_button_label(mouse_token))
                    if mouse_token:
                        action_btn._mouse_click_token = mouse_token
                        action_btn.config(command=lambda button=action_btn: self.open_back_button_popup(button))
                    else:
                        action_btn.config(command=open_action_popup)
                    action_btn.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                    if not mouse_token:
                        close_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(int(2 * scaling_factor), 0))
                else:
                    record_entry.config(state="normal")
                    record_entry.delete(0, tk.END)
                    record_entry.insert(0, format_input_display(payload) if payload else "Record input")
                    record_entry.config(state="readonly")
                    record_entry.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                    close_btn.pack(side=tk.LEFT, fill=tk.Y, padx=(int(2 * scaling_factor), 0))
                if value == "Custom":
                    self.root.after_idle(begin_custom_recording)
            else:
                selector.set(value)
                selector.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        selector.set(settings.get("function", "Default"))
        def _on_function_selected(_event):
            set_function(selector.get())
            # Auto-open the settings floating window for functions that have one.
            # refresh_function (run inside set_function) packs action_btn and wires its
            # popup command only for Default / In-App Gyro / Change Profile / Mouse Click;
            # Mode Shift / Gyro Lock pack it as a label with a no-op command, and
            # record/None don't pack it -- so invoking only when mapped opens exactly the
            # functions that have a window. Deferred so the repack/realize finishes first.
            self.root.after(50, lambda: action_btn.winfo_ismapped() and action_btn.invoke())
        selector.bind("<<ComboboxSelected>>", _on_function_selected)
        refresh_function(settings.get("function", "Default"))

        threshold_cell = create_row("Activate Threshold:", int(8 * scaling_factor))
        threshold = tk.Scale(threshold_cell, from_=1, to=3, resolution=1, orient=tk.HORIZONTAL,
                             length=control_width, bg=background_color, fg=text_color,
                             troughcolor=button_gray, activebackground=highlight_color,
                             highlightthickness=0, bd=0, sliderrelief=tk.FLAT,
                             sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor),
                             font=control_font)
        threshold.set(settings.get("activate_threshold", 1))
        threshold.pack(side=tk.LEFT)
        threshold.bind("<ButtonRelease-1>", lambda _event: (CONFIG.set_joycon_ir_sensor_setting_scoped(side, "activate_threshold", int(float(threshold.get())), profile_name, category, mapping_scope), CONFIG.save_config()))
        finalize()
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget)

        self.root.after(100, self.bind_joystick_custom_popup_outside_click)

    def open_joycon_ir_mouse_settings(self, side, anchor_widget, profile_name=None, category=None, mapping_scope=None):
        profile_name = profile_name or CONFIG.active_profile
        category = category or CONFIG.get_current_category()
        existing = getattr(self, "joycon_ir_mouse_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "joycon_ir_mouse_popup_anchor", None) is anchor_widget:
            self.close_joycon_ir_mouse_popup()
            return
        self.close_joycon_ir_mouse_popup()
        self._close_joycon_ir_switch_input_popup()
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID,
                         padx=int(10 * scaling_factor), pady=int(10 * scaling_factor))
        self.joycon_ir_mouse_popup = popup
        self.joycon_ir_mouse_popup_anchor = anchor_widget
        popup.joycon_ir_context = (side, profile_name, category, mapping_scope)
        settings = CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope)["ir_mouse"]

        create_row, finalize, control_font, control_width, _control_height = self._joycon_ir_popup_layout(popup)
        sensitivity_cell = create_row("Sensitivity:")
        sensitivity = tk.Scale(sensitivity_cell, from_=1, to=10, resolution=.2, orient=tk.HORIZONTAL,
                               length=control_width, bg=background_color, fg=text_color,
                               troughcolor=button_gray, activebackground=highlight_color,
                               highlightthickness=0, bd=0, sliderrelief=tk.FLAT,
                               sliderlength=int(15 * scaling_factor), width=int(15 * scaling_factor),
                               font=control_font)
        sensitivity.set(settings.get("sensitivity", 4.0))
        sensitivity.pack(side=tk.LEFT)
        sensitivity.bind("<ButtonRelease-1>", lambda _event: (CONFIG.set_joycon_ir_mouse_setting_scoped(side, "sensitivity", float(sensitivity.get()), profile_name, category, mapping_scope), CONFIG.save_config()))

        def display_tokens(tokens):
            return " | ".join(back_button_label(token) for token in tokens) if tokens else "None"

        def create_ir_mouse_click_button(cell):
            group = tk.Frame(cell, bg=background_color, width=control_width, height=_control_height)
            group.pack(side=tk.LEFT)
            group.pack_propagate(False)
            button = tk.Button(
                group,
                bg=button_gray,
                fg="white",
                font=control_font,
                relief=tk.FLAT,
                bd=0,
                activebackground=button_gray,
                activeforeground="white",
            )
            button.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            return button

        for key, title in (("left_click", "Mouse Left Click:"), ("right_click", "Mouse Right Click:"), ("middle_click", "Mouse Middle Click:")):
            cell = create_row(title, int(8 * scaling_factor))
            btn = create_ir_mouse_click_button(cell)
            def select_token(tokens, setting_key=key, button=btn):
                CONFIG.set_joycon_ir_mouse_setting_scoped(side, setting_key, tokens, profile_name, category, mapping_scope)
                CONFIG.save_config()
                button.config(text=display_tokens(tokens))
            btn.config(text=display_tokens(settings.get(key, [])),
                       command=lambda button=btn, setting_key=key: self._open_joycon_ir_switch_input_popup(
                           button,
                           CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope)["ir_mouse"].get(setting_key, []),
                           lambda tokens, k=setting_key, b=button: select_token(tokens, k, b)))
            Tooltip(btn, lambda k=key: display_tokens(CONFIG.get_joycon_ir_sensor_settings_scoped(side, profile_name, category, mapping_scope)["ir_mouse"].get(k, [])))
        finalize()
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget)

        bind_id = getattr(self, "joycon_ir_mouse_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass

        def close_if_outside_ir_mouse(event):
            current = getattr(self, "joycon_ir_mouse_popup", None)
            if current is None or not current.winfo_exists():
                self.close_joycon_ir_mouse_popup()
                return
            if (self._event_in_widget(current, event)
                    or self._event_in_widget(getattr(self, "joycon_ir_switch_input_popup", None), event)
                    or self._event_in_widget(anchor_widget, event)):
                return
            self.close_joycon_ir_mouse_popup()

        self.joycon_ir_mouse_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside_ir_mouse, add="+")

    def close_joycon_ir_mouse_popup(self):
        self._close_joycon_ir_switch_input_popup()
        popup = getattr(self, "joycon_ir_mouse_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.joycon_ir_mouse_popup = None
        self.joycon_ir_mouse_popup_anchor = None
        bind_id = getattr(self, "joycon_ir_mouse_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass
        self.joycon_ir_mouse_popup_bind_id = None

    def on_gc_trigger_calib_clicked(self):
        gc_controller = None
        for vc in VIRTUAL_CONTROLLERS:
            if vc and len(vc.controllers) > 0:
                for c in vc.controllers:
                    if getattr(c.controller_info, 'product_id', 0) == NSO_GAMECUBE_CONTROLLER_PID:
                        gc_controller = c
                        break
                if gc_controller:
                    break
        if not gc_controller:
            from tkinter import messagebox
            messagebox.showinfo("Not Found", "No NSO GameCube Controller is currently connected.")
            return

        GCTriggerCalibrationWizard(self.root, gc_controller)

    def _usbip_ready_or_install(self):
        """Whether USBIP can be used; asks to install it when it is missing."""
        usbip_exe = "C:\\Program Files\\USBip\\usbip.exe"

        def usbip_ready():
            invalidate_driver_status_cache("usbip")
            status = get_usbip_status()
            return status.installed or (
                status.unknown and os.path.exists(usbip_exe)), status

        ready, usbip_status = usbip_ready()
        if not ready:
            partial = usbip_status.state == USBIP_PARTIAL
            answer = self.ask_centered_yes_no(
                "Repair USBIP Driver" if partial else "Install USBIP Driver",
                (("USBIP is partially installed.\n\n" + usbip_status.describe() + "\n\n"
                  "Do you want to remove it now? Restart Windows before "
                  "installing USBIP again.\n")
                 if partial else
                 "The USBIP driver is required but is not installed.\n\n"
                 "Do you want to install it now?\n") +
                "(Requires administrator privileges and will temporarily reset USB connections.)"
            )
            if answer:
                if partial:
                    self.run_usbip_uninstall()
                    return False
                self.run_usbip_install(show_success_msg=True)
                if not usbip_ready()[0]:
                    return False
            else:
                return False
        return True

    def update_driver_type_setting(self, val, persist_preference=True):
        self.close_joystick_custom_popup()
        # Redirect a saved/manual WinUHid selection only when the external driver
        # is actually unavailable.  MSIX never installs it from inside the app.
        if val == "WinUHid" and not packaged_winuhid_available():
            val, persist_preference = CONFIG.begin_winuhid_fallback()[0], False
        # 1. 霈??(Removed load_config to prevent async save race condition)

        old_driver = getattr(CONFIG, "driver_type", "WinUHid")
        old_sim_mode = getattr(CONFIG, "simulation_mode", "PS5")

        # A successful USBIP uninstall is not complete until Windows restarts.
        # Block the selection before changing profile/config state and repeat the
        # restart prompt even if the UI was switched to another driver meanwhile.
        if val == "USBIP" and getattr(self, "_usbip_restart_pending", False):
            self.driver_switch.set_value(old_driver)
            self._prompt_usbip_restart_required()
            return
        
        if (persist_preference and hasattr(CONFIG, 'active_profile')
                and CONFIG.active_profile in CONFIG.profiles):
            CONFIG.profiles[CONFIG.active_profile]["driver_type"] = val
            
        if old_driver == val:
            if persist_preference:
                CONFIG.end_winuhid_fallback(val)
            CONFIG.save_config()
            return
            
        # Check driver installation BEFORE updating CONFIG or recreating controllers!
        if val == "ViGEmBus":
            if not self.check_vigembus_installation(save=False):
                # Revert to old driver
                self.driver_switch.set_value(old_driver)
                return
        elif val == "USBIP":
            if not self._usbip_ready_or_install():
                self.driver_switch.set_value(old_driver)
                return
        else:
            winuhid_status = get_winuhid_status()
            if winuhid_status.unknown and verify_winuhid_runtime(attempts=2):
                # State unreadable but the driver actually works - do not prompt.
                logger.warning("WinUHid status undetermined: %s", winuhid_status.describe())
                winuhid_status = None
            if winuhid_status is not None and not winuhid_status.installed:
                if getattr(CONFIG, 'driver_installed', False):
                    CONFIG.driver_installed = False
                    CONFIG.save_config()
                    self.update_driver_button()
                answer = self.ask_centered_yes_no(
                    "Repair Virtual Controller Driver" if winuhid_status.state == WINUHID_PARTIAL else "Install Virtual Controller Driver",
                    (("WinUHid is partially installed.\n\n" + winuhid_status.describe() + "\n\n"
                      "Do you want to clean up and reinstall it now?")
                     if winuhid_status.state == WINUHID_PARTIAL else
                     "WinUHid driver is not installed.\n\nDo you want to install it now?")
                    + "\n(Requires administrator privileges.)"
                )
                if answer:
                    if winuhid_status.state == WINUHID_PARTIAL and not self.run_driver_uninstall():
                        self.driver_switch.set_value(old_driver)
                        return
                    self.run_driver_install(show_success_msg=False)
                    invalidate_driver_status_cache("winuhid")
                    installed_now = get_winuhid_status()
                    if not (installed_now.installed
                            or (installed_now.unknown and verify_winuhid_runtime(attempts=2))):
                        self.driver_switch.set_value(old_driver)
                        return
                else:
                    self.driver_switch.set_value(old_driver)
                    return

        # If we got here, checking was successful! Apply the mode switch in memory:
        CONFIG.driver_type = val
        if persist_preference:
            CONFIG.end_winuhid_fallback(val)
        self.update_driver_button()
        
        # Load the remembered simulation mode for the target driver
        if val == "ViGEmBus":
            CONFIG.simulation_mode = CONFIG.vigembus_sim_mode
        elif val == "USBIP":
            CONFIG.simulation_mode = CONFIG.usbip_sim_mode
        else:
            CONFIG.simulation_mode = CONFIG.winuhid_sim_mode
            
        # Update sim mode switch options and set value
        if val == "ViGEmBus":
            self.sim_mode_switch.update_options(["Xbox360", "PS4"], ["Xbox360", "PS4"], CONFIG.simulation_mode)
        elif val == "USBIP":
            self.sim_mode_switch.update_options(["Switch1", "Switch2", "PS5"], ["Switch1", "Switch2", "PS5"], CONFIG.simulation_mode)
        else:
            self.sim_mode_switch.update_options(["Xbox One", "PS4", "PS5"], ["Xbox One", "PS4", "PS5"], CONFIG.simulation_mode)
            
        self.update_dynamic_rumble_mode_options()
            
        # Apply the driver change to all running virtual controllers immediately
        success = True
        if hasattr(self, 'current_controllers'):
            try:
                # Pass 1: Cleanly close all running virtual controllers
                for vc in self.current_controllers:
                    if vc is not None:
                        with vc.state_lock:
                            if hasattr(vc, 'vg_controller') and vc.vg_controller is not None:
                                vc.cleanup_vg_controller()
                
                # Wait for PnP subsystem to settle
                import gc
                gc.collect()
                import time
                end_t = time.time() + 0.5
                while time.time() < end_t:
                    self.root.update()
                    time.sleep(0.01)
                
                # Pass 2: Recreate them under the new driver/mode sequentially
                for i, vc in enumerate(self.current_controllers):
                    if vc is not None:
                        if i > 0:
                            end_t2 = time.time() + 0.2
                            while time.time() < end_t2:
                                self.root.update()
                                time.sleep(0.01)
                        with vc.state_lock:
                            vc.mode = CONFIG.simulation_mode
                            if vc.mode == "Switch1":
                                vc.hold_mode = "Vertical"
                            elif vc.is_single() and len(vc.controllers) > 0:
                                addr = vc.controllers[0].device.address
                                if addr in CONFIG.joycon_hold_mode:
                                    vc.hold_mode = CONFIG.joycon_hold_mode[addr]
                                else:
                                    vc.hold_mode = "Vertical"
                            vc._setup_vg_controller()
                        if vc.loop and vc.loop.is_running():
                            asyncio.run_coroutine_threadsafe(vc.update_leds(), vc.loop)
            except Exception as e:
                logger.error(f"Failed to recreate controllers during driver mode switch: {e}")
                success = False

        if not success:
            # Revert CONFIG memory values by reloading from disk
            CONFIG.load_config()
            # Revert the GUI switches
            self.driver_switch.set_value(old_driver)
            self.update_driver_button()
            
            if old_driver == "ViGEmBus":
                self.sim_mode_switch.update_options(["Xbox360", "PS4"], ["Xbox360", "PS4"], old_sim_mode)
            elif old_driver == "USBIP":
                self.sim_mode_switch.update_options(["Switch1", "Switch2", "PS5"], ["Switch1", "Switch2", "PS5"], old_sim_mode)
            else:
                self.sim_mode_switch.update_options(["Xbox One", "PS4", "PS5"], ["Xbox One", "PS4", "PS5"], old_sim_mode)
                
            # Recreate controllers under old config
            if hasattr(self, 'current_controllers'):
                try:
                    for vc in self.current_controllers:
                        if vc is not None:
                            with vc.state_lock:
                                vc.mode = old_sim_mode
                                if vc.mode == "Switch1":
                                    vc.hold_mode = "Vertical"
                                elif vc.is_single() and len(vc.controllers) > 0:
                                    addr = vc.controllers[0].device.address
                                    if addr in CONFIG.joycon_hold_mode:
                                        vc.hold_mode = CONFIG.joycon_hold_mode[addr]
                                    else:
                                        vc.hold_mode = "Vertical"
                                vc._setup_vg_controller()
                            if vc.loop and vc.loop.is_running():
                                asyncio.run_coroutine_threadsafe(vc.update_leds(), vc.loop)
                except Exception as re_err:
                    logger.error(f"Failed to restore controllers to old driver: {re_err}")
        else:
            # 摮?
            CONFIG.save_config()
            
        self.close_joystick_custom_popup()
        self.close_in_app_gyro_popup()
        self.refresh_joycon_ir_sensor_buttons()
        self._refresh_mapping_comboboxes()
        self.force_refresh_player_slots()
 
    def force_refresh_player_slots(self):
        # While a batch UI update is in progress (e.g. a profile switch), skip the
        # rebuild so the player area isn't destroyed/recreated and repainted multiple
        # times (which causes ghosting). The caller does one rebuild when the batch ends.
        if getattr(self, '_suppress_player_slot_refresh', False):
            self._player_slot_refresh_pending = True
            return
        self._update_djg_panel_visibility()
        if hasattr(self, 'djg_dominant_var'):
            djg_dominant = getattr(CONFIG, "djg_dominant_side", "Right")
            self.djg_dominant_var.set(djg_dominant)
            if djg_dominant in ("Left", "Right") and hasattr(self, 'djg_dominant_switch'):
                self.djg_dominant_switch.set_value(djg_dominant)
        if hasattr(self, 'current_controllers'):
            if getattr(self, 'players_info', None) is not None:
                for p in self.players_info:
                    if hasattr(p, 'main_frame') and p.main_frame:
                        p.main_frame.destroy()
                self.players_info = None
            self.update(self.current_controllers)
            try:
                self.root.update_idletasks()
            except:
                pass
    def _refresh_mapping_comboboxes(self):
        mapping_keys = [
            "home", "capt", "c", "plus", "minus",
            "a", "b", "x", "y",
            "up", "down", "left", "right",
            "zl", "l", "zr", "r",
            "l_stk", "r_stk",
            "gl", "gr", "sll", "srl", "slr", "srr",
            "gc_l_click", "gc_r_click"
        ]
        for j_key in ("l_joystick", "r_joystick"):
            for direction in ("up", "down", "left", "right"):
                mapping_keys.append(f"{j_key}_{direction}")
            mapping_keys.append(j_key)
                
        active_scope = "in_app_gyro_mode_mappings" if getattr(self, "settings_active_tab", None) == "in_app_gyro_mode_mapping" else None
        for mapping_scope in (active_scope,):
            suffix = self._mapping_scope_suffix(mapping_scope)
            for key in mapping_keys:
                attr_key = self._mapping_attr(key, suffix)
                combo = getattr(self, f"{attr_key}_combo", None)
                custom_frame = getattr(self, f"{attr_key}_custom_frame", None)
                entry = getattr(self, f"{attr_key}_entry", None)
                in_app_gyro_btn = getattr(self, f"{attr_key}_in_app_gyro_btn", None)
                mouse_click_btn = getattr(self, f"{attr_key}_mouse_click_btn", None)
                mode_btn = getattr(self, f"{attr_key}_mode_btn", None)
                mode_var = getattr(self, f"{attr_key}_mode_var", None)
                cp_frame = getattr(self, f"{attr_key}_cp_frame", None)
                close_btn = getattr(self, f"{attr_key}_close_btn", None)

                if not combo or not combo.winfo_exists():
                    continue
                base_key, sep, direction = key.rpartition("_")
                if sep and base_key in ("l_joystick", "r_joystick") and direction in ("up", "down", "left", "right", "click"):
                    current_val = CONFIG.get_joystick_custom_scoped(base_key, mapping_scope).get(direction, "Default")
                else:
                    current_val = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
                if current_val == "Gyro":
                    current_val = "In-app Gyro"
                if cp_frame:
                    cp_frame.pack_forget()
                if current_val == "Change Profile" and cp_frame:
                    combo.set("Change Profile")
                    combo.pack_forget()
                    if custom_frame:
                        custom_frame.pack_forget()
                    if mouse_click_btn:
                        mouse_click_btn._mouse_click_token = "Default"
                        mouse_click_btn.pack_forget()
                    if mode_var and mode_btn:
                        mode_var.set("Hold")
                        mode_btn.config(text="Hold")
                    cp_frame.pack(side=tk.LEFT)
                else:
                    mouse_click_mapping = parse_mouse_click_mapping(current_val)
                    if mouse_click_mapping and custom_frame and mouse_click_btn and mode_btn and mode_var and close_btn:
                        option_token, mode = mouse_click_mapping
                        combo.pack_forget()
                        if entry:
                            entry.pack_forget()
                        if in_app_gyro_btn:
                            in_app_gyro_btn.pack_forget()
                        close_btn.pack_forget()
                        mode_var.set(mode)
                        mode_btn.config(text=mode)
                        mouse_click_btn._mouse_click_token = option_token
                        mouse_click_btn.config(text=back_button_label(option_token))
                        combo.set(option_token)
                        mouse_click_btn.pack(side=tk.LEFT, fill=tk.Y)
                        custom_frame.pack(side=tk.LEFT)
                        if current_val == option_token:
                            value = f"Custom[{mode}]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[option_token]}"
                            CONFIG.set_mapping_setting_scoped(key, value, mapping_scope)
                    elif isinstance(current_val, str) and current_val.startswith("Custom"):
                        combo.pack_forget()
                        if custom_frame and entry and mode_btn and mode_var:
                            if not close_btn.winfo_ismapped():
                                close_btn.pack(side=tk.LEFT, padx=(int(2 * scaling_factor), 0), fill=tk.Y)
                            entry.config(state="normal")
                            entry.delete(0, tk.END)

                            if current_val.startswith("Custom[Tap]:"):
                                mode_var.set("Tap")
                                mode_btn.config(text="Tap")
                                display_val = current_val[12:]
                            elif current_val.startswith("Custom[Hold]:"):
                                mode_var.set("Hold")
                                mode_btn.config(text="Hold")
                                display_val = current_val[13:]
                            else:
                                mode_var.set("Hold")
                                mode_btn.config(text="Hold")
                                display_val = current_val[7:]

                            if display_val != IN_APP_GYRO_TOKEN and not display_val.startswith(IN_APP_GYRO_TOKEN):
                                if entry and in_app_gyro_btn and close_btn:
                                    in_app_gyro_btn.pack_forget()
                                    if mouse_click_btn:
                                        mouse_click_btn._mouse_click_token = "Default"
                                        mouse_click_btn.pack_forget()
                                    entry.pack(side=tk.LEFT, fill=tk.Y, before=close_btn)
                            if display_val == GYRO_LOCK_TOKEN:
                                combo.set(GYRO_LOCK_LABEL)
                                entry.insert(0, GYRO_LOCK_LABEL)
                            elif display_val == MODE_SHIFT_TOKEN:
                                combo.set(MODE_SHIFT_LABEL)
                                entry.insert(0, MODE_SHIFT_LABEL)
                            elif display_val.startswith(IN_APP_GYRO_TOKEN):
                                combo.set(IN_APP_GYRO_LABEL)
                                simul_val = CONFIG.get_mapping_setting_scoped(f"{key}_in_app_gyro_simul", "None", None)
                                display_str = IN_APP_GYRO_LABEL
                                if simul_val == "None":
                                    pass
                                elif simul_val == "Default":
                                    def get_key_name(k):
                                        return {"home": "Home", "capt": "Capture", "c": "Chat", "plus": "Plus", "minus": "Minus", "up": "Dpad Up", "down": "Dpad Down", "left": "Dpad Left", "right": "Dpad Right", "l_stk": "L Joystick Click", "r_stk": "R Joystick Click", "sll": "SL_L", "srl": "SR_L", "slr": "SL_R", "srr": "SR_R"}.get(k, k.upper())
                                    display_str += f" + {get_key_name(key)}"
                                else:
                                    if isinstance(simul_val, str) and simul_val.startswith("Custom"):
                                        if "]:" in simul_val:
                                            display_str += " + " + format_input_display(simul_val.split("]:")[1])
                                        elif ":" in simul_val:
                                            display_str += " + " + format_input_display(simul_val.split(":")[1])
                                    else:
                                        if simul_val == "HOME": display_str += " + Home"
                                        elif simul_val == "CAPTURE": display_str += " + Capture"
                                        elif simul_val == "PRTSC": display_str += " + PrtSc"
                                        else: display_str += f" + {format_input_display(simul_val)}"
                                if entry and in_app_gyro_btn and close_btn:
                                    entry.pack_forget()
                                    if mouse_click_btn:
                                        mouse_click_btn._mouse_click_token = "Default"
                                        mouse_click_btn.pack_forget()
                                    in_app_gyro_btn.config(text=display_str)
                                    in_app_gyro_btn.pack(side=tk.LEFT, fill=tk.Y, before=close_btn)
                            else:
                                combo.set("Custom")
                                if entry and in_app_gyro_btn and close_btn:
                                    in_app_gyro_btn.pack_forget()
                                    if mouse_click_btn:
                                        mouse_click_btn._mouse_click_token = "Default"
                                        mouse_click_btn.pack_forget()
                                    entry.pack(side=tk.LEFT, fill=tk.Y, before=close_btn)
                                display_val = format_input_display(display_val)
                                if entry:
                                    entry.insert(0, display_val)
                            if entry:
                                entry.config(state="readonly")
                            if custom_frame:
                                custom_frame.pack(side=tk.LEFT)
                        else:
                            combo.set("Custom")
                    else:
                        combo.set(current_val)
                        if custom_frame:
                            custom_frame.pack_forget()
                        if mouse_click_btn:
                            mouse_click_btn._mouse_click_token = "Default"
                            mouse_click_btn.pack_forget()
                        if mode_var and mode_btn:
                            mode_var.set("Hold")
                            mode_btn.config(text="Hold")
                        combo.pack(side=tk.LEFT, fill=tk.Y)

        for mapping_scope in (None, "in_app_gyro_mode_mappings"):
            suffix = self._mapping_scope_suffix(mapping_scope)
            for key in ["l_joystick", "r_joystick"]:
                attr_key = self._mapping_attr(key, suffix)
                combo = getattr(self, f"{attr_key}_combo", None)
                custom_frame = getattr(self, f"{attr_key}_custom_frame", None)
                custom_btn = getattr(self, f"{attr_key}_custom_btn", None)
                scroll_mode_btn = getattr(self, f"{attr_key}_scroll_mode_btn", None)
                scroll_activation_var = getattr(self, f"{attr_key}_scroll_activation_var", None)
                if not combo:
                    continue
                current_val = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
                if current_val in ("Custom", "Mouse", "Scroll Wheel"):
                    combo.set(current_val)
                    combo.pack_forget()
                    if custom_btn:
                        custom_btn.config(text=current_val)
                    if scroll_mode_btn:
                        if current_val == "Scroll Wheel":
                            if scroll_activation_var:
                                scroll_activation_var.set(CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", mapping_scope))
                            scroll_mode_btn.config(text=CONFIG.get_joystick_setting_scoped(key, "scroll_activation", "Hold", mapping_scope))
                            scroll_mode_btn.pack(side=tk.LEFT, padx=(0, int(2 * scaling_factor)), fill=tk.Y, before=custom_btn)
                        else:
                            scroll_mode_btn.pack_forget()
                    if custom_frame:
                        custom_frame.pack(side=tk.LEFT)
                else:
                    combo.set(current_val if current_val in JOYSTICK_OPTIONS else "Default")
                    if scroll_mode_btn:
                        scroll_mode_btn.pack_forget()
                    if custom_frame:
                        custom_frame.pack_forget()
                    combo.pack(side=tk.LEFT)
                    
        if hasattr(self, 'gc_trigger_combo'):
            try:
                idx = self.gc_trigger_values.index(CONFIG.gc_trigger_mode)
                self.gc_trigger_combo.set(self.gc_trigger_labels[idx])
            except ValueError:
                pass
            if hasattr(self, 'gc_click_map_frame'):
                if CONFIG.gc_trigger_mode == "100% at Max":
                    self.gc_click_map_frame.pack_forget()
                else:
                    self.gc_click_map_frame.pack(side=tk.LEFT, padx=(int(scaling_factor * 5), 0))
        if hasattr(self, 'gyro_gc_trigger_combo'):
            gyro_gc_mode = CONFIG.get_scoped_category_setting("gc_trigger_mode", "Hair Trigger", "in_app_gyro_mode_mappings")
            try:
                idx = self.gc_trigger_values.index(gyro_gc_mode)
                self.gyro_gc_trigger_combo.set(self.gc_trigger_labels[idx])
            except ValueError:
                pass
            if hasattr(self, 'gyro_gc_click_map_frame'):
                if gyro_gc_mode == "100% at Max":
                    self.gyro_gc_click_map_frame.pack_forget()
                else:
                    self.gyro_gc_click_map_frame.pack(side=tk.LEFT, padx=(int(scaling_factor * 5), 0))
        if hasattr(self, 'layout_switch'):
            self.layout_switch.set_value(CONFIG.abxy_mode)
        if hasattr(self, 'rumble_mode_switch'):
            self.rumble_mode_switch.set_value(CONFIG.rumble_mode)
            self.update_rumble_mode_ui(CONFIG.rumble_mode)
        if hasattr(self, 'vibration_strength_scale'):
            self.vibration_strength_scale.set(CONFIG.vibration_strength)
        if hasattr(self, 'vibration_frequency_scale'):
            self.vibration_frequency_scale.set(CONFIG.vibration_frequency)

    def update_gc_trigger_mode_setting(self, val):
        CONFIG.gc_trigger_mode = val
        CONFIG.save_config()
        # No need to restart discovery, controllers can read the setting dynamically or on reconnect

    def update_sim_mode_setting(self, val, persist_preference=True):
        self.close_joystick_custom_popup()
        # 1. 霈??(Removed load_config to prevent async save race condition)
        
        old_mode = getattr(CONFIG, "simulation_mode", "PS5")
        
        if persist_preference:
            CONFIG.choose_sim_mode(val)
        
        if old_mode == val:
            CONFIG.save_config()
            return
            
        CONFIG.simulation_mode = val
        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        if driver_type == "ViGEmBus":
            CONFIG.vigembus_sim_mode = val
        elif driver_type == "USBIP":
            CONFIG.usbip_sim_mode = val
        else:
            CONFIG.winuhid_sim_mode = val
            
        success = True
        reverted_vcs = []
        if hasattr(self, 'current_controllers'):
            try:
                for vc in self.current_controllers:
                    if vc is not None:
                        vc.set_mode(val)
                        reverted_vcs.append(vc)
            except Exception as e:
                logger.error(f"Failed to switch emulation mode: {e}")
                success = False
                
        if not success:
            # Revert CONFIG memory values by reloading from disk
            CONFIG.load_config()
            # Revert set_mode on already switched controllers
            for vc in reverted_vcs:
                if vc is not None:
                    try:
                        vc.set_mode(old_mode)
                    except Exception:
                        pass
            # Revert the UI switch
            self.sim_mode_switch.set_value(old_mode)
        else:
            # 摮?
            CONFIG.save_config()
            self.update_dynamic_rumble_mode_options()

        self.close_joystick_custom_popup()
        self.close_in_app_gyro_popup()
        self.refresh_joycon_ir_sensor_buttons()
        self._refresh_mapping_comboboxes()
        self.force_refresh_player_slots()

    def _revert_from_switch2_pro(self):
        default_mode = "PS4" if getattr(CONFIG, "driver_type", "WinUHid") == "ViGEmBus" else "PS5"
        CONFIG.simulation_mode = default_mode
        if getattr(CONFIG, "driver_type", "WinUHid") == "ViGEmBus":
            CONFIG.vigembus_sim_mode = default_mode
        else:
            CONFIG.winuhid_sim_mode = default_mode
        self.sim_mode_switch.set_value(default_mode)
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()
        self.force_refresh_player_slots()

    def update_layout_setting(self, val):
        CONFIG.abxy_mode = val
        self.on_setting_changed()

    def update_vibration_strength(self, val):
        try:
            CONFIG.vibration_strength = int(float(val))
            CONFIG.save_config()
        except Exception as e:
            logger.error(f"Failed to save vibration strength setting: {e}")

    def update_vibration_frequency(self, val):
        try:
            CONFIG.vibration_frequency = int(float(val))
            CONFIG.save_config()
        except Exception as e:
            logger.error(f"Failed to save vibration frequency setting: {e}")

    def update_rumble_mode_setting(self, val):
        CONFIG.rumble_mode = val
        CONFIG.save_config()
        self.update_rumble_mode_ui(val)
        self.vibration_strength_scale.set(CONFIG.vibration_strength)
        self.vibration_frequency_scale.set(CONFIG.vibration_frequency)

    def update_dynamic_rumble_mode_options(self):
        if not hasattr(self, 'rumble_mode_switch'):
            return
            
        driver_type = getattr(CONFIG, "driver_type", "WinUHid")
        sim_mode = getattr(CONFIG, "simulation_mode", "PS5")
        current_rumble = getattr(CONFIG, "rumble_mode", "Xbox")
        is_usbip_ps5 = driver_type == "USBIP" and sim_mode == "PS5"
        is_switch2_emu = sim_mode == "Switch2"
        if is_usbip_ps5:
            allowed_values = ["Xbox", "PS5"]
        elif is_switch2_emu:
            # "Native" forwards SDL3's Switch 2 HD Rumble frames unchanged
            # (capped at SDL3's own RUMBLE_MAX); only meaningful in Switch 2 Emu Mode.
            allowed_values = ["Xbox", "Switch", "Native"]
        else:
            allowed_values = ["Xbox", "Switch"]

        # Rumble values are persisted per Emu Mode category.  "PS5" is only a
        # valid alias for USBIP PS5 audio/HD rumble; converting it globally used
        # to corrupt the Xbox category when returning to Xbox One.  Recover old
        # corrupted Xbox/WinUHid values by mapping PS5 back to Switch instead.
        normalized_rumble = current_rumble
        if is_usbip_ps5 and current_rumble == "Switch":
            normalized_rumble = "PS5"
        elif not is_usbip_ps5 and current_rumble == "PS5":
            normalized_rumble = "Switch"
        elif not is_switch2_emu and current_rumble == "Native":
            normalized_rumble = "Switch"
        elif current_rumble not in allowed_values:
            logger.warning(
                "Unsupported rumble mode %r for driver=%s emu_mode=%s; using %s",
                current_rumble, driver_type, sim_mode, allowed_values[0],
            )
            normalized_rumble = allowed_values[0]

        if normalized_rumble != current_rumble:
            logger.info(
                "Normalized rumble mode %s -> %s for driver=%s emu_mode=%s",
                current_rumble, normalized_rumble, driver_type, sim_mode,
            )
            CONFIG.rumble_mode = normalized_rumble
            CONFIG.save_config()
        current_rumble = normalized_rumble

        # These buttons occupy the same Rumble Mode position and are mutually
        # exclusive by the active emulation transport.
        if hasattr(self, 'audio_haptics_button'):
            self.audio_haptics_button.pack_forget()
        if hasattr(self, 'impulse_trigger_button'):
            self.impulse_trigger_button.pack_forget()
            
        if is_usbip_ps5:
            self.rumble_mode_switch.update_options(["Xbox", "PS5 / HD Rumble"], ["Xbox", "PS5"], current_rumble, widths=[8, 16])
            self.audio_haptics_button.pack(side=tk.LEFT, after=self.rumble_mode_switch, padx=(int(10 * scaling_factor), 0))
        elif driver_type == "WinUHid" and sim_mode == "Xbox One":
            self.rumble_mode_switch.update_options(["Xbox", "Switch"], ["Xbox", "Switch"], current_rumble)
            self.impulse_trigger_button.pack(side=tk.LEFT, after=self.rumble_mode_switch, padx=(int(10 * scaling_factor), 0))
        elif is_switch2_emu:
            # Label "SDL3 Native"; the stored config value stays "Native".
            self.rumble_mode_switch.update_options(["Xbox", "Switch", "SDL3 Native"], ["Xbox", "Switch", "Native"], current_rumble, widths=[8, 8, 12])
        else:
            self.rumble_mode_switch.update_options(["Xbox", "Switch"], ["Xbox", "Switch"], current_rumble)

        if hasattr(self, 'vibration_frequency_label') and hasattr(self, 'vibration_frequency_scale'):
            self.update_rumble_mode_ui(current_rumble)
        if hasattr(self, 'vibration_strength_scale'):
            self.vibration_strength_scale.set(CONFIG.vibration_strength)
        if hasattr(self, 'vibration_frequency_scale'):
            self.vibration_frequency_scale.set(CONFIG.vibration_frequency)

    def update_rumble_mode_ui(self, mode):
        # Forget the frequency widgets first so Strength (when re-shown) is always
        # packed ahead of Frequency, both just before Delay.
        self.vibration_frequency_label.pack_forget()
        self.vibration_frequency_scale.pack_forget()
        has_strength = hasattr(self, 'strength_label') and hasattr(self, 'vibration_strength_scale')
        if mode == "Native":
            # Native mirrors SDL3 exactly: no Strength or Frequency adjustment.
            if has_strength:
                self.strength_label.pack_forget()
                self.vibration_strength_scale.pack_forget()
            return
        if has_strength and not self.vibration_strength_scale.winfo_manager():
            self.strength_label.pack(side=tk.LEFT, before=self.delay_label, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
            self.vibration_strength_scale.pack(side=tk.LEFT, before=self.delay_label)
        if mode not in ["Switch", "PS5"]:
            self.vibration_frequency_label.pack(side=tk.LEFT, before=self.delay_label, padx=(int(20 * scaling_factor), int(2 * scaling_factor)))
            self.vibration_frequency_scale.pack(side=tk.LEFT, before=self.delay_label)

    def update_startup_setting(self, val):
        CONFIG.open_when_startup = val
        set_startup(val)
        CONFIG.save_config()
        if hasattr(self, 'startup_btn'):
            self.startup_btn.config(text=f"Run At Startup: {'ON' if val else 'OFF'}")
        if hasattr(self, 'startup_frame'):
            self.startup_frame.config(bg=highlight_color if val else button_gray)

    def _confirm_power_saving_mode(self, target):
        suppressed = bool(getattr(
            CONFIG, f"power_saving_{target.lower()}_warning_suppressed", False))
        if suppressed:
            return True
        messages = {
            "Auto": (
                "Auto mode reduces idle CPU power use by requesting precision timing only "
                "while it is needed.\n\n"
                "Buttons, sticks, triggers and motion controls remain fully enabled.\n\n"
                "HD Rumble, Audio Haptics and Impulse Trigger feedback may be less consistent, "
                "delayed, interrupted or occasionally lost."
            ),
            "Full": (
                "Full mode prioritizes the lowest CPU power use.\n\n"
                "Buttons, sticks, triggers and non-motion mappings remain enabled.\n\n"
                "Vibration output and motion-based and mouse features are disabled, including Gyro Pass-Through, In-app Gyro, "
                "DJG, IR Mouse, and Joystick Mouse.\n\n"
                "Periodic ESP32 and Wired/HidHide scanner will be disabled.\n\n"
                "Automatic controller scanning pauses after 1 Pro/NSO GCN controller "
                "or 2 Joy-Con controllers are connected. Existing controller connections "
                "will not be disconnected."
            ),
        }
        dialog = tk.Toplevel(self.root)
        dialog.title(f"Power Saving: {target}")
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog_height = 300 if target == "Auto" else 390
        self.center_window_on_root(
            dialog, int(540 * scaling_factor), int(dialog_height * scaling_factor))
        result = {"proceed": False}
        suppress_var = tk.BooleanVar(value=False)
        tk.Label(dialog, text=messages[target], fg="white", bg="#1E1E1E",
                 font=scale_font(("Arial", 11, "bold")), justify=tk.CENTER,
                 wraplength=int(480 * scaling_factor)).pack(
                     padx=int(24 * scaling_factor), pady=(int(24 * scaling_factor), int(12 * scaling_factor)))
        tk.Checkbutton(dialog, text="Do not show again.", variable=suppress_var,
                       bg="#1E1E1E", fg="white", activebackground="#1E1E1E",
                       activeforeground="white", selectcolor=button_gray,
                       font=scale_font(("Arial", 10))).pack(pady=(0, int(12 * scaling_factor)))
        buttons = tk.Frame(dialog, bg="#1E1E1E")
        buttons.pack(pady=(0, int(18 * scaling_factor)))
        def close(proceed):
            result["proceed"] = bool(proceed)
            if proceed and suppress_var.get():
                setattr(CONFIG, f"power_saving_{target.lower()}_warning_suppressed", True)
            dialog.destroy()
        for text, proceed in (("Proceed", True), ("Cancel", False)):
            tk.Button(buttons, text=text, bg=button_gray, fg=text_color,
                      bd=0, relief=tk.FLAT, width=9,
                      font=scale_font(("Arial", 10, "bold")),
                      command=lambda value=proceed: close(value)).pack(
                          side=tk.LEFT, padx=int(6 * scaling_factor))
        dialog.protocol("WM_DELETE_WINDOW", lambda: close(False))
        self.root.wait_window(dialog)
        return result["proceed"]

    def cycle_power_saving_mode(self):
        import power_saving
        current = getattr(CONFIG, "power_saving_mode", "Off")
        modes = ("Off", "Auto", "Full")
        target = modes[(modes.index(current) + 1) % len(modes)] if current in modes else "Off"
        if target != "Off" and not self._confirm_power_saving_mode(target):
            return
        previous_mode = current
        CONFIG.power_saving_mode = target
        CONFIG.save_config()
        power_saving.notify_mode_changed()
        self._apply_power_saving_ui_priority(target)
        request_wired_rescan("power_saving_mode_changed", manual=False)
        for vc in getattr(self, "current_controllers", ()) or ():
            wake_update = getattr(vc, "_update_wake", None)
            if wake_update is not None:
                wake_update.set()
            for controller in getattr(vc, "controllers", ()) or ():
                controller._poke_rumble_scheduler()
                apply_mode = getattr(controller, "on_power_saving_mode_changed", None)
                if callable(apply_mode):
                    apply_mode(previous_mode, target)
        if hasattr(self, "power_saving_btn"):
            self.power_saving_btn.config(text=f"Power Saving: {target}")

    def _apply_power_saving_ui_priority(self, mode):
        # Prioritize only Tk's main thread while it is runnable. Thread priority
        # does not create a periodic wake source or request precision timing.
        if mode in ("Auto", "Full"):
            _set_current_thread_priority(1)  # THREAD_PRIORITY_ABOVE_NORMAL
        elif self._ui_base_thread_priority is not None:
            _set_current_thread_priority(self._ui_base_thread_priority)

    def update_minimized_setting(self, val):
        CONFIG.start_minimized = val
        CONFIG.save_config()
        if hasattr(self, 'minimized_btn'):
            self.minimized_btn.config(text=f"Start Minimized: {'ON' if val else 'OFF'}")
        if hasattr(self, 'min_frame'):
            self.min_frame.config(bg=highlight_color if val else button_gray)

    def _schedule_wired_device_change_rescan(self, reason="device_arrival", candidate_path=None):
        if not bool(getattr(CONFIG, "wired_auto_scan_enabled", getattr(CONFIG, "wired_usb_enabled", True))):
            return
        pending = getattr(self, "_wired_device_change_after_id", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except Exception:
                pass
        self._wired_device_change_after_id = self.root.after(
            500,
            lambda r=reason, p=candidate_path: request_wired_rescan(r, candidate_path=p),
        )

    def poll_wired_device_events(self):
        if getattr(self, 'is_quitting', False):
            return
        # Keep the latest of each kind: the queue now carries wired-controller events and
        # Bluetooth-radio events, and collapsing to a single "latest" would let one kind
        # swallow the other.
        latest = {}
        try:
            q = getattr(self, "wired_device_event_queue", None)
            if q is not None:
                while True:
                    try:
                        event = q.get_nowait()
                    except queue.Empty:
                        break
                    latest[event.get("kind", "wired")] = event
        except Exception:
            latest = {}

        wired_event = latest.get("wired")
        if wired_event:
            self._schedule_wired_device_change_rescan(
                wired_event.get("reason", "device_arrival"),
                wired_event.get("path"),
            )

        if latest.get("bluetooth_radio"):
            try:
                from discoverer import notify_bluetooth_radio_changed
                notify_bluetooth_radio_changed()
            except Exception:
                logger.debug("Bluetooth radio change notification failed", exc_info=True)

        try:
            self.root.after(250, self.poll_wired_device_events)
        except Exception:
            pass

    def close_wired_pro_controller_settings_popup(self):
        popup = getattr(self, "wired_pro_settings_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.wired_pro_settings_popup = None
        self.wired_pro_settings_popup_anchor = None
        bind_id = getattr(self, "wired_pro_settings_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass
            self.wired_pro_settings_popup_bind_id = None

    def bind_wired_pro_controller_settings_popup_outside_click(self):
        popup = getattr(self, "wired_pro_settings_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        bind_id = getattr(self, "wired_pro_settings_popup_bind_id", None)
        if bind_id:
            try:
                self.root.unbind("<ButtonPress>", bind_id)
            except Exception:
                pass
            self.wired_pro_settings_popup_bind_id = None

        def close_if_outside(event):
            current_popup = getattr(self, "wired_pro_settings_popup", None)
            if current_popup is None or not current_popup.winfo_exists():
                self.close_wired_pro_controller_settings_popup()
                return
            if self._event_in_widget(current_popup, event):
                return
            if self._event_in_widget(getattr(self, "wired_pro_settings_popup_anchor", None), event):
                return
            self.close_wired_pro_controller_settings_popup()

        self.wired_pro_settings_popup_bind_id = self.root.bind("<ButtonPress>", close_if_outside, add="+")

    def open_wired_pro_controller_settings_popup(self, anchor_widget):
        if anchor_widget is getattr(self, "wired_pro_settings_btn", None) and hasattr(self, "wired_pro_settings_frame"):
            anchor_widget = self.wired_pro_settings_frame
        existing = getattr(self, "wired_pro_settings_popup", None)
        if existing is not None and existing.winfo_exists() and getattr(self, "wired_pro_settings_popup_anchor", None) is anchor_widget:
            self.close_wired_pro_controller_settings_popup()
            return
        self.close_wired_pro_controller_settings_popup()

        spacing = int(8 * scaling_factor)
        popup = tk.Frame(self.root, bg=background_color, bd=1, relief=tk.SOLID, padx=spacing, pady=spacing)
        self.wired_pro_settings_popup = popup
        self.wired_pro_settings_popup_anchor = anchor_widget

        def refresh_hidhide_button():
            installed = self._sync_hidhide_installed()
            hidhide_btn.config(text="HidHide" if installed else "Install HidHide")

        hidhide_frame = tk.Frame(popup, bg=button_gray)
        hidhide_frame.pack(fill=tk.X)
        hidhide_btn = tk.Button(
            hidhide_frame,
            text="HidHide" if hidhide_service_state() is True else "Install HidHide",
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 11, "bold")),
            command=lambda: (self.on_wired_usb_driver_button(), refresh_hidhide_button()),
        )
        hidhide_btn.pack(fill=tk.X, padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        refresh_hidhide_button()

        auto_scan_frame = tk.Frame(popup, bg=button_gray)
        auto_scan_frame.pack(fill=tk.X, pady=(spacing, 0))

        def auto_scan_enabled():
            return bool(getattr(CONFIG, "wired_auto_scan_enabled", getattr(CONFIG, "wired_usb_enabled", True)))

        def refresh_auto_scan_button():
            auto_scan_btn.config(text=f"Auto Scan: {'On' if auto_scan_enabled() else 'Off'}")

        def toggle_auto_scan():
            val = not auto_scan_enabled()
            CONFIG.wired_auto_scan_enabled = val
            CONFIG.wired_usb_enabled = val
            CONFIG.save_config()
            set_wired_auto_scan_enabled(val)
            refresh_auto_scan_button()

        auto_scan_btn = tk.Button(
            auto_scan_frame,
            text="",
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 11, "bold")),
            command=toggle_auto_scan,
        )
        auto_scan_btn.pack(fill=tk.X, padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
        refresh_auto_scan_button()

        manual_frame = tk.Frame(popup, bg=button_gray)
        manual_frame.pack(fill=tk.X, pady=(spacing, 0))

        def run_manual_scan():
            request_wired_rescan("manual_refresh", manual=True)

        tk.Button(
            manual_frame,
            text="Manual Scan",
            bg=button_gray,
            fg=text_color,
            bd=0,
            relief=tk.FLAT,
            font=scale_font(("Arial", 11, "bold")),
            command=run_manual_scan,
        ).pack(fill=tk.X, padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        popup.place(in_=self.root, x=-10000, y=-10000)
        popup.update_idletasks()
        self._place_popup_within_root_bounds(popup, anchor_widget, position_adjust=(2, -2))
        self.root.after(100, self.bind_wired_pro_controller_settings_popup_outside_click)

    def _sync_hidhide_installed(self, save=True):
        """Refresh the cached and persisted HidHide flag without guessing.

        Returns the effective installed flag. An undeterminable state keeps the
        previous answer rather than persisting a wrong False.
        """
        state = hidhide_service_state()
        if state is None:
            logger.warning("HidHide state undetermined; keeping the previous value.")
            return bool(getattr(CONFIG, "hidhide_installed", False))
        self._hidhide_installed_cached = state
        CONFIG.hidhide_installed = state
        if save:
            CONFIG.save_config()
        return state

    def on_hidhide_button(self):
        installed = hidhide_service_state() is True
        if installed:
            if self.ask_centered_yes_no("Uninstall HidHide", "Uninstall the HidHide driver?\n(Requires administrator privileges.)"):
                self.run_hidhide_uninstall()
        else:
            if self.ask_centered_yes_no(
                "Install HidHide",
                f"{self.wired_controller_label(sentence=True)} detected.\n\nHidHide "
                "hides the physical controller's HID so games only see the virtual "
                "controller. Install it now?\n(Requires administrator privileges.)",
            ):
                self.run_hidhide_install()

    def ask_hidhide_auto_install(self):
        """Show the automatic HidHide prompt with a persistent opt-out checkbox."""
        dialog_w = int(520 * scaling_factor)
        dialog_h = int(260 * scaling_factor)
        dialog = tk.Toplevel(self.root)
        dialog.title("Install HidHide")
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        dialog.grab_set()
        self.center_window_on_root(dialog, dialog_w, dialog_h)

        result = {"install": False}
        suppress_var = tk.BooleanVar(value=False)

        tk.Label(
            dialog,
            text=(
                f"{self.wired_controller_label(sentence=True)} detected.\n\n"
                "HidHide hides the controller's physical HID so games only see "
                "the virtual controller (no double input).\n\n"
                "Install it now?\n(Requires administrator privileges.)"
            ),
            fg="white",
            bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")),
            justify=tk.CENTER,
            wraplength=int(460 * scaling_factor),
        ).pack(padx=int(24 * scaling_factor), pady=(int(22 * scaling_factor), int(10 * scaling_factor)))

        tk.Checkbutton(
            dialog,
            text="Do not show again",
            variable=suppress_var,
            bg="#1E1E1E",
            fg="white",
            activebackground="#1E1E1E",
            activeforeground="white",
            selectcolor=button_gray,
            font=scale_font(("Arial", 10)),
        ).pack(pady=(0, int(12 * scaling_factor)))

        button_frame = tk.Frame(dialog, bg="#1E1E1E")
        button_frame.pack(pady=(0, int(18 * scaling_factor)))

        def close(install):
            result["install"] = bool(install)
            if suppress_var.get():
                CONFIG.hidhide_install_prompt_suppressed = True
                CONFIG.save_config()
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            dialog.destroy()

        for text, install in (("Yes", True), ("No", False)):
            frame = tk.Frame(button_frame, bg=button_gray)
            frame.pack(side=tk.LEFT, padx=int(6 * scaling_factor))
            tk.Button(
                frame,
                text=text,
                bg=button_gray,
                fg=text_color,
                bd=0,
                relief=tk.FLAT,
                font=scale_font(("Arial", 10, "bold")),
                width=8,
                command=lambda value=install: close(value),
            ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        dialog.protocol("WM_DELETE_WINDOW", lambda: close(False))
        self.root.wait_window(dialog)
        return result["install"]


    def on_wired_usb_driver_button(self):
        # WinUSB is auto-installed by the controller's MS OS descriptor, so the only
        # optional driver here is HidHide. If it's not installed, prompt to install it
        # directly (a centered notification). If it is installed, open a small options
        # window to enable/disable filtering or uninstall.
        hidhide_installed = self._sync_hidhide_installed()
        self.update_driver_buttons_visibility()

        if not hidhide_installed:
            if self.ask_centered_yes_no(
                "Install HidHide",
                "HidHide hides the controller's physical HID so games only see the virtual "
                "controller (no double input). Install it now?\n"
                "(Optional. Requires administrator privileges.)",
            ):
                self.run_hidhide_install(prompt_restart=True)
            return

        # HidHide installed → options window (enable/disable filtering, uninstall).
        try:
            import hidhide
            hidhide_active = hidhide.is_active()
        except Exception:
            hidhide_active = False

        dialog_w = int(460 * scaling_factor)
        dialog_h = int(210 * scaling_factor)
        dialog = tk.Toplevel(self.root)
        dialog.title("HidHide")
        dialog.resizable(False, False)
        dialog.config(bg="#1E1E1E")
        dialog.transient(self.root)
        dialog.grab_set()
        self.center_window_on_root(dialog, dialog_w, dialog_h)

        info_label = tk.Label(
            dialog, text="", fg="white", bg="#1E1E1E",
            font=scale_font(("Arial", 11, "bold")), justify=tk.LEFT,
        )
        info_label.pack(pady=(int(16 * scaling_factor), int(10 * scaling_factor)), padx=int(16 * scaling_factor), anchor=tk.W)

        sel_frame = tk.Frame(dialog, bg="#1E1E1E")
        sel_frame.pack(pady=int(8 * scaling_factor))
        buttons = {}

        def refresh():
            if not dialog.winfo_exists():
                return
            nonlocal hidhide_active
            info_label.config(
                text=(
                    "HidHide (hides the physical controller from games)\n"
                    f"Status: Installed\n"
                    f"Filtering: {'Enabled' if hidhide_active else 'Disabled'}"
                )
            )
            if "active" in buttons and buttons["active"].winfo_exists():
                # While a toggle is being applied/verified the button stays locked so
                # rapid re-clicks can't start a competing write.
                if getattr(self, "_hidhide_toggle_in_progress", False):
                    buttons["active"].config(text="Applying...", state=tk.DISABLED)
                else:
                    buttons["active"].config(
                        text=("Disable HidHide" if hidhide_active else "Enable HidHide"),
                        state=tk.NORMAL
                    )

        def recheck_and_refresh():
            nonlocal hidhide_installed, hidhide_active
            hidhide_installed = self._sync_hidhide_installed()
            try:
                import hidhide
                hidhide_active = hidhide.is_active() if hidhide_installed else False
            except Exception:
                hidhide_active = False
            self.update_driver_buttons_visibility()
            if not hidhide_installed and dialog.winfo_exists():
                dialog.destroy()
                return
            refresh()

        def toggle_hidhide_active():
            # Guard against rapid re-clicks: only one toggle may be in flight. The button is
            # locked for the whole lock → write → verify → unlock cycle so the displayed and
            # stored state always reflects what was actually written to the driver.
            if getattr(self, "_hidhide_toggle_in_progress", False):
                return
            if not ("active" in buttons and buttons["active"].winfo_exists()):
                return
            self._hidhide_toggle_in_progress = True
            buttons["active"].config(state=tk.DISABLED, text="Applying...")
            dialog.update_idletasks()

            def unlock_and_refresh():
                self._hidhide_toggle_in_progress = False
                recheck_and_refresh()

            # Capture the intended target once, from the current live driver state.
            try:
                import hidhide
                if hidhide_service_state() is not True:
                    unlock_and_refresh()
                    return
                target_active = not hidhide.is_active()
            except Exception as e:
                logger.error(f"Failed to read HidHide state: {e}")
                unlock_and_refresh()
                return

            max_attempts = 5

            def attempt(n):
                success = False
                try:
                    import hidhide
                    if target_active:
                        self._hide_detected_pro2_with_hidhide()
                        hidhide.set_active(True)
                    else:
                        self._unhide_detected_pro2_with_hidhide()
                        hidhide.set_active(False)
                    # Verify the write actually landed rather than trusting the IOCTL return.
                    success = (hidhide.is_active() == target_active)
                except Exception as e:
                    logger.error(f"Failed to toggle HidHide (attempt {n}): {e}")

                if success:
                    # Persist the preference so the wired watcher won't re-hide (and thus
                    # re-activate) the controller on the next replug after a Disable.
                    CONFIG.hidhide_hide_enabled = target_active
                    CONFIG.save_config()
                    unlock_and_refresh()
                    return
                if n < max_attempts and dialog.winfo_exists():
                    # Retry until the driver confirms the new state (or attempts run out).
                    dialog.after(150, lambda: attempt(n + 1))
                    return
                unlock_and_refresh()
                if dialog.winfo_exists():
                    self.show_centered_message(
                        "Error",
                        "Failed to apply HidHide setting.\n\nPlease make sure 'HidHide Configuration Client' is CLOSED."
                    )

            # Give the kernel driver a moment before the first write/verify.
            dialog.after(50, lambda: attempt(1))

        def uninstall_hidhide():
            # Close this modal options window first so its grab doesn't keep the app in
            # the foreground — otherwise the elevated UAC prompt only flashes in the
            # taskbar. run_hidhide_uninstall refreshes the top-bar button on its own.
            if dialog.winfo_exists():
                dialog.grab_release()
                dialog.destroy()
            self.run_hidhide_uninstall()

        for key, command in (
            ("active", toggle_hidhide_active),
            ("uninstall", uninstall_hidhide),
        ):
            frame = tk.Frame(sel_frame, bg=button_gray)
            frame.pack(side=tk.LEFT, padx=int(4 * scaling_factor))
            btn = tk.Button(
                frame, text=("Uninstall HidHide" if key == "uninstall" else ""),
                bg=button_gray, fg=text_color, bd=0, relief=tk.FLAT,
                font=scale_font(("Arial", 10, "bold")), width=15, command=command,
            )
            btn.pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))
            buttons[key] = btn

        close_btn_frame = tk.Frame(dialog, bg=button_gray)
        close_btn_frame.pack(pady=int(10 * scaling_factor))
        tk.Button(
            close_btn_frame, text="Close", bg=button_gray, fg=text_color,
            bd=0, relief=tk.FLAT, font=scale_font(("Arial", 10, "bold")), width=8,
            command=dialog.destroy,
        ).pack(padx=int(2 * scaling_factor), pady=int(2 * scaling_factor))

        refresh()

    def _hide_detected_pro2_with_hidhide(self):
        try:
            import hidhide
            from usb_hid_controller import enumerate_wired_controllers
            for entry in enumerate_wired_controllers(reason="hidhide_action"):
                instance_id = hidhide.hid_path_to_instance_id(entry.get("path"))
                if instance_id:
                    hidhide.hide_device(instance_id)
        except Exception as e:
            logger.debug("Failed to add detected wired controller to HidHide: %s", e)

    def _unhide_detected_pro2_with_hidhide(self):
        try:
            import hidhide
            from usb_hid_controller import enumerate_wired_controllers
            for entry in enumerate_wired_controllers(reason="hidhide_action"):
                instance_id = hidhide.hid_path_to_instance_id(entry.get("path"))
                if instance_id:
                    hidhide.unhide_device(instance_id)
        except Exception as e:
            logger.debug("Failed to remove detected wired controller from HidHide: %s", e)

    def _run_hidhide_script(self, script_name, wait_text):
        """Run a bundled HidHide install/uninstall PowerShell script elevated (runas),
        blocking until it exits. Returns the process exit code, or None on cancel/error."""
        ps1 = get_driver_path(os.path.join("hidhide", script_name))
        if not os.path.exists(ps1):
            self.show_centered_message("Error", f"Could not find {script_name}. Please verify the application files.")
            return None
        exit_code = [None]
        try:
            progress_win = tk.Toplevel(self.root)
            progress_win.title("HidHide")
            progress_win.resizable(False, False)
            progress_win.config(bg="#1E1E1E")
            progress_win.transient(self.root)
            progress_win.grab_set()
            self.center_window_on_root(progress_win, int(450 * scaling_factor), int(130 * scaling_factor))
            tk.Label(progress_win, text=wait_text, fg="white", bg="#1E1E1E",
                     font=scale_font(("Arial", 11, "bold"))).pack(pady=int(40 * scaling_factor))

            hProcess = self._launch_elevated(
                "powershell.exe", self._ps_hidden_args(ps1), progress_win=progress_win)
            if not hProcess:
                progress_win.grab_release()
                progress_win.destroy()
                self.show_centered_message("Error", "HidHide operation was cancelled (UAC prompt declined).")
                return None

            def check_process():
                if hProcess and ctypes.windll.kernel32.WaitForSingleObject(hProcess, 0) == WAIT_TIMEOUT:
                    progress_win.after(200, check_process)
                else:
                    if hProcess:
                        code = wintypes.DWORD()
                        ctypes.windll.kernel32.GetExitCodeProcess(hProcess, ctypes.byref(code))
                        exit_code[0] = code.value
                        ctypes.windll.kernel32.CloseHandle(hProcess)
                    progress_win.grab_release()
                    progress_win.destroy()

            progress_win.after(200, check_process)
            self.root.wait_window(progress_win)
        except Exception as e:
            self.show_centered_message("Error", f"Failed to run HidHide operation: {e}")
        return exit_code[0]

    def run_hidhide_install(self, prompt_restart=True):
        # Install HidHide from the bundled installer script (both builds); nothing downloaded.
        code = self._run_hidhide_script("install_hidhide.ps1", "Installing HidHide...\nPlease authorize the UAC prompt if asked.")
        if code is None:
            return False  # cancelled / could not start
        ok = self._sync_hidhide_installed()
        self.update_driver_buttons_visibility()

        if code not in (0, 3010) and not ok:
            invalidate_driver_status_cache("hidhide")
            self.show_centered_message(
                "Error",
                "HidHide installation did not complete.\n\n"
                f"Exit code: {code}\n{get_hidhide_status().describe()}")
            return False

        # Centered success notification (on the main window).
        self.show_centered_message("Success", "HidHide installed successfully.")

        # HidHide's filter driver needs a reboot to attach to already-connected
        # controllers. Ask the user first — never auto-restart.
        if prompt_restart and self.ask_centered_yes_no(
            "Restart Required",
            "A restart is required to finish HidHide setup and hide the physical "
            "controller.\n\nRestart now?",
        ):
            try:
                import subprocess
                subprocess.Popen(["shutdown", "/r", "/t", "0"])
            except Exception as e:
                self.show_centered_message("Error", f"Could not restart automatically: {e}\nPlease restart manually.")
        return bool(ok or code in (0, 3010))

    def run_hidhide_uninstall(self):
        # Uninstall from the bundled script (both builds); nothing downloaded.
        code = self._run_hidhide_script("uninstall_hidhide.ps1", "Uninstalling HidHide...\nPlease authorize the UAC prompt if asked.")
        if code is None:
            return  # cancelled / could not start
        # An undeterminable state must not read as "removed" here, so require a
        # definite False before declaring the service gone.
        still = hidhide_service_state() is not False
        self._sync_hidhide_installed()
        self.update_driver_buttons_visibility()

        if code not in (0, 3010) or still:
            log_path = os.path.join(
                os.environ.get("TEMP", ""), "Switch2Connect_HidHide_uninstall.log")
            try:
                with open(log_path, "r", encoding="utf-8-sig", errors="replace") as stream:
                    details = stream.read().strip().splitlines()[-12:]
                detail_text = "\n\n" + "\n".join(details) if details else ""
            except OSError:
                detail_text = ""
            self.show_centered_message(
                "Error",
                "HidHide uninstallation failed or left the driver service installed."
                f"\n\nExit code: {code}{detail_text}",
            )
            return False

        # The service and package are gone, but the loaded driver file may remain
        # pending removal until reboot. Report the pending restart without restoring
        # the Installed state in the UI.
        self.show_centered_message(
            "Success",
            "HidHide removal started. A restart is required to complete the uninstall.",
        )
        if self.ask_centered_yes_no(
            "Restart Required",
            "A restart is required to finish removing HidHide.\n\nRestart now?",
        ):
            try:
                import subprocess
                subprocess.Popen(["shutdown", "/r", "/t", "0"])
            except Exception as e:
                self.show_centered_message("Error", f"Could not restart automatically: {e}\nPlease restart manually.")
        return True

    def custom_askstring(self, title, prompt, initialvalue=""):
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=background_color)
        dialog.transient(self.root)
        dialog.grab_set()
        
        w = int(350 * scaling_factor)
        h = int(150 * scaling_factor)
        x = self.root.winfo_x() + (self.root.winfo_width() // 2) - (w // 2)
        y = self.root.winfo_y() + (self.root.winfo_height() // 2) - (h // 2)
        dialog.geometry(f"{w}x{h}+{x}+{y}")
        
        tk.Label(dialog, text=prompt, font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color).pack(pady=(int(15*scaling_factor), int(5*scaling_factor)))
        
        entry = tk.Entry(dialog, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", insertbackground="white", justify="center")
        entry.pack(padx=int(20*scaling_factor), fill=tk.X)
        if initialvalue:
            entry.insert(0, initialvalue)
            entry.select_range(0, tk.END)
        
        result = [None]
        def on_ok(event=None):
            result[0] = entry.get()
            dialog.destroy()
        def on_cancel(event=None):
            dialog.destroy()
            
        entry.bind("<Return>", on_ok)
        entry.bind("<Escape>", on_cancel)
        
        btn_frame = tk.Frame(dialog, bg=background_color)
        btn_frame.pack(pady=int(15*scaling_factor))
        tk.Button(btn_frame, text="OK", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=on_ok).pack(side=tk.LEFT, padx=5)
        tk.Button(btn_frame, text="Cancel", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=on_cancel).pack(side=tk.LEFT, padx=5)
        
        entry.focus_set()
        self.root.wait_window(dialog)
        return result[0]

    def custom_messagebox(self, title, message, type="info", confirm_text="Yes", cancel_text="No"):
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(bg=background_color)
        dialog.transient(self.root)
        dialog.grab_set()
        
        w = int(350 * scaling_factor)
        h = int(150 * scaling_factor)
        x = self.root.winfo_x() + (self.root.winfo_width() // 2) - (w // 2)
        y = self.root.winfo_y() + (self.root.winfo_height() // 2) - (h // 2)
        dialog.geometry(f"{w}x{h}+{x}+{y}")
        
        tk.Label(dialog, text=message, font=scale_font(("Arial", 11, "bold")), bg=background_color, fg=text_color, wraplength=int(310*scaling_factor), justify="center").pack(pady=(int(20*scaling_factor), int(10*scaling_factor)), expand=True)
        
        result = [None]
        btn_frame = tk.Frame(dialog, bg=background_color)
        btn_frame.pack(pady=(0, int(15*scaling_factor)))
        
        def set_res(res):
            result[0] = res
            dialog.destroy()
            
        if type == "yesno":
            tk.Button(btn_frame, text=confirm_text, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=lambda: set_res(True)).pack(side=tk.LEFT, padx=5)
            tk.Button(btn_frame, text=cancel_text, font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=lambda: set_res(False)).pack(side=tk.LEFT, padx=5)
        else:
            tk.Button(btn_frame, text="OK", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", width=8, relief=tk.FLAT, bd=0, command=lambda: set_res(True)).pack()
            
        dialog.bind("<Return>", lambda e: set_res(True))
        if type == "yesno":
            dialog.bind("<Escape>", lambda e: set_res(False))
        else:
            dialog.bind("<Escape>", lambda e: set_res(True))
            
        self.root.wait_window(dialog)
        return result[0]

    def get_profile_assigned_apps(self, profile_name):
        profile_data = CONFIG.profiles.get(profile_name, {})
        assigned_apps = profile_data.get("assigned_apps")
        if isinstance(assigned_apps, list):
            apps = []
            for app in assigned_apps:
                if isinstance(app, str):
                    app = {"path": app, "name": get_exe_display_name(app)}
                if isinstance(app, dict) and app.get("path"):
                    apps.append({
                        "path": app.get("path", ""),
                        "name": app.get("name") or get_exe_display_name(app.get("path")),
                    })
            return apps

        assigned_app = profile_data.get("assigned_app", {})
        if isinstance(assigned_app, str) and assigned_app:
            return [{"path": assigned_app, "name": get_exe_display_name(assigned_app)}]
        if isinstance(assigned_app, dict) and assigned_app.get("path"):
            return [{
                "path": assigned_app.get("path", ""),
                "name": assigned_app.get("name") or get_exe_display_name(assigned_app.get("path")),
            }]
        return []

    def set_profile_assigned_apps(self, profile_name, apps):
        if profile_name not in CONFIG.profiles:
            return True
        normalized_seen = set()
        normalized_apps = []
        for app in apps:
            app_path = app.get("path") if isinstance(app, dict) else str(app)
            normalized_path = normalize_app_path(app_path)
            if not normalized_path or normalized_path in normalized_seen:
                continue
            normalized_seen.add(normalized_path)
            normalized_apps.append({
                "path": os.path.normpath(app_path),
                "name": (app.get("name") if isinstance(app, dict) else None) or get_exe_display_name(app_path),
            })
        CONFIG.profiles[profile_name]["assigned_apps"] = normalized_apps
        CONFIG.profiles[profile_name].pop("assigned_app", None)

    def clear_app_from_other_profiles(self, app_path, current_profile):
        normalized_path = normalize_app_path(app_path)
        if not normalized_path:
            return
        for profile_name in list(CONFIG.profiles.keys()):
            if profile_name == current_profile:
                continue
            apps = self.get_profile_assigned_apps(profile_name)
            filtered_apps = [
                app for app in apps
                if normalize_app_path(app.get("path")) != normalized_path
            ]
            if len(filtered_apps) != len(apps):
                self.set_profile_assigned_apps(profile_name, filtered_apps)

    def refresh_assigned_apps_ui(self):
        if not hasattr(self, "assigned_apps_frame"):
            return
        for child in self.assigned_apps_frame.winfo_children():
            child.destroy()

        btn = tk.Button(
            self.assigned_apps_frame,
            text="Assign Current Profile To Apps",
            font=scale_font(("Arial", 11, "bold")),
            bg=button_gray,
            fg="white",
            relief=tk.FLAT,
            bd=0,
            command=self.open_assigned_apps_popup
        )
        btn.pack(side=tk.LEFT, padx=(int(20 * scaling_factor), int(10 * scaling_factor)))

    def refresh_profile_switching_combo_trigger_ui(self):
        if not hasattr(self, "profile_switch_trigger_frame"):
            return
        for child in self.profile_switch_trigger_frame.winfo_children():
            child.destroy()

        tk.Label(
            self.profile_switch_trigger_frame,
            text="Profile Switching Combo Trigger:",
            bg=background_color,
            fg=text_color,
            font=scale_font(("Arial", 11, "bold"))
        ).pack(side=tk.LEFT, padx=(int(10 * scaling_factor), int(2 * scaling_factor)))

        trigger_widget = self._create_profile_combo_input_widget(
            self.profile_switch_trigger_frame,
            lambda: getattr(CONFIG, "profile_switching_combo_trigger", ""),
            self.set_profile_switching_combo_trigger
        )
        trigger_widget.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

        self.profile_keyboard_output_btn = None
        self.profile_mouse_output_btn = None
        # These Profile controls are independent of virtual-controller Driver
        # Mode.  They exist whenever the separate WinUHid input stack is healthy.
        status = get_winuhid_status(use_cache=True)
        if status.state == WINUHID_HEALTHY:
            keyboard_label = ("WinUHid Virtual HID"
                              if keyboard_output.effective_mode() == keyboard_output.RAW_INPUT
                              else "Win32 API")
            mouse_label = ("WinUHid Virtual HID"
                           if raw_input_mouse.requested_mode() == "Raw Input"
                           else "Win32 API")
            self.profile_keyboard_output_btn = tk.Button(
                self.profile_switch_trigger_frame,
                text=f"Keyboard: {keyboard_label}",
                font=scale_font(("Arial", 10, "bold")), bg=button_gray, fg="white",
                relief=tk.FLAT, bd=0, command=self.toggle_winuhid_keyboard_output,
            )
            self.profile_keyboard_output_btn.pack(
                side=tk.LEFT, padx=(int(12 * scaling_factor), int(2 * scaling_factor)))
            self.profile_mouse_output_btn = tk.Button(
                self.profile_switch_trigger_frame,
                text=f"Mouse: {mouse_label}",
                font=scale_font(("Arial", 10, "bold")), bg=button_gray, fg="white",
                relief=tk.FLAT, bd=0, command=self.toggle_winuhid_mouse_output,
            )
            self.profile_mouse_output_btn.pack(side=tk.LEFT, padx=int(2 * scaling_factor))

    def set_profile_switching_combo_trigger(self, value):
        CONFIG.profile_switching_combo_trigger = value
        CONFIG.save_config()

    def open_assigned_apps_popup(self):
        popup = tk.Toplevel(self.root)
        popup.title("Assigned Apps")
        popup.configure(bg=background_color)
        
        w, h = int(400 * scaling_factor), int(300 * scaling_factor)
        root_x, root_y = self.root.winfo_rootx(), self.root.winfo_rooty()
        root_w, root_h = self.root.winfo_width(), self.root.winfo_height()
        pos_x = root_x + (root_w - w) // 2
        pos_y = root_y + (root_h - h) // 2
        popup.geometry(f"{w}x{h}+{pos_x}+{pos_y}")
        popup.transient(self.root)
        popup.grab_set()

        btn_frame = tk.Frame(popup, bg=background_color)
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=int(10 * scaling_factor))

        container = tk.Frame(popup, bg=background_color)
        container.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=int(10 * scaling_factor), pady=(int(10 * scaling_factor), 0))

        canvas = tk.Canvas(container, bg=background_color, highlightthickness=0)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=background_color)

        canvas_window = canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")

        def update_scroll_and_center(event=None):
            bbox = canvas.bbox("all")
            if not bbox: return
            canvas.configure(scrollregion=bbox)
            
            content_height = scrollable_frame.winfo_reqheight()
            canvas_height = canvas.winfo_height()
            canvas_width = canvas.winfo_width()
            
            if canvas_height <= 1:
                return

            if content_height > canvas_height:
                if not scrollbar.winfo_ismapped():
                    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
                canvas.coords(canvas_window, 0, 0)
            else:
                if scrollbar.winfo_ismapped():
                    scrollbar.pack_forget()
                y_offset = (canvas_height - content_height) // 2
                canvas.coords(canvas_window, 0, y_offset)

            canvas.itemconfig(canvas_window, width=canvas_width)

        scrollable_frame.bind("<Configure>", update_scroll_and_center)
        canvas.bind("<Configure>", update_scroll_and_center)

        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        def _on_mousewheel(event):
            if scrollbar.winfo_ismapped():
                canvas.yview_scroll(int(-1*(event.delta/120)), "units")

        def bind_mousewheel(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel(child)

        def populate_list():
            for child in scrollable_frame.winfo_children():
                child.destroy()
            apps = self.get_profile_assigned_apps(getattr(CONFIG, "active_profile", ""))
            for index, app in enumerate(apps):
                app_path = app.get("path", "")
                app_name = os.path.basename(app_path)
                try:
                    import win32api
                    lang, codepage = win32api.GetFileVersionInfo(app_path, '\\VarFileInfo\\Translation')[0]
                    str_info = u'\\StringFileInfo\\%04X%04X\\FileDescription' % (lang, codepage)
                    desc = win32api.GetFileVersionInfo(app_path, str_info)
                    if desc and len(desc) < len(app_name):
                        app_name = desc
                except Exception:
                    pass

                if app_name.lower().endswith(".exe"):
                    app_name = app_name[:-4]

                row = tk.Frame(scrollable_frame, bg=background_color)
                row.pack(fill=tk.X, pady=int(2 * scaling_factor))
                
                del_btn = tk.Button(row, text="X", bg="#cc0000", fg="white", font=scale_font(("Arial", 9, "bold")), relief=tk.FLAT, bd=0, command=lambda i=index: [self.on_remove_assigned_app(i), populate_list()])
                del_btn.pack(side=tk.RIGHT, fill=tk.Y, padx=0)
                
                lbl = tk.Label(row, text=app_name, bg=button_gray, fg="white", font=scale_font(("Arial", 11, "bold")), justify="center", anchor="center", padx=int(5*scaling_factor), pady=int(4*scaling_factor))
                lbl.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, int(2*scaling_factor)))

            bind_mousewheel(popup)

        populate_list()

        def add_and_refresh():
            popup.grab_release()
            self.on_add_assigned_app()
            populate_list()
            popup.grab_set()

        add_btn = tk.Button(btn_frame, text="Add", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=add_and_refresh)
        add_btn.pack(side=tk.LEFT, padx=int(10 * scaling_factor), expand=True, fill=tk.X)

        close_btn = tk.Button(btn_frame, text="Close", font=scale_font(("Arial", 11, "bold")), bg=button_gray, fg="white", relief=tk.FLAT, bd=0, command=popup.destroy)
        close_btn.pack(side=tk.RIGHT, padx=int(10 * scaling_factor), expand=True, fill=tk.X)

    def choose_app_path(self):
        initial_dir = os.environ.get("ProgramFiles") or os.path.expanduser("~")
        self.app_profile_poll_suspended = True
        try:
            return filedialog.askopenfilename(
                parent=self.root,
                title="Choose App",
                initialdir=initial_dir,
                filetypes=[("Applications", "*.exe"), ("All files", "*.*")],
            )
        finally:
            self.app_profile_poll_suspended = False

    def on_choose_assigned_app(self, index=0):
        if not getattr(CONFIG, "active_profile", None) or CONFIG.active_profile not in CONFIG.profiles:
            return

        app_path = self.choose_app_path()
        if not app_path:
            return

        app_name = get_exe_display_name(app_path)
        current_profile = CONFIG.active_profile
        apps = self.get_profile_assigned_apps(current_profile)
        new_app = {
            "path": os.path.normpath(app_path),
            "name": app_name,
        }

        if index < len(apps):
            apps[index] = new_app
        else:
            apps.append(new_app)

        self.clear_app_from_other_profiles(app_path, current_profile)
        self.set_profile_assigned_apps(current_profile, apps)
        CONFIG.save_config()
        self.refresh_assigned_apps_ui()

    def on_add_assigned_app(self):
        current_profile = getattr(CONFIG, "active_profile", "")
        self.on_choose_assigned_app(len(self.get_profile_assigned_apps(current_profile)))

    def on_remove_assigned_app(self, index):
        current_profile = getattr(CONFIG, "active_profile", "")
        if not current_profile or current_profile not in CONFIG.profiles:
            return
        apps = self.get_profile_assigned_apps(current_profile)
        if 0 <= index < len(apps):
            apps.pop(index)
        self.set_profile_assigned_apps(current_profile, apps)
        CONFIG.save_config()
        self.refresh_assigned_apps_ui()

    def get_foreground_app_path(self):
        try:
            import win32process
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                return ""

            _thread_id, pid = win32process.GetWindowThreadProcessId(hwnd)
            if not pid:
                return ""

            process_handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not process_handle:
                return ""

            try:
                size = wintypes.DWORD(32768)
                buffer = ctypes.create_unicode_buffer(size.value)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(process_handle, 0, buffer, ctypes.byref(size)):
                    return normalize_app_path(buffer.value)
            finally:
                ctypes.windll.kernel32.CloseHandle(process_handle)
        except Exception as e:
            logger.debug(f"Failed to read foreground app path: {e}")
        return ""

    def get_profile_for_app_path(self, app_path):
        normalized_path = normalize_app_path(app_path)
        if not normalized_path:
            return None

        for profile_name in self.get_sorted_profiles():
            for assigned_app in self.get_profile_assigned_apps(profile_name):
                if normalize_app_path(assigned_app.get("path")) == normalized_path:
                    return profile_name
        return None

    def save_active_profile_runtime_settings(self):
        if hasattr(CONFIG, 'active_profile') and CONFIG.active_profile in CONFIG.profiles:
            CONFIG.remember_profile_driver()

    def switch_to_profile(self, profile_name):
        if not profile_name or profile_name == getattr(CONFIG, "active_profile", ""):
            return False
        if profile_name not in CONFIG.profiles:
            return False

        if hasattr(self, 'profile_apply_timer') and self.profile_apply_timer:
            self.root.after_cancel(self.profile_apply_timer)
            self.profile_apply_timer = None
        self.pending_profile = None
        self.save_active_profile_runtime_settings()

        if CONFIG.switch_profile(profile_name):
            self._set_profile_button_text()
            self.app_profile_switching = True
            try:
                self.apply_profile_switch()
            finally:
                self.app_profile_switching = False
            self.close_joystick_custom_popup()
            self.close_in_app_gyro_popup()
            self.refresh_joycon_ir_sensor_buttons()
            # Close the popup last, after the UI has been updated, and without forcing
            # an intermediate repaint of it. Refreshing/painting the popup right before
            # destroying it (and closing before the main UI updated) caused the brief
            # ghosting during the switch.
            if getattr(self, "profile_popup", None) is not None and self.profile_popup.winfo_exists():
                self.close_profile_popup()
            return True
        return False

    def poll_assigned_app_focus(self):
        if not getattr(self, "root", None) or getattr(self, "is_quitting", False):
            return

        try:
            if not self.app_profile_poll_suspended and not self.app_profile_switching:
                foreground_app_path = self.get_foreground_app_path()
                target_profile = self.get_profile_for_app_path(foreground_app_path)
                if target_profile and target_profile != getattr(CONFIG, "active_profile", ""):
                    self.switch_to_profile(target_profile)
                self.last_foreground_app_path = foreground_app_path
        except Exception as e:
            logger.debug(f"Assigned app focus poll failed: {e}")
        finally:
            try:
                self.root.after(1000, self.poll_assigned_app_focus)
            except Exception:
                pass

    def _profile_sort_key(self, s):
        import re
        tokens = re.findall(r'[a-zA-Z]+|\d+|[^a-zA-Z\d]+', s)
        key = []
        for t in tokens:
            if t.isalpha():
                key.append((0, t.lower()))
            elif t.isdigit():
                key.append((1, int(t)))
            else:
                key.append((2, t))
        return key

    def get_sorted_profiles(self):
        return sorted(
            list(CONFIG.profiles.keys()),
            key=lambda name: (0 if CONFIG.profiles.get(name, {}).get("change_profile_list", False) else 1, self._profile_sort_key(name))
        )

    def _change_list_profiles(self):
        return [
            name for name in self.get_sorted_profiles()
            if CONFIG.profiles.get(name, {}).get("change_profile_list", False)
        ]

    def _show_profile_selection_notification(self, manual):
        lst = self._change_list_profiles()
        if not lst:
            return
        sel = self.pending_profile if self.pending_profile in lst else lst[0]
        idx = lst.index(sel)
        prev_name = lst[(idx - 1) % len(lst)]
        next_name = lst[(idx + 1) % len(lst)]
        layout = getattr(CONFIG, "abxy_mode", "Xbox")
        auto_close = None if manual else 3000
        # Widen the window to fit the longest profile name in the change list.
        try:
            sel_font = tkFont.Font(font=scale_font(("Segoe UI", 11, "bold")))
            name_px = max((sel_font.measure(n) for n in lst), default=0)
        except Exception:
            name_px = 0
        self.calibration_overlay.show_profile_selection(prev_name, sel, next_name, manual, layout, auto_close, name_px)

    def on_cycle_profile(self):
        if not hasattr(CONFIG, 'active_profile') or not CONFIG.profiles:
            return

        # Execute on main thread to avoid Tkinter threading errors
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.on_cycle_profile)
            return

        sorted_profiles = self._change_list_profiles()
        if not sorted_profiles:
            return

        # Initialize pending profile if not set
        if not hasattr(self, 'pending_profile') or not self.pending_profile:
            self.pending_profile = CONFIG.active_profile

        try:
            curr_idx = sorted_profiles.index(self.pending_profile)
            next_idx = (curr_idx + 1) % len(sorted_profiles)
        except ValueError:
            next_idx = 0

        self.pending_profile = sorted_profiles[next_idx]

        import utils
        manual = getattr(CONFIG, "change_profile_mode", "Manual") == "Manual"

        # Cancel any pending auto-apply timer
        if hasattr(self, 'profile_apply_timer') and self.profile_apply_timer:
            self.root.after_cancel(self.profile_apply_timer)
            self.profile_apply_timer = None

        if manual:
            # Enter selection mode: pause virtual output, wait for A (confirm) / B (cancel).
            utils.profile_selection_active = True
            self._show_profile_selection_notification(True)
        else:
            # Auto: show the selection and auto-apply after a second of inactivity.
            utils.profile_selection_active = False
            self._show_profile_selection_notification(False)
            self.profile_apply_timer = self.root.after(1000, self.apply_pending_profile)

    def on_profile_nav(self, direction):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.on_profile_nav, direction)
            return
        import utils
        if not utils.profile_selection_active:
            return
        # Debounce so a single flick / Dpad tap doesn't advance multiple steps even
        # when reported by both controllers of a merged pair.
        now = time.perf_counter()
        if now - getattr(self, "_last_profile_nav_time", 0.0) < 0.18:
            return
        self._last_profile_nav_time = now
        lst = self._change_list_profiles()
        if not lst:
            return
        sel = self.pending_profile if self.pending_profile in lst else lst[0]
        idx = lst.index(sel)
        self.pending_profile = lst[(idx + direction) % len(lst)]
        self._show_profile_selection_notification(True)

    def on_profile_confirm(self):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.on_profile_confirm)
            return
        import utils
        if not utils.profile_selection_active:
            return
        utils.profile_selection_active = False
        self.calibration_overlay.close_profile_selection()
        target = getattr(self, "pending_profile", None)
        self.pending_profile = None
        if target and target != getattr(CONFIG, "active_profile", ""):
            self.switch_to_profile(target)

    def on_profile_cancel(self):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, self.on_profile_cancel)
            return
        import utils
        utils.profile_selection_active = False
        self.calibration_overlay.close_profile_selection()
        self.pending_profile = None

    def on_profile_combo_switch(self, profile_name):
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, lambda p=profile_name: self.on_profile_combo_switch(p))
            return
        if profile_name not in CONFIG.profiles:
            return
        if profile_name == getattr(CONFIG, "active_profile", ""):
            return
        import utils
        if self.switch_to_profile(profile_name):
            self.root.after(0, lambda p=profile_name: utils.show_notification("Profile Switched", f"Current Profile: {p}"))
        
    def apply_pending_profile(self):
        self.profile_apply_timer = None
        if not hasattr(self, 'pending_profile') or not self.pending_profile:
            return
            
        if self.pending_profile == getattr(CONFIG, 'active_profile', ""):
            return # No change
            
        self.switch_to_profile(self.pending_profile)
            
        self.pending_profile = None

    def apply_profile_switch(self):
        self.close_joystick_custom_popup()
        new_profile_name = getattr(CONFIG, 'active_profile', "")
        if not new_profile_name or new_profile_name not in CONFIG.profiles:
            return
            
        new_driver = CONFIG.profiles[new_profile_name].get("driver_type")
        if not new_driver:
            new_driver = getattr(CONFIG, "driver_type", "WinUHid")
            CONFIG.profiles[new_profile_name]["driver_type"] = new_driver
        new_emu = CONFIG.profiles[new_profile_name].get("simulation_mode")
        if not new_emu:
            new_emu = getattr(CONFIG, "simulation_mode", "PS5")
            CONFIG.profiles[new_profile_name]["simulation_mode"] = new_emu

        if new_driver == "WinUHid":
            new_emu = WINUHID_EMU_MODES.get(new_emu, new_emu)

        # MSIX without WinUHid: run the same Emu Mode with another driver, without asking. The
        # profile keeps WinUHid, so an early capability miss never becomes a profile change.
        temporary_driver_fallback = (
            new_driver == "WinUHid" and not packaged_winuhid_available())
        if temporary_driver_fallback:
            new_driver, new_emu = CONFIG.begin_winuhid_fallback(new_emu)
        else:
            CONFIG.end_winuhid_fallback(new_driver)
            
        CONFIG.save_config()

        driver_changed = getattr(CONFIG, "driver_type", "") != new_driver
        emu_changed = getattr(CONFIG, "simulation_mode", "") != new_emu
        
        # Pre-set the target driver's default to avoid double recreation in update_driver_type_setting
        if new_driver == "ViGEmBus":
            CONFIG.vigembus_sim_mode = new_emu
        elif new_driver == "USBIP":
            CONFIG.usbip_sim_mode = new_emu
        else:
            CONFIG.winuhid_sim_mode = new_emu

        # 2. ???單?rofile?river
        if driver_changed:
            if getattr(self, 'driver_switch', None):
                self.driver_switch.set_value(new_driver)
            self.update_driver_type_setting(
                new_driver,
                persist_preference=not temporary_driver_fallback)
            
        # 3. ???單?rofile?mu Mode (If driver changed, it was already applied, but we ensure UI is updated)
        if not driver_changed and emu_changed:
            if getattr(self, 'sim_mode_switch', None):
                self.sim_mode_switch.set_value(new_emu)
            self.update_sim_mode_setting(
                new_emu, persist_preference=not temporary_driver_fallback)
        elif getattr(self, 'sim_mode_switch', None):
            self.sim_mode_switch.set_value(new_emu)

        # Reconcile the Profile-scoped keyboard backend immediately. Controller
        # workers observe settings_generation and reconcile their mouse devices.
        keyboard_output.initialize()
        self.wake_controller_mouse_output_reconcile()
        self.refresh_profile_switching_combo_trigger_ui()
        if (getattr(self, "winuhid_manager_popup", None) is not None
                and self.winuhid_manager_popup.winfo_exists()):
            self.refresh_winuhid_driver_manager()

        # 4. ???單?rofile?ustom buttons?隞身摰?
        self.refresh_ui_for_profile()
        self.cancel_all_calibration_after_profile_switch()

    def on_profile_selected(self, event):
        return
            
        # 1. 蝝?銝身摰river?mu Mode?喳??祉?profile
    def on_add_profile(self):
        i = 1
        while f"Profile {i}" in CONFIG.profiles:
            i += 1
        new_name = f"Profile {i}"
        
        # 1. 蝝?銝身摰river?mu Mode?喳??祉?profile
        if hasattr(CONFIG, 'active_profile') and CONFIG.active_profile in CONFIG.profiles:
            CONFIG.remember_profile_driver()
            
        if CONFIG.add_profile(new_name):
            self.set_profile_assigned_apps(CONFIG.active_profile, [])
            CONFIG.profiles[CONFIG.active_profile]["change_profile_list"] = True
            CONFIG.profiles[CONFIG.active_profile]["profile_switching_combo"] = ""
            CONFIG.save_config()
            self._set_profile_button_text()
            self.apply_profile_switch()
            self.refresh_assigned_apps_ui()

    def on_rename_profile(self):
        current_name = CONFIG.active_profile
        new_name = self.custom_askstring("Rename Profile", f"Rename '{current_name}' to:", initialvalue=current_name)
        if new_name and new_name != current_name:
            if new_name in CONFIG.profiles:
                self.custom_messagebox("Error", f"Profile '{new_name}' already exists.", type="error")
            else:
                if CONFIG.rename_profile(new_name):
                    self._set_profile_button_text()
                    self.refresh_assigned_apps_ui()

    def on_reset_profile(self):
        current_name = CONFIG.active_profile
        if self.custom_messagebox("Reset Profile", f"Are you sure you want to reset profile '{current_name}'?", type="yesno"):
            keep_change_profile_list = bool(CONFIG.profiles.get(current_name, {}).get("change_profile_list", False))
            if CONFIG.reset_profile_to_default(current_name):
                if current_name in CONFIG.profiles:
                    CONFIG.profiles[current_name]["change_profile_list"] = keep_change_profile_list
                    CONFIG.save_config()
                # We can just apply the profile switch to reload everything from CONFIG.profiles
                self.apply_profile_switch()
                self.refresh_assigned_apps_ui()
                refresh_popup_rows = getattr(self, "refresh_profile_popup_rows", None)
                if callable(refresh_popup_rows) and getattr(self, "profile_popup", None) is not None and self.profile_popup.winfo_exists():
                    refresh_popup_rows()
                
    def _unique_profile_name(self, existing, name):
        """Return ``name``, or ``name (2)`` / ``name (3)`` ... when it is taken."""
        if name not in existing:
            return name
        index = 2
        while f"{name} ({index})" in existing:
            index += 1
        return f"{name} ({index})"

    def _normalize_imported_profile(self, profile_data):
        """Fill an imported profile out to the canonical profile shape."""
        import copy
        normalized = CONFIG.get_default_profile_dict()
        if isinstance(profile_data, dict):
            normalized.update(copy.deepcopy(profile_data))
            # Profile exports from older versions have only the per-category,
            # per-side IR Mouse flag.  Preserve an enabled flag when importing
            # them into the unified WinUHid Manager setting.
            if "mouse_output_mode" not in profile_data:
                legacy_raw = False
                for cat in ("xbox", "ps4", "ps5_winuhid", "ps5_usbip", "switch1", "switch2"):
                    cat_data = profile_data.get(cat, {})
                    sensor = cat_data.get("joycon_ir_sensor", {}) if isinstance(cat_data, dict) else {}
                    for side in ("left", "right"):
                        side_data = sensor.get(side, {}) if isinstance(sensor, dict) else {}
                        mouse = side_data.get("ir_mouse", {}) if isinstance(side_data, dict) else {}
                        value = mouse.get("raw_input", False) if isinstance(mouse, dict) else False
                        if isinstance(value, str):
                            value = value.strip().lower() in ("true", "1", "yes", "on")
                        legacy_raw = legacy_raw or bool(value)
                normalized["mouse_output_mode"] = "Raw Input" if legacy_raw else None
        if not isinstance(normalized.get("assigned_apps"), list):
            normalized["assigned_apps"] = []
        normalized["change_profile_list"] = bool(normalized.get("change_profile_list", False))
        if not isinstance(normalized.get("profile_switching_combo"), str):
            normalized["profile_switching_combo"] = ""
        normalized.pop("assigned_app", None)
        return normalized

    def _dedupe_assigned_apps(self, profiles, priority_names):
        """An exe may only be assigned to one profile; ``priority_names`` win."""
        seen = set()
        ordered = list(priority_names) + [n for n in profiles if n not in priority_names]
        for profile_name in ordered:
            profile_data = profiles.get(profile_name)
            if not isinstance(profile_data, dict):
                continue
            kept = []
            for app in profile_data.get("assigned_apps") or []:
                app_path = app.get("path") if isinstance(app, dict) else str(app)
                normalized_path = normalize_app_path(app_path)
                if not normalized_path or normalized_path in seen:
                    continue
                seen.add(normalized_path)
                kept.append({
                    "path": os.path.normpath(app_path),
                    "name": (app.get("name") if isinstance(app, dict) else None) or get_exe_display_name(app_path),
                })
            profile_data["assigned_apps"] = kept

    def _write_config_yaml(self, updates):
        """Merge ``updates`` into config.yaml on disk under the Config save lock."""
        with CONFIG._save_lock:
            data = {}
            if os.path.exists(CONFIG.config_file_path):
                try:
                    with open(CONFIG.config_file_path, 'r', encoding='utf-8') as f:
                        data = yaml.load(f, Loader=_YamlLoader) or {}
                except Exception:
                    data = {}
            data.update(updates)
            with open(CONFIG.config_file_path, 'w', encoding='utf-8') as f:
                yaml.dump(data, f, Dumper=_YamlDumper, default_flow_style=False)

    def on_import_profiles(self):
        # The foreground-app poller must not fire a profile switch while a modal
        # file dialog owns the foreground window (same guard as choose_app_path).
        self.app_profile_poll_suspended = True
        try:
            file_path = filedialog.askopenfilename(
                parent=self.root,
                title="Choose a .yaml File",
                filetypes=[("YAML files", "*.yaml")],
            )
        finally:
            self.app_profile_poll_suspended = False
        if not file_path:
            return

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                imported = yaml.load(f, Loader=_YamlLoader)
        except Exception as e:
            self.custom_messagebox("Import", f"Failed to read the file:\n{e}", type="error")
            return

        if not isinstance(imported, dict):
            self.custom_messagebox("Import", "This file is not a valid config file.", type="error")
            return
        imported_profiles = imported.get("profiles")
        if not isinstance(imported_profiles, dict):
            imported_profiles = {}
        file_has_controller_data = has_controller_related_data(imported)
        if not imported_profiles and not file_has_controller_data:
            self.custom_messagebox("Import", "This file contains nothing to import.", type="error")
            return

        names = sorted(imported_profiles.keys(), key=self._profile_sort_key)
        selected, keep_current, include_calibration = self._open_profile_checklist_dialog(
            "Choose Profiles to Import", names, "Import", show_keep_current=True,
            show_calibration=file_has_controller_data,
            calibration_confirm_message="Warning: Current controller related data will be replaced.",
        )
        if selected is None:
            return
        if not selected:
            # Nothing to import into the profile store - never drop the local profiles.
            keep_current = True

        # Remember the current driver/emu mode on the active profile before the
        # profile store is rewritten, exactly like on_add_profile does.
        if CONFIG.active_profile in CONFIG.profiles:
            CONFIG.remember_profile_driver()

        import copy
        merged = copy.deepcopy(CONFIG.profiles) if keep_current else {}
        imported_names = []
        for name in selected:
            target_name = self._unique_profile_name(merged, name) if keep_current else name
            merged[target_name] = self._normalize_imported_profile(imported_profiles.get(name))
            imported_names.append(target_name)

        self._dedupe_assigned_apps(merged, imported_names)

        # Keep using the current profile; only fall back when it no longer exists.
        active = CONFIG.active_profile if CONFIG.active_profile in merged else next(iter(merged))

        if selected:
            updates = {
                key: value for key, value in imported.items()
                if key not in ("profiles", "active_profile") and key not in MACHINE_LOCAL_CONFIG_KEYS
            }
            # The profile switching combo trigger only gets overwritten by a real
            # input: an unset value in the imported file must not clear a local one.
            if not str(updates.get("profile_switching_combo_trigger") or "").strip():
                updates.pop("profile_switching_combo_trigger", None)
            if not include_calibration:
                # Scrub only what is coming in: dropping these keys from ``updates``
                # leaves the local values in config.yaml untouched, and only the newly
                # imported profiles are cleaned so kept profiles keep their entries.
                strip_controller_related(updates)
                for name in imported_names:
                    strip_controller_related_from_profile(merged[name])
            updates["profiles"] = merged
            updates["active_profile"] = active
        else:
            # Controller related data only - leave the profile store and every other
            # setting exactly as they are.
            updates = {
                key: imported[key] for key in CONTROLLER_RELATED_CONFIG_KEYS
                if key in imported and key not in MACHINE_LOCAL_CONFIG_KEYS
            }

        try:
            self._write_config_yaml(updates)
        except Exception as e:
            self.custom_messagebox("Import", f"Failed to write the config file:\n{e}", type="error")
            return

        CONFIG.load_config()
        self._set_profile_button_text()
        self.apply_profile_switch()
        self.refresh_assigned_apps_ui()
        self.refresh_profile_switching_combo_trigger_ui()
        refresh_popup_rows = getattr(self, "refresh_profile_popup_rows", None)
        if callable(refresh_popup_rows) and getattr(self, "profile_popup", None) is not None and self.profile_popup.winfo_exists():
            refresh_popup_rows()
        # Re-save so a save queued before the import cannot land on top of it.
        CONFIG.save_config()
        summary = f"Imported {len(imported_names)} profile(s)."
        if include_calibration:
            summary = (
                "Imported controller related data."
                if not imported_names else summary + "\nController related data imported."
            )
        self.custom_messagebox("Import", summary, type="info")

    def on_export_profiles(self):
        live_snapshot = {key: getattr(CONFIG, key, None) for key in CONTROLLER_RELATED_PRESENCE_KEYS}
        live_snapshot["profiles"] = CONFIG.profiles
        selected, _, include_calibration = self._open_profile_checklist_dialog(
            "Choose Profiles to Export", self.get_sorted_profiles(), "Export",
            show_calibration=has_controller_related_data(live_snapshot),
        )
        if selected is None:
            return

        self.app_profile_poll_suspended = True
        try:
            file_path = filedialog.asksaveasfilename(
                parent=self.root,
                title="Choose Export Location",
                defaultextension=".yaml",
                filetypes=[("YAML files", "*.yaml")],
                initialfile="switch2_profiles.yaml" if selected else "switch2_controller_data.yaml",
            )
        finally:
            self.app_profile_poll_suspended = False
        if not file_path:
            return
        if not file_path.lower().endswith(".yaml"):
            file_path = os.path.splitext(file_path)[0] + ".yaml"

        import copy
        try:
            with CONFIG._save_lock:
                data = {}
                if os.path.exists(CONFIG.config_file_path):
                    with open(CONFIG.config_file_path, 'r', encoding='utf-8') as f:
                        data = yaml.load(f, Loader=_YamlLoader) or {}
                if selected:
                    # The in-memory profile store is authoritative (saves are async).
                    data["profiles"] = {
                        name: copy.deepcopy(CONFIG.profiles[name])
                        for name in selected if name in CONFIG.profiles
                    }
                    if not include_calibration:
                        strip_controller_related(data)
                    if CONFIG.active_profile in data["profiles"]:
                        data["active_profile"] = CONFIG.active_profile
                    else:
                        data["active_profile"] = next(iter(data["profiles"]), CONFIG.active_profile)
                    for key in MACHINE_LOCAL_CONFIG_KEYS:
                        data.pop(key, None)
                else:
                    # Controller related data only - no profiles, no other settings.
                    data = {
                        key: value for key, value in data.items()
                        if key in CONTROLLER_RELATED_CONFIG_KEYS
                    }
                with open(file_path, 'w', encoding='utf-8') as f:
                    yaml.dump(data, f, Dumper=_YamlDumper, default_flow_style=False)
        except Exception as e:
            self.custom_messagebox("Export", f"Failed to export:\n{e}", type="error")
            return

        summary = f"Exported {len(selected)} profile(s)." if selected else "Exported controller related data."
        if selected and include_calibration:
            summary += "\nController related data included."
        self.custom_messagebox("Export", summary, type="info")

    def on_delete_profile(self):
        if len(CONFIG.profiles) <= 1:
            self.custom_messagebox("Delete Profile", "Cannot delete the last profile.", type="warning")
            return
            
        current_name = CONFIG.active_profile
        if self.custom_messagebox("Delete Profile", f"Are you sure you want to delete profile '{current_name}'?", type="yesno"):
            if CONFIG.delete_profile():
                self._set_profile_button_text()
                # Since the old profile is deleted, we just apply the new profile directly
                self.apply_profile_switch()
                self.refresh_assigned_apps_ui()

    def refresh_ui_for_profile(self):
        self._set_profile_button_text()
        self._sync_active_mode_shift_mapping_ui(save=True)
        self.layout_switch.set_value(CONFIG.abxy_mode)
        self.rumble_mode_switch.set_value(getattr(CONFIG, "rumble_mode", "Xbox"))
        self.update_rumble_mode_ui(getattr(CONFIG, "rumble_mode", "Xbox"))
        self.vibration_strength_scale.set(CONFIG.vibration_strength)
        self.vibration_frequency_scale.set(CONFIG.vibration_frequency)
        if hasattr(self, "rumble_delay_entry"):
            self.rumble_delay_entry.delete(0, tk.END)
            self.rumble_delay_entry.insert(0, str(getattr(CONFIG, "rumble_delay_ms", 0)))
        self._refresh_mapping_comboboxes()
        if hasattr(self, 'gc_trigger_combo'):
            current_val = getattr(CONFIG, "gc_trigger_mode", "100% at Bump")
            try:
                idx = self.gc_trigger_values.index(current_val)
                self.gc_trigger_combo.set(self.gc_trigger_labels[idx])
            except ValueError:
                self.gc_trigger_combo.set(self.gc_trigger_labels[1])
                
            if hasattr(self, 'gc_click_map_frame'):
                if current_val == "100% at Max":
                    self.gc_click_map_frame.pack_forget()
                else:
                    self.gc_click_map_frame.pack(side=tk.LEFT, padx=(int(5 * scaling_factor), 0))

        self.refresh_assigned_apps_ui()

        # Update Built-in Gyro Mouse
        if hasattr(self, 'gyro_mode_switch'):
            mode_value = getattr(CONFIG, "gyro_mode", "World")
            self.gyro_mode_switch.set_value(mode_value if mode_value in ("World", "Yaw") else "World")
        if hasattr(self, 'mode_shift_switch'):
            self.mode_shift_switch.set_value(CONFIG.mode_shift_enabled)
        if hasattr(self, 'gyro_always_active_switch'):
            self.gyro_always_active_switch.set_value(bool(getattr(CONFIG, "gyro_always_active", False)))
        if hasattr(self, 'gyro_control_switch'):
            gyro_control_mode = "Steering" if getattr(CONFIG, "gyro_mode", "World") == "Roll" else getattr(CONFIG, "gyro_control_mode", "Mouse")
            self.gyro_control_switch.set_value(gyro_control_mode)
            self._update_gyro_control_visibility(gyro_control_mode)
        if hasattr(self, 'sens_scale'):
            self._updating_gyro_control_sensitivity = True
            self.sens_scale.set(self._current_gyro_control_sensitivity())
            self._updating_gyro_control_sensitivity = False
        if hasattr(self, 'stick_scale'):
            self.stick_scale.set(getattr(CONFIG, "stick_mouse_sensitivity", 20.0))
                
        # Update Gyro Passthrough Mode
        if hasattr(self, 'passthrough_mode_switch'):
            current_passthrough = getattr(CONFIG, "gyro_passthrough_mode", "Default")
            self.passthrough_mode_switch.set_value(current_passthrough)
            try:
                idx = self.passthrough_mode_switch.values.index(current_passthrough)
                self.update_passthrough_mode(current_passthrough)
            except ValueError:
                pass
                
        # Update 9-axis Assist / Horizon Lock.  The V2 pipeline and V2 Horizon are
        # derived from these two, so there is nothing else to re-sync here.
        if hasattr(self, 'stabilized_gyro_switch'):
            self.stabilized_gyro_switch.set_value(getattr(CONFIG, "gyro_passthrough_9axis_enabled", False))

        if hasattr(self, 'steam_roll_comp_switch'):
            self.steam_roll_comp_switch.set_value(getattr(CONFIG, "steam_roll_compensation", False))

        if hasattr(self, 'deadzone_scale'):
            self.deadzone_scale.set(getattr(CONFIG, "virtual_gyro_soft_deadzone", 0.0))
        if hasattr(self, 'in_app_deadzone_scale'):
            self.in_app_deadzone_scale.set(getattr(CONFIG, "in_app_gyro_soft_deadzone", 0.0))
                
        # Update Cemuhook Sensitivity
        if hasattr(self, 'cemuhook_sens_scale'):
            self.cemuhook_sens_scale.set(getattr(CONFIG, "cemuhook_sensitivity", 1))
                
        # Update DJG Settings as the last step. The DJG handlers each rebuild the
        # player area, so suppress those rebuilds and do a single one at the end to
        # avoid the player slots flashing/ghosting several times during the switch.
        self._suppress_player_slot_refresh = True
        self._player_slot_refresh_pending = False
        try:
            if hasattr(self, 'djg_enabled_switch'):
                djg_enabled = getattr(CONFIG, "djg_enabled", False)
                self.djg_enabled_switch.set_value(djg_enabled)
                self.update_djg_enabled_setting(djg_enabled)

            if hasattr(self, 'djg_dominant_var'):
                djg_dominant = getattr(CONFIG, "djg_dominant_side", "Right")
                self.djg_dominant_var.set(djg_dominant)
                if djg_dominant in ("Left", "Right") and hasattr(self, 'djg_dominant_switch'):
                    self.djg_dominant_switch.set_value(djg_dominant)
                self.update_djg_dominant_setting(djg_dominant)

            if hasattr(self, 'djg_mode_combo'):
                djg_mode = getattr(CONFIG, "djg_mode", "Single Side Toggle")
                self.djg_mode_var.set(djg_mode)
                self.update_djg_mode_setting(djg_mode)

            if hasattr(self, 'djg_activation_switch'):
                djg_activation = getattr(CONFIG, "djg_activation", "Toggle")
                self.djg_activation_switch.set_value(djg_activation)
                self.update_djg_activation_setting(djg_activation)
        finally:
            self._suppress_player_slot_refresh = False

        if getattr(self, '_player_slot_refresh_pending', False):
            self._player_slot_refresh_pending = False
            self.force_refresh_player_slots()

    def on_setting_changed(self, event=None):
        def get_mapping(key, mapping_scope=None):
            suffix = self._mapping_scope_suffix(mapping_scope)
            attr_key = self._mapping_attr(key, suffix)
            combo = getattr(self, f"{attr_key}_combo", None)
            if combo is None: return "Default"
            val = combo.get()
            if val in MOUSE_CLICK_BACK_BUTTON_TOKENS:
                curr = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
                mouse_click_mapping = parse_mouse_click_mapping(curr)
                if mouse_click_mapping:
                    option_token, mode = mouse_click_mapping
                    if option_token == val:
                        return f"Custom[{mode}]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[option_token]}"
                return f"Custom[Hold]:{MOUSE_CLICK_BACK_BUTTON_TOKENS[val]}"
            if val in ("Custom", GYRO_LOCK_LABEL, MODE_SHIFT_LABEL, IN_APP_GYRO_LABEL):
                curr = CONFIG.get_mapping_setting_scoped(key, "Default", mapping_scope)
                if curr.startswith("Custom"):
                    return curr
            return val

        # Only write back the scope the user is actually editing. The other
        # scope's config is already kept in sync at the config level (In-app
        # Gyro cross-mapping) and its hidden combos hold stale values, so
        # writing them back here would clobber the just-applied sync.
        active_scope = "in_app_gyro_mode_mappings" if getattr(self, "settings_active_tab", None) == "in_app_gyro_mode_mapping" else None
        for mapping_scope in (active_scope,):
            suffix = self._mapping_scope_suffix(mapping_scope)
            for key in [
                "home", "capt", "c", "plus", "minus",
                "a", "b", "x", "y",
                "up", "down", "left", "right",
                "zl", "l", "zr", "r",
                "l_stk", "r_stk",
                "gl", "gr", "sll", "srl", "slr", "srr",
                "gc_l_click", "gc_r_click"
            ]:
                attr_key = self._mapping_attr(key, suffix)
                if getattr(self, f"{attr_key}_combo", None) is not None:
                    CONFIG.set_mapping_setting_scoped(key, get_mapping(key, mapping_scope), mapping_scope)
            for key in ["l_joystick", "r_joystick"]:
                attr_key = self._mapping_attr(key, suffix)
                combo = getattr(self, f"{attr_key}_combo", None)
                if combo is not None:
                    CONFIG.set_mapping_setting_scoped(key, combo.get(), mapping_scope)
        if hasattr(self, 'gc_trigger_combo'):
            pass # Value is already saved by the Combobox command
        CONFIG.save_config()
        self._refresh_mapping_comboboxes()
        self.root.focus_set()

    def update(self, controllers_info):
        if self.main_frame is None:
            self.main_frame = tk.Frame(self.root, bg=background_color); self.main_frame.pack(pady=(10, 5), fill=tk.Y)
            self.players_info = None
        self.current_controllers = controllers_info
        # This is the fast path -- it runs the moment a pad connects, ahead of the
        # background WinUSB poll -- so the wired PIDs are collected here too, or every
        # wired label would keep the previous controller's name until that poll lands.
        detected = False
        wired_pids = set()
        for vc in controllers_info or []:
            if vc is None:
                continue
            for controller in getattr(vc, "controllers", []) or []:
                if controller is None:
                    continue
                is_usb_hid = controller.__class__.__name__ == "USBHidController"
                if is_usb_hid or getattr(controller, "_hidhide_instance_id", None):
                    detected = True
                if is_usb_hid:
                    wired_pids.add(getattr(controller, "usb_product_id", PRO_CONTROLLER2_PID))
        self.wired_pro2_detected = detected
        self.wired_controller_pids = sorted(wired_pids)
        self.update_driver_buttons_visibility()
        # Refresh the header here too. In wired-only mode it reads wired_pro2_detected, and
        # its other callers are the button-layout rebuild and the 5 s ESP32 status poll --
        # neither of which fires when a wired pad connects, so the status would otherwise sit
        # on "Pending USB Connection" for up to 5 seconds after the controller is ready.
        try:
            self.update_header_status()
        except Exception:
            logger.debug("Header status refresh failed", exc_info=True)
        
        if hasattr(self, 'djg_dominant_var'):
            djg_dominant = getattr(CONFIG, "djg_dominant_side", "Right")
            self.djg_dominant_var.set(djg_dominant)
            if djg_dominant in ("Left", "Right") and hasattr(self, 'djg_dominant_switch'):
                self.djg_dominant_switch.set_value(djg_dominant)
        
        # Check if the driver type has been changed/fallback under the hood
        active_driver = getattr(CONFIG, "driver_type", "WinUHid")
        if hasattr(self, 'driver_switch') and self.driver_switch.values[self.driver_switch.current_index] != active_driver:
            if active_driver == "ViGEmBus":
                CONFIG.simulation_mode = CONFIG.vigembus_sim_mode
            elif active_driver == "USBIP":
                CONFIG.simulation_mode = CONFIG.usbip_sim_mode
            else:
                CONFIG.simulation_mode = CONFIG.winuhid_sim_mode
            CONFIG.save_config()
            
            self.driver_switch.set_value(active_driver)
            self.update_driver_button()
            if active_driver == "ViGEmBus":
                self.sim_mode_switch.update_options(["Xbox360", "PS4"], ["Xbox360", "PS4"], CONFIG.simulation_mode)
            elif active_driver == "USBIP":
                self.sim_mode_switch.update_options(["Switch1", "Switch2", "PS5"], ["Switch1", "Switch2", "PS5"], CONFIG.simulation_mode)
            else:
                self.sim_mode_switch.update_options(["Xbox One", "PS4", "PS5"], ["Xbox One", "PS4", "PS5"], CONFIG.simulation_mode)
        # A slot is only "connected" if the VirtualController exists AND has physical controllers
        any_connected = any(c is not None and len(getattr(c, 'controllers', [])) > 0 for c in controllers_info)
        self.no_controllers = not any_connected
        if any_connected:
            if self.players_info is None:
                for w in self.main_frame.winfo_children(): w.destroy()
                
                self.row1 = tk.Frame(self.main_frame, bg=background_color)
                self.row1.pack(pady=5, fill=tk.X)
                
                self.players_info = []
                for i in range(4):
                    parent_row = self.row1
                    p = PlayerInfoBlock(parent_row, self)
                    p.main_frame.pack(padx=10, pady=10, side=tk.LEFT)
                    self.players_info.append(p)
            for i, player_info in enumerate(self.players_info):
                vc = controllers_info[i] if i < len(controllers_info) else None
                if vc is not None and len(vc.controllers) > 0: 
                    player_info.displayControllersInfo(vc)
                else: 
                    player_info.clearControllerInfo()
        else:
            if self.players_info is not None:
                for p in self.players_info: p.main_frame.destroy()
                self.players_info = None
            if not any(isinstance(w, tk.Label) and w.cget("text").startswith("Press button") for w in self.main_frame.winfo_children()):
                for w in self.main_frame.winfo_children(): w.destroy()
                tk.Label(self.main_frame, text="Press button of a paired controller, or hold sync button to pair", font=self.font, bg=background_color, fg=text_color).pack()
                tk.Label(self.main_frame, image=self.pairing_hint_image, bg=background_color).pack(pady=10)

    def hide_to_tray(self):
        self.root.withdraw()
        if not hasattr(self, 'tray_icon') or self.tray_icon is None:
            self.setup_tray()
        else:
            try: self.tray_icon.run_detached()
            except: pass

    def show_window(self, icon=None, item=None):
        if hasattr(self, 'tray_icon') and self.tray_icon:
            self.tray_icon.stop()
            self.tray_icon = None
        self.root.after(0, self.root.deiconify)

    def setup_tray(self):
        try:
            img = Image.open(get_resource('images/icon.png'))
        except:
            img = Image.new('RGB', (64, 64), color=(0, 195, 227)) # Cyan fallback
        
        menu = (item('Show', self.show_window, default=True), item('Exit', lambda: self.root.after(0, self.on_quit)))
        self.tray_icon = pystray.Icon("Switch2Connect", img, "Switch 2 Connect", menu, action=self.show_window)
        self.tray_icon.run_detached()

    def _shutdown_virtual_devices_for_power_event(self, detach_timeout=1.0):
        """Detach USBIP first, then stop every virtual-device server.

        Windows must not be allowed to tear down this process while usbip-win2
        still has an attached device backed by our user-mode socket.  Mark every
        controller terminal before detaching so a PS5 disconnect callback cannot
        race the shutdown by starting its reconnect worker.
        """
        vcs = [vc for vc in getattr(self, 'current_controllers', []) or [] if vc is not None]
        try:
            from discoverer import VIRTUAL_CONTROLLERS
            for vc in VIRTUAL_CONTROLLERS:
                if vc is not None and vc not in vcs:
                    vcs.append(vc)
        except Exception:
            pass
        for vc in vcs:
            try:
                vc.running = False
                vc._suppress_usbip_reconnect = True
                with vc._usbip_reconnect_lock:
                    vc._usbip_reconnect_generation += 1
                    vc._usbip_reconnect_active = False
                for controller in getattr(vc, 'controllers', []) or []:
                    controller.interp_running = False
                    controller.suspended = True
                    controller._is_suspending = True
            except Exception:
                logger.debug("Failed to mark virtual controller for power shutdown", exc_info=True)

        # One inventory query handles every player.  This must happen before any
        # server/socket is stopped, otherwise the kernel USBIP client observes an
        # abrupt transport loss and can display an error during Windows shutdown.
        try:
            from virtual_controller import detach_all_usbip_devices
            detach_all_usbip_devices(timeout=detach_timeout)
        except Exception:
            logger.debug("Power shutdown USBIP detach failed", exc_info=True)

        for vc in vcs:
            try:
                vc.force_close(usbip_already_detached=True)
            except Exception:
                logger.debug("Power shutdown virtual-device close failed", exc_info=True)

    def on_quit(self):
        if getattr(self, 'is_cleaning_up', False): return
        self._close_kofi_window()
        try:
            if (MAG_TESTER_BUILD_ENABLED
                    and (self.mag_tester_window is not None
                         or GYRO_PHASE0_RECORDER.is_recording)):
                self._close_mag_tester()
        except Exception:
            logger.exception("Failed to close Mag Tester")
        try:
            if getattr(self, "wired_device_listener", None):
                self.wired_device_listener.stop()
        except Exception as e:
            logger.debug("Failed to stop wired device listener: %s", e)
        
        # Fallback query current root window geometry directly before saving
        try:
            if self.root and self.root.state() == 'normal':
                w = self.root.winfo_width()
                h = self.root.winfo_height()
                rx = self.root.winfo_x()
                ry = self.root.winfo_y()
                if w > 100 and h > 100:
                    self.last_width = w
                    self.last_height = h
                    self.last_x = rx
                    self.last_y = ry
        except Exception:
            pass
            
        # Save last window size if we tracked a normal state size
        if getattr(self, 'last_width', None) is not None and getattr(self, 'last_height', None) is not None:
            CONFIG.window_width = self.last_width
            CONFIG.window_height = self.last_height
            CONFIG.window_x = getattr(self, 'last_x', None)
            CONFIG.window_y = getattr(self, 'last_y', None)
            CONFIG.save_config()
            
        self.is_cleaning_up = True; self.is_quitting = True; set_shutting_down(True); self.root.withdraw()
        if hasattr(self, 'tray_icon') and self.tray_icon:
            try: self.tray_icon.stop()
            except: pass
        def cleanup():
            try:
                self._shutdown_virtual_devices_for_power_event(detach_timeout=1.5)
                vcs = [vc for vc in getattr(self, 'current_controllers', []) if vc and getattr(vc, 'loop', None) and vc.loop.is_running()]
                if vcs:
                    async def disconnect():
                        for vc in vcs:
                            if hasattr(vc, 'vg_controller') and vc.vg_controller:
                                try: vc.vg_controller.unregister_notification()
                                except: pass
                            for c in vc.controllers[:]:
                                if c.client and c.client.is_connected: 
                                    await c.disconnect()
                                    await asyncio.sleep(0.3)
                        await asyncio.sleep(3.5)
                    
                    fut = asyncio.run_coroutine_threadsafe(disconnect(), vcs[0].loop)
                    try:
                        # Increased timeout protection to 20 seconds to ensure clean sequential shutdown for 3+ controllers
                        fut.result(timeout=20.0)
                    except:
                        pass
                # Issue 5: even if there were no active virtual controllers (e.g. a
                # controller was mid-connect), make sure the ESP32-S3 stops scanning,
                # disables auto-connect and drops any remaining BLE links before exit,
                # so nothing stays connected and the bridge idles until the next launch.
                try:
                    from usb_serial_bridge import shutdown_all_bridges
                    shutdown_all_bridges()
                except Exception:
                    pass
            except: pass
            finally: self.root.after(0, lambda: (self.root.destroy(), os._exit(0)))
        threading.Thread(target=cleanup, daemon=True).start()

    def handle_power_event(self, wparam):
        current_time = time.strftime("%H:%M:%S")
        if wparam == win32con.PBT_APMSUSPEND:
            logger.info(f"[{current_time}] System Suspend detected (PBT_APMSUSPEND). Starting cleanup...")
            set_suspending(True)
            # Release the shared virtual/standard keyboard before controller
            # threads stop producing edges; otherwise a held mapping can remain
            # logically down across sleep until the next physical transition.
            keyboard_output.release_all()

            # Match the proven 2.1 suspend path.  Do not touch CDC here: once the
            # host sleeps, heartbeat stops naturally and firmware releases BLE via
            # its host-lease timeout without a serial write/close race.
            if hasattr(self, 'current_controllers'):
                for vc in self.current_controllers:
                    if vc is not None:
                        vc.running = False
                        vc.reset_inputs()
                        for c in vc.controllers:
                            c.interp_running = False
                            c.suspended = True
                            c._is_suspending = True
                            c._interp_wake_event.set()
                            c._release_standard_mouse_buttons()
                        vc.force_close()
            # VMouse devices represent live physical connections; do not leave
            # their handles or latched buttons alive across system sleep.
            raw_input_mouse.shutdown()
            
            # CRITICAL: Reset the ViGEm bus singleton to release the driver handle entirely
            from virtual_controller import reset_vigem_bus
            reset_vigem_bus()

            # Preserve the 2.1 settling interval for OS driver handle cleanup.
            time.sleep(1.0)
            
            self.quit_event.set()
            self._is_restarting_discovery = False
            logger.info(f"[{current_time}] Suspend preparation complete. quit_event set.")
        
        elif wparam in [win32con.PBT_APMRESUMESUSPEND, 0x0012]: # PBT_APMRESUMESUSPEND or PBT_APMRESUMEAUTOMATIC
            event_name = "PBT_APMRESUMESUSPEND" if wparam == win32con.PBT_APMRESUMESUSPEND else "PBT_APMRESUMEAUTOMATIC"
            logger.info(f"[{current_time}] System Resume detected ({event_name}).")
            
            # Reset suspension state immediately
            set_suspending(False)
            self.quit_event.clear()
            
            # CRITICAL: Force immediate cleanup of any potentially stale handles that survived
            # This also re-initializes the ViGEm bus singleton via its internal call.
            emergency_cleanup()
            
            # Force UI to clear old/stale controller displays immediately
            self.root.after(0, lambda: self.update([]))
            
            logger.info(f"[{current_time}] quit_event cleared. UI cleared. Preparing to restart discovery...")
            
            if getattr(self, '_is_restarting_discovery', False):
                logger.info("Restart already in progress. Skipping...")
                return
            self._is_restarting_discovery = True

            def restart():
                try:
                    # Longer delay to ensure Bluetooth radio and driver handles are stable
                    # 7 seconds is safer for some slower BT adapters on wake
                    time.sleep(7.0)
                    
                    if not getattr(self, '_is_restarting_discovery', False): return
                    
                    # Double-check we didn't suspend again during the sleep
                    from discoverer import _IS_SUSPENDING
                    if _IS_SUSPENDING:
                        logger.info("System is suspending again. Aborting restart.")
                        self._is_restarting_discovery = False
                        return
                        
                    logger.info("Restarting discovery loop...")
                    self.start_discoverer_thread()
                except Exception as e:
                    logger.error(f"Restart failed: {e}")
                finally:
                    self._is_restarting_discovery = False

            threading.Thread(target=restart, daemon=True).start()

    def start_battery_refresh_timer(self):
        if not getattr(self, 'is_quitting', False):
            if hasattr(self, 'current_controllers') and self.current_controllers:
                try:
                    self.update(self.current_controllers)
                except Exception as e:
                    logger.debug(f"Failed to refresh battery indicators: {e}")
            self.root.after(300000, self.start_battery_refresh_timer) # 5 minutes

    def start_esp32s3_refresh_timer(self):
        if not getattr(self, 'is_quitting', False):
            import power_saving
            if not power_saving.is_full():
                self.refresh_esp32s3_status_async()
                self.refresh_wired_pro2_status_async()
            self.root.after(5000, self.start_esp32s3_refresh_timer)

    def refresh_wired_pro2_status_async(self):
        """Poll for a wired controller, then update the HidHide button.

        WinUSB is not checked or managed by the GUI: the USB transport selects it
        automatically when available and falls back to HID otherwise. When a pad is
        present and HidHide is absent, prompt to install HidHide once per session."""
        if getattr(self, '_wired_pro2_refresh_running', False) or getattr(self, 'is_quitting', False):
            return
        self._wired_pro2_refresh_running = True

        def worker():
            wired_pids = set()
            detected = False
            for vc in getattr(self, "current_controllers", []) or []:
                if vc is None:
                    continue
                for controller in getattr(vc, "controllers", []) or []:
                    if controller is None:
                        continue
                    is_usb_hid = controller.__class__.__name__ == "USBHidController"
                    if is_usb_hid or getattr(controller, "_hidhide_instance_id", None):
                        detected = True
                    if is_usb_hid:
                        wired_pids.add(getattr(controller, "usb_product_id", 0x2069))
            hh_installed = False
            if detected:
                state = hidhide_service_state()
                # Undetermined keeps the last known answer instead of flickering
                # the button to "Install HidHide" on a transient read failure.
                hh_installed = (self._hidhide_installed_cached if state is None
                                else state)

            def apply():
                self._wired_pro2_refresh_running = False
                self.wired_pro2_detected = detected
                self.wired_controller_pids = sorted(wired_pids)
                self._hidhide_installed_cached = hh_installed
                self.update_driver_buttons_visibility()

                # Auto-prompt HidHide install on first detection while it's absent.
                if (detected and not hh_installed
                        and not getattr(CONFIG, 'hidhide_install_prompt_suppressed', False)
                        and not getattr(self, '_wired_pro2_prompt_shown', False)):
                    self._wired_pro2_prompt_shown = True
                    if self.ask_hidhide_auto_install():
                        self.run_hidhide_install(prompt_restart=True)

                if not detected:
                    # Allow the prompt again next time a pad is (re)connected.
                    self._wired_pro2_prompt_shown = False

            try:
                self.root.after(0, apply)
            except Exception:
                self._wired_pro2_refresh_running = False

        self._run_poll_worker(worker)

    def start_detection_and_discovery(self):
        if getattr(self, '_startup_detection_done', False) or getattr(self, 'is_quitting', False):
            return
        self._startup_detection_done = True

        def start_driver_check_and_discovery(startup_bridge_context=None):
            try:
                self.check_driver_installation()
                keyboard_output.initialize()
                self.root.after(0, self.refresh_profile_switching_combo_trigger_ui)
            except Exception as e:
                logger.debug(f"Startup driver check failed: {e}")
            self.start_discoverer_thread(startup_bridge_context)

        def worker():
            status = None
            detected = False
            try:
                from usb_serial_bridge import detect_bridge
                status = detect_bridge()
                detected = bool(status and status.board_present)
            except Exception as e:
                logger.debug(f"Startup ESP32-S3 detection failed: {e}")

            def apply_status():
                if getattr(self, 'is_quitting', False):
                    return
                self.esp32s3_bridge_status = status
                self.esp32s3_detected = detected
                self._esp32s3_was_detected = detected
                self._esp32s3_current_seen = bool(status and getattr(status, "bridge_ready", False))
                self.update_driver_buttons_visibility()

                def after_auto_update(ok):
                    if ok:
                        self.root.after(1000, lambda: self.wait_for_current_esp32s3_then(start_driver_check_and_discovery))
                    else:
                        self.root.after(0, start_driver_check_and_discovery)

                if self.maybe_auto_update_esp32s3_firmware(status, on_complete=after_auto_update):
                    return
                bridge_context = None
                if (status
                        and getattr(status, "bridge_ready", False)
                        and getattr(status, "firmware_current", False)
                        and getattr(status, "serial_port", None)):
                    bridge_context = {
                        "status": status,
                        "observed_mono": time.monotonic(),
                    }
                start_driver_check_and_discovery(bridge_context)

            try:
                self.root.after(0, apply_status)
            except RuntimeError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def start(self):
        self.is_quitting = False
        def callback(vcs):
            if not getattr(self, 'is_quitting', False):
                try:
                    self.message_queue.put(vcs)
                    self.root.event_generate(CONTROLLER_UPDATED_EVENT)
                except Exception as e:
                    logger.debug(f"Ignored Tkinter event generation error: {e}")
        self.discoverer_callback = callback
        self.root.bind(CONTROLLER_UPDATED_EVENT, lambda e: self.update(self.message_queue.get()))
        
        self.power_listener.start()
        try:
            self.wired_device_listener.start()
            self.root.after(250, self.poll_wired_device_events)
        except Exception as e:
            logger.debug("Failed to start wired device listener: %s", e)
        
        if CONFIG.start_minimized:
            self.hide_to_tray()
        else:
            # Reveal the window only once its content is painted: deiconify while fully
            # transparent, pre-render every tab (so neither the first show nor the first
            # tab switch flashes a white background), then fade it in opaque.
            try:
                self.root.attributes("-alpha", 0.0)
            except Exception:
                pass
            self.root.deiconify()
            self.root.update_idletasks()
            try:
                self.root.attributes("-alpha", 1.0)
            except Exception:
                pass

        # Startup probing is non-blocking.  Settings tabs are built only when the
        # user selects them; cycling through them after the window is visible
        # causes a noticeable full-window flash.
        self.root.after(0, self.start_detection_and_discovery)
            
        # Start battery refresh timer (5 minutes)
        self.root.after(300000, self.start_battery_refresh_timer)
        self.root.after(5000, self.start_esp32s3_refresh_timer)
        self.root.after(1000, self.poll_assigned_app_focus)
            
        self.root.protocol("WM_DELETE_WINDOW", self.on_quit); self.root.mainloop()

if __name__ == "__main__":
    # NOTE: --show-kofi is dispatched at the top of this file, before the heavy
    # imports, so the popup child never loads the controller stack.

    if "--dualsense-server" in sys.argv:
        idx = sys.argv.index("--dualsense-server")
        try:
            from dualsense_server_process import main as _dualsense_server_main
            _dualsense_server_main(sys.argv[idx + 1:])
        except Exception:
            try:
                import traceback
                _log_dir = os.path.join(
                    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                    "Switch 2 Connect",
                )
                os.makedirs(_log_dir, exist_ok=True)
                with open(os.path.join(_log_dir, "dualsense_server.log"), "a", encoding="utf-8") as _f:
                    _f.write("DualSense server child crashed:\n")
                    _f.write(traceback.format_exc())
                    _f.write("\n")
            except Exception:
                pass
            sys.exit(1)
        sys.exit(0)
        
    disable_power_throttling()
    win = ControllerWindow()
    win.init_interface(); win.start()
