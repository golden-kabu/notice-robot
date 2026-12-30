#!/usr/bin/env bash
# ==============================================================================
# TeleBot Fleet Manager — Linux 内核级沙箱多机器人隔离部署器
# 专为轻量 VPS (如 Evoxt 512MB RAM / 5GB Disk Debian 12) 深度优化
#
# 隔离原理 (与 Docker 同源的 Linux 内核机制，但 0 守护进程内存开销、0 镜像磁盘膨胀):
#   1. 独立系统用户隔离 (UID/GID): 每个机器人拥有专属无登录权限用户 bot_<name>
#   2. 挂载命名空间隔离 (Mount Namespace): ProtectSystem=strict 全盘只读 + ProtectHome=yes 隐藏 /root
#   3. 专属加密级数据沙箱: /var/lib/bot-fleet/<name> 权限 0700，跨机器人物理不可读写
#   4. 内核权限剥离: CapabilityBoundingSet= 清空全部特权 + NoNewPrivileges + PrivateTmp
#   5. Cgroups v2 资源硬限: 限制单机器人最大内存 (64M~96M) 与 CPU，单 Bot 异常绝不拖垮整机
#
# 用法:
#   初始化服务器底座(Swap+日志限额):  bash fleet.sh init
#   部署/迁移 MemoRobot:             bash fleet.sh deploy memorobot
#   部署 NodeSeek 双向传话机器人:     bash fleet.sh deploy nodeseek
#   接入任意第3/4个新 Python 机器人:  bash fleet.sh create <名称> <代码目录> [入口py]
#   查看所有机器人隔离状态与内存占用: bash fleet.sh status
#   从 GitHub 一键热更新全部机器人:   bash fleet.sh update
#   查看某个机器人实时日志:           bash fleet.sh logs <memorobot|nodeseek|名称>
#   重启/停止/移除某个机器人:         bash fleet.sh <restart|stop|remove> <名称>
# ==============================================================================

set -e

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
FLEET_CODE_ROOT="/opt/bot-fleet"
FLEET_SRC_DIR="${FLEET_CODE_ROOT}/src"
FLEET_CUSTOM_DIR="${FLEET_CODE_ROOT}/custom"
FLEET_DATA_ROOT="/var/lib/bot-fleet"

if [ "$(id -u)" -ne 0 ]; then
  echo "❌ 请使用 root 用户执行此脚本（或前面加 sudo）"
  exit 1
fi

ensure_python() {
  if ! command -v python3 >/dev/null 2>&1; then
    echo "⚙️ 正在安装 python3..."
    apt-get update && apt-get install -y python3
  fi
}

sync_repo_code() {
  mkdir -p "$FLEET_SRC_DIR" "$FLEET_CUSTOM_DIR" "$FLEET_DATA_ROOT"
  chmod 0755 "$FLEET_CODE_ROOT" "$FLEET_SRC_DIR" "$FLEET_CUSTOM_DIR"
  # 0711 允许子进程穿过父目录进入自己的目录，但禁止列出有哪些其他机器人目录
  chmod 0711 "$FLEET_DATA_ROOT"

  # 同步只读运行源码到 /opt/bot-fleet/src（排除本地 .env / data / .git）
  rm -rf "${FLEET_SRC_DIR}/core" "${FLEET_SRC_DIR}/static" "${FLEET_SRC_DIR}/nodeseek_relay" "${FLEET_SRC_DIR}/vps_probe" "${FLEET_SRC_DIR}/friend_monitor"
  cp -r "${REPO_DIR}/core" "${FLEET_SRC_DIR}/core"
  cp -r "${REPO_DIR}/static" "${FLEET_SRC_DIR}/static"
  cp -r "${REPO_DIR}/nodeseek_relay" "${FLEET_SRC_DIR}/nodeseek_relay"
  cp -r "${REPO_DIR}/vps_probe" "${FLEET_SRC_DIR}/vps_probe"
  cp -r "${REPO_DIR}/friend_monitor" "${FLEET_SRC_DIR}/friend_monitor"
  rm -rf "${FLEET_SRC_DIR}/nodeseek_relay/data" "${FLEET_SRC_DIR}/nodeseek_relay/.env"
  rm -rf "${FLEET_SRC_DIR}/vps_probe/data" "${FLEET_SRC_DIR}/vps_probe/.env"
  rm -rf "${FLEET_SRC_DIR}/friend_monitor/data" "${FLEET_SRC_DIR}/friend_monitor/.env"
  cp "${REPO_DIR}/app.py" "${FLEET_SRC_DIR}/app.py"
  cp "${REPO_DIR}/.env.example" "${FLEET_SRC_DIR}/.env.example"

  chown -R root:root "$FLEET_SRC_DIR"
  chmod -R u=rwX,go=rX "$FLEET_SRC_DIR"
}

create_isolated_user_and_dir() {
  local bot_name="$1"
  local sys_user="bot_${bot_name}"
  local data_dir="${FLEET_DATA_ROOT}/${bot_name}"

  if ! id "$sys_user" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$sys_user"
  fi

  mkdir -p "$data_dir"
  chown -R "${sys_user}:${sys_user}" "$data_dir"
  chmod 0700 "$data_dir"
}

write_sandbox_service() {
  local bot_name="$1"
  local desc="$2"
  local work_dir="$3"
  local exec_cmd="$4"
  local mem_high="$5"
  local mem_max="$6"
  local sys_user="bot_${bot_name}"
  local data_dir="${FLEET_DATA_ROOT}/${bot_name}"
  local svc_file="/etc/systemd/system/bot-${bot_name}.service"

  cat >"$svc_file" <<UNIT
[Unit]
Description=Isolated TeleBot [${bot_name}] - ${desc}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${sys_user}
Group=${sys_user}
WorkingDirectory=${work_dir}
Environment=PYTHONUNBUFFERED=1
Environment=BOT_DATA_DIR=${data_dir}
Environment=BOT_ENV_FILE=${data_dir}/.env
ExecStart=${exec_cmd}
Restart=always
RestartSec=5

# --- Linux 内核级命名空间与权限沙箱隔离 ---
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
CapabilityBoundingSet=
AmbientCapabilities=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
ReadWritePaths=${data_dir}

# --- Cgroups v2 内存与 CPU 隔离硬限 ---
MemoryAccounting=yes
MemoryHigh=${mem_high}
MemoryMax=${mem_max}
CPUAccounting=yes
CPUQuota=50%

[Install]
WantedBy=multi-user.target
UNIT

  systemctl daemon-reload
  systemctl enable "bot-${bot_name}.service" >/dev/null
  systemctl restart "bot-${bot_name}.service"
}

cmd_init() {
  echo "🔧 正在为轻量 VPS (Debian/Ubuntu) 初始化多机器人隔离底座..."
  ensure_python
  sync_repo_code

  # 1. 针对 512MB 小内存自动配置 512MB Swap 防突发内存溢出（兼顾 5GB 小硬盘余量）
  if [ "$(swapon --show | wc -l)" -eq 0 ]; then
    FREE_MB=$(df -BM / | awk 'NR==2 {gsub("M","",$4); print $4}')
    if [ "${FREE_MB:-0}" -gt 1200 ]; then
      echo "💾 检测到当前无 Swap，正在创建 512MB 虚拟内存保护 0.5GB 内存主机..."
      if ! fallocate -l 512M /swapfile 2>/dev/null; then
        dd if=/dev/zero of=/swapfile bs=1M count=512 status=none
      fi
      chmod 600 /swapfile
      mkswap /swapfile >/dev/null
      swapon /swapfile
      if ! grep -q '/swapfile' /etc/fstab; then
        echo '/swapfile none swap sw 0 0' >>/etc/fstab
      fi
      sysctl -w vm.swappiness=10 >/dev/null 2>&1 || true
      echo "vm.swappiness=10" >/etc/sysctl.d/99-bot-fleet.conf
      echo "✅ 512MB Swap 已启用 (swappiness=10)"
    else
      echo "⚠️ 磁盘剩余不足 1.2GB，跳过自动创建 Swap。"
    fi
  else
    echo "✅ Swap 已存在，无需重复创建"
  fi

  # 2. 限制 systemd 日志体积上限为 40MB，防止长期运行撑满 5GB 硬盘
  mkdir -p /etc/systemd/journald.conf.d
  cat >/etc/systemd/journald.conf.d/bot-fleet-limit.conf <<JEOF
[Journal]
SystemMaxUse=40M
SystemKeepFree=500M
MaxRetentionSec=14day
JEOF
  systemctl restart systemd-journald || true
  echo "✅ 系统日志容量上限已锁定为 40MB（保护 5GB 存储空间）"
  echo "✅ 隔离目录与源码底座初始化完成！"
}

cmd_deploy_memorobot() {
  ensure_python
  sync_repo_code
  create_isolated_user_and_dir "memorobot"

  local data_dir="${FLEET_DATA_ROOT}/memorobot"
  local env_file="${data_dir}/.env"
  local sys_user="bot_memorobot"

  # 停止可能在同一台机器上旧版非隔离部署的 telememo.service 避免端口冲突
  if systemctl is-active --quiet telememo.service 2>/dev/null; then
    echo "🔄 检测到旧版 telememo.service，正在平滑迁移旧数据到隔离沙箱..."
    systemctl stop telememo.service || true
    systemctl disable telememo.service || true
    if [ -f "${REPO_DIR}/data/hub.db" ] && [ ! -f "${data_dir}/hub.db" ]; then
      cp "${REPO_DIR}/data/hub.db" "${data_dir}/hub.db"
    fi
    if [ -f "${REPO_DIR}/.env" ] && [ ! -f "$env_file" ]; then
      cp "${REPO_DIR}/.env" "$env_file"
    fi
  fi

  if [ ! -f "$env_file" ]; then
    [ -z "$TELEGRAM_BOT_TOKEN" ] && read -r -p "请输入 MemoRobot 的 TELEGRAM_BOT_TOKEN: " TELEGRAM_BOT_TOKEN
    [ -z "$TELEGRAM_CHAT_ID" ] && read -r -p "请输入你的 Telegram 账号 ID (如 8300431826): " TELEGRAM_CHAT_ID
    [ -z "$WEB_PASSWORD" ] && read -r -p "请设置网页访问密码 (推荐设置，回车留空则免密): " WEB_PASSWORD
    PORT="${PORT:-8080}"
    TZ_OFFSET="${TZ_OFFSET:-8}"

    cat >"$env_file" <<EOF
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}
HOST=0.0.0.0
PORT=${PORT}
WEB_PASSWORD=${WEB_PASSWORD}
TZ_OFFSET=${TZ_OFFSET}
TELEGRAM_PROXY=${TELEGRAM_PROXY:-}
EOF
  else
    # 若命令行显式传入了新环境变量则更新
    [ -n "$TELEGRAM_BOT_TOKEN" ] && sed -i "s|^TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN}|" "$env_file"
    [ -n "$TELEGRAM_CHAT_ID" ] && sed -i "s|^TELEGRAM_CHAT_ID=.*|TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}|" "$env_file"
    [ -n "$WEB_PASSWORD" ] && sed -i "s|^WEB_PASSWORD=.*|WEB_PASSWORD=${WEB_PASSWORD}|" "$env_file"
    [ -n "$PORT" ] && sed -i "s|^PORT=.*|PORT=${PORT}|" "$env_file"
  fi

  chown -R "${sys_user}:${sys_user}" "$data_dir"
  chmod 0600 "$env_file"

  # 支持 --restore 备份文件直接恢复
  if [ "$1" = "--restore" ] && [ -n "$2" ]; then
    echo "📦 正在导入备份文件到 MemoRobot 隔离沙箱: $2"
    BOT_DATA_DIR="$data_dir" BOT_ENV_FILE="$env_file" python3 "${FLEET_SRC_DIR}/app.py" --restore "$2"
    chown -R "${sys_user}:${sys_user}" "$data_dir"
  fi

  local py_bin
  py_bin="$(command -v python3)"
  write_sandbox_service \
    "memorobot" \
    "TeleMemo Hub (Memos, Encrypted Transfer, Recurring Events, Savings & Web UI)" \
    "$FLEET_SRC_DIR" \
    "${py_bin} ${FLEET_SRC_DIR}/app.py" \
    "160M" \
    "256M"

  local port_val
  port_val=$(grep -E '^PORT=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || echo "8080")
  if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow "${port_val}/tcp" >/dev/null 2>&1 || true
  fi

  local ip_val
  ip_val=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "============================================================"
  echo "✅ [bot-memorobot] 已在独立内核沙箱中启动！(专属用户: bot_memorobot)"
  echo "🌐 网页访问地址: http://${ip_val:-你的服务器IP}:${port_val:-8080}"
  echo "📂 隔离数据目录: ${data_dir} (权限 0700)"
  echo "============================================================"
}

cmd_deploy_nodeseek() {
  ensure_python
  sync_repo_code
  create_isolated_user_and_dir "nodeseek"

  local data_dir="${FLEET_DATA_ROOT}/nodeseek"
  local env_file="${data_dir}/.env"
  local sys_user="bot_nodeseek"

  if [ ! -f "$env_file" ]; then
    echo "📡 配置 NodeSeek 个人简介双向传话机器人"
    [ -z "$RELAY_BOT_TOKEN" ] && read -r -p "请输入在 @BotFather 新建的传话机器人 Token: " RELAY_BOT_TOKEN
    [ -z "$OWNER_CHAT_ID" ] && read -r -p "请输入接收传话的主人 Telegram ID [默认 8300431826]: " OWNER_CHAT_ID
    OWNER_CHAT_ID="${OWNER_CHAT_ID:-8300431826}"
    TZ_OFFSET="${TZ_OFFSET:-8}"

    cat >"$env_file" <<EOF
RELAY_BOT_TOKEN=${RELAY_BOT_TOKEN}
OWNER_CHAT_ID=${OWNER_CHAT_ID}
TZ_OFFSET=${TZ_OFFSET}
TELEGRAM_PROXY=${TELEGRAM_PROXY:-}
EOF
  else
    [ -n "$RELAY_BOT_TOKEN" ] && sed -i "s|^RELAY_BOT_TOKEN=.*|RELAY_BOT_TOKEN=${RELAY_BOT_TOKEN}|" "$env_file"
    [ -n "$OWNER_CHAT_ID" ] && sed -i "s|^OWNER_CHAT_ID=.*|OWNER_CHAT_ID=${OWNER_CHAT_ID}|" "$env_file"
  fi

  chown -R "${sys_user}:${sys_user}" "$data_dir"
  chmod 0600 "$env_file"

  local py_bin
  py_bin="$(command -v python3)"
  write_sandbox_service \
    "nodeseek" \
    "NodeSeek Bio Bi-directional PM Relay Bot" \
    "${FLEET_SRC_DIR}/nodeseek_relay" \
    "${py_bin} ${FLEET_SRC_DIR}/nodeseek_relay/bot.py" \
    "48M" \
    "64M"

  # 尝试获取机器人用户名方便用户直接复制到 NodeSeek 简介
  local tok_val
  tok_val=$(grep -E '^RELAY_BOT_TOKEN=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r')
  local bot_uname=""
  if [ -n "$tok_val" ]; then
    bot_uname=$(python3 -c "
import json, urllib.request
try:
    r = json.loads(urllib.request.urlopen('https://api.telegram.org/bot${tok_val}/getMe', timeout=8).read().decode())
    print(r.get('result', {}).get('username', ''))
except Exception:
    pass
")
  fi

  echo "============================================================"
  echo "✅ [bot-nodeseek] 双向传话机器人已在独立内核沙箱中启动！(专属用户: bot_nodeseek)"
  echo "📂 隔离数据目录: ${data_dir} (权限 0700，与 memorobot 完全物理隔离)"
  if [ -n "$bot_uname" ]; then
    echo "🔗 推荐直接复制此链接挂到你的 NodeSeek 个人简介 / 签名档："
    echo "   https://t.me/${bot_uname}?start=nodeseek"
  fi
  echo "💡 现在去 Telegram 给你的传话机器人发一条 /help 即可打开主人管理面板！"
  echo "============================================================"
}

cmd_deploy_vpsprobe() {
  ensure_python
  sync_repo_code
  create_isolated_user_and_dir "vpsprobe"

  local data_dir="${FLEET_DATA_ROOT}/vpsprobe"
  local env_file="${data_dir}/.env"
  local sys_user="bot_vpsprobe"

  if [ ! -f "$env_file" ]; then
    echo "📡 配置 TeleProbe 多 VPS 实时探针面板 + Telegram 异常告警机器人"
    [ -z "$PROBE_BOT_TOKEN" ] && read -r -p "请输入在 @BotFather 新建的探针机器人 Token: " PROBE_BOT_TOKEN
    [ -z "$OWNER_CHAT_ID" ] && read -r -p "请输入接收告警的主人 Telegram ID [默认 8300431826]: " OWNER_CHAT_ID
    [ -z "$ADMIN_PASSWORD" ] && read -r -p "请设置探针面板管理员密码 (必填推荐): " ADMIN_PASSWORD
    OWNER_CHAT_ID="${OWNER_CHAT_ID:-8300431826}"
    PORT="${PORT:-8081}"
    PUBLIC_VIEW="${PUBLIC_VIEW:-1}"
    TZ_OFFSET="${TZ_OFFSET:-8}"

    cat >"$env_file" <<EOF
PROBE_BOT_TOKEN=${PROBE_BOT_TOKEN}
OWNER_CHAT_ID=${OWNER_CHAT_ID}
HOST=0.0.0.0
PORT=${PORT}
ADMIN_PASSWORD=${ADMIN_PASSWORD}
PUBLIC_VIEW=${PUBLIC_VIEW}
PUBLIC_URL=${PUBLIC_URL:-}
TZ_OFFSET=${TZ_OFFSET}
TELEGRAM_PROXY=${TELEGRAM_PROXY:-}
OFFLINE_SECONDS=90
ALERT_CPU_PCT=90
ALERT_MEM_PCT=90
ALERT_DISK_PCT=88
ALERT_TRAFFIC_PCT=85
ALERT_COOLDOWN_MIN=30
EOF
  else
    [ -n "$PROBE_BOT_TOKEN" ] && sed -i "s|^PROBE_BOT_TOKEN=.*|PROBE_BOT_TOKEN=${PROBE_BOT_TOKEN}|" "$env_file"
    [ -n "$OWNER_CHAT_ID" ] && sed -i "s|^OWNER_CHAT_ID=.*|OWNER_CHAT_ID=${OWNER_CHAT_ID}|" "$env_file"
    [ -n "$ADMIN_PASSWORD" ] && sed -i "s|^ADMIN_PASSWORD=.*|ADMIN_PASSWORD=${ADMIN_PASSWORD}|" "$env_file"
    [ -n "$PORT" ] && sed -i "s|^PORT=.*|PORT=${PORT}|" "$env_file"
  fi

  chown -R "${sys_user}:${sys_user}" "$data_dir"
  chmod 0600 "$env_file"

  local py_bin
  py_bin="$(command -v python3)"
  write_sandbox_service \
    "vpsprobe" \
    "TeleProbe Multi-VPS Status Wall & Telegram Alert Bot" \
    "${FLEET_SRC_DIR}" \
    "${py_bin} ${FLEET_SRC_DIR}/vps_probe/app.py" \
    "72M" \
    "96M"

  local port_val
  port_val=$(grep -E '^PORT=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || echo "8081")
  if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow "${port_val}/tcp" >/dev/null 2>&1 || true
  fi

  local ip_val
  ip_val=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "============================================================"
  echo "✅ [bot-vpsprobe] VPS 探针面板与告警机器人已在第 3 个独立沙箱启动！(专属用户: bot_vpsprobe)"
  echo "🌐 探针看板地址: http://${ip_val:-你的服务器IP}:${port_val:-8081}"
  echo "📂 隔离数据目录: ${data_dir} (权限 0700，与前两个机器人物理隔离)"
  echo "💡 打开探针网页点击「➕ 添加小鸡」，复制一行命令到你的其他 VPS 即可接入实时监控！"
  echo "============================================================"
}

cmd_deploy_friendguard() {
  ensure_python
  sync_repo_code
  create_isolated_user_and_dir "friendguard"

  local data_dir="${FLEET_DATA_ROOT}/friendguard"
  local env_file="${data_dir}/.env"
  local sys_user="bot_friendguard"
  local shown_pwd=""

  if [ ! -f "$env_file" ]; then
    echo "🛡️ 配置 FriendGuard 好友代理流量与在线时长监控面板"
    ADMIN_USERNAME="${ADMIN_USERNAME:-admin}"
    if [ -z "$ADMIN_PASSWORD" ]; then
      if [ -t 0 ]; then
        read -r -p "请设置管理员登录密码 (回车则自动生成随机强密码): " ADMIN_PASSWORD
      fi
      if [ -z "$ADMIN_PASSWORD" ]; then
        ADMIN_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')
      fi
    fi
    shown_pwd="$ADMIN_PASSWORD"
    if [ -z "$AGENT_TOKEN" ]; then
      AGENT_TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
    fi
    PORT="${PORT:-8082}"
    NODE_ID="${NODE_ID:-DMIT-LAX-ProTiny}"
    NODE_IP="${NODE_IP:-179.253.229.194}"
    TZ_OFFSET="${TZ_OFFSET:-8}"

    cat >"$env_file" <<EOF
HOST=0.0.0.0
PORT=${PORT}
ADMIN_USERNAME=${ADMIN_USERNAME}
ADMIN_PASSWORD=${ADMIN_PASSWORD}
AGENT_TOKEN=${AGENT_TOKEN}
NODE_ID=${NODE_ID}
NODE_IP=${NODE_IP}
LANDING_NOTE=LA ISP (Gemini App / Muse App 专线)
RATE_LIMIT_TEXT=~32 Mbps
TZ_OFFSET=${TZ_OFFSET}
PUBLIC_URL=${PUBLIC_URL:-}
EOF
  else
    [ -n "$PORT" ] && sed -i "s|^PORT=.*|PORT=${PORT}|" "$env_file"
    [ -n "$PUBLIC_URL" ] && sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=${PUBLIC_URL}|" "$env_file"
    [ -n "$NODE_ID" ] && sed -i "s|^NODE_ID=.*|NODE_ID=${NODE_ID}|" "$env_file"
    [ -n "$NODE_IP" ] && sed -i "s|^NODE_IP=.*|NODE_IP=${NODE_IP}|" "$env_file"
  fi

  chown -R "${sys_user}:${sys_user}" "$data_dir"
  chmod 0600 "$env_file"

  local py_bin
  py_bin="$(command -v python3)"
  write_sandbox_service \
    "friendguard" \
    "FriendGuard Proxy Traffic & Online Duration Monitor" \
    "${FLEET_SRC_DIR}" \
    "${py_bin} ${FLEET_SRC_DIR}/friend_monitor/app.py" \
    "64M" \
    "96M"

  # 等待 1 秒让服务完成首次 .env 密码哈希升级
  sleep 1

  local port_val
  port_val=$(grep -E '^PORT=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || echo "8082")
  if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow "${port_val}/tcp" >/dev/null 2>&1 || true
  fi

  local ip_val
  ip_val=$(curl -4 -fsS --max-time 4 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')
  local pub_val
  pub_val=$(grep -E '^PUBLIC_URL=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || true)
  local access_url="${pub_val:-http://${ip_val:-你的服务器IP}:${port_val:-8082}}"
  local adm_user
  adm_user=$(grep -E '^ADMIN_USERNAME=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || echo "admin")

  echo "============================================================"
  echo "✅ [bot-friendguard] 好友代理流量与在线时长监控面板已启动！(专属用户: bot_friendguard)"
  echo "🌐 面板访问地址: ${access_url}"
  echo "👤 管理员账号  : ${adm_user}"
  if [ -n "$shown_pwd" ]; then
    echo "🔑 初始登录密码: ${shown_pwd} (已自动转存为 PBKDF2 强哈希)"
  fi
  echo "📂 隔离数据目录: ${data_dir} (权限 0700)"
  echo "============================================================"
  echo ""
  su -s /bin/sh "$sys_user" -c "BOT_DATA_DIR='${data_dir}' BOT_ENV_FILE='${env_file}' '${py_bin}' '${FLEET_SRC_DIR}/friend_monitor/app.py' --print-scripts '${access_url}'"
}

cmd_create_custom() {
  local raw_name="$1"
  local src_path="$2"
  local entry_py="${3:-bot.py}"

  if [ -z "$raw_name" ] || [ -z "$src_path" ]; then
    echo "用法: bash fleet.sh create <机器人英文短名> <机器人代码目录> [入口文件名,默认bot.py]"
    exit 1
  fi

  local bot_name
  bot_name=$(echo "$raw_name" | tr -cd 'a-z0-9_')
  if [ -z "$bot_name" ]; then
    echo "❌ 机器人名称请使用小写英文字母或数字"
    exit 1
  fi
  if [ ! -f "${src_path}/${entry_py}" ]; then
    echo "❌ 找不到入口文件: ${src_path}/${entry_py}"
    exit 1
  fi

  ensure_python
  mkdir -p "${FLEET_CUSTOM_DIR}/${bot_name}"
  cp -r "${src_path}/." "${FLEET_CUSTOM_DIR}/${bot_name}/"
  chown -R root:root "${FLEET_CUSTOM_DIR}/${bot_name}"
  chmod -R u=rwX,go=rX "${FLEET_CUSTOM_DIR}/${bot_name}"

  create_isolated_user_and_dir "$bot_name"
  local data_dir="${FLEET_DATA_ROOT}/${bot_name}"
  if [ -f "${src_path}/.env" ] && [ ! -f "${data_dir}/.env" ]; then
    cp "${src_path}/.env" "${data_dir}/.env"
    chown "bot_${bot_name}:bot_${bot_name}" "${data_dir}/.env"
    chmod 0600 "${data_dir}/.env"
  fi

  local py_bin
  py_bin="$(command -v python3)"
  write_sandbox_service \
    "$bot_name" \
    "Custom Isolated Telegram Bot (${bot_name})" \
    "${FLEET_CUSTOM_DIR}/${bot_name}" \
    "${py_bin} ${FLEET_CUSTOM_DIR}/${bot_name}/${entry_py}" \
    "64M" \
    "96M"

  echo "✅ 自定义机器人 [bot-${bot_name}] 已部署到独立隔离沙箱！"
  echo "📂 专属可写数据与配置目录: ${data_dir}"
}

cmd_status() {
  echo "======================================================================"
  echo "🖥  服务器资源概览 (Evoxt 轻量主机监控)"
  echo "----------------------------------------------------------------------"
  free -h | awk 'NR==1{print "   类型        总计     已用     空闲     可用"} NR==2{printf "   物理内存:  %-8s %-8s %-8s %-8s\n",$2,$3,$4,$7} NR==3{printf "   Swap交换:  %-8s %-8s %-8s\n",$2,$3,$4}'
  df -h / | awk 'NR==2{printf "   系统硬盘:  总计 %-6s 已用 %-6s 剩余 %-6s (使用率 %s)\n",$2,$3,$4,$5}'
  echo "======================================================================"
  echo "🤖 已部署的隔离机器人沙箱列表"
  echo "----------------------------------------------------------------------"
  printf "%-18s %-16s %-10s %-14s\n" "服务名" "隔离用户" "运行状态" "实时内存占用"
  echo "----------------------------------------------------------------------"

  local found=0
  for unit_path in /etc/systemd/system/bot-*.service; do
    [ -e "$unit_path" ] || continue
    found=1
    local svc
    svc=$(basename "$unit_path" .service)
    local bname="${svc#bot-}"
    local state
    state=$(systemctl is-active "$svc" 2>/dev/null || echo "inactive")
    local mem_bytes
    mem_bytes=$(systemctl show "$svc" --property=MemoryCurrent --value 2>/dev/null || echo "0")
    local mem_str="-"
    if [ -n "$mem_bytes" ] && [ "$mem_bytes" != "[not set]" ] && [ "$mem_bytes" -gt 0 ] 2>/dev/null; then
      mem_str=$(awk -v b="$mem_bytes" 'BEGIN { printf "%.1f MB", b/1048576 }')
    fi
    printf "%-18s %-16s %-10s %-14s\n" "$svc" "bot_${bname}" "$state" "$mem_str"
  done

  if [ "$found" -eq 0 ]; then
    echo "   (暂未部署机器人，请运行 bash fleet.sh deploy memorobot 或 nodeseek)"
  fi
  echo "======================================================================"
}

cmd_https() {
  local domain="$1"
  if [ -z "$domain" ]; then
    echo "用法: bash fleet.sh https <你的域名>"
    echo "示例: bash fleet.sh https memo.example.com"
    echo "前提: 请先将域名的 A 记录解析到本机公网 IP，并放行 80/443 端口。"
    exit 1
  fi

  local env_file="${FLEET_DATA_ROOT}/memorobot/.env"
  local port_val="8080"
  if [ -f "$env_file" ]; then
    port_val=$(grep -E '^PORT=' "$env_file" | cut -d'=' -f2 | tr -d ' "\r' || echo "8080")
  fi

  if ! command -v caddy >/dev/null 2>&1; then
    echo "⚙️ 正在安装 Caddy 自动 HTTPS 反向代理..."
    apt-get update
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    apt-get update && apt-get install -y caddy
  fi

  mkdir -p /etc/caddy
  cat >/etc/caddy/Caddyfile <<CADDY
${domain} {
    encode zstd gzip
    reverse_proxy 127.0.0.1:${port_val} {
        flush_interval -1
    }
}
CADDY

  if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow 80/tcp >/dev/null 2>&1 || true
    ufw allow 443/tcp >/dev/null 2>&1 || true
  fi

  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl restart caddy
  echo "============================================================"
  echo "🔒 自动 HTTPS 已配置完成 (Let's Encrypt TLS 1.3 + SSE 零缓冲)"
  echo "🌐 安全访问地址: https://${domain}"
  echo "💡 提示: 建议同步关闭裸 IP 的 ${port_val} 外网端口或将 HOST 改为 127.0.0.1"
  echo "============================================================"
}

cmd_update() {
  echo "🔄 正在从 GitHub 拉取最新代码..."
  cd "$REPO_DIR" && git pull
  sync_repo_code
  # 自动放宽 memorobot 内存上限至 256M 以支持最高 50MB 加密文件互传
  local memo_unit="/etc/systemd/system/bot-memorobot.service"
  if [ -f "$memo_unit" ] && grep -q '^MemoryMax=96M' "$memo_unit"; then
    sed -i 's|^MemoryHigh=72M|MemoryHigh=160M|; s|^MemoryMax=96M|MemoryMax=256M|' "$memo_unit"
    systemctl daemon-reload
  fi
  for unit_path in /etc/systemd/system/bot-*.service; do
    [ -e "$unit_path" ] || continue
    local svc
    svc=$(basename "$unit_path")
    if systemctl is-active --quiet "$svc"; then
      echo "♻️  正在平滑重启 ${svc}..."
      systemctl restart "$svc"
    fi
  done
  echo "✅ 所有运行中的隔离机器人已完成热更新（各自沙箱数据与密钥完好保留）！"
}

ACTION="${1:-help}"
case "$ACTION" in
  init)
    cmd_init
    ;;
  deploy)
    TARGET="$2"
    shift 2 2>/dev/null || true
    if [ "$TARGET" = "memorobot" ]; then
      cmd_deploy_memorobot "$@"
    elif [ "$TARGET" = "nodeseek" ]; then
      cmd_deploy_nodeseek "$@"
    elif [ "$TARGET" = "vpsprobe" ]; then
      cmd_deploy_vpsprobe "$@"
    elif [ "$TARGET" = "friendguard" ]; then
      cmd_deploy_friendguard "$@"
    else
      echo "❌ 未知内置目标: ${TARGET}（可选: memorobot / nodeseek / vpsprobe / friendguard；自定义机器人请用 create）"
      exit 1
    fi
    ;;
  create)
    cmd_create_custom "$2" "$3" "$4"
    ;;
  status)
    cmd_status
    ;;
  update)
    cmd_update
    ;;
  https)
    cmd_https "$2"
    ;;
  logs)
    [ -z "$2" ] && { echo "用法: bash fleet.sh logs <memorobot|nodeseek|名称>"; exit 1; }
    journalctl -u "bot-${2#bot-}.service" -f -n 80
    ;;
  restart|stop|start)
    [ -z "$2" ] && { echo "用法: bash fleet.sh $ACTION <memorobot|nodeseek|名称>"; exit 1; }
    systemctl "$ACTION" "bot-${2#bot-}.service"
    echo "✅ 已对 bot-${2#bot-} 执行 ${ACTION}"
    ;;
  remove)
    [ -z "$2" ] && { echo "用法: bash fleet.sh remove <memorobot|nodeseek|名称>"; exit 1; }
    BNAME="${2#bot-}"
    systemctl stop "bot-${BNAME}.service" 2>/dev/null || true
    systemctl disable "bot-${BNAME}.service" 2>/dev/null || true
    rm -f "/etc/systemd/system/bot-${BNAME}.service"
    systemctl daemon-reload
    echo "✅ 已移除服务 bot-${BNAME}（沙箱数据仍保留在 ${FLEET_DATA_ROOT}/${BNAME}）"
    ;;
  *)
    echo "TeleBot Fleet Manager — 多机器人内核沙箱管理工具"
    echo "  bash fleet.sh init                      # 初始化 512MB/5GB 主机优化底座 (Swap + 日志限额)"
    echo "  bash fleet.sh deploy memorobot          # 在沙箱 1 部署 MemoRobot (便签+事件+存款, 端口8080)"
    echo "  bash fleet.sh deploy nodeseek           # 在沙箱 2 部署 NodeSeek 简介双向传话机器人"
    echo "  bash fleet.sh deploy vpsprobe           # 在沙箱 3 部署 TeleProbe VPS 探针监控墙+告警Bot (端口8081)"
    echo "  bash fleet.sh deploy friendguard        # 在沙箱 4 部署 FriendGuard 好友代理流量与在线时长监控 (端口8082)"
    echo "  bash fleet.sh create <名> <目录> [py]   # 将更多新机器人部署到独立隔离沙箱"
    echo "  bash fleet.sh status                    # 查看内存/硬盘余量与所有隔离机器人状态"
    echo "  bash fleet.sh logs <名称>               # 查看指定机器人实时运行日志"
    echo "  bash fleet.sh update                    # 从 GitHub 拉取更新并重启所有隔离机器人"
    echo "  bash fleet.sh https <你的域名>          # 一键用 Caddy 为 TeleMemo 配置免费自动 HTTPS"
    ;;
esac
