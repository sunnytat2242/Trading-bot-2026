"""
Replay a mocked full-session options workflow from IBKR historical bars.

Usage:
    venv/bin/python scripts/run_mock_full_session_e2e.py --client-id 1

Workflow:
    1. Load the latest successful IBKR option-history probe report
    2. Choose the strongest passing contract candidate
    3. Replay its historical bars through monitor/exit logic
    4. Emit an operator-facing stage log and save a JSON report
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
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


def _score_candidate(row: dict[str, Any]) -> float:
    first_close = float(row["first_bar"]["close"])
    last_close = float(row["last_bar"]["close"])
    bars = int(row["bars"])
    return_pct = ((last_close / first_close) - 1.0) if first_close > 0 else -1.0
    liquidity_bonus = min(0.25, bars / 1000.0)
    return return_pct + liquidity_bonus


def _pick_candidate(results: list[dict[str, Any]]) -> dict[str, Any]:
    passing = [row for row in results if row.get("status") == "ok"]
    if not passing:
        raise ValueError("No passing contracts found in probe report")
    return max(passing, key=_score_candidate)


def _load_payload(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _contract_from_probe(row: dict[str, Any]) -> Contract:
    return Contract(
        conId=int(row["option_conId"]),
        exchange="SMART",
        secType="OPT",
    )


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


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay one mocked full-session options workflow from IBKR history")
    parser.add_argument("--client-id", type=int, default=1, help="IBKR client id")
    parser.add_argument("--host", default="127.0.0.1", help="IBKR host")
    parser.add_argument("--port", type=int, default=7497, help="IBKR port")
    parser.add_argument("--report", help="Path to a prior ibkr_option_history_probe JSON report")
    parser.add_argument("--output-dir", default="logs", help="Directory for replay reports")
    args = parser.parse_args()

    log_dir = Path(args.output_dir)
    report_path = Path(args.report) if args.report else _latest_probe_report(log_dir)
    probe_payload = _load_payload(report_path)
    candidate = _pick_candidate(probe_payload["results"])

    ib = IB()
    monitor = MonitoringEngine()
    exits = ExitStrategy()
    stage_log: list[dict[str, Any]] = []
    report_started = datetime.now()

    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        setup_score, setup_reasons = _score_underlying_setup(ib, candidate)
        contract = _contract_from_probe(candidate)
        bars = ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr="5 D",
            barSizeSetting="5 mins",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
            keepUpToDate=False,
        )
    finally:
        if ib.isConnected():
            ib.disconnect()

    if not bars:
        raise SystemExit("No historical bars returned for chosen candidate")

    closes = [float(bar.close) for bar in bars if float(bar.close) > 0]
    direction_return = ((closes[-1] / closes[0]) - 1.0) if len(closes) >= 2 else 0.0
    direction = "bullish" if direction_return >= 0 else "bearish"
    direction_confidence = round(min(1.0, abs(direction_return) * 2.5 + 0.35), 2)

    stage_log.append({
        "stage": "startup",
        "message": "Mock full-session E2E replay started",
    })
    stage_log.append({
        "stage": "direction",
        "message": f"Direction classified as {direction}",
        "confidence": direction_confidence,
        "basis_return_pct": round(direction_return * 100, 2),
    })

    scan_candidates = [row for row in probe_payload["results"] if row.get("status") == "ok"]
    ranked = sorted(
        (
            {
                "symbol": row["symbol"],
                "localSymbol": row["localSymbol"],
                "bars": row["bars"],
                "score": round(_score_candidate(row), 4),
            }
            for row in scan_candidates
        ),
        key=lambda row: row["score"],
        reverse=True,
    )
    stage_log.append({
        "stage": "scan",
        "message": f"Scan found {len(scan_candidates)} viable contracts from historical validation",
        "top_candidates": ranked[:5],
    })

    entry_row = _find_confirmed_entry(bars)
    if entry_row is None:
        raise SystemExit("No confirmed intraday entry trigger for chosen candidate")
    entry_index, entry_price = entry_row
    entry_time = str(bars[entry_index].date)
    stage_log.append({
        "stage": "order_placed",
        "message": f"Selected {candidate['localSymbol']} for replay entry",
        "entry_price": entry_price,
        "entry_time": entry_time,
    })
    stage_log.append({
        "stage": "fill",
        "message": "Replay entry filled after intraday confirmation",
        "entry_price": entry_price,
        "entry_time": entry_time,
        "entry_bar_index": entry_index,
    })

    heartbeat_count = 0
    exit_event: dict[str, Any] | None = None
    for index, bar in enumerate(bars[entry_index + 1 :], start=1):
        snapshot = monitor.build_snapshot(
            trade_id=1,
            ticker=candidate["symbol"],
            option_type=OptionType.CALL if candidate["option_right"] == "C" else OptionType.PUT,
            expiry=datetime.strptime(candidate["expiry"], "%Y%m%d").date(),
            strike=float(candidate["strike"]),
            contracts=1,
            entry_price=entry_price,
            current_price=float(bar.close),
            underlying_price=float(candidate["underlying_close"]),
            quote_time=bar.date,
            bid=float(bar.close),
            ask=float(bar.close),
        )
        decision = exits.decide(snapshot)

        if index % 75 == 0:
            heartbeat_count += 1
            stage_log.append({
                "stage": "heartbeat",
                "message": f"Heartbeat {heartbeat_count}",
                "time": str(bar.date),
                "current_price": float(bar.close),
                "pnl_pct": round(snapshot.unrealized_pnl_pct * 100, 2),
            })

        if decision.action == "exit":
            exit_event = {
                "stage": "exit",
                "message": f"Exit triggered: {decision.reason}",
                "time": str(bar.date),
                "exit_price": float(bar.close),
                "pnl_pct": round(snapshot.unrealized_pnl_pct * 100, 2),
                "bars_held": index,
            }
            stage_log.append(exit_event)
            break

    if exit_event is None:
        final_bar = bars[-1]
        final_pnl_pct = ((float(final_bar.close) / entry_price) - 1.0) * 100 if entry_price > 0 else 0.0
        exit_event = {
            "stage": "exit",
            "message": "No rule-based exit; session closed at final bar",
            "time": str(final_bar.date),
            "exit_price": float(final_bar.close),
            "pnl_pct": round(final_pnl_pct, 2),
            "bars_held": len(bars) - entry_index - 1,
        }
        stage_log.append(exit_event)

    stage_log.append({
        "stage": "shutdown",
        "message": "Mock full-session E2E replay finished",
    })

    payload = {
        "summary": {
            "probe_report": str(report_path),
            "candidate_symbol": candidate["symbol"],
            "candidate_contract": candidate["localSymbol"],
            "option_right": candidate["option_right"],
            "setup_score": setup_score,
            "setup_reasons": setup_reasons,
            "bars_replayed": len(bars),
            "direction": direction,
            "direction_confidence": direction_confidence,
            "entry_price": entry_price,
            "exit_price": exit_event["exit_price"],
            "final_pnl_pct": exit_event["pnl_pct"],
            "exit_reason": exit_event["message"],
            "started_at": report_started.isoformat(),
            "finished_at": datetime.now().isoformat(),
        },
        "stage_log": stage_log,
        "scan_candidates": ranked,
        "probe_success_rate": probe_payload["summary"],
    }

    output_path = log_dir / f"mock_full_session_e2e_{report_started.strftime('%Y%m%d_%H%M%S')}.json"
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(f"Mock full-session E2E saved to {output_path}")
    print(
        f"Candidate: {candidate['localSymbol']} | direction={direction} "
        f"| final_pnl_pct={exit_event['pnl_pct']}"
    )
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
