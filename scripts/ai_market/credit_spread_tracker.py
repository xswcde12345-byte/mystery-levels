#!/usr/bin/env python3
"""模組二：美股 AI 公司債信用利差追蹤（平日台北 10:00 更新）。
- FRED CSV（免 Key）：IG OAS（BAMLC0A0CM）、HY OAS（BAMLH0A0HYM2）、美債殖利率（DGS2/5/7/10/20/30）。
- 12 家公司代表性公募債：抓 bondterminal.com/issuers/<slug> 內嵌真實債券資料，拆解
  「同年期美債基準 + 信用利差 = 總殖利率」；Super Micro 僅有可轉債無普通公募債標註「查無」。
- 3 頁橫向向量 PDF：
  Page 1：12 家水平堆疊長條圖（美債基準 + 信用利差 = 總殖利率）
  Page 2：上下雙子圖 — 高收益級（CoreWeave）vs 投資級巨頭殖利率與歷史累積走勢
  Page 3：左圖 FRED IG/HY OAS（對數 Y 軸整數刻度）、右圖 2Y–30Y 美債殖利率曲線（最新 vs 1M vs 3M）
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.patches import Patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "credit_spreads.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "credit_spread_report.pdf")

FRED_SERIES = ["BAMLC0A0CM", "BAMLH0A0HYM2", "DGS2", "DGS5", "DGS7", "DGS10", "DGS20", "DGS30"]

ISSUERS_12 = [
    ("CoreWeave",   "CRWV",  "coreweave-inc",                       "HY"),
    ("Oracle",      "ORCL",  "oracle-corporation",                  "IG"),
    ("SpaceX",      "SPCX",  "space-exploration-technologies-corp", "HY/Crossover"),
    ("Intel",       "INTC",  "intel-corporation",                   "IG"),
    ("AMD",         "AMD",   "advanced-micro-devices-inc",          "IG"),
    ("NVIDIA",      "NVDA",  "nvidia-corporation",                  "IG"),
    ("Broadcom",    "AVGO",  "broadcom-inc",                        "IG"),
    ("Meta",        "META",  "meta-platforms-inc",                  "IG"),
    ("Alphabet",    "GOOGL", "alphabet-inc",                        "IG"),
    ("Amazon",      "AMZN",  "amazon-com-inc",                      "IG"),
    ("Microsoft",   "MSFT",  "microsoft-corporation",               "IG"),
    ("Super Micro", "SMCI",  None,                                  "無普通公募債"),
]


def fetch_fred_series(series_id: str, start_date: str = "2024-01-01") -> dict[str, float]:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_date}"
    txt = C.http_get(url, timeout=30)
    out: dict[str, float] = {}
    for line in txt.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        d, val = parts[0].strip(), parts[1].strip()
        if not val or val == ".":
            continue
        try:
            out[d] = round(float(val), 4)
        except Exception:
            continue
    return dict(sorted(out.items()))


def extract_bondterminal_rows(html: str) -> list[dict]:
    m = re.search(r'"rows"\s*:\s*(\[\{"isin":.*?\}\])', html, re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        arr, _ = json.JSONDecoder().raw_decode(raw)
        if isinstance(arr, list):
            return arr
    except Exception:
        pass
    return []


def pick_representative_bond(rows: list[dict]) -> dict | None:
    valid = []
    for r in rows:
        ytw = r.get("ytwPct")
        gs = r.get("gspreadBps")
        wal = r.get("wal")
        if ytw is None or gs is None:
            continue
        try:
            ytw_f = float(ytw)
            gs_f = float(gs)
            wal_f = float(wal) if wal is not None else 7.0
            if not (0 < ytw_f < 50 and -50 < gs_f < 4000):
                continue
        except Exception:
            continue
        stale = bool((r.get("price") or {}).get("stale"))
        asof = (r.get("price") or {}).get("asOf") or (r.get("outstanding") or {}).get("asOf")
        score = (0 if not stale else 100) + abs(wal_f - 7.0)
        valid.append((score, {
            "isin": r.get("isin"),
            "name": r.get("name"),
            "maturity": r.get("maturity"),
            "coupon_pct": r.get("couponPct"),
            "wal": round(wal_f, 2),
            "ytw_pct": round(ytw_f, 2),
            "spread_bps": round(gs_f, 1),
            "treasury_pct": round(ytw_f - gs_f / 100.0, 2),
            "date": asof,
        }))
    if not valid:
        return None
    valid.sort(key=lambda x: x[0])
    return valid[0][1]


def val_on_or_before(series: dict[str, float], target_date: dt.date) -> float | None:
    if not series:
        return None
    cands = [d for d in sorted(series.keys()) if dt.date.fromisoformat(d) <= target_date]
    return series[cands[-1]] if cands else None


def generate_pdf(fred: dict, issuers: dict, hist: dict) -> None:
    C.setup_pdf_style()
    with PdfPages(PDF_PATH) as pdf:
        # ---------------- Page 1: 12 家水平堆疊長條圖 ----------------
        fig1, ax1 = C.new_figure()
        fig1.subplots_adjust(left=0.14, right=0.86, top=0.85, bottom=0.11)

        order = [c for c, *_ in ISSUERS_12]
        order.sort(key=lambda c: (issuers.get(c, {}).get("ytw_pct") is not None, issuers.get(c, {}).get("ytw_pct") or -1), reverse=True)

        y_pos = list(range(len(order)))
        max_x = max([issuers[c]["ytw_pct"] for c in order if issuers.get(c, {}).get("ytw_pct") is not None] + [8.0]) * 1.48
        ax1.set_xlim(0, max_x)

        dates_seen = []
        for i, comp in enumerate(order):
            info = issuers.get(comp) or {}
            ytw = info.get("ytw_pct")
            tr = info.get("treasury_pct")
            sp_bps = info.get("spread_bps")
            if ytw is not None and tr is not None and sp_bps is not None:
                sp_pct = sp_bps / 100.0
                if info.get("date"):
                    dates_seen.append(info["date"])
                ax1.barh(i, tr, color="#64748B", height=0.58)
                bar_col = "#c62828" if sp_bps >= 300 else "#1f5f54"
                ax1.barh(i, sp_pct, left=tr, color=bar_col, height=0.58)
                bond_lbl = info.get("name") or ""
                ax1.text(
                    ytw + 0.18, i,
                    f"{ytw:.2f}%（美債 {tr:.2f}% + 利差 {sp_bps:.0f} bps｜{bond_lbl}）",
                    va="center", ha="left", fontsize=9.5, fontweight="bold", color="#0F172A",
                )
            else:
                reason = info.get("note") or "查無"
                ax1.text(0.2, i, f"【查無】{reason}", va="center", ha="left", fontsize=9.8, color="#64748B")

        ax1.set_yticks(y_pos)
        ax1.set_yticklabels(order, fontsize=11, fontweight="bold")
        ax1.set_ylim(len(order) - 0.35, -0.65)
        ax1.set_xlabel("年化殖利率 YTW（%）＝ 同年期美債基準 ＋ 信用利差")
        ax1.grid(True, axis="x", alpha=0.45)
        legend_handles = [
            Patch(facecolor="#64748B", label="同年期美債基準 (%)"),
            Patch(facecolor="#1f5f54", label="信用利差 <300 bps（深綠）"),
            Patch(facecolor="#c62828", label="高信用利差 ≥300 bps（紅）"),
        ]
        ax1.legend(handles=legend_handles, loc="lower right", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=9.5)
        ax1.spines["top"].set_visible(False)
        ax1.spines["right"].set_visible(False)

        asof = max(dates_seen) if dates_seen else C.today_taipei().isoformat()
        C.add_page_header_footer(
            fig1,
            "美股 AI 公司債信用利差 — Page 1：12 家代表性公募債殖利率拆解",
            f"報價截至 {asof} ｜ 優先選取 5–10 年期美元公募債 ｜ 紅色為高利差（≥300 bps），Super Micro 僅有可轉債標註「查無」",
            "資料來源：BondTerminal（美債基準＝YTW − G-Spread）",
        )
        C.save_chart(pdf, fig1, "credit_p1.png")
        plt.close(fig1)

        # ---------------- Page 2: 上下子圖（高收益級 CoreWeave vs 投資級巨頭） ----------------
        fig2, (ax_top, ax_bot) = C.new_figure(2, 1, gridspec_kw={"height_ratios": [0.9, 1.55], "hspace": 0.38})
        fig2.subplots_adjust(left=0.08, right=0.80, top=0.85, bottom=0.10)

        cw_hist = hist.get("CoreWeave") or {}
        if cw_hist:
            cw_keys = sorted(cw_hist.keys())
            ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in cw_keys]
            vs = [cw_hist[d] for d in cw_keys]
            if len(ds) >= 2:
                ax_top.plot(ds, vs, color="#c62828", linewidth=2.4, marker="o", markersize=5, label="CoreWeave (HY)")
            else:
                ax_top.scatter(ds, vs, color="#c62828", s=95, zorder=5, label="CoreWeave (HY)")
                ax_top.axhline(vs[-1], color="#c62828", linestyle=":", alpha=0.45)
            ax_top.set_ylim(max(0, min(vs) - 1.5), max(vs) + 1.5)
            C.clamp_short_date_xlim(ax_top, ds, right_pad_ratio=0.08)
            ax_top.annotate(
                f"  CoreWeave {vs[-1]:.2f}%（{cw_keys[-1]}）",
                xy=(ds[-1], vs[-1]), xytext=(8, 0), textcoords="offset points",
                va="center", fontsize=10.5, fontweight="bold", color="#c62828",
            )
        ax_top.set_title("高收益級（HY）：CoreWeave 代表性公募債殖利率歷史累積", loc="left", fontsize=12.5)
        ax_top.set_ylabel("YTW (%)")
        ax_top.grid(True, alpha=0.45)
        ax_top.spines["top"].set_visible(False)
        ax_top.spines["right"].set_visible(False)

        ig_list = ["Oracle", "Intel", "Broadcom", "Meta", "NVIDIA", "Amazon", "Alphabet", "Microsoft"]
        ig_all_ds = []
        ig_all_vs = []
        ig_labels = []
        for idx, comp in enumerate(ig_list):
            ch = hist.get(comp) or {}
            if not ch:
                continue
            keys = sorted(ch.keys())
            ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in keys]
            vs = [ch[d] for d in keys]
            ig_all_ds.extend(ds)
            ig_all_vs.extend(vs)
            col = C.PALETTE[idx % len(C.PALETTE)]
            if len(ds) >= 2:
                ax_bot.plot(ds, vs, color=col, linewidth=2.0, marker="o", markersize=4, label=comp)
            else:
                ax_bot.scatter(ds, vs, color=col, s=68, zorder=5, label=comp)
            ig_labels.append({
                "x": ds[-1],
                "y": vs[-1],
                "text": f"  {comp} {vs[-1]:.2f}%",
                "color": col,
            })

        if ig_all_vs:
            span_v = max(ig_all_vs) - min(ig_all_vs)
            pad_v = max(0.35, span_v * 0.14)
            ax_bot.set_ylim(min(ig_all_vs) - pad_v, max(ig_all_vs) + pad_v)
        if ig_all_ds:
            C.clamp_short_date_xlim(ax_bot, ig_all_ds, right_pad_ratio=0.08)
        C.place_right_labels(ax_bot, ig_labels, min_gap_frac=0.085, log_scale=False, fontsize=9.3, x_offset_pts=10)

        ax_bot.set_title("投資級巨頭（IG）：代表性公募債殖利率歷史累積", loc="left", fontsize=12.5)
        ax_bot.set_ylabel("YTW (%)")
        ax_bot.grid(True, alpha=0.45)
        ax_bot.legend(loc="upper right", ncol=2, frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=9)
        ax_bot.spines["top"].set_visible(False)
        ax_bot.spines["right"].set_visible(False)

        C.add_page_header_footer(
            fig2,
            "美股 AI 公司債信用利差 — Page 2：高收益級（CoreWeave）vs 投資級巨頭殖利率",
            "每日累積儲存於 data/ai_market/credit_spreads.json（單日初建僅繪真實觀測點，不補值插值）",
            "資料來源：BondTerminal 發行人公募債即時殖利率",
        )
        C.save_chart(pdf, fig2, "credit_p2.png")
        plt.close(fig2)

        # ---------------- Page 3: 左圖 FRED IG/HY OAS（對數 Y 軸）、右圖美債殖利率曲線 ----------------
        fig3, (ax_l, ax_r) = C.new_figure(1, 2, gridspec_kw={"wspace": 0.25})
        fig3.subplots_adjust(left=0.07, right=0.95, top=0.84, bottom=0.12)

        ig_oas = fred.get("BAMLC0A0CM") or {}
        hy_oas = fred.get("BAMLH0A0HYM2") or {}
        oas_ds = []
        oas_vs = []
        for ser, lbl, col in [
            (hy_oas, "美國高收益債 HY OAS (BAMLH0A0HYM2)", "#c62828"),
            (ig_oas, "美國投資級債 IG OAS (BAMLC0A0CM)", "#1f5f54"),
        ]:
            if not ser:
                continue
            keys = sorted(ser.keys())
            ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in keys]
            vs = [ser[d] * 100.0 for d in keys]
            oas_ds.extend(ds)
            oas_vs.extend(vs)
            ax_l.plot(ds, vs, color=col, linewidth=2.0, label=lbl)
            ax_l.scatter([ds[-1]], [vs[-1]], color=col, s=40, zorder=5)
            ax_l.annotate(
                f" {vs[-1]:.0f} bps\n ({keys[-1][5:]})",
                xy=(ds[-1], vs[-1]), xytext=(5, 0), textcoords="offset points",
                va="center", fontsize=9.3, fontweight="bold", color=col,
            )
        ax_l.set_yscale("log")
        if oas_vs:
            ax_l.set_ylim(min(oas_vs) * 0.85, max(oas_vs) * 1.45)  # 拉高上限避免圖例壓到尖峰
        if oas_ds:
            C.clamp_short_date_xlim(ax_l, oas_ds, right_pad_ratio=0.14)
        C.format_log_axis(ax_l, axis="y", ticks=[50, 75, 100, 150, 200, 300, 400, 500, 600])
        ax_l.set_title("FRED 美國公司債 OAS 利差（對數 Y 軸）", loc="left", fontsize=12.5)
        ax_l.set_ylabel("OAS（bps）")
        ax_l.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))
        ax_l.grid(True, which="major", alpha=0.45)
        ax_l.legend(loc="upper left", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=9.0)
        ax_l.spines["top"].set_visible(False)
        ax_l.spines["right"].set_visible(False)

        tenors = [("2Y", "DGS2"), ("5Y", "DGS5"), ("7Y", "DGS7"), ("10Y", "DGS10"), ("20Y", "DGS20"), ("30Y", "DGS30")]
        dgs10 = fred.get("DGS10") or {}
        if dgs10:
            latest_d = dt.date.fromisoformat(sorted(dgs10.keys())[-1])
            curves = [
                (f"最新（{latest_d:%Y-%m-%d}）", latest_d, "#1f5f54", "-", 2.6),
                ("1 個月前", latest_d - dt.timedelta(days=30), "#1b5f8a", "--", 1.8),
                ("3 個月前", latest_d - dt.timedelta(days=90), "#94A3B8", ":", 1.8),
            ]
            x_idx = list(range(len(tenors)))
            all_y = []
            for lbl, tgt_d, col, ls, lw in curves:
                ys = [val_on_or_before(fred.get(sid) or {}, tgt_d) for _, sid in tenors]
                valid_y = [y for y in ys if y is not None]
                all_y.extend(valid_y)
                if valid_y:
                    ax_r.plot(x_idx, ys, color=col, linestyle=ls, linewidth=lw, marker="o", markersize=5, label=lbl)
                    if ls == "-":
                        for xi, yv in zip(x_idx, ys):
                            if yv is not None:
                                # 2Y 在上方、其餘標在實線下方＋純白底框，完全避開 1M/3M 虛線
                                y_off = 9 if xi == 0 else -16
                                ax_r.annotate(
                                    f"{yv:.2f}%",
                                    xy=(xi, yv), xytext=(0, y_off), textcoords="offset points",
                                    ha="center", va="center", fontsize=9.0, fontweight="bold", color=col,
                                    bbox=dict(boxstyle="round,pad=0.18", facecolor="#FFFFFF", edgecolor="none", alpha=0.88),
                                )
            if all_y:
                span = max(all_y) - min(all_y)
                ax_r.set_ylim(min(all_y) - span * 0.14, max(all_y) + span * 0.12)
            ax_r.set_xticks(x_idx)
            ax_r.set_xticklabels([t[0] for t in tenors])
        ax_r.set_title("美國公債殖利率曲線（2Y–30Y）", loc="left", fontsize=12.5)
        ax_r.set_ylabel("殖利率（%）")
        ax_r.grid(True, alpha=0.45)
        ax_r.legend(loc="lower right", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=9.5)
        ax_r.spines["top"].set_visible(False)
        ax_r.spines["right"].set_visible(False)

        fred_asof = sorted(ig_oas.keys())[-1] if ig_oas else "查無"
        C.add_page_header_footer(
            fig3,
            "美股 AI 公司債信用利差 — Page 3：總經信用基準（FRED IG/HY OAS 與美債曲線）",
            f"FRED 最新資料日：{fred_asof} ｜ 美債殖利率作為個股信用利差拆解基準",
            "資料來源：Federal Reserve Economic Data (FRED) — BAMLC0A0CM, BAMLH0A0HYM2, DGS2–DGS30",
        )
        C.save_chart(pdf, fig3, "credit_p3.png")
        plt.close(fig3)


def main() -> int:
    store = C.load_json(DATA_PATH, default={"fred": {}, "issuers": {}, "issuer_history": {}})
    old_fp = C.data_fingerprint(store)
    fred_store = store.setdefault("fred", {})
    issuer_store = store.setdefault("issuers", {})
    hist_store = store.setdefault("issuer_history", {})

    print("=== [Credit] Fetching FRED CSV series ===", flush=True)
    for sid in FRED_SERIES:
        try:
            ser = fetch_fred_series(sid, start_date="2024-01-01")
            if ser:
                fred_store[sid] = ser
                last_d = sorted(ser.keys())[-1]
                print(f"  {sid:<14}: {len(ser)} pts, latest={ser[last_d]} ({last_d})", flush=True)
        except Exception as e:
            print(f"  [warn] FRED {sid}: {e}", flush=True)

    print("=== [Credit] Fetching BondTerminal 11 issuers ===", flush=True)
    for comp, ticker, slug, tier in ISSUERS_12:
        if not slug:
            issuer_store[comp] = {
                "company": comp, "ticker": ticker, "tier": tier,
                "ytw_pct": None, "treasury_pct": None, "spread_bps": None,
                "date": None, "url": "", "note": "僅有可轉債，無普通公募債",
            }
            continue
        url = f"https://bondterminal.com/issuers/{slug}"
        try:
            html = C.http_get(url, timeout=20)
            rows = extract_bondterminal_rows(html)
            rep = pick_representative_bond(rows)
            if rep:
                rep.update({"company": comp, "ticker": ticker, "tier": tier, "url": url})
                issuer_store[comp] = rep
                d_key = rep.get("date") or C.today_taipei().isoformat()
                hist_store.setdefault(comp, {})[d_key] = rep["ytw_pct"]
                print(f"  {comp:<12}: {rep['name']:<16} YTW={rep['ytw_pct']:.2f}% (T={rep['treasury_pct']:.2f}% + {rep['spread_bps']:.0f}bps) [{d_key}]", flush=True)
            else:
                print(f"  [warn] {comp}: no valid bond rows parsed", flush=True)
        except Exception as e:
            print(f"  [warn] {comp}: {e}", flush=True)

    assets = (
        PDF_PATH,
        os.path.join(C.REPORT_DIR, "credit_p1.png"),
        os.path.join(C.REPORT_DIR, "credit_p2.png"),
        os.path.join(C.REPORT_DIR, "credit_p3.png"),
    )
    if C.data_fingerprint(store) == old_fp and all(os.path.exists(p) for p in assets):
        print("[SKIP] Credit: no data change, keeping existing JSON/PDF/PNG", flush=True)
        return 0

    store["updated_at"] = C.now_taipei_iso()
    C.save_json(DATA_PATH, store)
    generate_pdf(fred_store, issuer_store, hist_store)
    print(f"[OK] Saved {PDF_PATH}", flush=True)

    table_rows = []
    dates_seen = []
    for comp, ticker, slug, tier in ISSUERS_12:
        info = issuer_store.get(comp) or {}
        if info.get("date"):
            dates_seen.append(info["date"])
        table_rows.append({
            "company": comp,
            "ticker": ticker,
            "bond": info.get("name") or "查無",
            "treasury_pct": info.get("treasury_pct"),
            "spread_bps": info.get("spread_bps"),
            "ytw_pct": info.get("ytw_pct"),
            "date": info.get("date") or "查無",
            "url": info.get("url") or "",
            "note": info.get("note") or "",
        })

    ig_ser = fred_store.get("BAMLC0A0CM") or {}
    hy_ser = fred_store.get("BAMLH0A0HYM2") or {}
    dgs10 = fred_store.get("DGS10") or {}
    ig_last = round(ig_ser[sorted(ig_ser)[-1]] * 100, 0) if ig_ser else None
    hy_last = round(hy_ser[sorted(hy_ser)[-1]] * 100, 0) if hy_ser else None
    t10_last = dgs10[sorted(dgs10)[-1]] if dgs10 else None
    cw_info = issuer_store.get("CoreWeave") or {}
    orcl_info = issuer_store.get("Oracle") or {}

    C.update_summary("credit_spread", {
        "title": "美股 AI 公司債信用利差",
        "asof": max(dates_seen) if dates_seen else C.today_taipei().isoformat(),
        "updated_at": store["updated_at"],
        "pdf": "reports/ai_market/credit_spread_report.pdf",
        "charts": [
            {"src": "reports/ai_market/credit_p1.png", "label": "12 家公募債拆解"},
            {"src": "reports/ai_market/credit_p2.png", "label": "高收益 vs 投資級"},
            {"src": "reports/ai_market/credit_p3.png", "label": "FRED 基準與美債曲線"},
        ],
        "highlights": [
            f"總經基準：FRED 美國 IG OAS 為 {ig_last:.0f} bps、HY OAS 為 {hy_last:.0f} bps、10 年期美債殖利率 {t10_last:.2f}%。" if (ig_last and hy_last and t10_last) else "FRED 總經基準資料更新完成。",
            f"個股利差分化明顯：高收益級 CoreWeave 代表債 YTW {cw_info.get('ytw_pct')}%（利差 {cw_info.get('spread_bps')} bps）；Oracle 代表債 YTW {orcl_info.get('ytw_pct')}%（利差 {orcl_info.get('spread_bps')} bps）。" if cw_info.get("ytw_pct") else "已拆解 11 家發行人代表性公募債之美債基準與信用利差。",
            "Super Micro（SMCI）僅發行可轉債、無普通公募債，依真實口徑標註「查無」。",
        ],
        "caveat": "口徑與延遲限制：BondTerminal 債券成交報價與 FRED OAS 通常落後 1–2 個交易日；代表債優先取 5–10 年期美元公募債。",
        "columns": ["公司", "代表債券", "美債基準", "信用利差", "總殖利率 YTW", "報價日"],
        "rows": table_rows,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
