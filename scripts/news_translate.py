"""快訊：把英文標題／摘要翻成繁體中文（免金鑰、免費）。

路線：Google 翻譯網頁用的公開端點 translate.googleapis.com/translate_a/single（不需金鑰），
依序試 client=dict-chrome-ex → gtx → clients5 備援；某個端點被限流就換下一個。
若譯文是簡體，以 OpenCC s2twp 轉繁體。失敗就回傳 None（頁面顯示英文，下次排程再試）。

快取：translations.json，key = sha1(原文)[:16]，value = {"z": 譯文, "t": 建立時間}。
只翻沒快取過的字串，不重翻舊新聞；超過 WINDOW_HOURS + CACHE_MARGIN_H 的項目會清掉。
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import re
import threading
import time
import urllib.parse
import urllib.request

MAX_TRANSLATE_PER_RUN = 120   # 每次排程最多新翻幾段（標題和摘要各算一段），其餘留給下次，避免跑太久
BUDGET_SECONDS = 100          # 翻譯總時間上限
WORKERS = 2
PER_CALL_DELAY = 0.5         # 每個 worker 每次呼叫後的小停頓（禮貌限速）
CACHE_MARGIN_H = 3            # 快取多留幾小時（在視窗之外）

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CJK = re.compile(r"[\u3400-\u9fff]")

ENDPOINTS = [
    ("single-dict", "https://translate.googleapis.com/translate_a/single?client=dict-chrome-ex&sl=en&tl=zh-TW&dt=t&q=%s"),
    ("single-gtx", "https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=zh-TW&dt=t&q=%s"),
    ("clients5", "https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=zh-TW&q=%s"),
]


# 機器翻譯常用的大陸／直譯用語 → 台灣財經慣用語
TERMS = [("英偉達", "輝達"), ("美聯儲", "聯準會"), ("聯儲局", "聯準會"), ("鮑威爾", "鮑爾"), ("特朗普", "川普"),
         ("谷歌", "Google"), ("收益率", "殖利率"), ("國債", "公債"), ("納斯達克", "那斯達克"),
         ("經濟日曆", "經濟行事曆"), ("加息", "升息"), ("減息", "降息")]


def tw_terms(z: str) -> str:
    for a, b in TERMS:
        z = z.replace(a, b)
    return z


# 機器翻譯容易亂翻的公司／產品名（例：Anthropic → Anthrotic、人為因素）：
# 翻譯前換成佔位符 ZQX1、ZQX2…（實測 Google 翻譯會原樣保留），翻完再換回右側的寫法。
PROTECT = [("Anthropic", "Anthropic"), ("OpenAI", "OpenAI"), ("Claude", "Claude"), ("xAI", "xAI"),
           ("SpaceX", "SpaceX"), ("Palantir", "Palantir"), ("CoreWeave", "CoreWeave"),
           ("Perplexity", "Perplexity"), ("Robinhood", "Robinhood"), ("Coinbase", "Coinbase"),
           ("Nvidia", "輝達"), ("NVIDIA", "輝達"), ("TSMC", "台積電")]
PROTECT_RE = [(re.compile(r"\b%s\b" % re.escape(en)), zh) for en, zh in PROTECT]
TOKEN_RE = re.compile(r"ZQX(\d+)")


def protect(text: str):
    """回傳 (換成佔位符的文字, 佔位符對照表)。"""
    names = []
    for rx, zh in PROTECT_RE:
        def sub(_m, zh=zh):
            names.append(zh)
            return f"ZQX{len(names)}"
        text = rx.sub(sub, text)
    return text, names


def restore(z: str, names: list) -> str:
    return TOKEN_RE.sub(lambda m: names[int(m.group(1)) - 1] if 0 < int(m.group(1)) <= len(names) else m.group(0), z)


def cache_ok(text: str, z: str) -> bool:
    """舊快取若是在加入名稱保護前翻的（譯文裡缺了該保留的名稱），視為無效重翻。"""
    _, names = protect(text)
    return all(n in z for n in names)


def key_of(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def load_cache(path: str) -> dict:
    try:
        j = json.load(open(path, encoding="utf-8"))
        e = j.get("e")
        return e if isinstance(e, dict) else {}
    except Exception:
        return {}


def save_cache(path: str, cache: dict, now: float, keep_seconds: float) -> int:
    cache = {k: v for k, v in cache.items() if now - v.get("t", 0) <= keep_seconds}
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"v": 1, "e": cache}, f, ensure_ascii=False, separators=(",", ":"))
    return len(cache)


class Translator:
    def __init__(self, cc_s2t=None, cc_t2s=None, log=print):
        self.cc_s2t, self.cc_t2s, self.log = cc_s2t, cc_t2s, log
        self.dead = set()          # 本次已被限流／擋掉的端點
        self.fails = {}
        self.lock = threading.Lock()
        self.deadline = 0.0

    def _call(self, name: str, url: str, text: str):
        req = urllib.request.Request(url % urllib.parse.quote_plus(text), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            body = r.read().decode("utf-8", "replace")
        j = json.loads(body)             # 被擋時回 HTML，這裡會丟例外
        if name == "clients5":
            z = j[0] if isinstance(j, list) and j and isinstance(j[0], str) else None
        else:
            z = "".join(seg[0] for seg in j[0] if seg and seg[0]) if j and j[0] else None
        return (z or "").strip() or None

    def one(self, text: str):
        src, names = protect(text)
        for name, url in ENDPOINTS:
            if name in self.dead or time.time() > self.deadline:
                continue
            try:
                z = self._call(name, url, src)
                if z:
                    if self.cc_s2t and self.cc_t2s and CJK.search(z) and self.cc_t2s.convert(z) == z:
                        z = self.cc_s2t.convert(z)      # 沒有任何繁體專用字 → 多半是簡體 → 轉繁體
                    time.sleep(PER_CALL_DELAY)
                    return restore(tw_terms(z), names)
            except Exception as e:
                with self.lock:
                    self.fails[name] = self.fails.get(name, 0) + 1
                    if self.fails[name] >= 3 and name not in self.dead:
                        self.dead.add(name)
                        self.log(f"translate endpoint {name} disabled for this run ({str(e)[:60]})")
        return None


def translate_items(items: list, cache: dict, now: float, tr: Translator) -> dict:
    """就地替 lang=='en' 且缺 tz／sz 的品項補譯文。回傳統計。"""
    need = []        # (item, field, text)
    for it in items:                                   # items 已依時間新→舊
        if it.get("lang") != "en":
            continue
        for f, src in (("tz", "title"), ("sz", "sum")):
            if it.get(f) and it.get(src) and not cache_ok(it[src], it[f]):
                it.pop(f)                              # 加入名稱保護前的錯譯 → 重翻
        if it.get("title") and not it.get("tz"):
            need.append((it, "tz", it["title"]))
        if it.get("sum") and not it.get("sz"):
            need.append((it, "sz", it["sum"]))
    stats = dict(cached=0, new=0, failed=0, deferred=0)
    todo = {}                                          # key -> text（同一段文字只翻一次）
    for it, field, text in need:
        k = key_of(text)
        if k in cache and cache_ok(text, cache[k]["z"]):
            it[field] = cache[k]["z"]
            stats["cached"] += 1
        elif k not in todo:
            if len(todo) < MAX_TRANSLATE_PER_RUN:
                todo[k] = text
            else:
                stats["deferred"] += 1
    if todo:
        tr.deadline = time.time() + BUDGET_SECONDS
        with cf.ThreadPoolExecutor(WORKERS) as ex:
            res = dict(zip(todo, ex.map(tr.one, todo.values())))
        for k, z in res.items():
            if z:
                cache[k] = {"z": z, "t": int(now)}
                stats["new"] += 1
            else:
                stats["failed"] += 1
        for it, field, text in need:
            k = key_of(text)
            if not it.get(field) and k in cache and cache_ok(text, cache[k]["z"]):
                it[field] = cache[k]["z"]
    return stats
