from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from statistics import mean
from typing import Any

SEMI_BULLISH = {"AMD", "INTC", "MU", "NVDA", "SOXL"}
SEMI_INVERSE_BULLISH = {"SOXS"}
SEMI_ALL = SEMI_BULLISH | SEMI_INVERSE_BULLISH

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        if isinstance(value, float) and value != value:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _side_return(row: dict[str, str], column: str) -> float | None:
    raw = _safe_float(row.get(column))
    if raw is None:
        return None
    side = str(row.get("side") or "").upper()
    return raw if side == "CALL" else -raw


@dataclass(slots=True)
class NearMissShadowTrade:
    timestamp: str
    symbol: str
    side: str
    reason_family: str
    rv_actual: float
    break_distance_actual: float
    intraday_chg_actual: float
    near_miss_score: float
    fwd_15m_side_return: float | None
    fwd_30m_side_return: float | None
    decision: str
    reason: str


@dataclass(slots=True)
class LogQuote:
    timestamp: str
    symbol: str
    right: str
    strike: float
    expiry: str
    bid: float
    ask: float
    mid: float
    dte: int


@dataclass(slots=True)
class LogFill:
    timestamp: str
    trade_id: int
    symbol: str
    quantity: int
    fill_price: float


SELECTED_RE = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ .*"
    r"Selected live contract (?P<symbol>[A-Z]+) (?P<right>call|put) "
    r"(?P<strike>\d+(?:\.\d+)?) exp=(?P<expiry>\d{4}-\d{2}-\d{2}) "
    r"bid=(?P<bid>\d+(?:\.\d+)?) ask=(?P<ask>\d+(?:\.\d+)?) dte=(?P<dte>\d+)"
)
FILL_RE = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ .*"
    r"Option entry filled(?: after passive->market retry)?: "
    r"(?P<symbol>[A-Z]+) (?P<qty>\d+)x @ \$(?P<price>\d+(?:\.\d+)?).*trade_id=(?P<trade_id>\d+)"
)


def load_near_miss_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def reason_family(row: dict[str, str]) -> str:
    return str(row.get("reject_reason") or "").split(":", 1)[0].strip()


def is_semiconductor_bullish_proxy(row: dict[str, str]) -> bool:
    symbol = str(row.get("symbol") or "").upper()
    side = str(row.get("side") or "").upper()
    return (symbol in SEMI_BULLISH and side == "CALL") or (
        symbol in SEMI_INVERSE_BULLISH and side == "PUT"
    )


def early_sector_decision(row: dict[str, str]) -> tuple[str, str]:
    """Approximate the proposed lane using only fields available in near-miss rows."""
    symbol = str(row.get("symbol") or "").upper()
    side = str(row.get("side") or "").upper()
    rv = _safe_float(row.get("rv_actual")) or 0.0
    break_distance = _safe_float(row.get("break_distance_actual")) or 0.0
    intraday = _safe_float(row.get("intraday_chg_actual")) or 0.0
    adv20 = _safe_float(row.get("avg_dollar_volume_20"))

    if not is_semiconductor_bullish_proxy(row):
        return "skip", "not semiconductor bullish proxy"
    if adv20 is not None and adv20 < 100_000_000:
        return "skip", "liquidity below $100M ADV20"
    if rv < 1.2:
        return "skip", "rv < 1.2x"
    if symbol in SEMI_BULLISH and side == "CALL":
        if break_distance < -0.05:
            return "watch_only", "too far below 20d high for early entry"
        if break_distance > 0.03:
            return "watch_only", "already extended above 20d high"
        if intraday < -0.003:
            return "watch_only", "adverse intraday move"
        return "candidate", "semi CALL near breakout with RVOL"
    if symbol in SEMI_INVERSE_BULLISH and side == "PUT":
        if rv >= 25 and intraday <= 0.003 and break_distance >= -0.03:
            return "candidate", "inverse semi ETF PUT with extreme RVOL"
        return "watch_only", "inverse ETF did not meet extreme-flow rule"
    return "skip", "unsupported side"


def simulate_near_miss(rows: list[dict[str, str]], *, limit: int) -> list[NearMissShadowTrade]:
    candidates: list[NearMissShadowTrade] = []
    seen_events: set[tuple[str, str, str]] = set()
    sorted_rows = sorted(rows, key=lambda row: row.get("timestamp") or "")
    for row in sorted_rows:
        if not is_semiconductor_bullish_proxy(row):
            continue
        ts = row.get("timestamp") or ""
        event_key = (
            ts[:10],
            str(row.get("symbol") or "").upper(),
            str(row.get("side") or "").upper(),
        )
        decision, reason = early_sector_decision(row)
        if decision != "candidate":
            continue
        if event_key in seen_events:
            continue
        seen_events.add(event_key)
        candidates.append(
            NearMissShadowTrade(
                timestamp=ts,
                symbol=str(row.get("symbol") or "").upper(),
                side=str(row.get("side") or "").upper(),
                reason_family=reason_family(row),
                rv_actual=round(_safe_float(row.get("rv_actual")) or 0.0, 4),
                break_distance_actual=round(
                    _safe_float(row.get("break_distance_actual")) or 0.0, 4
                ),
                intraday_chg_actual=round(_safe_float(row.get("intraday_chg_actual")) or 0.0, 4),
                near_miss_score=round(_safe_float(row.get("near_miss_score")) or 0.0, 4),
                fwd_15m_side_return=_side_return(row, "fwd_15m_return"),
                fwd_30m_side_return=_side_return(row, "fwd_30m_return"),
                decision=decision,
                reason=reason,
            )
        )
        if len(candidates) >= limit:
            break
    return candidates


def parse_logs(paths: list[Path]) -> tuple[list[LogQuote], list[LogFill]]:
    quotes: list[LogQuote] = []
    fills: list[LogFill] = []
    for path in paths:
        if not path.exists():
            continue
        with path.open(errors="ignore") as handle:
            for line in handle:
                selected = SELECTED_RE.search(line)
                if selected:
                    bid = float(selected.group("bid"))
                    ask = float(selected.group("ask"))
                    quotes.append(
                        LogQuote(
                            timestamp=selected.group("ts"),
                            symbol=selected.group("symbol"),
                            right=selected.group("right"),
                            strike=float(selected.group("strike")),
                            expiry=selected.group("expiry"),
                            bid=bid,
                            ask=ask,
                            mid=round((bid + ask) / 2.0, 4),
                            dte=int(selected.group("dte")),
                        )
                    )
                fill = FILL_RE.search(line)
                if fill:
                    fills.append(
                        LogFill(
                            timestamp=fill.group("ts"),
                            trade_id=int(fill.group("trade_id")),
                            symbol=fill.group("symbol"),
                            quantity=int(fill.group("qty")),
                            fill_price=float(fill.group("price")),
                        )
                    )
    return quotes, fills


def summarize_log_timing(quotes: list[LogQuote], fills: list[LogFill]) -> dict[str, Any]:
    symbols = {"AMD", "INTC", "SOXL"}
    by_day_symbol: dict[tuple[str, str], list[LogQuote]] = defaultdict(list)
    for quote in quotes:
        if quote.symbol in symbols and quote.right == "call":
            by_day_symbol[(quote.timestamp[:10], quote.symbol)].append(quote)

    fills_by_day_symbol: dict[tuple[str, str], list[LogFill]] = defaultdict(list)
    for fill in fills:
        if fill.symbol in symbols:
            fills_by_day_symbol[(fill.timestamp[:10], fill.symbol)].append(fill)

    rows: list[dict[str, Any]] = []
    for key in sorted(by_day_symbol):
        day, symbol = key
        day_quotes = sorted(by_day_symbol[key], key=lambda q: q.timestamp)
        first_quote = day_quotes[0]
        first_fill = sorted(fills_by_day_symbol.get(key, []), key=lambda f: f.timestamp)
        fill = first_fill[0] if first_fill else None
        rows.append(
            {
                "date": day,
                "symbol": symbol,
                "first_seen": first_quote.timestamp,
                "first_seen_contract": f"{symbol} {first_quote.expiry} {first_quote.strike:g}C",
                "first_seen_mid": first_quote.mid,
                "first_fill": fill.timestamp if fill else None,
                "fill_price": fill.fill_price if fill else None,
                "quote_count": len(day_quotes),
                "fill_vs_first_seen_mid_pct": (
                    round((fill.fill_price / first_quote.mid - 1.0) * 100, 2)
                    if fill and first_quote.mid > 0
                    else None
                ),
            }
        )
    return {"timing_rows": rows}


def summarize_near_miss(trades: list[NearMissShadowTrade]) -> dict[str, Any]:
    covered_30m = [t for t in trades if t.fwd_30m_side_return is not None]
    covered_15m = [t for t in trades if t.fwd_15m_side_return is not None]
    return {
        "candidate_count": len(trades),
        "by_symbol": dict(Counter(t.symbol for t in trades)),
        "covered_15m": len(covered_15m),
        "covered_30m": len(covered_30m),
        "win_rate_15m": (
            sum(1 for t in covered_15m if (t.fwd_15m_side_return or 0.0) > 0) / len(covered_15m)
            if covered_15m
            else None
        ),
        "win_rate_30m": (
            sum(1 for t in covered_30m if (t.fwd_30m_side_return or 0.0) > 0) / len(covered_30m)
            if covered_30m
            else None
        ),
        "avg_15m_side_return": (
            mean([t.fwd_15m_side_return for t in covered_15m if t.fwd_15m_side_return is not None])
            if covered_15m
            else None
        ),
        "avg_30m_side_return": (
            mean([t.fwd_30m_side_return for t in covered_30m if t.fwd_30m_side_return is not None])
            if covered_30m
            else None
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Offline shadow simulation for the proposed early-sector-momentum lane."
    )
    parser.add_argument("--near-miss", default="logs/near_miss_rejections.csv")
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--output", default="data/analysis/early_sector_momentum_sim_20260425.json")
    parser.add_argument(
        "--logs",
        nargs="*",
        default=["logs/run_paper.log", "logs/run_paper.log.1"],
    )
    args = parser.parse_args()

    near_miss_rows = load_near_miss_rows(PROJECT_ROOT / args.near_miss)
    shadow_trades = simulate_near_miss(near_miss_rows, limit=args.limit)
    quotes, fills = parse_logs([PROJECT_ROOT / item for item in args.logs])

    report = {
        "assumptions": {
            "scope": "semiconductor bullish proxy only",
            "orb": "proxied by near-miss timestamp / live log first approved quote; not full bar-by-bar ORB replay",
            "sector_heat": "assumed hot when multiple semi proxies fire with elevated RVOL in the local artifacts",
            "execution": "no order simulation; reports first available selected option quote and forward-return proxies",
        },
        "near_miss_summary": summarize_near_miss(shadow_trades),
        "near_miss_shadow_trades": [asdict(trade) for trade in shadow_trades],
        "live_log_summary": summarize_log_timing(quotes, fills),
    }

    output = PROJECT_ROOT / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["near_miss_summary"], indent=2))
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
