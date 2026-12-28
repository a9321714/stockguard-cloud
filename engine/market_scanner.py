#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
market_scanner.py - 0 元免費三源台股掃描引擎 v2.0（純 Python 3 標準庫，零外部相依）
核心升級（FIX-02 + FIX-04 + FIX-05）：
  1. TWSE / TPEx 官方日線主備雙源：解析民國年日期與官方 OHLCV，自動補齊 Yahoo 延遲並對 >1% 價差優先採用官方價。
  2. Yahoo Chart v8 除權息與股票分割事件解析（events.dividends / events.splits）與還原尺度 ATR14 / 20 日高點。
  3. FinMind 財報／月營收本地快取（state/fundamentals_cache.json，季報 14 天、月營收 7 天、10~12 號強制刷新）大幅降載限流。
  4. 單月營收斷崖快篩紅旗（latest_rev_yoy <= -30%）與跨日補帳所需之近 20 日歷史 K 棒快照。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from engine.news_scanner import fetch_stock_news

TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))
CTX = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}

FUND_CACHE_FINANCIAL_TTL_DAYS = 14
FUND_CACHE_REVENUE_TTL_DAYS = 7
SINGLE_MONTH_REV_CLIFF_PCT = -30.0


def atomic_write_json(path: Path, data: Any, *, compact: bool = False) -> None:
    """原子寫檔（tmp -> fsync -> os.replace），防止寫入中斷造成 JSON 截斷。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    if compact:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    with open(tmp_path, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _fetch_json(url: str, timeout: int = 18, retries: int = 2) -> tuple[bool, Any]:
    req = urllib.request.Request(url, headers=HEADERS)
    last_err = ""
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
                return True, json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as e:
            last_err = str(e)
            if attempt < retries:
                time.sleep(0.6 * (2**attempt))
    return False, last_err


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("+", "").replace("%", "").strip()
    if not s or s in {"-", "--", "---", "N/A", "NaN", "X"}:
        return None
    try:
        v = float(s)
        return None if math.isnan(v) or math.isinf(v) else v
    except Exception:
        return None


def parse_roc_date(raw: str) -> str:
    """轉換台灣證交所／櫃買中心民國年日期（如 1151216 或 115/12/16）至西元 YYYY-MM-DD。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    m = re.fullmatch(r"(\d{2,3})[/\-.](\d{1,2})[/\-.](\d{1,2})", s)
    if m:
        yr = int(m.group(1)) + 1911
        return f"{yr:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.fullmatch(r"(\d{2,3})(\d{2})(\d{2})", s)
    if m:
        yr = int(m.group(1)) + 1911
        return f"{yr:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def parse_official_bar(code: str, market: str, official: dict[str, Any]) -> dict[str, Any] | None:
    """從已抓回的 TWSE / TPEx 官方日行情字典解析單日標準 OHLCV。"""
    if market == "TWSE":
        row = (official.get("twse_day") or {}).get(code)
        if not row:
            return None
        d_str = parse_roc_date(str(row.get("Date") or ""))
        o = _to_float(row.get("OpeningPrice"))
        h = _to_float(row.get("HighestPrice"))
        l = _to_float(row.get("LowestPrice"))
        c = _to_float(row.get("ClosingPrice"))
        v = _to_float(row.get("TradeVolume")) or 0.0
    else:
        row = (official.get("tpex_day") or {}).get(code)
        if not row:
            return None
        d_str = parse_roc_date(str(row.get("Date") or ""))
        o = _to_float(row.get("Open"))
        h = _to_float(row.get("High"))
        l = _to_float(row.get("Low"))
        c = _to_float(row.get("Close"))
        v = _to_float(row.get("TradingShares")) or 0.0

    if not d_str or o is None or h is None or l is None or c is None:
        return None
    if o <= 0 or h <= 0 or l <= 0 or c <= 0:
        return None
    return {
        "date": d_str,
        "raw_open": round(o, 2),
        "raw_high": round(h, 2),
        "raw_low": round(l, 2),
        "raw_close": round(c, 2),
        "volume": int(v),
    }


def merge_bars_with_official(
    bars: list[dict[str, Any]] | None,
    official_bar: dict[str, Any] | None,
    *,
    max_date: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    將 Yahoo 歷史日線與 TWSE/TPEx 官方日線雙源融合：
      - Yahoo 延遲缺最新一日 -> 以官方日線補齊至尾端
      - 同日兩源收盤價差異 > 1% -> 告警並優先採用官方價
      - 若指定 max_date -> 截斷晚於 max_date 的 K 棒，避免跨市場日界錯置
    """
    warnings: list[str] = []
    merged = [dict(b) for b in (bars or [])]
    if max_date:
        merged = [b for b in merged if b.get("date", "") <= max_date]

    if official_bar and (not max_date or official_bar["date"] <= max_date):
        off_d = official_bar["date"]
        if not merged:
            merged.append({
                **official_bar,
                "adj_close": official_bar["raw_close"],
                "source": "OFFICIAL_ONLY",
            })
        elif off_d > merged[-1]["date"]:
            latest_ratio = (
                merged[-1]["adj_close"] / merged[-1]["raw_close"]
                if merged[-1]["raw_close"] > 0
                else 1.0
            )
            merged.append({
                **official_bar,
                "adj_close": round(official_bar["raw_close"] * latest_ratio, 2),
                "source": "OFFICIAL_APPENDED",
            })
        elif off_d == merged[-1]["date"]:
            y_close = merged[-1]["raw_close"]
            o_close = official_bar["raw_close"]
            if o_close > 0:
                diff_pct = abs(y_close - o_close) / o_close * 100.0
                if diff_pct > 1.0:
                    warnings.append(
                        f"收盤價雙源差異 {diff_pct:.2f}%（Yahoo {y_close} vs 官方 {o_close}），已優先採用官方價"
                    )
                    ratio = merged[-1]["adj_close"] / y_close if y_close > 0 else 1.0
                    merged[-1]["raw_open"] = official_bar["raw_open"]
                    merged[-1]["raw_high"] = official_bar["raw_high"]
                    merged[-1]["raw_low"] = official_bar["raw_low"]
                    merged[-1]["raw_close"] = o_close
                    merged[-1]["adj_close"] = round(o_close * ratio, 2)
                    merged[-1]["volume"] = official_bar["volume"]
                    merged[-1]["source"] = "OFFICIAL_OVERRIDE"

    return merged, warnings


def parse_twse_mi_index_payload(payload: dict[str, Any]) -> tuple[str, dict[str, dict[str, Any]]]:
    """解析證交所 RWD MI_INDEX（ALLBUT0999）官方收盤行情，作為 STOCK_DAY_ALL 延遲或異常時的備援。"""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return "", {}
    d_str = parse_roc_date(str(payload.get("date") or ""))
    if not d_str:
        return "", {}

    rows_map: dict[str, dict[str, Any]] = {}
    for tbl in payload.get("tables") or []:
        fields = [str(f).strip() for f in (tbl.get("fields") or [])]
        if not {"證券代號", "開盤價", "最高價", "最低價", "收盤價", "成交股數"}.issubset(fields):
            continue
        idx_code = fields.index("證券代號")
        idx_vol = fields.index("成交股數")
        idx_open = fields.index("開盤價")
        idx_high = fields.index("最高價")
        idx_low = fields.index("最低價")
        idx_close = fields.index("收盤價")
        for r in tbl.get("data") or []:
            if not isinstance(r, list) or len(r) <= max(idx_code, idx_vol, idx_open, idx_high, idx_low, idx_close):
                continue
            c = str(r[idx_code]).strip()
            if not c:
                continue
            rows_map[c] = {
                "Date": d_str,
                "Code": c,
                "OpeningPrice": r[idx_open],
                "HighestPrice": r[idx_high],
                "LowestPrice": r[idx_low],
                "ClosingPrice": r[idx_close],
                "TradeVolume": r[idx_vol],
            }
        if rows_map:
            break
    return d_str, rows_map


def fetch_official_maps() -> dict[str, Any]:
    maps: dict[str, Any] = {
        "twse_day": {},
        "twse_val": {},
        "tpex_day": {},
        "tpex_val": {},
        "batch_dates": {},
        "errors": {},
    }
    today_tpe = dt.datetime.now(TZ_TAIPEI).date().isoformat()

    ok, data = _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", timeout=12, retries=1)
    if ok and isinstance(data, list) and data:
        for r in data:
            c = str(r.get("Code", "")).strip()
            if c:
                maps["twse_day"][c] = r
        maps["batch_dates"]["twse_price"] = parse_roc_date(str(data[0].get("Date", "")))
    elif not ok:
        maps["errors"]["twse_day"] = str(data)

    # 若 OpenAPI STOCK_DAY_ALL 失敗或日期落後今日（常見於盤後延遲更新），改抓 TWSE RWD MI_INDEX 備援
    if not maps["twse_day"] or (maps["batch_dates"].get("twse_price", "") < today_tpe):
        ok_mi, mi_data = _fetch_json(
            "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999",
            timeout=12,
            retries=1,
        )
        if ok_mi and isinstance(mi_data, dict):
            mi_date, mi_rows = parse_twse_mi_index_payload(mi_data)
            cur_twse_date = maps["batch_dates"].get("twse_price", "")
            if mi_rows and mi_date and (not cur_twse_date or mi_date >= cur_twse_date):
                maps["twse_day"] = mi_rows
                maps["batch_dates"]["twse_price"] = mi_date
                maps["errors"].pop("twse_day", None)
        elif not ok_mi and not maps["twse_day"]:
            maps["errors"]["twse_mi_index"] = str(mi_data)

    ok, data = _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL", timeout=10, retries=1)
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("Code", "")).strip()
            if c:
                maps["twse_val"][c] = r
    elif not ok:
        maps["errors"]["twse_val"] = str(data)

    ok, data = _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes", timeout=10, retries=1)
    if ok and isinstance(data, list):
        for r in data:
            c = str(r.get("SecuritiesCompanyCode", "")).strip()
            if c:
                maps["tpex_day"][c] = r
        if data:
            maps["batch_dates"]["tpex_price"] = parse_roc_date(str(data[0].get("Date", "")))
    elif not ok:
        maps["errors"]["tpex_day"] = str(data)

    if maps["tpex_day"]:
        ok, data = _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis", timeout=8, retries=0)
        if ok and isinstance(data, list):
            for r in data:
                c = str(r.get("SecuritiesCompanyCode", "")).strip()
                if c:
                    maps["tpex_val"][c] = r
        elif not ok:
            maps["errors"]["tpex_val"] = str(data)
    return maps



def parse_yahoo_chart_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    """解析 Yahoo Chart v8 JSON，抽出雙軌日線、現金股利（dividends）與分割（splits）事件。"""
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
        d_str = dt.datetime.fromtimestamp(ts, TZ_TAIPEI).strftime("%Y-%m-%d")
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

    events = r0.get("events") or {}
    dividends: dict[str, float] = {}
    for _, ev in (events.get("dividends") or {}).items():
        ts = ev.get("date")
        amt = _to_float(ev.get("amount"))
        if ts is not None and amt is not None and amt > 0:
            d_str = dt.datetime.fromtimestamp(int(ts), TZ_TAIPEI).strftime("%Y-%m-%d")
            dividends[d_str] = round(dividends.get(d_str, 0.0) + amt, 4)

    splits: dict[str, float] = {}
    for _, ev in (events.get("splits") or {}).items():
        ts = ev.get("date")
        num = _to_float(ev.get("numerator"))
        den = _to_float(ev.get("denominator"))
        if ts is not None and num and den and den > 0 and num > 0:
            ratio = round(num / den, 6)
            if abs(ratio - 1.0) > 1e-4:
                d_str = dt.datetime.fromtimestamp(int(ts), TZ_TAIPEI).strftime("%Y-%m-%d")
                splits[d_str] = ratio

    return {"bars": bars, "dividends": dividends, "splits": splits}


def fetch_yahoo_chart(code: str, market: str) -> dict[str, Any] | None:
    suffix = ".TW" if market == "TWSE" else ".TWO"
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{code}{suffix}?range=1y&interval=1d&events=div,splits"
        ok, data = _fetch_json(url, timeout=12, retries=1)
        if not ok or not isinstance(data, dict):
            continue
        parsed = parse_yahoo_chart_payload(data)
        if parsed and parsed.get("bars"):
            return parsed
    return None



def fetch_yahoo_bars(code: str, market: str) -> list[dict[str, Any]] | None:
    payload = fetch_yahoo_chart(code, market)
    return payload["bars"] if payload else None


def fetch_finmind(dataset: str, stock_id: str, start_date: str) -> list[dict[str, Any]] | None:
    qs = urllib.parse.urlencode({"dataset": dataset, "data_id": stock_id, "start_date": start_date})
    ok, data = _fetch_json(f"https://api.finmindtrade.com/api/v4/data?{qs}", timeout=15, retries=2)
    if not ok or not isinstance(data, dict) or data.get("status") != 200:
        return None
    return data.get("data") or []


def load_fundamentals_cache(cache_path: Path | None) -> dict[str, Any]:
    if not cache_path or not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_cache_valid(entry: dict[str, Any] | None, ttl_days: int, today: dt.date, *, rev_mode: bool = False) -> bool:
    if not entry or not entry.get("fetched_at") or entry.get("data") is None:
        return False
    try:
        fetched_d = dt.date.fromisoformat(str(entry["fetched_at"])[:10])
    except Exception:
        return False
    if rev_mode and 10 <= today.day <= 12:
        tenth = dt.date(today.year, today.month, 10)
        if fetched_d < tenth:
            return False
    return (today - fetched_d).days < ttl_days


def _slim_finmind_rows(field: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留排雷所需最小欄位，將 fundamentals_cache.json 從 ~1.6MB 瘦身至 ~30KB。"""
    if field == "inc":
        return [
            {"date": r.get("date"), "type": r.get("type"), "value": r.get("value")}
            for r in rows
            if r.get("type") == "OperatingIncome"
        ]
    if field == "cf":
        return [
            {"date": r.get("date"), "type": r.get("type"), "value": r.get("value")}
            for r in rows
            if r.get("type") == "CashFlowsFromOperatingActivities"
        ]
    if field == "rev":
        return [
            {
                "revenue_year": r.get("revenue_year"),
                "revenue_month": r.get("revenue_month"),
                "revenue": r.get("revenue"),
            }
            for r in rows
            if r.get("revenue_year") and r.get("revenue_month")
        ]
    return rows


def _get_cached_finmind(
    cache: dict[str, Any],
    code: str,
    field: str,
    dataset: str,
    start_date: str,
    ttl_days: int,
    today: dt.date,
    *,
    rev_mode: bool = False,
) -> list[dict[str, Any]] | None:
    stock_bucket = cache.setdefault(code, {})
    entry = stock_bucket.get(field)
    if _is_cache_valid(entry, ttl_days, today, rev_mode=rev_mode):
        slimmed = _slim_finmind_rows(field, entry["data"])
        if slimmed:
            entry["data"] = slimmed
            return slimmed
    fresh = fetch_finmind(dataset, code, start_date)
    if fresh is not None:
        slimmed = _slim_finmind_rows(field, fresh)
        if slimmed:
            stock_bucket[field] = {"fetched_at": today.isoformat(), "data": slimmed}
        return slimmed
    if entry and entry.get("data") is not None:
        return _slim_finmind_rows(field, entry["data"])
    return None


def compute_adjusted_scale_metrics(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """
    計算均線、乖離率、小哥布林通道／月線斜率／年線乖離／量比，並將過去 14~20 日高低收縮放至「今日除權息後尺度」
    計算 ATR14 與 20 日高點，徹底消除除息缺口灌水 ATR14 或殘留除息前高價扭曲移動停利線的問題（FIX-04 + v3.0）。
    """
    res: dict[str, Any] = {
        "ma20": None,
        "ma60": None,
        "ma240": None,
        "above_ma20": None,
        "bias60_pct": None,
        "bias240_pct": None,
        "atr14_raw": None,
        "high_20d_raw": None,
        "avg_turnover_20d_twd": None,
        "bb_pos": None,
        "bb_first_ignite": False,
        "ma20_slope_pct": None,
        "vol_ratio_20": None,
        "near_10d_high": False,
        "is_black_heavy": False,
        "ret_20d_pct": None,
    }
    if not bars:
        return res

    latest_ratio = (
        bars[-1]["adj_close"] / bars[-1]["raw_close"]
        if bars[-1]["raw_close"] > 0
        else 1.0
    )
    adj_c = [float(b["adj_close"]) for b in bars]

    if len(bars) >= 10:
        high_10 = max(adj_c[-10:])
        if high_10 > 0:
            res["near_10d_high"] = bool(adj_c[-1] >= high_10 * 0.97)

    if len(bars) >= 20:
        turnovers = [b["raw_close"] * b["volume"] for b in bars[-20:] if b["volume"] > 0]
        if turnovers:
            res["avg_turnover_20d_twd"] = round(sum(turnovers) / len(turnovers))

        vols20 = [float(b.get("volume") or 0) for b in bars[-20:]]
        avg_v20 = sum(vols20) / 20.0
        if avg_v20 > 0:
            vr = round(vols20[-1] / avg_v20, 2)
            res["vol_ratio_20"] = vr
            res["is_black_heavy"] = bool(bars[-1]["raw_close"] < bars[-1]["raw_open"] and vr >= 1.5)

        if len(adj_c) >= 21 and adj_c[-21] > 0:
            res["ret_20d_pct"] = round((adj_c[-1] / adj_c[-21] - 1.0) * 100.0, 2)

        # 20 日布林通道位階與首根亮燈偵測（純 Python 標準庫）
        def _bb_pos_at(end_idx: int) -> float | None:
            if end_idx < 19:
                return None
            w = adj_c[end_idx - 19 : end_idx + 1]
            m = sum(w) / 20.0
            var = sum((x - m) ** 2 for x in w) / 20.0
            sd = math.sqrt(var)
            if sd <= 1e-9:
                return 0.5
            up = m + 2.0 * sd
            lo = m - 2.0 * sd
            return (adj_c[end_idx] - lo) / (up - lo)

        cur_bb = _bb_pos_at(len(adj_c) - 1)
        if cur_bb is not None:
            res["bb_pos"] = round(cur_bb, 2)
            prev_above = 0
            for k in (2, 3, 4):
                if len(adj_c) - k >= 19:
                    pb = _bb_pos_at(len(adj_c) - k)
                    if pb is not None and pb >= 0.92:
                        prev_above += 1
            res["bb_first_ignite"] = bool(cur_bb >= 0.90 and prev_above <= 1)

        if len(adj_c) >= 25:
            ma20_now = sum(adj_c[-20:]) / 20.0
            ma20_prev5 = sum(adj_c[-25:-5]) / 20.0
            if ma20_prev5 > 0:
                res["ma20_slope_pct"] = round((ma20_now / ma20_prev5 - 1.0) * 100.0, 2)

        scaled_highs: list[float] = []
        for b in bars[-20:]:
            s_i = ((b["adj_close"] / b["raw_close"]) / latest_ratio) if (b["raw_close"] > 0 and latest_ratio > 0) else 1.0
            scaled_highs.append(b["raw_high"] * s_i)
        res["high_20d_raw"] = round(max(scaled_highs), 2)

        trs: list[float] = []
        for i in range(max(1, len(bars) - 14), len(bars)):
            cur, prv = bars[i], bars[i - 1]
            s_cur = ((cur["adj_close"] / cur["raw_close"]) / latest_ratio) if (cur["raw_close"] > 0 and latest_ratio > 0) else 1.0
            s_prv = ((prv["adj_close"] / prv["raw_close"]) / latest_ratio) if (prv["raw_close"] > 0 and latest_ratio > 0) else 1.0
            h_s = cur["raw_high"] * s_cur
            l_s = cur["raw_low"] * s_cur
            pc_s = prv["raw_close"] * s_prv
            trs.append(max(h_s - l_s, abs(h_s - pc_s), abs(l_s - pc_s)))
        if trs:
            res["atr14_raw"] = round(sum(trs) / len(trs), 2)

    if len(bars) >= 60:
        ma20 = round(sum(adj_c[-20:]) / 20.0, 2)
        ma60 = round(sum(adj_c[-60:]) / 60.0, 2)
        res["ma20"] = ma20
        res["ma60"] = ma60
        res["above_ma20"] = bool(adj_c[-1] >= ma20)
        if ma60 > 0:
            res["bias60_pct"] = round((adj_c[-1] - ma60) / ma60 * 100.0, 2)

    if len(bars) >= 120:
        long_w = adj_c[-240:] if len(adj_c) >= 240 else adj_c
        ma240 = round(sum(long_w) / len(long_w), 2)
        res["ma240"] = ma240
        if ma240 > 0:
            res["bias240_pct"] = round((adj_c[-1] - ma240) / ma240 * 100.0, 1)

    return res


def classify_xiaoge_season(
    *,
    ma20: float | None,
    ma60: float | None,
    above_ma20: bool | None,
    bias60_pct: float | None,
    bias240_pct: float | None,
    ma20_slope_pct: float | None,
    price_chip_div: bool,
    is_black_heavy: bool,
) -> tuple[str, str, str]:
    """權證小哥「四季投資法」狀態分類（純標準庫規則）。"""
    if ma20 is None or ma60 is None or bias60_pct is None:
        return "SPRING", "春", "春天・資料累積中"
    if bias60_pct < 0 and ma20 < ma60:
        return "WINTER", "冬", "冬天・空頭破線勿接刀"
    if (
        (bias60_pct >= 0 and above_ma20 is False)
        or (price_chip_div and is_black_heavy)
        or (bias240_pct is not None and bias240_pct > 55.0 and price_chip_div)
    ):
        return "AUTUMN", "秋", "秋天・高檔轉弱警戒"
    if above_ma20 is True and ma20 >= ma60 and (ma20_slope_pct is None or ma20_slope_pct >= -0.3):
        return "SUMMER", "夏", "夏天・多頭主升"
    return "SPRING", "春", "春天・低基期築底轉強"


def analyze_stock(
    meta: dict[str, Any],
    official: dict[str, Any],
    *,
    fetch_fundamentals: bool = True,
    fetch_news_always: bool = False,
    target_trade_date: str | None = None,
    fund_cache: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """掃描單一標的，回傳 (摘要物件, 近 20 交易日 K 棒與除權息事件供補帳使用)。"""
    code = meta["code"]
    name = meta["name"]
    market = meta["market"]
    asset_class = meta.get("asset_class", "TW_GENERAL_STOCK")
    sector = meta.get("sector", "一般產業")

    chart = fetch_yahoo_chart(code, market)
    raw_bars = chart["bars"] if chart else None
    dividends = chart["dividends"] if chart else {}
    splits = chart["splits"] if chart else {}

    official_bar = parse_official_bar(code, market, official)
    bars, data_warnings = merge_bars_with_official(raw_bars, official_bar, max_date=target_trade_date)

    latest_bar = bars[-1] if bars else None
    prev_bar = bars[-2] if len(bars) >= 2 else None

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

    metrics = compute_adjusted_scale_metrics(bars)
    ma20 = metrics["ma20"]
    ma60 = metrics["ma60"]
    above_ma20 = metrics["above_ma20"]
    bias60_pct = metrics["bias60_pct"]
    atr14_raw = metrics["atr14_raw"]
    high_20d_raw = metrics["high_20d_raw"]
    avg_turnover_20d_twd = metrics["avg_turnover_20d_twd"]

    fin_inc = fin_cf = fin_rev = fin_insti = None
    if fetch_fundamentals and asset_class == "TW_GENERAL_STOCK":
        today = dt.datetime.now(TZ_TAIPEI).date()
        cache_obj = fund_cache if fund_cache is not None else {}
        fin_inc = _get_cached_finmind(
            cache_obj, code, "inc", "TaiwanStockFinancialStatements",
            (today - dt.timedelta(days=520)).isoformat(), FUND_CACHE_FINANCIAL_TTL_DAYS, today,
        )
        fin_cf = _get_cached_finmind(
            cache_obj, code, "cf", "TaiwanStockCashFlowsStatement",
            (today - dt.timedelta(days=520)).isoformat(), FUND_CACHE_FINANCIAL_TTL_DAYS, today,
        )
        fin_rev = _get_cached_finmind(
            cache_obj, code, "rev", "TaiwanStockMonthRevenue",
            (today - dt.timedelta(days=540)).isoformat(), FUND_CACHE_REVENUE_TTL_DAYS, today, rev_mode=True,
        )
        fin_insti = fetch_finmind("TaiwanStockInstitutionalInvestorsBuySell", code, (today - dt.timedelta(days=25)).isoformat())

    insti_5d_lots = None
    insti_3d_lots = None
    foreign_5d_lots = None
    trust_5d_lots = None
    if fin_insti:
        by_d: dict[str, float] = {}
        by_f: dict[str, float] = {}
        by_t: dict[str, float] = {}
        for r in fin_insti:
            d = str(r.get("date", ""))
            net = (_to_float(r.get("buy")) or 0.0) - (_to_float(r.get("sell")) or 0.0)
            by_d[d] = by_d.get(d, 0.0) + net
            nm = str(r.get("name") or "")
            if "Foreign" in nm:
                by_f[d] = by_f.get(d, 0.0) + net
            elif "Investment_Trust" in nm:
                by_t[d] = by_t.get(d, 0.0) + net
        sd = sorted(by_d.keys())[-5:]
        if sd:
            insti_5d_lots = round(sum(by_d[d] for d in sd) / 1000.0)
            insti_3d_lots = round(sum(by_d[d] for d in sd[-3:]) / 1000.0)
            foreign_5d_lots = round(sum(by_f.get(d, 0.0) for d in sd) / 1000.0)
            trust_5d_lots = round(sum(by_t.get(d, 0.0) for d in sd) / 1000.0)

    # 權證小哥 v3.0 籌碼技術保護指標（價籌背離、疑似隔日沖、四季燈號）
    bb_pos = metrics["bb_pos"]
    bb_first_ignite = bool(metrics["bb_first_ignite"])
    ma20_slope_pct = metrics["ma20_slope_pct"]
    bias240_pct = metrics["bias240_pct"]
    vol_ratio_20 = metrics["vol_ratio_20"]
    near_high = bool(metrics["near_10d_high"]) or (bb_pos is not None and bb_pos >= 0.85)
    price_chip_div = bool(
        near_high
        and insti_5d_lots is not None and insti_5d_lots < -500
        and insti_3d_lots is not None and insti_3d_lots < -200
    )
    daytrade_dump_risk = bool(
        change_pct is not None and change_pct >= 8.5
        and vol_ratio_20 is not None and vol_ratio_20 >= 2.2
    )
    season_code, season_short, season_full = classify_xiaoge_season(
        ma20=ma20,
        ma60=ma60,
        above_ma20=above_ma20,
        bias60_pct=bias60_pct,
        bias240_pct=bias240_pct,
        ma20_slope_pct=ma20_slope_pct,
        price_chip_div=price_chip_div,
        is_black_heavy=bool(metrics["is_black_heavy"]),
    )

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
        ocfs = [
            q_cf[k]["CashFlowsFromOperatingActivities"]
            for k in sorted(q_cf.keys())[-3:]
            if q_cf[k].get("CashFlowsFromOperatingActivities") is not None
        ]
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
        elif yoy3[-1] <= SINGLE_MONTH_REV_CLIFF_PCT:
            latest_rev_yoy = yoy3[-1]
            flags.append({
                "id": "RF_REV_3M", "name": "營收動能", "status": "RED_FLAG",
                "summary": f"單月營收斷崖暴跌（最新 {yoy3[-1]:+.1f}%，觸及 -30% 警戒線）",
            })
        elif all(v < 0 for v in yoy3):
            latest_rev_yoy = yoy3[-1]
            flags.append({
                "id": "RF_REV_3M", "name": "營收動能", "status": "RED_FLAG",
                "summary": f"連 3 月營收年減（最新 {yoy3[-1]:+.1f}%）",
            })
        else:
            latest_rev_yoy = yoy3[-1]
            flags.append({
                "id": "RF_REV_3M", "name": "營收動能", "status": "PASS",
                "summary": f"最新月營收 YoY {yoy3[-1]:+.1f}%",
            })

    red_count = sum(1 for f in flags if f["status"] == "RED_FLAG")
    unknown_count = sum(1 for f in flags if f["status"] == "UNKNOWN")
    overall_status = "RED_FLAG" if red_count > 0 else ("UNKNOWN" if unknown_count > 0 else "PASS")

    news: dict[str, Any] = {
        "news_status": "SKIPPED",
        "mood": "NEUTRAL",
        "mood_label": "未過排雷略過新聞",
        "hard_veto": False,
        "score": 0,
        "pos_count": 0,
        "neg_count": 0,
        "items": [],
    }
    if overall_status == "PASS" or fetch_news_always:
        news = fetch_stock_news(
            code,
            name,
            max_items=5,
            trade_date=target_trade_date or trade_date or None,
            aliases=meta.get("news_aliases") or (),
            excludes=meta.get("news_excludes") or (),
            require_context=bool(meta.get("require_context")),
        )

    # Keep only recent 45 days of corporate actions for compact snapshot
    recent_dates = {b["date"] for b in bars[-30:]}
    corp_actions = {
        "dividends": {d: v for d, v in dividends.items() if d in recent_dates},
        "splits": {d: v for d, v in splits.items() if d in recent_dates},
    }

    summary = {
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
        "insti_3d_lots": insti_3d_lots,
        "foreign_5d_lots": foreign_5d_lots,
        "trust_5d_lots": trust_5d_lots,
        "latest_rev_yoy": latest_rev_yoy,
        "bb_pos": bb_pos,
        "bb_first_ignite": bb_first_ignite,
        "ma20_slope_pct": ma20_slope_pct,
        "bias240_pct": bias240_pct,
        "vol_ratio_20": vol_ratio_20,
        "ret_20d_pct": metrics["ret_20d_pct"],
        "price_chip_div": price_chip_div,
        "daytrade_dump_risk": daytrade_dump_risk,
        "season_code": season_code,
        "season_short": season_short,
        "season_full": season_full,
        "overall_status": overall_status,
        "red_count": red_count,
        "unknown_count": unknown_count,
        "flags": flags,
        "news": news,
        "corporate_actions": corp_actions,
        "data_warnings": data_warnings,
    }
    recent_bars = bars[-20:]
    return summary, recent_bars


def scan_universe(
    universe: dict[str, Any],
    held_codes: set[str] | None = None,
    *,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """掃描 0050 對照基準與全部候選台股／ETF（含雙源官方日線對齊與財報快取）。"""
    held = held_codes or set()
    official = fetch_official_maps()
    fund_cache = load_fundamentals_cache(cache_path)

    # 先以 0050（TWSE 大盤權值指標）鎖定全市場共同最新交易日，避免跨市場日界錯置
    bench, bench_recent = analyze_stock(
        universe["benchmark"],
        official,
        fetch_fundamentals=False,
        fetch_news_always=False,
        fund_cache=None,
    )
    target_trade_date = bench.get("trade_date") or official.get("batch_dates", {}).get("twse_price") or ""

    stocks: list[dict[str, Any]] = []
    recent_bars_map: dict[str, list[dict[str, Any]]] = {"0050": bench_recent}
    all_warnings: list[str] = []
    for src_k, err_msg in (official.get("errors") or {}).items():
        all_warnings.append(f"官方來源 {src_k} 抓取異常: {err_msg}")
    if bench.get("data_warnings"):
        all_warnings.extend(f"0050: {w}" for w in bench["data_warnings"])

    for meta in universe["stocks"]:
        popular_news = meta["code"] in held or meta["code"] in {"2330", "2317", "2382", "1216", "2412", "3293"}
        item, rbars = analyze_stock(
            meta,
            official,
            fetch_fundamentals=True,
            fetch_news_always=popular_news,
            target_trade_date=target_trade_date or None,
            fund_cache=fund_cache,
        )
        stocks.append(item)
        recent_bars_map[meta["code"]] = rbars
        if item.get("data_warnings"):
            all_warnings.extend(f"{meta['code']} {meta['name']}: {w}" for w in item["data_warnings"])
        time.sleep(0.05)

    if cache_path is not None:
        atomic_write_json(cache_path, fund_cache, compact=True)

    trade_date = target_trade_date or max((s.get("trade_date") or "" for s in stocks), default="")
    news_failed_codes = [s["code"] for s in stocks if (s.get("news") or {}).get("news_status") == "FETCH_FAILED"]
    unknown_codes = [s["code"] for s in stocks if s.get("overall_status") == "UNKNOWN"]

    return {
        "scanned_at": dt.datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M"),
        "trade_date": trade_date,
        "benchmark": bench,
        "stocks": stocks,
        "recent_bars": recent_bars_map,
        "data_health": {
            "official_twse_date": official.get("batch_dates", {}).get("twse_price", ""),
            "official_tpex_date": official.get("batch_dates", {}).get("tpex_price", ""),
            "news_failed_count": len(news_failed_codes),
            "news_failed_codes": news_failed_codes,
            "unknown_count": len(unknown_codes),
            "unknown_codes": unknown_codes,
            "warnings": all_warnings[:20],
        },
    }
