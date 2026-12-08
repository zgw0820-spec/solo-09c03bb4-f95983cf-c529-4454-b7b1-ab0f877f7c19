"""mountinfo / swaps 解析单测。"""
from app.mountinfo import parse_mountinfo, parse_swaps, unescape_octal


SAMPLE = (
    "8778 8541 253:1 /lv_data /backup/archive\\040dir rw,relatime shared:7 - "
    "ext4 /dev/mapper/vg_backup-lv_data rw\n"
    "8791 8778 8:1 /zgw/projects/solo\\040linux /workspace rw,relatime - "
    "ext4 /dev/sda1 rw\n"
    "garbage line without enough fields\n"
)


def test_unescape_octal():
    assert unescape_octal("a\\040b") == "a b"
    assert unescape_octal("no-escape") == "no-escape"


def test_parse_mountinfo_fields_and_escapes():
    entries = parse_mountinfo(SAMPLE)
    assert len(entries) == 2  # 坏行被跳过
    first = entries[0]
    assert first.mount_id == 8778
    assert first.parent_id == 8541
    assert first.major_minor == "253:1"
    assert first.root == "/lv_data"
    assert first.mount_point == "/backup/archive dir"  # \040 还原
    assert first.options == ("rw", "relatime")
    assert first.optional == {"shared": "7"}
    assert first.fstype == "ext4"
    assert first.source == "/dev/mapper/vg_backup-lv_data"
    assert first.super_options == ("rw",)

    second = entries[1]
    assert second.mount_point == "/workspace"
    assert second.source == "/dev/sda1"


def test_parse_swaps():
    text = (
        "Filename\t\tType\tSize\tUsed\tPriority\n"
        "/dev/mapper/secret\tpartition\t4194304\t123456\t-1\n"
        "/dev/nvme0n1p4 partition 24321020 10488192 -1\n"
    )
    swaps = parse_swaps(text)
    assert len(swaps) == 2
    assert swaps[0].filename == "/dev/mapper/secret"
    assert swaps[0].size_kb == 4194304
    assert swaps[0].priority == -1
    assert swaps[1].filename == "/dev/nvme0n1p4"
    assert parse_swaps(None) == []
    assert parse_swaps("") == []
