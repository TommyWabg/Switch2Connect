"""Show the change first, do the slow work afterwards.

The copied gui.py runs these steps of a Profile / Driver / Emu Mode switch on the interface thread:
driver checks (pnputil), creating virtual devices and the virtual keyboard, a fixed 0.5 s wait,
stopping the Cemuhook server, and one full settings-file rewrite per changed value.
install(gui) keeps the same steps and order, but runs them on one worker thread after the
interface is up to date. gui.py itself stays unmodified.
"""
import ctypes
import gc
import logging
import os
import pickle
import sys
import threading
import time

log = logging.getLogger("ui_first")
SIM = {"ViGEmBus": ["Xbox360", "PS4"], "USBIP": ["Switch1", "Switch2", "PS5"]}
OPTIONS = lambda driver: SIM.get(driver, ["Xbox One", "PS4", "PS5"])


class fine_timer:
    """1 ms Windows timer while background work runs; otherwise the interface waits up to 15 ms per turn."""
    def __enter__(self):
        ctypes.windll.winmm.timeBeginPeriod(1)

    def __exit__(self, *a):
        ctypes.windll.winmm.timeEndPeriod(1)


class Worker:
    """One thread; a job asked for again before it started runs once, with the newest function."""

    def __init__(self, name):
        self.cv = threading.Condition()
        self.jobs = {}
        self.busy = False
        threading.Thread(target=self._run, name=name, daemon=True).start()

    def post(self, key, fn):
        with self.cv:
            self.jobs[key] = fn
            self.cv.notify_all()

    def has(self, key):
        return key in self.jobs

    def _run(self):
        while True:
            with self.cv:
                while not self.jobs:
                    self.cv.wait()
                key = next(iter(self.jobs))
                fn = self.jobs.pop(key)
                self.busy = True
            try:
                with fine_timer():
                    fn()
            except Exception:
                log.exception("background job %s failed", key)
            with self.cv:
                self.busy = False
                self.cv.notify_all()

    def idle(self, timeout=None):
        with self.cv:
            return self.cv.wait_for(lambda: not self.jobs and not self.busy, timeout)


# ------------------------------------------------------------------ settings file
class FastYaml:
    """yaml as config.py sees it: a save merges with the file on disk, and need not parse that file
    again while it is still the one written last. Shared entries stay shared (pickle keeps them)."""

    def __init__(self, real):
        self._y, self._file, self._blob = real, None, b""
        self._parse = real.load
        self._lock = threading.RLock()

    def __getattr__(self, k):
        return getattr(self._y, k)

    @staticmethod
    def _id(f):
        st = os.fstat(f.fileno())
        return os.path.normcase(os.path.abspath(f.name)).removesuffix(NEW), st.st_mtime_ns, st.st_size

    def _python(self, kw, name):
        """Off the interface thread, the pure Python parts of yaml in place of libyaml: the C ones hold the GIL for
        their whole run (some 40 ms for this file), so the interface would stand still that long at every write.
        Python code gives the GIL back every few milliseconds. Same classes otherwise, so the same text."""
        if threading.current_thread() is not threading.main_thread():
            c = kw.get(name)
            alt = {"CDumper": "Dumper", "CSafeLoader": "SafeLoader", "CLoader": "Loader"}.get(getattr(c, "__name__", ""))
            if alt:
                kw = dict(kw, **{name: getattr(self._y, alt)})
        return kw

    def load(self, f, *a, **k):
        try:
            with self._lock:
                if self._file is not None and self._file == self._id(f):
                    return pickle.loads(self._blob)
        except (AttributeError, OSError):
            pass
        return self._parse(f, *a, **self._python(k, "Loader"))

    def dump(self, data, f=None, **kw):
        r = self._y.dump(data, f, **self._python(kw, "Dumper"))
        if f is not None:
            try:
                f.flush()
                with self._lock:
                    self._file, self._blob = self._id(f), pickle.dumps(data)
            except Exception:                # only the shortcut for the next load is lost, never the write itself
                self._file = None
        return r


NEW = ".new"


class _Swap:
    """The settings are written beside the old file and take its place only when complete, so closing
    or a crash in the middle never leaves half a file."""

    def __init__(self, path, **kw):
        self.path, self.kw = path, kw

    def __enter__(self):
        self.f = open(self.path + NEW, "w", **self.kw)
        return self.f

    def __exit__(self, kind, *a):
        try:
            if kind is None:
                self.f.flush()
                os.fsync(self.f.fileno())
        finally:
            self.f.close()
        if kind is not None:
            os.remove(self.path + NEW)
            return
        for i in range(40):
            try:
                return os.replace(self.path + NEW, self.path)
            except PermissionError:          # someone is reading the old file at this moment
                time.sleep(.025)
        with open(self.path + NEW, "rb") as f:      # held open for a second: write into it, as the original does
            data = f.read()
        with open(self.path, "wb") as f:
            f.write(data)
        os.remove(self.path + NEW)


class Saver:
    """Writes the settings at once, as the original does, but on one writer thread and without a backlog.

    config.py takes its snapshot on the calling thread and hands the write to a new thread every time. While one write
    is on disk, a second one is kept, and a newer one replaces it: each snapshot holds every setting, so the newest one
    says everything the older ones did. A change is therefore on disk at most one write (some 0.1 s) after it is made,
    while a mouse drag no longer starts dozens of writes that take turns with the interface. Writes are atomic, and
    closing, import and export wait for them (flush)."""

    def __init__(self, config_module, cfg):
        self.cfg = cfg
        self.cv = threading.Condition()
        self.next = None                     # the newest write that has not begun
        self.writing = self.direct = False
        self.others = 0                      # other writes on their own thread (the theme)
        self.wall = 0.0                      # when the waiting write was asked for
        me, th = self, threading

        class Inline:
            """Takes the place of threading.Thread in config.py."""
            def __init__(self, target=None, **kw):
                self.t, self.kw = target, kw

            def start(self):
                if th.current_thread() is me.thread or getattr(me.local, "inline", False):
                    self.t()
                elif getattr(self.t, "__name__", "") == "_async_write":
                    with me.cv:
                        me.next, me.wall = self.t, time.time()
                        me.cv.notify_all()
                else:
                    with me.cv:
                        me.others += 1
                    th.Thread(target=self.counted, **self.kw).start()

            def counted(self):
                try:
                    self.t()
                finally:
                    with me.cv:
                        me.others -= 1
                        me.cv.notify_all()

        class Threading:
            Thread = Inline

            def __getattr__(self, k):
                return getattr(th, k)
        config_module.threading = Threading()
        config_module.yaml = FastYaml(config_module.yaml)

        def open_(file, mode="r", *a, **k):
            if mode == "w" and not a and file == cfg.config_file_path:
                return _Swap(file, **k)
            return open(file, mode, *a, **k)
        config_module.open = open_
        self.local = th.local()
        self.thread = th.Thread(target=self._run, name="settings-saver", daemon=True)
        self.thread.start()
        load = type(cfg).load_config

        def load_config(c, *a, **k):
            if c is me.cfg:
                me.before_load()
            return load(c, *a, **k)
        type(cfg).load_config = load_config

    def _run(self):
        while True:
            with self.cv:
                while self.next is None:
                    self.cv.wait()
                write, self.next, self.writing = self.next, None, True
            try:
                with fine_timer():
                    write()
            except Exception:
                log.exception("saving the settings failed")
            with self.cv:
                self.writing = False
                self.cv.notify_all()

    def flush(self, timeout=5):
        """Return when every write asked for so far is on disk."""
        with self.cv:
            return self.cv.wait_for(lambda: self.next is None and not self.writing and not self.others, timeout)

    def before_load(self):
        try:
            newer = os.path.getmtime(self.cfg.config_file_path) > self.wall if self.next is not None else False
        except OSError:
            newer = False
        if newer:                       # somebody replaced the file (import): do not write over it
            with self.cv:
                self.next = None
        self.flush()


# ------------------------------------------------------------------ driver state for labels
FIRST_ANSWER = 1.0   # seconds the window waits for a driver state it does not know yet
RECHECK = 30.0       # seconds; installing or removing a driver in the application drops the state at once


def _status_views(gui, work, refresh):
    """Labels use the last known driver state at once; a check in the background corrects them."""
    known, seen = {}, {}
    ui = threading.current_thread()
    import driver_install_helper as helper
    unknown = dict(winuhid=helper.WinUHidStatus, vigembus=helper.ViGEmBusStatus, usbip=helper.USBIPStatus,
                   hidhide=helper.HidHideStatus)

    def first(key, fn):
        """The first answer for a label. Windows can take very long to list its drivers: after a second the
        label shows an undetermined state, and is corrected when the answer comes."""
        done, late, box = threading.Event(), [], []

        def ask():
            try:
                box.append(fn(use_cache=True))
                known[key] = box[0]
            except Exception:
                log.exception("driver state of %s", key)
            done.set()
            if late:
                refresh()
        threading.Thread(target=ask, name="driver-label " + key, daemon=True).start()
        done.wait(FIRST_ANSWER)
        if box:
            return box[0]
        late.append(True)
        if done.is_set():                   # it came at this very moment
            refresh()
        log.warning("the driver state of %s takes long; the window does not wait for it", key)
        known.setdefault(key, unknown[key](state="unknown"))
        return known[key]

    def wrap(key, fn):
        def status(*a, use_cache=False, **k):
            if a or k or not use_cache:
                r = fn(*a, use_cache=use_cache, **k)
                if not a and not k:
                    known[key] = r
                return r
            if threading.current_thread() is not ui:
                r = known[key] = fn(use_cache=True)
                return r
            if key not in known:
                return first(key, fn)

            def check():
                time.sleep(.4)              # let the switch and its animation finish first
                old, new = known.get(key), fn(use_cache=True)
                known[key] = new
                if old is None or getattr(old, "state", None) != getattr(new, "state", None):
                    refresh()
            if time.monotonic() - seen.get(key, -99) > RECHECK and not work.has("status " + key):
                seen[key] = time.monotonic()
                work.post("status " + key, check)
            return known[key]
        status.__name__ = fn.__name__
        return status
    names = dict(winuhid="get_winuhid_status", vigembus="get_vigembus_status", usbip="get_usbip_status",
                 hidhide="get_hidhide_status")
    for key, name in names.items():
        setattr(gui, name, wrap(key, getattr(gui, name)))
    drop = gui.invalidate_driver_status_cache

    def invalidate(key=None):
        for d in (known, seen):
            d.clear() if key is None else d.pop(key, None)
        return drop(key)
    gui.invalidate_driver_status_cache = invalidate

    def warm():
        for key, name in names.items():
            if key not in known:
                getattr(gui, name)(use_cache=True)
    return warm


# ------------------------------------------------------------------ keyboard backend
class Keyboard:
    """keyboard_output as gui.py sees it: asking for the mode never waits for a device being created."""

    def __init__(self, mod):
        self.__dict__.update(_m=mod, _seen={}, _mode=mod.STANDARD, _pending=False)

    def __getattr__(self, k):
        return getattr(self._m, k)

    def _note(self, wanted):
        self.__dict__["_mode"] = m = self._m.effective_mode()
        if wanted:
            self._seen[wanted] = m
        return m

    def _wanted(self):
        from config import CONFIG
        return getattr(CONFIG, "keyboard_output_mode", None)

    def initialize(self):
        w = self._wanted()
        r = self._m.initialize()
        self._note(w)
        return r

    def effective_mode(self):
        if self._pending:
            return self.expected()
        lock = self._m.MANAGER._lock
        if lock.acquire(blocking=False):
            try:
                return self._note(None)
            finally:
                lock.release()
        return self._mode

    def expected(self):
        """What the keyboard will be for the present Profile, as far as known."""
        w = self._wanted()
        return self._seen.get(w, w if w in (self._m.STANDARD, self._m.RAW_INPUT) else self._mode)


# ------------------------------------------------------------------ waiting without standing still
class Aside:
    """Slow calls made by the interface thread run on a thread of their own. The caller still gets the result
    in the same place, but meanwhile the window keeps painting and answering."""

    def __init__(self):
        self.ui, self.win, self.depth, self.waiting = threading.current_thread(), None, 0, []

    def __call__(self, fn):
        def f(*a, **k):
            w = self.win
            if threading.current_thread() is not self.ui or w is None or getattr(w, "is_quitting", False):
                return fn(*a, **k)
            box, done = [], threading.Event()

            def job():
                try:
                    with fine_timer():
                        box.append((fn(*a, **k), None))
                except BaseException as e:
                    box.append((None, e))
                done.set()
            threading.Thread(target=job, name="aside " + getattr(fn, "__name__", "?"), daemon=True).start()
            if not done.wait(.006):
                self.pump(done)
            r, e = box[0]
            if e is not None:
                raise e
            return r
        f.__name__ = getattr(fn, "__name__", "aside")
        f.aside = True
        return f

    def pump(self, done):
        root = self.win.root
        v = self.win._aside_done = getattr(self.win, "_aside_done", None) or __import__("tkinter").IntVar(root)
        self.depth += 1
        try:
            while not done.is_set():
                if not root.winfo_exists():     # while closing it goes on: the end of the program arrives here
                    done.wait()
                    break
                root.after(4, lambda: v.set(v.get() + 1))
                root.wait_variable(v)
        finally:
            self.depth -= 1
            if not self.depth and self.waiting:
                todo, self.waiting = self.waiting, []
                for fn in todo:
                    root.after(0, fn)

    def put_off(self, fn):
        """Profile, driver and Emu Mode changes wait until a running check is over: it belongs to the present Profile."""
        def g(*a, **k):
            if self.depth and threading.current_thread() is self.ui:
                self.waiting.append(lambda: g(*a, **k))
                return False
            return fn(*a, **k)
        g.__name__ = fn.__name__
        return g


def _uncached_only(aside, f):
    """A label asks for the known state and gets it at once; only a real check goes to another thread."""
    g = aside(f)

    def status(*a, **k):
        return f(*a, **k) if k.get("use_cache") else g(*a, **k)
    status.__name__ = f.__name__
    return status


def watch(root, limit=.12):
    """Write to the log where the interface thread was whenever it did not answer for longer than limit."""
    beat, ui = [time.perf_counter()], threading.get_ident()

    def tick():
        beat[0] = time.perf_counter()
        root.after(50, tick)

    def look():
        import traceback
        while True:
            time.sleep(.04)
            t = beat[0]
            if time.perf_counter() - t < limit + .05:
                continue
            f = sys._current_frames().get(ui)
            where = " < ".join(f"{s.name}:{s.lineno}" for s in reversed(traceback.extract_stack(f)[-9:])) if f else "?"
            while beat[0] == t:
                time.sleep(.01)
            log.warning("interface stood still for %d ms at %s", (time.perf_counter() - t) * 1000, where)
    tick()
    threading.Thread(target=look, name="ui-watch", daemon=True).start()


def paint_now(w):
    """Put on screen what has changed so far."""
    w.update_idletasks()
    q = getattr(w.winfo_toplevel(), "_win", None)
    if q is not None:
        q.repaint()


# ------------------------------------------------------------------ the switches
def _slot_pictures(gui):
    """The pictures of the player slots are read and resized once, not for each slot at every rebuild.

    gui.py does that in PlayerInfoBlock.load_pictures. The same code runs here with its own set of names, so
    any thread can do the slow part; only turning the result into pictures of the interface stays on the UI thread.
    Returns prepare(): does the slow part ahead of time.
    """
    import types
    B, find = gui.PlayerInfoBlock, gui.get_resource
    load, raw, ready, lock = B.load_pictures, {}, {}, threading.Lock()

    def key():
        return gui.scaling_factor, gui.player_led_width, gui.player_led_height

    def read(k):
        with lock:
            if k not in raw:
                path = [None]

                def get_resource(p):
                    path[0] = p
                    return find(p)
                names = {**vars(gui), "get_resource": get_resource, "tk": None,
                         "ImageTk": types.SimpleNamespace(PhotoImage=lambda im: (path[0], im.convert("RGBA")))}
                names["scaling_factor"], names["player_led_width"], names["player_led_height"] = k
                out = types.SimpleNamespace()
                types.FunctionType(load.__code__, names, load.__name__, load.__defaults__, load.__closure__)(out)
                raw.clear()
                raw[k] = vars(out)
            return raw[k]

    def photo(v):
        if isinstance(v, dict):
            return {n: photo(x) for n, x in v.items()}
        if v is None:
            return None
        gui.get_resource(v[0])               # tells the Switch 2 look which picture comes next
        return gui.ImageTk.PhotoImage(v[1])

    def load_pictures(self):
        k = key()
        try:
            if k not in ready:
                made = {n: photo(v) for n, v in read(k).items()}
                ready.clear()
                ready[k] = made
            vars(self).update({n: dict(v) if isinstance(v, dict) else v for n, v in ready[k].items()})
        except Exception:
            log.warning("slot pictures: using the original way", exc_info=True)
            load(self)
    B.load_pictures = load_pictures
    return lambda: read(key())


def install(gui):
    import config
    import cemuhook_udp
    CONFIG, W = gui.CONFIG, gui.ControllerWindow
    ui = threading.current_thread()
    # Every drawing call hands the interpreter lock over; with the usual 5 ms turns a busy
    # background thread would add 5 ms to each of them. Not below 1 ms: Windows rounds that to
    # zero, waiting threads then spin and the process cannot end. power_saving.py uses 1 ms too.
    sys.setswitchinterval(.001)
    slow = Worker("driver-state")           # checks for the labels of the driver buttons
    work = Worker("after-ui")               # quick follow-up work: labels, keyboard, Cemuhook
    device = Worker("virtual-devices")      # creating and removing virtual controllers
    saver = Saver(config, CONFIG)
    kb = gui.keyboard_output = Keyboard(gui.keyboard_output)
    app = {}

    def later(fn):
        w = app.get("win")
        if w is not None and not getattr(w, "is_quitting", False):
            try:
                w.root.after(0, fn)
            except Exception:
                log.debug("window is gone", exc_info=True)

    def labels():
        def f():
            w = app["win"]
            for n in ("update_driver_button", "update_usbip_button", "refresh_profile_switching_combo_trigger_ui"):
                getattr(w, n)()
        later(f)
    warm = _status_views(gui, slow, labels)
    aside = Aside()
    import hidhide
    for m, names in ((gui, ("get_winuhid_status", "get_vigembus_status", "get_usbip_status", "get_hidhide_status",
                            "verify_winuhid_runtime", "verify_vigembus_runtime", "hidhide_service_state")),
                     (hidhide, ("is_active", "set_active", "service_state")),
                     (W, ("_hide_detected_pro2_with_hidhide", "_unhide_detected_pro2_with_hidhide"))):
        for n in names:
            f = getattr(m, n)
            setattr(m, n, _uncached_only(aside, f) if m is gui and n.startswith("get_") else aside(f))
    # the mouse output asks the driver helper itself; on this thread it gets the last known state like the labels
    import driver_install_helper as helper
    usable_now = helper.is_winuhid_usable
    check_now = aside(usable_now)

    def is_winuhid_usable(use_cache=True):
        if threading.current_thread() is not ui:
            return usable_now(use_cache=use_cache)
        return bool(gui.get_winuhid_status(use_cache=True).installed) if use_cache else check_now(use_cache=False)
    helper.is_winuhid_usable = is_winuhid_usable

    # -- reading and writing the profile files of Import and Export
    class Files:
        """yaml as gui.py sees it"""
        load, dump = staticmethod(aside(gui.yaml.load)), staticmethod(aside(gui.yaml.dump))

        def __getattr__(self, k, _y=gui.yaml):
            return getattr(_y, k)
    config.yaml._parse = aside(config.yaml._parse)
    gui.yaml = Files()
    W._write_config_yaml = aside(W._write_config_yaml)
    kb.__dict__["activate_raw_input"] = aside(kb._m.activate_raw_input)
    kb.__dict__["activate_standard"] = aside(kb._m.activate_standard)

    # -- ending a magnetometer calibration: the calculation goes through up to 20000 samples
    import controller
    controller._fit_full_soft_iron_calibration = aside(controller._fit_full_soft_iron_calibration)

    pictures = _slot_pictures(gui)
    init = W.init_interface

    def init_interface(self, *a, **k):
        app["win"] = self
        r = init(self, *a, **k)
        self.root.after(1500, lambda: slow.post("status all", warm))
        self.root.after(300, lambda: work.post("slot pictures", pictures))
        self.root.after(0, lambda: setattr(aside, "win", self))    # before the driver check of the start
        return r
    W.init_interface = init_interface

    # -- virtual controllers
    built = {}                               # driver the running virtual controllers were made with
    gate = threading.RLock()                 # held while devices are being changed
    state = {"gen": 0, "paused": False}

    def alive(self):
        return not state["paused"] and not getattr(self, "is_quitting", False)

    def snapshot():
        p = CONFIG.profiles.get(getattr(CONFIG, "active_profile", ""), {})
        return dict(driver=CONFIG.driver_type, mode=CONFIG.simulation_mode, profile=getattr(CONFIG, "active_profile", ""),
                    preferred=getattr(CONFIG, "preferred_driver_type", None),
                    fallback=getattr(CONFIG, "driver_fallback_active", False),
                    pdriver=p.get("driver_type"), pmode=p.get("simulation_mode"),
                    sims=(CONFIG.vigembus_sim_mode, CONFIG.usbip_sim_mode, CONFIG.winuhid_sim_mode))

    def restore(s):
        CONFIG.driver_type, CONFIG.simulation_mode = s["driver"], s["mode"]
        if s["preferred"] is not None:
            CONFIG.preferred_driver_type = s["preferred"]
        CONFIG.driver_fallback_active = s["fallback"]
        CONFIG.vigembus_sim_mode, CONFIG.usbip_sim_mode, CONFIG.winuhid_sim_mode = s["sims"]
        p = CONFIG.profiles.get(s["profile"])
        if p is not None:
            for k, v in (("driver_type", s["pdriver"]), ("simulation_mode", s["pmode"])):
                if v is None:
                    p.pop(k, None)
                else:
                    p[k] = v

    def usable(driver):
        """The checks of update_driver_type_setting without its questions. None of them changes anything."""
        if driver == "ViGEmBus":
            s = gui.get_vigembus_status()
            ok = (s.unknown and gui.verify_vigembus_runtime(attempts=2)
                  or s.installed and gui.verify_vigembus_runtime())
            if ok and not getattr(CONFIG, "vigembus_installed", False):
                CONFIG.vigembus_installed = True
                CONFIG.save_config()
            return ok
        if driver == "USBIP":
            gui.invalidate_driver_status_cache("usbip")
            s = gui.get_usbip_status()
            return s.installed or (s.unknown and os.path.exists("C:\\Program Files\\USBip\\usbip.exe"))
        s = gui.get_winuhid_status()
        return s.installed or (s.unknown and gui.verify_winuhid_runtime(attempts=2))

    def hold_mode(vc):
        if vc.mode == "Switch1":
            vc.hold_mode = "Vertical"
        elif vc.is_single() and len(vc.controllers) > 0:
            vc.hold_mode = CONFIG.joycon_hold_mode.get(vc.controllers[0].device.address, "Vertical")

    def rebuild(self, vcs):
        """Same two passes as the original: close all, let Windows settle, then create one by one."""
        for vc in vcs:
            with vc.state_lock:
                if getattr(vc, "vg_controller", None) is not None:
                    vc.cleanup_vg_controller()
        gc.collect()
        time.sleep(.5)
        for i, vc in enumerate(vcs):
            if not alive(self):
                return
            if i:
                time.sleep(.2)
            with vc.state_lock:
                vc.mode = CONFIG.simulation_mode
                hold_mode(vc)
                vc._setup_vg_controller()
            if vc.loop and vc.loop.is_running():
                gui.asyncio.run_coroutine_threadsafe(vc.update_leds(), vc.loop)

    def sync_devices(self, gen, before, check, retry):
        """Bring the virtual controllers to what the interface shows."""
        if gen != state["gen"] or not alive(self):
            return                           # a newer switch is waiting; it does the work
        driver, mode = CONFIG.driver_type, CONFIG.simulation_mode
        if check and not usable(driver):
            return later(lambda: gen == state["gen"] and refused(self, before, driver, check))
        with gate:
            if gen != state["gen"] or not alive(self):
                return
            vcs = [v for v in getattr(self, "current_controllers", None) or [] if v is not None]
            try:
                last = built.get("driver", driver)
                built["driver"] = driver     # make() corrects it when the driver fails
                if last != driver:
                    rebuild(self, vcs)
                else:
                    for vc in vcs:
                        vc.set_mode(mode)
            except Exception:
                log.exception("changing the virtual controllers failed")
                built["driver"] = None       # unknown: the next change rebuilds them
                if retry:
                    later(lambda: gen == state["gen"] and undo(self, before))
                return
        if vcs:
            later(self.force_refresh_player_slots)

    def request(self, before, check=False, retry=True):
        built.setdefault("driver", before["driver"])
        if state.get("before") is None or not device.has("sync") and not device.busy:
            state["before"], state["check"] = before, False
        state["check"] = check = check or state["check"]        # keep the check of a switch that was overtaken
        state["gen"] += 1
        g, b = state["gen"], state["before"]
        device.post("sync", lambda: sync_devices(self, g, b, check, retry))

    def show_driver(self):
        """Everything the original changes on screen for the driver and its Emu Modes."""
        self.driver_switch.set_value(CONFIG.driver_type)
        self.update_driver_button()
        o = OPTIONS(CONFIG.driver_type)
        self.sim_mode_switch.update_options(o, o, CONFIG.simulation_mode)
        self.update_dynamic_rumble_mode_options()

    def show_rest(self):
        self.close_joystick_custom_popup()
        self.close_in_app_gyro_popup()
        self.refresh_joycon_ir_sensor_buttons()
        self._refresh_mapping_comboboxes()
        self.force_refresh_player_slots()

    def undo(self, before):
        restore(before)
        CONFIG.save_config()
        show_driver(self)
        show_rest(self)
        request(self, before, retry=False)

    def refused(self, before, driver, persist):
        """The driver cannot be used: go back, then let the original ask to install or repair it."""
        restore(before)
        CONFIG.save_config()                 # the switch was written at once; the disk goes back with it
        state["before"] = None
        show_driver(self)
        show_rest(self)
        old_driver(self, driver, persist == "persist")
        built["driver"] = CONFIG.driver_type

    old_running = []                         # the original methods make devices themselves, in their own order

    def original(f):
        def g(*a, **k):
            old_running.append(1)
            try:
                return f(*a, **k)
            finally:
                old_running.pop()
        return g
    old_driver, old_mode = original(W.update_driver_type_setting), original(W.update_sim_mode_setting)

    def update_driver_type_setting(self, val, persist_preference=True):
        if (gui.utils.is_packaged() and getattr(CONFIG, "driver_fallback_active", False) and val == "WinUHid"):
            val = "ViGEmBus"
        if (threading.current_thread() is not ui or val == getattr(CONFIG, "driver_type", "WinUHid")
                or val == "USBIP" and getattr(self, "_usbip_restart_pending", False)):
            return old_driver(self, val, persist_preference)
        self.close_joystick_custom_popup()
        before = snapshot()
        if persist_preference and CONFIG.active_profile in CONFIG.profiles:
            CONFIG.profiles[CONFIG.active_profile]["driver_type"] = val
        CONFIG.driver_type = val
        if persist_preference:
            CONFIG.preferred_driver_type = val
            CONFIG.driver_fallback_active = False
        CONFIG.simulation_mode = (CONFIG.vigembus_sim_mode if val == "ViGEmBus" else CONFIG.usbip_sim_mode
                                  if val == "USBIP" else CONFIG.winuhid_sim_mode)
        show_driver(self)
        CONFIG.save_config()
        show_rest(self)
        request(self, before, check="persist" if persist_preference else "temporary")

    def update_sim_mode_setting(self, val):
        if threading.current_thread() is not ui or val == getattr(CONFIG, "simulation_mode", "PS5"):
            return old_mode(self, val)
        self.close_joystick_custom_popup()
        before = snapshot()
        if CONFIG.active_profile in CONFIG.profiles:
            CONFIG.profiles[CONFIG.active_profile]["simulation_mode"] = val
        CONFIG.simulation_mode = val
        d = getattr(CONFIG, "driver_type", "WinUHid")
        setattr(CONFIG, {"ViGEmBus": "vigembus_sim_mode", "USBIP": "usbip_sim_mode"}.get(d, "winuhid_sim_mode"), val)
        CONFIG.save_config()
        self.update_dynamic_rumble_mode_options()
        show_rest(self)
        request(self, before)
    W.update_driver_type_setting, W.update_sim_mode_setting = update_driver_type_setting, update_sim_mode_setting

    # -- Profile: keep the original method, only its keyboard step moves to the worker
    apply = W.apply_profile_switch

    def keyboard_after(self):
        shown = kb.expected()
        kb.__dict__["_pending"] = True

        def job():
            try:
                kb.initialize()
            finally:
                kb.__dict__["_pending"] = work.has("keyboard")
            self.wake_controller_mouse_output_reconcile()
            if kb._mode != shown:
                later(self.refresh_profile_switching_combo_trigger_ui)
        work.post("keyboard", job)
        kb.__dict__["_mode"] = shown

    class DuringSwitch:
        """gui.keyboard_output while a Profile is applied"""
        def __init__(self, win):
            self.win = win

        def __getattr__(self, k):
            return getattr(kb, k)

        def initialize(self):
            keyboard_after(self.win)

        def effective_mode(self):
            return kb.expected()

    def apply_profile_switch(self):
        if threading.current_thread() is not ui:
            return apply(self)
        gui.keyboard_output = DuringSwitch(self)
        # one rebuild of the player area at the end; refresh_ui_for_profile clears both flags
        self._suppress_player_slot_refresh, self._player_slot_refresh_pending = True, False
        try:
            return apply(self)
        finally:
            gui.keyboard_output = kb
            self._suppress_player_slot_refresh = False
            if self._player_slot_refresh_pending:
                self._player_slot_refresh_pending = False
                self.force_refresh_player_slots()
    W.apply_profile_switch = apply_profile_switch

    # -- virtual devices made anew by a setting (Audio Haptics): on the device thread; quick changes count once
    V = gui.VirtualController
    setup = V._setup_vg_controller

    def make(setup, vc, *a, **k):
        wanted = getattr(CONFIG, "driver_type", "WinUHid")
        r = setup(vc, *a, **k)
        if wanted == "ViGEmBus" and getattr(vc, "driver_type", None) == "WinUHid":
            built["driver"] = "WinUHid"      # ViGEmBus failed and the original fell back: choosing it again must rebuild
        return r

    def _setup_vg_controller(self, *a, **k):
        w = app.get("win")
        if threading.current_thread() is not ui or w is None or old_running:
            return make(setup, self, *a, **k)

        def job():
            with gate:
                if alive(w) and self in (getattr(w, "current_controllers", None) or ()):
                    make(setup, self, *a, **k)
        device.post(("setup", id(self)), job)
    V._setup_vg_controller = _setup_vg_controller

    # -- a switch shows its new state before its work begins
    T = gui.ToggleSwitch

    def _on_click(self, index):
        if self.current_index != index:
            self.current_index = index
            self._update_ui()
            paint_now(self)
            self.command(self.values[index])
    T._on_click = _on_click

    # -- the Profile menu is gone from the screen before the switch begins
    def close_menu(self):
        p = getattr(self, "profile_popup", None)
        if p is not None and p.winfo_exists():
            p._at_once = True                # no fading: nothing may be left while the switch runs
            self.close_profile_popup()
            paint_now(self.root)

    def on_popup_profile_selected(self, profile_name, name_frame, name_btn, frame_w, frame_h):
        close_menu(self)
        if profile_name and profile_name != getattr(CONFIG, "active_profile", ""):
            self.root.after(25, lambda: self.switch_to_profile(profile_name))
    W.on_popup_profile_selected = on_popup_profile_selected
    switch, confirm = W.switch_to_profile, W.on_profile_confirm

    def switch_to_profile(self, profile_name):
        if threading.current_thread() is ui:
            close_menu(self)
        return switch(self, profile_name)

    def on_profile_confirm(self):
        if threading.current_thread() is not ui:
            return confirm(self)
        self.switch_to_profile = lambda name: self.root.after(25, lambda: W.switch_to_profile(self, name))
        try:
            return confirm(self)
        finally:
            del self.switch_to_profile
    W.switch_to_profile, W.on_profile_confirm = switch_to_profile, on_profile_confirm
    for n in ("switch_to_profile", "on_profile_combo_switch", "update_driver_type_setting", "update_sim_mode_setting"):
        setattr(W, n, aside.put_off(getattr(W, n)))

    # -- a button whose check still runs does not start it a second time
    B, running = gui.tk.Button, set()
    invoke = B.invoke

    def once(self):
        if aside.depth and id(self) in running:
            return ""
        mine = id(self) not in running
        running.add(id(self))
        try:
            return invoke(self)
        finally:
            if mine:
                running.discard(id(self))
    B.invoke = once

    # -- Cemuhook: stopping waits for its thread, up to a second
    server = gui.cemuhook_server
    want = {}

    class Cemuhook:
        def __getattr__(self, k):
            return getattr(server, k)

        def __setattr__(self, k, v):
            setattr(server, k, v)

        def _go(self, on):
            want["on"] = on
            work.post("cemuhook", lambda: server.start() if want["on"] else server.stop())

        def start(self):
            self._go(True)

        def stop(self):
            self._go(False)
    gui.cemuhook_server = Cemuhook()

    # -- leaving and sleeping: no device work may run beside the shutdown
    ACTS = {4, 7, 0x12}                      # PBT_APMSUSPEND, PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC

    def guarded(name, forever):
        f = getattr(W, name)

        def g(self, *a, **k):
            if name == "handle_power_event" and (a[0] if a else k.get("wparam")) not in ACTS:
                return f(self, *a, **k)      # battery level, AC plugged in...: nothing to do, the devices go on
            state["paused"] = True
            got = gate.acquire(timeout=3)
            try:
                return f(self, *a, **k)
            finally:
                if got:
                    gate.release()
                state["paused"] = forever
        setattr(W, name, g)
    guarded("_shutdown_virtual_devices_for_power_event", True)
    guarded("handle_power_event", False)
    quit_ = W.on_quit

    def on_quit(self, *a, **k):
        saver.direct = True                  # the last save starts at once, as in the original
        from PySide6.QtCore import QCoreApplication, QEvent
        end = os._exit

        def finish(code):
            saver.flush(15)                  # but the program ends only when it is on disk
            # Closed windows are only marked for deletion. Left to the end of the process, Qt deletes them
            # when half of it is unloaded already, and Windows records a crash.
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            end(code)
        os._exit = finish
        return quit_(self, *a, **k)
    W.on_quit = on_quit
    for name in ("on_import_profiles", "on_export_profiles"):
        def wrap(f):
            def g(self, *a, **k):
                aside(saver.flush)()
                return f(self, *a, **k)
            return g
        setattr(W, name, wrap(getattr(W, name)))
    gui._ui_first = dict(aside=aside, work=work, device=device, saver=saver, state=state, built=built)
    return gui._ui_first
