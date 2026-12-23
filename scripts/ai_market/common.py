#!/usr/bin/env python3
"""AI 市場追蹤共用工具：繁體中文靜態 TrueType 字體設定、防重疊標註、HTTP 抓取與摘要 JSON 讀寫。"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time
import urllib.request
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
from matplotlib.ticker import FixedLocator, FuncFormatter, NullFormatter

TZ = ZoneInfo("Asia/Taipei")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(ROOT, "data", "ai_market")
REPORT_DIR = os.path.join(ROOT, "reports", "ai_market")
SUMMARY_PATH = os.path.join(DATA_DIR, "latest_summary.json")
FONT_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "ai_market_fonts")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(REPORT_DIR, exist_ok=True)

NOTO_TC_VF_URL = "https://raw.githubusercontent.com/google/fonts/main/ofl/notosanstc/NotoSansTC%5Bwght%5D.ttf"

PALETTE = [
    "#1f5f54",  # 深綠主色
    "#c62828",  # 紅
    "#1b5f8a",  # 藍
    "#d97706",  # 琥珀橘
    "#7c3aed",  # 紫
    "#0f766e",  # 青綠
    "#be185d",  # 莓紅
    "#475569",  # 岩灰
]

_FONT_INIT = False


def _ensure_static_noto_tc() -> tuple[str, str] | None:
    """確保本機快取有靜態 TrueType 版 NotoSansTC-Regular.ttf 與 NotoSansTC-Bold.ttf。
    避免 Linux NotoSansCJK.ttc（OpenType CFF + 日文字形）與 Windows Variable Font（預設 Thin）問題。
    """
    os.makedirs(FONT_CACHE_DIR, exist_ok=True)
    reg_path = os.path.join(FONT_CACHE_DIR, "NotoSansTC-Regular.ttf")
    bold_path = os.path.join(FONT_CACHE_DIR, "NotoSansTC-Bold.ttf")
    if os.path.exists(reg_path) and os.path.exists(bold_path):
        if os.path.getsize(reg_path) > 1_000_000 and os.path.getsize(bold_path) > 1_000_000:
            return reg_path, bold_path

    # 若系統已有 Windows NotoSansTC-VF.ttf 就直接拿來切靜態字重，否則從 Google Fonts 官方倉庫下載一次
    vf_candidates = [
        r"C:\Windows\Fonts\NotoSansTC-VF.ttf",
        os.path.join(FONT_CACHE_DIR, "NotoSansTC-VF.ttf"),
    ]
    vf_path = next((p for p in vf_candidates if os.path.exists(p) and os.path.getsize(p) > 1_000_000), None)
    if not vf_path:
        vf_path = os.path.join(FONT_CACHE_DIR, "NotoSansTC-VF.ttf")
        try:
            req = urllib.request.Request(
                NOTO_TC_VF_URL,
                headers={"User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"},
            )
            with urllib.request.urlopen(req, timeout=45) as resp, open(vf_path, "wb") as out:
                out.write(resp.read())
        except Exception:
            return None

    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont

        def _make_static(weight: int, subfamily: str, full_name: str, ps_name: str, out_path: str):
            f = TTFont(vf_path)
            inst = instantiateVariableFont(f, {"wght": weight}, inplace=False)
            for rec in inst["name"].names:
                if rec.nameID in (1, 16):
                    rec.string = "Noto Sans TC".encode(rec.getEncoding())
                elif rec.nameID in (2, 17):
                    rec.string = subfamily.encode(rec.getEncoding())
                elif rec.nameID == 4:
                    rec.string = full_name.encode(rec.getEncoding())
                elif rec.nameID == 6:
                    rec.string = ps_name.encode(rec.getEncoding())
            inst["OS/2"].usWeightClass = weight
            inst.save(out_path)

        _make_static(400, "Regular", "Noto Sans TC Regular", "NotoSansTC-Regular", reg_path)
        _make_static(700, "Bold", "Noto Sans TC Bold", "NotoSansTC-Bold", bold_path)
        return reg_path, bold_path
    except Exception:
        return None


def setup_pdf_style() -> str:
    """強制嵌入繁體中文靜態 TrueType 字體（Type 42）並設定純白橫向高對比風格。"""
    global _FONT_INIT
    if _FONT_INIT:
        return plt.rcParams.get("font.sans-serif", ["Noto Sans TC"])[0]

    chosen_name = None
    static_pair = _ensure_static_noto_tc()
    if static_pair:
        reg_path, bold_path = static_pair
        fm.fontManager.addfont(reg_path)
        fm.fontManager.addfont(bold_path)
        chosen_name = "Noto Sans TC"
    else:
        for p in (r"C:\Windows\Fonts\msjh.ttc", r"C:\Windows\Fonts\mingliu.ttc"):
            if os.path.exists(p):
                try:
                    fm.fontManager.addfont(p)
                    chosen_name = fm.FontProperties(fname=p).get_name()
                    break
                except Exception:
                    continue

    plt.rcParams.update({
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "text.parse_math": False,  # 避免 $ 價格觸發 mathtext 誤切 DejaVuSans
        "font.family": "sans-serif",
        "font.sans-serif": ([chosen_name] if chosen_name else []) + [
            "Noto Sans TC", "Microsoft JhengHei", "DejaVu Sans"
        ],
        "axes.unicode_minus": False,
        "figure.facecolor": "#FFFFFF",
        "axes.facecolor": "#FFFFFF",
        "savefig.facecolor": "#FFFFFF",
        "axes.edgecolor": "#CBD5E1",
        "axes.linewidth": 0.9,
        "grid.color": "#E2E8F0",
        "grid.linestyle": "--",
        "grid.linewidth": 0.7,
        "font.size": 11,
        "axes.titlesize": 14,
        "axes.titleweight": "bold",
        "axes.labelsize": 11.5,
        "xtick.labelsize": 10,
        "ytick.labelsize": 10,
        "legend.fontsize": 10,
    })
    _FONT_INIT = True
    return chosen_name or "Noto Sans TC"


def format_log_axis(ax, axis: str = "y", ticks: list[float] | None = None) -> None:
    """將對數座標軸改為直覺整數刻度，徹底移除 4×10² 科學記號。"""
    ax_obj = ax.yaxis if axis == "y" else ax.xaxis
    if ticks:
        lo, hi = ax.get_ylim() if axis == "y" else ax.get_xlim()
        vis = [t for t in ticks if lo * 0.95 <= t <= hi * 1.05]
        if vis:
            ax_obj.set_major_locator(FixedLocator(vis))
    ax_obj.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
    ax_obj.set_minor_formatter(NullFormatter())


def clamp_short_date_xlim(ax, dates: list[dt.datetime], right_pad_ratio: float = 0.08) -> None:
    """若累積天數少於 5 天，收斂 X 軸到最新日期前後各 7 天，避免 matplotlib 拉出 4 年空白軸。"""
    if not dates:
        return
    dmin, dmax = min(dates), max(dates)
    span_days = (dmax - dmin).days
    if span_days < 5:
        ax.set_xlim(dmin - dt.timedelta(days=7), dmax + dt.timedelta(days=10))
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=3))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
    elif right_pad_ratio > 0:
        pad = dt.timedelta(days=max(2, int(span_days * right_pad_ratio)))
        ax.set_xlim(dmin - dt.timedelta(days=max(1, int(span_days * 0.02))), dmax + pad)


def place_right_labels(
    ax,
    items: list[dict],
    min_gap_frac: float = 0.055,
    log_scale: bool = False,
    fontsize: float = 9.5,
    x_offset_pts: float = 8.0,
) -> None:
    """在曲線最右側自動防重疊標註標籤；若相鄰過近則上下錯開並畫出細導引線。
    每個 item 含 {"x": datetime/float, "y": float, "text": str, "color": str}。
    """
    if not items:
        return
    ylo, yhi = ax.get_ylim()
    if log_scale:
        to_u = lambda v: math.log10(max(v, 1e-9))
        from_u = lambda u: 10 ** u
    else:
        to_u = lambda v: float(v)
        from_u = lambda u: u

    u_lo, u_hi = to_u(ylo), to_u(yhi)
    u_span = max(u_hi - u_lo, 1e-6)
    min_gap = u_span * min_gap_frac

    ordered = sorted(items, key=lambda it: to_u(it["y"]))
    us = [to_u(it["y"]) for it in ordered]

    # 雙向推開演算法：確保任意相鄰標籤間距 >= min_gap，同時盡量留在圖框內
    for _ in range(12):
        moved = False
        for i in range(1, len(us)):
            if us[i] - us[i - 1] < min_gap:
                mid = (us[i] + us[i - 1]) / 2.0
                us[i - 1] = mid - min_gap / 2.0
                us[i] = mid + min_gap / 2.0
                moved = True
        if us[0] < u_lo + u_span * 0.02:
            shift = (u_lo + u_span * 0.02) - us[0]
            us = [u + shift for u in us]
        if us[-1] > u_hi - u_span * 0.02:
            shift = us[-1] - (u_hi - u_span * 0.02)
            us = [u - shift for u in us]
        if not moved:
            break

    # 若最後仍超出上下界，順勢微調 ylim 讓標籤不跑出圖框
    new_u_lo = min(u_lo, us[0] - u_span * 0.04)
    new_u_hi = max(u_hi, us[-1] + u_span * 0.04)
    if new_u_lo < u_lo or new_u_hi > u_hi:
        ax.set_ylim(from_u(new_u_lo), from_u(new_u_hi))

    for it, u_adj in zip(ordered, us):
        y_orig = it["y"]
        y_adj = from_u(u_adj)
        shifted = abs(to_u(y_orig) - u_adj) > u_span * 0.012
        arrowprops = (
            dict(arrowstyle="-", color=it["color"], lw=0.8, alpha=0.65)
            if shifted
            else None
        )
        ax.annotate(
            it["text"],
            xy=(it["x"], y_orig),
            xytext=(x_offset_pts, 0) if not shifted else (x_offset_pts + 4, 0),
            textcoords="offset points",
            xycoords="data",
            va="center",
            ha="left",
            fontsize=fontsize,
            fontweight="bold",
            color=it["color"],
            clip_on=False,
        ) if not shifted else ax.annotate(
            it["text"],
            xy=(it["x"], y_orig),
            xytext=(it["x"], y_adj),
            va="center",
            ha="left",
            fontsize=fontsize,
            fontweight="bold",
            color=it["color"],
            arrowprops=arrowprops,
            clip_on=False,
        )


def new_figure(nrows=1, ncols=1, **kwargs):
    setup_pdf_style()
    kwargs.setdefault("figsize", (13.5, 8.0))
    kwargs.setdefault("facecolor", "#FFFFFF")
    fig, axes = plt.subplots(nrows, ncols, **kwargs)
    return fig, axes


def add_page_header_footer(fig, title: str, subtitle: str, footer_note: str):
    fig.text(0.04, 0.962, title, fontsize=17, fontweight="bold", color="#0F172A", ha="left", va="top")
    fig.text(0.04, 0.922, subtitle, fontsize=10.5, color="#475569", ha="left", va="top")
    fig.text(
        0.04, 0.018,
        f"{footer_note} ｜ 僅供資訊參考，非投資建議",
        fontsize=9.2, color="#64748B", ha="left", va="bottom",
    )
    now_str = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M 台北時間")
    fig.text(0.96, 0.018, f"產出時間：{now_str}", fontsize=9.2, color="#64748B", ha="right", va="bottom")


def http_get(url: str, headers: dict | None = None, timeout: int = 25, retries: int = 3) -> str:
    """使用 curl_cffi 模擬 Chrome 抓取公開網頁/API，失敗自動重試。"""
    from curl_cffi import requests as creq

    last_err = None
    for attempt in range(retries):
        try:
            r = creq.get(url, headers=headers or {}, impersonate="chrome", timeout=timeout)
            if r.status_code == 200:
                return r.text
            last_err = RuntimeError(f"HTTP {r.status_code} for {url}")
        except Exception as e:
            last_err = e
        time.sleep(1.2 * (attempt + 1))
    raise last_err


def load_json(path: str, default=None):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {} if default is None else default


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def data_fingerprint(obj: dict) -> str:
    """排除時間戳欄位後序列化，用於判斷追蹤資料是否真有變動。"""
    clean = {k: v for k, v in (obj or {}).items() if k not in ("updated_at", "last_checked_at")}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def update_summary(module_key: str, module_payload: dict) -> dict:
    """更新 data/ai_market/latest_summary.json 中指定模組的內容，保留其他模組資料。"""
    doc = load_json(SUMMARY_PATH, default={})
    if not isinstance(doc, dict):
        doc = {}
    doc["updated_at"] = dt.datetime.now(TZ).isoformat(timespec="seconds")
    modules = doc.setdefault("modules", {})
    modules[module_key] = module_payload
    save_json(SUMMARY_PATH, doc)
    return doc


def today_taipei() -> dt.date:
    return dt.datetime.now(TZ).date()


def now_taipei_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec="seconds")


def save_chart(pdf, fig, png_name: str, dpi: int = 180) -> str:
    """同時寫入向量 PDF 頁面與高解析度網頁內嵌 PNG 圖表。"""
    pdf.savefig(fig)
    out_path = os.path.join(REPORT_DIR, png_name)
    fig.savefig(out_path, dpi=dpi, facecolor="#FFFFFF", edgecolor="none")
    return out_path
