"""
Pick the stronger direction per symbol from call/put probe reports and replay it.

Usage:
    venv/bin/python scripts/run_mock_best_path_e2e.py --client-id 1 \
      --call-report logs/ibkr_option_history_probe_...json \
      --put-report logs/ibkr_option_history_probe_...json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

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


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _latest_report(pattern: str) -> Path:
    matches = sorted(Path("logs").glob(pattern))
    if not matches:
        raise FileNotFoundError(f"No reports found for {pattern}")
    return matches[-1]


def _score_setup(ib: IB, row: dict) -> tuple[float, list[str]]:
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
    sma20 = sum(closes[-20:]) / 20
    sma50 = sum(closes[-50:]) / 50
    ret5 = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
    high20 = max(closes[-20:])
    low20 = min(closes[-20:])
    score = 0.0
    reasons: list[str] = []
    if row["option_right"] == "C":
        if last > sma20:
            score += 0.35; reasons.append("above 20d")
        if sma20 > sma50:
            score += 0.25; reasons.append("20d > 50d")
        if ret5 > 0.02:
            score += 0.25; reasons.append("positive 5d momentum")
        if last >= high20 * 0.97:
            score += 0.15; reasons.append("near highs")
    else:
        if last < sma20:
            score += 0.35; reasons.append("below 20d")
        if sma20 < sma50:
            score += 0.25; reasons.append("20d < 50d")
        if ret5 < -0.02:
            score += 0.25; reasons.append("negative 5d momentum")
        if last <= low20 * 1.03:
            score += 0.15; reasons.append("near lows")
    return round(score, 4), reasons


def _replay(ib: IB, row: dict) -> dict:
    monitor = MonitoringEngine()
    exits = ExitStrategy()
    option = Contract(conId=int(row["option_conId"]), exchange="SMART", secType="OPT")
    bars = ib.reqHistoricalData(
        option,
        endDateTime="",
        durationStr="5 D",
        barSizeSetting="5 mins",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
        keepUpToDate=False,
    )
    if not bars:
        return {"symbol": row["symbol"], "status": "error", "reason": "no bars", "option_right": row["option_right"]}
    entry_row = _find_confirmed_entry(bars)
    if entry_row is None:
        return {
            "symbol": row["symbol"],
            "localSymbol": row["localSymbol"],
            "option_right": row["option_right"],
            "setup_score": row["setup_score"],
            "setup_reasons": row["setup_reasons"],
            "status": "skipped",
            "reason": "no confirmed intraday entry trigger",
        }
    entry_index, entry = entry_row
    exit_price = float(bars[-1].close)
    exit_reason = "session_close"
    bars_held = len(bars) - entry_index - 1
    for i, bar in enumerate(bars[entry_index + 1 :], start=1):
        snap = monitor.build_snapshot(
            trade_id=1,
            ticker=row["symbol"],
            option_type=OptionType.CALL if row["option_right"] == "C" else OptionType.PUT,
            expiry=datetime.strptime(row["expiry"], "%Y%m%d").date(),
            strike=float(row["strike"]),
            contracts=1,
            entry_price=entry,
            current_price=float(bar.close),
            underlying_price=float(row["underlying_close"]),
            quote_time=bar.date,
            bid=float(bar.close),
            ask=float(bar.close),
        )
        decision = exits.decide(snap)
        if decision.action == "exit":
            exit_price = float(bar.close)
            exit_reason = decision.reason
            bars_held = i
            break
    pnl = round(((exit_price / entry) - 1.0) * 100, 2) if entry > 0 else 0.0
    return {
        "symbol": row["symbol"],
        "localSymbol": row["localSymbol"],
        "option_right": row["option_right"],
        "setup_score": row["setup_score"],
        "setup_reasons": row["setup_reasons"],
        "entry_price": entry,
        "entry_bar_index": entry_index,
        "exit_price": exit_price,
        "final_pnl_pct": pnl,
        "exit_reason": exit_reason,
        "bars_replayed": len(bars),
        "bars_held": bars_held,
        "status": "ok",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay best direction per symbol from call/put probe reports")
    parser.add_argument("--client-id", type=int, default=1)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7497)
    parser.add_argument("--call-report")
    parser.add_argument("--put-report")
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    call_report = Path(args.call_report) if args.call_report else _latest_report("ibkr_option_history_probe_*_*.json")
    # default put report is latest with right P: caller should pass it explicitly if ambiguous
    if args.put_report:
        put_report = Path(args.put_report)
    else:
        raise SystemExit("--put-report is required to compare both paths")

    call_payload = _load(call_report)
    put_payload = _load(put_report)
    call_rows = {row["symbol"]: row for row in call_payload["results"] if row.get("status") == "ok"}
    put_rows = {row["symbol"]: row for row in put_payload["results"] if row.get("status") == "ok"}
    symbols = sorted(set(call_rows) | set(put_rows))

    ib = IB()
    started = datetime.now()
    chosen: list[dict] = []
    results: list[dict] = []
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        for symbol in symbols:
            candidates = []
            if symbol in call_rows:
                score, reasons = _score_setup(ib, call_rows[symbol])
                candidates.append({**call_rows[symbol], "setup_score": score, "setup_reasons": reasons})
            if symbol in put_rows:
                score, reasons = _score_setup(ib, put_rows[symbol])
                candidates.append({**put_rows[symbol], "setup_score": score, "setup_reasons": reasons})
            candidates = [row for row in candidates if row["setup_score"] >= 0.55]
            if not candidates:
                results.append({"symbol": symbol, "status": "skipped", "reason": "no direction met setup threshold"})
                continue
            best = max(candidates, key=lambda row: row["setup_score"])
            chosen.append(best)
            results.append(_replay(ib, best))
    finally:
        if ib.isConnected():
            ib.disconnect()

    ok = [row for row in results if row.get("status") == "ok"]
    wins = [row for row in ok if row["final_pnl_pct"] > 0]
    losses = [row for row in ok if row["final_pnl_pct"] < 0]
    payload = {
        "summary": {
            "symbols_considered": len(symbols),
            "trades_taken": len(ok),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(ok), 4) if ok else 0.0,
            "average_pnl_pct": round(sum(row["final_pnl_pct"] for row in ok) / len(ok), 2) if ok else 0.0,
            "net_pnl_pct_sum": round(sum(row["final_pnl_pct"] for row in ok), 2),
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "call_report": str(call_report),
            "put_report": str(put_report),
        },
        "chosen_contracts": chosen,
        "results": results,
    }
    out = Path(args.output_dir) / f"mock_best_path_e2e_{started.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Best-path E2E saved to {out}")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
