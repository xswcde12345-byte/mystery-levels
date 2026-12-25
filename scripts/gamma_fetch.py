#!/usr/bin/env python3
"""計算美股（SPX 標普500、NDX 納指100）的造市商 Gamma 曝險（GEX）。

資料來源（皆公開免金鑰）：
- CBOE 公開延遲選擇權報價 JSON（https://cdn.cboe.com/api/global/delayed_quotes/options/）
  使用官方揭露的 Open Interest 與 IV 以 Black-Scholes 重算每檔履約價 Gamma。
- Yahoo Finance 美股期貨（ES=F / NQ=F）5 分鐘 K 線，非正盤時段對齊 CBOE 收盤時刻推算即時現價。

口徑（業界標準 SpotGamma / SqueezeMetrics 慣例）：
- 假設造市商為買權淨多頭（+Gamma）、賣權淨空頭（-Gamma）。
- 淨 GEX（每 1% 漲跌金額曝險）= Σ (+Γ × OI_call × 100 × S² × 0.01) + Σ (-Γ × OI_put × 100 × S² × 0.01)（單位：億美元）。
- 淨 GEX > 0 為「正 Gamma」（易走區間震盪）；淨 GEX < 0 為「負 Gamma」（易走大單邊）。

用法：
  python3 scripts/gamma_fetch.py --us      # 更新美股 SPX / NDX（收盤版）
  python3 scripts/gamma_fetch.py --us-live # 美股正盤延遲 / 期貨即時更新
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "gamma" / "latest.json"
HIST_LIMIT = 60

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

INV_SQRT2PI = 1.0 / math.sqrt(2.0 * math.pi)
OCC_RE = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"::warning::{msg}", flush=True)


def curl_fetch(url: str, extra: list[str] | None = None, timeout: int = 25) -> bytes:
    cmd = ["curl", "-sSL", "-m", str(timeout), "-A", CHROME_UA, "-w", "\n%{http_code}"]
    if extra:
        cmd.extend(extra)
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    out = r.stdout
    code = out.rsplit(b"\n", 1)[-1].decode("ascii", "ignore").strip()
    body = out.rsplit(b"\n", 1)[0]
    if r.returncode != 0 or code != "200" or not body:
        raise RuntimeError(f"HTTP {code} rc={r.returncode} for {url}")
    return body


# -------------------------- Black-Scholes helpers --------------------------

def norm_pdf(x: float) -> float:
    return INV_SQRT2PI * math.exp(-0.5 * x * x)


def bs_gamma(S: float, K: float, T: float, sigma: float, r: float = 0.0, q: float = 0.0) -> float:
    if S <= 0.0 or K <= 0.0 or T <= 0.0 or sigma <= 0.0:
        return 0.0
    s_rt = sigma * math.sqrt(T)
    if s_rt < 1e-6:
        return 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / s_rt
    if abs(d1) > 10.0:
        return 0.0
    return math.exp(-q * T) * norm_pdf(d1) / (S * s_rt)


# -------------------------- GEX core computation --------------------------

def find_gamma_flip(contracts: list[dict], spot: float, mult: float, r: float, q: float) -> float | None:
    """掃描現價 ±18% 區間，找出總淨 GEX 跨零的翻轉價位（優先取離現價最近的跨零點）。"""
    if not contracts or spot <= 0:
        return None
    active = [c for c in contracts if c["oi"] > 0 and c["iv"] > 0.01 and c["T"] > 0]
    if not active:
        return None

    def net_gex_at(s: float) -> float:
        tot = 0.0
        scale = mult * s * s * 0.01 / 1e8
        for c in active:
            g = bs_gamma(s, c["k"], c["T"], c["iv"], r=r, q=q)
            if g == 0.0:
                continue
            tot += c["sign"] * g * c["oi"] * scale
        return tot

    lo_s, hi_s = spot * 0.82, spot * 1.18
    steps = 72
    grid = [lo_s + (hi_s - lo_s) * i / steps for i in range(steps + 1)]
    vals = [net_gex_at(s) for s in grid]
    crossings = []
    for i in range(steps):
        v0, v1 = vals[i], vals[i + 1]
        if v0 == 0.0:
            if (i > 0 and vals[i - 1] != 0.0) or v1 != 0.0:
                crossings.append(grid[i])
        elif (v0 < 0.0 < v1) or (v0 > 0.0 > v1):
            a, b, va = grid[i], grid[i + 1], v0
            for _ in range(18):
                m = 0.5 * (a + b)
                vm = net_gex_at(m)
                if vm == 0.0:
                    a = b = m
                    break
                if (va < 0.0 and vm < 0.0) or (va > 0.0 and vm > 0.0):
                    a, va = m, vm
                else:
                    b = m
            crossings.append(0.5 * (a + b))
    if not crossings:
        return None
    best = min(crossings, key=lambda x: abs(x - spot))
    return round(best, 2)


def summarize_profile(contracts: list[dict], spot: float, mult: float, r: float, q: float,
                      max_days: int | None = None, strike_band_pct: float = 0.08,
                      wall_band_pct: float = 0.20) -> dict:
    sub = contracts if max_days is None else [c for c in contracts if c["dte"] <= max_days]
    scale = mult * spot * spot * 0.01 / 1e8  # 億美元 per 1% move

    by_k: dict[float, dict] = {}
    call_gex = 0.0
    put_gex = 0.0
    oi_call_tot = 0
    oi_put_tot = 0

    for c in sub:
        oi = c["oi"]
        if oi <= 0:
            continue
        g = c.get("gamma")
        if not g or g <= 0.0:
            g = bs_gamma(spot, c["k"], c["T"], c["iv"], r=r, q=q)
        gex = c["sign"] * g * oi * scale
        if c["sign"] > 0:
            call_gex += gex
            oi_call_tot += oi
        else:
            put_gex += gex
            oi_put_tot += oi

        k = c["k"]
        row = by_k.get(k)
        if row is None:
            row = {"k": k, "call": 0.0, "put": 0.0, "net": 0.0, "oi_c": 0, "oi_p": 0}
            by_k[k] = row
        if c["sign"] > 0:
            row["call"] += gex
            row["oi_c"] += oi
        else:
            row["put"] += gex
            row["oi_p"] += oi
        row["net"] = row["call"] + row["put"]

    net_gex = call_gex + put_gex
    # Call Wall＝買權 Gamma 最大的履約價、Put Wall＝賣權 Gamma 最大（最負）的履約價（SpotGamma 慣用口徑），
    # 優先在現價 ±wall_band_pct 內掃描，避免深價外樂透單搶走近月／0DTE 牆位；若單側為空則獨立回退至 ±20%。
    wide_rows = [row for k, row in by_k.items() if abs(k - spot) / spot <= 0.20]
    near_rows = [row for k, row in by_k.items() if abs(k - spot) / spot <= wall_band_pct]
    call_rows = [row for row in near_rows if row["call"] > 0] or [row for row in wide_rows if row["call"] > 0]
    put_rows = [row for row in near_rows if row["put"] < 0] or [row for row in wide_rows if row["put"] < 0]
    call_wall = max(call_rows, key=lambda x: x["call"])["k"] if call_rows else None
    put_wall = min(put_rows, key=lambda x: x["put"])["k"] if put_rows else None
    call_above_rows = [row for row in call_rows if row["k"] > spot]
    put_below_rows = [row for row in put_rows if row["k"] < spot]
    call_wall_above = max(call_above_rows, key=lambda x: x["call"])["k"] if call_above_rows else None
    put_wall_below = min(put_below_rows, key=lambda x: x["put"])["k"] if put_below_rows else None
    abs_base = near_rows or wide_rows
    abs_wall = max(abs_base, key=lambda x: abs(x["net"]))["k"] if abs_base else None

    # 取現價附近 ±strike_band_pct 的履約價供前端繪製雙向柱狀圖；若檔位過密則自動按整數間距彙整
    band_rows = [
        row for k, row in sorted(by_k.items())
        if abs(k - spot) / spot <= strike_band_pct and (abs(row["net"]) > 1e-4 or row["oi_c"] + row["oi_p"] > 0)
    ]
    bin_step = 0
    if len(band_rows) > 38:
        lo_k, hi_k = band_rows[0]["k"], band_rows[-1]["k"]
        span = max(hi_k - lo_k, 1.0)
        for cand in (10, 25, 50, 100, 200, 250, 500, 1000):
            if span / cand <= 36:
                bin_step = cand
                break
        if bin_step == 0:
            bin_step = 1000
        grouped: dict[float, dict] = {}
        for row in band_rows:
            bk = round(row["k"] / bin_step) * bin_step
            g = grouped.get(bk)
            if g is None:
                g = {"k": bk, "call": 0.0, "put": 0.0, "net": 0.0, "oi_c": 0, "oi_p": 0}
                grouped[bk] = g
            g["call"] += row["call"]
            g["put"] += row["put"]
            g["net"] += row["net"]
            g["oi_c"] += row["oi_c"]
            g["oi_p"] += row["oi_p"]
        band = [grouped[k] for k in sorted(grouped.keys())]
    else:
        band = band_rows

    strikes = [
        {
            "k": int(row["k"]) if float(row["k"]).is_integer() else round(row["k"], 2),
            "net": round(row["net"], 3),
            "call": round(row["call"], 3),
            "put": round(row["put"], 3),
            "oi_c": int(row["oi_c"]),
            "oi_p": int(row["oi_p"]),
        }
        for row in band
    ]

    def _fmt_k(v):
        if v is None:
            return None
        return int(v) if float(v).is_integer() else round(v, 2)

    return {
        "net_gex": round(net_gex, 2),
        "call_gex": round(call_gex, 2),
        "put_gex": round(put_gex, 2),
        "regime": "positive" if net_gex >= 0 else "negative",
        "regime_label": "正 Gamma" if net_gex >= 0 else "負 Gamma",
        "call_wall": _fmt_k(call_wall),
        "put_wall": _fmt_k(put_wall),
        "call_wall_above": _fmt_k(call_wall_above),
        "put_wall_below": _fmt_k(put_wall_below),
        "abs_wall": _fmt_k(abs_wall),
        "oi_call": int(oi_call_tot),
        "oi_put": int(oi_put_tot),
        "pcr_oi": round(oi_put_tot / oi_call_tot, 2) if oi_call_tot > 0 else None,
        "bin_step": bin_step,
        "strikes": strikes,
    }


# -------------------------- US SPX / NDX (CBOE) --------------------------

def _us_close_hm(d: dt.date) -> int:
    """回傳美股當日表定收盤時間（HHMM）：常見半日市（7/3、感恩節翌日、12/24）為 1300，其餘 1600。"""
    if d.month == 7 and d.day == 3 and d.weekday() < 5:
        return 1300
    if d.month == 12 and d.day == 24 and d.weekday() < 5:
        return 1300
    if d.month == 11 and d.weekday() == 4:
        # 感恩節（11 月第 4 個週四）的隔天週五
        first = dt.date(d.year, 11, 1)
        first_thu = 1 + (3 - first.weekday()) % 7
        thanksgiving = dt.date(d.year, 11, first_thu + 21)
        if d == thanksgiving + dt.timedelta(days=1):
            return 1300
    return 1600


def fetch_us_futures_quote(fut_sym: str, base_unix: int = 0) -> tuple[float, float, int] | None:
    """抓取 Yahoo Finance 美股期貨即時報價（ES=F / NQ=F），回傳 (price, base_price, unix_ts)。

    base_price 會從 5 分鐘 K 線中對齊 CBOE 最後成交時刻（base_unix）對應的期貨價，
    避免直接用 Yahoo chartPreviousClose 在美東 16:15–23:59 重複疊加當日漲跌幅或產生 CME 結算基差。
    """
    try:
        body = curl_fetch(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{fut_sym}?interval=5m&range=5d",
            timeout=15,
        )
        j = json.loads(body.decode("utf-8", "replace"))
        res = j["chart"]["result"][0]
        meta = res["meta"]
        px = float(meta.get("regularMarketPrice") or 0)
        ts = int(meta.get("regularMarketTime") or 0)
        if px <= 0 or ts <= 0:
            return None

        base_px = 0.0
        if base_unix > 0:
            stamps = res.get("timestamp") or []
            closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            best_diff = 10**9
            for t, c in zip(stamps, closes):
                if c is None or c <= 0:
                    continue
                # 優先找 [base_unix - 1800, base_unix + 300] 內最接近 CBOE ltt 時刻的期貨 bar
                if base_unix - 1800 <= t <= base_unix + 300:
                    diff = abs(t - base_unix)
                    if diff < best_diff:
                        best_diff = diff
                        base_px = float(c)
            if base_px <= 0:
                # 放寬到 +600 秒以內
                for t, c in zip(stamps, closes):
                    if c is None or c <= 0:
                        continue
                    if base_unix - 1800 <= t <= base_unix + 600:
                        diff = abs(t - base_unix)
                        if diff < best_diff:
                            best_diff = diff
                            base_px = float(c)
        if base_px <= 0:
            return None
        return px, base_px, ts
    except Exception as e:
        warn(f"US futures quote {fut_sym} failed: {e}")
    return None


def _extract_yahoo_daily_closes(res: dict) -> list[tuple[dt.date, float]]:
    """從 Yahoo chart result 取出過濾 None 後的 (日期, 收盤價) 日線清單。"""
    meta = res.get("meta") or {}
    off = int(meta.get("gmtoffset") or -18000)
    ts_list = res.get("timestamp") or []
    quotes = (res.get("indicators") or {}).get("quote") or [{}]
    closes = (quotes[0].get("close") if quotes else None) or []
    by_date: dict[dt.date, float] = {}
    for ts, c in zip(ts_list, closes):
        if c is None:
            continue
        val = float(c)
        if val <= 0.0:
            continue
        d = dt.datetime.fromtimestamp(int(ts) + off, dt.timezone.utc).date()
        by_date[d] = val
    return sorted(by_date.items(), key=lambda x: x[0])


def fetch_vol_alert(key: str, spot: float, prev_hist: list[dict], asof_date: dt.date,
                    session: str = "eod", rth_spot: float | None = None,
                    rth_date: dt.date | None = None) -> dict | None:
    """抓取 Yahoo Finance VIX（SPX）或 VXN（NDX）5 日日線並計算軋空背離警示。

    優先取 Yahoo interval=1d&range=5d 中 indicators.quote[0].close 過濾 None 後的最後兩筆
    （closes[-1] vs closes[-2]）計算日漲跌幅；若指數最新正盤日於 Yahoo 日線仍為 None，
    則以同日 CBOE 正盤價補齊當日收盤，抓不到兩筆時才退回 regularMarketPrice / chartPreviousClose。
    任何網路或解析失敗皆降級回傳 None，不中斷主流程。
    """
    is_spx = (key == "spx")
    vol_sym = "VIX" if is_spx else "VXN"
    vol_url_sym = "%5EVIX" if is_spx else "%5EVXN"
    idx_url_sym = "%5EGSPC" if is_spx else "%5ENDX"
    try:
        v_body = curl_fetch(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{vol_url_sym}?interval=1d&range=5d",
            timeout=15,
        )
        v_res = json.loads(v_body.decode("utf-8", "replace"))["chart"]["result"][0]
        v_meta = v_res.get("meta") or {}
        v_bars = _extract_yahoo_daily_closes(v_res)
        v_last_date: dt.date | None = None
        if len(v_bars) >= 2:
            v_last_date, v_val = v_bars[-1]
            _, v_prev = v_bars[-2]
        else:
            v_val = float(v_meta.get("regularMarketPrice") or 0.0)
            v_prev = float(v_meta.get("previousClose") or v_meta.get("chartPreviousClose") or 0.0)
        if v_val <= 0.0 or v_prev <= 0.0:
            return None
        chg_pts = round(v_val - v_prev, 2)
        chg_pct = round((v_val - v_prev) / v_prev * 100.0, 2)

        # 優先取 Yahoo ^GSPC / ^NDX 5 日日線過濾 None 後的最後兩筆；
        # 若 Yahoo 最新正盤日欄位仍為 None（例如盤後尚未填入 ^GSPC 當日 close），以同日 CBOE 正盤價補齊當日值
        s_val = 0.0
        prev_spot = 0.0
        target_d = rth_date or v_last_date or asof_date
        try:
            s_body = curl_fetch(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{idx_url_sym}?interval=1d&range=5d",
                timeout=15,
            )
            s_res = json.loads(s_body.decode("utf-8", "replace"))["chart"]["result"][0]
            s_meta = s_res.get("meta") or {}
            s_bars = _extract_yahoo_daily_closes(s_res)
            if (
                s_bars
                and target_d is not None
                and s_bars[-1][0] < target_d
                and rth_spot is not None
                and rth_spot > 0.0
                and (rth_date is None or rth_date == target_d)
            ):
                s_bars.append((target_d, float(rth_spot)))
            if len(s_bars) >= 2:
                _, s_val = s_bars[-1]
                _, prev_spot = s_bars[-2]
            else:
                s_val = float(s_meta.get("regularMarketPrice") or 0.0)
                prev_spot = float(s_meta.get("previousClose") or s_meta.get("chartPreviousClose") or 0.0)
        except Exception as se:
            warn(f"Yahoo spot quote {idx_url_sym} failed (falling back to history): {se}")

        if s_val > 0.0 and prev_spot > 0.0:
            spot_chg_pct = round((s_val - prev_spot) / prev_spot * 100.0, 2)
        else:
            base_spot = float(rth_spot) if (rth_spot is not None and rth_spot > 0.0) else spot
            if prev_spot <= 0.0 and prev_hist:
                ref_iso = (rth_date or asof_date).isoformat()
                cand = [h for h in prev_hist if isinstance(h, dict) and h.get("spot") and h.get("date") != ref_iso]
                ref = cand[-1] if cand else prev_hist[-1]
                if isinstance(ref, dict) and ref.get("spot"):
                    prev_spot = float(ref["spot"])
            spot_chg_pct = round((base_spot - prev_spot) / prev_spot * 100.0, 2) if prev_spot > 0.0 else 0.0

        if spot_chg_pct >= 0.8 and (chg_pct >= 2.0 or chg_pts >= 0.5):
            level = "alert"
            label = "軋空背離高警戒"
            reason = "指數大漲但波動率未跌反升，留意上方買權軋空助漲與急回風險"
        elif spot_chg_pct >= 0.4 and (chg_pct > 0.0 or chg_pts >= 0.3):
            level = "watch"
            label = "軋空背離留意"
            reason = "指數上漲且波動率逆勢走高，留意上方負 Gamma 加速波動"
        else:
            level = "normal"
            label = "波動率正常"
            reason = ""

        return {
            "symbol": vol_sym,
            "value": round(v_val, 2),
            "chg_pts": chg_pts,
            "chg_pct": chg_pct,
            "spot_chg_pct": spot_chg_pct,
            "is_rth_close": session == "futures",
            "level": level,
            "label": label,
            "reason": reason,
        }
    except Exception as e:
        warn(f"Yahoo {vol_sym} vol_alert failed (degrading to null): {e}")
        return None


def fetch_cboe_gamma(cboe_sym: str, key: str, name: str, short: str, spot_name: str,
                     prev_hist: list[dict], use_futures: bool = False) -> tuple[dict | None, list[dict]]:
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{cboe_sym}.json"
    body = curl_fetch(url, ["-H", "Referer: https://www.cboe.com/", "-H", "Origin: https://www.cboe.com"], timeout=30)
    j = json.loads(body.decode("utf-8", "replace"))
    data = j.get("data") or {}
    spot = data.get("current_price") or data.get("close")
    if not spot or float(spot) <= 0:
        raise RuntimeError(f"CBOE {cboe_sym} missing spot price")
    spot = float(spot)
    rth_spot = spot

    ts_raw = (j.get("timestamp") or "").strip()  # CBOE 報價檔產生時間（UTC，例如 "2026-12-11 08:12:10"）
    ltt = (data.get("last_trade_time") or "").strip()  # 指數最後成交時間（美東，例如 "2026-12-10T16:14:59"）
    now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    asof_date = now_et.date()
    asof_note = "延遲報價"
    ltt_dt_et = None
    if ltt and len(ltt) >= 10:
        try:
            asof_date = dt.date.fromisoformat(ltt[:10])
            if len(ltt) >= 19:
                ltt_dt_et = dt.datetime.fromisoformat(ltt[:19]).replace(tzinfo=ZoneInfo("America/New_York"))
        except ValueError:
            pass
    elif ts_raw and len(ts_raw) >= 10:
        try:
            asof_date = dt.date.fromisoformat(ts_raw[:10])
        except ValueError:
            pass

    # 判斷該份 CBOE 快照是否已收盤：
    # 考量 15 分鐘延遲與半日市（13:00 ET），須以 ltt 時刻已達收盤（或距表定收盤已過 30 分鐘）才視為收盤資料。
    close_hm = _us_close_hm(asof_date)
    now_hm = now_et.hour * 100 + now_et.minute
    ltt_hm = (ltt_dt_et.hour * 100 + ltt_dt_et.minute) if ltt_dt_et else -1
    is_live = False
    session = "eod"
    if now_et.date() > asof_date:
        after_close = True
        asof_note = "美東收盤"
    elif now_et.date() == asof_date and (
        (ltt_hm >= close_hm)
        or (now_hm >= close_hm + 30)
    ):
        after_close = True
        asof_note = "美東收盤"
    else:
        after_close = False
        is_live = True
        session = "day"
        t_part = ltt[11:16] if len(ltt) >= 16 else now_et.strftime("%H:%M")
        asof_note = f"美東盤中 {t_part}"

    fut_name = None
    fut_price = None
    # 非美股正盤時段，若啟用期貨模式且 ES=F / NQ=F 近 30 分鐘內有實際成交且晚於 CBOE 最後成交時間，
    # 則以「期貨現價 / CBOE 最後成交時刻對應的期貨價」推算即時現價（消除跨日雙倍計價與 CME 結算基差）。
    if use_futures and after_close and ltt_dt_et is not None:
        fut_sym = "ES=F" if key == "spx" else "NQ=F"
        ltt_unix = int(ltt_dt_et.timestamp())
        fq = fetch_us_futures_quote(fut_sym, base_unix=ltt_unix)
        if fq:
            f_px, f_base, f_ts = fq
            now_unix = int(dt.datetime.now(dt.timezone.utc).timestamp())
            ratio = f_px / f_base
            if (now_unix - f_ts) <= 1800 and f_ts > ltt_unix + 300 and 0.85 <= ratio <= 1.15:
                spot = spot * ratio
                is_live = True
                session = "futures"
                fut_name = "ES" if key == "spx" else "NQ"
                fut_price = round(f_px, 2)
                f_dt_tw = dt.datetime.fromtimestamp(f_ts, tz=ZoneInfo("Asia/Taipei"))
                asof_note = f"期貨 {f_dt_tw:%H:%M}"
                asof_date = dt.datetime.fromtimestamp(f_ts, tz=ZoneInfo("America/New_York")).date()

    r_rate = 0.042
    q_rate = 0.008 if cboe_sym == "_NDX" else 0.013     # 指數股息率：NDX 約 0.8%、SPX 約 1.3%
    # 距到期的時間：收盤資料以「資料日表定收盤」為起點；盤中／期貨以現在為起點
    close_t = dt.time(close_hm // 100, close_hm % 100)
    clock0 = now_et.replace(tzinfo=None) if is_live else dt.datetime.combine(asof_date, close_t)

    # CBOE 揭露的 Gamma 只有 4 位小數（遠月、NDX 的 Gamma 常被四捨五入成 0.0001 或 0），直接加總會失真，
    # 所以只取 OI 與 IV，Gamma 一律用 Black-Scholes 重算；缺 IV 的合約優先用同到期日、同側（Call/Put）最近履約價的 IV 補。
    raw = []
    iv_by_exp_cp: dict[tuple[dt.date, str], dict[float, float]] = {}
    iv_by_exp: dict[dt.date, dict[float, float]] = {}
    for o in data.get("options") or []:
        sym = (o.get("option") or "").strip()
        m = OCC_RE.match(sym)
        if not m:
            continue
        root_sym, yymmdd, cp, k_raw = m.group(1), m.group(2), m.group(3), m.group(4)
        exp_d = dt.date(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
        # 標準月選（SPX / NDX）為第三週五 09:30 ET 開盤結算（AM-settled）；週選（SPXW / NDXP）依表定收盤時間結算（含半日市 13:00 ET）
        exp_hm = _us_close_hm(exp_d)
        exp_time = dt.time(9, 30) if root_sym in ("SPX", "NDX") else dt.time(exp_hm // 100, exp_hm % 100)
        k = int(k_raw) / 1000.0
        if abs(k - spot) / spot > 0.35:
            continue
        iv = float(o.get("iv") or 0.0)
        oi = float(o.get("open_interest") or 0.0)
        if iv > 0.005:
            iv_by_exp_cp.setdefault((exp_d, cp), {})[k] = iv
            iv_by_exp.setdefault(exp_d, {})[k] = iv
        raw.append((exp_d, exp_time, k, cp, oi, iv))

    contracts = []
    expired_oi = 0.0   # 資料日當天已到期、卻仍帶有 OI 的口數：>0 代表 OCC 還沒把 OI 更新到資料日收盤
    cboe_close_d = ltt_dt_et.date() if ltt_dt_et else asof_date
    for exp_d, exp_time, k, cp, oi, iv in raw:
        if exp_d == cboe_close_d and after_close and oi > 0:
            expired_oi += oi
        if oi <= 0:
            continue
        exp_clock = dt.datetime.combine(exp_d, exp_time)
        rem_sec = (exp_clock - clock0).total_seconds()
        if rem_sec <= 0:
            continue
        dte = max(0, (exp_d - clock0.date()).days)
        T = max(rem_sec / 86400.0, 0.25 / 24.0) / 365.0
        if iv <= 0.005:
            smap = iv_by_exp_cp.get((exp_d, cp))
            if smap:
                nk = min(smap, key=lambda x: abs(x - k))
                iv = smap[nk]
            else:
                smap_all = iv_by_exp.get(exp_d)
                if smap_all:
                    nk = min(smap_all, key=lambda x: abs(x - k))
                    iv = smap_all[nk]
                else:
                    iv = 0.20
        # 一律用 BS 重算 Gamma，確保 summarize_profile 與 find_gamma_flip 口徑完全一致
        g = bs_gamma(spot, k, T, iv, r=r_rate, q=q_rate)
        contracts.append({
            "k": k, "T": T, "dte": dte, "oi": int(oi), "iv": iv, "gamma": g,
            "sign": 1.0 if cp == "C" else -1.0,
        })

    if not contracts:
        raise RuntimeError(f"CBOE {cboe_sym} parsed 0 active contracts")

    # OI 還沒更新：已到期合約仍有 OI（OCC 通常隔天美東清晨才公布前一日 OI）
    oi_rolled = not (after_close and expired_oi > 0)
    if session == "eod" and not oi_rolled:
        asof_note = "美東收盤（OI 為前一日）"

    all_p = summarize_profile(contracts, spot, mult=100.0, r=r_rate, q=q_rate, max_days=None, strike_band_pct=0.06, wall_band_pct=0.20)
    near_p = summarize_profile(contracts, spot, mult=100.0, r=r_rate, q=q_rate, max_days=7, strike_band_pct=0.06, wall_band_pct=0.10)
    has_dte0 = any(c["dte"] == 0 for c in contracts)
    dte0_p = (
        summarize_profile(contracts, spot, mult=100.0, r=r_rate, q=q_rate, max_days=0, strike_band_pct=0.04, wall_band_pct=0.06)
        if has_dte0 else None
    )
    next_expiry_dte = min((c["dte"] for c in contracts), default=None)
    vol_alert = fetch_vol_alert(
        key, spot, prev_hist, asof_date,
        session=session, rth_spot=rth_spot, rth_date=cboe_close_d,
    )
    flip = find_gamma_flip(contracts, spot, mult=100.0, r=r_rate, q=q_rate)
    flip_pct = round((spot - flip) / flip * 100.0, 2) if flip else None

    obj = {
        "key": key,
        "name": name,
        "short": short,
        "spot_name": spot_name,
        "unit": "億美元",
        "currency": "USD",
        "date": asof_date.isoformat(),
        "asof_note": asof_note,
        "is_live": is_live,
        "session": session,
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "oi_rolled": oi_rolled,
        "quote_ts": ts_raw,
        "spot": round(spot, 2),
        "gamma_flip": flip,
        "flip_dist_pct": flip_pct,
        "all": all_p,
        "near": near_p,
        "dte0": dte0_p,
        "next_expiry_dte": next_expiry_dte,
        "vol_alert": vol_alert,
        "n_contracts": len(contracts),
        "n_expiries": len({c["dte"] for c in contracts}),
        "source": f"CBOE 官方延遲選擇權報價（{cboe_sym}）" + (f" ＋ {fut_name} 期貨即時報價" if fut_name else ""),
    }
    if fut_name and fut_price is not None:
        obj["fut_name"] = fut_name
        obj["fut_price"] = fut_price

    hist_map = {h["date"]: h for h in (prev_hist or []) if isinstance(h, dict) and h.get("date")}
    if session == "eod":
        hist_map[asof_date.isoformat()] = {
            "date": asof_date.isoformat(),
            "spot": obj["spot"],
            "net_gex": obj["all"]["net_gex"],
            "near_gex": obj["near"]["net_gex"],
            "flip": obj["gamma_flip"],
            "regime": obj["all"]["regime"],
        }
    hist = [hist_map[d] for d in sorted(hist_map.keys())[-HIST_LIMIT:]]
    return obj, hist


def load_existing(path: Path) -> dict:
    if path.exists():
        try:
            j = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(j, dict):
                return j
        except Exception:
            pass
    return {"markets": {}, "history": {}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--us", action="store_true", help="更新美股 SPX / NDX（收盤版）")
    ap.add_argument("--us-live", action="store_true", help="美股正盤延遲 / 期貨即時更新")
    ap.add_argument("--in", dest="in_path", default="", help="讀取既有 JSON 路徑（預設 data/gamma/latest.json）")
    ap.add_argument("--out", dest="out_path", default="", help="輸出 JSON 路徑（預設 data/gamma/latest.json）")
    args = ap.parse_args()

    do_us = args.us or (not args.us_live)
    do_us_live = args.us_live

    in_file = Path(args.in_path) if args.in_path else OUT_PATH
    out_file = Path(args.out_path) if args.out_path else OUT_PATH
    doc = load_existing(in_file)
    markets = doc.setdefault("markets", {})
    history = doc.setdefault("history", {})
    updated_any = False

    if do_us or do_us_live:
        for sym, key, name, short, spot_name in [
            ("_SPX", "spx", "美股標普500（SPX 選擇權）", "標普500 SPX", "標普500"),
            ("_NDX", "ndx", "美股納指100（NDX 選擇權）", "納指100 NDX", "納指100"),
        ]:
            try:
                obj, hist = fetch_cboe_gamma(
                    sym, key, name, short, spot_name, history.get(key) or [],
                    use_futures=do_us_live,
                )
                old = markets.get(key) or {}
                if do_us and not do_us_live and obj and obj.get("is_live"):
                    # 收盤模式（--us）在美股盤中觸發時不覆寫 main，避免鎖死當日 EOD 與歷史紀錄
                    log(f"gamma {key.upper()} ({obj['date']}): market still open (live), skip EOD write")
                    continue
                if (obj and not obj.get("is_live") and obj.get("oi_rolled") is False
                        and old.get("date") == obj["date"] and not old.get("is_live") and old.get("oi_rolled") is False):
                    log(f"gamma {key.upper()} ({obj['date']}): OI not rolled by OCC yet, keep existing data")
                    continue
                if do_us_live and not do_us and obj and not obj.get("is_live"):
                    # 期貨盤與正盤皆未開盤時不覆寫舊資料
                    log(f"gamma {key.upper()} live: market/futures not active, skip")
                    continue
                if obj:
                    markets[key] = obj
                    history[key] = hist
                    updated_any = True
                    tag = obj.get("session", "eod").upper()
                    log(
                        f"gamma {key.upper()} {tag} ({obj['date']} {obj['asof_note']}): spot={obj['spot']} "
                        f"{obj['all']['regime_label']} net={obj['all']['net_gex']:+.2f}億美元 "
                        f"(near7d={obj['near']['net_gex']:+.2f}) flip={obj['gamma_flip']}"
                    )
            except Exception as e:
                warn(f"gamma {key.upper()} failed (keeping previous data): {e}")

    if not updated_any:
        # 全部來源失敗：保留舊檔，不要寫入新的 generated_at（否則頁面會把舊資料當成剛更新）
        warn("gamma_fetch: nothing updated; leaving the data file unchanged")
        return 0

    doc["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"wrote {out_file} ({out_file.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
