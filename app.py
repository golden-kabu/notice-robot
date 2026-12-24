#!/usr/bin/env python3
"""
TeleMemo Hub — 随身便签 + 周期事件 Telegram 提醒管家
零第三方依赖 (Pure Python 3.8+ Standard Library + SQLite)
"""

import datetime
import hashlib
import hmac
import json
import mimetypes
import os
import re
import sys
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core.config import BASE_DIR, config
from core.db import db, parse_date_safe
from core.telegram_bot import (
    bot_engine,
    format_cost_text,
    format_event_cycle_text,
    format_remind_cycle_text,
)

STATIC_DIR = BASE_DIR / "static"


def make_auth_token(password: str) -> str:
    if not password:
        return ""
    secret = f"tele-memo-hub-v1:{password}".encode("utf-8")
    return hmac.new(secret, b"session-auth", hashlib.sha256).hexdigest()


def safe_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def enrich_event(ev: dict, tz: datetime.timezone) -> dict:
    item = dict(ev)
    today = datetime.datetime.now(tz=tz).date()
    ev_date = parse_date_safe(item["event_date"], today)
    item["days_left"] = (ev_date - today).days
    item["event_cycle_text"] = format_event_cycle_text(item)
    item["remind_cycle_text"] = format_remind_cycle_text(item)
    item["cost_text"] = format_cost_text(item) if item.get("cost") else ""

    if item.get("next_remind_at") and item.get("enabled"):
        item["next_remind_str"] = datetime.datetime.fromtimestamp(
            int(item["next_remind_at"]), tz=tz
        ).strftime("%Y-%m-%d %H:%M")
    else:
        item["next_remind_str"] = ""

    if item.get("last_reminded_at"):
        item["last_reminded_str"] = datetime.datetime.fromtimestamp(
            int(item["last_reminded_at"]), tz=tz
        ).strftime("%Y-%m-%d %H:%M")
    else:
        item["last_reminded_str"] = ""

    return item


class TeleMemoHandler(BaseHTTPRequestHandler):
    server_version = "TeleMemoHub/1.0"

    def log_message(self, fmt: str, *args):
        # Quiet clean logging; skip noisy polling hits
        if len(args) >= 1 and "/api/overview" in str(args[0]):
            return
        sys.stdout.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _send_json(self, status: int, data: dict, extra_headers: dict = None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 25 * 1024 * 1024:
            raise ValueError("请求体积过大（上限 25MB）")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _is_authenticated(self, query_params: dict) -> bool:
        pwd = config.get("WEB_PASSWORD", "")
        if not pwd:
            return True
        expected = make_auth_token(pwd)
        auth_header = self.headers.get("Authorization") or ""
        if auth_header.startswith("Bearer "):
            provided = auth_header[7:].strip()
            if safe_compare(provided, expected):
                return True
        q_tok = (query_params.get("token") or [""])[0]
        if q_tok and safe_compare(q_tok, expected):
            return True
        return False

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            target = STATIC_DIR / "index.html"
        else:
            clean = rel_path.lstrip("/")
            if clean.startswith("static/"):
                clean = clean[len("static/") :]
            target = (STATIC_DIR / clean).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())):
                self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                return

        if not target.exists() or not target.is_file():
            # Fallback to SPA index.html for unknown non-API paths
            target = STATIC_DIR / "index.html"
            if not target.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "Static UI not found")
                return

        ctype, _ = mimetypes.guess_type(str(target))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"

        content = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    # ---------------- HTTP METHODS ----------------

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/auth/status":
                pwd = config.get("WEB_PASSWORD", "")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "auth_required": bool(pwd),
                        "authenticated": self._is_authenticated(qs),
                    },
                )
                return

            if not self._is_authenticated(qs):
                self._send_json(401, {"ok": False, "error": "需要输入访问密码登录"})
                return

            tz = config.get_timezone()

            if path == "/api/overview":
                refresh_bot = (qs.get("refresh_bot") or ["0"])[0] == "1"
                memos = db.list_memos()
                events = [enrich_event(e, tz) for e in db.list_events()]
                active_events = [e for e in events if e["enabled"]]
                soon_events = [e for e in active_events if 0 <= e["days_left"] <= 7]
                s_dash = db.get_savings_dashboard(tz=tz)
                now_local = datetime.datetime.now(tz=tz)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "stats": {
                            "memos_total": len(memos),
                            "events_total": len(events),
                            "events_active": len(active_events),
                            "events_due_soon": len(soon_events),
                            "savings_net_worth": s_dash["total_net_worth"],
                            "savings_currency": s_dash["primary_currency"],
                            "savings_accounts": s_dash["accounts_count"],
                        },
                        "server_time": now_local.strftime("%Y-%m-%d %H:%M"),
                        "tz_offset": config.get_tz_offset_hours(),
                        "bot_status": bot_engine.get_status(refresh=refresh_bot),
                        "logs": db.list_logs(limit=20),
                    },
                )
                return

            if path == "/api/savings/dashboard":
                self._send_json(200, {"ok": True, "dashboard": db.get_savings_dashboard(tz=tz)})
                return

            if path == "/api/savings/records":
                acc_raw = (qs.get("account_id") or [""])[0].strip()
                acc_id = int(acc_raw) if acc_raw.isdigit() else None
                tx_type = (qs.get("tx_type") or [""])[0]
                month = (qs.get("month") or [""])[0]
                q = (qs.get("q") or [""])[0]
                lim_raw = (qs.get("limit") or ["150"])[0]
                lim = int(lim_raw) if lim_raw.isdigit() else 150
                records = db.list_savings_records(
                    account_id=acc_id, tx_type=tx_type, month=month, search=q, limit=lim
                )
                self._send_json(200, {"ok": True, "records": records})
                return

            if path == "/api/memos":
                q = (qs.get("q") or [""])[0]
                self._send_json(200, {"ok": True, "memos": db.list_memos(search=q)})
                return

            if path == "/api/events":
                q = (qs.get("q") or [""])[0]
                events = [enrich_event(e, tz) for e in db.list_events(search=q)]
                self._send_json(200, {"ok": True, "events": events})
                return

            if path == "/api/settings":
                all_cfg = config.get_all()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "settings": {
                            "TELEGRAM_BOT_TOKEN": all_cfg.get("TELEGRAM_BOT_TOKEN", ""),
                            "TELEGRAM_CHAT_ID": all_cfg.get("TELEGRAM_CHAT_ID", ""),
                            "TZ_OFFSET": all_cfg.get("TZ_OFFSET", "auto"),
                            "resolved_tz_offset": config.get_tz_offset_hours(),
                            "TELEGRAM_PROXY": all_cfg.get("TELEGRAM_PROXY", ""),
                            "PORT": all_cfg.get("PORT", "8080"),
                            "has_password": bool(all_cfg.get("WEB_PASSWORD", "")),
                        },
                        "bot_status": bot_engine.get_status(refresh=False),
                        "logs": db.list_logs(limit=30),
                    },
                )
                return

            if path == "/api/backup/export":
                inc_cfg = (qs.get("include_config") or ["0"])[0] == "1"
                cfg_payload = None
                if inc_cfg:
                    all_cfg = config.get_all()
                    cfg_payload = {
                        "TELEGRAM_BOT_TOKEN": all_cfg.get("TELEGRAM_BOT_TOKEN", ""),
                        "TELEGRAM_CHAT_ID": all_cfg.get("TELEGRAM_CHAT_ID", ""),
                        "TZ_OFFSET": all_cfg.get("TZ_OFFSET", "auto"),
                        "TELEGRAM_PROXY": all_cfg.get("TELEGRAM_PROXY", ""),
                        "WEB_PASSWORD": all_cfg.get("WEB_PASSWORD", ""),
                    }
                data = db.export_data(tz=tz, config_dict=cfg_payload)
                ts_str = datetime.datetime.now(tz=tz).strftime("%Y%m%d-%H%M%S")
                filename = f"tele-memo-backup-{ts_str}.json"
                self._send_json(
                    200,
                    data,
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="{filename}"',
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "API 路径不存在"})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            body = self._read_json_body()

            if path == "/api/auth/login":
                pwd = config.get("WEB_PASSWORD", "")
                if not pwd:
                    self._send_json(200, {"ok": True, "token": ""})
                    return
                entered = str(body.get("password") or "")
                if safe_compare(entered, pwd):
                    self._send_json(200, {"ok": True, "token": make_auth_token(pwd)})
                else:
                    self._send_json(403, {"ok": False, "error": "密码错误，请重试"})
                return

            if not self._is_authenticated(qs):
                self._send_json(401, {"ok": False, "error": "未授权，请先登录"})
                return

            tz = config.get_timezone()

            # Create Memo
            if path == "/api/memos":
                memo = db.create_memo(body, tz=tz)
                self._send_json(201, {"ok": True, "memo": memo})
                return

            # Push Memo to Telegram
            m_push = re.fullmatch(r"/api/memos/(\d+)/push", path)
            if m_push:
                memo_id = int(m_push.group(1))
                memo = db.get_memo_by_id(memo_id)
                if not memo:
                    self._send_json(404, {"ok": False, "error": "便签不存在"})
                    return
                bot_engine.send_message(bot_engine.format_memo_message(memo))
                db.add_log("memo", f"网页端推送便签到 Telegram: {memo['uid']}", "ok", tz=tz)
                self._send_json(200, {"ok": True, "message": f"便签 [{memo['uid']}] 已发送到你的 Telegram！"})
                return

            # Create Event
            if path == "/api/events":
                ev = db.create_event(body, tz=tz)
                self._send_json(201, {"ok": True, "event": enrich_event(ev, tz)})
                return

            # Test Event Notification
            ev_test = re.fullmatch(r"/api/events/(\d+)/test", path)
            if ev_test:
                ev_id = int(ev_test.group(1))
                ev = db.get_event(ev_id)
                if not ev:
                    self._send_json(404, {"ok": False, "error": "事件不存在"})
                    return
                bot_engine.send_event_notification(ev, is_test=True)
                self._send_json(200, {"ok": True, "message": f"已向 Telegram 发送「{ev['name']}」测试提醒！"})
                return

            # Complete Current Event Cycle
            ev_done = re.fullmatch(r"/api/events/(\d+)/complete", path)
            if ev_done:
                ev_id = int(ev_done.group(1))
                updated = db.complete_event_cycle(ev_id, tz=tz)
                if not updated:
                    self._send_json(404, {"ok": False, "error": "事件不存在"})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "event": enrich_event(updated, tz),
                        "message": "已标记本期完成并顺延至下一周期",
                    },
                )
                return

            # ---------------- SAVINGS ENDPOINTS ----------------

            if path == "/api/savings/accounts":
                acc = db.create_savings_account(body, tz=tz)
                self._send_json(201, {"ok": True, "account": acc})
                return

            if path == "/api/savings/records":
                rec = db.create_savings_record(body, tz=tz)
                self._send_json(201, {"ok": True, "record": rec})
                return

            if path == "/api/savings/transfer":
                res = db.transfer_savings(body, tz=tz)
                self._send_json(200, {"ok": True, "transfer": res, "message": "账户资金划转成功！"})
                return

            if path == "/api/savings/goals":
                goal = db.create_savings_goal(body, tz=tz)
                self._send_json(201, {"ok": True, "goal": goal})
                return

            if path == "/api/savings/fx":
                fx = db.update_fx_settings(
                    body.get("primary_currency", "CNY"),
                    body.get("fx_rates_to_cny"),
                )
                self._send_json(200, {"ok": True, "fx": fx, "message": "主币种与参考汇率已更新"})
                return

            if path == "/api/savings/push":
                bot_engine.send_message(bot_engine.format_savings_summary())
                db.add_log("savings", "网页端推送存款总览报表到 Telegram", "ok", tz=tz)
                self._send_json(200, {"ok": True, "message": "存款金库总览已发送到你的 Telegram！"})
                return

            # Update Settings
            if path == "/api/settings":
                updates = {}
                for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TZ_OFFSET", "TELEGRAM_PROXY"):
                    if k in body:
                        updates[k] = str(body[k]).strip()

                if body.get("update_password"):
                    updates["WEB_PASSWORD"] = str(body.get("WEB_PASSWORD") or "").strip()

                old_token = config.get("TELEGRAM_BOT_TOKEN")
                old_tz = config.get("TZ_OFFSET")
                config.update(updates)

                if updates.get("TELEGRAM_BOT_TOKEN", old_token) != old_token or "TELEGRAM_PROXY" in updates:
                    bot_engine.reset_bot_cache()

                new_tz = config.get_timezone()
                if updates.get("TZ_OFFSET", old_tz) != old_tz:
                    db.recalculate_all_schedules(new_tz)

                new_pwd = config.get("WEB_PASSWORD", "")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "系统设置已保存并立即生效",
                        "bot_status": bot_engine.get_status(refresh=True),
                        "auth_token": make_auth_token(new_pwd) if new_pwd else "",
                    },
                )
                return

            # Test Telegram Connection
            if path == "/api/telegram/test":
                now_str = datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S")
                bot_engine.send_message(
                    "🎉 <b>TeleMemo 连接测试成功！</b>\n"
                    f"🕒 服务器时间：{now_str}\n"
                    "💡 现在你可以直接向我发送任意<b>便签 UID</b> 查询内容，或发送 /list 查看所有便签。"
                )
                db.add_log("test", "网页端触发 Telegram 连通性测试成功", "ok", tz=tz)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "测试消息已发送到你的 Telegram，请打开查看！",
                        "bot_status": bot_engine.get_status(refresh=True),
                    },
                )
                return

            # Backup directly to Telegram
            if path == "/api/telegram/backup":
                bot_engine.send_backup_to_telegram()
                self._send_json(200, {"ok": True, "message": "完整备份文件已发送至你的 Telegram 聊天窗！"})
                return

            # Import / Restore Backup JSON
            if path == "/api/backup/import":
                payload = body.get("payload")
                mode = str(body.get("mode") or "replace").strip()
                if mode not in ("replace", "merge"):
                    mode = "replace"
                apply_cfg = bool(body.get("apply_config", False))

                if apply_cfg and isinstance(payload, dict) and isinstance(payload.get("config"), dict):
                    cfg_in = payload["config"]
                    safe_updates = {
                        k: str(cfg_in[k]).strip()
                        for k in (
                            "TELEGRAM_BOT_TOKEN",
                            "TELEGRAM_CHAT_ID",
                            "TZ_OFFSET",
                            "TELEGRAM_PROXY",
                            "WEB_PASSWORD",
                        )
                        if k in cfg_in and cfg_in[k] is not None
                    }
                    if safe_updates:
                        config.update(safe_updates)
                        bot_engine.reset_bot_cache()
                        tz = config.get_timezone()

                stats = db.import_data(payload, tz=tz, mode=mode)
                s_acc_n = stats.get("savings_accounts_imported", 0)
                db.add_log(
                    "restore",
                    f"网页导入备份 ({mode})：{stats['memos_imported']} 便签, {stats['events_imported']} 事件, {s_acc_n} 存款账户",
                    "ok",
                    tz=tz,
                )
                new_pwd = config.get("WEB_PASSWORD", "")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "stats": stats,
                        "auth_token": make_auth_token(new_pwd) if new_pwd else "",
                        "message": (
                            f"成功恢复 {stats['memos_imported']} 条便签、{stats['events_imported']} 个事件"
                            + (f"、{s_acc_n} 个存款账户！" if s_acc_n else "！")
                        ),
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "未知 POST 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not self._is_authenticated(qs):
            self._send_json(401, {"ok": False, "error": "未授权，请先登录"})
            return

        try:
            body = self._read_json_body()
            tz = config.get_timezone()

            m_memo = re.fullmatch(r"/api/memos/(\d+)", path)
            if m_memo:
                memo = db.update_memo(int(m_memo.group(1)), body, tz=tz)
                self._send_json(200, {"ok": True, "memo": memo})
                return

            m_ev = re.fullmatch(r"/api/events/(\d+)", path)
            if m_ev:
                ev = db.update_event(int(m_ev.group(1)), body, tz=tz)
                self._send_json(200, {"ok": True, "event": enrich_event(ev, tz)})
                return

            m_sacc = re.fullmatch(r"/api/savings/accounts/(\d+)", path)
            if m_sacc:
                acc = db.update_savings_account(int(m_sacc.group(1)), body, tz=tz)
                self._send_json(200, {"ok": True, "account": acc})
                return

            m_sgoal = re.fullmatch(r"/api/savings/goals/(\d+)", path)
            if m_sgoal:
                goal = db.update_savings_goal(int(m_sgoal.group(1)), body, tz=tz)
                self._send_json(200, {"ok": True, "goal": goal})
                return

            self._send_json(404, {"ok": False, "error": "未知 PUT 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not self._is_authenticated(qs):
            self._send_json(401, {"ok": False, "error": "未授权，请先登录"})
            return

        try:
            tz = config.get_timezone()
            m_memo = re.fullmatch(r"/api/memos/(\d+)", path)
            if m_memo:
                deleted = db.delete_memo(int(m_memo.group(1)))
                self._send_json(200, {"ok": deleted})
                return

            m_ev = re.fullmatch(r"/api/events/(\d+)", path)
            if m_ev:
                deleted = db.delete_event(int(m_ev.group(1)))
                self._send_json(200, {"ok": deleted})
                return

            m_sacc = re.fullmatch(r"/api/savings/accounts/(\d+)", path)
            if m_sacc:
                deleted = db.delete_savings_account(int(m_sacc.group(1)))
                self._send_json(200, {"ok": deleted})
                return

            m_srec = re.fullmatch(r"/api/savings/records/(\d+)", path)
            if m_srec:
                revert = (qs.get("revert") or ["1"])[0] != "0"
                deleted = db.delete_savings_record(int(m_srec.group(1)), revert_balance=revert, tz=tz)
                self._send_json(200, {"ok": deleted})
                return

            m_sgoal = re.fullmatch(r"/api/savings/goals/(\d+)", path)
            if m_sgoal:
                deleted = db.delete_savings_goal(int(m_sgoal.group(1)))
                self._send_json(200, {"ok": deleted})
                return

            self._send_json(404, {"ok": False, "error": "未知 DELETE 接口"})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})


def run_server():
    host = config.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(config.get("PORT", "8080"))
    except ValueError:
        port = 8080

    # Ensure event schedules are aligned on boot
    db.recalculate_all_schedules(config.get_timezone())

    # Start Telegram Bot long-polling & reminder scheduler threads
    bot_engine.start_background_workers()

    server = ThreadingHTTPServer((host, port), TeleMemoHandler)
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    print("=" * 56)
    print("  🚀 TeleMemo Hub 已启动 (便签 & 周期事件 Telegram 管家)")
    print(f"  🌐 本地访问地址: http://{display_host}:{port}")
    print(f"  🤖 Telegram 账号绑定 ID: {config.get('TELEGRAM_CHAT_ID') or '未配置'}")
    print("=" * 56)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在安全关闭服务...")
    finally:
        bot_engine.stop()
        server.server_close()


def cli_restore(backup_path: str):
    p = Path(backup_path)
    if not p.exists():
        print(f"❌ 找不到备份文件: {backup_path}")
        sys.exit(1)
    payload = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(payload.get("config"), dict):
        cfg_in = payload["config"]
        updates = {
            k: str(cfg_in[k]).strip()
            for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TZ_OFFSET", "TELEGRAM_PROXY", "WEB_PASSWORD")
            if k in cfg_in and cfg_in[k] is not None and str(cfg_in[k]).strip() != ""
        }
        if updates:
            config.update(updates)
    stats = db.import_data(payload, tz=config.get_timezone(), mode="replace")
    print(
        f"✅ 备份一键替换成功！已恢复 {stats['memos_imported']} 条便签、"
        f"{stats['events_imported']} 个事件、{stats.get('savings_accounts_imported', 0)} 个存款账户。"
    )


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--restore":
        cli_restore(sys.argv[2])
    else:
        run_server()
