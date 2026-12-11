#!/usr/bin/env python3
"""Cheap gate for scheduled runs: print run=false when data/latest.json already
holds today's final data (all four index cards, OTC stocks present, and the
full-session middle line no longer pending). Otherwise run=true."""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo


def decide() -> tuple[bool, str]:
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    if now.weekday() >= 5:
        return False, "weekend"
    if now.hour < 13:
        return False, "before the TW close (US-index runs only)"
    try:
        j = json.load(open("data/latest.json", encoding="utf-8"))
    except Exception as e:
        return True, f"no readable latest.json ({e})"
    if j.get("date") != now.date().isoformat():
        return True, f"latest.json is {j.get('date')}, today is {now.date()}"
    idx = {r.get("symbol"): r for r in j.get("indices") or []}
    missing = [s for s in ("TAIEX", "TX", "TXF", "OTC") if s not in idx]
    if missing:
        return True, f"today's cards missing: {missing}"
    if any(r.get("middle_pending") for r in idx.values()):
        return True, "full-session middle line still pending"
    if not (j.get("counts") or {}).get("tpex"):
        return True, "OTC stocks missing"
    # 確認「選股回查」當日收盤三策略（利弗莫爾、第一根大陽線、Kronos）皆已完成，避免任一步驟短暫失敗而整日漏跑
    today_iso = now.date().isoformat()
    try:
        pidx = json.load(open("data/picks/index.json", encoding="utf-8"))
        if pidx.get("last") != today_iso:
            return True, f"picks index is {pidx.get('last')}, want {today_iso}"
    except Exception as e:
        return True, f"no readable picks index.json ({e})"
    try:
        plm = json.load(open("data/picks/livermore.json", encoding="utf-8"))
        if plm.get("date") != today_iso:
            return True, f"livermore close is {plm.get('date')}, want {today_iso}"
    except Exception as e:
        return True, f"no readable livermore.json ({e})"
    try:
        py = json.load(open(f"data/picks/y{now.year}.json", encoding="utf-8"))
        today_rows = py.get(today_iso) or []
        if any(r.get("k") is None and not r.get("kna") for r in today_rows):
            return True, "today's Kronos close predictions still pending"
    except Exception:
        pass
    try:
        gen = datetime.fromisoformat(j.get("generated_at"))
    except Exception:
        return True, "no generated_at"
    # Same-day exchange figures can still be revised in the early evening;
    # keep refreshing until one run has completed at/after 19:00 Taipei.
    if gen.astimezone(ZoneInfo("Asia/Taipei")).hour < 19:
        return True, f"generated {gen:%H:%M}, refresh until a post-19:00 run"
    return False, "today's data already final"


def decide_us() -> tuple[bool, str]:
    """US indices are independent of the TW session: run when us.json is older
    than the latest finished US session (S&P 500 / Nasdaq Composite / PHLX Semiconductor)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import us_calendar as uc
    want = uc.last_completed_session().isoformat()
    try:
        j = json.load(open("data/us.json", encoding="utf-8"))
    except Exception as e:
        return True, f"no readable us.json ({e})"
    have = {r.get("symbol"): r.get("date") for r in j.get("indices") or []}
    stale = [s for s in ("SPX", "IXIC", "SOX") if (have.get(s) or "") < want]
    if stale:
        return True, f"US session {want} missing for {stale}"
    return False, f"US data already has {want}"


def decide_fear() -> tuple[bool, str]:
    """台股恐慌度：最近一個（已收盤的）交易日還沒寫進 data/fear/tw_ind.csv 就跑。"""
    from datetime import timedelta
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    d = now.date() if now.hour >= 14 else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    try:
        last = open("data/fear/tw_ind.csv").read().strip().splitlines()[-1].split(",")[0]
    except Exception as e:
        return True, f"no tw_ind.csv ({e})"
    if last >= d.isoformat():
        return False, f"tw_ind.csv already has {last}"
    return True, f"tw_ind.csv last {last}, want {d}"


def decide_fear_us() -> tuple[bool, str]:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import us_calendar as uc
    want = uc.last_completed_session().isoformat()
    try:
        have = min(json.load(open(f"data/fear/{k}.json", encoding="utf-8"))["asof"] for k in ("us", "sox", "nasdaq"))
    except Exception as e:
        return True, f"no fear us/sox/nasdaq json ({e})"
    return (have < want), f"fear us/sox/nasdaq asof {have}, want {want}"



def decide_fear_btc() -> tuple[bool, str]:
    """比特幣恐懼貪婪指數：Alternative.me 每天約台北 08:00（世界標準時間 0 時）公布當日，週末也會更新。"""
    from datetime import timedelta
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    want = now.date() if (now.hour, now.minute) >= (8, 0) else now.date() - timedelta(days=1)
    try:
        have = json.load(open("data/fear/btc.json", encoding="utf-8"))["asof"]
    except Exception as e:
        return True, f"no btc.json ({e})"
    if have >= want.isoformat():
        return False, f"btc.json already has {have}"
    return True, f"btc.json asof {have}, want {want}"


def decide_gamma_tw() -> tuple[bool, str]:
    """台股 TXO Gamma：期交所收盤未平倉約台北 15:00 後公布，當日尚未寫入 data/gamma/latest.json 就跑。"""
    from datetime import timedelta
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    d = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    try:
        j = json.load(open("data/gamma/latest.json", encoding="utf-8"))
        have = ((j.get("markets") or {}).get("tw") or {}).get("date") or ""
    except Exception as e:
        return True, f"no gamma latest.json ({e})"
    if have >= d.isoformat():
        return False, f"gamma tw already has {have}"
    return True, f"gamma tw date {have or '-'}, want {d}"


def decide_gamma_us() -> tuple[bool, str]:
    """美股 SPX / NDX Gamma：美股收盤後若尚未更新至最新美股交易日就跑。"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import us_calendar as uc
    want = uc.last_completed_session().isoformat()
    try:
        j = json.load(open("data/gamma/latest.json", encoding="utf-8"))
        m = j.get("markets") or {}
        have = min(((m.get(k) or {}).get("date") or "") for k in ("spx", "ndx"))
    except Exception as e:
        return True, f"no gamma us data ({e})"
    if have < want:
        return True, f"gamma us date {have or '-'}, want {want}"
    # 已是最新交易日，但 OCC 還沒把 OI 更新到該日收盤（資料標記 oi_rolled=false）→ 收盤後 36 小時內繼續補抓，
    # 直到 OI 更新為止（OI 沒變時 gamma_fetch 不會改檔，不會產生多餘的 commit）
    try:
        from datetime import datetime
        unrolled = any(((m.get(k) or {}).get("oi_rolled") is False) for k in ("spx", "ndx"))
        close = datetime.combine(uc.last_completed_session(), datetime.min.time()).replace(hour=16, tzinfo=uc.NY)
        age_h = (datetime.now(uc.NY) - close).total_seconds() / 3600
    except Exception:
        unrolled, age_h = False, 999
    if unrolled and age_h < 36:
        return True, f"gamma us date {have} but OI not rolled yet ({age_h:.0f}h after close)"
    return False, f"gamma us date {have or '-'}, want {want}"


run, why = decide()
run_fear, why_fear = decide_fear()
run_fear_us, why_fear_us = decide_fear_us()
run_fear_btc, why_fear_btc = decide_fear_btc()
run_gamma_tw, why_gamma_tw = decide_gamma_tw()
run_gamma_us, why_gamma_us = decide_gamma_us()
print(f"gate: run_fear={str(run_fear).lower()} ({why_fear})")
print(f"gate: run_fear_us={str(run_fear_us).lower()} ({why_fear_us})")
print(f"gate: run_fear_btc={str(run_fear_btc).lower()} ({why_fear_btc})")
print(f"gate: run_gamma_tw={str(run_gamma_tw).lower()} ({why_gamma_tw})")
print(f"gate: run_gamma_us={str(run_gamma_us).lower()} ({why_gamma_us})")
run_us, why_us = decide_us()
print(f"gate: run={str(run).lower()} ({why})")
print(f"gate: run_us={str(run_us).lower()} ({why_us})")
out = os.environ.get("GITHUB_OUTPUT")
if out:
    with open(out, "a") as f:
        f.write(f"run={str(run).lower()}\n")
        f.write(f"run_us={str(run_us).lower()}\n")
        f.write(f"run_fear={str(run_fear).lower()}\n")
        f.write(f"run_fear_us={str(run_fear_us).lower()}\n")
        f.write(f"run_fear_btc={str(run_fear_btc).lower()}\n")
        f.write(f"run_gamma_tw={str(run_gamma_tw).lower()}\n")
        f.write(f"run_gamma_us={str(run_gamma_us).lower()}\n")
sys.exit(0)
