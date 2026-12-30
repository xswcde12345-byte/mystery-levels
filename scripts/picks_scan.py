#!/usr/bin/env python3
"""「選股回查」每日更新（GitHub Actions 內執行）：
1. 補抓官方日線 → 2. 掃描新交易日（及最近 3 日重掃）的第一根大陽線 → 3. 回填前幾日訊號的後續報酬
→ 4. 依台股恐慌指數（data/fear/tw.json）套用「策略二｜雲聰嚴選（強勢鎖籌＋情緒濾網）」與全期統計。
輸出：data/picks/index.json、data/picks/yYYYY.json。
"""
from __future__ import annotations

import bisect
import datetime as dt
import glob
import json
import os
import sys
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "data", "picks")
FEAR_TW = os.path.join(ROOT, "data", "fear", "tw.json")
FIRST = "20210104"
DEFAULT_RULE = "漲幅 ≥ 5%、箱型 ≤ 30%、均線差 ≤ 10%"
YC_PCT = 9.0
YC_VX_LO = 2.0
YC_VX_HI = 5.0
YC_FEAR_MAX = 75.0


def _log(msg: str) -> None:
    print(msg, flush=True)


def iso(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def load_tw_fear() -> tuple[list[str], list[float]]:
    """讀取 data/fear/tw.json 歷史（含最新日），回傳遞增排序之 (dates, scores)。"""
    try:
        j = json.load(open(FEAR_TW, encoding="utf-8"))
        hd = list((j.get("hist") or {}).get("d") or [])
        hs = list((j.get("hist") or {}).get("score") or [])
        pairs = sorted({d: float(s) for d, s in zip(hd, hs) if d and s is not None}.items())
        asof, sc = j.get("asof"), j.get("score")
        if asof and sc is not None and (not pairs or asof > pairs[-1][0]):
            pairs.append((asof, float(sc)))
        return [p[0] for p in pairs], [p[1] for p in pairs]
    except Exception as e:
        _log(f"picks: warn - cannot load {FEAR_TW}: {e}")
        return [], []


def fear_on(d_iso: str, fd: list[str], fs: list[float]) -> float | None:
    """回傳不晚於 d_iso 的最近一筆台股恐慌分數（相容 2021 每週採樣與晚間出檔空窗）。"""
    if not fd:
        return None
    i = bisect.bisect_right(fd, d_iso) - 1
    return fs[i] if i >= 0 else None


def apply_yuncong(rows: dict, fd: list[str], fs: list[float]) -> bool:
    """依雲聰嚴選條件（pc >= 9.0%、2.0 <= vx <= 5.0、恐慌 <= 75）更新所有日期 yc 標記並清除舊 Kronos 欄位；回傳是否有任何變動。"""
    if not fd:
        _log("picks: warn - fear history unavailable, preserving existing yc flags")
        return False
    changed = False
    for d_iso, rs in rows.items():
        score = fear_on(d_iso, fd, fs)
        fear_ok = score is not None and score <= YC_FEAR_MAX
        for r in rs:
            for old_k in ("k", "k10", "kh", "kna"):
                if old_k in r:
                    r.pop(old_k, None)
                    changed = True
            want = bool(fear_ok and r["pc"] >= YC_PCT and YC_VX_LO <= r["vx"] <= YC_VX_HI)
            have = bool(r.get("yc"))
            if want != have:
                changed = True
            if want:
                r["yc"] = 1
            else:
                r.pop("yc", None)
    return changed


def load_picks() -> tuple[dict, dict]:
    """回傳 (rows_by_date{iso: [row]}, index)"""
    rows = {}
    for f in sorted(glob.glob(os.path.join(OUT_DIR, "y*.json"))):
        rows.update(json.load(open(f, encoding="utf-8")))
    try:
        idx = json.load(open(os.path.join(OUT_DIR, "index.json"), encoding="utf-8"))
    except Exception:
        idx = {"d": [], "a": [], "yc": []}
    return rows, idx


def compute_stats(rows: dict) -> dict:
    """全期統計（隨資料重算）：已有 5 日結果的訊號；10 日內 +5% 只計滿 10 日者（以收盤價計）。"""
    def grp(rs):
        r5 = [r["r5"] for r in rs if r.get("r5") is not None]
        mx = [r["mx"] for r in rs if r.get("mx") is not None and r.get("nd", 0) >= 10]
        return dict(n=len(rs), n5=len(r5), up5=round(100 * sum(1 for x in r5 if x > 0) / len(r5), 1) if r5 else None,
                    avg5=round(sum(r5) / len(r5), 2) if r5 else None,
                    hit5=round(100 * sum(1 for x in mx if x >= 5) / len(mx), 1) if mx else None, nh=len(mx))
    allr = [r for rs in rows.values() for r in rs]
    ycp = [r for r in allr if r.get("yc")]
    ycn = [r for r in allr if not r.get("yc")]
    ds = sorted(d for d, rs in rows.items() if rs)
    return dict(all=grp(allr), yc=grp(ycp), yc_not=grp(ycn),
                first=ds[0] if ds else None, last=ds[-1] if ds else None)


def write_picks(rows: dict, trading: list[str], extra: dict | None = None, rule: str = DEFAULT_RULE) -> None:
    """rows: {iso: [row]}；trading: 全部交易日（YYYYMMDD，含無訊號日）。"""
    os.makedirs(OUT_DIR, exist_ok=True)
    by_year: dict[str, dict] = {}
    for d, rs in rows.items():
        if rs:
            by_year.setdefault(d[:4], {})[d] = rs
    for f in glob.glob(os.path.join(OUT_DIR, "y*.json")):
        os.remove(f)
    for y, m in by_year.items():
        with open(os.path.join(OUT_DIR, f"y{y}.json"), "w", encoding="utf-8") as f:
            json.dump(dict(sorted(m.items())), f, ensure_ascii=False, separators=(",", ":"))
    prev = set()
    try:                                                    # 保留已知的交易日（日線快取只有最近 300 天）
        prev = {d.replace("-", "") for d in json.load(open(os.path.join(OUT_DIR, "index.json"), encoding="utf-8"))["d"]}
    except Exception:
        pass
    ds = sorted(set(trading) | prev | {d.replace("-", "") for d in rows})
    ds = [d for d in ds if d >= FIRST]
    idx = {
        "d": [iso(d) for d in ds],
        "a": [len(rows.get(iso(d), [])) for d in ds],
        "yc": [sum(1 for r in rows.get(iso(d), []) if r.get("yc")) for d in ds],
        "updated": dt.datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds"),
        "stats": compute_stats(rows),
        "rule": rule,
    }
    idx.update(extra or {})
    with open(os.path.join(OUT_DIR, "index.json"), "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, separators=(",", ":"))


def make_row(info: dict, out: dict, low: float | None = None) -> dict:
    r = dict(c=info["code"], n=info["name"], m=info["exch"], cl=round(info["close"], 2), pc=round(info["pct"], 2),
             lot=int(round(info["vol"] / 1000)), vx=round(info["vx"], 1), bt=round(info["box_top"], 2),
             bk=round(info["brk"] * 100, 2), r1=out["r1"], r5=out["r5"], mx=out["mx"], mh=out["mh"], nd=out["nd"])
    if low is not None and low == low and low > 0:
        r["lo"] = round(float(low), 2)
    return r


def recompute_yc_only() -> int:
    rows, idx = load_picks()
    fd, fs = load_tw_fear()
    if not fd:
        _log("picks recompute-yc: fear data unavailable, skipped")
        return 0
    changed = apply_yuncong(rows, fd, fs)
    st = compute_stats(rows)
    if not changed and idx.get("stats") == st and "yc" in idx:
        _log(f"picks recompute-yc: no change (yc={st['yc']['n']})")
        return 0
    extra = {"last": idx["last"]} if idx.get("last") else None
    write_picks(rows, [], extra, rule=idx.get("rule") or DEFAULT_RULE)
    _log(f"picks recompute-yc: all={st['all']['n']}, yc={st['yc']['n']} (up5={st['yc']['up5']}%, avg5={st['yc']['avg5']}%, hit5={st['yc']['hit5']}%)")
    return 0


def main() -> int:
    if "--recompute-yc" in sys.argv:
        return recompute_yc_only()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picks_lib as L  # noqa: E402
    today = dt.datetime.now(ZoneInfo("Asia/Taipei")).date()
    L.load_seed()
    L.update_days(today)
    dates = [d for d in L.cached_dates() if (L.load_day(d) or {}).get("tpok")]
    if len(dates) < L.NEED + L.P["DEDUP"] + 1:
        L.log(f"picks: only {len(dates)} cached days, skip")
        return 1
    store = L.build_store(dates)
    os.makedirs(L.OUT, exist_ok=True)
    try:                                              # 利弗莫爾關鍵點（收盤版），失敗不影響其他
        lm = L.livermore_day(store, dates, dates[-1])
        official_u = {}
        try:
            import picks_intraday as IDY
            keys = [f"{'tse' if m == 'L' else 'otc'}_{c}.tw" for c, n, m in lm]
            if keys:
                resp, _ = IDY.mis_fetch(keys)
                for c, n, m in lm:
                    msg = resp.get(c)
                    if not msg:
                        continue
                    u = IDY.fnum(msg.get("u"))
                    if u:
                        official_u[c] = u
        except Exception as e:
            L.log(f"picks: MIS limit-up prices unavailable ({e}), using computed 10% cap")
        kept, excl = L.filter_livermore_limit_up(lm, store, dates, dates[-1], official_u)
        json.dump(dict(date=iso(dates[-1]), basis="收盤價", rows=[dict(c=c, n=n, m=m) for c, n, m in sorted(kept)],
                       generated_at=dt.datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds")),
                  open(os.path.join(L.OUT, "livermore.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
        extra = f" (excluded {len(excl)} limit-up: " + " ".join(f"{c}{n}" for c, n, *_ in excl) + ")" if excl else ""
        L.log(f"picks: livermore {dates[-1]} -> {len(kept)} stocks{extra}")
    except Exception as e:
        L.log(f"picks: livermore failed ({type(e).__name__}: {e})")
    capf = os.path.join(L.CACHE, "caps.json")
    caps = L.fetch_caps()
    if len(caps) > 1500:
        json.dump(caps, open(capf, "w"))
    elif os.path.exists(capf):
        caps = json.load(open(capf))
        L.log("picks: cap fetch failed, using cached caps")
    else:
        print("::warning::picks_scan skipped due to upstream network error: no caps available", flush=True)
        return 0

    rows, idx = load_picks()
    known = set(idx["d"])
    nd = len(dates)
    didx = {d: i for i, d in enumerate(dates)}
    targets = [d for d in dates[-3:]] + [d for d in dates if iso(d) not in known and d >= FIRST]
    targets = sorted(set(targets))
    L.log(f"picks: scanning {targets}")
    res = L.scan_dates(store, dates, caps, targets)
    for d, hits in res.items():
        t = didx[d]
        rows[iso(d)] = [make_row(h, L.outcome(store[h["code"]], t, nd), float(store[h["code"]]["l"][t])) for h in hits]
    # 回填：最近 16 個交易日內的訊號，結果可能還沒滿 10 日
    for d in dates[-16:]:
        if d in res or iso(d) not in rows:
            continue
        t = didx[d]
        for r in rows[iso(d)]:
            a = store.get(r["c"])
            if a is None:
                continue
            o = L.outcome(a, t, nd)
            r.update(r1=o["r1"], r5=o["r5"], mx=o["mx"], mh=o["mh"], nd=o["nd"])
    fd, fs = load_tw_fear()
    apply_yuncong(rows, fd, fs)
    write_picks(rows, dates, dict(last=iso(dates[-1])))
    last_iso = iso(dates[-1])
    yc_today = sum(1 for r in rows.get(last_iso, []) if r.get("yc"))
    L.log(f"picks: last day {dates[-1]}, fbc hits {len(rows.get(last_iso, []))}, yuncong {yc_today}, fear {fear_on(last_iso, fd, fs)}")
    try:
        import picks_screener as SCR
        fbc_codes = {r["c"] for r in rows.get(last_iso, [])}
        yc_codes = {r["c"] for r in rows.get(last_iso, []) if r.get("yc")}
        lm_codes = set()
        try:
            lmj = json.load(open(os.path.join(L.OUT, "livermore.json"), encoding="utf-8"))
            if lmj.get("date") == last_iso:
                lm_codes = {r["c"] for r in (lmj.get("rows") or [])}
        except Exception:
            pass
        scr = SCR.build_screener(store, dates, fbc_codes, yc_codes, lm_codes)
        L.log(f"picks: screener {scr['date']} -> {scr['total']} stocks scanned across {len(scr['strategies'])} strategies")
    except Exception as e:
        L.log(f"picks: screener failed ({type(e).__name__}: {e})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
