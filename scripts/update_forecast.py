#!/usr/bin/env python3
"""股市未來預測：以開源金融 K 線基礎模型 Kronos-small（24.7M，純 CPU）
每日盤後預測台股加權（^TWII）、納斯達克（^IXIC）、標普 500（^GSPC）未來 5 個交易日
80% 機率波動區間（P10 下緣 / P50 中位數 / P90 上緣），輸出至 data/forecast.json。

環境變數 KRONOS_DIR 指向 shiyu-coder/Kronos 原始碼目錄（內含 model/）。
上游連線或推論異常時印出 ::warning:: 並保留既有資料（exit 0），避免誤報紅燈信。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tw_calendar  # noqa: E402
import us_calendar  # noqa: E402

DEFAULT_OUT = os.path.join(ROOT, "data", "forecast.json")
TPE = ZoneInfo("Asia/Taipei")

TOKENIZER_ID = "NeoQuasar/Kronos-Tokenizer-base"
MODEL_ID = "NeoQuasar/Kronos-small"
MODEL_LABEL = "Kronos-small (24.7M, 10x sampling)"

MAX_CONTEXT = 512
LOOKBACK = 400          # 250~512 範圍內，保留充裕空間給 pred_len=5
MIN_BARS = 250
HISTORY_DAYS = 30
PRED_LEN = 5
SAMPLE_COUNT = 10
TEMPERATURE = 1.0
TOP_P = 0.9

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
            # yfinance 新版可能回傳 MultiIndex columns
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


def seed_for(key: str, last_date: str) -> int:
    digest = hashlib.sha256(f"kronos-small:{key}:{last_date}".encode("utf-8")).digest()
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


def predict_index_kronos(
    predictor,
    key: str,
    rows: list[dict],
    future_dates: list[dt.date],
) -> list[dict]:
    """對單一指數餵入最近 LOOKBACK 根日 K，批次抽樣 10 條路徑並取 P10/P50/P90。"""
    import numpy as np  # type: ignore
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

    seed = seed_for(key, win[-1]["date"])
    torch.manual_seed(seed)
    np.random.seed(seed)

    # predict_batch 以 batch=SAMPLE_COUNT、sample_count=1 單次平行前向推論取得 10 條獨立採樣軌跡
    sample_dfs = predictor.predict_batch(
        [df] * SAMPLE_COUNT,
        [x_ts] * SAMPLE_COUNT,
        [y_ts] * SAMPLE_COUNT,
        pred_len=len(future_dates),
        T=TEMPERATURE,
        top_p=TOP_P,
        sample_count=1,
        verbose=False,
    )

    last_close = float(win[-1]["close"])
    paths = np.stack([sdf["close"].to_numpy(dtype=float) for sdf in sample_dfs], axis=0)  # (10, 5)
    # 防止極端異常解碼值（如負價或偏離過大）
    paths = np.clip(paths, last_close * 0.5, last_close * 1.5)

    out: list[dict] = []
    for step, fdate in enumerate(future_dates):
        vals = paths[:, step]
        p10, p50, p90 = np.percentile(vals, [10, 50, 90])
        lo = round(float(p10), 2)
        md = round(float(p50), 2)
        hi = round(float(p90), 2)
        lo, md, hi = sorted((lo, md, hi))
        out.append({"date": fdate.isoformat(), "low": lo, "mid": md, "high": hi})
    return out


def predict_index_mock(rows: list[dict], future_dates: list[dt.date]) -> list[dict]:
    """僅供本機沙盒無 PyTorch 環境驗證 JSON 結構與前端畫面用，正式流程不使用。"""
    import math

    closes = [r["close"] for r in rows[-60:]]
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    mu = sum(rets) / max(1, len(rets))
    var = sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1)
    sigma = max(0.006, min(0.03, math.sqrt(var)))
    last_close = closes[-1]
    out: list[dict] = []
    for step, fdate in enumerate(future_dates, start=1):
        mid = last_close * math.exp(mu * step)
        spread = 1.2816 * sigma * math.sqrt(step)  # ~80% 區間 (P10~P90)
        lo = round(mid * math.exp(-spread), 2)
        md = round(mid, 2)
        hi = round(mid * math.exp(spread), 2)
        out.append({"date": fdate.isoformat(), "low": lo, "mid": md, "high": hi})
    return out


def load_existing(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def has_valid_forecast(entry: dict | None, expected_last_date: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("last_date") != expected_last_date:
        return False
    fc = entry.get("forecast")
    hist = entry.get("history")
    if not isinstance(fc, list) or len(fc) != PRED_LEN:
        return False
    if not isinstance(hist, list) or len(hist) < 10:
        return False
    for row in fc:
        if not isinstance(row, dict):
            return False
        if not all(k in row and row[k] is not None for k in ("date", "low", "mid", "high")):
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="以 Kronos-small 更新股市未來 5 日預測 JSON")
    ap.add_argument("--out", default=DEFAULT_OUT, help="輸出 JSON 路徑（預設 data/forecast.json）")
    ap.add_argument("--kronos-dir", default=os.environ.get("KRONOS_DIR", ""), help="shiyu-coder/Kronos 原始碼目錄")
    ap.add_argument("--force", action="store_true", help="忽略既有日期快取，強制重算所有標的")
    ap.add_argument("--mock", action="store_true", help="本機驗證模式（不載入 PyTorch/Kronos，僅測試管線與前端）")
    args = ap.parse_args(argv)

    existing = load_existing(args.out)
    existing_indices = existing.get("indices") if isinstance(existing.get("indices"), dict) else {}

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
        if args.force or not has_valid_forecast(existing_indices.get(key), last_date):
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
    any_updated = False

    for key, name, symbol, cal_mod in TARGETS:
        if key not in fetched:
            if key in existing_indices:
                new_indices[key] = existing_indices[key]
            continue

        _, _, _, rows = fetched[key]
        last_row = rows[-1]
        last_date = last_row["date"]
        last_close = round(float(last_row["close"]), 2)
        history = [{"date": r["date"], "close": round(float(r["close"]), 2)} for r in rows[-HISTORY_DAYS:]]

        if key not in need_infer and key in existing_indices:
            new_indices[key] = existing_indices[key]
            continue

        f_dates = next_trading_days(last_date, cal_mod, PRED_LEN)
        try:
            t0 = time.time()
            if args.mock:
                fc = predict_index_mock(rows, f_dates)
            else:
                fc = predict_index_kronos(predictor, key, rows, f_dates)
            dt_s = time.time() - t0
            log(
                f"  {key} ({last_date} close={last_close}) -> "
                f"{fc[-1]['date']} [{fc[-1]['low']}, {fc[-1]['mid']}, {fc[-1]['high']}] ({dt_s:.1f}s)"
            )
            new_indices[key] = {
                "name": name,
                "symbol": symbol,
                "last_date": last_date,
                "last_close": last_close,
                "history": history,
                "forecast": fc,
            }
            any_updated = True
        except Exception as e:
            warn(f"forecast inference failed for {key} ({e}); keeping existing entry if available")
            if key in existing_indices:
                new_indices[key] = existing_indices[key]

    if not any_updated or not new_indices:
        log("forecast: no indices updated; leaving file unchanged")
        return 0

    payload = {
        "updated_at_tst": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
        "model": MODEL_LABEL,
        "indices": new_indices,
    }

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, args.out)
    log(f"forecast: wrote {args.out} ({len(new_indices)} indices, updated_at_tst={payload['updated_at_tst']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
