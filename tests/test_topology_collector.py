"""sysfs 拓扑追查与采集编排的测试（合成多层夹具 + 真实宿主只读冒烟）。"""
from pathlib import Path

import pytest

from app.collector import collect_verification
from app.models import VerifyRequest
from app.topology import trace_topology
from fixture_builder import PID, SLOT


def test_topology_traces_partitions_and_multi_layer_holders(view):
    resolution = view.resolve_slot(SLOT)
    assert resolution.block_name == "sdb"
    assert resolution.major_minor == "8:16"
    assert resolution.sysfs_visible is True

    topo = trace_topology(view, "sdb")
    assert set(topo.nodes) == {"sdb", "sdb1", "sdb2", "dm-0", "dm-1", "dm-2"}

    sdb = topo.nodes["sdb"]
    assert sdb.kind == "whole_disk"
    assert sdb.diskseq == 101
    assert sdb.partition_names == ["sdb1", "sdb2"]

    sdb1 = topo.nodes["sdb1"]
    assert sdb1.kind == "partition"
    assert sdb1.partition_index == 1
    assert sdb1.holder_names == ["dm-0"]

    dm0 = topo.nodes["dm-0"]
    assert dm0.kind == "device_mapper"
    assert dm0.dm_name == "backup_crypt"
    assert dm0.holder_names == ["dm-1"]  # 第二层映射
    assert dm0.slave_names == ["sdb1"]

    dm1 = topo.nodes["dm-1"]
    assert dm1.dm_name == "vg_backup-lv_data"
    assert dm1.depth == 3  # sdb(0) -> sdb1(1) -> dm-0(2) -> dm-1(3)

    dm2 = topo.nodes["dm-2"]
    assert dm2.dm_name == "backup_secret_crypt"
    assert dm2.holder_names == []

    relations = {(e["from"], e["to"], e["relation"]) for e in topo.edges}
    assert ("sdb", "sdb1", "contains_partition") in relations
    assert ("sdb1", "dm-0", "holder") in relations
    assert ("dm-0", "dm-1", "holder") in relations
    assert ("sdb2", "dm-2", "holder") in relations


def test_collect_multilayer_fixture(view):
    resp = collect_verification(view, VerifyRequest(slot=SLOT, pid=PID))

    assert resp.verdict == "blocked"
    assert resp.conclusion == "stable"
    assert resp.recheck_required is False
    assert resp.drift.recheck_required is False
    assert resp.fingerprint_before.diskseq == 101
    assert resp.fingerprint_after.diskseq == 101
    assert resp.namespace["mnt_link"] == "mnt:[4026539999]"

    by_name = {n.name: n for n in resp.topology}
    assert set(by_name) == {"sdb", "sdb1", "sdb2", "dm-0", "dm-1", "dm-2"}

    blockers = {b.name: b for b in resp.blockers}
    # 裸整盘 sdb 没有挂载/映射/holders，不是阻塞项
    assert "sdb" not in blockers
    assert set(blockers) == {"sdb1", "sdb2", "dm-0", "dm-1", "dm-2"}

    dm1 = blockers["dm-1"]
    assert dm1.mounted is True
    assert {m.mount_point for m in dm1.mounts} == {
        "/backup/data",
        "/mnt/backup-data",
        "/backup/archive dir",
    }
    assert all(m.major_minor == "253:1" for m in dm1.mounts)
    assert any(p == "/backup/data" for p in dm1.associated_paths)
    assert dm1.mapper_path == "/dev/mapper/vg_backup-lv_data"
    # by-path 分区链接已被收集为关联路径
    sdb1_paths = blockers["sdb1"].associated_paths
    assert any(p.endswith(f"by-path/{SLOT}-part1") for p in sdb1_paths)

    dm2 = blockers["dm-2"]
    assert "active_mapping_unmounted" in dm2.blocking_reasons
    assert dm2.mounted is False
    assert dm2.swaps and dm2.swaps[0].filename == "/dev/mapper/backup_secret_crypt"

    dm0 = blockers["dm-0"]
    assert "active_mapping_unmounted" in dm0.blocking_reasons
    assert "claimed_by_holder" in dm0.blocking_reasons

    assert resp.summary["mount_points"] == 3
    assert resp.summary["unmounted_mappings"] == 2
    assert resp.summary["blocking_items"] == 5
    assert "阻塞项" in resp.message_zh


def test_collect_unknown_slot_raises(view):
    from app.errors import SlotNotFoundError

    with pytest.raises(SlotNotFoundError):
        collect_verification(view, VerifyRequest(slot="no-such-slot", pid=PID))


def test_collect_dead_pid_raises(view):
    from app.errors import ProcessMountInfoUnavailable

    with pytest.raises(ProcessMountInfoUnavailable):
        collect_verification(view, VerifyRequest(slot=SLOT, pid=999999))


# --------------------------------------------------------------- 真实环境冒烟
REAL_SDA = Path("/sys/class/block/sda")
REAL_MOUNTINFO = Path("/proc/1/mountinfo")
real_smoke = pytest.mark.skipif(
    not (REAL_SDA.exists() and REAL_MOUNTINFO.exists()),
    reason="当前环境没有真实 /sys/class/block/sda 或 /proc/1/mountinfo",
)


@real_smoke
def test_real_host_sysfs_proc_smoke(tmp_path):
    """在本开发沙箱里用真实 /sys + /proc 跑一次（by-path 链接放在临时目录）。"""
    from app.sysfs import SystemView

    by_path = tmp_path / "dev" / "disk" / "by-path"
    by_path.mkdir(parents=True)
    (by_path / "smoke-pci-ata-1").symlink_to("../../sda")

    view = SystemView("/sys", "/proc", str(tmp_path / "dev" / "disk"))
    resolution = view.resolve_slot("smoke-pci-ata-1")
    assert resolution.block_name == "sda"
    assert resolution.sysfs_visible is True

    resp = collect_verification(view, VerifyRequest(slot="smoke-pci-ata-1", pid=1))
    assert resp.slot_resolution["block_name"] == "sda"
    assert resp.fingerprint_before.diskseq is not None
    names = {n.name for n in resp.topology}
    assert "sda" in names

    # 若真实 mountinfo 里存在 8:1（sda1）挂载，关联必须成立
    import re

    text = REAL_MOUNTINFO.read_text(encoding="utf-8", errors="replace")
    has_8_1 = any(line.split()[2] == "8:1" for line in text.splitlines() if len(line.split()) > 2)
    if has_8_1 and "sda1" in names:
        sda1 = next(n for n in resp.topology if n.name == "sda1")
        assert sda1.mounted
        assert sda1.mounts, "8:1 在 mountinfo 中出现，sda1 应关联到挂载点"
