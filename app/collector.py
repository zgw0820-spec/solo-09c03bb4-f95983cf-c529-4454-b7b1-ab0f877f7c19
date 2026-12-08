"""一次完整核对的编排：指纹 → sysfs 拓扑 → mountinfo 关联 → 阻塞项 → 前后漂移。"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .errors import BlockDeviceNotVisibleError
from .fingerprint import (
    Fingerprint,
    capture_fingerprint,
    compare_fingerprints,
    now_iso,
)
from .models import (
    MountPointInfo,
    NodeView,
    ReviewInfo,
    SwapInfo,
    VerifyRequest,
    VerifyResponse,
)
from .mountinfo import MountEntry, SwapEntry, parse_mountinfo, parse_swaps
from .sysfs import SystemView
from .topology import (
    DEVICE_MAPPER,
    LOOP,
    MD_RAID,
    OTHER,
    PARTITION,
    WHOLE_DISK,
    TopoNode,
    Topology,
    trace_topology,
)

MAPPING_KINDS = {DEVICE_MAPPER, MD_RAID, LOOP}

KIND_ZH = {
    WHOLE_DISK: "整盘",
    PARTITION: "分区",
    DEVICE_MAPPER: "device-mapper(dm)",
    MD_RAID: "MD RAID",
    LOOP: "loop 回环",
    OTHER: "其他块设备",
}


# ----------------------------------------------------------------- 路径与关联
def _associated_paths(
    node: TopoNode, view: SystemView, slot: str, mounts: list[MountEntry]
) -> tuple[str | None, list[str]]:
    sysfs_path = str(view.sysfs_root / "class" / "block" / node.name)
    dev_path = f"/dev/{node.name}"
    paths: list[str] = [sysfs_path, dev_path]

    mapper_path: str | None = None
    if node.dm_name:
        mapper_path = f"/dev/mapper/{node.dm_name}"
        paths.append(mapper_path)
        by_id_dir = view.dev_disk_root / "by-id"
        by_id_candidates = [f"dm-name-{node.dm_name}"]
        if node.dm_uuid:
            by_id_candidates.append(f"dm-uuid-{node.dm_uuid}")
        for candidate in by_id_candidates:
            try:
                if (by_id_dir / candidate).exists():
                    paths.append(str(by_id_dir / candidate))
            except OSError:
                pass

    by_path = str(view.by_path_dir / slot)
    paths.append(by_path)

    # 分区对应的 by-path 分区槽（udev 命名：<slot>-part<n>）
    if node.kind == "partition" and node.partition_index is not None:
        part_link = view.by_path_dir / f"{slot}-part{node.partition_index}"
        try:
            if part_link.exists() or part_link.is_symlink():
                paths.append(str(part_link))
        except OSError:
            pass

    # 挂载点本身就是最重要的关联路径
    for mount in mounts:
        paths.append(mount.mount_point)

    # 去重并保序
    seen: set[str] = set()
    deduped: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            deduped.append(path)
    return mapper_path, deduped


def _swap_matches(
    swaps: list[SwapEntry], topology: Topology
) -> dict[str, list[SwapInfo]]:
    by_name = {node.name: node for node in topology.nodes.values()}
    by_dm_name = {node.dm_name: node for node in topology.nodes.values() if node.dm_name}
    matches: dict[str, list[SwapInfo]] = defaultdict(list)
    for swap in swaps:
        base = swap.filename.rstrip("/").split("/")[-1]
        node = by_name.get(base) or by_dm_name.get(base)
        if node is None:
            continue
        matches[node.name].append(
            SwapInfo(
                filename=swap.filename,
                type=swap.type,
                size_kb=swap.size_kb,
                used_kb=swap.used_kb,
                priority=swap.priority,
                matched_node=node.name,
            )
        )
    return dict(matches)


def _build_node_view(
    node: TopoNode,
    view: SystemView,
    slot: str,
    pid: int,
    mounts: list[MountEntry],
    swaps: list[SwapInfo],
) -> NodeView:
    mount_infos = [
        MountPointInfo(
            mount_id=m.mount_id,
            parent_id=m.parent_id,
            major_minor=m.major_minor,
            root=m.root,
            mount_point=m.mount_point,
            options=list(m.options),
            optional=dict(m.optional),
            fstype=m.fstype,
            source=m.source,
            super_options=list(m.super_options),
        )
        for m in mounts
    ]

    mapper_path, associated_paths = _associated_paths(node, view, slot, mounts)

    reasons: list[str] = []
    texts: list[str] = []

    if mounts:
        reasons.append("mounted")
        points = "、".join(m.mount_point for m in mounts)
        sources = "、".join(sorted({m.source for m in mounts if m.source}))
        texts.append(
            f"指定进程 PID {pid} 的 mountinfo 显示该层已挂载于：{points}"
            + (f"（设备源 {sources}）" if sources else "")
        )

    if swaps:
        reasons.append("swap_in_use")
        texts.append("出现在 /proc/swaps：" + "、".join(s.filename for s in swaps))

    if node.kind in MAPPING_KINDS:
        label = node.dm_name or node.name
        kind_zh = KIND_ZH.get(node.kind, node.kind)
        if mounts:
            reasons.append("active_mapping_mounted")
            texts.append(
                f"活动映射层 {node.name}（类型 {kind_zh}，映射名 {label}），映射之上存在挂载"
            )
        else:
            reasons.append("active_mapping_unmounted")
            texts.append(
                f"活动设备映射层 {node.name}（类型 {kind_zh}，映射名 {label}）"
                "未在目标进程 mountinfo 中发现挂载；未挂载的设备映射同样占用该盘，计为阻塞项"
            )

    if node.holder_names:
        reasons.append("claimed_by_holder")
        texts.append(f"被上层 holders 占用：{', '.join(node.holder_names)}")

    is_blocking = bool(mounts or swaps or node.kind in MAPPING_KINDS or node.holder_names)

    return NodeView(
        node_id=node.name,
        name=node.name,
        kind=node.kind,
        depth=node.depth,
        major=node.major,
        minor=node.minor,
        major_minor=node.major_minor,
        diskseq=node.diskseq,
        dm_name=node.dm_name,
        dm_uuid=node.dm_uuid,
        uevent_devtype=node.uevent_devtype,
        partition_index=node.partition_index,
        sysfs_path=str(view.sysfs_root / "class" / "block" / node.name),
        dev_path=f"/dev/{node.name}",
        mapper_path=mapper_path,
        by_path=str(view.by_path_dir / slot),
        associated_paths=associated_paths,
        is_blocking=is_blocking,
        blocking_reasons=reasons,
        reason_texts=texts,
        mounted=bool(mounts),
        mounts=mount_infos,
        swaps=swaps,
        partition_names=list(node.partition_names),
        holder_names=list(node.holder_names),
        slave_names=list(node.slave_names),
    )


def _compose_message(
    slot: str,
    root: TopoNode,
    blockers: list[NodeView],
    mount_total: int,
    unmounted_mappings: int,
    swap_total: int,
    drift_reasons: list[str],
    pid: int,
) -> str:
    head = ""
    if drift_reasons:
        head = "【结论待重查】采集前后身份信号发生变化：" + "；".join(drift_reasons) + "。"

    ident = f"{root.name}（{root.major_minor or '设备号未知'}，diskseq={root.diskseq if root.diskseq is not None else '未知'}）"
    if blockers:
        extra = f"，其中未挂载设备映射 {unmounted_mappings} 个" if unmounted_mappings else ""
        swap_clause = f"，交换设备占用 {swap_total} 处" if swap_total else ""
        body = (
            f"盘槽 {slot} 当前对应整盘 {ident}，追查链路中发现 {len(blockers)} 个阻塞项："
            f"挂载点 {mount_total} 个{extra}{swap_clause}。"
            "退盘前请按 blockers 中的关联路径逐处卸载挂载、拆除多层设备映射"
            "（顺序：先卸载最上层挂载，再自上而下拆除 holders）。"
        )
    else:
        body = (
            f"盘槽 {slot} 当前对应整盘 {ident}，其分区与多层 holders 链路中"
            "未发现挂载点、交换设备或活动映射，未发现阻塞项，可按流程退盘。"
            f"注意：本次仅核对 PID {pid} 的挂载命名空间；sysfs 中的映射是全局视图，"
            "若其他命名空间仍有挂载，对应映射会以未挂载映射形式列出。"
        )
    return head + body


# ----------------------------------------------------------------- 主流程
def collect_verification(view: SystemView, request: VerifyRequest) -> VerifyResponse:
    pid = request.pid

    # 1) 采集前指纹（同时完成盘槽解析与存在性校验）
    before = capture_fingerprint(view, request.slot, pid)

    root_name = before.resolved_block
    if not root_name or not view.block_exists(root_name):
        raise BlockDeviceNotVisibleError(
            f"盘槽 {request.slot} 解析到块设备 {root_name!r}，但 {view.block_root} 下不可见；"
            "请确认容器已挂载宿主 /sys，或 SYSFS_ROOT 指向正确的 sysfs 根",
            details={
                "slot": request.slot,
                "resolved_block": root_name,
                "block_root": str(view.block_root),
            },
        )

    # 2) sysfs 拓扑：整盘 -> 分区 -> 多层 holders
    topology = trace_topology(view, root_name)
    root_node = topology.nodes[root_name]

    # 3) 指定进程的 mountinfo（失败直接抛出，由 API 层转 404）
    mount_text = view.read_mountinfo(pid)
    mount_entries = parse_mountinfo(mount_text)

    swap_entries = parse_swaps(view.read_swaps()) if request.include_swaps else []
    swap_by_node = _swap_matches(swap_entries, topology)

    # 4) 采集后指纹并比对
    after = capture_fingerprint(view, request.slot, pid)
    drift = compare_fingerprints(before, after)

    # 5) 关联并构建视图
    mounts_by_dev: dict[str, list[MountEntry]] = defaultdict(list)
    for entry in mount_entries:
        mounts_by_dev[entry.major_minor].append(entry)

    node_views: list[NodeView] = []
    blockers: list[NodeView] = []
    mount_total = 0
    unmounted_mappings = 0
    swap_total = 0

    for name in topology.order:
        node = topology.nodes[name]
        node_mounts = mounts_by_dev.get(node.major_minor or "", []) if node.major_minor else []
        node_swaps = swap_by_node.get(name, [])
        view_node = _build_node_view(node, view, request.slot, pid, node_mounts, node_swaps)
        node_views.append(view_node)
        mount_total += len(node_mounts)
        swap_total += len(node_swaps)
        if view_node.is_blocking:
            blockers.append(view_node)
            if node.kind in MAPPING_KINDS and not node_mounts:
                unmounted_mappings += 1

    recheck_required = drift.recheck_required
    conclusion = "needs_recheck" if recheck_required else "stable"
    verdict = "blocked" if blockers else "clear"
    message = _compose_message(
        request.slot,
        root_node,
        blockers,
        mount_total,
        unmounted_mappings,
        swap_total,
        drift.reasons_zh,
        pid,
    )

    warnings: list[str] = []
    if before.mnt_ns_link is None and after.mnt_ns_link is None:
        warnings.append(
            f"无法读取 PID {pid} 的 /proc/{pid}/ns/mnt 身份，挂载命名空间变化检测不完整"
        )
    if before.slot_map_digest == after.slot_map_digest and not view.by_path_dir.is_dir():
        warnings.append(f"by-path 目录 {view.by_path_dir} 不可用，盘槽映射基于链接名解析")

    slot_resolution = {
        "slot": before.slot,
        "by_path_dir": str(view.by_path_dir),
        "link_path": str(view.by_path_dir / request.slot),
        "link_target": before.link_target,
        "resolved_path": before.resolved_path,
        "block_name": before.resolved_block,
        "major_minor": before.major_minor,
        "diskseq": before.diskseq,
        "sysfs_visible": view.block_exists(root_name),
    }
    namespace_info = {
        "pid": pid,
        "mnt_link": before.mnt_ns_link,
        "mnt_inode": before.mnt_ns_inode,
        "readable": before.mnt_ns_link is not None,
    }

    summary = {
        "chain_layers": len(node_views),
        "blocking_items": len(blockers),
        "mount_points": mount_total,
        "mounted_layers": sum(1 for n in node_views if n.mounted),
        "unmounted_mappings": unmounted_mappings,
        "swap_occupancies": swap_total,
        "max_depth": max((n.depth for n in topology.nodes.values()), default=0),
    }

    return VerifyResponse(
        collected_at=now_iso(),
        request=request,
        slot=request.slot,
        slot_resolution=slot_resolution,
        target_pid=pid,
        namespace=namespace_info,
        verdict=verdict,
        conclusion=conclusion,
        recheck_required=recheck_required,
        message_zh=message,
        warnings=warnings,
        summary=summary,
        blockers=blockers,
        topology=node_views,
        edges=topology.edges,
        drift=_drift_view(drift),
        fingerprint_before=_fp_view(before),
        fingerprint_after=_fp_view(after),
    )


def _fp_view(fp: Fingerprint):
    from .models import FingerprintView

    return FingerprintView(**fp.to_dict())


def _drift_view(drift):
    from .models import DriftReportView, DriftFieldView

    return DriftReportView(
        recheck_required=drift.recheck_required,
        fields=[DriftFieldView(**f.to_dict()) for f in drift.fields],
        reasons_zh=list(drift.reasons_zh),
    )


# ----------------------------------------------------------------- 凭上次复核
def build_review(fresh: VerifyResponse, record: dict[str, Any]) -> ReviewInfo:
    """把本次重新取数的结果与上次保存的结果对照（不使用旧响应作为结论）。"""
    saved_at = record.get("saved_at")
    last_response = record.get("response") or {}
    last_fp = last_response.get("fingerprint_after") or last_response.get("fingerprint_before") or {}
    fresh_fp = fresh.fingerprint_after.model_dump()

    reasons: list[str] = []

    last_block = last_fp.get("resolved_block")
    fresh_block = fresh_fp.get("resolved_block")
    last_seq = last_fp.get("diskseq")
    fresh_seq = fresh_fp.get("diskseq")
    last_link = last_fp.get("link_target")
    fresh_link = fresh_fp.get("link_target")
    last_mm = last_fp.get("major_minor")
    fresh_mm = fresh_fp.get("major_minor")

    block_changed = fresh_block != last_block
    seq_changed = fresh_seq is not None and last_seq is not None and fresh_seq != last_seq
    link_changed = fresh_link != last_link
    mm_changed = fresh_mm != last_mm

    disk_replaced = bool(block_changed or seq_changed or (link_changed and mm_changed))
    if disk_replaced:
        reasons.append(
            f"盘槽 {fresh.slot} 上的盘已更换：上次为 {last_block}（{last_mm}，diskseq={last_seq}，"
            f"链接 {last_link!r}）；本次为 {fresh_block}（{fresh_mm}，diskseq={fresh_seq}，"
            f"链接 {fresh_link!r}）"
        )

    map_digest_changed = fresh_fp.get("slot_map_digest") != last_fp.get("slot_map_digest")
    slot_mapping_changed = bool(block_changed or link_changed or mm_changed or map_digest_changed)
    if map_digest_changed and not disk_replaced:
        reasons.append(
            "by-path 盘槽映射表摘要与上次不同："
            f"{last_fp.get('slot_map_digest')} → {fresh_fp.get('slot_map_digest')}"
        )

    last_ns = last_fp.get("mnt_ns_link")
    fresh_ns = fresh_fp.get("mnt_ns_link")
    namespace_changed = bool(fresh_ns and last_ns and fresh_ns != last_ns)
    if namespace_changed:
        reasons.append(f"目标挂载命名空间身份变化：{last_ns} → {fresh_ns}")

    last_topology = last_response.get("topology", [])
    last_names = {node.get("name") for node in last_topology}
    fresh_names = [node.name for node in fresh.topology]
    added = [name for name in fresh_names if name not in last_names]
    removed = sorted(name for name in last_names if name is not None and name not in set(fresh_names))

    last_mounts = {
        node.get("name"): {m.get("mount_point") for m in node.get("mounts", [])}
        for node in last_topology
    }
    mount_diff: list[str] = []
    for node in fresh.topology:
        current = {m.mount_point for m in node.mounts}
        previous = last_mounts.get(node.name, set())
        for point in sorted(current - previous):
            mount_diff.append(f"{node.name} 新增挂载点 {point}")
        for point in sorted(previous - current):
            mount_diff.append(f"{node.name} 移除挂载点 {point}")

    recheck_required = bool(disk_replaced or namespace_changed or slot_mapping_changed)

    if disk_replaced:
        prompt = (
            f"盘槽 {fresh.slot} 上的盘已更换，请重新选盘：先用 GET /api/v1/slots 确认新盘的 "
            "by-path 槽位，再对新槽位调用 POST /api/v1/verify 建立新基线后才能继续退盘核对。"
        )
    elif namespace_changed or slot_mapping_changed:
        prompt = "盘槽映射或目标挂载命名空间身份相对上次发生变化，本次结论请按待重查处理。"
    elif added or removed or mount_diff:
        prompt = "链路或挂载点相对上次结果有增减，请查看差异并重新确认阻塞项。"
    else:
        prompt = "本次重新取数结果与上次基线一致，未发现盘更换或身份变化。"

    return ReviewInfo(
        compared_at=now_iso(),
        saved_at=saved_at,
        disk_replaced=disk_replaced,
        slot_mapping_changed=slot_mapping_changed,
        namespace_changed=namespace_changed,
        recheck_required=recheck_required,
        reasons_zh=reasons,
        added_node_ids=added,
        removed_node_ids=removed,
        mount_point_diff=mount_diff,
        prompt_zh=prompt,
    )
