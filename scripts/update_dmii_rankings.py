#!/usr/bin/env python3
"""DMII 好神通八大排行盤中／盤後自動更新腳本。

1 比 1 對齊本機 dmii_stock_overlay.py 的好神通八大排行公式：
  1. vol_ratio  (量比排行：vol / (prev_vol * elapsed_ratio))
  2. turnover   (高周轉率：vol * 1000 / shares * 100%)
  3. vol_surge  (量放大股：vol_mult = vol / prev_vol，顯示放量倍數)
  4. etf        (ETF 漲跌)
  5. strong     (強勢股)
  6. weak       (弱勢股)
  7. strong_5d  (五日強勢股，自動滾動維護近 10 日收盤基準)
  8. weak_5d    (五日弱勢股)

資料源策略：
  - 盤中即時（週一～五 09:00–13:35）：
      1) 主源：證交所官方盤中即時 MIS (mis.twse.com.tw/stock/api/getStockInfo.jsp)
         分批抓取全市場上市＋上櫃即時價與即時成交張數（每批 90 檔）
      2) 備援：玩股網全市場快照 (wantgoo) → 官方最近交易日收盤定稿
  - 盤後定稿（13:36 以後／14:35 收斂／假日）：
      1) 主源：台灣證交所官方每日收盤行情 MI_INDEX + 櫃買中心官方 dailyQuotes（支援指定日期）
      2) 若剛收盤（13:36–14:34）官方定稿尚未釋出，則先以證交所即時 MIS 取得當日收盤即時快照
      3) 備援：TWSE/TPEX OpenAPI
  - 歷史基準自動回補：
      若 close_hist.json 缺少最近 5 個過去交易日（或當日檔數不完整），自動向證交所 MI_INDEX
      與櫃買 dailyQuotes 回補近 5 個交易日收盤價與成交張數，確保昨日量與 5 日基準精準對齊。

輸出：
  - out/rankings.json（供 stock.html 0.2 秒秒讀）
  - out/close_hist.json（保留近 10 個交易日收盤價與成交張數 + 全市場 tse/otc 代碼映射）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import ssl
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from tw_calendar import is_trading_day as _is_tw_trading_day  # noqa: E402

TST = dt.timezone(dt.timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
SHARES_FILE = ROOT / "data" / "dmii" / "shares_cache.json"
REF5D_FILE = ROOT / "data" / "dmii" / "ref5d_cache.json"
PREV_VOL_FILE = ROOT / "data" / "dmii" / "prev_vol_cache.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SSL_CTX = ssl._create_unverified_context()


def _now_tw() -> dt.datetime:
    return dt.datetime.now(TST)


def _calc_elapsed_ratio(now: dt.datetime) -> float:
    m = now.hour * 60 + now.minute
    if m < 9 * 60 or m >= 13 * 60 + 30:
        return 1.0
    elapsed = max(1, m - 9 * 60)
    return min(1.0, elapsed / 270.0)


def _is_valid_code(code: str) -> bool:
    if not code or not code.isdigit() or len(code) < 4:
        return False
    return len(code) == 4 or code.startswith("00")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _http_get_json(url: str, timeout: int = 18, headers: dict[str, str] | None = None) -> Any:
    hdrs = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("+", "")
    if not s or s in ("-", "--", "---", "----", "X", "除權", "除息", "除權息"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None  # exclude NaN/Inf
    except Exception:
        return None


def _parse_mis_price(it: dict[str, Any], prev: float) -> float:
    """從 MIS 欄位取有效最新價：z -> 買一價 b -> 賣一價 a -> 昨收(若量=0)。"""
    z = _parse_float(it.get("z"))
    if z is not None and z > 0:
        return z
    for key in ("b", "a"):
        raw = str(it.get(key) or "")
        for part in raw.split("_"):
            p = _parse_float(part)
            if p is not None and p > 0:
                return p
    return prev if prev > 0 else 0.0


def _fetch_twse_mi_index_date(target_date: dt.date) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """抓取證交所指定日期收盤行情 MI_INDEX（上市普通股 + ETF）。"""
    d_str = target_date.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d_str}&type=ALLBUT0999&response=json"
    out: list[dict[str, Any]] = []
    markets: dict[str, str] = {}
    try:
        j = _http_get_json(url, timeout=20)
    except Exception as exc:
        print(f"::warning::TWSE MI_INDEX {d_str} failed: {exc}", file=sys.stderr)
        return out, markets

    if str(j.get("stat") or "").upper() != "OK":
        return out, markets

    for tb in j.get("tables") or []:
        title = str(tb.get("title") or "")
        if "每日收盤行情" not in title:
            continue
        for row in tb.get("data") or []:
            if not isinstance(row, list) or len(row) < 11:
                continue
            code = str(row[0]).strip()
            if not _is_valid_code(code):
                continue
            markets[code] = "tse"
            close = _parse_float(row[8])
            if close is None or close <= 0:
                continue
            vol_shares = _parse_float(row[2]) or 0.0
            sign_raw = str(row[9] or "")
            diff = _parse_float(row[10]) or 0.0
            if "+" in sign_raw:
                chg = diff
            elif "-" in sign_raw:
                chg = -diff
            else:
                chg = 0.0
            prev = round(close - chg, 2)
            if prev <= 0:
                prev = close
            out.append({
                "id": code,
                "name": str(row[1]).strip() or code,
                "market": "tse",
                "close": close,
                "previousClose": prev,
                "volume": int(round(vol_shares / 1000.0)),
                "previousVolume": 0,
            })
    return out, markets


def _fetch_tpex_daily_quotes_date(target_date: dt.date) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """抓取櫃買中心指定日期收盤行情 dailyQuotes（上櫃普通股 + ETF，含重試）。"""
    d_str = target_date.strftime("%Y/%m/%d")
    url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d_str}&id=&response=json"
    out: list[dict[str, Any]] = []
    markets: dict[str, str] = {}
    j = None
    for attempt in range(3):
        try:
            j = _http_get_json(url, timeout=30)
            break
        except Exception as exc:
            if attempt == 2:
                print(f"::warning::TPEX dailyQuotes {d_str} failed: {exc}", file=sys.stderr)
                return out, markets
            time.sleep(1.5 * (attempt + 1))
    if not isinstance(j, dict):
        return out, markets

    if str(j.get("stat") or "").lower() != "ok":
        return out, markets
    # 驗證回傳日期是否相符（避免休市日回傳空表或他日）
    resp_date = str(j.get("date") or "").replace("/", "").replace("-", "")
    if resp_date and resp_date != target_date.strftime("%Y%m%d"):
        return out, markets

    tables = j.get("tables") or []
    if not tables:
        return out, markets
    rows = tables[0].get("data") or []
    for row in rows:
        if not isinstance(row, list) or len(row) < 9:
            continue
        code = str(row[0]).strip()
        if not _is_valid_code(code):
            continue
        markets[code] = "otc"
        close = _parse_float(row[2])
        if close is None or close <= 0:
            continue
        chg = _parse_float(row[3])
        if chg is None:
            chg = 0.0
        prev = round(close - chg, 2)
        if prev <= 0:
            prev = close
        vol_shares = _parse_float(row[8]) or 0.0
        out.append({
            "id": code,
            "name": str(row[1]).strip() or code,
            "market": "otc",
            "close": close,
            "previousClose": prev,
            "volume": int(round(vol_shares / 1000.0)),
            "previousVolume": 0,
        })
    return out, markets


def _fetch_official_eod_date(target_date: dt.date) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """抓取指定日期上市＋上櫃官方收盤定稿。"""
    tse_rows, tse_m = _fetch_twse_mi_index_date(target_date)
    if len(tse_rows) < 500:
        return [], {}
    otc_rows, otc_m = _fetch_tpex_daily_quotes_date(target_date)
    seen = {r["id"] for r in tse_rows}
    merged = list(tse_rows)
    markets = dict(tse_m)
    for r in otc_rows:
        if r["id"] not in seen:
            seen.add(r["id"])
            merged.append(r)
    for k, v in otc_m.items():
        if k not in markets:
            markets[k] = v
    return merged, markets


def _fetch_latest_official_eod(
    start_date: dt.date, max_lookback: int = 20
) -> tuple[list[dict[str, Any]], dict[str, str], str, str]:
    """從 start_date 往前找最近一個有官方收盤定稿的交易日（跳過週末與台灣國定假日，涵蓋春節長假）。"""
    for delta in range(max_lookback):
        d = start_date - dt.timedelta(days=delta)
        if not _is_tw_trading_day(d):
            continue
        rows, markets = _fetch_official_eod_date(d)
        if len(rows) >= 500:
            src = "twse_mi+tpex_dq" if any(m == "otc" for m in markets.values()) else "twse_mi"
            return rows, markets, d.isoformat(), src
        time.sleep(0.25)
    return [], {}, "", ""


def _fetch_twse_mis_intraday(markets: dict[str, str], batch_size: int = 90) -> tuple[list[dict[str, Any]], str, str]:
    """使用證交所官方盤中即時 MIS 分批抓取全市場上市＋上櫃即時價與即時成交量。"""
    if not markets:
        return [], "", ""

    ex_list = [
        f"{mkt}_{code}.tw"
        for code, mkt in sorted(markets.items())
        if mkt in ("tse", "otc") and _is_valid_code(code)
    ]
    if not ex_list:
        return [], "", ""

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    date_votes: dict[str, int] = {}
    errs = 0

    for i in range(0, len(ex_list), batch_size):
        chunk = ex_list[i : i + batch_size]
        url = (
            "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch="
            + "|".join(chunk)
            + "&json=1&delay=0"
        )
        j = None
        for attempt in range(2):
            try:
                j = _http_get_json(url, timeout=14, headers={"Referer": "https://mis.twse.com.tw/stock/fibest.jsp"})
                if isinstance(j, dict) and j.get("msgArray") is not None:
                    break
            except Exception as exc:
                if attempt == 1:
                    errs += 1
                    print(f"::warning::MIS batch {i} failed: {exc}", file=sys.stderr)
                else:
                    time.sleep(0.6)
        if not isinstance(j, dict):
            continue

        for it in j.get("msgArray") or []:
            code = str(it.get("c") or "").strip()
            if not code or code in seen or not _is_valid_code(code):
                continue
            prev = _parse_float(it.get("y")) or 0.0
            close = _parse_mis_price(it, prev)
            vol = int(round(_parse_float(it.get("v")) or 0.0))
            if close <= 0 or prev <= 0:
                continue
            d_raw = str(it.get("d") or "").strip()
            if len(d_raw) == 8 and d_raw.isdigit():
                iso = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                date_votes[iso] = date_votes.get(iso, 0) + 1
            seen.add(code)
            out.append({
                "id": code,
                "name": str(it.get("n") or code).strip(),
                "market": str(it.get("ex") or markets.get(code) or "tse").strip(),
                "close": close,
                "previousClose": prev,
                "volume": vol,
                "previousVolume": 0,
            })

        time.sleep(0.25)

    if len(out) < 200:
        return [], "", ""

    data_date = max(date_votes.items(), key=lambda kv: kv[1])[0] if date_votes else ""
    src = f"twse_mis({len(out)},err={errs})" if errs else "twse_mis"
    return out, data_date, src


def _fetch_wantgoo() -> tuple[list[dict[str, Any]], str]:
    url = "https://www.wantgoo.com/investrue/all-quote-info"
    hdrs = {
        "User-Agent": UA,
        "Referer": "https://www.wantgoo.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    try:
        from curl_cffi import requests as cffi_req  # type: ignore

        for imp in ("chrome124", "chrome120", "safari17_0"):
            try:
                r = cffi_req.get(url, headers=hdrs, impersonate=imp, timeout=15)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list) and len(data) > 200:
                        return data, f"wantgoo({imp})"
            except Exception:
                continue
    except Exception:
        pass

    try:
        data = _http_get_json(url, timeout=15, headers=hdrs)
        if isinstance(data, list) and len(data) > 200:
            return data, "wantgoo(urllib)"
    except Exception as exc:
        print(f"::warning::wantgoo fetch failed: {exc}", file=sys.stderr)
    return [], ""


def _fetch_openapi_fallback() -> tuple[list[dict[str, Any]], dict[str, str], str]:
    """最後備援：證交所 + 櫃買中心 OpenAPI。"""
    out: list[dict[str, Any]] = []
    markets: dict[str, str] = {}
    seen: set[str] = set()
    try:
        arr = _http_get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", timeout=18)
        for x in arr:
            code = str(x.get("Code") or "").strip()
            if not _is_valid_code(code):
                continue
            markets[code] = "tse"
            cl = _parse_float(x.get("ClosingPrice"))
            chg = _parse_float(x.get("Change")) or 0.0
            vol_s = _parse_float(x.get("TradeVolume")) or 0.0
            if cl is None or cl <= 0:
                continue
            pv = round(cl - chg, 2)
            if pv <= 0:
                pv = cl
            seen.add(code)
            out.append({
                "id": code,
                "name": str(x.get("Name") or code).strip(),
                "market": "tse",
                "close": cl,
                "previousClose": pv,
                "volume": int(round(vol_s / 1000.0)),
                "previousVolume": 0,
            })
    except Exception as exc:
        print(f"::warning::TWSE OpenAPI fallback failed: {exc}", file=sys.stderr)

    try:
        arr = _http_get_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", timeout=22)
        for y in arr:
            code = str(y.get("SecuritiesCompanyCode") or "").strip()
            if not code or code in seen or not _is_valid_code(code):
                continue
            markets[code] = "otc"
            cl = _parse_float(y.get("Close"))
            chg = _parse_float(y.get("Change")) or 0.0
            vol_s = _parse_float(y.get("TradingShares")) or 0.0
            if cl is None or cl <= 0:
                continue
            pv = round(cl - chg, 2)
            if pv <= 0:
                pv = cl
            seen.add(code)
            out.append({
                "id": code,
                "name": str(y.get("CompanyName") or code).strip(),
                "market": "otc",
                "close": cl,
                "previousClose": pv,
                "volume": int(round(vol_s / 1000.0)),
                "previousVolume": 0,
            })
    except Exception as exc:
        print(f"::warning::TPEX OpenAPI fallback failed: {exc}", file=sys.stderr)

    return out, markets, ("twse+tpex_openapi" if out else "")


def _backfill_close_hist(
    hist_days: dict[str, dict[str, list[float]]],
    markets: dict[str, str],
    ref_date: dt.date,
    need_past_days: int = 5,
    max_lookback: int = 30,
) -> int:
    """確保 close_hist.json 至少有 need_past_days 個早於 ref_date 的完整交易日（含上市＋上櫃，涵蓋春節長假）。"""
    ref_iso = ref_date.isoformat()

    def _valid_past() -> list[str]:
        return sorted(
            d for d, snap in hist_days.items()
            if d < ref_iso and isinstance(snap, dict) and len(snap) >= 1500
        )

    if len(_valid_past()) >= need_past_days:
        return 0

    added = 0
    for delta in range(1, max_lookback + 1):
        if len(_valid_past()) >= need_past_days:
            break
        d = ref_date - dt.timedelta(days=delta)
        if not _is_tw_trading_day(d):
            continue
        d_iso = d.isoformat()
        existing = hist_days.get(d_iso)
        if isinstance(existing, dict) and len(existing) >= 1500:
            continue
        rows, day_mkts = _fetch_official_eod_date(d)
        if len(rows) >= 1000:
            snap = {r["id"]: [round(float(r["close"]), 2), int(r["volume"])] for r in rows}
            hist_days[d_iso] = snap
            for k, v in day_mkts.items():
                markets.setdefault(k, v)
            added += 1
            print(f"[update_dmii_rankings] backfilled {d_iso}: {len(snap)} symbols")
        time.sleep(0.35)
    return added


def _fmt_price(v: float) -> str:
    s = f"{v:.2f}"
    return s.rstrip("0").rstrip(".")



GMMA_FAST_PERIODS = (3, 5, 8, 10, 12, 15)
GMMA_SLOW_PERIODS = (30, 35, 40, 45, 50, 60)


def _ema_series(closes: list[float], period: int) -> list[float]:
    if not closes:
        return []
    k = 2.0 / (period + 1.0)
    out = [closes[0]]
    prev = closes[0]
    for c in closes[1:]:
        prev = c * k + prev * (1.0 - k)
        out.append(prev)
    return out


def _gmma_bands(closes: list[float]) -> tuple[list[float], list[float]]:
    fast_all = [_ema_series(closes, p) for p in GMMA_FAST_PERIODS]
    slow_all = [_ema_series(closes, p) for p in GMMA_SLOW_PERIODS]
    n = len(closes)
    fast_max = [max(s[i] for s in fast_all) for i in range(n)]
    slow_min = [min(s[i] for s in slow_all) for i in range(n)]
    return fast_max, slow_min


def _gmma_first_touch_indices(closes: list[float]) -> list[int]:
    n = len(closes)
    if n < 62:
        return []
    fast_max, slow_min = _gmma_bands(closes)
    hits: list[int] = []
    for i in range(1, n):
        if fast_max[i - 1] < slow_min[i - 1] and fast_max[i] >= slow_min[i]:
            hits.append(i)
    return hits


def _fetch_yahoo_chart_closes(
    yahoo_sym: str, rng: str, interval: str, adjusted: bool = False
) -> tuple[list[tuple[str, float]], float]:
    """抓 Yahoo Chart 收盤序列（1d 採用 adjclose 還原權息並禁止與原始價混排；15m 合併 13:30 零量尾棒至 13:15）。
    回傳 (points, last_adj_ratio)，其中 last_adj_ratio 供縫合即時價時同步縮放。
    """
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sym}"
        f"?range={rng}&interval={interval}&includePrePost=false"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            return [], 1.0
        r0 = res[0]
        ts_list = r0.get("timestamp") or []
        q0 = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
        closes = q0.get("close") or []
        adj_list = None
        if adjusted and interval == "1d":
            adj_blocks = (r0.get("indicators") or {}).get("adjclose") or []
            if adj_blocks and isinstance(adj_blocks[0], dict):
                adj_list = adj_blocks[0].get("adjclose")

        first_valid_ratio: float | None = None
        if adj_list is not None:
            for idx_r in range(min(len(closes), len(adj_list))):
                rc = closes[idx_r]
                ra = adj_list[idx_r]
                if rc is not None and ra is not None:
                    try:
                        rc_f, ra_f = float(rc), float(ra)
                        if math.isfinite(rc_f) and math.isfinite(ra_f) and rc_f > 0.0 and ra_f > 0.0:
                            rr = ra_f / rc_f
                            if 0.05 < rr < 20.0:
                                first_valid_ratio = rr
                                break
                    except Exception:
                        pass
        use_adj = first_valid_ratio is not None
        last_valid_ratio = first_valid_ratio if first_valid_ratio is not None else 1.0

        out: list[tuple[str, float]] = []
        seen: dict[str, int] = {}
        for idx, ts in enumerate(ts_list):
            if ts is None or idx >= len(closes) or closes[idx] is None:
                continue
            try:
                c = float(closes[idx])
            except Exception:
                continue
            if not math.isfinite(c) or c <= 0.0:
                continue
            if use_adj:
                cur_ratio = last_valid_ratio
                if adj_list is not None and idx < len(adj_list) and adj_list[idx] is not None:
                    try:
                        ac = float(adj_list[idx])
                        if math.isfinite(ac) and ac > 0.0:
                            rr = ac / c
                            if 0.05 < rr < 20.0:
                                cur_ratio = rr
                                last_valid_ratio = rr
                    except Exception:
                        pass
                c *= cur_ratio
            d_local = dt.datetime.fromtimestamp(int(ts), TST)
            if interval == "1d":
                t_key = d_local.strftime("%Y-%m-%d")
            else:
                t_key = d_local.strftime("%Y-%m-%d %H:%M")
                if interval == "15m" and t_key[11:16] >= "13:30":
                    t_key = t_key[:11] + "13:15"
            if t_key in seen:
                out[seen[t_key]] = (t_key, c)
            else:
                seen[t_key] = len(out)
                out.append((t_key, c))
        return out, (last_valid_ratio if use_adj else 1.0)
    except Exception:
        return [], 1.0


def _aggregate_weekly_closes(daily_pts: list[tuple[str, float]]) -> list[float]:
    weeks: dict[tuple[int, int], float] = {}
    order: list[tuple[int, int]] = []
    for d_str, c in daily_pts:
        iso = dt.date.fromisoformat(d_str[:10]).isocalendar()
        wk = (iso[0], iso[1])
        if wk not in weeks:
            order.append(wk)
        weeks[wk] = c
    return [weeks[wk] for wk in order]


def _check_gmma_touch_one(
    row: dict[str, Any], market: str, data_date: str
) -> tuple[dict[str, Any] | None, bool]:
    code = row["code"]
    live_px = float(row.get("close") or 0.0)
    if not math.isfinite(live_px):
        live_px = 0.0
    suffix = ".TWO" if market == "otc" else ".TW"
    ysym = f"{code}{suffix}"
    tfs: list[str] = []
    t15 = ""

    # 1d & 1w from a single 3y/1d adjusted fetch (aligned 1:1 with desktop)
    daily_pts, adj_ratio = _fetch_yahoo_chart_closes(ysym, "3y", "1d", adjusted=True)
    fetched_ok = bool(daily_pts)
    if daily_pts and live_px > 0 and data_date:
        r_use = adj_ratio if (math.isfinite(adj_ratio) and 0.05 < adj_ratio < 20.0) else 1.0
        adj_live_px = live_px * r_use
        if daily_pts[-1][0] == data_date:
            daily_pts[-1] = (data_date, adj_live_px)
        elif daily_pts[-1][0] < data_date:
            try:
                if _is_tw_trading_day(dt.date.fromisoformat(data_date)):
                    daily_pts.append((data_date, adj_live_px))
            except Exception:
                pass
    if len(daily_pts) >= 62:
        d_closes = [c for _, c in daily_pts]
        d_hits = _gmma_first_touch_indices(d_closes)
        if d_hits and d_hits[-1] == len(d_closes) - 1:
            tfs.append("1d")
        w_closes = _aggregate_weekly_closes(daily_pts)
        if len(w_closes) >= 62:
            w_hits = _gmma_first_touch_indices(w_closes)
            if w_hits and w_hits[-1] == len(w_closes) - 1:
                tfs.append("1w")

    # 15m from 1mo/15m fetch: first touch on data_date & still touching at latest bar
    m15_pts, _ = _fetch_yahoo_chart_closes(ysym, "1mo", "15m", adjusted=False)
    if m15_pts:
        fetched_ok = True
    if m15_pts and live_px > 0 and data_date and m15_pts[-1][0][:10] == data_date:
        m15_pts[-1] = (m15_pts[-1][0], live_px)
    if len(m15_pts) >= 62:
        last_day = m15_pts[-1][0][:10]
        if (not data_date) or (last_day == data_date):
            m_closes = [c for _, c in m15_pts]
            fast_max, slow_min = _gmma_bands(m_closes)
            if fast_max[-1] >= slow_min[-1]:
                for i in range(1, len(m_closes)):
                    if fast_max[i - 1] < slow_min[i - 1] and fast_max[i] >= slow_min[i]:
                        bar_day = m15_pts[i][0][:10]
                        if bar_day == last_day:
                            tfs.insert(0, "15m")
                            t15 = m15_pts[i][0][11:16] if len(m15_pts[i][0]) >= 16 else m15_pts[i][0]
                            break

    if not tfs:
        return None, fetched_ok
    label_map = {"15m": "15分", "1d": "日線", "1w": "週線"}
    return (
        {
            "code": code,
            "name": row["name"],
            "close": _fmt_price(row["close"]),
            "pct": round(row["pct"], 2),
            "metric": "+".join(label_map[t] for t in tfs),
            "tfs": tfs,
            "t15": t15,
            "_sort": (
                len(tfs),
                row["pct"],
                row["vol"],
            ),
        },
        fetched_ok,
    )


def _scan_gmma_touch(
    rows: list[dict[str, Any]],
    markets: dict[str, str],
    data_date: str = "",
    max_candidates: int = 120,
) -> tuple[list[dict[str, Any]], int, int]:
    pool = [r for r in rows if not r["is_etf"] and r["vol"] >= 1000 and r["pct"] >= -0.5]
    if len(pool) < max_candidates:
        seen = {r["code"] for r in pool}
        extra = [r for r in rows if not r["is_etf"] and r["vol"] >= 500 and r["code"] not in seen]
        pool.extend(extra)
    candidates = sorted(
        pool,
        key=lambda r: (1 if r["pct"] >= 0 else 0, r["vol"]),
        reverse=True,
    )[:max_candidates]

    hits: list[dict[str, Any]] = []
    ok_count = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(_check_gmma_touch_one, r, markets.get(r["code"], "tse"), data_date) for r in candidates]
        for fut in as_completed(futs):
            try:
                res, ok = fut.result()
                if ok:
                    ok_count += 1
                if res:
                    hits.append(res)
            except Exception:
                pass
    hits.sort(key=lambda x: x["_sort"], reverse=True)
    for h in hits:
        h.pop("_sort", None)
    # 輸出全量命中清單（上限本就 <=120），由前端依週期先計數篩選再截前 50，與電腦版 1:1 對齊
    return hits, ok_count, len(candidates)


def main() -> int:
    ap = argparse.ArgumentParser(description="更新 DMII 好神通八大排行 JSON")
    ap.add_argument("--out", required=True, help="輸出 rankings.json 路徑")
    ap.add_argument("--hist", required=True, help="歷史收盤與成交量滾動檔 close_hist.json 路徑")
    ap.add_argument("--prev-rankings", default="", help="上一版 rankings.json 路徑（Yahoo 全失敗時保留舊 gmma_touch）")
    ap.add_argument(
        "--mode",
        choices=("auto", "intraday", "eod"),
        default="auto",
        help="抓取模式：auto（盤中 MIS／盤後官方定稿）、intraday（強制 MIS）、eod（強制官方定稿）",
    )
    args = ap.parse_args()

    now = _now_tw()
    today_date = now.date()
    today_iso = today_date.isoformat()
    is_today_td = _is_tw_trading_day(today_date)
    elapsed_ratio = _calc_elapsed_ratio(now) if is_today_td else 1.0
    hm = now.hour * 60 + now.minute
    is_intraday_window = is_today_td and (9 * 60 <= hm <= 13 * 60 + 35)

    mode = args.mode
    if mode == "auto":
        mode = "intraday" if is_intraday_window else "eod"

    hist_path = Path(args.hist)
    hist_obj = _load_json(hist_path)
    hist_days: dict[str, dict[str, list[float]]] = (
        hist_obj.get("days") if isinstance(hist_obj.get("days"), dict) else {}
    )
    markets: dict[str, str] = (
        hist_obj.get("markets") if isinstance(hist_obj.get("markets"), dict) else {}
    )

    raw_list: list[dict[str, Any]] = []
    src = ""
    data_date = today_iso
    is_eod_official = False

    if mode == "intraday":
        # 若尚無全市場上市＋上櫃代碼映射，先從最近一日官方定稿建立一次
        if len(markets) < 1500:
            _, latest_mkts, _, _ = _fetch_latest_official_eod(today_date, max_lookback=10)
            markets.update(latest_mkts)
        raw_list, mis_date, src = _fetch_twse_mis_intraday(markets)
        if mis_date:
            data_date = mis_date
        if not raw_list:
            raw_list, src = _fetch_wantgoo()
        if not raw_list:
            raw_list, latest_mkts, eod_date, src = _fetch_latest_official_eod(today_date)
            markets.update(latest_mkts)
            if eod_date:
                data_date = eod_date
                is_eod_official = True
    else:
        # 盤後定稿模式：
        # 1) 先嘗試今日（若為交易日）官方定稿 MI_INDEX + dailyQuotes
        if is_today_td:
            today_rows, today_mkts = _fetch_official_eod_date(today_date)
            if len(today_rows) >= 500:
                raw_list = today_rows
                markets.update(today_mkts)
                data_date = today_iso
                src = "twse_mi+tpex_dq" if any(m == "otc" for m in today_mkts.values()) else "twse_mi"
                is_eod_official = True

        # 2) 若交易日 13:36–14:34 今日官方定稿尚未出爐，先用證交所即時 MIS 取 13:30 收盤即時快照
        if not raw_list and is_today_td and (13 * 60 + 36 <= hm < 14 * 60 + 35):
            if len(markets) < 1500:
                _, latest_mkts, _, _ = _fetch_latest_official_eod(today_date - dt.timedelta(days=1))
                markets.update(latest_mkts)
            raw_list, mis_date, src = _fetch_twse_mis_intraday(markets)
            if mis_date:
                data_date = mis_date

        # 3) 若今日休市（或假日／14:35 後仍無今日定稿），往前找最近一個交易日官方定稿
        if not raw_list:
            raw_list, latest_mkts, eod_date, src = _fetch_latest_official_eod(today_date)
            markets.update(latest_mkts)
            if eod_date:
                data_date = eod_date
                is_eod_official = True

        # 4) 最後備援：OpenAPI
        if not raw_list:
            raw_list, api_mkts, src = _fetch_openapi_fallback()
            markets.update(api_mkts)

    if not raw_list:
        print("::warning::update_dmii_rankings: all sources failed", file=sys.stderr)
        return 1

    # 確保 close_hist.json 有至少 5 個早於 data_date 的完整過去交易日
    try:
        ref_dt = dt.date.fromisoformat(data_date)
    except Exception:
        ref_dt = today_date
        data_date = today_iso
    _backfill_close_hist(hist_days, markets, ref_dt, need_past_days=5)

    # 若資料日期早於今日（例如休市日顯示前一交易日收盤），elapsed_ratio 應為 1.0
    if data_date < today_iso or is_eod_official:
        elapsed_ratio = 1.0

    shares_raw = _load_json(SHARES_FILE)
    shares_map: dict[str, Any] = shares_raw.get("shares") if isinstance(shares_raw.get("shares"), dict) else shares_raw

    ref5d_raw = _load_json(REF5D_FILE)
    ref5d_static: dict[str, Any] = ref5d_raw.get("prices") if isinstance(ref5d_raw.get("prices"), dict) else ref5d_raw

    prev_vol_raw = _load_json(PREV_VOL_FILE)
    prev_vol_static: dict[str, Any] = prev_vol_raw.get("volumes") if isinstance(prev_vol_raw.get("volumes"), dict) else {}
    ratio_static: dict[str, Any] = prev_vol_raw.get("vol_ratios") if isinstance(prev_vol_raw.get("vol_ratios"), dict) else {}

    # 依 data_date 取過去交易日，計算最新 5 日基準價與前一日成交張數
    past_dates = sorted(d for d in hist_days.keys() if d < data_date and isinstance(hist_days[d], dict) and hist_days[d])
    ref5d_dynamic: dict[str, float] = {}
    if len(past_dates) >= 5:
        base_d = past_dates[-5]
        for code, pair in hist_days[base_d].items():
            if isinstance(pair, list) and pair and pair[0] > 0:
                ref5d_dynamic[code] = float(pair[0])
    prev_day_vols: dict[str, int] = {}
    if past_dates:
        y_d = past_dates[-1]
        for code, pair in hist_days[y_d].items():
            if isinstance(pair, list) and len(pair) >= 2 and pair[1] > 0:
                prev_day_vols[code] = int(pair[1])

    rows: list[dict[str, Any]] = []
    today_snap: dict[str, list[float]] = {}
    for it in raw_list:
        code = str(it.get("id") or it.get("stockNo") or "").strip()
        if not _is_valid_code(code):
            continue
        is_etf = code.startswith("00")
        close = _parse_float(it.get("close") if it.get("close") is not None else it.get("price")) or 0.0
        prev = _parse_float(
            it.get("flat") if it.get("flat") is not None else (it.get("previousClose") if it.get("previousClose") is not None else it.get("yesterdayClose"))
        ) or 0.0
        vol = int(round(_parse_float(it.get("volume")) or 0.0))
        prev_vol = int(round(_parse_float(
            it.get("previousVolume") if it.get("previousVolume") is not None else (it.get("prevVolume") if it.get("prevVolume") is not None else it.get("yesterdayVolume"))
        ) or 0.0))
        if close <= 0 or prev <= 0:
            continue

        today_snap[code] = [round(close, 2), vol]
        if prev_vol <= 0:
            prev_vol = prev_day_vols.get(code) or int(prev_vol_static.get(code) or 0)

        pct = (close - prev) / prev * 100.0
        vol_mult = (vol / prev_vol) if prev_vol > 0 else float(ratio_static.get(code) or 0.0)
        vol_ratio = (vol / (prev_vol * elapsed_ratio)) if (prev_vol > 0 and elapsed_ratio > 0) else vol_mult
        shares = float(shares_map.get(code) or 0)
        turnover = (vol * 1000.0 / shares * 100.0) if shares > 0 else 0.0
        ref5 = ref5d_dynamic.get(code) or float(ref5d_static.get(code) or 0)
        pct_5d = ((close - ref5) / ref5 * 100.0) if ref5 > 0 else None
        if pct_5d is not None and (pct_5d < -50.0 or pct_5d > 80.0):
            pct_5d = None

        rows.append({
            "code": code,
            "name": str(it.get("name") or code).strip(),
            "is_etf": is_etf,
            "close": close,
            "pct": pct,
            "vol": vol,
            "prev_vol": prev_vol,
            "vol_ratio": vol_ratio,
            "vol_mult": vol_mult,
            "turnover": turnover,
            "pct_5d": pct_5d,
        })

    # 依電腦版 dmii_stock_overlay.py 好神通規則產出八大排行
    def pack(items: list[dict[str, Any]], fmt_fn) -> list[dict[str, Any]]:
        return [
            {
                "code": r["code"],
                "name": r["name"],
                "close": _fmt_price(r["close"]),
                "pct": round(r["pct"], 2),
                "metric": fmt_fn(r),
            }
            for r in items[:50]
        ]

    b_vol_ratio = sorted(
        [r for r in rows if not r["is_etf"] and r["prev_vol"] >= 1000 and r["vol_ratio"] > 0],
        key=lambda r: (r["vol_ratio"], r["vol"]),
        reverse=True,
    )
    b_turnover = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000 and 0 < r["turnover"] < 500],
        key=lambda r: (r["turnover"], r["vol"]),
        reverse=True,
    )
    b_vol_surge = sorted(
        [
            r for r in rows
            if not r["is_etf"] and r["prev_vol"] >= 500 and r["vol"] >= 1000
            and (r["vol_mult"] >= 1.5 or r["vol_ratio"] >= 1.8)
        ],
        key=lambda r: (r["vol_mult"], r["vol"]),
        reverse=True,
    )
    if not b_vol_surge:
        b_vol_surge = sorted(
            [r for r in rows if not r["is_etf"] and r["vol"] >= 1000 and r["vol_mult"] > 1.0],
            key=lambda r: (r["vol_mult"], r["vol"]),
            reverse=True,
        )
    b_etf = sorted(
        [r for r in rows if r["is_etf"] and r["vol"] >= 500],
        key=lambda r: (r["pct"], r["vol"]),
        reverse=True,
    )
    b_strong = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000],
        key=lambda r: (r["pct"], r["vol"]),
        reverse=True,
    )
    b_weak = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000],
        key=lambda r: (r["pct"], -r["vol"]),
    )
    b_strong_5d = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 500 and r["pct_5d"] is not None],
        key=lambda r: (r["pct_5d"], r["vol"]),
        reverse=True,
    )
    b_weak_5d = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 500 and r["pct_5d"] is not None],
        key=lambda r: (r["pct_5d"], -r["vol"]),
    )

    gmma_items, gmma_ok, gmma_total = _scan_gmma_touch(rows, markets, data_date=data_date, max_candidates=120)
    gmma_board: dict[str, Any] = {"col_label": "觸發週期", "items": gmma_items}
    if gmma_total > 0 and gmma_ok == 0:
        gmma_board["stale"] = True
        gmma_board["error"] = "Yahoo 掃描全數失敗"
        prev_rk_path = Path(args.prev_rankings) if args.prev_rankings else None
        if prev_rk_path and prev_rk_path.is_file():
            prev_rk = _load_json(prev_rk_path)
            prev_gmma = ((prev_rk.get("boards") or {}).get("gmma_touch") or {}).get("items")
            if isinstance(prev_gmma, list) and prev_gmma:
                gmma_board["items"] = prev_gmma
                print("::warning::gmma_touch Yahoo scan failed completely; preserved previous items", file=sys.stderr)

    boards = {
        "vol_ratio": {"col_label": "量比", "items": pack(b_vol_ratio, lambda r: f"{r['vol_ratio']:.2f}x")},
        "turnover": {"col_label": "周轉率%", "items": pack(b_turnover, lambda r: f"{r['turnover']:.2f}%")},
        "vol_surge": {"col_label": "放量倍數", "items": pack(b_vol_surge, lambda r: f"{r['vol_mult']:.2f}x")},
        "etf": {"col_label": "成交張數", "items": pack(b_etf, lambda r: f"{r['vol']:,}")},
        "strong": {"col_label": "成交張數", "items": pack(b_strong, lambda r: f"{r['vol']:,}")},
        "weak": {"col_label": "成交張數", "items": pack(b_weak, lambda r: f"{r['vol']:,}")},
        "strong_5d": {"col_label": "5日漲跌", "items": pack(b_strong_5d, lambda r: f"{r['pct_5d']:+.1f}%")},
        "weak_5d": {"col_label": "5日漲跌", "items": pack(b_weak_5d, lambda r: f"{r['pct_5d']:+.1f}%")},
        "gmma_touch": gmma_board,
    }

    now_hm = now.strftime("%H:%M:%S")
    payload = {
        "schema": "dmii-rankings-v1",
        "date": data_date,
        "updated_at": now_hm,
        "updated_tst": now.strftime("%Y-%m-%d %H:%M"),
        "source": src,
        "mode": mode,
        "elapsed_ratio": round(elapsed_ratio, 3),
        "total_symbols": len(rows),
        "boards": boards,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # 僅在官方盤後定稿時寫入該交易日收盤快照至 close_hist.json（保留近 10 日），避免盤中未收盤量覆蓋歷史定稿
    if is_eod_official and today_snap:
        hist_days[data_date] = today_snap
    keep = sorted(hist_days.keys())[-10:]
    hist_days = {k: hist_days[k] for k in keep}

    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(
        json.dumps(
            {
                "updated_tst": now.strftime("%Y-%m-%d %H:%M"),
                "markets": markets,
                "days": hist_days,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    counts = {k: len(v["items"]) for k, v in boards.items()}
    print(
        f"[update_dmii_rankings] OK mode={mode} date={data_date} src={src} "
        f"symbols={len(rows)} hist_days={len(hist_days)} elapsed={elapsed_ratio:.2f} counts={counts}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
