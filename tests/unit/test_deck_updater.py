"""The Deck service's updater (deck/updater.py) and the guard script that brings the old AppImage back: when it looks, when it
never does, what ends the service, and the way back from an AppImage that does not start. The download itself is a fake
(autoupdate.update_appimage); the guard script runs for real, with /bin/sh and shell scripts as AppImages."""

import importlib
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from linux_game_benchmark.api.client import BenchmarkAPIClient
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
def rig(lgb_home, monkeypatch):
    """A service started by systemd from an AppImage with a guard script, a newer version on the server and a download that
    works. The updater is made at the first tick, so a test can still change the world; r.tick(s): s seconds after the start."""
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    updater = importlib.import_module("linux_game_benchmark.deck.updater")
    data = deck_config.data_dir()
    data.mkdir(parents=True)
    (data / "update-guard.sh").write_text("exit 0\n")
    app = lgb_home / "LinuxGameBench.AppImage"
    app.write_bytes(b"app")
    monkeypatch.setenv("APPIMAGE", str(app))
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef")
    r = SimpleNamespace(data=data, au=au, checks=[], updates=[], busy=False, newer=TARGET, status="swapped", up=None,
                        start=time.time(), started=threading.Event(), saw_cancel=threading.Event(), block=False)

    def check(self):
        r.checks.append(1)
        if isinstance(r.newer, Exception):
            raise r.newer
        return r.newer

    def update(target, cancel, keep_backup=False, pending=None):
        r.updates.append((target, keep_backup, str(pending)))
        r.started.set()
        if r.block and cancel.wait(5):
            r.saw_cancel.set()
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
    for name in ("update-pending", "update-tries"):
        (rig.data / name).write_text("1")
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
def guard(lgb_home, monkeypatch):
    app = lgb_home / "Applications" / "LinuxGameBench.AppImage"
    app.parent.mkdir()
    monkeypatch.setenv("APPIMAGE", str(app))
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
    assert f'ExecStartPre=/bin/sh "{guard.data / "update-guard.sh"}" "{guard.app}" "{guard.data}"\n' in deck_setup.unit_text()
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
