#!/usr/bin/env python3
"""
Comprehensive verification suite for TeleMemo Hub:
- EncryptedVault (encrypt/decrypt/chunking/tamper detection/copy/delete)
- LoginGuard brute-force protection & PBKDF2 session token (including non-ASCII password)
- HTTP security headers, XSS-safe attachment download (SVG forced attachment)
- Real-time Transfer + SSE EventBus + Promote-to-Memo independent vault cloning
- Burn-After-Read & TTL auto-expiry cleanup
- Attachment-only Memo creation & Telegram Bot photo/document dispatch
- DOM ID parity between static/index.html and static/app.js
- LF line ending verification on fleet.sh
"""

import io
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TMP_DATA = BASE_DIR / "_tmp_test_transfer_sec"

# Point TeleMemo Hub strictly to temp dir inside D:\antigravity\tele-memo-hub
if TMP_DATA.exists():
    shutil.rmtree(TMP_DATA)
TMP_DATA.mkdir(parents=True, exist_ok=True)
os.environ["BOT_DATA_DIR"] = str(TMP_DATA)
os.environ["BOT_ENV_FILE"] = str(TMP_DATA / ".env")
os.environ["WEB_PASSWORD"] = "密保Pass!2026"
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["TELEGRAM_CHAT_ID"] = "8300431826"

sys.path.insert(0, str(BASE_DIR))

import app  # noqa: E402
from core.db import db  # noqa: E402
from core.telegram_bot import bot_engine  # noqa: E402
from core.vault import EncryptedVault, LoginGuard, login_guard, vault  # noqa: E402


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


def send_http(method: str, path: str, body: bytes = b"", headers: dict = None, client_ip: str = "10.0.0.9"):
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    hdr_lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
    for k, v in hdrs.items():
        hdr_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8") + body

    sock = DummySocket(raw_req)

    class DummyServer:
        server_name = "localhost"
        server_port = 8080

    app.TeleMemoHandler(sock, (client_ip, 54321), DummyServer())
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


def test_vault_and_guard():
    print("[1/7] Testing EncryptedVault & LoginGuard...")
    v_dir = TMP_DATA / "unit_vault"
    v_key = TMP_DATA / "unit_vault.key"
    ev = EncryptedVault(v_dir, v_key)

    # Multi-chunk (> 300KB) payload + plaintext opacity check
    secret_payload = b"TOP_SECRET_MARKER_9999_" + os.urandom(320 * 1024)
    sname = ev.save_blob(secret_payload)
    disk_bytes = (v_dir / sname).read_bytes()
    assert b"TOP_SECRET_MARKER_9999_" not in disk_bytes, "Plaintext leaked onto disk!"
    assert ev.read_blob(sname) == secret_payload, "Vault decrypt mismatch!"

    # Tamper detection (flip 1 bit in ciphertext)
    tampered = bytearray(disk_bytes)
    tampered[30] ^= 0x01
    (v_dir / sname).write_bytes(bytes(tampered))
    try:
        ev.read_blob(sname)
        raise AssertionError("Tampered blob should have raised ValueError!")
    except ValueError:
        pass

    # Independent copy & delete
    sname2 = ev.save_blob(b"hello-vault")
    sname3 = ev.copy_blob(sname2)
    assert sname2 != sname3
    ev.delete_blob(sname2)
    assert not (v_dir / sname2).exists()
    assert ev.read_blob(sname3) == b"hello-vault"

    # LoginGuard 5 fails -> locked
    g = LoginGuard()
    for i in range(4):
        left, lock_sec = g.record_failure("1.2.3.4")
        assert left == 4 - i and lock_sec == 0
    left, lock_sec = g.record_failure("1.2.3.4")
    assert left == 0 and lock_sec == g.LOCK_SECONDS
    assert g.check_locked("1.2.3.4") > 0
    g.record_success("1.2.3.4")
    assert g.check_locked("1.2.3.4") == 0
    print("   OK")


def test_auth_lockout_and_security_headers():
    print("[2/7] Testing Login brute-force lockout, Chinese password & Security Headers...")
    # Trigger 5 bad attempts from attacker IP
    for i in range(4):
        st, hdrs, raw = send_http(
            "POST",
            "/api/auth/login",
            json.dumps({"password": f"wrong-{i}"}).encode("utf-8"),
            {"Content-Type": "application/json"},
            client_ip="198.51.100.77",
        )
        assert st == 403, f"Expected 403 on bad attempt {i+1}, got {st}"
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("x-frame-options") == "DENY"
        assert hdrs.get("referrer-policy") == "no-referrer"
        assert "script-src 'self'" in (hdrs.get("content-security-policy") or "")

    # 5th failure locks IP (429)
    st, _, _ = send_http(
        "POST",
        "/api/auth/login",
        json.dumps({"password": "wrong-5"}).encode("utf-8"),
        {"Content-Type": "application/json"},
        client_ip="198.51.100.77",
    )
    assert st == 429, f"Expected 429 on 5th bad attempt, got {st}"

    # Even valid password from locked IP must be blocked (429)
    st, _, _ = send_http(
        "POST",
        "/api/auth/login",
        json.dumps({"password": "密保Pass!2026"}).encode("utf-8"),
        {"Content-Type": "application/json"},
        client_ip="198.51.100.77",
    )
    assert st == 429, f"Locked IP should stay blocked with 429, got {st}"

    # Valid login from clean IP with non-ASCII Chinese password succeeds
    st, _, raw = send_http(
        "POST",
        "/api/auth/login",
        json.dumps({"password": "密保Pass!2026"}).encode("utf-8"),
        {"Content-Type": "application/json"},
        client_ip="10.0.0.5",
    )
    assert st == 200, f"Expected 200 valid login, got {st}: {raw}"
    token = json.loads(raw.decode("utf-8"))["token"]
    assert len(token) == 64

    # Static page also carries CSP & security headers
    st, hdrs, html_bytes = send_http("GET", "/")
    assert st == 200 and b"TeleMemo" in html_bytes
    assert hdrs.get("x-frame-options") == "DENY"
    assert "script-src 'self'" in (hdrs.get("content-security-policy") or "")
    print("   OK")
    return token


def test_memo_attachments_and_svg_xss(token: str):
    print("[3/7] Testing Memo attachments (attachment-only memo + SVG XSS defense)...")
    auth = {"Authorization": f"Bearer {token}"}

    # Attachment-only memo (empty text allowed with has_attachments=True)
    st, _, raw = send_http(
        "POST",
        "/api/memos",
        json.dumps({"uid": "imgdoc1", "title": "收据图片", "content": "", "has_attachments": True}).encode("utf-8"),
        {**auth, "Content-Type": "application/json"},
    )
    assert st == 201, f"Expected 201, got {st}: {raw}"
    memo_id = json.loads(raw.decode("utf-8"))["memo"]["id"]

    # Upload a safe raster PNG
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    st, _, raw = send_http(
        "POST",
        f"/api/attachments?owner_type=memo&owner_id={memo_id}",
        png_bytes,
        {
            **auth,
            "Content-Type": "application/octet-stream",
            "X-File-Name": urllib.parse.quote("收据.png"),
            "X-File-Mime": "image/png",
            "X-Is-Image": "1",
        },
    )
    assert st == 201, f"PNG upload failed: {st} {raw}"
    png_att = json.loads(raw.decode("utf-8"))["attachment"]
    assert png_att["is_image"] is True

    # Download PNG inline
    st, hdrs, dl_bytes = send_http("GET", f"/api/attachments/{png_att['id']}", headers=auth)
    assert st == 200 and dl_bytes == png_bytes
    assert hdrs.get("content-type") == "image/png"
    assert hdrs.get("content-disposition", "").startswith("inline;")

    # Upload an SVG trying to spoof X-Is-Image=1 -> MUST be forced to attachment/octet-stream!
    svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    st, _, raw = send_http(
        "POST",
        f"/api/attachments?owner_type=memo&owner_id={memo_id}",
        svg_bytes,
        {
            **auth,
            "Content-Type": "application/octet-stream",
            "X-File-Name": urllib.parse.quote("evil.svg"),
            "X-File-Mime": "image/svg+xml",
            "X-Is-Image": "1",
        },
    )
    assert st == 201
    svg_att = json.loads(raw.decode("utf-8"))["attachment"]
    assert svg_att["is_image"] is False, "SVG must never be classified as inline safe image!"

    st, hdrs, dl_svg = send_http("GET", f"/api/attachments/{svg_att['id']}", headers=auth)
    assert st == 200 and dl_svg == svg_bytes
    assert hdrs.get("content-type") == "application/octet-stream"
    assert hdrs.get("content-disposition", "").startswith("attachment;")
    assert hdrs.get("x-content-type-options") == "nosniff"
    print("   OK")
    return memo_id


def test_transfer_sse_promote_and_burn(token: str):
    print("[4/7] Testing Transfer -> SSE EventBus -> Promote to Memo (independent vault clone) -> Burn...")
    auth = {"Authorization": f"Bearer {token}"}
    q = app.transfer_bus.subscribe()
    try:
        # 1. Create transfer with deferred publish (for attaching file)
        st, _, raw = send_http(
            "POST",
            "/api/transfers",
            json.dumps(
                {
                    "content": "手机发给电脑的一段重要文字",
                    "sender_device": "📱 iPhone",
                    "ttl_minutes": 60,
                    "has_attachments": True,
                    "defer_publish": True,
                }
            ).encode("utf-8"),
            {**auth, "Content-Type": "application/json"},
        )
        assert st == 201
        tr_id = json.loads(raw.decode("utf-8"))["transfer"]["id"]
        assert q.empty(), "Deferred transfer should not publish before finalize!"

        # 2. Upload file attachment to transfer
        pdf_bytes = b"%PDF-1.4\nTEST_BINARY_CONTENT_ABC123\n"
        st, _, raw = send_http(
            "POST",
            f"/api/attachments?owner_type=transfer&owner_id={tr_id}",
            pdf_bytes,
            {
                **auth,
                "Content-Type": "application/octet-stream",
                "X-File-Name": urllib.parse.quote("发票.pdf"),
                "X-File-Mime": "application/pdf",
            },
        )
        assert st == 201
        tr_att_id = json.loads(raw.decode("utf-8"))["attachment"]["id"]

        # 3. Finalize WITH save_to_memo=True (Option 1!)
        st, _, raw = send_http(
            "POST",
            f"/api/transfers/{tr_id}/finalize",
            json.dumps(
                {
                    "save_to_memo": True,
                    "memo_opts": {"uid": "syncpdf", "title": "手机传来的发票", "tags": "极速互传,报销"},
                }
            ).encode("utf-8"),
            {**auth, "Content-Type": "application/json"},
        )
        assert st == 200, f"Finalize failed: {st} {raw}"
        fin_data = json.loads(raw.decode("utf-8"))
        assert fin_data["memo"]["uid"] == "syncpdf"
        assert len(fin_data["memo"]["attachments"]) == 1
        memo_att_id = fin_data["memo"]["attachments"][0]["id"]
        assert memo_att_id != tr_att_id

        # SSE queue must have received the complete 'created' event with attachment + saved_memo_uid!
        sse_msg = json.loads(q.get_nowait())
        assert sse_msg["type"] == "created"
        assert sse_msg["transfer"]["saved_memo_uid"] == "syncpdf"
        assert len(sse_msg["transfer"]["attachments"]) == 1

        # 4. Delete the transfer -> Transfer attachment must vanish, Memo's cloned attachment MUST SURVIVE!
        tr_raw_att = db.get_attachment_raw(tr_att_id)
        tr_blob_path = vault.vault_dir / tr_raw_att["storage_name"]
        assert tr_blob_path.exists()

        st, _, _ = send_http("DELETE", f"/api/transfers/{tr_id}", headers=auth)
        assert st == 200
        assert not tr_blob_path.exists(), "Deleted transfer blob should be removed from disk!"

        sse_del = json.loads(q.get_nowait())
        assert sse_del["type"] == "deleted" and tr_id in sse_del["ids"]

        # Memo attachment is still intact and decrypts identically!
        st, _, memo_pdf = send_http("GET", f"/api/attachments/{memo_att_id}", headers=auth)
        assert st == 200 and memo_pdf == pdf_bytes, "Promoted memo attachment should survive transfer deletion!"

        # 5. Burn-After-Read test
        st, _, raw = send_http(
            "POST",
            "/api/transfers",
            json.dumps({"content": "一次性密钥XYZ", "burn_after_read": True, "ttl_minutes": 10}).encode("utf-8"),
            {**auth, "Content-Type": "application/json"},
        )
        assert st == 201
        burn_id = json.loads(raw.decode("utf-8"))["transfer"]["id"]
        _ = q.get_nowait()  # consume created event

        st, _, raw = send_http("POST", f"/api/transfers/{burn_id}/burn", b"{}", {**auth, "Content-Type": "application/json"})
        assert st == 200 and json.loads(raw.decode("utf-8"))["burned"] is True
        assert db.get_transfer(burn_id) is None
        sse_burn = json.loads(q.get_nowait())
        assert sse_burn["type"] == "deleted" and burn_id in sse_burn["ids"]

        # 6. Auto-expiry purge test
        st, _, raw = send_http(
            "POST",
            "/api/transfers",
            json.dumps({"content": "即将过期项", "ttl_minutes": 1}).encode("utf-8"),
            {**auth, "Content-Type": "application/json"},
        )
        exp_id = json.loads(raw.decode("utf-8"))["transfer"]["id"]
        with db._connect() as conn:
            conn.execute("UPDATE transfers SET expires_at = ? WHERE id = ?", (int(time.time()) - 5, exp_id))
        purged = db.purge_expired_transfers()
        assert exp_id in purged and db.get_transfer(exp_id) is None
    finally:
        app.transfer_bus.unsubscribe(q)
    print("   OK")


def test_telegram_memo_attachments_dispatch(memo_id: int):
    print("[5/7] Testing Telegram Bot photo/document dispatch for memo attachments...")
    calls = []
    orig_msg = bot_engine.send_message
    orig_photo = bot_engine.send_photo
    orig_doc = bot_engine.send_document
    try:
        bot_engine.send_message = lambda text, chat_id=None, **kw: calls.append(("msg", text)) or {"ok": True}
        bot_engine.send_photo = lambda cid, fname, b, caption="", mime_type="": calls.append(("photo", fname, len(b))) or {"ok": True}
        bot_engine.send_document = lambda cid, fname, b, caption="", mime_type="": calls.append(("doc", fname, len(b))) or {"ok": True}

        memo = db.get_memo_by_id(memo_id)
        sent = bot_engine.send_memo_with_attachments(memo)
        assert sent == 2, f"Expected 2 attachments dispatched, got {sent}"
        assert calls[0][0] == "msg" and "imgdoc1" in calls[0][1]
        assert calls[1][0] == "photo" and calls[1][1] == "收据.png"
        assert calls[2][0] == "doc" and calls[2][1] == "evil.svg"
    finally:
        bot_engine.send_message = orig_msg
        bot_engine.send_photo = orig_photo
        bot_engine.send_document = orig_doc
    print("   OK")


def test_dom_id_parity_and_lf():
    print("[6/7] Checking DOM ID parity (static/app.js vs static/index.html) & LF endings...")
    html_text = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    js_text = (BASE_DIR / "static" / "app.js").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
    # Match static $("#some-id") selectors without template interpolation or descendant spaces
    js_ids = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js_text))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"DOM IDs referenced in app.js missing from index.html: {missing}"

    fleet_bytes = (BASE_DIR / "fleet.sh").read_bytes()
    assert b"\r\n" not in fleet_bytes, "fleet.sh contains CRLF line endings!"
    print(f"   OK ({len(js_ids)} static DOM IDs verified, fleet.sh LF-clean)")


def main():
    try:
        test_vault_and_guard()
        token = test_auth_lockout_and_security_headers()
        memo_id = test_memo_attachments_and_svg_xss(token)
        test_transfer_sse_promote_and_burn(token)
        test_telegram_memo_attachments_dispatch(memo_id)
        test_dom_id_parity_and_lf()
        print("[7/7] All Python backend, security, SSE, and DOM parity checks PASSED!")
    finally:
        if TMP_DATA.exists():
            shutil.rmtree(TMP_DATA, ignore_errors=True)


if __name__ == "__main__":
    main()
