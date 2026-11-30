"""Enable the Bluetooth timeline before importing the controller stack."""
import os

os.environ["SWITCH2_SYSTEM_BT_DIAGNOSTICS"] = "1"
