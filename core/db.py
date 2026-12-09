import calendar
import datetime
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from core.config import DATA_DIR, DB_PATH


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
                """
            )

    @staticmethod
    def _now_iso(tz: datetime.timezone) -> str:
        return datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")

    # ---------------- MEMOS ----------------

    def list_memos(self, search: str = "") -> list[dict]:
        q = (search or "").strip()
        with self._lock, self._connect() as conn:
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT * FROM memos
                    WHERE uid LIKE ? OR title LIKE ? OR content LIKE ? OR tags LIKE ?
                    ORDER BY pinned DESC, updated_at DESC, id DESC
                    """,
                    (like, like, like, like),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memos ORDER BY pinned DESC, updated_at DESC, id DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def get_memo_by_id(self, memo_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            return dict(row) if row else None

    def get_memo_by_uid(self, uid: str) -> Optional[dict]:
        clean_uid = (uid or "").strip()
        if not clean_uid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memos WHERE uid = ? COLLATE NOCASE", (clean_uid,)).fetchone()
            return dict(row) if row else None

    def search_memos_fuzzy(self, keyword: str, limit: int = 6) -> list[dict]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        like = f"%{kw}%"
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, uid, title, tags, updated_at FROM memos
                WHERE uid LIKE ? OR title LIKE ? OR tags LIKE ?
                ORDER BY pinned DESC, updated_at DESC
                LIMIT ?
                """,
                (like, like, like, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_memo(self, data: dict, tz: datetime.timezone) -> dict:
        uid = str(data.get("uid") or "").strip()
        if not uid:
            raise ValueError("便签唯一 UID 不能为空")
        if any(ch.isspace() for ch in uid):
            raise ValueError("UID 中请勿包含空格（可使用字母、数字、中文、横线或下划线）")

        content = str(data.get("content") or "").strip()
        if not content:
            raise ValueError("便签内容不能为空")

        title = str(data.get("title") or "").strip()
        if not title:
            first_line = content.splitlines()[0].strip()
            title = first_line[:32] + ("…" if len(first_line) > 32 else "")

        tags = str(data.get("tags") or "").strip()
        pinned = 1 if data.get("pinned") else 0
        now_str = self._now_iso(tz)

        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT id FROM memos WHERE uid = ? COLLATE NOCASE", (uid,)).fetchone()
            if existing:
                raise ValueError(f"UID '{uid}' 已存在，请更换其他唯一 UID")
            cur = conn.execute(
                """
                INSERT INTO memos (uid, title, content, tags, pinned, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, title, content, tags, pinned, now_str, now_str),
            )
            memo_id = cur.lastrowid
            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            return dict(row)

    def update_memo(self, memo_id: int, data: dict, tz: datetime.timezone) -> dict:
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

            content = str(data.get("content", old["content"])).strip()
            if not content:
                raise ValueError("便签内容不能为空")

            title = str(data.get("title", old["title"])).strip()
            if not title:
                first_line = content.splitlines()[0].strip()
                title = first_line[:32] + ("…" if len(first_line) > 32 else "")

            tags = str(data.get("tags", old["tags"])).strip()
            pinned = 1 if data.get("pinned", old["pinned"]) else 0
            now_str = self._now_iso(tz)

            conn.execute(
                """
                UPDATE memos
                SET uid = ?, title = ?, content = ?, tags = ?, pinned = ?, updated_at = ?
                WHERE id = ?
                """,
                (uid, title, content, tags, pinned, now_str, memo_id),
            )
            row = conn.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            return dict(row)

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
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM memos WHERE id = ?", (memo_id,))
            return cur.rowcount > 0

    # ---------------- EVENTS ----------------

    def list_events(self, search: str = "") -> list[dict]:
        q = (search or "").strip()
        with self._lock, self._connect() as conn:
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE name LIKE ? OR url LIKE ? OR notes LIKE ? OR cost LIKE ?
                    ORDER BY enabled DESC,
                             CASE WHEN next_remind_at IS NULL THEN 1 ELSE 0 END ASC,
                             next_remind_at ASC,
                             event_date ASC,
                             id DESC
                    """,
                    (like, like, like, like),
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
        enabled = 1 if data.get("enabled", base.get("enabled", 1)) else 0

        payload = {
            "name": name,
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
                    name, event_date, event_cycle_val, event_cycle_unit,
                    remind_mode, remind_val, remind_unit, advance_days, remind_time,
                    cost, currency, url, notes, enabled,
                    next_remind_at, last_reminded_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    payload["name"],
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
                    name = ?, event_date = ?, event_cycle_val = ?, event_cycle_unit = ?,
                    remind_mode = ?, remind_val = ?, remind_unit = ?, advance_days = ?, remind_time = ?,
                    cost = ?, currency = ?, url = ?, notes = ?, enabled = ?,
                    next_remind_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload["name"],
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
        payload = {
            "app": "tele-memo-hub",
            "version": "1.0",
            "exported_at": self._now_iso(tz),
            "memos": self.list_memos(),
            "events": self.list_events(),
        }
        if config_dict:
            payload["config"] = config_dict
        return payload

    def import_data(self, payload: dict, tz: datetime.timezone, mode: str = "replace") -> dict:
        if not isinstance(payload, dict) or ("memos" not in payload and "events" not in payload):
            raise ValueError("无效的备份文件格式：缺少 memos 或 events 字段")

        memos = payload.get("memos") or []
        events = payload.get("events") or []
        if not isinstance(memos, list) or not isinstance(events, list):
            raise ValueError("备份文件中的 memos 或 events 格式不正确")

        now_str = self._now_iso(tz)
        memo_count = 0
        event_count = 0

        with self._lock, self._connect() as conn:
            if mode == "replace":
                conn.execute("DELETE FROM memos")
                conn.execute("DELETE FROM events")

            for m in memos:
                if not isinstance(m, dict):
                    continue
                uid = str(m.get("uid") or "").strip()
                content = str(m.get("content") or "").strip()
                if not uid or not content:
                    continue
                title = str(m.get("title") or "").strip() or content.splitlines()[0][:32]
                tags = str(m.get("tags") or "").strip()
                pinned = 1 if m.get("pinned") else 0
                c_at = str(m.get("created_at") or now_str)
                u_at = str(m.get("updated_at") or now_str)

                existing = conn.execute(
                    "SELECT id FROM memos WHERE uid = ? COLLATE NOCASE", (uid,)
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE memos SET uid = ?, title = ?, content = ?, tags = ?, pinned = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (uid, title, content, tags, pinned, u_at, existing["id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO memos (uid, title, content, tags, pinned, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uid, title, content, tags, pinned, c_at, u_at),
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
                        name, event_date, event_cycle_val, event_cycle_unit,
                        remind_mode, remind_val, remind_unit, advance_days, remind_time,
                        cost, currency, url, notes, enabled,
                        next_remind_at, last_reminded_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm["name"],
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

        return {"memos_imported": memo_count, "events_imported": event_count, "mode": mode}


db = Database()
