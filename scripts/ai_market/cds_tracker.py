#!/usr/bin/env python3
"""模組一：美股 AI 公司 5 年期 CDS 追蹤（平日台北 10:00 更新）。
- 追蹤 12 家：CoreWeave、Oracle、SpaceX、Intel、AMD、NVIDIA、Broadcom、Meta、Alphabet、Amazon、Microsoft、Super Micro。
- Page 1（對數 Y 軸）：Investing.com 6 檔穩定標的（ORCL5YUSAX、SPEE5YUSAX、AMD5YUSAX、INTC5YUSAX、AMZN5YUSAX、MSFT5YUSAX）；
  嚴禁使用凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX，並濾除單日異常髒資料尖刺。
- Page 2（對數 X 軸）：僅採主流權威財經媒體／機構來源白名單之公開報導，查無確切數字或 Super Micro 一律標註「查無」。
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import os
import random
import re
import statistics
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "cds_history.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "cds_report.pdf")

INVESTING_STABLE = [
    {"company": "Oracle",    "ticker": "ORCL", "symbol": "ORCL5YUSAX", "pair_id": 1253236, "slug": "oracle-corporation-cds-5-year-usd", "url": "https://www.investing.com/rates-bonds/oracle-corporation-cds-5-year-usd", "dtcc_keywords": ("ORACLE CORPORATION",)},
    {"company": "SpaceX",    "ticker": "SPCX", "symbol": "SPEE5YUSAX", "pair_id": 1253237, "slug": "spcx-cds-5-year-usd",               "url": "https://www.investing.com/rates-bonds/spcx-cds-5-year-usd",               "dtcc_keywords": ("SPACE EXPLORATION", "SPACEX")},
    {"company": "AMD",       "ticker": "AMD",  "symbol": "AMD5YUSAX",  "pair_id": 1253243, "slug": "amd-cds-5-year-usd",                "url": "https://www.investing.com/rates-bonds/amd-cds-5-year-usd",                "dtcc_keywords": ("ADVANCED MICRO DEVICES",)},
    {"company": "Intel",     "ticker": "INTC", "symbol": "INTC5YUSAX", "pair_id": 1253316, "slug": "intel-corp-cds-5-year-usd",         "url": "https://www.investing.com/rates-bonds/intel-corp-cds-5-year-usd",         "dtcc_keywords": ("INTEL CORPORATION",)},
    {"company": "Amazon",    "ticker": "AMZN", "symbol": "AMZN5YUSAX", "pair_id": 1253239, "slug": "amazon.com-inc-cds-5-year-usd",     "url": "https://www.investing.com/rates-bonds/amazon.com-inc-cds-5-year-usd",     "dtcc_keywords": ("AMAZON.COM",)},
    {"company": "Microsoft", "ticker": "MSFT", "symbol": "MSFT5YUSAX", "pair_id": 1253308, "slug": "microsoft-corp-cds-5-year-usd",     "url": "https://www.investing.com/rates-bonds/microsoft-corp-cds-5-year-usd",     "dtcc_keywords": ("MICROSOFT CORPORATION",)},
]

# Investing.com 多組瀏覽器 TLS 指紋與區域網域輪替（降低單一指紋／節點吃 403 機率）
INVESTING_PROFILES = [
    ("safari17_0", "uk",  "en-GB,en;q=0.9"),
    ("chrome",     "www", "en-US,en;q=0.9"),
    ("safari",     "in",  "en-IN,en;q=0.9"),
    ("chrome124",  "ca",  "en-CA,en;q=0.9"),
    ("edge101",    "au",  "en-AU,en;q=0.9"),
]
DTCC_SEC_URL = "https://pddata.dtcc.com/ppd/api/report/cumulative/sec/SEC_CUMULATIVE_CREDITS_{date_us}.zip"
DTCC_DASHBOARD_URL = "https://pddata.dtcc.com/ppd/secdashboard"
_PREFERRED_LAYER: str | None = None  # 記住同輪次中成功打通的 Investing 層級，避免後面 5 檔重複撞牆

ALL_12 = [
    ("CoreWeave", "CRWV"),
    ("Oracle", "ORCL"),
    ("SpaceX", "SPCX"),
    ("Intel", "INTC"),
    ("AMD", "AMD"),
    ("NVIDIA", "NVDA"),
    ("Broadcom", "AVGO"),
    ("Meta", "META"),
    ("Alphabet", "GOOGL"),
    ("Amazon", "AMZN"),
    ("Microsoft", "MSFT"),
    ("Super Micro", "SMCI"),
]

# 僅採信主流財經與信用機構來源，剔除農場站與冷門站點
TRUSTED_NEWS_SOURCES = (
    "reuters", "bloomberg", "cnbc", "financial times", "ft.com", "wall street journal",
    "wsj", "s&p global", "spglobal", "ice", "markit", "marketwatch", "barron",
    "yahoo finance", "investing.com", "seeking alpha", "business insider", "forbes",
    "fortune", "the information", "techcrunch", "nikkei", "dow jones", "fitch",
    "moody", "associated press", "ap news", "afp", "morningstar", "thestreet",
)

NEWS_TARGETS = [
    ("CoreWeave",   '"CoreWeave" CDS (bps OR "basis points")', 100, 3500),
    ("Oracle",      '"Oracle" "CDS" (bps OR "basis points")',   40, 1200),
    ("Broadcom",    '"Broadcom" "CDS" (bps OR "basis points")', 20,  600),
    ("NVIDIA",      '"Nvidia" "CDS" (bps OR "basis points")',   15,  500),
    ("Meta",        '"Meta" "CDS" (bps OR "basis points")',     15,  500),
    ("Alphabet",    '("Alphabet" OR "Google") "CDS" (bps OR "basis points")', 15, 500),
    ("Super Micro", '"Super Micro" "CDS" (bps OR "basis points")', 50, 3000),
]


def is_trusted_source(src: str) -> bool:
    low = (src or "").strip().lower()
    if not low:
        return False
    return any(k in low for k in TRUSTED_NEWS_SOURCES)


def clean_series_spikes(series: dict[str, float]) -> tuple[dict[str, float], int]:
    """濾除單日髒資料尖刺（與前後鄰近交易日皆落差超過 45% 且前後兩日彼此接近的孤立點）。"""
    dates = sorted(series.keys())
    if len(dates) < 3:
        return dict(series), 0
    cleaned = dict(series)
    removed = 0
    for i in range(1, len(dates) - 1):
        d_prev, d_cur, d_next = dates[i - 1], dates[i], dates[i + 1]
        vp, vc, vn = series[d_prev], series[d_cur], series[d_next]
        if vp <= 0 or vn <= 0:
            continue
        neighbors_close = abs(vp - vn) / max(vp, vn) < 0.25
        cur_vs_prev = abs(vc - vp) / vp
        cur_vs_next = abs(vc - vn) / vn
        if neighbors_close and cur_vs_prev > 0.45 and cur_vs_next > 0.45:
            cleaned.pop(d_cur, None)
            removed += 1
    return cleaned, removed


def _investing_headers(domain: str, slug: str, accept_lang: str, is_json: bool = True) -> dict[str, str]:
    base = {
        "Accept-Language": accept_lang,
        "Referer": f"https://{domain}.investing.com/rates-bonds/{slug}-historical-data",
        "Origin": f"https://{domain}.investing.com",
    }
    if is_json:
        base["domain-id"] = domain
        base["Accept"] = "application/json, text/plain, */*"
    else:
        base["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    return base


def _fetch_investing_historical_api(pair_id: int, slug: str, days: int, profile: tuple[str, str, str]) -> dict[str, float]:
    from curl_cffi import requests as creq

    imp, domain, lang = profile
    end_d = C.today_taipei() + dt.timedelta(days=1)
    start_d = end_d - dt.timedelta(days=days)
    url = (
        f"https://api.investing.com/api/financialdata/historical/{pair_id}"
        f"?start-date={start_d:%Y-%m-%d}&end-date={end_d:%Y-%m-%d}&time-frame=Daily&add-missing-rows=false"
    )
    r = creq.get(url, headers=_investing_headers(domain, slug, lang, is_json=True), impersonate=imp, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"hist-api HTTP {r.status_code} ({imp}/{domain})")
    j = r.json()
    out: dict[str, float] = {}
    for row in j.get("data") or []:
        ts = str(row.get("rowDateTimestamp") or "")[:10]
        raw_v = row.get("last_closeRaw") or row.get("last_close")
        if not ts or raw_v is None:
            continue
        try:
            v = float(str(raw_v).replace(",", ""))
            if v > 0:
                out[ts] = round(v, 3)
        except Exception:
            continue
    if not out:
        raise RuntimeError(f"hist-api empty data ({imp}/{domain})")
    return dict(sorted(out.items()))


def _fetch_investing_chart_api(pair_id: int, slug: str, profile: tuple[str, str, str]) -> dict[str, float]:
    """備用層 2：Investing.com chart API（不同路由，與歷史 API 小數點後三位完全同口徑）。"""
    from curl_cffi import requests as creq

    imp, domain, lang = profile
    url = f"https://api.investing.com/api/financialdata/{pair_id}/historical/chart/?period=P6M&interval=P1D&pointscount=160"
    r = creq.get(url, headers=_investing_headers(domain, slug, lang, is_json=True), impersonate=imp, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"chart-api HTTP {r.status_code} ({imp}/{domain})")
    j = r.json()
    out: dict[str, float] = {}
    for pt in j.get("data") or []:
        if not isinstance(pt, (list, tuple)) or len(pt) < 5:
            continue
        try:
            ts = dt.datetime.fromtimestamp(float(pt[0]) / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%d")
            v = float(pt[4])
            if v > 0:
                out[ts] = round(v, 3)
        except Exception:
            continue
    if not out:
        raise RuntimeError(f"chart-api empty data ({imp}/{domain})")
    return dict(sorted(out.items()))


def _fetch_investing_ssr_html(slug: str, profile: tuple[str, str, str]) -> dict[str, float]:
    """備用層 3：直接抓取 Investing.com 歷史表格 SSR HTML（不經 api.investing.com）。"""
    from curl_cffi import requests as creq

    imp, domain, lang = profile
    # 僅使用英文日期格式之區域網域，確保 "%b %d, %Y" 解析一致
    html_domain = domain if domain in ("www", "uk", "ca", "au", "in") else "www"
    url = f"https://{html_domain}.investing.com/rates-bonds/{slug}-historical-data"
    r = creq.get(url, headers=_investing_headers(html_domain, slug, lang, is_json=False), impersonate=imp, timeout=22)
    if r.status_code != 200:
        raise RuntimeError(f"ssr-html HTTP {r.status_code} ({imp}/{html_domain})")
    soup = BeautifulSoup(r.text, "html.parser")
    out: dict[str, float] = {}
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) >= 2 and re.match(r"^[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}$", cells[0]):
            try:
                ds = dt.datetime.strptime(cells[0], "%b %d, %Y").strftime("%Y-%m-%d")
                v = round(float(cells[1].replace(",", "")), 3)
                if v > 0:
                    out[ds] = v
            except Exception:
                continue
    if not out:
        raise RuntimeError(f"ssr-html no table rows ({imp}/{html_domain})")
    return dict(sorted(out.items()))


def fetch_investing_series(pair_id: int, slug: str, days: int = 190) -> tuple[dict[str, float], str]:
    """依序透過 3 層 Investing.com 路徑 + 多組 TLS 指紋／區域網域輪替抓取 5Y CDS 日線。"""
    global _PREFERRED_LAYER
    errors: list[str] = []

    def _run_hist():
        for idx, prof in enumerate(INVESTING_PROFILES[:3]):
            try:
                return _fetch_investing_historical_api(pair_id, slug, days, prof), f"hist-api({prof[0]}/{prof[1]})"
            except Exception as e:
                errors.append(str(e))
                time.sleep(0.8 * (idx + 1) + random.uniform(0.1, 0.4))
        return None

    def _run_chart():
        for idx, prof in enumerate(INVESTING_PROFILES[1:4]):
            try:
                return _fetch_investing_chart_api(pair_id, slug, prof), f"chart-api({prof[0]}/{prof[1]})"
            except Exception as e:
                errors.append(str(e))
                time.sleep(0.7 * (idx + 1) + random.uniform(0.1, 0.3))
        return None

    def _run_ssr():
        for idx, prof in enumerate((INVESTING_PROFILES[0], INVESTING_PROFILES[1], INVESTING_PROFILES[2])):
            try:
                return _fetch_investing_ssr_html(slug, prof), f"ssr-html({prof[0]}/{prof[1]})"
            except Exception as e:
                errors.append(str(e))
                time.sleep(0.8 * (idx + 1))
        return None

    layers = [("hist", _run_hist), ("chart", _run_chart), ("ssr", _run_ssr)]
    if _PREFERRED_LAYER:
        layers.sort(key=lambda x: 0 if x[0] == _PREFERRED_LAYER else 1)

    for layer_name, fn in layers:
        res = fn()
        if res is not None:
            _PREFERRED_LAYER = layer_name
            return res

    raise RuntimeError("Investing.com 3 層路徑皆失敗: " + " ; ".join(errors[-4:]))


def fetch_dtcc_sec_5y_cds(lookback_calendar_days: int = 10) -> dict[str, dict[str, float]]:
    """備用層 4（獨立美國官方來源）：DTCC SEC 公開信用衍生品每日累積申報檔（pddata.dtcc.com）。
    僅擷取明確申報 5Y 標準單一公司 CDS 利差（Spread notation == 3）之真實成交（NEWT/TRAD），
    同日多筆取中位數；無直接利差欄位者絕不臆測換算。
    """
    from curl_cffi import requests as creq

    today = C.today_taipei()
    # raw_hits[comp][date_str] = {"single": [bps...], "pkg": [bps...]}
    raw_hits: dict[str, dict[str, dict[str, list[float]]]] = {m["company"]: {} for m in INVESTING_STABLE}
    downloaded = 0

    for offset in range(0, lookback_calendar_days):
        d = today - dt.timedelta(days=offset)
        if d.weekday() >= 5:
            continue
        url = DTCC_SEC_URL.format(date_us=d.strftime("%Y_%m_%d"))
        try:
            r = creq.get(url, impersonate="chrome", timeout=20)
        except Exception:
            continue
        if r.status_code != 200 or len(r.content) < 500:
            continue
        downloaded += 1
        try:
            zf = zipfile.ZipFile(io.BytesIO(r.content))
            txt = zf.read(zf.namelist()[0]).decode("utf-8", "replace")
        except Exception:
            continue

        d_iso = d.isoformat()
        for row in csv.DictReader(io.StringIO(txt)):
            if row.get("Action type") != "NEWT" or row.get("Event type") != "TRAD":
                continue
            if "CDS Corp SN" not in (row.get("UPI FISN") or ""):
                continue
            if (row.get("Spread notation-Leg 1") or "").strip() != "3":
                continue
            spread_raw = (row.get("Spread-Leg 1") or "").strip()
            if not spread_raw:
                continue
            try:
                bps = round(float(spread_raw) * 10000.0, 2)
            except Exception:
                continue
            if not (10.0 <= bps <= 5000.0):
                continue

            exp_s = (row.get("Expiration Date") or "").strip()
            try:
                yrs = (dt.date.fromisoformat(exp_s) - d).days / 365.25
            except Exception:
                continue
            if not (4.3 <= yrs <= 5.5):
                continue

            name_blob = ((row.get("Underlying Asset Name") or "") + " " + (row.get("UPI Underlier Name") or "")).upper()
            is_pkg = (row.get("Package indicator") or "").strip().upper() == "TRUE"
            for meta in INVESTING_STABLE:
                if any(kw in name_blob for kw in meta["dtcc_keywords"]):
                    bucket = raw_hits[meta["company"]].setdefault(d_iso, {"single": [], "pkg": []})
                    bucket["pkg" if is_pkg else "single"].append(bps)
                    break

    out: dict[str, dict[str, float]] = {}
    for comp, by_day in raw_hits.items():
        ser: dict[str, float] = {}
        for d_iso, b in sorted(by_day.items()):
            vals = b["single"] or b["pkg"]
            if vals:
                ser[d_iso] = round(float(statistics.median(vals)), 3)
        if ser:
            out[comp] = ser
    print(f"  [DTCC SEC SDR] scanned {downloaded} daily reports, matched {len(out)}/6 issuers", flush=True)
    return out


def parse_bps_from_text(text: str, lo: float, hi: float) -> float | None:
    """從新聞標題嚴格擷取明確標註 bps / basis points 的數值；無確切數字回傳 None。"""
    t = text.replace(",", "")
    patterns = [
        r"(?:to|at|near|around|above|below|hit|reached|widened to|rose to|jumped to|surged to|traded at)?\s*(\d{2,4}(?:\.\d+)?)\s*(?:bps|basis points|bp)\b",
        r"\b(\d{2,4}(?:\.\d+)?)\s*(?:bps|basis points)\b",
    ]
    for pat in patterns:
        for m in re.finditer(pat, t, re.I):
            val = float(m.group(1))
            if lo <= val <= hi:
                return round(val, 1)
    return None


def strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def fetch_news_cds(company: str, query: str, lo: float, hi: float) -> dict:
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(query) + "&hl=en-US&gl=US&ceid=US:en"
    try:
        xml_txt = C.http_get(url, timeout=20, retries=2)
        root = ET.fromstring(xml_txt)
    except Exception as e:
        return {"company": company, "value_bps": None, "date": None, "title": None, "source": None, "url": None, "error": str(e)}

    items = []
    for it in root.findall(".//item")[:35]:
        title = (it.findtext("title") or "").strip()
        desc = strip_html(it.findtext("description") or "")
        link = (it.findtext("link") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        src = (it.findtext("source") or "").strip()
        if not is_trusted_source(src):
            continue
        try:
            pdt = parsedate_to_datetime(pub)
            d_str = pdt.strftime("%Y-%m-%d")
        except Exception:
            d_str = ""
        items.append((d_str, title, desc, src, link))

    items.sort(key=lambda x: x[0], reverse=True)
    for d_str, title, desc, src, link in items:
        combined = f"{title} {desc}"
        low_c = combined.lower()
        if company.lower().split()[0] not in low_c and not (company == "Alphabet" and "google" in low_c):
            continue
        val = parse_bps_from_text(combined, lo, hi)
        if val is not None:
            return {
                "company": company,
                "value_bps": val,
                "date": d_str or None,
                "title": title,
                "source": src,
                "url": link,
                "note": "主流財經媒體揭露值（僅觀察方向，不與 Investing.com 跨口徑硬比）",
            }
    for d_str, title, desc, src, link in items:
        if company.lower().split()[0] in title.lower() and "cds" in title.lower():
            return {
                "company": company,
                "value_bps": None,
                "date": d_str or None,
                "title": title,
                "source": src,
                "url": link,
                "note": "主流媒體僅定性提及，查無確切 bps 報價",
            }
    return {"company": company, "value_bps": None, "date": None, "title": None, "source": None, "url": None, "note": "查無權威公開報價"}


def pct_change_back(series: dict[str, float], days_back: int) -> float | None:
    if not series:
        return None
    dates = sorted(series.keys())
    last_d = dt.date.fromisoformat(dates[-1])
    last_v = series[dates[-1]]
    target = last_d - dt.timedelta(days=days_back)
    candidates = [d for d in dates if dt.date.fromisoformat(d) <= target]
    if not candidates:
        return None
    ref_v = series[candidates[-1]]
    if ref_v <= 0:
        return None
    return round((last_v / ref_v - 1.0) * 100.0, 2)


def generate_pdf(investing_data: dict, news_data: dict) -> None:
    C.setup_pdf_style()
    with PdfPages(PDF_PATH) as pdf:
        # ---------------- Page 1: Investing.com 6 檔穩定 5Y CDS（對數 Y 軸） ----------------
        fig, ax = C.new_figure()
        fig.subplots_adjust(left=0.075, right=0.80, top=0.86, bottom=0.11)

        latest_dates = []
        label_items = []
        total_spikes = 0
        all_ds = []
        for idx, meta in enumerate(INVESTING_STABLE):
            comp = meta["company"]
            raw_ser = investing_data.get(comp, {}).get("series") or {}
            ser, spikes = clean_series_spikes(raw_ser)
            total_spikes += spikes
            if not ser:
                continue
            keys = sorted(ser.keys())
            ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in keys]
            vs = [ser[d] for d in keys]
            all_ds.extend(ds)
            latest_dates.append(keys[-1])
            color = C.PALETTE[idx % len(C.PALETTE)]
            ax.plot(ds, vs, label=f"{comp} ({meta['symbol']})", color=color, linewidth=2.2)
            ax.scatter([ds[-1]], [vs[-1]], color=color, s=42, zorder=5)
            label_items.append({
                "x": ds[-1],
                "y": vs[-1],
                "text": f"  {comp} {vs[-1]:.1f} bps ({keys[-1][5:]})",
                "color": color,
            })

        ax.set_yscale("log")
        C.format_log_axis(ax, axis="y", ticks=[30, 40, 50, 60, 80, 100, 150, 200, 300, 400, 500, 600])
        if all_ds:
            C.clamp_short_date_xlim(ax, all_ds, right_pad_ratio=0.03)
        C.place_right_labels(ax, label_items, min_gap_frac=0.055, log_scale=True, fontsize=9.8)

        ax.set_ylabel("5 年期 CDS 利差（bps，對數刻度）")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
        ax.grid(True, which="major", alpha=0.5)
        ax.grid(True, which="minor", alpha=0.2)
        ax.legend(loc="upper left", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", ncol=2)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

        asof = max(latest_dates) if latest_dates else "查無"
        spike_note = f"（已自動濾除 {total_spikes} 筆單日異常髒資料尖刺）" if total_spikes else ""
        C.add_page_header_footer(
            fig,
            "美股 AI 公司 5 年期 CDS 追蹤 — Page 1：Investing.com 6 檔穩定標的",
            f"資料截至 {asof} ｜ 對數 Y 軸整數刻度 ｜ 已排除凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX{spike_note}",
            "資料來源：Investing.com 歷史日線 API（ORCL / SPEE / AMD / INTC / AMZN / MSFT 5Y USD CDS）",
        )
        C.save_chart(pdf, fig, "cds_p1.png")
        plt.close(fig)

        # ---------------- Page 2: 跨來源公開新聞／機構揭露報價（對數 X 軸） ----------------
        fig2, ax2 = C.new_figure()
        fig2.subplots_adjust(left=0.14, right=0.88, top=0.84, bottom=0.14)

        p2_names = ["CoreWeave", "Oracle", "Broadcom", "NVIDIA", "Meta", "Alphabet", "Super Micro"]
        y_pos = list(range(len(p2_names)))
        vals = []
        labels = []
        colors = []
        for comp in p2_names:
            nd = news_data.get(comp) or {}
            v = nd.get("value_bps")
            src = nd.get("source") or ""
            if v is not None and is_trusted_source(src):
                vals.append(v)
                d_lbl = nd.get("date") or ""
                src_lbl = src[:18]
                labels.append(f"{v:.1f} bps（{d_lbl}・{src_lbl}）")
                colors.append("#c62828" if v >= 300 else "#1f5f54")
            else:
                vals.append(None)
                labels.append("查無主流權威來源確切 bps 報價")
                colors.append("#CBD5E1")

        valid_vals = [v for v in vals if v is not None]
        if valid_vals:
            ax2.set_xscale("log")
            xmin = max(10, min(valid_vals) * 0.55)
            xmax = max(valid_vals) * 2.8
            ax2.set_xlim(xmin, xmax)
            C.format_log_axis(ax2, axis="x", ticks=[10, 20, 30, 50, 100, 200, 300, 500, 1000, 2000, 3000])
            for i, (comp, v, lbl, col) in enumerate(zip(p2_names, vals, labels, colors)):
                if v is not None:
                    ax2.barh(i, v, color=col, height=0.55, alpha=0.88)
                    ax2.text(v * 1.06, i, lbl, va="center", ha="left", fontsize=10.3, fontweight="bold", color="#0F172A")
                else:
                    ax2.text(xmin * 1.12, i, f"【{lbl}】", va="center", ha="left", fontsize=10.0, color="#64748B")
        else:
            ax2.set_xlim(0, 10)
            ax2.set_xticks([])
            for i, (comp, lbl) in enumerate(zip(p2_names, labels)):
                ax2.text(0.3, i, f"【{lbl}】", va="center", ha="left", fontsize=10.5, color="#64748B")

        ax2.set_yticks(y_pos)
        ax2.set_yticklabels(p2_names, fontsize=11.5, fontweight="bold")
        ax2.set_ylim(len(p2_names) - 0.35, -0.65)  # 避免最底列文字貼到底部軸線
        ax2.set_xlabel("主流財經媒體／機構揭露之 5Y CDS 報價（bps，對數刻度；僅觀察方向不跨口徑硬比）")
        ax2.grid(True, axis="x", which="major", alpha=0.45)
        ax2.spines["top"].set_visible(False)
        ax2.spines["right"].set_visible(False)

        C.add_page_header_footer(
            fig2,
            "美股 AI 公司 5 年期 CDS 追蹤 — Page 2：主流媒體／機構跨來源補齊對照",
            "僅限 Reuters / Bloomberg / CNBC / FT / WSJ / S&P / ICE 等主流來源明確 bps 數字；查無者誠實標註「查無」",
            "資料來源：Google News RSS 主流財經媒體白名單（與 Investing.com 不同口徑，僅供方向觀察）",
        )
        C.save_chart(pdf, fig2, "cds_p2.png")
        plt.close(fig2)


def main() -> int:
    store = C.load_json(DATA_PATH, default={"investing": {}, "news": {}})
    old_fp = C.data_fingerprint(store)
    inv_store = store.setdefault("investing", {})
    news_store = store.setdefault("news", {})

    # 清除舊快取中非主流白名單站點的歷史紀錄
    for comp in list(news_store.keys()):
        if not is_trusted_source((news_store.get(comp) or {}).get("source") or ""):
            news_store.pop(comp, None)

    print("=== [CDS] Fetching 6 stable 5Y CDS (Investing.com 3-layer + DTCC SEC SDR fallback) ===", flush=True)
    failed_metas: list[dict] = []
    for idx, meta in enumerate(INVESTING_STABLE):
        comp = meta["company"]
        prev_entry = inv_store.get(comp) or {}
        old_ser = prev_entry.get("series") or {}
        if idx > 0:
            time.sleep(random.uniform(0.4, 0.9))
        try:
            new_ser, via = fetch_investing_series(meta["pair_id"], meta["slug"])
            old_last = max(old_ser.keys()) if old_ser else ""
            new_last = max(new_ser.keys()) if new_ser else ""
            merged = {**old_ser, **new_ser}
            keep_prev_src = bool(old_last and new_last < old_last and prev_entry.get("latest_source"))
            inv_store[comp] = {
                "ticker": meta["ticker"],
                "symbol": meta["symbol"],
                "pair_id": meta["pair_id"],
                "url": meta["url"],
                "series": dict(sorted(merged.items())),
                "latest_source": prev_entry["latest_source"] if keep_prev_src else f"Investing.com ({meta['symbol']})",
                "latest_url": prev_entry.get("latest_url", meta["url"]) if keep_prev_src else meta["url"],
            }
            last_d = sorted(merged.keys())[-1] if merged else None
            last_v = merged[last_d] if last_d else None
            print(f"  {comp:<10} ({meta['symbol']}): {len(merged)} pts, latest={last_v} bps ({last_d}) via {via}", flush=True)
        except Exception as e:
            print(f"  [warn] {comp}: {e}", flush=True)
            failed_metas.append(meta)

    if failed_metas:
        print(f"=== [CDS] Cooling down 12s before retry pass for {len(failed_metas)} blocked issuer(s) ===", flush=True)
        time.sleep(12)
        still_failed: list[dict] = []
        for idx, meta in enumerate(failed_metas):
            comp = meta["company"]
            prev_entry = inv_store.get(comp) or {}
            old_ser = prev_entry.get("series") or {}
            if idx > 0:
                time.sleep(random.uniform(1.0, 2.0))
            try:
                new_ser, via = fetch_investing_series(meta["pair_id"], meta["slug"])
                old_last = max(old_ser.keys()) if old_ser else ""
                new_last = max(new_ser.keys()) if new_ser else ""
                merged = {**old_ser, **new_ser}
                keep_prev_src = bool(old_last and new_last < old_last and prev_entry.get("latest_source"))
                inv_store[comp] = {
                    "ticker": meta["ticker"],
                    "symbol": meta["symbol"],
                    "pair_id": meta["pair_id"],
                    "url": meta["url"],
                    "series": dict(sorted(merged.items())),
                    "latest_source": prev_entry["latest_source"] if keep_prev_src else f"Investing.com ({meta['symbol']})",
                    "latest_url": prev_entry.get("latest_url", meta["url"]) if keep_prev_src else meta["url"],
                }
                last_d = sorted(merged.keys())[-1] if merged else None
                last_v = merged[last_d] if last_d else None
                print(f"  {comp:<10} [retry OK] ({meta['symbol']}): {len(merged)} pts, latest={last_v} bps ({last_d}) via {via}", flush=True)
            except Exception as e:
                print(f"  [warn] {comp} (retry): {e}", flush=True)
                still_failed.append(meta)
        failed_metas = still_failed

    if failed_metas:
        print(f"=== [CDS] {len(failed_metas)} issuer(s) still blocked on Investing.com; querying DTCC SEC SDR fallback ===", flush=True)
        try:
            dtcc_map = fetch_dtcc_sec_5y_cds(lookback_calendar_days=10)
        except Exception as e:
            print(f"  [warn] DTCC SEC SDR fallback error: {e}", flush=True)
            dtcc_map = {}

        for meta in failed_metas:
            comp = meta["company"]
            prev_entry = inv_store.get(comp) or {}
            old_ser = prev_entry.get("series") or {}
            old_last = max(old_ser.keys()) if old_ser else ""
            dtcc_ser = dtcc_map.get(comp) or {}
            # 僅補入嚴格新於既有最新日期的成交點（避免覆蓋 Investing.com 歷史日線或造成日期倒退）
            newer_pts = {d: v for d, v in dtcc_ser.items() if d > old_last}
            if newer_pts:
                merged = {**old_ser, **newer_pts}
                last_d = max(merged.keys())
                inv_store[comp] = {
                    "ticker": meta["ticker"],
                    "symbol": meta["symbol"],
                    "pair_id": meta["pair_id"],
                    "url": meta["url"],
                    "series": dict(sorted(merged.items())),
                    "latest_source": "DTCC SEC SDR 備援 (5Y實盤)",
                    "latest_url": DTCC_DASHBOARD_URL,
                }
                print(f"  {comp:<10} [DTCC fallback]: +{len(newer_pts)} pt(s), latest={merged[last_d]} bps ({last_d})", flush=True)
            else:
                dtcc_latest = max(dtcc_ser.keys()) if dtcc_ser else "無"
                print(f"  {comp:<10} [DTCC fallback]: no newer date (stored={old_last or '無'}, dtcc={dtcc_latest}); keeping stored series", flush=True)

    print("=== [CDS] Checking trusted public news RSS for cross-source quotes ===", flush=True)
    for comp, query, lo, hi in NEWS_TARGETS:
        res = fetch_news_cds(comp, query, lo, hi)
        prev = news_store.get(comp) or {}
        prev_valid = prev.get("value_bps") is not None and is_trusted_source(prev.get("source") or "")
        if res.get("value_bps") is not None:
            if not prev_valid or (res.get("date") or "") >= (prev.get("date") or ""):
                news_store[comp] = res
        elif not prev_valid:
            news_store[comp] = res
        print(f"  {comp:<12}: bps={news_store[comp].get('value_bps')} src={news_store[comp].get('source')} date={news_store[comp].get('date')}", flush=True)

    assets = (PDF_PATH, os.path.join(C.REPORT_DIR, "cds_p1.png"), os.path.join(C.REPORT_DIR, "cds_p2.png"))
    if C.data_fingerprint(store) == old_fp and all(os.path.exists(p) for p in assets):
        print("[SKIP] CDS: no data change, keeping existing JSON/PDF/PNG", flush=True)
        return 0

    store["updated_at"] = C.now_taipei_iso()
    C.save_json(DATA_PATH, store)
    generate_pdf(inv_store, news_store)
    print(f"[OK] Saved {PDF_PATH}", flush=True)

    inv_by_comp = {m["company"]: m for m in INVESTING_STABLE}
    table_rows = []
    latest_dates = []
    for comp, ticker in ALL_12:
        if comp in inv_by_comp and (inv_store.get(comp) or {}).get("series"):
            ser, _ = clean_series_spikes(inv_store[comp]["series"])
            last_d = sorted(ser.keys())[-1]
            last_v = ser[last_d]
            latest_dates.append(last_d)
            entry = inv_store[comp]
            src_label = entry.get("latest_source") or f"Investing.com ({inv_by_comp[comp]['symbol']})"
            src_url = entry.get("latest_url") or inv_by_comp[comp]["url"]
            table_rows.append({
                "company": comp,
                "ticker": ticker,
                "latest_bps": round(last_v, 1),
                "date": last_d,
                "chg_1w_pct": pct_change_back(ser, 7),
                "chg_1m_pct": pct_change_back(ser, 30),
                "chg_3m_pct": pct_change_back(ser, 90),
                "source": src_label,
                "url": src_url,
            })
        else:
            nd = news_store.get(comp) or {}
            trusted = is_trusted_source(nd.get("source") or "")
            val_bps = nd.get("value_bps") if trusted else None
            table_rows.append({
                "company": comp,
                "ticker": ticker,
                "latest_bps": val_bps,
                "date": (nd.get("date") or "查無") if (trusted and val_bps is not None) else "查無",
                "chg_1w_pct": None,
                "chg_1m_pct": None,
                "chg_3m_pct": None,
                "source": (nd.get("source") or "查無") if (trusted and val_bps is not None) else "查無",
                "url": (nd.get("url") or "") if (trusted and val_bps is not None) else "",
                "note": nd.get("note") or "查無",
            })

    valid_inv = [r for r in table_rows if r["latest_bps"] is not None and r["company"] in inv_by_comp]
    valid_inv_sorted = sorted(valid_inv, key=lambda r: r["latest_bps"], reverse=True)
    top_str = "、".join(f"{r['company']} {r['latest_bps']:.1f} bps" for r in valid_inv_sorted[:2])
    low_str = f"{valid_inv_sorted[-1]['company']} {valid_inv_sorted[-1]['latest_bps']:.1f} bps" if valid_inv_sorted else "查無"
    cw_nd = news_store.get("CoreWeave") or {}
    cw_val = cw_nd.get("value_bps") if is_trusted_source(cw_nd.get("source") or "") else None
    cw_str = f"主流媒體揭露 CoreWeave 5Y CDS 約 {cw_val:.0f} bps（與 Investing.com 不同口徑，僅觀察方向）" if cw_val else "其餘 6 家無免費穩定日線 API，僅採信主流財經媒體白名單揭露數字（查無確切數字者標註「查無」）"

    C.update_summary("cds", {
        "title": "美股 AI 公司 5 年期 CDS",
        "asof": max(latest_dates) if latest_dates else C.today_taipei().isoformat(),
        "updated_at": store["updated_at"],
        "pdf": "reports/ai_market/cds_report.pdf",
        "charts": [
            {"src": "reports/ai_market/cds_p1.png", "label": "6 檔 CDS 走勢"},
            {"src": "reports/ai_market/cds_p2.png", "label": "跨來源媒體對照"},
        ],
        "highlights": [
            f"Investing.com 6 檔穩定標的最新高點為 {top_str}，最低為 {low_str}，反映市場對高資本支出與資產負債表槓桿的定價分化。",
            cw_str,
            "已嚴格排除凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX，Super Micro 等無公開 CDS 報價者一律標註「查無」。",
        ],
        "caveat": "口徑與延遲限制：Investing.com 日線通常落後美股收盤 1–2 個交易日；Page 2 跨來源媒體報價不可與 Investing.com 直接硬比。",
        "columns": ["公司", "最新 CDS (bps)", "報價日", "1W", "1M", "3M", "來源"],
        "rows": table_rows,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
