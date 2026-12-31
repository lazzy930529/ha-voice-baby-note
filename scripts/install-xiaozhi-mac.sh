#!/usr/bin/env bash
# 把「小智 MCP 服务」装成 launchd 常驻（开机自启、断线自动重连）。
# 用法：bash scripts/install-xiaozhi-mac.sh
# 前置：bridge_config.json 里已经填好 xiaozhi.endpoint（控制台拿到的 MCP 接入点）。
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
find_py() {
  for c in /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
    [ -x "$c" ] && { echo "$c"; return; }
  done
  command -v python3 || true
}
PY="${PY:-$(find_py)}"
PLIST="$HOME/Library/LaunchAgents/com.baby.xiaozhi-mcp.plist"
# 真实配置在仓库外（跟桥共用同一份）：~/ha-baby-test/bridge_config.json，可用 BRIDGE_CONFIG 覆盖
CFG="${BRIDGE_CONFIG:-$HOME/ha-baby-test/bridge_config.json}"

[ -f "$CFG" ] || { echo "缺少配置文件：$CFG"; exit 1; }
[ -n "$PY" ] || { echo "找不到 python3"; exit 1; }

CFG="$CFG" "$PY" - <<'EOF' || exit 1
import json, os, sys
d = json.load(open(os.environ['CFG']))
ep = ((d.get('xiaozhi') or {}).get('endpoint') or '').strip()
if not ep or '替换' in ep:
    print('bridge_config.json 里缺少 xiaozhi.endpoint，先去小智控制台复制 MCP 接入点地址')
    sys.exit(1)
print('配置文件：', os.environ['CFG'])
print('接入点：', ep[:48] + ('…' if len(ep) > 48 else ''))
EOF

sed -e "s|__REPO__|$REPO|g" -e "s|__PY__|$PY|g" -e "s|__CFG__|$CFG|g" \
  "$REPO/scripts/com.baby.xiaozhi-mcp.plist.template" > "$PLIST"

launchctl bootout "gui/$(id -u)/com.baby.xiaozhi-mcp" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/com.baby.xiaozhi-mcp"
sleep 3
echo "--- 最近日志 ---"
tail -n 12 "$REPO/.xiaozhi_mcp.log" 2>/dev/null || echo "（还没有日志，可能刚启动）"
echo "已安装：$PLIST"
