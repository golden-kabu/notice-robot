#!/usr/bin/env python3
"""
FriendGuard — 好友代理流量与在线时长监控面板
零第三方依赖 (Pure Python 3.8+ Standard Library + SQLite WAL)
- 默认端口 8082（与 TeleMemo 8080、TeleProbe 8081 完美共存）
- 强哈希 PBKDF2 密码 + HttpOnly JWT Cookie 会话 + 防暴力破解锁定
- 48 位随机 X-Agent-Token 保护 Push 上报接口，并在响应中安全下发封停/放行策略
"""

import http.cookies
import json
import mimetypes
import re
import ssl
import sys
import threading
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))

from friend_monitor.config import fg_config, fg_login_guard, safe_compare
from friend_monitor.db import fg_db
from friend_monitor.scripts import build_dmit_install_command, build_dmit_uninstall_command

STATIC_DIR = BASE_DIR / "static"
COOKIE_NAME = "fg_session"
SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


class FriendGuardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FriendGuardHandler(BaseHTTPRequestHandler):
    server_version = "FriendGuard/1.0"

    def log_message(self, fmt: str, *args):
        if args and any(p in str(args[0]) for p in ("/api/dashboard", "/api/agent/push")):
            return
        sys.stdout.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if peer in ("127.0.0.1", "::1"):
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
            xri = (self.headers.get("X-Real-IP") or "").strip()
            if xri:
                return xri
        return peer

    def _is_https(self) -> bool:
        peer = self.client_address[0] if self.client_address else ""
        if peer in ("127.0.0.1", "::1"):
            if (self.headers.get("X-Forwarded-Proto") or "").lower().strip() == "https":
                return True
        return isinstance(getattr(self, "connection", None), ssl.SSLSocket)

    def _resolve_public_url(self) -> str:
        cfg_url = fg_config.get("PUBLIC_URL", "").strip().rstrip("/")
        if cfg_url:
            return cfg_url
        host_hdr = (self.headers.get("Host") or f"127.0.0.1:{fg_config.get('PORT', '8082')}").strip()
        proto = "https" if self._is_https() else "http"
        return f"{proto}://{host_hdr}"

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", SECURITY_CSP)
        if self._is_https():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _build_session_cookie(self, jwt_token: str, max_age: int = 7 * 86400) -> str:
        parts = [
            f"{COOKIE_NAME}={jwt_token}",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            f"Max-Age={max_age}",
        ]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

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

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("请求体体积超限")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _get_authenticated_user(self) -> Optional[str]:
        # 1. HttpOnly Cookie (primary browser auth)
        cookie_hdr = self.headers.get("Cookie") or ""
        if cookie_hdr:
            c = http.cookies.SimpleCookie()
            try:
                c.load(cookie_hdr)
                if COOKIE_NAME in c:
                    payload = fg_config.verify_session_jwt(c[COOKIE_NAME].value)
                    if payload:
                        return str(payload.get("sub") or "")
            except Exception:
                pass
        # 2. Optional Bearer JWT header fallback
        auth_hdr = self.headers.get("Authorization") or ""
        if auth_hdr.startswith("Bearer "):
            payload = fg_config.verify_session_jwt(auth_hdr[7:].strip())
            if payload:
                return str(payload.get("sub") or "")
        return None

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
            target = STATIC_DIR / "index.html"
            if not target.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "UI Not Found")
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

    # ---------------- GET ----------------

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            user = self._get_authenticated_user()

            if path == "/api/auth/me":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": bool(user),
                        "username": user or "",
                        "default_username": fg_config.get("ADMIN_USERNAME", "admin"),
                        "is_https": self._is_https(),
                    },
                )
                return

            if not user:
                self._send_json(401, {"ok": False, "error": "请先登录管理员账号"})
                return

            tz = fg_config.get_timezone()

            if path == "/api/dashboard":
                days_raw = (qs.get("days") or ["7"])[0]
                days = 30 if days_raw == "30" else 7
                self._send_json(200, {"ok": True, **fg_db.get_dashboard(tz=tz, days=days)})
                return

            if path == "/api/scripts":
                base_url = self._resolve_public_url()
                push_url = f"{base_url}/api/agent/push"
                tok = fg_config.get("AGENT_TOKEN", "")
                dash = fg_db.get_dashboard(tz=tz, days=7)
                node = dash["node"]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "push_url": push_url,
                        "agent_token": tok,
                        "node_id": node["node_id"],
                        "node_ip": node["node_ip"],
                        "install_script": build_dmit_install_command(
                            push_url=push_url,
                            agent_token=tok,
                            node_id=node["node_id"],
                            node_ip=node["node_ip"],
                        ),
                        "uninstall_script": build_dmit_uninstall_command(),
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "API 路径不存在"})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    # ---------------- POST ----------------

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            tz = fg_config.get_timezone()

            # 1. Agent Push Endpoint (Authenticated strictly by X-Agent-Token, NO admin cookie!)
            if path == "/api/agent/push":
                provided_tok = (self.headers.get("X-Agent-Token") or "").strip()
                expected_tok = fg_config.get("AGENT_TOKEN", "").strip()
                if not expected_tok or not provided_tok or not safe_compare(provided_tok, expected_tok):
                    fg_db.add_alert(
                        "warn",
                        "auth",
                        "拦截非法采集端上报请求",
                        f"来源 IP {self._client_ip()} 携带的 X-Agent-Token 校验失败。",
                        tz,
                    )
                    self._send_json(401, {"ok": False, "error": "Invalid X-Agent-Token"})
                    return

                body = self._read_json()
                policy_resp = fg_db.ingest_agent_push(body, tz=tz)
                self._send_json(200, policy_resp)
                return

            body = self._read_json()

            # 2. Admin Login
            if path == "/api/auth/login":
                client_ip = self._client_ip()
                locked = fg_login_guard.check_locked(client_ip)
                if locked > 0:
                    mins = max(1, (locked + 59) // 60)
                    self._send_json(
                        429, {"ok": False, "error": f"密码尝试次数过多，当前 IP 已安全锁定，请约 {mins} 分钟后再试"}
                    )
                    return

                username = str(body.get("username") or "").strip()
                password = str(body.get("password") or "")
                if fg_config.check_credentials(username, password):
                    fg_login_guard.record_success(client_ip)
                    jwt_tok = fg_config.create_session_jwt(username)
                    self._send_json(
                        200,
                        {"ok": True, "username": username, "message": "登录成功"},
                        extra_headers={"Set-Cookie": self._build_session_cookie(jwt_tok)},
                    )
                else:
                    left, lock_sec = fg_login_guard.record_failure(client_ip)
                    fg_db.add_alert(
                        "warn",
                        "auth",
                        "后台登录密码错误",
                        f"来源 IP {client_ip} 尝试登录用户 {username or '(空)'} 失败（剩余 {left} 次）。",
                        tz,
                    )
                    if lock_sec > 0:
                        self._send_json(429, {"ok": False, "error": f"连续失败已达上限，IP 已锁定 {lock_sec // 60} 分钟"})
                    else:
                        self._send_json(403, {"ok": False, "error": f"账号或密码错误，还可尝试 {left} 次"})
                return

            # 3. Admin Logout
            if path == "/api/auth/logout":
                self._send_json(
                    200,
                    {"ok": True, "message": "已安全退出登录"},
                    extra_headers={"Set-Cookie": self._build_session_cookie("", max_age=0)},
                )
                return

            # Authenticated admin actions below
            user = self._get_authenticated_user()
            if not user:
                self._send_json(401, {"ok": False, "error": "登录已失效，请重新登录"})
                return

            if path == "/api/settings/rotate-token":
                new_tok = fg_config.rotate_agent_token()
                fg_db.add_alert(
                    "warn",
                    "policy",
                    "已轮换 X-Agent-Token 采集密钥",
                    "请记得在采集端重新执行一次安装命令以更新新密钥。",
                    tz,
                )
                base_url = self._resolve_public_url()
                push_url = f"{base_url}/api/agent/push"
                node = fg_db.get_dashboard(tz=tz, days=7)["node"]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "agent_token": new_tok,
                        "install_script": build_dmit_install_command(
                            push_url=push_url,
                            agent_token=new_tok,
                            node_id=node["node_id"],
                            node_ip=node["node_ip"],
                        ),
                        "message": "X-Agent-Token 已重新生成，请同步更新采集端脚本",
                    },
                )
                return

            if path == "/api/settings/password":
                old_pwd = str(body.get("old_password") or "")
                new_pwd = str(body.get("new_password") or "").strip()
                new_user = str(body.get("username") or user).strip() or user
                if not fg_config.check_credentials(user, old_pwd):
                    self._send_json(403, {"ok": False, "error": "当前旧密码校验失败"})
                    return
                if len(new_pwd) < 6:
                    self._send_json(400, {"ok": False, "error": "新密码长度不能少于 6 位"})
                    return
                fg_config.set_admin_password(new_pwd, new_username=new_user)
                new_jwt = fg_config.create_session_jwt(new_user)
                fg_db.add_alert("info", "auth", "管理员凭据已更新", f"管理员账号 ({new_user}) 密码已修改，旧会话全部失效。", tz)
                self._send_json(
                    200,
                    {"ok": True, "username": new_user, "message": "管理员密码已更新，其他设备会话已自动下线"},
                    extra_headers={"Set-Cookie": self._build_session_cookie(new_jwt)},
                )
                return

            self._send_json(404, {"ok": False, "error": "未知 POST 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    # ---------------- PUT ----------------

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        user = self._get_authenticated_user()
        if not user:
            self._send_json(401, {"ok": False, "error": "请先登录管理员账号"})
            return

        try:
            body = self._read_json()
            tz = fg_config.get_timezone()

            m_fr = re.fullmatch(r"/api/friends/(a|b)", path)
            if m_fr:
                fkey = m_fr.group(1)
                updated = fg_db.update_friend_settings(fkey, body, tz=tz)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "friend": updated,
                        "policy": fg_db.get_desired_policy(tz=tz),
                        "message": f"已保存「{updated['display_name']}」设置",
                    },
                )
                return

            if path == "/api/node":
                node = fg_db.update_node_info(body)
                if "public_url" in body:
                    fg_config.update({"PUBLIC_URL": str(body.get("public_url") or "").strip()})
                self._send_json(200, {"ok": True, "node": node, "message": "前置节点元数据已更新"})
                return

            self._send_json(404, {"ok": False, "error": "未知 PUT 接口"})
        except ValueError as ve:
            self._send_json(400, {"ok": False, "error": str(ve)})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})

    # ---------------- DELETE ----------------

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        user = self._get_authenticated_user()
        if not user:
            self._send_json(401, {"ok": False, "error": "请先登录管理员账号"})
            return

        try:
            if path == "/api/alerts":
                fg_db.clear_alerts()
                self._send_json(200, {"ok": True, "message": "告警日志已清空"})
                return
            self._send_json(404, {"ok": False, "error": "未知 DELETE 接口"})
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": str(e)})


def _start_heartbeat_watcher(stop_event: threading.Event):
    def _loop():
        while not stop_event.wait(30.0):
            try:
                fg_db.check_heartbeat_timeout(fg_config.get_timezone())
            except Exception:
                pass

    t = threading.Thread(target=_loop, daemon=True, name="fg-heartbeat-watcher")
    t.start()
    return t


def run_server():
    host = fg_config.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(fg_config.get("PORT", "8082"))
    except ValueError:
        port = 8082

    stop_ev = threading.Event()
    _start_heartbeat_watcher(stop_ev)

    server = FriendGuardHTTPServer((host, port), FriendGuardHandler)
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    print("=" * 60)
    print("  🛡️  FriendGuard 好友代理流量与在线时长监控面板 已启动")
    print(f"  🌐 面板访问地址: http://{display_host}:{port}")
    print(f"  📡 监控前置节点: {fg_config.get('NODE_ID')} ({fg_config.get('NODE_IP')})")
    print(f"  🔑 Agent Token : {fg_config.get('AGENT_TOKEN')[:8]}... (共 {len(fg_config.get('AGENT_TOKEN'))} 位)")
    print("=" * 60)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在安全关闭 FriendGuard 服务...")
    finally:
        stop_ev.set()
        server.server_close()


def cli_print_scripts(base_url: str):
    push_url = base_url.rstrip("/") + "/api/agent/push"
    tok = fg_config.get("AGENT_TOKEN", "")
    node_id = fg_config.get("NODE_ID", "DMIT-LAX-ProTiny")
    node_ip = fg_config.get("NODE_IP", "179.253.229.194")
    print("========== ① DMIT 采集端一键安装命令 ==========")
    print(build_dmit_install_command(push_url, tok, node_id, node_ip))
    print("========== ② DMIT 采集端一键彻底卸载命令 ==========")
    print(build_dmit_uninstall_command())


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--print-scripts":
        cli_print_scripts(sys.argv[2])
    else:
        run_server()
