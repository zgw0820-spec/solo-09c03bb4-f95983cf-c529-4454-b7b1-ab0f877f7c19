"""运行配置：全部可通过环境变量覆盖。

默认值面向“直接运行在备份机上”的场景（真实 /sys、/proc、/dev/disk）。
测试与随仓库附带的夹具样例会把这些根目录指向临时合成树，从而在没有
特权块设备的环境里也能完整演练多层映射与换盘交错。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    # sysfs 根：其下应有 class/block/<dev>/...
    sysfs_root: str = "/sys"
    # proc 根：其下应有 <pid>/mountinfo、<pid>/ns/mnt、swaps
    proc_root: str = "/proc"
    # 磁盘设备目录根：其下应有 by-path/<slot> 符号链接
    dev_disk_root: str = "/dev/disk"
    # 上次核对结果的持久化目录
    state_dir: str = "/var/lib/disk-guard"
    # 调用方未指定 pid 时使用的目标进程
    default_pid: int = 1
    version: str = "1.0.0"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            sysfs_root=os.environ.get("SYSFS_ROOT", "/sys"),
            proc_root=os.environ.get("PROC_ROOT", "/proc"),
            dev_disk_root=os.environ.get("DEV_DISK_ROOT", "/dev/disk"),
            state_dir=os.environ.get("STATE_DIR", "/var/lib/disk-guard"),
            default_pid=_int_env("DEFAULT_TARGET_PID", 1),
        )
