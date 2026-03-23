from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path


EXPERIMENTS = [
    {
        "name": "leader_30d_t2",
        "symbols": "SPY,QQQ,IWM",
        "max_trades_per_day": 2,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
    {
        "name": "leader_30d_t3",
        "symbols": "SPY,QQQ,IWM",
        "max_trades_per_day": 3,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
    {
        "name": "leader_30d_t5",
        "symbols": "SPY,QQQ,IWM",
        "max_trades_per_day": 5,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
    {
        "name": "leader_30d_t10",
        "symbols": "SPY,QQQ,IWM",
        "max_trades_per_day": 10,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
    {
        "name": "leader_30d_spy_only",
        "symbols": "SPY",
        "max_trades_per_day": 10,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
    {
        "name": "leader_30d_qqq_iwm",
        "symbols": "QQQ,IWM",
        "max_trades_per_day": 10,
        "intraday_duration": "30 D",
        "max_premium": 1800,
        "max_risk_pct": 0.05,
        "warmup_bars": 2,
        "breakout_buffer": 0.001,
        "min_entry_volume": 5,
    },
]


def _latest_report(before: set[str]) -> Path:
    current = {str(p) for p in Path("logs").glob("walkforward_realistic_stress_*.json")}
    created = sorted(current - before)
    if not created:
        raise RuntimeError("no report created")
    return Path(created[-1])


def main() -> None:
    parser = argparse.ArgumentParser(description="Run weekend options experiment batch")
    parser.add_argument("--call-report", default="logs/ibkr_option_history_probe_20260320_231945.json")
    parser.add_argument("--put-report", default="logs/ibkr_option_history_probe_20260321_002911.json")
    parser.add_argument("--account-value", type=float, default=30000.0)
    parser.add_argument("--entry-slippage-pct", type=float, default=0.02)
    parser.add_argument("--exit-slippage-pct", type=float, default=0.02)
    parser.add_argument("--client-id-start", type=int, default=30)
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    started = datetime.now()
    results = []
    client_id = args.client_id_start
    for experiment in EXPERIMENTS:
        before = {str(p) for p in Path(args.output_dir).glob("walkforward_realistic_stress_*.json")}
        cmd = [
            "venv/bin/python",
            "scripts/run_walkforward_realistic_stress.py",
            "--client-id", str(client_id),
            "--call-report", args.call_report,
            "--put-report", args.put_report,
            "--symbols", experiment["symbols"],
            "--max-trades-per-day", str(experiment["max_trades_per_day"]),
            "--priority-mode", "qqq_first",
            "--intraday-duration", experiment["intraday_duration"],
            "--max-premium", str(experiment["max_premium"]),
            "--account-value", str(args.account_value),
            "--entry-slippage-pct", str(args.entry_slippage_pct),
            "--exit-slippage-pct", str(args.exit_slippage_pct),
            "--min-entry-volume", str(experiment["min_entry_volume"]),
            "--max-risk-pct", str(experiment["max_risk_pct"]),
            "--warmup-bars", str(experiment["warmup_bars"]),
            "--breakout-buffer", str(experiment["breakout_buffer"]),
        ]
        subprocess.run(cmd, check=True)
        report = _latest_report(before)
        payload = json.loads(report.read_text(encoding="utf-8"))
        results.append({
            "name": experiment["name"],
            "report": str(report),
            **payload["summary"],
        })
        client_id += 1

    results.sort(key=lambda row: (row["net_pnl_dollars"], row["win_rate"], row["trades_taken"]), reverse=True)
    out = Path(args.output_dir) / f"weekend_options_experiments_{started.strftime('%Y%m%d_%H%M%S_%f')}.json"
    out.write_text(json.dumps({
        "summary": {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "cases": len(results),
        },
        "results": results,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"Weekend experiment batch saved to {out}")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
