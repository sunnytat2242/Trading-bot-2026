from __future__ import annotations


def summarize_results(results: list[dict]) -> dict[str, dict]:
    summary: dict[str, dict] = {}
    for row in results:
        variant = row["strategy_variant"]
        bucket = summary.setdefault(
            variant,
            {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "net_realized_pnl": 0.0,
                "average_realized_pnl": 0.0,
                "average_peak_capture": 0.0,
            },
        )
        bucket["trades"] += 1
        bucket["net_realized_pnl"] += row["realized_pnl"]
        if row["realized_pnl"] > 0:
            bucket["wins"] += 1
        elif row["realized_pnl"] < 0:
            bucket["losses"] += 1
        bucket["average_peak_capture"] += row["percent_of_peak_captured"]

    for bucket in summary.values():
        trades = max(1, bucket["trades"])
        bucket["average_realized_pnl"] = round(bucket["net_realized_pnl"] / trades, 2)
        bucket["average_peak_capture"] = round(bucket["average_peak_capture"] / trades, 4)
        bucket["win_rate"] = round(bucket["wins"] / trades, 4)
        bucket["net_realized_pnl"] = round(bucket["net_realized_pnl"], 2)

    return dict(sorted(summary.items(), key=lambda item: item[0]))
