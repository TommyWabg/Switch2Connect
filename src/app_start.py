"""Start Switch 2 Connect with the Qt interface.

gui.py hands over to run() before it loads tkinter. The application itself is the unchanged gui.py; the modules
in src/modern_ui draw it and replace the parts that were redesigned. "--old-ui" starts the original Tk interface.
"""
import ctypes
import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MODULES = os.path.join(HERE, "modern_ui")


def wanted(argv):
    """children (Ko-fi window, DualSense server) and --old-ui use gui.py directly"""
    return not {"--show-kofi", "--dualsense-server", "--old-ui"} & set(argv)


def find_qt():
    """From source, PySide6 may be only in the project's own .venv while python is the general one."""
    import importlib.util
    if importlib.util.find_spec("PySide6") is None and not getattr(sys, "frozen", False):
        site = os.path.join(os.path.dirname(HERE), ".venv", "Lib", "site-packages")
        if os.path.isdir(os.path.join(site, "PySide6")):
            sys.path.append(site)


def theme_path(config):
    """Where versions before the theme moved into config.yaml kept it: beside config.yaml"""
    return os.path.join(os.path.dirname(os.path.abspath(config.config_file_path)), "ui_theme.txt")


def read_theme(config):
    """("light" or "dark" or None, whether it still comes from ui_theme.txt)"""
    import yaml
    try:
        with open(config.config_file_path, encoding="utf-8") as f:
            value = (yaml.load(f, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}).get("ui_theme")
    except Exception:
        value = None
    if value in ("light", "dark"):
        return value, False
    try:
        with open(theme_path(config)) as f:
            old = f.read().strip()
        return (old if old in ("light", "dark") else None), True
    except OSError:
        return None, False


def save_theme(gui, value, moved=False):
    """Write ui_theme into config.yaml beside everything else, the way config.py writes: under its lock, merged with
    the file, atomically, on a thread that closing waits for. config.py keeps keys it does not know, so the old
    interface keeps the choice too. moved: remove ui_theme.txt once the choice is in config.yaml."""
    import config
    cfg = gui.CONFIG
    opener = getattr(config, "open", open)  # ui_first makes the write atomic (write beside, then replace)

    def write():
        with cfg._save_lock:
            try:
                data = {}
                if os.path.exists(cfg.config_file_path):
                    with opener(cfg.config_file_path, "r", encoding="utf-8") as f:
                        data = config.yaml.load(f, Loader=config._YamlLoader) or {}
                data["ui_theme"] = value
                with opener(cfg.config_file_path, "w", encoding="utf-8") as f:
                    config.yaml.dump(data, f, Dumper=config._YamlDumper, default_flow_style=False)
            except Exception:
                logging.getLogger(__name__).exception("the theme could not be saved")
                return
        if moved:
            try:
                os.remove(theme_path(cfg))
            except OSError:
                pass
    config.threading.Thread(target=write, name="theme-saver", daemon=True).start()


def build(prepare=None):
    """Load gui.py with every part of the new interface. prepare(gui) runs before the parts are installed (tests)."""
    if MODULES not in sys.path:
        sys.path.insert(0, MODULES)
    find_qt()
    import tkqt
    tkqt.install("switch2")
    import gui
    if prepare:
        prepare(gui)
    from tkqt import switch2
    theme, moved = read_theme(gui.CONFIG)
    if theme == "light":
        switch2.set_theme(True)              # before the first window is drawn
    switch2.theme_saver = lambda value: save_theme(gui, value)
    switch2.install_app(gui)
    import ui_first
    import stick_nav
    import drag_number
    import stay
    import dialogs
    import notices
    import menus
    import min_height
    import stick_cal
    import battery
    import bridge_start
    for part in (ui_first, stick_nav, drag_number, stay, dialogs, notices, menus, min_height, stick_cal,
                 battery, bridge_start):            # the last one asks the ESP32-S3 while the window is being built
        part.install(gui)
    if moved and theme:
        save_theme(gui, theme, moved=True)   # once: the choice of an earlier version moves into config.yaml
    return gui


def diagnostics(gui, win):
    """only in the _log build: standstills of the interface and battery readings"""
    from mag_tester import mag_tester_build_enabled
    if not mag_tester_build_enabled():
        return
    import battery
    import ui_first
    folder = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Switch 2 Connect")
    os.makedirs(folder, exist_ok=True)
    battery.keep_log(os.path.join(folder, "battery.log"))
    ui_first.watch(win.root)


TIDY_FIRST, TIDY_EVERY = 5000, 600000     # ms


def tidy_memory(root):
    """Python's full garbage collection walks every object the interface holds, some 25 ms here, on whichever thread
    happens to allocate: during a settings write that was the interface standing still. Objects that exist after a
    tidy-up are set aside (gc.freeze), so the automatic collections in between only look at new ones and take a few ms.
    Every 10 minutes they are looked at again, so garbage among them is still freed."""
    import gc
    if not hasattr(gc, "_whole"):
        whole = gc.collect

        def collect(generation=2):
            """An explicit collection (the driver and controller code asks for one to release devices) still
            looks at everything, as before."""
            gc.unfreeze()
            try:
                return whole(generation)
            finally:
                gc.freeze()
        gc._whole, gc.collect = whole, collect
    gc.collect()
    root.after(TIDY_EVERY, tidy_memory, root)


def run(prepare=None):
    try:
        gui = build(prepare)
        gui.disable_power_throttling()
        win = gui.ControllerWindow()
        win.init_interface()
        diagnostics(gui, win)
        win.root.after(TIDY_FIRST, tidy_memory, win.root)
    except Exception as e:
        # A window program has no console: without this the application would simply not appear.
        logging.getLogger(__name__).exception("the interface could not be started")
        ctypes.windll.user32.MessageBoxW(
            None, f"The interface could not be started.\n\n{type(e).__name__}: {e}\n\n"
                  "Start the program with --old-ui to use the original interface.", "Switch 2 Connect", 0x10)
        raise SystemExit(1)
    win.start()
