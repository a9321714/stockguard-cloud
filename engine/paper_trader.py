#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
paper_trader.py - StockGuard-Cloud v2.0 50 萬起始＋每月 5 號入帳 2 萬 AI 紙上模擬帳本引擎（純 Python 3 標準庫）
核心升級（FIX-01 ~ FIX-09）：
  1. 單位淨值法（NAV / TWR）：徹底消除每月 +2 萬元定投稀釋造成的假回撤，與 0050 公平 PK。
  2. 雙軌滯後解鎖（Hysteresis）：連賠 3 筆滿 10 交易日或賺 1 筆解鎖；真回撤 -8% 回升至 -4% 以上或滿 20 日且 0050 站回月線先升回 15%/4 檔緩衝。
  3. 除權息與股票分割引擎：Phase A 前結算配息入帳（等額下調停損線、0050 自動股息再投入）與拆股比例還原。
  4. 台股微結構還原：零股（<1,000 股）啟用 0.2% 保守滑價（買 +0.2%／賣 -0.2%）、一字跌停鎖死順延次日開盤賣出、對稱跳空低開 < -3.5% 不接刀。
  5. 逐檔日期校驗與缺價防呆：保留未成交賣單、沿用前收盤估值（不退回成本價偽造暴跌）、嚴禁用收盤替代開盤。
  6. 帳本瘦身與 State/View 分層：核心帳本不存肥大雷達快照，並裁除 14 天前超長新聞連結；規則由 DEFAULT_RULES 單一真相源輸出。
"""

from __future__ import annotations

import copy
import datetime as dt
import math
from typing import Any

SCHEMA_VERSION = "3.0.0"
STRATEGY_NAME_V3 = "穩健順勢 × 小哥籌碼營收派 v3.0"

INITIAL_CAPITAL = 500_000.0
MONTHLY_DEPOSIT = 20_000.0
DEPOSIT_DAY = 5

FEE_RATE = 0.001425
MIN_FEE = 20.0
TAX_RATE_STOCK = 0.003
TAX_RATE_ETF = 0.001
ODD_LOT_SLIPPAGE_PCT = 0.002  # 0.2% conservative slippage for < 1,000 shares

MAX_POSITIONS = 5
RECOVERY_MAX_POSITIONS = 4
DEFENSIVE_MAX_POSITIONS = 3

MAX_SINGLE_ALLOC_PCT = 0.20
RECOVERY_SINGLE_ALLOC_PCT = 0.15
DEFENSIVE_SINGLE_ALLOC_PCT = 0.10

MAX_SINGLE_RISK_PCT = 0.02
RECOVERY_SINGLE_RISK_PCT = 0.015
CIRCUIT_BREAKER_RISK_PCT = 0.01

MAX_GAP_UP_OPEN_PCT = 3.5
MAX_GAP_DOWN_OPEN_PCT = -3.5
DRAWDOWN_BREAKER_PCT = -8.0
DRAWDOWN_RECOVERY_PCT = -4.0
LOSS_STREAK_BREAKER = 3
LOSS_STREAK_COOLDOWN_DAYS = 10
DRAWDOWN_COOLDOWN_DAYS = 20
COOLDOWN_DAYS = 7
SECTOR_CAP = 1
DIAGNOSIS_EARLY_TRADES = 10
DIAGNOSIS_MIN_TRADES = 20


def build_rules_snapshot(odd_lot_slippage_pct: float = ODD_LOT_SLIPPAGE_PCT) -> dict[str, Any]:
    """單一真相源（SSOT）規則字典：同時供後端判斷與前端規則頁動態渲染。"""
    return {
        "initial_capital": int(INITIAL_CAPITAL),
        "monthly_deposit": int(MONTHLY_DEPOSIT),
        "deposit_day": DEPOSIT_DAY,
        "max_positions": MAX_POSITIONS,
        "recovery_max_positions": RECOVERY_MAX_POSITIONS,
        "defensive_max_positions": DEFENSIVE_MAX_POSITIONS,
        "max_single_alloc_pct": int(round(MAX_SINGLE_ALLOC_PCT * 100)),
        "recovery_single_alloc_pct": int(round(RECOVERY_SINGLE_ALLOC_PCT * 100)),
        "defensive_single_alloc_pct": int(round(DEFENSIVE_SINGLE_ALLOC_PCT * 100)),
        "max_single_risk_pct": round(MAX_SINGLE_RISK_PCT * 100, 2),
        "recovery_single_risk_pct": round(RECOVERY_SINGLE_RISK_PCT * 100, 2),
        "breaker_single_risk_pct": round(CIRCUIT_BREAKER_RISK_PCT * 100, 2),
        "max_gap_up_open_pct": MAX_GAP_UP_OPEN_PCT,
        "max_gap_down_open_pct": MAX_GAP_DOWN_OPEN_PCT,
        "drawdown_breaker_pct": DRAWDOWN_BREAKER_PCT,
        "drawdown_recovery_pct": DRAWDOWN_RECOVERY_PCT,
        "loss_streak_breaker": LOSS_STREAK_BREAKER,
        "loss_streak_cooldown_days": LOSS_STREAK_COOLDOWN_DAYS,
        "drawdown_cooldown_days": DRAWDOWN_COOLDOWN_DAYS,
        "sector_cap": SECTOR_CAP,
        "fee_rate_pct": round(FEE_RATE * 100, 4),
        "min_fee_twd": int(MIN_FEE),
        "tax_rate_stock_pct": round(TAX_RATE_STOCK * 100, 2),
        "tax_rate_etf_pct": round(TAX_RATE_ETF * 100, 2),
        "odd_lot_slippage_pct": round(odd_lot_slippage_pct * 100, 2),
        "diagnosis_early_trades": DIAGNOSIS_EARLY_TRADES,
        "diagnosis_min_trades": DIAGNOSIS_MIN_TRADES,
    }


def calc_buy_fee(amount: float) -> int:
    if amount <= 0:
        return 0
    return int(max(MIN_FEE, math.floor(amount * FEE_RATE)))


def calc_sell_costs(amount: float, is_etf: bool = False) -> tuple[int, int]:
    if amount <= 0:
        return 0, 0
    fee = int(max(MIN_FEE, math.floor(amount * FEE_RATE)))
    tax_rate = TAX_RATE_ETF if is_etf else TAX_RATE_STOCK
    tax = int(math.floor(amount * tax_rate))
    return fee, tax


def _is_etf_asset(asset_class: str | None, code: str) -> bool:
    if asset_class:
        return asset_class == "TW_ETF"
    return str(code).startswith("00")


def _apply_odd_lot_slippage(raw_price: float, shares: int, side: str, slip_rate: float) -> tuple[float, bool]:
    """對 < 1,000 股零股委託套用保守滑價（買進上浮、賣出下浮）。"""
    if shares < 1000 and slip_rate > 0:
        mult = (1.0 + slip_rate) if side == "BUY" else (1.0 - slip_rate)
        return round(raw_price * mult, 2), True
    return round(raw_price, 2), False


def _calc_buy_shares_with_slippage(budget: float, raw_open: float, slip_rate: float) -> tuple[int, float, bool]:
    """計算實際可買股數與成交價（>=1,000 股整張 0 滑價；<1,000 股零股計入保守滑價）。"""
    if budget < raw_open + MIN_FEE or raw_open <= 0:
        return 0, raw_open, False
    whole_est = int((budget - MIN_FEE) // (raw_open * (1.0 + FEE_RATE)))
    if whole_est >= 1000:
        return whole_est, round(raw_open, 2), False
    exec_p = round(raw_open * (1.0 + slip_rate), 2) if slip_rate > 0 else round(raw_open, 2)
    if budget < exec_p + MIN_FEE:
        return 0, exec_p, slip_rate > 0
    odd_shares = int((budget - MIN_FEE) // (exec_p * (1.0 + FEE_RATE)))
    return odd_shares, exec_p, (slip_rate > 0 and odd_shares > 0)


def _is_fresh_quote(st: dict[str, Any] | None, trade_date: str) -> bool:
    """逐檔交易日對齊與缺值防呆：缺開高低收或日期滯後一律判定為無效報價。"""
    if not st:
        return False
    for k in ("raw_open", "raw_high", "raw_low", "raw_close"):
        v = st.get(k)
        if v is None or float(v) <= 0:
            return False
    st_date = str(st.get("trade_date") or "")
    if st_date and st_date != trade_date:
        return False
    return True


def _is_limit_down_locked(st: dict[str, Any]) -> bool:
    """台股一字跌停鎖死判定：全日最高 == 最低且跌幅 <= -9.5%。"""
    hi = st.get("raw_high")
    lo = st.get("raw_low")
    chg = st.get("change_pct")
    if hi is None or lo is None or chg is None:
        return False
    return abs(float(hi) - float(lo)) < 1e-6 and float(chg) <= -9.5


def create_initial_ledger(
    start_date: str,
    *,
    odd_lot_slippage_pct: float = ODD_LOT_SLIPPAGE_PCT,
) -> dict[str, Any]:
    """建立第 1 天全新 50 萬元模擬實戰帳本（單位淨值制 NAV=1.0，含 0050 同步對照組）。"""
    ym = start_date[:7] if len(start_date) >= 7 else ""
    day_num = int(start_date[8:10]) if len(start_date) >= 10 else 1
    deposited_months = [ym] if (ym and day_num >= DEPOSIT_DAY) else []

    return {
        "schema_version": SCHEMA_VERSION,
        "strategy_name": STRATEGY_NAME_V3,
        "started_at": start_date,
        "last_trade_date": "",
        "rules": build_rules_snapshot(odd_lot_slippage_pct=odd_lot_slippage_pct),
        "deposited_months": deposited_months,
        "ai_account": {
            "cash": INITIAL_CAPITAL,
            "total_invested": INITIAL_CAPITAL,
            "nav": 1.0,
            "units": INITIAL_CAPITAL,
            "realized_pnl": 0.0,
            "realized_dividends": 0.0,
            "positions": [],
            "pending_orders": [],
            "cooldowns": {},
            "trade_history": [],
        },
        "bench_0050": {
            "cash": INITIAL_CAPITAL,
            "total_invested": INITIAL_CAPITAL,
            "nav": 1.0,
            "units": INITIAL_CAPITAL,
            "realized_dividends": 0.0,
            "shares": 0,
            "avg_cost": 0.0,
            "pending_buy_all": True,
            "trade_history": [],
        },
        "deposits": [
            {
                "date": start_date,
                "type": "INITIAL",
                "amount": int(INITIAL_CAPITAL),
                "note": "模擬實戰開張起始本金（AI 與 0050 對照組同步）",
            }
        ],
        "dividends": [],
        "corporate_action_keys": [],
        "equity_curve": [],
        "daily_reports": [],
        "risk_regime": {},
        "latest_benchmark": {},
        "rerun_audit": [],
        "updated_at": "",
    }


def migrate_ledger(ledger: dict[str, Any]) -> dict[str, Any]:
    """確保舊版帳本無痛相容 v2.0 欄位契約。"""
    ledger.setdefault("schema_version", SCHEMA_VERSION)
    ledger["schema_version"] = SCHEMA_VERSION
    ledger["strategy_name"] = STRATEGY_NAME_V3
    slip = float((ledger.get("rules") or {}).get("odd_lot_slippage_pct", ODD_LOT_SLIPPAGE_PCT * 100)) / 100.0
    ledger["rules"] = build_rules_snapshot(odd_lot_slippage_pct=slip)
    ledger.setdefault("dividends", [])
    ledger.setdefault("corporate_action_keys", [])
    ledger.setdefault("rerun_audit", [])

    ai = ledger["ai_account"]
    ai.setdefault("nav", 1.0)
    ai.setdefault("units", float(ai.get("total_invested") or INITIAL_CAPITAL))
    ai.setdefault("realized_dividends", 0.0)
    for p in ai.get("positions") or []:
        p.setdefault("last_close", p.get("entry_price"))
        p.setdefault("asset_class", "TW_ETF" if str(p.get("code", "")).startswith("00") else "TW_GENERAL_STOCK")

    b = ledger["bench_0050"]
    b.setdefault("nav", 1.0)
    b.setdefault("units", float(b.get("total_invested") or INITIAL_CAPITAL))
    b.setdefault("realized_dividends", 0.0)

    # 移除舊版誤存進核心帳本的肥大視圖快照
    ledger.pop("latest_radar", None)
    ledger.pop("latest_positions_view", None)
    return ledger


def _get_slip_rate(ledger: dict[str, Any]) -> float:
    return float((ledger.get("rules") or {}).get("odd_lot_slippage_pct", ODD_LOT_SLIPPAGE_PCT * 100)) / 100.0


def _apply_monthly_deposits(ledger: dict[str, Any], trade_date: str) -> list[dict[str, Any]]:
    """檢查有無跨過每月 5 號，以單位淨值法（NAV）同步入帳 +20,000 元（零稀釋）。"""
    if len(trade_date) < 10:
        return []
    cur_d = dt.date.fromisoformat(trade_date)
    start_d = dt.date.fromisoformat(ledger["started_at"])
    deposited_set = set(ledger.get("deposited_months") or [])
    added: list[dict[str, Any]] = []

    y, m = start_d.year, start_d.month
    while (y, m) <= (cur_d.year, cur_d.month):
        ym = f"{y:04d}-{m:02d}"
        if ym not in deposited_set:
            due_date = dt.date(y, m, DEPOSIT_DAY)
            if cur_d >= due_date:
                ai = ledger["ai_account"]
                ai_nav_prev = float(ai.get("nav") or 1.0)
                if ai_nav_prev <= 0:
                    ai_nav_prev = 1.0
                ai["units"] = round(float(ai.get("units") or INITIAL_CAPITAL) + MONTHLY_DEPOSIT / ai_nav_prev, 6)
                ai["cash"] = round(ai["cash"] + MONTHLY_DEPOSIT, 2)
                ai["total_invested"] = round(ai["total_invested"] + MONTHLY_DEPOSIT, 2)

                b = ledger["bench_0050"]
                b_nav_prev = float(b.get("nav") or 1.0)
                if b_nav_prev <= 0:
                    b_nav_prev = 1.0
                b["units"] = round(float(b.get("units") or INITIAL_CAPITAL) + MONTHLY_DEPOSIT / b_nav_prev, 6)
                b["cash"] = round(b["cash"] + MONTHLY_DEPOSIT, 2)
                b["total_invested"] = round(b["total_invested"] + MONTHLY_DEPOSIT, 2)
                b["pending_buy_all"] = True

                rec = {
                    "date": trade_date,
                    "month": ym,
                    "type": "MONTHLY_5TH",
                    "amount": int(MONTHLY_DEPOSIT),
                    "ai_nav_at_deposit": round(ai_nav_prev, 4),
                    "note": f"{ym} 每月 5 號定期活水自動入帳（實際交易日 {trade_date}，依單位淨值 {ai_nav_prev:.4f} 增發單位）",
                }
                ledger["deposits"].append(rec)
                ledger["deposited_months"].append(ym)
                deposited_set.add(ym)
                added.append(rec)
        m += 1
        if m > 12:
            m = 1
            y += 1
    return added


def _apply_corporate_actions(
    ledger: dict[str, Any],
    stock_map: dict[str, dict[str, Any]],
    bench: dict[str, Any],
    trade_date: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Phase 0（在 Phase A 停損檢查之前執行）：結算除權息現金股利與股票分割，
    確保除息跳空絕不誤觸假停損、且 0050 總報酬（含自動股息再投入與拆股）100% 精準。
    """
    applied_keys = set(ledger.get("corporate_action_keys") or [])
    div_events: list[dict[str, Any]] = []
    bench_events: list[str] = []

    ai = ledger["ai_account"]
    for pos in ai["positions"]:
        code = pos["code"]
        st = stock_map.get(code) or {}
        ca = st.get("corporate_actions") or {}
        splits = ca.get("splits") or {}
        dividends = ca.get("dividends") or {}

        # 1. Split first (if both occur same day)
        split_ratio = splits.get(trade_date)
        split_key = f"AI:{code}:{trade_date}:SPLIT"
        if split_ratio and float(split_ratio) > 0 and split_key not in applied_keys:
            r = float(split_ratio)
            exact_shares = pos["shares"] * r
            new_shares = int(math.floor(exact_shares))
            frac = exact_shares - new_shares
            ref_p = float(st.get("raw_open") or st.get("raw_close") or (pos["entry_price"] / r))
            cash_in_lieu = round(frac * ref_p, 2) if frac > 1e-6 else 0.0
            if cash_in_lieu > 0:
                ai["cash"] = round(ai["cash"] + cash_in_lieu, 2)
                ai["realized_pnl"] = round(ai["realized_pnl"] + cash_in_lieu, 2)

            pos["shares"] = new_shares
            pos["entry_price"] = round(pos["entry_price"] / r, 4)
            pos["stop_price"] = round(max(0.5, pos["stop_price"] / r), 2)
            pos["initial_stop"] = round(max(0.5, pos["initial_stop"] / r), 2)
            pos["highest_close"] = round(pos["highest_close"] / r, 2)
            if pos.get("last_close"):
                pos["last_close"] = round(float(pos["last_close"]) / r, 2)

            rec = {
                "date": trade_date,
                "account": "AI",
                "code": code,
                "name": pos["name"],
                "type": "SPLIT",
                "ratio": r,
                "amount": cash_in_lieu,
                "note": f"{code} {pos['name']} 股票分割／除權（倍率 {r:.4g}x），持股調整為 {new_shares:,} 股",
            }
            ledger["dividends"].append(rec)
            div_events.append(rec)
            ledger["corporate_action_keys"].append(split_key)
            applied_keys.add(split_key)

        # 2. Cash dividend
        div_ps = dividends.get(trade_date)
        div_key = f"AI:{code}:{trade_date}:DIV"
        if div_ps and float(div_ps) > 0 and div_key not in applied_keys:
            d_amt = float(div_ps)
            cash_div = round(pos["shares"] * d_amt, 2)
            ai["cash"] = round(ai["cash"] + cash_div, 2)
            ai["realized_dividends"] = round(float(ai.get("realized_dividends") or 0.0) + cash_div, 2)
            ai["realized_pnl"] = round(ai["realized_pnl"] + cash_div, 2)
            pos["stop_price"] = round(max(0.5, pos["stop_price"] - d_amt), 2)
            pos["initial_stop"] = round(max(0.5, pos["initial_stop"] - d_amt), 2)
            pos["highest_close"] = round(max(0.5, pos["highest_close"] - d_amt), 2)
            if pos.get("last_close"):
                pos["last_close"] = round(max(0.5, float(pos["last_close"]) - d_amt), 2)

            rec = {
                "date": trade_date,
                "account": "AI",
                "code": code,
                "name": pos["name"],
                "type": "CASH_DIVIDEND",
                "per_share": d_amt,
                "shares": pos["shares"],
                "amount": cash_div,
                "note": f"{code} {pos['name']} 除息每股 {d_amt} 元，入帳現金 {cash_div:,.0f} 元並同步下調停損線防誤殺",
            }
            ledger["dividends"].append(rec)
            div_events.append(rec)
            ledger["corporate_action_keys"].append(div_key)
            applied_keys.add(div_key)

    # 3. Benchmark 0050 corporate actions
    b = ledger["bench_0050"]
    b_ca = (bench or {}).get("corporate_actions") or {}
    if b["shares"] > 0:
        b_split = (b_ca.get("splits") or {}).get(trade_date)
        b_split_key = f"BENCH:0050:{trade_date}:SPLIT"
        if b_split and float(b_split) > 0 and b_split_key not in applied_keys:
            r = float(b_split)
            exact_shares = b["shares"] * r
            new_shares = int(math.floor(exact_shares))
            frac = exact_shares - new_shares
            ref_p = float(bench.get("raw_open") or bench.get("raw_close") or (b["avg_cost"] / r))
            cash_in_lieu = round(frac * ref_p, 2) if frac > 1e-6 else 0.0
            b["shares"] = new_shares
            b["avg_cost"] = round(b["avg_cost"] / r, 4) if b["avg_cost"] else 0.0
            if cash_in_lieu > 0:
                b["cash"] = round(b["cash"] + cash_in_lieu, 2)
            rec = {
                "date": trade_date,
                "account": "BENCH_0050",
                "code": "0050",
                "name": "元大台灣50",
                "type": "SPLIT",
                "ratio": r,
                "amount": cash_in_lieu,
                "note": f"0050 對照組執行分割（倍率 {r:.4g}x），持股調整為 {new_shares:,} 股",
            }
            ledger["dividends"].append(rec)
            div_events.append(rec)
            bench_events.append(rec["note"])
            ledger["corporate_action_keys"].append(b_split_key)
            applied_keys.add(b_split_key)

        b_div = (b_ca.get("dividends") or {}).get(trade_date)
        b_div_key = f"BENCH:0050:{trade_date}:DIV"
        if b_div and float(b_div) > 0 and b_div_key not in applied_keys:
            d_amt = float(b_div)
            cash_div = round(b["shares"] * d_amt, 2)
            b["cash"] = round(b["cash"] + cash_div, 2)
            b["realized_dividends"] = round(float(b.get("realized_dividends") or 0.0) + cash_div, 2)
            b["pending_buy_all"] = True
            rec = {
                "date": trade_date,
                "account": "BENCH_0050",
                "code": "0050",
                "name": "元大台灣50",
                "type": "CASH_DIVIDEND",
                "per_share": d_amt,
                "shares": b["shares"],
                "amount": cash_div,
                "note": f"0050 對照組除息每股 {d_amt} 元，入帳 {cash_div:,.0f} 元（將自動再投入還原總報酬）",
            }
            ledger["dividends"].append(rec)
            div_events.append(rec)
            bench_events.append(rec["note"])
            ledger["corporate_action_keys"].append(b_div_key)
            applied_keys.add(b_div_key)

    return div_events, bench_events


def _execute_benchmark_orders(ledger: dict[str, Any], bench: dict[str, Any], trade_date: str) -> list[str]:
    """同步執行 0050 對照組開盤買進（與 AI 同一套滑價與開盤成交契約，嚴禁拿收盤替代開盤）。"""
    events: list[str] = []
    b = ledger["bench_0050"]
    raw_open = bench.get("raw_open")
    if not raw_open or float(raw_open) <= 0:
        return events
    b_date = str(bench.get("trade_date") or "")
    if b_date and b_date != trade_date:
        return events

    open_p = float(raw_open)
    slip_rate = _get_slip_rate(ledger)
    if b.get("pending_buy_all") and b["cash"] >= open_p + MIN_FEE:
        shares, exec_p, slipped = _calc_buy_shares_with_slippage(b["cash"], open_p, slip_rate)
        if shares > 0:
            gross = round(shares * exec_p, 2)
            fee = calc_buy_fee(gross)
            total_cost = round(gross + fee, 2)
            if total_cost <= b["cash"]:
                old_val = b["shares"] * b["avg_cost"]
                b["shares"] += shares
                b["avg_cost"] = round((old_val + total_cost) / b["shares"], 4)
                b["cash"] = round(b["cash"] - total_cost, 2)
                b["pending_buy_all"] = False
                b["trade_history"].append({
                    "date": trade_date,
                    "action": "BUY",
                    "code": "0050",
                    "shares": shares,
                    "raw_exec_price": open_p,
                    "price": exec_p,
                    "slippage_applied": slipped,
                    "fee": fee,
                    "total_cost": total_cost,
                })
                lot_lbl = f"【零股】{shares:,} 股" if shares < 1000 else f"{shares:,} 股"
                slip_note = f"（含零股 0.2% 滑價，原開盤 {open_p} 元）" if slipped else ""
                events.append(
                    f"0050 對照組於 {trade_date} 買進 {lot_lbl}，成交價 {exec_p} 元{slip_note}，花費 {total_cost:,.0f} 元"
                )
    return events


def evaluate_risk_regime(ledger: dict[str, Any], bench: dict[str, Any]) -> dict[str, Any]:
    """
    保命進化包 v2.0（單位淨值 TWR 回撤＋雙軌滯後解鎖 Hysteresis）：
      - 全面以 equity_curve 的 ai_nav 算回撤，徹底免疫每月 +2 萬元定投稀釋。
      - 連賠 3 筆鎖定 10 個交易日或出現 1 筆正報酬完結單自動解除。
      - 真實 TWR 回撤 <= -8% 啟動熔斷；回升至 > -4% 或冷靜滿 20 交易日且 0050 站上月線時，先升回中階緩衝（15%/4 檔/1.5% 風險）。
      - 統計診斷正式門檻拉高至 20 筆（10～19 筆標註早期趨勢參考）。
    """
    ai = ledger["ai_account"]
    sells = [t for t in (ai.get("trade_history") or []) if t.get("action") == "SELL" and t.get("pnl") is not None]
    wins = [t for t in sells if float(t["pnl"]) > 0]
    losses = [t for t in sells if float(t["pnl"]) <= 0]

    consec_losses = 0
    last_loss_date = ""
    for t in reversed(sells):
        if float(t["pnl"]) <= 0:
            if consec_losses == 0:
                last_loss_date = str(t.get("date") or "")
            consec_losses += 1
        else:
            break

    curve = ledger.get("equity_curve") or []
    trading_days_since_loss = 0
    if last_loss_date:
        trading_days_since_loss = sum(1 for p in curve if str(p.get("date") or "") > last_loss_date)

    # Pure chronological NAV drawdown & dual hysteresis state machine
    peak_nav = 1.0
    max_dd_pct = 0.0
    cur_dd_pct = 0.0
    dd_state = "NORMAL"  # NORMAL | DD_BREAKER | DD_RECOVERY
    dd_breaker_days = 0

    for idx, p in enumerate(curve):
        nav = p.get("ai_nav")
        if nav is None:
            nav = 1.0 + float(p.get("ai_return_pct") or 0.0) / 100.0
        nav = float(nav)
        if nav > peak_nav:
            peak_nav = nav
        dd = (nav - peak_nav) / peak_nav * 100.0 if peak_nav > 0 else 0.0
        if dd < max_dd_pct:
            max_dd_pct = dd
        cur_dd_pct = dd

        above_ma20_day = p.get("bench_above_ma20")
        if idx == len(curve) - 1 and above_ma20_day is None:
            above_ma20_day = bench.get("above_ma20")

        if dd_state == "NORMAL":
            if dd <= DRAWDOWN_BREAKER_PCT:
                dd_state = "DD_BREAKER"
                dd_breaker_days = 0
        elif dd_state == "DD_BREAKER":
            dd_breaker_days += 1
            if dd >= -0.01:
                dd_state = "NORMAL"
                dd_breaker_days = 0
            elif dd > DRAWDOWN_RECOVERY_PCT or (dd_breaker_days >= DRAWDOWN_COOLDOWN_DAYS and above_ma20_day is True):
                dd_state = "DD_RECOVERY"
        elif dd_state == "DD_RECOVERY":
            if dd <= DRAWDOWN_BREAKER_PCT:
                dd_state = "DD_BREAKER"
                dd_breaker_days = 0
            elif dd >= -0.5:
                dd_state = "NORMAL"
                dd_breaker_days = 0

    loss_streak_active = (consec_losses >= LOSS_STREAK_BREAKER) and (trading_days_since_loss < LOSS_STREAK_COOLDOWN_DAYS)
    dd_breaker_active = dd_state == "DD_BREAKER"
    recovery_active = dd_state == "DD_RECOVERY"

    bench_bias60 = bench.get("bias60_pct")
    market_bear = bool(bench_bias60 is not None and float(bench_bias60) < 0)
    breaker_on = loss_streak_active or dd_breaker_active

    if breaker_on:
        mode = "CIRCUIT_BREAKER"
        why_list = []
        if loss_streak_active:
            rem = max(1, LOSS_STREAK_COOLDOWN_DAYS - trading_days_since_loss)
            why_list.append(f"連賠 {consec_losses} 筆（冷靜剩 {rem} 交易日或贏 1 筆解鎖）")
        if dd_breaker_active:
            why_list.append(f"淨值回撤 {cur_dd_pct:.1f}%（回升過 -4% 或滿 20 日且大盤站月線升級緩衝）")
        label = f"熔斷防守保護（{'；'.join(why_list)}）：單筆風險 1%、單檔限 10%、最多 3 檔"
        max_pos = DEFENSIVE_MAX_POSITIONS
        alloc_pct = DEFENSIVE_SINGLE_ALLOC_PCT
        risk_pct = CIRCUIT_BREAKER_RISK_PCT
    elif market_bear:
        mode = "BEAR_DEFENSIVE"
        risk_pct = RECOVERY_SINGLE_RISK_PCT if recovery_active else MAX_SINGLE_RISK_PCT
        label = (
            f"大盤 0050 在季線下（{float(bench_bias60):+.1f}%）：自動減速保護，"
            f"單檔上限 10%、最多 3 檔（風險 {risk_pct*100:.1f}%）"
        )
        max_pos = DEFENSIVE_MAX_POSITIONS
        alloc_pct = DEFENSIVE_SINGLE_ALLOC_PCT
    elif recovery_active:
        mode = "RECOVERY_BUFFER"
        label = f"回撤修復中階緩衝（淨值回撤 {cur_dd_pct:.1f}%）：單檔 15%、最多 4 檔、單筆風險 1.5%"
        max_pos = RECOVERY_MAX_POSITIONS
        alloc_pct = RECOVERY_SINGLE_ALLOC_PCT
        risk_pct = RECOVERY_SINGLE_RISK_PCT
    else:
        mode = "NORMAL"
        label = "正常順勢模式：單檔上限 20%、單筆風險 ≤ 2%、最多 5 檔（同產業限 1 檔）"
        max_pos = MAX_POSITIONS
        alloc_pct = MAX_SINGLE_ALLOC_PCT
        risk_pct = MAX_SINGLE_RISK_PCT

    closed_cnt = len(sells)
    win_rate = round(len(wins) / closed_cnt * 100.0, 1) if closed_cnt > 0 else None
    avg_win = round(sum(float(t["pnl"]) for t in wins) / len(wins)) if wins else 0
    avg_loss = round(abs(sum(float(t["pnl"]) for t in losses) / len(losses))) if losses else 0
    payoff_ratio = round(avg_win / avg_loss, 2) if (avg_win > 0 and avg_loss > 0) else None

    if closed_cnt < DIAGNOSIS_EARLY_TRADES:
        diagnosis = f"樣本累積中（已完結 {closed_cnt}/{DIAGNOSIS_MIN_TRADES} 筆），滿 {DIAGNOSIS_MIN_TRADES} 筆前堅守原規則不提前亂調參數。"
    else:
        early_prefix = (
            f"【早期趨勢參考，已完結 {closed_cnt}/{DIAGNOSIS_MIN_TRADES} 筆尚不具統計顯著性】"
            if closed_cnt < DIAGNOSIS_MIN_TRADES
            else ""
        )
        if payoff_ratio is not None and payoff_ratio < 1.2:
            diagnosis = early_prefix + "警訊：平均賺賠比偏低（< 1.2），疑似出場過早賺小賠大，建議檢視移動停利空間。"
        elif win_rate is not None and win_rate < 35.0:
            diagnosis = early_prefix + "警訊：勝率低於 35%，建議檢視是否停損過窄遭洗盤或進場篩選過寬。"
        else:
            diagnosis = early_prefix + "目前勝率與賺賠比結構健康，持續維持原紀律運作。"

    return {
        "mode": mode,
        "label": label,
        "market_bear": market_bear,
        "breaker_on": breaker_on,
        "recovery_buffer_on": recovery_active,
        "dd_state": dd_state,
        "loss_streak_locked": loss_streak_active,
        "trading_days_since_loss": trading_days_since_loss,
        "dd_breaker_days": dd_breaker_days,
        "max_positions": max_pos,
        "single_alloc_pct": alloc_pct,
        "single_risk_pct": risk_pct,
        "consecutive_losses": consec_losses,
        "current_drawdown_pct": round(cur_dd_pct, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "closed_trades": closed_cnt,
        "win_rate_pct": win_rate,
        "avg_win_twd": avg_win,
        "avg_loss_twd": avg_loss,
        "payoff_ratio": payoff_ratio,
        "diagnosis": diagnosis,
    }


def _execute_ai_pending_and_stops(
    ledger: dict[str, Any],
    stock_map: dict[str, dict[str, Any]],
    trade_date: str,
    max_positions: int = MAX_POSITIONS,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """
    Phase A：執行昨日預掛單（先賣後買）與盤中停損／移動停利。
    嚴守：逐檔日期對齊、缺價／一字跌停保留賣單不蒸發、零股 0.2% 滑價、對稱 ±3.5% 跳空防線。
    """
    ai = ledger["ai_account"]
    slip_rate = _get_slip_rate(ledger)
    executed: list[dict[str, Any]] = []
    skipped_notes: list[str] = []
    retained_sells: list[dict[str, Any]] = []
    pending = list(ai.get("pending_orders") or [])
    ai["pending_orders"] = []

    sell_orders = [o for o in pending if o["action"] == "SELL"]
    buy_orders = [o for o in pending if o["action"] == "BUY"]

    # 1. Pending SELL orders
    for order in sell_orders:
        code = order["code"]
        pos = next((p for p in ai["positions"] if p["code"] == code), None)
        if not pos:
            continue
        st = stock_map.get(code)
        if not _is_fresh_quote(st, trade_date):
            retained_sells.append(order)
            skipped_notes.append(f"延後賣出 {code} {pos['name']}：當日行情缺值或停牌，保留賣單至次一有效交易日")
            continue
        if _is_limit_down_locked(st):
            retained_sells.append(order)
            skipped_notes.append(f"延後賣出 {code} {pos['name']}：今日一字跌停鎖死（{st['raw_close']} 元）無法成交，順延至次一未鎖死開盤日出場")
            continue

        raw_open = float(st["raw_open"])
        shares = int(pos["shares"])
        exec_p, slipped = _apply_odd_lot_slippage(raw_open, shares, "SELL", slip_rate)
        gross = round(shares * exec_p, 2)
        is_etf = _is_etf_asset(pos.get("asset_class") or st.get("asset_class"), code)
        fee, tax = calc_sell_costs(gross, is_etf=is_etf)
        net_in = round(gross - fee - tax, 2)
        pnl = round(net_in - pos["total_cost"], 2)
        pnl_pct = round(pnl / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0

        ai["cash"] = round(ai["cash"] + net_in, 2)
        ai["realized_pnl"] = round(ai["realized_pnl"] + pnl, 2)
        ai["positions"] = [p for p in ai["positions"] if p["code"] != code]
        ai["cooldowns"][code] = trade_date

        slip_txt = f"（含零股 -0.2% 滑價，原開盤 {raw_open} 元）" if slipped else ""
        rec = {
            "date": trade_date,
            "action": "SELL",
            "code": code,
            "name": pos["name"],
            "asset_class": pos.get("asset_class", "TW_GENERAL_STOCK"),
            "shares": shares,
            "raw_exec_price": raw_open,
            "price": exec_p,
            "slippage_applied": slipped,
            "gross": gross,
            "fee": fee,
            "tax": tax,
            "net_amount": net_in,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "reason": (order.get("reason") or "依盤後賣出指令於開盤出場") + slip_txt,
        }
        ai["trade_history"].append(rec)
        executed.append(rec)

    # 2. Intraday stop-loss / trailing-stop checks
    retained_sell_codes = {o["code"] for o in retained_sells}
    remaining: list[dict[str, Any]] = []
    for pos in ai["positions"]:
        code = pos["code"]
        st = stock_map.get(code)
        if not _is_fresh_quote(st, trade_date):
            pos["quote_stale"] = True
            remaining.append(pos)
            continue

        pos["quote_stale"] = False
        pos["last_close"] = float(st["raw_close"])

        if code in retained_sell_codes:
            remaining.append(pos)
            continue

        stop_p = float(pos["stop_price"])
        if float(st["raw_low"]) <= stop_p:
            if _is_limit_down_locked(st):
                retained_sells.append({
                    "created_date": trade_date,
                    "action": "SELL",
                    "code": code,
                    "name": pos["name"],
                    "est_price": float(st["raw_close"]),
                    "est_shares": pos["shares"],
                    "est_amount": round(float(st["raw_close"]) * pos["shares"]),
                    "stop_price": stop_p,
                    "reason": f"觸及停損線 {stop_p} 元但當日一字跌停鎖死，排入次一未鎖死開盤日強制出場",
                    "news_summary": (st.get("news") or {}).get("mood_label", ""),
                    "news_items": [],
                })
                retained_sell_codes.add(code)
                skipped_notes.append(f"停損順延 {code} {pos['name']}：跌破停損線 {stop_p} 元但一字跌停鎖死，排入次日開盤強制賣出")
                remaining.append(pos)
                continue

            raw_fill = round(min(float(st["raw_open"]), stop_p), 2)
            shares = int(pos["shares"])
            exec_p, slipped = _apply_odd_lot_slippage(raw_fill, shares, "SELL", slip_rate)
            gross = round(shares * exec_p, 2)
            is_etf = _is_etf_asset(pos.get("asset_class") or st.get("asset_class"), code)
            fee, tax = calc_sell_costs(gross, is_etf=is_etf)
            net_in = round(gross - fee - tax, 2)
            pnl = round(net_in - pos["total_cost"], 2)
            pnl_pct = round(pnl / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0

            ai["cash"] = round(ai["cash"] + net_in, 2)
            ai["realized_pnl"] = round(ai["realized_pnl"] + pnl, 2)
            ai["cooldowns"][code] = trade_date

            tag = "移動停利鎖盈出場" if pnl > 0 else "觸及停損防守出場"
            gap_note = "（開盤跳空穿價，誠實依開盤價成交）" if float(st["raw_open"]) < stop_p else ""
            slip_txt = f"（含零股 -0.2% 滑價，原價 {raw_fill} 元）" if slipped else ""
            rec = {
                "date": trade_date,
                "action": "SELL",
                "code": code,
                "name": pos["name"],
                "asset_class": pos.get("asset_class", "TW_GENERAL_STOCK"),
                "shares": shares,
                "raw_exec_price": raw_fill,
                "price": exec_p,
                "slippage_applied": slipped,
                "gross": gross,
                "fee": fee,
                "tax": tax,
                "net_amount": net_in,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "reason": f"{tag}（停損線 {stop_p} 元，今日低點 {st['raw_low']} 元）{gap_note}{slip_txt}",
            }
            ai["trade_history"].append(rec)
            executed.append(rec)
        else:
            close_p = float(st["raw_close"])
            pos["highest_close"] = max(float(pos.get("highest_close") or pos["entry_price"]), close_p)
            unreal_pct = (close_p - pos["entry_price"]) / pos["entry_price"] * 100.0 if pos["entry_price"] > 0 else 0.0
            if unreal_pct >= 8.0:
                atr = float(st.get("atr14_raw") or (close_p * 0.03))
                high20 = float(st.get("high_20d_raw") or pos["highest_close"])
                breakeven = round(pos["entry_price"] * 1.006, 2)
                trail = round(max(breakeven, high20 - 1.5 * atr), 2)
                if trail > pos["stop_price"] and trail < close_p:
                    pos["stop_price"] = trail
                    pos["trailing_active"] = True
            remaining.append(pos)
    ai["positions"] = remaining

    # 3. Pending BUY orders (symmetric ±3.5% gap guard + odd-lot slippage + fresh quote required)
    held_codes = {p["code"] for p in ai["positions"]}
    for order in buy_orders:
        code = order["code"]
        if code in held_codes or len(ai["positions"]) >= max_positions:
            skipped_notes.append(f"取消買進 {code} {order.get('name', '')}：已達目前風控檔數上限（{max_positions} 檔）或已持有")
            continue
        st = stock_map.get(code)
        if not _is_fresh_quote(st, trade_date):
            skipped_notes.append(f"取消買進 {code} {order.get('name', '')}：當日開盤行情缺值或日期未對齊，嚴禁以收盤價代填")
            continue

        raw_open = float(st["raw_open"])
        ref_p = float(order.get("est_price") or raw_open)
        if ref_p > 0:
            gap_pct = (raw_open - ref_p) / ref_p * 100.0
            if gap_pct > MAX_GAP_UP_OPEN_PCT:
                skipped_notes.append(
                    f"放棄追高取消買進 {code} {st['name']}：開盤 {raw_open} 元跳空大漲 +{gap_pct:.1f}%（超過 +{MAX_GAP_UP_OPEN_PCT}% 誘多防線）"
                )
                continue
            if gap_pct < MAX_GAP_DOWN_OPEN_PCT:
                skipped_notes.append(
                    f"放棄接刀取消買進 {code} {st['name']}：開盤 {raw_open} 元跳空重挫 {gap_pct:.1f}%（低於 {MAX_GAP_DOWN_OPEN_PCT}% 隔夜爆雷防線）"
                )
                continue

        target_budget = min(float(order["budget_twd"]), ai["cash"])
        shares, exec_p, slipped = _calc_buy_shares_with_slippage(target_budget, raw_open, slip_rate)
        if shares <= 0:
            skipped_notes.append(f"取消買進 {code} {st['name']}：可用現金不足（剩餘 {ai['cash']:,.0f} 元）")
            continue

        gross = round(shares * exec_p, 2)
        fee = calc_buy_fee(gross)
        total_cost = round(gross + fee, 2)
        if total_cost > ai["cash"]:
            skipped_notes.append(f"取消買進 {code} {st['name']}：扣手續費與滑價後超出可用現金")
            continue

        atr = float(st.get("atr14_raw") or (exec_p * 0.03))
        stop_dist = max(1.5 * atr, exec_p * 0.06)
        stop_p = round(max(0.5, exec_p - stop_dist), 2)

        ai["cash"] = round(ai["cash"] - total_cost, 2)
        asset_cls = st.get("asset_class") or order.get("asset_class") or "TW_GENERAL_STOCK"
        pos = {
            "code": code,
            "name": st["name"],
            "sector": st.get("sector", ""),
            "asset_class": asset_cls,
            "entry_date": trade_date,
            "entry_price": exec_p,
            "shares": shares,
            "total_cost": total_cost,
            "stop_price": stop_p,
            "initial_stop": stop_p,
            "highest_close": float(st["raw_close"]),
            "last_close": float(st["raw_close"]),
            "quote_stale": False,
            "trailing_active": False,
            "buy_reason": order.get("reason") or "",
            "news_summary": order.get("news_summary") or "",
        }
        ai["positions"].append(pos)
        held_codes.add(code)

        slip_txt = f"（含零股 +0.2% 滑價，原開盤 {raw_open} 元）" if slipped else ""
        rec = {
            "date": trade_date,
            "action": "BUY",
            "code": code,
            "name": st["name"],
            "asset_class": asset_cls,
            "shares": shares,
            "raw_exec_price": raw_open,
            "price": exec_p,
            "slippage_applied": slipped,
            "gross": gross,
            "fee": fee,
            "tax": 0,
            "net_amount": total_cost,
            "pnl": None,
            "pnl_pct": None,
            "stop_price": stop_p,
            "reason": (order.get("reason") or "依昨日盤後預核指令於開盤買進") + slip_txt,
        }
        ai["trade_history"].append(rec)
        executed.append(rec)

    return executed, skipped_notes, retained_sells


def _compute_ai_equity(
    ai: dict[str, Any],
    stock_map: dict[str, dict[str, Any]],
    trade_date: str,
) -> tuple[float, list[dict[str, Any]]]:
    mv_total = 0.0
    enriched: list[dict[str, Any]] = []
    for pos in ai["positions"]:
        st = stock_map.get(pos["code"])
        fresh = _is_fresh_quote(st, trade_date)
        if fresh and st is not None:
            cur_p = float(st["raw_close"])
            pos["last_close"] = cur_p
            pos["quote_stale"] = False
        else:
            cur_p = float(pos.get("last_close") or pos["entry_price"])
            pos["quote_stale"] = True

        mv = round(cur_p * pos["shares"], 2)
        is_etf = _is_etf_asset(pos.get("asset_class") or (st or {}).get("asset_class"), pos["code"])
        est_fee, est_tax = calc_sell_costs(mv, is_etf=is_etf)
        unreal = round((mv - est_fee - est_tax) - pos["total_cost"], 2)
        unreal_pct = round(unreal / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0
        mv_total += mv
        enriched.append({
            **pos,
            "current_price": cur_p,
            "market_value": mv,
            "unrealized_pnl": unreal,
            "unrealized_pct": unreal_pct,
            "news_mood_label": ((st or {}).get("news") or {}).get("mood_label", ""),
        })
    return round(ai["cash"] + mv_total, 2), enriched


def _is_in_cooldown(cooldowns: dict[str, str], code: str, trade_date: str) -> bool:
    last = cooldowns.get(code)
    if not last:
        return False
    try:
        diff = (dt.date.fromisoformat(trade_date) - dt.date.fromisoformat(last)).days
        return diff < COOLDOWN_DAYS
    except Exception:
        return False


def _plan_next_day_orders(
    ledger: dict[str, Any],
    stocks: list[dict[str, Any]],
    stock_map: dict[str, dict[str, Any]],
    ai_equity: float,
    trade_date: str,
    regime: dict[str, Any],
    retained_sells: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Phase B：盤後依據 6 條紅旗（ETF 3 條）＋新聞避雷（分級 Fail-Closed）產生明日委託單。
    回傳 (planned_orders, news_degraded_skip_count)。
    """
    ai = ledger["ai_account"]
    slip_rate = _get_slip_rate(ledger)
    planned: list[dict[str, Any]] = list(retained_sells or [])
    selling_codes: set[str] = {o["code"] for o in planned if o["action"] == "SELL"}

    # 1. Check held positions for exit signals (only on fresh quotes; FETCH_FAILED news does NOT false-sell!)
    for pos in ai["positions"]:
        if pos["code"] in selling_codes:
            continue
        st = stock_map.get(pos["code"])
        if not st or not _is_fresh_quote(st, trade_date):
            continue
        reasons: list[str] = []
        if st.get("above_ma20") is False:
            reasons.append("收盤跌破 20MA 月線轉弱")
        if st.get("bias60_pct") is not None and float(st["bias60_pct"]) < 0:
            reasons.append("跌破 60MA 季線趨勢破壞")
        bad_fund = [
            f["name"] for f in (st.get("flags") or [])
            if f["id"] in {"RF_CORE_PROFIT", "RF_OCF_3Q"} and f["status"] == "RED_FLAG"
        ]
        if bad_fund:
            reasons.append(f"新增財報紅旗（{'、'.join(bad_fund)}）")
        news = st.get("news") or {}
        if news.get("news_status") != "FETCH_FAILED" and news.get("hard_veto"):
            reasons.append(f"新聞轉空避雷（{news.get('mood_label', '')}）")
        # v3.0 小哥價籌背離保命出場：獲利 >= +3% 且高檔法人近 5 日大幅倒貨
        cur_close = float(st["raw_close"])
        if st.get("price_chip_div") is True and pos["entry_price"] > 0 and cur_close >= pos["entry_price"] * 1.03:
            reasons.append("小哥價籌背離鎖盈出場（高檔三大法人近 5 日明顯倒貨）")

        if reasons:
            selling_codes.add(pos["code"])
            planned.append({
                "created_date": trade_date,
                "action": "SELL",
                "code": pos["code"],
                "name": pos["name"],
                "asset_class": pos.get("asset_class", "TW_GENERAL_STOCK"),
                "est_price": float(st["raw_close"]),
                "est_shares": pos["shares"],
                "est_amount": round(float(st["raw_close"]) * pos["shares"]),
                "stop_price": pos["stop_price"],
                "reason": "；".join(reasons),
                "news_summary": news.get("mood_label", ""),
                "news_items": (news.get("items") or [])[:3],
            })

    # 2. Scan BUY candidates (PASS + above MA20 + news OK & no veto + Sector Cap=1)
    held_codes = {p["code"] for p in ai["positions"]} - selling_codes
    used_sectors = {
        str(p.get("sector") or "")
        for p in ai["positions"]
        if p["code"] not in selling_codes and p.get("sector")
    }
    max_pos = int(regime["max_positions"])
    alloc_pct = float(regime["single_alloc_pct"])
    risk_pct_cap = float(regime["single_risk_pct"])
    slots_left = max(0, max_pos - len(held_codes))
    avail_cash = float(ai["cash"])

    news_degraded_skips = 0
    candidates: list[tuple[float, dict[str, Any]]] = []
    for st in stocks:
        code = st["code"]
        if code in held_codes or code in selling_codes:
            continue
        if st.get("overall_status") != "PASS":
            continue
        if not _is_fresh_quote(st, trade_date):
            continue
        if st.get("above_ma20") is not True:
            continue
        if _is_in_cooldown(ai.get("cooldowns") or {}, code, trade_date):
            continue
        news = st.get("news") or {}
        # Tiered Fail-Closed: 若新聞源抓取失敗，對擬新買進標的暫緩開新倉
        if news.get("news_status") == "FETCH_FAILED":
            news_degraded_skips += 1
            continue
        if news.get("hard_veto"):
            continue
        # v3.0 小哥實戰避雷硬閘門（僅於明確觸發紅燈時擋下，相容無欄位舊測試）
        if st.get("price_chip_div") is True:
            continue
        if st.get("daytrade_dump_risk") is True:
            continue
        if st.get("season_code") == "WINTER":
            continue
        if st.get("bias240_pct") is not None and float(st["bias240_pct"]) > 75.0:
            continue
        close_p = float(st["raw_close"])

        # Ranking v3.0：融合 5 年盲測實證冠軍「策略 E（月營收成長 × 小哥布林初亮燈 × 平月線斜率）」
        raw_ns = float(news.get("score") or 0)
        news_score = max(-3.0, min(3.0, raw_ns)) * 1.0
        insti_lots = st.get("insti_5d_lots")
        insti_score = 2.0 if (insti_lots is not None and insti_lots > 0) else (-2.0 if (insti_lots is not None and insti_lots < 0) else 0.0)
        bias = float(st.get("bias60_pct") or 0.0)
        bias_score = max(0.0, 10.0 - abs(bias - 4.0)) * 0.5
        rev_yoy = st.get("latest_rev_yoy")
        rev_bonus = 2.5 if (rev_yoy is not None and float(rev_yoy) >= 10.0) else (1.0 if (rev_yoy is not None and float(rev_yoy) > 5.0) else 0.0)
        xiaoge_bonus = 0.0
        if st.get("bb_first_ignite") is True:
            xiaoge_bonus += 2.0
        slope = st.get("ma20_slope_pct")
        if slope is not None:
            sl = float(slope)
            if 0.0 <= sl <= 4.5:
                xiaoge_bonus += 1.5
            elif sl > 5.5:
                xiaoge_bonus -= 1.5
        if st.get("season_code") == "SUMMER":
            xiaoge_bonus += 1.5
        rank_score = news_score + insti_score + bias_score + rev_bonus + xiaoge_bonus
        candidates.append((rank_score, st))

    candidates.sort(key=lambda x: (-x[0], x[1]["code"]))

    max_new_today = min(slots_left, 2)
    picked = 0
    for _, st in candidates:
        if picked >= max_new_today or avail_cash < 30_000:
            break
        sec = str(st.get("sector") or "")
        if sec and sec in used_sectors:
            continue
        close_p = float(st["raw_close"])
        atr = float(st.get("atr14_raw") or (close_p * 0.03))
        stop_dist = max(1.5 * atr, close_p * 0.06)
        stop_p = round(max(0.5, close_p - stop_dist), 2)

        alloc_cap = ai_equity * alloc_pct
        risk_cap_shares = int((ai_equity * risk_pct_cap) // max(0.01, close_p - stop_p))
        risk_cap_twd = risk_cap_shares * close_p
        budget = min(alloc_cap, risk_cap_twd, avail_cash)
        if budget < 20_000 or budget < close_p + MIN_FEE:
            continue

        est_shares, est_fill_p, _ = _calc_buy_shares_with_slippage(budget, close_p, slip_rate)
        if est_shares <= 0:
            continue
        est_amount = round(est_shares * est_fill_p)
        est_risk_twd = round(est_shares * max(0.0, est_fill_p - stop_p))
        est_risk_pct = round(est_risk_twd / ai_equity * 100.0, 2) if ai_equity > 0 else 0.0

        news = st.get("news") or {}
        asset_cls = st.get("asset_class", "TW_GENERAL_STOCK")
        pass_txt = (
            f"3 條技術與流動性排雷全過（站上季線 {st['bias60_pct']:+.1f}%、站上月線）"
            if asset_cls == "TW_ETF"
            else f"6 條波段排雷全過（站上季線 {st['bias60_pct']:+.1f}%、站上月線）"
        )
        why_parts = [pass_txt, news.get("mood_label") or "無重大負面新聞"]
        if (st.get("insti_5d_lots") or 0) > 0:
            why_parts.append(f"三大法人近 5 日買超 +{st['insti_5d_lots']:,} 張")
        elif (st.get("insti_5d_lots") or 0) < 0:
            why_parts.append(f"留意三大法人近 5 日賣超 {st['insti_5d_lots']:,} 張（排序已扣分）")
        if st.get("latest_rev_yoy") is not None:
            why_parts.append(f"最新月營收年增 {st['latest_rev_yoy']:+.1f}%")
        xg_notes = []
        if st.get("season_full"):
            xg_notes.append(f"小哥{st['season_full']}")
        if st.get("bb_first_ignite") is True:
            xg_notes.append(f"布林首亮燈(位階{st.get('bb_pos')})")
        if st.get("ma20_slope_pct") is not None:
            xg_notes.append(f"月線斜率 {float(st['ma20_slope_pct']):+.1f}%")
        if xg_notes:
            why_parts.append("・".join(xg_notes))

        planned.append({
            "created_date": trade_date,
            "action": "BUY",
            "code": st["code"],
            "name": st["name"],
            "sector": sec,
            "asset_class": asset_cls,
            "est_price": close_p,
            "est_shares": est_shares,
            "budget_twd": round(budget, 2),
            "est_amount": est_amount,
            "stop_price": stop_p,
            "est_risk_pct": est_risk_pct,
            "reason": "；".join(why_parts),
            "news_summary": news.get("mood_label", ""),
            "news_items": (news.get("items") or [])[:3],
        })
        avail_cash = round(avail_cash - budget, 2)
        if sec:
            used_sectors.add(sec)
        picked += 1

    ai["pending_orders"] = planned
    return planned, news_degraded_skips


def _prune_old_report_links(reports: list[dict[str, Any]], keep_links_days: int = 14) -> None:
    """裁除超過 14 天歷史戰報內長達 750 字元的 Google News 轉址連結，防帳本無限膨脹（FIX-08）。"""
    for rep in reports[keep_links_days:]:
        for order in rep.get("planned_orders") or []:
            for ni in order.get("news_items") or []:
                ni.pop("link", None)


def build_dashboard_data(
    ledger: dict[str, Any],
    *,
    radar: list[dict[str, Any]] | None = None,
    positions_view: list[dict[str, Any]] | None = None,
    data_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """組裝前端專用視圖 JSON（State/View 分層，不污染核心帳本 state/ledger.json）。"""
    view = copy.deepcopy(ledger)
    view["latest_radar"] = radar if radar is not None else []
    view["latest_positions_view"] = positions_view if positions_view is not None else []
    view["data_health"] = data_health if data_health is not None else {}
    return view


def step_trading_day(
    ledger: dict[str, Any],
    scan_data: dict[str, Any],
    *,
    is_catchup_day: bool = False,
) -> dict[str, Any]:
    """
    冪等推進一個真實交易日：
      0. 檢查每月 5 號自動入帳 +20,000 元（單位淨值制，零稀釋）
      1. 結算當日除權息現金股利與股票分割（在停損前完成！）
      2. Phase A：執行昨日預掛單（AI + 0050）與今日盤中停損／移動停利
      3. 計算當日收盤總資產、單位淨值（TWR）與帳面損益（AI vs 0050）
      4. Phase B（非歷史補帳日）：盤後掃描產生明日開盤買賣指令卡
    注意：嚴禁於已突變帳本上用 force 覆寫；重跑最後交易日須由 run_daily.py 先從 ledger_prev.json 還原。
    """
    migrate_ledger(ledger)
    trade_date = scan_data.get("trade_date") or ""
    if not trade_date:
        raise ValueError("無法取得有效台股最新交易日。")
    last_d = str(ledger.get("last_trade_date") or "")
    if last_d and trade_date <= last_d:
        return {
            "skipped": True,
            "reason": f"交易日 {trade_date} 不晚於上次結算日 {last_d}，依不可竄改原則略過重複執行。",
            "ledger": ledger,
        }

    stocks = scan_data.get("stocks") or []
    bench = scan_data.get("benchmark") or {}
    stock_map = {s["code"]: s for s in stocks}
    is_opening_day = not bool(last_d)

    # 0. Monthly +20,000 deposit (unitized NAV)
    new_deposits = _apply_monthly_deposits(ledger, trade_date)

    # 1. Corporate actions (dividends & splits BEFORE Phase A stop checks!)
    div_events, ca_bench_events = _apply_corporate_actions(ledger, stock_map, bench, trade_date)

    # 2. Risk regime pre-check & Phase A execution
    regime_pre = evaluate_risk_regime(ledger, bench)
    bench_events = list(ca_bench_events)
    if not is_opening_day:
        bench_events.extend(_execute_benchmark_orders(ledger, bench, trade_date))
        executed_trades, skipped_orders, retained_sells = _execute_ai_pending_and_stops(
            ledger, stock_map, trade_date, max_positions=regime_pre["max_positions"]
        )
    else:
        executed_trades, skipped_orders, retained_sells = [], [], []

    # 3. End-of-day mark-to-market equity & unitized NAV / TWR
    ai = ledger["ai_account"]
    ai_equity, enriched_positions = _compute_ai_equity(ai, stock_map, trade_date)
    ai_invested = float(ai["total_invested"])
    ai_units = float(ai.get("units") or INITIAL_CAPITAL)
    ai_nav = round(ai_equity / ai_units, 6) if ai_units > 0 else 1.0
    ai["nav"] = ai_nav
    ai_twr_pct = round((ai_nav - 1.0) * 100.0, 2)
    ai_simple_return_pct = round((ai_equity - ai_invested) / ai_invested * 100.0, 2) if ai_invested > 0 else 0.0

    b = ledger["bench_0050"]
    bench_price = float(bench.get("raw_close") or b.get("last_close") or b.get("avg_cost") or 0.0)
    if bench.get("raw_close"):
        b["last_close"] = float(bench["raw_close"])
    bench_equity = round(b["cash"] + b["shares"] * bench_price, 2)
    bench_invested = float(b["total_invested"])
    b_units = float(b.get("units") or INITIAL_CAPITAL)
    bench_nav = round(bench_equity / b_units, 6) if b_units > 0 else 1.0
    b["nav"] = bench_nav
    bench_twr_pct = round((bench_nav - 1.0) * 100.0, 2)
    bench_simple_return_pct = round((bench_equity - bench_invested) / bench_invested * 100.0, 2) if bench_invested > 0 else 0.0
    alpha_twr_pct = round(ai_twr_pct - bench_twr_pct, 2)

    curve_point = {
        "date": trade_date,
        "total_invested": round(ai_invested),
        "ai_equity": round(ai_equity),
        "ai_nav": ai_nav,
        "ai_twr_pct": ai_twr_pct,
        "ai_return_pct": ai_twr_pct,
        "ai_simple_return_pct": ai_simple_return_pct,
        "bench_equity": round(bench_equity),
        "bench_nav": bench_nav,
        "bench_twr_pct": bench_twr_pct,
        "bench_return_pct": bench_twr_pct,
        "bench_simple_return_pct": bench_simple_return_pct,
        "alpha_pct": alpha_twr_pct,
        "bench_above_ma20": bench.get("above_ma20"),
        "cash": round(ai["cash"]),
        "positions_count": len(ai["positions"]),
    }
    ledger["equity_curve"] = [p for p in ledger["equity_curve"] if p["date"] != trade_date]
    ledger["equity_curve"].append(curve_point)

    # 4. Post-trade risk regime & Phase B planning
    regime = evaluate_risk_regime(ledger, bench)
    if is_catchup_day:
        ai["pending_orders"] = retained_sells
        planned_orders = list(retained_sells)
        news_degraded_skips = 0
    else:
        planned_orders, news_degraded_skips = _plan_next_day_orders(
            ledger, stocks, stock_map, ai_equity, trade_date, regime, retained_sells=retained_sells
        )

    pass_cnt = sum(1 for s in stocks if s.get("overall_status") == "PASS")
    news_veto_cnt = sum(
        1 for s in stocks
        if s.get("overall_status") == "PASS" and (s.get("news") or {}).get("hard_veto")
    )
    buys = [o for o in planned_orders if o["action"] == "BUY"]
    sells = [o for o in planned_orders if o["action"] == "SELL"]
    if is_catchup_day:
        headline = f"【跨日補帳結算】已完成 {trade_date} 既有委託成交、除權息與停損結算（成交 {len(executed_trades)} 筆）。"
    else:
        prefix = (
            "【熔斷保護中】" if regime["breaker_on"]
            else ("【大盤季線下減速】" if regime["market_bear"]
                  else ("【回撤修復緩衝】" if regime["recovery_buffer_on"] else ""))
        )
        if buys or sells:
            parts = []
            if buys:
                parts.append(
                    "明日開盤預計買進 " + "、".join(f"{o['code']} {o['name']}（約 {o['est_amount']/10000:.1f} 萬）" for o in buys)
                )
            if sells:
                parts.append("預計賣出 " + "、".join(f"{o['code']} {o['name']}" for o in sells))
            headline = prefix + "；".join(parts) + "。"
        else:
            extra = f"（另有 {news_degraded_skips} 檔因新聞源限流暫緩新倉）" if news_degraded_skips else ""
            headline = (
                prefix
                + f"今日 {len(stocks)} 檔中僅 {pass_cnt} 檔排雷通過（新聞避雷擋下 {news_veto_cnt} 檔）{extra}，"
                + f"目前保留現金 {ai['cash']/10000:.1f} 萬元觀望，不勉強亂買。"
            )

    daily_rec = {
        "date": trade_date,
        "headline": headline,
        "regime_mode": regime["mode"],
        "is_catchup": is_catchup_day,
        "deposits": new_deposits,
        "dividends": div_events,
        "executed_trades": executed_trades,
        "skipped_orders": skipped_orders,
        "bench_events": bench_events,
        "planned_orders": planned_orders,
        "ai_equity": round(ai_equity),
        "ai_return_pct": ai_twr_pct,
        "ai_simple_return_pct": ai_simple_return_pct,
        "bench_equity": round(bench_equity),
        "bench_return_pct": bench_twr_pct,
        "pass_count": pass_cnt,
    }
    ledger["daily_reports"] = [r for r in ledger["daily_reports"] if r["date"] != trade_date]
    ledger["daily_reports"].insert(0, daily_rec)
    ledger["daily_reports"] = ledger["daily_reports"][:180]
    _prune_old_report_links(ledger["daily_reports"], keep_links_days=14)

    ledger["risk_regime"] = regime
    ledger["latest_benchmark"] = {
        "code": "0050",
        "name": "元大台灣50",
        "close": bench_price,
        "bias60_pct": bench.get("bias60_pct"),
        "above_ma20": bench.get("above_ma20"),
        "change_pct": bench.get("change_pct"),
        "shares": b["shares"],
        "cash": round(b["cash"]),
        "equity": round(bench_equity),
        "nav": bench_nav,
        "return_pct": bench_twr_pct,
        "simple_return_pct": bench_simple_return_pct,
        "realized_dividends": round(float(b.get("realized_dividends") or 0.0)),
        "pending_buy_all": bool(b.get("pending_buy_all")),
    }
    ledger["last_trade_date"] = trade_date
    ledger["updated_at"] = scan_data.get("scanned_at") or dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    order_rank = {"PASS": 0, "RED_FLAG": 1, "UNKNOWN": 2, "EXEMPT": 3}
    radar = sorted(
        stocks,
        key=lambda s: (order_rank.get(s.get("overall_status", "UNKNOWN"), 9), -(s.get("news") or {}).get("score", 0), s["code"]),
    )
    dashboard_data = build_dashboard_data(
        ledger,
        radar=radar,
        positions_view=enriched_positions,
        data_health=scan_data.get("data_health") or {},
    )
    return {
        "skipped": False,
        "trade_date": trade_date,
        "headline": headline,
        "ledger": ledger,
        "dashboard_data": dashboard_data,
    }
