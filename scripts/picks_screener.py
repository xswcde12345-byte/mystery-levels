#!/usr/bin/env python3
"""全市場台股上市櫃「多策略技術選股掃描器」（輸出 data/picks/screener.json）。

供 picks.html「輸入台股代號 → 立即查看符合哪些技術選股法」使用。
涵蓋 32 套公開客觀技術選股法：
- 本站原有 3 套：第一根大陽線、雲聰嚴選、利弗莫爾關鍵點
- X (FinTwit) 熱門大師 6 套：Minervini SEPA 第二階段、VCP 波動收縮、口袋支點 Pocket Pivot、
  Weinstein 第二階段突破、Qullamaggie 高動能整理、海龜 20 日突破
- 台股實戰經典與技術指標 7 套：均線多頭排列、均線糾結帶量突破、布林壓縮突破、
  強勢股量縮回測月線、MACD 黃金交叉、KD 低檔黃金交叉、RSI 強勢動能
- SMC／價格行為 6 套：費波那契回撤、ICT FVG、SMC BOS、SMC CHoCH、需求區、OBV 創高
- 2026-12-30 新增 10 套（X／FinTwit 常見而原本未收錄）：Episodic Pivot 事件跳空轉折、
  O'Neil 杯柄／高窄旗形／平底整理／雙重底／三週緊密、NR7 內包日突破、威科夫彈簧、
  50／200MA 黃金交叉、一目均衡表雲層突破

可直接由 picks_scan.py 傳入既有 store 呼叫（零額外抓檔），亦可獨立執行補產 screener.json。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
from zoneinfo import ZoneInfo

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_FILE = os.path.join(ROOT, "data", "picks", "screener.json")

STRATEGIES: list[dict[str, str]] = [
    # --- 本站原有 ---
    {
        "id": "fbc",
        "name": "第一根大陽線",
        "group": "本站策略",
        "tag": "型態突破",
        "rule": "長期整理（15–30 日箱型振幅 ≤ 30%）後首次放量 ≥ 2 倍且 ≥ 1,000 張，長紅（漲幅 ≥ 5%）收盤突破箱頂。",
    },
    {
        "id": "yc",
        "name": "雲聰嚴選（強勢鎖籌）",
        "group": "本站策略",
        "tag": "強勢鎖籌",
        "rule": "第一根大陽線候選中，當日漲幅 ≥ 9.0%、量比 2.0–5.0 倍（排除爆天量），且台股恐慌指數 ≤ 75。",
    },
    {
        "id": "lm",
        "name": "利弗莫爾關鍵點",
        "group": "本站策略",
        "tag": "創高動能",
        "rule": "收盤創近 120 個交易日新高、成交量 ≥ 20 日均量 1.5 倍（排除漲停與除權息日）。",
    },
    # --- X (FinTwit) 熱門實戰大師 ---
    {
        "id": "minervini",
        "name": "Minervini SEPA 第二階段趨勢模板",
        "group": "X 熱門大師",
        "tag": "主升段",
        "rule": "Mark Minervini 經典 8 條件：收盤 > 50/150/200MA、50 > 150 > 200MA、200MA 上揚、距年低 ≥ +30%、距年高 25% 內且 RS ≥ 70。",
    },
    {
        "id": "vcp",
        "name": "VCP 波動收縮型態（蓄勢待發）",
        "group": "X 熱門大師",
        "tag": "波動收斂",
        "rule": "處於多頭（收盤 > 50MA > 150MA），近 10 日振幅顯著小於近 30 日振幅、近 5 日量縮洗盤，且貼近 60 日高點 12% 內。",
    },
    {
        "id": "pocket_pivot",
        "name": "口袋支點（Pocket Pivot）",
        "group": "X 熱門大師",
        "tag": "機構吃貨",
        "rule": "Gil Morales／歐尼爾體系：收紅 ≥ 1% 且站上 10MA 與 50MA，當日量能大於近 10 日所有收黑日的最大成交量。",
    },
    {
        "id": "weinstein",
        "name": "Weinstein 溫斯坦第二階段突破",
        "group": "X 熱門大師",
        "tag": "長線轉多",
        "rule": "Stan Weinstein 階段分析：站上 150MA（30 週線）且均線走平翻揚，當日放量 ≥ 1.5 倍突破近 20 日高點。",
    },
    {
        "id": "qullamaggie",
        "name": "Qullamaggie 高動能強勢旗形",
        "group": "X 熱門大師",
        "tag": "飆股整理",
        "rule": "X 動能名家 Qullamaggie 邏輯：近 3 個月漲幅全市場前 20%（RS ≥ 80）、站穩 10MA／20MA 且近 5 日高檔窄幅整理（振幅 ≤ 12%）。",
    },
    {
        "id": "turtle",
        "name": "海龜交易 20 日突破",
        "group": "X 熱門大師",
        "tag": "通道突破",
        "rule": "經典 Donchian 20 日通道突破：收盤突破過去 20 個交易日最高價，且量比 ≥ 1.2 倍確認動能。",
    },
    # --- 台股實戰經典與技術指標 ---
    {
        "id": "ma_bull",
        "name": "均線多頭排列（短中長齊揚）",
        "group": "台股經典",
        "tag": "趨勢多頭",
        "rule": "收盤 > 5MA > 10MA > 20MA > 60MA，且月線（20MA）與季線（60MA）同步向上翻揚。",
    },
    {
        "id": "ma_squeeze",
        "name": "均線糾結帶量突破",
        "group": "台股經典",
        "tag": "起漲轉折",
        "rule": "前一日 5／10／20 日均線高度糾結（差距 ≤ 3.5%），當日帶量 ≥ 1.5 倍且收紅 ≥ 2.5% 站上三線。",
    },
    {
        "id": "bb_squeeze",
        "name": "布林通道壓縮突破（BB Squeeze）",
        "group": "台股經典",
        "tag": "波動爆發",
        "rule": "前 5 日布林帶寬收斂至近 60 日最窄區間（前 25%），當日放量 ≥ 1.3 倍收盤突破布林上軌。",
    },
    {
        "id": "pullback_ma20",
        "name": "強勢股量縮回測月線（20MA）",
        "group": "台股經典",
        "tag": "拉回買點",
        "rule": "中期多頭（20MA > 60MA 且 60MA 向上），股價拉回月線附近（−1.5% ～ +3.0%）守穩季線，且當日量縮 < 20 日均量 0.85 倍。",
    },
    {
        "id": "macd_gold",
        "name": "MACD 黃金交叉",
        "group": "技術指標",
        "tag": "動能轉強",
        "rule": "DIF（12,26）於近 2 個交易日內由下往上突破訊號線 MACD（9），柱狀體翻紅且收盤站上月線。",
    },
    {
        "id": "kd_gold",
        "name": "KD 低檔黃金交叉",
        "group": "技術指標",
        "tag": "超賣反彈",
        "rule": "9 日 KD 指標於低檔（K ≤ 35）出現 K 值由下往上穿過 D 值，且當日收紅止跌。",
    },
    {
        "id": "rsi_strong",
        "name": "RSI 強勢多頭動能",
        "group": "技術指標",
        "tag": "動能健康",
        "rule": "14 日 RSI 介於 55 ～ 75（多方主導且尚未極端過熱），收盤站上月線且近 5 日維持正報酬。",
    },
    # --- SMC／價格行為（Price Action） ---
    {
        "id": "fib_pullback",
        "name": "費波那契黃金回撤支撐（0.382–0.618）",
        "group": "價格行為",
        "tag": "黃金回檔",
        "rule": "近 40 日由波段低點上漲 ≥ 15% 後回檔至 0.382–0.618 黃金分割支撐區，仍守在季線之上且當日收紅止跌。",
    },
    {
        "id": "fvg_bull",
        "name": "多頭公允價值缺口（ICT FVG）",
        "group": "價格行為",
        "tag": "機構失衡",
        "rule": "近 5 日內形成多頭 FVG（第 3 根低點 > 第 1 根高點，缺口 ≥ 1%），目前收盤穩守缺口下緣且量能大於月均量。",
    },
    {
        "id": "bos_bull",
        "name": "多頭結構突破（SMC BOS）",
        "group": "價格行為",
        "tag": "趨勢延續",
        "rule": "中期多頭（收盤 > 50MA 且近期波段低點墊高），當日放量（≥ 1.1 倍）收盤有效突破前 15–40 日波段高點。",
    },
    {
        "id": "choch_bull",
        "name": "空翻多結構反轉（SMC CHoCH）",
        "group": "價格行為",
        "tag": "底部轉折",
        "rule": "先前處於空頭（近 20 日曾破季線並創 40 日低點），當日帶量（≥ 1.3 倍）收盤突破前一個下降波段高點，出現多空轉折。",
    },
    {
        "id": "demand_zone",
        "name": "回測機構需求區止跌（Demand Zone）",
        "group": "價格行為",
        "tag": "需求支撐",
        "rule": "前 10–45 日曾出現長紅急漲（≥ +5% 且放量 ≥ 2 倍）留下起漲需求區，回測區間未破下緣且當日收紅止跌。",
    },
    {
        "id": "obv_high",
        "name": "OBV 能量潮率先創高（量價分析）",
        "group": "價格行為",
        "tag": "量先價行",
        "rule": "累積能量潮（OBV）創近 60 日新高顯示籌碼持續淨流入，收盤站上月線且正乖離 ≤ 10% 尚未過熱。",
    },
    # --- 2026-12-30 新增：X／FinTwit 常見型態 ---
    {
        "id": "episodic_pivot",
        "name": "Episodic Pivot 事件跳空轉折",
        "group": "X 熱門大師",
        "tag": "事件重估",
        "rule": "Stockbee／Qullamaggie 核心法（台股漲跌幅適配）：前 3 個月被忽略（漲幅 ≤ 20%），當日跳空開高 ≥ 4%、收漲 ≥ 7% 且收在日內高檔區，量能 ≥ 20 日均量 3 倍。",
    },
    {
        "id": "cup_handle",
        "name": "杯柄型態突破（Cup with Handle）",
        "group": "O'Neil 型態",
        "tag": "經典底型",
        "rule": "歐尼爾經典：90 日內形成深度 12–35% 的 U 型杯底，右側回到杯緣附近後淺幅整理成柄，當日帶量 ≥ 1.4 倍收盤突破柄部高點。",
    },
    {
        "id": "high_tight_flag",
        "name": "高窄旗形（High Tight Flag）",
        "group": "O'Neil 型態",
        "tag": "飆股旗形",
        "rule": "歐尼爾最強型態：40 個交易日內漲幅 ≥ 80% 後，近 8–25 日僅回檔 8–25% 且量縮窄幅整理，守穩月線之上蓄勢。",
    },
    {
        "id": "flat_base",
        "name": "平底整理突破前夕（Flat Base）",
        "group": "O'Neil 型態",
        "tag": "平台蓄勢",
        "rule": "先前上漲 ≥ 20% 後，近 25 日在深度 ≤ 15% 的平台橫盤、量能萎縮，收盤貼近平台高點 5% 內，處於突破前夕。",
    },
    {
        "id": "double_bottom",
        "name": "雙重底 W 底突破頸線",
        "group": "O'Neil 型態",
        "tag": "底部反轉",
        "rule": "70 日內兩度探底，第二隻腳與第一隻腳相差 −5%～+3%（略破前低洗盤），當日帶量 ≥ 1.3 倍收盤突破兩底之間的頸線高點。",
    },
    {
        "id": "three_weeks_tight",
        "name": "三週緊密整理（3 Weeks Tight）",
        "group": "O'Neil 型態",
        "tag": "籌碼安定",
        "rule": "強勢上漲 ≥ 15% 後，連續三週週收盤彼此差距 ≤ 1.5% 且量縮，顯示賣壓枯竭、籌碼安定，守穩月線之上。",
    },
    {
        "id": "nr7_inside",
        "name": "NR7 窄幅內包日突破",
        "group": "價格行為",
        "tag": "波動爆發",
        "rule": "Crabel 經典：前一日振幅為近 7 日最窄且為內包日（高低點皆在前日範圍內），處於多頭（站上 50MA），當日收盤突破該窄幅日高點。",
    },
    {
        "id": "wyckoff_spring",
        "name": "威科夫彈簧（Wyckoff Spring）",
        "group": "價格行為",
        "tag": "假跌破收回",
        "rule": "45 日整理區間下緣近 3 日被短暫跌破（洗出停損）後，當日帶量 ≥ 1.2 倍收盤站回區間內，假跌破真收回。",
    },
    {
        "id": "golden_cross",
        "name": "黃金交叉（50MA 上穿 200MA）",
        "group": "技術指標",
        "tag": "長線轉多",
        "rule": "近 5 個交易日內 50 日均線由下往上穿越 200 日均線，收盤站上 50MA 且年線走平翻揚，長線趨勢轉多。",
    },
    {
        "id": "ichimoku_cloud",
        "name": "一目均衡表雲層突破",
        "group": "技術指標",
        "tag": "雲上多頭",
        "rule": "轉換線（9 日）站上基準線（26 日），當日收盤突破雲層上緣（先行帶 A／B 較高者）且高於 26 日前收盤（遲行帶確認）。",
    },
]


def _ema(arr: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(arr, dtype=float)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def _rsi14(c: np.ndarray) -> float | None:
    if len(c) < 15:
        return None
    diff = np.diff(c[-30:])
    gains = np.where(diff > 0, diff, 0.0)
    losses = np.where(diff < 0, -diff, 0.0)
    avg_g = float(gains[:14].mean())
    avg_l = float(losses[:14].mean())
    for g, l in zip(gains[14:], losses[14:]):
        avg_g = (avg_g * 13.0 + float(g)) / 14.0
        avg_l = (avg_l * 13.0 + float(l)) / 14.0
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100.0 - 100.0 / (1.0 + rs)


def _kd9(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> tuple[float, float, float, float] | None:
    n = len(c)
    if n < 12:
        return None
    start = max(0, n - 45)
    hs, ls, cs = h[start:], l[start:], c[start:]
    k, d = 50.0, 50.0
    pk, pd = 50.0, 50.0
    for i in range(8, len(cs)):
        hi9 = float(np.max(hs[i - 8:i + 1]))
        lo9 = float(np.min(ls[i - 8:i + 1]))
        rsv = 50.0 if hi9 <= lo9 else (float(cs[i]) - lo9) / (hi9 - lo9) * 100.0
        pk, pd = k, d
        k = (2.0 / 3.0) * k + (1.0 / 3.0) * rsv
        d = (2.0 / 3.0) * d + (1.0 / 3.0) * k
    return k, d, pk, pd


def _compute_rs_ranks(store: dict, last_idx: int) -> dict[str, int]:
    """依近 63/126/189/252 日加權報酬計算全市場相對強度（RS 1~99 百分位）。"""
    scores: list[tuple[str, float]] = []
    for code, a in store.items():
        c = a["c"]
        cl = c[last_idx]
        if not (cl == cl and cl > 0):
            continue
        # 允許資料長度不足 252 日的新股，依可用區間加權
        weights = [(63, 0.40), (126, 0.20), (189, 0.20), (252, 0.20)]
        num_sum, w_sum = 0.0, 0.0
        for lb, w in weights:
            if last_idx - lb >= 0:
                p0 = c[last_idx - lb]
                if p0 == p0 and p0 > 0:
                    num_sum += (cl / p0 - 1.0) * w
                    w_sum += w
        if w_sum > 0:
            scores.append((code, num_sum / w_sum))
    scores.sort(key=lambda x: x[1])
    total = len(scores)
    if total <= 1:
        return {c: 50 for c, _ in scores}
    return {c: max(1, min(99, int(round(1 + 98 * i / (total - 1))))) for i, (c, _) in enumerate(scores)}


def build_screener(
    store: dict,
    dates: list[str],
    fbc_codes: set[str],
    yc_codes: set[str],
    lm_codes: set[str],
    out_file: str = OUT_FILE,
    extra: dict | None = None,
    allow_prev_close: bool = False,
) -> dict:
    last_idx = len(dates) - 1
    last_date_iso = f"{dates[-1][:4]}-{dates[-1][4:6]}-{dates[-1][6:]}"
    rs_ranks = _compute_rs_ranks(store, last_idx)

    stocks: dict[str, list] = {}
    strat_counts: dict[str, int] = {s["id"]: 0 for s in STRATEGIES}

    for code, a in sorted(store.items()):
        c_raw, o_raw, h_raw, l_raw, v_raw = a["c"], a["o"], a["h"], a["l"], a["v"]
        valid = np.isfinite(c_raw) & (c_raw > 0) & np.isfinite(h_raw) & np.isfinite(l_raw) & np.isfinite(o_raw) & np.isfinite(v_raw)
        if not valid[last_idx]:
            if not allow_prev_close or not (last_idx >= 1 and valid[last_idx - 1]):
                continue
        c = c_raw[valid]
        o = o_raw[valid]
        h = h_raw[valid]
        l = l_raw[valid]
        v = v_raw[valid]
        n = len(c)
        if n < 2:
            continue

        cl = float(c[-1])
        prev_c = float(c[-2])
        pct = (cl / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
        vol_today = float(v[-1])
        lots = int(round(vol_today / 1000.0))
        v20 = float(v[-21:-1].mean()) if n >= 21 else float(v[:-1].mean())
        vx = (vol_today / v20) if v20 > 0 else 0.0
        rs = rs_ranks.get(code, 50)

        matched: list[str] = []

        # 1-3: 本站原有選股法（直接對齊官方結果）
        if code in fbc_codes:
            matched.append("fbc")
        if code in yc_codes:
            matched.append("yc")
        if code in lm_codes:
            matched.append("lm")

        # 常用均線
        ma5 = float(c[-5:].mean()) if n >= 5 else math.nan
        ma10 = float(c[-10:].mean()) if n >= 10 else math.nan
        ma20 = float(c[-20:].mean()) if n >= 20 else math.nan
        ma50 = float(c[-50:].mean()) if n >= 50 else math.nan
        ma60 = float(c[-60:].mean()) if n >= 60 else math.nan
        ma150 = float(c[-150:].mean()) if n >= 150 else math.nan
        ma200 = float(c[-200:].mean()) if n >= 200 else math.nan

        ma20_prev = float(c[-21:-1].mean()) if n >= 21 else math.nan
        ma60_prev = float(c[-61:-1].mean()) if n >= 61 else math.nan
        ma150_prev20 = float(c[-170:-20].mean()) if n >= 170 else math.nan
        ma200_prev20 = float(c[-220:-20].mean()) if n >= 220 else math.nan

        # 4: Minervini SEPA 第二階段趨勢模板
        if n >= 220 and not math.isnan(ma200_prev20):
            hi250 = float(h[-min(n, 250):].max())
            lo250 = float(l[-min(n, 250):].min())
            if (
                cl > ma50 and cl > ma150 and cl > ma200
                and ma50 > ma150 > ma200
                and ma200 > ma200_prev20
                and lo250 > 0 and cl >= lo250 * 1.30
                and hi250 > 0 and cl >= hi250 * 0.75
                and rs >= 70
            ):
                matched.append("minervini")

        # 5: VCP 波動收縮型態
        if n >= 150 and cl > ma50 and ma50 > ma150:
            amp10 = (float(h[-10:].max()) / float(l[-10:].min()) - 1.0) if float(l[-10:].min()) > 0 else 9.9
            amp30 = (float(h[-30:].max()) / float(l[-30:].min()) - 1.0) if float(l[-30:].min()) > 0 else 9.9
            v5 = float(v[-5:].mean())
            v50 = float(v[-50:].mean())
            hi60 = float(h[-60:].max())
            if (
                amp30 > 0 and amp10 < amp30 * 0.65 and amp10 <= 0.14
                and v50 > 0 and v5 < v50 * 0.85
                and hi60 > 0 and cl >= hi60 * 0.88
                and v50 >= 150_000  # 至少 150 張流動性
            ):
                matched.append("vcp")

        # 6: 口袋支點（Pocket Pivot）
        if n >= 55 and pct >= 1.0 and cl > ma10 and cl > ma50 and v20 >= 150_000:
            down_vols = [float(v[i]) for i in range(n - 11, n - 1) if c[i] < c[i - 1]]
            max_down_v = max(down_vols) if down_vols else 0.0
            if max_down_v > 0 and vol_today > max_down_v and cl <= ma10 * 1.08:
                matched.append("pocket_pivot")

        # 7: Weinstein 溫斯坦第二階段突破
        if n >= 170 and not math.isnan(ma150_prev20) and v20 >= 150_000:
            hi20_prev = float(h[-21:-1].max())
            if (
                cl > ma150 and ma150 >= ma150_prev20 * 0.995
                and cl > hi20_prev and vx >= 1.5 and pct >= 1.5
            ):
                matched.append("weinstein")

        # 8: Qullamaggie 高動能強勢旗形
        if n >= 65 and rs >= 80 and cl > ma10 and cl > ma20 and ma10 >= ma20 * 0.99 and v20 >= 200_000:
            amp5 = (float(h[-5:].max()) / float(l[-5:].min()) - 1.0) if float(l[-5:].min()) > 0 else 9.9
            if amp5 <= 0.12:
                matched.append("qullamaggie")

        # 9: 海龜交易 20 日突破（Donchian 20）
        if n >= 21 and v20 >= 150_000:
            hi20_prev = float(h[-21:-1].max())
            if cl > hi20_prev and vx >= 1.2 and pct > 0:
                matched.append("turtle")

        # 10: 均線多頭排列（短中長齊揚）
        if n >= 61 and cl > ma5 > ma10 > ma20 > ma60 and ma20 > ma20_prev and ma60 > ma60_prev:
            matched.append("ma_bull")

        # 11: 均線糾結帶量突破
        if n >= 22 and v20 >= 150_000:
            p5 = float(c[-6:-1].mean())
            p10 = float(c[-11:-1].mean())
            p20 = float(c[-21:-1].mean())
            spread = (max(p5, p10, p20) - min(p5, p10, p20)) / min(p5, p10, p20) if min(p5, p10, p20) > 0 else 1.0
            if spread <= 0.035 and cl > ma5 and cl > ma10 and cl > ma20 and pct >= 2.5 and vx >= 1.5:
                matched.append("ma_squeeze")

        # 12: 布林通道壓縮突破（BB Squeeze）
        if n >= 80 and v20 >= 150_000:
            bws = []
            for k in range(n - 60, n):
                seg = c[k - 19:k + 1]
                m = float(seg.mean())
                if m > 0:
                    bws.append(4.0 * float(seg.std()) / m)
            if len(bws) >= 30:
                q25 = float(np.percentile(bws[:-1], 25))
                recent_min_bw = min(bws[-6:-1])
                seg_now = c[-20:]
                upper_now = float(seg_now.mean()) + 2.0 * float(seg_now.std())
                if recent_min_bw <= q25 and cl > upper_now and vx >= 1.3 and pct > 0:
                    matched.append("bb_squeeze")

        # 13: 強勢股量縮回測月線（20MA 支撐）
        if n >= 61 and ma20 > ma60 and ma60 > ma60_prev and cl >= ma60 and v20 >= 150_000:
            dist20 = (cl / ma20 - 1.0) * 100.0
            if -1.5 <= dist20 <= 3.0 and float(l[-1]) <= ma20 * 1.015 and vx < 0.85:
                matched.append("pullback_ma20")

        # 14: MACD 黃金交叉
        if n >= 40 and cl > ma20 and v20 >= 100_000:
            sub = c[-80:] if n >= 80 else c
            dif = _ema(sub, 12) - _ema(sub, 26)
            sig = _ema(dif, 9)
            hist = dif - sig
            if len(hist) >= 3 and hist[-1] > 0 and (hist[-2] <= 0 or hist[-3] <= 0):
                matched.append("macd_gold")

        # 15: KD 低檔黃金交叉
        if n >= 20 and pct > 0 and v20 >= 100_000:
            kd = _kd9(h, l, c)
            if kd is not None:
                k_now, d_now, k_prev, d_prev = kd
                if k_prev <= d_prev and k_now > d_now and k_now <= 35.0:
                    matched.append("kd_gold")

        # 16: RSI 強勢多頭動能
        if n >= 30 and cl > ma20 and cl > float(c[-6]) and v20 >= 150_000:
            rsi = _rsi14(c)
            if rsi is not None and 55.0 <= rsi <= 75.0:
                matched.append("rsi_strong")

        # 17: 費波那契黃金回撤支撐（0.382–0.618）
        if n >= 60 and cl > ma60 and v20 >= 150_000:
            w_l = l[-40:]
            w_h = h[-40:]
            idx_lo = int(np.argmin(w_l))
            idx_hi = int(np.argmax(w_h))
            sw_lo = float(w_l[idx_lo])
            sw_hi = float(w_h[idx_hi])
            if idx_lo < idx_hi < 37 and sw_lo > 0 and sw_hi / sw_lo - 1.0 >= 0.15:
                retrace = (sw_hi - cl) / (sw_hi - sw_lo)
                body_up = cl >= float(o[-1]) or pct > 0
                if 0.35 <= retrace <= 0.65 and body_up:
                    matched.append("fib_pullback")

        # 18: 多頭公允價值缺口（ICT FVG）
        if n >= 25 and v20 >= 150_000 and vol_today >= v20:
            found_fvg = False
            for k in range(n - 5, n):
                if k >= 2 and h[k - 2] > 0:
                    gap = (float(l[k]) - float(h[k - 2])) / float(h[k - 2])
                    if gap >= 0.01 and cl >= float(h[k - 2]) and float(c[k - 1]) > float(o[k - 1]):
                        found_fvg = True
                        break
            if found_fvg:
                matched.append("fvg_bull")

        # 19: 多頭結構突破（SMC BOS）
        if n >= 55 and cl > ma50 and v20 >= 150_000 and vx >= 1.1 and pct > 0:
            prev_hi = float(h[-40:-5].max())
            prev_c_max = float(c[-5:-1].max())
            hl_ok = float(l[-15:].min()) >= float(l[-40:-15].min()) * 0.99
            if hl_ok and prev_c_max <= prev_hi and cl > prev_hi:
                matched.append("bos_bull")

        # 20: 空翻多結構反轉（SMC CHoCH）
        if n >= 65 and v20 >= 150_000 and vx >= 1.3 and pct >= 1.5:
            was_below_ma60 = bool((c[-21:-1] < ma60).any())
            lo40 = float(l[-40:-1].min())
            recent_lo_idx = int(np.argmin(l[-25:-1]))  # 近 24 日內出現波段低點
            recent_lo = float(l[-25:-1][recent_lo_idx])
            if was_below_ma60 and recent_lo <= lo40 * 1.02:
                # 尋找低點前的下降波段高點（Lower High）
                lh_seg = h[-35:-5]
                lh = float(lh_seg.max()) if len(lh_seg) else math.inf
                if cl > lh and float(c[-2]) <= lh:
                    matched.append("choch_bull")

        # 21: 回測機構需求區止跌（Demand Zone）
        if n >= 50 and v20 >= 150_000 and (cl >= float(o[-1]) or pct > 0):
            in_dz = False
            for k in range(n - 45, n - 9):
                if k >= 21 and c[k - 1] > 0:
                    k_pct = (float(c[k]) / float(c[k - 1]) - 1.0) * 100.0
                    k_v20 = float(v[k - 20:k].mean())
                    if k_pct >= 5.0 and k_v20 > 0 and float(v[k]) >= k_v20 * 2.0:
                        dz_lo = float(min(o[k], l[k]))
                        dz_hi = float(max(o[k], c[k - 1])) * 1.02
                        if dz_lo * 0.985 <= float(l[-1]) <= dz_hi and cl >= dz_lo:
                            in_dz = True
                            break
            if in_dz:
                matched.append("demand_zone")

        # 22: OBV 能量潮率先創高（量價分析）
        if n >= 65 and cl > ma20 and cl <= ma20 * 1.10 and v20 >= 150_000:
            sub_c = c[-65:]
            sub_v = v[-65:]
            dc = np.diff(sub_c)
            signed_v = np.where(dc > 0, sub_v[1:], np.where(dc < 0, -sub_v[1:], 0.0))
            obv = np.cumsum(signed_v)
            if len(obv) >= 60 and obv[-1] > float(obv[-60:-1].max()):
                matched.append("obv_high")

        # 23: Episodic Pivot 事件跳空轉折（Stockbee／Qullamaggie，台股適配）
        if n >= 65 and v20 >= 100_000:
            prior_gain = float(c[-2]) / float(c[-62]) - 1.0 if float(c[-62]) > 0 else 9.9
            gap = float(o[-1]) / prev_c - 1.0 if prev_c > 0 else 0.0
            day_rng = float(h[-1] - l[-1])
            close_pos = (cl - float(l[-1])) / day_rng if day_rng > 0 else 0.0
            if prior_gain <= 0.20 and gap >= 0.04 and pct >= 7.0 and vx >= 3.0 and close_pos >= 0.75:
                matched.append("episodic_pivot")

        # 24: 杯柄型態突破（O'Neil Cup with Handle）
        if n >= 120 and v20 >= 150_000 and cl > ma50 and vx >= 1.4 and pct > 0:
            rim = float(h[-90:-10].max())
            cup_lo = float(l[-75:-10].min())
            depth = 1.0 - cup_lo / rim if rim > 0 else 0.0
            handle_hi = float(h[-11:-1].max())
            handle_lo = float(l[-11:-1].min())
            right_hi = float(c[-16:-1].max())
            if (
                0.12 <= depth <= 0.35 and right_hi >= rim * 0.92
                and handle_lo >= rim * 0.86 and cl > handle_hi and cl >= rim * 0.97
            ):
                matched.append("cup_handle")

        # 25: 高窄旗形（O'Neil High Tight Flag）
        if n >= 70 and v20 >= 150_000 and cl > ma20:
            seg_h = h[-30:]
            pk_i = int(np.argmax(seg_h))
            pk = float(seg_h[pk_i])
            pk_abs = n - 30 + pk_i
            if 8 <= n - 1 - pk_abs <= 25 and pk_abs >= 40:
                base_lo = float(l[pk_abs - 40:pk_abs + 1].min())
                pull = 1.0 - cl / pk if pk > 0 else 1.0
                amp10 = float(h[-10:].max()) / float(l[-10:].min()) - 1.0 if float(l[-10:].min()) > 0 else 9.9
                v5 = float(v[-5:].mean())
                v50 = float(v[-50:].mean())
                if (
                    base_lo > 0 and pk / base_lo - 1.0 >= 0.80
                    and 0.08 <= pull <= 0.25 and amp10 <= 0.16 and v5 < v50
                ):
                    matched.append("high_tight_flag")

        # 26: 平底整理突破前夕（O'Neil Flat Base）
        if n >= 95 and v20 >= 150_000 and cl > ma50:
            base_hi = float(h[-26:-1].max())
            base_lo = float(l[-26:-1].min())
            prior_lo = float(l[-90:-26].min())
            depth = 1.0 - base_lo / base_hi if base_hi > 0 else 1.0
            v5 = float(v[-5:].mean())
            v50 = float(v[-50:].mean())
            if (
                prior_lo > 0 and base_hi / prior_lo - 1.0 >= 0.20 and depth <= 0.15
                and base_hi * 0.95 <= cl <= base_hi * 1.03 and v5 < v50 * 0.9
            ):
                matched.append("flat_base")

        # 27: 雙重底 W 底突破頸線
        if n >= 75 and v20 >= 150_000 and vx >= 1.3 and pct > 0:
            lo1 = float(l[-70:-25].min())
            lo2 = float(l[-25:-2].min())
            neck = float(h[-45:-5].max())
            if (
                lo1 > 0 and -0.05 <= lo2 / lo1 - 1.0 <= 0.03
                and neck >= lo1 * 1.12 and cl > neck and prev_c <= neck * 1.02
            ):
                matched.append("double_bottom")

        # 28: NR7 窄幅內包日突破（Crabel）
        if n >= 60 and v20 >= 150_000 and cl > ma50 and pct > 0:
            rngs = h[-8:-1] - l[-8:-1]
            if (
                rngs[-1] == rngs.min()
                and float(h[-2]) < float(h[-3]) and float(l[-2]) > float(l[-3])
                and cl > float(h[-2])
            ):
                matched.append("nr7_inside")

        # 29: 威科夫彈簧（Wyckoff Spring）
        if n >= 55 and v20 >= 150_000 and pct > 0 and vx >= 1.2:
            sup = float(l[-45:-4].min())
            dip = float(l[-3:].min())
            range_top = float(h[-45:-4].max())
            if (
                sup > 0 and range_top / sup <= 1.30
                and dip < sup * 0.995 and dip >= sup * 0.94
                and cl > sup * 1.01 and prev_c <= sup * 1.01
            ):
                matched.append("wyckoff_spring")

        # 30: 黃金交叉（50MA 上穿 200MA）
        if n >= 220 and v20 >= 150_000 and cl > ma50 and not math.isnan(ma200_prev20):
            crossed = False
            for back in range(5):
                end = n - back
                if float(c[end - 50:end].mean()) > float(c[end - 200:end].mean()) and \
                        float(c[end - 51:end - 1].mean()) <= float(c[end - 201:end - 1].mean()):
                    crossed = True
                    break
            if crossed and ma200 >= ma200_prev20 * 0.995:
                matched.append("golden_cross")

        # 31: 一目均衡表雲層突破
        if n >= 90 and v20 >= 150_000 and pct > 0:
            def _cloud_top(end: int) -> float:
                i = end - 26
                tenkan_i = (float(h[i - 8:i + 1].max()) + float(l[i - 8:i + 1].min())) / 2.0
                kijun_i = (float(h[i - 25:i + 1].max()) + float(l[i - 25:i + 1].min())) / 2.0
                senkou_a = (tenkan_i + kijun_i) / 2.0
                senkou_b = (float(h[i - 51:i + 1].max()) + float(l[i - 51:i + 1].min())) / 2.0
                return max(senkou_a, senkou_b)

            tenkan = (float(h[-9:].max()) + float(l[-9:].min())) / 2.0
            kijun = (float(h[-26:].max()) + float(l[-26:].min())) / 2.0
            if (
                tenkan > kijun and cl > _cloud_top(n)
                and prev_c <= _cloud_top(n - 1) * 1.005 and cl > float(c[-26])
            ):
                matched.append("ichimoku_cloud")

        # 32: 三週緊密整理（3 Weeks Tight）
        if n >= 70 and v20 >= 150_000 and cl > ma20:
            weekly = [float(c[-1]), float(c[-6]), float(c[-11]), float(c[-16])]
            changes = [abs(weekly[i] / weekly[i + 1] - 1.0) for i in range(3)]
            prior_gain = float(c[-16]) / float(c[-66]) - 1.0 if float(c[-66]) > 0 else 0.0
            v5 = float(v[-5:].mean())
            v50 = float(v[-50:].mean())
            if max(changes) <= 0.015 and prior_gain >= 0.15 and v5 < v50:
                matched.append("three_weeks_tight")

        for sid in matched:
            strat_counts[sid] += 1

        # 精簡格式：[name, exch, close, pct, lots, vx, rs, matched_ids]
        stocks[code] = [
            a["name"],
            a["exch"],
            round(cl, 2),
            round(pct, 2),
            lots,
            round(vx, 1),
            rs,
            matched,
        ]

    payload = {
        "date": last_date_iso,
        "updated": dt.datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds"),
        "total": len(stocks),
        "strategies": [dict(s, count=strat_counts[s["id"]]) for s in STRATEGIES],
        "stocks": stocks,
    }
    if extra:
        payload.update(extra)
    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    return payload


def main() -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picks_lib as L  # noqa: E402

    today = dt.datetime.now(ZoneInfo("Asia/Taipei")).date()
    L.load_seed()
    if "--no-fetch" not in sys.argv:
        L.update_days(today)
    dates = [d for d in L.cached_dates() if (L.load_day(d) or {}).get("tpok")]
    if len(dates) < 60:
        print(f"screener: only {len(dates)} cached days, abort", flush=True)
        return 1
    store = L.build_store(dates)
    last_iso = f"{dates[-1][:4]}-{dates[-1][4:6]}-{dates[-1][6:]}"

    # 讀取當日既有網站策略命中清單
    fbc_codes: set[str] = set()
    yc_codes: set[str] = set()
    lm_codes: set[str] = set()
    try:
        yf = os.path.join(L.OUT, f"y{last_iso[:4]}.json")
        if os.path.exists(yf):
            day_rows = json.load(open(yf, encoding="utf-8")).get(last_iso) or []
            fbc_codes = {r["c"] for r in day_rows}
            yc_codes = {r["c"] for r in day_rows if r.get("yc")}
    except Exception:
        pass
    try:
        lmf = os.path.join(L.OUT, "livermore.json")
        if os.path.exists(lmf):
            lmj = json.load(open(lmf, encoding="utf-8"))
            if lmj.get("date") == last_iso:
                lm_codes = {r["c"] for r in (lmj.get("rows") or [])}
    except Exception:
        pass

    payload = build_screener(store, dates, fbc_codes, yc_codes, lm_codes)
    print(f"[screener] {payload['date']} total={payload['total']} stocks -> {OUT_FILE}", flush=True)
    for s in payload["strategies"]:
        print(f"  - {s['id']:14s} ({s['group']}): {s['count']:4d} 檔 | {s['name']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
