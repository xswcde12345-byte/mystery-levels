#!/usr/bin/env python3
"""美股標普500恐慌度、納指恐慌度、費半恐慌度 → data/fear/us.json、nasdaq.json、sox.json。

資料：Yahoo Finance（SPY 還原權息、^SOX、^IXIC）、Cboe 官方 CSV（VIX、VIX3M、VXN；Yahoo 備援）、
FRED（聖路易聯準銀行金融壓力指數 STLFSI4，每週；抓不到就用 repo 內上次存的）。只用已收盤的交易日。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import subprocess
import sys
import time
import warnings

import numpy as np

warnings.filterwarnings("ignore", category=RuntimeWarning)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fear_lib as F  # noqa: E402
import us_calendar as uc  # noqa: E402

ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "data", "fear")
UA = "Mozilla/5.0"


def log(m):
    print(m, flush=True)


def http(url, timeout=60, tries=3):
    for i in range(tries):
        try:
            r = subprocess.run(["curl", "-sSL", "--http1.1", "-m", str(timeout), "-A", UA, url], capture_output=True, timeout=timeout + 15)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.decode("utf-8", "replace")
        except Exception:
            pass
        time.sleep(3 * (i + 1))
    return None


def yahoo(sym, adj=False, want=None):
    q = "period1=0&period2=%d" % (time.time() + 86400)
    for host in ("query1", "query2"):
        out = {}
        t = http(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?{q}&interval=1d&events=div%7Csplit")
        try:
            j = json.loads(t)["chart"]["result"][0]
        except Exception:
            continue
        cl = j["indicators"]["adjclose"][0]["adjclose"] if adj else j["indicators"]["quote"][0]["close"]
        for ts, c in zip(j["timestamp"], cl):
            if c is not None:
                out[dt.datetime.fromtimestamp(ts, tz=uc.NY).date().isoformat()] = float(c)
        if out and want and want not in out:
            t1 = http(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=1d&events=div%7Csplit", timeout=20, tries=2)
            try:
                j1 = json.loads(t1)["chart"]["result"][0]
                rm_ts = j1.get("meta", {}).get("regularMarketTime") or 0
                rm_dt = dt.datetime.fromtimestamp(rm_ts, tz=uc.NY) if rm_ts else None
                cl1 = (
                    ((j1["indicators"].get("adjclose") or [{}])[0].get("adjclose"))
                    if adj else None
                ) or j1["indicators"]["quote"][0]["close"]
                for ts1, c1 in zip(j1.get("timestamp") or [], cl1 or []):
                    d1 = dt.datetime.fromtimestamp(ts1, tz=uc.NY).date().isoformat()
                    if (
                        c1 is not None
                        and d1 <= want
                        and d1 not in out
                        and rm_dt is not None
                        and rm_dt.date().isoformat() == d1
                        and (rm_dt.hour, rm_dt.minute) >= (13, 0)
                    ):
                        out[d1] = float(c1)
            except Exception:
                pass
        if out:
            return out
    return {}


def cboe(name):
    t = http(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv")
    out = {}
    if not t:
        return out
    for r in csv.DictReader(io.StringIO(t)):
        try:
            m, d, y = r["DATE"].split("/")
            out[f"{y}-{m}-{d}"] = float(r["CLOSE"])
        except Exception:
            pass
    return out


def fsi():
    path = os.path.join(OUT, "stlfsi4.csv")
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=STLFSI4"
    t = None if os.environ.get("FEAR_SKIP_FRED") else http(url, timeout=30, tries=1)
    if not (t and "STLFSI4" in t.splitlines()[0]):
        t = fred_browser(url)
    if t and "STLFSI4" in t.splitlines()[0]:
        os.makedirs(OUT, exist_ok=True)
        open(path, "w").write(t)
    else:
        log("FRED STLFSI4 fetch failed; using stored copy")
        t = open(path).read() if os.path.exists(path) else ""
    out = {}
    for line in t.splitlines()[1:]:
        try:
            d, v = line.split(",")
            out[d] = float(v)
        except Exception:
            pass
    return out


def fred_browser(url):
    """FRED 擋一般 curl；用系統的 Chrome（headless）下載。"""
    try:
        import asyncio
        from playwright.async_api import async_playwright
    except Exception as e:
        log(f"playwright not available ({e})")
        return None

    async def go():
        async with async_playwright() as p:
            b = await p.chromium.launch(channel="chrome", headless=True)
            ctx = await b.new_context(accept_downloads=True)
            pg = await ctx.new_page()
            async with pg.expect_download(timeout=60000) as di:
                try:
                    await pg.goto(url)
                except Exception:
                    pass
            d = await di.value
            path = await d.path()
            txt = open(path).read()
            await b.close()
            return txt
    try:
        return asyncio.run(go())
    except Exception as e:
        log(f"FRED browser download failed: {e}")
        return None


def align(dates, series, ffill=False):
    out, last = [], np.nan
    keys = sorted(series)
    j = 0
    for d in dates:
        if ffill:
            while j < len(keys) and keys[j] <= d:
                last = series[keys[j]]
                j += 1
            out.append(last)
        else:
            out.append(series.get(d, np.nan))
    return np.array(out, dtype=float)


def main():
    done = uc.last_completed_session().isoformat()
    log(f"last completed US session: {done}")
    spy, sox, ixic, qqq = yahoo("SPY", adj=True, want=done), yahoo("%5ESOX", want=done), yahoo("%5EIXIC", want=done), yahoo("QQQ", adj=True, want=done)
    vix = {**yahoo("%5EVIX", want=done), **cboe("VIX")}
    v3 = {**yahoo("%5EVIX3M", want=done), **cboe("VIX3M")}
    vxn = {**yahoo("%5EVXN", want=done), **cboe("VXN")}
    fs = fsi()
    res = {}
    # ---------- 美股標普500
    if len(spy) > 3000:
        d = sorted(k for k in spy if "1994-01-01" <= k <= done)
        c = np.array([spy[k] for k in d])
        vx, v3a = align(d, vix), align(d, v3)
        comps = [
            dict(key="vix", name="VIX", desc="標普 500 選擇權算出的未來 30 天預期波動", unit="pt", dec=2, values=vx),
            dict(key="term", name="VIX ÷ 3 個月 VIX", desc="大於 1 叫倒掛：市場覺得眼前比之後更不安穩，多出現在急跌時", unit="x", dec=2, values=vx / v3a),
            dict(key="rv", name="標普 500 實際波動(近 20 日，年化)", desc="SPY 還原權息每天報酬的標準差，換成年化", unit="%", dec=1, values=F.realized_vol(c)),
            dict(key="dd", name="標普 500 離近一年高點", desc="SPY 比近 252 個交易日的最高點低幾 %", unit="%", dec=1, values=F.off_high(c), sign=-1),
            dict(key="fsi", name="金融壓力指數(聖路易聯準銀行，每週)", desc="18 個利率、利差、波動率合成；0 = 長期平均，正數 = 壓力高於平均", unit="pt", dec=2, values=align(d, fs, ffill=True)),
        ]
        res["us"] = F.market_json("us", "美股標普500恐慌度", "標普 500(SPY)", d, c, comps, asof_note="美東收盤", stats_from="2000-01-01")
    # ---------- 納指（自建，toalpha 沒有這一項）
    # 沒有公開且夠長的「3 個月 VXN」，所以沒有期限結構；其餘對齊標普500：VXN、QQQ 20 日波動、QQQ 離一年高點、同一套金融壓力指數。
    if len(qqq) > 2000 and len(vxn) > 2000:
        d = sorted(k for k in qqq if "2001-01-23" <= k <= done)
        c = np.array([qqq[k] for k in d])
        comps = [
            dict(key="vxn", name="VXN", desc="那斯達克100選擇權算出的未來 30 天預期波動，科技股版的 VIX", unit="pt", dec=2, values=align(d, vxn)),
            dict(key="rv", name="那斯達克100實際波動(近 20 日，年化)", desc="QQQ 還原權息每天報酬的標準差，換成年化", unit="%", dec=1, values=F.realized_vol(c)),
            dict(key="dd", name="那斯達克100離近一年高點", desc="QQQ 比近 252 個交易日的最高點低幾 %", unit="%", dec=1, values=F.off_high(c), sign=-1),
            dict(key="fsi", name="金融壓力指數(聖路易聯準銀行，每週)", desc="18 個利率、利差、波動率合成；與標普500共用，是全市場壓力、不是納指專屬。0 = 長期平均，正數 = 壓力高於平均", unit="pt", dec=2, values=align(d, fs, ffill=True)),
        ]
        res["nasdaq"] = F.market_json("nasdaq", "美股納指恐慌度", "那斯達克100(QQQ)", d, c, comps, asof_note="美東收盤", stats_from="2001-01-23")
        res["nasdaq"]["construct_note"] = "這是依標普500同一套方法自建的納指恐慌度，不是對照網站的數字。波動用那斯達克100的 VXN，價格與實際波動用 QQQ（還原權息），因為 QQQ 對應標普的 SPY，而且 VXN 本來就是那斯達克100的波動率。沒有公開且夠長的「3 個月 VXN」，所以沒有期限結構那一項。"
    # ---------- 費半
    if len(sox) > 3000:
        d = sorted(k for k in sox if k <= done)
        c = np.array([sox[k] for k in d])
        ix = align(d, ixic, ffill=True)
        vxa, vxx = align(d, vxn), align(d, vix)
        comps = [
            dict(key="rv", name="費半實際波動(近 20 日，年化)", desc="費城半導體指數每天漲跌幅的標準差換成年化", unit="%", dec=1, values=F.realized_vol(c)),
            dict(key="dd", name="費半離近一年高點", desc="收盤比近 252 個交易日的最高收盤低幾 %", unit="%", dec=1, values=F.off_high(c), sign=-1),
            dict(key="r20", name="費半近 20 日漲跌", desc="跌得越多越快越恐慌", unit="%", dec=1, values=F.change(c, 20), sign=-1),
            dict(key="r5", name="費半近 5 日漲跌", desc="最近一週的急跌", unit="%", dec=1, values=F.change(c, 5), sign=-1),
        ]
        spx = align(d, spy, ffill=True)
        refs = [
            dict(key="vxn", name="那斯達克 100 波動率(VXN)", desc="科技股版的 VIX；費半沒有自己的波動率指數，放這裡參考", unit="pt", dec=2, values=vxa),
            dict(key="nrv", name="那斯達克實際波動(近 20 日，年化)", desc="那斯達克綜合指數每天漲跌幅的標準差換成年化", unit="%", dec=1, values=F.realized_vol(ix)),
            dict(key="ndd", name="那斯達克離近一年高點", desc="收盤比近 252 個交易日的最高收盤低幾 %", unit="%", dec=1, values=F.off_high(ix), sign=-1),
            dict(key="vxnvix", name="VXN − VIX", desc="正數越大 = 科技股的保險費比整個大盤貴越多", unit="pt", dec=1, values=vxa - vxx),
            dict(key="rel", name="費半比標普 500(近 20 日)", desc="費半近 20 日漲跌幅減標普 500 的；負 = 半導體比大盤弱", unit="%", dec=1, values=F.change(c, 20) - F.change(spx, 20), sign=-1),
        ]
        res["sox"] = F.market_json("sox", "費半恐慌度", "費半指數", d, c, comps, refs, asof_note="美東收盤", stats_from="1996-01-01")
    os.makedirs(OUT, exist_ok=True)
    for k, v in res.items():
        json.dump(v, open(os.path.join(OUT, f"{k}.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
        log(f"{k}: {v['asof']} score {v['score']} ({v['score_raw']}) {v['band']} | prev {v['prev']} week {v['week']} month {v['month']}")
        for r in v["components"]:
            log(f"   {r['name']}: {r['value']} pct {r['pct']}")
    update_us_extra()
    return 0 if len(res) == 3 else 1


CNN_RATING_ZH = {
    "extreme fear": "極度恐懼",
    "fear": "恐懼",
    "neutral": "中性",
    "greed": "貪婪",
    "extreme greed": "極度貪婪",
}
CNN_SUBS = [
    ("market_momentum_sp500", "標普動能"),
    ("stock_price_strength", "股價強度"),
    ("stock_price_breadth", "股價廣度"),
    ("put_call_options", "選擇權 Put/Call"),
    ("market_volatility_vix", "市場波動 VIX"),
    ("safe_haven_demand", "避險需求"),
    ("junk_bond_demand", "垃圾債需求"),
]


def _fetch_cnn_fng():
    """抓取 CNN 恐懼與貪婪指數官方公開 JSON（先 curl 瀏覽器標頭，失敗則 Playwright 備援）。"""
    import re
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    raw = None
    try:
        r = subprocess.run(
            [
                "curl", "-sSL", "--http1.1", "-m", "25",
                "-A", chrome_ua,
                "-H", "Accept: application/json, text/plain, */*",
                "-H", "Referer: https://edition.cnn.com/",
                "-H", "Origin: https://edition.cnn.com",
                url,
            ],
            capture_output=True,
            timeout=35,
        )
        if r.returncode == 0 and r.stdout.strip().startswith(b"{"):
            raw = r.stdout.decode("utf-8", "replace")
    except Exception:
        pass
    if not raw:
        try:
            import asyncio
            from playwright.async_api import async_playwright

            async def _pw():
                async with async_playwright() as p:
                    b = await p.chromium.launch(channel="chrome", headless=True)
                    ctx = await b.new_context(user_agent=chrome_ua)
                    pg = await ctx.new_page()
                    resp = await pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                    txt = await resp.text() if resp and resp.ok else ""
                    await b.close()
                    return txt

            cand = asyncio.run(_pw())
            if cand and cand.strip().startswith("{"):
                raw = cand
        except Exception as e:
            log(f"CNN F&G playwright fallback failed: {e}")
    if not raw:
        return None
    j = json.loads(raw)
    fg = j.get("fear_and_greed") or {}
    sc = fg.get("score")
    if sc is None:
        return None
    sc_r = round(float(sc), 1)
    rating_en = str(fg.get("rating") or "").strip().lower()
    ts = str(fg.get("timestamp") or "")
    asof = ts[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", ts) else dt.date.today().isoformat()

    def _num(x):
        return round(float(x), 1) if x is not None else None

    subs = []
    for k, label in CNN_SUBS:
        obj = j.get(k)
        if isinstance(obj, dict) and obj.get("score") is not None:
            r_en = str(obj.get("rating") or "").strip().lower()
            subs.append({
                "key": k,
                "name": label,
                "score": round(float(obj["score"]), 1),
                "rating": CNN_RATING_ZH.get(r_en, r_en or "—"),
            })
    return {
        "asof": asof,
        "score": sc_r,
        "fear_score": round(100.0 - sc_r, 1),
        "rating": CNN_RATING_ZH.get(rating_en, rating_en or "—"),
        "prev_close": _num(fg.get("previous_close")),
        "prev_1w": _num(fg.get("previous_1_week")),
        "prev_1m": _num(fg.get("previous_1_month")),
        "prev_1y": _num(fg.get("previous_1_year")),
        "subs": subs,
        "source": "CNN Fear & Greed Index",
        "url": "https://edition.cnn.com/markets/fear-and-greed",
    }


def _fetch_shiller_cape():
    """抓取標普 500 席勒本益比（Shiller CAPE）與 1881 年以來歷史百分位（MacroRadar 為主、thetrading.tools 備援）。"""
    import re
    chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    def _get_text(url):
        try:
            r = subprocess.run(["curl", "-sSL", "--http1.1", "-m", "25", "-A", chrome_ua, url], capture_output=True, timeout=35)
            if r.returncode == 0 and r.stdout:
                txt = re.sub(r"<[^>]+>", " ", r.stdout.decode("utf-8", "replace"))
                return re.sub(r"\s+", " ", txt)
        except Exception:
            pass
        return ""

    # Primary: MacroRadar
    txt = _get_text("https://www.macroradar.io/shiller-pe-ratio")
    if txt:
        m_val = re.search(r"latest reading:\s*([0-9]+\.[0-9]+)", txt, re.I) or re.search(r"Shiller PE Ratio \(CAPE\) Today:\s*([0-9]+\.[0-9]+)", txt, re.I)
        m_dt = re.search(r"Updated\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", txt, re.I)
        m_rk = re.search(r"Higher than all but\s*(\d+)\s*of\s*(\d+)\s*readings since\s*([0-9]{4})", txt, re.I)
        if m_val:
            val = round(float(m_val.group(1)), 2)
            asof = m_dt.group(1) if m_dt else dt.date.today().isoformat()
            rank_above = int(m_rk.group(1)) if m_rk else None
            total_m = int(m_rk.group(2)) if m_rk else None
            since_y = int(m_rk.group(3)) if m_rk else 1881
            pct = round((total_m - rank_above) / total_m * 100.0, 1) if (rank_above is not None and total_m) else None
            band = "高估警戒" if (pct is not None and pct >= 90) else ("偏高" if (pct is not None and pct >= 75) else ("中性偏高" if (pct is not None and pct >= 50) else "合理偏低"))
            return {
                "asof": asof,
                "value": val,
                "percentile": pct,
                "higher_than_all_but": rank_above,
                "total_months": total_m,
                "since_year": since_y,
                "median": 16.6,
                "record_high": 44.2,
                "band": band,
                "source": "Robert Shiller / MacroRadar",
                "url": "https://www.macroradar.io/shiller-pe-ratio",
            }

    # Fallback: thetrading.tools
    txt2 = _get_text("https://www.thetrading.tools/shiller-cape")
    if txt2:
        m_val = re.search(r"CAPE Ratio Today:\s*([0-9]+\.[0-9]+)", txt2, re.I)
        m_pct = re.search(r"Above\s*([0-9]+\.[0-9]+)%\s*of months", txt2, re.I)
        m_dt = re.search(r"Data as of\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", txt2, re.I)
        if m_val:
            val = round(float(m_val.group(1)), 2)
            pct = round(float(m_pct.group(1)), 1) if m_pct else None
            asof = m_dt.group(1) if m_dt else dt.date.today().isoformat()
            band = "高估警戒" if (pct is not None and pct >= 90) else ("偏高" if (pct is not None and pct >= 75) else ("中性偏高" if (pct is not None and pct >= 50) else "合理偏低"))
            return {
                "asof": asof,
                "value": val,
                "percentile": pct,
                "higher_than_all_but": None,
                "total_months": None,
                "since_year": 1881,
                "median": 16.6,
                "record_high": 44.2,
                "band": band,
                "source": "Robert Shiller / The Trading Tools",
                "url": "https://www.thetrading.tools/shiller-cape",
            }
    return None


def update_us_extra():
    """獨立軟性更新 data/fear/us_extra.json（CNN 恐懼貪婪 + Shiller CAPE）；任一失敗保留舊值，不影響主恐慌模型。"""
    path = os.path.join(OUT, "us_extra.json")
    old = {}
    if os.path.exists(path):
        try:
            old = json.load(open(path, "r", encoding="utf-8"))
        except Exception:
            old = {}
    out = dict(old)
    try:
        cnn = _fetch_cnn_fng()
        if cnn:
            out["cnn_fng"] = cnn
            log(f"cnn_fng: {cnn['asof']} score={cnn['score']} ({cnn['rating']}) fear={cnn['fear_score']}")
        else:
            log("cnn_fng: fetch failed; keeping previous copy")
    except Exception as e:
        log(f"cnn_fng error: {e}; keeping previous copy")

    try:
        cape = _fetch_shiller_cape()
        if cape:
            out["shiller_cape"] = cape
            log(f"shiller_cape: {cape['asof']} value={cape['value']} pct={cape['percentile']}% ({cape['band']})")
        else:
            log("shiller_cape: fetch failed; keeping previous copy")
    except Exception as e:
        log(f"shiller_cape error: {e}; keeping previous copy")

    if out:
        out["updated_at"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") + " (Asia/Taipei)"
        os.makedirs(OUT, exist_ok=True)
        json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    sys.exit(main())
