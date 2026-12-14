#!/usr/bin/env python3
"""AI 市場追蹤共用工具：繁體中文向量 PDF 字體設定、HTTP 抓取與摘要 JSON 讀寫。"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm

TZ = ZoneInfo("Asia/Taipei")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(ROOT, "data", "ai_market")
REPORT_DIR = os.path.join(ROOT, "reports", "ai_market")
SUMMARY_PATH = os.path.join(DATA_DIR, "latest_summary.json")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(REPORT_DIR, exist_ok=True)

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


def setup_pdf_style() -> str:
    """強制嵌入繁體中文 TrueType 字體（Type 42）並設定純白橫向高對比風格。"""
    global _FONT_INIT
    if _FONT_INIT:
        return plt.rcParams.get("font.sans-serif", ["DejaVu Sans"])[0]

    candidates = [
        # Linux (GitHub Actions fonts-noto-cjk)
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Regular.otf",
        # Windows 本機（優先使用靜態正黑體，避免 Variable Font 筆畫過細）
        r"C:\Windows\Fonts\msjh.ttc",
        r"C:\Windows\Fonts\NotoSansTC-VF.ttf",
        r"C:\Windows\Fonts\mingliu.ttc",
    ]
    chosen_name = None
    for p in candidates:
        if os.path.exists(p):
            try:
                fm.fontManager.addfont(p)
                prop = fm.FontProperties(fname=p)
                chosen_name = prop.get_name()
                break
            except Exception:
                continue

    if not chosen_name:
        for f in fm.fontManager.ttflist:
            if any(k in f.name for k in ("Noto Sans CJK TC", "Noto Sans TC", "Microsoft JhengHei")):
                chosen_name = f.name
                break

    plt.rcParams.update({
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "font.family": "sans-serif",
        "font.sans-serif": ([chosen_name] if chosen_name else []) + [
            "Noto Sans CJK TC", "Noto Sans TC", "Microsoft JhengHei", "DejaVu Sans"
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
    return chosen_name or "DejaVu Sans"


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
