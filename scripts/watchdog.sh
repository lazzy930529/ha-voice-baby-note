#!/bin/bash
# 喂养系统看门狗：每 2 分钟检查飞书桥与 HA 容器，掉了就拉起来
# 由 com.baby.watchdog.plist 定时调用，也可手动执行：bash scripts/watchdog.sh
set -u

BRIDGE="${BRIDGE:-http://127.0.0.1:8735/health}"
REPO="${REPO:-/Users/lwpc/ha-voice-baby-note}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.mac.yml}"
BRIDGE_LABEL="${BRIDGE_LABEL:-com.baby.feishu-bridge}"
CONTAINER="${CONTAINER:-ha-baby}"
UID_NUM="$(id -u)"
LOG="$REPO/.watchdog.log"

log() { echo "$(date '+%F %T') $*" >>"$LOG"; }

notify() {  # 静音系统通知，不打扰宝宝
  /usr/bin/osascript -e "display notification \"$1\" with title \"喂养系统\"" >/dev/null 2>&1
}

find_docker() {
  for p in "$(command -v docker 2>/dev/null)" \
           /usr/local/bin/docker /opt/homebrew/bin/docker \
           /Applications/Docker.app/Contents/Resources/bin/docker; do
    [ -n "$p" ] && [ -x "$p" ] && { echo "$p"; return 0; }
  done
  return 1
}

# ---------- 1. 飞书桥 ----------
if ! /usr/bin/curl -fsS -m 5 "$BRIDGE" >/dev/null 2>&1; then
  log "桥无响应 → kickstart"
  /bin/launchctl kickstart -k "gui/$UID_NUM/$BRIDGE_LABEL" >>"$LOG" 2>&1
  sleep 12
  if /usr/bin/curl -fsS -m 5 "$BRIDGE" >/dev/null 2>&1; then
    log "桥已恢复"
    notify "飞书桥掉线，已自动重启恢复"
  else
    log "桥仍无响应，需人工检查"
    notify "飞书桥掉线且自动重启失败，请检查"
  fi
fi

# ---------- 2. HA 容器 ----------
DOCKER="$(find_docker)" || { log "找不到 docker 命令，跳过 HA 检查"; exit 0; }

# 2a. Docker 守护进程
if ! "$DOCKER" info >/dev/null 2>&1; then
  log "Docker 守护进程未运行 → 启动 Docker Desktop"
  /usr/bin/open -a Docker
  for _ in $(seq 1 30); do
    sleep 3
    "$DOCKER" info >/dev/null 2>&1 && break
  done
fi

if ! "$DOCKER" info >/dev/null 2>&1; then
  log "Docker Desktop 90 秒内未就绪"
  notify "Docker Desktop 启动超时，HA 未恢复"
  exit 0
fi

# 2b. 容器
if ! "$DOCKER" ps --format '{{.Names}}' 2>/dev/null | /usr/bin/grep -qx "$CONTAINER"; then
  log "HA 容器未运行 → compose up -d"
  ( cd "$REPO" && "$DOCKER" compose -f "$COMPOSE_FILE" up -d ) >>"$LOG" 2>&1
  sleep 10
  if "$DOCKER" ps --format '{{.Names}}' 2>/dev/null | /usr/bin/grep -qx "$CONTAINER"; then
    log "HA 容器已拉起"
    notify "HA 容器曾停止，已自动拉起"
  else
    log "HA 容器启动失败"
    notify "HA 容器启动失败，请检查"
  fi
fi

# ---------- 3. 小智 MCP 服务 ----------
XZ_LABEL="${XZ_LABEL:-com.baby.xiaozhi-mcp}"
XZ_CNT="$(/bin/ps -ax -o command | /usr/bin/grep -c '[x]iaozhi_mcp.py')"
if [ "$XZ_CNT" = "0" ]; then
  log "小智服务没在跑 → kickstart"
  /bin/launchctl kickstart -k "gui/$UID_NUM/$XZ_LABEL" >>"$LOG" 2>&1
elif [ "$XZ_CNT" -gt 1 ]; then
  log "发现 $XZ_CNT 个小智进程（同 token 会被云端分散派发，可能丢记录）：$(/bin/ps -ax -o pid=,command= | /usr/bin/grep '[x]iaozhi_mcp.py' | tr '\n' ' ')"
  notify "检测到多个小智进程，可能丢记录"
fi

# 日志超过 2000 行时截断
if [ -f "$LOG" ] && [ "$(wc -l <"$LOG")" -gt 2000 ]; then
  tail -n 500 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
