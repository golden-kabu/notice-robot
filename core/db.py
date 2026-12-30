import calendar
import datetime
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from core.config import DATA_DIR, DB_PATH
from core.vault import vault

DEFAULT_FX_RATES_TO_CNY = {
    "CNY": 1.0,
    "USD": 7.25,
    "USDT": 7.25,
    "HKD": 0.93,
    "EUR": 7.85,
    "GBP": 9.15,
    "JPY": 0.048,
}


def infer_event_category(name: str, notes: str = "") -> str:
    text = f"{name} {notes}".lower()
    if any(k in text for k in ("手机", "保号", "号卡", "giffgaff", "tello", "ultra", "gv", "voice", "sim", "esim", "话费", "电信", "移动", "联通")):
        return "手机号到期"
    if any(k in text for k in ("vps", "小鸡", "服务器", "域名", "domain", "nuyek", "evoxt", "搬瓦工", "dmit", "racknerd", "vultr", "cloudflare", "namecheap", "spaceship", "主机")):
        return "VPS续费"
    if any(k in text for k in ("订阅", "会员", "软件", "vip", "gpt", "claude", "openai", "gemini", "icloud", "apple", "netflix", "spotify", "youtube", "机场", "梯子", "office", "1password", "jetbrains")):
        return "软件订阅"
    if any(k in text for k in ("房租", "水费", "电费", "宽带", "信用卡", "花呗", "房贷", "车贷", "保险", "物业", "存款到期")):
        return "生活账单"
    return "未来计划"


def add_months(dt_date: datetime.date, months: int) -> datetime.date:
    month_idx = dt_date.month - 1 + months
    year = dt_date.year + month_idx // 12
    month = month_idx % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(dt_date.day, last_day)
    return datetime.date(year, month, day)


def advance_date(dt_date: datetime.date, val: int, unit: str) -> datetime.date:
    val = max(1, int(val or 1))
    if unit == "day":
        return dt_date + datetime.timedelta(days=val)
    if unit == "week":
        return dt_date + datetime.timedelta(weeks=val)
    if unit == "month":
        return add_months(dt_date, val)
    if unit == "year":
        return add_months(dt_date, val * 12)
    return dt_date


def add_datetime_interval(dt: datetime.datetime, val: int, unit: str) -> datetime.datetime:
    val = max(1, int(val or 1))
    if unit == "minute":
        return dt + datetime.timedelta(minutes=val)
    if unit == "hour":
        return dt + datetime.timedelta(hours=val)
    if unit == "day":
        return dt + datetime.timedelta(days=val)
    if unit == "week":
        return dt + datetime.timedelta(weeks=val)
    if unit == "month":
        new_d = add_months(dt.date(), val)
        return datetime.datetime.combine(new_d, dt.timetz())
    if unit == "year":
        new_d = add_months(dt.date(), val * 12)
        return datetime.datetime.combine(new_d, dt.timetz())
    return dt


def parse_date_safe(date_str: str, fallback: datetime.date) -> datetime.date:
    try:
        return datetime.date.fromisoformat(str(date_str).strip()[:10])
    except Exception:
        return fallback


def parse_time_safe(time_str: str) -> tuple[int, int]:
    try:
        parts = str(time_str or "09:00").strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
        return h, m
    except Exception:
        return 9, 0


def compute_schedule(
    event: dict,
    tz: datetime.timezone,
    now_ts: Optional[int] = None,
    just_reminded: bool = False,
) -> tuple[str, Optional[int]]:
    """
    Given event parameters, return (updated_event_date_str, next_remind_at_unix_ts).
    Supports:
      1) remind_mode == 'interval': fixed periodic reminder (every N minute/hour/day/week/month)
      2) remind_mode == 'advance': advance reminder starting `advance_days` before `event_date`,
         repeating every N hour/day/week (or 'once') up to `event_date`, then rolling over by `event_cycle`.
    """
    if now_ts is None:
        now_ts = int(time.time())
    now_dt = datetime.datetime.fromtimestamp(now_ts, tz=tz)
    today = now_dt.date()

    ev_date = parse_date_safe(event.get("event_date", ""), today)
    ev_cycle_val = max(1, int(event.get("event_cycle_val") or 1))
    ev_cycle_unit = str(event.get("event_cycle_unit") or "month").strip()
    remind_mode = str(event.get("remind_mode") or "interval").strip()
    remind_val = max(1, int(event.get("remind_val") or 1))
    remind_unit = str(event.get("remind_unit") or "day").strip()
    advance_days = max(0, int(event.get("advance_days") or 0))
    hour, minute = parse_time_safe(event.get("remind_time", "09:00"))
    enabled = int(event.get("enabled", 1))

    if not enabled:
        return ev_date.isoformat(), None

    if remind_mode == "advance":
        # Advance reminder relative to ev_date
        for _ in range(400):  # safety bound for rolling forward past cycles
            due_dt = datetime.datetime(ev_date.year, ev_date.month, ev_date.day, hour, minute, 0, tzinfo=tz)
            start_dt = due_dt - datetime.timedelta(days=advance_days)

            if remind_unit == "once":
                # Single reminder at start_dt (or if start_dt passed but due_dt hasn't and not yet reminded)
                if not just_reminded:
                    if start_dt > now_dt:
                        return ev_date.isoformat(), int(start_dt.timestamp())
                    if due_dt > now_dt:
                        # Window already started, schedule for due_dt or today's remind_time
                        today_slot = datetime.datetime(today.year, today.month, today.day, hour, minute, 0, tzinfo=tz)
                        if today_slot > now_dt and today_slot <= due_dt:
                            return ev_date.isoformat(), int(today_slot.timestamp())
                        return ev_date.isoformat(), int(due_dt.timestamp())
                # Already reminded once for this cycle or due_dt passed -> roll over if recurring
                if ev_cycle_unit == "once":
                    return ev_date.isoformat(), None
                ev_date = advance_date(ev_date, ev_cycle_val, ev_cycle_unit)
                just_reminded = False
                continue
            else:
                # Repeating reminder within [start_dt, due_dt]
                candidate = start_dt
                if candidate <= now_dt and remind_unit in ("minute", "hour", "day", "week"):
                    delta_sec = {
                        "minute": remind_val * 60,
                        "hour": remind_val * 3600,
                        "day": remind_val * 86400,
                        "week": remind_val * 604800,
                    }[remind_unit]
                    diff = int(now_dt.timestamp() - candidate.timestamp())
                    steps = (diff // delta_sec) + 1
                    candidate = datetime.datetime.fromtimestamp(
                        int(candidate.timestamp()) + steps * delta_sec, tz=tz
                    )
                    # Keep wall-clock HH:MM aligned for day/week
                    if remind_unit in ("day", "week"):
                        candidate = candidate.replace(hour=hour, minute=minute, second=0, microsecond=0)
                        while candidate <= now_dt:
                            candidate = add_datetime_interval(candidate, remind_val, remind_unit)
                else:
                    while candidate <= now_dt:
                        candidate = add_datetime_interval(candidate, remind_val, remind_unit)

                if candidate <= due_dt:
                    return ev_date.isoformat(), int(candidate.timestamp())

                # Passed due_dt -> roll over to next event cycle if recurring
                if ev_cycle_unit == "once":
                    return ev_date.isoformat(), None
                ev_date = advance_date(ev_date, ev_cycle_val, ev_cycle_unit)
                just_reminded = False

        return ev_date.isoformat(), None

    else:
        # remind_mode == 'interval' (Fixed periodic reminder cycle)
        # Keep ev_date rolled forward if it's a recurring event and ev_date is strictly before today
        if ev_cycle_unit != "once" and ev_date < today:
            for _ in range(400):
                if ev_date >= today:
                    break
                ev_date = advance_date(ev_date, ev_cycle_val, ev_cycle_unit)

        anchor_date = parse_date_safe(event.get("event_date", ""), today)
        anchor_dt = datetime.datetime(
            anchor_date.year, anchor_date.month, anchor_date.day, hour, minute, 0, tzinfo=tz
        )

        if remind_unit == "once":
            if just_reminded or anchor_dt <= now_dt:
                return ev_date.isoformat(), None
            return ev_date.isoformat(), int(anchor_dt.timestamp())

        if just_reminded:
            # Step one interval from max(previous next_remind_at, now)
            prev_ts = event.get("next_remind_at")
            base_dt = (
                datetime.datetime.fromtimestamp(int(prev_ts), tz=tz)
                if prev_ts
                else now_dt.replace(second=0, microsecond=0)
            )
            candidate = add_datetime_interval(base_dt, remind_val, remind_unit)
            while candidate <= now_dt:
                candidate = add_datetime_interval(candidate, remind_val, remind_unit)
            return ev_date.isoformat(), int(candidate.timestamp())

        # Initial / edit schedule calculation from anchor_dt
        candidate = anchor_dt
        if candidate > now_dt:
            return ev_date.isoformat(), int(candidate.timestamp())

        if remind_unit in ("minute", "hour", "day", "week"):
            delta_sec = {
                "minute": remind_val * 60,
                "hour": remind_val * 3600,
                "day": remind_val * 86400,
                "week": remind_val * 604800,
            }[remind_unit]
            diff = int(now_dt.timestamp() - candidate.timestamp())
            steps = (diff // delta_sec) + 1
            candidate = datetime.datetime.fromtimestamp(int(candidate.timestamp()) + steps * delta_sec, tz=tz)
            if remind_unit in ("day", "week"):
                candidate = candidate.replace(hour=hour, minute=minute, second=0, microsecond=0)
                while candidate <= now_dt:
                    candidate = add_datetime_interval(candidate, remind_val, remind_unit)
        else:
            for _ in range(1000):
                if candidate > now_dt:
                    break
                candidate = add_datetime_interval(candidate, remind_val, remind_unit)

        return ev_date.isoformat(), int(candidate.timestamp())


class Database:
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
                CREATE TABLE IF NOT EXISTS memos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_memos_uid ON memos(uid COLLATE NOCASE);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '未来计划',
                    event_date TEXT NOT NULL,
                    event_cycle_val INTEGER NOT NULL DEFAULT 1,
                    event_cycle_unit TEXT NOT NULL DEFAULT 'month',
                    remind_mode TEXT NOT NULL DEFAULT 'interval',
                    remind_val INTEGER NOT NULL DEFAULT 1,
                    remind_unit TEXT NOT NULL DEFAULT 'day',
                    advance_days INTEGER NOT NULL DEFAULT 3,
                    remind_time TEXT NOT NULL DEFAULT '09:00',
                    cost TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    url TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_remind_at INTEGER,
                    last_reminded_at INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_next_remind ON events(enabled, next_remind_at);

                CREATE TABLE IF NOT EXISTS bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ok',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS savings_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '银行定期',
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    balance REAL NOT NULL DEFAULT 0.0,
                    interest_rate REAL NOT NULL DEFAULT 0.0,
                    maturity_date TEXT NOT NULL DEFAULT '',
                    include_in_total INTEGER NOT NULL DEFAULT 1,
                    notes TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS savings_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    tx_type TEXT NOT NULL DEFAULT 'deposit',
                    amount REAL NOT NULL DEFAULT 0.0,
                    delta REAL NOT NULL DEFAULT 0.0,
                    balance_after REAL NOT NULL DEFAULT 0.0,
                    category TEXT NOT NULL DEFAULT '工资结余',
                    tx_date TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES savings_accounts(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_savings_records_date ON savings_records(tx_date DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_savings_records_acc ON savings_records(account_id);

                CREATE TABLE IF NOT EXISTS savings_goals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    target_amount REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    link_mode TEXT NOT NULL DEFAULT 'all',
                    linked_account_id INTEGER,
                    manual_amount REAL NOT NULL DEFAULT 0.0,
                    deadline TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transfers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL DEFAULT '',
                    sender_device TEXT NOT NULL DEFAULT '',
                    is_e2ee INTEGER NOT NULL DEFAULT 0,
                    e2ee_meta TEXT NOT NULL DEFAULT '',
                    burn_after_read INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER,
                    saved_memo_id INTEGER,
                    saved_memo_uid TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_transfers_exp ON transfers(expires_at);

                CREATE TABLE IF NOT EXISTS attachments (
                    id TEXT PRIMARY KEY,
                    owner_type TEXT NOT NULL,
                    owner_id INTEGER NOT NULL,
                    orig_name TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    is_image INTEGER NOT NULL DEFAULT 0,
                    is_e2ee INTEGER NOT NULL DEFAULT 0,
                    e2ee_meta TEXT NOT NULL DEFAULT '',
                    storage_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memo_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    icon TEXT NOT NULL DEFAULT '📁',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memo_stages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memo_id INTEGER NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'todo',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (memo_id) REFERENCES memos(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_memo_stages_memo ON memo_stages(memo_id, sort_order, id);

                CREATE INDEX IF NOT EXISTS idx_attachments_owner ON attachments(owner_type, owner_id);
                """
            )
            # Non-destructive migration for memos.memo_type and memos.group_name on existing databases
            memo_cols = {r["name"] for r in conn.execute("PRAGMA table_info(memos)").fetchall()}
            if "memo_type" not in memo_cols:
                conn.execute("ALTER TABLE memos ADD COLUMN memo_type TEXT NOT NULL DEFAULT 'standard'")
            if "group_name" not in memo_cols:
                conn.execute("ALTER TABLE memos ADD COLUMN group_name TEXT NOT NULL DEFAULT ''")
            # Non-destructive migration for events.category on existing databases
            ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
            if "category" not in ev_cols:
                conn.execute("ALTER TABLE events ADD COLUMN category TEXT NOT NULL DEFAULT ''")
            uncategorized = conn.execute(
                "SELECT id, name, notes FROM events WHERE category IS NULL OR TRIM(category) = ''"
            ).fetchall()
            for r in uncategorized:
                conn.execute(
                    "UPDATE events SET category = ? WHERE id = ?",
                    (infer_event_category(r["name"], r["notes"] or ""), r["id"]),
                )

    @staticmethod
    def _now_iso(tz: datetime.timezone) -> str:
        return datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")

    # ---------------- ATTACHMENTS (ENCRYPTED VAULT) ----------------

    SAFE_IMAGE_MIMES = {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/webp",
        "image/gif",
        "image/bmp",
        "image/avif",
    }

    @staticmethod
    def _public_attachment(row_dict: dict) -> dict:
        return {
            "id": row_dict["id"],
            "owner_type": row_dict["owner_type"],
            "owner_id": row_dict["owner_id"],
            "orig_name": row_dict["orig_name"],
            "mime_type": row_dict["mime_type"],
            "size_bytes": row_dict["size_bytes"],
            "is_image": bool(row_dict["is_image"]),
            "is_e2ee": bool(row_dict["is_e2ee"]),
            "e2ee_meta": row_dict.get("e2ee_meta") or "",
            "created_at": row_dict["created_at"],
        }

    def _fetch_attachments_map(self, conn: sqlite3.Connection, owner_type: str, owner_ids: list[int]) -> dict[int, list[dict]]:
        if not owner_ids:
            return {}
        placeholders = ",".join("?" for _ in owner_ids)
        rows = conn.execute(
            f"SELECT * FROM attachments WHERE owner_type = ? AND owner_id IN ({placeholders}) ORDER BY created_at ASC",
            (owner_type, *owner_ids),
        ).fetchall()
        res: dict[int, list[dict]] = {}
        for r in rows:
            d = dict(r)
            res.setdefault(d["owner_id"], []).append(self._public_attachment(d))
        return res

    def add_attachment(
        self,
        owner_type: str,
        owner_id: int,
        orig_name: str,
        mime_type: str,
        raw_bytes: bytes,
        tz: datetime.timezone,
        is_e2ee: bool = False,
        e2ee_meta: str = "",
        is_image_override: Optional[bool] = None,
    ) -> dict:
        if owner_type not in ("memo", "transfer", "memo_stage"):
            raise ValueError("无效的附件归属类型")
        clean_name = Path(str(orig_name or "file.bin").replace("\\", "/")).name.strip() or "file.bin"
        clean_name = "".join(ch for ch in clean_name if ord(ch) >= 32)[:180]
        clean_mime = str(mime_type or "application/octet-stream").strip().lower().split(";")[0]
        is_img = (
            bool(is_image_override)
            if is_image_override is not None
            else (clean_mime in self.SAFE_IMAGE_MIMES)
        )

        storage_name = vault.save_blob(raw_bytes)
        att_id = secrets.token_hex(12)
        now_str = self._now_iso(tz)

        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO attachments (
                        id, owner_type, owner_id, orig_name, mime_type,
                        size_bytes, is_image, is_e2ee, e2ee_meta, storage_name, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        att_id,
                        owner_type,
                        int(owner_id),
                        clean_name,
                        clean_mime,
                        len(raw_bytes),
                        1 if is_img else 0,
                        1 if is_e2ee else 0,
                        str(e2ee_meta or ""),
                        storage_name,
                        now_str,
                    ),
                )
                row = conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
                return self._public_attachment(dict(row))
        except Exception:
            vault.delete_blob(storage_name)
            raise

    def get_attachment_raw(self, att_id: str) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM attachments WHERE id = ?", (str(att_id).strip(),)).fetchone()
            return dict(row) if row else None

    def list_attachments_raw(self, owner_type: str, owner_id: int) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM attachments WHERE owner_type = ? AND owner_id = ? ORDER BY created_at ASC",
                (owner_type, int(owner_id)),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_attachment(self, att_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT storage_name FROM attachments WHERE id = ?", (str(att_id).strip(),)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM attachments WHERE id = ?", (str(att_id).strip(),))
            vault.delete_blob(row["storage_name"])
            return True

    # ---------------- MEMO GROUPS & STAGES ----------------

    VALID_STAGE_STATUSES = ("todo", "doing", "done")

    @staticmethod
    def _normalize_group_name(raw: str) -> str:
        return str(raw or "").strip()[:32]

    @staticmethod
    def _normalize_group_icon(raw: str) -> str:
        val = str(raw or "📁").strip()[:8]
        return val or "📁"

    @classmethod
    def _normalize_stage_status(cls, raw: str) -> str:
        val = str(raw or "todo").strip().lower()
        return val if val in cls.VALID_STAGE_STATUSES else "todo"

    def _ensure_memo_group_exists(self, conn: sqlite3.Connection, group_name: str, now_str: str):
        clean = self._normalize_group_name(group_name)
        if not clean:
            return
        exists = conn.execute(
            "SELECT id FROM memo_groups WHERE name = ? COLLATE NOCASE", (clean,)
        ).fetchone()
        if not exists:
            max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM memo_groups").fetchone()[0]
            conn.execute(
                "INSERT INTO memo_groups (name, icon, sort_order, created_at) VALUES (?, '📁', ?, ?)",
                (clean, int(max_order) + 1, now_str),
            )

    def list_memo_groups(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memo_groups ORDER BY sort_order ASC, id ASC"
            ).fetchall()
            counts_rows = conn.execute(
                "SELECT group_name, COUNT(*) AS cnt FROM memos WHERE TRIM(group_name) != '' GROUP BY group_name COLLATE NOCASE"
            ).fetchall()
            count_map = {str(r["group_name"]).strip().lower(): int(r["cnt"]) for r in counts_rows}
            items = []
            seen_lower = set()
            for r in rows:
                d = dict(r)
                key = d["name"].strip().lower()
                seen_lower.add(key)
                d["count"] = count_map.get(key, 0)
                items.append(d)
            # Include any orphan group_name present in memos but not yet in memo_groups
            for r in counts_rows:
                raw_name = str(r["group_name"]).strip()
                if raw_name and raw_name.lower() not in seen_lower:
                    seen_lower.add(raw_name.lower())
                    items.append(
                        {
                            "id": None,
                            "name": raw_name,
                            "icon": "📁",
                            "sort_order": 9999,
                            "created_at": "",
                            "count": int(r["cnt"]),
                        }
                    )
            return items

    def create_memo_group(self, name: str, icon: str = "📁", tz: Optional[datetime.timezone] = None) -> dict:
        clean_name = self._normalize_group_name(name)
        if not clean_name:
            raise ValueError("分组名称不能为空")
        if clean_name in ("all", "__ungrouped__", "__custom__"):
            raise ValueError("分组名称不能使用系统保留词")
        clean_icon = self._normalize_group_icon(icon)
        now_str = self._now_iso(tz or datetime.timezone.utc)
        with self._lock, self._connect() as conn:
            dup = conn.execute(
                "SELECT id FROM memo_groups WHERE name = ? COLLATE NOCASE", (clean_name,)
            ).fetchone()
            if dup:
                raise ValueError(f"分组「{clean_name}」已存在")
            max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM memo_groups").fetchone()[0]
            cur = conn.execute(
                "INSERT INTO memo_groups (name, icon, sort_order, created_at) VALUES (?, ?, ?, ?)",
                (clean_name, clean_icon, int(max_order) + 1, now_str),
            )
            row = conn.execute("SELECT * FROM memo_groups WHERE id = ?", (cur.lastrowid,)).fetchone()
            d = dict(row)
            cnt = conn.execute(
                "SELECT COUNT(*) FROM memos WHERE group_name = ? COLLATE NOCASE", (clean_name,)
            ).fetchone()[0]
            d["count"] = int(cnt)
            return d

    def update_memo_group(self, group_id: int, name: str, icon: Optional[str] = None) -> dict:
        clean_name = self._normalize_group_name(name)
        if not clean_name:
            raise ValueError("分组名称不能为空")
        if clean_name in ("all", "__ungrouped__", "__custom__"):
            raise ValueError("分组名称不能使用系统保留词")
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM memo_groups WHERE id = ?", (int(group_id),)).fetchone()
            if not old:
                raise ValueError("分组不存在")
            dup = conn.execute(
                "SELECT id FROM memo_groups WHERE name = ? COLLATE NOCASE AND id != ?",
                (clean_name, int(group_id)),
            ).fetchone()
            if dup:
                raise ValueError(f"分组「{clean_name}」已存在")
            new_icon = self._normalize_group_icon(icon if icon is not None else old["icon"])
            conn.execute(
                "UPDATE memo_groups SET name = ?, icon = ? WHERE id = ?",
                (clean_name, new_icon, int(group_id)),
            )
            conn.execute(
                "UPDATE memos SET group_name = ? WHERE group_name = ? COLLATE NOCASE",
                (clean_name, old["name"]),
            )
            row = conn.execute("SELECT * FROM memo_groups WHERE id = ?", (int(group_id),)).fetchone()
            d = dict(row)
            cnt = conn.execute(
                "SELECT COUNT(*) FROM memos WHERE group_name = ? COLLATE NOCASE", (clean_name,)
            ).fetchone()[0]
            d["count"] = int(cnt)
            return d

    def delete_memo_group(self, group_id: int) -> bool:
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT name FROM memo_groups WHERE id = ?", (int(group_id),)).fetchone()
            if not old:
                return False
            conn.execute(
                "UPDATE memos SET group_name = '' WHERE group_name = ? COLLATE NOCASE",
                (old["name"],),
            )
            cur = conn.execute("DELETE FROM memo_groups WHERE id = ?", (int(group_id),))
            return cur.rowcount > 0

    def _fetch_stages_map(self, conn: sqlite3.Connection, memo_ids: list[int]) -> dict[int, list[dict]]:
        if not memo_ids:
            return {}
        placeholders = ",".join("?" for _ in memo_ids)
        rows = conn.execute(
            f"""
            SELECT * FROM memo_stages
            WHERE memo_id IN ({placeholders})
            ORDER BY sort_order ASC, id ASC
            """,
            tuple(memo_ids),
        ).fetchall()
        if not rows:
            return {}
        stage_ids = [int(r["id"]) for r in rows]
        att_map = self._fetch_attachments_map(conn, "memo_stage", stage_ids)
        res: dict[int, list[dict]] = {}
        for r in rows:
            d = dict(r)
            d["attachments"] = att_map.get(d["id"], [])
            res.setdefault(int(d["memo_id"]), []).append(d)
        return res

    def get_memo_stage_by_id(self, stage_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memo_stages WHERE id = ?", (int(stage_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["attachments"] = self._fetch_attachments_map(conn, "memo_stage", [d["id"]]).get(d["id"], [])
            return d

    def update_memo_stage(self, stage_id: int, data: dict, tz: datetime.timezone) -> Optional[dict]:
        now_str = self._now_iso(tz)
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM memo_stages WHERE id = ?", (int(stage_id),)).fetchone()
            if not old:
                return None
            title = str(data.get("title", old["title"]) or "").strip()[:120]
            content = str(data.get("content", old["content"]) or "").strip()
            tags = str(data.get("tags", old["tags"]) or "").strip()
            status = self._normalize_stage_status(data.get("status", old["status"]))
            conn.execute(
                """
                UPDATE memo_stages
                SET title = ?, content = ?, tags = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (title, content, tags, status, now_str, int(stage_id)),
            )
            conn.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (now_str, int(old["memo_id"])))
            row = conn.execute("SELECT * FROM memo_stages WHERE id = ?", (int(stage_id),)).fetchone()
            d = dict(row)
            d["attachments"] = self._fetch_attachments_map(conn, "memo_stage", [d["id"]]).get(d["id"], [])
            return d

    def _sync_memo_stages(
        self, conn: sqlite3.Connection, memo_id: int, raw_stages: list, now_str: str
    ) -> list[str]:
        """Synchronize stages for a memo while preserving existing stage IDs (and their attachments)."""
        existing_rows = conn.execute(
            "SELECT id FROM memo_stages WHERE memo_id = ?", (int(memo_id),)
        ).fetchall()
        existing_ids = {int(r["id"]) for r in existing_rows}
        kept_ids: set[int] = set()

        for idx, st in enumerate(raw_stages):
            if not isinstance(st, dict):
                continue
            st_title = str(st.get("title") or "").strip()[:120] or f"阶段 {idx + 1}"
            st_content = str(st.get("content") or "").strip()
            st_tags = str(st.get("tags") or "").strip()
            st_status = self._normalize_stage_status(st.get("status", "todo"))
            raw_id = st.get("id")
            st_id = int(raw_id) if raw_id is not None and str(raw_id).isdigit() else None

            if st_id is not None and st_id in existing_ids and st_id not in kept_ids:
                kept_ids.add(st_id)
                conn.execute(
                    """
                    UPDATE memo_stages
                    SET sort_order = ?, title = ?, content = ?, tags = ?, status = ?, updated_at = ?
                    WHERE id = ? AND memo_id = ?
                    """,
                    (idx, st_title, st_content, st_tags, st_status, now_str, st_id, int(memo_id)),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO memo_stages (memo_id, sort_order, title, content, tags, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (int(memo_id), idx, st_title, st_content, st_tags, st_status, now_str, now_str),
                )

        removed_ids = list(existing_ids - kept_ids)
        blobs_to_delete: list[str] = []
        if removed_ids:
            placeholders = ",".join("?" for _ in removed_ids)
            att_rows = conn.execute(
                f"SELECT storage_name FROM attachments WHERE owner_type = 'memo_stage' AND owner_id IN ({placeholders})",
                tuple(removed_ids),
            ).fetchall()
            blobs_to_delete = [r["storage_name"] for r in att_rows]
            conn.execute(
                f"DELETE FROM attachments WHERE owner_type = 'memo_stage' AND owner_id IN ({placeholders})",
                tuple(removed_ids),
            )
            conn.execute(
                f"DELETE FROM memo_stages WHERE id IN ({placeholders})",
                tuple(removed_ids),
            )
        return blobs_to_delete

    # ---------------- MEMOS ----------------

    def list_memos(self, search: str = "", group: str = "") -> list[dict]:
        q = (search or "").strip()
        grp = (group or "").strip()
        clauses = []
        params: list = []

        if grp == "__ungrouped__":
            clauses.append("TRIM(m.group_name) = ''")
        elif grp and grp != "all":
            clauses.append("m.group_name = ? COLLATE NOCASE")
            params.append(grp)

        if q:
            like = f"%{q}%"
            clauses.append(
                """(
                    m.uid LIKE ? OR m.title LIKE ? OR m.content LIKE ? OR m.tags LIKE ? OR m.group_name LIKE ?
                    OR EXISTS (
                        SELECT 1 FROM memo_stages s
                        WHERE s.memo_id = m.id
                          AND (s.title LIKE ? OR s.content LIKE ? OR s.tags LIKE ?)
                    )
                )"""
            )
            params.extend([like] * 8)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT m.* FROM memos m {where_sql} ORDER BY m.pinned DESC, m.updated_at DESC, m.id DESC",
                tuple(params),
            ).fetchall()
            items = [dict(r) for r in rows]
            memo_ids = [m["id"] for m in items]
            att_map = self._fetch_attachments_map(conn, "memo", memo_ids)
            stages_map = self._fetch_stages_map(conn, memo_ids)
            for m in items:
                m["memo_type"] = m.get("memo_type") or "standard"
                m["group_name"] = m.get("group_name") or ""
                m["attachments"] = att_map.get(m["id"], [])
                m["stages"] = stages_map.get(m["id"], [])
            return items

    def get_memo_by_id(self, memo_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["memo_type"] = d.get("memo_type") or "standard"
            d["group_name"] = d.get("group_name") or ""
            d["attachments"] = self._fetch_attachments_map(conn, "memo", [d["id"]]).get(d["id"], [])
            d["stages"] = self._fetch_stages_map(conn, [d["id"]]).get(d["id"], [])
            return d

    def get_memo_by_uid(self, uid: str) -> Optional[dict]:
        clean_uid = (uid or "").strip()
        if not clean_uid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memos WHERE uid = ? COLLATE NOCASE", (clean_uid,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["memo_type"] = d.get("memo_type") or "standard"
            d["group_name"] = d.get("group_name") or ""
            d["attachments"] = self._fetch_attachments_map(conn, "memo", [d["id"]]).get(d["id"], [])
            d["stages"] = self._fetch_stages_map(conn, [d["id"]]).get(d["id"], [])
            return d

    def search_memos_fuzzy(self, keyword: str, limit: int = 6) -> list[dict]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.id, m.uid, m.title, m.tags, m.group_name, m.memo_type, m.updated_at
                FROM memos m
                WHERE m.uid LIKE ? OR m.title LIKE ? OR m.tags LIKE ? OR m.group_name LIKE ?
                   OR EXISTS (
                       SELECT 1 FROM memo_stages s
                       WHERE s.memo_id = m.id AND (s.title LIKE ? OR s.tags LIKE ?)
                   )
                ORDER BY m.pinned DESC, m.updated_at DESC
                LIMIT ?
                """,
                (like, like, like, like, like, like, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def generate_unique_uid(self, prefix: str = "t") -> str:
        chars = "abcdefghjkmnpqrstuvwxyz23456789"
        with self._lock, self._connect() as conn:
            for _ in range(40):
                cand = prefix + "".join(secrets.choice(chars) for _ in range(4))
                if not conn.execute("SELECT 1 FROM memos WHERE uid = ? COLLATE NOCASE", (cand,)).fetchone():
                    return cand
        return prefix + secrets.token_hex(3)

    def create_memo(self, data: dict, tz: datetime.timezone, allow_empty_content: bool = False) -> dict:
        uid = str(data.get("uid") or "").strip()
        if not uid:
            raise ValueError("便签唯一 UID 不能为空")
        if any(ch.isspace() for ch in uid):
            raise ValueError("UID 中请勿包含空格（可使用字母、数字、中文、横线或下划线）")

        memo_type = str(data.get("memo_type") or "standard").strip().lower()
        if memo_type not in ("standard", "staged"):
            memo_type = "standard"
        group_name = self._normalize_group_name(data.get("group_name", ""))
        content = str(data.get("content") or "").strip()
        raw_stages = data.get("stages") if isinstance(data.get("stages"), list) else []

        if memo_type == "staged":
            valid_stages = [
                st for st in raw_stages
                if isinstance(st, dict)
                and (
                    str(st.get("title") or "").strip()
                    or str(st.get("content") or "").strip()
                    or str(st.get("tags") or "").strip()
                    or st.get("has_attachments")
                )
            ]
            if not valid_stages:
                raise ValueError("多阶段便签至少需要包含 1 个有标题、内容或附件的阶段")
        else:
            valid_stages = []
            if not content and not allow_empty_content and not data.get("has_attachments"):
                raise ValueError("便签内容和附件不能同时为空")

        title = str(data.get("title") or "").strip()
        if not title:
            if content:
                first_line = content.splitlines()[0].strip()
                title = first_line[:32] + ("…" if len(first_line) > 32 else "")
            elif memo_type == "staged" and valid_stages:
                st0_title = str(valid_stages[0].get("title") or "").strip()
                st0_content = str(valid_stages[0].get("content") or "").strip()
                seed = st0_title or (st0_content.splitlines()[0].strip() if st0_content else "")
                title = (seed[:32] + ("…" if len(seed) > 32 else "")) if seed else f"多阶段便签 ({uid})"
            else:
                title = f"附件便签 ({uid})"

        tags = str(data.get("tags") or "").strip()
        pinned = 1 if data.get("pinned") else 0
        now_str = self._now_iso(tz)

        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT id FROM memos WHERE uid = ? COLLATE NOCASE", (uid,)).fetchone()
            if existing:
                raise ValueError(f"UID '{uid}' 已存在，请更换其他唯一 UID")
            if group_name:
                self._ensure_memo_group_exists(conn, group_name, now_str)
            cur = conn.execute(
                """
                INSERT INTO memos (uid, title, content, tags, pinned, memo_type, group_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, title, content, tags, pinned, memo_type, group_name, now_str, now_str),
            )
            memo_id = int(cur.lastrowid)
            if memo_type == "staged":
                self._sync_memo_stages(conn, memo_id, valid_stages, now_str)
            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            d = dict(row)
            d["attachments"] = []
            d["stages"] = self._fetch_stages_map(conn, [memo_id]).get(memo_id, [])
            return d

    def update_memo(self, memo_id: int, data: dict, tz: datetime.timezone) -> dict:
        blobs_to_delete: list[str] = []
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            if not old:
                raise ValueError("便签不存在")

            uid = str(data.get("uid", old["uid"])).strip()
            if not uid:
                raise ValueError("便签唯一 UID 不能为空")
            if any(ch.isspace() for ch in uid):
                raise ValueError("UID 中请勿包含空格")

            dup = conn.execute(
                "SELECT id FROM memos WHERE uid = ? COLLATE NOCASE AND id != ?", (uid, memo_id)
            ).fetchone()
            if dup:
                raise ValueError(f"UID '{uid}' 已被其他便签占用")

            old_type = old["memo_type"] or "standard"
            memo_type = str(data.get("memo_type", old_type) or "standard").strip().lower()
            if memo_type not in ("standard", "staged"):
                memo_type = "standard"

            group_name = self._normalize_group_name(
                data["group_name"] if "group_name" in data else (old["group_name"] or "")
            )
            content = str(data.get("content", old["content"]) or "").strip()
            stages_provided = "stages" in data and isinstance(data.get("stages"), list)

            if memo_type == "staged":
                if stages_provided:
                    raw_stages = data.get("stages") or []
                    existing_stage_att_ids = {
                        int(r["owner_id"])
                        for r in conn.execute(
                            """
                            SELECT a.owner_id FROM attachments a
                            JOIN memo_stages s ON s.id = a.owner_id
                            WHERE a.owner_type = 'memo_stage' AND s.memo_id = ?
                            """,
                            (memo_id,),
                        ).fetchall()
                    }
                    valid_stages = [
                        st for st in raw_stages
                        if isinstance(st, dict)
                        and (
                            str(st.get("title") or "").strip()
                            or str(st.get("content") or "").strip()
                            or str(st.get("tags") or "").strip()
                            or st.get("has_attachments")
                            or (st.get("id") is not None and str(st.get("id")).isdigit() and int(st.get("id")) in existing_stage_att_ids)
                        )
                    ]
                    if not valid_stages:
                        raise ValueError("多阶段便签至少需要包含 1 个有效阶段")
                else:
                    existing_st_cnt = conn.execute(
                        "SELECT COUNT(*) FROM memo_stages WHERE memo_id = ?", (memo_id,)
                    ).fetchone()[0]
                    if existing_st_cnt == 0:
                        raise ValueError("多阶段便签至少需要包含 1 个有效阶段")
                    valid_stages = None
            else:
                valid_stages = [] if stages_provided else None
                existing_att_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM attachments WHERE owner_type = 'memo' AND owner_id = ?",
                    (memo_id,),
                ).fetchone()["c"]
                if not content and existing_att_cnt == 0 and not data.get("has_attachments"):
                    raise ValueError("便签内容和附件不能同时为空")

            title = str(data.get("title", old["title"]) or "").strip()
            if not title:
                if content:
                    first_line = content.splitlines()[0].strip()
                    title = first_line[:32] + ("…" if len(first_line) > 32 else "")
                elif memo_type == "staged" and valid_stages:
                    seed = str(valid_stages[0].get("title") or valid_stages[0].get("content") or "").strip()
                    title = (seed.splitlines()[0][:32] + ("…" if len(seed.splitlines()[0]) > 32 else "")) if seed else f"多阶段便签 ({uid})"
                else:
                    title = f"附件便签 ({uid})"

            tags = str(data.get("tags", old["tags"]) or "").strip()
            pinned = 1 if data.get("pinned", old["pinned"]) else 0
            now_str = self._now_iso(tz)

            if group_name:
                self._ensure_memo_group_exists(conn, group_name, now_str)

            conn.execute(
                """
                UPDATE memos
                SET uid = ?, title = ?, content = ?, tags = ?, pinned = ?,
                    memo_type = ?, group_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (uid, title, content, tags, pinned, memo_type, group_name, now_str, memo_id),
            )
            if memo_type == "staged" and valid_stages is not None:
                blobs_to_delete.extend(self._sync_memo_stages(conn, memo_id, valid_stages, now_str))
            elif memo_type == "standard" and (old_type == "staged" or stages_provided):
                blobs_to_delete.extend(self._sync_memo_stages(conn, memo_id, [], now_str))

            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            d = dict(row)
            d["attachments"] = self._fetch_attachments_map(conn, "memo", [memo_id]).get(memo_id, [])
            d["stages"] = self._fetch_stages_map(conn, [memo_id]).get(memo_id, [])

        for blob_name in blobs_to_delete:
            vault.delete_blob(blob_name)
        return d

    def upsert_memo_by_uid(self, uid: str, content: str, tz: datetime.timezone, title: str = "") -> tuple[dict, bool]:
        """Used by Telegram /add command to quickly add or update a memo."""
        existing = self.get_memo_by_uid(uid)
        if existing:
            updated = self.update_memo(
                existing["id"],
                {"uid": uid, "content": content, "title": title or existing["title"]},
                tz,
            )
            return updated, False
        created = self.create_memo({"uid": uid, "content": content, "title": title}, tz)
        return created, True

    def delete_memo(self, memo_id: int) -> bool:
        blobs: list[str] = []
        with self._lock, self._connect() as conn:
            atts = conn.execute(
                "SELECT storage_name FROM attachments WHERE owner_type = 'memo' AND owner_id = ?",
                (memo_id,),
            ).fetchall()
            stage_atts = conn.execute(
                """
                SELECT a.storage_name FROM attachments a
                JOIN memo_stages s ON s.id = a.owner_id
                WHERE a.owner_type = 'memo_stage' AND s.memo_id = ?
                """,
                (memo_id,),
            ).fetchall()
            blobs = [a["storage_name"] for a in atts] + [a["storage_name"] for a in stage_atts]

            conn.execute("DELETE FROM attachments WHERE owner_type = 'memo' AND owner_id = ?", (memo_id,))
            conn.execute(
                """
                DELETE FROM attachments
                WHERE owner_type = 'memo_stage'
                  AND owner_id IN (SELECT id FROM memo_stages WHERE memo_id = ?)
                """,
                (memo_id,),
            )
            cur = conn.execute("DELETE FROM memos WHERE id = ?", (memo_id,))
            deleted = cur.rowcount > 0
        for b in blobs:
            vault.delete_blob(b)
        return deleted

    # ---------------- REAL-TIME TRANSFERS (PHONE <-> PC) ----------------

    def purge_expired_transfers(self) -> list[int]:
        now_ts = int(time.time())
        removed_ids = []
        with self._lock, self._connect() as conn:
            expired = conn.execute(
                "SELECT id FROM transfers WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (now_ts,),
            ).fetchall()
            if not expired:
                return []
            removed_ids = [int(r["id"]) for r in expired]
            placeholders = ",".join("?" for _ in removed_ids)
            atts = conn.execute(
                f"SELECT storage_name FROM attachments WHERE owner_type = 'transfer' AND owner_id IN ({placeholders})",
                tuple(removed_ids),
            ).fetchall()
            conn.execute(
                f"DELETE FROM attachments WHERE owner_type = 'transfer' AND owner_id IN ({placeholders})",
                tuple(removed_ids),
            )
            conn.execute(f"DELETE FROM transfers WHERE id IN ({placeholders})", tuple(removed_ids))
            for a in atts:
                vault.delete_blob(a["storage_name"])
        return removed_ids

    def list_transfers(self, limit: int = 80) -> list[dict]:
        self.purge_expired_transfers()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM transfers ORDER BY id DESC LIMIT ?", (max(1, min(200, int(limit))),)
            ).fetchall()
            items = [dict(r) for r in rows]
            att_map = self._fetch_attachments_map(conn, "transfer", [t["id"] for t in items])
            now_ts = int(time.time())
            for t in items:
                t["attachments"] = att_map.get(t["id"], [])
                t["is_e2ee"] = bool(t["is_e2ee"])
                t["burn_after_read"] = bool(t["burn_after_read"])
                t["ttl_left_sec"] = max(0, int(t["expires_at"]) - now_ts) if t["expires_at"] else None
            return items

    def get_transfer(self, transfer_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM transfers WHERE id = ?", (int(transfer_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["attachments"] = self._fetch_attachments_map(conn, "transfer", [d["id"]]).get(d["id"], [])
            d["is_e2ee"] = bool(d["is_e2ee"])
            d["burn_after_read"] = bool(d["burn_after_read"])
            now_ts = int(time.time())
            d["ttl_left_sec"] = max(0, int(d["expires_at"]) - now_ts) if d["expires_at"] else None
            return d

    def create_transfer(self, data: dict, tz: datetime.timezone) -> dict:
        content = str(data.get("content") or "").strip()
        has_att = bool(data.get("has_attachments"))
        if not content and not has_att:
            raise ValueError("请输入传输内容或上传图片/文件")

        sender_device = str(data.get("sender_device") or "🌐 网页端").strip()[:32]
        is_e2ee = 1 if data.get("is_e2ee") else 0
        e2ee_meta = str(data.get("e2ee_meta") or "").strip()
        burn = 1 if data.get("burn_after_read") else 0

        try:
            ttl_min = int(data.get("ttl_minutes") if data.get("ttl_minutes") is not None else 1440)
        except ValueError:
            ttl_min = 1440
        expires_at = (int(time.time()) + ttl_min * 60) if ttl_min > 0 else None

        now_str = self._now_iso(tz)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO transfers (
                    content, sender_device, is_e2ee, e2ee_meta,
                    burn_after_read, expires_at, saved_memo_id, saved_memo_uid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, '', ?)
                """,
                (content, sender_device, is_e2ee, e2ee_meta, burn, expires_at, now_str),
            )
            tid = cur.lastrowid
        return self.get_transfer(tid)

    def promote_transfer_to_memo(self, transfer_id: int, opts: dict, tz: datetime.timezone) -> dict:
        tr = self.get_transfer(transfer_id)
        if not tr:
            raise ValueError("传输记录不存在或已过期销毁")
        if tr["is_e2ee"]:
            raise ValueError("端到端密文传输项无法直接存入明文便签（请先关闭 E2EE 或在客户端解密后保存）")

        raw_atts = self.list_attachments_raw("transfer", transfer_id)
        uid = str(opts.get("uid") or "").strip() or self.generate_unique_uid("t")
        title = str(opts.get("title") or "").strip()
        if not title and not tr["content"] and raw_atts:
            title = raw_atts[0]["orig_name"][:32]

        memo = self.create_memo(
            {
                "uid": uid,
                "title": title,
                "content": tr["content"],
                "tags": str(opts.get("tags") or "极速互传").strip(),
                "group_name": self._normalize_group_name(opts.get("group_name", "")),
                "pinned": bool(opts.get("pinned", False)),
                "has_attachments": bool(raw_atts),
            },
            tz=tz,
            allow_empty_content=bool(raw_atts),
        )

        # Clone encrypted vault blobs independently so memo survives transfer expiry/deletion
        copied_blobs = []
        try:
            for att in raw_atts:
                new_storage = vault.copy_blob(att["storage_name"])
                copied_blobs.append(new_storage)
                att_id = secrets.token_hex(12)
                now_str = self._now_iso(tz)
                with self._lock, self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO attachments (
                            id, owner_type, owner_id, orig_name, mime_type,
                            size_bytes, is_image, is_e2ee, e2ee_meta, storage_name, created_at
                        ) VALUES (?, 'memo', ?, ?, ?, ?, ?, 0, '', ?, ?)
                        """,
                        (
                            att_id,
                            memo["id"],
                            att["orig_name"],
                            att["mime_type"],
                            att["size_bytes"],
                            att["is_image"],
                            new_storage,
                            now_str,
                        ),
                    )
            with self._lock, self._connect() as conn:
                conn.execute(
                    "UPDATE transfers SET saved_memo_id = ?, saved_memo_uid = ? WHERE id = ?",
                    (memo["id"], memo["uid"], int(transfer_id)),
                )
        except Exception:
            for b in copied_blobs:
                vault.delete_blob(b)
            self.delete_memo(memo["id"])
            raise

        return self.get_memo_by_id(memo["id"])

    def delete_transfer(self, transfer_id: int) -> bool:
        with self._lock, self._connect() as conn:
            atts = conn.execute(
                "SELECT storage_name FROM attachments WHERE owner_type = 'transfer' AND owner_id = ?",
                (int(transfer_id),),
            ).fetchall()
            conn.execute("DELETE FROM attachments WHERE owner_type = 'transfer' AND owner_id = ?", (int(transfer_id),))
            cur = conn.execute("DELETE FROM transfers WHERE id = ?", (int(transfer_id),))
            for a in atts:
                vault.delete_blob(a["storage_name"])
            return cur.rowcount > 0

    def clear_all_transfers(self) -> int:
        with self._lock, self._connect() as conn:
            atts = conn.execute(
                "SELECT storage_name FROM attachments WHERE owner_type = 'transfer'"
            ).fetchall()
            conn.execute("DELETE FROM attachments WHERE owner_type = 'transfer'")
            cur = conn.execute("DELETE FROM transfers")
            for a in atts:
                vault.delete_blob(a["storage_name"])
            return cur.rowcount

    # ---------------- EVENTS ----------------

    def list_events(self, search: str = "") -> list[dict]:
        q = (search or "").strip()
        with self._lock, self._connect() as conn:
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE name LIKE ? OR category LIKE ? OR url LIKE ? OR notes LIKE ? OR cost LIKE ?
                    ORDER BY enabled DESC,
                             CASE WHEN next_remind_at IS NULL THEN 1 ELSE 0 END ASC,
                             next_remind_at ASC,
                             event_date ASC,
                             id DESC
                    """,
                    (like, like, like, like, like),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    ORDER BY enabled DESC,
                             CASE WHEN next_remind_at IS NULL THEN 1 ELSE 0 END ASC,
                             next_remind_at ASC,
                             event_date ASC,
                             id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_event(self, event_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(row) if row else None

    def _normalize_event_payload(self, data: dict, tz: datetime.timezone, existing: Optional[dict] = None) -> dict:
        base = dict(existing) if existing else {}
        name = str(data.get("name", base.get("name", ""))).strip()
        if not name:
            raise ValueError("事件名称不能为空")

        today_str = datetime.datetime.now(tz=tz).date().isoformat()
        event_date = str(data.get("event_date", base.get("event_date", today_str))).strip() or today_str
        # Validate YYYY-MM-DD
        event_date = parse_date_safe(event_date, datetime.datetime.now(tz=tz).date()).isoformat()

        event_cycle_unit = str(data.get("event_cycle_unit", base.get("event_cycle_unit", "month"))).strip()
        if event_cycle_unit not in ("once", "day", "week", "month", "year"):
            event_cycle_unit = "month"
        event_cycle_val = max(1, int(data.get("event_cycle_val", base.get("event_cycle_val", 1)) or 1))

        remind_mode = str(data.get("remind_mode", base.get("remind_mode", "interval"))).strip()
        if remind_mode not in ("interval", "advance"):
            remind_mode = "interval"

        remind_unit = str(data.get("remind_unit", base.get("remind_unit", "day"))).strip()
        if remind_unit not in ("minute", "hour", "day", "week", "month", "once"):
            remind_unit = "day"
        remind_val = max(1, int(data.get("remind_val", base.get("remind_val", 1)) or 1))
        advance_days = max(0, int(data.get("advance_days", base.get("advance_days", 3)) or 0))

        h, m = parse_time_safe(data.get("remind_time", base.get("remind_time", "09:00")))
        remind_time = f"{h:02d}:{m:02d}"

        cost = str(data.get("cost", base.get("cost", ""))).strip()
        currency = str(data.get("currency", base.get("currency", "CNY"))).strip() or "CNY"
        url = str(data.get("url", base.get("url", ""))).strip()
        if url and not (url.startswith("http://") or url.startswith("https://")):
            url = "https://" + url

        notes = str(data.get("notes", base.get("notes", ""))).strip()
        raw_cat = str(data.get("category", base.get("category", ""))).strip()
        category = raw_cat if raw_cat else infer_event_category(name, notes)
        enabled = 1 if data.get("enabled", base.get("enabled", 1)) else 0

        payload = {
            "name": name,
            "category": category,
            "event_date": event_date,
            "event_cycle_val": event_cycle_val,
            "event_cycle_unit": event_cycle_unit,
            "remind_mode": remind_mode,
            "remind_val": remind_val,
            "remind_unit": remind_unit,
            "advance_days": advance_days,
            "remind_time": remind_time,
            "cost": cost,
            "currency": currency,
            "url": url,
            "notes": notes,
            "enabled": enabled,
        }
        norm_date, next_ts = compute_schedule(payload, tz=tz, just_reminded=False)
        payload["event_date"] = norm_date
        payload["next_remind_at"] = next_ts
        return payload

    def create_event(self, data: dict, tz: datetime.timezone) -> dict:
        payload = self._normalize_event_payload(data, tz)
        now_str = self._now_iso(tz)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (
                    name, category, event_date, event_cycle_val, event_cycle_unit,
                    remind_mode, remind_val, remind_unit, advance_days, remind_time,
                    cost, currency, url, notes, enabled,
                    next_remind_at, last_reminded_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    payload["name"],
                    payload["category"],
                    payload["event_date"],
                    payload["event_cycle_val"],
                    payload["event_cycle_unit"],
                    payload["remind_mode"],
                    payload["remind_val"],
                    payload["remind_unit"],
                    payload["advance_days"],
                    payload["remind_time"],
                    payload["cost"],
                    payload["currency"],
                    payload["url"],
                    payload["notes"],
                    payload["enabled"],
                    payload["next_remind_at"],
                    now_str,
                    now_str,
                ),
            )
            row = conn.execute("SELECT * FROM events WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def update_event(self, event_id: int, data: dict, tz: datetime.timezone) -> dict:
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not old:
                raise ValueError("事件不存在")
            payload = self._normalize_event_payload(data, tz, existing=dict(old))
            now_str = self._now_iso(tz)
            conn.execute(
                """
                UPDATE events SET
                    name = ?, category = ?, event_date = ?, event_cycle_val = ?, event_cycle_unit = ?,
                    remind_mode = ?, remind_val = ?, remind_unit = ?, advance_days = ?, remind_time = ?,
                    cost = ?, currency = ?, url = ?, notes = ?, enabled = ?,
                    next_remind_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload["name"],
                    payload["category"],
                    payload["event_date"],
                    payload["event_cycle_val"],
                    payload["event_cycle_unit"],
                    payload["remind_mode"],
                    payload["remind_val"],
                    payload["remind_unit"],
                    payload["advance_days"],
                    payload["remind_time"],
                    payload["cost"],
                    payload["currency"],
                    payload["url"],
                    payload["notes"],
                    payload["enabled"],
                    payload["next_remind_at"],
                    now_str,
                    event_id,
                ),
            )
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(row)

    def delete_event(self, event_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
            return cur.rowcount > 0

    def get_due_events(self, now_ts: int) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE enabled = 1 AND next_remind_at IS NOT NULL AND next_remind_at <= ?
                ORDER BY next_remind_at ASC
                """,
                (now_ts,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_event_reminded(self, event_id: int, now_ts: int, tz: datetime.timezone) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not row:
                return None
            ev = dict(row)
            new_date, next_ts = compute_schedule(ev, tz=tz, now_ts=now_ts, just_reminded=True)
            enabled = ev["enabled"]
            if next_ts is None and ev["event_cycle_unit"] == "once":
                enabled = 0
            now_str = self._now_iso(tz)
            conn.execute(
                """
                UPDATE events
                SET event_date = ?, next_remind_at = ?, last_reminded_at = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_date, next_ts, now_ts, enabled, now_str, event_id),
            )
            updated = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(updated)

    def complete_event_cycle(self, event_id: int, tz: datetime.timezone) -> Optional[dict]:
        """Roll event_date forward by one event_cycle (or finish if one-time) and recompute next reminder."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not row:
                return None
            ev = dict(row)
            now_str = self._now_iso(tz)
            if ev["event_cycle_unit"] == "once":
                conn.execute(
                    "UPDATE events SET enabled = 0, next_remind_at = NULL, updated_at = ? WHERE id = ?",
                    (now_str, event_id),
                )
            else:
                today = datetime.datetime.now(tz=tz).date()
                cur_d = parse_date_safe(ev["event_date"], today)
                next_d = advance_date(cur_d, ev["event_cycle_val"], ev["event_cycle_unit"])
                while next_d <= today:
                    next_d = advance_date(next_d, ev["event_cycle_val"], ev["event_cycle_unit"])
                ev["event_date"] = next_d.isoformat()
                new_date, next_ts = compute_schedule(ev, tz=tz, just_reminded=False)
                conn.execute(
                    "UPDATE events SET event_date = ?, next_remind_at = ?, updated_at = ? WHERE id = ?",
                    (new_date, next_ts, now_str, event_id),
                )
            updated = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(updated)

    def snooze_event(self, event_id: int, snooze_seconds: int, tz: datetime.timezone) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not row:
                return None
            next_ts = int(time.time()) + max(60, snooze_seconds)
            now_str = self._now_iso(tz)
            conn.execute(
                "UPDATE events SET enabled = 1, next_remind_at = ?, updated_at = ? WHERE id = ?",
                (next_ts, now_str, event_id),
            )
            updated = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(updated)

    def recalculate_all_schedules(self, tz: datetime.timezone):
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM events").fetchall()
            for r in rows:
                ev = dict(r)
                new_date, next_ts = compute_schedule(ev, tz=tz, just_reminded=False)
                conn.execute(
                    "UPDATE events SET event_date = ?, next_remind_at = ? WHERE id = ?",
                    (new_date, next_ts, ev["id"]),
                )

    # ---------------- SAVINGS & WEALTH TRACKER ----------------

    def get_fx_settings(self) -> dict:
        rates = dict(DEFAULT_FX_RATES_TO_CNY)
        primary = "CNY"
        with self._lock, self._connect() as conn:
            row_r = conn.execute("SELECT value FROM kv_store WHERE key = 'fx_rates_to_cny'").fetchone()
            if row_r:
                try:
                    loaded = json.loads(row_r["value"])
                    if isinstance(loaded, dict):
                        for k, v in loaded.items():
                            fv = float(v)
                            if fv > 0:
                                rates[str(k).upper()] = fv
                except Exception:
                    pass
            row_p = conn.execute("SELECT value FROM kv_store WHERE key = 'primary_currency'").fetchone()
            if row_p and str(row_p["value"]).strip().upper() in rates:
                primary = str(row_p["value"]).strip().upper()
        rates["CNY"] = 1.0
        return {"primary_currency": primary, "fx_rates_to_cny": rates}

    def update_fx_settings(self, primary_currency: str, fx_rates_to_cny: Optional[dict] = None) -> dict:
        cur_settings = self.get_fx_settings()
        rates = cur_settings["fx_rates_to_cny"]
        if isinstance(fx_rates_to_cny, dict):
            for k, v in fx_rates_to_cny.items():
                code = str(k).strip().upper()
                if not code:
                    continue
                val = float(v)
                if val <= 0:
                    raise ValueError(f"币种 {code} 的汇率必须大于 0")
                rates[code] = round(val, 6)
        rates["CNY"] = 1.0
        primary = str(primary_currency or cur_settings["primary_currency"]).strip().upper()
        if primary not in rates:
            primary = "CNY"

        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_store (key, value) VALUES ('fx_rates_to_cny', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(rates, ensure_ascii=False),),
            )
            conn.execute(
                "INSERT INTO kv_store (key, value) VALUES ('primary_currency', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (primary,),
            )
        return {"primary_currency": primary, "fx_rates_to_cny": rates}

    @staticmethod
    def _convert_currency(amount: float, from_cur: str, to_cur: str, rates_to_cny: dict) -> float:
        f_code = (from_cur or "CNY").upper()
        t_code = (to_cur or "CNY").upper()
        if f_code == t_code:
            return round(float(amount), 2)
        in_cny = float(amount) * float(rates_to_cny.get(f_code, 1.0))
        target_rate = float(rates_to_cny.get(t_code, 1.0)) or 1.0
        return round(in_cny / target_rate, 2)

    def list_savings_accounts(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM savings_accounts ORDER BY sort_order ASC, balance DESC, id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_savings_account(self, account_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (account_id,)).fetchone()
            return dict(row) if row else None

    def get_or_create_default_savings_account(
        self, tz: datetime.timezone, account_name: str = "", currency: str = "CNY"
    ) -> dict:
        clean_name = (account_name or "").strip()
        with self._lock, self._connect() as conn:
            if clean_name:
                found = conn.execute(
                    "SELECT * FROM savings_accounts WHERE name = ? COLLATE NOCASE", (clean_name,)
                ).fetchone()
                if found:
                    return dict(found)
            else:
                first = conn.execute(
                    "SELECT * FROM savings_accounts ORDER BY sort_order ASC, id ASC LIMIT 1"
                ).fetchone()
                if first:
                    return dict(first)

        return self.create_savings_account(
            {
                "name": clean_name or "默认储蓄金库",
                "category": "活期/余额宝",
                "currency": currency or "CNY",
                "balance": 0.0,
            },
            tz=tz,
        )

    def create_savings_account(self, data: dict, tz: datetime.timezone) -> dict:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("存款账户名称不能为空")
        category = str(data.get("category") or "银行定期").strip() or "银行定期"
        currency = str(data.get("currency") or "CNY").strip().upper() or "CNY"
        try:
            balance = round(float(data.get("balance") or 0.0), 2)
        except ValueError as e:
            raise ValueError("初始余额必须是有效数字") from e
        if balance < 0:
            raise ValueError("账户余额不能为负数")

        try:
            interest_rate = round(max(0.0, float(data.get("interest_rate") or 0.0)), 4)
        except ValueError:
            interest_rate = 0.0

        maturity_raw = str(data.get("maturity_date") or "").strip()
        maturity_date = ""
        if maturity_raw:
            maturity_date = parse_date_safe(maturity_raw, datetime.datetime.now(tz=tz).date()).isoformat()

        include_in_total = 1 if data.get("include_in_total", True) else 0
        notes = str(data.get("notes") or "").strip()
        now_str = self._now_iso(tz)
        today_str = datetime.datetime.now(tz=tz).date().isoformat()

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO savings_accounts (
                    name, category, currency, balance, interest_rate,
                    maturity_date, include_in_total, notes, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    name,
                    category,
                    currency,
                    balance,
                    interest_rate,
                    maturity_date,
                    include_in_total,
                    notes,
                    now_str,
                    now_str,
                ),
            )
            acc_id = cur.lastrowid
            if balance > 0 and data.get("record_initial", True):
                conn.execute(
                    """
                    INSERT INTO savings_records (
                        account_id, tx_type, amount, delta, balance_after,
                        category, tx_date, notes, created_at
                    ) VALUES (?, 'adjust', ?, ?, ?, '初始建账', ?, '创建账户初始余额', ?)
                    """,
                    (acc_id, balance, balance, balance, today_str, now_str),
                )
            row = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (acc_id,)).fetchone()
            return dict(row)

    def update_savings_account(self, account_id: int, data: dict, tz: datetime.timezone) -> dict:
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (account_id,)).fetchone()
            if not old:
                raise ValueError("存款账户不存在")

            name = str(data.get("name", old["name"])).strip()
            if not name:
                raise ValueError("存款账户名称不能为空")
            category = str(data.get("category", old["category"])).strip() or "银行定期"
            currency = str(data.get("currency", old["currency"])).strip().upper() or "CNY"

            new_balance = float(old["balance"])
            if "balance" in data and data["balance"] is not None and str(data["balance"]).strip() != "":
                try:
                    new_balance = round(float(data["balance"]), 2)
                except ValueError as e:
                    raise ValueError("账户余额必须是有效数字") from e
                if new_balance < 0:
                    raise ValueError("账户余额不能为负数")

            try:
                interest_rate = round(max(0.0, float(data.get("interest_rate", old["interest_rate"]) or 0.0)), 4)
            except ValueError:
                interest_rate = float(old["interest_rate"])

            if "maturity_date" in data:
                m_raw = str(data.get("maturity_date") or "").strip()
                maturity_date = (
                    parse_date_safe(m_raw, datetime.datetime.now(tz=tz).date()).isoformat() if m_raw else ""
                )
            else:
                maturity_date = old["maturity_date"]

            include_in_total = 1 if data.get("include_in_total", old["include_in_total"]) else 0
            notes = str(data.get("notes", old["notes"])).strip()
            now_str = self._now_iso(tz)
            today_str = datetime.datetime.now(tz=tz).date().isoformat()

            delta = round(new_balance - float(old["balance"]), 2)
            conn.execute(
                """
                UPDATE savings_accounts SET
                    name = ?, category = ?, currency = ?, balance = ?, interest_rate = ?,
                    maturity_date = ?, include_in_total = ?, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    category,
                    currency,
                    new_balance,
                    interest_rate,
                    maturity_date,
                    include_in_total,
                    notes,
                    now_str,
                    account_id,
                ),
            )
            if abs(delta) >= 0.005:
                conn.execute(
                    """
                    INSERT INTO savings_records (
                        account_id, tx_type, amount, delta, balance_after,
                        category, tx_date, notes, created_at
                    ) VALUES (?, 'adjust', ?, ?, ?, '余额校准', ?, '编辑账户直接调整余额', ?)
                    """,
                    (account_id, abs(delta), delta, new_balance, today_str, now_str),
                )
            row = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (account_id,)).fetchone()
            return dict(row)

    def delete_savings_account(self, account_id: int) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE savings_goals SET link_mode = 'manual', linked_account_id = NULL WHERE linked_account_id = ?",
                (account_id,),
            )
            cur = conn.execute("DELETE FROM savings_accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    # -------- Savings Records (Deposits / Withdrawals / Adjustments / Transfers) --------

    def list_savings_records(
        self,
        account_id: Optional[int] = None,
        tx_type: str = "",
        month: str = "",
        search: str = "",
        limit: int = 120,
    ) -> list[dict]:
        clauses = []
        params = []
        if account_id:
            clauses.append("r.account_id = ?")
            params.append(int(account_id))
        if tx_type:
            clauses.append("r.tx_type = ?")
            params.append(tx_type.strip())
        if month:
            clauses.append("r.tx_date LIKE ?")
            params.append(f"{month.strip()}%")
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(r.category LIKE ? OR r.notes LIKE ? OR a.name LIKE ?)")
            params.extend([like, like, like])

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(1000, int(limit or 120))))

        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, a.name AS account_name, a.currency AS currency
                FROM savings_records r
                JOIN savings_accounts a ON a.id = r.account_id
                {where_sql}
                ORDER BY r.tx_date DESC, r.id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_savings_record(self, data: dict, tz: datetime.timezone) -> dict:
        tx_type = str(data.get("tx_type") or "deposit").strip()
        if tx_type not in ("deposit", "withdraw", "adjust"):
            raise ValueError("无效的流水类型（需为 deposit / withdraw / adjust）")

        acc_id = data.get("account_id")
        if not acc_id:
            acc = self.get_or_create_default_savings_account(tz=tz, currency=data.get("currency") or "CNY")
            acc_id = acc["id"]
        else:
            acc_id = int(acc_id)

        try:
            raw_val = round(float(data.get("amount") if data.get("amount") is not None else 0.0), 2)
        except ValueError as e:
            raise ValueError("请输入有效的金额数字") from e

        if tx_type in ("deposit", "withdraw") and raw_val <= 0:
            raise ValueError("存入或支取金额必须大于 0")
        if tx_type == "adjust" and raw_val < 0:
            raise ValueError("校准后的余额不能小于 0")

        default_cat = {"deposit": "工资结余", "withdraw": "日常支取", "adjust": "余额校准"}[tx_type]
        category = str(data.get("category") or "").strip() or default_cat
        today = datetime.datetime.now(tz=tz).date()
        tx_date = parse_date_safe(str(data.get("tx_date") or today.isoformat()), today).isoformat()
        notes = str(data.get("notes") or "").strip()
        now_str = self._now_iso(tz)

        with self._lock, self._connect() as conn:
            acc_row = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (acc_id,)).fetchone()
            if not acc_row:
                raise ValueError("关联的存款账户不存在")

            old_bal = float(acc_row["balance"])
            if tx_type == "deposit":
                delta = raw_val
                amount = raw_val
                new_bal = round(old_bal + delta, 2)
            elif tx_type == "withdraw":
                if raw_val > old_bal + 1e-6:
                    raise ValueError(
                        f"账户「{acc_row['name']}」当前余额不足（当前: {old_bal:.2f} {acc_row['currency']}）"
                    )
                delta = -raw_val
                amount = raw_val
                new_bal = round(max(0.0, old_bal + delta), 2)
            else:
                # adjust: raw_val represents target new balance
                new_bal = raw_val
                delta = round(new_bal - old_bal, 2)
                amount = abs(delta)

            conn.execute(
                "UPDATE savings_accounts SET balance = ?, updated_at = ? WHERE id = ?",
                (new_bal, now_str, acc_id),
            )
            cur = conn.execute(
                """
                INSERT INTO savings_records (
                    account_id, tx_type, amount, delta, balance_after,
                    category, tx_date, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (acc_id, tx_type, amount, delta, new_bal, category, tx_date, notes, now_str),
            )
            rec = conn.execute(
                """
                SELECT r.*, a.name AS account_name, a.currency AS currency
                FROM savings_records r
                JOIN savings_accounts a ON a.id = r.account_id
                WHERE r.id = ?
                """,
                (cur.lastrowid,),
            ).fetchone()
            return dict(rec)

    def transfer_savings(self, data: dict, tz: datetime.timezone) -> dict:
        from_id = int(data.get("from_account_id") or 0)
        to_id = int(data.get("to_account_id") or 0)
        if not from_id or not to_id or from_id == to_id:
            raise ValueError("请选择两个不同的转出与转入账户")

        try:
            out_amount = round(float(data.get("amount") or 0.0), 2)
        except ValueError as e:
            raise ValueError("划转金额必须是有效数字") from e
        if out_amount <= 0:
            raise ValueError("划转金额必须大于 0")

        today = datetime.datetime.now(tz=tz).date()
        tx_date = parse_date_safe(str(data.get("tx_date") or today.isoformat()), today).isoformat()
        user_notes = str(data.get("notes") or "").strip()
        now_str = self._now_iso(tz)
        fx = self.get_fx_settings()["fx_rates_to_cny"]

        with self._lock, self._connect() as conn:
            from_acc = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (from_id,)).fetchone()
            to_acc = conn.execute("SELECT * FROM savings_accounts WHERE id = ?", (to_id,)).fetchone()
            if not from_acc or not to_acc:
                raise ValueError("转出或转入账户不存在")

            if out_amount > float(from_acc["balance"]) + 1e-6:
                raise ValueError(
                    f"转出账户「{from_acc['name']}」余额不足（当前: {from_acc['balance']:.2f} {from_acc['currency']}）"
                )

            if data.get("to_amount") is not None and str(data.get("to_amount")).strip() != "":
                in_amount = round(float(data["to_amount"]), 2)
                if in_amount <= 0:
                    raise ValueError("转入到账金额必须大于 0")
            else:
                in_amount = self._convert_currency(out_amount, from_acc["currency"], to_acc["currency"], fx)

            new_from_bal = round(max(0.0, float(from_acc["balance"]) - out_amount), 2)
            new_to_bal = round(float(to_acc["balance"]) + in_amount, 2)

            conn.execute(
                "UPDATE savings_accounts SET balance = ?, updated_at = ? WHERE id = ?",
                (new_from_bal, now_str, from_id),
            )
            conn.execute(
                "UPDATE savings_accounts SET balance = ?, updated_at = ? WHERE id = ?",
                (new_to_bal, now_str, to_id),
            )

            out_note = f"转至「{to_acc['name']}」" + (f" · {user_notes}" if user_notes else "")
            in_note = f"由「{from_acc['name']}」转入" + (f" · {user_notes}" if user_notes else "")

            conn.execute(
                """
                INSERT INTO savings_records (
                    account_id, tx_type, amount, delta, balance_after,
                    category, tx_date, notes, created_at
                ) VALUES (?, 'transfer_out', ?, ?, ?, '账户互转', ?, ?, ?)
                """,
                (from_id, out_amount, -out_amount, new_from_bal, tx_date, out_note, now_str),
            )
            conn.execute(
                """
                INSERT INTO savings_records (
                    account_id, tx_type, amount, delta, balance_after,
                    category, tx_date, notes, created_at
                ) VALUES (?, 'transfer_in', ?, ?, ?, '账户互转', ?, ?, ?)
                """,
                (to_id, in_amount, in_amount, new_to_bal, tx_date, in_note, now_str),
            )

        return {
            "from_account": from_acc["name"],
            "to_account": to_acc["name"],
            "out_amount": out_amount,
            "in_amount": in_amount,
        }

    def delete_savings_record(self, record_id: int, revert_balance: bool = True, tz: Optional[datetime.timezone] = None) -> bool:
        if tz is None:
            tz = datetime.timezone.utc
        now_str = self._now_iso(tz)
        with self._lock, self._connect() as conn:
            rec = conn.execute("SELECT * FROM savings_records WHERE id = ?", (record_id,)).fetchone()
            if not rec:
                return False
            if revert_balance:
                acc = conn.execute(
                    "SELECT balance FROM savings_accounts WHERE id = ?", (rec["account_id"],)
                ).fetchone()
                if acc:
                    restored = round(max(0.0, float(acc["balance"]) - float(rec["delta"])), 2)
                    conn.execute(
                        "UPDATE savings_accounts SET balance = ?, updated_at = ? WHERE id = ?",
                        (restored, now_str, rec["account_id"]),
                    )
            cur = conn.execute("DELETE FROM savings_records WHERE id = ?", (record_id,))
            return cur.rowcount > 0

    # -------- Savings Goals --------

    def list_savings_goals(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM savings_goals ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def create_savings_goal(self, data: dict, tz: datetime.timezone) -> dict:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("攒钱目标名称不能为空")
        try:
            target_amount = round(float(data.get("target_amount") or 0.0), 2)
        except ValueError as e:
            raise ValueError("目标金额必须是有效数字") from e
        if target_amount <= 0:
            raise ValueError("目标金额必须大于 0")

        currency = str(data.get("currency") or "CNY").strip().upper() or "CNY"
        link_mode = str(data.get("link_mode") or "all").strip()
        if link_mode not in ("all", "account", "manual"):
            link_mode = "all"

        linked_account_id = None
        if link_mode == "account" and data.get("linked_account_id"):
            linked_account_id = int(data["linked_account_id"])

        try:
            manual_amount = round(max(0.0, float(data.get("manual_amount") or 0.0)), 2)
        except ValueError:
            manual_amount = 0.0

        d_raw = str(data.get("deadline") or "").strip()
        deadline = parse_date_safe(d_raw, datetime.datetime.now(tz=tz).date()).isoformat() if d_raw else ""
        notes = str(data.get("notes") or "").strip()
        now_str = self._now_iso(tz)

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO savings_goals (
                    name, target_amount, currency, link_mode, linked_account_id,
                    manual_amount, deadline, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    target_amount,
                    currency,
                    link_mode,
                    linked_account_id,
                    manual_amount,
                    deadline,
                    notes,
                    now_str,
                    now_str,
                ),
            )
            row = conn.execute("SELECT * FROM savings_goals WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def update_savings_goal(self, goal_id: int, data: dict, tz: datetime.timezone) -> dict:
        with self._lock, self._connect() as conn:
            old = conn.execute("SELECT * FROM savings_goals WHERE id = ?", (goal_id,)).fetchone()
            if not old:
                raise ValueError("攒钱目标不存在")

            name = str(data.get("name", old["name"])).strip()
            if not name:
                raise ValueError("攒钱目标名称不能为空")
            target_amount = round(float(data.get("target_amount", old["target_amount"]) or 0.0), 2)
            if target_amount <= 0:
                raise ValueError("目标金额必须大于 0")

            currency = str(data.get("currency", old["currency"])).strip().upper() or "CNY"
            link_mode = str(data.get("link_mode", old["link_mode"])).strip()
            if link_mode not in ("all", "account", "manual"):
                link_mode = "all"

            linked_account_id = old["linked_account_id"]
            if link_mode == "account":
                if data.get("linked_account_id"):
                    linked_account_id = int(data["linked_account_id"])
            else:
                linked_account_id = None

            manual_amount = round(max(0.0, float(data.get("manual_amount", old["manual_amount"]) or 0.0)), 2)

            if "deadline" in data:
                d_raw = str(data.get("deadline") or "").strip()
                deadline = (
                    parse_date_safe(d_raw, datetime.datetime.now(tz=tz).date()).isoformat() if d_raw else ""
                )
            else:
                deadline = old["deadline"]

            notes = str(data.get("notes", old["notes"])).strip()
            now_str = self._now_iso(tz)

            conn.execute(
                """
                UPDATE savings_goals SET
                    name = ?, target_amount = ?, currency = ?, link_mode = ?, linked_account_id = ?,
                    manual_amount = ?, deadline = ?, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    target_amount,
                    currency,
                    link_mode,
                    linked_account_id,
                    manual_amount,
                    deadline,
                    notes,
                    now_str,
                    goal_id,
                ),
            )
            row = conn.execute("SELECT * FROM savings_goals WHERE id = ?", (goal_id,)).fetchone()
            return dict(row)

    def delete_savings_goal(self, goal_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM savings_goals WHERE id = ?", (goal_id,))
            return cur.rowcount > 0

    # -------- Savings Comprehensive Dashboard & Analytics --------

    def get_savings_dashboard(self, tz: datetime.timezone) -> dict:
        fx_cfg = self.get_fx_settings()
        primary = fx_cfg["primary_currency"]
        rates = fx_cfg["fx_rates_to_cny"]
        today = datetime.datetime.now(tz=tz).date()
        cur_month = today.strftime("%Y-%m")
        cur_year = today.strftime("%Y")

        accounts_raw = self.list_savings_accounts()
        acc_map = {a["id"]: a for a in accounts_raw}

        total_net_worth = 0.0
        total_all_balances = 0.0
        annual_interest_total = 0.0
        by_currency_map: dict[str, float] = {}
        by_category_map: dict[str, float] = {}

        enriched_accounts = []
        for a in accounts_raw:
            bal = round(float(a["balance"]), 2)
            cur = a["currency"]
            conv = self._convert_currency(bal, cur, primary, rates)
            total_all_balances = round(total_all_balances + conv, 2)

            rate_pct = float(a.get("interest_rate") or 0.0)
            ann_native = round(bal * rate_pct / 100.0, 2)
            ann_conv = self._convert_currency(ann_native, cur, primary, rates)

            if a.get("include_in_total", 1):
                total_net_worth = round(total_net_worth + conv, 2)
                annual_interest_total = round(annual_interest_total + ann_conv, 2)
                by_currency_map[cur] = round(by_currency_map.get(cur, 0.0) + bal, 2)
                cat = a.get("category") or "其他"
                by_category_map[cat] = round(by_category_map.get(cat, 0.0) + conv, 2)

            days_to_maturity = None
            if a.get("maturity_date"):
                m_date = parse_date_safe(a["maturity_date"], today)
                days_to_maturity = (m_date - today).days

            enriched_accounts.append(
                dict(
                    a,
                    converted_balance=conv,
                    annual_interest_native=ann_native,
                    days_to_maturity=days_to_maturity,
                )
            )

        for ea in enriched_accounts:
            if ea.get("include_in_total", 1) and total_net_worth > 0:
                ea["share_pct"] = round(ea["converted_balance"] * 100.0 / total_net_worth, 1)
            else:
                ea["share_pct"] = 0.0

        by_currency = [
            {
                "currency": c,
                "balance": b,
                "converted": self._convert_currency(b, c, primary, rates),
            }
            for c, b in sorted(
                by_currency_map.items(),
                key=lambda kv: self._convert_currency(kv[1], kv[0], primary, rates),
                reverse=True,
            )
        ]

        by_category = [
            {
                "category": cat,
                "converted": val,
                "pct": round(val * 100.0 / total_net_worth, 1) if total_net_worth > 0 else 0.0,
            }
            for cat, val in sorted(by_category_map.items(), key=lambda kv: kv[1], reverse=True)
            if val > 0
        ]

        # Build last 6 months trend keys
        trend_months = []
        for offset in range(-5, 1):
            m_date = add_months(today.replace(day=1), offset)
            trend_months.append(m_date.strftime("%Y-%m"))
        trend_map = {m: {"month": m, "label": f"{int(m.split('-')[1])}月", "deposit": 0.0, "withdraw": 0.0, "net": 0.0} for m in trend_months}

        month_dep = 0.0
        month_wit = 0.0
        year_dep = 0.0
        year_wit = 0.0

        min_month_prefix = min(trend_months[0], f"{cur_year}-01")
        with self._lock, self._connect() as conn:
            tx_rows = conn.execute(
                """
                SELECT r.tx_type, r.amount, r.delta, r.category, r.tx_date, a.currency
                FROM savings_records r
                JOIN savings_accounts a ON a.id = r.account_id
                WHERE r.tx_date >= ? AND r.tx_type IN ('deposit', 'withdraw', 'adjust')
                """,
                (f"{min_month_prefix}-01",),
            ).fetchall()

        for r in tx_rows:
            t_type = r["tx_type"]
            # Skip opening balance records from monthly "newly saved" flow so setup doesn't spike month 1
            if t_type == "adjust" and r["category"] == "初始建账":
                continue

            ym = str(r["tx_date"])[:7]
            yr = str(r["tx_date"])[:4]
            cur = r["currency"]

            dep_conv = 0.0
            wit_conv = 0.0
            if t_type == "deposit":
                dep_conv = self._convert_currency(float(r["amount"]), cur, primary, rates)
            elif t_type == "withdraw":
                wit_conv = self._convert_currency(float(r["amount"]), cur, primary, rates)
            elif t_type == "adjust":
                d_val = float(r["delta"])
                if d_val > 0:
                    dep_conv = self._convert_currency(d_val, cur, primary, rates)
                elif d_val < 0:
                    wit_conv = self._convert_currency(abs(d_val), cur, primary, rates)

            if ym == cur_month:
                month_dep = round(month_dep + dep_conv, 2)
                month_wit = round(month_wit + wit_conv, 2)
            if yr == cur_year:
                year_dep = round(year_dep + dep_conv, 2)
                year_wit = round(year_wit + wit_conv, 2)
            if ym in trend_map:
                bucket = trend_map[ym]
                bucket["deposit"] = round(bucket["deposit"] + dep_conv, 2)
                bucket["withdraw"] = round(bucket["withdraw"] + wit_conv, 2)
                bucket["net"] = round(bucket["deposit"] - bucket["withdraw"], 2)

        # Enrich Goals
        goals_raw = self.list_savings_goals()
        enriched_goals = []
        for g in goals_raw:
            g_cur = g["currency"]
            l_mode = g.get("link_mode") or "all"
            linked_acc_name = ""

            if l_mode == "all":
                cur_amt = self._convert_currency(total_net_worth, primary, g_cur, rates)
                linked_acc_name = "全部计入总资产账户"
            elif l_mode == "account" and g.get("linked_account_id") in acc_map:
                la = acc_map[g["linked_account_id"]]
                cur_amt = self._convert_currency(float(la["balance"]), la["currency"], g_cur, rates)
                linked_acc_name = la["name"]
            else:
                cur_amt = round(float(g.get("manual_amount") or 0.0), 2)
                linked_acc_name = "手动打卡累计"

            target = max(0.01, float(g["target_amount"]))
            pct = round(cur_amt * 100.0 / target, 1)
            rem = round(max(0.0, target - cur_amt), 2)

            days_left = None
            monthly_needed = None
            daily_needed = None
            if g.get("deadline"):
                dl_date = parse_date_safe(g["deadline"], today)
                days_left = (dl_date - today).days
                if days_left > 0 and rem > 0:
                    daily_needed = round(rem / days_left, 2)
                    months_left = max(1.0, days_left / 30.4375)
                    monthly_needed = round(rem / months_left, 2)

            enriched_goals.append(
                dict(
                    g,
                    current_amount=cur_amt,
                    progress_pct=pct,
                    remaining_amount=rem,
                    is_completed=cur_amt >= target - 1e-6,
                    days_left=days_left,
                    monthly_needed=monthly_needed,
                    daily_needed=daily_needed,
                    linked_account_name=linked_acc_name,
                )
            )

        return {
            "primary_currency": primary,
            "fx_rates_to_cny": rates,
            "total_net_worth": total_net_worth,
            "total_all_balances": total_all_balances,
            "accounts_count": len(enriched_accounts),
            "annual_interest": annual_interest_total,
            "monthly_interest": round(annual_interest_total / 12.0, 2),
            "this_month": {
                "month": cur_month,
                "deposit": month_dep,
                "withdraw": month_wit,
                "net": round(month_dep - month_wit, 2),
            },
            "this_year": {
                "year": cur_year,
                "deposit": year_dep,
                "withdraw": year_wit,
                "net": round(year_dep - year_wit, 2),
            },
            "by_currency": by_currency,
            "by_category": by_category,
            "monthly_trend": [trend_map[m] for m in trend_months],
            "accounts": enriched_accounts,
            "goals": enriched_goals,
        }

    # ---------------- LOGS ----------------

    def add_log(self, kind: str, summary: str, status: str = "ok", tz: Optional[datetime.timezone] = None):
        if tz is None:
            tz = datetime.timezone.utc
        now_str = self._now_iso(tz)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO bot_logs (kind, summary, status, created_at) VALUES (?, ?, ?, ?)",
                (kind, summary[:500], status, now_str),
            )
            # Keep latest 120 logs
            conn.execute(
                "DELETE FROM bot_logs WHERE id NOT IN (SELECT id FROM bot_logs ORDER BY id DESC LIMIT 120)"
            )

    def list_logs(self, limit: int = 25) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_logs ORDER BY id DESC LIMIT ?", (max(1, min(100, limit)),)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- BACKUP & RESTORE (MIGRATION) ----------------

    def export_data(self, tz: datetime.timezone, config_dict: Optional[dict] = None) -> dict:
        with self._lock, self._connect() as conn:
            all_records = [
                dict(r)
                for r in conn.execute("SELECT * FROM savings_records ORDER BY id ASC").fetchall()
            ]
        payload = {
            "app": "tele-memo-hub",
            "version": "2.1",
            "exported_at": self._now_iso(tz),
            "memo_groups": self.list_memo_groups(),
            "memos": self.list_memos(),
            "events": self.list_events(),
            "savings_fx": self.get_fx_settings(),
            "savings_accounts": self.list_savings_accounts(),
            "savings_records": all_records,
            "savings_goals": self.list_savings_goals(),
        }
        if config_dict:
            payload["config"] = config_dict
        return payload

    def import_data(self, payload: dict, tz: datetime.timezone, mode: str = "replace") -> dict:
        if not isinstance(payload, dict) or not any(
            k in payload for k in ("memos", "events", "savings_accounts")
        ):
            raise ValueError("无效的备份文件格式：缺少 memos、events 或 savings_accounts 字段")

        memos = payload.get("memos") or []
        events = payload.get("events") or []
        has_savings_in_payload = (
            "savings_accounts" in payload or "savings_records" in payload or "savings_goals" in payload
        )
        s_accounts = payload.get("savings_accounts") or []
        s_records = payload.get("savings_records") or []
        s_goals = payload.get("savings_goals") or []

        if not isinstance(memos, list) or not isinstance(events, list):
            raise ValueError("备份文件中的 memos 或 events 格式不正确")

        if isinstance(payload.get("savings_fx"), dict):
            fx_in = payload["savings_fx"]
            try:
                self.update_fx_settings(
                    fx_in.get("primary_currency", "CNY"),
                    fx_in.get("fx_rates_to_cny"),
                )
            except Exception:
                pass

        now_str = self._now_iso(tz)
        memo_count = 0
        event_count = 0
        savings_acc_count = 0
        savings_rec_count = 0
        savings_goal_count = 0

        with self._lock, self._connect() as conn:
            if mode == "replace":
                conn.execute("DELETE FROM memos")
                conn.execute("DELETE FROM memo_groups")
                conn.execute("DELETE FROM events")
                if has_savings_in_payload:
                    conn.execute("DELETE FROM savings_records")
                    conn.execute("DELETE FROM savings_goals")
                    conn.execute("DELETE FROM savings_accounts")

            raw_groups = payload.get("memo_groups") or []
            if isinstance(raw_groups, list):
                for idx_g, g in enumerate(raw_groups):
                    if not isinstance(g, dict):
                        continue
                    g_name = self._normalize_group_name(g.get("name", ""))
                    if not g_name:
                        continue
                    g_icon = self._normalize_group_icon(g.get("icon", "📁"))
                    g_order = int(g.get("sort_order") or (idx_g + 1))
                    g_cat = str(g.get("created_at") or now_str)
                    exists_g = conn.execute(
                        "SELECT id FROM memo_groups WHERE name = ? COLLATE NOCASE", (g_name,)
                    ).fetchone()
                    if not exists_g:
                        conn.execute(
                            "INSERT INTO memo_groups (name, icon, sort_order, created_at) VALUES (?, ?, ?, ?)",
                            (g_name, g_icon, g_order, g_cat),
                        )

            for m in memos:
                if not isinstance(m, dict):
                    continue
                uid = str(m.get("uid") or "").strip()
                content = str(m.get("content") or "").strip()
                memo_type = str(m.get("memo_type") or "standard").strip().lower()
                if memo_type not in ("standard", "staged"):
                    memo_type = "standard"
                stages_in = m.get("stages") if isinstance(m.get("stages"), list) else []
                if not uid:
                    continue
                if memo_type == "standard" and not content and not stages_in:
                    continue
                if memo_type == "staged" and not stages_in and not content:
                    continue
                group_name = self._normalize_group_name(m.get("group_name", ""))
                if group_name:
                    self._ensure_memo_group_exists(conn, group_name, now_str)
                fallback_title = (
                    content.splitlines()[0][:32]
                    if content
                    else (str(stages_in[0].get("title") or "").strip()[:32] if stages_in else f"便签 ({uid})")
                )
                title = str(m.get("title") or "").strip() or fallback_title or uid
                tags = str(m.get("tags") or "").strip()
                pinned = 1 if m.get("pinned") else 0
                c_at = str(m.get("created_at") or now_str)
                u_at = str(m.get("updated_at") or now_str)

                existing = conn.execute(
                    "SELECT id FROM memos WHERE uid = ? COLLATE NOCASE", (uid,)
                ).fetchone()
                if existing:
                    target_memo_id = int(existing["id"])
                    conn.execute(
                        """
                        UPDATE memos
                        SET uid = ?, title = ?, content = ?, tags = ?, pinned = ?,
                            memo_type = ?, group_name = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (uid, title, content, tags, pinned, memo_type, group_name, u_at, target_memo_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO memos (uid, title, content, tags, pinned, memo_type, group_name, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uid, title, content, tags, pinned, memo_type, group_name, c_at, u_at),
                    )
                    target_memo_id = int(cur.lastrowid)

                if memo_type == "staged" and stages_in:
                    conn.execute("DELETE FROM memo_stages WHERE memo_id = ?", (target_memo_id,))
                    for s_idx, st in enumerate(stages_in):
                        if not isinstance(st, dict):
                            continue
                        st_title = str(st.get("title") or "").strip()[:120] or f"阶段 {s_idx + 1}"
                        st_content = str(st.get("content") or "").strip()
                        st_tags = str(st.get("tags") or "").strip()
                        st_status = self._normalize_stage_status(st.get("status", "todo"))
                        st_c = str(st.get("created_at") or c_at)
                        st_u = str(st.get("updated_at") or u_at)
                        conn.execute(
                            """
                            INSERT INTO memo_stages (memo_id, sort_order, title, content, tags, status, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (target_memo_id, s_idx, st_title, st_content, st_tags, st_status, st_c, st_u),
                        )
                memo_count += 1

            for e in events:
                if not isinstance(e, dict) or not str(e.get("name") or "").strip():
                    continue
                norm = self._normalize_event_payload(e, tz)
                c_at = str(e.get("created_at") or now_str)
                u_at = str(e.get("updated_at") or now_str)
                last_rem = e.get("last_reminded_at")
                conn.execute(
                    """
                    INSERT INTO events (
                        name, category, event_date, event_cycle_val, event_cycle_unit,
                        remind_mode, remind_val, remind_unit, advance_days, remind_time,
                        cost, currency, url, notes, enabled,
                        next_remind_at, last_reminded_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm["name"],
                        norm["category"],
                        norm["event_date"],
                        norm["event_cycle_val"],
                        norm["event_cycle_unit"],
                        norm["remind_mode"],
                        norm["remind_val"],
                        norm["remind_unit"],
                        norm["advance_days"],
                        norm["remind_time"],
                        norm["cost"],
                        norm["currency"],
                        norm["url"],
                        norm["notes"],
                        norm["enabled"],
                        norm["next_remind_at"],
                        last_rem,
                        c_at,
                        u_at,
                    ),
                )
                event_count += 1

            if has_savings_in_payload:
                acc_id_map: dict[int, int] = {}
                for sa in s_accounts:
                    if not isinstance(sa, dict) or not str(sa.get("name") or "").strip():
                        continue
                    old_id = sa.get("id")
                    cur = conn.execute(
                        """
                        INSERT INTO savings_accounts (
                            name, category, currency, balance, interest_rate,
                            maturity_date, include_in_total, notes, sort_order, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(sa.get("name")).strip(),
                            str(sa.get("category") or "银行定期").strip(),
                            str(sa.get("currency") or "CNY").strip().upper(),
                            round(float(sa.get("balance") or 0.0), 2),
                            round(float(sa.get("interest_rate") or 0.0), 4),
                            str(sa.get("maturity_date") or "").strip(),
                            1 if sa.get("include_in_total", 1) else 0,
                            str(sa.get("notes") or "").strip(),
                            int(sa.get("sort_order") or 0),
                            str(sa.get("created_at") or now_str),
                            str(sa.get("updated_at") or now_str),
                        ),
                    )
                    if old_id is not None:
                        acc_id_map[int(old_id)] = cur.lastrowid
                    savings_acc_count += 1

                for sr in s_records:
                    if not isinstance(sr, dict):
                        continue
                    mapped_acc = acc_id_map.get(int(sr.get("account_id") or -1))
                    if not mapped_acc:
                        continue
                    conn.execute(
                        """
                        INSERT INTO savings_records (
                            account_id, tx_type, amount, delta, balance_after,
                            category, tx_date, notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mapped_acc,
                            str(sr.get("tx_type") or "deposit").strip(),
                            round(float(sr.get("amount") or 0.0), 2),
                            round(float(sr.get("delta") or 0.0), 2),
                            round(float(sr.get("balance_after") or 0.0), 2),
                            str(sr.get("category") or "工资结余").strip(),
                            str(sr.get("tx_date") or now_str[:10]).strip(),
                            str(sr.get("notes") or "").strip(),
                            str(sr.get("created_at") or now_str),
                        ),
                    )
                    savings_rec_count += 1

                for sg in s_goals:
                    if not isinstance(sg, dict) or not str(sg.get("name") or "").strip():
                        continue
                    old_linked = sg.get("linked_account_id")
                    new_linked = acc_id_map.get(int(old_linked)) if old_linked else None
                    conn.execute(
                        """
                        INSERT INTO savings_goals (
                            name, target_amount, currency, link_mode, linked_account_id,
                            manual_amount, deadline, notes, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(sg.get("name")).strip(),
                            round(float(sg.get("target_amount") or 0.0), 2),
                            str(sg.get("currency") or "CNY").strip().upper(),
                            str(sg.get("link_mode") or "all").strip(),
                            new_linked,
                            round(float(sg.get("manual_amount") or 0.0), 2),
                            str(sg.get("deadline") or "").strip(),
                            str(sg.get("notes") or "").strip(),
                            str(sg.get("created_at") or now_str),
                            str(sg.get("updated_at") or now_str),
                        ),
                    )
                    savings_goal_count += 1

        return {
            "memos_imported": memo_count,
            "events_imported": event_count,
            "savings_accounts_imported": savings_acc_count,
            "savings_records_imported": savings_rec_count,
            "savings_goals_imported": savings_goal_count,
            "mode": mode,
        }


db = Database()
