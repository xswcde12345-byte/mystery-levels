#!/usr/bin/env python3
"""盤中選股掃描（GitHub Actions 排程，台北 09:03–13:28 約每 30 分鐘）：
1. 利弗莫爾關鍵點：現價創前 120 個交易日最高收盤新高、推估全日量 ≥ 前 20 日均量 x 1.5、
   前 20 日均量 ≥ 150 張、非除權息日、前 20 個交易日內沒出現過同條件；現價已漲停的不列入。
2. 第一根大陽線：沿用 picks_lib.prefilter 與 check 條件（實收股本 ≤ 300 億、現價漲幅 ≥ 5%（見 picks_lib.P）、
   實體 ≥ 3%、上影線 ≤ 50%、推估全日量 ≥ 1,000 張且 ≥ 前 20 日均量 2 倍、突破箱頂、非除權息日）。
   並同步套用「策略二｜雲聰嚴選（盤中版：漲幅 ≥ 8.5%、上影線 ≤ 15%、推估量比 2.0–5.0x、最新台股恐慌 ≤ 75）」。

盤中成交量皆用「推估全日量」：依已交易時間外推（線性與 U 型曲線取較小值）。
結果寫 data/picks/intraday.json（不進 git，只隨網站部署）。
休市日、非盤中時段直接結束並寫 GITHUB_OUTPUT ran=false。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.parse
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import picks_lib as L  # noqa: E402

TZ = ZoneInfo("Asia/Taipei")
OPEN_MIN, SESSION_MIN, ACT_X = 9 * 60, 270, 1.5
CURVE = [(0, 0.0), (5, 0.10), (30, 0.28), (60, 0.38), (90, 0.46), (120, 0.53), (150, 0.60), (180, 0.66),
         (210, 0.72), (240, 0.79), (265, 0.87), (270, 1.0)]       # 經驗假設的 U 型累積量比例（同 Grok Bot 盤中版）
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
UA = "Mozilla/5.0 (X11; Linux x86_64) mystery-levels-picks-intraday"
OUTFILE = os.path.join(L.OUT, "intraday.json")


def load_caps() -> dict:
    """優先使用 cache_picks/caps.json，缺少時即時抓取實收資本額。"""
    capf = os.path.join(L.CACHE, "caps.json")
    if os.path.exists(capf):
        try:
            caps = json.load(open(capf, encoding="utf-8"))
            if len(caps) > 1500:
                return caps
        except Exception:
            pass
    caps = L.fetch_caps()
    if len(caps) > 1500:
        os.makedirs(L.CACHE, exist_ok=True)
        json.dump(caps, open(capf, "w", encoding="utf-8"))
    return caps


def log(m):
    print(m, flush=True)


def set_output(**kw):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            for k, v in kw.items():
                f.write(f"{k}={v}\n")


def curve_frac(m):
    m = max(0, min(SESSION_MIN, m))
    for (a, fa), (b, fb) in zip(CURVE, CURVE[1:]):
        if a <= m <= b:
            return fa + (fb - fa) * (m - a) / (b - a)
    return 1.0


def fnum(x):
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def mis_fetch(keys, batch=50, delay=1.5):
    out, fails = {}, []
    for k in range(0, len(keys), batch):
        chunk = keys[k:k + batch]
        url = f"{MIS}?ex_ch={urllib.parse.quote('|'.join(chunk), safe='|_.')}&json=1&delay=0&_={int(time.time() * 1000)}"
        j = None
        for attempt in range(3):
            try:
                r = subprocess.run(["curl", "-s", "-m", "20", "-A", UA, "-H", "Referer: https://mis.twse.com.tw/stock/index.jsp", url],
                                   capture_output=True, timeout=30).stdout
                j = json.loads(r)
                if j.get("msgArray") is not None:
                    break
            except Exception:
                j = None
            time.sleep(delay * (attempt + 2))
        if not j or j.get("msgArray") is None:
            fails += chunk
            log(f"MIS batch failed ({len(chunk)}): {chunk[0]}...")
            continue
        for m in j["msgArray"]:
            out[m.get("c")] = m
        if k + batch < len(keys):
            time.sleep(delay)
    return out, fails


def parse_quote(m):
    o, h, l, y = fnum(m.get("o")), fnum(m.get("h")), fnum(m.get("l")), fnum(m.get("y"))
    v = fnum(m.get("v"))
    price = fnum(m.get("z"))
    if price is None and isinstance(m.get("trade"), dict):
        price = fnum(m["trade"].get("z"))
    if price is None:
        price = fnum(m.get("pz"))
    if price is None:
        b = fnum((m.get("b") or "").split("_")[0])
        a = fnum((m.get("a") or "").split("_")[0])
        price = (a + b) / 2 if a and b else (b or a)
    if price is None or o is None or v is None:
        return None
    h = max(h or price, price)
    l = min(l or price, price)
    u = fnum(m.get("u")) or (L.limit_up_price(y) if y else None)
    ask = (m.get("a") or "").split("_")[0].strip()
    bid1 = fnum((m.get("b") or "").split("_")[0])
    no_ask = ask in ("", "-") or fnum(ask) is None
    limit = L.is_limit_up(price, official_u=u, no_ask=no_ask, bid1=bid1)
    return dict(price=price, o=o, h=h, l=l, y=y, v=v * 1000, date=m.get("d"), time=m.get("t") or m.get("%"), limit_up=limit)


def main() -> int:
    now = dt.datetime.now(TZ)
    today = f"{now:%Y%m%d}"
    mins = now.hour * 60 + now.minute
    if now.weekday() >= 5 or mins < OPEN_MIN or mins > 14 * 60 + 25:
        log(f"intraday: {now:%F %H:%M} outside trading hours")
        set_output(ran="false")
        return 0
    probe, _ = mis_fetch(["tse_2330.tw", "tse_t00.tw"])
    pq = probe.get("2330") or probe.get("t00")
    if not pq or not pq.get("d"):
        msg = "Intraday quotes (MIS) unavailable; leaving published list unchanged."
        print(f"::warning::{msg}", flush=True)
        log("intraday: MIS unavailable")
        set_output(ran="false")
        return 0
    sess = pq["d"]
    qtime = pq.get("t") or pq.get("%") or "13:30:00"
    if sess != today:
        log(f"intraday: MIS session {sess} != today {today} (holiday?)")
        set_output(ran="false")
        return 0
    L.load_seed()
    L.update_days(now.date() - dt.timedelta(days=1), refetch_days=0)
    dates = [d for d in L.cached_dates() if d < sess and (L.load_day(d) or {}).get("tpok")]
    if len(dates) < L.LIV_LOOK + L.LIV_DEDUP + 1:
        log("intraday: not enough cached days")
        set_output(ran="false")
        return 1
    store = L.build_store(dates + [sess])            # 最後一欄＝今天，先是空的
    t = len(dates)
    codes = sorted(store)
    raw, mx120, avg20, Cf = L.livermore_matrix(store, codes)
    try:
        elapsed = int(qtime.split(":")[0]) * 60 + int(qtime.split(":")[1]) - OPEN_MIN
    except Exception:
        elapsed = mins - OPEN_MIN
    frac_lin = max(1, min(SESSION_MIN, elapsed)) / SESSION_MIN
    frac_cur = max(frac_lin * 0.5, curve_frac(elapsed)) if elapsed < SESSION_MIN else 1.0
    if elapsed >= SESSION_MIN:
        frac_lin = 1.0
    pc = Cf[:, t - 1]
    with np.errstate(invalid="ignore"):
        cand = ((avg20[:, t] >= L.LIV_MIN_AVG) & ~np.isnan(mx120[:, t]) & ~raw[:, t - L.LIV_DEDUP:t].any(axis=1)
                & (mx120[:, t] <= pc * 1.10 + 1e-6))
    cidx = np.where(cand)[0]
    lm_codes = {codes[i]: i for i in cidx}

    # 第一根大陽線盤中預篩（股本 ≤ 300 億 + 前一日以前條件皆符合）
    caps = load_caps()
    fbc_cand = {}
    if caps:
        for code in codes:
            cp = caps.get(code)
            if not cp or cp > L.CAP_LIMIT:
                continue
            pf = L.prefilter(store[code], t)
            if pf is not None:
                fbc_cand[code] = pf
    else:
        log("intraday: warn - caps unavailable, skip first-big-candle scan")

    # 兩組候選股取聯集，合併一次向證交所 MIS 查即時報價
    union_codes = sorted(set(lm_codes) | set(fbc_cand))
    keys = [f"{'tse' if store[c]['exch'] == 'L' else 'otc'}_{c}.tw" for c in union_codes]
    log(f"intraday: session {sess} {qtime}, universe {len(codes)} -> livermore {len(cidx)}, fbc {len(fbc_cand)}, union {len(union_codes)}")
    resp, fails = mis_fetch(keys)

    # 1. 判斷利弗莫爾關鍵點
    rows, quoted, excluded = [], 0, []
    for i in cidx:
        code = codes[i]
        q = parse_quote(resp[code]) if code in resp else None
        if not q or q["date"] != sess:
            continue
        quoted += 1
        proj = min(q["v"] / frac_lin, q["v"] / frac_cur)
        prev_c = store[code]["c"][t - 1]
        xr = bool(q["y"] and prev_c == prev_c and abs(q["y"] / prev_c - 1) > 0.001)
        if (not xr) and q["price"] >= mx120[i, t] and proj >= L.LIV_VX * avg20[i, t] and proj > 0:
            if q.get("limit_up"):
                excluded.append(dict(c=code, n=store[code]["name"], u=q.get("price")))
                continue
            rows.append(dict(c=code, n=store[code]["name"], m=store[code]["exch"]))
    rows.sort(key=lambda r: r["c"])

    # 2. 判斷第一根大陽線（盤中即時）＋ 策略二雲聰嚴選（漲幅 >= 8.5%、上影線 <= 15%、推估量比 2.0–5.0x、恐慌 <= 75）
    fear_score, fear_date = None, None
    try:
        twf = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fear", "tw.json"), encoding="utf-8"))
        fear_score = twf.get("score")
        fear_date = twf.get("asof")
    except Exception as e:
        log(f"intraday: warn - cannot load tw fear: {e}")
    fear_ok = fear_score is not None and float(fear_score) <= 75.0

    fbc_rows, fbc_quoted = [], 0
    P = L.P
    for code, pf in fbc_cand.items():
        q = parse_quote(resp[code]) if code in resp else None
        if not q or q["date"] != sess:
            continue
        fbc_quoted += 1
        Cl, O, H, L_ = q["price"], q["o"], q["h"], q["l"]
        prev_c = pf["pc"]
        xr = bool(q["y"] and prev_c == prev_c and abs(q["y"] / prev_c - 1) > 0.001)
        if xr or q["v"] <= 0:
            continue
        proj = min(q["v"] / frac_lin, q["v"] / frac_cur)
        pct = (Cl / prev_c - 1) * 100
        if pct < P["PCT"] - 1e-9 or proj < P["MIN_VOL"]:
            continue
        body = (Cl - O) / prev_c * 100
        upper = (H - Cl) / (H - L_) if H > L_ else 0.0
        vx = proj / pf["base"] if pf["base"] else 0.0
        bx = pf["box"]
        if body >= P["BODY"] and upper <= P["UPPER"] and vx >= P["VX"] and Cl > bx["top"] * (1 + P["BRK"]):
            row = dict(
                c=code, n=store[code]["name"], m=store[code]["exch"],
                cl=round(Cl, 2), lo=round(L_, 2), pc=round(pct, 2),
                lot=int(round(q["v"] / 1000)),
                plot=int(round(proj / 1000)),
                vx=round(vx, 1),
                up_pct=round(upper * 100, 1),
                bt=round(bx["top"], 2),
                bk=round((Cl / bx["top"] - 1) * 100, 2),
            )
            if q.get("limit_up"):
                row["lu"] = 1
            if fear_ok and pct >= 8.5 and upper <= 0.15 and 2.0 <= round(vx, 1) <= 5.0:
                row["yc"] = 1
            fbc_rows.append(row)
    fbc_rows.sort(key=lambda r: -r["vx"])
    yc_cnt = sum(1 for r in fbc_rows if r.get("yc"))

    out = dict(
        session=f"{sess[:4]}-{sess[4:6]}-{sess[6:]}",
        quote_time=qtime,
        generated_at=dt.datetime.now(TZ).isoformat(timespec="seconds"),
        frac_lin=round(frac_lin, 3),
        frac_cur=round(frac_cur, 3),
        n_cand=len(cidx),
        n_quoted=quoted,
        rows=rows,
        fbc_cand=len(fbc_cand),
        fbc_quoted=fbc_quoted,
        fbc_rows=fbc_rows,
        fear_score=fear_score,
        fear_date=fear_date,
    )
    os.makedirs(L.OUT, exist_ok=True)
    json.dump(out, open(OUTFILE, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"intraday: livermore hits {len(rows)} (quoted {quoted}/{len(cidx)}), fbc hits {len(fbc_rows)} (yuncong {yc_cnt}, fear {fear_score}), failed batches {len(fails)}"
        + (f", excluded {len(excluded)} limit-up" if excluded else ""))
    if rows:
        log("  livermore: " + " ".join(f"{r['c']}{r['n']}" for r in rows))
    if fbc_rows:
        log("  fbc: " + " ".join(f"{r['c']}{r['n']}(+{r['pc']}%,{r['vx']}x{'*' if r.get('yc') else ''})" for r in fbc_rows))
    if excluded:
        log("  excluded limit-up: " + " ".join(f"{r['c']}{r['n']}" for r in excluded))

    # 3. 盤中全市場上市櫃 16 套選股法掃描（補抓其餘個股即時報價並用推估全日量計算）
    try:
        import picks_screener as SCR
        rest_codes = [c for c in codes if c not in resp]
        if rest_codes:
            rest_keys = [f"{'tse' if store[c]['exch'] == 'L' else 'otc'}_{c}.tw" for c in rest_codes]
            more_resp, more_fails = mis_fetch(rest_keys, batch=80, delay=1.1)
            resp.update(more_resp)
            log(f"intraday screener: fetched {len(more_resp)}/{len(rest_codes)} extra live quotes (failed {len(more_fails)})")
        live_filled = 0
        for code in codes:
            q = parse_quote(resp[code]) if code in resp else None
            if not q or q["date"] != sess:
                continue
            proj_v = min(q["v"] / frac_lin, q["v"] / frac_cur) if q["v"] > 0 else 0.0
            a = store[code]
            a["o"][t], a["h"][t], a["l"][t], a["c"][t], a["v"][t] = q["o"], q["h"], q["l"], q["price"], proj_v
            live_filled += 1
        fbc_live_codes = {r["c"] for r in fbc_rows}
        yc_live_codes = {r["c"] for r in fbc_rows if r.get("yc")}
        lm_live_codes = {r["c"] for r in rows}
        scr_live_file = os.path.join(L.OUT, "screener_live.json")
        scr = SCR.build_screener(
            store, dates + [sess], fbc_live_codes, yc_live_codes, lm_live_codes,
            out_file=scr_live_file,
            extra={"live": True, "quote_time": qtime},
            allow_prev_close=True,
        )
        log(f"intraday screener: {scr['date']} {qtime} -> {scr['total']} stocks (live_filled={live_filled})")
    except Exception as e:
        log(f"intraday screener failed ({type(e).__name__}: {e})")

    set_output(ran="true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
