"""统一的业务异常与 HTTP 状态映射。"""
from __future__ import annotations

from typing import Any


class DiskGuardError(Exception):
    """所有可预期业务错误的基类。"""

    code: str = "disk_guard_error"
    status_code: int = 500

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class SlotInvalidError(DiskGuardError):
    code = "invalid_slot"
    status_code = 400


class SlotNotFoundError(DiskGuardError):
    code = "slot_not_found"
    status_code = 404


class BlockDeviceNotVisibleError(DiskGuardError):
    code = "block_device_not_visible"
    status_code = 409


class ProcessMountInfoUnavailable(DiskGuardError):
    code = "mountinfo_unavailable"
    status_code = 404


class NoLastResultError(DiskGuardError):
    code = "no_last_result"
    status_code = 409


class FilenameInvalidError(DiskGuardError):
    code = "invalid_filename"
    status_code = 400


class PublishTargetError(DiskGuardError):
    """目标目录/体积/校验和等接单或发布前置条件不满足。"""

    code = "publish_target_rejected"
    status_code = 409


class MountChangedError(DiskGuardError):
    """传输期间盘或挂载身份发生变化（含同设备号重挂），发布退回。"""

    code = "mount_changed"
    status_code = 409


class PublishConfinementError(DiskGuardError):
    """写入试图越出接单时确认的挂载，或发布冲突/替换失败。"""

    code = "publish_confinement_violation"
    status_code = 409
