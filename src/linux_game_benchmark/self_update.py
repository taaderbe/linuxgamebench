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
    update_instructions,
)

UPDATED = "updated"  # a fresh interpreter reports the target version
FAILED = "failed"    # pipx ran and the version stayed behind
MANUAL = "manual"    # nothing here could do it, the user got the instructions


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
        return MANUAL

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

    if steps:
        console.print("[dim]Updating...[/dim]")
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

    if steps:
        console.print(f"[yellow]Update did not finish: installed {found or 'unknown'}, need {target}.[/yellow]")
    console.print("Update with this command:")
    console.print(command, markup=False, soft_wrap=True)
    return FAILED if pipx_ran else MANUAL
