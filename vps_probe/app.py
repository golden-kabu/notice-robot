#!/usr/bin/env python3
"""
TeleProbe — 轻量多 VPS 探针监控面板 + Telegram 异常告警机器人
零第三方依赖 (Pure Python 3.8+ Standard Library + SQLite)
内存占用 ~22MB，默认监听 8081 端口（与 MemoRobot 8080 端口完美并存）
"""

import datetime
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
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

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))

from vps_probe.agent_template import AGENT_PY_SOURCE, build_agent_install_sh
from vps_probe.db import probe_config, probe_db
from vps_probe.monitor import monitor_engine

STATIC_DIR = BASE_DIR / "static"
LOOPBACK_IPS = frozenset({"127.0.0.1", "::1"})

PROBE_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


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


class ProbeLoginGuard:
    """Per-IP brute-force lockout for TeleProbe admin login (5 fails -> 15 min lock)."""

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


probe_login_guard = ProbeLoginGuard()


def make_admin_token(password: str) -> str:
    if not password:
        return ""
    return hmac.new(f"teleprobe-v1:{password}".encode("utf-8"), b"admin-session", hashlib.sha256).hexdigest()


def safe_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


class TeleProbeHandler(BaseHTTPRequestHandler):
    server_version = "TeleProbe/1.0"

    def log_message(self, fmt: str, *args):
        if args and any(p in str(args[0]) for p in ("/api/status", "/api/report")):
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
        self.send_header("Content-Security-Policy", PROBE_CSP)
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

    def _send_json(self, status: int, data: dict):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8"):
        raw = text.encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 5 * 1024 * 1024:
            raise ValueError("Payload too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _is_admin(self) -> bool:
        pwd = probe_config.get("ADMIN_PASSWORD", "")
        if not pwd:
            return True
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return safe_compare(auth[7:].strip(), make_admin_token(pwd))
        return False

    def _resolve_master_url(self) -> str:
        configured = probe_config.get("PUBLIC_URL", "").strip().rstrip("/")
        if configured:
            return configured
        host_hdr = (self.headers.get("Host") or f"127.0.0.1:{probe_config.get('PORT', '8081')}").strip()
        proto = "https" if self._is_https_request() else "http"
        return f"{proto}://{host_hdr}"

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
            target = (static_root / "index.html").resolve()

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

    # ---------------- GET ----------------

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # Token-gated agent download endpoints (hide probe fingerprint from scanners)
        if path == "/agent.py":
            tok = (qs.get("token") or [""])[0].strip()
            if not tok or not probe_db.get_node_by_token(tok):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_text(200, AGENT_PY_SOURCE, "text/x-python; charset=utf-8")
            return

        if path == "/agent.sh":
            tok = (qs.get("token") or [""])[0].strip()
            node = probe_db.get_node_by_token(tok)
            if not node:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            script = build_agent_install_sh(self._resolve_master_url(), tok)
            self._send_text(200, script, "text/x-shellscript; charset=utf-8")
            return

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            is_adm = self._is_admin()
            has_pwd = bool(probe_config.get("ADMIN_PASSWORD", ""))
            pub_view = probe_config.get("PUBLIC_VIEW", "0") == "1"

            if path == "/api/auth/status":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "has_password": has_pwd,
                        "public_view": pub_view,
                        "is_admin": is_adm,
                    },
                )
                return

            if path == "/api/status":
                if not pub_view and not is_adm:
                    self._send_json(401, {"ok": False, "error": "该探针面板已设为私密模式，请先输入管理密码"})
                    return
                tz = probe_config.get_timezone()
                nodes = probe_db.list_nodes(include_secrets=is_adm)
                now_ts = int(time.time())
                mute_until = probe_db.get_mute_until()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "is_admin": is_adm,
                        "has_password": has_pwd,
                        "public_view": pub_view,
                        "server_time": datetime.datetime.now(tz=tz).strftime("%Y-%m-%d %H:%M:%S"),
                        "mute_remaining_sec": max(0, mute_until - now_ts),
                        "bot_status": monitor_engine.get_bot_status(refresh=False) if is_adm else None,
                        "nodes": nodes,
                    },
                )
                return

            # Admin-only GET endpoints below
            if not is_adm:
                self._send_json(401, {"ok": False, "error": "需要管理员密码验证"})
                return

            m_inst = re.fullmatch(r"/api/nodes/(\d+)/install", path)
            if m_inst:
                node = probe_db.get_node(int(m_inst.group(1)), include_secrets=True)
                if not node:
                    self._send_json(404, {"ok": False, "error": "节点不存在"})
                    return
                m_url = self._resolve_master_url()
                tok = node["node_token"]
                install_cmd = f'curl -fsSL "{m_url}/agent.sh?token={tok}" | bash'
                uninstall_cmd = f'curl -fsSL "{m_url}/agent.sh?token={tok}" | bash -s -- uninstall'
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "node_name": node["name"],
                        "master_url": m_url,
                        "install_cmd": install_cmd,
                        "uninstall_cmd": uninstall_cmd,
                    },
                )
                return

            if path == "/api/settings":
                cfg_all = probe_config.get_all()
                cfg_safe = dict(cfg_all)
                cfg_safe.pop("ADMIN_PASSWORD", None)
                cfg_safe["has_password"] = has_pwd
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "settings": cfg_safe,
                        "bot_status": monitor_engine.get_bot_status(refresh=False),
                        "alert_logs": probe_db.list_alert_logs(limit=30),
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "未知接口"})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    # ---------------- POST ----------------

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()

            # Remote Agent Heartbeat Report (authenticated via X-Node-Token)
            if path == "/api/report":
                tok = (self.headers.get("X-Node-Token") or body.get("token") or "").strip()
                node = probe_db.get_node_by_token(tok)
                if not node:
                    self._send_json(403, {"ok": False, "error": "Invalid node token"})
                    return
                updated = probe_db.record_agent_metrics(node["id"], body, tz=probe_config.get_timezone())
                if updated:
                    monitor_engine.evaluate_node_after_report(updated)
                self._send_json(200, {"ok": True})
                return

            if path == "/api/auth/login":
                pwd = probe_config.get("ADMIN_PASSWORD", "")
                if not pwd:
                    self._send_json(200, {"ok": True, "token": ""})
                    return
                client_ip = self._client_ip()
                locked_rem = probe_login_guard.check_locked(client_ip)
                if locked_rem > 0:
                    mins = max(1, (locked_rem + 59) // 60)
                    self._send_json(
                        429,
                        {"ok": False, "error": f"密码尝试次数过多，当前 IP 已安全锁定约 {mins} 分钟"},
                    )
                    return
                if safe_compare(str(body.get("password") or ""), pwd):
                    probe_login_guard.record_success(client_ip)
                    self._send_json(200, {"ok": True, "token": make_admin_token(pwd)})
                else:
                    left, lock_sec = probe_login_guard.record_failure(client_ip)
                    if lock_sec > 0:
                        self._send_json(
                            429,
                            {"ok": False, "error": f"连续失败已达上限，当前 IP 已锁定 {lock_sec // 60} 分钟"},
                        )
                    else:
                        self._send_json(403, {"ok": False, "error": f"管理员密码错误，还可尝试 {left} 次"})
                return

            if not self._is_admin():
                self._send_json(401, {"ok": False, "error": "需要管理员权限"})
                return

            if path == "/api/nodes":
                node = probe_db.create_node(body, tz=probe_config.get_timezone())
                if node["probe_mode"] in ("tcp", "http") or node.get("target_host"):
                    monitor_engine.trigger_async_check(node["id"])
                self._send_json(201, {"ok": True, "node": node})
                return

            m_chk = re.fullmatch(r"/api/nodes/(\d+)/check", path)
            if m_chk:
                node = probe_db.get_node(int(m_chk.group(1)), include_secrets=True)
                if not node:
                    self._send_json(404, {"ok": False, "error": "节点不存在"})
                    return
                checked = monitor_engine.check_single_active_node(node, immediate=True) or node
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "is_online": bool(checked.get("is_online")),
                        "ping_ms": checked.get("ping_ms", 0),
                        "last_error": checked.get("last_error", ""),
                    },
                )
                return

            if path == "/api/mute":
                mins = int(body.get("minutes") or 0)
                if mins <= 0:
                    probe_db.set_mute_until(0)
                    self._send_json(200, {"ok": True, "message": "已恢复全部异常告警通知"})
                else:
                    probe_db.set_mute_until(int(time.time()) + mins * 60)
                    self._send_json(200, {"ok": True, "message": f"已暂停异常告警 {mins} 分钟"})
                return

            if path == "/api/settings":
                allowed_keys = (
                    "PROBE_BOT_TOKEN",
                    "OWNER_CHAT_ID",
                    "PUBLIC_VIEW",
                    "PUBLIC_URL",
                    "TZ_OFFSET",
                    "TELEGRAM_PROXY",
                    "OFFLINE_SECONDS",
                    "ALERT_CPU_PCT",
                    "ALERT_MEM_PCT",
                    "ALERT_DISK_PCT",
                    "ALERT_TRAFFIC_PCT",
                    "ALERT_COOLDOWN_MIN",
                )
                updates = {k: str(body[k]).strip() for k in allowed_keys if k in body}
                if body.get("update_password"):
                    updates["ADMIN_PASSWORD"] = str(body.get("ADMIN_PASSWORD") or "").strip()

                old_tok = probe_config.get("PROBE_BOT_TOKEN")
                probe_config.update(updates)
                if updates.get("PROBE_BOT_TOKEN", old_tok) != old_tok or "TELEGRAM_PROXY" in updates:
                    monitor_engine.reset_bot_cache()

                new_pwd = probe_config.get("ADMIN_PASSWORD", "")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "探针与告警配置已保存生效！",
                        "admin_token": make_admin_token(new_pwd) if new_pwd else "",
                        "bot_status": monitor_engine.get_bot_status(refresh=True),
                    },
                )
                return

            if path == "/api/test-tg":
                monitor_engine.send_owner_msg(
                    "🎉 <b>TeleProbe 探针告警通知测试成功！</b>\n"
                    "当你的任意 VPS 离线、恢复或资源/流量超阈值时，将第一时间在此通知你。\n"
                    "💡 发送 /status 可随时在聊天窗查看所有小鸡实时状态！"
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "测试告警消息已发送到你的 Telegram！",
                        "bot_status": monitor_engine.get_bot_status(refresh=True),
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "未知 POST 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    # ---------------- PUT & DELETE ----------------

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self._is_admin():
            self._send_json(401, {"ok": False, "error": "需要管理员权限"})
            return
        try:
            body = self._read_json()
            m_node = re.fullmatch(r"/api/nodes/(\d+)", parsed.path)
            if m_node:
                node = probe_db.update_node(int(m_node.group(1)), body)
                if node["probe_mode"] in ("tcp", "http") or node.get("target_host"):
                    monitor_engine.trigger_async_check(node["id"])
                self._send_json(200, {"ok": True, "node": node})
                return
            self._send_json(404, {"ok": False, "error": "未知 PUT 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self._is_admin():
            self._send_json(401, {"ok": False, "error": "需要管理员权限"})
            return
        try:
            m_node = re.fullmatch(r"/api/nodes/(\d+)", parsed.path)
            if m_node:
                ok = probe_db.delete_node(int(m_node.group(1)))
                self._send_json(200, {"ok": ok})
                return
            self._send_json(404, {"ok": False, "error": "未知 DELETE 接口"})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})


def run_server():
    host = probe_config.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(probe_config.get("PORT", "8081"))
    except ValueError:
        port = 8081

    monitor_engine.start()
    server = ThreadingHTTPServer((host, port), TeleProbeHandler)
    disp = "127.0.0.1" if host == "0.0.0.0" else host
    print("=" * 56)
    print("  📡 TeleProbe VPS 探针监控面板已启动")
    print(f"  🌐 访问地址: http://{disp}:{port}")
    print("=" * 56)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor_engine.stop()
        server.server_close()


if __name__ == "__main__":
    run_server()
