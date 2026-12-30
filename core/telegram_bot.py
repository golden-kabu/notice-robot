import datetime
import html
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Optional

from core.config import ConfigManager, config
from core.db import Database, db, parse_date_safe
from core.vault import vault

UNIT_LABELS = {
    "once": "一次性",
    "minute": "分钟",
    "hour": "小时",
    "day": "天",
    "week": "周",
    "month": "个月",
    "year": "年",
}

CURRENCY_SYMBOLS = {
    "CNY": "¥",
    "USD": "$",
    "EUR": "€",
    "HKD": "HK$",
    "GBP": "£",
    "JPY": "JP¥",
    "USDT": "USDT ",
}

EVENT_CATEGORY_ICONS = {
    "手机号到期": "📱",
    "VPS续费": "🖥️",
    "软件订阅": "📦",
    "未来计划": "🗓️",
    "生活账单": "💳",
    "其他事项": "📌",
}


def get_category_icon(category: str) -> str:
    return EVENT_CATEGORY_ICONS.get((category or "").strip(), "📂")


def format_event_cycle_text(ev: dict) -> str:
    u = ev.get("event_cycle_unit", "month")
    v = int(ev.get("event_cycle_val") or 1)
    if u == "once":
        return "一次性事件"
    if v == 1 and u == "day":
        return "每天"
    if v == 1 and u == "week":
        return "每周"
    if v == 1 and u == "month":
        return "每月"
    if v == 3 and u == "month":
        return "每季度 (3个月)"
    if v == 6 and u == "month":
        return "每半年 (6个月)"
    if v == 1 and u == "year":
        return "每年"
    return f"每 {v} {UNIT_LABELS.get(u, u)}"


def format_remind_cycle_text(ev: dict) -> str:
    mode = ev.get("remind_mode", "interval")
    u = ev.get("remind_unit", "day")
    v = int(ev.get("remind_val") or 1)
    r_time = ev.get("remind_time", "09:00")
    if mode == "advance":
        adv = int(ev.get("advance_days") or 0)
        prefix = f"到期前 {adv} 天" if adv > 0 else "到期当天"
        if u == "once":
            return f"{prefix} {r_time} 提醒一次"
        freq = f"每 {v} {UNIT_LABELS.get(u, u)}" if not (v == 1 and u == "day") else "每天"
        return f"{prefix}起，{freq} {r_time} 提醒"
    else:
        if u == "once":
            return f"单次提醒 ({r_time})"
        if v == 1 and u == "day":
            return f"每天 {r_time}"
        if v == 1 and u == "week":
            return f"每周 ({r_time})"
        if v == 1 and u == "month":
            return f"每月 ({r_time})"
        if u in ("minute", "hour"):
            return f"每 {v} {UNIT_LABELS.get(u, u)}"
        return f"每 {v} {UNIT_LABELS.get(u, u)} ({r_time})"


def format_cost_text(ev: dict) -> str:
    cost = str(ev.get("cost") or "").strip()
    if not cost:
        return "无"
    curr = str(ev.get("currency") or "CNY").strip()
    sym = CURRENCY_SYMBOLS.get(curr, "")
    return f"{sym}{cost} ({curr})" if sym else f"{cost} {curr}"


class TelegramEngine:
    def __init__(self, cfg: ConfigManager = config, database: Database = db):
        self.cfg = cfg
        self.db = database
        self._stop_event = threading.Event()
        self._offset = 0
        self._bot_info: Optional[dict] = None
        self._last_error: str = ""
        self._poll_thread: Optional[threading.Thread] = None
        self._sched_thread: Optional[threading.Thread] = None

    def _build_opener(self) -> urllib.request.OpenerDirector:
        proxy = self.cfg.get("TELEGRAM_PROXY", "").strip()
        if proxy:
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            return urllib.request.build_opener(handler)
        return urllib.request.build_opener()

    def api_call(self, method: str, payload: Optional[dict] = None, timeout: int = 25) -> dict:
        token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("未配置 TELEGRAM_BOT_TOKEN")

        url = f"https://api.telegram.org/bot{token}/{method}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        opener = self._build_opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                res = json.loads(raw)
                if not res.get("ok"):
                    raise RuntimeError(res.get("description", "Telegram API 返回失败"))
                self._last_error = ""
                return res
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
                err_json = json.loads(err_body)
                desc = err_json.get("description") or str(e)
            except Exception:
                desc = err_body or str(e)
            self._last_error = desc
            raise RuntimeError(f"Telegram HTTP 错误: {desc}") from e
        except Exception as e:
            self._last_error = str(e)
            raise

    @staticmethod
    def _safe_filename(filename: str) -> str:
        clean = str(filename or "file.bin").replace("\r", "").replace("\n", "").replace('"', "'")
        return clean or "file.bin"

    def _send_multipart_file(
        self,
        endpoint: str,
        field_name: str,
        chat_id: str,
        filename: str,
        content_bytes: bytes,
        caption: str = "",
        mime_type: str = "application/octet-stream",
    ) -> dict:
        token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("未配置 TELEGRAM_BOT_TOKEN")

        boundary = f"----TeleMemoBoundary{uuid.uuid4().hex}"
        parts = []

        def add_field(name: str, value: str):
            parts.append(f"--{boundary}\r\n".encode("utf-8"))
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            parts.append(f"{value}\r\n".encode("utf-8"))

        add_field("chat_id", str(chat_id))
        if caption:
            add_field("caption", caption[:1000])

        safe_name = self._safe_filename(filename)
        safe_mime = str(mime_type or "application/octet-stream").replace("\r", "").replace("\n", "")
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8")
        )
        parts.append(f"Content-Type: {safe_mime}\r\n\r\n".encode("utf-8"))
        parts.append(content_bytes)
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))

        body = b"".join(parts)
        url = f"https://api.telegram.org/bot{token}/{endpoint}"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        opener = self._build_opener()
        with opener.open(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if not res.get("ok"):
                raise RuntimeError(res.get("description", "发送文件失败"))
            return res

    def send_document(
        self,
        chat_id: str,
        filename: str,
        content_bytes: bytes,
        caption: str = "",
        mime_type: str = "application/octet-stream",
    ) -> dict:
        return self._send_multipart_file(
            "sendDocument", "document", chat_id, filename, content_bytes, caption=caption, mime_type=mime_type
        )

    def send_photo(
        self,
        chat_id: str,
        filename: str,
        content_bytes: bytes,
        caption: str = "",
        mime_type: str = "image/jpeg",
    ) -> dict:
        return self._send_multipart_file(
            "sendPhoto", "photo", chat_id, filename, content_bytes, caption=caption, mime_type=mime_type
        )

    def download_telegram_file(self, file_id: str) -> bytes:
        token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
        res = self.api_call("getFile", {"file_id": file_id}, timeout=20)
        file_path = res["result"]["file_path"]
        file_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        opener = self._build_opener()
        with opener.open(file_url, timeout=30) as resp:
            return resp.read()

    def get_status(self, refresh: bool = False) -> dict:
        token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = self.cfg.get("TELEGRAM_CHAT_ID", "").strip()
        if not token:
            return {"configured": False, "connected": False, "error": "尚未配置 Bot Token"}
        if refresh or self._bot_info is None:
            try:
                res = self.api_call("getMe", timeout=10)
                self._bot_info = res.get("result")
            except Exception as e:
                return {
                    "configured": True,
                    "connected": False,
                    "chat_id": chat_id,
                    "error": str(e),
                }
        return {
            "configured": True,
            "connected": self._bot_info is not None and not self._last_error,
            "bot": self._bot_info,
            "chat_id": chat_id,
            "error": self._last_error,
        }

    def send_message(
        self,
        text: str,
        chat_id: Optional[str] = None,
        reply_markup: Optional[dict] = None,
        disable_preview: bool = True,
    ) -> dict:
        target = str(chat_id or self.cfg.get("TELEGRAM_CHAT_ID", "")).strip()
        if not target:
            raise RuntimeError("未配置目标 TELEGRAM_CHAT_ID")
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.api_call("sendMessage", payload, timeout=20)

    STAGE_STATUS_ICONS = {"todo": "⬜", "doing": "🔄", "done": "✅"}

    def format_memo_message(self, memo: dict) -> str:
        uid = html.escape(memo["uid"])
        title = html.escape(memo["title"])
        content = html.escape(memo.get("content") or "")
        group_name = str(memo.get("group_name") or "").strip()
        memo_type = memo.get("memo_type") or "standard"
        stages = memo.get("stages") or []
        raw_tags = [t.strip() for t in str(memo.get("tags") or "").replace("，", ",").split(",") if t.strip()]
        tag_str = " ".join(f"#{html.escape(t)}" for t in raw_tags)
        updated_date = html.escape(str(memo.get("updated_at") or "")[:16])
        atts = memo.get("attachments") or []

        icon = "🗂" if memo_type == "staged" else "📌"
        head = f"{icon} <b>{title}</b>  <code>{uid}</code>"
        if group_name:
            head += f"  [📁 {html.escape(group_name)}]"
        lines = [head]

        if memo_type == "staged" and stages:
            done_cnt = sum(1 for st in stages if (st.get("status") or "todo") == "done")
            lines.append(f"<i>多阶段便签 · 共 {len(stages)} 阶段（已完成 {done_cnt}/{len(stages)}）</i>")

        if content:
            lines.append("")
            lines.append(f"<blockquote>{content}</blockquote>")

        if memo_type == "staged" and stages:
            for idx, st in enumerate(stages, 1):
                st_icon = self.STAGE_STATUS_ICONS.get(st.get("status") or "todo", "⬜")
                st_title = html.escape(st.get("title") or f"阶段 {idx}")
                st_content = html.escape(st.get("content") or "")
                st_atts = st.get("attachments") or []
                st_tags = [
                    t.strip()
                    for t in str(st.get("tags") or "").replace("，", ",").split(",")
                    if t.strip()
                ]
                att_badge = f"  📎{len(st_atts)}" if st_atts else ""
                lines.append("")
                lines.append(f"{st_icon} <b>阶段 {idx}：{st_title}</b>{att_badge}")
                if st_content:
                    lines.append(f"<blockquote>{st_content}</blockquote>")
                if st_tags:
                    lines.append("<i>" + " ".join(f"#{html.escape(t)}" for t in st_tags) + "</i>")

        total_atts = len(atts) + sum(len(st.get("attachments") or []) for st in stages)
        if total_atts:
            lines.append(f"📎 共附带 <b>{total_atts}</b> 个加密附件")
        meta_parts = [p for p in (tag_str, updated_date) if p]
        if meta_parts:
            lines.append(f"<i>{'  ·  '.join(meta_parts)}</i>")
        return "\n".join(lines)

    def _send_html_chunked(self, text: str, chat_id: str, limit: int = 3900):
        if len(text) <= limit:
            self.send_message(text, chat_id=chat_id)
            return
        chunks = []
        cur = ""
        for para in text.split("\n\n"):
            cand = f"{cur}\n\n{para}" if cur else para
            if len(cand) <= limit:
                cur = cand
            else:
                if cur:
                    chunks.append(cur)
                if len(para) <= limit:
                    cur = para
                else:
                    chunks.append(para[: limit - 20] + "\n…（内容过长，完整内容请看网页端）")
                    cur = ""
        if cur:
            chunks.append(cur)
        for ch in chunks:
            self.send_message(ch, chat_id=chat_id)

    def _dispatch_attachment_list(self, raw_atts: list[dict], target: str, prefix: str) -> tuple[int, int]:
        sent_count = 0
        e2ee_count = 0
        for att in raw_atts:
            if att.get("is_e2ee"):
                e2ee_count += 1
                continue
            try:
                raw_bytes = vault.read_blob(att["storage_name"])
            except Exception as e:
                self.send_message(
                    f"⚠️ 附件 <code>{html.escape(att['orig_name'])}</code> 读取失败：{html.escape(str(e))}",
                    chat_id=target,
                )
                continue

            caption = f"📎 [{prefix}] {att['orig_name']}"
            if len(raw_bytes) > 48 * 1024 * 1024:
                self.send_message(
                    f"⚠️ 附件 <code>{html.escape(att['orig_name'])}</code> 超过 Telegram Bot 50MB 限制，请前往网页端下载。",
                    chat_id=target,
                )
                continue

            if att.get("is_image") and len(raw_bytes) <= 10 * 1024 * 1024:
                try:
                    self.send_photo(
                        target,
                        att["orig_name"],
                        raw_bytes,
                        caption=caption,
                        mime_type=att.get("mime_type") or "image/jpeg",
                    )
                    sent_count += 1
                    continue
                except Exception:
                    pass

            self.send_document(
                target,
                att["orig_name"],
                raw_bytes,
                caption=caption,
                mime_type=att.get("mime_type") or "application/octet-stream",
            )
            sent_count += 1
        return sent_count, e2ee_count

    def send_memo_with_attachments(self, memo: dict, chat_id: Optional[str] = None) -> int:
        target = str(chat_id or self.cfg.get("TELEGRAM_CHAT_ID", "")).strip()
        if not target:
            raise RuntimeError("未配置目标 TELEGRAM_CHAT_ID")

        self._send_html_chunked(self.format_memo_message(memo), chat_id=target)
        sent_count, e2ee_count = self._dispatch_attachment_list(
            self.db.list_attachments_raw("memo", memo["id"]),
            target=target,
            prefix=memo["uid"],
        )

        for idx, st in enumerate(memo.get("stages") or [], 1):
            st_atts = self.db.list_attachments_raw("memo_stage", st["id"])
            if not st_atts:
                continue
            st_label = str(st.get("title") or f"阶段{idx}")[:16]
            s_sent, s_e2ee = self._dispatch_attachment_list(
                st_atts,
                target=target,
                prefix=f"{memo['uid']} · 阶段{idx} {st_label}",
            )
            sent_count += s_sent
            e2ee_count += s_e2ee

        if e2ee_count > 0:
            self.send_message(
                f"🔐 此便签另有 <b>{e2ee_count}</b> 个端到端加密附件，请前往 TeleMemo 网页端输入口令解密查看。",
                chat_id=target,
            )
        return sent_count

    def format_event_reminder(self, ev: dict, is_test: bool = False) -> tuple[str, Optional[dict]]:
        tz = self.cfg.get_timezone()
        today = datetime.datetime.now(tz=tz).date()
        ev_date = parse_date_safe(ev["event_date"], today)
        diff_days = (ev_date - today).days

        if diff_days == 0:
            due_headline = "🔥 <b>今天到期</b>"
        elif diff_days == 1:
            due_headline = "⚠️ <b>明天到期</b>"
        elif diff_days > 1:
            due_headline = f"⏳ <b>还有 {diff_days} 天</b>"
        else:
            due_headline = f"🚨 <b>已逾期 {abs(diff_days)} 天</b>"

        cat = (ev.get("category") or "未来计划").strip()
        cat_icon = get_category_icon(cat)
        test_prefix = "[测试] " if is_test else ""
        name = html.escape(ev["name"])
        ev_cycle = html.escape(format_event_cycle_text(ev))
        rem_cycle = html.escape(format_remind_cycle_text(ev))
        url = (ev.get("url") or "").strip()
        notes = html.escape(ev.get("notes") or "")

        lines = [
            f"{cat_icon} <b>{test_prefix}{html.escape(cat)}  ·  {name}</b>",
            f"{due_headline}（{html.escape(ev['event_date'])}）",
            "",
        ]

        detail_lines = []
        if ev.get("cost"):
            cost_str = html.escape(format_cost_text(ev))
            detail_lines.append(f"费用：<b>{cost_str}</b>  ·  {ev_cycle}")
        else:
            detail_lines.append(f"周期：{ev_cycle}（{rem_cycle}）")

        if notes:
            detail_lines.append(f"备注：{notes}")
        if url and (url.startswith("http://") or url.startswith("https://")):
            detail_lines.append(f"链接：<a href=\"{html.escape(url)}\">点击打开官网 ↗</a>")

        lines.append("<blockquote>" + "\n".join(detail_lines) + "</blockquote>")

        buttons = []
        if url and (url.startswith("http://") or url.startswith("https://")):
            buttons.append([{"text": "🌐 打开网址", "url": url}])

        action_row = []
        if ev.get("event_cycle_unit") != "once":
            action_row.append({"text": "✅ 已办 · 顺延下期", "callback_data": f"ev_done:{ev['id']}"})
        else:
            action_row.append({"text": "✅ 标记完成", "callback_data": f"ev_done:{ev['id']}"})
        action_row.append({"text": "💤 3小时后提醒", "callback_data": f"ev_snooze:{ev['id']}"})
        buttons.append(action_row)

        return "\n".join(lines), {"inline_keyboard": buttons}

    def send_event_notification(self, ev: dict, is_test: bool = False):
        text, markup = self.format_event_reminder(ev, is_test=is_test)
        self.send_message(text=text, reply_markup=markup)
        tz = self.cfg.get_timezone()
        tag = "测试提醒" if is_test else "事件提醒"
        self.db.add_log("event", f"{tag}已推送：{ev['name']}", "ok", tz=tz)

    def format_savings_summary(self) -> str:
        tz = self.cfg.get_timezone()
        dash = self.db.get_savings_dashboard(tz=tz)
        p_cur = dash["primary_currency"]
        sym = CURRENCY_SYMBOLS.get(p_cur, f"{p_cur} ")

        m_net = dash["this_month"]["net"]
        y_net = dash["this_year"]["net"]
        m_sign = "+" if m_net >= 0 else ""
        y_sign = "+" if y_net >= 0 else ""

        lines = [
            "💰 <b>存款金库总览</b>",
            f"总净值：<b>{sym}{dash['total_net_worth']:,.2f}</b> {p_cur}",
            "",
        ]

        kpi_lines = [
            f"本月净存：<b>{m_sign}{sym}{m_net:,.2f}</b>",
            f"本年净存：<b>{y_sign}{sym}{y_net:,.2f}</b>",
        ]
        if len(dash["by_currency"]) > 1:
            cur_parts = [
                f"{CURRENCY_SYMBOLS.get(i['currency'], '')}{i['balance']:,.2f} {i['currency']}"
                for i in dash["by_currency"]
            ]
            kpi_lines.append("分币种：" + "  |  ".join(cur_parts))
        if dash["annual_interest"] > 0:
            kpi_lines.append(f"预计利息：{sym}{dash['annual_interest']:,.0f}/年（约 {sym}{dash['monthly_interest']:,.0f}/月）")
        lines.append("<blockquote>" + "\n".join(kpi_lines) + "</blockquote>")

        if dash["accounts"]:
            lines.append("\n<b>账户明细</b>")
            for acc in dash["accounts"][:15]:
                a_sym = CURRENCY_SYMBOLS.get(acc["currency"], "")
                excl = " <i>(未计总)</i>" if not acc.get("include_in_total", 1) else ""
                lines.append(
                    f"• {html.escape(acc['name'])}  <code>{a_sym}{float(acc['balance']):,.2f}</code> {acc['currency']}{excl}"
                )
        else:
            lines.append("\n<i>暂未创建账户，发送 /save +1000 工资 可自动建账</i>")

        if dash["goals"]:
            lines.append("\n<b>目标进度</b>")
            for g in dash["goals"][:6]:
                g_sym = CURRENCY_SYMBOLS.get(g["currency"], "")
                pct = max(0.0, float(g["progress_pct"]))
                filled = max(0, min(10, int(round(pct / 10.0))))
                bar = "▓" * filled + "░" * (10 - filled)
                icon = "✅" if g["is_completed"] else "•"
                lines.append(
                    f"{icon} {html.escape(g['name'])}  <code>{bar}</code> <b>{pct:.0f}%</b> "
                    f"({g_sym}{g['current_amount']:,.0f}/{g_sym}{g['target_amount']:,.0f})"
                )

        lines.append("\n<i>快捷记账：<code>/save +2000 工资</code>  或  <code>/save -300 支取</code></i>")
        return "\n".join(lines)

    def send_backup_to_telegram(self) -> dict:
        tz = self.cfg.get_timezone()
        target = self.cfg.get("TELEGRAM_CHAT_ID", "").strip()
        if not target:
            raise RuntimeError("未配置 TELEGRAM_CHAT_ID")
        backup_data = self.db.export_data(tz=tz)
        ts_str = datetime.datetime.now(tz=tz).strftime("%Y%m%d-%H%M%S")
        filename = f"tele-memo-backup-{ts_str}.json"
        content_bytes = json.dumps(backup_data, ensure_ascii=False, indent=2).encode("utf-8")
        s_acc_len = len(backup_data.get("savings_accounts") or [])
        s_rec_len = len(backup_data.get("savings_records") or [])
        caption = (
            f"📦 TeleMemo 数据备份 ({ts_str})\n"
            f"📝 便签：{len(backup_data['memos'])} 条 ｜ 🔔 事件：{len(backup_data['events'])} 个\n"
            f"💰 存款账户：{s_acc_len} 个（流水 {s_rec_len} 笔）\n"
            f"💡 换服务器后，直接把此文件发回给机器人并附言 /restore 即可一键恢复！"
        )
        res = self.send_document(target, filename, content_bytes, caption=caption, mime_type="application/json")
        self.db.add_log("backup", f"已发送备份文件 {filename} 到 Telegram", "ok", tz=tz)
        return res

    # ---------------- BOT POLLING & INTERACTION ----------------

    def _is_authorized(self, user_id: str, chat_id: str) -> bool:
        allowed = self.cfg.get("TELEGRAM_CHAT_ID", "").strip()
        if not allowed:
            return False
        allowed_ids = {x.strip() for x in allowed.split(",") if x.strip()}
        return str(user_id) in allowed_ids or str(chat_id) in allowed_ids

    def _handle_message(self, msg: dict):
        tz = self.cfg.get_timezone()
        chat_id = str(msg.get("chat", {}).get("id", ""))
        user_id = str(msg.get("from", {}).get("id", ""))
        if not chat_id:
            return

        if not self._is_authorized(user_id, chat_id):
            self.db.add_log("auth", f"拦截未授权访问 (User ID: {user_id})", "warn", tz=tz)
            try:
                self.send_message(
                    f"⛔ 未授权访问。\n你的 Telegram ID 为 <code>{html.escape(user_id)}</code>，此机器人仅供主人私人使用。",
                    chat_id=chat_id,
                )
            except Exception:
                pass
            return

        # Handle document upload for 1-click Telegram restore!
        doc = msg.get("document")
        if doc:
            caption = (msg.get("caption") or "").strip().lower()
            fname = (doc.get("file_name") or "").lower()
            if caption in ("/restore", "restore", "恢复", "替换") or (
                fname.startswith("tele-memo-backup") and fname.endswith(".json")
            ):
                try:
                    raw_bytes = self.download_telegram_file(doc["file_id"])
                    payload = json.loads(raw_bytes.decode("utf-8"))
                    stats = self.db.import_data(payload, tz=tz, mode="replace")
                    self.db.add_log(
                        "restore",
                        f"通过 Telegram 恢复数据：{stats['memos_imported']} 便签, {stats['events_imported']} 事件, "
                        f"{stats.get('savings_accounts_imported', 0)} 存款账户",
                        "ok",
                        tz=tz,
                    )
                    self.send_message(
                        "✅ <b>数据一键替换恢复成功！</b>\n"
                        f"📌 已恢复便签：<b>{stats['memos_imported']}</b> 条\n"
                        f"🔔 已恢复事件：<b>{stats['events_imported']}</b> 个\n"
                        f"💰 已恢复存款账户：<b>{stats.get('savings_accounts_imported', 0)}</b> 个"
                        f"（流水 <b>{stats.get('savings_records_imported', 0)}</b> 笔）",
                        chat_id=chat_id,
                    )
                except Exception as e:
                    self.send_message(f"❌ 恢复备份失败：{html.escape(str(e))}", chat_id=chat_id)
                return

        text = (msg.get("text") or "").strip()
        if not text:
            return

        lower_text = text.lower()

        # Commands
        if lower_text in ("/start", "/help", "帮助"):
            help_msg = (
                "👋 <b>TeleMemo 随身管家</b>\n\n"
                "<b>📝 随身便签</b>\n"
                "<blockquote>• 直接发送 <b>UID</b>（如 <code>wifi</code>）立即取回内容\n"
                "• /list — 查看全部便签目录\n"
                "• <code>/add UID 内容</code> — 快速新建或更新便签</blockquote>\n\n"
                "<b>🗓 事件提醒</b>\n"
                "<blockquote>• /events — 按分组查看近期到期与提醒事项</blockquote>\n\n"
                "<b>💰 存款金库</b>\n"
                "<blockquote>• /money — 查看总存款与攒钱目标\n"
                "• <code>/save +2000 工资</code> — 快捷存入（<code>-</code>支取 / <code>=</code>校准，可加 <code>@账户名</code>）</blockquote>\n\n"
                "<b>📦 备份迁移</b>\n"
                "<blockquote>• /backup — 导出完整备份文件\n"
                "• 发送备份 <code>.json</code> 并附言 <code>/restore</code> 一键恢复</blockquote>"
            )
            self.send_message(help_msg, chat_id=chat_id)
            return

        if lower_text in ("/money", "money", "/savings", "存款", "资产", "金库", "/save"):
            self.send_message(self.format_savings_summary(), chat_id=chat_id)
            return

        if lower_text.startswith("/save "):
            raw_args = text[6:].strip()
            tokens = raw_args.split()
            if not tokens:
                self.send_message(self.format_savings_summary(), chat_id=chat_id)
                return

            amt_tok = tokens[0]
            acc_name = ""
            note_parts = []
            for tok in tokens[1:]:
                if tok.startswith("@") and len(tok) > 1 and not acc_name:
                    acc_name = tok[1:]
                else:
                    note_parts.append(tok)

            try:
                if amt_tok.startswith("="):
                    tx_type = "adjust"
                    val = float(amt_tok[1:])
                elif amt_tok.startswith("-"):
                    tx_type = "withdraw"
                    val = abs(float(amt_tok[1:]))
                elif amt_tok.startswith("+"):
                    tx_type = "deposit"
                    val = float(amt_tok[1:])
                else:
                    tx_type = "deposit"
                    val = float(amt_tok)

                acc = self.db.get_or_create_default_savings_account(tz=tz, account_name=acc_name)
                note_str = " ".join(note_parts).strip()
                cat_label = {
                    "deposit": "Telegram快捷存入",
                    "withdraw": "Telegram快捷支取",
                    "adjust": "Telegram余额校准",
                }[tx_type]
                rec = self.db.create_savings_record(
                    {
                        "account_id": acc["id"],
                        "tx_type": tx_type,
                        "amount": val,
                        "category": note_str[:18] if note_str else cat_label,
                        "notes": note_str,
                    },
                    tz=tz,
                )
                dash = self.db.get_savings_dashboard(tz=tz)
                a_sym = CURRENCY_SYMBOLS.get(rec["currency"], "")
                p_sym = CURRENCY_SYMBOLS.get(dash["primary_currency"], "")
                action_title = {"deposit": "➕ 存入成功", "withdraw": "➖ 支取成功", "adjust": "⚖️ 余额已校准"}[tx_type]
                delta_sign = "+" if rec["delta"] >= 0 else ""
                self.db.add_log(
                    "savings",
                    f"Telegram {action_title}: {rec['account_name']} ({delta_sign}{rec['delta']:.2f} {rec['currency']})",
                    "ok",
                    tz=tz,
                )
                self.send_message(
                    f"✅ <b>{action_title}</b>\n\n"
                    f"<blockquote>账户：<b>{html.escape(rec['account_name'])}</b>\n"
                    f"变动：<b>{delta_sign}{a_sym}{rec['delta']:,.2f}</b> {rec['currency']}\n"
                    f"余额：<b>{a_sym}{rec['balance_after']:,.2f}</b> {rec['currency']}</blockquote>\n"
                    f"当前总净值：<b>{p_sym}{dash['total_net_worth']:,.2f}</b> {dash['primary_currency']}",
                    chat_id=chat_id,
                )
            except Exception as e:
                self.send_message(
                    f"❌ 记账失败：{html.escape(str(e))}\n"
                    "💡 示例：\n"
                    "• 存入：<code>/save +2000 发工资</code>\n"
                    "• 指定账户：<code>/save +5000 @招行定期 年终奖</code>\n"
                    "• 支取：<code>/save -300 应急消费</code>\n"
                    "• 校准余额：<code>/save =52000 @余额宝 收益对齐</code>",
                    chat_id=chat_id,
                )
            return

        if lower_text in ("/list", "list", "列表", "便签"):
            memos = self.db.list_memos()
            if not memos:
                self.send_message("📭 还没有保存任何便签。可在网页端新建，或发 <code>/add UID 内容</code> 创建。", chat_id=chat_id)
                return
            item_lines = []
            kb_rows = []
            cur_row = []
            for m in memos[:30]:
                pin = "📌 " if m.get("pinned") else ("🗂 " if m.get("memo_type") == "staged" else "• ")
                grp_badge = f" [{html.escape(m['group_name'])}]" if m.get("group_name") else ""
                stage_cnt = len(m.get("stages") or [])
                stage_badge = f" ({stage_cnt}阶段)" if m.get("memo_type") == "staged" and stage_cnt else ""
                total_atts = len(m.get("attachments") or []) + sum(
                    len(st.get("attachments") or []) for st in (m.get("stages") or [])
                )
                att_icon = f" 📎{total_atts}" if total_atts else ""
                item_lines.append(
                    f"{pin}<code>{html.escape(m['uid'])}</code>{grp_badge}  {html.escape(m['title'])}{stage_badge}{att_icon}"
                )
                if len(m["uid"].encode("utf-8")) <= 48 and len(kb_rows) < 8:
                    cur_row.append({"text": f"{m['uid'][:16]}", "callback_data": f"memo:{m['uid']}"})
                    if len(cur_row) == 3:
                        kb_rows.append(cur_row)
                        cur_row = []
            if cur_row:
                kb_rows.append(cur_row)

            lines = [
                f"📚 <b>便签目录</b>（共 {len(memos)} 条）",
                "",
                "<blockquote>" + "\n".join(item_lines) + "</blockquote>",
                "<i>直接发送 UID 或点击下方按钮查看</i>",
            ]
            if len(memos) > 30:
                lines.append(f"<i>（仅展示前 30 条，其余请在网页端查看）</i>")
            markup = {"inline_keyboard": kb_rows} if kb_rows else None
            self.send_message("\n".join(lines), chat_id=chat_id, reply_markup=markup)
            return

        if lower_text in ("/events", "events", "事件"):
            events = self.db.list_events()
            if not events:
                self.send_message("📭 当前还没有添加任何事件提醒。", chat_id=chat_id)
                return

            today = datetime.datetime.now(tz=tz).date()
            active_evs = [e for e in events if e["enabled"]]
            paused_count = len(events) - len(active_evs)

            # Group active events by category in clean preferred order
            preferred_order = ["手机号到期", "VPS续费", "软件订阅", "生活账单", "未来计划", "其他事项"]
            grouped: dict[str, list[dict]] = {}
            for ev in active_evs:
                cat = (ev.get("category") or "未来计划").strip()
                grouped.setdefault(cat, []).append(ev)

            ordered_cats = [c for c in preferred_order if c in grouped] + [
                c for c in grouped if c not in preferred_order
            ]

            lines = [f"🗓 <b>事件提醒总览</b>（启用 {len(active_evs)} 项）"]
            if not active_evs:
                lines.append("\n<i>当前所有事件均处于暂停状态。</i>")

            for cat in ordered_cats:
                cat_list = sorted(grouped[cat], key=lambda x: x["event_date"])
                icon = get_category_icon(cat)
                lines.append(f"\n<b>{icon} {html.escape(cat)}</b>")
                cat_items = []
                for ev in cat_list[:12]:
                    ev_d = parse_date_safe(ev["event_date"], today)
                    days = (ev_d - today).days
                    if days == 0:
                        d_str = "<b>🔥今天</b>"
                    elif days == 1:
                        d_str = "<b>⚠️明天</b>"
                    elif days < 0:
                        d_str = f"<b>逾{abs(days)}天</b>"
                    elif days <= 7:
                        d_str = f"<b>{days}天后</b>"
                    else:
                        d_str = f"{days}天后"
                    short_date = html.escape(ev["event_date"][5:])
                    cost_part = ""
                    if ev.get("cost"):
                        sym = CURRENCY_SYMBOLS.get(ev.get("currency") or "CNY", "")
                        cost_part = f" · {sym}{html.escape(str(ev['cost']))}"
                    cat_items.append(
                        f"• <b>{html.escape(ev['name'])}</b> — {d_str} ({short_date}){cost_part}"
                    )
                lines.append("<blockquote>" + "\n".join(cat_items) + "</blockquote>")

            if paused_count > 0:
                lines.append(f"\n<i>另有 {paused_count} 项已暂停事件未展开</i>")
            self.send_message("\n".join(lines), chat_id=chat_id)
            return

        if lower_text in ("/backup", "备份"):
            try:
                self.send_backup_to_telegram()
            except Exception as e:
                self.send_message(f"❌ 导出备份失败：{html.escape(str(e))}", chat_id=chat_id)
            return

        if lower_text.startswith("/add "):
            rest = text[5:].strip()
            parts = rest.split(None, 1)
            if len(parts) < 2:
                self.send_message("用法：<code>/add 唯一UID 便签内容</code>\n例如：<code>/add wifi 家里WiFi密码是12345678</code>", chat_id=chat_id)
                return
            uid_arg, content_arg = parts[0].strip(), parts[1].strip()
            try:
                memo, created = self.db.upsert_memo_by_uid(uid_arg, content_arg, tz=tz)
                action = "新建" if created else "更新"
                self.db.add_log("memo", f"通过 Telegram {action}便签 UID: {memo['uid']}", "ok", tz=tz)
                self.send_message(
                    f"✅ 便签已{action}！发送 <code>{html.escape(memo['uid'])}</code> 即可随时调取。\n\n"
                    + self.format_memo_message(memo),
                    chat_id=chat_id,
                )
            except Exception as e:
                self.send_message(f"❌ 保存失败：{html.escape(str(e))}", chat_id=chat_id)
            return

        # Default behavior: treat user input as Memo UID lookup!
        lookup_uid = text[1:].strip() if text.startswith("/") else text.strip()
        memo = self.db.get_memo_by_uid(lookup_uid)
        if memo:
            self.db.add_log("query", f"Telegram 查询便签 UID: {memo['uid']}", "ok", tz=tz)
            self.send_memo_with_attachments(memo, chat_id=chat_id)
            return

        # Fuzzy suggestions if exact UID wasn't matched
        suggestions = self.db.search_memos_fuzzy(lookup_uid, limit=5)
        if suggestions:
            lines = [
                f"❓ 未找到 UID 为 <code>{html.escape(lookup_uid)}</code> 的便签。",
                "你是不是想找以下便签？（点击按钮直接查看）：",
            ]
            kb = []
            for s in suggestions:
                lines.append(f"• <code>{html.escape(s['uid'])}</code> — {html.escape(s['title'])}")
                if len(s["uid"].encode("utf-8")) <= 48:
                    kb.append([{"text": f"📄 查看 {s['uid']} ({s['title'][:14]})", "callback_data": f"memo:{s['uid']}"}])
            self.send_message(
                "\n".join(lines),
                chat_id=chat_id,
                reply_markup={"inline_keyboard": kb} if kb else None,
            )
        else:
            self.send_message(
                f"❓ 未找到 UID 为 <code>{html.escape(lookup_uid)}</code> 的便签。\n"
                "💡 发送 /list 可查看所有已保存的便签 UID。",
                chat_id=chat_id,
            )

    def _handle_callback(self, cb: dict):
        tz = self.cfg.get_timezone()
        cb_id = cb.get("id")
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        chat_id = str(msg.get("chat", {}).get("id", ""))
        user_id = str(cb.get("from", {}).get("id", ""))

        if not self._is_authorized(user_id, chat_id):
            try:
                self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "未授权操作"})
            except Exception:
                pass
            return

        if data.startswith("memo:"):
            uid = data[5:]
            memo = self.db.get_memo_by_uid(uid)
            try:
                self.api_call("answerCallbackQuery", {"callback_query_id": cb_id})
            except Exception:
                pass
            if memo:
                self.send_memo_with_attachments(memo, chat_id=chat_id)
            else:
                self.send_message(f"❓ 便签 <code>{html.escape(uid)}</code> 已不存在。", chat_id=chat_id)

        elif data.startswith("ev_done:"):
            try:
                ev_id = int(data.split(":", 1)[1])
                updated = self.db.complete_event_cycle(ev_id, tz=tz)
                if updated:
                    if updated["enabled"] and updated.get("next_remind_at"):
                        nxt = datetime.datetime.fromtimestamp(updated["next_remind_at"], tz=tz).strftime(
                            "%Y-%m-%d %H:%M"
                        )
                        tip = f"✅ 已顺延至下一周期（目标日：{updated['event_date']}，下次提醒：{nxt}）"
                    else:
                        tip = "✅ 一次性事件已标记完成！"
                    self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "操作成功！"})
                    self.send_message(f"<b>{html.escape(updated['name'])}</b>\n{tip}", chat_id=chat_id)
                    self.db.add_log("event", f"Telegram 标记事件已办：{updated['name']}", "ok", tz=tz)
                else:
                    self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "该事件已删除"})
            except Exception:
                pass

        elif data.startswith("ev_snooze:"):
            try:
                ev_id = int(data.split(":", 1)[1])
                updated = self.db.snooze_event(ev_id, 3 * 3600, tz=tz)
                if updated:
                    nxt = datetime.datetime.fromtimestamp(updated["next_remind_at"], tz=tz).strftime("%H:%M")
                    self.api_call(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": f"已延后，将在 {nxt} 再次提醒"},
                    )
                    self.send_message(
                        f"💤 <b>{html.escape(updated['name'])}</b> 已延后 3 小时（将于 {nxt} 再次提醒）。",
                        chat_id=chat_id,
                    )
            except Exception:
                pass

    def _poll_loop(self):
        while not self._stop_event.is_set():
            token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
            if not token:
                self._stop_event.wait(5.0)
                continue

            try:
                if self._bot_info is None:
                    me = self.api_call("getMe", timeout=10)
                    self._bot_info = me.get("result")
                    # Register bot command menu in Telegram client
                    self.api_call(
                        "setMyCommands",
                        {
                            "commands": [
                                {"command": "list", "description": "查看所有便签 UID 列表"},
                                {"command": "events", "description": "查看所有事件与下次提醒"},
                                {"command": "money", "description": "查看总存款、账户明细与攒钱目标"},
                                {"command": "backup", "description": "导出完整备份文件到聊天窗"},
                                {"command": "help", "description": "使用说明与快捷指令"},
                            ]
                        },
                        timeout=10,
                    )

                res = self.api_call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 20,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=28,
                )
                updates = res.get("result") or []
                for upd in updates:
                    upd_id = upd.get("update_id", 0)
                    if upd_id >= self._offset:
                        self._offset = upd_id + 1
                    try:
                        if "message" in upd:
                            self._handle_message(upd["message"])
                        elif "callback_query" in upd:
                            self._handle_callback(upd["callback_query"])
                    except Exception as inner_e:
                        self.db.add_log("error", f"处理消息异常: {inner_e}", "error", tz=self.cfg.get_timezone())
            except Exception:
                self._stop_event.wait(5.0)

    def _scheduler_loop(self):
        while not self._stop_event.is_set():
            try:
                token = self.cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
                chat_id = self.cfg.get("TELEGRAM_CHAT_ID", "").strip()
                if token and chat_id:
                    now_ts = int(time.time())
                    due_list = self.db.get_due_events(now_ts)
                    tz = self.cfg.get_timezone()
                    for ev in due_list:
                        if self._stop_event.is_set():
                            break
                        try:
                            self.send_event_notification(ev, is_test=False)
                            self.db.mark_event_reminded(ev["id"], now_ts=now_ts, tz=tz)
                        except Exception as send_err:
                            self.db.add_log(
                                "error",
                                f"事件 [{ev['name']}] 推送失败，稍后重试: {send_err}",
                                "error",
                                tz=tz,
                            )
            except Exception:
                pass
            self._stop_event.wait(15.0)

    def reset_bot_cache(self):
        self._bot_info = None
        self._last_error = ""

    def start_background_workers(self):
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self._poll_thread = threading.Thread(target=self._poll_loop, name="TelegramPoller", daemon=True)
        self._sched_thread = threading.Thread(target=self._scheduler_loop, name="EventScheduler", daemon=True)
        self._poll_thread.start()
        self._sched_thread.start()

    def stop(self):
        self._stop_event.set()


bot_engine = TelegramEngine()
