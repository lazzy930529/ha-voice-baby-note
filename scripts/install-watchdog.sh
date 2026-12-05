#!/usr/bin/env bash
# 安装看门狗：每 2 分钟检查飞书桥 + HA 容器，掉线自动拉起
# 用法：bash scripts/install-watchdog.sh      （不需要 sudo）
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.baby.watchdog"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"

chmod +x "$REPO/scripts/watchdog.sh"
mkdir -p "$HOME/Library/LaunchAgents"

cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$REPO/scripts/watchdog.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StartInterval</key>
    <integer>120</integer>
    <key>StandardOutPath</key>
    <string>$REPO/.watchdog.stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$REPO/.watchdog.stdout.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>TZ</key><string>Asia/Shanghai</string>
        <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
</dict>
</plist>
EOF
chmod 644 "$PLIST"

launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST"
launchctl enable "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true

echo "已安装 $LABEL"
echo "  配置：$PLIST"
echo "  脚本：$REPO/scripts/watchdog.sh"
echo "  日志：$REPO/.watchdog.log"
launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | grep -E '^\s*(state|program)' | head -3 || true
