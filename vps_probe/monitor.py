import ctypes
import datetime
import html
import json
import os
import platform
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from vps_probe.db import ProbeConfig, ProbeDB, probe_config, probe_db


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours}小时"
    if hours > 0:
        return f"{hours}小时 {mins}分"
    if mins > 0:
        return f"{mins}分 {secs}秒"
    return f"{secs}秒"


def fmt_speed(bps: float) -> str:
    bps = max(0.0, float(bps))
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.2f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KB/s"
    return f"{int(bps)} B/s"


class LocalHostCollector:
    """Zero-dependency host collector supporting Linux /proc natively (and Windows fallback for local preview)."""

    def __init__(self):
        self.is_linux = platform.system().lower() == "linux"
        self.os_name = self._detect_os_name()
        self.cores = os.cpu_count() or 1
        self._prev_idle, self._prev_total = self._read_cpu_times()
        self._prev_rx, self._prev_tx = self._read_net_bytes()
        self._prev_ts = time.time()
        self._boot_mono = time.monotonic()

    def _detect_os_name(self) -> str:
        if self.is_linux:
            try:
                with open("/etc/os-release", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("PRETTY_NAME="):
                            return line.split("=", 1)[1].strip().strip('"').strip("'")[:48]
            except Exception:
                pass
        return f"{platform.system()} {platform.release()}"[:48]

    def _read_cpu_times(self) -> tuple[int, int]:
        if not self.is_linux:
            return 0, 0
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                nums = [int(x) for x in f.readline().split()[1:]]
                idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
                return idle, sum(nums)
        except Exception:
            return 0, 0

    def _read_mem(self) -> tuple[float, float, float, float]:
        if self.is_linux:
            info = {}
            try:
                with open("/proc/meminfo", "r", encoding="utf-8") as f:
                    for line in f:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            info[k.strip()] = int(v.strip().split()[0])
                mt = info.get("MemTotal", 0) / 1024.0
                ma = info.get("MemAvailable", info.get("MemFree", 0)) / 1024.0
                st = info.get("SwapTotal", 0) / 1024.0
                sf = info.get("SwapFree", 0) / 1024.0
                return mt, max(0.0, mt - ma), st, max(0.0, st - sf)
            except Exception:
                return 0.0, 0.0, 0.0, 0.0
        elif platform.system().lower() == "windows":
            try:
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                    ]
                stat = MEMORYSTATUSEX()
                stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
                mt = stat.ullTotalPhys / (1024 * 1024)
                mu = (stat.ullTotalPhys - stat.ullAvailPhys) / (1024 * 1024)
                return mt, mu, 0.0, 0.0
            except Exception:
                return 0.0, 0.0, 0.0, 0.0
        return 0.0, 0.0, 0.0, 0.0

    def _read_net_bytes(self) -> tuple[int, int]:
        if not self.is_linux:
            return 0, 0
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

    def collect(self) -> dict:
        now_ts = time.time()
        dt = max(0.5, now_ts - self._prev_ts)

        cpu_pct = 0.0
        if self.is_linux:
            c_idle, c_tot = self._read_cpu_times()
            d_tot = c_tot - self._prev_total
            d_idle = c_idle - self._prev_idle
            if d_tot > 0:
                cpu_pct = max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_tot)))
            self._prev_idle, self._prev_total = c_idle, c_tot

        c_rx, c_tx = self._read_net_bytes()
        rx_bps = max(0.0, (c_rx - self._prev_rx) / dt) if c_rx >= self._prev_rx else 0.0
        tx_bps = max(0.0, (c_tx - self._prev_tx) / dt) if c_tx >= self._prev_tx else 0.0
        self._prev_rx, self._prev_tx = c_rx, c_tx
        self._prev_ts = now_ts

        mt, mu, st, su = self._read_mem()

        try:
            root_path = "/" if self.is_linux else os.path.abspath(os.sep)
            du = shutil.disk_usage(root_path)
            dt_gb = du.total / (1024 ** 3)
            du_gb = (du.total - du.free) / (1024 ** 3)
        except Exception:
            dt_gb, du_gb = 0.0, 0.0

        up_sec = int(time.monotonic() - self._boot_mono)
        if self.is_linux:
            try:
                with open("/proc/uptime", "r", encoding="utf-8") as f:
                    up_sec = int(float(f.read().split()[0]))
            except Exception:
                pass

        try:
            l1, l5, l15 = os.getloadavg()
        except Exception:
            l1, l5, l15 = 0.0, 0.0, 0.0

        return {
            "os_info": self.os_name,
            "cpu_cores": self.cores,
            "cpu_pct": round(cpu_pct, 1),
            "mem_total_mb": round(mt, 1),
            "mem_used_mb": round(mu, 1),
            "swap_total_mb": round(st, 1),
            "swap_used_mb": round(su, 1),
            "disk_total_gb": round(dt_gb, 2),
            "disk_used_gb": round(du_gb, 2),
            "net_rx_bps": round(rx_bps, 1),
            "net_tx_bps": round(tx_bps, 1),
            "total_rx_bytes": c_rx,
            "total_tx_bytes": c_tx,
            "uptime_sec": up_sec,
            "load_1": round(l1, 2),
            "load_5": round(l5, 2),
            "load_15": round(l15, 2),
        }


def measure_tcp_ping(host: str, port: int, timeout: float = 4.5) -> tuple[bool, float, str]:
    clean_host = host.strip()
    # Strip accidental http:// or https:// or :port if user pasted URL into TCP host field!
    if clean_host.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(clean_host)
        clean_host = parsed.hostname or clean_host
        if parsed.port and int(port or 22) == 22:
            port = parsed.port
    elif ":" in clean_host and clean_host.count(":") == 1:
        # Handle user typing "1.2.3.4:8080" directly into host field!
        h_part, p_part = clean_host.rsplit(":", 1)
        if p_part.isdigit():
            clean_host = h_part
            port = int(p_part)

    t0 = time.perf_counter()
    try:
        with socket.create_connection((clean_host, int(port)), timeout=timeout):
            ms = (time.perf_counter() - t0) * 1000.0
            return True, ms, ""
    except socket.timeout:
        return False, 0.0, f"TCP 端口 {port} 连接超时（端口未开放或被防火墙拦截）"
    except ConnectionRefusedError:
        return False, 0.0, f"TCP 端口 {port} 拒绝连接（目标机器该端口无服务监听）"
    except socket.gaierror:
        return False, 0.0, "域名/IP 解析失败，请检查地址格式"
    except Exception as e:
        return False, 0.0, f"连接失败: {e}"


def measure_http_ping(url: str, timeout: float = 6.0) -> tuple[bool, float, str]:
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        clean_url = "http://" + clean_url
    t0 = time.perf_counter()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(clean_url, headers={"User-Agent": "TeleProbe/1.0"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ms = (time.perf_counter() - t0) * 1000.0
            if 200 <= resp.status < 500:
                return True, ms, ""
            return False, 0.0, f"HTTP 状态异常 ({resp.status})"
    except urllib.error.HTTPError as he:
        if 200 <= he.code < 500:
            return True, (time.perf_counter() - t0) * 1000.0, ""
        return False, 0.0, f"HTTP 错误状态码: {he.code}"
    except socket.timeout:
        return False, 0.0, "HTTP 请求超时（网站无法访问或端口不通）"
    except Exception as e:
        return False, 0.0, f"HTTP 访问失败: {e}"


class ProbeMonitorEngine:
    def __init__(self, cfg: ProbeConfig = probe_config, db: ProbeDB = probe_db):
        self.cfg = cfg
        self.db = db
        self.local_collector = LocalHostCollector()
        self._stop = threading.Event()
        self._offset = 0
        self._bot_info: Optional[dict] = None
        self._last_bot_err = ""
        self._threads: list[threading.Thread] = []

    def _opener(self):
        proxy = self.cfg.get("TELEGRAM_PROXY", "").strip()
        if proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
        return urllib.request.build_opener()

    def tg_api(self, method: str, payload: Optional[dict] = None, timeout: int = 20) -> dict:
        token = self.cfg.get("PROBE_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("未配置 PROBE_BOT_TOKEN")
        url = f"https://api.telegram.org/bot{token}/{method}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with self._opener().open(req, timeout=timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if not res.get("ok"):
                    raise RuntimeError(res.get("description", "Telegram API 错误"))
                self._last_bot_err = ""
                return res
        except Exception as e:
            self._last_bot_err = str(e)
            raise

    def send_owner_msg(self, text: str, reply_markup: Optional[dict] = None, chat_id: Optional[str] = None):
        target = (chat_id or self.cfg.get("OWNER_CHAT_ID", "")).split(",")[0].strip()
        if not target or not self.cfg.get("PROBE_BOT_TOKEN", "").strip():
            return
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self.tg_api("sendMessage", payload, timeout=18)

    def get_bot_status(self, refresh: bool = False) -> dict:
        token = self.cfg.get("PROBE_BOT_TOKEN", "").strip()
        owner = self.cfg.get("OWNER_CHAT_ID", "").strip()
        if not token:
            return {"configured": False, "connected": False, "owner_id": owner}
        if refresh or self._bot_info is None:
            try:
                self._bot_info = self.tg_api("getMe", timeout=10).get("result")
            except Exception as e:
                return {"configured": True, "connected": False, "owner_id": owner, "error": str(e)}
        return {
            "configured": True,
            "connected": self._bot_info is not None and not self._last_bot_err,
            "bot": self._bot_info,
            "owner_id": owner,
            "error": self._last_bot_err,
        }

    def reset_bot_cache(self):
        self._bot_info = None
        self._last_bot_err = ""

    # -------- Alert Evaluation (Offline, Recovery, CPU, RAM, Disk, Monthly Traffic) --------

    def _is_muted(self) -> bool:
        return self.db.get_mute_until() > int(time.time())

    def evaluate_node_after_report(self, node: dict):
        """Called immediately when a node reports metrics or passes an active check."""
        tz = self.cfg.get_timezone()
        now_ts = int(time.time())
        now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")

        # 1. Recovery alert if previously marked offline
        rec_from = int(node.get("_recovered_from_ts") or 0)
        if rec_from > 0 and node.get("alert_enabled", 1):
            down_dur = fmt_duration(now_ts - rec_from)
            msg = f"服务器已恢复正常连接（离线历时 {down_dur}）"
            self.db.add_alert_log(node["id"], node["name"], "recovery", msg, tz)
            if not self._is_muted():
                try:
                    self.send_owner_msg(
                        f"🟢 <b>【VPS 恢复在线】</b> {html.escape(node['region'])} <b>{html.escape(node['name'])}</b>\n"
                        "━━━━━━━━━━━━━━\n"
                        f"⏱ 离线持续：<b>{down_dur}</b>\n"
                        f"🕒 恢复时间：{now_str}"
                    )
                except Exception:
                    pass

        if not node.get("alert_enabled", 1) or node.get("probe_mode") in ("tcp", "http"):
            return

        # 2. Resource & Traffic threshold checks with cooldown
        try:
            state = json.loads(node.get("alert_state_json") or "{}")
        except Exception:
            state = {}

        cooldown_sec = max(60, self.cfg.get_int("ALERT_COOLDOWN_MIN", 30) * 60)
        alerts_to_send = []

        # Sustained CPU check (>= 3 consecutive reports)
        cpu_lim = self.cfg.get_float("ALERT_CPU_PCT", 90.0)
        if int(node.get("high_cpu_streak") or 0) >= 3 and float(node.get("cpu_pct") or 0) >= cpu_lim:
            if now_ts - int(state.get("cpu_ts") or 0) >= cooldown_sec:
                state["cpu_ts"] = now_ts
                alerts_to_send.append(f"🔥 CPU 持续高负载：<b>{node['cpu_pct']}%</b> (阈值 {cpu_lim}%)")

        # RAM check
        mem_lim = self.cfg.get_float("ALERT_MEM_PCT", 90.0)
        if float(node.get("mem_pct") or 0) >= mem_lim:
            if now_ts - int(state.get("mem_ts") or 0) >= cooldown_sec:
                state["mem_ts"] = now_ts
                alerts_to_send.append(
                    f"⚠️ 内存占用过高：<b>{node['mem_pct']}%</b> "
                    f"({node['mem_used_mb']:.0f} / {node['mem_total_mb']:.0f} MB)"
                )

        # Disk check
        disk_lim = self.cfg.get_float("ALERT_DISK_PCT", 88.0)
        if float(node.get("disk_pct") or 0) >= disk_lim:
            if now_ts - int(state.get("disk_ts") or 0) >= max(cooldown_sec, 3600):
                state["disk_ts"] = now_ts
                alerts_to_send.append(
                    f"💾 硬盘空间不足：<b>{node['disk_pct']}%</b> "
                    f"({node['disk_used_gb']:.1f} / {node['disk_total_gb']:.1f} GB)"
                )

        # Monthly Traffic check
        t_lim_gb = float(node.get("traffic_limit_gb") or 0)
        if t_lim_gb > 0:
            rx = int(node.get("traffic_acc_rx") or 0)
            tx = int(node.get("traffic_acc_tx") or 0)
            used_gb = round((tx if node.get("traffic_mode") == "out" else (rx + tx)) / (1024 ** 3), 2)
            t_pct = round(used_gb * 100.0 / t_lim_gb, 1)
            warn_pct = self.cfg.get_float("ALERT_TRAFFIC_PCT", 85.0)
            cycle_k = node.get("traffic_cycle_key") or "cur"
            if t_pct >= warn_pct and state.get("traffic_warned_cycle") != cycle_k:
                state["traffic_warned_cycle"] = cycle_k
                alerts_to_send.append(
                    f"📊 本月流量预警：已用 <b>{used_gb} GB / {t_lim_gb} GB ({t_pct}%)</b>"
                )

        if alerts_to_send:
            self.db.save_node_alert_state(node["id"], state)
            summary = "；".join(alerts_to_send)
            self.db.add_alert_log(node["id"], node["name"], "warn", re_strip_html(summary), tz)
            if not self._is_muted():
                try:
                    self.send_owner_msg(
                        f"⚠️ <b>【VPS 资源异常预警】</b> {html.escape(node['region'])} <b>{html.escape(node['name'])}</b>\n"
                        "━━━━━━━━━━━━━━\n"
                        + "\n".join(alerts_to_send)
                        + f"\n🕒 时间：{now_str}"
                    )
                except Exception:
                    pass

    def check_offline_timeouts(self):
        """Scan agent/local nodes for missed heartbeats."""
        now_ts = int(time.time())
        timeout_sec = max(25, self.cfg.get_int("OFFLINE_SECONDS", 90))
        tz = self.cfg.get_timezone()
        now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")

        for node in self.db.list_nodes(include_secrets=True):
            if node["probe_mode"] not in ("agent", "local"):
                continue
            last_seen = int(node.get("last_seen_ts") or 0)
            if last_seen == 0:
                continue  # Never connected yet
            if int(node["is_online"]) == 1 and (now_ts - last_seen) >= timeout_sec:
                try:
                    st = json.loads(node.get("alert_state_json") or "{}")
                except Exception:
                    st = {}
                self.db.save_node_alert_state(node["id"], st, mark_offline_ts=now_ts)
                self.db.add_alert_log(
                    node["id"], node["name"], "offline", f"心跳超时超过 {timeout_sec} 秒，判定离线", tz
                )
                if node.get("alert_enabled", 1) and not self._is_muted():
                    try:
                        self.send_owner_msg(
                            f"🔴 <b>【VPS 离线告警】</b> {html.escape(node['region'])} <b>{html.escape(node['name'])}</b>\n"
                            "━━━━━━━━━━━━━━\n"
                            f"❌ 已超过 <b>{timeout_sec} 秒</b> 未收到探针心跳！\n"
                            f"🕒 发现时间：{now_str}"
                        )
                    except Exception:
                        pass

    # -------- Background Worker Loops --------

    def _local_and_watchdog_loop(self):
        while not self._stop.is_set():
            try:
                tz = self.cfg.get_timezone()
                for n in self.db.list_nodes(include_secrets=True):
                    if n["probe_mode"] == "local":
                        metrics = self.local_collector.collect()
                        if n.get("target_host"):
                            ok, ms, _ = measure_tcp_ping(n["target_host"], n.get("target_port") or 22, timeout=3.0)
                            if ok:
                                metrics["ping_ms"] = ms
                        updated = self.db.record_agent_metrics(n["id"], metrics, tz=tz)
                        if updated:
                            self.evaluate_node_after_report(updated)
                self.check_offline_timeouts()
            except Exception:
                pass
            self._stop.wait(10.0)

    def check_single_active_node(self, n: dict, immediate: bool = False) -> Optional[dict]:
        mode = n["probe_mode"]
        host = (n.get("target_host") or "").strip()
        if not host:
            return None
        tz = self.cfg.get_timezone()
        now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")

        if mode == "tcp":
            ok, ms, err = measure_tcp_ping(host, n.get("target_port") or 22)
        elif mode == "http":
            ok, ms, err = measure_http_ping(host)
        elif mode == "agent":
            ok, ms, _ = measure_tcp_ping(host, n.get("target_port") or 22)
            if ok and n["is_online"]:
                with self.db._lock, self.db._connect() as conn:
                    conn.execute("UPDATE nodes SET ping_ms = ? WHERE id = ?", (round(ms, 1), n["id"]))
            return self.db.get_node(n["id"], include_secrets=False)
        else:
            return None

        updated = self.db.record_active_check_result(
            n["id"], ok=ok, latency_ms=ms, error_msg=err, immediate=immediate
        )
        if not updated:
            return None
        if ok:
            self.evaluate_node_after_report(updated)
        elif updated.get("_just_went_offline"):
            self.db.add_alert_log(n["id"], n["name"], "offline", f"{mode.upper()} 连续两次连接失败: {err}", tz)
            if n.get("alert_enabled", 1) and not self._is_muted():
                try:
                    self.send_owner_msg(
                        f"🔴 <b>【节点连接中断告警】</b> {html.escape(n['region'])} <b>{html.escape(n['name'])}</b>\n"
                        "━━━━━━━━━━━━━━\n"
                        f"🌐 检测方式：{mode.upper()} 主动拨测\n"
                        f"❌ 原因：{html.escape(err)}\n"
                        f"🕒 时间：{now_str}"
                    )
                except Exception:
                    pass
        return updated

    def trigger_async_check(self, node_id: int):
        def _worker():
            n = self.db.get_node(node_id, include_secrets=True)
            if n:
                self.check_single_active_node(n, immediate=True)

        threading.Thread(target=_worker, daemon=True).start()

    def _active_prober_loop(self):
        while not self._stop.is_set():
            try:
                for n in self.db.list_nodes(include_secrets=True):
                    if self._stop.is_set():
                        break
                    if n["probe_mode"] in ("tcp", "http") or (n["probe_mode"] == "agent" and n.get("target_host")):
                        self.check_single_active_node(n, immediate=False)
            except Exception:
                pass
            self._stop.wait(25.0)

    # -------- Telegram Probe Bot Commands & Callbacks --------

    def _is_owner(self, uid, cid) -> bool:
        allowed = {x.strip() for x in self.cfg.get("OWNER_CHAT_ID", "").split(",") if x.strip()}
        return str(uid) in allowed or str(cid) in allowed

    def format_overview_card(self) -> tuple[str, Optional[dict]]:
        nodes = self.db.list_nodes(include_secrets=False)
        online_n = sum(1 for n in nodes if n["is_online"])
        offline_n = len(nodes) - online_n
        mute_ts = self.db.get_mute_until()
        now_ts = int(time.time())

        lines = [
            f"📡 <b>TeleProbe VPS 探针总览</b>",
            f"🟢 在线：<b>{online_n}</b> 台 ｜ 🔴 离线：<b>{offline_n}</b> 台",
        ]
        if mute_ts > now_ts:
            lines.append(f"🔕 <i>告警静默中（剩余 {fmt_duration(mute_ts - now_ts)}）</i>")
        lines.append("━━━━━━━━━━━━━━")

        kb_rows = []
        cur_row = []
        for n in nodes:
            icon = "🟢" if n["is_online"] else ("⚪" if n["last_seen_ts"] == 0 else "🔴")
            name_esc = html.escape(n["name"])
            reg_esc = html.escape(n["region"])
            if not n["is_online"]:
                status_line = "未连接" if n["last_seen_ts"] == 0 else "已离线"
                lines.append(f"{icon} {reg_esc} <b>{name_esc}</b> — <i>{status_line}</i>")
            elif n["probe_mode"] in ("tcp", "http"):
                lines.append(
                    f"{icon} {reg_esc} <b>{name_esc}</b> — 延迟 <code>{n['ping_ms']:.0f}ms</code> ({n['probe_mode'].upper()})"
                )
            else:
                t_part = (
                    f" ｜ 流 {n['traffic_pct']:.0f}%"
                    if float(n.get("traffic_limit_gb") or 0) > 0
                    else ""
                )
                lines.append(
                    f"{icon} {reg_esc} <b>{name_esc}</b>\n"
                    f"   CPU <code>{n['cpu_pct']:.0f}%</code> · 内存 <code>{n['mem_pct']:.0f}%</code> · "
                    f"硬盘 <code>{n['disk_pct']:.0f}%</code>{t_part}"
                )
            cur_row.append({"text": f"{icon} {n['name'][:12]}", "callback_data": f"node:{n['id']}"})
            if len(cur_row) == 2:
                kb_rows.append(cur_row)
                cur_row = []
        if cur_row:
            kb_rows.append(cur_row)
        kb_rows.append([{"text": "🔄 刷新全部状态", "callback_data": "refresh_all"}])
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    def format_node_detail(self, node_id: int) -> str:
        nodes = [x for x in self.db.list_nodes(include_secrets=False) if x["id"] == node_id]
        if not nodes:
            return "❓ 该节点已不存在。"
        n = nodes[0]
        icon = "🟢 在线" if n["is_online"] else ("⚪ 待接入" if n["last_seen_ts"] == 0 else "🔴 离线")
        lines = [
            f"🖥 <b>{html.escape(n['region'])} {html.escape(n['name'])}</b> ({icon})",
            "━━━━━━━━━━━━━━",
        ]
        if n.get("provider") or n.get("price_label"):
            lines.append(f"🏷 厂商/资费：{html.escape(n['provider'])} {html.escape(n['price_label'])}".strip())
        if n.get("expire_date"):
            lines.append(f"📅 到期日期：{html.escape(n['expire_date'])}")

        if n["probe_mode"] in ("tcp", "http"):
            lines.append(f"🌐 监控模式：{n['probe_mode'].upper()} 主动拨测")
            lines.append(f"⚡ 响应延迟：<b>{n['ping_ms']:.1f} ms</b>")
        else:
            lines.extend(
                [
                    f"💿 系统：{html.escape(n['os_info'] or '-')} ({n['cpu_cores']} vCPU)",
                    f"🔥 CPU：<b>{n['cpu_pct']}%</b> ｜ 负载：{n['load_1']} / {n['load_5']} / {n['load_15']}",
                    f"🧠 内存：<b>{n['mem_pct']}%</b> ({n['mem_used_mb']:.0f} / {n['mem_total_mb']:.0f} MB)",
                    f"🔄 Swap：{n['swap_used_mb']:.0f} / {n['swap_total_mb']:.0f} MB",
                    f"💾 硬盘：<b>{n['disk_pct']}%</b> ({n['disk_used_gb']:.2f} / {n['disk_total_gb']:.2f} GB)",
                    f"🚀 实时网速：↓ <code>{fmt_speed(n['net_rx_bps'])}</code> ｜ ↑ <code>{fmt_speed(n['net_tx_bps'])}</code>",
                    f"📊 本月流量：↓ {n['traffic_rx_gb']} GB / ↑ {n['traffic_tx_gb']} GB"
                    + (
                        f"（已用 <b>{n['traffic_used_gb']} / {n['traffic_limit_gb']} GB · {n['traffic_pct']}%</b>）"
                        if float(n.get("traffic_limit_gb") or 0) > 0
                        else ""
                    ),
                    f"⏱ 在线时长：{fmt_duration(n['uptime_sec'])}",
                ]
            )
            if n.get("ping_ms"):
                lines.append(f"⚡ TCP 延迟：{n['ping_ms']:.1f} ms")
        return "\n".join(lines)

    def _handle_tg_message(self, msg: dict):
        cid = str(msg.get("chat", {}).get("id", ""))
        uid = str(msg.get("from", {}).get("id", ""))
        if not cid:
            return
        if not self._is_owner(uid, cid):
            try:
                self.send_owner_msg("⛔ 未授权访问，此探针机器人仅供私人监控使用。", chat_id=cid)
            except Exception:
                pass
            return

        text = (msg.get("text") or "").strip()
        low = text.lower()

        if low in ("/start", "/help", "帮助"):
            self.send_owner_msg(
                "📡 <b>TeleProbe VPS 探针监控机器人</b>\n"
                "━━━━━━━━━━━━━━\n"
                "• /status 或 /vps — 查看所有小鸡实时状态与流量概览\n"
                "• <code>/mute 30</code> — 维护重装期间暂停告警 30 分钟\n"
                "• /unmute — 立即恢复异常告警通知\n"
                "• /test — 发送一条告警连通性测试消息",
                chat_id=cid,
            )
            return

        if low in ("/status", "/vps", "vps", "探针", "状态"):
            card, kb = self.format_overview_card()
            self.send_owner_msg(card, reply_markup=kb, chat_id=cid)
            return

        if low.startswith("/mute"):
            arg = text[5:].strip()
            mins = int(arg) if arg.isdigit() else 30
            mins = max(1, min(1440, mins))
            self.db.set_mute_until(int(time.time()) + mins * 60)
            self.send_owner_msg(f"🔕 已开启维护静默：未来 <b>{mins} 分钟</b>内暂停推送异常告警（发 /unmute 可提前恢复）。", chat_id=cid)
            return

        if low == "/unmute":
            self.db.set_mute_until(0)
            self.send_owner_msg("🔔 已恢复全部 VPS 异常告警推送！", chat_id=cid)
            return

        if low == "/test":
            self.send_owner_msg("✅ <b>TeleProbe 探针告警通道测试正常！</b>当任意 VPS 离线、恢复或 CPU/内存/硬盘/月流量超标时将第一时间通知你。", chat_id=cid)
            return

        card, kb = self.format_overview_card()
        self.send_owner_msg(card, reply_markup=kb, chat_id=cid)

    def _handle_tg_callback(self, cb: dict):
        cb_id = cb.get("id")
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        cid = str(msg.get("chat", {}).get("id", ""))
        uid = str(cb.get("from", {}).get("id", ""))
        if not self._is_owner(uid, cid):
            return

        try:
            self.tg_api("answerCallbackQuery", {"callback_query_id": cb_id})
        except Exception:
            pass

        if data == "refresh_all":
            card, kb = self.format_overview_card()
            try:
                self.tg_api(
                    "editMessageText",
                    {
                        "chat_id": cid,
                        "message_id": msg["message_id"],
                        "text": card,
                        "parse_mode": "HTML",
                        "reply_markup": kb,
                    },
                )
            except Exception:
                pass
        elif data.startswith("node:"):
            nid = int(data.split(":", 1)[1])
            detail = self.format_node_detail(nid)
            self.send_owner_msg(detail, chat_id=cid)

    def _bot_poll_loop(self):
        registered = False
        while not self._stop.is_set():
            tok = self.cfg.get("PROBE_BOT_TOKEN", "").strip()
            if not tok:
                self._stop.wait(5.0)
                continue
            try:
                if not registered or self._bot_info is None:
                    self._bot_info = self.tg_api("getMe", timeout=10).get("result")
                    self.tg_api(
                        "setMyCommands",
                        {
                            "commands": [
                                {"command": "status", "description": "查看所有 VPS 实时在线与资源状态"},
                                {"command": "mute", "description": "暂停告警通知（默认30分钟）"},
                                {"command": "unmute", "description": "立即恢复异常告警通知"},
                                {"command": "test", "description": "测试探针告警消息推送"},
                                {"command": "help", "description": "探针机器人指令帮助"},
                            ]
                        },
                        timeout=10,
                    )
                    registered = True

                res = self.tg_api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 20, "allowed_updates": ["message", "callback_query"]},
                    timeout=28,
                )
                for upd in res.get("result") or []:
                    if upd["update_id"] >= self._offset:
                        self._offset = upd["update_id"] + 1
                    try:
                        if "message" in upd:
                            self._handle_tg_message(upd["message"])
                        elif "callback_query" in upd:
                            self._handle_tg_callback(upd["callback_query"])
                    except Exception:
                        pass
            except Exception:
                self._stop.wait(5.0)

    def start(self):
        if self._threads:
            return
        self._stop.clear()
        for target, name in (
            (self._local_and_watchdog_loop, "LocalAndWatchdog"),
            (self._active_prober_loop, "ActiveProber"),
            (self._bot_poll_loop, "ProbeTelegramBot"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()


def re_strip_html(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s)


monitor_engine = ProbeMonitorEngine()
