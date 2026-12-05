#!/usr/bin/env python3
"""比特幣恐懼貪婪指數 → data/fear/btc.json。

分數與分級直接用 Alternative.me 加密貨幣恐懼與貪婪指數（每天約世界標準時間 0 時、
台北時間 8 時公布一次，含週末），不另外自建。比特幣美元價格（Yahoo Finance BTC-USD）
只用來畫走勢、算之後報酬，缺了仍然會寫指數本身。
連線失敗時 ::warning:: 且結束碼 0，保留網站上已公布的資料。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import statistics
import subprocess
import sys
import time
from urllib.parse import urlencode

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "data", "fear", "btc.json")
UA = "Mozilla/5.0"
FNG_URL = "https://api.alternative.me/fng/?limit=0&format=json"
CLASS_ZH = {
    "Extreme Fear": "極度恐懼",
    "Fear": "恐懼",
    "Neutral": "中性",
    "Greed": "貪婪",
    "Extreme Greed": "極度貪婪",
}
# 依 Alternative.me 歷史公布的 value_classification 對照（2018-02 起，含邊界）：
# 0–25 極度恐懼、26–46 恐懼、47–54 中性、55–75 貪婪、76–100 極度貪婪。
# 當天實際顯示仍以 API 的 value_classification 為準。


def log(m):
    print(m, flush=True)


def warn_upstream(err) -> int:
    msg = f"Official market data site unreachable; leaving published data unchanged. ({err})"
    print(f"::warning::{msg}", flush=True)
    log(msg)
    return 0


def http(url, timeout=60, tries=3):
    if os.environ.get("MYSTERY_UPSTREAM_FAIL"):
        return None
    for i in range(tries):
        try:
            r = subprocess.run(
                ["curl", "-sSL", "--http1.1", "-m", str(timeout), "-A", UA, url],
                capture_output=True, timeout=timeout + 15,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.decode("utf-8", "replace")
        except Exception:
            pass
        time.sleep(3 * (i + 1))
    return None


def band_of(score: int) -> str:
    if score <= 25:
        return "極度恐懼"
    if score <= 46:
        return "恐懼"
    if score <= 54:
        return "中性"
    if score <= 75:
        return "貪婪"
    return "極度貪婪"


def class_zh(name, score) -> str:
    return CLASS_ZH.get(name) or band_of(int(score))


def fetch_fng():
    t = http(FNG_URL)
    if not t:
        return None
    try:
        j = json.loads(t)
    except Exception:
        return None
    if not isinstance(j, dict) or not j.get("data"):
        return None
    out = {}
    for r in j["data"]:
        try:
            d = dt.datetime.fromtimestamp(int(r["timestamp"]), dt.timezone.utc).date().isoformat()
            v = int(r["value"])
        except Exception:
            continue
        out[d] = dict(score=v, band=class_zh(r.get("value_classification") or "", v))
    return out or None


def fetch_btc_usd():
    """Yahoo Finance BTC-USD 日線（時區為 UTC，與 Alternative.me 日期對齊）。失敗回傳 {}。"""
    end = int(time.time()) + 86400
    out = {}
    for q in (urlencode({"period1": 0, "period2": end, "interval": "1d", "events": "div|split"}), "range=1mo"):
        for host in ("query1", "query2"):
            t = http(f"https://{host}.finance.yahoo.com/v8/finance/chart/BTC-USD?{q}")
            try:
                j = json.loads(t)["chart"]["result"][0]
            except Exception:
                continue
            off = j["meta"].get("gmtoffset", 0)
            cl = j["indicators"]["quote"][0]["close"]
            for ts, c in zip(j["timestamp"], cl):
                if c is not None:
                    out[dt.datetime.fromtimestamp(ts + off, dt.timezone.utc).date().isoformat()] = float(c)
            if out:
                return out
    return out


def at(dates, scores, i, k):
    j = i - k
    if j < 0:
        return None
    return dict(date=dates[j], score=scores[j], raw=scores[j], band=band_of(scores[j]))


def fwd_ret(closes, i, n):
    if i + n >= len(closes) or closes[i] is None or closes[i + n] is None or closes[i] == 0:
        return None
    return round((closes[i + n] / closes[i] - 1) * 100, 1)


def forward_stats(dates, scores, bands, closes):
    groups = [
        ("所有日子", None),
        ("極度恐懼", "極度恐懼"),
        ("恐懼", "恐懼"),
        ("中性", "中性"),
        ("貪婪", "貪婪"),
        ("極度貪婪", "極度貪婪"),
    ]
    rows = []
    n = len(dates)
    last_full = None
    for nm, want in groups:
        sel = [i for i in range(n) if want is None or bands[i] == want]
        row = dict(band=nm, days=len(sel))
        for h in (20, 60, 120):
            rs = []
            for i in sel:
                r = fwd_ret(closes, i, h)
                if r is not None:
                    rs.append(r)
                    if last_full is None or (h == 120 and dates[i] > last_full):
                        last_full = dates[i]
            row[f"med{h}"] = None if not rs else round(statistics.median(rs), 1)
            row[f"up{h}"] = None if not rs else int(round(sum(1 for x in rs if x > 0) / len(rs) * 100))
        rows.append(row)
    return rows, last_full


def episodes(dates, scores, bands, closes, gap=60):
    """歷次極度恐懼：分類第一次進入「極度恐懼」，且前 60 天內沒有過。"""
    out, last = [], -10**9
    n = len(dates)
    for i, b in enumerate(bands):
        if b != "極度恐懼":
            continue
        if i - last > gap:
            def fwd(h):
                return fwd_ret(closes, i, h)
            fut = [closes[j] for j in range(i + 1, min(n, i + 121)) if closes[j] is not None]
            mn = None
            if fut and closes[i]:
                m = (min(fut) / closes[i] - 1) * 100
                mn = 0.0 if m >= 0 else round(m, 1)
            off = None
            if closes[i]:
                window = [closes[j] for j in range(max(0, i - 251), i + 1) if closes[j] is not None]
                if window:
                    off = round((closes[i] / max(window) - 1) * 100, 1)
            out.append(dict(
                date=dates[i], score=scores[i], off_high=off,
                max_dd_120=mn, partial=len(fut) < 120,
                r20=fwd(20), r60=fwd(60), r120=fwd(120),
            ))
        last = i
    return out[::-1]


def build(fng: dict, px: dict) -> dict:
    dates = sorted(fng)
    scores = [fng[d]["score"] for d in dates]
    bands = [fng[d]["band"] for d in dates]
    closes = [px.get(d) for d in dates]
    # 價格缺日以前一個有資料的收盤補上，只為了畫圖與報酬；指數本身不補。
    last_px = None
    filled = []
    for c in closes:
        if c is not None:
            last_px = c
        filled.append(last_px)
    L = len(dates) - 1
    stats, stats_end = forward_stats(dates, scores, bands, filled)
    hist_close = [None if filled[i] is None else round(filled[i], 2) for i in range(L + 1)]
    note = (
        "這是 Alternative.me 公布的加密貨幣恐懼與貪婪指數，不是本站自建的百分位總分。"
        "0 分是極度恐懼、100 分是極度貪婪，跟上面台股、美股「0 分最平靜、100 分最恐慌」的方向相反。"
        "網站每天約世界標準時間 0 時（台北時間上午 8 時）更新一次，週末也會更新。"
        "編製大致看波動、成交量、社群、比特幣市占與搜尋熱度等，本頁只轉載官方分數與分級，不重算其組成。"
        "走勢圖的價格是比特幣對美元（Yahoo Finance BTC-USD）。"
    )
    return dict(
        key="btc",
        name="比特幣恐懼貪婪指數",
        index_name="比特幣(美元)",
        asof=dates[L],
        asof_note="世界標準時間 0 時",
        score=scores[L],
        score_raw=scores[L],
        band=bands[L],
        scale="fng",
        prev=at(dates, scores, L, 1),
        week=at(dates, scores, L, 7),
        month=at(dates, scores, L, 30),
        components=[],
        refs=[],
        top=[],
        hist=dict(d=dates, score=scores, close=hist_close, band=bands),
        stats=stats,
        stats_start=dates[0],
        stats_end=stats_end,
        episodes=episodes(dates, scores, bands, filled),
        construct_note=note,
        source="alternative.me",
    )


def main() -> int:
    if os.environ.get("MYSTERY_UPSTREAM_FAIL"):
        return warn_upstream("MYSTERY_UPSTREAM_FAIL is set (simulated upstream outage)")
    fng = fetch_fng()
    if not fng:
        return warn_upstream("alternative.me Fear & Greed Index unavailable")
    px = fetch_btc_usd()
    if not px:
        log("fear_btc: BTC-USD price unavailable, writing index without new prices")
        try:
            old = json.load(open(OUT, encoding="utf-8"))
            old_px = dict(zip(old["hist"]["d"], old["hist"]["close"]))
            px = {k: v for k, v in old_px.items() if v is not None}
        except Exception:
            px = {}
    j = build(fng, px)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(j, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"btc: {j['asof']} score {j['score']} {j['band']} | prev {j['prev']} week {j['week']} month {j['month']} | days {len(j['hist']['d'])} price={'yes' if any(j['hist']['close']) else 'no'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
