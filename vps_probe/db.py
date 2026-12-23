import datetime
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ["BOT_DATA_DIR"]) if os.environ.get("BOT_DATA_DIR") else (BASE_DIR / "data")
ENV_PATH = Path(os.environ["BOT_ENV_FILE"]) if os.environ.get("BOT_ENV_FILE") else (BASE_DIR / ".env")
DB_PATH = DATA_DIR / "probe.db"


class ProbeConfig:
    DEFAULTS = {
        "PROBE_BOT_TOKEN": "",
        "OWNER_CHAT_ID": "",
        "HOST": "0.0.0.0",
        "PORT": "8081",
        "ADMIN_PASSWORD": "",
        "PUBLIC_VIEW": "1",
        "PUBLIC_URL": "",
        "TZ_OFFSET": "8",
        "TELEGRAM_PROXY": "",
        "OFFLINE_SECONDS": "90",
        "ALERT_CPU_PCT": "90",
        "ALERT_MEM_PCT": "90",
        "ALERT_DISK_PCT": "88",
        "ALERT_TRAFFIC_PCT": "85",
        "ALERT_COOLDOWN_MIN": "30",
    }

    def __init__(self, env_path: Path = ENV_PATH):
        self.env_path = env_path
        self._lock = threading.RLock()
        self._vals = dict(self.DEFAULTS)
        self.reload()

    def reload(self):
        with self._lock:
            vals = dict(self.DEFAULTS)
            if self.env_path.exists():
                try:
                    for raw in self.env_path.read_text(encoding="utf-8").splitlines():
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                            v = v[1:-1]
                        if k in vals:
                            vals[k] = v
                except Exception:
                    pass

            # Support fallback env var names too
            alias_map = {
                "PROBE_BOT_TOKEN": ("PROBE_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"),
                "OWNER_CHAT_ID": ("OWNER_CHAT_ID", "TELEGRAM_CHAT_ID"),
            }
            for k in self.DEFAULTS:
                candidates = alias_map.get(k, (k,))
                for env_k in candidates:
                    ev = os.environ.get(env_k)
                    if ev is not None and ev != "":
                        vals[k] = ev.strip()
                        break

            self._vals = vals

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            return self._vals.get(key, default)

    def get_int(self, key: str, default: int) -> int:
        try:
            return int(float(self.get(key, str(default))))
        except ValueError:
            return default

    def get_float(self, key: str, default: float) -> float:
        try:
            return float(self.get(key, str(default)))
        except ValueError:
            return default

    def get_all(self) -> dict:
        with self._lock:
            return dict(self._vals)

    def update(self, updates: dict):
        with self._lock:
            for k, v in updates.items():
                if k in self.DEFAULTS and v is not None:
                    self._vals[k] = str(v).strip()
            lines = [f"{k}={self._vals[k]}" for k in self.DEFAULTS]
            try:
                self.env_path.parent.mkdir(parents=True, exist_ok=True)
                self.env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except Exception:
                pass

    def get_timezone(self) -> datetime.timezone:
        raw = self.get("TZ_OFFSET", "8").strip().lower()
        if raw != "auto":
            try:
                h = float(raw)
                if -14 <= h <= 14:
                    return datetime.timezone(datetime.timedelta(hours=h))
            except ValueError:
                pass
        off = datetime.datetime.now().astimezone().utcoffset()
        return datetime.timezone(off if off is not None else datetime.timedelta(hours=8))


probe_config = ProbeConfig()


class ProbeDB:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        DATA_DIR.mkdir(parents=True, exist_ok=True)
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
                CREATE TABLE IF NOT EXISTS nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    region TEXT NOT NULL DEFAULT '🇺🇸 US',
                    provider TEXT NOT NULL DEFAULT '',
                    probe_mode TEXT NOT NULL DEFAULT 'agent',  -- 'local', 'agent', 'tcp', 'http'
                    target_host TEXT NOT NULL DEFAULT '',      -- for tcp/http or optional ping check
                    target_port INTEGER NOT NULL DEFAULT 22,
                    node_token TEXT NOT NULL UNIQUE,
                    price_label TEXT NOT NULL DEFAULT '',      -- e.g. '$2.99/mo'
                    expire_date TEXT NOT NULL DEFAULT '',      -- YYYY-MM-DD
                    traffic_limit_gb REAL NOT NULL DEFAULT 0,  -- 0 = unlimited
                    traffic_mode TEXT NOT NULL DEFAULT 'both', -- 'both' (in+out) or 'out'
                    reset_day INTEGER NOT NULL DEFAULT 1,      -- 1..31 monthly reset day
                    traffic_cycle_key TEXT NOT NULL DEFAULT '',
                    traffic_offset_rx INTEGER NOT NULL DEFAULT 0,
                    traffic_offset_tx INTEGER NOT NULL DEFAULT 0,
                    traffic_acc_rx INTEGER NOT NULL DEFAULT 0,
                    traffic_acc_tx INTEGER NOT NULL DEFAULT 0,
                    last_raw_rx INTEGER NOT NULL DEFAULT 0,
                    last_raw_tx INTEGER NOT NULL DEFAULT 0,

                    -- Latest live telemetry snapshot
                    is_online INTEGER NOT NULL DEFAULT 0,
                    last_seen_ts INTEGER NOT NULL DEFAULT 0,
                    offline_since_ts INTEGER NOT NULL DEFAULT 0,
                    fail_streak INTEGER NOT NULL DEFAULT 0,
                    high_cpu_streak INTEGER NOT NULL DEFAULT 0,

                    os_info TEXT NOT NULL DEFAULT '',
                    cpu_cores INTEGER NOT NULL DEFAULT 0,
                    cpu_pct REAL NOT NULL DEFAULT 0.0,
                    mem_total_mb REAL NOT NULL DEFAULT 0.0,
                    mem_used_mb REAL NOT NULL DEFAULT 0.0,
                    mem_pct REAL NOT NULL DEFAULT 0.0,
                    swap_total_mb REAL NOT NULL DEFAULT 0.0,
                    swap_used_mb REAL NOT NULL DEFAULT 0.0,
                    disk_total_gb REAL NOT NULL DEFAULT 0.0,
                    disk_used_gb REAL NOT NULL DEFAULT 0.0,
                    disk_pct REAL NOT NULL DEFAULT 0.0,
                    net_rx_bps REAL NOT NULL DEFAULT 0.0,
                    net_tx_bps REAL NOT NULL DEFAULT 0.0,
                    load_1 REAL NOT NULL DEFAULT 0.0,
                    load_5 REAL NOT NULL DEFAULT 0.0,
                    load_15 REAL NOT NULL DEFAULT 0.0,
                    uptime_sec INTEGER NOT NULL DEFAULT 0,
                    ping_ms REAL NOT NULL DEFAULT 0.0,

                    alert_enabled INTEGER NOT NULL DEFAULT 1,
                    alert_state_json TEXT NOT NULL DEFAULT '{}',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alert_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id INTEGER,
                    node_name TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Non-destructive column migration for existing databases
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()
            }
            if "last_check_ts" not in existing_cols:
                conn.execute("ALTER TABLE nodes ADD COLUMN last_check_ts INTEGER NOT NULL DEFAULT 0")
            if "last_error" not in existing_cols:
                conn.execute("ALTER TABLE nodes ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
            # Auto-seed "本机服务器 (Local Host)" on brand-new database so panel shows live metrics immediately!
            count = conn.execute("SELECT COUNT(*) AS c FROM nodes").fetchone()["c"]
            if count == 0:
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    """
                    INSERT INTO nodes (
                        name, region, provider, probe_mode, node_token,
                        price_label, traffic_limit_gb, alert_enabled, sort_order, created_at
                    ) VALUES (?, ?, ?, 'local', ?, '', 500, 1, 0, ?)
                    """,
                    ("本机服务器 (Master)", "🇺🇸 LA", "Evoxt", secrets.token_hex(16), now_str),
                )

    @staticmethod
    def _current_cycle_key(today: datetime.date, reset_day: int) -> str:
        r_day = max(1, min(28, int(reset_day or 1)))
        if today.day >= r_day:
            return f"{today.year:04d}-{today.month:02d}"
        prev_month_end = today.replace(day=1) - datetime.timedelta(days=1)
        return f"{prev_month_end.year:04d}-{prev_month_end.month:02d}"

    def get_mute_until(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_meta WHERE key = 'mute_until_ts'").fetchone()
            return int(row["value"]) if row and str(row["value"]).isdigit() else 0

    def set_mute_until(self, ts: int):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_meta (key, value) VALUES ('mute_until_ts', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(max(0, int(ts))),),
            )

    def add_alert_log(self, node_id: Optional[int], node_name: str, level: str, message: str, tz: datetime.timezone):
        now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO alert_logs (node_id, node_name, level, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (node_id, node_name, level, message[:500], now_str),
            )
            conn.execute(
                "DELETE FROM alert_logs WHERE id NOT IN (SELECT id FROM alert_logs ORDER BY id DESC LIMIT 100)"
            )

    def list_alert_logs(self, limit: int = 25) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM alert_logs ORDER BY id DESC LIMIT ?", (max(1, min(100, limit)),)
            ).fetchall()
            return [dict(r) for r in rows]

    def list_nodes(self, include_secrets: bool = False) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM nodes ORDER BY sort_order ASC, id ASC").fetchall()
            result = []
            for r in rows:
                d = dict(r)
                # Compute monthly used traffic in GB
                rx = int(d.get("traffic_acc_rx") or 0)
                tx = int(d.get("traffic_acc_tx") or 0)
                used_bytes = tx if d.get("traffic_mode") == "out" else (rx + tx)
                d["traffic_used_gb"] = round(used_bytes / (1024 ** 3), 2)
                d["traffic_rx_gb"] = round(rx / (1024 ** 3), 2)
                d["traffic_tx_gb"] = round(tx / (1024 ** 3), 2)
                lim = float(d.get("traffic_limit_gb") or 0.0)
                d["traffic_pct"] = round(d["traffic_used_gb"] * 100.0 / lim, 1) if lim > 0 else 0.0

                if not include_secrets:
                    d.pop("node_token", None)
                    d.pop("target_host", None)
                result.append(d)
            return result

    def get_node(self, node_id: int, include_secrets: bool = True) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            if not include_secrets:
                d.pop("node_token", None)
                d.pop("target_host", None)
            return d

    def get_node_by_token(self, token: str) -> Optional[dict]:
        clean = (token or "").strip()
        if not clean:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE node_token = ?", (clean,)).fetchone()
            return dict(row) if row else None

    def create_node(self, data: dict, tz: datetime.timezone) -> dict:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("服务器名称不能为空")

        probe_mode = str(data.get("probe_mode") or "agent").strip()
        if probe_mode not in ("local", "agent", "tcp", "http"):
            probe_mode = "agent"

        target_host = str(data.get("target_host") or "").strip()
        try:
            target_port = max(1, min(65535, int(data.get("target_port") or 22)))
        except ValueError:
            target_port = 22

        if probe_mode in ("tcp", "http") and not target_host:
            raise ValueError("主动检测模式（TCP/HTTP）必须填写目标 IP 或网址")

        region = str(data.get("region") or "🇺🇸 US").strip() or "🌐 VPS"
        provider = str(data.get("provider") or "").strip()
        price_label = str(data.get("price_label") or "").strip()
        expire_date = str(data.get("expire_date") or "").strip()[:10]
        try:
            traffic_limit_gb = round(max(0.0, float(data.get("traffic_limit_gb") or 0.0)), 2)
        except ValueError:
            traffic_limit_gb = 0.0
        traffic_mode = "out" if data.get("traffic_mode") == "out" else "both"
        try:
            reset_day = max(1, min(31, int(data.get("reset_day") or 1)))
        except ValueError:
            reset_day = 1

        alert_enabled = 1 if data.get("alert_enabled", True) else 0
        try:
            sort_order = int(data.get("sort_order") or 0)
        except ValueError:
            sort_order = 0
        notes = str(data.get("notes") or "").strip()
        now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")
        tok = secrets.token_hex(16)

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO nodes (
                    name, region, provider, probe_mode, target_host, target_port,
                    node_token, price_label, expire_date, traffic_limit_gb,
                    traffic_mode, reset_day, alert_enabled, sort_order, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    region,
                    provider,
                    probe_mode,
                    target_host,
                    target_port,
                    tok,
                    price_label,
                    expire_date,
                    traffic_limit_gb,
                    traffic_mode,
                    reset_day,
                    alert_enabled,
                    sort_order,
                    notes,
                    now_str,
                ),
            )
            new_id = cur.lastrowid
        return self.get_node(new_id, include_secrets=True)

    def update_node(self, node_id: int, data: dict) -> dict:
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if not old:
                raise ValueError("服务器节点不存在")

            name = str(data.get("name", old["name"])).strip()
            if not name:
                raise ValueError("服务器名称不能为空")
            probe_mode = str(data.get("probe_mode", old["probe_mode"])).strip()
            if probe_mode not in ("local", "agent", "tcp", "http"):
                probe_mode = old["probe_mode"]
            target_host = str(data.get("target_host", old["target_host"])).strip()
            target_port = max(1, min(65535, int(data.get("target_port", old["target_port"]) or 22)))

            if probe_mode in ("tcp", "http") and not target_host:
                raise ValueError("主动检测模式（TCP/HTTP）必须填写目标 IP 或网址")

            region = str(data.get("region", old["region"])).strip() or "🌐 VPS"
            provider = str(data.get("provider", old["provider"])).strip()
            price_label = str(data.get("price_label", old["price_label"])).strip()
            expire_date = str(data.get("expire_date", old["expire_date"])).strip()[:10]
            traffic_limit_gb = round(max(0.0, float(data.get("traffic_limit_gb", old["traffic_limit_gb"]) or 0.0)), 2)
            traffic_mode = "out" if data.get("traffic_mode", old["traffic_mode"]) == "out" else "both"
            reset_day = max(1, min(31, int(data.get("reset_day", old["reset_day"]) or 1)))
            alert_enabled = 1 if data.get("alert_enabled", old["alert_enabled"]) else 0
            sort_order = int(data.get("sort_order", old["sort_order"]) or 0)
            notes = str(data.get("notes", old["notes"])).strip()

            tok = old["node_token"]
            if data.get("regenerate_token"):
                tok = secrets.token_hex(16)

            conn.execute(
                """
                UPDATE nodes SET
                    name = ?, region = ?, provider = ?, probe_mode = ?,
                    target_host = ?, target_port = ?, node_token = ?,
                    price_label = ?, expire_date = ?, traffic_limit_gb = ?,
                    traffic_mode = ?, reset_day = ?, alert_enabled = ?,
                    sort_order = ?, notes = ?
                WHERE id = ?
                """,
                (
                    name,
                    region,
                    provider,
                    probe_mode,
                    target_host,
                    target_port,
                    tok,
                    price_label,
                    expire_date,
                    traffic_limit_gb,
                    traffic_mode,
                    reset_day,
                    alert_enabled,
                    sort_order,
                    notes,
                    node_id,
                ),
            )
            if data.get("reset_traffic_now"):
                conn.execute("UPDATE nodes SET traffic_acc_rx = 0, traffic_acc_tx = 0 WHERE id = ?", (node_id,))
        return self.get_node(node_id, include_secrets=True)

    def delete_node(self, node_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM nodes WHERE id = ?", (node_id,))
            return cur.rowcount > 0

    # -------- Telemetry Ingestion & Traffic Accumulation --------

    def record_agent_metrics(self, node_id: int, metrics: dict, tz: datetime.timezone) -> Optional[dict]:
        """Update live telemetry from local collector or remote agent push."""
        now_ts = int(time.time())
        today = datetime.datetime.now(tz=tz).date()

        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if not row:
                return None

            was_offline_since = int(row["offline_since_ts"] or 0)
            cycle_key = self._current_cycle_key(today, row["reset_day"])

            raw_rx = max(0, int(metrics.get("total_rx_bytes") or 0))
            raw_tx = max(0, int(metrics.get("total_tx_bytes") or 0))
            prev_raw_rx = int(row["last_raw_rx"] or 0)
            prev_raw_tx = int(row["last_raw_tx"] or 0)

            acc_rx = int(row["traffic_acc_rx"] or 0)
            acc_tx = int(row["traffic_acc_tx"] or 0)

            if row["traffic_cycle_key"] != cycle_key:
                # New billing month started -> reset monthly accumulators
                acc_rx = 0
                acc_tx = 0
            elif prev_raw_rx > 0 or prev_raw_tx > 0:
                # Accumulate positive deltas (handles VPS reboot gracefully when raw counter resets to 0!)
                delta_rx = (raw_rx - prev_raw_rx) if raw_rx >= prev_raw_rx else raw_rx
                delta_tx = (raw_tx - prev_raw_tx) if raw_tx >= prev_raw_tx else raw_tx
                acc_rx += max(0, delta_rx)
                acc_tx += max(0, delta_tx)

            cpu_pct = round(max(0.0, min(100.0, float(metrics.get("cpu_pct") or 0.0))), 1)
            mem_total = round(max(0.0, float(metrics.get("mem_total_mb") or 0.0)), 1)
            mem_used = round(max(0.0, float(metrics.get("mem_used_mb") or 0.0)), 1)
            mem_pct = round((mem_used * 100.0 / mem_total), 1) if mem_total > 0 else 0.0

            swap_total = round(max(0.0, float(metrics.get("swap_total_mb") or 0.0)), 1)
            swap_used = round(max(0.0, float(metrics.get("swap_used_mb") or 0.0)), 1)

            disk_total = round(max(0.0, float(metrics.get("disk_total_gb") or 0.0)), 2)
            disk_used = round(max(0.0, float(metrics.get("disk_used_gb") or 0.0)), 2)
            disk_pct = round((disk_used * 100.0 / disk_total), 1) if disk_total > 0 else 0.0

            high_cpu_streak = (int(row["high_cpu_streak"] or 0) + 1) if cpu_pct >= probe_config.get_float("ALERT_CPU_PCT", 90.0) else 0

            conn.execute(
                """
                UPDATE nodes SET
                    is_online = 1,
                    last_seen_ts = ?,
                    offline_since_ts = 0,
                    fail_streak = 0,
                    high_cpu_streak = ?,
                    traffic_cycle_key = ?,
                    traffic_acc_rx = ?,
                    traffic_acc_tx = ?,
                    last_raw_rx = ?,
                    last_raw_tx = ?,
                    os_info = ?,
                    cpu_cores = ?,
                    cpu_pct = ?,
                    mem_total_mb = ?,
                    mem_used_mb = ?,
                    mem_pct = ?,
                    swap_total_mb = ?,
                    swap_used_mb = ?,
                    disk_total_gb = ?,
                    disk_used_gb = ?,
                    disk_pct = ?,
                    net_rx_bps = ?,
                    net_tx_bps = ?,
                    load_1 = ?,
                    load_5 = ?,
                    load_15 = ?,
                    uptime_sec = ?,
                    ping_ms = ?
                WHERE id = ?
                """,
                (
                    now_ts,
                    high_cpu_streak,
                    cycle_key,
                    acc_rx,
                    acc_tx,
                    raw_rx,
                    raw_tx,
                    str(metrics.get("os_info") or row["os_info"])[:64],
                    int(metrics.get("cpu_cores") or row["cpu_cores"] or 1),
                    cpu_pct,
                    mem_total,
                    mem_used,
                    mem_pct,
                    swap_total,
                    swap_used,
                    disk_total,
                    disk_used,
                    disk_pct,
                    round(max(0.0, float(metrics.get("net_rx_bps") or 0.0)), 1),
                    round(max(0.0, float(metrics.get("net_tx_bps") or 0.0)), 1),
                    round(max(0.0, float(metrics.get("load_1") or 0.0)), 2),
                    round(max(0.0, float(metrics.get("load_5") or 0.0)), 2),
                    round(max(0.0, float(metrics.get("load_15") or 0.0)), 2),
                    max(0, int(metrics.get("uptime_sec") or 0)),
                    round(max(0.0, float(metrics.get("ping_ms") or row["ping_ms"] or 0.0)), 1),
                    node_id,
                ),
            )
            updated = dict(conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone())
            updated["_recovered_from_ts"] = was_offline_since
            return updated

    def record_active_check_result(
        self, node_id: int, ok: bool, latency_ms: float, error_msg: str = "", immediate: bool = False
    ) -> Optional[dict]:
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if not row:
                return None

            was_offline_since = int(row["offline_since_ts"] or 0)
            if ok:
                conn.execute(
                    """
                    UPDATE nodes SET
                        is_online = 1,
                        last_seen_ts = ?,
                        last_check_ts = ?,
                        last_error = '',
                        offline_since_ts = 0,
                        fail_streak = 0,
                        ping_ms = ?
                    WHERE id = ?
                    """,
                    (now_ts, now_ts, round(latency_ms, 1), node_id),
                )
                updated = dict(conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone())
                updated["_recovered_from_ts"] = was_offline_since
                return updated
            else:
                streak = int(row["fail_streak"] or 0) + 1
                is_on = int(row["is_online"])
                off_ts = was_offline_since
                # Mark offline on first check if never seen before or manual check, else after 2 consecutive failures
                if streak >= 2 or immediate or int(row["last_seen_ts"] or 0) == 0:
                    is_on = 0
                    if off_ts == 0:
                        off_ts = now_ts
                conn.execute(
                    """
                    UPDATE nodes SET
                        is_online = ?,
                        last_check_ts = ?,
                        last_error = ?,
                        offline_since_ts = ?,
                        fail_streak = ?,
                        ping_ms = 0
                    WHERE id = ?
                    """,
                    (is_on, now_ts, str(error_msg or "连接失败")[:120], off_ts, streak, node_id),
                )
                updated = dict(conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone())
                updated["_just_went_offline"] = (streak == 2 and int(row["last_seen_ts"] or 0) > 0)
                return updated

    def save_node_alert_state(self, node_id: int, state_dict: dict, mark_offline_ts: Optional[int] = None):
        with self._lock, self._connect() as conn:
            if mark_offline_ts is not None:
                conn.execute(
                    "UPDATE nodes SET is_online = 0, offline_since_ts = ?, net_rx_bps = 0, net_tx_bps = 0, alert_state_json = ? WHERE id = ?",
                    (mark_offline_ts, json.dumps(state_dict), node_id),
                )
            else:
                conn.execute(
                    "UPDATE nodes SET alert_state_json = ? WHERE id = ?",
                    (json.dumps(state_dict), node_id),
                )


probe_db = ProbeDB()
