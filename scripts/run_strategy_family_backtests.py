from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path


FAMILIES = [
    {
        "name": "etf_bearish_puts_local",
        "description": "ETF downside continuation puts on fixed ETF universe",
        "symbols": "SPY,QQQ,IWM",
        "stock_allowed_directions": "call",
        "etf_allowed_directions": "put",
        "max_trades_per_day": 2,
        "min_option_volume": 100,
        "min_open_interest": 500,
        "min_dte": 20,
        "max_dte": 60,
        "min_abs_delta": 0.25,
        "max_abs_delta": 0.60,
        "target_abs_delta": 0.40,
        "max_premium": 18,
        "hold_days": 5,
        "take_profit_pct": 0.30,
        "stop_loss_pct": 0.20,
        "min_iv_percentile_for_calls": 0.30,
        "max_iv_percentile_for_calls": 1.00,
        "max_iv_percentile_for_puts": 1.00,
        "stock_call_ret5_min": 0.02,
        "stock_put_ret5_max": -0.02,
        "stock_put_low_proximity": 1.015,
        "min_market_bias_count": 1,
        "min_market_bias_ratio": 0.0,
        "min_profitable_symbols": 2,
        "min_trades": 10,
        "max_top_symbol_pnl_share": 0.50,
    },
    {
        "name": "stock_directional_broad",
        "description": "Broad liquid stock directional options on fixed stock universe",
        "symbols": "TSLA,NVDA,AAPL,AMZN,BAC",
        "stock_allowed_directions": "call,put",
        "etf_allowed_directions": "put",
        "max_trades_per_day": 3,
        "min_option_volume": 100,
        "min_open_interest": 500,
        "min_dte": 20,
        "max_dte": 45,
        "min_abs_delta": 0.25,
        "max_abs_delta": 0.50,
        "target_abs_delta": 0.35,
        "max_premium": 15,
        "hold_days": 5,
        "take_profit_pct": 0.25,
        "stop_loss_pct": 0.20,
        "min_iv_percentile_for_calls": 0.30,
        "max_iv_percentile_for_calls": 0.80,
        "max_iv_percentile_for_puts": 1.00,
        "stock_call_ret5_min": 0.02,
        "stock_put_ret5_max": -0.02,
        "stock_put_low_proximity": 1.015,
        "min_market_bias_count": 2,
        "min_market_bias_ratio": 0.40,
        "min_profitable_symbols": 3,
        "min_trades": 20,
        "max_top_symbol_pnl_share": 0.50,
    },
    {
        "name": "stock_calls_tsla_focus",
        "description": "TSLA-only stock call lane for live-paper plumbing and narrow validation",
        "symbols": "TSLA",
        "stock_allowed_directions": "call",
        "etf_allowed_directions": "put",
        "max_trades_per_day": 1,
        "min_option_volume": 100,
        "min_open_interest": 500,
        "min_dte": 20,
        "max_dte": 45,
        "min_abs_delta": 0.25,
        "max_abs_delta": 0.50,
        "target_abs_delta": 0.35,
        "max_premium": 15,
        "hold_days": 4,
        "take_profit_pct": 0.25,
        "stop_loss_pct": 0.20,
        "min_iv_percentile_for_calls": 0.30,
        "max_iv_percentile_for_calls": 0.80,
        "max_iv_percentile_for_puts": 1.00,
        "stock_call_ret5_min": 0.02,
        "stock_put_ret5_max": -0.02,
        "stock_put_low_proximity": 1.015,
        "min_market_bias_count": 1,
        "min_market_bias_ratio": 0.0,
        "min_profitable_symbols": 1,
        "min_trades": 10,
        "max_top_symbol_pnl_share": 1.00,
    },
]


def _latest_report(before: set[str]) -> Path:
    current = {str(p) for p in Path("logs").glob("local_options_daily_backtest_*.json")}
    created = sorted(current - before)
    if not created:
        raise RuntimeError("no backtest report created")
    return Path(created[-1])


def _top_symbol_share(summary: dict) -> float:
    by_symbol = summary.get("by_symbol", {})
    total = float(summary.get("net_pnl_dollars", 0.0))
    if not by_symbol or total == 0:
        return 0.0
    top = max(abs(float(v.get("net_pnl_dollars", 0.0))) for v in by_symbol.values())
    return round(top / abs(total), 4)


def _profitable_symbols(summary: dict) -> int:
    return sum(1 for v in summary.get("by_symbol", {}).values() if float(v.get("net_pnl_dollars", 0.0)) > 0)


def _evaluate_family(summary: dict, family: dict) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if summary.get("missing_symbols"):
        reasons.append(f"missing symbols: {','.join(summary['missing_symbols'])}")
    if summary.get("trades_taken", 0) < family["min_trades"]:
        reasons.append(f"too few trades ({summary.get('trades_taken', 0)} < {family['min_trades']})")
    if _profitable_symbols(summary) < family["min_profitable_symbols"]:
        reasons.append(
            f"too few profitable symbols ({_profitable_symbols(summary)} < {family['min_profitable_symbols']})"
        )
    if summary.get("net_pnl_dollars", 0) <= 0:
        reasons.append("non-positive net pnl")
    top_share = _top_symbol_share(summary)
    if top_share > family["max_top_symbol_pnl_share"]:
        reasons.append(
            f"pnl too concentrated in top symbol ({top_share:.2%} > {family['max_top_symbol_pnl_share']:.2%})"
        )
    return ("pass" if not reasons else "fail"), reasons


def main() -> None:
    parser = argparse.ArgumentParser(description="Run strategy-family backtests with explicit pass/fail rules")
    parser.add_argument("--start-date", default="2022-01-01")
    parser.add_argument("--end-date", default="2025-12-31")
    parser.add_argument("--account-value", type=float, default=30000.0)
    parser.add_argument("--max-risk-pct", type=float, default=0.01)
    parser.add_argument("--slippage-per-contract", type=float, default=0.05)
    parser.add_argument("--commission-per-contract", type=float, default=0.65)
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    started = datetime.now()
    results = []
    for family in FAMILIES:
        before = {str(p) for p in Path(args.output_dir).glob("local_options_daily_backtest_*.json")}
        cmd = [
            "venv/bin/python",
            "scripts/run_local_options_daily_backtest.py",
            "--symbols", family["symbols"].lower(),
            "--start-date", args.start_date,
            "--end-date", args.end_date,
            "--min-option-volume", str(family["min_option_volume"]),
            "--min-open-interest", str(family["min_open_interest"]),
            "--min-dte", str(family["min_dte"]),
            "--max-dte", str(family["max_dte"]),
            "--min-abs-delta", str(family["min_abs_delta"]),
            "--max-abs-delta", str(family["max_abs_delta"]),
            "--target-abs-delta", str(family["target_abs_delta"]),
            "--max-premium", str(family["max_premium"]),
            "--hold-days", str(family["hold_days"]),
            "--take-profit-pct", str(family["take_profit_pct"]),
            "--stop-loss-pct", str(family["stop_loss_pct"]),
            "--max-trades-per-day", str(family["max_trades_per_day"]),
            "--etf-symbols", "spy,qqq,iwm",
            "--stock-allowed-directions", family["stock_allowed_directions"],
            "--etf-allowed-directions", family["etf_allowed_directions"],
            "--account-value", str(args.account_value),
            "--max-risk-pct", str(args.max_risk_pct),
            "--min-iv-percentile-for-calls", str(family["min_iv_percentile_for_calls"]),
            "--max-iv-percentile-for-calls", str(family["max_iv_percentile_for_calls"]),
            "--max-iv-percentile-for-puts", str(family["max_iv_percentile_for_puts"]),
            "--stock-call-ret5-min", str(family["stock_call_ret5_min"]),
            "--stock-put-ret5-max", str(family["stock_put_ret5_max"]),
            "--stock-put-low-proximity", str(family["stock_put_low_proximity"]),
            "--min-market-bias-count", str(family["min_market_bias_count"]),
            "--min-market-bias-ratio", str(family["min_market_bias_ratio"]),
            "--slippage-per-contract", str(args.slippage_per_contract),
            "--commission-per-contract", str(args.commission_per_contract),
        ]
        subprocess.run(cmd, check=True)
        report = _latest_report(before)
        payload = json.loads(report.read_text(encoding="utf-8"))
        summary = payload["summary"]
        status, reasons = _evaluate_family(summary, family)
        results.append(
            {
                "family": family["name"],
                "description": family["description"],
                "status": status,
                "reasons": reasons,
                "report": str(report),
                "trades_taken": summary["trades_taken"],
                "net_pnl_dollars": summary["net_pnl_dollars"],
                "roi_on_premium": summary["roi_on_premium"],
                "profitable_symbols": _profitable_symbols(summary),
                "top_symbol_pnl_share": _top_symbol_share(summary),
                "missing_symbols": summary.get("missing_symbols", []),
            }
        )

    out = Path(args.output_dir) / f"strategy_family_backtests_{started.strftime('%Y%m%d_%H%M%S_%f')}.json"
    out.write_text(
        json.dumps(
            {
                "summary": {
                    "started_at": started.isoformat(),
                    "finished_at": datetime.now().isoformat(),
                    "families": len(results),
                },
                "results": results,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Strategy family batch saved to {out}")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
