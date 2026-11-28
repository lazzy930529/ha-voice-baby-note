#!/usr/bin/env bash
# Linux 裸机部署：把飞书桥装成 systemd 服务，开机自启、崩溃自动重启。
# 用法：bash scripts/install-systemd.sh   （需要 sudo）
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
find_py() {
  for c in /usr/bin/python3 /usr/local/bin/python3; do
    [ -x "$c" ] && { echo "$c"; return; }
  done
  command -v python3 || true
}
PY="${PY:-$(find_py)}"
UNIT=/etc/systemd/system/feishu-bridge.service

[ -f "$REPO/bridge_config.json" ] || { echo "缺少 $REPO/bridge_config.json，先 cp bridge_config.example.json 并填好"; exit 1; }
[ -n "$PY" ] || { echo "找不到 python3（需要 3.8+）"; exit 1; }
"$PY" -c 'import sys; assert sys.version_info >= (3, 8)' || { echo "$PY 版本太低（需要 3.8+）"; exit 1; }

sed -e "s|__REPO__|$REPO|g" -e "s|__PY__|$PY|g" "$REPO/scripts/bridge.service" \
  | sudo tee "$UNIT" >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable --now feishu-bridge

sleep 3
curl -s http://127.0.0.1:8735/health && echo
echo "已安装：systemctl status feishu-bridge / journalctl -u feishu-bridge -f"
