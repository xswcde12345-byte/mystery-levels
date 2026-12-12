#!/usr/bin/env python3
"""更新 data/macro_dashboard.json（機構槓桿與全球半導體連動儀表板）。

兩個區塊各自獨立更新：任何一段抓取失敗，就保留舊資料，不會用空資料覆蓋。
上游失敗一律 exit 0 並印出 ::warning::（GitHub Actions 註解）。

A) CFTC TFF（Traditional Financial Futures，僅期貨）公開 Socrata API
   https://publicreporting.cftc.gov/resource/gpe5-46if.json
   市場代碼 cftc_contract_market_code：
     ES = 13874A  E-MINI S&P 500
     NQ = 209742  NASDAQ MINI（Nasdaq-100 E-mini）
   欄位：lev_money_positions_long / lev_money_positions_short（Leveraged Funds 槓桿基金）
   （合併口徑 13874+ / 20974+ 另含 Micro 合約，這裡不用，以免和 E-mini 口徑混雜。）
B) yfinance 日線收盤：^SOX ^KS11 ^TWII ^GSPC，約 1 年。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "macro_dashboard.json"
TPE = ZoneInfo("Asia/Taipei")

CFTC_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
CFTC_MARKETS = {
    "ES": {"code": "13874A", "name": "E-mini S&P 500"},
    "NQ": {"code": "209742", "name": "E-mini Nasdaq-100"},
}
CFTC_YEARS = 3          # 抓 3 年多一點，頁面可切近 1 年 / 近 3 年
INDICES = {
    "^SOX": "費城半導體",
    "^KS11": "韓國 KOSPI",
    "^TWII": "台灣加權",
    "^GSPC": "標普 500",
}
INDEX_DAYS = 365


def warn(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)


def retry(fn, tries: int = 3, wait: float = 4.0):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - upstream can fail in any way
            last = e
            time.sleep(wait * (i + 1))
    raise last  # type: ignore[misc]


def fetch_cftc_market(code: str) -> list[dict]:
    import requests

    since = (dt.date.today() - dt.timedelta(days=int(365.25 * CFTC_YEARS) + 30)).isoformat()
    params = {
        "cftc_contract_market_code": code,
        "$where": f"report_date_as_yyyy_mm_dd >= '{since}T00:00:00.000'",
        "$select": "report_date_as_yyyy_mm_dd,lev_money_positions_long,lev_money_positions_short,open_interest_all",
        "$order": "report_date_as_yyyy_mm_dd ASC",
        "$limit": "1000",
    }

    def go():
        r = requests.get(CFTC_URL, params=params, timeout=40, headers={"User-Agent": "mystery-levels/1.0"})
        r.raise_for_status()
        return r.json()

    raw = retry(go)
    rows = []
    for x in raw:
        try:
            lo = int(float(x["lev_money_positions_long"]))
            sh = int(float(x["lev_money_positions_short"]))
            oi = int(float(x["open_interest_all"]))
            d = x["report_date_as_yyyy_mm_dd"][:10]
        except (KeyError, ValueError, TypeError):
            continue
        rows.append({"d": d, "long": lo, "short": sh, "net": lo - sh, "gross": lo + sh, "oi": oi})
    rows.sort(key=lambda r: r["d"])
    if len(rows) < 100:
        raise ValueError(f"CFTC code {code}: only {len(rows)} usable weekly rows")
    if any(r["long"] <= 0 and r["short"] <= 0 for r in rows[-4:]):
        raise ValueError(f"CFTC code {code}: latest rows look empty")
    return rows


def fetch_index(sym: str) -> dict:
    import yfinance as yf

    def go():
        df = yf.Ticker(sym).history(period="14mo", interval="1d", auto_adjust=False)
        if df is None or df.empty or "Close" not in df:
            raise ValueError("empty history")
        return df

    df = retry(go)
    pts = []
    for ts, c in df["Close"].items():
        if c is None or c != c or c <= 0:
            continue
        pts.append((ts.date().isoformat(), round(float(c), 2)))
    if len(pts) < 150:
        raise ValueError(f"only {len(pts)} closes")
    return {"pts": pts}


def load_old() -> dict:
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def main() -> int:
    old = load_old()
    new = json.loads(json.dumps(old))  # deep copy
    new.setdefault("cftc", {"dataset": "gpe5-46if", "markets": {}})
    new.setdefault("indices", {"symbols": {}})
    new["cftc"]["dataset"] = "gpe5-46if"
    now_s = dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M")

    # ---- A) CFTC ----
    for key, m in CFTC_MARKETS.items():
        try:
            rows = fetch_cftc_market(m["code"])
            new["cftc"]["markets"][key] = {"code": m["code"], "name": m["name"], "rows": rows}
            print(f"CFTC {key} {m['code']}: {len(rows)} weeks, latest {rows[-1]}")
        except Exception as e:  # noqa: BLE001
            warn(f"CFTC {key} ({m['code']}) fetch failed, keeping old data: {e}")

    # ---- B) indices ----
    fetched = {}
    for sym, name in INDICES.items():
        try:
            fetched[sym] = fetch_index(sym)["pts"]
            print(f"INDEX {sym}: {len(fetched[sym])} closes, latest {fetched[sym][-1]}")
        except Exception as e:  # noqa: BLE001
            warn(f"yfinance {sym} fetch failed, keeping old data: {e}")
    if fetched:
        newest = max(p[-1][0] for p in fetched.values())
        cutoff = (dt.date.fromisoformat(newest) - dt.timedelta(days=INDEX_DAYS)).isoformat()
        for sym, pts in fetched.items():
            pts = [p for p in pts if p[0] >= cutoff]
            first, last = pts[0][1], pts[-1][1]
            new["indices"]["symbols"][sym] = {
                "name": INDICES[sym],
                "d": [p[0] for p in pts],
                "c": [p[1] for p in pts],
                "last_date": pts[-1][0],
                "last_close": last,
                "change_pct": round((last / first - 1) * 100, 2),
            }

    # 只在資料真的有變動時才更新 generated_at（避免每天產生無意義的 commit）
    def body(d: dict) -> str:
        return json.dumps({k: v for k, v in d.items() if k != "generated_at"}, sort_keys=True)

    if not old or body(new) != body(old):
        new["generated_at"] = now_s + " (Asia/Taipei)"
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    else:
        print("no data change")
    if not new["cftc"]["markets"] and not new["indices"]["symbols"]:
        warn("no data available at all; nothing written")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - never fail the workflow on upstream trouble
        warn(f"update_macro_data crashed, old data kept: {e}")
        sys.exit(0)
