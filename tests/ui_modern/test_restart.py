import sys
from pathlib import Path
import pytest
from ui_modern.restart import relaunch_args, schedule_relaunch

@pytest.mark.parametrize("frozen", [True, False])
def test_args(monkeypatch, frozen):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "argv", ["launcher", "--ui=modern", "--debug", "--ui=classic"])
    args = relaunch_args()
    assert args[0]==sys.executable and args[-1]=="--debug"
    assert not any(arg.startswith("--ui=") for arg in args)
    assert len(args)==(2 if frozen else 3)
    if not frozen:
        assert Path(args[1]).name=="gui.py"


def test_detached_spawn(monkeypatch):
    import ui_modern.restart as restart
    calls=[]; monkeypatch.setattr(restart.subprocess, "Popen", lambda *a, **k: calls.append((a,k)))
    schedule_relaunch()
    assert calls[0][1]["close_fds"]
    assert calls[0][1].get("creationflags", calls[0][1].get("start_new_session"))


def test_legacy_shortcut_launches_qt(monkeypatch):
    from types import SimpleNamespace
    import gui

    calls = []
    monkeypatch.setitem(sys.modules, "utils", SimpleNamespace(
        disable_power_throttling=lambda: calls.append("power")))
    monkeypatch.setitem(sys.modules, "ui_modern.app", SimpleNamespace(
        main=lambda args: calls.append(args) or 7))
    assert gui.main(["gui.py", "--ui=classic", "--debug"]) == 7
    assert calls == ["power", ["gui.py", "--debug"]]


def test_dualsense_child_skips_desktop_startup(monkeypatch):
    from types import SimpleNamespace
    import gui

    calls = []
    monkeypatch.setitem(sys.modules, "ui_modern.app", None)
    monkeypatch.setitem(sys.modules, "utils", None)
    monkeypatch.setitem(sys.modules, "dualsense_server_process", SimpleNamespace(main=calls.append))
    assert gui.main(["gui.py", "--dualsense-server", "--port", "1234"]) == 0
    assert calls == [["--port", "1234"]]
