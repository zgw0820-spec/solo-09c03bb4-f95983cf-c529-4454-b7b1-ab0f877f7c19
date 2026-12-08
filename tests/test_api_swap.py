"""FastAPI 路由、错误码与“换盘交错 + 凭上次复核”端到端测试。"""
from fixture_builder import SLOT, replace_disk


def test_health_and_slots(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["roots"]["by_path"].endswith("by-path")

    r = client.get("/api/v1/slots")
    assert r.status_code == 200
    data = r.json()
    assert data["available"] is True
    # 夹具 A 在 by-path 下有整盘槽 + 两个分区槽链接
    assert data["count"] == 3
    disk_slots = [s for s in data["slots"] if s["entry_type"] == "disk"]
    assert len(disk_slots) == 1
    slot = disk_slots[0]
    assert slot["slot"] == SLOT
    assert slot["block_name"] == "sdb"
    assert slot["diskseq"] == 101
    assert "BACKUP-BAY" in slot["model"]


def test_target_mounts_endpoint(client, pid):
    r = client.get(f"/api/v1/targets/{pid}/mounts")
    assert r.status_code == 200
    data = r.json()
    # 夹具 A mountinfo 共 5 条有效记录（2 条无关噪声 + 3 条 dm-1 挂载）
    assert data["mount_count"] == 5
    assert data["namespace"]["mnt_link"] == "mnt:[4026539999]"


def test_verify_a(client, slot, pid):
    r = client.post("/api/v1/verify", json={"slot": slot, "pid": pid})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["verdict"] == "blocked"
    assert data["conclusion"] == "stable"
    assert data["summary"]["mount_points"] == 3
    blocker_names = {b["name"] for b in data["blockers"]}
    assert blocker_names == {"sdb1", "sdb2", "dm-0", "dm-1", "dm-2"}

    # 上次结果已保存
    r = client.get("/api/v1/last")
    assert r.status_code == 200
    index = r.json()["records"]
    assert any(rec["slot"] == slot for rec in index)

    r = client.get("/api/v1/last", params={"slot": slot})
    assert r.status_code == 200
    assert r.json()["slot"] == slot


def test_invalid_slot_rejected(client):
    r = client.post("/api/v1/verify", json={"slot": "../etc/passwd", "pid": 1})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


def test_unknown_slot_404(client):
    r = client.post("/api/v1/verify", json={"slot": "does-not-exist", "pid": 1})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "slot_not_found"
    assert "available_slots" in r.json()["error"]["details"]


def test_dead_pid_404(client, slot):
    r = client.post("/api/v1/verify", json={"slot": slot, "pid": 999999})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "mountinfo_unavailable"


def test_recheck_without_last_409(client, slot):
    r = client.post("/api/v1/recheck", json={"slot": slot})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_last_result"


def test_swap_interleave_recheck_flow(client, fixture_paths, slot, pid):
    # 1) 首次核对场景 A，建立基线
    r = client.post("/api/v1/verify", json={"slot": slot, "pid": pid})
    assert r.status_code == 200
    assert r.json()["slot_resolution"]["block_name"] == "sdb"

    # 2) 未换盘复核：一致
    r = client.post("/api/v1/recheck", json={"slot": slot, "pid": pid})
    assert r.status_code == 200
    same = r.json()
    assert same["review"]["disk_replaced"] is False
    assert same["review"]["recheck_required"] is False

    # 3) 换盘交错：同一槽位改写为场景 B（state 目录不动）
    paths_b = replace_disk(fixture_paths.root)
    assert paths_b.sys_root == fixture_paths.sys_root

    # 4) 复核必须重新取数：判定换盘并提示重新选盘，正文是新盘数据
    r = client.post("/api/v1/recheck", json={"slot": slot, "pid": pid})
    assert r.status_code == 200, r.text
    swapped = r.json()
    review = swapped["review"]
    assert review["disk_replaced"] is True
    assert review["recheck_required"] is True
    assert "重新选盘" in review["prompt_zh"]
    assert swapped["conclusion"] == "needs_recheck"
    assert swapped["recheck_required"] is True
    assert swapped["slot_resolution"]["block_name"] == "sdc"
    assert swapped["fingerprint_after"]["diskseq"] == 301
    assert review["added_node_ids"] == ["sdc", "sdc1", "dm-9"] or set(review["added_node_ids"]) == {
        "sdc", "sdc1", "dm-9"
    }
    assert set(review["removed_node_ids"]) == {"sdb", "sdb1", "sdb2", "dm-0", "dm-1", "dm-2"}
    dm9 = next(b for b in swapped["blockers"] if b["name"] == "dm-9")
    assert {m["mount_point"] for m in dm9["mounts"]} == {"/backup/new"}

    # 5) 按提示重新选盘（同槽位重新 verify），建立新基线
    r = client.post("/api/v1/verify", json={"slot": slot, "pid": pid})
    assert r.status_code == 200
    new_baseline = r.json()
    assert new_baseline["review"] is None
    assert new_baseline["slot_resolution"]["block_name"] == "sdc"
    assert {b["name"] for b in new_baseline["blockers"]} == {"sdc1", "dm-9"}

    # 6) 再复核：与新基线一致
    r = client.post("/api/v1/recheck", json={"slot": slot, "pid": pid})
    assert r.status_code == 200
    again = r.json()
    assert again["review"]["disk_replaced"] is False
    assert again["review"]["recheck_required"] is False


def test_recheck_uses_latest_record_when_slot_omitted(client, fixture_paths, pid):
    client.post("/api/v1/verify", json={"slot": SLOT, "pid": pid})
    r = client.post("/api/v1/recheck", json={})
    assert r.status_code == 200
    assert r.json()["slot"] == SLOT
