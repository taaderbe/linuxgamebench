"""Upload response extras (share link, standing, pioneer) and re-run hints."""

import ast
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from linux_game_benchmark.api.client import BenchmarkAPIClient, upload_benchmark as upload_via_module
from linux_game_benchmark.benchmark import env_tracker
from linux_game_benchmark.config.settings import settings


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(type(settings), "AUTH_FILE", tmp_path / "auth.json")       # never the real login of whoever runs the tests
    return tmp_path


SYSTEM = {"gpu": "RX 7900 XTX", "gpu_driver": "25.1.0", "kernel": "6.17", "proton_build": "proton-9.0-4f"}


class TestEnvTracker:
    def test_record_and_no_change(self, config_dir):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        assert (config_dir / "last_env.json").exists()
        assert env_tracker.driver_changes("RX 7900 XTX", "25.1.0") == []

    def test_driver_change_detected(self, config_dir):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        changes = env_tracker.driver_changes("RX 7900 XTX", "25.2.0")
        assert changes == [{"app_id": 238960, "name": "Path of Exile", "old": "25.1.0", "new": "25.2.0"}]

    def test_other_gpu_ignored(self, config_dir):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        assert env_tracker.driver_changes("RTX 4070", "580.1") == []

    def test_unknown_current_driver_no_hint(self, config_dir):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        assert env_tracker.driver_changes("RX 7900 XTX", None) == []

    def test_proton_change_detected(self, config_dir, tmp_path):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        prefix = tmp_path / "compatdata" / "238960"
        prefix.mkdir(parents=True)
        with patch("linux_game_benchmark.steam.proton_detect._compatdata_dirs", return_value=[prefix]), \
             patch("linux_game_benchmark.steam.proton_detect.read_prefix_proton",
                   return_value={"proton_build": "proton-10.0-1"}):
            changes = env_tracker.proton_changes()
        assert changes[0]["old"] == "proton-9.0-4f" and changes[0]["new"] == "proton-10.0-1"

    def test_hints_text(self, config_dir):
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)
        env_tracker.record_upload(526870, "Satisfactory", SYSTEM)
        with patch.object(env_tracker, "proton_changes", return_value=[]):
            hints = env_tracker.rerun_hints("RX 7900 XTX", "25.2.0")
        assert len(hints) == 1
        assert "25.1.0 → 25.2.0" in hints[0]
        assert "Path of Exile" in hints[0] and "Satisfactory" in hints[0]

    def test_corrupt_file_is_ignored(self, config_dir):
        (config_dir / "last_env.json").write_text("{not json")
        assert env_tracker.rerun_hints("RX 7900 XTX", "25.2.0") == []
        env_tracker.record_upload(238960, "Path of Exile", SYSTEM)  # overwrites cleanly
        assert env_tracker.driver_changes("RX 7900 XTX", "25.2.0")

    def test_no_app_id_not_recorded(self, config_dir):
        env_tracker.record_upload(0, "Unknown", SYSTEM)
        assert not (config_dir / "last_env.json").exists()


class TestUploadResultExtras:
    def _upload(self, response_json):
        resp = MagicMock(status_code=200)
        resp.json.return_value = response_json
        http = MagicMock()
        http.__enter__.return_value.post.return_value = resp
        with patch("linux_game_benchmark.api.client.httpx.Client", return_value=http):
            return BenchmarkAPIClient(base_url="http://test/api/v1").upload_benchmark(
                steam_app_id=238960, game_name="Path of Exile", resolution="2560x1440",
                system_info={"gpu": "RX 7900 XTX", "gpu_driver": "25.1.0"},
                metrics={"fps_avg": 100}, require_auth=False,
            )

    def test_new_server_fields(self, config_dir):
        result = self._upload({
            "id": 289, "share_url": "https://linuxgamebench.com/run/289",
            "standing": {"text": "Fastest of 3 setups in Path of Exile at 1440p.", "rank": 1},
            "pioneer": True,
            "new_achievements": [{"id": "pioneer", "name": "Pioneer", "icon": "🧭"}],
        })
        assert result.success and result.benchmark_id == 289
        assert result.url == "https://linuxgamebench.com/run/289"
        assert result.standing["rank"] == 1
        assert result.pioneer is True
        assert result.achievements[0]["id"] == "pioneer"
        # successful upload is remembered for re-run hints
        assert env_tracker.driver_changes("RX 7900 XTX", "25.2.0")

    def test_old_server_response(self, config_dir):
        result = self._upload({"id": 5, "message": "Benchmark submitted successfully"})
        assert result.success and result.url is None
        assert result.standing is None and result.pioneer is False and result.achievements == []


# ----- idea 012: "scheduler checked" lets the server tell the default scheduler (null + flag) from unknown (null alone) --------

def wire(via_module, **kwargs):
    """The JSON body that goes out when the real client uploads (HTTP patched): through the module function or the client method."""
    http = MagicMock()
    http.__enter__.return_value.post.return_value = MagicMock(status_code=200, json=lambda: {"id": 1})
    args = {"steam_app_id": 238960, "game_name": "Path of Exile", "resolution": "2560x1440", "system_info": {"gpu": "RX 7900 XTX"},
            "metrics": {"fps_avg": 100}, **kwargs}
    with patch("linux_game_benchmark.api.client.httpx.Client", return_value=http):
        if via_module:
            upload_via_module(**args)
        else:
            BenchmarkAPIClient(base_url="http://test/api/v1").upload_benchmark(**args, require_auth=False)
    return http.__enter__.return_value.post.call_args.kwargs["json"]


@pytest.mark.parametrize("via_module", [False, True], ids=["client-method", "module-function"])
@pytest.mark.parametrize("scheduler,extra,sent", [
    ("scx_lavd", {"scheduler_checked": True}, True),
    (None, {"scheduler_checked": True}, True),
    (None, {"scheduler_checked": False}, False),
    (None, {}, False),
], ids=["checked-with-scheduler", "checked-without-scheduler", "false-is-not-sent", "default-is-not-sent"])
def test_the_flag_goes_top_level_and_only_when_true(config_dir, via_module, scheduler, extra, sent):
    body = wire(via_module, system_info={"gpu": "RX 7900 XTX", "scheduler": scheduler}, **extra)
    assert body.get("scheduler_checked") is (True if sent else None)       # absent, not false: older servers and the recorder see no new key
    assert "scheduler_checked" not in body["system"] and body["system"]["scheduler"] == scheduler       # the server's system validator takes text only


def test_the_cli_marks_both_of_its_uploads_as_checked():
    """cli.py is one long function: read the source instead of running a benchmark. It measures sched-ext once per recording
    (process_recording), and both the first upload and the retry after the login send the flag and the value it found."""
    tree = ast.parse(Path(importlib.util.find_spec("linux_game_benchmark.cli").origin).read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "upload_benchmark"]
    assert [any(k.arg == "scheduler_checked" and isinstance(k.value, ast.Constant) and k.value.value is True for k in c.keywords) for c in calls] == [True, True]
    systems = [next(k.value for k in c.keywords if k.arg == "system_info") for c in calls]       # what the flag vouches for: the measured value goes out
    assert [any(isinstance(k, ast.Constant) and k.value == "scheduler" and ast.unparse(v) == "scheduler" for k, v in zip(s.keys, s.values)) for s in systems] == [True, True]
    assert "scheduler = detect_sched_ext()" in [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Assign)]


@pytest.mark.parametrize("metrics,scheduler,checked", [
    ({"_scheduler": "scx_lavd"}, "scx_lavd", True),
    ({"_scheduler": None}, None, True),
    ({}, None, False),
], ids=["measured-sched-ext", "measured-default-scheduler", "not-measured"])
def test_the_gui_upload_sends_what_the_analysis_measured(config_dir, metrics, scheduler, checked):
    pytest.importorskip("PySide6")
    from linux_game_benchmark.gui.views import benchmark_results
    view = MagicMock(_metrics={"fps": {}, **metrics}, _system_info={}, _game={"app_id": 238960, "name": "Path of Exile"}, _log_path="/nonexistent/log.csv")
    view._comment.text.return_value = ""
    with patch.object(benchmark_results, "UploadWorker") as worker:
        benchmark_results.BenchmarkResults._do_upload(view)           # the method builds the upload and hands it to the worker; no window needed
    body = wire(False, **worker.call_args.args[0])                    # through the real client, as UploadWorker.run does
    assert body["system"]["scheduler"] == scheduler and body.get("scheduler_checked") is (True if checked else None)


@pytest.mark.parametrize("sched_ext", ["scx_lavd", None], ids=["sched-ext-active", "default-scheduler"])
def test_the_gui_analysis_measures_the_scheduler_before_it_reads_the_log(sched_ext, monkeypatch):
    pytest.importorskip("PySide6")
    from linux_game_benchmark.gui.workers import AnalyzeWorker
    order, done, failed = [], [], []

    class Analyzer:
        frametimes = [16.6]

        def __init__(self, path):
            order.append("analyze")

        def analyze(self):
            return {"fps": {}}

    monkeypatch.setattr("linux_game_benchmark.steam.proton_detect.detect_proton", lambda *a, **k: order.append("proton") or {})
    monkeypatch.setattr("linux_game_benchmark.analysis.metrics.FrametimeAnalyzer", Analyzer)
    monkeypatch.setattr("linux_game_benchmark.system.hardware_info.detect_sched_ext", lambda: order.append("sched-ext") or sched_ext)
    worker = AnalyzeWorker("/nonexistent/log.csv", app_id=238960)
    worker.finished.connect(done.append)
    worker.error.connect(failed.append)
    worker.run()                                                      # directly, not as a thread
    assert not failed and "_scheduler" in done[0] and done[0]["_scheduler"] == sched_ext       # the key stays when nothing is active: it is the "checked" mark
    assert order.index("sched-ext") < order.index("analyze")          # while the game is running, like the Proton build
