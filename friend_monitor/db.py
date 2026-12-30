"""
FriendGuard SQLite Incremental Traffic, Online Duration & Policy Engine.
Zero third-party dependencies (Pure Python 3.8+ Standard Library + SQLite WAL).
"""

import datetime
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from friend_monitor.config import DATA_DIR, DB_PATH, fg_config

ACTIVE_DELTA_THRESHOLD_BYTES = 50 * 1024  # 50 KB/min
MID_MONTH_BASELINE_THRESHOLD = 500 * 1024 * 1024  # 500 MB: initial pre-existing counter baseline
HEARTBEAT_OFFLINE_SEC = 180  # 3 minutes


class FriendMonitorDB:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS friends (
                    key TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    counter_name TEXT NOT NULL,
                    quota_gb REAL NOT NULL DEFAULT 40.0,
                    manual_blocked INTEGER NOT NULL DEFAULT 0,
                    auto_quota_block INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    last_raw_bytes INTEGER,
                    last_report_ts INTEGER,
                    last_active_ts INTEGER,
                    current_conns INTEGER NOT NULL DEFAULT 0,
                    current_ips_json TEXT NOT NULL DEFAULT '[]',
                    current_ip_count INTEGER NOT NULL DEFAULT 0,
                    current_mbps REAL NOT NULL DEFAULT 0.0,
                    actual_blocked INTEGER NOT NULL DEFAULT 0,
                    is_online INTEGER NOT NULL DEFAULT 0,
                    session_start_ts INTEGER,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    total_active_minutes INTEGER NOT NULL DEFAULT 0,
                    last_delta_bytes INTEGER NOT NULL DEFAULT 0,
                    last_quota_alert_ym TEXT NOT NULL DEFAULT '',
                    last_quota_alert_lvl INTEGER NOT NULL DEFAULT 0,
                    last_multi_ip_alert_ts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS daily_stats (
                    friend_key TEXT NOT NULL,
                    stat_date TEXT NOT NULL,
                    ym TEXT NOT NULL,
                    bytes_used INTEGER NOT NULL DEFAULT 0,
                    active_minutes INTEGER NOT NULL DEFAULT 0,
                    peak_conns INTEGER NOT NULL DEFAULT 0,
                    peak_ips INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (friend_key, stat_date)
                );

                CREATE INDEX IF NOT EXISTS idx_daily_ym ON daily_stats(friend_key, ym);

                CREATE TABLE IF NOT EXISTS monthly_carry (
                    friend_key TEXT NOT NULL,
                    ym TEXT NOT NULL,
                    carry_bytes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (friend_key, ym)
                );

                CREATE TABLE IF NOT EXISTS hourly_activity (
                    friend_key TEXT NOT NULL,
                    stat_date TEXT NOT NULL,
                    hour INTEGER NOT NULL,
                    active_minutes INTEGER NOT NULL DEFAULT 0,
                    bytes_used INTEGER NOT NULL DEFAULT 0,
                    peak_ips INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (friend_key, stat_date, hour)
                );

                CREATE TABLE IF NOT EXISTS minute_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    friend_key TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    raw_bytes INTEGER NOT NULL,
                    delta_bytes INTEGER NOT NULL,
                    mbps REAL NOT NULL,
                    conns INTEGER NOT NULL,
                    ip_count INTEGER NOT NULL,
                    ips_json TEXT NOT NULL DEFAULT '[]',
                    is_active INTEGER NOT NULL DEFAULT 0,
                    blocked INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_minute_ts ON minute_samples(friend_key, ts DESC);

                CREATE TABLE IF NOT EXISTS agent_status (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    node_id TEXT NOT NULL,
                    node_ip TEXT NOT NULL,
                    landing_note TEXT NOT NULL,
                    rate_limit_text TEXT NOT NULL,
                    singbox_status TEXT NOT NULL DEFAULT 'unknown',
                    blocked_ports_json TEXT NOT NULL DEFAULT '[]',
                    last_heartbeat_ts INTEGER,
                    last_report_at TEXT NOT NULL DEFAULT '',
                    agent_version TEXT NOT NULL DEFAULT '',
                    hostname TEXT NOT NULL DEFAULT '',
                    offline_alerted INTEGER NOT NULL DEFAULT 0,
                    singbox_alerted INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS alert_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL DEFAULT 'info',
                    kind TEXT NOT NULL,
                    friend_key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alert_events(ts DESC, id DESC);
                """
            )

            # Seed Friend A (28441) and Friend B (28442) if not present
            conn.execute(
                """
                INSERT OR IGNORE INTO friends (key, display_name, port, counter_name, quota_gb, notes)
                VALUES ('a', '朋友 A', 28441, 'fa_bytes', 40.0, '独立端口 28441 · LA ISP 专线')
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO friends (key, display_name, port, counter_name, quota_gb, notes)
                VALUES ('b', '朋友 B', 28442, 'fb_bytes', 40.0, '独立端口 28442 · LA ISP 专线')
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_status (id, node_id, node_ip, landing_note, rate_limit_text)
                VALUES (1, ?, ?, ?, ?)
                """,
                (
                    fg_config.get("NODE_ID", "DMIT-LAX-ProTiny"),
                    fg_config.get("NODE_IP", "179.253.229.194"),
                    fg_config.get("LANDING_NOTE", "LA ISP (Gemini App / Muse App 专线)"),
                    fg_config.get("RATE_LIMIT_TEXT", "~32 Mbps"),
                ),
            )

    @staticmethod
    def _fmt_dt(ts: int, tz: datetime.timezone) -> str:
        return datetime.datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M:%S")

    def _add_alert_conn(
        self,
        conn: sqlite3.Connection,
        level: str,
        kind: str,
        title: str,
        detail: str,
        tz: datetime.timezone,
        friend_key: str = "",
        ts: Optional[int] = None,
    ):
        now_ts = int(ts or time.time())
        conn.execute(
            """
            INSERT INTO alert_events (level, kind, friend_key, title, detail, created_at, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (level, kind, friend_key, title, detail, self._fmt_dt(now_ts, tz), now_ts),
        )
        # Keep recent 500 alerts
        conn.execute(
            "DELETE FROM alert_events WHERE id NOT IN (SELECT id FROM alert_events ORDER BY id DESC LIMIT 500)"
        )

    def add_alert(
        self,
        level: str,
        kind: str,
        title: str,
        detail: str,
        tz: datetime.timezone,
        friend_key: str = "",
    ):
        with self._lock, self._connect() as conn:
            self._add_alert_conn(conn, level, kind, title, detail, tz, friend_key=friend_key)

    def clear_alerts(self):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM alert_events")

    def _get_month_bytes_conn(self, conn: sqlite3.Connection, friend_key: str, ym: str) -> int:
        r_daily = conn.execute(
            "SELECT COALESCE(SUM(bytes_used), 0) AS s FROM daily_stats WHERE friend_key = ? AND ym = ?",
            (friend_key, ym),
        ).fetchone()
        r_carry = conn.execute(
            "SELECT COALESCE(carry_bytes, 0) AS c FROM monthly_carry WHERE friend_key = ? AND ym = ?",
            (friend_key, ym),
        ).fetchone()
        return int(r_daily["s"] or 0) + int(r_carry["c"] if r_carry else 0)

    def get_desired_policy(self, tz: datetime.timezone) -> dict:
        now_dt = datetime.datetime.now(tz=tz)
        ym = now_dt.strftime("%Y-%m")
        with self._lock, self._connect() as conn:
            rows = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM friends").fetchall()}
            policy = {}
            for k in ("a", "b"):
                fr = rows[k]
                month_bytes = self._get_month_bytes_conn(conn, k, ym)
                quota_bytes = max(0.01, float(fr["quota_gb"])) * (1024 ** 3)
                quota_exceeded = bool(fr["auto_quota_block"]) and (month_bytes >= quota_bytes)
                should_block = bool(fr["manual_blocked"]) or quota_exceeded
                policy[f"block_{fr['port']}"] = should_block
                policy[f"max_gb_{k}"] = round(float(fr["quota_gb"]), 2)
            return policy

    def ingest_agent_push(self, payload: dict, tz: datetime.timezone, now_ts: Optional[int] = None) -> dict:
        """
        Process a 1-minute push report from the DMIT collector:
        - Counter rollover / reboot safe delta calculation (NEVER negative, NEVER loses history)
        - Online status & continuous session duration calculation
        - 24h hourly heatmap & daily stats accumulation
        - Multi-IP (>=2) concurrent sharing detection
        - Quota threshold alerts (80% / 95% / 100%)
        - Agent recovery & sing-box health monitoring
        Returns the desired enforcement policy JSON for the collector to apply cleanly.
        """
        ts = int(now_ts if now_ts is not None else time.time())
        now_dt = datetime.datetime.fromtimestamp(ts, tz=tz)
        stat_date = now_dt.strftime("%Y-%m-%d")
        ym = now_dt.strftime("%Y-%m")
        hour = now_dt.hour
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        friends_in = payload.get("friends") or {}
        blocked_raw = payload.get("blocked_ports") or []
        blocked_ports = sorted({int(p) for p in blocked_raw if str(p).isdigit()})
        singbox_status = str(payload.get("singbox_status") or "unknown").strip().lower()
        node_id = str(payload.get("node_id") or "").strip()
        node_ip = str(payload.get("node_ip") or "").strip()
        hostname = str(payload.get("hostname") or "").strip()
        agent_ver = str(payload.get("agent_version") or "1.0").strip()

        with self._lock, self._connect() as conn:
            ag = dict(conn.execute("SELECT * FROM agent_status WHERE id = 1").fetchone())

            # Agent recovery notification if it was previously offline
            if ag.get("offline_alerted"):
                self._add_alert_conn(
                    conn,
                    "info",
                    "agent_online",
                    "采集端心跳已恢复",
                    f"节点 {node_id or ag['node_id']} 重新上线，恢复每分钟数据上报。",
                    tz,
                    ts=ts,
                )

            # sing-box health alert / recovery
            sb_alerted = int(ag.get("singbox_alerted") or 0)
            if singbox_status != "active":
                if not sb_alerted:
                    self._add_alert_conn(
                        conn,
                        "danger",
                        "singbox_down",
                        "采集端 sing-box 服务状态异常",
                        f"节点 {node_id or ag['node_id']} 上报 sing-box 当前状态为：{singbox_status}",
                        tz,
                        ts=ts,
                    )
                    sb_alerted = 1
            elif sb_alerted:
                self._add_alert_conn(
                    conn,
                    "info",
                    "singbox_ok",
                    "采集端 sing-box 服务已恢复正常",
                    f"节点 {node_id or ag['node_id']} sing-box 恢复 active 运行状态。",
                    tz,
                    ts=ts,
                )
                sb_alerted = 0

            conn.execute(
                """
                UPDATE agent_status
                SET node_id = CASE WHEN ? != '' THEN ? ELSE node_id END,
                    node_ip = CASE WHEN ? != '' THEN ? ELSE node_ip END,
                    singbox_status = ?,
                    blocked_ports_json = ?,
                    last_heartbeat_ts = ?,
                    last_report_at = ?,
                    agent_version = ?,
                    hostname = ?,
                    offline_alerted = 0,
                    singbox_alerted = ?
                WHERE id = 1
                """,
                (
                    node_id,
                    node_id,
                    node_ip,
                    node_ip,
                    singbox_status,
                    json.dumps(blocked_ports),
                    ts,
                    now_str,
                    agent_ver,
                    hostname,
                    sb_alerted,
                ),
            )

            for key in ("a", "b"):
                item = friends_in.get(key)
                if not isinstance(item, dict):
                    continue
                fr = dict(conn.execute("SELECT * FROM friends WHERE key = ?", (key,)).fetchone())
                new_raw = max(0, int(item.get("raw_bytes") or 0))
                conns = max(0, int(item.get("conns") or 0))
                raw_ips = item.get("ips") or []
                clean_ips = sorted({str(ip).strip() for ip in raw_ips if str(ip).strip()})
                ip_count = len(clean_ips)
                actual_blocked = 1 if int(fr["port"]) in blocked_ports else 0

                last_raw = fr["last_raw_bytes"]
                last_ts = fr["last_report_ts"]

                # --- Rollover / Reboot-Safe Delta Calculation ---
                carry_only = False
                if last_raw is None:
                    if new_raw > MID_MONTH_BASELINE_THRESHOLD:
                        # Existing mid-month counter baseline: credit month/total without fake daily/rate spike
                        carry_only = True
                        delta = 0
                        conn.execute(
                            """
                            INSERT INTO monthly_carry (friend_key, ym, carry_bytes)
                            VALUES (?, ?, ?)
                            ON CONFLICT(friend_key, ym) DO UPDATE SET carry_bytes = carry_bytes + excluded.carry_bytes
                            """,
                            (key, ym, new_raw),
                        )
                        conn.execute(
                            "UPDATE friends SET total_bytes = total_bytes + ? WHERE key = ?",
                            (new_raw, key),
                        )
                    else:
                        delta = new_raw
                elif new_raw >= int(last_raw):
                    delta = new_raw - int(last_raw)
                else:
                    # Counter reset (monthly reset on 1st 00:01 OR server reboot)
                    delta = new_raw
                    self._add_alert_conn(
                        conn,
                        "info",
                        "counter_reset",
                        f"{fr['display_name']} 底层计数器归零（已无缝衔接）",
                        f"检测到 nftables 计数器从 {int(last_raw):,} 归零至 {new_raw:,}（节点重启或月初重置），历史累计流量已完整保留。",
                        tz,
                        friend_key=key,
                        ts=ts,
                    )

                # Real-time Mbps estimation (guard first report & tiny dt)
                if last_ts is not None and not carry_only:
                    dt_sec = max(15, min(600, ts - int(last_ts)))
                    mbps = round((delta * 8.0) / (dt_sec * 1_000_000.0), 3)
                else:
                    mbps = 0.0

                # --- Online Determination & Duration ---
                is_active = 1 if (conns > 0 or delta > ACTIVE_DELTA_THRESHOLD_BYTES) else 0
                prev_session_start = fr["session_start_ts"]
                if is_active:
                    # If previous heartbeat was > 4 min ago (agent hiccup), start fresh streak
                    if prev_session_start is None or (last_ts is not None and (ts - int(last_ts)) > 240):
                        session_start = ts
                    else:
                        session_start = int(prev_session_start)
                    last_active_ts = ts
                else:
                    session_start = None
                    last_active_ts = fr["last_active_ts"]

                # Credit 1 active minute if active (avoid double counting if 2 pushes arrive within <35s)
                add_min = 0
                if is_active:
                    if last_ts is None or (ts - int(last_ts)) >= 35:
                        add_min = 1

                # Accumulate daily_stats & hourly_activity
                conn.execute(
                    """
                    INSERT INTO daily_stats (friend_key, stat_date, ym, bytes_used, active_minutes, peak_conns, peak_ips)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(friend_key, stat_date) DO UPDATE SET
                        bytes_used = bytes_used + excluded.bytes_used,
                        active_minutes = active_minutes + excluded.active_minutes,
                        peak_conns = MAX(peak_conns, excluded.peak_conns),
                        peak_ips = MAX(peak_ips, excluded.peak_ips)
                    """,
                    (key, stat_date, ym, delta, add_min, conns, ip_count),
                )

                conn.execute(
                    """
                    INSERT INTO hourly_activity (friend_key, stat_date, hour, active_minutes, bytes_used, peak_ips)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(friend_key, stat_date, hour) DO UPDATE SET
                        active_minutes = MIN(60, active_minutes + excluded.active_minutes),
                        bytes_used = bytes_used + excluded.bytes_used,
                        peak_ips = MAX(peak_ips, excluded.peak_ips)
                    """,
                    (key, stat_date, hour, add_min, delta, ip_count),
                )

                conn.execute(
                    """
                    INSERT INTO minute_samples (friend_key, ts, raw_bytes, delta_bytes, mbps, conns, ip_count, ips_json, is_active, blocked)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, ts, new_raw, delta, mbps, conns, ip_count, json.dumps(clean_ips), is_active, actual_blocked),
                )

                # --- Multi-IP Anti-Sharing Alert (>= 2 unique public IPs in same minute, 15m cooldown) ---
                last_mip_ts = int(fr.get("last_multi_ip_alert_ts") or 0)
                if ip_count >= 2 and (ts - last_mip_ts) >= 900:
                    self._add_alert_conn(
                        conn,
                        "warn",
                        "multi_ip",
                        f"{fr['display_name']} 检测到 {ip_count} 个公网 IP 并发",
                        f"端口 {fr['port']} 同一分钟出现多个来源 IP（{', '.join(clean_ips[:6])}），疑似多设备同时在线或转借他人。",
                        tz,
                        friend_key=key,
                        ts=ts,
                    )
                    last_mip_ts = ts

                # --- Monthly Quota Threshold Alerts (80% / 95% / 100%) ---
                month_bytes = self._get_month_bytes_conn(conn, key, ym)
                quota_gb = max(0.01, float(fr["quota_gb"]))
                pct = (month_bytes / (quota_gb * (1024 ** 3))) * 100.0
                prev_q_ym = fr.get("last_quota_alert_ym") or ""
                prev_q_lvl = int(fr.get("last_quota_alert_lvl") or 0) if prev_q_ym == ym else 0
                new_q_lvl = prev_q_lvl

                if pct >= 100.0 and prev_q_lvl < 100:
                    self._add_alert_conn(
                        conn,
                        "danger",
                        "quota",
                        f"{fr['display_name']} 本月流量已用尽 ({pct:.1f}%)",
                        f"本月已用 {month_bytes / (1024 ** 3):.2f} GB / 配额 {quota_gb:.1f} GB。",
                        tz,
                        friend_key=key,
                        ts=ts,
                    )
                    new_q_lvl = 100
                elif pct >= 95.0 and prev_q_lvl < 95:
                    self._add_alert_conn(
                        conn,
                        "danger",
                        "quota",
                        f"{fr['display_name']} 本月流量即将耗尽 ({pct:.1f}%)",
                        f"本月已用 {month_bytes / (1024 ** 3):.2f} GB / 配额 {quota_gb:.1f} GB。",
                        tz,
                        friend_key=key,
                        ts=ts,
                    )
                    new_q_lvl = 95
                elif pct >= 80.0 and prev_q_lvl < 80:
                    self._add_alert_conn(
                        conn,
                        "warn",
                        "quota",
                        f"{fr['display_name']} 本月流量已超 80% ({pct:.1f}%)",
                        f"本月已用 {month_bytes / (1024 ** 3):.2f} GB / 配额 {quota_gb:.1f} GB。",
                        tz,
                        friend_key=key,
                        ts=ts,
                    )
                    new_q_lvl = 80

                conn.execute(
                    """
                    UPDATE friends
                    SET last_raw_bytes = ?,
                        last_report_ts = ?,
                        last_active_ts = ?,
                        current_conns = ?,
                        current_ips_json = ?,
                        current_ip_count = ?,
                        current_mbps = ?,
                        actual_blocked = ?,
                        is_online = ?,
                        session_start_ts = ?,
                        total_bytes = total_bytes + ?,
                        total_active_minutes = total_active_minutes + ?,
                        last_delta_bytes = ?,
                        last_quota_alert_ym = ?,
                        last_quota_alert_lvl = ?,
                        last_multi_ip_alert_ts = ?
                    WHERE key = ?
                    """,
                    (
                        new_raw,
                        ts,
                        last_active_ts,
                        conns,
                        json.dumps(clean_ips),
                        ip_count,
                        mbps,
                        actual_blocked,
                        is_active,
                        session_start,
                        delta,
                        add_min,
                        delta,
                        ym if new_q_lvl > 0 else prev_q_ym,
                        new_q_lvl,
                        last_mip_ts,
                        key,
                    ),
                )

            # Prune minute_samples older than 48 hours to keep SQLite ultra-compact
            conn.execute("DELETE FROM minute_samples WHERE ts < ?", (ts - 48 * 3600,))

        policy = self.get_desired_policy(tz)
        return {"ok": True, "server_time": now_str, **policy}

    def check_heartbeat_timeout(self, tz: datetime.timezone):
        """Called periodically by background thread to record agent_offline alert after 3m silence."""
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            ag = dict(conn.execute("SELECT * FROM agent_status WHERE id = 1").fetchone())
            last_hb = ag.get("last_heartbeat_ts")
            if last_hb is None:
                return
            age = now_ts - int(last_hb)
            if age > HEARTBEAT_OFFLINE_SEC and not ag.get("offline_alerted"):
                self._add_alert_conn(
                    conn,
                    "danger",
                    "agent_offline",
                    "采集端失联 / 心跳超时",
                    f"已超过 {age // 60} 分钟未收到节点 {ag['node_id']} ({ag['node_ip']}) 的上报心跳，请检查采集端网络或 cron 服务。",
                    tz,
                    ts=now_ts,
                )
                conn.execute("UPDATE agent_status SET offline_alerted = 1 WHERE id = 1")

    def update_friend_settings(self, friend_key: str, data: dict, tz: datetime.timezone) -> dict:
        if friend_key not in ("a", "b"):
            raise ValueError("无效的好友标识（仅支持 a 或 b）")
        with self._lock, self._connect() as conn:
            old = dict(conn.execute("SELECT * FROM friends WHERE key = ?", (friend_key,)).fetchone())
            display_name = str(data.get("display_name", old["display_name"])).strip()[:32] or old["display_name"]
            try:
                quota_gb = round(max(0.5, min(10000.0, float(data.get("quota_gb", old["quota_gb"])))), 2)
            except (TypeError, ValueError):
                raise ValueError("月流量配额必须是有效数字（GB）")
            manual_blocked = 1 if data.get("manual_blocked", old["manual_blocked"]) else 0
            auto_quota_block = 1 if data.get("auto_quota_block", old["auto_quota_block"]) else 0
            notes = str(data.get("notes", old["notes"])).strip()[:120]

            conn.execute(
                """
                UPDATE friends
                SET display_name = ?, quota_gb = ?, manual_blocked = ?, auto_quota_block = ?, notes = ?
                WHERE key = ?
                """,
                (display_name, quota_gb, manual_blocked, auto_quota_block, notes, friend_key),
            )

            if manual_blocked != int(old["manual_blocked"]):
                action = "手动临时停用（待采集端 ≤1 分钟同步封停）" if manual_blocked else "恢复放行（待采集端 ≤1 分钟同步解封）"
                self._add_alert_conn(
                    conn,
                    "warn" if manual_blocked else "info",
                    "policy",
                    f"{display_name}：{action}",
                    f"端口 {old['port']} 期望状态已切换，下次采集端心跳回包将自动下发至 nftables。",
                    tz,
                    friend_key=friend_key,
                )
            elif quota_gb != float(old["quota_gb"]) or display_name != old["display_name"]:
                self._add_alert_conn(
                    conn,
                    "info",
                    "policy",
                    f"已更新 {display_name} 配置",
                    f"月流量配额：{quota_gb} GB，超额自动停用：{'开启' if auto_quota_block else '关闭'}。",
                    tz,
                    friend_key=friend_key,
                )

            return dict(conn.execute("SELECT * FROM friends WHERE key = ?", (friend_key,)).fetchone())

    def update_node_info(self, data: dict) -> dict:
        with self._lock, self._connect() as conn:
            old = dict(conn.execute("SELECT * FROM agent_status WHERE id = 1").fetchone())
            node_id = str(data.get("node_id", old["node_id"])).strip()[:64] or old["node_id"]
            node_ip = str(data.get("node_ip", old["node_ip"])).strip()[:64] or old["node_ip"]
            landing_note = str(data.get("landing_note", old["landing_note"])).strip()[:120]
            rate_limit_text = str(data.get("rate_limit_text", old["rate_limit_text"])).strip()[:40]
            conn.execute(
                """
                UPDATE agent_status
                SET node_id = ?, node_ip = ?, landing_note = ?, rate_limit_text = ?
                WHERE id = 1
                """,
                (node_id, node_ip, landing_note, rate_limit_text),
            )
            fg_config.update(
                {
                    "NODE_ID": node_id,
                    "NODE_IP": node_ip,
                    "LANDING_NOTE": landing_note,
                    "RATE_LIMIT_TEXT": rate_limit_text,
                }
            )
            return dict(conn.execute("SELECT * FROM agent_status WHERE id = 1").fetchone())

    def get_dashboard(self, tz: datetime.timezone, days: int = 7) -> dict:
        days = 30 if int(days) >= 30 else 7
        now_ts = int(time.time())
        now_dt = datetime.datetime.fromtimestamp(now_ts, tz=tz)
        today_str = now_dt.strftime("%Y-%m-%d")
        ym = now_dt.strftime("%Y-%m")

        # Build date list for requested window (oldest -> newest)
        date_list = [(now_dt.date() - datetime.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        days7_list = [(now_dt.date() - datetime.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]

        with self._lock, self._connect() as conn:
            ag = dict(conn.execute("SELECT * FROM agent_status WHERE id = 1").fetchone())
            last_hb = ag.get("last_heartbeat_ts")
            hb_age = (now_ts - int(last_hb)) if last_hb is not None else None
            agent_online = (hb_age is not None) and (hb_age <= HEARTBEAT_OFFLINE_SEC)
            agent_ever_seen = last_hb is not None

            node_info = {
                "node_id": ag["node_id"],
                "node_ip": ag["node_ip"],
                "landing_note": ag["landing_note"],
                "rate_limit_text": ag["rate_limit_text"],
                "singbox_status": ag["singbox_status"],
                "blocked_ports": json.loads(ag["blocked_ports_json"] or "[]"),
                "last_heartbeat_ts": last_hb,
                "last_report_at": ag["last_report_at"],
                "heartbeat_age_sec": hb_age,
                "agent_online": agent_online,
                "agent_ever_seen": agent_ever_seen,
                "offline_timeout_sec": HEARTBEAT_OFFLINE_SEC,
                "hostname": ag.get("hostname") or "",
                "agent_version": ag.get("agent_version") or "",
            }

            friends_out = []
            for key in ("a", "b"):
                fr = dict(conn.execute("SELECT * FROM friends WHERE key = ?", (key,)).fetchone())
                today_row = conn.execute(
                    "SELECT bytes_used, active_minutes, peak_conns, peak_ips FROM daily_stats WHERE friend_key = ? AND stat_date = ?",
                    (key, today_str),
                ).fetchone()
                today_bytes = int(today_row["bytes_used"]) if today_row else 0
                today_min = int(today_row["active_minutes"]) if today_row else 0

                month_bytes = self._get_month_bytes_conn(conn, key, ym)
                month_min_row = conn.execute(
                    "SELECT COALESCE(SUM(active_minutes), 0) AS m FROM daily_stats WHERE friend_key = ? AND ym = ?",
                    (key, ym),
                ).fetchone()
                month_min = int(month_min_row["m"] or 0)

                quota_gb = max(0.01, float(fr["quota_gb"]))
                quota_bytes = quota_gb * (1024 ** 3)
                quota_pct = round((month_bytes / quota_bytes) * 100.0, 2)
                quota_exceeded = bool(fr["auto_quota_block"]) and (month_bytes >= quota_bytes)
                desired_blocked = bool(fr["manual_blocked"]) or quota_exceeded
                actual_blocked = bool(fr["actual_blocked"])

                # Status computation
                is_live_online = bool(fr["is_online"]) and agent_online and (not actual_blocked)
                if actual_blocked:
                    status = "blocked"
                elif is_live_online:
                    status = "online"
                else:
                    status = "offline"

                streak_min = 0
                if is_live_online and fr.get("session_start_ts"):
                    streak_min = max(1, int(round((now_ts - int(fr["session_start_ts"])) / 60.0)) + 1)

                last_act_ts = fr.get("last_active_ts")
                last_act_str = self._fmt_dt(int(last_act_ts), tz) if last_act_ts else ""
                last_act_ago = max(0, now_ts - int(last_act_ts)) if last_act_ts else None

                # 24-hour today activity heatmap
                hr_rows = {
                    int(r["hour"]): dict(r)
                    for r in conn.execute(
                        "SELECT hour, active_minutes, bytes_used, peak_ips FROM hourly_activity WHERE friend_key = ? AND stat_date = ?",
                        (key, today_str),
                    ).fetchall()
                }
                hourly_24 = [
                    {
                        "hour": h,
                        "active_minutes": int(hr_rows[h]["active_minutes"]) if h in hr_rows else 0,
                        "bytes_used": int(hr_rows[h]["bytes_used"]) if h in hr_rows else 0,
                        "peak_ips": int(hr_rows[h]["peak_ips"]) if h in hr_rows else 0,
                    }
                    for h in range(24)
                ]

                # Daily traffic series (7 or 30 days)
                d_rows = {
                    r["stat_date"]: dict(r)
                    for r in conn.execute(
                        "SELECT stat_date, bytes_used, active_minutes, peak_conns, peak_ips FROM daily_stats WHERE friend_key = ? AND stat_date >= ?",
                        (key, date_list[0]),
                    ).fetchall()
                }
                daily_traffic = [
                    {
                        "date": d,
                        "label": d[5:],
                        "bytes_used": int(d_rows[d]["bytes_used"]) if d in d_rows else 0,
                        "active_minutes": int(d_rows[d]["active_minutes"]) if d in d_rows else 0,
                    }
                    for d in date_list
                ]
                daily_duration_7d = [
                    {
                        "date": d,
                        "label": d[5:],
                        "active_minutes": int(d_rows[d]["active_minutes"]) if d in d_rows else 0,
                    }
                    for d in days7_list
                ]

                ips = json.loads(fr["current_ips_json"] or "[]") if agent_online else []
                friends_out.append(
                    {
                        "key": key,
                        "display_name": fr["display_name"],
                        "port": int(fr["port"]),
                        "counter_name": fr["counter_name"],
                        "quota_gb": quota_gb,
                        "manual_blocked": bool(fr["manual_blocked"]),
                        "auto_quota_block": bool(fr["auto_quota_block"]),
                        "desired_blocked": desired_blocked,
                        "actual_blocked": actual_blocked,
                        "policy_synced": (desired_blocked == actual_blocked) if agent_ever_seen else True,
                        "notes": fr["notes"],
                        "status": status,
                        "is_online": is_live_online,
                        "current_mbps": float(fr["current_mbps"]) if agent_online else 0.0,
                        "current_conns": int(fr["current_conns"]) if agent_online else 0,
                        "current_ips": ips,
                        "current_ip_count": len(ips),
                        "multi_ip_warning": len(ips) >= 2,
                        "streak_minutes": streak_min,
                        "today_bytes": today_bytes,
                        "month_bytes": month_bytes,
                        "total_bytes": int(fr["total_bytes"] or 0),
                        "quota_pct": quota_pct,
                        "today_active_minutes": today_min,
                        "month_active_minutes": month_min,
                        "total_active_minutes": int(fr["total_active_minutes"] or 0),
                        "last_active_at": last_act_str,
                        "last_active_ago_sec": last_act_ago,
                        "last_delta_bytes": int(fr["last_delta_bytes"] or 0),
                        "hourly_24": hourly_24,
                        "daily_traffic": daily_traffic,
                        "daily_duration_7d": daily_duration_7d,
                    }
                )

            alerts = [
                dict(r)
                for r in conn.execute("SELECT * FROM alert_events ORDER BY id DESC LIMIT 40").fetchall()
            ]

            return {
                "server_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "current_hour": now_dt.hour,
                "days": days,
                "node": node_info,
                "friends": friends_out,
                "alerts": alerts,
            }


fg_db = FriendMonitorDB()
