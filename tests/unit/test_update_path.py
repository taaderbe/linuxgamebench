"""
Update path of the client: version check against the server, the instructions shown for pipx installs vs. the
AppImage, and the self-update itself (self_update.py, the upload gate and the start-up check in cli.py).

The check runs against a local fake server (GET /version), so the release
scenario is covered without touching a real stage:
- server announces a newer version  -> update offered
- same or older version on the server -> nothing offered (no update loop)
- server unreachable / broken answer -> nothing offered, no exception

The self-update runs in a faked world (sys.prefix, PATH, PySide6, pip, subprocess.run, the installed version): every
way to install ends updated, or with a command that works - never with an uninstall, never silently.
"""

import importlib.machinery
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import typer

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

API, SITE = "http://192.168.0.126:8000/api/v1", "http://192.168.0.126:8000"  # not PROD: nothing may be built in; wider than 40 columns with the page
GUI_SPEC = "linux-game-benchmark[gui] @ git+https://github.com/taaderbe/linuxgamebench.git"
HELP = f"pipx is missing. How to install it: {SITE}/faq.html#install"
EXE = "/home/u/.local/share/pipx/venvs/linux-game-benchmark/bin/python"  # "pipx" is in the path of the interpreter
OLD, TARGET, NOT_READ, SAME = "0.1.48", "0.1.50", "", None  # OLD: installed before the update, not the running version
UP = ["pipx", "upgrade", "linux-game-benchmark"]
ENVS = {  # name: (pipx environment, venv, pipx on the PATH, pip installed)
    "pipx": (True, True, True, True), "pipx-without-pipx": (True, True, False, True),
    "venv": (False, True, True, True), "venv-without-pipx": (False, True, False, True),
    "venv-without-pip": (False, True, True, False), "venv-without-pip-and-pipx": (False, True, False, False),
    "system": (False, False, True, True), "system-without-pipx": (False, False, False, True),
}


def set_world(monkeypatch, tmp_path, env, gui=False, appimage=None):
    """Where the program runs: pipx marks its venvs with pipx_metadata.json, PySide6 and pip are installed or not."""
    pipx_env, venv, pipx, pip = ENVS[env]
    prefix = tmp_path / env
    prefix.mkdir()
    if pipx_env:
        (prefix / "pipx_metadata.json").write_text("{}")
    real_which = shutil.which
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr" if venv else str(prefix))
    monkeypatch.setattr(sys, "executable", EXE if pipx_env else "/fake/bin/python")
    monkeypatch.setattr(shutil, "which", lambda cmd, *a, **k: ("/usr/bin/pipx" if pipx else None) if cmd == "pipx"
                        else real_which(cmd, *a, **k))
    for name, there in (("PySide6", gui), ("pip", pip)):
        module = types.ModuleType(name)
        module.__spec__ = importlib.machinery.ModuleSpec(name, None)
        monkeypatch.setitem(sys.modules, name, module if there else None)
    monkeypatch.delenv("APPIMAGE", raising=False)
    if appimage:
        monkeypatch.setenv("APPIMAGE", appimage)


def fake_run(replies, calls, state=None):
    """Like subprocess.run: records the command (and its keyword arguments in run.kwargs), answers (return code or
    exception, stdout, version left behind). stdout comes back only when it was captured as text."""
    answers = iter(replies)

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        run.kwargs.append(kwargs)
        rc, out, version = next(answers, (1, "", SAME))
        if isinstance(rc, Exception):
            raise rc
        if version is not SAME:
            state["version"] = version
        if rc and kwargs.get("check"):
            raise subprocess.CalledProcessError(rc, cmd)
        return types.SimpleNamespace(returncode=rc, stdout=out if kwargs.get("capture_output") and kwargs.get("text") else None,
                                     stderr="")
    run.kwargs = []
    return run


@pytest.fixture
def su():
    return importlib.import_module("linux_game_benchmark.self_update")  # a missing module fails the new tests only


@pytest.mark.parametrize("gui", [True, False], ids=["gui", "plain"])
@pytest.mark.parametrize("env, tool", [
    ("pipx", "pipx"), ("system", "pipx"), ("system-without-pipx", "pipx"), ("venv-without-pip", "pipx"),
    ("venv-without-pip-and-pipx", "pipx"), ("pipx-without-pipx", "pip"), ("venv", "pip"), ("venv-without-pipx", "pip"),
])
def test_manual_command_by_environment(monkeypatch, tmp_path, env, tool, gui):
    set_world(monkeypatch, tmp_path, env, gui)
    spec = update_info.install_spec(gui)
    assert spec == GUI_SPEC if gui else "[gui]" not in spec and spec.endswith("@ git+https://github.com/taaderbe/linuxgamebench.git")
    expected = f'pipx install --force "{spec}"' if tool == "pipx" else f'{sys.executable} -m pip install --upgrade "{spec}"'
    assert update_info.manual_command(gui) == expected == update_info.manual_command()  # None: what is installed
    assert (update_info.in_pipx_env(), update_info.in_venv(), update_info.pipx_available(), update_info.has_pip()) == ENVS[env]


def test_python_path_with_a_space_stays_one_argument(monkeypatch, tmp_path):
    set_world(monkeypatch, tmp_path, "venv")
    monkeypatch.setattr(sys, "executable", "/home/my user/venv/bin/python")
    assert shlex.split(update_info.manual_command(False))[:5] == ["/home/my user/venv/bin/python", "-m", "pip", "install", "--upgrade"]


@pytest.mark.parametrize("env, tool, missing", [
    ("venv", "pip", False), ("pipx-without-pipx", "pip", False), ("system", "pipx", False), ("venv-without-pip", "pipx", False),
    ("system-without-pipx", "pipx", True), ("venv-without-pip-and-pipx", "pipx", True),
])
def test_install_without_pipx_gets_checked_command(monkeypatch, tmp_path, env, tool, missing):
    set_world(monkeypatch, tmp_path, env, gui=True)
    command = f'{sys.executable} -m pip install --upgrade "{GUI_SPEC}"' if tool == "pip" else f'pipx install --force "{GUI_SPEC}"'
    how = update_instructions(API, env={})
    assert how.kind == "pip" and how.copy_text == command and command in how.text and how.open_url is None
    assert update_info.pipx_help(API) == HELP
    for api, site in (("https://linuxgamebench.com/api/v1", "https://linuxgamebench.com"), ("http://192.168.0.70/api/v1", "http://192.168.0.70")):
        assert update_info.pipx_help(api) == f"pipx is missing. How to install it: {site}/faq.html#install"
    assert how.text.endswith(HELP) if missing else "pipx is missing" not in how.text  # only a command that names pipx
    assert "missing" not in how.copy_text  # the copy button holds the bare command


# id: (environment, [(return code, version left behind)], commands run, outcome, AppImage path). Nothing to run
# (AppImage, plain venv, system python), or what ran changed nothing: NOT_UPDATED, with the hand command (AppImage: the
# download instructions) printed, pipx there or not - the command goes on. UPDATED: the files on disk changed.
# The installed version differs from the running one (settings.CLIENT_VERSION) in every case: both-fail and
# both-succeed-version-stays change nothing on disk, so they stay NOT_UPDATED with the command and no "Installed ...".
APP = "/home/user/Apps/[beta]/LinuxGameBench-x86_64.AppImage"
CASES = {
    "upgrade-lifts": ("pipx", [(0, TARGET)], "up", "UPDATED", None),
    "upgrade-fails-force-lifts": ("pipx", [(1, SAME), (0, TARGET)], "up force", "UPDATED", None),
    "upgrade-unchanged-force-lifts": ("pipx", [(0, SAME), (0, TARGET)], "up force", "UPDATED", None),
    "upgrade-still-older-force-lifts": ("pipx", [(0, "0.1.49"), (0, TARGET)], "up force", "UPDATED", None),
    "version-unreadable-force-lifts": ("pipx", [(0, NOT_READ), (0, TARGET)], "up force", "UPDATED", None),
    "version-unreadable-after-all-steps": ("pipx", [(0, NOT_READ), (0, NOT_READ)], "up force", "NOT_UPDATED", None),
    "newer-than-target-is-fine": ("pipx", [(0, "0.1.51")], "up", "UPDATED", None),
    "partial-progress-is-updated": ("pipx", [(0, "0.1.49"), (0, "0.1.49")], "up force", "UPDATED", None),
    "step-back-is-updated": ("pipx", [(0, "0.1.47"), (0, "0.1.47")], "up force", "UPDATED", None),
    "both-fail": ("pipx", [(1, SAME), (2, SAME)], "up force", "NOT_UPDATED", None),
    "both-succeed-version-stays": ("pipx", [(0, SAME), (0, SAME)], "up force", "NOT_UPDATED", None),
    "pipx-not-found": ("pipx", [(FileNotFoundError(2, "No such file or directory", "pipx"), SAME)] * 2, "up force", "NOT_UPDATED", None),
    "no-pipx-pip-lifts": ("pipx-without-pipx", [(0, TARGET)], "pip", "UPDATED", None),
    "no-pipx-pip-partial-progress": ("pipx-without-pipx", [(0, "0.1.49")], "pip", "UPDATED", None),
    "no-pipx-pip-fails": ("pipx-without-pipx", [(1, SAME)], "pip", "NOT_UPDATED", None),
    "no-pipx-pip-unchanged": ("pipx-without-pipx", [(0, SAME)], "pip", "NOT_UPDATED", None),
    "plain-venv-runs-nothing": ("venv", [], "", "NOT_UPDATED", None),
    "plain-venv-without-pipx": ("venv-without-pipx", [], "", "NOT_UPDATED", None),
    "plain-venv-without-pip-and-pipx": ("venv-without-pip-and-pipx", [], "", "NOT_UPDATED", None),
    "outside-venv-runs-nothing": ("system", [], "", "NOT_UPDATED", None),
    "outside-venv-without-pipx": ("system-without-pipx", [], "", "NOT_UPDATED", None),
    "appimage-despite-pipx": ("pipx", [], "", "NOT_UPDATED", APP),
    "appimage-without-pipx": ("system-without-pipx", [], "", "NOT_UPDATED", APP),
}


def run_update(monkeypatch, tmp_path, su, env, steps, gui=False, appimage=None, old=OLD):
    """perform_update in the faked world, 40 columns wide; returns (result, commands, their keyword arguments,
    output, version left behind, commands done when the version was read)."""
    from rich.console import Console
    from linux_game_benchmark import __version__
    assert old != __version__  # the installed files decide, not the code that happens to run
    set_world(monkeypatch, tmp_path, env, gui, appimage)
    calls, state, reads = [], {"version": old}, []
    runner = fake_run([(rc, "", v) for rc, v in steps], calls, state)
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(su, "installed_version", lambda: reads.append(len(calls)) or state["version"] or None)
    console = Console(file=io.StringIO(), width=40)
    result = su.perform_update(TARGET, console, API)
    return result, calls, runner.kwargs, console.file.getvalue(), state["version"], reads


@pytest.mark.parametrize("gui", [False, True], ids=["plain", "gui"])
@pytest.mark.parametrize("case", CASES)
def test_perform_update(monkeypatch, tmp_path, su, case, gui):
    env, steps, commands, outcome, appimage = CASES[case]
    result, calls, kwargs, out, left, reads = run_update(monkeypatch, tmp_path, su, env, steps, gui, appimage)
    spec = GUI_SPEC if gui else update_info.install_spec(False)
    command = {"up": UP, "force": ["pipx", "install", "--force", spec],
               "pip": [sys.executable, "-m", "pip", "install", "--upgrade", spec]}
    partial = outcome == "UPDATED" and left < TARGET  # the files changed, but the server is a release ahead of GitHub
    assert result == getattr(su, outcome)
    assert calls == [command[name] for name in commands.split()]
    assert not any("uninstall" in part for call in calls for part in call)
    assert not any(k.get("capture_output") or k.get("stdout") or k.get("stderr") for k in kwargs)  # pipx talks to the person
    assert ("Updating" in out) == bool(commands)
    assert not commands or reads == list(range(len(calls) + 1))  # asked before the first step and after each one
    assert all(f"Could not run pipx: {rc}" in out for call, (rc, _) in zip(calls, steps) if isinstance(rc, OSError))  # "[Errno 2]"
    assert ("Update complete" in out) == (outcome == "UPDATED" and not partial)
    assert (f"Installed {left}, {TARGET} is not available yet." in out) == partial
    assert ("Update did not finish" in out) == (bool(commands) and outcome != "UPDATED")
    assert ("Update with this command" in out) == (outcome != "UPDATED" and not appimage)  # and then nothing was shown
    if appimage:  # the download instructions, whole: the path ([beta] is no tag) and the link are not folded at 40 columns
        assert appimage in out and f"{SITE}/faq.html#install-gui" in out and "pipx" not in out
    elif outcome != "UPDATED":  # the whole hand command, [gui] not eaten as a rich tag, no line break inside
        assert update_info.manual_command(gui) in out
        assert (HELP in out) == (update_info.manual_command(gui).startswith("pipx") and not ENVS[env][2])


@pytest.mark.parametrize("old, steps, shown", [
    ("1.0[/dim]", [(0, SAME)] * 2, "Update did not finish: installed 1.0[/dim], need 0.1.50."),
    (OLD, [(0, "0.1.49[/dim]")] * 2, "Installed 0.1.49[/dim], 0.1.50 is not available yet."),
], ids=["not-finished", "partial-progress"])
def test_versions_with_brackets_are_printed_as_they_are(monkeypatch, tmp_path, su, old, steps, shown):
    assert shown in run_update(monkeypatch, tmp_path, su, "pipx", steps, old=old)[3]  # markup=False: no MarkupError


@pytest.mark.parametrize("reply, version", [
    ((0, "0.1.50\n", SAME), "0.1.50"), ((1, "0.1.50\n", SAME), None), ((0, "\n", SAME), None),
    ((FileNotFoundError("python"), "", SAME), None), ((subprocess.TimeoutExpired("python", 30), "", SAME), None),
], ids=["version", "interpreter-failed", "empty-answer", "no-interpreter", "hangs"])
def test_installed_version_asks_a_new_interpreter(monkeypatch, su, reply, version):
    calls = []
    monkeypatch.setattr(subprocess, "run", runner := fake_run([reply], calls))
    assert su.installed_version() == version
    assert [c[0] for c in calls] == [sys.executable] and "timeout" in runner.kwargs[0]  # this process holds the old code


def test_installed_version_of_a_real_installation(monkeypatch, tmp_path, su):
    dist = tmp_path / "linux_game_benchmark-9.9.9.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: linux-game-benchmark\nVersion: 9.9.9\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]))
    assert su.installed_version() == "9.9.9"  # a real new interpreter reads the metadata on disk


def test_update_info_imports_without_qt():
    """The CLI imports it: with PySide6 not importable it must still load, and has_gui() is False."""
    code = "import sys; sys.modules['PySide6'] = None; from linux_game_benchmark.gui import update_info as u; print(u.has_gui())"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).resolve().parents[2])
    assert (done.returncode, done.stdout.strip()) == (0, "False"), done.stderr


@pytest.fixture
def cli_world(monkeypatch, su):
    """The cli with a newer version announced (never ask PROD) and perform_update replaced by its outcome (None: the
    real one, for a test in a faked world)."""
    cli = importlib.import_module("linux_game_benchmark.cli")

    def setup(newer, answer, outcome=None):
        calls = []
        result = getattr(su, outcome) if outcome else None  # here: the cli swallows an error raised inside the gate

        def perform_update(target, console, api_base_url):
            calls.append((target, api_base_url))
            return result
        def says(value):  # an exception is raised, not returned: no terminal (Abort), server not reachable
            def reply(*args, **kwargs):
                if isinstance(value, Exception):
                    raise value
                return value
            return reply
        monkeypatch.setattr("linux_game_benchmark.api.client.check_for_updates", says(newer))
        monkeypatch.setattr(cli.typer, "confirm", says(answer))
        if outcome:
            monkeypatch.setattr(su, "perform_update", perform_update)
        return calls
    return cli, setup


@pytest.mark.parametrize("newer, answer, outcome, exit_code", [
    ("0.1.50", True, "UPDATED", 0), ("0.1.50", True, "NOT_UPDATED", None),
    ("0.1.50", False, "UPDATED", 1), (None, True, "UPDATED", None),
    ("0.1.50", typer.Abort(), "UPDATED", None), (ConnectionError("down"), True, "UPDATED", None),
], ids=["updated-ends", "not-updated-goes-on", "declined-ends-with-1", "nothing-newer", "no-terminal", "server-unreachable"])
def test_upload_gate(cli_world, capsys, newer, answer, outcome, exit_code):
    cli, setup = cli_world
    calls = setup(newer, answer, outcome)
    if exit_code is None:
        cli.require_latest_version()  # returns: the upload goes on
    else:
        with pytest.raises(cli.typer.Exit) as stop:
            cli.require_latest_version()
        assert stop.value.exit_code == exit_code
    performed = isinstance(newer, str) and answer is True
    assert calls == ([(newer, settings.API_BASE_URL)] if performed else [])
    assert ("Please run the command again" in capsys.readouterr().out) == (performed and outcome == "UPDATED")


@pytest.mark.parametrize("returns, env, appimage, gui", [
    ([1, 2], "pipx", None, True), ([], "system", None, False), ([], "pipx", APP, False), ([1], "pipx-without-pipx", None, False),
], ids=["pipx-failed-gui", "nothing-to-run", "appimage", "pip-failed"])
def test_upload_gate_goes_on_with_the_hand_command(monkeypatch, tmp_path, su, cli_world, capsys, returns, env, appimage, gui):
    """The real perform_update behind the gate: what it could not do, the person is shown (AppImage: where to
    download) and the command goes on - nothing ends with exit 0 before the run."""
    cli, setup = cli_world
    setup(TARGET, True)
    set_world(monkeypatch, tmp_path, env, gui, appimage)
    monkeypatch.setattr(subprocess, "run", fake_run([(rc, "", SAME) for rc in returns], []))
    monkeypatch.setattr(su, "installed_version", lambda: OLD)  # nothing changed on disk
    cli.require_latest_version()  # returns: an Exit would fail the test
    out = capsys.readouterr().out
    assert "Please run the command again" not in out
    assert (appimage in out and f"{site_url(settings.API_BASE_URL)}/faq.html#install-gui" in out) if appimage \
        else update_info.manual_command(gui) in out  # [gui] and all, not eaten as a rich tag


@pytest.mark.parametrize("answer, outcome, runs", [
    (True, "UPDATED", False), (True, "NOT_UPDATED", True), (False, "UPDATED", True),
], ids=["updated-ends", "not-updated-goes-on", "declined-goes-on"])
def test_start_check_only_updated_ends_the_command(monkeypatch, cli_world, answer, outcome, runs):
    from typer.testing import CliRunner
    cli, setup = cli_world
    calls = setup("0.1.50", answer, outcome)
    monkeypatch.setattr("linux_game_benchmark.api.auth.logout", lambda: (True, "LOGGED-OUT"))
    result = CliRunner().invoke(cli.app, ["logout"])
    assert result.exit_code == 0 and ("LOGGED-OUT" in result.output) == runs
    assert calls == ([("0.1.50", settings.API_BASE_URL)] if answer else [])


@pytest.mark.parametrize("answer, outcome, exit_code", [
    (False, "UPDATED", 1), (True, "NOT_UPDATED", 5), (True, "UPDATED", 0),
], ids=["declined", "not-updated-goes-on", "updated"])
def test_benchmark_asks_the_gate_before_anything_else(monkeypatch, cli_world, answer, outcome, exit_code):
    """lgb benchmark itself calls the gate. The MangoHud check right after it ends with 5: the run went on."""
    from typer.testing import CliRunner
    cli, setup = cli_world
    calls = setup("0.1.50", answer, outcome)
    monkeypatch.setattr(cli.app.registered_callback, "callback", lambda: None)  # not the start-up check: the gate asks

    def run_goes_on():
        raise cli.typer.Exit(5)
    monkeypatch.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", run_goes_on)
    assert CliRunner().invoke(cli.app, ["benchmark", "1"]).exit_code == exit_code
    assert len(calls) == int(answer)
