#!/usr/bin/env bash
# ==============================================================================
# Zero-Leak Cloudflare + Caddy Hardened Gateway Installer
#
# Security Architecture:
#   1. Wildcard Cloudflare Origin CA cert (*.<DOMAIN>) -> real subdomains NEVER
#      appear in public Certificate Transparency (CT) logs.
#   2. Authenticated Origin Pulls (mTLS) -> Caddy rejects all TLS clients that
#      cannot present a Cloudflare-signed client certificate.
#   3. Firewall (ufw) -> closes 80, 8080, 8081, 8443 externally; keeps SSH open;
#      restricts 443/tcp strictly to official Cloudflare IPv4/IPv6 CIDR ranges.
#   4. Loopback-only backends -> TeleMemo (127.0.0.1:8080), TeleProbe
#      (127.0.0.1:8081, PUBLIC_VIEW=0), VPS Monitor (https://127.0.0.1:8443).
#   5. Fixed VPN Exit IP Whitelist -> enforced on admin panels (double-enforced
#      on VPS Monitor at both Caddy and Python backend), while keeping SSH
#      tunnel backup to 127.0.0.1:{8080,8081,8443} working at all times.
#   6. Machine-to-machine agent push paths (/api/v1/ingest on VPS Monitor;
#      /api/report, token-gated /agent.sh & /agent.py on TeleProbe) work over
#      standard HTTPS port 443 with public system CA trust.
# ==============================================================================

set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "❌ 请使用 root 用户运行此脚本" >&2
  exit 1
fi

CADDY_DIR="/etc/caddy"
CERT_DIR="${CADDY_DIR}/certs"
GW_ENV="${CADDY_DIR}/gateway.env"
ORIGIN_CRT="${CERT_DIR}/origin.crt"
ORIGIN_KEY="${CERT_DIR}/origin.key"
CF_PULL_CA="${CERT_DIR}/cf-origin-pull-ca.pem"
MON_BACKEND_CRT="${CERT_DIR}/vps-monitor-backend.crt"

# Helper: update or append KEY=VAL in an env file safely
set_env_kv() {
  local file="$1"
  local key="$2"
  local val="$3"
  python3 - "$file" "$key" "$val" <<'PYEOF'
import sys
from pathlib import Path
p = Path(sys.argv[1])
k = sys.argv[2]
v = sys.argv[3]
lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
out = []
found = False
for ln in lines:
    if ln.startswith(f"{k}="):
        out.append(f"{k}={v}")
        found = True
    else:
        out.append(ln)
if not found:
    out.append(f"{k}={v}")
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
}

# Helper: read PEM block cleanly from stdin until END marker
read_pem_from_tty() {
  local prompt="$1"
  local out_file="$2"
  local expected_hdr="$3"
  echo ""
  echo "============================================================"
  echo "$prompt"
  echo "（完整粘贴后按回车即可自动识别 -----END ...----- 结束，无需 Ctrl+D）"
  echo "============================================================"
  local buf=""
  local line=""
  while IFS= read -r line; do
    line="${line%$'\r'}"
    buf+="${line}"$'\n'
    if [[ "$line" == -----END*----- ]]; then
      break
    fi
  done
  if ! printf '%s' "$buf" | grep -q "$expected_hdr"; then
    echo "❌ 未检测到有效的 PEM 内容（应包含 ${expected_hdr}）" >&2
    exit 1
  fi
  printf '%s' "$buf" > "$out_file"
}

echo "🔧 [1/7] 检查并安装基础依赖 (caddy, ufw, curl, openssl, python3)..."
export DEBIAN_FRONTEND=noninteractive
NEED_PKGS=()
for cmd_pkg in "caddy:caddy" "ufw:ufw" "curl:curl" "openssl:openssl" "python3:python3"; do
  c="${cmd_pkg%%:*}"
  p="${cmd_pkg##*:}"
  command -v "$c" >/dev/null 2>&1 || NEED_PKGS+=("$p")
done
if [ "${#NEED_PKGS[@]}" -gt 0 ]; then
  apt-get update -qq
  apt-get install -y -qq "${NEED_PKGS[@]}"
fi

mkdir -p "$CERT_DIR"
id -u caddy >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin caddy
chown root:caddy "$CERT_DIR"
chmod 0750 "$CERT_DIR"

# Load existing gateway.env if present (for idempotent re-runs)
if [ -f "$GW_ENV" ]; then
  # shellcheck disable=SC1090
  source "$GW_ENV"
fi

echo ""
echo "⚙️  [2/7] 配置私密域名与自用 VPN 固定出口 IP 白名单"

if [ -z "${BASE_DOMAIN:-}" ]; then
  read -r -p "请输入你的 Cloudflare 根域名 (例如 example.com): " BASE_DOMAIN
fi
BASE_DOMAIN=$(printf '%s' "$BASE_DOMAIN" | tr '[:upper:]' '[:lower:]' | tr -d ' \r\t')
if ! printf '%s' "$BASE_DOMAIN" | grep -Eq '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'; then
  echo "❌ 域名格式无效: ${BASE_DOMAIN}" >&2
  exit 1
fi

DEFAULT_MEMO_SUB="${MEMO_SUB:-tm-$(openssl rand -hex 4)}"
DEFAULT_MON_SUB="${MONITOR_SUB:-vm-$(openssl rand -hex 4)}"
DEFAULT_PROBE_SUB="${PROBE_SUB:-tp-$(openssl rand -hex 4)}"

if [ "${NON_INTERACTIVE:-0}" != "1" ]; then
  read -r -p "TeleMemo 随机子域名前缀 [回车默认 ${DEFAULT_MEMO_SUB}]: " IN_MEMO
  MEMO_SUB="${IN_MEMO:-$DEFAULT_MEMO_SUB}"
  read -r -p "VPS Monitor 随机子域名前缀 [回车默认 ${DEFAULT_MON_SUB}]: " IN_MON
  MONITOR_SUB="${IN_MON:-$DEFAULT_MON_SUB}"
  read -r -p "TeleProbe 随机子域名前缀 [回车默认 ${DEFAULT_PROBE_SUB}]: " IN_PROBE
  PROBE_SUB="${IN_PROBE:-$DEFAULT_PROBE_SUB}"
else
  MEMO_SUB="$DEFAULT_MEMO_SUB"
  MONITOR_SUB="$DEFAULT_MON_SUB"
  PROBE_SUB="$DEFAULT_PROBE_SUB"
fi

for sub in "$MEMO_SUB" "$MONITOR_SUB" "$PROBE_SUB"; do
  if ! printf '%s' "$sub" | grep -Eq '^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$'; then
    echo "❌ 子域名前缀只允许小写字母、数字和短横线: ${sub}" >&2
    exit 1
  fi
done
if [ "$MEMO_SUB" = "$MONITOR_SUB" ] || [ "$MEMO_SUB" = "$PROBE_SUB" ] || [ "$MONITOR_SUB" = "$PROBE_SUB" ]; then
  echo "❌ 三个项目的子域名前缀不能重复！" >&2
  exit 1
fi

MEMO_HOST="${MEMO_SUB}.${BASE_DOMAIN}"
MONITOR_HOST="${MONITOR_SUB}.${BASE_DOMAIN}"
PROBE_HOST="${PROBE_SUB}.${BASE_DOMAIN}"

if [ -z "${ADMIN_VPN_IPS:-}" ] || [ "${NON_INTERACTIVE:-0}" != "1" ]; then
  echo ""
  echo "💡 提示：在挂着自用梯子的手机/电脑打开 https://1.1.1.1/cdn-cgi/trace 查看 ip= 那一行"
  echo "   若节点同时有 IPv4 和 IPv6，请用英文逗号全部填上（例如 1.2.3.4,2001:db8::1）"
  read -r -p "请输入允许访问管理面板的固定 VPN 出口 IP [${ADMIN_VPN_IPS:-必填}]: " IN_IPS
  ADMIN_VPN_IPS="${IN_IPS:-${ADMIN_VPN_IPS:-}}"
fi

if [ -z "${ADMIN_VPN_IPS:-}" ]; then
  echo "❌ 必须至少提供一个精确的固定 VPN 出口 IP（不接受 0.0.0.0 或 CIDR）" >&2
  exit 1
fi

# Validate & normalize every IP via Python ipaddress (exact single IPv4/IPv6 only)
NORM_RESULT=$(python3 - "$ADMIN_VPN_IPS" <<'PYEOF'
import ipaddress, sys
raw = sys.argv[1]
out = []
for part in raw.split(","):
    s = part.strip()
    if not s or "/" in s or "*" in s or "%" in s:
        sys.stderr.write(f"ERROR: 非法精确单 IP: {part!r}（不允许 CIDR/通配符/空项）\n")
        sys.exit(1)
    addr = ipaddress.ip_address(s)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_unspecified:
        sys.stderr.write(f"ERROR: 不允许未指定地址: {part!r}\n")
        sys.exit(1)
    norm = str(addr)
    if norm not in out:
        out.append(norm)
if not out:
    sys.stderr.write("ERROR: 至少需要一个有效 IP\n")
    sys.exit(1)
print(",".join(out))
print(" ".join(out))
PYEOF
)
NORM_VPN_CSV=$(printf '%s\n' "$NORM_RESULT" | sed -n '1p')
NORM_VPN_SPACE=$(printf '%s\n' "$NORM_RESULT" | sed -n '2p')
LOCK_ALL_PANELS_TO_VPN_IPS="${LOCK_ALL_PANELS_TO_VPN_IPS:-1}"

cat > "$GW_ENV" <<EOF
BASE_DOMAIN=${BASE_DOMAIN}
MEMO_SUB=${MEMO_SUB}
MONITOR_SUB=${MONITOR_SUB}
PROBE_SUB=${PROBE_SUB}
ADMIN_VPN_IPS=${NORM_VPN_CSV}
LOCK_ALL_PANELS_TO_VPN_IPS=${LOCK_ALL_PANELS_TO_VPN_IPS}
EOF
chmod 0600 "$GW_ENV"

echo ""
echo "🔐 [3/7] 配置 Cloudflare Origin CA 通配符证书与 Authenticated Origin Pulls (mTLS)..."
if [ ! -s "$ORIGIN_CRT" ] || [ ! -s "$ORIGIN_KEY" ] || [ "${ROTATE_CERTS:-0}" = "1" ]; then
  read_pem_from_tty "请粘贴 Cloudflare Origin Certificate (*.${BASE_DOMAIN} PEM 证书):" "$ORIGIN_CRT" "BEGIN CERTIFICATE"
  read_pem_from_tty "请粘贴 Cloudflare Origin Private Key (PEM 私钥):" "$ORIGIN_KEY" "PRIVATE KEY"
fi

# Verify certificate and private key cryptographically match (works for RSA & ECDSA)
PUB_CRT=$(openssl x509 -in "$ORIGIN_CRT" -noout -pubkey 2>/dev/null)
PUB_KEY=$(openssl pkey -in "$ORIGIN_KEY" -pubout 2>/dev/null)
if [ -z "$PUB_CRT" ] || [ "$PUB_CRT" != "$PUB_KEY" ]; then
  echo "❌ Origin 证书与私钥不匹配或格式错误！请重新检查粘贴内容。" >&2
  exit 1
fi
chown root:caddy "$ORIGIN_CRT" "$ORIGIN_KEY"
chmod 0644 "$ORIGIN_CRT"
chmod 0640 "$ORIGIN_KEY"
echo "✅ Origin CA 通配符证书与私钥校验匹配！"

if [ ! -s "$CF_PULL_CA" ] || [ "${REFRESH_CF_CA:-0}" = "1" ]; then
  curl -fsSL "https://developers.cloudflare.com/ssl/static/authenticated_origin_pull_ca.pem" -o "$CF_PULL_CA"
fi
if ! openssl x509 -in "$CF_PULL_CA" -noout -subject 2>/dev/null | grep -qiE "cloudflare|origin pull"; then
  echo "❌ 下载的 Cloudflare Authenticated Origin Pull CA 证书校验失败！" >&2
  exit 1
fi
chown root:caddy "$CF_PULL_CA"
chmod 0644 "$CF_PULL_CA"
echo "✅ Cloudflare Authenticated Origin Pull CA (mTLS) 就绪！"

echo ""
echo "🔒 [4/7] 将三大后端锁定为仅监听 127.0.0.1（零公网直连暴露）..."

# 4.1 TeleMemo (127.0.0.1:8080)
MEMO_ENV="/var/lib/bot-fleet/memorobot/.env"
if [ -f "$MEMO_ENV" ]; then
  set_env_kv "$MEMO_ENV" "HOST" "127.0.0.1"
  chown bot_memorobot:bot_memorobot "$MEMO_ENV"
  chmod 0600 "$MEMO_ENV"
  if ! grep -Eq '^WEB_PASSWORD=.+' "$MEMO_ENV"; then
    echo "⚠️  提醒：检测到 TeleMemo 当前 WEB_PASSWORD 为空，强烈建议在网页「迁移与设置」里立刻设置强访问密码！"
  fi
  systemctl restart bot-memorobot.service
  echo "   ✅ TeleMemo 已锁定监听 127.0.0.1:8080"
else
  echo "   ⚠️  未找到 ${MEMO_ENV}，跳过 TeleMemo .env 修改"
fi

# 4.2 TeleProbe (127.0.0.1:8081, PUBLIC_VIEW=0)
PROBE_ENV="/var/lib/bot-fleet/vpsprobe/.env"
if [ -f "$PROBE_ENV" ]; then
  set_env_kv "$PROBE_ENV" "HOST" "127.0.0.1"
  set_env_kv "$PROBE_ENV" "PUBLIC_VIEW" "0"
  set_env_kv "$PROBE_ENV" "PUBLIC_URL" "https://${PROBE_HOST}"
  chown bot_vpsprobe:bot_vpsprobe "$PROBE_ENV"
  chmod 0600 "$PROBE_ENV"
  systemctl restart bot-vpsprobe.service
  echo "   ✅ TeleProbe 已锁定监听 127.0.0.1:8081（PUBLIC_VIEW=0 私密模式）"
else
  echo "   ⚠️  未找到 ${PROBE_ENV}，跳过 TeleProbe .env 修改"
fi

# 4.3 VPS Monitor (https://127.0.0.1:8443, Direct TLS to backend + TRUST_LOCAL_TLS_PROXY=1 + VPN IP whitelist)
MON_ENV="/etc/vps-monitor/server.env"
if [ -f "$MON_ENV" ]; then
  if [ -f "/etc/vps-monitor/server.crt" ]; then
    install -o root -g caddy -m 0644 /etc/vps-monitor/server.crt "$MON_BACKEND_CRT"
  else
    echo "❌ 找不到 /etc/vps-monitor/server.crt，无法为 Caddy 配置后端 TLS 校验证书！" >&2
    exit 1
  fi
  set_env_kv "$MON_ENV" "BIND_HOST" "127.0.0.1"
  set_env_kv "$MON_ENV" "TRUST_LOCAL_TLS_PROXY" "1"
  set_env_kv "$MON_ENV" "ADMIN_ALLOWED_IPS" "127.0.0.1,::1,${NORM_VPN_CSV}"
  chown root:vpsmon "$MON_ENV"
  chmod 0640 "$MON_ENV"
  systemctl restart vps-monitor-server.service
  echo "   ✅ VPS Monitor 已锁定监听 https://127.0.0.1:8443（后端强 TLS + 白名单双层校验）"
else
  echo "   ⚠️  未找到 ${MON_ENV}，跳过 VPS Monitor 配置"
fi

echo ""
echo "🛡️  [5/7] 生成并校验 Caddyfile（仅监听 443/tcp，强制 mTLS，未知子域名静默丢弃）..."

write_caddyfile() {
  local ca_mode="$1"
  local backend_tls_mode="$2"
  local client_auth_block=""
  local backend_ca_block=""
  local vpn_header_lines=""
  local ip_item=""

  for ip_item in $NORM_VPN_SPACE; do
    vpn_header_lines="${vpn_header_lines}        header CF-Connecting-IP ${ip_item}"$'\n'
  done

  if [ "$ca_mode" = "trust_pool_inline" ]; then
    client_auth_block="            trust_pool file ${CF_PULL_CA}"
  elif [ "$ca_mode" = "trust_pool_block" ]; then
    client_auth_block="            trust_pool file {
                pem_file ${CF_PULL_CA}
            }"
  else
    client_auth_block="            trusted_ca_cert_file ${CF_PULL_CA}"
  fi

  if [ "$backend_tls_mode" = "trust_pool_inline" ]; then
    backend_ca_block="                    tls_trust_pool file ${MON_BACKEND_CRT}"
  elif [ "$backend_tls_mode" = "trust_pool_block" ]; then
    backend_ca_block="                    tls_trust_pool file {
                        pem_file ${MON_BACKEND_CRT}
                    }"
  else
    backend_ca_block="                    tls_trusted_ca_certs ${MON_BACKEND_CRT}"
  fi

  cat > "${CADDY_DIR}/Caddyfile" <<CADDYEOF
{
    auto_https off
    admin off
    servers {
        protocols h1 h2
    }
}

https://*.${BASE_DOMAIN}:443, https://${BASE_DOMAIN}:443 {
    tls ${ORIGIN_CRT} ${ORIGIN_KEY} {
        protocols tls1.2 tls1.3
        client_auth {
            mode require_and_verify
${client_auth_block}
        }
    }

    @vpn_allowed {
${vpn_header_lines}    }

    # 1. TeleMemo Hub (127.0.0.1:8080)
    @telememo host ${MEMO_HOST}
    handle @telememo {
        request_body {
            max_size 55MB
        }
CADDYEOF

  if [ "$LOCK_ALL_PANELS_TO_VPN_IPS" = "1" ]; then
    cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF
        handle @vpn_allowed {
            reverse_proxy http://127.0.0.1:8080 {
                flush_interval -1
                header_up -Forwarded
                header_up X-Real-IP {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-Proto https
            }
        }
        handle {
            respond "" 403
        }
    }
CADDYEOF
  else
    cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF
        reverse_proxy http://127.0.0.1:8080 {
            flush_interval -1
            header_up -Forwarded
            header_up X-Real-IP {http.request.header.CF-Connecting-IP}
            header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
            header_up X-Forwarded-Proto https
        }
    }
CADDYEOF
  fi

  cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF

    # 2. VPS Monitor (https://127.0.0.1:8443 — TLS to backend!)
    @vpsmonitor host ${MONITOR_HOST}
    handle @vpsmonitor {
        @mon_ingest {
            method POST
            path /api/v1/ingest
        }
        handle @mon_ingest {
            request_body {
                max_size 32KB
            }
            reverse_proxy https://127.0.0.1:8443 {
                transport http {
${backend_ca_block}
                    tls_server_name 127.0.0.1
                }
                header_up -Forwarded
                header_up X-Real-IP {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-Proto https
            }
        }
        handle @vpn_allowed {
            request_body {
                max_size 64KB
            }
            reverse_proxy https://127.0.0.1:8443 {
                transport http {
${backend_ca_block}
                    tls_server_name 127.0.0.1
                }
                header_up -Forwarded
                header_up X-Real-IP {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-Proto https
            }
        }
        handle {
            respond "" 403
        }
    }

    # 3. TeleProbe (127.0.0.1:8081)
    @teleprobe host ${PROBE_HOST}
    handle @teleprobe {
        @probe_agent {
            path /api/report /agent.sh /agent.py
        }
        handle @probe_agent {
            request_body {
                max_size 2MB
            }
            reverse_proxy http://127.0.0.1:8081 {
                header_up -Forwarded
                header_up X-Real-IP {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-Proto https
            }
        }
CADDYEOF

  if [ "$LOCK_ALL_PANELS_TO_VPN_IPS" = "1" ]; then
    cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF
        handle @vpn_allowed {
            reverse_proxy http://127.0.0.1:8081 {
                header_up -Forwarded
                header_up X-Real-IP {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
                header_up X-Forwarded-Proto https
            }
        }
        handle {
            respond "" 403
        }
    }
CADDYEOF
  else
    cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF
        reverse_proxy http://127.0.0.1:8081 {
            header_up -Forwarded
            header_up X-Real-IP {http.request.header.CF-Connecting-IP}
            header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
            header_up X-Forwarded-Proto https
        }
    }
CADDYEOF
  fi

  cat >> "${CADDY_DIR}/Caddyfile" <<CADDYEOF

    # Root domain & all unknown subdomains -> immediately drop connection (zero info leak)
    handle {
        abort
    }
}
CADDYEOF
}

VALIDATED=0
for pair in \
  "trust_pool_inline:trust_pool_inline" \
  "trust_pool_block:trust_pool_block" \
  "trust_pool_inline:legacy" \
  "legacy:legacy"; do
  ca_m="${pair%%:*}"
  be_m="${pair##*:}"
  write_caddyfile "$ca_m" "$be_m"
  if caddy validate --config "${CADDY_DIR}/Caddyfile" --adapter caddyfile >/dev/null 2>&1; then
    VALIDATED=1
    break
  fi
done
if [ "$VALIDATED" -ne 1 ]; then
  echo "❌ Caddyfile 校验失败，请运行以下命令查看详情：" >&2
  caddy validate --config "${CADDY_DIR}/Caddyfile" --adapter caddyfile || true
  exit 1
fi

chown root:caddy "${CADDY_DIR}/Caddyfile"
chmod 0640 "${CADDY_DIR}/Caddyfile"
systemctl enable --now caddy
systemctl restart caddy
echo "✅ Caddy 已安全启动（仅监听 443/tcp，mTLS 双向认证生效）！"

echo ""
echo "🧱 [6/7] 配置防火墙 (ufw)：保护 SSH，关闭 80/8080/8081/8443，443 仅放行 Cloudflare 官方回源 IP..."
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null

# Always preserve SSH port(s) first so you are NEVER locked out
SSH_PORTS=$(ss -tlnp 2>/dev/null | awk '/sshd/{split($4,a,":"); print a[length(a)]}' | sort -u || true)
ufw allow 22/tcp comment "SSH" >/dev/null
for sp in $SSH_PORTS; do
  if printf '%s' "$sp" | grep -Eq '^[0-9]+$' && [ "$sp" != "22" ]; then
    ufw allow "${sp}/tcp" comment "SSH-custom" >/dev/null
  fi
done

# Remove any old public open-to-all rules for 80, 443, 8080, 8081, 8443
for oldp in 80 443 8080 8081 8443; do
  ufw --force delete allow "${oldp}/tcp" >/dev/null 2>&1 || true
  ufw --force delete allow "${oldp}" >/dev/null 2>&1 || true
done

CF_V4=$(curl -fsSL --max-time 10 https://www.cloudflare.com/ips-v4 2>/dev/null || printf '%s\n' \
  173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 \
  141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 188.114.96.0/20 \
  197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 \
  104.24.0.0/14 172.64.0.0/13 131.0.72.0/22)
CF_V6=$(curl -fsSL --max-time 10 https://www.cloudflare.com/ips-v6 2>/dev/null || printf '%s\n' \
  2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32 \
  2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32)

for cidr in $CF_V4 $CF_V6; do
  [ -n "$cidr" ] && ufw allow proto tcp from "$cidr" to any port 443 comment "Cloudflare-HTTPS" >/dev/null
done

ufw --force enable >/dev/null
echo "✅ 防火墙锁定完成！"

echo ""
echo "🛰️  [7/7] 生成基于域名的通用 Agent 批量部署生成器 (/root/gen-agent-domain.sh)..."
cat > /root/gen-agent-domain.sh <<'DOMGEN'
#!/usr/bin/env bash
set -euo pipefail

# shellcheck disable=SC1091
source /etc/caddy/gateway.env
MONITOR_HOST="${MONITOR_SUB}.${BASE_DOMAIN}"
TOKEN=$(awk -F= '/^AGENT_TOKEN=/{sub(/^[^=]*=/,""); gsub(/^["'\'']|["'\'']$/,""); sub(/\r$/,""); print; exit}' /etc/vps-monitor/server.env)

if [ "${#TOKEN}" -lt 32 ]; then
  echo "ERROR: /etc/vps-monitor/server.env 中未读取到有效 AGENT_TOKEN" >&2
  exit 1
fi

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT
chmod 700 "$TMPD"

cp /root/bot-fleet/vps-monitor/agent/agent.py "$TMPD/agent.py"
cp /root/bot-fleet/vps-monitor/agent/vps-monitor-agent.service "$TMPD/vps-monitor-agent.service"
printf '%s\n' "$TOKEN" > "$TMPD/token"

B64=$(tar -C "$TMPD" -czf - agent.py vps-monitor-agent.service token | base64 -w0)

cat <<EOF
# ========= 复制下面整段到任意被监控 Linux VPS (root) 执行 =========
# 走标准 443 HTTPS 域名推送，免分发自签证书，被监控端不接触主控真实 IP
NODE_ID=""   # 留空自动用"主机名-IP后两段"；手填仅限英文/数字/._-（中文名在面板编辑）
(
  set -e
  command -v python3 >/dev/null 2>&1 || { echo "缺少 python3，请先手动安装 python3 后重试"; exit 1; }
  SERVER_URL="https://${MONITOR_HOST}/api/v1/ingest"

  if [ -z "\$NODE_ID" ]; then
    H_CLEAN=\$(hostname -s 2>/dev/null | tr -cd 'A-Za-z0-9._-' | cut -c1-40)
    [ -z "\$H_CLEAN" ] && H_CLEAN="vps"
    IP_TAIL=\$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if(\$i=="src"){split(\$(i+1),a,"."); print a[3]"-"a[4]; exit}}')
    NODE_ID="\${H_CLEAN}\${IP_TAIL:+-\$IP_TAIL}"
  elif ! printf '%s' "\$NODE_ID" | grep -Eq '^[A-Za-z0-9._-]{1,64}$'; then
    echo "ERROR: NODE_ID 只能包含英文、数字、. _ -（不能含中文）" >&2
    exit 1
  fi

  NOLOGIN_BIN=\$(command -v nologin || echo /bin/false)
  id -u monitor >/dev/null 2>&1 || useradd --system --no-create-home --shell "\$NOLOGIN_BIN" monitor
  mkdir -p /opt/vps-monitor-agent /etc/vps-monitor-agent
  chmod 0755 /opt/vps-monitor-agent
  chown root:monitor /etc/vps-monitor-agent
  chmod 0750 /etc/vps-monitor-agent

  TMP_UNPACK=\$(mktemp -d)
  trap 'rm -rf "\$TMP_UNPACK"' EXIT
  chmod 700 "\$TMP_UNPACK"
  printf '%s' '${B64}' | base64 -d | tar -C "\$TMP_UNPACK" -xzf -

  install -o root -g root -m 0555 "\$TMP_UNPACK/agent.py" /opt/vps-monitor-agent/agent.py
  install -o root -g monitor -m 0440 "\$TMP_UNPACK/token" /etc/vps-monitor-agent/token
  install -o root -g root -m 0644 "\$TMP_UNPACK/vps-monitor-agent.service" /etc/systemd/system/vps-monitor-agent.service

  cat > /etc/vps-monitor-agent/agent.env <<ENVEOF
SERVER_URL=\${SERVER_URL}
NODE_ID=\${NODE_ID}
TOKEN_FILE=/etc/vps-monitor-agent/token
CA_CERT_FILE=
PUSH_INTERVAL_SEC=30
DISK_MOUNT=/
ENVEOF
  chown root:monitor /etc/vps-monitor-agent/agent.env
  chmod 0440 /etc/vps-monitor-agent/agent.env

  systemctl daemon-reload
  systemctl enable --now vps-monitor-agent.service
  systemctl restart vps-monitor-agent.service
  sleep 2

  echo "=========================================="
  echo "✅ 域名版只读 Agent 部署完成！节点 ID: \${NODE_ID}"
  echo -n "服务状态: "; systemctl is-active vps-monitor-agent.service || true
  ps -eo user,uid,pid,args | grep "[a]gent.py" || true
  ss -tulpn | grep -iE "agent|monitor" || echo "OK: 零监听端口验证通过"
  journalctl -u vps-monitor-agent.service -n 5 --no-pager || true
  echo "=========================================="
)
# ========= 复制到此结束 =========
EOF
DOMGEN
chmod 700 /root/gen-agent-domain.sh

echo ""
echo "========================================================================"
echo "🎉 最高安全隐私网关已部署完成！请立刻收藏以下三个私密入口（绝不外传）："
echo "   📝 TeleMemo 便签与互传:  https://${MEMO_HOST}"
echo "   🏆 VPS Monitor 黄金面板: https://${MONITOR_HOST}"
echo "   📡 TeleProbe 探针面板:   https://${PROBE_HOST}"
echo ""
echo "🔒 当前安全状态："
echo "   • 根域名 https://${BASE_DOMAIN} 与一切未知子域名 -> 静默丢弃 (abort)"
echo "   • 仅放行固定 VPN 出口 IP: ${NORM_VPN_CSV}"
echo "   • 后端监听: 127.0.0.1:8080 / 127.0.0.1:8081 / https://127.0.0.1:8443"
echo "   • 防火墙: 80/8080/8081/8443 对外全部关闭；443 仅接受 Cloudflare mTLS 回源"
echo ""
echo "🛰️  已部署的远程旧小鸡（如 uk-dual-isp）一键切到 443 域名推送（粘贴到旧小鸡运行）："
echo "   sed -i 's|^SERVER_URL=.*|SERVER_URL=https://${MONITOR_HOST}/api/v1/ingest|; s|^CA_CERT_FILE=.*|CA_CERT_FILE=|' /etc/vps-monitor-agent/agent.env && systemctl restart vps-monitor-agent.service"
echo ""
echo "➕ 以后接入新被监控小鸡，在主控机运行:  bash /root/gen-agent-domain.sh"
echo "🆘 备用 SSH 隧道（不经域名直连本机 3 个服务）："
echo "   ssh -L 8080:127.0.0.1:8080 -L 8081:127.0.0.1:8081 -L 8443:127.0.0.1:8443 root@<主控IP>"
echo "========================================================================"
echo ""
echo "📊 当前监听端口核验："
ss -tulpn | grep -E ':443|:8080|:8081|:8443' || true
