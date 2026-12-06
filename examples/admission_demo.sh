#!/usr/bin/env bash
# 联展入场（线上预约 + 断网散客 + 乱序补传）端到端复跑入口。
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -I examples/admission_demo.py
