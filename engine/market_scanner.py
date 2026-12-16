#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
market_scanner.py - 0 元免費三源台股 30 檔＋0050 掃描引擎（純 Python 3 標準庫，零外部相依）
專供 GitHub Actions 每日盤後自動執行：
  1. TWSE / TPEx 官方 OpenAPI（最新收盤、PE/PB/殖利率、三大法人）
  2. Yahoo Chart v8 API（近 1 年日 K 雙軌 raw_open/raw_high/raw_low/raw_close 與 adj_close、20MA/60MA/ATR14/20日均額）
  3. FinMind 免費 API（近 4 季營業利益與營業現金流、近 16 月營收 YoY、近 5 日三大法人）
  4. Google News 台灣中文 RSS（針對排雷通過股與目前持股抓取最新 5 則新聞並做利多／利空避雷判讀）
"""

from __future__ import annotations

import datetime as dt
import json
import math
import ssl
import time
import urllib.parse
import urllib.request
from typing import Any

from engine.news_scanner import fetch_stock_news

CTX = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


def _fetch_json(url: str, timeout: int = 18) -> tuple[bool, Any]:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
            return True, json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as e:
        return False, str(e)


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("+", "").replace("%", "").strip()
    if not s or s in {"-", "--", "N/A", "NaN", "X"}:
        return None
    try:
        v = float(s)
        return None if math.isnan(v) or math.isinf(v) else v
    except Exception:
        return None


def fetch_official_maps() -> dict[str, Any]:
    maps: dict[str, Any] = {
        "twse_day": {},
        "twse_val": {},
        "tpex_day": {},
        "tpex_val": {},
        "batch_dates": {},
    }
    ok, data = _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("Code", "")).strip()
            if c:
                maps["twse_day"][c] = r
        if data:
            maps["batch_dates"]["twse_price"] = str(data[0].get("Date", ""))

    ok, data = _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL")
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("Code", "")).strip()
            if c:
                maps["twse_val"][c] = r

    ok, data = _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes")
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("SecuritiesCompanyCode", "")).strip()
            if c:
                maps["tpex_day"][c] = r
        if data:
            maps["batch_dates"]["tpex_price"] = str(data[0].get("Date", ""))

    ok, data = _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis")
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("SecuritiesCompanyCode", "")).strip()
            if c:
                maps["tpex_val"][c] = r
    return maps


def fetch_yahoo_bars(code: str, market: str) -> list[dict[str, Any]] | None:
    suffix = ".TW" if market == "TWSE" else ".TWO"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}?range=1y&interval=1d&events=div,splits"
    ok, data = _fetch_json(url, timeout=16)
    if not ok:
        return None
    results = (data.get("chart") or {}).get("result") or []
    if not results:
        return None
    r0 = results[0]
    ts_list = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    adj = ((r0.get("indicators") or {}).get("adjclose") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []
    adjcloses = adj.get("adjclose") or []

    bars: list[dict[str, Any]] = []
    for i, ts in enumerate(ts_list):
        c = closes[i] if i < len(closes) else None
        ac = adjcloses[i] if i < len(adjcloses) else None
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        v = vols[i] if i < len(vols) else 0
        if c is None or ac is None or o is None or h is None or l is None or c <= 0 or ac <= 0:
            continue
        ratio = ac / c
        d_str = dt.datetime.fromtimestamp(ts, dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
        item = {
            "date": d_str,
            "raw_open": round(float(o), 2),
            "raw_high": round(float(h), 2),
            "raw_low": round(float(l), 2),
            "raw_close": round(float(c), 2),
            "adj_close": round(float(ac), 2),
            "volume": int(v or 0),
        }
        if bars and bars[-1]["date"] == d_str:
            bars[-1] = item
        else:
            bars.append(item)
    return bars


def fetch_finmind(dataset: str, stock_id: str, start_date: str) -> list[dict[str, Any]] | None:
    qs = urllib.parse.urlencode({"dataset": dataset, "data_id": stock_id, "start_date": start_date})
    ok, data = _fetch_json(f"https://api.finmindtrade.com/api/v4/data?{qs}", timeout=15)
    if not ok or not isinstance(data, dict) or data.get("status") != 200:
        return None
    return data.get("data") or []


def analyze_stock(
    meta: dict[str, str],
    official: dict[str, Any],
    *,
    fetch_fundamentals: bool = True,
    fetch_news_always: bool = False,
) -> dict[str, Any]:
    code = meta["code"]
    name = meta["name"]
    market = meta["market"]
    asset_class = meta.get("asset_class", "TW_GENERAL_STOCK")
    sector = meta.get("sector", "一般產業")

    bars = fetch_yahoo_bars(code, market)
    latest_bar = bars[-1] if bars else None
    prev_bar = bars[-2] if bars and len(bars) >= 2 else None

    raw_open = latest_bar["raw_open"] if latest_bar else None
    raw_high = latest_bar["raw_high"] if latest_bar else None
    raw_low = latest_bar["raw_low"] if latest_bar else None
    raw_close = latest_bar["raw_close"] if latest_bar else None
    trade_date = latest_bar["date"] if latest_bar else ""

    change_pct = None
    if raw_close is not None and prev_bar and prev_bar["raw_close"] > 0:
        change_pct = round((raw_close - prev_bar["raw_close"]) / prev_bar["raw_close"] * 100.0, 2)

    pe = dy = None
    if market == "TWSE":
        vr = official.get("twse_val", {}).get(code)
        if vr:
            pe = _to_float(vr.get("PEratio"))
            dy = _to_float(vr.get("DividendYield"))
    else:
        vr = official.get("tpex_val", {}).get(code)
        if vr:
            pe = _to_float(vr.get("PriceEarningRatio"))
            dy = _to_float(vr.get("YieldRatio"))

    ma20 = ma60 = bias60_pct = atr14_raw = avg_turnover_20d_twd = high_20d_raw = None
    above_ma20 = None
    if bars and len(bars) >= 60:
        adj_c = [b["adj_close"] for b in bars]
        ma20 = round(sum(adj_c[-20:]) / 20.0, 2)
        ma60 = round(sum(adj_c[-60:]) / 60.0, 2)
        above_ma20 = bool(adj_c[-1] >= ma20)
        if ma60 > 0:
            bias60_pct = round((adj_c[-1] - ma60) / ma60 * 100.0, 2)
        trs = []
        for i in range(max(1, len(bars) - 14), len(bars)):
            h, l, pc = bars[i]["raw_high"], bars[i]["raw_low"], bars[i - 1]["raw_close"]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        if trs:
            atr14_raw = round(sum(trs) / len(trs), 2)
        turnovers = [b["raw_close"] * b["volume"] for b in bars[-20:] if b["volume"] > 0]
        if turnovers:
            avg_turnover_20d_twd = round(sum(turnovers) / len(turnovers))
        high_20d_raw = round(max(b["raw_high"] for b in bars[-20:]), 2)

    fin_inc = fin_cf = fin_rev = fin_insti = None
    if fetch_fundamentals and asset_class == "TW_GENERAL_STOCK":
        today = dt.date.today()
        fin_inc = fetch_finmind("TaiwanStockFinancialStatements", code, (today - dt.timedelta(days=520)).isoformat())
        fin_cf = fetch_finmind("TaiwanStockCashFlowsStatement", code, (today - dt.timedelta(days=520)).isoformat())
        fin_rev = fetch_finmind("TaiwanStockMonthRevenue", code, (today - dt.timedelta(days=540)).isoformat())
        fin_insti = fetch_finmind("TaiwanStockInstitutionalInvestorsBuySell", code, (today - dt.timedelta(days=25)).isoformat())

    insti_5d_lots = None
    if fin_insti:
        by_d: dict[str, float] = {}
        for r in fin_insti:
            d = str(r.get("date", ""))
            by_d[d] = by_d.get(d, 0.0) + ((_to_float(r.get("buy")) or 0.0) - (_to_float(r.get("sell")) or 0.0))
        sd = sorted(by_d.keys())[-5:]
        if sd:
            insti_5d_lots = round(sum(by_d[d] for d in sd) / 1000.0)

    # 6 Fact-Based Swing Red Flags (Fail-Closed)
    flags: list[dict[str, str]] = []
    if bias60_pct is None:
        flags.append({"id": "RF_BIAS60", "name": "防追高乖離", "status": "UNKNOWN", "summary": "缺 60 日資料"})
        flags.append({"id": "RF_MA60_TREND", "name": "站上季線", "status": "UNKNOWN", "summary": "缺 60 日資料"})
    else:
        flags.append({
            "id": "RF_BIAS60", "name": "防追高乖離",
            "status": "RED_FLAG" if bias60_pct > 15.0 else "PASS",
            "summary": f"季線乖離 {bias60_pct:+.1f}%（上限 +15%）",
        })
        flags.append({
            "id": "RF_MA60_TREND", "name": "站上季線",
            "status": "RED_FLAG" if bias60_pct < 0 else "PASS",
            "summary": "跌破季線（暫不接落刀）" if bias60_pct < 0 else f"站上季線 +{bias60_pct:.1f}%",
        })

    if avg_turnover_20d_twd is None:
        flags.append({"id": "RF_LIQUIDITY", "name": "成交活絡", "status": "UNKNOWN", "summary": "缺成交額"})
    elif avg_turnover_20d_twd < 30_000_000:
        flags.append({"id": "RF_LIQUIDITY", "name": "成交活絡", "status": "RED_FLAG", "summary": f"20日均額 {avg_turnover_20d_twd/1e6:.0f}百萬（偏低）"})
    else:
        flags.append({"id": "RF_LIQUIDITY", "name": "成交活絡", "status": "PASS", "summary": f"20日均額 {avg_turnover_20d_twd/1e8:.1f}億"})

    latest_rev_yoy = None
    if asset_class == "TW_GENERAL_STOCK":
        q_inc: dict[str, dict[str, float]] = {}
        for r in fin_inc or []:
            qd, t, v = str(r.get("date", "")), str(r.get("type", "")), _to_float(r.get("value"))
            if qd and v is not None:
                q_inc.setdefault(qd, {})[t] = v
        sq_inc = sorted(q_inc.keys())[-4:]
        if not sq_inc or q_inc[sq_inc[-1]].get("OperatingIncome") is None:
            flags.append({"id": "RF_CORE_PROFIT", "name": "本業賺錢", "status": "UNKNOWN", "summary": "缺最新季損益"})
        else:
            op = q_inc[sq_inc[-1]]["OperatingIncome"]
            flags.append({
                "id": "RF_CORE_PROFIT", "name": "本業賺錢",
                "status": "RED_FLAG" if op < 0 else "PASS",
                "summary": f"{sq_inc[-1]} 營業利益 {op/1e8:,.1f}億",
            })

        q_cf: dict[str, dict[str, float]] = {}
        for r in fin_cf or []:
            qd, t, v = str(r.get("date", "")), str(r.get("type", "")), _to_float(r.get("value"))
            if qd and v is not None:
                q_cf.setdefault(qd, {})[t] = v
        ocfs = [q_cf[k]["CashFlowsFromOperatingActivities"] for k in sorted(q_cf.keys())[-3:] if q_cf[k].get("CashFlowsFromOperatingActivities") is not None]
        if len(ocfs) < 3:
            flags.append({"id": "RF_OCF_3Q", "name": "現金流健康", "status": "UNKNOWN", "summary": f"僅 {len(ocfs)} 季現金流"})
        elif all(v < 0 for v in ocfs):
            flags.append({"id": "RF_OCF_3Q", "name": "現金流健康", "status": "RED_FLAG", "summary": "連 3 季營業現金流為負"})
        else:
            flags.append({"id": "RF_OCF_3Q", "name": "現金流健康", "status": "PASS", "summary": "近 3 季現金流無連負"})

        rev_map = {}
        for r in fin_rev or []:
            yr, mo, rv = r.get("revenue_year"), r.get("revenue_month"), _to_float(r.get("revenue"))
            if yr and mo and rv is not None:
                rev_map[(int(yr), int(mo))] = rv
        yoy3 = []
        for yr, mo in sorted(rev_map.keys())[-3:]:
            prev = rev_map.get((yr - 1, mo))
            if prev and prev > 0:
                yoy3.append(round((rev_map[(yr, mo)] - prev) / prev * 100.0, 1))
        if len(yoy3) < 3:
            flags.append({"id": "RF_REV_3M", "name": "營收動能", "status": "UNKNOWN", "summary": "缺 3 月營收對照"})
        elif all(v < 0 for v in yoy3):
            latest_rev_yoy = yoy3[-1]
            flags.append({"id": "RF_REV_3M", "name": "營收動能", "status": "RED_FLAG", "summary": f"連 3 月營收年減（最新 {yoy3[-1]:+.1f}%）"})
        else:
            latest_rev_yoy = yoy3[-1]
            flags.append({"id": "RF_REV_3M", "name": "營收動能", "status": "PASS", "summary": f"最新月營收 YoY {yoy3[-1]:+.1f}%"})

    red_count = sum(1 for f in flags if f["status"] == "RED_FLAG")
    unknown_count = sum(1 for f in flags if f["status"] == "UNKNOWN")
    overall_status = "EXEMPT" if asset_class == "TW_ETF" else ("RED_FLAG" if red_count > 0 else ("UNKNOWN" if unknown_count > 0 else "PASS"))

    # Fetch Google News for PASS stocks, held stocks, or when forced
    news = {"mood": "NEUTRAL", "mood_label": "未過排雷略過新聞", "hard_veto": False, "score": 0, "pos_count": 0, "neg_count": 0, "items": []}
    if asset_class == "TW_GENERAL_STOCK" and (overall_status == "PASS" or fetch_news_always):
        news = fetch_stock_news(code, name, max_items=5)

    return {
        "code": code,
        "name": name,
        "market": market,
        "asset_class": asset_class,
        "sector": sector,
        "trade_date": trade_date,
        "raw_open": raw_open,
        "raw_high": raw_high,
        "raw_low": raw_low,
        "raw_close": raw_close,
        "change_pct": change_pct,
        "pe": pe,
        "dividend_yield": dy,
        "ma20": ma20,
        "ma60": ma60,
        "above_ma20": above_ma20,
        "bias60_pct": bias60_pct,
        "atr14_raw": atr14_raw,
        "high_20d_raw": high_20d_raw,
        "avg_turnover_20d_twd": avg_turnover_20d_twd,
        "insti_5d_lots": insti_5d_lots,
        "latest_rev_yoy": latest_rev_yoy,
        "overall_status": overall_status,
        "red_count": red_count,
        "unknown_count": unknown_count,
        "flags": flags,
        "news": news,
    }


def scan_universe(universe: dict[str, Any], held_codes: set[str] | None = None) -> dict[str, Any]:
    """掃描 0050 對照基準與全部 30 檔台股（自動對通過股與現有持股抓最新新聞）。"""
    held = held_codes or set()
    official = fetch_official_maps()

    bench = analyze_stock(universe["benchmark"], official, fetch_fundamentals=False, fetch_news_always=False)
    stocks: list[dict[str, Any]] = []
    for meta in universe["stocks"]:
        # Also fetch news for top few popular stocks so radar looks informative even on down days
        popular_news = meta["code"] in held or meta["code"] in {"2330", "2317", "2382", "1216", "2412", "3293"}
        item = analyze_stock(meta, official, fetch_fundamentals=True, fetch_news_always=popular_news)
        stocks.append(item)
        time.sleep(0.06)

    # Determine latest market trade_date from benchmark or stocks
    trade_date = bench.get("trade_date") or max((s.get("trade_date") or "" for s in stocks), default="")
    return {
        "scanned_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "trade_date": trade_date,
        "benchmark": bench,
        "stocks": stocks,
    }
