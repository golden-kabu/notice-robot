#!/usr/bin/env python3
"""
Minimal security-first read-only VPS metrics agent.

Properties:
- Non-root UID required (refuses UID 0 at startup).
- Zero listening sockets; outbound HTTPS POST only.
- Strictly read-only access to /proc, statvfs, and local config/token/CA files.
- No persistent state files; previous samples live in RAM only.
- Strictly one-way transport: response body is never read or parsed.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _read_text_readonly(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def load_env_file_readonly(path):
    cfg = {}
    if not path or not os.path.isfile(path):
        return cfg
    raw = _read_text_readonly(path)
    for line in raw.splitlines():
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        key, val = item.split("=", 1)
        cfg[key.strip()] = val.strip().strip('"').strip("'")
    return cfg


def load_runtime_config(env_override=None):
    src = dict(os.environ) if env_override is None else dict(env_override)
    cfg_file = src.get("AGENT_CONFIG_FILE", "").strip()
    file_vals = load_env_file_readonly(cfg_file) if cfg_file else {}

    def get_val(name, default=""):
        val = src.get(name)
        if val is not None and val != "":
            return val.strip()
        fval = file_vals.get(name)
        if fval is not None and fval != "":
            return fval.strip()
        return default

    token_file = get_val("TOKEN_FILE", "")
    token = ""
    if token_file:
        token = _read_text_readonly(token_file).strip()
    if not token:
        token = get_val("AGENT_TOKEN", "")

    interval_raw = get_val("PUSH_INTERVAL_SEC", "30")
    try:
        interval = int(interval_raw)
    except ValueError:
        interval = 30
    interval = max(30, min(60, interval))

    return {
        "server_url": get_val("SERVER_URL", ""),
        "node_id": get_val("NODE_ID", ""),
        "token": token,
        "ca_cert_file": get_val("CA_CERT_FILE", ""),
        "push_interval_sec": interval,
        "disk_mount": get_val("DISK_MOUNT", "/") or "/",
    }


def validate_runtime(cfg):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.stderr.write("FATAL: agent refuses to run as root (UID 0). Use dedicated non-root user.\n")
        sys.exit(1)

    server_url = cfg.get("server_url", "")
    parsed = urllib.parse.urlparse(server_url)
    if parsed.scheme != "https" or not parsed.netloc:
        sys.stderr.write("FATAL: SERVER_URL must use https:// transport.\n")
        sys.exit(1)

    token = cfg.get("token", "")
    if len(token) < 32:
        sys.stderr.write("FATAL: agent token must be at least 32 characters.\n")
        sys.exit(1)

    ca_file = cfg.get("ca_cert_file", "")
    if ca_file and not os.path.isfile(ca_file):
        sys.stderr.write("FATAL: configured CA_CERT_FILE does not exist.\n")
        sys.exit(1)

    tls_ctx = ssl.create_default_context(cafile=ca_file if ca_file else None)
    tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    tls_ctx.check_hostname = True
    tls_ctx.verify_mode = ssl.CERT_REQUIRED
    return tls_ctx


def read_hostname():
    try:
        name = _read_text_readonly("/proc/sys/kernel/hostname").strip()
        if name:
            return name
    except OSError:
        pass
    if hasattr(os, "uname"):
        return os.uname().nodename
    return "unknown"


def read_uptime_sec():
    try:
        first = _read_text_readonly("/proc/uptime").split()[0]
        return max(0, int(float(first)))
    except (OSError, ValueError, IndexError):
        return 0


def read_cpu_sample():
    raw = _read_text_readonly("/proc/stat")
    for line in raw.splitlines():
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:]]
            total = sum(parts)
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            return total, idle
    return 0, 0


def read_memory():
    values = {}
    raw = _read_text_readonly("/proc/meminfo")
    for line in raw.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        fields = rest.strip().split()
        if fields:
            try:
                values[k.strip()] = int(fields[0]) * 1024
            except ValueError:
                pass
    total = values.get("MemTotal", 0)
    avail = values.get("MemAvailable")
    if avail is None:
        avail = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
        )
    used = max(0, total - avail)
    pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
    return {
        "mem_total_bytes": total,
        "mem_used_bytes": used,
        "mem_pct": pct,
    }


def read_disk(mount_path):
    st = os.statvfs(mount_path)
    total = int(st.f_frsize * st.f_blocks)
    avail = int(st.f_frsize * st.f_bavail)
    used = max(0, total - avail)
    pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
    return {
        "disk_total_bytes": total,
        "disk_used_bytes": used,
        "disk_pct": pct,
    }


def read_network_counters():
    raw = _read_text_readonly("/proc/net/dev")
    total_rx = 0
    total_tx = 0
    ifaces = []
    for line in raw.splitlines()[2:]:
        if ":" not in line:
            continue
        iface_part, data_part = line.split(":", 1)
        iface = iface_part.strip()
        if not iface or iface == "lo":
            continue
        cols = data_part.split()
        if len(cols) < 9:
            continue
        try:
            rx_bytes = int(cols[0])
            tx_bytes = int(cols[8])
        except ValueError:
            continue
        total_rx += rx_bytes
        total_tx += tx_bytes
        ifaces.append(iface)
    ifaces.sort()
    return total_rx, total_tx, ifaces


def push_metrics(server_url, token, tls_ctx, payload):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        server_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Agent-Token": token,
            "User-Agent": "vps-monitor-agent/1.0",
        },
        method="POST",
    )
    # Strictly one-way: check HTTP status only; discard transport stream immediately.
    with urllib.request.urlopen(req, timeout=10, context=tls_ctx) as resp:
        return int(resp.status)


def run_agent():
    cfg = load_runtime_config()
    tls_ctx = validate_runtime(cfg)
    hostname = read_hostname()
    node_id = cfg["node_id"] or hostname
    interval = cfg["push_interval_sec"]
    mount_path = cfg["disk_mount"]

    prev_cpu_total, prev_cpu_idle = read_cpu_sample()
    prev_rx, prev_tx, _ = read_network_counters()
    prev_mono = time.monotonic()

    time.sleep(1.0)

    while True:
        now_mono = time.monotonic()
        dt = max(0.5, now_mono - prev_mono)

        cur_cpu_total, cur_cpu_idle = read_cpu_sample()
        d_total = cur_cpu_total - prev_cpu_total
        d_idle = cur_cpu_idle - prev_cpu_idle
        if d_total > 0:
            cpu_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - (d_idle / d_total)))), 1)
        else:
            cpu_pct = 0.0
        prev_cpu_total, prev_cpu_idle = cur_cpu_total, cur_cpu_idle

        cur_rx, cur_tx, ifaces = read_network_counters()
        rx_bps = round((cur_rx - prev_rx) / dt, 2) if cur_rx >= prev_rx else 0.0
        tx_bps = round((cur_tx - prev_tx) / dt, 2) if cur_tx >= prev_tx else 0.0
        prev_rx, prev_tx = cur_rx, cur_tx
        prev_mono = now_mono

        mem = read_memory()
        disk = read_disk(mount_path)
        payload = {
            "node_id": node_id,
            "hostname": hostname,
            "uptime_sec": read_uptime_sec(),
            "interval_sec": round(dt, 2),
            "cpu_pct": cpu_pct,
            "mem_total_bytes": mem["mem_total_bytes"],
            "mem_used_bytes": mem["mem_used_bytes"],
            "mem_pct": mem["mem_pct"],
            "disk_total_bytes": disk["disk_total_bytes"],
            "disk_used_bytes": disk["disk_used_bytes"],
            "disk_pct": disk["disk_pct"],
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
            "ifaces": ifaces,
        }

        try:
            status = push_metrics(cfg["server_url"], cfg["token"], tls_ctx, payload)
            if status not in (200, 204):
                sys.stderr.write(f"WARN: unexpected ingest status {status}\n")
        except (urllib.error.URLError, ssl.SSLError, OSError) as err:
            sys.stderr.write(f"WARN: metrics push failed: {err}\n")

        elapsed = time.monotonic() - now_mono
        sleep_for = max(1.0, interval - elapsed)
        time.sleep(sleep_for)


if __name__ == "__main__":
    run_agent()
