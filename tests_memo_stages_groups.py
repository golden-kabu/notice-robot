#!/usr/bin/env python3
"""
Automated verification suite for TeleMemo Multi-Stage Memos & Custom Memo Groups.
Strictly uses a local temp dir under D:\\antigravity\\tele-memo-hub\\_tmp_test_memo_stages.
"""

import gc
import io
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
TMP_DIR = ROOT_DIR / "_tmp_test_memo_stages"

if TMP_DIR.exists():
    shutil.rmtree(TMP_DIR)
TMP_DIR.mkdir(parents=True, exist_ok=True)

os.environ["BOT_DATA_DIR"] = str(TMP_DIR)
os.environ["BOT_ENV_FILE"] = str(TMP_DIR / ".env")
os.environ["TELEGRAM_BOT_TOKEN"] = "1:TEST"
os.environ["TELEGRAM_CHAT_ID"] = "8300431826"
os.environ["WEB_PASSWORD"] = ""

sys.path.insert(0, str(ROOT_DIR))

# ---- 1. Legacy DB migration (memos without memo_type / group_name) ----
legacy_db = TMP_DIR / "hub.db"
conn = sqlite3.connect(str(legacy_db))
conn.executescript(
    """
    CREATE TABLE memos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid TEXT NOT NULL UNIQUE COLLATE NOCASE,
        title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '',
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """
)
conn.execute(
    "INSERT INTO memos (uid, title, content, tags, pinned, created_at, updated_at) VALUES (?, ?, ?, ?, 0, '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
    ("legacy1", "旧版便签", "旧内容完整保留", "旧标签"),
)
conn.commit()
conn.close()

from core.config import config  # noqa: E402
from core.db import db  # noqa: E402
from core.telegram_bot import TelegramEngine  # noqa: E402
from core.vault import vault  # noqa: E402
import app as app_mod  # noqa: E402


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


def send_http(method: str, path: str, body: bytes = b"", headers: dict = None):
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1:8080"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
    sock = DummySocket(raw)

    class FakeSrv:
        pass

    app_mod.TeleMemoHandler(sock, ("127.0.0.1", 54321), FakeSrv())
    resp_raw = sock._out.getvalue()
    head_b, _, body_b = resp_raw.partition(b"\r\n\r\n")
    status = int(head_b.decode("iso-8859-1").split("\r\n")[0].split()[1])
    return status, body_b


def run_tests():
    tz = config.get_timezone()

    print("[1/7] Verifying non-destructive legacy DB migration...")
    legacy_memo = db.get_memo_by_uid("legacy1")
    assert legacy_memo is not None and legacy_memo["content"] == "旧内容完整保留"
    assert legacy_memo["memo_type"] == "standard"
    assert legacy_memo["group_name"] == ""
    assert legacy_memo["stages"] == []
    print("   OK")

    print("[2/7] Testing custom memo groups CRUD, rename sync & safe delete...")
    g1 = db.create_memo_group("服务器运维", "🖥️", tz=tz)
    g2 = db.create_memo_group("学习计划", "📚", tz=tz)
    assert g1["name"] == "服务器运维" and g1["icon"] == "🖥️"

    dup_err = False
    try:
        db.create_memo_group("服务器运维", "📁", tz=tz)
    except ValueError:
        dup_err = True
    assert dup_err, "Duplicate memo group name must raise ValueError"

    m_std = db.create_memo(
        {"uid": "srv01", "title": "Nuyek 节点", "content": "SSH 隧道 8443", "group_name": "服务器运维"},
        tz=tz,
    )
    assert m_std["group_name"] == "服务器运维"

    # Inline auto-created group
    m_auto = db.create_memo(
        {"uid": "inline01", "title": "临时", "content": "内容", "group_name": "随手新分组"},
        tz=tz,
    )
    assert any(g["name"] == "随手新分组" and g["count"] == 1 for g in db.list_memo_groups())

    # Rename group cascades to memos.group_name
    g1_ren = db.update_memo_group(g1["id"], "VPS集群", "🚀")
    assert g1_ren["name"] == "VPS集群" and g1_ren["icon"] == "🚀" and g1_ren["count"] == 1
    assert db.get_memo_by_uid("srv01")["group_name"] == "VPS集群"

    # Delete group preserves memo as ungrouped
    assert db.delete_memo_group(g1["id"]) is True
    assert db.get_memo_by_uid("srv01")["group_name"] == ""
    assert db.get_memo_by_uid("srv01")["content"] == "SSH 隧道 8443"
    print("   OK")

    print("[3/7] Testing multi-stage memos CRUD, per-stage encrypted attachments & vault cleanup...")
    staged = db.create_memo(
        {
            "uid": "plan01",
            "title": "新服务器上云流程",
            "content": "整体迁移路线图",
            "memo_type": "staged",
            "group_name": "学习计划",
            "tags": "运维, 迁移",
            "stages": [
                {"title": "阶段一：购买与初始化", "content": "配置 SSH 密钥与防火墙", "tags": "初始化", "status": "done"},
                {"title": "阶段二：部署服务", "content": "运行 fleet.sh 与监控", "tags": "部署", "status": "doing"},
                {"title": "阶段三：收尾清理", "content": "检查备份并归档", "tags": "收尾", "status": "todo"},
            ],
        },
        tz=tz,
    )
    assert staged["memo_type"] == "staged"
    assert staged["group_name"] == "学习计划"
    assert len(staged["stages"]) == 3
    s1_id, s2_id, s3_id = [s["id"] for s in staged["stages"]]

    # Attach PNG to stage 1 and text file to stage 3
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    att1 = db.add_attachment("memo_stage", s1_id, "step1.png", "image/png", png_bytes, tz=tz)
    att3 = db.add_attachment("memo_stage", s3_id, "cleanup.txt", "text/plain", b"clean ok", tz=tz)
    att3_raw = db.get_attachment_raw(att3["id"])
    att3_blob_path = vault.vault_dir / att3_raw["storage_name"]
    assert att3_blob_path.is_file()

    fetched = db.get_memo_by_uid("plan01")
    assert len(fetched["stages"][0]["attachments"]) == 1
    assert fetched["stages"][0]["attachments"][0]["id"] == att1["id"]

    # Update stages: reorder (s2 before s1), keep s1 (keeps att1!), drop s3 (must delete att3 blob!), add s4
    updated = db.update_memo(
        staged["id"],
        {
            "memo_type": "staged",
            "group_name": "学习计划",
            "stages": [
                {"id": s2_id, "title": "阶段一（提前）：部署服务", "content": "先部署", "tags": "部署", "status": "done"},
                {"id": s1_id, "title": "阶段二：初始化补全", "content": "补齐防火墙", "tags": "初始化", "status": "doing"},
                {"title": "阶段三：新增验证", "content": "跑端到端验证", "tags": "验收", "status": "todo"},
            ],
        },
        tz=tz,
    )
    assert len(updated["stages"]) == 3
    assert updated["stages"][0]["id"] == s2_id
    assert updated["stages"][1]["id"] == s1_id
    assert len(updated["stages"][1]["attachments"]) == 1 and updated["stages"][1]["attachments"][0]["id"] == att1["id"]
    assert db.get_attachment_raw(att3["id"]) is None, "Removed stage attachment row must be deleted"
    assert not att3_blob_path.exists(), "Removed stage vault blob must be deleted from disk"

    # Quick stage status toggle
    st_upd = db.update_memo_stage(s1_id, {"status": "done"}, tz=tz)
    assert st_upd is not None and st_upd["status"] == "done"
    print("   OK")

    print("[4/7] Testing search across stage content/tags and group filtering...")
    by_stage_content = db.list_memos(search="跑端到端验证")
    assert [m["uid"] for m in by_stage_content] == ["plan01"]
    by_stage_tag = db.list_memos(search="验收")
    assert [m["uid"] for m in by_stage_tag] == ["plan01"]
    by_group = db.list_memos(group="学习计划")
    assert [m["uid"] for m in by_group] == ["plan01"]
    ungrouped = db.list_memos(group="__ungrouped__")
    assert "legacy1" in [m["uid"] for m in ungrouped] and "plan01" not in [m["uid"] for m in ungrouped]
    print("   OK")

    print("[5/7] Testing backup export/import round-trip for groups & staged memos...")
    # Also create a staged memo with EMPTY main content to verify import doesn't drop it
    db.create_memo(
        {
            "uid": "emptyhead",
            "title": "无主内容多阶段",
            "content": "",
            "memo_type": "staged",
            "group_name": "学习计划",
            "stages": [{"title": "第一步", "content": "只写在阶段里", "status": "todo"}],
        },
        tz=tz,
    )
    exported = db.export_data(tz=tz)
    assert "memo_groups" in exported and len(exported["memo_groups"]) >= 2

    db.import_data(exported, tz=tz, mode="replace")
    restored = db.get_memo_by_uid("plan01")
    assert restored is not None and restored["memo_type"] == "staged"
    assert restored["group_name"] == "学习计划"
    assert len(restored["stages"]) == 3
    assert restored["stages"][0]["title"] == "阶段一（提前）：部署服务"
    restored_eh = db.get_memo_by_uid("emptyhead")
    assert restored_eh is not None and len(restored_eh["stages"]) == 1
    assert any(g["name"] == "学习计划" for g in db.list_memo_groups())
    print("   OK")

    print("[6/7] Testing Telegram formatting & stage attachment dispatch...")
    # Attach a fresh image to restored plan01's stage 0
    restored_s0 = restored["stages"][0]["id"]
    att_tg = db.add_attachment("memo_stage", restored_s0, "stage0.png", "image/png", png_bytes, tz=tz)
    att_tg_raw = db.get_attachment_raw(att_tg["id"])
    att_tg_blob = vault.vault_dir / att_tg_raw["storage_name"]
    restored = db.get_memo_by_uid("plan01")

    bot = TelegramEngine()
    sent_msgs = []
    sent_photos = []
    bot.send_message = lambda text, chat_id=None, reply_markup=None, disable_preview=True: sent_msgs.append(text) or {"ok": True}
    bot.send_photo = lambda chat_id, filename, content_bytes, caption="", mime_type="image/jpeg": sent_photos.append((filename, caption)) or {"ok": True}
    bot.send_document = lambda chat_id, filename, content_bytes, caption="", mime_type="application/octet-stream": sent_photos.append((filename, caption)) or {"ok": True}

    msg_text = bot.format_memo_message(restored)
    assert "学习计划" in msg_text and "多阶段便签" in msg_text and "阶段 1：阶段一（提前）：部署服务" in msg_text
    dispatched = bot.send_memo_with_attachments(restored, chat_id="8300431826")
    assert dispatched == 1
    assert len(sent_photos) == 1 and "阶段1" in sent_photos[0][1]

    # Deleting staged memo must purge stage attachment blob from disk
    assert db.delete_memo(restored["id"]) is True
    assert not att_tg_blob.exists(), "Deleting staged memo must remove all stage attachment blobs!"
    print("   OK")

    print("[7/7] Testing HTTP API endpoints & frontend DOM ID parity...")
    st, body = send_http("POST", "/api/memo-groups", json.dumps({"name": "工作项目", "icon": "💼"}).encode())
    assert st == 201
    g_api = json.loads(body.decode())["group"]
    assert g_api["name"] == "工作项目"

    st, body = send_http(
        "POST",
        "/api/memos",
        json.dumps({
            "uid": "api_st",
            "title": "API 多阶段测试",
            "memo_type": "staged",
            "group_name": "工作项目",
            "stages": [{"title": "S1", "content": "hello stage", "status": "todo"}],
        }).encode(),
    )
    assert st == 201
    m_api = json.loads(body.decode())["memo"]
    st_id_api = m_api["stages"][0]["id"]

    st, body = send_http(
        "POST",
        f"/api/attachments?owner_type=memo_stage&owner_id={st_id_api}",
        png_bytes,
        {"Content-Type": "application/octet-stream", "X-File-Name": "api.png", "X-File-Mime": "image/png", "X-Is-Image": "1"},
    )
    assert st == 201

    st, body = send_http("PUT", f"/api/memo-stages/{st_id_api}", json.dumps({"status": "done"}).encode())
    assert st == 200 and json.loads(body.decode())["stage"]["status"] == "done"

    import urllib.parse
    st, body = send_http("GET", "/api/memos?group=" + urllib.parse.quote("工作项目"))
    assert st == 200
    res_list = json.loads(body.decode())
    assert len(res_list["memos"]) == 1 and res_list["memos"][0]["stages"][0]["status"] == "done"
    assert len(res_list["memos"][0]["stages"][0]["attachments"]) == 1

    st, body = send_http("PUT", f"/api/memo-groups/{g_api['id']}", json.dumps({"name": "核心项目", "icon": "🎯"}).encode())
    assert st == 200 and json.loads(body.decode())["group"]["name"] == "核心项目"

    st, body = send_http("DELETE", f"/api/memo-groups/{g_api['id']}")
    assert st == 200 and json.loads(body.decode())["ok"] is True

    # DOM ID parity check for static/index.html vs static/app.js
    html_txt = (ROOT_DIR / "static" / "index.html").read_text(encoding="utf-8")
    js_txt = (ROOT_DIR / "static" / "app.js").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html_txt))
    js_ids = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js_txt))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"Missing DOM IDs in static/index.html: {missing}"
    print(f"   OK ({len(js_ids)} DOM IDs verified)")
    print("ALL_MEMO_STAGES_AND_GROUPS_TESTS_PASSED")


if __name__ == "__main__":
    try:
        run_tests()
    finally:
        gc.collect()
        if TMP_DIR.exists():
            shutil.rmtree(TMP_DIR, ignore_errors=False)
