"""归档发布核心：接单确认 → 流式落盘 → 发布前复核 → 原子替换。

安全模型（与需求逐条对应）：

1. **接单确认**：发布开始前先解析盘槽（by-path → 整盘 → 直接分区），并用
   目标服务的 mountinfo 确认请求里的目标目录确实是“所选整盘或其直接分区”
   的挂载点；同时记录挂载身份（mount_id、挂载点、root、fstype、source、
   设备号）与盘身份（整盘名、major:minor、diskseq、by-path 映射摘要、
   mnt 命名空间）。
2. **写入限定**：暂存文件只允许创建在接单时确认的挂载目录之内；每次写盘后
   都复核暂存文件所在文件系统的设备号，任何写入落到其他文件系统（符号链接/
   bind/换挂导致）立即中止并清理。
3. **流式接收**：按固定大小块读取请求体并直接写暂存文件，内存占用只与
   块大小有关，不随文件大小增长。
4. **传输中换挂防护**：传输期间周期性重查盘与挂载身份；发布前再做一次
   权威复核。即使设备号没变（值班员 umount 后用同设备号的新文件系统重新
   挂载同一目录），只要 mount_id / 挂载 root / fstype / source / 盘身份
   任一变化，同样退回。
5. **原子替换**：新文件完整收齐且复核通过后才 ``os.replace`` 替换同名旧
   备份；传输期间旧备份始终可读。失败（断线/写盘失败/复核不通过）只清理
   本次暂存，旧备份不受影响。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from .errors import (
    DiskGuardError,
    FilenameInvalidError,
    MountChangedError,
    PublishConfinementError,
    PublishTargetError,
)
from .fingerprint import capture_fingerprint
from .mountinfo import MountEntry, parse_mountinfo
from .sysfs import SystemView
from .topology import PARTITION, WHOLE_DISK, trace_topology

# 模块级别名：测试通过 monkeypatch 该名字统计每次写盘块大小，
# 验证内存占用有界、不随文件总大小增长。
open_file = open

# 单块 8 MiB：内存上限只与块大小相关，与文件总大小无关
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
# 每写满多少字节做一次周期复核（发布前还有一次权威复核）
DEFAULT_RECHECK_INTERVAL_BYTES = 64 * 1024 * 1024

_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_NAMES = {".", ".."}
# 暂存目录名（位于确认挂载目录之下，dot 前缀避免与备份文件混淆）
STAGING_DIRNAME = ".disk-guard-staging"
JOURNAL_FILENAME = ".publish-journal.jsonl"


# --------------------------------------------------------------------- 数据模型
@dataclass(frozen=True)
class AllowedDevice:
    """接单时确认的、允许写入的设备身份。"""

    major_minor: str
    node_name: str
    kind: str  # whole_disk | partition

    def to_dict(self) -> dict[str, Any]:
        return {"major_minor": self.major_minor, "node_name": self.node_name, "kind": self.kind}


@dataclass(frozen=True)
class MountIdentity:
    """一次接单确认下来的挂载身份（用于发现“同设备号重挂”）。"""

    mount_id: int
    parent_id: int
    major_minor: str
    root: str
    mount_point: str
    fstype: str
    source: str
    options: tuple[str, ...]

    @classmethod
    def from_entry(cls, entry: MountEntry) -> "MountIdentity":
        return cls(
            mount_id=entry.mount_id,
            parent_id=entry.parent_id,
            major_minor=entry.major_minor,
            root=entry.root,
            mount_point=entry.mount_point,
            fstype=entry.fstype,
            source=entry.source,
            options=tuple(entry.options),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mount_id": self.mount_id,
            "parent_id": self.parent_id,
            "major_minor": self.major_minor,
            "root": self.root,
            "mount_point": self.mount_point,
            "fstype": self.fstype,
            "source": self.source,
            "options": list(self.options),
        }


@dataclass
class DiskIdentity:
    """接单时盘槽解析出的盘身份快照。"""

    slot: str
    block_name: str | None
    major_minor: str | None
    diskseq: int | None
    link_target: str | None
    slot_map_digest: str
    mnt_ns_link: str | None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class AdmissionTicket:
    """接单确认结果：本次发布的全部写入都限定在这些身份之内。"""

    slot: str
    pid: int
    target_dir: str
    final_path: str
    staging_dir: str
    staging_path: str
    filename: str
    allowed_devices: list[AllowedDevice]
    mount: MountIdentity
    disk: DiskIdentity
    admitted_at: str
    journal_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "pid": self.pid,
            "target_dir": self.target_dir,
            "final_path": self.final_path,
            "staging_dir": self.staging_dir,
            "staging_path": self.staging_path,
            "filename": self.filename,
            "allowed_devices": [d.to_dict() for d in self.allowed_devices],
            "mount": self.mount.to_dict(),
            "disk": self.disk.to_dict(),
            "admitted_at": self.admitted_at,
            "journal_id": self.journal_id,
        }


@dataclass
class PublishResult:
    ok: bool
    status: str  # published | aborted
    slot: str
    filename: str
    target_dir: str
    final_path: str
    bytes_received: int
    staging_path: str | None
    replaced_existing: bool
    checksum_sha256: str | None
    expected_sha256: str | None
    mount: dict[str, Any]
    disk: dict[str, Any]
    rechecks: int = 0
    reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


# --------------------------------------------------------------------- 文件名/目录
def validate_filename(filename: str) -> str:
    """备份文件名只允许单条目安全字符，杜绝路径穿越与隐藏/保留名。"""
    if not isinstance(filename, str) or not filename:
        raise FilenameInvalidError("文件名不能为空")
    if filename in _RESERVED_NAMES or Path(filename).name != filename:
        raise FilenameInvalidError(
            f"非法文件名 {filename!r}：只允许单个条目，不允许路径分隔符或相对路径"
        )
    if "/" in filename or "\\" in filename or "\x00" in filename:
        raise FilenameInvalidError(f"非法文件名 {filename!r}：包含禁止的字符")
    if not _FILENAME_RE.match(filename):
        raise FilenameInvalidError(
            f"非法文件名 {filename!r}：只允许字母、数字、点、下划线与连字符"
        )
    if len(filename) > 255:
        raise FilenameInvalidError("文件名过长（>255）")
    return filename


def _normalize_target_dir(target_dir: str, archive_roots: Iterable[str]) -> str:
    """规范化目标目录，并要求它落在配置允许的归档根之内。"""
    if not isinstance(target_dir, str) or not target_dir.strip():
        raise PublishTargetError("目标目录不能为空")
    candidate = os.path.realpath(target_dir)
    allowed = [os.path.realpath(root) for root in archive_roots if root]
    for root in allowed:
        if candidate == root or candidate.startswith(root + os.sep):
            return candidate
    raise PublishTargetError(
        f"目标目录 {target_dir!r} 不在配置允许的归档根（ARCHIVE_ROOTS）之内",
        details={"target_dir": candidate, "archive_roots": allowed},
    )


# --------------------------------------------------------------------- 接单确认
class Publisher:
    def __init__(
        self,
        view: SystemView,
        archive_roots: Iterable[str],
        state_dir: str | os.PathLike[str],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        recheck_interval_bytes: int = DEFAULT_RECHECK_INTERVAL_BYTES,
        enforce_staging_dev: bool = True,
    ) -> None:
        self.view = view
        self.archive_roots = [r for r in archive_roots if r]
        self.state_dir = Path(state_dir)
        self.chunk_size = chunk_size
        self.recheck_interval_bytes = max(1, recheck_interval_bytes)
        # 测试夹具里无法伪造真实 st_dev；生产始终为 True，由 API 层按配置传入
        self.enforce_staging_dev = enforce_staging_dev
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 日志目录不可写时退化为无日志模式（发布正确性不依赖日志）
            pass
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------- 拓扑/挂载确认
    def allowed_publish_devices(self, slot: str) -> list[AllowedDevice]:
        """所选整盘及其直接分区（只含直接分区，不含分区之下的映射层）。"""
        resolution = self.view.resolve_slot(slot)
        root_name = resolution.block_name
        if not root_name or not self.view.block_exists(root_name):
            from .errors import BlockDeviceNotVisibleError

            raise BlockDeviceNotVisibleError(
                f"盘槽 {slot} 解析到块设备 {root_name!r}，但 sysfs 中不可见",
                details={"slot": slot, "resolved_block": root_name},
            )
        topo = trace_topology(self.view, root_name)
        root_node = topo.nodes[root_name]
        devices: list[AllowedDevice] = []
        if root_node.major_minor:
            devices.append(
                AllowedDevice(root_node.major_minor, root_name, WHOLE_DISK)
            )
        for part_name in root_node.partition_names:
            part = topo.nodes.get(part_name)
            if part and part.kind == PARTITION and part.major_minor:
                devices.append(AllowedDevice(part.major_minor, part_name, PARTITION))
        if not devices:
            raise PublishTargetError(
                f"盘槽 {slot} 解析的整盘 {root_name} 没有可读设备号，无法确认挂载归属",
                details={"slot": slot, "block": root_name},
            )
        return devices

    def _read_target_mounts(self, pid: int) -> list[MountEntry]:
        return parse_mountinfo(self.view.read_mountinfo(pid))

    def confirm_mount(
        self, slot: str, pid: int, target_dir: str
    ) -> tuple[list[AllowedDevice], MountEntry]:
        """确认 target_dir 是所选整盘或其直接分区的挂载点。"""
        normalized = _normalize_target_dir(target_dir, self.archive_roots)
        devices = self.allowed_publish_devices(slot)
        allowed_mm = {d.major_minor for d in devices}
        entries = self._read_target_mounts(pid)

        # mountinfo 里挂载点可能是 target_dir 的前缀；取路径最长（最深）的精确挂载
        candidates = [
            e
            for e in entries
            if normalized == e.mount_point
            or normalized.startswith(e.mount_point.rstrip("/") + "/")
        ]
        if not candidates:
            raise MountChangedError(
                f"目标目录 {normalized} 在 PID {pid} 的 mountinfo 中没有任何挂载记录，"
                "无法确认它属于所选盘槽",
                details={"target_dir": normalized, "pid": pid, "allowed_devices": [d.to_dict() for d in devices]},
            )
        deepest = max(candidates, key=lambda e: len(e.mount_point.rstrip("/")))
        if deepest.mount_point.rstrip("/") != normalized.rstrip("/"):
            raise MountChangedError(
                f"目标目录 {normalized} 本身不是挂载点：其最深挂载为 {deepest.mount_point}。"
                "归档发布只接受整盘/直接分区自身的挂载点目录",
                details={"target_dir": normalized, "deepest_mount": deepest.mount_point},
            )
        if deepest.major_minor not in allowed_mm:
            raise MountChangedError(
                f"目标目录 {normalized} 的挂载设备号 {deepest.major_minor} 不属于盘槽 {slot} "
                f"的整盘或其直接分区（允许 {sorted(allowed_mm)}）",
                details={
                    "target_dir": normalized,
                    "mounted_device": deepest.major_minor,
                    "allowed_devices": [d.to_dict() for d in devices],
                    "mount_source": deepest.source,
                },
            )
        same_mm = [e for e in entries if e.major_minor == deepest.major_minor and e.mount_point == normalized]
        if len(same_mm) > 1:
            raise MountChangedError(
                f"目标目录 {normalized} 在 mountinfo 中存在 {len(same_mm)} 条同点挂载，"
                "挂载身份有歧义，拒绝接单",
                details={"target_dir": normalized, "mount_ids": [e.mount_id for e in same_mm]},
            )
        return devices, deepest

    def list_targets(self, slot: str, pid: int) -> list[dict[str, Any]]:
        """列出该盘槽整盘/直接分区在目标 mountinfo 中的全部挂载点（接单预检用）。"""
        devices = self.allowed_publish_devices(slot)
        by_mm = {d.major_minor: d for d in devices}
        entries = self._read_target_mounts(pid)
        result: list[dict[str, Any]] = []
        for entry in entries:
            device = by_mm.get(entry.major_minor)
            if device is None:
                continue
            within_archive = any(
                os.path.realpath(entry.mount_point).startswith(os.path.realpath(r) + os.sep)
                or os.path.realpath(entry.mount_point) == os.path.realpath(r)
                for r in self.archive_roots
            )
            result.append(
                {
                    "mount_point": entry.mount_point,
                    "major_minor": entry.major_minor,
                    "node_name": device.node_name,
                    "node_kind": device.kind,
                    "mount_id": entry.mount_id,
                    "fstype": entry.fstype,
                    "source": entry.source,
                    "within_archive_roots": within_archive,
                }
            )
        return result

    # ------------------------------------------------------------- 接单/票据
    def admit(self, slot: str, pid: int, target_dir: str, filename: str) -> AdmissionTicket:
        filename = validate_filename(filename)
        devices, mount_entry = self.confirm_mount(slot, pid, target_dir)
        normalized_dir = os.path.realpath(target_dir)

        fp = capture_fingerprint(self.view, slot, pid)
        disk = DiskIdentity(
            slot=slot,
            block_name=fp.resolved_block,
            major_minor=fp.major_minor,
            diskseq=fp.diskseq,
            link_target=fp.link_target,
            slot_map_digest=fp.slot_map_digest,
            mnt_ns_link=fp.mnt_ns_link,
        )

        staging_dir = os.path.join(normalized_dir, STAGING_DIRNAME)
        os.makedirs(staging_dir, mode=0o700, exist_ok=True)
        # 暂存目录本身必须仍在确认的挂载上
        self._assert_path_on_allowed_device(staging_dir, devices)

        journal_id = f"{os.getpid()}-{next(tempfile._get_candidate_names())}"  # type: ignore[attr-defined]
        staging_path: str | None = None
        try:
            fd, staging_path = tempfile.mkstemp(
                prefix=f".{filename}.", suffix=".part", dir=staging_dir
            )
            os.close(fd)
            os.chmod(staging_path, 0o600)
            self._assert_path_on_allowed_device(staging_path, devices)

            ticket = AdmissionTicket(
                slot=slot,
                pid=pid,
                target_dir=normalized_dir,
                final_path=os.path.join(normalized_dir, filename),
                staging_dir=staging_dir,
                staging_path=staging_path,
                filename=filename,
                allowed_devices=devices,
                mount=MountIdentity.from_entry(mount_entry),
                disk=disk,
                admitted_at=fp.captured_at,
                journal_id=journal_id,
            )
            self._journal_append({"event": "admit", **ticket.to_dict()})
            return ticket
        except BaseException:
            # 接单尾部失败（如设备限定不满足）时不留半成品暂存
            if staging_path is not None:
                try:
                    os.unlink(staging_path)
                except OSError:
                    pass
            raise

    # ------------------------------------------------------------- 复核
    def recheck(self, ticket: AdmissionTicket, *, phase: str) -> dict[str, Any]:
        """重查盘与挂载身份。任何身份变化（含同设备号重挂）都抛 MountChangedError。"""
        changes: dict[str, Any] = {}

        # 1) 盘身份（槽位链接/块设备/设备号/diskseq/映射摘要/命名空间）
        fresh_fp = capture_fingerprint(self.view, ticket.slot, ticket.pid)
        disk_checks = {
            "link_target": (ticket.disk.link_target, fresh_fp.link_target),
            "resolved_block": (ticket.disk.block_name, fresh_fp.resolved_block),
            "major_minor": (ticket.disk.major_minor, fresh_fp.major_minor),
            "diskseq": (ticket.disk.diskseq, fresh_fp.diskseq),
            "slot_map_digest": (ticket.disk.slot_map_digest, fresh_fp.slot_map_digest),
            "mnt_ns_link": (ticket.disk.mnt_ns_link, fresh_fp.mnt_ns_link),
        }
        for name, (old, new) in disk_checks.items():
            if old != new:
                changes[f"disk.{name}"] = {"admitted": old, "current": new}

        # 2) 挂载身份：重新解析 mountinfo，定位该挂载点的当前记录
        entries = self._read_target_mounts(ticket.pid)
        current = [e for e in entries if e.mount_point == ticket.target_dir]
        if not current:
            changes["mount.presence"] = {
                "admitted": ticket.mount.to_dict(),
                "current": None,
            }
        else:
            # 同一点出现多条挂载（bind/stack）时身份不唯一，按变化处理
            entry = current[0]
            if len(current) > 1:
                changes["mount.ambiguous_entries"] = {
                    "mount_ids": [e.mount_id for e in current],
                }
            fresh_mount = MountIdentity.from_entry(entry)
            mount_checks = {
                "mount_id": (ticket.mount.mount_id, fresh_mount.mount_id),
                "parent_id": (ticket.mount.parent_id, fresh_mount.parent_id),
                "major_minor": (ticket.mount.major_minor, fresh_mount.major_minor),
                "root": (ticket.mount.root, fresh_mount.root),
                "fstype": (ticket.mount.fstype, fresh_mount.fstype),
                "source": (ticket.mount.source, fresh_mount.source),
                "options": (tuple(ticket.mount.options), tuple(fresh_mount.options)),
            }
            for name, (old, new) in mount_checks.items():
                if old != new:
                    changes[f"mount.{name}"] = {"admitted": old, "current": new}
            if entry.major_minor not in {d.major_minor for d in ticket.allowed_devices}:
                changes["mount.device_ownership"] = {
                    "current_device": entry.major_minor,
                    "allowed": [d.to_dict() for d in ticket.allowed_devices],
                }

        # 3) 暂存文件仍在确认挂载的文件系统上
        try:
            self._assert_path_on_allowed_device(ticket.staging_path, ticket.allowed_devices)
        except PublishConfinementError as exc:
            changes["staging_filesystem"] = exc.details

        if changes:
            raise MountChangedError(
                f"发布前复核未通过（阶段 {phase}）：盘或挂载身份相对接单时已变化，"
                "本次暂存将被清理、旧备份保留",
                details={"phase": phase, "changes": changes, "ticket": ticket.to_dict()},
            )
        return {"phase": phase, "checked_at": fresh_fp.captured_at, "changes": {}}

    def _assert_path_on_allowed_device(
        self, path: str, devices: list[AllowedDevice]
    ) -> None:
        if not self.enforce_staging_dev:
            return
        try:
            stat = os.stat(path)
        except OSError as exc:
            raise PublishConfinementError(
                f"无法确认路径 {path} 所在文件系统：{exc}",
                details={"path": path},
            ) from exc
        current = f"{os.major(stat.st_dev)}:{os.minor(stat.st_dev)}"
        if current not in {d.major_minor for d in devices}:
            raise PublishConfinementError(
                f"路径 {path} 位于设备 {current}，不在接单确认的设备集合 "
                f"{sorted(d.major_minor for d in devices)} 之内；写入被拒绝",
                details={"path": path, "current_device": current,
                         "allowed_devices": [d.to_dict() for d in devices]},
            )

    # ------------------------------------------------------------- 暂存/清理/日志
    @property
    def journal_path(self) -> Path:
        return self.state_dir / JOURNAL_FILENAME

    def _journal_append(self, record: dict[str, Any]) -> None:
        try:
            with open(self.journal_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError:
            # 日志失败不影响发布正确性
            pass

    def _cleanup_staging(self, ticket: AdmissionTicket, reason: str) -> None:
        try:
            if os.path.lexists(ticket.staging_path):
                os.unlink(ticket.staging_path)
        except OSError:
            pass
        try:
            if os.path.isdir(ticket.staging_dir) and not os.listdir(ticket.staging_dir):
                os.rmdir(ticket.staging_dir)
        except OSError:
            pass
        self._journal_append(
            {"event": "cleanup", "journal_id": ticket.journal_id, "reason": reason,
             "staging_path": ticket.staging_path}
        )

    def cleanup_orphans(self) -> list[str]:
        """启动时清扫上次进程遗留的暂存文件（只动 .part 暂存，不碰正式备份）。

        暂存目录位于挂载点之内（<archive_root>/<mount>/.disk-guard-staging），
        因此在每个归档根下递归查找。
        """
        removed: list[str] = []
        for root in self.archive_roots:
            base = Path(root)
            if not base.is_dir():
                continue
            for staging in base.rglob(STAGING_DIRNAME):
                if not staging.is_dir():
                    continue
                for entry in staging.iterdir():
                    if entry.name.endswith(".part") or entry.name.startswith("."):
                        try:
                            entry.unlink()
                            removed.append(str(entry))
                        except OSError:
                            pass
                try:
                    if not any(staging.iterdir()):
                        staging.rmdir()
                except OSError:
                    pass
        return removed

    # ------------------------------------------------------------- 流式发布
    def _lock_for(self, final_path: str) -> asyncio.Lock:
        lock = self._locks.get(final_path)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[final_path] = lock
        return lock

    async def publish_stream(
        self,
        slot: str,
        pid: int,
        target_dir: str,
        filename: str,
        body: Any,
        *,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
        on_recheck: Callable[[str, AdmissionTicket], Awaitable[None] | None] | None = None,
    ) -> PublishResult:
        """接单 → 流式写暂存 → 周期/最终复核 → 原子替换。

        ``body`` 可以是 Starlette ``Request`` 或任何异步可迭代字节对象；
        全程按 chunk_size 分块，内存不随文件大小增长。
        """
        ticket = self.admit(slot, pid, target_dir, filename)
        lock = self._lock_for(ticket.final_path)

        # 同一目标文件串行发布；不同目标互不阻塞
        async with lock:
            hasher = hashlib.sha256()
            bytes_received = 0
            rechecks = 0
            since_recheck = 0
            staging_fh = None
            try:
                staging_fh = open_file(ticket.staging_path, "wb", buffering=0)
                async for chunk in body:
                    if not chunk:
                        continue
                    if max_bytes is not None and bytes_received + len(chunk) > max_bytes:
                        raise PublishTargetError(
                            f"上传体积超过上限 {max_bytes} 字节",
                            details={"max_bytes": max_bytes, "received": bytes_received + len(chunk)},
                        )
                    # 直接写暂存盘，块大小有界，绝不整文件缓存到内存
                    await asyncio.to_thread(staging_fh.write, chunk)
                    hasher.update(chunk)
                    bytes_received += len(chunk)
                    since_recheck += len(chunk)

                    # 每次写盘后确认暂存文件仍在接单挂载上（防换挂/符号链接掉包）
                    await asyncio.to_thread(
                        self._assert_path_on_allowed_device,
                        ticket.staging_path,
                        ticket.allowed_devices,
                    )

                    if since_recheck >= self.recheck_interval_bytes:
                        if on_recheck is not None:
                            await _maybe_await(on_recheck("periodic", ticket))
                        self.recheck(ticket, phase="periodic")
                        rechecks += 1
                        since_recheck = 0

                await asyncio.to_thread(staging_fh.flush)
                await asyncio.to_thread(os.fsync, staging_fh.fileno())
            except MountChangedError:
                # 周期复核发现换挂：关闭句柄、清理本次暂存，旧备份原样保留
                if staging_fh is not None:
                    try:
                        staging_fh.close()
                    except OSError:
                        pass
                self._cleanup_staging(ticket, "periodic_recheck_failed")
                raise
            except DiskGuardError as exc:
                # 确定性业务拒绝（超限/校验和等）：清理暂存后原样抛出
                if staging_fh is not None:
                    try:
                        staging_fh.close()
                    except OSError:
                        pass
                self._cleanup_staging(ticket, f"rejected:{type(exc).__name__}")
                raise
            except Exception as exc:  # 断线/写盘失败等：清理暂存、保留旧备份
                if staging_fh is not None:
                    try:
                        staging_fh.close()
                    except OSError:
                        pass
                self._cleanup_staging(ticket, f"transfer_failed:{type(exc).__name__}")
                return PublishResult(
                    ok=False,
                    status="aborted",
                    slot=slot,
                    filename=ticket.filename,
                    target_dir=ticket.target_dir,
                    final_path=ticket.final_path,
                    bytes_received=bytes_received,
                    staging_path=None,
                    replaced_existing=False,
                    checksum_sha256=hasher.hexdigest(),
                    expected_sha256=expected_sha256,
                    mount=ticket.mount.to_dict(),
                    disk=ticket.disk.to_dict(),
                    rechecks=rechecks,
                    reason=f"transfer_failed:{type(exc).__name__}",
                    detail={"error": str(exc)},
                )
            finally:
                if staging_fh is not None and not staging_fh.closed:
                    staging_fh.close()

            # 发布前权威复核：重查盘与挂载身份（含同设备号重挂）
            try:
                if on_recheck is not None:
                    await _maybe_await(on_recheck("final", ticket))
                self.recheck(ticket, phase="final")
                rechecks += 1
            except MountChangedError:
                self._cleanup_staging(ticket, "final_recheck_failed")
                raise

            digest = hasher.hexdigest()
            if expected_sha256 and digest.lower() != expected_sha256.lower():
                self._cleanup_staging(ticket, "checksum_mismatch")
                raise PublishTargetError(
                    "上传内容 SHA-256 与请求声明不一致，已清理暂存并保留旧备份",
                    details={"expected": expected_sha256.lower(), "actual": digest},
                )
            if bytes_received == 0:
                self._cleanup_staging(ticket, "empty_upload")
                raise PublishTargetError("上传内容为空，拒绝发布空文件")

            replaced_existing = os.path.lexists(ticket.final_path)
            try:
                # 同目录内原子改名：新文件收齐后才一次性替换，旧备份在替换前始终可读
                os.replace(ticket.staging_path, ticket.final_path)
                # 持久化目录项，降低崩溃后替换丢失的概率
                dir_fd = os.open(ticket.target_dir, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError as exc:
                self._cleanup_staging(ticket, f"replace_failed:{type(exc).__name__}")
                raise PublishConfinementError(
                    f"原子替换正式文件失败：{exc}；暂存已清理，旧备份保留",
                    details={"final_path": ticket.final_path, "error": str(exc)},
                ) from exc

            self._journal_append(
                {
                    "event": "published",
                    "journal_id": ticket.journal_id,
                    "slot": slot,
                    "filename": ticket.filename,
                    "final_path": ticket.final_path,
                    "bytes_received": bytes_received,
                    "sha256": digest,
                    "replaced_existing": replaced_existing,
                }
            )
            try:
                if os.path.isdir(ticket.staging_dir) and not os.listdir(ticket.staging_dir):
                    os.rmdir(ticket.staging_dir)
            except OSError:
                pass

            return PublishResult(
                ok=True,
                status="published",
                slot=slot,
                filename=ticket.filename,
                target_dir=ticket.target_dir,
                final_path=ticket.final_path,
                bytes_received=bytes_received,
                staging_path=None,
                replaced_existing=replaced_existing,
                checksum_sha256=digest,
                expected_sha256=expected_sha256,
                mount=ticket.mount.to_dict(),
                disk=ticket.disk.to_dict(),
                rechecks=rechecks,
            )


async def _maybe_await(value: Any) -> None:
    if asyncio.iscoroutine(value):
        await value
