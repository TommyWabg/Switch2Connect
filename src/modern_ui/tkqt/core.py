"""Windowless widget tree with Tk semantics, composited by Qt.

Every widget is a plain Python node. A top-level window is one Qt widget that lays out and
paints its whole tree into a single back buffer, so the screen only ever shows finished
frames. Geometry and drawing follow the Tk 8.6 algorithms to keep the layout identical.
"""
import ctypes
import heapq
import itertools
import json
import os
import re
import sys
import threading
import time
import traceback
import weakref
from collections import deque

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QIcon, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QWidget

from . import font as tkfont
from . import gdi
from .font import splitlist, tolist


quiet = False        # True while a window must open without taking the focus from another program

class TclError(Exception):
    pass


user32 = ctypes.windll.user32
app = None
_main = threading.get_ident()
_default_root = None
_in_mainloop = False
_loop_runs = 0

# ------------------------------------------------------------------ colours

_SYS = {"SystemButtonFace": 15, "SystemButtonText": 18, "SystemWindowFrame": 6, "SystemWindow": 5,
        "SystemWindowText": 8, "SystemHighlight": 13, "SystemHighlightText": 14, "SystemDisabledText": 17,
        "SystemScrollbar": 0}
_col = {}
_qcol = {}


def rgb(name):
    v = _col.get(name)
    if v is None:
        if isinstance(name, int):
            return name
        if name in _SYS:
            v = gdi.sys_color(_SYS[name])
        else:
            c = QColor(str(name))
            if not c.isValid():
                raise TclError(f'unknown color name "{name}"')
            v = c.rgb() & 0xffffff
        _col[name] = v
    return v


def qc(v):
    c = _qcol.get(v)
    if c is None:
        c = _qcol[v] = QColor(v >> 16, v >> 8 & 255, v & 255)
    return c


_shadow = {}


def shadows(bg):
    s = _shadow.get(bg)
    if s is None:
        if bg == gdi.sys_color(15):
            s = _shadow[bg] = (gdi.sys_color(20), gdi.sys_color(16))
            return s
        M = 65535
        ch = [(bg >> n & 255) * 257 for n in (16, 8, 0)]
        r, g, b = ch
        if r * .5 * r + g * 1.0 * g + b * .28 * b < M * .05 * M:
            d = [(M + 3 * c) // 4 for c in ch]
        else:
            d = [60 * c // 100 for c in ch]
        if g > M * .95:
            l = [90 * c // 100 for c in ch]
        else:
            l = [max(min(14 * c // 10, M), (M + c) // 2) for c in ch]
        f = lambda t: (t[0] >> 8) << 16 | (t[1] >> 8) << 8 | t[2] >> 8
        s = _shadow[bg] = (f(l), f(d))
    return s


def draw_relief(p, bg, x, y, w, h, bd, relief):
    if bd <= 0 or w <= 0 or h <= 0:
        return
    if relief == "solid":
        layers = [(bd, 0, 0)]
    elif relief == "flat":
        layers = [(bd, bg, bg)]
    else:
        light, dark = shadows(bg)
        face = bg == gdi.sys_color(15)
        light2, dark2 = (gdi.sys_color(22), gdi.sys_color(21)) if face else (bg, 0)
        # outer and inner half, each (top/left, bottom/right), as Tk draws them on Windows
        one, two = {"raised": ((light, dark2), (light2, dark)), "sunken": ((dark, light), (dark2, light2)),
                    "groove": ((dark, light), (light, dark))}.get(relief, ((light, dark), (dark, light)))
        layers = [(bd - bd // 2, *one), (bd // 2, *two)]
    for n, tl, br in layers:
        if n <= 0:
            return
        n = min(n, w, h)
        p.fillRect(x, y, w, n, qc(tl))
        p.fillRect(x, y + n, n, h - n, qc(tl))
        if tl == br:
            p.fillRect(x + n, y + h - n, w - n, n, qc(br))
            p.fillRect(x + w - n, y + n, n, h - 2 * n, qc(br))
        else:
            for i in range(n):
                p.fillRect(x + i, y + h - 1 - i, w - i, 1, qc(br))
                p.fillRect(x + w - 1 - i, y + i, 1, h - i, qc(br))
        x += n
        y += n
        w -= 2 * n
        h -= 2 * n
        if w <= 0 or h <= 0:
            return


# ------------------------------------------------------------------ distances

_UNIT = {"p": 4 / 3, "c": 96 / 2.54, "m": 96 / 25.4, "i": 96}


def px(v):
    if type(v) is int:
        return v
    if v is None or v == "":
        return 0
    if isinstance(v, float):
        return int(v + .5) if v >= 0 else int(v - .5)
    s = str(v).strip()
    try:
        return px(float(s))
    except ValueError:
        try:
            return px(float(s[:-1]) * _UNIT[s[-1]])
        except (KeyError, ValueError):
            raise TclError(f'bad screen distance "{v}"') from None


def pad2(v):
    if type(v) is int:
        return v, v
    if isinstance(v, str):
        v = splitlist(v)
    if isinstance(v, (tuple, list)):
        if len(v) == 1:
            return px(v[0]), px(v[0])
        if len(v) != 2:
            raise TclError(f'bad pad value "{v}"')
        return px(v[0]), px(v[1])
    return px(v), px(v)


def boolean(v):
    return v not in (0, "0", False, "false", "no", "off", None, "", "none")


# ------------------------------------------------------------------ scheduler

class Scheduler(QObject):
    """after / after_idle / cross-thread calls on one Qt timer and one posted event."""
    CALL = QEvent.Type(QEvent.registerEventType())

    def __init__(self):
        super().__init__()
        self.heap, self.live = [], {}
        self.seq = itertools.count(1)
        self.idle = deque()
        self.calls = deque()
        self.lock = threading.Lock()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.fire)
        self.posted = False

    def after(self, ms, fn):
        i = f"after#{next(self.seq)}"
        when = time.perf_counter() + max(0, float(ms)) / 1000
        self.live[i] = fn
        heapq.heappush(self.heap, (when, int(i[6:]), i))
        self.arm()
        return i

    def arm(self):
        while self.heap and self.heap[0][2] not in self.live:
            heapq.heappop(self.heap)
        if self.heap:
            d = self.heap[0][0] - time.perf_counter()
            self.timer.start(max(0, int(d * 1000 + .999)))
        else:
            self.timer.stop()

    def fire(self):
        now = time.perf_counter()
        try:
            while self.heap and self.heap[0][0] <= now + .0002:
                fn = self.live.pop(heapq.heappop(self.heap)[2], None)
                if fn:
                    self.arm()      # fn may open a dialog and wait in it: the other timers keep going meanwhile
                    run(fn)
        finally:
            self.arm()
            self.wake()

    def after_idle(self, fn):
        i = f"after#{next(self.seq)}"
        self.live[i] = fn
        self.idle.append(i)
        self.wake()
        return i

    def cancel(self, i):
        self.live.pop(i, None)

    def wake(self):
        """Run idle work (layout, idle callbacks) once the current event is finished."""
        if not self.posted:
            self.posted = True
            QCoreApplication.postEvent(self, QEvent(self.CALL), -1)

    def call(self, fn, wait=True):
        """Run fn on the UI thread; used when a worker thread touches a widget."""
        if not wait:
            self.calls.append((fn, None, None))
            QCoreApplication.postEvent(self, QEvent(self.CALL))
            return None
        if not _in_mainloop:
            end = time.monotonic() + 1
            while not _in_mainloop and time.monotonic() < end:
                time.sleep(.01)
            if not _in_mainloop:
                raise RuntimeError("main thread is not in main loop")
        done, box = threading.Event(), []
        self.calls.append((fn, done, box))
        QCoreApplication.postEvent(self, QEvent(self.CALL))
        while not done.wait(.5):
            if not _in_mainloop:
                raise RuntimeError("main thread is not in main loop")
        if box[0]:
            raise box[1]
        return box[1]

    def event(self, e):
        if e.type() != self.CALL:
            return super().event(e)
        self.posted = False
        while self.calls:
            fn, done, box = self.calls.popleft()
            if done is None:
                run(fn)
                continue
            try:
                r = fn()
                box += [False, r]
            except BaseException as ex:
                box += [True, ex]
            done.set()
        self.run_idle()
        return True

    def run_idle(self):
        flush_layout()
        for _ in range(len(self.idle)):
            if not self.idle:
                break
            fn = self.live.pop(self.idle.popleft(), None)
            if fn:
                run(fn)
        flush_layout()


sched = None


def run(fn):
    try:
        return fn()
    except SystemExit:
        raise
    except Exception:
        r = _default_root
        if r is not None:
            r.report_callback_exception(*sys.exc_info())
        else:
            traceback.print_exc()


def flush_layout():
    for t in list(_tops):
        t._flush()


_tops = []

# ------------------------------------------------------------------ variables

_vars = weakref.WeakValueDictionary()       # a variable nobody uses any more goes away, as in tkinter


class Variable:
    _default = ""
    _n = 0

    def __init__(self, master=None, value=None, name=None):
        self._name = name or f"PY_VAR{Variable._n}"
        Variable._n += 1
        self._traces = []
        self._watch = []
        self._v = self._default if value is None else value
        _vars[self._name] = self

    def __del__(self):
        if _vars.get(self._name) is self:
            _vars.pop(self._name, None)

    def __str__(self):
        return self._name

    def set(self, value):
        if threading.get_ident() != _main:
            return sched.call(lambda: self.set(value))
        self._v = value
        for w in list(self._watch):
            w()
        for i, (mode, cb) in list(self._traces):
            if mode == "write":
                run(lambda: cb(self._name, "", "write"))
    initialize = set

    def _raw(self):
        return self._v

    def get(self):
        return self._v

    def trace_add(self, mode, callback):
        Variable._n += 1
        i = f"trace{Variable._n}"
        modes = (mode,) if isinstance(mode, str) else mode
        for m in modes:
            self._traces.append((i, (m, callback)))
        return i

    def trace_remove(self, mode, cbname):
        self._traces = [t for t in self._traces if t[0] != cbname]

    def trace_info(self):
        return [((m,), i) for i, (m, _) in self._traces]


class StringVar(Variable):
    def get(self):
        v = self._v
        return v if isinstance(v, str) else fmt(v)


class IntVar(Variable):
    _default = 0

    def get(self):
        try:
            return int(self._v)
        except (TypeError, ValueError):
            try:
                return int(float(self._v))
            except (TypeError, ValueError):
                raise TclError(f'expected floating-point number but got "{self._v}"') from None


class DoubleVar(Variable):
    _default = 0.0

    def get(self):
        try:
            return float(self._v)
        except (TypeError, ValueError):
            raise TclError(f'expected floating-point number but got "{self._v}"') from None


class BooleanVar(Variable):
    _default = False

    def get(self):
        return boolean(self._v)


def getvar(name):
    v = _vars.get(str(name))
    if v is None:
        v = Variable(name=str(name))
        _implicit.append(v)
    return v


_implicit = []


def fmt(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


# ------------------------------------------------------------------ images

_images = {}


class PhotoImage:
    _n = 0

    def __init__(self, name=None, cnf=None, master=None, file=None, data=None, image=None, size=None, **kw):
        PhotoImage._n += 1
        # PIL.ImageTk passes the picture as first positional argument.
        if name is not None and not isinstance(name, str):
            image, name = name, None
        self.name = name or f"pyimage{PhotoImage._n}"
        if image is not None:
            im = image.convert("RGBA")
            from PySide6.QtGui import QImage
            q = QImage(im.tobytes("raw", "RGBA"), im.width, im.height, im.width * 4, QImage.Format_RGBA8888)
            self.pix = QPixmap.fromImage(q)
        elif file is not None:
            self.pix = QPixmap(str(file))
            if self.pix.isNull():
                raise TclError(f'couldn\'t open "{file}": no such file or directory')
        else:
            self.pix = QPixmap(*(size or (int(kw.get("width") or 1), int(kw.get("height") or 1))))
            self.pix.fill(Qt.transparent)
            if data is not None:
                import base64
                self.pix.loadFromData(base64.b64decode(data))
        import weakref
        _images[self.name] = weakref.ref(self)

    def __str__(self):
        return self.name

    def width(self):
        return self.pix.width()

    def height(self):
        return self.pix.height()

    def __del__(self):
        _images.pop(self.name, None)


def find_image(v):
    if v is None or v == "":
        return None
    if isinstance(v, PhotoImage):
        return v
    r = _images.get(str(v))
    im = r() if r else None
    if im is None:
        raise TclError(f'image "{v}" doesn\'t exist')
    return im


# ------------------------------------------------------------------ events

class Event:
    num = delta = state = keycode = "??"
    keysym = char = keysym_num = "??"
    width = height = "??"
    send_event = False

    def __init__(self, type, widget, x=0, y=0, x_root=0, y_root=0, **kw):
        self.type, self.widget, self.x, self.y, self.x_root, self.y_root = type, widget, x, y, x_root, y_root
        self.time = int(time.monotonic() * 1000) & 0xffffffff
        self.__dict__.update(kw)

    def __repr__(self):
        return f"<{self.type} event {self.widget}>"


_TYPES = {"Key": "KeyPress", "Button": "ButtonPress"}
_NAMES = {"KeyPress", "KeyRelease", "ButtonPress", "ButtonRelease", "Motion", "Enter", "Leave", "MouseWheel",
          "FocusIn", "FocusOut", "Configure", "Destroy", "Map", "Unmap", "Expose", "Visibility", "Activate",
          "Deactivate"}
_MODS = {"Shift": 1, "Lock": 2, "Control": 4, "Alt": 0x20000, "Mod1": 8, "M1": 8, "B1": 256, "Button1": 256,
         "B2": 512, "Button2": 512, "B3": 1024, "Button3": 1024, "Double": 0, "Any": 0}
_seq = {}


def parse_seq(s):
    r = _seq.get(s)
    if r is not None:
        return r
    if s.startswith("<<") and s.endswith(">>"):
        r = ("Virtual", s, 0)
    elif s.startswith("<") and s.endswith(">"):
        parts = [x for x in re.split(r"-(?=.)|\s+", s[1:-1]) if x] or ["minus"]
        mods, typ, det = 0, None, None
        for i, a in enumerate(parts):
            t = _TYPES.get(a, a)
            if typ is None and a in _MODS and i < len(parts) - 1:
                mods |= _MODS[a]
            elif typ is None and t in _NAMES:
                typ = t
            else:
                det = a
        if typ is None:
            typ = "ButtonPress" if det and det.isdigit() and det in "12345" else "KeyPress"
        if det is not None and typ.startswith("Button"):
            det = int(det)
        r = (typ, det, mods)
    elif len(s) == 1:
        r = ("KeyPress", s, 0)
    else:
        raise TclError(f'bad event type or keysym "{s}"')
    _seq[s] = r
    return r


_bindings = {}  # tag -> {(type, detail, mods): [(id, func)]}
_bid = itertools.count(1)
_firing, _unbound = [0], set()      # events being delivered; what was unbound meanwhile and must not run any more


def add_binding(tag, seq, func, add):
    key = parse_seq(seq)
    d = _bindings.setdefault(tag, {})
    if func is None:
        return tuple(f"<{k[0]}>" for k in d)
    i = f"{next(_bid)}{getattr(func, '__name__', 'cb')}"
    if add:
        d.setdefault(key, []).append((i, func))
    else:
        d[key] = [(i, func)]
    return i


def fire(widget, type, detail=None, state=0, ev=None):
    """Deliver through the bindtags: one most specific binding per tag, "break" stops.

    As in Tk, all are looked up before the first one runs: one that is added meanwhile waits for the next event."""
    if ev is None:
        ev = Event(type, widget)
    todo = []
    for tag in widget._tags():
        d = _bindings.get(tag)
        if not d:
            continue
        best, score = None, -1
        for (t, det, mods), lst in d.items():
            if t != type or (det is not None and det != detail) or mods & ~state & 0x2ffff:
                continue
            sc = (100 if det is not None else 0) + bin(mods).count("1")
            if sc > score:
                best, score = lst, sc
        if best:
            todo.append(list(best))
    if not todo:
        return None
    _firing[0] += 1
    try:
        for lst in todo:
            for i, f in lst:
                if i in _unbound:
                    continue
                r = run(lambda: f(ev))
                if r == "break":
                    return "break"
            if widget._dead and type != "Destroy":
                return None
    finally:
        _firing[0] -= 1
        if not _firing[0]:
            _unbound.clear()
    return None


def has_binding(widget, type):
    for tag in widget._tags():
        d = _bindings.get(tag)
        if d and any(k[0] == type for k in d):
            return True
    return False


# ------------------------------------------------------------------ options

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "defaults.json")) as _f:
    _DEF = json.load(_f)


def _num(v):
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    return v


def spec_for(key):
    d = _DEF[key]
    alias, val = {}, {}
    for k, v in d["options"].items():
        if "alias" in v:
            alias[k] = v["alias"]
        else:
            val[k] = _num(v["value"])
    if key == "Checkbutton" or key == "Radiobutton":
        val["variable"] = ""
    return d["class"], alias, val


class _TkApp:
    """The few raw Tcl commands the application issues."""

    def splitlist(self, v):
        return splitlist(v)

    def call(self, *a):
        if len(a) == 1 and isinstance(a[0], (tuple, list)):
            a = tuple(a[0])
        a0 = str(a[0])
        if a0 == "tk" and a[1] == "scaling":
            if len(a) > 2:
                tkfont.scaling[0] = float(a[-1])
            return tkfont.scaling[0]
        if a0 == "ttk::combobox::PopdownWindow":
            return find_widget(a[1])._popdown_path()
        if a0 == "winfo" and a[1] == "exists":
            return int(str(a[2]) in _by_name)
        if a0 == "winfo" and a[1] == "ismapped":
            w = _by_name.get(str(a[2]))
            return int(bool(w and w.winfo_ismapped()))
        if a0 == "event" and a[1] == "generate":
            return find_widget(a[2]).event_generate(a[3])
        w = _by_name.get(a0)
        if w is not None:
            return getattr(w, "_tcl_" + str(a[1]))(*a[2:])
        raise TclError(f'invalid command name "{a0}"')

    def eval(self, s):
        return self.call(*splitlist(s))


tkapp = _TkApp()
_by_name = {}


def find_widget(n):
    if isinstance(n, Misc):
        return n
    try:
        return _by_name[str(n)]
    except KeyError:
        raise TclError(f'bad window path name "{n}"') from None


_font_opts = {"font"}


def font_changed(f):
    n = str(f)
    for w in list(_by_name.values()):
        v = w._o.get("font")
        if v is not None and (v is f or v == n):
            w._reconf({"font"})


# ------------------------------------------------------------------ base widget

class Misc:
    _key = "Frame"
    master = None
    tk = tkapp
    _istop = False
    _dead = False

    # ---- construction
    def _setup(self, master, key, kw, name=None):
        global _default_root
        cls, alias, val = _spec_cache.get(key) or _spec_cache.setdefault(key, spec_for(key))
        self._cls, self._alias = cls, alias
        self._o = dict(val)
        self.master = master
        self.children = {}
        self._kids = []          # stacking order, last on top
        self._x = self._y = 0
        self._w = self._h = 1
        self._rw = self._rh = 1  # requested size
        self._mapped = False
        self._man = None         # None | pack | grid | place
        self._mi = None          # manager options
        self._slaves = []        # pack / grid slaves
        self._smode = None
        self._props = {"pack": True, "grid": True}
        self._cols, self._rows = {}, {}
        self._placed = []
        self._depth = 0 if master is None else master._depth + 1
        self._bt = None
        self._dirty = False
        self._varw = {}
        if master is None:
            self._w_name, self._name = ".", "tk"
        else:
            if not name:
                base = self.__class__.__name__.lower()
                counts = master.__dict__.setdefault("_last_child_ids", {})
                n = counts[base] = counts.get(base, 0) + 1
                name = f"!{base}" if n == 1 else f"!{base}{n}"
            self._name = name
            self._w_name = ("" if master._w_name == "." else master._w_name) + "." + name
            master.children[name] = self
            if not self._istop:
                master._kids.append(self)
        _by_name[self._w_name] = self
        self._top = self if self._istop else master._top
        od = _option_db
        if od:
            self._apply_db()
        if kw:
            self._set(kw)
        self._reconf(set(self._o))

    def _apply_db(self):
        pass

    def __str__(self):
        return self._w_name

    __repr__ = lambda self: f"<{self.__class__.__name__} {self._w_name}>"

    # ---- options
    def _opt(self, k):
        k = k.rstrip("_")
        k = self._alias.get(k, k)
        if k not in self._o:
            raise TclError(f'unknown option "-{k}"')
        return k

    def _set(self, kw):
        changed = set()
        o = self._o
        for k, v in kw.items():
            if k not in o:
                k = self._opt(k)
            if v is None:
                continue
            if o[k] is v or (type(o[k]) is type(v) and o[k] == v and not callable(v)):
                if k not in ("textvariable", "variable"):
                    continue
            o[k] = v
            changed.add(k)
        return changed

    def configure(self, cnf=None, **kw):
        if cnf:
            if isinstance(cnf, str):
                k = self._opt(cnf)
                return (k, k, k, "", self._o[k])
            kw = {**cnf, **kw}
        if not kw:
            return {k: (k, k, k, "", v) for k, v in self._o.items()}
        self._alive()
        ch = self._set(kw)
        if ch:
            self._reconf(ch)
    config = configure

    def cget(self, k):
        self._alive()
        v = self._o[self._opt(k)]
        if isinstance(v, (tuple, list)):
            return tolist(v) if k == "font" or k in ("padx", "pady") else tuple(v)
        if isinstance(v, (Misc, Variable, PhotoImage, tkfont.Font)):
            return str(v)
        return v
    __getitem__ = cget

    def __setitem__(self, k, v):
        self.configure({k: v})

    def keys(self):
        return [*self._o, *self._alias]

    def _alive(self):
        if self._dead:
            raise TclError(f'invalid command name "{self._w_name}"')

    def _reconf(self, ch):
        self._measure()
        self._damage()

    def _measure(self):
        pass

    def _request(self, w, h):
        w, h = max(1, w), max(1, h)
        if w != self._rw or h != self._rh:
            self._rw, self._rh = w, h
            self._req_changed()

    def _req_changed(self):
        m = self._master_of()
        if m is not None:
            m._mark()
        elif self._istop:
            self._mark()

    def _master_of(self):
        if self._man == "place":
            return self._mi["in"]
        return self._mi["in"] if self._man else None

    # ---- geometry bookkeeping
    def _mark(self):
        if not self._dirty and not self._dead:
            self._dirty = True
            self._top._dirtyset.append(self)
            sched.wake()

    def _insets(self):
        """left, top, right, bottom space that managed children may not use"""
        o = self._o
        b = px(o.get("borderwidth", 0)) + px(o.get("highlightthickness", 0))
        x, y = b + px(o.get("padx", 0)), b + px(o.get("pady", 0))
        return x, y, x, y

    def _minreq(self):
        return 0, 0

    def _move(self, x, y, w, h):
        """Set geometry from a manager; returns True when the size changed."""
        if x == self._x and y == self._y and w == self._w and h == self._h:
            if not self._mapped:
                self._map()
            return False
        if self._mapped:
            self._damage()
        size = w != self._w or h != self._h
        self._x, self._y, self._w, self._h = x, y, w, h
        if self._mapped:
            self._damage()
        else:
            self._map()
        self._top._conf.append(self)
        if size:
            if self._slaves:
                self._mark()
            for p in self._placed:
                p._mi["in"]._mark()
                break
            self._resized()
        return size

    def _resized(self):
        pass

    def _map(self):
        self._mapped = True
        self._damage()
        self._on_map()

    def _on_map(self):
        pass

    def _unmap(self):
        if self._mapped:
            self._damage()
            self._mapped = False

    def _viewable(self):
        w = self
        while not w._istop:
            if not w._mapped:
                return False
            w = w.master
        return w._mapped

    def _pos(self):
        """position relative to the top-level's client area"""
        x = y = 0
        w = self
        while not w._istop:
            x += w._x
            y += w._y
            w = w.master
        return x, y

    def _damage(self, rx=0, ry=0, rw=None, rh=None):
        if not self._mapped or self._dead:
            return
        x, y = rx, ry
        r = x + (self._w if rw is None else rw)
        b = y + (self._h if rh is None else rh)
        n = self
        while True:
            if not n._mapped:
                return
            x, r, y, b = x + n._x, r + n._x, y + n._y, b + n._y
            n = n.master
            if n._istop:
                break
            # only what the containers let through can be seen: a scrolled page is much longer than its window
            x, y, r, b = max(x, 0), max(y, 0), min(r, n._w), min(b, n._h)
            if x >= r or y >= b:
                n._top._unseen()
                return
        n._dirt(x, y, r - x, b - y)

    # ---- managers
    def _forget(self):
        if self._man is None:
            return
        m = self._mi["in"]
        if self._man == "place":
            if self in m._placed:
                m._placed.remove(self)
            self._top._maint.discard(self)
        elif self in m._slaves:
            m._slaves.remove(self)
            m._mark()
        self._unmap()
        self._man = None

    def _manage(self, how, master):
        m = self._mi["in"] if self._man else None
        if self._man and (self._man != how or m is not master):
            self._forget()
        if how != "place":
            if master._slaves and master._smode != how:
                raise TclError(f"cannot use geometry manager {how} inside {master} which already has slaves "
                               f"managed by {master._smode}")
            master._smode = how

    def pack_configure(self, cnf=None, **kw):
        self._alive()
        if cnf:
            kw = {**cnf, **kw}
        for o in ("in_", "in"):
            if o in kw:
                kw["in"] = kw.pop(o)
        before, after = kw.pop("before", None), kw.pop("after", None)
        for k in kw:
            if k not in _PACK and k != "in":
                raise TclError(f'bad option "-{k}": must be -after, -anchor, -before, -expand, -fill, -in, -ipadx,'
                               f' -ipady, -padx, -pady, or -side')
        ref = find_widget(before or after) if before is not None or after is not None else None
        if ref is not None and ref._man != "pack":
            raise TclError(f"window \"{ref}\" isn't packed")
        master = ref._mi["in"] if ref is not None else find_widget(kw["in"]) if kw.get("in") is not None else None
        fresh = self._man != "pack"
        if master is None:
            master = self.master if fresh else self._mi["in"]
        old = dict(self._mi) if not fresh else None
        self._manage("pack", master)
        mi = old if old and not (self._man is None and False) else dict(_PACK)
        mi["in"] = master
        for k, v in kw.items():
            if k != "in":
                mi[k] = v
        mi["_p"] = (pad2(mi["padx"]), pad2(mi["pady"]), 2 * px(mi["ipadx"]), 2 * px(mi["ipady"]),
                    boolean(mi["expand"]), str(mi["fill"]), str(mi["side"]), _anchor(mi["anchor"]))
        self._mi, self._man = mi, "pack"
        sl = master._slaves
        if ref is not None and ref is not self:
            if self in sl:
                sl.remove(self)
            i = sl.index(ref)
            sl.insert(i if before is not None else i + 1, self)
        elif self not in sl:
            sl.append(self)
        elif "in" in kw and ref is None:
            sl.remove(self)
            sl.append(self)
        master._mark()
    pack = pack_configure

    def pack_forget(self):
        self._alive()
        if self._man == "pack":
            self._forget()
    forget = pack_forget

    def pack_info(self):
        if self._man != "pack":
            raise TclError(f'window "{self}" isn\'t packed')
        return self._info(_PACK)
    info = pack_info

    def _info(self, keys):
        d = {"in": self._mi["in"]}
        for k in keys:
            v = self._mi[k]
            d[k] = tuple(v) if isinstance(v, list) else v
        return d

    def pack_propagate(self, flag=None):
        if flag is None:
            return self._props["pack"]
        self._props = dict(self._props, pack=boolean(flag))
        self._mark()
    propagate = pack_propagate

    def grid_propagate(self, flag=None):
        # pack and grid each keep their own setting
        if flag is None:
            return self._props["grid"]
        self._props = dict(self._props, grid=boolean(flag))
        self._mark()

    @property
    def _prop(self):
        return self._props.get(self._smode, True)

    def pack_slaves(self):
        return list(self._slaves) if self._smode == "pack" else []
    slaves = pack_slaves

    def grid_configure(self, cnf=None, **kw):
        self._alive()
        if cnf:
            kw = {**cnf, **kw}
        for o in ("in_", "in"):
            if o in kw:
                kw["in"] = kw.pop(o)
        for k in kw:
            if k not in _GRID and k != "in":
                raise TclError(f'bad option "-{k}": must be -column, -columnspan, -in, -ipadx, -ipady, -padx, '
                               f'-pady, -row, -rowspan, or -sticky')
        saved = self.__dict__.pop("_gsaved", None) if self._man != "grid" else None
        fresh = self._man != "grid"
        old = saved or (None if fresh else dict(self._mi))
        master = find_widget(kw["in"]) if kw.get("in") is not None else (old["in"] if old else self.master)
        if master._dead:
            master = self.master
        self._manage("grid", master)
        mi = old or dict(_GRID)
        if fresh and not old and "row" not in kw:
            ext = [s._mi["row"] + s._mi["rowspan"] for s in master._slaves]
            mi["row"] = max(ext, default=0)
        mi["in"] = master
        for k, v in kw.items():
            if k in ("row", "column", "rowspan", "columnspan"):
                v = int(v)
            if k != "in":
                mi[k] = v
        st = mi["sticky"]
        st = "".join(st) if isinstance(st, (tuple, list)) else str(st)
        mi["sticky"] = "".join(c for c in "nesw" if c in st.lower())
        mi["_p"] = (pad2(mi["padx"]), pad2(mi["pady"]), 2 * px(mi["ipadx"]), 2 * px(mi["ipady"]))
        self._mi, self._man = mi, "grid"
        if self not in master._slaves:
            master._slaves.append(self)
        master._mark()
    grid = grid_configure

    def grid_forget(self):
        self._alive()
        self.__dict__.pop("_gsaved", None)
        if self._man == "grid":
            self._forget()

    def grid_remove(self):
        self._alive()
        if self._man == "grid":
            mi = self._mi
            self._forget()
            self._gsaved = mi

    def grid_info(self):
        return self._info(_GRID) if self._man == "grid" else {}

    def _gridconf(self, table, index, cnf, kw):
        if cnf:
            kw = {**cnf, **kw}
        idx = index if isinstance(index, (tuple, list)) else (index,)
        for i in idx:
            d = table.setdefault(int(i), {"minsize": 0, "weight": 0, "uniform": "", "pad": 0})
            if not kw:
                return dict(d)
            for k, v in kw.items():
                if k not in d:
                    raise TclError(f'bad option "-{k}": must be -minsize, -pad, -uniform, or -weight')
                d[k] = v if k == "uniform" else px(v)
        self._mark()

    def grid_columnconfigure(self, index, cnf=None, **kw):
        return self._gridconf(self._cols, index, cnf, kw)
    columnconfigure = grid_columnconfigure

    def grid_rowconfigure(self, index, cnf=None, **kw):
        return self._gridconf(self._rows, index, cnf, kw)
    rowconfigure = grid_rowconfigure

    def grid_slaves(self, row=None, column=None):
        if self._smode != "grid":
            return []
        return [s for s in reversed(self._slaves)
                if (row is None or s._mi["row"] <= row < s._mi["row"] + s._mi["rowspan"])
                and (column is None or s._mi["column"] <= column < s._mi["column"] + s._mi["columnspan"])]

    def grid_size(self):
        g = self._slaves if self._smode == "grid" else []
        return (max((s._mi["column"] + s._mi["columnspan"] for s in g), default=0),
                max((s._mi["row"] + s._mi["rowspan"] for s in g), default=0))

    def grid_bbox(self, *a):
        return (0, 0, self._w, self._h)

    def place_configure(self, cnf=None, **kw):
        self._alive()
        if cnf:
            kw = {**cnf, **kw}
        for o in ("in_", "in"):
            if o in kw:
                kw["in"] = kw.pop(o)
        for k in kw:
            if k not in _PLACE and k != "in":
                raise TclError(f'bad option "-{k}": must be -anchor, -bordermode, -height, -in, -relheight, -relwidth,'
                               f' -relx, -rely, -width, -x, or -y')
        old = self._mi if self._man == "place" else None
        master = find_widget(kw["in"]) if kw.get("in") is not None else (old["in"] if old else self.master)
        self._manage("place", master)
        mi = dict(old) if old else dict(_PLACE)
        mi["in"] = master
        mi.update((k, v) for k, v in kw.items() if k != "in" and v is not None)
        for k in ("relx", "rely"):
            mi[k] = float(mi[k] or 0)
        self._mi, self._man = mi, "place"
        if self not in master._placed:
            master._placed.append(self)
        if master is not self.master:
            self._top._maint.add(self)
        master._mark()
    place = place_configure

    def place_forget(self):
        self._alive()
        if self._man == "place":
            self._forget()

    def place_info(self):
        return self._info(_PLACE) if self._man == "place" else {}

    def place_slaves(self):
        return list(self._placed)

    # ---- layout
    def _compute_req(self):
        """Size this container asks for, or None when children do not determine it."""
        if not self._slaves or not self._prop:
            return None
        l, t, r, b = self._insets()
        if self._smode == "pack":
            w = h = mw = mh = 0
            for s in self._slaves:
                (pl, pr), (pt, pb), ix, iy, ex, fi, side, an = s._mi["_p"]
                sw, sh = s._rw + pl + pr + ix, s._rh + pt + pb + iy
                if side == "top" or side == "bottom":
                    if sw + w > mw:
                        mw = sw + w
                    h += sh
                else:
                    if sh + h > mh:
                        mh = sh + h
                    w += sw
            w, h = max(w, mw), max(h, mh)
        else:
            w = _grid_solve(self, True, 0)[0]
            h = _grid_solve(self, False, 0)[0]
        w, h = w + l + r, h + t + b
        mw, mh = self._minreq()
        return max(w, mw), max(h, mh)

    def _arrange(self):
        if self._slaves:
            (self._arrange_pack if self._smode == "pack" else self._arrange_grid)()
        for s in list(self._placed):
            s._arrange_place()

    def _slave_geom(self, s, x, y, w, h):
        if w <= 0 or h <= 0:
            s._unmap()
            return
        m = s.master
        if m is not self:
            ox, oy = self._rel_to(m)
            x += ox
            y += oy
        s._move(x, y, w, h)

    def _rel_to(self, anc):
        x = y = 0
        w = self
        while w is not anc:
            if w._istop:
                a, b = anc._pos()
                return x - a, y - b
            x += w._x
            y += w._y
            w = w.master
        return x, y

    def _arrange_pack(self):
        l, t, r, b = self._insets()
        cx, cy, cw, ch = l, t, self._w - l - r, self._h - t - b
        sl = self._slaves
        for i, s in enumerate(sl):
            (pl, pr), (pt, pb), ix, iy, ex, fi, side, an = s._mi["_p"]
            if side == "top" or side == "bottom":
                fw = cw
                fh = s._rh + pt + pb + iy
                if ex:
                    fh += _expansion(sl, i, ch, False)
                ch -= fh
                if ch < 0:
                    fh += ch
                    ch = 0
                fx = cx
                if side == "top":
                    fy = cy
                    cy += fh
                else:
                    fy = cy + ch
            else:
                fh = ch
                fw = s._rw + pl + pr + ix
                if ex:
                    fw += _expansion(sl, i, cw, True)
                cw -= fw
                if cw < 0:
                    fw += cw
                    cw = 0
                fy = cy
                if side == "left":
                    fx = cx
                    cx += fw
                else:
                    fx = cx + cw
            w, h = s._rw + ix, s._rh + iy
            if fi in ("x", "both") or w > fw - pl - pr:
                w = fw - pl - pr
            if fi in ("y", "both") or h > fh - pt - pb:
                h = fh - pt - pb
            if "w" in an:
                x = fx + pl
            elif "e" in an:
                x = fx + fw - w - pr
            else:
                x = fx + _half(pl + fw - w - pr)
            if "n" in an:
                y = fy + pt
            elif "s" in an:
                y = fy + fh - h - pb
            else:
                y = fy + _half(pt + fh - h - pb)
            self._slave_geom(s, x, y, w, h)

    def _arrange_grid(self):
        l, t, r, b = self._insets()
        rw, co = _grid_solve(self, True, self._w - l - r)
        rh, ro = _grid_solve(self, False, self._h - t - b)
        for s in list(self._slaves):
            mi = s._mi
            c, cs, rr, rs, st = mi["column"], mi["columnspan"], mi["row"], mi["rowspan"], mi["sticky"]
            x = co[c - 1] if c else 0
            y = ro[rr - 1] if rr else 0
            w, h = co[c + cs - 1] - x, ro[rr + rs - 1] - y
            x += l
            y += t
            (pl, pr), (pt, pb), ix, iy = mi["_p"]
            x += pl
            y += pt
            w -= pl + pr
            h -= pt + pb
            dw = dh = 0
            if w > s._rw + ix:
                dw = w - s._rw - ix
                w = s._rw + ix
            if h > s._rh + iy:
                dh = h - s._rh - iy
                h = s._rh + iy
            if "e" in st and "w" in st:
                w += dw
            elif "e" in st:
                x += dw
            elif "w" not in st:
                x += dw // 2
            if "n" in st and "s" in st:
                h += dh
            elif "s" in st:
                y += dh
            elif "n" not in st:
                y += dh // 2
            self._slave_geom(s, x, y, w, h)

    def _arrange_place(self):
        mi, m = self._mi, self._mi["in"]
        if m is not self.master and not m._viewable():
            self._unmap()
            return
        l = t = rr = bb = 0
        if mi["bordermode"] == "inside":
            if hasattr(m, "_kind"):  # buttons and labels: their padding is not part of the border
                l = t = rr = bb = px(m._o.get("borderwidth", 0)) + px(m._o.get("highlightthickness", 0))
                if m._kind != "label":
                    l = t = rr = bb = l + 1
            else:
                l, t, rr, bb = m._insets()
        mw, mh = m._w - l - rr, m._h - t - bb
        x1 = px(mi["x"]) + l + mi["relx"] * mw
        y1 = px(mi["y"]) + t + mi["rely"] * mh
        x, y = int(x1 + (.5 if x1 > 0 else -.5)), int(y1 + (.5 if y1 > 0 else -.5))

        def size(k, req, total, start):
            v, rel = mi[k], mi["rel" + k]
            if v in ("", None) and rel in ("", None):
                return req
            n = px(v) if v not in ("", None) else 0
            if rel not in ("", None):
                e = start + float(rel) * total
                n += int(e + (.5 if e > 0 else -.5)) - int(start + (.5 if start > 0 else -.5))
            return n
        w, h = size("width", self._rw, mw, x1), size("height", self._rh, mh, y1)
        an = _anchor(mi["anchor"])
        if "w" not in an:
            x -= w if "e" in an else w // 2
        if "n" not in an:
            y -= h if "s" in an else h // 2
        m._slave_geom(self, x, y, max(w, 1), max(h, 1))

    # ---- stacking
    def lift(self, aboveThis=None):
        self._alive()
        if self._istop:
            f = self._focus
            if aboveThis is not None and self._place and self._mapped and (f is None or f is self or f._dead):
                self._place = None      # as in Tk: raising a window without a focused child drops the waiting position
            return self._raise()
        k = self.master._kids
        k.remove(self)
        if aboveThis is not None and aboveThis in k:
            k.insert(k.index(aboveThis) + 1, self)
        else:
            k.append(self)
        self._damage()
    tkraise = lift

    def lower(self, belowThis=None):
        self._alive()
        if self._istop:
            return self._lowertop()
        k = self.master._kids
        k.remove(self)
        k.insert(k.index(belowThis) if belowThis in k else 0, self)
        self._damage()

    # ---- painting
    def _paint_tree(self, p, x, y, clip):
        """x, y: absolute origin of this widget; clip: (x0, y0, x1, y1) still visible."""
        x0, y0, x1, y1 = clip
        ax0, ay0 = max(x, x0), max(y, y0)
        ax1, ay1 = min(x + self._w, x1), min(y + self._h, y1)
        if ax0 >= ax1 or ay0 >= ay1:
            return
        c = (ax0, ay0, ax1, ay1)
        if p._clip != c:
            p.setClipRect(ax0, ay0, ax1 - ax0, ay1 - ay0)
            p._clip = c
        self._paint(p, x, y)
        for k in self._kids:
            if k._mapped:
                k._paint_tree(p, x + k._x, y + k._y, c)

    def _paint(self, p, x, y):
        pass

    def _text(self, p, font, s, x, y, fg, bg):
        if s:
            pix, dx = gdi.text_pixmap(font, s, fg, bg)
            p.drawPixmap(x - dx, y, pix)

    # ---- hit testing
    def _hit(self, x, y):
        for k in reversed(self._kids):
            if k._mapped and k._x <= x < k._x + k._w and k._y <= y < k._y + k._h:
                return k._hit(x - k._x, y - k._y)
        return self

    # ---- events
    def _tags(self):
        if self._bt is not None:
            return self._bt
        if self._istop:
            return (self._w_name, self._cls, "all")
        return (self._w_name, self._cls, self._top._w_name, "all")

    def bindtags(self, tags=None):
        if tags is None:
            return tuple(self._tags())
        self._bt = tuple(str(t) for t in tags)

    def bind(self, sequence=None, func=None, add=None):
        self._alive()
        if sequence is None:
            return tuple(_bindings.get(self._w_name, {}))
        return add_binding(self._w_name, sequence, func, add)

    def bind_all(self, sequence=None, func=None, add=None):
        return add_binding("all", sequence, func, add)

    def bind_class(self, className, sequence=None, func=None, add=None):
        return add_binding(className, sequence, func, add)

    def unbind(self, sequence, funcid=None):
        self._alive()
        d = _bindings.get(self._w_name, {})
        k = parse_seq(sequence)
        if funcid is None:
            d.pop(k, None)
        elif k in d:
            if _firing[0]:
                _unbound.add(funcid)
            d[k] = [b for b in d[k] if b[0] != funcid]
            if not d[k]:
                del d[k]

    def unbind_all(self, sequence):
        _bindings.get("all", {}).pop(parse_seq(sequence), None)

    def event_generate(self, sequence, **kw):
        if threading.get_ident() != _main:
            sched.call(lambda: self._dead or self.event_generate(sequence, **kw), wait=False)
            return
        self._alive()
        t, det, mods = parse_seq(sequence)
        kw.pop("when", None)
        x, y = kw.pop("x", 0), kw.pop("y", 0)
        ev = Event(t, self, x, y, kw.pop("rootx", self.winfo_rootx() + x), kw.pop("rooty", self.winfo_rooty() + y), **kw)
        if t.startswith("Key"):
            ev.keysym = det or "??"
            ev.char = {"space": " ", "Return": "\r", "Escape": "\x1b"}.get(det, det if det and len(det) == 1 else "")
            ev.state = mods
        elif t.startswith("Button"):
            ev.num, ev.state = det or 1, mods
        target = self
        if t.startswith("Key"):
            target = self._top._focus if self._top._focus is not None and not self._top._focus._dead else self
            if self is not self._top:
                target = self
            ev.widget = target
        if t == "Virtual":
            fire(target, t, det, 0, ev)
        else:
            fire(target, t, det if not t.startswith("Button") else ev.num, mods, ev)

    # ---- scheduling
    def after(self, ms, func=None, *args):
        if func is None:
            end = time.perf_counter() + ms / 1000
            time.sleep(max(0, end - time.perf_counter()))
            return None
        fn = (lambda: func(*args)) if args else func
        if ms == "idle":
            return self.after_idle(fn)
        if threading.get_ident() != _main:
            return sched.call(lambda: sched.after(ms, fn))
        self._alive()
        return sched.after(ms, fn)

    def after_idle(self, func, *args):
        fn = (lambda: func(*args)) if args else func
        if threading.get_ident() != _main:
            return sched.call(lambda: sched.after_idle(fn))
        self._alive()
        return sched.after_idle(fn)

    def after_cancel(self, id):
        if not id:
            raise ValueError("id must be a valid identifier returned from after or after_idle")
        sched.cancel(id)

    def update(self):
        self._alive()
        sched.run_idle()
        for t in _tops:
            t._present()
        QCoreApplication.sendPostedEvents(None, 0)
        app.processEvents()
        sched.run_idle()

    def update_idletasks(self):
        self._alive()
        sched.run_idle()

    def mainloop(self, n=0):
        global _in_mainloop
        _in_mainloop = True
        try:
            sched.wake()
            app.exec()
        finally:
            _in_mainloop = False

    def quit(self):
        app.quit()

    def register(self, func, subst=None, needcleanup=1):
        n = f"{next(_bid)}{getattr(func, '__name__', 'cmd')}"
        _commands[n] = func
        return n
    _register = register

    def option_add(self, pattern, value, priority=None):
        _option_db[pattern] = value
        for w in _by_name.values():
            if isinstance(w, _ListboxBase):
                w._apply_db()

    def report_callback_exception(self, exc, val, tb):
        r = _default_root
        if r is not None and self is not r:
            return r.report_callback_exception(exc, val, tb)
        print("Exception in Tkinter callback", file=sys.stderr)
        traceback.print_exception(exc, val, tb)

    # ---- focus and grabs
    def focus_set(self):
        self._alive()
        self._top._set_focus(self)
    focus = focus_set

    def focus_force(self):
        self._alive()
        self._top._set_focus(self)
        self._top._activate()

    def focus_get(self):
        for t in _tops:
            if t._active:
                f = t._focus
                return f if f is not None and not f._dead else t
        return None

    def _takes_focus(self):
        """Tk's rule for what the Tab key stops at."""
        o = self._o
        t = str(o.get("takefocus", ""))
        if t == "0" or self._istop or not self._viewable():
            return False
        if t == "1":
            return True
        if str(o.get("state", "")) == "disabled":
            return False
        if t:       # ttk::takefocus
            return True
        return any(k[0] in ("KeyPress", "KeyRelease", "FocusIn", "FocusOut")
                   for k in _bindings.get(self._w_name, ())) or self._cls in _KEY_CLASSES

    def _tab_from(self, step):
        order = []

        def walk(w):
            order.append(w)
            for c in w._kids:
                if not c._istop:
                    walk(c)
        walk(self._top)
        i = order.index(self)
        for n in range(1, len(order) + 1):
            w = order[(i + n * step) % len(order)]
            if w is self or w._takes_focus():
                return w

    def tk_focusNext(self):
        self._alive()
        return self._tab_from(1)

    def tk_focusPrev(self):
        self._alive()
        return self._tab_from(-1)

    def focus_displayof(self):
        return self.focus_get()

    def focus_lastfor(self):
        return self._top._focus or self._top

    def grab_set(self):
        global _grab
        self._alive()
        _grab = self
    grab_set_global = grab_set

    def grab_release(self):
        global _grab
        if _grab is self:
            _grab = None

    def grab_current(self):
        return _grab if _grab is not None and not _grab._dead else None

    def grab_status(self):
        return "local" if _grab is self else None

    def wait_window(self, window=None):
        w = window or self
        while not w._dead:
            QCoreApplication.processEvents(QEventLoopWait)

    def wait_variable(self, name):
        hit = []
        v = getvar(name)
        v._watch.append(lambda: hit.append(1))
        while not hit and not self._dead:
            QCoreApplication.processEvents(QEventLoopWait)
        v._watch.pop()

    def wait_visibility(self, window=None):
        self.update()

    # ---- clipboard
    def clipboard_clear(self, **kw):
        QGuiApplication.clipboard().clear()

    def clipboard_append(self, string, **kw):
        c = QGuiApplication.clipboard()
        c.setText(c.text() + string)

    def clipboard_get(self, **kw):
        return QGuiApplication.clipboard().text()

    def bell(self, displayof=0):
        user32.MessageBeep(0)

    # ---- winfo
    def winfo_exists(self):
        return 0 if self._dead else 1

    def winfo_ismapped(self):
        # Tk unmaps managed children together with their container
        self._alive()
        w = self
        while w._mapped:
            if w._istop:
                return 1
            w = w.master
        return 0

    def winfo_viewable(self):
        self._alive()
        return int(self._viewable())

    def winfo_manager(self):
        self._alive()
        return self._man or ("wm" if self._istop else "")

    def winfo_children(self):
        self._alive()
        return [c for c in self.children.values()]

    def winfo_class(self):
        self._alive()
        return self._cls

    def winfo_name(self):
        return self._name

    def winfo_parent(self):
        self._alive()
        return str(self.master) if self.master is not None else ""

    def winfo_toplevel(self):
        self._alive()
        return self._top

    def winfo_width(self):
        self._alive()
        return self._w

    def winfo_height(self):
        self._alive()
        return self._h

    def winfo_reqwidth(self):
        self._alive()
        return self._rw

    def winfo_reqheight(self):
        self._alive()
        return self._rh

    def winfo_x(self):
        self._alive()
        return self._x

    def winfo_y(self):
        self._alive()
        return self._y

    def winfo_rootx(self):
        self._alive()
        return self._pos()[0] + self._top._origin()[0]

    def winfo_rooty(self):
        self._alive()
        return self._pos()[1] + self._top._origin()[1]

    def winfo_id(self):
        self._alive()
        return self._top._hwnd()

    def winfo_screenwidth(self):
        return user32.GetSystemMetrics(0)

    def winfo_screenheight(self):
        return user32.GetSystemMetrics(1)

    def winfo_vrootx(self):
        return user32.GetSystemMetrics(76)

    def winfo_vrooty(self):
        return user32.GetSystemMetrics(77)

    def winfo_vrootwidth(self):
        return user32.GetSystemMetrics(78)

    def winfo_vrootheight(self):
        return user32.GetSystemMetrics(79)

    def winfo_pointerx(self):
        return QCursor.pos().x()

    def winfo_pointery(self):
        return QCursor.pos().y()

    def winfo_pointerxy(self):
        p = QCursor.pos()
        return p.x(), p.y()

    def winfo_pixels(self, n):
        return px(n)

    def winfo_fpixels(self, n):
        return float(px(n))

    def winfo_rgb(self, color):
        c = rgb(color)
        return tuple((c >> s & 255) * 257 for s in (16, 8, 0))

    def winfo_containing(self, x, y, displayof=0):
        for t in _z_order():
            ox, oy = t._origin()
            if t._mapped and ox <= x < ox + t._w and oy <= y < oy + t._h:
                return t._hit(x - ox, y - oy)
        return None

    def nametowidget(self, name):
        n = str(name)
        if n in _by_name:
            return _by_name[n]
        n = ("" if self._w_name == "." else self._w_name) + "." + n
        return _by_name[n]
    _nametowidget = nametowidget

    def _root(self):
        return _default_root

    def getvar(self, name="PY_VAR"):
        return getvar(name).get()

    def setvar(self, name="PY_VAR", value="1"):
        getvar(name).set(value)

    # ---- destruction
    def destroy(self):
        global _grab
        if self._dead:
            return
        for c in list(self.children.values()):
            c.destroy()
        if self._dead:
            return
        if has_binding(self, "Destroy"):
            fire(self, "Destroy")
        t = self._top
        self._forget()
        self._unmap()
        self._teardown()
        for v, cb in self._varw.values():
            if cb in v._watch:
                v._watch.remove(cb)
        self._dead = True
        if _grab is self:
            _grab = None
        if t._focus is self:
            t._focus = None
            if not t._dead and t is not self:
                t._set_focus(t)
        for a in ("_pressed", "_over"):
            if getattr(t, a, None) is self:
                setattr(t, a, None)
        _by_name.pop(self._w_name, None)
        _bindings.pop(self._w_name, None)
        if self.master is not None:
            self.master.children.pop(self._name, None)
            if self in self.master._kids:
                self.master._kids.remove(self)

    def _teardown(self):
        pass

    # ---- variable links
    def _link(self, opt, cb):
        old = self._varw.pop(opt, None)
        if old and old[1] in old[0]._watch:
            old[0]._watch.remove(old[1])
        n = self._o.get(opt)
        if n in ("", None):
            return None
        v = n if isinstance(n, Variable) else getvar(n)
        v._watch.append(cb)
        self._varw[opt] = (v, cb)
        return v


from PySide6.QtCore import QEventLoop  # noqa: E402
QEventLoopWait = QEventLoop.AllEvents | QEventLoop.WaitForMoreEvents
_spec_cache = {}
_option_db = {}
_commands = {}
_grab = None

_PACK = {"anchor": "center", "expand": 0, "fill": "none", "ipadx": 0, "ipady": 0, "padx": 0, "pady": 0, "side": "top"}
_GRID = {"column": 0, "row": 0, "columnspan": 1, "rowspan": 1, "ipadx": 0, "ipady": 0, "padx": 0, "pady": 0,
         "sticky": ""}
_PLACE = {"x": 0, "relx": 0, "y": 0, "rely": 0, "width": "", "relwidth": "", "height": "", "relheight": "",
          "anchor": "nw", "bordermode": "inside"}


def _half(v):
    return v // 2 if v >= 0 else -(-v // 2)


def _anchor(a):
    a = str(a)
    return "" if a == "center" else a


def _expansion(sl, i, cavity, horiz):
    mn, n = cavity, 0
    for s in itertools.islice(sl, i, None):
        (pl, pr), (pt, pb), ix, iy, ex, fi, side, an = s._mi["_p"]
        child = s._rw + pl + pr + ix if horiz else s._rh + pt + pb + iy
        across = side in ("top", "bottom") if horiz else side in ("left", "right")
        if across:
            if n:
                mn = min(mn, int((cavity - child) / n))
        else:
            cavity -= child
            if ex:
                n += 1
    if n:
        mn = min(mn, int(cavity / n))
    return max(mn, 0)


def _grid_solve(m, horiz, avail):
    """Column (or row) end offsets, following tkGrid.c."""
    conf = m._cols if horiz else m._rows
    a, sp = ("column", "columnspan") if horiz else ("row", "rowspan")
    sl = m._slaves
    n = max(max((s._mi[a] + s._mi[sp] for s in sl), default=0), max(conf, default=-1) + 1)
    if not n:
        return 0, []
    mins, weight = [0] * n, [0] * n
    pads = [0] * n
    groups = {}
    for i, c in conf.items():
        mins[i], weight[i], pads[i] = c["minsize"], c["weight"], c["pad"]
        if c["uniform"]:
            groups.setdefault(c["uniform"], []).append(i)
    bins = {}
    for s in sl:
        mi = s._mi
        (pl, pr), (pt, pb), ix, iy = mi["_p"]
        size = s._rw + pl + pr + ix if horiz else s._rh + pt + pb + iy
        i, k = mi[a], mi[sp]
        if k == 1:
            if size + pads[i] > mins[i]:
                mins[i] = size + pads[i]
        else:
            bins.setdefault(i + k - 1, []).append((i - 1, size))
    for g in groups.values():
        u = max(-(-mins[i] // max(1, weight[i])) for i in g)
        for i in g:
            mins[i] = u * max(1, weight[i])
    lo, off = [0] * n, 0
    for i in range(n):
        lo[i] = mins[i] + off
        for left, size in bins.get(i, ()):
            need = size + (lo[left] if left >= 0 else 0)
            if need > lo[i]:
                lo[i] = need
        off = lo[i]
    req = off
    if bins:
        hi = [req] * n
        for i in range(n - 1, 0, -1):
            for left, size in bins.get(i, ()):
                if left >= 0 and hi[i] - size < hi[left]:
                    hi[left] = hi[i] - size
            v = hi[i] - mins[i]
            if v < hi[i - 1]:
                hi[i - 1] = v
        i = 0
        while i < n:
            if lo[i] == hi[i]:
                i += 1
                continue
            e = i + 1
            while e < n and lo[e] != hi[e]:
                e += 1
            e = min(e, n - 1)
            base = lo[i - 1] if i else 0
            tw = sum(weight[i:e + 1])
            need = sum(mins[i:e + 1])
            ws = weight[i:e + 1] if tw else [1] * (e + 1 - i)
            tw = tw or len(ws)
            have = hi[e] - base
            extra, acc, used = have - need, 0, 0
            for j in range(i, e + 1):
                acc += ws[j - i]
                used += mins[j]
                v = base + used + extra * acc // tw
                lo[j] = hi[j] = max(lo[j], min(hi[j], v)) if j < e else hi[e]
            i = e + 1
    out = lo
    if avail > req:
        tw = sum(weight)
        if tw:
            d, acc = avail - req, 0
            out = []
            for i in range(n):
                acc += weight[i]
                out.append(lo[i] + d * acc // tw)
    elif avail and avail < req and sum(weight):
        d, acc, tw = req - avail, 0, sum(weight)
        out = []
        for i in range(n):
            acc += weight[i]
            out.append(max(lo[i] - d * acc // tw, (out[-1] if out else 0) + conf.get(i, {}).get("minsize", 0)))
    return req, out


# ------------------------------------------------------------------ native window

_CURSORS = {"hand2": Qt.PointingHandCursor, "hand1": Qt.PointingHandCursor, "xterm": Qt.IBeamCursor,
            "ibeam": Qt.IBeamCursor, "watch": Qt.WaitCursor, "arrow": Qt.ArrowCursor, "": Qt.ArrowCursor,
            "sb_h_double_arrow": Qt.SizeHorCursor, "sb_v_double_arrow": Qt.SizeVerCursor, "crosshair": Qt.CrossCursor}

_VK = {8: "BackSpace", 9: "Tab", 12: "Clear", 13: "Return", 16: "Shift_L", 17: "Control_L", 18: "Alt_L", 19: "Pause",
       20: "Caps_Lock", 27: "Escape", 32: "space", 33: "Prior", 34: "Next", 35: "End", 36: "Home", 37: "Left",
       38: "Up", 39: "Right", 40: "Down", 41: "Select", 42: "Print", 43: "Execute", 44: "Snapshot", 45: "Insert",
       46: "Delete", 47: "Help", 91: "Win_L", 92: "Win_R", 93: "App", 144: "Num_Lock", 145: "Scroll_Lock",
       **{111 + i: f"F{i}" for i in range(1, 25)}}
_PUNCT = dict(zip(" !\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~",
                  "space exclam quotedbl numbersign dollar percent ampersand quoteright parenleft parenright asterisk "
                  "plus comma minus period slash colon semicolon less equal greater question at bracketleft backslash "
                  "bracketright asciicircum underscore quoteleft braceleft bar braceright asciitilde".split()))


def _keysym(vk, scan):
    ext = scan & 0x100
    if vk == 16:
        return "Shift_R" if scan & 0xff == 0x36 else "Shift_L"
    if vk in (17, 18) and ext:
        return "Control_R" if vk == 17 else "Alt_R"
    if vk in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
        return ("Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R")[vk - 0xA0]
    if vk in _VK:
        return _VK[vk]
    st = (ctypes.c_ubyte * 256)()
    for k in (0x10, 0x14, 0x90):
        st[k] = user32.GetKeyState(k) & 0xff
    b = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicode(vk, scan & 0xff, st, b, 8, 4)
    if n < 1:
        return "??"
    c = b.value[:1]
    return _PUNCT.get(c, c)


def _state(mods, buttons):
    s = 0
    if mods & Qt.ShiftModifier:
        s |= 1
    if mods & Qt.ControlModifier:
        s |= 4
    if mods & Qt.AltModifier:
        s |= 0x20000
    if user32.GetKeyState(0x14) & 1:
        s |= 2
    if user32.GetKeyState(0x90) & 1:
        s |= 8
    if buttons & Qt.LeftButton:
        s |= 256
    if buttons & Qt.MiddleButton:
        s |= 512
    if buttons & Qt.RightButton:
        s |= 1024
    return s


_BTN = {Qt.LeftButton: 1, Qt.MiddleButton: 2, Qt.RightButton: 3, Qt.BackButton: 4, Qt.ForwardButton: 5}


_KEY_CLASSES = {"Button", "Checkbutton", "Radiobutton", "Entry", "Text", "Listbox"}


def _on_tab(e):
    w = e.widget
    if w._cls == "Text" and w._o["state"] == "normal":
        return              # Tk types a tab there
    w = w._tab_from(-1 if e.state & 1 else 1)
    w.focus_set()
    if hasattr(w, "select_range"):
        w.select_range(0, "end")
        w.icursor("end")


add_binding("all", "<Tab>", _on_tab, False)


class _Win(QWidget):
    """The single native window behind a Tk or Toplevel."""

    def __init__(self, node):
        super().__init__(None, Qt.Window)
        self.n = node
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_InputMethodEnabled)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.cloaked = False

    def cloak(self, on):
        # Keep a new window invisible until its first complete frame is in the buffer.
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(int(self.winId())), 13,
                                                       ctypes.byref(ctypes.c_int(int(on))), 4)
        except Exception:
            pass
        self.cloaked = on

    def paintEvent(self, e):
        n = self.n
        if n._dead:
            return
        if n._dirtyset:
            n._flush()
        t = time.perf_counter()
        p = QPainter(self)
        p._clip = None
        for r in _merge(e.region()):
            c = (r.x(), r.y(), r.x() + r.width(), r.y() + r.height())
            n._paint_tree(p, 0, 0, c)
        p.end()
        n._paint_ms = (time.perf_counter() - t) * 1000
        n._paints += 1
        if self.cloaked:
            QTimer.singleShot(0, lambda: self.cloak(False))

    def resizeEvent(self, e):
        self.n._native_size(e.size().width(), e.size().height())

    def moveEvent(self, e):
        self.n._native_move()

    def showEvent(self, e):
        self.n._native_move()

    def changeEvent(self, e):
        if e.type() == QEvent.ActivationChange:
            self.n._activation(self.isActiveWindow())
        elif e.type() == QEvent.WindowStateChange:
            self.n._native_state()
        super().changeEvent(e)

    def closeEvent(self, e):
        e.ignore()
        g = _grab
        if g is not None and not g._dead and g._top is not self.n:
            if g._name != "popdown":
                return          # as in Tk: a question or progress window holds the input, so the X does nothing
            g._top.master._unpost()
        f = self.n._protocols.get("WM_DELETE_WINDOW")
        run(f if f else self.n.destroy)

    def event(self, e):
        t = e.type()
        if t == QEvent.KeyPress:
            self.keyPressEvent(e)
            return True
        if t == QEvent.ShortcutOverride:
            e.accept()
            return True
        return super().event(e)

    def _mouse(self, e, typ):
        q = e.position()
        g = e.globalPosition()
        self.n._pointer(typ, int(q.x()), int(q.y()), int(g.x()), int(g.y()), _BTN.get(e.button(), 0),
                        _state(e.modifiers(), e.buttons()))
        e.accept()

    def mousePressEvent(self, e):
        self._mouse(e, "ButtonPress")

    def mouseDoubleClickEvent(self, e):
        self._mouse(e, "ButtonPress")

    def mouseReleaseEvent(self, e):
        self._mouse(e, "ButtonRelease")

    def mouseMoveEvent(self, e):
        self._mouse(e, "Motion")

    def leaveEvent(self, e):
        self.n._cross(None, 0, 0, 0, 0, 0)

    def wheelEvent(self, e):
        q, g = e.position(), e.globalPosition()
        self.n._wheel(int(q.x()), int(q.y()), int(g.x()), int(g.y()), e.angleDelta().y(),
                      _state(e.modifiers(), e.buttons()))
        e.accept()

    def _key(self, e, typ):
        vk = e.nativeVirtualKey()
        ks = _keysym(vk, e.nativeScanCode())
        self.n._keyev(typ, ks, vk, e.text(), _state(e.modifiers(), Qt.NoButton))
        e.accept()

    def keyPressEvent(self, e):
        self._key(e, "KeyPress")

    def keyReleaseEvent(self, e):
        if not e.isAutoRepeat():
            self._key(e, "KeyRelease")

    def inputMethodEvent(self, e):
        f = self.n._focus
        if e.commitString() and hasattr(f, "_type"):
            f._type(e.commitString())
        e.accept()

    def inputMethodQuery(self, q):
        f = self.n._focus
        if q == Qt.ImEnabled:
            return hasattr(f, "_type")
        if q == Qt.ImCursorRectangle and hasattr(f, "_caret"):
            x, y = f._pos()
            cx, ch = f._caret()
            return QRect(x + cx, y, 1, ch)
        return super().inputMethodQuery(q)


def _merge(region):
    rs = [r for r in region]
    if len(rs) > 6:
        return [region.boundingRect()]
    return rs


def _z_order():
    d = {t._hwnd(): t for t in _tops if t._mapped and t._win is not None}
    out = []
    h = user32.GetTopWindow(None)
    while h and len(out) < len(d):
        if h in d:
            out.append(d[h])
        h = user32.GetWindow(ctypes.c_void_p(h), 2)
    return out


for _f, _r in (("GetTopWindow", ctypes.c_void_p), ("GetWindow", ctypes.c_void_p)):
    getattr(user32, _f).restype = _r


class Wm:
    _istop = True

    def _init_top(self):
        self._dirtyset, self._conf, self._maint = [], [], set()
        self._focus = None
        self._active = False
        self._pressed = self._over = None
        self._protocols = {}
        self._geo = None              # explicit (w, h)
        self._wanted = "normal"
        self._min, self._max = (1, 1), None
        self._resiz = (True, True)
        self._paints, self._paint_ms = 0, 0
        self._org = None
        self._flushing = False
        self._title = "tk"
        self._transient = None
        self._pos_set = False
        self._place = None
        self._attrs = {"-alpha": 1.0, "-topmost": 0, "-disabled": 0, "-toolwindow": 0, "-fullscreen": 0,
                       "-transparentcolor": ""}
        self._nopaint = False
        self._win = _Win(self)
        _tops.append(self)
        self._mapped = False

    def _hwnd(self):
        return int(self._win.winId())

    # ---- layout pass
    def _flush(self):
        if self._flushing or self._dead:
            return
        self._flushing = True
        try:
            for _ in range(60):
                if not self._dirtyset:
                    if self._maint:
                        for s in list(self._maint):
                            if not s._dead:
                                s._arrange_place()
                    if self._dirtyset:
                        continue
                    conf, self._conf = self._conf, []
                    if conf:
                        seen = set()
                        for w in conf:
                            if id(w) not in seen and not w._dead:
                                seen.add(id(w))
                                if has_binding(w, "Configure"):
                                    fire(w, "Configure", ev=Event("Configure", w, w._x, w._y, width=w._w, height=w._h))
                        continue
                    break
                # 1: requested sizes, deepest container first
                cnt = itertools.count()
                heap = [(-w._depth, next(cnt), w) for w in self._dirtyset]
                heapq.heapify(heap)
                self._dirtyset = []
                arrange = []
                while heap:
                    w = heapq.heappop(heap)[2]
                    if w._dead or not w._dirty:
                        continue
                    r = w._compute_req()
                    w._dirty = False
                    arrange.append(w)
                    if r is not None:
                        w._request(*r)
                    for d in self._dirtyset:
                        heapq.heappush(heap, (-d._depth, next(cnt), d))
                    self._dirtyset = []
                # 2: positions, outermost first
                heap = [(w._depth, next(cnt), w) for w in arrange]
                heapq.heapify(heap)
                done = set()
                while heap:
                    w = heapq.heappop(heap)[2]
                    if w._dead or (id(w) in done and not w._dirty):
                        continue
                    done.add(id(w))
                    w._dirty = False
                    if w is self:
                        self._fit()
                    w._arrange()
                    for d in self._dirtyset:
                        heapq.heappush(heap, (d._depth, next(cnt), d))
                    self._dirtyset = []
        finally:
            self._flushing = False
        self._show_if_wanted()

    def _fit(self):
        """Resize the native window to the requested size unless the user fixed it."""
        w, h = self._geo or (max(self._rw, 1), max(self._rh, 1))
        w, h = max(w, self._min[0]), max(h, self._min[1])
        if self._max:
            w, h = min(w, self._max[0]), min(h, self._max[1])
        if (w, h) != (self._w, self._h) and not self._win.isMinimized() and not self._win.isMaximized():
            self._limits(w, h)
            self._win.resize(w, h)
            if (self._w, self._h) != (w, h):
                self._native_size(w, h)

    def _limits(self, w=None, h=None):
        w, h = w or self._w, h or self._h
        a, b = self._min
        c, d = self._max or (16777215, 16777215)
        if not self._resiz[0]:
            a = c = w
        if not self._resiz[1]:
            b = d = h
        self._win.setMinimumSize(min(a, 16777215), min(b, 16777215))
        self._win.setMaximumSize(c, d)

    def _show_if_wanted(self):
        if self._wanted == "normal" and not self._mapped and not self._dead:
            self._mapped = True
            w = self._win
            self._limits()
            w.winId()
            w.cloak(True)
            still = quiet or bool(w.windowFlags() & Qt.FramelessWindowHint)
            w.setAttribute(Qt.WA_ShowWithoutActivating, still)
            # Qt reads the attribute only when it makes the native window, and that exists already
            w.windowHandle().setProperty("_q_showWithoutActivating", still)
            w.show()
            if self._place:
                self._put()
                self._place = None
            w.update()
            self._native_move()
            QTimer.singleShot(120, lambda: w.cloaked and w.cloak(False))

    def _unseen(self):
        """Something changed that lies outside the visible part of its container."""

    def _dirt(self, x, y, w, h):
        self._win.update(x, y, w, h)

    def _present(self):
        if self._mapped and not self._dead:
            self._win.repaint(self._win.rect()) if self._win.cloaked else None

    # ---- native notifications
    def _native_size(self, w, h):
        if self._dead or not hasattr(self, "_o"):
            return
        if (w, h) == (self._w, self._h):
            return
        if self._mapped and self._geo is None and not self._flushing and (w, h) != (self._rw, self._rh):
            self._geo = (w, h)
        elif self._geo is not None:
            self._geo = (w, h)
        self._w, self._h = w, h
        self._org = None
        self._conf.append(self)
        self._mark()
        self._win.update()
        if not self._flushing:
            self._flush()

    def _native_move(self):
        self._org = None
        if not self._dead and self._mapped and not self._win.isMinimized():
            r = ctypes.wintypes.RECT()
            user32.GetWindowRect(ctypes.c_void_p(self._hwnd()), ctypes.byref(r))
            if (r.left, r.top) != (self._x, self._y):
                self._x, self._y = r.left, r.top
                self._conf.append(self)
                sched.wake()

    def _native_state(self):
        if self._win.isMinimized():
            self._org = None
        elif self._wanted == "iconic":
            self._wanted = "normal"

    def _origin(self):
        if self._org is None:
            p = ctypes.wintypes.POINT(0, 0)
            user32.ClientToScreen(ctypes.c_void_p(self._hwnd()), ctypes.byref(p))
            if not self._mapped:
                return p.x, p.y
            self._org = (p.x, p.y)
        return self._org

    # ---- focus
    def _activation(self, on):
        if on == self._active or self._dead:
            return
        self._active = on
        if self._focus is None or self._focus._dead:
            self._focus = self
        f = self._focus
        if on:
            for t in _tops:
                if t is not self and t._active:
                    t._activation(False)
        # The top-level hears about focus entering or leaving any of its children.
        if f is not self:
            fire(self, "FocusIn" if on else "FocusOut")
        if not f._dead:
            f._focused(on)
            fire(f, "FocusIn" if on else "FocusOut")
        if on and _grab is not None and not _grab._dead and _grab._top is not self and _grab._top._mapped:
            g = _grab._top
            QTimer.singleShot(0, lambda: g._dead or g._activate())

    def _set_focus(self, w):
        old = self._focus
        if old is w:
            return
        self._focus = w
        if not self._active:
            return
        if old is not None and not old._dead:
            old._focused(False)
            fire(old, "FocusOut")
        if not w._dead and self._focus is w:
            w._focused(True)
            fire(w, "FocusIn")

    def _activate(self):
        self._show_if_wanted()
        if quiet:
            return
        self._win.raise_()
        self._win.activateWindow()

    # ---- pointer
    def _redirect(self, w):
        """While a grab is active, input outside its subtree goes to the grab window."""
        g = _grab
        if g is None or g._dead:
            return w
        n = w
        while n is not None:
            if n is g:
                return w
            n = n.master
        return g

    def _emit(self, w, typ, gx, gy, detail, state, **kw):
        ox, oy = w._top._origin()
        x, y = w._pos()
        ev = Event(typ, w, gx - ox - x, gy - oy - y, gx, gy, state=state, **kw)
        return fire(w, typ, detail, state, ev)

    def _cross(self, new, gx, gy, state, x, y):
        old = self._over
        if old is new:
            return
        self._over = new
        a, b = [], []
        n = old
        while n is not None:
            a.append(n)
            n = None if n._istop else n.master
        n = new
        while n is not None:
            b.append(n)
            n = None if n._istop else n.master
        common = next((w for w in a if w in b), None)
        leave = a[:a.index(common)] if common in a else a
        enter = b[:b.index(common)] if common in b else b
        if old is not None and old not in leave:
            leave = [old] + leave
        for w in leave:
            if not w._dead:
                self._emit(w, "Leave", gx, gy, None, state)
        for w in reversed(enter):
            if not w._dead:
                self._emit(w, "Enter", gx, gy, None, state)
        if new is not None and new not in enter and not new._dead:
            self._emit(new, "Enter", gx, gy, None, state)
        if new is not None and not new._dead:
            self._win.setCursor(_CURSORS.get(str(new._cursor()), Qt.ArrowCursor))

    def _pointer(self, typ, x, y, gx, gy, num, state):
        hit = self._hit(x, y) if 0 <= x < self._w and 0 <= y < self._h else None
        target = self._pressed if self._pressed is not None and not self._pressed._dead else None
        over = hit
        if target is not None:
            # With a button held only the pressed widget sees the pointer enter and leave.
            over = target if hit is target else None
        elif over is not None and self._redirect(over) is not over:
            over = None
        self._cross(over, gx, gy, state, x, y)
        w = target or (self._redirect(hit) if hit is not None else self._redirect(self))
        if w._dead:
            return
        if typ == "ButtonPress":
            state &= ~(128 << num) if num < 4 else ~0
            if target is None:
                self._pressed = w
            self._emit(w, typ, gx, gy, num, state, num=num)
        elif typ == "ButtonRelease":
            if not state & 0x700 & ~(128 << num):
                self._pressed = None
            self._emit(w, typ, gx, gy, num, state | (128 << num), num=num)
            if self._pressed is None and not self._dead and target is not None:
                hit = self._hit(x, y) if 0 <= x < self._w and 0 <= y < self._h else None
                if hit is not None and self._redirect(hit) is not hit:
                    hit = None
                self._cross(hit, gx, gy, state, x, y)
        else:
            self._emit(w, typ, gx, gy, None, state)

    def _wheel(self, x, y, gx, gy, delta, state):
        w = self._redirect(self._hit(x, y))
        self._emit(w, "MouseWheel", gx, gy, None, state, delta=delta)

    def _keyev(self, typ, ks, vk, text, state):
        w = self._focus if self._focus is not None and not self._focus._dead else self
        g = _grab
        if g is not None and not g._dead and g._top is not self:
            w = g._top._focus or g
        ox, oy = QCursor.pos().x(), QCursor.pos().y()
        x, y = w._pos()
        o = w._top._origin()
        ev = Event(typ, w, ox - o[0] - x, oy - o[1] - y, ox, oy, keysym=ks, keycode=vk, char=text, state=state,
                   keysym_num=0)
        fire(w, typ, ks, state, ev)

    # ---- wm commands
    def title(self, s=None):
        if s is None:
            return self._title
        self._title = str(s)
        self._win.setWindowTitle(self._title)
    wm_title = title

    def _put(self):
        """Tk positions the outer window rectangle, Qt leaves out the invisible resize border."""
        x, y = self._place
        if self._mapped:
            # Qt's own move would first show the window beside its place, by the width of that border
            if self._outer() == (x, y):
                return
        else:
            self._win.move(x, y)
        user32.SetWindowPos(ctypes.c_void_p(self._hwnd()), None, x, y, 0, 0, 0x15)

    def _outer(self):
        r = ctypes.wintypes.RECT()
        user32.GetWindowRect(ctypes.c_void_p(self._hwnd()), ctypes.byref(r))
        return r.left, r.top

    def _put_idle(self):
        if self._place and not self._dead and self._mapped:
            # as in Tk: a direct Win32 move made after geometry() replaces the position still waiting
            if self._outer() == self._before:
                self._put()
            self._place = None

    def geometry(self, g=None):
        self._alive()
        if g is None:
            return f"{self._w}x{self._h}+{self._x}+{self._y}"
        if g == "":
            self._geo = None
            self._mark()
            return ""
        m = re.fullmatch(r"=?(?:(\d+)x(\d+))?(?:([+-])(-?\d+)([+-])(-?\d+))?", str(g).strip())
        if not m:
            raise TclError(f'bad geometry specifier "{g}"')
        if m[1]:
            self._geo = (int(m[1]), int(m[2]))
            self._mark()
        if m[3]:
            x, y = int(m[4]), int(m[6])
            if m[3] == "-":
                x = self.winfo_screenwidth() - self._w - x
            if m[5] == "-":
                y = self.winfo_screenheight() - self._h - y
            self._pos_set = True
            self._place = x, y
            if self._mapped:
                # Tk moves a visible window when it goes idle
                self._before = self._outer()
                sched.after_idle(self._put_idle)
                return ""
            self._put()
            self._org = None
            if (x, y) != (self._x, self._y):
                self._x, self._y = x, y
                self._conf.append(self)
                sched.wake()
        return ""
    wm_geometry = geometry

    def minsize(self, width=None, height=None):
        if width is None:
            return self._min
        self._min = (int(width), int(height))
        self._limits()
        self._mark()
    wm_minsize = minsize

    def maxsize(self, width=None, height=None):
        if width is None:
            return self._max or (self.winfo_screenwidth(), self.winfo_screenheight())
        self._max = (int(width), int(height))
        self._limits()
        self._mark()
    wm_maxsize = maxsize

    def _flag(self, f, on):
        w = self._win
        if bool(w.windowFlags() & f) == bool(on):
            return
        vis = w.isVisible()
        w.setWindowFlag(f, bool(on))
        if self._transient is not None:
            self._own()
        if vis:
            w.show()

    def resizable(self, width=None, height=None):
        if width is None:
            return self._resiz
        self._resiz = (boolean(width), boolean(height if height is not None else width))
        self._flag(Qt.MSWindowsFixedSizeDialogHint, not any(self._resiz))
        self._limits()
    wm_resizable = resizable

    def overrideredirect(self, flag=None):
        if flag is None:
            return bool(self._win.windowFlags() & Qt.FramelessWindowHint)
        on = boolean(flag)
        self._flag(Qt.FramelessWindowHint, on)
        self._flag(Qt.Tool, on)
        self._flag(Qt.NoDropShadowWindowHint, on)
    wm_overrideredirect = overrideredirect

    def attributes(self, *a, **kw):
        for k, v in kw.items():
            a += ("-" + k, v)
        if not a:
            return tuple(x for i in self._attrs.items() for x in i)
        if len(a) == 1:
            return self._attrs.get(a[0] if a[0].startswith("-") else "-" + a[0])
        for k, v in zip(a[::2], a[1::2]):
            self._attrs[k] = v
            if k == "-alpha":
                self._win.setWindowOpacity(float(v))
            elif k == "-topmost":
                h = self._hwnd()
                if not self._win.isVisible():
                    self._flag(Qt.WindowStaysOnTopHint, boolean(v))
                else:
                    user32.SetWindowPos(ctypes.c_void_p(h), ctypes.c_void_p(-1 if boolean(v) else -2), 0, 0, 0, 0, 0x13)
            elif k == "-disabled":
                self._win.setEnabled(not boolean(v))
            elif k == "-fullscreen":
                self._win.showFullScreen() if boolean(v) else self._win.showNormal()
            elif k == "-toolwindow":
                self._flag(Qt.Tool, boolean(v))
    wm_attributes = attributes

    def transient(self, master=None):
        if master is None:
            return self._transient
        self._transient = find_widget(master)._top
        self._own()
    wm_transient = transient

    def _own(self):
        self._win.winId()
        self._transient._win.winId()
        self._win.windowHandle().setTransientParent(self._transient._win.windowHandle())

    def protocol(self, name=None, func=None):
        if func is None:
            return self._protocols.get(name)
        self._protocols[name] = func
    wm_protocol = protocol

    def withdraw(self):
        self._wanted = "withdrawn"
        self._mapped = False
        self._win.hide()
    wm_withdraw = withdraw

    def deiconify(self):
        self._wanted = "normal"
        if self._win.isMinimized():
            self._win.showNormal()
            self._mapped = True
        else:
            self._flush()
            self._show_if_wanted()
        if not self._win.windowFlags() & Qt.FramelessWindowHint:
            self._win.raise_()
            if not quiet:
                self._win.activateWindow()
    wm_deiconify = deiconify

    def iconify(self):
        self._wanted = "iconic"
        self._mapped = True
        self._win.showMinimized()
    wm_iconify = iconify

    def state(self, s=None):
        self._alive()
        if s is None:
            if self._wanted == "withdrawn":
                return "withdrawn"
            if self._win.isMinimized():
                return "iconic"
            if self._win.isMaximized():
                return "zoomed"
            return "normal"
        if s == "zoomed":
            self._wanted, self._mapped = "normal", True
            self._win.showMaximized()
        else:
            {"normal": self.deiconify, "iconic": self.iconify, "withdrawn": self.withdraw}[s]()
    wm_state = state

    def iconphoto(self, default=False, *images):
        ic = QIcon()
        for i in images:
            ic.addPixmap(find_image(i).pix)
        self._win.setWindowIcon(ic)
        if default:
            app.setWindowIcon(ic)
    wm_iconphoto = iconphoto

    def iconbitmap(self, bitmap=None, default=None):
        ic = QIcon(str(bitmap or default))
        self._win.setWindowIcon(ic)
        if default:
            app.setWindowIcon(ic)
    wm_iconbitmap = iconbitmap

    def frame(self):
        return hex(self._hwnd())
    wm_frame = frame

    def aspect(self, *a):
        return None

    def group(self, *a):
        return None

    def _raise(self):
        self._win.raise_()

    def _lowertop(self):
        self._win.lower()

    def _teardown(self):
        self._mapped = False
        self._dirtyset = []
        if self in _tops:
            _tops.remove(self)
        w = self._win
        act = self._active
        if act and self._transient is not None and not self._transient._dead and self._transient._mapped:
            self._transient._activate()     # while this program still is the active one, so nothing else can get in between
        w.hide()
        w.setMouseTracking(False)
        w.deleteLater()


class _ListboxBase:
    pass


def _cursor(self):
    n = self
    while n is not None:
        c = n._o.get("cursor", "")
        if c not in ("", None):
            return c
        if n._istop:
            break
        n = n.master
    return ""


Misc._cursor = _cursor
Misc._focused = lambda self, on: None


def _marshal(name):
    f = getattr(Misc, name)

    def g(self, *a, **k):
        if threading.get_ident() != _main:
            return sched.call(lambda: f(self, *a, **k))
        return f(self, *a, **k)
    g.__name__ = name
    return g


for _n in ("pack_configure", "pack_forget", "grid_configure", "grid_forget", "grid_remove", "place_configure",
           "place_forget", "destroy", "update", "update_idletasks", "focus_set", "focus_force", "bind", "unbind",
           "lift", "lower", "grab_set", "grab_release"):
    setattr(Misc, _n, _marshal(_n))
Misc.pack, Misc.grid, Misc.place = Misc.pack_configure, Misc.grid_configure, Misc.place_configure
Misc.forget, Misc.tkraise, Misc.focus = Misc.pack_forget, Misc.lift, Misc.focus_set


def start_app():
    """Create the Qt application once, in physical pixels like the Tk interface."""
    global app, sched, _main
    if app is None:
        _main = threading.get_ident()
        os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
        os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.window=false")
        app = QApplication.instance() or QApplication(sys.argv[:1])
        app.setQuitOnLastWindowClosed(False)
        sched = Scheduler()
    return app
