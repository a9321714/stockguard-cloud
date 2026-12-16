#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
news_scanner.py - 0 元免費台股新聞抓取與利多／中性／利空避雷分析器 v2.0（純 Python 3 標準庫）
核心強化（FIX-05 + FIX-08）：
  1. 實體消歧硬防線：禁止純 4 碼數字裸配對（徹底消滅 1216 日期撞號），搭配別名／負向排除表與語境詞檢核。
  2. 時間鎖與 48 小時核彈級硬地雷：強制過濾 pub_date > trade_date（杜絕未來新聞洩漏）；近 48h 核彈級利空一票否決。
  3. 子句主詞防反殺：切分子句後忽略大盤背景子句的負面詞，根治個股逆勢創高卻被大盤「重挫」誤殺。
  4. 由長至短不重疊匹配＋匿名論壇黑名單＋2-gram Jaccard 去重＋2MB 讀取上限＋URL http(s) 白名單。
  5. 分級 Fail-Closed：指數退避重試 2 次，失敗回傳 news_status="FETCH_FAILED"（暫緩新倉、不誤殺舊持股）。
"""

from __future__ import annotations

import datetime as dt
import email.utils
import re
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))
CTX = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}
MAX_RSS_BYTES = 2 * 1024 * 1024

# 48 小時內出現任一則即觸發核彈級硬否決（不可被舊利多或 MIXED 洗白）
NUCLEAR_NEGATIVE_KEYWORDS = (
    "大幅下修財測", "財報重編", "下修財測", "爆發地雷", "減資彌補", "營收腰斬",
    "由盈轉虧", "分盤交易", "內線交易", "搜索約談", "處置股", "掏空",
    "違約", "下市", "砍單", "停工", "跳票",
)
NUCLEAR_NEGATIVE_SET = set(NUCLEAR_NEGATIVE_KEYWORDS)

HARD_NEGATIVE_KEYWORDS = tuple(sorted(
    set(NUCLEAR_NEGATIVE_KEYWORDS) | {
        "ETF換股剔除", "下調目標價", "刪除成分股", "剔除成分股", "申報轉讓",
        "董監賣股", "現金增資", "毛利大減", "大幅衰退", "失守季線",
        "外資大賣", "外資連賣", "投信連賣", "產能過剩", "法說失色",
        "注意股", "警示股", "可轉債", "遭降評", "遭剔除",
        "虧損", "訴訟", "罰鍰", "裁員", "重挫", "跳水", "跌停",
        "利空", "提款", "現增", "私募", "大跌", "崩跌", "暴跌",
    },
    key=len,
    reverse=True,
))

POSITIVE_KEYWORDS = tuple(sorted(
    {
        "逆勢創天價", "創歷史新高", "創波段新高", "創同期新高", "毛利率攀升",
        "調升目標價", "上調目標價", "強勢收漲", "滿手訂單", "獲利成長",
        "獲利創高", "營收創高", "法說看好", "投信連買", "外資買超",
        "外資連買", "法人看好", "優於預期", "逆勢創高", "逆勢上漲",
        "歷史高價", "穩健成長", "AI大單", "AI訂單", "創天價",
        "創新高", "接單旺", "獲利王", "年增", "季增",
        "大增", "躍增", "擴產", "看好", "受惠", "填息",
        "配息", "股利", "強勢", "亮眼", "翻倍", "抗跌",
    },
    key=len,
    reverse=True,
))

# 匿名論壇與非正式財經媒體來源黑名單
BLOCKED_SOURCES = (
    "股市爆料同學會",
    "CMoney同學會",
    "理財寶同學會",
    "PTT",
    "Dcard",
    "Mobile01",
    "方格子",
)

# 大盤背景詞（用於子句切分時防大盤下跌詞反殺逆勢創高個股）
MARKET_CONTEXT_KEYWORDS = (
    "台股", "大盤", "加權", "指數", "美股", "那斯達克", "道瓊",
    "費半", "電子類股", "權值股", "盤面", "台指", "股市",
)

# 易混淆簡稱（世界／創意／大中）需共現之台股語境詞
STOCK_CONTEXT_KEYWORDS = (
    "股價", "營收", "法說", "財報", "EPS", "毛利", "獲利", "漲停", "跌停",
    "外資", "投信", "法人", "買超", "賣超", "半導體", "晶圓", "IC", "ASIC",
    "MOSFET", "除息", "除權", "配息", "目標價", "台股", "上市", "上櫃",
    "收紅", "收黑", "個股", "盤中", "早盤", "尾盤", "拉回", "創高", "先進",
)

CLAUSE_SPLIT_RE = re.compile(
    r"[，,！!？?：:；;｜|\s]+|(?<=之際)|(?<=之時)|(?=逆勢)|(?=反觀)|(?=卻)|(?=惟)|(?=但)"
)


def safe_url(url: str) -> str:
    """僅允許 http:// 或 https:// 公開連結，杜絕 javascript:/data: XSS。"""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return u
    except Exception:
        pass
    return ""


def _build_strict_code_re(code: str) -> re.Pattern[str]:
    esc = re.escape(code)
    if code.startswith("00") and len(code) >= 5:
        return re.compile(rf"(?<!\d){esc}(?!\d)")
    return re.compile(
        rf"(?:(?:\(|（|\[|【)\s*{esc}(?:\.(?:TW|TWO))?\s*(?:\)|）|\]|】)"
        rf"|(?:股號|代號|台股)\s*[:：]?\s*{esc}(?!\d)"
        rf"|(?<!\d){esc}\.(?:TW|TWO)\b)"
    )


def headline_matches_stock(
    title: str,
    code: str,
    name: str,
    *,
    aliases: list[str] | tuple[str, ...] = (),
    excludes: list[str] | tuple[str, ...] = (),
    require_context: bool = False,
) -> bool:
    """嚴格實體消歧：禁止純 4 碼數字裸比對，支援別名、排除表與語境要求。"""
    t = (title or "").strip()
    if not t:
        return False

    code_re = _build_strict_code_re(code)
    strict_code_hit = bool(code_re.search(t))
    alias_hit = any(a and a in t for a in aliases)
    explicit_long_alias_hit = any(a and len(a) >= 3 and a in t for a in aliases)

    # 若命中排除詞（例如 1216 統一 排除「統一投信」「統一超」），除非同時有嚴格代號或明確全名否則拒收
    if excludes and any(ex and ex in t for ex in excludes):
        if not strict_code_hit and not explicit_long_alias_hit:
            return False

    if require_context:
        if strict_code_hit or alias_hit:
            return True
        if name and name in t and any(ctx in t for ctx in STOCK_CONTEXT_KEYWORDS):
            return True
        return False

    return strict_code_hit or alias_hit or bool(name and name in t)


def _match_longest_non_overlapping(text: str, keywords: tuple[str, ...]) -> list[str]:
    """由長至短不重疊匹配，防止「強勢收漲」重複計入「強勢」。"""
    hits: list[str] = []
    occupied: list[tuple[int, int]] = []
    for kw in keywords:
        start = 0
        while True:
            idx = text.find(kw, start)
            if idx < 0:
                break
            end = idx + len(kw)
            if not any(not (end <= s or idx >= e) for s, e in occupied):
                occupied.append((idx, end))
                if kw not in hits:
                    hits.append(kw)
            start = idx + 1
    return hits


def classify_headline(
    title: str,
    *,
    stock_name: str = "",
    aliases: list[str] | tuple[str, ...] = (),
    code: str = "",
) -> dict[str, Any]:
    """對單一新聞標題進行子句主詞防反殺＋由長至短不重疊關鍵字判讀。"""
    t = (title or "").strip()
    if not t:
        return {"sentiment": "NEUTRAL", "label": "中性", "hits": [], "has_nuclear": False}

    clauses = [c.strip() for c in CLAUSE_SPLIT_RE.split(t) if c and c.strip()]
    if not clauses:
        clauses = [t]

    code_re = _build_strict_code_re(code) if code else None
    neg_hits: list[str] = []
    pos_hits: list[str] = []

    for cl in clauses:
        mentions_target = bool(
            (stock_name and stock_name in cl)
            or any(a and a in cl for a in aliases)
            or (code_re is not None and code_re.search(cl))
        )
        is_market_bg = any(m in cl for m in MARKET_CONTEXT_KEYWORDS) and not mentions_target

        if not is_market_bg:
            for kw in _match_longest_non_overlapping(cl, HARD_NEGATIVE_KEYWORDS):
                if kw not in neg_hits:
                    neg_hits.append(kw)
        for kw in _match_longest_non_overlapping(cl, POSITIVE_KEYWORDS):
            if kw not in pos_hits:
                pos_hits.append(kw)

    nuclear_hits = [kw for kw in neg_hits if kw in NUCLEAR_NEGATIVE_SET]
    if nuclear_hits:
        return {
            "sentiment": "NEGATIVE",
            "label": "重大利空",
            "hits": (nuclear_hits + [k for k in neg_hits if k not in nuclear_hits])[:3],
            "has_nuclear": True,
        }
    if neg_hits and len(neg_hits) >= len(pos_hits):
        return {"sentiment": "NEGATIVE", "label": "偏利空", "hits": neg_hits[:3], "has_nuclear": False}
    if pos_hits and not neg_hits:
        return {"sentiment": "POSITIVE", "label": "偏利多", "hits": pos_hits[:3], "has_nuclear": False}
    if pos_hits and neg_hits:
        return {
            "sentiment": "MIXED",
            "label": "多空交錯",
            "hits": (neg_hits[:2] + pos_hits[:2]),
            "has_nuclear": False,
        }
    return {"sentiment": "NEUTRAL", "label": "中性", "hits": [], "has_nuclear": False}


def _bigrams(title: str) -> set[str]:
    norm = re.sub(r"[\s\W_]+", "", title or "")
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def _is_near_duplicate(title: str, existing_bigrams: list[set[str]], threshold: float = 0.65) -> bool:
    bg = _bigrams(title)
    if not bg:
        return True
    for prev in existing_bigrams:
        union_len = len(bg | prev)
        if union_len > 0 and (len(bg & prev) / union_len) >= threshold:
            return True
    existing_bigrams.append(bg)
    return False


def _is_blocked_source(source: str, title: str) -> bool:
    s_low = (source or "").lower()
    t_low = (title or "").lower()
    return any(b.lower() in s_low or b.lower() in t_low for b in BLOCKED_SOURCES)


def summarize_news_items(
    items: list[dict[str, Any]],
    *,
    news_status: str = "OK",
) -> dict[str, Any]:
    """彙整多則新聞，支援近 48h 核彈級一票否決、MIXED 防洗白與分級 Fail-Closed 狀態。"""
    if news_status == "FETCH_FAILED":
        return {
            "news_status": "FETCH_FAILED",
            "mood": "FETCH_FAILED",
            "mood_label": "新聞源暫時異常（暫緩新倉）",
            "hard_veto": False,
            "score": 0,
            "pos_count": 0,
            "neg_count": 0,
            "items": [],
        }

    pos_cnt = sum(1 for x in items if x.get("sentiment") == "POSITIVE")
    neg_cnt = sum(1 for x in items if x.get("sentiment") == "NEGATIVE" or x.get("has_nuclear"))
    recent_nuclear = any(x.get("has_nuclear") and x.get("is_recent_48h", True) for x in items)
    total = len(items)

    # 規則：近 48h 核彈級硬地雷、或近 7 天 >=2 則明確利空、或利空數大於利多數 -> 觸發避雷否決
    hard_veto = recent_nuclear or (neg_cnt >= 2) or (neg_cnt >= 1 and neg_cnt > pos_cnt)
    if total == 0:
        mood = "NEUTRAL"
        mood_label = "近 7 天無顯著新聞"
        score = 0
    elif hard_veto:
        mood = "NEGATIVE"
        if recent_nuclear:
            mood_label = f"48h 重大利空避雷（利空 {neg_cnt} 則／利多 {pos_cnt} 則）"
        else:
            mood_label = f"新聞偏空避雷（利空 {neg_cnt} 則／利多 {pos_cnt} 則）"
        score = max(-5, -2 * neg_cnt + pos_cnt)
    elif pos_cnt > neg_cnt:
        mood = "POSITIVE"
        mood_label = f"新聞偏利多（利多 {pos_cnt} 則／利空 {neg_cnt} 則）"
        score = min(5, pos_cnt - neg_cnt)
    else:
        mood = "NEUTRAL"
        mood_label = f"新聞中性（利多 {pos_cnt} 則／利空 {neg_cnt} 則）"
        score = 0

    return {
        "news_status": news_status,
        "mood": mood,
        "mood_label": mood_label,
        "hard_veto": hard_veto,
        "score": score,
        "pos_count": pos_cnt,
        "neg_count": neg_cnt,
        "items": items,
    }


def _parse_pub_datetime(raw_date: str) -> tuple[str, dt.datetime | None]:
    try:
        parsed = email.utils.parsedate_to_datetime(raw_date)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        tpe = parsed.astimezone(TZ_TAIPEI)
        return tpe.strftime("%Y-%m-%d"), tpe
    except Exception:
        return (raw_date or "")[:10], None


def fetch_stock_news(
    code: str,
    name: str,
    max_items: int = 5,
    timeout: int = 12,
    *,
    trade_date: str | None = None,
    aliases: list[str] | tuple[str, ...] = (),
    excludes: list[str] | tuple[str, ...] = (),
    require_context: bool = False,
) -> dict[str, Any]:
    """透過 Google News 台灣中文公開 RSS 抓近 7 天財經新聞（含實體消歧、時間鎖與重試降級）。"""
    # 對易撞詞簡稱（如 世界／創意／統一）優先用明確全名組裝搜尋詞
    terms: list[str] = []
    if require_context and aliases:
        terms.extend(f'"{a}"' for a in aliases[:2])
        terms.append(f'"{code}"')
    else:
        terms.append(f'"{name}"')
        if aliases:
            terms.append(f'"{aliases[0]}"')
        terms.append(f'"{code}"')
    neg_terms = " ".join(f'-"{ex}"' for ex in list(excludes)[:4])
    raw_q = f"({' OR '.join(terms)}) 台股 {neg_terms} when:7d".strip()
    query = urllib.parse.quote(raw_q)
    url = f"https://news.google.com/rss/search?q={query}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    req = urllib.request.Request(url, headers=HEADERS)

    raw_xml: bytes | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
                raw_xml = resp.read(MAX_RSS_BYTES)
            break
        except Exception:
            if attempt < 2:
                time.sleep(0.8 * (2**attempt))

    if raw_xml is None:
        return summarize_news_items([], news_status="FETCH_FAILED")

    ref_dt: dt.datetime | None = None
    if trade_date and len(trade_date) >= 10:
        try:
            d_obj = dt.date.fromisoformat(trade_date[:10])
            ref_dt = dt.datetime(d_obj.year, d_obj.month, d_obj.day, 16, 35, tzinfo=TZ_TAIPEI)
        except Exception:
            ref_dt = None
    if ref_dt is None:
        ref_dt = dt.datetime.now(TZ_TAIPEI)

    items: list[dict[str, Any]] = []
    seen_bigrams: list[set[str]] = []

    try:
        root = ET.fromstring(raw_xml)
    except Exception:
        return summarize_news_items([], news_status="FETCH_FAILED")

    for node in root.findall(".//item"):
        raw_title = (node.findtext("title") or "").strip()
        link = safe_url((node.findtext("link") or "").strip())
        pub_date, pub_dt = _parse_pub_datetime(node.findtext("pubDate") or "")
        if not raw_title:
            continue

        # 時間鎖：禁止收錄晚於結算交易日之未來新聞（杜絕未來資訊洩漏）
        if trade_date and pub_date and len(pub_date) == 10 and pub_date > trade_date[:10]:
            continue

        source = ""
        title = raw_title
        if " - " in raw_title:
            parts = raw_title.rsplit(" - ", 1)
            title, source = parts[0].strip(), parts[1].strip()

        if _is_blocked_source(source, title):
            continue

        if not headline_matches_stock(
            title,
            code,
            name,
            aliases=aliases,
            excludes=excludes,
            require_context=require_context,
        ):
            continue

        if _is_near_duplicate(title, seen_bigrams):
            continue

        cls = classify_headline(title, stock_name=name, aliases=aliases, code=code)
        is_recent_48h = True
        if pub_dt is not None:
            age_hours = (ref_dt - pub_dt).total_seconds() / 3600.0
            is_recent_48h = age_hours <= 48.0

        items.append({
            "date": pub_date,
            "title": title,
            "source": source,
            "link": link,
            "sentiment": cls["sentiment"],
            "label": cls["label"],
            "hits": cls["hits"],
            "has_nuclear": bool(cls.get("has_nuclear")),
            "is_recent_48h": is_recent_48h,
        })
        if len(items) >= max_items:
            break

    return summarize_news_items(items, news_status="OK")
