"""归档发布 API 测试：接单确认、流式落盘、原子替换、传输中换挂防护。"""
from __future__ import annotations

import asyncio
import hashlib
import os

import pytest

from app.errors import (
    FilenameInvalidError,
    MountChangedError,
    PublishTargetError,
)
from app.publisher import STAGING_DIRNAME, validate_filename
from publish_fixture import (
    PUBLISH_PID,
    PUBLISH_SLOT,
    remount_other_device,
    remount_same_device,
    replace_disk_under_slot,
)


class AsyncChunks:
    """把字节列表包装成 ASGI 风格的异步可迭代请求体。"""

    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    def __aiter__(self):
        self._it = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------- 纯函数/接单校验
def test_validate_filename_accepts_safe_names():
    assert validate_filename("backup-2026.tar.zst") == "backup-2026.tar.zst"
    assert validate_filename("a.b_c-1") == "a.b_c-1"


@pytest.mark.parametrize(
    "bad",
    ["../etc/passwd", "a/b.tar", "a\\b", ".", "..", "", "with space.tar", "tab\t.tar", "x" * 256],
)
def test_validate_filename_rejects_traversal_and_oddities(bad):
    with pytest.raises(FilenameInvalidError):
        validate_filename(bad)


def test_allowed_publish_devices_are_disk_and_direct_partitions(publisher):
    devices = publisher.allowed_publish_devices(PUBLISH_SLOT)
    mm = {d.major_minor: (d.node_name, d.kind) for d in devices}
    assert mm == {
        "8:48": ("sdd", "whole_disk"),
        "8:49": ("sdd1", "partition"),
        "8:50": ("sdd2", "partition"),
    }


def test_confirm_mount_accepts_direct_partition_mount(publisher, publish_fx):
    devices, entry = publisher.confirm_mount(
        PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir)
    )
    assert entry.major_minor == "8:49"
    assert entry.mount_point == str(publish_fx.bay_dir)
    assert {d.major_minor for d in devices} >= {"8:49"}


def test_confirm_mount_rejects_other_device_mount(publisher, publish_fx):
    # other 目录挂的是 8:64，不属于所选盘槽
    with pytest.raises(MountChangedError) as exc:
        publisher.confirm_mount(PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.other_dir))
    assert "8:64" in str(exc.value)


def test_confirm_mount_rejects_nested_non_mount_dir(publisher, publish_fx):
    nested = publish_fx.bay_dir / "nested"
    with pytest.raises(MountChangedError) as exc:
        publisher.confirm_mount(PUBLISH_SLOT, PUBLISH_PID, str(nested))
    assert "不是挂载点" in exc.value.message


def test_confirm_mount_rejects_dir_outside_archive_roots(publisher, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(PublishTargetError) as exc:
        publisher.confirm_mount(PUBLISH_SLOT, PUBLISH_PID, str(outside))
    assert "ARCHIVE_ROOTS" in exc.value.message


def test_list_targets_only_returns_slot_devices(publisher, publish_fx):
    targets = publisher.list_targets(PUBLISH_SLOT, PUBLISH_PID)
    points = {(t["major_minor"], t["node_name"]) for t in targets}
    assert points == {("8:49", "sdd1")}
    assert all(t["within_archive_roots"] for t in targets)


# --------------------------------------------------------------- 正常发布/原子替换
def test_publish_stream_writes_and_atomically_replaces(publisher, publish_fx):
    final_path = publish_fx.bay_dir / "backup.tar"
    final_path.write_bytes(b"OLD-BACKUP-CONTENT")
    payload = b"0" * (200 * 1024) + b"1" * (50 * 1024)
    digest = hashlib.sha256(payload).hexdigest()

    result = run(
        publisher.publish_stream(
            PUBLISH_SLOT,
            PUBLISH_PID,
            str(publish_fx.bay_dir),
            "backup.tar",
            AsyncChunks([payload[:120_000], payload[120_000:]]),
            expected_sha256=digest,
        )
    )
    assert result.ok is True
    assert result.status == "published"
    assert result.bytes_received == len(payload)
    assert result.checksum_sha256 == digest
    assert result.replaced_existing is True
    assert final_path.read_bytes() == payload
    # 暂存已清理
    staging = publish_fx.bay_dir / STAGING_DIRNAME
    assert not staging.exists() or not any(staging.iterdir())


def test_publish_stream_keeps_old_backup_readable_during_transfer(publisher, publish_fx):
    """传输期间旧备份必须照常可读（暂存走独立 .part 文件）。"""
    final_path = publish_fx.bay_dir / "snap.bin"
    final_path.write_bytes(b"OLD")
    seen_during: list[bytes] = []

    class PeekBody:
        def __aiter__(self):
            self._chunks = [b"a" * 10_000, b"b" * 10_000]
            self._it = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                chunk = next(self._it)
            except StopIteration:
                raise StopAsyncIteration
            # 每块之间旧备份都应原封不动可读
            seen_during.append(final_path.read_bytes())
            return chunk

    result = run(
        publisher.publish_stream(
            PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
            "snap.bin", PeekBody(),
        )
    )
    assert result.ok
    assert seen_during == [b"OLD", b"OLD"]
    assert final_path.read_bytes() == b"a" * 10_000 + b"b" * 10_000


def test_publish_stream_memory_does_not_grow_with_size(publisher, publish_fx, monkeypatch):
    """100 MiB 上传过程中常驻字节量必须有界（流式写盘，不整文件缓存）。"""
    total = 100 * 1024 * 1024
    chunk = publisher.chunk_size  # 64 KiB（测试配置）
    live_sizes: list[int] = []
    real_open = open

    def tracked_open(path, *args, **kwargs):
        fh = real_open(path, *args, **kwargs)
        original_write = fh.write

        def tracking_write(data, _orig=original_write):
            live_sizes.append(len(data))
            return _orig(data)

        fh.write = tracking_write  # type: ignore[method-assign]
        return fh

    monkeypatch.setattr("app.publisher.open_file", tracked_open)

    async def gen():
        remaining = total
        block = b"x" * chunk
        while remaining:
            size = min(chunk, remaining)
            yield block if size == chunk else block[:size]
            remaining -= size

    result = run(
        publisher.publish_stream(
            PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
            "big.bin", gen(),
        )
    )
    assert result.ok and result.bytes_received == total
    assert max(live_sizes) <= chunk
    # 块数量 ~= total/chunk，证明确实是分块流式而非一次性写入
    assert len(live_sizes) >= total // chunk - 1


def test_checksum_mismatch_aborts_and_keeps_old(publisher, publish_fx):
    final_path = publish_fx.bay_dir / "cs.tar"
    final_path.write_bytes(b"OLD")
    with pytest.raises(PublishTargetError) as exc:
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "cs.tar", AsyncChunks([b"new-content"]),
                expected_sha256="f" * 64,
            )
        )
    assert "SHA-256" in exc.value.message
    assert final_path.read_bytes() == b"OLD"
    staging = publish_fx.bay_dir / STAGING_DIRNAME
    assert not any(staging.glob("*.part"))


def test_empty_upload_rejected(publisher, publish_fx):
    with pytest.raises(PublishTargetError):
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "empty.tar", AsyncChunks([]),
            )
        )


def test_transfer_error_cleans_staging_and_preserves_old(publisher, publish_fx):
    final_path = publish_fx.bay_dir / "fail.tar"
    final_path.write_bytes(b"OLD")

    class BoomBody:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise ConnectionError("client disconnected mid-stream")

    result = run(
        publisher.publish_stream(
            PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
            "fail.tar", BoomBody(),
        )
    )
    assert result.ok is False
    assert result.status == "aborted"
    assert "ConnectionError" in (result.reason or "")
    assert final_path.read_bytes() == b"OLD"
    assert not list((publish_fx.bay_dir / STAGING_DIRNAME).glob("*.part"))


def test_max_bytes_enforced(publisher, publish_fx):
    with pytest.raises(PublishTargetError) as exc:
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "huge.tar", AsyncChunks([b"x" * 5000]),
                max_bytes=100,
            )
        )
    assert "上限" in exc.value.message


# --------------------------------------------------------------- 传输中换挂
def test_final_recheck_catches_same_device_remount(publisher, publish_fx):
    final_path = publish_fx.bay_dir / "rm.tar"
    final_path.write_bytes(b"OLD")

    def hook(phase: str, ticket):
        if phase == "final":
            remount_same_device(publish_fx)

    with pytest.raises(MountChangedError) as exc:
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "rm.tar", AsyncChunks([b"new" * 5000]),
                on_recheck=hook,
            )
        )
    changes = exc.value.details["changes"]
    # 设备号没变也必须被 mount_id/root/fstype 变化抓住
    assert "mount.mount_id" in changes
    assert "mount.root" in changes
    assert "mount.fstype" in changes
    assert final_path.read_bytes() == b"OLD"
    assert not list((publish_fx.bay_dir / STAGING_DIRNAME).glob("*.part"))


def test_periodic_recheck_catches_other_device_remount(publisher, publish_fx):
    # 重检间隔 128 KiB：第二块之后触发周期复核
    publisher.recheck_interval_bytes = 128 * 1024

    def hook(phase: str, ticket):
        if phase == "periodic":
            remount_other_device(publish_fx)

    with pytest.raises(MountChangedError) as exc:
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "mid.tar",
                AsyncChunks([b"a" * 130_000, b"b" * 130_000]),
                on_recheck=hook,
            )
        )
    assert "periodic" in exc.value.details["phase"]
    assert "mount.device_ownership" in exc.value.details["changes"] or "mount.major_minor" in exc.value.details["changes"]
    assert not list((publish_fx.bay_dir / STAGING_DIRNAME).glob("*.part"))


def test_final_recheck_catches_disk_replacement(publisher, publish_fx):
    final_path = publish_fx.bay_dir / "disk.tar"
    final_path.write_bytes(b"OLD")

    def hook(phase: str, ticket):
        if phase == "final":
            replace_disk_under_slot(publish_fx)

    with pytest.raises(MountChangedError) as exc:
        run(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, str(publish_fx.bay_dir),
                "disk.tar", AsyncChunks([b"fresh" * 1000]),
                on_recheck=hook,
            )
        )
    changes = exc.value.details["changes"]
    assert any(key.startswith("disk.") for key in changes)
    assert final_path.read_bytes() == b"OLD"


def test_orphan_staging_cleanup(publisher, publish_fx):
    staging = publish_fx.bay_dir / STAGING_DIRNAME
    staging.mkdir(parents=True, exist_ok=True)
    leftover = staging / ".old.tar.abc.part"
    leftover.write_bytes(b"partial")
    removed = publisher.cleanup_orphans()
    assert str(leftover) in removed
    assert not leftover.exists()
    # 正式备份不受影响
    keep = publish_fx.bay_dir / "real.tar"
    keep.write_bytes(b"keep")
    publisher.cleanup_orphans()
    assert keep.read_bytes() == b"keep"


# --------------------------------------------------------------- HTTP 层
def test_http_preflight_and_targets(publish_client, publish_fx):
    r = publish_client.get(
        "/api/v1/publish/targets",
        params={"slot": PUBLISH_SLOT, "pid": PUBLISH_PID},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 1
    assert data["targets"][0]["major_minor"] == "8:49"

    r = publish_client.post(
        "/api/v1/publish/preflight",
        json={
            "slot": PUBLISH_SLOT,
            "pid": PUBLISH_PID,
            "target_dir": str(publish_fx.bay_dir),
            "filename": "ok.tar",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["admitted"] is True
    assert body["mount"]["major_minor"] == "8:49"
    assert {d["major_minor"] for d in body["allowed_devices"]} == {"8:48", "8:49", "8:50"}


def test_http_preflight_rejects_bad_target(publish_client, publish_fx):
    r = publish_client.post(
        "/api/v1/publish/preflight",
        json={"slot": PUBLISH_SLOT, "pid": PUBLISH_PID, "target_dir": str(publish_fx.other_dir)},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "mount_changed"


def test_http_put_publish_full_flow(publish_client, publish_fx):
    final_path = publish_fx.bay_dir / "http.tar"
    final_path.write_bytes(b"OLD-HTTP")
    payload = os.urandom(300_000)
    digest = hashlib.sha256(payload).hexdigest()
    r = publish_client.put(
        "/api/v1/publish",
        content=payload,
        headers={
            "X-Slot": PUBLISH_SLOT,
            "X-Target-Dir": str(publish_fx.bay_dir),
            "X-Filename": "http.tar",
            "X-Target-Pid": str(PUBLISH_PID),
            "X-Content-SHA256": digest,
            "Content-Type": "application/octet-stream",
        },
    )
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["status"] == "published"
    assert result["replaced_existing"] is True
    assert final_path.read_bytes() == payload


def test_http_put_missing_header_is_422(publish_client, publish_fx):
    r = publish_client.put(
        "/api/v1/publish",
        content=b"x",
        headers={"X-Slot": PUBLISH_SLOT, "X-Filename": "x.tar"},  # 缺 X-Target-Dir
    )
    assert r.status_code == 422


def test_http_put_bad_filename_is_400(publish_client, publish_fx):
    r = publish_client.put(
        "/api/v1/publish",
        content=b"x",
        headers={
            "X-Slot": PUBLISH_SLOT,
            "X-Target-Dir": str(publish_fx.bay_dir),
            "X-Filename": "../escape.tar",
        },
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_filename"


def test_http_put_remount_during_transfer_aborts(publish_client, publish_fx):
    final_path = publish_fx.bay_dir / "swap.tar"
    final_path.write_bytes(b"OLD")

    # 直接操作 app 内的 publisher，挂 on_recheck 钩子实现传输中换挂
    app_publisher = publish_client.app.state.publisher
    original = app_publisher.recheck

    def hooked_recheck(ticket, *, phase):
        if phase == "final":
            remount_same_device(publish_fx)
        return original(ticket, phase=phase)

    app_publisher.recheck = hooked_recheck
    try:
        r = publish_client.put(
            "/api/v1/publish",
            content=b"z" * 200_000,
            headers={
                "X-Slot": PUBLISH_SLOT,
                "X-Target-Dir": str(publish_fx.bay_dir),
                "X-Filename": "swap.tar",
                "X-Target-Pid": str(PUBLISH_PID),
            },
        )
    finally:
        app_publisher.recheck = original
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "mount_changed"
    assert final_path.read_bytes() == b"OLD"
    assert not list((publish_fx.bay_dir / STAGING_DIRNAME).glob("*.part"))


def test_concurrent_publish_to_same_target_serialized(publisher, publish_fx):
    target = str(publish_fx.bay_dir)

    async def scenario():
        first = asyncio.create_task(
            publisher.publish_stream(
                PUBLISH_SLOT, PUBLISH_PID, target, "same.tar",
                AsyncChunks([b"first"]),
            )
        )
        await asyncio.sleep(0)  # 让 first 拿到锁
        second = await publisher.publish_stream(
            PUBLISH_SLOT, PUBLISH_PID, target, "same.tar",
            AsyncChunks([b"second"]),
        )
        first_result = await first
        return first_result, second

    first_result, second = run(scenario())
    assert first_result.ok
    assert second.ok
    assert (publish_fx.bay_dir / "same.tar").read_bytes() == b"second"
