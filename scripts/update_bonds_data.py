#!/usr/bin/env python3
"""更新 data/bonds_dashboard.json（美債買點監控雷達）。免 API Key 的官方公開來源：

  FRED fredgraph.csv      T10Y2Y / DGS10 / DGS2（近 3 年）、THREEFYTP10（近 5 年）。缺值以 "." 表示。
  TreasuryDirect TA_WS    auctioned JSON（主）：10 年期 Note、30 年期 Bond；FiscalData auctions_query 補舊場次，（含增額發行，以 original_security_term 篩選，
                          排除 TIPS 與浮動利率），各取最近 12 場。
  yfinance                SGOV IEF TLT 00679B.TWO 00687B.TWO

每個區塊獨立更新：任何來源失敗就保留該區塊舊資料並印出 ::warning::，一律 exit 0。
紅綠燈訊號每次都由（新或舊）資料重算，規則見 bonds.html 頁面「判定規則」。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "bonds_dashboard.json"
INVERSION_OUT = ROOT / "data" / "yield_inversion.json"
TPE = ZoneInfo("Asia/Taipei")
UA = {"User-Agent": "Mozilla/5.0 (compatible; mystery-levels-bonds/1.0; +https://github.com/xswcde12345-byte/mystery-levels)"}

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_SERIES = {"T10Y2Y": 3, "DGS10": 3, "DGS2": 3, "THREEFYTP10": 5}   # 年數
AUCTION_URL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
# TreasuryDirect 官方免 Key JSON：拍賣結果當天就有。FiscalData auctions_query 在 2026-12 檢查時停在 2026-10-22，
# 沒有 11 月、12 月的場次，所以 TreasuryDirect 為主、FiscalData 補齊較舊場次；兩者重疊場次的數字完全一致。
TD_URL = "https://www.treasurydirect.gov/TA_WS/securities/auctioned"
AUCTIONS = {"10Y": ("Note", "10-Year"), "30Y": ("Bond", "30-Year")}
AUCTION_N = 12
ETFS = [
    ("SGOV", "短債防禦", "iShares 0-3 個月美債 ETF", ["SGOV"], 0.2),
    ("IEF", "中債緩衝", "iShares 7-10 年美債 ETF", ["IEF"], 7.2),
    ("TLT", "長債交易", "iShares 20 年以上美債 ETF", ["TLT"], 16.5),
    ("00679B", "長債交易", "元大美債 20 年", ["00679B.TWO", "00679B.TW"], 16.5),
    ("00687B", "長債交易", "國泰 20 年美債", ["00687B.TWO", "00687B.TW"], 16.5),
]
FX_SYMBOL = "TWD=X"   # USD/TWD：數字上升＝台幣貶值

# 紅綠燈門檻（同步寫在 bonds.html）
STEEP_BP = 0.05      # 20 交易日利差變動 ≥ 5bp 視為趨陡/趨平
PARALLEL = 0.15      # 平行移動超過 15bp 才算方向性
TP_WARN = 0.5
TP_PULLBACK = 0.15
TP_RISE = 0.05       # 分配規則：期限溢價近 20 日上升 ≥ 0.05 個百分點才算「上升承壓」   # 距近 60 交易日高點回落 ≥ 0.15 個百分點視為轉折向下
BTC_RED = 2.4
BTC_YELLOW = 2.5
DEALER_RED = 20.0


def warn(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)


def retry(fn, tries: int = 4, wait: float = 5.0):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - upstream can fail in any way
            last = e
            time.sleep(wait * (i + 1))
    raise last  # type: ignore[misc]


# ---------------- FRED ----------------
def fetch_fred(sid: str, years: int | None = None) -> dict:
    import requests

    params = {"id": sid}
    if years is not None:
        params["cosd"] = (dt.date.today() - dt.timedelta(days=int(365.25 * years) + 20)).isoformat()

    def go():
        r = requests.get(FRED_URL, params=params, headers=UA, timeout=(15, 60))
        r.raise_for_status()
        return r.text

    rows = list(csv.reader(io.StringIO(retry(go))))
    if not rows or rows[0][1:] != [sid]:
        raise ValueError(f"unexpected CSV header {rows[:1]}")
    d, v = [], []
    for r in rows[1:]:
        if len(r) < 2 or r[1].strip() in (".", ""):
            continue
        try:
            v.append(round(float(r[1]), 4))
            d.append(r[0])
        except ValueError:
            continue
    if len(d) < 200:
        raise ValueError(f"only {len(d)} observations")
    return {"d": d, "v": v}


def _fetch_index_closes(symbol: str, start_date: str) -> dict[str, float]:
    import yfinance as yf

    def go():
        df = yf.Ticker(symbol).history(start=start_date, interval="1d", auto_adjust=False)
        if df is None or df.empty:
            raise ValueError("empty history")
        out = {ts.date().isoformat(): round(float(c), 1) for ts, c in df["Close"].items() if c is not None and c == c and c > 0}
        if len(out) < 500:
            raise ValueError(f"{symbol}: only {len(out)} closes")
        return out

    return retry(go, tries=3, wait=3)


def update_yield_inversion() -> None:
    """抓取 FRED T10Y2Y／T10Y3M 與美股 ^GSPC／^IXIC 完整歷史，對齊輸出 data/yield_inversion.json。"""
    try:
        old = json.loads(INVERSION_OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}

    old_d = old.get("d") or []
    maps = {
        "T10Y2Y": {d: v for d, v in zip(old_d, old.get("y2") or []) if v is not None},
        "T10Y3M": {d: v for d, v in zip(old_d, old.get("y3m") or []) if v is not None},
    }
    eq_maps = {
        "spx": {d: v for d, v in zip(old_d, old.get("spx") or []) if v is not None},
        "ixic": {d: v for d, v in zip(old_d, old.get("ixic") or []) if v is not None},
    }
    ok = 0
    for sid in ("T10Y2Y", "T10Y3M"):
        try:
            ser = fetch_fred(sid, None)
            maps[sid] = {d: round(v, 2) for d, v in zip(ser["d"], ser["v"])}
            print(f"FRED FULL {sid}: {len(ser['d'])} obs, {ser['d'][0]}..{ser['d'][-1]} = {round(ser['v'][-1], 2)}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            warn(f"FRED full {sid} fetch failed, keeping old data: {e}")

    if ok == 0 and not old:
        warn("yield_inversion: no data available; nothing written")
        return

    all_dates = sorted(set(maps["T10Y2Y"]) | set(maps["T10Y3M"]))
    if not all_dates:
        return

    for key, sym in (("spx", "^GSPC"), ("ixic", "^IXIC")):
        try:
            got = _fetch_index_closes(sym, all_dates[0])
            eq_maps[key] = got
            ld = max(got)
            print(f"INDEX FULL {sym}: {len(got)} obs, {min(got)}..{ld} = {got[ld]}")
        except Exception as e:  # noqa: BLE001
            warn(f"INDEX {sym} fetch failed, keeping old data: {e}")

    y2 = [maps["T10Y2Y"].get(d) for d in all_dates]
    y3m = [maps["T10Y3M"].get(d) for d in all_dates]
    spx = [eq_maps["spx"].get(d) for d in all_dates]
    ixic = [eq_maps["ixic"].get(d) for d in all_dates]

    def _latest(m: dict[str, float]) -> dict | None:
        if not m:
            return None
        ld = max(m)
        return {"date": ld, "value": m[ld]}

    new = {
        "latest": {"T10Y2Y": _latest(maps["T10Y2Y"]), "T10Y3M": _latest(maps["T10Y3M"])},
        "d": all_dates,
        "y2": y2,
        "y3m": y3m,
        "spx": spx,
        "ixic": ixic,
    }
    body_new = json.dumps(new, sort_keys=True)
    body_old = json.dumps({k: v for k, v in old.items() if k != "generated_at"}, sort_keys=True) if old else ""
    if body_new != body_old:
        new["generated_at"] = dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M") + " (Asia/Taipei)"
        INVERSION_OUT.parent.mkdir(parents=True, exist_ok=True)
        INVERSION_OUT.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"wrote {INVERSION_OUT} ({INVERSION_OUT.stat().st_size} bytes)")
    else:
        print("yield_inversion: no data change")


# ---------------- Treasury auctions ----------------
def f(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _row(date, issue, cusip, term, reopen, hy, btc, pd_, tot, soma, src) -> dict:
    pub = tot - soma      # 公開發行總額（不含聯準會 SOMA 增額認購）
    return {
        "date": date, "issue": issue, "cusip": cusip, "term": term, "reopening": reopen,
        "high_yield": hy, "btc": btc,
        "dealer_pct": round(pd_ / pub * 100, 2) if pub > 0 else None,        # 主要判定：占公開發行額（不含 SOMA）
        "dealer_pct_total": round(pd_ / tot * 100, 2),                       # 參考：占 total_accepted（含 SOMA）
        "total_bn": round(tot / 1e9, 2), "soma_bn": round(soma / 1e9, 2), "src": src,
    }


def fetch_auctions_td(sec_type: str, term: str) -> list[dict]:
    import requests

    def go():
        r = requests.get(TD_URL, params={"format": "json", "type": sec_type, "days": "420"}, headers=UA, timeout=(15, 60))
        r.raise_for_status()
        return r.json()

    out = []
    for x in retry(go):
        if x.get("originalSecurityTerm") != term or x.get("inflationProtected") != "No" or x.get("floatingRate") == "Yes":
            continue
        hy, btc = f(x.get("highYield")), f(x.get("bidToCoverRatio"))
        pd_ = (f(x.get("primaryDealersCompetitiveParAwarded")) or 0.0) + (f(x.get("primaryDealersNoncompetitiveParAwarded")) or 0.0)
        tot, soma = f(x.get("grandTotalParAwarded")), f(x.get("somaNoncompetitiveParAwarded")) or 0.0
        if hy is None or btc is None or not pd_ or not tot:
            continue          # 尚未公布結果的場次
        out.append(_row(x["competitiveAuctionCloseDate"][:10], (x.get("issueDate") or "")[:10] or None, x.get("cusip"),
                        x["securityTerm"], x.get("reopening") == "Yes", hy, btc, pd_, tot, soma, "TreasuryDirect"))
    return out


def fetch_auctions_fiscal(sec_type: str, term: str) -> list[dict]:
    import requests

    params = {
        "filter": f"security_type:eq:{sec_type},original_security_term:eq:{term},inflation_index_security:eq:No,floating_rate:eq:No",
        "sort": "-auction_date",
        "page[size]": str(AUCTION_N + 4),
        "fields": "auction_date,issue_date,cusip,security_type,security_term,original_security_term,reopening,high_yield,"
                  "bid_to_cover_ratio,primary_dealer_accepted,total_accepted,soma_accepted,comp_accepted",
    }

    def go():
        r = requests.get(AUCTION_URL, params=params, headers=UA, timeout=(15, 60))
        r.raise_for_status()
        return r.json()["data"]

    out = []
    for x in retry(go):
        hy, btc = f(x.get("high_yield")), f(x.get("bid_to_cover_ratio"))
        pd_, tot, soma = f(x.get("primary_dealer_accepted")), f(x.get("total_accepted")), f(x.get("soma_accepted")) or 0.0
        if hy is None or btc is None or pd_ is None or not tot:
            continue          # 尚未公布結果的場次
        out.append(_row(x["auction_date"], x.get("issue_date"), x.get("cusip"), x["security_term"],
                        x.get("reopening") == "Yes", hy, btc, pd_, tot, soma, "FiscalData"))
    return out


def fetch_auctions(sec_type: str, term: str) -> list[dict]:
    rows: dict[str, dict] = {}
    errs = []
    for name, fn in (("TreasuryDirect", fetch_auctions_td), ("FiscalData", fetch_auctions_fiscal)):
        try:
            got = fn(sec_type, term)
            print(f"  {name} {term}: {len(got)} auctions, latest {max((r['date'] for r in got), default=None)}")
            for r in got:
                rows.setdefault(r["date"], r)      # TreasuryDirect 優先
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {e}")
            warn(f"Treasury auctions {term} from {name} failed: {e}")
    out = sorted(rows.values(), key=lambda r: r["date"], reverse=True)
    if len(out) < AUCTION_N:
        raise ValueError(f"{sec_type} {term}: only {len(out)} auctions; {errs}")
    return out[:AUCTION_N]


# ---------------- ETFs ----------------
def _pct(a: float, b: float) -> float:
    return round((a / b - 1) * 100, 2)


def _yahoo_1d_us_etf_bar(sym: str) -> tuple[dt.date, float, float] | None:
    """Yahoo Finance 長區間日線表在美東收盤後數小時內常將最新日 ETF Close 留空；若單日表已出正式收盤價則補齊。"""
    if "." in sym:
        return None
    try:
        import requests
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import us_calendar as uc  # noqa: E402

        done = uc.last_completed_session()
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=1d&events=div%7Csplit",
            headers=UA,
            timeout=(10, 20),
        )
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        rm_ts = res.get("meta", {}).get("regularMarketTime") or 0
        rm_dt = dt.datetime.fromtimestamp(rm_ts, tz=uc.NY) if rm_ts else None
        ts_list = res.get("timestamp") or []
        cl_list = res["indicators"]["quote"][0].get("close") or []
        adj_list = ((res["indicators"].get("adjclose") or [{}])[0].get("adjclose")) or cl_list
        for idx, ts in enumerate(ts_list):
            d1 = dt.datetime.fromtimestamp(ts, tz=uc.NY).date()
            c1 = cl_list[idx] if idx < len(cl_list) else None
            a1 = adj_list[idx] if idx < len(adj_list) and adj_list[idx] is not None else c1
            if (
                c1 is not None
                and float(c1) > 0
                and d1 <= done
                and rm_dt is not None
                and rm_dt.date() == d1
                and (rm_dt.hour, rm_dt.minute) >= (13, 0)
            ):
                return d1, float(c1), float(a1)
    except Exception as e:  # noqa: BLE001
        warn(f"Yahoo 1d tail check for {sym} failed: {e}")
    return None


def fetch_etf(symbols: list[str]) -> dict:
    import yfinance as yf

    last_err = None
    for sym in symbols:
        try:
            def go():
                df = yf.Ticker(sym).history(period="3y", interval="1d", auto_adjust=False, actions=True)  # 報酬用 Adj Close（含息）
                if df is None or df.empty:
                    raise ValueError("empty history")
                return df

            df = retry(go, tries=3, wait=3)
            pts = [(ts.date(), float(c)) for ts, c in df["Close"].items() if c == c and c > 0]
            if len(pts) < 100:
                raise ValueError(f"only {len(pts)} closes")
            # 含息總報酬序列：Adj Close（已還原配息）；沒有該欄時退回 Close
            if "Adj Close" in df:
                adj = {ts.date(): float(a) for ts, a in df["Adj Close"].items() if a == a and a > 0}
            else:
                adj = {}
            tail = _yahoo_1d_us_etf_bar(sym)
            if tail and tail[0] > pts[-1][0]:
                pts.append((tail[0], tail[1]))
                adj[tail[0]] = tail[2]
            tr = [(d, adj.get(d, c)) for d, c in pts]
            ld, lc = pts[-1]
            m = ld.month - 1 or 12
            y = ld.year if ld.month > 1 else ld.year - 1
            try:
                one = dt.date(y, m, ld.day)
            except ValueError:
                one = dt.date(y, m, 28)
            trc = [c for _, c in tr]
            base1 = [c for d, c in tr if d <= one]
            base_y = [c for d, c in tr if d.year < ld.year]
            closes = [c for _, c in pts]
            peak = max(tr[-756:], key=lambda t: t[1])          # 回撤以含息序列計算
            ma20, ma60 = sum(closes[-20:]) / 20, sum(closes[-60:]) / 60
            # 近 12 個月配息（yfinance Dividends 欄），除以最新收盤價；沒有資料則為 None（之後套用備援）
            cutoff = ld - dt.timedelta(days=365)
            divs = 0.0
            if "Dividends" in df:
                for ts, dv in df["Dividends"].items():
                    if dv == dv and dv > 0 and ts.date() > cutoff:
                        divs += float(dv)
            return {
                "symbol": sym, "last_date": ld.isoformat(), "last_close": round(lc, 3),
                "m1_pct": _pct(trc[-1], base1[-1]) if base1 else None,        # 含息
                "ytd_pct": _pct(trc[-1], base_y[-1]) if base_y else None,     # 含息
                "chg20_pct": _pct(trc[-1], trc[-21]),                          # 含息
                "returns_basis": "含息總報酬（Adj Close）",
                "dd_pct": _pct(lc, peak[1]), "peak_date": peak[0].isoformat(), "peak_close": round(peak[1], 3),
                "ma20": round(ma20, 3), "ma60": round(ma60, 3),
                "below_ma20": round(lc, 2) < round(ma20, 2), "below_ma60": round(lc, 2) < round(ma60, 2),
                "ttm_div": round(divs, 4), "ttm_yield_pct": round(divs / lc * 100, 2) if divs > 0 else None,
            }
        except Exception as e:  # noqa: BLE001
            last_err = e
            warn(f"yfinance {sym} failed: {e}")
    raise ValueError(f"all symbols failed: {last_err}")


def fetch_fx() -> dict:
    import yfinance as yf

    def go():
        df = yf.Ticker(FX_SYMBOL).history(period="6mo", interval="1d", auto_adjust=False)
        if df is None or df.empty:
            raise ValueError("empty history")
        return df

    df = retry(go, tries=3, wait=3)
    pts = [(ts.date().isoformat(), round(float(c), 4)) for ts, c in df["Close"].items() if c == c and c > 0]
    if len(pts) < 60:
        raise ValueError(f"only {len(pts)} closes")
    cutoff = (dt.date.fromisoformat(pts[-1][0]) - dt.timedelta(days=92)).isoformat()
    full = pts
    pts = [p for p in pts if p[0] >= cutoff]
    return {"symbol": FX_SYMBOL, "d": [p[0] for p in pts], "v": [p[1] for p in pts],
            "last": full[-1][1], "last_date": full[-1][0], "chg20_pct": _pct(full[-1][1], full[-21][1])}


def resolve_yields(etfs: dict, fred: dict) -> None:
    """近 12 個月配息殖利率；缺資料備援：同系列 TLT 的殖利率 → 否則用 FRED 對應年期殖利率（SGOV=2Y、其餘=10Y）。"""
    tlt = etfs.get("TLT", {}).get("ttm_yield_pct")
    for k, e in etfs.items():
        if e.get("ttm_yield_pct"):
            e["yield_pct"], e["yield_src"] = e["ttm_yield_pct"], "近 12 個月配息 ÷ 最新收盤（yfinance）"
            continue
        if tlt and k in ("00679B", "00687B"):
            e["yield_pct"], e["yield_src"] = tlt, "備援：以 TLT 近 12 個月殖利率代替（yfinance 無配息資料）"
            continue
        sid = "DGS2" if k == "SGOV" else "DGS10"
        try:
            e["yield_pct"], e["yield_src"] = fred[sid]["v"][-1], f"備援：以 FRED {sid} 最新殖利率代替（yfinance 無配息資料）"
        except (KeyError, IndexError):
            e["yield_pct"], e["yield_src"] = None, "無資料"


def fx_split(etfs: dict, fx: dict | None) -> dict | None:
    """台股美債 ETF 近 20 日漲跌拆成「匯率」與「債價（以美元計）」兩部分：(1+台幣報酬) = (1+匯率變動)×(1+美元債價變動)。"""
    if not fx or "TLT" not in etfs:
        return None
    out = {}
    for k in ("00679B", "00687B"):
        e = etfs.get(k)
        if not e or e.get("chg20_pct") is None:
            continue
        tw, f_ = e["chg20_pct"], fx["chg20_pct"]
        bond = round(((1 + tw / 100) / (1 + f_ / 100) - 1) * 100, 2)
        out[k] = {"tw_chg20": tw, "fx_part": f_, "bond_part": bond, "tlt_chg20": etfs["TLT"]["chg20_pct"]}
    return out or None


# ---------------- signals ----------------
def light(level: str, title: str, text: str, **extra) -> dict:
    return {"light": level, "title": title, "text": text, **extra}


def sig_curve(fred: dict) -> dict | None:
    try:
        a, b = fred["DGS10"], fred["DGS2"]
        m2 = dict(zip(b["d"], b["v"]))
        common = [(d, v, m2[d]) for d, v in zip(a["d"], a["v"]) if d in m2]
        if len(common) < 25:
            return None
        d0, y10, y2 = common[-1]
        _, p10, p2 = common[-21]
        c10, c2 = round(y10 - p10, 3), round(y2 - p2, 3)
        spread = round(y10 - y2, 3)
        ds = round(c10 - c2, 3)
        nums = {"date": d0, "y10": y10, "y2": y2, "spread": spread, "chg10": c10, "chg2": c2, "chg_spread": ds}
        steep = ds >= STEEP_BP
        flat = ds <= -STEEP_BP
        if steep and c2 < 0 and abs(c2) >= abs(c10):
            lvl, name, why = "green", "牛陡", f"短率下行較多（2Y {c2:+.2f}、10Y {c10:+.2f}），曲線趨陡：降息預期推升長債，有利長債。"
        elif steep and c10 > 0 and abs(c10) > abs(c2):
            lvl, name, why = "red", "熊陡", f"長率上行較多（10Y {c10:+.2f}、2Y {c2:+.2f}），曲線趨陡：長債承壓。"
        elif steep:
            lvl, name, why = "yellow", "趨陡（方向不明）", f"曲線趨陡但無明顯主導腿（10Y {c10:+.2f}、2Y {c2:+.2f}）。"
        elif flat and c10 < 0 and abs(c10) >= abs(c2):
            lvl, name, why = "yellow", "牛平", f"長率下行較多（10Y {c10:+.2f}、2Y {c2:+.2f}），曲線趨平：長債價格有利，但常反映成長轉弱或偏緊的政策預期。"
        elif flat:
            lvl, name, why = "yellow", "熊平", f"短率上行較多（2Y {c2:+.2f}、10Y {c10:+.2f}），曲線趨平：升息預期壓抑，長債偏弱。"
        elif c10 <= -PARALLEL:
            lvl, name, why = "green", "平行下行", f"曲線形狀幾乎不變，但殖利率整體下移（10Y {c10:+.2f}）。"
        elif c10 >= PARALLEL:
            lvl, name, why = "red", "平行上行", f"曲線形狀幾乎不變，但殖利率整體上移（10Y {c10:+.2f}）。"
        else:
            lvl, name, why = "yellow", "持平盤整", f"20 日內利差與水位變動不大（10Y {c10:+.2f}、2Y {c2:+.2f}）。"
        if spread < 0:
            lvl = "yellow" if lvl == "green" else lvl
            name = f"倒掛／{name}"
            why = f"10Y−2Y 利差為 {spread:+.2f}（倒掛）。" + why
        elif abs(spread) < 0.2 and lvl == "green":
            pass
        return light(lvl, name, why, **nums)
    except Exception as e:  # noqa: BLE001
        warn(f"curve signal failed: {e}")
        return None


def sig_tp(fred: dict) -> dict | None:
    try:
        s = fred["THREEFYTP10"]
        v, d = s["v"], s["d"]
        cur, hi60 = v[-1], max(v[-60:])
        pull = round(hi60 - cur, 3)
        nums = {"date": d[-1], "value": cur, "high60": hi60, "pullback": pull}
        if cur > TP_WARN and pull >= TP_PULLBACK:
            return light("yellow", "高檔轉折向下（轉機）", f"期限溢價 {cur:.2f}% 仍高於 {TP_WARN}%，但已較近 60 日高點 {hi60:.2f}% 回落 {pull:.2f} 個百分點，長債壓力可能緩解。", **nums)
        if cur > TP_WARN:
            return light("red", "警戒（長債承壓）", f"期限溢價 {cur:.2f}% 高於 {TP_WARN}%，且距近 60 日高點 {hi60:.2f}% 僅回落 {pull:.2f} 個百分點，長債承壓。", **nums)
        if pull >= TP_PULLBACK:
            return light("green", "水位回落（轉機）", f"期限溢價 {cur:.2f}% 已回到 {TP_WARN}% 以下，並較近 60 日高點回落 {pull:.2f} 個百分點。", **nums)
        return light("green", "水位正常", f"期限溢價 {cur:.2f}%，未超過 {TP_WARN}% 警戒線。", **nums)
    except Exception as e:  # noqa: BLE001
        warn(f"term premium signal failed: {e}")
        return None


def sig_auction(aucs: dict) -> dict | None:
    try:
        items, worst = [], "green"
        order = {"green": 0, "yellow": 1, "red": 2}
        parts = []
        for k in ("10Y", "30Y"):
            a = aucs[k][0]
            reasons = []
            lvl = "green"
            if a["btc"] < BTC_RED:
                lvl = "red"; reasons.append(f"投標倍數 {a['btc']:.2f} < {BTC_RED}")
            if a["dealer_pct"] is not None and a["dealer_pct"] > DEALER_RED:
                lvl = "red"; reasons.append(f"一級交易商接盤 {a['dealer_pct']:.1f}% > {DEALER_RED:.0f}%")
            if lvl == "green" and a["btc"] < BTC_YELLOW:
                lvl = "yellow"; reasons.append(f"投標倍數 {a['btc']:.2f} 接近 {BTC_RED} 門檻")
            if not reasons:
                reasons.append(f"投標倍數 {a['btc']:.2f}、交易商接盤 {a['dealer_pct']:.1f}%，需求正常")
            items.append({"k": k, "light": lvl, "date": a["date"], "btc": a["btc"], "dealer_pct": a["dealer_pct"],
                          "high_yield": a["high_yield"], "term": a["term"], "reasons": reasons})
            parts.append(f"{k}（{a['date']}）：" + "；".join(reasons))
            if order[lvl] > order[worst]:
                worst = lvl
        title = {"green": "拍賣需求正常", "yellow": "拍賣需求偏弱", "red": "拍賣警訊"}[worst]
        return light(worst, title, "。".join(parts) + "。", items=items, date=max(i["date"] for i in items))
    except Exception as e:  # noqa: BLE001
        warn(f"auction signal failed: {e}")
        return None


def sig_banner(fred: dict, etfs: dict, curve: dict | None) -> dict:
    """橘紅橫幅：近 20 日 10Y 殖利率上行且曲線趨陡（長率漲幅 > 短率，熊陡條件），且 TLT 或 00679B 收盤跌破 60 日均線。"""
    cond_y = bool(curve and curve["chg10"] > 0 and curve["chg_spread"] > 0)
    below = [k for k in ("TLT", "00679B") if etfs.get(k, {}).get("below_ma60")]
    fired = bool(cond_y and below)
    return {"fired": fired, "yield_rising_steepening": cond_y, "below_ma60": below,
            "chg10": curve["chg10"] if curve else None, "chg_spread": curve["chg_spread"] if curve else None,
            "text": "長端殖利率上行中，長債價格承壓，建議分批或暫停加碼"}


def dive_alert(aucs: dict) -> dict:
    hits = []
    for k in ("10Y", "30Y"):
        try:
            a = aucs[k][0]
        except (KeyError, IndexError):
            continue
        if a["btc"] < BTC_RED and a["dealer_pct"] is not None and a["dealer_pct"] > DEALER_RED:
            hits.append({"k": k, "date": a["date"], "btc": a["btc"], "dealer_pct": a["dealer_pct"]})
    return {"fired": bool(hits), "hits": hits, "text": "買盤疲弱，長債易出現急跌波動"}


# ---------------- 100 元分配（規則試算） ----------------
ALLOC_BASE = {"short": 50, "mid": 40, "long": 10}          # 三層債券階梯防線：防守優先
ALLOC_BOUNDS = {"short": (20, 80), "mid": (20, 60), "long": (0, 35)}
BUCKET_NAME = {"short": "短債", "mid": "中債", "long": "長債"}


def _bounded_round(vals: dict) -> dict:
    """把非負權重正規化為總和 100 的整數，且每桶落在 ALLOC_BOUNDS 內（先夾限、超額依比例分配給仍有空間的桶，再以最大餘數法取整）。"""
    lo = {k: ALLOC_BOUNDS[k][0] for k in vals}
    hi = {k: ALLOC_BOUNDS[k][1] for k in vals}
    w = {k: min(max(float(v), lo[k]), hi[k]) for k, v in vals.items()}
    for _ in range(50):
        diff = 100.0 - sum(w.values())
        if abs(diff) < 1e-9:
            break
        if diff > 0:
            room = {k: hi[k] - w[k] for k in w}
        else:
            room = {k: w[k] - lo[k] for k in w}
        tot = sum(room.values())
        if tot <= 1e-12:
            break
        for k in w:
            w[k] += (diff if diff > 0 else -min(-diff, tot)) * room[k] / tot if diff < 0 else diff * room[k] / tot
    fl = {k: int(w[k]) for k in w}          # floor，因 w >= lo >= 0
    rem = 100 - sum(fl.values())
    order = sorted(w, key=lambda k: (-(w[k] - fl[k]), k))
    for k in order:
        if rem <= 0:
            break
        if fl[k] + 1 <= hi[k]:
            fl[k] += 1
            rem -= 1
    return fl


def allocation(new: dict) -> dict | None:
    """
    三層債券階梯防線：基礎 短 50／中 40／長 10，依序套用調整（每項最多一次），再依上下限（短 20–80、中 20–60、長 0–35）
    夾限並正規化為總和 100 的整數。長債已是 0 時再減碼，會在夾限階段被限制為 0。
    曲線：牛陡 短→長 15；牛平 短→長 5；熊陡 長→短 20；熊平 長→中 10；倒掛（利差 < 0）另 長→短 10。
    期限溢價：> 0.5% 且較 60 日高點回落 ≥ 0.15（轉機，與頂部燈號一致）→ 僅觀察，不加碼；除非同時為牛陡，才 短→長 5。
              否則 > 0.5% 且較 20 個交易日前上升 ≥ 0.05 → 長→短 10（> 1.0% 也包含在內，只算一次）。
    拍賣：跳水警訊 → 長→短 10；最近連續 2 場 10Y 或連續 2 場 30Y 投標倍數皆 < 2.4 → 長→短 10（與跳水同時觸發只算一次）；
          以上皆無、但最近一場 10Y 或 30Y 只踩到兩個門檻之一 → 長→中 5。
    長債承壓橫幅 → 長→短 15；否則 TLT 低於 60 日均線 → 長→中 5。
    """
    try:
        sig = new.get("signals", {})
        cur = dict(ALLOC_BASE)
        adj = []
        observe = []

        def mv(rule, frm, to, amt, reason):
            cur[frm] -= amt
            cur[to] += amt
            adj.append({"rule": rule, "move": f"{BUCKET_NAME[frm]} → {BUCKET_NAME[to]} {amt}", "reason": reason})

        c = sig.get("curve")
        bull_steep = bool(c and "牛陡" in c["title"])
        if c:
            t = c["title"]
            if bull_steep:
                mv("曲線：牛陡", "short", "long", 15, f"短率下行帶動曲線趨陡（10Y {c['chg10']:+.2f}、2Y {c['chg2']:+.2f}），有利長債。")
            elif "牛平" in t:
                mv("曲線：牛平", "short", "long", 5, f"長率下行較多（10Y {c['chg10']:+.2f}、2Y {c['chg2']:+.2f}），長債價格有利。")
            elif "熊陡" in t:
                mv("曲線：熊陡", "long", "short", 20, f"長率上行帶動曲線趨陡（10Y {c['chg10']:+.2f}、2Y {c['chg2']:+.2f}），長債承壓。")
            elif "熊平" in t:
                mv("曲線：熊平", "long", "mid", 10, f"短率上行較多（2Y {c['chg2']:+.2f}、10Y {c['chg10']:+.2f}），長債偏弱。")
            if c["spread"] < 0:
                mv("曲線：倒掛", "long", "short", 10, f"10Y−2Y 利差 {c['spread']:+.2f}，曲線倒掛。")

        tp = sig.get("term_premium")
        if tp:
            v = new["fred"]["THREEFYTP10"]["v"]
            chg20 = round(v[-1] - v[-21], 3) if len(v) > 21 else 0.0
            falling = tp["pullback"] >= TP_PULLBACK
            # 與頂部燈號一致：處於「高檔轉折向下（轉機）」時只觀察（牛陡才小幅加碼），不因 20 日微升而減碼
            if tp["value"] > TP_WARN and falling:
                if bull_steep:
                    mv("期限溢價：> 0.5% 回落＋曲線牛陡", "short", "long", 5,
                       f"期限溢價 {tp['value']:.2f}% 已較近 60 日高點回落 {tp['pullback']:.2f}，且曲線為牛陡，小幅加碼長債。")
                else:
                    observe.append(f"期限溢價 {tp['value']:.2f}% 仍高於 0.5%，但已較近 60 日高點回落 {tp['pullback']:.2f}（轉機），曲線不是牛陡：僅維持觀察，不加碼長債。")
            elif tp["value"] > TP_WARN and chg20 >= TP_RISE:
                mv("期限溢價：> 0.5% 且近 20 日上升 ≥ 0.05", "long", "short", 10,
                   f"期限溢價 {tp['value']:.2f}% 高於 0.5%，且較 20 個交易日前上升 {chg20:+.2f}（≥ 0.05），長債承壓。")

        dive = new.get("dive_alert") or {}
        consec = []
        for k in ("10Y", "30Y"):
            rows = (new.get("auctions") or {}).get(k) or []
            if len(rows) >= 2 and rows[0]["btc"] < BTC_RED and rows[1]["btc"] < BTC_RED:
                consec.append(f"{k} 連續 2 場（{rows[1]['date']} {rows[1]['btc']:.2f}、{rows[0]['date']} {rows[0]['btc']:.2f}）投標倍數皆 < 2.4")
        auction_cut = False
        if dive.get("fired"):
            h = dive["hits"][0]
            mv("拍賣：跳水警訊", "long", "short", 10, f"{h['k']}（{h['date']}）投標倍數 {h['btc']:.2f} < 2.4 且交易商接盤 {h['dealer_pct']:.1f}% > 20%。")
            auction_cut = True
        if consec:
            if auction_cut:
                observe.append("；".join(consec) + "（已由跳水警訊減碼，不重複計算）。")
            else:
                mv("拍賣：連續 2 場倍數 < 2.4", "long", "short", 10, "；".join(consec) + "。")
            auction_cut = True
        if not auction_cut:
            hits = []
            for k in ("10Y", "30Y"):
                try:
                    a = new["auctions"][k][0]
                except (KeyError, IndexError):
                    continue
                flags = [a["btc"] < BTC_RED, a["dealer_pct"] is not None and a["dealer_pct"] > DEALER_RED]
                if sum(flags) == 1:
                    hits.append(f"{k}（{a['date']}）" + (f"投標倍數 {a['btc']:.2f} < 2.4" if flags[0] else f"交易商接盤 {a['dealer_pct']:.1f}% > 20%"))
            if hits:
                mv("拍賣：單一門檻警訊", "long", "mid", 5, "；".join(hits) + "。")

        banner = new.get("banner") or {}
        tlt = new.get("etfs", {}).get("TLT", {})
        if banner.get("fired"):
            mv("長債承壓橫幅", "long", "short", 15, "近 20 日 10Y 上行且曲線趨陡，且 " + "／".join(banner.get("below_ma60", [])) + " 跌破 60 日均線。")
        elif tlt.get("below_ma60"):
            mv("長債趨勢：TLT 跌破季線", "long", "mid", 5, f"TLT 收盤 {tlt['last_close']} 低於 60 日均線 {tlt['ma60']}。")

        raw = dict(cur)
        clamped = {k: min(max(v, ALLOC_BOUNDS[k][0]), ALLOC_BOUNDS[k][1]) for k, v in cur.items()}
        final = _bounded_round(cur)

        fx = new.get("fx") or {}
        f20 = fx.get("chg20_pct")
        if f20 is None:
            note = "匯率資料暫缺，長債桶內 TLT 與 00679B／00687B 視為相同。"
        elif f20 < -1.0:
            note = f"USD/TWD 近 20 日 {f20:+.2f}%（台幣升值超過 1%），台股美債 ETF 會被匯率侵蝕，長債建議優先考慮 TLT，避免匯損。"
        elif f20 > 1.0:
            note = f"USD/TWD 近 20 日 {f20:+.2f}%（台幣貶值超過 1%），台股美債 ETF 可受惠匯率，長債可優先考慮 00679B／00687B（仍須留意匯率反轉）。"
        else:
            note = f"USD/TWD 近 20 日 {f20:+.2f}%，變動未超過 1%，長債桶內 TLT、00679B、00687B 視為相同。"
        return {
            "base": dict(ALLOC_BASE), "bounds": {k: list(v) for k, v in ALLOC_BOUNDS.items()},
            "raw": raw, "clamped": clamped, "final": final,
            "clamp_applied": clamped != raw, "adjustments": adj, "observe": observe,
            "long_note": note, "fx_chg20_pct": f20,
            "tickers": {"short": "SGOV", "mid": "IEF", "long": "TLT／00679B／00687B"},
            "disclaimer": "規則試算，非投資建議",
        }
    except Exception as e:  # noqa: BLE001
        warn(f"allocation failed: {e}")
        return None


# ---------------- 100 元分配回測（每週再平衡、無前視） ----------------
BT_YEARS = 3
TP_LAG_DAYS = 7      # 期限溢價約晚一週公布：只用「觀測日 ≤ 決策日 − 7 天」的資料


def fetch_bt_inputs() -> dict:
    """回測專用資料：FRED 長歷史（殖利率、期限溢價）、TreasuryDirect 4 年拍賣、SGOV/IEF/TLT 含息調整收盤價。"""
    import requests
    import yfinance as yf

    out = {}
    start = (dt.date.today() - dt.timedelta(days=int(365.25 * BT_YEARS) + 420)).isoformat()
    for sid in ("DGS10", "DGS2", "THREEFYTP10"):
        def go(sid=sid):
            r = requests.get(FRED_URL, params={"id": sid, "cosd": start}, headers=UA, timeout=(15, 60))
            r.raise_for_status()
            return r.text
        rows = list(csv.reader(io.StringIO(retry(go))))
        ser = [(r[0], float(r[1])) for r in rows[1:] if len(r) > 1 and r[1].strip() not in (".", "")]
        if len(ser) < 500:
            raise ValueError(f"FRED {sid}: only {len(ser)} obs")
        out[sid] = ser
    auc = {}
    for k, (typ, term) in AUCTIONS.items():
        def go(typ=typ):
            r = requests.get(TD_URL, params={"format": "json", "type": typ, "days": "1500"}, headers=UA, timeout=(15, 90))
            r.raise_for_status()
            return r.json()
        rows = []
        for x in retry(go):
            if x.get("originalSecurityTerm") != term or x.get("inflationProtected") != "No" or x.get("floatingRate") == "Yes":
                continue
            hy, btc = f(x.get("highYield")), f(x.get("bidToCoverRatio"))
            pd_ = (f(x.get("primaryDealersCompetitiveParAwarded")) or 0.0) + (f(x.get("primaryDealersNoncompetitiveParAwarded")) or 0.0)
            tot, soma = f(x.get("grandTotalParAwarded")), f(x.get("somaNoncompetitiveParAwarded")) or 0.0
            if hy is None or btc is None or not pd_ or not tot:
                continue
            rows.append(_row(x["competitiveAuctionCloseDate"][:10], None, x.get("cusip"), x["securityTerm"],
                             x.get("reopening") == "Yes", hy, btc, pd_, tot, soma, "TreasuryDirect"))
        rows.sort(key=lambda r: r["date"])
        if len(rows) < 30:
            raise ValueError(f"TreasuryDirect {term}: only {len(rows)} auctions for backtest")
        auc[k] = rows
    out["auc"] = auc
    px = {}
    for sym in ("SGOV", "IEF", "TLT"):
        def go(sym=sym):
            df = yf.Ticker(sym).history(period="4y", interval="1d", auto_adjust=True)
            if df is None or df.empty:
                raise ValueError("empty")
            return df
        df = retry(go, tries=3, wait=3)
        ser = [(ts.date().isoformat(), float(c)) for ts, c in df["Close"].items() if c == c and c > 0]
        tail = _yahoo_1d_us_etf_bar(sym)
        if tail and ser and tail[0].isoformat() > ser[-1][0]:
            ser.append((tail[0].isoformat(), tail[2]))
        if len(ser) < 700:
            raise ValueError(f"{sym}: only {len(ser)} closes")
        px[sym] = dict(ser)
    out["px"] = px
    return out


def _upto(series: list, cutoff: str) -> list:
    """series 依日期遞增；回傳日期 ≤ cutoff 的部分。"""
    import bisect
    i = bisect.bisect_right([d for d, _ in series], cutoff)
    return series[:i]


def weights_asof(inp: dict, t: str) -> tuple[dict, dict]:
    """以決策日 t（收盤後）當時可得的資料計算分配。回傳（權重, 使用到的資料日期，供無前視檢查）。"""
    prev = (dt.date.fromisoformat(t) - dt.timedelta(days=1)).isoformat()          # 殖利率：只用前一日以前
    tp_cut = (dt.date.fromisoformat(t) - dt.timedelta(days=TP_LAG_DAYS)).isoformat()
    fred = {}
    for sid, cut in (("DGS10", prev), ("DGS2", prev), ("THREEFYTP10", tp_cut)):
        sub = _upto(inp[sid], cut)
        fred[sid] = {"d": [d for d, _ in sub], "v": [v for _, v in sub]}
    aucs = {}
    used = {"yields": fred["DGS10"]["d"][-1], "tp": fred["THREEFYTP10"]["d"][-1]}
    for k in ("10Y", "30Y"):
        rows = [r for r in inp["auc"][k] if r["date"] < t][-AUCTION_N:]          # 決策日之前已完成的拍賣
        aucs[k] = list(reversed(rows))
        used[k] = rows[-1]["date"] if rows else None
    etfs = {}
    for sym in ("SGOV", "IEF", "TLT"):
        ds = sorted(d for d in inp["px"][sym] if d <= t)
        closes = [inp["px"][sym][d] for d in ds]
        if len(closes) >= 60:
            etfs[sym] = {"last_close": closes[-1], "ma60": round(sum(closes[-60:]) / 60, 3),
                         "below_ma60": round(closes[-1], 2) < round(sum(closes[-60:]) / 60, 2)}
    curve = sig_curve(fred)
    sig = {"curve": curve, "term_premium": sig_tp(fred)}
    banner = sig_banner(fred, {"TLT": etfs.get("TLT", {})}, curve)   # 回測以 TLT 代表長債是否跌破季線
    al = allocation({"signals": sig, "fred": fred, "auctions": aucs, "banner": banner,
                     "dive_alert": dive_alert(aucs), "etfs": etfs, "fx": {}})
    return al["final"], used


def _stats(dates: list, vals: list) -> dict:
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    mu = sum(rets) / len(rets)
    sd = (sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5
    return {"final": round(vals[-1], 2), "total_pct": round((vals[-1] / vals[0] - 1) * 100, 2),
            "mdd_pct": round(mdd * 100, 2), "vol_pct": round(sd * (252 ** 0.5) * 100, 2)}


def backtest(inp: dict) -> dict:
    px = inp["px"]
    dates = sorted(set(px["SGOV"]) & set(px["IEF"]) & set(px["TLT"]))
    end = dates[-1]
    start_cut = (dt.date.fromisoformat(end) - dt.timedelta(days=int(365.25 * BT_YEARS))).isoformat()
    dates = [d for d in dates if d >= start_cut]
    # 每週第一個交易日收盤再平衡（該週第一天）
    rebal = set()
    last_wk = None
    for d in dates:
        wk = dt.date.fromisoformat(d).isocalendar()[:2]
        if wk != last_wk:
            rebal.add(d)
            last_wk = wk
    sym = {"short": "SGOV", "mid": "IEF", "long": "TLT"}
    port = {"rule": 100.0, "fixed": 100.0, "tlt": 100.0}
    hold = {}
    weights_hist = []
    series = {k: [] for k in port}
    w_rule = None
    checks = []
    for i, d in enumerate(dates):
        if i > 0:
            p = dates[i - 1]
            r = {k: px[sym[k]][d] / px[sym[k]][p] for k in sym}
            # 規則組合與固定組合：各桶依持有金額隨價格變動
            for name in ("rule", "fixed"):
                hold[name] = {k: v * r[k] for k, v in hold[name].items()}
                port[name] = sum(hold[name].values())
            port["tlt"] *= r["long"]
        if d in rebal or i == 0:
            w, used = weights_asof(inp, d)
            w_rule = w
            hold["rule"] = {k: port["rule"] * w[k] / 100 for k in sym}
            hold["fixed"] = {k: port["fixed"] * ALLOC_BASE[k] / 100 for k in sym}
            weights_hist.append({"d": d, "short": w["short"], "mid": w["mid"], "long": w["long"]})
            checks.append({"d": d, **used})
        for k in port:
            series[k].append(round(port[k], 3))
    out = {"dates": dates, "series": series, "weights": weights_hist, "start": dates[0], "end": end,
           "stats": {k: _stats(dates, series[k]) for k in series},
           "checks": checks,
           "note": "回測僅供參考，未含交易成本與匯率。每週第一個交易日收盤再平衡；殖利率用前一日以前、期限溢價用觀測日 ≤ 決策日−7 天、拍賣用決策日前已完成場次。"}
    # 1 年區間統計
    cut1 = (dt.date.fromisoformat(end) - dt.timedelta(days=365)).isoformat()
    i1 = next(i for i, d in enumerate(dates) if d >= cut1)
    out["stats_1y"] = {k: _stats(dates[i1:], [v / series[k][i1] * 100 for v in series[k][i1:]]) for k in series}
    out["start_1y"] = dates[i1]
    return out


def main() -> int:
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    new = json.loads(json.dumps(old))
    new.setdefault("fred", {})
    new.setdefault("auctions", {})
    new.setdefault("etfs", {})
    new.setdefault("fx", {})
    ok = 0

    for sid, yrs in FRED_SERIES.items():
        try:
            res = fetch_fred(sid, yrs)
            old_d = (old.get("fred", {}).get(sid) or {}).get("d", [""])[-1]
            if old_d and res["d"][-1] < old_d:
                warn(f"FRED {sid} stale date {res['d'][-1]} < old {old_d}, keeping old data")
            else:
                new["fred"][sid] = res
                print(f"FRED {sid}: {len(res['d'])} obs, latest {res['d'][-1]} = {res['v'][-1]}")
                ok += 1
        except Exception as e:  # noqa: BLE001
            warn(f"FRED {sid} fetch failed, keeping old data: {e}")

    for k, (typ, term) in AUCTIONS.items():
        try:
            rows = fetch_auctions(typ, term)
            old_rows = old.get("auctions", {}).get(k) or []
            old_d = old_rows[0]["date"] if old_rows else ""
            if old_d and rows and rows[0]["date"] < old_d:
                warn(f"AUCTION {k} stale date {rows[0]['date']} < old {old_d}, keeping old data")
            else:
                new["auctions"][k] = rows
                print(f"AUCTION {k}: {len(rows)} rows, latest {rows[0]}")
                ok += 1
        except Exception as e:  # noqa: BLE001
            warn(f"Treasury auctions {k} fetch failed, keeping old data: {e}")

    for key, role, name, syms, dur in ETFS:
        try:
            e = fetch_etf(syms)
            old_d = (old.get("etfs", {}).get(key) or {}).get("last_date", "")
            if old_d and e["last_date"] < old_d:
                warn(f"ETF {key} stale date {e['last_date']} < old {old_d}, keeping old data")
            else:
                e.update({"key": key, "role": role, "name": name, "duration": dur})
                new["etfs"][key] = e
                print(f"ETF {key}: {e}")
                ok += 1
        except Exception as ex:  # noqa: BLE001
            warn(f"ETF {key} fetch failed, keeping old data: {ex}")

    try:
        fx_res = fetch_fx()
        old_fx_d = (old.get("fx") or {}).get("last_date", "")
        if old_fx_d and fx_res["last_date"] < old_fx_d:
            warn(f"FX {FX_SYMBOL} stale date {fx_res['last_date']} < old {old_fx_d}, keeping old data")
        else:
            new["fx"] = fx_res
            print(f"FX {FX_SYMBOL}: {len(fx_res['d'])} pts, latest {fx_res['last_date']} = {fx_res['last']}, 20d {fx_res['chg20_pct']}%")
            ok += 1
    except Exception as ex:  # noqa: BLE001
        warn(f"FX {FX_SYMBOL} fetch failed, keeping old data: {ex}")
    resolve_yields(new["etfs"], new["fred"])
    new["fx_split"] = fx_split(new["etfs"], new.get("fx") or None)

    sig = {}
    for name, fn, arg in (("curve", sig_curve, new["fred"]), ("term_premium", sig_tp, new["fred"]), ("auction", sig_auction, new["auctions"])):
        s = fn(arg)
        if s is None and old.get("signals", {}).get(name):
            s = old["signals"][name]
        if s is not None:
            sig[name] = s
    new["signals"] = sig
    new["banner"] = sig_banner(new["fred"], new["etfs"], sig.get("curve"))
    new["dive_alert"] = dive_alert(new["auctions"])
    al = allocation(new)
    if al is not None:
        new["allocation"] = al
    elif old.get("allocation"):
        new["allocation"] = old["allocation"]
    try:
        btres = backtest(fetch_bt_inputs())
        checks = btres.pop("checks")
        bad = [c for c in checks if c["yields"] >= c["d"] or c["tp"] > (dt.date.fromisoformat(c["d"]) - dt.timedelta(days=TP_LAG_DAYS)).isoformat()
               or any(c[k] is not None and c[k] >= c["d"] for k in ("10Y", "30Y"))]
        if bad:
            raise ValueError(f"look-ahead detected: {bad[:3]}")
        btres["lookahead_ok"] = True
        btres["rebalances"] = len(checks)
        new["backtest"] = btres
        print(f"BACKTEST {btres['start']}..{btres['end']} rebalances={len(checks)} lookahead_ok; " +
              ", ".join(f"{k} {v['final']} (mdd {v['mdd_pct']}%)" for k, v in btres["stats"].items()))
    except Exception as ex:  # noqa: BLE001
        warn(f"backtest failed, keeping old backtest: {ex}")

    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from fomc_odds import fetch_fomc_odds  # noqa: PLC0415
        fomc = fetch_fomc_odds()
        if fomc:
            new["fomc_odds"] = fomc
            m0 = fomc["meetings"][0]
            print(f"FOMC {m0['title']}: {m0['top']['label']} {m0['top']['prob_pct']}%")
        elif old.get("fomc_odds"):
            new["fomc_odds"] = old["fomc_odds"]
    except Exception as ex:  # noqa: BLE001
        warn(f"fomc_odds fetch failed, keeping old data: {ex}")
        if old.get("fomc_odds"):
            new["fomc_odds"] = old["fomc_odds"]

    new["sources"] = {
        "fred": {k: v["d"][-1] for k, v in new["fred"].items()},
        "auctions": {k: v[0]["date"] for k, v in new["auctions"].items()},
        "etfs": {k: v["last_date"] for k, v in new["etfs"].items()},
        "fx": new.get("fx", {}).get("last_date"),
        "fomc": (new.get("fomc_odds") or {}).get("updated_at"),
    }

    def body(d: dict) -> str:
        return json.dumps({k: v for k, v in d.items() if k != "generated_at"}, sort_keys=True)

    if ok == 0 and not old:
        warn("no data available at all; nothing written")
    elif not old or body(new) != body(old):
        new["generated_at"] = dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M") + " (Asia/Taipei)"
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    else:
        print("no data change")
    print("signals:", json.dumps({k: (v["light"], v["title"]) for k, v in sig.items()}, ensure_ascii=False))
    update_yield_inversion()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        warn(f"update_bonds_data crashed, old data kept: {e}")
        sys.exit(0)
