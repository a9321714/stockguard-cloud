#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
news_scanner.py - 0 元免費台股新聞抓取與利多／中性／利空避雷分析器（純 Python 3 標準庫）
來源：Google News 台灣繁體中文公開 RSS（免 API Key、零費用）
核心原則：
  - 新聞用於「重大利空一票否決避雷」與「排雷通過股之利多排序加分」。
  - 絕不單憑新聞利多追高（未過 6 條排雷紅旗一律不買，防主力借利多出貨）。
"""

from __future__ import annotations

import email.utils
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

CTX = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}

HARD_NEGATIVE_KEYWORDS = (
    "虧損", "由盈轉虧", "下修財測", "砍單", "違約", "掏空", "訴訟", "罰鍰",
    "停工", "裁員", "減資彌補", "毛利大減", "營收腰斬", "重挫", "跳水", "跌停",
    "爆發地雷", "財報重編", "下市", "警示股", "利空", "大幅衰退", "失守季線",
    "外資大賣", "提款", "遭降評", "下調目標價", "產能過剩", "法說失色",
    "遭剔除", "剔除成分股", "刪除成分股", "ETF換股剔除",
)

POSITIVE_KEYWORDS = (
    "創歷史新高", "營收創高", "創同期新高", "年增", "季增", "大增", "躍增",
    "法說看好", "接單旺", "滿手訂單", "擴產", "毛利率攀升", "獲利成長", "獲利創高",
    "調升目標價", "上調目標價", "看好", "投信連買", "外資買超", "法人看好",
    "AI大單", "AI訂單", "受惠", "填息", "配息", "股利", "強勢", "亮眼", "優於預期",
    "翻倍", "獲利王", "抗跌", "強勢收漲", "創波段新高",
)


def classify_headline(title: str) -> dict[str, Any]:
    """對單一新聞標題進行透明、可追溯的關鍵字利多／利空判讀。"""
    t = (title or "").strip()
    neg_hits = [kw for kw in HARD_NEGATIVE_KEYWORDS if kw in t]
    pos_hits = [kw for kw in POSITIVE_KEYWORDS if kw in t]

    if neg_hits and len(neg_hits) >= len(pos_hits):
        return {"sentiment": "NEGATIVE", "label": "偏利空", "hits": neg_hits[:3]}
    if pos_hits and not neg_hits:
        return {"sentiment": "POSITIVE", "label": "偏利多", "hits": pos_hits[:3]}
    if pos_hits and neg_hits:
        return {"sentiment": "MIXED", "label": "多空交錯", "hits": (neg_hits[:2] + pos_hits[:2])}
    return {"sentiment": "NEUTRAL", "label": "中性", "hits": []}


def summarize_news_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    """彙整多則新聞，輸出白話結論、是否觸發重大利空避雷 veto 與利多加分。"""
    pos_cnt = sum(1 for x in items if x["sentiment"] == "POSITIVE")
    neg_cnt = sum(1 for x in items if x["sentiment"] == "NEGATIVE")
    total = len(items)

    # 規則：近 7 天若有 >=2 則明確利空新聞，或利空數大於利多數，觸發新聞避雷否決
    hard_veto = (neg_cnt >= 2) or (neg_cnt >= 1 and neg_cnt > pos_cnt)
    if total == 0:
        mood = "NEUTRAL"
        mood_label = "近 7 天無顯著新聞"
        score = 0
    elif hard_veto:
        mood = "NEGATIVE"
        mood_label = f"新聞偏空避雷（利空 {neg_cnt} 則／利多 {pos_cnt} 則）"
        score = -2 * neg_cnt + pos_cnt
    elif pos_cnt > neg_cnt:
        mood = "POSITIVE"
        mood_label = f"新聞偏利多（利多 {pos_cnt} 則／利空 {neg_cnt} 則）"
        score = pos_cnt - neg_cnt
    else:
        mood = "NEUTRAL"
        mood_label = f"新聞中性（利多 {pos_cnt} 則／利空 {neg_cnt} 則）"
        score = 0

    return {
        "mood": mood,
        "mood_label": mood_label,
        "hard_veto": hard_veto,
        "score": score,
        "pos_count": pos_cnt,
        "neg_count": neg_cnt,
        "items": items,
    }


def _parse_pub_date(raw_date: str) -> str:
    try:
        dt = email.utils.parsedate_to_datetime(raw_date)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return (raw_date or "")[:16]


def fetch_stock_news(code: str, name: str, max_items: int = 5, timeout: int = 12) -> dict[str, Any]:
    """透過 Google News 台灣中文公開 RSS 抓近 7 天最新財經新聞並回傳白話分析。"""
    query = urllib.parse.quote(f'"{name}" OR "{code}" 台股 when:7d')
    url = f"https://news.google.com/rss/search?q={query}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    req = urllib.request.Request(url, headers=HEADERS)
    items: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
            raw_xml = resp.read()
        root = ET.fromstring(raw_xml)
        for node in root.findall(".//item"):
            raw_title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            pub_date = _parse_pub_date(node.findtext("pubDate") or "")
            if not raw_title:
                continue
            # Split "標題 - 媒體來源"
            source = ""
            title = raw_title
            if " - " in raw_title:
                parts = raw_title.rsplit(" - ", 1)
                title, source = parts[0].strip(), parts[1].strip()
            # Filter headlines that actually mention the stock name or code
            if (name not in title) and (code not in title):
                continue
            norm_key = title[:24]
            if norm_key in seen_titles:
                continue
            seen_titles.add(norm_key)

            cls = classify_headline(title)
            items.append({
                "date": pub_date,
                "title": title,
                "source": source,
                "link": link,
                "sentiment": cls["sentiment"],
                "label": cls["label"],
                "hits": cls["hits"],
            })
            if len(items) >= max_items:
                break
    except Exception:
        pass

    return summarize_news_items(items)
