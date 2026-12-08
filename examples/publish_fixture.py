"""归档发布的合成环境构造器（仅标准库）。

在无特权块设备的沙箱里同时伪造：
  - sysfs 整盘/分区（带 dev 设备号、diskseq、partition 属性）；
  - /dev/disk/by-path 盘槽符号链接；
  - 目标进程 mountinfo（挂载点指向合成树上的真实目录，服务可在其中写暂存）；
  - 以及“传输中换挂”所需的两种重写：
      * remount_same_device：设备号不变，只改 mount_id/root/options/source，
        模拟值班员 umount 后把同一设备（同 major:minor）重新挂回该目录；
      * remount_other_device：目录改挂到别的设备号（新盘 sdd 链路）。

目录布局（root 下）：
    sys/class/block/...
    proc/<pid>/mountinfo, ns/mnt, swaps
    dev/disk/by-path/<slot>
    backups/                    # ARCHIVE_ROOTS 指向这里
      bay/                      # 接单确认的挂载点（mountinfo 中挂在 8:48）
      other/                    # 噪声挂载点（别的设备号）
      nested/                   # 挂载点下的普通子目录（本身不是挂载点，应拒绝）
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

PUBLISH_SLOT = "pci-0000:03:00.0-ata-1"
PUBLISH_PID = 5510
PUBLISH_NS = "mnt:[4026537700]"

# 接单时的合法挂载：sdd1(8:49) 挂在 /backups/bay
BAY_MOUNT_POINT = "/backups/bay"
OTHER_MOUNT_POINT = "/backups/other"
NESTED_DIR = "/backups/bay/nested"
BAY_DEVICE = (8, 49)
DISK_DEVICE = (8, 48)


@dataclass(frozen=True)
class PublishFixture:
    root: Path
    sys_root: Path
    proc_root: Path
    dev_disk_root: Path
    state_dir: Path
    archive_root: Path          # 合成树中的 /backups
    bay_dir: Path               # 接单挂载点对应的真实目录
    other_dir: Path
    slot: str = PUBLISH_SLOT
    pid: int = PUBLISH_PID


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _symlink(link: Path, target: Path | str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        if link.is_symlink() or link.is_file():
            link.unlink()
        else:
            shutil.rmtree(link)
    if isinstance(target, Path):
        target = os.path.relpath(target, link.parent)
    link.symlink_to(target)


def _make_block(
    sys_root: Path,
    name: str,
    *,
    major: int,
    minor: int,
    seq: int | None,
    devtype: str = "disk",
    partition: int | None = None,
) -> Path:
    dev_dir = sys_root / "class" / "block" / name
    dev_dir.mkdir(parents=True, exist_ok=True)
    _write(dev_dir / "dev", f"{major}:{minor}\n")
    if seq is not None:
        _write(dev_dir / "diskseq", f"{seq}\n")
    uevent = [
        f"MAJOR={major}",
        f"MINOR={minor}",
        f"DEVNAME={name.split('/')[-1]}",
        f"DEVTYPE={devtype}",
    ]
    if seq is not None:
        uevent.append(f"DISKSEQ={seq}")
    _write(dev_dir / "uevent", "\n".join(uevent) + "\n")
    _write(dev_dir / "ro", "0\n")
    if partition is not None:
        _write(dev_dir / "partition", f"{partition}\n")
    (dev_dir / "holders").mkdir(parents=True, exist_ok=True)
    (dev_dir / "slaves").mkdir(parents=True, exist_ok=True)
    return dev_dir


def _mountinfo_normal(bay: str, other: str) -> str:
    return "\n".join(
        [
            "6100 6000 8:1 / / rw,relatime - ext4 /dev/sda1 rw",
            # 噪声：别的设备号挂在归档根内的 other 目录
            f"6200 6000 8:64 /vol {other} rw,relatime shared:3 - xfs /dev/sde1 rw",
            # 合法目标：sdd1 8:49 挂在 bay
            f"6210 6000 8:49 / {bay} rw,relatime shared:9 - ext4 /dev/sdd1 rw",
            # 噪声：与本盘无关的系统挂载
            "6220 6000 259:2 / /opt rw,relatime - ext4 /dev/nvme0n1p2 rw",
            "",
        ]
    )


def build_publish_fixture(root: str | Path) -> PublishFixture:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("sys", "proc", "dev", "backups"):
        shutil.rmtree(root / sub, ignore_errors=True)

    sys_root = root / "sys"
    proc_root = root / "proc"
    dev_disk_root = root / "dev" / "disk"
    state_dir = root / "state"
    archive_root = root / "backups"
    bay_dir = archive_root / "bay"
    other_dir = archive_root / "other"
    nested_dir = bay_dir / "nested"
    for directory in (bay_dir, other_dir, nested_dir, state_dir):
        directory.mkdir(parents=True, exist_ok=True)

    # ---- 盘 sdd(8:48, diskseq=401) + 直接分区 sdd1(8:49) / sdd2(8:50)
    _make_block(sys_root, "sdd", major=8, minor=48, seq=401)
    sdd1 = _make_block(
        sys_root, "sdd/sdd1", major=8, minor=49, seq=None,
        devtype="partition", partition=1,
    )
    sdd2 = _make_block(
        sys_root, "sdd/sdd2", major=8, minor=50, seq=None,
        devtype="partition", partition=2,
    )
    _symlink(sys_root / "class" / "block" / "sdd1", sdd1)
    _symlink(sys_root / "class" / "block" / "sdd2", sdd2)

    # ---- by-path 槽位（整盘槽 + 分区槽）
    by_path = dev_disk_root / "by-path"
    by_path.mkdir(parents=True, exist_ok=True)
    _symlink(by_path / PUBLISH_SLOT, root / "dev" / "sdd")
    _symlink(by_path / f"{PUBLISH_SLOT}-part1", root / "dev" / "sdd1")
    _symlink(by_path / f"{PUBLISH_SLOT}-part2", root / "dev" / "sdd2")

    # ---- proc：挂载点写成合成树内的真实目录（生产中就是 /backups/bay 这类绝对路径）
    _write_proc(
        proc_root,
        PUBLISH_PID,
        _mountinfo_normal(str(bay_dir), str(other_dir)),
        PUBLISH_NS,
    )

    return PublishFixture(
        root=root,
        sys_root=sys_root,
        proc_root=proc_root,
        dev_disk_root=dev_disk_root,
        state_dir=state_dir,
        archive_root=archive_root,
        bay_dir=bay_dir,
        other_dir=other_dir,
    )


def _write_proc(proc_root: Path, pid: int, mountinfo: str, ns_link: str) -> None:
    proc_pid = proc_root / str(pid)
    _write(proc_pid / "mountinfo", mountinfo)
    ns_dir = proc_pid / "ns"
    ns_dir.mkdir(parents=True, exist_ok=True)
    _symlink(ns_dir / "mnt", ns_link)
    _write(proc_root / "swaps", "Filename\t\t\tType\t\tSize\t\tUsed\tPriority\n")


def write_mountinfo(fx: PublishFixture, lines: list[str]) -> None:
    _write(fx.proc_root / str(fx.pid) / "mountinfo", "\n".join(lines) + "\n")


def remount_same_device(fx: PublishFixture) -> None:
    """同设备号重挂：8:49 仍是 sdd1，但 mount_id/root/fstype/options/source 全变。

    模拟值班员趁旧盘在线 umount 后用同一设备重新挂回同一目录。
    """
    bay = str(fx.bay_dir)
    lines = [
        "6100 6000 8:1 / / rw,relatime - ext4 /dev/sda1 rw",
        # 注意：major:minor 仍是 8:49，但 mount_id 从 6210 变成 7310，
        # root 从 / 变成 /remounted，fstype 变成 xfs，source 也换了
        f"7310 6000 8:49 /remounted {bay} ro,noatime shared:21 - xfs /dev/sdd1 rw",
        "6220 6000 259:2 / /opt rw,relatime - ext4 /dev/nvme0n1p2 rw",
        "",
    ]
    write_mountinfo(fx, lines)


def remount_other_device(fx: PublishFixture) -> None:
    """目录改挂到别的设备号：新盘 sdf(8:80)/sdf1(8:81) 抢占该挂载点。"""
    bay = str(fx.bay_dir)

    # 新盘 sysfs（同槽位链接仍指向旧 sdd，制造“槽位没变但目录被别的盘挂走”）
    sdf = _make_block(fx.sys_root, "sdf", major=8, minor=80, seq=501)
    sdf1 = _make_block(
        fx.sys_root, "sdf/sdf1", major=8, minor=81, seq=None,
        devtype="partition", partition=1,
    )
    _symlink(fx.sys_root / "class" / "block" / "sdf1", sdf1)
    _ = sdf

    lines = [
        "6100 6000 8:1 / / rw,relatime - ext4 /dev/sda1 rw",
        # bay 目录现在挂的是 8:81（新盘 sdf1），不再是接单时的 8:49
        f"7410 6000 8:81 / {bay} rw,relatime shared:31 - ext4 /dev/sdf1 rw",
        "6220 6000 259:2 / /opt rw,relatime - ext4 /dev/nvme0n1p2 rw",
        "",
    ]
    write_mountinfo(fx, lines)


def replace_disk_under_slot(fx: PublishFixture) -> None:
    """整盘更换：同 by-path 槽位改指 sdf(8:80, diskseq=501)。"""
    link = fx.dev_disk_root / "by-path" / PUBLISH_SLOT
    link.unlink()
    _symlink(link, fx.root / "dev" / "sdf")
    part_link = fx.dev_disk_root / "by-path" / f"{PUBLISH_SLOT}-part1"
    if part_link.is_symlink():
        part_link.unlink()
    _symlink(part_link, fx.root / "dev" / "sdf1")
