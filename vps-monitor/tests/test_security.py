#!/usr/bin/env python3
"""
Automated Security & Acceptance Verification Suite for `vps-monitor/`.
Strictly uses a local temporary folder under `vps-monitor/_tmp_test` (never touches C:).
"""

import ast
import datetime
import http.client
import importlib.util
import io
import ipaddress
import json
import re
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
AGENT_PATH = PROJECT_DIR / "agent" / "agent.py"
SERVER_PATH = PROJECT_DIR / "server" / "server.py"
STATIC_DIR = PROJECT_DIR / "server" / "static"
TMP_DIR = PROJECT_DIR / "_tmp_test"

MEMO_WORD_RE = re.compile(r"(?<![a-z])memo(?![a-z])")
JS_TOKEN_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/)'
)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DummySocket:
    def __init__(self, raw_request: bytes):
        self._in = io.BytesIO(raw_request)
        self._out = io.BytesIO()
        self.timeout_set = None

    def settimeout(self, timeout):
        self.timeout_set = timeout

    def makefile(self, mode, *args, **kwargs):
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes):
        self._out.write(data)

    def close(self):
        pass


class DummyTLSSocket(DummySocket):
    """In-process TLS socket stub that satisfies isinstance(..., ssl.SSLSocket) without a real network socket."""

    @property
    def __class__(self):
        return ssl.SSLSocket

    def cipher(self):
        return ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256)


def send_http(
    server_mod,
    server_obj,
    method: str,
    path: str,
    body: bytes = b"",
    headers=None,
    peer_ip: str = "127.0.0.1",
    is_tls: bool = True,
):
    if headers is None:
        hdr_items = []
    elif isinstance(headers, dict):
        hdr_items = list(headers.items())
    else:
        hdr_items = list(headers)

    has_cl = any(k.lower() == "content-length" for k, _ in hdr_items)
    if body and not has_cl:
        hdr_items.append(("Content-Length", str(len(body))))

    lines = [f"{method} {path} HTTP/1.1", "Host: monitor.local:8443"]
    for k, v in hdr_items:
        lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body

    sock = DummyTLSSocket(raw_req) if is_tls else DummySocket(raw_req)
    server_mod.MonitorHandler(sock, (peer_ip, 51234), server_obj)
    assert sock.timeout_set == 15, f"Expected handler socket timeout=15, got {sock.timeout_set!r}"

    raw_resp = sock._out.getvalue()
    head_b, _, body_b = raw_resp.partition(b"\r\n\r\n")
    head_lines = head_b.decode("iso-8859-1").split("\r\n")
    status = int(head_lines[0].split()[1])
    resp_hdrs = {}
    for ln in head_lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            resp_hdrs[k.strip().lower()] = v.strip()
    return status, resp_hdrs, body_b


def assert_strict_security_headers(server_mod, hdrs: dict):
    assert hdrs.get("content-security-policy") == server_mod.SECURITY_CSP, (
        f"CSP mismatch: {hdrs.get('content-security-policy')!r}"
    )
    assert hdrs.get("x-frame-options") == "DENY"
    assert hdrs.get("x-content-type-options") == "nosniff"
    assert hdrs.get("referrer-policy") == "no-referrer"
    assert "max-age=31536000" in (hdrs.get("strict-transport-security") or "")
    assert "geolocation=()" in (hdrs.get("permissions-policy") or "")
    assert hdrs.get("x-robots-tag") == "noindex, nofollow, noarchive"


def _collect_target_names(target) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_collect_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_collect_target_names(target.value))
    return names


def audit_no_urlopen_body_read(tree: ast.AST):
    """
    AST verifier forbidding read/readline/readlines/readinto on any response returned by
    urllib.request.urlopen (regardless of variable name), while permitting read-only open() file reads.
    """
    urlopen_funcs = {"urlopen"}
    urllib_req_aliases = {"urllib.request"}
    urllib_aliases = {"urllib"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                asname = alias.asname or alias.name
                if alias.name == "urllib.request":
                    urllib_req_aliases.add(asname)
                elif alias.name == "urllib":
                    urllib_aliases.add(asname)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                asname = alias.asname or alias.name
                if mod == "urllib.request" and alias.name == "urlopen":
                    urlopen_funcs.add(asname)
                elif mod == "urllib" and alias.name == "request":
                    urllib_req_aliases.add(asname)

    def attr_chain(node: ast.AST) -> str:
        parts = []
        cur = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
        return ""

    def is_urlopen_call(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Name) and node.func.id in urlopen_funcs:
            return True
        chain = attr_chain(node.func)
        if not chain:
            return False
        for req_mod in urllib_req_aliases:
            if chain == f"{req_mod}.urlopen":
                return True
        for u_mod in urllib_aliases:
            if chain == f"{u_mod}.request.urlopen":
                return True
        return False

    forbidden_methods = {"read", "readline", "readlines", "readinto"}

    def check_block(stmts: list[ast.stmt], tainted: set[str]):
        local_tainted = set(tainted)

        def expr_is_tainted(expr: ast.AST) -> bool:
            if is_urlopen_call(expr):
                return True
            if isinstance(expr, ast.Name) and expr.id in local_tainted:
                return True
            if isinstance(expr, ast.NamedExpr):
                if expr_is_tainted(expr.value):
                    local_tainted.update(_collect_target_names(expr.target))
                    return True
            return False

        def scan_expr(expr: ast.AST):
            for sub in ast.walk(expr):
                if isinstance(sub, ast.NamedExpr) and expr_is_tainted(sub.value):
                    local_tainted.update(_collect_target_names(sub.target))
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                    if sub.func.attr in forbidden_methods:
                        recv = sub.func.value
                        if is_urlopen_call(recv) or (isinstance(recv, ast.Name) and recv.id in local_tainted):
                            raise AssertionError(
                                f"Agent must NEVER read HTTP response body via .{sub.func.attr}() on urlopen response!"
                            )

        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_block(stmt.body, set())
                continue
            if isinstance(stmt, ast.ClassDef):
                check_block(stmt.body, set())
                continue
            if isinstance(stmt, ast.With):
                with_tainted = set(local_tainted)
                for item in stmt.items:
                    scan_expr(item.context_expr)
                    if item.optional_vars is not None:
                        bound = _collect_target_names(item.optional_vars)
                        if expr_is_tainted(item.context_expr):
                            with_tainted.update(bound)
                        else:
                            with_tainted.difference_update(bound)
                check_block(stmt.body, with_tainted)
                continue
            if isinstance(stmt, ast.Assign):
                scan_expr(stmt.value)
                is_t = expr_is_tainted(stmt.value)
                for tgt in stmt.targets:
                    names = _collect_target_names(tgt)
                    if is_t:
                        local_tainted.update(names)
                    else:
                        local_tainted.difference_update(names)
                continue
            if isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    scan_expr(stmt.value)
                    names = _collect_target_names(stmt.target)
                    if expr_is_tainted(stmt.value):
                        local_tainted.update(names)
                    else:
                        local_tainted.difference_update(names)
                continue
            if isinstance(stmt, ast.If):
                scan_expr(stmt.test)
                check_block(stmt.body, local_tainted)
                check_block(stmt.orelse, local_tainted)
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                scan_expr(stmt.iter)
                check_block(stmt.body, local_tainted)
                check_block(stmt.orelse, local_tainted)
                continue
            if isinstance(stmt, ast.While):
                scan_expr(stmt.test)
                check_block(stmt.body, local_tainted)
                check_block(stmt.orelse, local_tainted)
                continue
            if isinstance(stmt, ast.Try):
                check_block(stmt.body, local_tainted)
                for h in stmt.handlers:
                    check_block(h.body, local_tainted)
                check_block(stmt.orelse, local_tainted)
                check_block(stmt.finalbody, local_tainted)
                continue
            scan_expr(stmt)

    check_block(tree.body, set())


def strip_comments(txt: str, kind: str) -> str:
    if kind == "html":
        return re.sub(r"<!--[\s\S]*?-->", " ", txt)
    if kind == "css":
        return re.sub(r"/\*[\s\S]*?\*/", " ", txt)
    if kind == "js":
        def repl(m):
            tok = m.group(0)
            if tok.startswith("//") or tok.startswith("/*"):
                return " "
            return tok
        return JS_TOKEN_RE.sub(repl, txt)
    return txt


def assert_no_external_urls(fname: str, raw_txt: str, kind: str):
    cleaned = strip_comments(raw_txt, kind)
    patterns = [
        (r'(?:src|href|action)\s*=\s*["\'](?:https?|wss?)://', "External resource link"),
        (r'url\(\s*["\']?(?:https?|wss?)://', "Remote CSS url()"),
        (r'\bfetch\s*\(\s*["\'`](?:https?|wss?)://', "External fetch() URL"),
        (r'\.open\s*\(\s*["\'`][^"\'`]+["\'`]\s*,\s*["\'`](?:https?|wss?)://', "External XMLHttpRequest.open() URL"),
        (r'\bnew\s+WebSocket\s*\(\s*["\'`](?:https?|wss?)://', "External WebSocket URL"),
    ]
    for pat, label in patterns:
        assert not re.search(pat, cleaned, re.I), f"{label} found in {fname}"
    if kind == "css":
        assert not re.search(r"@import\b", cleaned, re.I), f"External @import found in {fname}"


def test_agent_static_security_audit():
    print("[1/9] Auditing agent/agent.py AST, urlopen body-read guard, read-only open modes & keywords...")
    src = AGENT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(AGENT_PATH))

    allowed_imports = {"json", "os", "ssl", "sys", "time", "urllib", "urllib.error", "urllib.parse", "urllib.request"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed_imports, f"Forbidden import in agent.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod in allowed_imports, f"Forbidden from-import in agent.py: {mod}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                mode_arg = None
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    mode_arg = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                        mode_arg = kw.value.value
                assert mode_arg in (None, "r", "rb"), f"Non-readonly open() mode in agent.py: {mode_arg}"
            if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec", "compile", "__import__"):
                raise AssertionError(f"Forbidden builtin call in agent.py: {node.func.id}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("bind", "listen", "accept"):
                raise AssertionError(f"Forbidden socket listen method in agent.py: {node.func.attr}")

    # AST urlopen body-read verification + positive/negative self-tests
    audit_no_urlopen_body_read(tree)
    bad_snippets = [
        "import urllib.request\nwith urllib.request.urlopen(req) as r:\n    data = r.read()\n",
        "import urllib.request as ur\nans = ur.urlopen(req)\nans.readlines()\n",
        "from urllib.request import urlopen as uo\n_ = uo(req).readline()\n",
        "import urllib.request\nx = urllib.request.urlopen(req)\ny = x\ny.read()\n",
    ]
    for snippet in bad_snippets:
        caught = False
        try:
            audit_no_urlopen_body_read(ast.parse(snippet))
        except AssertionError:
            caught = True
        assert caught, f"AST urlopen audit failed to catch snippet: {snippet!r}"
    good_snippet = (
        "import urllib.request\n"
        "with open('/proc/stat', 'r') as fh:\n"
        "    _ = fh.read()\n"
        "with urllib.request.urlopen(req) as r:\n"
        "    _ = r.status\n"
    )
    audit_no_urlopen_body_read(ast.parse(good_snippet))

    # Keyword audit including improved memo boundary regex self-tests
    for should_match in ("memo", "memo_uid", "node_memo", "memo1", "get_memo_data"):
        assert MEMO_WORD_RE.search(should_match), f"MEMO_WORD_RE must catch {should_match!r}"
    for should_allow in ("read_memory", "memory", "meminfo", "memorize"):
        assert not MEMO_WORD_RE.search(should_allow), f"MEMO_WORD_RE false-positived on {should_allow!r}"

    forbidden_terms = [
        "exec", "shell", "os/exec", "child_process", "subprocess", "popen",
        "vnstat", "iftop", "tcpdump", "nethogs",
        "theme", "gold", "quota", "layout", "memo_uid", "expire", "remark",
    ]
    lower_src = src.lower()
    for term in forbidden_terms:
        assert term not in lower_src, f"Forbidden term '{term}' found in agent.py!"
    assert not MEMO_WORD_RE.search(lower_src), "Forbidden word 'memo' found in agent.py!"
    print("   OK")


def test_runtime_non_root_and_agent_guards():
    print("[2/9] Testing Agent & Server non-root UID refusal and Agent plaintext HTTP rejection...")
    agent_mod = load_module("vps_mon_agent", AGENT_PATH)
    server_mod = load_module("vps_mon_server_guard", SERVER_PATH)

    orig_agent_geteuid = getattr(agent_mod.os, "geteuid", None)
    orig_srv_geteuid = getattr(server_mod.os, "geteuid", None)
    try:
        # Agent refuses UID 0
        agent_mod.os.geteuid = lambda: 0
        exited = False
        try:
            agent_mod.validate_runtime({"server_url": "https://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        except SystemExit as se:
            exited = se.code != 0
        assert exited, "Agent MUST refuse to run as root (UID 0)!"

        # Agent refuses plaintext HTTP
        agent_mod.os.geteuid = lambda: 1001
        exited_http = False
        try:
            agent_mod.validate_runtime({"server_url": "http://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        except SystemExit as se:
            exited_http = se.code != 0
        assert exited_http, "Agent MUST reject plaintext http:// SERVER_URL!"

        # Agent accepts non-root HTTPS with CERT_REQUIRED & hostname verification
        ctx = agent_mod.validate_runtime({"server_url": "https://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        assert ctx.verify_mode == agent_mod.ssl.CERT_REQUIRED and ctx.check_hostname is True

        # Server ensure_non_root refuses UID 0 and accepts non-root UID
        server_mod.os.geteuid = lambda: 0
        srv_exited = False
        try:
            server_mod.ensure_non_root()
        except SystemExit as se:
            srv_exited = se.code != 0
        assert srv_exited, "Server ensure_non_root() MUST refuse UID 0!"

        server_mod.os.geteuid = lambda: 1002
        server_mod.ensure_non_root()
    finally:
        if orig_agent_geteuid is None:
            if hasattr(agent_mod.os, "geteuid"):
                delattr(agent_mod.os, "geteuid")
        else:
            agent_mod.os.geteuid = orig_agent_geteuid
        if orig_srv_geteuid is None:
            if hasattr(server_mod.os, "geteuid"):
                delattr(server_mod.os, "geteuid")
        else:
            server_mod.os.geteuid = orig_srv_geteuid
    print("   OK")


def make_fake_server(server_mod, cfg: dict, db_name: str):
    store = server_mod.MonitorStore(TMP_DIR / db_name)

    class FakeServer:
        pass

    srv = FakeServer()
    srv.cfg = cfg
    srv.store = store
    srv.sessions = server_mod.SessionManager()
    srv.login_guard = server_mod.LoginGuard()
    return srv


def test_server_config_plaintext_whitelist_and_ingest():
    print("[3/9] Testing config validation, plaintext HTTP refusal, admin IP whitelist & exact 204 ingest...")
    server_mod = load_module("vps_mon_server", SERVER_PATH)
    admin_hash = server_mod.hash_password("SuperStrong#Pass2026")
    agent_token = "9" * 64

    cert_file = TMP_DIR / "dummy_server.crt"
    key_file = TMP_DIR / "dummy_server.key"
    cert_file.write_text("placeholder-cert", encoding="utf-8")
    key_file.write_text("placeholder-key", encoding="utf-8")

    base_env = {
        "BIND_HOST": "0.0.0.0",
        "BIND_PORT": "8443",
        "TLS_CERT_FILE": str(cert_file),
        "TLS_KEY_FILE": str(key_file),
        "TRUST_LOCAL_TLS_PROXY": "0",
        "ADMIN_ALLOWED_IPS": "",
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD_HASH": admin_hash,
        "AGENT_TOKEN": agent_token,
        "DATA_DIR": str(TMP_DIR),
        "OFFLINE_THRESHOLD_SEC": "120",
    }

    # 1. Refuse startup without TLS on 0.0.0.0
    no_tls_cfg = server_mod.load_server_config({**base_env, "TLS_CERT_FILE": "", "TLS_KEY_FILE": ""})
    try:
        server_mod.validate_server_config(no_tls_cfg)
        raise AssertionError("Server MUST refuse starting on 0.0.0.0 without TLS files!")
    except ValueError:
        pass

    # 2. Refuse port 8080 and invalid ports
    for bad_port in ("8080", "0", "70000", "notaport"):
        bad_cfg = server_mod.load_server_config({**base_env, "BIND_PORT": bad_port})
        try:
            server_mod.validate_server_config(bad_cfg)
            raise AssertionError(f"Server MUST reject BIND_PORT={bad_port!r}")
        except ValueError:
            pass

    # 3. Refuse invalid / CIDR / wildcard / unspecified ADMIN_ALLOWED_IPS
    for bad_ips in ("10.0.0.0/8", "*", "0.0.0.0", "::", "0.0.0.0/0", "1.2.3.4,", ",127.0.0.1", "bad-ip", "2001:db8::/32"):
        bad_cfg = server_mod.load_server_config({**base_env, "ADMIN_ALLOWED_IPS": bad_ips})
        try:
            server_mod.validate_server_config(bad_cfg)
            raise AssertionError(f"Server MUST reject ADMIN_ALLOWED_IPS={bad_ips!r}")
        except ValueError:
            pass

    # 4. Normalization compatibility with ::ffff:127.0.0.1 & IPv6
    norm_cfg = server_mod.load_server_config({**base_env, "ADMIN_ALLOWED_IPS": "::ffff:127.0.0.1, 203.0.113.10, 2001:0db8::1"})
    server_mod.validate_server_config(norm_cfg)
    assert norm_cfg["admin_allowed_ips"] == frozenset({"127.0.0.1", "203.0.113.10", "2001:db8::1"})

    # 5. Conservative default server: BIND_HOST=0.0.0.0, BIND_PORT=8443, ADMIN_ALLOWED_IPS="", TRUST_LOCAL_TLS_PROXY=0
    cfg = server_mod.load_server_config(base_env)
    server_mod.validate_server_config(cfg)
    assert cfg["admin_allowed_ips"] == frozenset({"127.0.0.1", "::1"})
    srv = make_fake_server(server_mod, cfg, "monitor.db")

    # 6. Plaintext HTTP requests to 8443 MUST return 400 empty body (never admin HTML)
    for method, path, hdrs in (
        ("GET", "/", {}),
        ("GET", "/", {"X-Forwarded-Proto": "https"}),
        ("POST", "/api/v1/login", {"Content-Type": "application/json"}),
        ("POST", "/api/v1/ingest", {"X-Agent-Token": agent_token}),
    ):
        st, _, body = send_http(server_mod, srv, method, path, b"{}", hdrs, peer_ip="127.0.0.1", is_tls=False)
        assert st == 400 and body == b"", f"Plaintext {method} {path} must return 400 empty body, got {st} {body!r}"

    # 7. Non-whitelisted peer IP rejected with 403 empty body + strict security headers on ALL non-ingest paths
    ext_ip = "198.51.100.25"
    for method, path, extra_hdrs in (
        ("GET", "/", {}),
        ("GET", "/static/app.js", {}),
        ("GET", "/api/v1/session", {}),
        ("GET", "/api/v1/state", {}),
        ("GET", "/api/v1/ingest", {}),
        ("POST", "/api/v1/login", {"Content-Type": "application/json"}),
        ("POST", "/api/v1/ingest/extra", {"X-Agent-Token": agent_token}),
        ("PUT", "/api/v1/theme", {"Content-Type": "application/json"}),
        ("DELETE", "/api/v1/nodes/nuyek-01", {}),
        ("GET", "/", {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}),
    ):
        st, hdrs, body = send_http(server_mod, srv, method, path, b"{}", extra_hdrs, peer_ip=ext_ip, is_tls=True)
        assert st == 403 and body == b"", f"External {method} {path} must return 403 empty body, got {st} {body!r}"
        assert_strict_security_headers(server_mod, hdrs)

    # 8. Direct loopback peers (127.0.0.1, ::1, ::ffff:127.0.0.1) allowed on admin page over direct TLS
    for lp in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        st, hdrs, body = send_http(server_mod, srv, "GET", "/", peer_ip=lp, is_tls=True)
        assert st == 200 and b"<!DOCTYPE html>" in body, f"Loopback {lp} should access panel, got {st}"
        assert_strict_security_headers(server_mod, hdrs)

    # 9. Exact POST /api/v1/ingest from external peer IP allowed with valid token -> 204 zero body
    st, _, body = send_http(server_mod, srv, "POST", "/api/v1/ingest", b"{}", {"X-Agent-Token": "wrong"}, peer_ip=ext_ip, is_tls=True)
    assert st == 401 and body == b""

    sample1 = {
        "node_id": "nuyek-01",
        "hostname": "nuyek-prod",
        "uptime_sec": 86400,
        "interval_sec": 30,
        "cpu_pct": 12.5,
        "mem_total_bytes": 2 * 1024 ** 3,
        "mem_used_bytes": 512 * 1024 ** 2,
        "mem_pct": 25.0,
        "disk_total_bytes": 25 * 1024 ** 3,
        "disk_used_bytes": 5 * 1024 ** 3,
        "disk_pct": 20.0,
        "rx_bps": 100000.0,
        "tx_bps": 50000.0,
        "ifaces": ["eth0"],
    }
    st, _, body = send_http(
        server_mod, srv, "POST", "/api/v1/ingest",
        json.dumps(sample1).encode("utf-8"),
        {"Content-Type": "application/json", "X-Agent-Token": agent_token},
        peer_ip=ext_ip,
        is_tls=True,
    )
    assert st == 204 and body == b"", f"Agent ingest MUST return 204 empty body, got {st} {body!r}"

    t1 = srv.store.latest_metrics["nuyek-01"]["received_ts"]
    srv.store.ingest_sample(sample1, now_ts=t1 + 30.0)
    state = srv.store.get_panel_state(120, now_ts=t1 + 35.0)
    node = state["nodes"][0]
    assert node["online"] is True
    assert node["monthly_rx_bytes"] == 6_000_000
    assert node["monthly_tx_bytes"] == 3_000_000
    assert node["cycle_rx_bytes"] == 6_000_000
    print("   OK")
    return server_mod, srv, base_env


def test_local_proxy_bypass_protection(server_mod, default_srv, base_env):
    print("[4/9] Testing same-host proxy bypass defense (default OFF + right-to-left XFF when ON)...")
    # A. Default TRUST_LOCAL_TLS_PROXY=0: loopback peer carrying ANY proxy header MUST be rejected 403 empty body
    for lp, hdrs in (
        ("127.0.0.1", {"X-Forwarded-For": "203.0.113.5"}),
        ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
        ("127.0.0.1", {"X-Real-IP": "127.0.0.1"}),
        ("::1", {"Forwarded": "for=127.0.0.1"}),
        ("::ffff:127.0.0.1", {"X-Forwarded-Proto": "https"}),
        ("127.0.0.1", {"Via": "1.1 caddy"}),
    ):
        st, resp_hdrs, body = send_http(server_mod, default_srv, "GET", "/", headers=hdrs, peer_ip=lp, is_tls=True)
        assert st == 403 and body == b"", f"Default mode must reject loopback {lp} with {hdrs}, got {st} {body!r}"
        assert_strict_security_headers(server_mod, resp_hdrs)

    # B. Explicit TRUST_LOCAL_TLS_PROXY=1 with ADMIN_ALLOWED_IPS=203.0.113.10
    proxy_cfg = server_mod.load_server_config({
        **base_env,
        "BIND_HOST": "127.0.0.1",
        "TLS_CERT_FILE": "",
        "TLS_KEY_FILE": "",
        "TRUST_LOCAL_TLS_PROXY": "1",
        "ADMIN_ALLOWED_IPS": "203.0.113.10",
    })
    server_mod.validate_server_config(proxy_cfg)
    proxy_srv = make_fake_server(server_mod, proxy_cfg, "monitor_proxy.db")

    # External peer cannot spoof XFF even when TRUST_LOCAL_TLS_PROXY=1
    st, _, body = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
        peer_ip="198.51.100.99",
        is_tls=True,
    )
    assert st == 403 and body == b""

    # Spoofed leftmost XFF rejected: right-to-left picks 198.51.100.99 -> 403
    st, _, body = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10, 198.51.100.99"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 403 and body == b""

    # Duplicate X-Forwarded-For headers: right-to-left picks rightmost 198.51.100.99 -> 403
    st, _, body = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers=[
            ("X-Forwarded-Proto", "https"),
            ("X-Forwarded-For", "203.0.113.10"),
            ("X-Forwarded-For", "198.51.100.99"),
        ],
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 403 and body == b""

    # Missing client IP header alongside X-Forwarded-Proto -> fail closed 403
    st, _, body = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 403 and body == b""

    # Valid right-to-left XFF skipping trusted loopback hop -> 200
    st, _, _ = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.99, 203.0.113.10, 127.0.0.1"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 200

    # Valid IPv4-mapped IPv6 in XFF via ::1 local hop -> 200
    st, _, _ = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "::ffff:203.0.113.10, ::1"},
        peer_ip="::1",
        is_tls=False,
    )
    assert st == 200

    # X-Real-IP fallback works for exact allowed IP and rejects non-allowed IP
    st, _, _ = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Real-IP": "203.0.113.10"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 200
    st, _, body = send_http(
        server_mod, proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Real-IP": "198.51.100.99"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 403 and body == b""

    # C. Direct-TLS backend + TRUST_LOCAL_TLS_PROXY=1 (e.g. Caddy/Nginx -> https://127.0.0.1:8443 while Agents use 0.0.0.0:8443)
    tls_proxy_cfg = server_mod.load_server_config({
        **base_env,
        "BIND_HOST": "0.0.0.0",
        "TRUST_LOCAL_TLS_PROXY": "1",
        "ADMIN_ALLOWED_IPS": "203.0.113.10",
    })
    server_mod.validate_server_config(tls_proxy_cfg)
    tls_proxy_srv = make_fake_server(server_mod, tls_proxy_cfg, "monitor_tls_proxy.db")

    # Plaintext MUST still be refused when TLS certs are configured, even from 127.0.0.1 + X-Forwarded-Proto: https
    st, _, body = send_http(
        server_mod, tls_proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
        peer_ip="127.0.0.1",
        is_tls=False,
    )
    assert st == 400 and body == b""

    # Direct TLS from local proxy with valid right-to-left XFF -> 200
    st, _, _ = send_http(
        server_mod, tls_proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-For": "198.51.100.9, 203.0.113.10"},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 200

    # Spoofed leftmost XFF over direct TLS -> 403
    st, _, body = send_http(
        server_mod, tls_proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-For": "203.0.113.10, 198.51.100.9"},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 403 and body == b""

    # Remote external peer spoofing XFF over direct TLS -> 403
    st, _, body = send_http(
        server_mod, tls_proxy_srv, "GET", "/api/v1/session",
        headers={"X-Forwarded-For": "203.0.113.10"},
        peer_ip="198.51.100.9",
        is_tls=True,
    )
    assert st == 403 and body == b""
    print("   OK")


def test_admin_auth_cookie_csrf_and_persistence(server_mod, srv):
    print("[5/9] Testing Admin Auth, HttpOnly+Secure+SameSite=Strict Cookie, Lockout, CSRF & SQLite persistence...")
    # Unauthenticated state request blocked (direct TLS loopback, no proxy headers)
    st, hdrs, _ = send_http(server_mod, srv, "GET", "/api/v1/state", peer_ip="127.0.0.1", is_tls=True)
    assert st == 401
    assert_strict_security_headers(server_mod, hdrs)

    # 5 bad logins from ::1 -> 429 lockout (without X-Forwarded-For)
    for i in range(4):
        st, _, _ = send_http(
            server_mod, srv, "POST", "/api/v1/login",
            json.dumps({"username": "admin", "password": f"bad{i}"}).encode(),
            {"Content-Type": "application/json"},
            peer_ip="::1",
            is_tls=True,
        )
        assert st == 403
    st, _, _ = send_http(
        server_mod, srv, "POST", "/api/v1/login",
        json.dumps({"username": "admin", "password": "bad4"}).encode(),
        {"Content-Type": "application/json"},
        peer_ip="::1",
        is_tls=True,
    )
    assert st == 429

    # Valid login from 127.0.0.1 sets HttpOnly; Secure; SameSite=Strict cookie + returns CSRF token
    st, hdrs, raw = send_http(
        server_mod, srv, "POST", "/api/v1/login",
        json.dumps({"username": "admin", "password": "SuperStrong#Pass2026"}).encode(),
        {"Content-Type": "application/json"},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 200
    sc = hdrs.get("set-cookie", "")
    assert "vpsmon_sid=" in sc and "HttpOnly" in sc and "Secure" in sc and "SameSite=Strict" in sc
    cookie_pair = sc.split(";", 1)[0]
    csrf = json.loads(raw.decode())["csrf_token"]
    assert len(csrf) == 64

    meta_payload = {
        "display_name": "Nuyek 主控机",
        "expire_date": "2027-12-30",
        "website_url": "https://portal.example.com",
        "memo_uid": "nuyek01",
        "notes": "2GB RAM / 25GB NVMe",
        "monthly_quota_gb": 1000,
        "billing_reset_day": 15,
    }
    # Missing CSRF -> 403
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 403

    # Cross-site Sec-Fetch-Site rejected even with CSRF token
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 403

    # javascript: URL rejected with 400
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps({**meta_payload, "website_url": "javascript:alert(1)"}).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 400

    # Valid metadata edit -> 200
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 200

    # Theme CSRF & CSS injection checks
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "#8a6d1f"}}).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 403
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "red; background:url(evil)"}}).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 400
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "#997711", "--gold-2": "#f7e08a"}}).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
        peer_ip="127.0.0.1",
        is_tls=True,
    )
    assert st == 200

    # Reload fresh MonitorStore from SQLite to confirm persistence and clean connection closure
    store2 = server_mod.MonitorStore(TMP_DIR / "monitor.db")
    st2 = store2.get_panel_state(120)
    assert st2["nodes"][0]["memo_uid"] == "nuyek01"
    assert st2["nodes"][0]["monthly_quota_gb"] == 1000.0
    assert st2["nodes"][0]["monthly_rx_bytes"] == 6_000_000
    assert st2["theme"]["vars"]["--gold-1"] == "#997711"
    print("   OK")


def test_static_sibling_prefix_traversal_and_error_headers(server_mod, srv):
    print("[6/9] Testing sibling-prefix directory traversal (/../static_secret) & send_error security headers...")
    fake_static = TMP_DIR / "static"
    fake_sibling = TMP_DIR / "static_secret"
    fake_static.mkdir(parents=True, exist_ok=True)
    fake_sibling.mkdir(parents=True, exist_ok=True)
    (fake_static / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (fake_sibling / "secret.txt").write_text("TOP_SECRET_MUST_NOT_LEAK", encoding="utf-8")

    orig_static_dir = server_mod.STATIC_DIR
    try:
        server_mod.STATIC_DIR = fake_static

        st, hdrs, body = send_http(server_mod, srv, "GET", "/", peer_ip="127.0.0.1", is_tls=True)
        assert st == 200 and body == b"<html>ok</html>"
        assert_strict_security_headers(server_mod, hdrs)

        for attack_path in (
            "/../static_secret/secret.txt",
            "/static/../static_secret/secret.txt",
            "/%2e%2e/static_secret/secret.txt",
            "/static/%2e%2e/static_secret/secret.txt",
            "/..%5cstatic_secret/secret.txt",
        ):
            st, hdrs, body = send_http(server_mod, srv, "GET", attack_path, peer_ip="127.0.0.1", is_tls=True)
            assert st in (403, 404), f"Traversal {attack_path} must return 403/404, got {st}"
            assert body == b"" and b"TOP_SECRET" not in body, f"Traversal {attack_path} leaked body: {body!r}"
            assert_strict_security_headers(server_mod, hdrs)

        # Default send_error(404) must also attach identical strict security headers & empty body
        st, hdrs, body = send_http(server_mod, srv, "GET", "/nonexistent_file.js", peer_ip="127.0.0.1", is_tls=True)
        assert st == 404 and body == b""
        assert_strict_security_headers(server_mod, hdrs)
    finally:
        server_mod.STATIC_DIR = orig_static_dir
    print("   OK")


def assert_no_unsafe_dom_sinks(js_txt: str, html_txt: str):
    clean_js = strip_comments(js_txt, "js")
    for pat, label in (
        (r"\binnerHTML\b", "innerHTML"),
        (r"\bouterHTML\b", "outerHTML"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML"),
        (r"\bdocument\.write(?:ln)?\b", "document.write"),
        (r"\beval\s*\(", "eval()"),
        (r"\bnew\s+Function\b", "new Function"),
    ):
        assert not re.search(pat, clean_js), f"Unsafe DOM/JS sink '{label}' found in app.js"

    clean_html = strip_comments(html_txt, "html")
    assert not re.search(r"\bon[a-z]+\s*=", clean_html, re.I), "Inline HTML event handler attribute found in index.html"


def test_frontend_self_contained_gold_theme_and_dom_parity():
    print("[7/9] Auditing frontend (pure DOM APIs, comment-stripped URL scan, gold CSS vars & DOM parity)...")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    # Self-test unsafe DOM sink detector
    caught_sink = False
    try:
        assert_no_unsafe_dom_sinks("stage.innerHTML = '<div>x</div>';", "<html></html>")
    except AssertionError:
        caught_sink = True
    assert caught_sink, "Unsafe DOM sink detector failed to catch innerHTML"
    assert_no_unsafe_dom_sinks(js, html)

    # Self-test comment stripping & external fetch/XHR/WS detection
    assert_no_external_urls(
        "self_test_ok.js",
        '// fetch("https://evil.com")\n/* new WebSocket("wss://evil.com") */\nfetch("/api/v1/state");\nxhr.open("GET", "/api/v1/state");\nnew WebSocket("/ws");\n',
        "js",
    )
    for bad_js in (
        'fetch("https://cdn.example.com/a.json")',
        "fetch('http://evil.local/x')",
        'xhr.open("GET", "https://evil.example/api")',
        'new WebSocket("wss://evil.example/ws")',
        'new WebSocket("ws://evil.example/ws")',
    ):
        caught = False
        try:
            assert_no_external_urls("self_test_bad.js", bad_js, "js")
        except AssertionError:
            caught = True
        assert caught, f"External JS URL scanner failed to catch: {bad_js}"

    assert_no_external_urls("index.html", html, "html")
    assert_no_external_urls("style.css", css, "css")
    assert_no_external_urls("app.js", js, "js")

    for v in ("--gold-1", "--gold-2", "--gold-3", "--gold-4", "--bg", "--text", "--border", "background-clip: text"):
        assert v in css, f"Missing required gold theme token '{v}' in style.css"
    assert "#8a6d1f" in css and "#f7e08a" in css and "#c9a227" in css and "#fff3b0" in css

    for lay in ("layout-1x1", "layout-2x2", "layout-3x3"):
        assert lay in css, f"Missing layout class '{lay}' in style.css"

    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_ids = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"DOM IDs referenced in app.js missing from index.html: {missing}"
    print(f"   OK ({len(js_ids)} DOM IDs verified, zero external assets, metallic gold theme verified)")


def test_systemd_units_and_gitignore():
    print("[8/9] Checking systemd hardening units (incl. UMask=0077) & .gitignore secret exclusions...")
    agent_svc = (PROJECT_DIR / "agent" / "vps-monitor-agent.service").read_text(encoding="utf-8")
    assert "User=monitor" in agent_svc and "ReadOnlyPaths=/" in agent_svc and "CapabilityBoundingSet=" in agent_svc
    assert "UMask=0077" in agent_svc, "agent service unit missing UMask=0077"

    server_svc = (PROJECT_DIR / "server" / "vps-monitor-server.service").read_text(encoding="utf-8")
    assert "User=vpsmon" in server_svc and "NoNewPrivileges=yes" in server_svc and "ProtectSystem=strict" in server_svc
    assert "UMask=0077" in server_svc, "server service unit missing UMask=0077"

    gi_lines = [ln.strip() for ln in (PROJECT_DIR / ".gitignore").read_text(encoding="utf-8").splitlines()]
    for pat in (".env", "*.db", "*.key", "*.crt", "*.pem", "data/", "bin/", "token", "*.token"):
        assert pat in gi_lines, f"Missing pattern '{pat}' in vps-monitor/.gitignore"
    print("   OK")


def generate_ephemeral_self_signed_cert(cert_path: Path, key_path: Path, ip_san: str = "127.0.0.1"):
    """Generate ephemeral runtime-only self-signed TLS cert in TMP_DIR (never hardcoded or committed)."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.timezone.utc)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ip_san)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip_san))]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return
    except ImportError:
        pass

    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise AssertionError("Neither Python cryptography nor openssl CLI is available for real TLS test")
    subprocess.run(
        [
            openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", str(key_path), "-out", str(cert_path),
            "-subj", f"/CN={ip_san}",
            "-addext", f"subjectAltName=IP:{ip_san}",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_real_tls_handshake_and_https_transport(server_mod, base_env):
    print("[9/9] Testing real TCP + TLS 1.2+ handshake, Agent push, untrusted CA refusal & plaintext HTTP rejection...")
    agent_mod = load_module("vps_mon_agent_tls", AGENT_PATH)
    srv_cert = TMP_DIR / "live_server.crt"
    srv_key = TMP_DIR / "live_server.key"
    other_ca_cert = TMP_DIR / "other_ca.crt"
    other_ca_key = TMP_DIR / "other_ca.key"

    generate_ephemeral_self_signed_cert(srv_cert, srv_key, "127.0.0.1")
    generate_ephemeral_self_signed_cert(other_ca_cert, other_ca_key, "127.0.0.1")

    cfg = server_mod.load_server_config({
        **base_env,
        "BIND_HOST": "127.0.0.1",
        "BIND_PORT": "8443",
        "TLS_CERT_FILE": str(srv_cert),
        "TLS_KEY_FILE": str(srv_key),
        "TRUST_LOCAL_TLS_PROXY": "0",
        "ADMIN_ALLOWED_IPS": "",
    })
    server_mod.validate_server_config(cfg)

    store = server_mod.MonitorStore(TMP_DIR / "real_tls.db")
    httpd = server_mod.MonitorHTTPServer(("127.0.0.1", 0), server_mod.MonitorHandler, cfg, store)
    port = httpd.server_address[1]

    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    tls_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    httpd.socket = tls_ctx.wrap_socket(httpd.socket, server_side=True)

    srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    srv_thread.start()
    try:
        ingest_url = f"https://127.0.0.1:{port}/api/v1/ingest"
        token = base_env["AGENT_TOKEN"]
        sample = {
            "node_id": "tls-live-01",
            "hostname": "tls-verified",
            "uptime_sec": 1234,
            "interval_sec": 30,
            "cpu_pct": 18.4,
            "mem_total_bytes": 1024 ** 3,
            "mem_used_bytes": 256 * 1024 ** 2,
            "mem_pct": 25.0,
            "disk_total_bytes": 10 * 1024 ** 3,
            "disk_used_bytes": 2 * 1024 ** 3,
            "disk_pct": 20.0,
            "rx_bps": 4096.0,
            "tx_bps": 2048.0,
            "ifaces": ["eth0"],
        }

        # 1. Real Agent TLS 1.2+ push with trusted CA cert -> 204 No Content
        agent_tls_ctx = agent_mod.validate_runtime({
            "server_url": ingest_url,
            "token": token,
            "ca_cert_file": str(srv_cert),
        })
        st = agent_mod.push_metrics(ingest_url, token, agent_tls_ctx, sample)
        assert st == 204, f"Expected real TLS ingest status 204, got {st}"
        assert store.latest_metrics["tls-live-01"]["hostname"] == "tls-verified"

        # 2. Real Agent push against untrusted CA MUST fail TLS certificate verification
        untrusted_ctx = agent_mod.validate_runtime({
            "server_url": ingest_url,
            "token": token,
            "ca_cert_file": str(other_ca_cert),
        })
        cert_rejected = False
        try:
            agent_mod.push_metrics(ingest_url, token, untrusted_ctx, sample)
        except (ssl.SSLError, urllib.error.URLError):
            cert_rejected = True
        assert cert_rejected, "Agent MUST reject untrusted server certificate during real TLS handshake!"

        # 3. Real HTTPS management GET / from 127.0.0.1 -> 200 HTML + strict security headers
        with urllib.request.urlopen(f"https://127.0.0.1:{port}/", timeout=5, context=agent_tls_ctx) as resp:
            assert resp.status == 200
            html_body = resp.read()
            assert b"<!DOCTYPE html>" in html_body
            hdrs_lower = {k.lower(): v for k, v in resp.headers.items()}
            assert_strict_security_headers(server_mod, hdrs_lower)

        # 4. Real HTTPS loopback request carrying proxy header MUST be rejected with 403 empty body (default mode)
        req_proxy = urllib.request.Request(
            f"https://127.0.0.1:{port}/",
            headers={"X-Forwarded-For": "127.0.0.1"},
        )
        proxy_blocked = False
        try:
            with urllib.request.urlopen(req_proxy, timeout=5, context=agent_tls_ctx):
                pass
        except urllib.error.HTTPError as he:
            proxy_blocked = (he.code == 403 and he.read() == b"")
        assert proxy_blocked, "Real HTTPS loopback request with X-Forwarded-For must return 403 empty body!"

        # 5. Real plaintext HTTP probe to TLS port MUST be rejected (never returns 200 or HTML)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        plaintext_rejected = False
        try:
            conn.request("GET", "/", headers={"Connection": "close"})
            resp = conn.getresponse()
            raw = resp.read()
            plaintext_rejected = (resp.status != 200 and b"<!DOCTYPE html>" not in raw)
        except (http.client.HTTPException, OSError, ssl.SSLError):
            plaintext_rejected = True
        finally:
            conn.close()
        assert plaintext_rejected, "Plaintext HTTP request against real TLS port MUST be rejected!"

        # 6. Verify server remains healthy after plaintext probe
        st2 = agent_mod.push_metrics(ingest_url, token, agent_tls_ctx, sample)
        assert st2 == 204
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv_thread.join(timeout=5)
        assert not srv_thread.is_alive(), "Real TLS test server thread did not exit cleanly"
    print("   OK")


def strict_cleanup(path: Path):
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except Exception as err:
        remaining = [str(p) for p in sorted(path.rglob("*"))] if path.exists() else []
        raise AssertionError(f"Failed to delete test temp dir {path}: {err}; remaining: {remaining}") from err
    if path.exists():
        remaining = [str(p) for p in sorted(path.rglob("*"))]
        raise AssertionError(f"Test temp dir still exists {path}; remaining: {remaining}")


def main():
    strict_cleanup(TMP_DIR)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        test_agent_static_security_audit()
        test_runtime_non_root_and_agent_guards()
        server_mod, srv, base_env = test_server_config_plaintext_whitelist_and_ingest()
        test_local_proxy_bypass_protection(server_mod, srv, base_env)
        test_admin_auth_cookie_csrf_and_persistence(server_mod, srv)
        test_static_sibling_prefix_traversal_and_error_headers(server_mod, srv)
        test_frontend_self_contained_gold_theme_and_dom_parity()
        test_systemd_units_and_gitignore()
        test_real_tls_handshake_and_https_transport(server_mod, base_env)
        print("ALL_VPS_MONITOR_SECURITY_TESTS_PASSED")
    finally:
        strict_cleanup(TMP_DIR)


if __name__ == "__main__":
    main()
