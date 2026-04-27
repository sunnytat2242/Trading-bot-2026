"""
Replay the impact of two filter changes on historical signal flow.

Changes evaluated:
  1. DTE floor ≥15 days  — enabled 2026-04-18 (was disabled)
  2. CALL continuation exception — disabled 2026-04-18 (was enabled)

Method:
  For each trading day in the parquet window, for each ticker:
    • Check Minervini Stage 2 (CALL) / Stage 4 (PUT)
    • Run the actual _passes_freshness_gate() from engine/scan_cycle.py
    • Select the best-matching option contract (target delta ~0.40, DTE 15-45)
    • Apply DTE floor BEFORE (disabled) and AFTER (floor=15)
    • Detect CALL continuation rescues BEFORE (enabled) vs AFTER (disabled)
    • Compute 5-trading-day forward return on option mid-price

Output:
  data/analysis/replay_filter_impact.csv  — per-signal log
  data/analysis/replay_filter_impact_summary.md — aggregate report

Usage:
    python scripts/replay_filter_impact.py
    python scripts/replay_filter_impact.py --start 2024-01-01 --end 2025-12-17
    python scripts/replay_filter_impact.py --tickers AAPL NVDA SPY TSLA MSFT META
"""

from __future__ import annotations

import argparse
import csv
import sys
import warnings
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pandas as pd

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import settings
from core.models import Bar, Timeframe
from strategy.entry_dte_floor import check_dte_floor
from strategy.minervini_filter import check_stage2, check_stage4

# ── Configuration ────────────────────────────────────────────────────────────

_DEFAULT_TICKERS = [
    "AAPL",
    "AMZN",
    "MSFT",
    "NVDA",
    "META",
    "TSLA",
    "GOOGL",
    "SPY",
    "QQQ",
    "IWM",
    "JPM",
    "BAC",
    "GS",
    "AMD",
    "NFLX",
]
_DEFAULT_START = "2023-01-01"
_DEFAULT_END = None  # latest available

_TARGET_DELTA = 0.40
_DTE_MIN = 12  # minimum DTE for contract selection
_DTE_MAX = 50  # maximum DTE for contract selection
_HOLD_DAYS = 5  # trading days to hold for forward return

_DTE_FLOOR_BEFORE = 0  # BEFORE: no floor (any DTE admitted)
_DTE_FLOOR_AFTER = 15  # AFTER:  floor at 15 days

# Simulate snapshot at mid-session (10:30 ET = 14:30 UTC)
_SCAN_HOUR_ET = 9
_SCAN_MINUTE_ET = 45
_ET = None  # populated lazily

# Near-miss context flag — prevents replay from writing to near_miss CSV
_NMC = {"defer_near_miss_persistence": True, "thesis_source": "minervini"}

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_bars(df_ticker: pd.DataFrame) -> list[Bar]:
    """Convert underlying parquet rows to Bar objects, newest last."""
    bars: list[Bar] = []
    for row in df_ticker.itertuples(index=False):
        dt = row.date
        if hasattr(dt, "to_pydatetime"):
            dt = dt.to_pydatetime()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        bars.append(
            Bar(
                instrument_id=0,
                ticker=str(row.symbol).upper(),
                timeframe=Timeframe.D1,
                bar_time=dt,
                open=float(row.open or 0),
                high=float(row.high or 0),
                low=float(row.low or 0),
                close=float(row.close or 0),
                volume=int(row.volume or 0),
            )
        )
    return bars


def _make_snap(bar: Bar, *, volume_fraction: float = 0.65) -> dict:
    """Simulate a mid-session snapshot from a completed daily bar."""
    return {
        "last": bar.close,
        "volume": int(bar.volume * volume_fraction),
        "source": "replay",
    }


def _load_underlying(ticker: str) -> pd.DataFrame | None:
    path = ROOT / "data" / ticker.lower() / "underlying.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df = df.sort_values("date").reset_index(drop=True)
    return df


def _load_options(ticker: str) -> pd.DataFrame | None:
    path = ROOT / "data" / ticker.lower() / "options.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df["expiration"] = pd.to_datetime(df["expiration"]).dt.tz_localize(None)
    df["dte"] = (df["expiration"] - df["date"]).dt.days
    return df


def _select_contract(
    opts_day: pd.DataFrame,
    option_type: str,  # "call" or "put"
    dte_min: int,
    dte_max: int,
    target_delta: float,
) -> pd.Series | None:
    """Pick the contract closest to target_delta within the DTE window."""
    mask = (
        (opts_day["type"] == option_type)
        & (opts_day["dte"] >= dte_min)
        & (opts_day["dte"] <= dte_max)
        & (opts_day["bid"] > 0.05)
        & (opts_day["delta"].notna())
    )
    candidates = opts_day[mask].copy()
    if candidates.empty:
        return None
    abs_delta = candidates["delta"].abs()
    candidates["_delta_dist"] = (abs_delta - target_delta).abs()
    return candidates.sort_values("_delta_dist").iloc[0]


def _option_mid(row: pd.Series) -> float:
    bid = float(row.get("bid", 0) or 0)
    ask = float(row.get("ask", 0) or 0)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2
    mark = float(row.get("mark", 0) or 0)
    return mark if mark > 0 else 0.0


def _exit_price(
    opts_by_date: dict,
    contract_id: str,
    exit_date: pd.Timestamp,
) -> float | None:
    """Return option mid-price at exit_date for contract_id, or None if not found."""
    exit_df = opts_by_date.get(exit_date)
    if exit_df is None:
        return None
    row = exit_df[exit_df["contract_id"] == contract_id]
    if row.empty:
        return None
    return float(row.iloc[0].get("mark", 0) or 0)


class SignalRecord(NamedTuple):
    date: str
    ticker: str
    option_type: str
    stage_pass: bool
    stage_fail_reasons: str
    fresh_pass: bool
    fresh_reason: str
    # CALL continuation: did the BEFORE code rescue it?
    cont_exception_before: bool  # True = would have rescued (all 3 thresholds met)
    rv_bypass_shadow_admit: bool
    rv_bypass_tier: str | None
    break_distance_sanity_reject: bool
    # Selected contract
    contract_dte: int | None
    contract_delta: float | None
    contract_mid: float | None
    # DTE floor decisions
    dte_floor_before: bool  # admitted under old rule (floor=0)
    dte_floor_after: bool  # admitted under new rule (floor=15)
    # Forward return (5 trading days on contract mid)
    fwd_return_pct: float | None


# ── Main replay loop ──────────────────────────────────────────────────────────


def run_replay(
    tickers: list[str],
    start: str,
    end: str | None,
) -> list[SignalRecord]:
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from engine.scan_cycle import _passes_freshness_gate  # noqa: PLC0415

    ET = ZoneInfo("America/New_York")

    start_dt = pd.Timestamp(start)
    end_dt = pd.Timestamp(end) if end else None

    # Pre-load all underlying and options data
    print(f"Loading data for {len(tickers)} tickers…")
    underlying: dict[str, pd.DataFrame] = {}
    options: dict[str, pd.DataFrame] = {}
    opts_by_date_ticker: dict[str, dict[pd.Timestamp, pd.DataFrame]] = {}

    for ticker in tickers:
        u = _load_underlying(ticker)
        if u is None or len(u) < 260:
            print(f"  {ticker}: insufficient underlying data — skipped")
            continue
        underlying[ticker] = u

        o = _load_options(ticker)
        if o is not None:
            options[ticker] = o
            opts_by_date_ticker[ticker] = {d: g for d, g in o.groupby("date")}

    print(f"Loaded: {len(underlying)} tickers with underlying, " f"{len(options)} with options\n")

    all_records: list[SignalRecord] = []
    ticker_counts: dict[str, int] = defaultdict(int)
    _WINDOW = 260  # bars of history required before first signal day

    for ticker, u_df in sorted(underlying.items()):
        # Filter to the replay date range
        mask = u_df["date"] >= start_dt
        if end_dt is not None:
            mask &= u_df["date"] <= end_dt
        signal_indices = u_df[mask].index.tolist()

        if not signal_indices:
            continue

        opts_by_date = opts_by_date_ticker.get(ticker, {})

        for idx in signal_indices:
            if idx < _WINDOW + 1:
                continue  # need history + one lookahead for open

            row_today = u_df.iloc[idx]
            today = pd.Timestamp(row_today["date"])

            # The scan runs at 9am on `today`.  History = bars through yesterday.
            # snap["last"] = today's open (first-print proxy for what the bot sees).
            # snap["volume"] = ~5% of 20d avg volume (early morning, barely any prints).
            hist = u_df.iloc[idx - _WINDOW : idx]  # excludes today
            bars = _make_bars(hist)
            if len(bars) < 252:
                continue

            avg_vol_20 = float(
                u_df.iloc[idx - 21 : idx - 1]["volume"].mean() or bars[-1].volume or 1
            )
            snap = {
                "last": float(row_today["open"] or bars[-1].close),
                "volume": int(avg_vol_20 * 0.30),  # ~30% into session by 9:45am
                "source": "replay",
            }
            # Pass the historical signal date as now_et so volume-curve fraction
            # is calibrated to 9:45 ET on that day, not the wall-clock replay time.
            d = row_today["date"]
            now_et = datetime(d.year, d.month, d.day, _SCAN_HOUR_ET, _SCAN_MINUTE_ET, tzinfo=ET)

            # ── Minervini check (CALL = stage2, PUT = stage4) ────────────────
            for opt_type_str, check_fn, option_type_enum in [
                ("call", check_stage2, "CALL"),
                ("put", check_stage4, "PUT"),
            ]:
                from core.models import OptionType  # noqa: PLC0415

                ot = OptionType.CALL if opt_type_str == "call" else OptionType.PUT

                stage_ok, failures = check_fn(bars)
                if not stage_ok:
                    continue  # skip — only record stage-passing signals

                # ── Freshness gate ───────────────────────────────────────────
                fresh_ok, fresh_reason, fresh_meta = _passes_freshness_gate(
                    ticker,
                    ot,
                    bars,
                    snap,
                    now_et=now_et,
                    near_miss_context=_NMC,
                )

                # Determine if CALL continuation *would* have rescued (BEFORE state).
                # The BEFORE code admitted if: live_break >= 0.0075 AND rv >= 1.2
                # AND intraday_chg >= 0.005 when freshness fails via late_after_breakout.
                cont_before = False
                if (
                    not fresh_ok
                    and opt_type_str == "call"
                    and "late_after_breakout" in fresh_reason
                ):
                    lbd = float(fresh_meta.get("live_break_distance_pct") or 0)
                    rv = float(fresh_meta.get("volume_ratio") or 0)
                    ich = float(fresh_meta.get("intraday_chg") or 0)
                    cont_before = (
                        lbd >= settings.freshness_gate.call_continuation_break_distance_min
                        and rv >= settings.freshness_gate.call_continuation_volume_ratio_min
                        and ich
                        >= settings.freshness_gate.call_continuation_intraday_follow_through_min
                    )

                # effective BEFORE fresh result: cont rescues override freshness failure
                fresh_ok_before = fresh_ok or cont_before
                fresh_ok_after = fresh_ok  # AFTER: continuation disabled, no rescue

                if not (fresh_ok_before or fresh_ok_after):
                    # Both agree: rejected. Record minimal info.
                    all_records.append(
                        SignalRecord(
                            date=str(today.date()),
                            ticker=ticker,
                            option_type=option_type_enum,
                            stage_pass=True,
                            stage_fail_reasons="",
                            fresh_pass=False,
                            fresh_reason=fresh_reason[:80],
                            cont_exception_before=cont_before,
                            rv_bypass_shadow_admit=bool(fresh_meta.get("rv_bypass_shadow_admit")),
                            rv_bypass_tier=(
                                str(fresh_meta.get("rv_bypass_tier"))
                                if fresh_meta.get("rv_bypass_tier")
                                else None
                            ),
                            break_distance_sanity_reject=bool(
                                fresh_meta.get("break_distance_sanity_reject")
                            ),
                            contract_dte=None,
                            contract_delta=None,
                            contract_mid=None,
                            dte_floor_before=False,
                            dte_floor_after=False,
                            fwd_return_pct=None,
                        )
                    )
                    continue

                # ── Contract selection ───────────────────────────────────────
                opts_today = opts_by_date.get(today)
                contract = None
                if opts_today is not None:
                    contract = _select_contract(
                        opts_today,
                        opt_type_str,
                        dte_min=_DTE_MIN,
                        dte_max=_DTE_MAX,
                        target_delta=_TARGET_DELTA,
                    )

                contract_dte = int(contract["dte"]) if contract is not None else None
                contract_delta = float(contract["delta"]) if contract is not None else None
                contract_mid = _option_mid(contract) if contract is not None else None
                contract_id = str(contract["contract_id"]) if contract is not None else None

                # ── DTE floor decisions ──────────────────────────────────────
                if contract_dte is not None:
                    res_before = check_dte_floor(
                        contract_dte=contract_dte,
                        floor=_DTE_FLOOR_BEFORE,
                        filter_enabled=(_DTE_FLOOR_BEFORE > 0),
                        is_orb_entry=False,
                        orb_has_flow_confirmation=False,
                        allow_short_dte_on_orb=False,
                    )
                    res_after = check_dte_floor(
                        contract_dte=contract_dte,
                        floor=_DTE_FLOOR_AFTER,
                        filter_enabled=True,
                        is_orb_entry=False,
                        orb_has_flow_confirmation=False,
                        allow_short_dte_on_orb=False,
                    )
                    dte_pass_before = fresh_ok_before and res_before.allowed
                    dte_pass_after = fresh_ok_after and res_after.allowed
                else:
                    # No options data — use freshness result only
                    dte_pass_before = fresh_ok_before
                    dte_pass_after = fresh_ok_after

                # ── 5-day forward return ─────────────────────────────────────
                fwd_ret = None
                if contract is not None and contract_mid and contract_mid > 0:
                    future_dates = sorted(d for d in opts_by_date if d > today)
                    if len(future_dates) >= _HOLD_DAYS:
                        exit_key = future_dates[_HOLD_DAYS - 1]
                        exit_df = opts_by_date.get(exit_key)
                        if exit_df is not None:
                            exit_row = exit_df[exit_df["contract_id"] == contract_id]
                            if not exit_row.empty:
                                exit_mid = _option_mid(exit_row.iloc[0])
                                if exit_mid > 0:
                                    fwd_ret = (exit_mid - contract_mid) / contract_mid

                all_records.append(
                    SignalRecord(
                        date=str(today.date()),
                        ticker=ticker,
                        option_type=option_type_enum,
                        stage_pass=True,
                        stage_fail_reasons="",
                        fresh_pass=fresh_ok,
                        fresh_reason=fresh_reason[:80],
                        cont_exception_before=cont_before,
                        rv_bypass_shadow_admit=bool(fresh_meta.get("rv_bypass_shadow_admit")),
                        rv_bypass_tier=(
                            str(fresh_meta.get("rv_bypass_tier"))
                            if fresh_meta.get("rv_bypass_tier")
                            else None
                        ),
                        break_distance_sanity_reject=bool(
                            fresh_meta.get("break_distance_sanity_reject")
                        ),
                        contract_dte=contract_dte,
                        contract_delta=contract_delta,
                        contract_mid=contract_mid,
                        dte_floor_before=dte_pass_before,
                        dte_floor_after=dte_pass_after,
                        fwd_return_pct=round(fwd_ret, 5) if fwd_ret is not None else None,
                    )
                )
                ticker_counts[ticker] += 1

        print(f"  {ticker:8}: {ticker_counts.get(ticker, 0):4d} signals after freshness gate")

    return all_records


# ── Aggregation & reporting ───────────────────────────────────────────────────


def _agg(records: list[SignalRecord], *, before: bool) -> dict:
    admitted = [
        r for r in records if r.stage_pass and (r.dte_floor_before if before else r.dte_floor_after)
    ]
    fwd = [r.fwd_return_pct for r in admitted if r.fwd_return_pct is not None]
    wins = sum(1 for x in fwd if x > 0)
    return {
        "admitted": len(admitted),
        "with_fwd": len(fwd),
        "wins": wins,
        "win_rate": wins / len(fwd) if fwd else None,
        "avg_fwd": sum(fwd) / len(fwd) if fwd else None,
        "total_contracts_pnl": sum(fwd) * 100 if fwd else 0,  # % * 100 = $ per $1 notional
    }


def _count_only_before(records: list[SignalRecord]) -> int:
    """Signals admitted BEFORE but not AFTER (regression introduced by changes)."""
    return sum(1 for r in records if r.stage_pass and r.dte_floor_before and not r.dte_floor_after)


def _count_only_after(records: list[SignalRecord]) -> int:
    """Signals admitted AFTER but not BEFORE (new signals unlocked — none expected here)."""
    return sum(1 for r in records if r.stage_pass and r.dte_floor_after and not r.dte_floor_before)


def _cont_exception_analysis(records: list[SignalRecord]) -> dict:
    """How often the CALL continuation rescue fired."""
    call_fresh_fail = [
        r for r in records if r.stage_pass and r.option_type == "CALL" and not r.fresh_pass
    ]
    rescued = [r for r in call_fresh_fail if r.cont_exception_before]
    rescued_fwd = [r.fwd_return_pct for r in rescued if r.fwd_return_pct is not None]
    rescued_wins = sum(1 for x in rescued_fwd if x > 0)
    return {
        "call_fresh_rejections": len(call_fresh_fail),
        "cont_rescued_before": len(rescued),
        "rescue_rate": len(rescued) / len(call_fresh_fail) if call_fresh_fail else 0,
        "rescued_fwd_n": len(rescued_fwd),
        "rescued_win_rate": rescued_wins / len(rescued_fwd) if rescued_fwd else None,
        "rescued_avg_fwd": sum(rescued_fwd) / len(rescued_fwd) if rescued_fwd else None,
    }


def _rv_bypass_shadow_analysis(records: list[SignalRecord]) -> dict:
    shadowed = [r for r in records if r.stage_pass and r.rv_bypass_shadow_admit]
    tier_counts: dict[str, int] = defaultdict(int)
    for record in shadowed:
        tier_counts[str(record.rv_bypass_tier or "unknown")] += 1
    return {
        "shadowed": len(shadowed),
        "tier_counts": dict(sorted(tier_counts.items())),
        "break_distance_sanity_rejects": sum(
            1 for r in records if r.stage_pass and r.break_distance_sanity_reject
        ),
    }


def _dte_breakdown(records: list[SignalRecord]) -> list[tuple]:
    """BEFORE-admitted signals grouped by DTE bucket."""
    buckets: dict[str, list[float]] = defaultdict(list)
    for r in records:
        if not (r.stage_pass and r.dte_floor_before and r.contract_dte is not None):
            continue
        d = r.contract_dte
        if d < 8:
            bucket = "DTE 0-7"
        elif d < 15:
            bucket = "DTE 8-14"
        elif d < 22:
            bucket = "DTE 15-21"
        elif d < 31:
            bucket = "DTE 22-30"
        else:
            bucket = "DTE 31+"
        if r.fwd_return_pct is not None:
            buckets[bucket].append(r.fwd_return_pct)

    rows = []
    for label in ["DTE 0-7", "DTE 8-14", "DTE 15-21", "DTE 22-30", "DTE 31+"]:
        vals = buckets[label]
        wins = sum(1 for x in vals if x > 0)
        rows.append(
            (
                label,
                len(vals),
                wins,
                f"{100 * wins / len(vals):.0f}%" if vals else "n/a",
                f"{100 * sum(vals) / len(vals):.2f}%" if vals else "n/a",
            )
        )
    return rows


def write_report(records: list[SignalRecord], output_dir: Path) -> None:
    # CSV
    csv_path = output_dir / "replay_filter_impact.csv"
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(SignalRecord._fields)
        writer.writerows(records)
    print(f"\nCSV written: {csv_path}")

    # Filter to only stage-passing records for report
    stage_ok = [r for r in records if r.stage_pass]

    before = _agg(stage_ok, before=True)
    after = _agg(stage_ok, before=False)
    cont = _cont_exception_analysis(stage_ok)
    rv_shadow = _rv_bypass_shadow_analysis(stage_ok)
    dte_bkdn = _dte_breakdown(stage_ok)
    only_before = _count_only_before(stage_ok)
    only_after = _count_only_after(stage_ok)

    def _pct(v: float | None) -> str:
        return f"{v * 100:.2f}%" if v is not None else "n/a"

    lines = [
        "# Filter Impact Replay Report",
        "",
        "## What changed",
        "| Change | Before | After |",
        "|--------|--------|-------|",
        "| DTE floor | disabled (any DTE) | enabled, floor=15 |",
        "| CALL continuation exception | enabled | disabled |",
        "",
        "## Signal flow summary",
        "",
        f"Stage-passing candidates (Minervini): {len(stage_ok):,}  "
        f"(from {len(records):,} total ticker-days)",
        "",
        "### Freshness gate",
        f"- Fresh pass: {sum(1 for r in stage_ok if r.fresh_pass):,}",
        f"- Freshness reject: {sum(1 for r in stage_ok if not r.fresh_pass):,}",
        "",
        "### CALL continuation exception (BEFORE only)",
        f"- CALL fresh rejections: {cont['call_fresh_rejections']:,}",
        f"- Rescued by continuation (BEFORE): {cont['cont_rescued_before']:,}  "
        f"({cont['rescue_rate']:.2%} of CALL fresh rejects)",
        f"- Rescued trades with fwd return: {cont['rescued_fwd_n']}",
        f"- Rescued win rate: {_pct(cont['rescued_win_rate'])}",
        f"- Rescued avg fwd return: {_pct(cont['rescued_avg_fwd'])}",
        "",
        "### RV bypass shadow telemetry",
        f"- Shadow admits: {rv_shadow['shadowed']:,}",
        f"- Shadow admits by tier: {rv_shadow['tier_counts'] or 'none'}",
        f"- Break-distance sanity re-routes: {rv_shadow['break_distance_sanity_rejects']:,}",
        "",
        "### Admitted signals (post freshness + DTE floor)",
        "",
        "| Metric | BEFORE | AFTER | Delta |",
        "|--------|-------:|------:|------:|",
        f"| Signals admitted | {before['admitted']:,} | {after['admitted']:,} | "
        f"{after['admitted'] - before['admitted']:+,} |",
        f"| Only admitted BEFORE (lost) | {only_before} | — | — |",
        f"| Only admitted AFTER (gained) | — | {only_after} | — |",
        f"| Signals with fwd return | {before['with_fwd']} | {after['with_fwd']} | — |",
        f"| Win rate | {_pct(before['win_rate'])} | {_pct(after['win_rate'])} | "
        + (
            f"{(after['win_rate'] - before['win_rate']) * 100:+.1f}pp |"
            if before["win_rate"] is not None and after["win_rate"] is not None
            else "n/a |"
        ),
        f"| Avg 5d fwd return | {_pct(before['avg_fwd'])} | {_pct(after['avg_fwd'])} | "
        + (
            f"{(after['avg_fwd'] - before['avg_fwd']) * 100:+.2f}pp |"
            if before["avg_fwd"] is not None and after["avg_fwd"] is not None
            else "n/a |"
        ),
        "",
        "### DTE bucket breakdown (BEFORE-admitted, fwd return available)",
        "",
        "| DTE Bucket | N | Wins | Win Rate | Avg 5d Return |",
        "|------------|--:|-----:|:--------:|:-------------:|",
    ]
    for bucket, n, wins, wr, avg in dte_bkdn:
        lines.append(f"| {bucket} | {n} | {wins} | {wr} | {avg} |")

    lines += [
        "",
        "### Interpretation",
        "",
        "**DTE floor impact**: Signals with DTE<15 contracts are blocked AFTER.",
        "If their win rate and fwd return are lower than DTE≥15, the floor is beneficial.",
        "",
        "**CALL continuation impact**: If the rescue rate is near 0% or rescued trades",
        "show win rate ≤50% and negative avg return, disabling it has no cost.",
        "",
        "_Generated by scripts/replay_filter_impact.py_",
    ]

    md_path = output_dir / "replay_filter_impact_summary.md"
    md_path.write_text("\n".join(lines))
    print(f"Report written: {md_path}")

    # Print to stdout
    print("\n" + "=" * 70)
    for line in lines:
        print(line)


# ── Entry point ───────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay filter impact on historical signals")
    parser.add_argument("--tickers", nargs="+", default=_DEFAULT_TICKERS)
    parser.add_argument("--start", default=_DEFAULT_START)
    parser.add_argument("--end", default=_DEFAULT_END)
    args = parser.parse_args()

    print(f"Replay: {args.start} → {args.end or 'latest'}")
    print(f"Tickers: {', '.join(args.tickers)}\n")

    records = run_replay(args.tickers, start=args.start, end=args.end)

    out_dir = ROOT / "data" / "analysis"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_report(records, out_dir)


if __name__ == "__main__":
    main()
