"""对 sysfs、procfs 与 /dev/disk/by-path 的只读访问层。

所有路径都可通过构造参数重定向到合成夹具树，便于测试与离线样例；
生产环境使用默认的 /sys、/proc、/dev/disk。

本模块只做读取与路径解析，不执行任何特权操作，也不依赖 dmsetup/losetup
等外部命令——多层 holders 关系完全来自 sysfs。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import SlotInvalidError


@dataclass(frozen=True)
class SlotResolution:
    slot: str
    by_path_dir: str
    link_path: str
    link_target: str | None
    resolved_path: str
    block_name: str
    major: int | None
    minor: int | None
    major_minor: str | None
    sysfs_visible: bool


@dataclass(frozen=True)
class NamespaceIdentity:
    pid: int
    mnt_link: str | None
    st_dev: int | None
    st_ino: int | None

    @property
    def identity(self) -> str | None:
        # readlink 得到的 mnt:[inode] 是内核给出的挂载命名空间身份；
        # stat 得到的 st_ino 在某些挂载/沙箱环境下与 ns inode 不一致，
        # 因此比较时优先使用 mnt_link。
        return self.mnt_link


def block_name_from_link_target(target: str | None, link: Path) -> str:
    """从 by-path 符号链接目标推导内核块设备名（sdb / nvme0n1 / dm-0 ...）。"""
    candidate: str | None = None
    if target:
        # 典型目标：../../sdb、/dev/sdb、../../disk/by-id/xxx（by-path 一般不会）
        candidate = target.rstrip("/").split("/")[-1] or None
    if not candidate:
        candidate = link.resolve().name
    # 去掉可能的设备节点后缀（理论上不会有）
    return candidate


class SystemView:
    def __init__(
        self,
        sysfs_root: str | os.PathLike[str] = "/sys",
        proc_root: str | os.PathLike[str] = "/proc",
        dev_disk_root: str | os.PathLike[str] = "/dev/disk",
    ) -> None:
        self.sysfs_root = Path(sysfs_root)
        self.proc_root = Path(proc_root)
        self.dev_disk_root = Path(dev_disk_root)
        self.block_root = self.sysfs_root / "class" / "block"
        self.by_path_dir = self.dev_disk_root / "by-path"

    # ------------------------------------------------------------------ 基础读
    @staticmethod
    def _read_text(path: Path) -> str | None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return None

    def read_block_file(self, name: str, rel: str) -> str | None:
        return self._read_text(self.block_root / name / rel)

    def block_exists(self, name: str) -> bool:
        return (self.block_root / name).exists()

    def dev_id(self, name: str) -> tuple[int, int] | None:
        value = self.read_block_file(name, "dev")
        if not value or ":" not in value:
            return None
        try:
            major, minor = value.split(":", 1)
            return int(major), int(minor)
        except ValueError:
            return None

    def major_minor(self, name: str) -> str | None:
        dev = self.dev_id(name)
        return f"{dev[0]}:{dev[1]}" if dev else None

    def diskseq(self, name: str) -> int | None:
        value = self.read_block_file(name, "diskseq")
        if value and value.isdigit():
            return int(value)
        return None

    def uevent(self, name: str) -> dict[str, str]:
        text = self.read_block_file(name, "uevent")
        result: dict[str, str] = {}
        if not text:
            return result
        for line in text.splitlines():
            if "=" in line:
                key, val = line.split("=", 1)
                result[key.strip()] = val.strip()
        return result

    def is_partition(self, name: str) -> bool:
        return self.read_block_file(name, "partition") is not None

    def dm_name(self, name: str) -> str | None:
        return self.read_block_file(name, "dm/name")

    def dm_uuid(self, name: str) -> str | None:
        return self.read_block_file(name, "dm/uuid")

    def model(self, name: str) -> str | None:
        return self.read_block_file(name, "device/model")

    # ------------------------------------------------------------- sysfs 关系
    @staticmethod
    def _list_dir_names(path: Path) -> list[str]:
        try:
            return sorted(entry.name for entry in path.iterdir() if not entry.name.startswith("."))
        except OSError:
            return []

    def holder_names(self, name: str) -> list[str]:
        """持有该块设备的上层设备名（dm-0、md0、loop0 等）。"""
        return self._list_dir_names(self.block_root / name / "holders")

    def slave_names(self, name: str) -> list[str]:
        """该设备映射所依赖的下层设备名。"""
        return self._list_dir_names(self.block_root / name / "slaves")

    def partition_names(self, disk_name: str) -> list[str]:
        """整盘目录下带 partition 属性的子目录，按分区号排序。"""
        disk_dir = self.block_root / disk_name
        numbered: list[tuple[int, str]] = []
        try:
            children = list(disk_dir.iterdir())
        except OSError:
            return []
        for child in children:
            part_file = child / "partition"
            if not part_file.exists():
                continue
            raw = self._read_text(part_file)
            try:
                index = int(raw) if raw and raw.isdigit() else 1 << 30
            except ValueError:
                index = 1 << 30
            numbered.append((index, child.name))
        return [name for _, name in sorted(numbered, key=lambda item: (item[0], item[1]))]

    # ------------------------------------------------------------- by-path 槽
    @staticmethod
    def validate_slot_name(slot: str) -> str:
        if not isinstance(slot, str) or not slot:
            raise SlotInvalidError("盘槽名不能为空")
        if (
            slot in (".", "..")
            or "/" in slot
            or "\\" in slot
            or "\x00" in slot
            or Path(slot).name != slot
        ):
            raise SlotInvalidError(
                f"非法盘槽名 {slot!r}：只允许 /dev/disk/by-path 下的单个条目名，"
                "不要包含路径分隔符或相对路径"
            )
        if len(slot) > 256:
            raise SlotInvalidError("盘槽名过长（>256）")
        return slot

    def by_path_map(self) -> dict[str, str | None]:
        """返回 by-path 目录下 槽名 -> 链接目标 的完整映射。"""
        if not self.by_path_dir.is_dir():
            return {}
        mapping: dict[str, str | None] = {}
        for entry in sorted(self.by_path_dir.iterdir(), key=lambda p: p.name):
            try:
                mapping[entry.name] = os.readlink(entry)
            except OSError:
                mapping[entry.name] = None
        return mapping

    def slot_map_digest(self) -> str:
        """整个盘槽映射表的稳定摘要，用于发现任意槽位映射变化。"""
        mapping = self.by_path_map()
        payload = json.dumps(mapping, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def resolve_slot(self, slot: str) -> SlotResolution:
        slot = self.validate_slot_name(slot)
        link = self.by_path_dir / slot
        is_link = link.is_symlink()
        if not link.exists() and not is_link:
            available = sorted(self.by_path_map())
            from .errors import SlotNotFoundError

            raise SlotNotFoundError(
                f"盘槽 {slot!r} 在 {self.by_path_dir} 下不存在；"
                "请先用 GET /api/v1/slots 查看当前可用盘槽",
                details={"by_path_dir": str(self.by_path_dir), "available_slots": available[:200]},
            )

        target = os.readlink(link) if is_link else None
        block_name = block_name_from_link_target(target, link)
        dev = self.dev_id(block_name)
        return SlotResolution(
            slot=slot,
            by_path_dir=str(self.by_path_dir),
            link_path=str(link),
            link_target=target,
            resolved_path=os.path.realpath(link),
            block_name=block_name,
            major=dev[0] if dev else None,
            minor=dev[1] if dev else None,
            major_minor=f"{dev[0]}:{dev[1]}" if dev else None,
            sysfs_visible=self.block_exists(block_name),
        )

    def list_slots(self) -> dict[str, Any]:
        mapping = self.by_path_map()
        slots: list[dict[str, Any]] = []
        part_suffix = re.compile(r"-part\d+$")
        for name, target in mapping.items():
            block_name = block_name_from_link_target(target, self.by_path_dir / name)
            visible = self.block_exists(block_name)
            dev = self.dev_id(block_name) if visible else None
            if part_suffix.search(name):
                entry_type = "partition_link"
            elif visible and self.is_partition(block_name):
                entry_type = "partition"
            else:
                entry_type = "disk"
            slots.append(
                {
                    "slot": name,
                    "entry_type": entry_type,
                    "link_target": target,
                    "link_path": str(self.by_path_dir / name),
                    "resolved_path": os.path.realpath(self.by_path_dir / name),
                    "block_name": block_name,
                    "major_minor": f"{dev[0]}:{dev[1]}" if dev else None,
                    "diskseq": self.diskseq(block_name) if visible else None,
                    "model": self.model(block_name) if visible else None,
                    "sysfs_visible": visible,
                }
            )
        return {
            "by_path_dir": str(self.by_path_dir),
            "available": self.by_path_dir.is_dir(),
            "count": len(slots),
            "slots": slots,
        }

    # ------------------------------------------------------------- 进程命名空间
    def namespace_identity(self, pid: int) -> NamespaceIdentity | None:
        ns_link = self.proc_root / str(pid) / "ns" / "mnt"
        try:
            link_value = os.readlink(ns_link)
        except OSError:
            return None
        try:
            stat_result = os.stat(ns_link)
            st_dev, st_ino = stat_result.st_dev, stat_result.st_ino
        except OSError:
            st_dev = st_ino = None
        return NamespaceIdentity(pid=pid, mnt_link=link_value, st_dev=st_dev, st_ino=st_ino)

    def read_mountinfo(self, pid: int) -> str:
        path = self.proc_root / str(pid) / "mountinfo"
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"目标进程 PID {pid} 的 mountinfo 不存在（{path}）："
                "进程可能已退出，或容器未挂载宿主 /proc；请确认 PID 与 PROC_ROOT",
                details={"path": str(path), "pid": pid},
            ) from exc
        except PermissionError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"无权读取 PID {pid} 的 mountinfo（{path}）：请以 root 运行或检查 /proc 挂载",
                details={"path": str(path), "pid": pid},
            ) from exc
        except OSError as exc:
            from .errors import ProcessMountInfoUnavailable

            raise ProcessMountInfoUnavailable(
                f"读取 PID {pid} 的 mountinfo 失败：{exc}",
                details={"path": str(path), "pid": pid},
            ) from exc

    def read_swaps(self) -> str | None:
        return self._read_text(self.proc_root / "swaps")
