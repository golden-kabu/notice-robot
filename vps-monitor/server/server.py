#!/usr/bin/env python3
"""
Minimal security-first VPS Monitor Server.

Architecture guarantees:
- TLS-only HTTPS transport (refuses plaintext HTTP).
- Strict one-way agent ingest (/api/v1/ingest returns HTTP 204 No Content with empty body).
- Single admin account with PBKDF2-HMAC-SHA256 password hash, per-IP brute-force lockout,
  HttpOnly + Secure + SameSite=Strict session cookie, and per-session CSRF token validation.
- Single local SQLite file stores panel-side metadata (remarks, quota, billing cycle, theme)
  and Server-integrated monthly/cycle traffic totals; latest live metrics stay in memory.
- Zero remote management capabilities; zero server-to-agent control paths.
"""

import calendar
import contextlib
import datetime
import getpass
import hashlib
import hmac
import http.cookies
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import ssl
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

COOKIE_NAME = "vpsmon_sid"
SESSION_TTL_SEC = 12 * 3600
MAX_INGEST_BODY_BYTES = 16 * 1024
MAX_ADMIN_BODY_BYTES = 32 * 1024

NODE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
CSS_COLOR_RE = re.compile(r"^(#[0-9a-fA-F]{3,8}|rgba?\([0-9., %\s]+\))$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

LOOPBACK_IPS = frozenset({"127.0.0.1", "::1"})
PROXY_HEADER_NAMES = (
    "X-Forwarded-For",
    "X-Real-IP",
    "Forwarded",
    "X-Forwarded-Proto",
    "X-Forwarded-Host",
    "Via",
)

SECURITY_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

DEFAULT_THEME = {
    "preset": "gold",
    "vars": {
        "--gold-1": "#8a6d1f",
        "--gold-2": "#f7e08a",
        "--gold-3": "#c9a227",
        "--gold-4": "#fff3b0",
        "--bg": "#0b0906",
        "--bg-card": "#14110b",
        "--bg-inset": "#0e0c08",
        "--text": "#fbf4df",
        "--text-muted": "#c8b682",
        "--border": "#c9a227",
    },
}

ALLOWED_THEME_VARS = set(DEFAULT_THEME["vars"].keys())


def safe_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def normalize_exact_ip(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or "/" in text or "*" in text or "%" in text:
        raise ValueError(f"Invalid exact IP address: {raw!r}")
    addr = ipaddress.ip_address(text)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def parse_admin_allowed_ips(raw: str) -> frozenset[str]:
    text = str(raw or "").strip()
    if not text:
        return LOOPBACK_IPS
    allowed: set[str] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            raise ValueError("ADMIN_ALLOWED_IPS contains an empty entry")
        norm = normalize_exact_ip(item)
        if ipaddress.ip_address(norm).is_unspecified:
            raise ValueError(f"ADMIN_ALLOWED_IPS cannot include unspecified address: {item!r}")
        allowed.add(norm)
    return frozenset(allowed)


def _is_path_within(target: Path, root: Path) -> bool:
    resolved_target = target.resolve()
    resolved_root = root.resolve()
    if hasattr(resolved_target, "is_relative_to"):
        return resolved_target.is_relative_to(resolved_root)
    try:
        return os.path.commonpath([str(resolved_root), str(resolved_target)]) == str(resolved_root)
    except ValueError:
        return False


def ensure_non_root():
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.stderr.write(
            "FATAL: VPS Monitor Server must NOT run as root (UID 0). Use a dedicated non-root user.\n"
        )
        sys.exit(1)


def hash_password(password: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations, dklen=32)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = str(stored_hash).strip().split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iters = int(parts[1])
        if iters < 100_000:
            return False
        salt = parts[2]
        expected_hex = parts[3]
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters, dklen=32).hex()
        return safe_compare(dk, expected_hex)
    except Exception:
        return False


def compute_cycle_start(today: datetime.date, reset_day: int) -> str:
    day = max(1, min(28, int(reset_day or 1)))
    if today.day >= day:
        return today.replace(day=day).isoformat()
    if today.month == 1:
        prev_year, prev_month = today.year - 1, 12
    else:
        prev_year, prev_month = today.year, today.month - 1
    last_day = calendar.monthrange(prev_year, prev_month)[1]
    return datetime.date(prev_year, prev_month, min(day, last_day)).isoformat()


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def load_server_config(env_override: Optional[dict[str, str]] = None) -> dict:
    src = dict(os.environ) if env_override is None else dict(env_override)
    env_file_path = src.get("SERVER_ENV_FILE", "").strip()
    file_vals = load_env_file(Path(env_file_path)) if env_file_path else {}

    def get_val(key: str, default: str = "") -> str:
        v = src.get(key)
        if v is not None and v != "":
            return v.strip()
        fv = file_vals.get(key)
        if fv is not None and fv != "":
            return fv.strip()
        return default

    raw_tokens = [t.strip() for t in get_val("AGENT_TOKEN", "").split(",") if t.strip()]
    raw_port = get_val("BIND_PORT", "8443")
    try:
        port = int(raw_port)
    except ValueError:
        port = -1
    try:
        offline_sec = max(60, min(3600, int(get_val("OFFLINE_THRESHOLD_SEC", "120"))))
    except ValueError:
        offline_sec = 120

    raw_allowed_ips = get_val("ADMIN_ALLOWED_IPS", "")

    return {
        "bind_host": get_val("BIND_HOST", "0.0.0.0"),
        "bind_port": port,
        "tls_cert_file": get_val("TLS_CERT_FILE", ""),
        "tls_key_file": get_val("TLS_KEY_FILE", ""),
        "trust_local_tls_proxy": get_val("TRUST_LOCAL_TLS_PROXY", "0") == "1",
        "admin_allowed_ips_raw": raw_allowed_ips,
        "admin_allowed_ips": LOOPBACK_IPS if not raw_allowed_ips else None,
        "data_dir": Path(get_val("DATA_DIR", str(BASE_DIR.parent / "data"))),
        "admin_username": get_val("ADMIN_USERNAME", "admin") or "admin",
        "admin_password_hash": get_val("ADMIN_PASSWORD_HASH", ""),
        "agent_tokens": raw_tokens,
        "offline_threshold_sec": offline_sec,
    }


def validate_server_config(cfg: dict):
    if cfg["bind_port"] == 8080:
        raise ValueError("BIND_PORT=8080 is reserved for existing service and cannot be used")
    if not (1 <= cfg["bind_port"] <= 65535):
        raise ValueError("BIND_PORT must be a valid TCP port between 1 and 65535")
    cfg["admin_allowed_ips"] = parse_admin_allowed_ips(cfg.get("admin_allowed_ips_raw", ""))
    if not cfg["agent_tokens"] or any(len(t) < 32 for t in cfg["agent_tokens"]):
        raise ValueError("AGENT_TOKEN must be set and every token must be at least 32 characters")
    p_hash = cfg["admin_password_hash"]
    if not p_hash.startswith("pbkdf2_sha256$") or len(p_hash.split("$")) != 4:
        raise ValueError("ADMIN_PASSWORD_HASH must be a valid pbkdf2_sha256 hash (run --hash-password)")
    is_loopback = cfg["bind_host"] in ("127.0.0.1", "::1")
    has_tls = bool(cfg["tls_cert_file"]) and bool(cfg["tls_key_file"])
    if not has_tls:
        if not (is_loopback and cfg["trust_local_tls_proxy"]):
            raise ValueError(
                "TLS_CERT_FILE and TLS_KEY_FILE are mandatory (plaintext HTTP is forbidden; "
                "loopback proxy mode requires BIND_HOST=127.0.0.1 and TRUST_LOCAL_TLS_PROXY=1)"
            )
    else:
        if not Path(cfg["tls_cert_file"]).is_file() or not Path(cfg["tls_key_file"]).is_file():
            raise ValueError("Configured TLS_CERT_FILE or TLS_KEY_FILE does not exist")


class LoginGuard:
    MAX_ATTEMPTS = 5
    LOCK_SECONDS = 15 * 60

    def __init__(self):
        self._lock = threading.RLock()
        self._records: dict[str, dict] = {}

    def check_locked(self, ip: str) -> int:
        with self._lock:
            rec = self._records.get(ip)
            if not rec:
                return 0
            rem = int(rec.get("locked_until", 0) - time.time())
            if rem <= 0:
                if rec.get("locked_until", 0) > 0:
                    self._records.pop(ip, None)
                return 0
            return rem

    def record_failure(self, ip: str) -> tuple[int, int]:
        with self._lock:
            rec = self._records.setdefault(ip, {"fails": 0, "locked_until": 0})
            rec["fails"] += 1
            if rec["fails"] >= self.MAX_ATTEMPTS:
                rec["locked_until"] = time.time() + self.LOCK_SECONDS
                return 0, self.LOCK_SECONDS
            return self.MAX_ATTEMPTS - rec["fails"], 0

    def record_success(self, ip: str):
        with self._lock:
            self._records.pop(ip, None)


class SessionManager:
    def __init__(self, ttl_sec: int = SESSION_TTL_SEC):
        self._ttl = ttl_sec
        self._lock = threading.RLock()
        self._sessions: dict[str, dict] = {}

    def create(self, username: str) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_hex(32)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._sessions[sid] = {"username": username, "csrf": csrf, "exp": now + self._ttl}
        return sid, csrf

    def get(self, sid: str) -> Optional[dict]:
        if not sid:
            return None
        now = time.time()
        with self._lock:
            sess = self._sessions.get(sid)
            if not sess:
                return None
            if sess["exp"] <= now:
                self._sessions.pop(sid, None)
                return None
            return dict(sess)

    def revoke(self, sid: str):
        if not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)

    def _prune_locked(self, now: float):
        expired = [k for k, v in self._sessions.items() if v["exp"] <= now]
        for k in expired:
            self._sessions.pop(k, None)


class MonitorStore:
    """In-memory latest live metrics + single SQLite file for traffic accumulation, node remarks & theme."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.latest_metrics: dict[str, dict] = {}
        self._init_schema()

    @contextlib.contextmanager
    def _db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self):
        with self._lock, self._db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS nodes_meta (
                    node_id TEXT PRIMARY KEY,
                    hostname TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    expire_date TEXT NOT NULL DEFAULT '',
                    website_url TEXT NOT NULL DEFAULT '',
                    memo_uid TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    monthly_quota_gb REAL NOT NULL DEFAULT 0.0,
                    billing_reset_day INTEGER NOT NULL DEFAULT 1,
                    first_seen_ts INTEGER NOT NULL DEFAULT 0,
                    last_seen_ts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS traffic_monthly (
                    node_id TEXT NOT NULL,
                    ym TEXT NOT NULL,
                    rx_bytes INTEGER NOT NULL DEFAULT 0,
                    tx_bytes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (node_id, ym)
                );

                CREATE TABLE IF NOT EXISTS traffic_cycle (
                    node_id TEXT NOT NULL,
                    cycle_start TEXT NOT NULL,
                    rx_bytes INTEGER NOT NULL DEFAULT 0,
                    tx_bytes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (node_id, cycle_start)
                );

                CREATE TABLE IF NOT EXISTS panel_config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _clamp_pct(val) -> float:
        try:
            return round(max(0.0, min(100.0, float(val))), 1)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _nonneg_int(val) -> int:
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _nonneg_float(val) -> float:
        try:
            return max(0.0, float(val))
        except (TypeError, ValueError):
            return 0.0

    def ingest_sample(self, payload: dict, now_ts: Optional[float] = None):
        if not isinstance(payload, dict):
            raise ValueError("Invalid JSON object")

        node_id = str(payload.get("node_id") or "").strip()
        if not NODE_ID_RE.fullmatch(node_id):
            raise ValueError("Invalid node_id")

        hostname = str(payload.get("hostname") or node_id).strip()[:64]
        rx_bps = self._nonneg_float(payload.get("rx_bps"))
        tx_bps = self._nonneg_float(payload.get("tx_bps"))
        raw_ifaces = payload.get("ifaces") or []
        ifaces = [
            str(x).strip()[:24]
            for x in (raw_ifaces if isinstance(raw_ifaces, list) else [])[:16]
            if str(x).strip() and str(x).strip() != "lo"
        ]

        ts = float(now_ts if now_ts is not None else time.time())
        ts_int = int(ts)
        now_dt = datetime.datetime.fromtimestamp(ts_int, tz=datetime.timezone.utc)
        ym = now_dt.strftime("%Y-%m")
        today = now_dt.date()

        with self._lock:
            prev = self.latest_metrics.get(node_id)
            if prev is not None:
                obs_dt = ts - float(prev["received_ts"])
                if 0.0 < obs_dt <= 180.0:
                    dt = obs_dt
                else:
                    dt = max(1.0, min(120.0, self._nonneg_float(payload.get("interval_sec")) or 30.0))
            else:
                dt = max(1.0, min(120.0, self._nonneg_float(payload.get("interval_sec")) or 30.0))

            add_rx = max(0, int(round(rx_bps * dt)))
            add_tx = max(0, int(round(tx_bps * dt)))

            self.latest_metrics[node_id] = {
                "node_id": node_id,
                "hostname": hostname,
                "uptime_sec": self._nonneg_int(payload.get("uptime_sec")),
                "cpu_pct": self._clamp_pct(payload.get("cpu_pct")),
                "mem_total_bytes": self._nonneg_int(payload.get("mem_total_bytes")),
                "mem_used_bytes": self._nonneg_int(payload.get("mem_used_bytes")),
                "mem_pct": self._clamp_pct(payload.get("mem_pct")),
                "disk_total_bytes": self._nonneg_int(payload.get("disk_total_bytes")),
                "disk_used_bytes": self._nonneg_int(payload.get("disk_used_bytes")),
                "disk_pct": self._clamp_pct(payload.get("disk_pct")),
                "rx_bps": round(rx_bps, 2),
                "tx_bps": round(tx_bps, 2),
                "ifaces": ifaces,
                "received_ts": ts,
            }

            with self._db() as conn:
                row = conn.execute(
                    "SELECT billing_reset_day FROM nodes_meta WHERE node_id = ?", (node_id,)
                ).fetchone()
                reset_day = int(row["billing_reset_day"]) if row else 1
                cycle_start = compute_cycle_start(today, reset_day)

                conn.execute(
                    """
                    INSERT INTO nodes_meta (node_id, hostname, first_seen_ts, last_seen_ts)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        hostname = excluded.hostname,
                        last_seen_ts = excluded.last_seen_ts
                    """,
                    (node_id, hostname, ts_int, ts_int),
                )
                conn.execute(
                    """
                    INSERT INTO traffic_monthly (node_id, ym, rx_bytes, tx_bytes)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(node_id, ym) DO UPDATE SET
                        rx_bytes = rx_bytes + excluded.rx_bytes,
                        tx_bytes = tx_bytes + excluded.tx_bytes
                    """,
                    (node_id, ym, add_rx, add_tx),
                )
                conn.execute(
                    """
                    INSERT INTO traffic_cycle (node_id, cycle_start, rx_bytes, tx_bytes)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(node_id, cycle_start) DO UPDATE SET
                        rx_bytes = rx_bytes + excluded.rx_bytes,
                        tx_bytes = tx_bytes + excluded.tx_bytes
                    """,
                    (node_id, cycle_start, add_rx, add_tx),
                )

    def update_node_meta(self, node_id: str, data: dict) -> dict:
        if not NODE_ID_RE.fullmatch(node_id):
            raise ValueError("Invalid node_id")
        if not isinstance(data, dict):
            raise ValueError("Invalid payload")

        display_name = str(data.get("display_name") or "").strip()[:64]
        expire_date = str(data.get("expire_date") or "").strip()[:16]
        if expire_date and not DATE_RE.fullmatch(expire_date):
            raise ValueError("过期时间格式应为 YYYY-MM-DD")

        website_url = str(data.get("website_url") or "").strip()[:240]
        if website_url and not (website_url.startswith("https://") or website_url.startswith("http://")):
            raise ValueError("关联网站必须以 https:// 或 http:// 开头")

        memo_uid = str(data.get("memo_uid") or "").strip()[:64]
        notes = str(data.get("notes") or "").strip()[:500]

        try:
            monthly_quota_gb = round(max(0.0, min(1_000_000.0, float(data.get("monthly_quota_gb") or 0.0))), 2)
        except (TypeError, ValueError):
            raise ValueError("月配额必须为非负数字 (GB)")

        try:
            billing_reset_day = max(1, min(28, int(data.get("billing_reset_day") or 1)))
        except (TypeError, ValueError):
            raise ValueError("计费重置日必须为 1-28 之间的整数")

        with self._lock, self._db() as conn:
            exists = conn.execute("SELECT node_id FROM nodes_meta WHERE node_id = ?", (node_id,)).fetchone()
            if not exists:
                raise KeyError("节点不存在")
            conn.execute(
                """
                UPDATE nodes_meta
                SET display_name = ?,
                    expire_date = ?,
                    website_url = ?,
                    memo_uid = ?,
                    notes = ?,
                    monthly_quota_gb = ?,
                    billing_reset_day = ?
                WHERE node_id = ?
                """,
                (
                    display_name,
                    expire_date,
                    website_url,
                    memo_uid,
                    notes,
                    monthly_quota_gb,
                    billing_reset_day,
                    node_id,
                ),
            )
            row = conn.execute("SELECT * FROM nodes_meta WHERE node_id = ?", (node_id,)).fetchone()
            return dict(row)

    def delete_node(self, node_id: str) -> bool:
        if not NODE_ID_RE.fullmatch(node_id):
            return False
        with self._lock, self._db() as conn:
            self.latest_metrics.pop(node_id, None)
            conn.execute("DELETE FROM traffic_monthly WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM traffic_cycle WHERE node_id = ?", (node_id,))
            cur = conn.execute("DELETE FROM nodes_meta WHERE node_id = ?", (node_id,))
            return cur.rowcount > 0

    def get_theme(self) -> dict:
        with self._lock, self._db() as conn:
            row = conn.execute("SELECT value FROM panel_config WHERE key = 'theme'").fetchone()
            if not row:
                return {"preset": DEFAULT_THEME["preset"], "vars": dict(DEFAULT_THEME["vars"])}
            try:
                parsed = json.loads(row["value"])
                merged_vars = dict(DEFAULT_THEME["vars"])
                for k, v in (parsed.get("vars") or {}).items():
                    if k in ALLOWED_THEME_VARS and isinstance(v, str) and CSS_COLOR_RE.fullmatch(v.strip()):
                        merged_vars[k] = v.strip()
                preset = str(parsed.get("preset") or "custom")[:32]
                return {"preset": preset, "vars": merged_vars}
            except Exception:
                return {"preset": DEFAULT_THEME["preset"], "vars": dict(DEFAULT_THEME["vars"])}

    def save_theme(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("Invalid theme payload")
        preset = str(data.get("preset") or "custom").strip()[:32]
        if not re.fullmatch(r"^[A-Za-z0-9_-]{1,32}$", preset):
            raise ValueError("无效的主题名称")

        raw_vars = data.get("vars")
        if not isinstance(raw_vars, dict):
            raise ValueError("缺少 vars 颜色变量")

        clean_vars = dict(DEFAULT_THEME["vars"])
        for k, v in raw_vars.items():
            if k not in ALLOWED_THEME_VARS:
                continue
            val = str(v or "").strip()
            if not CSS_COLOR_RE.fullmatch(val):
                raise ValueError(f"颜色变量 {k} 格式非法（仅允许十六进制或 rgb/rgba 颜色）")
            clean_vars[k] = val

        theme_obj = {"preset": preset, "vars": clean_vars}
        with self._lock, self._db() as conn:
            conn.execute(
                """
                INSERT INTO panel_config (key, value) VALUES ('theme', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(theme_obj, ensure_ascii=False),),
            )
        return theme_obj

    def get_panel_state(self, offline_threshold_sec: int, now_ts: Optional[float] = None) -> dict:
        ts = float(now_ts if now_ts is not None else time.time())
        now_dt = datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc)
        ym = now_dt.strftime("%Y-%m")
        today = now_dt.date()

        with self._lock:
            with self._db() as conn:
                meta_rows = conn.execute("SELECT * FROM nodes_meta ORDER BY first_seen_ts ASC, node_id ASC").fetchall()
                monthly_map = {
                    r["node_id"]: (int(r["rx_bytes"]), int(r["tx_bytes"]))
                    for r in conn.execute("SELECT node_id, rx_bytes, tx_bytes FROM traffic_monthly WHERE ym = ?", (ym,)).fetchall()
                }

                nodes = []
                for row in meta_rows:
                    m = dict(row)
                    nid = m["node_id"]
                    live = self.latest_metrics.get(nid)
                    last_seen = int(live["received_ts"]) if live else int(m["last_seen_ts"] or 0)
                    age_sec = max(0, int(ts) - last_seen) if last_seen > 0 else None
                    online = (live is not None) and (age_sec is not None) and (age_sec <= offline_threshold_sec)

                    m_rx, m_tx = monthly_map.get(nid, (0, 0))
                    cycle_start = compute_cycle_start(today, m["billing_reset_day"])
                    c_row = conn.execute(
                        "SELECT rx_bytes, tx_bytes FROM traffic_cycle WHERE node_id = ? AND cycle_start = ?",
                        (nid, cycle_start),
                    ).fetchone()
                    c_rx = int(c_row["rx_bytes"]) if c_row else 0
                    c_tx = int(c_row["tx_bytes"]) if c_row else 0

                    quota_gb = float(m["monthly_quota_gb"] or 0.0)
                    quota_bytes = int(quota_gb * (1024 ** 3)) if quota_gb > 0 else 0
                    cycle_total = c_rx + c_tx
                    quota_remaining = max(0, quota_bytes - cycle_total) if quota_bytes > 0 else None
                    quota_used_pct = round(min(100.0, (cycle_total / quota_bytes) * 100.0), 1) if quota_bytes > 0 else None

                    nodes.append(
                        {
                            "node_id": nid,
                            "hostname": live["hostname"] if live else m["hostname"],
                            "display_name": m["display_name"],
                            "online": online,
                            "last_seen_ts": last_seen,
                            "age_sec": age_sec,
                            "uptime_sec": live["uptime_sec"] if (live and online) else 0,
                            "cpu_pct": live["cpu_pct"] if (live and online) else 0.0,
                            "mem_total_bytes": live["mem_total_bytes"] if live else 0,
                            "mem_used_bytes": live["mem_used_bytes"] if (live and online) else 0,
                            "mem_pct": live["mem_pct"] if (live and online) else 0.0,
                            "disk_total_bytes": live["disk_total_bytes"] if live else 0,
                            "disk_used_bytes": live["disk_used_bytes"] if (live and online) else 0,
                            "disk_pct": live["disk_pct"] if (live and online) else 0.0,
                            "rx_bps": live["rx_bps"] if (live and online) else 0.0,
                            "tx_bps": live["tx_bps"] if (live and online) else 0.0,
                            "ifaces": live["ifaces"] if live else [],
                            "monthly_ym": ym,
                            "monthly_rx_bytes": m_rx,
                            "monthly_tx_bytes": m_tx,
                            "cycle_start": cycle_start,
                            "cycle_rx_bytes": c_rx,
                            "cycle_tx_bytes": c_tx,
                            "monthly_quota_gb": quota_gb,
                            "billing_reset_day": int(m["billing_reset_day"] or 1),
                            "quota_remaining_bytes": quota_remaining,
                            "quota_used_pct": quota_used_pct,
                            "expire_date": m["expire_date"],
                            "website_url": m["website_url"],
                            "memo_uid": m["memo_uid"],
                            "notes": m["notes"],
                        }
                    )

            theme = self.get_theme()
            return {
                "ok": True,
                "server_time_utc": now_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "nodes": nodes,
                "theme": theme,
            }


class MonitorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, cfg: dict, store: MonitorStore):
        super().__init__(server_address, handler_cls)
        self.cfg = cfg
        self.store = store
        self.sessions = SessionManager()
        self.login_guard = LoginGuard()


class MonitorHandler(BaseHTTPRequestHandler):
    server_version = "VPSMonitor/1.0"
    timeout = 15

    def log_message(self, fmt: str, *args):
        if args and any(p in str(args[0]) for p in ("/api/v1/ingest", "/api/v1/state")):
            return
        sys.stdout.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _peer_ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _normalized_peer_ip(self) -> Optional[str]:
        raw = self._peer_ip()
        try:
            return normalize_exact_ip(raw)
        except ValueError:
            return None

    def _has_any_proxy_header(self) -> bool:
        return any(self.headers.get(name) is not None for name in PROXY_HEADER_NAMES)

    def _resolve_admin_client_ip(self) -> Optional[str]:
        peer = self._normalized_peer_ip()
        if not peer:
            return None

        trust_proxy = bool(self.server.cfg.get("trust_local_tls_proxy"))
        if peer in LOOPBACK_IPS:
            if not trust_proxy:
                # Reject loopback peer carrying proxy headers to prevent same-host reverse-proxy bypass.
                if self._has_any_proxy_header():
                    return None
                return peer

            # Trusted local reverse-proxy mode: resolve client IP right-to-left skipping trusted loopback hops.
            xff_headers = self.headers.get_all("X-Forwarded-For") or []
            if xff_headers:
                parts = [p.strip() for hdr in xff_headers for p in hdr.split(",")]
                if not parts or any(p == "" for p in parts):
                    return None
                last_trusted: Optional[str] = None
                for raw_hop in reversed(parts):
                    try:
                        hop = normalize_exact_ip(raw_hop)
                    except ValueError:
                        return None
                    if hop in LOOPBACK_IPS:
                        last_trusted = hop
                        continue
                    return hop
                return last_trusted

            xri_headers = self.headers.get_all("X-Real-IP") or []
            if xri_headers:
                if len(xri_headers) != 1:
                    return None
                try:
                    return normalize_exact_ip(xri_headers[0])
                except ValueError:
                    return None

            # Fail closed if other proxy headers exist without X-Forwarded-For / X-Real-IP.
            if self._has_any_proxy_header():
                return None
            return peer

        # Non-loopback peer: never trust proxy headers from remote clients.
        return peer

    def _enforce_admin_whitelist(self) -> Optional[str]:
        allowed = self.server.cfg.get("admin_allowed_ips")
        if allowed is None:
            try:
                allowed = parse_admin_allowed_ips(self.server.cfg.get("admin_allowed_ips_raw", ""))
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return None
        client_ip = self._resolve_admin_client_ip()
        if not client_ip or client_ip not in allowed:
            self.send_error(HTTPStatus.FORBIDDEN)
            return None
        return client_ip

    def _is_secure_request(self) -> bool:
        conn = getattr(self, "connection", None)
        if isinstance(conn, ssl.SSLSocket):
            return conn.cipher() is not None
        has_tls = bool(self.server.cfg.get("tls_cert_file")) and bool(self.server.cfg.get("tls_key_file"))
        if has_tls:
            return False
        peer = self._normalized_peer_ip()
        if (
            peer in LOOPBACK_IPS
            and self.server.cfg.get("trust_local_tls_proxy")
            and self.server.cfg.get("bind_host") in LOOPBACK_IPS
        ):
            protos = self.headers.get_all("X-Forwarded-Proto") or []
            return len(protos) == 1 and protos[0].lower().strip() == "https"
        return False

    def _send_security_headers(self):
        self.send_header("Content-Security-Policy", SECURITY_CSP)
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")

    def send_error(self, code, message=None, explain=None):
        """Attach identical strict security headers and empty body to all default error responses."""
        try:
            shortmsg, _ = self.responses[code]
        except KeyError:
            shortmsg = "Error"
        self.log_error("code %d, message %s", code, message or shortmsg)
        self.send_response(code, message or shortmsg)
        self._send_security_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _send_empty(self, status: int):
        """Used exclusively on /api/v1/ingest: transport status code only, zero response body."""
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, status: int, data: dict, extra_headers: Optional[dict] = None):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self, max_bytes: int) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length < 0 or length > max_bytes:
            raise ValueError("Payload too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _get_session_id_cookie(self) -> str:
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return ""
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return ""
        return jar[COOKIE_NAME].value if COOKIE_NAME in jar else ""

    def _get_session(self) -> Optional[dict]:
        sid = self._get_session_id_cookie()
        return self.server.sessions.get(sid)

    def _make_cookie(self, sid: str, max_age: int = SESSION_TTL_SEC) -> str:
        return f"{COOKIE_NAME}={sid}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={max_age}"

    def _is_cross_site(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return sfs == "cross-site"

    def _require_admin_csrf(self) -> Optional[dict]:
        sess = self._get_session()
        if not sess:
            self._send_json(401, {"ok": False, "error": "请先登录管理员账号"})
            return None
        if self._is_cross_site():
            self._send_json(403, {"ok": False, "error": "拦截跨站请求"})
            return None
        provided_csrf = (self.headers.get("X-CSRF-Token") or "").strip()
        if not provided_csrf or not safe_compare(provided_csrf, sess["csrf"]):
            self._send_json(403, {"ok": False, "error": "CSRF 令牌校验失败"})
            return None
        return sess

    def _verify_agent_token(self) -> bool:
        provided = (self.headers.get("X-Agent-Token") or "").strip()
        if not provided:
            return False
        matched = False
        for expected in self.server.cfg["agent_tokens"]:
            if safe_compare(provided, expected):
                matched = True
        return matched

    def _serve_static(self, rel_path: str):
        static_root = STATIC_DIR.resolve()
        if rel_path in ("", "/"):
            target = (static_root / "index.html").resolve()
        else:
            decoded = urllib.parse.unquote(rel_path)
            if "\x00" in decoded or "\\" in decoded:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            clean = decoded.lstrip("/")
            if clean.startswith("static/"):
                clean = clean[len("static/") :]
            target = (static_root / clean).resolve()
            if not _is_path_within(target, static_root):
                self.send_error(HTTPStatus.FORBIDDEN)
                return

        if not target.exists() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        ctype, _ = mimetypes.guess_type(str(target))
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"

        raw = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    # ---------------- HTTP VERBS ----------------

    def do_GET(self):
        if not self._is_secure_request():
            self._send_empty(400)
            return
        if not self._enforce_admin_whitelist():
            return

        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/v1/session":
            sess = self._get_session()
            if sess:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": True,
                        "username": sess["username"],
                        "csrf_token": sess["csrf"],
                        "theme": self.server.store.get_theme(),
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": False,
                        "theme": self.server.store.get_theme(),
                    },
                )
            return

        if path == "/api/v1/state":
            sess = self._get_session()
            if not sess:
                self._send_json(401, {"ok": False, "error": "请先登录"})
                return
            state = self.server.store.get_panel_state(self.server.cfg["offline_threshold_sec"])
            self._send_json(200, state)
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if not self._is_secure_request():
            self._send_empty(400)
            return

        # Strict one-way agent ingest: transport HTTP status code ONLY, zero body.
        if path == "/api/v1/ingest":
            if not self._verify_agent_token():
                self._send_empty(401)
                return
            try:
                payload = self._read_json(MAX_INGEST_BODY_BYTES)
                self.server.store.ingest_sample(payload)
                self._send_empty(204)
            except (ValueError, json.JSONDecodeError):
                self._send_empty(400)
            except Exception:
                self._send_empty(500)
            return

        client_ip = self._enforce_admin_whitelist()
        if not client_ip:
            return

        if path == "/api/v1/login":
            if self._is_cross_site():
                self._send_json(403, {"ok": False, "error": "拦截跨站登录请求"})
                return
            locked_rem = self.server.login_guard.check_locked(client_ip)
            if locked_rem > 0:
                mins = max(1, (locked_rem + 59) // 60)
                self._send_json(429, {"ok": False, "error": f"密码尝试次数过多，请约 {mins} 分钟后再试"})
                return

            try:
                body = self._read_json(MAX_ADMIN_BODY_BYTES)
            except (ValueError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "请求格式无效"})
                return

            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            u_ok = safe_compare(username, self.server.cfg["admin_username"])
            p_ok = verify_password(password, self.server.cfg["admin_password_hash"])
            if u_ok and p_ok:
                self.server.login_guard.record_success(client_ip)
                sid, csrf = self.server.sessions.create(username)
                self._send_json(
                    200,
                    {"ok": True, "username": username, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._make_cookie(sid, SESSION_TTL_SEC)},
                )
            else:
                left, lock_sec = self.server.login_guard.record_failure(client_ip)
                if lock_sec > 0:
                    self._send_json(429, {"ok": False, "error": f"连续失败已达上限，IP 已锁定 {lock_sec // 60} 分钟"})
                else:
                    self._send_json(403, {"ok": False, "error": f"账号或密码错误，还可尝试 {left} 次"})
            return

        if path == "/api/v1/logout":
            sess = self._require_admin_csrf()
            if not sess:
                return
            self.server.sessions.revoke(self._get_session_id_cookie())
            self._send_json(
                200,
                {"ok": True},
                extra_headers={"Set-Cookie": self._make_cookie("", max_age=0)},
            )
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})

    def do_PUT(self):
        if not self._is_secure_request():
            self._send_empty(400)
            return
        if not self._enforce_admin_whitelist():
            return

        sess = self._require_admin_csrf()
        if not sess:
            return

        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._read_json(MAX_ADMIN_BODY_BYTES)
        except (ValueError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "请求格式无效"})
            return

        m_meta = re.fullmatch(r"/api/v1/nodes/([A-Za-z0-9._-]{1,64})/meta", path)
        if m_meta:
            node_id = m_meta.group(1)
            try:
                updated = self.server.store.update_node_meta(node_id, body)
                self._send_json(200, {"ok": True, "meta": updated})
            except KeyError as ke:
                self._send_json(404, {"ok": False, "error": str(ke)})
            except ValueError as ve:
                self._send_json(400, {"ok": False, "error": str(ve)})
            return

        if path == "/api/v1/theme":
            try:
                theme = self.server.store.save_theme(body)
                self._send_json(200, {"ok": True, "theme": theme})
            except ValueError as ve:
                self._send_json(400, {"ok": False, "error": str(ve)})
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})

    def do_DELETE(self):
        if not self._is_secure_request():
            self._send_empty(400)
            return
        if not self._enforce_admin_whitelist():
            return

        sess = self._require_admin_csrf()
        if not sess:
            return

        path = urllib.parse.urlparse(self.path).path
        m_node = re.fullmatch(r"/api/v1/nodes/([A-Za-z0-9._-]{1,64})", path)
        if m_node:
            deleted = self.server.store.delete_node(m_node.group(1))
            self._send_json(200 if deleted else 404, {"ok": deleted})
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})


def run_server():
    cfg = load_server_config()
    try:
        validate_server_config(cfg)
    except ValueError as err:
        sys.stderr.write(f"FATAL: {err}\n")
        sys.exit(1)

    store = MonitorStore(cfg["data_dir"] / "monitor.db")
    httpd = MonitorHTTPServer((cfg["bind_host"], cfg["bind_port"]), MonitorHandler, cfg, store)

    if cfg["tls_cert_file"] and cfg["tls_key_file"]:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=cfg["tls_cert_file"], keyfile=cfg["tls_key_file"])
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        mode_desc = "Direct TLS 1.2+"
    else:
        mode_desc = "Localhost behind HTTPS Reverse Proxy (X-Forwarded-Proto: https enforced)"

    print(f"VPS Monitor Server listening on https://{cfg['bind_host']}:{cfg['bind_port']} ({mode_desc})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down VPS Monitor Server...")
    finally:
        httpd.server_close()


def cli_hash_password():
    pwd1 = getpass.getpass("Enter new admin password (min 10 chars recommended): ")
    if len(pwd1) < 8:
        sys.stderr.write("ERROR: password must be at least 8 characters.\n")
        sys.exit(1)
    pwd2 = getpass.getpass("Confirm admin password: ")
    if not safe_compare(pwd1, pwd2):
        sys.stderr.write("ERROR: passwords do not match.\n")
        sys.exit(1)
    print(hash_password(pwd1))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--hash-password":
        cli_hash_password()
    else:
        ensure_non_root()
        run_server()
