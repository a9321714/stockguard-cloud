#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
paper_trader.py - 50 萬起始本金＋每月 5 號入帳 2 萬 AI 紙上實戰模擬帳本引擎（純 Python 3 標準庫）
鐵律：
  1. 起始本金 500,000 元，每月 5 號（遇假日順延次一交易日）自動入帳 20,000 元，AI 與 0050 對照組完全同步。
  2. 真實台股成本：買進手續費 0.1425%（低消 20 元）；賣出手續費 0.1425%（低消 20 元）＋證交稅 0.3%（ETF 0.1%）。
  3. 絕不偷看收盤價作弊：盤後產生明日委託單，下一個交易日一律依真實開盤價成交；觸及停損則以 min(開盤價, 停損價) 誠實結算。
  4. 穩健順勢＋新聞避雷派：僅買「6 條排雷全過＋站上 20MA＋新聞無重大利空」標的；單檔上限 20% 總資產、單筆風險 ≤ 2%、最多 5 檔、移動停利只准上移。
  5. 所有交易與入帳採 Append-Only 流水帳，不可事後竄改。
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

INITIAL_CAPITAL = 500_000.0
MONTHLY_DEPOSIT = 20_000.0
DEPOSIT_DAY = 5

FEE_RATE = 0.001425
MIN_FEE = 20.0
TAX_RATE_STOCK = 0.003
TAX_RATE_ETF = 0.001

MAX_POSITIONS = 5
DEFENSIVE_MAX_POSITIONS = 3
MAX_SINGLE_ALLOC_PCT = 0.20
DEFENSIVE_SINGLE_ALLOC_PCT = 0.10
MAX_SINGLE_RISK_PCT = 0.02
CIRCUIT_BREAKER_RISK_PCT = 0.01
MAX_GAP_UP_OPEN_PCT = 3.5
DRAWDOWN_BREAKER_PCT = -8.0
LOSS_STREAK_BREAKER = 3
COOLDOWN_DAYS = 7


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


def create_initial_ledger(start_date: str) -> dict[str, Any]:
    """建立第 1 天全新 50 萬元模擬實戰帳本（含 0050 同步對照組）。"""
    ym = start_date[:7] if len(start_date) >= 7 else ""
    # 若起跑日已經是當月 5 號（含）之後，當月視為起始本金 50 萬已到位，從「下個月 5 號」開始每月入帳 2 萬
    day_num = int(start_date[8:10]) if len(start_date) >= 10 else 1
    deposited_months = [ym] if (ym and day_num >= DEPOSIT_DAY) else []

    return {
        "schema_version": "1.0.0",
        "strategy_name": "穩健順勢＋新聞避雷派",
        "started_at": start_date,
        "last_trade_date": "",
        "rules": {
            "initial_capital": int(INITIAL_CAPITAL),
            "monthly_deposit": int(MONTHLY_DEPOSIT),
            "deposit_day": DEPOSIT_DAY,
            "max_positions": MAX_POSITIONS,
            "defensive_max_positions": DEFENSIVE_MAX_POSITIONS,
            "max_single_alloc_pct": int(MAX_SINGLE_ALLOC_PCT * 100),
            "defensive_single_alloc_pct": int(DEFENSIVE_SINGLE_ALLOC_PCT * 100),
            "max_single_risk_pct": int(MAX_SINGLE_RISK_PCT * 100),
            "max_gap_up_open_pct": MAX_GAP_UP_OPEN_PCT,
            "sector_cap": 1,
            "fee_rate_pct": 0.1425,
            "tax_rate_pct": 0.3,
        },
        "deposited_months": deposited_months,
        "ai_account": {
            "cash": INITIAL_CAPITAL,
            "total_invested": INITIAL_CAPITAL,
            "realized_pnl": 0.0,
            "positions": [],
            "pending_orders": [],
            "cooldowns": {},
            "trade_history": [],
        },
        "bench_0050": {
            "cash": INITIAL_CAPITAL,
            "total_invested": INITIAL_CAPITAL,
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
        "equity_curve": [],
        "daily_reports": [],
        "latest_radar": [],
        "latest_benchmark": {},
        "updated_at": "",
    }


def _apply_monthly_deposits(ledger: dict[str, Any], trade_date: str) -> list[dict[str, Any]]:
    """檢查自上次交易日至今日有無跨過每月 5 號（含假日補入帳），AI 與 0050 同步入帳 +20,000 元。"""
    if len(trade_date) < 10:
        return []
    cur_d = dt.date.fromisoformat(trade_date)
    start_d = dt.date.fromisoformat(ledger["started_at"])
    deposited_set = set(ledger.get("deposited_months") or [])
    added: list[dict[str, Any]] = []

    # Enumerate every YYYY-MM between start_d and cur_d inclusive
    y, m = start_d.year, start_d.month
    while (y, m) <= (cur_d.year, cur_d.month):
        ym = f"{y:04d}-{m:02d}"
        if ym not in deposited_set:
            due_date = dt.date(y, m, DEPOSIT_DAY)
            if cur_d >= due_date:
                ledger["ai_account"]["cash"] = round(ledger["ai_account"]["cash"] + MONTHLY_DEPOSIT, 2)
                ledger["ai_account"]["total_invested"] = round(ledger["ai_account"]["total_invested"] + MONTHLY_DEPOSIT, 2)
                ledger["bench_0050"]["cash"] = round(ledger["bench_0050"]["cash"] + MONTHLY_DEPOSIT, 2)
                ledger["bench_0050"]["total_invested"] = round(ledger["bench_0050"]["total_invested"] + MONTHLY_DEPOSIT, 2)
                ledger["bench_0050"]["pending_buy_all"] = True

                rec = {
                    "date": trade_date,
                    "month": ym,
                    "type": "MONTHLY_5TH",
                    "amount": int(MONTHLY_DEPOSIT),
                    "note": f"{ym} 每月 5 號定期活水自動入帳（實際交易日 {trade_date}）",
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


def _execute_benchmark_orders(ledger: dict[str, Any], bench: dict[str, Any], trade_date: str) -> list[str]:
    """同步執行 0050 對照組開盤買進（與 AI 同一天開盤成交，100% 公平）。"""
    events: list[str] = []
    b = ledger["bench_0050"]
    open_p = bench.get("raw_open") or bench.get("raw_close")
    if b.get("pending_buy_all") and open_p and open_p > 0 and b["cash"] >= open_p + MIN_FEE:
        # Reserve fee so cash never goes negative
        max_shares = int((b["cash"] - MIN_FEE) // (open_p * (1.0 + FEE_RATE)))
        if max_shares > 0:
            gross = round(max_shares * open_p, 2)
            fee = calc_buy_fee(gross)
            total_cost = round(gross + fee, 2)
            if total_cost <= b["cash"]:
                old_val = b["shares"] * b["avg_cost"]
                b["shares"] += max_shares
                b["avg_cost"] = round((old_val + total_cost) / b["shares"], 2)
                b["cash"] = round(b["cash"] - total_cost, 2)
                b["pending_buy_all"] = False
                b["trade_history"].append({
                    "date": trade_date,
                    "action": "BUY",
                    "code": "0050",
                    "shares": max_shares,
                    "price": open_p,
                    "fee": fee,
                    "total_cost": total_cost,
                })
                events.append(f"0050 對照組於 {trade_date} 開盤價 {open_p} 元買進 {max_shares:,} 股（花費 {total_cost:,.0f} 元）")
    return events


def evaluate_risk_regime(ledger: dict[str, Any], bench: dict[str, Any]) -> dict[str, Any]:
    """
    保命進化包 v1.1：評估目前風控檔位與歷史敗因健檢統計。
      - 大盤 0050 位於季線下方 -> 自動減速（單檔上限 10%、最多 3 檔）
      - 連賠 >= 3 筆或歷史回撤 <= -8% -> 自動熔斷保護（單筆風險減半至 1%、單檔上限 10%）
    """
    ai = ledger["ai_account"]
    sells = [t for t in (ai.get("trade_history") or []) if t.get("action") == "SELL" and t.get("pnl") is not None]
    wins = [t for t in sells if float(t["pnl"]) > 0]
    losses = [t for t in sells if float(t["pnl"]) <= 0]

    consec_losses = 0
    for t in reversed(sells):
        if float(t["pnl"]) <= 0:
            consec_losses += 1
        else:
            break

    # Max drawdown & current drawdown based on return curve (immune to monthly +20k deposit jumps)
    curve = ledger.get("equity_curve") or []
    peak_factor = 1.0
    max_dd_pct = 0.0
    cur_dd_pct = 0.0
    for p in curve:
        f = 1.0 + float(p.get("ai_return_pct") or 0.0) / 100.0
        if f > peak_factor:
            peak_factor = f
        dd = (f - peak_factor) / peak_factor * 100.0 if peak_factor > 0 else 0.0
        if dd < max_dd_pct:
            max_dd_pct = dd
        cur_dd_pct = dd

    bench_bias60 = bench.get("bias60_pct")
    market_bear = bool(bench_bias60 is not None and float(bench_bias60) < 0)
    breaker_on = (consec_losses >= LOSS_STREAK_BREAKER) or (cur_dd_pct <= DRAWDOWN_BREAKER_PCT)

    if breaker_on:
        mode = "CIRCUIT_BREAKER"
        label = f"連賠／回撤熔斷保護（連賠 {consec_losses} 筆・回撤 {cur_dd_pct:.1f}%）：單筆風險減半 1%、單檔限 10%"
        max_pos = DEFENSIVE_MAX_POSITIONS
        alloc_pct = DEFENSIVE_SINGLE_ALLOC_PCT
        risk_pct = CIRCUIT_BREAKER_RISK_PCT
    elif market_bear:
        mode = "BEAR_DEFENSIVE"
        label = f"大盤 0050 在季線下（{float(bench_bias60):+.1f}%）：自動減速保護，單檔上限降為 10%、最多 3 檔"
        max_pos = DEFENSIVE_MAX_POSITIONS
        alloc_pct = DEFENSIVE_SINGLE_ALLOC_PCT
        risk_pct = MAX_SINGLE_RISK_PCT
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

    if closed_cnt < 10:
        diagnosis = f"樣本累積中（已完結 {closed_cnt}/10 筆），滿 10 筆前堅守原規則不提前亂調參數。"
    elif payoff_ratio is not None and payoff_ratio < 1.2:
        diagnosis = "警訊：平均賺賠比偏低（< 1.2），疑似出場過早賺小賠大，建議改為分批鎖利。"
    elif win_rate is not None and win_rate < 35.0:
        diagnosis = "警訊：勝率低於 35%，建議檢視是否停損過窄常遭洗盤或利多假訊號偏多。"
    else:
        diagnosis = "目前勝率與賺賠比結構健康，持續維持原紀律運作。"

    return {
        "mode": mode,
        "label": label,
        "market_bear": market_bear,
        "breaker_on": breaker_on,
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
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Phase A：以今日真實開盤價執行昨日預掛單（先賣後買），並以今日真實最低價檢查持股是否盤中觸及停損。
    防作弊原則：停損若遇跳空低開，誠實以 min(開盤價, 停損價) 成交。
    """
    ai = ledger["ai_account"]
    executed: list[dict[str, Any]] = []
    skipped_notes: list[str] = []
    pending = list(ai.get("pending_orders") or [])
    ai["pending_orders"] = []

    # 1. Execute pending SELL orders at today's real open
    sell_orders = [o for o in pending if o["action"] == "SELL"]
    buy_orders = [o for o in pending if o["action"] == "BUY"]

    for order in sell_orders:
        code = order["code"]
        pos = next((p for p in ai["positions"] if p["code"] == code), None)
        st = stock_map.get(code)
        if not pos or not st or not (st.get("raw_open") or st.get("raw_close")):
            continue
        exec_p = float(st.get("raw_open") or st["raw_close"])
        shares = int(pos["shares"])
        gross = round(shares * exec_p, 2)
        fee, tax = calc_sell_costs(gross, is_etf=code.startswith("00"))
        net_in = round(gross - fee - tax, 2)
        pnl = round(net_in - pos["total_cost"], 2)
        pnl_pct = round(pnl / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0

        ai["cash"] = round(ai["cash"] + net_in, 2)
        ai["realized_pnl"] = round(ai["realized_pnl"] + pnl, 2)
        ai["positions"] = [p for p in ai["positions"] if p["code"] != code]
        ai["cooldowns"][code] = trade_date

        rec = {
            "date": trade_date,
            "action": "SELL",
            "code": code,
            "name": pos["name"],
            "shares": shares,
            "price": exec_p,
            "gross": gross,
            "fee": fee,
            "tax": tax,
            "net_amount": net_in,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "reason": order.get("reason") or "依盤後賣出指令於開盤出場",
        }
        ai["trade_history"].append(rec)
        executed.append(rec)

    # 2. Check intraday stop-loss / trailing-stop triggers on remaining positions
    remaining: list[dict[str, Any]] = []
    for pos in ai["positions"]:
        code = pos["code"]
        st = stock_map.get(code)
        if not st or st.get("raw_low") is None or st.get("raw_open") is None:
            remaining.append(pos)
            continue
        stop_p = float(pos["stop_price"])
        if float(st["raw_low"]) <= stop_p:
            # Honest fill: if opened gapped below stop, fill at open!
            exec_p = round(min(float(st["raw_open"]), stop_p), 2)
            shares = int(pos["shares"])
            gross = round(shares * exec_p, 2)
            fee, tax = calc_sell_costs(gross, is_etf=code.startswith("00"))
            net_in = round(gross - fee - tax, 2)
            pnl = round(net_in - pos["total_cost"], 2)
            pnl_pct = round(pnl / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0

            ai["cash"] = round(ai["cash"] + net_in, 2)
            ai["realized_pnl"] = round(ai["realized_pnl"] + pnl, 2)
            ai["cooldowns"][code] = trade_date

            tag = "移動停利鎖盈出場" if pnl > 0 else "觸及停損防守出場"
            gap_note = "（開盤跳空穿價，誠實依開盤價成交）" if float(st["raw_open"]) < stop_p else ""
            rec = {
                "date": trade_date,
                "action": "SELL",
                "code": code,
                "name": pos["name"],
                "shares": shares,
                "price": exec_p,
                "gross": gross,
                "fee": fee,
                "tax": tax,
                "net_amount": net_in,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "reason": f"{tag}（停損線 {stop_p} 元，今日低點 {st['raw_low']} 元）{gap_note}",
            }
            ai["trade_history"].append(rec)
            executed.append(rec)
        else:
            # Update trailing stop (ONLY move UP, never down!)
            close_p = float(st["raw_close"])
            pos["highest_close"] = max(float(pos.get("highest_close") or pos["entry_price"]), close_p)
            unreal_pct = (close_p - pos["entry_price"]) / pos["entry_price"] * 100.0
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

    # 3. Execute pending BUY orders at today's real open (with Anti-Gap-Up > +3.5% guard)
    held_codes = {p["code"] for p in ai["positions"]}
    for order in buy_orders:
        code = order["code"]
        if code in held_codes or len(ai["positions"]) >= max_positions:
            continue
        st = stock_map.get(code)
        if not st or not (st.get("raw_open") or st.get("raw_close")):
            continue
        exec_p = float(st.get("raw_open") or st["raw_close"])
        ref_p = float(order.get("est_price") or exec_p)
        if ref_p > 0:
            gap_up_pct = (exec_p - ref_p) / ref_p * 100.0
            if gap_up_pct > MAX_GAP_UP_OPEN_PCT:
                skipped_notes.append(
                    f"放棄追高取消買進 {code} {st['name']}：今早開盤 {exec_p} 元跳空暴漲 +{gap_up_pct:.1f}%（超過 +{MAX_GAP_UP_OPEN_PCT}% 誘多防線）"
                )
                continue
        # Re-check shares against real open & available cash
        target_budget = min(float(order["budget_twd"]), ai["cash"])
        if target_budget < exec_p + MIN_FEE:
            continue
        shares = int((target_budget - MIN_FEE) // (exec_p * (1.0 + FEE_RATE)))
        if shares <= 0:
            continue
        gross = round(shares * exec_p, 2)
        fee = calc_buy_fee(gross)
        total_cost = round(gross + fee, 2)
        if total_cost > ai["cash"]:
            continue

        # Re-anchor stop price relative to real open so stop is strictly below entry
        atr = float(st.get("atr14_raw") or (exec_p * 0.03))
        stop_dist = max(1.5 * atr, exec_p * 0.06)
        stop_p = round(max(0.5, exec_p - stop_dist), 2)

        ai["cash"] = round(ai["cash"] - total_cost, 2)
        pos = {
            "code": code,
            "name": st["name"],
            "sector": st.get("sector", ""),
            "entry_date": trade_date,
            "entry_price": exec_p,
            "shares": shares,
            "total_cost": total_cost,
            "stop_price": stop_p,
            "initial_stop": stop_p,
            "highest_close": float(st.get("raw_close") or exec_p),
            "trailing_active": False,
            "buy_reason": order.get("reason") or "",
            "news_summary": order.get("news_summary") or "",
        }
        ai["positions"].append(pos)
        held_codes.add(code)

        rec = {
            "date": trade_date,
            "action": "BUY",
            "code": code,
            "name": st["name"],
            "shares": shares,
            "price": exec_p,
            "gross": gross,
            "fee": fee,
            "tax": 0,
            "net_amount": total_cost,
            "pnl": None,
            "pnl_pct": None,
            "stop_price": stop_p,
            "reason": order.get("reason") or "依昨日盤後預核指令於開盤買進",
        }
        ai["trade_history"].append(rec)
        executed.append(rec)

    return executed, skipped_notes


def _compute_ai_equity(ai: dict[str, Any], stock_map: dict[str, dict[str, Any]]) -> tuple[float, list[dict[str, Any]]]:
    mv_total = 0.0
    enriched: list[dict[str, Any]] = []
    for pos in ai["positions"]:
        st = stock_map.get(pos["code"]) or {}
        cur_p = float(st.get("raw_close") or pos["entry_price"])
        mv = round(cur_p * pos["shares"], 2)
        est_fee, est_tax = calc_sell_costs(mv, is_etf=str(pos["code"]).startswith("00"))
        unreal = round((mv - est_fee - est_tax) - pos["total_cost"], 2)
        unreal_pct = round(unreal / pos["total_cost"] * 100.0, 2) if pos["total_cost"] > 0 else 0.0
        mv_total += mv
        enriched.append({
            **pos,
            "current_price": cur_p,
            "market_value": mv,
            "unrealized_pnl": unreal,
            "unrealized_pct": unreal_pct,
            "news_mood_label": (st.get("news") or {}).get("mood_label", ""),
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
) -> list[dict[str, Any]]:
    """
    Phase B：盤後依據 6 條紅旗＋Google News 利多／利空避雷，產生「明日開盤待執行指令」。
    """
    ai = ledger["ai_account"]
    planned: list[dict[str, Any]] = []
    selling_codes: set[str] = set()

    # 1. Check held positions for exit signals (break MA20/MA60, new fundamental red flag, or hard negative news)
    for pos in ai["positions"]:
        st = stock_map.get(pos["code"])
        if not st:
            continue
        reasons: list[str] = []
        if st.get("above_ma20") is False:
            reasons.append("收盤跌破 20MA 月線轉弱")
        if st.get("bias60_pct") is not None and st["bias60_pct"] < 0:
            reasons.append("跌破 60MA 季線趨勢破壞")
        bad_fund = [f["name"] for f in (st.get("flags") or []) if f["id"] in {"RF_CORE_PROFIT", "RF_OCF_3Q"} and f["status"] == "RED_FLAG"]
        if bad_fund:
            reasons.append(f"新增財報紅旗（{'、'.join(bad_fund)}）")
        if (st.get("news") or {}).get("hard_veto"):
            reasons.append(f"新聞轉空避雷（{st['news']['mood_label']}）")

        if reasons:
            selling_codes.add(pos["code"])
            planned.append({
                "created_date": trade_date,
                "action": "SELL",
                "code": pos["code"],
                "name": pos["name"],
                "est_price": st.get("raw_close") or pos["entry_price"],
                "est_shares": pos["shares"],
                "est_amount": round((st.get("raw_close") or pos["entry_price"]) * pos["shares"]),
                "stop_price": pos["stop_price"],
                "reason": "；".join(reasons),
                "news_summary": (st.get("news") or {}).get("mood_label", ""),
                "news_items": (st.get("news") or {}).get("items", [])[:3],
            })

    # 2. Scan for BUY candidates among PASS + above MA20 + no negative news veto + Sector Cap (max 1 per sector)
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

    candidates: list[tuple[float, dict[str, Any]]] = []
    for st in stocks:
        code = st["code"]
        if code in held_codes or code in selling_codes:
            continue
        if st.get("overall_status") != "PASS":
            continue
        if st.get("above_ma20") is not True:
            continue
        if _is_in_cooldown(ai.get("cooldowns") or {}, code, trade_date):
            continue
        news = st.get("news") or {}
        if news.get("hard_veto"):
            continue
        close_p = st.get("raw_close")
        if not close_p or close_p <= 0:
            continue

        # Ranking: positive news score + institutional buying + healthy moderate bias (prefer 1%~8% over stretched 13%)
        news_score = float(news.get("score") or 0) * 3.0
        insti_bonus = 2.0 if (st.get("insti_5d_lots") or 0) > 0 else 0.0
        bias = float(st.get("bias60_pct") or 0.0)
        bias_score = max(0.0, 10.0 - abs(bias - 4.0)) * 0.5
        rev_bonus = 1.5 if (st.get("latest_rev_yoy") or 0) > 5.0 else 0.0
        rank_score = news_score + insti_bonus + bias_score + rev_bonus
        candidates.append((rank_score, st))

    candidates.sort(key=lambda x: (-x[0], x[1]["code"]))

    # Conservative pacing: buy at most 2 new positions per day + enforce Sector Cap (max 1 per sector)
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

        # Dual cap: regime single_alloc_pct (20% or 10% defensive) AND regime single_risk_pct (2% or 1% breaker)
        alloc_cap = ai_equity * alloc_pct
        risk_cap_shares = int((ai_equity * risk_pct_cap) // max(0.01, close_p - stop_p))
        risk_cap_twd = risk_cap_shares * close_p
        budget = min(alloc_cap, risk_cap_twd, avail_cash)
        if budget < 20_000 or budget < close_p + MIN_FEE:
            continue

        est_shares = int((budget - MIN_FEE) // (close_p * (1.0 + FEE_RATE)))
        if est_shares <= 0:
            continue
        est_amount = round(est_shares * close_p)
        est_risk_twd = round(est_shares * (close_p - stop_p))
        est_risk_pct = round(est_risk_twd / ai_equity * 100.0, 2) if ai_equity > 0 else 0.0

        news = st.get("news") or {}
        why_parts = [
            f"6 條波段排雷全過（站上季線 {st['bias60_pct']:+.1f}%、站上月線）",
            news.get("mood_label") or "無重大負面新聞",
        ]
        if (st.get("insti_5d_lots") or 0) > 0:
            why_parts.append(f"三大法人近 5 日買超 +{st['insti_5d_lots']:,} 張")
        if st.get("latest_rev_yoy") is not None:
            why_parts.append(f"最新月營收年增 {st['latest_rev_yoy']:+.1f}%")

        planned.append({
            "created_date": trade_date,
            "action": "BUY",
            "code": st["code"],
            "name": st["name"],
            "sector": st.get("sector", ""),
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
    return planned


def step_trading_day(
    ledger: dict[str, Any],
    scan_data: dict[str, Any],
    *,
    force: bool = False,
) -> dict[str, Any]:
    """
    冪等推進一個真實交易日：
      1. 檢查每月 5 號自動入帳 +20,000 元
      2. 執行昨日預掛單（AI + 0050）與今日盤中觸價停損／移動停利
      3. 計算當日收盤總資產與報酬率（AI vs 0050）
      4. 盤後掃描 30 檔＋新聞產生明日開盤買賣指令卡
    """
    trade_date = scan_data.get("trade_date") or ""
    if not trade_date:
        raise ValueError("無法取得有效台股最新交易日。")
    if not force and ledger.get("last_trade_date") == trade_date:
        return {"skipped": True, "reason": f"交易日 {trade_date} 已結算過，略過重複執行。", "ledger": ledger}

    stocks = scan_data.get("stocks") or []
    bench = scan_data.get("benchmark") or {}
    stock_map = {s["code"]: s for s in stocks}

    # 1. Monthly +20,000 deposit check (5th of each month)
    new_deposits = _apply_monthly_deposits(ledger, trade_date)

    # 2. Evaluate risk regime (bear filter & loss-streak circuit breaker) & execute pending orders
    regime_pre = evaluate_risk_regime(ledger, bench)
    is_opening_day = not bool(ledger.get("last_trade_date"))
    bench_events = [] if is_opening_day else _execute_benchmark_orders(ledger, bench, trade_date)
    if is_opening_day:
        executed_trades, skipped_orders = [], []
    else:
        executed_trades, skipped_orders = _execute_ai_pending_and_stops(
            ledger, stock_map, trade_date, max_positions=regime_pre["max_positions"]
        )

    # 3. Compute end-of-day mark-to-market equity
    ai = ledger["ai_account"]
    ai_equity, enriched_positions = _compute_ai_equity(ai, stock_map)
    ai_invested = float(ai["total_invested"])
    ai_return_pct = round((ai_equity - ai_invested) / ai_invested * 100.0, 2) if ai_invested > 0 else 0.0

    b = ledger["bench_0050"]
    bench_price = float(bench.get("raw_close") or b.get("avg_cost") or 0.0)
    bench_equity = round(b["cash"] + b["shares"] * bench_price, 2)
    bench_invested = float(b["total_invested"])
    bench_return_pct = round((bench_equity - bench_invested) / bench_invested * 100.0, 2) if bench_invested > 0 else 0.0

    # Record curve first so risk regime sees today's drawdown
    curve_point = {
        "date": trade_date,
        "total_invested": round(ai_invested),
        "ai_equity": round(ai_equity),
        "ai_return_pct": ai_return_pct,
        "bench_equity": round(bench_equity),
        "bench_return_pct": bench_return_pct,
        "alpha_pct": round(ai_return_pct - bench_return_pct, 2),
        "cash": round(ai["cash"]),
        "positions_count": len(ai["positions"]),
    }
    ledger["equity_curve"] = [p for p in ledger["equity_curve"] if p["date"] != trade_date]
    ledger["equity_curve"].append(curve_point)

    # 4. Re-evaluate risk regime with today's trades & drawdown, then plan next-day orders
    regime = evaluate_risk_regime(ledger, bench)
    planned_orders = _plan_next_day_orders(ledger, stocks, stock_map, ai_equity, trade_date, regime)

    # Build plain-language headline summary
    pass_cnt = sum(1 for s in stocks if s.get("overall_status") == "PASS")
    news_veto_cnt = sum(1 for s in stocks if s.get("overall_status") == "PASS" and (s.get("news") or {}).get("hard_veto"))
    buys = [o for o in planned_orders if o["action"] == "BUY"]
    sells = [o for o in planned_orders if o["action"] == "SELL"]
    prefix = "【熔斷保護中】" if regime["breaker_on"] else ("【大盤季線下減速】" if regime["market_bear"] else "")
    if buys or sells:
        parts = []
        if buys:
            parts.append("明日開盤預計買進 " + "、".join(f"{o['code']} {o['name']}（約 {o['est_amount']/10000:.1f} 萬）" for o in buys))
        if sells:
            parts.append("預計賣出 " + "、".join(f"{o['code']} {o['name']}" for o in sells))
        headline = prefix + "；".join(parts) + "。"
    else:
        headline = prefix + f"今日 {len(stocks)} 檔中僅 {pass_cnt} 檔排雷通過（新聞避雷擋下 {news_veto_cnt} 檔），目前保留現金 {ai['cash']/10000:.1f} 萬元觀望，不勉強亂買。"

    daily_rec = {
        "date": trade_date,
        "headline": headline,
        "regime_mode": regime["mode"],
        "deposits": new_deposits,
        "executed_trades": executed_trades,
        "skipped_orders": skipped_orders,
        "bench_events": bench_events,
        "planned_orders": planned_orders,
        "ai_equity": round(ai_equity),
        "ai_return_pct": ai_return_pct,
        "bench_equity": round(bench_equity),
        "bench_return_pct": bench_return_pct,
        "pass_count": pass_cnt,
    }
    ledger["daily_reports"] = [r for r in ledger["daily_reports"] if r["date"] != trade_date]
    ledger["daily_reports"].insert(0, daily_rec)
    ledger["daily_reports"] = ledger["daily_reports"][:180]

    # Store concise radar snapshot & health metrics for dashboard rendering
    order_rank = {"PASS": 0, "RED_FLAG": 1, "UNKNOWN": 2, "EXEMPT": 3}
    radar = sorted(stocks, key=lambda s: (order_rank.get(s["overall_status"], 9), -(s.get("news") or {}).get("score", 0), s["code"]))
    ledger["latest_radar"] = radar
    ledger["latest_positions_view"] = enriched_positions
    ledger["risk_regime"] = regime
    ledger["latest_benchmark"] = {
        "code": "0050",
        "name": "元大台灣50",
        "close": bench_price,
        "bias60_pct": bench.get("bias60_pct"),
        "change_pct": bench.get("change_pct"),
        "shares": b["shares"],
        "cash": round(b["cash"]),
        "equity": round(bench_equity),
        "return_pct": bench_return_pct,
        "pending_buy_all": bool(b.get("pending_buy_all")),
    }
    ledger["last_trade_date"] = trade_date
    ledger["updated_at"] = scan_data.get("scanned_at") or dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    return {"skipped": False, "trade_date": trade_date, "headline": headline, "ledger": ledger}
