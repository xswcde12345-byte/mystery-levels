#!/usr/bin/env python3
"""DMII 好神通八大排行盤中／盤後自動更新腳本。

1 比 1 對齊本機 dmii_stock_overlay.py 的好神通八大排行公式：
  1. vol_ratio  (量比排行：vol / (prev_vol * elapsed_ratio))
  2. turnover   (高周轉率：vol * 1000 / shares * 100%)
  3. vol_surge  (量放大股：vol_mult = vol / prev_vol，顯示放量倍數)
  4. etf        (ETF 漲跌)
  5. strong     (強勢股)
  6. weak       (弱勢股)
  7. strong_5d  (五日強勢股，自動滾動維護近 10 日收盤基準)
  8. weak_5d    (五日弱勢股)

資料源：
  - 主源：玩股網全市場盤中即時快照 all-quote-info（透過 curl_cffi Chrome 指紋突破 Cloudflare）
  - 備援：台灣證交所 STOCK_DAY_ALL + 櫃買中心 OpenAPI（搭配昨日量快取）
輸出：
  - out/rankings.json（供 stock.html 0.2 秒秒讀）
  - out/close_hist.json（滾動保留近 10 個交易日收盤價與成交張數，自動計算最新 5 日基準與昨日量）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import ssl
import sys
import urllib.request
from pathlib import Path
from typing import Any

TST = dt.timezone(dt.timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
SHARES_FILE = ROOT / "data" / "dmii" / "shares_cache.json"
REF5D_FILE = ROOT / "data" / "dmii" / "ref5d_cache.json"
PREV_VOL_FILE = ROOT / "data" / "dmii" / "prev_vol_cache.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _now_tw() -> dt.datetime:
    return dt.datetime.now(TST)


def _calc_elapsed_ratio(now: dt.datetime) -> float:
    m = now.hour * 60 + now.minute
    if m < 9 * 60 or m >= 13 * 60 + 30:
        return 1.0
    elapsed = max(1, m - 9 * 60)
    return min(1.0, elapsed / 270.0)


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _fetch_wantgoo() -> tuple[list[dict[str, Any]], str]:
    url = "https://www.wantgoo.com/investrue/all-quote-info"
    hdrs = {
        "User-Agent": UA,
        "Referer": "https://www.wantgoo.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    # 1) 優先使用 curl_cffi 偽裝瀏覽器 TLS 指紋（過 Cloudflare）
    try:
        from curl_cffi import requests as cffi_req  # type: ignore

        for imp in ("chrome124", "chrome120", "safari17_0"):
            try:
                r = cffi_req.get(url, headers=hdrs, impersonate=imp, timeout=15)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list) and len(data) > 200:
                        return data, f"wantgoo({imp})"
            except Exception:
                continue
    except Exception:
        pass

    # 2) 標準庫備援
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, list) and len(data) > 200:
            return data, "wantgoo(urllib)"
    except Exception as exc:
        print(f"::warning::wantgoo fetch failed: {exc}", file=sys.stderr)
    return [], ""


def _fetch_twse_tpex_fallback() -> tuple[list[dict[str, Any]], str]:
    ctx = ssl._create_unverified_context()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        req = urllib.request.Request(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers={"User-Agent": UA},
        )
        arr = json.loads(urllib.request.urlopen(req, timeout=18, context=ctx).read().decode("utf-8", "replace"))
        for x in arr:
            code = str(x.get("Code") or "").strip()
            if not code or not code.isdigit() or len(code) < 4:
                continue
            if len(code) != 4 and not code.startswith("00"):
                continue
            try:
                cl = float(str(x.get("ClosingPrice") or "").replace(",", ""))
                chg = float(str(x.get("Change") or "0").replace(",", "").replace("X", "").replace("+", ""))
                vol_s = float(str(x.get("TradeVolume") or "0").replace(",", ""))
            except Exception:
                continue
            pv = round(cl - chg, 2)
            if cl <= 0 or pv <= 0:
                continue
            seen.add(code)
            out.append({
                "id": code,
                "name": str(x.get("Name") or code).strip(),
                "close": cl,
                "previousClose": pv,
                "volume": int(round(vol_s / 1000.0)),
                "previousVolume": 0,
            })
    except Exception as exc:
        print(f"::warning::TWSE fallback failed: {exc}", file=sys.stderr)

    try:
        req = urllib.request.Request(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            headers={"User-Agent": UA},
        )
        arr = json.loads(urllib.request.urlopen(req, timeout=18, context=ctx).read().decode("utf-8", "replace"))
        for y in arr:
            code = str(y.get("SecuritiesCompanyCode") or "").strip()
            if not code or code in seen or not code.isdigit() or len(code) < 4:
                continue
            if len(code) != 4 and not code.startswith("00"):
                continue
            try:
                cl = float(str(y.get("Close") or "").replace(",", ""))
                chg = float(str(y.get("Change") or "0").replace(",", "").replace("+", "").strip())
                vol_s = float(str(y.get("TradingShares") or "0").replace(",", ""))
            except Exception:
                continue
            pv = round(cl - chg, 2)
            if cl <= 0 or pv <= 0:
                continue
            seen.add(code)
            out.append({
                "id": code,
                "name": str(y.get("CompanyName") or code).strip(),
                "close": cl,
                "previousClose": pv,
                "volume": int(round(vol_s / 1000.0)),
                "previousVolume": 0,
            })
    except Exception as exc:
        print(f"::warning::TPEX fallback failed: {exc}", file=sys.stderr)

    return out, ("twse+tpex" if out else "")


def _fmt_price(v: float) -> str:
    s = f"{v:.2f}"
    return s.rstrip("0").rstrip(".")


def main() -> int:
    ap = argparse.ArgumentParser(description="更新 DMII 好神通八大排行 JSON")
    ap.add_argument("--out", required=True, help="輸出 rankings.json 路徑")
    ap.add_argument("--hist", required=True, help="歷史收盤與成交量滾動檔 close_hist.json 路徑")
    args = ap.parse_args()

    now = _now_tw()
    today_iso = now.date().isoformat()
    elapsed_ratio = _calc_elapsed_ratio(now)

    raw_list, src = _fetch_wantgoo()
    if not raw_list:
        raw_list, src = _fetch_twse_tpex_fallback()
    if not raw_list:
        print("::warning::update_dmii_rankings: all sources failed", file=sys.stderr)
        return 1

    shares_raw = _load_json(SHARES_FILE)
    shares_map: dict[str, Any] = shares_raw.get("shares") if isinstance(shares_raw.get("shares"), dict) else shares_raw

    ref5d_raw = _load_json(REF5D_FILE)
    ref5d_static: dict[str, Any] = ref5d_raw.get("prices") if isinstance(ref5d_raw.get("prices"), dict) else ref5d_raw

    prev_vol_raw = _load_json(PREV_VOL_FILE)
    prev_vol_static: dict[str, Any] = prev_vol_raw.get("volumes") if isinstance(prev_vol_raw.get("volumes"), dict) else {}
    ratio_static: dict[str, Any] = prev_vol_raw.get("vol_ratios") if isinstance(prev_vol_raw.get("vol_ratios"), dict) else {}

    hist_path = Path(args.hist)
    hist_obj = _load_json(hist_path)
    hist_days: dict[str, dict[str, list[float]]] = hist_obj.get("days") if isinstance(hist_obj.get("days"), dict) else {}

    # 若有至少 5 個過去交易日，自動以 5 個交易日前收盤當最新 ref5d；否則沿用靜態 ref5d_cache.json
    past_dates = sorted(d for d in hist_days.keys() if d < today_iso)
    ref5d_dynamic: dict[str, float] = {}
    if len(past_dates) >= 5:
        base_d = past_dates[-5]
        for code, pair in hist_days[base_d].items():
            if isinstance(pair, list) and pair and pair[0] > 0:
                ref5d_dynamic[code] = float(pair[0])
    prev_day_vols: dict[str, int] = {}
    if past_dates:
        y_d = past_dates[-1]
        for code, pair in hist_days[y_d].items():
            if isinstance(pair, list) and len(pair) >= 2 and pair[1] > 0:
                prev_day_vols[code] = int(pair[1])

    rows: list[dict[str, Any]] = []
    today_snap: dict[str, list[float]] = {}
    for it in raw_list:
        code = str(it.get("id") or it.get("stockNo") or "").strip()
        if not code or not code.isdigit() or len(code) < 4:
            continue
        is_etf = code.startswith("00")
        if len(code) != 4 and not is_etf:
            continue
        close = float(it.get("close") or it.get("price") or 0)
        prev = float(it.get("flat") or it.get("previousClose") or it.get("yesterdayClose") or 0)
        vol = int(round(float(it.get("volume") or 0)))
        prev_vol = int(round(float(it.get("previousVolume") or it.get("prevVolume") or it.get("yesterdayVolume") or 0)))
        if close <= 0 or prev <= 0:
            continue

        today_snap[code] = [round(close, 2), vol]
        if prev_vol <= 0:
            prev_vol = prev_day_vols.get(code) or int(prev_vol_static.get(code) or 0)

        pct = (close - prev) / prev * 100.0
        vol_mult = (vol / prev_vol) if prev_vol > 0 else float(ratio_static.get(code) or 0.0)
        vol_ratio = (vol / (prev_vol * elapsed_ratio)) if (prev_vol > 0 and elapsed_ratio > 0) else vol_mult
        shares = float(shares_map.get(code) or 0)
        turnover = (vol * 1000.0 / shares * 100.0) if shares > 0 else 0.0
        ref5 = ref5d_dynamic.get(code) or float(ref5d_static.get(code) or 0)
        pct_5d = ((close - ref5) / ref5 * 100.0) if ref5 > 0 else None

        rows.append({
            "code": code,
            "name": str(it.get("name") or code).strip(),
            "is_etf": is_etf,
            "close": close,
            "pct": pct,
            "vol": vol,
            "prev_vol": prev_vol,
            "vol_ratio": vol_ratio,
            "vol_mult": vol_mult,
            "turnover": turnover,
            "pct_5d": pct_5d,
        })

    # 依電腦版 dmii_stock_overlay.py 好神通規則產出八大排行
    def pack(items: list[dict[str, Any]], fmt_fn) -> list[dict[str, Any]]:
        return [
            {
                "code": r["code"],
                "name": r["name"],
                "close": _fmt_price(r["close"]),
                "pct": round(r["pct"], 2),
                "metric": fmt_fn(r),
            }
            for r in items[:50]
        ]

    b_vol_ratio = sorted(
        [r for r in rows if not r["is_etf"] and r["prev_vol"] >= 1000 and r["vol_ratio"] > 0],
        key=lambda r: (r["vol_ratio"], r["vol"]),
        reverse=True,
    )
    b_turnover = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000 and 0 < r["turnover"] < 500],
        key=lambda r: (r["turnover"], r["vol"]),
        reverse=True,
    )
    b_vol_surge = sorted(
        [r for r in rows if not r["is_etf"] and r["prev_vol"] >= 500 and r["vol"] >= 1000 and (r["vol_mult"] >= 1.5 or r["vol_ratio"] >= 1.8)],
        key=lambda r: (r["vol_mult"], r["vol"]),
        reverse=True,
    )
    if not b_vol_surge:
        b_vol_surge = sorted(
            [r for r in rows if not r["is_etf"] and r["vol"] >= 1000 and r["vol_mult"] > 1.0],
            key=lambda r: (r["vol_mult"], r["vol"]),
            reverse=True,
        )
    b_etf = sorted(
        [r for r in rows if r["is_etf"] and r["vol"] >= 500],
        key=lambda r: (r["pct"], r["vol"]),
        reverse=True,
    )
    b_strong = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000],
        key=lambda r: (r["pct"], r["vol"]),
        reverse=True,
    )
    b_weak = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 1000],
        key=lambda r: (r["pct"], -r["vol"]),
    )
    b_strong_5d = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 500 and r["pct_5d"] is not None],
        key=lambda r: (r["pct_5d"], r["vol"]),
        reverse=True,
    )
    b_weak_5d = sorted(
        [r for r in rows if not r["is_etf"] and r["vol"] >= 500 and r["pct_5d"] is not None],
        key=lambda r: (r["pct_5d"], -r["vol"]),
    )

    boards = {
        "vol_ratio": {"col_label": "量比", "items": pack(b_vol_ratio, lambda r: f"{r['vol_ratio']:.2f}x")},
        "turnover": {"col_label": "周轉率%", "items": pack(b_turnover, lambda r: f"{r['turnover']:.2f}%")},
        "vol_surge": {"col_label": "放量倍數", "items": pack(b_vol_surge, lambda r: f"{r['vol_mult']:.2f}x")},
        "etf": {"col_label": "成交張數", "items": pack(b_etf, lambda r: f"{r['vol']:,}")},
        "strong": {"col_label": "成交張數", "items": pack(b_strong, lambda r: f"{r['vol']:,}")},
        "weak": {"col_label": "成交張數", "items": pack(b_weak, lambda r: f"{r['vol']:,}")},
        "strong_5d": {"col_label": "5日漲跌", "items": pack(b_strong_5d, lambda r: f"{r['pct_5d']:+.1f}%")},
        "weak_5d": {"col_label": "5日漲跌", "items": pack(b_weak_5d, lambda r: f"{r['pct_5d']:+.1f}%")},
    }

    now_hm = now.strftime("%H:%M:%S")
    payload = {
        "schema": "dmii-rankings-v1",
        "date": today_iso,
        "updated_at": now_hm,
        "updated_tst": now.strftime("%Y-%m-%d %H:%M"),
        "source": src,
        "elapsed_ratio": round(elapsed_ratio, 3),
        "total_symbols": len(rows),
        "boards": boards,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # 盤後 (>= 13:30) 滾動保存當日收盤與張數至 close_hist.json（保留近 10 日）
    if (now.hour > 13 or (now.hour == 13 and now.minute >= 30)) and today_snap:
        hist_days[today_iso] = today_snap
        keep = sorted(hist_days.keys())[-10:]
        hist_days = {k: hist_days[k] for k in keep}
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(json.dumps({"updated_tst": now.strftime("%Y-%m-%d %H:%M"), "days": hist_days}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    counts = {k: len(v["items"]) for k, v in boards.items()}
    print(f"[update_dmii_rankings] OK src={src} symbols={len(rows)} elapsed={elapsed_ratio:.2f} counts={counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
