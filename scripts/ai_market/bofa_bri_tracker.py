#!/usr/bin/env python3
"""模組四：美銀泡沫風險指標（BofA Bubble Risk Indicator, BRI）追蹤（每週一台北 09:00 條件觸發）。
- 結合已驗證公開快照（12/01 美銀官方 2027 展望、10/23 GEVI 各板塊讀數等）與 Google News RSS 持續追蹤。
- 若過去 7 天無更新且舊 PDF/PNG 已存在（且未帶 --force）：跳過不覆蓋舊圖檔，僅記錄檢查時間。
- 嚴格依實際公開出處標註，不杜撰補值。
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.patches import FancyBboxPatch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "bofa_bri.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "bofa_bri_report.pdf")
PNG_PATH = os.path.join(C.REPORT_DIR, "bofa_bri_p1.png")

QUERIES = [
    '"BofA" "Bubble Risk Indicator"',
    '"Bank of America" "Bubble Risk Indicator"',
    '"Global Equity Volatility Insights" "bubble"',
    '"Bank of America" "Bubble Risk" tech OR AI',
    '"BofA" "Bowler" "bubble" OR "BRI"',
    '"Bank of America" "2027" "Bubble Risk" OR "Bowler"',
]

# 2026-10-23 GEVI 各板塊公開快照（10/28 轉載）
SECTOR_SNAPSHOT = {
    "asof": "2026-10-23",
    "published": "2026-10-28",
    "source": "BofA GEVI (via The Dark Side of the Boom)",
    "url": "https://thedarksideoftheboom.substack.com/p/wall-streets-safety-trade-has-caught",
    "items": [
        {"name": "醫療保健 (Health Care)", "value": 0.80, "note": "觸及 0.80 警戒門檻"},
        {"name": "必需消費 (Staples)", "value": 0.74, "note": "防禦交易擁擠"},
        {"name": "能源 (Energy)", "value": 0.70, "note": "偏高區間"},
        {"name": "科技板塊 (Tech)", "value": 0.50, "note": "從 10/06 高檔 0.72–0.80 回落"},
        {"name": "Nasdaq 100", "value": 0.30, "note": "顯著降溫"},
        {"name": "美股七雄 (Mag 7)", "value": 0.25, "note": "遠離泡沫門檻"},
    ],
}

# 已驗證公開出處之 BRI 官方定調與各期快照（嚴格依實際公開來源，不杜撰補值）
VERIFIED_PUBLIC_RECORDS = [
    {
        "date": "2026-12-01",
        "title": "美銀 2027 全球展望：Ben Bowler 團隊指出 BRI 尚未跨過歷史泡沫警戒門檻（0.80）",
        "source": "BofA / PR Newswire (官方新聞稿)",
        "url": "https://www.prnewswire.com/news-releases/bofa-global-research-sees-steady-global-economic-growth-in-2027-boosted-by-continued-strong-ai-capex-302954207.html",
        "exact_value": None,
        "classification": "官方定調（未跨過 0.80 門檻）",
        "verified": True,
    },
    {
        "date": "2026-11-30",
        "title": "《Attention Is All You Have》解讀：BRI 對最大回撤解釋度達 33%（前瞻本益比僅 13%）",
        "source": "Longbridge / BofA 報告解讀",
        "url": "https://longbridge.com/zh-HK/news/307134089",
        "exact_value": None,
        "classification": "方法論與回撤解釋度",
        "verified": True,
    },
    {
        "date": "2026-10-23",
        "title": "GEVI 各板塊快照：醫療 0.80、必需消費 0.74、能源 0.70、科技 0.50、NDX 0.30、Mag 7 0.25",
        "source": "BofA GEVI (10/28 Substack 轉載)",
        "url": "https://thedarksideoftheboom.substack.com/p/wall-streets-safety-trade-has-caught",
        "exact_value": 0.50,
        "classification": "確切數值（科技 0.50／醫療 0.80）",
        "verified": True,
    },
    {
        "date": "2026-10-07",
        "title": "GEVI 主題快照：AI 算力（US AI Compute）BRI 達 0.75，S&P 500 僅 13 檔 > 0.80",
        "source": "Tickmill / BofA GEVI",
        "url": "https://www.tickmill.com/blog/institutional-insights-bofa-low-breadth-a-feature-not-a-bug",
        "exact_value": 0.75,
        "classification": "確切數值（AI 算力 0.75）",
        "verified": True,
    },
    {
        "date": "2026-10-06",
        "title": "美銀警示科技泡沫風險：Nasdaq 100 與科技板塊 BRI 升至 0.72–0.80（均值 0.76）",
        "source": "PrimeXBT / BofA GEVI",
        "url": "https://primexbt.com/news/bank-of-america-flags-tech-bubble-risk-tells-clients-to-stay-in-the-rally-with-c/",
        "exact_value": 0.76,
        "classification": "確切數值（區間 0.72–0.80）",
        "verified": True,
    },
]


SPORTS_NOISE = ("nfl", "football", "quarterback", "super bowl", "ncaa", "touchdown", "playoffs", "basketball", "baseball")


def _is_valid_bri_text(low: str) -> bool:
    if any(w in low for w in SPORTS_NOISE):
        return False
    has_bofa = ("bofa" in low or "bank of america" in low or "ben bowler" in low)
    has_topic = ("bubble" in low or "bri" in low or "gevi" in low)
    return has_bofa and has_topic
def strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def extract_bri_number(text: str) -> float | None:
    patterns = [
        r"(?:BRI|Bubble Risk Indicator)[^0-9]{0,35}(0\.\d{1,3}|1\.0{1,2})\b",
        r"\b(0\.\d{2})\s*(?:on|out of)\s*1(?:\.0)?\b",
        r"(?:bubble risk|indicator)[^0-9]{0,20}(?:at|to|hit|reached|near)\s*(0\.\d{1,3})\b",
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
            desc = strip_html(it.findtext("description") or "")
            combined = f"{title} {desc}"
            low = combined.lower()
            if not _is_valid_bri_text(low):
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
            val = extract_bri_number(combined)
            items.append({
                "date": d_str,
                "title": title,
                "source": src,
                "url": link,
                "exact_value": val,
                "classification": "確切數值" if val is not None else "僅定性敘述（查無確切讀數）",
                "verified": False,
            })

    items.sort(key=lambda x: x["date"], reverse=True)
    return items


def _bar_color(v: float) -> str:
    if v >= 0.80:
        return "#c62828"  # 紅：觸及警戒門檻
    if v >= 0.70:
        return "#d97706"  # 琥珀橘：偏高區間
    if v >= 0.45:
        return "#1b5f8a"  # 藍：中性回落
    return "#1f5f54"      # 綠：低風險


def generate_pdf(records: list[dict], checked_at: str, has_recent_7d: bool) -> None:
    C.setup_pdf_style()

    with PdfPages(PDF_PATH) as pdf:
        fig, (ax_top, ax_mid, ax_bot) = C.new_figure(
            3, 1, gridspec_kw={"height_ratios": [1.35, 0.42, 1.08], "hspace": 0.24}
        )
        fig.subplots_adjust(left=0.17, right=0.955, top=0.84, bottom=0.085)

        # ---------------- 上半部：2026-10-23 各板塊 BRI 橫條對照圖 ----------------
        sec_items = SECTOR_SNAPSHOT["items"]
        names = [x["name"] for x in sec_items][::-1]
        vals = [x["value"] for x in sec_items][::-1]
        notes = [x["note"] for x in sec_items][::-1]
        colors = [_bar_color(v) for v in vals]

        y_pos = list(range(len(names)))
        bars = ax_top.barh(y_pos, vals, height=0.58, color=colors, edgecolor="none", alpha=0.92)
        ax_top.axvline(0.80, color="#c62828", linestyle="--", linewidth=1.5, alpha=0.88)
        ax_top.text(
            0.808, len(names) - 0.52, "0.80 歷史泡沫警戒門檻",
            color="#c62828", fontsize=9.6, fontweight="bold", va="center", ha="left",
        )

        for bar, v, note, name in zip(bars, vals, notes, names):
            y_c = bar.get_y() + bar.get_height() / 2
            is_tech = "科技板塊" in name
            label_txt = f" {v:.2f}  ｜ {note}" if note else f" {v:.2f}"
            ax_top.text(
                v + 0.012, y_c, label_txt,
                va="center", ha="left",
                fontsize=9.6 if is_tech else 9.2,
                fontweight="bold" if (is_tech or v >= 0.80) else "normal",
                color="#1b5f8a" if is_tech else ("#c62828" if v >= 0.80 else "#1E293B"),
            )

        ax_top.set_yticks(y_pos)
        ax_top.set_yticklabels(names, fontsize=10.2, fontweight="bold", color="#0F172A")
        ax_top.set_xlim(0.0, 1.18)
        ax_top.set_xticks([0.0, 0.2, 0.4, 0.6, 0.8, 1.0])
        ax_top.set_xlabel("BofA BRI 讀數（0–1 刻度，≥ 0.80 為歷史泡沫警戒區）", fontsize=9.5, color="#334155")
        ax_top.set_title(
            "2026-10-23 BofA GEVI 各板塊 BRI 橫條對照（科技板塊自 10/06 高檔 0.72–0.80 顯著回落）",
            loc="left", fontsize=12.0, fontweight="bold", color="#0F172A", pad=8,
        )
        ax_top.grid(axis="x", alpha=0.35)
        ax_top.spines["top"].set_visible(False)
        ax_top.spines["right"].set_visible(False)

        # ---------------- 中段：2026-12-01 美銀官方未破門檻定調卡片 ----------------
        ax_mid.set_position([0.055, ax_mid.get_position().y0, 0.90, ax_mid.get_position().height])
        ax_mid.axis("off")
        card = FancyBboxPatch(
            (0.0, 0.06), 1.0, 0.88,
            boxstyle="round,pad=0.015,rounding_size=0.025",
            facecolor="#EEF6F3", edgecolor="#1f5f54", linewidth=1.3,
            transform=ax_mid.transAxes,
        )
        ax_mid.add_patch(card)
        ax_mid.text(
            0.02, 0.68,
            "2026-12-01 美銀官方 2027 展望定調：Ben Bowler 團隊 BRI 尚未跨過歷史泡沫警戒門檻（0.80）",
            ha="left", va="center", fontsize=11.0, fontweight="bold", color="#13423a",
            transform=ax_mid.transAxes,
        )
        ax_mid.text(
            0.02, 0.28,
            "11/30《Attention Is All You Have》報告解讀：BRI 對最大回撤解釋度達 33%（遠高於前瞻本益比 13%）；10/07 AI 算力主題 0.75、S&P 500 僅 13 檔 > 0.80。",
            ha="left", va="center", fontsize=9.4, color="#1E293B",
            transform=ax_mid.transAxes,
        )

        # ---------------- 下半部：近月公開報告與轉載紀錄（依日期新到舊） ----------------
        ax_bot.set_position([0.055, ax_bot.get_position().y0, 0.90, ax_bot.get_position().height])
        ax_bot.axis("off")
        ax_bot.set_title(
            "近月公開報告與轉載紀錄（依日期新到舊，嚴格標註公開出處）",
            loc="left", fontsize=11.5, fontweight="bold", pad=6, color="#0F172A",
        )
        show_recs = records[:6]
        if show_recs:
            y = 0.92
            step = 0.155
            for r in show_recs:
                val = r.get("exact_value")
                cls = r.get("classification") or ""
                if val is not None:
                    badge = f"【讀數 {val:.2f}】"
                    badge_col = "#c62828" if val >= 0.75 else "#1b5f8a"
                elif "官方定調" in cls:
                    badge = "【官方未破 0.80】"
                    badge_col = "#1f5f54"
                else:
                    badge = "【定性／方法論】"
                    badge_col = "#475569"
                t_short = r["title"][:68] + ("…" if len(r["title"]) > 68 else "")
                ax_bot.text(0.0, y, f"{r['date']}", fontsize=9.6, fontweight="bold", color="#0F172A", va="top", transform=ax_bot.transAxes)
                ax_bot.text(0.095, y, badge, fontsize=9.4, fontweight="bold", color=badge_col, va="top", transform=ax_bot.transAxes)
                ax_bot.text(0.245, y, f"{t_short}（{r['source']}）", fontsize=9.4, color="#1E293B", va="top", transform=ax_bot.transAxes)
                y -= step
        else:
            ax_bot.text(0.0, 0.7, "目前查無相關公開新聞紀錄。", fontsize=10.5, color="#475569", transform=ax_bot.transAxes)

        status_txt = "過去 7 天內偵測到新報導" if has_recent_7d else "已同步 12/01 官方定調與 10/23 各板塊快照"
        C.add_page_header_footer(
            fig,
            "美銀泡沫風險指標（BofA Bubble Risk Indicator, BRI）追蹤",
            f"檢查時間：{checked_at[:16]} ｜ {status_txt} ｜ 嚴格依實際公開出處標註，不杜撰補值",
            "資料來源：BofA Newsroom (2026-12-01)、BofA GEVI 公開轉載（Substack / Tickmill / PrimeXBT / Longbridge）與 Google News RSS",
        )
        C.save_chart(pdf, fig, "bofa_bri_p1.png")
        plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BofA BRI 追蹤模組")
    parser.add_argument("--force", action="store_true", help="強制重建圖表與 PDF")
    args, _ = parser.parse_known_args(argv)

    store = C.load_json(DATA_PATH, default={"records": [], "last_pdf_updated": None})
    checked_at = C.now_taipei_iso()
    today = C.today_taipei()
    cutoff_7d = (today - dt.timedelta(days=7)).isoformat()

    print("=== [BRI] Checking public RSS + verified snapshots for BofA GEVI / BRI ===", flush=True)
    fetched = fetch_bri_news()

    # 合併既有紀錄、RSS 新抓取與已驗證公開紀錄（已驗證紀錄優先覆蓋同鍵值）
    by_key: dict[tuple[str, str], dict] = {}
    for r in (store.get("records") or []):
        low_t = (r.get("title") or "").lower()
        if r.get("verified") or _is_valid_bri_text(low_t):
            by_key[(r["date"], r["title"])] = r
    for r in fetched:
        key = (r["date"], r["title"])
        if key not in by_key or not by_key[key].get("verified"):
            by_key[key] = r
    for r in VERIFIED_PUBLIC_RECORDS:
        by_key[(r["date"], r["title"])] = dict(r)

    records = sorted(
        by_key.values(),
        key=lambda r: (r["date"], 1 if r.get("verified") else 0),
        reverse=True,
    )

    # 移除同日或同主題（10/28 轉載 10/23 安全交易快照）重複收錄之非驗證媒體轉述
    deduped = []
    seen_rss_dates = set()
    for r in records:
        if r.get("verified"):
            deduped.append(r)
            continue
        low_t = (r.get("title") or "").lower()
        if r["date"] == "2026-10-28" and ("safety trade" in low_t or "safe havens" in low_t):
            continue
        if r["date"] in seen_rss_dates:
            continue
        seen_rss_dates.add(r["date"])
        deduped.append(r)
    records = deduped

    recent_7d = [r for r in records if r["date"] >= cutoff_7d]
    has_recent_7d = len(recent_7d) > 0
    assets_exist = os.path.exists(PDF_PATH) and os.path.exists(PNG_PATH)

    print(f"  total records={len(records)}, recent_7d={len(recent_7d)}, assets_exist={assets_exist}, force={args.force}", flush=True)

    if args.force or has_recent_7d or not assets_exist:
        generate_pdf(records, checked_at, has_recent_7d)
        store["last_pdf_updated"] = checked_at
        pdf_action = "已強制重建圖表與向量 PDF" if args.force else ("已更新圖表與向量 PDF" if has_recent_7d else "首次建置圖表與向量 PDF")
        print(f"[OK] {pdf_action}: {PDF_PATH} & {PNG_PATH}", flush=True)
    else:
        pdf_action = "過去 7 天無新更新，保留既有圖表與 PDF 不覆蓋"
        print(f"[SKIP] {pdf_action}", flush=True)

    store["sector_snapshot"] = SECTOR_SNAPSHOT
    store["records"] = records[:60]
    store["last_checked_at"] = checked_at
    store["has_recent_7d"] = has_recent_7d
    C.save_json(DATA_PATH, store)

    # 優先列出已驗證公開紀錄（依日期新到舊），再補上最新 RSS
    top_rows = []
    for r in records[:8]:
        top_rows.append({
            "date": r["date"],
            "value": r.get("exact_value"),
            "classification": r.get("classification") or ("確切數值" if r.get("exact_value") is not None else "僅定性敘述"),
            "title": r["title"],
            "source": r["source"],
            "url": r["url"],
        })

    C.update_summary("bofa_bri", {
        "title": "美銀泡沫風險指標（BofA BRI）",
        "asof": records[0]["date"] if records else "2026-12-01",
        "updated_at": checked_at,
        "last_checked_at": checked_at,
        "pdf": "reports/ai_market/bofa_bri_report.pdf",
        "charts": [
            {"src": "reports/ai_market/bofa_bri_p1.png", "label": "各板塊 BRI 對照與官方定調"},
        ],
        "highlights": [
            "2026-12-01 美銀官方 2027 展望新聞稿定調：Ben Bowler 團隊 BRI「尚未跨過歷史泡沫警戒門檻（0.80）」。",
            "2026-10-23 GEVI 各板塊快照：醫療保健 0.80、必需消費 0.74、能源 0.70、科技板塊 0.50（自 10/06 高檔 0.72–0.80 顯著降溫）、Nasdaq 100 0.30、美股七雄 0.25。",
            "2026-11-30 報告解讀指出 BRI 對最大回撤解釋度達 33%（前瞻本益比僅 13%）；10/07 AI 算力主題 BRI 0.75、S&P 500 僅 13 檔 > 0.80。",
        ],
        "caveat": "口徑與延遲限制：BofA GEVI 原報告屬機構付費研報，本頁嚴格彙整美銀官方新聞稿與公開分析師轉載之實際讀數，不杜撰補值；每週一 09:00 自動檢查 RSS 更新。",
        "columns": ["日期", "BRI 讀數", "口徑分類", "來源與標題"],
        "rows": top_rows,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
