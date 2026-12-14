#!/usr/bin/env python3
"""模組一：美股 AI 公司 5 年期 CDS 追蹤（平日台北 10:00 更新）。
- 追蹤 12 家：CoreWeave、Oracle、SpaceX、Intel、AMD、NVIDIA、Broadcom、Meta、Alphabet、Amazon、Microsoft、Super Micro。
- Page 1（對數 Y 軸）：Investing.com 6 檔穩定標的（ORCL5YUSAX、SPEE5YUSAX、AMD5YUSAX、INTC5YUSAX、AMZN5YUSAX、MSFT5YUSAX）；
  嚴禁使用凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX。
- Page 2（對數 Y 軸）：透過公開新聞／RSS 補齊 CoreWeave、Oracle、Broadcom、NVIDIA、Meta、Alphabet 跨來源報價
  （僅觀察方向，不跨口徑硬比）；Super Micro 或查無者標註「查無」。
"""
from __future__ import annotations

import datetime as dt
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

# 嚴格只使用已驗證穩定的 6 檔 Investing.com 5Y CDS（禁用 GOOG5YUSAX / AVGE5YUSAX）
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

# 跨來源新聞 RSS 查詢清單（僅作方向參考，不與 Investing.com 跨口徑硬比）
NEWS_TARGETS = [
    ("CoreWeave",   '"CoreWeave" CDS (bps OR "basis points")', 100, 3500),
    ("Oracle",      '"Oracle" "CDS" (bps OR "basis points")',   40, 1200),
    ("Broadcom",    '"Broadcom" "CDS" (bps OR "basis points")', 20,  600),
    ("NVIDIA",      '"Nvidia" "CDS" (bps OR "basis points")',   15,  500),
    ("Meta",        '"Meta" "CDS" (bps OR "basis points")',     15,  500),
    ("Alphabet",    '("Alphabet" OR "Google") "CDS" (bps OR "basis points")', 15, 500),
    ("Super Micro", '"Super Micro" "CDS" (bps OR "basis points")', 50, 3000),
]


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


def fetch_news_cds(company: str, query: str, lo: float, hi: float) -> dict:
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(query) + "&hl=en-US&gl=US&ceid=US:en"
    try:
        xml_txt = C.http_get(url, timeout=20, retries=2)
        root = ET.fromstring(xml_txt)
    except Exception as e:
        return {"company": company, "value_bps": None, "date": None, "title": None, "source": None, "url": None, "error": str(e)}

    items = []
    for it in root.findall(".//item")[:25]:
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        src = (it.findtext("source") or "").strip()
        try:
            pdt = parsedate_to_datetime(pub)
            d_str = pdt.strftime("%Y-%m-%d")
        except Exception:
            d_str = ""
        items.append((d_str, title, src, link))

    items.sort(key=lambda x: x[0], reverse=True)
    # 優先找最新且標題明確出現 bps 數值的新聞
    for d_str, title, src, link in items:
        if company.lower().split()[0] not in title.lower() and not (company == "Alphabet" and "google" in title.lower()):
            continue
        val = parse_bps_from_text(title, lo, hi)
        if val is not None:
            return {
                "company": company,
                "value_bps": val,
                "date": d_str or None,
                "title": title,
                "source": src or "Google News RSS",
                "url": link,
                "note": "新聞揭露值（僅觀察方向，不與 Investing.com 跨口徑硬比）",
            }
    # 若沒有明確數值，只回傳最新相關報導供參考，但數值嚴格標註 None（查無）
    for d_str, title, src, link in items:
        if company.lower().split()[0] in title.lower() and "cds" in title.lower():
            return {
                "company": company,
                "value_bps": None,
                "date": d_str or None,
                "title": title,
                "source": src or "Google News RSS",
                "url": link,
                "note": "新聞僅定性提及，查無確切 bps 報價",
            }
    return {"company": company, "value_bps": None, "date": None, "title": None, "source": None, "url": None, "note": "查無公開報價"}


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
        fig.subplots_adjust(left=0.075, right=0.82, top=0.86, bottom=0.11)

        latest_dates = []
        for idx, meta in enumerate(INVESTING_STABLE):
            comp = meta["company"]
            ser = investing_data.get(comp, {}).get("series") or {}
            if not ser:
                continue
            ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in sorted(ser.keys())]
            vs = [ser[d] for d in sorted(ser.keys())]
            latest_dates.append(sorted(ser.keys())[-1])
            color = C.PALETTE[idx % len(C.PALETTE)]
            ax.plot(ds, vs, label=f"{comp} ({meta['symbol']})", color=color, linewidth=2.2)
            ax.scatter([ds[-1]], [vs[-1]], color=color, s=42, zorder=5)
            ax.annotate(
                f"  {comp} {vs[-1]:.1f} bps ({sorted(ser.keys())[-1][5:]})",
                xy=(ds[-1], vs[-1]),
                xytext=(4, 0),
                textcoords="offset points",
                va="center",
                fontsize=9.8,
                fontweight="bold",
                color=color,
            )

        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda y, _: f"{y:g}"))
        ax.set_ylabel("5 年期 CDS 利差（bps，對數刻度）")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
        ax.grid(True, which="both", alpha=0.45)
        ax.legend(loc="upper left", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", ncol=2)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

        asof = max(latest_dates) if latest_dates else "查無"
        C.add_page_header_footer(
            fig,
            "美股 AI 公司 5 年期 CDS 追蹤 — Page 1：Investing.com 6 檔穩定標的",
            f"資料截至 {asof} ｜ 對數 Y 軸 ｜ 已排除凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX",
            "資料來源：Investing.com 歷史日線 API（ORCL / SPEE / AMD / INTC / AMZN / MSFT 5Y USD CDS）",
        )
        pdf.savefig(fig)
        plt.close(fig)

        # ---------------- Page 2: 跨來源公開新聞／市場揭露報價（對數 Y 軸） ----------------
        fig2, ax2 = C.new_figure()
        fig2.subplots_adjust(left=0.14, right=0.88, top=0.84, bottom=0.14)

        p2_names = ["CoreWeave", "Oracle", "Broadcom", "NVIDIA", "Meta", "Alphabet", "Super Micro"]
        y_pos = list(range(len(p2_names)))
        vals = []
        labels = []
        colors = []
        for i, comp in enumerate(p2_names):
            nd = news_data.get(comp) or {}
            v = nd.get("value_bps")
            if v is not None:
                vals.append(v)
                d_lbl = nd.get("date") or ""
                src_lbl = (nd.get("source") or "新聞")[:18]
                labels.append(f"{v:.1f} bps（{d_lbl}・{src_lbl}）")
                colors.append("#c62828" if v >= 300 else "#1f5f54")
            else:
                vals.append(None)
                labels.append("查無確切 bps 報價")
                colors.append("#CBD5E1")

        valid_vals = [v for v in vals if v is not None]
        if valid_vals:
            ax2.set_xscale("log")
            xmin = max(10, min(valid_vals) * 0.6)
            xmax = max(valid_vals) * 2.4
            ax2.set_xlim(xmin, xmax)
            ax2.xaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:g}"))
            for i, (comp, v, lbl, col) in enumerate(zip(p2_names, vals, labels, colors)):
                if v is not None:
                    ax2.barh(i, v, color=col, height=0.55, alpha=0.88)
                    ax2.text(v * 1.05, i, lbl, va="center", ha="left", fontsize=10.5, fontweight="bold", color="#0F172A")
                else:
                    ax2.text(xmin * 1.12, i, f"【{lbl}】", va="center", ha="left", fontsize=10.2, color="#64748B", style="italic")
        else:
            ax2.set_xlim(0, 10)
            for i, (comp, lbl) in enumerate(zip(p2_names, labels)):
                ax2.text(0.4, i, f"【{lbl}】", va="center", ha="left", fontsize=11, color="#64748B")

        ax2.set_yticks(y_pos)
        ax2.set_yticklabels(p2_names, fontsize=11.5, fontweight="bold")
        ax2.invert_yaxis()
        ax2.set_xlabel("公開新聞／RSS 揭露之 5Y CDS 報價（bps，對數刻度；僅觀察方向不跨口徑硬比）")
        ax2.grid(True, axis="x", which="both", alpha=0.45)
        ax2.spines["top"].set_visible(False)
        ax2.spines["right"].set_visible(False)

        C.add_page_header_footer(
            fig2,
            "美股 AI 公司 5 年期 CDS 追蹤 — Page 2：跨來源公開新聞／RSS 補齊對照",
            "僅摘錄公開新聞標題中具明確 bps 數字之揭露；查無確切數字或 Super Micro 均誠實標註「查無」",
            "資料來源：Google News RSS 公開財經報導（與 Investing.com 不同口徑，僅供方向觀察）",
        )
        pdf.savefig(fig2)
        plt.close(fig2)


def main() -> int:
    store = C.load_json(DATA_PATH, default={"investing": {}, "news": {}})
    inv_store = store.setdefault("investing", {})
    news_store = store.setdefault("news", {})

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

    print("=== [CDS] Checking public news RSS for cross-source quotes ===", flush=True)
    for comp, query, lo, hi in NEWS_TARGETS:
        res = fetch_news_cds(comp, query, lo, hi)
        # 若這次抓到明確數值就更新；若沒抓到但過去曾有抓過明確數值則保留最新有效紀錄
        prev = news_store.get(comp) or {}
        if res.get("value_bps") is not None or not prev.get("value_bps"):
            news_store[comp] = res
        print(f"  {comp:<12}: bps={news_store[comp].get('value_bps')} date={news_store[comp].get('date')}", flush=True)

    store["updated_at"] = C.now_taipei_iso()
    C.save_json(DATA_PATH, store)
    generate_pdf(inv_store, news_store)
    print(f"[OK] Saved {PDF_PATH}", flush=True)

    # 組合 12 家網頁摘要表
    inv_by_comp = {m["company"]: m for m in INVESTING_STABLE}
    table_rows = []
    latest_dates = []
    for comp, ticker in ALL_12:
        if comp in inv_by_comp and (inv_store.get(comp) or {}).get("series"):
            ser = inv_store[comp]["series"]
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
            table_rows.append({
                "company": comp,
                "ticker": ticker,
                "latest_bps": nd.get("value_bps"),
                "date": nd.get("date") or "查無",
                "chg_1w_pct": None,
                "chg_1m_pct": None,
                "chg_3m_pct": None,
                "source": nd.get("source") or "查無",
                "url": nd.get("url") or "",
                "note": nd.get("note") or "查無",
            })

    # 驅動摘要（純依真實數據產生）
    valid_inv = [r for r in table_rows if r["latest_bps"] is not None and "Investing.com" in r["source"]]
    valid_inv_sorted = sorted(valid_inv, key=lambda r: r["latest_bps"], reverse=True)
    top_str = "、".join(f"{r['company']} {r['latest_bps']:.1f} bps" for r in valid_inv_sorted[:2])
    low_str = f"{valid_inv_sorted[-1]['company']} {valid_inv_sorted[-1]['latest_bps']:.1f} bps" if valid_inv_sorted else "查無"
    cw_val = (news_store.get("CoreWeave") or {}).get("value_bps")
    cw_str = f"公開新聞揭露 CoreWeave 5Y CDS 約 {cw_val:.0f} bps（與 Investing.com 不同口徑，僅觀察方向）" if cw_val else "CoreWeave 等其餘 6 家無免費穩定日線 API，改以公開新聞 RSS 追蹤方向（查無確切數字者標註「查無」）"

    C.update_summary("cds", {
        "title": "美股 AI 公司 5 年期 CDS",
        "asof": max(latest_dates) if latest_dates else C.today_taipei().isoformat(),
        "updated_at": store["updated_at"],
        "pdf": "reports/ai_market/cds_report.pdf",
        "highlights": [
            f"Investing.com 6 檔穩定標的最新高點為 {top_str}，最低為 {low_str}，反映市場對高資本支出與資產負債表槓桿的定價分化。",
            cw_str,
            "已嚴格排除凍結的 GOOG5YUSAX 與空白的 AVGE5YUSAX，Super Micro 等無公開 CDS 報價者一律標註「查無」。",
        ],
        "caveat": "口徑與延遲限制：Investing.com 日線通常落後美股收盤 1–2 個交易日；Page 2 跨來源新聞報價不可與 Investing.com 直接硬比。",
        "columns": ["公司", "最新 CDS (bps)", "報價日", "1W", "1M", "3M", "來源"],
        "rows": table_rows,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
