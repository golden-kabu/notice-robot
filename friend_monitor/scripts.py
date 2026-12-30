"""
FriendGuard Collector Script Generator (Push Mode for Debian 12 Transit Nodes).

Strict Safety Guarantees:
1. NEVER modifies port 443 / vless-reality-in / sing-box config.
2. NEVER opens any inbound listening port or requires SSH pull.
3. Pure bash + curl + ss + /usr/sbin/nft via 1-minute /etc/cron.d task (0 resident RAM).
4. Applies remote block/unblock ONLY on ports 28441/28442 inside inet friend_guard blocked_ports
   and ONLY when server responds with valid JSON containing "ok": true.
5. One-command clean uninstaller removes every script, config, and cron entry cleanly.
"""


def build_push_script_body() -> str:
    return r'''#!/usr/bin/env bash
# FriendGuard 1-Minute Lightweight Collector (Push Mode, 0 Resident RAM)
# Safety: Read-only on sing-box & counters; ONLY manages {28441,28442} in inet friend_guard blocked_ports.
set -u

CONF_FILE="/etc/friend-monitor-push.env"
[ -f "$CONF_FILE" ] || exit 0
# shellcheck disable=SC1090
source "$CONF_FILE"

[ -n "${PUSH_URL:-}" ] && [ -n "${AGENT_TOKEN:-}" ] || exit 0

NFT_BIN="/usr/sbin/nft"
[ -x "$NFT_BIN" ] || NFT_BIN="$(command -v nft || echo /usr/sbin/nft)"

read_counter() {
  local cname="$1"
  local val
  val=$("$NFT_BIN" list counter inet friend_guard "$cname" 2>/dev/null | awk '/bytes/ {print $4}' | tr -cd '0-9')
  echo "${val:-0}"
}

read_conns() {
  local port="$1"
  local val
  val=$(ss -Htn state established "( sport = :${port} )" 2>/dev/null | wc -l | tr -cd '0-9')
  echo "${val:-0}"
}

read_ips_json() {
  local port="$1"
  local lines
  lines=$(ss -Htn state established "( sport = :${port} )" 2>/dev/null \
    | awk '{print $5}' \
    | sed 's/:[^:]*$//; s/^\[//; s/\]$//; s/^::ffff://' \
    | grep -E '^[0-9a-fA-F.:]+$' \
    | sort -u)
  if [ -z "$lines" ]; then
    echo "[]"
    return
  fi
  local out="["
  local first=1
  while IFS= read -r ip; do
    [ -n "$ip" ] || continue
    if [ "$first" -eq 1 ]; then
      out="${out}\"${ip}\""
      first=0
    else
      out="${out},\"${ip}\""
    fi
  done <<< "$lines"
  echo "${out}]"
}

FA_BYTES=$(read_counter "fa_bytes")
FB_BYTES=$(read_counter "fb_bytes")
FA_CONNS=$(read_conns "28441")
FB_CONNS=$(read_conns "28442")
FA_IPS=$(read_ips_json "28441")
FB_IPS=$(read_ips_json "28442")

BLOCKED_SET_OUT=$("$NFT_BIN" list set inet friend_guard blocked_ports 2>/dev/null || true)
BLOCKED_FLAT=$(printf '%s' "$BLOCKED_SET_OUT" | tr '\n' ' ')
HAS_28441=0
HAS_28442=0
if echo "$BLOCKED_FLAT" | grep -Eq 'elements[[:space:]]*=[[:space:]]*\{[^}]*[^0-9]28441([^0-9]|$)'; then
  HAS_28441=1
fi
if echo "$BLOCKED_FLAT" | grep -Eq 'elements[[:space:]]*=[[:space:]]*\{[^}]*[^0-9]28442([^0-9]|$)'; then
  HAS_28442=1
fi

BLOCKED_JSON="[]"
if [ "$HAS_28441" -eq 1 ] && [ "$HAS_28442" -eq 1 ]; then
  BLOCKED_JSON="[28441,28442]"
elif [ "$HAS_28441" -eq 1 ]; then
  BLOCKED_JSON="[28441]"
elif [ "$HAS_28442" -eq 1 ]; then
  BLOCKED_JSON="[28442]"
fi

SINGBOX_STATUS=$(systemctl is-active sing-box 2>/dev/null || echo "inactive")
HOST_NAME=$(hostname -s 2>/dev/null || echo "transit")

PAYLOAD=$(cat <<JSON
{"node_id":"${NODE_ID:-DMIT-LAX-ProTiny}","node_ip":"${NODE_IP:-}","hostname":"${HOST_NAME}","agent_version":"1.0","singbox_status":"${SINGBOX_STATUS}","blocked_ports":${BLOCKED_JSON},"friends":{"a":{"port":28441,"raw_bytes":${FA_BYTES},"conns":${FA_CONNS},"ips":${FA_IPS}},"b":{"port":28442,"raw_bytes":${FB_BYTES},"conns":${FB_CONNS},"ips":${FB_IPS}}}}
JSON
)

RESP=$(curl -fsS --connect-timeout 8 --max-time 15 \
  -X POST \
  -H "Content-Type: application/json" \
  -H "X-Agent-Token: ${AGENT_TOKEN}" \
  -d "$PAYLOAD" \
  "$PUSH_URL" 2>/dev/null || true)

# Only reconcile blocked_ports if monitor replied with a verified {"ok": true} policy payload
if ! echo "$RESP" | grep -Eq '"ok"[[:space:]]*:[[:space:]]*true'; then
  if [ "${1:-}" = "--test" ]; then
    echo "❌ 首次推送失败：未收到监控端有效响应，请检查 ${PUSH_URL} 及防火墙端口是否放行。" >&2
    exit 1
  fi
  exit 0
fi

reconcile_port() {
  local port="$1"
  local currently_blocked="$2"
  if echo "$RESP" | grep -Eq "\"block_${port}\"[[:space:]]*:[[:space:]]*true"; then
    if [ "$currently_blocked" -eq 0 ]; then
      "$NFT_BIN" add element inet friend_guard blocked_ports "{ ${port} }" 2>/dev/null || true
    fi
  elif echo "$RESP" | grep -Eq "\"block_${port}\"[[:space:]]*:[[:space:]]*false"; then
    if [ "$currently_blocked" -eq 1 ]; then
      "$NFT_BIN" delete element inet friend_guard blocked_ports "{ ${port} }" 2>/dev/null || true
    fi
  fi
}

reconcile_port "28441" "$HAS_28441"
reconcile_port "28442" "$HAS_28442"
'''


def build_dmit_install_command(push_url: str, agent_token: str, node_id: str, node_ip: str) -> str:
    """Generate a self-contained copy-paste installer for DMIT Debian 12 (does NOT touch sing-box or port 443)."""
    script_body = build_push_script_body().rstrip("\n")
    return f"""cat >/etc/friend-monitor-push.env <<'FGENV'
PUSH_URL="{push_url}"
AGENT_TOKEN="{agent_token}"
NODE_ID="{node_id}"
NODE_IP="{node_ip}"
FGENV
chmod 0600 /etc/friend-monitor-push.env

cat >/usr/local/bin/friend-monitor-push <<'FGSCRIPT'
{script_body}
FGSCRIPT
chmod 0700 /usr/local/bin/friend-monitor-push

cat >/etc/cron.d/friend-monitor-push <<'FGCRON'
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
* * * * * root /usr/local/bin/friend-monitor-push >/dev/null 2>&1
FGCRON
chmod 0644 /etc/cron.d/friend-monitor-push

# 立即测试推送一次并确认 sing-box 与 443 端口未受任何影响
/usr/local/bin/friend-monitor-push --test && echo "✅ FriendGuard 采集端安装并首次推送成功！(sing-box 状态: $(systemctl is-active sing-box))"
"""


def build_dmit_uninstall_command() -> str:
    """Generate a single-command clean uninstaller leaving zero footprint on the transit node."""
    return (
        "rm -f /etc/cron.d/friend-monitor-push /usr/local/bin/friend-monitor-push /etc/friend-monitor-push.env"
        " && (systemctl reload cron 2>/dev/null || service cron reload 2>/dev/null || true)"
        ' && echo "✅ FriendGuard 采集端脚本与定时任务已彻底卸载清理完毕（未改动 sing-box 与 nftables）。"'
    )
