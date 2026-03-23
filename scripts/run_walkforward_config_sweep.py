from __future__ import annotations

import argparse
import json
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import nest_asyncio
from ib_insync import Contract, IB

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.run_walkforward_realistic_stress import (
    BLOCKLIST,
    _group_bars_by_day,
    _load,
    _market_bias_for_day,
    _priority,
    _replay_day,
    _setup_score_for_day,
)


def _prefetch_dataset(args: argparse.Namespace) -> tuple[list[dict[str, Any]], list[date]]:
    allowed_symbols = {symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()}
    call_rows = {
        row["symbol"]: row
        for row in _load(Path(args.call_report))["results"]
        if row.get("status") == "ok"
        and row["symbol"] not in BLOCKLIST
        and row["symbol"] in allowed_symbols
    }
    put_rows = {
        row["symbol"]: row
        for row in _load(Path(args.put_report))["results"]
        if row.get("status") == "ok"
        and row["symbol"] not in BLOCKLIST
        and row["symbol"] in allowed_symbols
    }
    symbols = sorted(set(call_rows) | set(put_rows))

    ib = IB()
    dataset: list[dict[str, Any]] = []
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        session_days = sorted(
            _group_bars_by_day(
                ib.reqHistoricalData(
                    Contract(conId=756733, exchange="SMART", secType="STK"),
                    endDateTime="",
                    durationStr=args.intraday_duration,
                    barSizeSetting="5 mins",
                    whatToShow="TRADES",
                    useRTH=True,
                    formatDate=1,
                    keepUpToDate=False,
                )
            ).keys()
        )

        option_grouped: dict[tuple[str, str], dict] = {}
        stock_grouped: dict[str, dict] = {}
        for symbol in symbols:
            row = call_rows.get(symbol) or put_rows.get(symbol)
            stock = Contract(conId=int(row["stock_conId"]), exchange="SMART", secType="STK")
            stock_bars = ib.reqHistoricalData(
                stock,
                endDateTime="",
                durationStr=args.intraday_duration,
                barSizeSetting="5 mins",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                keepUpToDate=False,
            )
            stock_grouped[symbol] = _group_bars_by_day(stock_bars)

        for symbol, row in call_rows.items():
            option = Contract(conId=int(row["option_conId"]), exchange="SMART", secType="OPT")
            bars = ib.reqHistoricalData(
                option,
                endDateTime="",
                durationStr=args.intraday_duration,
                barSizeSetting="5 mins",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                keepUpToDate=False,
            )
            option_grouped[(symbol, "C")] = _group_bars_by_day(bars)

        for symbol, row in put_rows.items():
            option = Contract(conId=int(row["option_conId"]), exchange="SMART", secType="OPT")
            bars = ib.reqHistoricalData(
                option,
                endDateTime="",
                durationStr=args.intraday_duration,
                barSizeSetting="5 mins",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                keepUpToDate=False,
            )
            option_grouped[(symbol, "P")] = _group_bars_by_day(bars)

        for session_day in session_days:
            bias, bias_conf, bias_reasons = _market_bias_for_day(ib, session_day)
            for symbol in symbols:
                for option_right, pool in (("C", call_rows), ("P", put_rows)):
                    row = pool.get(symbol)
                    if row is None:
                        continue
                    setup_score, setup_reasons = _setup_score_for_day(ib, row, session_day)
                    day_bars = option_grouped.get((symbol, option_right), {}).get(session_day)
                    underlying_day_bars = stock_grouped.get(symbol, {}).get(session_day)
                    dataset.append({
                        **row,
                        "day": str(session_day),
                        "bias": bias,
                        "bias_confidence": bias_conf,
                        "bias_reasons": bias_reasons,
                        "setup_score": setup_score,
                        "setup_reasons": setup_reasons,
                        "priority": _priority(symbol, priority_mode=args.priority_mode),
                        "day_bars": day_bars,
                        "underlying_day_bars": underlying_day_bars,
                    })
    finally:
        if ib.isConnected():
            ib.disconnect()

    return dataset, session_days


def _run_case(
    dataset: list[dict[str, Any]],
    session_days: list,
    *,
    max_risk_pct: float,
    max_premium: float,
    warmup_bars: int,
    breakout_buffer: float,
    max_trades_per_day: int,
    args: argparse.Namespace,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for session_day in session_days:
        day = str(session_day)
        session_rows = [row for row in dataset if row["day"] == day]
        if not session_rows:
            continue
        bias = session_rows[0]["bias"]
        bias_conf = session_rows[0]["bias_confidence"]
        bias_reasons = session_rows[0]["bias_reasons"]

        if bias == "neutral":
            results.append({
                "day": day,
                "status": "skipped",
                "reason": "neutral regime",
                "bias": bias,
                "bias_confidence": bias_conf,
                "bias_reasons": bias_reasons,
            })
            continue

        target_right = "C" if bias == "bullish" else "P"
        day_rows = [
            row for row in session_rows
            if row["option_right"] == target_right
            and row["setup_score"] >= 0.55
            and row["day_bars"]
            and row["underlying_day_bars"]
        ]
        day_rows.sort(key=lambda r: (r["priority"], r["setup_score"]), reverse=True)
        chosen = day_rows[: max_trades_per_day]
        if not chosen:
            results.append({
                "day": day,
                "status": "skipped",
                "reason": "no candidate met setup threshold",
                "bias": bias,
                "bias_confidence": bias_conf,
                "bias_reasons": bias_reasons,
            })
            continue

        for row in chosen:
            replay = _replay_day(
                deepcopy(row),
                row["day_bars"],
                row["underlying_day_bars"],
                account_value=args.account_value,
                max_risk_pct=max_risk_pct,
                regime_multiplier=bias_conf,
                warmup_bars=warmup_bars,
                breakout_buffer=breakout_buffer,
                min_entry_volume=args.min_entry_volume,
                entry_slippage_pct=args.entry_slippage_pct,
                exit_slippage_pct=args.exit_slippage_pct,
            )
            if replay.get("status") == "ok" and max_premium > 0 and float(replay["premium"]) > max_premium:
                replay = {"status": "skipped", "reason": f"premium exceeds cap {max_premium:.0f}"}
            results.append({
                "day": day,
                "symbol": row["symbol"],
                "option_right": row["option_right"],
                "setup_score": row["setup_score"],
                "setup_reasons": row["setup_reasons"],
                "bias": bias,
                "bias_confidence": bias_conf,
                "bias_reasons": bias_reasons,
                **replay,
            })

    ok = [r for r in results if r.get("status") == "ok"]
    wins = [r for r in ok if r["pnl_dollars"] > 0]
    losses = [r for r in ok if r["pnl_dollars"] < 0]
    gross_premium = round(sum(r["premium"] for r in ok), 2)
    net_pnl = round(sum(r["pnl_dollars"] for r in ok), 2)
    return {
        "max_risk_pct": max_risk_pct,
        "max_premium": max_premium,
        "warmup_bars": warmup_bars,
        "breakout_buffer": breakout_buffer,
        "max_trades_per_day": max_trades_per_day,
        "trades_taken": len(ok),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(ok), 4) if ok else 0.0,
        "gross_premium": gross_premium,
        "net_pnl_dollars": net_pnl,
        "roi_on_premium": round((net_pnl / gross_premium) * 100, 2) if gross_premium > 0 else 0.0,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Sweep walk-forward config settings")
    parser.add_argument("--client-id", type=int, default=1)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7497)
    parser.add_argument("--call-report", required=True)
    parser.add_argument("--put-report", required=True)
    parser.add_argument("--symbols", default="SPY,QQQ,IWM")
    parser.add_argument("--max-trades-per-day", type=int, default=2)
    parser.add_argument("--priority-mode", choices=["standard", "qqq_first"], default="qqq_first")
    parser.add_argument("--intraday-duration", default="10 D")
    parser.add_argument("--account-value", type=float, default=30000.0)
    parser.add_argument("--entry-slippage-pct", type=float, default=0.02)
    parser.add_argument("--exit-slippage-pct", type=float, default=0.02)
    parser.add_argument("--min-entry-volume", type=float, default=5.0)
    parser.add_argument("--risk-grid", default="0.01,0.02,0.03,0.05,0.08,0.10")
    parser.add_argument("--premium-grid", default="500,750,1000,1500,2000,2400")
    parser.add_argument("--warmup-grid", default="3,6")
    parser.add_argument("--buffer-grid", default="0.0")
    parser.add_argument("--trades-grid", default="1,2")
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    started = datetime.now()
    risks = [float(item.strip()) for item in args.risk_grid.split(",") if item.strip()]
    premiums = [float(item.strip()) for item in args.premium_grid.split(",") if item.strip()]
    warmups = [int(item.strip()) for item in args.warmup_grid.split(",") if item.strip()]
    buffers = [float(item.strip()) for item in args.buffer_grid.split(",") if item.strip()]
    trade_counts = [int(item.strip()) for item in args.trades_grid.split(",") if item.strip()]

    dataset, session_days = _prefetch_dataset(args)
    cases = []
    for max_risk_pct in risks:
        for max_premium in premiums:
            for warmup_bars in warmups:
                for breakout_buffer in buffers:
                    for max_trades_per_day in trade_counts:
                        cases.append(
                            _run_case(
                                dataset,
                                session_days,
                                max_risk_pct=max_risk_pct,
                                max_premium=max_premium,
                                warmup_bars=warmup_bars,
                                breakout_buffer=breakout_buffer,
                                max_trades_per_day=max_trades_per_day,
                                args=args,
                            )
                        )

    cases.sort(key=lambda row: (row["net_pnl_dollars"], row["win_rate"], row["trades_taken"]), reverse=True)
    payload = {
        "summary": {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "account_value": args.account_value,
            "symbols": args.symbols,
            "cases": len(cases),
        },
        "results": cases,
    }
    out = Path(args.output_dir) / f"walkforward_config_sweep_{started.strftime('%Y%m%d_%H%M%S_%f')}.json"
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Config sweep saved to {out}")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    from datetime import date

    main()
