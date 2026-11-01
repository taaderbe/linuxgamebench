"""Update this installation from the command line.

`pipx upgrade` comes first because it keeps the extras and the source pipx
remembers, so `[gui]` stays. It changes nothing for an installation from a local
folder (pipx reports "unchanged"), so the version is checked and `pipx install
--force` with the detected extra follows; pipx remembers the new source and the
next `pipx upgrade` works again.

Never uninstall first: the old way lost `[gui]`, and a failed install afterwards
would leave nothing to run. `--force` keeps the old version when it fails.

Success is what a fresh interpreter reports: the exit status says nothing (an
unchanged `pipx upgrade` exits 0) and the running process stays on the old code.
"""

import subprocess
import sys
from typing import Optional

from linux_game_benchmark.api.client import _is_newer_version
from linux_game_benchmark.gui.update_info import (
    PACKAGE,
    has_gui,
    in_pipx_env,
    install_spec,
    manual_command,
    pipx_available,
    pipx_help,
    pipx_missing,
    update_instructions,
)

UPDATED = "updated"  # the installed files changed, this process is out of date
FAILED = "failed"    # no new version, pipx is there: the upload gate stays closed
MANUAL = "manual"    # no new version, no pipx: the user got the instructions, the command goes on


def installed_version() -> Optional[str]:
    """The installed version, asked of a new interpreter - this process still holds the old one."""
    code = f"import importlib.metadata as m; print(m.version({PACKAGE!r}))"
    try:
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def perform_update(target: str, console, api_base_url: str) -> str:
    """Update to `target` as far as this installation allows; returns UPDATED, FAILED or MANUAL.

    Commands and paths are printed with markup=False, soft_wrap=True: rich would
    swallow `[gui]` as a tag, and a wrapped line can't be copied.
    """
    how = update_instructions(api_base_url)
    if how.kind == "appimage":
        console.print(how.text, markup=False, soft_wrap=True)
        console.print(how.open_url, markup=False, soft_wrap=True)
        return FAILED if pipx_available() else MANUAL

    # Decided up front: the steps replace the environment this process runs from
    gui = has_gui()
    command = manual_command(gui)
    spec = install_spec(gui)
    if how.kind == "pipx":
        steps = [["pipx", "upgrade", PACKAGE], ["pipx", "install", "--force", spec]]
    elif in_pipx_env():
        steps = [[sys.executable, "-m", "pip", "install", "--upgrade", spec]]
    else:
        steps = []

    before = None
    if steps:
        console.print("[dim]Updating...[/dim]")
        before = installed_version()
    found = None
    pipx_ran = False
    for step in steps:
        try:
            subprocess.run(step)
            pipx_ran = pipx_ran or step[0] == "pipx"
        except OSError as e:
            console.print(f"Could not run {step[0]}: {e}", markup=False, soft_wrap=True)
        found = installed_version()
        if found is not None and not _is_newer_version(target, found):
            console.print("[green]Update complete![/green]")
            return UPDATED

    # The server can be a release ahead of GitHub: the files are swapped all the same, this process must stop
    if found is not None and found != before:
        console.print(f"Installed {found}, {target} is not available yet.", markup=False, soft_wrap=True)
        return UPDATED

    if steps:
        console.print(f"Update did not finish: installed {found or 'unknown'}, need {target}.",
                      markup=False, soft_wrap=True, style="yellow")
    console.print("Update with this command:")
    console.print(command, markup=False, soft_wrap=True)
    if pipx_missing(command):
        console.print(pipx_help(api_base_url), markup=False, soft_wrap=True)
    return FAILED if pipx_ran or (not steps and pipx_available()) else MANUAL
