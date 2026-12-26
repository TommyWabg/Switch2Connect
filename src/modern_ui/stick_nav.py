"""Controller navigation: the right stick scrolls when it has nothing else to do, the left stick stays in
the scrolling area until its top or bottom is reached. gui.py itself stays unmodified; its own navigation
still picks the controls, this module only decides which ones it may pick from."""
import ctypes
import logging
import os
import time
import tkinter as tk

log = logging.getLogger("stick_nav")
DEAD = .25              # share of the way below which the stick counts as released
SPEED = 2.2             # window heights per second at full deflection
IDLE, STEP = 40, 15     # ms between looks at the stick: resting, scrolling


def _cells(fn):
    return dict(zip(fn.__code__.co_freevars, fn.__closure__ or ()))


def _foreground():
    u, pid = ctypes.windll.user32, ctypes.c_ulong()
    u.GetForegroundWindow.restype = ctypes.c_void_p
    u.GetWindowThreadProcessId(ctypes.c_void_p(u.GetForegroundWindow()), ctypes.byref(pid))
    return pid.value == os.getpid()


def _inside(w, area):
    while w is not None:
        if w is area:
            return True
        w = w.master
    return False


def _mid(w):
    return w.winfo_rooty() + w.winfo_height() / 2


def install(gui):
    W, CONFIG = gui.ControllerWindow, gui.CONFIG
    init = W.init_interface

    def init_interface(self, *a, **k):
        found = []
        own, after = "after" in tk.Tk.__dict__, tk.Tk.after

        def spy(w, ms, fn=None, *b):
            if getattr(fn, "__name__", "") == "poll_ui_navigation" and not found:
                found.append(fn)
            return after(w, ms, fn, *b)
        tk.Tk.after = spy
        try:
            r = init(self, *a, **k)
        finally:
            if own:
                tk.Tk.after = after
            else:
                del tk.Tk.after
        try:
            _rules(self, found[0])
        except (IndexError, KeyError):
            log.exception("the navigation of gui.py has changed; its own rules stay in use")
        _Scroller(self, CONFIG)
        return r
    W.init_interface = init_interface
    _hold(W)


# ------------------------------------------------------------------ sliders
def _hold(W):
    """A slider held with the stick changes like a number field: one step at once, then faster the longer it is held.
    gui.py asks these three functions about the selected number field; here they answer for a slider as well, so speed
    (NUM_REPEAT_...) and saving once on release are the same."""
    numeric, due, adjust = W._is_numeric_entry, W._nav_numeric_hold_should_step, W._nav_adjust_numeric_entry

    def is_numeric(self, w):
        return isinstance(w, tk.Scale) and bool(w.winfo_exists()) or numeric(self, w)

    def should_step(self, w, up, now):
        if isinstance(w, tk.Scale):
            self.nav_last_move_time = now    # A let go just before the stick must not move the selection at once
        return due(self, w, up, now)

    def step(self, w, up):
        if not isinstance(w, tk.Scale):
            return adjust(self, w, up)
        d = float(w.cget("resolution")) or 1.0
        w.set(float(w.get()) + (d if up else -d))
        return True
    W._is_numeric_entry, W._nav_numeric_hold_should_step, W._nav_adjust_numeric_entry = is_numeric, should_step, step


# ------------------------------------------------------------------ left stick
def _rules(win, poll):
    cell = _cells(poll)["spatial_navigate"]
    navigate = cell.cell_contents
    every = _cells(navigate)["get_focusable_widgets"].cell_contents
    limit = []                               # the controls the next move may choose from

    def choose(parent, lst=None):
        if limit and parent is win.root:
            return list(limit[0])
        r = every(parent, lst)
        if lst is None and isinstance(parent, tk.Toplevel) and parent is not win.root:
            # a button that is locked while it works ("Applying...") stays selected, instead of the one next to it
            f = win.root.focus_get()
            if isinstance(f, tk.Button) and f not in r and f.winfo_toplevel() is parent and f.winfo_ismapped():
                r.append(f)
        return r
    _cells(navigate)["get_focusable_widgets"].cell_contents = choose
    area, view = win.scroll_content_frame, win.content_canvas

    def at(end):
        a, b = view.yview()
        return a <= .0005 if end == "UP" else b >= .9995

    def visible(w):
        y = _mid(w)
        return view.winfo_rooty() <= y < view.winfo_rooty() + view.winfo_height()

    def spatial_navigate(current, direction):
        getattr(win.focus_outline, "stick", bool)()      # from now on the choice of the stick is lit
        if win._nav_top_dialog() is not None or not isinstance(current, tk.Widget):
            return navigate(current, direction)
        _, popup, anchor = win._nav_top_popup()
        if popup is not None:
            framed = type(anchor).__name__ == "Frame"     # gui.py then offers the frame instead of the button in it
            before = win.focus_outline.target_widget
            if framed and _inside(current, anchor):
                navigate(anchor, direction)
                if win.focus_outline.target_widget is before and win.root.focus_get() in (None, win.root):
                    navigate(current, direction)          # nothing in that direction: into the popup, as in gui.py
            else:
                navigate(current, direction)
            if framed and win.root.focus_get() is anchor:
                inner = every(anchor)
                if inner:
                    select(inner[0])
            return
        widgets = every(win.root)
        if current not in widgets:
            return navigate(current, direction)
        inner = [w for w in widgets if _inside(w, area)]
        outer = [w for w in widgets if w not in inner]
        if current in inner:
            y, x = _mid(current), current.winfo_rootx() + current.winfo_width() / 2
            if direction in ("UP", "DOWN"):
                more = any(_mid(w) < y - 5 if direction == "UP" else _mid(w) > y + 5 for w in inner)
                if not more and not at(direction):
                    view.yview_moveto(0.0 if direction == "UP" else 1.0)     # first the end of the page
                    return
                allowed = inner if more else outer + [current]
            else:
                allowed = inner
        else:                                # what is scrolled out of sight cannot be reached from outside
            allowed = outer + [w for w in inner if visible(w)]
        limit[:] = [allowed]
        try:
            return navigate(current, direction)
        finally:
            limit.clear()
    cell.cell_contents = spatial_navigate
    dialog = win._nav_top_dialog

    seen = {"dialog": None, "from": None}    # the open dialog, and what was selected in the main window before it
    win._nav_dialog_closed = 0.0

    def usable(w):
        return isinstance(w, tk.Widget) and w.winfo_exists() and w.winfo_viewable()

    def select(w):
        """The same as _select in gui.py"""
        win.root.focus_set()
        if not isinstance(w, tk.Button):
            w.focus_set()
        win.focus_outline.update(w)

    def top_dialog():
        """An open drop-down list holds the input too, but it is not a dialog (Tk itself gives no name for it).
        gui.py asks for the dialog at the start of every look at the stick. When the dialog is gone, what was selected
        before is selected again right then, so the first push of the stick already moves on from there."""
        w = dialog()
        if getattr(w, "_name", "") == "popdown":
            return None
        try:
            t = win.focus_outline.target_widget
            if w is not None:
                seen["dialog"] = w
            elif seen["dialog"] is not None:
                seen["dialog"], back = None, seen["from"]
                win._nav_dialog_closed = time.monotonic()
                if win.ui_navigation_active and not (usable(t) and t.winfo_toplevel() is win.root):
                    popup = win._nav_top_popup()[1]
                    if not usable(back) or popup is not None and not _inside(back, popup):
                        back = next(iter(every(popup)), None) if popup is not None else None
                    if back is not None:
                        select(back)
            else:
                seen["from"] = t if usable(t) else None
        except (AttributeError, tk.TclError):
            log.debug("selection after a dialog", exc_info=True)
        return w
    win._nav_top_dialog = top_dialog
    close_popup = win._nav_close_top_popup

    def close_top_popup():
        """gui.py marks the frame around the button that opened the popup; a frame can be neither pressed nor left."""
        done = close_popup()
        t = win.focus_outline.target_widget
        if done and usable(t) and type(t).__name__ == "Frame":
            inner = every(t)
            if inner:
                select(inner[0])
        return done
    win._nav_close_top_popup = close_top_popup

    def ensure(widget):
        """Bring the control into view with room for its outline; the first and last row show the end of the page."""
        try:
            if not _inside(widget, area):
                return
            win.root.update_idletasks()
            rows = [_mid(w) for w in every(area)]
            y = _mid(widget)
            if rows and y - min(rows) < 15:
                return view.yview_moveto(0.0)
            if rows and max(rows) - y < 15:
                return view.yview_moveto(1.0)
            room = int(12 * gui_scale())
            top = widget.winfo_rooty() - area.winfo_rooty() - room
            bottom = top + widget.winfo_height() + 2 * room
            first, high = view.canvasy(0), view.winfo_height()
            total = max(1, area.winfo_reqheight())
            if top < first:
                view.yview_moveto(max(0.0, top / total))
            elif bottom > first + high:
                view.yview_moveto(min(1.0, max(0.0, (bottom - high) / total)))
        except (AttributeError, tk.TclError):
            pass

    def gui_scale():
        import gui
        return gui.scaling_factor
    win._ensure_scrolled_widget_visible = ensure


# ------------------------------------------------------------------ right stick
class _Scroller:
    def __init__(self, win, cfg):
        self.win, self.cfg = win, cfg
        self.view, self.last, self.rest, self.told = None, 0.0, 0.0, None
        win.root.after(500, self.tick)

    def stick(self):
        best = 0.0
        for vc in getattr(self.win, "current_controllers", None) or ():
            for c in getattr(vc, "controllers", None) or () if vc is not None else ():
                d = getattr(c, "last_input_data", None)
                if d is None or getattr(c, "is_joycon_left", lambda: False)():
                    continue
                if getattr(c, "is_joystick_calibrating", False):
                    return 0.0
                x, y = d.right_stick
                if abs(y) > DEAD and abs(y) >= abs(x) and abs(y) > abs(best):
                    best = y
        return best

    def busy(self):
        """True while the right stick has its own function."""
        import utils
        w = self.win
        if getattr(w, "recording_controllers", False) or getattr(utils, "profile_selection_active", False):
            return True
        if self.cfg.get_mapping_setting("r_joystick_mapping", "Default") in ("Mouse", "Scroll Wheel"):
            return True                      # it already moves the pointer or turns the wheel
        t = getattr(getattr(w, "focus_outline", None), "target_widget", None)
        try:
            f = w.root.focus_get()
        except KeyError:
            f = None
        if f is None or f is w.root:
            f = t
        try:
            if getattr(w.root.grab_current(), "_name", "") == "popdown":
                return True                  # an open list
        except KeyError:
            return True
        if not getattr(w, "ui_navigation_active", False):
            return False
        return isinstance(f, tk.Scale) or isinstance(f, tk.Entry) and w._is_numeric_entry(f)

    def area(self):
        """What can be scrolled now: the list of an open dialog or menu, else the page."""
        w = self.win
        top = w._nav_top_dialog()
        if top is None:
            top = w._nav_top_popup()[1]
        if top is None:
            return w.content_canvas if w.content_scrollbar.winfo_manager() else None
        todo = [top]
        while todo:
            c = todo.pop()
            if isinstance(c, tk.Canvas) and c.winfo_viewable() and c.yview() != (0.0, 1.0):
                return c
            todo += c.winfo_children()
        return None

    def tick(self):
        w, wait = self.win, IDLE
        if getattr(w, "is_quitting", False):
            return
        try:
            y = self.stick()
            if y and w.root.state() in ("normal", "zoomed") and _foreground() and not self.busy():
                view, now = self.area(), time.perf_counter()
                if view is not None:
                    dt = min(.05, now - self.last) if self.view is view else STEP / 1000
                    self.view, self.last, wait = view, now, STEP
                    v = ((min(1.0, abs(y)) - DEAD) / (1 - DEAD)) ** 1.6
                    move = self.rest + (-v if y > 0 else v) * SPEED * view.winfo_height() * dt
                    self.rest = move - int(move)
                    if int(move):
                        self.move(view, int(move))
                    return
            self.explain()
            if self.view is not None:
                view, self.view, self.rest = self.view, None, 0.0
                if view.winfo_exists():
                    getattr(view, "glide_end", lambda: None)()
        except Exception:
            log.exception("scrolling with the stick failed")
        finally:
            w.root.after(wait, self.tick)

    def explain(self):
        """Log it when the stick is ignored after a dialog because Windows made another program the active one."""
        w = self.win
        if time.monotonic() - getattr(w, "_nav_dialog_closed", 0.0) > 10 or self.told == w._nav_dialog_closed or _foreground():
            return
        self.told = w._nav_dialog_closed
        log.warning("after closing a window another program is the active one; the stick is ignored until this one is active")

    def move(self, view, d):
        if hasattr(view, "glide"):
            return view.glide(d)
        r = [float(v) for v in view.tk.splitlist(view.cget("scrollregion"))]
        view.yview_moveto((view.canvasy(0) + d - r[1]) / max(1.0, r[3] - r[1]))
