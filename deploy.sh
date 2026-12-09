#!/usr/bin/env bash
# ============================================================================
# TeleMemo Hub — Linux 服务器一键部署 / 更新 / 替换恢复脚本
# 用法:
#   一键安装或启动:   bash deploy.sh
#   免交互一键部署:   TELEGRAM_BOT_TOKEN="xxx" TELEGRAM_CHAT_ID="8300431826" bash deploy.sh
#   带备份一键换服:   bash deploy.sh --restore ./tele-memo-backup.json
#   从GitHub拉取更新: bash deploy.sh update
#   查看运行状态:     bash deploy.sh status
#   查看实时日志:     bash deploy.sh logs
#   卸载服务:         bash deploy.sh uninstall
# ============================================================================

set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE_NAME="telememo"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

cd "$APP_DIR"

ACTION="${1:-install}"

if [ "$ACTION" = "status" ]; then
  systemctl status "$SERVICE_NAME" --no-pager
  exit 0
fi

if [ "$ACTION" = "logs" ]; then
  journalctl -u "$SERVICE_NAME" -f -n 80
  exit 0
fi

if [ "$ACTION" = "update" ]; then
  echo "🔄 正在从 GitHub 拉取最新代码..."
  git pull
  if systemctl list-unit-files | grep -q "^${SERVICE_NAME}.service"; then
    sudo systemctl restart "$SERVICE_NAME"
    echo "✅ 服务已重启并完成热更新！(本地数据与 .env 配置完好保留)"
  else
    echo "✅ 代码已更新。"
  fi
  exit 0
fi

if [ "$ACTION" = "uninstall" ]; then
  echo "🗑 正在停止并移除 systemd 服务 (${SERVICE_NAME})..."
  sudo systemctl stop "$SERVICE_NAME" 2>/dev/null || true
  sudo systemctl disable "$SERVICE_NAME" 2>/dev/null || true
  sudo rm -f "$SERVICE_FILE"
  sudo systemctl daemon-reload
  echo "✅ 服务已移除（数据文件仍安全保留在 ${APP_DIR}/data 目录）。"
  exit 0
fi

# 检查 Python3
if ! command -v python3 >/dev/null 2>&1; then
  echo "⚙️ 未检测到 python3，正在尝试自动安装..."
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y python3
  elif command -v yum >/dev/null 2>&1; then
    sudo yum install -y python3
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y python3
  elif command -v apk >/dev/null 2>&1; then
    sudo apk add --no-cache python3
  else
    echo "❌ 请先手动安装 Python 3.8+ 后重试。"
    exit 1
  fi
fi

PYTHON_BIN="$(command -v python3)"
echo "✅ 检测到 Python: $($PYTHON_BIN --version)"

# 处理 --restore 参数
RESTORE_PATH=""
if [ "$1" = "--restore" ] && [ -n "$2" ]; then
  RESTORE_PATH="$2"
fi

# 生成或更新 .env 配置
if [ ! -f "$APP_DIR/.env" ]; then
  echo "📝 首次部署，正在生成 .env 配置文件..."
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"

  if [ -z "$TELEGRAM_BOT_TOKEN" ] && [ -z "$RESTORE_PATH" ]; then
    read -r -p "请输入 Telegram Bot Token: " TELEGRAM_BOT_TOKEN
  fi
  if [ -z "$TELEGRAM_CHAT_ID" ] && [ -z "$RESTORE_PATH" ]; then
    read -r -p "请输入你的 Telegram 账号 ID (如 8300431826): " TELEGRAM_CHAT_ID
  fi
  if [ -z "$PORT" ]; then
    PORT="8080"
  fi
fi

# 如果命令行传入了环境变量，写入 .env
python3 - <<EOF
from pathlib import Path
import os

from core.config import config

updates = {}
for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "PORT", "WEB_PASSWORD", "TZ_OFFSET", "TELEGRAM_PROXY"):
    v = os.environ.get(k)
    if v is not None and v.strip() != "":
        updates[k] = v.strip()
if updates:
    config.update(updates)
EOF

# 如果指定了备份文件，一键导入恢复
if [ -n "$RESTORE_PATH" ]; then
  echo "📦 正在从备份文件一键恢复数据与配置: $RESTORE_PATH"
  "$PYTHON_BIN" "$APP_DIR/app.py" --restore "$RESTORE_PATH"
fi

# 配置 systemd 开机自启守护服务
if command -v systemctl >/dev/null 2>&1 && [ -d "/etc/systemd/system" ]; then
  RUN_USER="${SUDO_USER:-$(whoami)}"
  echo "⚙️ 正在注册 systemd 守护服务 (${SERVICE_NAME}.service)..."
  sudo tee "$SERVICE_FILE" >/dev/null <<UNIT
[Unit]
Description=TeleMemo Hub - Personal Memo & Event Reminder Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${PYTHON_BIN} ${APP_DIR}/app.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
UNIT

  sudo systemctl daemon-reload
  sudo systemctl enable "$SERVICE_NAME"
  sudo systemctl restart "$SERVICE_NAME"

  PORT_VAL=$(grep -E '^PORT=' "$APP_DIR/.env" | cut -d'=' -f2 | tr -d ' "\r' || echo "8080")
  [ -z "$PORT_VAL" ] && PORT_VAL="8080"
  SERVER_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
  [ -z "$SERVER_IP" ] && SERVER_IP="你的服务器IP"

  echo "============================================================"
  echo "🎉 TeleMemo Hub 一键部署成功并已设为开机自启！"
  echo "🌐 访问地址: http://${SERVER_IP}:${PORT_VAL}"
  echo "📌 常用命令:"
  echo "   查看状态: bash deploy.sh status"
  echo "   查看日志: bash deploy.sh logs"
  echo "   拉取更新: bash deploy.sh update"
  echo "============================================================"
else
  echo "⚠️ 当前环境不支持 systemd，将在前台直接启动（也可使用 nohup python3 app.py & 后台运行）："
  exec "$PYTHON_BIN" "$APP_DIR/app.py"
fi
