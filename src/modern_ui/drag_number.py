"""Number fields: hold the mouse button and move up or down to change the value; a click still places the caret for typing.
A value goes the same way as one set with the stick, so range and display are those of gui.py. A mouse drag on a number
field or a slider is written once, when the button is released."""
import tkinter as tk

START = 4            # pixels before a press becomes a drag
PIXELS = 10          # pixels for one step close to where the drag began
NEAR = 10            # so many single steps; farther away the value moves faster and faster

CURSOR = "sb_v_double_arrow"


def steps(d):
    """Steps for a distance in pixels: the same distance always gives the same value, so moving back undoes it."""
    n = abs(d) / PIXELS
    n = int(n + max(0, n - NEAR) ** 2 / NEAR)
    return n if d > 0 else -n


def install(gui):
    W = gui.ControllerWindow
    init = W.init_interface

    def numeric(win, e):
        return (hasattr(e, "num_integer") or getattr(e, "is_time_entry", False)
                or e is getattr(win, "rumble_delay_entry", None))

    def value(e):
        try:
            return float(e.get().strip() or 0)
        except ValueError:
            return None

    def put(win, e, new):
        low, high = getattr(e, "num_min", 0), getattr(e, "num_max", None)
        new = max(new, float(low)) if low is not None else new
        new = min(new, float(high)) if high is not None else new
        d = new - (value(e) or 0.0)
        if abs(d) < 1e-9:
            return
        had, old = "num_step" in e.__dict__, e.__dict__.get("num_step")
        e.num_step = abs(d)
        try:
            win._nav_adjust_numeric_entry(e, d > 0)
        finally:
            if had:
                e.num_step = old
            else:
                del e.num_step

    held = {"on": False}

    def hold(on):
        """While the mouse button is down on a slider or a dragged number field, the changes are kept in memory and
        written once when it is released (Tommy's choice), as gui.py does for a held stick."""
        if on != held["on"]:
            held["on"] = on
            gui.CONFIG.suppress_saves(on)

    def prepare(win, e):
        drag = {}

        def down(ev):
            hold(False)                                  # a release that never came: write what is waiting
            drag.clear()
            v = value(e)
            if str(e.cget("state")) == "normal" and v is not None:
                drag.update(x=ev.x_root, y=ev.y_root, v=v, on=None)

        def move(ev):
            if not drag:
                return None
            dx, dy = ev.x_root - drag["x"], drag["y"] - ev.y_root
            if drag["on"] is None:
                if max(abs(dx), abs(dy)) < START:
                    return "break"
                drag["on"] = abs(dy) >= abs(dx)          # sideways still marks text
                e.selection_clear()
                if drag["on"]:
                    hold(True)
            if not drag["on"]:
                return None
            put(win, e, drag["v"] + steps(dy))
            return "break"

        def up(ev):
            if drag.get("on"):
                e.icursor(tk.END)
            drag.clear()
            hold(False)
        e.bind("<ButtonPress-1>", down, add="+")
        e.bind("<B1-Motion>", move, add="+")
        e.bind("<ButtonRelease-1>", up, add="+")

    def init_interface(self, *a, **k):
        r = init(self, *a, **k)

        def enter(ev):
            e = ev.widget
            if isinstance(e, tk.Entry) and numeric(self, e):
                if not getattr(e, "_drags", False):
                    e._drags = True
                    prepare(self, e)
                e.configure(cursor=CURSOR if str(e.cget("state")) == "normal" else "")
        self.root.bind_class("Entry", "<Enter>", enter, add="+")
        # sliders: a click sets the value at once, a drag follows the pointer; one write when the button comes up
        self.root.bind_class("Scale", "<Button-1>", lambda ev: hold(True), add="+")
        self.root.bind_class("Scale", "<ButtonRelease-1>", lambda ev: hold(False), add="+")
        return r
    W.init_interface = init_interface

    def on_rumble_delay_changed(self, event=None):
        """As in gui.py, which also makes a new, never shown field on every change; a drag would make hundreds."""
        s = self.rumble_delay_entry.get().strip()
        gui.CONFIG.rumble_delay_ms = int(s) if s.isdigit() else 0
        gui.CONFIG.save_config()
    W.on_rumble_delay_changed = on_rumble_delay_changed
