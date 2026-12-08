# disk-guard —— 备份机退盘前占用核对 + 归档发布 API

值班员在备份机退盘前，需要找出**还占用该盘的挂载与设备映射**。本项目用 FastAPI
提供只读核对接口，并在同一服务内提供**归档发布接口**（大文件流式落盘、写入
限定在接单确认的挂载、发布前重查盘与挂载身份、原子替换旧备份）：

- 按 `/dev/disk/by-path/<槽位名>` 选盘槽（槽位与物理盘位/PCI 路径对应，比 `/dev/sdX` 稳定）；
- 从 **sysfs** 追查整盘 → 分区 → 多层 `holders`（dm-crypt / LVM / md / loop 等任意层数）；
- 从**指定进程**的 `/proc/<pid>/mountinfo` 按 `major:minor` 关联每一层的挂载点；
- 回包列出全部**阻塞项**与关联路径（sysfs、`/dev`、`/dev/mapper/<name>`、by-path、挂载点）；
  **未挂载的活动设备映射同样计为阻塞**，另附 `/proc/swaps` 交换占用；
- 每次采集前后比对 **diskseq、盘槽映射（所选槽位 + 整张 by-path 摘要）、目标挂载命名空间身份**，
  任一变化则本次结论标 `needs_recheck`（待重查）；
- `POST /api/v1/recheck` 凭上次结果复核时**始终重新取数**并与基线对照；若盘已更换
  （解析到的块设备/diskseq/链接目标变化），返回 `review.disk_replaced=true` 并提示
  **重新选盘**；
- **归档发布**：`PUT /api/v1/publish` 按流接收大文件（分块直写暂存，内存占用不随
  文件大小增长）；接单时用盘槽拓扑 + 服务 mountinfo 确认目标目录是所选整盘或其
  直接分区的挂载点；传输中周期复核、发布前权威复核盘与挂载身份（**设备号没变的
  重挂同样退回**）；新文件收齐后 `os.replace` 一次原子替换同名旧备份，传输期间旧
  备份照常可读；断线/写盘失败/复核不通过时清理本次暂存、保留旧备份；
- 提供 Docker Compose 编排，以及自带**多层映射 + 换盘交错**与**归档发布 + 传输中
  换挂**的可调用样例（合成 sysfs/proc 夹具 + 真实 HTTP 调用）。

> 核对接口只做核对与报告，不执行 `umount`、`dmsetup remove`、`losetup -d` 等变更操作；
> 归档发布接口的全部写入只发生在接单确认的挂载目录内的暂存文件与最终原子替换。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 核对 API | `app/main.py`（应用工厂 `create_app`，`uvicorn app.main:app`） |
| 按 `/dev/disk/by-path` 选盘槽 | `app/sysfs.py: SystemView.resolve_slot/list_slots`；槽名严格校验为单条目名，拒绝路径穿越；`GET /api/v1/slots` 列出槽位/分区链接、解析设备号、diskseq、型号 |
| sysfs 追查整盘、分区、多层 holders | `app/topology.py: trace_topology`：BFS 遍历整盘目录下带 `partition` 的子目录与每个节点的 `holders/`，递归到无新节点；同时记录 `slaves/`、`dm/name`、`dm/uuid`、UEVENT |
| 从指定进程 mountinfo 查每层挂载点 | `app/mountinfo.py`（解析 octal 转义、optional fields、`-` 分隔）；`app/collector.py` 以 `dev` 文件的 `major:minor` 与 mountinfo 第 3 字段关联（不依赖 source 字符串） |
| 列出阻塞项和关联路径 | `NodeView`（`app/models.py`）：`blockers`（过滤后的阻塞项）+ `topology`（全链路）+ `edges`；每项含 `associated_paths`、`mounts`、`swaps`、`blocking_reasons`、中文 `reason_texts` |
| 未挂载设备映射也算阻塞 | 凡 `kind ∈ {device_mapper, md_raid, loop}` 的活动 sysfs 层一律为阻塞项，原因码 `active_mapping_unmounted`；被上层 holder 持有的下层分区/盘以 `claimed_by_holder` 列出 |
| 采集前后三类身份变化 → 待重查 | `app/fingerprint.py: capture_fingerprint/compare_fingerprints`；`collect_verification` 在追查前后各采一次，响应 `conclusion=stable|needs_recheck` + `drift.fields/reasons_zh` |
| 凭上次结果复核须重新取数；盘换了提示重新选盘 | `app/state.py` 原子持久化每槽最近结果；`POST /api/v1/recheck` 永远调用 `collect_verification` 重新采集，再由 `build_review` 对照基线，盘更换时 `disk_replaced=true`、`prompt_zh` 要求重新选盘 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（主服务挂载宿主 `/sys`、`/dev/disk`、`/proc` 与备份卷；`demo` / `demo-publish` profile 跑两类样例） |
| 多层映射 + 换盘交错可调用样例 | `examples/fixture_builder.py`（场景 A/B 合成树）、`examples/run_demo.py`（拉起真实 uvicorn 子进程并走 HTTP 全流程）、`examples/call_api.sh`（curl 示例） |
| 归档发布：流式接收 + 挂载限定 + 换挂退回 + 原子替换 | `app/publisher.py` + `PUT /api/v1/publish`（见“5A. 归档发布 API”）；`examples/publish_fixture.py`、`examples/run_publish_demo.py` |
| 自测与交付说明 | `tests/`（58 个测试）、本 README“实测结果”与“未完成项” |

### 阻塞判定规则

一个链路节点进入 `blockers` 当且仅当满足任一：

1. 该层在目标进程 mountinfo 中有挂载（原因 `mounted`）；
2. 该层出现在 `/proc/swaps`（`swap_in_use`，按设备名 / `/dev/mapper/<dm-name>` 匹配）；
3. 该层本身是活动映射类型（dm/md/loop）——**无论是否挂载**
   （`active_mapping_mounted` / `active_mapping_unmounted`）；
4. 该层存在 `holders/` 上层设备（`claimed_by_holder`，例：分区被 dm 持有）。

裸整盘（无挂载、无 holders、仅含空分区表）不是阻塞项，此时 `verdict=clear`。

---

## 2. 架构与数据流

```
值班员/curl/样例
   │  POST /api/v1/verify {slot, pid}
   ▼
FastAPI (app/main.py)
   │
   ▼
collector.collect_verification
   ├─ fingerprint.capture ──► SystemView.resolve_slot("/dev/disk/by-path/<slot>")
   │                          ├─ 读 by-path 符号链接目标 → 块设备名 / major:minor
   │                          ├─ 读 <sys>/class/block/<disk>/diskseq
   │                          ├─ 计算整张 by-path 映射表 sha256 摘要
   │                          └─ 读 <proc>/<pid>/ns/mnt (readlink mnt:[inode])
   ├─ topology.trace_topology ─► <sys>/class/block/<disk>
   │                          ├─ <disk>/<part>/partition        （分区）
   │                          ├─ <node>/holders/* 递归          （多层映射）
   │                          ├─ <dm>/dm/name、dm/uuid、slaves/
   │                          └─ <node>/dev (major:minor)
   ├─ mountinfo.parse ────────► <proc>/<pid>/mountinfo
   ├─ swaps.parse ────────────► <proc>/swaps
   ├─ 按 major:minor 关联挂载点/swap，计算 blockers 与中文说明
   ├─ fingerprint.capture（第二次）→ compare_fingerprints → drift
   └─ state.ResultStore.save（原子写 last_results.json，按槽位）

POST /api/v1/recheck
   └─ 读取上次记录仅作对照基线 → 同样调用 collect_verification 重新取数
      → collector.build_review（盘更换/映射变化/ns 变化/节点与挂载点差异）

PUT /api/v1/publish（原始字节流，参数走 X-* 请求头）
   └─ publisher.publish_stream
      ├─ admit 接单确认
      │   ├─ topology 取整盘 + 直接分区设备号集合
      │   ├─ mountinfo 确认 target_dir 本身是该集合内设备的挂载点（记录 mount_id/root/fstype/source/options）
      │   ├─ fingerprint 记录盘身份（链接/块名/设备号/diskseq/by-path 摘要/mnt ns）
      │   └─ 仅在确认挂载目录下建 .disk-guard-staging/<file>.part（st_dev 校验）
      ├─ Request.stream() 按 8 MiB 分块 → 直写暂存（内存不随文件大小增长）
      │   └─ 每块校验暂存 st_dev；每 64 MiB 周期 recheck 盘+挂载身份
      ├─ 收齐后最终权威 recheck（同设备号重挂/换盘/改挂点一律 MountChangedError）
      ├─ 可选 SHA-256 校验
      └─ os.replace 原子替换同名旧备份 + fsync 目录
      （任一步失败：只清理本次 .part，旧备份保持可读）
```

根路径均可通过环境变量重定向（`SYSFS_ROOT` / `PROC_ROOT` / `DEV_DISK_ROOT` /
`STATE_DIR` / `ARCHIVE_ROOTS`），生产默认 `/sys`、`/proc`、`/dev/disk`；
测试与样例用它指向合成夹具，因此在无特权块设备的容器里也能完整演练。

---

## 3. 目录结构

```
/workspace
├── app/                     # FastAPI 服务
│   ├── main.py              # 路由、异常处理、应用工厂（含发布路由）
│   ├── config.py            # 环境变量配置（含 ARCHIVE_ROOTS/发布参数）
│   ├── models.py            # Pydantic v2 模型（含发布请求/响应模型）
│   ├── sysfs.py             # sysfs/proc/by-path 只读访问层
│   ├── topology.py          # 整盘/分区/多层 holders 追溯
│   ├── mountinfo.py         # mountinfo / swaps 解析
│   ├── fingerprint.py       # 前后指纹与漂移判定
│   ├── collector.py         # 核对编排、阻塞项构建、跨结果复核对照
│   ├── publisher.py         # 归档发布：接单确认/流式落盘/身份复核/原子替换
│   ├── state.py             # 上次结果持久化
│   └── errors.py            # 业务异常 → HTTP 状态（含发布类错误码）
├── examples/
│   ├── fixture_builder.py   # 合成多层映射(A)/换盘(B)夹具（标准库）
│   ├── publish_fixture.py   # 归档发布夹具（挂载点 + 同设备号/异设备换挂）
│   ├── run_demo.py          # 核对端到端样例（真实 HTTP）
│   ├── run_publish_demo.py  # 发布端到端样例（真实 HTTP + 传输中换挂）
│   └── call_api.sh          # 对运行中服务的 curl 调用示例（含发布）
├── tests/
│   ├── conftest.py          # 核对/发布两套合成夹具
│   ├── test_publish.py      # 发布专项测试（34 个）
│   └── ...                  # 解析/拓扑/漂移/API/换盘测试（24 个）
├── Dockerfile
├── docker-compose.yml        # disk-guard 主服务 + demo / demo-publish profile
├── requirements.txt / requirements-dev.txt
├── pytest.ini / Makefile / .dockerignore / .gitignore
└── README.md
```

---

## 4. 快速开始

### 4.1 Docker Compose（推荐，面向备份机）

```bash
# 构建并启动核对 API（宿主 8080 端口）
docker compose up --build -d disk-guard

# 查看可用盘槽（在备份机上应能看到真实 by-path，例如
# pci-0000:00:1f.2-ata-1 -> sda，以及 ...-part1 分区链接）
curl -s http://127.0.0.1:8080/api/v1/slots | python3 -m json.tool

# 对目标进程（例如备份守护进程 PID；宿主机 PID 1 也可）做核对
curl -s -X POST http://127.0.0.1:8080/api/v1/verify \
  -H 'Content-Type: application/json' \
  -d '{"slot":"pci-0000:00:1f.2-ata-1","pid":4242}' | python3 -m json.tool

# 稍后凭上次结果复核（永远重新取数；换盘会提示重新选盘）
curl -s -X POST http://127.0.0.1:8080/api/v1/recheck \
  -H 'Content-Type: application/json' \
  -d '{"slot":"pci-0000:00:1f.2-ata-1","pid":4242}' | python3 -m json.tool
```

Compose 主服务把宿主的 `/sys`（只读）、`/dev/disk`（只读，含 `by-path`/`by-id`）、
`/proc`（只读挂到容器内 `/host/proc`）接入，并通过 `SYSFS_ROOT=/sys`、
`PROC_ROOT=/host/proc`、`DEV_DISK_ROOT=/host/dev/disk` 指向它们；
上次结果与发布日志保存在命名卷 `dg-state`，备份目录通过 `dg-backups` 卷挂到
`/srv/backup`（即默认 `ARCHIVE_ROOTS`；上线时建议改为宿主备份盘挂载点，例如
`/srv/backup:/srv/backup`，并保证它就是所选整盘或其直接分区的挂载点）。
容器以 root 运行（`user: "0:0"`）以便读取
任意宿主进程的 mountinfo；若目标 mountinfo 对容器用户可读，也可删掉该覆盖、
使用镜像内置的非 root 用户 `diskguard`（注意同时调整 `/srv/backup` 与
`/var/lib/disk-guard` 的属主）。

> 若希望直接共享宿主 PID 命名空间，也可在服务里加 `pid: host` 并把
> `PROC_ROOT` 改为 `/proc`（容器默认 /proc 即宿主进程视图）。

### 4.2 运行可调用样例（无需任何特权设备）

```bash
# 方式一：Compose 的 demo profile（容器内自建夹具并跑完整 HTTP 剧本）
docker compose --profile demo run --rm demo            # 多层映射 + 换盘交错
docker compose --profile demo run --rm demo-publish    # 归档发布 + 传输中换挂
# 或：docker compose --profile demo up --build demo

# 方式二：本机 Python 环境
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python examples/run_demo.py            # 默认端口 8099，夹具在 /tmp/disk-guard-demo
python examples/run_publish_demo.py    # 默认端口 8098，夹具在 /tmp/disk-guard-publish-demo
```

样例剧本（输出为中文逐阶段断言，结尾 `样例断言：35/35 通过`）：

1. 场景 A：槽位 `pci-0000:02:00.0-ata-2` → `sdb`(8:16, diskseq=101)；
   - `sdb1` → holders `dm-0`(backup_crypt) → holders `dm-1`(vg_backup-lv_data)，
     `dm-1` 有 3 个挂载点：`/backup/data`、`/mnt/backup-data`、`/backup/archive dir`
     （含 `\040` 转义）；
   - `sdb2` → holders `dm-2`(backup_secret_crypt)：**未挂载**，但出现在 `/proc/swaps`；
2. `verify`：`verdict=blocked`，5 个阻塞项，`unmounted_mappings=2`；
3. `recheck`（环境未变）：与基线一致，`disk_replaced=false`；
4. **换盘交错**：同一 by-path 槽位改写为新盘 `sdc`(8:32, diskseq=301)，
   链路 `sdc1 → dm-9(new_backup_crypt) → /backup/new`；
5. `recheck`：重新取数得到 sdc 新数据，`review.disk_replaced=true`、
   `conclusion=needs_recheck`，提示“**请重新选盘**”，并给出节点增删与挂载点差异；
6. 对同槽位重新 `verify` 建立新基线，再 `recheck` 判定一致；
7. 注入 diskseq 采集前后翻转，直接调用核对器，演示漂移 → `needs_recheck`。

完整 JSON 产物保存在 `$DEMO_ROOT`（默认 `/tmp/disk-guard-demo/`）：
`verify_a.json`、`recheck_same.json`、`recheck_swapped.json`、
`verify_b_new_baseline.json`、`recheck_b_same.json`、`drift_diskseq.json`、
`server.log`。

### 4.3 curl 辅助脚本

```bash
SLOT=pci-0000:02:00.0-ata-2 PID=4242 ./examples/call_api.sh slots
SLOT=... PID=4242 ./examples/call_api.sh verify
SLOT=... PID=4242 ./examples/call_api.sh recheck
./examples/call_api.sh last

# 归档发布（targets / preflight / 流式 PUT）
SLOT=pci-0000:03:00.0-ata-1 ./examples/call_api.sh publish-targets
SLOT=... TARGET_DIR=/srv/backup FILE=daily.tar.zst ./examples/call_api.sh publish-preflight
SLOT=... TARGET_DIR=/srv/backup FILE=daily.tar.zst ./examples/call_api.sh publish
```

### 4.4 本地开发与测试

```bash
pip install -r requirements-dev.txt
pytest tests/ -q                 # 或 make test
make run                         # 本地以默认 /sys /proc /dev/disk 启动
```

---

## 5. API 参考（摘要）

交互式文档：服务启动后访问 `/docs`（OpenAPI：`/openapi.json`）。

### `GET /healthz`
返回状态、版本、当前四个根路径、状态目录是否可写。

### `GET /api/v1/slots`
列出 `by-path` 全部条目：`slot`、`entry_type`（`disk` / `partition_link`）、
`link_target`、解析 `block_name`、`major_minor`、`diskseq`、`model`、`sysfs_visible`。
`available=false` 表示 by-path 目录在当前视图不存在（容器未挂 `/dev/disk`）。

### `GET /api/v1/targets/{pid}/mounts`
返回该进程 `mountinfo` 的结构化解析与 `ns/mnt` 身份，便于排查 PID/命名空间。

### `POST /api/v1/verify`
```json
{ "slot": "pci-0000:00:1f.2-ata-1", "pid": 4242, "save": true, "include_swaps": true }
```
主要回包字段：

- `verdict`: `blocked` | `clear`；`conclusion`: `stable` | `needs_recheck`；
  `recheck_required`；中文 `message_zh`、`warnings`；
- `slot_resolution`：槽位链接、目标、块设备、设备号、diskseq；
- `namespace`：目标 PID 与 `mnt:[inode]` 身份；
- `summary`：`chain_layers / blocking_items / mount_points / mounted_layers /
  unmounted_mappings / swap_occupancies / max_depth`；
- `topology[]`：全链路节点（含非阻塞层），字段见下；`edges[]`：
  `contains_partition` / `holder` 关系；
- `blockers[]`：仅阻塞项。每个节点含：
  `name/kind/depth/major_minor/diskseq/dm_name/dm_uuid`、
  `sysfs_path`、`dev_path`、`mapper_path`、`by_path`、`associated_paths[]`、
  `is_blocking`、`blocking_reasons[]`（机器码）、`reason_texts[]`（中文）、
  `mounts[]`（完整 mountinfo 字段，含转义还原后的 `mount_point`）、`swaps[]`、
  `holder_names/slave_names/partition_names`；
- `drift`：`recheck_required` 与三个 `fields[]`（diskseq / selected_slot_mapping /
  by_path_map_digest / mnt_namespace 的 before/after/changed/中文原因）；
- `fingerprint_before/after`：两次完整指纹。

错误：`400 invalid_slot`（槽名非法）、`422 validation_error`（请求体校验）、
`404 slot_not_found`（附 `available_slots`）、
`404 mountinfo_unavailable`（PID 不存在/无权）、
`409 block_device_not_visible`（sysfs 中看不到解析出的盘）、
`409 no_last_result`（recheck 无基线）。错误体统一为
`{"error":{"code","message","details"}}`。

### `POST /api/v1/recheck`
```json
{ "slot": "可选；省略取最近一次", "pid": "可选；覆盖上次 PID", "save": true }
```
**每次都重新采集**；`review` 段给出：`disk_replaced`、`slot_mapping_changed`、
`namespace_changed`、`recheck_required`、`reasons_zh`、`added_node_ids`、
`removed_node_ids`、`mount_point_diff`、`prompt_zh`（换盘时明确要求重新选盘）、
`saved_at`（对照基线时间）。若身份级变化成立，响应顶层 `conclusion` 会被置为
`needs_recheck` 并在 `message_zh`/`warnings` 中给出提示。

### `GET /api/v1/last[?slot=...]`
不带参数返回已保存结果索引；带 `slot` 返回该槽最近一次完整记录（仅供查看；
复核不回放它）。

---

## 5A. 归档发布 API（流式、挂载限定、原子替换）

### 安全语义（与实现对照）

| 需求 | 实现位置 |
| --- | --- |
| 请求带盘槽和文件名，大文件按流接收、内存不随大小增长 | `PUT /api/v1/publish`（`app/main.py`）+ `app/publisher.py: publish_stream`：`Request.stream()` 按 `PUBLISH_CHUNK_SIZE`（默认 8 MiB）分块，`open(..., buffering=0)` 直写暂存文件；从不整文件读入内存 |
| 用盘槽信息 + 服务 mountinfo 确认目标目录是所选整盘或其直接分区的挂载点 | `Publisher.confirm_mount`：`trace_topology` 取整盘 + 直接分区设备号集合，mountinfo 按挂载点最长前缀匹配并要求目标目录**本身就是挂载点**，且其 `major:minor` 属于该集合 |
| 全部写入限于接单时确认的挂载 | 暂存文件只建在确认挂载目录下的 `.disk-guard-staging/`；每块写盘后 `os.stat` 暂存文件的 `st_dev`，设备号越界即中止（`_assert_path_on_allowed_device`） |
| 值班员趁旧盘在线换挂目录；发布前重查盘和挂载身份，设备号没变的重挂也退回 | `Publisher.recheck`：重采盘身份（链接目标/块名/设备号/diskseq/by-path 摘要/mnt ns）+ 挂载身份（`mount_id`、`parent_id`、`root`、`fstype`、`source`、options、设备号归属）；同设备号但任一挂载字段变化即 `mount_changed` 退回 |
| 新文件收齐后才一次替换同名旧备份，传输期间旧备份照常可读 | 暂存为独立 `.part` 文件，全程不触碰正式文件；收齐 + 最终复核通过后 `os.replace` 同目录原子改名并 fsync 目录 |
| 断线/写盘失败/复核不通过时清理本次暂存、保留旧备份 | 传输异常、`MountChangedError`、校验和不符、空文件、替换失败均走 `_cleanup_staging` 只删本次 `.part`；启动时 `cleanup_orphans` 清扫遗留暂存，正式备份不受影响 |
| 文件名/目录不可穿越 | `validate_filename`（白名单 `[A-Za-z0-9._-]`、拒绝分隔符/保留名/超长名）；`_normalize_target_dir` 要求目标落在 `ARCHIVE_ROOTS` 之内 |

### 接口

- `GET /api/v1/publish/targets?slot=<槽>&pid=<PID>`：列出该盘槽整盘/直接分区在
  目标 mountinfo 中的全部挂载点（含 `within_archive_roots` 标记）。
- `POST /api/v1/publish/preflight`，JSON 体
  `{"slot","pid?","target_dir","filename?"}`：只做接单确认不落盘，返回
  `admitted`、挂载身份、允许设备集合与盘身份快照。
- `PUT /api/v1/publish`：请求体为**原始字节流**
  （`Content-Type: application/octet-stream`），参数走请求头：

  | 请求头 | 说明 |
  | --- | --- |
  | `X-Slot` | `/dev/disk/by-path` 下的盘槽名（必填） |
  | `X-Target-Dir` | 备份盘挂载点绝对路径，必须在 `ARCHIVE_ROOTS` 内（必填） |
  | `X-Filename` | 单条目文件名，白名单字符（必填） |
  | `X-Target-Pid` | mountinfo 来源 PID（可省，默认 `DEFAULT_TARGET_PID`） |
  | `X-Content-SHA256` | 可选；提供则发布前校验内容摘要，不符即退回 |

  成功 200 返回 `result.status=published`、字节数、摘要、是否替换旧文件、
  挂载/盘身份与复核次数；失败 409 返回 `error.code`
  （`mount_changed` / `publish_confinement_violation` /
  `publish_target_rejected` / `publish_aborted`）及 `changes` 明细。

### 复核节奏

- **周期复核**：每写满 `PUBLISH_RECHECK_INTERVAL_BYTES`（默认 64 MiB）重查一次，
  换挂能在传输中被及时发现，不必等整文件传完；
- **每块落盘检查**：每块写完都核对暂存文件 `st_dev`，防符号链接掉包/bind 换挂；
- **发布前权威复核**：收齐后、`os.replace` 前再做一次完整身份复核，是发布的最后闸门。

### curl 示例

```bash
# 1) 看可发布挂载点
curl -s "http://127.0.0.1:8080/api/v1/publish/targets?slot=pci-0000:03:00.0-ata-1&pid=1"

# 2) 接单预检
curl -s -X POST http://127.0.0.1:8080/api/v1/publish/preflight \
  -H 'Content-Type: application/json' \
  -d '{"slot":"pci-0000:03:00.0-ata-1","target_dir":"/srv/backup","filename":"daily.tar.zst"}'

# 3) 流式发布（curl --data-binary 按流发送；服务端 8 MiB 分块落盘）
SLOT=pci-0000:03:00.0-ata-1 TARGET_DIR=/srv/backup FILE=daily.tar.zst \
  ./examples/call_api.sh publish
```

### 传输中换挂演示

```bash
# 合成夹具 + 真实 uvicorn 子进程 + 真实 HTTP：
#   正常发布 → 同设备号重挂退回 → 异设备抢占挂载退回
python examples/run_publish_demo.py     # 或 make demo-publish
# Docker：docker compose --profile demo run --rm demo-publish
```

### 相关环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ARCHIVE_ROOTS` | `/srv/backup` | 允许的目标目录根，冒号分隔；目标目录必须等于其一或位于其下 |
| `PUBLISH_CHUNK_SIZE` | `8388608`（8 MiB） | 流式分块字节数，进程常驻内存上限只与它相关 |
| `PUBLISH_RECHECK_INTERVAL_BYTES` | `67108864`（64 MiB） | 传输中周期身份复核间隔 |
| `PUBLISH_MAX_BYTES` | `1099511627776`（1 TiB） | 单文件体积上限，0 表示不限 |
| `PUBLISH_ENFORCE_STAGING_DEV` | `true` | 强制暂存文件 `st_dev` 属于接单设备集合；合成夹具测试时置 `false` |

---

## 6. 关键语义说明

- **为什么用 `major:minor` 关联挂载**：mountinfo 第 3 字段是挂载超块的内核设备号，
  与 sysfs 每个块设备目录的 `dev` 文件一致；无论 mount source 写作
  `/dev/mapper/vg-lv`、`UUID=...` 还是 `/dev/disk/by-id/...` 都能准确命中。
- **diskseq**：整盘 sysfs 的 `diskseq`（uevent 中 `DISKSEQ`）是盘序号；盘被更换或
  重枚举通常变化。旧内核/部分虚拟设备无该文件时指纹为 `null`，比较不会把
  “两端都读不到”误判为漂移。
- **盘槽映射双重信号**：所选槽的 `readlink` 目标 + 解析块名 + 设备号是主信号；
  整张 `by-path` 目录的名称→目标 SHA-256 摘要用于发现其他槽位变动。
- **命名空间身份**：优先用 `readlink(/proc/<pid>/ns/mnt)` 得到的 `mnt:[inode]`
  （在本沙箱中 `stat` 的 st_ino 与 ns inode 不一致，故不依赖 stat）。
- **采集前/后两次指纹**：追查过程本身是一批文件读取；若期间盘被拔插/换盘或
  目标进程进入新挂载命名空间，两次指纹不一致即标待重查，避免给出过期结论。
- **复核与基线**：`verify` 建立/刷新基线；`recheck` 只把旧记录当对照，结论数据
  全部来自当次重新采集。检测到换盘后，正确操作是按提示重新 `GET /slots` 选盘并
  对新槽位 `verify`，而不是继续信任旧槽结论。

---

## 7. 实测结果（本仓库交付前在开发环境真实执行）

开发环境为一个无 Docker CLI/daemon、非 root（uid 1000，`CapEff=0`）、
无 `/dev/loop-control` 与 `/dev/mapper/control` 的 Linux 容器（内核 7.0.0）；
宿主 `/sys`、`/proc` 只读可见。因系统 Python 3.11 无 pip/ensurepip 且受 PEP 668
限制，先用 `get-pip.py` 在 `/tmp/dgvenv` 建虚拟环境并安装 fastapi 0.165.2 /
pydantic 2.14.4 / uvicorn 0.56 / httpx 0.29 / pytest 9.2.0 / pyyaml 后执行：

1. **单元/集成测试**：`PYTHONPATH=. /tmp/dgvenv/bin/python -m pytest tests/ -q`
   → **58 passed**（原 24 个核对测试 + 新增 `test_publish.py` 34 个发布测试）。
   发布测试覆盖：文件名白名单与路径穿越拒绝、接单设备集合（整盘+直接分区）、
   非本盘挂载点/嵌套非挂载目录/越界归档根拒绝、流式写入与原子替换、**传输期间
   旧备份持续可读**、100 MiB 上传的分块大小有界（内存不随文件增长）、SHA-256
   不符/空文件/超体积/客户端断线的暂存清理与旧备份保留、**同设备号重挂**与
   **异设备抢占挂载**的周期/最终复核退回、整盘更换退回、遗留暂存清扫、
   HTTP 层 200/400/409/422 与同目标并发串行化。
2. **端到端样例（核对）**：`python examples/run_demo.py`（真实 uvicorn 子进程 +
   真实 HTTP）→ **样例断言：35/35 通过**，退出码 0。
3. **端到端样例（发布）**：`python examples/run_publish_demo.py` →
   **样例断言：18/18 通过**，退出码 0；覆盖 targets/preflight 接单确认 →
   正常发布原子替换（含摘要校验、暂存清理）→ 传输到 512 KiB 时后台改写
   mountinfo 模拟**同设备号 8:49 重挂**（mount_id/root/fstype/options 变化）
   被 409 `mount_changed` 退回 → 恢复后再模拟目录被改挂到**异设备 8:81**
   同样退回；两种失败下旧备份内容均原样保留、`.part` 暂存均无遗留。
4. **真实 uvicorn 大文件流式冒烟**（合成夹具，`PUBLISH_CHUNK_SIZE=64KiB`、
   复核间隔 256 KiB）：
   - `curl --data-binary` 上传 **50 MiB** 随机载荷到 `PUT /api/v1/publish`：
     200 `published`、`replaced_existing=true`、`bytes=52428800`、134 次周期
     复核；落盘文件与源 `cmp` 一致、SHA-256 匹配；服务进程 **RSS 仅增加
     约 420 KiB**（52340 → 52760 KiB），证实内存占用不随文件大小增长；
   - `curl --limit-rate 100k --max-time 2` 中途断线：服务端日志记录
     `transfer_failed:ClientDisconnect`，旧备份内容不变、暂存 `.part` 清零；
   - 传输中从另一进程触发同设备号重挂：实测回包 409，`changes` 含
     `mount.mount_id/mount.root/mount.fstype/mount.options`，旧备份保留；
   - 生产模式（`PUBLISH_ENFORCE_STAGING_DEV=true`）下对真实临时目录接单：
     `st_dev`（实测 `0:267`）不在合成允许集合 `8:48/8:49/8:50` 内，
     `admit` 即抛 `publish_confinement_violation`，写入被挡在暂存创建之前；
   - `/openapi.json` 含全部 9 条路由（含 `PUT /api/v1/publish` 及两个发布
     辅助接口），`/docs` 可渲染；`call_api.sh` 通过 `bash -n` 语法检查。
5. **工程校验**：`python -m compileall app examples tests` 通过；pyflakes 对
   新增/修改文件无告警（仅剩基线文件原有的未用变量告警）；
   `docker-compose.yml` 经 PyYAML 解析，含 `disk-guard`（`dg-state`/
   `dg-backups` 两卷、`ARCHIVE_ROOTS` 等发布环境变量）、`demo`、`demo-publish`
   三个服务。

---

## 8. 未完成项与已知限制（如实说明）

1. **未在本机实际运行 `docker compose build/up`**：该沙箱没有 `docker`/`compose`
   CLI 与 Docker daemon，无法验证镜像构建与 Compose 运行时；已通过 YAML 解析、
   Dockerfile 逐行核对、以及在同版本 Python 依赖下直接运行 uvicorn + 全量测试/样例
   来覆盖应用行为。首次在有 Docker 的备份机上执行 `docker compose up --build`
   若遇基础镜像/依赖拉取问题，需按现场网络处理（Dockerfile 仅依赖官方
   `python:3.11-slim` 与 PyPI 包）。
2. **未构造真实特权多层 dm/loop 栈**：本沙箱 `CapEff=0` 且无
   `/dev/loop-control`、`/dev/mapper/control`，无法 `losetup`/`dmsetup` 建真实映射；
   多层 holders 逻辑用与真实 sysfs 布局一致的合成树验证（符号链接/`dev`/`diskseq`/
   `dm/name`/`holders`/`slaves` 齐全），并用真实宿主 `sda` 只读数据验证了
   整盘→分区→mountinfo 关联。建议在备份机上用真实 LUKS/LVM 栈再跑一次
   `examples/call_api.sh` 比对。
3. **只核对指定进程的挂载命名空间**：其他容器/命名空间里的挂载不会出现在
   `<pid>/mountinfo`；但 sysfs 的 holders/映射是全局的，因此这些映射仍会作为
   “未挂载映射”阻塞项列出。若目标 PID 选错（例如选了 API 容器自己的 PID 1），
   会只看到容器视图——Compose 已把宿主 `/proc` 挂到 `/host/proc`，应传**宿主
   进程 PID**（或用 `pid: host` 模式）。
4. **`/dev/<name>` 等节点路径是规范路径字符串**：主服务只挂了 `/dev/disk`，
   容器内未必有 `/dev/sdb`、`/dev/mapper/*` 节点；匹配与追溯不依赖这些节点存在
   （靠 sysfs `dev` 号与 by-path 链接名），回包中的节点路径供值班员在宿主侧对照。
5. **未加认证/鉴权与 TLS**：定位为内网值班工具，当前 CORS 全开、无登录；
   生产暴露时应置于内网/反向代理之后并加访问控制。
6. **不执行处置动作**：按需求只做核对与提示；卸载/拆映射仍由值班员按回包路径
   （建议顺序：先 umount 最上层挂载，再自上而下 `dmsetup remove`/关闭 crypt/
   停 md/ detach loop）在授权流程中执行。
7. **发布的换挂演练基于合成 mountinfo 夹具，未在真实块设备上 umount/mount**：
   本沙箱无特权，无法做真实挂载切换；复核逻辑直接消费 mountinfo 的
   `mount_id/root/fstype/source/options/major:minor` 与 sysfs 身份信号，
   与真实 `/proc/<pid>/mountinfo` 字段语义一致，并用真实 `st_dev` 验证了
   落盘设备限定。建议在备份机用真实备份盘做一次“发布中 umount 再挂载”演练。
8. **合成夹具下关闭了 `st_dev` 强制**（`PUBLISH_ENFORCE_STAGING_DEV=false`）：
   因为临时目录无法伪造内核设备号；生产 Compose 配置保持 `true`，每块写盘后
   都会强制核对暂存文件所在文件系统设备号。
9. **发布接口与核对接口同样无认证/鉴权与 TLS**（见第 5 条）：可写接口暴露面
   更大，生产环境必须置于内网/反向代理之后并加访问控制；文件名白名单与
   `ARCHIVE_ROOTS` 限定只解决路径穿越，不替代身份认证。
10. 本次未创建 git 提交（任务未要求）；所有交付文件位于 `/workspace` 工作树。
