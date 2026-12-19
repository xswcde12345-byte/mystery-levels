#!/usr/bin/env python3
"""期交所 TAIFEX OpenAPI 台指期籌碼模組 → data/taifex/chips.json（純後端背景累積供 AI 回測用，不部署至網站）。

直接以 GET 讀取免金鑰官方 JSON：
1. 三大法人台指期未平倉（篩選 臺股期貨）：
   https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate
2. 臺指選擇權 Put/Call Ratio（取近 23 日成交量比與未平倉比）：
   https://openapi.taifex.com.tw/v1/PutCallRatio

三大法人未平倉依日期去重累積歷史序列（不覆蓋成單日快照），
上游連線失敗時輸出 ::warning:: 並以 exit 0 結束，保留既有資料。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_OUT = os.path.join(ROOT, "data", "taifex", "chips.json")

INST_URL = "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
PCR_URL = "https://openapi.taifex.com.tw/v1/PutCallRatio"
UA = "Mozilla/5.0"
TPE = ZoneInfo("Asia/Taipei")

PCR_KEEP_DAYS = 23
INST_MAX_DAYS = 365


def log(msg: str) -> None:
    print(msg, flush=True)


def warn_upstream(msg: str) -> int:
    print(f"::warning::{msg}", flush=True)
    log(msg)
    return 0


def http_get_json(url: str, timeout: int = 30, tries: int = 3):
    """以 curl（失敗則 fallback urllib）抓取 JSON，相容 TAIFEX application/octet-stream。"""
    if os.environ.get("MYSTERY_UPSTREAM_FAIL"):
        return None
    for i in range(tries):
        raw = None
        try:
            r = subprocess.run(
                [
                    "curl", "-sSL", "--http1.1", "-m", str(timeout),
                    "-A", UA, "-H", "Accept: application/json, */*", url,
                ],
                capture_output=True,
                timeout=timeout + 10,
            )
            if r.returncode == 0 and r.stdout.strip():
                raw = r.stdout.decode("utf-8", "replace")
        except FileNotFoundError:
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": UA, "Accept": "application/json, */*"}
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
            except Exception:
                raw = None
        except Exception:
            raw = None

        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list) and data:
                    return data
            except Exception:
                pass
        if i + 1 < tries:
            time.sleep(2 * (i + 1))
    return None


def norm_date(val) -> str | None:
    """將 YYYYMMDD / YYYY/MM/DD / YYYY-MM-DD / 民國年 正規化為 YYYY-MM-DD。"""
    s = str(val or "").strip()
    if not s:
        return None
    digits = re.sub(r"[^0-9]", "", s)
    if len(digits) == 8:
        y, m, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
    elif len(digits) == 7:
        y, m, d = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
    else:
        m_iso = re.match(r"^(\d{3,4})[-/](\d{1,2})[-/](\d{1,2})$", s)
        if not m_iso:
            return None
        y, m, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if y < 1911:
            y += 1911
    try:
        return dt.date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_int(val, default: int | None = None) -> int | None:
    if val is None:
        return default
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return int(round(val))
    s = str(val).strip().replace(",", "").replace(" ", "")
    if not s or s in ("-", "--", "N/A", "null"):
        return default
    try:
        return int(round(float(s)))
    except ValueError:
        return default


def parse_float(val, default: float | None = None) -> float | None:
    if val is None:
        return default
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("%", "").replace(" ", "")
    if not s or s in ("-", "--", "N/A", "null"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def first_num(row: dict, keys: tuple[str, ...], parser):
    for k in keys:
        if k in row and row[k] not in (None, ""):
            v = parser(row[k])
            if v is not None:
                return v
    return None


def parse_inst_rows(rows: list[dict]) -> list[dict]:
    """解析三大法人台指期（ContractCode == '臺股期貨'）當日淨口數與淨未平倉口數。"""
    tx_rows = [
        r for r in rows
        if isinstance(r, dict)
        and (
            str(r.get("ContractCode") or "").strip() == "臺股期貨"
            or str(r.get("ContractName") or "").strip() == "臺股期貨"
            or str(r.get("商品名稱") or "").strip() == "臺股期貨"
        )
    ]
    by_date: dict[str, dict] = {}

    ident_keys = ("Item", "InstitutionalInvestorName", "IdentityName", "身份別")
    vol_net_keys = (
        "TradingVolume(Net)", "Trading(Net)", "NetTradeVolume", "TradingNet", "NetTradingVolume",
        "多空交易口數淨額",
    )
    vol_long_keys = ("TradingVolume(Long)", "Trading(Long)", "LongTradeVolume", "TradingLong", "多方交易口數")
    vol_short_keys = ("TradingVolume(Short)", "Trading(Short)", "ShortTradeVolume", "TradingShort", "空方交易口數")
    oi_net_keys = (
        "OpenInterest(Net)", "OpenInterestNetPosition", "OpenInterestNet",
        "OINet", "NetPositionOI", "多空未平倉口數淨額",
    )
    oi_long_keys = ("OpenInterest(Long)", "OpenInterestLongPosition", "OpenInterestLong", "OILong", "多方未平倉口數")
    oi_short_keys = ("OpenInterest(Short)", "OpenInterestShortPosition", "OpenInterestShort", "OIShort", "空方未平倉口數")

    for r in tx_rows:
        d = norm_date(r.get("Date") or r.get("date") or r.get("日期"))
        if not d:
            continue
        ident = ""
        for k in ident_keys:
            if r.get(k):
                ident = str(r[k]).strip()
                break
        if "外資" in ident:
            role = "foreign"
        elif "投信" in ident:
            role = "trust"
        elif "自營" in ident:
            role = "dealer"
        else:
            continue

        net_vol = first_num(r, vol_net_keys, parse_int)
        if net_vol is None:
            lv = first_num(r, vol_long_keys, parse_int)
            sv = first_num(r, vol_short_keys, parse_int)
            if lv is not None and sv is not None:
                net_vol = lv - sv

        net_oi = first_num(r, oi_net_keys, parse_int)
        if net_oi is None:
            lo = first_num(r, oi_long_keys, parse_int)
            so = first_num(r, oi_short_keys, parse_int)
            if lo is not None and so is not None:
                net_oi = lo - so

        if net_oi is None and net_vol is None:
            continue

        rec = by_date.setdefault(d, {"date": d})
        rec[f"{role}_net_vol"] = net_vol if net_vol is not None else 0
        rec[f"{role}_net_oi"] = net_oi if net_oi is not None else 0

    out = []
    for d in sorted(by_date):
        rec = by_date[d]
        if "foreign_net_oi" not in rec:
            continue
        f_vol = int(rec.get("foreign_net_vol", 0))
        t_vol = int(rec.get("trust_net_vol", 0))
        dl_vol = int(rec.get("dealer_net_vol", 0))
        f_oi = int(rec.get("foreign_net_oi", 0))
        t_oi = int(rec.get("trust_net_oi", 0))
        dl_oi = int(rec.get("dealer_net_oi", 0))
        out.append({
            "date": d,
            "foreign_net_vol": f_vol,
            "foreign_net_oi": f_oi,
            "trust_net_vol": t_vol,
            "trust_net_oi": t_oi,
            "dealer_net_vol": dl_vol,
            "dealer_net_oi": dl_oi,
            "total_net_vol": f_vol + t_vol + dl_vol,
            "total_net_oi": f_oi + t_oi + dl_oi,
        })
    return out


def parse_pcr_rows(rows: list[dict]) -> list[dict]:
    """解析選擇權 Put/Call Ratio（成交量比與未平倉比）。"""
    by_date: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        d = norm_date(r.get("Date") or r.get("date") or r.get("日期"))
        if not d:
            continue
        put_vol = first_num(r, ("PutVolume", "賣權成交量"), parse_int)
        call_vol = first_num(r, ("CallVolume", "買權成交量"), parse_int)
        vol_ratio = first_num(
            r, ("PutCallVolumeRatio%", "PutCallVolumeRatio", "買賣權成交量比率%"), parse_float
        )
        put_oi = first_num(r, ("PutOI", "PutOpenInterest", "賣權未平倉量"), parse_int)
        call_oi = first_num(r, ("CallOI", "CallOpenInterest", "買權未平倉量"), parse_int)
        oi_ratio = first_num(
            r, ("PutCallOIRatio%", "PutCallOIRatio", "買賣權未平倉量比率%"), parse_float
        )
        if oi_ratio is None and put_oi is not None and call_oi:
            oi_ratio = round(put_oi / call_oi * 100.0, 2)
        if vol_ratio is None and put_vol is not None and call_vol:
            vol_ratio = round(put_vol / call_vol * 100.0, 2)
        if oi_ratio is None and vol_ratio is None:
            continue
        by_date[d] = {
            "date": d,
            "put_vol": put_vol,
            "call_vol": call_vol,
            "vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
            "put_oi": put_oi,
            "call_oi": call_oi,
            "oi_ratio": round(oi_ratio, 2) if oi_ratio is not None else None,
        }
    return [by_date[d] for d in sorted(by_date)]


def merge_by_date(existing: list[dict], incoming: list[dict], limit: int) -> list[dict]:
    merged: dict[str, dict] = {}
    for row in existing or []:
        if isinstance(row, dict) and row.get("date"):
            merged[row["date"]] = row
    for row in incoming or []:
        if isinstance(row, dict) and row.get("date"):
            merged[row["date"]] = row
    dates = sorted(merged)
    if limit > 0 and len(dates) > limit:
        dates = dates[-limit:]
    return [merged[d] for d in dates]


def load_existing(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def build_payload(existing: dict, new_inst: list[dict], new_pcr: list[dict]) -> dict | None:
    inst_hist = merge_by_date(existing.get("inst_hist") or [], new_inst, INST_MAX_DAYS)
    pcr_hist = merge_by_date(existing.get("pcr_hist") or [], new_pcr, PCR_KEEP_DAYS)
    if not inst_hist and not pcr_hist:
        return None

    last_inst = inst_hist[-1] if inst_hist else {}
    last_pcr = pcr_hist[-1] if pcr_hist else {}
    asof = max(d for d in (last_inst.get("date") or "", last_pcr.get("date") or "") if d)

    latest = {
        "date": last_inst.get("date"),
        "foreign_net_vol": last_inst.get("foreign_net_vol"),
        "foreign_net_oi": last_inst.get("foreign_net_oi"),
        "trust_net_vol": last_inst.get("trust_net_vol"),
        "trust_net_oi": last_inst.get("trust_net_oi"),
        "dealer_net_vol": last_inst.get("dealer_net_vol"),
        "dealer_net_oi": last_inst.get("dealer_net_oi"),
        "total_net_vol": last_inst.get("total_net_vol"),
        "total_net_oi": last_inst.get("total_net_oi"),
        "pcr_date": last_pcr.get("date"),
        "pcr_vol": last_pcr.get("vol_ratio"),
        "pcr_oi": last_pcr.get("oi_ratio"),
    }

    return {
        "updated_at": dt.datetime.now(TPE).isoformat(timespec="seconds"),
        "source": "TAIFEX OpenAPI",
        "asof": asof,
        "latest": latest,
        "inst_hist": inst_hist,
        "pcr_hist": pcr_hist,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓取期交所 TAIFEX OpenAPI 台指期籌碼與選擇權 P/C Ratio")
    ap.add_argument("--out", default=DEFAULT_OUT, help="輸出 JSON 路徑")
    ap.add_argument("--mock-inst", default="", help="本機測試用：三大法人 JSON 檔案路徑")
    ap.add_argument("--mock-pcr", default="", help="本機測試用：P/C Ratio JSON 檔案路徑")
    args = ap.parse_args(argv)

    if args.mock_inst:
        with open(args.mock_inst, encoding="utf-8") as f:
            inst_raw = json.load(f)
    else:
        inst_raw = http_get_json(INST_URL)

    if args.mock_pcr:
        with open(args.mock_pcr, encoding="utf-8") as f:
            pcr_raw = json.load(f)
    else:
        pcr_raw = http_get_json(PCR_URL)

    new_inst = parse_inst_rows(inst_raw) if isinstance(inst_raw, list) else []
    new_pcr = parse_pcr_rows(pcr_raw) if isinstance(pcr_raw, list) else []

    if not new_inst and not new_pcr:
        return warn_upstream("TAIFEX OpenAPI unreachable or returned empty payload; leaving existing data unchanged.")

    if not new_inst:
        log("note: TAIFEX institutional futures payload empty or unavailable; keeping previous inst_hist.")
    if not new_pcr:
        log("note: TAIFEX Put/Call Ratio payload empty or unavailable; keeping previous pcr_hist.")

    existing = load_existing(args.out)
    payload = build_payload(existing, new_inst, new_pcr)
    if not payload:
        return warn_upstream("TAIFEX parsed payload empty; nothing written.")

    # 冪等檢查：若歷史序列與最新摘要皆未變動則不重寫檔案，避免產生無意義 commit
    if (
        existing.get("inst_hist") == payload["inst_hist"]
        and existing.get("pcr_hist") == payload["pcr_hist"]
        and existing.get("latest") == payload["latest"]
    ):
        log(f"taifex_chips: no change (asof={payload['asof']}, inst={len(payload['inst_hist'])}, pcr={len(payload['pcr_hist'])})")
        return 0

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, args.out)
    log(
        f"taifex_chips: wrote {args.out} "
        f"(asof={payload['asof']}, inst_days={len(payload['inst_hist'])}, pcr_days={len(payload['pcr_hist'])}, "
        f"foreign_vol={payload['latest']['foreign_net_vol']}, total_vol={payload['latest']['total_net_vol']}, "
        f"foreign_oi={payload['latest']['foreign_net_oi']}, total_oi={payload['latest']['total_net_oi']}, "
        f"pcr_oi={payload['latest']['pcr_oi']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
