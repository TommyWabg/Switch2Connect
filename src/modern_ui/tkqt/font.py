"""tkinter.font replacement."""
import math
import weakref

from . import gdi

NORMAL, ROMAN, BOLD, ITALIC = "normal", "roman", "bold", "italic"
_named = weakref.WeakValueDictionary()
scaling = [4 / 3]
SYSTEM = {"TkDefaultFont": ("Segoe UI", 9), "TkTextFont": ("Segoe UI", 9), "TkFixedFont": ("Courier New", 10),
          "TkMenuFont": ("Segoe UI", 9), "TkHeadingFont": ("Segoe UI", 9), "TkCaptionFont": ("Segoe UI", 9),
          "TkSmallCaptionFont": ("Segoe UI", 9), "TkIconFont": ("Segoe UI", 9), "TkTooltipFont": ("Segoe UI", 9)}


def splitlist(v):
    if isinstance(v, (tuple, list)):
        return tuple(v)
    if not isinstance(v, str):
        return (v,)
    out, i, n = [], 0, len(v)
    while i < n:
        if v[i].isspace():
            i += 1
            continue
        if v[i] == "{":
            depth, j = 1, i + 1
            while j < n and depth:
                depth += {"{": 1, "}": -1}.get(v[j], 0)
                j += 1
            out.append(v[i + 1:j - 1])
            i = j
        else:
            j = i
            while j < n and not v[j].isspace():
                j += 1
            out.append(v[i:j])
            i = j
    return tuple(out)


def tolist(v):
    parts = []
    for p in v:
        p = str(p)
        parts.append("{" + p + "}" if p == "" or any(c.isspace() for c in p) else p)
    return " ".join(parts)


def parse(spec):
    """-> (family, size, frozenset(styles))"""
    if isinstance(spec, Font):
        return spec.key()
    if isinstance(spec, str):
        if spec in _named:
            return _named[spec].key()
        if spec in SYSTEM:
            return SYSTEM[spec] + (frozenset(),)
    if not spec:
        return SYSTEM["TkDefaultFont"] + (frozenset(),)
    p = splitlist(spec)
    size, st = 9, []
    if len(p) > 1:
        try:
            size = int(p[1])
        except (TypeError, ValueError):
            st.append(str(p[1]))
    for s in p[2:]:
        st += str(s).split()
    return str(p[0]), size, frozenset(s for s in st if s not in ("normal", "roman"))


_res = {}


def resolve(spec):
    try:
        k = (spec if not isinstance(spec, list) else tuple(spec))
        named = isinstance(k, Font) or k in _named
        if not named and (k, scaling[0]) in _res:
            return _res[k, scaling[0]]
    except TypeError:
        named = True
    fam, size, st = parse(spec)
    px = -size if size < 0 else int(size * scaling[0] + 0.5)
    f = gdi.GdiFont.get(fam, max(1, px), "bold" in st, "italic" in st, "underline" in st, "overstrike" in st)
    if not named:
        _res[k, scaling[0]] = f
    return f


def points(size):
    """What Tk reports for a pixel size: points, halves rounded down."""
    return size if size >= 0 else max(1, math.ceil(-size / scaling[0] - .5001))


class Font:
    _n = 0

    def __init__(self, root=None, font=None, name=None, exists=False, **kw):
        fam, size, st = parse(font) if font else SYSTEM["TkDefaultFont"] + (frozenset(),)
        if font:
            size = points(size)  # tkinter copies "font actual", which reports whole points
        self._o = {"family": fam, "size": size, "weight": "bold" if "bold" in st else "normal",
                   "slant": "italic" if "italic" in st else "roman", "underline": int("underline" in st),
                   "overstrike": int("overstrike" in st)}
        self._o.update(kw)
        Font._n += 1
        self.name = name or f"font{Font._n}"
        _named[self.name] = self
        self.users = set()

    def key(self):
        o = self._o
        st = {s for s, on in (("bold", o["weight"] == "bold"), ("italic", o["slant"] == "italic"),
                              ("underline", o["underline"]), ("overstrike", o["overstrike"])) if on}
        return o["family"], int(o["size"]), frozenset(st)

    def __str__(self):
        return self.name

    def cget(self, k):
        return self._o[k]
    __getitem__ = cget

    def configure(self, **kw):
        if not kw:
            return dict(self._o)
        self._o.update(kw)
        from . import core
        core.font_changed(self)
    config = configure

    def actual(self, option=None, displayof=None):
        d = dict(self._o, size=points(int(self._o["size"])))
        return d[option] if option else d

    def copy(self):
        return Font(**self._o)

    def measure(self, text, displayof=None):
        return resolve(self).measure(str(text))

    def metrics(self, *opts, **kw):
        f = resolve(self)
        d = {"ascent": f.ascent, "descent": f.descent, "linespace": f.linespace, "fixed": f.fixed}
        return d[opts[0]] if opts else d


def nametofont(name, root=None):
    return _named[name] if name in _named else Font(font=name)


def families(root=None, displayof=None):
    from PySide6.QtGui import QFontDatabase
    return tuple(QFontDatabase.families())
