"""The automatic update, shared by every kind of installation (no Qt in here).

AppImage (Deck service, desktop GUI and CLI): the release is downloaded beside the running file, checked with sha256 and its
signature, started once, then swapped in atomically; a running session keeps its old file. pipx: through
self_update.perform_update, from GitHub, so with the trust of `pipx upgrade` and without an AppImage signature. Everything else
never updates by itself. One switch for all of them, prod only; a failure never gets in the way of what the person wanted to do.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable, Iterator, Optional

import httpx
import typer

from linux_game_benchmark import self_update
from linux_game_benchmark.signature import verify_file
from linux_game_benchmark.api.client import _is_newer_version
from linux_game_benchmark.config.settings import settings
from linux_game_benchmark.gui.update_info import has_gui, pipx_from_github, site_url

IMAGE_NAME = "LinuxGameBench-x86_64.AppImage"
TEMP_PREFIX = ".lgb-download."
CHECK_PREFIX = ".lgb-check."
TEMP_MAX_AGE = 3600
MAX_IMAGE_BYTES = 2**30
MAX_NOTE_BYTES = 2**16                 # .sha256 and .sig: read before anything has been checked
SPARE_BYTES = 256 * 2**20              # left free on the disk after a download
HTTP_TIMEOUT = 30.0
SELF_CHECK_TIMEOUT = 120
WAITS = (3600, 6 * 3600, 24 * 3600)    # seconds after the first, second, third and later failure
UPDATE_TIMEOUT = self_update.UPDATE_TIMEOUT
WATCH_SECONDS = 0.5                    # how often a running update looks whether it is still welcome
SERVICE_UPDATES = "The background service updates this device."
BUNDLE_VARIABLES = ("PYTHONHOME", "LD_LIBRARY_PATH", "APPDIR", "APPIMAGE", "ARGV0", "OWD")

CANCEL = threading.Event()             # the GUI sets it when a benchmark starts


class UpdateRefused(Exception):
    """This download is not installed; the text says why."""


class UpdateCancelled(Exception):
    """Somebody needs the machine: everything is dropped."""


@dataclass
class Result:
    status: str     # swapped, busy, waiting, readonly, refused or cancelled
    text: str = ""


# --- switch and kind of installation ---

def on_prod() -> bool:
    return settings.CURRENT_STAGE == "prod" and not os.environ.get("LGB_API_URL")


def switch_on() -> bool:
    return settings._load_config().get("autoupdate") is not False


def set_enabled(on: bool) -> None:
    config = settings._load_config()
    config["autoupdate"] = on
    settings._save_config(config)


def asks_for_version() -> bool:
    """Off means no question to the server either. A test stage asks as before, it just never updates."""
    return os.environ.get("LGB_NO_AUTOUPDATE") != "1" and switch_on()


def enabled() -> bool:
    return on_prod() and asks_for_version()


def switch_text() -> str:
    if not switch_on():
        return "off"
    return "on" if enabled() else "on (not on this stage or with LGB_NO_AUTOUPDATE)"


def own_appimage() -> Optional[Path]:
    """The AppImage this code runs from. A child of another AppImage inherits its $APPIMAGE; that file is not ours to replace."""
    app, appdir = os.environ.get("APPIMAGE"), os.environ.get("APPDIR")
    if not app or not appdir or not Path(__file__).resolve().is_relative_to(os.path.realpath(appdir)):
        return None
    return Path(os.path.realpath(app))


def install_kind() -> str:
    if own_appimage():
        return "appimage"
    return "pipx" if pipx_from_github() else "none"


def service_updates() -> bool:
    """A Deck service is set up here: the check for a running game and the way back exist only there."""
    return settings.deck_guard_path().exists()


def update_way() -> str:
    """What the commands and the GUI do with a new version: "service", "appimage", "pipx" or "none"."""
    if not enabled():
        return "none"
    return "service" if service_updates() else install_kind()


# --- when was the last check, and how long does a failure wait ---

def _state_path() -> Path:
    return settings.CONFIG_DIR / "autoupdate.json"


def load_state() -> dict:
    try:
        state = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(state: dict) -> None:
    try:
        settings.ensure_config_dir()
        partial = _state_path().with_suffix(".tmp")
        partial.write_text(json.dumps(state))
        os.replace(partial, _state_path())
    except OSError:
        pass


def note_check() -> None:
    _save_state({**load_state(), "last_check": time.time()})


def _failures(state: dict, version: str) -> int:
    count = state.get("failures") if state.get("version") == version else 0
    return max(count, 0) if isinstance(count, int) else 0


def note_failure(version: str) -> None:
    state = load_state()
    _save_state({**state, "version": version, "failures": _failures(state, version) + 1, "failed_at": time.time()})


def note_success() -> None:
    state = load_state()
    _save_state({key: value for key, value in state.items() if key not in ("version", "failures", "failed_at")})


def may_try(version: str, now: float) -> bool:
    state = load_state()
    count, failed_at = _failures(state, version), state.get("failed_at")
    if not count or not isinstance(failed_at, (int, float)):
        return True
    return not 0 <= now - failed_at < WAITS[min(count, len(WAITS)) - 1]


@contextlib.contextmanager
def update_lock() -> Iterator[bool]:
    """True for the one process that may update. The file stays; the kernel drops the lock with the process."""
    try:
        settings.ensure_config_dir()
        handle = open(settings.CONFIG_DIR / "autoupdate.lock", "a")
    except OSError:
        yield False
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def hold_benchmark() -> Optional[IO]:
    """A shared lock for as long as a benchmark runs (several may run side by side); closing the file lets go. None: no lock
    was possible, and the benchmark runs all the same. benchmark_running only holds its exclusive try for a moment."""
    try:
        settings.ensure_config_dir()
        handle = open(settings.CONFIG_DIR / "benchmark.lock", "a")
    except OSError:
        return None
    for _ in range(5):
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return handle
        except OSError:
            time.sleep(0.01)
    handle.close()
    return None


@contextlib.contextmanager
def benchmark_guard() -> Iterator[None]:
    handle = hold_benchmark()
    try:
        yield
    finally:
        if handle is not None:
            handle.close()


def benchmark_running() -> bool:
    """Does any process hold the benchmark lock? The kernel drops it with the process, a crash leaves nothing behind."""
    try:
        with open(settings.CONFIG_DIR / "benchmark.lock", "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


@contextlib.contextmanager
def cancel_when(busy: Callable[[], bool]) -> Iterator[threading.Event]:
    """An event that gets set as soon as busy() is true, for an update that nothing else can stop from outside."""
    cancel, done = threading.Event(), threading.Event()

    def watch() -> None:
        while not (cancel.is_set() or done.wait(WATCH_SECONDS)):
            if busy():
                cancel.set()
    threading.Thread(target=watch, daemon=True, name="lgb-update-watch").start()
    try:
        yield cancel
    finally:
        done.set()


# --- the AppImage ---

def _bundle_free_environment() -> dict:
    """A program started from inside an AppImage must not inherit that AppImage's Python and libraries."""
    return {name: value for name, value in os.environ.items() if name not in BUNDLE_VARIABLES}


def _fetch_note(client: httpx.Client, url: str) -> str:
    body = b""
    with client.stream("GET", url) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > MAX_NOTE_BYTES:
                raise UpdateRefused("the server sent too much")
    return body.decode("ascii", "replace")


def _drop_old_temps(folder: Path) -> None:
    for path in [*folder.glob(TEMP_PREFIX + "*"), *folder.glob(CHECK_PREFIX + "*")]:
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > TEMP_MAX_AGE:
                shutil.rmtree(path) if path.is_dir() else path.unlink()


def _receive(response: httpx.Response, out, cancel: threading.Event) -> str:
    digest, written = hashlib.sha256(), 0
    for chunk in response.iter_bytes(2**16):
        if cancel.is_set():
            raise UpdateCancelled()
        written += len(chunk)
        if written > MAX_IMAGE_BYTES:
            raise UpdateRefused("the download is too large")
        digest.update(chunk)
        out.write(chunk)
    out.flush()
    os.fsync(out.fileno())
    return digest.hexdigest()


def fetch_appimage(target: str, app: Path, cancel: threading.Event) -> Path:
    """A checked, executable candidate beside `app` (same file system, and /tmp is often noexec). Signature and sha256 come
    first: without them nothing large is downloaded. Any failure leaves no file behind."""
    if cancel.is_set():
        raise UpdateCancelled()
    base = f"{site_url(settings.API_BASE_URL)}/downloads/{IMAGE_NAME}"
    candidate = None
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
            expected = _fetch_note(client, f"{base}.sha256").split()[0].lower()
            signed = _fetch_note(client, f"{base}.sig")
            _drop_old_temps(app.parent)
            with client.stream("GET", base) as response:
                response.raise_for_status()
                size = int(response.headers.get("content-length") or 0)
                if size > MAX_IMAGE_BYTES or shutil.disk_usage(app.parent).free < size + SPARE_BYTES:
                    raise UpdateRefused("not enough free disk space")
                descriptor, name = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=app.parent)
                candidate = Path(name)
                with os.fdopen(descriptor, "wb") as out:
                    digest = _receive(response, out, cancel)
        if digest != expected:
            raise UpdateRefused("the checksum does not match")
        if not verify_file(candidate, signed):
            raise UpdateRefused("the signature does not match")
        candidate.chmod(0o755)
        return candidate
    except Exception as exc:
        if candidate is not None:
            candidate.unlink(missing_ok=True)
        if isinstance(exc, (UpdateRefused, UpdateCancelled)):
            raise
        raise UpdateRefused(f"download failed ({type(exc).__name__})") from None


def self_check(candidate: Path, target: str) -> bool:
    """The candidate runs here and is not older than `target` (a signed old release is still an old release). Without FUSE it
    unpacks itself to TMPDIR, 500 MB each time: into a folder of ours, so that nothing of it stays in /tmp."""
    environment, scratch = _bundle_free_environment(), None
    try:
        if environment.get("APPIMAGE_EXTRACT_AND_RUN") == "1":
            scratch = environment["TMPDIR"] = tempfile.mkdtemp(prefix=CHECK_PREFIX, dir=candidate.parent)
        return _starts(candidate, target, environment)
    except OSError:
        return False
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def _starts(candidate: Path, target: str, environment: dict) -> bool:
    try:
        process = subprocess.Popen([str(candidate), "self-check"], env=environment, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, errors="replace")
    except OSError:
        return False
    try:
        output, _ = process.communicate(timeout=SELF_CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)        # an AppImage is more than one process
        process.wait()
        return False
    found = re.search(r"^LGB-SELF-CHECK (\S+)$", output, re.M)
    return process.returncode == 0 and found is not None and not _is_newer_version(target, found.group(1))


def swap_appimage(candidate: Path, app: Path, keep_backup: bool, pending: Optional[Path] = None, target: str = "") -> None:
    """os.replace: whoever runs the old file keeps it until they end. The backup is a second name for the old file."""
    candidate.chmod(0o755)
    if keep_backup:
        spare = app.with_name(TEMP_PREFIX + "backup")
        spare.unlink(missing_ok=True)
        try:
            os.link(app, spare)
        except OSError:
            shutil.copy2(app, spare)
        os.replace(spare, app.with_name(app.name + ".bak"))
    if pending is not None:
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(f"{target}\n")
    os.replace(candidate, app)


def readonly_hint(target: str) -> Optional[str]:
    """What to tell the person when this AppImage cannot be replaced (a read-only file system answers no here as well)."""
    app = own_appimage()
    if app is None or (os.access(app.parent, os.W_OK) and os.access(app, os.W_OK)):
        return None
    return (f"v{target} is out, but this file cannot be replaced: {app}\n"
            f"Download it here: {site_url(settings.API_BASE_URL)}/faq.html#install-gui")


def update_appimage(target: str, cancel: threading.Event, keep_backup: bool = False, pending: Optional[Path] = None,
                    force: bool = False) -> Result:
    """Never raises. With `pending` a service still has to prove that the new version runs: the failures are forgotten then,
    not here, or a version that does not start would be tried again every hour for ever. `force`: somebody asked for this one
    update, the wait after a failure does not apply."""
    app = own_appimage()
    if app is None:
        return Result("refused", "this is not our AppImage")
    with update_lock() as got:
        if not got:
            return Result("busy")
        hint = readonly_hint(target)
        if hint:
            return Result("readonly", hint)
        candidate = None
        try:
            if not force and not may_try(target, time.time()):
                return Result("waiting")
            candidate = fetch_appimage(target, app, cancel)
            if not self_check(candidate, target):
                raise UpdateRefused("the new version does not start")
            if cancel.is_set():
                raise UpdateCancelled()
            swap_appimage(candidate, app, keep_backup, pending, target)
            candidate = None
        except UpdateCancelled:
            return Result("cancelled")
        except UpdateRefused as exc:
            note_failure(target)
            return Result("refused", str(exc))
        except Exception as exc:
            note_failure(target)
            return Result("refused", f"the update failed ({type(exc).__name__})")
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
    if pending is None:
        note_success()
    return Result("swapped", f"Updated to v{target}, active on next start")


def spawn_background() -> None:
    """Start the AppImage on its own to update itself; it outlives this command."""
    app = own_appimage()
    if app:
        with contextlib.suppress(OSError):
            subprocess.Popen([str(app), "autoupdate-run"], env=_bundle_free_environment(), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- pipx ---

def show_manual(target: str, console, api_base_url: str) -> None:
    self_update.show_manual(console, api_base_url)


def update_pipx(target: str, console, api_base_url: str) -> str:
    with update_lock() as got:
        if got and may_try(target, time.time()):
            return _install_pipx(target, console, api_base_url)
    show_manual(target, console, api_base_url)
    return self_update.NOT_UPDATED


def _install_pipx(target: str, console, api_base_url: str) -> str:
    """A release that does not start would otherwise stop every pipx client without a click, and could not repair itself."""
    commit, gui = self_update.installed_commit(), has_gui()
    outcome = self_update.perform_update(target, console, api_base_url)
    if outcome != self_update.UPDATED:
        if not self_update.STOP.is_set():              # the person pressed Cancel: nothing failed
            note_failure(target)
        return outcome
    if self_check(Path(sys.executable).with_name("lgb"), "0"):
        note_success()
        return outcome
    note_failure(target)
    if commit and self_update.rollback(commit, gui):
        console.print(f"v{target} does not start here, the version from before is back.", markup=False, soft_wrap=True)
    else:
        show_manual(target, console, api_base_url)
    return self_update.NOT_UPDATED


def restart_same_command(target: str) -> None:
    """Go on in the new version with the same arguments. LGB_UPDATED_TO tells the new process, which never updates again."""
    os.environ["LGB_UPDATED_TO"] = target
    path = shutil.which(sys.argv[0]) or os.path.abspath(sys.argv[0])
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execv(path, [path, *sys.argv[1:]])
    except OSError:
        print(f"Updated to v{target}. Please run the command again.")
        raise typer.Exit(0)
