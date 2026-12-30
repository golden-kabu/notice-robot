#!/usr/bin/env python3
"""
Automated Security & Acceptance Verification Suite for `vps-monitor/`.
Strictly uses a local temporary folder under `vps-monitor/_tmp_test` (never touches C:).
"""

import ast
import importlib.util
import io
import json
import re
import shutil
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
AGENT_PATH = PROJECT_DIR / "agent" / "agent.py"
SERVER_PATH = PROJECT_DIR / "server" / "server.py"
STATIC_DIR = PROJECT_DIR / "server" / "static"
TMP_DIR = PROJECT_DIR / "_tmp_test"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DummySocket:
    def __init__(self, raw_request: bytes):
        self._in = io.BytesIO(raw_request)
        self._out = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes):
        self._out.write(data)

    def close(self):
        pass


def send_http(server_mod, server_obj, method: str, path: str, body: bytes = b"", headers: dict = None, peer_ip: str = "127.0.0.1"):
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1", "Host: monitor.local:8443"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body

    sock = DummySocket(raw_req)
    server_mod.MonitorHandler(sock, (peer_ip, 51234), server_obj)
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


def test_agent_static_security_audit():
    print("[1/6] Auditing agent/agent.py AST, imports, read-only open modes & forbidden keywords...")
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
                # Check mode arg is strictly read-only ("r")
                mode_arg = None
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    mode_arg = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                        mode_arg = kw.value.value
                assert mode_arg in (None, "r", "rb"), f"Non-readonly open() mode in agent.py: {mode_arg}"
            if isinstance(node.func, ast.Name) and node.func.id in ("eval", "compile", "__import__"):
                raise AssertionError(f"Forbidden builtin call in agent.py: {node.func.id}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("bind", "listen", "accept", "read", "readline", "readlines"):
                # Ensure urlopen response body is never read (open() file reads use fh.read(), not resp.read())
                if node.func.attr in ("bind", "listen", "accept"):
                    raise AssertionError(f"Forbidden socket listen method in agent.py: {node.func.attr}")
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "resp":
                    raise AssertionError("Agent must NEVER read HTTP response body from server!")

    forbidden_terms = [
        "exec", "shell", "os/exec", "child_process", "subprocess", "popen",
        "vnstat", "iftop", "tcpdump", "nethogs",
        "theme", "gold", "quota", "layout", "memo_uid", "expire", "remark",
    ]
    lower_src = src.lower()
    for term in forbidden_terms:
        assert term not in lower_src, f"Forbidden term '{term}' found in agent.py!"
    assert not re.search(r"\bmemo\b", lower_src), "Forbidden word 'memo' found in agent.py!"

    print("   OK (Agent strictly read-only, zero-inbound, zero-subprocess, zero-control-path)")


def test_agent_runtime_guards():
    print("[2/6] Testing Agent root-UID refusal & plaintext HTTP rejection...")
    agent_mod = load_module("vps_mon_agent", AGENT_PATH)

    # 1. Refuse root UID 0
    orig_geteuid = getattr(agent_mod.os, "geteuid", None)
    try:
        agent_mod.os.geteuid = lambda: 0
        exited = False
        try:
            agent_mod.validate_runtime({"server_url": "https://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        except SystemExit as se:
            exited = se.code != 0
        assert exited, "Agent MUST refuse to run as root (UID 0)!"

        # 2. Refuse plaintext HTTP
        agent_mod.os.geteuid = lambda: 1001
        exited_http = False
        try:
            agent_mod.validate_runtime({"server_url": "http://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        except SystemExit as se:
            exited_http = se.code != 0
        assert exited_http, "Agent MUST reject plaintext http:// SERVER_URL!"

        # 3. Accept valid non-root HTTPS config
        ctx = agent_mod.validate_runtime({"server_url": "https://example.com:8443/api/v1/ingest", "token": "a" * 64, "ca_cert_file": ""})
        assert ctx.verify_mode == agent_mod.ssl.CERT_REQUIRED and ctx.check_hostname is True
    finally:
        if orig_geteuid is None:
            delattr(agent_mod.os, "geteuid")
        else:
            agent_mod.os.geteuid = orig_geteuid
    print("   OK")


def test_server_tls_ingest_and_persistence():
    print("[3/6] Testing Server HTTPS enforcement, 204 zero-body one-way ingest & SQLite traffic accumulation...")
    server_mod = load_module("vps_mon_server", SERVER_PATH)
    admin_hash = server_mod.hash_password("SuperStrong#Pass2026")
    agent_token = "9" * 64

    # Validate server refuses startup without TLS on non-loopback
    bad_cfg = server_mod.load_server_config({
        "BIND_HOST": "0.0.0.0",
        "BIND_PORT": "8443",
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD_HASH": admin_hash,
        "AGENT_TOKEN": agent_token,
        "DATA_DIR": str(TMP_DIR),
    })
    refused_no_tls = False
    try:
        server_mod.validate_server_config(bad_cfg)
    except ValueError:
        refused_no_tls = True
    assert refused_no_tls, "Server MUST refuse starting on 0.0.0.0 without TLS_CERT_FILE/TLS_KEY_FILE!"

    # Loopback TLS-proxy mode for in-process handler verification
    cfg = server_mod.load_server_config({
        "BIND_HOST": "127.0.0.1",
        "BIND_PORT": "8443",
        "TRUST_LOCAL_TLS_PROXY": "1",
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD_HASH": admin_hash,
        "AGENT_TOKEN": agent_token,
        "DATA_DIR": str(TMP_DIR),
        "OFFLINE_THRESHOLD_SEC": "120",
    })
    server_mod.validate_server_config(cfg)
    store = server_mod.MonitorStore(TMP_DIR / "monitor.db")

    class FakeServer:
        pass

    srv = FakeServer()
    srv.cfg = cfg
    srv.store = store
    srv.sessions = server_mod.SessionManager()
    srv.login_guard = server_mod.LoginGuard()

    https_hdr = {"X-Forwarded-Proto": "https"}

    # Plaintext HTTP (missing X-Forwarded-Proto: https) MUST be rejected with 400!
    st, _, body = send_http(server_mod, srv, "POST", "/api/v1/ingest", b"{}", {"X-Agent-Token": agent_token})
    assert st == 400 and body == b"", f"Expected 400 empty body on plaintext HTTP, got {st} {body}"

    # Invalid Agent Token -> 401 empty body
    st, _, body = send_http(server_mod, srv, "POST", "/api/v1/ingest", b"{}", {**https_hdr, "X-Agent-Token": "wrong"})
    assert st == 401 and body == b""

    # Valid HTTPS Agent Push #1 -> strictly 204 No Content with ZERO body!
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
        "rx_bps": 100000.0,  # 100 KB/s * 30s = 3,000,000 bytes
        "tx_bps": 50000.0,   # 50 KB/s * 30s = 1,500,000 bytes
        "ifaces": ["eth0"],
    }
    st, _, body = send_http(
        server_mod, srv, "POST", "/api/v1/ingest",
        json.dumps(sample1).encode("utf-8"),
        {**https_hdr, "Content-Type": "application/json", "X-Agent-Token": agent_token},
    )
    assert st == 204 and body == b"", f"Agent ingest MUST return 204 with empty body, got {st} {body}"

    # Push #2 (30s later simulated via store.ingest_sample for deterministic dt=30s)
    t1 = store.latest_metrics["nuyek-01"]["received_ts"]
    store.ingest_sample(sample1, now_ts=t1 + 30.0)
    state = store.get_panel_state(120, now_ts=t1 + 35.0)
    node = state["nodes"][0]
    assert node["online"] is True
    assert node["monthly_rx_bytes"] == 6_000_000, f"Expected 6,000,000 rx_bytes, got {node['monthly_rx_bytes']}"
    assert node["monthly_tx_bytes"] == 3_000_000, f"Expected 3,000,000 tx_bytes, got {node['monthly_tx_bytes']}"
    assert node["cycle_rx_bytes"] == 6_000_000
    print("   OK")
    return server_mod, srv


def test_admin_auth_cookie_csrf_and_persistence(server_mod, srv):
    print("[4/6] Testing Admin Auth, HttpOnly+Secure+SameSite=Strict Cookie, Brute-Force Lockout, CSRF & SQLite persistence...")
    https_hdr = {"X-Forwarded-Proto": "https"}

    # Unauthenticated state request blocked
    st, hdrs, _ = send_http(server_mod, srv, "GET", "/api/v1/state", headers=https_hdr)
    assert st == 401
    assert hdrs.get("x-frame-options") == "DENY"
    assert hdrs.get("x-content-type-options") == "nosniff"
    assert "default-src 'none'" in (hdrs.get("content-security-policy") or "")
    assert "max-age=31536000" in (hdrs.get("strict-transport-security") or "")

    # 5 bad logins -> 429 lockout
    for i in range(4):
        st, _, _ = send_http(
            server_mod, srv, "POST", "/api/v1/login",
            json.dumps({"username": "admin", "password": f"bad{i}"}).encode(),
            {**https_hdr, "Content-Type": "application/json", "X-Forwarded-For": "203.0.113.99"},
        )
        assert st == 403
    st, _, _ = send_http(
        server_mod, srv, "POST", "/api/v1/login",
        json.dumps({"username": "admin", "password": "bad4"}).encode(),
        {**https_hdr, "Content-Type": "application/json", "X-Forwarded-For": "203.0.113.99"},
    )
    assert st == 429

    # Valid login sets HttpOnly; Secure; SameSite=Strict cookie + returns CSRF token
    st, hdrs, raw = send_http(
        server_mod, srv, "POST", "/api/v1/login",
        json.dumps({"username": "admin", "password": "SuperStrong#Pass2026"}).encode(),
        {**https_hdr, "Content-Type": "application/json", "X-Forwarded-For": "198.51.100.12"},
    )
    assert st == 200
    sc = hdrs.get("set-cookie", "")
    assert "vpsmon_sid=" in sc and "HttpOnly" in sc and "Secure" in sc and "SameSite=Strict" in sc
    cookie_pair = sc.split(";", 1)[0]
    csrf = json.loads(raw.decode())["csrf_token"]
    assert len(csrf) == 64

    # Edit node metadata WITHOUT CSRF token -> MUST fail 403!
    meta_payload = {
        "display_name": "Nuyek 主控机",
        "expire_date": "2027-12-30",
        "website_url": "https://portal.example.com",
        "memo_uid": "nuyek01",
        "notes": "2GB RAM / 25GB NVMe",
        "monthly_quota_gb": 1000,
        "billing_reset_day": 15,
    }
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair},
    )
    assert st == 403, f"Expected 403 when X-CSRF-Token missing, got {st}"

    # Cross-site Sec-Fetch-Site rejected even with CSRF token
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
    )
    assert st == 403

    # XSS javascript: URL rejected with 400
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps({**meta_payload, "website_url": "javascript:alert(1)"}).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
    )
    assert st == 400

    # Valid metadata edit with CSRF -> 200
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/nodes/nuyek-01/meta",
        json.dumps(meta_payload).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
    )
    assert st == 200

    # Theme update WITHOUT CSRF -> 403; with CSS injection -> 400; valid -> 200
    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "#8a6d1f"}}).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair},
    )
    assert st == 403

    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "red; background:url(evil)"}}).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
    )
    assert st == 400

    st, _, _ = send_http(
        server_mod, srv, "PUT", "/api/v1/theme",
        json.dumps({"preset": "gold", "vars": {"--gold-1": "#997711", "--gold-2": "#f7e08a"}}).encode(),
        {**https_hdr, "Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
    )
    assert st == 200

    # Reload fresh MonitorStore from SQLite to confirm persistence
    store2 = server_mod.MonitorStore(TMP_DIR / "monitor.db")
    st2 = store2.get_panel_state(120)
    assert st2["nodes"][0]["memo_uid"] == "nuyek01"
    assert st2["nodes"][0]["monthly_quota_gb"] == 1000.0
    assert st2["nodes"][0]["monthly_rx_bytes"] == 6_000_000
    assert st2["theme"]["vars"]["--gold-1"] == "#997711"
    print("   OK")


def test_frontend_self_contained_gold_theme_and_dom_parity():
    print("[5/6] Auditing frontend for zero external CDN/fonts/icons, pure gold CSS vars & DOM ID parity...")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    # Zero external CDN, remote fonts, remote CSS/JS, remote images
    for fname, txt in (("index.html", html), ("style.css", css), ("app.js", js)):
        assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', txt, re.I), f"External resource link in {fname}"
        assert not re.search(r'url\(\s*["\']?https?://', txt, re.I), f"Remote CSS url() in {fname}"
        assert "@import" not in txt, f"External @import in {fname}"

    # Verify required CSS variables & metallic gold gradient
    for v in ("--gold-1", "--gold-2", "--gold-3", "--gold-4", "--bg", "--text", "--border", "background-clip: text"):
        assert v in css, f"Missing required gold theme token '{v}' in style.css"
    assert "#8a6d1f" in css and "#f7e08a" in css and "#c9a227" in css and "#fff3b0" in css

    # Verify layout modes (1x1 pager, 2x2 grid, 3x3 grid)
    for lay in ("layout-1x1", "layout-2x2", "layout-3x3"):
        assert lay in css, f"Missing layout class '{lay}' in style.css"

    # DOM ID parity check between app.js and index.html
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_ids = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"DOM IDs referenced in app.js missing from index.html: {missing}"
    print(f"   OK ({len(js_ids)} DOM IDs verified, zero external assets, metallic gold theme verified)")


def test_systemd_units_and_gitignore():
    print("[6/6] Checking systemd hardening units & .gitignore secret exclusions...")
    agent_svc = (PROJECT_DIR / "agent" / "vps-monitor-agent.service").read_text(encoding="utf-8")
    assert "User=monitor" in agent_svc and "ReadOnlyPaths=/" in agent_svc and "CapabilityBoundingSet=" in agent_svc

    gi = (PROJECT_DIR / ".gitignore").read_text(encoding="utf-8")
    for pat in (".env", "*.db", "*.key", "*.crt", "*.pem", "data/", "bin/"):
        assert pat in gi, f"Missing pattern '{pat}' in vps-monitor/.gitignore"
    print("   OK")


def main():
    if TMP_DIR.exists():
        shutil.rmtree(TMP_DIR)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        test_agent_static_security_audit()
        test_agent_runtime_guards()
        server_mod, srv = test_server_tls_ingest_and_persistence()
        test_admin_auth_cookie_csrf_and_persistence(server_mod, srv)
        test_frontend_self_contained_gold_theme_and_dom_parity()
        test_systemd_units_and_gitignore()
        print("ALL_VPS_MONITOR_SECURITY_TESTS_PASSED")
    finally:
        if TMP_DIR.exists():
            shutil.rmtree(TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
