#!/usr/bin/env python3
"""模組三：NVIDIA GPU 算力租賃價格追蹤（平日台北 10:00 更新）。
- 實際成交價指數（Ornn OCPI，免 Key API）：H100 SXM、H200、B200、B300。
- 公開牌價並列參考（不與 Ornn 混比）：GetDeploying weekly.csv。
- 2 頁橫向向量 PDF：
  Page 1：2x2 獨立 Y 軸子圖（標示 10/31 與上月底垂直虛線、單日收斂日期軸、缺漏日不插值）
  Page 2：左圖公開隨選牌價對照（min / median / max）、右圖公開牌價近 12 週變動對比（右側留白防裁切）
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import sys

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

DATA_PATH = os.path.join(C.DATA_DIR, "gpu_prices.json")
PDF_PATH = os.path.join(C.REPORT_DIR, "gpu_price_report.pdf")

ORNN_GPUS = [
    ("H100 SXM", "H100%20SXM", "nvidia-h100"),
    ("H200",     "H200",       "nvidia-h200"),
    ("B200",     "B200",       "nvidia-b200"),
    ("B300",     "B300",       "nvidia-b300"),
]


def fetch_ornn_live(encoded_name: str) -> tuple[str | None, float | None]:
    url = f"https://api.ornnai.com/api/gpu/{encoded_name}"
    txt = C.http_get(url, timeout=20)
    j = json.loads(txt)
    data = j.get("data") or {}
    val = data.get("index_value")
    ts = str(data.get("last_updated") or "")[:10]
    if val is None or not ts:
        return None, None
    return ts, round(float(val), 4)


def fetch_ornn_h100_history() -> dict[str, float]:
    txt = C.http_get("https://api.ornnai.com/api/h100-history", timeout=20)
    j = json.loads(txt)
    out: dict[str, float] = {}
    for row in j.get("data") or []:
        ts = str(row.get("timestamp") or "")[:10]
        val = row.get("index_value")
        if ts and val is not None:
            out[ts] = round(float(val), 4)
    return dict(sorted(out.items()))


def fetch_getdeploying_weekly() -> dict[str, list[dict]]:
    txt = C.http_get("https://getdeploying.com/dataset/gpu-prices/weekly.csv", timeout=25)
    target_slugs = {slug for _, _, slug in ORNN_GPUS}
    by_slug: dict[str, dict[str, dict]] = {s: {} for s in target_slugs}

    reader = csv.DictReader(io.StringIO(txt))
    for row in reader:
        slug = (row.get("gpu_slug") or "").strip()
        if slug not in target_slugs:
            continue
        btype = (row.get("billing_type") or "").strip().upper()
        res_m = (row.get("reservation_months") or "").strip()
        d = (row.get("date") or "").strip()
        if not d:
            continue
        try:
            rec = {
                "date": d,
                "billing_type": btype,
                "reservation_months": res_m,
                "min": float(row["min_price"]) if row.get("min_price") else None,
                "median": float(row["median_price"]) if row.get("median_price") else None,
                "max": float(row["max_price"]) if row.get("max_price") else None,
                "provider_median": float(row["provider_median_price"]) if row.get("provider_median_price") else None,
                "providers": int(row["provider_count"]) if row.get("provider_count") else 0,
            }
        except Exception:
            continue

        prev = by_slug[slug].get(d)

        def prio(r):
            if r["billing_type"] == "ON_DEMAND":
                return 0
            if r["billing_type"] == "RESERVATION" and r["reservation_months"] == "1":
                return 1
            return 2

        if prev is None or prio(rec) < prio(prev):
            by_slug[slug][d] = rec

    return {slug: [by_slug[slug][d] for d in sorted(by_slug[slug].keys())] for slug in target_slugs}


def pct_vs_date(series: dict[str, float], ref_date: dt.date, exact_or_before: bool = True) -> float | None:
    if not series:
        return None
    dates = sorted(series.keys())
    last_v = series[dates[-1]]
    if exact_or_before:
        cands = [d for d in dates if dt.date.fromisoformat(d) <= ref_date]
    else:
        cands = [d for d in dates if dt.date.fromisoformat(d) < ref_date]
    if not cands:
        return None
    ref_v = series[cands[-1]]
    if ref_v <= 0:
        return None
    return round((last_v / ref_v - 1.0) * 100.0, 2)


def compute_changes(series: dict[str, float]) -> dict:
    if not series:
        return {"latest": None, "date": None, "chg_1d": None, "chg_1w": None, "chg_mtd": None, "chg_oct31": None}
    dates = sorted(series.keys())
    last_d_str = dates[-1]
    last_d = dt.date.fromisoformat(last_d_str)
    last_v = series[last_d_str]

    chg_1d = None
    if len(dates) >= 2:
        prev_d = dt.date.fromisoformat(dates[-2])
        if (last_d - prev_d).days <= 4 and series[dates[-2]] > 0:
            chg_1d = round((last_v / series[dates[-2]] - 1.0) * 100.0, 2)

    chg_1w = pct_vs_date(series, last_d - dt.timedelta(days=7))
    prev_month_end = last_d.replace(day=1) - dt.timedelta(days=1)
    chg_mtd = pct_vs_date(series, prev_month_end)

    oct31 = dt.date(last_d.year, 10, 31)
    if oct31 > last_d:
        oct31 = dt.date(last_d.year - 1, 10, 31)
    chg_oct31 = pct_vs_date(series, oct31)

    return {
        "latest": round(last_v, 2),
        "date": last_d_str,
        "chg_1d": chg_1d,
        "chg_1w": chg_1w,
        "chg_mtd": chg_mtd,
        "chg_oct31": chg_oct31,
    }


def generate_pdf(ornn_hist: dict, gd_data: dict) -> None:
    C.setup_pdf_style()
    with PdfPages(PDF_PATH) as pdf:
        # ---------------- Page 1: 2x2 獨立 Y 軸子圖（Ornn OCPI 實際成交價指數） ----------------
        fig1, axes = C.new_figure(2, 2, gridspec_kw={"hspace": 0.36, "wspace": 0.24})
        fig1.subplots_adjust(left=0.07, right=0.94, top=0.85, bottom=0.10)

        today = C.today_taipei()
        prev_m_end = today.replace(day=1) - dt.timedelta(days=1)
        oct31 = dt.date(today.year, 10, 31)
        if oct31 > today:
            oct31 = dt.date(today.year - 1, 10, 31)

        latest_dates = []
        for idx, (gpu_name, _, _) in enumerate(ORNN_GPUS):
            ax = axes[idx // 2][idx % 2]
            ser = ornn_hist.get(gpu_name) or {}
            col = C.PALETTE[idx % len(C.PALETTE)]
            if ser:
                ds_str = sorted(ser.keys())
                ds = [dt.datetime.strptime(d, "%Y-%m-%d") for d in ds_str]
                vs = [ser[d] for d in ds_str]
                latest_dates.append(ds_str[-1])

                seg_x, seg_y = [ds[0]], [vs[0]]
                for k in range(1, len(ds)):
                    if (ds[k] - ds[k - 1]).days > 3:
                        if len(seg_x) >= 2:
                            ax.plot(seg_x, seg_y, color=col, linewidth=2.2)
                        else:
                            ax.scatter(seg_x, seg_y, color=col, s=55, zorder=5)
                        seg_x, seg_y = [ds[k]], [vs[k]]
                    else:
                        seg_x.append(ds[k])
                        seg_y.append(vs[k])
                if len(seg_x) >= 2:
                    ax.plot(seg_x, seg_y, color=col, linewidth=2.2)
                else:
                    ax.scatter(seg_x, seg_y, color=col, s=80, zorder=5)

                ax.scatter([ds[-1]], [vs[-1]], color=col, s=55, zorder=6)
                ax.annotate(
                    f" ${vs[-1]:.2f}/hr\n ({ds_str[-1][5:]})",
                    xy=(ds[-1], vs[-1]), xytext=(6, 0), textcoords="offset points",
                    va="center", fontsize=9.8, fontweight="bold", color=col,
                )

                if len(ds) == 1:
                    ax.set_ylim(max(0, vs[0] * 0.8), vs[0] * 1.2)
                    ax.text(0.03, 0.08, "註：公開 API 僅提供當日即時價，自即日起每日累積（不插值）", transform=ax.transAxes, fontsize=8.6, color="#64748B")

                C.clamp_short_date_xlim(ax, ds, right_pad_ratio=0.14)
                if (max(ds) - min(ds)).days >= 5:
                    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))

                if ds[0].date() <= oct31 <= ds[-1].date():
                    ax.axvline(dt.datetime(oct31.year, oct31.month, oct31.day), color="#d97706", linestyle="--", linewidth=1.2, alpha=0.8)
                    ax.text(dt.datetime(oct31.year, oct31.month, oct31.day), ax.get_ylim()[1], " 10/31", color="#d97706", fontsize=8.5, va="top")
                if ds[0].date() <= prev_m_end <= ds[-1].date():
                    ax.axvline(dt.datetime(prev_m_end.year, prev_m_end.month, prev_m_end.day), color="#64748B", linestyle=":", linewidth=1.2, alpha=0.8)
                    ax.text(dt.datetime(prev_m_end.year, prev_m_end.month, prev_m_end.day), ax.get_ylim()[1], f" {prev_m_end:%m/%d}", color="#64748B", fontsize=8.5, va="top")
            else:
                ax.text(0.5, 0.5, "查無資料", transform=ax.transAxes, ha="center", va="center", fontsize=12, color="#64748B")

            ax.set_title(f"{gpu_name}（Ornn OCPI 實際成交指數）", loc="left", fontsize=12)
            ax.set_ylabel("USD / GPU-hr")
            ax.grid(True, alpha=0.45)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)

        asof = max(latest_dates) if latest_dates else "查無"
        C.add_page_header_footer(
            fig1,
            "NVIDIA GPU 算力租賃價格 — Page 1：Ornn OCPI 實際成交價指數（2×2 獨立 Y 軸）",
            f"資料截至 {asof} ｜ 垂直虛線標示 10/31 基準與上月底 ｜ 缺漏日嚴格不插值",
            "資料來源：Ornn OCPI API（api.ornnai.com）",
        )
        C.save_chart(pdf, fig1, "gpu_p1.png")
        plt.close(fig1)

        # ---------------- Page 2: 公開隨選牌價對照（不與 Ornn 混比） ----------------
        fig2, (ax_l, ax_r) = C.new_figure(1, 2, gridspec_kw={"wspace": 0.24})
        fig2.subplots_adjust(left=0.075, right=0.87, top=0.84, bottom=0.14)

        labels, meds, mins, maxs, gd_dates = [], [], [], [], []
        for gpu_name, _, slug in ORNN_GPUS:
            recs = gd_data.get(slug) or []
            if recs:
                last = recs[-1]
                labels.append(f"{gpu_name}\n({last['providers']}家)")
                meds.append(last["median"] or 0)
                mins.append(last["min"] or 0)
                maxs.append(last["max"] or 0)
                gd_dates.append(last["date"])
            else:
                labels.append(f"{gpu_name}\n(查無)")
                meds.append(0)
                mins.append(0)
                maxs.append(0)

        x = list(range(len(labels)))
        ax_l.bar(x, meds, color="#1b5f8a", width=0.52, alpha=0.88, label="公開牌價中位數")
        for xi, mn, md, mx in zip(x, mins, meds, maxs):
            if md > 0:
                ax_l.plot([xi, xi], [mn, mx], color="#0F172A", linewidth=1.8, zorder=5)
                ax_l.scatter([xi, xi], [mn, mx], color="#0F172A", s=26, zorder=6)
                ax_l.text(xi, mx + 0.30, f"中位 ${md:.2f}\n(${mn:.2f}–${mx:.2f})", ha="center", va="bottom", fontsize=9.0, fontweight="bold", color="#0F172A")
            else:
                ax_l.text(xi, 0.3, "查無", ha="center", va="bottom", fontsize=10, color="#64748B")
        ax_l.set_xticks(x)
        ax_l.set_xticklabels(labels)
        ax_l.set_ylabel("公開隨選牌價（USD / GPU-hr）")
        ax_l.set_ylim(0, max(maxs + [10]) * 1.25)
        ax_l.set_title("GetDeploying 最新公開牌價區間（獨立口徑）", loc="left", fontsize=12)
        ax_l.grid(True, axis="y", alpha=0.45)
        ax_l.spines["top"].set_visible(False)
        ax_l.spines["right"].set_visible(False)

        r_all_ds = []
        r_label_items = []
        for idx, (gpu_name, _, slug) in enumerate(ORNN_GPUS):
            recs = (gd_data.get(slug) or [])[-12:]
            if not recs:
                continue
            ds = [dt.datetime.strptime(r["date"], "%Y-%m-%d") for r in recs if r.get("median") is not None]
            vs = [r["median"] for r in recs if r.get("median") is not None]
            if not ds:
                continue
            r_all_ds.extend(ds)
            col = C.PALETTE[idx % len(C.PALETTE)]
            ax_r.plot(ds, vs, color=col, linewidth=2.1, marker="o", markersize=4.5, label=gpu_name)
            r_label_items.append({
                "x": ds[-1],
                "y": vs[-1],
                "text": f"  {gpu_name} ${vs[-1]:.2f}",
                "color": col,
            })

        if r_all_ds:
            C.clamp_short_date_xlim(ax_r, r_all_ds, right_pad_ratio=0.06)
        C.place_right_labels(ax_r, r_label_items, min_gap_frac=0.06, log_scale=False, fontsize=9.3)

        ax_r.set_title("公開牌價中位數近 12 週變動（調價前後對比）", loc="left", fontsize=12)
        ax_r.set_ylabel("USD / GPU-hr")
        ax_r.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
        ax_r.grid(True, alpha=0.45)
        ax_r.legend(loc="upper left", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=9.2)
        ax_r.spines["top"].set_visible(False)
        ax_r.spines["right"].set_visible(False)

        gd_asof = max(gd_dates) if gd_dates else "查無"
        C.add_page_header_footer(
            fig2,
            "NVIDIA GPU 算力租賃價格 — Page 2：公開牌價並列對照（不與 Ornn 成交指數混比）",
            f"GetDeploying 週報資料截至 {gd_asof} ｜ 涵蓋 Crusoe / Nebius / Lambda 等雲商公開隨選／短約牌價",
            "資料來源：GetDeploying weekly.csv（getdeploying.com）",
        )
        C.save_chart(pdf, fig2, "gpu_p2.png")
        plt.close(fig2)


def main() -> int:
    store = C.load_json(DATA_PATH, default={"ornn_history": {}, "getdeploying": {}})
    old_fp = C.data_fingerprint(store)
    ornn_hist = store.setdefault("ornn_history", {})

    print("=== [GPU] Fetching Ornn OCPI live & H100 history ===", flush=True)
    try:
        h100_ser = fetch_ornn_h100_history()
        merged_h100 = {**(ornn_hist.get("H100 SXM") or {}), **h100_ser}
        ornn_hist["H100 SXM"] = dict(sorted(merged_h100.items()))
        print(f"  H100 history: {len(ornn_hist['H100 SXM'])} pts", flush=True)
    except Exception as e:
        print(f"  [warn] h100-history: {e}", flush=True)

    for gpu_name, enc, _ in ORNN_GPUS:
        try:
            d_str, val = fetch_ornn_live(enc)
            if d_str and val is not None:
                ser = ornn_hist.setdefault(gpu_name, {})
                ser[d_str] = val
                ornn_hist[gpu_name] = dict(sorted(ser.items()))
                print(f"  Ornn {gpu_name:<8}: ${val:.2f}/hr ({d_str})", flush=True)
        except Exception as e:
            print(f"  [warn] Ornn {gpu_name}: {e}", flush=True)

    print("=== [GPU] Fetching GetDeploying weekly.csv ===", flush=True)
    try:
        gd_data = fetch_getdeploying_weekly()
        store["getdeploying"] = gd_data
        for gpu_name, _, slug in ORNN_GPUS:
            recs = gd_data.get(slug) or []
            if recs:
                r = recs[-1]
                print(f"  GD {gpu_name:<8}: median=${r['median']:.2f} ({r['min']:.2f}-{r['max']:.2f}, {r['providers']} providers) [{r['date']}]", flush=True)
    except Exception as e:
        print(f"  [warn] GetDeploying: {e}", flush=True)
        gd_data = store.get("getdeploying") or {}

    assets = (PDF_PATH, os.path.join(C.REPORT_DIR, "gpu_p1.png"), os.path.join(C.REPORT_DIR, "gpu_p2.png"))
    if C.data_fingerprint(store) == old_fp and all(os.path.exists(p) for p in assets):
        print("[SKIP] GPU: no data change, keeping existing JSON/PDF/PNG", flush=True)
        return 0

    store["updated_at"] = C.now_taipei_iso()
    C.save_json(DATA_PATH, store)
    generate_pdf(ornn_hist, gd_data)
    print(f"[OK] Saved {PDF_PATH}", flush=True)

    table_rows = []
    dates_seen = []
    for gpu_name, _, slug in ORNN_GPUS:
        ch = compute_changes(ornn_hist.get(gpu_name) or {})
        if ch["date"]:
            dates_seen.append(ch["date"])
        gd_recs = gd_data.get(slug) or []
        gd_med = round(gd_recs[-1]["median"], 2) if gd_recs and gd_recs[-1].get("median") is not None else None
        gd_date = gd_recs[-1]["date"] if gd_recs else "查無"
        table_rows.append({
            "gpu": gpu_name,
            "ornn_usd": ch["latest"],
            "ornn_date": ch["date"] or "查無",
            "chg_1d": ch["chg_1d"],
            "chg_1w": ch["chg_1w"],
            "chg_mtd": ch["chg_mtd"],
            "chg_oct31": ch["chg_oct31"],
            "gd_median_usd": gd_med,
            "gd_date": gd_date,
        })

    h100_r = table_rows[0]
    b300_r = table_rows[3]
    C.update_summary("gpu_price", {
        "title": "NVIDIA GPU 算力租賃價格",
        "asof": max(dates_seen) if dates_seen else C.today_taipei().isoformat(),
        "updated_at": store["updated_at"],
        "pdf": "reports/ai_market/gpu_price_report.pdf",
        "charts": [
            {"src": "reports/ai_market/gpu_p1.png", "label": "Ornn 實際成交指數"},
            {"src": "reports/ai_market/gpu_p2.png", "label": "雲商公開牌價對照"},
        ],
        "highlights": [
            f"Ornn OCPI 實際成交指數：H100 SXM ${h100_r['ornn_usd']}/hr（1W {h100_r['chg_1w']}%、較 10/31 {h100_r['chg_oct31']}%），世代旗艦 B300 ${b300_r['ornn_usd']}/hr。" if h100_r["ornn_usd"] else "Ornn OCPI 即時價更新完成。",
            "H200 / B200 / B300 公開 API 僅提供即時價，本系統自建每日累積序列於 gpu_prices.json，缺漏日嚴格不插值。",
            "Page 2 並列 GetDeploying 週報公開牌價（涵蓋 Crusoe / Nebius / Lambda 等雲商），與 Ornn 實際成交口徑分開呈現不混比。",
        ],
        "caveat": "口徑與延遲限制：Ornn OCPI 為實際成交加權指數（日更新），GetDeploying 為雲商公開牌價（週更新），兩者口徑不同僅並列對照。",
        "columns": ["GPU 型號", "Ornn 成交價", "1D", "1W", "MTD", "較 10/31", "公開牌價中位"],
        "rows": table_rows,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
