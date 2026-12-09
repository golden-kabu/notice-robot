(() => {
  "use strict";

  const state = {
    token: localStorage.getItem("telememo_token") || "",
    theme: localStorage.getItem("telememo_theme") || "light",
    activeTab: "memos",
    memos: [],
    events: [],
    eventFilter: "all",
    clearPasswordFlag: false,
  };

  // ---------------- HELPERS ----------------

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(msg, type = "info") {
    const box = $("#toast-container");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 3000);
  }

  async function api(path, options = {}) {
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    if (state.token) {
      headers["Authorization"] = `Bearer ${state.token}`;
    }
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
    if (resp.status === 401) {
      $("#login-overlay").classList.remove("hidden");
      throw new Error(data.error || "请先输入密码解锁");
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function applyTheme(theme) {
    state.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("telememo_theme", theme);
    $("#theme-toggle").textContent = theme === "dark" ? "☀️" : "🌙";
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    $$(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    $$(".tab-panel").forEach((p) => p.classList.toggle("hidden", p.id !== `tab-${tabName}`));
    if (tabName === "settings") {
      loadSettings();
    }
  }

  async function copyText(text, label = "内容") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制${label}`, "success");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      showToast(`已复制${label}`, "success");
    }
  }

  // ---------------- OVERVIEW & BOT STATUS ----------------

  function renderBotStatus(botStatus) {
    const dot = $("#bot-dot");
    const txt = $("#bot-status-text");
    const badge = $("#settings-bot-badge");
    dot.className = "status-dot";

    if (!botStatus || !botStatus.configured) {
      dot.classList.add("offline");
      txt.textContent = "未配置机器人";
      if (badge) {
        badge.className = "tag tag-warn";
        badge.textContent = "未配置";
      }
      return;
    }

    if (botStatus.connected && botStatus.bot) {
      dot.classList.add("online");
      const uname = botStatus.bot.username ? `@${botStatus.bot.username}` : botStatus.bot.first_name;
      txt.textContent = `${uname} 已连接`;
      if (badge) {
        badge.className = "tag tag-green";
        badge.textContent = `在线 (${uname})`;
      }
    } else {
      dot.classList.add("offline");
      txt.textContent = "机器人连接受阻";
      if (badge) {
        badge.className = "tag tag-danger";
        badge.textContent = botStatus.error ? `连接异常` : "离线";
      }
    }
  }

  async function loadOverview(refreshBot = false) {
    try {
      const res = await api(`/api/overview?refresh_bot=${refreshBot ? "1" : "0"}`);
      $("#badge-memos").textContent = res.stats.memos_total;
      $("#badge-events").textContent = res.stats.events_active;
      renderBotStatus(res.bot_status);
      renderLogs(res.logs || []);
    } catch (e) {
      // Handled silently on background refresh
    }
  }

  // ---------------- MEMOS ----------------

  async function loadMemos() {
    const q = $("#memo-search").value.trim();
    const res = await api(`/api/memos?q=${encodeURIComponent(q)}`);
    state.memos = res.memos || [];
    $("#badge-memos").textContent = state.memos.length;
    $("#memo-count-label").textContent = q
      ? `匹配到 ${state.memos.length} 条便签`
      : `共 ${state.memos.length} 条便签`;
    renderMemos();
  }

  function renderMemos() {
    const container = $("#memo-list");
    if (!state.memos.length) {
      container.innerHTML = `
        <div class="empty-state" style="grid-column: 1 / -1;">
          <h3>📭 暂无便签记录</h3>
          <p>在上方输入自定义 UID 和内容保存后，向 Telegram 机器人发送该 UID 即可随时秒查！</p>
        </div>
      `;
      return;
    }

    container.innerHTML = state.memos
      .map((m) => {
        const tags = (m.tags || "")
          .split(/[,，\s]+/)
          .map((t) => t.trim())
          .filter(Boolean);

        return `
          <article class="memo-card ${m.pinned ? "pinned" : ""}">
            <div>
              <div class="memo-card-top">
                <button type="button" class="uid-badge" data-copy-uid="${escapeHtml(m.uid)}" title="点击复制 UID（发送给 Telegram 机器人即可取回此便签）">
                  🔑 UID: ${escapeHtml(m.uid)}
                </button>
                ${m.pinned ? '<span class="tag tag-warn">📌 置顶</span>' : ""}
              </div>
              <h3 class="memo-title">${escapeHtml(m.title)}</h3>
              <div class="memo-body" style="margin-top: 9px;">${escapeHtml(m.content)}</div>
              ${
                tags.length
                  ? `<div class="memo-tags" style="margin-top: 9px;">${tags
                      .map((t) => `<span class="tag">#${escapeHtml(t)}</span>`)
                      .join("")}</div>`
                  : ""
              }
            </div>

            <div class="memo-footer">
              <span class="memo-time">${escapeHtml(m.updated_at)}</span>
              <div class="card-actions">
                <button type="button" class="btn btn-ghost btn-sm" data-copy-content="${m.id}" title="复制便签内容">📋 复制</button>
                <button type="button" class="btn btn-ghost btn-sm" data-push-memo="${m.id}" title="立即推送此便签到 Telegram">✈️ 发到TG</button>
                <button type="button" class="btn btn-ghost btn-sm" data-edit-memo="${m.id}">✏️ 编辑</button>
                <button type="button" class="btn btn-danger-ghost btn-sm" data-del-memo="${m.id}">🗑️</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  function resetMemoForm() {
    $("#memo-edit-id").value = "";
    $("#memo-form").reset();
    $("#memo-form-title").textContent = "✍️ 快速记录新便签";
    $("#memo-submit-btn").textContent = "💾 保存便签";
    $("#memo-cancel-btn").classList.add("hidden");
  }

  function startEditMemo(memo) {
    $("#memo-edit-id").value = memo.id;
    $("#memo-uid").value = memo.uid;
    $("#memo-title").value = memo.title;
    $("#memo-tags").value = memo.tags || "";
    $("#memo-content").value = memo.content;
    $("#memo-pinned").checked = Boolean(memo.pinned);
    $("#memo-form-title").textContent = `✏️ 编辑便签 [${memo.uid}]`;
    $("#memo-submit-btn").textContent = "💾 更新便签";
    $("#memo-cancel-btn").classList.remove("hidden");
    window.scrollTo({ top: 0, behavior: "smooth" });
    $("#memo-content").focus();
  }

  // ---------------- EVENTS ----------------

  async function loadEvents() {
    const q = $("#event-search").value.trim();
    const res = await api(`/api/events?q=${encodeURIComponent(q)}`);
    state.events = res.events || [];
    updateEventStats();
    renderEvents();
  }

  function updateEventStats() {
    const active = state.events.filter((e) => e.enabled);
    const soon = active.filter((e) => e.days_left >= 0 && e.days_left <= 7);
    $("#stat-events-active").textContent = active.length;
    $("#stat-events-soon").textContent = soon.length;
    $("#badge-events").textContent = active.length;

    // Group numeric costs by currency
    const totals = {};
    for (const ev of active) {
      if (!ev.cost) continue;
      const num = parseFloat(String(ev.cost).replace(/[^0-9.-]/g, ""));
      if (!isNaN(num) && num > 0) {
        const cur = ev.currency || "CNY";
        totals[cur] = (totals[cur] || 0) + num;
      }
    }
    const parts = Object.entries(totals).map(([cur, sum]) => `${cur} ${sum.toFixed(2)}`);
    $("#stat-events-cost").textContent = parts.length ? parts.join(" ｜ ") : "暂无记录费用";
  }

  function renderEvents() {
    const container = $("#event-list");
    let list = state.events;
    if (state.eventFilter === "active") {
      list = list.filter((e) => e.enabled);
    } else if (state.eventFilter === "soon") {
      list = list.filter((e) => e.enabled && e.days_left >= 0 && e.days_left <= 7);
    } else if (state.eventFilter === "paused") {
      list = list.filter((e) => !e.enabled);
    }

    if (!list.length) {
      container.innerHTML = `
        <div class="empty-state">
          <h3>🗓 暂无符合条件的事件提醒</h3>
          <p>点击右上角「➕ 添加事件」，设置事件周期、提醒周期、费用与网址，机器人将按时自动通知你！</p>
        </div>
      `;
      return;
    }

    container.innerHTML = list
      .map((ev) => {
        let dueTag = "";
        let urgencyClass = "";
        if (!ev.enabled) {
          dueTag = `<span class="tag">⏸ 已暂停</span>`;
        } else if (ev.days_left < 0) {
          dueTag = `<span class="tag tag-danger">⚠️ 已逾期 ${Math.abs(ev.days_left)} 天</span>`;
          urgencyClass = "due-urgent";
        } else if (ev.days_left === 0) {
          dueTag = `<span class="tag tag-danger">🔥 今天到期</span>`;
          urgencyClass = "due-urgent";
        } else if (ev.days_left <= 7) {
          dueTag = `<span class="tag tag-warn">⏳ 剩余 ${ev.days_left} 天</span>`;
          urgencyClass = "due-soon";
        } else {
          dueTag = `<span class="tag tag-green">剩余 ${ev.days_left} 天</span>`;
        }

        return `
          <article class="event-card ${!ev.enabled ? "paused" : ""} ${urgencyClass}">
            <div class="event-top">
              <div class="event-title-row">
                <h3 class="event-name">${escapeHtml(ev.name)}</h3>
                ${dueTag}
                ${ev.cost_text ? `<span class="cost-badge">💰 ${escapeHtml(ev.cost_text)}</span>` : ""}
              </div>
              ${
                ev.url
                  ? `<a href="${escapeHtml(ev.url)}" target="_blank" rel="noopener noreferrer" class="btn btn-outline btn-sm">🌐 打开网址 ↗</a>`
                  : ""
              }
            </div>

            <div class="event-meta-grid">
              <div class="meta-item">
                <span>📅 目标日期 / 事件周期</span>
                <strong>${escapeHtml(ev.event_date)} · ${escapeHtml(ev.event_cycle_text)}</strong>
              </div>
              <div class="meta-item">
                <span>🔁 Telegram 提醒周期</span>
                <strong>${escapeHtml(ev.remind_cycle_text)}</strong>
              </div>
              <div class="meta-item">
                <span>⏰ 下次自动提醒时间</span>
                <strong>${ev.next_remind_str ? escapeHtml(ev.next_remind_str) : "已暂停 / 无后续计划"}</strong>
              </div>
              ${
                ev.url
                  ? `<div class="meta-item">
                      <span>🔗 关联网址</span>
                      <a href="${escapeHtml(ev.url)}" target="_blank" rel="noopener noreferrer" class="event-link">${escapeHtml(ev.url)}</a>
                    </div>`
                  : ""
              }
            </div>

            ${ev.notes ? `<div class="muted" style="font-size: 0.85rem;">📝 备注：${escapeHtml(ev.notes)}</div>` : ""}

            <div class="event-bottom">
              <span class="memo-time">
                ${ev.last_reminded_str ? `上次提醒：${escapeHtml(ev.last_reminded_str)}` : `创建于：${escapeHtml(ev.created_at)}`}
              </span>
              <div class="btn-wrap">
                <button type="button" class="btn btn-outline btn-sm" data-test-ev="${ev.id}">🔔 立即测试提醒</button>
                ${
                  ev.enabled
                    ? `<button type="button" class="btn btn-outline btn-sm" data-done-ev="${ev.id}">✅ 本期已办/顺延</button>`
                    : ""
                }
                <button type="button" class="btn btn-ghost btn-sm" data-toggle-ev="${ev.id}">
                  ${ev.enabled ? "⏸ 暂停" : "▶️ 启用"}
                </button>
                <button type="button" class="btn btn-ghost btn-sm" data-edit-ev="${ev.id}">✏️ 编辑</button>
                <button type="button" class="btn btn-danger-ghost btn-sm" data-del-ev="${ev.id}">🗑️</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  // Event Modal logic
  function todayIso() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function updateEventPreview() {
    const mode = document.querySelector('input[name="ev-remind-mode"]:checked').value;
    const preset = $("#ev-cycle-preset").value;
    let evCycleDesc = "";
    if (preset === "custom") {
      const cv = $("#ev-cycle-val").value || 1;
      const cu = $("#ev-cycle-unit").selectedOptions[0].textContent;
      evCycleDesc = `每 ${cv} ${cu}`;
    } else {
      evCycleDesc = $("#ev-cycle-preset").selectedOptions[0].textContent;
    }

    let remDesc = "";
    if (mode === "interval") {
      const u = $("#ev-int-unit").value;
      const v = $("#ev-int-val").value || 1;
      const t = $("#ev-remind-time").value || "09:00";
      if (u === "once") {
        remDesc = `在目标日期当天 ${t} 发送单次提醒`;
      } else {
        const uLabel = $("#ev-int-unit").selectedOptions[0].textContent;
        remDesc = `每隔 ${v} ${uLabel}（基准时间 ${t}）通过 Telegram 循环提醒`;
      }
    } else {
      const adv = $("#ev-adv-days").value || 0;
      const freqText = $("#ev-adv-freq").selectedOptions[0].textContent;
      const t = $("#ev-adv-time").value || "09:00";
      remDesc = `${adv > 0 ? `在目标日前 ${adv} 天开始` : "在目标日当天"}，${freqText}（${t}），到期后自动按「${evCycleDesc}」顺延下一期`;
    }
    $("#ev-schedule-preview").textContent = `💡 计划预览：事件周期为【${evCycleDesc}】；机器人将【${remDesc}】。`;
  }

  function openEventModal(ev = null) {
    $("#event-form").reset();
    if (!ev) {
      $("#event-modal-title").textContent = "➕ 添加新事件";
      $("#ev-id").value = "";
      $("#ev-date").value = todayIso();
      $("#ev-cycle-preset").value = "1:month";
      $("#ev-cycle-custom-box").classList.add("hidden");
      document.querySelector('input[name="ev-remind-mode"][value="interval"]').checked = true;
      $("#remind-mode-interval").classList.remove("hidden");
      $("#remind-mode-advance").classList.add("hidden");
      $("#ev-enabled").checked = true;
    } else {
      $("#event-modal-title").textContent = `✏️ 编辑事件：${ev.name}`;
      $("#ev-id").value = ev.id;
      $("#ev-name").value = ev.name;
      $("#ev-date").value = ev.event_date;

      const key = `${ev.event_cycle_val}:${ev.event_cycle_unit}`;
      const presetOpts = Array.from($("#ev-cycle-preset").options).map((o) => o.value);
      if (presetOpts.includes(key)) {
        $("#ev-cycle-preset").value = key;
        $("#ev-cycle-custom-box").classList.add("hidden");
      } else if (ev.event_cycle_unit === "once") {
        $("#ev-cycle-preset").value = "1:once";
        $("#ev-cycle-custom-box").classList.add("hidden");
      } else {
        $("#ev-cycle-preset").value = "custom";
        $("#ev-cycle-custom-box").classList.remove("hidden");
        $("#ev-cycle-val").value = ev.event_cycle_val;
        $("#ev-cycle-unit").value = ev.event_cycle_unit;
      }

      const mode = ev.remind_mode || "interval";
      document.querySelector(`input[name="ev-remind-mode"][value="${mode}"]`).checked = true;
      $("#remind-mode-interval").classList.toggle("hidden", mode !== "interval");
      $("#remind-mode-advance").classList.toggle("hidden", mode !== "advance");

      if (mode === "interval") {
        $("#ev-int-val").value = ev.remind_val || 1;
        $("#ev-int-unit").value = ev.remind_unit || "day";
        $("#ev-remind-time").value = ev.remind_time || "09:00";
      } else {
        $("#ev-adv-days").value = ev.advance_days ?? 3;
        const fKey = `${ev.remind_val}:${ev.remind_unit}`;
        const fOpts = Array.from($("#ev-adv-freq").options).map((o) => o.value);
        $("#ev-adv-freq").value = fOpts.includes(fKey) ? fKey : "1:day";
        $("#ev-adv-time").value = ev.remind_time || "09:00";
      }

      $("#ev-cost").value = ev.cost || "";
      $("#ev-currency").value = ev.currency || "CNY";
      $("#ev-url").value = ev.url || "";
      $("#ev-notes").value = ev.notes || "";
      $("#ev-enabled").checked = Boolean(ev.enabled);
    }

    updateEventPreview();
    $("#event-modal").classList.remove("hidden");
  }

  function closeEventModal() {
    $("#event-modal").classList.add("hidden");
  }

  // ---------------- SETTINGS & MIGRATION ----------------

  function renderLogs(logs) {
    const box = $("#log-list");
    if (!box) return;
    if (!logs.length) {
      box.innerHTML = `<div class="muted" style="font-size: 0.85rem; padding: 8px 0;">暂无运行日志记录</div>`;
      return;
    }
    box.innerHTML = logs
      .map((l) => {
        const icon = l.status === "error" ? "❌" : l.status === "warn" ? "⚠️" : "✅";
        return `
          <div class="log-item">
            <span>${icon} [${escapeHtml(l.kind)}] ${escapeHtml(l.summary)}</span>
            <span class="log-time">${escapeHtml(l.created_at)}</span>
          </div>
        `;
      })
      .join("");
  }

  async function loadSettings() {
    try {
      const res = await api("/api/settings");
      const s = res.settings;
      $("#cfg-bot-token").value = s.TELEGRAM_BOT_TOKEN || "";
      $("#cfg-chat-id").value = s.TELEGRAM_CHAT_ID || "";
      $("#cfg-tz-offset").value = s.TZ_OFFSET || "auto";
      $("#cfg-proxy").value = s.TELEGRAM_PROXY || "";
      $("#cfg-web-password").value = "";
      state.clearPasswordFlag = false;

      const sign = s.resolved_tz_offset >= 0 ? "+" : "";
      $("#tz-current-hint").textContent = `当前生效时区：UTC${sign}${s.resolved_tz_offset}`;
      $("#pwd-status-hint").textContent = s.has_password
        ? "当前状态：🔒 已启用访问密码保护"
        : "当前状态：🔓 免密直接打开";

      renderBotStatus(res.bot_status);
      renderLogs(res.logs || []);
    } catch (e) {
      showToast(e.message, "error");
    }
  }

  // ---------------- EVENT LISTENERS ----------------

  function bindEvents() {
    // Theme toggle
    $("#theme-toggle").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    // Bot pill jumps to settings
    $("#bot-pill").addEventListener("click", () => switchTab("settings"));

    // Tabs
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Login form
    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const pwd = $("#login-password").value;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ password: pwd }),
        });
        state.token = res.token || "";
        localStorage.setItem("telememo_token", state.token);
        $("#login-overlay").classList.add("hidden");
        $("#login-error").classList.add("hidden");
        await initData();
      } catch (err) {
        const errEl = $("#login-error");
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    });

    // Random UID generator
    $("#btn-random-uid").addEventListener("click", () => {
      const chars = "abcdefghjkmnpqrstuvwxyz23456789";
      let uid = "m";
      for (let i = 0; i < 4; i++) uid += chars[Math.floor(Math.random() * chars.length)];
      $("#memo-uid").value = uid;
      $("#memo-content").focus();
    });

    // Ctrl+Enter quick save memo
    $("#memo-content").addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        $("#memo-form").requestSubmit();
      }
    });

    $("#memo-cancel-btn").addEventListener("click", resetMemoForm);

    // Save / Update Memo
    $("#memo-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const editId = $("#memo-edit-id").value;
      const payload = {
        uid: $("#memo-uid").value.trim(),
        title: $("#memo-title").value.trim(),
        tags: $("#memo-tags").value.trim(),
        content: $("#memo-content").value.trim(),
        pinned: $("#memo-pinned").checked,
      };
      try {
        if (editId) {
          await api(`/api/memos/${editId}`, { method: "PUT", body: JSON.stringify(payload) });
          showToast(`便签 [${payload.uid}] 已更新`, "success");
        } else {
          await api("/api/memos", { method: "POST", body: JSON.stringify(payload) });
          showToast(`便签 [${payload.uid}] 已保存！向机器人发送 ${payload.uid} 即可查询`, "success");
        }
        resetMemoForm();
        await loadMemos();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Memo search
    let memoTimer = null;
    $("#memo-search").addEventListener("input", () => {
      clearTimeout(memoTimer);
      memoTimer = setTimeout(loadMemos, 200);
    });

    // Memo card actions delegation
    $("#memo-list").addEventListener("click", async (e) => {
      const uidBtn = e.target.closest("[data-copy-uid]");
      if (uidBtn) {
        copyText(uidBtn.dataset.copyUid, `UID: ${uidBtn.dataset.copyUid}`);
        return;
      }
      const copyBtn = e.target.closest("[data-copy-content]");
      if (copyBtn) {
        const m = state.memos.find((x) => x.id === Number(copyBtn.dataset.copyContent));
        if (m) copyText(m.content, "便签内容");
        return;
      }
      const pushBtn = e.target.closest("[data-push-memo]");
      if (pushBtn) {
        try {
          const res = await api(`/api/memos/${pushBtn.dataset.pushMemo}/push`, { method: "POST" });
          showToast(res.message, "success");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      const editBtn = e.target.closest("[data-edit-memo]");
      if (editBtn) {
        const m = state.memos.find((x) => x.id === Number(editBtn.dataset.editMemo));
        if (m) startEditMemo(m);
        return;
      }
      const delBtn = e.target.closest("[data-del-memo]");
      if (delBtn) {
        const m = state.memos.find((x) => x.id === Number(delBtn.dataset.delMemo));
        if (!m || !confirm(`确定删除便签 [${m.uid}] "${m.title}" 吗？`)) return;
        try {
          await api(`/api/memos/${m.id}`, { method: "DELETE" });
          showToast("便签已删除");
          await loadMemos();
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Event filters & search
    let evTimer = null;
    $("#event-search").addEventListener("input", () => {
      clearTimeout(evTimer);
      evTimer = setTimeout(loadEvents, 200);
    });

    $("#event-filters").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-filter]");
      if (!btn) return;
      state.eventFilter = btn.dataset.filter;
      $$("#event-filters .pill").forEach((p) => p.classList.toggle("active", p === btn));
      renderEvents();
    });

    $("#btn-new-event").addEventListener("click", () => openEventModal(null));
    $("#event-modal-close").addEventListener("click", closeEventModal);
    $("#ev-cancel-btn").addEventListener("click", closeEventModal);
    $("#event-modal").addEventListener("click", (e) => {
      if (e.target.id === "event-modal") closeEventModal();
    });

    // Event form dynamic controls
    $("#ev-cycle-preset").addEventListener("change", () => {
      $("#ev-cycle-custom-box").classList.toggle("hidden", $("#ev-cycle-preset").value !== "custom");
      updateEventPreview();
    });

    $$('input[name="ev-remind-mode"]').forEach((r) => {
      r.addEventListener("change", () => {
        const mode = r.value;
        $("#remind-mode-interval").classList.toggle("hidden", mode !== "interval");
        $("#remind-mode-advance").classList.toggle("hidden", mode !== "advance");
        updateEventPreview();
      });
    });

    [
      "#ev-cycle-val",
      "#ev-cycle-unit",
      "#ev-int-val",
      "#ev-int-unit",
      "#ev-remind-time",
      "#ev-adv-days",
      "#ev-adv-freq",
      "#ev-adv-time",
    ].forEach((sel) => {
      $(sel).addEventListener("input", updateEventPreview);
      $(sel).addEventListener("change", updateEventPreview);
    });

    // Save Event
    $("#event-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("#ev-id").value;
      const preset = $("#ev-cycle-preset").value;
      let event_cycle_val = 1;
      let event_cycle_unit = "month";
      if (preset === "custom") {
        event_cycle_val = Number($("#ev-cycle-val").value || 1);
        event_cycle_unit = $("#ev-cycle-unit").value;
      } else {
        const [v, u] = preset.split(":");
        event_cycle_val = Number(v);
        event_cycle_unit = u;
      }

      const remind_mode = document.querySelector('input[name="ev-remind-mode"]:checked').value;
      let remind_val = 1;
      let remind_unit = "day";
      let advance_days = 3;
      let remind_time = "09:00";

      if (remind_mode === "interval") {
        remind_unit = $("#ev-int-unit").value;
        remind_val = remind_unit === "once" ? 1 : Number($("#ev-int-val").value || 1);
        remind_time = $("#ev-remind-time").value || "09:00";
      } else {
        advance_days = Number($("#ev-adv-days").value || 0);
        const [fv, fu] = $("#ev-adv-freq").value.split(":");
        remind_val = Number(fv);
        remind_unit = fu;
        remind_time = $("#ev-adv-time").value || "09:00";
      }

      const payload = {
        name: $("#ev-name").value.trim(),
        event_date: $("#ev-date").value,
        event_cycle_val,
        event_cycle_unit,
        remind_mode,
        remind_val,
        remind_unit,
        advance_days,
        remind_time,
        cost: $("#ev-cost").value.trim(),
        currency: $("#ev-currency").value,
        url: $("#ev-url").value.trim(),
        notes: $("#ev-notes").value.trim(),
        enabled: $("#ev-enabled").checked,
      };

      try {
        if (id) {
          await api(`/api/events/${id}`, { method: "PUT", body: JSON.stringify(payload) });
          showToast(`事件「${payload.name}」已更新`, "success");
        } else {
          await api("/api/events", { method: "POST", body: JSON.stringify(payload) });
          showToast(`事件「${payload.name}」已创建，将按提醒周期推送到 Telegram`, "success");
        }
        closeEventModal();
        await loadEvents();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Event card actions delegation
    $("#event-list").addEventListener("click", async (e) => {
      const testBtn = e.target.closest("[data-test-ev]");
      if (testBtn) {
        try {
          testBtn.disabled = true;
          const res = await api(`/api/events/${testBtn.dataset.testEv}/test`, { method: "POST" });
          showToast(res.message, "success");
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          testBtn.disabled = false;
        }
        return;
      }

      const doneBtn = e.target.closest("[data-done-ev]");
      if (doneBtn) {
        try {
          const res = await api(`/api/events/${doneBtn.dataset.doneEv}/complete`, { method: "POST" });
          showToast(res.message, "success");
          await loadEvents();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }

      const toggleBtn = e.target.closest("[data-toggle-ev]");
      if (toggleBtn) {
        const ev = state.events.find((x) => x.id === Number(toggleBtn.dataset.toggleEv));
        if (!ev) return;
        try {
          await api(`/api/events/${ev.id}`, {
            method: "PUT",
            body: JSON.stringify({ enabled: !ev.enabled }),
          });
          showToast(ev.enabled ? "已暂停该事件提醒" : "已恢复启用该事件提醒");
          await loadEvents();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }

      const editBtn = e.target.closest("[data-edit-ev]");
      if (editBtn) {
        const ev = state.events.find((x) => x.id === Number(editBtn.dataset.editEv));
        if (ev) openEventModal(ev);
        return;
      }

      const delBtn = e.target.closest("[data-del-ev]");
      if (delBtn) {
        const ev = state.events.find((x) => x.id === Number(delBtn.dataset.delEv));
        if (!ev || !confirm(`确定删除事件「${ev.name}」吗？`)) return;
        try {
          await api(`/api/events/${ev.id}`, { method: "DELETE" });
          showToast("事件已删除");
          await loadEvents();
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Settings & Migration handlers
    $("#btn-toggle-token").addEventListener("click", () => {
      const inp = $("#cfg-bot-token");
      const isPwd = inp.type === "password";
      inp.type = isPwd ? "text" : "password";
      $("#btn-toggle-token").textContent = isPwd ? "🙈 隐藏" : "👁 显示";
    });

    $("#btn-sync-tz").addEventListener("click", () => {
      const offsetHours = -new Date().getTimezoneOffset() / 60;
      $("#cfg-tz-offset").value = String(offsetHours);
      showToast(`已填入当前设备时区 UTC${offsetHours >= 0 ? "+" : ""}${offsetHours}`);
    });

    $("#btn-clear-password").addEventListener("click", () => {
      state.clearPasswordFlag = true;
      $("#cfg-web-password").value = "";
      $("#pwd-status-hint").textContent = "保存后将取消密码保护（免密直接打开）";
      showToast("点击下方「保存系统设置」即可设为免密访问");
    });

    $("#settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const newPwd = $("#cfg-web-password").value.trim();
      const payload = {
        TELEGRAM_BOT_TOKEN: $("#cfg-bot-token").value.trim(),
        TELEGRAM_CHAT_ID: $("#cfg-chat-id").value.trim(),
        TZ_OFFSET: $("#cfg-tz-offset").value.trim() || "auto",
        TELEGRAM_PROXY: $("#cfg-proxy").value.trim(),
      };
      if (newPwd !== "" || state.clearPasswordFlag) {
        payload.update_password = true;
        payload.WEB_PASSWORD = state.clearPasswordFlag ? "" : newPwd;
      }

      try {
        const res = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
        if (typeof res.auth_token === "string") {
          state.token = res.auth_token;
          localStorage.setItem("telememo_token", state.token);
        }
        showToast(res.message, "success");
        await loadSettings();
        await loadEvents();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("#btn-test-tg").addEventListener("click", async () => {
      try {
        $("#btn-test-tg").disabled = true;
        const res = await api("/api/telegram/test", { method: "POST" });
        renderBotStatus(res.bot_status);
        showToast(res.message, "success");
        await loadSettings();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        $("#btn-test-tg").disabled = false;
      }
    });

    $("#btn-export-json").addEventListener("click", () => {
      const inc = $("#export-include-config").checked ? "1" : "0";
      const tokParam = state.token ? `&token=${encodeURIComponent(state.token)}` : "";
      window.location.href = `/api/backup/export?include_config=${inc}${tokParam}`;
      showToast("正在下载备份 JSON 文件...", "success");
    });

    $("#btn-backup-tg").addEventListener("click", async () => {
      try {
        $("#btn-backup-tg").disabled = true;
        const res = await api("/api/telegram/backup", { method: "POST" });
        showToast(res.message, "success");
        await loadSettings();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        $("#btn-backup-tg").disabled = false;
      }
    });

    $("#btn-import-json").addEventListener("click", async () => {
      const fileInput = $("#import-file-input");
      if (!fileInput.files || !fileInput.files[0]) {
        showToast("请先选择要导入的备份 .json 文件", "error");
        return;
      }
      const mode = document.querySelector('input[name="import-mode"]:checked').value;
      if (
        mode === "replace" &&
        !confirm("确认使用备份文件【覆盖替换】当前服务器上的所有便签和事件吗？")
      ) {
        return;
      }

      try {
        const text = await fileInput.files[0].text();
        const parsed = JSON.parse(text);
        const apply_config = $("#import-apply-config").checked;
        const res = await api("/api/backup/import", {
          method: "POST",
          body: JSON.stringify({ payload: parsed, mode, apply_config }),
        });
        if (typeof res.auth_token === "string") {
          state.token = res.auth_token;
          localStorage.setItem("telememo_token", state.token);
        }
        showToast(res.message, "success");
        fileInput.value = "";
        await initData();
        await loadSettings();
      } catch (err) {
        showToast(`导入失败：${err.message}`, "error");
      }
    });

    $("#btn-refresh-logs").addEventListener("click", loadSettings);
  }

  async function initData() {
    await Promise.all([loadOverview(true), loadMemos(), loadEvents()]);
  }

  async function boot() {
    applyTheme(state.theme);
    bindEvents();
    try {
      const auth = await fetch("/api/auth/status", {
        headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
      }).then((r) => r.json());

      if (auth.auth_required && !auth.authenticated) {
        $("#login-overlay").classList.remove("hidden");
        return;
      }
      await initData();
    } catch (e) {
      showToast("连接后端服务失败，请确认服务已启动", "error");
    }

    // Periodic status sync every 30s
    setInterval(() => {
      if ($("#login-overlay").classList.contains("hidden")) {
        loadOverview(false);
      }
    }, 30000);
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
