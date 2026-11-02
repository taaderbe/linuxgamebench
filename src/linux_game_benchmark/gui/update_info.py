"""How to update this installation - pipx, pip or AppImage download.

AppImage users can't run `pipx upgrade`: they have to download the new
AppImage and replace their file. The AppImage runtime sets $APPIMAGE to the
path of the running file and $APPDIR to where it is mounted, which is how we
tell the two apart.

Everything else depends on where the program runs: pipx marks its environments
with pipx_metadata.json, any other venv updates through its own pip if it has
one, and otherwise pipx is the supported way. Must stay importable without Qt.
"""

import importlib.util
import json
import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

PACKAGE = "linux-game-benchmark"
REPO_URL = "git+https://github.com/taaderbe/linuxgamebench.git"
PIPX_COMMAND = f"pipx upgrade {PACKAGE}"


@dataclass
class UpdateInstructions:
    kind: str                         # "appimage", "pipx" or "pip" (nothing we can run, see copy_text)
    text: str                         # shown under the message
    button: str                       # label of the action button
    open_url: Optional[str] = None    # appimage: page to open
    copy_text: Optional[str] = None   # pipx, pip: command to copy


def site_url(api_base_url: str) -> str:
    """https://linuxgamebench.com/api/v1 -> https://linuxgamebench.com"""
    base = api_base_url.rstrip("/")
    return base[: -len("/api/v1")] if base.endswith("/api/v1") else base


def install_spec(gui: bool) -> str:
    return f"{PACKAGE}[gui] @ {REPO_URL}" if gui else f"{PACKAGE} @ {REPO_URL}"


def has_gui() -> bool:
    return importlib.util.find_spec("PySide6") is not None


def has_pip() -> bool:
    return importlib.util.find_spec("pip") is not None


def in_pipx_env() -> bool:
    return Path(sys.prefix, "pipx_metadata.json").is_file()


def pipx_from_github() -> bool:
    """A pipx environment installed from our GitHub repo and not editable: `pipx upgrade` gets the release from there."""
    try:
        main = json.loads(Path(sys.prefix, "pipx_metadata.json").read_text())["main_package"]
        source, pip_args = main["package_or_url"], main.get("pip_args") or []
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    return REPO_URL.removesuffix(".git") in str(source) and not {"-e", "--editable"} & set(pip_args)


def in_venv() -> bool:
    return sys.prefix != sys.base_prefix


def pipx_available() -> bool:
    return shutil.which("pipx") is not None


def manual_command(gui: Optional[bool] = None) -> str:
    """The command a person types to get the current version; gui=None keeps what is installed."""
    spec = install_spec(has_gui() if gui is None else gui)
    if (in_pipx_env() and pipx_available()) or not in_venv() or not has_pip():
        return f'pipx install --force "{spec}"'
    return f'{shlex.quote(sys.executable)} -m pip install --upgrade "{spec}"'


def pipx_missing(command: str) -> bool:
    """True when `command` needs a pipx that is not installed."""
    return command.startswith("pipx ") and not pipx_available()


def pipx_help(api_base_url: str) -> str:
    return f"pipx is missing. How to install it: {site_url(api_base_url)}/faq.html#install"


def own_appimage(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The AppImage this code runs from. A child of another AppImage inherits its $APPIMAGE; that file is not ours to replace."""
    env = os.environ if env is None else env
    app, appdir = env.get("APPIMAGE"), env.get("APPDIR")
    if not app or not appdir or not Path(__file__).resolve().is_relative_to(os.path.realpath(appdir)):
        return None
    return os.path.realpath(app)


def update_instructions(api_base_url: str, env: Optional[Mapping[str, str]] = None) -> UpdateInstructions:
    appimage = own_appimage(env)
    if appimage:
        return UpdateInstructions(
            kind="appimage",
            text=("Download the new AppImage and replace this file:\n"
                  f"{appimage}\n\n"
                  "Then make it executable (chmod +x) and start it again."),
            button="Open Download Page",
            open_url=f"{site_url(api_base_url)}/faq.html#install-gui",
        )
    if in_pipx_env() and pipx_available():
        return UpdateInstructions(
            kind="pipx",
            text=f"Run:  {PIPX_COMMAND}",
            button="Copy Update Command",
            copy_text=PIPX_COMMAND,
        )
    command = manual_command()
    text = f"Run:  {command}"
    if pipx_missing(command):
        text += f"\n{pipx_help(api_base_url)}"
    return UpdateInstructions(
        kind="pip",
        text=text,
        button="Copy Update Command",
        copy_text=command,
    )
