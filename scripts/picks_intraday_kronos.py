#!/usr/bin/env python3
"""盤中 Kronos 推論：讀 cache_picks/intraday_pending.json 與 data/picks/intraday.json，
以過去 199 根官方日 K 加上今日盤中暫時日 K（現價、盤中高低點與推估全日量），
呼叫 Kronos mini 預測 5 日／10 日報酬並寫回 data/picks/intraday.json。
失敗不影響已寫出的利弗莫爾與第一根大陽線盤中名單。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import picks_kronos as K  # noqa: E402
import picks_lib as L  # noqa: E402

TZ = ZoneInfo("Asia/Taipei")
OUTFILE = os.path.join(L.OUT, "intraday.json")
PENDING_FILE = os.path.join(L.CACHE, "intraday_pending.json")


def main() -> int:
    if not (os.path.exists(OUTFILE) and os.path.exists(PENDING_FILE)):
        L.log("intraday kronos: no intraday output or pending file, skip")
        return 0
    pend_doc = json.load(open(PENDING_FILE, encoding="utf-8"))
    sess = pend_doc.get("sess")
    items = pend_doc.get("items") or []
    if not sess or not items:
        L.log("intraday kronos: no pending symbols, skip")
        return 0

    dates = [d for d in L.cached_dates() if d < sess and (L.load_day(d) or {}).get("tpok")]
    all_dates = dates + [sess]
    store = L.build_store(all_dates)
    t = len(dates)
    req = []
    for it in items:
        code = it["c"]
        a = store.get(code)
        if a is None:
            continue
        a["o"][t] = float(it["o"])
        a["h"][t] = float(it["h"])
        a["l"][t] = float(it["l"])
        a["c"][t] = float(it["cl"])
        a["v"][t] = float(it["v"])
        req.append((code, sess))

    out = K.run(req, all_dates, store, os.environ.get("KRONOS_DIR"), log=L.log)
    doc = json.load(open(OUTFILE, encoding="utf-8"))
    n = na = 0
    for r in doc.get("fbc_rows") or []:
        p = out.get((r["c"], sess))
        if p:
            r["k"], r["k10"], r["kh"] = p["p5"], p["p10"], p["pmax"]
            r.pop("kna", None)
            n += 1
        else:
            r["kna"] = 1
            na += 1
    doc["kronos_done"] = True
    doc["kronos_at"] = dt.datetime.now(TZ).isoformat(timespec="seconds")
    json.dump(doc, open(OUTFILE, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    L.log(f"intraday kronos: wrote {n} predictions, {na} not predictable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
