#!/usr/bin/env python3
"""可调用样例：多层映射 + 换盘交错（端到端真实 HTTP）。

本脚本会：
  1. 用 fixture_builder 生成一棵多层映射合成环境（sdb → sdb1 → dm-0 → dm-1
     三个挂载点；sdb2 → dm-2 未挂载映射且占 swap）；
  2. 在本机拉起一个 uvicorn API 子进程（根目录指向夹具）；
  3. 按值班员操作顺序调用 /api/v1/slots、/api/v1/verify、/api/v1/recheck；
  4. 在两次复核之间模拟“换盘”：同一 by-path 槽位改写为新盘 sdc/diskseq=301；
  5. 验证复核接口重新取数并报告 disk_replaced、提示重新选盘；
  6. 重新 verify 建立新基线后再复核；
  7. 用注入 diskseq 翻转的视图直接调用核对器，演示采集前后漂移 → 待重查。

用法：
    python examples/run_demo.py                 # 自动拉起临时 API
    DEMO_PORT=8099 python examples/run_demo.py
    DEMO_ROOT=/tmp/dg-demo python examples/run_demo.py

退出码 0 表示所有断言通过；完整响应 JSON 保存在 $DEMO_ROOT/*.json。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(HERE))

from fixture_builder import (  # noqa: E402
    NS_MNT_LINK,
    PID,
    SLOT,
    build_fixture,
    replace_disk,
)

PORT = int(os.environ.get("DEMO_PORT", "8099"))
ROOT = Path(os.environ.get("DEMO_ROOT", str(Path(tempfile.gettempdir()) / "disk-guard-demo")))


class Checker:
    def __init__(self) -> None:
        self.total = 0
        self.failures: list[str] = []

    def expect(self, condition: bool, label: str, detail: str = "") -> None:
        self.total += 1
        if condition:
            print(f"  \033[32m[PASS]\033[0m {label}")
        else:
            print(f"  \033[31m[FAIL]\033[0m {label}" + (f" :: {detail}" if detail else ""))
            self.failures.append(label)


def http(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def save_json(name: str, payload: dict) -> Path:
    path = ROOT / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def brief_response(data: dict) -> str:
    fp_b = data.get("fingerprint_before") or {}
    fp_a = data.get("fingerprint_after") or {}
    lines = [
        f"  verdict={data.get('verdict')} conclusion={data.get('conclusion')} "
        f"recheck_required={data.get('recheck_required')}",
        f"  slot={data.get('slot')} -> {data.get('slot_resolution', {}).get('block_name')} "
        f"{data.get('slot_resolution', {}).get('major_minor')} "
        f"diskseq(before/after)={fp_b.get('diskseq')}/{fp_a.get('diskseq')} "
        f"mnt={data.get('namespace', {}).get('mnt_link')}",
        f"  summary={json.dumps(data.get('summary', {}), ensure_ascii=False)}",
        f"  message={data.get('message_zh')}",
    ]
    review = data.get("review")
    if review:
        lines.append(
            f"  review: disk_replaced={review.get('disk_replaced')} "
            f"slot_changed={review.get('slot_mapping_changed')} "
            f"ns_changed={review.get('namespace_changed')} "
            f"added={review.get('added_node_ids')} removed={review.get('removed_node_ids')} "
            f"mount_diff={review.get('mount_point_diff')}"
        )
        if review.get("prompt_zh"):
            lines.append(f"  prompt={review.get('prompt_zh')}")
    return "\n".join(lines)


def start_api(paths) -> subprocess.Popen:
    log_path = ROOT / "server.log"
    log_fh = open(log_path, "w", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "SYSFS_ROOT": str(paths.sys_root),
            "PROC_ROOT": str(paths.proc_root),
            "DEV_DISK_ROOT": str(paths.dev_disk_root),
            "STATE_DIR": str(paths.state_dir),
            "DEFAULT_TARGET_PID": str(PID),
            "PYTHONPATH": str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 40
    while time.time() < deadline:
        if proc.poll() is not None:
            log_fh.close()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise RuntimeError(f"API 子进程提前退出（rc={proc.returncode}），日志末尾:\n{tail}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=1) as resp:
                if resp.status == 200:
                    return proc
        except OSError:
            time.sleep(0.3)
    proc.kill()
    raise RuntimeError("API 子进程在 40s 内未就绪，见 " + str(log_path))


def stop_api(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

    ROOT.mkdir(parents=True, exist_ok=True)
    print("=" * 78)
    print("disk-guard 可调用样例：多层映射 + 换盘交错")
    print(f"工作目录(夹具/状态/产物): {ROOT}")
    print(f"盘槽: {SLOT} | 目标进程 PID: {PID} | 命名空间: {NS_MNT_LINK}")
    print("=" * 78)

    checks = Checker()
    paths = build_fixture(ROOT, "multilayer")
    print(f"\n[夹具] 场景 A（多层映射）已生成: {paths.root}")
    print("       sdb(8:16,seq101) -> sdb1 -> dm-0(crypt) -> dm-1(LVM, 3 挂载点)")
    print("       sdb(8:16) -> sdb2 -> dm-2(crypt, 未挂载 + swap)")

    proc = start_api(paths)
    print(f"[API] uvicorn 子进程已启动: http://127.0.0.1:{PORT} （日志 {ROOT/'server.log'}）")

    try:
        # ------------------------------------------------------------ 0 健康/槽位
        print("\n── 阶段 0：健康检查与盘槽列表 ──────────────────────────────")
        status, health = http("GET", "/healthz")
        print(json.dumps(health, ensure_ascii=False, indent=2))
        checks.expect(status == 200 and health.get("status") == "ok", "GET /healthz 200")

        status, slots = http("GET", "/api/v1/slots")
        print(json.dumps(slots, ensure_ascii=False, indent=2))
        all_slots = slots.get("slots") or []
        slot0 = next((s for s in all_slots if s.get("slot") == SLOT), {})
        checks.expect(status == 200 and slots.get("count") == 3,
                      "GET /api/v1/slots 返回整盘槽 + 2 个分区槽共 3 个 by-path 条目",
                      f"count={slots.get('count')}")
        checks.expect(slot0.get("entry_type") == "disk" and slot0.get("slot") == SLOT,
                      "选中的是整盘槽位（非 -partN 分区链接）", str(slot0))
        checks.expect(slot0.get("block_name") == "sdb" and slot0.get("diskseq") == 101,
                      "槽位解析到 sdb / diskseq=101", str(slot0))

        # ------------------------------------------------------------ 1 首次核对 A
        print("\n── 阶段 1：首次核对（多层映射 A）POST /api/v1/verify ──────")
        status, verify_a = http("POST", "/api/v1/verify", {"slot": SLOT, "pid": PID})
        save_json("verify_a.json", verify_a)
        print(brief_response(verify_a))
        checks.expect(status == 200, "verify A 返回 200", json.dumps(verify_a)[:500])
        checks.expect(verify_a.get("verdict") == "blocked", "A 场景结论为 blocked")
        checks.expect(verify_a.get("conclusion") == "stable" and not verify_a.get("recheck_required"),
                      "静态夹具采集前后指纹一致，结论 stable")
        names = {n["name"] for n in verify_a.get("topology", [])}
        checks.expect(names == {"sdb", "sdb1", "sdb2", "dm-0", "dm-1", "dm-2"},
                      "拓扑包含整盘/两分区/三层映射共 6 个节点", str(sorted(names)))
        blocker_names = {b["name"] for b in verify_a.get("blockers", [])}
        checks.expect(blocker_names == {"sdb1", "sdb2", "dm-0", "dm-1", "dm-2"},
                      "阻塞项为两个分区与三个映射层（裸整盘不算阻塞）", str(sorted(blocker_names)))

        by_name = {b["name"]: b for b in verify_a.get("blockers", [])}
        dm1 = by_name.get("dm-1", {})
        dm1_points = {m["mount_point"] for m in dm1.get("mounts", [])}
        checks.expect(dm1.get("mounted") and dm1_points == {
            "/backup/data", "/mnt/backup-data", "/backup/archive dir"},
            "dm-1 关联到 3 个挂载点（含 \\040 转义还原）", str(sorted(dm1_points)))

        dm2 = by_name.get("dm-2", {})
        checks.expect("active_mapping_unmounted" in dm2.get("blocking_reasons", []),
                      "dm-2 未挂载映射被计为阻塞", str(dm2.get("blocking_reasons")))
        checks.expect(any(s.get("filename") == "/dev/mapper/backup_secret_crypt"
                          for s in dm2.get("swaps", [])),
                      "dm-2 同时匹配 /proc/swaps 占用")

        dm0 = by_name.get("dm-0", {})
        checks.expect({"active_mapping_unmounted", "claimed_by_holder"} <= set(dm0.get("blocking_reasons", [])),
                      "dm-0 既是未挂载映射又被上层 dm-1 持有（多层）", str(dm0.get("blocking_reasons")))

        summary = verify_a.get("summary", {})
        checks.expect(summary.get("mount_points") == 3, "挂载点总数=3", str(summary))
        checks.expect(summary.get("unmounted_mappings") == 2, "未挂载映射数=2（dm-0、dm-2）", str(summary))

        # ------------------------------------------------------------ 2 原样复核
        print("\n── 阶段 2：凭上次结果复核（环境未变）POST /api/v1/recheck ─")
        status, recheck_same = http("POST", "/api/v1/recheck", {"slot": SLOT, "pid": PID})
        save_json("recheck_same.json", recheck_same)
        print(brief_response(recheck_same))
        review_same = recheck_same.get("review") or {}
        checks.expect(status == 200, "recheck（未换盘）返回 200")
        checks.expect(review_same.get("disk_replaced") is False, "对照基线：未判定换盘")
        checks.expect(review_same.get("recheck_required") is False, "身份信号无变化，无需待重查")
        checks.expect("一致" in (review_same.get("prompt_zh") or ""), "复核提示与基线一致",
                      review_same.get("prompt_zh", ""))

        # ------------------------------------------------------------ 3 换盘交错
        print("\n── 阶段 3：换盘交错 —— 同一 by-path 槽位写入新盘场景 B ─────")
        paths_b = replace_disk(ROOT)
        print(f"[换盘] 夹具已切换为场景 B: {paths_b.root}")
        print("       同槽位 -> sdc(8:32, diskseq=301) -> sdc1 -> dm-9(new_backup_crypt) -> /backup/new")
        status, slots_b = http("GET", "/api/v1/slots")
        slot_b = next((s for s in (slots_b.get("slots") or []) if s.get("slot") == SLOT), {})
        print(f"[换盘后槽位] {json.dumps(slot_b, ensure_ascii=False)}")
        checks.expect(slot_b.get("block_name") == "sdc" and slot_b.get("diskseq") == 301,
                      "槽位现在解析到新盘 sdc / diskseq=301", str(slot_b))

        # ------------------------------------------------------------ 4 换盘后复核
        print("\n── 阶段 4：换盘后凭上次结果复核 POST /api/v1/recheck ──────")
        status, recheck_swapped = http("POST", "/api/v1/recheck", {"slot": SLOT, "pid": PID})
        save_json("recheck_swapped.json", recheck_swapped)
        print(brief_response(recheck_swapped))
        review_swapped = recheck_swapped.get("review") or {}
        checks.expect(status == 200, "换盘后 recheck 仍返回 200（带回新鲜数据）")
        checks.expect(review_swapped.get("disk_replaced") is True,
                      "复核判定盘已更换（sdb/101 -> sdc/301）", json.dumps(review_swapped, ensure_ascii=False))
        checks.expect("重新选盘" in (review_swapped.get("prompt_zh") or ""),
                      "提示重新选择盘槽/重新选盘", review_swapped.get("prompt_zh", ""))
        checks.expect(recheck_swapped.get("recheck_required") is True
                      and recheck_swapped.get("conclusion") == "needs_recheck",
                      "换盘后本次结论标记待重查")
        checks.expect(recheck_swapped.get("slot_resolution", {}).get("block_name") == "sdc",
                      "回包正文是重新取到的新盘数据（sdc），而非旧基线回放")
        blocker_names_b = {b["name"] for b in recheck_swapped.get("blockers", [])}
        checks.expect("dm-9" in blocker_names_b, "新盘链路阻塞项含 dm-9", str(sorted(blocker_names_b)))
        dm9 = next((b for b in recheck_swapped.get("blockers", []) if b["name"] == "dm-9"), {})
        dm9_points = {m["mount_point"] for m in dm9.get("mounts", [])}
        checks.expect(dm9_points == {"/backup/new"}, "dm-9 挂载点 /backup/new", str(dm9_points))
        checks.expect(any("重新选盘" in w for w in recheck_swapped.get("warnings", [])),
                      "warnings 中包含重新选盘提示")

        # ------------------------------------------------------------ 5 重新选盘/新基线
        print("\n── 阶段 5：按提示重新选盘并重新核对 POST /api/v1/verify ────")
        status, verify_b = http("POST", "/api/v1/verify", {"slot": SLOT, "pid": PID})
        save_json("verify_b_new_baseline.json", verify_b)
        print(brief_response(verify_b))
        checks.expect(status == 200 and verify_b.get("review") is None,
                      "重新 verify 建立新基线（无 review 段）")
        checks.expect(verify_b.get("slot_resolution", {}).get("block_name") == "sdc"
                      and verify_b.get("fingerprint_after", {}).get("diskseq") == 301,
                      "新基线记录 sdc/diskseq=301")
        checks.expect({b["name"] for b in verify_b.get("blockers", [])} == {"sdc1", "dm-9"},
                      "新盘阻塞项为 sdc1 与 dm-9")

        print("\n── 阶段 6：对新基线再次复核（应判定一致）POST /api/v1/recheck")
        status, recheck_b = http("POST", "/api/v1/recheck", {"slot": SLOT, "pid": PID})
        save_json("recheck_b_same.json", recheck_b)
        review_b = recheck_b.get("review") or {}
        print(brief_response(recheck_b))
        checks.expect(review_b.get("disk_replaced") is False and not review_b.get("recheck_required"),
                      "新基线下复核一致，不再提示换盘")

        # ------------------------------------------------------------ 7 采集前后漂移
        print("\n── 阶段 7：采集前后信号漂移演示（注入 diskseq 翻转，进程内调用核对器）")
        from app.collector import collect_verification
        from app.models import VerifyRequest
        from app.sysfs import SystemView

        class FlipDiskSeqView(SystemView):
            """首次读 root diskseq 返回 301（采集前），之后一律返回 999（采集后）。"""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._calls = 0

            def diskseq(self, name: str):  # type: ignore[override]
                if name == "sdc":
                    self._calls += 1
                    return 301 if self._calls == 1 else 999
                return super().diskseq(name)

        drift_view = FlipDiskSeqView(
            sysfs_root=str(paths_b.sys_root),
            proc_root=str(paths_b.proc_root),
            dev_disk_root=str(paths_b.dev_disk_root),
        )
        drift_resp = collect_verification(drift_view, VerifyRequest(slot=SLOT, pid=PID))
        save_json("drift_diskseq.json", drift_resp.model_dump(mode="json"))
        print(f"  conclusion={drift_resp.conclusion} recheck_required={drift_resp.recheck_required}")
        print(f"  drift reasons: {drift_resp.drift.reasons_zh}")
        checks.expect(drift_resp.recheck_required and drift_resp.conclusion == "needs_recheck",
                      "采集前后 diskseq 变化 → 结论标待重查")
        checks.expect(any(f.name == "diskseq" and f.changed for f in drift_resp.drift.fields),
                      "drift.fields 中 diskseq 字段标记 changed")
        checks.expect("diskseq" in drift_resp.message_zh, "中文结论包含 diskseq 变化说明")

    finally:
        stop_api(proc)
        print(f"\n[清理] API 子进程已停止；完整响应与日志位于 {ROOT}")

    # ------------------------------------------------------------ 汇总
    print("\n" + "=" * 78)
    print(f"样例断言：{checks.total - len(checks.failures)}/{checks.total} 通过")
    if checks.failures:
        print("失败项：")
        for label in checks.failures:
            print(f"  - {label}")
        print("=" * 78)
        return 1
    print("全部通过：多层映射挂载关联、未挂载映射阻塞、换盘交错复核与待重查均符合预期。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
