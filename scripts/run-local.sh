#!/usr/bin/env bash
# 前台跑桥，调试用（Ctrl+C 结束）。
# 用法：bash scripts/run-local.sh [--config 路径]
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 -u "$REPO/feishu_bridge.py" "$@"
