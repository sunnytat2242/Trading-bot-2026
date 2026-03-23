"""
Replay a mocked portfolio-style options workflow from the latest IBKR probe report.

Usage:
    venv/bin/python scripts/run_mock_portfolio_e2e.py --client-id 1

This script replays every passing contract from the latest
ibkr_option_history_probe report and summarizes:
    - direction
    - entry/exit
    - win/loss
    - exit reason
    - portfolio totals
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import nest_asyncio
from ib_insync import Contract, IB

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from engines.options.exits import ExitStrategy
from engines.options.models import OptionType
from engines.options.monitoring import MonitoringEngine


def _find_confirmed_entry(
    bars: list,
    *,
    warmup_bars: int = 6,
    breakout_buffer: float = 0.01,
) -> tuple[int, float] | None:
    if len(bars) <= warmup_bars:
        return None
    opening_range_high = max(float(bar.close) for bar in bars[:warmup_bars])
    for idx in range(warmup_bars, len(bars)):
        close = float(bars[idx].close)
        if close >= opening_range_high * (1.0 + breakout_buffer):
            return idx, close
    return None


def _latest_probe_report(log_dir: Path) -> Path:
    candidates = sorted(log_dir.glob("ibkr_option_history_probe_*.json"))
    if not candidates:
        raise FileNotFoundError("No ibkr_option_history_probe_*.json reports found in logs/")
    return candidates[-1]


def _load_payload(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _contract_from_probe(row: dict[str, Any]) -> Contract:
    return Contract(conId=int(row["option_conId"]), exchange="SMART", secType="OPT")


def _score_underlying_setup(ib: IB, row: dict[str, Any]) -> tuple[float, list[str]]:
    stock = Contract(conId=int(row["stock_conId"]), exchange="SMART", secType="STK")
    bars = ib.reqHistoricalData(
        stock,
        endDateTime="",
        durationStr="90 D",
        barSizeSetting="1 day",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
        keepUpToDate=False,
    )
    if len(bars) < 50:
        return 0.0, ["insufficient stock trend history"]

    closes = [float(bar.close) for bar in bars]
    last = closes[-1]
    sma_20 = sum(closes[-20:]) / 20
    sma_50 = sum(closes[-50:]) / 50
    five_day_return = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
    twenty_day_high = max(closes[-20:])
    twenty_day_low = min(closes[-20:])

    score = 0.0
    reasons: list[str] = []
    if row.get("option_right") == "P":
        if last < sma_20:
            score += 0.35
            reasons.append("below 20-day trend")
        if sma_20 < sma_50:
            score += 0.25
            reasons.append("20-day trend below 50-day trend")
        if five_day_return < -0.02:
            score += 0.25
            reasons.append("negative 5-day momentum")
        if last <= twenty_day_low * 1.03:
            score += 0.15
            reasons.append("near recent lows")
    else:
        if last > sma_20:
            score += 0.35
            reasons.append("above 20-day trend")
        if sma_20 > sma_50:
            score += 0.25
            reasons.append("20-day trend above 50-day trend")
        if five_day_return > 0.02:
            score += 0.25
            reasons.append("positive 5-day momentum")
        if last >= twenty_day_high * 0.97:
            score += 0.15
            reasons.append("near recent highs")
    return round(score, 4), reasons


def _replay_candidate(ib: IB, row: dict[str, Any]) -> dict[str, Any]:
    monitor = MonitoringEngine()
    exits = ExitStrategy()
    setup_score, setup_reasons = _score_underlying_setup(ib, row)
    if setup_score < 0.55:
        return {
            "symbol": row["symbol"],
            "localSymbol": row["localSymbol"],
            "status": "skipped",
            "reason": "underlying setup did not confirm the long-call thesis",
            "setup_score": setup_score,
            "setup_reasons": setup_reasons,
        }

    bars = ib.reqHistoricalData(
        _contract_from_probe(row),
        endDateTime="",
        durationStr="5 D",
        barSizeSetting="5 mins",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
        keepUpToDate=False,
    )
    if not bars:
        return {
            "symbol": row["symbol"],
            "localSymbol": row["localSymbol"],
            "status": "error",
            "reason": "no historical bars returned during replay",
        }

    entry_row = _find_confirmed_entry(bars)
    if entry_row is None:
        return {
            "symbol": row["symbol"],
            "localSymbol": row["localSymbol"],
            "status": "skipped",
            "reason": "no confirmed intraday entry trigger",
            "setup_score": setup_score,
            "setup_reasons": setup_reasons,
        }
    entry_index, entry_price = entry_row

    closes = [float(bar.close) for bar in bars if float(bar.close) > 0]
    direction_return = ((closes[-1] / closes[0]) - 1.0) if len(closes) >= 2 else 0.0
    direction = "bullish" if direction_return >= 0 else "bearish"
    direction_confidence = round(min(1.0, abs(direction_return) * 2.5 + 0.35), 2)

    exit_price = float(bars[-1].close)
    exit_reason = "session_close"
    exit_time = str(bars[-1].date)
    bars_held = len(bars) - entry_index - 1

    for index, bar in enumerate(bars[entry_index + 1 :], start=1):
        snapshot = monitor.build_snapshot(
            trade_id=1,
            ticker=row["symbol"],
            option_type=OptionType.CALL if row["option_right"] == "C" else OptionType.PUT,
            expiry=datetime.strptime(row["expiry"], "%Y%m%d").date(),
            strike=float(row["strike"]),
            contracts=1,
            entry_price=entry_price,
            current_price=float(bar.close),
            underlying_price=float(row["underlying_close"]),
            quote_time=bar.date,
            bid=float(bar.close),
            ask=float(bar.close),
        )
        decision = exits.decide(snapshot)
        if decision.action == "exit":
            exit_price = float(bar.close)
            exit_reason = decision.reason
            exit_time = str(bar.date)
            bars_held = index
            break

    pnl_pct = round(((exit_price / entry_price) - 1.0) * 100, 2) if entry_price > 0 else 0.0
    return {
        "symbol": row["symbol"],
        "localSymbol": row["localSymbol"],
        "status": "ok",
        "setup_score": setup_score,
        "setup_reasons": setup_reasons,
        "direction": direction,
        "direction_confidence": direction_confidence,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "final_pnl_pct": pnl_pct,
        "exit_reason": exit_reason,
        "bars_replayed": len(bars),
        "bars_held": bars_held,
        "entry_bar_index": entry_index,
        "entry_time": str(bars[entry_index].date),
        "exit_time": exit_time,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay all passing IBKR probe contracts as a mocked portfolio session")
    parser.add_argument("--client-id", type=int, default=1, help="IBKR client id")
    parser.add_argument("--host", default="127.0.0.1", help="IBKR host")
    parser.add_argument("--port", type=int, default=7497, help="IBKR port")
    parser.add_argument("--report", help="Path to a prior ibkr_option_history_probe JSON report")
    parser.add_argument("--output-dir", default="logs", help="Directory for replay reports")
    args = parser.parse_args()

    log_dir = Path(args.output_dir)
    report_path = Path(args.report) if args.report else _latest_probe_report(log_dir)
    probe_payload = _load_payload(report_path)
    candidates = [row for row in probe_payload["results"] if row.get("status") == "ok"]
    if not candidates:
        raise SystemExit("No passing contracts found in probe report")

    ib = IB()
    started_at = datetime.now()
    results: list[dict[str, Any]] = []
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        for row in candidates:
            results.append(_replay_candidate(ib, row))
    finally:
        if ib.isConnected():
            ib.disconnect()

    ok = [row for row in results if row.get("status") == "ok"]
    skipped = [row for row in results if row.get("status") == "skipped"]
    wins = [row for row in ok if float(row["final_pnl_pct"]) > 0]
    losses = [row for row in ok if float(row["final_pnl_pct"]) < 0]
    flat = [row for row in ok if float(row["final_pnl_pct"]) == 0]

    payload = {
        "summary": {
            "probe_report": str(report_path),
            "symbols_replayed": len(candidates),
            "successful_replays": len(ok),
            "skipped": len(skipped),
            "wins": len(wins),
            "losses": len(losses),
            "flat": len(flat),
            "win_rate": round(len(wins) / len(ok), 4) if ok else 0.0,
            "average_pnl_pct": round(sum(float(row["final_pnl_pct"]) for row in ok) / len(ok), 2) if ok else 0.0,
            "net_pnl_pct_sum": round(sum(float(row["final_pnl_pct"]) for row in ok), 2),
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now().isoformat(),
        },
        "results": results,
        "probe_success_rate": probe_payload["summary"],
    }

    output_path = log_dir / f"mock_portfolio_e2e_{started_at.strftime('%Y%m%d_%H%M%S')}.json"
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(f"Mock portfolio E2E saved to {output_path}")
    print(
        f"Replayed {len(candidates)} symbols | traded={len(ok)} skipped={len(skipped)} "
        f"wins={len(wins)} losses={len(losses)} avg_pnl_pct={payload['summary']['average_pnl_pct']}"
    )
    for row in ok:
        print(
            f"{row['symbol']}: pnl={row['final_pnl_pct']}% "
            f"exit={row['exit_reason']} contract={row['localSymbol']}"
        )
    for row in skipped:
        print(f"SKIP {row['symbol']}: {row['reason']} setup_score={row['setup_score']}")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
