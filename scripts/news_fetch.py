#!/usr/bin/env python3
"""快訊：把各家公開 RSS 的「標題＋時間＋來源＋Feed 附的簡短摘要＋原文連結」整理成 news.json。

只用各媒體公開提供的 RSS，不抓全文、不用付費或私有 API；彭博、金十的內容不搬運（只有經濟日報 RSS
本來就會轉載的彭博中文標題，連同原文連結）。簡體（華爾街見聞）以 OpenCC 轉繁體；英文標題原樣顯示。

用法：python scripts/news_fetch.py --prev prev.json --out out/news.json
- 保留視窗 WINDOW_HOURS 小時（依「發布時間」），超過就從資料裡移除。
- 單一 Feed 失敗就略過；全部失敗時 ::warning:: 並 exit 0、不寫檔（保留網站上的舊資料）。
- 有新增／移除品項，或距上次寫出超過 PUSH_EVERY_MIN 分鐘，才寫 changed=true 到 GITHUB_OUTPUT。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import news_market as nmk  # noqa: E402
import news_translate as ntr  # noqa: E402

# ======================= 可調參數 =======================
WINDOW_HOURS = 24          # 保留多久（依發布時間）；超過就從頁面與資料檔移除。只改這裡。
MAX_ITEMS = 1500           # 保險上限（超過時會替「其他」保底並保留最新）
MAX_OTH = 150              # 「其他」分類最多保留幾則（避免被主要分類擠到歸零）
PUSH_EVERY_MIN = 30        # 沒有新品項時，最久多少分鐘仍刷新一次檔案（讓頁面知道排程還活著）
SUMMARY_MAX = 120          # 摘要最長字數
FETCH_TIMEOUT = 20
DEDUP_HOURS = 12           # 近似重複只和這段時間內的品項比
# =========================================================

UA = "Mozilla/5.0 (compatible; mystery-levels-news/1.0; +https://github.com/xswcde12345-byte/mystery-levels)"

# id, 顯示名稱, URL, 語言('zh' 繁體 / 'zs' 簡體 / 'en'), 優先序(小者優先), 選項
SOURCES = [
    # 彭博（Bloomberg 自家公開 RSS：標題、時間、Feed 附的一句摘要、原文連結；內文需訂閱，這裡不抓）
    ("bbg_mkt",   "彭博", "https://feeds.bloomberg.com/markets/news.rss", "en", 0, {"bbg": 1}),
    ("bbg_econ",  "彭博", "https://feeds.bloomberg.com/economics/news.rss", "en", 0, {"bbg": 1}),
    ("bbg_biz",   "彭博", "https://feeds.bloomberg.com/business/news.rss", "en", 0, {"bbg": 1}),
    ("bbg_tech",  "彭博", "https://feeds.bloomberg.com/technology/news.rss", "en", 0, {"bbg": 1}),
    ("bbg_pol",   "彭博", "https://feeds.bloomberg.com/politics/news.rss", "en", 0, {"bbg": 1}),
    ("gn_bbg",    "彭博", "https://news.google.com/rss/search?q=site:bloomberg.com+when:1d&hl=en-US&gl=US&ceid=US:en", "en", 7, {"gnews": 1, "bbg": 1}),
    # 彭博中文：經濟日報 RSS 轉載的彭博中文標題
    ("udn_bbg",   "經濟日報·彭博", "https://money.udn.com/rssfeed/news/1001/5588?ch=money", "zh", 1, {"udn_bbg": 1}),
    ("udn_stock", "經濟日報·股市", "https://money.udn.com/rssfeed/news/1001/5590?ch=money", "zh", 2, {"hint": "tw"}),
    ("cna_fin",   "中央社·財經",   "https://feeds.feedburner.com/rsscna/finance", "zh", 2, {}),
    ("ltn_biz",   "自由財經",      "https://news.ltn.com.tw/rss/business.xml", "zh", 3, {}),
    ("wscn",      "華爾街見聞",    "https://dedicated.wallstreetcn.com/rss.xml", "zs", 1, {}),
    # 金十數據：透過 Google 新聞公開 RSS 取得標題與原文連結（簡體轉繁體，不抓內文）
    ("gn_jin10",  "金十數據", "https://news.google.com/rss/search?q=site:jin10.com+when:1d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans", "zs", 2, {"gnews": 1, "jin10": 1}),
    ("gn_tw",     "Google新聞·台股", "https://news.google.com/rss/search?q=%E5%8F%B0%E8%82%A1+when:1d&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "zh", 6, {"gnews": 1, "hint": "tw"}),
    ("gn_us",     "Google新聞·美股", "https://news.google.com/rss/search?q=%E7%BE%8E%E8%82%A1+when:1d&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "zh", 6, {"gnews": 1, "hint": "us"}),
    ("gn_bond",   "Google新聞·美債", "https://news.google.com/rss/search?q=%E7%BE%8E%E5%82%B5+%E6%AE%96%E5%88%A9%E7%8E%87+when:1d&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "zh", 6, {"gnews": 1, "hint": "bond"}),
    ("gn_fed",    "Google新聞·聯準會", "https://news.google.com/rss/search?q=%E8%81%AF%E6%BA%96%E6%9C%83+when:1d&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "zh", 6, {"gnews": 1, "hint": "bond"}),
    ("gn_ty",     "Google News·Treasury", "https://news.google.com/rss/search?q=Treasury+yields+when:1d&hl=en-US&gl=US&ceid=US:en", "en", 6, {"gnews": 1, "hint": "bond"}),
    ("cnbc_top",  "CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "en", 3, {}),
    ("cnbc_fin",  "CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664", "en", 3, {}),
    ("cnbc_econ", "CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "en", 3, {}),
    ("cnbc_inv",  "CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839069", "en", 3, {}),
    ("mw_top",    "MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories", "en", 3, {}),
    ("mw_bul",    "MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_bulletins", "en", 3, {}),
    ("inv_mkt",   "Investing.com", "https://www.investing.com/rss/market_overview.rss", "en", 4, {}),
    ("fed_mon",   "Fed", "https://www.federalreserve.gov/feeds/press_monetary.xml", "en", 0, {"hint": "bond", "imp": 1}),
]

# ---------------------------------------------------------------- 分類規則
# 類別：us 美股、bond 債市（含 Fed 與美國總經數據）、tw 台股、oth 其他（只留明顯會動盤的商品／外匯／加密等）
RX = lambda s: re.compile(s, re.I)
CAT_TW = RX(r"台股|加權指數|台灣加權|櫃買|台積電|聯發科|鴻海|廣達|緯創|台指|外資|投信|證交所|證券交易所|上市櫃|上櫃|除權息|除息|台北股市|台灣股市|\b0050\b|\b00\d{3}[A-Z]?\b|\bTAIEX\b|Taiwan stocks?|Taiwan Semiconductor|\bTSMC\b|新台幣|金管會|櫃買中心")
CAT_US = RX(r"美股|道瓊|那斯達克|納斯達克|納指|標普|費半|費城半導體|華爾街|輝達|蘋果公司|特斯拉|微軟|亞馬遜|谷歌|Meta|博通|美光|超微|\bAMD\b|Nvidia|Apple|Tesla|Microsoft|Amazon|Alphabet|Google|Broadcom|Oracle|Wall Street|S&P ?500|Nasdaq|\bDow\b|Dow Jones|Russell 2000|stock market|\bstocks?\b|\bshares\b|equit(?:y|ies)|earnings|IPO|\bETFs?\b|VIX|恐慌指數|財報|盤前|盤後|收盤|美國股市")
CAT_BOND = RX(r"債市|債券|美債|公債|殖利率|國債|Treasur(?:y|ies)|\byields?\b|\bbonds?\b|聯準會|\bFed\b|FOMC|Federal Reserve|鮑爾|Powell|沃許|Warsh|哈塞特|Hassett|利率決策|利率決議|利率預期|基準利率|聯邦基金|利率期貨|降息|升息|縮表|點陣圖|dot plot|rate (?:cut|hike|decision)|interest rates?|通膨|通脹|inflation|\bCPI\b|\bPCE\b|\bPPI\b|非農|新增就業|就業(?:報告|數據)|失業率|失業金|jobless|nonfarm|payrolls?|jobs report|unemployment|\bGDP\b|零售銷售|\bISM\b|消費者信心|美元指數|貨幣政策|monetary policy|量化緊縮|\bQT\b|債務上限|debt ceiling")
CAT_OTH = RX(r"黃金|白銀|原油|油價|布蘭特|WTI|OPEC|天然氣|銅價|比特幣|以太幣|加密|虛擬貨幣|穩定幣|Bitcoin|\bBTC\b|Ethereum|crypto|gold|oil prices?|crude|dollar index|日圓|日本央行|\bBOJ\b|人民幣|關稅|tariffs?|制裁|sanctions?|戰爭|停火|中東|俄烏")
# 以歐洲為主的內容（沒有美／台關鍵字時剔除）
EUROPE = RX(r"歐洲央行|歐央行|\bECB\b|歐元區|歐盟|\bEU\b|歐洲|歐股|歐元|英國|英格蘭銀行|英鎊|\bBoE\b|\bUK\b|\bBritain\b|\bBritish\b|\bEurope(?:an)?\b|eurozone|euro area|\bFTSE\b|\bDAX\b|\bCAC ?40\b|Stoxx|德國|法國|義大利|西班牙|瑞士|瑞典|挪威|荷蘭|波蘭|烏克蘭|俄羅斯|Lagarde|拉加德|Bundesbank|\bGermany\b|\bFrance\b|\bItaly\b|\bSpain\b|\bGerman\b|\bFrench\b|\bLondon\b|倫敦|巴黎|布魯塞爾|Brussels|\bRBNZ\b|\bRBA\b")
# 就算提到歐洲，只要同時出現這些就視為全球大事而保留
GLOBAL_KEEP = RX(r"美股|美債|美國|聯準會|\bFed\b|FOMC|華爾街|Wall Street|S&P ?500|Nasdaq|\bDow\b|Treasur|U\.S\.|\bUS\b|\bAmerican\b|Powell|鮑爾|Trump|川普|特朗普|台股|台灣|台積電|全球|global|輝達|Nvidia|黃金|原油|oil|比特幣|bitcoin")

IMPORTANT = RX(r"\bFed\b|FOMC|聯準會|鮑爾|Powell|沃許|Warsh|利率決議|rate decision|降息|升息|rate (?:cut|hike)|點陣圖|dot plot|\bCPI\b|\bPCE\b|\bPPI\b|非農|nonfarm|payrolls?|jobs report|失業率|關稅|tariff|暴跌|崩跌|崩盤|重挫|狂瀉|急殺|熔斷|閃崩|plunge|plummet|tumble|crash|selloff|sell-off|circuit breaker|breaking|快訊|突發|黑天鵝|違約|倒閉|破產|bankrupt|downgrade|評等調降|殖利率.{0,6}(?:飆|跳|急|創)|yields? (?:jump|surge|spike|soar|plunge|tumble)|Beige Book|褐皮書")
FED_KEEP = RX(r"FOMC|monetary policy|interest rate|discount rate|minutes|Beige|statement|Chair|Powell|Warsh|projections|stress test|Implementation Note")

TAG_STRIP = re.compile(r"<[^>]+>")
WS = re.compile(r"\s+")
CJK = re.compile(r"[\u3400-\u9fff]")


def log(m):
    print(m, flush=True)


def warn(m):
    print(f"::warning::{m}", flush=True)


def fetch(url: str):
    for i in range(2):
        try:
            r = subprocess.run(["curl", "-sSL", "--http1.1", "-m", str(FETCH_TIMEOUT), "-A", UA, "-w", "\n%{http_code}", url],
                               capture_output=True, timeout=FETCH_TIMEOUT + 10)
            out = r.stdout
            code = out.rsplit(b"\n", 1)[-1].decode("ascii", "ignore").strip()
            body = out.rsplit(b"\n", 1)[0]
            if r.returncode == 0 and code == "200" and body.strip():
                return body
            err = f"http {code} rc {r.returncode}"
        except Exception as e:
            err = str(e)[:80]
        time.sleep(1.5)
    raise RuntimeError(err)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(el, *names):
    for c in el:
        if local(c.tag) in names and (c.text or "").strip():
            return c.text.strip()
    return ""


def parse_time(s: str):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
        if d is not None:
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            return d.timestamp()
    except Exception:
        pass
    s2 = re.sub(r"\s+", " ", s.replace("Z", "+00:00"))
    for f in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%b %d, %Y %H:%M %Z", "%b %d, %Y %H:%M"):
        try:
            d = dt.datetime.strptime(s2.replace(" GMT", "").replace(" UTC", "") if "%Z" not in f else s2, f)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            return d.timestamp()
        except Exception:
            continue
    return None


def clean(s: str) -> str:
    s = html.unescape(TAG_STRIP.sub(" ", s or ""))
    return WS.sub(" ", s).strip()


def trim_summary(s: str, title: str) -> str:
    s = clean(s)
    if not s or s == title or s.startswith(title[:30]) and len(s) < len(title) + 12:
        return ""
    # 取前兩句、最長 SUMMARY_MAX 字
    parts = re.split(r"(?<=[。！？!?])\s*|(?<=[.])\s+(?=[A-Z])", s)
    out = ""
    for p in parts[:2]:
        if len(out) + len(p) > SUMMARY_MAX:
            break
        out += p
    if not out:
        out = s[:SUMMARY_MAX].rstrip() + "…"
    return out.strip()


def parse_feed(body: bytes, sid: str, name: str, lang: str, opts: dict):
    root = ET.fromstring(body)
    items = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    out = []
    for it in items:
        title = clean(child_text(it, "title"))
        link = child_text(it, "link")
        if not link:
            for c in it:
                if local(c.tag) == "link" and c.get("href"):
                    link = c.get("href")
                    break
        t = parse_time(child_text(it, "pubDate", "published", "updated", "date"))
        if not title or not link or t is None:
            continue
        src = name
        if SKIP_URL.search(link):
            continue
        if opts.get("gnews"):
            m = re.match(r"^(.*\S)\s+-\s+([^-]{1,40})$", title)
            pub = ""
            if m:
                title, pub = m.group(1).strip(), m.group(2).strip()
                src = pub
            desc = ""
            if opts.get("bbg"):
                if not re.search(r"bloomberg", pub if m else "", re.I):
                    continue
                src = "彭博"
            if opts.get("jin10"):
                if not re.search(r"金十|jin10", pub if m else "", re.I):
                    continue
                title = re.sub(r"\s*[-|｜]\s*(?:市场参考|金十数据|金十财经|金十期货热图).*$", "", title).strip()
                m_br = re.match(r"^【([^】]{4,80})】\s*(.+)$", title)
                if m_br:
                    title = m_br.group(1).strip()
                    desc = re.sub(r"^金十数据\d+月\d+日讯[，,：:\s]*", "", m_br.group(2).strip())
                if not title or len(title) < 4:
                    continue
                src = "金十數據"
        else:
            desc = child_text(it, "description", "summary", "content", "encoded")
            if opts.get("udn_bbg") and not clean(desc).startswith("【彭博】"):
                src = "經濟日報"
            elif opts.get("udn_bbg"):
                src = "彭博（中文）"
        out.append(dict(title=title, link=link, t=t, src=src, desc=desc, sid=sid, lang=lang, opts=opts))
    return out


def norm_key(s: str) -> str:
    s = re.sub(r"[\W_]+", "", s.lower())
    return s


def grams(s: str):
    s = norm_key(s)
    if CJK.search(s):
        return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}
    return set(re.findall(r"[a-z0-9]{3,}", re.sub(r"[^\w\s]", " ", s)) or [s])


def similar(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def classify(it: dict) -> tuple[list, int]:
    text = it["title"] + " " + (it.get("sum") or "")
    cats = []
    if CAT_US.search(text):
        cats.append("us")
    if CAT_BOND.search(text):
        cats.append("bond")
    if CAT_TW.search(text):
        cats.append("tw")
    hint = it["opts"].get("hint")
    if hint and hint not in cats and not (hint == "us" and "tw" in cats):
        cats.append(hint)
    # 台股詞和美股詞同時出現（例如台積電 ADR）→ 兩個都標
    if not cats:
        cats = ["oth"] if CAT_OTH.search(text) else []
    return cats, 1 if (IMPORTANT.search(it["title"]) or it["opts"].get("imp")) else 0


SRC_BLOCK = re.compile(r"^www\.|tmgm|CMoney|BigGo|MoneyDJ理財網|StockFeel|財經M平方", re.I)
SKIP_URL = re.compile(r"/news/(?:videos|audio|photo-essays|live-blog)/|/live/|/video/", re.I)


def europe_only(it: dict) -> bool:
    text = it["title"] + " " + (it.get("sum") or "")
    return bool(EUROPE.search(it["title"])) and not GLOBAL_KEEP.search(text)


def make_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode("utf-8")).hexdigest()[:12]


def load_prev(path: str):
    try:
        j = json.load(open(path, encoding="utf-8"))
        return j if isinstance(j, dict) and isinstance(j.get("items"), list) else None
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", default="")
    ap.add_argument("--out", default="out/news.json")
    ap.add_argument("--tcache-in", default="", help="上次的 translations.json")
    ap.add_argument("--tcache-out", default="", help="輸出的 translations.json（未指定就不翻譯）")
    a = ap.parse_args()
    now = time.time()
    cutoff = now - WINDOW_HOURS * 3600

    cc = cc_t2s = None
    try:
        from opencc import OpenCC
        cc = OpenCC("s2twp")
        cc_t2s = OpenCC("t2s")
    except Exception as e:
        warn(f"OpenCC not available, simplified Chinese stays as is ({e})")

    def run(src):
        sid, name, url, lang, pri, opts = src
        try:
            body = fetch(url)
            its = parse_feed(body, sid, name, lang, opts)
            return sid, name, pri, its, None
        except Exception as e:
            return sid, name, pri, [], str(e)[:100]

    with cf.ThreadPoolExecutor(10) as ex:
        results = list(ex.map(run, SOURCES))
    status = []
    fresh = []
    pri_of = {s[0]: s[4] for s in SOURCES}
    for sid, name, pri, its, err in results:
        status.append(dict(id=sid, name=name, ok=err is None, n=len(its), err=err))
        if err:
            warn(f"feed {sid} failed: {err}")
        else:
            log(f"feed {sid}: {len(its)} items")
        fresh.extend(its)
    if not any(s["ok"] for s in status):
        warn("all news feeds failed; leaving published data unchanged")
        return 0

    prev = load_prev(a.prev) if a.prev else None
    prev_items = [x for x in (prev or {}).get("items", []) if x.get("t", 0) >= cutoff]
    have_ids = {x["id"] for x in prev_items}
    prev_ids = set(have_ids)
    kept = list(prev_items)
    if cc and cc_t2s:
        for it in kept:
            t0 = it.get("title") or ""
            if it.get("lang") != "en" and cc_t2s.convert(t0) == t0 and cc.convert(t0) != t0:
                it["title"] = ntr.tw_terms(cc.convert(t0))
                if it.get("sum"):
                    it["sum"] = ntr.tw_terms(cc.convert(it["sum"]))
    gk = [(x["t"], grams(x["title"]), norm_key(x["title"])) for x in kept]

    cand = [x for x in fresh if cutoff <= x["t"] <= now + 600]
    cand.sort(key=lambda x: (pri_of.get(x["sid"], 9), -x["t"]))
    for x in cand:
        x["t"] = min(x["t"], now)
        iid = make_id(x["link"], x["title"])
        if iid in have_ids:
            continue
        title = x["title"]
        summ = trim_summary(x["desc"], title)
        if cc and (x["lang"] == "zs" or (cc_t2s and cc_t2s.convert(title) == title and cc.convert(title) != title)):
            # zs 來源一律轉；標成繁體的來源（如 Google 新聞轉載的 TradingView 稿）若標題沒有任何繁體專用字、且轉繁會變 → 判定為簡體
            title = ntr.tw_terms(cc.convert(title))
            summ = ntr.tw_terms(cc.convert(summ)) if summ else ""
        x2 = dict(title=title, sum=summ, opts=x["opts"])
        if x["sid"] == "fed_mon" and not FED_KEEP.search(title):
            continue
        cats, imp = classify(x2)
        if not cats:
            continue
        if SRC_BLOCK.search(x["src"]):
            continue
        if europe_only(x2):
            continue
        key = norm_key(title)
        g = grams(title)
        dup = False
        for t0, g0, k0 in gk:
            if abs(t0 - x["t"]) > DEDUP_HOURS * 3600:
                continue
            if k0 == key or similar(g, g0) >= (0.62 if CJK.search(title) else 0.7):
                dup = True
                break
        if dup:
            continue
        item = dict(id=iid, t=int(x["t"]), title=title, sum=summ, src=x["src"], url=x["link"], cats=cats, imp=imp,
                    lang="en" if not CJK.search(title) else "zh")
        kept.append(item)
        have_ids.add(iid)
        gk.append((x["t"], g, key))

    kept.sort(key=lambda x: -x["t"])
    if len(kept) > MAX_ITEMS:
        keep_main = [x for x in kept if x["cats"] != ["oth"]]
        oth = [x for x in kept if x["cats"] == ["oth"]]
        oth_kept = oth[:MAX_OTH]
        main_room = MAX_ITEMS - len(oth_kept)
        kept = sorted(keep_main[:main_room] + oth_kept, key=lambda x: -x["t"])

    tstats = None
    if a.tcache_out:
        cache = ntr.load_cache(a.tcache_in) if a.tcache_in else {}
        t0 = time.time()
        tstats = ntr.translate_items(kept, cache, now, ntr.Translator(cc, cc_t2s, warn))
        keep_s = (WINDOW_HOURS + ntr.CACHE_MARGIN_H) * 3600
        os.makedirs(os.path.dirname(os.path.abspath(a.tcache_out)), exist_ok=True)
        n_cache = ntr.save_cache(a.tcache_out, cache, now, keep_s)
        log(f"translate: {tstats['new']} new, {tstats['cached']} from cache, {tstats['failed']} failed, "
            f"{tstats['deferred']} deferred, cache {n_cache} entries, {time.time() - t0:.1f}s")
        if tstats["failed"]:
            warn(f"{tstats['failed']} translations failed; English shown, will retry next run")
    world, world_changed = nmk.fetch_world((prev or {}).get("world"))
    eco = nmk.fetch_eco((prev or {}).get("eco"), now)
    eco_changed = ((eco or {}).get("events") != ((prev or {}).get("eco") or {}).get("events"))
    kept_ids = {x["id"] for x in kept}
    added = len(kept_ids - prev_ids)
    removed = sum(1 for x in (prev or {}).get("items", []) if x["id"] not in kept_ids)
    gen = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds")
    j = dict(generated_at=gen, window_hours=WINDOW_HOURS, n=len(kept), sources=status, items=kept)
    if world:
        j["world"] = world
    if eco:
        j["eco"] = eco
    if tstats:
        j['tr'] = tstats
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    stale = True
    if prev and prev.get("generated_at"):
        try:
            pg = dt.datetime.fromisoformat(prev["generated_at"]).timestamp()
            stale = now - pg >= PUSH_EVERY_MIN * 60
        except Exception:
            stale = True
    changed = bool(added or removed or stale or not prev or (tstats and tstats['new']) or world_changed or eco_changed)
    json.dump(j, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"news: {len(kept)} items (+{added} new, -{removed} expired), world={len(world)}, eco={len((eco or {}).get('events', []))}, changed={changed}, ok feeds {sum(1 for s in status if s['ok'])}/{len(status)}")
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
