(() => {
  "use strict";

  const state = {
    token: localStorage.getItem("telememo_token") || "",
    authRequired: false,
    isHttps: window.location.protocol === "https:",
    theme: localStorage.getItem("telememo_theme") || "light",
    hideAmounts: localStorage.getItem("telememo_hide_amounts") === "1",
    activeTab: "memos",
    memos: [],
    memoGroups: [],
    memoGroupFilter: "all",
    memoType: "standard",
    memoDraftStages: [],
    activeStageIdx: 0,
    stageFileTargetIdx: 0,
    editingMemoGroupId: null,
    expandedStagedMemos: {},
    events: [],
    transfers: [],
    trPendingFiles: [],
    memoPendingFiles: [],
    memoExistingAtts: [],
    e2eePass:
      sessionStorage.getItem("telememo_e2ee_pass") ||
      localStorage.getItem("telememo_e2ee_pass") ||
      "",
    e2eeUnlockedText: {},
    e2eeCardPass: {},
    burnedLocal: [],
    blobCache: new Map(),
    sseAbortCtrl: null,
    sseRetryTimer: null,
    sseRetryDelay: 2000,
    lightboxItem: null,
    eventFilter: "all",
    eventCat: "all",
    eventView: localStorage.getItem("telememo_event_view") || "grouped",
    collapsedCats: JSON.parse(localStorage.getItem("telememo_collapsed_cats") || "[]"),
    savingsDash: null,
    savingsRecords: [],
    clearPasswordFlag: false,
  };

  const SAFE_IMAGE_MIMES = new Set([
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    "image/bmp",
    "image/avif",
  ]);
  const MAX_FILE_BYTES = 50 * 1024 * 1024;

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
    if (tabName === "transfer") {
      loadTransfers();
    } else if (tabName === "savings") {
      loadSavings();
    } else if (tabName === "settings") {
      loadSettings();
    }
  }

  function formatBytes(n) {
    const num = Number(n || 0);
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
    return `${(num / (1024 * 1024)).toFixed(2)} MB`;
  }

  function formatTtlLeft(sec) {
    if (sec === null || sec === undefined) return "永久保留";
    if (sec <= 60) return "即将过期";
    if (sec < 3600) return `${Math.ceil(sec / 60)} 分钟后销毁`;
    if (sec < 86400) return `${Math.ceil(sec / 3600)} 小时后销毁`;
    return `${Math.ceil(sec / 86400)} 天后销毁`;
  }

  function detectDeviceLabel() {
    const ua = navigator.userAgent || "";
    if (/iPhone|iPod/i.test(ua)) return "📱 iPhone";
    if (/iPad/i.test(ua)) return "📱 iPad";
    if (/Android/i.test(ua)) return "📱 Android";
    if (/Windows/i.test(ua)) return "💻 Windows";
    if (/Macintosh|Mac OS/i.test(ua)) return "💻 macOS";
    if (/Linux/i.test(ua)) return "💻 Linux";
    return "🌐 网页端";
  }

  function makePastedFilename(mime) {
    const extMap = {
      "image/png": "png",
      "image/jpeg": "jpg",
      "image/webp": "webp",
      "image/gif": "gif",
    };
    const ext = extMap[(mime || "").toLowerCase()] || "png";
    const d = new Date();
    const pad = (x) => String(x).padStart(2, "0");
    return `paste-${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(
      d.getMinutes()
    )}${pad(d.getSeconds())}.${ext}`;
  }

  function revokeAllBlobUrls() {
    for (const entry of state.blobCache.values()) {
      try {
        URL.revokeObjectURL(entry.url);
      } catch {}
    }
    state.blobCache.clear();
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "file.bin";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  async function copyImageBlob(blob) {
    if (!navigator.clipboard || typeof ClipboardItem === "undefined") {
      showToast("当前浏览器或 HTTP 环境限制直接复制图片，请点击「⬇️ 下载原图」保存", "info");
      return;
    }
    try {
      let pngBlob = blob;
      if (blob.type !== "image/png") {
        const imgUrl = URL.createObjectURL(blob);
        try {
          const img = await new Promise((resolve, reject) => {
            const el = new Image();
            el.onload = () => resolve(el);
            el.onerror = reject;
            el.src = imgUrl;
          });
          const canvas = document.createElement("canvas");
          canvas.width = img.naturalWidth || img.width;
          canvas.height = img.naturalHeight || img.height;
          canvas.getContext("2d").drawImage(img, 0, 0);
          pngBlob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
        } finally {
          URL.revokeObjectURL(imgUrl);
        }
      }
      await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
      showToast("已复制图片到剪贴板！", "success");
    } catch {
      showToast("当前环境限制复制图片，请点击「⬇️ 下载原图」保存", "info");
    }
  }

  async function uploadAttachment(ownerType, ownerId, file, e2eePass = "") {
    if (file.size > MAX_FILE_BYTES) {
      throw new Error(`文件「${file.name}」超过 50MB 上限`);
    }
    const rawBuf = new Uint8Array(await file.arrayBuffer());
    let bodyBytes = rawBuf;
    let isE2ee = false;
    let e2eeMeta = "";

    if (e2eePass) {
      if (!window.TeleE2EE) throw new Error("加密模块未加载，请刷新页面重试");
      const enc = window.TeleE2EE.encryptBytes(rawBuf, e2eePass);
      bodyBytes = enc.cipherBytes;
      e2eeMeta = enc.meta;
      isE2ee = true;
    }

    const mime = (file.type || "application/octet-stream").toLowerCase();
    const isImg = SAFE_IMAGE_MIMES.has(mime);
    const headers = {
      "Content-Type": "application/octet-stream",
      "X-File-Name": encodeURIComponent(file.name || "file.bin"),
      "X-File-Mime": mime,
      "X-Is-E2EE": isE2ee ? "1" : "0",
      "X-E2EE-Meta": encodeURIComponent(e2eeMeta),
      "X-Is-Image": isImg ? "1" : "0",
    };
    if (state.token) {
      headers["Authorization"] = `Bearer ${state.token}`;
    }

    const resp = await fetch(
      `/api/attachments?owner_type=${encodeURIComponent(ownerType)}&owner_id=${encodeURIComponent(ownerId)}`,
      { method: "POST", headers, body: bodyBytes }
    );
    const data = await resp.json().catch(() => ({ ok: false, error: "附件上传响应异常" }));
    if (resp.status === 401) {
      $("#login-overlay").classList.remove("hidden");
      throw new Error(data.error || "请先输入密码解锁");
    }
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `上传失败 (${resp.status})`);
    }
    return data.attachment;
  }

  async function fetchAttachmentBlob(att, passphrase = "") {
    const cacheKey = att.is_e2ee ? `${att.id}:${passphrase}` : att.id;
    if (state.blobCache.has(cacheKey)) {
      return state.blobCache.get(cacheKey);
    }

    const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
    const resp = await fetch(`/api/attachments/${encodeURIComponent(att.id)}`, { headers });
    if (resp.status === 401) {
      $("#login-overlay").classList.remove("hidden");
      throw new Error("登录状态已失效，请重新解锁");
    }
    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.error || `附件加载失败 (${resp.status})`);
    }

    let bytes = new Uint8Array(await resp.arrayBuffer());
    if (att.is_e2ee) {
      if (!passphrase) throw new Error("需要端到端解密口令");
      bytes = window.TeleE2EE.decryptBytes(bytes, att.e2ee_meta, passphrase);
    }
    const safeMime =
      att.is_image && SAFE_IMAGE_MIMES.has(String(att.mime_type || "").toLowerCase())
        ? att.mime_type
        : "application/octet-stream";
    const blob = new Blob([bytes], { type: safeMime });
    const url = URL.createObjectURL(blob);
    const entry = { url, blob, origName: att.orig_name, mimeType: safeMime };
    state.blobCache.set(cacheKey, entry);
    return entry;
  }

  function findAttachmentMetaById(attId) {
    for (const m of state.memos) {
      const hit = (m.attachments || []).find((a) => a.id === attId);
      if (hit) return { att: hit, pass: "" };
      for (const st of m.stages || []) {
        const stHit = (st.attachments || []).find((a) => a.id === attId);
        if (stHit) return { att: stHit, pass: "" };
      }
    }
    for (const t of state.transfers) {
      const hit = (t.attachments || []).find((a) => a.id === attId);
      if (hit) {
        const pass = state.e2eeCardPass[t.id] || state.e2eePass || "";
        return { att: hit, pass };
      }
    }
    for (const b of state.burnedLocal) {
      const hit = (b.transfer.attachments || []).find((a) => a.id === attId);
      if (hit) return { att: hit, pass: b.pass || "", localBlob: b.blobs?.[attId] };
    }
    return null;
  }

  async function hydrateAttachmentImages(rootEl) {
    if (!rootEl) return;
    const imgs = rootEl.querySelectorAll("img[data-att-id]");
    for (const img of imgs) {
      if (img.dataset.loaded === "1") continue;
      const attId = img.dataset.attId;
      const found = findAttachmentMetaById(attId);
      if (!found) continue;
      try {
        const entry = found.localBlob || (await fetchAttachmentBlob(found.att, found.pass));
        img.src = entry.url;
        img.dataset.loaded = "1";
        img.classList.remove("hidden");
        const ph = img.parentElement?.querySelector(".att-img-placeholder");
        if (ph) ph.remove();
      } catch {
        const ph = img.parentElement?.querySelector(".att-img-placeholder");
        if (ph) ph.textContent = found.att.is_e2ee ? "🔐 待解密" : "⚠️ 加载失败";
      }
    }
  }

  function renderAttachmentsHtml(attachments, canPreviewImages = true) {
    if (!attachments || !attachments.length) return "";
    const imgs = attachments.filter((a) => a.is_image);
    const files = attachments.filter((a) => !a.is_image);
    let html = "";

    if (imgs.length && canPreviewImages) {
      html += `<div class="att-gallery">${imgs
        .map(
          (a) => `
          <div class="att-img-tile" data-preview-att="${escapeHtml(a.id)}" title="点击放大查看：${escapeHtml(
            a.orig_name
          )} (${formatBytes(a.size_bytes)})">
            <img data-att-id="${escapeHtml(a.id)}" alt="${escapeHtml(a.orig_name)}" class="hidden" />
            <span class="att-img-placeholder">🖼️ 加载中...</span>
          </div>`
        )
        .join("")}</div>`;
    } else if (imgs.length && !canPreviewImages) {
      files.unshift(...imgs);
    }

    if (files.length) {
      html += `<div class="att-file-list">${files
        .map(
          (a) => `
          <button type="button" class="att-file-pill" data-dl-att="${escapeHtml(a.id)}" title="点击下载：${escapeHtml(
            a.orig_name
          )}">
            <span>${a.is_image ? "🖼️" : "📄"}</span>
            <span class="att-file-name">${escapeHtml(a.orig_name)}</span>
            <span class="att-file-size">${formatBytes(a.size_bytes)}</span>
            <span>⬇️</span>
          </button>`
        )
        .join("")}</div>`;
    }
    return html;
  }

  function openLightbox(entry) {
    state.lightboxItem = entry;
    $("#lightbox-title").textContent = entry.origName || "图片预览";
    $("#lightbox-img").src = entry.url;
    $("#lightbox-modal").classList.remove("hidden");
  }

  function renderPendingFiles(filesArr, containerSel, targetKey) {
    const box = $(containerSel);
    if (!box) return;
    if (!filesArr.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = filesArr
      .map((f, idx) => {
        const isImg = SAFE_IMAGE_MIMES.has((f.type || "").toLowerCase());
        return `
          <div class="pending-chip">
            <span>${isImg ? "🖼️" : "📄"}</span>
            <span class="pending-chip-name" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</span>
            <span class="pending-chip-size">${formatBytes(f.size)}</span>
            <button type="button" class="pending-chip-rm" data-rm-pending="${targetKey}" data-rm-idx="${idx}" title="移除">✕</button>
          </div>`;
      })
      .join("");
  }

  function appendFilesToQueue(fileList, targetKey) {
    const arr = targetKey === "tr" ? state.trPendingFiles : state.memoPendingFiles;
    const containerSel = targetKey === "tr" ? "#tr-pending-files" : "#memo-att-pending";
    let added = 0;
    for (const f of Array.from(fileList || [])) {
      if (f.size > MAX_FILE_BYTES) {
        showToast(`「${f.name}」超过 50MB 上限，已跳过`, "error");
        continue;
      }
      arr.push(f);
      added++;
    }
    if (added > 0) {
      renderPendingFiles(arr, containerSel, targetKey);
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
      if ($("#badge-transfers")) {
        $("#badge-transfers").textContent = res.stats.transfers_total ?? state.transfers.length;
      }
      if ($("#badge-savings")) {
        $("#badge-savings").textContent = res.stats.savings_accounts ?? 0;
      }
      if (typeof res.is_https === "boolean") {
        state.isHttps = res.is_https || window.location.protocol === "https:";
        updateTransferSecurityBanner();
      }
      renderBotStatus(res.bot_status);
      renderLogs(res.logs || []);
    } catch (e) {
      // Handled silently on background refresh
    }
  }

  // ---------------- MEMOS (STANDARD + MULTI-STAGE + CUSTOM GROUPS) ----------------

  const STAGE_STATUS_META = {
    todo: { icon: "⬜", label: "待开始", next: "doing" },
    doing: { icon: "🔄", label: "进行中", next: "done" },
    done: { icon: "✅", label: "已完成", next: "todo" },
  };

  const GROUP_ICON_CHOICES = ["📁", "🖥️", "🔐", "🚀", "📚", "💼", "🏠", "🛠️", "🎯", "💡", "✈️", "📌"];

  function getMemoGroupIcon(groupName) {
    const clean = String(groupName || "").trim().toLowerCase();
    if (!clean) return "📂";
    const found = state.memoGroups.find((g) => String(g.name || "").trim().toLowerCase() === clean);
    return found?.icon || "📁";
  }

  function syncMemoGroupSelects() {
    const groups = state.memoGroups || [];

    // 1. Memo modal group selector (with __custom__ option)
    const memoSel = $("#memo-group-select");
    if (memoSel) {
      const prevVal = memoSel.value;
      const customOpt = memoSel.querySelector('option[value="__custom__"]');
      Array.from(memoSel.querySelectorAll("option[data-memo-group-opt]")).forEach((o) => o.remove());
      groups.forEach((g) => {
        const opt = document.createElement("option");
        opt.value = g.name;
        opt.textContent = `${g.icon || "📁"} ${g.name}`;
        opt.setAttribute("data-memo-group-opt", "1");
        memoSel.insertBefore(opt, customOpt);
      });
      if (prevVal && Array.from(memoSel.options).some((o) => o.value === prevVal)) {
        memoSel.value = prevVal;
      }
    }

    // 2. Transfer-to-memo & Promote-to-memo group selectors
    ["#tr-memo-group", "#promote-group"].forEach((selStr) => {
      const sel = $(selStr);
      if (!sel) return;
      const prev = sel.value;
      sel.innerHTML =
        `<option value="">📂 未分组</option>` +
        groups
          .map((g) => `<option value="${escapeHtml(g.name)}">${escapeHtml(g.icon || "📁")} ${escapeHtml(g.name)}</option>`)
          .join("");
      if (prev && groups.some((g) => g.name === prev)) sel.value = prev;
    });
  }

  function setMemoGroupField(groupName) {
    syncMemoGroupSelects();
    const sel = $("#memo-group-select");
    const custom = $("#memo-group-custom");
    const clean = String(groupName || "").trim();
    if (!clean) {
      sel.value = "";
      custom.classList.add("hidden");
      custom.value = "";
      return;
    }
    const matchedOpt = Array.from(sel.options).find(
      (o) => o.value !== "__custom__" && o.value.toLowerCase() === clean.toLowerCase()
    );
    if (matchedOpt) {
      sel.value = matchedOpt.value;
      custom.classList.add("hidden");
      custom.value = "";
    } else {
      sel.value = "__custom__";
      custom.classList.remove("hidden");
      custom.value = clean;
    }
  }

  function getMemoGroupField() {
    const selVal = $("#memo-group-select").value;
    if (selVal === "__custom__") return $("#memo-group-custom").value.trim().slice(0, 32);
    return selVal.trim().slice(0, 32);
  }

  function renderMemoGroupBar() {
    const bar = $("#memo-group-bar");
    if (!bar) return;
    const total = state.memos.length;
    const ungroupedCnt = state.memos.filter((m) => !(m.group_name || "").trim()).length;

    const countByGroup = {};
    state.memos.forEach((m) => {
      const gn = (m.group_name || "").trim().toLowerCase();
      if (gn) countByGroup[gn] = (countByGroup[gn] || 0) + 1;
    });

    if (
      state.memoGroupFilter !== "all" &&
      state.memoGroupFilter !== "__ungrouped__" &&
      !state.memoGroups.some((g) => g.name.toLowerCase() === state.memoGroupFilter.toLowerCase())
    ) {
      state.memoGroupFilter = "all";
    }

    const chips = [
      `<button type="button" class="cat-chip ${state.memoGroupFilter === "all" ? "active" : ""}" data-memo-group="all">📚 全部 <span class="cat-cnt">${total}</span></button>`,
    ];

    state.memoGroups.forEach((g) => {
      const cnt = countByGroup[g.name.toLowerCase()] ?? 0;
      const isActive = state.memoGroupFilter.toLowerCase() === g.name.toLowerCase();
      chips.push(
        `<button type="button" class="cat-chip ${isActive ? "active" : ""}" data-memo-group="${escapeHtml(g.name)}">${escapeHtml(
          g.icon || "📁"
        )} ${escapeHtml(g.name)} <span class="cat-cnt">${cnt}</span></button>`
      );
    });

    if (ungroupedCnt > 0 || state.memoGroupFilter === "__ungrouped__") {
      chips.push(
        `<button type="button" class="cat-chip ${
          state.memoGroupFilter === "__ungrouped__" ? "active" : ""
        }" data-memo-group="__ungrouped__">📂 未分组 <span class="cat-cnt">${ungroupedCnt}</span></button>`
      );
    }

    bar.innerHTML = chips.join("");
  }

  function renderMemoGroupsManager() {
    const box = $("#memo-groups-manage-list");
    if (!box) return;
    const managed = state.memoGroups.filter((g) => g.id !== null && g.id !== undefined);
    if (!managed.length) {
      box.innerHTML = `<div class="empty-state" style="padding: 20px;">暂无自定义分组，在上方输入名称即可创建！</div>`;
      return;
    }

    box.innerHTML = managed
      .map((g) => {
        if (state.editingMemoGroupId === g.id) {
          const iconOpts = GROUP_ICON_CHOICES.map(
            (ic) => `<option value="${ic}" ${ic === (g.icon || "📁") ? "selected" : ""}>${ic}</option>`
          ).join("");
          return `
            <div class="memo-group-manage-row">
              <div class="memo-group-edit-inline">
                <select class="group-icon-select" data-edit-grp-icon="${g.id}">${iconOpts}</select>
                <input type="text" data-edit-grp-name="${g.id}" value="${escapeHtml(g.name)}" maxlength="32" />
              </div>
              <div class="btn-group" style="gap:5px;">
                <button type="button" class="btn btn-primary btn-sm" data-save-grp="${g.id}">保存</button>
                <button type="button" class="btn btn-ghost btn-sm" data-cancel-grp-edit="1">取消</button>
              </div>
            </div>`;
        }
        return `
          <div class="memo-group-manage-row">
            <div class="memo-group-manage-info">
              <span>${escapeHtml(g.icon || "📁")}</span>
              <span class="memo-group-manage-name">${escapeHtml(g.name)}</span>
              <span class="badge">${g.count || 0} 条</span>
            </div>
            <div class="btn-group" style="gap:4px;">
              <button type="button" class="btn btn-ghost btn-sm" data-start-edit-grp="${g.id}" title="重命名或改图标">✏️ 编辑</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-del-grp="${g.id}" title="删除此分组（便签移至未分组）">🗑️</button>
            </div>
          </div>`;
      })
      .join("");
  }

  function formatMemoForCopy(m) {
    if (m.memo_type !== "staged" || !(m.stages && m.stages.length)) {
      return m.content || "";
    }
    const lines = [`【${m.title}】(UID: ${m.uid})`];
    if (m.content) lines.push(m.content);
    m.stages.forEach((st, idx) => {
      const meta = STAGE_STATUS_META[st.status || "todo"] || STAGE_STATUS_META.todo;
      lines.push(`\n${meta.icon} 阶段 ${idx + 1}：${st.title || `阶段 ${idx + 1}`}`);
      if (st.content) lines.push(st.content);
      if (st.tags) lines.push(`标签：${st.tags}`);
    });
    return lines.join("\n").trim();
  }

  async function loadMemos() {
    const q = $("#memo-search").value.trim();
    const res = await api(`/api/memos?q=${encodeURIComponent(q)}`);
    state.memos = res.memos || [];
    state.memoGroups = res.groups || [];
    $("#badge-memos").textContent = state.memos.length;
    syncMemoGroupSelects();
    renderMemoGroupBar();
    renderMemos();
    if (!$("#memo-groups-modal").classList.contains("hidden")) {
      renderMemoGroupsManager();
    }
  }

  function renderMemos() {
    const container = $("#memo-list");
    const q = $("#memo-search").value.trim();
    let list = state.memos;
    if (state.memoGroupFilter === "__ungrouped__") {
      list = list.filter((m) => !(m.group_name || "").trim());
    } else if (state.memoGroupFilter !== "all") {
      const target = state.memoGroupFilter.toLowerCase();
      list = list.filter((m) => (m.group_name || "").trim().toLowerCase() === target);
    }

    $("#memo-count-label").textContent =
      q || state.memoGroupFilter !== "all"
        ? `当前显示 ${list.length} / ${state.memos.length} 条便签`
        : `共 ${state.memos.length} 条便签`;

    if (!list.length) {
      container.innerHTML = `
        <div class="empty-state" style="grid-column: 1 / -1;">
          <h3>📭 暂无符合条件的便签记录</h3>
          <p>点击右上角「➕ 新建便签」或「🗂️ 多阶段便签」开始记录，向 Telegram 机器人发送 UID 即可随时秒查！</p>
        </div>
      `;
      return;
    }

    container.innerHTML = list
      .map((m) => {
        const tags = (m.tags || "")
          .split(/[,，\s]+/)
          .map((t) => t.trim())
          .filter(Boolean);
        const atts = m.attachments || [];
        const isStaged = m.memo_type === "staged";
        const stages = m.stages || [];
        const totalAtts = atts.length + stages.reduce((acc, s) => acc + (s.attachments?.length || 0), 0);
        const doneCount = stages.filter((s) => (s.status || "todo") === "done").length;
        const grpName = (m.group_name || "").trim();

        let stagesHtml = "";
        if (isStaged && stages.length) {
          const isExpanded = Boolean(state.expandedStagedMemos[m.id]);
          const maxVisible = isExpanded ? stages.length : 4;
          const visibleStages = stages.slice(0, maxVisible);
          const hiddenCount = stages.length - visibleStages.length;

          stagesHtml = `<div class="stage-timeline">${visibleStages
            .map((st, idx) => {
              const stStatus = st.status || "todo";
              const meta = STAGE_STATUS_META[stStatus] || STAGE_STATUS_META.todo;
              const stTags = (st.tags || "")
                .split(/[,，\s]+/)
                .map((t) => t.trim())
                .filter(Boolean);
              const stAtts = st.attachments || [];
              return `
                <div class="stage-card-item status-${escapeHtml(stStatus)}">
                  <div class="stage-card-head">
                    <div class="stage-card-title-wrap">
                      <button type="button" class="stage-status-btn" data-cycle-stage="${st.id}" data-next-status="${meta.next}" title="当前：${meta.label}（点击切换状态）">${meta.icon}</button>
                      <span class="stage-num-pill">阶段 ${idx + 1}</span>
                      <span class="stage-card-title">${escapeHtml(st.title || `阶段 ${idx + 1}`)}</span>
                    </div>
                    ${
                      st.content
                        ? `<button type="button" class="stage-copy-btn" data-copy-stage="${m.id}:${st.id}" title="复制本阶段内容">📋</button>`
                        : ""
                    }
                  </div>
                  ${st.content ? `<div class="stage-card-body">${escapeHtml(st.content)}</div>` : ""}
                  ${renderAttachmentsHtml(stAtts, true)}
                  ${
                    stTags.length
                      ? `<div class="stage-card-tags">${stTags
                          .map((t) => `<span class="tag">#${escapeHtml(t)}</span>`)
                          .join("")}</div>`
                      : ""
                  }
                </div>`;
            })
            .join("")}${
            hiddenCount > 0
              ? `<button type="button" class="btn btn-ghost btn-sm stage-expand-btn" data-toggle-expand-stages="${m.id}">▼ 展开剩余 ${hiddenCount} 个阶段</button>`
              : stages.length > 4
                ? `<button type="button" class="btn btn-ghost btn-sm stage-expand-btn" data-toggle-expand-stages="${m.id}">▲ 收起部分阶段</button>`
                : ""
          }</div>`;
        }

        const canCopy = Boolean(m.content || (isStaged && stages.length));

        return `
          <article class="memo-card ${m.pinned ? "pinned" : ""} ${isStaged ? "staged-card" : ""}">
            <div>
              <div class="memo-card-top">
                <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
                  <button type="button" class="uid-badge" data-copy-uid="${escapeHtml(m.uid)}" title="点击复制 UID（发送给 Telegram 机器人即可取回此便签与附件）">
                    🔑 UID: ${escapeHtml(m.uid)}
                  </button>
                  ${
                    grpName
                      ? `<button type="button" class="memo-group-badge" data-filter-memo-group="${escapeHtml(
                          grpName
                        )}" title="点击仅看此分组">${escapeHtml(getMemoGroupIcon(grpName))} ${escapeHtml(grpName)}</button>`
                      : ""
                  }
                </div>
                <div style="display:flex; gap:5px; align-items:center; flex-wrap:wrap; justify-content:flex-end;">
                  ${
                    isStaged
                      ? `<span class="tag tag-green">🗂️ ${stages.length}阶段 · ${doneCount}/${stages.length}</span>`
                      : ""
                  }
                  ${totalAtts ? `<span class="tag">📎 ${totalAtts} 附件</span>` : ""}
                  ${m.pinned ? '<span class="tag tag-warn">📌 置顶</span>' : ""}
                </div>
              </div>
              <h3 class="memo-title">${escapeHtml(m.title)}</h3>
              ${
                m.content
                  ? `<div class="memo-body ${isStaged ? "memo-overview" : ""}" style="margin-top: 9px;">${escapeHtml(m.content)}</div>`
                  : ""
              }
              ${renderAttachmentsHtml(atts, true)}
              ${stagesHtml}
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
                ${
                  isStaged
                    ? `<button type="button" class="btn btn-outline btn-sm" data-add-stage-memo="${m.id}" title="为此便签追加一个新阶段">➕ 阶段</button>`
                    : ""
                }
                ${
                  canCopy
                    ? `<button type="button" class="btn btn-ghost btn-sm" data-copy-content="${m.id}" title="复制便签文字">📋 复制</button>`
                    : ""
                }
                <button type="button" class="btn btn-ghost btn-sm" data-push-memo="${m.id}" title="立即推送此便签、所有阶段与附件到 Telegram">✈️ 发到TG</button>
                <button type="button" class="btn btn-ghost btn-sm" data-edit-memo="${m.id}">✏️ 编辑</button>
                <button type="button" class="btn btn-danger-ghost btn-sm" data-del-memo="${m.id}">🗑️</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
    hydrateAttachmentImages(container);
  }

  function renderMemoExistingAtts() {
    const box = $("#memo-att-existing");
    if (!box) return;
    if (!state.memoExistingAtts.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = state.memoExistingAtts
      .map(
        (a) => `
        <div class="pending-chip">
          <span>${a.is_image ? "🖼️" : "📄"}</span>
          <span class="pending-chip-name" title="${escapeHtml(a.orig_name)}">${escapeHtml(a.orig_name)}</span>
          <span class="pending-chip-size">${formatBytes(a.size_bytes)}</span>
          <button type="button" class="pending-chip-rm" data-del-existing-att="${escapeHtml(a.id)}" title="永久删除此附件">✕</button>
        </div>`
      )
      .join("");
  }

  function createEmptyStageDraft(idx) {
    return {
      id: null,
      title: `阶段 ${idx + 1}`,
      content: "",
      tags: "",
      status: idx === 0 ? "doing" : "todo",
      existingAtts: [],
      pendingFiles: [],
    };
  }

  function syncStageDraftsFromDom() {
    const items = $$("#memo-stages-list .stage-editor-item");
    items.forEach((el) => {
      const idx = Number(el.dataset.stageIdx);
      const st = state.memoDraftStages[idx];
      if (!st) return;
      const tInp = el.querySelector('[data-st-field="title"]');
      const cInp = el.querySelector('[data-st-field="content"]');
      const gInp = el.querySelector('[data-st-field="tags"]');
      const sSel = el.querySelector('[data-st-field="status"]');
      if (tInp) st.title = tInp.value;
      if (cInp) st.content = cInp.value;
      if (gInp) st.tags = gInp.value;
      if (sSel) st.status = sSel.value;
    });
  }

  function renderStageEditorList() {
    const box = $("#memo-stages-list");
    if (!box) return;
    if (!state.memoDraftStages.length) {
      box.innerHTML = `<div class="empty-state" style="padding: 16px;">暂无阶段，点击右上角「➕ 添加阶段」即可自由划分多个阶段</div>`;
      return;
    }

    box.innerHTML = state.memoDraftStages
      .map((st, idx) => {
        const exChips = (st.existingAtts || [])
          .map(
            (a) => `
            <div class="pending-chip">
              <span>${a.is_image ? "🖼️" : "📄"}</span>
              <span class="pending-chip-name" title="${escapeHtml(a.orig_name)}">${escapeHtml(a.orig_name)}</span>
              <span class="pending-chip-size">${formatBytes(a.size_bytes)}</span>
              <button type="button" class="pending-chip-rm" data-del-stage-att="${escapeHtml(a.id)}" data-stage-idx="${idx}" title="永久删除此阶段附件">✕</button>
            </div>`
          )
          .join("");
        const pendChips = (st.pendingFiles || [])
          .map((f, fIdx) => {
            const isImg = SAFE_IMAGE_MIMES.has((f.type || "").toLowerCase());
            return `
              <div class="pending-chip">
                <span>${isImg ? "🖼️" : "📄"}</span>
                <span class="pending-chip-name" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</span>
                <span class="pending-chip-size">${formatBytes(f.size)}</span>
                <button type="button" class="pending-chip-rm" data-rm-stage-pending="${idx}" data-rm-idx="${fIdx}" title="移除待上传文件">✕</button>
              </div>`;
          })
          .join("");

        return `
          <div class="stage-editor-item" data-stage-idx="${idx}">
            <div class="stage-editor-head">
              <span class="stage-num-pill">阶段 ${idx + 1}</span>
              <input type="text" data-st-field="title" value="${escapeHtml(st.title || "")}" maxlength="120" placeholder="阶段标题，如: 准备材料 / 执行部署" />
              <select data-st-field="status" title="阶段状态">
                <option value="todo" ${st.status === "todo" ? "selected" : ""}>⬜ 待开始</option>
                <option value="doing" ${st.status === "doing" ? "selected" : ""}>🔄 进行中</option>
                <option value="done" ${st.status === "done" ? "selected" : ""}>✅ 已完成</option>
              </select>
              <div class="stage-editor-tools">
                <button type="button" class="mini-action-btn" data-st-move="up" data-stage-idx="${idx}" ${idx === 0 ? "disabled" : ""} title="上移阶段">⬆</button>
                <button type="button" class="mini-action-btn" data-st-move="down" data-stage-idx="${idx}" ${idx === state.memoDraftStages.length - 1 ? "disabled" : ""} title="下移阶段">⬇</button>
                <button type="button" class="btn btn-danger-ghost btn-sm" data-st-del="${idx}" title="删除此阶段">🗑️</button>
              </div>
            </div>
            <textarea data-st-field="content" rows="3" placeholder="写下本阶段的内容、备忘、命令或记录（支持 Ctrl+V 粘贴截图到此阶段）...">${escapeHtml(st.content || "")}</textarea>
            <div class="stage-editor-subrow">
              <input type="text" data-st-field="tags" value="${escapeHtml(st.tags || "")}" placeholder="本阶段标签（选填，逗号分隔）" />
            </div>
            ${exChips ? `<div class="memo-edit-atts" style="margin-bottom:0;">${exChips}</div>` : ""}
            ${pendChips ? `<div class="pending-files" style="margin-top:0;">${pendChips}</div>` : ""}
            <div class="stage-dropzone" data-stage-dropzone="${idx}" tabindex="0">
              🖼️ 点击或拖拽图片/文件添加到【阶段 ${idx + 1}】（单文件上限 50MB）
            </div>
          </div>`;
      })
      .join("");
  }

  function setMemoModalType(type) {
    state.memoType = type === "staged" ? "staged" : "standard";
    $$("#memo-type-switcher .type-seg-btn").forEach((b) =>
      b.classList.toggle("active", b.dataset.memoType === state.memoType)
    );
    const isStaged = state.memoType === "staged";
    $("#memo-stages-section").classList.toggle("hidden", !isStaged);
    const contentEl = $("#memo-content");
    const contentLabel = $("#memo-content-label");
    const attLabel = $("#memo-att-label");

    if (isStaged) {
      contentEl.rows = 2;
      contentEl.placeholder = "可选：写一段整体目标或说明（留空则直接展示下方各阶段内容）...";
      contentLabel.innerHTML = '便签总览说明 <span class="opt">(选填，具体内容写在下方各个阶段)</span>';
      attLabel.innerHTML = '主便签公共附件 <span class="opt">(选填，各阶段也有各自独立的图片与文件上传区)</span>';
      if (!state.memoDraftStages.length) {
        state.memoDraftStages = [createEmptyStageDraft(0), createEmptyStageDraft(1)];
      }
      renderStageEditorList();
    } else {
      contentEl.rows = 5;
      contentEl.placeholder = "写下容易忘的账号、地址、命令、备忘信息，或直接粘贴截图...";
      contentLabel.innerHTML =
        '便签内容 <span class="opt">(有图片/文件附件时可留空 · Ctrl+Enter 快捷保存 · 支持 Ctrl+V 粘贴截图)</span>';
      attLabel.innerHTML =
        '图片与文件附件 <span class="opt">(服务端落盘加密存储 · Telegram 发送 UID 同步下发)</span>';
    }
  }

  function appendStageFiles(stageIdx, fileList) {
    const st = state.memoDraftStages[stageIdx];
    if (!st) return;
    syncStageDraftsFromDom();
    let added = 0;
    for (const f of Array.from(fileList || [])) {
      if (f.size > MAX_FILE_BYTES) {
        showToast(`「${f.name}」超过 50MB 上限，已跳过`, "error");
        continue;
      }
      st.pendingFiles.push(f);
      added++;
    }
    if (added > 0) {
      renderStageEditorList();
    }
  }

  function closeMemoModal() {
    $("#memo-modal").classList.add("hidden");
  }

  function resetMemoForm() {
    $("#memo-edit-id").value = "";
    $("#memo-form").reset();
    state.memoPendingFiles = [];
    state.memoExistingAtts = [];
    state.memoDraftStages = [];
    state.activeStageIdx = 0;
    renderMemoExistingAtts();
    renderPendingFiles([], "#memo-att-pending", "memo");
    setMemoGroupField(
      state.memoGroupFilter !== "all" && state.memoGroupFilter !== "__ungrouped__"
        ? state.memoGroupFilter
        : ""
    );
    setMemoModalType("standard");
    $("#memo-form-title").textContent = "✍️ 新建随身便签";
    $("#memo-submit-btn").textContent = "💾 保存便签";
  }

  function openNewMemoModal(initialType = "standard") {
    resetMemoForm();
    setMemoModalType(initialType);
    if (initialType === "staged") {
      $("#memo-form-title").textContent = "🗂️ 新建多阶段便签";
    }
    $("#memo-modal").classList.remove("hidden");
    setTimeout(() => $("#memo-uid").focus(), 60);
  }

  function startEditMemo(memo, appendNewStage = false) {
    resetMemoForm();
    $("#memo-edit-id").value = memo.id;
    $("#memo-uid").value = memo.uid;
    $("#memo-title").value = memo.title;
    $("#memo-tags").value = memo.tags || "";
    $("#memo-content").value = memo.content || "";
    $("#memo-pinned").checked = Boolean(memo.pinned);
    state.memoExistingAtts = [...(memo.attachments || [])];
    renderMemoExistingAtts();
    setMemoGroupField(memo.group_name || "");

    const targetType = appendNewStage ? "staged" : memo.memo_type || "standard";
    if (targetType === "staged") {
      state.memoDraftStages = (memo.stages || []).map((st) => ({
        id: st.id,
        title: st.title || "",
        content: st.content || "",
        tags: st.tags || "",
        status: st.status || "todo",
        existingAtts: [...(st.attachments || [])],
        pendingFiles: [],
      }));
      if (appendNewStage || !state.memoDraftStages.length) {
        state.memoDraftStages.push(createEmptyStageDraft(state.memoDraftStages.length));
      }
      state.activeStageIdx = Math.max(0, state.memoDraftStages.length - 1);
    }
    setMemoModalType(targetType);

    $("#memo-form-title").textContent = `✏️ 编辑便签 [${memo.uid}]`;
    $("#memo-submit-btn").textContent = "💾 更新便签";
    $("#memo-modal").classList.remove("hidden");
    if (appendNewStage) {
      setTimeout(() => {
        const lastEl = $(`#memo-stages-list .stage-editor-item[data-stage-idx="${state.memoDraftStages.length - 1}"] [data-st-field="title"]`);
        if (lastEl) {
          lastEl.scrollIntoView({ behavior: "smooth", block: "center" });
          lastEl.focus();
          lastEl.select();
        }
      }, 80);
    } else {
      setTimeout(() => $("#memo-content").focus(), 60);
    }
  }

  // ---------------- REAL-TIME TRANSFER (PHONE <-> PC) ----------------

  function updateTransferSecurityBanner() {
    const badge = $("#tr-sec-badge");
    if (badge) {
      if (state.isHttps) {
        badge.className = "sec-pill https-ok";
        badge.textContent = "🔒 HTTPS 传输加密 · 服务端静态加密保险库";
      } else {
        badge.className = "sec-pill http-warn";
        badge.textContent = "🛡️ 服务端落盘加密 · 当前为 HTTP，传敏感信息请勾选 E2EE";
      }
    }
    const keySpan = $("#e2ee-key-state");
    if (keySpan) {
      keySpan.textContent = state.e2eePass ? "已就绪 🔐" : "未设置";
    }
  }

  function setSseStatus(statusText, dotClass) {
    const dot = $("#tr-sse-dot");
    const txt = $("#tr-sse-text");
    if (dot) dot.className = `status-dot ${dotClass || ""}`;
    if (txt) txt.textContent = statusText;
  }

  function stopTransferSSE() {
    clearTimeout(state.sseRetryTimer);
    state.sseRetryTimer = null;
    if (state.sseAbortCtrl) {
      try {
        state.sseAbortCtrl.abort();
      } catch {}
      state.sseAbortCtrl = null;
    }
  }

  function handleSseEvent(evt) {
    if (!evt || !evt.type) return;
    if (evt.type === "created" && evt.transfer) {
      const idx = state.transfers.findIndex((t) => t.id === evt.transfer.id);
      if (idx >= 0) state.transfers[idx] = evt.transfer;
      else state.transfers.unshift(evt.transfer);
      $("#badge-transfers").textContent = state.transfers.length;
      renderTransfers();
    } else if (evt.type === "updated" && evt.transfer) {
      const idx = state.transfers.findIndex((t) => t.id === evt.transfer.id);
      if (idx >= 0) state.transfers[idx] = evt.transfer;
      renderTransfers();
    } else if (evt.type === "deleted" && Array.isArray(evt.ids)) {
      const rmSet = new Set(evt.ids.map(Number));
      state.transfers = state.transfers.filter((t) => !rmSet.has(Number(t.id)));
      $("#badge-transfers").textContent = state.transfers.length;
      renderTransfers();
    } else if (evt.type === "cleared") {
      state.transfers = [];
      $("#badge-transfers").textContent = "0";
      renderTransfers();
    }
  }

  async function startTransferSSE() {
    stopTransferSSE();
    if (!$("#login-overlay").classList.contains("hidden")) return;

    const ctrl = new AbortController();
    state.sseAbortCtrl = ctrl;
    setSseStatus("正在建立实时通道...", "");

    try {
      const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
      const resp = await fetch("/api/transfer/stream", { headers, signal: ctrl.signal });
      if (resp.status === 401) {
        $("#login-overlay").classList.remove("hidden");
        setSseStatus("需要重新解锁", "offline");
        return;
      }
      if (!resp.ok || !resp.body) {
        throw new Error(`SSE HTTP ${resp.status}`);
      }

      state.sseRetryDelay = 2000;
      setSseStatus("实时同步已连接", "online");

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let nlIdx;
        while ((nlIdx = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, nlIdx).trim();
          buf = buf.slice(nlIdx + 1);
          if (line.startsWith("data:")) {
            const rawJson = line.slice(5).trim();
            if (rawJson) {
              try {
                handleSseEvent(JSON.parse(rawJson));
              } catch {}
            }
          }
        }
      }
      throw new Error("SSE stream closed");
    } catch (err) {
      if (ctrl.signal.aborted) return;
      setSseStatus("实时通道重连中...", "offline");
      const delay = state.sseRetryDelay;
      state.sseRetryDelay = Math.min(10000, state.sseRetryDelay * 1.6);
      state.sseRetryTimer = setTimeout(async () => {
        if ($("#login-overlay").classList.contains("hidden")) {
          await loadTransfers().catch(() => {});
          startTransferSSE();
        }
      }, delay);
    }
  }

  async function loadTransfers() {
    const res = await api("/api/transfers");
    state.transfers = res.transfers || [];
    if ($("#badge-transfers")) {
      $("#badge-transfers").textContent = state.transfers.length;
    }
    renderTransfers();
  }

  function tryDecryptTransferText(tr) {
    if (!tr.is_e2ee) return { ok: true, text: tr.content || "" };
    if (state.e2eeUnlockedText[tr.id] !== undefined) {
      return { ok: true, text: state.e2eeUnlockedText[tr.id] };
    }
    if (!tr.content) {
      // File-only E2EE transfer: unlocked if we have a passphrase
      const pass = state.e2eeCardPass[tr.id] || state.e2eePass;
      return pass ? { ok: true, text: "" } : { ok: false, text: "" };
    }
    const pass = state.e2eeCardPass[tr.id] || state.e2eePass;
    if (!pass || !window.TeleE2EE) return { ok: false, text: "" };
    try {
      const plain = window.TeleE2EE.decryptText(tr.content, tr.e2ee_meta, pass);
      state.e2eeUnlockedText[tr.id] = plain;
      state.e2eeCardPass[tr.id] = pass;
      return { ok: true, text: plain };
    } catch {
      return { ok: false, text: "" };
    }
  }

  function renderTransfers() {
    const container = $("#transfer-list");
    if (!container) return;

    const burnedCardsHtml = state.burnedLocal
      .map(
        (b, idx) => `
        <article class="tr-card is-burn">
          <div class="tr-burned-banner">
            <span>🔥 阅后即焚：已从服务器与加密磁盘永久销毁（仅当前屏幕临时保留）</span>
            <button type="button" class="btn btn-ghost btn-sm" data-dismiss-burned="${idx}">✕ 立即清除</button>
          </div>
          <div class="tr-card-head">
            <div class="tr-meta-left">
              <span class="tag">${escapeHtml(b.transfer.sender_device || "🌐 网页端")}</span>
              <span>${escapeHtml(b.transfer.created_at)}</span>
              ${b.transfer.is_e2ee ? '<span class="tag tag-green">🔐 端到端已解密</span>' : ""}
            </div>
            <div class="card-actions">
              ${b.plainText ? `<button type="button" class="btn btn-primary btn-sm" data-copy-burned="${idx}">📋 一键复制</button>` : ""}
            </div>
          </div>
          ${b.plainText ? `<div class="tr-text-box">${escapeHtml(b.plainText)}</div>` : ""}
          ${renderAttachmentsHtml(b.transfer.attachments || [], true)}
        </article>`
      )
      .join("");

    if (!state.transfers.length && !state.burnedLocal.length) {
      container.innerHTML = `
        <div class="empty-state">
          <h3>⚡ 实时互传通道已就绪</h3>
          <p>在手机或电脑任意一端发送文字、截图或文件，另一端打开本页即可毫秒级同步出现，支持一键复制、阅后即焚与端到端加密。</p>
        </div>
      `;
      return;
    }

    const activeHtml = state.transfers
      .map((tr) => {
        const atts = tr.attachments || [];
        const dec = tryDecryptTransferText(tr);

        // Burn-After-Read masked card
        if (tr.burn_after_read) {
          return `
            <article class="tr-card is-burn ${tr.is_e2ee ? "is-e2ee" : ""}">
              <div class="tr-card-head">
                <div class="tr-meta-left">
                  <span class="tag">${escapeHtml(tr.sender_device || "🌐 网页端")}</span>
                  <span>${escapeHtml(tr.created_at)}</span>
                  <span class="tag tag-warn">🔥 阅后即焚</span>
                  ${tr.is_e2ee ? '<span class="tag tag-green">🔐 端到端密文</span>' : ""}
                  ${atts.length ? `<span class="tag">📎 ${atts.length} 附件</span>` : ""}
                  <span class="tag">${formatTtlLeft(tr.ttl_left_sec)}</span>
                </div>
                <div class="card-actions">
                  <button type="button" class="btn btn-danger-ghost btn-sm" data-del-tr="${tr.id}" title="直接销毁">🗑️</button>
                </div>
              </div>
              <div class="tr-locked-box">
                <span class="muted" style="font-size:0.86rem;">🔥 私密阅后即焚内容（解锁查看或复制后，服务器立即永久销毁）</span>
                <div class="btn-group">
                  <button type="button" class="btn btn-primary btn-sm" data-reveal-burn="${tr.id}">🔥 解锁查看并销毁原件</button>
                </div>
              </div>
            </article>
          `;
        }

        // E2EE locked card (passphrase missing or mismatch)
        if (tr.is_e2ee && !dec.ok) {
          return `
            <article class="tr-card is-e2ee">
              <div class="tr-card-head">
                <div class="tr-meta-left">
                  <span class="tag">${escapeHtml(tr.sender_device || "🌐 网页端")}</span>
                  <span>${escapeHtml(tr.created_at)}</span>
                  <span class="tag tag-green">🔐 端到端密文</span>
                  ${atts.length ? `<span class="tag">📎 ${atts.length} 加密附件</span>` : ""}
                  <span class="tag">${formatTtlLeft(tr.ttl_left_sec)}</span>
                </div>
                <div class="card-actions">
                  <button type="button" class="btn btn-danger-ghost btn-sm" data-del-tr="${tr.id}" title="销毁">🗑️</button>
                </div>
              </div>
              <div class="tr-locked-box">
                <span class="muted" style="font-size:0.85rem;">🔐 此内容已在发送端加密，服务器无法读取。输入口令在本地解密：</span>
                <div class="tr-unlock-inline">
                  <input type="password" placeholder="输入端到端解密口令..." data-e2ee-input="${tr.id}" />
                  <button type="button" class="btn btn-primary btn-sm" data-e2ee-unlock="${tr.id}">🔓 本地解密</button>
                </div>
              </div>
            </article>
          `;
        }

        const plainText = dec.text;
        return `
          <article class="tr-card ${tr.is_e2ee ? "is-e2ee" : ""}">
            <div class="tr-card-head">
              <div class="tr-meta-left">
                <span class="tag">${escapeHtml(tr.sender_device || "🌐 网页端")}</span>
                <span>${escapeHtml(tr.created_at)}</span>
                ${tr.is_e2ee ? '<span class="tag tag-green">🔐 端到端已解密</span>' : ""}
                <span class="tag">${formatTtlLeft(tr.ttl_left_sec)}</span>
                ${
                  tr.saved_memo_uid
                    ? `<span class="tag tag-green">📌 已存便签 [${escapeHtml(tr.saved_memo_uid)}]</span>`
                    : ""
                }
              </div>
              <div class="card-actions">
                ${
                  plainText
                    ? `<button type="button" class="btn btn-primary btn-sm" data-copy-tr="${tr.id}">📋 一键复制</button>`
                    : ""
                }
                ${
                  !tr.saved_memo_uid
                    ? `<button type="button" class="btn btn-outline btn-sm" data-promote-tr="${tr.id}" title="将此条文字与所有图片/文件存入 TeleMemo 随身便签">📌 存入便签</button>`
                    : ""
                }
                <button type="button" class="btn btn-danger-ghost btn-sm" data-del-tr="${tr.id}" title="立即销毁">🗑️</button>
              </div>
            </div>
            ${plainText ? `<div class="tr-text-box">${escapeHtml(plainText)}</div>` : ""}
            ${renderAttachmentsHtml(atts, true)}
          </article>
        `;
      })
      .join("");

    container.innerHTML = burnedCardsHtml + activeHtml;
    hydrateAttachmentImages(container);
  }

  function syncTransferOptionsUI() {
    const isE2ee = $("#tr-e2ee").checked;
    const saveMemoChk = $("#tr-save-memo");
    const saveMemoLbl = $("#tr-save-memo-label");
    if (isE2ee) {
      saveMemoChk.checked = false;
      saveMemoChk.disabled = true;
      saveMemoLbl.classList.add("disabled-chip");
    } else {
      saveMemoChk.disabled = false;
      saveMemoLbl.classList.remove("disabled-chip");
    }
    $("#tr-e2ee-note").classList.toggle("hidden", !isE2ee);
    $("#tr-memo-opts").classList.toggle("hidden", !saveMemoChk.checked || isE2ee);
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

    // Lock session button
    $("#btn-lock-session").addEventListener("click", () => {
      stopTransferSSE();
      revokeAllBlobUrls();
      state.token = "";
      state.e2eePass = "";
      state.e2eeUnlockedText = {};
      state.e2eeCardPass = {};
      state.burnedLocal = [];
      localStorage.removeItem("telememo_token");
      sessionStorage.removeItem("telememo_e2ee_pass");
      $("#login-password").value = "";
      $("#login-overlay").classList.remove("hidden");
      showToast("已安全锁定当前会话");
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
        state.authRequired = Boolean(state.token);
        $("#btn-lock-session").classList.toggle("hidden", !state.authRequired);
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

    $("#btn-new-memo").addEventListener("click", () => openNewMemoModal("standard"));
    $("#btn-new-staged-memo").addEventListener("click", () => openNewMemoModal("staged"));

    // Memo group filter bar & manager modal
    $("#memo-group-bar").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-memo-group]");
      if (!chip) return;
      state.memoGroupFilter = chip.dataset.memoGroup;
      renderMemoGroupBar();
      renderMemos();
    });

    $("#btn-manage-memo-groups").addEventListener("click", () => {
      state.editingMemoGroupId = null;
      $("#new-memo-group-name").value = "";
      renderMemoGroupsManager();
      $("#memo-groups-modal").classList.remove("hidden");
      setTimeout(() => $("#new-memo-group-name").focus(), 60);
    });

    $("#memo-group-create-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = $("#new-memo-group-name").value.trim();
      const icon = $("#new-memo-group-icon").value || "📁";
      if (!name) return;
      try {
        await api("/api/memo-groups", { method: "POST", body: JSON.stringify({ name, icon }) });
        $("#new-memo-group-name").value = "";
        showToast(`分组「${name}」已创建`, "success");
        await loadMemos();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("#memo-groups-manage-list").addEventListener("click", async (e) => {
      const startBtn = e.target.closest("[data-start-edit-grp]");
      if (startBtn) {
        state.editingMemoGroupId = Number(startBtn.dataset.startEditGrp);
        renderMemoGroupsManager();
        return;
      }
      if (e.target.closest("[data-cancel-grp-edit]")) {
        state.editingMemoGroupId = null;
        renderMemoGroupsManager();
        return;
      }
      const saveBtn = e.target.closest("[data-save-grp]");
      if (saveBtn) {
        const gid = Number(saveBtn.dataset.saveGrp);
        const nameInp = $(`[data-edit-grp-name="${gid}"]`);
        const iconSel = $(`[data-edit-grp-icon="${gid}"]`);
        const newName = (nameInp?.value || "").trim();
        const newIcon = iconSel?.value || "📁";
        if (!newName) {
          showToast("分组名称不能为空", "error");
          return;
        }
        try {
          await api(`/api/memo-groups/${gid}`, {
            method: "PUT",
            body: JSON.stringify({ name: newName, icon: newIcon }),
          });
          state.editingMemoGroupId = null;
          showToast(`分组已更新为「${newName}」`, "success");
          await loadMemos();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      const delBtn = e.target.closest("[data-del-grp]");
      if (delBtn) {
        const gid = Number(delBtn.dataset.delGrp);
        const g = state.memoGroups.find((x) => x.id === gid);
        if (!g || !confirm(`确定删除分组「${g.name}」吗？（该分组下已有便签会自动保留并移至「未分组」）`)) return;
        try {
          await api(`/api/memo-groups/${gid}`, { method: "DELETE" });
          showToast(`分组「${g.name}」已删除`);
          await loadMemos();
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Memo modal type switcher, custom group toggle & stage editor controls
    $("#memo-type-switcher").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-memo-type]");
      if (!btn) return;
      if (state.memoType === "staged") syncStageDraftsFromDom();
      setMemoModalType(btn.dataset.memoType);
    });

    $("#memo-group-select").addEventListener("change", () => {
      const isCustom = $("#memo-group-select").value === "__custom__";
      $("#memo-group-custom").classList.toggle("hidden", !isCustom);
      if (isCustom) $("#memo-group-custom").focus();
    });

    $("#btn-add-stage").addEventListener("click", () => {
      syncStageDraftsFromDom();
      state.memoDraftStages.push(createEmptyStageDraft(state.memoDraftStages.length));
      state.activeStageIdx = state.memoDraftStages.length - 1;
      renderStageEditorList();
      const lastTitle = $(
        `#memo-stages-list .stage-editor-item[data-stage-idx="${state.activeStageIdx}"] [data-st-field="title"]`
      );
      if (lastTitle) {
        lastTitle.focus();
        lastTitle.select();
      }
    });

    $("#memo-stage-file-input").addEventListener("change", () => {
      const inp = $("#memo-stage-file-input");
      appendStageFiles(state.stageFileTargetIdx, inp.files);
      inp.value = "";
    });

    $("#memo-stages-list").addEventListener("focusin", (e) => {
      const item = e.target.closest(".stage-editor-item");
      if (item) state.activeStageIdx = Number(item.dataset.stageIdx);
    });

    $("#memo-stages-list").addEventListener("dragover", (e) => {
      const dz = e.target.closest("[data-stage-dropzone]");
      if (!dz) return;
      e.preventDefault();
      dz.classList.add("dragover");
    });

    $("#memo-stages-list").addEventListener("dragleave", (e) => {
      const dz = e.target.closest("[data-stage-dropzone]");
      if (dz) dz.classList.remove("dragover");
    });

    $("#memo-stages-list").addEventListener("drop", (e) => {
      const dz = e.target.closest("[data-stage-dropzone]");
      if (!dz) return;
      e.preventDefault();
      dz.classList.remove("dragover");
      const sIdx = Number(dz.dataset.stageDropzone);
      if (e.dataTransfer?.files?.length) {
        appendStageFiles(sIdx, e.dataTransfer.files);
      }
    });

    $("#memo-stages-list").addEventListener("click", async (e) => {
      const dz = e.target.closest("[data-stage-dropzone]");
      if (dz) {
        state.stageFileTargetIdx = Number(dz.dataset.stageDropzone);
        state.activeStageIdx = state.stageFileTargetIdx;
        $("#memo-stage-file-input").click();
        return;
      }

      const moveBtn = e.target.closest("[data-st-move]");
      if (moveBtn) {
        syncStageDraftsFromDom();
        const idx = Number(moveBtn.dataset.stageIdx);
        const dir = moveBtn.dataset.stMove;
        const target = dir === "up" ? idx - 1 : idx + 1;
        if (target >= 0 && target < state.memoDraftStages.length) {
          const tmp = state.memoDraftStages[idx];
          state.memoDraftStages[idx] = state.memoDraftStages[target];
          state.memoDraftStages[target] = tmp;
          state.activeStageIdx = target;
          renderStageEditorList();
        }
        return;
      }

      const delStageBtn = e.target.closest("[data-st-del]");
      if (delStageBtn) {
        syncStageDraftsFromDom();
        const idx = Number(delStageBtn.dataset.stDel);
        if (state.memoDraftStages.length <= 1) {
          showToast("多阶段便签至少需保留 1 个阶段", "info");
          return;
        }
        state.memoDraftStages.splice(idx, 1);
        state.activeStageIdx = Math.max(0, Math.min(state.activeStageIdx, state.memoDraftStages.length - 1));
        renderStageEditorList();
        return;
      }

      const rmPend = e.target.closest("[data-rm-stage-pending]");
      if (rmPend) {
        syncStageDraftsFromDom();
        const sIdx = Number(rmPend.dataset.rmStagePending);
        const fIdx = Number(rmPend.dataset.rmIdx);
        if (state.memoDraftStages[sIdx]) {
          state.memoDraftStages[sIdx].pendingFiles.splice(fIdx, 1);
          renderStageEditorList();
        }
        return;
      }

      const delAtt = e.target.closest("[data-del-stage-att]");
      if (delAtt) {
        const attId = delAtt.dataset.delStageAtt;
        const sIdx = Number(delAtt.dataset.stageIdx);
        if (!confirm("确定从加密保险库永久删除这个阶段附件吗？")) return;
        try {
          syncStageDraftsFromDom();
          await api(`/api/attachments/${encodeURIComponent(attId)}`, { method: "DELETE" });
          if (state.memoDraftStages[sIdx]) {
            state.memoDraftStages[sIdx].existingAtts = state.memoDraftStages[sIdx].existingAtts.filter(
              (a) => a.id !== attId
            );
          }
          renderStageEditorList();
          await loadMemos();
          showToast("阶段附件已安全销毁");
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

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

    // Save / Update Memo (standard or multi-stage, with custom group & encrypted attachments)
    $("#memo-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const editId = $("#memo-edit-id").value;
      const submitBtn = $("#memo-submit-btn");
      const hasAtts = state.memoPendingFiles.length > 0 || state.memoExistingAtts.length > 0;
      const isStaged = state.memoType === "staged";
      const groupName = getMemoGroupField();

      const payload = {
        uid: $("#memo-uid").value.trim(),
        title: $("#memo-title").value.trim(),
        tags: $("#memo-tags").value.trim(),
        content: $("#memo-content").value.trim(),
        pinned: $("#memo-pinned").checked,
        memo_type: state.memoType,
        group_name: groupName,
        has_attachments: hasAtts,
      };

      let keptDraftStages = [];
      if (isStaged) {
        syncStageDraftsFromDom();
        keptDraftStages = state.memoDraftStages.filter(
          (st) =>
            (st.title || "").trim() ||
            (st.content || "").trim() ||
            (st.tags || "").trim() ||
            (st.existingAtts && st.existingAtts.length > 0) ||
            (st.pendingFiles && st.pendingFiles.length > 0)
        );
        if (!keptDraftStages.length) {
          showToast("请至少填写 1 个阶段的标题、内容或附件", "error");
          return;
        }
        payload.stages = keptDraftStages.map((st, idx) => ({
          id: st.id || undefined,
          title: (st.title || "").trim() || `阶段 ${idx + 1}`,
          content: (st.content || "").trim(),
          tags: (st.tags || "").trim(),
          status: st.status || "todo",
          has_attachments: (st.existingAtts?.length || 0) + (st.pendingFiles?.length || 0) > 0,
        }));
      } else if (!payload.content && !hasAtts) {
        showToast("便签内容和图片/文件附件不能同时为空", "error");
        return;
      }

      const oldLabel = submitBtn.textContent;
      submitBtn.disabled = true;
      try {
        let memoObj;
        if (editId) {
          const res = await api(`/api/memos/${editId}`, { method: "PUT", body: JSON.stringify(payload) });
          memoObj = res.memo;
        } else {
          const res = await api("/api/memos", { method: "POST", body: JSON.stringify(payload) });
          memoObj = res.memo;
        }

        if (state.memoPendingFiles.length > 0) {
          for (let i = 0; i < state.memoPendingFiles.length; i++) {
            submitBtn.textContent = `加密上传主附件 (${i + 1}/${state.memoPendingFiles.length})...`;
            await uploadAttachment("memo", memoObj.id, state.memoPendingFiles[i]);
          }
        }

        if (isStaged && keptDraftStages.length && memoObj.stages) {
          for (let sIdx = 0; sIdx < keptDraftStages.length; sIdx++) {
            const files = keptDraftStages[sIdx].pendingFiles || [];
            const savedStage = memoObj.stages[sIdx];
            if (!files.length || !savedStage) continue;
            for (let fIdx = 0; fIdx < files.length; fIdx++) {
              submitBtn.textContent = `上传阶段 ${sIdx + 1} 附件 (${fIdx + 1}/${files.length})...`;
              await uploadAttachment("memo_stage", savedStage.id, files[fIdx]);
            }
          }
        }

        showToast(
          editId
            ? `便签 [${payload.uid}] 已更新`
            : `便签 [${payload.uid}] 已保存！向机器人发送 ${payload.uid} 即可取回文字与附件`,
          "success"
        );
        resetMemoForm();
        closeMemoModal();
        await loadMemos();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = oldLabel;
      }
    });

    // Memo modal attachment dropzone & delete existing attachment
    const bindDropzone = (zoneSel, inputSel, targetKey) => {
      const zone = $(zoneSel);
      const inp = $(inputSel);
      if (!zone || !inp) return;
      zone.addEventListener("click", (e) => {
        if (e.target.closest(".pending-chip-rm")) return;
        inp.click();
      });
      inp.addEventListener("change", () => {
        appendFilesToQueue(inp.files, targetKey);
        inp.value = "";
      });
      zone.addEventListener("dragover", (e) => {
        e.preventDefault();
        zone.classList.add("dragover");
      });
      zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
      zone.addEventListener("drop", (e) => {
        e.preventDefault();
        zone.classList.remove("dragover");
        if (e.dataTransfer?.files?.length) {
          appendFilesToQueue(e.dataTransfer.files, targetKey);
        }
      });
    };
    bindDropzone("#tr-dropzone", "#tr-file-input", "tr");
    bindDropzone("#memo-att-dropzone", "#memo-att-input", "memo");

    // Global paste handler for Ctrl+V screenshots in Transfer tab & Memo modal
    document.addEventListener("paste", (e) => {
      const items = e.clipboardData?.items;
      if (!items || !items.length) return;
      const pastedFiles = [];
      for (const item of items) {
        if (item.kind === "file") {
          const f = item.getAsFile();
          if (f) {
            const named =
              f.name && f.name !== "image.png"
                ? f
                : new File([f], makePastedFilename(f.type), { type: f.type || "image/png" });
            pastedFiles.push(named);
          }
        }
      }
      if (!pastedFiles.length) return;

      const memoOpen = !$("#memo-modal").classList.contains("hidden");
      if (memoOpen) {
        if (state.memoType === "staged" && state.memoDraftStages.length > 0) {
          const targetIdx = Math.max(0, Math.min(state.activeStageIdx, state.memoDraftStages.length - 1));
          appendStageFiles(targetIdx, pastedFiles);
          showToast(`📸 已将 ${pastedFiles.length} 个剪贴板文件加入【阶段 ${targetIdx + 1}】附件`, "success");
        } else {
          appendFilesToQueue(pastedFiles, "memo");
          showToast(`📸 已将 ${pastedFiles.length} 个剪贴板文件加入便签附件`, "success");
        }
      } else if (state.activeTab === "transfer" && $("#login-overlay").classList.contains("hidden")) {
        appendFilesToQueue(pastedFiles, "tr");
        showToast(`📸 已将 ${pastedFiles.length} 个剪贴板文件加入互传队列`, "success");
      }
    });

    // Remove pending file chip or existing memo attachment
    document.addEventListener("click", async (e) => {
      const rmPending = e.target.closest("[data-rm-pending]");
      if (rmPending) {
        const key = rmPending.dataset.rmPending;
        const idx = Number(rmPending.dataset.rmIdx);
        if (key === "tr") {
          state.trPendingFiles.splice(idx, 1);
          renderPendingFiles(state.trPendingFiles, "#tr-pending-files", "tr");
        } else {
          state.memoPendingFiles.splice(idx, 1);
          renderPendingFiles(state.memoPendingFiles, "#memo-att-pending", "memo");
        }
        return;
      }

      const rmExAtt = e.target.closest("[data-del-existing-att]");
      if (rmExAtt) {
        const attId = rmExAtt.dataset.delExistingAtt;
        if (!confirm("确定从加密保险库永久删除这个附件吗？")) return;
        try {
          await api(`/api/attachments/${encodeURIComponent(attId)}`, { method: "DELETE" });
          state.memoExistingAtts = state.memoExistingAtts.filter((a) => a.id !== attId);
          renderMemoExistingAtts();
          await loadMemos();
          showToast("附件已安全销毁");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }

      // Preview image attachment in lightbox
      const prevTile = e.target.closest("[data-preview-att]");
      if (prevTile) {
        const attId = prevTile.dataset.previewAtt;
        const found = findAttachmentMetaById(attId);
        if (!found) return;
        try {
          const entry = found.localBlob || (await fetchAttachmentBlob(found.att, found.pass));
          openLightbox(entry);
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }

      // Download non-image (or encrypted) attachment via Authorization header
      const dlBtn = e.target.closest("[data-dl-att]");
      if (dlBtn) {
        const attId = dlBtn.dataset.dlAtt;
        const found = findAttachmentMetaById(attId);
        if (!found) return;
        try {
          showToast("正在从加密保险库解密下载...");
          const entry = found.localBlob || (await fetchAttachmentBlob(found.att, found.pass));
          triggerBlobDownload(entry.blob, entry.origName);
          showToast(`已下载：${entry.origName}`, "success");
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Lightbox buttons
    $("#lightbox-dl-btn").addEventListener("click", () => {
      if (state.lightboxItem) {
        triggerBlobDownload(state.lightboxItem.blob, state.lightboxItem.origName);
      }
    });
    $("#lightbox-copy-btn").addEventListener("click", () => {
      if (state.lightboxItem) {
        copyImageBlob(state.lightboxItem.blob);
      }
    });

    // ---------------- REAL-TIME TRANSFER HANDLERS ----------------

    $("#tr-e2ee").addEventListener("change", () => {
      if ($("#tr-e2ee").checked && !state.e2eePass) {
        $("#e2ee-pass-input").value = "";
        $("#e2ee-remember-local").checked = Boolean(localStorage.getItem("telememo_e2ee_pass"));
        $("#e2ee-modal").classList.remove("hidden");
      }
      syncTransferOptionsUI();
    });
    $("#tr-save-memo").addEventListener("change", syncTransferOptionsUI);

    $("#btn-e2ee-key").addEventListener("click", () => {
      $("#e2ee-pass-input").value = state.e2eePass || "";
      $("#e2ee-remember-local").checked = Boolean(localStorage.getItem("telememo_e2ee_pass"));
      $("#e2ee-modal").classList.remove("hidden");
      setTimeout(() => $("#e2ee-pass-input").focus(), 60);
    });

    $("#e2ee-key-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const pass = $("#e2ee-pass-input").value;
      if (!pass) {
        showToast("请输入端到端通信口令", "error");
        return;
      }
      state.e2eePass = pass;
      sessionStorage.setItem("telememo_e2ee_pass", pass);
      if ($("#e2ee-remember-local").checked) {
        localStorage.setItem("telememo_e2ee_pass", pass);
      } else {
        localStorage.removeItem("telememo_e2ee_pass");
      }
      state.e2eeUnlockedText = {};
      updateTransferSecurityBanner();
      $("#e2ee-modal").classList.add("hidden");
      renderTransfers();
      showToast("🔐 端到端加密口令已保存在本机浏览器", "success");
    });

    $("#btn-e2ee-clear").addEventListener("click", () => {
      state.e2eePass = "";
      state.e2eeUnlockedText = {};
      state.e2eeCardPass = {};
      sessionStorage.removeItem("telememo_e2ee_pass");
      localStorage.removeItem("telememo_e2ee_pass");
      $("#tr-e2ee").checked = false;
      syncTransferOptionsUI();
      updateTransferSecurityBanner();
      $("#e2ee-modal").classList.add("hidden");
      renderTransfers();
      showToast("已清除本地端到端口令");
    });

    $("#tr-content").addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        $("#transfer-form").requestSubmit();
      }
    });

    $("#transfer-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const rawText = $("#tr-content").value.trim();
      const files = [...state.trPendingFiles];
      if (!rawText && !files.length) {
        showToast("请输入传输文字或选择要发送的图片/文件", "error");
        return;
      }

      const isE2ee = $("#tr-e2ee").checked;
      if (isE2ee && !state.e2eePass) {
        $("#e2ee-modal").classList.remove("hidden");
        showToast("请先设置端到端加密口令", "info");
        return;
      }

      const saveToMemo = !isE2ee && $("#tr-save-memo").checked;
      const memoOpts = {
        uid: $("#tr-memo-uid").value.trim(),
        group_name: $("#tr-memo-group")?.value || "",
        title: $("#tr-memo-title").value.trim(),
        tags: $("#tr-memo-tags").value.trim() || "极速互传",
      };
      const ttlMinutes = Number($("#tr-ttl").value || 1440);
      const burnAfterRead = $("#tr-burn").checked;

      const sendBtn = $("#btn-tr-send");
      const oldTxt = sendBtn.textContent;
      sendBtn.disabled = true;

      try {
        let sendContent = rawText;
        let e2eeMeta = "";
        if (isE2ee && rawText) {
          sendBtn.textContent = "🔐 本地加密中...";
          const enc = window.TeleE2EE.encryptText(rawText, state.e2eePass);
          sendContent = enc.cipherB64;
          e2eeMeta = enc.meta;
        }

        const createPayload = {
          content: sendContent,
          sender_device: detectDeviceLabel(),
          is_e2ee: isE2ee,
          e2ee_meta: e2eeMeta,
          burn_after_read: burnAfterRead,
          ttl_minutes: ttlMinutes,
          has_attachments: files.length > 0,
          defer_publish: files.length > 0,
          save_to_memo: files.length === 0 ? saveToMemo : false,
          memo_opts: memoOpts,
        };

        sendBtn.textContent = files.length ? "创建传输..." : "⚡ 发送中...";
        let res = await api("/api/transfers", { method: "POST", body: JSON.stringify(createPayload) });
        const trId = res.transfer.id;

        if (files.length > 0) {
          try {
            for (let i = 0; i < files.length; i++) {
              sendBtn.textContent = isE2ee
                ? `🔐 加密上传 (${i + 1}/${files.length})...`
                : `⬆️ 上传附件 (${i + 1}/${files.length})...`;
              await uploadAttachment("transfer", trId, files[i], isE2ee ? state.e2eePass : "");
            }
            sendBtn.textContent = "📡 推送同步...";
            res = await api(`/api/transfers/${trId}/finalize`, {
              method: "POST",
              body: JSON.stringify({ save_to_memo: saveToMemo, memo_opts: memoOpts }),
            });
          } catch (uploadErr) {
            await api(`/api/transfers/${trId}`, { method: "DELETE" }).catch(() => {});
            throw uploadErr;
          }
        }

        if (res.transfer) {
          handleSseEvent({ type: "created", transfer: res.transfer });
        }

        $("#tr-content").value = "";
        state.trPendingFiles = [];
        renderPendingFiles([], "#tr-pending-files", "tr");
        $("#tr-memo-uid").value = "";
        $("#tr-memo-title").value = "";

        if (res.memo) {
          await loadMemos();
          showToast(`⚡ 已实时发送，并存入便签 [${res.memo.uid}]！`, "success");
        } else {
          showToast(isE2ee ? "🔐 端到端加密内容已实时推送！" : "⚡ 已实时发送到所有设备！", "success");
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        sendBtn.disabled = false;
        sendBtn.textContent = oldTxt;
      }
    });

    $("#btn-tr-refresh").addEventListener("click", async () => {
      await loadTransfers();
      if (!state.sseAbortCtrl) startTransferSSE();
      showToast("已同步最新互传记录");
    });

    $("#btn-tr-clear-all").addEventListener("click", async () => {
      if (!state.transfers.length && !state.burnedLocal.length) return;
      if (!confirm("确定清空并从加密保险库永久销毁全部互传暂存记录吗？（已存入随身便签的内容不受影响）")) return;
      try {
        await api("/api/transfers", { method: "DELETE" });
        state.transfers = [];
        state.burnedLocal = [];
        $("#badge-transfers").textContent = "0";
        renderTransfers();
        showToast("全部互传暂存已安全清空", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Transfer cards click delegation
    $("#transfer-list").addEventListener("click", async (e) => {
      const dismissBurn = e.target.closest("[data-dismiss-burned]");
      if (dismissBurn) {
        state.burnedLocal.splice(Number(dismissBurn.dataset.dismissBurned), 1);
        renderTransfers();
        return;
      }

      const copyBurn = e.target.closest("[data-copy-burned]");
      if (copyBurn) {
        const b = state.burnedLocal[Number(copyBurn.dataset.copyBurned)];
        if (b?.plainText) copyText(b.plainText, "内容");
        return;
      }

      const revealBurn = e.target.closest("[data-reveal-burn]");
      if (revealBurn) {
        const tid = Number(revealBurn.dataset.revealBurn);
        const tr = state.transfers.find((x) => x.id === tid);
        if (!tr) return;

        let pass = state.e2eeCardPass[tid] || state.e2eePass || "";
        if (tr.is_e2ee && !pass) {
          pass = prompt("此阅后即焚记录已启用端到端加密，请输入解密口令：") || "";
          if (!pass) return;
        }

        revealBurn.disabled = true;
        try {
          let plainText = tr.content || "";
          if (tr.is_e2ee && tr.content) {
            plainText = window.TeleE2EE.decryptText(tr.content, tr.e2ee_meta, pass);
          }
          // Pre-download all attachments into browser memory BEFORE burning on server
          const blobs = {};
          for (const att of tr.attachments || []) {
            blobs[att.id] = await fetchAttachmentBlob(att, pass);
          }
          await api(`/api/transfers/${tid}/burn`, { method: "POST" });
          state.transfers = state.transfers.filter((x) => x.id !== tid);
          state.burnedLocal.unshift({ transfer: tr, plainText, pass, blobs });
          $("#badge-transfers").textContent = state.transfers.length;
          renderTransfers();
          showToast("🔥 已解锁查看，服务器原件已永久销毁！", "success");
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          revealBurn.disabled = false;
        }
        return;
      }

      const unlockBtn = e.target.closest("[data-e2ee-unlock]");
      if (unlockBtn) {
        const tid = Number(unlockBtn.dataset.e2eeUnlock);
        const tr = state.transfers.find((x) => x.id === tid);
        const inp = $(`[data-e2ee-input="${tid}"]`);
        const pass = inp ? inp.value : "";
        if (!tr || !pass) {
          showToast("请输入解密口令", "error");
          return;
        }
        try {
          if (tr.content) {
            const plain = window.TeleE2EE.decryptText(tr.content, tr.e2ee_meta, pass);
            state.e2eeUnlockedText[tid] = plain;
          } else if (tr.attachments && tr.attachments.length) {
            // Verify passphrase against first attachment
            await fetchAttachmentBlob(tr.attachments[0], pass);
          }
          state.e2eeCardPass[tid] = pass;
          if (!state.e2eePass) {
            state.e2eePass = pass;
            sessionStorage.setItem("telememo_e2ee_pass", pass);
            updateTransferSecurityBanner();
          }
          renderTransfers();
          showToast("🔓 本地解密成功！", "success");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }

      const copyTrBtn = e.target.closest("[data-copy-tr]");
      if (copyTrBtn) {
        const tid = Number(copyTrBtn.dataset.copyTr);
        const tr = state.transfers.find((x) => x.id === tid);
        if (!tr) return;
        const dec = tryDecryptTransferText(tr);
        if (dec.ok && dec.text) copyText(dec.text, "互传内容");
        return;
      }

      const promBtn = e.target.closest("[data-promote-tr]");
      if (promBtn) {
        const tid = Number(promBtn.dataset.promoteTr);
        const tr = state.transfers.find((x) => x.id === tid);
        if (!tr) return;
        $("#promote-tr-id").value = String(tid);
        $("#promote-uid").value = "";
        $("#promote-title").value = "";
        $("#promote-tags").value = "极速互传";
        $("#promote-memo-modal").classList.remove("hidden");
        setTimeout(() => $("#promote-uid").focus(), 60);
        return;
      }

      const delTrBtn = e.target.closest("[data-del-tr]");
      if (delTrBtn) {
        const tid = Number(delTrBtn.dataset.delTr);
        try {
          await api(`/api/transfers/${tid}`, { method: "DELETE" });
          state.transfers = state.transfers.filter((x) => x.id !== tid);
          $("#badge-transfers").textContent = state.transfers.length;
          renderTransfers();
          showToast("已销毁该条互传记录");
        } catch (err) {
          showToast(err.message, "error");
        }
      }
    });

    // Promote Transfer -> TeleMemo Memo form submit (works for both normal and decrypted E2EE!)
    $("#promote-memo-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const tid = Number($("#promote-tr-id").value);
      const tr = state.transfers.find((x) => x.id === tid);
      if (!tr) return;
      const uid = $("#promote-uid").value.trim();
      const group_name = $("#promote-group")?.value || "";
      const title = $("#promote-title").value.trim();
      const tags = $("#promote-tags").value.trim() || "极速互传";

      try {
        if (!tr.is_e2ee) {
          const res = await api(`/api/transfers/${tid}/promote`, {
            method: "POST",
            body: JSON.stringify({ uid, group_name, title, tags }),
          });
          showToast(res.message, "success");
          if (res.transfer) handleSseEvent({ type: "updated", transfer: res.transfer });
        } else {
          // Client-decrypted E2EE -> save decrypted text & attachments to Memo vault
          const dec = tryDecryptTransferText(tr);
          if (!dec.ok) throw new Error("请先解密后再存入便签");
          const pass = state.e2eeCardPass[tid] || state.e2eePass || "";
          const atts = tr.attachments || [];
          const chars = "abcdefghjkmnpqrstuvwxyz23456789";
          let finalUid = uid;
          if (!finalUid) {
            finalUid = "t";
            for (let i = 0; i < 4; i++) finalUid += chars[Math.floor(Math.random() * chars.length)];
          }
          const created = await api("/api/memos", {
            method: "POST",
            body: JSON.stringify({
              uid: finalUid,
              group_name,
              title: title || (atts[0]?.orig_name?.slice(0, 32) || ""),
              content: dec.text,
              tags,
              has_attachments: atts.length > 0,
            }),
          });
          for (const a of atts) {
            const entry = await fetchAttachmentBlob(a, pass);
            const f = new File([entry.blob], a.orig_name, { type: a.mime_type });
            await uploadAttachment("memo", created.memo.id, f);
          }
          showToast(`已解密并存入随身便签 [${created.memo.uid}]！`, "success");
        }
        $("#promote-memo-modal").classList.add("hidden");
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
      const grpBadge = e.target.closest("[data-filter-memo-group]");
      if (grpBadge) {
        state.memoGroupFilter = grpBadge.dataset.filterMemoGroup;
        renderMemoGroupBar();
        renderMemos();
        return;
      }
      const toggleExp = e.target.closest("[data-toggle-expand-stages]");
      if (toggleExp) {
        const mid = Number(toggleExp.dataset.toggleExpandStages);
        state.expandedStagedMemos[mid] = !state.expandedStagedMemos[mid];
        renderMemos();
        return;
      }
      const cycleStageBtn = e.target.closest("[data-cycle-stage]");
      if (cycleStageBtn) {
        const stId = Number(cycleStageBtn.dataset.cycleStage);
        const nextStatus = cycleStageBtn.dataset.nextStatus || "done";
        try {
          await api(`/api/memo-stages/${stId}`, {
            method: "PUT",
            body: JSON.stringify({ status: nextStatus }),
          });
          await loadMemos();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      const copyStageBtn = e.target.closest("[data-copy-stage]");
      if (copyStageBtn) {
        const [midStr, sidStr] = copyStageBtn.dataset.copyStage.split(":");
        const m = state.memos.find((x) => x.id === Number(midStr));
        const st = m?.stages?.find((s) => s.id === Number(sidStr));
        if (st?.content) copyText(st.content, `阶段「${st.title}」内容`);
        return;
      }
      const addStageMemoBtn = e.target.closest("[data-add-stage-memo]");
      if (addStageMemoBtn) {
        const m = state.memos.find((x) => x.id === Number(addStageMemoBtn.dataset.addStageMemo));
        if (m) startEditMemo(m, true);
        return;
      }
      const copyBtn = e.target.closest("[data-copy-content]");
      if (copyBtn) {
        const m = state.memos.find((x) => x.id === Number(copyBtn.dataset.copyContent));
        if (m) copyText(formatMemoForCopy(m), "便签内容");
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
          state.authRequired = Boolean(state.token);
          $("#btn-lock-session").classList.toggle("hidden", !state.authRequired);
          startTransferSSE();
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
          state.authRequired = Boolean(state.token);
          $("#btn-lock-session").classList.toggle("hidden", !state.authRequired);
          startTransferSSE();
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
    updateTransferSecurityBanner();
    syncTransferOptionsUI();
    await Promise.all([loadOverview(true), loadMemos(), loadTransfers(), loadEvents(), loadSavings()]);
    startTransferSSE();
  }

  async function boot() {
    applyTheme(state.theme);
    bindEvents();
    try {
      const auth = await fetch("/api/auth/status", {
        headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
      }).then((r) => r.json());

      state.authRequired = Boolean(auth.auth_required);
      state.isHttps = Boolean(auth.is_https) || window.location.protocol === "https:";
      $("#btn-lock-session").classList.toggle("hidden", !state.authRequired);

      if (auth.auth_required && !auth.authenticated) {
        $("#login-overlay").classList.remove("hidden");
        return;
      }
      await initData();
    } catch (e) {
      showToast("连接后端服务失败，请确认服务已启动", "error");
    }

    // Immediate sync when returning to mobile/desktop tab
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && $("#login-overlay").classList.contains("hidden")) {
        loadTransfers().catch(() => {});
        if (!state.sseAbortCtrl) startTransferSSE();
      }
    });

    // Periodic status sync every 30s
    setInterval(() => {
      if ($("#login-overlay").classList.contains("hidden")) {
        loadOverview(false);
      }
    }, 30000);
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
