"""Battery level: read what the controllers really say, show it, and pass it on to other software.

Sources and numbers: docs/battery.md. In short
  report 0x05             voltage in mV at 0x1F, charger state at 0x21; no level
                          bit 5 cable, bit 2 current flowing: 0 on battery, 0x34 charging, 0x20 charger finished;
                          a full pad left on the cable alternates between 0 and 0x24 about three times a second
  reports 0x07 to 0x0A    power byte at 1: bit 0 external power, bit 1 charging, bits 2-5 level 0 to 9
The voltage is on a scale of its own (about 3.68 V when full and off the charger), so 3.25 V, up to which the old icon stayed "high",
is already below 20 %.

The two ends matter most, so the controller's own level decides there: over Bluetooth it is read now and then
while the pad lies still (Asker), and 100 is shown only when the charger or that level confirms it.

install(gui) changes the running program only; the files in app/ stay as they are.
"""
import asyncio
import collections
import functools
import logging
import math
import struct
import time

log = logging.getLogger("battery")
clock = time.perf_counter

# (mV, percent), linear in between.
# Pro Controller 2 and GameCube: both ends measured, the shape between them is estimated (Doppelpad project).
CURVE = ((2950, 0), (3191, 8), (3258, 20), (3297, 30), (3335, 40), (3374, 50), (3422, 60), (3479, 70), (3547, 80),
         (3624, 90), (3665, 100))
# Joy-Con 2: share of the play time left, from a full discharge of a left and a right one (joycon2android project).
JOYCON = ((2390, 0), (2804, 1), (2921, 2), (2997, 3), (3050, 4), (3090, 5), (3116, 6), (3127, 8), (3132, 10), (3135, 12),
          (3152, 15), (3178, 20), (3196, 25), (3212, 30), (3242, 40), (3279, 50), (3345, 60), (3423, 70), (3503, 80),
          (3592, 90), (3685, 100))
TOP = 8                 # the level of a full pad off the charger, which the console shows as full; 9 is rare
CHARGED = 0x20
SMOOTH = 10.0           # seconds; rumble and radio pull the voltage down for a moment
EVERY = .25             # seconds between two looks at the voltage
STEP = 5                # percent
LOW = 20                # percent; the icon turns red
NOTE = 300.0            # seconds; an unchanged reading is still logged this often
FULL = 90               # percent; "charger finished" stays set for hours while the battery drains, so it needs this too
KEEP = 88               # percent by voltage; a confirmed full pad stays at 100 down to here
# what the controller's own level allows; 0 and 1 are low (red), 8 and 9 full
BANDS = ((0, 5), (5, 15), (25, 35), (35, 45), (45, 55), (55, 70), (70, 80), (80, 90), (90, 95), (90, 95))
WARN = 20               # percent; below this a warning appears once, for SHOWN ms; charging or 25 % arms it again
SHOWN, LOOK = 3000, 2000        # ms
FADE, FADES, FRAME = .8, 12, 33  # below WARN the red part fades out and in: seconds for both, steps one way, ms
SURE = 10.0             # seconds a low voltage must last while the controller's own level is not known
PULSE = 2.0             # seconds in which the charger must stop twice to count as only keeping a full pad full
MARK = 36               # unused, always 0 in report 0x05: carries 0x80 | level of a translated report 0x09

State = collections.namedtuple("State", "percent charging full mv")


def _line(points, x):
    if x <= points[0][0]:
        return float(points[0][1])
    for (a, u), (b, v) in zip(points, points[1:]):
        if x <= b:
            return u + (v - u) * (x - a) / (b - a)
    return float(points[-1][1])


def percent_of(mv, curve=CURVE):
    return _line(curve, mv)


def voltage_of(percent):
    return int(round(_line([(p, v) for v, p in CURVE], percent)))


def _state(percent, charging, full, mv):
    if full:
        percent = 100
    elif charging:
        percent = min(percent, 100 - STEP)      # full only when the charger says so
    return State(percent, charging, full, mv)


class Gauge:
    """One controller. feed() returns its State, or None while nothing usable has come in."""

    def __init__(self, curve=CURVE):
        self.curve = curve
        self.mv = self.shown = self.state = self.charge = None
        self.last = self.logged = 0.0
        self.stops, self.topping = (), False
        self.own, self.offset = None, 0.0       # the controller's own level, and what it corrects
        self.full = self.early = False          # confirmed full; taken off the charger before it was full

    def _power(self, charge, now):
        if self.charge and not charge:
            self.stops = self.stops[-1:] + (now,)
        self.charge = charge
        self.topping = len(self.stops) == 2 and now - self.stops[0] < PULSE

    def _finish(self, percent, mv):
        done = self.topping or self.charge == CHARGED
        self.state = _state(percent, bool(self.charge) and not done, done and percent >= FULL, mv)
        return self.state

    def voltage(self, mv, charge, now):
        if not 2500 <= mv <= 5000:
            return self.state
        was, topping = self.charge, self.topping
        self._power(charge, now)
        if was == charge and topping == self.topping and now - self.last < EVERY:
            return self.state
        # plugging in or out moves the voltage at once: start over
        before = self.state
        fresh = self.mv is None or was is None or bool(charge) != bool(was) and not self.topping
        self.mv = mv if fresh else self.mv + (mv - self.mv) * (1 - math.exp((self.last - now) / SMOOTH))
        self.last = now
        if fresh and was is not None:
            self.own, self.offset = None, 0.0
            self.full = not charge and before is not None and before.full
            self.early = not charge and not self.full
        p = self._percent()
        if fresh or self.shown is None or abs(p - self.shown) > STEP * .7:      # no flicker between two steps
            self.shown = int(STEP * round(p / STEP))
        return self._finish(self.shown, int(round(self.mv)))

    def _percent(self):
        p = percent_of(self.mv, self.curve)
        self.full = self.full and p >= KEEP
        self.early = self.early and p >= FULL
        if self.full:
            return 100.0
        return max(0.0, min(p + self.offset, 100.0 - STEP if self.early else 100.0))

    def confirm(self, level):
        """The controller's own level, on battery: the voltage only moves the display within what it allows."""
        if self.mv is None or self.charge or level > 9:
            return
        p, (low, high) = percent_of(self.mv, self.curve), BANDS[level]
        self.own, self.early, self.full = level, False, level >= TOP and p >= FULL
        self.offset = 0.0 if self.full else min(max(p, low), high) - p
        self.shown = int(STEP * round(self._percent() / STEP))
        self._finish(self.shown, int(round(self.mv)))

    def level(self, level, external, charging, now):
        if level <= 9:
            self._power(0x34 if charging else CHARGED if external else 0, now)
            p = int(STEP * round(min(level, TOP) * 100 / TOP / STEP))
            self.mv = None
            self._finish(p, voltage_of(p))
        return self.state


def _read(controller, raw, gamecube):
    g = controller.__dict__.get("_gauge")
    if g is None:
        pid = getattr(controller.controller_info, "product_id", 0)
        g = controller._gauge = Gauge(JOYCON if pid in (0x2066, 0x2067) else CURVE)
    if gamecube:
        if len(raw) > 11 and any(raw[5:11]):
            p = raw[1]
            return g.level(p >> 2 & 15, bool(p & 1), bool(p & 2), clock())
    elif getattr(controller, "is_m12", False):
        return None                             # this pad's voltage is a constant made up by the application
    elif len(raw) > MARK:
        if raw[MARK] & 0x80:
            return g.level(raw[MARK] & 15, raw[33] != 0, raw[33] not in (0, CHARGED), clock())
        return g.voltage(raw[31] | raw[32] << 8, raw[33], clock())
    return g.state


# ------------------------------------------------------------------ the controller's own level over Bluetooth

# The reports 0x07 to 0x09 carry it. The pad sends one kind of report at a time, so listening to one of these stops the
# input for about 0.1 to 0.15 s (measured by three other projects). Only done while the pad lies still. A plain read is
# no use: it returns the last such report, however old.
OWN = {0x2067: "cc1bbbb5-7354-4d32-a716-a81cb241a32a", 0x2066: "d5a9e01e-2ffc-4cca-b20c-8b67142bf442",
       0x2069: "7492866c-ec3e-4619-8258-32755ffcc0f8"}
FIRST, OFTEN, SELDOM = 8.0, 300.0, 900.0        # seconds after connecting or unplugging; near empty; otherwise
STILL = 5.0             # seconds without a button or stick
TURNING = 250           # raw gyroscope; about 15 degrees per second


class Asker:
    """Asks one controller for its own level when that disturbs nobody."""

    def __init__(self, controller, loop, uuid, resume):
        self.c, self.loop, self.uuid, self.resume = controller, loop, uuid, resume
        self.due, self.heard, self.busy, self.off = clock() + FIRST, 0.0, False, False

    def look(self, data, now):
        """with every input report"""
        self.heard, g = now, self.c._gauge
        if g.charge:
            self.due = now + FIRST
        if self.off or self.busy or now < self.due or g.mv is None or getattr(self.c, "is_m12", False):
            return
        if time.time() - self.c.last_input_time < STILL or max(map(abs, data.gyroscope)) > TURNING:
            return
        self.busy = True
        asyncio.run_coroutine_threadsafe(self.ask(), self.loop)

    async def ask(self):
        c, g, name = self.c, self.c._gauge, self.c.device.address
        client, got = c.client, self.loop.create_future()

        def heard(_, data):
            data = bytes(data[:12])
            if len(data) > 1 and any(data) and (data[1] >> 2 & 15) <= 9:
                self.loop.call_soon_threadsafe(lambda: got.done() or got.set_result(data[1]))
        try:
            await asyncio.wait_for(client.start_notify(self.uuid, heard), 2)
            try:
                power = await asyncio.wait_for(got, 1)
            finally:
                await asyncio.wait_for(client.stop_notify(self.uuid), 2)
            if not power & 3:
                g.confirm(power >> 2 & 15)
            log.info("%s: own level %d of 9, power bits %d, %.3f V", name, power >> 2 & 15, power & 3, (g.mv or 0) / 1000)
        except Exception as e:
            self.off = True                     # once is enough: the voltage goes on alone
            log.warning("%s: own level not available, going by the voltage only (%s %s)", name, type(e).__name__, e)
        try:
            await self.back(client)
        finally:
            self.due = clock() + (OFTEN if g.shown is not None and g.shown <= 35 else SELDOM)
            self.busy = False

    async def back(self, client):
        """The normal reports must go on; if they do not, subscribe to them again."""
        since = clock()
        for _ in range(2):
            for _ in range(20):
                await asyncio.sleep(.05)
                if self.heard > since or self.c.client is not client or not client.is_connected:
                    return
            self.off = True
            log.warning("%s: input did not come back after asking for the level, subscribing again", self.c.device.address)
            uuid, callback = self.resume
            for step in (lambda: client.stop_notify(uuid), lambda: client.start_notify(uuid, callback)):
                try:
                    await asyncio.wait_for(step(), 2)
                except Exception as e:
                    log.warning("%s: %s %s", self.c.device.address, type(e).__name__, e)


def of(controller):
    s = getattr(controller, "battery", None)
    return s if isinstance(s, State) else None


def lowest(controllers):
    """A merged pair is as empty as its emptier half."""
    return min(filter(None, map(of, controllers)), key=lambda s: s.percent, default=None)


def newly_low(slots, now):
    """[(player, controller)] that have to be warned about now"""
    r = []
    for vc in slots or ():
        for c in getattr(vc, "controllers", None) or ():
            s, g = of(c), getattr(c, "_gauge", None)
            if s is None:
                continue
            if s.charging or s.full or s.percent >= WARN + STEP:
                c._low_since, c._low_told = None, False
            elif s.percent < WARN and not getattr(c, "_low_told", False):
                if getattr(c, "_low_since", None) is None:
                    c._low_since = now
                if now - c._low_since >= SURE or getattr(g, "own", None) is not None or getattr(g, "mv", 0) is None:
                    c._low_told = True
                    r.append((vc.player_number, c))
            elif s.percent >= WARN:
                c._low_since = None
    return r


# ------------------------------------------------------------------ the forms other software expects

def ds4_byte(s):
    """Level 0-10 with bit 4 for the cable; 11 with the cable is full."""
    return 0x1B if s.full else min(s.percent // 10, 10) | (0x10 if s.charging else 0)


def ds5_level(s):
    """(level 0-10, 0 on battery / 1 charging / 2 full)"""
    return (10, 2) if s.full else (min(s.percent // 10, 10), int(s.charging))


def switch1_nibble(s):
    """0 empty, 2 critical, 4 low, 6 medium, 8 full; bit 0 charging"""
    p = s.percent
    return (8 if p > 75 else 6 if p > 50 else 4 if p > 25 else 2 if p > 5 else 0) | int(s.charging)


def switch2_bytes(s):
    """Bytes 0x20 to 0x23 of report 0x05 with its report ID: voltage, charger state"""
    return struct.pack("<HBx", s.mv, CHARGED if s.full else 0x34 if s.charging else 0)


def dsu_byte(s):
    p = s.percent
    return 0xEF if s.full else 0xEE if s.charging else 1 if p <= 10 else 2 if p <= 25 else 3 if p <= 60 else 4 if p <= 90 else 5


def _fill(vc, s):
    """Write the level into the report of the virtual pad. Xbox 360 (ViGEmBus) has no place for it."""
    if vc.mode == "PS4" and vc.driver_type == "ViGEmBus":
        r = vc.report_ex.Report
        r.bBatteryLvl, r.bBatteryLvlSpecial = s.percent * 255 // 100, ds4_byte(s)
        return
    r = getattr(vc.vg_controller, "report", None)
    if hasattr(r, "PowerPercent"):              # DualSense over USBIP
        r.PowerPercent, r.PowerState = ds5_level(s)
    elif hasattr(r, "BatteryPercent"):          # DualSense over WinUHid
        r.BatteryPercent, r.BatteryState = ds5_level(s)
    elif hasattr(r, "BatteryLevelSpecial"):     # DualShock 4 over WinUHid
        r.BatteryLevel, r.BatteryLevelSpecial = s.percent * 255 // 100, ds4_byte(s)
    elif hasattr(r, "BatteryLevel"):            # Xbox One over WinUHid
        r.BatteryLevel = s.percent * 255 // 100


# ------------------------------------------------------------------ putting it into the program

def _wrap(owner, name):
    def put(make):
        old = getattr(owner, name)
        setattr(owner, name, functools.wraps(old)(make(old)))
    return put


def keep_log(path):
    """The readings in a file of their own: the general log keeps warnings only. One full discharge gives a curve."""
    from logging.handlers import RotatingFileHandler
    h = RotatingFileHandler(path, maxBytes=2000000, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    return h


def install_core():
    """Reading and passing on; needs no window."""
    import cemuhook_udp
    import controller as ct
    import usb_hid_controller as usb
    import usbip_server
    import virtual_controller as vm

    def update(self, voltage):
        data = self.last_input_data
        gamecube = getattr(self.controller_info, "product_id", 0) == ct.NSO_GAMECUBE_CONTROLLER_PID
        before = of(self)
        s = self.battery = _read(self, data.raw_data, gamecube)
        asker = self.__dict__.get("_asker")
        if asker is not None:
            asker.look(data, clock())
        data.battery = s
        if s is None:
            return plain(self, voltage)
        self.battery_voltage = s.mv / 1000
        g, now = self._gauge, clock()
        same = before is not None and s[:3] == before[:3]
        if same and now - g.logged < NOTE:
            return False
        g.logged = now
        log.info("%s: %d %%%s, %.3f V, charger 0x%02x", self.device.address, s.percent,
                 " full" if s.full else " charging" if s.charging else "", s.mv / 1000, g.charge or 0)
        if same:
            return False
        self.battery_display_state = s[:3]
        if self.battery_state_callback is not None:
            try:
                self.battery_state_callback(self, self.battery_display_state)
            except Exception:
                log.debug("battery display not refreshed", exc_info=True)
        return True
    plain = ct.Controller._update_battery_voltage
    ct.Controller._update_battery_voltage = update

    @_wrap(ct.Controller, "enable_input_notify_callback")
    def subscribe(old):
        async def run(self, *a, **k):
            self._asker = None
            uuid = OWN.get(self.controller_info.product_id)
            if uuid is None or getattr(self, "is_wired_usb", False) or getattr(self, "is_esp32s3_bridge", False):
                return await old(self, *a, **k)
            client, resume = self.client, []
            real = client.start_notify

            def start(what, callback, *b, **n):
                if what == ct.INPUT_REPORT_UUID:
                    resume[:] = what, callback
                return real(what, callback, *b, **n)
            try:
                client.start_notify = start     # only to learn the callback of the normal reports
            except AttributeError:
                return await old(self, *a, **k)
            try:
                r = await old(self, *a, **k)
            finally:
                del client.start_notify
            services = getattr(client, "services", None)
            if resume and not getattr(self, "is_m12", False) and services and services.get_characteristic(uuid):
                self._asker = Asker(self, asyncio.get_running_loop(), uuid, tuple(resume))
            return r
        return run

    @_wrap(usb, "_translate_pro2_usb_report")
    def pro2(old):
        def translate(data):
            body = old(data)
            if body is not None and data[0] == usb.REPORT_ID_PRO2 and (data[2] >> 2 & 15) <= 9:
                body = bytearray(body)
                body[33] = 0x34 if data[2] & 2 else CHARGED if data[2] & 1 else 0
                body[MARK] = 0x80 | data[2] >> 2 & 15
                body = bytes(body)
            return body
        return translate

    @_wrap(usb, "_gc_translate_common_report")
    def gamecube(old):
        def translate(data):
            body = old(data)
            mv = data[32] | data[33] << 8 if body is not None else 0
            if 2500 <= mv <= 5000:
                body, c = bytearray(body), data[34]
                level = round(percent_of(mv) * TOP / 100)
                body[1] = (c != 0) | (c not in (0, CHARGED)) << 1 | level << 2
                body = bytes(body)
            return body
        return translate

    V = vm.VirtualController

    @_wrap(V, "_run_input_submit")
    def submit(old):
        def run(self, *a, **k):
            s = lowest(self.controllers)
            if s is None:
                return old(self, *a, **k)
            with self.state_lock:               # re-entrant; the report must not be replaced in between
                if self.vg_controller is not None:
                    _fill(self, s)
                return old(self, *a, **k)
        return run

    @_wrap(V, "_build_switch1_report")
    def switch1(old):
        def build(self, inputData, buttons, controller, device_type):
            state, s = old(self, inputData, buttons, controller, device_type), of(controller)
            if s is not None:
                state[2] = switch1_nibble(s) << 4 | state[2] & 15
            return state
        return build

    @_wrap(usbip_server.USBIPJoyConServer, "_build_subcommand_reply")
    def reply(old):
        def build(self, *a, **k):
            r = bytearray(old(self, *a, **k))
            r[2] = self.last_state[2]           # the same battery as in the input reports
            return bytes(r)
        return build

    @_wrap(V, "update_as_switch2_pro")
    def switch2(old):
        def send(self, *a, **k):
            server = getattr(self, "usbip_server", None)
            if server:
                server.battery = lowest(self.controllers)
            return old(self, *a, **k)
        return send

    @_wrap(usbip_server.USBIPServer, "update_state")
    def state(old):
        def put(self, state_bytes):
            s = getattr(self, "battery", None)
            if s is not None and state_bytes[0] == 5:
                state_bytes = bytearray(state_bytes)
                state_bytes[32:36] = switch2_bytes(s)       # the application puts a second time stamp here
            return old(self, state_bytes)
        return put

    @_wrap(cemuhook_udp.CemuHookUDPServer, "report_controller_data")
    def dsu(old):
        def report(self, model, mac_address, battery_level, input_data, *a, **k):
            s = of(input_data)
            return old(self, model, mac_address, battery_level if s is None else dsu_byte(s), input_data, *a, **k)
        return report


GROW = 1.3              # larger than the original picture, so that the number inside can be read
_bold = []


def _number(text, height):
    """(outline with its top left corner at 0,0, width) of digits this high"""
    import os
    from PySide6.QtGui import QFont, QPainterPath, QRawFont, QTransform
    from tkqt import switch2 as S
    if not _bold:
        _bold.append(QRawFont(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeuib.ttf"), S._EM,
                              QFont.HintingPreference.PreferNoHinting))
    f, path, x = _bold[0], QPainterPath(), 0.0
    for c in text:
        if f.isValid():
            n = f.glyphIndexesForString(c)
            glyph, step = f.pathForGlyph(n[0]), f.advancesForGlyphIndexes(n)[0].x()
        else:
            glyph, step = S._glyph(c)
        path.addPath(glyph.translated(x, 0))
        x += step
    r = path.boundingRect()
    k = height / r.height()
    return QTransform.fromScale(k, k).map(path.translated(-r.x(), -r.y())), r.width() * k


def _icon(p, w, h, arg):
    """A battery filled to its level with the number inside, and a bolt beside the number on the cable."""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QPainterPath, QPolygonF
    from tkqt import switch2 as S
    percent, power, step = arg                  # step: 0 plain, up to FADES faded out
    t, nub = max(1.4, h * .075), w * .055
    bw = w - nub - 1
    S.rrect(p, 0, 0, bw, h, h * .28, None, S.SHELL, t)
    S.rrect(p, w - nub, h * .32, nub, h * .36, nub * .45, S.SHELL)
    m = t + max(1.0, h * .05)
    # the number has one colour, readable on the filled and on the empty part
    low = percent <= LOW and not power
    colour = (0xFF8078 if low else 0x86E06C) if S.light else (0xC9332B if low else 0x2B8A34)
    part = max(percent, 10) if percent < WARN and not power else percent       # something red is left to blink at 0
    level = QRectF(m, m, (bw - 2 * m) * part / 100, h - 2 * m)
    inside = QPainterPath()
    inside.addRoundedRect(QRectF(m, m, bw - 2 * m, h - 2 * m), h * .16, h * .16)
    p.save()
    p.setClipRect(level)
    p.setOpacity(1 - step / FADES)
    p.fillPath(inside, S.qc(colour))
    p.restore()
    high = h * .48
    number, wide = _number(str(percent), high)
    a = high * .56                              # half the height of the bolt
    gap, bolt = (h * .07, a * 1.1) if power else (0, 0)
    x, y = (bw - wide - gap - bolt) / 2, (h - high) / 2
    ink = QPainterPath()
    ink.setFillRule(Qt.WindingFill)
    ink.addPath(number.translated(x + bolt + gap, y))
    if power:
        c = QPointF(x + bolt / 2, h / 2)
        ink.addPolygon(QPolygonF([QPointF(c.x() + u * a * .85, c.y() + v * a) for u, v in
                                  ((.25, -1), (-.65, .15), (-.05, .15), (-.25, 1), (.65, -.15), (.05, -.15), (.25, -1))]))
    p.fillPath(ink, S.qc(0x141414 if S.light else 0xFFFFFF))


def install(gui):
    import weakref
    from tkqt import switch2 as S
    install_core()
    B, tk = gui.PlayerInfoBlock, gui.tk
    made = {}

    def picture(w, h, s, step=0):
        key = round(w), round(h), s.percent, s.charging or s.full, step
        if key not in made:
            name = "battery_%d_%d_%d" % key[2:]
            S.ICONS[name] = (_icon, key[2:])
            photo = tk.PhotoImage(width=key[0], height=key[1])
            photo.battery, photo.step = key[2:4], step
            S._paint_icon(photo, name)
            S._pictures.append((weakref.ref(photo), name))      # painted again when the theme changes
            made[key] = photo
        return made[key]

    blinking = {}                               # label: arguments of its picture
    timer = [None]

    def blink(root):
        """One timer for all, and only while something blinks. Hidden or minimised: nothing is drawn."""
        timer[0] = None
        for label in [k for k in blinking if not k.winfo_exists() or not k.winfo_manager()]:
            del blinking[label]
        if not blinking:
            return
        seen = root.winfo_viewable() and root.state() != "iconic"
        if seen:
            step = round(FADES * (1 - math.cos(clock() / FADE * 2 * math.pi)) / 2)
            for label, arg in blinking.items():
                photo = picture(*arg, step)
                if str(label.cget("image")) != str(photo):
                    label.config(image=photo)
        timer[0] = root.after(FRAME if seen else 500, lambda: blink(root))

    @_wrap(B, "_set_battery_image")
    def show(old):
        def put(self, label, controller):
            s = of(controller)
            low = s is not None and s.percent < WARN and not (s.charging or s.full)
            if not low:
                blinking.pop(label, None)
            if s is None:
                old(self, label, controller)
            else:
                size = self.battery_h.pix.size()
                arg = size.width() * GROW, size.height() * GROW, s
                if low:
                    going, blinking[label] = blinking.get(label), arg
                    if going is not None and going[2].percent == s.percent:
                        return                  # already blinking: keep its rhythm
                label.config(image=picture(*arg))
                if low and timer[0] is None:
                    blink(label.winfo_toplevel())
        return put

    names = __import__("controller").CONTROLER_NAMES
    W = gui.ControllerWindow

    def warn(self, low):
        """A notice at the lower right, above the others. It never takes the focus."""
        import notices as N
        close_warning(self)
        f = gui.scaling_factor
        d = self.battery_warning = N.card()
        d.title("Low Battery")
        N.heading(d, "Low Battery")
        tk.Frame(d.body, bg=N.PANEL, width=N.u(385), height=N.u(6)).pack()
        for player, c in low:
            row = tk.Frame(d.body, bg=N.PANEL)
            row.pack(anchor="w", fill="x", padx=N.u(22), pady=N.u(4))
            tk.Label(row, image=picture(56 * f, 28 * f, of(c)), bg=N.PANEL).pack(side="left", padx=(0, N.u(14)))
            N.label(row, "Player %d:  %s" % (player, names.get(c.controller_info.product_id, "Controller")), 11, True).pack(
                side="left")
        N.label(d.body, "Please charge the controller soon.", 10.5, fg=N.DIM).pack(
            anchor="w", padx=N.u(22), pady=(N.u(6), N.u(15)))
        N.show("battery", d)
        d.timer = self.root.after(SHOWN, lambda: close_warning(self))
        log.info("warning shown: %s", ", ".join("player %d %d %%" % (p, of(c).percent) for p, c in low))

    def close_warning(self):
        d, self.battery_warning = getattr(self, "battery_warning", None), None
        if d is not None:
            import notices as N
            self.root.after_cancel(d.timer)
            N.dismiss(d)

    def watch(self):
        if getattr(self, "is_quitting", False):
            return
        try:
            low = newly_low(getattr(self, "current_controllers", None), clock())
            if low:
                warn(self, low)
        except Exception:
            log.warning("low battery warning failed", exc_info=True)
        self.root.after(LOOK, lambda: watch(self))

    @_wrap(W, "init_interface")
    def begin(old):
        def run(self, *a, **k):
            r = old(self, *a, **k)
            self.root.after(LOOK, lambda: watch(self))
            return r
        return run
