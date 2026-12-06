#!/usr/bin/env bash
# 启动临时 SQLite 数据库和服务子进程，跑完巡展物流乱序补报演示后自动清理进程。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ -n "${DEMO_PORT:-}" ]]; then
  export DEMO_PORT
fi

exec python3 -I "$ROOT/examples/logistics_demo.py" "$@"
