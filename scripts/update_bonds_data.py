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
TP_PULLBACK = 0.15   # 距近 60 交易日高點回落 ≥ 0.15 個百分點視為轉折向下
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
def fetch_fred(sid: str, years: int) -> dict:
    import requests

    start = (dt.date.today() - dt.timedelta(days=int(365.25 * years) + 20)).isoformat()

    def go():
        r = requests.get(FRED_URL, params={"id": sid, "cosd": start}, headers=UA, timeout=(15, 60))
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


def fetch_etf(symbols: list[str]) -> dict:
    import yfinance as yf

    last_err = None
    for sym in symbols:
        try:
            def go():
                df = yf.Ticker(sym).history(period="3y", interval="1d", auto_adjust=False, actions=True)
                if df is None or df.empty:
                    raise ValueError("empty history")
                return df

            df = retry(go, tries=3, wait=3)
            pts = [(ts.date(), float(c)) for ts, c in df["Close"].items() if c == c and c > 0]
            if len(pts) < 100:
                raise ValueError(f"only {len(pts)} closes")
            ld, lc = pts[-1]
            m = ld.month - 1 or 12
            y = ld.year if ld.month > 1 else ld.year - 1
            try:
                one = dt.date(y, m, ld.day)
            except ValueError:
                one = dt.date(y, m, 28)
            base1 = [c for d, c in pts if d <= one]
            base_y = [c for d, c in pts if d.year < ld.year]
            closes = [c for _, c in pts]
            peak = max(pts[-756:], key=lambda t: t[1])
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
                "m1_pct": _pct(lc, base1[-1]) if base1 else None,
                "ytd_pct": _pct(lc, base_y[-1]) if base_y else None,
                "chg20_pct": _pct(lc, closes[-21]),
                "dd_pct": _pct(lc, peak[1]), "peak_date": peak[0].isoformat(), "peak_close": round(peak[1], 3),
                "ma20": round(ma20, 3), "ma60": round(ma60, 3),
                "below_ma20": lc < ma20, "below_ma60": lc < ma60,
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
            new["fred"][sid] = fetch_fred(sid, yrs)
            print(f"FRED {sid}: {len(new['fred'][sid]['d'])} obs, latest {new['fred'][sid]['d'][-1]} = {new['fred'][sid]['v'][-1]}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            warn(f"FRED {sid} fetch failed, keeping old data: {e}")

    for k, (typ, term) in AUCTIONS.items():
        try:
            new["auctions"][k] = fetch_auctions(typ, term)
            print(f"AUCTION {k}: {len(new['auctions'][k])} rows, latest {new['auctions'][k][0]}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            warn(f"Treasury auctions {k} fetch failed, keeping old data: {e}")

    for key, role, name, syms, dur in ETFS:
        try:
            e = fetch_etf(syms)
            e.update({"key": key, "role": role, "name": name, "duration": dur})
            new["etfs"][key] = e
            print(f"ETF {key}: {e}")
            ok += 1
        except Exception as ex:  # noqa: BLE001
            warn(f"ETF {key} fetch failed, keeping old data: {ex}")

    try:
        new["fx"] = fetch_fx()
        print(f"FX {FX_SYMBOL}: {len(new['fx']['d'])} pts, latest {new['fx']['last_date']} = {new['fx']['last']}, 20d {new['fx']['chg20_pct']}%")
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

    new["sources"] = {
        "fred": {k: v["d"][-1] for k, v in new["fred"].items()},
        "auctions": {k: v[0]["date"] for k, v in new["auctions"].items()},
        "etfs": {k: v["last_date"] for k, v in new["etfs"].items()},
        "fx": new.get("fx", {}).get("last_date"),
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
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        warn(f"update_bonds_data crashed, old data kept: {e}")
        sys.exit(0)
