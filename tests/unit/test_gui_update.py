"""The GUI's way through an update: MainWindow._on_version_check and what follows it, on a plain object with the window's own
methods and mocks for workers, dialogs and toasts. Nothing is downloaded, installed or painted; the update itself is tested in
test_autoupdate.py."""

import importlib
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer

pytest.importorskip("PySide6")

from linux_game_benchmark.api.client import BenchmarkAPIClient  # noqa: E402
from linux_game_benchmark.config.settings import settings  # noqa: E402

TARGET = "0.1.51"
METHODS = ("_check_version", "_on_version_check", "_on_appimage_update", "_update_pipx", "_on_pipx_update")
WORKERS = ("AppImageUpdateWorker", "PipxUpdateWorker", "UpdateCheckWorker")


@pytest.fixture
def gui(lgb_home, monkeypatch):
    """g.w: the window; g.workers: the worker classes (a mock each), g.progress: the pipx dialog, g.dialogs: versions shown in the
    old dialog, g.toasts: the toast manager, g.restarts / g.saved: what happened at a restart."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    mw = importlib.import_module("linux_game_benchmark.gui.main_window")
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    au.CANCEL.clear()
    g = SimpleNamespace(au=au, su=importlib.import_module("linux_game_benchmark.self_update"), dialogs=[], restarts=[], saved=[],
                        workers={name: MagicMock(name=name) for name in WORKERS}, progress=MagicMock(), toasts=MagicMock())
    for name, mock in {**g.workers, "_UpdateProgress": g.progress}.items():
        monkeypatch.setattr(mw, name, mock)
    monkeypatch.setattr(au, "restart_same_command", g.restarts.append)
    g.w = type("Window", (), {name: getattr(mw.MainWindow, name) for name in METHODS})()
    g.w._updated_to, g.w._toast_mgr, g.w._show_update_dialog = "", g.toasts, g.dialogs.append
    g.w._save_state = lambda: g.saved.append(1)
    g.started = lambda: {name: (mock.call_args[0] or [None])[0] for name, mock in g.workers.items() if mock.return_value.start.called}
    g.shown = lambda: [(call[0], call[1][0]) for call in g.toasts.method_calls]          # (kind, text) of every toast
    g.finish = lambda name, result: g.workers[name].return_value.finished.connect.call_args[0][0](result)     # the thread is done
    yield g
    au.CANCEL.clear()


@pytest.mark.parametrize("kind, off, started, dialog, progress", [
    ("appimage", None, "AppImageUpdateWorker", False, False), ("pipx", None, "PipxUpdateWorker", False, True),
    ("pipx", "restarted", None, True, False),                       # started again by the update: no second try, the hand command
    ("none", None, None, True, False), ("appimage", "switch", None, True, False), ("pipx", "switch", None, True, False),
    ("pipx", "stage", None, True, False), ("appimage", "benchmark", None, False, False),
], ids=["appimage-in-the-background", "pipx-with-progress", "pipx-already-restarted", "no-way-to-update", "appimage-switch-off",
        "pipx-switch-off", "pipx-stage", "benchmark-started"])
def test_the_window_picks_its_way_to_update(gui, monkeypatch, kind, off, started, dialog, progress):
    monkeypatch.setattr(gui.au, "install_kind", lambda: kind)
    if off == "switch":
        gui.au.set_enabled(False)
    elif off == "stage":
        monkeypatch.setenv("LGB_STAGE", "dev")
    elif off == "restarted":
        gui.w._updated_to = TARGET
    elif off == "benchmark":
        gui.au.CANCEL.set()                                        # a benchmark started while the version was asked
    gui.w._on_version_check(TARGET)
    assert gui.started() == ({started: TARGET} if started else {}) and gui.dialogs == ([TARGET] if dialog else [])
    assert gui.progress.return_value.open.called is progress and (("info", f"Version v{TARGET} is available") in gui.shown()) is (off == "benchmark")


def test_the_window_does_not_update_next_to_a_benchmark_of_another_process(gui, monkeypatch, benchmark_lock):
    """`lgb benchmark` runs in a terminal while the window asks for the version: nothing is loaded, swapped or shown that could be clicked."""
    monkeypatch.setattr(gui.au, "install_kind", lambda: "appimage")
    benchmark_lock()
    gui.w._on_version_check(TARGET)
    assert gui.started() == {} and gui.dialogs == [] and not gui.progress.return_value.open.called


@pytest.mark.parametrize("status, toast", [("swapped", "success"), ("readonly", "warning"), ("refused", "warning"),
                                           ("cancelled", None), ("busy", None), ("waiting", None)])
def test_the_result_of_the_appimage_update_is_a_toast(gui, monkeypatch, status, toast):
    monkeypatch.setattr(gui.au, "install_kind", lambda: "appimage")
    gui.w._on_version_check(TARGET)
    text = f"{status}: https://linuxgamebench.com/faq.html#install-gui"
    gui.finish("AppImageUpdateWorker", gui.au.Result(status, text))
    assert [kind for kind, _ in gui.shown()] == ([toast] if toast else []) and all(text in shown for _, shown in gui.shown())


@pytest.mark.parametrize("outcome, restarts, dialog", [("UPDATED", [TARGET], []), ("NOT_UPDATED", [], [TARGET])])
def test_after_the_pipx_update_the_window_restarts_or_shows_the_old_dialog(gui, monkeypatch, outcome, restarts, dialog):
    monkeypatch.setattr(gui.au, "install_kind", lambda: "pipx")
    gui.w._on_version_check(TARGET)
    gui.finish("PipxUpdateWorker", getattr(gui.su, outcome))
    assert gui.restarts == restarts and gui.dialogs == dialog and len(gui.saved) == len(restarts)


def test_a_restart_that_cannot_exec_asks_to_start_the_app_again(gui, monkeypatch):
    def cannot(target):
        raise typer.Exit(0)
    monkeypatch.setattr(gui.au, "restart_same_command", cannot)
    monkeypatch.setattr(gui.au, "install_kind", lambda: "pipx")
    gui.w._on_version_check(TARGET)
    gui.finish("PipxUpdateWorker", gui.su.UPDATED)
    assert [(kind, "start the app again" in text) for kind, text in gui.shown()] == [("warning", True)] and gui.dialogs == []


@pytest.mark.parametrize("told, toasts", [(None, ["success"]), ("9.9.9", [])], ids=["current-version", "other-version"])
def test_a_window_started_again_by_the_update_says_so(gui, monkeypatch, told, toasts):
    monkeypatch.setenv("LGB_UPDATED_TO", told or settings.CLIENT_VERSION)
    gui.w._check_version()
    assert "LGB_UPDATED_TO" not in os.environ and gui.workers["UpdateCheckWorker"].return_value.start.called      # told once
    gui.w._on_version_check(None)
    assert [kind for kind, _ in gui.shown()] == toasts and all(f"Updated to v{settings.CLIENT_VERSION}" in text for _, text in gui.shown())


def test_starting_a_benchmark_stops_a_running_update(gui, monkeypatch):
    view = importlib.import_module("linux_game_benchmark.gui.views.benchmark_view")
    monkeypatch.setattr(view, "SystemInfoWorker", MagicMock())
    window = MagicMock()
    window._game = {"name": "Hades"}
    assert not gui.au.CANCEL.is_set()
    view.BenchmarkView._start_benchmark(window)
    assert gui.au.CANCEL.is_set()


# --- who asks the server, and who owns the update (idea 021, clarifications 2 and 3) ---

SERVICE = "The background service updates this device."


@pytest.fixture
def ask(gui, monkeypatch):
    """() -> the window starts up and asks for the version as it does at every start (the server answers TARGET); returns how
    many times the server was asked. The thread the window would start runs here, whichever of window and worker does the asking."""
    asked = []
    monkeypatch.setattr(BenchmarkAPIClient, "check_for_updates", lambda self: asked.append(1) or TARGET)

    def start():
        gui.w._check_version()
        if gui.workers["UpdateCheckWorker"].return_value.start.called:
            worker = importlib.import_module("linux_game_benchmark.gui.workers").UpdateCheckWorker
            worker.run(SimpleNamespace(finished=SimpleNamespace(emit=lambda answer: gui.finish("UpdateCheckWorker", answer))))
        return len(asked)
    return start


@pytest.mark.parametrize("off, asks", [(None, 1), ("stage", 1), ("api-url", 1), ("switch", 0), ("variable", 0)])
def test_the_window_does_not_ask_the_server_when_updating_is_off(gui, ask, monkeypatch, off, asks):
    """Off means off for every kind of installation, so the privacy policy can say the app asks nothing (clarification 3)."""
    monkeypatch.setattr(gui.au, "install_kind", lambda: "appimage")
    if off == "switch":
        gui.au.set_enabled(False)
    elif off == "variable":
        monkeypatch.setenv("LGB_NO_AUTOUPDATE", "1")
    elif off == "stage":
        monkeypatch.setenv("LGB_STAGE", "dev")
    elif off == "api-url":
        monkeypatch.setenv("LGB_API_URL", "http://127.0.0.1:1/api/v1")
    assert ask() == asks
    assert set(gui.started()) - {"UpdateCheckWorker"} == ({"AppImageUpdateWorker"} if off is None else set())
    assert gui.dialogs == ([TARGET] if off in ("stage", "api-url") else [])      # a test stage asks as before and shows the hand command


def test_with_the_service_the_window_loads_and_swaps_nothing_and_says_who_does(gui, ask, service_guard, monkeypatch):
    monkeypatch.setattr(gui.au, "install_kind", lambda: "appimage")
    service_guard()
    ask()
    assert gui.started().keys() <= {"UpdateCheckWorker"} and not gui.progress.return_value.open.called and gui.dialogs == []
    assert [SERVICE in text for _, text in gui.shown()] == [True]


@pytest.mark.parametrize("kind, worker, dialogs", [("pipx", "PipxUpdateWorker", []), ("none", None, [TARGET])])
def test_the_service_does_not_speak_for_a_window_that_is_no_appimage(gui, ask, service_guard, monkeypatch, kind, worker, dialogs):
    """The guard says who updates the AppImage. A pipx install beside it updates itself, anything else shows the hand command."""
    monkeypatch.setattr(gui.au, "install_kind", lambda: kind)
    service_guard()
    ask()
    assert set(gui.started()) - {"UpdateCheckWorker"} == ({worker} if worker else set()) and gui.dialogs == dialogs
    assert all(SERVICE not in text for _, text in gui.shown())


def test_without_the_guard_file_the_window_updates_as_before(gui, ask, monkeypatch):
    monkeypatch.setattr(gui.au, "install_kind", lambda: "appimage")
    ask()
    assert set(gui.started()) - {"UpdateCheckWorker"} == {"AppImageUpdateWorker"} and all(SERVICE not in text for _, text in gui.shown())


# --- the benchmark of the window holds the benchmark lock from setup to the end ---

@pytest.fixture
def view(lgb_home, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    module = importlib.import_module("linux_game_benchmark.gui.views.benchmark_view")
    monkeypatch.setattr(module, "SystemInfoWorker", MagicMock())
    monkeypatch.setattr(module, "MangoHudRestoreWorker", MagicMock())
    widget = module.BenchmarkView()
    widget.states = module.BenchmarkState
    yield widget
    widget.deleteLater()
    app.processEvents()


def test_the_window_holds_the_benchmark_lock_from_setup_until_results(view, lock_state):
    assert lock_state() == "free free"
    for state in (view.states.SETUP, view.states.LAUNCHING, view.states.WAITING, view.states.RECORDING, view.states.ANALYZING):
        view._set_state(state)
        assert lock_state() == "held free", state                        # shared: a second window or `lgb benchmark` may run beside it
    view._set_state(view.states.RESULTS)
    assert lock_state() == "free free"


@pytest.mark.parametrize("end", ["idle", "error", "cancel", "end-session", "record-again"])
def test_the_window_lets_the_benchmark_lock_go_when_the_benchmark_ends_any_way(view, lock_state, end):
    view._set_state(view.states.SETUP)
    assert lock_state() == "held free"
    {"idle": lambda: view._set_state(view.states.IDLE), "error": lambda: view._on_error("Setup failed: x"),
     "cancel": view._cancel_benchmark, "end-session": view._end_session, "record-again": view._record_again}[end]()
    assert lock_state() == "free free"


def test_a_second_state_change_during_the_benchmark_does_not_lose_the_lock(view, lock_state):
    view._set_state(view.states.SETUP)
    view._set_state(view.states.SETUP)
    view._set_state(view.states.LAUNCHING)
    assert lock_state() == "held free"
    view._set_state(view.states.IDLE)
    view._set_state(view.states.IDLE)
    assert lock_state() == "free free"                                     # and a lock that is not held is not "released" with an error


def test_the_start_button_takes_the_lock_before_anything_else_runs(view, lock_state):
    view._game = {"name": "Hades", "app_id": 0}
    view._start_benchmark()
    assert lock_state() == "held free"


# --- the worker of the AppImage update stands back for every benchmark ---

@pytest.mark.parametrize("how", ["benchmark-in-another-process", "benchmark-in-this-window"])
def test_the_appimage_worker_ends_the_update_for_a_benchmark_wherever_it_runs(gui, monkeypatch, benchmark_lock, how):
    workers = importlib.import_module("linux_game_benchmark.gui.workers")

    def update(target, cancel):
        benchmark_lock() if how == "benchmark-in-another-process" else gui.au.CANCEL.set()
        return gui.au.Result("cancelled" if cancel.wait(5) else "swapped")
    monkeypatch.setattr(gui.au, "update_appimage", update)
    emitted = []
    workers.AppImageUpdateWorker.run(SimpleNamespace(_target=TARGET, finished=SimpleNamespace(emit=emitted.append)))
    assert [result.status for result in emitted] == ["cancelled"]


# --- closing the window and the cancel button of the update ---

def test_closing_the_window_cancels_the_update_and_ends_a_thread_that_does_not_stop(monkeypatch, gui):
    from PySide6.QtWidgets import QMainWindow
    mw = importlib.import_module("linux_game_benchmark.gui.main_window")
    monkeypatch.setattr(QMainWindow, "closeEvent", lambda self, event: None)
    window = type("Window", (mw.MainWindow,), {"__init__": lambda self: None})()
    window._save_state = lambda: gui.saved.append(1)
    window._auth_worker, window._version_worker, window._update_worker = (MagicMock(), MagicMock(), MagicMock())
    for worker in (window._auth_worker, window._version_worker, window._update_worker):
        worker.isRunning.return_value = True                               # still running after quit() and wait()
    mw.MainWindow.closeEvent(window, MagicMock())
    assert gui.au.CANCEL.is_set() and gui.saved == [1]
    for worker in (window._auth_worker, window._version_worker, window._update_worker):
        assert worker.quit.called and worker.wait.call_args_list[0][0] == (2000,)
    assert window._update_worker.terminate.called and not window._auth_worker.terminate.called and not window._version_worker.terminate.called


def test_a_thread_that_has_ended_is_left_alone_when_the_window_closes(monkeypatch, gui):
    from PySide6.QtWidgets import QMainWindow
    mw = importlib.import_module("linux_game_benchmark.gui.main_window")
    monkeypatch.setattr(QMainWindow, "closeEvent", lambda self, event: None)
    window = type("Window", (mw.MainWindow,), {"__init__": lambda self: None})()
    window._save_state = lambda: None
    window._update_worker = MagicMock()
    window._update_worker.isRunning.return_value = False
    mw.MainWindow.closeEvent(window, MagicMock())
    assert not window._update_worker.terminate.called and not window._update_worker.quit.called


def test_cancel_in_the_progress_dialog_asks_the_step_to_stop_and_waits_for_its_end(monkeypatch, lgb_home):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    mw = importlib.import_module("linux_game_benchmark.gui.main_window")
    su = importlib.import_module("linux_game_benchmark.self_update")
    su.STOP.clear()
    dialog = mw._UpdateProgress(TARGET)
    try:
        dialog.reject()
        assert su.STOP.is_set() and not dialog._button.isEnabled() and dialog.result() == 0
        assert "Stopping" in dialog._label.text()
    finally:
        su.STOP.clear()
        dialog.deleteLater()


def test_a_new_pipx_update_starts_with_a_cleared_stop(monkeypatch, lgb_home):
    """The cancel of the last update must not end the next one before it begins."""
    workers = importlib.import_module("linux_game_benchmark.gui.workers")
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    su = importlib.import_module("linux_game_benchmark.self_update")
    seen = []
    monkeypatch.setattr(au, "update_pipx", lambda target, console, api: seen.append((su.STOP.is_set(), target)) or su.UPDATED)
    su.STOP.set()
    emitted = []
    try:
        workers.PipxUpdateWorker.run(SimpleNamespace(_target=TARGET, finished=SimpleNamespace(emit=emitted.append)))
    finally:
        su.STOP.clear()
    assert seen == [(False, TARGET)] and emitted == [su.UPDATED]


def test_a_pipx_update_that_raises_ends_as_not_updated(monkeypatch, lgb_home):
    workers = importlib.import_module("linux_game_benchmark.gui.workers")
    au = importlib.import_module("linux_game_benchmark.autoupdate")
    su = importlib.import_module("linux_game_benchmark.self_update")
    monkeypatch.setattr(au, "update_pipx", lambda *args: (_ for _ in ()).throw(RuntimeError("boom")))
    emitted = []
    workers.PipxUpdateWorker.run(SimpleNamespace(_target=TARGET, finished=SimpleNamespace(emit=emitted.append)))
    assert emitted == [su.NOT_UPDATED]
