"""
Comprehensive analysis of all shadow mode data sources.

Reads HMC shadow, RV bypass shadow, and near-miss rejection CSVs,
computes statistics per lane and cross-source, and prints a structured
text report to stdout.

Usage:
    python scripts/analyze_shadow_data.py
    python scripts/analyze_shadow_data.py --output-csv data/analysis/shadow_summary.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median

DEFAULT_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
HMC_FILE = "hmc_shadow.csv"
RV_FILE = "rv_bypass_shadow.csv"
NM_FILE = "near_miss_rejections.csv"
EARLY_FILE = "early_sector_shadow.csv"
SMALL_SAMPLE = 30


def _safe_float(value: str | None) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def _load_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        print(f"  [warn] {path.name} not found — skipping", file=sys.stderr)
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _extract_date(ts: str) -> str:
    return (ts or "")[:10]


def _unique_dates(rows: list[dict[str, str]], ts_field: str) -> list[str]:
    return sorted({_extract_date(r.get(ts_field, "")) for r in rows} - {""})


def _sample_note(n: int) -> str:
    if n < SMALL_SAMPLE:
        return f"  ** N={n} — too small for reliable conclusions **"
    return ""


def _reason_family(reason: str) -> str:
    return (reason or "").split("(")[0].strip()


def _hhi(counter: Counter) -> float:
    total = sum(counter.values())
    if total == 0:
        return 0.0
    return sum((c / total) ** 2 for c in counter.values())


def _stats_line(label: str, vals: list[float]) -> str:
    if not vals:
        return f"  {label}: n/a"
    return (
        f"  {label}: mean={mean(vals):.4f}  median={median(vals):.4f}  "
        f"min={min(vals):.4f}  max={max(vals):.4f}  N={len(vals)}"
    )


# ── Section 1: HMC Shadow ────────────────────────────────────────────────────


def analyze_hmc(rows: list[dict[str, str]]) -> list[str]:
    lines: list[str] = []
    lines.append("## 1. HMC Shadow Analysis")
    lines.append("")

    if not rows:
        lines.append("  No HMC shadow data found.")
        lines.append("")
        return lines

    dates = _unique_dates(rows, "ts_iso")
    lines.append(
        f"  Rows: {len(rows)}  |  Trading days: {len(dates)}  |  "
        f"Range: {dates[0]} → {dates[-1]}"
    )
    note = _sample_note(len(rows))
    if note:
        lines.append(note)
    lines.append("")

    # Decision distribution
    decisions = Counter(r["decision"] for r in rows)
    total = len(rows)
    lines.append("  Decision distribution:")
    for dec in ["disabled", "reject", "shadow_admit", "admit"]:
        cnt = decisions.get(dec, 0)
        lines.append(f"    {dec:14s}  {cnt:5d}  ({cnt/total:.1%})")

    admit_rows = [r for r in rows if r["decision"] in ("shadow_admit", "admit")]
    admission_rate = len(admit_rows) / total if total else 0
    lines.append(f"  Admission rate (shadow_admit + admit): {admission_rate:.1%}")
    lines.append("")

    # Dedup: unique ticker-date-side events
    dedup_keys = {(_extract_date(r["ts_iso"]), r["ticker"], r["side"]) for r in admit_rows}
    lines.append(
        f"  Unique admit events (ticker-date-side): {len(dedup_keys)}  "
        f"(vs {len(admit_rows)} raw rows)"
    )
    lines.append("")

    # Rejection funnel
    rejects = [r for r in rows if r["decision"] in ("reject", "disabled")]
    reason_counts = Counter(_reason_family(r["reason"]) for r in rejects)
    lines.append("  Top rejection reasons:")
    for reason, cnt in reason_counts.most_common(10):
        lines.append(f"    {cnt:5d}  {reason}")
    lines.append("")

    # Ticker concentration among admits
    if admit_rows:
        ticker_counts = Counter(r["ticker"] for r in admit_rows)
        lines.append("  Ticker concentration (admits):")
        for ticker, cnt in ticker_counts.most_common(5):
            lines.append(f"    {ticker:6s}  {cnt:3d}  ({cnt/len(admit_rows):.0%})")
        top_ticker, top_cnt = ticker_counts.most_common(1)[0]
        if top_cnt / len(admit_rows) > 0.5:
            lines.append(
                f"  !! CONCENTRATION RISK: {top_ticker} = "
                f"{top_cnt/len(admit_rows):.0%} of all admits"
            )
        lines.append("")

        # Admit quality profile
        lines.append("  Admit quality profile:")
        vr = [_safe_float(r["volume_ratio"]) for r in admit_rows]
        vr = [v for v in vr if v is not None]
        lines.append(_stats_line("volume_ratio", vr))
        ic = [_safe_float(r["intraday_chg"]) for r in admit_rows]
        ic = [v for v in ic if v is not None]
        lines.append(_stats_line("intraday_chg", ic))
        bd = [_safe_float(r["live_break_distance"]) for r in admit_rows]
        bd = [v for v in bd if v is not None]
        lines.append(_stats_line("break_distance", bd))
        lines.append("")

        # Tier breakdown
        tiers = Counter(r["tier"] for r in admit_rows if r["tier"])
        lines.append(f"  Tier breakdown: {dict(tiers)}")
    else:
        lines.append("  No admits to analyze.")

    lines.append("")
    return lines


# ── Section 2: RV Bypass Shadow ──────────────────────────────────────────────


def analyze_rv_bypass(rows: list[dict[str, str]]) -> list[str]:
    lines: list[str] = []
    lines.append("## 2. RV Bypass Shadow Analysis")
    lines.append("")

    if not rows:
        lines.append("  No RV bypass shadow data found.")
        lines.append("")
        return lines

    dates = _unique_dates(rows, "ts_iso")
    lines.append(
        f"  Rows: {len(rows)}  |  Trading days: {len(dates)}  |  "
        f"Range: {dates[0]} → {dates[-1]}"
    )
    note = _sample_note(len(rows))
    if note:
        lines.append(note)
    lines.append("")

    # Decision distribution
    decisions = Counter(r["decision"] for r in rows)
    total = len(rows)
    lines.append("  Decision distribution:")
    for dec in ["no_tier", "shadow_admit", "admit"]:
        cnt = decisions.get(dec, 0)
        lines.append(f"    {dec:14s}  {cnt:5d}  ({cnt/total:.1%})")

    admits = [r for r in rows if r["decision"] == "shadow_admit"]
    lines.append(f"  Shadow admit rate: {len(admits)/total:.1%}")
    lines.append("")

    if not admits:
        lines.append("  No shadow admits to analyze.")
        lines.append("")
        return lines

    # Tier distribution
    tier_counts = Counter(r["tier"] for r in admits)
    lines.append("  Tier distribution (shadow admits):")
    for tier, cnt in tier_counts.most_common():
        lines.append(f"    {tier:6s}  {cnt:5d}  ({cnt/len(admits):.1%})")
    lines.append("")

    # Direction confirmation rate
    dir_confirmed = sum(1 for r in admits if _safe_bool(r.get("direction_confirmed")))
    dir_rate = dir_confirmed / len(admits) if admits else 0
    lines.append(f"  Direction confirmed: {dir_confirmed}/{len(admits)} ({dir_rate:.1%})")
    if dir_rate < 0.5:
        lines.append(
            "  !! RED FLAG: <50% direction confirmation — "
            "most shadow admits trade against intraday direction"
        )
    lines.append("")

    # Ticker diversity
    ticker_counts = Counter(r["ticker"] for r in admits)
    hhi = _hhi(ticker_counts)
    lines.append(f"  Unique tickers admitted: {len(ticker_counts)}")
    lines.append(
        f"  HHI (concentration): {hhi:.4f}  "
        f"({'diversified' if hhi < 0.1 else 'moderate' if hhi < 0.25 else 'concentrated'})"
    )
    lines.append("  Top 10 tickers:")
    for ticker, cnt in ticker_counts.most_common(10):
        lines.append(f"    {ticker:6s}  {cnt:3d}")
    lines.append("")

    # Volume ratio stats
    vr_admit = [v for v in (_safe_float(r["volume_ratio"]) for r in admits) if v is not None]
    no_tiers = [r for r in rows if r["decision"] == "no_tier"]
    vr_reject = [v for v in (_safe_float(r["volume_ratio"]) for r in no_tiers) if v is not None]
    lines.append("  Volume ratio comparison:")
    lines.append(_stats_line("admits", vr_admit))
    lines.append(_stats_line("rejects", vr_reject))
    lines.append("")

    # Daily throughput
    daily = Counter(_extract_date(r["ts_iso"]) for r in admits)
    daily_vals = list(daily.values())
    lines.append(
        f"  Daily shadow admits: {' | '.join(f'{d}: {c}' for d, c in sorted(daily.items()))}"
    )
    lines.append(f"  Avg per day: {mean(daily_vals):.1f}")
    lines.append("")

    # Side breakdown
    sides = Counter(r["side"] for r in admits)
    lines.append(f"  Side breakdown: {dict(sides)}")

    # Regime breakdown
    regimes = Counter(r.get("session_regime", "") for r in admits)
    lines.append(f"  Regime breakdown: {dict(regimes)}")
    lines.append("")
    return lines


# ── Section 3: Near-Miss Rejections ──────────────────────────────────────────


def analyze_near_miss(rows: list[dict[str, str]]) -> list[str]:
    lines: list[str] = []
    lines.append("## 3. Near-Miss Rejections Analysis")
    lines.append("")

    if not rows:
        lines.append("  No near-miss data found.")
        lines.append("")
        return lines

    dates = _unique_dates(rows, "timestamp")
    lines.append(
        f"  Rows: {len(rows)}  |  Trading days: {len(dates)}  |  "
        f"Range: {dates[0]} → {dates[-1]}"
    )
    lines.append("")

    # Rejection stage
    stages = Counter(r["reject_stage"] for r in rows)
    lines.append(f"  Rejection stages: {dict(stages)}")
    lines.append("")

    # Top rejection reasons
    reason_counts = Counter(_reason_family(r["reject_reason"]) for r in rows)
    lines.append("  Top rejection reasons:")
    for reason, cnt in reason_counts.most_common(10):
        lines.append(f"    {cnt:5d}  {reason}")
    lines.append("")

    # Side breakdown
    sides = Counter(r["side"] for r in rows)
    lines.append(f"  Side breakdown: {dict(sides)}")
    lines.append("")

    # Forward return analysis
    has_fwd = [r for r in rows if _safe_float(r.get("fwd_30m_return")) is not None]
    lines.append(
        f"  Forward returns available: {len(has_fwd)}/{len(rows)} "
        f"({len(has_fwd)/len(rows):.1%})"
    )
    if has_fwd:
        note = _sample_note(len(has_fwd))
        if note:
            lines.append(note)
    lines.append("")

    for side in ["CALL", "PUT"]:
        side_rows = [r for r in has_fwd if r["side"] == side]
        if not side_rows:
            continue
        returns = [_safe_float(r["fwd_30m_return"]) for r in side_rows]
        returns = [v for v in returns if v is not None]
        if not returns:
            continue
        if side == "CALL":
            wins = sum(1 for r in returns if r > 0)
        else:
            wins = sum(1 for r in returns if r < 0)
        win_rate = wins / len(returns)
        lines.append(f"  {side} near misses (direction-correct 30m):")
        lines.append(
            f"    N={len(returns)}  win_rate={_pct(win_rate)}  "
            f"mean_raw={mean(returns):.4f}  median_raw={median(returns):.4f}"
        )
        note = _sample_note(len(returns))
        if note:
            lines.append(note)
    lines.append("")

    # Near-miss score distribution
    scored = [(r, _safe_float(r.get("near_miss_score"))) for r in rows]
    scored = [(r, s) for r, s in scored if s is not None]
    buckets: dict[str, int] = {">=0.8": 0, "0.6-0.8": 0, "0.4-0.6": 0, "<0.4": 0}
    for _, s in scored:
        if s >= 0.8:
            buckets[">=0.8"] += 1
        elif s >= 0.6:
            buckets["0.6-0.8"] += 1
        elif s >= 0.4:
            buckets["0.4-0.6"] += 1
        else:
            buckets["<0.4"] += 1
    lines.append(f"  Near-miss score distribution ({len(scored)} scored):")
    for bucket, cnt in buckets.items():
        lines.append(f"    {bucket:8s}  {cnt:5d}")
    lines.append("")

    # High-score profitability
    high_score_fwd = [r for r in has_fwd if (_safe_float(r.get("near_miss_score")) or 0) >= 0.8]
    lines.append(f"  High-score (>=0.8) with forward returns: {len(high_score_fwd)}")
    if high_score_fwd:
        for side in ["CALL", "PUT"]:
            side_rows = [r for r in high_score_fwd if r["side"] == side]
            if not side_rows:
                continue
            returns = [_safe_float(r["fwd_30m_return"]) for r in side_rows]
            returns = [v for v in returns if v is not None]
            if not returns:
                continue
            if side == "CALL":
                wins = sum(1 for r in returns if r > 0)
            else:
                wins = sum(1 for r in returns if r < 0)
            win_rate = wins / len(returns) if returns else 0
            lines.append(
                f"    {side}: N={len(returns)}  "
                f"dir_correct_win_rate={_pct(win_rate)}  "
                f"mean_raw={mean(returns):.4f}"
            )
    lines.append("")

    # Regret analysis
    regrets: list[tuple[str, str, float, float]] = []
    for r in high_score_fwd:
        fwd = _safe_float(r["fwd_30m_return"])
        score = _safe_float(r.get("near_miss_score")) or 0
        if fwd is None:
            continue
        if (r["side"] == "CALL" and fwd > 0) or (r["side"] == "PUT" and fwd < 0):
            regrets.append((r["symbol"], r["side"], score, fwd))

    regrets.sort(key=lambda x: abs(x[3]), reverse=True)
    lines.append(f"  Regret trades (high-score + profitable direction): {len(regrets)}")
    if regrets:
        lines.append("  Top regret trades (would have been profitable):")
        for sym, side, score, fwd in regrets[:10]:
            lines.append(f"    {sym:6s} {side:4s}  score={score:.2f}  " f"fwd_30m={fwd:+.4f}")
    lines.append("")

    # Flow confirmation analysis
    flow_yes = [r for r in has_fwd if _safe_bool(r.get("flow_primary_detected"))]
    flow_no = [r for r in has_fwd if not _safe_bool(r.get("flow_primary_detected"))]
    if flow_yes and flow_no:
        fy_returns = [_safe_float(r["fwd_30m_return"]) for r in flow_yes]
        fy_returns = [v for v in fy_returns if v is not None]
        fn_returns = [_safe_float(r["fwd_30m_return"]) for r in flow_no]
        fn_returns = [v for v in fn_returns if v is not None]
        lines.append("  Flow confirmation comparison (raw 30m return):")
        if fy_returns:
            lines.append(
                f"    With flow:    N={len(fy_returns)}  "
                f"mean={mean(fy_returns):.4f}  median={median(fy_returns):.4f}"
            )
        if fn_returns:
            lines.append(
                f"    Without flow: N={len(fn_returns)}  "
                f"mean={mean(fn_returns):.4f}  median={median(fn_returns):.4f}"
            )
    lines.append("")
    return lines


# ── Section 4: Cross-Source Summary ──────────────────────────────────────────


def analyze_cross_source(
    hmc_rows: list[dict[str, str]],
    rv_rows: list[dict[str, str]],
    nm_rows: list[dict[str, str]],
) -> list[str]:
    lines: list[str] = []
    lines.append("## 4. Cross-Source Summary")
    lines.append("")

    # Daily signal volume
    daily_signals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for r in hmc_rows:
        if r["decision"] in ("shadow_admit", "admit"):
            d = _extract_date(r["ts_iso"])
            daily_signals[d]["hmc"] += 1

    for r in rv_rows:
        if r["decision"] == "shadow_admit":
            d = _extract_date(r["ts_iso"])
            daily_signals[d]["rv"] += 1

    for r in nm_rows:
        score = _safe_float(r.get("near_miss_score"))
        if score is not None and score >= 0.8:
            d = _extract_date(r.get("timestamp", ""))
            daily_signals[d]["nm_high"] += 1

    if daily_signals:
        lines.append("  Daily shadow signal volume:")
        lines.append(f"  {'Date':12s} {'HMC':>5s} {'RV':>5s} {'NM≥0.8':>7s} {'Total':>6s}")
        lines.append(f"  {'-'*12} {'-'*5} {'-'*5} {'-'*7} {'-'*6}")
        for d in sorted(daily_signals):
            h = daily_signals[d].get("hmc", 0)
            r = daily_signals[d].get("rv", 0)
            n = daily_signals[d].get("nm_high", 0)
            lines.append(f"  {d:12s} {h:5d} {r:5d} {n:7d} {h+r+n:6d}")
    lines.append("")

    # Readiness scorecard
    lines.append("  Readiness Scorecard:")
    lines.append(
        f"  {'Lane':14s} {'Days':>5s} {'Signals':>8s} {'WinRate':>8s} "
        f"{'DirConf':>8s} {'Diverse':>8s} {'Ready':>6s}"
    )
    lines.append(f"  {'-'*14} {'-'*5} {'-'*8} {'-'*8} {'-'*8} {'-'*8} {'-'*6}")

    # HMC
    hmc_admits = [r for r in hmc_rows if r["decision"] in ("shadow_admit", "admit")]
    hmc_dates = _unique_dates(hmc_rows, "ts_iso")
    _readiness_row("HMC", hmc_dates, hmc_admits, lines, has_direction=False, ticker_field="ticker")

    # RV Bypass
    rv_admits = [r for r in rv_rows if r["decision"] == "shadow_admit"]
    rv_dates = _unique_dates(rv_rows, "ts_iso")
    _readiness_row(
        "RV Bypass", rv_dates, rv_admits, lines, has_direction=True, ticker_field="ticker"
    )

    # Near-miss (high-score)
    nm_high = [r for r in nm_rows if (_safe_float(r.get("near_miss_score")) or 0) >= 0.8]
    nm_dates = _unique_dates(nm_rows, "timestamp")
    _readiness_row(
        "Near-Miss≥0.8", nm_dates, nm_high, lines, has_direction=False, ticker_field="symbol"
    )

    # Early sector
    lines.append(
        f"  {'Early Sector':14s} {'—':>5s} {'—':>8s} {'—':>8s} "
        f"{'—':>8s} {'—':>8s} {'no data':>6s}"
    )

    lines.append("")
    lines.append(
        "  Readiness criteria: ≥5 trading days, >50% win rate (where "
        "measurable), >50% direction confirmed, HHI < 0.25"
    )
    lines.append("")
    return lines


def _readiness_row(
    lane: str,
    dates: list[str],
    admits: list[dict[str, str]],
    lines: list[str],
    *,
    has_direction: bool,
    ticker_field: str,
) -> None:
    days = len(dates)
    n_signals = len(admits)
    days_ok = days >= 5

    # Win rate — only for near-miss rows that have fwd returns
    win_str = "—"
    win_ok = True
    fwd_rows = [r for r in admits if _safe_float(r.get("fwd_30m_return")) is not None]
    if fwd_rows:
        wins = 0
        for r in fwd_rows:
            fwd = _safe_float(r["fwd_30m_return"])
            side = r.get("side", "")
            if side == "CALL" and fwd and fwd > 0:
                wins += 1
            elif side == "PUT" and fwd and fwd < 0:
                wins += 1
        wr = wins / len(fwd_rows) if fwd_rows else 0
        win_str = _pct(wr)
        win_ok = wr > 0.5

    # Direction confirmation
    dir_str = "—"
    dir_ok = True
    if has_direction and admits:
        confirmed = sum(1 for r in admits if _safe_bool(r.get("direction_confirmed")))
        dr = confirmed / len(admits)
        dir_str = _pct(dr)
        dir_ok = dr > 0.5

    # Diversity
    div_str = "—"
    div_ok = True
    if admits:
        tc = Counter(r.get(ticker_field, "") for r in admits)
        hhi = _hhi(tc)
        div_str = f"{hhi:.3f}"
        div_ok = hhi < 0.25

    all_ok = days_ok and win_ok and dir_ok and div_ok
    if days < 5 or n_signals < 10:
        ready = "insuf"
    elif all_ok:
        ready = "YES"
    else:
        ready = "NO"

    lines.append(
        f"  {lane:14s} {days:5d} {n_signals:8d} {win_str:>8s} "
        f"{dir_str:>8s} {div_str:>8s} {ready:>6s}"
    )


# ── CSV Summary Output ───────────────────────────────────────────────────────


def write_summary_csv(
    path: Path,
    hmc_rows: list[dict[str, str]],
    rv_rows: list[dict[str, str]],
    nm_rows: list[dict[str, str]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    hmc_admits = [r for r in hmc_rows if r["decision"] in ("shadow_admit", "admit")]
    rv_admits = [r for r in rv_rows if r["decision"] == "shadow_admit"]

    rv_dir_rate = ""
    if rv_admits:
        confirmed = sum(1 for r in rv_admits if _safe_bool(r.get("direction_confirmed")))
        rv_dir_rate = f"{confirmed / len(rv_admits):.4f}"

    nm_fwd = [r for r in nm_rows if _safe_float(r.get("fwd_30m_return")) is not None]
    call_fwd = [r for r in nm_fwd if r["side"] == "CALL"]
    put_fwd = [r for r in nm_fwd if r["side"] == "PUT"]

    def _wr(rows: list[dict[str, str]], side: str) -> str:
        if not rows:
            return ""
        returns = [_safe_float(r["fwd_30m_return"]) for r in rows]
        returns = [v for v in returns if v is not None]
        if not returns:
            return ""
        if side == "CALL":
            wins = sum(1 for r in returns if r > 0)
        else:
            wins = sum(1 for r in returns if r < 0)
        return f"{wins / len(returns):.4f}"

    high_score = [r for r in nm_rows if (_safe_float(r.get("near_miss_score")) or 0) >= 0.8]

    row = {
        "report_date": datetime.now().strftime("%Y-%m-%d"),
        "hmc_rows": len(hmc_rows),
        "hmc_trading_days": len(_unique_dates(hmc_rows, "ts_iso")),
        "hmc_admit_count": len(hmc_admits),
        "rv_rows": len(rv_rows),
        "rv_trading_days": len(_unique_dates(rv_rows, "ts_iso")),
        "rv_shadow_admit_count": len(rv_admits),
        "rv_direction_confirmed_rate": rv_dir_rate,
        "nm_rows": len(nm_rows),
        "nm_trading_days": len(_unique_dates(nm_rows, "timestamp")),
        "nm_call_30m_win_rate": _wr(call_fwd, "CALL"),
        "nm_put_30m_win_rate": _wr(put_fwd, "PUT"),
        "nm_high_score_count": len(high_score),
    }

    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(row.keys()))
        writer.writeheader()
        writer.writerow(row)

    print(f"\n  Summary CSV written to {path}", file=sys.stderr)


# ── Main ─────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Comprehensive analysis of all shadow mode data sources."
    )
    parser.add_argument(
        "--log-dir", default=str(DEFAULT_LOG_DIR), help="Directory containing shadow CSV files"
    )
    parser.add_argument("--output-csv", help="Optional path for summary metrics CSV")
    args = parser.parse_args()

    log_dir = Path(args.log_dir)

    hmc_rows = _load_csv(log_dir / HMC_FILE)
    rv_rows = _load_csv(log_dir / RV_FILE)
    nm_rows = _load_csv(log_dir / NM_FILE)
    _load_csv(log_dir / EARLY_FILE)  # check existence, warn if missing

    report: list[str] = []
    report.append("# Shadow Mode Data Analysis Report")
    report.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    report.append("")

    report.extend(analyze_hmc(hmc_rows))
    report.extend(analyze_rv_bypass(rv_rows))
    report.extend(analyze_near_miss(nm_rows))
    report.extend(analyze_cross_source(hmc_rows, rv_rows, nm_rows))

    print("\n".join(report))

    if args.output_csv:
        write_summary_csv(Path(args.output_csv), hmc_rows, rv_rows, nm_rows)


if __name__ == "__main__":
    main()
