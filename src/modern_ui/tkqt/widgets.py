"""The Tk widget classes used by the application, drawn with Qt."""
import math
import time

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication, QPen, QPolygon

from . import core, gdi
from .core import (Misc, TclError, Wm, _bindings, _commands, add_binding, boolean, draw_relief, find_image, fire,
                   fmt, px, qc, rgb, run, shadows)
from .font import resolve, splitlist


class Widget(Misc):
    def __init__(self, master=None, cnf=None, **kw):
        kw = {**(cnf or {}), **kw}
        name = kw.pop("name", None)
        if "class_" in kw:
            kw.pop("class_")
        self._setup(master if master is not None else core._default_root, self._key, kw, name)

    def _edge(self, p, x, y, bg=None, ring=True):
        """highlight ring, 3-D border; returns the inset"""
        o = self._o
        hl, bd = max(0, px(o.get("highlightthickness", 0))), px(o.get("borderwidth", 0))
        w, h = self._w, self._h
        if hl and ring:
            foc = self._top._focus is self and self._top._active
            draw_relief(p, rgb(o["highlightcolor" if foc else "highlightbackground"]), x, y, w, h, hl, "flat")
        if not ring:
            hl = 0  # buttons on Windows draw no ring; the 3-D border is at the very edge
        if bd and o["relief"] != "flat":
            draw_relief(p, rgb(o["background"]) if bg is None else bg, x + hl, y + hl, w - 2 * hl, h - 2 * hl, bd,
                        o["relief"])
        return hl + bd


BaseWidget = Widget


class Frame(Widget):
    _key = "Frame"

    def _reconf(self, ch):
        if not self._slaves or not self._prop:
            w, h = px(self._o["width"]), px(self._o["height"])
            if w > 0 or h > 0:
                self._request(w, h)
        if ch & {"padx", "pady", "borderwidth", "highlightthickness"} and (self._slaves or self._placed):
            self._mark()
        self._damage()

    def _paint(self, p, x, y):
        o = self._o
        p.fillRect(x, y, self._w, self._h, qc(rgb(o["background"])))
        if o["borderwidth"] or o["highlightthickness"]:
            self._edge(p, x, y)


class LabelFrame(Frame):
    _key = "LabelFrame"

    def _label(self):
        f = resolve(self._o["font"])
        t = str(self._o["text"])
        return (f, t, f.measure(t) + 2, f.linespace + 2) if t else (f, "", 0, 0)

    def _insets(self):
        o = self._o
        hl, bd, X, Y = (px(o[k]) for k in ("highlightthickness", "borderwidth", "padx", "pady"))
        b = hl + bd
        top = hl + max(bd, self._label()[3])
        return b + X, top + Y, b + X, b + Y

    def _minreq(self):
        _, t, w, h = self._label()
        o = self._o
        b = px(o["highlightthickness"]) + px(o["borderwidth"])
        return (w + 2 * (b + 4), h + 2 * b) if t else (0, 0)

    def _reconf(self, ch):
        super()._reconf(ch)
        if ch & {"font", "text"}:
            self._mark()

    def _paint(self, p, x, y):
        o = self._o
        bg = rgb(o["background"])
        p.fillRect(x, y, self._w, self._h, qc(bg))
        f, t, lw, lh = self._label()
        hl, bd = px(o["highlightthickness"]), px(o["borderwidth"])
        off = lh // 2 if lh > bd else 0
        draw_relief(p, bg, x + hl, y + hl + off, self._w - 2 * hl, self._h - 2 * hl - off, bd, o["relief"])
        if t:
            lx = x + hl + bd + 4
            p.fillRect(lx, y + hl, min(lw, self._w - 2 * (hl + bd + 4)), lh, qc(bg))
            self._text(p, f, t, lx + 1, y + hl + 1, rgb(o["foreground"]), bg)


class Toplevel(Wm, Frame):
    _key = "Toplevel"
    _istop = True

    def __init__(self, master=None, cnf=None, **kw):
        self._init_top()
        Frame.__init__(self, master, cnf, **kw)
        self._title = self._name
        self.title(core._default_root._title if core._default_root else "tk")
        self._w = self._h = 200
        self._win.resize(200, 200)
        self._mark()

    def _damage(self, rx=0, ry=0, rw=None, rh=None):
        if self._mapped:
            self._win.update()


class Tk(Wm, Frame):
    _key = "Tk"
    _istop = True

    def __init__(self, screenName=None, baseName=None, className="Tk", useTk=True, sync=False, use=None):
        core.start_app()
        self._init_top()
        core._default_root = self
        self._setup(None, "Tk", {})
        self.title("tk")
        self._w = self._h = 200
        self._mark()

    _damage = Toplevel._damage

    def destroy(self):
        Frame.destroy(self)
        if core._default_root is self:
            core._default_root = None
        core.app.quit()

    def report_callback_exception(self, exc, val, tb):
        import sys
        import traceback
        print("Exception in Tkinter callback", file=sys.stderr)
        traceback.print_exception(exc, val, tb)


def _wrap(font, text, wrap):
    """Lines as Tk_ComputeTextLayout breaks them: at spaces, else inside the word."""
    out = []
    for para in text.replace("\t", "        ").split("\n"):
        if wrap <= 0 or font.measure(para) <= wrap:
            out.append(para)
            continue
        while para:
            if font.measure(para) <= wrap:
                out.append(para)
                break
            lo, hi = 1, len(para)
            while lo < hi:
                m = (lo + hi + 1) // 2
                if font.measure(para[:m]) <= wrap:
                    lo = m
                else:
                    hi = m - 1
            cut = lo
            if cut < len(para) and para[cut] != " ":
                s = para.rfind(" ", 0, cut)
                if s > 0:
                    cut = s
            out.append(para[:cut].rstrip(" "))
            para = para[cut:].lstrip(" ")
    return out


class Label(Widget):
    """Also the base of the button family: text or image in an anchored box."""
    _keep = ()          # texts there is always room for (stay.py)
    _key = "Label"
    _kind = "label"

    def _reconf(self, ch):
        if "textvariable" in ch:
            v = self._link("textvariable", self._from_var)
            if v is not None:
                self._o["text"] = fmt(v._raw())
        if ch - _PAINT_ONLY:
            self._measure()
        self._damage()

    def _from_var(self):
        if not self._dead:
            self.configure(text=fmt(self._varw["textvariable"][0]._raw()))

    def _measure(self):
        o = self._o
        self._img = im = find_image(o["image"])
        f = self._font = resolve(o["font"])
        inset = max(0, px(o["highlightthickness"])) + px(o["borderwidth"])
        self._ind = 0
        cw, ch = px(o["width"]) if im else int(o["width"] or 0), px(o["height"]) if im else int(o["height"] or 0)
        if im:
            self._lines, self._tw, self._th = [], im.width(), im.height()
            w, h = cw if cw > 0 else self._tw, ch if ch > 0 else self._th
        else:
            t = o["text"]
            self._lines = _wrap(f, t if isinstance(t, str) else str(t), px(o["wraplength"]))
            self._tw = max(map(f.measure, self._lines))
            self._th = len(self._lines) * f.linespace
            w, h = cw * f.avg if cw > 0 else max([self._tw, *map(f.measure, self._keep)]), ch * f.linespace if ch > 0 else self._th
            if self._kind in ("check", "radio") and boolean(o["indicatoron"]):
                self._ind = f.check[0]
                h += f.check[1]
            elif self._kind == "button":
                w += 2 if cw > 0 else f.button[0]
                h += f.button[1]
            w += 2 * px(o["padx"])
            h += 2 * px(o["pady"])
        self._request(w + self._ind + 2 * inset, h + 2 * inset)

    def _colors(self):
        o = self._o
        st = o["state"]
        if st == "disabled":
            return rgb(o["background"]), rgb(o["disabledforeground"] or "SystemDisabledText")
        if st == "active":
            return rgb(o["activebackground"]), rgb(o["activeforeground"])
        return rgb(o["background"]), rgb(o["foreground"])

    def _paint(self, p, x, y):
        o = self._o
        bg, fg = self._colors()
        w, h = self._w, self._h
        p.fillRect(x, y, w, h, qc(bg))
        an = "" if o["anchor"] == "center" else str(o["anchor"])
        inset = max(0, px(o["highlightthickness"])) + px(o["borderwidth"])
        padx, pady = (0, 0) if self._img else (px(o["padx"]), px(o["pady"]))
        tw, th = self._ind + self._tw, self._th
        if self._kind == "button" and not self._img:
            inset += 1
        tx = inset + padx if "w" in an else w - inset - padx - tw if "e" in an else int((w - tw) / 2)
        ty = inset + pady if "n" in an else h - inset - pady - th if "s" in an else int((h - th) / 2)
        if self._kind == "button":
            d = 1 if o["relief"] == "sunken" else 0
            tx += d
            ty += d
        if self._img:
            p.drawPixmap(x + tx, y + ty, self._img.pix)
        else:
            f, j, yy = self._font, o["justify"], y + ty
            for ln in self._lines:
                lx = x + tx + (self._ind and self._ind - 1)
                if j != "left":
                    lx += (self._tw - f.measure(ln)) // (2 if j == "center" else 1)
                self._text(p, f, ln, lx, yy, fg, bg)
                yy += f.linespace
        if self._ind:
            self._indicator(p, x + tx + 1, y + (h - 13) // 2)
        self._edge(p, x, y, bg, self._kind == "label")
        if self._kind != "label" and self._top._focus is self and self._top._active:
            if self._kind == "button":
                b = px(o["borderwidth"]) + 1
                _dotted(p, x + b, y + b, w - 2 * b, h - 2 * b, fg)
            else:
                _dotted(p, x + tx + self._ind - 2, y + ty - 1, self._tw + 4, th + 2, fg)


_PAINT_ONLY = {"background", "foreground", "activebackground", "activeforeground", "disabledforeground", "state",
               "command", "cursor", "takefocus", "relief", "highlightbackground", "highlightcolor", "anchor", "justify",
               "selectcolor"}


def _dotted(p, x, y, w, h, fg):
    if w < 2 or h < 2:
        return
    # the pattern of the Win32 DrawFocusRect
    c = qc(fg)
    for j in (0, h - 1):
        for i in range(1 + j % 2 if j % 2 else 1, w - 1, 2):
            p.fillRect(x + i, y + j, 1, 1, c)
    for i in (0, w - 1):
        for j in range(1 if i % 2 else 2, h - 1, 2):
            p.fillRect(x + i, y + j, 1, 1, c)


_priv = {"button": None, "window": None}


class Button(Label):
    _key = "Button"
    _kind = "button"

    def invoke(self):
        self._alive()
        if self._o["state"] == "disabled":
            return ""
        c = self._o["command"]
        if callable(c):
            return c()
        return ""

    def flash(self):
        pass


def _btn_enter(e):
    w = e.widget
    if w._o["state"] != "disabled":
        w._relief = w._o["relief"]
        if _priv["button"] is w:
            w.__class__.__mro__ and Misc.configure(w, relief="sunken", state="active")
            w._prelief = "sunken"
        elif w._o["overrelief"]:
            w._prelief = w._o["overrelief"]
            Misc.configure(w, relief=w._prelief)
    _priv["window"] = w


def _btn_leave(e):
    w = e.widget
    if w._o["state"] != "disabled":
        Misc.configure(w, state="normal")
    if getattr(w, "_relief", None) is not None:
        if getattr(w, "_prelief", None) == w._o["relief"]:
            Misc.configure(w, relief=w._relief)
        w._relief = w._prelief = None
    _priv["window"] = None


def _btn_down(e):
    w = e.widget
    if w._o["state"] != "disabled":
        if getattr(w, "_relief", None) is None:
            w._relief = w._o["relief"]
        _priv["button"] = w
        w._prelief = "sunken"
        Misc.configure(w, relief="sunken", state="active")


def _btn_up(e):
    w = e.widget
    if _priv["button"] is w:
        _priv["button"] = None
        if getattr(w, "_relief", None) is not None:
            if getattr(w, "_prelief", None) == w._o["relief"]:
                Misc.configure(w, relief=w._relief)
            w._relief = w._prelief = None
        if _priv["window"] is w and w._o["state"] != "disabled":
            Misc.configure(w, state="normal")
            w.invoke()


def _btn_space(e):
    w = e.widget
    if w._o["state"] != "disabled":
        w.invoke()


for _s, _f in (("<Enter>", _btn_enter), ("<Leave>", _btn_leave), ("<Button-1>", _btn_down),
               ("<ButtonRelease-1>", _btn_up), ("<space>", _btn_space)):
    add_binding("Button", _s, _f, False)


_RADIO = ("....dddd....", "..ddkkkkdd..", ".dkkffffkkl.", ".dkffffff.l.", "dkfffoofff.l", "dkffooooff.l",
          "dkffooooff.l", "dkfffoofff.l", ".dkffffff.l.", ".d..ffff..l.", "..ll....ll..", "....llll....")


class _Toggle(Label):
    def _reconf(self, ch):
        if "variable" in ch:
            if self._o["variable"] in ("", None):
                self._o["variable"] = str(self) if self._kind == "check" else "selectedButton"
            self._link("variable", self._damage)
        super()._reconf(ch)

    def _var(self):
        return self._varw["variable"][0]

    def _on(self):
        v = "onvalue" if self._kind == "check" else "value"
        return fmt(self._var()._raw()) == fmt(self._o[v])

    def _indicator(self, p, x, y):
        o = self._o
        bg, fg = rgb(o["background"]), rgb(o["foreground"])
        fill = rgb(o["selectcolor"] if o["state"] == "normal" else o["background"])
        on = self._on()
        if self._kind == "check":
            draw_relief(p, bg, x, y, 13, 13, 2, "sunken")
            p.fillRect(x + 2, y + 2, 9, 9, qc(fill))
            if on:
                for i in range(7):
                    p.fillRect(x + 3 + i, y + 5 + (i if i < 3 else 4 - i), 1, 3, qc(fg))
        else:
            light, dark = shadows(bg)
            col = {"d": dark, "k": 0, "f": fill, "l": light, "o": fg if on else fill}
            for j, row in enumerate(_RADIO):
                for i, c in enumerate(row):
                    if c != ".":
                        p.fillRect(x + i, y + j, 1, 1, qc(col[c]))

    def select(self):
        self._var().set(self._o["onvalue" if self._kind == "check" else "value"])

    def invoke(self):
        self._alive()
        if self._o["state"] == "disabled":
            return ""
        if self._kind == "check":
            self._var().set(self._o["offvalue"] if self._on() else self._o["onvalue"])
        else:
            self.select()
        c = self._o["command"]
        return c() if callable(c) else ""


class Checkbutton(_Toggle):
    _key = "Checkbutton"
    _kind = "check"

    def deselect(self):
        self._var().set(self._o["offvalue"])

    def toggle(self):
        self._var().set(self._o["offvalue"] if self._on() else self._o["onvalue"])


class Radiobutton(_Toggle):
    _key = "Radiobutton"
    _kind = "radio"

    def deselect(self):
        self._var().set("")


def _chk_enter(e):
    w = e.widget
    if w._o["state"] != "disabled" and _priv["button"] is w:
        Misc.configure(w, state="active")
    _priv["window"] = w


def _chk_leave(e):
    if e.widget._o["state"] != "disabled":
        Misc.configure(e.widget, state="normal")
    _priv["window"] = None


def _chk_down(e):
    if e.widget._o["state"] != "disabled":
        _priv["button"] = e.widget
        Misc.configure(e.widget, state="active")


def _chk_up(e):
    w = e.widget
    if _priv["button"] is w:
        _priv["button"] = None
        if _priv["window"] is w and w._o["state"] != "disabled":
            Misc.configure(w, state="normal")
            w.invoke()


for _c in ("Checkbutton", "Radiobutton"):
    for _s, _f in (("<Enter>", _chk_enter), ("<Leave>", _chk_leave), ("<Button-1>", _chk_down),
                   ("<ButtonRelease-1>", _chk_up), ("<space>", _btn_space)):
        add_binding(_c, _s, _f, False)


# ------------------------------------------------------------------ Scale

class Scale(Widget):
    _key = "Scale"
    _snap = None            # what a press beside the knob does instead of single steps

    def __init__(self, master=None, cnf=None, **kw):
        self._v = 0.0
        self._cmd_due = False
        self._drag = None
        super().__init__(master, cnf, **kw)
        self._v = self._round(self._v)

    def _reconf(self, ch):
        o = self._o
        if ch & {"from", "to", "resolution", "digits"}:
            self._fr, self._to, self._res = float(o["from"]), float(o["to"]), float(o["resolution"])
            self._digits()
            self._v = self._round(self._v)
        if "variable" in ch:
            v = self._link("variable", self._from_var)
            if v is not None and v._raw() != "":
                try:
                    self._v = self._round(float(v._raw()))
                except (TypeError, ValueError):
                    pass
        if ch & {"from", "to", "resolution", "digits", "font", "length", "width", "borderwidth", "highlightthickness",
                 "showvalue", "label", "orient"}:
            self._measure()
        self._damage()

    def _digits(self):
        m = max(abs(self._fr), abs(self._to)) or 1
        most = math.floor(math.log10(m))
        n = int(self._o["digits"] or 0)
        if n <= 0:
            if self._res > 0:
                least = math.floor(math.log10(self._res) + 1e-9)
            else:
                d = abs(self._fr - self._to) / max(1, px(self._o["length"]))
                least = math.floor(math.log10(d)) if d > 0 else 0
            n = max(1, most - least + 1)
        self._dec = max(0, n - most - 1)

    def _fmt(self, v):
        return f"{v:.{self._dec}f}"

    def _round(self, v):
        if self._res > 0:
            v = self._fr + math.floor((v - self._fr) / self._res + .5) * self._res
        lo, hi = min(self._fr, self._to), max(self._fr, self._to)
        return float(self._fmt(min(hi, max(lo, v))))

    def _measure(self):
        o = self._o
        bd, hl = px(o["borderwidth"]), px(o["highlightthickness"])
        inset = self._inset = bd + hl
        f = self._f = resolve(o["font"])
        y, extra = inset, 0
        self._ly = None
        if o["label"]:
            self._ly = y + 2
            y += f.linespace + 2
            extra = 2
        if o["orient"] == "horizontal":
            if boolean(o["showvalue"]):
                self._vy = y + 2
                y += f.linespace + 2
                extra = 2
            else:
                self._vy = y
            y += extra
            self._ty = y
            y += px(o["width"]) + 2 * bd
            self._request(px(o["length"]) + 2 * inset, y + inset)
        else:
            self._request(px(o["width"]) + 2 * bd + 2 * inset, px(o["length"]) + 2 * inset)

    def _x_of(self, v):
        o = self._o
        rng = self._w - px(o["sliderlength"]) - 2 * self._inset - 2 * px(o["borderwidth"])
        d = self._to - self._fr
        x = int((v - self._fr) * rng / d + .5) if d else 0
        return max(0, min(x, max(rng, 0))) + px(o["sliderlength"]) // 2 + self._inset + px(o["borderwidth"])

    def _v_of(self, x):
        o = self._o
        rng = self._w - px(o["sliderlength"]) - 2 * self._inset - 2 * px(o["borderwidth"])
        if rng <= 0:
            return self._v
        t = (x - px(o["sliderlength"]) // 2 - self._inset - px(o["borderwidth"])) / rng
        return self._round(self._fr + max(0, min(1, t)) * (self._to - self._fr))

    def _paint(self, p, x, y):
        o = self._o
        bg = rgb(o["background"])
        W, bd, inset, th = self._w, px(o["borderwidth"]), self._inset, px(o["width"])
        p.fillRect(x, y, W, self._h, qc(bg))
        cx = self._x_of(self._v)
        f, fg = self._f, rgb(o["foreground"])
        if o["label"]:
            self._text(p, f, str(o["label"]), x + inset + f.ascent // 2, y + self._ly, fg, bg)
        if boolean(o["showvalue"]):
            s = self._fmt(self._v)
            w = f.measure(s)
            vx = max(cx - w // 2, inset + 2)
            vx = min(vx, W - inset - 2 - w)
            self._text(p, f, s, x + vx, y + self._vy, fg, bg)
        ty = y + self._ty
        draw_relief(p, bg, x + inset, ty, W - 2 * inset, th + 2 * bd, bd, "sunken")
        p.fillRect(x + inset + bd, ty + bd, W - 2 * inset - 2 * bd, th, qc(rgb(o["troughcolor"])))
        half = px(o["sliderlength"]) // 2
        sb = rgb(o["activebackground"]) if o["state"] == "active" else bg
        sh = bd // 2 or 1
        sx, sy = x + cx - half, ty + bd
        p.fillRect(sx, sy, 2 * half, th, qc(sb))
        r = o["sliderrelief"]
        if r != "flat":
            draw_relief(p, sb, sx, sy, 2 * half, th, sh, r)
            draw_relief(p, sb, sx + sh, sy + sh, half - sh, th - 2 * sh, sh, r)
            draw_relief(p, sb, sx + half, sy + sh, half - sh, th - 2 * sh, sh, r)
        hl = px(o["highlightthickness"])
        if hl:
            foc = self._top._focus is self and self._top._active
            draw_relief(p, rgb(o["highlightcolor" if foc else "highlightbackground"]), x, y, W, self._h, hl, "flat")

    def identify(self, x, y):
        o = self._o
        t = self._ty
        if not (t <= y < t + px(o["width"]) + 2 * px(o["borderwidth"])) or not self._inset <= x < self._w - self._inset:
            return ""
        c, half = self._x_of(self._v), px(o["sliderlength"]) // 2
        return "trough1" if x < c - half else "slider" if x < c + half else "trough2"

    def coords(self, value=None):
        o = self._o
        return self._x_of(self._v if value is None else value), self._ty + px(o["width"]) // 2 + px(o["borderwidth"])

    def get(self):
        s = self._fmt(self._v)
        return float(s) if "." in s else int(s)

    def set(self, value):
        self._alive()
        if self._o["state"] != "disabled":
            self._assign(self._round(float(value)))

    def _assign(self, v, from_var=False):
        if v == self._v and not from_var:
            return
        self._v = v
        self._damage()
        if not from_var:
            self._cmd_due = True
            if "variable" in self._varw:
                s = self._fmt(v)
                self._varw["variable"][0].set(float(s) if "." in s else int(s))
            if self._mapped:
                core.sched.after_idle(self._fire_cmd)

    def _from_var(self):
        try:
            v = self._round(float(self._varw["variable"][0]._raw()))
        except (TypeError, ValueError):
            return
        if v != self._v:
            self._v = v
            self._damage()

    def _on_map(self):
        # Tk runs a pending command when the scale is first drawn.
        if self._cmd_due:
            core.sched.after_idle(self._fire_cmd)

    def _fire_cmd(self):
        if self._dead or not self._cmd_due or not self._mapped:
            return
        if not self._viewable():
            # Tk runs it when the scale is drawn, and nothing is drawn in a hidden window: a value set while the main
            # window is still withdrawn, on a page that is left before it shows, must not run the command (it would
            # write a slider's clamped value over a setting outside the slider's range).
            core.sched.after(50, self._fire_cmd)
            return
        self._cmd_due = False
        c = self._o["command"]
        if callable(c):
            run(lambda: c(self._fmt(self._v)))

    def _activate_at(self, x, y):
        if self._o["state"] != "disabled":
            Misc.configure(self, state="active" if self.identify(x, y) == "slider" else "normal")

    def _step(self, big, repeat=False):
        if self._dead or self._drag is None:
            return
        d = float(self._o["resolution"]) or 1
        if big:
            d = max(float(self._o["bigincrement"]) or abs(self._to - self._fr) / 10, d)
        self.set(self._v + self._drag * d)


def _sc_down(e):
    w = e.widget
    if w._o["state"] == "disabled":
        return
    part = w.identify(e.x, e.y)
    w.focus_set()
    if part == "slider":
        w._drag = None
        w._grip = e.x - w._x_of(w._v)
        Misc.configure(w, sliderrelief="sunken" if w._o["sliderrelief"] != "flat" else "flat")
    elif part and w._snap is not None:
        w._snap(e.x)
    elif part:
        w._drag = -1 if part == "trough1" else 1
        w._step(False)

        def again():
            if not w._dead and w._drag is not None:
                w._step(False)
                w._rep = w.after(int(w._o["repeatinterval"]), again)
        w._rep = w.after(int(w._o["repeatdelay"]), again)


def _sc_motion(e):
    w = e.widget
    if w._o["state"] == "disabled":
        return
    if getattr(w, "_grip", None) is not None:
        w.set(w._v_of(e.x - w._grip))
    elif not e.state & 0x700:
        w._activate_at(e.x, e.y)


def _sc_up(e):
    w = e.widget
    w._drag = w._grip = None
    if getattr(w, "_rep", None):
        w.after_cancel(w._rep)
        w._rep = None
    w._activate_at(e.x, e.y)


def _sc_leave(e):
    if e.widget._o["state"] == "active":
        Misc.configure(e.widget, state="normal")


def _sc_key(sign, big=False):
    def f(e):
        w = e.widget
        w._drag = sign
        w._step(big)
        w._drag = None
        return "break"
    return f


for _s, _f in (("<Enter>", _sc_motion), ("<Motion>", _sc_motion), ("<Leave>", _sc_leave), ("<Button-1>", _sc_down),
               ("<ButtonRelease-1>", _sc_up), ("<Up>", _sc_key(-1)), ("<Left>", _sc_key(-1)), ("<Down>", _sc_key(1)),
               ("<Right>", _sc_key(1)), ("<Control-Up>", _sc_key(-1, True)), ("<Control-Left>", _sc_key(-1, True)),
               ("<Control-Down>", _sc_key(1, True)), ("<Control-Right>", _sc_key(1, True)),
               ("<Home>", lambda e: e.widget.set(e.widget._fr)), ("<End>", lambda e: e.widget.set(e.widget._to))):
    add_binding("Scale", _s, _f, False)


# ------------------------------------------------------------------ Entry

class _EntryType(type(Widget)):
    """In tkinter ttk.Combobox is an Entry, and gui.py tests for Entry first. Only isinstance() says so here."""

    def __instancecheck__(cls, o):
        return type.__instancecheck__(cls, o) or cls is Entry and getattr(type(o), "_key", None) == "ttk.Combobox"


class Entry(Widget, metaclass=_EntryType):
    _key = "Entry"

    def __init__(self, master=None, cnf=None, **kw):
        self._s = ""
        self._ins = 0
        self._sel = None
        self._anchor_i = 0
        self._left = 0
        self._blink = False
        self._blink_id = None
        super().__init__(master, cnf, **kw)

    def _reconf(self, ch):
        if "textvariable" in ch:
            v = self._link("textvariable", self._from_var)
            if v is not None:
                self._s = fmt(v._raw())
                self._ins = min(self._ins, len(self._s))
        self._measure()
        self._damage()

    def _from_var(self):
        s = fmt(self._varw["textvariable"][0]._raw())
        if s != self._s:
            self._s = s
            self._ins = min(self._ins, len(s))
            self._sel = None
            self._measure()
            self._damage()

    def _measure(self):
        o = self._o
        f = self._f = resolve(o["font"])
        inset = self._inset = px(o["highlightthickness"]) + px(o["borderwidth"]) + 1
        n = int(o["width"] or 0)
        w = n * f.zero if n > 0 else (f.measure(self._disp()) or f.zero)
        self._request(w + 2 * inset, f.linespace + 2 * inset)

    def _disp(self):
        c = self._o["show"]
        return str(c)[0] * len(self._s) if c else self._s

    def _x0(self):
        """x of the first character"""
        f, d, j = self._f, self._disp(), self._o["justify"]
        room = self._w - 2 * self._inset
        tw = f.measure(d)
        if tw <= room:
            self._left = 0
            if j == "center":
                return (self._w - tw) // 2
            return self._w - self._inset - tw if j == "right" else self._inset
        # Tk scrolls by whole characters, never further than needed to show the end
        while self._left > 0 and f.measure(d[:self._left - 1]) >= tw - room:
            self._left -= 1
        self._left = min(self._left, len(d))
        return self._inset - f.measure(d[:self._left])

    def _see(self):
        if self._ins < self._at(0) or self._ins > self._at(self._w):
            self._left = self._ins

    def _caret(self):
        return self._x0() + self._f.measure(self._disp()[:self._ins]), self._f.linespace

    def _paint(self, p, x, y):
        o, f = self._o, self._f
        st = o["state"]
        bg = rgb(o["disabledbackground"] if st == "disabled" else o["readonlybackground"] if st == "readonly"
                 else o["background"])
        fg = rgb(o["disabledforeground"] if st == "disabled" else o["foreground"])
        p.fillRect(x, y, self._w, self._h, qc(bg))
        d, x0 = self._disp(), x + self._x0()
        ty = y + (self._h - f.linespace) // 2
        clip = p._clip
        i = self._inset - 1
        c = (max(clip[0], x + i), clip[1], min(clip[2], x + self._w - i), clip[3])
        if c[0] < c[2]:
            p.setClipRect(c[0], c[1], c[2] - c[0], c[3] - c[1])
            foc = self._top._focus is self and self._top._active
            if d:
                self._text(p, f, d, x0, ty, fg, bg)
            if self._sel and foc:
                a, b = self._sel
                sx, w = x0 + f.measure(d[:a]), f.measure(d[a:b])
                sb = rgb(o["selectbackground"])
                p.setClipRect(max(c[0], sx), c[1], max(0, min(c[2], sx + w) - max(c[0], sx)), c[3] - c[1])
                p.fillRect(sx, ty, w, f.linespace, qc(sb))
                self._text(p, f, d[a:b], sx, ty, rgb(o["selectforeground"]), sb)
                p.setClipRect(c[0], c[1], c[2] - c[0], c[3] - c[1])
            if foc and self._blink and st == "normal":
                iw = px(o["insertwidth"])
                p.fillRect(x0 + f.measure(d[:self._ins]) - iw // 2, ty, iw, f.linespace,
                           qc(rgb(o["insertbackground"])))
            p.setClipRect(clip[0], clip[1], clip[2] - clip[0], clip[3] - clip[1])
        self._edge(p, x, y, bg)

    def _focused(self, on):
        if self._blink_id:
            core.sched.cancel(self._blink_id)
            self._blink_id = None
        self._blink = on
        if on:
            self._tick(first=True)
        self._damage()

    def _tick(self, first=False):
        if self._dead:
            return
        if not first:
            self._blink = not self._blink
            self._damage()
        o = self._o
        self._blink_id = core.sched.after(int(o["insertontime"] if self._blink else o["insertofftime"]), self._tick)

    # editing
    def index(self, i):
        self._alive()
        if isinstance(i, int):
            return max(0, min(i, len(self._s)))
        i = str(i)
        if i == "end":
            return len(self._s)
        if i == "insert":
            return self._ins
        if i.startswith("sel."):
            if not self._sel:
                raise TclError(f"selection isn't in widget {self}")
            return self._sel[i == "sel.last"]
        if i == "anchor":
            return self._anchor_i
        if i.startswith("@"):
            return self._at(int(i[1:]))
        try:
            return max(0, min(int(i), len(self._s)))
        except ValueError:
            raise TclError(f'bad entry index "{i}"') from None

    def _at(self, x):
        x -= self._x0()
        d, f = self._disp(), self._f
        for i in range(len(d)):
            if x < (f.measure(d[:i]) + f.measure(d[:i + 1])) / 2:
                return i
        return len(d)

    def get(self):
        self._alive()
        return self._s

    def _edit(self, new, ins, what, i, sub):
        if self._o["state"] != "normal":
            return False
        mode, cmd = self._o["validate"], self._o["validatecommand"]
        if mode in ("key", "all") and cmd:
            if callable(cmd):
                ok = run(cmd)
            else:
                c = splitlist(cmd)
                m = {"%d": "1" if what else "0", "%i": str(i), "%P": new, "%s": self._s, "%S": sub, "%v": mode,
                     "%V": "key", "%W": str(self)}
                fn = _commands.get(str(c[0]), c[0])
                ok = run(lambda: fn(*(m.get(a, a) for a in c[1:])))
            if self._dead or not boolean(ok):
                return False
        self._s, self._ins, self._sel = new, ins, None
        if "textvariable" in self._varw:
            self._varw["textvariable"][0].set(new)
        if not self._o["width"]:
            self._measure()
        if self._top._focus is self:
            self._see()
        self._damage()
        return True

    def insert(self, index, string):
        self._alive()
        i, t = self.index(index), str(string)
        if t:
            self._edit(self._s[:i] + t + self._s[i:], self._ins + len(t) if self._ins >= i else self._ins, True, i, t)

    def delete(self, first, last=None):
        self._alive()
        a = self.index(first)
        b = a + 1 if last is None else self.index(last)
        b = min(b, len(self._s))
        if b > a:
            n = self._ins
            n = n - (b - a) if n >= b else min(n, a)
            self._edit(self._s[:a] + self._s[b:], n, False, a, self._s[a:b])

    def icursor(self, index):
        self._ins = self.index(index)
        self._see()
        self._damage()

    def select_range(self, start, end):
        a, b = self.index(start), self.index(end)
        self._sel = (a, b) if b > a else None
        self._damage()
    selection_range = select_range

    def select_clear(self):
        self._sel = None
        self._damage()
    selection_clear = select_clear

    def select_present(self):
        return bool(self._sel)
    selection_present = select_present

    def xview(self, *a):
        return (0.0, 1.0)

    def _type(self, t):
        t = "".join(c for c in t if c >= " " and c != "\x7f")
        if not t or self._o["state"] != "normal":
            return
        if self._sel:
            self.delete(*self._sel)
        self.insert("insert", t)

    def _goto(self, i, extend=False):
        i = max(0, min(i, len(self._s)))
        if extend:
            if not self._sel:
                self._anchor_i = self._ins
            a, b = sorted((self._anchor_i, i))
            self._sel = (a, b) if a != b else None
        else:
            self._sel = None
        self._ins = i
        self._blink = True
        self._see()
        self._damage()


def _word(s, i, d):
    while 0 <= i + (d < 0) * d < len(s) and not s[i - (d < 0)].isalnum():
        i += d
    while 0 <= i + (d < 0) * d < len(s) and s[i - (d < 0)].isalnum():
        i += d
    return i


def _en_down(e):
    w = e.widget
    i = w._at(e.x)
    now = time.monotonic()
    w._clicks = getattr(w, "_clicks", 0) % 3 + 1 if now - getattr(w, "_last", 0) < .4 else 1
    w._last = now
    if w._o["state"] != "disabled":
        w.focus_set()
    if w._clicks == 2:
        w.select_range(_word(w._s, i, -1), _word(w._s, i, 1))
        w._ins = w._sel[1] if w._sel else i
    elif w._clicks == 3:
        w.select_range(0, "end")
    else:
        if e.state & 1:
            w._goto(i, True)
        else:
            w._goto(i)
            w._anchor_i = i


def _en_drag(e):
    w = e.widget
    i = w._at(e.x)
    a, b = sorted((w._anchor_i, i))
    w._sel = (a, b) if a != b else None
    w._ins = i
    w._see()
    w._damage()


def _en_key(e):
    w, k, c = e.widget, e.keysym, e.char
    sh, ct = bool(e.state & 1), bool(e.state & 4)
    s, i = w._s, w._ins
    if k == "Left":
        w._goto(_word(s, i, -1) if ct else i - 1, sh)
    elif k == "Right":
        w._goto(_word(s, i, 1) if ct else i + 1, sh)
    elif k == "Home":
        w._goto(0, sh)
    elif k == "End":
        w._goto(len(s), sh)
    elif k == "Insert" and sh:
        w._type(QGuiApplication.clipboard().text())
    elif k in ("BackSpace", "Delete"):
        if w._sel:
            if k == "Delete" and sh:
                QGuiApplication.clipboard().setText(s[slice(*w._sel)])
            w.delete(*w._sel)
        elif k == "Delete":
            w.delete(i)
        elif i > 0:
            w.delete(i - 1)
    elif ct and k.lower() in ("c", "x", "v", "a", "slash"):
        cb = QGuiApplication.clipboard()
        if k.lower() in ("a", "slash"):
            w.select_range(0, "end")
            w._ins = len(s)
        elif k.lower() == "v":
            w._type(cb.text())
        elif w._sel:
            cb.setText(s[slice(*w._sel)])
            if k.lower() == "x":
                w.delete(*w._sel)
    elif c and c >= " " and not (ct and not e.state & 0x20000):
        w._type(c)


for _s, _f in (("<Button-1>", _en_down), ("<B1-Motion>", _en_drag), ("<KeyPress>", _en_key)):
    add_binding("Entry", _s, _f, False)


# ------------------------------------------------------------------ Text (one line with tags)

class Text(Widget):
    _key = "Text"

    def __init__(self, master=None, cnf=None, **kw):
        self._runs = []
        self._tagc = {}
        super().__init__(master, cnf, **kw)

    def _measure(self):
        o = self._o
        f = resolve(o["font"])
        b = px(o["borderwidth"]) + px(o["highlightthickness"])
        self._request(int(o["width"]) * f.zero + 2 * (b + px(o["padx"])),
                      int(o["height"]) * f.linespace + 2 * (b + px(o["pady"])))

    def tag_configure(self, tagName, cnf=None, **kw):
        self._tagc.setdefault(tagName, {}).update(cnf or {}, **kw)
        self._damage()
    tag_config = tag_configure

    def insert(self, index, chars, *args):
        self._runs.append((str(chars), args[0] if args else ()))
        self._damage()

    def delete(self, index1, index2=None):
        self._runs = []
        self._damage()

    def get(self, index1, index2=None):
        return "".join(t for t, _ in self._runs)

    def _paint(self, p, x, y):
        o = self._o
        bg, fg = rgb(o["background"]), rgb(o["foreground"])
        p.fillRect(x, y, self._w, self._h, qc(bg))
        parts, just = [], "left"
        for t, tags in self._runs:
            f = resolve(o["font"])
            for g in (tags,) if isinstance(tags, str) else tags:
                c = self._tagc.get(g, {})
                if "font" in c:
                    f = resolve(c["font"])
                just = c.get("justify", just)
            parts.append((t, f))
        b = px(o["borderwidth"]) + px(o["highlightthickness"])
        l, r = b + px(o["padx"]), self._w - b - px(o["padx"])
        tw = sum(f.measure(t) for t, f in parts)
        tx = l
        if tw < r - l and just == "center":
            tx = l + (r - l - tw) // 2
        elif tw < r - l and just == "right":
            tx = r - tw
        base = max((f.ascent for _, f in parts), default=0)
        ty = y + b + px(o["pady"])
        for t, f in parts:
            self._text(p, f, t, x + tx, ty + base - f.ascent, fg, bg)
            tx += f.measure(t)
        self._edge(p, x, y, bg)


# ------------------------------------------------------------------ Canvas (embedded windows)

class Canvas(Widget):
    _key = "Canvas"

    def __init__(self, master=None, cnf=None, **kw):
        self._items = {}
        self._nid = 0
        self._oy = self._ox = 0
        self._yv = None
        super().__init__(master, cnf, **kw)

    def _reconf(self, ch):
        o = self._o
        if ch & {"width", "height", "borderwidth", "highlightthickness"}:
            b = 2 * (px(o["borderwidth"]) + px(o["highlightthickness"]))
            self._request(px(o["width"]) + b, px(o["height"]) + b)
        if "scrollregion" in ch:
            self._clamp()
        self._damage()

    def _compute_req(self):
        return None

    def create_window(self, *args, **kw):
        c = args[0] if isinstance(args[0], (tuple, list)) else args
        self._nid += 1
        it = {"x": px(c[0]), "y": px(c[1]), "anchor": "center", "width": 0, "height": 0, "window": None,
              "state": "normal"}
        self._items[self._nid] = it
        self.itemconfigure(self._nid, **kw)
        return self._nid

    def itemconfigure(self, tagOrId, cnf=None, **kw):
        it = self._items[tagOrId]
        it.update(cnf or {}, **kw)
        w = it["window"]
        if w is not None and w._man != "canvas":
            w._forget()
            w._man = "canvas"
            w._mi = {"in": self}
        self._mark()
    itemconfig = itemconfigure

    def itemcget(self, tagOrId, option):
        return self._items[tagOrId][option]

    def coords(self, i, *a):
        it = self._items[i]
        if a:
            a = a[0] if isinstance(a[0], (tuple, list)) else a
            it["x"], it["y"] = px(a[0]), px(a[1])
            self._mark()
        return [float(it["x"]), float(it["y"])]

    def delete(self, *ids):
        for i in ids:
            for k in list(self._items) if i == "all" else [i]:
                it = self._items.pop(k, None)
                if it and it["window"] is not None and not it["window"]._dead:
                    it["window"]._unmap()
                    it["window"]._man = None
        self._mark()

    def find_all(self):
        return tuple(self._items)

    def _size(self, it):
        w = it["window"]
        return px(it["width"]) or w._rw, px(it["height"]) or w._rh

    def bbox(self, *a):
        b = None
        for it in self._items.values():
            if it["window"] is None or it["window"]._dead:
                continue
            x, y, (w, h) = it["x"], it["y"], self._size(it)
            an = "" if it["anchor"] == "center" else it["anchor"]
            x -= 0 if "w" in an else w if "e" in an else w // 2
            y -= 0 if "n" in an else h if "s" in an else h // 2
            r = (x, y, x + w, y + h)
            b = r if b is None else (min(b[0], r[0]), min(b[1], r[1]), max(b[2], r[2]), max(b[3], r[3]))
        return b

    def _arrange(self):
        b = px(self._o["borderwidth"]) + px(self._o["highlightthickness"])
        self._clamp()
        for it in list(self._items.values()):
            w = it["window"]
            if w is None or w._dead:
                continue
            W, H = self._size(it)
            an = "" if it["anchor"] == "center" else it["anchor"]
            x = it["x"] - (0 if "w" in an else W if "e" in an else W // 2) - self._ox + b
            y = it["y"] - (0 if "n" in an else H if "s" in an else H // 2) - self._oy + b
            w._move(x, y, W, H)
        for s in list(self._placed):
            s._arrange_place()

    def _resized(self):
        self._mark()

    def _region(self):
        r = self._o["scrollregion"]
        r = splitlist(r) if r else ()
        return tuple(px(v) for v in r) if len(r) == 4 else None

    def _view(self):
        r = self._region()
        b = 2 * (px(self._o["borderwidth"]) + px(self._o["highlightthickness"]))
        vis = self._h - b
        if not r or r[3] <= r[1]:
            return 0.0, 1.0
        t = r[3] - r[1]
        return max(0.0, (self._oy - r[1]) / t), min(1.0, (self._oy + vis - r[1]) / t)

    def _clamp(self):
        r = self._region()
        if r:
            vis = self._h - 2 * (px(self._o["borderwidth"]) + px(self._o["highlightthickness"]))
            # Tk's rule: pull back only when one side shows space and the other has more to show. A region
            # smaller than the window stays where it is (the program may have centred it).
            top, end = self._oy - r[1], r[3] - (self._oy + vis)
            if top < 0 < end:
                self._oy += min(end, -top)
            elif end < 0 < top:
                self._oy -= min(top, -end)
        v = self._view()
        if v != self._yv:
            self._yv = v
            c = self._o["yscrollcommand"]
            if callable(c):
                core.sched.after_idle(lambda: self._dead or c(*(repr(q) for q in self._yv)))

    def _scroll_to(self, y):
        self._oy = y
        old = self._yv
        self._clamp()
        if old != self._yv:
            self._mark()

    def yview(self, *a):
        if not a:
            return self._view()
        if a[0] == "moveto":
            return self.yview_moveto(float(a[1]))
        self.yview_scroll(int(float(a[1])), a[2])

    def yview_moveto(self, f):
        r = self._region()
        if r:
            self._scroll_to(int(r[1] + float(f) * (r[3] - r[1]) + .5))

    def yview_scroll(self, n, what):
        vis = self._h - 2 * (px(self._o["borderwidth"]) + px(self._o["highlightthickness"]))
        inc = px(self._o["yscrollincrement"])
        if str(what).startswith("p"):
            d = n * .9 * vis
        else:
            d = n * (inc or .1 * vis)
        self._scroll_to(self._oy + int(d))

    def canvasy(self, y, gridspacing=None):
        return float(self._oy + y - px(self._o["borderwidth"]) - px(self._o["highlightthickness"]))

    def canvasx(self, x, gridspacing=None):
        return float(self._ox + x)

    def xview(self, *a):
        return 0.0, 1.0

    def _paint(self, p, x, y):
        p.fillRect(x, y, self._w, self._h, qc(rgb(self._o["background"])))
        self._edge(p, x, y)


class Listbox(Widget, core._ListboxBase):
    """Used inside the combobox drop-down."""
    _key = "Label"

    def __init__(self, master, items, rows, font, **kw):
        self._items, self._nrows, self._lf = items, rows, font
        self._cur = -1
        self._first = 0
        super().__init__(master, **kw)

    def _apply_db(self):
        d = core._option_db
        g = lambda k, v: d.get("*TCombobox*Listbox." + k, v)
        self._c = (rgb(g("background", "SystemWindow")), rgb(g("foreground", "SystemWindowText")),
                   rgb(g("selectBackground", "SystemHighlight")), rgb(g("selectForeground", "SystemHighlightText")))
        self._lf = g("font", self._lf)

    def _measure(self):
        f = self._f = resolve(self._lf)
        self._line = f.linespace + 1
        self._request(max([f.measure(str(i)) for i in self._items] or [1]) + 2, self._nrows * self._line)

    def _tags(self):
        return (self._w_name, "ComboListbox", self._top._w_name, "all")

    def _paint(self, p, x, y):
        bg, fg, sb, sf = self._c
        p.fillRect(x, y, self._w, self._h, qc(bg))
        for r in range(self._h // self._line + 1):
            i = self._first + r
            if i >= len(self._items):
                break
            s = i == self._cur
            if s:
                p.fillRect(x, y + r * self._line, self._w, self._line, qc(sb))
            self._text(p, self._f, str(self._items[i]), x, y + r * self._line, sf if s else fg, sb if s else bg)

    def nearest(self, y):
        return max(0, min(len(self._items) - 1, self._first + y // self._line))

    def select(self, i):
        self._cur = i
        self.see(i)
        self._damage()

    def see(self, i):
        i = int(i)
        if i < self._first:
            self.scroll(i)
        elif i >= self._first + self._nrows:
            self.scroll(i - self._nrows + 1)

    def scroll(self, first):
        self._first = max(0, min(int(first), len(self._items) - self._nrows))
        n = max(1, len(self._items))
        if getattr(self, "_sb", None) is not None:
            self._sb.set(self._first / n, (self._first + self._nrows) / n)
        self._damage()

    def yview(self, *a):
        n = len(self._items)
        if a[0] == "moveto":
            self.scroll(int(float(a[1]) * n + .5))
        else:
            self.scroll(self._first + int(float(a[1])) * (self._nrows if str(a[2]).startswith("p") else 1))

    def _tcl_size(self):
        return len(self._items)

    def _tcl_curselection(self):
        return (self._cur,) if self._cur >= 0 else ()

    def _tcl_selection(self, op, a, b=None):
        if op == "clear":
            self._cur = -1
        else:
            self._cur = int(a)
        self._damage()

    def _tcl_activate(self, i):
        pass

    def _tcl_see(self, i):
        self.see(i)
