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
from app.publisher import Publisher  # noqa: E402
from app.state import ResultStore  # noqa: E402
from app.sysfs import SystemView  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from fixture_builder import PID, SLOT, build_fixture  # noqa: E402
from publish_fixture import (  # noqa: E402
    PUBLISH_PID,
    build_publish_fixture,
)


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


# ---------------------------------------------------------- 归档发布专用夹具
@pytest.fixture
def publish_fx(tmp_path: Path):
    return build_publish_fixture(tmp_path / "pfx")


@pytest.fixture
def publish_view(publish_fx):
    return SystemView(
        sysfs_root=publish_fx.sys_root,
        proc_root=publish_fx.proc_root,
        dev_disk_root=publish_fx.dev_disk_root,
    )


@pytest.fixture
def publish_settings(tmp_path: Path, publish_fx) -> Settings:
    return Settings(
        sysfs_root=str(publish_fx.sys_root),
        proc_root=str(publish_fx.proc_root),
        dev_disk_root=str(publish_fx.dev_disk_root),
        state_dir=str(publish_fx.state_dir),
        default_pid=PUBLISH_PID,
        archive_roots=(str(publish_fx.archive_root),),
        publish_chunk_size=64 * 1024,
        publish_recheck_interval_bytes=128 * 1024,
        publish_max_bytes=1024 * 1024 * 1024,
        # 合成目录无法伪造真实 st_dev，关闭设备号落盘强制，身份复核仍完整生效
        publish_enforce_staging_dev=False,
    )


@pytest.fixture
def publisher(publish_view, publish_settings):
    return Publisher(
        view=publish_view,
        archive_roots=publish_settings.archive_roots,
        state_dir=publish_settings.state_dir,
        chunk_size=publish_settings.publish_chunk_size,
        recheck_interval_bytes=publish_settings.publish_recheck_interval_bytes,
        enforce_staging_dev=False,
    )


@pytest.fixture
def publish_client(publish_settings: Settings):
    app = create_app(publish_settings, ResultStore(publish_settings.state_dir))
    with TestClient(app) as test_client:
        yield test_client

