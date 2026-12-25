#!/usr/bin/env python3
"""股市未來預測（雙層自我進化純 CPU 架構）：
每日盤後預測台股加權（^TWII）、納斯達克（^IXIC）、標普 500（^GSPC）未來 5 個交易日
80% 機率波動區間（P10 下緣 / P50 中位數 / P90 上緣），輸出至 data/forecast.json，
並以 data/forecast_history.json 滾動記帳最近 90 個交易日供自動對答案與自我校準。

架構（三檔各自獨立演化，0 付費 API、純 CPU）：
- 第一層（Online Ensemble 三模型賽馬）：
  1. kronos：NeoQuasar/Kronos-small（24.7M，20 次採樣固定種子）
  2. momentum_vol：EWMA 動能＋近 20 日實測波動率
  3. mean_revert：20 日均線乖離溫和均值回歸＋歷史波動率
  初始權重 0.50 / 0.30 / 0.20；累積滿 10 筆有效對答案樣本後，依近 20 筆誤差
  （MAE + 80% 區間 pinball loss）指數加權更新，單一權重限制於 [0.10, 0.75]。
- 第二層（輕量殘差糾錯＋共形區間自調）：
  - 滿 20 筆啟動純 numpy Ridge 迴歸殘差校正（依近 5 日漲幅／20 日波動／20 日乖離），
    單日偏移修正封頂於現價 ±1.5%。
  - 滿 10 筆啟動共形區間寬度自調（近 30 筆有效樣本落入率 <75% 乘 1.05 上限 1.8，
    >85% 乘 0.95 下限 0.5），強制驗證 low <= mid <= high 且無負值或 NaN。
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

TOKENIZER_ID = "NeoQuasar/Kronos-Tokenizer-base"
MODEL_ID = "NeoQuasar/Kronos-small"
MODEL_LABEL = "Kronos-small (24.7M, 20x) + 3-Model Ensemble"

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
    ("TWII", "台股加權", "^TWII", tw_calendar),
    ("IXIC", "納斯達克", "^IXIC", us_calendar),
    ("GSPC", "標普 500", "^GSPC", us_calendar),
]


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


# ---------------- Market data fetch ----------------
def fetch_ohlcv_yahoo_http(symbol: str) -> list[dict]:
    """純標準庫備援：從 Yahoo Finance chart v8 抓近 2 年日線 OHLCV。"""
    end_ts = int(time.time()) + 86400
    start_ts = end_ts - 800 * 86400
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
                with urllib.request.urlopen(req, timeout=30) as resp:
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
                if len(rows) >= MIN_BARS:
                    return rows
            except Exception as e:
                if attempt == 2:
                    log(f"  yahoo http fallback failed ({host}, {symbol}): {e}")
                else:
                    time.sleep(2 * (attempt + 1))
    return []


def fetch_ohlcv(symbol: str) -> list[dict]:
    """優先使用 yfinance 抓取近 2 年日線 OHLCV，失敗時自動降級 Yahoo Finance HTTP。"""
    try:
        import yfinance as yf  # type: ignore

        df = yf.download(
            symbol,
            period="2y",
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
            if len(rows) >= MIN_BARS:
                return rows
            log(f"  yfinance returned only {len(rows)} rows for {symbol}; trying HTTP fallback")
    except Exception as e:
        log(f"  yfinance fetch failed for {symbol} ({e}); trying HTTP fallback")

    return fetch_ohlcv_yahoo_http(symbol)


# ---------------- Market features & sanitization ----------------
def compute_market_features(rows: list[dict]) -> dict[str, float]:
    """計算當下盤勢特徵：近 5 日漲幅、20 日年化/日波動率、20 日均線乖離率。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_c = float(closes[-1])
    c5 = float(closes[-6]) if len(closes) >= 6 else float(closes[0])
    ret5 = (last_c / c5 - 1.0) if c5 > 0 else 0.0

    log_rets = np.diff(np.log(np.clip(closes[-21:], 1e-9, None)))
    vol20 = float(np.std(log_rets, ddof=1)) if len(log_rets) >= 2 else 0.01

    ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
    bias20 = (last_c / ma20 - 1.0) if ma20 > 0 else 0.0

    return {
        "ret5": round(float(np.clip(ret5, -0.35, 0.35)), 6),
        "vol20": round(float(np.clip(vol20, 0.002, 0.10)), 6),
        "bias20": round(float(np.clip(bias20, -0.35, 0.35)), 6),
    }


def sanitize_band(date_iso: str, lo: float, md: float, hi: float, ref_close: float) -> dict:
    """強制驗證 low <= mid <= high，且皆為有限正數，防止 NaN / 負值。"""
    ref = max(float(ref_close), 1.0)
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
) -> list[dict]:
    """模型 1：Kronos-small 採樣 20 條獨立軌跡（分兩批各 10 條控管 CPU 記憶體），取 P10/P50/P90。"""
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
    remaining = SAMPLE_COUNT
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
    paths = np.stack(all_paths, axis=0)  # (20, 5)
    paths = np.clip(paths, last_close * 0.5, last_close * 1.5)

    out: list[dict] = []
    for step, fdate in enumerate(future_dates):
        p10, p50, p90 = np.percentile(paths[:, step], [10, 50, 90])
        out.append(sanitize_band(fdate.isoformat(), p10, p50, p90, last_close))
    return out


def predict_kronos_mock(key: str, rows: list[dict], future_dates: list[dt.date]) -> list[dict]:
    """僅供本機沙盒無 PyTorch 環境測試管線用，正式流程不使用。"""
    rng = np.random.default_rng(seed_for(key, rows[-1]["date"], salt=99))
    closes = np.array([float(r["close"]) for r in rows[-60:]], dtype=float)
    rets = np.diff(np.log(np.clip(closes, 1e-9, None)))
    mu = float(np.mean(rets))
    sigma = float(np.clip(np.std(rets, ddof=1), 0.005, 0.03))
    last_close = float(closes[-1])
    shocks = rng.normal(mu, sigma, size=(SAMPLE_COUNT, len(future_dates)))
    paths = last_close * np.exp(np.cumsum(shocks, axis=1))
    out: list[dict] = []
    for step, fdate in enumerate(future_dates):
        p10, p50, p90 = np.percentile(paths[:, step], [10, 50, 90])
        out.append(sanitize_band(fdate.isoformat(), p10, p50, p90, last_close))
    return out


def predict_momentum_vol(rows: list[dict], future_dates: list[dt.date]) -> list[dict]:
    """模型 2：EWMA 動能＋近 20 日實測波動率（純 numpy 統計派）。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_close = float(closes[-1])
    log_rets = np.diff(np.log(np.clip(closes, 1e-9, None)))

    # EWMA 動能（alpha=0.18，等同約 10 日指數移動平均），並將單日漂移限縮於 ±0.8% 防暴衝
    alpha = 0.18
    ewma_mu = float(log_rets[0]) if len(log_rets) else 0.0
    for r in log_rets[1:]:
        ewma_mu = alpha * float(r) + (1.0 - alpha) * ewma_mu
    ewma_mu = float(np.clip(ewma_mu, -0.008, 0.008))

    recent20 = log_rets[-20:] if len(log_rets) >= 20 else log_rets
    sigma20 = float(np.std(recent20, ddof=1)) if len(recent20) >= 2 else 0.01
    sigma20 = float(np.clip(sigma20, 0.004, 0.045))

    out: list[dict] = []
    # 動能隨預測天數溫和衰減（0.88^h），避免 5 日外推過衝
    cum_drift = 0.0
    for step, fdate in enumerate(future_dates, start=1):
        cum_drift += ewma_mu * (0.88 ** (step - 1))
        mid = last_close * math.exp(cum_drift)
        half = Z_80 * sigma20 * math.sqrt(step)
        lo = mid * math.exp(-half)
        hi = mid * math.exp(half)
        out.append(sanitize_band(fdate.isoformat(), lo, mid, hi, last_close))
    return out


def predict_mean_revert(rows: list[dict], future_dates: list[dt.date]) -> list[dict]:
    """模型 3：溫和均值回歸基線（20 日均線乖離收斂＋歷史波動率，防極端暴衝）。"""
    closes = np.array([float(r["close"]) for r in rows[-65:]], dtype=float)
    last_close = float(closes[-1])
    log_rets = np.diff(np.log(np.clip(closes, 1e-9, None)))

    ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
    log_gap = math.log(max(last_close, 1e-9) / max(ma20, 1e-9))

    sig20 = float(np.std(log_rets[-20:], ddof=1)) if len(log_rets) >= 20 else 0.01
    sig60 = float(np.std(log_rets[-60:], ddof=1)) if len(log_rets) >= 5 else sig20
    sigma = float(np.clip(0.4 * sig20 + 0.6 * sig60, 0.004, 0.045))

    kappa = 0.08  # 每日溫和收斂 8% 乖離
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

    # 解 sum(clip(w0_i - tau, lo, hi)) == 1.0（單調遞減，必有唯一解）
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

    # 四捨五入到小數後 4 位並校正尾差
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
            # 確認 3 個子模型與最終預測都有對應步數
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
    eta = 1.2  # 溫和指數加權係數
    raw = {
        mk: math.exp(-eta * (mean_loss[mk] / avg_l - min_rel))
        for mk in MODEL_KEYS
    }
    return project_bounded_weights(raw, WEIGHT_MIN, WEIGHT_MAX)


def fit_ridge_corrector(resolved: list[dict], l2_alpha: float = 5.0):
    """純 numpy Ridge 迴歸殘差糾錯器（滿 20 筆啟動），預測 (actual - ens_mid) / last_close。"""
    if len(resolved) < RIDGE_MIN_SAMPLES:
        return None
    X_rows = []
    y_rows = []
    for s in resolved:
        f = s["features"]
        X_rows.append([
            float(f.get("ret5", 0.0)),
            float(f.get("vol20", 0.01)),
            float(f.get("bias20", 0.0)),
            float(s["step"]) / float(PRED_LEN),
        ])
        y_rows.append((s["actual"] - s["ens_mid"]) / max(s["last_close"], 1.0))

    X = np.array(X_rows, dtype=float)
    y = np.array(y_rows, dtype=float)
    mu_x = np.mean(X, axis=0)
    sd_x = np.std(X, axis=0)
    sd_x = np.where(sd_x < 1e-8, 1.0, sd_x)
    Xn = (X - mu_x) / sd_x

    # 加入截距項（不懲罰截距）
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
    x = np.array([
        float(features.get("ret5", 0.0)),
        float(features.get("vol20", 0.01)),
        float(features.get("bias20", 0.0)),
        float(step) / float(PRED_LEN),
    ], dtype=float)
    xn = (x - mu_x) / sd_x
    val = float(beta[0] + np.dot(beta[1:], xn))
    if not math.isfinite(val):
        return 0.0
    return float(np.clip(val, -BIAS_CAP_REL, BIAS_CAP_REL))


def update_conformal_scale(resolved: list[dict], prev_state: dict) -> tuple[float, float | None, str | None]:
    """共形區間寬度自調（滿 10 筆啟動）：
    - 統計近 20~30 筆有效樣本落入 [low, high] 命中率
    - 僅在出現新的對答案目標日時調整一次 scale，避免同日重複縮放
    """
    n = len(resolved)
    prev_scale = float(prev_state.get("scale", 1.0))
    prev_scale = float(np.clip(prev_scale, SCALE_MIN, SCALE_MAX))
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
    """第一層加權融合 + 第二層殘差偏移與共形寬度校準。"""
    ensemble_raw: list[dict] = []
    final_fc: list[dict] = []

    for step_idx in range(PRED_LEN):
        date_iso = model_preds["kronos"][step_idx]["date"]
        lo_ens = sum(weights[m] * float(model_preds[m][step_idx]["low"]) for m in MODEL_KEYS)
        md_ens = sum(weights[m] * float(model_preds[m][step_idx]["mid"]) for m in MODEL_KEYS)
        hi_ens = sum(weights[m] * float(model_preds[m][step_idx]["high"]) for m in MODEL_KEYS)
        raw_row = sanitize_band(date_iso, lo_ens, md_ens, hi_ens, last_close)
        ensemble_raw.append(raw_row)

        # Layer 2: Ridge 偏移修正（±1.5% 封頂）＋共形寬度縮放
        bias_rel = predict_ridge_bias(ridge_model, features, step_idx + 1)
        md_cal = raw_row["mid"] + bias_rel * last_close
        half_lo = max(0.0, raw_row["mid"] - raw_row["low"]) * scale
        half_hi = max(0.0, raw_row["high"] - raw_row["mid"]) * scale
        lo_cal = max(0.01, md_cal - half_lo)
        hi_cal = max(lo_cal, md_cal + half_hi)
        final_fc.append(sanitize_band(date_iso, lo_cal, md_cal, hi_cal, last_close))

    return ensemble_raw, final_fc


# ---------------- I/O & Main ----------------
def load_json_dict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def has_valid_v2_forecast(entry: dict | None, expected_last_date: str, hist_entries: list[dict]) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("last_date") != expected_last_date:
        return False
    fc = entry.get("forecast")
    hist = entry.get("history")
    cal = entry.get("calibration")
    if not isinstance(fc, list) or len(fc) != PRED_LEN:
        return False
    if not isinstance(hist, list) or len(hist) < 10:
        return False
    if not isinstance(cal, dict) or "weights" not in cal or "dominant_model" not in cal:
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="雙層自我進化股市未來 5 日預測（Kronos-small 20x + 三模型賽馬）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="輸出預測 JSON 路徑（預設 data/forecast.json）")
    ap.add_argument("--history", default=DEFAULT_HIST, help="歷史帳本 JSON 路徑（預設 data/forecast_history.json）")
    ap.add_argument("--kronos-dir", default=os.environ.get("KRONOS_DIR", ""), help="shiyu-coder/Kronos 原始碼目錄")
    ap.add_argument("--force", action="store_true", help="忽略既有日期快取，強制重算所有標的")
    ap.add_argument("--mock", action="store_true", help="本機測試模式（不載入 PyTorch/Kronos，其餘三模型與演化流程皆實跑）")
    args = ap.parse_args(argv)

    existing_out = load_json_dict(args.out)
    existing_indices = existing_out.get("indices") if isinstance(existing_out.get("indices"), dict) else {}

    ledger = load_json_dict(args.history)
    ledger_indices = ledger.get("indices") if isinstance(ledger.get("indices"), dict) else {}

    fetched: dict[str, tuple[str, str, object, list[dict]]] = {}
    need_infer: list[str] = []

    for key, name, symbol, cal_mod in TARGETS:
        log(f"Fetching {key} ({symbol})...")
        rows = fetch_ohlcv(symbol)
        if len(rows) < MIN_BARS:
            warn(f"forecast fetch insufficient bars for {key} ({symbol}): got {len(rows)} < {MIN_BARS}; keeping existing entry")
            continue
        last_date = rows[-1]["date"]
        fetched[key] = (name, symbol, cal_mod, rows)
        hist_entries = (ledger_indices.get(key) or {}).get("entries") or []
        if args.force or not has_valid_v2_forecast(existing_indices.get(key), last_date, hist_entries):
            need_infer.append(key)
        else:
            log(f"  {key} already up to date ({last_date}); skipping inference")

    if not fetched and not existing_indices:
        warn("forecast: all market fetches failed and no existing forecast.json; skipping")
        return 0

    if not need_infer and existing_indices:
        log("forecast: all indices already up to date; no change")
        return 0

    predictor = None
    if need_infer and not args.mock:
        try:
            predictor = load_kronos_predictor(args.kronos_dir)
        except Exception as e:
            warn(f"forecast: failed to load Kronos-small model ({e}); leaving existing data unchanged")
            return 0

    new_indices: dict[str, dict] = {}
    new_ledger_indices: dict[str, dict] = {}
    any_updated = False

    for key, name, symbol, cal_mod in TARGETS:
        prev_ledger_obj = ledger_indices.get(key) if isinstance(ledger_indices.get(key), dict) else {}
        prev_entries = list(prev_ledger_obj.get("entries") or [])
        prev_state = dict(prev_ledger_obj.get("state") or {})

        if key not in fetched:
            if key in existing_indices:
                new_indices[key] = existing_indices[key]
            if prev_ledger_obj:
                new_ledger_indices[key] = prev_ledger_obj
            continue

        _, _, _, rows = fetched[key]
        last_row = rows[-1]
        last_date = last_row["date"]
        last_close = round(float(last_row["close"]), 2)
        history = [{"date": r["date"], "close": round(float(r["close"]), 2)} for r in rows[-HISTORY_DAYS:]]

        if key not in need_infer and key in existing_indices:
            new_indices[key] = existing_indices[key]
            new_ledger_indices[key] = prev_ledger_obj
            continue

        close_map = {r["date"]: float(r["close"]) for r in rows}
        # 避免當日重跑把自己當天的預測也拿來對答案，只對過去 origin_date < last_date 的歷史紀錄評分
        past_entries = [r for r in prev_entries if r.get("origin_date", "") < last_date]
        resolved = collect_resolved_samples(past_entries, close_map)

        weights = update_ensemble_weights(resolved)
        ridge_model = fit_ridge_corrector(resolved)
        scale, hit_rate_80, last_cal_target = update_conformal_scale(resolved, prev_state)

        features = compute_market_features(rows)
        f_dates = next_trading_days(last_date, cal_mod, PRED_LEN)

        try:
            t0 = time.time()
            kronos_fc = (
                predict_kronos_mock(key, rows, f_dates)
                if args.mock
                else predict_kronos(predictor, key, rows, f_dates)
            )
            mom_fc = predict_momentum_vol(rows, f_dates)
            mr_fc = predict_mean_revert(rows, f_dates)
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
            }

            new_indices[key] = {
                "name": name,
                "symbol": symbol,
                "last_date": last_date,
                "last_close": last_close,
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
            log(
                f"  {key} ({last_date} close={last_close}) -> D+5 {final_fc[-1]['date']} "
                f"[{final_fc[-1]['low']}, {final_fc[-1]['mid']}, {final_fc[-1]['high']}] | "
                f"samples={len(resolved)} hit80={hr_txt} scale={scale} "
                f"dom={MODEL_DISPLAY[dom_key]}({weights[dom_key]:.2f}) ({dt_s:.1f}s)"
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
        "indices": new_indices,
    }
    ledger_payload = {
        "updated_at_tst": now_tst,
        "retention_days": LEDGER_MAX_DAYS,
        "indices": new_ledger_indices,
    }

    write_json_atomic(args.out, out_payload)
    write_json_atomic(args.history, ledger_payload)
    log(f"forecast: wrote {args.out} and {args.history} ({len(new_indices)} indices, updated_at_tst={now_tst})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
