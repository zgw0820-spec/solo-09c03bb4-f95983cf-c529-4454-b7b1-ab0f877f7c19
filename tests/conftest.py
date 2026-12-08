"""共享夹具：合成多层映射环境 + FastAPI TestClient。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DIR = PROJECT_ROOT / "examples"
for _p in (str(PROJECT_ROOT), str(EXAMPLES_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.state import ResultStore  # noqa: E402
from app.sysfs import SystemView  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from fixture_builder import PID, SLOT, build_fixture  # noqa: E402


@pytest.fixture
def fixture_paths(tmp_path: Path):
    return build_fixture(tmp_path / "fx", "multilayer")


@pytest.fixture
def view(fixture_paths):
    return SystemView(
        sysfs_root=fixture_paths.sys_root,
        proc_root=fixture_paths.proc_root,
        dev_disk_root=fixture_paths.dev_disk_root,
    )


@pytest.fixture
def settings(tmp_path: Path, fixture_paths) -> Settings:
    return Settings(
        sysfs_root=str(fixture_paths.sys_root),
        proc_root=str(fixture_paths.proc_root),
        dev_disk_root=str(fixture_paths.dev_disk_root),
        state_dir=str(tmp_path / "state"),
        default_pid=PID,
    )


@pytest.fixture
def client(settings: Settings):
    app = create_app(settings, ResultStore(settings.state_dir))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def slot() -> str:
    return SLOT


@pytest.fixture
def pid() -> int:
    return PID
