#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_daily.py - StockGuard-Cloud v2.0 雲端每日盤後自動執行總入口（純 Python 3 標準庫）
核心升級（FIX-01 + FIX-02 + FIX-08）：
  1. 結算前原子備份 state/ledger_prev.json；徹底廢除危險的 --force，改為安全回滾重跑 --rerun-last-day。
  2. 跨日補帳迴圈（Catch-up Loop）：若中間漏跑 1~N 個交易日，自動依序補算歷史交易日開盤成交、除權息與停損。
  3. State／View 分層解耦：精簡核心帳本寫入 state/ledger.json、前端視圖寫入 docs/dashboard_data.json，
     docs/index.html 透過 fetch('./dashboard_data.json') 非同步載入（零每日 HTML Diff），另支援 --standalone 單檔離線版。
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from engine.market_scanner import atomic_write_json, scan_universe
from engine.paper_trader import (
    build_dashboard_data,
    create_initial_ledger,
    migrate_ledger,
    step_trading_day,
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "wb") as fh:
        fh.write(text.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def render_static_site(dashboard_data: dict[str, Any] | None, *, standalone: bool = False) -> Path:
    """輸出 docs/dashboard_data.json 與純靜態 docs/index.html（選配 --standalone 離線單檔）。"""
    tpl_path = ROOT / "web_src" / "template.html"
    out_html = ROOT / "docs" / "index.html"
    out_data = ROOT / "docs" / "dashboard_data.json"
    legacy_json = ROOT / "docs" / "ledger_latest.json"

    out_html.parent.mkdir(parents=True, exist_ok=True)
    if dashboard_data is not None:
        atomic_write_json(out_data, dashboard_data, compact=False)

    if legacy_json.is_file():
        legacy_json.unlink()

    if tpl_path.is_file():
        tpl = tpl_path.read_text(encoding="utf-8")
        # 正式 GitHub Pages 版不內嵌巨型 JSON，保持 docs/index.html 每日零無謂 Diff
        clean_html = tpl.replace("__STANDALONE_JSON__", "null").replace("__STANDALONE_BACKTEST_JSON__", "null")
        _atomic_write_text(out_html, clean_html)

        if standalone and dashboard_data is not None:
            compact = json.dumps(dashboard_data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
            bt_path = ROOT / "docs" / "backtest_summary.json"
            bt_compact = bt_path.read_text(encoding="utf-8").replace("</", "<\\/") if bt_path.is_file() else "null"
            standalone_html = (
                tpl.replace("__STANDALONE_JSON__", compact)
                .replace("__STANDALONE_BACKTEST_JSON__", bt_compact)
            )
            _atomic_write_text(ROOT / "docs" / "standalone.html", standalone_html)
    return out_html


def _build_catchup_scan_for_date(scan_data: dict[str, Any], target_date: str) -> dict[str, Any]:
    """從 recent_bars 組裝歷史遺漏交易日的真實 OHLCV 與除權息切片（供補帳 Phase A 使用）。"""
    recent_bars = scan_data.get("recent_bars") or {}

    def _slice_item(item: dict[str, Any], code: str) -> dict[str, Any]:
        bars = recent_bars.get(code) or []
        idx = next((i for i, b in enumerate(bars) if b.get("date") == target_date), None)
        base = {
            "code": item.get("code", code),
            "name": item.get("name", code),
            "market": item.get("market", "TWSE"),
            "asset_class": item.get("asset_class", "TW_GENERAL_STOCK"),
            "sector": item.get("sector", ""),
            "trade_date": "",
            "raw_open": None,
            "raw_high": None,
            "raw_low": None,
            "raw_close": None,
            "change_pct": None,
            "atr14_raw": item.get("atr14_raw"),
            "high_20d_raw": item.get("high_20d_raw"),
            "bias60_pct": item.get("bias60_pct"),
            "above_ma20": item.get("above_ma20"),
            "overall_status": item.get("overall_status", "UNKNOWN"),
            "flags": [],
            "news": {"news_status": "SKIPPED", "mood": "NEUTRAL", "mood_label": "跨日補帳", "hard_veto": False, "score": 0, "items": []},
            "corporate_actions": item.get("corporate_actions") or {},
        }
        if idx is not None:
            bar = bars[idx]
            prev = bars[idx - 1] if idx > 0 else None
            chg = None
            if prev and prev.get("raw_close", 0) > 0:
                chg = round((bar["raw_close"] - prev["raw_close"]) / prev["raw_close"] * 100.0, 2)
            base.update({
                "trade_date": target_date,
                "raw_open": bar["raw_open"],
                "raw_high": bar["raw_high"],
                "raw_low": bar["raw_low"],
                "raw_close": bar["raw_close"],
                "change_pct": chg,
            })
        return base

    bench_slice = _slice_item(scan_data["benchmark"], "0050")
    stocks_slice = [_slice_item(st, st["code"]) for st in (scan_data.get("stocks") or [])]
    return {
        "scanned_at": scan_data.get("scanned_at"),
        "trade_date": target_date,
        "benchmark": bench_slice,
        "stocks": stocks_slice,
        "data_health": scan_data.get("data_health") or {},
    }


def run_with_catchup(
    ledger: dict[str, Any],
    scan_data: dict[str, Any],
) -> dict[str, Any]:
    """若上次結算日至最新交易日之間漏跑 1~N 天，由舊至新逐日補帳再結算最新日。"""
    latest_date = scan_data.get("trade_date") or ""
    last_date = str(ledger.get("last_trade_date") or "")
    if last_date and latest_date <= last_date:
        return step_trading_day(ledger, scan_data)

    if last_date:
        bench_bars = (scan_data.get("recent_bars") or {}).get("0050") or []
        missed_dates = sorted(
            {b["date"] for b in bench_bars if last_date < str(b.get("date", "")) < latest_date}
        )
        for md in missed_dates:
            print(f"      [補帳] 偵測到遺漏交易日 {md}，自動依序補算開盤成交、除權息與停損...")
            hist_scan = _build_catchup_scan_for_date(scan_data, md)
            step_trading_day(ledger, hist_scan, is_catchup_day=True)

    return step_trading_day(ledger, scan_data, is_catchup_day=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="StockGuard-Cloud v2.0 每日盤後 AI 50萬模擬盤引擎")
    parser.add_argument("--render-only", action="store_true", help="僅重新渲染靜態網頁（零改動帳本）")
    parser.add_argument("--refresh-radar", action="store_true", help="零改動歷史帳本，僅以 v3.0 掃描器重刷 docs/dashboard_data.json 雷達欄位")
    parser.add_argument("--rerun-last-day", action="store_true", help="安全回滾至 ledger_prev.json 並重跑最後一個已結算交易日")
    parser.add_argument("--standalone", action="store_true", help="額外產出 docs/standalone.html 供本機雙擊離線開啟")
    parser.add_argument("--reset-clean", action="store_true", help="【管理專用】清除舊帳本並以今日基準重新開帳（50 萬零成交）")
    args = parser.parse_args()

    ledger_path = ROOT / "state" / "ledger.json"
    prev_path = ROOT / "state" / "ledger_prev.json"
    cache_path = ROOT / "state" / "fundamentals_cache.json"
    dashboard_path = ROOT / "docs" / "dashboard_data.json"
    universe_path = ROOT / "config" / "universe_30.json"

    if args.render_only:
        dash_data: dict[str, Any] | None = None
        if dashboard_path.is_file():
            dash_data = json.loads(dashboard_path.read_text(encoding="utf-8"))
        elif ledger_path.is_file():
            led = migrate_ledger(json.loads(ledger_path.read_text(encoding="utf-8")))
            dash_data = build_dashboard_data(led)
        else:
            print("錯誤：找不到 docs/dashboard_data.json 或 state/ledger.json", file=sys.stderr)
            return 2
        out = render_static_site(dash_data, standalone=args.standalone)
        print(f"[OK] 已純渲染靜態網頁（帳本未異動）：{out}")
        return 0

    if args.refresh_radar:
        if not ledger_path.is_file() or not dashboard_path.is_file():
            print("錯誤：--refresh-radar 需要既有 state/ledger.json 與 docs/dashboard_data.json", file=sys.stderr)
            return 2
        universe = json.loads(universe_path.read_text(encoding="utf-8"))
        led = migrate_ledger(json.loads(ledger_path.read_text(encoding="utf-8")))
        old_dash = json.loads(dashboard_path.read_text(encoding="utf-8"))
        held_codes = {p["code"] for p in (led["ai_account"].get("positions") or [])}
        print(f"[v3.0 雷達熱刷新] 零改動既有交易帳本，重掃 {len(universe['stocks'])} 檔補齊小哥四季／布林／斜率指標...")
        scan_data = scan_universe(universe, held_codes=held_codes, cache_path=cache_path)
        order_rank = {"PASS": 0, "RED_FLAG": 1, "UNKNOWN": 2, "EXEMPT": 3}
        radar = sorted(
            scan_data["stocks"],
            key=lambda s: (order_rank.get(s.get("overall_status", "UNKNOWN"), 9), -(s.get("news") or {}).get("score", 0), s["code"]),
        )
        new_dash = build_dashboard_data(
            led,
            radar=radar,
            positions_view=old_dash.get("latest_positions_view") or [],
            data_health=scan_data.get("data_health") or old_dash.get("data_health") or {},
        )
        out = render_static_site(new_dash, standalone=args.standalone)
        print(f"[OK] 已熱刷新 v3.0 雷達視圖（state/ledger.json 零異動）：{out}")
        return 0

    universe = json.loads(universe_path.read_text(encoding="utf-8"))
    ledger: dict[str, Any] | None = None
    rerun_target_date = ""

    if args.reset_clean:
        print("[RESET] 管理模式：即將以最新交易日重新建立乾淨 v2.0 開張帳本...")
        if prev_path.is_file():
            prev_path.unlink()
    elif args.rerun_last_day:
        if not ledger_path.is_file() or not prev_path.is_file():
            print("錯誤：找不到 state/ledger.json 或 state/ledger_prev.json，拒絕執行不安全重跑。", file=sys.stderr)
            return 2
        cur_ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        prev_bundle = json.loads(prev_path.read_text(encoding="utf-8"))
        rerun_target_date = str(cur_ledger.get("last_trade_date") or "")
        snap_target = str(prev_bundle.get("target_trade_date") or "")
        prev_ledger = prev_bundle.get("ledger")
        if not rerun_target_date or prev_ledger is None or (snap_target and snap_target != rerun_target_date):
            print(
                f"錯誤：快照目標日（{snap_target}）與現行最後結算日（{rerun_target_date}）不符，拒絕回滾。",
                file=sys.stderr,
            )
            return 2
        ledger = prev_ledger
        print(f"[RERUN] 已從 state/ledger_prev.json 安全還原 {rerun_target_date} 結算前乾淨狀態...")
    elif ledger_path.is_file():
        ledger = migrate_ledger(json.loads(ledger_path.read_text(encoding="utf-8")))

    held_codes = {p["code"] for p in (ledger["ai_account"]["positions"] if ledger else [])}
    print(f"[1/3] 掃描 {len(universe['stocks'])} 檔台股／ETF＋0050（TWSE/TPEx 官方雙源、除權息、快取財報與新聞）...")
    scan_data = scan_universe(universe, held_codes=held_codes, cache_path=cache_path)
    trade_date = scan_data["trade_date"]
    print(f"      最新交易日：{trade_date}｜掃描完成於 {scan_data['scanned_at']}")
    if not trade_date:
        dh = scan_data.get("data_health") or {}
        print(f"錯誤：無法取得有效台股最新交易日。data_health={json.dumps(dh, ensure_ascii=False)}", file=sys.stderr)
        return 1

    if args.rerun_last_day and trade_date != rerun_target_date:
        print(
            f"錯誤：目前行情最新交易日為 {trade_date}，與欲重跑的最後結算日 {rerun_target_date} 不符，已中止防誤改。",
            file=sys.stderr,
        )
        return 2

    if ledger is None:
        ledger = create_initial_ledger(trade_date)
        print(f"[2/3] 首次開張 v2.0！建立 50 萬元單位淨值帳本（起始日 {trade_date}，同步對照 0050）...")
    else:
        print(f"[2/3] 載入既有模擬帳本（上次結算：{ledger.get('last_trade_date') or '開張前'}）...")

    # Save pre-step clean snapshot atomically before mutating ledger on a new day
    pre_snapshot = copy.deepcopy(ledger)

    res = run_with_catchup(ledger, scan_data)
    if res["skipped"]:
        print(f"[SKIP] {res['reason']}")
        # Refresh static HTML template without touching ledger
        existing_dash = json.loads(dashboard_path.read_text(encoding="utf-8")) if dashboard_path.is_file() else build_dashboard_data(ledger)
        render_static_site(existing_dash, standalone=args.standalone)
        return 0

    if args.rerun_last_day:
        ledger.setdefault("rerun_audit", []).append({
            "trade_date": trade_date,
            "rerun_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
            "note": "依 ledger_prev.json 乾淨回滾重跑最後已結算日",
        })
        res["dashboard_data"]["rerun_audit"] = list(ledger["rerun_audit"])

    atomic_write_json(prev_path, {"target_trade_date": trade_date, "ledger": pre_snapshot}, compact=False)
    atomic_write_json(ledger_path, ledger, compact=False)
    out = render_static_site(res["dashboard_data"], standalone=args.standalone)
    print(f"[3/3] 結算完成！{res['headline']}")
    print(f"      核心帳本：{ledger_path}｜前端視圖：{dashboard_path}｜網頁：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
