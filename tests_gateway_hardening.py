#!/usr/bin/env python3
"""
Security regression suite for Cloudflare Zero-Leak Gateway + backend hardening:
- TeleMemo (app.py): XFF rightmost-non-loopback resolution (blocks leftmost spoofing),
  non-loopback proxy-header rejection, sibling-prefix static traversal defense,
  send_error security headers, X-Robots-Tag, conditional HSTS.
- TeleProbe (vps_probe/app.py, db.py, agent_template.py): private-by-default PUBLIC_VIEW=0,
  ProbeLoginGuard brute-force lockout (5 fails -> 429) immune to leftmost XFF spoofing,
  full HTTP security headers + X-Robots-Tag, token-gated /agent.py & /agent.sh,
  TeleProbe-Agent/1.0 custom User-Agent (Cloudflare BIC safe), sibling-prefix traversal.
- Gateway hygiene: pure LF endings on fleet.sh & gateway/setup_gateway.sh, zero leaked
  real domain/IPs in tracked gateway files, multi-IP Caddy @vpn_allowed block, bash -n check.
"""

import gc
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TMP_DIR = BASE_DIR / "_tmp_test_gateway"

if TMP_DIR.exists():
    shutil.rmtree(TMP_DIR, ignore_errors=False)
TMP_DIR.mkdir(parents=True, exist_ok=True)

# Isolate all test state inside D:\antigravity\tele-memo-hub\_tmp_test_gateway
os.environ["BOT_DATA_DIR"] = str(TMP_DIR / "data")
os.environ["BOT_ENV_FILE"] = str(TMP_DIR / ".env")
os.environ["WEB_PASSWORD"] = "MemoHardened!2026"
os.environ["ADMIN_PASSWORD"] = "ProbeHardened!2026"
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:DUMMY"
os.environ["TELEGRAM_CHAT_ID"] = "100001"
os.environ.pop("PUBLIC_VIEW", None)

sys.path.insert(0, str(BASE_DIR))

import app as memo_app  # noqa: E402
from vps_probe import app as probe_app  # noqa: E402
from vps_probe.db import probe_config, probe_db  # noqa: E402


class DummySocket:
    def __init__(self, raw_request: bytes):
        self._in = io.BytesIO(raw_request)
        self._out = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes):
        self._out.write(data)

    def settimeout(self, timeout):
        pass

    def close(self):
        pass


def send_raw(handler_cls, method: str, path: str, body: bytes = b"", headers=None, client_ip: str = "127.0.0.1"):
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    hdr_lines = [f"{method} {path} HTTP/1.1", "Host: example.invalid"]
    for k, v in hdrs.items():
        if isinstance(v, list):
            for item in v:
                hdr_lines.append(f"{k}: {item}")
        else:
            hdr_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8") + body

    sock = DummySocket(raw_req)

    class DummyServer:
        server_name = "localhost"
        server_port = 8080

    handler_cls(sock, (client_ip, 54321), DummyServer())
    raw_resp = sock._out.getvalue()
    head_bytes, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
    head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
    status_code = int(head_lines[0].split()[1])
    resp_headers = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, body_bytes


def assert_security_headers(hdrs: dict, expect_hsts: bool = False):
    assert hdrs.get("x-content-type-options") == "nosniff", f"Missing nosniff: {hdrs}"
    assert hdrs.get("x-frame-options") == "DENY", f"Missing X-Frame-Options DENY: {hdrs}"
    assert hdrs.get("referrer-policy") == "no-referrer", f"Missing Referrer-Policy: {hdrs}"
    assert hdrs.get("x-robots-tag") == "noindex, nofollow, noarchive", f"Missing X-Robots-Tag: {hdrs}"
    assert "frame-ancestors 'none'" in (hdrs.get("content-security-policy") or ""), f"Bad CSP: {hdrs}"
    if expect_hsts:
        assert "max-age=" in (hdrs.get("strict-transport-security") or ""), f"Expected HSTS: {hdrs}"
    else:
        assert "strict-transport-security" not in hdrs, f"Unexpected HSTS on non-HTTPS: {hdrs}"


def test_telememo_hardening():
    print("[1/4] Testing TeleMemo XFF anti-spoofing, traversal & security headers...")

    # 1. Leftmost XFF spoofing behind loopback proxy MUST NOT bypass LoginGuard
    for i in range(4):
        st, hdrs, _ = send_raw(
            memo_app.TeleMemoHandler,
            "POST",
            "/api/auth/login",
            json.dumps({"password": f"bad-{i}"}).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "X-Forwarded-For": f"198.18.0.{i + 1}, 203.0.113.55",
                "X-Forwarded-Proto": "https",
            },
            client_ip="127.0.0.1",
        )
        assert st == 403, f"Attempt {i+1} expected 403, got {st}"
        assert_security_headers(hdrs, expect_hsts=True)

    st, hdrs, _ = send_raw(
        memo_app.TeleMemoHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "bad-5"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Forwarded-For": "198.18.99.99, 203.0.113.55",
            "X-Forwarded-Proto": "https",
        },
        client_ip="127.0.0.1",
    )
    assert st == 429, f"5th attempt with spoofed leftmost XFF must lock real client (429), got {st}"
    assert_security_headers(hdrs, expect_hsts=True)

    # 2. Non-loopback peer CANNOT spoof X-Real-IP / X-Forwarded-For or HSTS via X-Forwarded-Proto
    for i in range(4):
        st, hdrs, _ = send_raw(
            memo_app.TeleMemoHandler,
            "POST",
            "/api/auth/login",
            json.dumps({"password": f"direct-bad-{i}"}).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "X-Real-IP": f"198.18.5.{i + 1}",
                "X-Forwarded-For": f"198.18.6.{i + 1}",
                "X-Forwarded-Proto": "https",
            },
            client_ip="198.51.100.88",
        )
        assert st == 403, f"Direct peer attempt {i+1} expected 403, got {st}"
        assert_security_headers(hdrs, expect_hsts=False)

    st, _, _ = send_raw(
        memo_app.TeleMemoHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "direct-bad-5"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Real-IP": "198.18.5.99",
        },
        client_ip="198.51.100.88",
    )
    assert st == 429, f"Direct peer 5th attempt must lock peer IP (429), got {st}"

    # 3. Single X-Real-IP preferred over XFF from loopback peer
    st, _, raw = send_raw(
        memo_app.TeleMemoHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "MemoHardened!2026"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Real-IP": "203.0.113.101",
            "X-Forwarded-For": "203.0.113.55",
        },
        client_ip="127.0.0.1",
    )
    assert st == 200, f"Clean X-Real-IP should succeed even if XFF has locked IP, got {st}: {raw}"

    # 4. Sibling-prefix static traversal (/../static_secret/secret.txt)
    fake_static = TMP_DIR / "memo_static"
    sibling_secret = TMP_DIR / "memo_static_secret"
    fake_static.mkdir(parents=True, exist_ok=True)
    sibling_secret.mkdir(parents=True, exist_ok=True)
    (fake_static / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (sibling_secret / "secret.txt").write_text("TOP_SECRET_MEMO_LEAK", encoding="utf-8")

    orig_static = memo_app.STATIC_DIR
    try:
        memo_app.STATIC_DIR = fake_static
        st, hdrs, body = send_raw(
            memo_app.TeleMemoHandler,
            "GET",
            "/../memo_static_secret/secret.txt",
            client_ip="127.0.0.1",
        )
        assert st == 403, f"Sibling traversal must return 403, got {st}"
        assert b"TOP_SECRET_MEMO_LEAK" not in body and body == b"", f"Traversal leaked body: {body!r}"
        assert_security_headers(hdrs, expect_hsts=False)
    finally:
        memo_app.STATIC_DIR = orig_static

    print("   OK")


def test_teleprobe_hardening():
    print("[2/4] Testing TeleProbe private default, lockout, headers, token-gated agent & traversal...")

    # 1. Default PUBLIC_VIEW must be "0" -> unauthenticated /api/status returns 401
    assert probe_config.get("PUBLIC_VIEW") == "0", f"Expected PUBLIC_VIEW='0', got {probe_config.get('PUBLIC_VIEW')!r}"
    st, hdrs, _ = send_raw(
        probe_app.TeleProbeHandler,
        "GET",
        "/api/status",
        headers={"X-Forwarded-Proto": "https"},
        client_ip="127.0.0.1",
    )
    assert st == 401, f"Unauthenticated /api/status must return 401 in private default, got {st}"
    assert_security_headers(hdrs, expect_hsts=True)

    # 2. Brute-force lockout immune to leftmost XFF spoofing
    for i in range(4):
        st, hdrs, _ = send_raw(
            probe_app.TeleProbeHandler,
            "POST",
            "/api/auth/login",
            json.dumps({"password": f"wrong-{i}"}).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "X-Forwarded-For": f"198.18.10.{i + 1}, 203.0.113.66",
            },
            client_ip="127.0.0.1",
        )
        assert st == 403, f"TeleProbe attempt {i+1} expected 403, got {st}"
        assert_security_headers(hdrs, expect_hsts=False)

    st, hdrs, _ = send_raw(
        probe_app.TeleProbeHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "wrong-5"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Forwarded-For": "198.18.10.99, 203.0.113.66",
        },
        client_ip="127.0.0.1",
    )
    assert st == 429, f"TeleProbe 5th bad attempt must return 429, got {st}"

    # Locked IP stays blocked even with valid password
    st, _, _ = send_raw(
        probe_app.TeleProbeHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "ProbeHardened!2026"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Real-IP": "203.0.113.66",
        },
        client_ip="127.0.0.1",
    )
    assert st == 429, f"Locked IP must stay blocked with 429, got {st}"

    # Clean IP succeeds
    st, hdrs, raw = send_raw(
        probe_app.TeleProbeHandler,
        "POST",
        "/api/auth/login",
        json.dumps({"password": "ProbeHardened!2026"}).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "X-Real-IP": "203.0.113.77",
            "X-Forwarded-Proto": "https",
        },
        client_ip="127.0.0.1",
    )
    assert st == 200, f"Clean IP login expected 200, got {st}: {raw}"
    assert_security_headers(hdrs, expect_hsts=True)
    admin_tok = json.loads(raw.decode("utf-8"))["token"]
    assert len(admin_tok) == 64

    # Authenticated /api/status succeeds
    st, _, _ = send_raw(
        probe_app.TeleProbeHandler,
        "GET",
        "/api/status",
        headers={"Authorization": f"Bearer {admin_tok}"},
        client_ip="127.0.0.1",
    )
    assert st == 200, f"Authenticated /api/status expected 200, got {st}"

    # 3. Token-gated /agent.py & /agent.sh
    for bad_path in ("/agent.py", "/agent.py?token=invalid_tok", "/agent.sh", "/agent.sh?token=invalid_tok"):
        st, hdrs, body = send_raw(probe_app.TeleProbeHandler, "GET", bad_path, client_ip="127.0.0.1")
        assert st == 404 and body == b"", f"{bad_path} must return 404 empty body, got {st} {body!r}"
        assert_security_headers(hdrs, expect_hsts=False)

    nodes = probe_db.list_nodes(include_secrets=True)
    assert nodes, "Expected seeded local node"
    valid_node_tok = nodes[0]["node_token"]

    st, hdrs, agent_py = send_raw(
        probe_app.TeleProbeHandler,
        "GET",
        f"/agent.py?token={valid_node_tok}",
        client_ip="127.0.0.1",
    )
    assert st == 200, f"Valid /agent.py expected 200, got {st}"
    assert b"TeleProbe-Agent/1.0" in agent_py, "Agent must include custom User-Agent for Cloudflare compatibility"
    assert_security_headers(hdrs, expect_hsts=False)

    st, hdrs, agent_sh = send_raw(
        probe_app.TeleProbeHandler,
        "GET",
        f"/agent.sh?token={valid_node_tok}",
        headers={"X-Forwarded-Proto": "https"},
        client_ip="127.0.0.1",
    )
    assert st == 200, f"Valid /agent.sh expected 200, got {st}"
    assert f"/agent.py?token={valid_node_tok}".encode("utf-8") in agent_sh, "agent.sh must pass token to /agent.py"
    assert_security_headers(hdrs, expect_hsts=True)

    # 4. Sibling-prefix static traversal
    fake_static = TMP_DIR / "probe_static"
    sibling_secret = TMP_DIR / "probe_static_secret"
    fake_static.mkdir(parents=True, exist_ok=True)
    sibling_secret.mkdir(parents=True, exist_ok=True)
    (fake_static / "index.html").write_text("<html>probe</html>", encoding="utf-8")
    (sibling_secret / "secret.txt").write_text("TOP_SECRET_PROBE_LEAK", encoding="utf-8")

    orig_static = probe_app.STATIC_DIR
    try:
        probe_app.STATIC_DIR = fake_static
        st, hdrs, body = send_raw(
            probe_app.TeleProbeHandler,
            "GET",
            "/../probe_static_secret/secret.txt",
            client_ip="127.0.0.1",
        )
        assert st == 403 and body == b"", f"Probe sibling traversal must return 403 empty body, got {st}"
        assert b"TOP_SECRET_PROBE_LEAK" not in body
        assert_security_headers(hdrs, expect_hsts=False)
    finally:
        probe_app.STATIC_DIR = orig_static

    print("   OK")


def test_gateway_scripts_and_privacy_hygiene():
    print("[3/4] Testing LF endings, Caddy multi-IP syntax & zero secret/domain leaks in tracked gateway files...")
    import ipaddress
    import re

    # Pure LF endings required on Linux shell scripts
    for rel in ("fleet.sh", "gateway/setup_gateway.sh"):
        raw = (BASE_DIR / rel).read_bytes()
        assert b"\r\n" not in raw, f"{rel} contains CRLF line endings!"

    # Ensure zero private/personal server IPv4s or real domains are hardcoded in tracked gateway files
    allowed_cf_nets = [
        ipaddress.ip_network(cidr)
        for cidr in (
            "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
            "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
            "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
            "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
        )
    ]
    allowed_doc_ips = {"0.0.0.0", "127.0.0.1", "1.1.1.1", "1.2.3.4"}
    doc_nets = [
        ipaddress.ip_network("192.0.2.0/24"),
        ipaddress.ip_network("198.51.100.0/24"),
        ipaddress.ip_network("203.0.113.0/24"),
    ]
    ipv4_re = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    for rel in ("gateway/setup_gateway.sh", "gateway/README.md", "gateway/.gitignore"):
        text = (BASE_DIR / rel).read_text(encoding="utf-8")
        for m in ipv4_re.finditer(text):
            ip_str = m.group(0)
            addr = ipaddress.ip_address(ip_str)
            if ip_str in allowed_doc_ips:
                continue
            if any(addr in net for net in allowed_cf_nets) or any(addr in net for net in doc_nets):
                continue
            raise AssertionError(f"Unexpected hardcoded IPv4 {ip_str!r} found in {rel}!")
        assert not re.search(r"^\s*BASE_DOMAIN=[a-z0-9]", text, flags=re.M), f"Hardcoded BASE_DOMAIN found in {rel}!"

    gw_text = (BASE_DIR / "gateway/setup_gateway.sh").read_text(encoding="utf-8")
    assert "@vpn_allowed {" in gw_text, "Caddy @vpn_allowed must use multi-line block for multi-IP support"
    assert "header CF-Connecting-IP ${ip_item}" in gw_text, "Each VPN IP must emit its own header matcher line"
    assert "header_up -Forwarded" in gw_text, "reverse_proxy must strip untrusted Forwarded header"
    assert "mode require_and_verify" in gw_text, "Caddy must enforce mTLS require_and_verify"
    assert "abort" in gw_text, "Unknown subdomains and root domain must abort immediately"

    print("   OK")


def test_bash_syntax_if_available():
    print("[4/4] Checking bash -n syntax on fleet.sh & gateway/setup_gateway.sh...")
    bash_bin = shutil.which("bash")
    if not bash_bin:
        print("   SKIP (bash not found in PATH)")
        return
    # Avoid invoking WSL bash if it maps to System32\bash.exe without distro
    if "system32" in bash_bin.lower():
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.is_file():
            bash_bin = str(git_bash)
        else:
            print("   SKIP (only System32 bash.exe found)")
            return

    for rel in ("fleet.sh", "gateway/setup_gateway.sh"):
        res = subprocess.run([bash_bin, "-n", str(BASE_DIR / rel)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed on {rel}:\n{res.stderr}"
    print(f"   OK ({bash_bin})")


def main():
    try:
        test_telememo_hardening()
        test_teleprobe_hardening()
        test_gateway_scripts_and_privacy_hygiene()
        test_bash_syntax_if_available()
        print("\nALL GATEWAY & BACKEND HARDENING TESTS PASSED!")
    finally:
        gc.collect()
        if TMP_DIR.exists():
            shutil.rmtree(TMP_DIR, ignore_errors=False)


if __name__ == "__main__":
    main()
