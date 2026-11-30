import json
from pathlib import Path
import subprocess
import sys

import yaml


def test_pro2_desktop_source_seed_matches_importable_profile():
    root = Path(__file__).resolve().parents[2]
    preset = yaml.safe_load((root / "resources/profiles/Pro2-GL-Desktop.yaml").read_bytes())
    seed = yaml.safe_load((root / "config.yaml").read_bytes())
    assert set(preset) == {"profiles"}
    assert list(preset["profiles"]) == ["Pro 2 GL Desktop"]
    assert seed["profiles"]["Pro 2 GL Desktop"] == preset["profiles"]["Pro 2 GL Desktop"]


def test_legacy_config_preserves_pairing_setting(core_tmp_path):
    tmp_path = core_tmp_path
    initial = {"ui_mode": "classic"}
    # JSON is valid YAML and needs no application imports in this test process.
    (tmp_path / "config.yaml").write_text(json.dumps(initial), encoding="utf-8")
    src = str(Path(__file__).resolve().parents[2] / "src")
    script = f"""
import sys, threading
sys.path.insert(0, {src!r})
sys._MEIPASS = {str(tmp_path)!r}
threads = []
real_thread = threading.Thread
def tracked_thread(*a, **kw):
    thread = real_thread(*a, **kw)
    threads.append(thread)
    return thread
threading.Thread = tracked_thread
import config
from app_core.helpers import MACHINE_LOCAL_CONFIG_KEYS
assert 'ui_mode' in MACHINE_LOCAL_CONFIG_KEYS
assert 'preserve_switch_pairing' in MACHINE_LOCAL_CONFIG_KEYS
assert config.CONFIG.preserve_switch_pairing is False
assert config.CONFIG.config_file_path == {str(tmp_path / 'config.yaml')!r}
assert not hasattr(config.CONFIG, "ui_mode")
for preserve in (True, False):
    config.CONFIG.preserve_switch_pairing = preserve
    config.CONFIG.save_config()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    reloaded = config.Config('this_argument_is_ignored.yaml')
    assert reloaded.config_file_path == {str(tmp_path / 'config.yaml')!r}
    assert reloaded.preserve_switch_pairing is preserve
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ps_touchpad_mappings_in_existing_profiles(core_tmp_path):
    categories = {
        key: {"gl_mapping": "PS_L_Click", "l_joystick_custom": {"up": "PS_R_Click"}}
        for key in ("ps4", "ps5_winuhid", "ps5_usbip", "xbox", "switch1", "switch2")
    }
    (core_tmp_path / "config.yaml").write_text(json.dumps({
        "profiles": {"Default": categories}, "active_profile": "Default",
    }), encoding="utf-8")
    src = str(Path(__file__).resolve().parents[2] / "src")
    script = f"""
import sys
sys.path.insert(0, {src!r})
sys._MEIPASS = {str(core_tmp_path)!r}
from config import CONFIG, SWITCH_BUTTONS
for side in ("L", "R"):
    assert SWITCH_BUTTONS[f"PS_{{side}}_Click"] == (SWITCH_BUTTONS[f"PS_{{side}}_Touch"] | SWITCH_BUTTONS["PS_C_Click"])
for name in {tuple(categories)!r}:
    category = CONFIG.profiles["Default"][name]
    assert category["gl_mapping"] == ("PS_L_Click" if name.startswith("ps") else "Default")
    assert category["l_joystick_custom"]["up"] == ("PS_R_Click" if name.startswith("ps") else "Default")
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_shifted_joystick_mouse_sensitivity(core_tmp_path):
    src = Path(__file__).resolve().parents[2] / "src"
    script = f"""
import sys
sys.path.insert(0, {str(src)!r})
sys._MEIPASS = {str(core_tmp_path)!r}
from config import CONFIG, MAPPING_SCOPE_IN_APP_GYRO
for mode in ("R Joystick", "Steering"):
    CONFIG.gyro_control_mode = mode
    layer = CONFIG.get_mapping_scope_dict(MAPPING_SCOPE_IN_APP_GYRO)
    for stick in ("l_joystick", "r_joystick"):
        key = stick + "_mouse_sensitivity"
        assert layer[key] == 5.0
        layer[key] = "Default"
        assert CONFIG.get_joystick_setting_scoped(stick, "mouse_sensitivity", scope=MAPPING_SCOPE_IN_APP_GYRO) == 5.0
        CONFIG.set_joystick_setting_scoped(stick, "mouse_sensitivity", 0.0, MAPPING_SCOPE_IN_APP_GYRO)
        assert CONFIG.get_joystick_setting_scoped(stick, "mouse_sensitivity", scope=MAPPING_SCOPE_IN_APP_GYRO) == 0.0
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
