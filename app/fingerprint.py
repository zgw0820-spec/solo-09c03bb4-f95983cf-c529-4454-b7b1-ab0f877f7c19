"""采集前后指纹与变化判定。

三类身份信号（需求明确要求）：
1. diskseq：整盘（及链路设备）的内核盘序号；盘被更换/重枚举会变。
2. 盘槽映射：/dev/disk/by-path/<slot> 的链接目标、解析出的块设备与
   major:minor，外加整个 by-path 目录的映射摘要。
3. 目标挂载命名空间身份：/proc/<pid>/ns/mnt 的 ``mnt:[inode]``。

一次核对在“开始追查前”和“完成追查后”各采一次指纹；任一信号变化，
本次结论标记为待重查（needs_recheck）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .sysfs import NamespaceIdentity, SlotResolution, SystemView


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class Fingerprint:
    captured_at: str
    mnt_pid: int
    slot: str
    link_target: str | None
    resolved_path: str
    resolved_block: str | None
    major_minor: str | None
    diskseq: int | None
    slot_map_digest: str
    mnt_ns_link: str | None
    mnt_ns_inode: int | None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class DriftField:
    name: str
    label_zh: str
    before: Any
    after: Any
    changed: bool
    reason_zh: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class DriftReport:
    recheck_required: bool
    fields: list[DriftField] = field(default_factory=list)
    reasons_zh: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recheck_required": self.recheck_required,
            "fields": [f.to_dict() for f in self.fields],
            "reasons_zh": list(self.reasons_zh),
        }


def capture_fingerprint(view: SystemView, slot: str, pid: int) -> Fingerprint:
    """采集一次完整指纹。槽位不存在时抛出 SlotNotFoundError。"""
    resolution: SlotResolution = view.resolve_slot(slot)
    ns: NamespaceIdentity | None = view.namespace_identity(pid)
    return Fingerprint(
        captured_at=now_iso(),
        mnt_pid=pid,
        slot=slot,
        link_target=resolution.link_target,
        resolved_path=resolution.resolved_path,
        resolved_block=resolution.block_name,
        major_minor=resolution.major_minor,
        diskseq=view.diskseq(resolution.block_name) if resolution.sysfs_visible else None,
        slot_map_digest=view.slot_map_digest(),
        mnt_ns_link=ns.mnt_link if ns else None,
        mnt_ns_inode=ns.st_ino if ns else None,
    )


def _ns_identity(fp: Fingerprint) -> str | None:
    return fp.mnt_ns_link if fp.mnt_ns_link is not None else (
        f"stat:{fp.mnt_ns_inode}" if fp.mnt_ns_inode is not None else None
    )


def compare_fingerprints(before: Fingerprint, after: Fingerprint) -> DriftReport:
    fields: list[DriftField] = []
    reasons: list[str] = []

    # 1) diskseq
    seq_changed = before.diskseq != after.diskseq
    fields.append(
        DriftField(
            name="diskseq",
            label_zh="整盘 diskseq",
            before=before.diskseq,
            after=after.diskseq,
            changed=seq_changed,
            reason_zh=(
                f"diskseq 由 {before.diskseq} 变为 {after.diskseq}，"
                "盘可能在采集期间被更换或重新枚举"
                if seq_changed
                else "diskseq 未变化"
            ),
        )
    )
    if seq_changed:
        reasons.append(f"diskseq 变化（{before.diskseq} → {after.diskseq}）")

    # 2a) 所选槽位的解析映射（链接目标 + 块设备 + 设备号）
    before_slot_tuple = (before.link_target, before.resolved_block, before.major_minor)
    after_slot_tuple = (after.link_target, after.resolved_block, after.major_minor)
    slot_changed = before_slot_tuple != after_slot_tuple
    fields.append(
        DriftField(
            name="selected_slot_mapping",
            label_zh="所选盘槽映射",
            before=list(before_slot_tuple),
            after=list(after_slot_tuple),
            changed=slot_changed,
            reason_zh=(
                f"盘槽 {before.slot} 的映射由 "
                f"{before.resolved_block}({before.major_minor}, link={before.link_target!r}) "
                f"变为 {after.resolved_block}({after.major_minor}, link={after.link_target!r})"
                if slot_changed
                else "所选盘槽映射未变化"
            ),
        )
    )
    if slot_changed:
        reasons.append(
            f"盘槽映射变化：{before.resolved_block}({before.major_minor}) → "
            f"{after.resolved_block}({after.major_minor})"
        )

    # 2b) 整个 by-path 映射表摘要
    map_changed = before.slot_map_digest != after.slot_map_digest
    fields.append(
        DriftField(
            name="by_path_map_digest",
            label_zh="by-path 槽位映射表摘要",
            before=before.slot_map_digest,
            after=after.slot_map_digest,
            changed=map_changed,
            reason_zh=(
                f"by-path 映射表摘要由 {before.slot_map_digest} 变为 {after.slot_map_digest}"
                if map_changed
                else "by-path 映射表摘要未变化"
            ),
        )
    )
    if map_changed and not slot_changed:
        reasons.append(f"by-path 槽位映射表发生变化（摘要 {before.slot_map_digest} → {after.slot_map_digest}）")

    # 3) 目标挂载命名空间身份
    before_ns = _ns_identity(before)
    after_ns = _ns_identity(after)
    ns_changed = before_ns != after_ns
    fields.append(
        DriftField(
            name="mnt_namespace",
            label_zh="目标挂载命名空间身份",
            before=before_ns,
            after=after_ns,
            changed=ns_changed,
            reason_zh=(
                f"PID {before.mnt_pid} 的挂载命名空间身份由 {before_ns} 变为 {after_ns}"
                if ns_changed
                else "目标挂载命名空间身份未变化"
            ),
        )
    )
    if ns_changed:
        reasons.append(f"目标挂载命名空间身份变化（{before_ns} → {after_ns}）")

    return DriftReport(recheck_required=bool(reasons), fields=fields, reasons_zh=reasons)
