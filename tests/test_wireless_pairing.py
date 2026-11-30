import subprocess
import sys
from pathlib import Path

import pytest

from wireless_pairing import WirelessConnection, classify_advertisement


HOST = 0x123456789ABC


@pytest.mark.parametrize("target,local,preserve,legacy,expected", [
    (0, HOST, True, False, WirelessConnection.TEMPORARY),
    (0, None, True, True, WirelessConnection.TEMPORARY),
    (0, HOST, False, False, WirelessConnection.PAIR),
    (HOST, HOST, True, False, WirelessConnection.RECONNECT),
    (HOST, HOST, False, True, WirelessConnection.RECONNECT),
    (HOST + 1, HOST, True, True, WirelessConnection.IGNORE),
    (HOST + 1, HOST, False, False, WirelessConnection.IGNORE),
    (HOST, None, True, True, WirelessConnection.IGNORE),
    (HOST, None, False, True, WirelessConnection.RECONNECT),
])
def test_connection_policy(target, local, preserve, legacy, expected):
    data = bytes(10) + target.to_bytes(6, "little")
    assert classify_advertisement(data, local, preserve=preserve, allow_unknown_host=legacy) is expected


@pytest.mark.parametrize("preserve", [False, True])
def test_incomplete_target_never_authorizes_pairing(preserve):
    for length in range(16):
        assert classify_advertisement(bytes(length), HOST, preserve=preserve) is WirelessConnection.IGNORE


def test_host_registration_commands(core_tmp_path):
    # Import the live controller class in isolation: it installs a process-wide log handler.
    (core_tmp_path / "config.yaml").write_text("{}", encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "src"
    script = f"""
import asyncio, sys
from types import SimpleNamespace
sys.path.insert(0, {str(src)!r})
sys._MEIPASS = {str(core_tmp_path)!r}
from controller import Controller, CONFIG

async def verify():
    writes = []
    enable_after_write = False
    async def write(command, subcommand, payload):
        assert command == 0x15
        writes.append((subcommand, payload))
        if enable_after_write:
            CONFIG.preserve_switch_pairing = True
    pad = SimpleNamespace(write_command=write)
    CONFIG.preserve_switch_pairing = True
    assert not await Controller.pair(pad)
    assert not writes
    CONFIG.preserve_switch_pairing = False
    assert await Controller.pair(pad, {HOST})
    assert [sub for sub, payload in writes] == [1, 4, 2, 3]
    assert writes[0][1] == bytes([0, 2]) + ({HOST}).to_bytes(6, 'little') * 2
    writes.clear()
    enable_after_write = True
    assert not await Controller.pair(pad, {HOST})
    assert all(sub != 3 for sub, payload in writes)
asyncio.run(verify())
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
