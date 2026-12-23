#!/usr/bin/env python3
"""
NodeSeek 专属双向传话机器人 (Bi-directional PM Relay Bot)
零第三方依赖 (Pure Python 3.8+ Standard Library + SQLite)
内存占用 < 20MB，专为 512MB 轻量 VPS 与多机器人隔离环境设计

核心特性:
1. 算术按钮人机验证（拦截全网扫号广告机器人，真人点一下永久放行，可随时开关）
2. 突破 Telegram「禁止转发引用」隐私限制（基于 SQLite 消息映射，100% 可靠回信）
3. 支持全媒体双向传话（文字、截图/图片、文件、贴纸、语音、视频、位置等）
4. 支持 NodeSeek 专属来源追踪链接（如 https://t.me/你的bot?start=nodeseek）
5. 支持引用回复 +「连聊锁定模式」（连续发多句话/多张图无需逐条引用）
6. 支持一键拉黑/解封、自定义欢迎语、离线勿扰自动回复、关键词自动答复、聊天窗一键备份/恢复
"""

import datetime
import html
import json
import os
import random
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent


def load_env_file(env_path: Path) -> dict:
    vals = {}
    if env_path.exists():
        try:
            for raw in env_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                    v = v[1:-1]
                vals[k] = v
        except Exception:
            pass
    return vals


class RelayConfig:
    def __init__(self):
        env_file = Path(os.environ.get("BOT_ENV_FILE", str(BASE_DIR / ".env")))
        file_vals = load_env_file(env_file)

        def pick(*keys, default=""):
            for k in keys:
                if os.environ.get(k):
                    return os.environ[k].strip()
                if file_vals.get(k):
                    return file_vals[k].strip()
            return default

        self.token = pick("RELAY_BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
        self.owner_id = pick("OWNER_CHAT_ID", "TELEGRAM_CHAT_ID")
        self.proxy = pick("TELEGRAM_PROXY")
        tz_raw = pick("TZ_OFFSET", default="8")
        try:
            self.tz_hours = float(tz_raw) if tz_raw.lower() != "auto" else 8.0
        except ValueError:
            self.tz_hours = 8.0
        self.tz = datetime.timezone(datetime.timedelta(hours=self.tz_hours))

        data_dir_raw = os.environ.get("BOT_DATA_DIR", "").strip()
        self.data_dir = Path(data_dir_raw) if data_dir_raw else (BASE_DIR / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "relay.db"


class RelayDB:
    DEFAULT_WELCOME = (
        "👋 你好！这里是主人的 <b>NodeSeek 私聊传话机器人</b>。\n"
        "收出鸡、拼车、技术交流请直接在此发送消息（支持文字、图片截图、文件等），我会第一时间转达给主人！"
    )

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS visitors (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    verified INTEGER NOT NULL DEFAULT 0,
                    banned INTEGER NOT NULL DEFAULT 0,
                    verify_answer INTEGER NOT NULL DEFAULT 0,
                    msg_count INTEGER NOT NULL DEFAULT 0,
                    last_dnd_ts INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS msg_map (
                    owner_msg_id INTEGER PRIMARY KEY,
                    visitor_id INTEGER NOT NULL,
                    visitor_msg_id INTEGER NOT NULL DEFAULT 0,
                    created_ts INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_msg_map_ts ON msg_map(created_ts);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS keywords (
                    keyword TEXT PRIMARY KEY COLLATE NOCASE,
                    reply_text TEXT NOT NULL
                );
                """
            )
            # Seed defaults
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('welcome_text', ?)",
                (self.DEFAULT_WELCOME,),
            )
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('verify_enabled', '1')")
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('dnd_reply', '')")
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('active_chat_uid', '')")

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def upsert_visitor(
        self, user_id: int, username: str, full_name: str, now_str: str, source: str = ""
    ) -> dict:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM visitors WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO visitors (
                        user_id, username, full_name, source, verified, banned,
                        verify_answer, msg_count, last_dnd_ts, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?)
                    """,
                    (user_id, username, full_name, source, now_str, now_str),
                )
            else:
                new_src = row["source"] or source
                conn.execute(
                    """
                    UPDATE visitors
                    SET username = ?, full_name = ?, source = ?, last_seen = ?
                    WHERE user_id = ?
                    """,
                    (username, full_name, new_src, now_str, user_id),
                )
            return dict(conn.execute("SELECT * FROM visitors WHERE user_id = ?", (user_id,)).fetchone())

    def get_visitor(self, user_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM visitors WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def set_verify_challenge(self, user_id: int, answer: int):
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE visitors SET verify_answer = ? WHERE user_id = ?", (int(answer), user_id))

    def mark_verified(self, user_id: int):
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE visitors SET verified = 1, verify_answer = 0 WHERE user_id = ?", (user_id,))

    def increment_msg_count(self, user_id: int, now_str: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE visitors SET msg_count = msg_count + 1, last_seen = ? WHERE user_id = ?",
                (now_str, user_id),
            )
            row = conn.execute("SELECT msg_count FROM visitors WHERE user_id = ?", (user_id,)).fetchone()
            return int(row["msg_count"]) if row else 1

    def update_dnd_ts(self, user_id: int, ts: int):
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE visitors SET last_dnd_ts = ? WHERE user_id = ?", (ts, user_id))

    def set_ban(self, user_id: int, banned: bool, now_str: str):
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT user_id FROM visitors WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO visitors (
                        user_id, username, full_name, source, verified, banned,
                        verify_answer, msg_count, last_dnd_ts, first_seen, last_seen
                    ) VALUES (?, '', '未知访客', '', 0, ?, 0, 0, 0, ?, ?)
                    """,
                    (user_id, 1 if banned else 0, now_str, now_str),
                )
            else:
                conn.execute(
                    "UPDATE visitors SET banned = ? WHERE user_id = ?", (1 if banned else 0, user_id)
                )

    def list_banned(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM visitors WHERE banned = 1 ORDER BY last_seen DESC").fetchall()
            return [dict(r) for r in rows]

    def save_msg_map(self, owner_msg_id: int, visitor_id: int, visitor_msg_id: int = 0):
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO msg_map (owner_msg_id, visitor_id, visitor_msg_id, created_ts) "
                "VALUES (?, ?, ?, ?)",
                (int(owner_msg_id), int(visitor_id), int(visitor_msg_id or 0), now_ts),
            )
            # Keep map compact (< 5000 rows) for 5GB disk hygiene
            if random.randint(1, 50) == 1:
                conn.execute(
                    "DELETE FROM msg_map WHERE owner_msg_id NOT IN "
                    "(SELECT owner_msg_id FROM msg_map ORDER BY created_ts DESC LIMIT 5000)"
                )

    def lookup_msg_map(self, owner_msg_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM msg_map WHERE owner_msg_id = ?", (int(owner_msg_id),)
            ).fetchone()
            return dict(row) if row else None

    # -------- Keyword Auto-Replies --------

    def add_keyword(self, kw: str, reply_text: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO keywords (keyword, reply_text) VALUES (?, ?) "
                "ON CONFLICT(keyword) DO UPDATE SET reply_text = excluded.reply_text",
                (kw.strip(), reply_text.strip()),
            )

    def del_keyword(self, kw: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM keywords WHERE keyword = ? COLLATE NOCASE", (kw.strip(),))
            return cur.rowcount > 0

    def list_keywords(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM keywords ORDER BY keyword ASC").fetchall()]

    def match_keyword(self, text: str) -> Optional[str]:
        if not text:
            return None
        lower_t = text.lower()
        for item in self.list_keywords():
            if item["keyword"].lower() in lower_t:
                return item["reply_text"]
        return None

    # -------- Stats & Backup --------

    def get_stats(self) -> dict:
        with self._lock, self._connect() as conn:
            total_v = conn.execute("SELECT COUNT(*) AS c FROM visitors").fetchone()["c"]
            verified_v = conn.execute("SELECT COUNT(*) AS c FROM visitors WHERE verified = 1").fetchone()["c"]
            banned_v = conn.execute("SELECT COUNT(*) AS c FROM visitors WHERE banned = 1").fetchone()["c"]
            total_msgs = conn.execute("SELECT COALESCE(SUM(msg_count), 0) AS s FROM visitors").fetchone()["s"]
            return {
                "total_visitors": total_v,
                "verified_visitors": verified_v,
                "unverified_blocked": max(0, total_v - verified_v),
                "banned_visitors": banned_v,
                "total_relayed_messages": total_msgs,
            }

    def export_backup(self, now_str: str) -> dict:
        with self._lock, self._connect() as conn:
            settings = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings").fetchall()}
            visitors = [dict(r) for r in conn.execute("SELECT * FROM visitors").fetchall()]
            keywords = [dict(r) for r in conn.execute("SELECT * FROM keywords").fetchall()]
            recent_map = [
                dict(r)
                for r in conn.execute("SELECT * FROM msg_map ORDER BY created_ts DESC LIMIT 1000").fetchall()
            ]
        return {
            "app": "nodeseek-relay-bot",
            "version": "1.0",
            "exported_at": now_str,
            "settings": settings,
            "visitors": visitors,
            "keywords": keywords,
            "msg_map": recent_map,
        }

    def import_backup(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("app") != "nodeseek-relay-bot":
            raise ValueError("不是有效的 nodeseek-relay-bot 备份文件")
        with self._lock, self._connect() as conn:
            for k, v in (payload.get("settings") or {}).items():
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(k), str(v)),
                )
            conn.execute("DELETE FROM visitors")
            for vis in payload.get("visitors") or []:
                conn.execute(
                    """
                    INSERT INTO visitors (
                        user_id, username, full_name, source, verified, banned,
                        verify_answer, msg_count, last_dnd_ts, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(vis["user_id"]),
                        vis.get("username", ""),
                        vis.get("full_name", ""),
                        vis.get("source", ""),
                        int(vis.get("verified", 0)),
                        int(vis.get("banned", 0)),
                        0,
                        int(vis.get("msg_count", 0)),
                        int(vis.get("last_dnd_ts", 0)),
                        vis.get("first_seen", ""),
                        vis.get("last_seen", ""),
                    ),
                )
            conn.execute("DELETE FROM keywords")
            for kw in payload.get("keywords") or []:
                conn.execute(
                    "INSERT INTO keywords (keyword, reply_text) VALUES (?, ?)",
                    (kw["keyword"], kw["reply_text"]),
                )
            conn.execute("DELETE FROM msg_map")
            for m in payload.get("msg_map") or []:
                conn.execute(
                    "INSERT INTO msg_map (owner_msg_id, visitor_id, visitor_msg_id, created_ts) VALUES (?, ?, ?, ?)",
                    (int(m["owner_msg_id"]), int(m["visitor_id"]), int(m.get("visitor_msg_id", 0)), int(m["created_ts"])),
                )
        return {
            "visitors": len(payload.get("visitors") or []),
            "keywords": len(payload.get("keywords") or []),
        }


class NodeSeekRelayBot:
    def __init__(self, cfg: RelayConfig, db: RelayDB):
        self.cfg = cfg
        self.db = db
        self._stop = threading.Event()
        self._offset = 0
        self._bot_username = ""
        # Simple in-memory anti-flood: user_id -> list of timestamps
        self._rate_window: dict[int, list[float]] = {}

    def _now_str(self) -> str:
        return datetime.datetime.now(tz=self.cfg.tz).strftime("%Y-%m-%d %H:%M:%S")

    def _opener(self):
        if self.cfg.proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": self.cfg.proxy, "https": self.cfg.proxy})
            )
        return urllib.request.build_opener()

    def api(self, method: str, payload: Optional[dict] = None, timeout: int = 25) -> dict:
        url = f"https://api.telegram.org/bot{self.cfg.token}/{method}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with self._opener().open(req, timeout=timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if not res.get("ok"):
                    raise RuntimeError(res.get("description", "Telegram API error"))
                return res
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = json.loads(e.read().decode("utf-8")).get("description", "")
            except Exception:
                pass
            raise RuntimeError(body or str(e)) from e

    def send_html(self, chat_id, text: str, reply_markup: Optional[dict] = None, reply_to: Optional[int] = None) -> dict:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to:
            payload["reply_to_message_id"] = reply_to
        return self.api("sendMessage", payload, timeout=20)

    def send_document(self, chat_id, filename: str, raw_bytes: bytes, caption: str = "") -> dict:
        boundary = f"----RelayBoundary{uuid.uuid4().hex}"
        parts = []

        def field(k, v):
            parts.append(f"--{boundary}\r\n".encode())
            parts.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())

        field("chat_id", str(chat_id))
        if caption:
            field("caption", caption)
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode())
        parts.append(b"Content-Type: application/json\r\n\r\n")
        parts.append(raw_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.cfg.token}/sendDocument",
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with self._opener().open(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def download_file(self, file_id: str) -> bytes:
        res = self.api("getFile", {"file_id": file_id}, timeout=20)
        fpath = res["result"]["file_path"]
        with self._opener().open(f"https://api.telegram.org/file/bot{self.cfg.token}/{fpath}", timeout=30) as r:
            return r.read()

    def react_ok(self, chat_id, message_id: int):
        try:
            self.api(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": "👌"}],
                },
                timeout=8,
            )
        except Exception:
            pass

    def _is_owner(self, user_id: int, chat_id: int) -> bool:
        owners = {x.strip() for x in self.cfg.owner_id.split(",") if x.strip()}
        return str(user_id) in owners or str(chat_id) in owners

    def _primary_owner_chat(self) -> str:
        return self.cfg.owner_id.split(",")[0].strip()

    def _check_flood(self, user_id: int) -> bool:
        """Return True if allowed, False if flooding (> 12 msgs in 20s)."""
        now = time.time()
        arr = [t for t in self._rate_window.get(user_id, []) if now - t < 20.0]
        if len(arr) >= 12:
            self._rate_window[user_id] = arr
            return False
        arr.append(now)
        self._rate_window[user_id] = arr
        return True

    @staticmethod
    def _extract_user_meta(user_obj: dict) -> tuple[str, str]:
        uname = (user_obj.get("username") or "").strip()
        first = (user_obj.get("first_name") or "").strip()
        last = (user_obj.get("last_name") or "").strip()
        full = f"{first} {last}".strip() or uname or "神秘访客"
        return uname, full

    def _send_verification_prompt(self, chat_id: int, user_id: int):
        a = random.randint(3, 16)
        b = random.randint(2, 9)
        ans = a + b
        self.db.set_verify_challenge(user_id, ans)

        choices = {ans}
        while len(choices) < 4:
            cand = ans + random.choice([-4, -3, -2, -1, 1, 2, 3, 4, 5])
            if cand > 0:
                choices.add(cand)
        shuffled = list(choices)
        random.shuffle(shuffled)

        welcome = self.db.get_setting("welcome_text", RelayDB.DEFAULT_WELCOME)
        text = (
            f"{welcome}\n"
            "━━━━━━━━━━━━━━\n"
            f"🛡 <b>防垃圾消息人机验证</b>（仅首次需验证）：\n"
            f"请点击下方正确答案：<b>{a} + {b} = ?</b>"
        )
        kb = {
            "inline_keyboard": [
                [{"text": f"🔢 {c}", "callback_data": f"vfy:{c}"} for c in shuffled]
            ]
        }
        self.send_html(chat_id, text, reply_markup=kb)

    def _visitor_header(self, vis: dict) -> tuple[str, dict]:
        uid = vis["user_id"]
        name_esc = html.escape(vis["full_name"] or "访客")
        uname_part = f" (@{html.escape(vis['username'])})" if vis.get("username") else ""
        src_part = f" ｜ 🏷 #{html.escape(vis['source'])}" if vis.get("source") else ""
        header = (
            f"📨 <b><a href=\"tg://user?id={uid}\">{name_esc}</a></b>{uname_part}\n"
            f"🆔 <code>{uid}</code>{src_part}"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": f"💬 连聊 {vis['full_name'][:8]}", "callback_data": f"lock:{uid}"},
                    {"text": "🚫 拉黑", "callback_data": f"ban:{uid}"},
                ]
            ]
        }
        return header, kb

    # ---------------- VISITOR HANDLER ----------------

    def handle_visitor_message(self, msg: dict, is_edit: bool = False):
        chat_id = msg["chat"]["id"]
        user = msg.get("from") or {}
        uid = int(user.get("id") or chat_id)
        uname, full_name = self._extract_user_meta(user)
        now_str = self._now_str()

        text = (msg.get("text") or "").strip()
        source_tag = ""
        if text.lower().startswith("/start"):
            parts = text.split(None, 1)
            if len(parts) > 1:
                source_tag = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]", "", parts[1])[:24]
            else:
                source_tag = "direct"

        vis = self.db.upsert_visitor(uid, uname, full_name, now_str, source=source_tag)

        # Silently drop banned users
        if vis["banned"]:
            return

        if not self._check_flood(uid):
            return

        verify_on = self.db.get_setting("verify_enabled", "1") == "1"

        if text.lower().startswith("/start"):
            if verify_on and not vis["verified"]:
                self._send_verification_prompt(chat_id, uid)
            else:
                welcome = self.db.get_setting("welcome_text", RelayDB.DEFAULT_WELCOME)
                self.send_html(chat_id, welcome)
            return

        if verify_on and not vis["verified"]:
            self._send_verification_prompt(chat_id, uid)
            return

        # Deliver message to Owner!
        owner_chat = self._primary_owner_chat()
        header, kb = self._visitor_header(vis)
        v_msg_id = msg["message_id"]

        if is_edit:
            edit_body = html.escape(text or msg.get("caption") or "[非文本媒体修改]")
            sent = self.send_html(
                owner_chat,
                f"{header}\n✏️ <i>修改了消息：</i>\n━━━━━━━━━━━━━━\n{edit_body}",
                reply_markup=kb,
            )
            self.db.save_msg_map(sent["result"]["message_id"], uid, v_msg_id)
            return

        if "text" in msg:
            full_card = f"{header}\n━━━━━━━━━━━━━━\n{html.escape(msg['text'])}"
            sent = self.send_html(owner_chat, full_card, reply_markup=kb)
            self.db.save_msg_map(sent["result"]["message_id"], uid, v_msg_id)
        else:
            # Media message (photo, document, sticker, voice, video, etc.)
            badge_sent = self.send_html(owner_chat, f"{header} 发来媒体消息 👇", reply_markup=kb)
            self.db.save_msg_map(badge_sent["result"]["message_id"], uid, v_msg_id)
            copied = self.api(
                "copyMessage",
                {
                    "chat_id": owner_chat,
                    "from_chat_id": chat_id,
                    "message_id": v_msg_id,
                },
            )
            self.db.save_msg_map(copied["result"]["message_id"], uid, v_msg_id)

        count = self.db.increment_msg_count(uid, now_str)

        # First-time polite receipt (only once so ongoing chat stays clean!)
        if count == 1:
            self.send_html(chat_id, "✅ 你的消息已成功转达给主人，主人回复后会直接在此对话显示。")

        # Keyword auto-reply check
        kw_reply = self.db.match_keyword(text or msg.get("caption") or "")
        if kw_reply:
            self.send_html(chat_id, f"🤖 <i>自动答复：</i>\n{html.escape(kw_reply)}")

        # DND / Offline auto-reply check (throttled to once per 30 minutes per visitor)
        dnd_text = self.db.get_setting("dnd_reply", "").strip()
        if dnd_text:
            now_ts = int(time.time())
            if now_ts - int(vis.get("last_dnd_ts") or 0) > 1800:
                self.db.update_dnd_ts(uid, now_ts)
                self.send_html(chat_id, f"🌙 <i>主人状态提醒：</i>\n{html.escape(dnd_text)}")

    # ---------------- OWNER HANDLER ----------------

    def _resolve_target_visitor_from_reply(self, reply_msg: dict) -> tuple[Optional[int], int]:
        r_mid = reply_msg.get("message_id")
        if r_mid:
            mapped = self.db.lookup_msg_map(r_mid)
            if mapped:
                return int(mapped["visitor_id"]), int(mapped.get("visitor_msg_id") or 0)

        # Fallback: parse 🆔 <uid> from text if old message
        txt = reply_msg.get("text") or reply_msg.get("caption") or ""
        m = re.search(r"🆔\s*(\d{5,15})", txt)
        if m:
            return int(m.group(1)), 0
        return None, 0

    def handle_owner_message(self, msg: dict):
        chat_id = msg["chat"]["id"]
        now_str = self._now_str()

        # 1. Check backup .json restore upload
        doc = msg.get("document")
        if doc:
            cap = (msg.get("caption") or "").strip().lower()
            fname = (doc.get("file_name") or "").lower()
            if cap in ("/restore", "restore", "恢复") or (
                fname.startswith("nodeseek-relay-backup") and fname.endswith(".json")
            ):
                try:
                    raw = self.download_file(doc["file_id"])
                    stats = self.db.import_backup(json.loads(raw.decode("utf-8")))
                    self.send_html(
                        chat_id,
                        f"✅ <b>传话机器人数据恢复成功！</b>\n"
                        f"👥 访客记录：{stats['visitors']} 人 ｜ 🔑 关键词：{stats['keywords']} 条",
                    )
                except Exception as e:
                    self.send_html(chat_id, f"❌ 恢复失败：{html.escape(str(e))}")
                return

        text = (msg.get("text") or "").strip()
        lower = text.lower()
        reply_msg = msg.get("reply_to_message")

        # 2. Admin Commands
        if lower in ("/start", "/help"):
            ns_link = (
                f"<code>https://t.me/{self._bot_username}?start=nodeseek</code>"
                if self._bot_username
                else "<code>https://t.me/你的机器人用户名?start=nodeseek</code>"
            )
            help_txt = (
                "📡 <b>NodeSeek 双向传话机器人 · 主人控制台</b>\n"
                "━━━━━━━━━━━━━━\n"
                f"🔗 <b>挂在 NodeSeek 简介的推荐链接</b>：\n{ns_link}\n"
                "<i>（通过此链接点进来的访客会自动打上 #nodeseek 来源标签！）</i>\n\n"
                "💬 <b>如何回复访客？</b>\n"
                "• 直接<b>长按/右键引用（Reply）</b>任意访客消息发文字、图片、收款码或文件即可回信（收到 👌 表情代表送达）。\n"
                "• 点击访客卡片下的「💬 连聊」按钮可开启免引用连续发消息，发 /unlock 结束连聊。\n\n"
                "⚙️ <b>主人管理指令</b>：\n"
                "• /stats — 查看接待访客与拦截统计\n"
                "• <code>/welcome 新欢迎词</code> — 修改访客点开看到的欢迎语\n"
                "• <code>/dnd 离线自动回复内容</code> — 开启勿扰留言（发 <code>/dnd off</code> 关闭）\n"
                "• <code>/verify on</code> 或 <code>off</code> — 开关首次算术人机验证\n"
                "• 引用消息发 /ban（或 <code>/ban 用户ID</code>）— 拉黑骚扰者\n"
                "• <code>/unban 用户ID</code> ｜ /blocklist — 解封或查看黑名单\n"
                "• <code>/kwadd 关键词 自动回复</code> ｜ <code>/kwdel 关键词</code> ｜ /kwlist\n"
                "• /backup — 导出配置与访客备份（发回文件附言 <code>/restore</code> 一键迁移）"
            )
            self.send_html(chat_id, help_txt)
            return

        if lower == "/stats":
            st = self.db.get_stats()
            v_on = "🟢 已开启" if self.db.get_setting("verify_enabled", "1") == "1" else "⚪ 已关闭"
            dnd = self.db.get_setting("dnd_reply", "").strip()
            active_uid = self.db.get_setting("active_chat_uid", "").strip()
            self.send_html(
                chat_id,
                "📊 <b>传话机器人运行统计</b>\n"
                "━━━━━━━━━━━━━━\n"
                f"👥 累计通过验证访客：<b>{st['verified_visitors']}</b> 人\n"
                f"🛡 拦截未验证扫号Bot：<b>{st['unverified_blocked']}</b> 个\n"
                f"🚫 黑名单封禁人数：<b>{st['banned_visitors']}</b> 人\n"
                f"✉️ 累计转发访客消息：<b>{st['total_relayed_messages']}</b> 条\n"
                f"🔐 首次人机验证：{v_on}\n"
                f"🌙 勿扰自动回复：{'🟢 ' + html.escape(dnd) if dnd else '⚪ 未开启'}\n"
                f"💬 当前连聊锁定：{f'<code>{active_uid}</code> (/unlock 解锁)' if active_uid else '无（使用引用回复）'}",
            )
            return

        if lower == "/unlock":
            self.db.set_setting("active_chat_uid", "")
            self.send_html(chat_id, "🔓 已解除连聊锁定，恢复为标准的「引用消息回复」模式。")
            return

        if lower.startswith("/welcome"):
            arg = text[8:].strip()
            if not arg:
                cur = self.db.get_setting("welcome_text", RelayDB.DEFAULT_WELCOME)
                self.send_html(
                    chat_id,
                    f"📝 <b>当前欢迎语：</b>\n{cur}\n\n💡 修改用法：<code>/welcome 你好，出鸡请直接带价留言~</code>",
                )
                return
            self.db.set_setting("welcome_text", html.escape(arg))
            self.send_html(chat_id, f"✅ 欢迎语已更新为：\n{html.escape(arg)}")
            return

        if lower.startswith("/dnd"):
            arg = text[4:].strip()
            if not arg:
                cur = self.db.get_setting("dnd_reply", "")
                self.send_html(
                    chat_id,
                    f"🌙 当前勿扰自动回复：{html.escape(cur) if cur else '未开启'}\n"
                    "💡 开启用法：<code>/dnd 休息中，看到后第一时间回复~</code>\n"
                    "💡 关闭用法：<code>/dnd off</code>",
                )
                return
            if arg.lower() in ("off", "0", "关闭", "clear"):
                self.db.set_setting("dnd_reply", "")
                self.send_html(chat_id, "☀️ 已关闭勿扰自动回复。")
            else:
                self.db.set_setting("dnd_reply", arg)
                self.send_html(chat_id, f"🌙 已开启勿扰自动回复：\n{html.escape(arg)}")
            return

        if lower.startswith("/verify"):
            arg = text[7:].strip().lower()
            if arg in ("on", "1", "开启"):
                self.db.set_setting("verify_enabled", "1")
                self.send_html(chat_id, "🛡 已开启首次访客算术人机验证。")
            elif arg in ("off", "0", "关闭"):
                self.db.set_setting("verify_enabled", "0")
                self.send_html(chat_id, "⚪ 已关闭首次人机验证（所有访客可直接发消息）。")
            else:
                cur = "已开启" if self.db.get_setting("verify_enabled", "1") == "1" else "已关闭"
                self.send_html(chat_id, f"当前人机验证状态：<b>{cur}</b>\n用法：<code>/verify on</code> 或 <code>/verify off</code>")
            return

        if lower.startswith("/ban"):
            arg = text[4:].strip()
            target_uid = None
            if arg.isdigit():
                target_uid = int(arg)
            elif reply_msg:
                target_uid, _ = self._resolve_target_visitor_from_reply(reply_msg)
            if not target_uid:
                self.send_html(chat_id, "用法：引用某位访客的消息发送 <code>/ban</code>，或发送 <code>/ban 访客数字ID</code>")
                return
            self.db.set_ban(target_uid, True, now_str)
            if self.db.get_setting("active_chat_uid") == str(target_uid):
                self.db.set_setting("active_chat_uid", "")
            self.send_html(chat_id, f"🚫 已拉黑访客 <code>{target_uid}</code>，其后续消息将被静默拦截。")
            return

        if lower.startswith("/unban"):
            arg = text[6:].strip()
            target_uid = int(arg) if arg.isdigit() else None
            if not target_uid and reply_msg:
                target_uid, _ = self._resolve_target_visitor_from_reply(reply_msg)
            if not target_uid:
                self.send_html(chat_id, "用法：<code>/unban 访客数字ID</code>")
                return
            self.db.set_ban(target_uid, False, now_str)
            self.send_html(chat_id, f"✅ 已解除 <code>{target_uid}</code> 的拉黑状态。")
            return

        if lower == "/blocklist":
            banned = self.db.list_banned()
            if not banned:
                self.send_html(chat_id, "✅ 当前黑名单为空。")
                return
            lines = [f"🚫 <b>黑名单列表（共 {len(banned)} 人）</b>："]
            for b in banned[:30]:
                lines.append(
                    f"• <code>{b['user_id']}</code> — {html.escape(b['full_name'])} "
                    f"(解封发 <code>/unban {b['user_id']}</code>)"
                )
            self.send_html(chat_id, "\n".join(lines))
            return

        if lower.startswith("/kwadd "):
            parts = text[7:].strip().split(None, 1)
            if len(parts) < 2:
                self.send_html(chat_id, "用法：<code>/kwadd 关键词 自动回复内容</code>")
                return
            self.db.add_keyword(parts[0], parts[1])
            self.send_html(chat_id, f"✅ 已添加关键词「<b>{html.escape(parts[0])}</b>」自动答复。")
            return

        if lower.startswith("/kwdel "):
            kw = text[7:].strip()
            ok = self.db.del_keyword(kw)
            self.send_html(chat_id, f"✅ 已删除关键词「{html.escape(kw)}」" if ok else "❓ 未找到该关键词")
            return

        if lower == "/kwlist":
            kws = self.db.list_keywords()
            if not kws:
                self.send_html(chat_id, "📭 当前未配置关键词自动答复。使用 <code>/kwadd 关键词 回复内容</code> 添加。")
                return
            lines = ["🔑 <b>关键词自动答复列表：</b>"]
            for item in kws:
                lines.append(f"• <code>{html.escape(item['keyword'])}</code> → {html.escape(item['reply_text'])}")
            self.send_html(chat_id, "\n".join(lines))
            return

        if lower == "/backup":
            bkp = self.db.export_backup(now_str)
            ts = datetime.datetime.now(tz=self.cfg.tz).strftime("%Y%m%d-%H%M%S")
            fname = f"nodeseek-relay-backup-{ts}.json"
            self.send_document(
                chat_id,
                fname,
                json.dumps(bkp, ensure_ascii=False, indent=2).encode("utf-8"),
                caption="📦 NodeSeek 传话机器人数据备份\n💡 换服务器后直接发回此文件并附言 /restore 即可恢复！",
            )
            return

        # 3. Relay Owner's Reply to Visitor!
        target_uid = None
        target_v_msgid = 0

        if reply_msg:
            target_uid, target_v_msgid = self._resolve_target_visitor_from_reply(reply_msg)
            if not target_uid:
                self.send_html(chat_id, "⚠️ 无法从你引用的这条消息中识别出目标访客 ID。")
                return
        else:
            locked = self.db.get_setting("active_chat_uid", "").strip()
            if locked.isdigit():
                target_uid = int(locked)

        if not target_uid:
            self.send_html(
                chat_id,
                "💡 请<b>长按/右键引用（Reply）</b>某条访客消息进行回复，或点击访客卡片下的「💬 连聊」开启免引用对话。\n"
                "发送 /help 查看全部管理指令。",
            )
            return

        try:
            copy_payload = {
                "chat_id": target_uid,
                "from_chat_id": chat_id,
                "message_id": msg["message_id"],
            }
            if target_v_msgid:
                copy_payload["reply_to_message_id"] = target_v_msgid
                copy_payload["allow_sending_without_reply"] = True
            self.api("copyMessage", copy_payload)
            self.react_ok(chat_id, msg["message_id"])
        except Exception as e:
            self.send_html(chat_id, f"❌ 发送给访客 <code>{target_uid}</code> 失败（对方可能已屏蔽机器人）：{html.escape(str(e))}")

    # ---------------- CALLBACK QUERIES ----------------

    def handle_callback(self, cb: dict):
        cb_id = cb["id"]
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        user_id = cb.get("from", {}).get("id")
        if not chat_id or not user_id:
            return

        # Visitor verification button click
        if data.startswith("vfy:"):
            vis = self.db.get_visitor(int(user_id))
            if not vis or vis["banned"]:
                return
            if vis["verified"]:
                self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "你已通过验证，可直接发消息！"})
                return

            chosen = int(data.split(":", 1)[1])
            if chosen == int(vis["verify_answer"]) and vis["verify_answer"] > 0:
                self.db.mark_verified(int(user_id))
                self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ 验证通过！"})
                welcome = self.db.get_setting("welcome_text", RelayDB.DEFAULT_WELCOME)
                try:
                    self.api(
                        "editMessageText",
                        {
                            "chat_id": chat_id,
                            "message_id": msg["message_id"],
                            "text": f"✅ <b>验证成功！</b>\n\n{welcome}\n\n👇 请直接输入你要发送给主人的消息：",
                            "parse_mode": "HTML",
                        },
                    )
                except Exception:
                    self.send_html(chat_id, "✅ 验证成功！现在请直接发送消息：")
            else:
                self.api(
                    "answerCallbackQuery",
                    {"callback_query_id": cb_id, "text": "❌ 答案不对哦，请重新计算一次", "show_alert": True},
                )
                try:
                    self.api("deleteMessage", {"chat_id": chat_id, "message_id": msg["message_id"]})
                except Exception:
                    pass
                self._send_verification_prompt(chat_id, int(user_id))
            return

        # Owner inline buttons
        if not self._is_owner(user_id, chat_id):
            self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "无权限"})
            return

        if data.startswith("lock:"):
            target_uid = data.split(":", 1)[1]
            cur_locked = self.db.get_setting("active_chat_uid", "")
            if cur_locked == target_uid:
                self.db.set_setting("active_chat_uid", "")
                self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "🔓 已退出连聊模式"})
                self.send_html(chat_id, "🔓 已结束连聊锁定。")
            else:
                self.db.set_setting("active_chat_uid", target_uid)
                vis = self.db.get_visitor(int(target_uid))
                vname = vis["full_name"] if vis else target_uid
                self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"💬 已锁定连聊：{vname}"})
                self.send_html(
                    chat_id,
                    f"💬 已开启与 <b>{html.escape(str(vname))}</b> (<code>{target_uid}</code>) 的<b>免引用连聊模式</b>！\n"
                    "现在你直接发任何文字、图片或文件都会发给 TA（发 /unlock 或再次点击连聊按钮即可退出）。",
                    reply_markup={"inline_keyboard": [[{"text": "🔓 结束连聊", "callback_data": f"lock:{target_uid}"}]]},
                )
            return

        if data.startswith("ban:"):
            target_uid = int(data.split(":", 1)[1])
            vis = self.db.get_visitor(target_uid)
            currently_banned = bool(vis and vis["banned"])
            new_state = not currently_banned
            self.db.set_ban(target_uid, new_state, self._now_str())
            if new_state and self.db.get_setting("active_chat_uid") == str(target_uid):
                self.db.set_setting("active_chat_uid", "")
            tip = f"🚫 已拉黑 {target_uid}" if new_state else f"✅ 已解封 {target_uid}"
            self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": tip})
            self.send_html(
                chat_id,
                f"{tip}（如需{'解封' if new_state else '再次拉黑'}可发 <code>/{'unban' if new_state else 'ban'} {target_uid}</code>）。",
            )
            return

    # ---------------- MAIN POLLING LOOP ----------------

    def run(self):
        if not self.cfg.token or not self.cfg.owner_id:
            print("❌ 错误：未配置 RELAY_BOT_TOKEN 或 OWNER_CHAT_ID")
            sys.exit(1)

        print("🚀 NodeSeek 双向传话机器人已启动...")
        registered = False

        while not self._stop.is_set():
            try:
                if not registered:
                    me = self.api("getMe", timeout=10)["result"]
                    self._bot_username = me.get("username") or ""
                    print(f"✅ 已连接 Telegram 传话机器人: @{self._bot_username} (主人 ID: {self.cfg.owner_id})")
                    # Set public commands for visitors vs owner commands
                    self.api(
                        "setMyCommands",
                        {"commands": [{"command": "start", "description": "开始联系主人"}]},
                        timeout=10,
                    )
                    for oid in [x.strip() for x in self.cfg.owner_id.split(",") if x.strip().lstrip("-").isdigit()]:
                        try:
                            self.api(
                                "setMyCommands",
                                {
                                    "scope": {"type": "chat", "chat_id": int(oid)},
                                    "commands": [
                                        {"command": "stats", "description": "查看传话统计与运行状态"},
                                        {"command": "unlock", "description": "退出免引用连聊模式"},
                                        {"command": "dnd", "description": "设置或关闭离线勿扰自动回复"},
                                        {"command": "welcome", "description": "查看或修改访客欢迎语"},
                                        {"command": "blocklist", "description": "查看黑名单列表"},
                                        {"command": "backup", "description": "导出传话机器人备份文件"},
                                        {"command": "help", "description": "主人控制台完整指令说明"},
                                    ],
                                },
                                timeout=10,
                            )
                        except Exception:
                            pass
                    registered = True

                res = self.api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "edited_message", "callback_query"],
                    },
                    timeout=32,
                )
                for upd in res.get("result") or []:
                    uid_upd = upd["update_id"]
                    if uid_upd >= self._offset:
                        self._offset = uid_upd + 1
                    try:
                        if "callback_query" in upd:
                            self.handle_callback(upd["callback_query"])
                        elif "message" in upd:
                            m = upd["message"]
                            if self._is_owner(m.get("from", {}).get("id", 0), m["chat"]["id"]):
                                self.handle_owner_message(m)
                            elif m["chat"].get("type") == "private":
                                self.handle_visitor_message(m, is_edit=False)
                        elif "edited_message" in upd:
                            em = upd["edited_message"]
                            if (
                                not self._is_owner(em.get("from", {}).get("id", 0), em["chat"]["id"])
                                and em["chat"].get("type") == "private"
                            ):
                                self.handle_visitor_message(em, is_edit=True)
                    except Exception as e:
                        print(f"[Warn] 处理消息异常: {e}", flush=True)
            except Exception as net_err:
                print(f"[Retry] 轮询网络波动，5秒后重试: {net_err}", flush=True)
                self._stop.wait(5.0)

    def stop(self, *_):
        print("\n正在安全停止 NodeSeek 传话机器人...")
        self._stop.set()


def main():
    cfg = RelayConfig()
    db = RelayDB(cfg.db_path)
    bot = NodeSeekRelayBot(cfg, db)
    signal.signal(signal.SIGINT, bot.stop)
    signal.signal(signal.SIGTERM, bot.stop)
    bot.run()


if __name__ == "__main__":
    main()
