"""The notices at the lower right of the screen in the Switch 2 look: calibration and profile messages, Change Profile,
low battery. When they appear, what they say and how long they stay is decided by gui.py and battery.py as before.

- They slide in from the edge and fade away, and lie above each other when several are open.
- They never take the focus, so a game goes on receiving its input.
- The names in Change Profile roll on by one row; the frame around the chosen one stays where it is.
"""
import re
import threading

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPen

import dialogs as D
from dialogs import DIM, PANEL, WHITE, label, u
from tkqt import switch2 as S, widgets as W
from tkqt.font import resolve

COME, GO, ROLL = .26, .16, .20          # seconds
ORDER = "profile", "message", "battery"     # from the bottom upwards; Joysticks Calibration lies below them
LINE = "#3A3A3C"
gui = None
live = {}                               # name: window
leaving = []


# ------------------------------------------------------------------ window, place and movement
def card():
    """An empty notice, not shown yet"""
    d = gui.tk.Toplevel(gui._dialogs["win"].root)
    d._modern = True
    d.withdraw()
    d.overrideredirect(True)
    d._flag(Qt.WindowDoesNotAcceptFocus, True)
    d.attributes("-topmost", True)
    d.configure(bg=PANEL)
    d.body = gui.tk.Frame(d, bg=PANEL)
    d.body.pack(fill="both", expand=True)
    d.came = d.goes = None
    return d


def show(name, d):
    """Show it, or adapt it to its changed content"""
    d.geometry("")
    d.update_idletasks()
    d.size = d._rw, d._rh
    first = live.get(name) is not d
    if first:
        live[name] = d
        d.y = d.y0 = d.y1 = None
    _arrange()
    if first:
        d._win.setWindowOpacity(0)
        _put(d, u(40))
        D.frame_colors(d)
        d.deiconify()
        if len(live) == 1:
            d.after(100, _watch)
    else:
        _put(d, 0)
    S.animate("notices", _step)


def dismiss(d, at_once=False):
    """Its owner has forgotten it already; only the picture goes on for a moment."""
    for k in [k for k, v in live.items() if v is d]:
        del live[k]
    if d is None or d._dead:
        return
    if at_once or not d._mapped:
        d.destroy()
    else:
        d.goes = S.now()
        leaving.append(d)
        S.animate("notices", _step)
    _arrange()


def _wizards():
    """Upper edge of the open Joysticks Calibration windows"""
    for w in list(getattr(gui._dialogs["win"], "active_joystick_calibration_wizards", {}).values()):
        k = getattr(w, "window", None)
        if k is not None and k.winfo_exists() and k.winfo_viewable():
            yield k.winfo_y()


def _arrange():
    if not live:
        return
    top = min([_floor(), *(y - u(10) for y in _wizards())])
    for name in ORDER:
        d = live.get(name)
        if d is None or d._dead:
            continue
        y = max(0, top - d.size[1])
        if d.y is None:
            d.y = d.y0 = d.y1 = y
            d.moved = 0.0
        elif y != d.y1:
            d.y0, d.y1, d.moved = d.y, y, S.now()
            if d.y0 + d.size[1] > top:          # it has grown or another one lies there: not over it, not even briefly
                d.y0 = d.y = y
            S.animate("notices", _step)
        top = y - u(10)


def _floor():
    r = gui._dialogs["win"].root
    return min(r.winfo_screenheight() - u(70), D._work(0, 0)[3] - u(12))


def _watch():
    """The calibration window may come or go meanwhile."""
    for k in [k for k, d in live.items() if d._dead]:
        del live[k]
    if live:
        _arrange()
        next(iter(live.values())).after(100, _watch)


def _put(d, aside):
    w, h = d.size
    x = d.winfo_screenwidth() - w - u(30) + int(aside)
    d.geometry(f"{w}x{h}{x:+d}{int(round(d.y)):+d}")


def _step():
    t, more = S.now(), False
    for d in list(live.values()):
        if d._dead:
            continue
        if d.came is None:
            if d._paints:                       # begins when there is something to see
                d.came = t
            more = True
            continue
        a, b = S.ease((t - d.came) / COME), S.ease((t - d.moved) / COME)
        d._win.setWindowOpacity(min(1.0, a * 1.4))
        d.y = d.y0 + (d.y1 - d.y0) * b
        _put(d, u(40) * (1 - a))
        more = more or a < 1 or b < 1
    for d in list(leaving):
        k = (t - d.goes) / GO
        if d._dead or k >= 1:
            leaving.remove(d)
            if not d._dead:
                d.destroy()
        else:
            d._win.setWindowOpacity(1 - k)
            _put(d, u(24) * k * k)
            more = True
    if more:
        S.animate("notices", _step)


# ------------------------------------------------------------------ drawn parts
def _letters(w, p, f, s, x, y, high, fg):
    """A line of text around x, in the middle of this height"""
    w._text(p, f, s, int(round(x - f.measure(s) / 2)), int(round(y + (high - f.linespace) / 2)), fg, 0)


def _centred(p, s, cx, cy, high, color):
    """Letters or digits this high, with the middle of what is seen exactly here; a line of text sits a little off."""
    path, x = QPainterPath(), 0.0
    for c in s:
        g, step = S._glyph(c)
        if g is not None:
            path.addPath(g.translated(x, 0))
        x += step
    r = path.boundingRect()
    if r.isEmpty():
        return
    k = high / r.height()
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.translate(cx, cy)
    p.scale(k, k)
    p.translate(-r.center().x(), -r.center().y())
    p.setPen(QPen(S.qc(color), r.height() * .05, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(S.qc(color))
    p.drawPath(path)
    p.restore()


class State(D.Icon):
    """The picture of a message; "count" shows the seconds left in a ring that runs out."""
    seconds = total = 0

    def set(self, kind, seconds=0):
        if kind == "count":
            self.total = max(seconds, self.total if self.kind == "count" else 0)
        if (kind, seconds) != (self.kind, self.seconds):
            self.kind, self.seconds = kind, seconds
            self._damage()

    def _paint(self, p, x, y):
        if self.kind != "count":
            return super()._paint(p, x, y)
        s = min(self._w, self._h)
        w = s * .1
        r = QRectF(x + w / 2 + 1, y + w / 2 + 1, s - w - 2, s - w - 2)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(S.qc(S.LINE), w))
        p.drawEllipse(r)
        k = S.tween(self, "left", self.seconds / max(1, self.total), .3, S.lerp)
        p.setPen(QPen(S.qc(0xE8920C), w, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(r, 90 * 16, int(k * 360 * 16))
        _centred(p, str(self.seconds), x + s / 2, y + s / 2, s * .32, S.TEXT)


class Face(W.Frame):
    """The four face buttons of the controller; the one that is meant has its letter, the others are empty circles."""
    AT = (0, -1), (1, 0), (0, 1), (-1, 0)                   # top, right, bottom, left

    def __init__(self, master, letter, color, at):
        self.big, self.small, self.far = u(18), u(10), u(12)    # diameters, and distance from the middle
        size = 2 * self.far + self.big + 2
        super().__init__(master, bg=master.cget("bg"), width=size, height=size)
        self.letter, self.color, self.at = letter, color, at

    def _paint(self, p, x, y):
        cx, cy = x + self._w / 2, y + self._h / 2
        for at in self.AT:
            d = self.big if at == self.at else self.small
            a, b = cx + at[0] * self.far - d / 2, cy + at[1] * self.far - d / 2
            if at == self.at:
                S.rrect(p, a, b, d, d, d / 2, self.color)
                _centred(p, self.letter, a + d / 2, b + d / 2, d * .48, 0xFFFFFF)
            else:
                S.rrect(p, a, b, d, d, d / 2, None, S.EDGE, max(1.2, d * .13))


class Roll(W.Frame):
    """Three names; the middle one is chosen."""

    def __init__(self, master, width):
        self.row = u(36)
        super().__init__(master, bg=master.cget("bg"), width=width, height=3 * self.row)
        self.names, self.gone, self.start, self.began = None, "", 0.0, 0.0

    def set(self, before, chosen, after):
        new, old = (before, chosen, after), self.names
        if new == old:
            return
        self.names = new
        if old is not None and chosen != old[1]:
            way = -1 if chosen == old[0] and chosen != old[2] else 1        # with two names both ways lead there: onwards
            self.gone = old[0] if way > 0 else old[2]
            self.start, self.began = max(-1.5, min(1.5, self.offset() + way)), S.now()
        self._damage()

    def offset(self):
        return self.start * (1 - S.ease((S.now() - self.began) / ROLL))

    def _paint(self, p, x, y):
        w, r, off = self._w, self.row, self.offset()
        f = resolve(D.font(12, True))
        S.rrect(p, x + 1, y + r + 1, w - 2, r - 2, 8, S.ROW)
        items = list(zip((-1, 0, 1), self.names or ()))
        if abs(off) > .001:
            items.append((-2 if self.start > 0 else 2, self.gone))
            S.animate((id(self), "roll"), lambda: S._redraw(self))
        for i, name in items:
            at = i + off
            near = max(0.0, 1 - abs(at))
            seen = min(1.0, max(0.0, 2 - abs(at)))
            s = short(f, name or "", w - u(28))
            for color, part in ((0xA4A4A4, 1 - near), (0xFFFFFF, near)):
                if part * seen > .01 and s:
                    p.setOpacity(part * seen)
                    _letters(self, p, f, s, x + w / 2, y + (at + 1) * r, r, color)
        p.setOpacity(1)
        S.rrect(p, x + 1, y + r + 1, w - 2, r - 2, 8, None, S.ACCENT, 2.5)


def short(f, s, room):
    if f.measure(s) <= room:
        return s
    while s and f.measure(s + "...") > room:
        s = s[:-1]
    return s.rstrip() + "..."


# ------------------------------------------------------------------ contents
def heading(d, text, side=22):
    label(d.body, text, 12, True).pack(anchor="w", padx=u(side), pady=(u(13), u(10)))
    gui.tk.Frame(d.body, bg=LINE, height=1).pack(fill="x", padx=u(14))


def _kind(title, message):
    """(picture, seconds) for a message of gui.py or controller.py"""
    t, m = title.lower(), message.lower()
    n = re.search(r"starts in (\d+) second", m)
    if "profile" in t:
        return "ok", 0
    if n:
        return "count", int(n[1])
    if "cancelled" in m or "failed" in m:
        return "error", 0
    if "complete" in m or "success" in m:
        return "ok", 0
    if "in progress" in m:
        return "busy", 0
    if "no joystick" in m or "try again" in m:
        return "warn", 0
    return "info", 0


def install(app):
    global gui
    gui = app
    O, C, tk = gui.CalibrationOverlay, gui.ControllerWindow, gui.tk
    update = O.update
    ui = lambda: threading.current_thread() is threading.main_thread()

    # -- messages
    def _create_window(self):
        d = self.window = card()
        row = tk.Frame(d.body, bg=PANEL)
        row.pack(padx=(u(18), u(22)), pady=u(15))
        self._state = State(row, "info", 40)
        self._state.pack(side="left", anchor="n", pady=(u(2), 0))
        col = tk.Frame(row, bg=PANEL)
        col.pack(side="left", padx=(u(15), 0))
        tk.Frame(col, bg=PANEL, width=u(330), height=1).pack()
        self.lbl_title = label(col, "", 11.5, True)
        self.lbl_title.pack(anchor="w")
        self.lbl_msg = label(col, "", 10.5, wraplength=u(330))
        self.lbl_msg.pack(anchor="w", pady=(u(2), 0))

    def update_(self, title, message):
        update(self, title, message)            # texts, and the time after which it closes
        d = self.window
        if not ui() or d is None or d._dead:
            return
        self.lbl_title.config(fg=WHITE)
        self._state.set(*_kind(title, message))
        show("message", d)

    def close(self):
        if not ui():
            self.root.after(0, self.close)
            return
        d, self.window = self.window, None
        dismiss(d)
    O._create_window, O.update, O.close = _create_window, update_, close

    # -- Change Profile
    def show_profile_selection(self, prev_name, selected_name, next_name, manual, layout_label, auto_close_ms=None, name_px=0):
        if not ui():
            self.root.after(0, self.show_profile_selection, prev_name, selected_name, next_name, manual, layout_label,
                            auto_close_ms, name_px)
            return
        d = self.profile_window
        if d is None or d._dead or (self._profile_manual, self._profile_layout) != (manual, layout_label):
            dismiss(d, True)
            self._profile_manual, self._profile_layout = manual, layout_label
            d = self.profile_window = card()
            heading(d, "Change Profile To")
            most = int(d.winfo_screenwidth() * .4)
            self._roll = Roll(d.body, min(most, max(u(310), int(name_px) + u(48))))
            self._roll.pack(fill="x", padx=u(14), pady=(u(10), u(10) if manual else u(14)))
            if manual:
                tk.Frame(d.body, bg=LINE, height=1).pack(fill="x", padx=u(14))
                row = tk.Frame(d.body, bg=PANEL)
                row.pack(fill="x", padx=u(22), pady=(u(8), u(10)))
                label(row, f"{layout_label} Layout", 10, fg=DIM).pack(side="left", padx=(0, u(24)))
                # which one selects: see _handle_profile_selection_input in controller.py
                right, bottom = (1, 0), (0, 1)
                a, b = (right, bottom) if layout_label == "Switch" else (bottom, right)
                for letter, color, text, at in (("B", 0xE5484D, "Cancel", b), ("A", 0x2EA86B, "Select", a)):
                    label(row, text, 10.5, True).pack(side="right", padx=(u(7), 0 if letter == "B" else u(16)))
                    Face(row, letter, color, at).pack(side="right")
        self._roll.set(prev_name, selected_name, next_name)
        show("profile", d)
        d.lift()
        if self.profile_close_timer:
            self.root.after_cancel(self.profile_close_timer)
            self.profile_close_timer = None
        if auto_close_ms:
            self.profile_close_timer = self.root.after(auto_close_ms, self.close_profile_selection)

    def close_profile_selection(self):
        if not ui():
            self.root.after(0, self.close_profile_selection)
            return
        if self.profile_close_timer:
            self.root.after_cancel(self.profile_close_timer)
            self.profile_close_timer = None
        d, self.profile_window = self.profile_window, None
        dismiss(d, getattr(self, "_at_once", False))
    O.show_profile_selection, O.close_profile_selection = show_profile_selection, close_profile_selection

    confirm = C.on_profile_confirm

    def on_profile_confirm(self):
        if not ui():
            return confirm(self)
        o = self.calibration_overlay
        o._at_once = True                       # the switch begins right away and would stop a fading window halfway
        try:
            return confirm(self)
        finally:
            o._at_once = False
    C.on_profile_confirm = on_profile_confirm
