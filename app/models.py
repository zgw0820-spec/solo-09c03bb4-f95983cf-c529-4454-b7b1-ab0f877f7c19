"""API 请求/响应模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from . import __version__


class VerifyRequest(BaseModel):
    slot: str = Field(..., min_length=1, max_length=256, description="/dev/disk/by-path 下的盘槽名")
    pid: int = Field(default=1, ge=1, le=4_194_304, description="目标进程 PID，读取其 mountinfo")
    save: bool = Field(default=True, description="是否把本次结果保存为该盘槽的上次结果")
    include_swaps: bool = Field(default=True, description="是否额外核对 /proc/swaps 中的交换设备")

    @field_validator("slot")
    @classmethod
    def _validate_slot(cls, value: str) -> str:
        from .errors import SlotInvalidError
        from .sysfs import SystemView

        try:
            return SystemView.validate_slot_name(value)
        except SlotInvalidError as exc:
            # 让 Pydantic/FastAPI 统一转成 422 校验错误
            raise ValueError(exc.message) from exc


class RecheckRequest(BaseModel):
    slot: str | None = Field(default=None, max_length=256, description="盘槽名；省略则取最近一次结果")
    pid: int | None = Field(default=None, ge=1, le=4_194_304, description="覆盖上次使用的 PID")
    save: bool = Field(default=True)

    @field_validator("slot")
    @classmethod
    def _validate_slot(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from .errors import SlotInvalidError
        from .sysfs import SystemView

        try:
            return SystemView.validate_slot_name(value)
        except SlotInvalidError as exc:
            raise ValueError(exc.message) from exc


class MountPointInfo(BaseModel):
    mount_id: int
    parent_id: int
    major_minor: str
    root: str
    mount_point: str
    options: list[str] = []
    optional: dict[str, str] = {}
    fstype: str = ""
    source: str = ""
    super_options: list[str] = []


class SwapInfo(BaseModel):
    filename: str
    type: str
    size_kb: int
    used_kb: int
    priority: int
    matched_node: str | None = None


class NodeView(BaseModel):
    """链路中的一个块设备层（整盘/分区/映射层）。"""

    node_id: str
    name: str
    kind: str
    depth: int
    major: int | None = None
    minor: int | None = None
    major_minor: str | None = None
    diskseq: int | None = None
    dm_name: str | None = None
    dm_uuid: str | None = None
    uevent_devtype: str | None = None
    partition_index: int | None = None

    sysfs_path: str
    dev_path: str
    mapper_path: str | None = None
    by_path: str | None = None
    associated_paths: list[str] = []

    is_blocking: bool = False
    blocking_reasons: list[str] = []
    reason_texts: list[str] = []

    mounted: bool = False
    mounts: list[MountPointInfo] = []
    swaps: list[SwapInfo] = []

    partition_names: list[str] = []
    holder_names: list[str] = []
    slave_names: list[str] = []


class FingerprintView(BaseModel):
    captured_at: str
    mnt_pid: int
    slot: str
    link_target: str | None = None
    resolved_path: str
    resolved_block: str | None = None
    major_minor: str | None = None
    diskseq: int | None = None
    slot_map_digest: str
    mnt_ns_link: str | None = None
    mnt_ns_inode: int | None = None


class DriftFieldView(BaseModel):
    name: str
    label_zh: str
    before: Any = None
    after: Any = None
    changed: bool
    reason_zh: str


class DriftReportView(BaseModel):
    recheck_required: bool
    fields: list[DriftFieldView] = []
    reasons_zh: list[str] = []


class ReviewInfo(BaseModel):
    compared_at: str
    saved_at: str | None = None
    disk_replaced: bool = False
    slot_mapping_changed: bool = False
    namespace_changed: bool = False
    recheck_required: bool = False
    reasons_zh: list[str] = []
    added_node_ids: list[str] = []
    removed_node_ids: list[str] = []
    mount_point_diff: list[str] = []
    prompt_zh: str | None = None


class VerifyResponse(BaseModel):
    service: str = "disk-guard"
    version: str = __version__
    collected_at: str
    request: VerifyRequest

    slot: str
    slot_resolution: dict[str, Any]
    target_pid: int
    namespace: dict[str, Any]

    verdict: Literal["clear", "blocked"]
    conclusion: Literal["stable", "needs_recheck"]
    recheck_required: bool

    message_zh: str
    warnings: list[str] = []

    summary: dict[str, Any]
    blockers: list[NodeView]
    topology: list[NodeView]
    edges: list[dict[str, str]]

    drift: DriftReportView
    fingerprint_before: FingerprintView
    fingerprint_after: FingerprintView
    review: ReviewInfo | None = None


class SlotEntry(BaseModel):
    slot: str
    entry_type: str = "disk"  # disk | partition_link | partition
    link_target: str | None = None
    link_path: str
    resolved_path: str
    block_name: str
    major_minor: str | None = None
    diskseq: int | None = None
    model: str | None = None
    sysfs_visible: bool


class SlotsResponse(BaseModel):
    by_path_dir: str
    available: bool
    count: int
    slots: list[SlotEntry]


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    time: str
    roots: dict[str, str]
    state_dir: str
    state_writable: bool


# ------------------------------------------------------------- 归档发布
class PublishPreflightRequest(BaseModel):
    slot: str = Field(..., min_length=1, max_length=256, description="/dev/disk/by-path 下的盘槽名")
    pid: int | None = Field(default=None, ge=1, le=4_194_304, description="目标进程 PID；省略取服务默认")
    target_dir: str = Field(..., min_length=1, max_length=4096, description="备份盘上的挂载点目录（绝对路径）")
    filename: str | None = Field(default=None, max_length=255, description="可选：同时校验文件名")

    @field_validator("slot")
    @classmethod
    def _validate_slot(cls, value: str) -> str:
        from .errors import SlotInvalidError
        from .sysfs import SystemView

        try:
            return SystemView.validate_slot_name(value)
        except SlotInvalidError as exc:
            raise ValueError(exc.message) from exc

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from .errors import FilenameInvalidError
        from .publisher import validate_filename

        try:
            return validate_filename(value)
        except FilenameInvalidError as exc:
            raise ValueError(exc.message) from exc


class PublishTargetEntry(BaseModel):
    mount_point: str
    major_minor: str
    node_name: str
    node_kind: str
    mount_id: int
    fstype: str
    source: str
    within_archive_roots: bool


class PublishPreflightResponse(BaseModel):
    service: str = "disk-guard"
    version: str = __version__
    checked_at: str
    slot: str
    pid: int
    target_dir: str | None = None
    filename: str | None = None
    admitted: bool
    mount: dict[str, Any] | None = None
    allowed_devices: list[dict[str, Any]] = []
    disk: dict[str, Any] | None = None
    candidate_targets: list[PublishTargetEntry] = []
    message_zh: str


class PublishResultResponse(BaseModel):
    service: str = "disk-guard"
    version: str = __version__
    published_at: str
    result: dict[str, Any]
