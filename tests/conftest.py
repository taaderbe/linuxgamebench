"""
Pytest configuration and fixtures for Linux Game Benchmark client tests.

These are UNIT tests only - they test client-side functionality without
requiring a server connection.

For integration/E2E tests, see the server repository:
https://github.com/taaderbe/linuxgamebenchserver
"""

import shutil
import subprocess
import types

import pytest
from pathlib import Path


# =============================================================================
# Local Benchmark Results Fixtures
# =============================================================================

@pytest.fixture
def benchmark_results_dir() -> Path:
    """Path to the benchmark results directory."""
    return Path.home() / "benchmark_results"


@pytest.fixture
def sample_frametime_data() -> list:
    """Sample frametime data for testing analysis functions."""
    # Simulates 60 FPS with some variation
    return [16.67, 16.5, 16.8, 16.67, 16.9, 16.4, 16.67, 16.67, 16.8, 16.5] * 100


@pytest.fixture
def sample_benchmark_result() -> dict:
    """Sample benchmark result data structure."""
    return {
        "game": "Test Game",
        "steam_app_id": "12345",
        "fps_avg": 60.0,
        "fps_min": 45.0,
        "fps_max": 75.0,
        "fps_1low": 52.0,
        "fps_01low": 48.0,
        "stutter_rating": "good",
        "consistency_rating": "excellent",
        "resolution": "FHD",
        "duration_seconds": 120,
    }


# =============================================================================
# Update tests: nothing outside tmp, nothing from the network, no real signature key
# =============================================================================

@pytest.fixture
def lgb_home(monkeypatch, tmp_path):
    """HOME, config and data folders under tmp, no update variable set, and the prod stage on a closed local port: whatever
    slips through reaches nothing. Settings binds CONFIG_DIR when it is imported, so the class attributes are moved."""
    from linux_game_benchmark.config.settings import Settings
    config = tmp_path / "config"
    for name in ("LGB_STAGE", "LGB_API_URL", "LGB_NO_AUTOUPDATE", "LGB_UPDATED_TO", "LGB_CONFIG_DIR", "APPIMAGE", "INVOCATION_ID"):
        monkeypatch.setenv(name, "")      # recorded first, so that what a test sets itself is gone again afterwards
        monkeypatch.delenv(name)
    (tmp_path / "home").mkdir()
    for name, path in (("HOME", tmp_path / "home"), ("XDG_CONFIG_HOME", config), ("XDG_DATA_HOME", tmp_path / "xdg-data"),
                       ("LGB_DATA_DIR", tmp_path / "data")):
        monkeypatch.setenv(name, str(path))
    for attr, path in (("CONFIG_DIR", config), ("AUTH_FILE", config / "auth.json"), ("CONFIG_FILE", config / "config.json")):
        monkeypatch.setattr(Settings, attr, path)
    monkeypatch.setitem(Settings.STAGES, "prod", "http://127.0.0.1:9/api/v1")
    return tmp_path


@pytest.fixture(scope="session")
def signer(tmp_path_factory):
    """Two throw-away ed25519 keys ("a" and "b") and `ssh-keygen -Y sign`: the only signatures a test makes."""
    assert shutil.which("ssh-keygen"), "ssh-keygen is needed to make real signatures"
    folder = tmp_path_factory.mktemp("keys")
    for name in "ab":
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(folder / name)], check=True, timeout=30)

    def sign(data, key="a", namespace="lgb-appimage", *options):
        return subprocess.run(["ssh-keygen", "-Y", "sign", "-n", namespace, *options, "-f", str(folder / key)], input=data,
                              capture_output=True, check=True, timeout=30).stdout.decode()

    def pub(key="a"):                     # the form PUBLIC_KEY has: type and key, no comment
        return " ".join((folder / f"{key}.pub").read_text().split()[:2])

    return types.SimpleNamespace(sign=sign, pub=pub, folder=folder)


# =============================================================================
# Pytest Hooks
# =============================================================================

def pytest_configure(config):
    """Configure pytest with custom markers."""
    config.addinivalue_line(
        "markers", "unit: mark test as unit test (no external dependencies)"
    )
    config.addinivalue_line(
        "markers", "slow: mark test as slow (may be skipped with -m 'not slow')"
    )
