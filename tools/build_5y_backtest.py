#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_5y_backtest.py - 針對 StockGuard-Cloud 同一份 56 檔名單跑 5 年真實回測並輸出精簡 docs/backtest_summary.json
說明：本工具僅於本機研究／定期更新 5 年歷史實證時執行（不納入每日 GitHub Actions CI，維持雲端零外部相依）。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

CLOUD_ROOT = Path(__file__).resolve().parent.parent
QUANT_ROOT = Path(os.environ.get("TW_QUANT_ROOT") or (CLOUD_ROOT.parent / "TW-Stock-AI-Quant"))
sys.path.insert(0, str(QUANT_ROOT))

from src.backtest_engine import (
    STRATEGIES,
    TradingCostConfig,
    run_benchmark_0050,
    run_core_satellite_backtest,
    run_portfolio_backtest,
)
from src.data_fetcher import TaiwanMarketDataStore
from src.indicators import compute_stock_indicators
from src.universe import StockInfo

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def downsample_curve(curve: list[dict], max_points: int = 260) -> list[dict]:
    """將約 1,200 日線淨值壓縮為 ~260 週點（保留首日、末日與局部高低峰），大幅瘦身雲端 JSON 載入速度。"""
    if len(curve) <= max_points:
        return [
            {"d": p["date"], "e": round(float(p["equity"])), "dd": round(float(p["drawdown_pct"]), 2)}
            for p in curve
        ]
    step = max(1, len(curve) // max_points)
    picked = []
    for i in range(0, len(curve), step):
        p = curve[i]
        picked.append({"d": p["date"], "e": round(float(p["equity"])), "dd": round(float(p["drawdown_pct"]), 2)})
    last = curve[-1]
    if picked[-1]["d"] != last["date"]:
        picked.append({"d": last["date"], "e": round(float(last["equity"])), "dd": round(float(last["drawdown_pct"]), 2)})
    return picked


def main() -> int:
    uni_raw = json.loads((CLOUD_ROOT / "config" / "universe_30.json").read_text(encoding="utf-8"))
    stocks: list[StockInfo] = []
    for s in uni_raw["stocks"]:
        suffix = ".TW" if s.get("market", "TWSE") == "TWSE" else ".TWO"
        stocks.append(StockInfo(s["code"], s["name"], f"{s['code']}{suffix}", s.get("sector", "")))

    store = TaiwanMarketDataStore(QUANT_ROOT / "data" / "tw_quant_cache.db")
    print(f"== 1/3 同步 StockGuard-Cloud 原始 {len(stocks)} 檔名單至本機 SQLite 快取 ==")
    sync_stats = store.sync_all(stocks, force=False, verbose=True)
    print(
        f"  同步統計：Yahoo {sync_stats['yahoo_updated']}｜"
        f"FinMind 法人 {sync_stats['inst_updated']}｜月營收 {sync_stats['rev_updated']}"
    )
    if sync_stats["errors"]:
        print(f"  [提示] 部分 ETF/個股略過 ({len(sync_stats['errors'])} 筆)：", sync_stats["errors"][:5])

    print("== 2/3 載入 56 檔 5 年還原 K 線、三大法人與月營收並計算指標 ==")
    stock_dfs = {}
    stock_meta = {}
    for s in stocks:
        df = store.load_merged_stock_df(s.code)
        if len(df) >= 200:
            stock_dfs[s.code] = compute_stock_indicators(df)
            stock_meta[s.code] = (s.name, s.sector)
    twii_df = store.load_benchmark_df("TWII")
    bench_0050_df = store.load_benchmark_df("0050")

    end_date = str(bench_0050_df["date"].max())
    ld = dt.date.fromisoformat(end_date)
    start_date = dt.date(ld.year - 5, ld.month, min(ld.day, 28)).strftime("%Y-%m-%d")
    oos_split_date = dt.date(ld.year - 2, ld.month, min(ld.day, 28)).strftime("%Y-%m-%d")
    cfg = TradingCostConfig(initial_capital=500_000.0)

    print(f"  有效標的：{len(stock_dfs)}/{len(stocks)} 檔｜區間 {start_date} ~ {end_date}｜盲測起點 {oos_split_date}｜起始本金 500,000 元")
    print("== 3/3 執行 5 策略 × 0050 嚴格無偷看未來回測 ==")

    bench_res = run_benchmark_0050(bench_0050_df, start_date, end_date, oos_split_date, cfg)
    order_ids = [
        ("fusion_rev_xiaoge", "pure"),
        ("core_satellite_50_50_e", "hybrid_e"),
        ("xiaoge_bollinger_chip", "pure"),
        ("revenue_pullback", "pure"),
        ("xiaoge_prodigal_rebound", "pure"),
    ]

    strategies_out = {}
    for sid, mode in order_ids:
        if mode == "hybrid_e":
            r = run_core_satellite_backtest(
                stock_dfs=stock_dfs,
                stock_meta=stock_meta,
                twii_df=twii_df,
                bench_0050_df=bench_0050_df,
                start_date=start_date,
                end_date=end_date,
                oos_split_date=oos_split_date,
                core_ratio=0.50,
                satellite_strategy_id="fusion_rev_xiaoge",
                cfg=cfg,
            )
            r["strategy_id"] = "core_satellite_50_50_e"
            r["name"] = "混合雙引擎｜核心 0050（50%）＋衛星營收×小哥融合（50%）"
            r["short_name"] = "0050+融合50/50"
            r["subtitle"] = "25 萬元長抱 0050 吃長期複利，另 25 萬元跑 v3.0 營收×小哥波段＋大盤破季線退現金避險"
        else:
            r = run_portfolio_backtest(
                strategy_id=sid,
                stock_dfs=stock_dfs,
                stock_meta=stock_meta,
                twii_df=twii_df,
                start_date=start_date,
                end_date=end_date,
                oos_split_date=oos_split_date,
                cfg=cfg,
            )

        strategies_out[r["strategy_id"]] = {
            "strategy_id": r["strategy_id"],
            "name": r["name"],
            "short_name": r["short_name"],
            "subtitle": r["subtitle"],
            "verdict_code": r["verdict_code"],
            "verdict_label": r["verdict_label"],
            "metrics_full": r["metrics_full"],
            "metrics_is": r["metrics_is"],
            "metrics_oos": r["metrics_oos"],
            "skipped_limit_up": r["skipped_limit_up"],
            "deferred_limit_down": r["deferred_limit_down"],
            "curve": downsample_curve(r["equity_curve"], 260),
            "monthly_returns": r["monthly_returns"],
            "recent_trades": r["trades"][:25],
        }
        mf, mi, mo = r["metrics_full"], r["metrics_is"], r["metrics_oos"]
        print(
            f"  {r['short_name']:18s} | 5年 {mf['total_return_pct']:+7.2f}% | 前3年 {mi['total_return_pct']:+7.2f}% | "
            f"近2年 {mo['total_return_pct']:+7.2f}% | 盲測勝率 {mo['win_rate_pct']:5.1f}% (PF {mo['profit_factor']:4.2f}, {mo['trade_count']:2d}筆) | "
            f"回撤 {mf['max_drawdown_pct']:6.2f}% | 夏普 {mf['sharpe']:.2f} | {r['verdict_label']}"
        )

    print(
        f"  {'基準 0050 買進持有':18s} | 5年 {bench_res['full']['total_return_pct']:+7.2f}% | "
        f"前3年 {bench_res['is']['total_return_pct']:+7.2f}% | 近2年 {bench_res['oos']['total_return_pct']:+7.2f}% | "
        f"回撤 {bench_res['full']['max_drawdown_pct']:6.2f}% | 夏普 {bench_res['full']['sharpe']:.2f}"
    )

    out_payload = {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "universe_name": f"StockGuard-Cloud 原始 {len(stocks)} 檔台股／ETF（實際納入 {len(stock_dfs)} 檔滿 200 日以上標的）",
        "universe_count": len(stock_dfs),
        "initial_capital": int(cfg.initial_capital),
        "start_date": start_date,
        "end_date": end_date,
        "oos_split_date": oos_split_date,
        "default_strategy_id": "fusion_rev_xiaoge",
        "benchmark_0050": {
            "full": bench_res["full"],
            "is": bench_res["is"],
            "oos": bench_res["oos"],
            "curve": downsample_curve(bench_res["equity_curve"], 260),
        },
        "strategies": strategies_out,
    }

    out_path = CLOUD_ROOT / "docs" / "backtest_summary.json"
    out_path.write_text(json.dumps(out_payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size_kb = out_path.stat().st_size / 1024.0
    print(f"\n[OK] 已輸出雲端 5 年回測實證檔：{out_path} ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
