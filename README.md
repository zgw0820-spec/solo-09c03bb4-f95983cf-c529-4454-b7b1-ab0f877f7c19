# disk-guard —— 备份机退盘前占用核对 API

值班员在备份机退盘前，需要找出**还占用该盘的挂载与设备映射**。本项目用 FastAPI
提供只读核对接口：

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
- 提供 Docker Compose 编排，以及自带**多层映射 + 换盘交错**的可调用样例
  （合成 sysfs/proc 夹具 + 真实 HTTP 调用 + 35 条断言）。

> 本服务只做核对与报告，不执行 `umount`、`dmsetup remove`、`losetup -d` 等变更操作。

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
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（主服务挂载宿主 `/sys`、`/dev/disk`、`/proc`；`demo` profile 跑样例） |
| 多层映射 + 换盘交错可调用样例 | `examples/fixture_builder.py`（场景 A/B 合成树）、`examples/run_demo.py`（拉起真实 uvicorn 子进程并走 HTTP 全流程）、`examples/call_api.sh`（curl 示例） |
| 自测与交付说明 | `tests/`（24 个测试）、本 README“实测结果”与“未完成项” |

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
```

根路径均可通过环境变量重定向（`SYSFS_ROOT` / `PROC_ROOT` / `DEV_DISK_ROOT` /
`STATE_DIR`），生产默认 `/sys`、`/proc`、`/dev/disk`；测试与样例用它指向合成夹具，
因此在无特权块设备的容器里也能完整演练。

---

## 3. 目录结构

```
/workspace
├── app/                     # FastAPI 服务
│   ├── main.py              # 路由、异常处理、应用工厂
│   ├── config.py            # 环境变量配置
│   ├── models.py            # Pydantic v2 模型
│   ├── sysfs.py             # sysfs/proc/by-path 只读访问层
│   ├── topology.py          # 整盘/分区/多层 holders 追溯
│   ├── mountinfo.py         # mountinfo / swaps 解析
│   ├── fingerprint.py       # 前后指纹与漂移判定
│   ├── collector.py         # 编排、阻塞项构建、跨结果复核对照
│   ├── state.py             # 上次结果持久化
│   └── errors.py            # 业务异常 → HTTP 状态
├── examples/
│   ├── fixture_builder.py   # 合成多层映射(A)/换盘(B)夹具（标准库）
│   ├── run_demo.py          # 端到端可调用样例（真实 HTTP + 35 断言）
│   └── call_api.sh          # 对运行中服务的 curl 调用示例
├── tests/                   # pytest（24 个，含真实 /sys+/proc 冒烟）
├── Dockerfile
├── docker-compose.yml        # disk-guard 主服务 + demo profile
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
上次结果保存在命名卷 `dg-state`。容器以 root 运行（`user: "0:0"`）以便读取
任意宿主进程的 mountinfo；若目标 mountinfo 对容器用户可读，也可删掉该覆盖、
使用镜像内置的非 root 用户 `diskguard`。

> 若希望直接共享宿主 PID 命名空间，也可在服务里加 `pid: host` 并把
> `PROC_ROOT` 改为 `/proc`（容器默认 /proc 即宿主进程视图）。

### 4.2 运行“多层映射 + 换盘交错”样例（无需任何特权设备）

```bash
# 方式一：Compose 的 demo profile（容器内自建夹具并跑完整 HTTP 剧本）
docker compose --profile demo run --rm demo
# 或：docker compose --profile demo up --build demo

# 方式二：本机 Python 环境
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python examples/run_demo.py          # 默认端口 8099，夹具在 /tmp/disk-guard-demo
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
限制，在 `/tmp/dgvenv` 建虚拟环境并安装 fastapi 0.165.2 / pydantic 2.14.4 /
uvicorn / httpx / pytest 9.2.0 / pyyaml 后执行：

1. **单元/集成测试**：`PYTHONPATH=/workspace /tmp/dgvenv/bin/python -m pytest tests/ -q`
   → **24 passed**。覆盖 mountinfo/swaps 解析（含 `\040` 转义、可选字段、坏行）、
   多层拓扑关系与分类、A 场景阻塞项/挂载/swap 关联、错误码、API 全流程、
   换盘交错 recheck、三类漂移（diskseq/槽位/ns）的确定性注入，以及
   **真实 `/sys/class/block/sda` + `/proc/1/mountinfo` 只读冒烟**。
2. **端到端样例**：`python examples/run_demo.py`（脚本自行拉起 uvicorn 子进程，
   经真实 HTTP 调用）→ **样例断言：35/35 通过**，退出码 0；覆盖上述 A→复核→
   换盘 B→recheck 报 `disk_replaced=true` 与“重新选盘”→新基线 verify→再复核
   一致→diskseq 漂移待重查全链路。
3. **真实宿主数据 HTTP 冒烟**：以 `SYSFS_ROOT=/sys PROC_ROOT=/proc`、
   `DEV_DISK_ROOT=/tmp/dg-real/dev/disk`（内放 `smoke-pci-ata-1 -> ../../sda`）
   启动 uvicorn，`POST /api/v1/verify {"slot":"smoke-pci-ata-1","pid":1}` 实测：
   - 解析到真实 `sda`（`8:0`，diskseq=10），命名空间 `mnt:[4026532593]`，前后指纹无漂移；
   - 追溯 `sda → sda1`；按 `8:1` 关联到 `/proc/1/mountinfo` 中 5 个挂载条目：
     `/workspace`、`/etc/resolv.conf`、`/etc/hostname`、`/etc/hosts`、
     `/home/node/.claude`（均为 `/dev/sda1` 上的 bind mount）；
   - 回包 `verdict=blocked`，阻塞项 `sda1 [mounted]`；`/proc/swaps` 的
     `nvme0n1p4` 因不在 sda 链路而正确地未计入。
   - 同服务 `POST /api/v1/recheck` 返回 `disk_replaced=false`、提示与基线一致；
     `examples/call_api.sh` 调用正常（`bash -n` 语法检查通过）。
4. **工程校验**：`python -m compileall app examples tests` 通过；
   `docker-compose.yml` 经 PyYAML 解析，含 `disk-guard`（4 个挂载、8080、
   `user: "0:0"`）与 `demo`（profile `demo`）两个服务及 `dg-state` 卷；
   默认根路径启动 `uvicorn app.main:app` 时 `/healthz`、`/api/v1/slots`
   （by-path 不存在时 `available=false,count=0`）、`/docs`、OpenAPI 均正常。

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
7. 本次未创建 git 提交（任务未要求）；所有交付文件位于 `/workspace` 工作树。
