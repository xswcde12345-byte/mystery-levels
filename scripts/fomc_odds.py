#!/usr/bin/env python3
"""抓取下次 FOMC 利率決議市場定價機率（Polymarket Gamma API，免 API Key，純標準庫）。"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
from typing import Any

POLY_HOST = "gamma-api.polymarket.com"
POLY_PATH = "/events?closed=false&limit=50&tag_slug=fed-rates"
UA = "Mozilla/5.0 (compatible; mystery-levels-fomc/1.0)"

MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

OUTCOME_ZH = [
    ("50+ bps decrease", "降息 50+ bps", "cut"),
    ("25 bps decrease", "降息 25 bps", "cut"),
    ("no change", "維持不變", "hold"),
    ("25 bps increase", "升息 25 bps", "hike"),
    ("50+ bps increase", "升息 50+ bps", "hike"),
]


def _translate_outcome(label: str) -> tuple[str, str]:
    low = (label or "").strip().lower()
    for pat, zh, kind in OUTCOME_ZH:
        if pat in low:
            return zh, kind
    return label.strip(), "other"


def fetch_fomc_odds(max_meetings: int = 2, timeout: int = 15) -> dict[str, Any] | None:
    """回傳最近 1–2 次 FOMC 會議的市場隱含機率；失敗回傳 None。"""
    url = "https://" + POLY_HOST + POLY_PATH
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        evs = json.loads(resp.read().decode("utf-8"))
    if not isinstance(evs, list):
        return None

    today_iso = dt.datetime.now(dt.timezone.utc).date().isoformat()
    meetings: list[dict[str, Any]] = []
    for ev in evs:
        title = str(ev.get("title") or "").strip()
        m = re.match(r"^Fed Decision in ([A-Za-z]+)\??$", title, re.I)
        if not m:
            continue
        end_raw = str(ev.get("endDate") or "")
        end_date = end_raw[:10] if len(end_raw) >= 10 else ""
        if not end_date or end_date < today_iso:
            continue
        mon_num = MONTH_MAP.get(m.group(1).lower())
        yr = end_date[:4]
        zh_title = f"{yr} 年 {mon_num} 月 FOMC" if mon_num else title

        outcomes: list[dict[str, Any]] = []
        tot_vol = 0.0
        for mk in ev.get("markets") or []:
            raw_lbl = str(mk.get("groupItemTitle") or mk.get("question") or "").strip()
            prices_raw = mk.get("outcomePrices")
            try:
                prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
                yes_p = float(prices[0])
            except Exception:
                continue
            vol = float(mk.get("volumeNum") or 0.0)
            tot_vol += vol
            zh_lbl, kind = _translate_outcome(raw_lbl)
            outcomes.append({
                "label": zh_lbl,
                "kind": kind,
                "prob_pct": round(yes_p * 100.0, 1),
            })
        if not outcomes:
            continue
        outcomes.sort(key=lambda x: -x["prob_pct"])
        meetings.append({
            "title": zh_title,
            "end_date": end_date,
            "volume_usd": round(tot_vol),
            "top": outcomes[0],
            "outcomes": outcomes,
        })

    if not meetings:
        return None
    meetings.sort(key=lambda x: x["end_date"])
    tpe = dt.timezone(dt.timedelta(hours=8))
    return {
        "updated_at": dt.datetime.now(tpe).strftime("%Y-%m-%d %H:%M") + " (Asia/Taipei)",
        "source": "Polymarket 利率合約定價",
        "meetings": meetings[:max_meetings],
    }


if __name__ == "__main__":
    res = fetch_fomc_odds()
    print(json.dumps(res, ensure_ascii=False, indent=2))
