"""A benchmark never touches Steam's localconfig.vdf (the old writer put MANGOHUD=1 into foreign blocks).

Every way that used to set/restore Steam launch options (GUI workers, `lgb benchmark`, BenchmarkRunner.run) runs on a
synthetic Steam tree. HOME, Steam path and config dir point into tmp_path, the game start is stubbed and the update
check is offline, so no real Steam or MangoHud file can be touched and nothing leaves the machine.
"""
import os
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

APP_ID = 424242
OLD_MTIME = 1_600_000_000  # files start old, so even a rewrite of identical bytes shows as a changed mtime
SRC = Path(__file__).resolve().parents[2] / "src" / "linux_game_benchmark"
SYSTEM = {"gpu": {"model": "Synthetic GPU", "driver_version": "1.0", "vulkan_version": "1.3"},
          "cpu": {"model": "Synthetic CPU"}, "os": {"name": "Linux", "kernel": "6.0"}, "ram": {"total_gb": 16}}


def node(key, items, depth):
    """Steam style text VDF: tabs, braces on their own lines; items are (key, value) pairs or rendered child nodes."""
    pad = "\t" * depth
    body = "".join(i if isinstance(i, str) else f'{pad}\t"{i[0]}"\t\t"{i[1]}"\n' for i in items)
    return f'{pad}"{key}"\n{pad}{{\n{body}{pad}}}\n'


def app(app_id, *items):
    return node(str(app_id), items, 5)


def localconfig(*apps):
    chain = node("apps", apps, 4)
    for depth, key in ((3, "Steam"), (2, "Valve"), (1, "Software")):
        chain = node(key, [chain], depth)
    return node("UserLocalConfigStore", [chain, node("friends", [("PersonaName", "synthetic")], 1)], 0)


PLAYED = ("LastPlayed", "1700000000")
OLD_BLOCKS = node("238960", [node("427520", [("LaunchOptions", "MANGOHUD=1 %command%")], 8), ("LaunchOptions", "")], 7)
STATES = {
    "a_target_mid_with_own_options": localconfig(app(220, PLAYED), app(APP_ID, PLAYED, ("LaunchOptions", "-novid")), app(730, PLAYED)),
    "b_target_first_flat": localconfig(app(APP_ID, PLAYED, ("Playtime", "77")), app(730, PLAYED)),
    "c_target_missing": localconfig(app(220, PLAYED), app(730, PLAYED)),
    "d_old_blocks_nested_like_thomas": localconfig(app(7, PLAYED, node("cloud", [("quota", "1000"), OLD_BLOCKS], 6)),
                                                   app(APP_ID, PLAYED), app(730, PLAYED)),
    "e_empty_apps_block": localconfig(),
    "f_no_localconfig": None,
}
OLD_CLIENT_BAKS = {"d_old_blocks_nested_like_thomas": localconfig(app(7, PLAYED), app(APP_ID, PLAYED))}  # left by old clients


def put(path, text):
    path.write_text(text)
    os.utime(path, (OLD_MTIME, OLD_MTIME))


def way_gui(base):
    pytest.importorskip("PySide6")
    from linux_game_benchmark.gui.workers import MangoHudRestoreWorker, MangoHudSetupWorker
    done = []
    setup = MangoHudSetupWorker(APP_ID, base / "logs")
    setup.finished.connect(lambda ok, error, log_dir: done.append((ok, error)))
    setup.run()  # the thread body, called directly
    MangoHudRestoreWorker(APP_ID).run()
    return [] if done == [(True, "")] else [f"GUI setup failed (the benchmark would not start): {done}"]


def way_cli(base):
    from linux_game_benchmark.cli import app as cli_app
    result = CliRunner().invoke(cli_app, ["benchmark", str(APP_ID)])  # game start is stubbed to fail: set + finally-restore run
    if result.exit_code != 1 or "Failed to launch game" not in result.output:
        return [f"CLI stopped early: {result.output[-300:]}"]
    return ["CLI warns about launch options"] if "Could not set launch options" in result.output else []


def way_runner(base):
    from linux_game_benchmark.benchmark.runner import BenchmarkConfig, BenchmarkRunner
    log = []
    BenchmarkRunner(output_dir=base / "results", on_status=log.append).run(
        BenchmarkConfig(app_id=APP_ID, game_name="Synthetic Game", warmup_runs=0, runs=0))
    return [line for line in log if "warning" in line.lower()]


WAYS = {"gui": way_gui, "cli": way_cli, "runner": way_runner}


def run_cell(mp, base, state, way):
    """Build the Steam tree for `state`, isolate everything under `base`, run `way`; returns (before, after, problems)."""
    from linux_game_benchmark.config.preferences import Preferences
    from linux_game_benchmark.config.settings import Settings
    from linux_game_benchmark.steam import library_scanner
    home, root = base / "home", base / "Steam"
    cfg = root / "userdata" / "12345" / "config"
    cfg.mkdir(parents=True)
    (root / "steamapps").mkdir()
    put(root / "steamapps" / f"appmanifest_{APP_ID}.acf",
        f'"AppState"\n{{\n\t"appid"\t\t"{APP_ID}"\n\t"name"\t\t"Synthetic Game"\n\t"installdir"\t\t"Synthetic"\n}}\n')
    for name, text in {"localconfig.vdf": STATES[state], "localconfig.vdf.bak": OLD_CLIENT_BAKS.get(state)}.items():
        if text is not None:
            put(cfg / name, text)
    mangohud = home / ".config" / "MangoHud"
    mangohud.mkdir(parents=True)
    (mangohud / "MangoHud.conf").write_text("fps\n# the user's own overlay\n")
    mp.setenv("HOME", str(home))
    mp.setenv("LGB_STEAM_PATH", str(root))
    mp.setattr(library_scanner, "STEAM_PATH_CANDIDATES", [])
    mp.setattr(Settings, "CONFIG_DIR", home / "lgb")
    mp.setattr(Settings, "CONFIG_FILE", home / "lgb" / "config.json")
    mp.setattr("linux_game_benchmark.config.preferences.preferences", Preferences())
    mp.setattr("linux_game_benchmark.api.client.check_for_updates", lambda: None)  # the CLI asks the server on every start
    mp.setattr("linux_game_benchmark.mangohud.manager.check_mangohud_installation", lambda: {"installed": True, "config_paths": []})
    mp.setattr("linux_game_benchmark.system.hardware_info.get_system_info", lambda: SYSTEM)
    mp.setattr("linux_game_benchmark.benchmark.runner.get_system_info", lambda: SYSTEM)
    mp.setattr("linux_game_benchmark.system.hardware_info.detect_discrete_gpu_pci", lambda: None)
    mp.setattr("linux_game_benchmark.benchmark.game_launcher.GameLauncher._find_steam", lambda self: base / "no-steam.sh")
    mp.setattr("linux_game_benchmark.benchmark.game_launcher.GameLauncher.launch", lambda self, *a, **k: False)
    assert Path.home() == home and library_scanner.find_steam_path() == root, "isolation failed: refusing to run"
    snapshot = lambda: {str(p.relative_to(base)): (p.read_bytes(), p.stat().st_mtime_ns)
                        for top in (root, mangohud) for p in top.rglob("*") if p.is_file()}
    before = snapshot()
    problems = WAYS[way](base)
    return before, snapshot(), problems


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("state", STATES)
def test_benchmark_leaves_localconfig_vdf_untouched(tmp_path, monkeypatch, state, way):
    before, after, problems = run_cell(monkeypatch, tmp_path, state, way)
    steam = lambda snapshot: {k: v for k, v in snapshot.items() if k.startswith("Steam/")}
    assert sorted(steam(after)) == sorted(steam(before)), "a file appeared or vanished in the Steam tree (a .bak?)"
    assert steam(after) == steam(before), "a Steam file was changed (bytes or mtime)"
    if way != "gui":  # the GUI restore worker still deletes the user's MangoHud.conf: pre-existing, see card 008 follow-up
        mango = lambda snapshot: {k: v[0] for k, v in snapshot.items() if "MangoHud" in k}
        assert mango(after) == mango(before) != {}, "MangoHud.conf not restored, or a backup/marker file is left over"
    assert problems == []


def test_no_module_touches_the_steam_launch_options_writer():
    assert not (SRC / "steam" / "launch_options.py").exists(), "the module is removed, not repaired"
    pattern = re.compile(r"launch_options\s+import|steam\.launch_options|import\s+launch_options|localconfig")
    hits = [f"{path.relative_to(SRC)}:{number}" for path in SRC.rglob("*.py")
            for number, line in enumerate(path.read_text().splitlines(), 1) if pattern.search(line)]
    assert hits == []
