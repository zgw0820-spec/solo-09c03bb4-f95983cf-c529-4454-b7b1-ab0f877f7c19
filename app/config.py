"""运行配置：全部可通过环境变量覆盖。

默认值面向“直接运行在备份机上”的场景（真实 /sys、/proc、/dev/disk）。
测试与随仓库附带的夹具样例会把这些根目录指向临时合成树，从而在没有
特权块设备的环境里也能完整演练多层映射与换盘交错。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _list_env(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(os.pathsep) if item.strip()]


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
    # 归档发布允许的目标目录根（冒号分隔）；目标目录必须等于其一或位于其下
    archive_roots: tuple[str, ...] = field(default_factory=lambda: ("/srv/backup",))
    # 流式接收的单块字节数（内存占用上限只与它有关，不随文件大小增长）
    publish_chunk_size: int = 8 * 1024 * 1024
    # 传输期间每写满多少字节做一次盘/挂载身份复核
    publish_recheck_interval_bytes: int = 64 * 1024 * 1024
    # 单次发布允许的最大文件字节数（默认 1 TiB；0 表示不限制）
    publish_max_bytes: int = 1024 * 1024 * 1024 * 1024
    # 是否强制暂存文件所在文件系统设备号必须属于接单确认的设备集合。
    # 生产必须为 true；合成夹具无法伪造真实 st_dev，测试环境可关闭。
    publish_enforce_staging_dev: bool = True
    version: str = "1.1.0"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            sysfs_root=os.environ.get("SYSFS_ROOT", "/sys"),
            proc_root=os.environ.get("PROC_ROOT", "/proc"),
            dev_disk_root=os.environ.get("DEV_DISK_ROOT", "/dev/disk"),
            state_dir=os.environ.get("STATE_DIR", "/var/lib/disk-guard"),
            default_pid=_int_env("DEFAULT_TARGET_PID", 1),
            archive_roots=tuple(_list_env("ARCHIVE_ROOTS", ["/srv/backup"])),
            publish_chunk_size=_int_env("PUBLISH_CHUNK_SIZE", 8 * 1024 * 1024),
            publish_recheck_interval_bytes=_int_env(
                "PUBLISH_RECHECK_INTERVAL_BYTES", 64 * 1024 * 1024
            ),
            publish_max_bytes=_int_env("PUBLISH_MAX_BYTES", 1024 * 1024 * 1024 * 1024),
            publish_enforce_staging_dev=os.environ.get(
                "PUBLISH_ENFORCE_STAGING_DEV", "true"
            ).lower()
            not in ("0", "false", "no", "off"),
        )
