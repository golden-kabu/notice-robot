"""
TeleProbe Ultra-Light Linux Agent Generator
Generates the zero-dependency Python 3 agent script (< 8MB RAM) and 1-line bash installer
for remote Linux VPS nodes to report CPU, RAM, Swap, Disk, Network Speed, Traffic & Uptime.
"""

AGENT_PY_SOURCE = r'''#!/usr/bin/env python3
"""
TeleProbe Lightweight Linux Node Agent (Zero Dependencies, < 8MB RAM)
"""
import json
import os
import platform
import time
import urllib.request

MASTER_URL = os.environ.get("PROBE_MASTER_URL", "").rstrip("/")
NODE_TOKEN = os.environ.get("PROBE_NODE_TOKEN", "").strip()
INTERVAL = max(5, int(os.environ.get("PROBE_INTERVAL", "10")))


def read_os_info() -> str:
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    return val[:48]
    except Exception:
        pass
    return f"{platform.system()} {platform.release()}"[:48]


def read_cpu_times() -> tuple[int, int]:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = f.readline().split()[1:]
            nums = [int(x) for x in parts]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            return idle, sum(nums)
    except Exception:
        return 0, 0


def read_mem() -> tuple[float, float, float, float]:
    info = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    info[k.strip()] = int(v.strip().split()[0])
    except Exception:
        return 0.0, 0.0, 0.0, 0.0
    mem_total = info.get("MemTotal", 0) / 1024.0
    mem_avail = info.get("MemAvailable", info.get("MemFree", 0)) / 1024.0
    mem_used = max(0.0, mem_total - mem_avail)
    swap_total = info.get("SwapTotal", 0) / 1024.0
    swap_free = info.get("SwapFree", 0) / 1024.0
    swap_used = max(0.0, swap_total - swap_free)
    return mem_total, mem_used, swap_total, swap_used


def read_disk() -> tuple[float, float]:
    try:
        st = os.statvfs("/")
        total = (st.f_blocks * st.f_frsize) / (1024 ** 3)
        avail = (st.f_bavail * st.f_frsize) / (1024 ** 3)
        used = max(0.0, total - avail)
        return total, used
    except Exception:
        return 0.0, 0.0


def read_net_bytes() -> tuple[int, int]:
    rx, tx = 0, 0
    try:
        with open("/proc/net/dev", "r", encoding="utf-8") as f:
            for line in f.readlines()[2:]:
                if ":" not in line:
                    continue
                iface, rest = line.split(":", 1)
                iface = iface.strip()
                if iface == "lo" or iface.startswith(("docker", "veth", "br-", "virbr")):
                    continue
                cols = rest.split()
                if len(cols) >= 9:
                    rx += int(cols[0])
                    tx += int(cols[8])
    except Exception:
        pass
    return rx, tx


def read_uptime_and_load() -> tuple[int, float, float, float]:
    up = 0
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            up = int(float(f.read().split()[0]))
    except Exception:
        pass
    try:
        l1, l5, l15 = os.getloadavg()
    except Exception:
        l1, l5, l15 = 0.0, 0.0, 0.0
    return up, l1, l5, l15


def main():
    if not MASTER_URL or not NODE_TOKEN:
        raise SystemExit("Missing PROBE_MASTER_URL or PROBE_NODE_TOKEN")

    os_name = read_os_info()
    cores = os.cpu_count() or 1
    prev_idle, prev_total = read_cpu_times()
    prev_rx, prev_tx = read_net_bytes()
    prev_ts = time.time()

    time.sleep(1.0)

    while True:
        try:
            now_ts = time.time()
            dt = max(0.5, now_ts - prev_ts)

            cur_idle, cur_total = read_cpu_times()
            d_total = cur_total - prev_total
            d_idle = cur_idle - prev_idle
            cpu_pct = (100.0 * (1.0 - d_idle / d_total)) if d_total > 0 else 0.0
            prev_idle, prev_total = cur_idle, cur_total

            cur_rx, cur_tx = read_net_bytes()
            rx_bps = max(0.0, (cur_rx - prev_rx) / dt) if cur_rx >= prev_rx else 0.0
            tx_bps = max(0.0, (cur_tx - prev_tx) / dt) if cur_tx >= prev_tx else 0.0
            prev_rx, prev_tx = cur_rx, cur_tx
            prev_ts = now_ts

            mem_t, mem_u, sw_t, sw_u = read_mem()
            dsk_t, dsk_u = read_disk()
            up_sec, l1, l5, l15 = read_uptime_and_load()

            payload = {
                "os_info": os_name,
                "cpu_cores": cores,
                "cpu_pct": round(cpu_pct, 1),
                "mem_total_mb": round(mem_t, 1),
                "mem_used_mb": round(mem_u, 1),
                "swap_total_mb": round(sw_t, 1),
                "swap_used_mb": round(sw_u, 1),
                "disk_total_gb": round(dsk_t, 2),
                "disk_used_gb": round(dsk_u, 2),
                "net_rx_bps": round(rx_bps, 1),
                "net_tx_bps": round(tx_bps, 1),
                "total_rx_bytes": cur_rx,
                "total_tx_bytes": cur_tx,
                "uptime_sec": up_sec,
                "load_1": round(l1, 2),
                "load_5": round(l5, 2),
                "load_15": round(l15, 2),
            }

            req = urllib.request.Request(
                f"{MASTER_URL}/api/report",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Node-Token": NODE_TOKEN,
                    "User-Agent": "TeleProbe-Agent/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except Exception:
            pass

        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
'''


def build_agent_install_sh(master_url: str, node_token: str) -> str:
    clean_url = master_url.rstrip("/")
    return f"""#!/usr/bin/env bash
set -e

if [ "$(id -u)" -ne 0 ]; then
  echo "❌ 请使用 root 用户运行（或加 sudo）"
  exit 1
fi

if [ "$1" = "uninstall" ]; then
  systemctl stop teleprobe-agent 2>/dev/null || true
  systemctl disable teleprobe-agent 2>/dev/null || true
  rm -f /etc/systemd/system/teleprobe-agent.service /opt/teleprobe-agent.py /etc/teleprobe-agent.env
  systemctl daemon-reload
  echo "✅ TeleProbe Agent 已卸载干净！"
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "⚙️ 正在自动安装 python3..."
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update && apt-get install -y python3
  elif command -v yum >/dev/null 2>&1; then
    yum install -y python3
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache python3
  fi
fi

echo "📥 正在下载轻量探针脚本 (< 8MB 内存占用)..."
curl -fsSL "{clean_url}/agent.py?token={node_token}" -o /opt/teleprobe-agent.py
chmod 0755 /opt/teleprobe-agent.py

cat >/etc/teleprobe-agent.env <<EOF
PROBE_MASTER_URL={clean_url}
PROBE_NODE_TOKEN={node_token}
PROBE_INTERVAL=10
EOF
chmod 0600 /etc/teleprobe-agent.env

PY_BIN="$(command -v python3)"
cat >/etc/systemd/system/teleprobe-agent.service <<UNIT
[Unit]
Description=TeleProbe Lightweight VPS Monitoring Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=/etc/teleprobe-agent.env
ExecStart=${{PY_BIN}} /opt/teleprobe-agent.py
Restart=always
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes
MemoryMax=32M

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable teleprobe-agent >/dev/null
systemctl restart teleprobe-agent
echo "✅ TeleProbe 探针已成功连接并设为开机自启！刷新面板网页即可看到此小鸡实时数据。"
"""
