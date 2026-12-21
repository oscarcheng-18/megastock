"""Live public data fetcher for TWSE and FinMind APIs.

Strictly informational: organizes publicly available market data only.
No investment advice, no brokerage connectivity, no order execution.
"""

import concurrent.futures
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, date, timedelta, timezone
from email.utils import parsedate_to_datetime

import db

TW_TZ = timezone(timedelta(hours=8))
SSL_CTX = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}


def _http_get_json(url: str, timeout: int = 18, retries: int = 2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    raise last_err


def _parse_float(val):
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("--", "-", "N/A", "除權", "除息", "X", ""):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(val):
    f = _parse_float(val)
    return int(round(f)) if f is not None else None


def _parse_sign(val) -> int:
    s = str(val or "")
    if "+" in s:
        return 1
    if "-" in s:
        return -1
    return 0


def _fmt_twse_date(yyyymmdd: str) -> str:
    s = re.sub(r"[^0-9]", "", str(yyyymmdd or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) == 7:
        # ROC year e.g. 1151218
        year = int(s[:3]) + 1911
        return f"{year:04d}-{s[3:5]}-{s[5:7]}"
    return s


def _quarter_label(iso_date: str) -> str:
    try:
        y, m, _ = iso_date.split("-")
        q = (int(m) - 1) // 3 + 1
        return f"{y} Q{q}"
    except Exception:
        return iso_date


def fetch_twse_mi_index():
    """Fetch TWSE daily market index & all listed stocks closing prices."""
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999"
    data = _http_get_json(url, timeout=22)
    if data.get("stat") != "OK":
        raise RuntimeError(f"TWSE MI_INDEX status: {data.get('stat')}")

    raw_date = data.get("date", "")
    iso_date = _fmt_twse_date(raw_date)
    tables = data.get("tables", [])

    # 1. TAIEX from table 0
    taiex = {
        "name": "發行量加權股價指數 (TAIEX)",
        "date": iso_date,
        "close": None,
        "change": None,
        "change_pct": None,
        "trade_value_billion": None,
        "up_count": None,
        "down_count": None,
        "unchanged_count": None,
        "source": "臺灣證券交易所 (MI_INDEX)",
    }

    for t in tables:
        title = str(t.get("title") or "")
        rows = t.get("data") or []
        if "價格指數" in title and "臺灣證券交易所" in title:
            for r in rows:
                if r and "發行量加權股價指數" in str(r[0]):
                    close = _parse_float(r[1])
                    sign = _parse_sign(r[2])
                    pts = _parse_float(r[3])
                    pct = _parse_float(r[4])
                    if pts is not None and sign < 0:
                        pts = -abs(pts)
                    if pct is not None and sign < 0:
                        pct = -abs(pct)
                    taiex["close"] = close
                    taiex["change"] = pts
                    taiex["change_pct"] = pct
                    break
        elif "大盤統計資訊" in title:
            for r in rows:
                if r and ("總計" in str(r[0]) or "市場成交" in str(r[0])):
                    val = _parse_float(r[1])
                    if val:
                        taiex["trade_value_billion"] = round(val / 1e8, 2)
                        break
            if taiex["trade_value_billion"] is None and rows:
                # Fallback: row for 一般股票
                for r in rows:
                    if r and "一般股票" in str(r[0]):
                        val = _parse_float(r[1])
                        if val:
                            taiex["trade_value_billion"] = round(val / 1e8, 2)
                            break
        elif "漲跌證券數合計" in title:
            for r in rows:
                if not r or len(r) < 3:
                    continue
                label = str(r[0])
                # Format is often "628(20)" -> extract leading integer
                m = re.match(r"[\d,]+", str(r[2]).strip())
                cnt = int(m.group(0).replace(",", "")) if m else None
                if "上漲" in label:
                    taiex["up_count"] = cnt
                elif "下跌" in label:
                    taiex["down_count"] = cnt
                elif "持平" in label:
                    taiex["unchanged_count"] = cnt

    # 2. All listed securities from table with 每日收盤行情
    stocks = {}
    for t in tables:
        title = str(t.get("title") or "")
        rows = t.get("data") or []
        if "每日收盤行情" in title or len(rows) > 500:
            for r in rows:
                if not r or len(r) < 16:
                    continue
                code = str(r[0]).strip()
                name = str(r[1]).strip()
                if not code or not name:
                    continue
                vol = _parse_int(r[2])
                val = _parse_int(r[4])
                op = _parse_float(r[5])
                hi = _parse_float(r[6])
                lo = _parse_float(r[7])
                cl = _parse_float(r[8])
                sign = _parse_sign(r[9])
                diff = _parse_float(r[10])
                pe_mi = _parse_float(r[15])

                change_val = None
                change_pct = None
                if diff is not None:
                    change_val = -abs(diff) if sign < 0 else (abs(diff) if sign > 0 else 0.0)
                    if cl is not None:
                        prev = cl - change_val
                        if prev > 0:
                            change_pct = round((change_val / prev) * 100.0, 2)

                is_etf = code.startswith("00")
                stocks[code] = {
                    "code": code,
                    "name": name,
                    "market": "TWSE",
                    "is_etf": is_etf,
                    "close_price": cl,
                    "open_price": op,
                    "high_price": hi,
                    "low_price": lo,
                    "change_val": change_val,
                    "change_pct": change_pct,
                    "volume_shares": vol,
                    "trade_value": val,
                    "pe_ratio": pe_mi if (pe_mi is not None and pe_mi > 0) else None,
                    "dividend_yield": None,
                    "pb_ratio": None,
                    "financial_period": None,
                    "price_date": iso_date,
                    "valuation_date": None,
                }
            break

    return taiex, stocks, raw_date


def fetch_twse_bwibbu():
    """Fetch TWSE daily P/E, Dividend Yield, P/B for listed stocks."""
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json&selectType=ALL"
    data = _http_get_json(url, timeout=20)
    if data.get("stat") != "OK":
        raise RuntimeError(f"TWSE BWIBBU_d status: {data.get('stat')}")
    iso_date = _fmt_twse_date(data.get("date", ""))
    result = {}
    for r in data.get("data") or []:
        if not r or len(r) < 7:
            continue
        code = str(r[0]).strip()
        dy = _parse_float(r[3])
        pe = _parse_float(r[5])
        pb = _parse_float(r[6])
        period = str(r[7]).strip() if len(r) > 7 and r[7] is not None else None
        result[code] = {
            "dividend_yield": dy,
            "pe_ratio": pe,
            "pb_ratio": pb,
            "financial_period": period,
            "valuation_date": iso_date,
        }
    return iso_date, result


def fetch_twse_t86_for_date(yyyymmdd: str):
    """Fetch TWSE T86 three institutional investors net buy/sell for a specific date."""
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999&date={yyyymmdd}"
    data = _http_get_json(url, timeout=20, retries=1)
    if data.get("stat") != "OK" or not data.get("data"):
        return None, []
    iso_date = _fmt_twse_date(data.get("date", yyyymmdd))
    records = []
    for r in data["data"]:
        if not r or len(r) < 19:
            continue
        code = str(r[0]).strip()
        # 外陸資買賣超(不含外資自營商) idx 4 + 外資自營商買賣超 idx 7
        foreign_main = _parse_int(r[4]) or 0
        foreign_self = _parse_int(r[7]) or 0
        foreign_net = foreign_main + foreign_self
        trust_net = _parse_int(r[10]) or 0
        dealer_net = _parse_int(r[11]) or 0
        total_net = _parse_int(r[18]) or (foreign_net + trust_net + dealer_net)
        records.append((code, foreign_net, trust_net, dealer_net, total_net))
    return iso_date, records


def sync_recent_t86(latest_yyyymmdd: str, target_days: int = 6):
    """Ensure the latest `target_days` trading days of T86 are cached in SQLite."""
    cached = set(db.get_cached_t86_dates())
    try:
        cur_dt = datetime.strptime(latest_yyyymmdd, "%Y%m%d").date()
    except Exception:
        cur_dt = datetime.now(TW_TZ).date()

    valid_days = 0
    checked = 0
    fetched_new = 0

    while valid_days < target_days and checked < 20:
        checked += 1
        if cur_dt.weekday() >= 5:
            cur_dt -= timedelta(days=1)
            continue

        iso_str = cur_dt.strftime("%Y-%m-%d")
        ymd_str = cur_dt.strftime("%Y%m%d")

        if iso_str in cached:
            valid_days += 1
            cur_dt -= timedelta(days=1)
            continue

        try:
            got_date, recs = fetch_twse_t86_for_date(ymd_str)
            if got_date and recs:
                db.save_t86_day(got_date, recs)
                cached.add(got_date)
                valid_days += 1
                fetched_new += 1
            time.sleep(0.45)
        except Exception:
            time.sleep(0.6)

        cur_dt -= timedelta(days=1)

    return fetched_new


def fetch_etf_trailing_yield(code: str, close_price: float):
    """Estimate trailing 12M cash dividend yield for an ETF using FinMind DividendResult."""
    if not close_price or close_price <= 0:
        return None
    start = (datetime.now(TW_TZ).date() - timedelta(days=366)).strftime("%Y-%m-%d")
    url = (
        "https://api.finmindtrade.com/api/v4/data?"
        + urllib.parse.urlencode(
            {
                "dataset": "TaiwanStockDividendResult",
                "data_id": code,
                "start_date": start,
            }
        )
    )
    try:
        res = _http_get_json(url, timeout=12, retries=1)
        rows = res.get("data") or []
        total_div = 0.0
        for r in rows:
            val = _parse_float(r.get("stock_and_cache_dividend"))
            kind = str(r.get("stock_or_cache_dividend") or "")
            if val and ("息" in kind or kind == ""):
                total_div += val
        if total_div > 0:
            return round((total_div / close_price) * 100.0, 2)
    except Exception:
        pass
    return None


def fetch_stock_ma60(code: str):
    """Fetch latest 60-day simple moving average (MA60) from FinMind TaiwanStockPrice."""
    start = (datetime.now(TW_TZ).date() - timedelta(days=145)).strftime("%Y-%m-%d")
    url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
        {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": start}
    )
    try:
        res = _http_get_json(url, timeout=12, retries=1)
        rows = res.get("data") or []
        rows.sort(key=lambda x: x.get("date", ""))
        closes = [float(r["close"]) for r in rows if r.get("close") is not None]
        if len(closes) >= 60:
            return round(sum(closes[-60:]) / 60.0, 2)
    except Exception:
        pass
    return None


def ensure_watchlist_ma60(codes=None):
    """Populate missing MA60 (and ETF trailing yield) for the given or stored watchlist stocks."""
    wl = db.get_stocks_by_codes(codes) if codes is not None else db.get_watchlist_stocks()
    missing_ma = [w["code"] for w in wl if w.get("close_price") is not None and w.get("ma60") is None]
    missing_etf_y = [
        (w["code"], w["close_price"], w.get("price_date"))
        for w in wl
        if w.get("is_etf") and w.get("dividend_yield") is None and w.get("close_price")
    ]
    if missing_ma:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(missing_ma))) as pool:
            future_map = {pool.submit(fetch_stock_ma60, c): c for c in missing_ma}
            for fut in concurrent.futures.as_completed(future_map):
                code = future_map[fut]
                try:
                    val = fut.result()
                    if val is not None:
                        db.update_stock_ma60(code, val)
                except Exception:
                    pass
    if missing_etf_y:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(missing_etf_y))) as pool:
            future_map = {pool.submit(fetch_etf_trailing_yield, c, cp): (c, pd) for (c, cp, pd) in missing_etf_y}
            for fut in concurrent.futures.as_completed(future_map):
                code, pdate = future_map[fut]
                try:
                    val = fut.result()
                    if val is not None:
                        db.update_stock_yield(code, val, pdate)
                except Exception:
                    pass


def fetch_tpex_quotes(target_iso_date: str = None):
    """Fetch TPEx (OTC) daily closing quotes via fast non-warrant endpoint (~143 KB vs 5.2 MB)."""
    stocks = {}
    iso_date = None

    # Primary: fast non-warrant EW table (~143 KB, ~0.2s)
    if target_iso_date:
        try:
            slash = target_iso_date.replace("-", "/")
            url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={slash}&type=EW&response=json"
            data = _http_get_json(url, timeout=8, retries=0)
            if str(data.get("stat") or "").lower() == "ok":
                iso_date = _fmt_twse_date(data.get("date") or target_iso_date.replace("-", ""))
                tables = data.get("tables") or []
                rows = tables[0].get("data") if tables else []
                for r in rows or []:
                    if not r or len(r) < 9:
                        continue
                    code = str(r[0]).strip().upper()
                    name = str(r[1]).strip()
                    if not code or not name:
                        continue
                    is_etf = code.startswith("00")
                    is_normal = (len(code) == 4 and code.isdigit() and not is_etf)
                    if not (is_etf or is_normal):
                        continue
                    cl = _parse_float(r[2])
                    chg = _parse_float(r[3])
                    op = _parse_float(r[4])
                    hi = _parse_float(r[5])
                    lo = _parse_float(r[6])
                    vol = _parse_int(r[7])
                    val = _parse_int(r[8])
                    chg_pct = None
                    if cl is not None and chg is not None:
                        prev = cl - chg
                        if prev > 0:
                            chg_pct = round((chg / prev) * 100.0, 2)
                    stocks[code] = {
                        "code": code,
                        "name": name,
                        "market": "TPEx",
                        "is_etf": is_etf,
                        "close_price": cl,
                        "open_price": op,
                        "high_price": hi,
                        "low_price": lo,
                        "change_val": chg,
                        "change_pct": chg_pct,
                        "volume_shares": vol,
                        "trade_value": val,
                        "pe_ratio": None,
                        "dividend_yield": None,
                        "pb_ratio": None,
                        "financial_period": None,
                        "price_date": iso_date,
                        "valuation_date": None,
                    }
                if stocks:
                    return iso_date, stocks
        except Exception as e:
            print(f"[TPEx fast quotes fallback] {e}", flush=True)

    # Secondary fallback: TPEx OpenAPI mainboard daily close quotes
    url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    rows = _http_get_json(url, timeout=10, retries=0)
    if not isinstance(rows, list):
        raise RuntimeError("TPEx daily close quotes unexpected response")
    for r in rows:
        code = str(r.get("SecuritiesCompanyCode") or "").strip().upper()
        name = str(r.get("CompanyName") or "").strip()
        if not code or not name:
            continue
        is_etf = code.startswith("00")
        is_normal_stock = (len(code) == 4 and code.isdigit() and not is_etf)
        if not (is_etf or is_normal_stock):
            continue
        if iso_date is None and r.get("Date"):
            iso_date = _fmt_twse_date(r.get("Date"))
        cl = _parse_float(r.get("Close"))
        op = _parse_float(r.get("Open"))
        hi = _parse_float(r.get("High"))
        lo = _parse_float(r.get("Low"))
        chg = _parse_float(r.get("Change"))
        vol = _parse_int(r.get("TradingShares"))
        val = _parse_int(r.get("TransactionAmount"))
        chg_pct = None
        if cl is not None and chg is not None:
            prev = cl - chg
            if prev > 0:
                chg_pct = round((chg / prev) * 100.0, 2)
        stocks[code] = {
            "code": code,
            "name": name,
            "market": "TPEx",
            "is_etf": is_etf,
            "close_price": cl,
            "open_price": op,
            "high_price": hi,
            "low_price": lo,
            "change_val": chg,
            "change_pct": chg_pct,
            "volume_shares": vol,
            "trade_value": val,
            "pe_ratio": None,
            "dividend_yield": None,
            "pb_ratio": None,
            "financial_period": None,
            "price_date": iso_date,
            "valuation_date": None,
        }
    return iso_date, stocks


def fetch_tpex_pe():
    """Fetch TPEx (OTC) daily P/E, Dividend Yield, and P/B."""
    url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
    rows = _http_get_json(url, timeout=8, retries=0)
    if not isinstance(rows, list):
        raise RuntimeError("TPEx P/E analysis unexpected response")
    iso_date = None
    result = {}
    for r in rows:
        code = str(r.get("SecuritiesCompanyCode") or "").strip().upper()
        if not code:
            continue
        if iso_date is None and r.get("Date"):
            iso_date = _fmt_twse_date(r.get("Date"))
        pe = _parse_float(r.get("PriceEarningRatio"))
        dy = _parse_float(r.get("YieldRatio"))
        pb = _parse_float(r.get("PriceBookRatio"))
        result[code] = {
            "pe_ratio": pe if (pe is not None and pe > 0) else None,
            "dividend_yield": dy,
            "pb_ratio": pb,
            "financial_period": None,
            "valuation_date": iso_date,
        }
    return iso_date, result


def fetch_tpex_3insti_for_date(iso_date: str):
    """Fetch TPEx (OTC) 3-institutional-investor net buy/sell for a given YYYY-MM-DD date."""
    slash_date = iso_date.replace("-", "/")
    url = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash_date}&response=json"
    data = _http_get_json(url, timeout=8, retries=0)
    if str(data.get("stat") or "").lower() != "ok":
        return []
    tables = data.get("tables") or []
    rows = tables[0].get("data") if tables else []
    records = []
    for r in rows or []:
        if not r or len(r) < 24:
            continue
        code = str(r[0]).strip().upper()
        is_etf = code.startswith("00")
        is_normal = (len(code) == 4 and code.isdigit() and not is_etf)
        if not (is_etf or is_normal):
            continue
        foreign_net = _parse_int(r[10]) or 0
        trust_net = _parse_int(r[13]) or 0
        dealer_net = _parse_int(r[22]) or 0
        total_net = _parse_int(r[23]) or (foreign_net + trust_net + dealer_net)
        records.append((code, foreign_net, trust_net, dealer_net, total_net))
    return records


def sync_recent_tpex_3insti(target_dates: list):
    """Ensure TPEx 3-insti records exist in t86_daily for each date in target_dates."""
    done_dates = set(db.get_meta("tpex_inst_dates") or [])
    missing = [d for d in target_dates if d and d not in done_dates]
    if not missing:
        return 0
    fetched = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
        future_map = {pool.submit(fetch_tpex_3insti_for_date, d): d for d in missing}
        for fut in concurrent.futures.as_completed(future_map):
            d = future_map[fut]
            try:
                recs = fut.result()
                if recs:
                    db.save_t86_day(d, recs)
                    done_dates.add(d)
                    fetched += 1
            except Exception as e:
                print(f"[TPEx 3insti {d} warning] {e}", flush=True)
    # Keep only recent 15 tracked dates
    db.set_meta("tpex_inst_dates", sorted(done_dates)[-15:])
    return fetched


def fetch_finmind_otc_catalog(price_date: str):
    """Fallback catalog of OTC stocks/ETFs from FinMind TaiwanStockInfo if TPEx is unreachable."""
    url = "https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockInfo"
    res = _http_get_json(url, timeout=10, retries=0)
    out = {}
    for r in res.get("data") or []:
        if str(r.get("type") or "").lower() != "tpex":
            continue
        code = str(r.get("stock_id") or "").strip().upper()
        name = str(r.get("stock_name") or "").strip()
        if not code or not name:
            continue
        is_etf = code.startswith("00")
        is_normal = (len(code) == 4 and code.isdigit() and not is_etf)
        if not (is_etf or is_normal):
            continue
        out[code] = {
            "code": code,
            "name": name,
            "market": "TPEx",
            "is_etf": is_etf,
            "close_price": None,
            "open_price": None,
            "high_price": None,
            "low_price": None,
            "change_val": None,
            "change_pct": None,
            "volume_shares": None,
            "trade_value": None,
            "pe_ratio": None,
            "dividend_yield": None,
            "pb_ratio": None,
            "financial_period": None,
            "price_date": price_date,
            "valuation_date": None,
        }
    return out


def sync_all_market_data():
    """Full daily post-market sync: TWSE + TPEx closing quotes, valuation, recent 3-insti, and watchlist enrichment."""
    started = datetime.now(TW_TZ)
    t0 = time.time()
    taiex, stocks, raw_date = fetch_twse_mi_index()
    t_mi = time.time() - t0
    time.sleep(0.25)
    val_date, bwibbu = fetch_twse_bwibbu()
    t_bw = time.time() - t0
    time.sleep(0.25)
    fetched_t86_days = sync_recent_t86(raw_date, target_days=6)
    t_t86 = time.time() - t0

    # Fetch TPEx (OTC) quotes, P/E-Yield, and matching 6 trading days of 3-institutional investors
    tpex_date = None
    tpex_count = 0
    try:
        tpex_date, tpex_stocks = fetch_tpex_quotes(target_iso_date=taiex.get("date"))
        tpex_pe = {}
        try:
            _tpex_val_date, tpex_pe = fetch_tpex_pe()
        except Exception as e:
            print(f"[TPEx PE warning] {e}", flush=True)
        for code, s in tpex_stocks.items():
            if code in stocks:
                continue  # Never overwrite TWSE if any anomaly
            pe_row = tpex_pe.get(code)
            if pe_row:
                s["pe_ratio"] = pe_row["pe_ratio"]
                s["dividend_yield"] = pe_row["dividend_yield"]
                s["pb_ratio"] = pe_row["pb_ratio"]
                s["valuation_date"] = pe_row["valuation_date"]
            stocks[code] = s
        tpex_count = len(tpex_stocks)
    except Exception as e:
        print(f"[TPEx quotes warning] {e}", flush=True)

    # Fallback: if TPEx quotes couldn't be reached, populate OTC codes/names from FinMind
    if tpex_count == 0:
        try:
            fm_otc = fetch_finmind_otc_catalog(taiex.get("date"))
            for code, s in fm_otc.items():
                if code not in stocks:
                    stocks[code] = s
            tpex_count = len(fm_otc)
            print(f"[TPEx fallback] Loaded {tpex_count} OTC symbols from FinMind", flush=True)
        except Exception as e:
            print(f"[TPEx FinMind fallback warning] {e}", flush=True)

    # Sync TPEx 3-institutional investors for the latest 6 cached TWSE trading dates (only if TPEx quotes succeeded)
    cached_t86_dates = db.get_cached_t86_dates()[:6]
    if cached_t86_dates and tpex_date:
        sync_recent_tpex_3insti(cached_t86_dates)
    t_tpex = time.time() - t0
    print(f"[Sync timing] mi={t_mi:.1f}s bw={t_bw:.1f}s t86={t_t86:.1f}s tpex={t_tpex:.1f}s tpex_cnt={tpex_count}", flush=True)

    inst_latest_date, t86_dates_5d, foreign_stats = db.compute_foreign_stats()

    # Merge TWSE valuation + TWSE/TPEx foreign institutional 5-day stats
    for code, s in stocks.items():
        if s.get("market") == "TWSE":
            bw = bwibbu.get(code)
            if bw:
                if bw["pe_ratio"] is not None:
                    s["pe_ratio"] = bw["pe_ratio"]
                s["dividend_yield"] = bw["dividend_yield"]
                s["pb_ratio"] = bw["pb_ratio"]
                s["financial_period"] = bw["financial_period"]
                s["valuation_date"] = bw["valuation_date"]

        fs = foreign_stats.get(code)
        if fs:
            s["foreign_5d_shares"] = fs["foreign_5d_shares"]
            s["foreign_consec_buy"] = fs["foreign_consec_buy"]
            s["foreign_consec_sell"] = fs["foreign_consec_sell"]
            s["inst_latest_date"] = inst_latest_date

    # Enrich watchlist stocks with MA60 and ETF trailing 12M yield from FinMind
    wl_codes = [w["code"] for w in db.get_watchlist_stocks() if w["code"] in stocks]
    for code in wl_codes:
        s = stocks[code]
        if s["is_etf"] and s.get("dividend_yield") is None and s.get("close_price"):
            est_y = fetch_etf_trailing_yield(code, s["close_price"])
            if est_y is not None:
                s["dividend_yield"] = est_y
                s["valuation_date"] = s["price_date"]
    if wl_codes:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(wl_codes))) as pool:
            future_map = {pool.submit(fetch_stock_ma60, c): c for c in wl_codes}
            for fut in concurrent.futures.as_completed(future_map):
                code = future_map[fut]
                try:
                    val = fut.result()
                    if val is not None:
                        stocks[code]["ma60"] = val
                except Exception:
                    pass

    db.save_stocks_snapshot(list(stocks.values()))
    db.set_meta("taiex", taiex)
    sync_info = {
        "last_sync_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "market_date": taiex["date"],
        "tpex_date": tpex_date or taiex["date"],
        "valuation_date": val_date,
        "inst_latest_date": inst_latest_date,
        "inst_dates_5d": list(reversed(t86_dates_5d)),
        "stock_count": len(stocks),
        "tpex_count": tpex_count,
        "fetched_t86_days": fetched_t86_days,
        "duration_sec": round((datetime.now(TW_TZ) - started).total_seconds(), 2),
        "sources": {
            "market": "臺灣證券交易所 (MI_INDEX) / 證券櫃檯買賣中心 (TPEx)",
            "valuation": "臺灣證券交易所 (BWIBBU_d) / 證券櫃檯買賣中心 (TPEx)",
            "institutional": "臺灣證券交易所 (T86) / 證券櫃檯買賣中心 (三大法人)",
            "history": "FinMind 公開資料 API",
        },
    }
    db.set_meta("sync_info", sync_info)
    return sync_info


def _compute_ma(closes, window):
    out = []
    running = 0.0
    for i, c in enumerate(closes):
        running += c
        if i >= window:
            running -= closes[i - window]
        if i >= window - 1:
            out.append(round(running / window, 2))
        else:
            out.append(None)
    return out


def _build_plain_summary(basic, candles, inst_20d, eps_4q, etf_dividends):
    """Build exactly 3 objective, plain-Mandarin status sentences. Zero buy/sell advice."""
    name = basic["name"]
    code = basic["code"]
    is_etf = bool(basic.get("is_etf"))

    # Sentence 1: Price, MA20, MA60 & 6-month range
    if candles:
        latest = candles[-1]
        close = latest["close"]
        ma20 = latest.get("ma20")
        ma60 = latest.get("ma60")
        high_6m = max(c["high"] for c in candles)
        low_6m = min(c["low"] for c in candles)
        pos_pct = (
            round(((close - low_6m) / (high_6m - low_6m)) * 100)
            if high_6m > low_6m
            else 50
        )

        ma_desc_parts = []
        if ma20 is not None and ma60 is not None:
            if close >= ma20 and close >= ma60:
                ma_desc_parts.append(f"目前收盤價 {close:,.2f} 元，位在 20 日均線（{ma20:,.2f}）與 60 日均線（{ma60:,.2f}）之上")
            elif close < ma20 and close < ma60:
                ma_desc_parts.append(f"目前收盤價 {close:,.2f} 元，位在 20 日均線（{ma20:,.2f}）與 60 日均線（{ma60:,.2f}）之下")
            elif close >= ma20 and close < ma60:
                ma_desc_parts.append(f"目前收盤價 {close:,.2f} 元，已站上 20 日均線（{ma20:,.2f}），但仍在 60 日均線（{ma60:,.2f}）之下")
            else:
                ma_desc_parts.append(f"目前收盤價 {close:,.2f} 元，位在 20 日均線（{ma20:,.2f}）之下，但仍在 60 日均線（{ma60:,.2f}）之上")
        else:
            ma_desc_parts.append(f"目前收盤價 {close:,.2f} 元")

        if pos_pct >= 75:
            range_desc = f"落在近半年價格區間（{low_6m:,.2f}～{high_6m:,.2f} 元）的上緣位置"
        elif pos_pct <= 25:
            range_desc = f"落在近半年價格區間（{low_6m:,.2f}～{high_6m:,.2f} 元）的下緣位置"
        else:
            range_desc = f"落在近半年價格區間（{low_6m:,.2f}～{high_6m:,.2f} 元）的中間位置"

        s1 = f"價格與均線：{name}（{code}）{ma_desc_parts[0]}，整體{range_desc}。"
    else:
        s1 = f"價格與均線：{name}（{code}）最新收盤價為 {basic.get('close_price') or '—'} 元，近半年歷史 K 線資料不足。"

    # Sentence 2: Institutional investors 20-day flow
    if inst_20d:
        f_sum = round(sum(d["foreign_lots"] for d in inst_20d))
        t_sum = round(sum(d["trust_lots"] for d in inst_20d))
        d_sum = round(sum(d["dealer_lots"] for d in inst_20d))
        tot_sum = round(sum(d["total_lots"] for d in inst_20d))
        f_5d = round(sum(d["foreign_lots"] for d in inst_20d[-5:]))

        def fmt_dir(v):
            if v > 0:
                return f"買超 {abs(v):,} 張"
            if v < 0:
                return f"賣超 {abs(v):,} 張"
            return "進出持平"

        s2 = (
            f"法人籌碼：近 {len(inst_20d)} 個交易日三大法人合計{fmt_dir(tot_sum)}"
            f"（外資{fmt_dir(f_sum)}、投信{fmt_dir(t_sum)}、自營商{fmt_dir(d_sum)}），"
            f"其中外資近 5 個交易日累計{fmt_dir(f_5d)}。"
        )
    else:
        s2 = "法人籌碼：近期三大法人買賣超資料暫無完整紀錄。"

    # Sentence 3: Valuation & EPS (or ETF dividend)
    pe = basic.get("pe_ratio")
    dy = basic.get("dividend_yield")
    if is_etf or (not eps_4q and etf_dividends):
        recent_1y_divs = etf_dividends[-4:] if etf_dividends else []
        div_sum = round(sum(d["dividend"] for d in recent_1y_divs), 3)
        dy_text = f"近一年推估現金殖利率約 {dy:.2f}%" if dy is not None else "目前無證交所官方殖利率數據"
        if recent_1y_divs:
            s3 = (
                f"配息與屬性：{name} 屬於上市 ETF（無本益比與 EPS），"
                f"最近 {len(recent_1y_divs)} 次除息合計配發約 {div_sum:g} 元，{dy_text}。"
            )
        else:
            s3 = f"配息與屬性：{name} 屬於上市 ETF（無本益比與 EPS），{dy_text}。"
    else:
        val_parts = []
        if pe is not None:
            val_parts.append(f"本益比約 {pe:.2f} 倍")
        else:
            val_parts.append("目前無有效本益比數據")
        if dy is not None:
            val_parts.append(f"殖利率約 {dy:.2f}%")
        else:
            val_parts.append("目前無殖利率數據")

        if eps_4q:
            eps_sum = round(sum(q["eps"] for q in eps_4q), 2)
            latest_q = eps_4q[-1]
            prev_q = eps_4q[-2] if len(eps_4q) >= 2 else None
            if prev_q is not None:
                if latest_q["eps"] > prev_q["eps"]:
                    q_trend = f"高於前一季的 {prev_q['eps']:.2f} 元"
                elif latest_q["eps"] < prev_q["eps"]:
                    q_trend = f"低於前一季的 {prev_q['eps']:.2f} 元"
                else:
                    q_trend = f"與前一季（{prev_q['eps']:.2f} 元）持平"
                eps_text = f"近四季累計 EPS 為 {eps_sum:.2f} 元，最新一季（{latest_q['quarter']}）單季 EPS 為 {latest_q['eps']:.2f} 元，{q_trend}"
            else:
                eps_text = f"近四季累計 EPS 為 {eps_sum:.2f} 元，最新一季（{latest_q['quarter']}）單季 EPS 為 {latest_q['eps']:.2f} 元"
        else:
            eps_text = "近期財報 EPS 資料暫未收錄"

        s3 = f"估值與獲利：目前{'、'.join(val_parts)}；{eps_text}。"

    return [s1, s2, s3]


def _parse_roc_slash_date(roc_str: str):
    """Convert '115/12/18' -> '2026-12-18'."""
    parts = re.split(r"[/\-]", str(roc_str or "").strip())
    if len(parts) != 3:
        return None
    try:
        y = int(parts[0])
        if y < 1911:
            y += 1911
        return f"{y:04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    except ValueError:
        return None


def fetch_twse_stock_day_history(code: str, months: int = 14):
    """Fallback: fetch daily closing prices directly from TWSE STOCK_DAY month by month."""
    today = datetime.now(TW_TZ).date()
    year, month = today.year, today.month
    by_date = {}
    for i in range(months):
        ym = f"{year:04d}{month:02d}01"
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?response=json&date={ym}&stockNo={urllib.parse.quote(code)}"
        try:
            res = _http_get_json(url, timeout=15, retries=1)
            if res.get("stat") == "OK":
                for r in res.get("data") or []:
                    if not r or len(r) < 7:
                        continue
                    iso = _parse_roc_slash_date(r[0])
                    cl = _parse_float(r[6])
                    if iso and cl is not None and cl > 0:
                        by_date[iso] = cl
        except Exception:
            pass
        if i < months - 1:
            time.sleep(0.25)
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return [{"date": d, "close": by_date[d]} for d in sorted(by_date.keys())]


def fetch_tpex_stock_day_history(code: str, months: int = 14):
    """Fallback for OTC stocks: fetch daily closing prices from TPEx tradingStock month by month."""
    today = datetime.now(TW_TZ).date()
    year, month = today.year, today.month
    by_date = {}
    for i in range(months):
        ym = f"{year:04d}/{month:02d}/01"
        url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?date={ym}&code={urllib.parse.quote(code)}&response=json"
        try:
            res = _http_get_json(url, timeout=15, retries=1)
            if str(res.get("stat") or "").lower() == "ok":
                tables = res.get("tables") or []
                rows = tables[0].get("data") if tables else []
                for r in rows or []:
                    if not r or len(r) < 7:
                        continue
                    iso = _parse_roc_slash_date(r[0])
                    cl = _parse_float(r[6])
                    if iso and cl is not None and cl > 0:
                        by_date[iso] = cl
        except Exception:
            pass
        if i < months - 1:
            time.sleep(0.2)
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return [{"date": d, "close": by_date[d]} for d in sorted(by_date.keys())]


def compute_ma_backtest(code: str, finmind_rows: list = None, market: str = "TWSE"):
    """1-year backtest: hold when MA5 > MA20 (prior close), cash otherwise, vs Buy & Hold.

    Uses FinMind daily closes first; falls back to TWSE STOCK_DAY / TPEx tradingStock if FinMind is unavailable.
    """
    today = datetime.now(TW_TZ).date()
    one_year_cutoff = (today - timedelta(days=365)).strftime("%Y-%m-%d")

    def _clean_rows(rows):
        by_d = {}
        for r in rows or []:
            d = r.get("date")
            c = r.get("close")
            if d and c is not None:
                try:
                    cf = float(c)
                    if cf > 0:
                        by_d[d] = cf
                except (TypeError, ValueError):
                    pass
        return [{"date": d, "close": by_d[d]} for d in sorted(by_d.keys())]

    series = _clean_rows(finmind_rows)
    source_label = "FinMind (TaiwanStockPrice)"
    used_fallback = False

    # Need enough data prior to 1 year ago for MA20 warm-up
    has_enough_finmind = (
        len(series) >= 30
        and series[0]["date"] <= one_year_cutoff
    )

    if not has_enough_finmind:
        # Try a dedicated FinMind fetch first if finmind_rows wasn't already sufficient
        try:
            start_14m = (today - timedelta(days=435)).strftime("%Y-%m-%d")
            url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
                {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": start_14m}
            )
            res = _http_get_json(url, timeout=15, retries=1)
            fetched = _clean_rows(res.get("data") or [])
            if len(fetched) >= 30:
                series = fetched
                has_enough_finmind = True
        except Exception:
            has_enough_finmind = False

    if not has_enough_finmind:
        if market == "TPEx":
            exch_series = fetch_tpex_stock_day_history(code, months=14)
            fallback_src = "證券櫃檯買賣中心 (TPEx 個股日成交資訊)"
        else:
            exch_series = fetch_twse_stock_day_history(code, months=14)
            fallback_src = "臺灣證券交易所 (STOCK_DAY 個股日成交資訊)"
        if len(exch_series) >= 25:
            series = exch_series
            source_label = fallback_src
            used_fallback = True

    if len(series) < 25:
        return {
            "available": False,
            "reason": "近一年歷史收盤資料不足（少於 25 個交易日），無法計算 20 日均線回測。",
            "source": source_label,
            "used_fallback": used_fallback,
            "disclaimer": "未計入手續費與證券交易稅，過去績效不代表未來表現。",
        }

    closes = [x["close"] for x in series]
    dates = [x["date"] for x in series]
    ma5 = _compute_ma(closes, 5)
    ma20 = _compute_ma(closes, 20)

    latest_dt = datetime.strptime(dates[-1], "%Y-%m-%d").date()
    target_start_str = (latest_dt - timedelta(days=365)).strftime("%Y-%m-%d")

    start_idx = None
    for i in range(len(series)):
        if ma20[i] is not None and dates[i] >= target_start_str:
            start_idx = i
            break
    if start_idx is None:
        # Stock has < 1 year of history; start at first valid MA20
        for i in range(len(series)):
            if ma20[i] is not None:
                start_idx = i
                break

    if start_idx is None or start_idx >= len(series) - 2:
        return {
            "available": False,
            "reason": "歷史資料區間不足，無法執行一年期回測。",
            "source": source_label,
            "used_fallback": used_fallback,
            "disclaimer": "未計入手續費與證券交易稅，過去績效不代表未來表現。",
        }

    strat_eq = 1.0
    bh_eq = 1.0
    peak_strat = 1.0
    peak_bh = 1.0
    max_dd_strat = 0.0
    max_dd_bh = 0.0
    hold_days = 0
    total_days = 0
    switches = 0
    prev_pos = None

    for i in range(start_idx + 1, len(series)):
        # Signal decided by prior trading day's closing MA5 vs MA20 (avoids look-ahead bias)
        holding = ma5[i - 1] > ma20[i - 1]
        if prev_pos is not None and holding != prev_pos:
            switches += 1
        prev_pos = holding

        daily_ret = (closes[i] / closes[i - 1]) - 1.0
        total_days += 1
        if holding:
            hold_days += 1
            strat_eq *= (1.0 + daily_ret)
        bh_eq *= (1.0 + daily_ret)

        if strat_eq > peak_strat:
            peak_strat = strat_eq
        dd_s = (strat_eq - peak_strat) / peak_strat
        if dd_s < max_dd_strat:
            max_dd_strat = dd_s

        if bh_eq > peak_bh:
            peak_bh = bh_eq
        dd_b = (bh_eq - peak_bh) / peak_bh
        if dd_b < max_dd_bh:
            max_dd_bh = dd_b

    return {
        "available": True,
        "start_date": dates[start_idx],
        "end_date": dates[-1],
        "trading_days": total_days,
        "hold_days": hold_days,
        "hold_ratio_pct": round((hold_days / total_days) * 100.0, 1) if total_days > 0 else 0.0,
        "signal_switches": switches,
        "strategy": {
            "total_return_pct": round((strat_eq - 1.0) * 100.0, 2),
            "max_drawdown_pct": round(max_dd_strat * 100.0, 2),
        },
        "buy_and_hold": {
            "total_return_pct": round((bh_eq - 1.0) * 100.0, 2),
            "max_drawdown_pct": round(max_dd_bh * 100.0, 2),
        },
        "source": source_label,
        "used_fallback": used_fallback,
        "disclaimer": "未計入手續費與證券交易稅，亦未含除權息還原調整；過去績效不代表未來表現，僅供歷史資料研究參考，非買賣建議。",
    }


def fetch_stock_detail(code: str, force_refresh: bool = False):
    """Fetch full analysis for a single stock: 6M K-line + MA20/MA60, 20D inst, 4Q EPS, 3-sentence summary, 1Y backtest."""
    code = code.strip().upper()
    basic = db.get_stock_basic(code)
    if not basic:
        return None, f"找不到上市或上櫃股票代號「{code}」"

    expected_date = basic.get("price_date") or ""
    if not force_refresh:
        cached = db.get_cached_stock_detail(code, expected_date)
        if cached and "backtest" in cached and "ex_events_6m" in cached and "news_7d" in cached:
            # Refresh live basic fields (in case watchlist/snapshot updated)
            cached["basic"] = basic
            return cached, None

    today = datetime.now(TW_TZ).date()
    price_start = (today - timedelta(days=435)).strftime("%Y-%m-%d")
    inst_start = (today - timedelta(days=60)).strftime("%Y-%m-%d")
    fin_start = (today - timedelta(days=760)).strftime("%Y-%m-%d")
    div_start = (today - timedelta(days=400)).strftime("%Y-%m-%d")

    # 1. Price OHLCV (FinMind TaiwanStockPrice; resilient if unavailable)
    raw_prices = []
    try:
        price_url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
            {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": price_start}
        )
        price_res = _http_get_json(price_url, timeout=18)
        raw_prices = price_res.get("data") or []
    except Exception:
        raw_prices = []

    # Sort ascending by date and compute MA20, MA60 on full history
    raw_prices.sort(key=lambda x: x.get("date", ""))
    closes = [float(r["close"]) for r in raw_prices if r.get("close") is not None]
    ma20_all = _compute_ma(closes, 20)
    ma60_all = _compute_ma(closes, 60)

    full_candles = []
    idx_c = 0
    for r in raw_prices:
        if r.get("close") is None:
            continue
        full_candles.append(
            {
                "date": r["date"],
                "open": float(r["open"]),
                "high": float(r["max"]),
                "low": float(r["min"]),
                "close": float(r["close"]),
                "spread": float(r.get("spread") or 0.0),
                "volume_lots": round((r.get("Trading_Volume") or 0) / 1000.0, 1),
                "ma20": ma20_all[idx_c],
                "ma60": ma60_all[idx_c],
            }
        )
        idx_c += 1

    # Fetch ex-dividend / ex-right result for BOTH stocks & ETFs (used for K-line ex-date markers & ETF dividends)
    raw_div_results = []
    try:
        div_url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
            {
                "dataset": "TaiwanStockDividendResult",
                "data_id": code,
                "start_date": div_start,
            }
        )
        div_res = _http_get_json(div_url, timeout=15, retries=1)
        raw_div_results = div_res.get("data") or []
    except Exception:
        raw_div_results = []

    # Slice to recent ~6 months (~183 calendar days)
    cutoff_6m = (today - timedelta(days=185)).strftime("%Y-%m-%d")
    candles_6m = [c for c in full_candles if c["date"] >= cutoff_6m]
    if len(candles_6m) < 20:
        candles_6m = full_candles[-126:]

    min_6m_date = candles_6m[0]["date"] if candles_6m else cutoff_6m
    max_6m_date = candles_6m[-1]["date"] if candles_6m else today.strftime("%Y-%m-%d")
    ex_events_6m = []
    for r in raw_div_results:
        d = str(r.get("date") or "").strip()
        div_val = _parse_float(r.get("stock_and_cache_dividend"))
        kind = str(r.get("stock_or_cache_dividend") or "息").strip()
        if d and min_6m_date <= d <= max_6m_date and div_val is not None and div_val > 0:
            ex_events_6m.append(
                {
                    "date": d,
                    "kind": kind,
                    "dividend": round(div_val, 4),
                }
            )
    ex_events_6m.sort(key=lambda x: x["date"])

    # 2. Institutional Investors 20D (FinMind TaiwanStockInstitutionalInvestorsBuySell)
    inst_url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
        {
            "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
            "data_id": code,
            "start_date": inst_start,
        }
    )
    inst_res = _http_get_json(inst_url, timeout=18)
    raw_inst = inst_res.get("data") or []

    by_date = {}
    for r in raw_inst:
        d = r.get("date")
        if not d:
            continue
        bucket = by_date.setdefault(d, {"foreign": 0, "trust": 0, "dealer": 0})
        net = int(r.get("buy") or 0) - int(r.get("sell") or 0)
        nm = str(r.get("name") or "")
        if "Foreign" in nm:
            bucket["foreign"] += net
        elif "Investment_Trust" in nm:
            bucket["trust"] += net
        elif "Dealer" in nm:
            bucket["dealer"] += net

    inst_dates = sorted(by_date.keys())[-20:]
    inst_20d = []
    for d in inst_dates:
        b = by_date[d]
        tot = b["foreign"] + b["trust"] + b["dealer"]
        inst_20d.append(
            {
                "date": d,
                "foreign_lots": round(b["foreign"] / 1000.0, 1),
                "trust_lots": round(b["trust"] / 1000.0, 1),
                "dealer_lots": round(b["dealer"] / 1000.0, 1),
                "total_lots": round(tot / 1000.0, 1),
            }
        )

    # 3. Last 4 quarters EPS (FinMind TaiwanStockFinancialStatements)
    eps_4q = []
    etf_dividends = []
    if not basic.get("is_etf"):
        fin_url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
            {
                "dataset": "TaiwanStockFinancialStatements",
                "data_id": code,
                "start_date": fin_start,
            }
        )
        try:
            fin_res = _http_get_json(fin_url, timeout=18)
            eps_map = {}
            for r in fin_res.get("data") or []:
                if r.get("type") == "EPS" and r.get("value") is not None:
                    eps_map[r["date"]] = float(r["value"])
            for d in sorted(eps_map.keys())[-4:]:
                eps_4q.append(
                    {
                        "date": d,
                        "quarter": _quarter_label(d),
                        "eps": round(eps_map[d], 2),
                    }
                )
        except Exception:
            pass
    else:
        for r in raw_div_results:
            val = _parse_float(r.get("stock_and_cache_dividend"))
            if val and val > 0:
                etf_dividends.append(
                    {
                        "date": r.get("date"),
                        "dividend": round(val, 4),
                        "kind": r.get("stock_or_cache_dividend") or "息",
                    }
                )
        etf_dividends.sort(key=lambda x: x["date"])
        if basic.get("dividend_yield") is None and etf_dividends and basic.get("close_price"):
            cutoff_1y = (today - timedelta(days=366)).strftime("%Y-%m-%d")
            sum_1y = sum(d["dividend"] for d in etf_dividends if d["date"] >= cutoff_1y)
            if sum_1y > 0:
                basic["dividend_yield"] = round((sum_1y / basic["close_price"]) * 100.0, 2)

    inst_totals = {
        "foreign_lots": round(sum(x["foreign_lots"] for x in inst_20d), 1),
        "trust_lots": round(sum(x["trust_lots"] for x in inst_20d), 1),
        "dealer_lots": round(sum(x["dealer_lots"] for x in inst_20d), 1),
        "total_lots": round(sum(x["total_lots"] for x in inst_20d), 1),
    }

    plain_summary = _build_plain_summary(basic, candles_6m, inst_20d, eps_4q, etf_dividends)
    backtest = compute_ma_backtest(code, finmind_rows=raw_prices, market=basic.get("market") or "TWSE")
    news_7d, news_meta = fetch_stock_news_7d(code, basic.get("name") or code)

    latest_candle_date = candles_6m[-1]["date"] if candles_6m else basic.get("price_date")
    latest_inst_date = inst_20d[-1]["date"] if inst_20d else basic.get("inst_latest_date")
    latest_eps_quarter = eps_4q[-1]["quarter"] if eps_4q else None

    payload = {
        "basic": basic,
        "candles": candles_6m,
        "ex_events_6m": ex_events_6m,
        "inst_20d": inst_20d,
        "inst_totals": inst_totals,
        "eps_4q": eps_4q,
        "eps_4q_sum": round(sum(q["eps"] for q in eps_4q), 2) if eps_4q else None,
        "etf_dividends": etf_dividends[-6:],
        "plain_summary": plain_summary,
        "backtest": backtest,
        "news_7d": news_7d,
        "news_meta": news_meta,
        "meta": {
            "price_date": latest_candle_date,
            "valuation_date": basic.get("valuation_date") or basic.get("price_date"),
            "inst_date": latest_inst_date,
            "eps_latest_quarter": latest_eps_quarter,
            "sources": {
                "candles": "FinMind (TaiwanStockPrice)",
                "inst": "FinMind (TaiwanStockInstitutionalInvestorsBuySell)",
                "valuation": (
                    "FinMind (近一年除息推估)"
                    if basic.get("is_etf")
                    else (
                        "證券櫃檯買賣中心 (TPEx 本益比殖利率)"
                        if basic.get("market") == "TPEx"
                        else "臺灣證券交易所 (BWIBBU_d)"
                    )
                ),
                "eps": "FinMind (TaiwanStockFinancialStatements)" if not basic.get("is_etf") else "FinMind (TaiwanStockDividendResult)",
            },
        },
    }

    db.save_stock_detail_cache(code, latest_candle_date or expected_date, payload)
    return payload, None


_etf_div_cache = {"fetched_at": 0.0, "records": None, "sources": []}


def _parse_roc_zh_date(val: str):
    """Parse '115年12月21日' or '115/12/21' or '2026-12-21' -> 'YYYY-MM-DD'."""
    s = str(val or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{3})年(\d{1,2})月(\d{1,2})日$", s)
    if m:
        y = int(m.group(1)) + 1911
        return f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    return _parse_roc_slash_date(s)


def _fetch_twse_etf_div_tables(force: bool = False):
    """Fetch and merge TWSE etfDiv + TWT48U tables (cached 10 minutes)."""
    now_ts = time.time()
    if not force and _etf_div_cache["records"] is not None and (now_ts - _etf_div_cache["fetched_at"]) < 600:
        return _etf_div_cache["records"], list(_etf_div_cache["sources"])

    by_code_ex = {}
    sources_used = []

    # 1. TWSE ETF 收益分配表 (etfDiv): has ex_date, payment_date, payout_per_unit
    try:
        ed = _http_get_json("https://www.twse.com.tw/rwd/zh/ETF/etfDiv?response=json", timeout=18, retries=1)
        rows = ed.get("data") or []
        if rows:
            sources_used.append("臺灣證券交易所 (ETF 收益分配表 etfDiv)")
        for r in rows:
            if not r or len(r) < 6:
                continue
            code = str(r[0]).strip().upper()
            ex_date = _parse_roc_zh_date(r[2])
            pay_date = _parse_roc_zh_date(r[4])
            amt = _parse_float(r[5])
            if not code or not ex_date:
                continue
            key = (code, ex_date)
            cur = by_code_ex.get(key) or {"code": code, "ex_date": ex_date, "payout": None, "payment_date": None}
            if amt is not None and amt > 0:
                cur["payout"] = amt
            if pay_date:
                cur["payment_date"] = pay_date
            by_code_ex[key] = cur
    except Exception:
        pass

    # 2. TWSE 除權除息預告表 (TWT48U): include BOTH listed stocks and ETFs
    try:
        t48 = _http_get_json("https://www.twse.com.tw/rwd/zh/exRight/TWT48U?response=json", timeout=15, retries=1)
        rows = t48.get("data") or []
        if rows:
            sources_used.append("臺灣證券交易所 (除權除息預告表 TWT48U)")
        for r in rows:
            if not r or len(r) < 8:
                continue
            code = str(r[1]).strip().upper()
            if not code:
                continue
            ex_date = _parse_roc_zh_date(r[0])
            amt_raw = str(r[7] or "")
            amt = None if "待公告" in amt_raw else _parse_float(amt_raw)
            stock_ratio = _parse_float(r[4]) if len(r) > 4 else None
            stock_div = round(stock_ratio / 100.0, 4) if (stock_ratio is not None and stock_ratio > 0) else None
            if not ex_date:
                continue
            key = (code, ex_date)
            cur = by_code_ex.get(key) or {"code": code, "ex_date": ex_date, "payout": None, "stock_dividend": None, "payment_date": None}
            if cur["payout"] is None and amt is not None and amt > 0:
                cur["payout"] = amt
            if cur.get("stock_dividend") is None and stock_div is not None and stock_div > 0:
                cur["stock_dividend"] = stock_div
            by_code_ex[key] = cur
    except Exception:
        pass

    # 3. TPEx 上櫃除權除息預告表 (tpex_exright_prepost): include BOTH OTC stocks and OTC ETFs
    try:
        tpex_ex = _http_get_json("https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost", timeout=10, retries=0)
        if isinstance(tpex_ex, list) and tpex_ex:
            sources_used.append("證券櫃檯買賣中心 (TPEx 除權除息預告表)")
        for r in tpex_ex if isinstance(tpex_ex, list) else []:
            code = str(r.get("SecuritiesCompanyCode") or "").strip().upper()
            if not code:
                continue
            ex_date = _fmt_twse_date(r.get("ExRrightsExDividendDate") or "")
            amt = _parse_float(r.get("CashDividend"))
            stock_ratio = _parse_float(r.get("StockDividendRatio"))
            stock_div = round(stock_ratio / 100.0, 4) if (stock_ratio is not None and stock_ratio > 0) else None
            if not ex_date:
                continue
            key = (code, ex_date)
            cur = by_code_ex.get(key) or {"code": code, "ex_date": ex_date, "payout": None, "stock_dividend": None, "payment_date": None}
            if cur["payout"] is None and amt is not None and amt > 0:
                cur["payout"] = amt
            if cur.get("stock_dividend") is None and stock_div is not None and stock_div > 0:
                cur["stock_dividend"] = stock_div
            by_code_ex[key] = cur
    except Exception:
        pass

    grouped = {}
    for rec in by_code_ex.values():
        grouped.setdefault(rec["code"], []).append(rec)
    for lst in grouped.values():
        lst.sort(key=lambda x: x["ex_date"])

    _etf_div_cache["fetched_at"] = now_ts
    _etf_div_cache["records"] = grouped
    _etf_div_cache["sources"] = sources_used
    return grouped, sources_used


def _fetch_finmind_etf_dividends(code: str):
    """Fetch dividend records (both regular stocks and ETFs) from FinMind TaiwanStockDividend."""
    start = (datetime.now(TW_TZ).date() - timedelta(days=450)).strftime("%Y-%m-%d")
    url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
        {"dataset": "TaiwanStockDividend", "data_id": code, "start_date": start}
    )
    out = []
    try:
        res = _http_get_json(url, timeout=12, retries=1)
        for r in res.get("data") or []:
            ex_date = _parse_roc_zh_date(r.get("CashExDividendTradingDate")) or _parse_roc_zh_date(
                r.get("StockExDividendTradingDate")
            )
            if not ex_date:
                continue
            pay_date = _parse_roc_zh_date(r.get("CashDividendPaymentDate"))
            cash_amt = (_parse_float(r.get("CashEarningsDistribution")) or 0.0) + (
                _parse_float(r.get("CashStatutorySurplus")) or 0.0
            )
            stock_amt = (_parse_float(r.get("StockEarningsDistribution")) or 0.0) + (
                _parse_float(r.get("StockStatutorySurplus")) or 0.0
            )
            out.append(
                {
                    "code": code,
                    "ex_date": ex_date,
                    "payout": round(cash_amt, 4) if cash_amt > 0 else None,
                    "stock_dividend": round(stock_amt, 4) if stock_amt > 0 else None,
                    "payment_date": pay_date,
                }
            )
        out.sort(key=lambda x: x["ex_date"])
    except Exception:
        pass
    return out


def fetch_stock_news_7d(code: str, name: str, limit: int = 10):
    """Fetch recent 7-day stock-related news via Google News RSS (zh-TW) with FinMind fallback."""
    now = datetime.now(TW_TZ)
    cutoff_dt = now - timedelta(days=7)
    start_str = cutoff_dt.strftime("%Y-%m-%d")
    today_str = now.strftime("%Y-%m-%d")
    noise_sources = ("Facebook", "YouTube", "Instagram", "Threads", "爆料同學會", "Dcard")

    items = []
    source_used = "Google 新聞 (繁體中文財經)"

    # 1. Primary: Google News RSS (fresh up-to-the-minute 7-day coverage)
    try:
        q = f'(("{name}" (股價 OR 台股 OR 營收 OR 財報 OR 法人 OR 配息 OR ETF OR 漲 OR 跌 OR 股)) OR "{code}") when:7d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
            xml_txt = resp.read().decode("utf-8", errors="replace")
        root = ET.fromstring(xml_txt)
        parsed = []
        seen_titles = set()
        for it in root.findall(".//item"):
            raw_title = (it.findtext("title") or "").strip().replace("\n", " ")
            src = (it.findtext("source") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            if not raw_title or not link:
                continue
            if any(ns in src or ns in raw_title for ns in noise_sources):
                continue
            title = raw_title
            if src and title.endswith(f" - {src}"):
                title = title[: -(len(src) + 3)].strip()
            if name not in title and code not in title:
                continue
            norm_key = re.sub(r"\s+", "", title)[:40]
            if norm_key in seen_titles:
                continue
            seen_titles.add(norm_key)
            try:
                dt = parsedate_to_datetime(pub).astimezone(TW_TZ)
            except Exception:
                continue
            if dt < cutoff_dt:
                continue
            parsed.append(
                (
                    dt,
                    {
                        "title": title,
                        "source": src or "新聞",
                        "link": link,
                        "published_at": dt.strftime("%Y-%m-%d %H:%M"),
                    },
                )
            )
        parsed.sort(key=lambda x: x[0], reverse=True)
        items = [x[1] for x in parsed[:limit]]
    except Exception:
        items = []

    # 2. Fallback: FinMind TaiwanStockNews if Google News returned nothing
    if not items:
        try:
            u = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(
                {"dataset": "TaiwanStockNews", "data_id": code, "start_date": start_str}
            )
            res = _http_get_json(u, timeout=10, retries=0)
            rows = res.get("data") or []
            seen = set()
            fallback_list = []
            for r in reversed(rows):
                title = str(r.get("title") or "").strip()
                src = str(r.get("source") or "").strip()
                link = str(r.get("link") or "").strip()
                d_str = str(r.get("date") or "").strip()
                if not title or not link or any(ns in src or ns in title for ns in noise_sources):
                    continue
                if src and title.endswith(f" - {src}"):
                    title = title[: -(len(src) + 3)].strip()
                key = re.sub(r"\s+", "", title)[:40]
                if key in seen:
                    continue
                seen.add(key)
                fallback_list.append(
                    {
                        "title": title,
                        "source": src or "FinMind 新聞",
                        "link": link,
                        "published_at": d_str[:16],
                    }
                )
                if len(fallback_list) >= limit:
                    break
            if fallback_list:
                items = fallback_list
                source_used = "FinMind (TaiwanStockNews)"
        except Exception:
            pass

    meta = {
        "date_range": f"{start_str}～{today_str}",
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "source": source_used,
    }
    return items, meta


def fetch_etf_dividend_calendar(watchlist_items: list, force: bool = False):
    """Build upcoming dividend calendar for ALL items (regular stocks + ETFs) in the user's watchlist."""
    now = datetime.now(TW_TZ)
    today_str = now.strftime("%Y-%m-%d")
    # After 14:00 (post-market), today's ex-dividend has already occurred; look for strictly future dates
    strictly_after = now.hour >= 14

    twse_grouped, sources_used = _fetch_twse_etf_div_tables(force=force)

    # Fetch FinMind TaiwanStockDividend in parallel for regular stocks & OTC ETFs (and any item missing payment_date)
    need_fm = []
    for w in watchlist_items:
        code = w["code"]
        recs = twse_grouped.get(code) or []
        is_etf = bool(w.get("is_etf") or str(code).startswith("00"))
        if (not is_etf) or (not recs) or (w.get("market") == "TPEx" and not any(r.get("payment_date") for r in recs)):
            need_fm.append(code)

    fm_by_code = {}
    if need_fm:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(need_fm))) as pool:
            fmap = {pool.submit(_fetch_finmind_etf_dividends, c): c for c in need_fm}
            for fut in concurrent.futures.as_completed(fmap):
                c = fmap[fut]
                try:
                    res_list = fut.result()
                    if res_list:
                        fm_by_code[c] = res_list
                except Exception:
                    pass

    used_finmind = bool(fm_by_code)

    items = []
    for idx, w in enumerate(watchlist_items):
        code = w["code"]
        name = w.get("name") or code
        is_etf = bool(w.get("is_etf") or str(code).startswith("00"))
        recs = list(twse_grouped.get(code) or [])

        fm_recs = fm_by_code.get(code)
        if fm_recs:
            merged = {r["ex_date"]: dict(r) for r in recs}
            for fr in fm_recs:
                cur = merged.get(fr["ex_date"])
                if not cur:
                    merged[fr["ex_date"]] = dict(fr)
                else:
                    if cur.get("payout") is None and fr.get("payout") is not None:
                        cur["payout"] = fr["payout"]
                    if cur.get("stock_dividend") is None and fr.get("stock_dividend") is not None:
                        cur["stock_dividend"] = fr["stock_dividend"]
                    if not cur.get("payment_date") and fr.get("payment_date"):
                        cur["payment_date"] = fr["payment_date"]
            recs = sorted(merged.values(), key=lambda x: x["ex_date"])

        upcoming = [
            r for r in recs
            if (r["ex_date"] > today_str if strictly_after else r["ex_date"] >= today_str)
        ]
        past = [
            r for r in recs
            if (r["ex_date"] <= today_str if strictly_after else r["ex_date"] < today_str)
        ]

        next_rec = upcoming[0] if upcoming else None
        last_rec = past[-1] if past else None

        next_ex = next_rec["ex_date"] if next_rec else None
        next_payout = next_rec.get("payout") if next_rec else None
        next_stock_div = next_rec.get("stock_dividend") if next_rec else None
        next_pay = next_rec.get("payment_date") if next_rec else None

        has_any_payout = (next_payout is not None) or (next_stock_div is not None)
        if next_ex and has_any_payout and next_pay:
            status = "announced"
        elif next_ex:
            status = "partial"
        else:
            status = "pending"

        items.append(
            {
                "code": code,
                "name": name,
                "market": w.get("market") or "TWSE",
                "is_etf": is_etf,
                "close_price": w.get("close_price"),
                "next_ex_date": next_ex,
                "payout_per_unit": next_payout,
                "stock_dividend": next_stock_div,
                "payment_date": next_pay,
                "status": status,
                "last_ex_date": last_rec["ex_date"] if last_rec else None,
                "last_payout": last_rec.get("payout") if last_rec else None,
                "last_stock_dividend": last_rec.get("stock_dividend") if last_rec else None,
                "last_payment_date": last_rec.get("payment_date") if last_rec else None,
                "_order": idx,
            }
        )

    # Announced upcoming ex-dates first (soonest first), then pending in watchlist order
    items.sort(key=lambda x: (0 if x["next_ex_date"] else 1, x["next_ex_date"] or "9999-99-99", x["_order"]))
    for it in items:
        it.pop("_order", None)

    if used_finmind:
        sources_used.append("FinMind (TaiwanStockDividend)")
    if not sources_used:
        sources_used.append("臺灣證券交易所 (ETF 收益分配表 etfDiv / 除權除息預告表 TWT48U)")

    return {
        "items": items,
        "meta": {
            "data_date": today_str,
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "source": "、".join(sources_used),
        },
    }
