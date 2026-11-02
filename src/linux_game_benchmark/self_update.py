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

The steps run without anyone watching (autoupdate.py), so each has its own process group and all of them share a time
limit: when it is over, SIGINT goes to the whole group (pip rolls back on it), SIGKILL after GRACE_SECONDS.
"""

import importlib.metadata
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

from linux_game_benchmark.api.client import _is_newer_version
from linux_game_benchmark.gui.update_info import (
    PACKAGE,
    has_gui,
    in_pipx_env,
    install_spec,
    manual_command,
    pipx_help,
    pipx_missing,
    update_instructions,
)

UPDATED = "updated"  # the installed files changed, this process is out of date
NOT_UPDATED = "not_updated"  # no new version: the user got the instructions, the command goes on
UPDATE_TIMEOUT = 240  # seconds for all steps together
GRACE_SECONDS = 30  # what a step gets to clean up after SIGINT
STOP = threading.Event()  # the GUI's Cancel button: ends the running step like the time limit does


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


def show_manual(console, api_base_url: str, gui: Optional[bool] = None) -> None:
    """What a person can do by hand."""
    how = update_instructions(api_base_url)
    if how.kind == "appimage":
        console.print(how.text, markup=False, soft_wrap=True)
        console.print(how.open_url, markup=False, soft_wrap=True)
        return
    command = manual_command(gui)
    console.print("Update with this command:")
    console.print(command, markup=False, soft_wrap=True)
    if pipx_missing(command):
        console.print(pipx_help(api_base_url), markup=False, soft_wrap=True)


def _end_group(process: subprocess.Popen) -> None:
    """The group, not the leader, decides: a child that ignores SIGINT stays after the leader is gone."""
    try:
        os.killpg(process.pid, signal.SIGINT)
        end = time.monotonic() + GRACE_SECONDS
        while time.monotonic() < end:
            process.poll()  # a leader nobody collected would keep the group alive
            os.killpg(process.pid, 0)
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        pass


def _wait_step(step: list, deadline: float, stop: threading.Event) -> Optional[int]:
    """Run one step in its own process group; its exit status, None when it had to be ended. In its own session it gets no
    Ctrl+C from the terminal, so that is passed on."""
    process = subprocess.Popen(step, start_new_session=True)
    try:
        while time.monotonic() < deadline and not stop.is_set():
            try:
                return process.wait(0.2)
            except subprocess.TimeoutExpired:
                pass
    except KeyboardInterrupt:
        _end_group(process)
        raise
    _end_group(process)
    return None


def _run_step(step: list, deadline: float) -> bool:
    return _wait_step(step, deadline, STOP) is not None


def installed_commit() -> Optional[str]:
    """The git commit of this installation (pip notes it in direct_url.json), None when there is no such note."""
    try:
        return json.loads(importlib.metadata.distribution(PACKAGE).read_text("direct_url.json"))["vcs_info"]["commit_id"]
    except (importlib.metadata.PackageNotFoundError, ValueError, TypeError, KeyError):
        return None


def rollback(commit: str, gui: bool) -> bool:
    """Back to `commit`, with a time limit of its own. Nothing stops this one: half a way back is the worst place to be."""
    step = ["pipx", "install", "--force", f"{install_spec(gui)}@{commit}"]
    try:
        return _wait_step(step, time.monotonic() + UPDATE_TIMEOUT, threading.Event()) == 0
    except OSError:
        return False


def perform_update(target: str, console, api_base_url: str) -> str:
    """Update to `target` as far as this installation allows; returns UPDATED or NOT_UPDATED.

    Commands and paths are printed with markup=False, soft_wrap=True: rich would
    swallow `[gui]` as a tag, and a wrapped line can't be copied.
    """
    how = update_instructions(api_base_url)
    if how.kind == "appimage":
        show_manual(console, api_base_url)
        return NOT_UPDATED

    # Decided up front: the steps replace the environment this process runs from
    gui = has_gui()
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
    deadline = time.monotonic() + UPDATE_TIMEOUT
    for step in steps:
        ended = False
        try:
            ended = not _run_step(step, deadline)
        except OSError as e:
            console.print(f"Could not run {step[0]}: {e}", markup=False, soft_wrap=True)
        found = installed_version()
        if found is not None and not _is_newer_version(target, found):
            console.print("[green]Update complete![/green]")
            return UPDATED
        if ended:
            break

    # The server can be a release ahead of GitHub: the files are swapped all the same, this process must stop
    if found is not None and found != before:
        console.print(f"Installed {found}, {target} is not available yet.", markup=False, soft_wrap=True)
        return UPDATED

    if steps:
        console.print(f"Update did not finish: installed {found or 'unknown'}, need {target}.",
                      markup=False, soft_wrap=True, style="yellow")
    show_manual(console, api_base_url, gui)
    return NOT_UPDATED
