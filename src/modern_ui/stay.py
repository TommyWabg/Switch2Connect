"""The control in use stays where it is when using it changes what the window shows.

Three causes in gui.py, each handled from outside: a row that gets wider or taller with the other choice (room for the
larger one is kept free), a button whose text changes length (it is as wide as its longest text), and a floating panel
that is placed anew after its contents changed (it is placed so that the control last used does not move)."""
import logging
import tkinter as tk

log = logging.getLogger("stay")
DRIVER = ("Uninstall {} Driver", "Repair {} Driver", "Install {} Driver")


def _panel(win, w):
    """The floating panel w lies in, or None"""
    while w is not None and w is not win.root:
        if w.master is win.root:
            return w if w.winfo_manager() == "place" and "_stay_anchor" in w.__dict__ else None
        w = w.master
    return None


def _here(w):
    try:
        return w is not None and bool(w.winfo_exists()) and bool(w.winfo_viewable())
    except tk.TclError:
        return False


def install(gui):
    W, root_place = gui.ControllerWindow, gui.ControllerWindow._place_popup_within_root_bounds
    used = {"base": None, "at": {}}

    # ---- list buttons and fields: exactly as high as the buttons beside them
    def level(w):
        kids = w.winfo_children()
        for k in kids:
            if k.winfo_class() in ("TCombobox", "Entry"):
                m, high = k, 0
                while not high and m.master is not None and m.master is not w.winfo_toplevel():
                    m = m.master
                    high = beside(m, 0)
                k._level = high
                k._measure()
            level(k)

    def beside(w, depth):
        """Height of the first button in w, with its outline"""
        for k in w.winfo_children():
            if not k.winfo_manager():
                continue                        # not in use now
            if k.winfo_class() == "Button" and not getattr(k, "_role", None) and k.cget("text"):
                m = k.master
                alone = len(m.winfo_children()) == 1 and m.winfo_reqheight() - k.winfo_reqheight() <= 12
                return m.winfo_reqheight() if alone else k.winfo_reqheight()
            high = beside(k, depth + 1) if depth < 3 else 0
            if high:
                return high
        return 0

    # ---- rows: room for the larger choice
    def rows(win):
        pad = int(5 * gui.scaling_factor)
        win.root.update_idletasks()         # sizes for the current scaling
        level(win.root)
        win.root.update_idletasks()
        try:
            if hasattr(win, "djg_dominant_combo"):
                wide = max(w.winfo_reqwidth() for w in (win.djg_dominant_switch, win.djg_dominant_combo)) + 2 * pad
                win.djg_frame.grid_columnconfigure(4, minsize=wide)
            if hasattr(win, "cemuhook_sens_scale"):
                high = max(w.winfo_reqheight() for w in (win.passthrough_mode_switch, win.cemuhook_sens_scale)) + pad
                win.comp_frame.grid_rowconfigure(1, minsize=high)
            if hasattr(win, "stick_scale"):
                high = win.stick_scale.winfo_reqheight() + 2 * pad
                win.gyro_frame.grid_rowconfigure(3, minsize=high)
            for name in ("gc_click_map_frame", "gyro_gc_click_map_frame"):
                f = getattr(win, name, None)
                if f is not None:
                    s = f.__dict__.get("_stay_strut")
                    if s is None:
                        s = f._stay_strut = tk.Frame(f.master, bg=f.master.cget("bg"), width=1)
                        s.pack(side=tk.RIGHT)
                    s.config(width=1, height=f.winfo_reqheight())
        except (tk.TclError, AttributeError):
            log.exception("rows")

    def after(name, fn):
        f = getattr(W, name)

        def g(self, *a, **k):
            r = f(self, *a, **k)
            fn(self)
            return r
        g.__name__ = name
        setattr(W, name, g)

    def rescaled(win):
        # gui.py makes these buttons anew on the next Driver or Emu Mode change, a pixel or two taller than resized ones
        for name in ("sim_mode_switch", "rumble_mode_switch"):
            s = getattr(win, name, None)
            if s is not None and s.buttons:
                s.update_options(s.labels, s.values, s.values[s.current_index], [int(b.cget("width")) for b, _ in s.buttons])
        win.refresh_profile_switching_combo_trigger_ui()        # made anew by the next change of Profile
        rows(win)
    after("_rescale_widget_tree", rescaled)

    # ---- buttons: as wide as their longest text
    def texts(win):
        for name, keep in (("startup_btn", ("Run At Startup: ON", "Run At Startup: OFF")),
                           ("minimized_btn", ("Start Minimized: ON", "Start Minimized: OFF")),
                           ("power_saving_btn", ("Power Saving: Off", "Power Saving: Auto", "Power Saving: Full")),
                           ("usbip_btn", [t.format("USBIP") for t in DRIVER] + ["Restart Required"])):
            b = getattr(win, name, None)
            if b is not None:
                b._keep = tuple(keep)
                b._measure()
        driver(win)

    def driver(win):
        b = getattr(win, "driver_btn", None)
        if b:
            vigem = getattr(gui.CONFIG, "driver_type", "WinUHid") == "ViGEmBus"
            b._keep = tuple(t.format("ViGEmBus") for t in DRIVER) if vigem else tuple(t.format("WinUHid") for t in DRIVER[::2])
            b._measure()

    after("update_driver_button", driver)

    def built(win):
        rows(win)
        texts(win)
        used["win"] = win
    after("init_interface", built)

    # ---- floating panels: placed around the control last used
    def note(w):
        """Remember where the control and the panels it belongs to are, measured from the button in the window that opened them"""
        used.update(base=None, at={})
        win = used.get("win")
        p = _panel(win, w) if win is not None else None
        if p is None:
            return
        chain, x = [], w
        while p is not None and len(chain) < 6:
            chain.append((p, x))
            x = p._stay_anchor
            if not _here(x):
                return
            p = _panel(win, x)
        bx, by = x.winfo_rootx(), x.winfo_rooty()
        used["base"] = x
        for i, (p, c) in enumerate(chain):
            # a panel under the one in use that had to make way at the window's edge goes back when there is room again
            ox, oy = p.__dict__.get("_stay_off", (0, 0)) if i else (0, 0)
            at = used["at"][p] = []
            if c.winfo_manager() == "place" or isinstance(c, gui.BackButtonSelector):
                c = c.master        # its cell: the control is drawn smaller in it once chosen, or other buttons join it
            while c is not None and c is not p.master:
                at.append((c, c.winfo_rootx() - bx + ox, c.winfo_rooty() - by + oy))
                c = c.master

    invoke = tk.Button.invoke

    def invoke_(self):
        try:
            note(self)
        except tk.TclError:
            pass
        return invoke(self)
    tk.Button.invoke = invoke_

    def _place_popup_within_root_bounds(self, popup, anchor_widget, *a, **k):
        root_place(self, popup, anchor_widget, *a, **k)
        popup._stay_anchor = anchor_widget
        base, at = used["base"], used["at"].get(popup)
        if not at or not _here(base):
            return
        self.root.update_idletasks()
        bx, by = base.winfo_rootx(), base.winfo_rooty()
        c, x, y = next(((c, x, y) for c, x, y in at if _here(c)), (None, 0, 0))
        if c is None:
            return
        px, py, r = popup.winfo_rootx(), popup.winfo_rooty(), self.root
        nx, ny = px + bx + x - c.winfo_rootx(), py + by + y - c.winfo_rooty()
        left, top, wx, wy = r.winfo_rootx(), r.winfo_rooty(), nx, ny
        nx = max(left, min(nx, left + r.winfo_width() - popup.winfo_width()))
        ny = max(top, min(ny, top + r.winfo_height() - popup.winfo_height()))
        popup._stay_off = wx - nx, wy - ny
        to = anchor_widget if _here(anchor_widget) else r
        popup.place(in_=to, relx=0, rely=0, x=nx - to.winfo_rootx(), y=ny - to.winfo_rooty(), anchor=tk.NW)
        r.update_idletasks()
        ex, ey = nx - popup.winfo_rootx(), ny - popup.winfo_rooty()
        if ex or ey:            # a border of the widget it is placed in
            popup.place(x=nx - to.winfo_rootx() + ex, y=ny - to.winfo_rooty() + ey)
        popup.lift()
    W._place_popup_within_root_bounds = _place_popup_within_root_bounds
