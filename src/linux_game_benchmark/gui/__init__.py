"""PySide6 GUI for Linux Game Benchmark.

Optional GUI frontend. Install with:
pipx install --force "linux-game-benchmark[gui] @ git+https://github.com/taaderbe/linuxgamebench.git"
"""

import sys


def launch():
    """Entry point for lgb-gui command."""
    try:
        from PySide6 import QtWidgets  # noqa: F401
    except ImportError as e:
        if isinstance(e, ModuleNotFoundError) and (e.name or "").split(".")[0] == "PySide6":
            from linux_game_benchmark.gui.update_info import manual_command

            print(
                "ERROR: PySide6 is not installed.\n"
                f"Install it with: {manual_command(gui=True)}"
            )
        else:
            # PySide6 is there (always in the AppImage), but Qt cannot load a system library - saying "not
            # installed" sent people to reinstall something they had
            print(
                f"ERROR: The graphical interface could not start: {e}\n"
                "A system library Qt needs is missing (usually OpenGL/EGL, xkbcommon, fontconfig or D-Bus).\n"
                "Ubuntu/Debian: sudo apt install libgl1 libegl1 libxkbcommon0 libfontconfig1 libdbus-1-3\n"
                "Fedora:        sudo dnf install mesa-libGL mesa-libEGL libxkbcommon fontconfig dbus-libs\n"
                "Arch:          sudo pacman -S mesa libxkbcommon fontconfig dbus\n"
                "The command line works without them."
            )
        sys.exit(1)

    from linux_game_benchmark.gui.app import run_app
    sys.exit(run_app())
