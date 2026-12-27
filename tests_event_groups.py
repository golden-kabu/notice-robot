"""Verification for event category grouping, legacy-DB migration and redesigned Telegram messages.
Run:  python tests_event_groups.py
Uses a throw-away data dir; never touches the real database.
"""
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="telememo_test_"))
os.environ["BOT_DATA_DIR"] = str(tmp)
os.environ["BOT_ENV_FILE"] = str(tmp / ".env")
os.environ["TELEGRAM_BOT_TOKEN"] = "1:TEST"
os.environ["TELEGRAM_CHAT_ID"] = "8300431826"

sys.path.insert(0, str(Path(__file__).resolve().parent))

# ---- 1. Legacy DB (no category column) must migrate without data loss ----
legacy = tmp / "hub.db"
conn = sqlite3.connect(legacy)
conn.executescript(
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, event_date TEXT NOT NULL,
        event_cycle_val INTEGER NOT NULL DEFAULT 1, event_cycle_unit TEXT NOT NULL DEFAULT 'month',
        remind_mode TEXT NOT NULL DEFAULT 'interval', remind_val INTEGER NOT NULL DEFAULT 1,
        remind_unit TEXT NOT NULL DEFAULT 'day', advance_days INTEGER NOT NULL DEFAULT 3,
        remind_time TEXT NOT NULL DEFAULT '09:00', cost TEXT NOT NULL DEFAULT '',
        currency TEXT NOT NULL DEFAULT 'CNY', url TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
        next_remind_at INTEGER, last_reminded_at INTEGER,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    """
)
for nm in ("Giffgaff 保号", "Nuyek 小钢炮续费", "ChatGPT 会员", "年底旅行", "房租"):
    conn.execute(
        "INSERT INTO events (name, event_date, created_at, updated_at) VALUES (?, '2027-02-01', 'x', 'x')",
        (nm,),
    )
conn.commit()
conn.close()

from core.config import config  # noqa: E402
from core.db import db, infer_event_category  # noqa: E402
from core.telegram_bot import TelegramEngine  # noqa: E402

tz = config.get_timezone()
cats = {e["name"]: e["category"] for e in db.list_events()}
assert cats["Giffgaff 保号"] == "手机号到期", cats
assert cats["Nuyek 小钢炮续费"] == "VPS续费", cats
assert cats["ChatGPT 会员"] == "软件订阅", cats
assert cats["年底旅行"] == "未来计划", cats
assert cats["房租"] == "生活账单", cats
assert len(cats) == 5, "legacy rows lost"
print("OK migration + auto categorisation")

# ---- 2. Explicit / custom category + update keeps category ----
ev = db.create_event({"name": "域名 example.com", "event_date": "2027-03-01", "category": "域名到期"}, tz)
assert ev["category"] == "域名到期"
upd = db.update_event(ev["id"], {"enabled": False}, tz)  # toggle only sends {enabled}
assert upd["category"] == "域名到期" and upd["enabled"] == 0
auto = db.create_event({"name": "Spotify 订阅", "event_date": "2027-03-01"}, tz)
assert auto["category"] == "软件订阅"
print("OK explicit/custom category preserved on partial update")

# ---- 3. Backup round-trip keeps category ----
payload = db.export_data(tz)
db.import_data(payload, tz, mode="replace")
after = {e["name"]: e["category"] for e in db.list_events()}
assert after["域名 example.com"] == "域名到期" and after["Giffgaff 保号"] == "手机号到期"
print("OK backup/restore keeps category")

# ---- 4. Telegram message formats ----
bot = TelegramEngine()
sent = []
bot.send_message = lambda text, chat_id=None, reply_markup=None, disable_preview=True: sent.append(text)

memo = db.create_memo({"uid": "wifi", "title": "家里WiFi", "content": "密码 <123>&", "tags": "网络，家里"}, tz)
m = bot.format_memo_message(memo)
assert "<blockquote>" in m and "&lt;123&gt;&amp;" in m and "#网络" in m and "━" not in m, m
print("OK memo card:\n" + m + "\n")

evt = [e for e in db.list_events() if e["name"] == "Nuyek 小钢炮续费"][0]
db.update_event(evt["id"], {"cost": "11", "currency": "USD", "url": "https://nuyek.com", "notes": "年付"}, tz)
evt = db.get_event(evt["id"])
txt, kb = bot.format_event_reminder(evt)
assert "VPS续费" in txt and "$11" in txt and "nuyek.com" in txt and "━" not in txt, txt
assert kb["inline_keyboard"][-1][0]["callback_data"].startswith("ev_done:")
print("OK reminder card:\n" + txt + "\n")

# /events grouped overview via the real handler
bot._is_authorized = lambda *a: True
bot._handle_message({"chat": {"id": 8300431826}, "from": {"id": 8300431826}, "text": "/events"})
overview = sent[-1]
for needle in ("📱 手机号到期", "🖥️ VPS续费", "📦 软件订阅", "🗓️ 未来计划", "💳 生活账单"):
    assert needle in overview, (needle, overview)
assert overview.count("<blockquote>") >= 4
print("OK /events grouped:\n" + overview + "\n")

bot._handle_message({"chat": {"id": 8300431826}, "from": {"id": 8300431826}, "text": "/help"})
assert "<blockquote>" in sent[-1]
bot._handle_message({"chat": {"id": 8300431826}, "from": {"id": 8300431826}, "text": "/list"})
assert "wifi" in sent[-1]
print("OK /help and /list render")

# every HTML tag we emit must be balanced (Telegram rejects malformed HTML)
for s in sent + [m, txt]:
    for tag in ("b", "i", "code", "blockquote", "a"):
        assert len(re.findall(rf"<{tag}[ >]", s)) == len(re.findall(rf"</{tag}>", s)), (tag, s)
print("OK HTML tags balanced")

shutil.rmtree(tmp, ignore_errors=True)
print("ALL_EVENT_GROUP_TESTS_PASSED")
