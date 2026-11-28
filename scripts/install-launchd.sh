#!/usr/bin/env bash
# macOS 部署：把飞书桥装成 launchd 常驻服务（开机自启、崩溃自动拉起）。
# 用法：bash scripts/install-launchd.sh      （不需要 sudo）
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
# 优先用系统/Homebrew 的解释器；别用临时目录里的 python（会被清理）
find_py() {
  for c in /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
    [ -x "$c" ] && { echo "$c"; return; }
  done
  command -v python3 || true
}
PY="${PY:-$(find_py)}"
PLIST="$HOME/Library/LaunchAgents/com.baby.feishu-bridge.plist"

[ -f "$REPO/bridge_config.json" ] || { echo "缺少 $REPO/bridge_config.json，先 cp bridge_config.example.json 并填好"; exit 1; }
[ -n "$PY" ] || { echo "找不到 python3"; exit 1; }
"$PY" -c 'import sys; assert sys.version_info >= (3, 8)' || { echo "$PY 版本太低（需要 3.8+）"; exit 1; }

sed -e "s|__REPO__|$REPO|g" -e "s|__PY__|$PY|g" \
  "$REPO/scripts/com.baby.feishu-bridge.plist.template" > "$PLIST"

launchctl bootout "gui/$(id -u)/com.baby.feishu-bridge" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/com.baby.feishu-bridge"

sleep 3
curl -s http://127.0.0.1:8735/health && echo
echo "已安装：$PLIST"
