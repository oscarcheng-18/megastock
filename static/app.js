/**
 * 台股選股小幫手 — Frontend Controller
 * Strictly organizes public market data (TWSE & FinMind). No buy/sell advice.
 */

(function () {
  const state = {
    activeTab: "watchlist",
    overview: null,
    watchlistSort: { key: null, dir: "desc" },
    currentDetail: null,
    screenerLoaded: false,
    screenerSort: { key: "dividend_yield", dir: "desc" },
    screenerRows: [],
    syncPollTimer: null,
  };

  let klineChart = null;
  let instChart = null;
  let toastTimer = null;

  // Helpers
  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function fmtPrice(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    return Number(v).toLocaleString("zh-TW", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function fmtNum(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    return Number(v).toLocaleString("zh-TW", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtSigned(v, digits = 2, suffix = "") {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    const n = Number(v);
    const sign = n > 0 ? "+" : "";
    return `${sign}${n.toLocaleString("zh-TW", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    })}${suffix}`;
  }

  function fmtLotsFromShares(shares, signed = true) {
    if (shares === null || shares === undefined || Number.isNaN(shares)) return "—";
    const lots = Math.round(Number(shares) / 1000);
    const sign = signed && lots > 0 ? "+" : "";
    return `${sign}${lots.toLocaleString("zh-TW")}`;
  }

  function colorClass(v) {
    if (v === null || v === undefined || Number.isNaN(v) || Number(v) === 0) return "text-flat";
    return Number(v) > 0 ? "text-up" : "text-down";
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  const DEFAULT_WL_CODES = ["2330", "2317", "2454", "0050", "0056"];
  const WL_STORAGE_KEY = "tw_stock_helper_watchlist_v1";

  function getStoredWatchlistCodes() {
    try {
      const raw = window.localStorage.getItem(WL_STORAGE_KEY);
      if (raw === null) return null;
      const arr = JSON.parse(raw);
      return Array.isArray(arr) ? arr.map((c) => String(c).trim().toUpperCase()).filter(Boolean) : null;
    } catch (_) {
      return null;
    }
  }

  function saveStoredWatchlistCodes(codes) {
    try {
      const unique = [];
      const seen = new Set();
      for (const c of codes || []) {
        const cc = String(c).trim().toUpperCase();
        if (cc && !seen.has(cc)) {
          seen.add(cc);
          unique.push(cc);
        }
      }
      window.localStorage.setItem(WL_STORAGE_KEY, JSON.stringify(unique));
    } catch (_) {}
  }

  async function apiFetch(url, options = {}) {
    const storedWl = getStoredWatchlistCodes();
    const extraHeaders = {};
    if (storedWl !== null) {
      extraHeaders["X-Watchlist-Codes"] = storedWl.join(",");
    }
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...extraHeaders, ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  // Tab Switching
  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const isAct = btn.dataset.tab === tabName;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-selected", isAct ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `panel-${tabName}`);
    });

    if (tabName === "analysis") {
      if (!state.currentDetail) {
        const defaultCode =
          (state.overview && state.overview.watchlist && state.overview.watchlist[0]?.code) ||
          "2330";
        loadStockDetail(defaultCode);
      } else {
        requestAnimationFrame(() => {
          klineChart && klineChart.render();
          instChart && instChart.render();
        });
      }
    } else if (tabName === "screener" && !state.screenerLoaded) {
      applyScreenerPreset("example");
    } else if (tabName === "dividends") {
      loadDividends();
    }
  }

  // Render Overview (TAIEX + Sync Status + Watchlist)
  async function loadOverview() {
    try {
      const data = await apiFetch("/api/overview");
      state.overview = data;
      if (getStoredWatchlistCodes() === null && Array.isArray(data.watchlist)) {
        saveStoredWatchlistCodes(data.watchlist.map((w) => w.code));
      }
      renderSyncStatus(data.sync);
      renderTaiex(data.taiex);
      renderWatchlist(data.watchlist, data.sync);
      renderAnalysisQuickChips(data.watchlist);
      $("dividends-count").textContent = String((data.watchlist || []).length);
      if (state.activeTab === "dividends") {
        loadDividends();
      }

      // Handle initial bootstrap syncing poll
      if (data.sync && data.sync.is_syncing) {
        $("sync-banner").classList.remove("hidden");
        if (!state.syncPollTimer) {
          state.syncPollTimer = setTimeout(() => {
            state.syncPollTimer = null;
            loadOverview();
          }, 2000);
        }
      } else {
        $("sync-banner").classList.add("hidden");
        if (state.syncPollTimer) {
          clearTimeout(state.syncPollTimer);
          state.syncPollTimer = null;
        }
      }
    } catch (e) {
      $("sync-status-text").textContent = "無法連線後端伺服器";
      $("sync-dot").className = "status-dot error";
    }
  }

  function renderSyncStatus(sync) {
    const dot = $("sync-dot");
    const statusText = $("sync-status-text");
    const schedText = $("sync-schedule-text");
    const btn = $("btn-manual-sync");

    if (!sync) return;
    if (sync.is_syncing) {
      dot.className = "status-dot syncing";
      statusText.textContent = "資料同步更新中…";
      btn.disabled = true;
    } else if (sync.last_error) {
      dot.className = "status-dot error";
      statusText.textContent = `上次更新異常（${sync.last_sync_at || "尚無紀錄"}）`;
      btn.disabled = false;
    } else {
      dot.className = "status-dot";
      statusText.textContent = sync.last_sync_at
        ? `最後更新：${sync.last_sync_at}`
        : "尚未同步";
      btn.disabled = false;
    }

    schedText.textContent = `${sync.schedule_label || "每個交易日 15:00 盤後自動更新"}｜下次：${
      sync.next_scheduled_sync || "—"
    }`;
  }

  function renderTaiex(taiex) {
    if (!taiex) {
      $("taiex-close").textContent = "載入中…";
      return;
    }
    $("taiex-close").textContent = fmtPrice(taiex.close);
    const pill = $("taiex-change-pill");
    const chg = taiex.change;
    pill.className =
      "market-change-pill " + (chg > 0 ? "up" : chg < 0 ? "down" : "neutral");
    const arrow = chg > 0 ? "▲ " : chg < 0 ? "▼ " : "";
    $("taiex-change-val").textContent = `${arrow}${fmtSigned(chg, 2)}`;
    $("taiex-change-pct").textContent = `(${fmtSigned(taiex.change_pct, 2, "%")})`;

    $("taiex-value").textContent =
      taiex.trade_value_billion != null
        ? `${fmtNum(taiex.trade_value_billion, 1)} 億元`
        : "—";

    const up = taiex.up_count ?? 0;
    const down = taiex.down_count ?? 0;
    const flat = taiex.unchanged_count ?? 0;
    const total = up + down + flat;
    if (total > 0) {
      $("taiex-breadth").innerHTML = `
        <span class="text-up">漲 ${up.toLocaleString("zh-TW")}</span>
        <span class="text-down">跌 ${down.toLocaleString("zh-TW")}</span>
        <span class="text-flat">平 ${flat.toLocaleString("zh-TW")}</span>
      `;
      const bar = $("taiex-breadth-bar");
      bar.innerHTML = `
        <span class="bar-up" style="width:${((up / total) * 100).toFixed(1)}%"></span>
        <span class="bar-flat" style="width:${((flat / total) * 100).toFixed(1)}%"></span>
        <span class="bar-down" style="width:${((down / total) * 100).toFixed(1)}%"></span>
      `;
    } else {
      $("taiex-breadth").textContent = "—";
    }

    $("taiex-meta-date").textContent = `資料日期：${taiex.date || "—"}`;
    $("taiex-meta-source").textContent = `資料來源：${taiex.source || "臺灣證券交易所 (MI_INDEX)"}`;
  }

  function renderWatchlist(rows, sync) {
    const list = [...(rows || [])];
    $("watchlist-count").textContent = String(list.length);

    // Client-side sorting if user clicked a column header
    const { key, dir } = state.watchlistSort;
    if (key) {
      list.sort((a, b) => {
        const av = a[key];
        const bv = b[key];
        if (av == null && bv == null) return 0;
        if (av == null) return 1;
        if (bv == null) return -1;
        if (typeof av === "string") {
          return dir === "asc" ? av.localeCompare(bv) : bv.localeCompare(av);
        }
        return dir === "asc" ? av - bv : bv - av;
      });
    }

    updateSortIndicators("watchlist-table", state.watchlistSort);

    const tbody = $("watchlist-tbody");
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">自選股目前為空，請從上方輸入股號或名稱加入。</td></tr>`;
    } else {
      tbody.innerHTML = list
        .map((r) => {
          const chgCls = colorClass(r.change_pct);
          const fCls = colorClass(r.foreign_5d_shares);
          const consecBadge =
            r.foreign_consec_buy >= 2
              ? `<span class="mini-badge buy">連買 ${r.foreign_consec_buy} 天</span>`
              : r.foreign_consec_sell >= 2
              ? `<span class="mini-badge sell">連賣 ${r.foreign_consec_sell} 天</span>`
              : "";
          const otcBadge = r.market === "TPEx" ? `<span class="mini-badge otc">上櫃</span>` : "";
          const etfBadge = r.is_etf ? `<span class="mini-badge">ETF</span>` : "";
          const ma60Badge =
            r.close_price != null && r.ma60 != null
              ? r.close_price >= r.ma60
                ? `<span class="mini-badge buy" title="60日均線（季線）：${fmtPrice(r.ma60)}">站上季線</span>`
                : `<span class="mini-badge sell" title="60日均線（季線）：${fmtPrice(r.ma60)}">跌破季線</span>`
              : "";
          const yieldCell =
            r.dividend_yield != null
              ? `${fmtNum(r.dividend_yield, 2)}%${
                  r.is_etf ? '<span class="cell-sub">近1年配息推估</span>' : ""
                }`
              : "—";

          return `
            <tr>
              <td>
                <button type="button" class="stock-link" data-analyze="${escapeHtml(r.code)}">
                  <span class="stock-link-code num">${escapeHtml(r.code)}</span>
                  <span class="stock-link-name">${escapeHtml(r.name || "同步中…")}</span>
                  ${otcBadge}
                  ${etfBadge}
                  ${ma60Badge}
                </button>
              </td>
              <td class="num"><strong>${fmtPrice(r.close_price)}</strong></td>
              <td class="num ${chgCls}">
                <strong>${fmtSigned(r.change_pct, 2, "%")}</strong>
                <span class="cell-sub">${fmtSigned(r.change_val, 2)}</span>
              </td>
              <td class="num">${r.pe_ratio != null ? fmtNum(r.pe_ratio, 2) : "—"}</td>
              <td class="num">${yieldCell}</td>
              <td class="num ${fCls}">
                <strong>${fmtLotsFromShares(r.foreign_5d_shares, true)}</strong>
                ${consecBadge ? `<div style="margin-top:2px">${consecBadge}</div>` : ""}
              </td>
              <td class="actions-col">
                <div class="row-actions">
                  <button type="button" class="btn btn-outline btn-xs" data-analyze="${escapeHtml(r.code)}">分析</button>
                  <button type="button" class="btn btn-danger-ghost btn-xs" data-remove-wl="${escapeHtml(r.code)}">刪除</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const dates5d = (sync && sync.inst_dates_5d) || [];
    const range5d =
      dates5d.length >= 2 ? `${dates5d[0]}～${dates5d[dates5d.length - 1]}` : sync?.inst_latest_date || "—";
    $("watchlist-meta-date").textContent = `資料日期：收盤與估值 ${
      sync?.market_date || "—"
    }｜外資近 5 交易日 ${range5d}`;
  }

  function renderAnalysisQuickChips(watchlist) {
    const wrap = $("analysis-quick-chips");
    if (!watchlist || !watchlist.length) {
      wrap.innerHTML = "";
      return;
    }
    const curCode = state.currentDetail?.basic?.code;
    wrap.innerHTML =
      `<span class="preset-label">自選快速切換：</span>` +
      watchlist
        .map(
          (w) => `
        <button type="button" class="chip-btn ${w.code === curCode ? "active-chip" : ""}" data-quick-analyze="${escapeHtml(w.code)}">
          ${escapeHtml(w.code)} ${escapeHtml(w.name || "")}
        </button>
      `
        )
        .join("");
  }

  function updateSortIndicators(tableId, sortObj) {
    const table = $(tableId);
    if (!table) return;
    table.querySelectorAll("th.sortable").forEach((th) => {
      const ind = th.querySelector(".sort-ind");
      if (!ind) return;
      if (th.dataset.sort === sortObj.key) {
        ind.textContent = sortObj.dir === "asc" ? "▲" : "▼";
      } else {
        ind.textContent = "";
      }
    });
  }

  // Watchlist Add / Remove / Reset
  async function addWatchlistCode(codeOrName) {
    const q = (codeOrName || "").trim();
    if (!q) return;
    try {
      const res = await apiFetch("/api/watchlist", {
        method: "POST",
        body: JSON.stringify({ code: q }),
      });
      const curCodes = getStoredWatchlistCodes() ?? [...DEFAULT_WL_CODES];
      if (!curCodes.includes(res.added.code)) {
        curCodes.push(res.added.code);
        saveStoredWatchlistCodes(curCodes);
      }
      $("watchlist-add-input").value = "";
      $("watchlist-autocomplete").classList.add("hidden");
      showToast(`已加入自選股：${res.added.code} ${res.added.name}`);
      await loadOverview();
      if (state.currentDetail && state.currentDetail.basic.code === res.added.code) {
        state.currentDetail.in_watchlist = true;
        updateDetailWatchlistBtn();
      }
      if (state.screenerLoaded) {
        runScreener();
      }
    } catch (e) {
      showToast(e.message || "加入自選股失敗");
    }
  }

  async function removeWatchlistCode(code) {
    try {
      await apiFetch(`/api/watchlist/${encodeURIComponent(code)}`, {
        method: "DELETE",
      });
      const curCodes = getStoredWatchlistCodes() ?? [...DEFAULT_WL_CODES];
      saveStoredWatchlistCodes(curCodes.filter((c) => c !== String(code).trim().toUpperCase()));
      showToast(`已從自選股移除：${code}`);
      await loadOverview();
      if (state.currentDetail && state.currentDetail.basic.code === code) {
        state.currentDetail.in_watchlist = false;
        updateDetailWatchlistBtn();
      }
      if (state.screenerLoaded) {
        runScreener();
      }
    } catch (e) {
      showToast(e.message || "移除失敗");
    }
  }

  async function resetWatchlist() {
    try {
      await apiFetch("/api/watchlist/reset", { method: "POST" });
      saveStoredWatchlistCodes([...DEFAULT_WL_CODES]);
      showToast("已恢復預設 5 檔自選股（2330、2317、2454、0050、0056）");
      await loadOverview();
    } catch (e) {
      showToast(e.message || "恢復失敗");
    }
  }

  // Autocomplete wiring
  function setupAutocomplete(inputEl, menuEl, onSelect) {
    let timer = null;
    let items = [];
    let activeIdx = -1;

    async function fetchSuggestions(q) {
      try {
        const res = await apiFetch(`/api/search?q=${encodeURIComponent(q)}&limit=12`);
        items = res.items || [];
        activeIdx = -1;
        if (!items.length) {
          menuEl.innerHTML = `<div class="ac-item"><span class="ac-price">找不到符合「${escapeHtml(q)}」的上市或上櫃標的</span></div>`;
        } else {
          menuEl.innerHTML = items
            .map(
              (it, i) => `
            <div class="ac-item" data-ac-idx="${i}">
              <div class="ac-left">
                <span class="ac-code num">${escapeHtml(it.code)}</span>
                <span class="ac-name">${escapeHtml(it.name)}</span>
                ${it.market === "TPEx" ? '<span class="mini-badge otc">上櫃</span>' : ""}
                ${it.is_etf ? '<span class="mini-badge">ETF</span>' : ""}
              </div>
              <span class="ac-price num">${fmtPrice(it.close_price)}</span>
            </div>
          `
            )
            .join("");
        }
        menuEl.classList.remove("hidden");
      } catch (_) {
        menuEl.classList.add("hidden");
      }
    }

    inputEl.addEventListener("input", () => {
      clearTimeout(timer);
      const q = inputEl.value.trim();
      timer = setTimeout(() => fetchSuggestions(q), 140);
    });

    inputEl.addEventListener("focus", () => {
      if (inputEl.value.trim().length > 0 || !items.length) {
        fetchSuggestions(inputEl.value.trim());
      } else {
        menuEl.classList.remove("hidden");
      }
    });

    inputEl.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!items.length) return;
        activeIdx = (activeIdx + 1) % items.length;
        highlight();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (!items.length) return;
        activeIdx = (activeIdx - 1 + items.length) % items.length;
        highlight();
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (activeIdx >= 0 && items[activeIdx]) {
          onSelect(items[activeIdx].code);
          menuEl.classList.add("hidden");
        } else if (inputEl.value.trim()) {
          onSelect(inputEl.value.trim());
          menuEl.classList.add("hidden");
        }
      } else if (e.key === "Escape") {
        menuEl.classList.add("hidden");
      }
    });

    function highlight() {
      menuEl.querySelectorAll(".ac-item").forEach((el, idx) => {
        el.classList.toggle("active", idx === activeIdx);
      });
    }

    menuEl.addEventListener("mousedown", (e) => {
      const row = e.target.closest(".ac-item[data-ac-idx]");
      if (!row) return;
      e.preventDefault();
      const idx = Number(row.dataset.acIdx);
      if (items[idx]) {
        onSelect(items[idx].code);
        menuEl.classList.add("hidden");
      }
    });

    document.addEventListener("click", (e) => {
      if (!inputEl.contains(e.target) && !menuEl.contains(e.target)) {
        menuEl.classList.add("hidden");
      }
    });
  }

  // Section 1: Stock Detail Analysis
  async function loadStockDetail(codeOrName) {
    const q = (codeOrName || "").trim();
    if (!q) return;

    $("analysis-error").classList.add("hidden");
    $("analysis-content").classList.add("hidden");
    $("analysis-loading").classList.remove("hidden");

    try {
      const detail = await apiFetch(`/api/stock/${encodeURIComponent(q)}`);
      state.currentDetail = detail;
      $("analysis-search-input").value = `${detail.basic.code} ${detail.basic.name}`;
      renderStockDetail(detail);
      if (state.overview && state.overview.watchlist) {
        renderAnalysisQuickChips(state.overview.watchlist);
      }
      $("analysis-loading").classList.add("hidden");
      $("analysis-content").classList.remove("hidden");

      // Render charts after container becomes visible
      requestAnimationFrame(() => {
        klineChart.setData(detail.candles, { exEvents: detail.ex_events_6m || [] });
        instChart.setData(detail.inst_20d);
      });
    } catch (e) {
      $("analysis-loading").classList.add("hidden");
      $("analysis-error").textContent = e.message || "查詢個股資料失敗";
      $("analysis-error").classList.remove("hidden");
    }
  }

  function updateDetailWatchlistBtn() {
    const btn = $("btn-detail-watchlist");
    if (!state.currentDetail) return;
    if (state.currentDetail.in_watchlist) {
      btn.textContent = "✓ 已在自選股（點擊移除）";
      btn.className = "btn btn-outline";
    } else {
      btn.textContent = "＋ 加入自選股";
      btn.className = "btn btn-primary";
    }
  }

  function renderStockDetail(d) {
    const b = d.basic;
    $("detail-name").textContent = b.name;
    $("detail-code").textContent = b.code;
    const isOtc = b.market === "TPEx";
    $("detail-otc-badge").classList.toggle("hidden", !isOtc);
    const etfEl = $("detail-etf-badge");
    etfEl.textContent = isOtc ? "上櫃 ETF" : "上市 ETF";
    etfEl.classList.toggle("hidden", !b.is_etf);

    $("detail-close").textContent = fmtPrice(b.close_price);
    const chgEl = $("detail-change");
    chgEl.className = `stock-change-text num ${colorClass(b.change_pct)}`;
    const arrow = b.change_val > 0 ? "▲ " : b.change_val < 0 ? "▼ " : "";
    chgEl.textContent = `${arrow}${fmtSigned(b.change_val, 2)} (${fmtSigned(b.change_pct, 2, "%")})`;

    updateDetailWatchlistBtn();

    $("detail-pe").textContent = b.pe_ratio != null ? fmtNum(b.pe_ratio, 2) : "—";
    $("detail-pe-sub").textContent = b.is_etf ? "ETF 無本益比" : isOtc ? "倍（櫃買中心）" : "倍（證交所）";

    $("detail-yield").textContent =
      b.dividend_yield != null ? `${fmtNum(b.dividend_yield, 2)}%` : "—";
    $("detail-yield-sub").textContent = b.is_etf ? "近一年除息推估" : isOtc ? "櫃買中心殖利率" : "證交所殖利率";

    $("detail-pb").textContent = b.pb_ratio != null ? fmtNum(b.pb_ratio, 2) : "—";

    const epsCardsEl = $("detail-eps-cards");
    if (d.eps_4q && d.eps_4q.length) {
      $("detail-eps-label").textContent = "近四季累計 EPS";
      $("detail-eps-sum").textContent = fmtNum(d.eps_4q_sum, 2);
      $("detail-eps-sub").textContent = "元（單季加總）";
      $("detail-eps-title").textContent = "近四季單季 EPS（元）";
      $("detail-eps-source").textContent = `來源：${d.meta.sources.eps}`;

      const maxAbs = Math.max(...d.eps_4q.map((q) => Math.abs(q.eps)), 0.1);
      epsCardsEl.innerHTML = d.eps_4q
        .map((q) => {
          const pct = Math.min(100, Math.max(8, (Math.abs(q.eps) / maxAbs) * 100));
          return `
            <div class="eps-card">
              <div class="eps-q">${escapeHtml(q.quarter)}</div>
              <div class="eps-val num ${q.eps < 0 ? "text-down" : ""}">${fmtNum(q.eps, 2)} 元</div>
              <div class="eps-bar-track">
                <div class="eps-bar-fill ${q.eps < 0 ? "neg" : ""}" style="width:${pct.toFixed(1)}%"></div>
              </div>
            </div>
          `;
        })
        .join("");
    } else if (b.is_etf && d.etf_dividends && d.etf_dividends.length) {
      const recent4 = d.etf_dividends.slice(-4);
      const sumDiv = recent4.reduce((acc, x) => acc + x.dividend, 0);
      $("detail-eps-label").textContent = `近 ${recent4.length} 次除息合計`;
      $("detail-eps-sum").textContent = fmtNum(sumDiv, 3);
      $("detail-eps-sub").textContent = "元（ETF 無 EPS）";
      $("detail-eps-title").textContent = "近期除息紀錄（元）";
      $("detail-eps-source").textContent = `來源：${d.meta.sources.eps}`;

      const maxDiv = Math.max(...recent4.map((x) => x.dividend), 0.01);
      epsCardsEl.innerHTML = recent4
        .map((x) => {
          const pct = Math.min(100, Math.max(12, (x.dividend / maxDiv) * 100));
          return `
            <div class="eps-card">
              <div class="eps-q">${escapeHtml(x.date)}</div>
              <div class="eps-val num">${fmtNum(x.dividend, 3)} 元</div>
              <div class="eps-bar-track">
                <div class="eps-bar-fill" style="width:${pct.toFixed(1)}%"></div>
              </div>
            </div>
          `;
        })
        .join("");
    } else {
      $("detail-eps-label").textContent = "近四季累計 EPS";
      $("detail-eps-sum").textContent = "—";
      $("detail-eps-sub").textContent = b.is_etf ? "ETF 無 EPS" : "暫無財報資料";
      $("detail-eps-title").textContent = "近四季單季 EPS";
      epsCardsEl.innerHTML = `<div class="eps-card" style="grid-column:1/-1;color:var(--ink-muted)">暫無近四季 EPS 紀錄</div>`;
    }

    // 20-day institutional KPI strip
    const t = d.inst_totals || {};
    const fmtLotSigned = (v) => {
      const n = Math.round(v || 0);
      return `${n > 0 ? "+" : ""}${n.toLocaleString("zh-TW")} 張`;
    };
    $("inst-summary-strip").innerHTML = [
      { label: "近 20 日外資累計", val: t.foreign_lots },
      { label: "近 20 日投信累計", val: t.trust_lots },
      { label: "近 20 日自營商累計", val: t.dealer_lots },
      { label: "近 20 日三大法人合計", val: t.total_lots },
    ]
      .map(
        (item) => `
      <div class="inst-kpi">
        <div class="inst-kpi-label">${item.label}</div>
        <div class="inst-kpi-val num ${colorClass(item.val)}">${fmtLotSigned(item.val)}</div>
      </div>
    `
      )
      .join("");

    // Collapsible 20-day daily table (newest first)
    const rowsDesc = [...(d.inst_20d || [])].reverse();
    $("inst-detail-tbody").innerHTML = rowsDesc.length
      ? rowsDesc
          .map(
            (r) => `
        <tr>
          <td class="num">${escapeHtml(r.date)}</td>
          <td class="num ${colorClass(r.foreign_lots)}">${fmtLotSigned(r.foreign_lots)}</td>
          <td class="num ${colorClass(r.trust_lots)}">${fmtLotSigned(r.trust_lots)}</td>
          <td class="num ${colorClass(r.dealer_lots)}">${fmtLotSigned(r.dealer_lots)}</td>
          <td class="num ${colorClass(r.total_lots)}"><strong>${fmtLotSigned(r.total_lots)}</strong></td>
        </tr>
      `
          )
          .join("")
      : `<tr><td colspan="5" class="empty-cell">暫無資料</td></tr>`;

    // Plain-language 3-sentence summary
    $("detail-plain-summary").innerHTML = (d.plain_summary || [])
      .map((s) => `<li>${escapeHtml(s)}</li>`)
      .join("");

    // Date & source footer
    const m = d.meta || {};
    $("detail-meta-date").textContent =
      `資料日期：K 線 ${m.price_date || "—"}｜三大法人 ${m.inst_date || "—"}｜估值 ${
        m.valuation_date || "—"
      }` + (m.eps_latest_quarter ? `｜最新財報 ${m.eps_latest_quarter}` : "");
    $("detail-meta-source").textContent = `資料來源：${m.sources?.valuation || "臺灣證券交易所"}、${
      m.sources?.candles || "FinMind"
    }、${m.sources?.inst || "FinMind"}`;

    // Strategy Backtest (1Y MA5/MA20 vs Buy & Hold)
    const bt = d.backtest;
    const btBody = $("detail-backtest-body");
    if (bt && bt.available) {
      const s = bt.strategy;
      const bh = bt.buy_and_hold;
      btBody.innerHTML = `
        <div class="backtest-grid">
          <div class="backtest-col">
            <div class="backtest-col-title">
              <span>5 日／20 日均線策略</span>
              <span class="mini-badge">MA5 &gt; MA20 持有</span>
            </div>
            <div class="backtest-metrics">
              <div>
                <div class="backtest-metric-label">累積報酬率</div>
                <div class="backtest-metric-val num ${colorClass(s.total_return_pct)}">${fmtSigned(s.total_return_pct, 2, "%")}</div>
              </div>
              <div>
                <div class="backtest-metric-label">最大回撤</div>
                <div class="backtest-metric-val num text-down">${fmtNum(s.max_drawdown_pct, 2)}%</div>
              </div>
            </div>
            <div class="backtest-sub num">
              持有 ${bt.hold_days} / ${bt.trading_days} 個交易日（${fmtNum(bt.hold_ratio_pct, 1)}%）｜進出場切換 ${bt.signal_switches} 次
            </div>
          </div>

          <div class="backtest-col">
            <div class="backtest-col-title">
              <span>一直抱著不動</span>
              <span class="mini-badge">買進持有</span>
            </div>
            <div class="backtest-metrics">
              <div>
                <div class="backtest-metric-label">累積報酬率</div>
                <div class="backtest-metric-val num ${colorClass(bh.total_return_pct)}">${fmtSigned(bh.total_return_pct, 2, "%")}</div>
              </div>
              <div>
                <div class="backtest-metric-label">最大回撤</div>
                <div class="backtest-metric-val num text-down">${fmtNum(bh.max_drawdown_pct, 2)}%</div>
              </div>
            </div>
            <div class="backtest-sub num">
              全程持有 ${bt.trading_days} / ${bt.trading_days} 個交易日（100.0%）
            </div>
          </div>
        </div>
      `;
      $("detail-backtest-disclaimer").textContent = `※ ${bt.disclaimer}`;
      $("detail-backtest-date").textContent = `回測區間：${bt.start_date}～${bt.end_date}（共 ${bt.trading_days} 個交易日）`;
      $("detail-backtest-source").textContent = `資料來源：${bt.source}${bt.used_fallback ? "（FinMind 無法取得時自動備援）" : ""}`;
    } else {
      btBody.innerHTML = `<div style="color:var(--ink-muted);font-size:13px">${escapeHtml(
        bt?.reason || "暫無足夠歷史資料可計算一年期策略回測。"
      )}</div>`;
      $("detail-backtest-date").textContent = "回測區間：—";
      $("detail-backtest-source").textContent = `資料來源：${bt?.source || "—"}`;
    }

    // Recent 7-Day Stock News
    const newsItems = d.news_7d || [];
    const newsMeta = d.news_meta || {};
    const newsListEl = $("detail-news-list");
    if (newsItems.length) {
      newsListEl.innerHTML = newsItems
        .map(
          (n) => `
        <li class="news-item">
          <a class="news-link" href="${escapeHtml(n.link)}" target="_blank" rel="noopener noreferrer">
            <span class="news-title">${escapeHtml(n.title)}</span>
            <span class="news-meta">
              <span class="mini-badge">${escapeHtml(n.source || "新聞")}</span>
              <span class="num">${escapeHtml(n.published_at || "")}</span>
            </span>
          </a>
        </li>
      `
        )
        .join("");
    } else {
      newsListEl.innerHTML = `<li class="news-empty">最近一週暫無相關財經新聞紀錄。</li>`;
    }
    $("detail-news-date").textContent = `新聞區間：${newsMeta.date_range || "近 7 日"}`;
    $("detail-news-source").textContent = `資料來源：${newsMeta.source || "Google 新聞 / FinMind 公開資料"}`;
  }

  // Section 2: Stock Screener
  function applyScreenerPreset(preset) {
    const clearAll = () => {
      [
        "f-min-yield",
        "f-max-pe",
        "f-min-pe",
        "f-max-pb",
        "f-foreign-consec",
        "f-foreign-5d",
        "f-min-price",
        "f-max-price",
        "f-min-vol",
      ].forEach((id) => ($(id).value = ""));
      $("f-include-etf").checked = false;
      if ($("f-market")) $("f-market").value = "ALL";
    };
    clearAll();

    if (preset === "example") {
      $("f-min-yield").value = "4";
      $("f-max-pe").value = "15";
      $("f-foreign-consec").value = "3";
      state.screenerSort = { key: "dividend_yield", dir: "desc" };
    } else if (preset === "high_yield") {
      $("f-min-yield").value = "5";
      $("f-max-pe").value = "15";
      state.screenerSort = { key: "dividend_yield", dir: "desc" };
    } else if (preset === "foreign_momentum") {
      $("f-foreign-consec").value = "3";
      $("f-min-vol").value = "1000";
      state.screenerSort = { key: "foreign_5d_shares", dir: "desc" };
    } else if (preset === "low_pb") {
      $("f-max-pb").value = "1.2";
      $("f-max-pe").value = "12";
      state.screenerSort = { key: "pb_ratio", dir: "asc" };
    } else if (preset === "clear") {
      state.screenerSort = { key: "dividend_yield", dir: "desc" };
    }

    runScreener();
  }

  async function runScreener() {
    const params = new URLSearchParams();
    const map = [
      ["min_yield", "f-min-yield"],
      ["max_pe", "f-max-pe"],
      ["min_pe", "f-min-pe"],
      ["max_pb", "f-max-pb"],
      ["min_foreign_consec_buy", "f-foreign-consec"],
      ["min_foreign_5d_lots", "f-foreign-5d"],
      ["min_price", "f-min-price"],
      ["max_price", "f-max-price"],
      ["min_volume_lots", "f-min-vol"],
    ];
    for (const [key, id] of map) {
      const v = $(id).value.trim();
      if (v !== "") params.set(key, v);
    }
    if ($("f-include-etf").checked) {
      params.set("include_etf", "1");
    }
    const marketVal = $("f-market") ? $("f-market").value : "ALL";
    if (marketVal && marketVal !== "ALL") {
      params.set("market", marketVal);
    }
    params.set("sort_by", state.screenerSort.key);
    params.set("sort_dir", state.screenerSort.dir);

    $("screener-tbody").innerHTML = `<tr><td colspan="10" class="empty-cell">篩選計算中…</td></tr>`;

    try {
      const res = await apiFetch(`/api/screener?${params.toString()}`);
      state.screenerLoaded = true;
      state.screenerRows = res.items || [];
      renderScreener(res);
    } catch (e) {
      $("screener-tbody").innerHTML = `<tr><td colspan="10" class="empty-cell">篩選發生錯誤：${escapeHtml(e.message)}</td></tr>`;
    }
  }

  function renderScreener(res) {
    const items = res.items || [];
    const mVal = $("f-market") ? $("f-market").value : "ALL";
    const marketPrefix = mVal === "TWSE" ? "上市" : mVal === "TPEx" ? "上櫃" : "上市／上櫃";
    const scopeText = $("f-include-etf").checked ? `${marketPrefix}股票與 ETF` : `${marketPrefix}股票`;
    $("screener-summary").innerHTML = `符合條件：<strong>${res.matched_count.toLocaleString(
      "zh-TW"
    )}</strong> 檔（篩選母體：${res.universe_count.toLocaleString("zh-TW")} 檔${scopeText}）`;

    updateSortIndicators("screener-table", state.screenerSort);

    const tbody = $("screener-tbody");
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="10" class="empty-cell">目前沒有同時符合所有條件的股票，建議適度放寬條件後再試。</td></tr>`;
    } else {
      tbody.innerHTML = items
        .map((r) => {
          const chgCls = colorClass(r.change_pct);
          const fCls = colorClass(r.foreign_5d_shares);
          const consecText =
            r.foreign_consec_buy > 0
              ? `<span class="mini-badge buy">連買 ${r.foreign_consec_buy} 天</span>`
              : r.foreign_consec_sell > 0
              ? `<span class="mini-badge sell">連賣 ${r.foreign_consec_sell} 天</span>`
              : "—";

          return `
            <tr>
              <td>
                <button type="button" class="stock-link" data-analyze="${escapeHtml(r.code)}">
                  <span class="stock-link-code num">${escapeHtml(r.code)}</span>
                  <span class="stock-link-name">${escapeHtml(r.name)}</span>
                  ${r.market === "TPEx" ? '<span class="mini-badge otc">上櫃</span>' : ""}
                  ${r.is_etf ? '<span class="mini-badge">ETF</span>' : ""}
                </button>
              </td>
              <td class="num"><strong>${fmtPrice(r.close_price)}</strong></td>
              <td class="num ${chgCls}">${fmtSigned(r.change_pct, 2, "%")}</td>
              <td class="num">${r.pe_ratio != null ? fmtNum(r.pe_ratio, 2) : "—"}</td>
              <td class="num">${r.dividend_yield != null ? fmtNum(r.dividend_yield, 2) + "%" : "—"}</td>
              <td class="num">${r.pb_ratio != null ? fmtNum(r.pb_ratio, 2) : "—"}</td>
              <td class="num">${consecText}</td>
              <td class="num ${fCls}">${fmtLotsFromShares(r.foreign_5d_shares, true)}</td>
              <td class="num">${fmtLotsFromShares(r.volume_shares, false)}</td>
              <td class="actions-col">
                <div class="row-actions">
                  <button type="button" class="btn btn-outline btn-xs" data-analyze="${escapeHtml(r.code)}">分析</button>
                  ${
                    r.in_watchlist
                      ? `<button type="button" class="btn btn-ghost btn-xs" data-remove-wl="${escapeHtml(r.code)}">✓ 已自選</button>`
                      : `<button type="button" class="btn btn-primary btn-xs" data-add-wl="${escapeHtml(r.code)}">＋自選</button>`
                  }
                </div>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const m = res.meta || {};
    const d5 = m.inst_dates_5d || [];
    const range5d = d5.length >= 2 ? `${d5[0]}～${d5[d5.length - 1]}` : m.inst_latest_date || "—";
    $("screener-meta-date").textContent = `資料日期：收盤與估值 ${m.price_date || "—"}｜外資近 5 交易日 ${range5d}`;
    $("screener-meta-source").textContent = `資料來源：${m.source || "臺灣證券交易所"}`;
  }

  // Section 4: Watchlist Dividend Calendar (Stocks + ETFs)
  async function loadDividends(force = false) {
    const tbody = $("dividends-tbody");
    tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">載入自選股配息資料中…</td></tr>`;
    try {
      const res = await apiFetch(`/api/dividends${force ? "?refresh=1" : ""}`);
      renderDividends(res);
    } catch (e) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">載入配息行事曆失敗：${escapeHtml(e.message)}</td></tr>`;
    }
  }

  function renderDividends(res) {
    const items = res.items || [];
    $("dividends-count").textContent = String(items.length);
    const tbody = $("dividends-tbody");

    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">目前自選股為空，請先至「自選股」加入個股或 ETF。</td></tr>`;
    } else {
      tbody.innerHTML = items
        .map((r) => {
          const exCell = r.next_ex_date
            ? `<strong>${escapeHtml(r.next_ex_date)}</strong>`
            : `<span class="text-flat">待公告</span>`;

          let payoutCell = `<span class="text-flat">待公告</span>`;
          if (r.payout_per_unit != null && r.stock_dividend != null) {
            const cashStr = Number(r.payout_per_unit).toLocaleString("zh-TW", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
            const stkStr = Number(r.stock_dividend).toLocaleString("zh-TW", { maximumFractionDigits: 4 });
            payoutCell = `<strong>現金 ${cashStr}＋股票 ${stkStr} 元</strong>`;
          } else if (r.payout_per_unit != null) {
            payoutCell = `<strong>${Number(r.payout_per_unit).toLocaleString("zh-TW", { minimumFractionDigits: 2, maximumFractionDigits: 4 })} 元</strong>`;
          } else if (r.stock_dividend != null) {
            payoutCell = `<strong>股票 ${Number(r.stock_dividend).toLocaleString("zh-TW", { maximumFractionDigits: 4 })} 元</strong>`;
          }

          const payCell = r.payment_date
            ? escapeHtml(r.payment_date)
            : `<span class="text-flat">待公告</span>`;

          const statusBadge =
            r.status === "announced"
              ? `<span class="mini-badge buy">已公告</span>`
              : r.status === "partial"
              ? `<span class="mini-badge">部分待公告</span>`
              : `<span class="mini-badge">待公告</span>`;

          const unitLabel = r.is_etf ? "每單位" : "每股";
          const prevParts = [];
          if (r.last_payout != null) {
            prevParts.push(`${unitLabel} ${Number(r.last_payout).toLocaleString("zh-TW", { maximumFractionDigits: 4 })} 元`);
          }
          if (r.last_stock_dividend != null) {
            prevParts.push(`配股 ${Number(r.last_stock_dividend).toLocaleString("zh-TW", { maximumFractionDigits: 4 })} 元`);
          }
          const prevPayNote = r.last_payment_date ? `，發放日 ${escapeHtml(r.last_payment_date)}` : "";
          const prevHint =
            r.last_ex_date && prevParts.length
              ? `<span class="cell-sub">前次除息：${escapeHtml(r.last_ex_date)}（${prevParts.join("＋")}${prevPayNote}）</span>`
              : "";

          return `
            <tr>
              <td>
                <button type="button" class="stock-link" data-analyze="${escapeHtml(r.code)}">
                  <span class="stock-link-code num">${escapeHtml(r.code)}</span>
                  <span class="stock-link-name">${escapeHtml(r.name)}</span>
                  ${r.market === "TPEx" ? '<span class="mini-badge otc">上櫃</span>' : ""}
                  ${r.is_etf ? '<span class="mini-badge">ETF</span>' : ""}
                </button>
                ${prevHint}
              </td>
              <td class="num">${exCell}</td>
              <td class="num">${payoutCell}</td>
              <td class="num">${payCell}</td>
              <td>${statusBadge}</td>
            </tr>
          `;
        })
        .join("");
    }

    const m = res.meta || {};
    $("dividends-meta-date").textContent = `資料日期：${m.data_date || "—"}`;
    $("dividends-meta-source").textContent = `資料來源：${m.source || "臺灣證券交易所、證券櫃檯買賣中心 & FinMind 公開資料"}`;
  }

  // Init & Event Bindings
  function init() {
    klineChart = new window.TWCharts.KlineChart($("kline-canvas"), $("kline-readout"));
    instChart = new window.TWCharts.InstChart($("inst-canvas"), $("inst-readout"));

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Manual sync
    $("btn-manual-sync").addEventListener("click", async () => {
      const btn = $("btn-manual-sync");
      btn.disabled = true;
      $("sync-dot").className = "status-dot syncing";
      $("sync-status-text").textContent = "正在更新公開資料…";
      try {
        await apiFetch("/api/sync", { method: "POST" });
        showToast("已完成最新盤後公開資料更新");
        await loadOverview();
        if (state.screenerLoaded) runScreener();
      } catch (e) {
        showToast(e.message || "更新失敗");
        await loadOverview();
      }
    });

    // Watchlist add / reset / autocomplete
    setupAutocomplete(
      $("watchlist-add-input"),
      $("watchlist-autocomplete"),
      (code) => addWatchlistCode(code)
    );
    $("btn-watchlist-add").addEventListener("click", () => {
      addWatchlistCode($("watchlist-add-input").value);
    });
    $("btn-watchlist-reset").addEventListener("click", resetWatchlist);

    // Watchlist table sorting
    $("watchlist-table").querySelectorAll("th.sortable").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.sort;
        if (state.watchlistSort.key === key) {
          state.watchlistSort.dir = state.watchlistSort.dir === "desc" ? "asc" : "desc";
        } else {
          state.watchlistSort = { key, dir: key === "code" ? "asc" : "desc" };
        }
        if (state.overview) {
          renderWatchlist(state.overview.watchlist, state.overview.sync);
        }
      });
    });

    // Analysis search & autocomplete
    setupAutocomplete(
      $("analysis-search-input"),
      $("analysis-autocomplete"),
      (code) => loadStockDetail(code)
    );
    $("btn-analysis-search").addEventListener("click", () => {
      $("analysis-autocomplete").classList.add("hidden");
      const raw = $("analysis-search-input").value.trim().split(/\s+/)[0];
      if (raw) loadStockDetail(raw);
    });

    // Analysis watchlist toggle button
    $("btn-detail-watchlist").addEventListener("click", () => {
      if (!state.currentDetail) return;
      const code = state.currentDetail.basic.code;
      if (state.currentDetail.in_watchlist) {
        removeWatchlistCode(code);
      } else {
        addWatchlistCode(code);
      }
    });

    // Institutional chart mode toggle
    $("inst-mode-toggle").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      $("inst-mode-toggle")
        .querySelectorAll(".seg-btn")
        .forEach((b) => b.classList.toggle("active", b === btn));
      instChart.setMode(btn.dataset.mode);
    });

    // Screener form & presets
    $("screener-form").addEventListener("submit", (e) => {
      e.preventDefault();
      runScreener();
    });
    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.addEventListener("click", () => applyScreenerPreset(btn.dataset.preset));
    });
    $("screener-table").querySelectorAll("th.sortable").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.sort;
        if (state.screenerSort.key === key) {
          state.screenerSort.dir = state.screenerSort.dir === "desc" ? "asc" : "desc";
        } else {
          state.screenerSort = { key, dir: key === "code" || key === "pe_ratio" || key === "pb_ratio" ? "asc" : "desc" };
        }
        runScreener();
      });
    });

    // Delegated clicks across tables & quick chips
    document.body.addEventListener("click", (e) => {
      const analyzeBtn = e.target.closest("[data-analyze]");
      if (analyzeBtn) {
        const code = analyzeBtn.dataset.analyze;
        switchTab("analysis");
        loadStockDetail(code);
        return;
      }

      const quickBtn = e.target.closest("[data-quick-analyze]");
      if (quickBtn) {
        loadStockDetail(quickBtn.dataset.quickAnalyze);
        return;
      }

      const rmBtn = e.target.closest("[data-remove-wl]");
      if (rmBtn) {
        removeWatchlistCode(rmBtn.dataset.removeWl);
        return;
      }

      const addBtn = e.target.closest("[data-add-wl]");
      if (addBtn) {
        addWatchlistCode(addBtn.dataset.addWl);
      }
    });

    // Initial load
    loadOverview();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
