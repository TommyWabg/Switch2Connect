"""The main window is exactly as high as its tallest page needs at UI Scaling 1.0.

gui.py multiplies the fixed BASE_WINDOW_HEIGHT by the screen ratio for the size and the minimum size. Here that number is
measured from the real layout each time gui.py measures the width, so it follows changes of buttons, fields and gaps.
As in gui.py, UI Scaling itself does not change the height: a larger scale scrolls."""
import logging
import tkinter as tk

log = logging.getLogger("min_height")
OPENED_LARGER = 1296                # used until UI Scaling 1.0 is measured: rows do not shrink evenly, so it cannot be worked
                                    # out from a larger scale. bench/act_minheight.py PART=start tells when it is out of date


def _pady(w):
    """Space above and below a packed widget, together"""
    v = w.pack_info().get("pady", 0)
    v = v if isinstance(v, (tuple, list)) else w.tk.splitlist(v)
    v = [int(float(str(x))) for x in v]
    return sum(v) if len(v) == 2 else 2 * v[0]


def install(gui):
    W = gui.ControllerWindow
    gui.BASE_WINDOW_HEIGHT = OPENED_LARGER

    def top():
        """Height of the controller slots, as PlayerInfoBlock and update() in gui.py build them"""
        return gui.controller_frame_size + int(8 * gui.scaling_factor) + gui.battery_height + 2 * 10 + 2 * 5

    def level(win):
        """The pairing hint takes as much room as the slots: nothing below moves when a controller connects"""
        m = win.main_frame
        if m is None or win.players_info is not None:
            return
        # worked out from the parts, without a layout in between: a lower page would cut back the scroll position
        kids = m.winfo_children()
        for k in kids:
            if k.winfo_class() == "Label" and k.cget("image"):
                rest = sum(w.winfo_reqheight() + _pady(w) for w in kids if w is not k)
                k.pack_configure(pady=(10, max(10, top() - rest - k.winfo_reqheight() - 10)))

    def need(win):
        win.root.update_idletasks()
        pad = 2 * int(5 * gui.scaling_factor)
        tabs = win.tab_content_frame
        gyro = [win.gyro_frame, win.djg_frame, win.comp_frame]          # DJG counts also while Emu Mode hides it
        page = max(win.controller_mapping_frame.winfo_reqheight(), win.in_app_gyro_mode_mapping_frame.winfo_reqheight(),
                   sum(f.winfo_reqheight() + pad for f in gyro))
        page += 2 * win.root.winfo_pixels(tabs.cget("pady"))
        middle = win.scroll_content_frame.winfo_reqheight() - tabs.winfo_reqheight() + page
        return (2 * win.root.winfo_pixels(win.root.cget("pady")) + win.header_frame.winfo_reqheight() + _pady(win.header_frame)
                + max(top(), win.main_frame.winfo_reqheight()) + _pady(win.main_frame)
                + middle + win.ui_scale_footer.winfo_reqheight())

    measure = W._measure_required_client_width

    def _measure_required_client_width(self):
        try:
            scale = gui._normalized_user_ui_scale()
            if scale == 1:
                self._sync_ui_scale_footer_height()
                level(self)
                gui.BASE_WINDOW_HEIGHT = (need(self) + .5) / gui.window_resolution_ratio
        except (AttributeError, tk.TclError, TypeError, ValueError, IndexError):
            log.exception("height")
        return measure(self)
    W._measure_required_client_width = _measure_required_client_width

    def after(name):
        f = getattr(W, name)

        def g(self, *a, **k):
            r = f(self, *a, **k)
            try:
                level(self)
            except tk.TclError:
                log.exception("level")
            return r
        g.__name__ = name
        setattr(W, name, g)
    after("update")
    after("_refresh_resolution_scaled_images")
