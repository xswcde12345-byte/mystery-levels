#!/usr/bin/env python3
"""今日焦點（各市場當日與本週重要行事曆＋權值股財報）資料更新腳本。

全免費、免 API Key：
1. Forex Factory 公開週更 JSON（美／日／歐英／中港 High & Medium 總經數據）
2. Nasdaq 官方公開財報行事曆 JSON（市值 >= 500 億美元或核心 AI/半導體/權值白名單）
3. 證交所 OpenAPI 除權息預告（TWT48U_ALL）＋程式自動推算固定週期事件（台指期結算、月營收截止、美股四巫日）
4. yfinance 查詢台／日／歐／港關鍵龍頭未來 7 天財報日

所有時間統一換算為台灣時間（Asia/Taipei, UTC+8）。
任一來源失敗個別警告並繼續；全部外部來源失敗時保留既有有效 JSON 並以 exit 0 軟性結束。
"""
from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import datetime as dt
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = str(Path(__file__).resolve().parent)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tw_calendar  # noqa: E402
import us_calendar  # noqa: E402

TST = dt.timezone(dt.timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

FF_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
]
TV_ECO_URL = "https://economic-calendar.tradingview.com/events"
NASDAQ_URL = "https://api.nasdaq.com/api/calendar/earnings?date={date}"
TWSE_EXDIV_URL = "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"

MARKET_META: dict[str, dict[str, str]] = {
    "tw": {"flag": "🇹🇼", "label": "台股"},
    "us": {"flag": "🇺🇸", "label": "美股／美債"},
    "jp": {"flag": "🇯🇵", "label": "日本"},
    "eu": {"flag": "🇪🇺", "label": "歐英"},
    "cn": {"flag": "🇨🇳", "label": "中港"},
}

FF_COUNTRY_MAP: dict[str, tuple[str, str]] = {
    "USD": ("us", "🇺🇸"),
    "JPY": ("jp", "🇯🇵"),
    "EUR": ("eu", "🇪🇺"),
    "GBP": ("eu", "🇬🇧"),
    "CNY": ("cn", "🇨🇳"),
}

TV_COUNTRY_MAP: dict[str, tuple[str, str, str]] = {
    "US": ("USD", "us", "🇺🇸"),
    "JP": ("JPY", "jp", "🇯🇵"),
    "EU": ("EUR", "eu", "🇪🇺"),
    "GB": ("GBP", "eu", "🇬🇧"),
    "CN": ("CNY", "cn", "🇨🇳"),
    "TW": ("TWD", "tw", "🇹🇼"),
}

# TradingView 中等重要度但屬市場一線風向球者，自動升格為重大（high）
TV_PROMOTE_HIGH_KEYS = (
    "adp employment", "non farm payroll", "non-farm payroll", "jolts job openings",
    "ism manufacturing pmi", "ism services pmi", "unemployment rate",
    "core inflation rate yoy", "inflation rate yoy", "core pce", "pce price",
    "fomc", "interest rate decision", "retail sales mom", "gdp growth rate",
    "initial jobless claims", "michigan consumer sentiment", "ppi mom", "core ppi",
)

# TradingView 中等重要度白名單（過濾過度瑣碎分項，保留具參考價值的總經數據）
TV_MED_KEEP_KEYS = (
    "ism manufacturing employment", "core inflation rate mom", "inflation rate mom",
    "retail sales", "unemployment", "industrial production", "durable goods",
    "housing starts", "building permits", "existing home", "new home",
    "ppi", "pmi", "gdp", "trade balance", "balance of trade",
    "exports yoy", "imports yoy", "consumer confidence", "tankan", "ifo", "zew",
)

ECO_ZH: list[tuple[str, str]] = [
    # 美國聯準會與總經
    ("Federal Funds Rate", "聯準會利率決議"),
    ("Fed Interest Rate Decision", "聯準會利率決議"),
    ("FOMC Economic Projections", "FOMC 經濟預測／點陣圖"),
    ("FOMC Statement", "FOMC 利率聲明"),
    ("FOMC Press Conference", "FOMC 記者會"),
    ("FOMC Meeting Minutes", "FOMC 會議紀要"),
    ("FOMC Minutes", "FOMC 會議紀要"),
    ("Core Inflation Rate YoY Flash", "核心 CPI 年率初值"),
    ("Core Inflation Rate MoM Flash", "核心 CPI 月率初值"),
    ("Inflation Rate YoY Flash", "CPI 年率初值"),
    ("Inflation Rate MoM Flash", "CPI 月率初值"),
    ("Core Inflation Rate YoY", "核心 CPI 年率"),
    ("Core Inflation Rate MoM", "核心 CPI 月率"),
    ("Inflation Rate YoY", "CPI 年率"),
    ("Inflation Rate MoM", "CPI 月率"),
    ("Core CPI m/m", "核心 CPI 月率"),
    ("Core CPI y/y", "核心 CPI 年率"),
    ("CPI m/m", "CPI 月率"),
    ("CPI y/y", "CPI 年率"),
    ("Core PCE Price Index m/m", "核心 PCE 月率"),
    ("Core PCE Price Index y/y", "核心 PCE 年率"),
    ("Core PCE Price Index MoM", "核心 PCE 月率"),
    ("Core PCE Price Index YoY", "核心 PCE 年率"),
    ("PCE Price Index m/m", "PCE 月率"),
    ("PCE Price Index y/y", "PCE 年率"),
    ("PCE Price Index MoM", "PCE 月率"),
    ("PCE Price Index YoY", "PCE 年率"),
    ("Core PPI m/m", "核心 PPI 月率"),
    ("Core PPI y/y", "核心 PPI 年率"),
    ("Core PPI MoM", "核心 PPI 月率"),
    ("Core PPI YoY", "核心 PPI 年率"),
    ("PPI m/m", "PPI 月率"),
    ("PPI y/y", "PPI 年率"),
    ("PPI MoM", "PPI 月率"),
    ("PPI YoY", "PPI 年率"),
    ("Non-Farm Employment Change", "美國非農就業人數"),
    ("Non Farm Payrolls", "美國非農就業人數"),
    ("Non-Farm Payrolls", "美國非農就業人數"),
    ("Unemployment Rate", "失業率"),
    ("Unemployment Claims", "初領失業金人數"),
    ("Initial Jobless Claims", "初領失業金人數"),
    ("Average Hourly Earnings m/m", "平均時薪月率"),
    ("Average Hourly Earnings MoM", "平均時薪月率"),
    ("ADP Non-Farm Employment Change", "ADP 小非農就業"),
    ("ADP Employment Change", "ADP 小非農就業"),
    ("JOLTS Job Openings", "JOLTS 職位空缺"),
    ("JOLTs Job Openings", "JOLTS 職位空缺"),
    ("Core Retail Sales m/m", "核心零售銷售月率"),
    ("Core Retail Sales MoM", "核心零售銷售月率"),
    ("Retail Sales m/m", "零售銷售月率"),
    ("Retail Sales MoM", "零售銷售月率"),
    ("Retail Sales y/y", "零售銷售年率"),
    ("Retail Sales YoY", "零售銷售年率"),
    ("ISM Manufacturing PMI", "ISM 製造業 PMI"),
    ("ISM Services PMI", "ISM 服務業 PMI"),
    ("ISM Manufacturing Employment", "ISM 製造業就業指數"),
    ("ISM Manufacturing Prices", "ISM 製造業物價指數"),
    ("Flash Manufacturing PMI", "製造業 PMI 初值"),
    ("Flash Services PMI", "服務業 PMI 初值"),
    ("Final Manufacturing PMI", "製造業 PMI 終值"),
    ("Final Services PMI", "服務業 PMI 終值"),
    ("RatingDog Manufacturing PMI", "財新製造業 PMI"),
    ("RatingDog Services PMI", "財新服務業 PMI"),
    ("NBS Manufacturing PMI", "官方製造業 PMI"),
    ("NBS Non Manufacturing PMI", "官方非製造業 PMI"),
    ("Manufacturing PMI", "製造業 PMI"),
    ("Non-Manufacturing PMI", "非製造業 PMI"),
    ("Services PMI", "服務業 PMI"),
    ("Caixin Manufacturing PMI", "財新製造業 PMI"),
    ("Caixin Services PMI", "財新服務業 PMI"),
    ("Advance GDP q/q", "GDP 季率初值"),
    ("Prelim GDP q/q", "GDP 季率修正值"),
    ("Final GDP q/q", "GDP 季率終值"),
    ("GDP Growth Rate QoQ", "GDP 季率"),
    ("GDP Growth Rate YoY", "GDP 年率"),
    ("GDP q/q", "GDP 季率"),
    ("GDP m/m", "GDP 月率"),
    ("GDP q/y", "GDP 年率"),
    ("GDP y/y", "GDP 年率"),
    ("Prelim UoM Consumer Sentiment", "密大消費者信心初值"),
    ("Michigan Consumer Sentiment Prel", "密大消費者信心初值"),
    ("Revised UoM Consumer Sentiment", "密大消費者信心終值"),
    ("Michigan Consumer Sentiment Final", "密大消費者信心終值"),
    ("CB Consumer Confidence", "諮商會消費者信心"),
    ("Consumer Confidence", "消費者信心指數"),
    ("Durable Goods Orders m/m", "耐久財訂單月率"),
    ("Durable Goods Orders MoM", "耐久財訂單月率"),
    ("Core Durable Goods Orders m/m", "核心耐久財訂單月率"),
    ("Existing Home Sales", "成屋銷售"),
    ("New Home Sales", "新屋銷售"),
    ("Pending Home Sales m/m", "成屋簽約銷售月率"),
    ("Building Permits", "營建許可"),
    ("Housing Starts", "新屋開工"),
    ("Crude Oil Inventories", "EIA 原油庫存"),
    ("Natural Gas Storage", "EIA 天然氣庫存"),
    ("10-y Bond Auction", "10 年期美債標售"),
    ("30-y Bond Auction", "30 年期美債標售"),
    ("Chicago PMI", "芝加哥 PMI"),
    ("Prelim Wholesale Inventories m/m", "批發庫存月率初值"),
    ("Final Wholesale Inventories m/m", "批發庫存月率終值"),
    ("S&P/CS Composite-20 HPI y/y", "Case-Shiller 20 城房價年率"),
    ("HPI m/m", "FHFA 房價指數月率"),
    ("Goods Trade Balance", "商品貿易帳"),
    ("Prelim Industrial Production m/m", "工業產出月率初值"),
    ("Fed Chair Powell Speaks", "鮑爾談話"),
    ("Fed Chair Warsh Speaks", "沃許談話"),
    ("Treasury Sec Bessent Speaks", "美財長貝森特談話"),
    # 日本
    ("BOJ Policy Rate", "日本央行利率決議"),
    ("BoJ Interest Rate Decision", "日本央行利率決議"),
    ("BOJ Monetary Policy Statement", "日本央行利率聲明"),
    ("BOJ Outlook Report", "日本央行經濟展望報告"),
    ("BOJ Press Conference", "日本央行記者會"),
    ("BOJ Summary of Opinions", "日本央行意見摘要"),
    ("BOJ Gov Ueda Speaks", "日銀總裁植田和男談話"),
    ("Tokyo Core CPI y/y", "東京核心 CPI 年率"),
    ("National Core CPI y/y", "日本全國核心 CPI 年率"),
    ("Tankan Manufacturing Index", "日本短觀製造業指數"),
    ("Tankan Non-Manufacturing Index", "日本短觀非製造業指數"),
    ("Household Spending y/y", "日本家庭支出年率"),
    ("Average Cash Earnings y/y", "日本平均現金薪資年率"),
    # 歐元區／英國
    ("Main Refinancing Rate", "歐洲央行利率決議"),
    ("ECB Interest Rate Decision", "歐洲央行利率決議"),
    ("Monetary Policy Statement", "央行貨幣政策聲明"),
    ("ECB Press Conference", "歐洲央行記者會"),
    ("ECB President Lagarde Speaks", "歐央行長拉加德談話"),
    ("Official Bank Rate", "英國央行利率決議"),
    ("BoE Interest Rate Decision", "英國央行利率決議"),
    ("MPC Official Bank Rate Votes", "英國央行利率投票比"),
    ("BOE Monetary Policy Report", "英國央行貨幣政策報告"),
    ("BOE Gov Bailey Speaks", "英央行長貝利談話"),
    ("German Ifo Business Climate", "德國 Ifo 商業景氣指數"),
    ("German ZEW Economic Sentiment", "德國 ZEW 經濟景氣指數"),
    ("German Prelim CPI m/m", "德國 CPI 月率初值"),
    ("Core CPI Flash Estimate y/y", "歐元區核心 CPI 年率初值"),
    ("CPI Flash Estimate y/y", "歐元區 CPI 年率初值"),
    ("Claimant Count Change", "英國失業金申請人數變動"),
    # 中國／亞洲貿易
    ("Industrial Production y/y", "工業增加值年率"),
    ("Fixed Asset Investment ytd/y", "固定資產投資年率"),
    ("Balance of Trade", "貿易帳"),
    ("Trade Balance", "貿易帳"),
    ("Exports YoY", "出口年率"),
    ("Imports YoY", "進口年率"),
    ("USD-Denominated Trade Balance", "美元計價貿易帳"),
    ("1-y Loan Prime Rate", "中國 1 年期 LPR"),
    ("5-y Loan Prime Rate", "中國 5 年期 LPR"),
    ("New Loans", "新增人民幣貸款"),
]

COUNTRY_PREFIX = {"USD": "美國", "JPY": "日本", "EUR": "歐元區", "GBP": "英國", "CNY": "中國", "TWD": "台灣"}

# Forex Factory 在淡季／跨年週常將關鍵數據降標為 Low；命中以下白名單仍收錄並給予適當重要度
FF_LOW_HIGH_KEYS: tuple[str, ...] = (
    "fomc",
    "federal funds rate",
    "non-farm employment",
    "unemployment rate",
    "unemployment claims",
    "core cpi",
    "cpi y/y",
    "cpi m/m",
    "core pce",
    "pce price index",
    "ism manufacturing",
    "ism services",
    "chicago pmi",
    "manufacturing pmi",
    "non-manufacturing pmi",
    "boj policy",
    "boj summary of opinions",
    "ecb press conference",
    "gdp q/q",
    "advance gdp",
)
FF_LOW_MED_KEYS: tuple[str, ...] = (
    "wholesale inventories",
    "s&p/cs composite-20",
    "case-shiller",
    "crude oil inventories",
    "retail sales",
    "durable goods",
    "consumer confidence",
    "consumer sentiment",
    "jolts",
    "adp non-farm",
    "pending home sales",
    "existing home sales",
    "new home sales",
    "industrial production",
    "trade balance",
    "bond auction",
)

US_EARNINGS_WHITELIST: set[str] = {
    "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD",
    "TSM", "ASML", "MU", "ORCL", "SMCI", "QCOM", "INTC", "ARM", "PLTR",
    "NFLX", "JPM", "GS", "BAC", "UNH", "LLY", "XOM", "BABA", "PDD", "JD",
    "SONY", "TM",
}

TW_EXDIV_WATCHLIST: set[str] = {
    "2330", "2317", "2454", "2308", "2382", "2303", "3711",
    "2881", "2882", "2891", "2886", "2884", "2885", "2892",
    "2603", "2609", "2615", "2412", "1301", "1303", "2002",
    "1216", "3231", "2357", "2379", "3008", "3034", "6669",
    "0050", "0056", "00878", "00919", "00929", "00940", "00713",
    "006208", "00679B", "00687B",
}

# 非美股龍頭財報白名單（yfinance 補強）
GLOBAL_LEADERS: list[tuple[str, str, str, str]] = [
    # (yfinance_symbol, display_name, market_key, flag)
    ("2330.TW", "台積電 (2330)", "tw", "🇹🇼"),
    ("2317.TW", "鴻海 (2317)", "tw", "🇹🇼"),
    ("2454.TW", "聯發科 (2454)", "tw", "🇹🇼"),
    ("2382.TW", "廣達 (2382)", "tw", "🇹🇼"),
    ("2308.TW", "台達電 (2308)", "tw", "🇹🇼"),
    ("2303.TW", "聯電 (2303)", "tw", "🇹🇼"),
    ("3711.TW", "日月光投控 (3711)", "tw", "🇹🇼"),
    ("2881.TW", "富邦金 (2881)", "tw", "🇹🇼"),
    ("2882.TW", "國泰金 (2882)", "tw", "🇹🇼"),
    ("2603.TW", "長榮 (2603)", "tw", "🇹🇼"),
    ("8035.T", "東京威力科創 (8035.T)", "jp", "🇯🇵"),
    ("6857.T", "愛德萬測試 (6857.T)", "jp", "🇯🇵"),
    ("9984.T", "軟銀集團 (9984.T)", "jp", "🇯🇵"),
    ("7203.T", "豐田汽車 (7203.T)", "jp", "🇯🇵"),
    ("6758.T", "索尼 (6758.T)", "jp", "🇯🇵"),
    ("9983.T", "迅銷 (9983.T)", "jp", "🇯🇵"),
    ("0700.HK", "騰訊控股 (0700.HK)", "cn", "🇭🇰"),
    ("9988.HK", "阿里巴巴 (9988.HK)", "cn", "🇭🇰"),
    ("1211.HK", "比亞迪 (1211.HK)", "cn", "🇭🇰"),
    ("1810.HK", "小米集團 (1810.HK)", "cn", "🇭🇰"),
    ("3690.HK", "美團 (3690.HK)", "cn", "🇭🇰"),
    ("9888.HK", "百度 (9888.HK)", "cn", "🇭🇰"),
    ("ASML.AS", "艾司摩爾 (ASML.AS)", "eu", "🇪🇺"),
    ("MC.PA", "LVMH (MC.PA)", "eu", "🇪🇺"),
    ("SAP.DE", "思愛普 (SAP.DE)", "eu", "🇪🇺"),
    ("NOVO-B.CO", "諾和諾德 (NOVO-B.CO)", "eu", "🇪🇺"),
]


def _http_json(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> Any:
    hdrs = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw)


def _translate_eco(country: str, title: str) -> str:
    t_low = title.strip().lower()
    zh = None
    for en, mapped in ECO_ZH:
        if t_low == en.lower():
            zh = mapped
            break
    if zh is None:
        for en, mapped in ECO_ZH:
            if en.lower() in t_low:
                zh = f"{mapped}"
                break
    if zh is None:
        return title.strip()
    prefix = COUNTRY_PREFIX.get(country, "")
    if prefix and not any(k in zh for k in ("美國", "日本", "歐元區", "英國", "中國", "聯準會", "FOMC", "鮑爾", "沃許", "美財長", "日銀", "德國", "東京")):
        return f"{prefix}{zh}"
    return zh


def _eco_detail(title_en: str, country: str) -> str:
    low = title_en.lower()
    if any(k in low for k in ("cpi", "pce", "ppi", "inflation")):
        return "核心通膨風向球：若高於預期容易推升公債殖利率、壓抑成長股；低於預期則有助強化降息空間。"
    if any(k in low for k in ("non-farm", "unemployment", "payroll", "jolts", "earnings", "claimant")):
        return "就業市場關鍵指標：過熱將限縮央行降息幅度，顯著降溫則可能引發景氣放緩擔憂。"
    if any(k in low for k in ("rate", "fomc", "boj", "ecb", "boe", "monetary policy", "speaks", "press conference")):
        return "央行利率與政策風向：決議結果與會後措辭（偏鷹或偏鴿）通常直接主導短線股、債、匯波動。"
    if any(k in low for k in ("pmi", "gdp", "tankan", "ifo", "zew", "confidence", "sentiment")):
        return "景氣榮枯領先指標：PMI 以 50 為榮枯線，數據優於預期有利景氣循環股與風險偏好。"
    if any(k in low for k in ("retail", "durable", "home", "housing", "industrial", "trade")):
        return "實體經濟與消費動能指標，用來驗證內需與製造業是否維持韌性。"
    if "oil" in low:
        return "能源庫存變化直接牽動油價與通膨預期，進而影響能源類股與債市情緒。"
    if "auction" in low:
        return "美債標售投標倍數與得標利率反映市場承接意願，若買氣疲弱易引發長端殖利率急彈。"
    return f"{COUNTRY_PREFIX.get(country, '')}重要總經事件，留意公布前後短線波動擴大。"


def fetch_forexfactory(start_d: dt.date, end_d: dt.date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    ok_urls = 0
    errors: list[str] = []

    for idx, url in enumerate(FF_URLS):
        if idx > 0:
            time.sleep(1.5)
        try:
            data = _http_json(url, timeout=15)
            if not isinstance(data, list):
                errors.append(f"{url}: non-list")
                continue
            ok_urls += 1
            for item in data:
                if not isinstance(item, dict):
                    continue
                country = (item.get("country") or "").strip().upper()
                if country not in FF_COUNTRY_MAP:
                    continue
                imp_raw = (item.get("impact") or "").strip()
                title_en = (item.get("title") or "").strip()
                if not title_en:
                    continue
                t_low = title_en.lower()
                if imp_raw == "High":
                    impact = "high"
                elif imp_raw == "Medium":
                    impact = "medium"
                elif imp_raw == "Low":
                    if any(k in t_low for k in FF_LOW_HIGH_KEYS):
                        impact = "high"
                    elif any(k in t_low for k in FF_LOW_MED_KEYS):
                        impact = "medium"
                    else:
                        continue
                else:
                    continue
                ds = (item.get("date") or "").strip()
                if not ds:
                    continue
                try:
                    dt_obj = dt.datetime.fromisoformat(ds).astimezone(TST)
                except Exception:
                    continue
                ev_d = dt_obj.date()
                if ev_d < start_d or ev_d > end_d:
                    continue
                date_str = ev_d.isoformat()
                time_str = dt_obj.strftime("%H:%M")
                dedup_key = (country, t_low, date_str, time_str)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                mkt_key, flag = FF_COUNTRY_MAP[country]
                forecast = (item.get("forecast") or "").strip()
                previous = (item.get("previous") or "").strip()
                actual = (item.get("actual") or "").strip()
                parts = []
                if actual:
                    parts.append(f"實際 {actual}")
                if forecast:
                    parts.append(f"預期 {forecast}")
                if previous:
                    parts.append(f"前值 {previous}")
                metric_text = " · ".join(parts) if parts else "無預期值"

                title_zh = _translate_eco(country, title_en)
                events.append({
                    "id": f"ff-{country}-{date_str}-{time_str}-{abs(hash(title_en)) % 100000}",
                    "date": date_str,
                    "time": time_str,
                    "time_sort": time_str,
                    "session_tag": "",
                    "market": mkt_key,
                    "flag": flag,
                    "market_label": MARKET_META[mkt_key]["label"],
                    "title": title_zh,
                    "title_en": title_en,
                    "impact": impact,
                    "category": "總經",
                    "metric_text": metric_text,
                    "forecast": forecast,
                    "previous": previous,
                    "actual": actual,
                    "detail": _eco_detail(title_en, country),
                    "source": "Forex Factory",
                    "url": "https://www.forexfactory.com/calendar",
                })
        except Exception as exc:
            errors.append(f"{url}: {exc}")

    ok = ok_urls > 0
    if not ok:
        print(f"::warning::Forex Factory fetch failed: {'; '.join(errors)}", file=sys.stderr)
    return events, {
        "id": "forexfactory",
        "name": "Forex Factory 全球總經",
        "ok": ok,
        "count": len(events),
        "error": "; ".join(errors) if not ok else "",
    }


def _fmt_tv_val(val: Any, scale: str | None, unit: str | None) -> str:
    if val is None or val == "":
        return ""
    try:
        num = float(val)
        s = f"{num:g}"
    except Exception:
        s = str(val).strip()
    sc = (scale or "").strip()
    un = (unit or "").strip()
    if un == "$":
        return f"${s}{sc}"
    if un == "%":
        return f"{s}%"
    return f"{s}{sc}{un}"


def _eco_topic(title_en: str) -> str:
    low = (title_en or "").lower()
    if "adp" in low:
        return "adp"
    if "non-farm" in low or "non farm" in low:
        return "nfp"
    if "jolts" in low:
        return "jolts"
    if "ism" in low and ("manufact" in low or "mfg" in low):
        return "ism_mfg" if "pmi" in low else "ism_mfg_sub"
    if "ism" in low and ("service" in low or "non-manufact" in low):
        return "ism_svc" if "pmi" in low else "ism_svc_sub"
    if "unemployment rate" in low:
        return "unemp_rate"
    if "jobless claims" in low or "unemployment claims" in low:
        return "claims"
    if "core" in low and ("cpi" in low or "inflation" in low):
        return "core_cpi"
    if "cpi" in low or "inflation" in low:
        return "cpi"
    if "core" in low and "pce" in low:
        return "core_pce"
    if "pce" in low:
        return "pce"
    if "ppi" in low:
        return "ppi"
    if "retail sales" in low:
        return "retail"
    if "michigan" in low or "uom" in low:
        return "michigan"
    if "fomc" in low or "interest rate decision" in low or "federal funds rate" in low:
        return "rate"
    if "gdp" in low:
        return "gdp"
    return ""


def fetch_tradingview_eco(
    start_d: dt.date,
    end_d: dt.date,
    existing_events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen_title: set[tuple[str, str, str, str]] = set()
    seen_topic: set[tuple[str, str, str, str]] = set()

    for ev in existing_events:
        mk = ev.get("market", "")
        ds = ev.get("date", "")
        ts = ev.get("time", "")
        tzh = ev.get("title", "")
        if mk and ds:
            seen_title.add((mk, ds, ts, tzh))
            tp = _eco_topic(ev.get("title_en", ""))
            if tp:
                seen_topic.add((mk, ds, ts, tp))

    url = (
        f"{TV_ECO_URL}?from={start_d.isoformat()}T00:00:00.000Z"
        f"&to={end_d.isoformat()}T23:59:59.000Z"
        f"&countries={','.join(TV_COUNTRY_MAP.keys())}"
    )
    headers = {
        "User-Agent": UA,
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
        "Accept": "application/json",
    }
    err_msg = ""
    ok = False
    try:
        j = _http_json(url, headers=headers, timeout=15)
        raw_list = (j or {}).get("result")
        if not isinstance(raw_list, list):
            raise ValueError("non-list result")
        ok = True
        local_seen: set[tuple[str, str, str, str]] = set()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            cc = (item.get("country") or "").strip().upper()
            if cc not in TV_COUNTRY_MAP:
                continue
            imp_num = item.get("importance")
            if imp_num not in (0, 1):
                continue
            title_en = (item.get("title") or "").strip()
            if not title_en:
                continue
            t_low = title_en.lower()
            if imp_num == 1:
                impact = "high"
            elif any(k in t_low for k in TV_PROMOTE_HIGH_KEYS):
                impact = "high"
            elif any(k in t_low for k in TV_MED_KEEP_KEYS):
                impact = "medium"
            else:
                continue

            ds_raw = (item.get("date") or "").strip()
            if not ds_raw:
                continue
            try:
                dt_obj = dt.datetime.fromisoformat(ds_raw.replace("Z", "+00:00")).astimezone(TST)
            except Exception:
                continue
            ev_d = dt_obj.date()
            if ev_d < start_d or ev_d > end_d:
                continue

            date_str = ev_d.isoformat()
            time_str = dt_obj.strftime("%H:%M")
            cur_code, mkt_key, flag = TV_COUNTRY_MAP[cc]
            lkey = (cc, t_low, date_str, time_str)
            if lkey in local_seen:
                continue
            local_seen.add(lkey)

            title_zh = _translate_eco(cur_code, title_en)
            if (mkt_key, date_str, time_str, title_zh) in seen_title:
                continue
            tp = _eco_topic(title_en)
            if tp and (mkt_key, date_str, time_str, tp) in seen_topic:
                continue

            scale = item.get("scale")
            unit = item.get("unit")
            forecast = _fmt_tv_val(item.get("forecast"), scale, unit)
            previous = _fmt_tv_val(item.get("previous"), scale, unit)
            actual = _fmt_tv_val(item.get("actual"), scale, unit)
            parts = []
            if actual:
                parts.append(f"實際 {actual}")
            if forecast:
                parts.append(f"預期 {forecast}")
            if previous:
                parts.append(f"前值 {previous}")
            metric_text = " · ".join(parts) if parts else "無預期值"

            seen_title.add((mkt_key, date_str, time_str, title_zh))
            if tp:
                seen_topic.add((mkt_key, date_str, time_str, tp))

            events.append({
                "id": f"tv-{cc}-{date_str}-{time_str}-{abs(hash(title_en)) % 100000}",
                "date": date_str,
                "time": time_str,
                "time_sort": time_str,
                "session_tag": "",
                "market": mkt_key,
                "flag": flag,
                "market_label": MARKET_META[mkt_key]["label"],
                "title": title_zh,
                "title_en": title_en,
                "impact": impact,
                "category": "總經",
                "metric_text": metric_text,
                "forecast": forecast,
                "previous": previous,
                "actual": actual,
                "detail": _eco_detail(title_en, cur_code),
                "source": "TradingView 全球總經",
                "url": "https://www.tradingview.com/economic-calendar/",
            })
    except Exception as exc:
        err_msg = str(exc)
        print(f"::warning::TradingView economic calendar fetch failed: {exc}", file=sys.stderr)

    return events, {
        "id": "tradingview_eco",
        "name": "TradingView 全球總經（含下週）",
        "ok": ok,
        "count": len(events),
        "error": err_msg,
    }


def _parse_market_cap(raw: Any) -> float:
    if raw is None:
        return 0.0
    s = str(raw).replace("$", "").replace(",", "").strip()
    if not s or s.upper() in ("N/A", "NA", "NONE", "-"):
        return 0.0
    mult = 1.0
    if s.endswith("T"):
        mult, s = 1e12, s[:-1]
    elif s.endswith("B"):
        mult, s = 1e9, s[:-1]
    elif s.endswith("M"):
        mult, s = 1e6, s[:-1]
    try:
        return float(s) * mult
    except Exception:
        return 0.0


def _fmt_cap_b(cap: float) -> str:
    if cap >= 1e12:
        return f"${cap / 1e12:.2f}T"
    if cap >= 1e9:
        return f"${cap / 1e9:.0f}B"
    return ""


def fetch_nasdaq_earnings(start_d: dt.date, end_d: dt.date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    ok_days = 0
    errors: list[str] = []

    nasdaq_headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }

    consecutive_timeouts = 0
    cur = start_d
    while cur <= end_d:
        if cur.weekday() >= 5:  # 跳過週末
            cur += dt.timedelta(days=1)
            continue
        ds = cur.isoformat()
        try:
            j = _http_json(NASDAQ_URL.format(date=ds), headers=nasdaq_headers, timeout=10)
            consecutive_timeouts = 0
            rows = ((j or {}).get("data") or {}).get("rows")
            ok_days += 1
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sym = (row.get("symbol") or "").strip().upper()
                    if not sym:
                        continue
                    cap = _parse_market_cap(row.get("marketCap"))
                    in_wl = sym in US_EARNINGS_WHITELIST
                    if not in_wl and cap < 50_000_000_000:
                        continue
                    if (sym, ds) in seen:
                        continue
                    seen.add((sym, ds))

                    name = (row.get("name") or sym).strip()
                    t_raw = (row.get("time") or "").strip().lower()
                    if "pre" in t_raw:
                        sess, time_disp, time_sort = "美股盤前", "盤前", "19:30"
                    elif "after" in t_raw:
                        sess, time_disp, time_sort = "美股盤後", "盤後", "23:50"
                    else:
                        sess, time_disp, time_sort = "美股財報", "待定", "23:55"

                    eps_f = (row.get("epsForecast") or "").strip()
                    eps_ly = (row.get("lastYearEPS") or "").strip()
                    fq = (row.get("fiscalQuarterEnding") or "").strip()

                    m_parts = []
                    if eps_f and eps_f.upper() != "N/A":
                        m_parts.append(f"預估 EPS {eps_f}")
                    if eps_ly and eps_ly.upper() != "N/A":
                        m_parts.append(f"去年同期 {eps_ly}")
                    metric_text = " · ".join(m_parts) if m_parts else "財報公布"

                    cap_txt = _fmt_cap_b(cap)
                    detail_parts = [f"{name}（{sym}）於{ds} {sess}公布財報"]
                    if fq:
                        detail_parts.append(f"財季：{fq}")
                    if cap_txt:
                        detail_parts.append(f"市值約 {cap_txt}")
                    detail_parts.append("留意營收指引（Guidance）與毛利率變化對盤後與相關供應鏈的連動。")

                    is_high = in_wl or cap >= 100_000_000_000
                    events.append({
                        "id": f"nq-{sym}-{ds}",
                        "date": ds,
                        "time": time_disp,
                        "time_sort": time_sort,
                        "session_tag": sess,
                        "market": "us",
                        "flag": "🇺🇸",
                        "market_label": MARKET_META["us"]["label"],
                        "title": f"{sym} 財報（{name}）",
                        "title_en": f"{sym} Earnings - {name}",
                        "impact": "high" if is_high else "medium",
                        "category": "財報",
                        "metric_text": metric_text,
                        "forecast": eps_f,
                        "previous": eps_ly,
                        "actual": "",
                        "detail": "；".join(detail_parts),
                        "source": "Nasdaq",
                        "url": f"https://www.nasdaq.com/market-activity/stocks/{sym.lower()}/earnings",
                    })
        except Exception as exc:
            errors.append(f"{ds}: {exc}")
            if "timed out" in str(exc).lower():
                consecutive_timeouts += 1
                if consecutive_timeouts >= 2 and ok_days == 0:
                    errors.append("early-abort after 2 consecutive timeouts (fallback to yfinance)")
                    break
        cur += dt.timedelta(days=1)

    ok = ok_days > 0
    if not ok:
        print(f"::warning::Nasdaq earnings fetch failed: {'; '.join(errors)}", file=sys.stderr)
    return events, {
        "id": "nasdaq",
        "name": "Nasdaq 美股財報",
        "ok": ok,
        "count": len(events),
        "error": "; ".join(errors[:3]) if not ok else "",
    }


def _parse_roc_date(raw: str) -> dt.date | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{3})年(\d{1,2})月(\d{1,2})日$", s)
    if m:
        return dt.date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{3})[/-](\d{1,2})[/-](\d{1,2})$", s)
    if m:
        return dt.date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if m:
        return dt.date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))
    return None


def fetch_twse_exdiv(start_d: dt.date, end_d: dt.date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    try:
        rows = _http_json(TWSE_EXDIV_URL, timeout=15)
        if not isinstance(rows, list):
            raise ValueError("TWSE TWT48U_ALL returned non-list")
        seen: set[tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = (row.get("Code") or "").strip()
            name = (row.get("Name") or "").strip()
            ex_d = _parse_roc_date(row.get("Date") or "")
            if not code or not ex_d or ex_d < start_d or ex_d > end_d:
                continue
            try:
                cash_div = float(str(row.get("CashDividend") or "0").replace(",", "").strip() or 0)
            except Exception:
                cash_div = 0.0
            in_wl = code in TW_EXDIV_WATCHLIST
            if not in_wl and cash_div < 2.0:
                continue
            ds = ex_d.isoformat()
            if (code, ds) in seen:
                continue
            seen.add((code, ds))
            ex_raw = (row.get("Exdividend") or "息").strip()
            ex_type = {"息": "除息", "權": "除權", "權息": "除權息"}.get(ex_raw, ex_raw)
            metric = f"現金股利 {cash_div:.2f} 元" if cash_div > 0 else ex_type
            events.append({
                "id": f"twse-ex-{code}-{ds}",
                "date": ds,
                "time": "09:00",
                "time_sort": "09:00",
                "session_tag": "台股開盤",
                "market": "tw",
                "flag": "🇹🇼",
                "market_label": MARKET_META["tw"]["label"],
                "title": f"{code} {name} {ex_type}",
                "title_en": f"{code} {name} Ex-Dividend",
                "impact": "high" if in_wl else "medium",
                "category": "法說・除息",
                "metric_text": metric,
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": f"{code} {name} 於 {ds} 進行{ex_type}（{metric}），留意除息參考價跳空與填息力道；若為權值股亦會影響加權指數開盤點數蒸發。",
                "source": "證交所 OpenAPI",
                "url": "https://www.twse.com.tw/zh/announcement/ex-right/twt48u.html",
            })
        return events, {
            "id": "twse",
            "name": "證交所除權息預告",
            "ok": True,
            "count": len(events),
            "error": "",
        }
    except Exception as exc:
        print(f"::warning::TWSE ex-dividend fetch failed: {exc}", file=sys.stderr)
        return [], {
            "id": "twse",
            "name": "證交所除權息預告",
            "ok": False,
            "count": 0,
            "error": str(exc),
        }


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    """回傳指定年月第 n 個 weekday（Mon=0 .. Sun=6）。"""
    first_wd, _ = calendar.monthrange(year, month)
    offset = (weekday - first_wd) % 7
    day = 1 + offset + (n - 1) * 7
    return dt.date(year, month, day)


def compute_structural_events(start_d: dt.date, end_d: dt.date) -> list[dict[str, Any]]:
    """純程式計算固定週期市場事件（不靠爬蟲）。"""
    events: list[dict[str, Any]] = []
    months_to_check: set[tuple[int, int]] = set()
    cur = start_d
    while cur <= end_d:
        months_to_check.add((cur.year, cur.month))
        cur += dt.timedelta(days=1)

    for yr, mo in sorted(months_to_check):
        # 1. 台指期月結算日：每月第三個週三
        tw_settle = _nth_weekday(yr, mo, 2, 3)
        if start_d <= tw_settle <= end_d:
            ds = tw_settle.isoformat()
            events.append({
                "id": f"struct-tx-settle-{ds}",
                "date": ds,
                "time": "13:30",
                "time_sort": "13:30",
                "session_tag": "台股收盤",
                "market": "tw",
                "flag": "🇹🇼",
                "market_label": MARKET_META["tw"]["label"],
                "title": "台指期月結算日",
                "title_en": "TAIFEX Monthly Futures Settlement",
                "impact": "high",
                "category": "結算・休市",
                "metric_text": "13:00–13:30 結算價計算",
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": "每月第三個週三為台指期與月選結算日，13:00–13:30 尾盤權值股常出現結算拉抬或壓低波動，留意籌碼換倉方向。",
                "source": "固定週期推算",
                "url": "https://www.taifex.com.tw/",
            })

        # 2. 台股上月營收公布截止日：每月 10 日（遇週末順延至週一）
        rev_d = dt.date(yr, mo, 10)
        while rev_d.weekday() >= 5:
            rev_d += dt.timedelta(days=1)
        if start_d <= rev_d <= end_d:
            ds = rev_d.isoformat()
            prev_mo = 12 if mo == 1 else mo - 1
            events.append({
                "id": f"struct-tw-rev-{ds}",
                "date": ds,
                "time": "17:00",
                "time_sort": "17:00",
                "session_tag": "台股盤後",
                "market": "tw",
                "flag": "🇹🇼",
                "market_label": MARKET_META["tw"]["label"],
                "title": f"台股 {prev_mo} 月營收公布截止日",
                "title_en": "TW Monthly Revenue Deadline",
                "impact": "high",
                "category": "結算・休市",
                "metric_text": "上市櫃全數申報截止",
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": "上市櫃公司須於每月 10 日前公告上月營收，最後一日常集中發布，留意營收年增／月增創高股與不如預期股的隔日跳空。",
                "source": "固定週期推算",
                "url": "https://mops.twse.com.tw/",
            })

        # 3. 台灣國發會景氣對策信號（景氣燈號）：固定每月 27 日 16:00，遇非交易日順延至下一個台股交易日
        ndc_d = dt.date(yr, mo, 27)
        while not tw_calendar.is_trading_day(ndc_d):
            ndc_d += dt.timedelta(days=1)
        if start_d <= ndc_d <= end_d:
            ds = ndc_d.isoformat()
            prev_mo = 12 if mo == 1 else mo - 1
            events.append({
                "id": f"struct-tw-ndc-{ds}",
                "date": ds,
                "time": "16:00",
                "time_sort": "16:00",
                "session_tag": "台股盤後",
                "market": "tw",
                "flag": "🇹🇼",
                "market_label": MARKET_META["tw"]["label"],
                "title": f"台灣 {prev_mo} 月景氣燈號（國發會）",
                "title_en": f"Taiwan {prev_mo}M Monitoring Indicator (NDC)",
                "impact": "high",
                "category": "總經",
                "metric_text": "國發會景氣對策信號",
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": "國發會固定於每月 27 日 16:00（遇例假日順延）公布上月景氣對策信號與綜合判斷分數，為台股景氣循環與內資信心重要風向球。",
                "source": "固定週期推算",
                "url": "https://index.ndc.gov.tw/",
            })

        # 4. 美股四巫日：3/6/9/12 月第三個週五
        if mo in (3, 6, 9, 12):
            witch_d = _nth_weekday(yr, mo, 4, 3)
            if start_d <= witch_d <= end_d:
                ds = witch_d.isoformat()
                events.append({
                    "id": f"struct-us-witch-{ds}",
                    "date": ds,
                    "time": "22:30",
                    "time_sort": "22:30",
                    "session_tag": "美股開盤",
                    "market": "us",
                    "flag": "🇺🇸",
                    "market_label": MARKET_META["us"]["label"],
                    "title": "美股四巫日（季期權結算）",
                    "title_en": "US Quadruple Witching",
                    "impact": "high",
                    "category": "結算・休市",
                    "metric_text": "指數期貨／期權／個股期權到期",
                    "forecast": "",
                    "previous": "",
                    "actual": "",
                    "detail": "每季第三個週五為美股四大衍生品同步到期日，開盤與最後一小時成交量常暴增、Gamma 效應放大，留意短線劇烈洗盤。",
                    "source": "固定週期推算",
                    "url": "https://www.cboe.com/",
                })

    # 5. 年終封關日（台股／美股每年最後一個交易日）
    years_in_window = sorted({yr for yr, _ in months_to_check})
    for yr in years_in_window:
        tw_last = dt.date(yr, 12, 31)
        while not tw_calendar.is_trading_day(tw_last):
            tw_last -= dt.timedelta(days=1)
        if start_d <= tw_last <= end_d:
            ds = tw_last.isoformat()
            events.append({
                "id": f"struct-tw-yearend-{ds}",
                "date": ds,
                "time": "13:30",
                "time_sort": "13:30",
                "session_tag": "台股封關",
                "market": "tw",
                "flag": "🇹🇼",
                "market_label": MARKET_META["tw"]["label"],
                "title": f"台股 {yr} 年終封關日（內資作帳）",
                "title_en": f"TWSE {yr} Year-End Closing Day",
                "impact": "high",
                "category": "結算・休市",
                "metric_text": "年度最後交易日",
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": f"台股 {yr} 年度最後一個交易日，留意投信與集團年終作帳尾盤波動，以及跨年假期前的持股水位調整。",
                "source": "固定週期推算",
                "url": "https://www.twse.com.tw/",
            })

        us_last = dt.date(yr, 12, 31)
        while not us_calendar.is_trading_day(us_last):
            us_last -= dt.timedelta(days=1)
        if start_d <= us_last <= end_d:
            ds = us_last.isoformat()
            events.append({
                "id": f"struct-us-yearend-{ds}",
                "date": ds,
                "time": "22:30",
                "time_sort": "22:30",
                "session_tag": "美股封關",
                "market": "us",
                "flag": "🇺🇸",
                "market_label": MARKET_META["us"]["label"],
                "title": f"美股 {yr} 年終封關日（美債提前收盤）",
                "title_en": f"US {yr} Year-End Trading Day",
                "impact": "high",
                "category": "結算・休市",
                "metric_text": "年度最後交易日 · 債市提前收",
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": f"美股 {yr} 年度最後交易日（美債市場通常於美東 14:00／台灣隔日 03:00 提前休市），年末稅損賣壓與機構再平衡常放大尾盤波動。",
                "source": "固定週期推算",
                "url": "https://www.nyse.com/markets/hours-calendars",
            })

    # 6. 台股／美股平日國定假日休市（直接複用官方休市日曆）
    def _holiday_label(d: dt.date, mkt: str) -> str:
        md = (d.month, d.day)
        if md == (1, 1) or (d.month == 1 and d.day <= 2) or (d.month == 12 and d.day == 31):
            return "元旦假期"
        if md == (12, 25):
            return "行憲紀念日" if mkt == "tw" else "聖誕節"
        if mkt == "tw":
            if md == (2, 28):
                return "和平紀念日"
            if d.month == 4 and 3 <= d.day <= 6:
                return "清明連假"
            if md == (5, 1):
                return "勞動節"
            if md == (10, 10):
                return "國慶日"
            return "台股休市日"
        if md == (7, 4) or (d.month == 7 and 3 <= d.day <= 5):
            return "美國獨立日"
        if md == (6, 19):
            return "六月節"
        if d.month == 11 and d.weekday() == 3:
            return "感恩節"
        return "美股休市日"

    tw_hols: set[dt.date] = set()
    us_hols: set[dt.date] = set()
    for yr in years_in_window:
        tw_hols |= tw_calendar.holidays(yr)
        us_hols |= us_calendar.holidays(yr)

    cur = start_d
    while cur <= end_d:
        if cur.weekday() < 5:
            tw_off = cur in tw_hols
            us_off = cur in us_hols
            ds = cur.isoformat()
            if tw_off:
                lbl = _holiday_label(cur, "tw")
                sync_note = "（台股、美股同步休市）" if us_off else ""
                events.append({
                    "id": f"struct-tw-hol-{ds}",
                    "date": ds,
                    "time": "全天",
                    "time_sort": "00:00",
                    "session_tag": "休市",
                    "market": "tw",
                    "flag": "🇹🇼",
                    "market_label": MARKET_META["tw"]["label"],
                    "title": f"{lbl}休市{sync_note}",
                    "title_en": "TWSE Market Holiday",
                    "impact": "high",
                    "category": "結算・休市",
                    "metric_text": "台股全日休市",
                    "forecast": "",
                    "previous": "",
                    "actual": "",
                    "detail": "台灣證券交易所休市一日，無現貨與台指期日盤交易，留意連假期間國際股市與美債殖利率波動對開紅盤／開盤跳空的影響。",
                    "source": "固定週期推算",
                    "url": "https://www.twse.com.tw/zh/trading/holiday.html",
                })
            if us_off:
                lbl = _holiday_label(cur, "us")
                sync_note = "（與台股同步休市）" if tw_off else ""
                events.append({
                    "id": f"struct-us-hol-{ds}",
                    "date": ds,
                    "time": "全天",
                    "time_sort": "00:01",
                    "session_tag": "休市",
                    "market": "us",
                    "flag": "🇺🇸",
                    "market_label": MARKET_META["us"]["label"],
                    "title": f"{lbl}：美股休市{sync_note}",
                    "title_en": "US Market Holiday",
                    "impact": "high",
                    "category": "結算・休市",
                    "metric_text": "美股／美債休市",
                    "forecast": "",
                    "previous": "",
                    "actual": "",
                    "detail": "美國紐約證交所與那斯達克全日休市，外資交投清淡，亞洲盤波動常相對收斂。",
                    "source": "固定週期推算",
                    "url": "https://www.nyse.com/markets/hours-calendars",
                })
        cur += dt.timedelta(days=1)

    return events


def _extract_yf_earnings_date(cal: Any) -> tuple[dt.date | None, str]:
    if not isinstance(cal, dict):
        return None, ""
    ed = cal.get("Earnings Date")
    d_obj: dt.date | None = None
    if isinstance(ed, list) and ed:
        first = ed[0]
        if isinstance(first, dt.datetime):
            d_obj = first.date()
        elif isinstance(first, dt.date):
            d_obj = first
    elif isinstance(ed, dt.datetime):
        d_obj = ed.date()
    elif isinstance(ed, dt.date):
        d_obj = ed

    eps_avg = cal.get("Earnings Average")
    metric = f"市場預估 EPS {eps_avg:.2f}" if isinstance(eps_avg, (int, float)) else "龍頭財報公布"
    return d_obj, metric


def fetch_yfinance_leaders(
    start_d: dt.date, end_d: dt.date, include_us_fallback: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        import yfinance as yf  # type: ignore
    except Exception as exc:
        print(f"::warning::yfinance not available: {exc}", file=sys.stderr)
        return [], {
            "id": "yfinance",
            "name": "Yahoo Finance 亞歐台龍頭財報",
            "ok": False,
            "count": 0,
            "error": f"import failed: {exc}",
        }

    targets = list(GLOBAL_LEADERS)
    if include_us_fallback:
        for sym in sorted(US_EARNINGS_WHITELIST):
            targets.append((sym, sym, "us", "🇺🇸"))

    events: list[dict[str, Any]] = []
    ok_queries = 0

    def _query_one(spec: tuple[str, str, str, str]) -> tuple[bool, dict[str, Any] | None]:
        sym, disp_name, mkt_key, flag = spec
        try:
            cal = yf.Ticker(sym).calendar
            d_obj, metric = _extract_yf_earnings_date(cal)
            if d_obj is None or d_obj < start_d or d_obj > end_d:
                return True, None
            ds = d_obj.isoformat()
            return True, {
                "id": f"yf-{sym}-{ds}",
                "date": ds,
                "time": "盤後",
                "time_sort": "23:50" if mkt_key == "us" else ("16:30" if mkt_key in ("tw", "jp", "cn") else "15:00"),
                "session_tag": "美股財報" if mkt_key == "us" else "財報公布",
                "market": mkt_key,
                "flag": flag,
                "market_label": MARKET_META[mkt_key]["label"],
                "title": f"{disp_name} 財報",
                "title_en": f"{sym} Earnings",
                "impact": "high",
                "category": "財報",
                "metric_text": metric,
                "forecast": "",
                "previous": "",
                "actual": "",
                "detail": f"{disp_name} 預計於 {ds} 公布最新財報（Yahoo Finance 預估日期，實際時間以公司公告為準），留意營收成長與財測指引。",
                "source": "Yahoo Finance",
                "url": f"https://finance.yahoo.com/quote/{sym}",
            }
        except Exception:
            return False, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for ok_one, ev in pool.map(_query_one, targets):
            if ok_one:
                ok_queries += 1
            if ev:
                events.append(ev)

    ok = ok_queries > 0
    if not ok:
        print("::warning::yfinance leaders query failed for all symbols", file=sys.stderr)
    return events, {
        "id": "yfinance",
        "name": "Yahoo Finance 龍頭財報" + ("（含美股備援）" if include_us_fallback else "（亞歐台）"),
        "ok": ok,
        "count": len(events),
        "error": "" if ok else "all ticker queries failed",
    }


def _write_gh_output(changed: bool) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    try:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
    except Exception:
        pass


def _extract_highlights(events: list[dict[str, Any]], limit: int = 5) -> list[str]:
    highlights: list[str] = []
    seen_hl: set[str] = set()
    for ev in events:
        if ev.get("impact") != "high":
            continue
        t = (ev.get("title") or "").strip()
        short = re.sub(r"（[^）]*）", "", t).strip()
        if not short or short in seen_hl:
            continue
        if "休市" in short and any("休市" in x for x in seen_hl):
            continue
        seen_hl.add(short)
        highlights.append(short)
        if len(highlights) >= limit:
            break
    return highlights


def main() -> int:
    ap = argparse.ArgumentParser(description="更新今日焦點行事曆 JSON（news.json）")
    ap.add_argument("--out", required=True, help="輸出 JSON 路徑（例如 out/news.json）")
    ap.add_argument("--prev", default="", help="既有有效 JSON 路徑（全來源失敗時保留用）")
    ap.add_argument("--days", type=int, default=7, help="往後至少涵蓋天數（預設 7 天，並自動延伸至下週日）")
    args = ap.parse_args()

    now_tst = dt.datetime.now(TST)
    today_tst = now_tst.date()
    week_start_tst = today_tst - dt.timedelta(days=today_tst.weekday())  # 本週一，讓「本週總覽」完整含本週已公布與未公布事件
    week_end_tst = week_start_tst + dt.timedelta(days=6)                 # 本週日
    next_week_start_tst = week_start_tst + dt.timedelta(days=7)          # 下週一
    next_week_end_tst = week_start_tst + dt.timedelta(days=13)           # 下週日
    end_tst = max(today_tst + dt.timedelta(days=max(1, args.days)), next_week_end_tst)

    ff_events, ff_src = fetch_forexfactory(week_start_tst, end_tst)
    tv_events, tv_src = fetch_tradingview_eco(week_start_tst, end_tst, ff_events)
    nq_events, nq_src = fetch_nasdaq_earnings(today_tst, end_tst)
    tw_events, tw_src = fetch_twse_exdiv(week_start_tst, end_tst)
    yf_events, yf_src = fetch_yfinance_leaders(today_tst, end_tst, include_us_fallback=not nq_src["ok"])
    struct_events = compute_structural_events(week_start_tst, end_tst)

    fomc_odds = None
    try:
        from fomc_odds import fetch_fomc_odds  # noqa: PLC0415
        fomc_odds = fetch_fomc_odds()
    except Exception as exc:
        print(f"::warning::fomc_odds fetch failed: {exc}", file=sys.stderr)
    if fomc_odds is None and args.prev:
        try:
            prev_obj = json.loads(Path(args.prev).read_text(encoding="utf-8"))
            fomc_odds = prev_obj.get("fomc_odds")
        except Exception:
            pass

    sources = [
        ff_src,
        tv_src,
        nq_src,
        tw_src,
        yf_src,
        {"id": "fomc_odds", "name": "FOMC 利率定價機率", "ok": bool(fomc_odds), "count": len((fomc_odds or {}).get("meetings", [])), "error": "" if fomc_odds else "fetch failed"},
        {"id": "structural", "name": "固定週期事件推算", "ok": True, "count": len(struct_events), "error": ""},
    ]
    external_ok = sum(1 for s in (ff_src, tv_src, nq_src, tw_src, yf_src) if s["ok"])

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 若全部外部來源皆失敗，保留既有有效 JSON 不覆蓋空檔
    if external_ok == 0:
        print("::warning::update_calendar: all external sources failed; keeping previous valid JSON", file=sys.stderr)
        prev_p = Path(args.prev) if args.prev else None
        if prev_p and prev_p.is_file() and prev_p.stat().st_size > 10:
            shutil.copyfile(prev_p, out_path)
            _write_gh_output(False)
            return 0
        # 沒有舊檔時仍輸出合法結構（含固定週期事件）並軟性 exit 0
        print("::warning::update_calendar: no previous JSON found; writing structural-only fallback", file=sys.stderr)

    all_events = ff_events + tv_events + nq_events + tw_events + yf_events + struct_events
    all_events.sort(
        key=lambda e: (
            e.get("date", "9999-99-99"),
            e.get("time_sort", "23:59"),
            0 if e.get("impact") == "high" else 1,
            e.get("market", ""),
            e.get("title", ""),
        )
    )

    counts_by_market = {k: 0 for k in MARKET_META}
    today_count = 0
    today_high = 0
    today_iso = today_tst.isoformat()
    week_start_iso = week_start_tst.isoformat()
    week_end_iso = week_end_tst.isoformat()
    next_week_start_iso = next_week_start_tst.isoformat()
    next_week_end_iso = next_week_end_tst.isoformat()

    for ev in all_events:
        mk = ev.get("market", "us")
        if mk in counts_by_market:
            counts_by_market[mk] += 1
        if ev.get("date") == today_iso:
            today_count += 1
            if ev.get("impact") == "high":
                today_high += 1

    # 自動萃取本週與下週重大焦點短標籤（各最多 5 則，去重，規則完全一致）
    this_week_events = [ev for ev in all_events if week_start_iso <= ev.get("date", "") <= week_end_iso]
    next_week_events = [ev for ev in all_events if next_week_start_iso <= ev.get("date", "") <= next_week_end_iso]
    weekly_highlights = _extract_highlights(this_week_events)
    next_week_highlights = _extract_highlights(next_week_events)

    payload = {
        "schema": "daily-focus-v1",
        "generated_at": now_tst.isoformat(timespec="seconds"),
        "updated_tst": now_tst.strftime("%Y-%m-%d %H:%M"),
        "today": today_iso,
        "week_start": week_start_iso,
        "week_end": week_end_iso,
        "next_week_start": next_week_start_iso,
        "next_week_end": next_week_end_iso,
        "window_end": end_tst.isoformat(),
        "total": len(all_events),
        "today_count": today_count,
        "today_high": today_high,
        "counts_by_market": counts_by_market,
        "weekly_highlights": weekly_highlights,
        "next_week_highlights": next_week_highlights,
        "fomc_odds": fomc_odds,
        "sources": sources,
        "events": all_events,
    }

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_gh_output(True)

    print(
        f"[update_calendar] OK {week_start_iso}..{end_tst.isoformat()} | "
        f"total={len(all_events)} (today={today_count}, week={len(this_week_events)}, next_week={len(next_week_events)}, high={today_high}) | "
        f"by_market={counts_by_market}"
    )
    for s in sources:
        status = "OK" if s["ok"] else f"FAIL ({s['error']})"
        print(f"  - {s['id']:12s}: {s['count']:3d} | {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
