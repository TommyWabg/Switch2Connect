# Switch2Connect - A Python and ESP32-S3 bridge utility for Switch 2 controller inputs.
# Copyright (C) 2026 TommyWabg
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# Contact Information:
# Electronic Mail: tommyw9318@gmail.com

"""Windows application entry point, shared by source and packaged launches."""
import os
from pathlib import Path
import sys
import traceback


def run_dualsense_server(args):
    try:
        from dualsense_server_process import main
        main(args)
    except Exception:
        try:
            directory = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Switch 2 Connect"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "dualsense_server.log").open("a", encoding="utf-8") as log:
                log.write("DualSense server child crashed:\n")
                traceback.print_exc(file=log)
        except OSError:
            pass
        return 1
    return 0


def main(argv):
    if "--dualsense-server" in argv:
        return run_dualsense_server(argv[argv.index("--dualsense-server") + 1:])

    if sys.stdout is not None:
        print("Switch 2 Connect  Copyright (C) 2026  TommyWabg")
        print("This program comes with ABSOLUTELY NO WARRANTY.")
        print("You may redistribute it under the terms of the GNU GPL. See LICENSE.md.")
    from utils import disable_power_throttling
    disable_power_throttling()
    from ui_modern.app import main as run_ui
    # Shortcuts created by dual-interface builds may still pass a UI override.
    return run_ui([arg for arg in argv if arg not in ("--ui=classic", "--ui=modern")])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
