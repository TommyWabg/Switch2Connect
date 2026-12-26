"""Fonts through GDI, the same text engine Tk uses, so every glyph and width matches.

Rendered strings are cached as pixmaps; painting a page is then only image copies.
"""
import ctypes
import json
import os
from ctypes import wintypes as W
from collections import OrderedDict
from PySide6.QtGui import QImage, QPixmap

_g = ctypes.WinDLL("gdi32")
_u = ctypes.WinDLL("user32")
H = ctypes.c_void_p
for f, res, args in (
    (_g.CreateCompatibleDC, H, [H]), (_g.SelectObject, H, [H, H]), (_g.DeleteObject, W.BOOL, [H]),
    (_g.CreateFontW, H, [ctypes.c_int] * 5 + [W.DWORD] * 8 + [W.LPCWSTR]),
    (_g.GetTextExtentPoint32W, W.BOOL, [H, W.LPCWSTR, ctypes.c_int, ctypes.POINTER(W.SIZE)]),
    (_g.GetTextMetricsW, W.BOOL, [H, ctypes.c_void_p]),
    (_g.CreateDIBSection, H, [H, ctypes.c_void_p, W.UINT, ctypes.POINTER(ctypes.c_void_p), H, W.DWORD]),
    (_g.SetTextColor, W.DWORD, [H, W.DWORD]), (_g.SetBkMode, ctypes.c_int, [H, ctypes.c_int]),
    (_g.SetBkColor, W.DWORD, [H, W.DWORD]),
    (_g.ExtTextOutW, W.BOOL, [H, ctypes.c_int, ctypes.c_int, W.UINT, ctypes.POINTER(W.RECT), W.LPCWSTR, W.UINT, ctypes.c_void_p]),
    (_g.GetGlyphIndicesW, W.DWORD, [H, W.LPCWSTR, ctypes.c_int, ctypes.POINTER(W.WORD), W.DWORD]),
    (_g.GdiFlush, W.BOOL, []), (_u.GetSysColor, W.DWORD, [ctypes.c_int]),
):
    f.restype, f.argtypes = res, args


class TEXTMETRICW(ctypes.Structure):
    _fields_ = [(n, W.LONG) for n in ("height", "ascent", "descent", "intl", "extl", "ave", "max", "weight",
                                      "overhang", "dax", "day")] + \
               [(n, W.WCHAR) for n in ("first", "last", "default", "brk")] + \
               [(n, W.BYTE) for n in ("italic", "underlined", "struck", "pitch", "charset")]


class BMI(ctypes.Structure):
    _fields_ = [("size", W.DWORD), ("w", W.LONG), ("h", W.LONG), ("planes", W.WORD), ("bits", W.WORD),
                ("comp", W.DWORD), ("img", W.DWORD), ("x", W.LONG), ("y", W.LONG), ("used", W.DWORD),
                ("imp", W.DWORD), ("mask", W.DWORD * 3)]


_dc = _g.CreateCompatibleDC(None)
_g.SetBkMode(_dc, 1)
# Sizes Tk derives from a font, recorded from the real Tk by bench/fontmetrics.py:
# average width, button extra (w, h), extra of a button with a width, check/radio extra (w, h)
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fontmetrics.json")) as _f:
    _METRICS = json.load(_f)
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Tk's own substitutes for characters a font does not have, instead of GDI's font linking
FALLBACK = ("MS Gothic", "Noto Sans CJK TC Thin", "Microsoft JhengHei", "Segoe UI Symbol")
PAD = 3  # room for glyph overhang on either side


class GdiFont:
    cache = {}

    @classmethod
    def get(cls, family, px, bold=False, italic=False, underline=False, strike=False):
        k = (family.lower(), px, bold, italic, underline, strike)
        f = cls.cache.get(k)
        if f is None:
            f = cls.cache[k] = cls(family, px, bold, italic, underline, strike)
        return f

    def __init__(self, family, px, bold, italic, underline, strike):
        self.h = _g.CreateFontW(-px, 0, 0, 0, 700 if bold else 400, italic, underline, strike,
                                1, 4, 0, 0, 2, family)
        tm = TEXTMETRICW()
        _g.SelectObject(_dc, self.h)
        _g.GetTextMetricsW(_dc, ctypes.byref(tm))
        self.ascent, self.descent = tm.ascent, tm.descent
        self.linespace = tm.ascent + tm.descent
        self.fixed = 0 if tm.pitch & 1 else 1
        self._w = {}
        self._key = family, px, bold, italic, underline, strike
        self._sub = {}
        self.zero = self.measure("0")
        m = _METRICS.get(family.lower() + ("|b" if bold else "|n"))
        if m and 5 <= px < 5 + len(m):
            a = m[px - 5]
        else:
            avg = (self.measure(_LETTERS) // 26 + 1) // 2
            ls = self.linespace
            a = [avg, max(1, int(1.5 * avg - 7.5)), max(1, (14 * ls + 4) // 8 - ls - 8), 2, 13 + avg, 3]
        self.avg, self.button, self.check = a[0], (a[1], a[2]), (a[4], a[5])

    def _has(self, c):
        i = W.WORD()
        _g.SelectObject(_dc, self.h)
        _g.GetGlyphIndicesW(_dc, c, 1, ctypes.byref(i), 1)
        return i.value != 0xffff

    def _font_for(self, c):
        f = self._sub.get(c)
        if f is None:
            f = self
            if ord(c) < 0x10000 and not self._has(c):
                for n in FALLBACK:
                    g = GdiFont.get(n, *self._key[1:])
                    if g._has(c):
                        f = g
                        break
            self._sub[c] = f
        return f

    def runs(self, text):
        """[(font, part)] the way Tk switches fonts inside a string"""
        if text.isascii():
            return [(self, text)]
        out = []
        for c in text:
            f = self._font_for(c)
            if out and out[-1][0] is f:
                out[-1][1] += c
            else:
                out.append([f, c])
        return out

    def measure(self, text):
        if not text:
            return 0
        w = self._w.get(text)
        if w is None:
            if not text.isascii():
                r = self.runs(text)
                if len(r) > 1 or r[0][0] is not self:
                    w = self._w[text] = sum(f.measure(t) if f is not self else self._extent(t) for f, t in r)
                    return w
            if len(self._w) > 5000:
                self._w.clear()
            w = self._w[text] = self._extent(text)
        return w

    def _extent(self, text):
        s = W.SIZE()
        _g.SelectObject(_dc, self.h)
        _g.GetTextExtentPoint32W(_dc, text, len(text.encode("utf-16-le")) // 2, ctypes.byref(s))
        return s.cx


_pix = OrderedDict()


def text_pixmap(font, text, fg, bg):
    """(pixmap of one line, px it starts left of the text origin). fg/bg are 0xRRGGBB ints."""
    k = (font, text, fg, bg)
    p = _pix.get(k)
    if p is not None:
        _pix.move_to_end(k)
        return p
    w, h = font.measure(text) + 2 * PAD, font.linespace
    bmi = BMI(40, w, -h, 1, 32, 0)
    bits = ctypes.c_void_p()
    bmp = _g.CreateDIBSection(_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = _g.SelectObject(_dc, bmp)
    _g.SelectObject(_dc, font.h)
    _g.SetBkColor(_dc, (bg & 0xff) << 16 | bg & 0xff00 | bg >> 16)
    r = W.RECT(0, 0, w, h)
    _g.ExtTextOutW(_dc, 0, 0, 2, ctypes.byref(r), "", 0, None)
    _g.SetTextColor(_dc, (fg & 0xff) << 16 | fg & 0xff00 | fg >> 16)
    _g.SetBkMode(_dc, 1)
    x = PAD
    for f, t in font.runs(text):
        _g.SelectObject(_dc, f.h)
        _g.ExtTextOutW(_dc, x, font.ascent - f.ascent, 0, None, t, len(t.encode("utf-16-le")) // 2, None)
        x += f.measure(t) if f is not font else font._extent(t)
    _g.GdiFlush()
    buf = ctypes.string_at(bits, w * h * 4)
    # keep the side room only where a glyph really reaches into it
    blank = (bg & 0xffffff).to_bytes(4, "little") * PAD
    n = PAD * 4
    left = 0 if any(buf[i:i + n] != blank for i in range(0, len(buf), w * 4)) else PAD
    right = 0 if any(buf[i - n:i] != blank for i in range(w * 4, len(buf) + 1, w * 4)) else PAD
    im = QImage(buf, w, h, w * 4, QImage.Format_RGB32)
    p = QPixmap.fromImage(im.copy(left, 0, max(1, w - left - right), h)), PAD - left
    _g.SelectObject(_dc, old)
    _g.DeleteObject(bmp)
    _pix[k] = p
    if len(_pix) > 4000:
        _pix.popitem(last=False)
    return p


def sys_color(i):
    c = _u.GetSysColor(i)
    return (c & 0xff) << 16 | c & 0xff00 | c >> 16
