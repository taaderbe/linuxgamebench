"""
Update path of the client: version check against the server and the
instructions shown for pipx installs vs. the AppImage.

The check runs against a local fake server (GET /version), so the release
scenario is covered without touching a real stage:
- server announces a newer version  -> update offered
- same or older version on the server -> nothing offered (no update loop)
- server unreachable / broken answer -> nothing offered, no exception
"""

import importlib.machinery
import io
import json
import shutil
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from linux_game_benchmark.api import client as api_client
from linux_game_benchmark.api.client import BenchmarkAPIClient
from linux_game_benchmark.config.settings import settings
from linux_game_benchmark.gui import update_info
from linux_game_benchmark.gui.update_info import PIPX_COMMAND, site_url, update_instructions


@pytest.fixture
def version_server():
    state = {"body": b"{}", "status": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/api/v1/version"
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def announce(version=None, status=200, raw=None):
        state["status"] = status
        state["body"] = raw if raw is not None else json.dumps({"version": version}).encode()

    yield f"http://127.0.0.1:{server.server_port}/api/v1", announce
    server.shutdown()


def test_newer_server_version_is_offered(version_server, monkeypatch):
    url, announce = version_server
    monkeypatch.setattr(settings, "CLIENT_VERSION", "0.1.46")
    announce("0.1.47")
    assert BenchmarkAPIClient(base_url=url).check_for_updates() == "0.1.47"


@pytest.mark.parametrize("server_version", ["0.1.47", "0.1.46", "0.1.9"])
def test_same_or_older_server_version_is_not_offered(version_server, monkeypatch, server_version):
    """After the release (client 0.1.47) nothing is offered -> no update loop."""
    url, announce = version_server
    monkeypatch.setattr(settings, "CLIENT_VERSION", "0.1.47")
    announce(server_version)
    assert BenchmarkAPIClient(base_url=url).check_for_updates() is None


def test_versions_compare_numerically():
    assert api_client._is_newer_version("0.1.10", "0.1.9")
    assert not api_client._is_newer_version("0.1.9", "0.1.10")


@pytest.mark.parametrize("status, raw", [(500, b"oops"), (200, b"not json"), (200, b'{"version": null}')])
def test_broken_server_answer_offers_nothing(version_server, monkeypatch, status, raw):
    url, announce = version_server
    monkeypatch.setattr(settings, "CLIENT_VERSION", "0.1.46")
    announce(status=status, raw=raw)
    assert BenchmarkAPIClient(base_url=url).check_for_updates() is None


def test_unreachable_server_offers_nothing():
    assert BenchmarkAPIClient(base_url="http://127.0.0.1:9/api/v1").check_for_updates() is None


def test_versions_in_sync():
    """pyproject.toml and settings.py must carry the same version (else update loop)."""
    import tomllib
    from pathlib import Path
    pyproject = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == settings.CLIENT_VERSION


# --- instructions: pipx vs AppImage ---

def test_pipx_install_gets_copy_command(monkeypatch, tmp_path):
    set_world(monkeypatch, tmp_path, "pipx")  # the pipx environment is no longer assumed, it is recognised
    how = update_instructions("https://linuxgamebench.com/api/v1", env={})
    assert how.kind == "pipx"
    assert how.copy_text == PIPX_COMMAND and PIPX_COMMAND in how.text
    assert how.open_url is None


def test_appimage_gets_download_page():
    how = update_instructions("https://linuxgamebench.com/api/v1",
                              env={"APPIMAGE": "/home/user/Apps/LinuxGameBench-x86_64.AppImage"})
    assert how.kind == "appimage"
    assert how.open_url == "https://linuxgamebench.com/faq.html#install-gui"
    assert "/home/user/Apps/LinuxGameBench-x86_64.AppImage" in how.text
    assert "pipx" not in how.text
    assert how.copy_text is None


@pytest.mark.parametrize("api, site", [
    ("https://linuxgamebench.com/api/v1", "https://linuxgamebench.com"),
    ("http://192.168.0.70/api/v1/", "http://192.168.0.70"),
    ("http://example.org", "http://example.org"),
])
def test_site_url(api, site):
    assert site_url(api) == site


# --- self-update: pipx upgrade, then pipx install --force with the extras; never uninstall first ---

GUI_SPEC = "linux-game-benchmark[gui] @ git+https://github.com/taaderbe/linuxgamebench.git"
OLD, TARGET, NOT_READ, SAME = "0.1.48", "0.1.50", "", None
UP = ["pipx", "upgrade", "linux-game-benchmark"]
ENVS = {  # name: (pipx environment, venv, pipx on the PATH)
    "pipx": (True, True, True), "pipx-without-pipx": (True, True, False),
    "venv": (False, True, True), "system": (False, False, True),
}


def set_world(monkeypatch, tmp_path, env, gui=False, appimage=None):
    """Where the program runs: pipx marks its venvs with pipx_metadata.json, PySide6 is installed or not."""
    pipx_env, venv, pipx = ENVS[env]
    prefix = tmp_path / env
    prefix.mkdir()
    if pipx_env:
        (prefix / "pipx_metadata.json").write_text("{}")
    real_which = shutil.which
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr" if venv else str(prefix))
    monkeypatch.setattr(sys, "executable", "/fake/bin/python")
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: ("/usr/bin/pipx" if pipx else None) if cmd == "pipx"
                        else real_which(cmd, *a, **k))
    qt = types.ModuleType("PySide6")
    qt.__spec__ = importlib.machinery.ModuleSpec("PySide6", None)
    monkeypatch.setitem(sys.modules, "PySide6", qt if gui else None)
    monkeypatch.delenv("APPIMAGE", raising=False)
    if appimage:
        monkeypatch.setenv("APPIMAGE", appimage)


def fake_run(replies, calls, state=None):
    """Like subprocess.run: records the command, answers (return code or exception, stdout, version left behind)."""
    answers = iter(replies)

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        rc, out, version = next(answers, (1, "", SAME))
        if isinstance(rc, Exception):
            raise rc
        if version is not SAME:
            state["version"] = version
        if rc and kwargs.get("check"):
            raise subprocess.CalledProcessError(rc, cmd)
        return types.SimpleNamespace(returncode=rc, stdout=out if kwargs.get("capture_output") and kwargs.get("text") else None,
                               stderr="")
    return run


@pytest.fixture
def su():
    return importlib.import_module("linux_game_benchmark.self_update")  # a missing module fails the new tests only


@pytest.mark.parametrize("gui", [True, False], ids=["gui", "plain"])
@pytest.mark.parametrize("env, tool", [("pipx", "pipx"), ("system", "pipx"), ("pipx-without-pipx", "pip"), ("venv", "pip")])
def test_manual_command_by_environment(monkeypatch, tmp_path, env, tool, gui):
    set_world(monkeypatch, tmp_path, env, gui)
    spec = update_info.install_spec(gui)
    assert spec == GUI_SPEC if gui else "[gui]" not in spec and spec.endswith("@ git+https://github.com/taaderbe/linuxgamebench.git")
    expected = f'pipx install --force "{spec}"' if tool == "pipx" else f'/fake/bin/python -m pip install --upgrade "{spec}"'
    assert update_info.manual_command(gui) == expected == update_info.manual_command()  # None: what is installed
    assert (update_info.in_pipx_env(), update_info.in_venv(), update_info.pipx_available()) == ENVS[env]


@pytest.mark.parametrize("env, kind, command", [
    ("venv", "pip", f'/fake/bin/python -m pip install --upgrade "{GUI_SPEC}"'),
    ("pipx-without-pipx", "pip", f'/fake/bin/python -m pip install --upgrade "{GUI_SPEC}"'),
    ("system", "pip", f'pipx install --force "{GUI_SPEC}"'),
])
def test_install_without_pipx_gets_checked_command(monkeypatch, tmp_path, env, kind, command):
    set_world(monkeypatch, tmp_path, env, gui=True)
    how = update_instructions("https://linuxgamebench.com/api/v1", env={})
    assert how.kind == kind and how.copy_text == command and command in how.text and how.open_url is None


CASES = {  # id: (environment, [(return code, version left behind)], commands run, outcome, AppImage path)
    "upgrade-lifts": ("pipx", [(0, TARGET)], "up", "UPDATED", None),
    "upgrade-fails-force-lifts": ("pipx", [(1, SAME), (0, TARGET)], "up force", "UPDATED", None),
    "upgrade-unchanged-force-lifts": ("pipx", [(0, SAME), (0, TARGET)], "up force", "UPDATED", None),
    "upgrade-still-older-force-lifts": ("pipx", [(0, "0.1.49"), (0, TARGET)], "up force", "UPDATED", None),
    "version-unreadable-force-lifts": ("pipx", [(0, NOT_READ), (0, TARGET)], "up force", "UPDATED", None),
    "newer-than-target-is-fine": ("pipx", [(0, "0.1.51")], "up", "UPDATED", None),
    "both-fail": ("pipx", [(1, SAME), (2, SAME)], "up force", "FAILED", None),
    "both-succeed-version-stays": ("pipx", [(0, SAME), (0, SAME)], "up force", "FAILED", None),
    "pipx-not-found": ("pipx", [(FileNotFoundError("pipx"), SAME)] * 2, "up force", "MANUAL", None),
    "no-pipx-pip-lifts": ("pipx-without-pipx", [(0, TARGET)], "pip", "UPDATED", None),
    "no-pipx-pip-fails": ("pipx-without-pipx", [(1, SAME)], "pip", "MANUAL", None),
    "no-pipx-pip-unchanged": ("pipx-without-pipx", [(0, SAME)], "pip", "MANUAL", None),
    "plain-venv-runs-nothing": ("venv", [], "", "MANUAL", None),
    "outside-venv-runs-nothing": ("system", [], "", "MANUAL", None),
    "appimage-despite-pipx": ("pipx", [], "", "MANUAL", "/a/LGB.AppImage"),
}


@pytest.mark.parametrize("gui", [False, True], ids=["plain", "gui"])
@pytest.mark.parametrize("case", CASES)
def test_perform_update(monkeypatch, tmp_path, su, case, gui):
    from rich.console import Console
    env, steps, commands, outcome, appimage = CASES[case]
    set_world(monkeypatch, tmp_path, env, gui, appimage)
    calls, state = [], {"version": OLD}
    monkeypatch.setattr(subprocess, "run", fake_run([(rc, "", v) for rc, v in steps], calls, state))
    monkeypatch.setattr(su, "installed_version", lambda: state["version"] or None)
    console = Console(file=io.StringIO(), width=40)
    result = su.perform_update(TARGET, console, "https://linuxgamebench.com/api/v1")
    spec = GUI_SPEC if gui else update_info.install_spec(False)
    command = {"up": UP, "force": ["pipx", "install", "--force", spec],
               "pip": ["/fake/bin/python", "-m", "pip", "install", "--upgrade", spec]}
    out = console.file.getvalue()
    assert result == getattr(su, outcome)
    assert calls == [command[name] for name in commands.split()]
    assert not any("uninstall" in part for call in calls for part in call)
    assert outcome == "UPDATED" or "Update complete" not in out
    if appimage:  # the download instructions, whole: the path and the link are not folded at 40 columns
        assert appimage in out and "https://linuxgamebench.com/faq.html#install-gui" in out and "pipx" not in out
    elif outcome != "UPDATED":  # the whole hand command, [gui] not eaten as a rich tag, no line break inside
        assert update_info.manual_command(gui) in out


@pytest.mark.parametrize("reply, version", [
    ((0, "0.1.50\n", SAME), "0.1.50"), ((1, "0.1.50\n", SAME), None), ((0, "\n", SAME), None),
    ((FileNotFoundError("python"), "", SAME), None), ((subprocess.TimeoutExpired("python", 30), "", SAME), None),
], ids=["version", "interpreter-failed", "empty-answer", "no-interpreter", "hangs"])
def test_installed_version_asks_a_new_interpreter(monkeypatch, su, reply, version):
    calls = []
    monkeypatch.setattr(subprocess, "run", fake_run([reply], calls))
    assert su.installed_version() == version
    assert len(calls) == 1  # this process still holds the old code, so it asks a subprocess


@pytest.fixture
def cli_world(monkeypatch, su):
    """The cli with a newer version announced (never ask PROD) and perform_update replaced by its outcome."""
    cli = importlib.import_module("linux_game_benchmark.cli")

    def setup(newer, answer, outcome):
        calls = []

        def perform_update(target, console, api_base_url):
            calls.append(target)
            return getattr(su, outcome)
        monkeypatch.setattr("linux_game_benchmark.api.client.check_for_updates", lambda: newer)
        monkeypatch.setattr(cli.typer, "confirm", lambda *args, **kwargs: answer)
        monkeypatch.setattr(su, "perform_update", perform_update)
        return calls
    return cli, setup


@pytest.mark.parametrize("newer, answer, outcome, exit_code", [
    ("0.1.50", True, "UPDATED", 0), ("0.1.50", True, "FAILED", 0), ("0.1.50", True, "MANUAL", None),
    ("0.1.50", False, "UPDATED", 1), (None, True, "UPDATED", None),
], ids=["updated-ends", "failed-ends", "manual-goes-on", "declined-ends-with-1", "nothing-newer"])
def test_upload_gate(cli_world, newer, answer, outcome, exit_code):
    cli, setup = cli_world
    calls = setup(newer, answer, outcome)
    if exit_code is None:
        cli.require_latest_version()  # returns: the upload goes on
    else:
        with pytest.raises(cli.typer.Exit) as stop:
            cli.require_latest_version()
        assert stop.value.exit_code == exit_code
    assert calls == ([newer] if newer and answer else [])


@pytest.mark.parametrize("answer, outcome, runs", [
    (True, "UPDATED", False), (True, "FAILED", True), (True, "MANUAL", True), (False, "UPDATED", True),
], ids=["updated-ends", "failed-goes-on", "manual-goes-on", "declined-goes-on"])
def test_start_check_only_updated_ends_the_command(monkeypatch, cli_world, answer, outcome, runs):
    from typer.testing import CliRunner
    cli, setup = cli_world
    calls = setup("0.1.50", answer, outcome)
    monkeypatch.setattr("linux_game_benchmark.api.auth.logout", lambda: (True, "LOGGED-OUT"))
    result = CliRunner().invoke(cli.app, ["logout"])
    assert result.exit_code == 0 and ("LOGGED-OUT" in result.output) == runs
    assert calls == (["0.1.50"] if answer else [])
