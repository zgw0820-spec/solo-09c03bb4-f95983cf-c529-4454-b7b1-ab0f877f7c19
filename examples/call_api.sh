#!/usr/bin/env bash
# 对正在运行的 disk-guard API（docker compose 启动的主服务，或本地 uvicorn）
# 发起可调用示例。用法：
#
#   ./examples/call_api.sh slots                      # 列出 by-path 盘槽
#   SLOT=pci-0000:00:1f.2-ata-1 PID=4242 ./examples/call_api.sh verify
#   SLOT=pci-0000:00:1f.2-ata-1 PID=4242 ./examples/call_api.sh recheck
#   ./examples/call_api.sh last
#
# 归档发布（原始字节流，内存占用不随文件大小增长）：
#   SLOT=<槽位> TARGET_DIR=/srv/backup FILE=backup.tar ./examples/call_api.sh publish
#   SLOT=<槽位> TARGET_DIR=/srv/backup ./examples/call_api.sh publish-targets
#   SLOT=<槽位> TARGET_DIR=/srv/backup FILE=backup.tar ./examples/call_api.sh publish-preflight
#
# 环境变量：BASE_URL（默认 http://127.0.0.1:8080）、SLOT、PID（默认 1）、
#           TARGET_DIR、FILE
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
PID="${PID:-1}"
SLOT="${SLOT:-}"
TARGET_DIR="${TARGET_DIR:-}"
FILE="${FILE:-}"
CMD="${1:-all}"

pp() { python3 -m json.tool 2>/dev/null || cat; }

echo "== GET $BASE_URL/healthz =="
curl -fsS "$BASE_URL/healthz" | pp
echo

case "$CMD" in
  slots)
    echo "== GET $BASE_URL/api/v1/slots =="
    curl -fsS "$BASE_URL/api/v1/slots" | pp
    ;;
  verify|recheck)
    if [ -z "$SLOT" ]; then
      echo "错误：请先设置 SLOT=/dev/disk/by-path 下的槽位名（可用 '$0 slots' 查看）" >&2
      exit 2
    fi
    echo "== POST $BASE_URL/api/v1/$CMD (slot=$SLOT pid=$PID) =="
    curl -fsS -X POST "$BASE_URL/api/v1/$CMD" \
      -H 'Content-Type: application/json' \
      --data "{\"slot\":\"$SLOT\",\"pid\":$PID}" | pp
    ;;
  last)
    echo "== GET $BASE_URL/api/v1/last =="
    curl -fsS "$BASE_URL/api/v1/last" | pp
    ;;
  publish-targets)
    if [ -z "$SLOT" ]; then
      echo "错误：请先设置 SLOT（可用 '$0 slots' 查看）" >&2
      exit 2
    fi
    echo "== GET $BASE_URL/api/v1/publish/targets (slot=$SLOT pid=$PID) =="
    curl -fsS "$BASE_URL/api/v1/publish/targets?slot=$SLOT&pid=$PID" | pp
    ;;
  publish-preflight)
    if [ -z "$SLOT" ] || [ -z "$TARGET_DIR" ] || [ -z "$FILE" ]; then
      echo "错误：需要 SLOT=... TARGET_DIR=... FILE=... $0 publish-preflight" >&2
      exit 2
    fi
    echo "== POST $BASE_URL/api/v1/publish/preflight =="
    curl -fsS -X POST "$BASE_URL/api/v1/publish/preflight" \
      -H 'Content-Type: application/json' \
      --data "{\"slot\":\"$SLOT\",\"pid\":$PID,\"target_dir\":\"$TARGET_DIR\",\"filename\":\"$(basename "$FILE")\"}" | pp
    ;;
  publish)
    if [ -z "$SLOT" ] || [ -z "$TARGET_DIR" ] || [ -z "$FILE" ]; then
      echo "错误：需要 SLOT=... TARGET_DIR=... FILE=... $0 publish" >&2
      exit 2
    fi
    if [ ! -f "$FILE" ]; then
      echo "错误：本地文件 $FILE 不存在" >&2
      exit 2
    fi
    NAME="$(basename "$FILE")"
    SHA="$(sha256sum "$FILE" | awk '{print $1}')"
    echo "== PUT $BASE_URL/api/v1/publish ($FILE -> $TARGET_DIR/$NAME, sha256=$SHA) =="
    # --data-binary 由 curl 按流发送；服务端按 8MiB 块流式落盘，内存不随文件增长
    curl -fsS -X PUT "$BASE_URL/api/v1/publish" \
      -H 'Content-Type: application/octet-stream' \
      -H "X-Slot: $SLOT" \
      -H "X-Target-Dir: $TARGET_DIR" \
      -H "X-Filename: $NAME" \
      -H "X-Target-Pid: $PID" \
      -H "X-Content-SHA256: $SHA" \
      --data-binary "@$FILE" | pp
    ;;
  all)
    echo "== GET slots =="
    curl -fsS "$BASE_URL/api/v1/slots" | pp
    if [ -n "$SLOT" ]; then
      echo; echo "== verify =="
      curl -fsS -X POST "$BASE_URL/api/v1/verify" \
        -H 'Content-Type: application/json' \
        --data "{\"slot\":\"$SLOT\",\"pid\":$PID}" | pp
      echo; echo "== recheck =="
      curl -fsS -X POST "$BASE_URL/api/v1/recheck" \
        -H 'Content-Type: application/json' \
        --data "{\"slot\":\"$SLOT\",\"pid\":$PID}" | pp
    else
      echo "（未设置 SLOT，仅列出槽位；示例：SLOT=<槽位名> $0 all）"
    fi
    ;;
  *)
    echo "未知子命令: $CMD（可用 slots|verify|recheck|last|publish-targets|publish-preflight|publish|all）" >&2
    exit 2
    ;;
esac
