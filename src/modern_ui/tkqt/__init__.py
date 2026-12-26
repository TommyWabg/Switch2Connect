"""Drop-in tkinter that renders through Qt. Call install() before importing the interface."""
import sys
import types


def windows_folder(save):
    """The folder Windows itself would open a file dialog in (the last one used). Qt would take the working folder."""
    import ctypes
    ole = ctypes.oledll.ole32

    def guid(s):
        g = (ctypes.c_byte * 16)()
        ole.CLSIDFromString(s, g)
        return g

    def call(obj, index, *args):
        """method number index of a COM object"""
        table = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        kinds = [ctypes.c_uint if isinstance(a, int) else ctypes.c_void_p for a in args]
        kind = ctypes.c_ulong if index == 2 else ctypes.HRESULT        # 2: Release
        return ctypes.WINFUNCTYPE(kind, ctypes.c_void_p, *kinds)(table[index])(obj, *args)
    dialog, item, path = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole.CoCreateInstance(guid("{C0B4E2F3-BA21-4773-8DBA-335EC946EB8B}" if save else
                                  "{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}"), None, 1,
                             guid("{42F85136-DB7E-439C-85F1-E4075D135FC8}"), ctypes.byref(dialog))
        call(dialog, 13, ctypes.byref(item))                           # IFileDialog.GetFolder
        call(item, 5, 0x80058000, ctypes.byref(path))                  # IShellItem.GetDisplayName, as a path
        return ctypes.wstring_at(path.value)
    except OSError:
        return ""                                                      # not a folder on a drive
    finally:
        if path:
            ctypes.windll.ole32.CoTaskMemFree(path)
        for obj in (item, dialog):
            if obj:
                call(obj, 2)


def install(style=None):
    """style: None for the 1:1 look, "switch2" for the Switch 2 look"""
    from . import core, font, ttk, widgets
    if style == "switch2":
        from . import switch2
        switch2.install()
    tk = types.ModuleType("tkinter")
    tk.__path__ = []
    const = dict(NO=0, FALSE=0, OFF=0, YES=1, TRUE=1, ON=1, N="n", S="s", W="w", E="e", NW="nw", SW="sw", NE="ne",
                 SE="se", NS="ns", EW="ew", NSEW="nsew", CENTER="center", NONE="none", X="x", Y="y", BOTH="both",
                 LEFT="left", TOP="top", RIGHT="right", BOTTOM="bottom", RAISED="raised", SUNKEN="sunken", FLAT="flat",
                 RIDGE="ridge", GROOVE="groove", SOLID="solid", HORIZONTAL="horizontal", VERTICAL="vertical",
                 CHAR="char", WORD="word", INSERT="insert", END="end", ANCHOR="anchor", ALL="all", NORMAL="normal",
                 DISABLED="disabled", ACTIVE="active", HIDDEN="hidden", UNITS="units", PAGES="pages")
    tk.__dict__.update(const)
    for n in ("Tk", "Toplevel", "Widget", "BaseWidget", "Frame", "LabelFrame", "Label", "Button", "Checkbutton",
              "Radiobutton", "Scale", "Entry", "Text", "Canvas"):
        setattr(tk, n, getattr(widgets, n))
    for n in ("Misc", "Wm", "TclError", "Event", "Variable", "StringVar", "IntVar", "DoubleVar", "BooleanVar",
              "PhotoImage"):
        setattr(tk, n, getattr(core, n))
    tk.Image = core.PhotoImage
    tk.TkVersion = tk.TclVersion = 8.6

    fd = types.ModuleType("tkinter.filedialog")

    def dialog(save):
        def ask(parent=None, title="", filetypes=(), initialfile="", initialdir="", defaultextension="", **kw):
            from PySide6.QtWidgets import QFileDialog
            import os
            pats = {}
            for name, pat in filetypes:
                pat = pat if isinstance(pat, (tuple, list)) else str(pat).split()
                p = " ".join("*" + x if x.startswith(".") else x for x in pat)
                pats[f"{name} ({p})".replace("*.*", "*")] = pat
            win = (parent or core._default_root).winfo_toplevel()._win
            fn = QFileDialog.getSaveFileName if save else QFileDialog.getOpenFileName
            path, _ = fn(win, title or ("Save As" if save else "Open"), os.path.join(initialdir or windows_folder(save), initialfile or ""),
                         ";;".join(pats))
            if path and save and defaultextension and not os.path.splitext(path)[1]:
                path += defaultextension if defaultextension.startswith(".") else "." + defaultextension
            return path
        return ask
    fd.asksaveasfilename, fd.askopenfilename = dialog(True), dialog(False)
    mb = types.ModuleType("tkinter.messagebox")

    def box(buttons, icon, answers):
        def show(title=None, message=None, **o):
            # the same native message box Tk opens on Windows
            import ctypes
            w = o.get("parent") or core._default_root
            top = w.winfo_toplevel() if w is not None else None
            hwnd = int(top._win.winId()) if top is not None and top._mapped else 0
            text = str(message or "") + (f"\n\n{o['detail']}" if o.get("detail") else "")
            ic = {"error": 0x10, "question": 0x20, "warning": 0x30, "info": 0x40}[o.get("icon", icon)]
            names = list(answers.values())
            dflt = names.index(str(o["default"])) << 8 if o.get("default") in names else 0
            mbox = ctypes.windll.user32.MessageBoxW
            r = mbox(ctypes.c_void_p(hwnd), text, str(title or " "), buttons | ic | dflt | (0 if hwnd else 0x2000))
            return answers.get(r, names[-1])
        return show
    ok, yn = {1: "ok"}, {6: "yes", 7: "no"}
    mb.showinfo, mb.showwarning, mb.showerror = box(0, "info", ok), box(0, "warning", ok), box(0, "error", ok)
    mb.askquestion = box(4, "question", yn)
    mb.askyesno = lambda *a, **k: mb.askquestion(*a, **k) == "yes"
    okc, ret = box(1, "question", {1: "ok", 2: "cancel"}), box(5, "warning", {4: "retry", 2: "cancel"})
    ync = box(3, "question", {6: "yes", 7: "no", 2: "cancel"})
    mb.askokcancel = lambda *a, **k: okc(*a, **k) == "ok"
    mb.askretrycancel = lambda *a, **k: ret(*a, **k) == "retry"
    mb.askyesnocancel = lambda *a, **k: {"yes": True, "no": False, "cancel": None}[ync(*a, **k)]
    cm = types.ModuleType("tkinter.constants")
    cm.__dict__.update(const)
    itk = types.ModuleType("PIL.ImageTk")
    itk.PhotoImage = core.PhotoImage
    tk.font, tk.ttk, tk.filedialog, tk.constants, tk.messagebox = font, ttk, fd, cm, mb
    sys.modules.update({"tkinter": tk, "tkinter.font": font, "tkinter.ttk": ttk, "tkinter.filedialog": fd,
                        "tkinter.constants": cm, "tkinter.messagebox": mb, "PIL.ImageTk": itk})
    import PIL
    PIL.ImageTk = itk
    return tk
