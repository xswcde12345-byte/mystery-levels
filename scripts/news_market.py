"""快訊頁附掛的全球行情（WORLD）與本週美國經濟日曆（ECO），皆免金鑰公開資料。"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; mystery-levels/1.0; +https://github.com/xswcde12345-byte/mystery-levels)"

WORLD_SYMBOLS = [
    ("ES=F",     "標普期",   "pt", 1),
    ("NQ=F",     "納指期",   "pt", 1),
    ("^SOX",     "費半",     "pt", 1),
    ("^TNX",     "美債10Y",  "bp", 2),
    ("DX-Y.NYB", "美元指數", "pt", 2),
    ("TSM",      "台積ADR",  "pt", 2),
    ("GC=F",     "黃金",     "pt", 1),
    ("CL=F",     "原油",     "pt", 2),
    ("BTC-USD",  "BTC",      "pt", 0),
]

ECO_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
ECO_REFRESH_SEC = 3600  # 每 60 分鐘更新一次經濟日曆即可

ECO_ZH = [
    ("Federal Funds Rate", "聯準會利率決議"),
    ("FOMC Economic Projections", "FOMC 經濟預測／點陣圖"),
    ("FOMC Statement", "FOMC 利率聲明"),
    ("FOMC Press Conference", "FOMC 記者會"),
    ("FOMC Meeting Minutes", "FOMC 會議紀要"),
    ("Core CPI m/m", "核心 CPI 月率"),
    ("Core CPI y/y", "核心 CPI 年率"),
    ("CPI m/m", "CPI 月率"),
    ("CPI y/y", "CPI 年率"),
    ("Core PCE Price Index m/m", "核心 PCE 月率"),
    ("Core PCE Price Index y/y", "核心 PCE 年率"),
    ("PCE Price Index m/m", "PCE 月率"),
    ("PCE Price Index y/y", "PCE 年率"),
    ("Core PPI m/m", "核心 PPI 月率"),
    ("Core PPI y/y", "核心 PPI 年率"),
    ("PPI m/m", "PPI 月率"),
    ("PPI y/y", "PPI 年率"),
    ("Non-Farm Employment Change", "非農就業人數"),
    ("Unemployment Rate", "失業率"),
    ("Unemployment Claims", "初領失業金人數"),
    ("Average Hourly Earnings m/m", "平均時薪月率"),
    ("ADP Non-Farm Employment Change", "ADP 小非農就業"),
    ("JOLTS Job Openings", "JOLTS 職位空缺"),
    ("Core Retail Sales m/m", "核心零售銷售月率"),
    ("Retail Sales m/m", "零售銷售月率"),
    ("ISM Manufacturing PMI", "ISM 製造業 PMI"),
    ("ISM Services PMI", "ISM 服務業 PMI"),
    ("Flash Manufacturing PMI", "製造業 PMI 初值"),
    ("Flash Services PMI", "服務業 PMI 初值"),
    ("Advance GDP q/q", "GDP 季率初值"),
    ("Prelim GDP q/q", "GDP 季率修正值"),
    ("Final GDP q/q", "GDP 季率終值"),
    ("Advance GDP Price Index q/q", "GDP 物價指數季率初值"),
    ("Prelim GDP Price Index q/q", "GDP 物價指數季率修正值"),
    ("Final GDP Price Index q/q", "GDP 物價指數季率終值"),
    ("Prelim UoM Consumer Sentiment", "密大消費者信心初值"),
    ("Revised UoM Consumer Sentiment", "密大消費者信心終值"),
    ("CB Consumer Confidence", "諮商會消費者信心"),
    ("Durable Goods Orders m/m", "耐久財訂單月率"),
    ("Core Durable Goods Orders m/m", "核心耐久財訂單月率"),
    ("Fed Chair Powell Speaks", "鮑爾談話"),
    ("Fed Chair Warsh Speaks", "沃許談話"),
    ("Treasury Sec Bessent Speaks", "美財長貝森特談話"),
    ("10-y Bond Auction", "10 年期美債標售"),
    ("30-y Bond Auction", "30 年期美債標售"),
    ("Crude Oil Inventories", "EIA 原油庫存"),
]


def _get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _one_quote(spec):
    sym, name, kind, dec = spec
    qsym = urllib.parse.quote(sym)
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            url = f"https://{host}/v8/finance/chart/{qsym}?interval=1d&range=1d"
            j = _get_json(url, timeout=10)
            m = j["chart"]["result"][0]["meta"]
            p = m.get("regularMarketPrice")
            pc = m.get("chartPreviousClose") or m.get("previousClose")
            if p is None:
                continue
            item = {"s": sym, "n": name, "p": round(float(p), dec), "d": dec, "k": kind}
            if pc:
                pc = float(pc)
                if kind == "bp":
                    item["c"] = round((float(p) - pc) * 100, 1)  # basis points
                else:
                    item["c"] = round((float(p) - pc) / pc * 100, 2)  # percent
            return item
        except Exception:
            continue
    return None


def fetch_world(prev_world: list | None = None) -> tuple[list, bool]:
    prev_map = {x["s"]: x for x in (prev_world or []) if isinstance(x, dict) and x.get("s")}
    out = []
    for sp in WORLD_SYMBOLS:
        sym = sp[0]
        it = _one_quote(sp)
        if it:
            out.append(it)
        elif sym in prev_map:
            out.append(prev_map[sym])
        time.sleep(0.15)
    changed = any(
        (x["s"] not in prev_map or prev_map[x["s"]].get("p") != x.get("p"))
        for x in out
    )
    return out, changed


FED_NAMES = {"Waller": "沃勒", "Bowman": "鮑曼", "Williams": "威廉斯", "Jefferson": "傑佛遜", "Barr": "巴爾",
             "Cook": "庫克", "Logan": "洛根", "Goolsbee": "古爾斯比", "Daly": "戴利", "Hammack": "哈瑪克",
             "Musalem": "穆薩萊姆", "Kashkari": "卡什卡利", "Schmid": "施密德", "Bostic": "博斯蒂克",
             "Miran": "米蘭", "Paulson": "保爾森", "Collins": "柯林斯", "Barkin": "巴爾金", "Harker": "哈克",
             "Powell": "鮑爾", "Warsh": "沃許", "Bessent": "貝森特", "Hassett": "哈塞特"}
ROLE_ZH = [("FOMC Member", "FOMC 委員"), ("Fed Vice Chair for Supervision", "聯準會監管副主席"),
           ("Fed Vice Chair", "聯準會副主席"), ("Fed Chair", "聯準會主席"), ("Fed Governor", "聯準會理事"),
           ("Treasury Sec", "美財長"), ("President", "總統")]
SPEAKS_RE = re.compile(r"^(.*?)\s*Speaks$", re.I)


def _eco_zh(title: str) -> str:
    for en, zh in ECO_ZH:
        if title.lower() == en.lower():
            return zh
    t = title
    for en, zh in ECO_ZH:
        if en.lower() in t.lower():
            return f"{zh}（{title}）"
    m = SPEAKS_RE.match(title)                 # 對照表沒列到的官員發言：「FOMC Member Waller Speaks」→「FOMC 委員 沃勒 談話」
    if m:
        who = m.group(1)
        for en, zh in ROLE_ZH:
            if who.startswith(en):
                who = zh + who[len(en):]
                break
        who = " ".join(FED_NAMES.get(w, w) for w in who.split())
        return f"{who} 談話"
    return title


def fetch_eco(prev_eco: dict | None, now: float) -> dict | None:
    if isinstance(prev_eco, dict) and prev_eco.get("fetched_at") and now - prev_eco["fetched_at"] < ECO_REFRESH_SEC:
        return prev_eco
    try:
        raw = _get_json(ECO_URL, timeout=12)
        if not isinstance(raw, list):
            return prev_eco
        events = []
        for x in raw:
            if x.get("country") != "USD":
                continue
            imp = x.get("impact", "")
            if imp not in ("High", "Medium"):
                continue
            ds = x.get("date") or ""
            try:
                t = int(dt.datetime.fromisoformat(ds).timestamp())
            except Exception:
                continue
            title = (x.get("title") or "").strip()
            if not title:
                continue
            events.append({
                "t": t,
                "n": _eco_zh(title),
                "en": title,
                "i": "H" if imp == "High" else "M",
                "f": (x.get("forecast") or "").strip(),
                "p": (x.get("previous") or "").strip(),
            })
        events.sort(key=lambda e: (e["t"], 0 if e["i"] == "H" else 1))
        return {"fetched_at": int(now), "events": events}
    except Exception:
        return prev_eco
