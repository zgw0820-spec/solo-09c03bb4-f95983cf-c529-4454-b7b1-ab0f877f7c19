#!/usr/bin/env python3
"""可调用样例：归档发布 API —— 正常发布与传输中换挂（端到端真实 HTTP）。

本脚本会：
  1. 用 publish_fixture 生成合成环境（盘槽 -> sdd/sdd1，mountinfo 把 sdd1
     挂在合成树内的 backups/bay 目录）；
  2. 在本机拉起一个 uvicorn API 子进程（根目录指向夹具，关闭 st_dev 强制，
     因为合成目录无法伪造真实设备号；身份复核逻辑仍然完整生效）；
  3. 演示 GET targets / POST preflight 接单预检；
  4. 正常发布一个文件（先放旧备份，验证替换后内容与校验和）；
  5. 大文件流式发布，并在传输过程中从另一个线程改写 mountinfo 模拟
     “值班员趁旧盘在线换挂目录”（同设备号重挂），验证发布被退回、
     暂存被清理、旧备份照常可读；
  6. 再演示目录被改挂到别的设备号时同样被退回。

用法：
    python examples/run_publish_demo.py
    DEMO_PORT=8098 DEMO_ROOT=/tmp/dg-publish-demo python examples/run_publish_demo.py

退出码 0 表示所有断言通过。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(HERE))

from publish_fixture import (  # noqa: E402
    PUBLISH_PID,
    PUBLISH_SLOT,
    build_publish_fixture,
    remount_other_device,
    remount_same_device,
)

PORT = int(os.environ.get("DEMO_PORT", "8098"))
ROOT = Path(
    os.environ.get("DEMO_ROOT", str(Path(tempfile.gettempdir()) / "disk-guard-publish-demo"))
)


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


def http_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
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


def http_put_stream(
    path: str,
    payload: bytes,
    headers: dict[str, str],
    *,
    mutate_after_bytes: int = 0,
    mutate_fn=None,
    fx=None,
) -> tuple[int, dict]:
    """手工构造 PUT 请求，可在发送到指定字节数后从后台线程触发换挂。"""
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    conn.putrequest("PUT", path, skip_host=False, skip_accept_encoding=True)
    for key, value in headers.items():
        conn.putheader(key, value)
    conn.putheader("Content-Length", str(len(payload)))
    conn.endheaders()

    mutated = threading.Event()

    def mutate_when_due(sent: list[int]) -> None:
        while sent[0] < mutate_after_bytes and not mutated.is_set():
            time.sleep(0.005)
        if not mutated.is_set() and mutate_fn is not None:
            mutate_fn(fx)
            mutated.set()

    sent = [0]
    worker = None
    if mutate_fn is not None and mutate_after_bytes:
        worker = threading.Thread(target=mutate_when_due, args=(sent,), daemon=True)
        worker.start()

    chunk = 64 * 1024
    try:
        for offset in range(0, len(payload), chunk):
            conn.send(payload[offset:offset + chunk])
            sent[0] = min(offset + chunk, len(payload))
        if worker is not None:
            worker.join(timeout=5)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
        return 0, {"transport_error": str(exc)}
    finally:
        conn.close()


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
            "ARCHIVE_ROOTS": str(paths.archive_root),
            "DEFAULT_TARGET_PID": str(PUBLISH_PID),
            # 合成目录无法伪造 st_dev，关闭落盘设备号强制；盘/挂载身份复核不受影响
            "PUBLISH_ENFORCE_STAGING_DEV": "false",
            # 小块+短复核间隔，让 2 MiB 的演示载荷也能触发传输中周期复核
            "PUBLISH_CHUNK_SIZE": "65536",
            "PUBLISH_RECHECK_INTERVAL_BYTES": "262144",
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
    print("disk-guard 归档发布样例：正常发布 + 传输中换挂")
    print(f"工作目录(夹具/状态/产物): {ROOT}")
    print(f"盘槽: {PUBLISH_SLOT} | 目标进程 PID: {PUBLISH_PID}")
    print("=" * 78)

    checks = Checker()
    fx = build_publish_fixture(ROOT)
    bay = str(fx.bay_dir)
    print(f"\n[夹具] 已生成: {fx.root}")
    print(f"       槽位 {PUBLISH_SLOT} -> sdd(8:48,seq401) -> sdd1(8:49) 挂载于 {bay}")

    proc = start_api(fx)
    print(f"[API] uvicorn 子进程已启动: http://127.0.0.1:{PORT} （日志 {ROOT/'server.log'}）")

    try:
        # ------------------------------------------------ 0 健康/目标/预检
        print("\n── 阶段 0：目标挂载点与接单预检 ────────────────────────────")
        status, health = http_json("GET", "/healthz")
        checks.expect(status == 200 and health["status"] == "ok", "GET /healthz 200")

        status, targets = http_json(
            "GET",
            f"/api/v1/publish/targets?slot={PUBLISH_SLOT}&pid={PUBLISH_PID}",
        )
        print(json.dumps(targets, ensure_ascii=False, indent=2))
        checks.expect(status == 200 and targets["count"] == 1,
                      "targets 只列出本盘槽设备 8:49 的挂载点", json.dumps(targets)[:300])
        checks.expect(targets["targets"][0]["mount_point"] == bay,
                      "候选目标为 bay 挂载点")

        status, pre = http_json(
            "POST",
            "/api/v1/publish/preflight",
            {"slot": PUBLISH_SLOT, "pid": PUBLISH_PID, "target_dir": bay, "filename": "demo.tar"},
        )
        checks.expect(status == 200 and pre["admitted"] is True,
                      "preflight 接单确认通过", json.dumps(pre)[:300])
        checks.expect({d["major_minor"] for d in pre["allowed_devices"]} == {"8:48", "8:49", "8:50"},
                      "允许设备集合 = 整盘 8:48 + 直接分区 8:49/8:50")

        # 预检拒绝非本盘挂载点
        status, bad = http_json(
            "POST",
            "/api/v1/publish/preflight",
            {"slot": PUBLISH_SLOT, "pid": PUBLISH_PID, "target_dir": str(fx.other_dir)},
        )
        checks.expect(status == 409 and bad["error"]["code"] == "mount_changed",
                      "非本盘设备号的挂载点预检被退回", json.dumps(bad)[:200])

        # ------------------------------------------------ 1 正常发布（替换旧备份）
        print("\n── 阶段 1：正常发布（旧备份存在，原子替换）─────────────────")
        final_path = fx.bay_dir / "demo.tar"
        final_path.write_bytes(b"PREVIOUS-BACKUP")
        payload = (b"disk-guard-publish-demo|" * 5000) + b"TAIL"
        digest = hashlib.sha256(payload).hexdigest()

        status, resp = http_put_stream(
            "/api/v1/publish",
            payload,
            {
                "X-Slot": PUBLISH_SLOT,
                "X-Target-Dir": bay,
                "X-Filename": "demo.tar",
                "X-Target-Pid": str(PUBLISH_PID),
                "X-Content-SHA256": digest,
                "Content-Type": "application/octet-stream",
            },
        )
        result = resp.get("result", {})
        print(json.dumps(resp, ensure_ascii=False, indent=2)[:1200])
        checks.expect(status == 200 and result.get("status") == "published",
                      "PUT 发布成功 200", json.dumps(resp)[:300])
        checks.expect(result.get("replaced_existing") is True, "替换了同名旧备份")
        checks.expect(final_path.read_bytes() == payload,
                      "正式文件内容与上传流一致")
        checks.expect(hashlib.sha256(final_path.read_bytes()).hexdigest() == digest,
                      "落盘文件 SHA-256 与声明一致")
        staging_left = list((fx.bay_dir / ".disk-guard-staging").glob("*.part")) \
            if (fx.bay_dir / ".disk-guard-staging").exists() else []
        checks.expect(not staging_left, "发布后暂存 .part 已清理")

        # ------------------------------------------------ 2 传输中同设备号重挂
        print("\n── 阶段 2：传输中换挂（同设备号 8:49 重挂，mount_id/root/fstype 变化）")
        victim = fx.bay_dir / "swap-same-dev.tar"
        victim.write_bytes(b"OLD-BACKUP-KEEP-ME")
        big = os.urandom(2 * 1024 * 1024)  # 2 MiB，足够跨过 256 KiB 复核间隔
        print("       发送到约 512 KiB 时，后台线程把 bay 的 mountinfo 改写为同设备号重挂…")
        status, resp2 = http_put_stream(
            "/api/v1/publish",
            big,
            {
                "X-Slot": PUBLISH_SLOT,
                "X-Target-Dir": bay,
                "X-Filename": "swap-same-dev.tar",
                "X-Target-Pid": str(PUBLISH_PID),
                "Content-Type": "application/octet-stream",
            },
            mutate_after_bytes=512 * 1024,
            mutate_fn=lambda f: remount_same_device(f),
            fx=fx,
        )
        print(json.dumps(resp2, ensure_ascii=False, indent=2)[:1400])
        checks.expect(status == 409 and resp2.get("error", {}).get("code") == "mount_changed",
                      "同设备号重挂也被退回 409 mount_changed", json.dumps(resp2)[:300])
        changes = resp2.get("error", {}).get("details", {}).get("changes", {})
        checks.expect(any(k.startswith("mount.") for k in changes),
                      "退回原因包含挂载身份变化（mount_id/root/fstype 等）", str(sorted(changes)))
        checks.expect(victim.read_bytes() == b"OLD-BACKUP-KEEP-ME",
                      "旧备份原样保留、照常可读")
        left = list((fx.bay_dir / ".disk-guard-staging").glob("*.part"))
        checks.expect(not left, "本次暂存 .part 已清理")

        # 恢复夹具，再演示异设备抢占
        build_publish_fixture(ROOT)

        # ------------------------------------------------ 3 传输中改挂别的设备
        print("\n── 阶段 3：传输中目录被改挂到别的设备号（8:49 -> 8:81）──────")
        victim2 = fx.bay_dir / "swap-other-dev.tar"
        victim2.write_bytes(b"OLD-BACKUP-KEEP-ME-TOO")
        print("       发送到约 512 KiB 时，后台线程把 bay 改挂为新盘 sdf1(8:81)…")
        status, resp3 = http_put_stream(
            "/api/v1/publish",
            big,
            {
                "X-Slot": PUBLISH_SLOT,
                "X-Target-Dir": bay,
                "X-Filename": "swap-other-dev.tar",
                "X-Target-Pid": str(PUBLISH_PID),
                "Content-Type": "application/octet-stream",
            },
            mutate_after_bytes=512 * 1024,
            mutate_fn=lambda f: remount_other_device(f),
            fx=fx,
        )
        print(json.dumps(resp3, ensure_ascii=False, indent=2)[:1400])
        checks.expect(status == 409 and resp3.get("error", {}).get("code") == "mount_changed",
                      "异设备抢占挂载被退回 409", json.dumps(resp3)[:300])
        checks.expect(victim2.read_bytes() == b"OLD-BACKUP-KEEP-ME-TOO",
                      "旧备份仍原样保留")
        checks.expect(not list((fx.bay_dir / ".disk-guard-staging").glob("*.part")),
                      "暂存目录无遗留 .part")

    finally:
        stop_api(proc)
        print(f"\n[清理] API 子进程已停止；产物与日志位于 {ROOT}")

    print("\n" + "=" * 78)
    print(f"样例断言：{checks.total - len(checks.failures)}/{checks.total} 通过")
    if checks.failures:
        print("失败项：")
        for label in checks.failures:
            print(f"  - {label}")
        print("=" * 78)
        return 1
    print("全部通过：接单确认、流式原子发布、传输中同设备号/异设备换挂退回均符合预期。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
