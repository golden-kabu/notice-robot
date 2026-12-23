(() => {
  "use strict";

  const state = {
    token: localStorage.getItem("teleprobe_admin_token") || "",
    theme: localStorage.getItem("teleprobe_theme") || "dark",
    isAdmin: false,
    hasPassword: false,
    publicView: true,
    filter: "all",
    nodes: [],
    pendingAction: null,
  };

  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, type = "") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("#toast-box").appendChild(el);
    setTimeout(() => el.remove(), 3000);
  }

  function applyTheme(t) {
    state.theme = t;
    document.documentElement.setAttribute("data-theme", t);
    localStorage.setItem("teleprobe_theme", t);
    $("#btn-theme").textContent = t === "dark" ? "☀️" : "🌙";
  }

  function fmtSpeed(bps) {
    const v = Math.max(0, Number(bps || 0));
    if (v >= 1048576) return `${(v / 1048576).toFixed(2)} MB/s`;
    if (v >= 1024) return `${(v / 1024).toFixed(1)} KB/s`;
    return `${Math.round(v)} B/s`;
  }

  function fmtUptime(sec) {
    const s = Math.max(0, Number(sec || 0));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}天 ${h}小时`;
    if (h > 0) return `${h}小时 ${m}分`;
    return `${m}分钟`;
  }

  function barColor(pct) {
    if (pct >= 88) return "err";
    if (pct >= 72) return "warn";
    return "ok";
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
    const resp = await fetch(path, Object.assign({}, opts, { headers }));
    const data = await resp.json().catch(() => ({ ok: false, error: "解析响应失败" }));
    if (resp.status === 401) {
      promptLogin();
      throw new Error(data.error || "请先验证管理员密码");
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `请求错误 (${resp.status})`);
    }
    return data;
  }

  function promptLogin(afterFn = null) {
    state.pendingAction = afterFn;
    $("#login-pwd").value = "";
    $("#login-modal").classList.remove("hidden");
    setTimeout(() => $("#login-pwd").focus(), 60);
  }

  function requireAdmin(fn) {
    if (state.isAdmin || !state.hasPassword) {
      fn();
    } else {
      promptLogin(fn);
    }
  }

  // ---------------- RENDER DASHBOARD ----------------

  async function refreshStatus() {
    try {
      const res = await fetch("/api/status", {
        headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
      });
      if (res.status === 401) {
        $("#login-cancel-btn").classList.add("hidden");
        promptLogin(refreshStatus);
        return;
      }
      $("#login-cancel-btn").classList.remove("hidden");
      const data = await res.json();
      if (!data.ok) return;

      state.isAdmin = Boolean(data.is_admin);
      state.hasPassword = Boolean(data.has_password);
      state.publicView = Boolean(data.public_view);
      state.nodes = data.nodes || [];

      $("#btn-admin-auth").textContent = state.isAdmin ? "🔓" : "🔒";
      $("#btn-admin-auth").title = state.isAdmin ? "已解锁管理员权限" : "点击登录管理员以管理节点";
      $("#live-clock").textContent = `最后同步：${data.server_time} · 5s 实时刷新`;

      const muteSec = Number(data.mute_remaining_sec || 0);
      const muteEl = $("#mute-badge");
      if (muteSec > 0) {
        muteEl.textContent = `🔕 静默剩 ${Math.ceil(muteSec / 60)} 分钟`;
        muteEl.classList.remove("hidden");
      } else {
        muteEl.classList.add("hidden");
      }

      renderSummary();
      renderNodes();
    } catch {
      // Silent retry on next 5s tick
    }
  }

  function renderSummary() {
    const total = state.nodes.length;
    const online = state.nodes.filter((n) => n.is_online).length;
    const offline = total - online;

    let rxBps = 0,
      txBps = 0,
      rxGb = 0,
      txGb = 0;
    for (const n of state.nodes) {
      if (n.is_online) {
        rxBps += Number(n.net_rx_bps || 0);
        txBps += Number(n.net_tx_bps || 0);
      }
      rxGb += Number(n.traffic_rx_gb || 0);
      txGb += Number(n.traffic_tx_gb || 0);
    }

    $("#sum-total").textContent = total;
    $("#sum-online").textContent = online;
    $("#sum-offline").textContent = offline;
    $("#sum-bandwidth").textContent = `↓ ${fmtSpeed(rxBps)} ｜ ↑ ${fmtSpeed(txBps)}`;
    $("#sum-traffic").textContent = `本月全网累计流量：↓ ${rxGb.toFixed(2)} GB / ↑ ${txGb.toFixed(2)} GB`;
  }

  function renderNodes() {
    const q = $("#node-search").value.trim().toLowerCase();
    let list = state.nodes;
    if (state.filter === "online") list = list.filter((n) => n.is_online);
    if (state.filter === "offline") list = list.filter((n) => !n.is_online);
    if (q) {
      list = list.filter((n) =>
        `${n.name} ${n.region} ${n.provider} ${n.os_info}`.toLowerCase().includes(q)
      );
    }

    const box = $("#node-grid");
    if (!list.length) {
      box.innerHTML = `<div class="sum-card" style="grid-column: 1 / -1; text-align:center; padding: 38px;">📭 暂无匹配的服务器监控节点</div>`;
      return;
    }

    const todayMs = Date.now();
    box.innerHTML = list
      .map((n) => {
        const isActiveMode = n.probe_mode === "tcp" || n.probe_mode === "http";
        const neverChecked = !n.is_online && Number(n.last_check_ts || 0) === 0 && Number(n.last_seen_ts || 0) === 0;
        const dotCls = n.is_online ? "on" : neverChecked ? "wait" : "off";
        let statusBadge = "";
        if (n.is_online) {
          statusBadge = `<span class="tag tag-ok">在线</span>`;
        } else if (isActiveMode) {
          statusBadge = neverChecked
            ? `<span class="tag tag-warn">⏳ 正在拨测...</span>`
            : `<span class="tag tag-err">端口不通 / 离线</span>`;
        } else {
          statusBadge =
            Number(n.last_seen_ts || 0) === 0
              ? `<span class="tag tag-warn">待接入探针</span>`
              : `<span class="tag tag-err">离线</span>`;
        }

        let expireBadge = "";
        if (n.expire_date) {
          const days = Math.ceil((new Date(n.expire_date).getTime() - todayMs) / 86400000);
          const eCls = days <= 7 ? "tag-err" : days <= 20 ? "tag-warn" : "";
          expireBadge = `<span class="tag ${eCls}">${days >= 0 ? `剩 ${days} 天到期` : "已到期"}</span>`;
        }

        let bodyHtml = "";
        if (isActiveMode) {
          bodyHtml = `
            <div class="vps-submeta">
              <span>🌐 模式：${n.probe_mode.toUpperCase()} 免安装主动拨测</span>
              <span>⚡ 响应延迟：<strong>${n.is_online ? `${n.ping_ms} ms` : "-"}</strong></span>
            </div>
            ${
              !n.is_online && n.last_error
                ? `<div style="margin-top: 8px; padding: 7px 10px; border-radius: 7px; background: var(--err-soft); color: var(--err); font-size: 0.78rem; font-weight: 600;">❌ ${esc(
                    n.last_error
                  )}</div>`
                : ""
            }
          `;
        } else {
          const tLim = Number(n.traffic_limit_gb || 0);
          const tPct = tLim > 0 ? Math.min(100, n.traffic_pct) : 0;
          const tLabel =
            tLim > 0
              ? `${n.traffic_used_gb} / ${tLim} GB (${n.traffic_pct}%)`
              : `↓ ${n.traffic_rx_gb}G / ↑ ${n.traffic_tx_gb}G`;

          bodyHtml = `
            <div class="vps-submeta">
              <span>💿 ${esc(n.os_info || "Linux")} ${n.cpu_cores ? `· ${n.cpu_cores}C` : ""}</span>
              <span>⏱ ${n.is_online ? `在线 ${fmtUptime(n.uptime_sec)}` : "等待心跳"} ${
            n.ping_ms > 0 ? `· ${n.ping_ms}ms` : ""
          }</span>
            </div>

            <div class="gauges">
              <div class="gauge-row">
                <div class="gauge-top">
                  <span>CPU (负载 ${n.load_1})</span>
                  <span class="gauge-detail">${n.cpu_pct}%</span>
                </div>
                <div class="bar-track"><div class="bar-fill ${barColor(n.cpu_pct)}" style="width:${Math.min(100, n.cpu_pct)}%"></div></div>
              </div>

              <div class="gauge-row">
                <div class="gauge-top">
                  <span>内存 ${n.swap_total_mb > 0 ? `(Swap ${Math.round(n.swap_used_mb)}/${Math.round(n.swap_total_mb)}M)` : ""}</span>
                  <span class="gauge-detail">${Math.round(n.mem_used_mb)} / ${Math.round(n.mem_total_mb)} MB (${n.mem_pct}%)</span>
                </div>
                <div class="bar-track"><div class="bar-fill ${barColor(n.mem_pct)}" style="width:${Math.min(100, n.mem_pct)}%"></div></div>
              </div>

              <div class="gauge-row">
                <div class="gauge-top">
                  <span>硬盘</span>
                  <span class="gauge-detail">${n.disk_used_gb} / ${n.disk_total_gb} GB (${n.disk_pct}%)</span>
                </div>
                <div class="bar-track"><div class="bar-fill ${barColor(n.disk_pct)}" style="width:${Math.min(100, n.disk_pct)}%"></div></div>
              </div>

              <div class="gauge-row">
                <div class="gauge-top">
                  <span>月流量 ${n.traffic_mode === "out" ? "(出站)" : "(双向)"}</span>
                  <span class="gauge-detail">${esc(tLabel)}</span>
                </div>
                <div class="bar-track"><div class="bar-fill ${barColor(tPct)}" style="width:${tLim > 0 ? tPct : 12}%"></div></div>
              </div>
            </div>
          `;
        }

        const adminBtns = state.isAdmin
          ? `
            <div class="btn-wrap">
              ${
                n.probe_mode === "agent"
                  ? `<button type="button" class="btn btn-outline btn-sm" data-inst="${n.id}">📋 安装探针</button>`
                  : isActiveMode
                  ? `<button type="button" class="btn btn-outline btn-sm" data-check="${n.id}">⚡ 立即检测</button>`
                  : ""
              }
              <button type="button" class="btn btn-ghost btn-sm" data-edit="${n.id}">✏️</button>
              <button type="button" class="btn btn-danger btn-sm" data-del="${n.id}">🗑️</button>
            </div>
          `
          : "";

        return `
          <article class="vps-card ${!n.is_online && !neverChecked ? "offline" : ""}">
            <div>
              <div class="vps-head">
                <div class="vps-title-wrap">
                  <span class="pulse-dot ${dotCls}"></span>
                  <span class="tag">${esc(n.region)}</span>
                  <h3 class="vps-name">${esc(n.name)}</h3>
                </div>
                <div class="btn-wrap">
                  ${n.provider || n.price_label ? `<span class="tag">${esc(`${n.provider} ${n.price_label}`.trim())}</span>` : ""}
                  ${expireBadge}
                  ${statusBadge}
                </div>
              </div>
              <div style="margin-top: 10px;">${bodyHtml}</div>
            </div>

            <div class="vps-foot">
              <span class="speed-pill">
                ${
                  n.probe_mode === "tcp" || n.probe_mode === "http"
                    ? `检测间隔 25s`
                    : `↓ ${fmtSpeed(n.net_rx_bps)} ｜ ↑ ${fmtSpeed(n.net_tx_bps)}`
                }
              </span>
              ${adminBtns}
            </div>
          </article>
        `;
      })
      .join("");
  }

  // ---------------- MODALS & ACTIONS ----------------

  function syncNodeModeForm() {
    const mode = $("#nd-mode").value;
    const tip = $("#nd-mode-tip");
    const targetBox = $("#nd-target-box");
    const portGroup = $("#nd-port-group");
    const trafficBox = $("#nd-traffic-box");
    const hostLabel = $("#nd-host-label");
    const hostInput = $("#nd-host");

    if (mode === "tcp") {
      tip.textContent =
        "⚡ 免安装 TCP 模式：无需去目标机器装任何脚本！只需填目标公网 IP（不要带 http://）和一个正在开启的 TCP 端口（如 SSH 默认 22，若改过 SSH 端口请填实际端口，或网站 80/443）。主控会每隔 25 秒检测存活与延迟。";
      targetBox.classList.remove("hidden");
      portGroup.classList.remove("hidden");
      trafficBox.classList.add("hidden");
      hostLabel.innerHTML = '目标服务器 IP 或域名 <span class="req">*</span>';
      hostInput.placeholder = "例如: 45.76.79.38 (只填 IP 或域名)";
      hostInput.required = true;
    } else if (mode === "http") {
      tip.textContent =
        "🌐 免安装 HTTP 模式：无需装脚本！直接填写完整网址（如 https://nodeseek.com 或 http://45.76.79.38:8080），主控会自动访问该网页测存活与响应耗时。";
      targetBox.classList.remove("hidden");
      portGroup.classList.add("hidden");
      trafficBox.classList.add("hidden");
      hostLabel.innerHTML = '目标完整网址 (URL) <span class="req">*</span>';
      hostInput.placeholder = "例如: https://example.com 或 http://1.2.3.4:8080";
      hostInput.required = true;
    } else if (mode === "local") {
      tip.textContent = "🏠 本机自检模式：直接读取探针所在这台服务器自身的 CPU、内存、硬盘与流量，无需填 IP。";
      targetBox.classList.add("hidden");
      trafficBox.classList.remove("hidden");
      hostInput.required = false;
    } else {
      tip.textContent =
        "📡 Agent 深度探针模式：保存后会弹出「一行安装命令」，需要去目标小鸡 SSH 粘贴执行一次，才能上报 CPU/内存/硬盘/网速/月流量。下方 IP 可留空（填了则额外测延迟）。";
      targetBox.classList.remove("hidden");
      portGroup.classList.remove("hidden");
      trafficBox.classList.remove("hidden");
      hostLabel.innerHTML = '目标 IP 或域名 <span class="opt">(选填，填了可顺带测 TCP 延迟)</span>';
      hostInput.placeholder = "可留空，或填如 45.76.79.38";
      hostInput.required = false;
    }
  }

  function openNodeModal(node = null) {
    $("#node-form").reset();
    if (!node) {
      $("#node-modal-title").textContent = "➕ 添加监控服务器";
      $("#nd-id").value = "";
      $("#nd-region").value = "🇺🇸 LA";
      $("#nd-mode").value = "agent";
      $("#nd-port").value = "22";
      $("#nd-traffic-limit").value = "500";
      $("#nd-reset-day").value = "1";
      $("#nd-alert").checked = true;
      $("#nd-reset-traffic-wrap").classList.add("hidden");
    } else {
      $("#node-modal-title").textContent = `✏️ 编辑服务器：${node.name}`;
      $("#nd-id").value = node.id;
      $("#nd-name").value = node.name;
      $("#nd-region").value = node.region || "🇺🇸 US";
      $("#nd-mode").value = node.probe_mode || "agent";
      $("#nd-provider").value = node.provider || "";
      $("#nd-host").value = node.target_host || "";
      $("#nd-port").value = node.target_port || 22;
      $("#nd-traffic-limit").value = node.traffic_limit_gb ?? 0;
      $("#nd-traffic-mode").value = node.traffic_mode || "both";
      $("#nd-reset-day").value = node.reset_day || 1;
      $("#nd-price").value = node.price_label || "";
      $("#nd-expire").value = node.expire_date || "";
      $("#nd-sort").value = node.sort_order || 0;
      $("#nd-alert").checked = Boolean(node.alert_enabled);
      $("#nd-reset-traffic-wrap").classList.remove("hidden");
      $("#nd-reset-traffic").checked = false;
    }
    syncNodeModeForm();
    $("#node-modal").classList.remove("hidden");
  }

  async function showInstallModal(nodeId) {
    try {
      const res = await api(`/api/nodes/${nodeId}/install`);
      $("#inst-title").textContent = `📋 「${res.node_name}」一键接入命令`;
      $("#inst-cmd-text").textContent = res.install_cmd;
      $("#uninst-cmd-text").textContent = res.uninstall_cmd;
      $("#install-modal").classList.remove("hidden");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function openSettingsModal() {
    try {
      const res = await api("/api/settings");
      const s = res.settings;
      $("#st-bot-token").value = s.PROBE_BOT_TOKEN || "";
      $("#st-owner-id").value = s.OWNER_CHAT_ID || "";
      $("#st-public-url").value = s.PUBLIC_URL || "";
      $("#st-public-view").value = s.PUBLIC_VIEW || "1";
      $("#st-admin-pwd").value = "";
      $("#st-offline-sec").value = s.OFFLINE_SECONDS || "90";
      $("#st-cpu").value = s.ALERT_CPU_PCT || "90";
      $("#st-mem").value = s.ALERT_MEM_PCT || "90";
      $("#st-disk").value = s.ALERT_DISK_PCT || "88";
      $("#st-traffic").value = s.ALERT_TRAFFIC_PCT || "85";

      const logs = res.alert_logs || [];
      $("#alert-log-list").innerHTML = logs.length
        ? logs
            .map(
              (l) => `
              <div class="log-row">
                <span>${l.level === "recovery" ? "🟢" : l.level === "offline" ? "🔴" : "⚠️"} <strong>[${esc(
                l.node_name
              )}]</strong> ${esc(l.message)}</span>
                <span class="muted">${esc(l.created_at)}</span>
              </div>
            `
            )
            .join("")
        : `<div class="muted" style="font-size:0.83rem;">暂无异常告警记录</div>`;

      $("#settings-modal").classList.remove("hidden");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  function bindEvents() {
    $("#btn-theme").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $("#btn-admin-auth").addEventListener("click", () => {
      if (state.isAdmin && state.hasPassword) {
        if (confirm("退出当前浏览器的管理员解锁状态？")) {
          state.token = "";
          localStorage.removeItem("teleprobe_admin_token");
          refreshStatus();
        }
      } else {
        promptLogin(refreshStatus);
      }
    });

    $("#login-cancel-btn").addEventListener("click", () => $("#login-modal").classList.add("hidden"));

    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ password: $("#login-pwd").value }),
        });
        state.token = res.token || "";
        localStorage.setItem("teleprobe_admin_token", state.token);
        $("#login-modal").classList.add("hidden");
        toast("管理员已解锁", "ok");
        await refreshStatus();
        if (state.pendingAction) {
          const fn = state.pendingAction;
          state.pendingAction = null;
          fn();
        }
      } catch (err) {
        toast(err.message, "err");
      }
    });

    document.addEventListener("click", (e) => {
      const closeBtn = e.target.closest("[data-close]");
      if (closeBtn) {
        $(`#${closeBtn.dataset.close}`).classList.add("hidden");
        return;
      }
      if (e.target.classList.contains("modal-backdrop") && e.target.id !== "login-modal") {
        e.target.classList.add("hidden");
      }
    });

    $("#btn-add-node").addEventListener("click", () => requireAdmin(() => openNodeModal(null)));
    $("#btn-settings").addEventListener("click", () => requireAdmin(openSettingsModal));
    $("#nd-mode").addEventListener("change", syncNodeModeForm);

    $("#status-filters").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-filter]");
      if (!btn) return;
      state.filter = btn.dataset.filter;
      $$("#status-filters .pill").forEach((p) => p.classList.toggle("active", p === btn));
      renderNodes();
    });

    $("#node-search").addEventListener("input", renderNodes);

    // Save Node
    $("#node-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("#nd-id").value;
      const payload = {
        name: $("#nd-name").value.trim(),
        region: $("#nd-region").value.trim(),
        probe_mode: $("#nd-mode").value,
        provider: $("#nd-provider").value.trim(),
        target_host: $("#nd-host").value.trim(),
        target_port: Number($("#nd-port").value || 22),
        traffic_limit_gb: Number($("#nd-traffic-limit").value || 0),
        traffic_mode: $("#nd-traffic-mode").value,
        reset_day: Number($("#nd-reset-day").value || 1),
        price_label: $("#nd-price").value.trim(),
        expire_date: $("#nd-expire").value,
        sort_order: Number($("#nd-sort").value || 0),
        alert_enabled: $("#nd-alert").checked,
        reset_traffic_now: $("#nd-reset-traffic").checked,
      };
      try {
        if (id) {
          await api(`/api/nodes/${id}`, { method: "PUT", body: JSON.stringify(payload) });
          toast("节点配置已更新", "ok");
        } else {
          const created = await api("/api/nodes", { method: "POST", body: JSON.stringify(payload) });
          toast("服务器节点已添加！", "ok");
          $("#node-modal").classList.add("hidden");
          await refreshStatus();
          if (created.node.probe_mode === "agent") {
            await showInstallModal(created.node.id);
          }
          return;
        }
        $("#node-modal").classList.add("hidden");
        await refreshStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Node card buttons
    $("#node-grid").addEventListener("click", async (e) => {
      const instBtn = e.target.closest("[data-inst]");
      if (instBtn) {
        showInstallModal(Number(instBtn.dataset.inst));
        return;
      }
      const chkBtn = e.target.closest("[data-check]");
      if (chkBtn) {
        try {
          chkBtn.disabled = true;
          chkBtn.textContent = "⏳ 检测中...";
          const res = await api(`/api/nodes/${chkBtn.dataset.check}/check`, { method: "POST" });
          if (res.is_online) {
            toast(`✅ 连接正常！响应延迟 ${res.ping_ms} ms`, "ok");
          } else {
            toast(`❌ ${res.last_error || "端口无法连接"}`, "err");
          }
          await refreshStatus();
        } catch (err) {
          toast(err.message, "err");
        } finally {
          chkBtn.disabled = false;
        }
        return;
      }
      const editBtn = e.target.closest("[data-edit]");
      if (editBtn) {
        const n = state.nodes.find((x) => x.id === Number(editBtn.dataset.edit));
        if (n) openNodeModal(n);
        return;
      }
      const delBtn = e.target.closest("[data-del]");
      if (delBtn) {
        const n = state.nodes.find((x) => x.id === Number(delBtn.dataset.del));
        if (!n || !confirm(`确定删除监控节点「${n.name}」吗？`)) return;
        try {
          await api(`/api/nodes/${n.id}`, { method: "DELETE" });
          toast("节点已删除", "ok");
          await refreshStatus();
        } catch (err) {
          toast(err.message, "err");
        }
      }
    });

    $("#btn-copy-install").addEventListener("click", async () => {
      const cmd = $("#inst-cmd-text").textContent;
      await navigator.clipboard.writeText(cmd).catch(() => {});
      toast("已复制一键安装命令！去目标 VPS 粘贴执行即可", "ok");
    });

    // Settings actions
    $("#settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const newPwd = $("#st-admin-pwd").value.trim();
      const payload = {
        PROBE_BOT_TOKEN: $("#st-bot-token").value.trim(),
        OWNER_CHAT_ID: $("#st-owner-id").value.trim(),
        PUBLIC_URL: $("#st-public-url").value.trim(),
        PUBLIC_VIEW: $("#st-public-view").value,
        OFFLINE_SECONDS: $("#st-offline-sec").value,
        ALERT_CPU_PCT: $("#st-cpu").value,
        ALERT_MEM_PCT: $("#st-mem").value,
        ALERT_DISK_PCT: $("#st-disk").value,
        ALERT_TRAFFIC_PCT: $("#st-traffic").value,
      };
      if (newPwd !== "") {
        payload.update_password = true;
        payload.ADMIN_PASSWORD = newPwd;
      }
      try {
        const res = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
        if (res.admin_token) {
          state.token = res.admin_token;
          localStorage.setItem("teleprobe_admin_token", state.token);
        }
        toast(res.message, "ok");
        $("#settings-modal").classList.add("hidden");
        await refreshStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#btn-mute-30").addEventListener("click", async () => {
      try {
        const res = await api("/api/mute", { method: "POST", body: JSON.stringify({ minutes: 30 }) });
        toast(res.message, "ok");
        await refreshStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#btn-unmute").addEventListener("click", async () => {
      try {
        const res = await api("/api/mute", { method: "POST", body: JSON.stringify({ minutes: 0 }) });
        toast(res.message, "ok");
        await refreshStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#btn-test-tg").addEventListener("click", async () => {
      try {
        const res = await api("/api/test-tg", { method: "POST" });
        toast(res.message, "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  function boot() {
    applyTheme(state.theme);
    bindEvents();
    refreshStatus();
    setInterval(refreshStatus, 5000);
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
