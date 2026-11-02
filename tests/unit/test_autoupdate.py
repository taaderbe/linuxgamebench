"""autoupdate.py: when the program may update itself, which way it has, and the AppImage swap. Everything runs against a local
fake of the download folder (/downloads/...), real signatures from a throw-away key and shell scripts as AppImages: a failed
update must leave the old AppImage byte for byte as it was, with no temp file beside it."""

import hashlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import typer
from rich.console import Console

from linux_game_benchmark.config.settings import Settings, settings
from linux_game_benchmark.gui import update_info

IMAGE, TARGET, API = "LinuxGameBench-x86_64.AppImage", "0.1.51", "http://192.168.0.126:8000/api/v1"
GITHUB = "git+https://github.com/taaderbe/linuxgamebench.git"


def script(version, size=0, ok=True):
    """A fake AppImage: a shell script that answers `self-check` the way the real one does."""
    answer = f'echo "LGB-SELF-CHECK {version}"' if ok else "exit 1"
    return f'#!/bin/sh\n[ "$1" = self-check ] && {answer}\nexit 0\n'.encode() + b"#" * size


OLD, NEW = script("0.1.50"), script(TARGET)


@pytest.fixture
def au():
    return importlib.import_module("linux_game_benchmark.autoupdate")


@pytest.fixture
def su():
    return importlib.import_module("linux_game_benchmark.self_update")


# --- switch and kind of installation ---

OFF = {
    "stage-dev": lambda mp, au: mp.setenv("LGB_STAGE", "dev"), "stage-rc": lambda mp, au: mp.setenv("LGB_STAGE", "rc"),
    "stage-preprod": lambda mp, au: mp.setenv("LGB_STAGE", "preprod"), "stage-in-config": lambda mp, au: settings.set_stage("rc"),
    "api-url": lambda mp, au: mp.setenv("LGB_API_URL", "http://127.0.0.1:1/api/v1"),
    "opt-out-variable": lambda mp, au: mp.setenv("LGB_NO_AUTOUPDATE", "1"), "switch": lambda mp, au: au.set_enabled(False),
}


@pytest.mark.parametrize("how", [None, *OFF])
def test_enabled_only_on_prod_without_opt_out(au, lgb_home, monkeypatch, how):
    if how:
        OFF[how](monkeypatch, au)
    assert au.enabled() is (how is None)


def test_the_switch_lives_in_config_json_and_keeps_the_rest(au, lgb_home):
    assert au.switch_on() is True                                          # on unless somebody turned it off
    settings.set_stage("prod")
    au.set_enabled(False)
    saved = json.loads(settings.CONFIG_FILE.read_text())
    assert au.switch_on() is False and saved["autoupdate"] is False and saved["stage"] == "prod"
    au.set_enabled(True)
    assert au.switch_on() is True and json.loads(settings.CONFIG_FILE.read_text())["stage"] == "prod"


def fake_prefix(monkeypatch, tmp_path, source=None, pip_args=(), raw=None):
    """sys.prefix of a fake environment; pipx writes pipx_metadata.json into its venvs."""
    prefix = tmp_path / "venv"
    prefix.mkdir()
    if source is not None or raw is not None:
        (prefix / "pipx_metadata.json").write_text(raw if raw is not None else json.dumps(
            {"main_package": {"package": "linux-game-benchmark", "package_or_url": source, "pip_args": list(pip_args)}}))
    monkeypatch.setattr(sys, "prefix", str(prefix))


@pytest.mark.parametrize("appimage, source, pip_args, raw, kind", [
    (True, f"linux-game-benchmark @ {GITHUB}", (), None, "appimage"),               # $APPIMAGE wins, also inside a pipx venv
    (False, f"linux-game-benchmark @ {GITHUB}", (), None, "pipx"), (False, f"linux-game-benchmark[gui] @ {GITHUB}", (), None, "pipx"),
    (False, GITHUB, (), None, "pipx"),
    (False, "/home/u/src/linuxgamebench", (), None, "none"), (False, "/home/u/src/linuxgamebench", ("--editable",), None, "none"),
    (False, GITHUB, ("--editable",), None, "none"), (False, "git+https://github.com/someone/linuxgamebench.git", (), None, "none"),
    (False, None, (), "{}", "none"), (False, None, (), "not json", "none"), (False, None, (), None, "none"),
], ids=["appimage", "pipx-github", "pipx-github-gui", "pipx-github-bare", "pipx-folder", "pipx-folder-editable", "pipx-github-editable",
        "pipx-other-repo", "pipx-empty-metadata", "pipx-broken-metadata", "plain-venv"])
def test_install_kind(au, lgb_home, monkeypatch, tmp_path, appimage, source, pip_args, raw, kind):
    fake_prefix(monkeypatch, tmp_path, source, pip_args, raw)
    if appimage:
        monkeypatch.setenv("APPIMAGE", str(tmp_path / "App.AppImage"))
    assert au.install_kind() == kind


# --- failures wait longer each time, a success forgets them ---

def test_a_check_is_not_a_failure(au, lgb_home):
    au.note_check()
    assert isinstance(au.load_state(), dict) and (settings.CONFIG_DIR / "autoupdate.json").is_file()
    assert au.may_try(TARGET, time.time()) is True


@pytest.mark.parametrize("failures, hours", [(1, 1), (2, 6), (3, 24), (4, 24), (9, 24)])
def test_failures_wait_one_six_then_twenty_four_hours(au, lgb_home, failures, hours):
    for _ in range(failures):
        au.note_failure(TARGET)
    now = time.time()
    assert au.may_try(TARGET, now) is False
    assert au.may_try(TARGET, now + hours * 3600 - 120) is False and au.may_try(TARGET, now + hours * 3600 + 120) is True


def test_a_success_forgets_the_failures(au, rig, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    au.note_failure(TARGET)
    au.note_failure(TARGET)                                                # two failures: six hours
    now[0] += 7 * 3600
    rig.publish()
    assert rig.update().status == "swapped"
    au.note_failure(TARGET)                                                # the first one again: one hour, not twenty-four
    assert au.may_try(TARGET, now[0] + 2 * 3600) is True


CHILD = ("import sys\nfrom linux_game_benchmark import autoupdate\nwith autoupdate.update_lock() as got:\n"
         "    print(got, flush=True)\n    sys.stdin.readline()\n")


def test_only_one_process_updates(au, lgb_home):
    with au.update_lock() as first, au.update_lock() as second:
        assert (first, second) == (True, False)
    with au.update_lock() as again:
        assert again is True
    child = subprocess.Popen([sys.executable, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "LGB_CONFIG_DIR": str(settings.CONFIG_DIR)})
    try:
        assert child.stdout.readline().strip() == "True"
        with au.update_lock() as got:
            assert got is False                                            # another process is updating
        child.kill()
        child.wait()
        with au.update_lock() as got:
            assert got is True                                             # a dead process holds nothing
    finally:
        child.kill()


# --- the download folder and the AppImage swap ---

@pytest.fixture
def site():
    """The server's /downloads/ folder: files by name; `cut` ends the body early; `pause` holds the body back after that many
    bytes until `gate` is opened, and again after twice as many until `gate2` is."""
    s = types.SimpleNamespace(files={}, hits=[], cut=None, pause=None, first=threading.Event(), gate=threading.Event(),
                              gate2=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            s.hits.append(self.path)
            name = self.path.rsplit("/", 1)[-1]
            body = s.files.get(name)
            if body is None:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                if s.pause and name == IMAGE:
                    for gate in (s.gate, s.gate2):
                        self.wfile.write(body[:s.pause])
                        self.wfile.flush()
                        body = body[s.pause:]
                        s.first.set()
                        gate.wait(10)
                self.wfile.write(body[:s.cut] if s.cut is not None and name == IMAGE else body)
            except OSError:
                pass                                                       # the client went away (cancel)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    s.url = f"http://127.0.0.1:{server.server_port}"
    yield s
    s.gate.set()
    s.gate2.set()
    server.shutdown()


@pytest.fixture
def rig(au, lgb_home, site, signer, monkeypatch):
    """An AppImage in ~/Applications (v0.1.50), the fake download folder as the prod server, key "a" as the release key."""
    monkeypatch.setattr("linux_game_benchmark.signature.PUBLIC_KEY", signer.pub("a"))
    monkeypatch.setitem(Settings.STAGES, "prod", f"{site.url}/api/v1")
    app = lgb_home / "Applications" / "LinuxGameBench.AppImage"
    app.parent.mkdir()
    app.write_bytes(OLD)
    app.chmod(0o755)
    monkeypatch.setenv("APPIMAGE", str(app))
    r = types.SimpleNamespace(app=app, site=site)

    def publish(image=NEW, sig="good", sha="good"):
        site.files[IMAGE] = image
        if sha:
            site.files[IMAGE + ".sha256"] = f"{hashlib.sha256(image if sha == 'good' else b'other').hexdigest()}  {IMAGE}\n".encode()
        if sig:
            site.files[IMAGE + ".sig"] = signer.sign(image if sig == "good" else b"other").encode()
    r.publish = publish
    r.update = lambda cancel=None, **kw: au.update_appimage(TARGET, cancel or threading.Event(), **kw)

    def untouched():
        assert app.read_bytes() == OLD and sorted(p.name for p in app.parent.iterdir()) == [app.name]
    r.untouched = untouched
    return r


def test_update_swaps_the_app_and_nothing_else(au, rig, lgb_home):
    keep = {settings.AUTH_FILE: b'{"token": "x"}', lgb_home / "data/deck/queue/20261102/meta.json": b"{}"}
    for path, content in keep.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    rig.publish()
    with rig.app.open("rb") as running:                                                 # a session that runs the old program
        result = rig.update()
        assert running.read() == OLD                                                    # replaced, not overwritten: it is not disturbed
    assert result.status == "swapped" and rig.app.read_bytes() == NEW and os.access(rig.app, os.X_OK)
    assert [p.name for p in rig.app.parent.iterdir()] == [rig.app.name]                 # no temp file, no .bak
    assert {path: path.read_bytes() for path in keep} == keep                           # login and recordings are not touched


def test_keep_backup_keeps_the_old_app_and_notes_the_new_version(au, rig, lgb_home):
    rig.publish()
    pending = lgb_home / "pending"
    assert rig.update(keep_backup=True, pending=pending).status == "swapped"
    assert rig.app.with_name(rig.app.name + ".bak").read_bytes() == OLD and rig.app.read_bytes() == NEW
    assert pending.read_text().strip() == TARGET


def disk_full(mp):
    mp.setattr("shutil.disk_usage", lambda path: types.SimpleNamespace(total=2**30, used=2**30, free=0))
    mp.setattr(os, "statvfs", lambda path: types.SimpleNamespace(f_bavail=0, f_bfree=0, f_frsize=4096, f_bsize=4096, f_blocks=2**18,
                                                                 f_files=0, f_ffree=0))


FAILS = {   # what is wrong -> how the world looks (publish arguments, a function that changes the rest)
    "no-signature": (dict(sig=None), None), "no-sha256": (dict(sha=None), None),
    "wrong-signature": (dict(sig="other"), None), "wrong-sha256": (dict(sha="other"), None),
    "download-cut-off": ({}, lambda r, mp: setattr(r.site, "cut", len(NEW) // 2)),
    "server-down": ({}, lambda r, mp: mp.setitem(Settings.STAGES, "prod", "http://127.0.0.1:9/api/v1")),
    "disk-full": ({}, lambda r, mp: disk_full(mp)),
    "self-check-fails": (dict(image=script(TARGET, ok=False)), None), "self-check-says-older": (dict(image=script("0.1.49")), None),
    "not-a-program": (dict(image=b"\x7fELF not really"), None),
}


@pytest.mark.parametrize("case", FAILS)
def test_a_failed_update_leaves_the_old_app_as_it_was(au, rig, monkeypatch, case):
    publish_args, change = FAILS[case]
    rig.publish(**publish_args)
    if change:
        change(rig, monkeypatch)
    assert rig.update().status == "refused"
    rig.untouched()


def test_after_a_failure_the_next_try_waits(au, rig):
    assert rig.update().status == "refused"                                # nothing is published
    seen = len(rig.site.hits)
    rig.publish()
    assert rig.update().status == "waiting" and len(rig.site.hits) == seen and rig.app.read_bytes() == OLD


def test_a_second_updater_gets_busy(au, rig):
    rig.publish()
    with au.update_lock():
        assert rig.update().status == "busy"
    rig.untouched()


def test_cancel_stops_the_download_without_waiting_for_the_rest(au, rig, site):
    rig.publish(script(TARGET, size=3 * 2**20))
    site.pause = 2**20                                                     # one MiB arrives, then gate, one more, then gate2
    cancel, out = threading.Event(), []
    worker = threading.Thread(target=lambda: out.append(rig.update(cancel)))
    worker.start()
    assert site.first.wait(10)
    cancel.set()
    site.gate.set()                                                        # gate2 stays shut: the last MiB never comes
    worker.join(5)
    assert not worker.is_alive() and [r.status for r in out] == ["cancelled"]
    rig.untouched()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")
def test_a_folder_that_cannot_be_written_gets_a_hint_not_an_error(au, rig):
    rig.publish()
    rig.app.parent.chmod(0o555)
    try:
        first, second = rig.update(), rig.update()
    finally:
        rig.app.parent.chmod(0o755)
    assert first.status == second.status == "readonly"                     # not "waiting": it is no failure
    assert f"{rig.site.url}/faq.html#install-gui" in first.text and rig.app.read_bytes() == OLD


def test_temp_files_of_older_attempts_go_after_a_day(au, rig):
    rig.publish()
    old, fresh = rig.app.parent / ".lgb-download.old", rig.app.parent / ".lgb-download.fresh"
    for path in (old, fresh):
        path.write_bytes(b"x")
    os.utime(old, (time.time() - 2 * 86400,) * 2)
    assert rig.update().status == "swapped"
    assert not old.exists() and fresh.exists()


@pytest.mark.parametrize("missing", ["sig", "sha"])
def test_fetch_needs_signature_and_sha256_before_the_big_download(au, rig, missing):
    rig.publish(**{missing: None})
    with pytest.raises(au.UpdateRefused):
        au.fetch_appimage(TARGET, rig.app, threading.Event())
    assert IMAGE not in [hit.rsplit("/", 1)[-1] for hit in rig.site.hits]


def test_fetch_gives_a_verified_file_beside_the_app(au, rig):
    rig.publish()
    got = au.fetch_appimage(TARGET, rig.app, threading.Event())
    assert got.parent == rig.app.parent and got.name.startswith(".lgb-download.") and got.read_bytes() == NEW


def test_fetch_after_cancel_raises_cancelled(au, rig):
    rig.publish()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(au.UpdateCancelled):
        au.fetch_appimage(TARGET, rig.app, cancel)
    rig.untouched()


# --- the candidate must run, and must not be older than what it replaces ---

ENV_CLEAN = ('for v in PYTHONHOME LD_LIBRARY_PATH APPDIR APPIMAGE ARGV0 OWD; do [ -z "$(printenv $v)" ] || exit 1; done; '
             'echo "LGB-SELF-CHECK 0.1.51"')


@pytest.mark.parametrize("body, target, ok", [
    ('echo "LGB-SELF-CHECK 0.1.51"', "0.1.51", True), ('echo "LGB-SELF-CHECK 0.1.52"', "0.1.51", True),
    ('echo "LGB-SELF-CHECK 0.1.50"', "0.1.51", False), ('echo "LGB-SELF-CHECK 0.1.9"', "0.1.10", False),
    ('echo "LGB-SELF-CHECK 0.1.10"', "0.1.9", True), ('echo "LGB-SELF-CHECK abc"', "0.1.51", False),
    ("exit 1", "0.1.51", False), ("exit 0", "0.1.51", False), ('echo "hello"', "0.1.51", False),
    ('[ "$1" = self-check ] || exit 1; echo "LGB-SELF-CHECK 0.1.51"', "0.1.51", True), (ENV_CLEAN, "0.1.51", True),
], ids=["same", "newer", "older", "numeric-older", "numeric-newer", "no-version", "crash", "silent", "other-output", "gets-the-argument",
        "clean-environment"])
def test_self_check(au, lgb_home, monkeypatch, tmp_path, body, target, ok):
    for name in ("PYTHONHOME", "LD_LIBRARY_PATH", "APPDIR", "ARGV0", "OWD"):
        monkeypatch.setenv(name, "/from/the/appimage")
    monkeypatch.setenv("APPIMAGE", "/x/App.AppImage")
    candidate = tmp_path / "candidate"
    candidate.write_text(f"#!/bin/sh\n{body}\n")
    candidate.chmod(0o755)
    assert au.self_check(candidate, target) is ok


def test_self_check_of_something_that_cannot_run_is_false(au, lgb_home, tmp_path):
    (tmp_path / "junk").write_bytes(b"\x7fELF no")
    (tmp_path / "junk").chmod(0o755)
    assert au.self_check(tmp_path / "junk", TARGET) is False and au.self_check(tmp_path / "missing", TARGET) is False


# --- pipx: through self_update.perform_update, with the same lock and waiting time ---

@pytest.fixture
def pipx_world(au, su, lgb_home, monkeypatch):
    calls, out = [], io.StringIO()

    def run(outcome="UPDATED"):
        monkeypatch.setattr(su, "perform_update", lambda target, console, api_base_url: calls.append((target, api_base_url)) or getattr(su, outcome))
        return au.update_pipx(TARGET, Console(file=out, width=1000), API)
    return calls, out, run


def test_update_pipx_returns_what_perform_update_found(au, su, pipx_world):
    calls, out, run = pipx_world
    assert run("UPDATED") == su.UPDATED and calls == [(TARGET, API)]


def test_a_failed_pipx_update_waits_before_it_tries_again(au, su, pipx_world):
    calls, out, run = pipx_world
    assert run("NOT_UPDATED") == su.NOT_UPDATED and len(calls) == 1
    assert run("UPDATED") == su.NOT_UPDATED and len(calls) == 1             # not yet: the command is shown, nothing is run
    assert update_info.manual_command() in out.getvalue()


def test_pipx_update_stays_out_of_the_way_of_a_running_one(au, su, pipx_world):
    calls, out, run = pipx_world
    with au.update_lock():
        assert run("UPDATED") == su.NOT_UPDATED
    assert calls == [] and update_info.manual_command() in out.getvalue()


# --- starting the same command again, starting the background update ---

@pytest.mark.parametrize("argv0", ["absolute", "on-path"])
def test_restart_runs_the_same_command_again(au, lgb_home, monkeypatch, tmp_path, argv0):
    lgb = tmp_path / "bin" / "lgb"
    lgb.parent.mkdir()
    lgb.write_text("#!/bin/sh\n")
    lgb.chmod(0o755)
    monkeypatch.setenv("PATH", f"{lgb.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sys, "argv", [str(lgb) if argv0 == "absolute" else "lgb", "benchmark", "123", "--hud"])
    seen = []
    monkeypatch.setattr(os, "execv", lambda path, args: seen.append((path, list(args))))
    au.restart_same_command(TARGET)
    ((path, args),) = seen
    assert Path(path).samefile(lgb) and args[1:] == ["benchmark", "123", "--hud"] and os.environ["LGB_UPDATED_TO"] == TARGET


def test_restart_that_cannot_exec_asks_to_run_again_and_ends_with_0(au, lgb_home, monkeypatch, capsys):
    def refuse(path, args):
        raise OSError(8, "Exec format error")
    monkeypatch.setattr(os, "execv", refuse)
    with pytest.raises(typer.Exit) as stop:
        au.restart_same_command(TARGET)
    assert stop.value.exit_code == 0 and re.search(r"\brun\b.*\bagain\b", capsys.readouterr().out.lower())


def test_spawn_background_starts_the_app_detached(au, lgb_home, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: seen.append((list(cmd), kwargs)))
    au.spawn_background()
    assert seen == []                                                      # no $APPIMAGE, nothing to start
    monkeypatch.setenv("APPIMAGE", "/x/App.AppImage")
    au.spawn_background()
    ((cmd, kwargs),) = seen
    assert cmd == ["/x/App.AppImage", "autoupdate-run"] and kwargs["start_new_session"] is True
    assert all(kwargs[name] == subprocess.DEVNULL for name in ("stdin", "stdout", "stderr"))
