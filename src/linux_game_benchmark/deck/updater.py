"""The Deck service keeps itself current, between games.

The service loop calls tick() a few times a second, so tick() only looks at the clock; the question to the server and the
download run in a thread. Nothing is asked or downloaded unless the service was started by systemd from an AppImage with the
guard script in place: the guard (deck/setup.py) is what brings the old AppImage back when the new one does not start.
"""

from __future__ import annotations

import os
import random
import threading
import time
from typing import Callable, Optional

from linux_game_benchmark import autoupdate
from linux_game_benchmark.api import client as api_client
from linux_game_benchmark.config.settings import settings
from linux_game_benchmark.deck import config as deck_config
from linux_game_benchmark.deck import setup as deck_setup

FIRST_CHECK = (60, 300)                  # seconds after the start: not every Deck in the same second
CHECK_EVERY = 6 * 3600
CHECK_SPREAD = 1800
BUSY_LOOK_AGAIN = 30                     # a game runs: looked at again this often, not at every tick
AFTER_CANCEL = 1800                      # a download a game interrupted starts over this soon
HEALTHY_AFTER = 120                      # a new version that runs this long stays


def pending_path():
    return deck_config.data_dir() / "update-pending"


class DeckUpdater:
    def __init__(self, busy: Callable[[], bool], say: Callable[[str], None]):
        self.busy, self.say = busy, say
        self._started: Optional[float] = None
        self._next = 0.0
        self._worker: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._swapped = False
        self._settled = False

    def tick(self, now: float) -> bool:
        """True: the new AppImage is in place and nothing is going on, the service should end so that systemd starts it."""
        if self._started is None:
            self._started, self._next = now, now + random.uniform(*FIRST_CHECK)
            self._note_rollback()
        if self._worker is not None and self._worker.is_alive():
            if self.busy():
                self._cancel.set()
            return False
        if self._swapped or self._behind_pending():
            return not self.busy()
        if not self._settled and now - self._started >= HEALTHY_AFTER:
            self._settled = True
            self._settle()
        if now < self._next:
            return False
        if not self._allowed():
            self._next = now + CHECK_EVERY
        elif self.busy():
            self._next = now + BUSY_LOOK_AGAIN
        else:
            self._next = now + CHECK_EVERY + random.uniform(-CHECK_SPREAD, CHECK_SPREAD)
            self._cancel = threading.Event()
            self._worker = threading.Thread(target=self._work, args=(self._cancel,), daemon=True, name="lgb-update")
            self._worker.start()
        return False

    @staticmethod
    def _behind_pending() -> bool:
        """`deck update` swapped the file while a game ran, this process is still the old program. Only newer counts (a release
        may report more than the server announced), and only before the first start of it: a restart that brought nothing
        must not be repeated."""
        try:
            pending = pending_path().read_text().strip()
        except OSError:
            return False
        return api_client._is_newer_version(pending, settings.CLIENT_VERSION) and not pending_path().with_name("update-tries").exists()

    @staticmethod
    def _allowed() -> bool:
        return (bool(os.environ.get("INVOCATION_ID")) and autoupdate.install_kind() == "appimage"
                and autoupdate.enabled() and deck_setup.guard_path().exists())

    def _work(self, cancel: threading.Event) -> None:
        try:
            autoupdate.note_check()
            target = api_client.BenchmarkAPIClient().check_for_updates()
            if not target or cancel.is_set():
                return
            result = autoupdate.update_appimage(target, cancel, keep_backup=True, pending=pending_path())
            if result.status == "swapped":
                self.say(f"updated to v{target}, restarting when nothing is going on")
                self._swapped = True
            elif result.status == "cancelled":
                self._next = time.time() + AFTER_CANCEL
            elif result.text:
                self.say(f"no update to v{target}: {result.text}")
        except Exception as exc:                 # a thread of its own: nothing here may reach the recorder
            self.say(f"update check failed ({type(exc).__name__})")

    def _settle(self) -> None:
        """This version has run long enough: no way back needed, and earlier failures are history."""
        if pending_path().exists():
            autoupdate.note_success()
        for path in (pending_path(), pending_path().with_name("update-tries")):
            path.unlink(missing_ok=True)

    def _note_rollback(self) -> None:
        path = pending_path().with_name("update-rolled-back")
        try:
            version = path.read_text().strip()
        except OSError:
            return
        path.unlink(missing_ok=True)
        autoupdate.note_failure(version)
        self.say(f"the update to v{version} did not start, back on this version")
