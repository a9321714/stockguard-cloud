#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_paper_trader.py - StockGuard-Cloud 50萬＋每月5號+2萬模擬盤 TDD 防作弊回歸測試
使用 Python 標準庫 unittest，零外部相依，GitHub Actions 與本機皆可秒跑！
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.news_scanner import classify_headline, summarize_news_items
from engine.paper_trader import create_initial_ledger, step_trading_day


def _make_stock(
    code: str,
    name: str,
    *,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    status: str = "PASS",
    above_ma20: bool = True,
    bias60: float = 4.0,
    atr14: float = 2.0,
    news_veto: bool = False,
    news_score: int = 2,
):
    return {
        "code": code,
        "name": name,
        "market": "TWSE",
        "asset_class": "TW_GENERAL_STOCK",
        "sector": "電子",
        "raw_open": open_p,
        "raw_high": high_p,
        "raw_low": low_p,
        "raw_close": close_p,
        "change_pct": 1.0,
        "above_ma20": above_ma20,
        "bias60_pct": bias60,
        "atr14_raw": atr14,
        "high_20d_raw": high_p,
        "insti_5d_lots": 500,
        "latest_rev_yoy": 12.0,
        "overall_status": status,
        "red_count": 0 if status == "PASS" else 1,
        "unknown_count": 0,
        "flags": [],
        "news": {
            "mood": "NEGATIVE" if news_veto else ("POSITIVE" if news_score > 0 else "NEUTRAL"),
            "mood_label": "新聞偏空避雷" if news_veto else "新聞偏利多",
            "hard_veto": news_veto,
            "score": -2 if news_veto else news_score,
            "items": [{"date": "2026-12-16", "title": f"{name} 測試新聞", "source": "測試", "link": "#", "sentiment": "NEGATIVE" if news_veto else "POSITIVE", "label": "偏利空" if news_veto else "偏利多"}],
        },
    }


class TestPaperTrader(unittest.TestCase):
    def test_news_sentiment_and_hard_veto(self):
        c_pos = classify_headline("台積電營收創歷史新高、法人看好法說")
        self.assertEqual(c_pos["sentiment"], "POSITIVE")

        c_neg = classify_headline("某公司爆發地雷遭下修財測、外資大賣重挫")
        self.assertEqual(c_neg["sentiment"], "NEGATIVE")

        s_veto = summarize_news_items([
            {"sentiment": "NEGATIVE"},
            {"sentiment": "NEGATIVE"},
            {"sentiment": "POSITIVE"},
        ])
        self.assertTrue(s_veto["hard_veto"])

    def test_full_lifecycle_deposit_5th_gap_stop_and_0050_pk(self):
        # Day 1: 2026-12-16 -> initial 500,000, stock A passes, stock B blocked by negative news
        ledger = create_initial_ledger("2026-12-16")
        self.assertEqual(ledger["ai_account"]["cash"], 500_000.0)
        self.assertEqual(ledger["bench_0050"]["cash"], 500_000.0)

        scan_day1 = {
            "trade_date": "2026-12-16",
            "scanned_at": "2026-12-16 16:35",
            "benchmark": {"raw_open": 100.0, "raw_close": 100.0, "change_pct": 0.0},
            "stocks": [
                _make_stock("1216", "統一", open_p=80.0, high_p=81.0, low_p=79.0, close_p=80.0, news_veto=False, news_score=3),
                _make_stock("9991", "利空股", open_p=50.0, high_p=51.0, low_p=49.0, close_p=50.0, news_veto=True),
                _make_stock("2330", "跌破季線股", open_p=1000.0, high_p=1010.0, low_p=990.0, close_p=1000.0, status="RED_FLAG"),
            ],
        }
        r1 = step_trading_day(ledger, scan_day1)
        self.assertFalse(r1["skipped"])
        # Day 1 only plans next-day open buy (no look-ahead cheating for BOTH AI and 0050!)
        self.assertEqual(len(ledger["ai_account"]["positions"]), 0)
        self.assertEqual(ledger["bench_0050"]["shares"], 0)
        self.assertEqual(ledger["equity_curve"][0]["ai_return_pct"], 0.0)
        self.assertEqual(ledger["equity_curve"][0]["bench_return_pct"], 0.0)
        self.assertEqual(len(ledger["ai_account"]["pending_orders"]), 1)
        self.assertEqual(ledger["ai_account"]["pending_orders"][0]["code"], "1216")

        # Duplicate run on same trade_date MUST be skipped idempotently
        r1_dup = step_trading_day(ledger, scan_day1)
        self.assertTrue(r1_dup["skipped"])

        # Day 2: 2026-12-17 -> executes Day 1 pending BUY at real open 81.0, AND 0050 buys at real open 100.0
        scan_day2 = {
            "trade_date": "2026-12-17",
            "scanned_at": "2026-12-17 16:35",
            "benchmark": {"raw_open": 100.0, "raw_close": 102.0, "change_pct": 2.0},
            "stocks": [
                _make_stock("1216", "統一", open_p=81.0, high_p=83.0, low_p=80.5, close_p=82.5),
            ],
        }
        step_trading_day(ledger, scan_day2)
        self.assertEqual(len(ledger["ai_account"]["positions"]), 1)
        pos = ledger["ai_account"]["positions"][0]
        self.assertEqual(pos["entry_price"], 81.0)
        self.assertLessEqual(pos["total_cost"], 100_500.0)  # <= 20% single stock cap
        self.assertGreater(ledger["bench_0050"]["shares"], 4900)  # ~5000 shares of 0050

        # Day 3: 2027-01-06 (crossed Jan 5th!) -> MUST auto-deposit +20,000 to BOTH AI & 0050,
        # AND test honest gap-down stop-loss fill (opened below stop_price!)
        stop_p = pos["stop_price"]
        gap_open = round(stop_p - 3.0, 2)
        scan_day3 = {
            "trade_date": "2027-01-06",
            "scanned_at": "2027-01-06 16:35",
            "benchmark": {"raw_open": 102.0, "raw_close": 103.0, "change_pct": 0.98},
            "stocks": [
                _make_stock("1216", "統一", open_p=gap_open, high_p=gap_open + 1, low_p=gap_open - 1, close_p=gap_open, status="RED_FLAG"),
            ],
        }
        step_trading_day(ledger, scan_day3)
        self.assertEqual(ledger["ai_account"]["total_invested"], 520_000.0)
        self.assertEqual(ledger["bench_0050"]["total_invested"], 520_000.0)
        self.assertIn("2027-01", ledger["deposited_months"])
        # Position MUST be closed at gap_open (honest worst fill, not stop_p!)
        self.assertEqual(len(ledger["ai_account"]["positions"]), 0)
        last_trade = ledger["ai_account"]["trade_history"][-1]
        self.assertEqual(last_trade["action"], "SELL")
        self.assertEqual(last_trade["price"], gap_open)
        self.assertGreater(last_trade["tax"], 0)
        self.assertGreater(last_trade["fee"], 0)


        # Test v1.1 Protective Evolution Pack:
        # 1) Bear filter (0050 bias60 < 0 -> single alloc cap 10% = 50,000, max 3 positions)
        # 2) Sector cap (two stocks in same sector -> only pick 1!)
        # 3) Anti-gap-up open > +3.5% -> cancels buy order!
        # 4) Loss-streak >= 3 -> triggers CIRCUIT_BREAKER (1% risk)
    def test_v11_bear_filter_sector_cap_gap_up_guard_and_circuit_breaker(self):
        from engine.paper_trader import evaluate_risk_regime

        ledger = create_initial_ledger("2026-12-16")
        s1 = _make_stock("2330", "台積電", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, news_score=3)
        s2 = _make_stock("2454", "聯發科", open_p=100.0, high_p=101.0, low_p=99.0, close_p=100.0, news_score=2)
        s1["sector"] = "半導體業"
        s2["sector"] = "半導體業"
        scan1 = {
            "trade_date": "2026-12-16",
            "scanned_at": "2026-12-16 16:35",
            "benchmark": {"raw_open": 85.0, "raw_close": 85.0, "bias60_pct": -12.0, "change_pct": -1.0},
            "stocks": [s1, s2],
        }
        step_trading_day(ledger, scan1)
        # Bear defensive mode active AND sector cap blocks 2nd semiconductor stock!
        self.assertEqual(ledger["risk_regime"]["mode"], "BEAR_DEFENSIVE")
        self.assertEqual(len(ledger["ai_account"]["pending_orders"]), 1)
        self.assertLessEqual(ledger["ai_account"]["pending_orders"][0]["budget_twd"], 50_000.0)

        # Day 2: 2330 opens +5% gap up (105.0 vs ref 100.0) -> anti-gap-up guard MUST cancel buy!
        s1_gap = _make_stock("2330", "台積電", open_p=105.0, high_p=106.0, low_p=102.0, close_p=103.0)
        s1_gap["sector"] = "半導體業"
        scan2 = {
            "trade_date": "2026-12-17",
            "scanned_at": "2026-12-17 16:35",
            "benchmark": {"raw_open": 85.0, "raw_close": 85.0, "bias60_pct": -12.0, "change_pct": 0.0},
            "stocks": [s1_gap],
        }
        step_trading_day(ledger, scan2)
        self.assertEqual(len(ledger["ai_account"]["positions"]), 0)
        self.assertEqual(len(ledger["daily_reports"][0]["skipped_orders"]), 1)

        # Simulate 3 consecutive losses -> MUST trigger CIRCUIT_BREAKER
        ledger["ai_account"]["trade_history"] = [
            {"action": "SELL", "pnl": -5000.0},
            {"action": "SELL", "pnl": -4000.0},
            {"action": "SELL", "pnl": -3000.0},
        ]
        reg = evaluate_risk_regime(ledger, {"bias60_pct": 5.0})
        self.assertEqual(reg["mode"], "CIRCUIT_BREAKER")
        self.assertEqual(reg["single_risk_pct"], 0.01)


if __name__ == "__main__":
    unittest.main()
