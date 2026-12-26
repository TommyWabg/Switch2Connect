"""tkinter.ttk subset: Combobox, Scrollbar and Progressbar in the clam look."""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QPolygon

from . import core
from .core import Misc, TclError, add_binding, boolean, draw_relief, find_widget, fire, fmt, px, qc, rgb, run
from .font import resolve, splitlist
from .widgets import Entry, Frame as _TkFrame, Label as _TkLabel, Listbox, Toplevel, Widget

_CLAM = {"background": "#dcdad5", "foreground": "#000000", "bordercolor": "#9e9a91", "darkcolor": "#cfcdc8",
         "lightcolor": "#eeebe7", "troughcolor": "#bab5ab", "fieldbackground": "#ffffff", "arrowcolor": "#000000",
         "selectbackground": "#4a6984", "selectforeground": "#ffffff", "font": "TkDefaultFont"}
_style, _maps = {}, {}
_theme = ["clam"]


class Style:
    def __init__(self, master=None):
        pass

    def theme_use(self, themename=None):
        if themename is None:
            return _theme[0]
        _theme[0] = themename

    def theme_names(self):
        return ("clam",)

    def configure(self, style, query_opt=None, **kw):
        d = _style.setdefault(style, {})
        if not kw:
            return d.get(query_opt) if query_opt else dict(d)
        d.update(kw)
        _refresh()

    def map(self, style, query_opt=None, **kw):
        d = _maps.setdefault(style, {})
        if not kw:
            return d.get(query_opt) if query_opt else dict(d)
        d.update(kw)
        _refresh()

    def lookup(self, style, option, state=None, default=None):
        return look(style, option, state or (), default)

    def layout(self, style, layoutspec=None):
        return []


def look(style, opt, states=(), default=None):
    parts = style.split(".")
    for i in range(len(parts)):
        s = ".".join(parts[i:])
        for *cond, val in _maps.get(s, {}).get(opt, ()):
            if all((c[1:] not in states) if c.startswith("!") else c in states for c in cond):
                return val
    for i in range(len(parts)):
        s = ".".join(parts[i:])
        if opt in _style.get(s, {}):
            return _style[s][opt]
    return _CLAM.get(opt, default)


def _refresh():
    for w in list(core._by_name.values()):
        if isinstance(w, _T):
            w._measure()
            w._damage()


class _T(Widget):
    _st = ""

    def __init__(self, master=None, **kw):
        self._states = set()
        super().__init__(master, **kw)

    def _look(self, opt, default=None):
        st = set(self._states)
        s = self._o.get("state", "normal")
        if s in ("readonly", "disabled"):
            st.add(s)
        return look(str(self._o["style"] or self._st), opt, st, default)

    def _c(self, opt):
        return rgb(self._look(opt))

    def state(self, spec=None):
        if spec is None:
            return tuple(self._states)
        for s in spec:
            self._states.discard(s[1:]) if s.startswith("!") else self._states.add(s)
        self._damage()

    def instate(self, spec, callback=None, *a, **k):
        r = all((s[1:] not in self._states) if s.startswith("!") else s in self._states for s in spec)
        return callback(*a, **k) if r and callback else r


class Frame(_TkFrame):
    pass


class Label(_TkLabel):
    pass


# ------------------------------------------------------------------ Combobox

class Combobox(_T):
    _key = "ttk.Combobox"
    _st = "TCombobox"

    def __init__(self, master=None, **kw):
        self._s = ""
        self._pop = None
        super().__init__(master, **kw)

    def _reconf(self, ch):
        if "textvariable" in ch:
            v = self._link("textvariable", self._from_var)
            if v is not None:
                self._s = fmt(v._raw())
        self._measure()
        self._damage()

    def _from_var(self):
        self._s = fmt(self._varw["textvariable"][0]._raw())
        self._damage()

    def _asize(self):
        return int(look("TCombobox", "arrowsize", (), 14) or 14)

    def _measure(self):
        f = self._f = resolve(self._o["font"])
        a = self._asize()
        # field border 2 + padding 1 around the text; arrow box on the right
        self._request(int(self._o["width"]) * f.zero + a + 4 + 3, max(f.linespace + 2, a) + 4)

    def _paint(self, p, x, y):
        w, h, f = self._w, self._h, self._f
        bc, fb = self._c("bordercolor"), self._c("fieldbackground")
        p.fillRect(x, y, w, h, qc(bc))
        p.fillRect(x + 1, y + 1, w - 2, h - 2, qc(self._c("lightcolor")))
        p.fillRect(x + 2, y + 2, w - 4, h - 4, qc(fb))
        a = self._asize()
        ax = x + w - a - 2
        p.fillRect(ax, y + 2, a, h - 4, qc(self._c("background")))
        # downward arrow, 7 wide
        p.setPen(Qt.NoPen)
        cx, cy = x + w - 8, y + (h - 4) // 2
        ac = qc(self._c("arrowcolor"))
        for i in range(ARROW):
            p.fillRect(cx - (ARROW - 1 - i), cy + i, 2 * (ARROW - 1 - i) + 1, 1, ac)
        l, r = x + 3, ax - 1
        s = self._s
        tw = f.measure(s)
        j = self._o["justify"]
        tx = l if tw >= r - l or j == "left" else l + (r - l - tw - 1) // 2 if j == "center" else r - tw
        c = p._clip
        a0, a1 = max(c[0], l), min(c[2], r)
        if a0 < a1:
            p.setClipRect(a0, c[1], a1 - a0, c[3] - c[1])
            ty = y + (h - f.linespace) // 2
            if s and self._top._focus is self and self._top._active and self._o["state"] == "readonly" and self._selon:
                sb = self._c("selectbackground")
                p.fillRect(tx, ty, tw, f.linespace, qc(sb))
                self._text(p, f, s, tx, ty, self._c("selectforeground"), sb)
            else:
                self._text(p, f, s, tx, ty, self._c("foreground"), fb)
            p.setClipRect(c[0], c[1], c[2] - c[0], c[3] - c[1])
    _selon = False

    def _focused(self, on):
        self._damage()

    def cget(self, k):
        if k == "values":
            return self._vals()
        return super().cget(k)
    __getitem__ = cget

    def _vals(self):
        return splitlist(self._o["values"]) if self._o["values"] else ()

    def get(self):
        self._alive()
        return self._s

    def set(self, value):
        self._alive()
        self._s = fmt(value)
        if "textvariable" in self._varw:
            self._varw["textvariable"][0].set(self._s)
        self._damage()

    def current(self, newindex=None):
        v = [fmt(i) for i in self._vals()]
        if newindex is None:
            return v.index(self._s) if self._s in v else -1
        self.set(v[int(newindex)])

    def selection_clear(self):
        self._selon = False
        self._damage()
    select_clear = selection_clear

    def selection_range(self, a, b):
        self._selon = True
        self._damage()
    select_range = selection_range

    def icursor(self, i):
        pass

    def index(self, i):
        return len(self._s)

    def _pick(self, i):
        self.current(i)
        self.selection_range(0, "end")
        self.event_generate("<<ComboboxSelected>>")

    # drop-down
    def _popdown_path(self):
        return f"{self}.popdown"

    def _post(self):
        if self._o["state"] == "disabled":
            return
        c = self._o["postcommand"]
        if callable(c):
            c()
        vals = self._vals()
        self._unpost()
        self._states.add("pressed")
        t = self._pop = Toplevel(self, name="popdown", bg=self._c("bordercolor"))
        t._wanted = "withdrawn"
        t.overrideredirect(True)
        f = _TkFrame(t, name="f", bg=rgb_name(self._c("background")))
        rows = max(1, min(int(self._o["height"]), len(vals)))
        lb = Listbox(f, vals, rows, "TkDefaultFont", name="l")
        lb._sb = None
        if len(vals) > rows:
            sb = Scrollbar(f, orient="vertical", command=lb.yview)
            sb.pack(side="right", fill="y")
            lb._sb = sb
        lb.pack(side="left", fill="both", expand=True)
        f.pack(fill="both", expand=True, padx=1, pady=1)
        t._flush()
        x, y, w = self.winfo_rootx(), self.winfo_rooty() + self._h, self._w
        h = t._rh
        scr = self.winfo_vrooty() + self.winfo_vrootheight()
        if y + h > scr:
            y = self.winfo_rooty() - h
        t.geometry(f"{w}x{h}+{x}+{y}")
        lb.select(max(0, self.current()))
        t._transient = self._top
        t._own()
        t._wanted = "normal"
        t._flush()
        t._focus = lb
        t._activate()
        t._grab_before = core._grab
        core._grab = t
        t.bind("<FocusOut>", lambda e: self.after(1, self._lost_focus))
        self._damage()

    def _lost_focus(self):
        if self._pop is not None and not self._pop._active:
            self._unpost()

    def _unpost(self):
        self._states.discard("pressed")
        t, self._pop = self._pop, None
        if t is not None and not t._dead:
            g = getattr(t, "_grab_before", None)
            t.destroy()
            if g is not None and not g._dead and core._grab is None:
                core._grab = g
            if not self._dead:
                self._top._activate()
                self.focus_set()
        self._damage()

    def _teardown(self):
        self._pop = None


ARROW = 5


def rgb_name(v):
    return f"#{v:06x}"


def _cb_down(e):
    w = e.widget
    if w._o["state"] == "disabled":
        return
    w.focus_set()
    w._post()


def _cb_wheel(e):
    w = e.widget
    if w._o["state"] == "disabled":
        return
    i = w.current() + (-1 if e.delta > 0 else 1)
    if 0 <= i < len(w._vals()):
        w._pick(i)


add_binding("TCombobox", "<Button-1>", _cb_down, False)
add_binding("TCombobox", "<Down>", lambda e: e.widget._post(), False)
add_binding("TCombobox", "<MouseWheel>", _cb_wheel, False)


def _lb_cb(w):
    return w._top.master


def _lb_motion(e):
    w = e.widget
    if 0 <= e.x < w._w and 0 <= e.y < w._h:
        w._cur = w.nearest(e.y)
        w._damage()


def _lb_release(e):
    w = e.widget
    if 0 <= e.x < w._w and 0 <= e.y < w._h:
        w._cur = w.nearest(e.y)
        _lb_accept(e)


def _lb_accept(e):
    w = e.widget
    cb, i = _lb_cb(w), w._cur
    cb._unpost()
    if i >= 0:
        cb._pick(i)
    return "break"


def _lb_cancel(e):
    _lb_cb(e.widget)._unpost()
    return "break"


def _lb_move(d):
    def f(e):
        w = e.widget
        w.select(max(0, min(len(w._items) - 1, w._cur + d)))
        return "break"
    return f


def _lb_page(d):
    return lambda e: _lb_move(d * max(1, e.widget._nrows - 1))(e)


def _lb_tab(e):
    """Chooses the row and goes on to the next control"""
    cb = _lb_cb(e.widget)
    _lb_accept(e)
    if not cb._dead:
        e.widget = cb
        core._on_tab(e)
    return "break"


def _lb_wheel(e):
    e.widget.scroll(e.widget._first - int(e.delta / 120) * 3)
    return "break"


for _s, _f in (("<Motion>", _lb_motion), ("<ButtonRelease-1>", _lb_release), ("<Return>", _lb_accept),
               ("<Escape>", _lb_cancel), ("<Up>", _lb_move(-1)), ("<Down>", _lb_move(1)), ("<MouseWheel>", _lb_wheel),
               ("<Prior>", _lb_page(-1)), ("<Next>", _lb_page(1)), ("<Control-Home>", _lb_move(-10 ** 6)),
               ("<Control-End>", _lb_move(10 ** 6)), ("<Tab>", _lb_tab)):
    add_binding("ComboListbox", _s, _f, False)


# ------------------------------------------------------------------ Scrollbar

class Scrollbar(_T):
    _key = "ttk.Scrollbar"
    _st = "Vertical.TScrollbar"

    def __init__(self, master=None, **kw):
        self._a, self._b = 0.0, 1.0
        self._grip = None
        super().__init__(master, **kw)

    def _measure(self):
        n = self._n()
        self._request(*((n, 2 * n) if self._o["orient"] == "vertical" else (2 * n, n)))

    def _n(self):
        return max(4, int(self._look("arrowsize", 14)) + 2)

    def _thumb(self):
        n = self._n()
        h = self._h - 2 * n
        a = int(self._a * h)
        return n + a, max(n, int(self._b * h) - a)

    def _box(self, p, x, y, w, h):
        """raised part: border, light top/left, dark bottom/right"""
        p.fillRect(x, y, w, h, qc(self._c("bordercolor")))
        p.fillRect(x + 1, y + 1, w - 2, h - 2, qc(self._c("darkcolor")))
        p.fillRect(x + 1, y + 1, w - 3, h - 3, qc(self._c("lightcolor")))
        p.fillRect(x + 2, y + 2, w - 4, h - 4, qc(self._c("background")))

    def _paint(self, p, x, y):
        p.fillRect(x, y, self._w, self._h, qc(self._c("bordercolor")))
        p.fillRect(x + 1, y + 1, self._w - 2, self._h - 2, qc(self._c("troughcolor")))
        t, n = self._thumb()
        full = self._a <= 0 and self._b >= 1
        if full:
            self._states.add("disabled")
        else:
            self._states.discard("disabled")
        s = self._n()
        for a, b in ((0, s), (self._h - s, s), (t, n)):
            self._box(p, x, y + a, self._w, b)

    def set(self, a, b):
        a, b = float(a), float(b)
        if (a, b) != (self._a, self._b):
            self._a, self._b = a, b
            self._damage()

    def get(self):
        return self._a, self._b

    def _do(self, *a):
        c = self._o["command"]
        if callable(c):
            c(*a)


def _sb_down(e):
    w = e.widget
    t, n = w._thumb()
    if w._a <= 0 and w._b >= 1:
        return
    if e.y < t:
        w._do("scroll", "-1", "pages")
    elif e.y >= t + n:
        w._do("scroll", "1", "pages")
    else:
        w._grip = (e.y, w._a)
        w._states.add("pressed")
        w._damage()


def _sb_drag(e):
    w = e.widget
    if w._grip and w._h > 2:
        w._do("moveto", repr(w._grip[1] + (e.y - w._grip[0]) / (w._h - 2)))


def _sb_up(e):
    e.widget._grip = None
    e.widget._states.discard("pressed")
    e.widget._damage()


def _sb_hover(on):
    def f(e):
        (e.widget._states.add if on else e.widget._states.discard)("active")
        e.widget._damage()
    return f


for _s, _f in (("<Button-1>", _sb_down), ("<B1-Motion>", _sb_drag), ("<ButtonRelease-1>", _sb_up),
               ("<Enter>", _sb_hover(True)), ("<Leave>", _sb_hover(False))):
    add_binding("TScrollbar", _s, _f, False)


class Progressbar(_T):
    _key = "ttk.Progressbar"
    _st = "Horizontal.TProgressbar"

    def _reconf(self, ch):
        if "variable" in ch:
            self._link("variable", self._damage)
        super()._reconf(ch)

    def _measure(self):
        self._request(px(self._o["length"]), 18)

    def _val(self):
        v = self._varw.get("variable")
        try:
            return float(v[0]._raw() if v else self._o["value"])
        except (TypeError, ValueError):
            return 0.0

    def _paint(self, p, x, y):
        w, h = self._w, self._h
        p.fillRect(x, y, w, h, qc(self._c("bordercolor")))
        p.fillRect(x + 1, y + 1, w - 2, h - 2, qc(self._c("troughcolor")))
        m = float(self._o["maximum"]) or 100
        n = int(w * max(0, min(1, self._val() / m))) - 4
        if n > 2:
            bc = qc(self._c("bordercolor"))
            p.fillRect(x + 3, y + 2, n - 2, h - 4, bc)
            p.fillRect(x + 2, y + 3, n, h - 6, bc)
            p.fillRect(x + 3, y + 3, n - 2, h - 6, qc(self._c("darkcolor")))
            p.fillRect(x + 3, y + 3, n - 3, h - 7, qc(self._c("lightcolor")))
            p.fillRect(x + 4, y + 4, n - 4, h - 8, qc(self._c("background")))

    def step(self, amount=1.0):
        v = self._val() + amount
        self["value"] = v

    def start(self, interval=None):
        pass

    def stop(self):
        pass
