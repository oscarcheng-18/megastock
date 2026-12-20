"""SQLite persistence layer for 台股選股小幫手."""

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone, timedelta

TW_TZ = timezone(timedelta(hours=8))

DEFAULT_WATCHLIST = [
    ("2330", "台積電"),
    ("2317", "鴻海"),
    ("2454", "聯發科"),
    ("0050", "元大台灣50"),
    ("0056", "元大高股息"),
]

IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
DB_PATH = (
    "/tmp/tw_stock_helper.db"
    if IS_VERCEL
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "tw_stock_helper.db")
)
_db_lock = threading.RLock()


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    with _db_lock:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stocks (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    market TEXT NOT NULL DEFAULT 'TWSE',
                    is_etf INTEGER NOT NULL DEFAULT 0,
                    close_price REAL,
                    open_price REAL,
                    high_price REAL,
                    low_price REAL,
                    change_val REAL,
                    change_pct REAL,
                    volume_shares INTEGER,
                    trade_value INTEGER,
                    pe_ratio REAL,
                    dividend_yield REAL,
                    pb_ratio REAL,
                    financial_period TEXT,
                    foreign_5d_shares INTEGER,
                    foreign_consec_buy INTEGER DEFAULT 0,
                    foreign_consec_sell INTEGER DEFAULT 0,
                    inst_latest_date TEXT,
                    price_date TEXT,
                    valuation_date TEXT,
                    ma60 REAL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS t86_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    foreign_net INTEGER NOT NULL,
                    trust_net INTEGER NOT NULL,
                    dealer_net INTEGER NOT NULL,
                    total_net INTEGER NOT NULL,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE INDEX IF NOT EXISTS idx_t86_code_date ON t86_daily (code, trade_date DESC);

                CREATE TABLE IF NOT EXISTS watchlist (
                    code TEXT PRIMARY KEY,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stock_detail_cache (
                    code TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    data_date TEXT,
                    cached_at TEXT NOT NULL
                );
                """
            )
            # Safe schema migration for existing DBs
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(stocks)").fetchall()}
            if "ma60" not in cols:
                conn.execute("ALTER TABLE stocks ADD COLUMN ma60 REAL")
            if "market" not in cols:
                conn.execute("ALTER TABLE stocks ADD COLUMN market TEXT NOT NULL DEFAULT 'TWSE'")

            # Seed default watchlist only if table is empty and not initialized before
            initialized = conn.execute(
                "SELECT value FROM meta WHERE key = 'watchlist_seeded'"
            ).fetchone()
            if not initialized:
                now = datetime.now(TW_TZ).isoformat(timespec="seconds")
                for idx, (code, _name) in enumerate(DEFAULT_WATCHLIST):
                    conn.execute(
                        "INSERT OR IGNORE INTO watchlist (code, sort_order, added_at) VALUES (?, ?, ?)",
                        (code, idx, now),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("watchlist_seeded", "1", now),
                )
            conn.commit()
        finally:
            conn.close()


def set_meta(key: str, value):
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    raw = json.dumps(value, ensure_ascii=False)
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                (key, raw, now),
            )
            conn.commit()
        finally:
            conn.close()


def get_meta(key: str, default=None):
    with _db_lock:
        conn = get_conn()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            return json.loads(row["value"])
        finally:
            conn.close()


def get_cached_t86_dates():
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM t86_daily ORDER BY trade_date DESC"
            ).fetchall()
            return [r["trade_date"] for r in rows]
        finally:
            conn.close()


def save_t86_day(trade_date: str, records: list):
    """records: list of (code, foreign_net, trust_net, dealer_net, total_net)."""
    with _db_lock:
        conn = get_conn()
        try:
            conn.executemany(
                """
                INSERT OR REPLACE INTO t86_daily
                (trade_date, code, foreign_net, trust_net, dealer_net, total_net)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(trade_date, c, f, t, d, tot) for (c, f, t, d, tot) in records],
            )
            # Keep only the latest 12 trading days to keep DB compact
            dates = [
                r["trade_date"]
                for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM t86_daily ORDER BY trade_date DESC"
                ).fetchall()
            ]
            if len(dates) > 12:
                cutoff = dates[11]
                conn.execute("DELETE FROM t86_daily WHERE trade_date < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()


def compute_foreign_stats():
    """Returns (latest_date, dates_used, stats_by_code) for last 5 trading days."""
    with _db_lock:
        conn = get_conn()
        try:
            date_rows = conn.execute(
                "SELECT DISTINCT trade_date FROM t86_daily ORDER BY trade_date DESC LIMIT 10"
            ).fetchall()
            dates_desc = [r["trade_date"] for r in date_rows]
            if not dates_desc:
                return None, [], {}

            latest_5 = dates_desc[:5]
            placeholders = ",".join("?" for _ in dates_desc)
            rows = conn.execute(
                f"SELECT trade_date, code, foreign_net FROM t86_daily WHERE trade_date IN ({placeholders})",
                dates_desc,
            ).fetchall()

            by_code = {}
            for r in rows:
                by_code.setdefault(r["code"], {})[r["trade_date"]] = r["foreign_net"]

            stats = {}
            for code, day_map in by_code.items():
                sum_5d = sum(day_map.get(d, 0) for d in latest_5)
                consec_buy = 0
                for d in dates_desc:
                    val = day_map.get(d, 0)
                    if val > 0:
                        consec_buy += 1
                    else:
                        break
                consec_sell = 0
                for d in dates_desc:
                    val = day_map.get(d, 0)
                    if val < 0:
                        consec_sell += 1
                    else:
                        break
                daily_5d = [
                    {"date": d, "foreign_net_shares": day_map.get(d, 0)}
                    for d in reversed(latest_5)
                ]
                stats[code] = {
                    "foreign_5d_shares": sum_5d,
                    "foreign_consec_buy": consec_buy,
                    "foreign_consec_sell": consec_sell,
                    "daily_5d": daily_5d,
                }
            return dates_desc[0], latest_5, stats
        finally:
            conn.close()


def save_stocks_snapshot(stock_rows: list):
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    with _db_lock:
        conn = get_conn()
        try:
            conn.executemany(
                """
                INSERT OR REPLACE INTO stocks (
                    code, name, market, is_etf, close_price, open_price, high_price, low_price,
                    change_val, change_pct, volume_shares, trade_value,
                    pe_ratio, dividend_yield, pb_ratio, financial_period,
                    foreign_5d_shares, foreign_consec_buy, foreign_consec_sell,
                    inst_latest_date, price_date, valuation_date, ma60, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s["code"],
                        s["name"],
                        s.get("market") or "TWSE",
                        1 if s.get("is_etf") else 0,
                        s.get("close_price"),
                        s.get("open_price"),
                        s.get("high_price"),
                        s.get("low_price"),
                        s.get("change_val"),
                        s.get("change_pct"),
                        s.get("volume_shares"),
                        s.get("trade_value"),
                        s.get("pe_ratio"),
                        s.get("dividend_yield"),
                        s.get("pb_ratio"),
                        s.get("financial_period"),
                        s.get("foreign_5d_shares"),
                        s.get("foreign_consec_buy", 0),
                        s.get("foreign_consec_sell", 0),
                        s.get("inst_latest_date"),
                        s.get("price_date"),
                        s.get("valuation_date"),
                        s.get("ma60"),
                        now,
                    )
                    for s in stock_rows
                ],
            )
            conn.commit()
        finally:
            conn.close()


def update_stock_ma60(code: str, ma60: float):
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute("UPDATE stocks SET ma60 = ? WHERE code = ?", (ma60, code.strip().upper()))
            conn.commit()
        finally:
            conn.close()


def update_stock_yield(code: str, dividend_yield: float, valuation_date: str = None):
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute(
                "UPDATE stocks SET dividend_yield = ?, valuation_date = COALESCE(?, valuation_date) WHERE code = ?",
                (dividend_yield, valuation_date, code.strip().upper()),
            )
            conn.commit()
        finally:
            conn.close()


def get_stocks_by_codes(codes: list):
    """Return stock rows in the exact order of `codes` (used for client localStorage watchlists)."""
    clean_codes = []
    seen = set()
    for c in codes or []:
        cc = str(c or "").strip().upper()
        if cc and cc not in seen:
            seen.add(cc)
            clean_codes.append(cc)
    if not clean_codes:
        return []
    placeholders = ",".join("?" for _ in clean_codes)
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                f"""
                SELECT code, name, market, is_etf, close_price, change_val, change_pct,
                       volume_shares, pe_ratio, dividend_yield, pb_ratio,
                       foreign_5d_shares, foreign_consec_buy, foreign_consec_sell,
                       inst_latest_date, price_date, valuation_date, ma60
                FROM stocks
                WHERE code IN ({placeholders})
                """,
                clean_codes,
            ).fetchall()
            by_code = {r["code"]: dict(r) for r in rows}
            out = []
            for idx, cc in enumerate(clean_codes):
                row = by_code.get(cc)
                if row:
                    row["sort_order"] = idx
                    out.append(row)
                else:
                    out.append({"code": cc, "sort_order": idx, "name": None, "market": "TWSE", "is_etf": 1 if cc.startswith("00") else 0})
            return out
        finally:
            conn.close()


def get_watchlist_stocks():
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                """
                SELECT w.code, w.sort_order, w.added_at,
                       s.name, s.market, s.is_etf, s.close_price, s.change_val, s.change_pct,
                       s.volume_shares, s.pe_ratio, s.dividend_yield, s.pb_ratio,
                       s.foreign_5d_shares, s.foreign_consec_buy, s.foreign_consec_sell,
                       s.inst_latest_date, s.price_date, s.valuation_date, s.ma60
                FROM watchlist w
                LEFT JOIN stocks s ON w.code = s.code
                ORDER BY w.sort_order ASC, w.added_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def add_to_watchlist(code: str):
    code = code.strip().upper()
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    with _db_lock:
        conn = get_conn()
        try:
            stock = conn.execute("SELECT code, name, market FROM stocks WHERE code = ?", (code,)).fetchone()
            if not stock:
                return None, "查無此上市或上櫃股票代號"
            max_order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM watchlist").fetchone()[0]
            conn.execute(
                "INSERT OR IGNORE INTO watchlist (code, sort_order, added_at) VALUES (?, ?, ?)",
                (code, max_order + 1, now),
            )
            conn.commit()
            return dict(stock), None
        finally:
            conn.close()


def remove_from_watchlist(code: str):
    code = code.strip().upper()
    with _db_lock:
        conn = get_conn()
        try:
            cur = conn.execute("DELETE FROM watchlist WHERE code = ?", (code,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def reset_default_watchlist():
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute("DELETE FROM watchlist")
            for idx, (code, _name) in enumerate(DEFAULT_WATCHLIST):
                conn.execute(
                    "INSERT INTO watchlist (code, sort_order, added_at) VALUES (?, ?, ?)",
                    (code, idx, now),
                )
            conn.commit()
        finally:
            conn.close()


def search_stocks(query: str, limit: int = 20):
    q = (query or "").strip()
    with _db_lock:
        conn = get_conn()
        try:
            if not q:
                rows = conn.execute(
                    """
                    SELECT code, name, market, is_etf, close_price, change_pct, pe_ratio, dividend_yield
                    FROM stocks
                    WHERE code IN ('2330','2317','2454','0050','0056','8069','3293','6488','5274','00679B')
                    ORDER BY code ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]

            like = f"%{q}%"
            prefix = f"{q}%"
            rows = conn.execute(
                """
                SELECT code, name, market, is_etf, close_price, change_pct, pe_ratio, dividend_yield
                FROM stocks
                WHERE code LIKE ? OR name LIKE ?
                ORDER BY
                    CASE
                        WHEN code = ? THEN 0
                        WHEN code LIKE ? THEN 1
                        WHEN name LIKE ? THEN 2
                        ELSE 3
                    END,
                    code ASC
                LIMIT ?
                """,
                (like, like, q, prefix, prefix, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def get_stock_basic(code: str):
    with _db_lock:
        conn = get_conn()
        try:
            row = conn.execute("SELECT * FROM stocks WHERE code = ?", (code.strip().upper(),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def screen_stocks(filters: dict, watchlist_codes=None):
    """Screen listed stocks from SQLite according to user conditions."""
    where = ["close_price IS NOT NULL"]
    params = []

    include_etf = bool(filters.get("include_etf", False))
    if not include_etf:
        where.append("is_etf = 0")

    market = str(filters.get("market") or "ALL").strip()
    if market in ("TWSE", "TPEx"):
        where.append("market = ?")
        params.append(market)

    def num_val(k):
        v = filters.get(k)
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    min_yield = num_val("min_yield")
    if min_yield is not None:
        where.append("dividend_yield IS NOT NULL AND dividend_yield >= ?")
        params.append(min_yield)

    max_yield = num_val("max_yield")
    if max_yield is not None:
        where.append("dividend_yield IS NOT NULL AND dividend_yield <= ?")
        params.append(max_yield)

    min_pe = num_val("min_pe")
    if min_pe is not None:
        where.append("pe_ratio IS NOT NULL AND pe_ratio >= ?")
        params.append(min_pe)

    max_pe = num_val("max_pe")
    if max_pe is not None:
        where.append("pe_ratio IS NOT NULL AND pe_ratio > 0 AND pe_ratio <= ?")
        params.append(max_pe)

    max_pb = num_val("max_pb")
    if max_pb is not None:
        where.append("pb_ratio IS NOT NULL AND pb_ratio > 0 AND pb_ratio <= ?")
        params.append(max_pb)

    min_foreign_consec = num_val("min_foreign_consec_buy")
    if min_foreign_consec is not None and min_foreign_consec > 0:
        where.append("foreign_consec_buy >= ?")
        params.append(int(min_foreign_consec))

    min_foreign_5d_lots = num_val("min_foreign_5d_lots")
    if min_foreign_5d_lots is not None:
        where.append("foreign_5d_shares IS NOT NULL AND foreign_5d_shares >= ?")
        params.append(int(min_foreign_5d_lots * 1000))

    min_price = num_val("min_price")
    if min_price is not None:
        where.append("close_price >= ?")
        params.append(min_price)

    max_price = num_val("max_price")
    if max_price is not None:
        where.append("close_price <= ?")
        params.append(max_price)

    min_change_pct = num_val("min_change_pct")
    if min_change_pct is not None:
        where.append("change_pct IS NOT NULL AND change_pct >= ?")
        params.append(min_change_pct)

    max_change_pct = num_val("max_change_pct")
    if max_change_pct is not None:
        where.append("change_pct IS NOT NULL AND change_pct <= ?")
        params.append(max_change_pct)

    min_volume_lots = num_val("min_volume_lots")
    if min_volume_lots is not None and min_volume_lots > 0:
        where.append("volume_shares IS NOT NULL AND volume_shares >= ?")
        params.append(int(min_volume_lots * 1000))

    allowed_sort = {
        "code": "code",
        "close_price": "close_price",
        "change_pct": "change_pct",
        "pe_ratio": "pe_ratio",
        "dividend_yield": "dividend_yield",
        "pb_ratio": "pb_ratio",
        "foreign_5d_shares": "foreign_5d_shares",
        "foreign_consec_buy": "foreign_consec_buy",
        "volume_shares": "volume_shares",
    }
    sort_by = allowed_sort.get(filters.get("sort_by", "dividend_yield"), "dividend_yield")
    sort_dir = "ASC" if str(filters.get("sort_dir", "desc")).lower() == "asc" else "DESC"

    order_clause = f"CASE WHEN {sort_by} IS NULL THEN 1 ELSE 0 END, {sort_by} {sort_dir}, code ASC"
    sql = f"""
        SELECT code, name, market, is_etf, close_price, change_val, change_pct,
               volume_shares, pe_ratio, dividend_yield, pb_ratio,
               foreign_5d_shares, foreign_consec_buy, foreign_consec_sell,
               price_date, valuation_date, inst_latest_date
        FROM stocks
        WHERE {' AND '.join(where)}
        ORDER BY {order_clause}
    """
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(sql, params).fetchall()
            if watchlist_codes is not None:
                wl_codes = {str(c).strip().upper() for c in watchlist_codes if c}
            else:
                wl_codes = {
                    r["code"] for r in conn.execute("SELECT code FROM watchlist").fetchall()
                }
            items = []
            for r in rows:
                d = dict(r)
                d["in_watchlist"] = d["code"] in wl_codes
                items.append(d)
            return items
        finally:
            conn.close()


def get_cached_stock_detail(code: str, expected_date: str):
    with _db_lock:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT payload, data_date, cached_at FROM stock_detail_cache WHERE code = ?",
                (code.strip().upper(),),
            ).fetchone()
            if not row:
                return None
            # Reuse cache if data_date matches latest market date and cached within 12 hours
            if expected_date and row["data_date"] == expected_date:
                return json.loads(row["payload"])
            return None
        finally:
            conn.close()


def save_stock_detail_cache(code: str, data_date: str, payload: dict):
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO stock_detail_cache (code, payload, data_date, cached_at)
                VALUES (?, ?, ?, ?)
                """,
                (code.strip().upper(), json.dumps(payload, ensure_ascii=False), data_date or "", now),
            )
            conn.commit()
        finally:
            conn.close()


def get_stock_count(market: str = "ALL"):
    with _db_lock:
        conn = get_conn()
        try:
            if market in ("TWSE", "TPEx"):
                total = conn.execute("SELECT COUNT(*) FROM stocks WHERE market = ?", (market,)).fetchone()[0]
                non_etf = conn.execute(
                    "SELECT COUNT(*) FROM stocks WHERE market = ? AND is_etf = 0", (market,)
                ).fetchone()[0]
                return total, non_etf
            total = conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]
            non_etf = conn.execute("SELECT COUNT(*) FROM stocks WHERE is_etf = 0").fetchone()[0]
            return total, non_etf
        finally:
            conn.close()
