"""解析 Linux /proc/<pid>/mountinfo 与 /proc/swaps。

mountinfo 格式（proc(5)）::

    mount_id parent_id major:minor root mount_point options [optional ...] - fstype source super_options

路径中的空格等字符以八进制转义（如 ``\\040``）表示，解析后还原。
设备匹配使用第 3 字段的 ``major:minor``——这是挂载所在块设备的内核设备号，
比匹配 source 字符串（UUID=/dev/mapper/...）更可靠。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def unescape_octal(value: str) -> str:
    """还原 mountinfo 中的 \\ooo 八进制转义。"""
    return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


@dataclass(frozen=True)
class MountEntry:
    mount_id: int
    parent_id: int
    dev_major: int
    dev_minor: int
    root: str
    mount_point: str
    options: tuple[str, ...]
    optional: dict[str, str] = field(default_factory=dict)
    fstype: str = ""
    source: str = ""
    super_options: tuple[str, ...] = ()

    @property
    def major_minor(self) -> str:
        return f"{self.dev_major}:{self.dev_minor}"

    def to_dict(self) -> dict:
        return {
            "mount_id": self.mount_id,
            "parent_id": self.parent_id,
            "major_minor": self.major_minor,
            "root": self.root,
            "mount_point": self.mount_point,
            "options": list(self.options),
            "optional": dict(self.optional),
            "fstype": self.fstype,
            "source": self.source,
            "super_options": list(self.super_options),
        }


def parse_mountinfo(text: str) -> list[MountEntry]:
    entries: list[MountEntry] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # 字段内空白已被转义，直接按空白切分即可
        tokens = line.split()
        if len(tokens) < 7:
            continue
        try:
            mount_id = int(tokens[0])
            parent_id = int(tokens[1])
            major_raw, minor_raw = tokens[2].split(":", 1)
            dev_major, dev_minor = int(major_raw), int(minor_raw)
        except (ValueError, IndexError):
            continue

        root = unescape_octal(tokens[3])
        mount_point = unescape_octal(tokens[4])
        options = tuple(tokens[5].split(",")) if tokens[5] != "-" else ()

        index = 6
        optional: dict[str, str] = {}
        while index < len(tokens) and tokens[index] != "-":
            item = tokens[index]
            if ":" in item:
                key, value = item.split(":", 1)
                optional[key] = unescape_octal(value)
            index += 1

        fstype = source = ""
        super_options: tuple[str, ...] = ()
        if index < len(tokens) and tokens[index] == "-":
            index += 1
            if index < len(tokens):
                fstype = tokens[index]
            if index + 1 < len(tokens):
                source = unescape_octal(tokens[index + 1])
            if index + 2 < len(tokens):
                super_options = tuple(tokens[index + 2].split(","))

        entries.append(
            MountEntry(
                mount_id=mount_id,
                parent_id=parent_id,
                dev_major=dev_major,
                dev_minor=dev_minor,
                root=root,
                mount_point=mount_point,
                options=options,
                optional=optional,
                fstype=fstype,
                source=source,
                super_options=super_options,
            )
        )
    return entries


@dataclass(frozen=True)
class SwapEntry:
    filename: str
    type: str
    size_kb: int
    used_kb: int
    priority: int

    def to_dict(self) -> dict:
        return {
            "filename": self.filename,
            "type": self.type,
            "size_kb": self.size_kb,
            "used_kb": self.used_kb,
            "priority": self.priority,
        }


def parse_swaps(text: str | None) -> list[SwapEntry]:
    if not text:
        return []
    entries: list[SwapEntry] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("Filename"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            entries.append(
                SwapEntry(
                    filename=unescape_octal(parts[0]),
                    type=parts[1],
                    size_kb=int(parts[2]),
                    used_kb=int(parts[3]),
                    priority=int(parts[4]),
                )
            )
        except ValueError:
            continue
    return entries
