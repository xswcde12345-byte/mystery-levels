#!/usr/bin/env python3
"""計算台股（TXO 臺指選擇權）與美股（SPX 標普500、NDX 納指100）的造市商 Gamma 曝險（GEX）。

資料來源（皆公開免金鑰）：
- 台股 TXO：期交所每日選擇權行情 CSV（https://www.taifex.com.tw/cht/3/optDataDown）
  使用收盤結算價以 Black-Scholes 反推隱含波動率（IV）並計算每檔履約價 Gamma。
- 美股 SPX / NDX：CBOE 公開延遲選擇權報價 JSON（https://cdn.cboe.com/api/global/delayed_quotes/options/）
  使用官方揭露的 Open Interest、IV 與 Gamma 計算。

口徑（業界標準 SpotGamma / SqueezeMetrics 慣例）：
- 假設造市商為買權淨多頭（+Gamma）、賣權淨空頭（-Gamma）。
- 淨 GEX（每 1% 漲跌金額曝險）= Σ (+Γ × OI_call × M × S² × 0.01) + Σ (-Γ × OI_put × M × S² × 0.01)
  台股乘數 M = 50（單位：新台幣億元）；美股乘數 M = 100（單位：億美元）。
- 淨 GEX > 0 為「正 Gamma」（造市商高賣低買，壓抑波動）；淨 GEX < 0 為「負 Gamma」（追漲殺跌，放大波動）。

用法：
  python3 scripts/gamma_fetch.py           # 同時更新台股與美股（收盤版）
  python3 scripts/gamma_fetch.py --tw      # 只更新台股（收盤版，同時儲存 TXO 未平倉結構）
  python3 scripts/gamma_fetch.py --us      # 只更新美股（收盤版）
  python3 scripts/gamma_fetch.py --tw-live # 台股盤中即時估算（前日 OI ＋ 盤中加權指數）
  python3 scripts/gamma_fetch.py --us-live # 美股盤中延遲更新（CBOE 即時延遲報價）
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "gamma" / "latest.json"
TW_CHAIN_PATH = ROOT / "data" / "gamma" / "tw_chain.json"
HIST_LIMIT = 60

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SQRT2 = math.sqrt(2.0)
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

def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT2))


def norm_pdf(x: float) -> float:
    return INV_SQRT2PI * math.exp(-0.5 * x * x)


def bs_price(F: float, K: float, T: float, sigma: float, df: float, is_call: bool) -> float:
    if T <= 0.0 or sigma <= 0.0 or F <= 0.0 or K <= 0.0:
        return df * max(0.0, (F - K) if is_call else (K - F))
    s_rt = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / s_rt
    d2 = d1 - s_rt
    if is_call:
        return df * (F * norm_cdf(d1) - K * norm_cdf(d2))
    return df * (K * norm_cdf(-d2) - F * norm_cdf(-d1))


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


def bs_gamma_b(S: float, K: float, T: float, sigma: float, b: float, r: float) -> float:
    """以「遠期／現價比 b = F/S」計算 Gamma（Black-76 對 S 的二階導數）。

    F = S·b；d1 = (ln(F/K) + σ²T/2) / (σ√T)；Γ_S = b · e^(-rT) · φ(d1) / (S·σ·√T)。
    b = e^((r-q)T) 時等同一般 Black-Scholes（bs_gamma）。台指選擇權的遠期價由 Put-Call Parity 反推，
    比現貨低 0.3–0.8%，不能直接假設遠期等於現價。"""
    if S <= 0.0 or K <= 0.0 or T <= 0.0 or sigma <= 0.0 or b <= 0.0:
        return 0.0
    s_rt = sigma * math.sqrt(T)
    if s_rt < 1e-6:
        return 0.0
    d1 = (math.log(S * b / K) + 0.5 * sigma * sigma * T) / s_rt
    if abs(d1) > 10.0:
        return 0.0
    return b * math.exp(-r * T) * norm_pdf(d1) / (S * s_rt)


def contract_gamma(c: dict, s: float, r: float, q: float) -> float:
    """單一合約在標的價 s 的 Gamma；有 basis（遠期比）就用遠期口徑，否則用 r、q 的一般口徑。"""
    b = c.get("b")
    if b:
        return bs_gamma_b(s, c["k"], c["T"], c["iv"], b, r)
    return bs_gamma(s, c["k"], c["T"], c["iv"], r=r, q=q)


def implied_vol(price: float, F: float, K: float, T: float, df: float, is_call: bool) -> float | None:
    if price <= 0.0 or F <= 0.0 or K <= 0.0 or T <= 0.0:
        return None
    intrinsic = df * max(0.0, (F - K) if is_call else (K - F))
    if price <= intrinsic + 1e-6:
        return None
    lo, hi = 0.02, 3.0
    if bs_price(F, K, T, lo, df, is_call) > price:
        return lo
    if bs_price(F, K, T, hi, df, is_call) < price:
        return None
    for _ in range(36):
        mid = 0.5 * (lo + hi)
        val = bs_price(F, K, T, mid, df, is_call)
        if abs(val - price) < 1e-4:
            return mid
        if val > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


# -------------------------- GEX core computation --------------------------

def find_gamma_flip(contracts: list[dict], spot: float, mult: float, r: float, q: float) -> float | None:
    """掃描現價 ±18% 區間，找出總淨 GEX 跨零的翻轉價位（優先取離現價最近的跨零點）。"""
    if not contracts or spot <= 0:
        return None
    # 只用較有影響力的合約加速掃描
    active = [c for c in contracts if c["oi"] > 0 and c["iv"] > 0.01 and c["T"] > 0]
    if not active:
        return None

    def net_gex_at(s: float) -> float:
        tot = 0.0
        scale = mult * s * s * 0.01 / 1e8
        for c in active:
            g = contract_gamma(c, s, r, q)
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
            # 二分法精修跨零點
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
                      max_days: int | None = None, strike_band_pct: float = 0.08) -> dict:
    sub = contracts if max_days is None else [c for c in contracts if c["dte"] <= max_days]
    scale = mult * spot * spot * 0.01 / 1e8  # 億元 (TW) / 億美元 (US) per 1% move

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
            g = contract_gamma(c, spot, r, q)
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
    # 在現價 ±20% 內找。不用「淨 Gamma 最大／最小」：淨值會被另一邊抵消，SPX 曾因此把 Call Wall 標到 7600（買權最大其實在 7000）。
    near_rows = [row for k, row in by_k.items() if abs(k - spot) / spot <= 0.20]
    call_rows = [row for row in near_rows if row["call"] > 0]
    put_rows = [row for row in near_rows if row["put"] < 0]
    call_wall = max(call_rows, key=lambda x: x["call"])["k"] if call_rows else None
    put_wall = min(put_rows, key=lambda x: x["put"])["k"] if put_rows else None
    abs_wall = max(near_rows, key=lambda x: abs(x["net"]))["k"] if near_rows else None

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

    return {
        "net_gex": round(net_gex, 2),
        "call_gex": round(call_gex, 2),
        "put_gex": round(put_gex, 2),
        "regime": "positive" if net_gex >= 0 else "negative",
        "regime_label": "正 Gamma" if net_gex >= 0 else "負 Gamma",
        "call_wall": int(call_wall) if call_wall is not None and float(call_wall).is_integer() else (round(call_wall, 2) if call_wall is not None else None),
        "put_wall": int(put_wall) if put_wall is not None and float(put_wall).is_integer() else (round(put_wall, 2) if put_wall is not None else None),
        "abs_wall": int(abs_wall) if abs_wall is not None and float(abs_wall).is_integer() else (round(abs_wall, 2) if abs_wall is not None else None),
        "oi_call": int(oi_call_tot),
        "oi_put": int(oi_put_tot),
        "pcr_oi": round(oi_put_tot / oi_call_tot, 2) if oi_call_tot > 0 else None,
        "bin_step": bin_step,
        "strikes": strikes,
    }


# -------------------------- Taiwan TXO --------------------------

def load_tw_spot(date_iso: str) -> float | None:
    day_file = ROOT / "data" / "days" / f"{date_iso}.json"
    if day_file.exists():
        try:
            j = json.loads(day_file.read_text(encoding="utf-8"))
            taiex = (j.get("i") or {}).get("TAIEX")
            if isinstance(taiex, list) and len(taiex) >= 4 and taiex[3]:
                return float(taiex[3])
        except Exception:
            pass
    latest_file = ROOT / "data" / "latest.json"
    if latest_file.exists():
        try:
            j = json.loads(latest_file.read_text(encoding="utf-8"))
            if j.get("date") == date_iso:
                for r in j.get("indices") or []:
                    if r.get("symbol") == "TAIEX" and r.get("close"):
                        return float(r["close"])
        except Exception:
            pass
    return None


def infer_txo_spot(rows: list[dict], asof: dt.date) -> float | None:
    """若本地尚無當天加權指數，用最近期尚未到期的選擇權 Put-Call Parity 推估現價。"""
    by_exp: dict[str, dict[float, dict[str, float]]] = {}
    for r in rows:
        exp_s = (r.get("契約到期日") or "").strip()
        if len(exp_s) != 8 or not exp_s.isdigit():
            continue
        exp_d = dt.date(int(exp_s[:4]), int(exp_s[4:6]), int(exp_s[6:8]))
        if exp_d <= asof:
            continue
        k_s = (r.get("履約價") or "").strip()
        p_s = (r.get("結算價") or "").strip()
        cp = (r.get("買賣權") or "").strip()
        try:
            k, p = float(k_s), float(p_s)
        except ValueError:
            continue
        if p <= 0:
            continue
        by_exp.setdefault(exp_s, {}).setdefault(k, {})[cp] = p
    if not by_exp:
        return None
    near_exp = sorted(by_exp.keys())[0]
    pairs = [(k, d["買權"], d["賣權"]) for k, d in by_exp[near_exp].items() if "買權" in d and "賣權" in d]
    if not pairs:
        return None
    k, c, p = min(pairs, key=lambda x: abs(x[1] - x[2]))
    return round(k + (c - p), 2)


def compute_txo_day(date_iso: str, rows: list[dict]) -> dict | None:
    asof = dt.date.fromisoformat(date_iso)
    spot = load_tw_spot(date_iso)
    if not spot:
        # 本地還沒有當天加權指數：當天就先用證交所即時（收盤後＝收盤價），否則才用 Put-Call Parity 粗估
        # （PCP 推出來的是遠期價，通常比現貨低 0.3–0.8%，只當最後手段）
        try:
            if date_iso == dt.datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat():
                sp, sd, _ = fetch_tw_live_spot()
                if sd == date_iso:
                    spot = sp
        except Exception as e:
            warn(f"TW close spot fallback failed: {e}")
    if not spot:
        spot = infer_txo_spot(rows, asof)
    if not spot or spot <= 0:
        return None

    r_rate, q_rate = 0.015, 0.015
    # 先依到期日推算各到期日的隱含遠期價（Put-Call Parity），避免除權息／期現價差造成 IV 失真
    exp_quotes: dict[dt.date, dict[float, dict[str, float]]] = {}
    parsed = []
    for row in rows:
        exp_s = (row.get("契約到期日") or "").strip()
        if len(exp_s) != 8 or not exp_s.isdigit():
            continue
        exp_d = dt.date(int(exp_s[:4]), int(exp_s[4:6]), int(exp_s[6:8]))
        dte = (exp_d - asof).days
        if dte <= 0:
            continue  # 當日到期合約收盤已結算，無後續 Gamma
        oi_s = (row.get("未沖銷契約數") or "").strip()
        k_s = (row.get("履約價") or "").strip()
        p_s = (row.get("結算價") or "").strip()
        cp = (row.get("買賣權") or "").strip()
        if cp not in ("買權", "賣權"):
            continue
        try:
            k = float(k_s)
            price = float(p_s)
            oi = int(oi_s) if oi_s.isdigit() else 0
        except ValueError:
            continue
        if price > 0:
            exp_quotes.setdefault(exp_d, {}).setdefault(k, {})[cp] = price
        if oi <= 0 or abs(k - spot) / spot > 0.35:
            continue
        parsed.append((exp_d, dte, k, price, oi, cp == "買權"))

    if not parsed:
        return None

    exp_fwd: dict[dt.date, float] = {}
    exp_atm_iv: dict[dt.date, float] = {}
    for exp_d, kmap in exp_quotes.items():
        T = max((exp_d - asof).days, 1) / 365.0
        df = math.exp(-r_rate * T)
        pairs = [(k, d["買權"], d["賣權"]) for k, d in kmap.items() if "買權" in d and "賣權" in d]
        if pairs:
            k_atm, c_atm, p_atm = min(pairs, key=lambda x: abs(x[0] - spot))
            F = k_atm + (c_atm - p_atm) / df
            if abs(F - spot) / spot > 0.08:
                F = spot
        else:
            F = spot
        exp_fwd[exp_d] = F
        # 計算該到期日 ATM 基準 IV 作為極價內/極價外反推失敗時的備援
        if pairs:
            k_atm, c_atm, p_atm = min(pairs, key=lambda x: abs(x[0] - F))
            iv_c = implied_vol(c_atm, F, k_atm, T, df, True)
            iv_p = implied_vol(p_atm, F, k_atm, T, df, False)
            ivs = [v for v in (iv_c, iv_p) if v is not None]
            if ivs:
                exp_atm_iv[exp_d] = sum(ivs) / len(ivs)

    contracts = []
    chain_rows = []
    for exp_d, dte, k, price, oi, is_call in parsed:
        T = dte / 365.0
        df = math.exp(-r_rate * T)
        F = exp_fwd.get(exp_d, spot)
        iv = implied_vol(price, F, k, T, df, is_call)
        if iv is None:
            iv = exp_atm_iv.get(exp_d, 0.22)
        basis = F / spot
        g = bs_gamma_b(spot, k, T, iv, basis, r_rate)
        sgn = 1 if is_call else -1
        contracts.append({
            "k": k, "T": T, "dte": dte, "oi": oi, "iv": iv, "gamma": g,
            "sign": float(sgn), "b": basis,
        })
        chain_rows.append([
            int(k) if float(k).is_integer() else round(k, 2),
            exp_d.isoformat(),
            int(oi),
            round(iv, 4),
            sgn,
            round(basis, 5),
        ])

    all_p = summarize_profile(contracts, spot, mult=50.0, r=r_rate, q=q_rate, max_days=None, strike_band_pct=0.07)
    near_p = summarize_profile(contracts, spot, mult=50.0, r=r_rate, q=q_rate, max_days=7, strike_band_pct=0.07)
    flip = find_gamma_flip(contracts, spot, mult=50.0, r=r_rate, q=q_rate)
    flip_pct = round((spot - flip) / flip * 100.0, 2) if flip else None

    obj = {
        "key": "tw",
        "name": "台股（臺指選擇權 TXO）",
        "short": "台股 TXO",
        "spot_name": "加權指數",
        "unit": "億元",
        "currency": "TWD",
        "date": date_iso,
        "asof_note": "收盤",
        "is_live": False,
        "session": "eod",
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "spot": round(spot, 2),
        "gamma_flip": flip,
        "flip_dist_pct": flip_pct,
        "all": all_p,
        "near": near_p,
        "n_contracts": len(contracts),
        "n_expiries": len({c["dte"] for c in contracts}),
        "source": "臺灣期貨交易所（TAIFEX）TXO 每日行情",
    }
    return obj, {"oi_date": date_iso, "spot": round(spot, 2), "contracts": chain_rows}


def fetch_tw_gamma(prev_hist: list[dict]) -> tuple[dict | None, list[dict]]:
    now_tw = dt.datetime.now(ZoneInfo("Asia/Taipei"))
    end_d = now_tw.date()
    # 單次查詢 5 個日曆日（約 3–5 個交易日），避免期交所大範圍查詢逾時
    start_d = end_d - dt.timedelta(days=4)
    body = curl_fetch(
        "https://www.taifex.com.tw/cht/3/optDataDown",
        [
            "-X", "POST",
            "-d", f"down_type=1&commodity_id=TXO&queryStartDate={start_d:%Y/%m/%d}&queryEndDate={end_d:%Y/%m/%d}",
            "-H", "Referer: https://www.taifex.com.tw/cht/3/optDailyMarketView",
        ],
        timeout=50,
    )
    txt = body.decode("cp950", "replace")
    reader = csv.DictReader(io.StringIO(txt))
    by_date: dict[str, list[dict]] = {}
    for row in reader:
        ds = (row.get("交易日期") or "").strip()
        if not ds or "/" not in ds:
            continue
        if (row.get("交易時段") or "").strip() != "一般":
            continue
        parts = ds.split("/")
        if len(parts) != 3:
            continue
        iso = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        by_date.setdefault(iso, []).append(row)

    if not by_date:
        raise RuntimeError("TAIFEX TXO CSV returned no regular-session rows")

    hist_map = {h["date"]: h for h in (prev_hist or []) if isinstance(h, dict) and h.get("date")}
    latest_obj = None
    latest_chain = None
    for iso in sorted(by_date.keys()):
        res = compute_txo_day(iso, by_date[iso])
        if res:
            obj, chain = res
            latest_obj = obj
            latest_chain = chain
            hist_map[iso] = {
                "date": iso,
                "spot": obj["spot"],
                "net_gex": obj["all"]["net_gex"],
                "near_gex": obj["near"]["net_gex"],
                "flip": obj["gamma_flip"],
                "regime": obj["all"]["regime"],
            }
    if latest_chain:
        TW_CHAIN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TW_CHAIN_PATH.write_text(json.dumps(latest_chain, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    hist = [hist_map[d] for d in sorted(hist_map.keys())[-HIST_LIMIT:]]
    return latest_obj, hist


def fetch_tw_live_spot() -> tuple[float, str, str]:
    """取得台股加權指數盤中即時報價，回傳 (spot, date_iso, hhmm)。"""
    try:
        body = curl_fetch(
            "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0",
            ["-H", "Referer: https://mis.twse.com.tw/stock/index.jsp"],
            timeout=15,
        )
        j = json.loads(body.decode("utf-8", "replace"))
        row = (j.get("msgArray") or [None])[0]
        if row:
            z = (row.get("z") or "").strip()
            d = (row.get("d") or "").strip()
            t = (row.get("t") or "").strip()
            if z and z != "-" and len(d) == 8:
                iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                return float(z), iso, t[:5] if len(t) >= 5 else ""
    except Exception as e:
        warn(f"TWSE MIS live spot failed ({e}), trying Yahoo ^TWII")

    body = curl_fetch("https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII?interval=1m&range=1d", timeout=15)
    j = json.loads(body.decode("utf-8", "replace"))
    meta = j["chart"]["result"][0]["meta"]
    px = float(meta["regularMarketPrice"])
    ts = int(meta["regularMarketTime"])
    dt_tw = dt.datetime.fromtimestamp(ts, tz=ZoneInfo("Asia/Taipei"))
    return px, dt_tw.date().isoformat(), dt_tw.strftime("%H:%M")


def fetch_tw_night_quote() -> tuple[float, float, float | None, str] | None:
    """取得期交所台指期近月夜盤即時報價，回傳 (fut_last, fut_ref, spot_ref, hhmm)；未開盤或非近期成交回傳 None。"""
    payload = json.dumps({
        "MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF",
        "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A",
    })
    body = curl_fetch(
        "https://mis.taifex.com.tw/futures/api/getQuoteList",
        [
            "-X", "POST",
            "-H", "Content-Type: application/json",
            "-H", "Referer: https://mis.taifex.com.tw/futures/RegularSession/EquityIndices/FuturesDomestic/",
            "-d", payload,
        ],
        timeout=15,
    )
    j = json.loads(body.decode("utf-8", "replace"))
    qlist = (j.get("RtData") or {}).get("QuoteList") or []
    spot_ref = None
    fut_row = None
    for r in qlist:
        sid = (r.get("SymbolID") or "").strip()
        if sid == "TXF-P":
            try:
                v = float(r.get("CRefPrice") or 0)
                if v > 0:
                    spot_ref = v
            except ValueError:
                pass
        elif sid.startswith("TXF") and sid.endswith("-M") and fut_row is None:
            lp = (r.get("CLastPrice") or "").strip()
            rp = (r.get("CRefPrice") or "").strip()
            if lp and rp:
                fut_row = r
    if not fut_row:
        return None
    if (fut_row.get("Status") or "").strip() == "TC":
        return None
    ct = (fut_row.get("CTime") or "").strip()
    if len(ct) < 6 or not ct[:6].isdigit():
        return None
    now_tw = dt.datetime.now(ZoneInfo("Asia/Taipei"))
    q_min = int(ct[:2]) * 60 + int(ct[2:4])
    now_min = now_tw.hour * 60 + now_tw.minute
    diff_min = (now_min - q_min) % 1440
    if diff_min > 30 and (1440 - diff_min) > 10:
        return None
    f_last = float(fut_row["CLastPrice"])
    f_ref = float(fut_row["CRefPrice"])
    if f_last <= 0 or f_ref <= 0:
        return None
    return f_last, f_ref, spot_ref, f"{ct[:2]}:{ct[2:4]}"


def fetch_tw_live_gamma() -> dict | None:
    """台股盤中／夜盤即時 Gamma 估算：日盤用加權指數，夜盤（15:00–05:00）用台指期夜盤即時價重算。"""
    if not TW_CHAIN_PATH.exists():
        raise RuntimeError(f"missing {TW_CHAIN_PATH}; run --tw once first")
    chain = json.loads(TW_CHAIN_PATH.read_text(encoding="utf-8"))
    oi_date = chain.get("oi_date") or ""
    raw_contracts = chain.get("contracts") or []
    if not raw_contracts:
        raise RuntimeError("tw_chain.json has no contracts")

    now_tw = dt.datetime.now(ZoneInfo("Asia/Taipei"))
    hhmm_int = now_tw.hour * 100 + now_tw.minute
    in_night = (hhmm_int >= 1500) or (hhmm_int <= 505)

    fut_name = None
    fut_price = None
    session = "day"

    if in_night:
        nq = fetch_tw_night_quote()
        if not nq:
            log("gamma TW live: night session not active, skip")
            return None
        f_last, f_ref, spot_ref, hhmm = nq
        base_spot = spot_ref or float(chain.get("spot") or 0)
        if base_spot <= 0:
            return None
        spot = base_spot + (f_last - f_ref)
        live_date = now_tw.date().isoformat()
        fut_name = "夜盤"
        fut_price = round(f_last, 1)
        session = "night"
        is_live = True
        note = f"夜盤 {hhmm}"
        src = f"期交所台指期夜盤 ＋ {oi_date} TXO 未平倉結構"
    else:
        spot, live_date, hhmm = fetch_tw_live_spot()
        closed = live_date != now_tw.date().isoformat() or hhmm_int >= 1340
        is_live = not closed
        session = "eod" if closed else "day"
        oi_md = f"{int(oi_date[5:7])}/{int(oi_date[8:10])}" if len(oi_date) == 10 else oi_date
        note = "收盤" if closed else (f"盤中 {hhmm}" if hhmm else f"盤中（{oi_md} OI）")
        src = f"證交所盤中即時指數 ＋ 期交所 {oi_date} TXO 未平倉結構"

    r_rate, q_rate = 0.015, 0.015
    now_naive = now_tw.replace(tzinfo=None)
    contracts = []
    for item in raw_contracts:
        k, exp_iso, oi, iv, sgn = float(item[0]), item[1], int(item[2]), float(item[3]), float(item[4])
        basis = float(item[5]) if len(item) > 5 else None
        exp_d = dt.date.fromisoformat(exp_iso)
        exp_clock = dt.datetime.combine(exp_d, dt.time(13, 30))
        rem_sec = (exp_clock - now_naive).total_seconds()
        if rem_sec <= 0:
            continue
        dte = max(0, (exp_d - now_tw.date()).days)
        T = max(rem_sec / 3600.0, 0.25) / 8760.0
        c = {"k": k, "T": T, "dte": dte, "oi": oi, "iv": iv, "sign": sgn, "b": basis}
        c["gamma"] = contract_gamma(c, spot, r_rate, q_rate)
        contracts.append(c)

    if not contracts:
        raise RuntimeError("tw live gamma produced 0 active contracts")

    all_p = summarize_profile(contracts, spot, mult=50.0, r=r_rate, q=q_rate, max_days=None, strike_band_pct=0.07)
    near_p = summarize_profile(contracts, spot, mult=50.0, r=r_rate, q=q_rate, max_days=7, strike_band_pct=0.07)
    flip = find_gamma_flip(contracts, spot, mult=50.0, r=r_rate, q=q_rate)
    flip_pct = round((spot - flip) / flip * 100.0, 2) if flip else None

    obj = {
        "key": "tw",
        "name": "台股（臺指選擇權 TXO）",
        "short": "台股 TXO",
        "spot_name": "加權指數",
        "unit": "億元",
        "currency": "TWD",
        "date": live_date,
        "asof_note": note,
        "is_live": is_live,
        "session": session,
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "oi_date": oi_date,
        "spot": round(spot, 2),
        "gamma_flip": flip,
        "flip_dist_pct": flip_pct,
        "all": all_p,
        "near": near_p,
        "n_contracts": len(contracts),
        "n_expiries": len({c["dte"] for c in contracts}),
        "source": src,
    }
    if fut_name and fut_price is not None:
        obj["fut_name"] = fut_name
        obj["fut_price"] = fut_price
    return obj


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
        # 標準月選（SPX / NDX）為第三週五 09:30 ET 開盤結算（AM-settled）；週選（SPXW / NDXP）為 16:00 ET 收盤結算
        exp_time = dt.time(9, 30) if root_sym in ("SPX", "NDX") else dt.time(16, 0)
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

    all_p = summarize_profile(contracts, spot, mult=100.0, r=r_rate, q=q_rate, max_days=None, strike_band_pct=0.06)
    near_p = summarize_profile(contracts, spot, mult=100.0, r=r_rate, q=q_rate, max_days=7, strike_band_pct=0.06)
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


def us_trading_today() -> bool:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import us_calendar
        return us_calendar.is_trading_day(dt.datetime.now(ZoneInfo("America/New_York")).date())
    except Exception:
        return True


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
    ap.add_argument("--tw", action="store_true", help="只更新台股 TXO（收盤版）")
    ap.add_argument("--us", action="store_true", help="只更新美股 SPX / NDX（收盤版）")
    ap.add_argument("--tw-live", action="store_true", help="台股盤中即時估算")
    ap.add_argument("--us-live", action="store_true", help="美股盤中延遲更新")
    ap.add_argument("--in", dest="in_path", default="", help="讀取既有 JSON 路徑（預設 data/gamma/latest.json）")
    ap.add_argument("--out", dest="out_path", default="", help="輸出 JSON 路徑（預設 data/gamma/latest.json）")
    args = ap.parse_args()

    any_flag = args.tw or args.us or args.tw_live or args.us_live
    do_tw = args.tw or (not any_flag)
    do_us = args.us or (not any_flag)
    do_tw_live = args.tw_live
    do_us_live = args.us_live

    in_file = Path(args.in_path) if args.in_path else OUT_PATH
    out_file = Path(args.out_path) if args.out_path else OUT_PATH
    doc = load_existing(in_file)
    markets = doc.setdefault("markets", {})
    history = doc.setdefault("history", {})
    updated_any = False

    if do_tw:
        try:
            tw_obj, tw_hist = fetch_tw_gamma(history.get("tw") or [])
            if tw_obj:
                markets["tw"] = tw_obj
                history["tw"] = tw_hist
                updated_any = True
                log(
                    f"gamma TW ({tw_obj['date']}): spot={tw_obj['spot']} "
                    f"{tw_obj['all']['regime_label']} net={tw_obj['all']['net_gex']:+.2f}億元 "
                    f"(near7d={tw_obj['near']['net_gex']:+.2f}) flip={tw_obj['gamma_flip']} "
                    f"call_wall={tw_obj['all']['call_wall']} put_wall={tw_obj['all']['put_wall']} "
                    f"hist={len(tw_hist)}d"
                )
        except Exception as e:
            warn(f"gamma TW failed (keeping previous data): {e}")

    if do_tw_live:
        try:
            tw_obj = fetch_tw_live_gamma()
            if tw_obj:
                markets["tw"] = tw_obj
                updated_any = True
                log(
                    f"gamma TW LIVE ({tw_obj['date']} {tw_obj['asof_note']}): spot={tw_obj['spot']} "
                    f"{tw_obj['all']['regime_label']} net={tw_obj['all']['net_gex']:+.2f}億元 "
                    f"(near7d={tw_obj['near']['net_gex']:+.2f}) flip={tw_obj['gamma_flip']}"
                )
        except Exception as e:
            warn(f"gamma TW live failed (keeping previous data): {e}")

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
