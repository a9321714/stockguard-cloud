#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_daily.py - StockGuard-Cloud 雲端每日盤後自動執行總入口（純 Python 3 標準庫）
功能：
  1. 讀取 config/universe_30.json 與既有 state/ledger.json（首次執行自動建立 50 萬起始帳本）
  2. 掃描 30 檔台股＋0050 基準最新盤後價量、6 條紅旗與 Google News 中文新聞
  3. 推進交易日模擬盤（每月 5 號自動 +2 萬、T+1 開盤成交、盤中停損／移動停利、產出明日買賣指令）
  4. 寫回 state/ledger.json，並同步內嵌生成靜態傻瓜戰報網頁 docs/index.html（GitHub Pages 零後端秒開）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from engine.market_scanner import scan_universe
from engine.paper_trader import create_initial_ledger, step_trading_day


def render_static_site(ledger: dict) -> Path:
    tpl_path = ROOT / "web_src" / "template.html"
    out_path = ROOT / "docs" / "index.html"
    out_json = ROOT / "docs" / "ledger_latest.json"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_bytes(json.dumps(ledger, ensure_ascii=False, indent=2).encode("utf-8"))

    if tpl_path.is_file():
        tpl = tpl_path.read_text(encoding="utf-8")
        compact = json.dumps(ledger, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        html = tpl.replace("__LEDGER_JSON__", compact)
        out_path.write_bytes(html.encode("utf-8"))
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="StockGuard-Cloud 每日盤後 AI 50萬模擬盤引擎")
    parser.add_argument("--force", action="store_true", help="即使今日已結算仍重新執行")
    parser.add_argument("--render-only", action="store_true", help="僅以既有 ledger.json 重新渲染靜態網頁")
    args = parser.parse_args()

    ledger_path = ROOT / "state" / "ledger.json"
    universe_path = ROOT / "config" / "universe_30.json"

    if args.render_only:
        if not ledger_path.is_file():
            print("錯誤：找不到 state/ledger.json", file=sys.stderr)
            return 2
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        out = render_static_site(ledger)
        print(f"[OK] 已重新渲染網頁：{out}")
        return 0

    universe = json.loads(universe_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.is_file() else None
    held_codes = {p["code"] for p in (ledger["ai_account"]["positions"] if ledger else [])}

    print(f"[1/3] 掃描 {len(universe['stocks'])} 檔台股＋0050 最新盤後價量、財報紅旗與中文財經新聞...")
    scan_data = scan_universe(universe, held_codes=held_codes)
    trade_date = scan_data["trade_date"]
    print(f"      最新交易日：{trade_date}｜掃描完成於 {scan_data['scanned_at']}")

    if ledger is None:
        ledger = create_initial_ledger(trade_date)
        print(f"[2/3] 首次開張！建立 50 萬元模擬帳本（起始日 {trade_date}，同步對照無腦買 0050）...")
    else:
        print(f"[2/3] 載入既有模擬帳本（上次結算：{ledger.get('last_trade_date')}）...")

    res = step_trading_day(ledger, scan_data, force=args.force)
    if res["skipped"]:
        print(f"[SKIP] {res['reason']}")
        render_static_site(ledger)
        return 0

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_bytes(json.dumps(ledger, ensure_ascii=False, indent=2).encode("utf-8"))
    out = render_static_site(ledger)
    print(f"[3/3] 結算完成！{res['headline']}")
    print(f"      帳本：{ledger_path}｜戰報網頁：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
