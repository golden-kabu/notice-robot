(() => {
  "use strict";

  const state = {
    token: localStorage.getItem("telememo_token") || "",
    theme: localStorage.getItem("telememo_theme") || "light",
    hideAmounts: localStorage.getItem("telememo_hide_amounts") === "1",
    activeTab: "memos",
    memos: [],
    events: [],
    eventFilter: "all",
    eventCat: "all",
    eventView: localStorage.getItem("telememo_event_view") || "grouped",
    collapsedCats: JSON.parse(localStorage.getItem("telememo_collapsed_cats") || "[]"),
    savingsDash: null,
    savingsRecords: [],
    clearPasswordFlag: false,
  };

  const CURRENCY_SYMBOLS = {
    CNY: "¥",
    USD: "$",
    HKD: "HK$",
    EUR: "€",
    GBP: "£",
    JPY: "JP¥",
    USDT: "USDT ",
  };

  const ALLOC_COLORS = ["#2563eb", "#10b981", "#f59e0b", "#8b5cf6", "#0ea5e9", "#ec4899", "#64748b"];

  const QUICK_TX_CATS = {
    deposit: ["工资结余", "副业/奖金", "理财收益", "红包/礼金", "日常省下", "报销回款"],
    withdraw: ["应急支取", "大件消费", "旅行支出", "生活补贴", "人情往来"],
    adjust: ["余额校准", "利息盘点", "估值更新"],
  };

  function fmtMoney(amount, currency = "CNY", allowMask = true) {
    const sym = CURRENCY_SYMBOLS[currency] ?? `${currency} `;
    if (allowMask && state.hideAmounts) {
      return `${sym}****.**`;
    }
    const num = Number(amount || 0);
    const sign = num < 0 ? "-" : "";
    const absStr = Math.abs(num).toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    return `${sign}${sym}${absStr}`;
  }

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
    if (tabName === "savings") {
      loadSavings();
    } else if (tabName === "settings") {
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
      if ($("#badge-savings")) {
        $("#badge-savings").textContent = res.stats.savings_accounts ?? 0;
      }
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

  function closeMemoModal() {
    $("#memo-modal").classList.add("hidden");
  }

  function resetMemoForm() {
    $("#memo-edit-id").value = "";
    $("#memo-form").reset();
    $("#memo-form-title").textContent = "✍️ 新建随身便签";
    $("#memo-submit-btn").textContent = "💾 保存便签";
  }

  function openNewMemoModal() {
    resetMemoForm();
    $("#memo-modal").classList.remove("hidden");
    setTimeout(() => $("#memo-uid").focus(), 60);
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
    $("#memo-modal").classList.remove("hidden");
    setTimeout(() => $("#memo-content").focus(), 60);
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

  const CAT_ORDER = ["手机号到期", "VPS续费", "软件订阅", "生活账单", "未来计划", "其他事项"];
  const CAT_ICONS = {
    手机号到期: "📱",
    VPS续费: "🖥️",
    软件订阅: "📦",
    未来计划: "🗓️",
    生活账单: "💳",
    其他事项: "📌",
  };
  const catIcon = (c) => CAT_ICONS[c] || "📂";

  function sortedCats(events) {
    const set = new Set(events.map((e) => e.category || "未来计划"));
    return [...CAT_ORDER.filter((c) => set.has(c)), ...[...set].filter((c) => !CAT_ORDER.includes(c))];
  }

  function renderCatBar() {
    const bar = $("#event-cat-bar");
    if (!bar) return;
    const cats = sortedCats(state.events);
    if (state.eventCat !== "all" && !cats.includes(state.eventCat)) state.eventCat = "all";
    const chip = (key, label, cnt) =>
      `<button type="button" class="cat-chip ${state.eventCat === key ? "active" : ""}" data-cat="${escapeHtml(
        key
      )}">${label}<span class="cat-cnt">${cnt}</span></button>`;
    bar.innerHTML =
      chip("all", "全部分组", state.events.length) +
      cats
        .map((c) =>
          chip(c, `${catIcon(c)} ${escapeHtml(c)}`, state.events.filter((e) => (e.category || "未来计划") === c).length)
        )
        .join("");
  }

  function duePillHtml(ev) {
    if (!ev.enabled) return `<div class="due-pill muted-pill">已暂停<small>${escapeHtml(ev.event_date.slice(5))}</small></div>`;
    const d = ev.days_left;
    let cls = "";
    let big;
    if (d < 0) {
      cls = "urgent";
      big = `逾期${Math.abs(d)}天`;
    } else if (d === 0) {
      cls = "urgent";
      big = "今天";
    } else if (d <= 7) {
      cls = "soon";
      big = `${d} 天`;
    } else {
      big = `${d} 天`;
    }
    return `<div class="due-pill ${cls}">${big}<small>${escapeHtml(ev.event_date.slice(5))}</small></div>`;
  }

  function eventRowHtml(ev) {
    const sub = [`🔄 ${escapeHtml(ev.event_cycle_text)}`];
    if (ev.enabled && ev.next_remind_str) sub.push(`⏰ 下次提醒 ${escapeHtml(ev.next_remind_str.slice(5))}`);
    if (ev.notes) sub.push(`<span class="ev-note-inline" title="${escapeHtml(ev.notes)}">📝 ${escapeHtml(ev.notes)}</span>`);
    return `
      <div class="ev-row ${!ev.enabled ? "paused" : ""}">
        <div class="ev-row-main">
          ${duePillHtml(ev)}
          <div class="ev-info">
            <div class="ev-name-line">
              <span class="ev-title">${escapeHtml(ev.name)}</span>
              ${ev.cost_text ? `<span class="cost-badge">${escapeHtml(ev.cost_text)}</span>` : ""}
              ${ev.url ? `<a class="url-chip" href="${escapeHtml(ev.url)}" target="_blank" rel="noopener noreferrer">🌐 网址 ↗</a>` : ""}
            </div>
            <div class="ev-subline">${sub.map((s) => `<span>${s}</span>`).join("")}</div>
          </div>
        </div>
        <div class="ev-actions">
          ${ev.enabled ? `<button type="button" class="btn btn-outline btn-sm" data-done-ev="${ev.id}" title="本期已办，顺延到下一周期">✅ 已办</button>` : ""}
          <button type="button" class="btn btn-ghost btn-sm" data-test-ev="${ev.id}" title="立即发送一条测试提醒到 Telegram">🔔</button>
          <button type="button" class="btn btn-ghost btn-sm" data-toggle-ev="${ev.id}" title="${ev.enabled ? "暂停提醒" : "恢复提醒"}">${ev.enabled ? "⏸" : "▶️"}</button>
          <button type="button" class="btn btn-ghost btn-sm" data-edit-ev="${ev.id}" title="编辑">✏️</button>
          <button type="button" class="btn btn-danger-ghost btn-sm" data-del-ev="${ev.id}" title="删除">🗑️</button>
        </div>
      </div>`;
  }

  function renderEvents() {
    renderCatBar();
    $$("#event-view-switcher .view-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === state.eventView));
    const container = $("#event-list");
    let list = state.events;
    if (state.eventCat !== "all") {
      list = list.filter((e) => (e.category || "未来计划") === state.eventCat);
    }
    if (state.eventFilter === "active") {
      list = list.filter((e) => e.enabled);
    } else if (state.eventFilter === "soon") {
      list = list.filter((e) => e.enabled && e.days_left >= 0 && e.days_left <= 7);
    } else if (state.eventFilter === "paused") {
      list = list.filter((e) => !e.enabled);
    }

    if (list.length) {
      if (state.eventView === "timeline") {
        const sorted = [...list].sort((a, b) => {
          if (a.enabled !== b.enabled) return a.enabled ? -1 : 1;
          return a.days_left - b.days_left;
        });
        container.innerHTML = `<div class="ev-group"><div class="ev-group-body">${sorted
          .map((ev) => eventRowHtml(ev).replace('<div class="ev-info">', `<div class="ev-info" data-cat-tag="1">`).replace(
            '<span class="ev-title">',
            `<span class="tag">${catIcon(ev.category)} ${escapeHtml(ev.category || "")}</span> <span class="ev-title">`
          ))
          .join("")}</div></div>`;
      } else {
        const cats = sortedCats(list);
        container.innerHTML = cats
          .map((c) => {
            const items = list
              .filter((e) => (e.category || "未来计划") === c)
              .sort((a, b) => (a.enabled !== b.enabled ? (a.enabled ? -1 : 1) : a.days_left - b.days_left));
            const soonN = items.filter((e) => e.enabled && e.days_left <= 7).length;
            const totals = {};
            items.forEach((e) => {
              if (!e.enabled || !e.cost) return;
              const n = parseFloat(String(e.cost).replace(/[^0-9.-]/g, ""));
              if (!isNaN(n) && n > 0) totals[e.currency || "CNY"] = (totals[e.currency || "CNY"] || 0) + n;
            });
            const sub = Object.entries(totals).map(([k, v]) => `${k} ${v.toFixed(2)}`).join(" · ");
            const collapsed = state.collapsedCats.includes(c);
            return `
              <section class="ev-group ${collapsed ? "collapsed" : ""}" data-group="${escapeHtml(c)}">
                <div class="ev-group-header" data-toggle-group="${escapeHtml(c)}">
                  <div class="ev-group-title"><span class="ev-group-icon">${catIcon(c)}</span>${escapeHtml(c)}
                    <span class="badge">${items.length}</span>
                    ${soonN ? `<span class="tag tag-warn">${soonN} 项临期</span>` : ""}
                  </div>
                  <div class="ev-group-right">
                    ${sub ? `<span class="ev-group-subtotal">${escapeHtml(sub)}</span>` : ""}
                    <button type="button" class="btn btn-ghost btn-sm" data-add-in-cat="${escapeHtml(c)}" title="在此分组下新增事件">＋ 添加</button>
                    <span class="ev-chevron">▼</span>
                  </div>
                </div>
                <div class="ev-group-body">${items.map(eventRowHtml).join("")}</div>
              </section>`;
          })
          .join("");
      }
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

  function syncCustomCatOptions() {
    const sel = $("#ev-cat-select");
    const customOpt = sel.querySelector('option[value="__custom__"]');
    Array.from(sel.querySelectorAll("option[data-dynamic-cat]")).forEach((o) => o.remove());
    const dynamicCats = sortedCats(state.events).filter((c) => !CAT_ORDER.includes(c));
    dynamicCats.forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c;
      opt.textContent = `📂 ${c}`;
      opt.setAttribute("data-dynamic-cat", "1");
      sel.insertBefore(opt, customOpt);
    });
  }

  function setEventCategoryField(cat) {
    syncCustomCatOptions();
    const sel = $("#ev-cat-select");
    const custom = $("#ev-cat-custom");
    const known = Array.from(sel.options).map((o) => o.value);
    if (known.includes(cat) && cat !== "__custom__") {
      sel.value = cat;
      custom.classList.add("hidden");
      custom.value = "";
    } else {
      sel.value = "__custom__";
      custom.classList.remove("hidden");
      custom.value = cat;
    }
  }

  function getEventCategoryField() {
    const sel = $("#ev-cat-select").value;
    if (sel === "__custom__") return $("#ev-cat-custom").value.trim() || "其他事项";
    return sel;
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
      setEventCategoryField(state.eventCat !== "all" ? state.eventCat : "未来计划");
    } else {
      $("#event-modal-title").textContent = `✏️ 编辑事件：${ev.name}`;
      $("#ev-id").value = ev.id;
      $("#ev-name").value = ev.name;
      setEventCategoryField(ev.category || "未来计划");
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

  // ---------------- SAVINGS & WEALTH TRACKER ----------------

  function updatePrivacyBtn() {
    const btn = $("#btn-toggle-privacy");
    if (!btn) return;
    btn.textContent = state.hideAmounts ? "🙈 显示金额" : "👁 隐藏金额";
  }

  async function loadSavings() {
    try {
      const res = await api("/api/savings/dashboard");
      state.savingsDash = res.dashboard;
      $("#badge-savings").textContent = state.savingsDash.accounts_count || 0;
      updatePrivacyBtn();
      renderSavingsDashboard();
      await loadSavingsRecords();
    } catch (e) {
      showToast(e.message, "error");
    }
  }

  function renderSavingsDashboard() {
    const d = state.savingsDash;
    if (!d) return;
    const pCur = d.primary_currency || "CNY";
    $("#sav-primary-cur-tag").textContent = `主币种 ${pCur}`;
    $("#sav-total-worth").textContent = fmtMoney(d.total_net_worth, pCur);

    // Multi-currency strip
    if (!d.by_currency || !d.by_currency.length) {
      $("#sav-currency-strip").textContent = "尚未添加存款账户，点击右侧「➕ 存一笔」或「🏦 新增账户」开始攒钱之旅";
    } else {
      $("#sav-currency-strip").textContent =
        "分币种合计：" +
        d.by_currency.map((c) => `${c.currency} ${fmtMoney(c.balance, c.currency)}`).join("  ｜  ");
    }

    // Monthly & Yearly Net
    const mNet = d.this_month.net;
    const mEl = $("#sav-month-net");
    mEl.textContent = (mNet > 0 && !state.hideAmounts ? "+" : "") + fmtMoney(mNet, pCur);
    mEl.className = `kpi-num ${mNet > 0 ? "pos" : mNet < 0 ? "neg" : ""}`;
    $("#sav-month-detail").textContent = `存入 ${fmtMoney(d.this_month.deposit, pCur)} · 支取 ${fmtMoney(
      d.this_month.withdraw,
      pCur
    )}`;

    const yNet = d.this_year.net;
    const yEl = $("#sav-year-net");
    yEl.textContent = (yNet > 0 && !state.hideAmounts ? "+" : "") + fmtMoney(yNet, pCur);
    yEl.className = `kpi-num ${yNet > 0 ? "pos" : yNet < 0 ? "neg" : ""}`;
    $("#sav-year-detail").textContent = `${d.this_year.year}年存入 ${fmtMoney(
      d.this_year.deposit,
      pCur
    )} · 支取 ${fmtMoney(d.this_year.withdraw, pCur)}`;

    // Passive interest
    $("#sav-annual-interest").textContent = `${fmtMoney(d.annual_interest, pCur)} / 年`;
    $("#sav-monthly-interest").textContent = `折合约 ${fmtMoney(d.monthly_interest, pCur)} / 月`;

    // Allocation bar
    const allocBar = $("#sav-alloc-bar");
    const allocLegend = $("#sav-alloc-legend");
    if (!d.by_category || !d.by_category.length) {
      allocBar.innerHTML = `<div class="alloc-seg" style="width:100%; background: var(--border);"></div>`;
      allocLegend.textContent = "添加余额大于 0 的账户后自动展示结构占比";
    } else {
      allocBar.innerHTML = d.by_category
        .map(
          (cat, idx) =>
            `<div class="alloc-seg" style="width:${Math.max(2, cat.pct)}%; background:${
              ALLOC_COLORS[idx % ALLOC_COLORS.length]
            };" title="${escapeHtml(cat.category)}: ${cat.pct}%"></div>`
        )
        .join("");
      allocLegend.textContent = d.by_category
        .slice(0, 3)
        .map((c) => `${c.category} ${c.pct}%`)
        .join(" · ");
    }

    // 6-Month Trend Chart
    const trendBox = $("#sav-trend-chart");
    const trend = d.monthly_trend || [];
    const maxAbs = Math.max(...trend.map((t) => Math.abs(t.net)), 1);
    trendBox.innerHTML = trend
      .map((t) => {
        const pctHeight = t.net === 0 ? 4 : Math.max(8, Math.round((Math.abs(t.net) / maxAbs) * 100));
        const barCls = t.net === 0 ? "zero" : t.net < 0 ? "negative" : "";
        let shortVal = "0";
        if (state.hideAmounts && t.net !== 0) {
          shortVal = "**";
        } else if (t.net !== 0) {
          const sign = t.net > 0 ? "+" : "";
          shortVal =
            Math.abs(t.net) >= 10000
              ? `${sign}${(t.net / 10000).toFixed(1)}w`
              : `${sign}${Math.round(t.net)}`;
        }
        return `
          <div class="trend-col" title="${t.month}：存入 ${t.deposit} / 支取 ${t.withdraw} / 净存 ${t.net}">
            <span class="trend-val">${escapeHtml(shortVal)}</span>
            <div class="trend-bar-wrap">
              <div class="trend-bar ${barCls}" style="height: ${pctHeight}%;"></div>
            </div>
            <span class="trend-month">${escapeHtml(t.label)}</span>
          </div>
        `;
      })
      .join("");

    // Render Goals
    const goalBox = $("#sav-goal-list");
    if (!d.goals || !d.goals.length) {
      goalBox.innerHTML = `
        <div class="muted" style="text-align:center; padding: 24px 10px; font-size: 0.86rem;">
          🎯 还没有设定攒钱目标（如「第一个 10 万」或「旅行心愿金」），点击右上角「➕ 新增目标」开启进度追踪！
        </div>
      `;
    } else {
      goalBox.innerHTML = d.goals
        .map((g) => {
          const clampPct = Math.max(0, Math.min(100, g.progress_pct));
          let paceHtml = "";
          if (g.is_completed) {
            paceHtml = `<span style="color: var(--success); font-weight: 600;">🎉 恭喜达成目标！</span>`;
          } else if (g.days_left !== null) {
            if (g.days_left > 0 && g.monthly_needed) {
              paceHtml = `距目标日剩 ${g.days_left} 天 · 建议月存 ${fmtMoney(g.monthly_needed, g.currency)}`;
            } else if (g.days_left <= 0) {
              paceHtml = `目标日期 (${escapeHtml(g.deadline)}) 已到，还差 ${fmtMoney(g.remaining_amount, g.currency)}`;
            }
          } else {
            paceHtml = `距离达成还差 ${fmtMoney(g.remaining_amount, g.currency)}`;
          }

          return `
            <div class="goal-item">
              <div class="goal-top">
                <div>
                  <span class="goal-title">${g.is_completed ? "🏆 " : "🎯 "}${escapeHtml(g.name)}</span>
                  <span class="tag ${g.is_completed ? "tag-green" : ""}" style="margin-left: 6px;">${g.progress_pct}%</span>
                </div>
                <div class="card-actions">
                  <button type="button" class="btn btn-ghost btn-sm" data-edit-goal="${g.id}">✏️</button>
                  <button type="button" class="btn btn-danger-ghost btn-sm" data-del-goal="${g.id}">🗑️</button>
                </div>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width: ${clampPct}%;"></div>
              </div>
              <div class="goal-meta">
                <span>已攒 <strong>${fmtMoney(g.current_amount, g.currency)}</strong> / ${fmtMoney(
            g.target_amount,
            g.currency
          )}</span>
                <span>${paceHtml}</span>
              </div>
              <div class="goal-meta" style="font-size: 0.74rem;">
                <span>🔗 进度来源：${escapeHtml(g.linked_account_name)}</span>
                ${g.notes ? `<span>💬 ${escapeHtml(g.notes)}</span>` : ""}
              </div>
            </div>
          `;
        })
        .join("");
    }

    // Render Accounts Grid
    const accGrid = $("#sav-account-grid");
    if (!d.accounts || !d.accounts.length) {
      accGrid.innerHTML = `
        <div class="empty-state" style="grid-column: 1 / -1;">
          <h3>🏦 还没有创建存款账户</h3>
          <p>你可以按银行卡、定期存单、余额宝、美元/USDT 等分别建立账户，清晰掌握每一笔钱存在哪里。</p>
        </div>
      `;
    } else {
      accGrid.innerHTML = d.accounts
        .map((acc) => {
          let matBadge = "";
          if (acc.maturity_date) {
            if (acc.days_to_maturity < 0) {
              matBadge = `<span class="tag tag-danger">⚠️ 已于 ${escapeHtml(acc.maturity_date)} 到期</span>`;
            } else if (acc.days_to_maturity <= 15) {
              matBadge = `<span class="tag tag-warn">⏳ ${escapeHtml(acc.maturity_date)} 到期 (剩 ${acc.days_to_maturity} 天)</span>`;
            } else {
              matBadge = `<span class="tag">📅 ${escapeHtml(acc.maturity_date)} 到期</span>`;
            }
          }

          return `
            <article class="account-card ${!acc.include_in_total ? "excluded" : ""}">
              <div>
                <div class="memo-card-top">
                  <span class="tag">${escapeHtml(acc.category)}</span>
                  <span class="tag ${acc.include_in_total ? "tag-green" : ""}">
                    ${acc.include_in_total ? `占比 ${acc.share_pct}%` : "不计入总净值"}
                  </span>
                </div>
                <h3 class="memo-title" style="margin-top: 8px;">${escapeHtml(acc.name)}</h3>
                <div class="acc-bal-num">${fmtMoney(acc.balance, acc.currency)}</div>
                ${
                  acc.currency !== pCur
                    ? `<div class="muted" style="font-size: 0.79rem;">折合 ${pCur}：${fmtMoney(
                        acc.converted_balance,
                        pCur
                      )}</div>`
                    : ""
                }

                <div class="acc-badges">
                  ${
                    acc.interest_rate > 0
                      ? `<span class="tag tag-green">🌱 年化 ${acc.interest_rate}% (约 ${fmtMoney(
                          acc.annual_interest_native,
                          acc.currency
                        )}/年)</span>`
                      : ""
                  }
                  ${matBadge}
                </div>
                ${
                  acc.notes
                    ? `<div class="muted" style="font-size: 0.81rem; margin-top: 8px;">📝 ${escapeHtml(acc.notes)}</div>`
                    : ""
                }
              </div>

              <div class="memo-footer" style="flex-wrap: wrap;">
                <div class="card-actions">
                  <button type="button" class="btn btn-outline btn-sm" data-acc-tx="${acc.id}" data-tx-mode="deposit">➕ 存入</button>
                  <button type="button" class="btn btn-ghost btn-sm" data-acc-tx="${acc.id}" data-tx-mode="withdraw">➖ 支取</button>
                  <button type="button" class="btn btn-ghost btn-sm" data-acc-tx="${acc.id}" data-tx-mode="adjust" title="直接校准该账户最新余额">⚖️ 校准</button>
                </div>
                <div class="card-actions">
                  ${
                    acc.maturity_date
                      ? `<button type="button" class="btn btn-ghost btn-sm" data-acc-remind="${acc.id}" title="一键创建该存款到期 Telegram 提醒事件">🔔 到期提醒</button>`
                      : ""
                  }
                  <button type="button" class="btn btn-ghost btn-sm" data-edit-acc="${acc.id}">✏️</button>
                  <button type="button" class="btn btn-danger-ghost btn-sm" data-del-acc="${acc.id}">🗑️</button>
                </div>
              </div>
            </article>
          `;
        })
        .join("");
    }

    // Sync account filter dropdown
    const filterAcc = $("#sav-filter-acc");
    const prevVal = filterAcc.value;
    filterAcc.innerHTML =
      `<option value="">全部账户</option>` +
      (d.accounts || [])
        .map((a) => `<option value="${a.id}">${escapeHtml(a.name)} (${a.currency})</option>`)
        .join("");
    if (prevVal && Array.from(filterAcc.options).some((o) => o.value === prevVal)) {
      filterAcc.value = prevVal;
    }
  }

  async function loadSavingsRecords() {
    const accId = $("#sav-filter-acc").value;
    const txType = $("#sav-filter-type").value;
    const month = $("#sav-filter-month").value;
    const q = $("#sav-filter-q").value.trim();

    const params = new URLSearchParams();
    if (accId) params.set("account_id", accId);
    if (txType) params.set("tx_type", txType);
    if (month) params.set("month", month);
    if (q) params.set("q", q);

    const res = await api(`/api/savings/records?${params.toString()}`);
    state.savingsRecords = res.records || [];
    renderSavingsRecords();
  }

  function renderSavingsRecords() {
    const box = $("#sav-record-list");
    if (!state.savingsRecords.length) {
      box.innerHTML = `<div class="muted" style="text-align: center; padding: 26px 10px; font-size: 0.88rem;">📭 暂无符合筛选条件的存取流水</div>`;
      return;
    }

    const typeBadges = {
      deposit: { text: "➕ 存入", cls: "tag-green" },
      withdraw: { text: "➖ 支取", cls: "tag-danger" },
      adjust: { text: "⚖️ 校准", cls: "tag-warn" },
      transfer_in: { text: "🔄 转入", cls: "" },
      transfer_out: { text: "🔄 转出", cls: "" },
    };

    box.innerHTML = state.savingsRecords
      .map((r) => {
        const tb = typeBadges[r.tx_type] || { text: r.tx_type, cls: "" };
        const isPos = r.delta >= 0;
        const sign = r.delta > 0 && !state.hideAmounts ? "+" : "";
        return `
          <div class="record-row">
            <div class="record-left">
              <div class="record-title-line">
                <span class="tag ${tb.cls}">${tb.text}</span>
                <strong>${escapeHtml(r.account_name)}</strong>
                <span class="tag">#${escapeHtml(r.category)}</span>
              </div>
              <div class="record-sub">
                📅 ${escapeHtml(r.tx_date)}
                ${r.notes ? ` · 📝 ${escapeHtml(r.notes)}` : ""}
              </div>
            </div>
            <div class="record-right">
              <div>
                <span class="record-amt ${isPos ? "plus" : "minus"}">
                  ${sign}${fmtMoney(r.delta, r.currency)}
                </span>
                <span class="record-after">变动后余额: ${fmtMoney(r.balance_after, r.currency)}</span>
              </div>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-del-rec="${r.id}" title="删除此笔流水">🗑️</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  // Savings Modals Helpers
  function openAccountModal(acc = null) {
    $("#sav-acc-form").reset();
    if (!acc) {
      $("#sav-acc-modal-title").textContent = "🏦 添加存款账户";
      $("#sav-acc-id").value = "";
      $("#sav-acc-bal-label").innerHTML = '初始账户余额 <span class="req">*</span>';
      $("#sav-acc-balance").value = "0";
      $("#sav-acc-currency").value = "CNY";
      $("#sav-acc-include").checked = true;
    } else {
      $("#sav-acc-modal-title").textContent = `✏️ 编辑账户：${acc.name}`;
      $("#sav-acc-id").value = acc.id;
      $("#sav-acc-name").value = acc.name;
      $("#sav-acc-cat").value = acc.category || "银行定期";
      $("#sav-acc-bal-label").innerHTML = '当前账户余额 <span class="opt">(修改将自动生成校准记录)</span>';
      $("#sav-acc-balance").value = acc.balance;
      $("#sav-acc-currency").value = acc.currency || "CNY";
      $("#sav-acc-rate").value = acc.interest_rate || "";
      $("#sav-acc-maturity").value = acc.maturity_date || "";
      $("#sav-acc-notes").value = acc.notes || "";
      $("#sav-acc-include").checked = Boolean(acc.include_in_total);
    }
    $("#savings-account-modal").classList.remove("hidden");
  }

  function refreshTxModalUI() {
    const txType = document.querySelector('input[name="sav-tx-type"]:checked').value;
    const labelMap = {
      deposit: '本次存入金额 <span class="req">*</span>',
      withdraw: '本次支取金额 <span class="req">*</span>',
      adjust: '校准后的账户最新实际余额 <span class="req">*</span>',
    };
    $("#sav-tx-amt-label").innerHTML = labelMap[txType];

    const accSel = $("#sav-tx-acc");
    const accs = (state.savingsDash && state.savingsDash.accounts) || [];
    const selectedAcc = accs.find((a) => String(a.id) === accSel.value);
    if (selectedAcc) {
      $("#sav-tx-bal-hint").textContent = `当前账户余额：${selectedAcc.balance.toFixed(2)} ${selectedAcc.currency}`;
      if (txType === "adjust" && !$("#sav-tx-amount").value) {
        $("#sav-tx-amount").value = selectedAcc.balance;
      }
    } else {
      $("#sav-tx-bal-hint").textContent = "将自动创建「默认储蓄金库 (CNY)」并记入此笔款项";
    }

    const chips = QUICK_TX_CATS[txType] || [];
    $("#sav-quick-cats").innerHTML = chips
      .map((c) => `<button type="button" class="quick-chip" data-pick-cat="${escapeHtml(c)}">${escapeHtml(c)}</button>`)
      .join("");
    if (!$("#sav-tx-cat").value || Object.values(QUICK_TX_CATS).flat().includes($("#sav-tx-cat").value)) {
      $("#sav-tx-cat").value = chips[0] || "";
    }
  }

  function openTxModal(defaultType = "deposit", accountId = null) {
    $("#sav-tx-form").reset();
    const accs = (state.savingsDash && state.savingsDash.accounts) || [];
    const accSel = $("#sav-tx-acc");
    if (!accs.length) {
      accSel.innerHTML = `<option value="">✨ 自动创建：默认储蓄金库 (CNY)</option>`;
    } else {
      accSel.innerHTML = accs
        .map(
          (a) =>
            `<option value="${a.id}">${escapeHtml(a.name)} (当前: ${a.balance.toFixed(2)} ${a.currency})</option>`
        )
        .join("");
      if (accountId) accSel.value = String(accountId);
    }

    document.querySelector(`input[name="sav-tx-type"][value="${defaultType}"]`).checked = true;
    $("#sav-tx-date").value = todayIso();
    $("#sav-tx-amount").value = "";
    refreshTxModalUI();
    $("#savings-tx-modal").classList.remove("hidden");
    setTimeout(() => $("#sav-tx-amount").focus(), 60);
  }

  function openTransferModal() {
    const accs = (state.savingsDash && state.savingsDash.accounts) || [];
    if (accs.length < 2) {
      showToast("需要至少拥有 2 个存款账户才能进行内部互转", "error");
      return;
    }
    $("#sav-transfer-form").reset();
    const opts = accs
      .map((a) => `<option value="${a.id}">${escapeHtml(a.name)} (${a.balance.toFixed(2)} ${a.currency})</option>`)
      .join("");
    $("#sav-tr-from").innerHTML = opts;
    $("#sav-tr-to").innerHTML = opts;
    $("#sav-tr-to").selectedIndex = 1;
    $("#sav-tr-date").value = todayIso();
    $("#savings-transfer-modal").classList.remove("hidden");
  }

  function syncGoalModeBoxes() {
    const mode = $("#sav-goal-mode").value;
    $("#sav-goal-acc-box").classList.toggle("hidden", mode !== "account");
    $("#sav-goal-manual-box").classList.toggle("hidden", mode !== "manual");
  }

  function openGoalModal(goal = null) {
    $("#sav-goal-form").reset();
    const accs = (state.savingsDash && state.savingsDash.accounts) || [];
    $("#sav-goal-acc").innerHTML = accs.length
      ? accs.map((a) => `<option value="${a.id}">${escapeHtml(a.name)} (${a.currency})</option>`).join("")
      : `<option value="">暂无可选账户</option>`;

    if (!goal) {
      $("#sav-goal-modal-title").textContent = "🎯 新增攒钱目标";
      $("#sav-goal-id").value = "";
      $("#sav-goal-mode").value = "all";
      $("#sav-goal-currency").value = (state.savingsDash && state.savingsDash.primary_currency) || "CNY";
    } else {
      $("#sav-goal-modal-title").textContent = `✏️ 编辑目标：${goal.name}`;
      $("#sav-goal-id").value = goal.id;
      $("#sav-goal-name").value = goal.name;
      $("#sav-goal-target").value = goal.target_amount;
      $("#sav-goal-currency").value = goal.currency || "CNY";
      $("#sav-goal-mode").value = goal.link_mode || "all";
      if (goal.linked_account_id) $("#sav-goal-acc").value = String(goal.linked_account_id);
      $("#sav-goal-manual").value = goal.manual_amount || 0;
      $("#sav-goal-deadline").value = goal.deadline || "";
      $("#sav-goal-notes").value = goal.notes || "";
    }
    syncGoalModeBoxes();
    $("#savings-goal-modal").classList.remove("hidden");
  }

  function openFxModal() {
    const d = state.savingsDash;
    if (!d) return;
    $("#sav-fx-primary").value = d.primary_currency || "CNY";
    const rates = d.fx_rates_to_cny || {};
    ["USD", "USDT", "HKD", "EUR", "GBP", "JPY"].forEach((code) => {
      const inp = $(`#fx-${code}`);
      if (inp) inp.value = rates[code] ?? 1;
    });
    $("#savings-fx-modal").classList.remove("hidden");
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

    $("#btn-new-memo").addEventListener("click", openNewMemoModal);

    $("#ev-cat-select").addEventListener("change", () => {
      const isCustom = $("#ev-cat-select").value === "__custom__";
      $("#ev-cat-custom").classList.toggle("hidden", !isCustom);
      if (isCustom) $("#ev-cat-custom").focus();
    });

    $("#event-cat-bar").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-cat]");
      if (!chip) return;
      state.eventCat = chip.dataset.cat;
      renderEvents();
    });

    $("#event-view-switcher").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-view]");
      if (!btn) return;
      state.eventView = btn.dataset.view;
      localStorage.setItem("telememo_event_view", state.eventView);
      renderEvents();
    });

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
        closeMemoModal();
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
        category: getEventCategoryField(),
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
      const addCatBtn = e.target.closest("[data-add-in-cat]");
      if (addCatBtn) {
        openEventModal(null);
        setEventCategoryField(addCatBtn.dataset.addInCat);
        return;
      }
      const grpHead = e.target.closest("[data-toggle-group]");
      if (grpHead && !e.target.closest("button, a")) {
        const g = grpHead.dataset.toggleGroup;
        const idx = state.collapsedCats.indexOf(g);
        if (idx >= 0) state.collapsedCats.splice(idx, 1);
        else state.collapsedCats.push(g);
        localStorage.setItem("telememo_collapsed_cats", JSON.stringify(state.collapsedCats));
        renderEvents();
        return;
      }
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

    // ---------------- SAVINGS EVENT LISTENERS ----------------

    // Generic modal close buttons & backdrop clicks
    document.addEventListener("click", (e) => {
      const closeBtn = e.target.closest("[data-close-modal]");
      if (closeBtn) {
        $(`#${closeBtn.dataset.closeModal}`).classList.add("hidden");
        return;
      }
      if (e.target.classList.contains("modal-backdrop") && e.target.id !== "event-modal") {
        e.target.classList.add("hidden");
      }
    });

    $("#btn-toggle-privacy").addEventListener("click", () => {
      state.hideAmounts = !state.hideAmounts;
      localStorage.setItem("telememo_hide_amounts", state.hideAmounts ? "1" : "0");
      updatePrivacyBtn();
      renderSavingsDashboard();
      renderSavingsRecords();
    });

    $("#btn-open-fx").addEventListener("click", openFxModal);
    $("#btn-sav-deposit").addEventListener("click", () => openTxModal("deposit"));
    $("#btn-sav-deposit-2").addEventListener("click", () => openTxModal("deposit"));
    $("#btn-sav-transfer").addEventListener("click", openTransferModal);
    $("#btn-sav-new-acc").addEventListener("click", () => openAccountModal(null));
    $("#btn-sav-new-acc-2").addEventListener("click", () => openAccountModal(null));
    $("#btn-sav-new-goal").addEventListener("click", () => openGoalModal(null));

    $("#btn-sav-push-tg").addEventListener("click", async () => {
      try {
        $("#btn-sav-push-tg").disabled = true;
        const res = await api("/api/savings/push", { method: "POST" });
        showToast(res.message, "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        $("#btn-sav-push-tg").disabled = false;
      }
    });

    // Account Form submit
    $("#sav-acc-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("#sav-acc-id").value;
      const payload = {
        name: $("#sav-acc-name").value.trim(),
        category: $("#sav-acc-cat").value,
        balance: Number($("#sav-acc-balance").value || 0),
        currency: $("#sav-acc-currency").value,
        interest_rate: Number($("#sav-acc-rate").value || 0),
        maturity_date: $("#sav-acc-maturity").value,
        notes: $("#sav-acc-notes").value.trim(),
        include_in_total: $("#sav-acc-include").checked,
      };
      try {
        if (id) {
          await api(`/api/savings/accounts/${id}`, { method: "PUT", body: JSON.stringify(payload) });
          showToast(`账户「${payload.name}」已更新`, "success");
        } else {
          await api("/api/savings/accounts", { method: "POST", body: JSON.stringify(payload) });
          showToast(`账户「${payload.name}」已创建`, "success");
        }
        $("#savings-account-modal").classList.add("hidden");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Transaction Modal controls & submit
    $$('input[name="sav-tx-type"]').forEach((r) => r.addEventListener("change", refreshTxModalUI));
    $("#sav-tx-acc").addEventListener("change", refreshTxModalUI);
    $("#sav-quick-cats").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-pick-cat]");
      if (chip) $("#sav-tx-cat").value = chip.dataset.pickCat;
    });

    $("#sav-tx-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const tx_type = document.querySelector('input[name="sav-tx-type"]:checked').value;
      const accVal = $("#sav-tx-acc").value;
      const payload = {
        account_id: accVal ? Number(accVal) : null,
        tx_type,
        amount: Number($("#sav-tx-amount").value),
        category: $("#sav-tx-cat").value.trim(),
        tx_date: $("#sav-tx-date").value,
        notes: $("#sav-tx-notes").value.trim(),
      };
      try {
        await api("/api/savings/records", { method: "POST", body: JSON.stringify(payload) });
        const msgMap = { deposit: "存入记账成功！", withdraw: "支取记账成功！", adjust: "账户余额已校准！" };
        showToast(msgMap[tx_type] || "记账成功", "success");
        $("#savings-tx-modal").classList.add("hidden");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Transfer Form submit
    $("#sav-transfer-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        from_account_id: Number($("#sav-tr-from").value),
        to_account_id: Number($("#sav-tr-to").value),
        amount: Number($("#sav-tr-amount").value),
        to_amount: $("#sav-tr-to-amount").value.trim(),
        tx_date: $("#sav-tr-date").value,
        notes: $("#sav-tr-notes").value.trim(),
      };
      try {
        const res = await api("/api/savings/transfer", { method: "POST", body: JSON.stringify(payload) });
        showToast(res.message, "success");
        $("#savings-transfer-modal").classList.add("hidden");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Goal Form controls & submit
    $("#sav-goal-mode").addEventListener("change", syncGoalModeBoxes);
    $("#sav-goal-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("#sav-goal-id").value;
      const payload = {
        name: $("#sav-goal-name").value.trim(),
        target_amount: Number($("#sav-goal-target").value),
        currency: $("#sav-goal-currency").value,
        link_mode: $("#sav-goal-mode").value,
        linked_account_id: $("#sav-goal-acc").value ? Number($("#sav-goal-acc").value) : null,
        manual_amount: Number($("#sav-goal-manual").value || 0),
        deadline: $("#sav-goal-deadline").value,
        notes: $("#sav-goal-notes").value.trim(),
      };
      try {
        if (id) {
          await api(`/api/savings/goals/${id}`, { method: "PUT", body: JSON.stringify(payload) });
          showToast("攒钱目标已更新", "success");
        } else {
          await api("/api/savings/goals", { method: "POST", body: JSON.stringify(payload) });
          showToast("新攒钱目标已设定！", "success");
        }
        $("#savings-goal-modal").classList.add("hidden");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // FX Form submit
    $("#sav-fx-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const rates = {};
      ["USD", "USDT", "HKD", "EUR", "GBP", "JPY"].forEach((code) => {
        rates[code] = Number($(`#fx-${code}`).value || 1);
      });
      try {
        const res = await api("/api/savings/fx", {
          method: "POST",
          body: JSON.stringify({
            primary_currency: $("#sav-fx-primary").value,
            fx_rates_to_cny: rates,
          }),
        });
        showToast(res.message, "success");
        $("#savings-fx-modal").classList.add("hidden");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Account Grid click delegation
    $("#sav-account-grid").addEventListener("click", async (e) => {
      const txBtn = e.target.closest("[data-acc-tx]");
      if (txBtn) {
        openTxModal(txBtn.dataset.txMode || "deposit", Number(txBtn.dataset.accTx));
        return;
      }
      const remBtn = e.target.closest("[data-acc-remind]");
      if (remBtn) {
        const acc = (state.savingsDash?.accounts || []).find((a) => a.id === Number(remBtn.dataset.accRemind));
        if (!acc) return;
        openEventModal({
          id: "",
          name: `【存款到期】${acc.name}`,
          category: "生活账单",
          event_date: acc.maturity_date,
          event_cycle_val: 1,
          event_cycle_unit: "once",
          remind_mode: "advance",
          remind_val: 1,
          remind_unit: "day",
          advance_days: 3,
          remind_time: "09:30",
          cost: String(acc.balance),
          currency: acc.currency,
          url: "",
          notes: `本金 ${acc.balance} ${acc.currency}` + (acc.interest_rate ? `，年化 ${acc.interest_rate}%` : ""),
          enabled: true,
        });
        $("#event-modal-title").textContent = `🔔 创建存款到期提醒：${acc.name}`;
        return;
      }
      const editBtn = e.target.closest("[data-edit-acc]");
      if (editBtn) {
        const acc = (state.savingsDash?.accounts || []).find((a) => a.id === Number(editBtn.dataset.editAcc));
        if (acc) openAccountModal(acc);
        return;
      }
      const delBtn = e.target.closest("[data-del-acc]");
      if (delBtn) {
        const acc = (state.savingsDash?.accounts || []).find((a) => a.id === Number(delBtn.dataset.delAcc));
        if (!acc || !confirm(`确定删除存款账户「${acc.name}」及其名下所有流水明细吗？`)) return;
        try {
          await api(`/api/savings/accounts/${acc.id}`, { method: "DELETE" });
          showToast("存款账户已删除");
          await loadSavings();
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Goal list click delegation
    $("#sav-goal-list").addEventListener("click", async (e) => {
      const editBtn = e.target.closest("[data-edit-goal]");
      if (editBtn) {
        const g = (state.savingsDash?.goals || []).find((x) => x.id === Number(editBtn.dataset.editGoal));
        if (g) openGoalModal(g);
        return;
      }
      const delBtn = e.target.closest("[data-del-goal]");
      if (delBtn) {
        const g = (state.savingsDash?.goals || []).find((x) => x.id === Number(delBtn.dataset.delGoal));
        if (!g || !confirm(`确定删除攒钱目标「${g.name}」吗？`)) return;
        try {
          await api(`/api/savings/goals/${g.id}`, { method: "DELETE" });
          showToast("目标已删除");
          await loadSavings();
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Ledger filter listeners
    ["#sav-filter-acc", "#sav-filter-type", "#sav-filter-month"].forEach((sel) => {
      $(sel).addEventListener("change", loadSavingsRecords);
    });
    let savQTimer = null;
    $("#sav-filter-q").addEventListener("input", () => {
      clearTimeout(savQTimer);
      savQTimer = setTimeout(loadSavingsRecords, 220);
    });

    // Ledger record deletion
    $("#sav-record-list").addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-del-rec]");
      if (!delBtn) return;
      const rec = state.savingsRecords.find((r) => r.id === Number(delBtn.dataset.delRec));
      if (!rec) return;
      if (!confirm(`确定删除这笔流水（${rec.account_name} ${rec.delta >= 0 ? "+" : ""}${rec.delta} ${rec.currency}）并自动回退对应账户余额吗？`)) {
        return;
      }
      try {
        await api(`/api/savings/records/${rec.id}?revert=1`, { method: "DELETE" });
        showToast("该笔流水已删除，账户余额已自动回退");
        await loadSavings();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  async function initData() {
    await Promise.all([loadOverview(true), loadMemos(), loadEvents(), loadSavings()]);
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
