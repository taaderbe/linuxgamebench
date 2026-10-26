"""Hurdles found on fresh Ubuntu 24.04 / Fedora 44 / Arch / openSUSE 16 containers (2026-10-25).

- MangoHud 0.6.9 (Ubuntu 24.04) has no --version: its wrapper prints "env: '--version': No such file or directory",
  which `lgb check` showed as the version.
- The AppImage bundles PySide6; when Qt cannot load a system library (libGL ...), the GUI claimed "PySide6 is not
  installed".
"""
import builtins
import subprocess
from types import SimpleNamespace

import pytest

from linux_game_benchmark.mangohud import manager as mh


def fake_run(answers):
    def run(cmd, **kwargs):
        rc, out, err = answers.get(cmd[0], (127, "", f"{cmd[0]}: not found"))
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    return run


@pytest.fixture
def tools(monkeypatch):
    def setup(answers):
        monkeypatch.setattr(mh.subprocess, "run", fake_run(answers))
        monkeypatch.setattr(mh.shutil, "which", lambda name: f"/usr/bin/{name}" if name in answers else None)
    return setup


def test_mangohud_08_reports_its_version(tools):
    tools({"mangohud": (0, "MangoHud v0.8.4\n", "")})
    assert mh.MangoHudManager.get_version() == "MangoHud v0.8.4"


def test_mangohud_06_env_error_is_not_a_version(tools):
    tools({"mangohud": (127, "", "env: '--version': No such file or directory\n")})
    assert mh.MangoHudManager.get_version() is None


def test_mangohud_06_version_from_the_package_manager(tools):
    tools({"mangohud": (127, "", "env: '--version': No such file or directory\n"), "dpkg-query": (0, "0.6.9.1-1", "")})
    assert mh.MangoHudManager.get_version() == "MangoHud 0.6.9.1-1"


def test_mangohud_pacman_answer(tools):
    tools({"mangohud": (1, "", ""), "pacman": (0, "mangohud 0.8.1-1\n", "")})
    assert mh.MangoHudManager.get_version() == "MangoHud 0.8.1-1"


def test_mangohud_hanging_does_not_hang_check(monkeypatch):
    def run(cmd, **kwargs):
        assert kwargs.get("timeout"), "every probe needs a timeout"
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    monkeypatch.setattr(mh.subprocess, "run", run)
    monkeypatch.setattr(mh.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert mh.MangoHudManager.get_version() is None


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


def test_gui_missing_pyside6_says_so(monkeypatch, capsys):
    _launch_with_import_error(monkeypatch, ModuleNotFoundError("No module named 'PySide6'", name="PySide6"))
    out = capsys.readouterr().out
    assert "PySide6 is not installed" in out


def test_gui_missing_system_library_names_it(monkeypatch, capsys):
    _launch_with_import_error(monkeypatch, ImportError("libGL.so.1: cannot open shared object file: No such file or directory"))
    out = capsys.readouterr().out
    assert "not installed" not in out
    assert "libGL.so.1" in out and "sudo apt install libgl1" in out
