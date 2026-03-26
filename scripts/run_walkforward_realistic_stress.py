"""
Walk-forward daily stress test using only information available before each session.

This is closer to real trading than the earlier portfolio replays because it:
  - determines market direction from daily bars ending before the session
  - scores each symbol using stock trend data ending before the session
  - chooses trades for that session only
  - enters on intraday option confirmation during that session
  - exits on stop/take-profit or at that day's close

Usage:
    venv/bin/python scripts/run_walkforward_realistic_stress.py \
      --client-id 1 \
      --call-report logs/ibkr_option_history_probe_20260320_231945.json \
      --put-report logs/ibkr_option_history_probe_20260320_232049.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import nest_asyncio
from ib_insync import IB, Contract

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from engines.options.models import OptionType
from engines.options.monitoring import MonitoringEngine
from risk.position_sizer import calculate_position_size

ETF_PRIORITY_STANDARD = {"SPY": 1.0, "QQQ": 0.98, "IWM": 0.96}
ETF_PRIORITY_QQQ_FIRST = {"QQQ": 1.0, "SPY": 0.98, "IWM": 0.96}
SECONDARY_PRIORITY = {"TSLA": 0.90, "XOM": 0.88, "NFLX": 0.86, "AMZN": 0.84, "GOOGL": 0.82}
BLOCKLIST = {"MSFT", "NVDA", "META"}
ETF_SYMBOLS = set(ETF_PRIORITY_STANDARD) | set(ETF_PRIORITY_QQQ_FIRST)


def _aggregate_closed_15m_bars(intraday_bars: list) -> list[dict[str, float]]:
    """
    Aggregate 5-minute bars into fully closed 15-minute bars.
    Assumes bars are ordered and each 3 bars form one 15-minute bucket.
    """
    aggregated: list[dict[str, float]] = []
    for idx in range(0, len(intraday_bars) - 2, 3):
        chunk = intraday_bars[idx : idx + 3]
        if len(chunk) < 3:
            break
        aggregated.append(
            {
                "timestamp": chunk[-1].date,
                "close": float(chunk[-1].close),
            }
        )
    return aggregated


def _ema(values: list[float], period: int) -> list[float]:
    alpha = 2.0 / (period + 1)
    ema_values: list[float] = []
    ema_prev = values[0]
    ema_values.append(ema_prev)
    for value in values[1:]:
        ema_prev = (value * alpha) + (ema_prev * (1.0 - alpha))
        ema_values.append(ema_prev)
    return ema_values


def _trend_reversal_from_15m(*, option_right: str, underlying_bars_until_now: list) -> bool:
    closed_15m = _aggregate_closed_15m_bars(underlying_bars_until_now)
    if len(closed_15m) < 20:
        return False
    closes = [bar["close"] for bar in closed_15m]
    ema8 = _ema(closes, 8)
    ema20 = _ema(closes, 20)
    last_two = list(zip(closes[-2:], ema8[-2:], ema20[-2:], strict=False))
    if option_right == "C":
        return all(close < e20 and e8 < e20 for close, e8, e20 in last_two)
    return all(close > e20 and e8 > e20 for close, e8, e20 in last_two)


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_report(
    *,
    label: str,
    report_path: Path,
    expected_right: str,
    allowed_symbols: set[str] | None,
) -> list[dict[str, Any]]:
    payload = _load(report_path)
    rows = [row for row in payload["results"] if row.get("status") == "ok"]
    rights = {row.get("option_right") for row in rows}
    if rights != {expected_right}:
        raise ValueError(
            f"{label} report {report_path} has option_right values {sorted(rights)}; "
            f"expected only {expected_right}"
        )
    if allowed_symbols is not None:
        available = {row["symbol"] for row in rows if row["symbol"] in allowed_symbols}
        missing = sorted(allowed_symbols - available)
        if missing:
            raise ValueError(
                f"{label} report {report_path} is missing requested symbols: {', '.join(missing)}"
            )
    return rows


def _group_bars_by_day(bars: list) -> dict[date, list]:
    grouped: dict[date, list] = defaultdict(list)
    for bar in bars:
        grouped[bar.date.date()].append(bar)
    return dict(grouped)


def _daily_closes_before(
    ib: IB, conid: int, session_day: date, duration: str = "120 D"
) -> list[float]:
    stock = Contract(conId=int(conid), exchange="SMART", secType="STK")
    bars = ib.reqHistoricalData(
        stock,
        endDateTime=f"{session_day.strftime('%Y%m%d')} 09:29:59 US/Eastern",
        durationStr=duration,
        barSizeSetting="1 day",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=1,
        keepUpToDate=False,
    )
    return [float(bar.close) for bar in bars]


def _market_bias_for_day(ib: IB, session_day: date) -> tuple[str, float, list[str]]:
    spy = _daily_closes_before(ib, 756733, session_day)
    qqq = _daily_closes_before(ib, 320227571, session_day)
    if len(spy) < 50 or len(qqq) < 50:
        return "neutral", 0.0, ["insufficient regime history"]

    def _score(closes: list[float]) -> tuple[float, list[str]]:
        last = closes[-1]
        sma20 = sum(closes[-20:]) / 20
        sma50 = sum(closes[-50:]) / 50
        ret5 = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
        score = 0.0
        reasons: list[str] = []
        if last < sma20:
            score += 0.4
            reasons.append("below 20d")
        if sma20 < sma50:
            score += 0.35
            reasons.append("20d < 50d")
        if ret5 < -0.01:
            score += 0.25
            reasons.append("negative 5d")
        return score, reasons

    spy_score, spy_reasons = _score(spy)
    qqq_score, qqq_reasons = _score(qqq)
    bear_score = round((spy_score + qqq_score) / 2, 4)

    def _bull_score(closes: list[float]) -> float:
        last = closes[-1]
        sma20 = sum(closes[-20:]) / 20
        sma50 = sum(closes[-50:]) / 50
        ret5 = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
        score = 0.0
        if last > sma20:
            score += 0.4
        if sma20 > sma50:
            score += 0.35
        if ret5 > 0.01:
            score += 0.25
        return score

    bull_score = round((_bull_score(spy) + _bull_score(qqq)) / 2, 4)
    if bear_score >= 0.6 and bear_score > bull_score:
        return "bearish", bear_score, list(dict.fromkeys(spy_reasons + qqq_reasons))
    if bull_score >= 0.6 and bull_score > bear_score:
        return "bullish", bull_score, ["SPY/QQQ above trend"]
    return "neutral", max(bear_score, bull_score), ["mixed regime"]


def _setup_score_for_day(ib: IB, row: dict[str, Any], session_day: date) -> tuple[float, list[str]]:
    closes = _daily_closes_before(ib, int(row["stock_conId"]), session_day)
    if len(closes) < 50:
        return 0.0, ["insufficient stock history"]

    last = closes[-1]
    sma20 = sum(closes[-20:]) / 20
    sma50 = sum(closes[-50:]) / 50
    ret5 = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
    high20 = max(closes[-20:])
    low20 = min(closes[-20:])

    score = 0.0
    reasons: list[str] = []
    if row["option_right"] == "P":
        if last < sma20:
            score += 0.35
            reasons.append("below 20d")
        if sma20 < sma50:
            score += 0.25
            reasons.append("20d < 50d")
        if ret5 < -0.02:
            score += 0.25
            reasons.append("negative 5d")
        if last <= low20 * 1.03:
            score += 0.15
            reasons.append("near lows")
    else:
        if last > sma20:
            score += 0.35
            reasons.append("above 20d")
        if sma20 > sma50:
            score += 0.25
            reasons.append("20d > 50d")
        if ret5 > 0.02:
            score += 0.25
            reasons.append("positive 5d")
        if last >= high20 * 0.97:
            score += 0.15
            reasons.append("near highs")
    return round(score, 4), reasons


def _setup_score_for_direction(
    ib: IB,
    *,
    stock_conid: int,
    option_right: str,
    session_day: date,
) -> tuple[float, list[str]]:
    return _setup_score_for_day(
        ib,
        {"stock_conId": stock_conid, "option_right": option_right},
        session_day,
    )


def _row_for_direction(
    *,
    symbol: str,
    option_right: str,
    call_rows: dict[str, dict[str, Any]],
    put_rows: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    return call_rows.get(symbol) if option_right == "C" else put_rows.get(symbol)


def _cached_setup_score(
    cache: dict[tuple[int, str, date], tuple[float, list[str]]],
    ib: IB,
    *,
    stock_conid: int,
    option_right: str,
    session_day: date,
) -> tuple[float, list[str]]:
    key = (stock_conid, option_right, session_day)
    if key not in cache:
        cache[key] = _setup_score_for_direction(
            ib,
            stock_conid=stock_conid,
            option_right=option_right,
            session_day=session_day,
        )
    return cache[key]


def _intraday_entry(
    option_day_bars: list,
    underlying_day_bars: list,
    *,
    option_right: str,
    warmup_bars: int = 6,
    breakout_buffer: float = 0.0,
    min_entry_volume: float = 1.0,
) -> tuple[int, float] | None:
    if len(option_day_bars) <= warmup_bars or len(underlying_day_bars) <= warmup_bars:
        return None
    opening_high = max(float(bar.close) for bar in underlying_day_bars[:warmup_bars])
    opening_low = min(float(bar.close) for bar in underlying_day_bars[:warmup_bars])
    limit = min(len(option_day_bars), len(underlying_day_bars))
    for idx in range(warmup_bars, limit):
        underlying_high = float(underlying_day_bars[idx].high)
        underlying_low = float(underlying_day_bars[idx].low)
        option_close = float(option_day_bars[idx].close)
        volume = float(option_day_bars[idx].volume or 0.0)
        if volume < min_entry_volume:
            continue
        if option_right == "P" and underlying_low <= opening_low * (1.0 - breakout_buffer):
            return idx, option_close
        if option_right == "C" and underlying_high >= opening_high * (1.0 + breakout_buffer):
            return idx, option_close
    return None


def _priority(symbol: str, *, priority_mode: str) -> float:
    etf_priority = ETF_PRIORITY_QQQ_FIRST if priority_mode == "qqq_first" else ETF_PRIORITY_STANDARD
    return etf_priority.get(symbol, SECONDARY_PRIORITY.get(symbol, 0.5))


def _replay_day(
    row: dict[str, Any],
    day_bars: list,
    underlying_day_bars: list,
    *,
    account_value: float,
    max_risk_pct: float | None,
    regime_multiplier: float,
    warmup_bars: int,
    breakout_buffer: float,
    min_entry_volume: float,
    entry_slippage_pct: float,
    exit_slippage_pct: float,
) -> dict[str, Any]:
    monitor = MonitoringEngine()
    entry = _intraday_entry(
        day_bars,
        underlying_day_bars,
        option_right=row["option_right"],
        warmup_bars=warmup_bars,
        breakout_buffer=breakout_buffer,
        min_entry_volume=min_entry_volume,
    )
    if entry is None:
        return {"status": "skipped", "reason": "no intraday confirmation"}
    entry_idx, raw_entry_price = entry
    entry_price = raw_entry_price * (1.0 + entry_slippage_pct)
    spread_proxy = max(0.05, entry_price * 0.03)
    stop_price = max(0.01, entry_price * 0.75)
    size = calculate_position_size(
        account_value=account_value,
        entry_price=entry_price,
        stop_price=stop_price,
        spread_cost=spread_proxy,
        regime_multiplier=max(0.25, regime_multiplier),
        max_risk_pct=max_risk_pct,
        leg="options_entry",
    )
    if size.contracts <= 0:
        return {"status": "skipped", "reason": size.reason or "position size rejected"}
    exit_price = float(day_bars[-1].close) * (1.0 - exit_slippage_pct)
    exit_reason = "session_close"
    stop_loss_pct = 0.25
    take_profit_pct = 0.25
    for idx in range(entry_idx + 1, len(day_bars)):
        bar = day_bars[idx]
        trend_reversal = _trend_reversal_from_15m(
            option_right=row["option_right"],
            underlying_bars_until_now=underlying_day_bars[: idx + 1],
        )
        snap = monitor.build_snapshot(
            trade_id=1,
            ticker=row["symbol"],
            option_type=OptionType.CALL if row["option_right"] == "C" else OptionType.PUT,
            expiry=datetime.strptime(row["expiry"], "%Y%m%d").date(),
            strike=float(row["strike"]),
            contracts=size.contracts,
            entry_price=entry_price,
            current_price=float(bar.close),
            underlying_price=float(row["underlying_close"]),
            quote_time=bar.date,
            bid=float(bar.close),
            ask=float(bar.close),
            trend_reversal=trend_reversal,
        )
        if snap.unrealized_pnl_pct <= -stop_loss_pct:
            exit_price = float(bar.close) * (1.0 - exit_slippage_pct)
            exit_reason = "stop_loss"
            break
        if snap.unrealized_pnl_pct >= take_profit_pct:
            exit_price = float(bar.close) * (1.0 - exit_slippage_pct)
            exit_reason = "take_profit"
            break
        if snap.trend_reversal:
            exit_price = float(bar.close) * (1.0 - exit_slippage_pct)
            exit_reason = "trend_reversal"
            break
    return {
        "status": "ok",
        "contracts": size.contracts,
        "entry_price": round(entry_price, 4),
        "exit_price": round(exit_price, 4),
        "premium": round(entry_price * 100 * size.contracts, 2),
        "pnl_dollars": round((exit_price - entry_price) * 100 * size.contracts, 2),
        "pnl_pct": round(((exit_price / entry_price) - 1.0) * 100, 2) if entry_price > 0 else 0.0,
        "entry_bar_index": entry_idx,
        "exit_reason": exit_reason,
    }


def _build_payload(
    *,
    args: argparse.Namespace,
    started: datetime,
    finished_at: datetime,
    allowed_symbols: set[str] | None,
    results: list[dict[str, Any]],
    direction_diagnostics: list[dict[str, Any]],
) -> dict[str, Any]:
    ok = [r for r in results if r.get("status") == "ok"]
    wins = [r for r in ok if r["pnl_dollars"] > 0]
    losses = [r for r in ok if r["pnl_dollars"] < 0]
    gross_premium = round(sum(r["premium"] for r in ok), 2) if ok else 0.0
    net_pnl_dollars = round(sum(r["pnl_dollars"] for r in ok), 2) if ok else 0.0
    return {
        "summary": {
            "sessions_total": len(results),
            "trades_taken": len(ok),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(ok), 4) if ok else 0.0,
            "gross_premium": gross_premium,
            "net_pnl_dollars": net_pnl_dollars,
            "roi_on_premium": round((net_pnl_dollars / gross_premium) * 100, 2)
            if gross_premium > 0
            else 0.0,
            "started_at": started.isoformat(),
            "finished_at": finished_at.isoformat(),
            "call_report": args.call_report,
            "put_report": args.put_report,
            "max_trades_per_day": args.max_trades_per_day,
            "priority_mode": args.priority_mode,
            "intraday_duration": args.intraday_duration,
            "symbols": sorted(allowed_symbols) if allowed_symbols else "all",
            "max_premium": args.max_premium,
            "entry_slippage_pct": args.entry_slippage_pct,
            "exit_slippage_pct": args.exit_slippage_pct,
            "min_entry_volume": args.min_entry_volume,
            "account_value": args.account_value,
            "max_risk_pct": args.max_risk_pct,
            "warmup_bars": args.warmup_bars,
            "breakout_buffer": args.breakout_buffer,
            "ignore_bias": args.ignore_bias,
        },
        "results": results,
        "direction_diagnostics": direction_diagnostics,
    }


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward realistic stress test")
    parser.add_argument("--client-id", type=int, default=1)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7497)
    parser.add_argument("--call-report", required=True)
    parser.add_argument("--put-report", required=True)
    parser.add_argument("--max-trades-per-day", type=int, default=2)
    parser.add_argument("--priority-mode", choices=["standard", "qqq_first"], default="standard")
    parser.add_argument("--intraday-duration", default="5 D")
    parser.add_argument("--symbols", help="Comma-separated symbol allowlist")
    parser.add_argument(
        "--max-premium",
        type=float,
        default=0.0,
        help="Skip entries whose premium exceeds this dollar amount; 0 disables",
    )
    parser.add_argument("--entry-slippage-pct", type=float, default=0.0)
    parser.add_argument("--exit-slippage-pct", type=float, default=0.0)
    parser.add_argument("--min-entry-volume", type=float, default=1.0)
    parser.add_argument("--account-value", type=float, default=30000.0)
    parser.add_argument(
        "--max-risk-pct",
        type=float,
        default=None,
        help="Override per-trade risk cap, e.g. 0.02 for 2%",
    )
    parser.add_argument("--warmup-bars", type=int, default=6)
    parser.add_argument("--breakout-buffer", type=float, default=0.0)
    parser.add_argument(
        "--ignore-bias",
        action="store_true",
        help="Diagnostic mode: ignore regime side selection and evaluate both call and put candidates",
    )
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    allowed_symbols = None
    if args.symbols:
        allowed_symbols = {
            symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()
        }

    call_rows = {
        row["symbol"]: row
        for row in _validate_report(
            label="call",
            report_path=Path(args.call_report),
            expected_right="C",
            allowed_symbols=allowed_symbols,
        )
        if row.get("status") == "ok"
        and row["symbol"] not in BLOCKLIST
        and (allowed_symbols is None or row["symbol"] in allowed_symbols)
    }
    put_rows = {
        row["symbol"]: row
        for row in _validate_report(
            label="put",
            report_path=Path(args.put_report),
            expected_right="P",
            allowed_symbols=allowed_symbols,
        )
        if row.get("status") == "ok"
        and row["symbol"] not in BLOCKLIST
        and (allowed_symbols is None or row["symbol"] in allowed_symbols)
    }
    symbols = sorted(set(call_rows) | set(put_rows))

    ib = IB()
    started = datetime.now()
    out = (
        Path(args.output_dir)
        / f"walkforward_realistic_stress_{started.strftime('%Y%m%d_%H%M%S_%f')}.json"
    )
    results: list[dict[str, Any]] = []
    direction_diagnostics: list[dict[str, Any]] = []
    setup_score_cache: dict[tuple[int, str, date], tuple[float, list[str]]] = {}
    option_day_bars_cache: dict[tuple[int, date], list] = {}
    stock_day_bars_cache: dict[tuple[int, date], list] = {}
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
    except Exception:
        if ib.isConnected():
            ib.disconnect()
        raise

    try:
        for session_day in session_days:
            bias, bias_conf, bias_reasons = _market_bias_for_day(ib, session_day)
            day_rows: list[dict[str, Any]] = []

            for symbol in symbols:
                row: dict[str, Any] | None = None
                setup_score = 0.0
                setup_reasons: list[str] = []
                bull_score = 0.0
                bull_reasons: list[str] = []
                bear_score = 0.0
                bear_reasons: list[str] = []
                direction_margin = 0.0
                direction_skip_reason: str | None = None
                selected_by: str | None = None

                if symbol in ETF_SYMBOLS:
                    if args.ignore_bias:
                        call_row = _row_for_direction(
                            symbol=symbol, option_right="C", call_rows=call_rows, put_rows=put_rows
                        )
                        put_row = _row_for_direction(
                            symbol=symbol, option_right="P", call_rows=call_rows, put_rows=put_rows
                        )
                        if call_row is not None:
                            bull_score, bull_reasons = _setup_score_for_day(
                                ib, call_row, session_day
                            )
                        if put_row is not None:
                            bear_score, bear_reasons = _setup_score_for_day(
                                ib, put_row, session_day
                            )
                        direction_margin = round(abs(bull_score - bear_score), 4)
                        if max(bull_score, bear_score) < 0.6:
                            direction_skip_reason = "direction score too weak"
                        elif direction_margin < 0.15:
                            direction_skip_reason = "direction conflict too close"
                        elif bull_score > bear_score:
                            row = call_row
                            setup_score = bull_score
                            setup_reasons = bull_reasons
                        else:
                            row = put_row
                            setup_score = bear_score
                            setup_reasons = bear_reasons
                        selected_by = (
                            "etf_ignore_bias_picker" if direction_skip_reason is None else None
                        )
                    else:
                        if bias == "bullish":
                            row = _row_for_direction(
                                symbol=symbol,
                                option_right="C",
                                call_rows=call_rows,
                                put_rows=put_rows,
                            )
                        elif bias == "bearish":
                            row = _row_for_direction(
                                symbol=symbol,
                                option_right="P",
                                call_rows=call_rows,
                                put_rows=put_rows,
                            )
                        else:
                            direction_skip_reason = "neutral regime"
                        if row is not None:
                            setup_score, setup_reasons = _setup_score_for_day(ib, row, session_day)
                            if row["option_right"] == "C":
                                bull_score, bull_reasons = setup_score, setup_reasons
                            else:
                                bear_score, bear_reasons = setup_score, setup_reasons
                            direction_margin = round(abs(bull_score - bear_score), 4)
                            selected_by = "etf_market_bias"
                            if setup_score < 0.55:
                                direction_skip_reason = "setup score below threshold"
                else:
                    call_row = _row_for_direction(
                        symbol=symbol, option_right="C", call_rows=call_rows, put_rows=put_rows
                    )
                    put_row = _row_for_direction(
                        symbol=symbol, option_right="P", call_rows=call_rows, put_rows=put_rows
                    )
                    stock_row = call_row or put_row
                    if stock_row is None:
                        direction_skip_reason = "missing stock rows"
                    else:
                        stock_conid = int(stock_row["stock_conId"])
                        if call_row is not None:
                            bull_score, bull_reasons = _cached_setup_score(
                                setup_score_cache,
                                ib,
                                stock_conid=stock_conid,
                                option_right="C",
                                session_day=session_day,
                            )
                        if put_row is not None:
                            bear_score, bear_reasons = _cached_setup_score(
                                setup_score_cache,
                                ib,
                                stock_conid=stock_conid,
                                option_right="P",
                                session_day=session_day,
                            )
                        direction_margin = round(abs(bull_score - bear_score), 4)
                        if max(bull_score, bear_score) < 0.6:
                            direction_skip_reason = "direction score too weak"
                        elif direction_margin < 0.15:
                            direction_skip_reason = "direction conflict too close"
                        elif bull_score > bear_score:
                            row = call_row
                            setup_score = bull_score
                            setup_reasons = bull_reasons
                        else:
                            row = put_row
                            setup_score = bear_score
                            setup_reasons = bear_reasons
                        if row is not None and row["option_right"] == "P":
                            direction_skip_reason = "stock_put_blocked_diagnostic"
                        selected_by = (
                            "stock_direction_picker" if direction_skip_reason is None else None
                        )

                direction_diagnostics.append(
                    {
                        "day": str(session_day),
                        "symbol": symbol,
                        "bull_score": round(bull_score, 4),
                        "bear_score": round(bear_score, 4),
                        "bull_reasons": bull_reasons,
                        "bear_reasons": bear_reasons,
                        "direction_selected": row["option_right"]
                        if row is not None and direction_skip_reason is None
                        else None,
                        "direction_margin": direction_margin,
                        "direction_skip_reason": direction_skip_reason,
                        "selected_by": selected_by,
                        "is_stock_put_selected": bool(
                            row is not None
                            and direction_skip_reason is None
                            and symbol not in ETF_SYMBOLS
                            and row["option_right"] == "P"
                        ),
                    }
                )

                if direction_skip_reason or row is None:
                    continue
                if setup_score < 0.55:
                    continue
                option_cache_key = (int(row["option_conId"]), session_day)
                if option_cache_key not in option_day_bars_cache:
                    option = Contract(
                        conId=int(row["option_conId"]), exchange="SMART", secType="OPT"
                    )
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
                    grouped = _group_bars_by_day(bars)
                    option_day_bars_cache[option_cache_key] = grouped.get(session_day) or []
                day_bars = option_day_bars_cache[option_cache_key]
                if not day_bars:
                    continue
                stock_cache_key = (int(row["stock_conId"]), session_day)
                if stock_cache_key not in stock_day_bars_cache:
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
                    stock_grouped = _group_bars_by_day(stock_bars)
                    stock_day_bars_cache[stock_cache_key] = stock_grouped.get(session_day) or []
                underlying_day_bars = stock_day_bars_cache[stock_cache_key]
                if not underlying_day_bars:
                    continue
                day_rows.append(
                    {
                        **row,
                        "setup_score": setup_score,
                        "setup_reasons": setup_reasons,
                        "selected_by": selected_by,
                        "bull_score_at_selection": round(bull_score, 4),
                        "bear_score_at_selection": round(bear_score, 4),
                        "direction_margin": direction_margin,
                        "priority": _priority(symbol, priority_mode=args.priority_mode),
                        "day_bars": day_bars,
                        "underlying_day_bars": underlying_day_bars,
                    }
                )

            day_rows.sort(key=lambda r: (r["priority"], r["setup_score"]), reverse=True)
            chosen = day_rows[: args.max_trades_per_day]
            if not chosen:
                results.append(
                    {
                        "day": str(session_day),
                        "status": "skipped",
                        "reason": "no candidate met setup threshold",
                        "bias": bias,
                        "bias_confidence": bias_conf,
                        "bias_reasons": bias_reasons,
                    }
                )
                continue

            for row in chosen:
                replay = _replay_day(
                    row,
                    row["day_bars"],
                    row["underlying_day_bars"],
                    account_value=args.account_value,
                    max_risk_pct=args.max_risk_pct,
                    regime_multiplier=bias_conf,
                    warmup_bars=args.warmup_bars,
                    breakout_buffer=args.breakout_buffer,
                    min_entry_volume=args.min_entry_volume,
                    entry_slippage_pct=args.entry_slippage_pct,
                    exit_slippage_pct=args.exit_slippage_pct,
                )
                if (
                    replay.get("status") == "ok"
                    and args.max_premium > 0
                    and float(replay["premium"]) > args.max_premium
                ):
                    replay = {
                        "status": "skipped",
                        "reason": f"premium exceeds cap {args.max_premium:.0f}",
                    }
                results.append(
                    {
                        "day": str(session_day),
                        "symbol": row["symbol"],
                        "option_right": row["option_right"],
                        "setup_score": row["setup_score"],
                        "setup_reasons": row["setup_reasons"],
                        "selected_by": row["selected_by"],
                        "bull_score_at_selection": row["bull_score_at_selection"],
                        "bear_score_at_selection": row["bear_score_at_selection"],
                        "direction_margin": row["direction_margin"],
                        "bias": bias,
                        "bias_confidence": bias_conf,
                        "bias_reasons": bias_reasons,
                        **replay,
                    }
                )
            payload = _build_payload(
                args=args,
                started=started,
                finished_at=datetime.now(),
                allowed_symbols=allowed_symbols,
                results=results,
                direction_diagnostics=direction_diagnostics,
            )
            _write_payload(out, payload)
    finally:
        if ib.isConnected():
            ib.disconnect()

    payload = _build_payload(
        args=args,
        started=started,
        finished_at=datetime.now(),
        allowed_symbols=allowed_symbols,
        results=results,
        direction_diagnostics=direction_diagnostics,
    )
    _write_payload(out, payload)
    print(f"Walk-forward realistic stress saved to {out}")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
