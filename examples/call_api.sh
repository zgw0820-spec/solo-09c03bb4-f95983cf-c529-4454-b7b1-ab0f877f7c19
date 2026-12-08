#!/usr/bin/env bash
# 对正在运行的 disk-guard API（docker compose 启动的主服务，或本地 uvicorn）
# 发起可调用示例。用法：
#
#   ./examples/call_api.sh slots                      # 列出 by-path 盘槽
#   SLOT=pci-0000:00:1f.2-ata-1 PID=4242 ./examples/call_api.sh verify
#   SLOT=pci-0000:00:1f.2-ata-1 PID=4242 ./examples/call_api.sh recheck
#   ./examples/call_api.sh last
#
# 环境变量：BASE_URL（默认 http://127.0.0.1:8080）、SLOT、PID（默认 1）
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
PID="${PID:-1}"
SLOT="${SLOT:-}"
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
      echo "（未设置 SLOT，仅列出盘槽；示例：SLOT=<槽位名> $0 all）"
    fi
    ;;
  *)
    echo "未知子命令: $CMD（可用 slots|verify|recheck|last|all）" >&2
    exit 2
    ;;
esac
