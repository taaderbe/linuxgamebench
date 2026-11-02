"""autoupdate.py: when the program may update itself, which way it has, and the AppImage swap. Everything runs against a local
fake of the download folder (/downloads/...), real signatures from a throw-away key and shell scripts as AppImages: a failed
update must leave the old AppImage byte for byte as it was, with no temp file beside it."""

import hashlib
import fcntl
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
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


@pytest.mark.parametrize("how", [None, *OFF])
def test_the_version_is_asked_unless_the_person_turned_updating_off(au, lgb_home, monkeypatch, how):
    """Off is no question at all, not even to say "there is a new version" (clarification 3); a test stage or a build with its own
    server asks as before."""
    if how:
        OFF[how](monkeypatch, au)
    assert au.asks_for_version() is (how not in ("switch", "opt-out-variable"))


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
    ("own", f"linux-game-benchmark @ {GITHUB}", (), None, "appimage"),   # $APPIMAGE and an $APPDIR that holds this code win, also in a pipx venv
    ("foreign-appdir", None, (), None, "none"), ("no-appdir", None, (), None, "none"),     # a child of another AppImage inherits APPIMAGE
    (False, f"linux-game-benchmark @ {GITHUB}", (), None, "pipx"), (False, f"linux-game-benchmark[gui] @ {GITHUB}", (), None, "pipx"),
    (False, GITHUB, (), None, "pipx"),
    (False, "/home/u/src/linuxgamebench", (), None, "none"), (False, "/home/u/src/linuxgamebench", ("--editable",), None, "none"),
    (False, GITHUB, ("--editable",), None, "none"), (False, "git+https://github.com/someone/linuxgamebench.git", (), None, "none"),
    (False, None, (), "{}", "none"), (False, None, (), "not json", "none"), (False, None, (), None, "none"),
], ids=["appimage", "foreign-appimage-with-its-appdir", "foreign-appimage-without-appdir", "pipx-github", "pipx-github-gui", "pipx-github-bare", "pipx-folder", "pipx-folder-editable", "pipx-github-editable",
        "pipx-other-repo", "pipx-empty-metadata", "pipx-broken-metadata", "plain-venv"])
def test_install_kind(au, lgb_home, appimage_env, monkeypatch, tmp_path, appimage, source, pip_args, raw, kind):
    fake_prefix(monkeypatch, tmp_path, source, pip_args, raw)
    if appimage == "own":
        appimage_env(tmp_path / "App.AppImage")
    elif appimage:
        monkeypatch.setenv("APPIMAGE", str(tmp_path / "App.AppImage"))
        if appimage == "foreign-appdir":
            monkeypatch.setenv("APPDIR", str(tmp_path / "other.AppDir"))
    assert au.install_kind() == kind


# --- an AppImage is ours only when this code runs from it (clarification 1) ---

def module_folder():
    import linux_game_benchmark
    return Path(linux_game_benchmark.__file__).resolve().parents[1]


@pytest.mark.parametrize("appdir", ["same", "link", "parent", "string-prefix", "foreign", "unset", "empty"],
                         ids=["our-folder", "a-link-to-our-folder", "a-folder-above-ours", "a-name-that-only-starts-like-ours", "another-appimage",
                              "no-appdir", "empty-appdir"])
def test_own_appimage_needs_an_appdir_that_holds_this_code(au, lgb_home, monkeypatch, tmp_path, appdir):
    """A child of a foreign AppImage inherits its $APPIMAGE. The file is ours only when $APPDIR is the folder we run from."""
    here = module_folder()
    (tmp_path / "link").symlink_to(here)
    app = tmp_path / "Mine.AppImage"
    app.write_bytes(OLD)
    monkeypatch.setenv("APPIMAGE", str(app))
    value = {"same": str(here), "link": str(tmp_path / "link"), "parent": str(here.parent), "string-prefix": str(here)[:-1],
             "foreign": str(tmp_path / "other.AppDir"), "empty": ""}.get(appdir)
    if value is not None:
        monkeypatch.setenv("APPDIR", value)
    ours = appdir in ("same", "link", "parent")
    assert (au.own_appimage() == app) if ours else (au.own_appimage() is None)
    assert au.install_kind() == ("appimage" if ours else "none")


def test_an_appimage_that_is_started_through_a_link_is_replaced_where_it_really_is(au, rig, tmp_path, appimage_env):
    link = tmp_path / "Link.AppImage"
    link.symlink_to(rig.app)
    appimage_env(link)
    assert au.own_appimage() == rig.app.resolve()
    rig.publish()
    assert rig.update().status == "swapped" and link.is_symlink() and rig.app.read_bytes() == NEW


def test_without_an_appimage_there_is_none_of_ours(au, lgb_home, monkeypatch):
    monkeypatch.setenv("APPDIR", str(module_folder()))
    assert au.own_appimage() is None and au.install_kind() == "none"


@pytest.mark.parametrize("appdir", ["foreign", "unset"])
def test_a_foreign_appimage_is_never_replaced_started_or_warned_about(au, rig, monkeypatch, tmp_path, appdir):
    """We run inside something that started from another AppImage: its file is not ours to replace, neither now nor in the
    background, and its folder is not ours to complain about."""
    rig.publish()
    other = tmp_path / "Other" / "Other.AppImage"
    other.parent.mkdir()
    other.write_bytes(OLD)
    other.chmod(0o555)
    other.parent.chmod(0o555)
    monkeypatch.setenv("APPIMAGE", str(other))
    if appdir == "foreign":
        monkeypatch.setenv("APPDIR", str(tmp_path / "other.AppDir"))
    else:
        monkeypatch.delenv("APPDIR")
    started, real = [], subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *args, **kwargs: started.append(cmd) or real(cmd, *args, **kwargs))
    try:
        result = rig.update()
        au.spawn_background()
        hint = au.readonly_hint(TARGET)
    finally:
        other.parent.chmod(0o755)
    assert result.status != "swapped" and not hint and not any("Other.AppImage" in str(cmd) for cmd in started)
    assert other.read_bytes() == OLD and sorted(p.name for p in other.parent.iterdir()) == ["Other.AppImage"]
    assert IMAGE not in [hit.rsplit("/", 1)[-1] for hit in rig.site.hits]         # not even downloaded
    assert rig.app.read_bytes() == OLD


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


def test_the_failures_are_counted_per_version(au, lgb_home):
    au.note_failure(TARGET)
    au.note_failure(TARGET)                                                # two failures of this release: six hours
    assert au.may_try("0.1.52", time.time()) is True                       # a newer release starts from scratch
    au.note_failure("0.1.52")
    now = time.time()
    assert au.may_try("0.1.52", now) is False and au.may_try("0.1.52", now + 2 * 3600) is True      # its first: one hour, not six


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
    bytes until `gate` is opened, and again after twice as many until `gate2` is; `trickle` sends 64 KiB per that many seconds."""
    s = types.SimpleNamespace(files={}, hits=[], cut=None, pause=None, trickle=0, first=threading.Event(), gate=threading.Event(),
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
                if s.trickle and name == IMAGE:
                    for start in range(0, len(body), 2**16):
                        self.wfile.write(body[start:start + 2**16])
                        self.wfile.flush()
                        s.first.set()
                        time.sleep(s.trickle)
                else:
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
def rig(au, lgb_home, site, signer, monkeypatch, appimage_env):
    """An AppImage in ~/Applications (v0.1.50), the fake download folder as the prod server, key "a" as the release key."""
    monkeypatch.setattr("linux_game_benchmark.signature.PUBLIC_KEY", signer.pub("a"))
    monkeypatch.setitem(Settings.STAGES, "prod", f"{site.url}/api/v1")
    app = lgb_home / "Applications" / "LinuxGameBench.AppImage"
    app.parent.mkdir()
    app.write_bytes(OLD)
    app.chmod(0o755)
    appimage_env(app)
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


def full_disk(mp):
    """The check before the download passes, then the kernel itself says "No space left on device" at the first write: the temp
    file exists beside the app (a real one), but what is written to it goes to /dev/full."""
    real = tempfile.mkstemp

    def mkstemp(prefix, dir):
        descriptor, name = real(prefix=prefix, dir=dir)
        os.close(descriptor)
        return os.open("/dev/full", os.O_WRONLY), name
    mp.setattr(tempfile, "mkstemp", mkstemp)


FAILS = {   # what is wrong -> how the world looks (publish arguments, a function that changes the rest)
    "no-signature": (dict(sig=None), None), "no-sha256": (dict(sha=None), None),
    "wrong-signature": (dict(sig="other"), None), "wrong-sha256": (dict(sha="other"), None),
    "download-cut-off": ({}, lambda r, mp: setattr(r.site, "cut", len(NEW) // 2)),
    "server-down": ({}, lambda r, mp: mp.setitem(Settings.STAGES, "prod", "http://127.0.0.1:9/api/v1")),
    "disk-full": ({}, lambda r, mp: disk_full(mp)), "disk-fills-up-while-writing": ({}, lambda r, mp: full_disk(mp)),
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


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("locked", ["folder", "file"])
def test_a_file_that_cannot_be_replaced_gets_a_hint_not_an_error(au, rig, locked):
    rig.publish()
    path = rig.app.parent if locked == "folder" else rig.app          # a read-only file in a folder that is writable
    path.chmod(0o555)
    try:
        first, second = rig.update(), rig.update()
    finally:
        path.chmod(0o755)
    assert first.status == second.status == "readonly"
    assert f"{rig.site.url}/faq.html#install-gui" in first.text and rig.app.read_bytes() == OLD
    assert rig.update().status == "swapped"                                # writable again: no hour to wait, a hint is no failure


def test_temp_files_of_older_attempts_go_after_an_hour(au, rig):
    rig.publish()
    paths = {name: rig.app.parent / f".lgb-download.{name}" for name in ("old", "recent", "fresh")}
    for (name, age), path in zip((("old", 2 * 3600), ("recent", 1200), ("fresh", 0)), paths.values()):
        path.write_bytes(b"x")
        os.utime(path, (time.time() - age,) * 2)
    assert rig.update().status == "swapped"
    assert not paths["old"].exists() and paths["recent"].exists() and paths["fresh"].exists()      # another process may still write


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
    ('echo "LGB-SELF-CHECK 0.1.51"; exit 1', "0.1.51", False),
    ('[ "$1" = self-check ] || exit 1; echo "LGB-SELF-CHECK 0.1.51"', "0.1.51", True), (ENV_CLEAN, "0.1.51", True),
], ids=["same", "newer", "older", "numeric-older", "numeric-newer", "no-version", "crash", "silent", "other-output", "right-line-but-crash",
        "gets-the-argument", "clean-environment"])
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


# --- no update next to a benchmark: lgb benchmark holds benchmark.lock shared, autoupdate-run asks for it ---

def test_the_lock_is_held_shared_and_lets_go(au, lgb_home, lock_state):
    assert lock_state() == "free free"
    handle = au.hold_benchmark()
    assert lock_state() == "held free"                                     # not exclusive: two benchmarks may run side by side
    handle.close()
    assert lock_state() == "free free"                                     # and nothing is left behind


def test_the_lock_gets_past_the_moment_of_somebody_asking(au, lgb_home, lock_state, monkeypatch):
    """benchmark_running holds the lock exclusively for a moment: a benchmark that starts in that moment must not go without it."""
    real, tries = fcntl.flock, []

    def flock(handle, how):
        tries.append(how)
        if len(tries) == 1:
            raise BlockingIOError(11, "Resource temporarily unavailable")
        return real(handle, how)
    monkeypatch.setattr(fcntl, "flock", flock)
    handle = au.hold_benchmark()
    assert handle is not None and lock_state() == "held free"
    handle.close()


def test_benchmark_running_sees_a_benchmark_of_another_process(au, lgb_home, lock_state, benchmark_lock):
    assert au.benchmark_running() is False and lock_state() == "free free"  # asking does not keep the lock
    child = benchmark_lock()
    assert au.benchmark_running() is True
    child.kill()
    child.wait()
    assert au.benchmark_running() is False                                 # a dead process holds nothing


def test_the_lock_never_gets_in_the_way(au, lgb_home, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(Settings, "CONFIG_DIR", tmp_path / "file" / "lgb")  # a folder that cannot be made: no lock possible
    assert au.hold_benchmark() is None and au.benchmark_running() is False


@pytest.fixture
def autoupdate_run(au, rig, monkeypatch):
    """(lgb autoupdate-run, [what update_appimage answered]) against the fake server, which announces TARGET."""
    from linux_game_benchmark import cli
    rig.site.files["version"] = json.dumps({"version": TARGET}).encode()
    seen, real = [], au.update_appimage
    monkeypatch.setattr(au, "update_appimage", lambda *args, **kwargs: seen.append(real(*args, **kwargs)) or seen[-1])
    return cli.autoupdate_run, seen


@pytest.mark.parametrize("running", [True, False], ids=["benchmark-running", "nothing-running"])
def test_autoupdate_run_does_not_even_ask_while_a_benchmark_runs(au, rig, autoupdate_run, benchmark_lock, running):
    run, seen = autoupdate_run
    rig.publish()
    if running:
        benchmark_lock()
    run()
    if running:
        assert rig.site.hits == [] and "failures" not in au.load_state()  # no version question, no download, no failure noted
        rig.untouched()
    else:
        assert rig.app.read_bytes() == NEW                                 # the same run updates when nothing is going on


def test_a_benchmark_that_starts_during_the_download_ends_it(au, rig, autoupdate_run, benchmark_lock):
    run, seen = autoupdate_run
    rig.publish(script(TARGET, size=8 * 2**20))
    rig.site.trickle = 0.05                                                # 128 pieces: the whole file takes over six seconds
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert rig.site.first.wait(10)
        benchmark_lock()
        worker.join(3)
        assert not worker.is_alive() and [r.status for r in seen] == ["cancelled"]
    finally:
        worker.join(20)                                                    # an update that goes on must not outlive the test
    rig.untouched()
    assert "failures" not in au.load_state() and au.may_try(TARGET, time.time()) is True      # a benchmark is no failure


# --- pipx: through self_update.perform_update, with the same lock and waiting time ---

COMMIT, NEW_COMMIT = "0123456789abcdef0123456789abcdef01234567", "f" * 40


@pytest.fixture
def pipx_world(au, su, lgb_home, monkeypatch, tmp_path):
    """update_pipx with perform_update, the self-check of the new `lgb` and the rollback as recorders. The installed package's
    metadata (direct_url.json) names COMMIT; perform_update changes it to NEW_COMMIT, as a real update does.
    run(outcome, checked=True, rolled_back=True, commit=COMMIT); then run.checks and run.rollbacks hold what was asked."""
    calls, out = [], io.StringIO()
    dist = tmp_path / "site" / "linux_game_benchmark-0.1.50.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: linux-game-benchmark\nVersion: 0.1.50\n")
    monkeypatch.syspath_prepend(str(tmp_path / "site"))

    def write(commit):
        (dist / "direct_url.json").unlink(missing_ok=True)
        if commit:
            (dist / "direct_url.json").write_text(json.dumps({"url": GITHUB[4:], "vcs_info": {"vcs": "git", "commit_id": commit}}))

    def run(outcome="UPDATED", checked=True, rolled_back=True, commit=COMMIT, full_environment=False):
        def perform(target, console, api_base_url):
            calls.append((target, api_base_url))
            write(NEW_COMMIT)
            return getattr(su, outcome)
        write(commit)
        monkeypatch.setattr(su, "perform_update", perform)
        monkeypatch.setattr(au, "self_check", lambda candidate, target: run.checks.append((candidate, target)) or checked)
        monkeypatch.setattr(au, "_starts", lambda candidate, target, environment: full_environment)
        monkeypatch.setattr(su, "rollback", lambda commit, gui: run.rollbacks.append((commit, gui)) or rolled_back, raising=False)
        return au.update_pipx(TARGET, Console(file=out, width=1000), API)
    run.checks, run.rollbacks = [], []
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


def test_spawn_background_starts_the_app_detached(au, lgb_home, appimage_env, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: seen.append((list(cmd), kwargs)))
    au.spawn_background()
    assert seen == []                                                      # no $APPIMAGE, nothing to start
    appimage_env("/x/App.AppImage")
    for name in ("PYTHONHOME", "LD_LIBRARY_PATH"):
        monkeypatch.setenv(name, "/from/the/appimage")
    au.spawn_background()
    ((cmd, kwargs),) = seen
    assert cmd == ["/x/App.AppImage", "autoupdate-run"] and kwargs["start_new_session"] is True
    assert all(kwargs[name] == subprocess.DEVNULL for name in ("stdin", "stdout", "stderr"))
    assert kwargs["env"].get("PATH") == os.environ["PATH"] and not {"PYTHONHOME", "LD_LIBRARY_PATH", "APPIMAGE", "APPDIR"} & set(kwargs["env"])


def test_a_new_version_that_runs_is_kept(au, su, pipx_world):
    calls, out, run = pipx_world
    settings.ensure_config_dir()
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps({"version": TARGET, "failures": 2, "failed_at": time.time() - 7 * 3600}))
    assert run("UPDATED") == su.UPDATED and run.rollbacks == []
    assert "failures" not in au.load_state()                               # the earlier failures are history
    assert run.checks == [(Path(sys.executable).with_name("lgb"), "0")]    # the lgb the update has just installed, any version will do
    assert au.may_try(TARGET, time.time()) is True


def test_a_cancel_of_the_person_is_no_failure(au, su, pipx_world):
    """She pressed Cancel in the progress window: the next start may try again at once, no hour to wait."""
    calls, out, run = pipx_world
    su.STOP.set()
    try:
        assert run("NOT_UPDATED") == su.NOT_UPDATED
    finally:
        su.STOP.clear()
    assert au.may_try(TARGET, time.time()) is True and "failures" not in au.load_state()


def test_nothing_is_checked_when_nothing_was_installed(au, su, pipx_world):
    calls, out, run = pipx_world
    assert run("NOT_UPDATED") == su.NOT_UPDATED and run.checks == [] and run.rollbacks == []


def test_a_new_version_that_does_not_run_goes_back_to_the_commit_from_before_the_update(au, su, pipx_world):
    """A broken release must not lock every pipx client out without a click: the commit is read before the update changes it."""
    calls, out, run = pipx_world
    assert run("UPDATED", checked=False) == su.NOT_UPDATED
    assert run.rollbacks == [(COMMIT, update_info.has_gui())]
    assert au.may_try(TARGET, time.time()) is False                        # a failure: this version waits its hour
    assert run("UPDATED") == su.NOT_UPDATED and len(calls) == 1            # and does not install again at once


@pytest.mark.parametrize("commit, rolled_back", [(None, True), (COMMIT, False)], ids=["no-commit-known", "rollback-fails"])
def test_without_a_way_back_the_person_gets_the_hand_command(au, su, pipx_world, commit, rolled_back):
    calls, out, run = pipx_world
    assert run("UPDATED", checked=False, commit=commit, rolled_back=rolled_back) == su.NOT_UPDATED
    assert run.rollbacks == ([(COMMIT, update_info.has_gui())] if commit else [])
    assert update_info.manual_command() in out.getvalue() and au.may_try(TARGET, time.time()) is False


# --- edges the review found (idea 021, round 3) ---

def test_a_cancel_before_the_start_asks_the_server_nothing(au, rig):
    cancel = threading.Event()
    cancel.set()
    assert rig.update(cancel).status == "cancelled" and rig.site.hits == []
    rig.untouched()


def test_a_cancel_during_the_self_check_means_no_swap(au, rig, monkeypatch):
    rig.publish()
    cancel, real = threading.Event(), au.self_check
    monkeypatch.setattr(au, "self_check", lambda candidate, target: cancel.set() or real(candidate, target))
    assert rig.update(cancel).status == "cancelled"
    rig.untouched()


def test_force_skips_the_waiting_time_of_an_earlier_failure(au, rig):
    for _ in range(3):
        au.note_failure(TARGET)
    rig.publish()
    assert rig.update().status == "waiting"
    assert rig.update(force=True).status == "swapped" and rig.app.read_bytes() == NEW


@pytest.mark.parametrize("state", [{"version": TARGET, "failures": "x", "failed_at": 1}, {"version": TARGET, "failures": 1, "failed_at": "yesterday"},
                                   {"version": TARGET, "failures": None, "failed_at": None}, {"version": [TARGET], "failures": 1}],
                         ids=["count-is-text", "time-is-text", "nulls", "version-is-a-list"])
def test_a_damaged_state_file_never_makes_the_update_raise(au, rig, state):
    settings.ensure_config_dir()
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps(state))
    rig.publish()
    assert rig.update().status == "swapped"                                # no exception for the GUI worker and the service, and no refusal
    assert rig.app.read_bytes() == NEW


def test_a_failure_dated_in_the_future_does_not_block_for_ever(au, lgb_home):
    settings.ensure_config_dir()                                           # the clock was set back
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps({"version": TARGET, "failures": 1, "failed_at": time.time() + 10 * 86400}))
    assert au.may_try(TARGET, time.time()) is True


def test_with_a_pending_update_the_failures_stay_until_the_service_has_proven_the_new_version(au, rig, lgb_home):
    settings.ensure_config_dir()
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps({"version": TARGET, "failures": 1, "failed_at": time.time() - 7200}))
    rig.publish()
    assert rig.update(keep_backup=True, pending=lgb_home / "pending").status == "swapped"
    assert au.load_state()["failures"] == 1                                # the service forgets them after two minutes of running


def test_the_swap_has_its_way_back_in_place_before_the_new_file_is(au, rig, lgb_home, monkeypatch):
    """A power cut between the swap and the note would leave a new app that nobody can take back."""
    rig.publish()
    pending, backup, seen, real = lgb_home / "pending", rig.app.with_name(rig.app.name + ".bak"), [], os.replace

    def replace(source, destination, *args, **kwargs):
        if Path(destination) == rig.app:
            seen.append((pending.exists(), backup.exists()))
        return real(source, destination, *args, **kwargs)
    monkeypatch.setattr(os, "replace", replace)
    assert rig.update(keep_backup=True, pending=pending).status == "swapped"
    assert seen == [(True, True)]


def test_the_backup_is_a_copy_where_the_file_system_has_no_hard_links(au, rig, lgb_home, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", refuse)
    rig.publish()
    assert rig.update(keep_backup=True, pending=lgb_home / "pending").status == "swapped"
    backup = rig.app.with_name(rig.app.name + ".bak")
    assert backup.read_bytes() == OLD and os.access(backup, os.X_OK) and rig.app.read_bytes() == NEW


@pytest.mark.parametrize("spare, status", [(-1, "refused"), (1, "swapped")], ids=["one-byte-short", "just-enough"])
def test_the_download_keeps_a_spare_of_free_disk_space(au, rig, monkeypatch, spare, status):
    rig.publish()
    free = len(NEW) + au.SPARE_BYTES + spare
    monkeypatch.setattr(shutil, "disk_usage", lambda path: types.SimpleNamespace(total=2**40, used=0, free=free))
    assert au.SPARE_BYTES >= 2**20 and rig.update().status == status


def test_a_download_declared_larger_than_the_limit_starts_no_file(au, rig, monkeypatch):
    rig.publish(script(TARGET, size=200_000))
    monkeypatch.setattr(au, "MAX_IMAGE_BYTES", 100_000)
    made, real = [], tempfile.mkstemp
    monkeypatch.setattr(tempfile, "mkstemp", lambda **kwargs: made.append(1) or real(**kwargs))
    assert rig.update().status == "refused" and made == []
    rig.untouched()


def test_a_body_that_grows_past_the_limit_without_saying_so_is_cut_off(au, tmp_path, monkeypatch):
    monkeypatch.setattr(au, "MAX_IMAGE_BYTES", 2500)
    body = types.SimpleNamespace(iter_bytes=lambda size: iter([b"x" * 1000] * 5))
    with open(tmp_path / "out", "wb") as out, pytest.raises(au.UpdateRefused):
        au._receive(body, out, threading.Event())


@pytest.mark.parametrize("note", [".sha256", ".sig"])
def test_a_note_that_is_too_long_ends_the_update_before_the_big_download(au, rig, note):
    rig.publish()
    rig.site.files[IMAGE + note] += b"#" * 70_000
    assert rig.update().status == "refused" and IMAGE not in [hit.rsplit("/", 1)[-1] for hit in rig.site.hits]


def test_the_download_is_on_disk_before_it_is_swapped_in(au, rig, monkeypatch):
    rig.publish()
    synced, real = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda descriptor: synced.append(descriptor) or real(descriptor))
    assert rig.update().status == "swapped" and synced


def test_every_request_has_a_time_limit(au, rig, monkeypatch):
    seen, real = [], httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: seen.append(kwargs.get("timeout")) or real(*args, **kwargs))
    monkeypatch.setattr(au, "HTTP_TIMEOUT", 7.5)
    rig.publish()
    assert rig.update().status == "swapped" and seen and set(seen) == {7.5}


def test_the_time_limits_are_the_documented_ones(au, su):
    assert (au.SELF_CHECK_TIMEOUT, au.TEMP_MAX_AGE, su.UPDATE_TIMEOUT, su.GRACE_SECONDS) == (120, 3600, 240, 30)
    assert au.WAITS == (3600, 6 * 3600, 24 * 3600)


def test_a_self_check_that_hangs_is_ended_with_everything_it_started(au, lgb_home, monkeypatch, tmp_path, gone):
    monkeypatch.setattr(au, "SELF_CHECK_TIMEOUT", 0.5)
    candidate, pidfile = tmp_path / "candidate", tmp_path / "child.pid"
    candidate.write_text(f'#!/bin/sh\nsleep 3141 &\necho $! > "{pidfile}"\nwait\n')       # an AppImage is more than one process
    candidate.chmod(0o755)
    assert au.self_check(candidate, TARGET) is False
    assert gone(int(pidfile.read_text()))


@pytest.mark.parametrize("extract, exit_code", [("1", 0), ("1", 1), (None, 0)], ids=["extract-and-run", "extract-and-run-rejected", "normal"])
def test_self_check_unpacks_beside_the_target_and_leaves_nothing_behind(au, lgb_home, monkeypatch, tmp_path, extract, exit_code):
    """Without FUSE the AppImage unpacks itself to TMPDIR (500 MB each time): a rejected candidate must not leave that in /tmp."""
    folder, seen = tmp_path / "Applications", tmp_path / "seen"
    folder.mkdir()
    candidate = folder / ".lgb-download.x"
    candidate.write_text(f'#!/bin/sh\nprintf "%s" "$TMPDIR" > "{seen}"\nmkdir -p "$TMPDIR/sub" && echo x > "$TMPDIR/sub/inner"\n'
                         f'echo "LGB-SELF-CHECK 0.1.51"\nexit {exit_code}\n')
    candidate.chmod(0o755)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "outside"))
    if extract:
        monkeypatch.setenv("APPIMAGE_EXTRACT_AND_RUN", extract)
    assert au.self_check(candidate, "0.1.51") is (exit_code == 0)
    tmpdir = Path(seen.read_text())
    if extract:
        assert tmpdir.parent == folder and tmpdir.name.startswith(".lgb-check.")
    else:
        assert tmpdir == tmp_path / "outside"                              # no TMPDIR of ours without the variable
    assert list(folder.iterdir()) == [candidate]


# --- the last round of the review (idea 021) ---

def test_a_new_swap_starts_its_own_count_of_tries(au, rig, lgb_home):
    """A service in its first two minutes after an update, a second update through `deck update`: the old count must not stop the
    restart into the new version (DeckUpdater._behind_pending)."""
    pending = lgb_home / "update-pending"
    tries = pending.with_name("update-tries")
    tries.write_text("1\n")
    rig.publish()
    assert rig.update(keep_backup=True, pending=pending, force=True).status == "swapped"
    assert not tries.exists() and pending.read_text().strip() == TARGET


def test_a_swap_without_a_pending_note_leaves_the_count_alone(au, rig, lgb_home):
    tries = lgb_home / "update-tries"
    tries.write_text("1\n")
    rig.publish()
    assert rig.update().status == "swapped" and tries.exists()


@pytest.mark.parametrize("kind, way", [("appimage", "service"), ("pipx", "pipx"), ("none", "none")])
def test_only_an_appimage_leaves_the_update_to_the_service(au, service_guard, monkeypatch, kind, way):
    """The service updates the AppImage it runs from. A pipx lgb beside it has nobody else to update it."""
    monkeypatch.setattr(au, "install_kind", lambda: kind)
    service_guard()
    assert au.update_way() == way


def test_old_unpack_folders_of_a_self_check_go_too(au, rig):
    rig.publish()
    old, recent = rig.app.parent / ".lgb-check.old", rig.app.parent / ".lgb-check.recent"
    for folder, age in ((old, 2 * 3600), (recent, 1200)):
        (folder / "sub").mkdir(parents=True)
        (folder / "sub" / "AppRun").write_bytes(b"x")
        os.utime(folder, (time.time() - age,) * 2)
    assert rig.update().status == "swapped"
    assert not old.exists() and recent.exists()


@pytest.fixture
def new_lgb(au, su, lgb_home, monkeypatch, tmp_path):
    """(body) -> an update has put this shell script in place as the `lgb` beside this Python; returns update_pipx's answer. The
    real self-check runs it, the only fakes are the update and the rollback (recorded in .rolled)."""
    folder = tmp_path / "venv" / "bin"
    folder.mkdir(parents=True)
    (folder / "python").write_text("")
    monkeypatch.setattr(sys, "executable", str(folder / "python"))
    monkeypatch.setattr(su, "installed_commit", lambda: "abc")
    monkeypatch.setattr(su, "perform_update", lambda *args: su.UPDATED)
    rolled = []
    monkeypatch.setattr(su, "rollback", lambda commit, gui: rolled.append(commit) or True)

    def install(body):
        (folder / "lgb").write_text(f"#!/bin/sh\n{body}\n")
        (folder / "lgb").chmod(0o755)
        return au.update_pipx(TARGET, Console(file=io.StringIO()), API)
    install.rolled = rolled
    return install


def test_a_python_that_needs_its_library_path_is_no_broken_release(su, new_lgb, monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/python/lib")
    assert new_lgb('[ -n "$LD_LIBRARY_PATH" ] || exit 127\necho "LGB-SELF-CHECK 0.1.51"') == su.UPDATED and new_lgb.rolled == []


def test_a_release_that_does_not_start_either_way_goes_back(su, new_lgb, monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/python/lib")
    assert new_lgb("exit 127") == su.NOT_UPDATED and new_lgb.rolled == ["abc"]


def test_a_candidate_appimage_gets_no_second_try_with_the_full_environment(au, lgb_home, monkeypatch, tmp_path):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/from/the/appimage")
    candidate = tmp_path / "candidate"
    candidate.write_text('#!/bin/sh\n[ -n "$LD_LIBRARY_PATH" ] || exit 127\necho "LGB-SELF-CHECK 0.1.51"\n')
    candidate.chmod(0o755)
    assert au.self_check(candidate, TARGET) is False
