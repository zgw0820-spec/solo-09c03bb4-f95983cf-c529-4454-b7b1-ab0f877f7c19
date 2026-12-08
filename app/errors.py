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
