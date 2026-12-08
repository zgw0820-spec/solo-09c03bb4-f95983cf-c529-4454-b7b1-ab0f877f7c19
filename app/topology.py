"""从 sysfs 追查盘槽对应的整盘、分区与多层 holders 映射。

遍历方向（自下而上）::

    选定 by-path 槽 -> 整盘 sdb
        ├── sdb1 (partition)
        │     └── holders: dm-0 (dm-crypt)
        │           └── holders: dm-1 (LVM linear)   # 多层映射
        └── sdb2 (partition)
              └── holders: dm-2 (另一活动映射，可能未挂载)

holders/ 目录里的每个名字都是“占用本设备的上层块设备”，递归展开即可
覆盖任意层数（dm 套 dm、md 上的 dm、loop 映射等）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .sysfs import SystemView

WHOLE_DISK = "whole_disk"
PARTITION = "partition"
DEVICE_MAPPER = "device_mapper"
MD_RAID = "md_raid"
LOOP = "loop"
OTHER = "other"

_MD_NAME = re.compile(r"^md\d+$")
_LOOP_NAME = re.compile(r"^loop\d+$")
_DM_NAME = re.compile(r"^dm-\d+$")


@dataclass
class TopoNode:
    name: str
    kind: str
    depth: int
    major: int | None
    minor: int | None
    major_minor: str | None
    diskseq: int | None
    dm_name: str | None = None
    dm_uuid: str | None = None
    uevent_devtype: str | None = None
    partition_index: int | None = None
    partition_names: list[str] = field(default_factory=list)
    holder_names: list[str] = field(default_factory=list)
    slave_names: list[str] = field(default_factory=list)


@dataclass
class Topology:
    root_name: str
    nodes: dict[str, TopoNode]
    order: list[str]  # BFS 访问顺序
    edges: list[dict[str, str]]

    def get(self, name: str) -> TopoNode | None:
        return self.nodes.get(name)


def classify_node(view: SystemView, name: str, *, is_partition: bool) -> str:
    uevent = view.uevent(name)
    devtype = uevent.get("DEVTYPE", "")
    if is_partition or devtype == "partition":
        return PARTITION
    # dm 设备在 sysfs 下有 dm/name；名字形如 dm-0
    if _DM_NAME.match(name) or view.dm_name(name) is not None:
        return DEVICE_MAPPER
    if _MD_NAME.match(name):
        return MD_RAID
    if _LOOP_NAME.match(name):
        return LOOP
    if devtype == "disk":
        return WHOLE_DISK
    return OTHER


def _partition_index(view: SystemView, name: str) -> int | None:
    raw = view.read_block_file(name, "partition")
    if raw and raw.isdigit():
        return int(raw)
    return None


def trace_topology(view: SystemView, root_name: str) -> Topology:
    """从整盘名出发做 BFS，返回完整链路（含所有分区与递归 holders）。"""
    nodes: dict[str, TopoNode] = {}
    order: list[str] = []
    edges: list[dict[str, str]] = []
    visited: set[str] = set()

    # 队列元素：(设备名, 深度)
    queue: list[tuple[str, int]] = [(root_name, 0)]
    head = 0
    while head < len(queue):
        name, depth = queue[head]
        head += 1
        if name in visited:
            continue
        visited.add(name)

        dev = view.dev_id(name)
        is_part = view.is_partition(name)
        kind = classify_node(view, name, is_partition=is_part)
        uevent = view.uevent(name)

        partition_names = view.partition_names(name) if kind == WHOLE_DISK or not is_part else []
        holder_names = view.holder_names(name)
        slave_names = view.slave_names(name)

        node = TopoNode(
            name=name,
            kind=kind,
            depth=depth,
            major=dev[0] if dev else None,
            minor=dev[1] if dev else None,
            major_minor=f"{dev[0]}:{dev[1]}" if dev else None,
            diskseq=view.diskseq(name),
            dm_name=view.dm_name(name),
            dm_uuid=view.dm_uuid(name),
            uevent_devtype=uevent.get("DEVTYPE"),
            partition_index=_partition_index(view, name) if is_part else None,
            partition_names=partition_names,
            holder_names=holder_names,
            slave_names=slave_names,
        )
        nodes[name] = node
        order.append(name)

        # 整盘 -> 分区（包含关系）
        for part in partition_names:
            edges.append({"from": name, "to": part, "relation": "contains_partition"})
            if part not in visited:
                queue.append((part, depth + 1))

        # 本设备 -> 上层 holders（映射关系，可多层递归）
        for holder in holder_names:
            edges.append({"from": name, "to": holder, "relation": "holder"})
            if holder not in visited:
                queue.append((holder, depth + 1))

    return Topology(root_name=root_name, nodes=nodes, order=order, edges=edges)
