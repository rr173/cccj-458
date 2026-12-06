#!/usr/bin/env bash
# 启动一个临时 SQLite 数据库和服务子进程，跑完端到端演示后自动清理进程。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# 允许通过环境变量指定端口；不传时由演示脚本选择空闲端口。
if [[ -n "${DEMO_PORT:-}" ]]; then
  export DEMO_PORT
fi

exec python3 -I "$ROOT/examples/demo.py" "$@"
