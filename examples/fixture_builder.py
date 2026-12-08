"""合成核对环境构造器（仅用标准库）。

在没有特权块设备（无 loop-control / device-mapper 权限）的环境里，
构造一棵与真实 Linux 布局一致的 sysfs + procfs + /dev/disk/by-path 树，
用于：
  1. examples/run_demo.py 的“多层映射 + 换盘交错”可调用样例；
  2. tests/ 下的确定性单元/集成测试。

场景 A（multilayer）——同一 by-path 槽位上的 1TB 备份盘：

    pci-0000:02:00.0-ata-2 -> sdb (8:16, diskseq=101)
      ├─ sdb1 (8:17, part1)
      │    └─ holders/dm-0 (253:0, dm-crypt: backup_crypt)
      │          └─ holders/dm-1 (253:1, LVM: vg_backup-lv_data)  ← 3 个挂载点
      └─ sdb2 (8:18, part2)
           └─ holders/dm-2 (253:2, dm-crypt: backup_secret_crypt)   ← 未挂载，但在 /proc/swaps

场景 B（replaced）——同一槽位换了一块新盘：

    同槽位 -> sdc (8:32, diskseq=301)
      └─ sdc1 (8:33)
           └─ holders/dm-9 (253:9, new_backup_crypt)  ← 挂载于 /backup/new

注意：夹具里的符号链接目标可以不存在（例如 ../../sdb 指向夹具 dev 目录），
核对器以链接目标 basename + sysfs 目录为准，与生产中“容器未挂 /dev 节点”
的情形一致。
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

SLOT = "pci-0000:02:00.0-ata-2"
PID = 4242
NS_MNT_LINK = "mnt:[4026539999]"

SCENARIO_MULTILAYER = "multilayer"
SCENARIO_REPLACED = "replaced"


@dataclass(frozen=True)
class FixturePaths:
    root: Path
    sys_root: Path
    proc_root: Path
    dev_disk_root: Path  # 其下有 by-path/
    state_dir: Path
    slot: str = SLOT
    pid: int = PID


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
        target_str = os.path.relpath(target, link.parent)
    else:
        target_str = target
    link.symlink_to(target_str)


def _make_block(
    sys_root: Path,
    name: str,
    *,
    major: int,
    minor: int,
    seq: int | None,
    devtype: str = "disk",
    model: str | None = None,
    partition: int | None = None,
    size_sectors: int | None = None,
    dm_name: str | None = None,
    dm_uuid: str | None = None,
) -> Path:
    """在 sys_root/class/block/<name> 下生成一个块设备的 sysfs 片段。"""
    dev_dir = sys_root / "class" / "block" / name
    dev_dir.mkdir(parents=True, exist_ok=True)
    _write(dev_dir / "dev", f"{major}:{minor}\n")
    if seq is not None:
        _write(dev_dir / "diskseq", f"{seq}\n")
    uevent_lines = [
        f"MAJOR={major}",
        f"MINOR={minor}",
        f"DEVNAME={name.split('/')[-1]}",
        f"DEVTYPE={devtype}",
    ]
    if seq is not None:
        uevent_lines.append(f"DISKSEQ={seq}")
    _write(dev_dir / "uevent", "\n".join(uevent_lines) + "\n")
    _write(dev_dir / "ro", "0\n")
    _write(dev_dir / "removable", "0\n")
    if size_sectors is not None:
        _write(dev_dir / "size", f"{size_sectors}\n")
    if partition is not None:
        _write(dev_dir / "partition", f"{partition}\n")
    if model is not None:
        _write(dev_dir / "device" / "model", f"{model}\n")
    if dm_name is not None:
        _write(dev_dir / "dm" / "name", f"{dm_name}\n")
    if dm_uuid is not None:
        _write(dev_dir / "dm" / "uuid", f"{dm_uuid}\n")
    # holders/slaves 目录先建出来（空目录也真实）
    (dev_dir / "holders").mkdir(parents=True, exist_ok=True)
    (dev_dir / "slaves").mkdir(parents=True, exist_ok=True)
    return dev_dir


def _write_proc(proc_root: Path, pid: int, mountinfo: str, swaps: str, ns_link: str) -> None:
    proc_pid = proc_root / str(pid)
    _write(proc_pid / "mountinfo", mountinfo)
    ns_dir = proc_pid / "ns"
    ns_dir.mkdir(parents=True, exist_ok=True)
    _symlink(ns_dir / "mnt", ns_link)
    _write(proc_root / "swaps", swaps)


def _wire_by_path(dev_disk_root: Path, slot: str, disk_name: str, partitions: list[str]) -> None:
    by_path = dev_disk_root / "by-path"
    by_path.mkdir(parents=True, exist_ok=True)
    dev_root = dev_disk_root.parent  # <root>/dev
    _symlink(by_path / slot, dev_root / disk_name)
    for part in partitions:
        # 分区名形如 sdb1，末尾数字即分区号
        index = "".join(ch for ch in part if ch.isdigit())
        _symlink(by_path / f"{slot}-part{index}", dev_root / part)


def _build_multilayer(root: Path) -> FixturePaths:
    sys_root = root / "sys"
    proc_root = root / "proc"
    dev_disk_root = root / "dev" / "disk"

    # ---- 整盘与分区
    sdb = _make_block(
        sys_root, "sdb", major=8, minor=16, seq=101,
        model="BACKUP-BAY 2TB", size_sectors=3_907_029_168,
    )
    sdb1 = _make_block(
        sys_root, "sdb/sdb1", major=8, minor=17, seq=None, devtype="partition",
        partition=1, size_sectors=1_953_523_008,
    )
    sdb2 = _make_block(
        sys_root, "sdb/sdb2", major=8, minor=18, seq=None, devtype="partition",
        partition=2, size_sectors=1_953_499_000,
    )
    # /sys/class/block 下的分区别名（真实 sysfs 中是指向盘目录内分区的符号链接）
    _symlink(sys_root / "class" / "block" / "sdb1", sdb1)
    _symlink(sys_root / "class" / "block" / "sdb2", sdb2)

    # ---- 多层 holders：sdb1 -> dm-0(crypt) -> dm-1(LVM)
    dm0 = _make_block(
        sys_root, "dm-0", major=253, minor=0, seq=201,
        dm_name="backup_crypt",
        dm_uuid="CRYPT-11111111-2222-3333-4444-555555555555",
        size_sectors=1_953_522_000,
    )
    dm1 = _make_block(
        sys_root, "dm-1", major=253, minor=1, seq=202,
        dm_name="vg_backup-lv_data",
        dm_uuid="LVM-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        size_sectors=1_953_000_000,
    )
    # ---- 另一分支：sdb2 -> dm-2（活动但未挂载，用作 swap）
    dm2 = _make_block(
        sys_root, "dm-2", major=253, minor=2, seq=203,
        dm_name="backup_secret_crypt",
        dm_uuid="CRYPT-66666666-7777-8888-9999-aaaaaaaaaaaa",
        size_sectors=1_953_498_000,
    )

    # holders 关系（自下而上）
    _symlink(sdb1 / "holders" / "dm-0", dm0)
    _symlink(dm0 / "holders" / "dm-1", dm1)
    _symlink(sdb2 / "holders" / "dm-2", dm2)
    # slaves 关系（自上而下记录下层）
    _symlink(dm0 / "slaves" / "sdb1", sdb1)
    _symlink(dm1 / "slaves" / "dm-0", dm0)
    _symlink(dm2 / "slaves" / "sdb2", sdb2)

    # ---- by-path 槽位
    _wire_by_path(dev_disk_root, SLOT, "sdb", ["sdb1", "sdb2"])

    # ---- 目标进程 4242 的 mountinfo（253:1 有三个挂载点，含转义空格）
    mountinfo = "\n".join(
        [
            # 无关的宿主盘挂载（噪声，设备号不在本链路）
            "8778 8541 8:1 /zgw/host /workspace rw,relatime - ext4 /dev/sda1 rw",
            "8790 8778 259:3 / /usr/bin/docker-init ro,relatime - ext4 /dev/nvme0n1p3 rw",
            # dm-1 = vg_backup-lv_data：同一层三个挂载点
            "9100 8778 253:1 /lv_data /backup/data rw,relatime shared:7 - ext4 "
            "/dev/mapper/vg_backup-lv_data rw",
            "9101 8778 253:1 /lv_data /mnt/backup-data rw,relatime shared:7 - ext4 "
            "/dev/mapper/vg_backup-lv_data rw",
            "9102 8778 253:1 /lv_data /backup/archive\\040dir rw,relatime - ext4 "
            "/dev/mapper/vg_backup-lv_data rw",
            "",
        ]
    )
    swaps = (
        "Filename\t\t\tType\t\tSize\t\tUsed\tPriority\n"
        "/dev/mapper/backup_secret_crypt\tpartition\t4194304\t123456\t-1\n"
    )
    _write_proc(root / "proc", PID, mountinfo, swaps, NS_MNT_LINK)

    return FixturePaths(
        root=root,
        sys_root=sys_root,
        proc_root=proc_root,
        dev_disk_root=dev_disk_root,
        state_dir=root / "state",
    )


def _build_replaced(root: Path) -> FixturePaths:
    sys_root = root / "sys"
    proc_root = root / "proc"
    dev_disk_root = root / "dev" / "disk"

    sdc = _make_block(
        sys_root, "sdc", major=8, minor=32, seq=301,
        model="NEW-BAY SSD 4TB", size_sectors=7_814_036_480,
    )
    sdc1 = _make_block(
        sys_root, "sdc/sdc1", major=8, minor=33, seq=None, devtype="partition",
        partition=1, size_sectors=7_814_035_136,
    )
    _symlink(sys_root / "class" / "block" / "sdc1", sdc1)

    dm9 = _make_block(
        sys_root, "dm-9", major=253, minor=9, seq=309,
        dm_name="new_backup_crypt",
        dm_uuid="CRYPT-ddddddd-eeee-ffff-0000-111111111111",
        size_sectors=7_814_034_000,
    )
    _symlink(sdc1 / "holders" / "dm-9", dm9)
    _symlink(dm9 / "slaves" / "sdc1", sdc1)

    _wire_by_path(dev_disk_root, SLOT, "sdc", ["sdc1"])

    mountinfo = "\n".join(
        [
            "8778 8541 8:1 /zgw/host /workspace rw,relatime - ext4 /dev/sda1 rw",
            "9200 8778 253:9 / /backup/new rw,relatime - ext4 "
            "/dev/mapper/new_backup_crypt rw",
            "",
        ]
    )
    # 换盘后旧的 swap 映射已不存在
    swaps = "Filename\t\t\tType\t\tSize\t\tUsed\tPriority\n"
    _write_proc(proc_root, PID, mountinfo, swaps, NS_MNT_LINK)

    return FixturePaths(
        root=root,
        sys_root=sys_root,
        proc_root=proc_root,
        dev_disk_root=dev_disk_root,
        state_dir=root / "state",
    )


def build_fixture(root: str | Path, scenario: str = SCENARIO_MULTILAYER) -> FixturePaths:
    """在 root 下（重新）构造指定场景；只清理 sys/proc/dev，保留 state。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("sys", "proc", "dev"):
        shutil.rmtree(root / sub, ignore_errors=True)
    if scenario == SCENARIO_MULTILAYER:
        return _build_multilayer(root)
    if scenario == SCENARIO_REPLACED:
        return _build_replaced(root)
    raise ValueError(f"未知夹具场景: {scenario!r}（可选 {SCENARIO_MULTILAYER}/{SCENARIO_REPLACED}）")


def replace_disk(root: str | Path) -> FixturePaths:
    """换盘交错：同一 by-path 槽位切换到已更换的新盘场景 B。"""
    return build_fixture(root, SCENARIO_REPLACED)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    root = Path(argv[0]) if argv else Path("./.fixture")
    scenario = argv[1] if len(argv) > 1 else SCENARIO_MULTILAYER
    paths = build_fixture(root, scenario)
    print(f"fixture [{scenario}] at {paths.root}")
    print(f"  SYSFS_ROOT={paths.sys_root}")
    print(f"  PROC_ROOT={paths.proc_root}")
    print(f"  DEV_DISK_ROOT={paths.dev_disk_root}")
    print(f"  slot={SLOT} pid={PID}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
