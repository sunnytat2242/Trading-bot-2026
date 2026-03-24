"""
Stress-test the current options flow as independent trading days.

Usage:
    venv/bin/python scripts/run_intraday_day_stress.py \
      --client-id 1 \
      --best-path-report logs/mock_best_path_e2e_20260320_232227.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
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


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _group_bars_by_day(bars: list) -> dict[str, list]:
    grouped: dict[str, list] = defaultdict(list)
    for bar in bars:
        grouped[str(bar.date.date())].append(bar)
    return dict(grouped)


def _find_confirmed_entry(day_bars: list, *, warmup_bars: int = 6, breakout_buffer: float = 0.01) -> tuple[int, float] | None:
    if len(day_bars) <= warmup_bars:
        return None
    opening_range_high = max(float(bar.close) for bar in day_bars[:warmup_bars])
    for idx in range(warmup_bars, len(day_bars)):
        close = float(day_bars[idx].close)
        if close >= opening_range_high * (1.0 + breakout_buffer):
            return idx, close
    return None


def _replay_day(row: dict[str, Any], day: str, day_bars: list) -> dict[str, Any]:
    monitor = MonitoringEngine()
    exits = ExitStrategy()

    entry_row = _find_confirmed_entry(day_bars)
    if entry_row is None:
        return {
            "symbol": row["symbol"],
            "day": day,
            "status": "skipped",
            "reason": "no confirmed intraday entry trigger",
            "option_right": row["option_right"],
        }

    entry_index, entry_price = entry_row
    exit_price = float(day_bars[-1].close)
    exit_reason = "session_close"
    bars_held = len(day_bars) - entry_index - 1

    for idx, bar in enumerate(day_bars[entry_index + 1 :], start=1):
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
            bars_held = idx
            break

    pnl_pct = round(((exit_price / entry_price) - 1.0) * 100, 2) if entry_price > 0 else 0.0
    pnl_dollars = round((exit_price - entry_price) * 100, 2)
    premium = round(entry_price * 100, 2)
    return {
        "symbol": row["symbol"],
        "day": day,
        "status": "ok",
        "option_right": row["option_right"],
        "entry_price": round(entry_price, 4),
        "exit_price": round(exit_price, 4),
        "premium": premium,
        "pnl_pct": pnl_pct,
        "pnl_dollars": pnl_dollars,
        "exit_reason": exit_reason,
        "entry_bar_index": entry_index,
        "bars_held": bars_held,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Stress-test the best-path report as independent trading-day sessions")
    parser.add_argument("--client-id", type=int, default=1)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7497)
    parser.add_argument("--best-path-report", required=True)
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    report_path = Path(args.best_path_report)
    payload = _load(report_path)
    rows = payload["chosen_contracts"]

    ib = IB()
    started = datetime.now()
    results: list[dict[str, Any]] = []
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        for row in rows:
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
                results.append({
                    "symbol": row["symbol"],
                    "status": "error",
                    "reason": "no historical bars returned",
                })
                continue
            for day, day_bars in sorted(_group_bars_by_day(bars).items()):
                results.append(_replay_day(row, day, day_bars))
    finally:
        if ib.isConnected():
            ib.disconnect()

    ok = [r for r in results if r.get("status") == "ok"]
    skipped = [r for r in results if r.get("status") == "skipped"]
    wins = [r for r in ok if r["pnl_dollars"] > 0]
    losses = [r for r in ok if r["pnl_dollars"] < 0]

    out_payload = {
        "summary": {
            "report": str(report_path),
            "sessions_total": len(results),
            "sessions_traded": len(ok),
            "sessions_skipped": len(skipped),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(ok), 4) if ok else 0.0,
            "gross_premium": round(sum(r["premium"] for r in ok), 2),
            "net_pnl_dollars": round(sum(r["pnl_dollars"] for r in ok), 2),
            "average_pnl_pct": round(sum(r["pnl_pct"] for r in ok) / len(ok), 2) if ok else 0.0,
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
        },
        "results": results,
    }
    output_path = Path(args.output_dir) / f"intraday_day_stress_{started.strftime('%Y%m%d_%H%M%S')}.json"
    output_path.write_text(json.dumps(out_payload, indent=2) + "\n", encoding="utf-8")
    print(f"Intraday day stress saved to {output_path}")
    print(json.dumps(out_payload, indent=2))


if __name__ == "__main__":
    main()
