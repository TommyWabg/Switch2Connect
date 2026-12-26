"""New layout for the separate windows (dialogs), in the Switch 2 look. gui.py itself stays unmodified.

- Message, question and progress windows are still built by gui.py. Just before they are shown their texts,
  buttons and check boxes are taken over into a new layout, and the window gets the size of its content.
- Windows with a layout of their own (ESP32-S3, Assigned Apps, Import/Export, Rename, GameCube triggers)
  are built here; what their buttons do is the same as in gui.py.
- The ESP32-S3 window opens at once with placeholders. The ports are read by a background thread.
"""
import ctypes
import ctypes.wintypes
import logging
import math
import os
import re
import sys
import threading

from PySide6.QtCore import QCoreApplication, QEventLoop, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QLinearGradient, QPainter, QPainterPath, QPen

from tkqt import core, switch2 as S, ttk, widgets as W

log = logging.getLogger("dialogs")
PANEL, CARD, GRAY = "#1E1E1E", "#1F1F1F", "#4B4B4B"        # colours of the application; switch2 translates them
WHITE, DIM = "#FFFFFF", "#A4A4A4"
BLUE, RED, GREEN, AMBER, ACCENT = "#0B6BCB", "#C93A40", "#2EA86B", "#F5A623", "#22CCF2"
REVEAL = .28                                                # seconds: placeholder to content
gui = None


def u(v):
    return int(round(v * gui.scaling_factor))


def font(size, bold=False):
    return gui.scale_font(("Segoe UI", size, "bold") if bold else ("Segoe UI", size))


# ------------------------------------------------------------------ drawn parts
class Icon(W.Frame):
    """info, ok, error, ask, warn, chip, busy, pad"""

    def __init__(self, master, kind, size=40, **kw):
        super().__init__(master, bg=master.cget("bg"), width=u(size), height=u(size), **kw)
        self.kind = kind

    def _paint(self, p, x, y):
        s = min(self._w, self._h)
        p.setRenderHint(QPainter.Antialiasing, True)
        k = self.kind
        if k == "busy":
            t = S.now()
            w = s * .11
            r = QRectF(x + w, y + w, s - 2 * w, s - 2 * w)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(S.qc(S.LINE), w))
            p.drawEllipse(r)
            p.setPen(QPen(S.qc(S.TOGGLE), w, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(r, int(-(t * 1.1 % 1) * 360 * 16), int((70 + 45 * math.sin(t * 3)) * 16))
            S.animate((id(self), "busy"), lambda: S._redraw(self))
            return
        if k in ("chip", "pad"):
            S.rrect(p, x, y, s, s, s * .24, S.TOGGLE)
            p.setPen(QPen(S.qc(0xFFFFFF), s * .055, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(Qt.NoBrush)
            if k == "chip":
                a, b = s * .3, s * .7
                p.drawRoundedRect(QRectF(x + a, y + a, b - a, b - a), s * .05, s * .05)
                p.drawRect(QRectF(x + s * .42, y + s * .42, s * .16, s * .16))
                for q in (.39, .5, .61):
                    for c, d in ((.2, .3), (.7, .8)):
                        p.drawLine(QPointF(x + s * c, y + s * q), QPointF(x + s * d, y + s * q))
                        p.drawLine(QPointF(x + s * q, y + s * c), QPointF(x + s * q, y + s * d))
            else:                                   # eye with a line through it: hidden from games
                path = QPainterPath(QPointF(x + s * .2, y + s * .5))
                path.quadTo(x + s * .5, y + s * .2, x + s * .8, y + s * .5)
                path.quadTo(x + s * .5, y + s * .8, x + s * .2, y + s * .5)
                p.drawPath(path)
                p.drawEllipse(QPointF(x + s * .5, y + s * .5), s * .09, s * .09)
                p.drawLine(QPointF(x + s * .28, y + s * .75), QPointF(x + s * .72, y + s * .25))
            return
        c = {"info": S.TOGGLE, "ask": S.TOGGLE, "ok": 0x2EA86B, "error": 0xE5484D, "warn": 0xE8920C}[k]
        S.rrect(p, x, y, s, s, s / 2, c)
        pen = QPen(S.qc(0xFFFFFF), s * .09, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        at = lambda a, b: QPointF(x + s * a, y + s * b)
        if k == "ok":
            p.drawPolyline([at(.29, .52), at(.44, .67), at(.72, .35)])
        elif k == "ask":
            path = QPainterPath(at(.37, .39))
            path.cubicTo(at(.37, .2), at(.65, .2), at(.64, .4))
            path.cubicTo(at(.63, .5), at(.5, .49), at(.5, .6))
            p.drawPath(path)
            p.drawPoint(at(.5, .75))
        else:
            up = k == "info"                        # an i, else an exclamation mark
            p.drawLine(at(.5, .48 if up else .27), at(.5, .73 if up else .54))
            p.drawPoint(at(.5, .3 if up else .73))


class Dot(W.Frame):
    """The small light in front of a state."""
    color = 0x9A9A9A

    def __init__(self, master, size=9):
        super().__init__(master, bg=master.cget("bg"), width=u(size), height=u(size))

    def set(self, color):
        self.color = int(color[1:], 16)
        self._damage()

    def _paint(self, p, x, y):
        s = min(self._w, self._h)
        S.rrect(p, x, y + (self._h - s) / 2, s, s, s / 2, S.tween(self, "c", self.color))


class Skeleton(W.Frame):
    """Stands in for a value that is still being read: a bar with a light running over it. Lies on top of the cell."""

    def __init__(self, cell, share=1.0, h=14):
        super().__init__(cell, bg=cell.cget("bg"))
        self.share, self.high = share, u(h)
        self.place(x=0, y=0, relwidth=1, relheight=1)

    def _paint(self, p, x, y):
        p.fillRect(x, y, self._w, self._h, S.qc(S.M(core.rgb(self._o["background"]))))
        w, h = self._w * self.share, min(self.high, self._h)
        yy = y + (self._h - h) / 2
        base, hi = S.mix(S.BG, S.HI, .10), S.mix(S.BG, S.HI, .24 if not S.light else .03)
        k = S.now() / 1.3 % 1 * 1.8 - .4                       # one pass in 1.3 s, the same for all bars
        left = self.winfo_rootx() - self._top.winfo_rootx()
        full = self._top._w
        a = x - left + full * (k - .22)
        g = QLinearGradient(a, 0, a + full * .44, 0)
        g.setColorAt(0, S.qc(base))
        g.setColorAt(.5, S.qc(hi))
        g.setColorAt(1, S.qc(base))
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(QRectF(x, yy, w, h), min(6, h / 2), min(6, h / 2))
        S.animate((id(self), "shine"), lambda: S._redraw(self))


class Busy(W.Frame):
    """A progress bar for work of unknown length."""

    def __init__(self, master):
        super().__init__(master, bg=master.cget("bg"), height=u(8), width=u(80))

    def _paint(self, p, x, y):
        w, h = self._w, 6
        yy = y + (self._h - h) / 2
        S.rrect(p, x, yy, w, h, 3, S.TRACK if S.light else S.LINE)
        t = S.now() / 1.5 % 1
        a, b = S.ease(t * 1.5 - .5), S.ease(t * 1.5)
        if b - a > .01:
            S.rrect(p, x + w * a, yy, w * (b - a), h, 3, S.TOGGLE)
        S.animate((id(self), "run"), lambda: S._redraw(self))


class Meter(W.Frame):
    """The way of an analog trigger, 0 to 255, with the highest value reached."""

    def __init__(self, master):
        super().__init__(master, bg=master.cget("bg"), height=u(12), width=u(120))
        self.v = self.top = 0
        self.hot = False

    def set(self, v, top, hot):
        if (v, top, hot) != (self.v, self.top, self.hot):
            self.v, self.top, self.hot = v, top, hot
            self._damage()

    def _paint(self, p, x, y):
        w, h = self._w, self._h
        S.rrect(p, x, y, w, h, h / 2, S.TRACK if S.light else S.LINE)
        k = S.tween(self, "v", max(0.0, min(1.0, self.v / 255)), .08, S.lerp)
        if k > 0:
            S.rrect(p, x, y, max(h, w * k), h, h / 2, S.TOGGLE if self.hot else S.EDGE)
        if self.top:
            S.rrect(p, x + min(w - 3, w * self.top / 255), y - 1, 3, h + 2, 1, S.TEXT)


# ------------------------------------------------------------------ window
def _dwm(d, attr, v):
    ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(d._hwnd()), attr, ctypes.byref(ctypes.c_int(v)), 4)


def frame_colors(d):
    """The title bar has the colour of the window, so both are one surface."""
    bgr = lambda v: (v & 255) << 16 | v & 0xFF00 | v >> 16
    for a, v in ((35, bgr(S.M(core.rgb(d._o["background"])))), (36, 0 if S.light else 0xFFFFFF), (20, int(not S.light)),
                 (34, bgr(S.LINE)), (33, 2)):
        _dwm(d, a, v)


def _rect(hwnd, fn="GetWindowRect"):
    r = ctypes.wintypes.RECT()
    ok = getattr(ctypes.windll.user32, fn)(ctypes.c_void_p(hwnd), ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom) if ok else None


def _middle(win):
    """Middle of the main window; its last known one while it is minimized (as during a UAC prompt)."""
    h = win.root._hwnd()
    r = _rect(h)
    if r and not ctypes.windll.user32.IsIconic(ctypes.c_void_p(h)) and r[0] > -10000 and r[2] - r[0] > 1:
        win._last_main_window_center_px = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
    c = getattr(win, "_last_main_window_center_px", None)
    m = ctypes.windll.user32.GetSystemMetrics
    return c or (m(0) // 2, m(1) // 2)


def _work(x, y):
    """The usable part of the monitor at this point."""
    import win32api
    return win32api.GetMonitorInfo(win32api.MonitorFromPoint((int(x), int(y)), 2))["Work"]


def _border(d):
    h = d._hwnd()
    a, b = _rect(h), _rect(h, "GetClientRect")
    return a[2] - a[0] - b[2], a[3] - a[1] - b[3]


def fit(win, d):
    """Give the window the size of its content. The first time also: middle of the main window, and show it."""
    if d._dead:
        return
    first = not d._mapped
    if first:
        d._wanted = "withdrawn"
    d.geometry("")
    d.update_idletasks()
    w, h = d._rw, d._rh
    bw, bh = _border(d)
    if first:
        cx, cy = _middle(win)
        l, t, r, b = _work(cx, cy)
        x, y = cx - (w + bw) // 2, cy - (h + bh) // 2
        x, y = max(l, min(x, r - w - bw)), max(t, min(y, b - h - bh))
        d.geometry(f"{w}x{h}{x:+d}{y:+d}")
        frame_colors(d)
        d.deiconify()
        return
    if (w, h) != (d._w, d._h) or d._geo != (w, h):
        x, y, _, _ = _rect(d._hwnd())
        l, t, r, b = _work(x + w // 2, y + h // 2)
        lower = min(y, b - h - bh)
        d.geometry(f"{w}x{h}" + (f"{x:+d}{lower:+d}" if lower != y and lower >= t else ""))


def crossfade(d, ms=REVEAL):
    """What is on screen now fades away over what comes next."""
    if d._mapped and d._buf is not None:
        r = QRect(0, 0, d._w, d._h) & d._buf.rect()
        S._fade(d, r, d._buf.copy(r), ms)


def window(win, title, width):
    """An empty dialog; its content frame has a fixed width, the height follows."""
    before = _holder()
    d = gui.tk.Toplevel(win.root)
    d._modern = True
    d.withdraw()
    d.title(title)
    d.resizable(False, False)
    d.config(bg=PANEL)
    d.transient(before or win.root)
    d.body = gui.tk.Frame(d, bg=PANEL)
    d.body.pack(fill="both", expand=True)
    gui.tk.Frame(d.body, bg=PANEL, width=u(width), height=1).pack()
    return d


def _holder():
    """The dialog that holds the input now."""
    g = core._grab
    if g is None or g._dead or g._top._name == "popdown" or not g._top._mapped or g._top is core._default_root:
        return None
    return g._top


def label(master, text="", size=10.5, bold=False, fg=WHITE, **kw):
    kw.setdefault("justify", "left")
    kw.setdefault("anchor", "w")
    return gui.tk.Label(master, text=text, fg=fg, bg=master.cget("bg"), font=font(size, bold), **kw)


def button(master, text, command, kind="plain", **kw):
    bg = {"primary": BLUE, "danger": RED}.get(kind, GRAY)
    b = gui.tk.Button(master, text=text, command=command, bg=bg, fg=WHITE, bd=0, relief="flat", font=font(10.5, True),
                      pady=kw.pop("pady", u(7)), activebackground=bg, activeforeground=WHITE, **kw)

    def enter(e):
        b.invoke()
        return "break"
    b.bind("<Return>", enter)
    return b


def footer(body, specs, pad=24):
    """A line and below it the buttons, side by side in equal width. specs: (text, command, kind)"""
    gui.tk.Frame(body, bg="#3A3A3C", height=1).pack(fill="x")
    f = gui.tk.Frame(body, bg=PANEL)
    f.pack(fill="x", padx=u(pad), pady=u(14))
    out = []
    n = len(specs)
    if n == 1:                                  # one button: not as wide as the window
        for c in (0, 2):
            f.grid_columnconfigure(c, weight=1, uniform="side")
    for i, (text, command, kind) in enumerate(specs):
        b = button(f, text, command, kind)
        c = 1 if n == 1 else i
        f.grid_columnconfigure(c, weight=0 if n == 1 else 1, minsize=u(150) if n == 1 else 0, uniform="" if n == 1 else "b")
        b.grid(row=0, column=c, sticky="ew", padx=(0 if i == 0 else u(5), 0 if i == n - 1 else u(5)))
        out.append(b)
    f.buttons = out
    body.foot = f
    return out


def scroller(d, master, most, bg):
    """A frame that scrolls once it is higher than `most`. Returns (outer frame, inner frame)."""
    box = gui.tk.Frame(master, bg=bg)
    canvas = gui.tk.Canvas(box, bg=bg, highlightthickness=0, height=1)
    bar = gui.ttk.Scrollbar(box, orient="vertical", command=canvas.yview)
    inner = gui.tk.Frame(canvas, bg=bg)
    item = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.configure(yscrollcommand=bar.set)
    canvas.pack(side="left", fill="both", expand=True)

    def sync(e=None):
        h = inner.winfo_reqheight()
        canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), h))
        canvas.itemconfig(item, width=canvas.winfo_width())
        if int(core.px(canvas.cget("height"))) != min(h, most):
            canvas.configure(height=min(h, most))
        if h > most and not bar.winfo_manager():
            bar.pack(side="right", fill="y", padx=(u(4), 0))
        elif h <= most and bar.winfo_manager():
            bar.pack_forget()

    def wheel(e):
        if inner.winfo_reqheight() > canvas.winfo_height():
            canvas.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units")
        return "break"
    inner.bind("<Configure>", sync)
    canvas.bind("<Configure>", sync)
    d.bind("<MouseWheel>", wheel)
    inner.sync = sync
    return box, inner


def paragraphs(d, col, text, wrap):
    """First paragraph as the statement, the rest smaller and quieter."""
    text = str(text).strip("\n")
    head, _, rest = text.partition("\n")
    rest = rest.strip("\n")
    long = len(head) > 130
    label(col, head, 10.5 if long else 12, not long, wraplength=wrap).pack(anchor="w", fill="x")
    if not rest:
        return
    lines = rest.count("\n") + sum(len(x) // 70 for x in rest.split("\n"))
    if lines > 16:
        box, inner = scroller(d, col, u(280), PANEL)
        box.pack(fill="x", pady=(u(8), 0))
        label(inner, rest, 10, fg=DIM, wraplength=wrap - u(16)).pack(anchor="w", fill="x")
        d.after_idle(inner.sync)
    else:
        label(col, rest, 10, fg=DIM, wraplength=wrap).pack(anchor="w", fill="x", pady=(u(8), 0))


def head(d, kind, width, pad=24):
    """Icon on the left; returns the column for the text and its width."""
    row = gui.tk.Frame(d.body, bg=PANEL)
    row.pack(fill="x", padx=u(pad), pady=(u(18), u(20)))
    Icon(row, kind).pack(side="left", anchor="n")
    col = gui.tk.Frame(row, bg=PANEL)
    col.pack(side="left", fill="both", expand=True, padx=(u(16), 0), pady=(u(6), 0))
    d.icon = row.winfo_children()[0]
    return col, u(width) - 2 * u(pad) - u(40) - u(16) - 4


# ------------------------------------------------------------------ windows built by gui.py, taken over
_PLAIN = {"Frame", "Label", "Button", "Checkbutton"}


def _parts(d):
    found, todo = [], list(d._kids)
    while todo:
        w = todo.pop(0)
        found.append(w)
        todo = list(w._kids) + todo
    return found


def _kind(title, text, ask):
    t, m = title.lower(), text.lower()
    if "error" in t or re.search(r"\b(failed|could not|cannot|not completed|already exists|unable|not a valid)\b", m) and not ask:
        return "error"
    if t.startswith("success") or "successfully" in m and not ask:
        return "ok"
    if re.search(r"please select|nothing to import|not found|disabled", m + t) and not ask:
        return "warn"
    return "ask" if ask else "info"


def _danger(title, text):
    """The word for what is lost by going on, e.g. "Delete"; the title counts before the text. Empty: nothing is."""
    m = re.search(r"\b(uninstall|delete|reset|erase|remove)\b", (title + " " + text.split("\n")[0]).lower())
    return m[1].capitalize() if m else ""


def remodel(win, d):
    """Take over a finished message, question or progress window. False: it has other parts and stays as it is."""
    if d._dead or d.__dict__.get("_modern"):
        return True
    parts = _parts(d)
    labels = [w for w in parts if isinstance(w, W.Label) and w.__class__._key == "Label"]
    buttons = [w for w in parts if isinstance(w, W.Button)]
    checks = [w for w in parts if w.__class__._key == "Checkbutton"]
    bars = [w for w in parts if isinstance(w, ttk.Progressbar)]
    if not labels or any(w.__class__._key not in _PLAIN and w not in bars for w in parts):
        return False
    d._modern = True
    if not d._mapped:
        d._wanted = "withdrawn"
    d.config(bg=PANEL)
    old = list(d._kids)
    title = d.title()
    if not buttons:
        _progress(win, d, labels, bars, old)
        return True
    text = "\n\n".join(str(w.cget("text")) for w in labels)
    width = 440 if len(text) < 200 else 500
    focus = d._focus
    for w in old:
        w.pack_forget()
    d.body = gui.tk.Frame(d, bg=PANEL)
    d.body.pack(fill="both", expand=True)
    gui.tk.Frame(d.body, bg=PANEL, width=u(width), height=1).pack()
    ask = len(buttons) > 1
    col, wrap = head(d, _kind(title, text, ask), width)
    paragraphs(d, col, text, wrap)
    for c in checks:
        gui.tk.Checkbutton(col, text=c.cget("text"), variable=c._o["variable"], bg=PANEL, fg=WHITE, activebackground=PANEL,
                           activeforeground=WHITE, selectcolor=GRAY, font=font(10)).pack(anchor="w", pady=(u(14), 0))
    first = "danger" if ask and _danger(title, text) else "primary"
    names = [b.cget("text") for b in buttons]
    if first == "danger" and names[0] == "Yes":
        names[0] = _danger(title, text)         # the button says what it does; gui.py still gets its Yes
    new = footer(d.body, [(names[i], b.invoke, first if i == 0 else "plain") for i, b in enumerate(buttons)])
    (new[buttons.index(focus)] if focus in buttons else new[0]).focus_set()
    close = d.protocol("WM_DELETE_WINDOW")
    if close:
        d.bind("<Escape>", lambda e: close())
    upper = d.__dict__.get("_holder")
    if upper is not None and not upper._dead:
        d.transient(upper)
    fit(win, d)
    return True


def _progress(win, d, labels, bars, old):
    """The label is the one gui.py goes on writing to, so it is moved, not copied."""
    for w in old:
        w.pack_forget()
    width, pad = 440, 24
    d.body = gui.tk.Frame(d, bg=PANEL)
    d.body.pack(fill="both", expand=True)
    gui.tk.Frame(d.body, bg=PANEL, width=u(width), height=1).pack()
    row = gui.tk.Frame(d.body, bg=PANEL)
    row.pack(fill="x", padx=u(pad), pady=(u(18), u(16)))
    Icon(row, "busy").pack(side="left", anchor="n")

    def take(w, into, **pack):
        w.pack(in_=into, **pack)
        w.lift()
    text = labels[0]
    text.config(font=font(11, True), bg=PANEL, fg=WHITE, justify="left", anchor="w",
                wraplength=u(width) - 2 * u(pad) - u(56), pady=0)
    take(text, row, side="left", fill="x", expand=True, padx=(u(16), 0))
    foot = gui.tk.Frame(d.body, bg=PANEL)
    foot.pack(fill="x", padx=u(pad), pady=(0, u(24)))
    if bars:
        if len(labels) > 1:
            labels[1].config(font=font(10.5, True), bg=PANEL)
            take(labels[1], foot, side="right", padx=(u(12), 0))
        take(bars[0], foot, side="left", fill="x", expand=True)
    else:
        Busy(foot).pack(fill="x")
    text.bind("<Configure>", lambda e: d.after_idle(lambda: d._dead or fit(win, d)))
    fit(win, d)


def show_now(d):
    """On screen before the interface has to wait (UAC prompt)."""
    d.update_idletasks()
    end = S.now() + .15
    while not d._dead and not d._paints and S.now() < end:      # Windows first has to announce the new window
        QCoreApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
    if not d._dead:
        d._win.repaint()
        d._win.cloak(False)


# ------------------------------------------------------------------ ESP32-S3
def describe(status, name_boot=True):
    """(text, colour of the light) for the firmware line; the texts are those of gui.py"""
    g = lambda k: getattr(status, k, None) if status else None
    boot = g("otg_only") and not g("firmware_installed")
    if g("bridge_ready"):
        return f"Installed ({g('firmware_version') or ''})", GREEN
    if g("firmware_current"):
        return f"Installed ({g('firmware_version') or ''}, waiting for USB transport)", AMBER
    if g("firmware_update_required"):
        return f"Update required ({g('firmware_version') or 'unknown'} -> {g('expected_version') or 'bundled'})", AMBER
    if g("unverified_candidate"):
        return "Unverified flashing candidate", AMBER
    if g("board_present"):
        if getattr(gui.CONFIG, "esp32_serial_port_mode", "auto") == "manual" and not g("firmware_installed") and not boot:
            return "Selected port did not answer ESP32-S3 firmware status", RED
        return ("Boot mode", ACCENT) if boot else ("Detected, waiting for status", AMBER)
    return "Not installed", "#9A9A9A"


class Esp32Window:
    WIDTH = 540
    reading = threading.Lock()

    def __init__(self, win):
        tk = gui.tk
        self.win, self.status, self.started, self.probing, self.ports = win, None, False, False, {}
        self.loading = True
        try:
            from usb_serial_bridge import ESP32S3_LABEL as name
        except Exception:
            name = "ESP32-S3 CDC"
        self.name = name
        d = self.d = window(win, name, self.WIDTH)
        pad = u(24)
        top = tk.Frame(d.body, bg=PANEL)
        top.pack(fill="x", padx=pad, pady=(u(14), u(16)))
        self.icon = Icon(top, "chip", 44)
        self.icon.pack(side="left")
        col = tk.Frame(top, bg=PANEL)
        col.pack(side="left", padx=(u(14), 0), fill="x", expand=True)
        label(col, name, 14, True).pack(anchor="w")
        self.sub = label(col, "Loading device status...", 10, fg=DIM)
        self.sub.pack(anchor="w")

        self.stage = tk.Frame(d.body, bg=PANEL)
        self.stage.pack(fill="x", padx=pad)
        card = tk.Frame(self.stage, bg=CARD)
        card.pack(fill="x")
        grid = tk.Frame(card, bg=CARD)
        grid.pack(fill="x", padx=u(16), pady=u(8))
        grid.grid_columnconfigure(1, weight=1)
        cells = []
        for i, text in enumerate(("Firmware", "Detected Port", "Flashing Port")):
            label(grid, text, 10.5, fg=DIM).grid(row=i, column=0, sticky="w", padx=(0, u(20)))
            c = tk.Frame(grid, bg=CARD, height=u(40), width=u(200))
            c.pack_propagate(False)
            c.grid(row=i, column=1, sticky="ew")
            cells.append(c)
        self.dot = Dot(cells[0])
        self.dot.pack(side="left", padx=(0, u(8)))
        self.firmware = label(cells[0], "", 10.5, True)
        self.firmware.pack(side="left", fill="x")
        self.port = label(cells[1], "", 10.5, True)
        self.port.pack(side="left", fill="x")
        self.choice = tk.StringVar(value="Auto")
        self.refresh_btn = button(cells[2], "Refresh", self.refresh_ports, pady=u(3), width=8)
        self.refresh_btn.config(font=font(10, True))
        self.refresh_btn.pack(side="right", fill="y", padx=(u(8), 0), pady=u(4))
        slot = tk.Frame(cells[2], bg=CARD)      # only the list waits for the ports; Refresh is there from the start
        slot.pack(side="left", fill="both", expand=True)
        self.combo = gui.ttk.Combobox(slot, textvariable=self.choice, values=["Auto"], state="disabled", width=20,
                                      font=font(10))
        self.combo.pack(side="left", fill="both", expand=True, pady=u(4))
        self.combo.bind("<<ComboboxSelected>>", self.select_port)
        self.bones = [Skeleton(cells[0], .56), Skeleton(cells[1], .34), Skeleton(slot, 1.0, 32)]
        self.again = False

        self.hint = tk.Frame(self.stage, bg=CARD)
        self.hint_bar = tk.Frame(self.hint, bg=AMBER, width=4)
        self.hint_bar.pack(side="left", fill="y", padx=(u(8), 0), pady=u(10))
        self.hint_text = label(self.hint, "", 10, wraplength=u(self.WIDTH) - 2 * pad - u(40))
        self.hint_text.pack(side="left", padx=u(12), pady=u(10))
        tk.Frame(d.body, bg=PANEL, height=u(20)).pack()

        b = footer(d.body, [("Install", lambda: self.choose("install"), "primary"),
                            ("Repair", lambda: self.choose("repair"), "plain"),
                            ("Delete", lambda: self.choose("delete"), "plain"),
                            ("Cancel", self.close, "plain")], 24)
        self.actions = dict(zip(("install", "repair", "delete"), b))
        for k in self.actions.values():
            self.enable(k, False)
        d.protocol("WM_DELETE_WINDOW", self.close)
        d.bind("<Escape>", lambda e: (d.protocol("WM_DELETE_WINDOW") or self.close)())
        d.grab_set()
        fit(win, d)
        threading.Thread(target=self.load, name="esp32-window", daemon=True).start()

    # -- reading, on background threads
    def ui(self, fn):
        try:
            self.win.root.after(0, lambda: self.d._dead or fn())
        except RuntimeError:
            pass

    @staticmethod
    def detect(port=None):
        try:
            from usb_serial_bridge import detect_bridge
            return True, detect_bridge(port, allow_unverified=True)
        except Exception as e:
            log.debug("ESP32-S3 status failed: %s", e)
            return False, None

    @staticmethod
    def list_ports():
        try:
            from usb_serial_bridge import list_bridge_port_candidates
            return list_bridge_port_candidates()
        except Exception as e:
            log.debug("ESP32-S3 port list failed: %s", e)
            return []

    def load(self):
        with self.reading:                      # one window reads at a time; one closed while it waited has nothing to read
            if self.d._dead:
                return
            status, ports = self.detect()[1], self.list_ports()

        def show():
            crossfade(self.d)
            self.loading = False
            for b in self.bones:
                b.destroy()
            self.combo.config(state="readonly")
            self.sub.config(text="Firmware for the ESP32-S3 N16R8 board")
            self.render(status, True)
            self.put_ports(ports)
            if self.again:                      # Refresh was pressed meanwhile: these ports may be older than that
                self.refresh_ports()
            fit(self.win, self.d)
            self.d.after(400, self.told)
            self.d.after(500, self.poll)
        self.ui(show)

    def told(self):
        """The main window learns the state too, once the fade is over."""
        self.publish(self.status)
        self.win.update_driver_buttons_visibility()

    def publish(self, status):
        self.win.esp32s3_bridge_status = status
        self.win.esp32s3_detected = bool(status and getattr(status, "board_present", False))

    def poll(self):
        if self.started:
            return
        if self.probing:
            self.d.after(100, self.poll)
            return
        self.probing = True

        def work():
            ok, status = self.detect()

            def apply():
                self.probing = False
                if self.started:
                    return
                if ok:
                    self.publish(status)
                    self.render(status)
                self.d.after(500, self.poll)
            self.ui(apply)
        threading.Thread(target=work, daemon=True).start()

    def refresh_ports(self):
        self.refresh_btn.config(state="disabled")
        if self.loading:
            self.again = True
            return

        def work():
            ports = self.list_ports()
            self.ui(lambda: (self.put_ports(ports), self.refresh_btn.config(state="normal")))
        threading.Thread(target=work, daemon=True).start()

    def put_ports(self, ports):
        from usb_serial_bridge import format_port_label
        s, C = self.status, gui.CONFIG
        self.ports = {}
        for item in ports:
            ok = bool(s and s.serial_port and s.serial_port.port.upper() == item.port.upper()
                      and getattr(s, "firmware_installed", False))
            self.ports[format_port_label(item, verified=ok)] = item.port
        self.combo["values"] = ["Auto", *self.ports]
        now = "Auto"
        if getattr(C, "esp32_serial_port_mode", "auto") == "manual":
            want = str(getattr(C, "esp32_serial_port", "") or "").upper()
            now = next((k for k, v in self.ports.items() if v.upper() == want), "Auto")
        self.choice.set(now)

    def select_port(self, e=None):
        port = self.ports.get(self.choice.get(), "")
        C = gui.CONFIG
        C.esp32_serial_port_mode = "manual" if port else "auto"
        C.esp32_serial_port = port.upper()
        C.save_config()
        self.probing = True

        def work():
            _, status = self.detect(port or None)

            def apply():
                self.probing = False
                if not self.started:
                    self.publish(status)
                    self.render(status)
            self.ui(apply)
        threading.Thread(target=work, daemon=True).start()

    # -- showing
    def render(self, status, first=False):
        self.status = status
        otg, boot = self.modes()
        text, color = describe(status)
        port = status.serial_port.port if status and status.serial_port else "CH343/COM not detected"
        hint = ("OTG Boot mode detected — ready to install firmware.", GREEN) if boot else (
            "OTG port detected (firmware running). Please enter Boot mode first:\n"
            "Hold BOOT, tap RESET once, release BOOT — then click Install.", AMBER) if otg else ("", AMBER)
        state = text, color, port, hint
        if state == getattr(self, "shown", None):
            return
        self.shown = state
        if not first:
            crossfade(self.d, .16)
        self.firmware.config(text=text)
        self.dot.set(color)
        self.port.config(text=port)
        self.hint_text.config(text=hint[0])
        self.hint_bar.config(bg=hint[1])
        if hint[0]:
            self.hint.pack(fill="x", pady=(u(10), 0))
        else:
            self.hint.pack_forget()
        for k in ("install", "repair"):
            self.enable(self.actions[k], boot or not otg)
        self.enable(self.actions["delete"], True)
        if not first:
            fit(self.win, self.d)

    def enable(self, b, on):
        b.config(state="normal" if on else "disabled", bg=BLUE if on and b is self.actions["install"] else GRAY)

    def modes(self):
        otg = bool(self.status and getattr(self.status, "otg_only", False))
        return otg, otg and not getattr(self.status, "firmware_installed", False)

    def clear(self):
        for w in self.stage.winfo_children():
            w.pack_forget()
        foot = self.d.body.foot
        foot.pack_forget()

    def choose(self, action):
        from tkinter import messagebox
        if self.loading or self.started:
            return
        if action == "delete" and not messagebox.askyesno(self.name, "Erase ESP32-S3 N16R8 firmware?", parent=self.d):
            return
        if self.d._dead:
            return
        otg, boot = self.modes()
        if otg and not boot and action in ("install", "repair"):
            self.result(False, "ESP32 is not in Boot mode — firmware cannot be installed.\n\nTo enter Boot mode:\n"
                               "  1. Hold the BOOT button\n  2. Tap RESET once, then release BOOT\n"
                               "  3. Wait for Status to show \"Boot\", then click Install")
            return
        self.started = True
        d, tk = self.d, gui.tk
        crossfade(d, .18)
        self.clear()
        self.icon.kind = "busy"
        self.sub.config(text="Do not unplug the board")
        info = label(self.stage, {"install": "Installing", "repair": "Repairing", "delete": "Deleting"}[action]
                     + " firmware...", 11, True, wraplength=u(self.WIDTH) - u(48))
        info.pack(anchor="w", fill="x", pady=(u(4), u(12)))
        row = tk.Frame(self.stage, bg=PANEL)
        row.pack(fill="x")
        value = tk.DoubleVar(value=0)
        percent = label(row, "0%", 11, True, width=5, anchor="e")
        percent.pack(side="right")
        gui.ttk.Progressbar(row, orient="horizontal", mode="determinate", maximum=100, variable=value).pack(
            side="left", fill="x", expand=True)
        d.protocol("WM_DELETE_WINDOW", lambda: None)
        fit(self.win, d)

        def go():
            run = self.win._run_flash_in_dialog
            if "blocked" in getattr(run, "__qualname__", ""):
                self.result(False, "Firmware changes are switched off in this test version.")
                return
            run(action, self.status, d, info, value, percent, self.result)
        d.after(260, go)                       # after the fade: closing the serial port holds the interface for a moment

    def result(self, ok, message):
        d = self.d
        if d._dead:
            return
        self.started = True
        crossfade(d, .2)
        for w in d.body.winfo_children():
            w.destroy()
        gui.tk.Frame(d.body, bg=PANEL, width=u(self.WIDTH), height=1).pack()
        col, wrap = head(d, "ok" if ok else "error", self.WIDTH)
        paragraphs(d, col, message, wrap)
        footer(d.body, [("Close", self.close, "primary")])[0].focus_set()
        d.protocol("WM_DELETE_WINDOW", self.close)
        fit(self.win, d)

    def close(self):
        d = self.d
        self.win._esp32s3_waiting_for_removal = False
        resume = getattr(d, "_esp32s3_resume_after_close", None)
        if resume is not None:
            d._esp32s3_resume_after_close = None
            resume()
        if not d._dead:
            d.grab_release()
            d.destroy()


# ------------------------------------------------------------------ the other windows with a layout of their own
def ask_text(self, title, prompt, initialvalue=""):
    d = window(self, title, 420)
    result = [None]
    label(d.body, prompt, 12, True, wraplength=u(372)).pack(anchor="w", padx=u(24), pady=(u(16), u(10)))
    e = gui.tk.Entry(d.body, font=font(12), bg=GRAY, fg=WHITE, insertbackground=WHITE, justify="left", bd=u(7), relief="flat")
    e.pack(fill="x", padx=u(24), pady=(0, u(22)))
    if initialvalue:
        e.insert(0, initialvalue)
        e.select_range(0, "end")

    def ok(event=None):
        result[0] = e.get()
        d.destroy()

    def cancel(event=None):
        d.destroy()
    footer(d.body, [("OK", ok, "primary"), ("Cancel", cancel, "plain")])
    d.update_idletasks()
    row = [w for f in d.body.winfo_children() for w in (f, *f.winfo_children(), *(k for c in f.winfo_children() for k in c.winfo_children()))]
    more = max([b.winfo_reqheight() for b in row if b.winfo_class() == "Button"], default=0) - e.winfo_reqheight()
    e.pack_configure(ipady=max(0, more) / 2)       # as high as the buttons below
    e.bind("<Return>", ok)
    d.bind("<Escape>", cancel)
    d.grab_set()
    e.focus_set()
    fit(self, d)
    self.root.wait_window(d)
    return result[0]


def _app_name(path):
    name = os.path.basename(path)
    try:
        import win32api
        lang, page = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")[0]
        desc = win32api.GetFileVersionInfo(path, "\\StringFileInfo\\%04X%04X\\FileDescription" % (lang, page))
        if desc and len(desc) < len(name):
            name = desc
    except Exception:
        pass
    return name[:-4] if name.lower().endswith(".exe") else name


def assigned_apps(self):
    tk = gui.tk
    d = window(self, "Assigned Apps", 460)
    profile = getattr(gui.CONFIG, "active_profile", "")
    label(d.body, "Assigned Apps", 14, True).pack(anchor="w", padx=u(24), pady=(u(12), 0))
    label(d.body, f"These apps switch to the profile \"{profile}\".", 10, fg=DIM, wraplength=u(412)).pack(
        anchor="w", padx=u(24), pady=(u(2), u(12)))
    box, inner = scroller(d, d.body, u(300), PANEL)
    box.pack(fill="x", padx=u(24), pady=(0, u(20)))

    def fill(first=False):
        if not first:
            crossfade(d, .16)
        for c in inner.winfo_children():
            c.destroy()
        apps = self.get_profile_assigned_apps(getattr(gui.CONFIG, "active_profile", ""))
        for i, app in enumerate(apps):
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", pady=(0 if i == 0 else u(6), 0))
            cell = tk.Frame(row, bg=CARD, width=u(30), height=u(30))
            cell.pack(side="right", padx=u(8), pady=u(7))
            x = tk.Button(cell, text="X", bg=GRAY, activebackground="#FF4444", fg=WHITE, font=font(9, True), bd=0, relief="flat",
                          command=lambda i=i: (self.on_remove_assigned_app(i), fill()))
            x.place(x=0, y=0, relwidth=1, relheight=1)
            label(row, _app_name(app.get("path", "")), 11, True).pack(side="left", fill="x", expand=True, padx=(u(14), 0))
            gui.Tooltip(row.winfo_children()[-1], lambda p=app.get("path", ""): p)
        if not apps:
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x")
            label(row, "No apps assigned yet. Press Add to choose one.", 10.5, fg=DIM, anchor="center").pack(
                fill="x", pady=u(24))
        d.update_idletasks()
        inner.sync()
        fit(self, d)

    def add():
        d.grab_release()
        self.on_add_assigned_app()
        if not d._dead:
            fill()
            d.grab_set()
    footer(d.body, [("Add", add, "primary"), ("Close", d.destroy, "plain")])
    d.bind("<Escape>", lambda e: d.destroy())
    d.grab_set()
    fill(True)


def profile_checklist(self, title, profile_names, action_text, show_keep_current=False, show_calibration=True,
                      calibration_confirm_message=None):
    tk = gui.tk
    d = window(self, title, 420)
    names = list(profile_names)
    result = {"selected": None, "keep": None, "calibration": None}
    size = u(34)

    def row(parent, text, on, command, bold=False, bg=CARD):
        """The whole row works as the check box."""
        f = tk.Frame(parent, bg=bg)
        cell = tk.Frame(f, bg=bg, width=size, height=size)
        cell.pack(side="right", padx=(0, u(8)), pady=u(3))
        b = tk.Button(cell, text="V" if on else "", font=font(11, True), bg=GRAY, fg=WHITE, relief="flat", bd=0)
        b.place(x=0, y=0, width=size, height=size)
        t = label(f, text, 10.5, bold)
        t.pack(side="left", fill="both", expand=True, padx=(u(14), u(8)))
        b.on = on

        def put(v):
            b.on = v
            b.config(text="V" if v else "")

        def flip():
            put(not b.on)
            command and command()
        b.put = put
        b.config(command=flip)
        for w in (f, t):
            w.bind("<Button-1>", lambda e: flip())
        f.box, f.text = b, t
        return f

    label(d.body, title, 14, True).pack(anchor="w", padx=u(24), pady=(u(12), u(10)))
    boxes = {}
    all_row = row(d.body, "Select All", True, lambda: [b.put(all_row.box.on) for b in boxes.values()], True, PANEL)
    all_row.pack(fill="x", padx=u(24), pady=(0, u(4)))
    card = tk.Frame(d.body, bg=CARD)
    card.pack(fill="x", padx=u(24))
    box, inner = scroller(d, card, (size + 2 * u(3)) * 8, CARD)
    box.pack(fill="x", padx=u(2), pady=u(6))
    for n in names:
        r = row(inner, n, True, lambda: all_row.box.put(bool(names) and all(b.on for b in boxes.values())))
        r.pack(fill="x")
        boxes[n] = r.box
        gui.Tooltip(r.text, lambda n=n: n)
    keep = calibration = None
    if show_keep_current or show_calibration:
        extra = tk.Frame(d.body, bg=CARD)
        extra.pack(fill="x", padx=u(24), pady=(u(12), 0))
        if show_keep_current:
            keep = row(extra, "Keep Current Profiles", True, None)
            keep.pack(fill="x", padx=u(2), pady=(u(6), 0 if show_calibration else u(6)))
        if show_calibration:
            calibration = row(extra, f"{action_text} Controller Related Data", True, None)
            calibration.pack(fill="x", padx=u(2), pady=(0 if show_keep_current else u(6), u(6)))
    tk.Frame(d.body, bg=PANEL, height=u(20)).pack()

    def act():
        chosen = [n for n in names if boxes[n].on]
        cal = calibration.box.on if calibration is not None else False
        if not chosen and not cal:
            self.custom_messagebox(title, "Please select at least one profile" + (
                " or Controller Related Data." if calibration is not None else "."), type="warning")
            return
        if cal and calibration_confirm_message and not self.custom_messagebox(
                title, calibration_confirm_message, type="yesno", confirm_text="Proceed", cancel_text="Cancel"):
            calibration.box.put(False)
            return
        result.update(selected=chosen, keep=keep.box.on if keep is not None else None, calibration=cal)
        d.destroy()
    footer(d.body, [(action_text, act, "primary"), ("Cancel", d.destroy, "plain")])
    d.bind("<Escape>", lambda e: d.destroy())
    d.protocol("WM_DELETE_WINDOW", d.destroy)
    d.update_idletasks()
    inner.sync()
    d.grab_set()
    fit(self, d)
    self.root.wait_window(d)
    return result["selected"], result["keep"], result["calibration"]


def _hidhide_options(self, d):
    """Its buttons change while it is open, so the window keeps its parts and only their places change."""
    info, choices, close = list(d._kids)[:3]
    d._modern = True
    d.config(bg=PANEL)
    width = 460
    row = gui.tk.Frame(d, bg=PANEL)
    row.pack(before=info, fill="x", padx=u(24), pady=(u(14), u(10)))
    gui.tk.Frame(d, bg=PANEL, width=u(width), height=1).pack(before=row)
    Icon(row, "pad", 44).pack(side="left")
    label(row, "HidHide", 14, True).pack(side="left", padx=(u(14), 0))
    info.config(font=font(10.5), bg=PANEL, wraplength=u(width - 48))
    info.pack_configure(padx=u(24), pady=(0, u(18)), anchor="w")
    choices.pack_configure(fill="x", padx=u(20), pady=(0, u(8)))
    for f in (*choices._kids, close):
        f.config(bg=PANEL)
        b = f._kids[0]
        b.config(font=font(10.5, True), pady=u(7))
        b.pack_configure(padx=0, pady=0, fill="x")
        if f is not close:
            f.pack_configure(padx=u(4), expand=True, fill="x")
    close.pack_configure(fill="x", padx=u(24), pady=(0, u(18)))
    d.bind("<Escape>", lambda e: d.destroy())
    fit(self, d)


def _trigger_wizard(Base):
    class Wizard(Base):
        """The steps and what they store are those of gui.py; the window shows both triggers live."""

        def __init__(self, root, gc_controller):
            tk, win = gui.tk, gui._dialogs["win"]
            self.root, self.gc_controller, self.step = root, gc_controller, 0
            self.min_l = self.min_r = 36
            self.bump_l = self.bump_r = 190
            self.max_l = self.max_r = 240
            d = self.window = window(win, "GameCube Trigger Calibration", 480)
            d.attributes("-topmost", True)
            self.dots = tk.Frame(d.body, bg=PANEL)
            self.dots.pack(fill="x", padx=u(24), pady=(u(14), u(14)))
            for i in range(5):
                self.dots.grid_columnconfigure(i, weight=1, uniform="s")
                tk.Frame(self.dots, bg="#3A3A3C", height=4).grid(row=0, column=i, sticky="ew", padx=u(3))
            self.title_label = label(d.body, "Step 1: Base State", 14, True)
            self.title_label.pack(anchor="w", padx=u(24))
            self.desc_label = label(d.body, "Release both triggers completely and wait a moment.\nThen click Next.", 10.5,
                                    fg=DIM, wraplength=u(432), height=3, anchor="nw")
            self.desc_label.pack(anchor="w", fill="x", padx=u(24), pady=(u(4), u(8)))
            card = tk.Frame(d.body, bg=CARD)
            card.pack(fill="x", padx=u(24), pady=(0, u(20)))
            card.grid_columnconfigure(1, weight=1)
            self.meters = []
            for i, n in enumerate("LR"):
                gap = (u(14), u(5)) if i == 0 else (u(5), u(14))
                label(card, n, 11, True).grid(row=i, column=0, padx=(u(16), u(12)), pady=gap)
                m = Meter(card)
                m.grid(row=i, column=1, sticky="ew", pady=gap)
                v = label(card, "0", 10.5, True, width=4, anchor="e")
                v.grid(row=i, column=2, padx=(u(8), u(16)), pady=gap)
                self.meters.append((m, v))
            self.val_label = label(d, "")                # written to by gui.py, not shown
            self.cancel_btn, self.next_btn = footer(d.body, [("Cancel", self.close, "plain"), ("Next", self.on_next, "primary")])
            d.protocol("WM_DELETE_WINDOW", self.close)
            d.bind("<Escape>", lambda e: self.close())
            fit(win, d)
            self.update_loop()

        def update_loop(self):
            super().update_loop()
            if self.window._dead:
                return
            x = getattr(self.gc_controller, "last_input_data", None)
            if x:
                s = self.step
                for (m, v), raw, on, top in zip(self.meters, (x.left_trigger_raw, x.right_trigger_raw), (s in (0, 1, 2), s in (0, 3, 4)),
                                                ((0, self.bump_l, self.max_l, 0, 0)[s], (0, 0, 0, self.bump_r, self.max_r)[s])):
                    m.set(raw, top, on)
                    if v.cget("text") != str(raw):
                        v.config(text=str(raw))
            for i, f in enumerate(self.dots._kids):
                c = "#20BAF4" if i <= self.step else "#3A3A3C"
                if f.cget("bg") != c:
                    f.config(bg=c)
    Wizard.__name__ = Base.__name__
    return Wizard


# ------------------------------------------------------------------ connection
def install(app):
    global gui
    gui = app
    C, tk = gui.ControllerWindow, gui.tk
    state = gui._dialogs = {"win": None}
    init = C.init_interface

    def init_interface(self, *a, **k):
        state["win"] = self
        return init(self, *a, **k)
    C.init_interface = init_interface

    # windows of gui.py: taken over at the moment gui.py starts to wait for them
    wait = core.Misc.wait_window

    def wait_window(self, w=None):
        win = state["win"]
        if win is not None and self is win.root and isinstance(w, W.Toplevel):
            take(win, w)
        return wait(self, w)
    core.Misc.wait_window = wait_window

    def take(win, d):
        try:
            if not remodel(win, d):
                show(win, d)
        except Exception:
            log.exception("new layout failed for %s", d.title())
            show(win, d)

    center = C.center_window_on_root

    def show(win, d):
        """with the layout and size of gui.py"""
        size = d.__dict__.pop("_old_size", None)
        if size and not d._dead:
            d._modern = True
            d.deiconify()
            center(win, d, *size)

    def center_window_on_root(self, d, w, h):
        if d._kids or d.__dict__.get("_modern"):
            return center(self, d, w, h)
        d.withdraw()                                # empty so far: shown when it is complete
        d._old_size = w, h
        d.after_idle(lambda: d._dead or d.__dict__.get("_modern") or take(self, d))
    C.center_window_on_root = center_window_on_root

    launch = C._launch_elevated

    def _launch_elevated(self, *a, **k):
        d = k.get("progress_win")
        if d is not None and not d._dead:
            take(self, d)
            show_now(d)
        process = launch(self, *a, **k)
        if process and d is not None and not d._dead:
            d.grab_set()            # given up for the question of Windows; until the end X on the main window waits
        return process
    C._launch_elevated = _launch_elevated

    # a dialog opened from a dialog gives the input back to it
    def nested(name):
        f = getattr(C, name)

        def g(self, *a, **k):
            if threading.current_thread() is not threading.main_thread():
                return f(self, *a, **k)
            upper = _holder()
            made = tk.Toplevel.__init__

            def first(d, *b, **c):
                tk.Toplevel.__init__ = made
                made(d, *b, **c)
                d._holder = upper
            tk.Toplevel.__init__ = first
            try:
                return f(self, *a, **k)
            finally:
                tk.Toplevel.__init__ = made
                if upper is not None and not upper._dead:
                    upper.grab_set()
                    upper._win.activateWindow()
        g.__name__ = name
        setattr(C, name, g)
    C.custom_askstring = ask_text
    for n in ("show_centered_dialog", "custom_messagebox", "custom_askstring", "_confirm_power_saving_mode"):
        nested(n)
    C.on_esp32s3_btn_clicked = lambda self: Esp32Window(self) and None
    C.open_assigned_apps_popup = assigned_apps
    C._open_profile_checklist_dialog = profile_checklist

    prompt = C._show_boot_mode_prompt

    def _show_boot_mode_prompt(self, *a, **k):
        old = list(core._tops)
        prompt(self, *a, **k)
        for d in core._tops:
            if d not in old:
                take(self, d)
    C._show_boot_mode_prompt = _show_boot_mode_prompt

    usb = C.on_wired_usb_driver_button

    def on_wired_usb_driver_button(self):
        old = list(core._tops)
        usb(self)
        for d in list(core._tops):
            if d not in old and not d._dead and d.title() == "HidHide" and not d.__dict__.get("_modern"):
                _hidhide_options(self, d)
    C.on_wired_usb_driver_button = on_wired_usb_driver_button
    gui.GCTriggerCalibrationWizard = _trigger_wizard(gui.GCTriggerCalibrationWizard)
    _messages(state)


def _messages(state):
    """tkinter.messagebox: the same questions and answers, in a window of this program instead of one of Windows"""
    mb = sys.modules["tkinter.messagebox"]

    def replace(name, buttons, answers, default):
        old = getattr(mb, name)

        def show(title=None, message=None, **o):
            win = state["win"]
            if win is None or win.root._dead or getattr(win, "is_quitting", False):
                return old(title, message, **o)
            text = str(message or "") + (f"\n\n{o['detail']}" if o.get("detail") else "")
            return answers[win.show_centered_dialog(str(title or " "), text, buttons, default)]
        setattr(mb, name, show)
    for n in ("showinfo", "showwarning", "showerror"):
        replace(n, ("OK",), {"OK": "ok"}, "OK")
    # No has the focus, and closing the window means No
    replace("askyesno", ("Yes", "No"), {"Yes": True, "No": False}, "No")
    replace("askquestion", ("Yes", "No"), {"Yes": "yes", "No": "no"}, "No")
