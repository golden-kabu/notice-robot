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

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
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
    state.theme = {
      preset: themeObj.preset || "gold",
      vars: Object.assign({}, THEME_PRESETS.gold, themeObj.vars),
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

  function renderNodeCard(n) {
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

    return `
      <article class="node-card metal-card">
        <div class="node-head">
          <div>
            <h2 class="node-name metal-text">${esc(title)}</h2>
            <div class="node-sub mono">${esc(n.hostname)} · ID: ${esc(n.node_id)}${n.online ? ` · 运行 ${fmtUptime(n.uptime_sec)}` : ""}</div>
          </div>
          <span class="status-chip ${statusCls}"><i class="dot"></i>${esc(statusTxt)}</span>
        </div>

        <div class="metrics-stack">
          <div class="metric-row">
            <div class="metric-top">
              <span class="metric-label">CPU 使用率</span>
              <span class="metric-val mono">${Number(n.cpu_pct || 0).toFixed(1)}%</span>
            </div>
            <div class="bar-track"><div class="bar-fill ${barClass(n.cpu_pct)}" style="width:${Math.min(100, n.cpu_pct || 0)}%"></div></div>
          </div>

          <div class="metric-row">
            <div class="metric-top">
              <span class="metric-label">内存使用率</span>
              <span class="metric-val mono">${Number(n.mem_pct || 0).toFixed(1)}% (${fmtBytes(n.mem_used_bytes)} / ${fmtBytes(n.mem_total_bytes)})</span>
            </div>
            <div class="bar-track"><div class="bar-fill ${barClass(n.mem_pct)}" style="width:${Math.min(100, n.mem_pct || 0)}%"></div></div>
          </div>

          <div class="metric-row">
            <div class="metric-top">
              <span class="metric-label">磁盘使用率 (/)</span>
              <span class="metric-val mono">${Number(n.disk_pct || 0).toFixed(1)}% (${fmtBytes(n.disk_used_bytes)} / ${fmtBytes(n.disk_total_bytes)})</span>
            </div>
            <div class="bar-track"><div class="bar-fill ${barClass(n.disk_pct)}" style="width:${Math.min(100, n.disk_pct || 0)}%"></div></div>
          </div>
        </div>

        <div class="net-box">
          <div class="net-cell">
            <span>实时下行 (RX)</span>
            <strong class="mono metal-text">↓ ${fmtRate(n.rx_bps)}</strong>
          </div>
          <div class="net-cell">
            <span>实时上行 (TX)</span>
            <strong class="mono metal-text">↑ ${fmtRate(n.tx_bps)}</strong>
          </div>
          <div class="iface-note mono">非 lo 网卡汇总：${esc(ifaceTxt)}</div>
        </div>

        ${
          state.showCumul
            ? `<div class="cumul-box mono">
                <div class="cumul-line">
                  <span>本月累计 (${esc(n.monthly_ym)})</span>
                  <strong>↓ ${fmtBytes(n.monthly_rx_bytes)} · ↑ ${fmtBytes(n.monthly_tx_bytes)} · 共 ${fmtBytes(mTotal)}</strong>
                </div>
                <div class="cumul-line">
                  <span>计费周期 (${esc(n.cycle_start)} 起)</span>
                  <strong>${fmtBytes(cTotal)}${
                    hasQuota
                      ? ` / ${n.monthly_quota_gb} GB · 剩 ${fmtBytes(n.quota_remaining_bytes)}`
                      : " (未设配额)"
                  }</strong>
                </div>
                ${
                  hasQuota
                    ? `<div class="bar-track"><div class="bar-fill ${barClass(n.quota_used_pct || 0)}" style="width:${Math.min(100, n.quota_used_pct || 0)}%"></div></div>`
                    : ""
                }
              </div>`
            : ""
        }

        <div class="meta-box">
          ${
            hasMeta
              ? `<div class="meta-grid">
                  ${n.expire_date ? `<span class="meta-tag"><span>到期：</span><strong class="mono">${esc(n.expire_date)}</strong>${daysHint ? ` (${esc(daysHint)})` : ""}</span>` : ""}
                  ${n.memo_uid ? `<span class="meta-tag"><span>便签编号：</span><strong class="mono">${esc(n.memo_uid)}</strong></span>` : ""}
                  ${safeUrl ? `<span class="meta-tag"><span>网站：</span><a class="meta-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">打开链接 ↗</a></span>` : ""}
                </div>
                ${n.notes ? `<div class="meta-notes">${esc(n.notes)}</div>` : ""}`
              : `<span style="color:var(--text-muted)">暂无备注信息（可点击右下角配置过期时间、关联网站、便签编号与自由备注）</span>`
          }
        </div>

        <div class="node-foot">
          <span class="mono">${n.last_seen_ts ? `最近上报 ${new Date(n.last_seen_ts * 1000).toLocaleTimeString()}` : "等待上报"}</span>
          <button type="button" class="btn btn-outline btn-sm" data-edit-node="${esc(n.node_id)}">编辑备注</button>
        </div>
      </article>
    `;
  }

  function renderNodes() {
    const stage = $("#nodes-stage");
    stage.className = `nodes-stage layout-${state.layout}`;
    $$("#layout-switcher .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.layout === state.layout));

    const onlineCnt = state.nodes.filter((n) => n.online).length;
    $("#summary-pill").textContent = `${onlineCnt} / ${state.nodes.length} 在线`;

    if (!state.nodes.length) {
      $("#pager-bar").classList.add("hidden");
      stage.innerHTML = `
        <div class="empty-state metal-card">
          <h2 class="metal-text">尚未收到任何被监控 VPS 上报</h2>
          <p>在被监控 Linux VPS 上以非 root 用户 <code>monitor</code> 启动 Agent，通过 HTTPS POST 推送至 <code>/api/v1/ingest</code> 后节点将自动呈现。</p>
        </div>
      `;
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

    stage.innerHTML = slice.map(renderNodeCard).join("");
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
        $(`#${closeBtn.dataset.closeModal}`).classList.add("hidden");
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
