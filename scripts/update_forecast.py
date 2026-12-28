#!/usr/bin/env python3
"""股市未來預測（雙層自我進化＋多因子外生訊號，純 CPU 免費架構）：
每日盤後預測台股加權（^TWII）、納斯達克（^IXIC）、標普 500（^GSPC）、費城半導體（^SOX）
未來 5 個交易日 80% 機率波動區間（P10 下緣 / P50 中位數 / P90 上緣），
輸出至 data/forecast.json，並以 data/forecast_history.json 滾動記帳最近 90 個交易日。

架構（四檔各自獨立演化，0 付費 API、純 CPU）：
- 外生增強資料（全部免費，單項失敗自動降級不中斷）：
  1. 隱含波動與期限結構：^VIX、^VIX3M（VIX/VIX3M 倒掛壓力）、^VXN（科技／半導體波動錨定）
  2. 跨市場領先與總經：^TNX（美債 10Y 5 日變動）、DX-Y.NYB（美元指數）、TWD=X（台幣匯率）、TSM（台積電 ADR）
  3. 倉庫既有獨家指標：市場恐慌度（data/fear/*.json）、期交所台指期三大法人與選擇權 P/C Ratio（data/taifex/chips.json）、
     美股選擇權 Gamma Flip 區間（data/gamma/latest.json）、美債 10Y-2Y 利差（data/yield_inversion.json）
- 第一層（Online Ensemble 三模型賽馬）：
  1. kronos：NeoQuasar/Kronos-small（24.7M，20 次採樣固定種子）
  2. momentum_vol：EWMA 動能 ＋ HAR-RV（5/20/60 日多尺度波動）＋ 隱含波動與 Gamma/VIX 期限結構錨定
  3. mean_revert：20 日均線乖離溫和均值回歸 ＋ HAR-RV 與隱含波動混合
  初始權重 0.50 / 0.30 / 0.20；滿 10 筆有效對答案後依近 20 筆誤差（MAE + 80% pinball loss）
  指數加權更新，精確投影至單一模型權重 [0.10, 0.75]。
- 第二層（輕量多因子 Ridge 殘差糾錯 ＋ 共形區間寬度自調）：
  - 滿 20 筆啟動純 numpy Ridge 迴歸（L2=12.0 防過擬合），結合價量＋跨市場＋恐慌／籌碼／Gamma 特徵
    修正中位數偏移，單日修正嚴格封頂在現價 ±1.5%。
  - 滿 10 筆啟動共形區間自調（近 30 筆有效樣本落入率 <75% 乘 1.05 上限 1.8，>85% 乘 0.95 下限 0.5）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tw_calendar  # noqa: E402
import us_calendar  # noqa: E402

DEFAULT_OUT = os.path.join(ROOT, "data", "forecast.json")
DEFAULT_HIST = os.path.join(ROOT, "data", "forecast_history.json")
TPE = ZoneInfo("Asia/Taipei")
NYC = ZoneInfo("America/New_York")

TOKENIZER_ID = "NeoQuasar/Kronos-Tokenizer-base"
MODEL_ID = "NeoQuasar/Kronos-small"
MODEL_LABEL = "Kronos-small (24.7M, 20x) + Multi-Factor Ensemble"

MAX_CONTEXT = 512
LOOKBACK = 400
MIN_BARS = 250
HISTORY_DAYS = 30
PRED_LEN = 5
SAMPLE_COUNT = 20
SAMPLE_CHUNK = 10
TEMPERATURE = 1.0
TOP_P = 0.9

MODEL_KEYS = ("kronos", "momentum_vol", "mean_revert")
MODEL_DISPLAY = {
    "kronos": "Kronos",
    "momentum_vol": "動能波動",
    "mean_revert": "均值回歸",
}
DEFAULT_WEIGHTS = {"kronos": 0.50, "momentum_vol": 0.30, "mean_revert": 0.20}
WEIGHT_MIN = 0.10
WEIGHT_MAX = 0.75

LEDGER_MAX_DAYS = 90
WARMUP_SAMPLES = 10
RIDGE_MIN_SAMPLES = 20
WEIGHT_EVAL_WINDOW = 20
CONFORMAL_EVAL_WINDOW = 30
SCALE_MIN = 0.5
SCALE_MAX = 1.8
BIAS_CAP_REL = 0.015  # ±1.5%
Z_80 = 1.2815515655446004

TARGETS = [
    ("TWII", "台股加權", "^TWII", tw_calendar, "pt"),
    ("IXIC", "納斯達克", "^IXIC", us_calendar, "pt"),
    ("GSPC", "標普 500", "^GSPC", us_calendar, "pt"),
    ("SOX", "費城半導體", "^SOX", us_calendar, "pt"),
    ("TNX", "美債 10Y 殖利率", "^TNX", us_calendar, "%"),
    ("TLT", "20年美債 ETF", "TLT", us_calendar, "$"),
]

EXO_TICKERS = {
    "vix": "^VIX",
    "vix3m": "^VIX3M",
    "vxn": "^VXN",
    "move": "^MOVE",
    "tnx": "^TNX",
    "dxy": "DX-Y.NYB",
    "twd": "TWD=X",
    "tsm": "TSM",
}

RIDGE_FEATURE_KEYS = (
    "ret5",
    "vol20",
    "bias20",
    "iv_ratio",
    "vix_term",
    "tnx_chg5",
    "dxy_chg5",
    "fear_norm",
    "lead_ret5",
    "flow_sig",
)


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)
    log(f"WARN: {msg}")


def next_trading_days(last_date_iso: str, cal_mod, n: int = PRED_LEN) -> list[dt.date]:
    d = dt.date.fromisoformat(last_date_iso)
    out: list[dt.date] = []
    for _ in range(n):
        d = cal_mod.next_trading_day(d)
        out.append(d)
    return out


# ---------------- Market data & exogenous signal fetch ----------------
def fetch_ohlcv_yahoo_http(symbol: str, days: int = 800, min_rows: int = MIN_BARS) -> list[dict]:
    """純標準庫備援：從 Yahoo Finance chart v8 抓日線 OHLCV。"""
    end_ts = int(time.time()) + 86400
    start_ts = end_ts - days * 86400
    qs = urllib.parse.urlencode({
        "period1": start_ts,
        "period2": end_ts,
        "interval": "1d",
        "events": "history",
    })
    encoded_sym = urllib.parse.quote(symbol, safe="")
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{encoded_sym}?{qs}"
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    j = json.loads(resp.read().decode("utf-8", "replace"))
                res = (j.get("chart") or {}).get("result") or []
                if not res:
                    continue
                item = res[0]
                off = int((item.get("meta") or {}).get("gmtoffset") or 0)
                stamps = item.get("timestamp") or []
                quote = ((item.get("indicators") or {}).get("quote") or [{}])[0]
                opens = quote.get("open") or []
                highs = quote.get("high") or []
                lows = quote.get("low") or []
                closes = quote.get("close") or []
                vols = quote.get("volume") or []
                by_date: dict[str, dict] = {}
                for ts, o, h, l, c, v in zip(stamps, opens, highs, lows, closes, vols):
                    if c is None or c <= 0:
                        continue
                    d_iso = dt.datetime.fromtimestamp(int(ts) + off, dt.timezone.utc).date().isoformat()
                    by_date[d_iso] = {
                        "date": d_iso,
                        "open": float(o) if o is not None else float(c),
                        "high": float(h) if h is not None else float(c),
                        "low": float(l) if l is not None else float(c),
                        "close": float(c),
                        "volume": float(v) if (v is not None and v >= 0) else 0.0,
                    }
                rows = [by_date[k] for k in sorted(by_date)]
                if len(rows) >= min_rows:
                    return rows
            except Exception as e:
                if attempt == 2:
                    log(f"  yahoo http fallback failed ({host}, {symbol}): {e}")
                else:
                    time.sleep(1.5 * (attempt + 1))
    return []


def fetch_ohlcv(symbol: str, period: str = "2y", min_rows: int = MIN_BARS) -> list[dict]:
    """優先使用 yfinance 抓取日線 OHLCV，失敗時自動降級 Yahoo Finance HTTP。"""
    try:
        import yfinance as yf  # type: ignore

        df = yf.download(
            symbol,
            period=period,
            interval="1d",
            auto_adjust=False,
            progress=False,
            threads=False,
        )
        if df is not None and not df.empty:
            if hasattr(df.columns, "levels"):
                df = df.copy()
                df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
            by_date: dict[str, dict] = {}
            for idx, row in df.iterrows():
                c = row.get("Close")
                if c is None or c != c or float(c) <= 0:
                    continue
                d_iso = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
                o = row.get("Open")
                h = row.get("High")
                l = row.get("Low")
                v = row.get("Volume")
                cf = float(c)
                by_date[d_iso] = {
                    "date": d_iso,
                    "open": float(o) if (o is not None and o == o and float(o) > 0) else cf,
                    "high": float(h) if (h is not None and h == h and float(h) > 0) else cf,
                    "low": float(l) if (l is not None and l == l and float(l) > 0) else cf,
                    "close": cf,
                    "volume": float(v) if (v is not None and v == v and float(v) >= 0) else 0.0,
                }
            rows = [by_date[k] for k in sorted(by_date)]
            if len(rows) >= min_rows:
                return rows
            log(f"  yfinance returned only {len(rows)} rows for {symbol}; trying HTTP fallback")
    except Exception as e:
        log(f"  yfinance fetch failed for {symbol} ({e}); trying HTTP fallback")

    days = 120 if period == "3mo" else 800
    return fetch_ohlcv_yahoo_http(symbol, days=days, min_rows=min_rows)


def load_json_dict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _hist_lookup(dates: list[str], vals: list, asof_date: str) -> float | None:
    if not dates or not vals:
        return None
    from bisect import bisect_right

    pos = bisect_right(dates, asof_date) - 1
    while pos >= 0:
        v = vals[pos]
        if v is not None:
            try:
                vf = float(v)
                if math.isfinite(vf):
                    return vf
            except Exception:
                pass
        pos -= 1
    return None


def fetch_exogenous_bundle(skip_remote: bool = False) -> dict:
    """抓取跨市場外生指標（VIX/VIX3M/VXN/MOVE/TNX/DXY/TWD/TSM）並讀取倉庫本地恐慌／籌碼／Gamma／利差。"""
    market_series: dict[str, list[dict]] = {}
    if not skip_remote:
        for alias, sym in EXO_TICKERS.items():
            rows = fetch_ohlcv(sym, period="6mo", min_rows=10)
            if rows:
                market_series[alias] = rows

    # 讀取倉庫既有每日自動更新的本地 JSON（含歷史序列供零前視偏差回測查詢）
    fear_map: dict[str, float | None] = {}
    fear_hist: dict[str, tuple[list[str], list]] = {}
    for idx_k, fname in (("TWII", "tw.json"), ("GSPC", "us.json"), ("IXIC", "nasdaq.json"), ("SOX", "sox.json")):
        fj = load_json_dict(os.path.join(ROOT, "data", "fear", fname))
        sc = fj.get("score")
        fear_map[idx_k] = float(sc) if sc is not None else None
        h = fj.get("hist") if isinstance(fj.get("hist"), dict) else {}
        if isinstance(h.get("d"), list) and isinstance(h.get("score"), list):
            fear_hist[idx_k] = (h["d"], h["score"])

    taifex_j = load_json_dict(os.path.join(ROOT, "data", "taifex", "chips.json"))
    taifex_latest = taifex_j.get("latest") if isinstance(taifex_j.get("latest"), dict) else {}

    gamma_j = load_json_dict(os.path.join(ROOT, "data", "gamma", "latest.json"))
    gamma_mkts = gamma_j.get("markets") if isinstance(gamma_j.get("markets"), dict) else {}

    yi_j = load_json_dict(os.path.join(ROOT, "data", "yield_inversion.json"))
    yi_latest = yi_j.get("latest") if isinstance(yi_j.get("latest"), dict) else {}
    t10y2y = (yi_latest.get("T10Y2Y") or {}).get("value")
    yi_hist = (yi_j.get("dates") or [], yi_j.get("t10y2y") or [])

    return {
        "series": market_series,
        "fear": fear_map,
        "fear_hist": fear_hist,
        "taifex": taifex_latest,
        "gamma": gamma_mkts,
        "t10y2y": float(t10y2y) if t10y2y is not None else None,
        "t10y2y_hist": yi_hist,
    }


def slice_exo_asof(exo: dict, asof_date: str) -> dict:
    """嚴格將所有外生序列與本地資料切片至 <= asof_date，確保歷史回測零前視偏差。"""
    sub_series = {
        k: [r for r in rows if r["date"] <= asof_date]
        for k, rows in (exo.get("series") or {}).items()
    }
    sub_fear: dict[str, float | None] = {}
    for k, (ds, vs) in (exo.get("fear_hist") or {}).items():
        sub_fear[k] = _hist_lookup(ds, vs, asof_date)

    tfx = exo.get("taifex") or {}
    sub_tfx = tfx if (tfx.get("date") and tfx.get("date") <= asof_date) else {}

    sub_gamma = {
        gk: gv for gk, gv in (exo.get("gamma") or {}).items()
        if isinstance(gv, dict) and gv.get("date") and gv.get("date") <= asof_date
    }

    yi_d, yi_v = exo.get("t10y2y_hist") or ([], [])
    sub_t10y2y = _hist_lookup(yi_d, yi_v, asof_date)

    return {
        "series": sub_series,
        "fear": sub_fear,
        "fear_hist": exo.get("fear_hist") or {},
        "taifex": sub_tfx,
        "gamma": sub_gamma,
        "t10y2y": sub_t10y2y,
        "t10y2y_hist": (yi_d, yi_v),
    }


def slice_fetched_asof(fetched: dict, asof_date: str) -> dict:
    out = {}
    for k, (name, sym, cal, unit, rows) in fetched.items():
        sub = [r for r in rows if r["date"] <= asof_date]
        if sub:
            out[k] = (name, sym, cal, unit, sub)
    return out


def _series_last_and_ret5(rows: list[dict] | None) -> tuple[float | None, float | None]:
    if not rows:
        return None, None
    c_now = float(rows[-1]["close"])
    if len(rows) >= 6 and float(rows[-6]["close"]) > 0:
        ret5 = c_now / float(rows[-6]["close"]) - 1.0
    else:
        ret5 = None
    return c_now, ret5


def _series_diff5(rows: list[dict] | None) -> float | None:
    if not rows or len(rows) < 6:
        return None
    return float(rows[-1]["close"]) - float(rows[-6]["close"])


# ---------------- Market features, Volatility Anchoring & Sanitization ----------------
def compute_har_rv(closes: np.ndarray) -> float:
    """HAR-RV 多尺度實測波動率（5 日 35% + 20 日 45% + 60 日 20%，Corsi 2009 經典架構）。"""
    log_rets = np.diff(np.log(np.clip(closes, 1e-9, None)))
    if len(log_rets) < 2:
        return 0.01
    s5 = float(np.std(log_rets[-5:], ddof=1)) if len(log_rets) >= 5 else float(np.std(log_rets, ddof=1))
    s20 = float(np.std(log_rets[-20:], ddof=1)) if len(log_rets) >= 20 else s5
    s60 = float(np.std(log_rets[-60:], ddof=1)) if len(log_rets) >= 10 else s20
    har = 0.35 * s5 + 0.45 * s20 + 0.20 * s60
    return float(np.clip(har, 0.004, 0.045))


def build_index_context(
    key: str,
    rows: list[dict],
    exo: dict,
    fetched_map: dict[str, tuple[str, str, object, list[dict]]],
) -> tuple[dict[str, float], dict]:
    """整理單一指數的多因子特徵（供 Ridge 學習）與即時波動率錨定參數（立即生效）。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_c = float(closes[-1])
    c5 = float(closes[-6]) if len(closes) >= 6 else float(closes[0])
    ret5 = (last_c / c5 - 1.0) if c5 > 0 else 0.0

    log_rets = np.diff(np.log(np.clip(closes[-21:], 1e-9, None)))
    vol20 = float(np.std(log_rets, ddof=1)) if len(log_rets) >= 2 else 0.01
    har_rv = compute_har_rv(closes)

    ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
    bias20 = (last_c / ma20 - 1.0) if ma20 > 0 else 0.0

    series = exo.get("series") or {}
    vix_now, _ = _series_last_and_ret5(series.get("vix"))
    vix3m_now, _ = _series_last_and_ret5(series.get("vix3m"))
    vxn_now, _ = _series_last_and_ret5(series.get("vxn"))
    move_now, _ = _series_last_and_ret5(series.get("move"))
    tnx_rows = (fetched_map.get("TNX")[4] if "TNX" in fetched_map else None) or series.get("tnx")
    tnx_diff5 = _series_diff5(tnx_rows)
    _, dxy_ret5 = _series_last_and_ret5(series.get("dxy"))
    _, twd_ret5 = _series_last_and_ret5(series.get("twd"))
    _, tsm_ret5 = _series_last_and_ret5(series.get("tsm"))

    sox_rows = (fetched_map.get("SOX")[4] if "SOX" in fetched_map else None)
    _, sox_ret5 = _series_last_and_ret5(sox_rows)
    ixic_rows = (fetched_map.get("IXIC")[4] if "IXIC" in fetched_map else None)
    _, ixic_ret5 = _series_last_and_ret5(ixic_rows)
    gspc_rows = (fetched_map.get("GSPC")[4] if "GSPC" in fetched_map else None)
    _, gspc_ret5 = _series_last_and_ret5(gspc_rows)

    # 對應各標的的選擇權隱含日波動率
    iv_daily: float | None = None
    active_tags: list[str] = []
    if key == "GSPC" and vix_now:
        iv_daily = (vix_now / 100.0) / math.sqrt(252.0)
        active_tags.append("VIX")
    elif key in ("IXIC", "SOX") and (vxn_now or vix_now):
        iv_src = vxn_now or vix_now
        mult = 1.25 if key == "SOX" else 1.0
        iv_daily = (iv_src / 100.0) * mult / math.sqrt(252.0)
        active_tags.append("VXN" if vxn_now else "VIX")
    elif key == "TWII" and (vxn_now or vix_now):
        iv_src = vxn_now or vix_now
        iv_daily = (iv_src / 100.0) * 0.85 / math.sqrt(252.0)
        active_tags.append("VXN" if vxn_now else "VIX")
    elif key == "TNX" and move_now and last_c > 0.2:
        # MOVE 為美債殖利率年化基點波動（例：100 bps ≈ 1.00% 年化殖利率標準差），換算為相對日波動
        iv_daily = float(np.clip((move_now / 100.0) / (last_c * math.sqrt(252.0)), 0.004, 0.045))
        active_tags.append("MOVE債市波動")
    elif key == "TLT" and move_now:
        # TLT 修正存續期間約 16.5 年：價格日波動 ≈ Duration * (MOVE bps / 10000) / sqrt(252)
        iv_daily = float(np.clip(16.5 * (move_now / 10000.0) / math.sqrt(252.0), 0.004, 0.045))
        active_tags.append("MOVE債市波動")

    # VIX 期限結構（VIX / VIX3M；>1 代表短線倒掛緊張）
    vix_term_dev = 0.0
    if vix_now and vix3m_now and vix3m_now > 0:
        vix_term_dev = float(np.clip(vix_now / vix3m_now - 1.0, -0.35, 0.50))
        active_tags.append("VIX期限")

    # 市場恐慌度（0~100 -> 正規化至 -1~+1；債市標的共用美股恐慌度）
    fear_key = "GSPC" if key in ("TNX", "TLT") else key
    fear_val = (exo.get("fear") or {}).get(fear_key)
    fear_norm = float(np.clip((fear_val - 50.0) / 50.0, -1.0, 1.0)) if fear_val is not None else 0.0
    if fear_val is not None:
        active_tags.append("恐慌指數")

    # 跨市場領先因子
    lead_ret5 = 0.0
    if key == "TWII":
        parts = [x for x in (tsm_ret5, sox_ret5) if x is not None]
        if parts:
            lead_ret5 = float(np.mean(parts))
            if tsm_ret5 is not None:
                active_tags.append("TSM_ADR")
            if sox_ret5 is not None:
                active_tags.append("費半連動")
    elif key in ("IXIC", "GSPC") and sox_ret5 is not None:
        lead_ret5 = float(sox_ret5)
        active_tags.append("費半領先")
    elif key == "SOX" and ixic_ret5 is not None:
        lead_ret5 = float(ixic_ret5)
        active_tags.append("納指連動")
    elif key == "TNX" and gspc_ret5 is not None:
        lead_ret5 = float(gspc_ret5)
        active_tags.append("美股連動")
    elif key == "TLT":
        # TLT 與 10Y 殖利率反向高度連動
        if tnx_diff5 is not None:
            lead_ret5 = float(np.clip(-tnx_diff5 / 2.0, -0.35, 0.35))
        elif gspc_ret5 is not None:
            lead_ret5 = float(gspc_ret5)

    # 籌碼／Gamma／匯率／利差專屬壓力因子 + 波動乘數
    flow_sig = 0.0
    gamma_mult = 1.0
    if key == "TWII":
        tfx = exo.get("taifex") or {}
        pcr_oi = tfx.get("pcr_oi")
        f_oi = tfx.get("foreign_net_oi")
        comps = []
        if pcr_oi is not None:
            comps.append(float(np.clip((float(pcr_oi) - 100.0) / 50.0, -1.0, 1.0)))
            active_tags.append("選擇權PCR")
        if f_oi is not None:
            comps.append(float(np.clip(float(f_oi) / 50000.0, -1.5, 1.5)))
            active_tags.append("外資期貨OI")
        if twd_ret5 is not None:
            comps.append(float(np.clip(-twd_ret5 * 20.0, -1.0, 1.0)))
            active_tags.append("台幣匯率")
        if comps:
            flow_sig = float(np.mean(comps))
    elif key in ("GSPC", "IXIC"):
        g_key = "spx" if key == "GSPC" else "ndx"
        gm = (exo.get("gamma") or {}).get(g_key) or {}
        spot = gm.get("spot")
        gflip = gm.get("gamma_flip")
        if spot and gflip and float(spot) > 0:
            g_dist = (float(spot) - float(gflip)) / float(spot)
            flow_sig = float(np.clip(g_dist * 10.0, -1.5, 1.5))
            gamma_mult = 1.06 if g_dist < 0 else 0.96
            active_tags.append("GammaFlip")
    elif key in ("SOX", "TNX", "TLT"):
        t10y2y = exo.get("t10y2y")
        if t10y2y is not None:
            flow_sig = float(np.clip(t10y2y, -1.5, 1.5))
            active_tags.append("美債利差")

    if tnx_diff5 is not None and key != "TNX":
        active_tags.append("美債10Y")
    if dxy_ret5 is not None:
        active_tags.append("美元指數")

    # VIX 期限結構溫和波動調節（倒掛 > 0 時擴張區間，正價差平靜時略收斂）
    term_mult = float(np.clip(1.0 + 0.30 * vix_term_dev, 0.94, 1.12))
    vol_regime_mult = float(np.clip(term_mult * gamma_mult, 0.92, 1.15))

    iv_ratio = float(np.clip((iv_daily / max(har_rv, 1e-4)) - 1.0, -0.6, 1.0)) if iv_daily else 0.0

    features = {
        "ret5": round(float(np.clip(ret5, -0.35, 0.35)), 6),
        "vol20": round(float(np.clip(vol20, 0.002, 0.10)), 6),
        "bias20": round(float(np.clip(bias20, -0.35, 0.35)), 6),
        "iv_ratio": round(iv_ratio, 6),
        "vix_term": round(vix_term_dev, 6),
        "tnx_chg5": round(float(np.clip((tnx_diff5 or 0.0) / 0.5, -1.5, 1.5)), 6),
        "dxy_chg5": round(float(np.clip((dxy_ret5 or 0.0) * 10.0, -1.5, 1.5)), 6),
        "fear_norm": round(fear_norm, 6),
        "lead_ret5": round(float(np.clip(lead_ret5, -0.35, 0.35)), 6),
        "flow_sig": round(float(np.clip(flow_sig, -1.5, 1.5)), 6),
    }

    vol_ctx = {
        "har_rv": har_rv,
        "iv_daily": iv_daily,
        "regime_mult": vol_regime_mult,
        "active_tags": sorted(set(active_tags)),
    }
    return features, vol_ctx


def sanitize_band(date_iso: str, lo: float, md: float, hi: float, ref_close: float) -> dict:
    """強制驗證 low <= mid <= high，且皆為有限正數，防止 NaN / 負值。"""
    ref = max(float(ref_close), 0.1)
    vals = []
    for v in (lo, md, hi):
        vf = float(v) if (v is not None and math.isfinite(float(v)) and float(v) > 0) else ref
        vf = max(0.01, vf)
        vals.append(round(vf, 2))
    lo_s, md_s, hi_s = sorted(vals)
    return {"date": date_iso, "low": lo_s, "mid": md_s, "high": hi_s}


# ---------------- Layer 1: Three Base Models ----------------
def seed_for(key: str, last_date: str, salt: int = 0) -> int:
    digest = hashlib.sha256(f"kronos-small-v2:{key}:{last_date}:{salt}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def load_kronos_predictor(kronos_dir: str):
    import torch  # type: ignore

    if not kronos_dir or not os.path.isdir(os.path.join(kronos_dir, "model")):
        raise RuntimeError(f"KRONOS_DIR invalid or missing model/: {kronos_dir!r}")
    if kronos_dir not in sys.path:
        sys.path.insert(0, kronos_dir)
    from model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore

    torch.set_num_threads(max(1, os.cpu_count() or 2))
    log(f"Loading {TOKENIZER_ID} and {MODEL_ID} on CPU (threads={torch.get_num_threads()})...")
    tokenizer = KronosTokenizer.from_pretrained(TOKENIZER_ID).eval()
    model = Kronos.from_pretrained(MODEL_ID).eval()
    return KronosPredictor(model, tokenizer, device="cpu", max_context=MAX_CONTEXT)


def predict_kronos(
    predictor,
    key: str,
    rows: list[dict],
    future_dates: list[dt.date],
    sample_count: int = SAMPLE_COUNT,
) -> list[dict]:
    """模型 1：Kronos-small 採樣獨立軌跡（分批各 10 條控管 CPU 記憶體），取 P10/P50/P90。"""
    import pandas as pd  # type: ignore
    import torch  # type: ignore

    win = rows[-min(LOOKBACK, len(rows)):]
    df = pd.DataFrame({
        "open": [r["open"] for r in win],
        "high": [r["high"] for r in win],
        "low": [r["low"] for r in win],
        "close": [r["close"] for r in win],
        "volume": [r["volume"] for r in win],
    })
    df = df.ffill().bfill().fillna(0.0)
    df["amount"] = df["volume"] * df[["open", "high", "low", "close"]].mean(axis=1)

    x_ts = pd.Series(pd.to_datetime([r["date"] for r in win]))
    y_ts = pd.Series(pd.to_datetime([d.isoformat() for d in future_dates]))

    all_paths = []
    remaining = max(1, int(sample_count))
    chunk_idx = 0
    while remaining > 0:
        bs = min(SAMPLE_CHUNK, remaining)
        seed = seed_for(key, win[-1]["date"], salt=chunk_idx)
        torch.manual_seed(seed)
        np.random.seed(seed)
        sample_dfs = predictor.predict_batch(
            [df] * bs,
            [x_ts] * bs,
            [y_ts] * bs,
            pred_len=len(future_dates),
            T=TEMPERATURE,
            top_p=TOP_P,
            sample_count=1,
            verbose=False,
        )
        for sdf in sample_dfs:
            all_paths.append(sdf["close"].to_numpy(dtype=float))
        remaining -= bs
        chunk_idx += 1

    last_close = float(win[-1]["close"])
    paths = np.stack(all_paths, axis=0)
    paths = np.clip(paths, last_close * 0.5, last_close * 1.5)

    out: list[dict] = []
    for step, fdate in enumerate(future_dates):
        p10, p50, p90 = np.percentile(paths[:, step], [10, 50, 90])
        out.append(sanitize_band(fdate.isoformat(), p10, p50, p90, last_close))
    return out


def predict_kronos_mock(
    key: str,
    rows: list[dict],
    future_dates: list[dt.date],
    sample_count: int = SAMPLE_COUNT,
) -> list[dict]:
    """僅供本機沙盒無 PyTorch 環境測試管線用，正式流程不使用。"""
    rng = np.random.default_rng(seed_for(key, rows[-1]["date"], salt=99))
    closes = np.array([float(r["close"]) for r in rows[-60:]], dtype=float)
    rets = np.diff(np.log(np.clip(closes, 1e-9, None)))
    mu = float(np.mean(rets))
    sigma = float(np.clip(np.std(rets, ddof=1), 0.005, 0.03))
    last_close = float(closes[-1])
    shocks = rng.normal(mu, sigma, size=(max(1, int(sample_count)), len(future_dates)))
    paths = last_close * np.exp(np.cumsum(shocks, axis=1))
    out: list[dict] = []
    for step, fdate in enumerate(future_dates):
        p10, p50, p90 = np.percentile(paths[:, step], [10, 50, 90])
        out.append(sanitize_band(fdate.isoformat(), p10, p50, p90, last_close))
    return out


def _effective_sigma(vol_ctx: dict, iv_weight: float) -> float:
    """結合 HAR-RV 多尺度波動率、選擇權隱含波動率（VIX/VXN）與 VIX 期限／Gamma 狀態乘數。"""
    rv = float(vol_ctx.get("har_rv", 0.012))
    iv = vol_ctx.get("iv_daily")
    base = (1.0 - iv_weight) * rv + iv_weight * float(iv) if (iv is not None and iv > 0) else rv
    sig = base * float(vol_ctx.get("regime_mult", 1.0))
    return float(np.clip(sig, 0.004, 0.05))


def predict_momentum_vol(rows: list[dict], future_dates: list[dt.date], vol_ctx: dict) -> list[dict]:
    """模型 2：EWMA 動能 ＋ HAR-RV 與選擇權隱含波動率錨定（純 numpy 統計派）。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_close = float(closes[-1])
    log_rets = np.diff(np.log(np.clip(closes, 1e-9, None)))

    alpha = 0.18
    ewma_mu = float(log_rets[0]) if len(log_rets) else 0.0
    for r in log_rets[1:]:
        ewma_mu = alpha * float(r) + (1.0 - alpha) * ewma_mu
    ewma_mu = float(np.clip(ewma_mu, -0.008, 0.008))

    sigma = _effective_sigma(vol_ctx, iv_weight=0.45)

    out: list[dict] = []
    cum_drift = 0.0
    for step, fdate in enumerate(future_dates, start=1):
        cum_drift += ewma_mu * (0.88 ** (step - 1))
        mid = last_close * math.exp(cum_drift)
        half = Z_80 * sigma * math.sqrt(step)
        lo = mid * math.exp(-half)
        hi = mid * math.exp(half)
        out.append(sanitize_band(fdate.isoformat(), lo, mid, hi, last_close))
    return out


def predict_mean_revert(rows: list[dict], future_dates: list[dt.date], vol_ctx: dict) -> list[dict]:
    """模型 3：溫和均值回歸基線（20 日均線乖離收斂 ＋ HAR-RV/隱含波動混合，防極端暴衝）。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_close = float(closes[-1])
    ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
    log_gap = math.log(max(last_close, 1e-9) / max(ma20, 1e-9))

    sigma = _effective_sigma(vol_ctx, iv_weight=0.35)

    kappa = 0.08
    out: list[dict] = []
    for step, fdate in enumerate(future_dates, start=1):
        mid = ma20 * math.exp(log_gap * ((1.0 - kappa) ** step))
        half = Z_80 * sigma * math.sqrt(step)
        lo = mid * math.exp(-half)
        hi = mid * math.exp(half)
        out.append(sanitize_band(fdate.isoformat(), lo, mid, hi, last_close))
    return out


# ---------------- Layer 1 & 2 Evolution Logic ----------------
def pinball_loss(y: float, y_hat: float, q: float) -> float:
    diff = y - y_hat
    return max(q * diff, (q - 1.0) * diff)


def project_bounded_weights(raw: dict[str, float], lo: float = WEIGHT_MIN, hi: float = WEIGHT_MAX) -> dict[str, float]:
    """以精確二分法將原始正權重投影至總和為 1 且各權重落在 [lo, hi] 內的機率單純形。"""
    keys = list(MODEL_KEYS)
    vals = [max(1e-9, float(raw.get(k, DEFAULT_WEIGHTS[k]))) for k in keys]
    s = sum(vals)
    w0 = [v / s for v in vals]

    t_lo = min(w0) - hi - 1.0
    t_hi = max(w0) - lo + 1.0
    for _ in range(60):
        mid = 0.5 * (t_lo + t_hi)
        tot = sum(max(lo, min(hi, v - mid)) for v in w0)
        if tot > 1.0:
            t_lo = mid
        else:
            t_hi = mid
    tau = 0.5 * (t_lo + t_hi)
    proj = {k: max(lo, min(hi, v - tau)) for k, v in zip(keys, w0)}

    rounded = {k: round(proj[k], 4) for k in keys}
    drift = round(1.0 - sum(rounded.values()), 4)
    if abs(drift) > 0:
        best_k = max(keys, key=lambda k: min(rounded[k] - lo, hi - rounded[k]))
        rounded[best_k] = round(max(lo, min(hi, rounded[best_k] + drift)), 4)
    return rounded


def collect_resolved_samples(ledger_entries: list[dict], close_map: dict[str, float]) -> list[dict]:
    """回頭對答案：收集所有目標日已出收盤價的歷史預測樣本（依目標日與步數排序）。"""
    resolved: list[dict] = []
    for rec in ledger_entries:
        origin = rec.get("origin_date")
        last_c = rec.get("last_close")
        feats = rec.get("features") or {}
        models = rec.get("models") or {}
        ens_raw = rec.get("ensemble_raw") or []
        final_fc = rec.get("final") or []
        if not origin or not last_c or not ens_raw or not final_fc:
            continue
        for step_idx, ens_row in enumerate(ens_raw):
            tdate = ens_row.get("date")
            if not tdate or tdate not in close_map:
                continue
            actual = float(close_map[tdate])
            if actual <= 0 or not math.isfinite(actual):
                continue
            m_losses: dict[str, float] = {}
            ok = True
            for mk in MODEL_KEYS:
                m_list = models.get(mk) or []
                if step_idx >= len(m_list):
                    ok = False
                    break
                mr = m_list[step_idx]
                mae = abs(actual - float(mr["mid"])) / actual
                pl = (
                    pinball_loss(actual, float(mr["low"]), 0.10)
                    + pinball_loss(actual, float(mr["high"]), 0.90)
                ) / actual
                m_losses[mk] = mae + pl
            if not ok or step_idx >= len(final_fc):
                continue
            fr = final_fc[step_idx]
            hit = float(fr["low"]) <= actual <= float(fr["high"])
            resolved.append({
                "origin_date": origin,
                "target_date": tdate,
                "step": step_idx + 1,
                "last_close": float(last_c),
                "actual": actual,
                "features": feats,
                "ens_mid": float(ens_raw[step_idx]["mid"]),
                "hit": hit,
                "losses": m_losses,
            })
    resolved.sort(key=lambda x: (x["target_date"], x["origin_date"], x["step"]))
    return resolved


def update_ensemble_weights(resolved: list[dict]) -> dict[str, float]:
    """依近 20 筆有效樣本（MAE + 80% pinball loss）指數加權更新三模型權重；未滿 10 筆維持預設。"""
    if len(resolved) < WARMUP_SAMPLES:
        return dict(DEFAULT_WEIGHTS)
    recent = resolved[-WEIGHT_EVAL_WINDOW:]
    mean_loss = {
        mk: float(np.mean([s["losses"][mk] for s in recent]))
        for mk in MODEL_KEYS
    }
    avg_l = max(float(np.mean(list(mean_loss.values()))), 1e-6)
    min_rel = min(mean_loss[mk] / avg_l for mk in MODEL_KEYS)
    eta = 1.2
    raw = {
        mk: math.exp(-eta * (mean_loss[mk] / avg_l - min_rel))
        for mk in MODEL_KEYS
    }
    return project_bounded_weights(raw, WEIGHT_MIN, WEIGHT_MAX)


def _feature_vec(features: dict, step: int) -> list[float]:
    return [float(features.get(k, 0.0) or 0.0) for k in RIDGE_FEATURE_KEYS] + [float(step) / float(PRED_LEN)]


def fit_ridge_corrector(resolved: list[dict], l2_alpha: float = 12.0):
    """純 numpy 多因子 Ridge 迴歸殘差糾錯器（滿 20 筆啟動，強正規化防過擬合）。"""
    if len(resolved) < RIDGE_MIN_SAMPLES:
        return None
    X = np.array([_feature_vec(s["features"], s["step"]) for s in resolved], dtype=float)
    y = np.array([(s["actual"] - s["ens_mid"]) / max(s["last_close"], 1.0) for s in resolved], dtype=float)

    mu_x = np.mean(X, axis=0)
    sd_x = np.std(X, axis=0)
    sd_x = np.where(sd_x < 1e-8, 1.0, sd_x)
    Xn = (X - mu_x) / sd_x

    ones = np.ones((Xn.shape[0], 1), dtype=float)
    Xd = np.hstack([ones, Xn])
    reg = np.eye(Xd.shape[1], dtype=float) * l2_alpha
    reg[0, 0] = 0.0

    try:
        beta = np.linalg.solve(Xd.T @ Xd + reg, Xd.T @ y)
    except np.linalg.LinAlgError:
        beta = np.linalg.lstsq(Xd.T @ Xd + reg, Xd.T @ y, rcond=None)[0]
    if not np.all(np.isfinite(beta)):
        return None
    return (beta, mu_x, sd_x)


def predict_ridge_bias(model_params, features: dict[str, float], step: int) -> float:
    if model_params is None:
        return 0.0
    beta, mu_x, sd_x = model_params
    x = np.array(_feature_vec(features, step), dtype=float)
    xn = (x - mu_x) / sd_x
    val = float(beta[0] + np.dot(beta[1:], xn))
    if not math.isfinite(val):
        return 0.0
    return float(np.clip(val, -BIAS_CAP_REL, BIAS_CAP_REL))


def update_conformal_scale(resolved: list[dict], prev_state: dict) -> tuple[float, float | None, str | None]:
    """共形區間寬度自調（滿 10 筆啟動，同目標日不重複縮放）。"""
    n = len(resolved)
    prev_scale = float(np.clip(float(prev_state.get("scale", 1.0)), SCALE_MIN, SCALE_MAX))
    last_cal_target = prev_state.get("last_calibrated_target")

    if n < WARMUP_SAMPLES:
        return 1.0, None, last_cal_target

    recent = resolved[-CONFORMAL_EVAL_WINDOW:]
    hit_rate = float(np.mean([1.0 if s["hit"] else 0.0 for s in recent]))
    newest_target = recent[-1]["target_date"]

    scale = prev_scale
    if newest_target != last_cal_target:
        if hit_rate < 0.75:
            scale = min(SCALE_MAX, scale * 1.05)
        elif hit_rate > 0.85:
            scale = max(SCALE_MIN, scale * 0.95)
        last_cal_target = newest_target

    return round(scale, 4), round(hit_rate, 4), last_cal_target


def fuse_and_calibrate(
    model_preds: dict[str, list[dict]],
    weights: dict[str, float],
    ridge_model,
    features: dict[str, float],
    scale: float,
    last_close: float,
) -> tuple[list[dict], list[dict]]:
    """第一層加權融合 + 第二層多因子殘差偏移與共形寬度校準。"""
    ensemble_raw: list[dict] = []
    final_fc: list[dict] = []

    for step_idx in range(PRED_LEN):
        date_iso = model_preds["kronos"][step_idx]["date"]
        lo_ens = sum(weights[m] * float(model_preds[m][step_idx]["low"]) for m in MODEL_KEYS)
        md_ens = sum(weights[m] * float(model_preds[m][step_idx]["mid"]) for m in MODEL_KEYS)
        hi_ens = sum(weights[m] * float(model_preds[m][step_idx]["high"]) for m in MODEL_KEYS)
        raw_row = sanitize_band(date_iso, lo_ens, md_ens, hi_ens, last_close)
        ensemble_raw.append(raw_row)

        bias_rel = predict_ridge_bias(ridge_model, features, step_idx + 1)
        md_cal = raw_row["mid"] + bias_rel * last_close
        half_lo = max(0.0, raw_row["mid"] - raw_row["low"]) * scale
        half_hi = max(0.0, raw_row["high"] - raw_row["mid"]) * scale
        lo_cal = max(0.01, md_cal - half_lo)
        hi_cal = max(lo_cal, md_cal + half_hi)
        final_fc.append(sanitize_band(date_iso, lo_cal, md_cal, hi_cal, last_close))

    return ensemble_raw, final_fc


# ---------------- I/O & Main ----------------
def is_market_intraday(key: str, last_date: str, now_utc: dt.datetime | None = None) -> bool:
    """判斷最新一筆 K 棒是否仍處於該市場盤中尚未收盤定稿。"""
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    if key == "TWII":
        local = now.astimezone(TPE)
        return local.date().isoformat() == last_date and (local.hour, local.minute) < (13, 35)
    local = now.astimezone(NYC)
    return local.date().isoformat() == last_date and (local.hour, local.minute) < (16, 10)


def has_valid_v2_forecast(
    entry: dict | None,
    expected_last_date: str,
    expected_last_close: float,
    expected_intraday: bool,
    hist_entries: list[dict],
) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("last_date") != expected_last_date:
        return False
    prev_close = entry.get("last_close")
    if prev_close is None or abs(float(prev_close) - float(expected_last_close)) >= 1e-6:
        return False
    if bool(entry.get("is_intraday", False)) != bool(expected_intraday):
        return False
    fc = entry.get("forecast")
    hist = entry.get("history")
    cal = entry.get("calibration")
    if not isinstance(fc, list) or len(fc) != PRED_LEN:
        return False
    if not isinstance(hist, list) or len(hist) < 10:
        return False
    if not isinstance(cal, dict) or "weights" not in cal or "signals" not in cal:
        return False
    if not any(r.get("origin_date") == expected_last_date for r in hist_entries):
        return False
    return True


def upsert_ledger(entries: list[dict], new_entry: dict) -> list[dict]:
    by_origin = {r["origin_date"]: r for r in entries if isinstance(r, dict) and r.get("origin_date")}
    by_origin[new_entry["origin_date"]] = new_entry
    dates = sorted(by_origin)
    if len(dates) > LEDGER_MAX_DAYS:
        dates = dates[-LEDGER_MAX_DAYS:]
    return [by_origin[d] for d in dates]


def write_json_atomic(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def backfill_walk_forward(
    key: str,
    rows: list[dict],
    cal_mod,
    exo: dict,
    fetched: dict,
    prev_entries: list[dict],
    prev_state: dict,
    predictor,
    use_mock: bool,
    n_origins: int = 8,
    backfill_samples: int = 10,
) -> tuple[list[dict], dict]:
    """零前視偏差歷史滾動回測暖機（Walk-Forward Backtest）：
    對最近已完整走完未來 5 日的 n_origins 個交易日（8 日 × 5 步 = 40 筆真實樣本）逐日模擬預測、
    對答案並更新權重與共形縮放，讓今日正式預測在首日即已完成回測校準。
    """
    entries = list(prev_entries)
    state = dict(prev_state)
    existing_origins = {r.get("origin_date") for r in entries if isinstance(r, dict)}

    # 最後一個可完整驗證 5 日的起始索引為 len(rows) - 1 - PRED_LEN
    end_idx = len(rows) - 1 - PRED_LEN
    start_idx = max(MIN_BARS - 1, end_idx - n_origins + 1)
    if start_idx > end_idx:
        return entries, state

    ran = 0
    t_all = time.time()
    for idx in range(start_idx, end_idx + 1):
        origin_date = rows[idx]["date"]
        if origin_date in existing_origins:
            continue
        sub_rows = rows[: idx + 1]
        last_close = round(float(sub_rows[-1]["close"]), 2)
        past_close_map = {r["date"]: float(r["close"]) for r in sub_rows}
        past_entries = [r for r in entries if r.get("origin_date", "") < origin_date]
        resolved = collect_resolved_samples(past_entries, past_close_map)

        weights = update_ensemble_weights(resolved)
        ridge_model = fit_ridge_corrector(resolved)
        scale, _, last_cal_target = update_conformal_scale(resolved, state)

        sub_exo = slice_exo_asof(exo, origin_date)
        sub_fetched = slice_fetched_asof(fetched, origin_date)
        features, vol_ctx = build_index_context(key, sub_rows, sub_exo, sub_fetched)

        # 使用實際後續 5 個交易日（只傳時間戳，完全不洩漏價格）
        f_dates = [dt.date.fromisoformat(rows[idx + s]["date"]) for s in range(1, PRED_LEN + 1)]
        kronos_fc = (
            predict_kronos_mock(key, sub_rows, f_dates, sample_count=backfill_samples)
            if use_mock
            else predict_kronos(predictor, key, sub_rows, f_dates, sample_count=backfill_samples)
        )
        mom_fc = predict_momentum_vol(sub_rows, f_dates, vol_ctx)
        mr_fc = predict_mean_revert(sub_rows, f_dates, vol_ctx)
        model_preds = {
            "kronos": kronos_fc,
            "momentum_vol": mom_fc,
            "mean_revert": mr_fc,
        }
        ens_raw, final_fc = fuse_and_calibrate(
            model_preds, weights, ridge_model, features, scale, last_close
        )
        entries = upsert_ledger(entries, {
            "origin_date": origin_date,
            "last_close": last_close,
            "features": features,
            "models": model_preds,
            "ensemble_raw": ens_raw,
            "final": final_fc,
        })
        state = {"scale": scale, "last_calibrated_target": last_cal_target}
        existing_origins.add(origin_date)
        ran += 1

    if ran:
        log(f"  {key} walk-forward backtest completed: +{ran} origin days ({time.time() - t_all:.1f}s)")
    return entries, state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="雙層自我進化＋多因子股市未來 5 日預測（台股・納指・標普500・費半・美債10Y・TLT）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="輸出預測 JSON 路徑（預設 data/forecast.json）")
    ap.add_argument("--history", default=DEFAULT_HIST, help="歷史帳本 JSON 路徑（預設 data/forecast_history.json）")
    ap.add_argument("--kronos-dir", default=os.environ.get("KRONOS_DIR", ""), help="shiyu-coder/Kronos 原始碼目錄")
    ap.add_argument("--backfill-origins", type=int, default=8, help="冷啟動歷史滾動回測天數（預設 8 日 = 40 筆樣本，0 為停用）")
    ap.add_argument("--force", action="store_true", help="忽略既有日期快取，強制重算所有標的")
    ap.add_argument("--mock", action="store_true", help="本機測試模式（不載入 PyTorch/Kronos 與外部外生抓價）")
    args = ap.parse_args(argv)

    existing_out = load_json_dict(args.out)
    existing_indices = existing_out.get("indices") if isinstance(existing_out.get("indices"), dict) else {}

    ledger = load_json_dict(args.history)
    ledger_indices = ledger.get("indices") if isinstance(ledger.get("indices"), dict) else {}

    fetched: dict[str, tuple[str, str, object, str, list[dict]]] = {}
    intraday_map: dict[str, bool] = {}
    need_infer: list[str] = []
    now_utc = dt.datetime.now(dt.timezone.utc)

    for key, name, symbol, cal_mod, unit in TARGETS:
        log(f"Fetching {key} ({symbol})...")
        rows = fetch_ohlcv(symbol)
        if len(rows) < MIN_BARS:
            warn(f"forecast fetch insufficient bars for {key} ({symbol}): got {len(rows)} < {MIN_BARS}; keeping existing entry")
            continue
        last_date = rows[-1]["date"]
        last_close = round(float(rows[-1]["close"]), 2)
        intraday = is_market_intraday(key, last_date, now_utc)
        intraday_map[key] = intraday
        fetched[key] = (name, symbol, cal_mod, unit, rows)
        hist_entries = (ledger_indices.get(key) or {}).get("entries") or []
        close_map_check = {
            r["date"]: float(r["close"])
            for r in rows
            if not (intraday and r["date"] == last_date)
        }
        res_cnt = len(collect_resolved_samples([r for r in hist_entries if r.get("origin_date", "") < last_date], close_map_check))
        need_bf = args.backfill_origins > 0 and res_cnt < RIDGE_MIN_SAMPLES
        if args.force or need_bf or not has_valid_v2_forecast(existing_indices.get(key), last_date, last_close, intraday, hist_entries):
            need_infer.append(key)
        else:
            log(f"  {key} already up to date ({last_date}, close={last_close}, intraday={intraday}, samples={res_cnt}); skipping inference")

    if not fetched and not existing_indices:
        warn("forecast: all market fetches failed and no existing forecast.json; skipping")
        return 0

    if not need_infer and existing_indices and all(k in existing_indices for k, *_ in TARGETS):
        log(f"forecast: all {len(TARGETS)} targets already up to date; no change")
        return 0

    exo = fetch_exogenous_bundle(skip_remote=args.mock)
    log(f"Exogenous remote series loaded: {sorted((exo.get('series') or {}).keys())}")

    predictor = None
    if need_infer and not args.mock:
        try:
            predictor = load_kronos_predictor(args.kronos_dir)
        except Exception as e:
            warn(f"forecast: failed to load Kronos-small model ({e}); leaving existing data unchanged")
            return 0

    new_indices: dict[str, dict] = {}
    new_ledger_indices: dict[str, dict] = {}
    all_active_tags: set[str] = set()
    any_updated = False

    for key, name, symbol, cal_mod, unit in TARGETS:
        prev_ledger_obj = ledger_indices.get(key) if isinstance(ledger_indices.get(key), dict) else {}
        prev_entries = list(prev_ledger_obj.get("entries") or [])
        prev_state = dict(prev_ledger_obj.get("state") or {})

        if key not in fetched:
            if key in existing_indices:
                new_indices[key] = existing_indices[key]
            if prev_ledger_obj:
                new_ledger_indices[key] = prev_ledger_obj
            continue

        _, _, _, _, rows = fetched[key]
        last_row = rows[-1]
        last_date = last_row["date"]
        last_close = round(float(last_row["close"]), 2)
        history = [{"date": r["date"], "close": round(float(r["close"]), 2)} for r in rows[-HISTORY_DAYS:]]

        if key not in need_infer and key in existing_indices:
            new_indices[key] = existing_indices[key]
            new_ledger_indices[key] = prev_ledger_obj
            for t in (existing_indices[key].get("calibration") or {}).get("signals") or []:
                all_active_tags.add(t)
            continue

        is_intraday = intraday_map.get(key, False)
        close_map = {
            r["date"]: float(r["close"])
            for r in rows
            if not (is_intraday and r["date"] == last_date)
        }
        past_entries = [r for r in prev_entries if r.get("origin_date", "") < last_date]
        resolved = collect_resolved_samples(past_entries, close_map)

        # 若尚未累積滿 20 筆有效對答案樣本，自動執行零前視偏差歷史滾動回測暖機，先回測校準再預測今日
        if args.backfill_origins > 0 and len(resolved) < RIDGE_MIN_SAMPLES:
            try:
                prev_entries, prev_state = backfill_walk_forward(
                    key, rows, cal_mod, exo, fetched, prev_entries, prev_state,
                    predictor, args.mock, n_origins=args.backfill_origins,
                )
                past_entries = [r for r in prev_entries if r.get("origin_date", "") < last_date]
                resolved = collect_resolved_samples(past_entries, close_map)
            except Exception as e:
                warn(f"forecast walk-forward backfill failed for {key} ({e}); continuing with existing history")

        weights = update_ensemble_weights(resolved)
        ridge_model = fit_ridge_corrector(resolved)
        scale, hit_rate_80, last_cal_target = update_conformal_scale(resolved, prev_state)

        features, vol_ctx = build_index_context(key, rows, exo, fetched)
        all_active_tags.update(vol_ctx["active_tags"])
        f_dates = next_trading_days(last_date, cal_mod, PRED_LEN)

        try:
            t0 = time.time()
            kronos_fc = (
                predict_kronos_mock(key, rows, f_dates)
                if args.mock
                else predict_kronos(predictor, key, rows, f_dates)
            )
            mom_fc = predict_momentum_vol(rows, f_dates, vol_ctx)
            mr_fc = predict_mean_revert(rows, f_dates, vol_ctx)
            model_preds = {
                "kronos": kronos_fc,
                "momentum_vol": mom_fc,
                "mean_revert": mr_fc,
            }
            ens_raw, final_fc = fuse_and_calibrate(
                model_preds, weights, ridge_model, features, scale, last_close
            )
            dt_s = time.time() - t0

            dom_key = max(MODEL_KEYS, key=lambda k: weights[k])
            calibration = {
                "samples": len(resolved),
                "warmup_target": WARMUP_SAMPLES,
                "hit_rate_80": hit_rate_80,
                "scale": scale,
                "weights": weights,
                "dominant_model": MODEL_DISPLAY[dom_key],
                "dominant_weight": round(float(weights[dom_key]), 4),
                "signals": vol_ctx["active_tags"],
            }

            new_indices[key] = {
                "name": name,
                "symbol": symbol,
                "unit": unit,
                "last_date": last_date,
                "last_close": last_close,
                "is_intraday": is_intraday,
                "history": history,
                "forecast": final_fc,
                "calibration": calibration,
            }

            ledger_entry = {
                "origin_date": last_date,
                "last_close": last_close,
                "features": features,
                "models": model_preds,
                "ensemble_raw": ens_raw,
                "final": final_fc,
            }
            new_ledger_indices[key] = {
                "state": {
                    "scale": scale,
                    "last_calibrated_target": last_cal_target,
                },
                "entries": upsert_ledger(prev_entries, ledger_entry),
            }

            any_updated = True
            hr_txt = f"{hit_rate_80 * 100:.1f}%" if hit_rate_80 is not None else "warmup"
            session_tag = "盤中" if is_intraday else "收盤"
            log(
                f"  {key} ({last_date} {session_tag}={last_close}) -> D+5 {final_fc[-1]['date']} "
                f"[{final_fc[-1]['low']}, {final_fc[-1]['mid']}, {final_fc[-1]['high']}] | "
                f"samples={len(resolved)} hit80={hr_txt} scale={scale} "
                f"dom={MODEL_DISPLAY[dom_key]}({weights[dom_key]:.2f}) "
                f"signals={len(vol_ctx['active_tags'])} ({dt_s:.1f}s)"
            )
        except Exception as e:
            warn(f"forecast inference failed for {key} ({e}); keeping existing entry if available")
            if key in existing_indices:
                new_indices[key] = existing_indices[key]
            if prev_ledger_obj:
                new_ledger_indices[key] = prev_ledger_obj

    if not any_updated or not new_indices:
        log("forecast: no indices updated; leaving files unchanged")
        return 0

    now_tst = dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M")
    out_payload = {
        "updated_at_tst": now_tst,
        "model": MODEL_LABEL,
        "exogenous_signals": sorted(all_active_tags),
        "indices": new_indices,
    }
    ledger_payload = {
        "updated_at_tst": now_tst,
        "retention_days": LEDGER_MAX_DAYS,
        "indices": new_ledger_indices,
    }

    write_json_atomic(args.out, out_payload)
    write_json_atomic(args.history, ledger_payload)
    log(f"forecast: wrote {args.out} and {args.history} ({len(new_indices)} indices, signals={len(all_active_tags)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
