"""Find the ESP32-S3 while the window is still being built, and never show Bluetooth for a board that is plugged in.

The original start waits for the window, lists every Windows device (about 1.1 s), asks the board once, and uses
Bluetooth when that one answer is missing; the board then only appears with the next status check, 5 s later.
install(gui) keeps the original start and its order, but
  - looks at the serial ports first (some ms) and lists all Windows devices only when no bridge answered there,
  - asks at once, beside the building of the window, and like the original only once,
  - shows "ESP32-S3 | Initializing" from the first picture on while such a board is plugged in,
  - reads the driver state beside it and creates the virtual keyboard afterwards, on the worker of ui_first.py.
Only for the mode with controllers: it opens the serial port of the board.
"""
import logging
import threading
import time

log = logging.getLogger("bridge_start")
STATUS = dict(USBIP="get_usbip_status", ViGEmBus="get_vigembus_status", WinUHid="get_winuhid_status")


def install(gui):
    import usb_serial_bridge as U
    CONFIG, W = gui.CONFIG, gui.ControllerWindow
    first = gui._ui_first
    kb, work = gui.keyboard_output, first["work"]
    local = threading.local()

    # -- the port list, with or without the slow list of all Windows devices
    class Win32com:
        """win32com as usb_serial_bridge sees it"""
        def __init__(self, real):
            self._r = real

        @property
        def client(self):
            if getattr(local, "quick", False):
                raise LookupError("serial ports only")
            return self._r.client
    U.win32com = Win32com(U.win32com)
    detect = U.detect_bridge

    def quickly(fn):
        local.quick = True
        try:
            return fn()
        finally:
            local.quick = False

    def known(port):
        """the board that answered in an earlier session"""
        return bool(port.device_id) and port.device_id.upper() == str(getattr(CONFIG, "esp32_serial_device_id", "") or "").upper()

    # -- one search looks at the ports twice (quick list, then all devices) but asks each port only once
    status = U.get_serial_status

    def get_serial_status(port):
        asked = getattr(local, "asked", None)
        if asked is None or port is None:
            return status(port)
        if port.port not in asked:
            asked[port.port] = status(port)
        return asked[port.port]
    U.get_serial_status = get_serial_status

    # -- the first question
    begun, found = {"board": False, "used": False, "t": time.monotonic()}, []
    done = threading.Event()

    def ask():
        try:
            ports = quickly(U.scan_serial_ports)
            begun["board"] = any(known(p) or p.confidence >= 85 for p in ports)
            found.append(detect_bridge())
        except Exception:
            log.exception("looking for the ESP32-S3 failed")
        finally:
            done.set()

    def detect_bridge(preferred_port=None, allow_unverified=False):
        local.asked = {}
        try:
            if not allow_unverified:
                s = quickly(lambda: detect(preferred_port))
                if s.firmware_installed:
                    return s
            return detect(preferred_port, allow_unverified)
        finally:
            local.asked = None

    def first_detect(preferred_port=None, allow_unverified=False):
        """the original start asks first: it gets the answer that is already on its way"""
        if begun["used"] or preferred_port or allow_unverified:
            return detect_bridge(preferred_port, allow_unverified)
        begun["used"] = True
        done.wait()
        return found[0] if found else detect_bridge()
    U.detect_bridge = first_detect

    # -- the status line
    header = W.update_header_status

    def update_header_status(self):
        if (begun["board"] and getattr(self, "esp32s3_bridge_status", None) is None and hasattr(self, "header_label")
                and time.monotonic() - begun["t"] < 20):
            self.header_label.config(text="Connecting Via: ESP32-S3  |  Status: Initializing", fg="#888888")
            return
        header(self)
    W.update_header_status = update_header_status

    # -- the driver check of the start uses what was read a moment ago, if the driver is there
    ready = {}
    name = STATUS.get(getattr(CONFIG, "driver_type", ""), "get_winuhid_status")
    check = W.check_driver_installation

    def check_driver_installation(self, *a, **k):
        W.check_driver_installation = check          # only the first time
        real, s = getattr(gui, name), ready.pop("status", None)
        if s is None or not s.installed:
            return check(self, *a, **k)

        def status(*b, **c):
            setattr(gui, name, real)                 # one answer; every later question is a real check
            return s
        setattr(gui, name, status)
        try:
            return check(self, *a, **k)
        finally:
            setattr(gui, name, real)
    W.check_driver_installation = check_driver_installation

    def read_status():
        ready["status"] = getattr(gui, name)()

    # -- the virtual keyboard of the start: controllers need not wait for it
    def initialize():
        del kb.__dict__["initialize"]                # only the first time
        kb.__dict__["_pending"] = True

        def job():
            try:
                kb.initialize()
            finally:
                kb.__dict__["_pending"] = work.has("keyboard")
            w = gui._bridge_window
            if not getattr(w, "is_quitting", False):
                w.root.after(0, w.refresh_profile_switching_combo_trigger_ui)
        work.post("keyboard", job)
        return kb.expected()
    kb.__dict__["initialize"] = initialize
    start = W.start_detection_and_discovery

    def start_detection_and_discovery(self):
        gui._bridge_window = self
        return start(self)
    W.start_detection_and_discovery = start_detection_and_discovery

    threading.Thread(target=ask, name="bridge-first", daemon=True).start()
    threading.Thread(target=read_status, name="driver-first", daemon=True).start()
