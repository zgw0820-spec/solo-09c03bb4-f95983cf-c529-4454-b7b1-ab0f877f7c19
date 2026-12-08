"""采集前后漂移检测与跨结果身份对照测试。"""
from dataclasses import replace

from app.collector import collect_verification
from app.fingerprint import Fingerprint, compare_fingerprints
from app.models import VerifyRequest
from app.sysfs import SystemView
from fixture_builder import PID, SLOT, build_fixture


def _fp(**overrides):
    base = dict(
        captured_at="2026-12-07T00:00:00+08:00",
        mnt_pid=PID,
        slot=SLOT,
        link_target="../../sdb",
        resolved_path="/fx/dev/sdb",
        resolved_block="sdb",
        major_minor="8:16",
        diskseq=101,
        slot_map_digest="aaa",
        mnt_ns_link="mnt:[4026539999]",
        mnt_ns_inode=None,
    )
    base.update(overrides)
    return Fingerprint(**base)


def test_compare_no_drift():
    report = compare_fingerprints(_fp(), _fp(captured_at="2026-12-07T00:00:01+08:00"))
    assert report.recheck_required is False
    assert report.reasons_zh == []
    assert all(f.changed is False for f in report.fields)


def test_compare_diskseq_drift():
    report = compare_fingerprints(_fp(diskseq=101), _fp(diskseq=301))
    assert report.recheck_required is True
    names = {f.name: f for f in report.fields}
    assert names["diskseq"].changed is True
    assert any("diskseq" in reason for reason in report.reasons_zh)


def test_compare_slot_mapping_drift():
    before = _fp(link_target="../../sdb", resolved_block="sdb", major_minor="8:16")
    after = _fp(link_target="../../sdc", resolved_block="sdc", major_minor="8:32")
    report = compare_fingerprints(before, after)
    assert report.recheck_required is True
    assert {f.name for f in report.fields if f.changed} == {
        "selected_slot_mapping",
    }
    assert any("盘槽映射变化" in r for r in report.reasons_zh)


def test_compare_namespace_drift():
    report = compare_fingerprints(
        _fp(mnt_ns_link="mnt:[4026539999]"),
        _fp(mnt_ns_link="mnt:[4026540000]"),
    )
    assert report.recheck_required is True
    ns_field = next(f for f in report.fields if f.name == "mnt_namespace")
    assert ns_field.changed is True
    assert any("挂载命名空间身份变化" in r for r in report.reasons_zh)


def test_compare_slot_map_digest_drift_only():
    report = compare_fingerprints(_fp(slot_map_digest="aaa"), _fp(slot_map_digest="bbb"))
    assert report.recheck_required is True
    digest_field = next(f for f in report.fields if f.name == "by_path_map_digest")
    assert digest_field.changed is True


class FlipDiskSeqView(SystemView):
    """第一次读 sdc diskseq（采集前）=301，其后（拓扑与采集后）=999。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._calls = 0

    def diskseq(self, name: str):  # type: ignore[override]
        if name == "sdc":
            self._calls += 1
            return 301 if self._calls == 1 else 999
        return super().diskseq(name)


def test_collector_flags_mid_collection_diskseq_change(tmp_path):
    paths = build_fixture(tmp_path / "fx", "replaced")
    view = FlipDiskSeqView(paths.sys_root, paths.proc_root, paths.dev_disk_root)
    resp = collect_verification(view, VerifyRequest(slot=SLOT, pid=PID))
    assert resp.recheck_required is True
    assert resp.conclusion == "needs_recheck"
    changed = {f.name for f in resp.drift.fields if f.changed}
    assert "diskseq" in changed
    assert resp.fingerprint_before.diskseq == 301
    assert resp.fingerprint_after.diskseq == 999


class FlipNsView(SystemView):
    """采集前读到旧 mnt ns，采集后读到新 mnt ns（模拟进程重建命名空间）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._calls = 0

    def namespace_identity(self, pid: int):  # type: ignore[override]
        self._calls += 1
        identity = super().namespace_identity(pid)
        if identity is None:
            return None
        from app.sysfs import NamespaceIdentity

        link = "mnt:[4026539999]" if self._calls == 1 else "mnt:[4026540000]"
        return NamespaceIdentity(pid=pid, mnt_link=link, st_dev=None, st_ino=None)


def test_collector_flags_mid_collection_namespace_change(tmp_path):
    paths = build_fixture(tmp_path / "fx", "multilayer")
    view = FlipNsView(paths.sys_root, paths.proc_root, paths.dev_disk_root)
    resp = collect_verification(view, VerifyRequest(slot=SLOT, pid=PID))
    assert resp.recheck_required is True
    assert resp.drift.fields[-1].name == "mnt_namespace"
    ns_field = next(f for f in resp.drift.fields if f.name == "mnt_namespace")
    assert ns_field.changed is True
