#!/usr/bin/env python3
"""模組一：美股 AI 公司 5 年期 CDS 追蹤（平日台北 10:00 更新）。
- 追蹤 12 家：CoreWeave、Oracle、SpaceX、Intel、AMD、NVIDIA、Broadcom、Meta、Alphabet、Amazon、Microsoft、Super Micro。
- Page 1（對數 Y 軸）：Investing.com 6 檔穩定標的（ORCL5YUSAX、SPEE5YUSAX、AMD5YUSAX、INTC5YUSAX、AMZN5YUSAX、MSFT5YUSAX）；
  嚴禁使用凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX，並濾除單日異常髒資料尖刺。
- Page 2（對數 X 軸）：僅採主流權威財經媒體／機構來源白名單之公開報導，查無確切數字或 Super Micro 一律標註「查無」。
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "cds_history.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "cds_report.pdf")

INVESTING_STABLE = [
    {"company": "Oracle",    "ticker": "ORCL", "symbol": "ORCL5YUSAX", "pair_id": 1253236, "url": "https://www.investing.com/rates-bonds/oracle-corporation-cds-5-year-usd"},
    {"company": "SpaceX",    "ticker": "SPCX", "symbol": "SPEE5YUSAX", "pair_id": 1253237, "url": "https://www.investing.com/rates-bonds/spcx-cds-5-year-usd"},
    {"company": "AMD",       "ticker": "AMD",  "symbol": "AMD5YUSAX",  "pair_id": 1253243, "url": "https://www.investing.com/rates-bonds/amd-cds-5-year-usd"},
    {"company": "Intel",     "ticker": "INTC", "symbol": "INTC5YUSAX", "pair_id": 1253316, "url": "https://www.investing.com/rates-bonds/intel-corp-cds-5-year-usd"},
    {"company": "Amazon",    "ticker": "AMZN", "symbol": "AMZN5YUSAX", "pair_id": 1253239, "url": "https://www.investing.com/rates-bonds/amazon.com-inc-cds-5-year-usd"},
    {"company": "Microsoft", "ticker": "MSFT", "symbol": "MSFT5YUSAX", "pair_id": 1253308, "url": "https://www.investing.com/rates-bonds/microsoft-corp-cds-5-year-usd"},
]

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


def fetch_investing_series(pair_id: int, days: int = 190) -> dict[str, float]:
    end_d = C.today_taipei() + dt.timedelta(days=1)
    start_d = end_d - dt.timedelta(days=days)
    url = (
        f"https://api.investing.com/api/financialdata/historical/{pair_id}"
        f"?start-date={start_d:%Y-%m-%d}&end-date={end_d:%Y-%m-%d}&time-frame=Daily&add-missing-rows=false"
    )
    txt = C.http_get(url, headers={"domain-id": "www", "Accept": "application/json"}, timeout=25)
    j = json.loads(txt)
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
    return dict(sorted(out.items()))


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
    inv_store = store.setdefault("investing", {})
    news_store = store.setdefault("news", {})

    # 清除舊快取中非主流白名單站點的歷史紀錄
    for comp in list(news_store.keys()):
        if not is_trusted_source((news_store.get(comp) or {}).get("source") or ""):
            news_store.pop(comp, None)

    print("=== [CDS] Fetching 6 stable Investing.com 5Y CDS ===", flush=True)
    for meta in INVESTING_STABLE:
        comp = meta["company"]
        old_ser = (inv_store.get(comp) or {}).get("series") or {}
        try:
            new_ser = fetch_investing_series(meta["pair_id"])
            merged = {**old_ser, **new_ser}
            inv_store[comp] = {
                "ticker": meta["ticker"],
                "symbol": meta["symbol"],
                "pair_id": meta["pair_id"],
                "url": meta["url"],
                "series": dict(sorted(merged.items())),
            }
            last_d = sorted(merged.keys())[-1] if merged else None
            last_v = merged[last_d] if last_d else None
            print(f"  {comp:<10} ({meta['symbol']}): {len(merged)} pts, latest={last_v} bps ({last_d})", flush=True)
        except Exception as e:
            print(f"  [warn] {comp}: {e}", flush=True)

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
            table_rows.append({
                "company": comp,
                "ticker": ticker,
                "latest_bps": round(last_v, 1),
                "date": last_d,
                "chg_1w_pct": pct_change_back(ser, 7),
                "chg_1m_pct": pct_change_back(ser, 30),
                "chg_3m_pct": pct_change_back(ser, 90),
                "source": f"Investing.com ({inv_by_comp[comp]['symbol']})",
                "url": inv_by_comp[comp]["url"],
            })
        else:
            nd = news_store.get(comp) or {}
            # A trusted mention without an exact bps value is still 查無:
            # showing its date/source next to 查無 reads as a real quote.
            trusted = is_trusted_source(nd.get("source") or "") and nd.get("value_bps") is not None
            note = nd.get("note") or "查無"
            if trusted and nd.get("date"):
                try:
                    age = (dt.date.today() - dt.date.fromisoformat(nd["date"])).days
                except ValueError:
                    age = 0
                if age > 30 and "舊報價" not in note:
                    note = f"{note}（{nd['date']} 舊報價，已逾 30 天，僅供參考）"
            table_rows.append({
                "company": comp,
                "ticker": ticker,
                "latest_bps": nd.get("value_bps") if trusted else None,
                "date": (nd.get("date") or "查無") if trusted else "查無",
                "chg_1w_pct": None,
                "chg_1m_pct": None,
                "chg_3m_pct": None,
                "source": (nd.get("source") or "查無") if trusted else "查無",
                "url": (nd.get("url") or "") if trusted else "",
                "note": note if trusted else "查無",
            })

    valid_inv = [r for r in table_rows if r["latest_bps"] is not None and "Investing.com" in r["source"]]
    valid_inv_sorted = sorted(valid_inv, key=lambda r: r["latest_bps"], reverse=True)
    top_str = "、".join(f"{r['company']} {r['latest_bps']:.1f} bps" for r in valid_inv_sorted[:2])
    low_str = f"{valid_inv_sorted[-1]['company']} {valid_inv_sorted[-1]['latest_bps']:.1f} bps" if valid_inv_sorted else "查無"
    cw_nd = news_store.get("CoreWeave") or {}
    cw_val = cw_nd.get("value_bps") if is_trusted_source(cw_nd.get("source") or "") else None
    cw_date = cw_nd.get("date") or ""
    cw_str = f"主流媒體揭露 CoreWeave 5Y CDS 約 {cw_val:.0f} bps（{cw_date} 報價，與 Investing.com 不同口徑，僅觀察方向）" if cw_val else "其餘 6 家無免費穩定日線 API，僅採信主流財經媒體白名單揭露數字（查無確切數字者標註「查無」）"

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
