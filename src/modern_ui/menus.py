"""Drop-down menus in the look of the new dialogs, and closing them by a click anywhere else. gui.py and tkqt/ stay unmodified.

- The list of a combobox is a rounded card with roomy rows. A bar marks the chosen row, a highlight glides to the row
  under the pointer. The list fades in and out and is as wide as its longest entry.
- The list never becomes the active window: the window it belongs to would lose the focus for a moment and flash.
  Keys go to the list all the same, because it holds the grab.
- A press outside closes an open list always; Tk's way depended on whether Windows had just changed the active window.
- The menus gui.py places on the main window (Profile, button mappings ...) listen for outside clicks only 100 ms after
  they open, and not in every state. A press outside that they miss is made up for here.
- A press on the main window also closes the separate windows (ESP32-S3, questions ...), like their X: Cancel or No.
  A window that shows progress has no buttons and stays.
"""
import ctypes
import ctypes.wintypes

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QCursor, QGuiApplication, QPainter
from PySide6.QtWidgets import QWidget

from tkqt import core, switch2 as S, ttk, widgets as W

OPEN, CLOSE, GLIDE = .13, .10, .09        # seconds
user32 = ctypes.windll.user32
gui = None


def u(v):
    return int(round(v * gui.scaling_factor))


def _corner(hwnd):
    """Rounded by Windows 11 (with its shadow), without its own edge line; older Windows ignores this."""
    for a, v in ((33, 2), (34, 0xFFFFFFFE)):
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), a, ctypes.byref(ctypes.c_uint(v)), 4)


def mouse_down():
    """True while a mouse button is held, wherever the pointer is."""
    return any(user32.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4))


class List(W.Listbox):
    """The rows of an open list."""

    def __init__(self, master, *a, **kw):
        super().__init__(master, *a, **kw)
        self.chosen = master._top.master.current()
        master.config(bg=master._top.cget("bg"))         # the card behind it shows through

    def _measure(self):
        super()._measure()
        self.edge = u(5)
        self._line = self._f.linespace + u(10)
        self._request(max([self._f.measure(str(i)) for i in self._items] or [1]) + u(34),
                      self._nrows * self._line + 2 * self.edge)

    def pack(self, *a, **kw):
        if self._sb is not None:                          # the bar keeps clear of the rounded edge
            self._sb.pack_configure(padx=(0, u(3)), pady=u(5))
        super().pack(*a, **kw)

    def nearest(self, y):
        return super().nearest(max(0, min(y - self.edge, self._nrows * self._line - 1)))

    def _paint(self, p, x, y):
        w, line, m = self._w, self._line, self.edge
        y0 = y + m - self._first * line
        if self._cur >= 0:
            at = S.tween(self, "row", float(self._cur * line), GLIDE, S.lerp)
            at = max(self._first * line, min((self._first + self._nrows - 1) * line, at))     # stays inside while the list scrolls
            S.rrect(p, x + m, y0 + at + 1, w - 2 * m, line - 2, 6, S.ROW)
        for i in range(self._first, min(self._first + self._nrows, len(self._items))):
            yy = y0 + i * line
            if i == self.chosen:
                h = line * .52
                S.rrect(p, x + m + 1, yy + (line - h) / 2, 3, h, 1.5, S.TOGGLE)
            self._text(p, self._f, str(self._items[i]), x + m + u(12), yy + (line - self._f.linespace) // 2,
                       S.LINK if i == self.chosen else 0xFFFFFF, 0)


class Card(W.Toplevel):
    """The window of an open list."""

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        self._began, self._armed = None, False
        self._win.setWindowOpacity(0)
        self._flag(Qt.WindowDoesNotAcceptFocus, True)     # not by a click on it either
        self._front = _in_front()
        self.bind("<ButtonPress>", self.press)
        self.after(40, self.watch)

    def _activate(self):
        self._show_if_wanted()
        self._win.raise_()

    def _paint(self, p, x, y):
        p.fillRect(x, y, self._w, self._h, S.qc(S.FLOAT))
        S.rrect(p, x, y, self._w, self._h, 8, None, S.LINE)
        if self._began is None:
            self._began = S.now()
            S.animate((id(self), "open"), self.appear)

    def appear(self):
        if self._dead:
            return
        k = (S.now() - self._began) / OPEN
        self._win.setWindowOpacity(S.ease(k))
        if k < 1:
            S.animate((id(self), "open"), self.appear)

    def geometry(self, g=None):
        """Called once by the combobox, with its own width and place: wide enough for the rows, a little away from it."""
        if g is None or "x" not in str(g):
            return super().geometry(g)
        cb, gap = self.master, u(4)
        w, h = max(cb._w, self._rw), self._rh
        left, top = cb.winfo_vrootx(), cb.winfo_vrooty()
        right, bottom = left + cb.winfo_vrootwidth(), top + cb.winfo_vrootheight()
        at = QGuiApplication.screenAt(QPoint(cb.winfo_rootx() + 2, cb.winfo_rooty() + 2))
        if at is not None:                                # the screen the field is on, without the taskbar
            r = at.availableGeometry()
            left, top, right, bottom = r.left(), r.top(), r.right() + 1, r.bottom() + 1
        x = max(left, min(cb.winfo_rootx(), right - w))
        y = cb.winfo_rooty() + cb._h + gap
        if y + h > bottom:
            up = cb.winfo_rooty() - gap - h
            y = up if up >= top else max(top, bottom - h)
        return super().geometry(f"{w}x{h}+{x}+{y}")

    # -- closing
    def outside(self, x, y):
        return not (0 <= x - self.winfo_rootx() < self._w and 0 <= y - self.winfo_rooty() < self._h)

    def press(self, e):
        if self.outside(e.x_root, e.y_root):              # a press elsewhere in the program is sent here
            self.master._unpost()

    def watch(self):
        """Presses the program does not get: title bar, desktop, other programs."""
        if self._dead:
            return
        if self._front and not _in_front():               # another program has come to the front
            self.leave()
            return
        self._front = _in_front()
        if not mouse_down():
            self._armed = True                            # the press that opened the list is over
        elif self._armed:
            self._armed = False
            c = QCursor.pos()
            if self.outside(c.x(), c.y()):
                self.leave()
        self.after(40, self.watch)

    def leave(self):
        """Close soon. A press on the program itself arrives before that and closes the list at once; were it closed
        already, a press on its own field would open it again."""
        self.after(80, lambda: self._dead or self.master._pop is not self or self.master._unpost())


def _in_front():
    return any(t._active for t in core._tops if not t._dead)


class Ghost(QWidget):
    """The picture of a list that was just closed, fading away. The mouse goes through it."""
    alive = set()

    def __init__(self, card):
        super().__init__(card._win.parentWidget(), Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowTransparentForInput
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.pix, self.began, self.full = card._buf.copy(), S.now(), card._win.windowOpacity()
        self.setGeometry(QRect(card.winfo_rootx(), card.winfo_rooty(), card._w, card._h))
        self.setWindowOpacity(self.full)
        _corner(int(self.winId()))
        self.show()
        self.repaint()
        Ghost.alive.add(self)
        S.animate((id(self), "ghost"), self.fade)

    def paintEvent(self, e):
        p = QPainter(self)
        p.drawPixmap(0, 0, self.pix)
        p.end()

    def fade(self):
        k = (S.now() - self.began) / CLOSE
        if k < 1:
            self.setWindowOpacity(self.full * (1 - S.ease(k)))
            S.animate((id(self), "ghost"), self.fade)
        else:
            Ghost.alive.discard(self)
            self.hide()
            self.deleteLater()


def _lists():
    C = ttk.Combobox
    ttk.Listbox, ttk.Toplevel = List, Card
    unpost = C._unpost

    def _unpost(self):
        t = self._pop
        if t is not None and not t._dead and t._mapped and t._buf is not None and not t._win.cloaked:
            Ghost(t)
        was, core.quiet = core.quiet, core.quiet or not _in_front()      # does not come to the front over another program
        try:
            unpost(self)
        finally:
            core.quiet = was
    C._unpost = _unpost
    S._wrap(C, "_post", lambda self: self._pop is None or self._pop._dead or _corner(self._pop._hwnd()))


# ------------------------------------------------------------------ menus on the main window

def _menus(win):
    """[(name, frame, button it belongs to)] of the open ones"""
    return [(k, f, getattr(win, k + "_anchor", None)) for k, f in list(vars(win).items())
            if k.endswith("_popup") and isinstance(f, W.Frame) and not f._istop and not f._dead and f._mapped]


def _hit(w, x, y):
    return (w is not None and not w._dead and w._viewable()
            and 0 <= x - w.winfo_rootx() <= w._w and 0 <= y - w.winfo_rooty() <= w._h)


def _outside(win, was, x, y):
    """After a press at x, y: close what gui.py should have closed. was: the menus open before it."""
    if getattr(win, "recording_controllers", False):
        return                                            # the press is being recorded as an input
    now_ = {f for _, f, _ in _menus(win)}
    left = [m for m in was if m[1] in now_]
    if not left or any(_hit(a, x, y) for _, _, a in left):
        return                                            # its own button closes it
    extra = (getattr(win, "joycon_ir_in_app_gyro_bridge", None), getattr(win, "joycon_ir_in_app_gyro_anchor", None))
    if any(_hit(w, x, y) for w in (*(f for _, f, _ in left), *extra)):
        left = [m for m in left if m[0] == "back_button_popup" and not _hit(m[1], x, y)]    # only the one opened from there
    for name, f, _ in reversed(left):
        if f._dead:
            continue
        close = getattr(win, "close_" + name, None)
        if callable(close):
            close()
        else:
            f.destroy()
            setattr(win, name, None)


# ------------------------------------------------------------------ separate windows (dialogs)

def _above(n):
    """The windows that keep the input from n, the uppermost first."""
    g, out = core._grab, []
    t = g._top if g is not None and not g._dead else None
    while t is not None and t is not n and t not in out:
        out.append(t)
        t = t._transient
    return out if t is n and out and out[0]._name != "popdown" else []


def _may_close(d):
    """Something can be pressed in it, so nothing is running that must not be interrupted."""
    todo, press = list(d._kids), False
    while todo:
        w = todo.pop()
        if w._dead or not w._mapped or w._istop:
            continue
        if isinstance(w, ttk.Progressbar):
            return False
        press = press or w.__class__._key == "Button" and w._o["state"] != "disabled"
        todo += w._kids
    return press


def _dismiss(n, chain, tries=40):
    """Close them one after another; the code that waits for the upper one goes on before the next is closed."""
    chain = [d for d in chain if not d._dead]
    if not chain or n._dead:
        return
    g = core._grab
    if g is None or g._dead or g._top is not chain[0]:    # not yet given back, or another question has come up
        if tries and (g is None or g._dead):
            n.after(15, lambda: _dismiss(n, chain, tries - 1))
        return
    d = chain[0]
    if not _may_close(d):
        return
    (d.protocol("WM_DELETE_WINDOW") or d.destroy)()
    if d._dead:
        if chain[1:]:
            n.after(15, lambda: _dismiss(n, chain[1:]))
        elif not n._active and _in_front():
            n._activate()


def _dialogs():
    last = {}

    def pressed(n, x, y):
        """before the press at x, y (screen) is handled. Returns the windows it closes."""
        t, old = S.now(), last.get(n, (0, 0, 0))
        last[n] = t, x, y
        if t - old[0] < user32.GetDoubleClickTime() / 1000 and abs(x - old[1]) + abs(y - old[2]) < 9:
            return []                                     # the second half of the double click that opened it
        return _above(n)

    activate = core.Wm._activate

    def _activate(self):
        """The main window was clicked and this one is about to close: coming forward again would only flash."""
        if self._istop and core._grab is not None and core._grab._top is self and mouse_down() and _may_close(self):
            c = QCursor.pos()
            if not self._win.frameGeometry().contains(c) and any(
                    t._mapped and self in _above(t) and t._win.geometry().contains(c) for t in core._tops if not t._dead):
                return
        activate(self)
    core.Wm._activate = _activate
    return pressed


def _placed(gui):
    pressed = _dialogs()
    win_of = {}
    C = gui.ControllerWindow
    S._wrap(C, "init_interface", lambda self, *a, **k: win_of.__setitem__(self.root, self))
    pointer = core.Wm._pointer

    def _pointer(self, typ, x, y, gx, gy, num, state):
        if typ == "ButtonPress" and core._grab is not None:
            chain = pressed(self, gx, gy)
            pointer(self, typ, x, y, gx, gy, num, state)
            if chain:
                _dismiss(self, chain)
            return
        if typ == "ButtonPress":
            pressed(self, gx, gy)
        win = win_of.get(self) if typ == "ButtonPress" else None
        if win is None:
            return pointer(self, typ, x, y, gx, gy, num, state)
        busy, was = getattr(win, "recording_controllers", False), _menus(win)
        pointer(self, typ, x, y, gx, gy, num, state)
        if was and not busy:
            _outside(win, was, gx, gy)
    core.Wm._pointer = _pointer

    def fit(self, *a, **k):
        """No empty space below a short list of profiles."""
        p = getattr(self, "profile_popup", None)
        if p is None or p._dead:
            return
        todo = [p]
        while todo:
            w = todo.pop()
            if w.__class__._key == "Canvas" and w._kids:
                h = w._kids[0].winfo_reqheight()
                if 0 < h < w.winfo_reqheight():
                    w.config(height=h)
                    p.update_idletasks()
                return
            todo += w._kids
    S._wrap(C, "open_profile_popup", fit)
    toggled = C.on_profile_change_list_toggled

    def on_profile_change_list_toggled(self, name, enabled, refresh_callback=None):
        """Only the mark changes; the rows are put in their new order the next time the menu opens."""
        toggled(self, name, enabled)
        mark = _mark(getattr(self, "profile_popup", None), name)
        if mark is not None:
            mark.config(text="V" if enabled else "",
                        command=lambda: self.on_profile_change_list_toggled(name, not enabled, refresh_callback))
        elif refresh_callback:
            refresh_callback()
    C.on_profile_change_list_toggled = on_profile_change_list_toggled


def _mark(popup, name):
    """The "Change Profile List" button in the row of this profile, or None"""
    todo = [popup] if popup is not None and not popup._dead else []
    while todo:
        w = todo.pop()
        if w.__class__._key == "Canvas" and w._kids:
            for row in w._kids[0]._kids:
                cells = [c for c in row._kids if c._kids]
                if len(cells) == 3 and str(cells[0]._kids[0].cget("text")) == name:
                    return cells[2]._kids[0]
            return None
        todo += w._kids
    return None


def install(app):
    global gui
    gui = app
    _lists()
    _placed(app)
