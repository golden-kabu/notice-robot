#!/usr/bin/env python3
"""
TeleMemo Hub — 随身便签 + 周期事件 Telegram 提醒管家
零第三方依赖 (Pure Python 3.8+ Standard Library + SQLite)
"""

import datetime
import hmac
import ipaddress
import json
import mimetypes
import os
import queue
import re
import ssl
import sys
import threading
import time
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
from core.vault import MAX_UPLOAD_BYTES, login_guard, vault

STATIC_DIR = BASE_DIR / "static"
LOOPBACK_IPS = frozenset({"127.0.0.1", "::1"})


def _normalize_ip(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or "/" in text or "*" in text or "%" in text:
        raise ValueError("Invalid IP")
    addr = ipaddress.ip_address(text)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _is_path_within(target: Path, root: Path) -> bool:
    resolved_target = target.resolve()
    resolved_root = root.resolve()
    if hasattr(resolved_target, "is_relative_to"):
        return resolved_target.is_relative_to(resolved_root)
    try:
        return os.path.commonpath([str(resolved_root), str(resolved_target)]) == str(resolved_root)
    except ValueError:
        return False

SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


class TransferEventBus:
    """Thread-safe in-process pub/sub hub for instant SSE Phone <-> PC synchronization."""

    def __init__(self):
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue] = set()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict):
        msg = json.dumps({"type": event_type, **payload}, ensure_ascii=False)
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass


transfer_bus = TransferEventBus()


class TeleMemoHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_auth_token(password: str) -> str:
    return vault.derive_session_token(password)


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

    def _normalized_peer_ip(self) -> str:
        raw = self.client_address[0] if self.client_address else ""
        try:
            return _normalize_ip(raw)
        except ValueError:
            return raw or "unknown"

    def _client_ip(self) -> str:
        peer = self._normalized_peer_ip()
        if peer in LOOPBACK_IPS:
            xri_list = self.headers.get_all("X-Real-IP") or []
            if len(xri_list) == 1:
                try:
                    return _normalize_ip(xri_list[0])
                except ValueError:
                    pass
            xff_list = self.headers.get_all("X-Forwarded-For") or []
            if xff_list:
                parts = [p.strip() for hdr in xff_list for p in hdr.split(",") if p.strip()]
                for raw_hop in reversed(parts):
                    try:
                        hop = _normalize_ip(raw_hop)
                    except ValueError:
                        return peer
                    if hop in LOOPBACK_IPS:
                        continue
                    return hop
        return peer

    def _is_https_request(self) -> bool:
        peer = self._normalized_peer_ip()
        if peer in LOOPBACK_IPS:
            protos = self.headers.get_all("X-Forwarded-Proto") or []
            if len(protos) == 1 and protos[0].lower().strip() == "https":
                return True
        return isinstance(getattr(self, "connection", None), ssl.SSLSocket)

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Content-Security-Policy", SECURITY_CSP)
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def send_error(self, code, message=None, explain=None):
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

    def _send_json(self, status: int, data: dict, extra_headers: dict = None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _handle_sse_stream(self):
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        q = transfer_bus.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=20.0)
                    payload = f"data: {msg}\n\n".encode("utf-8")
                except queue.Empty:
                    payload = b": ping\n\n"
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            transfer_bus.unsubscribe(q)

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
        static_root = STATIC_DIR.resolve()
        if rel_path in ("", "/"):
            target = (static_root / "index.html").resolve()
        else:
            decoded = urllib.parse.unquote(rel_path)
            if "\x00" in decoded or "\\" in decoded:
                self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                return
            clean = decoded.lstrip("/")
            if clean.startswith("static/"):
                clean = clean[len("static/") :]
            target = (static_root / clean).resolve()
            if not _is_path_within(target, static_root):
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
        self._send_security_headers()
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
                        "is_https": self._is_https_request(),
                    },
                )
                return

            if not self._is_authenticated(qs):
                self._send_json(401, {"ok": False, "error": "需要输入访问密码登录"})
                return

            tz = config.get_timezone()

            if path == "/api/transfer/stream":
                self._handle_sse_stream()
                return

            if path == "/api/transfers":
                self._send_json(200, {"ok": True, "transfers": db.list_transfers()})
                return

            m_att = re.fullmatch(r"/api/attachments/([A-Za-z0-9_-]+)", path)
            if m_att:
                att_id = m_att.group(1)
                att = db.get_attachment_raw(att_id)
                if not att:
                    self._send_json(404, {"ok": False, "error": "附件不存在或已过期销毁"})
                    return
                try:
                    raw = vault.read_blob(att["storage_name"])
                except (FileNotFoundError, ValueError) as e:
                    self._send_json(404, {"ok": False, "error": str(e)})
                    return

                force_dl = (qs.get("download") or ["0"])[0] == "1"
                is_safe_inline_img = (
                    (not att["is_e2ee"])
                    and (not force_dl)
                    and bool(att["is_image"])
                    and (att["mime_type"] in db.SAFE_IMAGE_MIMES)
                )
                ctype = att["mime_type"] if is_safe_inline_img else "application/octet-stream"
                disp_type = "inline" if is_safe_inline_img else "attachment"
                encoded_name = urllib.parse.quote(att["orig_name"])

                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Content-Disposition", f"{disp_type}; filename*=UTF-8''{encoded_name}")
                self.send_header("Cache-Control", "private, no-store")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/overview":
                refresh_bot = (qs.get("refresh_bot") or ["0"])[0] == "1"
                memos = db.list_memos()
                events = [enrich_event(e, tz) for e in db.list_events()]
                active_events = [e for e in events if e["enabled"]]
                soon_events = [e for e in active_events if 0 <= e["days_left"] <= 7]
                s_dash = db.get_savings_dashboard(tz=tz)
                transfers = db.list_transfers(limit=200)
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
                            "transfers_total": len(transfers),
                            "savings_net_worth": s_dash["total_net_worth"],
                            "savings_currency": s_dash["primary_currency"],
                            "savings_accounts": s_dash["accounts_count"],
                        },
                        "server_time": now_local.strftime("%Y-%m-%d %H:%M"),
                        "tz_offset": config.get_tz_offset_hours(),
                        "is_https": self._is_https_request(),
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

            if path == "/api/memo-groups":
                self._send_json(200, {"ok": True, "groups": db.list_memo_groups()})
                return

            if path == "/api/memos":
                q = (qs.get("q") or [""])[0]
                grp = (qs.get("group") or [""])[0]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "memos": db.list_memos(search=q, group=grp),
                        "groups": db.list_memo_groups(),
                    },
                )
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
            # Binary attachment upload handled before JSON body parsing
            if path == "/api/attachments":
                if not self._is_authenticated(qs):
                    self._send_json(401, {"ok": False, "error": "未授权，请先登录"})
                    return
                tz = config.get_timezone()
                owner_type = (qs.get("owner_type") or [""])[0].strip()
                owner_id_str = (qs.get("owner_id") or [""])[0].strip()
                if owner_type not in ("memo", "transfer", "memo_stage") or not owner_id_str.isdigit():
                    self._send_json(400, {"ok": False, "error": "缺少有效的附件归属参数 (owner_type/owner_id)"})
                    return
                owner_id = int(owner_id_str)
                if owner_type == "memo" and not db.get_memo_by_id(owner_id):
                    self._send_json(404, {"ok": False, "error": "目标便签不存在"})
                    return
                if owner_type == "memo_stage" and not db.get_memo_stage_by_id(owner_id):
                    self._send_json(404, {"ok": False, "error": "目标便签阶段不存在"})
                    return
                if owner_type == "transfer" and not db.get_transfer(owner_id):
                    self._send_json(404, {"ok": False, "error": "目标传输记录不存在"})
                    return

                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    self._send_json(400, {"ok": False, "error": "不能上传空文件"})
                    return
                if length > MAX_UPLOAD_BYTES:
                    self._send_json(
                        413, {"ok": False, "error": f"单个文件体积不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"}
                    )
                    return

                raw_bytes = self.rfile.read(length)
                orig_name = urllib.parse.unquote(self.headers.get("X-File-Name") or "file.bin")
                mime_type = (
                    self.headers.get("X-File-Mime")
                    or self.headers.get("Content-Type")
                    or "application/octet-stream"
                )
                is_e2ee = (self.headers.get("X-Is-E2EE") or "0").strip() == "1"
                e2ee_meta = urllib.parse.unquote(self.headers.get("X-E2EE-Meta") or "")
                img_hdr = self.headers.get("X-Is-Image")
                is_img_override = None
                if img_hdr is not None:
                    # Only honor image hint if MIME is in safe raster allowlist (never SVG)
                    clean_m = str(mime_type).strip().lower().split(";")[0]
                    is_img_override = (img_hdr.strip() == "1") and (clean_m in db.SAFE_IMAGE_MIMES)

                att = db.add_attachment(
                    owner_type=owner_type,
                    owner_id=owner_id,
                    orig_name=orig_name,
                    mime_type=mime_type,
                    raw_bytes=raw_bytes,
                    tz=tz,
                    is_e2ee=is_e2ee,
                    e2ee_meta=e2ee_meta,
                    is_image_override=is_img_override,
                )
                self._send_json(201, {"ok": True, "attachment": att})
                return

            body = self._read_json_body()

            if path == "/api/auth/login":
                pwd = config.get("WEB_PASSWORD", "")
                if not pwd:
                    self._send_json(200, {"ok": True, "token": ""})
                    return
                client_ip = self._client_ip()
                locked_rem = login_guard.check_locked(client_ip)
                if locked_rem > 0:
                    mins = max(1, (locked_rem + 59) // 60)
                    self._send_json(
                        429,
                        {"ok": False, "error": f"密码错误次数过多，当前 IP 已安全锁定，请约 {mins} 分钟后再试"},
                    )
                    return

                entered = str(body.get("password") or "")
                if safe_compare(entered, pwd):
                    login_guard.record_success(client_ip)
                    self._send_json(200, {"ok": True, "token": make_auth_token(pwd)})
                else:
                    left, lock_sec = login_guard.record_failure(client_ip)
                    tz = config.get_timezone()
                    db.add_log("auth", f"网页登录密码错误 (IP: {client_ip}, 剩余尝试: {left})", "warn", tz=tz)
                    if lock_sec > 0:
                        self._send_json(
                            429,
                            {"ok": False, "error": f"连续密码错误已达上限，当前 IP 已锁定 {lock_sec // 60} 分钟"},
                        )
                    else:
                        self._send_json(403, {"ok": False, "error": f"密码错误，还可尝试 {left} 次"})
                return

            if not self._is_authenticated(qs):
                self._send_json(401, {"ok": False, "error": "未授权，请先登录"})
                return

            tz = config.get_timezone()

            # ---------------- REAL-TIME TRANSFERS ----------------

            if path == "/api/transfers":
                tr = db.create_transfer(body, tz=tz)
                memo = None
                if not body.get("defer_publish"):
                    if body.get("save_to_memo") and not tr["is_e2ee"]:
                        memo = db.promote_transfer_to_memo(tr["id"], body.get("memo_opts") or {}, tz=tz)
                        tr = db.get_transfer(tr["id"])
                    transfer_bus.publish("created", {"transfer": tr})
                self._send_json(201, {"ok": True, "transfer": tr, "memo": memo})
                return

            m_tr_fin = re.fullmatch(r"/api/transfers/(\d+)/finalize", path)
            if m_tr_fin:
                tid = int(m_tr_fin.group(1))
                tr = db.get_transfer(tid)
                if not tr:
                    self._send_json(404, {"ok": False, "error": "传输记录不存在"})
                    return
                memo = None
                if body.get("save_to_memo") and not tr["is_e2ee"]:
                    memo = db.promote_transfer_to_memo(tid, body.get("memo_opts") or {}, tz=tz)
                    tr = db.get_transfer(tid)
                transfer_bus.publish("created", {"transfer": tr})
                self._send_json(200, {"ok": True, "transfer": tr, "memo": memo})
                return

            m_tr_prom = re.fullmatch(r"/api/transfers/(\d+)/promote", path)
            if m_tr_prom:
                tid = int(m_tr_prom.group(1))
                memo = db.promote_transfer_to_memo(tid, body, tz=tz)
                tr = db.get_transfer(tid)
                if tr:
                    transfer_bus.publish("updated", {"transfer": tr})
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "memo": memo,
                        "transfer": tr,
                        "message": f"已存入 TeleMemo 随身便签 [{memo['uid']}]！",
                    },
                )
                return

            m_tr_burn = re.fullmatch(r"/api/transfers/(\d+)/burn", path)
            if m_tr_burn:
                tid = int(m_tr_burn.group(1))
                deleted = db.delete_transfer(tid)
                if deleted:
                    transfer_bus.publish("deleted", {"ids": [tid]})
                self._send_json(200, {"ok": True, "burned": deleted})
                return

            # Create Memo Group
            if path == "/api/memo-groups":
                grp = db.create_memo_group(
                    name=body.get("name", ""),
                    icon=body.get("icon", "📁"),
                    tz=tz,
                )
                self._send_json(201, {"ok": True, "group": grp, "groups": db.list_memo_groups()})
                return

            # Create Memo
            if path == "/api/memos":
                memo = db.create_memo(body, tz=tz)
                self._send_json(201, {"ok": True, "memo": memo, "groups": db.list_memo_groups()})
                return

            # Push Memo to Telegram (including images & files)
            m_push = re.fullmatch(r"/api/memos/(\d+)/push", path)
            if m_push:
                memo_id = int(m_push.group(1))
                memo = db.get_memo_by_id(memo_id)
                if not memo:
                    self._send_json(404, {"ok": False, "error": "便签不存在"})
                    return
                sent_atts = bot_engine.send_memo_with_attachments(memo)
                db.add_log("memo", f"网页端推送便签到 Telegram: {memo['uid']} (含 {sent_atts} 个附件)", "ok", tz=tz)
                att_tip = f"（含 {sent_atts} 个附件）" if sent_atts else ""
                self._send_json(200, {"ok": True, "message": f"便签 [{memo['uid']}]{att_tip} 已发送到你的 Telegram！"})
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

            if path == "/api/transfers":
                count = db.clear_all_transfers()
                transfer_bus.publish("cleared", {})
                self._send_json(200, {"ok": True, "cleared": count})
                return

            m_tr = re.fullmatch(r"/api/transfers/(\d+)", path)
            if m_tr:
                tid = int(m_tr.group(1))
                deleted = db.delete_transfer(tid)
                if deleted:
                    transfer_bus.publish("deleted", {"ids": [tid]})
                self._send_json(200, {"ok": deleted})
                return

            m_att = re.fullmatch(r"/api/attachments/([A-Za-z0-9_-]+)", path)
            if m_att:
                deleted = db.delete_attachment(m_att.group(1))
                self._send_json(200, {"ok": deleted})
                return

            m_mgrp = re.fullmatch(r"/api/memo-groups/(\d+)", path)
            if m_mgrp:
                grp = db.update_memo_group(
                    int(m_mgrp.group(1)),
                    name=body.get("name", ""),
                    icon=body.get("icon"),
                )
                self._send_json(200, {"ok": True, "group": grp, "groups": db.list_memo_groups()})
                return

            m_mstage = re.fullmatch(r"/api/memo-stages/(\d+)", path)
            if m_mstage:
                stage = db.update_memo_stage(int(m_mstage.group(1)), body, tz=tz)
                if not stage:
                    self._send_json(404, {"ok": False, "error": "便签阶段不存在"})
                    return
                self._send_json(200, {"ok": True, "stage": stage})
                return

            m_memo = re.fullmatch(r"/api/memos/(\d+)", path)
            if m_memo:
                memo = db.update_memo(int(m_memo.group(1)), body, tz=tz)
                self._send_json(200, {"ok": True, "memo": memo, "groups": db.list_memo_groups()})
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
            if path == "/api/transfers":
                count = db.clear_all_transfers()
                transfer_bus.publish("cleared", {})
                self._send_json(200, {"ok": True, "cleared": count})
                return

            m_tr = re.fullmatch(r"/api/transfers/(\d+)", path)
            if m_tr:
                tid = int(m_tr.group(1))
                deleted = db.delete_transfer(tid)
                if deleted:
                    transfer_bus.publish("deleted", {"ids": [tid]})
                self._send_json(200, {"ok": deleted})
                return

            m_att = re.fullmatch(r"/api/attachments/([A-Za-z0-9_-]+)", path)
            if m_att:
                deleted = db.delete_attachment(m_att.group(1))
                self._send_json(200, {"ok": deleted})
                return

            m_mgrp = re.fullmatch(r"/api/memo-groups/(\d+)", path)
            if m_mgrp:
                deleted = db.delete_memo_group(int(m_mgrp.group(1)))
                self._send_json(200, {"ok": deleted, "groups": db.list_memo_groups()})
                return

            m_memo = re.fullmatch(r"/api/memos/(\d+)", path)
            if m_memo:
                deleted = db.delete_memo(int(m_memo.group(1)))
                self._send_json(200, {"ok": deleted, "groups": db.list_memo_groups()})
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


def _start_transfer_sweeper(stop_event: threading.Event):
    def _loop():
        while not stop_event.wait(25.0):
            try:
                removed = db.purge_expired_transfers()
                if removed:
                    transfer_bus.publish("deleted", {"ids": removed})
            except Exception:
                pass

    t = threading.Thread(target=_loop, daemon=True, name="transfer-expiry-sweeper")
    t.start()
    return t


def run_server():
    host = config.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(config.get("PORT", "8080"))
    except ValueError:
        port = 8080

    # Ensure event schedules are aligned on boot & clean expired transfers
    db.recalculate_all_schedules(config.get_timezone())
    db.purge_expired_transfers()

    # Start Telegram Bot long-polling & reminder scheduler threads
    bot_engine.start_background_workers()
    sweeper_stop = threading.Event()
    _start_transfer_sweeper(sweeper_stop)

    server = TeleMemoHTTPServer((host, port), TeleMemoHandler)

    # Optional native HTTPS when TLS_CERT and TLS_KEY are configured
    tls_cert = config.get("TLS_CERT", "").strip()
    tls_key = config.get("TLS_KEY", "").strip()
    scheme = "http"
    if tls_cert and tls_key and Path(tls_cert).exists() and Path(tls_key).exists():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"

    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    print("=" * 56)
    print("  🚀 TeleMemo Hub 已启动 (便签 · 极速互传 · 周期事件 · 存款)")
    print(f"  🌐 本地访问地址: {scheme}://{display_host}:{port}")
    print(f"  🤖 Telegram 账号绑定 ID: {config.get('TELEGRAM_CHAT_ID') or '未配置'}")
    print("=" * 56)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在安全关闭服务...")
    finally:
        sweeper_stop.set()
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
