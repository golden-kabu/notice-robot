(() => {
  "use strict";

  const state = {
    authenticated: false,
    username: "admin",
    days: 7,
    trafficWho: "both",
    dash: null,
    scripts: null,
    pollTimer: null,
  };

  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, type = "info") {
    const box = $("#toast-box");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 3200);
  }

  async function copyText(text, label = "内容") {
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制${label}`, "ok");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(`已复制${label}`, "ok");
    }
  }

  function fmtBytes(b) {
    const n = Number(b || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(2)} MB`;
    return `${(n / 1024 ** 3).toFixed(2)} GB`;
  }

  function fmtDuration(mins) {
    const m = Math.max(0, Math.round(Number(mins || 0)));
    if (m === 0) return "0 分钟";
    if (m < 60) return `${m} 分钟`;
    const h = Math.floor(m / 60);
    const rem = m % 60;
    return rem ? `${h} 小时 ${rem} 分` : `${h} 小时`;
  }

  function fmtAgo(sec) {
    if (sec === null || sec === undefined) return "暂无记录";
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return `${s} 秒前`;
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    return `${Math.floor(s / 86400)} 天前`;
  }

  async function api(path, options = {}) {
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    const resp = await fetch(path, Object.assign({ credentials: "same-origin" }, options, { headers }));
    const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
    if (resp.status === 401) {
      state.authenticated = false;
      $("#login-overlay").classList.remove("hidden");
      throw new Error(data.error || "请先登录");
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  // ---------------- TOOLTIP ----------------

  function showTip(e, html) {
    const tip = $("#chart-tooltip");
    tip.innerHTML = html;
    tip.classList.remove("hidden");
    const pad = 14;
    const x = Math.min(window.innerWidth - tip.offsetWidth - pad, e.clientX + 14);
    const y = Math.max(pad, e.clientY - tip.offsetHeight - 12);
    tip.style.left = `${Math.max(pad, x)}px`;
    tip.style.top = `${y}px`;
  }

  function hideTip() {
    $("#chart-tooltip").classList.add("hidden");
  }

  // ---------------- DASHBOARD RENDERING ----------------

  function renderHeaderAndBanner(d) {
    const node = d.node;
    $("#node-id-badge").textContent = node.node_id || "Transit Node";
    $("#node-meta-sub").textContent = `${node.node_ip || "未配置IP"} · ${node.landing_note || ""} · 限速 ${node.rate_limit_text || "~32 Mbps"}`;

    const sbDot = $("#singbox-dot");
    const sbTxt = $("#singbox-text");
    if (!node.agent_ever_seen) {
      sbDot.className = "dot";
      sbTxt.textContent = "sing-box 待接入";
    } else if (node.singbox_status === "active") {
      sbDot.className = "dot ok";
      sbTxt.textContent = "sing-box 运行中";
    } else {
      sbDot.className = "dot bad";
      sbTxt.textContent = `sing-box: ${node.singbox_status}`;
    }

    const hbDot = $("#hb-dot");
    const hbTxt = $("#hb-text");
    const banner = $("#agent-banner");
    const bannerTxt = $("#agent-banner-text");

    if (!node.agent_ever_seen) {
      hbDot.className = "dot warn";
      hbTxt.textContent = "等待首次上报";
      banner.className = "agent-banner info";
      bannerTxt.textContent = "⏳ 尚未收到采集端首次上报：请点击右侧按钮复制一键安装脚本，到 DMIT ProTiny 服务器执行即可在 1 分钟内开始实时监控。";
    } else if (!node.agent_online) {
      hbDot.className = "dot bad";
      hbTxt.textContent = `心跳超时 (${fmtAgo(node.heartbeat_age_sec)})`;
      banner.className = "agent-banner danger";
      bannerTxt.textContent = `🚨 采集端离线 / 心跳超时！已超过 3 分钟（上次上报：${node.last_report_at}，${fmtAgo(node.heartbeat_age_sec)}）未收到节点 ${node.node_id} 的心跳数据。`;
    } else {
      hbDot.className = "dot ok";
      hbTxt.textContent = `心跳正常 · ${fmtAgo(node.heartbeat_age_sec)}`;
      banner.className = "agent-banner hidden";
    }
  }

  function renderOverview(d) {
    const [fa, fb] = d.friends;
    const monthTotal = (fa?.month_bytes || 0) + (fb?.month_bytes || 0);
    const quotaTotal = (fa?.quota_gb || 0) + (fb?.quota_gb || 0);
    const todayTotal = (fa?.today_bytes || 0) + (fb?.today_bytes || 0);
    const liveRate = (fa?.current_mbps || 0) + (fb?.current_mbps || 0);
    const onlineCnt = d.friends.filter((f) => f.status === "online").length;
    const totalConns = d.friends.reduce((s, f) => s + (f.current_conns || 0), 0);
    const multiWarn = d.friends.some((f) => f.multi_ip_warning);
    const quotaWarn = d.friends.some((f) => f.quota_pct >= 80);

    $("#ov-month-total").textContent = fmtBytes(monthTotal);
    $("#ov-month-quota").textContent = `双人总配额 ${quotaTotal} GB`;
    $("#ov-today-total").textContent = fmtBytes(todayTotal);
    $("#ov-live-rate").textContent = `当前合计速率 ${liveRate.toFixed(2)} Mbps`;
    $("#ov-online-count").textContent = `${onlineCnt} / ${d.friends.length}`;
    $("#ov-total-conns").textContent = `活跃 TCP 连接 ${totalConns}`;
    $("#ov-server-time").textContent = `数据时间 ${d.server_time.slice(11)}`;

    const secEl = $("#ov-security-state");
    if (!d.node.agent_online && d.node.agent_ever_seen) {
      secEl.textContent = "🔴 采集端失联";
      secEl.style.color = "var(--danger)";
    } else if (multiWarn) {
      secEl.textContent = "⚠️ 检测到多 IP 并发";
      secEl.style.color = "var(--amber)";
    } else if (quotaWarn) {
      secEl.textContent = "🟠 通道流量预警";
      secEl.style.color = "var(--amber)";
    } else {
      secEl.textContent = "🟢 通道状态正常";
      secEl.style.color = "var(--emerald)";
    }
  }

  function heatLevel(mins) {
    if (mins <= 0) return "";
    if (mins <= 10) return "lvl-1";
    if (mins <= 25) return "lvl-2";
    if (mins <= 45) return "lvl-3";
    return "lvl-4";
  }

  function renderFriends(d) {
    const grid = $("#friends-grid");
    const curHour = d.current_hour;

    // Update chart filter button names dynamically
    if (d.friends[0]) $("#seg-label-a").textContent = d.friends[0].display_name;
    if (d.friends[1]) $("#seg-label-b").textContent = d.friends[1].display_name;

    grid.innerHTML = d.friends
      .map((f) => {
        const statusMap = {
          online: { cls: "online", icon: "🟢", label: "在线中" },
          offline: { cls: "offline", icon: "⚫", label: "离线" },
          blocked: { cls: "blocked", icon: "🔴", label: "已封停" },
        };
        const st = statusMap[f.status] || statusMap.offline;
        const pctClamped = Math.min(100, Math.max(0, f.quota_pct));
        const qCls = f.quota_pct >= 95 ? "danger" : f.quota_pct >= 80 ? "warn" : "";

        const heatCells = (f.hourly_24 || [])
          .map(
            (h) => `
            <div class="hm-cell ${heatLevel(h.active_minutes)} ${h.hour === curHour ? "now" : ""}"
                 data-hm-tip="${esc(f.display_name)} · 今日 ${String(h.hour).padStart(2, "0")}:00~${String(h.hour).padStart(2, "0")}:59<br>在线时长：<b>${h.active_minutes} 分钟</b><br>消耗流量：<b>${fmtBytes(h.bytes_used)}</b>${h.peak_ips >= 2 ? `<br><span style='color:#fbbf24'>⚠️ 峰值 ${h.peak_ips} 个并发 IP</span>` : ""}">
            </div>`
          )
          .join("");

        const ipHtml = f.current_ips.length
          ? f.current_ips.map((ip) => `<span class="ip-tag mono">${esc(ip)}</span>`).join("")
          : `<span class="muted">当前无活跃来源 IP</span>`;

        const syncTip = !f.policy_synced
          ? `<span class="sync-pending">⏳ ${f.desired_blocked ? "待封停" : "待解封"} (≤1分钟生效)</span>`
          : "";

        return `
          <article class="friend-card glass friend-${f.key} ${f.status === "blocked" ? "state-blocked" : ""}">
            <div class="fr-head">
              <div>
                <div class="fr-name-wrap">
                  <span class="fr-name">${esc(f.display_name)}</span>
                  <span class="chip mono">:${f.port}</span>
                  ${f.auto_quota_block ? '<span class="chip" title="超额自动封停已开启">🛡️ 超额自封</span>' : ""}
                </div>
                <div class="fr-notes">${esc(f.notes || `端口 ${f.port} · ${f.counter_name}`)}</div>
              </div>
              <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                ${syncTip}
                <span class="state-badge ${st.cls}">${st.icon} ${st.label}</span>
              </div>
            </div>

            ${
              f.multi_ip_warning
                ? `<div class="multi-ip-alert">
                     <strong>⚠️ 检测到多 IP 并发（${f.current_ip_count} 个公网来源 IP），疑似多设备同时使用或转借</strong>
                     <code>${esc(f.current_ips.join("  ·  "))}</code>
                   </div>`
                : ""
            }

            <div class="quota-block">
              <div class="quota-top">
                <div>
                  <span class="quota-used mono">${fmtBytes(f.month_bytes)}</span>
                  <span class="quota-cap mono"> / ${f.quota_gb} GB (本月配额)</span>
                </div>
                <span class="quota-pct mono ${qCls}">${f.quota_pct.toFixed(1)}%</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill ${qCls}" style="width:${pctClamped}%;"></div>
              </div>
            </div>

            <div class="kpi-grid">
              <div class="kpi-cell">
                <span>实时速率</span>
                <strong class="mono">${f.current_mbps.toFixed(2)} Mbps</strong>
              </div>
              <div class="kpi-cell">
                <span>今日流量</span>
                <strong class="mono">${fmtBytes(f.today_bytes)}</strong>
              </div>
              <div class="kpi-cell">
                <span>历史总累计</span>
                <strong class="mono">${fmtBytes(f.total_bytes)}</strong>
              </div>
              <div class="kpi-cell">
                <span>并发连接 / IP</span>
                <strong class="mono" style="${f.multi_ip_warning ? "color:var(--amber)" : ""}">${f.current_conns} 连 · ${f.current_ip_count} IP</strong>
              </div>
            </div>

            <div class="time-grid">
              <div class="time-item">
                <span>本次连续在线</span>
                <strong class="mono" style="${f.streak_minutes > 0 ? "color:var(--emerald)" : ""}">
                  ${f.streak_minutes > 0 ? `已连续 ${fmtDuration(f.streak_minutes)}` : "当前离线"}
                </strong>
              </div>
              <div class="time-item">
                <span>今日累计在线</span>
                <strong class="mono">${fmtDuration(f.today_active_minutes)}</strong>
              </div>
              <div class="time-item">
                <span>本月累计在线</span>
                <strong class="mono">${fmtDuration(f.month_active_minutes)}</strong>
              </div>
              <div class="time-item">
                <span>最后活跃时间</span>
                <strong class="mono">${f.last_active_at ? `${f.last_active_at.slice(5, 16)} (${fmtAgo(f.last_active_ago_sec)})` : "暂无记录"}</strong>
              </div>
            </div>

            <div class="heatmap-wrap">
              <div class="heatmap-head">
                <span>🔥 今日 24 小时活跃热力时间轴</span>
                <span>越亮代表该小时在线越久</span>
              </div>
              <div class="heatmap-bar">${heatCells}</div>
              <div class="heatmap-axis mono">
                <span>00:00</span><span>06:00</span><span>12:00</span><span>18:00</span><span>23:00</span>
              </div>
            </div>

            <div class="fr-foot">
              <div class="ip-pills">
                <span>活跃来源：</span>
                ${ipHtml}
              </div>
              <div class="fr-actions">
                <button type="button" class="btn btn-ghost btn-sm" data-edit-fr="${f.key}">✏️ 备注 / 配额</button>
                ${
                  f.manual_blocked
                    ? `<button type="button" class="btn btn-emerald btn-sm" data-toggle-block="${f.key}" data-next="0">▶️ 恢复放行</button>`
                    : `<button type="button" class="btn btn-danger-ghost btn-sm" data-toggle-block="${f.key}" data-next="1">⏸️ 手动临时停用</button>`
                }
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  // ---------------- PURE SVG INTERACTIVE CHARTS ----------------

  function renderTrafficChart(d) {
    const wrap = $("#traffic-chart");
    const leg = $("#traffic-legend");
    const fa = d.friends[0];
    const fb = d.friends[1];
    if (!fa || !fb) return;

    const showA = state.trafficWho === "both" || state.trafficWho === "a";
    const showB = state.trafficWho === "both" || state.trafficWho === "b";

    leg.innerHTML = [
      showA ? `<span><i class="leg-dot" style="background:#38bdf8"></i>${esc(fa.display_name)}</span>` : "",
      showB ? `<span><i class="leg-dot" style="background:#a78bfa"></i>${esc(fb.display_name)}</span>` : "",
    ].join("");

    const n = fa.daily_traffic.length;
    let maxBytes = 1024 * 1024; // min 1 MB scale
    for (let i = 0; i < n; i++) {
      if (showA) maxBytes = Math.max(maxBytes, fa.daily_traffic[i].bytes_used);
      if (showB) maxBytes = Math.max(maxBytes, fb.daily_traffic[i].bytes_used);
    }

    const W = 620;
    const H = 225;
    const padL = 54;
    const padR = 12;
    const padT = 14;
    const padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    let svg = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">`;
    // Horizontal gridlines (4 ticks)
    for (let g = 0; g <= 4; g++) {
      const y = padT + (plotH * g) / 4;
      const val = maxBytes * (1 - g / 4);
      svg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.12)" stroke-width="1"/>`;
      svg += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" fill="#94a3b8" font-size="10">${esc(fmtBytes(val))}</text>`;
    }

    const slotW = plotW / n;
    const labelStep = n > 14 ? Math.ceil(n / 7) : 1;

    for (let i = 0; i < n; i++) {
      const da = fa.daily_traffic[i];
      const db = fb.daily_traffic[i];
      const x0 = padL + i * slotW;
      const tipHtml = `<b>${esc(da.date)}</b><br>${showA ? `<span style="color:#38bdf8">${esc(fa.display_name)}</span>：<b>${fmtBytes(da.bytes_used)}</b><br>` : ""}${showB ? `<span style="color:#a78bfa">${esc(fb.display_name)}</span>：<b>${fmtBytes(db.bytes_used)}</b>` : ""}`;

      if (showA && showB) {
        const bw = Math.max(3, Math.min(18, slotW * 0.34));
        const gap = Math.max(1.5, bw * 0.22);
        const cx = x0 + slotW / 2;
        const hA = Math.max(da.bytes_used > 0 ? 3 : 0, (da.bytes_used / maxBytes) * plotH);
        const hB = Math.max(db.bytes_used > 0 ? 3 : 0, (db.bytes_used / maxBytes) * plotH);
        svg += `<rect class="chart-bar" x="${cx - bw - gap / 2}" y="${padT + plotH - hA}" width="${bw}" height="${hA}" rx="3" fill="#38bdf8" data-hm-tip="${esc(tipHtml)}"/>`;
        svg += `<rect class="chart-bar" x="${cx + gap / 2}" y="${padT + plotH - hB}" width="${bw}" height="${hB}" rx="3" fill="#a78bfa" data-hm-tip="${esc(tipHtml)}"/>`;
      } else {
        const item = showA ? da : db;
        const color = showA ? "#38bdf8" : "#a78bfa";
        const bw = Math.max(4, Math.min(28, slotW * 0.56));
        const h = Math.max(item.bytes_used > 0 ? 3 : 0, (item.bytes_used / maxBytes) * plotH);
        svg += `<rect class="chart-bar" x="${x0 + (slotW - bw) / 2}" y="${padT + plotH - h}" width="${bw}" height="${h}" rx="4" fill="${color}" data-hm-tip="${esc(tipHtml)}"/>`;
      }

      if (i % labelStep === 0 || i === n - 1) {
        svg += `<text x="${x0 + slotW / 2}" y="${H - 8}" text-anchor="middle" fill="#94a3b8" font-size="10">${esc(da.label)}</text>`;
      }
    }
    svg += "</svg>";
    wrap.innerHTML = svg;
  }

  function renderDurationChart(d) {
    const wrap = $("#duration-chart");
    const leg = $("#duration-legend");
    const fa = d.friends[0];
    const fb = d.friends[1];
    if (!fa || !fb) return;

    leg.innerHTML = `
      <span><i class="leg-dot" style="background:#34d399"></i>${esc(fa.display_name)}</span>
      <span><i class="leg-dot" style="background:#fbbf24"></i>${esc(fb.display_name)}</span>
    `;

    const n = fa.daily_duration_7d.length;
    let maxMins = 30;
    for (let i = 0; i < n; i++) {
      maxMins = Math.max(maxMins, fa.daily_duration_7d[i].active_minutes, fb.daily_duration_7d[i].active_minutes);
    }
    // Round up nicely
    maxMins = Math.ceil(maxMins / 30) * 30;

    const W = 500;
    const H = 225;
    const padL = 48;
    const padR = 12;
    const padT = 14;
    const padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    let svg = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">`;
    for (let g = 0; g <= 4; g++) {
      const y = padT + (plotH * g) / 4;
      const val = Math.round(maxMins * (1 - g / 4));
      const lbl = val >= 60 ? `${(val / 60).toFixed(1)}h` : `${val}m`;
      svg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.12)" stroke-width="1"/>`;
      svg += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" fill="#94a3b8" font-size="10">${lbl}</text>`;
    }

    const slotW = plotW / n;
    for (let i = 0; i < n; i++) {
      const da = fa.daily_duration_7d[i];
      const db = fb.daily_duration_7d[i];
      const x0 = padL + i * slotW;
      const cx = x0 + slotW / 2;
      const bw = Math.min(18, slotW * 0.32);
      const gap = 3;
      const hA = Math.max(da.active_minutes > 0 ? 3 : 0, (da.active_minutes / maxMins) * plotH);
      const hB = Math.max(db.active_minutes > 0 ? 3 : 0, (db.active_minutes / maxMins) * plotH);
      const tipHtml = `<b>${esc(da.date)}</b><br><span style="color:#34d399">${esc(fa.display_name)}</span>：<b>${fmtDuration(da.active_minutes)}</b><br><span style="color:#fbbf24">${esc(fb.display_name)}</span>：<b>${fmtDuration(db.active_minutes)}</b>`;

      svg += `<rect class="chart-bar" x="${cx - bw - gap / 2}" y="${padT + plotH - hA}" width="${bw}" height="${hA}" rx="4" fill="#34d399" data-hm-tip="${esc(tipHtml)}"/>`;
      svg += `<rect class="chart-bar" x="${cx + gap / 2}" y="${padT + plotH - hB}" width="${bw}" height="${hB}" rx="4" fill="#fbbf24" data-hm-tip="${esc(tipHtml)}"/>`;
      svg += `<text x="${cx}" y="${H - 8}" text-anchor="middle" fill="#94a3b8" font-size="10">${esc(da.label)}</text>`;
    }
    svg += "</svg>";
    wrap.innerHTML = svg;
  }

  function renderAlerts(d) {
    const box = $("#alerts-list");
    const list = d.alerts || [];
    if (!list.length) {
      box.innerHTML = `<div class="muted" style="text-align:center; padding: 24px 0; font-size:0.84rem;">🛡️ 暂无异常告警或管控操作记录</div>`;
      return;
    }
    box.innerHTML = list
      .map(
        (a) => `
        <div class="alert-row lvl-${esc(a.level || "info")}">
          <div>
            <div class="alert-title">${esc(a.title)}</div>
            ${a.detail ? `<div class="alert-detail">${esc(a.detail)}</div>` : ""}
          </div>
          <span class="alert-time mono">${esc(String(a.created_at || "").slice(5, 16))}</span>
        </div>`
      )
      .join("");
  }

  async function loadDashboard(silent = false) {
    try {
      const data = await api(`/api/dashboard?days=${state.days}`);
      state.dash = data;
      renderHeaderAndBanner(data);
      renderOverview(data);
      renderFriends(data);
      renderTrafficChart(data);
      renderDurationChart(data);
      renderAlerts(data);
    } catch (e) {
      if (!silent) toast(e.message, "err");
    }
  }

  async function openScriptsModal() {
    try {
      const res = await api("/api/scripts");
      state.scripts = res;
      $("#scr-push-url").textContent = res.push_url;
      $("#scr-agent-token").textContent = res.agent_token;
      $("#scr-install-code").textContent = res.install_script;
      $("#scr-uninstall-code").textContent = res.uninstall_script;
      $("#scripts-modal").classList.remove("hidden");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  function openFriendModal(key) {
    const fr = (state.dash?.friends || []).find((x) => x.key === key);
    if (!fr) return;
    $("#fr-key").value = fr.key;
    $("#friend-modal-title").textContent = `✏️ 配置「${fr.display_name}」(端口 :${fr.port})`;
    $("#fr-name").value = fr.display_name;
    $("#fr-quota").value = fr.quota_gb;
    $("#fr-notes").value = fr.notes || "";
    $("#fr-auto-block").checked = Boolean(fr.auto_quota_block);
    $("#friend-modal").classList.remove("hidden");
  }

  function openSettingsModal() {
    const node = state.dash?.node || {};
    $("#cfg-node-id").value = node.node_id || "";
    $("#cfg-node-ip").value = node.node_ip || "";
    $("#cfg-landing").value = node.landing_note || "";
    $("#cfg-ratelimit").value = node.rate_limit_text || "";
    $("#cfg-puburl").value = "";
    $("#pwd-username").value = state.username || "admin";
    $("#pwd-old").value = "";
    $("#pwd-new").value = "";
    $("#settings-modal").classList.remove("hidden");
  }

  // ---------------- EVENTS ----------------

  function bindEvents() {
    // Login submit
    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("#login-submit");
      btn.disabled = true;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({
            username: $("#login-username").value.trim(),
            password: $("#login-password").value,
          }),
        });
        state.authenticated = true;
        state.username = res.username || "admin";
        $("#login-password").value = "";
        $("#login-error").classList.add("hidden");
        $("#login-overlay").classList.add("hidden");
        toast("登录成功", "ok");
        await loadDashboard(false);
        startPolling();
      } catch (err) {
        const el = $("#login-error");
        el.textContent = err.message;
        el.classList.remove("hidden");
      } finally {
        btn.disabled = false;
      }
    });

    $("#btn-logout").addEventListener("click", async () => {
      clearInterval(state.pollTimer);
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }).catch(() => {});
      state.authenticated = false;
      $("#login-overlay").classList.remove("hidden");
      toast("已安全退出");
    });

    $("#btn-refresh").addEventListener("click", () => loadDashboard(false).then(() => toast("数据已刷新", "ok")));
    $("#btn-open-scripts").addEventListener("click", openScriptsModal);
    $("#btn-banner-scripts").addEventListener("click", openScriptsModal);
    $("#btn-open-settings").addEventListener("click", openSettingsModal);

    // Close modals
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

    // Tooltip hover/tap for heatmap & SVG bars
    document.addEventListener("mousemove", (e) => {
      const el = e.target.closest("[data-hm-tip]");
      if (el) showTip(e, el.dataset.hmTip);
      else hideTip();
    });
    document.addEventListener("click", (e) => {
      const el = e.target.closest("[data-hm-tip]");
      if (el) showTip(e, el.dataset.hmTip);
      else hideTip();
    });

    // Friend card actions
    $("#friends-grid").addEventListener("click", async (e) => {
      const editBtn = e.target.closest("[data-edit-fr]");
      if (editBtn) {
        openFriendModal(editBtn.dataset.editFr);
        return;
      }
      const blkBtn = e.target.closest("[data-toggle-block]");
      if (blkBtn) {
        const key = blkBtn.dataset.toggleBlock;
        const nextBlock = blkBtn.dataset.next === "1";
        const fr = (state.dash?.friends || []).find((x) => x.key === key);
        if (!fr) return;
        const actionDesc = nextBlock
          ? `确定手动临时停用「${fr.display_name}」(端口 ${fr.port}) 吗？\n采集端将在 1 分钟内通过心跳自动把该端口加入 nftables 封停集合（绝不影响 443 端口）。`
          : `确定恢复放行「${fr.display_name}」(端口 ${fr.port}) 吗？\n采集端将在 1 分钟内自动从封停集合移除。`;
        if (!confirm(actionDesc)) return;
        blkBtn.disabled = true;
        try {
          await api(`/api/friends/${key}`, {
            method: "PUT",
            body: JSON.stringify({ manual_blocked: nextBlock }),
          });
          toast(nextBlock ? "已下发临时停用策略（≤1分钟生效）" : "已下发恢复放行策略（≤1分钟生效）", "ok");
          await loadDashboard(false);
        } catch (err) {
          toast(err.message, "err");
        } finally {
          blkBtn.disabled = false;
        }
      }
    });

    // Friend settings save
    $("#friend-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const key = $("#fr-key").value;
      try {
        const res = await api(`/api/friends/${key}`, {
          method: "PUT",
          body: JSON.stringify({
            display_name: $("#fr-name").value.trim(),
            quota_gb: Number($("#fr-quota").value),
            notes: $("#fr-notes").value.trim(),
            auto_quota_block: $("#fr-auto-block").checked,
          }),
        });
        $("#friend-modal").classList.add("hidden");
        toast(res.message, "ok");
        await loadDashboard(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Chart range & friend filter switches
    $("#traffic-range-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-days]");
      if (!btn) return;
      state.days = Number(btn.dataset.days);
      $$("#traffic-range-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      loadDashboard(false);
    });

    $("#traffic-filter-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-who]");
      if (!btn) return;
      state.trafficWho = btn.dataset.who;
      $$("#traffic-filter-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.dash) renderTrafficChart(state.dash);
    });

    // Scripts modal copy & rotate token
    $("#btn-copy-install").addEventListener("click", () => {
      if (state.scripts?.install_script) copyText(state.scripts.install_script, "采集端一键安装命令");
    });
    $("#btn-copy-uninstall").addEventListener("click", () => {
      if (state.scripts?.uninstall_script) copyText(state.scripts.uninstall_script, "采集端一键卸载命令");
    });
    $("#btn-rotate-token").addEventListener("click", async () => {
      if (!confirm("确定重新生成新的 X-Agent-Token 吗？生成后需要在 DMIT 采集端重新运行一次安装命令才会继续上报。")) return;
      try {
        const res = await api("/api/settings/rotate-token", { method: "POST", body: "{}" });
        state.scripts.agent_token = res.agent_token;
        state.scripts.install_script = res.install_script;
        $("#scr-agent-token").textContent = res.agent_token;
        $("#scr-install-code").textContent = res.install_script;
        toast(res.message, "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Node settings & password update
    $("#node-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        node_id: $("#cfg-node-id").value.trim(),
        node_ip: $("#cfg-node-ip").value.trim(),
        landing_note: $("#cfg-landing").value.trim(),
        rate_limit_text: $("#cfg-ratelimit").value.trim(),
      };
      const pubUrl = $("#cfg-puburl").value.trim();
      if (pubUrl) payload.public_url = pubUrl;
      try {
        const res = await api("/api/node", { method: "PUT", body: JSON.stringify(payload) });
        toast(res.message, "ok");
        await loadDashboard(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#password-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/settings/password", {
          method: "POST",
          body: JSON.stringify({
            username: $("#pwd-username").value.trim(),
            old_password: $("#pwd-old").value,
            new_password: $("#pwd-new").value,
          }),
        });
        state.username = res.username;
        $("#pwd-old").value = "";
        $("#pwd-new").value = "";
        toast(res.message, "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#btn-clear-alerts").addEventListener("click", async () => {
      if (!confirm("确定清空所有告警与管控日志吗？")) return;
      try {
        await api("/api/alerts", { method: "DELETE" });
        toast("告警日志已清空", "ok");
        await loadDashboard(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  function startPolling() {
    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(() => {
      if (state.authenticated && document.visibilityState === "visible") {
        loadDashboard(true);
      }
    }, 20000);
  }

  async function boot() {
    bindEvents();
    try {
      const me = await fetch("/api/auth/me", { credentials: "same-origin" }).then((r) => r.json());
      if (me.default_username) $("#login-username").value = me.default_username;
      if (!me.authenticated) {
        $("#login-overlay").classList.remove("hidden");
        setTimeout(() => $("#login-password").focus(), 60);
        return;
      }
      state.authenticated = true;
      state.username = me.username || "admin";
      await loadDashboard(false);
      startPolling();
    } catch {
      toast("连接后端监控服务失败", "err");
    }

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && state.authenticated) {
        loadDashboard(true);
      }
    });
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
