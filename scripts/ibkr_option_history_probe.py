"""
Probe IBKR historical option-bar availability across multiple underlyings.

Usage:
    venv/bin/python scripts/ibkr_option_history_probe.py
    venv/bin/python scripts/ibkr_option_history_probe.py --client-id 1 --symbols AAPL,MSFT,NVDA

This script:
    1. Connects to local IBKR TWS/Gateway
    2. Resolves each stock's contract and recent close
    3. Scans nearby option expiries/strikes
    4. Picks the first qualified contract with historical option bars
    5. Prints a JSON summary for repeatable regression checks
"""

from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_left
from datetime import date, datetime
from pathlib import Path
from typing import Any

import nest_asyncio
from ib_insync import IB, Option, Stock

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))


DEFAULT_SYMBOLS = [
    "AAPL",
    "MSFT",
    "NVDA",
    "AMD",
    "TSLA",
    "META",
    "AMZN",
    "NFLX",
    "GOOGL",
    "JPM",
]


def _nearest_strikes(strikes: set[float], target: float, count: int) -> list[float]:
    ordered = sorted(float(value) for value in strikes)
    if not ordered:
        return []
    pos = bisect_left(ordered, target)
    chosen: list[float] = []
    left = pos - 1
    right = pos
    while len(chosen) < count and (left >= 0 or right < len(ordered)):
        left_val = ordered[left] if left >= 0 else None
        right_val = ordered[right] if right < len(ordered) else None
        if left_val is None:
            chosen.append(right_val)  # type: ignore[arg-type]
            right += 1
            continue
        if right_val is None:
            chosen.append(left_val)
            left -= 1
            continue
        if abs(right_val - target) < abs(target - left_val):
            chosen.append(right_val)
            right += 1
        else:
            chosen.append(left_val)
            left -= 1
    return chosen


def _candidate_strikes(
    strikes: set[float],
    target: float,
    count: int,
    *,
    right: str,
    strike_mode: str,
) -> list[float]:
    ordered = sorted(float(value) for value in strikes)
    if not ordered:
        return []
    if strike_mode == "nearest":
        return _nearest_strikes(strikes, target, count)

    if right == "P":
        otm = [strike for strike in ordered if strike <= target]
        itm = [strike for strike in ordered if strike >= target]
        primary = list(reversed(otm)) if strike_mode == "otm" else itm
        secondary = itm if strike_mode == "otm" else list(reversed(otm))
    else:
        otm = [strike for strike in ordered if strike >= target]
        itm = [strike for strike in ordered if strike <= target]
        primary = otm if strike_mode == "otm" else list(reversed(itm))
        secondary = list(reversed(itm)) if strike_mode == "otm" else otm

    ranked = primary + secondary
    deduped: list[float] = []
    for strike in ranked:
        if strike not in deduped:
            deduped.append(strike)
        if len(deduped) >= count:
            break
    return deduped


def _candidate_expiries(expirations: set[str], min_dte: int, max_dte: int) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    today = date.today()
    for expiry in sorted(expirations):
        expiry_date = date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]))
        dte = (expiry_date - today).days
        if min_dte <= dte <= max_dte:
            rows.append((expiry, dte))
    return rows


def _fetch_stock_close(ib: IB, symbol: str) -> tuple[Stock | None, float | None]:
    stock = Stock(symbol, "SMART", "USD")
    qualified = ib.qualifyContracts(stock)
    if not qualified:
        return None, None
    stock = qualified[0]
    bars = ib.reqHistoricalData(
        stock,
        endDateTime="",
        durationStr="5 D",
        barSizeSetting="1 day",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
        keepUpToDate=False,
    )
    if not bars:
        return stock, None
    return stock, float(bars[-1].close)


def _probe_symbol(
    ib: IB,
    symbol: str,
    *,
    min_dte: int,
    max_dte: int,
    strike_candidates: int,
    max_expiries: int,
    right: str,
    strike_mode: str,
    min_premium: float | None,
    max_premium: float | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"symbol": symbol, "option_right": right}

    stock, last_close = _fetch_stock_close(ib, symbol)
    if stock is None:
        row["status"] = "error"
        row["reason"] = "stock qualification failed"
        return row
    if last_close is None:
        row["status"] = "error"
        row["reason"] = "no stock bars"
        return row

    row["stock_conId"] = stock.conId
    row["underlying_close"] = round(last_close, 2)

    chains = ib.reqSecDefOptParams(symbol, "", stock.secType, stock.conId)
    if not chains:
        row["status"] = "error"
        row["reason"] = "no option chain"
        return row

    preferred = next((chain for chain in chains if chain.exchange == "SMART"), chains[0])
    expiries = _candidate_expiries(preferred.expirations, min_dte, max_dte)[:max_expiries]
    if not expiries:
        row["status"] = "error"
        row["reason"] = "no expiry in target DTE range"
        return row

    strikes = _candidate_strikes(
        preferred.strikes,
        last_close,
        strike_candidates,
        right=right,
        strike_mode=strike_mode,
    )
    if not strikes:
        row["status"] = "error"
        row["reason"] = "no strikes available"
        return row

    row["exchange"] = preferred.exchange
    row["tradingClass"] = preferred.tradingClass
    row["expiry_candidates"] = [expiry for expiry, _ in expiries]
    row["strike_candidates"] = strikes

    attempts: list[dict[str, Any]] = []
    successes: list[dict[str, Any]] = []

    for expiry, dte in expiries:
        for strike in strikes:
            option = Option(
                symbol,
                expiry,
                strike,
                right,
                "SMART",
                tradingClass=preferred.tradingClass,
            )
            qualified = ib.qualifyContracts(option)
            if not qualified:
                attempts.append({
                    "expiry": expiry,
                    "strike": strike,
                    "status": "qualification_failed",
                })
                continue

            contract = qualified[0]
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
            attempts.append({
                "expiry": expiry,
                "strike": strike,
                "status": "ok" if bars else "no_data",
                "bars": len(bars),
                "localSymbol": contract.localSymbol.strip(),
            })
            if not bars:
                continue
            first_close = float(bars[0].close)
            last_close_px = float(bars[-1].close)
            if min_premium is not None and first_close < min_premium:
                continue
            if max_premium is not None and first_close > max_premium:
                continue
            successes.append({
                "expiry": expiry,
                "dte": dte,
                "strike": strike,
                "option_conId": contract.conId,
                "localSymbol": contract.localSymbol.strip(),
                "bars": len(bars),
                "first_bar": {
                    "time": str(bars[0].date),
                    "open": float(bars[0].open),
                    "close": first_close,
                    "volume": float(bars[0].volume),
                },
                "last_bar": {
                    "time": str(bars[-1].date),
                    "open": float(bars[-1].open),
                    "close": last_close_px,
                    "volume": float(bars[-1].volume),
                },
            })

    if successes:
        successes.sort(key=lambda item: (item["first_bar"]["close"], item["dte"]))
        best = successes[0]
        row["status"] = "ok"
        row.update(best)
        row["attempts_checked"] = attempts
        return row

    row["status"] = "error"
    row["reason"] = "no qualified contract returned historical bars"
    row["attempts_checked"] = attempts
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe IBKR historical option bars across multiple underlyings")
    parser.add_argument("--client-id", type=int, default=1, help="IBKR client id")
    parser.add_argument("--host", default="127.0.0.1", help="IBKR host")
    parser.add_argument("--port", type=int, default=7497, help="IBKR port")
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS), help="Comma-separated symbols")
    parser.add_argument("--min-dte", type=int, default=14, help="Minimum DTE")
    parser.add_argument("--max-dte", type=int, default=45, help="Maximum DTE")
    parser.add_argument("--strike-candidates", type=int, default=5, help="Nearby strikes to try per expiry")
    parser.add_argument("--max-expiries", type=int, default=4, help="Number of expiries to try per symbol")
    parser.add_argument("--right", choices=["C", "P"], default="C", help="Option right to probe")
    parser.add_argument("--strike-mode", choices=["nearest", "otm", "itm"], default="nearest")
    parser.add_argument("--min-premium", type=float, help="Optional minimum first-bar premium")
    parser.add_argument("--max-premium", type=float, help="Optional maximum first-bar premium")
    parser.add_argument("--min-successes", type=int, default=8, help="Fail the script if fewer symbols succeed")
    parser.add_argument("--output-dir", default="logs", help="Directory for timestamped JSON output")
    args = parser.parse_args()

    symbols = [symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()]
    ib = IB()
    results: list[dict[str, Any]] = []
    started_at = datetime.now()

    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        ib.reqMarketDataType(3)

        for symbol in symbols:
            results.append(
                _probe_symbol(
                    ib,
                    symbol,
                    min_dte=args.min_dte,
                    max_dte=args.max_dte,
                    strike_candidates=args.strike_candidates,
                    max_expiries=args.max_expiries,
                    right=args.right,
                    strike_mode=args.strike_mode,
                    min_premium=args.min_premium,
                    max_premium=args.max_premium,
                )
            )
    finally:
        if ib.isConnected():
            ib.disconnect()

    successful = sum(1 for row in results if row.get("status") == "ok")
    failed = sum(1 for row in results if row.get("status") != "ok")
    summary = {
        "host": args.host,
        "port": args.port,
        "client_id": args.client_id,
        "underlyings_requested": len(symbols),
        "successful": successful,
        "failed": failed,
        "min_successes_required": args.min_successes,
        "started_at": started_at.isoformat(),
        "finished_at": datetime.now().isoformat(),
    }
    payload = {"summary": summary, "results": results}

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"ibkr_option_history_probe_{started_at.strftime('%Y%m%d_%H%M%S_%f')}.json"
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(
        f"IBKR option history probe: {successful}/{len(symbols)} passed "
        f"(threshold {args.min_successes})"
    )
    print(f"Saved report: {output_path}")

    for row in results:
        status = row.get("status", "unknown").upper()
        symbol = row.get("symbol", "?")
        if row.get("status") == "ok":
            print(
                f"PASS {symbol} {row.get('localSymbol')} "
                f"bars={row.get('bars')} dte={row.get('dte')}"
            )
        else:
            print(f"FAIL {symbol} {row.get('reason', 'unknown error')}")

    print(json.dumps(payload, indent=2))

    if successful < args.min_successes:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
