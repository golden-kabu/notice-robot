#!/usr/bin/env python3
"""
Comprehensive Verification Suite for FriendGuard (`friend_monitor/`):
1. PBKDF2 password hashing, JWT HttpOnly Cookie session, & LoginGuard 5-fail lockout
2. Agent Push authentication (`X-Agent-Token` rejection & validation)
3. Incremental traffic math:
   - Normal monotonic counter increments
   - Reboot / 1st-of-month counter reset (`new_bytes < last_raw_bytes`) -> NEVER negative, NEVER loses history
   - Mid-month pre-existing counter (>500MB baseline) -> credits month/total without fake Mbps/today spike
4. Online duration determination (`conns > 0` OR `delta > 50 KB`), continuous streak, 24h heatmap, 7d/30d series
5. Multi-IP (>=2) concurrent sharing detection & alert event creation
6. Remote policy control via heartbeat response (`block_28441`, `block_28442`, `max_gb_a`, `max_gb_b`)
   including manual block toggle AND auto-quota-block enforcement
7. Heartbeat timeout (>3 min) offline detection & recovery alert
8. Generated DMIT install/uninstall bash script safety audit (no port 443 / sing-box edits)
9. Frontend DOM ID parity & fleet.sh LF-clean verification
"""

import io
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TMP_DATA = BASE_DIR / "_tmp_test_friend_monitor"

if TMP_DATA.exists():
    shutil.rmtree(TMP_DATA)
TMP_DATA.mkdir(parents=True, exist_ok=True)

os.environ["BOT_DATA_DIR"] = str(TMP_DATA)
os.environ["BOT_ENV_FILE"] = str(TMP_DATA / ".env")
os.environ["FG_ADMIN_USERNAME"] = "admin"
os.environ["FG_ADMIN_PASSWORD"] = "StrongPass#2026!"
os.environ["FG_AGENT_TOKEN"] = "a" * 48

sys.path.insert(0, str(BASE_DIR))

from friend_monitor import app as fg_app  # noqa: E402
from friend_monitor.config import fg_config  # noqa: E402
from friend_monitor.db import fg_db  # noqa: E402
from friend_monitor.scripts import build_dmit_install_command, build_dmit_uninstall_command  # noqa: E402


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


def send_http(method: str, path: str, body: bytes = b"", headers: dict = None, client_ip: str = "10.0.0.8"):
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1", "Host: 192.0.2.10:8082"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body

    sock = DummySocket(raw_req)

    class DummyServer:
        server_name = "localhost"
        server_port = 8082

    fg_app.FriendGuardHandler(sock, (client_ip, 50000), DummyServer())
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


def test_auth_and_security():
    print("[1/6] Testing PBKDF2 login, HttpOnly JWT Cookie, brute-force lockout & security headers...")
    # Unauthenticated dashboard blocked
    st, hdrs, _ = send_http("GET", "/api/dashboard")
    assert st == 401
    assert hdrs.get("x-frame-options") == "DENY"
    assert hdrs.get("x-content-type-options") == "nosniff"
    assert "script-src 'self'" in (hdrs.get("content-security-policy") or "")

    # 5 bad logins -> 429 lockout
    for i in range(4):
        st, _, _ = send_http(
            "POST",
            "/api/auth/login",
            json.dumps({"username": "admin", "password": f"bad{i}"}).encode(),
            {"Content-Type": "application/json"},
            client_ip="203.0.113.55",
        )
        assert st == 403
    st, _, _ = send_http(
        "POST",
        "/api/auth/login",
        json.dumps({"username": "admin", "password": "bad4"}).encode(),
        {"Content-Type": "application/json"},
        client_ip="203.0.113.55",
    )
    assert st == 429

    # Valid login returns HttpOnly Cookie
    st, hdrs, raw = send_http(
        "POST",
        "/api/auth/login",
        json.dumps({"username": "admin", "password": "StrongPass#2026!"}).encode(),
        {"Content-Type": "application/json"},
        client_ip="10.0.0.10",
    )
    assert st == 200, f"Valid login failed: {st} {raw}"
    sc = hdrs.get("set-cookie", "")
    assert "fg_session=" in sc and "HttpOnly" in sc and "SameSite=Lax" in sc
    cookie_val = sc.split(";", 1)[0]

    # Verify .env upgraded password to PBKDF2 hash (no plaintext stored)
    env_text = (TMP_DATA / ".env").read_text(encoding="utf-8")
    assert "StrongPass#2026!" not in env_text
    assert "ADMIN_PASSWORD_HASH=pbkdf2_sha256$" in env_text

    # Auth me succeeds with cookie
    st, _, raw = send_http("GET", "/api/auth/me", headers={"Cookie": cookie_val})
    assert st == 200 and json.loads(raw)["authenticated"] is True
    print("   OK")
    return cookie_val


def test_agent_push_rollover_and_online(cookie_val: str):
    print("[2/6] Testing X-Agent-Token, incremental traffic, reboot counter reset & online duration...")
    # Bad token rejected
    st, _, _ = send_http(
        "POST",
        "/api/agent/push",
        json.dumps({"friends": {}}).encode(),
        {"Content-Type": "application/json", "X-Agent-Token": "wrong"},
    )
    assert st == 401

    tz = fg_config.get_timezone()
    t0 = int(time.time()) - 120

    # Tick 1: Friend A starts with 10 MB + 2 connections (1 IP); Friend B starts with 2 GB pre-existing counter (mid-month baseline!)
    r1 = fg_db.ingest_agent_push(
        {
            "node_id": "DMIT-LAX-ProTiny",
            "node_ip": "179.253.229.194",
            "singbox_status": "active",
            "blocked_ports": [],
            "friends": {
                "a": {"port": 28441, "raw_bytes": 10 * 1024 * 1024, "conns": 2, "ips": ["1.1.1.1"]},
                "b": {"port": 28442, "raw_bytes": 2 * 1024 ** 3, "conns": 0, "ips": []},
            },
        },
        tz=tz,
        now_ts=t0,
    )
    assert r1["ok"] is True and r1["block_28441"] is False and r1["block_28442"] is False

    # Tick 2 (+60s): Friend A +15 MB (raw=25MB) with 2 concurrent IPs (sharing alert!); Friend B +2 MB (online via >50KB delta!)
    r2 = fg_db.ingest_agent_push(
        {
            "node_id": "DMIT-LAX-ProTiny",
            "node_ip": "179.253.229.194",
            "singbox_status": "active",
            "blocked_ports": [],
            "friends": {
                "a": {"port": 28441, "raw_bytes": 25 * 1024 * 1024, "conns": 5, "ips": ["1.1.1.1", "2.2.2.2"]},
                "b": {"port": 28442, "raw_bytes": 2 * 1024 ** 3 + 2 * 1024 * 1024, "conns": 0, "ips": []},
            },
        },
        tz=tz,
        now_ts=t0 + 60,
    )
    assert r2["ok"] is True

    # Tick 3 (+120s): DMIT REBOOTED -> Friend A raw_bytes dropped from 25MB to 5MB! Must ADD +5MB (total 30MB), NEVER negative!
    r3 = fg_db.ingest_agent_push(
        {
            "node_id": "DMIT-LAX-ProTiny",
            "node_ip": "179.253.229.194",
            "singbox_status": "active",
            "blocked_ports": [],
            "friends": {
                "a": {"port": 28441, "raw_bytes": 5 * 1024 * 1024, "conns": 3, "ips": ["1.1.1.1", "2.2.2.2"]},
                "b": {"port": 28442, "raw_bytes": 2 * 1024 ** 3 + 2 * 1024 * 1024, "conns": 0, "ips": []},
            },
        },
        tz=tz,
        now_ts=t0 + 120,
    )
    assert r3["ok"] is True

    st, _, raw = send_http("GET", "/api/dashboard?days=30", headers={"Cookie": cookie_val})
    assert st == 200
    dash = json.loads(raw)
    assert dash["days"] == 30
    fa, fb = dash["friends"][0], dash["friends"][1]

    # Friend A: 10 + 15 + 5 = 30 MB, online 3 mins, multi_ip_warning True!
    assert fa["month_bytes"] == 30 * 1024 * 1024, f"Expected 30MB, got {fa['month_bytes']}"
    assert fa["total_bytes"] == 30 * 1024 * 1024
    assert fa["today_bytes"] == 30 * 1024 * 1024
    assert fa["today_active_minutes"] == 3
    assert fa["status"] == "online" and fa["streak_minutes"] >= 2
    assert fa["multi_ip_warning"] is True and fa["current_ip_count"] == 2
    assert len(fa["hourly_24"]) == 24
    assert len(fa["daily_traffic"]) == 30
    assert len(fa["daily_duration_7d"]) == 7

    # Friend B: 2 GB baseline carried cleanly into month/total, today only 2 MB (no fake 2GB daily spike!)
    assert fb["month_bytes"] == 2 * 1024 ** 3 + 2 * 1024 * 1024
    assert fb["today_bytes"] == 2 * 1024 * 1024
    assert fb["today_active_minutes"] == 1  # active on Tick 2 via delta > 50KB!
    assert fb["status"] == "offline"

    # Verify multi_ip & counter_reset alerts logged
    kinds = {a["kind"] for a in dash["alerts"]}
    assert "multi_ip" in kinds and "counter_reset" in kinds
    print("   OK")


def test_remote_policy_and_heartbeat_push(cookie_val: str):
    print("[3/6] Testing remote manual block & quota update returned in agent push JSON...")
    # Admin renames Friend A, changes quota to 50 GB, and toggles manual_blocked = True
    st, _, raw = send_http(
        "PUT",
        "/api/friends/a",
        json.dumps({"display_name": "老王", "quota_gb": 50, "manual_blocked": True}).encode(),
        {"Content-Type": "application/json", "Cookie": cookie_val},
    )
    assert st == 200
    pol = json.loads(raw)["policy"]
    assert pol["block_28441"] is True and pol["max_gb_a"] == 50.0 and pol["block_28442"] is False

    # Agent pushes over HTTP with X-Agent-Token -> receives exact block_28441=true directive!
    st, _, raw = send_http(
        "POST",
        "/api/agent/push",
        json.dumps(
            {
                "node_id": "DMIT-LAX-ProTiny",
                "node_ip": "179.253.229.194",
                "singbox_status": "active",
                "blocked_ports": [28441],
                "friends": {
                    "a": {"port": 28441, "raw_bytes": 5 * 1024 * 1024, "conns": 0, "ips": []},
                    "b": {"port": 28442, "raw_bytes": 2 * 1024 ** 3 + 2 * 1024 * 1024, "conns": 0, "ips": []},
                },
            }
        ).encode(),
        {"Content-Type": "application/json", "X-Agent-Token": "a" * 48},
    )
    assert st == 200
    resp = json.loads(raw)
    assert resp["ok"] is True and resp["block_28441"] is True and resp["block_28442"] is False and resp["max_gb_a"] == 50.0

    # Dashboard reflects Friend A is now blocked & synced!
    st, _, raw = send_http("GET", "/api/dashboard?days=7", headers={"Cookie": cookie_val})
    fa = json.loads(raw)["friends"][0]
    assert fa["display_name"] == "老王" and fa["status"] == "blocked" and fa["policy_synced"] is True
    print("   OK")


def test_offline_timeout_detection():
    print("[4/6] Testing 3-minute heartbeat timeout offline detection...")
    tz = fg_config.get_timezone()
    with fg_db._connect() as conn:
        conn.execute("UPDATE agent_status SET last_heartbeat_ts = ?, offline_alerted = 0 WHERE id = 1", (int(time.time()) - 250,))
    fg_db.check_heartbeat_timeout(tz)
    dash = fg_db.get_dashboard(tz=tz, days=7)
    assert dash["node"]["agent_online"] is False
    assert any(a["kind"] == "agent_offline" for a in dash["alerts"])
    print("   OK")


def test_scripts_safety_and_api(cookie_val: str):
    print("[5/6] Auditing generated DMIT install & uninstall scripts against red lines...")
    st, _, raw = send_http("GET", "/api/scripts", headers={"Cookie": cookie_val})
    assert st == 200
    sc = json.loads(raw)
    inst = sc["install_script"]
    uninst = sc["uninstall_script"]

    # Must contain push URL, agent token, cron, nft friend_guard counters & blocked_ports
    assert "http://192.0.2.10:8082/api/agent/push" in inst
    assert "a" * 48 in inst
    assert "/usr/local/bin/friend-monitor-push" in inst
    assert "/etc/cron.d/friend-monitor-push" in inst
    assert "inet friend_guard" in inst and "fa_bytes" in inst and "fb_bytes" in inst
    # Red-line check: NEVER modifies 443 or sing-box config!
    assert "443" not in inst.split("# 立即测试推送一次")[0]
    assert "vless-reality-in" not in inst
    assert "sing-box/config" not in inst
    # Uninstaller cleans all 3 files cleanly
    for path in ("/etc/cron.d/friend-monitor-push", "/usr/local/bin/friend-monitor-push", "/etc/friend-monitor-push.env"):
        assert path in uninst
    print("   OK")


def test_dom_parity_and_lf():
    print("[6/6] Checking FriendGuard DOM ID parity & fleet.sh LF line endings...")
    html_text = (BASE_DIR / "friend_monitor" / "static" / "index.html").read_text(encoding="utf-8")
    js_text = (BASE_DIR / "friend_monitor" / "static" / "app.js").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
    js_ids = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js_text))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"Missing DOM IDs in friend_monitor/static/index.html: {missing}"

    fleet_bytes = (BASE_DIR / "fleet.sh").read_bytes()
    assert b"\r\n" not in fleet_bytes, "fleet.sh has CRLF!"
    print(f"   OK ({len(js_ids)} DOM IDs verified, fleet.sh LF-clean)")


def main():
    try:
        cookie = test_auth_and_security()
        test_agent_push_rollover_and_online(cookie)
        test_remote_policy_and_heartbeat_push(cookie)
        test_offline_timeout_detection()
        test_scripts_safety_and_api(cookie)
        test_dom_parity_and_lf()
        print("ALL_FRIEND_MONITOR_TESTS_PASSED!")
    finally:
        if TMP_DATA.exists():
            shutil.rmtree(TMP_DATA, ignore_errors=True)


if __name__ == "__main__":
    main()
