"""Switch 2 look for tkqt. Only painting changes: sizes, positions and events stay as they are.

install() replaces the paint methods of the widget classes. Every shape is drawn here;
no picture, font or sound of Nintendo is used. The measured values are in docs/switch2-style.md.
"""
import ctypes
import math
import os
import time
import weakref
from collections import OrderedDict

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRawFont,
                           QRegion)

from . import core, ttk, widgets
from .core import Misc, Wm, boolean, px, qc, rgb

# The application keeps its own dark colour values in both themes; they are translated while painting.
RAW_BG = 0x1F1F1F
_SAME = {0x00C3E3: 0x22CCF2, 0x0A84FF: 0x22CCF2, 0x00E5FF: 0x22CCF2, 0xFF4444: 0xE5484D, 0xFF3333: 0xFF6369,
         0xFF453A: 0xFF6369}       # special colours and outlines: alike in both themes
DARK = dict(
    BG=0x1F1F1F, PANEL=0x2B2B2B, FILL=0x414141, LINE=0x4B4B4B, TEXT=0xEDEDED, DIM=0xA4A4A4, ACCENT=0x22CCF2,
    TOGGLE=0x20BAF4, LINK=0x22CCF2, FLOAT=0x2E2E2E, TABHOT=0x363636, OUTLINE=0x6A6A6A, EDGE=0x8A8A8A, FIELD=0x1F1F1F,
    INPUT=0x181818, INEDGE=0x5A5A5A, TRACK=0x5A5A5A, KNOBOFF=0x9A9A9A, KNOBEDGE=None, SELECT=0x1F6F9C, ROW=0x4A4A4A,
    BAR=0x6A6A6A, BARHOT=0xB0B0B0, HI=0xFFFFFF, LIFT=1.0, BORDER=None, SCRIM=.45, LEDOFF=0x666666, LEDON=0x99EC5B,
    SHELL=0xE6E6E6,
    MAP={0x2D2D2D: 0x1F1F1F, 0x1E1E1E: 0x2B2B2B, 0x1C1C1E: 0x2B2B2B, 0x3C3C3C: 0x343434, 0x4B4B4B: 0x414141,
         0x3A3A3C: 0x4B4B4B, 0xFFFFFF: 0xEDEDED, 0x888888: 0xA4A4A4, 0x8A8A8A: 0xA4A4A4, 0xAAAAAA: 0xA4A4A4, **_SAME})
LIGHT = dict(
    BG=0xE9E9E9, PANEL=0xF2F2F2, FILL=0xFBFBFB, LINE=0xBFBFBF, TEXT=0x101010, DIM=0x5A5A5A, ACCENT=0x22CCF2,
    TOGGLE=0x0067DE, LINK=0x0B5AC9, FLOAT=0xECECEC, TABHOT=0xDDDDDD, OUTLINE=0x969696, EDGE=0x8A8A8A, FIELD=0xFDFDFD,
    INPUT=0xFDFDFD, INEDGE=0xBFBFBF, TRACK=0xC4C4C4, KNOBOFF=0xDDDDDD, KNOBEDGE=0x969696, SELECT=0xB5D5F8, ROW=0xDDDDDD,
    BAR=0xB1B1B1, BARHOT=0x808080, HI=0x000000, LIFT=.6, BORDER=0xB8B8B8, SCRIM=.35, LEDOFF=0xC4C4C4, LEDON=0x5CC83A,
    SHELL=0x464646,
    MAP={0x1F1F1F: 0xE9E9E9, 0x2D2D2D: 0xE9E9E9, 0x1E1E1E: 0xF2F2F2, 0x1C1C1E: 0xF2F2F2, 0x3C3C3C: 0xFBFBFB,
         0x4B4B4B: 0xFBFBFB, 0x3A3A3C: 0xBFBFBF, **_SAME})
_WORDS = {0xFFFFFF: 0x101010, 0xEDEDED: 0x101010, 0xF0F0F0: 0x101010, 0xA4A4A4: 0x5A5A5A, 0x888888: 0x5A5A5A,
          0x8A8A8A: 0x5A5A5A, 0xAAAAAA: 0x5A5A5A, 0x7E7E7E: 0xA0A0A0, 0x6D6D6D: 0xA0A0A0, 0x22CCF2: 0x0B5AC9,
          0x00C3E3: 0x0B5AC9, 0x0A84FF: 0x0B5AC9, 0x00E5FF: 0x0B5AC9}
globals().update(DARK)
light = False
_on_dark = False        # light theme: the text being painted lies on a dark or strongly coloured surface
RAW_PANEL = 0x1E1E1E
FAST, PAGE, TURN = .10, .13, 6.0   # seconds: small changes, page or dialog fade, one turn of the ring
FRAME = .026                        # least time between two pictures of a gliding page: about 33 a second
SNAP = .12                          # the knob of a slider on its way to where it was clicked
now = time.perf_counter


def _lum(v):
    return ((v >> 16) * 77 + (v >> 8 & 255) * 150 + (v & 255) * 29) >> 8


def M(v):
    """An application colour of a surface, in the current theme."""
    c = MAP.get(v)
    if c is None:
        c = v
        if light and _lum(v) < 110 and max(v >> 16, v >> 8 & 255, v & 255) - min(v >> 16, v >> 8 & 255, v & 255) < 24:
            c = PANEL
    return c


def T(v):
    """An application colour of text, readable on what lies behind it."""
    if not light:
        return M(v)
    if _on_dark:
        return v
    c = _WORDS.get(v, v)
    k = _lum(c)
    if k > 95 and c not in (0xA0A0A0, 0x5A5A5A):       # bright green, orange, red ...: the same hue, darker
        c = mix(0, c, 95 / k)
    return c


def mix(a, b, t):
    if t <= 0:
        return a
    if t >= 1:
        return b
    return (int((a >> 16) + ((b >> 16) - (a >> 16)) * t) << 16 |
            int((a >> 8 & 255) + ((b >> 8 & 255) - (a >> 8 & 255)) * t) << 8 |
            int((a & 255) + ((b & 255) - (a & 255)) * t))


def ease(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


# ------------------------------------------------------------------ animation clock

_due = {}
_timer = None


def _tick():
    todo = list(_due.values())
    _due.clear()
    for f in todo:
        f()
    if not _due:
        # paint events re-register what is still moving; stop when nothing does
        QTimer.singleShot(40, lambda: _due or _timer.stop())


def animate(key, f):
    """Ask for one more frame; painting asks again while something is still moving."""
    global _timer
    _due[key] = f
    if _timer is None:
        _timer = QTimer()
        _timer.setTimerType(Qt.PreciseTimer)
        _timer.timeout.connect(_tick)
    if not _timer.isActive():
        _timer.start(15)


def _redraw(w):
    if not w._dead:
        w._damage()


def tween(w, key, val, ms=FAST, blend=mix, redraw=None):
    """The value to paint now, on its way to val."""
    d = w.__dict__.setdefault("_twn", {})
    s = d.get(key)
    if s is None:
        d[key] = (val, val, 0.0)
        return val
    a, b, t0 = s
    t = now()
    if b != val:
        a, b, t0 = blend(a, b, ease((t - t0) / ms)), val, t
        d[key] = (a, b, t0)
    k = (t - t0) / ms
    if k >= 1 or a == b:
        return b
    animate((id(w), key), (lambda: _redraw(w)) if redraw is None else redraw)
    return blend(a, b, ease(k))


def lerp(a, b, t):
    return a + (b - a) * t


# ------------------------------------------------------------------ shapes and text

def rrect(p, x, y, w, h, r, fill=None, pen=None, width=1.0):
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen if pen is None else QPen(qc(pen), width))
    p.setBrush(Qt.NoBrush if fill is None else qc(fill))
    i = width / 2 if pen is not None else 0
    r = max(0.0, min(r, w / 2, h / 2) - i)
    p.drawRoundedRect(QRectF(x + i, y + i, w - 2 * i, h - 2 * i), r, r)


# The font files are opened directly: asking Qt for a family by name first lists every installed
# font, which costs half a second or more at start.
_FILES = ("SegUIVar.ttf", "segoeui.ttf", "msjh.ttc", "seguisym.ttf", "msgothic.ttc", "seguiemj.ttf")
_EM = 100
_raw = []
_glyphs = {}
_txt = OrderedDict()


def _glyph(c):
    """(outline at 100 px, advance) of one character, from the first font that has it"""
    g = _glyphs.get(c)
    if g is None:
        if not _raw:
            d = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
            _raw.extend(os.path.join(d, n) for n in _FILES)
        for i, f in enumerate(_raw):
            if isinstance(f, str):
                f = _raw[i] = QRawFont(f, _EM, QFont.HintingPreference.PreferNoHinting)
            if f.isValid() and f.supportsCharacter(c):
                n = f.glyphIndexesForString(c)
                if n and n[0]:
                    g = f.pathForGlyph(n[0]), f.advancesForGlyphIndexes(n)[0].x()
                    break
        else:
            g = None, 0.0
        _glyphs[c] = g
    return g


def _render(f, s, fg, target):
    """One line, as wide as the original font would have made it, so nothing in the layout moves."""
    k = f, s, fg, target
    r = _txt.get(k)
    if r is not None:
        _txt.move_to_end(k)
        return r
    _, size, bold, italic, under, strike = f._key
    em = size * 1.05 / _EM
    path, x = QPainterPath(), 0.0
    for c in s:
        g, adv = _glyph(c)
        if g is not None:
            path.addPath(g.translated(x, 0))
        else:
            adv = f.measure(c) / em
        x += adv
    nat = x * em
    # a little wider or narrower instead of extra letter spacing; Switch 2 letters are wide anyway
    sx = max(.8, min(target / nat, 1.1)) if nat > 0 and target else 1.0
    w = nat * sx
    pad = 4
    pix = QPixmap(math.ceil(w) + 2 * pad, f.linespace + 2 * pad)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(pad, pad + f.ascent)
    if italic:
        p.shear(-.2, 0)
    p.save()
    p.scale(em * sx, em)
    p.setBrush(qc(fg))
    # bold text of the application becomes slightly heavier than regular, like the console
    p.setPen(QPen(qc(fg), 2.6 if size < 20 else 1.4) if bold else Qt.NoPen)
    p.drawPath(path)
    p.restore()
    for on, y in ((under, size * .13), (strike, -size * .27)):
        if on:
            p.fillRect(QRectF(0, y, w, max(1, size / 15)), qc(fg))
    p.end()
    # a picture that was painted on keeps its drawing tools, which are far larger than the picture; a copy does not
    r = _txt[k] = pix.copy(), pad, w
    if len(_txt) > 1500:
        _txt.popitem(last=False)
    return r


def _text(self, p, font, s, x, y, fg, bg):
    if not s:
        return
    target = font.measure(s)
    pix, pad, w = _render(font, s, T(fg), target)
    p.drawPixmap(QPointF(round(x + (target - w) / 2) - pad, y - pad), pix)


# ------------------------------------------------------------------ widgets

def _behind(w):
    m = w.master
    return rgb(m._o["background"]) if m is not None and "background" in m._o else None


def _wrapper(f):
    """The one-button frame the application uses as a coloured outline: it fits closely round the button.
    A wider frame that happens to hold one button is only spacing."""
    if len(f._kids) != 1 or f._istop or f._h >= 120:
        return False
    b = f._kids[0]
    return b.__class__._key == "Button" and f._w - b._w <= 12 and f._h - b._h <= 12


def _ground(w):
    """The colour one sees behind the contents of w: that of the floating panel it lies on, or its own."""
    raw = m = None
    while w is not None and not w._istop and "background" in w._o:
        m = rgb(w._o["background"])
        if raw is not None and m != raw:
            break
        raw = m
        if w._man == "place" and (w.master._istop or m != _behind(w)):
            return FLOAT if w.__class__._key == "Frame" and M(raw) == BG and w._h > 24 else M(raw)
        w = w.master
    return M(raw)


def _frame(self, p, x, y):
    o, w, h = self._o, self._w, self._h
    raw = rgb(o["background"])
    if self._istop:
        p.fillRect(x, y, w, h, qc(M(raw)))
        if o["highlightthickness"]:
            _outline(self, p, x, y, 0)
        return
    if getattr(self, "_role", None) == "tab":
        # drawn by the frame, which reaches down to the page: the chosen tab and the page are one surface
        b = self._kids[0] if self._kids else None
        hot = b is not None and self._top._over is b
        f = tween(self, "bg", PANEL if raw == RAW_PANEL else TABHOT if hot else BG)
        if f != BG:
            path = QPainterPath()
            path.addRoundedRect(QRectF(x, y, w, h + 12), 10, 10)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.fillPath(path, qc(f))
        return
    if getattr(self, "_role", None) in ("slot", "slot end"):
        # controller and battery of a player slot: two frames, one card (the clip hides what reaches over)
        end = self._role == "slot end"
        rrect(p, x, y - 24 if end else y, w, h + 24, 12, M(raw))
        return
    edge = o["highlightthickness"] or (o["borderwidth"] and o["relief"] != "flat")
    if self._man == "place" and _wrapper(self):
        if raw != _behind(self):
            _ring_frame(self, p, x, y, raw)
        return
    # a frame placed inside another part only holds things together; placed on the window it is a floating panel
    flush = raw == _behind(self) and not (self._man == "place" and self.master._istop)
    if not flush:
        if _wrapper(self):
            _ring_frame(self, p, x, y, raw)
            return
        if min(w, h) <= 4:
            p.fillRect(x, y, w, h, qc(M(raw)))
        else:
            up = self._man == "place" and M(raw) == BG and h > 24      # a floating panel lies one step higher
            rrect(p, x, y, w, h, 12 if h > 60 else 6, FLOAT if up else M(raw))
            if self._man == "place" and not edge and h > 24:
                rrect(p, x, y, w, h, 12 if h > 60 else 6, None, LINE)
    tab = getattr(self, "_tab", None)          # a page: no notch where the first tab stands on its corner
    if tab is not None and not tab._dead and tab._pos()[0] == self._pos()[0]:
        p.fillRect(x, y, 13, 13, qc(M(raw)))
    if edge:
        _outline(self, p, x, y, 12 if h > 60 else 6)


SMALL = 6               # the corners of the small buttons of a player slot
_dpi = {}


def _corner(w):
    """The corner radius of a button, list button or field: that of a window, which Windows 11 rounds by 8 at 100 %."""
    small = w.__dict__.get("_tiny")
    if small is None:
        m, small = w, False
        while m is not None and not small:
            small, m = m.__dict__.get("_role") in ("slot", "slot end", "player"), m.master
        w._tiny = small
    if small:
        return SMALL
    h = w._top._hwnd()
    d = _dpi.get(h)
    if d is None or now() > d[1]:
        d = _dpi[h] = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(h)) or 96, now() + 2
        if len(_dpi) > 40:
            _dpi.clear()
    return round(8 * d[0] / 96)


def _ring_frame(self, p, x, y, raw):
    """The coloured outline of a button; in the button's own colour it is a plain edge."""
    plain = BORDER is not None and raw == rgb(self._kids[0]._o["background"])
    rrect(p, x, y, self._w, self._h, _corner(self._kids[0]), tween(self, "bg", M(raw)), BORDER if plain else None)


def _outline(self, p, x, y, r):
    o = self._o
    t = px(o["highlightthickness"])
    c = M(rgb(o["highlightbackground"])) if t else LINE
    if c in (0xF0F0F0, 0xEDEDED, TEXT):
        c = OUTLINE
    rrect(p, x, y, self._w, self._h, r, None, c, max(1.0, min(t, 2) * .75))


def _labelframe(self, p, x, y):
    o = self._o
    raw = rgb(o["background"])
    if raw != _behind(self) or self._man == "place":
        rrect(p, x, y, self._w, self._h, 12, M(raw))
    f, t, lw, lh = self._label()
    bd = px(o["borderwidth"])
    off = lh // 2 if lh > bd else 0
    rrect(p, x, y + off, self._w, self._h - off, 10, None, LINE, 2)
    if t:
        lx = x + bd + 4 + px(o["highlightthickness"])
        p.fillRect(lx, y, min(lw, self._w - 2 * (bd + 4)), lh, qc(M(raw)))
        self._text(p, f, t, lx + 3, y + 1, rgb(o["foreground"]), raw)


def _content(self, p, x, y, fg, inset):
    """Text or picture of the label family, placed exactly as the plain version does."""
    o, w, h = self._o, self._w, self._h
    an = "" if o["anchor"] == "center" else str(o["anchor"])
    padx, pady = (0, 0) if self._img else (px(o["padx"]), px(o["pady"]))
    tw, th = self._ind + self._tw, self._th
    tx = inset + padx if "w" in an else w - inset - padx - tw if "e" in an else int((w - tw) / 2)
    ty = inset + pady if "n" in an else h - inset - pady - th if "s" in an else int((h - th) / 2)
    if self._img:
        p.drawPixmap(x + tx, y + ty, self._img.pix)
        return tx
    f, j, yy = self._font, o["justify"], y + ty
    for ln in self._lines:
        lx = x + tx + (self._ind and self._ind - 1)
        if j != "left":
            lx += (self._tw - f.measure(ln)) // (2 if j == "center" else 1)
        self._text(p, f, ln, lx, yy, fg, 0)
        yy += f.linespace
    return tx


def _inset(self):
    return max(0, px(self._o["highlightthickness"])) + px(self._o["borderwidth"])


def _surface(c=None):
    global _on_dark
    _on_dark = light and c is not None and _lum(c) < 150


def _label(self, p, x, y):
    o = self._o
    bg, fg = self._colors()
    if bg != _behind(self) or self._man == "place":
        rrect(p, x, y, self._w, self._h, 6 if self._h > 12 else 2, M(bg))
    _surface(M(bg))
    _content(self, p, x, y, fg, _inset(self))
    _surface()
    if self._img and self._w > 90 and o["cursor"] == "hand2":
        rrect(p, x + 1, y + 1, self._w - 2, self._h - 2, 10, None, LINE)
    if getattr(self._top, "_tip", False):
        return                                  # Windows rounds and outlines the little window itself
    if o["borderwidth"] and o["relief"] != "flat" or px(o["highlightthickness"]):
        rrect(p, x, y, self._w, self._h, 6, None, LINE)


def _check(p, x, y, s, k, lift=0.0):
    """The Switch check box, side s: an outlined box that fills with blue while the tick is drawn (k 0..1)."""
    edge = mix(mix(EDGE, HI, lift), TOGGLE, k)
    fill = mix(mix(FIELD, HI, lift * .15), mix(TOGGLE, 0xFFFFFF, lift * .5), k)
    b = max(1.5, s * .09)
    rrect(p, x + b / 2, y + b / 2, s - b, s - b, s * .27, fill, edge, b)
    if k <= 0:
        return
    a, m, e = ((x + s * u, y + s * v) for u, v in ((.27, .52), (.435, .685), (.74, .35)))
    path = QPainterPath(QPointF(*a))
    first = .35                                  # the short stroke takes the first third
    t = min(1.0, k / first)
    path.lineTo(a[0] + (m[0] - a[0]) * t, a[1] + (m[1] - a[1]) * t)
    if k > first:
        t = (k - first) / (1 - first)
        path.lineTo(m[0] + (e[0] - m[0]) * t, m[1] + (e[1] - m[1]) * t)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(qc(0xFFFFFF), max(2.0, s * .13), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.drawPath(path)


def _is_tick(b):
    """The square buttons that show the letter V as a tick (V for Vertical sits in a packed switch)."""
    return b._man == "place" and b._w == b._h and not b._img and b._o["text"] in ("V", "")


def _tick_button(self, p, x, y, hot, down):
    on = 1.0 if self._o["text"] == "V" else 0.0
    if "on" not in self.__dict__.get("_twn", {}):       # the profile list is rebuilt at each click: go on from the old box
        old = self._top.__dict__.setdefault("_ticks", {}).get((x, y))
        if old and now() - old[1] < 1 and old[0] != on:
            self.__dict__.setdefault("_twn", {})["on"] = (old[0], old[0], 0.0)
    self._top.__dict__.setdefault("_ticks", {})[(x, y)] = (on, now())
    s = round(self._h * .74)
    lift = tween(self, "lift", .55 if down else .3 if hot else 0.0, .06 if down else .16, lerp)
    _check(p, x + (self._w - s) / 2, y + (self._h - s) / 2, s, tween(self, "on", on, .2, lerp), lift)


def _is_cross(b):
    """The buttons whose letter X means close or clear: red, or red while pressed. X as a mapped key is grey."""
    o = b._o
    return o["text"] == "X" and not b._img and (
        rgb(o["background"]) in (0xFF4444, 0xCC0000) or rgb(o["activebackground"]) == 0xFF4444)


def _cross(self, p, x, y, fg):
    a = self._font.linespace * .235
    cx, cy = x + self._w / 2, y + self._h / 2
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(QPen(qc(T(fg)), max(1.8, a * .5), Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(cx - a, cy - a), QPointF(cx + a, cy + a))
    p.drawLine(QPointF(cx - a, cy + a), QPointF(cx + a, cy - a))


# ------------------------------------------------------------------ icons drawn instead of the small pictures

def _icon_link(p, w, h, on):
    s = min(w, h)
    p.translate(w / 2, h / 2)
    p.rotate(-45)
    p.setPen(QPen(qc(LINK if on else DIM), max(1.6, s * .115), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    e, l, q = (.10, .33, .19) if on else (.19, .36, .19)       # start and end of a half link, its radius
    for d in (1, -1):
        path = QPainterPath(QPointF(d * e * s, -q * s))
        path.lineTo(d * l * s, -q * s)
        path.arcTo(QRectF((d * l - q) * s, -q * s, 2 * q * s, 2 * q * s), 90, -180 * d)
        path.lineTo(d * e * s, q * s)
        p.drawPath(path)
    if on:
        p.drawLine(QPointF(-.2 * s, 0), QPointF(.2 * s, 0))
    else:
        p.drawLine(QPointF(0, -.34 * s), QPointF(0, .34 * s))


def _icon_battery(p, w, h, level):
    t = max(1.4, h * .1)
    nub = w * .07
    body = QRectF(t / 2, t / 2, w - nub - t - 1, h - t)
    rrect(p, body.x(), body.y(), body.width(), body.height(), h * .3, None, SHELL, t)
    rrect(p, w - nub, h * .32, nub, h * .36, nub * .45, SHELL)
    m = t * 1.5 + .5
    fw, fh = w - nub - 1 - 2 * m, h - 2 * m
    rrect(p, m, m, max(fh * .6, fw * level), fh, h * .15, 0xF0483E if level < .3 else 0x6BD84F)


def _icon_player(p, w, h, n):
    a = min(h, w * .19)                 # square lights with small round corners
    for k in range(4):
        rrect(p, k * (w - a) / 3, (h - a) / 2, a, a, a * .22, LEDON if k < n else LEDOFF)


ICONS = {"link": (_icon_link, True), "unlink": (_icon_link, False), "battery_h": (_icon_battery, 1.0),
         "battery_m": (_icon_battery, .55), "battery_l": (_icon_battery, .2),
         **{f"player{n}": (_icon_player, n) for n in range(1, 5)}}


_pictures = []
_sliding = False        # the damage now reported is only a scrolling area on its way


def _paint_icon(photo, name):
    if isinstance(name, tuple):             # the application's own picture for each theme
        dark, path = name
        photo.pix = QPixmap(path).scaled(dark.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation) if light else dark
        return
    draw, arg = ICONS[name]
    pix = QPixmap(photo.pix.size())
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    draw(p, pix.width(), pix.height(), arg)
    p.end()
    photo.pix = pix


def _icons(gui):
    """The small pictures are redrawn as shapes in exactly the size the application asks for."""
    find, tk_images, last = gui.get_resource, gui.ImageTk, [None]

    def get_resource(path):
        last[0] = str(path).replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".png")
        return find(path)

    class Images:
        def __getattr__(self, k):
            return getattr(tk_images, k)

        @staticmethod
        def PhotoImage(*a, **k):
            photo = tk_images.PhotoImage(*a, **k)
            _pictures[:] = [q for q in _pictures if q[0]() is not None]
            name, last[0] = last[0], None
            if name in ICONS:
                _paint_icon(photo, name)
                _pictures.append((weakref.ref(photo), name))
            elif name == "support_me_on_kofi_dark":
                _pictures.append((weakref.ref(photo), (photo.pix, find("images/support_me_on_kofi_beige.png"))))
                _paint_icon(photo, _pictures[-1][1])
            return photo
    gui.get_resource, gui.ImageTk = get_resource, Images()


def _light(v):
    return (v >> 16) + (v >> 8 & 255) + (v & 255) > 600


def _button(self, p, x, y):
    o, w, h = self._o, self._w, self._h
    raw, fgr = rgb(o["background"]), rgb(o["foreground"])
    off, down = o["state"] == "disabled", o["state"] == "active"
    if _light(raw) and not _light(fgr):          # a button left in the grey Windows colours
        raw, fgr = 0x4B4B4B, 0xFFFFFF
    hot = self._top._over is self and not off
    if getattr(self, "_role", None) == "theme":
        return _theme_toggle(self, p, x, y, hot, down)
    if _is_tick(self):
        return _tick_button(self, p, x, y, hot, down)
    if getattr(self, "_role", None) == "tab":
        on = raw == RAW_PANEL
        k = tween(self, "tab", 1.0 if on else 0.0, PAGE, lerp)
        _content(self, p, x, y, mix(TEXT, LINK, k), _inset(self) + 1)
        return
    flat = raw == _behind(self)
    base = M(raw)
    wrapped = _wrapper(self.master) if self.master is not None else False
    if wrapped and rgb(self.master._o["background"]) == 0x00C3E3:
        base = mix(base, ACCENT, .16)            # the chosen option of a group
    to = mix(base, HI, (.28 if down else .08 if hot else 0) * LIFT)
    if off:
        to = mix(base, BG, .45)
    if self._img and flat:
        if w > 90:
            rrect(p, x + 1, y + 1, w - 2, h - 2, _corner(self), None, LINE)
    else:
        r = _corner(self)
        rrect(p, x, y, w, h, r - min(2 if r == SMALL else self._x, r - 2) if wrapped else r, tween(self, "bg", to, .06 if down else .16),
              None if wrapped or flat or _lum(base) < 150 else BORDER)
        _surface(to)
    fg = rgb(o["disabledforeground"] or 0x7E7E7E) if off else fgr
    if off and fg == 0x6D6D6D:
        fg = 0x7E7E7E
    if _is_cross(self):
        _cross(self, p, x, y, fg)
    else:
        _content(self, p, x, y, fg, _inset(self) + (0 if self._img else 1))
    _surface()
    p.setOpacity(1)


def _toggle(self, p, x, y):
    o = self._o
    raw, fg = self._colors()
    if raw != _behind(self) and raw != rgb(o["activebackground"]):
        rrect(p, x, y, self._w, self._h, 6, M(raw))
    tx = _content(self, p, x, y, fg, _inset(self) + 1)
    if not self._ind:
        return
    k = tween(self, "on", 1.0 if self._on() else 0.0, FAST, lerp)
    bx, by = x + tx, y + (self._h - 15) // 2
    if self._kind != "radio":
        return _check(p, bx, by, 15, k)
    rrect(p, bx, by, 15, 15, 7.5, mix(PANEL, TOGGLE, k), mix(EDGE, TOGGLE, k), 1.5)
    if k > 0:
        d = 7 * k
        rrect(p, bx + 7.5 - d / 2, by + 7.5 - d / 2, d, d, d / 2, 0xFFFFFF)


def _scale(self, p, x, y):
    o = self._o
    raw = rgb(o["background"])
    W, bd, inset, th = self._w, px(o["borderwidth"]), self._inset, px(o["width"])
    if raw != _behind(self):
        p.fillRect(x, y, W, self._h, qc(M(raw)))
    f, fg = self._f, rgb(o["foreground"])
    cx = self._x_of(self._v)
    if self._way is not None:           # on its way to where the slider was clicked
        self._way[1] = self._way[1] or now()        # begins with the first picture, whatever the new value set off
        k = (now() - self._way[1]) / SNAP
        if k >= 1:
            self._way = None
        else:
            cx += round(self._way[0] * (1 - ease(k)))
            animate((id(self), "snap"), lambda: _redraw(self))
    if o["label"]:
        self._text(p, f, str(o["label"]), x + inset + f.ascent // 2, y + self._ly, fg, raw)
    if boolean(o["showvalue"]):
        s = self._fmt(self._v)
        w = f.measure(s)
        vx = min(max(cx - w // 2, inset + 2), W - inset - 2 - w)
        self._text(p, f, s, x + vx, y + self._vy, fg, raw)
    cy = y + self._ty + bd + th / 2
    # the track ends inside the knob at either end of its way; the knob's way itself is that of Tk
    way = px(o["sliderlength"]) // 2 - 2
    l, r = x + inset + bd + way, x + W - inset - bd - way
    off = o["state"] == "disabled"
    c = x + cx
    rrect(p, l, cy - 2, r - l, 4, 2, TRACK)
    if c > l:
        rrect(p, l, cy - 2, c - l, 4, 2, TRACK if off else TOGGLE)
    hot = self._top._over is self and not off
    d = min(th, 16) + tween(self, "knob", 1.0 if hot or self._grip_on() else 0.0, FAST, lerp)
    rrect(p, c - d / 2, cy - d / 2, d, d, d / 2, KNOBOFF if off else 0xFFFFFF, KNOBEDGE)


def _entry(self, p, x, y):
    o, f = self._o, self._f
    st = o["state"]
    raw = rgb(o["disabledbackground"] if st == "disabled" else o["readonlybackground"] if st == "readonly"
              else o["background"])
    fg = rgb(o["disabledforeground"] if st == "disabled" else o["foreground"])
    if _light(raw):
        raw, fg = 0x4B4B4B, 0xFFFFFF if st != "disabled" else 0x7E7E7E
    foc = self._top._focus is self and self._top._active
    rrect(p, x, y, self._w, self._h, _corner(self), FILL, tween(self, "line", EDGE if self._top._over is self and st == "normal" else INEDGE))
    d, x0 = self._disp(), x + self._x0()
    ty = y + (self._h - f.linespace) // 2
    clip = p._clip
    i = self._inset - 1
    a, b = max(clip[0], x + i), min(clip[2], x + self._w - i)
    if a >= b:
        return
    p.setClipRect(a, clip[1], b - a, clip[3] - clip[1])
    if self._sel and foc:
        s0, s1 = (x0 + f.measure(d[:k]) for k in self._sel)
        rrect(p, s0, ty, s1 - s0, f.linespace, 3, SELECT)
    pos = x0
    for k, ch in enumerate(d):       # one by one, so the caret and the mouse agree with the letters
        nx = x0 + f.measure(d[:k + 1])
        self._text(p, f, ch, pos, ty, fg, raw)
        pos = nx
    if foc and self._blink and st == "normal":
        p.fillRect(x0 + f.measure(d[:self._ins]), ty + 1, 2, f.linespace - 2, qc(LINK))
    p.setClipRect(clip[0], clip[1], clip[2] - clip[0], clip[3] - clip[1])


def _combobox(self, p, x, y):
    w, h, f = self._w, self._h, self._f
    off = self._o["state"] == "disabled"
    hot = self._top._over is self and not off
    rrect(p, x, y, w, h, _corner(self), tween(self, "bg", mix(FILL, HI, .08 * LIFT if hot else 0), .16), BORDER)
    a = self._asize()
    k = tween(self, "open", 1.0 if "pressed" in self._states else 0.0, FAST, lerp)
    cx, cy, s = x + w - 9, y + h / 2, 2.2 * (1 - 2 * k)
    p.setPen(QPen(qc(T(0x7E7E7E) if off else TEXT), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawPolyline([QPointF(cx - 4, cy - s), QPointF(cx, cy + s), QPointF(cx + 4, cy - s)])
    l, r = x + 3, x + w - a - 3
    s = self._s
    tw = f.measure(s)
    j = self._o["justify"]
    tx = l if tw >= r - l or j == "left" else l + (r - l - tw - 1) // 2 if j == "center" else r - tw
    c = p._clip
    a0, a1 = max(c[0], l), min(c[2], r)
    if a0 < a1:
        p.setClipRect(a0, c[1], a1 - a0, c[3] - c[1])
        self._text(p, f, s, tx, y + (h - f.linespace) // 2, 0x7E7E7E if off else 0xFFFFFF, 0)
        p.setClipRect(c[0], c[1], c[2] - c[0], c[3] - c[1])


def _listbox(self, p, x, y):
    p.fillRect(x, y, self._w, self._h, qc(PANEL))
    for r in range(self._h // self._line + 1):
        i = self._first + r
        if i >= len(self._items):
            break
        yy = y + r * self._line
        s = i == self._cur
        if s:
            rrect(p, x + 1, yy, self._w - 2, self._line, 5, ROW)
        self._text(p, self._f, str(self._items[i]), x + 5, yy, LINK if s else 0xFFFFFF, 0)


def _scrollbar(self, p, x, y):
    if self._a <= 0 and self._b >= 1:
        self._states.add("disabled")
        return
    self._states.discard("disabled")
    t, n = self._thumb()
    w = min(self._w, 6)
    hot = "active" in self._states or "pressed" in self._states
    rrect(p, x + (self._w - w) / 2, y + t, w, n, w / 2, tween(self, "bar", BARHOT if hot else BAR))


def _progress(self, p, x, y):
    w, h = self._w, self._h
    m = float(self._o["maximum"]) or 100
    k = tween(self, "v", max(0.0, min(1.0, self._val() / m)), .2, lerp)
    rrect(p, x, y + h / 2 - 4, w, 8, 4, TRACK if light else LINE)
    if k > 0:
        rrect(p, x, y + h / 2 - 4, max(8, w * k), 8, 4, TOGGLE)


def _textbox(self, p, x, y):
    """A recorded input: a click records it anew, so it looks and lights up like the buttons beside it."""
    base = M(rgb(self._o["background"]))
    to = mix(base, HI, .08 * LIFT if self._top._over is self and _control(self) else 0)
    rrect(p, x, y, self._w, self._h, _corner(self), tween(self, "bg", to, .16), None if _lum(base) < 150 else BORDER)
    self._plain_paint(p, x, y)


def _canvas(self, p, x, y):
    raw = rgb(self._o["background"])
    if raw != _behind(self) or self._man == "place":
        p.fillRect(x, y, self._w, self._h, qc(M(raw)))


# ------------------------------------------------------------------ the window: buffer, fades, ring

def _wheel_color(u, t):
    """Colour of the ring at u (0..1 clockwise). Ice and pink breathe between a light and a deep shade."""
    b = .5 + .5 * math.sin(2 * math.pi * 4 * t / TURN)
    c = .5 + .5 * math.sin(2 * math.pi * (4 * t / TURN - .12))
    a = (0x0284FF, mix(0xB3FDFE, 0x5FA9FF, b), 0x0284FF, mix(0xFFCDFF, 0xA98AFF, c))
    u = u % 1 * 4
    i = int(u)
    return mix(a[i], a[(i + 1) % 4], u - i)


RING, OUT = 3.0, 4      # line width; how far the ring reaches outside its control


def _draw_ring(p, r, alpha):
    t = now()
    ph = -(t / TURN) % 1
    x0, y0 = r.x() - OUT + RING / 2, r.y() - OUT + RING / 2
    x1, y1 = r.right() + 1 + OUT - RING / 2, r.bottom() + 1 + OUT - RING / 2
    q = min(getattr(r, "corner", 6) + OUT - RING / 2 + .5, (x1 - x0) / 2, (y1 - y0) / 2)
    # One closed shape painted once: separate lines and arcs leave a faint gap at every joint.
    # The colours follow the outline; each point of it is found by its angle from the middle.
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    side = [((x0 + q, y0), (x1 - q, y0)), ((x1, y0 + q), (x1, y1 - q)), ((x1 - q, y1), (x0 + q, y1)),
            ((x0, y1 - q), (x0, y0 + q))]
    stops = []
    for k, ((ax, ay), (bx, by)) in enumerate(side):
        for s in range(9):
            f = s / 8
            u = math.atan2(cy - (ay + (by - ay) * f), ax + (bx - ax) * f - cx) / (2 * math.pi) % 1
            stops.append((u, _wheel_color(ph + (k + f) / 4, t)))
    stops.sort(key=lambda s: s[0])
    (u0, c0), (u1, c1) = stops[0], stops[-1]
    gap = u0 + 1 - u1
    edge = qc(mix(c1, c0, (1 - u1) / gap if gap > 0 else 0))        # the colour where the angle wraps round
    g = QConicalGradient(cx, cy, 0)
    g.setStops([(0.0, edge), *((u, qc(c)) for u, c in stops if 0 < u < 1), (1.0, edge)])
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setOpacity(alpha)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QBrush(g), RING, Qt.SolidLine, Qt.FlatCap, Qt.RoundJoin))
    p.drawRoundedRect(QRectF(x0, y0, x1 - x0, y1 - y0), q, q)
    p.setOpacity(1)


_CTRL = {"Button", "Checkbutton", "Radiobutton", "Scale", "Entry", "ttk.Combobox"}


_fixed = set()          # names shown in the field of a recorded input that a click does not record anew


def _control(w):
    return (w is not None and not w._dead and not w._istop
            and (w.__class__._key in _CTRL and w._o.get("state") != "disabled"
                 or getattr(w, "is_custom_recording_entry", False) and w.get() not in _fixed))


_stick = False          # the controller was used last, not the mouse


def by_stick(on=True):
    """Only the pointer and the stick light a control; the mouse takes over with a press."""
    global _stick
    if on != _stick:
        _stick = on
        for t in core._tops:
            if t._mapped and not t._dead:
                _later(t)


def _target(n):
    """The control the ring belongs on: under the mouse, else what the stick has chosen. What merely has
    the focus stays dark: a button whose list was closed, a field one types in (that shows its blinking caret)."""
    g = core.Misc.grab_current(n)
    if g is not None and g._top is not n:
        return None
    if _control(n._ptr):
        return n._ptr
    if _stick and n._nav is not None and not n._nav._dead and n._nav._top is n:
        return n._nav
    f = n._focus
    if not (n._active and _control(f) and f._viewable()):
        return None
    return f if _stick else None


class _Round(QRect):
    """A rectangle that knows the corner radius of the control in it."""


def _ring_rect(n, w):
    """(control rectangle, visible part) in window coordinates"""
    if w is None or w._dead or not w._viewable():
        return None
    if w.master is not None and not w.master._istop and _wrapper(w.master):
        w = w.master
    x, y = w._pos()
    c = w._kids[0] if w.__class__._key == "Frame" else w
    corner = _corner(c) if c.__class__._key in ("Button", "Entry", "ttk.Combobox", "Text") and getattr(c, "_role", None) != "tab" else 6
    vis = QRect(0, 0, n._w, n._h)
    m = w.master
    while m is not None and not m._istop:
        if m.__class__._key == "Canvas":
            y += round(getattr(m, "_voff", 0))
            a, b = m._pos()
            # room for the ring at an edge, unless the control itself is scrolled past that edge
            up, down = OUT * (y >= b), OUT * (y + w._h <= b + m._h)
            vis &= QRect(a - OUT, b - up, m._w + 2 * OUT, m._h + up + down)
        m = m.master
    r = _Round(x, y, w._w, w._h)
    r.corner = corner
    return (r, vis) if r.width() > 1 and vis.intersects(r) else None


def _strips(r):
    o = r.adjusted(-OUT - 1, -OUT - 1, OUT + 1, OUT + 1)
    i = 2 + getattr(r, "corner", 6) // 4          # the round corners of the ring reach a little inside
    return QRegion(o) - QRegion(r.adjusted(i, i, -i, -i))


def _ring_moved(n):
    """Compare with what is on screen and repaint where the ring was and where it goes."""
    if n._dead or not n._mapped:
        return
    new = _ring_rect(n, _target(n))
    if new != n._ring:
        old, n._ring = n._ring, new
        for r in (old, new):
            if r:
                n._win.update(_strips(r[0]))
        if old:
            n._ghost = [g for g in n._ghost if g[0] != old] + [(old, now())]


def _unring(n, rect):
    """A menu that goes at once takes the ring on its control along: it would fade away after the menu, or stay for as
    long as the work that follows keeps the program busy."""
    gone = [g for g in n._ghost if rect.intersects(g[0][0])]
    n._ghost = [g for g in n._ghost if g not in gone]
    rings = [g[0] for g in gone]
    if n._ring and rect.intersects(n._ring[0]):
        rings.append(n._ring)
        n._ring = None
    for r in rings:
        n._win.update(_strips(r[0]))


def _later(n):
    animate((id(n), "where"), lambda: _ring_moved(n))


def _modal(n):
    """True while a dialog of this window holds the input."""
    g = core._grab
    if g is not None and not g._dead and g._top._name == "popdown":
        g = getattr(g, "_grab_before", None)
    if g is None or g._dead or g._top is n or not g._top._mapped:
        return False
    t = g._top
    while t is not None:
        t = t._transient if t._transient is not None else t.master._top if t.master is not None else None
        if t is n:
            return True
    return False


def _whole(n):
    if not n._dead:
        n._win.update()


def _fade(n, rect, pix, ms=PAGE):
    if not rect.isEmpty():
        n._fades.append([pix, rect.x(), rect.y(), None, ms])
        n._win.update(rect)


def _snap(n, rect):
    """Put what is on screen in rect on top and let it fade away over what comes next."""
    if n._buf is not None and n._mapped:
        rect = rect & n._buf.rect()
        _fade(n, rect, n._buf.copy(rect))


def _paint_event(win, e):
    n = win.n
    if n._dead:
        return
    if n._dirtyset:
        n._flush()
    t = time.perf_counter()
    if n._buf is None or n._buf.width() != n._w or n._buf.height() != n._h:
        first = n._buf is None
        old, n._buf = n._buf, QPixmap(max(1, n._w), max(1, n._h))
        n._bd = QRegion(n._buf.rect())
        if first and n._name != "popdown":
            pix = QPixmap(n._buf.size())
            pix.fill(qc(M(rgb(n._o["background"]))))
            n._fades.append([pix, 0, 0, None, PAGE])
        elif old is not None:
            p = QPainter(n._buf)
            p.drawPixmap(0, 0, old)
            p.end()
    for w in n._fresh:
        if not w._dead and w._viewable():
            _snap(n, QRect(*w._pos(), w._w, w._h))
    n._fresh = []
    if not n._bd.isEmpty():
        bd, n._bd = n._bd, QRegion()
        p = QPainter(n._buf)
        p._clip = None
        for r in core._merge(bd):
            n._paint_tree(p, 0, 0, (r.x(), r.y(), r.x() + r.width(), r.y() + r.height()))
        p.end()
        n._paints += 1
    _ring_moved(n)
    p = QPainter(win)
    reg = e.region()
    p.setClipRegion(reg)
    for r in core._merge(reg):
        p.drawPixmap(r.topLeft(), n._buf, r)
    s = now()
    if n._fades:
        keep = []
        for f in n._fades:
            if f[3] is None:
                f[3] = s
            k = (s - f[3]) / f[4]
            if k < 1:
                p.setOpacity(1 - ease(k))
                p.drawPixmap(f[1], f[2], f[0])
                keep.append(f)
                r = QRect(f[1], f[2], f[0].width(), f[0].height())
                animate((id(n), "fade", id(f)), lambda r=r: n._dead or n._win.update(r))
        n._fades = keep
        p.setOpacity(1)
    if n._ghost:
        keep = []
        for g in n._ghost:
            k = (s - g[1]) / FAST
            if k < 1:
                p.setClipRegion(reg & QRegion(g[0][1]))
                _draw_ring(p, g[0][0], 1 - k)
                keep.append(g)
            animate((id(n), "ghost", id(g)), lambda r=g[0][0]: n._dead or n._win.update(_strips(r)))
        n._ghost = keep
    if n._ring:
        r, vis = n._ring
        p.setClipRegion(reg & QRegion(vis))
        _draw_ring(p, r, 1)
        if n._active:                      # turns only while the window is in front
            if not n._spin.isActive():
                n._spin.start(33)
        p.setClipRegion(reg)
    a = tween(n, "scrim", SCRIM if _modal(n) else 0.0, PAGE, lerp, lambda: _whole(n))
    if a > 0:
        p.setClipRegion(reg)
        p.fillRect(win.rect(), QColor(0, 0, 0, int(255 * a)))
    p.end()
    n._paint_ms = (time.perf_counter() - t) * 1000
    if win.cloaked:
        QTimer.singleShot(0, lambda: win.cloak(False))


def _turn(n):
    if n._dead or not n._ring or not n._active or not n._mapped or n._win.isMinimized():
        if n._spin is not None:
            n._spin.stop()
        return
    n._win.update(_strips(n._ring[0]) & QRegion(n._ring[1]))


# ------------------------------------------------------------------ hooks

def _popup(w):
    return (w._man == "place" and not w._istop and w.master._istop and w.__class__._key == "Frame"
            and w._w > 40 and w._h > 20)


def _wrap(cls, name, after=None, before=None):
    f = getattr(cls, name)

    def g(self, *a, **k):
        if before:
            before(self, *a, **k)
        r = f(self, *a, **k)
        if after:
            after(self, *a, **k)
        return r
    g.__name__ = name
    setattr(cls, name, g)


def install():
    W = widgets
    Misc._text = _text
    W.Text._plain_paint = _plain_text_paint(W.Text._paint)
    for c, f in ((W.Frame, _frame), (W.LabelFrame, _labelframe), (W.Label, _label), (W.Button, _button),
                 (W._Toggle, _toggle), (W.Scale, _scale), (W.Entry, _entry), (W.Canvas, _canvas),
                 (W.Text, _textbox), (W.Listbox, _listbox), (ttk.Combobox, _combobox),
                 (ttk.Scrollbar, _scrollbar), (ttk.Progressbar, _progress)):
        c._paint = f
    if os.environ.get("UI_THEME") == "light":
        set_theme(True)
    def part(self, x, y):
        """The whole slider answers, as all of it lights up: only the distance along the track counts."""
        if not (0 <= x < self._w and 0 <= y < self._h):
            return ""
        c, half = self._x_of(self._v), max(px(self._o["sliderlength"]), min(px(self._o["width"]), 16)) // 2
        return "trough1" if x < c - half else "slider" if x < c + half else "trough2"
    W.Scale.identify = part

    def snap(self, x):
        """The value under the pointer at once, the knob glides there; it follows the pointer from here on."""
        k = self._way
        old = self._x_of(self._v) + (k[0] * (1 - ease(min(1, (now() - (k[1] or now())) / SNAP))) if k else 0)
        self._drag, self._grip = None, 0
        self.set(self._v_of(x))
        self._way = [old - self._x_of(self._v), 0]
        self._damage()
    W.Scale._snap, W.Scale._way = snap, None
    W.Scale._grip_on = lambda self: getattr(self, "_grip", None) is not None
    core._Win.paintEvent = _paint_event

    geom = Misc._slave_geom

    def slave_geom(self, k, x, y, w, h):
        # A button of a player slot that is too wide for its place moves left, so its outline is not cut off.
        if (k._man == "place" and getattr(self, "_role", None) == "slot" and x > self._w // 2 and x + w > self._w
                and len(k._kids) == 1):
            x = self._w - w - 4
        return geom(self, k, x, y, w, h)
    Misc._slave_geom = slave_geom

    def top_init(self):
        self._buf, self._bd, self._fades, self._fresh, self._ghost = None, QRegion(), [], [], []
        self._ring = self._ptr = self._nav = None
        self._sheets = {}           # content of a scrolling area, drawn once and shifted while it glides
        self._spin = QTimer()
        self._spin.timeout.connect(lambda: _turn(self))
    _wrap(Wm, "_init_top", before=top_init)

    def closed(self):
        """The timer knows the window, so a closed window with everything in it would stay in memory."""
        spin, self._spin = self._spin, None
        if spin is not None:
            spin.stop()
            spin.timeout.disconnect()
            spin.deleteLater()
        self._buf, self._fades, self._fresh, self._ghost, self._sheets = None, [], [], [], {}
        self._ring = None
    _wrap(Wm, "_teardown", closed)

    def dirt(self, x, y, w, h):
        if not _sliding:
            self._sheets = {}
        self._bd += QRect(x, y, w, h)
        self._win.update(x, y, w, h)
    Wm._dirt = dirt

    def unseen(self):
        if not _sliding:
            self._sheets = {}       # it may come into view while the area glides
    Wm._unseen = unseen

    def damage(self, rx=0, ry=0, rw=None, rh=None):
        self._sheets = {}
        if self._mapped:
            self._bd += QRect(0, 0, self._w, self._h)
            self._win.update()
    W.Toplevel._damage = W.Tk._damage = damage

    def crossed(self, new, *a):
        old = self._was
        if old is new:
            return
        for w in (old, new):
            if w is not None and not w._dead and (w.__class__._key in _CTRL or w.__class__._key == "Text"):
                w._damage()
        self._ptr = new if _control(new) else None
        _later(self)

    def crossing(self, *a):
        self._was = self._over
    _wrap(Wm, "_cross", crossed, crossing)

    def focused(self, w):
        if w is not self._ptr:
            self._ptr = None
        _later(self)
    _wrap(Wm, "_set_focus", focused)
    _wrap(Wm, "_activation", lambda self, on: (self._dead or _whole(self), _later(self)))

    def mapped(self):
        if _popup(self):
            self._since = now()
            self._top._fresh.append(self)
        if self._top._ring is not None:
            _later(self._top)
    _wrap(Misc, "_map", mapped)

    def moved(self, *a):
        if self._mapped and _popup(self) and now() - getattr(self, "_since", 0) < .25 \
                and self not in self._top._fresh:
            self._top._fresh.append(self)
    _wrap(Misc, "_move", moved)

    def pressed(self, typ, *a):
        if typ == "ButtonPress":
            by_stick(False)
            f = self._focus
            g = core._grab
            free = g is None or g._dead or g._top is self       # else another window holds the input
            self._typing = f if free and f is not None and not f._dead and f.__class__._key == "Entry" else None
    _wrap(Wm, "_pointer", before=pressed)

    def elsewhere(self, typ, *a):
        """A click beside the field one types in ends typing: no caret, no marked text."""
        if typ != "ButtonPress":
            return
        e, self._typing = self._typing, None
        if e is None or e._dead or self._dead or self._pressed is e:
            return
        e.select_clear()
        if self._focus is e:
            self.focus_set()
    _wrap(Wm, "_pointer", elsewhere)

    def closing(self):
        if self._mapped and not self._top._dead and _popup(self) and not getattr(self, "_at_once", False):
            _snap(self._top, QRect(*self._pos(), self._w, self._h))
        elif self._mapped and not self._top._dead and _popup(self):
            _unring(self._top, QRect(*self._pos(), self._w, self._h))
        if self._mapped and not self._istop and self._top._ring is not None:
            _later(self._top)
    _wrap(Misc, "_unmap", before=closing)

    def poke(self, *a, **k):
        for t in core._tops:
            if t._mapped and not t._dead:
                if ("scrim" in t.__dict__.get("_twn", ()) and t._twn["scrim"][1] > 0) != _modal(t):
                    _whole(t)
                _later(t)
    for c, name in ((Misc, "grab_set"), (Misc, "grab_release"), (Misc, "destroy"), (Wm, "withdraw")):
        _wrap(c, name, poke)
    Misc.grab_set_global = Misc.grab_set
    Wm.wm_withdraw = Wm.withdraw

    # smooth scrolling: the content is at its final place at once, only the picture catches up
    scroll = W.Canvas._scroll_to

    def scroll_to(self, y):
        a = self._oy
        scroll(self, y)
        d = self._oy - a
        if d and self._mapped and not self._top._pressed:
            cur = self._voff if now() - self._vt < FAST else 0
            lim = self._h * .6
            self._vfrom, self._vt = max(-lim, min(lim, cur + d)), now()
            self._voff = self._vfrom
    W.Canvas._scroll_to = scroll_to
    W.Canvas._voff, W.Canvas._vt, W.Canvas._vfrom, W.Canvas._vp = 0, 0.0, 0, 0.0

    def slide(self):
        global _sliding
        if self._dead:
            return
        _sliding = now() - self._vt < FAST      # the last frame is painted normally
        if _sliding and now() - self._vp < FRAME:
            _sliding = False
            animate((id(self), "scroll"), lambda: slide(self))
            return
        try:
            self._damage()
        finally:
            _sliding = False
        _later(self._top)

    def canvas_tree(self, p, x, y, clip):
        if self._voff:
            k = (now() - self._vt) / FAST
            self._voff = 0 if k >= 1 else round(self._vfrom * (1 - ease(k)))
            self._vp = now()
            animate((id(self), "scroll"), lambda: slide(self))
        v = self._voff
        if not v:
            return Misc._paint_tree(self, p, x, y, clip)
        c = max(x, clip[0]), max(y, clip[1]), min(x + self._w, clip[2]), min(y + self._h, clip[3])
        if c[0] >= c[2] or c[1] >= c[3]:
            return
        p.setClipRect(c[0], c[1], c[2] - c[0], c[3] - c[1])
        p._clip = c
        d = self._vfrom
        lo, hi = min(0, -d), self._h + max(0, -d)       # everything that passes through the window while it glides
        lo, hi = math.floor(lo) - 1, math.ceil(hi) + 1
        s = self._top._sheets.get(id(self))
        if s is None:
            s = QPixmap(self._w, hi - lo)
            q = QPainter(s)
            q.translate(0, -lo)
            q._clip = area = (0, lo, self._w, hi)
            q.fillRect(0, lo, self._w, hi - lo, qc(_ground(self)))
            for w in self._kids:
                if w._mapped:
                    w._paint_tree(q, w._x, w._y, area)
            q.end()
            self._top._sheets[id(self)] = s
        p.drawPixmap(x, y + lo + v, s)
    W.Canvas._paint_tree = canvas_tree

    def glide(self, d):
        """Move the content by d pixels at once: shift the picture and paint only the strip that comes in."""
        if tuple(self.yview()) == (0.0, 1.0):
            return                          # all of it is in view
        n = self._top
        n.update_idletasks()
        if self._voff or n._fades or n._buf is None or not n._bd.isEmpty():
            n._win.repaint()                # finish what is waiting, so the picture to shift is right
        self._voff, was = 0, self._oy
        scroll(self, self._oy + d)
        n.update_idletasks()                # may hold it back at an end
        d = self._oy - was
        if not d:
            return
        x, y = self._pos()
        a = QRect(x, y, self._w, self._h) & QRect(0, 0, n._w, n._h)
        if n._buf is not None and abs(d) < a.height():
            n._buf.scroll(0, -d, a)
            strip = QRect(a.x(), a.bottom() + 1 - d if d > 0 else a.y(), a.width(), abs(d))
            n._bd = (n._bd - QRegion(a)) + QRegion(strip)
            for k in n._kids:               # what lies on top of the area was shifted along: paint both places
                if k._mapped and k._man == "place":
                    q = QRect(k._x, k._y, k._w, k._h)
                    n._bd += QRegion(q & a) + QRegion(q.translated(0, -d) & a)
        n._ring, n._ghost = _ring_rect(n, _target(n)), []       # the ring goes along, without a trail
        n._win.update(a.adjusted(-OUT - 1, -OUT - 1, OUT + 1, OUT + 1))
    W.Canvas.glide = glide
    W.Canvas.glide_end = lambda self: self._damage()

    # the drop-down list gets the small rounded corners of Windows 11
    def round_list(self):
        t = self._pop
        if t is not None and not t._dead:
            for a, v in ((33, 3), (34, LINE)):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(t._hwnd()), a,
                                                           ctypes.byref(ctypes.c_int(v)), 4)
    _wrap(ttk.Combobox, "_post", round_list)


def _plain_text_paint(paint):
    def f(self, p, x, y):
        paint(self, _NoFill(p), x, y)     # the rounded background is already there
    return f


class _NoFill:
    def __init__(self, p):
        self._p = p

    def __getattr__(self, k):
        return getattr(self._p, k)

    def fillRect(self, *a):
        pass


# ------------------------------------------------------------------ light and dark theme

theme_file = None       # test scripts only: a file that receives the choice
theme_saver = None      # keeps the choice (app_start: ui_theme in config.yaml); None: not kept


def _caption(n):
    """The title bar of the main window has the colour of the window."""
    bgr = lambda v: (v & 255) << 16 | v & 0xFF00 | v >> 16
    for a, v in ((35, bgr(BG)), (36, 0 if light else 0xFFFFFF), (20, int(not light))):
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(n._hwnd()), a, ctypes.byref(ctypes.c_int(v)), 4)


def set_theme(on):
    """Change every open window at once; only colours change, so nothing is laid out again."""
    global light
    if on == light:
        return
    tops = [t for t in core._tops if not t._dead]
    for t in tops:
        if t._mapped:
            _snap(t, QRect(0, 0, t._w, t._h))
    light = on
    globals().update(LIGHT if on else DARK)

    def walk(w):
        slide = w.__dict__.pop("_twn", {}).get("slide")
        if slide:
            w._twn = {"slide": slide}
        for k in w._kids:
            walk(k)
    for t in tops:
        walk(t)
    for ref, name in list(_pictures):
        photo = ref()
        if photo is None:
            _pictures.remove((ref, name))
        else:
            _paint_icon(photo, name)
    for t in tops:
        t._damage()
    if theme_saver:
        theme_saver("light" if on else "dark")
    if theme_file:
        with open(theme_file, "w") as f:
            f.write("light" if on else "dark")


def _sun(p, cx, cy, a, c):
    p.setPen(Qt.NoPen)
    p.setBrush(qc(c))
    p.drawEllipse(QPointF(cx, cy), a, a)
    p.setPen(QPen(qc(c), max(1.4, a * .34), Qt.SolidLine, Qt.RoundCap))
    for k in range(8):
        u, v = math.cos(k * math.pi / 4), math.sin(k * math.pi / 4)
        p.drawLine(QPointF(cx + u * a * 1.55, cy + v * a * 1.55), QPointF(cx + u * a * 1.95, cy + v * a * 1.95))


def _moon(p, cx, cy, a, c):
    path, cut = QPainterPath(), QPainterPath()
    path.addEllipse(QPointF(cx, cy), a * 1.6, a * 1.6)
    cut.addEllipse(QPointF(cx + a * .85, cy - a * .6), a * 1.35, a * 1.35)
    p.fillPath(path.subtracted(cut), qc(c))


def _theme_toggle(self, p, x, y, hot, down):
    """Sun on the left, moon on the right; the slider lies under the theme in use."""
    w, h = self._w, self._h
    k = tween(self, "slide", 0.0 if light else 1.0, .18, lerp)
    r = _corner(self)
    rrect(p, x, y, w, h, r, INPUT, INEDGE)
    b = 3
    tw = w / 2 - b
    rrect(p, x + b + k * (w / 2 - b), y + b, tw, h - 2 * b, r - b, mix(ROW, HI, (.2 if down else .1 if hot else 0) * LIFT))
    p.setRenderHint(QPainter.Antialiasing, True)
    a = h * .17
    for draw, cx, on in ((_sun, x + b + tw / 2, 1 - k), (_moon, x + w / 2 + tw / 2, k)):
        draw(p, cx, y + h / 2, a, mix(DIM, LINK, on))


def _theme_button(gui):
    """At the right end of the UI Scaling row, in line with the status text above: nothing else moves."""
    init = gui.ControllerWindow.init_interface

    def init_interface(self, *a, **k):
        r = init(self, *a, **k)

        def turn():
            set_theme(not light)
            _caption(self.root._top)
        self.theme_button = gui.tk.Button(self.root, text="", bd=0, highlightthickness=0, relief="flat",
                                          bg=gui.background_color, command=turn)
        self.theme_button._role = "theme"
        put(self)
        _caption(self.root._top)
        return r

    def put(self):
        # the row is as high as the switch; the space above it is what the window has below it
        f = gui.scaling_factor
        h, gap = int(20 * f), int(10 * f)
        self.root.configure(padx=gap, pady=gap)         # gui.py does this at the start, but not when the scale changes
        self.ui_scale_footer.configure(height=h + gap)
        self.ui_scale_footer.winfo_children()[0].pack_configure(pady=(gap, 0))
        if hasattr(self, "theme_button"):
            t = self.header_label
            # the status text ends at the label's inner edge, 12 units from the side of the window
            right = int(12 * f) + _inset(t) + px(t._o["padx"])
            self.theme_button.place(relx=1.0, x=-right, rely=1.0, y=0, anchor="se", width=int(56 * f), height=h)
    gui.ControllerWindow.init_interface = init_interface
    gui.ControllerWindow._sync_ui_scale_footer_height = put
    _wrap(gui.ControllerWindow, "_apply_user_ui_scale", lambda self, *a: put(self))


def _tips(T):
    """The floating labels: only for what the pointer is on now, gone as soon as that is scrolled away."""
    shown, schedule, hide = T._show, T._schedule, T._hide
    live = set()                        # labels on screen or about to be

    def under(w):
        n = w._top
        at = getattr(n, "_at", None)
        k = n._hit(*at) if at and w._viewable() else None
        while k is not None and k is not w:
            k = None if k._istop else k.master
        return k is w

    def _schedule(self, event=None):
        schedule(self, event)
        live.add(self)

    def _hide(self, event=None):
        live.discard(self)
        hide(self, event)

    def _show(self):
        w = self.widget
        if w._dead or not under(w):
            self.after_id = None
            live.discard(self)
            return
        make = Wm.wm_overrideredirect

        def plain(t, flag=None):
            t._tip = True
            return make(t, flag)
        Wm.wm_overrideredirect = plain
        try:
            shown(self)
        finally:
            Wm.wm_overrideredirect = make
        t = self.tip
        if t is not None:
            t._o["background"] = t._kids[0]._o["background"]        # nothing else shows at the corners
            r = _ring_rect(w._top, w) if _control(w) else None
            if r and t._place:                                      # clear of the ring round the control
                x, y = t._place
                top, far = w._top._origin()[1] + r[0].y(), OUT + 3
                t._place = x, top - far - t._rh if y < top else top + r[0].height() + far
            t._put_idle()                                           # at its place before it becomes visible
            for a, v in ((33, 3), (34, LINE)):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(t._hwnd()), a,
                                                           ctypes.byref(ctypes.c_int(v)), 4)
    T._schedule, T._hide, T._show = _schedule, _hide, _show

    def scrolled(c):
        for tip in list(live):
            w = tip.widget
            while w is not None and w is not c:
                w = None if w._istop else w.master
            if w is c:
                tip._hide()
    for name in ("_scroll_to", "glide"):
        f = getattr(widgets.Canvas, name)

        def g(self, y, f=f):
            a = self._oy
            f(self, y)
            if self._oy != a:
                scrolled(self)
        setattr(widgets.Canvas, name, g)

    # As in Tk, what the wheel brings under a resting pointer hears that the pointer is there now.
    # (Not for the stick: the selection must not jump to where the mouse happens to be.)
    def pointer(self, typ, x, y, *a):
        self._at = x, y
    _wrap(Wm, "_pointer", before=pointer)

    def cross(self, new, *a):
        if new is None and self._pressed is None:
            self._at = None
    _wrap(Wm, "_cross", before=cross)

    def rest(n, x, y, gx, gy, state):
        n._still = None
        if not n._dead and n._at == (x, y) and n._pressed is None:
            n._flush()
            h = n._hit(x, y)
            n._cross(h if n._redirect(h) is h else None, gx, gy, state, x, y)

    def wheel(self, x, y, gx, gy, delta, state):
        self._at = x, y
        if getattr(self, "_still", None):
            self.after_cancel(self._still)
        self._still = self.after(120, rest, self, x, y, gx, gy, state)
    _wrap(Wm, "_wheel", wheel)


def install_app(gui):
    """Connect the parts only the application knows: controller cursor and settings tabs."""
    _fixed.update((gui.GYRO_LOCK_LABEL, gui.MODE_SHIFT_LABEL))
    schedule = gui.ControllerWindow._schedule_user_ui_scale

    # a list button and a field are as high as a button with its outline
    for c, own in ((widgets.Entry, 2), (ttk.Combobox, 0)):
        def high(self, own=own, plain=c._measure):
            ask = []
            self._request = lambda *size: ask.append(size)      # one request only: a second one would lay out the page twice
            try:
                plain(self)
            finally:
                del self._request
            w, h = ask[-1]
            f = self._f
            want = f.linespace + f.button[1] + 2 * int(2 * gui.scaling_factor)
            row = self.__dict__.get("_level")          # the buttons beside it, where they differ a little
            if row and abs(row - want) < want // 6:
                want = row
            self._request(w, max(want, h if own and px(self._o["borderwidth"]) > 2 else 0))
        c._measure = high

    def later(self, value, apply_delay=0, *a, **k):
        # applying it stops the pictures for a moment: let the knob arrive first
        way = self.ui_scale_slider._way
        left = ((way[1] or now()) + SNAP - now()) * 1000 + 20 if way else 0
        return schedule(self, value, max(apply_delay, int(left)), *a, **k)
    gui.ControllerWindow._schedule_user_ui_scale = later

    _icons(gui)
    gui.background_color = gui.player_number_bg_color = f"#{RAW_BG:06X}"
    _theme_button(gui)
    O = gui.FocusOutline

    def update(self, widget):
        if not widget or not widget.winfo_exists():
            self.hide()
            return
        self.target_widget, self.active = widget, True
        n = widget._top
        n._nav, n._ptr = widget, None
        _later(n)

    def hide(self):
        if self.active:
            self.active, self.target_widget = False, None
            for t in core._tops:
                if not t._dead and t._nav is not None:
                    t._nav = None
                    _later(t)
    O.update, O.hide, O.stick = update, hide, staticmethod(by_stick)
    init = gui.PlayerInfoBlock.__init__

    def slot(self, *a, **k):
        init(self, *a, **k)
        self.controllers_frame._role, self.battery_frame._role = "slot", "slot end"
        self.main_frame._role = "player"
    gui.PlayerInfoBlock.__init__ = slot
    _tips(gui.Tooltip)
    show = gui.ControllerWindow.show_settings_tab

    def show_tab(self, tab_id):
        for btn, frame in getattr(self, "settings_tab_buttons", {}).values():
            btn._role = frame._role = "tab"
        n = self.root._top
        old = getattr(self, "settings_active_tab", None)
        f = getattr(self, "controller_mapping_frame", None)
        if f is not None and old != tab_id and self.root._mapped:
            m = f.master
            if m._viewable():
                _snap(n, QRect(*m._pos(), m._w, m._h))
        show(self, tab_id)
        if f is not None and tab_id in getattr(self, "settings_tab_buttons", {}):
            f.master._tab = self.settings_tab_buttons[tab_id][1]
            _redraw(f.master)
    gui.ControllerWindow.show_settings_tab = show_tab
