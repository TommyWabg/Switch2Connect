"""Joysticks Cal: a live picture of each stick, and progress that only counts while the picture is green.

Replaces the timing and the numbers of JoystickCalibrationWizard; gui.py stays unmodified and still opens,
cancels, calculates and saves the calibration.

Stage 1  five turns along the outer ring. The ring is green while the stick touches its edge, else red. It fills
         where the stick passes, degree by degree, and keeps that when the stick slips off or turns back. Once it is
         filled all round, one of the five marks round it lights up and the ring is empty again.
Stage 2  the centre point is green while the released stick rests, else red.

The picture follows the console's own "Calibrate Control Sticks" page: a thin circle, a cross that reaches a little
over it, a blue dot for the stick that becomes a plus while it rests, flat colours and regular letters.
"""
import ctypes
import math
import time
from collections import deque

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QConicalGradient, QPainter, QPainterPath, QPen, QPixmap

from tkqt import core, switch2, widgets
from tkqt.core import qc, rgb

EDGE, EDGE_OFF = .88, .85       # share of the way to the edge at which the ring turns green, and red again
LAPS = 5                        # turns to make
SLIP = 20                       # degrees the stick may skip off the edge without leaving a gap in the ring
SECTORS = 12                    # directions compared to find the real edge
HINT = .5                       # seconds without progress before a light runs along the ring to show the way
USUAL, WIDEST = 1200, 2048      # raw steps from centre to edge: without a stored calibration, and at most
SETTLE = .3                     # seconds of rest before the centre point turns green
NEAR = .35                      # a stick resting further out than this share of its way is being held
STEP = 15                       # ms between looks at the stick
GREEN, RED = (0x43CF7C, 0x1F9D5C), (0xF0565B, 0xD93A40)     # dark and light theme
BLUE = 0x22B8F0, 0x3467B5                                   # the console's dot


class Track:
    """What is known about one stick."""

    def __init__(self, item, cal, sample):
        self.item = item
        self.center = (2048, 2048)
        self.half = [[USUAL, USUAL], [USUAL, USUAL]]        # [x: below, above], [y: below, above]
        if cal is not None and getattr(cal, "valid", True):
            self.center = tuple(cal.center)
            for a in (0, 1):
                for k, v in ((0, cal.min[a]), (1, cal.max[a])):
                    self.half[a][k] = v if 0 < v <= WIDEST else USUAL
        self.known = [list(h) for h in self.half]           # the edge the present turn refers to
        self.points = deque(maxlen=20000)
        self.version = 0                                    # changes when the whole trace has to be drawn again
        self.good = False
        self.laps = 0
        self.covered = set()                                # degrees passed in this turn, counted from its start
        self.start = self.last = None                       # degrees: where this turn began, last angle at the edge
        self.run, self.first, self.way = None, True, -1     # stretch passed without a break; the last direction
        self.shown, self.gained = 0, time.perf_counter()
        self.turn, self.angle, self.this, self.before = 0.0, None, {}, None
        self.pos = self.place(sample)
        self.recent = deque()
        self.moved_at = time.perf_counter()

    def place(self, s):
        """Position with the edge at distance 1; up is positive."""
        d = (s[0] - self.center[0], s[1] - self.center[1])
        return tuple(v / self.half[a][v > 0] for a, v in enumerate(d))

    def _extents(self):
        lo, hi = self.item["observed_min"], self.item["observed_max"]
        return [[self.center[a] - lo[a], hi[a] - self.center[a]] for a in (0, 1)]

    def rotate(self, s):
        """Take one sample of stage 1."""
        for a, pair in enumerate(self._extents()):          # the stick goes further than known: a wider edge
            for k, v in enumerate(pair):
                if v > self.half[a][k]:
                    self.half[a][k] = v
                    self.version += 1
                    if v > self.known[a][k] * 1.1:
                        self.known = [list(h) for h in self.half]
                        self._again()
        self.pos = x, y = self.place(s)
        r = math.hypot(x, y)
        ang = math.atan2(y, x)
        sector = int((ang + math.pi) / (2 * math.pi) * SECTORS) % SECTORS
        self._turns(r, ang, sector)
        before, self.good = self.good, r >= (EDGE_OFF if self.good else EDGE)
        self._pass(ang, before)
        if not self.points or self.points[-1] != s:
            self.points.append(s)

    def _again(self):
        """The edge lies further out than thought: the present turn has to follow the new one."""
        self.start = self.last = self.run = None
        self.covered, self.first, self.shown = set(), True, 0

    def _pass(self, ang, before):
        """Mark the degrees the stick passes along the edge. In one go the turn is complete exactly when the stick is
        back at the angle where it began; a part left out can be made up at any time, in either direction."""
        if not self.good or self.laps == LAPS:
            return
        a = math.degrees(ang)
        if self.start is None:
            self.start = self.last = a
            self.run = [0.0, 0.0, 0.0]                      # lowest, highest and present place
            return
        d = (a - self.last + 180) % 360 - 180
        self.last = a
        if not before and abs(d) > SLIP or abs(d) > 150:    # back at the edge somewhere else: what lies between is open
            at = (a - self.start) % 360
            self.run, self.first = [at, at, at], False
            return
        lo, hi, at = self.run
        at += d
        self.run = lo, hi, at = [min(lo, at), max(hi, at), at]
        if abs(d) > .2:
            self.way = 1 if d > 0 else -1
        # The first stretch counts whole degrees only, so 359.9 is no turn. Later ones join on to what is there.
        up, down = (math.ceil, math.floor) if self.first else (math.floor, math.ceil)
        self.covered.update(k % 360 for k in range(up(lo), min(down(hi), up(lo) + 360)))
        if len(self.covered) == 360:
            self.laps += 1
            self.gained = time.perf_counter()
            if self.laps < LAPS:                # the next turn starts with an empty ring and without the old trace
                self._again()
                self.start = self.last = a
                self.run = [0.0, 0.0, 0.0]
                self.points.clear()
                self.version += 1
        elif len(self.covered) >= self.shown + 3:
            self.shown, self.gained = len(self.covered), time.perf_counter()

    def parts(self):
        """The covered stretches as (first degree, length), counted from the start of the turn."""
        out, end = [], None
        for k in sorted(self.covered):
            if k == end:
                out[-1][1] += 1
            else:
                out.append([k, 1])
            end = k + 1
        return out

    def _turns(self, r, ang, sector):
        """A stored calibration can lie further out than this stick reaches; then the ring would never turn
        green. Two full turns along the same line are the real edge."""
        last, self.angle = self.angle, ang
        if r < .35 or last is None:
            self.turn, self.this, self.before = 0.0, {}, None
            return
        self.turn += (ang - last + math.pi) % (2 * math.pi) - math.pi
        self.this[sector] = max(r, self.this.get(sector, 0))
        if abs(self.turn) < 2 * math.pi:
            return
        now, before = self.this, self.before
        self.turn, self.this, self.before = 0.0, {}, now if len(now) >= SECTORS - 3 else None     # a short halt skips some
        if (before and self.before and min(now.values()) < EDGE
                and all(abs(now[k] - before[k]) <= .05 for k in now if k in before)):
            ext = self._extents()
            if min(min(e) for e in ext) >= 500:
                self.half, self.known = ext, [list(e) for e in ext]
                self._again()
                self.version += 1
                self.before = None

    def begin_release(self, s, now):
        self.good, self.moved_at = False, now
        self.item["anchor"] = s
        self.recent.clear()
        self.points.clear()
        self.version += 1

    def release(self, s, now, step, reach):
        """Take one sample of stage 2; the same limits for movement as in gui.py."""
        self.pos = self.place(s)
        if not self.points or self.points[-1] != s:
            self.points.append(s)
        self.recent.append((now, s))
        while len(self.recent) > 1 and now - self.recent[1][0] >= .05:
            self.recent.popleft()
        far = lambda b: abs(s[0] - b[0]) + abs(s[1] - b[1])
        if far(self.recent[0][1]) >= step or far(self.item["anchor"]) >= reach:
            self.moved_at, self.item["anchor"] = now, s
        self.good = now - self.moved_at >= SETTLE and self._near(s)

    def _near(self, s):
        lo, hi = self.item["observed_min"], self.item["observed_max"]
        return all(abs(s[a] - (lo[a] + hi[a]) / 2) <= NEAR * max(1, hi[a] - lo[a]) / 2 for a in (0, 1))

    def breaks(self):
        """Where covered and open parts of the ring meet, in degrees from the start of the turn."""
        ends = [k % 360 for a, n in self.parts() for k in (a, a + n)]
        return sorted(k for k in ends if ends.count(k) == 1)


class StickView(widgets.Frame):
    """Outer ring, centre point, trace and present position of one stick."""

    def __init__(self, master, track, size, **kw):
        self.track, self.stage, self.done = track, "rotate", False
        self._pix, self._drawn, self._still = None, None, (None, None)
        self._lights = {}
        super().__init__(master, width=size, height=size, **kw)

    def look(self):
        t = self.track
        return t.pos, t.good, len(t.points), t.version, self.stage, self.done, t.laps, len(t.covered), self._hint()

    def _hint(self):
        """Where the light that shows the way is now, in degrees from the top; None while turning."""
        t = time.perf_counter()
        if self.stage != "rotate" or self.done or t - self.track.gained < HINT:
            return None
        return int(t * 30) * 20 / 3 % 360           # 30 pictures a second are enough for it

    def refresh(self):
        k = self.look()
        if k != self._drawn:
            self._drawn = k
            self._damage()

    def _spot(self, pos, r):
        x, y = pos
        d = math.hypot(x, y)
        if d > 1:
            x, y = x / d, y / d
        return QPointF(self._w / 2 + x * r, self._h / 2 - y * r)

    def _trace(self, r):
        """The trace so far; only the new part is added to the stored picture."""
        t, key = self.track, (self.track.version, self._w, self._h, switch2.light)
        pts = t.points
        if self._pix is None or self._key_of != key or self._count > len(pts):
            self._pix = QPixmap(self._w, self._h)
            self._pix.fill(Qt.transparent)
            self._key_of, self._count = key, 0
        if self._count < len(pts):
            q = QPainter(self._pix)
            q.setRenderHint(QPainter.Antialiasing, True)
            q.setPen(QPen(qc(BLUE[_light()]), max(1.2, self._w / 130), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            new = [self._spot(t.place(pts[i]), r) for i in range(max(0, self._count - 1), len(pts))]
            q.drawPolyline(new)
            q.end()
            self._count = len(pts)
        return self._pix

    def _paint(self, p, x, y):
        t, w = self.track, self._w
        light = _light()
        back = rgb(self._o["background"])
        if _styled():
            back = switch2.M(back)
        ink = 0x101010 if light else 0xEDEDED
        thin = switch2.mix(back, ink, .42)          # the console's hairline
        faint = switch2.mix(back, ink, .20)
        blue, green = BLUE[light], GREEN[light]
        turning, resting = self.stage == "rotate", self.stage == "release"
        state = green if t.good or self.done else RED[light]
        tween = switch2.tween
        ring = tween(self, "ring", state if turning else thin, .12)
        mid = tween(self, "mid", state if resting else back, .12)
        big = tween(self, "big", 1.0 if resting else 0.0, .18, switch2.lerp)
        one = max(1.0, w / 170)
        c = QPointF(w / 2, w / 2)
        r, way = w * .385, w * .385 - one * 4.5     # the stick and its trace stay visible inside the circle

        def arc(radius, start, span, color, width, cap=Qt.RoundCap, q=None):    # degrees counterclockwise from the right
            q = q or p
            q.setPen(QPen(color if isinstance(color, QBrush) else qc(color), width, Qt.SolidLine, cap))
            q.drawArc(QRectF(c.x() - radius, c.y() - radius, 2 * radius, 2 * radius), round(start * 16), round(span * 16))

        p.save()
        p.translate(x, y)
        p.setRenderHint(QPainter.Antialiasing, True)
        strong = tween(self, "thin", .5 if turning and t.good else 1.0, .12, switch2.lerp)
        whole = 360 / LAPS - 10

        def still():
            """The circle, the cross and the marks of the other turns change rarely: they are drawn once and kept."""
            key = ring, round(strong, 3), turning, t.laps, w, light, back
            if self._still[0] != key:
                pix = QPixmap(w, w)
                pix.fill(Qt.transparent)
                q = QPainter(pix)
                q.setRenderHint(QPainter.Antialiasing, True)
                q.setPen(QPen(qc(faint), one))
                over = r + one * 6
                q.drawLine(QPointF(c.x() - over, c.y()), QPointF(c.x() + over, c.y()))
                q.drawLine(QPointF(c.x(), c.y() - over), QPointF(c.x(), c.y() + over))
                if turning:
                    for k in range(LAPS):
                        if k != t.laps:
                            arc(r + one * 11, 90 - k * 360 / LAPS - 5, -whole, green if k < t.laps else faint, one * 2.2, q=q)
                # green is half as strong, so the thick green line of this turn stands out; red stays at full strength
                q.setOpacity(strong)
                q.setPen(QPen(qc(ring), one * (1.6 if turning else 1)))
                q.drawEllipse(c, r, r)
                q.end()
                self._still = key, pix
            return self._still[1]

        p.drawPixmap(0, 0, still())
        trace = self._trace(way)
        p.setOpacity(.5)
        p.drawPixmap(0, 0, trace)
        p.setOpacity(1)
        p.setBrush(Qt.NoBrush)
        if turning:
            if self.done:
                arc(r, 0, 360, green, one * 4.5)
            elif t.start is not None:
                for k, n in t.parts():
                    arc(r, t.start + k, n, green, one * 4.5, cap=Qt.FlatCap)     # what is missing stays visible
                p.setPen(QPen(qc(ink), one * 2, Qt.SolidLine, Qt.RoundCap))
                for k in t.breaks():                # a small line across the ring at both ends of every gap
                    u = math.radians(t.start + k)
                    u, v = math.cos(u), -math.sin(u)
                    p.drawLine(QPointF(c.x() + u * (r - one * 5), c.y() + v * (r - one * 5)),
                               QPointF(c.x() + u * (r + one * 5), c.y() + v * (r + one * 5)))
            at = self._hint()
            if at is not None:                      # a light that fades out behind itself, the way the stick is going
                key = round(at * 3), t.way, w, light
                if key not in self._lights:         # 54 small pictures in each direction, drawn when first needed
                    tail = 64
                    first = 90 + at - tail if t.way > 0 else 90 - at
                    g = QConicalGradient(c, first)
                    for i in range(9):
                        q = QColor(qc(blue))
                        q.setAlphaF(.95 * (i / 8 if t.way > 0 else 1 - i / 8) ** 1.5)
                        g.setColorAt(i / 8 * tail / 360, q)
                    path, box = QPainterPath(), QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
                    path.arcMoveTo(box, first)
                    path.arcTo(box, first, tail)
                    m = one * 3
                    a = path.boundingRect().adjusted(-m, -m, m, m).toAlignedRect()
                    pix = QPixmap(a.size())
                    pix.fill(Qt.transparent)
                    q = QPainter(pix)
                    q.setRenderHint(QPainter.Antialiasing, True)
                    q.translate(-a.x(), -a.y())
                    arc(r, first, tail, QBrush(g), one * 3.4, Qt.FlatCap, q)
                    q.end()
                    self._lights[key] = a.x(), a.y(), pix
                p.drawPixmap(*self._lights[key])
            if t.laps < LAPS:                       # the present turn: thicker, without colour, filling up as the ring does
                a = 90 - t.laps * 360 / LAPS - 5
                glow = .5 + .5 * math.sin(time.perf_counter() * 4)
                arc(r + one * 11, a, -whole, switch2.mix(back, ink, .3 + .16 * glow), one * 4.5)
                if t.covered:
                    arc(r + one * 11, a, -whole * len(t.covered) / 360, 0 if light else 0xFFFFFF, one * 4.5)
        p.setPen(Qt.NoPen)
        if big > 0:                                 # the centre point
            p.setBrush(qc(mid))
            m = w * .075 * big
            p.drawEllipse(c, m, m)
        else:
            p.setBrush(qc(thin))
            p.drawEllipse(c, one * 2.2, one * 2.2)
        # the stick: a dot, or a plus while it is at the centre
        rest = tween(self, "rest", 1.0 if math.hypot(*t.pos) < .12 else 0.0, .10, switch2.lerp)
        lit = resting and rest > .5
        p.setBrush(qc(0xFFFFFF if lit else blue))
        at, d = c if lit else self._spot(t.pos, way), w * .042
        half, bar = d * (1 + .15 * rest), d * (1 - .62 * rest)
        for a, b in ((half, bar), (bar, half)):
            q = switch2.lerp(d, one, rest)
            p.drawRoundedRect(QRectF(at.x() - a, at.y() - b, 2 * a, 2 * b), min(q, a, b), min(q, a, b))
        p.restore()


class Check(widgets.Frame):
    """The green tick in front of the result."""

    def _paint(self, p, x, y):
        s = self._w
        switch2.rrect(p, x, y, s, s, s / 2, GREEN[_light()])
        p.setPen(QPen(qc(0xFFFFFF), s * .1, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPolyline([QPointF(x + s * a, y + s * b) for a, b in ((.29, .52), (.44, .67), (.72, .35))])


def _light():
    return int(_styled() and switch2.light)


def _styled():
    return core._Win.paintEvent is switch2._paint_event


def install(gui):
    tk, scale_font = gui.tk, gui.scale_font

    class Wizard(gui.JoystickCalibrationWizard):
        def _build_counter_grid(self):
            f, bg = gui.scaling_factor, "#1c1c1e"
            side = int(24 * f)
            self.title_label.config(fg="white", font=scale_font(("Segoe UI", 14)))
            self.title_label.pack_configure(padx=side, pady=(int(12 * f), int(9 * f)))
            line = tk.Frame(self.frame, bg="#3a3a3c", height=1)
            line.pack(fill="x", padx=int(16 * f), after=self.title_label)
            self.message_label.config(justify="left")
            self.message_label.pack_configure(anchor="w", padx=side, pady=(int(12 * f), int(12 * f)))
            for child in self.grid_frame.winfo_children():
                child.destroy()
            self.value_labels.clear()
            self.views = {}
            for i, source in enumerate(self.sources):
                key, c = source["key"], source["controller"]
                item = self.data[key]
                cal = getattr(c, "stick_calibration" if source["side"] == "left" else "second_stick_calibration", None)
                item["track"] = t = Track(item, cal, item["prev"])
                pad = int(12 * f)
                tk.Label(self.grid_frame, text=source["label"], fg="white", bg=bg,
                         font=scale_font(("Segoe UI", 11))).grid(row=0, column=i, padx=pad)
                v = self.views[key] = StickView(self.grid_frame, t, int(196 * f), bg=bg)
                v.grid(row=1, column=i, padx=pad, pady=(int(2 * f), 0))
                n = self.value_labels[key] = tk.Label(self.grid_frame, text="", fg="white", bg=bg,
                                                      font=scale_font(("Segoe UI", 13)), width=14)
                n.grid(row=2, column=i, padx=pad)
                self.grid_frame.grid_columnconfigure(i, weight=1)

        def _place_notification(self):
            if self.completed:              # an emptied frame would keep its height
                self.grid_frame.pack_forget()
                f = gui.scaling_factor
                self.title_label.config(fg="white")
                n = int(22 * f)
                self.message_label.pack_configure(padx=(int(24 * f) + n + int(10 * f), int(24 * f)),
                                                  pady=(int(14 * f), int(18 * f)))
                Check(self.message_label.master, width=n, height=n, bg="#1c1c1e").place(
                    in_=self.message_label, x=-n - int(10 * f), rely=.5, anchor="w")
            super()._place_notification()
            if _styled():                   # the rounded corners of Windows 11
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(self.window._hwnd()), 33,
                                                           ctypes.byref(ctypes.c_int(2)), 4)

        def _tick(self):
            if self.closed or not self.window.winfo_exists():
                return
            now = time.perf_counter()
            dt = min(0.1, max(0.0, now - self.last_tick))
            self.last_tick = now
            if self.stage == "rotate":
                self._tick_rotate()
                if all(i["rotate_done"] for i in self.data.values()):
                    self.stage = "release"
                    for i in self.data.values():
                        i["idle_samples"] = []
                        i["track"].begin_release(self._read_raw(i["source"]), now)
            elif self.stage == "release":
                self._tick_release(dt, now)
                if all(i["release_done"] for i in self.data.values()):
                    self._finish()
                    return
            self._refresh_text()
            self.root.after(STEP, self._tick)

        def _tick_rotate(self):
            for item in self.data.values():
                s, t = self._read_raw(item["source"]), item["track"]
                if item["rotate_done"]:
                    t.pos = t.place(s)
                    continue
                for a in (0, 1):
                    item["observed_min"][a] = min(item["observed_min"][a], s[a])
                    item["observed_max"][a] = max(item["observed_max"][a], s[a])
                t.rotate(s)
                item["rotate_done"] = t.laps == LAPS

        def _tick_release(self, dt, now):
            for item in self.data.values():
                s, t = self._read_raw(item["source"]), item["track"]
                if item["release_done"]:
                    t.pos = t.place(s)
                    continue
                t.release(s, now, self.MOVE_THRESHOLD, self.TOUCH_THRESHOLD)
                if t.good:
                    item["release_elapsed"] += dt
                    item["idle_samples"].append(s)
                    if item["release_elapsed"] >= self.RELEASE_SECONDS:
                        item["release_done"] = True

        def _refresh_text(self):
            rotate = self.stage == "rotate"
            for key, item in self.data.items():
                t, v = item["track"], self.views[key]
                done = item["rotate_done" if rotate else "release_done"]
                v.stage, v.done = self.stage, done
                v.refresh()
                n = LAPS - t.laps if rotate else max(1, math.ceil(self.RELEASE_SECONDS - item["release_elapsed"]))
                text = "Done" if done else f"{n} {'turn' if rotate else 'second'}{'s' * (n > 1)} left"
                _set(self.value_labels[key], text=text, fg="#a4a4a4" if done else "white")
            _set(self.message_label, text=(
                f"Please rotate each joystick {LAPS} full turns along the outer ring." if rotate else
                "Please release and don't touch the joysticks for 3 seconds."))

    Wizard.__name__ = "JoystickCalibrationWizard"
    gui.JoystickCalibrationWizard = Wizard


def _set(w, **new):
    """Only what changed, so an unchanged label is not painted 60 times a second."""
    new = {k: v for k, v in new.items() if str(w.cget(k)) != v}
    if new:
        w.config(**new)
