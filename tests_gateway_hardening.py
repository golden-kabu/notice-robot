#!/usr/bin/env python3
"""
Security regression suite for Cloudflare Zero-Leak Gateway + backend hardening:
- TeleMemo (app.py): XFF rightmost-non-loopback resolution (blocks leftmost spoofing),
  non-loopback proxy-header rejection, sibling-prefix static traversal defense,
  send_error security headers, X-Robots-Tag, conditional HSTS.
- Gateway hygiene: pure LF endings on fleet.sh & gateway/setup_gateway.sh, zero leaked
  real domain/IPs in tracked gateway files, multi-IP Caddy @vpn_allowed block,
  complete removal of legacy probe artifacts, bash -n syntax check.
"""

import gc
import io
import ipaddress
import json
import os
import re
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
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:DUMMY"
os.environ["TELEGRAM_CHAT_ID"] = "100001"

sys.path.insert(0, str(BASE_DIR))

import app as memo_app  # noqa: E402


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
    print("[1/3] Testing TeleMemo XFF anti-spoofing, traversal & security headers...")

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

    # 4. Sibling-prefix static traversal (/../memo_static_secret/secret.txt)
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


def test_gateway_scripts_and_privacy_hygiene():
    print("[2/3] Testing LF endings, Caddy multi-IP syntax, zero leaks & full probe removal...")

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

    # Confirm legacy probe directory and all references are completely removed
    removed_dir = "vps" + "_probe"
    assert not (BASE_DIR / removed_dir).exists(), f"{removed_dir}/ directory must not exist!"
    removed_re = re.compile(
        "|".join(
            [
                "tele" + "probe",
                "vps" + "_probe",
                "vps" + "probe",
                "80" + "81",
                "probe" + "_sub",
                "probe" + "_host",
            ]
        ),
        flags=re.IGNORECASE,
    )
    for rel in (
        "fleet.sh",
        "README.md",
        "gateway/setup_gateway.sh",
        "gateway/README.md",
        "vps-monitor/README.md",
    ):
        txt = (BASE_DIR / rel).read_text(encoding="utf-8")
        m = removed_re.search(txt)
        assert m is None, f"Residual removed probe reference {m.group(0)!r} found in {rel}!"

    print("   OK")


def _find_usable_bash() -> str:
    bash_bin = shutil.which("bash")
    if bash_bin and "system32" not in bash_bin.lower():
        return bash_bin
    git_exe = shutil.which("git")
    if git_exe:
        cand = Path(git_exe).resolve().parent.parent / "bin" / "bash.exe"
        if cand.is_file():
            return str(cand)
    for fallback in (Path(r"C:\Program Files\Git\bin\bash.exe"), Path(r"D:\Git\bin\bash.exe")):
        if fallback.is_file():
            return str(fallback)
    return ""


def test_bash_syntax_if_available():
    print("[3/3] Checking bash -n syntax on fleet.sh & gateway/setup_gateway.sh...")
    bash_bin = _find_usable_bash()
    if not bash_bin:
        print("   SKIP (no usable bash found)")
        return

    for rel in ("fleet.sh", "gateway/setup_gateway.sh"):
        res = subprocess.run([bash_bin, "-n", str(BASE_DIR / rel)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed on {rel}:\n{res.stderr}"
    print(f"   OK ({bash_bin})")


def main():
    try:
        test_telememo_hardening()
        test_gateway_scripts_and_privacy_hygiene()
        test_bash_syntax_if_available()
        print("\nALL GATEWAY & BACKEND HARDENING TESTS PASSED!")
    finally:
        gc.collect()
        if TMP_DIR.exists():
            shutil.rmtree(TMP_DIR, ignore_errors=False)


if __name__ == "__main__":
    main()
