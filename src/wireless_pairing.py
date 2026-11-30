"""Connection policy for Nintendo BLE advertisements on both wireless transports."""
from enum import Enum, auto


class WirelessConnection(Enum):
    IGNORE = auto()
    TEMPORARY = auto()
    PAIR = auto()
    RECONNECT = auto()


def classify_advertisement(data, host_mac, *, preserve, allow_unknown_host=False):
    """Called after vendor/product filtering. Only a complete zero target means SYNC."""
    if len(data) < 16:
        return WirelessConnection.IGNORE
    target = int.from_bytes(data[10:16], "little")
    if target == 0:
        return WirelessConnection.TEMPORARY if preserve else WirelessConnection.PAIR
    if target == host_mac or (allow_unknown_host and host_mac is None and not preserve):
        return WirelessConnection.RECONNECT
    return WirelessConnection.IGNORE
