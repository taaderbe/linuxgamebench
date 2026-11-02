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
from typing import Iterator, Optional

import httpx
import typer

from linux_game_benchmark import self_update
from linux_game_benchmark.signature import verify_file
from linux_game_benchmark.api.client import _is_newer_version
from linux_game_benchmark.config.settings import settings
from linux_game_benchmark.gui.update_info import pipx_from_github, site_url

IMAGE_NAME = "LinuxGameBench-x86_64.AppImage"
TEMP_PREFIX = ".lgb-download."
TEMP_MAX_AGE = 86400
MAX_IMAGE_BYTES = 2**30
MAX_NOTE_BYTES = 2**16                 # .sha256 and .sig: read before anything has been checked
SPARE_BYTES = 256 * 2**20              # left free on the disk after a download
HTTP_TIMEOUT = 30.0
SELF_CHECK_TIMEOUT = 120
WAITS = (3600, 6 * 3600, 24 * 3600)    # seconds after the first, second, third and later failure
UPDATE_TIMEOUT = self_update.UPDATE_TIMEOUT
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


def enabled() -> bool:
    return on_prod() and os.environ.get("LGB_NO_AUTOUPDATE") != "1" and switch_on()


def install_kind() -> str:
    if os.environ.get("APPIMAGE"):
        return "appimage"
    return "pipx" if pipx_from_github() else "none"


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


def note_failure(version: str) -> None:
    state = load_state()
    failures = state.get("failures", 0) if state.get("version") == version else 0
    _save_state({**state, "version": version, "failures": failures + 1, "failed_at": time.time()})


def note_success() -> None:
    state = load_state()
    _save_state({key: value for key, value in state.items() if key not in ("version", "failures", "failed_at")})


def may_try(version: str, now: float) -> bool:
    state = load_state()
    if state.get("version") != version:
        return True
    wait = WAITS[min(state.get("failures", 1), len(WAITS)) - 1]
    return not 0 <= now - state.get("failed_at", 0) < wait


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
    for path in folder.glob(TEMP_PREFIX + "*"):
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > TEMP_MAX_AGE:
                path.unlink()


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
    """The candidate runs here and is not older than `target` (a signed old release is still an old release)."""
    try:
        process = subprocess.Popen([str(candidate), "self-check"], env=_bundle_free_environment(), start_new_session=True,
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
    app = os.environ.get("APPIMAGE")
    if not app:
        return None
    app = Path(os.path.realpath(app))
    if os.access(app.parent, os.W_OK) and os.access(app, os.W_OK):
        return None
    return (f"v{target} is out, but this file cannot be replaced: {app}\n"
            f"Download it here: {site_url(settings.API_BASE_URL)}/faq.html#install-gui")


def update_appimage(target: str, cancel: threading.Event, keep_backup: bool = False, pending: Optional[Path] = None) -> Result:
    """Never raises. With `pending` a service still has to prove that the new version runs: the failures are forgotten then,
    not here, or a version that does not start would be tried again every hour for ever."""
    if not os.environ.get("APPIMAGE"):
        return Result("refused", "this is not an AppImage")
    app = Path(os.path.realpath(os.environ["APPIMAGE"]))
    with update_lock() as got:
        if not got:
            return Result("busy")
        hint = readonly_hint(target)
        if hint:
            return Result("readonly", hint)
        if not may_try(target, time.time()):
            return Result("waiting")
        candidate = None
        try:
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
    app = os.environ.get("APPIMAGE")
    if app:
        with contextlib.suppress(OSError):
            subprocess.Popen([app, "autoupdate-run"], env=_bundle_free_environment(), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- pipx ---

def show_manual(target: str, console, api_base_url: str) -> None:
    self_update.show_manual(console, api_base_url)


def update_pipx(target: str, console, api_base_url: str) -> str:
    with update_lock() as got:
        if got and may_try(target, time.time()):
            outcome = self_update.perform_update(target, console, api_base_url)
            if outcome == self_update.UPDATED:
                note_success()
            else:
                note_failure(target)
            return outcome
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
