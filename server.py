#!/usr/bin/env python3
"""台股選股小幫手 — Local Web Server & 15:00 Post-Market Auto-Sync Scheduler.

Pure Python 3 standard library backend serving:
  - Static frontend (./static)
  - REST API (/api/*) backed by SQLite + live TWSE / FinMind public data
  - Trading-day 15:00 (Asia/Taipei, UTC+8) automatic post-market refresh scheduler
"""

import json
import mimetypes
import os
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import db
import data_fetcher

TW_TZ = timezone(timedelta(hours=8))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

_sync_lock = threading.Lock()
_sync_state = {
    "is_syncing": False,
    "last_error": None,
    "last_trigger": None,
}


def compute_next_scheduled_sync(now: datetime = None) -> str:
    """Compute next weekday (Mon-Fri) 15:00 Asia/Taipei."""
    now = now or datetime.now(TW_TZ)
    candidate = now.replace(hour=15, minute=0, second=0, microsecond=0)
    if now >= candidate:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:  # Sat=5, Sun=6
        candidate += timedelta(days=1)
    return candidate.strftime("%Y-%m-%d %H:%M (GMT+8)")


def run_sync(reason: str = "manual"):
    if not _sync_lock.acquire(blocking=False):
        return False, "正在更新資料中，請稍候"
    _sync_state["is_syncing"] = True
    _sync_state["last_error"] = None
    _sync_state["last_trigger"] = reason
    try:
        print(f"[{datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')}] Starting market sync ({reason})...", flush=True)
        info = data_fetcher.sync_all_market_data()
        print(
            f"[{datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')}] Sync complete: "
            f"market_date={info['market_date']}, stocks={info['stock_count']}, "
            f"duration={info['duration_sec']}s",
            flush=True,
        )
        return True, info
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        _sync_state["last_error"] = err_msg
        print(f"[{datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')}] Sync failed: {err_msg}", flush=True)
        return False, err_msg
    finally:
        _sync_state["is_syncing"] = False
        _sync_lock.release()


def scheduler_loop():
    """Run every trading day (Mon-Fri) at 15:00 Asia/Taipei, with a 15:15 safety check."""
    last_primary_date = None
    last_retry_date = None
    while True:
        try:
            now = datetime.now(TW_TZ)
            today_str = now.strftime("%Y-%m-%d")
            is_weekday = now.weekday() < 5

            if is_weekday:
                # Primary 15:00 post-market sync
                if now.hour == 15 and now.minute >= 0 and last_primary_date != today_str:
                    sync_info = db.get_meta("sync_info") or {}
                    last_sync_at = sync_info.get("last_sync_at", "")
                    already_synced_after_15 = (
                        last_sync_at.startswith(today_str)
                        and last_sync_at[11:16] >= "15:00"
                    )
                    if not already_synced_after_15:
                        last_primary_date = today_str
                        run_sync("scheduled_15:00")
                    else:
                        last_primary_date = today_str

                # Secondary 15:15 check if TWSE hadn't published today's date yet at 15:00
                if now.hour == 15 and now.minute >= 15 and last_retry_date != today_str:
                    sync_info = db.get_meta("sync_info") or {}
                    if sync_info.get("market_date") != today_str:
                        last_retry_date = today_str
                        run_sync("scheduled_15:15_check")
                    else:
                        last_retry_date = today_str
        except Exception as e:
            print(f"[Scheduler] error: {e}", flush=True)
        time.sleep(30)


def ensure_fresh_market_data():
    """For serverless cold starts or post-15:00 trading days, sync synchronously if cache is empty or stale."""
    db.init_db()
    total_cnt, _ = db.get_stock_count()
    tpex_cnt, _ = db.get_stock_count("TPEx")
    sync_info = db.get_meta("sync_info") or {}
    now = datetime.now(TW_TZ)
    today_str = now.strftime("%Y-%m-%d")

    needs_sync = False
    if total_cnt == 0 or tpex_cnt == 0:
        needs_sync = True
    elif now.weekday() < 5 and now.hour >= 15 and sync_info.get("market_date") != today_str:
        last_sync_at = sync_info.get("last_sync_at") or ""
        try:
            last_dt = datetime.strptime(last_sync_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TW_TZ)
            # Retry at most every 15 minutes after 15:00 if TWSE hasn't posted today yet
            if (now - last_dt).total_seconds() >= 900:
                needs_sync = True
        except Exception:
            needs_sync = True

    if needs_sync:
        if _sync_lock.acquire(blocking=False):
            _sync_lock.release()
            run_sync("serverless_auto")
        else:
            # Another concurrent request is already syncing; wait up to 35s for it to finish
            if _sync_lock.acquire(timeout=35):
                _sync_lock.release()


class AppHandler(BaseHTTPRequestHandler):
    def _get_client_watchlist_codes(self):
        """Read optional client-managed watchlist codes from X-Watchlist-Codes header (used on Vercel)."""
        raw = self.headers.get("X-Watchlist-Codes")
        if raw is None:
            return None
        if raw.strip() == "":
            return []
        return [c.strip().upper() for c in raw.split(",") if c.strip()]
    def log_message(self, fmt, *args):
        # Compact access log
        sys.stdout.write(f"[HTTP] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status_code: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        safe_path = os.path.normpath(os.path.join(STATIC_DIR, rel_path))
        if not safe_path.startswith(STATIC_DIR) or not os.path.isfile(safe_path):
            self.send_error(404, "Not Found")
            return
        ctype, _ = mimetypes.guess_type(safe_path)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        with open(safe_path, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/overview":
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            taiex = db.get_meta("taiex")
            sync_info = db.get_meta("sync_info") or {}
            client_codes = self._get_client_watchlist_codes()
            if not _sync_state["is_syncing"]:
                data_fetcher.ensure_watchlist_ma60(client_codes)
            watchlist = (
                db.get_stocks_by_codes(client_codes)
                if client_codes is not None
                else db.get_watchlist_stocks()
            )
            total_cnt, listed_cnt = db.get_stock_count()
            self._send_json(
                200,
                {
                    "taiex": taiex,
                    "watchlist": watchlist,
                    "counts": {"total": total_cnt, "listed_stocks": listed_cnt},
                    "sync": {
                        **sync_info,
                        "is_syncing": _sync_state["is_syncing"],
                        "last_error": _sync_state["last_error"],
                        "next_scheduled_sync": compute_next_scheduled_sync(),
                        "schedule_label": "每個交易日 15:00 盤後自動更新",
                    },
                },
            )
            return

        if path == "/api/search":
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            q = (qs.get("q") or [""])[0]
            limit = int((qs.get("limit") or ["18"])[0])
            items = db.search_stocks(q, limit=min(max(limit, 1), 50))
            self._send_json(200, {"items": items})
            return

        if path.startswith("/api/stock/"):
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            code = urllib.parse.unquote(path[len("/api/stock/"):]).strip()
            force = (qs.get("refresh") or ["0"])[0] == "1"
            if not code:
                self._send_json(400, {"error": "請輸入股號或名稱"})
                return
            # Allow searching by stock name directly if user submitted a name
            basic = db.get_stock_basic(code)
            if not basic:
                matches = db.search_stocks(code, limit=1)
                if matches:
                    code = matches[0]["code"]
            try:
                detail, err = data_fetcher.fetch_stock_detail(code, force_refresh=force)
                if err:
                    self._send_json(404, {"error": err})
                    return
                client_codes = self._get_client_watchlist_codes()
                wl_codes = (
                    set(client_codes)
                    if client_codes is not None
                    else {w["code"] for w in db.get_watchlist_stocks()}
                )
                detail["in_watchlist"] = detail["basic"]["code"] in wl_codes
                self._send_json(200, detail)
            except Exception as e:
                self._send_json(502, {"error": f"取得公開資料時發生錯誤：{e}"})
            return

        if path == "/api/screener":
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            filters = {k: v[0] for k, v in qs.items() if v}
            filters["include_etf"] = filters.get("include_etf") in ("1", "true", "True")
            market_filter = filters.get("market") or "ALL"
            client_codes = self._get_client_watchlist_codes()
            items = db.screen_stocks(filters, watchlist_codes=client_codes)
            sync_info = db.get_meta("sync_info") or {}
            total_cnt, listed_cnt = db.get_stock_count(market_filter)
            self._send_json(
                200,
                {
                    "items": items,
                    "matched_count": len(items),
                    "universe_count": total_cnt if filters["include_etf"] else listed_cnt,
                    "meta": {
                        "price_date": sync_info.get("market_date"),
                        "valuation_date": sync_info.get("valuation_date"),
                        "inst_latest_date": sync_info.get("inst_latest_date"),
                        "inst_dates_5d": sync_info.get("inst_dates_5d") or [],
                        "source": "臺灣證券交易所 (MI_INDEX / BWIBBU_d / T86) & 證券櫃檯買賣中心 (TPEx)",
                    },
                },
            )
            return

        if path == "/api/dividends":
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            force = (qs.get("refresh") or ["0"])[0] == "1"
            client_codes = self._get_client_watchlist_codes()
            wl = (
                db.get_stocks_by_codes(client_codes)
                if client_codes is not None
                else db.get_watchlist_stocks()
            )
            etfs = [w for w in wl if w.get("is_etf") or str(w.get("code", "")).startswith("00")]
            try:
                cal = data_fetcher.fetch_etf_dividend_calendar(etfs, force=force)
                self._send_json(200, cal)
            except Exception as e:
                self._send_json(502, {"error": f"取得 ETF 配息資料時發生錯誤：{e}"})
            return

        if path == "/api/sync":
            # Allow GET /api/sync for Vercel Cron (15:00 GMT+8 trading days)
            ok, res = run_sync("cron_or_get")
            if ok:
                self._send_json(200, {"ok": True, "sync": res})
            else:
                self._send_json(500 if not _sync_state["is_syncing"] else 409, {"ok": False, "error": res})
            return

        if path == "/api/health":
            self._send_json(200, {"status": "ok", "is_syncing": _sync_state["is_syncing"]})
            return

        self._serve_static(path)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/watchlist":
            if db.IS_VERCEL:
                ensure_fresh_market_data()
            body = self._read_json_body()
            query = str(body.get("code") or "").strip()
            if not query:
                self._send_json(400, {"error": "請提供股票代號或名稱"})
                return
            basic = db.get_stock_basic(query)
            if not basic:
                matches = db.search_stocks(query, limit=1)
                if matches:
                    query = matches[0]["code"]
            added, err = db.add_to_watchlist(query)
            if err:
                self._send_json(404, {"error": err})
                return
            # Enrich newly added stock with MA60 (and ETF trailing yield if needed)
            st = db.get_stock_basic(added["code"])
            if st and st.get("close_price"):
                changed = False
                if st.get("is_etf") and st.get("dividend_yield") is None:
                    est_y = data_fetcher.fetch_etf_trailing_yield(st["code"], st["close_price"])
                    if est_y is not None:
                        st["dividend_yield"] = est_y
                        st["valuation_date"] = st.get("price_date")
                        changed = True
                if st.get("ma60") is None:
                    ma60_val = data_fetcher.fetch_stock_ma60(st["code"])
                    if ma60_val is not None:
                        st["ma60"] = ma60_val
                        changed = True
                if changed:
                    db.save_stocks_snapshot([st])
            self._send_json(200, {"added": added, "watchlist": db.get_watchlist_stocks()})
            return

        if path == "/api/watchlist/reset":
            db.reset_default_watchlist()
            self._send_json(200, {"watchlist": db.get_watchlist_stocks()})
            return

        if path == "/api/sync":
            ok, res = run_sync("manual")
            if ok:
                self._send_json(200, {"ok": True, "sync": res})
            else:
                self._send_json(500 if not _sync_state["is_syncing"] else 409, {"ok": False, "error": res})
            return

        self._send_json(404, {"error": "Unknown endpoint"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/watchlist/"):
            code = urllib.parse.unquote(path[len("/api/watchlist/"):]).strip()
            removed = db.remove_from_watchlist(code)
            self._send_json(
                200,
                {"removed": removed, "code": code, "watchlist": db.get_watchlist_stocks()},
            )
            return

        self._send_json(404, {"error": "Unknown endpoint"})


def main():
    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "127.0.0.1")

    db.init_db()

    # Check if we need an initial sync on startup (including first-time TPEx OTC backfill)
    total_cnt, _ = db.get_stock_count()
    tpex_cnt, _ = db.get_stock_count("TPEx")
    sync_info = db.get_meta("sync_info") or {}
    now = datetime.now(TW_TZ)
    today_str = now.strftime("%Y-%m-%d")
    needs_initial = total_cnt == 0 or tpex_cnt == 0 or (
        now.weekday() < 5
        and now.hour >= 15
        and sync_info.get("market_date") != today_str
    )

    if needs_initial:
        threading.Thread(target=run_sync, args=("startup",), daemon=True).start()

    # Start 15:00 trading-day auto-update scheduler thread
    threading.Thread(target=scheduler_loop, daemon=True).start()

    server = ThreadingHTTPServer((host, port), AppHandler)
    print(f"台股選股小幫手 已啟動：http://{host}:{port}", flush=True)
    print(f"排程狀態：每個交易日 15:00 自動更新（下次：{compute_next_scheduled_sync()}）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在關閉伺服器...", flush=True)
        server.shutdown()


if __name__ == "__main__":
    main()
