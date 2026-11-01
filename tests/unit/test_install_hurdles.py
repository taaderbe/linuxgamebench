"""Hurdles found on fresh Ubuntu 24.04 / Fedora 44 / Arch / openSUSE 16 containers (2026-10-25).

- MangoHud 0.6.9 (Ubuntu 24.04) has no --version: its wrapper prints "env: '--version': No such file or directory",
  which `lgb check` showed as the version. The package manager is asked instead (read-only, 5 s each).
- The AppImage bundles PySide6; when Qt cannot load a system library (libGL ...), the GUI claimed "PySide6 is not
  installed".
"""
import builtins
import subprocess
import sys
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from linux_game_benchmark import cli
from linux_game_benchmark.mangohud import manager as mh

HANG = "hang"
MH6 = (127, "", "env: '--version': No such file or directory\n")  # the 0.6 wrapper
PROBES = {  # the exact command line of every probe, in the order they are asked
    "mangohud": ["mangohud", "--version"],
    "dpkg-query": ["dpkg-query", "-W", "-f=${Version}\n", "mangohud"],
    "rpm": ["rpm", "-q", "--qf", "%{VERSION}\n", "mangohud"],
    "pacman": ["pacman", "-Q", "mangohud"],
}


def fake_run(answers, calls):
    """Records (command, timeout) and answers like the tool would. A list answer is one record per installed
    architecture, written with the format from the command line - without a line end they run together."""
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("timeout")))
        if cmd[0] not in answers:
            raise FileNotFoundError(cmd[0])
        if answers[cmd[0]] == HANG:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        rc, out, err = answers[cmd[0]]
        if isinstance(out, list):
            fmt = cmd[-2].removeprefix("-f=")
            out = "".join(fmt.replace("${Version}", v).replace("%{VERSION}", v) for v in out)
        # like subprocess.run: without capture_output=True and text=True there is no str on stdout
        return SimpleNamespace(returncode=rc, stdout=out if kwargs.get("capture_output") and kwargs.get("text") else None,
                               stderr=err)
    return run


@pytest.fixture
def tools(monkeypatch):
    def setup(answers):
        calls = []
        monkeypatch.setattr(mh.subprocess, "run", fake_run(answers, calls))
        monkeypatch.setattr(mh.shutil, "which", lambda name: f"/usr/bin/{name}" if name in answers else None)
        return calls
    return setup


@pytest.mark.parametrize("answers, expected, asked", [
    ({"mangohud": (0, "MangoHud v0.8.4\n", "")}, "MangoHud v0.8.4", "mangohud"),
    ({"mangohud": (0, "Vulkan layer 1.3\nMangoHud v0.7.1\n", "")}, "MangoHud v0.7.1", "mangohud"),
    ({"mangohud": (0, "0.7.1\nbuilt 2026\n", "")}, "0.7.1", "mangohud"),
    ({"mangohud": MH6}, None, "mangohud"),
    ({"mangohud": (1, "usage 0.6\n", ""), "dpkg-query": (0, ["0.6.9.1-1"], "")}, "0.6.9.1-1", "mangohud dpkg-query"),
    ({"mangohud": (0, "MangoHud\n", ""), "pacman": (0, "mangohud 0.8.1-1\n", "")}, "0.8.1-1", "mangohud pacman"),
    ({"mangohud": MH6, "dpkg-query": (0, ["0.6.9.1-1"], "")}, "0.6.9.1-1", "mangohud dpkg-query"),
    ({"mangohud": MH6, "dpkg-query": (0, ["0.6.9.1-1", "0.6.9.1-1"], "")}, "0.6.9.1-1", "mangohud dpkg-query"),
    ({"mangohud": MH6, "rpm": (0, ["0.8.1"], "")}, "0.8.1", "mangohud rpm"),
    ({"mangohud": MH6, "rpm": (0, ["0.8.1", "0.8.1"], "")}, "0.8.1", "mangohud rpm"),
    ({"mangohud": (1, "", ""), "pacman": (0, "mangohud 0.8.1-1\n", "")}, "0.8.1-1", "mangohud pacman"),
    ({"mangohud": MH6, "dpkg-query": (0, ["1.1"], ""), "rpm": (0, ["2.2"], ""), "pacman": (0, "mangohud 3.3\n", "")},
     "1.1", "mangohud dpkg-query"),
    ({"mangohud": MH6, "dpkg-query": (1, "6.6.6\n", ""), "pacman": (0, "mangohud 0.8.1-1\n", "")}, "0.8.1-1",
     "mangohud dpkg-query pacman"),
    ({"mangohud": MH6, "dpkg-query": (0, [""], ""), "rpm": (0, ["r123.gabc"], ""), "pacman": (0, "", "")}, None,
     "mangohud dpkg-query rpm pacman"),
    ({name: HANG for name in PROBES}, None, "mangohud dpkg-query rpm pacman"),
    ({"mangohud": HANG, "dpkg-query": HANG, "pacman": (0, "mangohud 0.8.1-1\n", "")}, "0.8.1-1",
     "mangohud dpkg-query pacman"),
], ids=["v08", "v07-banner-first", "v07-no-name-line", "06-env-error", "exit-1-with-digits", "no-digits",
        "dpkg", "dpkg-two-architectures", "rpm", "rpm-two-architectures", "pacman", "dpkg-before-rpm-before-pacman",
        "failed-tool-is-no-version", "empty-or-not-a-number", "everything-hangs", "hangs-do-not-stop-the-rest"])
def test_mangohud_version(tools, answers, expected, asked):
    calls = tools(answers)
    assert mh.MangoHudManager.get_version() == expected
    assert [cmd for cmd, _ in calls] == [PROBES[name] for name in asked.split()]  # exact, in order, none that is absent
    assert {timeout for _, timeout in calls} == {5}


def _launch_with_import_error(monkeypatch, error):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("PySide6"):
            raise error
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    from linux_game_benchmark import gui
    with pytest.raises(SystemExit) as exit_info:
        gui.launch()
    assert exit_info.value.code == 1


LIBGL = "libGL.so.1: cannot open shared object file: No such file or directory"
QT_HELP = ("A system library Qt needs is missing", "sudo apt install libgl1 libegl1 libxkbcommon0 libfontconfig1 libdbus-1-3",
           "sudo dnf install mesa-libGL mesa-libEGL libxkbcommon fontconfig dbus-libs",
           "sudo pacman -S mesa libxkbcommon fontconfig dbus", "The command line works without them.")


@pytest.mark.parametrize("error, pyside_missing", [
    (ModuleNotFoundError("No module named 'PySide6'", name="PySide6"), True),
    (ModuleNotFoundError("No module named 'PySide6.QtWidgets'", name="PySide6.QtWidgets"), True),
    (ImportError(LIBGL), False),
    (ImportError(LIBGL, name="PySide6.QtWidgets"), False),  # what a Qt library that cannot be loaded raises
    (ModuleNotFoundError("No module named 'shiboken6'", name="shiboken6"), False),
    (ModuleNotFoundError("No module named 'x'"), False),  # no name at all
], ids=["pyside6-missing", "pyside6-submodule-missing", "system-library", "system-library-with-name",
        "other-module-missing", "module-without-name"])
def test_gui_import_failure(monkeypatch, capsys, error, pyside_missing):
    if pyside_missing:  # then has_gui() is False, and the command must name [gui] all the same
        monkeypatch.setitem(sys.modules, "PySide6", None)
    _launch_with_import_error(monkeypatch, error)
    out = capsys.readouterr().out
    if pyside_missing:
        assert "PySide6 is not installed" in out and "could not start" not in out
        assert "[gui] @ git+https://github.com/taaderbe/linuxgamebench.git" in out  # a command that works
        assert "pip install linux-game-benchmark[gui]" not in out  # the package is not on PyPI
    else:
        assert "not installed" not in out and str(error) in out
        for part in QT_HELP:
            assert part in out


@pytest.mark.parametrize("answers, shown, probed", [({"mangohud": MH6}, "MangoHud: Installed", True),
                                                    ({}, "MangoHud: Not installed", False)], ids=["no-version", "missing"])
def test_lgb_check_mangohud_line(monkeypatch, tmp_path, tools, answers, shown, probed):
    calls = tools(answers)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("linux_game_benchmark.api.client.check_for_updates", lambda: None)  # the start-up version check
    monkeypatch.setattr(cli, "_check_mangohud_global_config", lambda: True)  # no question
    out = CliRunner().invoke(cli.app, ["check"]).output
    assert shown in out and "None" not in out
    assert bool(calls) == probed  # a missing MangoHud is not asked for its version
