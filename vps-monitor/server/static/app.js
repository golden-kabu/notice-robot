(() => {
  "use strict";

  const THEME_PRESETS = {
    gold: {
      "--gold-1": "#8a6d1f",
      "--gold-2": "#f7e08a",
      "--gold-3": "#c9a227",
      "--gold-4": "#fff3b0",
      "--bg": "#0b0906",
      "--bg-card": "#14110b",
      "--bg-inset": "#0e0c08",
      "--text": "#fbf4df",
      "--text-muted": "#c8b682",
      "--border": "#c9a227",
    },
    platinum: {
      "--gold-1": "#5c6675",
      "--gold-2": "#e2e8f0",
      "--gold-3": "#94a3b8",
      "--gold-4": "#ffffff",
      "--bg": "#090c12",
      "--bg-card": "#121722",
      "--bg-inset": "#0d111a",
      "--text": "#f1f5f9",
      "--text-muted": "#9fb0c7",
      "--border": "#94a3b8",
    },
    emerald: {
      "--gold-1": "#115e46",
      "--gold-2": "#86efac",
      "--gold-3": "#10b981",
      "--gold-4": "#d1fae5",
      "--bg": "#060e0b",
      "--bg-card": "#0c1914",
      "--bg-inset": "#08120e",
      "--text": "#ecfdf5",
      "--text-muted": "#8ec5b0",
      "--border": "#10b981",
    },
    titanium: {
      "--gold-1": "#1e4d8c",
      "--gold-2": "#93c5fd",
      "--gold-3": "#3b82f6",
      "--gold-4": "#dbeafe",
      "--bg": "#060b14",
      "--bg-card": "#0d1526",
      "--bg-inset": "#080f1c",
      "--text": "#eff6ff",
      "--text-muted": "#93b0d9",
      "--border": "#3b82f6",
    },
  };

  const PAGE_SIZES = { "1x1": 1, "2x2": 4, "3x3": 9 };

  const state = {
    authenticated: false,
    csrfToken: "",
    layout: localStorage.getItem("vpsmon_layout") || "2x2",
    showCumul: localStorage.getItem("vpsmon_cumul") !== "0",
    page: 1,
    nodes: [],
    theme: { preset: "gold", vars: Object.assign({}, THEME_PRESETS.gold) },
    pollTimer: null,
  };

  if (!PAGE_SIZES[state.layout]) state.layout = "2x2";

  const ALLOWED_CSS_VARS = new Set(Object.keys(THEME_PRESETS.gold));
  const SAFE_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|rgba?\([0-9., %\s]+\))$/;

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearAndMount(container, content) {
    while (container.firstChild) {
      container.removeChild(container.firstChild);
    }
    if (content) container.appendChild(content);
  }

  function safeHttpUrl(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    try {
      const u = new URL(s);
      return u.protocol === "https:" || u.protocol === "http:" ? u.href : "";
    } catch {
      return "";
    }
  }

  function toast(msg, kind = "info") {
    const area = $("#toast-area");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    area.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 3000);
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${Math.round(n)} B`;
    if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(2)} MB`;
    if (n < 1024 ** 4) return `${(n / 1024 ** 3).toFixed(2)} GB`;
    return `${(n / 1024 ** 4).toFixed(2)} TB`;
  }

  function fmtRate(bps) {
    const n = Number(bps || 0);
    if (n < 1024) return `${Math.round(n)} B/s`;
    if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB/s`;
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(2)} MB/s`;
    return `${(n / 1024 ** 3).toFixed(2)} GB/s`;
  }

  function fmtUptime(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    if (!s) return "--";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}天 ${h}小时`;
    if (h > 0) return `${h}小时 ${m}分`;
    return `${m}分钟`;
  }

  function fmtDaysLeft(dateStr) {
    if (!dateStr) return "";
    const target = new Date(`${dateStr}T00:00:00`);
    if (Number.isNaN(target.getTime())) return "";
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const diff = Math.round((target - today) / 86400000);
    if (diff < 0) return `已逾期 ${Math.abs(diff)} 天`;
    if (diff === 0) return "今日到期";
    return `剩 ${diff} 天`;
  }

  function applyTheme(themeObj) {
    if (!themeObj || !themeObj.vars) return;
    const merged = Object.assign({}, THEME_PRESETS.gold);
    for (const [k, rawVal] of Object.entries(themeObj.vars)) {
      const val = String(rawVal || "").trim();
      if (ALLOWED_CSS_VARS.has(k) && SAFE_COLOR_RE.test(val)) {
        merged[k] = val;
      }
    }
    state.theme = {
      preset: themeObj.preset || "gold",
      vars: merged,
    };
    const root = document.documentElement;
    for (const [k, v] of Object.entries(state.theme.vars)) {
      root.style.setProperty(k, v);
    }
  }

  async function api(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    if (method !== "GET" && method !== "HEAD" && state.csrfToken) {
      headers["X-CSRF-Token"] = state.csrfToken;
    }
    const resp = await fetch(path, Object.assign({ credentials: "same-origin" }, options, { headers }));
    const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
    if (resp.status === 401) {
      showLogin();
      throw new Error(data.error || "请先登录");
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function showLogin() {
    state.authenticated = false;
    state.csrfToken = "";
    clearInterval(state.pollTimer);
    $("#app-view").classList.add("hidden");
    $("#login-view").classList.remove("hidden");
    setTimeout(() => $("#login-password").focus(), 40);
  }

  function showApp() {
    state.authenticated = true;
    $("#login-view").classList.add("hidden");
    $("#app-view").classList.remove("hidden");
  }

  function barClass(pct) {
    if (pct >= 90) return "crit";
    if (pct >= 75) return "high";
    return "";
  }

  function createMetricRow(label, valueText, pct) {
    const row = el("div", "metric-row");
    const top = el("div", "metric-top");
    top.append(el("span", "metric-label", label), el("span", "metric-val mono", valueText));
    const track = el("div", "bar-track");
    const cls = barClass(pct);
    const fill = el("div", cls ? `bar-fill ${cls}` : "bar-fill");
    const clamped = Math.max(0, Math.min(100, Number(pct || 0)));
    fill.style.width = `${clamped}%`;
    track.appendChild(fill);
    row.append(top, track);
    return row;
  }

  function createNodeCard(n) {
    const title = n.display_name || n.hostname || n.node_id;
    const statusCls = n.online ? "online" : "offline";
    const statusTxt = n.online ? "在线" : n.age_sec != null ? `离线 (${Math.floor(n.age_sec / 60)}分前)` : "离线";
    const ifaceTxt = n.ifaces && n.ifaces.length ? n.ifaces.join(", ") : "无活跃非 lo 网卡";

    const mTotal = (n.monthly_rx_bytes || 0) + (n.monthly_tx_bytes || 0);
    const cTotal = (n.cycle_rx_bytes || 0) + (n.cycle_tx_bytes || 0);
    const hasQuota = Number(n.monthly_quota_gb || 0) > 0;
    const safeUrl = safeHttpUrl(n.website_url);
    const daysHint = fmtDaysLeft(n.expire_date);
    const hasMeta = Boolean(n.expire_date || safeUrl || n.memo_uid || n.notes);

    const card = el("article", "node-card metal-card");

    const head = el("div", "node-head");
    const headLeft = el("div");
    headLeft.append(
      el("h2", "node-name metal-text", title),
      el(
        "div",
        "node-sub mono",
        `${n.hostname || ""} · ID: ${n.node_id || ""}${n.online ? ` · 运行 ${fmtUptime(n.uptime_sec)}` : ""}`
      )
    );
    const chip = el("span", `status-chip ${statusCls}`);
    chip.append(el("i", "dot"), document.createTextNode(statusTxt));
    head.append(headLeft, chip);
    card.appendChild(head);

    const metrics = el("div", "metrics-stack");
    metrics.append(
      createMetricRow("CPU 使用率", `${Number(n.cpu_pct || 0).toFixed(1)}%`, n.cpu_pct),
      createMetricRow(
        "内存使用率",
        `${Number(n.mem_pct || 0).toFixed(1)}% (${fmtBytes(n.mem_used_bytes)} / ${fmtBytes(n.mem_total_bytes)})`,
        n.mem_pct
      ),
      createMetricRow(
        "磁盘使用率 (/)",
        `${Number(n.disk_pct || 0).toFixed(1)}% (${fmtBytes(n.disk_used_bytes)} / ${fmtBytes(n.disk_total_bytes)})`,
        n.disk_pct
      )
    );
    card.appendChild(metrics);

    const netBox = el("div", "net-box");
    const rxCell = el("div", "net-cell");
    rxCell.append(el("span", "", "实时下行 (RX)"), el("strong", "mono metal-text", `↓ ${fmtRate(n.rx_bps)}`));
    const txCell = el("div", "net-cell");
    txCell.append(el("span", "", "实时上行 (TX)"), el("strong", "mono metal-text", `↑ ${fmtRate(n.tx_bps)}`));
    netBox.append(rxCell, txCell, el("div", "iface-note mono", `非 lo 网卡汇总：${ifaceTxt}`));
    card.appendChild(netBox);

    if (state.showCumul) {
      const cumulBox = el("div", "cumul-box mono");
      const mLine = el("div", "cumul-line");
      mLine.append(
        el("span", "", `本月累计 (${n.monthly_ym || "--"})`),
        el("strong", "", `↓ ${fmtBytes(n.monthly_rx_bytes)} · ↑ ${fmtBytes(n.monthly_tx_bytes)} · 共 ${fmtBytes(mTotal)}`)
      );
      const cLine = el("div", "cumul-line");
      const quotaDetail = hasQuota
        ? ` / ${n.monthly_quota_gb} GB · 剩 ${fmtBytes(n.quota_remaining_bytes)}`
        : " (未设配额)";
      cLine.append(
        el("span", "", `计费周期 (${n.cycle_start || "--"} 起)`),
        el("strong", "", `${fmtBytes(cTotal)}${quotaDetail}`)
      );
      cumulBox.append(mLine, cLine);
      if (hasQuota) {
        const qTrack = el("div", "bar-track");
        const qCls = barClass(n.quota_used_pct || 0);
        const qFill = el("div", qCls ? `bar-fill ${qCls}` : "bar-fill");
        qFill.style.width = `${Math.max(0, Math.min(100, Number(n.quota_used_pct || 0)))}%`;
        qTrack.appendChild(qFill);
        cumulBox.appendChild(qTrack);
      }
      card.appendChild(cumulBox);
    }

    const metaBox = el("div", "meta-box");
    if (hasMeta) {
      if (n.expire_date || n.memo_uid || safeUrl) {
        const metaGrid = el("div", "meta-grid");
        if (n.expire_date) {
          const tag = el("span", "meta-tag");
          tag.append(el("span", "", "到期："), el("strong", "mono", n.expire_date));
          if (daysHint) tag.appendChild(document.createTextNode(` (${daysHint})`));
          metaGrid.appendChild(tag);
        }
        if (n.memo_uid) {
          const tag = el("span", "meta-tag");
          tag.append(el("span", "", "便签编号："), el("strong", "mono", n.memo_uid));
          metaGrid.appendChild(tag);
        }
        if (safeUrl) {
          const tag = el("span", "meta-tag");
          const link = el("a", "meta-link", "打开链接 ↗");
          link.href = safeUrl;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          tag.append(el("span", "", "网站："), link);
          metaGrid.appendChild(tag);
        }
        metaBox.appendChild(metaGrid);
      }
      if (n.notes) {
        metaBox.appendChild(el("div", "meta-notes", n.notes));
      }
    } else {
      const emptyMeta = el("span", "", "暂无备注信息（可点击右下角配置过期时间、关联网站、便签编号与自由备注）");
      emptyMeta.style.color = "var(--text-muted)";
      metaBox.appendChild(emptyMeta);
    }
    card.appendChild(metaBox);

    const foot = el("div", "node-foot");
    foot.appendChild(
      el("span", "mono", n.last_seen_ts ? `最近上报 ${new Date(n.last_seen_ts * 1000).toLocaleTimeString()}` : "等待上报")
    );
    const editBtn = el("button", "btn btn-outline btn-sm", "编辑备注");
    editBtn.type = "button";
    editBtn.dataset.editNode = String(n.node_id || "");
    foot.appendChild(editBtn);
    card.appendChild(foot);

    return card;
  }

  function renderNodes() {
    const stage = $("#nodes-stage");
    stage.className = `nodes-stage layout-${state.layout}`;
    $$("#layout-switcher .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.layout === state.layout));

    const onlineCnt = state.nodes.filter((n) => n.online).length;
    $("#summary-pill").textContent = `${onlineCnt} / ${state.nodes.length} 在线`;

    if (!state.nodes.length) {
      $("#pager-bar").classList.add("hidden");
      const emptyBox = el("div", "empty-state metal-card");
      emptyBox.appendChild(el("h2", "metal-text", "尚未收到任何被监控 VPS 上报"));
      const emptyP = el("p");
      emptyP.append(
        document.createTextNode("在被监控 Linux VPS 上以非 root 用户 "),
        el("code", "", "monitor"),
        document.createTextNode(" 启动 Agent，通过 HTTPS POST 推送至 "),
        el("code", "", "/api/v1/ingest"),
        document.createTextNode(" 后节点将自动呈现。")
      );
      emptyBox.appendChild(emptyP);
      clearAndMount(stage, emptyBox);
      return;
    }

    const pageSize = PAGE_SIZES[state.layout] || 4;
    const totalPages = Math.max(1, Math.ceil(state.nodes.length / pageSize));
    if (state.page > totalPages) state.page = totalPages;
    if (state.page < 1) state.page = 1;

    const startIdx = (state.page - 1) * pageSize;
    const slice = state.nodes.slice(startIdx, startIdx + pageSize);

    const pager = $("#pager-bar");
    const showPager = state.layout === "1x1" || totalPages > 1;
    pager.classList.toggle("hidden", !showPager);
    if (showPager) {
      $("#pager-info").textContent =
        state.layout === "1x1"
          ? `第 ${state.page} / ${state.nodes.length} 台`
          : `第 ${state.page} / ${totalPages} 页（共 ${state.nodes.length} 台）`;
      $("#btn-prev-page").disabled = state.page <= 1;
      $("#btn-next-page").disabled = state.page >= totalPages;
    }

    const frag = document.createDocumentFragment();
    for (const node of slice) {
      frag.appendChild(createNodeCard(node));
    }
    clearAndMount(stage, frag);
  }

  async function refreshState(silent = false) {
    try {
      const data = await api("/api/v1/state");
      state.nodes = data.nodes || [];
      if (data.theme) applyTheme(data.theme);
      $("#server-time").textContent = data.server_time_utc || "--";
      renderNodes();
    } catch (err) {
      if (!silent) toast(err.message, "err");
    }
  }

  function openMetaModal(nodeId) {
    const n = state.nodes.find((x) => x.node_id === nodeId);
    if (!n) return;
    $("#meta-node-id").value = n.node_id;
    $("#meta-modal-title").textContent = `编辑备注 · ${n.display_name || n.hostname}`;
    $("#meta-display-name").value = n.display_name || "";
    $("#meta-expire-date").value = n.expire_date || "";
    $("#meta-website-url").value = n.website_url || "";
    $("#meta-memo-uid").value = n.memo_uid || "";
    $("#meta-quota-gb").value = n.monthly_quota_gb || 0;
    $("#meta-reset-day").value = n.billing_reset_day || 1;
    $("#meta-notes").value = n.notes || "";
    $("#meta-modal").classList.remove("hidden");
  }

  function syncThemeInputs(vars) {
    const map = {
      "#th-gold-1": "--gold-1",
      "#th-gold-2": "--gold-2",
      "#th-gold-3": "--gold-3",
      "#th-gold-4": "--gold-4",
      "#th-bg": "--bg",
      "#th-bg-card": "--bg-card",
      "#th-text": "--text",
      "#th-text-muted": "--text-muted",
      "#th-border": "--border",
    };
    for (const [sel, cssVar] of Object.entries(map)) {
      const val = vars[cssVar] || THEME_PRESETS.gold[cssVar];
      if (/^#[0-9a-fA-F]{6}$/.test(val)) $(sel).value = val;
    }
  }

  function openThemeModal() {
    syncThemeInputs(state.theme.vars);
    $("#theme-modal").classList.remove("hidden");
  }

  function startPolling() {
    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(() => {
      if (state.authenticated && document.visibilityState === "visible") {
        refreshState(true);
      }
    }, 15000);
  }

  function bindEvents() {
    $("#toggle-cumul").checked = state.showCumul;

    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("#login-submit");
      btn.disabled = true;
      try {
        const res = await api("/api/v1/login", {
          method: "POST",
          body: JSON.stringify({
            username: $("#login-username").value.trim(),
            password: $("#login-password").value,
          }),
        });
        state.csrfToken = res.csrf_token || "";
        $("#login-password").value = "";
        $("#login-error").classList.add("hidden");
        showApp();
        await refreshState(false);
        startPolling();
        toast("登录成功", "ok");
      } catch (err) {
        $("#login-error").textContent = err.message;
        $("#login-error").classList.remove("hidden");
      } finally {
        btn.disabled = false;
      }
    });

    $("#btn-logout").addEventListener("click", async () => {
      try {
        await api("/api/v1/logout", { method: "POST", body: "{}" });
      } catch {}
      showLogin();
      toast("已安全退出");
    });

    $("#btn-refresh").addEventListener("click", () => refreshState(false).then(() => toast("已刷新", "ok")));
    $("#btn-theme").addEventListener("click", openThemeModal);

    $("#layout-switcher").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-layout]");
      if (!btn) return;
      state.layout = btn.dataset.layout;
      state.page = 1;
      localStorage.setItem("vpsmon_layout", state.layout);
      renderNodes();
    });

    $("#toggle-cumul").addEventListener("change", () => {
      state.showCumul = $("#toggle-cumul").checked;
      localStorage.setItem("vpsmon_cumul", state.showCumul ? "1" : "0");
      renderNodes();
    });

    $("#btn-prev-page").addEventListener("click", () => {
      if (state.page > 1) {
        state.page -= 1;
        renderNodes();
      }
    });

    $("#btn-next-page").addEventListener("click", () => {
      state.page += 1;
      renderNodes();
    });

    document.addEventListener("keydown", (e) => {
      if (!state.authenticated || state.layout !== "1x1") return;
      if (!$("#meta-modal").classList.contains("hidden") || !$("#theme-modal").classList.contains("hidden")) return;
      if (e.key === "ArrowLeft" && state.page > 1) {
        state.page -= 1;
        renderNodes();
      } else if (e.key === "ArrowRight" && state.page < state.nodes.length) {
        state.page += 1;
        renderNodes();
      }
    });

    $("#nodes-stage").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-edit-node]");
      if (btn) openMetaModal(btn.dataset.editNode);
    });

    document.addEventListener("click", (e) => {
      const closeBtn = e.target.closest("[data-close-modal]");
      if (closeBtn) {
        const targetModal = document.getElementById(closeBtn.dataset.closeModal);
        if (targetModal) targetModal.classList.add("hidden");
        return;
      }
      if (e.target.classList.contains("modal-backdrop")) {
        e.target.classList.add("hidden");
      }
    });

    $("#meta-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const nid = $("#meta-node-id").value;
      try {
        await api(`/api/v1/nodes/${encodeURIComponent(nid)}/meta`, {
          method: "PUT",
          body: JSON.stringify({
            display_name: $("#meta-display-name").value.trim(),
            expire_date: $("#meta-expire-date").value.trim(),
            website_url: $("#meta-website-url").value.trim(),
            memo_uid: $("#meta-memo-uid").value.trim(),
            monthly_quota_gb: Number($("#meta-quota-gb").value || 0),
            billing_reset_day: Number($("#meta-reset-day").value || 1),
            notes: $("#meta-notes").value.trim(),
          }),
        });
        $("#meta-modal").classList.add("hidden");
        toast("节点备注与配额已保存", "ok");
        await refreshState(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#btn-delete-node").addEventListener("click", async () => {
      const nid = $("#meta-node-id").value;
      if (!nid || !confirm(`确定仅从面板数据库中移除节点「${nid}」的历史与备注记录吗？（不会影响被监控 VPS）`)) return;
      try {
        await api(`/api/v1/nodes/${encodeURIComponent(nid)}`, { method: "DELETE" });
        $("#meta-modal").classList.add("hidden");
        toast("已从面板移除该节点记录", "ok");
        await refreshState(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#theme-presets").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-preset]");
      if (!btn) return;
      const key = btn.dataset.preset;
      const presetVars = THEME_PRESETS[key];
      if (!presetVars) return;
      applyTheme({ preset: key, vars: presetVars });
      syncThemeInputs(presetVars);
    });

    $("#btn-theme-reset").addEventListener("click", () => {
      applyTheme({ preset: "gold", vars: THEME_PRESETS.gold });
      syncThemeInputs(THEME_PRESETS.gold);
    });

    $("#theme-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const vars = {
        "--gold-1": $("#th-gold-1").value,
        "--gold-2": $("#th-gold-2").value,
        "--gold-3": $("#th-gold-3").value,
        "--gold-4": $("#th-gold-4").value,
        "--bg": $("#th-bg").value,
        "--bg-card": $("#th-bg-card").value,
        "--bg-inset": $("#th-bg").value,
        "--text": $("#th-text").value,
        "--text-muted": $("#th-text-muted").value,
        "--border": $("#th-border").value,
      };
      try {
        const res = await api("/api/v1/theme", {
          method: "PUT",
          body: JSON.stringify({ preset: state.theme.preset || "custom", vars }),
        });
        applyTheme(res.theme);
        $("#theme-modal").classList.add("hidden");
        toast("主题配色已保存至服务端", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  async function boot() {
    bindEvents();
    try {
      const sess = await fetch("/api/v1/session", { credentials: "same-origin" }).then((r) => r.json());
      if (sess.theme) applyTheme(sess.theme);
      if (!sess.authenticated) {
        showLogin();
        return;
      }
      state.csrfToken = sess.csrf_token || "";
      showApp();
      await refreshState(false);
      startPolling();
    } catch {
      showLogin();
      toast("无法连接服务端", "err");
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
