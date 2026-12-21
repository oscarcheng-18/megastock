/**
 * Interactive HiDPI Canvas charts for 台股選股小幫手
 * - KlineChart: 6-month daily candlesticks + MA20 + MA60 + volume + crosshair
 * - InstChart: 20-day three institutional investors net buy/sell (grouped or total)
 */

(function (global) {
  const COLORS = {
    up: "#d92d20",
    down: "#15803d",
    upSoft: "rgba(217, 45, 32, 0.35)",
    downSoft: "rgba(21, 128, 61, 0.35)",
    ma20: "#d97706",
    ma60: "#4f46e5",
    grid: "#eef2f6",
    axisText: "#6b7280",
    crosshair: "#94a3b8",
    foreign: "#e11d48",
    trust: "#2563eb",
    dealer: "#7c3aed",
    zeroLine: "#94a3b8",
  };

  function fmtNum(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    return Number(v).toLocaleString("zh-TW", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtSignedLots(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    const n = Math.round(Number(v));
    const sign = n > 0 ? "+" : "";
    return `${sign}${n.toLocaleString("zh-TW")}`;
  }

  function setupCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const width = Math.max(300, Math.floor(rect.width));
    const height = Math.max(180, Math.floor(rect.height));
    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, width, height };
  }

  class KlineChart {
    constructor(canvas, readoutEl) {
      this.canvas = canvas;
      this.readoutEl = readoutEl;
      this.candles = [];
      this.exEventsByDate = {};
      this.modeLabel = "";
      this.hoverIdx = -1;
      this._bindEvents();
    }

    setData(candles, options = {}) {
      this.candles = candles || [];
      this.modeLabel = options.modeLabel || "";
      this.exEventsByDate = {};
      for (const ev of options.exEvents || []) {
        if (ev && ev.date) this.exEventsByDate[ev.date] = ev;
      }
      this.hoverIdx = -1;
      this.render();
      this._updateReadout(this.candles.length - 1);
    }

    _bindEvents() {
      this.canvas.addEventListener("mousemove", (e) => {
        if (!this.candles.length) return;
        const rect = this.canvas.getBoundingClientRect();
        const x = e.clientX - rect.left;
        const idx = this._xToIdx(x, rect.width);
        if (idx !== this.hoverIdx) {
          this.hoverIdx = idx;
          this.render();
          this._updateReadout(idx);
        }
      });

      this.canvas.addEventListener("mouseleave", () => {
        if (this.hoverIdx !== -1) {
          this.hoverIdx = -1;
          this.render();
          this._updateReadout(this.candles.length - 1);
        }
      });

      if (typeof ResizeObserver !== "undefined") {
        this._ro = new ResizeObserver(() => {
          if (this.candles.length) this.render();
        });
        this._ro.observe(this.canvas.parentElement);
      }
    }

    _getPad() {
      return { top: 24, right: 64, bottom: 26, left: 22 };
    }

    _xToIdx(x, width) {
      const pad = this._getPad();
      const plotW = width - pad.left - pad.right;
      const n = this.candles.length;
      if (n <= 1 || plotW <= 0) return 0;
      const step = plotW / n;
      const idx = Math.floor((x - pad.left) / step);
      return Math.max(0, Math.min(n - 1, idx));
    }

    _updateReadout(idx) {
      if (!this.readoutEl) return;
      if (!this.candles.length || idx < 0 || idx >= this.candles.length) {
        this.readoutEl.textContent = "目前無近半年 K 線資料";
        return;
      }
      const c = this.candles[idx];
      const cls = c.spread > 0 ? "text-up" : c.spread < 0 ? "text-down" : "text-flat";
      const sign = c.spread > 0 ? "+" : "";
      const exEv = this.exEventsByDate[c.date];
      const parts = [
        `<span><strong>${c.date}</strong>${this.modeLabel ? ` (${this.modeLabel})` : ""}</span>`,
        `<span>開 ${fmtNum(c.open)}</span>`,
        `<span>高 ${fmtNum(c.high)}</span>`,
        `<span>低 ${fmtNum(c.low)}</span>`,
        `<span class="${cls}">收 <strong>${fmtNum(c.close)}</strong> (${sign}${fmtNum(c.spread)})</span>`,
        `<span>量 ${Math.round(c.volume_lots).toLocaleString("zh-TW")} 張</span>`,
        `<span style="color:${COLORS.ma20}">MA20 ${c.ma20 !== null ? fmtNum(c.ma20) : "—"}</span>`,
        `<span style="color:${COLORS.ma60}">MA60 ${c.ma60 !== null ? fmtNum(c.ma60) : "—"}</span>`,
      ];
      if (exEv) {
        parts.push(
          `<span style="color:#b45309;font-weight:600">除權息日（${exEv.kind || "息"} ${Number(exEv.dividend || 0).toLocaleString("zh-TW", { maximumFractionDigits: 3 })} 元）</span>`
        );
      }
      this.readoutEl.innerHTML = parts.join("");
    }

    render() {
      const { ctx, width, height } = setupCanvas(this.canvas);
      ctx.clearRect(0, 0, width, height);

      const data = this.candles;
      if (!data.length) {
        ctx.fillStyle = COLORS.axisText;
        ctx.font = "13px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("暫無近半年 K 線資料", width / 2, height / 2);
        return;
      }

      const pad = this._getPad();
      const plotW = width - pad.left - pad.right;
      const totalPlotH = height - pad.top - pad.bottom;
      const priceH = Math.floor(totalPlotH * 0.72);
      const gapH = 14;
      const volTop = pad.top + priceH + gapH;
      const volH = totalPlotH - priceH - gapH;

      let minP = Infinity;
      let maxP = -Infinity;
      let maxV = 0;
      for (const c of data) {
        minP = Math.min(minP, c.low);
        maxP = Math.max(maxP, c.high);
        if (c.ma20 !== null) {
          minP = Math.min(minP, c.ma20);
          maxP = Math.max(maxP, c.ma20);
        }
        if (c.ma60 !== null) {
          minP = Math.min(minP, c.ma60);
          maxP = Math.max(maxP, c.ma60);
        }
        maxV = Math.max(maxV, c.volume_lots || 0);
      }

      const rangeP = maxP - minP || 1;
      minP -= rangeP * 0.06;
      maxP += rangeP * 0.06;
      if (maxV <= 0) maxV = 1;

      const yPrice = (p) => pad.top + ((maxP - p) / (maxP - minP)) * priceH;
      const n = data.length;
      const step = plotW / n;
      const candleW = Math.max(2, Math.min(10, step * 0.64));

      // Horizontal price grid & right labels
      ctx.strokeStyle = COLORS.grid;
      ctx.lineWidth = 1;
      ctx.fillStyle = COLORS.axisText;
      ctx.font = '11px "JetBrains Mono", monospace';
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";

      const gridLines = 5;
      for (let i = 0; i <= gridLines; i++) {
        const ratio = i / gridLines;
        const y = Math.round(pad.top + ratio * priceH) + 0.5;
        const val = maxP - ratio * (maxP - minP);
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();
        ctx.fillText(fmtNum(val, val >= 1000 ? 0 : 2), pad.left + plotW + 6, y);
      }

      // Divider between price & volume
      ctx.strokeStyle = "#e5e7eb";
      ctx.beginPath();
      ctx.moveTo(pad.left, volTop - 4.5);
      ctx.lineTo(pad.left + plotW, volTop - 4.5);
      ctx.stroke();

      // Volume max label
      ctx.fillStyle = COLORS.axisText;
      ctx.fillText(
        maxV >= 10000 ? `${(maxV / 10000).toFixed(1)}萬張` : `${Math.round(maxV)}張`,
        pad.left + plotW + 6,
        volTop + 6
      );

      // X-axis date ticks (approx 6 ticks)
      const tickCount = Math.min(6, n);
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let t = 0; t < tickCount; t++) {
        const idx = Math.min(n - 1, Math.round((t * (n - 1)) / Math.max(1, tickCount - 1)));
        const cx = pad.left + (idx + 0.5) * step;
        const label = data[idx].date.slice(5); // MM-DD
        ctx.fillStyle = COLORS.axisText;
        ctx.fillText(label, cx, height - pad.bottom + 8);
      }

      // Draw volume bars + candlesticks
      for (let i = 0; i < n; i++) {
        const c = data[i];
        const cx = pad.left + (i + 0.5) * step;
        const isUp = c.close >= c.open;
        const color = isUp ? COLORS.up : COLORS.down;

        // Volume bar
        const vh = Math.max(1, ((c.volume_lots || 0) / maxV) * (volH - 2));
        ctx.fillStyle = isUp ? COLORS.upSoft : COLORS.downSoft;
        ctx.fillRect(cx - candleW / 2, volTop + volH - vh, candleW, vh);

        // Candle wick
        const yHi = yPrice(c.high);
        const yLo = yPrice(c.low);
        const yOp = yPrice(c.open);
        const yCl = yPrice(c.close);

        ctx.strokeStyle = color;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(Math.round(cx) + 0.5, yHi);
        ctx.lineTo(Math.round(cx) + 0.5, yLo);
        ctx.stroke();

        // Candle body
        const topY = Math.min(yOp, yCl);
        const bodyH = Math.max(1.5, Math.abs(yCl - yOp));
        ctx.fillStyle = color;
        ctx.fillRect(cx - candleW / 2, topY, candleW, bodyH);
      }

      // Draw MA20 and MA60 lines
      const drawMA = (key, color) => {
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        let started = false;
        for (let i = 0; i < n; i++) {
          const v = data[i][key];
          if (v === null || v === undefined) continue;
          const cx = pad.left + (i + 0.5) * step;
          const cy = yPrice(v);
          if (!started) {
            ctx.moveTo(cx, cy);
            started = true;
          } else {
            ctx.lineTo(cx, cy);
          }
        }
        ctx.stroke();
      };

      drawMA("ma20", COLORS.ma20);
      drawMA("ma60", COLORS.ma60);

      // Draw ex-dividend / ex-right vertical lines with date & amount pills on original K-line
      if (Object.keys(this.exEventsByDate).length > 0) {
        const placedBoxes = [];
        ctx.font = '600 10.5px "Noto Sans TC", "JetBrains Mono", sans-serif';
        for (let i = 0; i < n; i++) {
          const ev = this.exEventsByDate[data[i].date];
          if (!ev) continue;
          const cx = Math.round(pad.left + (i + 0.5) * step) + 0.5;
          ctx.save();
          ctx.strokeStyle = "rgba(217, 119, 6, 0.55)";
          ctx.lineWidth = 1;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          ctx.moveTo(cx, pad.top);
          ctx.lineTo(cx, pad.top + priceH);
          ctx.stroke();
          ctx.restore();

          const shortDate = ev.date.slice(5).replace("-", "/");
          const shortKind = String(ev.kind || "息").replace("除", "");
          const amtStr = Number(ev.dividend || 0).toLocaleString("zh-TW", {
            maximumFractionDigits: 3,
          });
          const label = `${shortDate} ${shortKind}${amtStr}元`;
          const textW = ctx.measureText(label).width;
          const boxW = Math.ceil(textW) + 10;
          const boxH = 16;

          let bx = Math.round(cx - boxW / 2);
          bx = Math.max(pad.left, Math.min(pad.left + plotW - boxW, bx));
          let by = 4;
          for (const prev of placedBoxes) {
            if (!(bx + boxW + 4 < prev.x || bx > prev.x + prev.w + 4) && Math.abs(by - prev.y) < boxH + 2) {
              by = prev.y + boxH + 3;
            }
          }
          placedBoxes.push({ x: bx, y: by, w: boxW });

          ctx.fillStyle = "#fef3c7";
          ctx.strokeStyle = "#f59e0b";
          ctx.lineWidth = 1;
          ctx.fillRect(bx, by, boxW, boxH);
          ctx.strokeRect(bx, by, boxW, boxH);
          ctx.fillStyle = "#92400e";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(label, bx + boxW / 2, by + boxH / 2 + 0.5);
        }
      }

      // Hover crosshair
      if (this.hoverIdx >= 0 && this.hoverIdx < n) {
        const c = data[this.hoverIdx];
        const cx = Math.round(pad.left + (this.hoverIdx + 0.5) * step) + 0.5;
        const cy = Math.round(yPrice(c.close)) + 0.5;

        ctx.save();
        ctx.strokeStyle = COLORS.crosshair;
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(cx, pad.top);
        ctx.lineTo(cx, volTop + volH);
        ctx.moveTo(pad.left, cy);
        ctx.lineTo(pad.left + plotW, cy);
        ctx.stroke();
        ctx.restore();

        // Price pill on right axis
        ctx.fillStyle = "#1e3a5f";
        ctx.fillRect(pad.left + plotW + 2, cy - 9, pad.right - 4, 18);
        ctx.fillStyle = "#ffffff";
        ctx.font = '11px "JetBrains Mono", monospace';
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(fmtNum(c.close, c.close >= 1000 ? 0 : 2), pad.left + plotW + 6, cy);
      }
    }
  }

  class InstChart {
    constructor(canvas, readoutEl) {
      this.canvas = canvas;
      this.readoutEl = readoutEl;
      this.rows = [];
      this.mode = "grouped"; // "grouped" | "total"
      this.hoverIdx = -1;
      this._bindEvents();
    }

    setData(rows) {
      this.rows = rows || [];
      this.hoverIdx = -1;
      this.render();
      this._updateReadout(this.rows.length - 1);
    }

    setMode(mode) {
      this.mode = mode;
      this.render();
    }

    _bindEvents() {
      this.canvas.addEventListener("mousemove", (e) => {
        if (!this.rows.length) return;
        const rect = this.canvas.getBoundingClientRect();
        const x = e.clientX - rect.left;
        const idx = this._xToIdx(x, rect.width);
        if (idx !== this.hoverIdx) {
          this.hoverIdx = idx;
          this.render();
          this._updateReadout(idx);
        }
      });

      this.canvas.addEventListener("mouseleave", () => {
        if (this.hoverIdx !== -1) {
          this.hoverIdx = -1;
          this.render();
          this._updateReadout(this.rows.length - 1);
        }
      });

      if (typeof ResizeObserver !== "undefined") {
        this._ro = new ResizeObserver(() => {
          if (this.rows.length) this.render();
        });
        this._ro.observe(this.canvas.parentElement);
      }
    }

    _getPad() {
      return { top: 24, right: 64, bottom: 26, left: 22 };
    }

    _xToIdx(x, width) {
      const pad = this._getPad();
      const plotW = width - pad.left - pad.right;
      const n = this.rows.length;
      if (n <= 1 || plotW <= 0) return 0;
      const step = plotW / n;
      return Math.max(0, Math.min(n - 1, Math.floor((x - pad.left) / step)));
    }

    _updateReadout(idx) {
      if (!this.readoutEl) return;
      if (!this.rows.length || idx < 0 || idx >= this.rows.length) {
        this.readoutEl.textContent = "目前無三大法人買賣超資料";
        return;
      }
      const r = this.rows[idx];
      const cls = (v) => (v > 0 ? "text-up" : v < 0 ? "text-down" : "text-flat");
      this.readoutEl.innerHTML = [
        `<span><strong>${r.date}</strong></span>`,
        `<span class="${cls(r.foreign_lots)}">外資 ${fmtSignedLots(r.foreign_lots)} 張</span>`,
        `<span class="${cls(r.trust_lots)}">投信 ${fmtSignedLots(r.trust_lots)} 張</span>`,
        `<span class="${cls(r.dealer_lots)}">自營商 ${fmtSignedLots(r.dealer_lots)} 張</span>`,
        `<span class="${cls(r.total_lots)}"><strong>合計 ${fmtSignedLots(r.total_lots)} 張</strong></span>`,
      ].join("");
    }

    render() {
      const { ctx, width, height } = setupCanvas(this.canvas);
      ctx.clearRect(0, 0, width, height);

      const data = this.rows;
      if (!data.length) {
        ctx.fillStyle = COLORS.axisText;
        ctx.font = "13px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("暫無近 20 日三大法人買賣超資料", width / 2, height / 2);
        return;
      }

      const pad = this._getPad();
      const plotW = width - pad.left - pad.right;
      const plotH = height - pad.top - pad.bottom;

      // Inline top legend in grouped mode
      if (this.mode === "grouped") {
        const items = [
          { label: "外資", color: COLORS.foreign },
          { label: "投信", color: COLORS.trust },
          { label: "自營商", color: COLORS.dealer },
        ];
        let lx = pad.left;
        ctx.font = '11.5px "Noto Sans TC", sans-serif';
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        for (const it of items) {
          ctx.fillStyle = it.color;
          ctx.fillRect(lx, 6, 10, 10);
          ctx.fillStyle = "#4b5563";
          ctx.fillText(it.label, lx + 14, 11);
          lx += 62;
        }
      }

      let maxAbs = 10;
      for (const r of data) {
        if (this.mode === "total") {
          maxAbs = Math.max(maxAbs, Math.abs(r.total_lots));
        } else {
          maxAbs = Math.max(
            maxAbs,
            Math.abs(r.foreign_lots),
            Math.abs(r.trust_lots),
            Math.abs(r.dealer_lots)
          );
        }
      }
      maxAbs *= 1.12;

      const zeroY = pad.top + plotH / 2;
      const yVal = (v) => zeroY - (v / maxAbs) * (plotH / 2);

      // Grid lines (+max, +half, 0, -half, -max)
      ctx.font = '11px "JetBrains Mono", monospace';
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      const ticks = [maxAbs, maxAbs / 2, 0, -maxAbs / 2, -maxAbs];
      for (const tv of ticks) {
        const y = Math.round(yVal(tv)) + 0.5;
        ctx.strokeStyle = tv === 0 ? COLORS.zeroLine : COLORS.grid;
        ctx.lineWidth = tv === 0 ? 1.2 : 1;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();

        ctx.fillStyle = COLORS.axisText;
        const lbl =
          tv === 0
            ? "0"
            : Math.abs(tv) >= 10000
            ? `${tv > 0 ? "+" : ""}${(tv / 10000).toFixed(1)}萬`
            : `${tv > 0 ? "+" : ""}${Math.round(tv)}`;
        ctx.fillText(lbl, pad.left + plotW + 6, y);
      }

      const n = data.length;
      const step = plotW / n;

      // Hover band
      if (this.hoverIdx >= 0 && this.hoverIdx < n) {
        ctx.fillStyle = "rgba(30, 58, 95, 0.06)";
        ctx.fillRect(pad.left + this.hoverIdx * step, pad.top, step, plotH);
      }

      // Draw bars
      for (let i = 0; i < n; i++) {
        const r = data[i];
        const x0 = pad.left + i * step;

        if (this.mode === "total") {
          const bw = Math.max(4, Math.min(22, step * 0.58));
          const bx = x0 + (step - bw) / 2;
          const y = yVal(r.total_lots);
          ctx.fillStyle = r.total_lots >= 0 ? COLORS.up : COLORS.down;
          const top = Math.min(y, zeroY);
          const h = Math.max(1, Math.abs(y - zeroY));
          ctx.fillRect(bx, top, bw, h);
        } else {
          const groupW = Math.min(28, step * 0.78);
          const bw = Math.max(2, (groupW - 2) / 3);
          const startX = x0 + (step - groupW) / 2;
          const series = [
            { val: r.foreign_lots, color: COLORS.foreign },
            { val: r.trust_lots, color: COLORS.trust },
            { val: r.dealer_lots, color: COLORS.dealer },
          ];
          series.forEach((s, si) => {
            const y = yVal(s.val);
            const top = Math.min(y, zeroY);
            const h = Math.max(1, Math.abs(y - zeroY));
            ctx.fillStyle = s.color;
            ctx.fillRect(startX + si * (bw + 1), top, bw, h);
          });
        }

        // X labels (every ~3-4 days)
        const skip = Math.max(1, Math.ceil(n / 6));
        if (i % skip === 0 || i === n - 1) {
          ctx.fillStyle = COLORS.axisText;
          ctx.font = '11px "JetBrains Mono", monospace';
          ctx.textAlign = "center";
          ctx.textBaseline = "top";
          ctx.fillText(r.date.slice(5), x0 + step / 2, height - pad.bottom + 7);
        }
      }
    }
  }

  global.TWCharts = { KlineChart, InstChart };
})(window);
