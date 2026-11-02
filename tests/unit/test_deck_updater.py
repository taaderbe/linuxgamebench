"""The Deck service's updater (deck/updater.py) and the guard script that brings the old AppImage back: when it looks, when it
never does, what ends the service, and the way back from an AppImage that does not start. The download itself is a fake
(autoupdate.update_appimage); the guard script runs for real, with /bin/sh and shell scripts as AppImages."""

import importlib
import json
import re
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from typer.testing import CliRunner

from linux_game_benchmark.api import client as api_client
from linux_game_benchmark.api.client import BenchmarkAPIClient
from linux_game_benchmark.config.settings import settings
from linux_game_benchmark.deck import cli as deck_cli
from linux_game_benchmark.deck import config as deck_config
from linux_game_benchmark.deck import setup as deck_setup
from linux_game_benchmark.deck.config import DeckConfig
from linux_game_benchmark.deck.detect import DeckInfo
from linux_game_benchmark.deck.queue import Queue
from linux_game_benchmark.deck.service import DeckService, run_forever

TARGET, HOUR = "0.1.51", 3600
REAL_THREAD = threading.Thread


class Inline:
    """threading.Thread that does its work in start(): the clock of these tests is the argument of tick(), not the wall."""
    def __init__(self, group=None, target=None, name=None, args=(), kwargs=None, *, daemon=None):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        try:
            self.target(*self.args, **self.kwargs)
        except Exception:
            pass                                                    # a thread's exception ends that thread only

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False


@pytest.fixture
def rig(lgb_home, monkeypatch, appimage_env):
    """A service started by systemd from an AppImage with a guard script, a newer version on the server and a download that
    works. The updater is made at the first tick, so a test can still change the world; r.tick(s): s seconds after the start."""
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    updater = importlib.import_module("linux_game_benchmark.deck.updater")
    data = deck_config.data_dir()
    data.mkdir(parents=True)
    (data / "update-guard.sh").write_text("exit 0\n")
    app = lgb_home / "LinuxGameBench.AppImage"
    app.write_bytes(b"app")
    appimage_env(app)
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef")
    r = SimpleNamespace(data=data, au=au, checks=[], updates=[], cancel_states=[], busy=False, newer=TARGET, status="swapped", up=None,
                        start=time.time(), started=threading.Event(), saw_cancel=threading.Event(), block=False)

    def check(self):
        r.checks.append(1)
        if isinstance(r.newer, Exception):
            raise r.newer
        return r.newer

    def update(target, cancel, keep_backup=False, pending=None, **kw):
        r.updates.append((target, keep_backup, str(pending)))
        r.cancel_states.append(cancel.is_set())
        r.started.set()
        if r.block and cancel.wait(5):
            r.saw_cancel.set()                                      # only the service can have set it: a busy machine
        if r.status == "cancelled":
            cancel.set()                                            # what a cancelled download leaves behind
        if isinstance(r.status, Exception):
            raise r.status
        return au.Result(r.status, "")
    monkeypatch.setattr(BenchmarkAPIClient, "check_for_updates", check)
    monkeypatch.setattr(au, "update_appimage", update)
    monkeypatch.setattr(threading, "Thread", Inline)

    def new():
        return updater.DeckUpdater(busy=lambda: r.busy, say=lambda text: None)
    r.new = new

    def tick(seconds):
        r.up = r.up or new()
        return r.up.tick(r.start + seconds)
    r.tick = tick
    return r


def first_check_after(r):
    """Seconds after its start at which a fresh updater looks for the first time."""
    up, start, before = r.new(), time.time(), len(r.checks)
    for seconds in range(0, 400, 10):
        up.tick(start + seconds)
        if len(r.checks) > before:
            return seconds


def test_the_first_check_comes_after_one_to_five_minutes_and_not_at_the_same_second_on_every_deck(rig):
    rig.newer = None
    seconds = [first_check_after(rig) for _ in range(12)]
    assert all(60 <= s <= 300 for s in seconds) and len(set(seconds)) > 1


def test_the_next_check_comes_in_about_six_hours(rig):
    rig.newer = None
    rig.tick(0)
    rig.tick(301)
    rig.tick(302)
    assert len(rig.checks) == 1
    rig.tick(301 + 5.3 * HOUR)
    assert len(rig.checks) == 1
    rig.tick(301 + 6.7 * HOUR)
    assert len(rig.checks) == 2


def test_nothing_is_downloaded_while_busy_and_it_goes_on_when_the_game_is_over(rig):
    rig.busy = True
    assert not any(rig.tick(s) for s in (0, 301, 3 * HOUR))
    assert rig.updates == []
    rig.busy = False
    rig.tick(10 * HOUR)
    assert len(rig.updates) == 1


def test_busy_during_the_download_cancels_it(rig, monkeypatch):
    monkeypatch.setattr(threading, "Thread", REAL_THREAD)
    rig.block, rig.status = True, "cancelled"
    rig.tick(0)
    rig.tick(301)
    assert rig.started.wait(5)                                      # the download runs
    rig.busy = True
    end = time.time() + 5
    while not rig.saw_cancel.is_set() and time.time() < end:
        rig.tick(302)
        time.sleep(0.02)
    assert rig.saw_cancel.is_set() and not rig.tick(303)


def test_a_swapped_app_ends_the_service_so_systemd_starts_the_new_one(rig):
    assert rig.tick(0) is False
    assert any([rig.tick(301), rig.tick(302), rig.tick(303)])
    assert rig.updates == [(TARGET, True, str(rig.data / "update-pending"))]         # with the way back


@pytest.mark.parametrize("change", [dict(status=s) for s in ("refused", "waiting", "busy", "readonly", "cancelled")] + [
    dict(status=RuntimeError("download blew up")), dict(newer=ConnectionError("server down")), dict(newer=None)],
    ids=["refused", "waiting", "busy", "readonly", "cancelled", "download-raises", "check-raises", "nothing-newer"])
def test_only_a_swap_ends_the_service(rig, change):
    vars(rig).update(change)
    assert not any(rig.tick(s) for s in (0, 301, 302, 303, 7 * HOUR))


NOT_ELIGIBLE = {
    "not-started-by-systemd": lambda r, mp: mp.delenv("INVOCATION_ID"), "not-an-appimage": lambda r, mp: mp.delenv("APPIMAGE"),
    "no-guard-script": lambda r, mp: (r.data / "update-guard.sh").unlink(), "switched-off": lambda r, mp: r.au.set_enabled(False),
    "not-prod": lambda r, mp: mp.setenv("LGB_STAGE", "dev"),
}


@pytest.mark.parametrize("how", NOT_ELIGIBLE)
def test_it_never_downloads_without_what_it_needs(rig, monkeypatch, how):
    NOT_ELIGIBLE[how](rig, monkeypatch)
    assert not any(rig.tick(s) for s in (0, 301, 302, 7 * HOUR, 14 * HOUR))
    assert rig.updates == [] and (rig.checks == [] or how not in ("switched-off", "not-prod"))      # switched off: no question either


def test_a_service_that_ran_two_minutes_forgets_the_pending_update(rig):
    rig.newer = None
    (rig.data / "update-pending").write_text(settings.CLIENT_VERSION + "\n")        # the version that is running is the one that was pending
    (rig.data / "update-tries").write_text("1")
    rig.tick(0)
    rig.tick(60)
    assert (rig.data / "update-pending").exists() and (rig.data / "update-tries").exists()
    rig.tick(121)
    assert not (rig.data / "update-pending").exists() and not (rig.data / "update-tries").exists()


def test_a_rolled_back_update_counts_as_a_failure(rig):
    rig.newer = None
    (rig.data / "update-rolled-back").write_text(TARGET + "\n")
    rig.tick(0)
    assert not (rig.data / "update-rolled-back").exists() and rig.au.may_try(TARGET, time.time()) is False


# --- the service: when it is busy, and who it asks ---

def make_service(tmp_path, games=(), **kwargs):
    return DeckService(DeckConfig(), DeckInfo(is_deck=True), queue=Queue(tmp_path / "queue"), log_dir=tmp_path / "logs",
                       work_dir=tmp_path / "work", running_games=lambda: set(games), say=lambda text: None, **kwargs)


@pytest.mark.parametrize("how, busy", [("idle", False), ("recording", True), ("log-open", True), ("upload-waiting", True),
                                       ("game-running", True)])
def test_the_service_is_busy_while_it_records_or_a_game_runs(tmp_path, how, busy):
    service = make_service(tmp_path, games={1245620} if how == "game-running" else ())
    if how == "recording":
        service.session.trigger(1000.0)
    elif how == "log-open":
        service._active = object()
    elif how == "upload-waiting":
        service._pending_item = object()
    assert service.busy() is busy


def test_the_service_asks_the_updater_at_every_tick(tmp_path):
    asked = []
    service = make_service(tmp_path, updater=SimpleNamespace(tick=lambda now: asked.append(now) or False))
    service.tick(5.0)
    service.tick(6.0)
    assert asked == [5.0, 6.0]


def test_the_loop_ends_when_the_updater_says_so(tmp_path):
    service = make_service(tmp_path, updater=SimpleNamespace(tick=lambda now: True))
    reader = SimpleNamespace(active=True, rescan=lambda: [], read=lambda wait: [])
    rounds = []

    def stop():
        rounds.append(1)
        return len(rounds) > 20
    try:
        run_forever(service, reader, stop=stop)
    except SystemExit as ended:
        assert ended.code == 75                                    # systemd restarts the service after this
    assert len(rounds) < 20


# --- the way back, without Python: the script that runs before every start of an AppImage service ---

@pytest.fixture
def guard(lgb_home, monkeypatch, appimage_env):
    app = lgb_home / "Applications" / "LinuxGameBench.AppImage"
    app.parent.mkdir()
    appimage_env(app)
    assert deck_setup.install_service(enable=False)[0]              # writes the unit and the guard script, starts nothing
    data = deck_config.data_dir()
    old, new = b"#!/bin/sh\necho old\n", b"#!/bin/sh\necho new\n"
    app.write_bytes(new)
    app.with_name(app.name + ".bak").write_bytes(old)

    def start(args=None):
        args = [str(app), str(data)] if args is None else args
        return subprocess.run(["/bin/sh", str(data / "update-guard.sh"), *args], capture_output=True, timeout=30).returncode
    return SimpleNamespace(app=app, data=data, old=old, new=new, start=start)


def test_the_unit_runs_the_guard_before_the_service_only_for_an_appimage(guard, monkeypatch):
    assert f'ExecStartPre=-/bin/sh "{guard.data / "update-guard.sh"}" "{guard.app}" "{guard.data}"\n' in deck_setup.unit_text()
    monkeypatch.delenv("APPIMAGE")
    assert "ExecStartPre" not in deck_setup.unit_text()


def test_the_fourth_start_of_a_pending_update_brings_the_old_appimage_back(guard):
    pending, rolled_back = guard.data / "update-pending", guard.data / "update-rolled-back"
    pending.write_text(TARGET + "\n")
    for _ in range(3):
        assert guard.start() == 0 and guard.app.read_bytes() == guard.new and not rolled_back.exists()
    assert guard.start() == 0 and guard.app.read_bytes() == guard.old
    assert rolled_back.read_text().strip() == TARGET and not pending.exists()       # the old service reads the version from here


def test_a_start_without_a_pending_update_changes_nothing(guard):
    assert [guard.start() for _ in range(5)] == [0] * 5
    assert guard.app.read_bytes() == guard.new
    assert not (guard.data / "update-tries").exists() and not (guard.data / "update-rolled-back").exists()


@pytest.mark.parametrize("how", ["no-backup", "garbage-counter", "no-arguments", "folder-missing"])
def test_the_guard_never_stops_the_service_from_starting(guard, how):
    (guard.data / "update-pending").write_text(TARGET + "\n")
    if how == "no-backup":
        guard.app.with_name(guard.app.name + ".bak").unlink()
    if how == "garbage-counter":
        (guard.data / "update-tries").write_text("1 2")           # not a number the shell can count with
    args = {"no-arguments": [], "folder-missing": [str(guard.app), str(guard.data / "nope")]}.get(how)
    assert [guard.start(args) for _ in range(5)] == [0] * 5
    if how != "garbage-counter":
        assert guard.app.read_bytes() == guard.new                  # nothing to go back to: the app stays, nothing is deleted


def test_an_install_from_an_appimage_ends_with_the_guard_and_the_update_on(lgb_home, appimage_env, monkeypatch):
    """What the button and curl | bash both end in (deck setup --yes calls this): on a fresh home, with nothing chosen."""
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    updater = importlib.import_module("linux_game_benchmark.deck.updater")
    app = lgb_home / "Applications" / "LinuxGameBench.AppImage"
    appimage_env(app)
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef")                    # as the unit starts it
    assert not settings.CONFIG_FILE.exists() and deck_setup.install_service(enable=False)[0]
    unit = deck_setup.unit_path().read_text()
    # the dash: a guard that is gone must never keep the service from starting (systemd ignores the failure of such a line)
    assert f'ExecStartPre=-/bin/sh "{deck_setup.guard_path()}" "{app}" "{deck_config.data_dir()}"\n' in unit and deck_setup.guard_path().is_file()
    assert "StartLimitIntervalSec=0" in unit.split("[Service]")[0]             # [Unit]: systemd ignores it in [Service]
    assert au.switch_on() and au.enabled() and updater.DeckUpdater._allowed()


# --- lgb deck update | autoupdate | status | remove: the real commands, systemd and the download as fakes ---

@pytest.fixture
def deck_world(lgb_home, monkeypatch, appimage_env, service_guard):
    """seen: the version questions, downloads (with their cancel events) and service restarts the commands made. A newer version
    is announced; seen.hook(cancel), if set, plays the download and answers its Result."""
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    seen = SimpleNamespace(checks=[], updates=[], cancels=[], restarts=[], games=set(), au=au, hook=None, guard=service_guard)
    appimage_env(lgb_home / "LinuxGameBench.AppImage")

    def update(target, cancel, **kw):
        seen.updates.append((target, kw))
        seen.cancels.append(cancel)
        return seen.hook(cancel) if seen.hook else au.Result("swapped", "")
    monkeypatch.setattr(api_client, "check_for_updates", lambda: seen.checks.append(1) or TARGET)
    monkeypatch.setattr(au, "update_appimage", update)
    monkeypatch.setattr(deck_setup, "restart_service", lambda: seen.restarts.append(1))
    monkeypatch.setattr(deck_setup, "service_state", lambda: "active")
    monkeypatch.setattr(deck_setup, "_systemctl", lambda *args: SimpleNamespace(stdout="", stderr="", returncode=0))   # never the PC's
    monkeypatch.setattr("linux_game_benchmark.deck.game.running_steam_games", lambda: seen.games)
    monkeypatch.setattr(deck_cli, "detect_steam_deck", lambda: DeckInfo(is_deck=True, model="LCD", steamos_version="3.8", game_mode=False))
    monkeypatch.setattr(deck_cli, "GamepadReader", lambda: SimpleNamespace(rescan=lambda: [], close=lambda: None, denied=[]))
    seen.deck = lambda *args: CliRunner().invoke(deck_cli.deck_app, list(args))
    return seen


def write_phase(phase, age=0):
    """What the service last wrote; `age` seconds ago (a service that died leaves its last phase behind for ever)."""
    deck_config.data_dir().mkdir(parents=True, exist_ok=True)
    (deck_config.data_dir() / "status.json").write_text(json.dumps({"time": time.time() - age, "phase": phase}))


@pytest.mark.parametrize("world, goes", [
    (lambda w, mp: write_phase("idle"), True), (lambda w, mp: None, True), (lambda w, mp: w.au.set_enabled(False), True),
    (lambda w, mp: write_phase("recording"), False), (lambda w, mp: write_phase("pending"), False),
    (lambda w, mp: w.games.add(1245620), False), (lambda w, mp: mp.setenv("LGB_STAGE", "dev"), False),
    (lambda w, mp: mp.delenv("APPIMAGE"), False), (lambda w, mp: w.guard(), True), (lambda w, mp: write_phase("recording", age=300), True),
], ids=["idle", "no-status-yet", "switch-off-is-an-explicit-wish", "recording", "cancel-window-open", "game-running", "not-prod", "not-an-appimage",
        "the-service-guard-is-there", "status-of-a-service-that-has-died"])
def test_deck_update_runs_when_asked_and_refuses_when_busy_or_not_the_release(deck_world, monkeypatch, world, goes):
    world(deck_world, monkeypatch)
    result = deck_world.deck("update")
    assert (result.exit_code == 0) is goes
    assert [update[0] for update in deck_world.updates] == ([TARGET] if goes else []) and len(deck_world.restarts) == goes
    assert len(deck_world.checks) == goes                                    # refused: not even the question


def test_deck_autoupdate_and_lgb_config_are_one_switch(deck_world):
    from linux_game_benchmark.cli import app
    au = deck_world.au
    assert deck_world.deck("autoupdate", "off").exit_code == 0 and au.switch_on() is False
    assert json.loads(settings.CONFIG_FILE.read_text())["autoupdate"] is False            # the key `lgb config autoupdate` writes
    assert re.search(r"auto-?update\W+off", CliRunner().invoke(app, ["config"]).output, re.I)
    assert CliRunner().invoke(app, ["config", "autoupdate", "on"]).exit_code == 0 and au.switch_on() is True
    assert deck_world.deck("autoupdate", "maybe").exit_code != 0 and au.switch_on() is True


def test_deck_status_names_version_auto_update_and_last_check(deck_world):
    shown = lambda: " ".join(deck_world.deck("status").output.split())
    assert settings.CLIENT_VERSION in shown() and re.search(r"auto-?update: on", shown()) and "last check: never" in shown()
    deck_world.au.note_check()
    deck_world.au.set_enabled(False)
    assert re.search(r"auto-?update: off", shown()) and re.search(r"last check: \d{4}-\d\d-\d\d \d\d:\d\d", shown())


def test_deck_remove_takes_the_guard_with_it_and_leaves_the_recordings(deck_world):
    assert deck_setup.install_service(enable=False)[0] and deck_setup.guard_path().is_file()
    recording = deck_config.queue_dir() / "20261102" / "meta.json"
    recording.parent.mkdir(parents=True)
    recording.write_text("{}")
    result = deck_world.deck("remove")
    assert result.exit_code == 0 and "update-guard.sh" in "".join(result.output.split())          # the console wraps long paths
    assert not deck_setup.guard_path().exists() and not deck_setup.unit_path().exists() and recording.exists()


# --- the review's findings: what `deck update` and the service do when a game starts, and the way back (idea 021, round 3) ---

def test_deck_update_keeps_the_way_back_and_ignores_the_waiting_time(deck_world):
    assert deck_world.deck("update").exit_code == 0
    ((target, kwargs),) = deck_world.updates
    assert kwargs.get("keep_backup") is True and kwargs.get("pending") == deck_config.data_dir() / "update-pending"
    assert kwargs.get("force") is True                                        # the person asked: an earlier failure's hour does not apply


def test_a_game_that_starts_during_the_download_cancels_it(deck_world):
    def download(cancel):
        deck_world.games.add(1245620)                                         # the player starts a game during the 130 MB
        return deck_world.au.Result("cancelled" if cancel.wait(10) else "swapped", "")
    deck_world.hook = download
    deck_world.deck("update")
    assert deck_world.cancels[0].is_set() and deck_world.restarts == []


def test_a_game_that_starts_after_the_swap_keeps_the_service_running_until_it_is_over(deck_world):
    deck_world.hook = lambda cancel: deck_world.games.add(1245620) or deck_world.au.Result("swapped", "")
    result = deck_world.deck("update")
    assert deck_world.restarts == [] and "The new version starts when the game is over" in " ".join(result.output.split())


def test_deck_remove_also_takes_the_backup_and_the_update_notes(deck_world, lgb_home):
    app = lgb_home / "LinuxGameBench.AppImage"
    app.write_bytes(b"app")
    backup = app.with_name(app.name + ".bak")
    notes = [deck_config.data_dir() / name for name in ("update-pending", "update-tries", "update-rolled-back")]
    for path in (backup, *notes):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    assert deck_world.deck("remove").exit_code == 0
    assert not backup.exists() and not any(path.exists() for path in notes) and app.exists()      # the program that ran it stays


def test_deck_status_shows_the_switch_with_the_note_lgb_config_has(deck_world, monkeypatch):
    shown = lambda: " ".join(deck_world.deck("status").output.split())
    assert re.search(r"auto-?update: on", shown()) and "not on this stage" not in shown()
    monkeypatch.setenv("LGB_STAGE", "dev")
    assert re.search(r"auto-?update: on", shown()) and "not on this stage" in shown()        # the switch is on, this stage never updates
    deck_world.au.set_enabled(False)
    assert re.search(r"auto-?update: off", shown()) and "not on this stage" not in shown()


@pytest.mark.parametrize("wanted, code", [(True, 75), (False, 0)], ids=["restart-wanted", "plain-stop"])
def test_deck_run_ends_with_75_when_a_new_app_is_in_place(lgb_home, monkeypatch, wanted, code):
    """systemd restarts on a failure exit only (Restart=on-failure): 75 is how the service asks for its new AppImage."""
    service = importlib.import_module("linux_game_benchmark.deck.service")
    monkeypatch.setattr(deck_cli, "detect_steam_deck", lambda: DeckInfo(is_deck=True, model="LCD", steamos_version="3.8", game_mode=False))
    monkeypatch.setattr(deck_cli, "GamepadReader", lambda **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(deck_cli, "user_manager_cgroup", lambda: None)
    monkeypatch.setattr(deck_setup, "ensure_sounds", lambda: {})
    monkeypatch.setattr(deck_cli.signal, "signal", lambda *args: None)
    monkeypatch.setattr(service, "run_forever", lambda service_, reader, stop: setattr(service_, "restart_wanted", wanted))
    assert CliRunner().invoke(deck_cli.deck_app, ["run"]).exit_code == code


# --- the service itself ---

def test_after_the_swap_the_service_waits_for_the_game_to_end(rig):
    rig.tick(0)
    assert rig.tick(301) is False                                             # the swap happens here
    rig.busy = True
    assert not any(rig.tick(s) for s in (302, 303, 400))                      # a game started: the new file is in place, nothing restarts
    rig.busy = False
    assert rig.tick(401) is True


@pytest.mark.parametrize("pending, busy, ends", [("0.1.99", False, True), ("0.1.99", True, False), (settings.CLIENT_VERSION, False, False)],
                         ids=["older-than-pending-and-idle", "older-than-pending-but-busy", "running-the-pending-version"])
def test_a_service_that_runs_an_older_version_than_the_pending_one_restarts_when_nothing_is_going_on(rig, pending, busy, ends):
    """`deck update` swapped the file but a game was running: the service restarts later (clarification 4)."""
    rig.newer, rig.busy = None, busy
    (rig.data / "update-pending").write_text(pending + "\n")
    assert any(rig.tick(s) for s in (0, 1, 2)) is ends


def test_a_service_older_than_the_pending_update_does_not_declare_it_healthy(rig):
    """It has run for minutes, but it is not the version that is pending: the way back (the note) must stay for the new one."""
    rig.newer, rig.busy = None, True
    (rig.data / "update-pending").write_text("0.1.99\n")
    settings.ensure_config_dir()
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps({"version": "0.1.99", "failures": 1, "failed_at": time.time() - 7200}))
    assert not any(rig.tick(s) for s in (0, 60, 121, 400, 4000))
    assert (rig.data / "update-pending").read_text().strip() == "0.1.99" and rig.au.load_state().get("failures") == 1


@pytest.mark.parametrize("pending", [True, False], ids=["a-pending-update-ran-well", "no-update-pending"])
def test_the_failures_are_forgotten_only_when_a_pending_update_has_run_well(rig, pending):
    rig.newer = None
    settings.ensure_config_dir()
    (settings.CONFIG_DIR / "autoupdate.json").write_text(json.dumps({"version": TARGET, "failures": 1, "failed_at": time.time() - 7200}))
    if pending:
        (rig.data / "update-pending").write_text(settings.CLIENT_VERSION + "\n")
    rig.tick(0)
    rig.tick(121)
    assert ("failures" not in rig.au.load_state()) is pending


def test_a_download_a_game_interrupted_starts_over_in_half_an_hour_with_a_fresh_cancel(rig):
    rig.status = "cancelled"
    rig.tick(0)
    rig.tick(301)
    rig.tick(301 + 600)
    assert len(rig.updates) == 1                                              # not yet
    rig.tick(301 + 2400)
    assert len(rig.updates) == 2 and rig.cancel_states == [False, False]      # the first one's cancel is spent, this one starts clean


def test_a_download_is_not_started_when_the_machine_got_busy_during_the_question(rig, monkeypatch):
    given = []

    class Capture(Inline):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            given.append(kwargs["args"])
    monkeypatch.setattr(threading, "Thread", Capture)
    monkeypatch.setattr(BenchmarkAPIClient, "check_for_updates", lambda self: given[-1][0].set() or TARGET)    # the cancel is set meanwhile
    assert not any(rig.tick(s) for s in (0, 301, 302)) and rig.updates == []


def test_the_next_check_is_spread_around_six_hours(rig):
    rig.newer = None
    gaps = []
    for _ in range(12):
        up, found = rig.new(), []
        for seconds in range(0, 7 * HOUR, 60):
            before = len(rig.checks)
            up.tick(rig.start + seconds)
            found += [seconds] * (len(rig.checks) - before)
        gaps.append(found[1] - found[0])
    assert all(5.5 * HOUR - 60 <= gap <= 6.5 * HOUR + 60 for gap in gaps) and len(set(gaps)) > 1       # not every Deck in the same minute


# --- the guard script, more ---

def test_after_a_rollback_the_next_update_counts_from_one(guard):
    (guard.data / "update-pending").write_text(TARGET + "\n")
    for _ in range(4):
        assert guard.start() == 0
    assert guard.app.read_bytes() == guard.old and not (guard.data / "update-tries").exists()


def test_without_a_backup_the_guard_goes_on_counting(guard):
    (guard.data / "update-pending").write_text(TARGET + "\n")
    guard.app.with_name(guard.app.name + ".bak").unlink()
    assert [guard.start() for _ in range(6)] == [0] * 6
    assert (guard.data / "update-tries").read_text().strip() == "6" and guard.app.read_bytes() == guard.new


# --- the last round of the review (idea 021) ---

def test_a_second_update_in_the_first_minutes_after_a_first_one_still_restarts(rig):
    """The first update's count is gone with the second swap (swap_appimage): after the game the service starts the new version,
    and the way back of that version is not settled away in the meantime."""
    rig.newer, rig.busy = None, True
    (rig.data / "update-pending").write_text(settings.CLIENT_VERSION + "\n")
    (rig.data / "update-tries").write_text("1\n")
    assert rig.tick(0) is False
    (rig.data / "update-tries").unlink()                                      # what swap_appimage does
    (rig.data / "update-pending").write_text("0.1.99\n")
    assert not any(rig.tick(s) for s in (60, 119, 121, 200))
    rig.busy = False
    assert rig.tick(201) is True and (rig.data / "update-pending").exists()


def test_a_restart_that_brought_nothing_is_not_repeated(rig):
    """Started again and still behind the pending version (the file was changed by hand): the count is there, no second restart."""
    rig.newer = None
    (rig.data / "update-pending").write_text("0.1.99\n")
    (rig.data / "update-tries").write_text("1\n")
    assert not any(rig.tick(s) for s in (0, 1, 2, 121, 122))
    assert not (rig.data / "update-pending").exists()


def test_a_version_above_the_pending_one_is_no_reason_to_restart(rig):
    """A release may report more than the server announced: restarting would never end."""
    rig.newer = None
    (rig.data / "update-pending").write_text("0.1.1\n")
    assert not any(rig.tick(s) for s in (0, 1, 2))


@pytest.fixture
def foreign_shell(lgb_home, monkeypatch):
    """Our lgb in a terminal of another AppImage: APPIMAGE is inherited, APPDIR is not ours."""
    foreign = lgb_home / "Cursor.AppImage"
    foreign.write_bytes(b"x")
    monkeypatch.setenv("APPIMAGE", str(foreign))
    monkeypatch.setenv("APPDIR", "/tmp/.mount_Cursor")
    monkeypatch.setattr(deck_setup, "_systemctl", lambda *args: SimpleNamespace(stdout="", stderr="", returncode=0))   # never the PC's
    return foreign


def test_deck_remove_leaves_the_backup_of_another_appimage_alone(foreign_shell):
    backup = foreign_shell.with_name(foreign_shell.name + ".bak")
    backup.write_bytes(b"the person's own")
    deck_setup.remove_all()
    assert backup.read_bytes() == b"the person's own"


def test_the_service_never_starts_another_appimage(foreign_shell):
    assert deck_setup.install_service(enable=False)[0]
    unit = deck_setup.unit_path().read_text()
    assert str(foreign_shell) not in unit and "ExecStartPre" not in unit and not deck_setup.guard_path().exists()
    assert str(foreign_shell) not in deck_setup.app_command()
