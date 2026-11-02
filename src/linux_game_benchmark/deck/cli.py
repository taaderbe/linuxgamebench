"""`lgb deck ...` - everything the Steam Deck needs, in a handful of commands."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
import webbrowser
from typing import Optional

import typer
from rich.console import Console

from linux_game_benchmark.deck import config as deck_config
from linux_game_benchmark.deck import setup as deck_setup
from linux_game_benchmark.deck.overview import chord_words
from linux_game_benchmark.deck.chord import (
    ChordLearner, GamepadReader, chord_label, game_or_desktop, user_manager_cgroup, format_chord, parse_chord,
)
from linux_game_benchmark.deck.detect import detect_steam_deck

def _machine_busy() -> bool:
    """Another process asks: what the service last wrote (if it is alive) and the running games."""
    from linux_game_benchmark.deck.game import running_steam_games

    try:
        info = json.loads((deck_config.data_dir() / "status.json").read_text())
        recording = time.time() - info.get("time", 0) < 30 and info.get("phase") != "idle"
    except (OSError, ValueError, TypeError, AttributeError):
        recording = False
    return recording or bool(running_steam_games())


def record_with_text(cfg: "deck_config.DeckConfig") -> str:
    """The last lines of the setup: how to record, in the words printed on the Deck's buttons."""
    return (f"Record with: [bold]{chord_words(cfg.chord, hint=True)}[/bold]. It records {cfg.record_seconds:.0f} s, "
            f"stops by itself{' and uploads' if cfg.auto_upload else ''} (the same chord ends it earlier).")


deck_app = typer.Typer(help="Steam Deck: record with a controller chord, upload automatically.", no_args_is_help=True)
console = Console()


@deck_app.command()
def setup(
    yes: bool = typer.Option(False, "--yes", "-y", help="No questions: auto-upload on, pair if needed"),
    anonymous: bool = typer.Option(False, "--anonymous", envvar="LGB_ANON",
                                   help="No account: recordings upload anonymously (link one any time with: deck link)"),
    no_pair: bool = typer.Option(False, "--no-pair", hidden=True, help="Same as --anonymous"),
    force: bool = typer.Option(False, "--force", help="Set up even if this is not a Steam Deck"),
    seconds: Optional[int] = typer.Option(None, "--seconds", help="Length of one recording in seconds (30-300, default 60)"),
    link_ticket: Optional[str] = typer.Option(None, "--link-ticket", envvar="LGB_LINK_TICKET", hidden=True,
                                              help="One-time key from the install file of the website (the installer passes it on)"),
) -> None:
    """One-time setup (safe to run again): recorder, background service, sounds, account link."""
    os.environ.pop("LGB_LINK_TICKET", None)          # a secret: not for the child processes started below
    deck = detect_steam_deck()
    if deck.is_deck:
        console.print(f"[green]{deck.name} detected[/green]"
                      f"{' (SteamOS ' + deck.steamos_version + ')' if deck.steamos_version else ''}")
        if deck.handheld:
            console.print("[dim]Only the Steam Deck is verified on real hardware - on this handheld some values may be missing "
                          "and the controller chord may differ. Please tell us what you find.[/dim]")
    elif not force:
        console.print("[yellow]This does not look like a Steam Deck or another supported handheld "
                      "(ROG Ally, Legion Go, MSI Claw, AYANEO, GPD, ONEXPLAYER). Use --force to set it up anyway.[/yellow]")
        raise typer.Exit(1)

    cfg = deck_config.DeckConfig.load()
    if seconds is not None:
        cfg.record_seconds = float(min(max(seconds, cfg.min_seconds), cfg.max_seconds))
    if not yes:
        cfg.auto_upload = typer.confirm("Upload every recording automatically as soon as it is done?", default=True)
    cfg.save()

    deck_setup.write_mangohud_conf()
    deck_setup.write_env_file()
    deck_setup.ensure_sounds()
    deck_setup.write_link_launcher()
    ok, message = deck_setup.install_service()
    console.print(f"{'[green]✓[/green]' if ok else '[red]✗[/red]'} background service: {message}")

    from linux_game_benchmark.api.auth import is_logged_in
    if link_ticket and not (anonymous or no_pair) and _redeem_ticket(link_ticket):
        pass
    elif is_logged_in():
        console.print("[green]✓[/green] account already linked")
    elif anonymous or no_pair:
        console.print("[green]✓[/green] no account: recordings upload anonymously")
        _link_later_hint()
    elif yes or typer.confirm("Link your Linux Game Bench account now? (optional, no password needed)", default=True):
        if _pair(allow_skip=True) != "linked":
            _link_later_hint()
    else:
        console.print("[green]✓[/green] no account: recordings upload anonymously")
        _link_later_hint()

    console.print("\n" + record_with_text(cfg))
    console.print("[bold]Now switch back to Game Mode - that is all.[/bold]")
    console.print("[dim]If the controller does not react after the switch, press the Steam button once (or restart the Deck) - that is SteamOS, not Linux Game Bench.[/dim]")


def _redeem_ticket(ticket: str) -> bool:
    """Link the account with the key the website's install file carried. False = it did not work (the caller goes on
    with the normal way: a code to approve, or no account)."""
    from linux_game_benchmark.deck import pairing

    try:
        session = pairing.redeem(ticket)
    except pairing.PairingError as exc:
        console.print(f"[yellow]The account link from the install file did not work:[/yellow] {exc}")
        console.print("  The key works once and for 30 minutes. Download the file again while you are logged in - or link with a code instead.")
        return False
    console.print(f"[green]✓ linked as {session.get_username()}[/green] (from the install file)")
    return True


def _link_later_hint() -> None:
    console.print("  An account is optional. To link one any time:")
    console.print(f"    [bold]{deck_setup.app_command()} deck link[/bold]")
    console.print('    or open "Linux Game Bench - link account" in the application menu (Desktop Mode),')
    console.print("    or use the Steam Deck tab of the app.")


def _pair(allow_skip: bool = False) -> str:
    """Run the account link. Returns "linked", "skipped" (Enter pressed) or "failed"."""
    from linux_game_benchmark.deck import pairing
    from linux_game_benchmark.deck.ttyinput import EnterWatcher

    watcher = EnterWatcher() if allow_skip else None
    can_skip = watcher is not None and watcher.available

    def show(info: dict) -> None:
        console.print(f"\nOn your phone or PC open  [bold cyan]{info['verification_url']}[/bold cyan]")
        console.print(f"and enter the code  [bold yellow]{info['user_code']}[/bold yellow]\n")
        complete = info.get("verification_url_complete")
        if complete and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            webbrowser.open(complete or info["verification_url"])
        console.print("[dim]Waiting for approval..." + (" (press Enter to continue without an account)" if can_skip else "") + "[/dim]")

    try:
        session = pairing.pair(show, interrupt=watcher.wait if can_skip else None)
    except pairing.PairingSkipped:
        console.print("[green]✓[/green] continuing without an account - recordings upload anonymously")
        return "skipped"
    except pairing.PairingError as exc:
        console.print(f"[red]Linking failed:[/red] {exc}")
        return "failed"
    finally:
        if watcher is not None:
            watcher.close()
    console.print(f"[green]✓ linked as {session.get_username()}[/green]")
    return "linked"


@deck_app.command(name="link")
def link(
    again: bool = typer.Option(False, "--again", help="Link even if an account is already linked (replaces it)"),
    pause: bool = typer.Option(False, "--pause", help="Wait for Enter before closing (used by the menu entry)"),
) -> None:
    """Link this Deck to your account with a short code - optional, uploads work without one."""
    from linux_game_benchmark.api.auth import get_current_session

    session = get_current_session()
    result = "linked"
    if session and not again:
        console.print(f"Already linked as [bold]{session.get_username()}[/bold]. "
                      f"To use another account: {deck_setup.app_command()} deck unlink, then deck link.")
    else:
        result = _pair(allow_skip=True)
    if pause:
        try:
            input("\nPress Enter to close this window ... ")
        except EOFError:
            pass
    raise typer.Exit(1 if result == "failed" else 0)


deck_app.command(name="pair", hidden=True)(link)             # the first name of the command


@deck_app.command()
def unlink() -> None:
    """Stop using your account on this Deck: recordings upload anonymously again."""
    from linux_game_benchmark.api.auth import get_current_session, logout

    session = get_current_session()
    if session is None:
        console.print("No account is linked - recordings already upload anonymously.")
        return
    name = session.get_username()
    ok, message = logout()
    if not ok:
        console.print(f"[red]{message}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]✓[/green] {name} unlinked - recordings upload anonymously now. Link again any time: {deck_setup.app_command()} deck link")


@deck_app.command()
def run() -> None:
    """Run the recorder in the foreground (the background service does exactly this)."""
    from linux_game_benchmark.deck.queue import Queue
    from linux_game_benchmark.deck.service import DeckService, run_forever
    from linux_game_benchmark.deck.updater import DeckUpdater

    cfg = deck_config.DeckConfig.load()
    deck = detect_steam_deck()
    sounds = deck_setup.ensure_sounds()

    def play(name: str) -> None:
        if name in sounds:
            deck_setup.play(sounds[name])

    stopping = {"flag": False}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.update(flag=True))

    manager = user_manager_cgroup()
    reader = GamepadReader(hid_wanted=lambda: game_or_desktop(manager))   # the Deck's own buttons only while a game can run
    service = DeckService(
        cfg, deck,
        queue=Queue(deck_config.queue_dir()),
        log_dir=deck_config.log_dir(),
        mangoapp_log_dir=deck_config.mangoapp_log_dir(),
        mangoapp_intake_dir=deck_config.mangoapp_intake_dir(),
        work_dir=deck_config.data_dir() / "work",
        play=play,
        say=lambda text: print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True),
        status_file=deck_config.data_dir() / "status.json",
    )
    service.updater = DeckUpdater(busy=service.busy, say=service.say)
    print(f"Linux Game Bench Deck recorder - chord {cfg.chord}, auto-upload {'on' if cfg.auto_upload else 'off'}", flush=True)
    service.recover()                                   # a log a crashed predecessor left running would show its red dot for ever
    try:
        run_forever(service, reader, stop=lambda: stopping["flag"])
    finally:
        service.close()                                 # never leave Steam's overlay program logging
        reader.close()
    if service.restart_wanted:
        raise SystemExit(75)                            # an exit systemd restarts (Restart=on-failure): the new AppImage runs


@deck_app.command()
def status() -> None:
    """What is set up, is the service running, what happened to the latest recordings."""
    from linux_game_benchmark import autoupdate
    from linux_game_benchmark.api.auth import get_current_session
    from linux_game_benchmark.config.settings import settings
    from linux_game_benchmark.deck.queue import Queue

    deck = detect_steam_deck()
    cfg = deck_config.DeckConfig.load()
    console.print(f"Device:      {deck.name if deck.is_deck else 'not a supported handheld'}"
                  f"{' (Game Mode)' if deck.game_mode else ''}")
    console.print(f"Service:     {deck_setup.service_state()}")
    last_check = autoupdate.load_state().get("last_check")
    console.print(f"Version:     {settings.CLIENT_VERSION}   auto-update: {autoupdate.switch_text()}   "
                  f"last check: {time.strftime('%Y-%m-%d %H:%M', time.localtime(last_check)) if last_check else 'never'}")
    console.print(f"Chord:       {chord_label(cfg.chord)}   recording: {cfg.record_seconds:.0f} s   "
                  f"auto-upload: {'on' if cfg.auto_upload else 'off'}")
    session = get_current_session()
    console.print(f"Account:     {session.get_username() if session else 'none - uploads are anonymous (link: ' + deck_setup.app_command() + ' deck link)'}")
    reader = GamepadReader()
    pads = reader.rescan()
    console.print(f"Controller:  {', '.join(pads) if pads else 'no gamepad found'}"
                  f"{'  (no permission for ' + ', '.join(reader.denied) + ')' if reader.denied else ''}")
    reader.close()
    conf_ok = deck_setup.is_managed(deck_setup.mangohud_conf_path())
    console.print(f"MangoHud:    {'configured' if conf_ok else 'not configured (lgb deck setup)'}")
    overlay_ok = deck_setup.unit_path().exists()
    game_mode = ("every game is recorded (OpenGL, Vulkan, Proton); with Steam's performance overlay on, a red dot shows meanwhile"
                 if overlay_ok else "not set up (lgb deck setup)")
    console.print(f"Game Mode:   {game_mode}")
    if deck.game_mode and deck_setup.game_mode_layer_leak():
        console.print("[yellow]Game Mode:   Steam still carries MANGOHUD=1 - games show a second overlay next to Steam's. "
                      "Run: " + deck_setup.app_command() + " deck setup, then switch to Desktop Mode and back once.[/yellow]")
    items = Queue(deck_config.queue_dir()).items()
    console.print(f"Recordings:  {len(items)}  (" + ", ".join(
        f"{n} {s}" for s, n in sorted({s: sum(1 for i in items if i.status == s) for s in {i.status for i in items}}.items())) + ")")
    for item in items[-5:]:
        meta = item.meta
        console.print(f"  {item.id}  {meta.get('game_name') or '?'}  {meta.get('seconds', 0):.0f}s  [{item.status}]"
                      f"{'  ' + meta['url'] if meta.get('url') else ''}{'  ' + meta['error'] if meta.get('error') else ''}")
    status_file = deck_config.data_dir() / "status.json"
    try:
        info = json.loads(status_file.read_text())
        age = time.time() - info.get("time", 0)
        console.print(f"Recorder:    {info.get('phase')} (updated {age:.0f}s ago) - {info.get('message') or ''}")
    except (OSError, ValueError):
        console.print("Recorder:    no status yet (service not started?)")


@deck_app.command()
def update() -> None:
    """Look for a new version now and install it (never while a game runs or a recording is going on)."""
    from linux_game_benchmark import autoupdate
    from linux_game_benchmark.api.client import check_for_updates
    from linux_game_benchmark.config.settings import settings
    from linux_game_benchmark.deck import updater

    if autoupdate.install_kind() != "appimage" or not autoupdate.on_prod():
        console.print("This only updates the release AppImage. Run this installation's own update:")
        autoupdate.show_manual(settings.CLIENT_VERSION, console, settings.API_BASE_URL)
        raise typer.Exit(1)
    if _machine_busy():
        console.print("[yellow]A game or a recording is running. Try again when it is over.[/yellow]")
        raise typer.Exit(1)
    autoupdate.note_check()
    target = check_for_updates()
    if not target:
        console.print(f"v{settings.CLIENT_VERSION} is up to date (or the server cannot be reached).", markup=False)
        return
    console.print(f"Updating to v{target} ...", markup=False)
    with autoupdate.cancel_when(_machine_busy) as cancel:
        result = autoupdate.update_appimage(target, cancel, keep_backup=True, pending=updater.pending_path(), force=True)
    if result.status != "swapped":
        reason = {"busy": "another update is running", "waiting": "the last try failed, the next one has to wait"}
        console.print(result.text or reason.get(result.status, result.status), markup=False, soft_wrap=True)
        raise typer.Exit(1)
    if _machine_busy():
        console.print(f"[green]✓[/green] updated to v{target}. The new version starts when the game is over.")
        return
    console.print(f"[green]✓[/green] updated to v{target}, restarting the service")
    try:
        deck_setup.restart_service()
    except (OSError, subprocess.SubprocessError) as exc:
        console.print(f"Restart it yourself: systemctl --user restart {deck_setup.UNIT_NAME} ({exc})", markup=False, soft_wrap=True)


@deck_app.command(name="autoupdate")
def autoupdate_switch(state: str = typer.Argument(..., help="on or off")) -> None:
    """Turn the automatic update on or off (the same switch as: lgb config autoupdate)."""
    from linux_game_benchmark import autoupdate

    if state not in ("on", "off"):
        console.print("[red]Please say on or off.[/red]")
        raise typer.Exit(1)
    autoupdate.set_enabled(state == "on")
    console.print(f"Auto-update: {state}")


@deck_app.command()
def chord(
    set_to: Optional[str] = typer.Option(None, "--set", help="e.g. L1+R1>VIEW (hold L1 and R1, press VIEW)"),
    learn: bool = typer.Option(False, "--learn", help="Press and hold two buttons, then press a third"),
) -> None:
    """Show, set or learn the recording chord."""
    cfg = deck_config.DeckConfig.load()
    if learn:
        reader = GamepadReader()
        if not reader.rescan():
            console.print("[red]No gamepad found.[/red]" + (" No permission for: " + ", ".join(reader.denied) if reader.denied else ""))
            raise typer.Exit(1)
        console.print("Hold two buttons, then press a third one ... (Ctrl+C to abort)")
        learner = ChordLearner()
        try:
            while True:
                for code, value in reader.read(0.5):
                    found = learner.feed(code, value)
                    if found:
                        set_to = format_chord(found)
                        raise StopIteration
        except StopIteration:
            pass
        finally:
            reader.close()
    if set_to:
        try:
            parse_chord(set_to)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        cfg.chord = format_chord(parse_chord(set_to))
        cfg.save()
        console.print(f"[green]Chord set to {chord_label(cfg.chord)}[/green] (restart the service: systemctl --user restart lgb-deck)")
        return
    console.print(f"Current chord: {chord_label(cfg.chord)}  ({chord_words(cfg.chord, hint=True)})")


@deck_app.command()
def upload() -> None:
    """Upload everything that is still waiting (offline recordings) right now."""
    from linux_game_benchmark.deck.queue import Queue
    from linux_game_benchmark.deck.service import DeckService

    cfg = deck_config.DeckConfig.load()
    service = DeckService(cfg, detect_steam_deck(), queue=Queue(deck_config.queue_dir()),
                          log_dir=deck_config.log_dir(), work_dir=deck_config.data_dir() / "work",
                          say=lambda text: console.print(text))
    waiting = [i for i in service.queue.items() if i.status in ("pending", "local", "failed")]
    if not waiting:
        console.print("Nothing waiting.")
        return
    for item in waiting:
        service.upload_item(item)


@deck_app.command()
def remove() -> None:
    """Undo the setup (service, MangoHud config, environment). Recordings stay."""
    for path in deck_setup.remove_all():
        console.print(f"removed {path}")
    console.print("Done. Switch to Desktop Mode and back (or reboot) to stop MangoHud loading.")
