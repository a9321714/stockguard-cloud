#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_paper_trader.py - StockGuard-Cloud v2.0 全套防作弊與回歸測試（涵蓋 FIX-01 ~ FIX-09）
使用 Python 標準庫 unittest，零外部相依，GitHub Actions 與本機皆可秒跑！
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.market_scanner import (
    classify_xiaoge_season,
    compute_adjusted_scale_metrics,
    fetch_yahoo_chart,
    merge_bars_with_official,
    parse_official_bar,
    parse_roc_date,
    parse_twse_mi_index_payload,
)
from engine.news_scanner import (
    _is_blocked_source,
    classify_headline,
    headline_matches_stock,
    safe_url,
    summarize_news_items,
)
from engine.paper_trader import (
    create_initial_ledger,
    evaluate_risk_regime,
    step_trading_day,
)
from run_daily import run_with_catchup


def _make_stock(
    code: str,
    name: str,
    *,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    trade_date: str = "",
    status: str = "PASS",
    asset_class: str = "TW_GENERAL_STOCK",
    sector: str = "半導體",
    above_ma20: bool = True,
    bias60: float = 4.0,
    atr14: float = 2.0,
    change_pct: float = 1.0,
    insti_5d_lots: int = 500,
    news_veto: bool = False,
    news_score: int = 2,
    news_status: str = "OK",
    corporate_actions: dict | None = None,
):
    return {
        "code": code,
        "name": name,
        "market": "TWSE",
        "asset_class": asset_class,
        "sector": sector,
        "trade_date": trade_date,
        "raw_open": open_p,
        "raw_high": high_p,
        "raw_low": low_p,
        "raw_close": close_p,
        "change_pct": change_pct,
        "above_ma20": above_ma20,
        "bias60_pct": bias60,
        "atr14_raw": atr14,
        "high_20d_raw": high_p,
        "insti_5d_lots": insti_5d_lots,
        "latest_rev_yoy": 12.0,
        "overall_status": status,
        "red_count": 0 if status == "PASS" else 1,
        "unknown_count": 0,
        "flags": [
            {"id": "RF_MA60_TREND", "name": "站上季線", "status": "PASS" if status == "PASS" else "RED_FLAG", "summary": "測試"}
        ],
        "news": {
            "news_status": news_status,
            "mood": "FETCH_FAILED" if news_status == "FETCH_FAILED" else ("NEGATIVE" if news_veto else ("POSITIVE" if news_score > 0 else "NEUTRAL")),
            "mood_label": "新聞源暫時異常" if news_status == "FETCH_FAILED" else ("新聞偏空避雷" if news_veto else "新聞偏利多"),
            "hard_veto": news_veto,
            "score": -2 if news_veto else news_score,
            "items": [{
                "date": trade_date or "2026-12-16",
                "title": f"{name} 測試新聞",
                "source": "經濟日報",
                "link": "https://example.com/news/1",
                "sentiment": "NEGATIVE" if news_veto else "POSITIVE",
                "label": "偏利空" if news_veto else "偏利多",
            }],
        },
        "corporate_actions": corporate_actions or {"dividends": {}, "splits": {}},
    }


class TestStockGuardCloudV2(unittest.TestCase):
    # --- FIX-06: Universe canonical sector enum & asset class validation ---
    def test_fix06_universe_canonical_sectors_and_etf_contract(self):
        uni = json.loads((ROOT / "config" / "universe_30.json").read_text(encoding="utf-8"))
        canonical = set(uni["canonical_sectors"])
        self.assertIn(uni["benchmark"]["sector"], canonical)
        self.assertEqual(uni["benchmark"]["asset_class"], "TW_ETF")

        seen_codes = set()
        for s in uni["stocks"]:
            self.assertNotIn(s["code"], seen_codes, f"重複股票代碼: {s['code']}")
            seen_codes.add(s["code"])
            self.assertIn(s["sector"], canonical, f"{s['code']} {s['name']} 使用未規範產業: {s['sector']}")
            if s["code"].startswith("00"):
                self.assertEqual(s["asset_class"], "TW_ETF")
            else:
                self.assertEqual(s["asset_class"], "TW_GENERAL_STOCK")

    # --- FIX-05 & FIX-08: News entity disambiguation, market-clause defense, nuclear veto & safe_url ---
    def test_fix05_real_case_news_disambiguation_and_security(self):
        # 1216 date collision & 統一投信 collision
        uni = json.loads((ROOT / "config" / "universe_30.json").read_text(encoding="utf-8"))
        m1216 = next(s for s in uni["stocks"] if s["code"] == "1216")
        self.assertFalse(headline_matches_stock(
            "1216台股收盤重挫，外資大賣科技股",
            "1216", "統一", aliases=m1216["news_aliases"], excludes=m1216["news_excludes"],
        ))
        self.assertFalse(headline_matches_stock(
            "主動統一(00981A)統一投信ETF配息創高",
            "1216", "統一", aliases=m1216["news_aliases"], excludes=m1216["news_excludes"],
        ))
        self.assertTrue(headline_matches_stock(
            "統一企業(1216)法說看好營收創同期新高",
            "1216", "統一", aliases=m1216["news_aliases"], excludes=m1216["news_excludes"],
        ))

        # 5347 世界 requires context / alias
        m5347 = next(s for s in uni["stocks"] if s["code"] == "5347")
        self.assertFalse(headline_matches_stock(
            "全世界氣候高峰會落幕", "5347", "世界",
            aliases=m5347["news_aliases"], require_context=True,
        ))
        self.assertTrue(headline_matches_stock(
            "世界先進(5347)營收年增優於預期", "5347", "世界",
            aliases=m5347["news_aliases"], require_context=True,
        ))

        # 2412 中華電 & 3045 台灣大 market-clause "重挫" MUST NOT false-kill contrarian stock!
        cls_2412 = classify_headline(
            "台股賣壓重挫之際逆勢創天價 中華電信強勢收漲",
            stock_name="中華電", aliases=("中華電信",), code="2412",
        )
        self.assertEqual(cls_2412["sentiment"], "POSITIVE")
        cls_3045 = classify_headline(
            "電子類股帶頭殺台股11日重挫2065點 台灣大強勢收漲1.19%",
            stock_name="台灣大", aliases=("台灣大哥大",), code="3045",
        )
        self.assertEqual(cls_3045["sentiment"], "POSITIVE")

        # 48h nuclear negative overrides MIXED positive words
        cls_nuc = classify_headline("某公司營收年增亮眼但遭列處置股並財報重編")
        self.assertEqual(cls_nuc["sentiment"], "NEGATIVE")
        self.assertTrue(cls_nuc["has_nuclear"])
        summ = summarize_news_items([
            {"sentiment": "POSITIVE", "has_nuclear": False, "is_recent_48h": False},
            {"sentiment": "POSITIVE", "has_nuclear": False, "is_recent_48h": False},
            {"sentiment": "NEGATIVE", "has_nuclear": True, "is_recent_48h": True},
        ])
        self.assertTrue(summ["hard_veto"])

        # Anonymous forum blocked & XSS URL blocked
        self.assertTrue(_is_blocked_source("股市爆料同學會", "6148 驊宏資明天漲停"))
        self.assertEqual(safe_url("javascript:alert(1)"), "")
        self.assertEqual(safe_url("https://money.udn.com/story/123"), "https://money.udn.com/story/123")

    # --- FIX-02: Official TWSE/TPEx ROC date, dual-source merge & >1% override ---
    def test_fix02_roc_date_and_official_dual_source_merge(self):
        self.assertEqual(parse_roc_date("1151216"), "2026-12-16")
        self.assertEqual(parse_roc_date("115/12/15"), "2026-12-15")
        self.assertEqual(parse_roc_date("2026-12-17"), "2026-12-17")

        yahoo_bars = [
            {"date": "2026-12-15", "raw_open": 100.0, "raw_high": 102.0, "raw_low": 99.0, "raw_close": 101.0, "adj_close": 101.0, "volume": 10000}
        ]
        official_newer = {"date": "2026-12-16", "raw_open": 101.5, "raw_high": 103.0, "raw_low": 101.0, "raw_close": 102.5, "volume": 12000}
        merged, warns = merge_bars_with_official(yahoo_bars, official_newer)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[-1]["date"], "2026-12-16")
        self.assertEqual(merged[-1]["raw_close"], 102.5)
        self.assertEqual(warns, [])

        # >1% discrepancy -> override with official + emit warning
        official_override = {"date": "2026-12-15", "raw_open": 104.0, "raw_high": 106.0, "raw_low": 103.0, "raw_close": 105.0, "volume": 15000}
        merged2, warns2 = merge_bars_with_official(yahoo_bars, official_override)
        self.assertEqual(merged2[-1]["raw_close"], 105.0)
        self.assertEqual(len(warns2), 1)

    # --- FIX-01: Safe snapshot rerun produces bit-exact identical state ---
    def test_fix01_snapshot_rollback_rerun_is_bit_exact(self):
        ledger_init = create_initial_ledger("2026-12-16")
        scan1 = {
            "trade_date": "2026-12-16",
            "scanned_at": "2026-12-16 16:35",
            "benchmark": {"raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=1000.0, high_p=1010.0, low_p=995.0, close_p=1005.0, trade_date="2026-12-16")],
        }
        snap_before = copy.deepcopy(ledger_init)
        r_first = step_trading_day(ledger_init, scan1)
        # Same day direct call MUST be skipped (never corrupt mutated ledger!)
        r_dup = step_trading_day(ledger_init, scan1)
        self.assertTrue(r_dup["skipped"])
        self.assertEqual(len(ledger_init["ai_account"]["positions"]), 0)

        # Safe rollback rerun from snapshot MUST match 100% bit-exact
        r_rerun = step_trading_day(snap_before, scan1)
        self.assertEqual(r_first["ledger"], r_rerun["ledger"])

    # --- FIX-03: Zero cash-flow dilution under 12 monthly deposits & Dual Hysteresis Unlock ---
    def test_fix03_twr_zero_dilution_and_hysteresis_unlock(self):
        ledger = create_initial_ledger("2026-01-02")
        # Simulate +50% gain on initial 500k (NAV = 1.50, equity = 750k, zero positions for clean math)
        ledger["ai_account"]["cash"] = 750_000.0
        ledger["ai_account"]["nav"] = 1.50
        ledger["equity_curve"].append({
            "date": "2026-01-02", "total_invested": 500_000, "ai_equity": 750_000,
            "ai_nav": 1.50, "ai_return_pct": 50.0, "bench_equity": 500_000, "bench_nav": 1.0,
            "bench_return_pct": 0.0, "alpha_pct": 50.0, "bench_above_ma20": True, "cash": 750_000, "positions_count": 0,
        })
        ledger["last_trade_date"] = "2026-01-02"

        # Now run 12 monthly deposits (+20,000 each = +240,000) with zero trading P&L change!
        for mo in range(1, 13):
            d = f"2026-{mo:02d}-10"
            scan = {
                "trade_date": d,
                "scanned_at": f"{d} 16:35",
                "benchmark": {"trade_date": d, "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
                "stocks": [],
            }
            step_trading_day(ledger, scan)

        self.assertEqual(ledger["ai_account"]["total_invested"], 740_000.0)
        latest = ledger["equity_curve"][-1]
        self.assertAlmostEqual(latest["ai_twr_pct"], 50.0, places=2)
        self.assertEqual(ledger["risk_regime"]["current_drawdown_pct"], 0.0)
        self.assertNotEqual(ledger["risk_regime"]["mode"], "CIRCUIT_BREAKER")

        # Test Dual Hysteresis Unlock:
        # (a) 3 consecutive losses -> CIRCUIT_BREAKER, then unlocks after 10 trading days!
        l2 = create_initial_ledger("2026-01-02")
        l2["ai_account"]["trade_history"] = [
            {"date": "2026-01-05", "action": "SELL", "pnl": -5000.0},
            {"date": "2026-01-06", "action": "SELL", "pnl": -4000.0},
            {"date": "2026-01-07", "action": "SELL", "pnl": -3000.0},
        ]
        l2["equity_curve"] = [{"date": f"2026-01-{7+i:02d}", "ai_nav": 0.98, "bench_above_ma20": True} for i in range(6)]
        reg_locked = evaluate_risk_regime(l2, {"bias60_pct": 5.0, "above_ma20": True})
        self.assertEqual(reg_locked["mode"], "CIRCUIT_BREAKER")
        # Add 5 more trading days (total 10 days strictly after 2026-01-07) -> unlocks!
        l2["equity_curve"].extend({"date": f"2026-01-{13+i:02d}", "ai_nav": 0.98, "bench_above_ma20": True} for i in range(5))
        reg_unlocked = evaluate_risk_regime(l2, {"bias60_pct": 5.0, "above_ma20": True})
        self.assertEqual(reg_unlocked["mode"], "NORMAL")

        # (b) -9% TWR drawdown -> CIRCUIT_BREAKER, recovers to -3.5% (> -4%) -> RECOVERY_BUFFER (15% / 4 pos / 1.5% risk)
        l3 = create_initial_ledger("2026-01-02")
        l3["equity_curve"] = [
            {"date": "2026-01-02", "ai_nav": 1.00, "bench_above_ma20": True},
            {"date": "2026-01-03", "ai_nav": 0.91, "bench_above_ma20": False},  # -9% triggers DD_BREAKER
        ]
        self.assertEqual(evaluate_risk_regime(l3, {"bias60_pct": 5.0, "above_ma20": False})["mode"], "CIRCUIT_BREAKER")
        l3["equity_curve"].append({"date": "2026-01-04", "ai_nav": 0.965, "bench_above_ma20": True})  # -3.5% > -4%
        reg_rec = evaluate_risk_regime(l3, {"bias60_pct": 5.0, "above_ma20": True})
        self.assertEqual(reg_rec["mode"], "RECOVERY_BUFFER")
        self.assertEqual(reg_rec["max_positions"], 4)
        self.assertEqual(reg_rec["single_alloc_pct"], 0.15)
        self.assertEqual(reg_rec["single_risk_pct"], 0.015)

    # --- FIX-04: Ex-dividend no false stop + 0050 1-for-4 split + adjusted ATR14 ---
    def test_fix04_dividend_no_false_stop_and_0050_split(self):
        ledger = create_initial_ledger("2026-06-01")
        # Day 1: plan BUY high-yield stock at 100.0
        s1 = _make_stock("2412", "中華電", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, trade_date="2026-06-01", sector="電信防禦")
        step_trading_day(ledger, {
            "trade_date": "2026-06-01", "scanned_at": "2026-06-01 16:35",
            "benchmark": {"trade_date": "2026-06-01", "raw_open": 200.0, "raw_close": 200.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s1],
        })
        # Day 2: buy 2412 at 100.0 (stop ~94.0) & buy 0050 at 200.0 (~2496 shares)
        s2 = _make_stock("2412", "中華電", open_p=100.0, high_p=101.0, low_p=99.5, close_p=100.0, trade_date="2026-06-02", sector="電信防禦")
        step_trading_day(ledger, {
            "trade_date": "2026-06-02", "scanned_at": "2026-06-02 16:35",
            "benchmark": {"trade_date": "2026-06-02", "raw_open": 200.0, "raw_close": 200.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s2],
        })
        pos_before = ledger["ai_account"]["positions"][0]
        old_stop = pos_before["stop_price"]
        b_shares_before = ledger["bench_0050"]["shares"]
        b_eq_before = ledger["equity_curve"][-1]["bench_equity"]

        # Day 3: 2412 goes ex-dividend 7.0 TWD (opens at 93.0, below old stop 94.0!) AND 0050 executes 1-for-4 split (price 200 -> 50)!
        s3 = _make_stock(
            "2412", "中華電", open_p=93.0, high_p=93.5, low_p=92.5, close_p=93.2,
            trade_date="2026-06-03", sector="電信防禦",
            corporate_actions={"dividends": {"2026-06-03": 7.0}, "splits": {}},
        )
        step_trading_day(ledger, {
            "trade_date": "2026-06-03", "scanned_at": "2026-06-03 16:35",
            "benchmark": {
                "trade_date": "2026-06-03", "raw_open": 50.0, "raw_close": 50.0, "bias60_pct": 5.0, "above_ma20": True,
                "corporate_actions": {"dividends": {}, "splits": {"2026-06-03": 4.0}},
            },
            "stocks": [s3],
        })
        # 2412 MUST NOT be stopped out, stop shifted down by 7.0, cash dividend credited!
        self.assertEqual(len(ledger["ai_account"]["positions"]), 1)
        self.assertAlmostEqual(ledger["ai_account"]["positions"][0]["stop_price"], round(old_stop - 7.0, 2), places=2)
        self.assertGreater(ledger["ai_account"]["realized_dividends"], 0)
        # 0050 shares 4x and equity zero jump!
        self.assertEqual(ledger["bench_0050"]["shares"], b_shares_before * 4)
        self.assertAlmostEqual(ledger["equity_curve"][-1]["bench_equity"], b_eq_before, delta=2)

        # Adjusted-scale ATR14 immune to ex-div jump
        bars = []
        for i in range(20):
            ex = i >= 15
            raw_p = 90.0 if ex else 100.0
            adj_p = 90.0  # flat total return!
            bars.append({"date": f"2026-06-{i+1:02d}", "raw_open": raw_p, "raw_high": raw_p + 1, "raw_low": raw_p - 1, "raw_close": raw_p, "adj_close": adj_p, "volume": 100000})
        m = compute_adjusted_scale_metrics(bars)
        self.assertLess(m["atr14_raw"], 2.5)  # would be inflated if raw ex-div gap (-10) polluted TR!

    # --- FIX-05 & FIX-07: Odd-lot 0.2% slippage, gap-down <-3.5% guard, limit-down lock, stale quote & FETCH_FAILED ---
    def test_fix05_fix07_odd_lot_slippage_gap_down_limit_down_and_fail_closed(self):
        ledger = create_initial_ledger("2026-12-16")
        # Day 1: 2330 (1000 TWD -> odd lot ~99 shares), 006208 (ETF, 100 TWD -> ~998 odd lot), 2308 (news FETCH_FAILED -> blocked!)
        s_2330 = _make_stock("2330", "台積電", open_p=1000.0, high_p=1010.0, low_p=995.0, close_p=1000.0, trade_date="2026-12-16", sector="半導體", news_score=3)
        s_etf = _make_stock("006208", "富邦台50", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, trade_date="2026-12-16", asset_class="TW_ETF", sector="台股大盤ETF", news_score=2)
        s_fail = _make_stock("2308", "台達電", open_p=300.0, high_p=305.0, low_p=298.0, close_p=300.0, trade_date="2026-12-16", sector="電子零組件", news_status="FETCH_FAILED")

        step_trading_day(ledger, {
            "trade_date": "2026-12-16", "scanned_at": "2026-12-16 16:35",
            "benchmark": {"trade_date": "2026-12-16", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s_2330, s_etf, s_fail],
        })
        planned_codes = [o["code"] for o in ledger["ai_account"]["pending_orders"]]
        self.assertIn("2330", planned_codes)
        self.assertIn("006208", planned_codes)
        self.assertNotIn("2308", planned_codes)  # Fail-Closed blocked FETCH_FAILED!
        etf_order = next(o for o in ledger["ai_account"]["pending_orders"] if o["code"] == "006208")
        self.assertIn("3 條技術與流動性排雷全過", etf_order["reason"])

        # Day 2: 2330 buys as odd lot (<1000 shares -> +0.2% slippage = 1002.0!); 006208 gaps DOWN -5% (95.0 -> cancelled!)
        step_trading_day(ledger, {
            "trade_date": "2026-12-17", "scanned_at": "2026-12-17 16:35",
            "benchmark": {"trade_date": "2026-12-17", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [
                _make_stock("2330", "台積電", open_p=1000.0, high_p=1010.0, low_p=998.0, close_p=1005.0, trade_date="2026-12-17", sector="半導體"),
                _make_stock("006208", "富邦台50", open_p=95.0, high_p=96.0, low_p=94.0, close_p=95.0, trade_date="2026-12-17", asset_class="TW_ETF", sector="台股大盤ETF"),
            ],
        })
        self.assertEqual(len(ledger["ai_account"]["positions"]), 1)
        pos = ledger["ai_account"]["positions"][0]
        self.assertEqual(pos["code"], "2330")
        self.assertEqual(pos["entry_price"], 1002.0)  # +0.2% odd-lot slippage applied!
        self.assertTrue(any("放棄接刀" in msg for msg in ledger["daily_reports"][0]["skipped_orders"]))

        # Day 3: 2330 breaks MA20 -> schedules SELL; Day 4: 2330 is LIMIT-DOWN LOCKED (high==low, -10%) -> SELL MUST defer!
        step_trading_day(ledger, {
            "trade_date": "2026-12-18", "scanned_at": "2026-12-18 16:35",
            "benchmark": {"trade_date": "2026-12-18", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=995.0, high_p=998.0, low_p=980.0, close_p=985.0, trade_date="2026-12-18", above_ma20=False, sector="半導體")],
        })
        self.assertEqual(ledger["ai_account"]["pending_orders"][0]["action"], "SELL")

        # Day 4: limit-down locked!
        step_trading_day(ledger, {
            "trade_date": "2026-12-21", "scanned_at": "2026-12-21 16:35",
            "benchmark": {"trade_date": "2026-12-21", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=887.0, high_p=887.0, low_p=887.0, close_p=887.0, change_pct=-9.95, trade_date="2026-12-21", above_ma20=False, sector="半導體")],
        })
        self.assertEqual(len(ledger["ai_account"]["positions"]), 1)  # Still held, not falsely sold!
        self.assertEqual(ledger["ai_account"]["pending_orders"][0]["action"], "SELL")  # Deferred SELL retained!

        # Day 5: stale quote (2026-12-21 instead of 2026-12-22) -> SELL still retained & valued at last_close 887 (not entry 1002!)
        r5 = step_trading_day(ledger, {
            "trade_date": "2026-12-22", "scanned_at": "2026-12-22 16:35",
            "benchmark": {"trade_date": "2026-12-22", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=887.0, high_p=887.0, low_p=887.0, close_p=887.0, trade_date="2026-12-21", above_ma20=False, sector="半導體")],
        })
        self.assertEqual(len(ledger["ai_account"]["positions"]), 1)
        self.assertEqual(r5["dashboard_data"]["latest_positions_view"][0]["current_price"], 887.0)
        self.assertTrue(r5["dashboard_data"]["latest_positions_view"][0]["quote_stale"])

        # Day 6: unlocks at 860.0 -> executes SELL with -0.2% odd-lot slippage = 858.28!
        step_trading_day(ledger, {
            "trade_date": "2026-12-23", "scanned_at": "2026-12-23 16:35",
            "benchmark": {"trade_date": "2026-12-23", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=860.0, high_p=870.0, low_p=850.0, close_p=865.0, change_pct=-3.0, trade_date="2026-12-23", status="RED_FLAG", above_ma20=False, sector="半導體")],
        })
        self.assertEqual(len(ledger["ai_account"]["positions"]), 0)
        last_sell = ledger["ai_account"]["trade_history"][-1]
        self.assertEqual(last_sell["action"], "SELL")
        self.assertEqual(last_sell["price"], round(860.0 * 0.998, 2))
        self.assertTrue(last_sell["slippage_applied"])

    # --- FIX-02: Multi-day Catch-up Loop ---
    def test_fix02_multiday_catchup_loop_replays_missed_day_fill_and_stop(self):
        ledger = create_initial_ledger("2026-12-16")
        s1 = _make_stock("2330", "台積電", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, trade_date="2026-12-16", sector="半導體")
        step_trading_day(ledger, {
            "trade_date": "2026-12-16", "scanned_at": "2026-12-16 16:35",
            "benchmark": {"trade_date": "2026-12-16", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s1],
        })
        # Suppose 2026-12-17 was missed, and scanner runs on 2026-12-18 with recent_bars covering 12/16, 12/17, 12/18!
        scan_18 = {
            "trade_date": "2026-12-18",
            "scanned_at": "2026-12-18 16:35",
            "benchmark": {"trade_date": "2026-12-18", "raw_open": 102.0, "raw_high": 103.0, "raw_low": 101.0, "raw_close": 102.5, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2330", "台積電", open_p=103.0, high_p=104.0, low_p=102.0, close_p=103.5, trade_date="2026-12-18", sector="半導體")],
            "recent_bars": {
                "0050": [
                    {"date": "2026-12-16", "raw_open": 100.0, "raw_high": 101.0, "raw_low": 99.0, "raw_close": 100.0},
                    {"date": "2026-12-17", "raw_open": 101.0, "raw_high": 102.0, "raw_low": 100.5, "raw_close": 101.5},
                    {"date": "2026-12-18", "raw_open": 102.0, "raw_high": 103.0, "raw_low": 101.0, "raw_close": 102.5},
                ],
                "2330": [
                    {"date": "2026-12-16", "raw_open": 100.0, "raw_high": 101.0, "raw_low": 99.0, "raw_close": 100.0},
                    {"date": "2026-12-17", "raw_open": 101.0, "raw_high": 103.0, "raw_low": 100.5, "raw_close": 102.5},
                    {"date": "2026-12-18", "raw_open": 103.0, "raw_high": 104.0, "raw_low": 102.0, "raw_close": 103.5},
                ],
            },
        }
        run_with_catchup(ledger, scan_18)
        curve_dates = [p["date"] for p in ledger["equity_curve"]]
        self.assertEqual(curve_dates, ["2026-12-16", "2026-12-17", "2026-12-18"])
        # Bought on missed day 2026-12-17 at 101.0 (not lost or delayed to 12/18!)
        self.assertEqual(ledger["ai_account"]["positions"][0]["entry_date"], "2026-12-17")

    # --- FIX-08 & FIX-09: Core ledger slimming & 20-trade diagnosis threshold ---
    def test_fix08_fix09_slim_ledger_and_diagnosis_threshold(self):
        ledger = create_initial_ledger("2026-12-16")
        s1 = _make_stock("2330", "台積電", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, trade_date="2026-12-16", sector="半導體")
        res = step_trading_day(ledger, {
            "trade_date": "2026-12-16", "scanned_at": "2026-12-16 16:35",
            "benchmark": {"trade_date": "2026-12-16", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s1],
        })
        self.assertNotIn("latest_radar", res["ledger"])
        self.assertNotIn("latest_positions_view", res["ledger"])
        self.assertIn("latest_radar", res["dashboard_data"])

        # 12 trades -> early reference warning; 20 trades -> formal warning
        ledger["ai_account"]["trade_history"] = [{"date": "2026-12-16", "action": "SELL", "pnl": -1000.0} for _ in range(12)]
        reg12 = evaluate_risk_regime(ledger, {"bias60_pct": 5.0})
        self.assertIn("早期趨勢參考", reg12["diagnosis"])
        ledger["ai_account"]["trade_history"].extend([{"date": "2026-12-16", "action": "SELL", "pnl": -1000.0} for _ in range(8)])
        reg20 = evaluate_risk_regime(ledger, {"bias60_pct": 5.0})
        self.assertNotIn("早期趨勢參考", reg20["diagnosis"])
        self.assertIn("警訊", reg20["diagnosis"])

    # --- Hotfix Regression: 3+ staggered backup crons & raw.githubusercontent live sync ---
    def test_ci_schedule_redundancy_and_pages_live_sync(self):
        yml = (ROOT / ".github" / "workflows" / "stockguard_daily.yml").read_text(encoding="utf-8")
        crons = [line.strip() for line in yml.splitlines() if line.strip().startswith("- cron:")]
        self.assertGreaterEqual(len(crons), 3, "必須至少設定 3 個錯峰保底排程防 GitHub 免費排程丟包")
        self.assertIn("concurrency:", yml)
        self.assertIn("git push origin HEAD:main", yml)

        tpl = (ROOT / "web_src" / "template.html").read_text(encoding="utf-8")
        self.assertIn("https://raw.githubusercontent.com", tpl)
        self.assertIn("pickFresherPayload", tpl)
        self.assertIn("backtest_summary.json", tpl)
        self.assertIn('data-tab="backtest"', tpl)

    # --- v3.0 Integration: Xiaoge Bollinger/Slope/Season + Revenue Fusion Guardrails ---
    def test_v3_xiaoge_metrics_and_season_classification(self):
        bars = []
        p = 100.0
        for i in range(130):
            if i >= 115:
                p *= 1.012
            else:
                p *= 1.0004
            bars.append({
                "date": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
                "raw_open": round(p * 0.995, 2),
                "raw_high": round(p * 1.01, 2),
                "raw_low": round(p * 0.99, 2),
                "raw_close": round(p, 2),
                "adj_close": round(p, 2),
                "volume": 25000 if i == 129 else 10000,
            })
        m = compute_adjusted_scale_metrics(bars)
        self.assertIsNotNone(m["bb_pos"])
        self.assertIsNotNone(m["ma20_slope_pct"])
        self.assertIsNotNone(m["bias240_pct"])
        self.assertGreater(m["vol_ratio_20"], 2.0)

        s_code, s_short, _ = classify_xiaoge_season(
            ma20=m["ma20"], ma60=m["ma60"], above_ma20=m["above_ma20"],
            bias60_pct=m["bias60_pct"], bias240_pct=m["bias240_pct"],
            ma20_slope_pct=m["ma20_slope_pct"], price_chip_div=False, is_black_heavy=False,
        )
        self.assertEqual(s_code, "SUMMER")
        self.assertEqual(s_short, "夏")

        w_code, _, _ = classify_xiaoge_season(
            ma20=90.0, ma60=100.0, above_ma20=False,
            bias60_pct=-8.0, bias240_pct=-10.0, ma20_slope_pct=-2.0,
            price_chip_div=False, is_black_heavy=False,
        )
        self.assertEqual(w_code, "WINTER")

    def test_v3_paper_trader_blocks_divergence_daytrade_and_prioritizes_fusion(self):
        ledger = create_initial_ledger("2026-12-16")
        s_div = _make_stock("2303", "聯電", open_p=50.0, high_p=52.0, low_p=49.5, close_p=51.0, trade_date="2026-12-16", sector="半導體")
        s_div["price_chip_div"] = True  # 高檔價籌背離 -> 應直接擋買

        s_dt = _make_stock("2317", "鴻海", open_p=200.0, high_p=218.0, low_p=199.0, close_p=218.0, change_pct=9.2, trade_date="2026-12-16", sector="AI伺服器")
        s_dt["daytrade_dump_risk"] = True  # 疑似隔日沖爆量漲停 -> 應直接擋買

        s_plain = _make_stock("2308", "台達電", open_p=400.0, high_p=405.0, low_p=398.0, close_p=402.0, trade_date="2026-12-16", sector="電子零組件")
        s_plain["latest_rev_yoy"] = 3.0
        s_plain["season_code"] = "SPRING"

        s_fusion = _make_stock("2345", "智邦", open_p=600.0, high_p=620.0, low_p=598.0, close_p=618.0, trade_date="2026-12-16", sector="通信網路")
        s_fusion["latest_rev_yoy"] = 28.5
        s_fusion["bb_pos"] = 0.94
        s_fusion["bb_first_ignite"] = True
        s_fusion["ma20_slope_pct"] = 1.8
        s_fusion["season_code"] = "SUMMER"
        s_fusion["season_full"] = "夏天・多頭主升"

        step_trading_day(ledger, {
            "trade_date": "2026-12-16", "scanned_at": "2026-12-16 16:35",
            "benchmark": {"trade_date": "2026-12-16", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s_div, s_dt, s_plain, s_fusion],
        })
        planned = ledger["ai_account"]["pending_orders"]
        codes = [o["code"] for o in planned]
        self.assertNotIn("2303", codes)
        self.assertNotIn("2317", codes)
        self.assertEqual(codes[0], "2345")  # 策略 E 融合滿分應排第 1 順位
        self.assertIn("布林首亮燈", planned[0]["reason"])

        # Day 2 買進 2345，Day 3 漲超過 +5% 但出現高檔價籌背離 -> 觸發保命出場！
        step_trading_day(ledger, {
            "trade_date": "2026-12-17", "scanned_at": "2026-12-17 16:35",
            "benchmark": {"trade_date": "2026-12-17", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [_make_stock("2345", "智邦", open_p=620.0, high_p=630.0, low_p=615.0, close_p=625.0, trade_date="2026-12-17", sector="通信網路")],
        })
        self.assertEqual(ledger["ai_account"]["positions"][0]["code"], "2345")

        s_exit = _make_stock("2345", "智邦", open_p=655.0, high_p=665.0, low_p=650.0, close_p=660.0, trade_date="2026-12-18", sector="通信網路")
        s_exit["price_chip_div"] = True
        step_trading_day(ledger, {
            "trade_date": "2026-12-18", "scanned_at": "2026-12-18 16:35",
            "benchmark": {"trade_date": "2026-12-18", "raw_open": 100.0, "raw_close": 100.0, "bias60_pct": 5.0, "above_ma20": True},
            "stocks": [s_exit],
        })
        sell_orders = [o for o in ledger["ai_account"]["pending_orders"] if o["action"] == "SELL"]
        self.assertEqual(len(sell_orders), 1)
        self.assertIn("小哥價籌背離", sell_orders[0]["reason"])

    def test_twse_mi_index_fallback_and_yahoo_query2_failover(self):
        payload = {
            "stat": "OK",
            "date": "20261228",
            "tables": [
                {"fields": ["指數", "收盤指數"], "data": [["加權指數", "23,000.00"]]},
                {
                    "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
                    "data": [
                        ["0050", "元大台灣50", "89,652,179", "104,210", "7,951,067,184", "89.00", "89.65", "87.35", "88.85"],
                        ["2330", "台積電", "18,463,792", "49,348", "39,098,177,830", "2,100.00", "2,135.00", "2,090.00", "2,120.00"],
                    ],
                },
            ],
        }
        d_str, rows = parse_twse_mi_index_payload(payload)
        self.assertEqual(d_str, "2026-12-28")
        bar_0050 = parse_official_bar("0050", "TWSE", {"twse_day": rows})
        self.assertIsNotNone(bar_0050)
        self.assertEqual(bar_0050["date"], "2026-12-28")
        self.assertEqual(bar_0050["raw_close"], 88.85)
        bar_2330 = parse_official_bar("2330", "TWSE", {"twse_day": rows})
        self.assertEqual(bar_2330["raw_open"], 2100.0)
        self.assertEqual(bar_2330["volume"], 18463792)

        yahoo_ok = {
            "chart": {
                "result": [{
                    "timestamp": [1798435801],
                    "indicators": {
                        "quote": [{"open": [89.0], "high": [89.65], "low": [87.35], "close": [88.85], "volume": [89368960]}],
                        "adjclose": [{"adjclose": [88.85]}],
                    },
                }]
            }
        }
        calls = []

        def fake_fetch(url, timeout=12, retries=1):
            calls.append(url)
            if "query1.finance.yahoo.com" in url:
                return False, "HTTP Error 429"
            return True, yahoo_ok

        with mock.patch("engine.market_scanner._fetch_json", side_effect=fake_fetch):
            chart = fetch_yahoo_chart("0050", "TWSE")
        self.assertIsNotNone(chart)
        self.assertEqual(len(calls), 2)
        self.assertIn("query1.finance.yahoo.com", calls[0])
        self.assertIn("query2.finance.yahoo.com", calls[1])
        self.assertEqual(chart["bars"][-1]["raw_close"], 88.85)


if __name__ == "__main__":
    unittest.main()
