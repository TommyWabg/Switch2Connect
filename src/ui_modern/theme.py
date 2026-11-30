"""UI-only preferences and system accent."""
import sys
from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor
from qfluentwidgets import Theme, getFont, setFontFamilies, setTheme, setThemeColor

DEFAULT_ACCENT = "#0067C0"


def _usable_accent(hex_color):
    color = QColor(hex_color)
    if not color.isValid():
        return False
    # Avoid pure black, near-black, pure white, or washed-out neutral grays that
    # make Fluent primary buttons and indicators look monochrome or unreadable.
    return color.hsvSaturation() >= 30 and 40 <= color.value() <= 245


def _system_accent():
    if sys.platform != "win32":
        return DEFAULT_ACCENT
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\DWM") as key:
            value, _ = winreg.QueryValueEx(key, "AccentColor")
            r, g, b = value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF
            candidate = f"#{r:02x}{g:02x}{b:02x}"
            if _usable_accent(candidate):
                return candidate
    except OSError:
        pass
    import ctypes
    from ctypes import wintypes
    color, opaque = wintypes.DWORD(), wintypes.BOOL()
    try:
        ctypes.windll.dwmapi.DwmGetColorizationColor(ctypes.byref(color), ctypes.byref(opaque))
        candidate = f"#{color.value & 0xffffff:06x}"
        if _usable_accent(candidate):
            return candidate
    except OSError:
        pass
    return DEFAULT_ACCENT


def preferences():
    return QSettings("Switch2Connect", "ModernUI")

def apply_theme(name=None):
    name = name or preferences().value("theme", "System")
    setTheme({"System": Theme.AUTO, "Light": Theme.LIGHT, "Dark": Theme.DARK}.get(name, Theme.AUTO))

def initialize_theme(app):
    setFontFamilies(["Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei"])
    app.setFont(getFont(14))
    setThemeColor(_system_accent())
    apply_theme()


def current_ui_priority():
    """Capture the GUI thread's original Win32 priority (classic policy)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.GetThreadPriority.argtypes = [wintypes.HANDLE]
    value = int(kernel.GetThreadPriority(kernel.GetCurrentThread()))
    return None if value == 0x7fffffff else value


def set_ui_priority(value):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentThread.restype = wintypes.HANDLE
        kernel.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        kernel.SetThreadPriority(kernel.GetCurrentThread(), int(value))
