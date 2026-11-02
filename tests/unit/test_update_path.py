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
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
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

OURS = str(Path(update_info.__file__).resolve().parents[2])  # $APPDIR of an AppImage this code runs from

def test_pipx_install_gets_copy_command(monkeypatch, tmp_path):
    set_world(monkeypatch, tmp_path, "pipx")  # the pipx environment is no longer assumed, it is recognised
    how = update_instructions("https://linuxgamebench.com/api/v1", env={})
    assert how.kind == "pipx"
    assert how.copy_text == PIPX_COMMAND and PIPX_COMMAND in how.text
    assert how.open_url is None


@pytest.mark.parametrize("appdir", [{}, {"APPDIR": ""}, {"APPDIR": "/tmp/.mount_OtherApp"}], ids=["no-appdir", "empty-appdir", "foreign-appdir"])
def test_a_foreign_appimage_is_not_named_and_pipx_stays_the_way(monkeypatch, tmp_path, appdir):
    """A terminal inside another AppImage hands its $APPIMAGE to our pipx `lgb`: that file is not ours to tell anybody to replace."""
    set_world(monkeypatch, tmp_path, "pipx")
    how = update_instructions(API, env={"APPIMAGE": "/opt/Other/Other.AppImage", **appdir})
    assert how.kind == "pipx" and how.copy_text == PIPX_COMMAND and how.open_url is None
    assert "Other" not in how.text


def test_appimage_gets_download_page():
    how = update_instructions("https://linuxgamebench.com/api/v1",
                              env={"APPIMAGE": "/home/user/Apps/LinuxGameBench-x86_64.AppImage", "APPDIR": OURS})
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
    if pipx_env:  # as pipx writes it for an install from GitHub
        (prefix / "pipx_metadata.json").write_text(json.dumps(
            {"main_package": {"package": "linux-game-benchmark", "package_or_url": update_info.install_spec(gui), "pip_args": []}}))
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
    monkeypatch.delenv("APPDIR", raising=False)
    if appimage:
        monkeypatch.setenv("APPIMAGE", appimage)
        monkeypatch.setenv("APPDIR", OURS)


class Done:
    """What subprocess.run and subprocess.Popen give back for a step that has run: nothing hangs."""
    pid = 2**22 + 1  # no such process

    def __init__(self, returncode, stdout):
        self.returncode, self.stdout, self.stderr = returncode, stdout, ""

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def communicate(self, *args, **kwargs):
        return self.stdout, self.stderr

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_run(replies, calls, state=None):
    """Like subprocess.run and subprocess.Popen: records the command (and its keyword arguments in run.kwargs), answers
    (return code or exception, stdout, version left behind). stdout comes back only when it was captured as text."""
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
        return Done(rc, out if kwargs.get("capture_output") and kwargs.get("text") else None)
    run.kwargs = []
    return run


def patch_steps(monkeypatch, runner):
    """The steps of an update run through the fake, whether the code starts them with Popen or with run."""
    monkeypatch.setattr(subprocess, "run", runner)
    monkeypatch.setattr(subprocess, "Popen", runner)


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


def run_update(monkeypatch, tmp_path, su, env, steps, gui=False, appimage=None, old=OLD, real_steps=False):
    """perform_update in the faked world, 40 columns wide; returns (result, commands, their keyword arguments,
    output, version left behind, commands done when the version was read)."""
    from rich.console import Console
    from linux_game_benchmark import __version__
    assert old != __version__  # the installed files decide, not the code that happens to run
    set_world(monkeypatch, tmp_path, env, gui, appimage)
    calls, state, reads = [], {"version": old}, []
    runner = fake_run([(rc, "", v) for rc, v in steps], calls, state)
    if not real_steps:
        patch_steps(monkeypatch, runner)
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
    assert all(k.get("start_new_session") for k in kwargs)  # its own process group: a step that hangs can be ended with its children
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


def write_step(tmp_path, body):
    """A fake `pipx` on a PATH of its own: a shell script, the leader of its step's process group, which writes its pid to
    leader.pid. In `body`: {py} is a Python, {child} and {mark} are files a child writes its pid and notes to."""
    script = tmp_path / "bin" / "pipx"
    script.parent.mkdir(exist_ok=True)
    text = f'#!/bin/sh\necho $$ > "{tmp_path / "leader.pid"}"\n' + body
    script.write_text(text.replace("{py}", sys.executable).replace("{child}", str(tmp_path / "child.pid")).replace("{mark}", str(tmp_path / "mark")))
    script.chmod(0o755)
    return script


def pids(tmp_path):
    return [int((tmp_path / name).read_text()) for name in ("leader.pid", "child.pid")]


SLEEPER = """'import os,sys,time; open(sys.argv[1], "w").write(str(os.getpid())); time.sleep(3141)' "{child}"\n"""


def test_a_step_that_hangs_is_interrupted_with_its_children_and_the_update_does_not_block(monkeypatch, tmp_path, su, gone):
    """UPDATE_TIMEOUT over: SIGINT to the whole group first (pip rolls back on it), the person gets the hand command."""
    for module in (su, importlib.import_module("linux_game_benchmark.autoupdate")):
        monkeypatch.setattr(module, "UPDATE_TIMEOUT", 0.5, raising=False)
    script = write_step(tmp_path, 'trap \'echo int >> "{mark}"; exit 130\' INT\n"{py}" -c ' + SLEEPER)     # the Python: a child of the step
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    previous = signal.signal(signal.SIGALRM, lambda *args: (_ for _ in ()).throw(TimeoutError("the update did not come back")))
    signal.alarm(20)  # a step nobody ends would hold the test for ever
    try:
        result, calls, kwargs, out, left, reads = run_update(monkeypatch, tmp_path, su, "pipx", [], real_steps=True)
        assert result == su.NOT_UPDATED and "Update with this command" in out and "int" in (tmp_path / "mark").read_text()
        assert all(gone(pid) for pid in pids(tmp_path))                           # the group of this step: no search over the machine
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_sigint_reaches_the_whole_group_so_pip_can_roll_back(monkeypatch, tmp_path, su, gone):
    monkeypatch.setattr(su, "GRACE_SECONDS", 3.0)
    handler = ("'import os,signal,sys,time\ndef stop(*a):\n    open(sys.argv[2], \"a\").write(\"child\\n\")\n    sys.exit(0)\n"
               "signal.signal(signal.SIGINT, stop)\nopen(sys.argv[1], \"w\").write(str(os.getpid()))\ntime.sleep(3141)' \"{child}\" \"{mark}\"\n")
    script = write_step(tmp_path, 'trap \'echo leader >> "{mark}"; exit 130\' INT\n"{py}" -c ' + handler)
    began = time.monotonic()
    assert su._run_step([str(script)], time.monotonic() + 1.0) is False
    assert sorted((tmp_path / "mark").read_text().split()) == ["child", "leader"]     # the child itself got the signal, not only the shell
    assert all(gone(pid) for pid in pids(tmp_path))
    assert time.monotonic() - began < su.GRACE_SECONDS                      # a group that has ended is not waited for until the grace time is over


@pytest.mark.parametrize("leader", ["ends", "ignores"], ids=["leader-ends-on-sigint", "leader-ignores-sigint"])
def test_a_step_is_ended_with_everything_it_started_after_the_grace_time(monkeypatch, tmp_path, su, gone, leader):
    """A child that ignores SIGINT must not outlive the update, whether or not the group leader is still there (clarification 8)."""
    monkeypatch.setattr(su, "GRACE_SECONDS", 1.0)
    ignoring = ("'import os,signal,sys,time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\nopen(sys.argv[1], \"w\").write(str(os.getpid()))\n"
                "time.sleep(3141)' \"{child}\" &\nwait\n")
    script = write_step(tmp_path, ("trap 'exit 130' INT" if leader == "ends" else "trap '' INT") + '\n"{py}" -c ' + ignoring)
    assert su._run_step([str(script)], time.monotonic() + 1.0) is False
    assert all(gone(pid, 6) for pid in pids(tmp_path))


def test_the_cancel_button_ends_a_running_step_like_the_time_limit(monkeypatch, tmp_path, su, gone):
    monkeypatch.setattr(su, "GRACE_SECONDS", 2.0)
    script = write_step(tmp_path, '"{py}" -c ' + SLEEPER)
    timer = threading.Timer(0.8, su.STOP.set)
    timer.start()
    began = time.monotonic()
    try:
        assert su._run_step([str(script)], time.monotonic() + 20) is False
        assert time.monotonic() - began < 10                                      # long before the 20 s of the time limit
    finally:
        timer.cancel()
        su.STOP.clear()
    assert all(gone(pid) for pid in pids(tmp_path))


def test_after_a_step_that_had_to_be_ended_no_further_step_starts(monkeypatch, tmp_path, su):
    ran = []
    monkeypatch.setattr(su, "_run_step", lambda step, deadline: ran.append(step) or False)
    result = run_update(monkeypatch, tmp_path, su, "pipx", [(0, SAME), (0, SAME)])[0]
    assert result == su.NOT_UPDATED and ran == [UP]                               # `pipx upgrade` timed out: no `pipx install --force` on top


COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_rollback_installs_the_commit_from_before_the_update_in_a_group_of_its_own(monkeypatch, tmp_path, su):
    set_world(monkeypatch, tmp_path, "pipx", gui=True)
    calls = []
    patch_steps(monkeypatch, runner := fake_run([(0, "", SAME), (1, "", SAME)], calls))
    assert bool(su.rollback(COMMIT, True)) is True and bool(su.rollback(COMMIT, False)) is False
    assert calls == [["pipx", "install", "--force", f"{GUI_SPEC}@{COMMIT}"],
                     ["pipx", "install", "--force", f"{update_info.install_spec(False)}@{COMMIT}"]]
    assert all(kwargs.get("start_new_session") for kwargs in runner.kwargs)


def test_the_cancel_button_does_not_stop_a_rollback(monkeypatch, tmp_path, su):
    """Half a way back is the worst place to be: Cancel ends the update, never the repair of a version that does not start."""
    set_world(monkeypatch, tmp_path, "pipx", gui=False)
    calls = []
    patch_steps(monkeypatch, fake_run([(0, "", SAME)], calls))
    su.STOP.set()
    try:
        assert bool(su.rollback(COMMIT, False)) is True
    finally:
        su.STOP.clear()
    assert len(calls) == 1


def test_a_rollback_that_hangs_is_ended_after_the_time_limit(monkeypatch, tmp_path, su, gone):
    monkeypatch.setattr(su, "UPDATE_TIMEOUT", 0.5)
    monkeypatch.setattr(su, "GRACE_SECONDS", 1.0)
    script = write_step(tmp_path, 'sleep 3141 &\necho $! > "{child}"\nwait\n')
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    previous = signal.signal(signal.SIGALRM, lambda *args: (_ for _ in ()).throw(TimeoutError("the rollback did not come back")))
    signal.alarm(20)  # a rollback nobody ends would hold the test for ever
    try:
        began = time.monotonic()
        assert not su.rollback(COMMIT, False) and time.monotonic() - began < 15
        assert all(gone(pid) for pid in pids(tmp_path))
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@pytest.fixture
def cli_world(monkeypatch, su, lgb_home):
    """The cli with a newer version announced (never ask PROD). `kind` and `outcome` replace every way to update by a recorder
    (seen.order: what was done in which order); kind=None leaves the real ones. Asking a question is recorded, never answered."""
    cli = importlib.import_module("linux_game_benchmark.cli")
    au = importlib.import_module("linux_game_benchmark.autoupdate")

    def setup(newer, kind=None, outcome="UPDATED"):
        seen = types.SimpleNamespace(checks=[], asked=[], pipx=[], restart=[], spawn=[], manual=[], image=[], order=[])

        def check(self):
            seen.checks.append(1)
            if isinstance(newer, Exception):
                raise newer
            return newer

        def record(name, into, result=None):
            def call(*args, **kwargs):
                into.append((args, kwargs))
                seen.order.append(name)
                return result
            return call
        monkeypatch.setattr(BenchmarkAPIClient, "check_for_updates", check)
        monkeypatch.setattr(cli.typer, "confirm", record("asked", seen.asked, True))
        if kind:
            for name, into, result in (("update_pipx", seen.pipx, getattr(su, outcome)), ("restart_same_command", seen.restart, None),
                                       ("spawn_background", seen.spawn, None), ("show_manual", seen.manual, None),
                                       ("update_appimage", seen.image, au.Result("swapped", ""))):
                monkeypatch.setattr(au, name, record(name, into, result))
            monkeypatch.setattr(au, "install_kind", lambda: kind)
        return seen
    return cli, setup


OFF = {  # what turns the automatic update off
    "switch": lambda mp: importlib.import_module("linux_game_benchmark.autoupdate").set_enabled(False),
    "variable": lambda mp: mp.setenv("LGB_NO_AUTOUPDATE", "1"), "stage": lambda mp: mp.setenv("LGB_STAGE", "dev"),
    "api-url": lambda mp: mp.setenv("LGB_API_URL", "http://127.0.0.1:1/api/v1"),
}


def mangohud_check_ends_the_run():
    raise typer.Exit(5)


def args_of(call):
    """The first argument of a recorded call, however it was passed."""
    args, kwargs = call
    return args[0] if args else next(iter(kwargs.values()))


@pytest.mark.parametrize("kind, off, outcome, updated_to, pipx, restart, manual", [
    ("pipx", None, "UPDATED", None, 1, 1, 0), ("pipx", None, "NOT_UPDATED", None, 1, 0, 0), ("pipx", None, "UPDATED", TARGET, 0, 0, None),
    ("pipx", "switch", "UPDATED", None, 0, 0, 0), ("pipx", "variable", "UPDATED", None, 0, 0, 0), ("pipx", "stage", "UPDATED", None, 0, 0, 1),
    ("pipx", "api-url", "UPDATED", None, 0, 0, 1), ("none", None, "UPDATED", None, 0, 0, 1), ("appimage", "switch", "UPDATED", None, 0, 0, 0),
], ids=["pipx-updated-restarts", "pipx-not-updated-goes-on", "pipx-already-restarted-once", "pipx-switch-off", "pipx-variable", "pipx-stage",
        "pipx-api-url", "no-way-to-update", "appimage-switch-off"])
def test_upload_gate_asks_nothing_and_never_ends_the_command(monkeypatch, cli_world, kind, off, outcome, updated_to, pipx, restart, manual):
    cli, setup = cli_world
    seen = setup(TARGET, kind, outcome)
    if off:
        OFF[off](monkeypatch)
    if updated_to:
        monkeypatch.setenv("LGB_UPDATED_TO", updated_to)  # the command was started again by the update: no second try
    cli.require_latest_version()  # returns: no question, no Exit(1), the upload goes on
    assert seen.asked == [] and seen.image == [] and seen.spawn == []
    assert (seen.checks == []) is (off in ("switch", "variable"))  # off: not even the question to the server (clarification 3)
    assert [args_of(call) for call in seen.pipx] == [TARGET] * pipx and [args_of(call) for call in seen.restart] == [TARGET] * restart
    assert manual is None or len(seen.manual) == manual  # the way to do it by hand is shown when nothing is done


@pytest.mark.parametrize("newer", [None, ConnectionError("down")], ids=["nothing-newer", "server-unreachable"])
def test_upload_gate_with_nothing_to_do_changes_nothing(cli_world, newer):
    cli, setup = cli_world
    seen = setup(newer, "pipx")
    cli.require_latest_version()
    assert [seen.asked, seen.pipx, seen.restart, seen.spawn, seen.manual, seen.image] == [[]] * 6


@pytest.mark.parametrize("returns, env, appimage, gui", [
    ([1, 2], "pipx", None, True), ([], "system", None, False), ([], "pipx", APP, False), ([1], "pipx-without-pipx", None, False),
], ids=["pipx-failed-gui", "nothing-to-run", "appimage-other-stage", "pip-failed"])
def test_upload_gate_goes_on_with_the_hand_command(monkeypatch, tmp_path, su, cli_world, capsys, returns, env, appimage, gui):
    """The real way behind the gate: what it could not do, the person is shown (AppImage: where to download) and the command
    goes on - nothing ends with exit 0 before the run."""
    cli, setup = cli_world
    setup(TARGET)
    set_world(monkeypatch, tmp_path, env, gui, appimage)
    if appimage:
        OFF["stage"](monkeypatch)  # on another stage it never updates itself: the download instructions are all there is
    patch_steps(monkeypatch, fake_run([(rc, "", SAME) for rc in returns], []))
    monkeypatch.setattr(su, "installed_version", lambda: OLD)  # nothing changed on disk
    cli.require_latest_version()  # returns: an Exit would fail the test
    out = capsys.readouterr().out
    assert "Please run the command again" not in out
    assert (appimage in out and f"{site_url(settings.API_BASE_URL)}/faq.html#install-gui" in out) if appimage \
        else update_info.manual_command(gui) in out  # [gui] and all, not eaten as a rich tag


@pytest.fixture
def logout_world(monkeypatch, cli_world):
    from typer.testing import CliRunner
    cli, setup = cli_world
    monkeypatch.setattr("linux_game_benchmark.api.auth.logout", lambda: (True, "LOGGED-OUT"))
    return lambda *args: CliRunner().invoke(cli.app, list(args)), setup


@pytest.mark.parametrize("kind, off, spawn, manual, hint", [
    ("appimage", None, 1, 0, False), ("pipx", None, 0, 0, True), ("pipx", "switch", 0, 0, False), ("appimage", "variable", 0, 0, False),
    ("pipx", "stage", 0, 1, False), ("none", None, 0, 1, False),
], ids=["appimage-updates-in-the-background", "pipx-waits-for-the-next-benchmark", "pipx-switch-off", "appimage-variable", "pipx-stage",
        "no-way-to-update"])
def test_start_check_tells_but_never_asks_and_the_command_runs(monkeypatch, logout_world, kind, off, spawn, manual, hint):
    run, setup = logout_world
    seen = setup(TARGET, kind)
    if off:
        OFF[off](monkeypatch)
    result = run("logout")
    assert result.exit_code == 0 and "LOGGED-OUT" in result.output
    assert seen.asked == [] and seen.pipx == [] and seen.restart == [] and seen.image == []  # nothing downloaded in this run
    assert (len(seen.spawn), len(seen.manual)) == (spawn, manual)
    assert ("next lgb benchmark" in result.output) is hint
    assert (seen.checks == []) is (off in ("switch", "variable"))  # off: the server is not even asked (clarification 3)


@pytest.mark.parametrize("argv, checks", [(["deck", "--help"], 0), (["self-check"], 0), (["autoupdate-run"], 1), (["benchmark", "1"], 1)])
def test_start_check_skips_deck_self_check_autoupdate_run_and_benchmark(monkeypatch, logout_world, argv, checks):
    run, setup = logout_world
    seen = setup(TARGET, "pipx")
    monkeypatch.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", mangohud_check_ends_the_run)
    run(*argv)
    assert len(seen.checks) == checks and seen.manual == [] and seen.asked == []  # the command itself may ask once; the start-up check not


def test_autoupdate_run_updates_to_what_the_server_announces(logout_world):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    assert run("autoupdate-run").exit_code == 0 and [args_of(call) for call in seen.image] == [TARGET]
    seen = setup(None, "appimage")
    assert run("autoupdate-run").exit_code == 0 and seen.image == []


@pytest.mark.parametrize("off", OFF)
def test_autoupdate_run_asks_nothing_when_the_update_is_off(monkeypatch, logout_world, off):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    OFF[off](monkeypatch)
    assert run("autoupdate-run").exit_code == 0 and seen.checks == [] and seen.image == []


# --- the Deck service owns the update of its device (clarification 2) ---

SERVICE = "The background service updates this device."


def test_with_the_service_the_start_check_loads_and_swaps_nothing_and_says_who_does(logout_world, service_guard):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    service_guard()
    result = run("logout")
    assert result.exit_code == 0 and "LOGGED-OUT" in result.output and SERVICE in result.output
    assert [seen.spawn, seen.image, seen.pipx, seen.restart, seen.manual, seen.asked] == [[]] * 6


@pytest.mark.parametrize("with_ctx", [True, False])
def test_with_the_service_the_gate_loads_and_swaps_nothing_and_the_run_goes_on(cli_world, service_guard, capsys, with_ctx):
    cli, setup = cli_world
    seen = setup(TARGET, "appimage")
    closing = []
    service_guard()
    cli.require_latest_version(types.SimpleNamespace(call_on_close=closing.append) if with_ctx else None)
    assert SERVICE in capsys.readouterr().out and closing == []
    assert [seen.spawn, seen.image, seen.pipx, seen.restart, seen.manual, seen.asked] == [[]] * 6


def test_with_the_service_benchmark_runs_without_an_update_after_it(monkeypatch, logout_world, service_guard):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    service_guard()

    def run_goes_on():
        seen.order.append("run")
        raise typer.Exit(5)
    monkeypatch.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", run_goes_on)
    result = run("benchmark", "1")
    assert result.exit_code == 5 and SERVICE in result.output and seen.order == ["run"] and seen.spawn == [] and seen.image == []


def test_with_the_service_autoupdate_run_loads_and_swaps_nothing(logout_world, service_guard):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    service_guard()
    assert run("autoupdate-run").exit_code == 0 and seen.image == [] and seen.spawn == []


def test_without_the_guard_file_the_commands_update_as_before(logout_world):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    result = run("logout")
    assert SERVICE not in result.output and len(seen.spawn) == 1
    assert run("autoupdate-run").exit_code == 0 and len(seen.image) == 1


# --- the update through the person's own start (idea 021, round 3 edges) ---

@pytest.mark.parametrize("told, shown", [("current", True), ("9.9.9", False)], ids=["the-version-we-are", "another-version"])
def test_the_gate_tells_once_that_it_was_started_again_by_the_update_and_never_tries_twice(monkeypatch, cli_world, capsys, told, shown):
    cli, setup = cli_world
    seen = setup(TARGET, "pipx")
    version = settings.CLIENT_VERSION if told == "current" else told
    monkeypatch.setenv("LGB_UPDATED_TO", version)
    cli.require_latest_version()
    assert ("LGB_UPDATED_TO" not in os.environ) and (f"Updated to v{version}" in capsys.readouterr().out) is shown
    assert seen.pipx == [] and seen.restart == [] and len(seen.manual) == 1        # the hand command, no second try


@pytest.mark.parametrize("kind", ["pipx", "none"])
def test_autoupdate_run_updates_only_an_appimage(logout_world, kind):
    run, setup = logout_world
    seen = setup(TARGET, kind)
    assert run("autoupdate-run").exit_code == 0 and seen.image == [] and seen.pipx == [] and seen.spawn == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("where", ["start-check", "gate"])
def test_an_appimage_that_cannot_be_replaced_gets_the_link_and_no_download(monkeypatch, tmp_path, logout_world, appimage_env, capsys, where):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    folder = tmp_path / "Locked"
    folder.mkdir()
    (folder / "App.AppImage").write_bytes(b"x")
    appimage_env(folder / "App.AppImage")
    closing = []
    folder.chmod(0o555)
    try:
        if where == "start-check":
            out = run("logout").output
        else:
            importlib.import_module("linux_game_benchmark.cli").require_latest_version(types.SimpleNamespace(call_on_close=closing.append))
            out = capsys.readouterr().out
    finally:
        folder.chmod(0o755)
    assert f"{site_url(settings.API_BASE_URL)}/faq.html#install-gui" in out.replace("\n", "") and "Downloading" not in out
    assert seen.spawn == [] and closing == []


@pytest.mark.parametrize("where", ["start-check", "gate"])
def test_an_appimage_that_can_be_replaced_says_what_happens(tmp_path, logout_world, appimage_env, capsys, where):
    run, setup = logout_world
    seen = setup(TARGET, "appimage")
    (tmp_path / "App.AppImage").write_bytes(b"x")
    appimage_env(tmp_path / "App.AppImage")
    closing = []
    if where == "start-check":
        out = run("logout").output
        assert len(seen.spawn) == 1
    else:
        importlib.import_module("linux_game_benchmark.cli").require_latest_version(types.SimpleNamespace(call_on_close=closing.append))
        out = capsys.readouterr().out
        assert len(closing) == 1 and seen.spawn == []                              # started when the command is over, not before
    assert f"Downloading v{TARGET} in the background, active on the next start" in out


def test_self_check_prints_its_version(logout_world):
    from linux_game_benchmark import __version__
    run, setup = logout_world
    setup(TARGET, "appimage")
    result = run("self-check")
    assert result.exit_code == 0 and f"LGB-SELF-CHECK {__version__}" in result.output.splitlines()


@pytest.mark.parametrize("kind, outcome, order", [
    ("pipx", "UPDATED", ["update_pipx", "restart_same_command", "run"]), ("pipx", "NOT_UPDATED", ["update_pipx", "run"]),
    ("appimage", "UPDATED", ["run", "spawn_background"]),
], ids=["pipx-updated-restarts-first", "pipx-not-updated-goes-on", "appimage-updates-after-the-run"])
def test_benchmark_asks_the_gate_before_anything_else(monkeypatch, logout_world, kind, outcome, order):
    """lgb benchmark calls the gate once. The MangoHud check right after it ends with 5: the run went on. An AppImage is
    never replaced while the command runs, only when it is over."""
    run, setup = logout_world
    seen = setup(TARGET, kind, outcome)

    def run_goes_on():
        seen.order.append("run")
        raise typer.Exit(5)
    monkeypatch.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", run_goes_on)
    assert run("benchmark", "1").exit_code == 5
    assert seen.order == order and len(seen.checks) == 1 and seen.asked == [] and seen.image == []


def test_benchmark_holds_the_benchmark_lock_while_it_runs(monkeypatch, logout_world, lock_state):
    """The command stops at "Game not found", right after the library scan: the lock is held there and let go at the end."""
    run, setup = logout_world
    setup(None)
    seen = []

    class Scanner:
        def scan(self):
            seen.append(lock_state())
            return []

        def get_game_by_id(self, app_id):
            return None
    monkeypatch.setattr("linux_game_benchmark.steam.library_scanner.SteamLibraryScanner", Scanner)
    monkeypatch.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", lambda: {"installed": True})
    assert run("benchmark", "1").exit_code == 1
    assert seen == ["held free"] and lock_state() == "free free"


def test_readme_tells_how_to_turn_the_update_off_and_is_no_longer_experimental():
    readme = (Path(__file__).parents[2] / "README.md").read_text()
    assert "lgb config autoupdate off" in readme and "LGB_NO_AUTOUPDATE=1" in readme and "(experimental)" not in readme.lower()


def test_config_switches_autoupdate_and_keeps_the_stage_option(logout_world):
    from linux_game_benchmark.autoupdate import switch_on
    run, setup = logout_world
    setup(None)
    assert run("config", "autoupdate", "off").exit_code == 0 and switch_on() is False
    assert re.search(r"auto-?update\W+off", run("config").output, re.I)
    assert run("config", "autoupdate", "on").exit_code == 0 and switch_on() is True
    assert re.search(r"auto-?update\W+on", run("config").output, re.I)
    assert run("config", "autoupdate", "maybe").exit_code != 0 and switch_on() is True
    assert run("config", "--stage", "rc").exit_code == 0 and settings.CURRENT_STAGE == "rc"
