#!/usr/bin/env python3
"""模組四：美銀泡沫風險指標（BofA Bubble Risk Indicator, BRI）追蹤（每週一台北 09:00 條件觸發）。
- 先檢查過去 7 天內公開新聞／RSS 是否有 Bank of America《Global Equity Volatility Insights (GEVI)》
  或分析師轉載的新 BRI 讀數。
- 若過去 7 天無更新且舊 reports/ai_market/bofa_bri_report.pdf 已存在：跳過不覆蓋舊 PDF，僅記錄檢查時間。
- 若有更新（或首次建置尚無 PDF）：產出橫向向量 PDF，嚴格區分「確切數值」與「僅定性敘述／查無確切讀數」，不補值。
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "bofa_bri.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "bofa_bri_report.pdf")

QUERIES = [
    '"BofA" "Bubble Risk Indicator"',
    '"Bank of America" "Bubble Risk Indicator"',
    '"Global Equity Volatility Insights" "bubble"',
    '"Bank of America" "Bubble Risk" tech OR AI',
]


def extract_bri_number(text: str) -> float | None:
    """嚴格擷取 0.00–1.00 區間明確與 BRI / Bubble Risk Indicator 相關的確切讀數。"""
    patterns = [
        r"(?:BRI|Bubble Risk Indicator)[^0-9]{0,25}(0\.\d{1,3}|1\.0{1,2})\b",
        r"\b(0\.\d{2})\s*(?:on|out of)\s*1(?:\.0)?\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            v = float(m.group(1))
            if 0.0 <= v <= 1.0:
                return round(v, 3)
    return None


def fetch_bri_news() -> list[dict]:
    seen_titles = set()
    items = []
    for q in QUERIES:
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + "&hl=en-US&gl=US&ceid=US:en"
        try:
            xml_txt = C.http_get(url, timeout=20, retries=2)
            root = ET.fromstring(xml_txt)
        except Exception as e:
            print(f"  [warn] RSS query failed ({q[:30]}): {e}", flush=True)
            continue

        for it in root.findall(".//item")[:20]:
            title = (it.findtext("title") or "").strip()
            if not title or title in seen_titles:
                continue
            low = title.lower()
            if not (("bofa" in low or "bank of america" in low) and ("bubble" in low or "bri" in low or "gevi" in low)):
                continue
            seen_titles.add(title)
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            src = (it.findtext("source") or "").strip() or "Google News RSS"
            try:
                pdt = parsedate_to_datetime(pub)
                d_str = pdt.strftime("%Y-%m-%d")
            except Exception:
                continue
            val = extract_bri_number(title)
            items.append({
                "date": d_str,
                "title": title,
                "source": src,
                "url": link,
                "exact_value": val,
                "classification": "確切數值" if val is not None else "僅定性敘述（查無確切讀數）",
            })

    items.sort(key=lambda x: x["date"], reverse=True)
    return items


def generate_pdf(records: list[dict], checked_at: str, has_recent_7d: bool) -> None:
    C.setup_pdf_style()
    with PdfPages(PDF_PATH) as pdf:
        fig, (ax_top, ax_bot) = C.new_figure(2, 1, gridspec_kw={"height_ratios": [1.0, 1.35], "hspace": 0.35})
        fig.subplots_adjust(left=0.07, right=0.95, top=0.84, bottom=0.10)

        # 上圖：僅繪製「有確切 0–1 讀數」的點位，絕不補值
        exact_recs = [r for r in records if r.get("exact_value") is not None]
        if exact_recs:
            exact_sorted = sorted(exact_recs, key=lambda r: r["date"])
            xs = list(range(len(exact_sorted)))
            ys = [r["exact_value"] for r in exact_sorted]
            ax_top.plot(xs, ys, color="#c62828", marker="o", linewidth=2.2, markersize=7)
            for xi, r in zip(xs, exact_sorted):
                ax_top.annotate(f"{r['exact_value']:.2f}\n({r['date']})", xy=(xi, r["exact_value"]), xytext=(0, 8), textcoords="offset points", ha="center", fontsize=9.5, fontweight="bold", color="#c62828")
            ax_top.set_xticks(xs)
            ax_top.set_xticklabels([r["date"] for r in exact_sorted])
            ax_top.set_ylim(0, 1.05)
            ax_top.axhline(0.7, color="#d97706", linestyle="--", linewidth=1.1, alpha=0.8)
        else:
            ax_top.set_xlim(0, 10)
            ax_top.set_ylim(0, 1)
            ax_top.text(
                5.0, 0.52,
                "公開新聞／RSS 近期查無美銀 GEVI 確切 BRI 數值讀數（僅有定性報導，依規範嚴格不補值）",
                ha="center", va="center", fontsize=12, fontweight="bold", color="#64748B",
            )
            ax_top.set_xticks([])
        ax_top.set_title("美銀 BRI 確切數值紀錄（0–1 刻度；僅繪具明確公開讀數之日期）", loc="left", fontsize=12.5)
        ax_top.set_ylabel("BRI 讀數")
        ax_top.grid(True, alpha=0.4)
        ax_top.spines["top"].set_visible(False)
        ax_top.spines["right"].set_visible(False)

        # 下圖：公開報導追蹤明細（嚴格標註分類：確切數值 vs 僅定性敘述）
        ax_bot.axis("off")
        ax_bot.set_title("近月公開新聞／分析師轉載紀錄（最多列 8 筆，依日期新到舊）", loc="left", fontsize=12.5, pad=6)
        show_recs = records[:8]
        if show_recs:
            y = 0.90
            for r in show_recs:
                badge = f"【確切讀數 {r['exact_value']:.2f}】" if r["exact_value"] is not None else "【僅定性敘述／查無讀數】"
                col = "#c62828" if r["exact_value"] is not None else "#475569"
                t_short = r["title"][:92] + ("…" if len(r["title"]) > 92 else "")
                ax_bot.text(0.0, y, f"{r['date']}  {badge}  {t_short}  （{r['source']}）", fontsize=9.8, color=col, va="top", transform=ax_bot.transAxes)
                y -= 0.115
        else:
            ax_bot.text(0.0, 0.7, "目前查無相關公開新聞紀錄。", fontsize=11, color="#64748B", transform=ax_bot.transAxes)

        status_txt = "過去 7 天內偵測到新報導" if has_recent_7d else "過去 7 天內無新報導（首次建置快照）"
        C.add_page_header_footer(
            fig,
            "美銀泡沫風險指標（BofA Bubble Risk Indicator, BRI）追蹤",
            f"檢查時間：{checked_at[:16]} ｜ 狀態：{status_txt} ｜ 嚴格區分確切數值與定性敘述",
            "資料來源：Google News RSS 公開轉載（Bank of America Global Equity Volatility Insights）",
        )
        pdf.savefig(fig)
        plt.close(fig)


def main() -> int:
    store = C.load_json(DATA_PATH, default={"records": [], "last_pdf_updated": None})
    checked_at = C.now_taipei_iso()
    today = C.today_taipei()
    cutoff_7d = (today - dt.timedelta(days=7)).isoformat()

    print("=== [BRI] Checking public RSS for BofA GEVI / BRI ===", flush=True)
    fetched = fetch_bri_news()
    # 合併去重保留歷史紀錄
    by_key = {(r["date"], r["title"]): r for r in store.get("records") or []}
    for r in fetched:
        by_key[(r["date"], r["title"])] = r
    records = sorted(by_key.values(), key=lambda r: r["date"], reverse=True)

    recent_7d = [r for r in records if r["date"] >= cutoff_7d]
    has_recent_7d = len(recent_7d) > 0
    pdf_exists = os.path.exists(PDF_PATH)

    print(f"  total records={len(records)}, recent_7d={len(recent_7d)}, pdf_exists={pdf_exists}", flush=True)

    if has_recent_7d or not pdf_exists:
        generate_pdf(records, checked_at, has_recent_7d)
        store["last_pdf_updated"] = checked_at
        pdf_action = "已更新向量 PDF" if has_recent_7d else "首次建置向量 PDF（過去 7 天無新讀數）"
        print(f"[OK] {pdf_action}: {PDF_PATH}", flush=True)
    else:
        pdf_action = "過去 7 天無新更新，保留既有 PDF 不覆蓋"
        print(f"[SKIP] {pdf_action}", flush=True)

    store["records"] = records[:60]
    store["last_checked_at"] = checked_at
    store["has_recent_7d"] = has_recent_7d
    C.save_json(DATA_PATH, store)

    exact_latest = next((r for r in records if r.get("exact_value") is not None), None)
    top_rows = []
    for r in records[:6]:
        top_rows.append({
            "date": r["date"],
            "value": r["exact_value"],
            "classification": r["classification"],
            "title": r["title"],
            "source": r["source"],
            "url": r["url"],
        })

    C.update_summary("bofa_bri", {
        "title": "美銀泡沫風險指標（BofA BRI）",
        "asof": records[0]["date"] if records else "查無",
        "updated_at": checked_at,
        "last_checked_at": checked_at,
        "pdf": "reports/ai_market/bofa_bri_report.pdf",
        "highlights": [
            f"本次檢查狀態：{pdf_action}（檢查時間 {checked_at[:16]}）。",
            f"最新確切數值：{exact_latest['exact_value']:.2f}（{exact_latest['date']}，{exact_latest['source']}）。" if exact_latest else "近期公開新聞／RSS 查無確切 BRI 數值讀數（僅有定性評論，依規範嚴格標註「查無」不補值）。",
            f"目前累積收錄 {len(records)} 則美銀泡沫風險相關公開轉載報導，涵蓋 GEVI 與科技股泡沫風險討論。",
        ],
        "caveat": "口徑與延遲限制：BofA GEVI 原報告屬機構付費研報，本頁僅追蹤公開新聞／分析師轉載；每週一 09:00 條件檢查，無新報導不覆蓋舊 PDF。",
        "columns": ["日期", "BRI 讀數", "口徑分類", "來源與標題"],
        "rows": top_rows,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
