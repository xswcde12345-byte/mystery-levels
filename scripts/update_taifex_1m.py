#!/usr/bin/env python3
"""更新期貨雙盤（日盤 mtype=0 ＋ 夜盤 mtype=1）官方即時 1 分 K 快照。

輸出至 dmii-live 分支的 taifex_1m.json，供網頁版 futures.html / dmii-engine.js
與 GitHub tw-kline-data 歷史底圖及 GAS 15 秒即時報價做無縫合併，徹底消除跨盤斷層。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

TST = dt.timezone(dt.timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


def _now_tw() -> dt.datetime:
    return dt.datetime.now(TST).replace(tzinfo=None)


def _taifex_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    data_bytes = json.dumps(payload).encode("utf-8")
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                data=data_bytes,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": UA,
                    "Origin": "https://mis.taifex.com.tw",
                    "Referer": "https://mis.taifex.com.tw/futures/",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.5)
    if last_exc is not None:
        raise last_exc
    return {}


def _parse_cdate(raw: Any) -> dt.date | None:
    if not raw:
        return None
    s = str(raw).strip().replace("/", "").replace("-", "")
    if len(s) == 8 and s.isdigit():
        try:
            return dt.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        except Exception:
            return None
    return None


_TW_HOLIDAYS = {
    dt.date(2026, 12, 25),
    dt.date(2027, 1, 1),
    dt.date(2027, 2, 2), dt.date(2027, 2, 3), dt.date(2027, 2, 4), dt.date(2027, 2, 5),
    dt.date(2027, 2, 8), dt.date(2027, 2, 9), dt.date(2027, 2, 10),
    dt.date(2027, 3, 1),
    dt.date(2027, 4, 5), dt.date(2027, 4, 6), dt.date(2027, 4, 30),
    dt.date(2027, 6, 9),
    dt.date(2027, 9, 15), dt.date(2027, 9, 28),
    dt.date(2027, 10, 11), dt.date(2027, 10, 25),
    dt.date(2027, 12, 24), dt.date(2027, 12, 31),
}


def _is_tw_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in _TW_HOLIDAYS


def _prev_weekday(d: dt.date) -> dt.date:
    cur = d - dt.timedelta(days=1)
    while not _is_tw_trading_day(cur):
        cur -= dt.timedelta(days=1)
    return cur


def _fetch_session_1m(cid: str, mtype: str, now: dt.datetime, apply_last_price: bool) -> tuple[list[list[Any]], str, str]:
    try:
        q = _taifex_post(
            "https://mis.taifex.com.tw/futures/api/getQuoteList",
            {
                "MarketType": mtype,
                "SymbolType": "F",
                "KindID": "1",
                "CID": cid,
                "ExpireMonth": "",
                "RowSize": "全部",
                "PageNo": "",
                "SortColumn": "",
                "AscDesc": "A",
            },
        )
        items = q.get("RtData", {}).get("QuoteList", [])
    except Exception as exc:
        print(f"::warning::TAIFEX getQuoteList mtype={mtype} failed: {exc}", file=sys.stderr)
        return [], "", ""

    sym_id = ""
    sym_name = ""
    for it in items:
        sid = str(it.get("SymbolID") or "")
        if sid and not sid.endswith("-S") and not sid.endswith("-P") and ("/" not in sid):
            sym_id = sid
            sym_name = str(it.get("DispCName") or sid)
            break
    if not sym_id:
        return [], "", ""

    try:
        ch = _taifex_post(
            "https://mis.taifex.com.tw/futures/api/getChartData1M",
            {"SymbolID": sym_id, "ChartType": "1"},
        )
        rt = ch.get("RtData", {})
        ticks = rt.get("Ticks") or []
    except Exception as exc:
        print(f"::warning::TAIFEX getChartData1M {sym_id} failed: {exc}", file=sys.stderr)
        return [], sym_name, sym_id

    if not ticks:
        return [], sym_name, sym_id

    q_info = rt.get("Quote") or {}
    quote_date = _parse_cdate(q_info.get("CDate"))
    today = now.date()
    hhmm_now = now.hour * 100 + now.minute

    parsed: list[tuple[int, int, float, float, float, float, int]] = []
    has_after_midnight = False
    for row in ticks:
        if not isinstance(row, list) or len(row) < 5:
            continue
        t_str = str(row[0]).zfill(6)
        try:
            hh = int(t_str[0:2])
            mm = int(t_str[2:4])
            o_v = float(row[1])
            h_v = float(row[2])
            l_v = float(row[3])
            c_v = float(row[4])
            v_v = int(round(float(row[5]))) if len(row) >= 6 else 0
        except Exception:
            continue
        if not (math.isfinite(o_v) and math.isfinite(h_v) and math.isfinite(l_v) and math.isfinite(c_v)):
            continue
        if o_v <= 0 or c_v <= 0 or not (0 <= hh <= 24 and 0 <= mm <= 60):
            continue
        if h_v <= 0:
            h_v = max(o_v, c_v)
        if l_v <= 0:
            l_v = min(o_v, c_v)
        h_v = max(h_v, o_v, c_v)
        l_v = min(l_v, o_v, c_v)
        if hh < 6:
            has_after_midnight = True
        parsed.append((hh, mm, o_v, h_v, l_v, c_v, v_v))

    if not parsed:
        return [], sym_name, sym_id

    if mtype == "0":
        if quote_date is not None:
            day_bar_date = quote_date
        elif not _is_tw_trading_day(today) or hhmm_now < 845:
            day_bar_date = _prev_weekday(today)
        else:
            day_bar_date = today
    else:
        if quote_date is not None:
            if has_after_midnight:
                # 若 CDate 為休市日（週六或國定假日，例如 1/1 凌晨收盤）或 CDate == today，必為凌晨收盤日
                if (not _is_tw_trading_day(quote_date)) or quote_date == today:
                    night_am_date = quote_date
                    night_pm_date = quote_date - dt.timedelta(days=1)
                else:
                    night_pm_date = quote_date
                    night_am_date = quote_date + dt.timedelta(days=1)
            else:
                night_pm_date = quote_date
                night_am_date = quote_date + dt.timedelta(days=1)
        else:
            if hhmm_now >= 1500 and _is_tw_trading_day(today):
                night_pm_date = today
            else:
                night_pm_date = _prev_weekday(today)
            night_am_date = night_pm_date + dt.timedelta(days=1)

    out: list[list[Any]] = []
    for hh, mm, o_v, h_v, l_v, c_v, v_v in parsed:
        bar_date = day_bar_date if mtype == "0" else (night_pm_date if hh >= 15 else night_am_date)
        t_dt = dt.datetime(bar_date.year, bar_date.month, bar_date.day) + dt.timedelta(hours=hh, minutes=mm)
        out.append([t_dt.strftime("%Y-%m-%d %H:%M"), round(o_v, 2), round(h_v, 2), round(l_v, 2), round(c_v, 2), v_v])

    if out and apply_last_price:
        try:
            last_px = float(q_info.get("CLastPrice") or 0)
            if math.isfinite(last_px) and last_px > 0:
                out[-1][4] = round(last_px, 2)
                if last_px > out[-1][2]:
                    out[-1][2] = round(last_px, 2)
                if last_px < out[-1][3]:
                    out[-1][3] = round(last_px, 2)
        except Exception:
            pass

    return out, sym_name, sym_id


def main() -> int:
    ap = argparse.ArgumentParser(description="更新期貨雙盤官方 1 分 K 快照 JSON")
    ap.add_argument("--out", required=True, help="輸出 taifex_1m.json 路徑")
    ap.add_argument("--prev", default="", help="先前 taifex_1m.json 路徑（保留跨日滾動 1 分 K）")
    args = ap.parse_args()

    now = _now_tw()
    today = now.date()
    hhmm = now.hour * 100 + now.minute
    in_day = _is_tw_trading_day(today) and (845 <= hhmm <= 1346)
    in_night = (_is_tw_trading_day(today) and hhmm >= 1500) or (
        _is_tw_trading_day(today - dt.timedelta(days=1)) and hhmm <= 505
    )

    day_bars, day_name, day_sid = _fetch_session_1m("TXF", "0", now, apply_last_price=in_day)
    night_bars, night_name, night_sid = _fetch_session_1m("TXF", "1", now, apply_last_price=in_night)

    by_ts: dict[str, list[Any]] = {}
    prev_name = ""
    prev_sid = ""
    prev_updated_tst = ""
    prev_path = Path(args.prev) if args.prev else Path(args.out)
    if prev_path.is_file():
        try:
            prev_obj = json.loads(prev_path.read_text(encoding="utf-8"))
            prev_name = str(prev_obj.get("name") or "")
            prev_sid = str(prev_obj.get("symbol_id") or "")
            prev_updated_tst = str(prev_obj.get("updated_tst") or "")
            for row in prev_obj.get("bars_1m") or []:
                if isinstance(row, list) and len(row) >= 5 and isinstance(row[0], str):
                    by_ts[row[0]] = row
        except Exception:
            pass

    # 結算換月合約保護：若新抓合約代碼與既有合約不同，不覆寫舊合約同時間戳歷史
    prev_ts_set = set(by_ts.keys())
    for sess_bars, sess_sid in ((day_bars, day_sid), (night_bars, night_sid)):
        is_contract_switch = bool(prev_sid and sess_sid and prev_sid != sess_sid)
        for row in sess_bars:
            if is_contract_switch and row[0] in prev_ts_set:
                continue
            by_ts[row[0]] = row

    if not by_ts:
        print("::warning::update_taifex_1m: no bars available", file=sys.stderr)
        return 1

    # 保留最近 14 個日曆日（涵蓋春節長假）、最多 3600 根 1 分 K
    cutoff = (now - dt.timedelta(days=14)).strftime("%Y-%m-%d %H:%M")
    merged = [by_ts[k] for k in sorted(by_ts.keys()) if k >= cutoff][-3600:]
    sym_name = (night_name if in_night else day_name) or day_name or night_name or prev_name or "TXF"
    cur_sid = (night_sid if in_night else day_sid) or day_sid or night_sid or prev_sid
    # 雙盤皆抓失敗時保留原 updated_tst，不偽造為 now
    has_fresh = bool(day_bars or night_bars)
    updated_tst = now.strftime("%Y-%m-%d %H:%M") if (has_fresh or not prev_updated_tst) else prev_updated_tst

    payload = {
        "schema": "taifex-1m-v1",
        "updated_tst": updated_tst,
        "name": sym_name,
        "symbol_id": cur_sid,
        "day_count": len(day_bars),
        "night_count": len(night_bars),
        "bars_1m": merged,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        f"[update_taifex_1m] OK name={sym_name} day={len(day_bars)} night={len(night_bars)} "
        f"total={len(merged)} range={merged[0][0]} -> {merged[-1][0]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
