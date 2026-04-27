from __future__ import annotations

import argparse
import csv
import json
import random
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import mean, median
from typing import Any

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


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def _money(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"${value:,.0f}"


@dataclass(frozen=True, slots=True)
class MarketScenario:
    name: str
    symbol: str
    sector_heat: float
    sector_vs_qqq: float
    sector_breadth: float
    catalyst_score: float
    distance_to_20d_high: float
    intraday_chg: float
    rvol: float
    above_vwap: bool
    orb_break: bool
    orb_volume_ratio: float
    option_spread_pct: float
    gross_capacity_used_pct: float
    is_leveraged_etf: bool = False
    notes: str = ""


@dataclass(frozen=True, slots=True)
class ScenarioDecision:
    name: str
    symbol: str
    decision: str
    score: float
    size_mult: float
    reason_codes: list[str]
    sampled_underlying_30m: float | None
    sampled_option_30m: float | None


@dataclass(slots=True)
class ReferenceDistributions:
    same_bar_underlying_30m: list[float]
    recent_impulse_underlying_30m: list[float]
    unclassified_underlying_30m: list[float]
    same_bar_option_30m: list[float]
    recent_impulse_option_30m: list[float]
    unclassified_option_30m: list[float]


def _load_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def load_reference_distributions(path: Path) -> ReferenceDistributions:
    rows = _load_csv(path)
    if not rows:
        raise ValueError(
            f"Reference CSV at '{path}' is missing or empty — "
            "cannot run scenario simulation without outcome distributions."
        )
    buckets: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        mode = str(row.get("hm_mode") or "unclassified_hm")
        underlying = _safe_float(row.get("close_return_30m"))
        option = _safe_float(row.get("option_return_30m"))
        if underlying is not None:
            buckets[mode]["underlying"].append(underlying)
        if option is not None:
            buckets[mode]["option"].append(option)

    return ReferenceDistributions(
        same_bar_underlying_30m=buckets["same_bar_extreme_flow"]["underlying"],
        recent_impulse_underlying_30m=buckets["recent_impulse_memory"]["underlying"],
        unclassified_underlying_30m=buckets["unclassified_hm"]["underlying"],
        same_bar_option_30m=buckets["same_bar_extreme_flow"]["option"],
        recent_impulse_option_30m=buckets["recent_impulse_memory"]["option"],
        unclassified_option_30m=buckets["unclassified_hm"]["option"],
    )


def _sample(values: list[float], rng: random.Random) -> float | None:
    if not values:
        return None
    return rng.choice(values)


def _resolve_distribution_key(scenario: MarketScenario) -> str:
    if scenario.orb_break and scenario.orb_volume_ratio >= 1.3 and scenario.rvol >= 25:
        return "same_bar"
    if scenario.rvol >= 25:
        return "recent_impulse"
    return "unclassified"


def sample_outcome(
    scenario: MarketScenario,
    refs: ReferenceDistributions,
    rng: random.Random,
) -> tuple[float | None, float | None]:
    key = _resolve_distribution_key(scenario)
    if key == "same_bar":
        return (
            _sample(refs.same_bar_underlying_30m, rng),
            _sample(refs.same_bar_option_30m, rng),
        )
    if key == "recent_impulse":
        return (
            _sample(refs.recent_impulse_underlying_30m, rng),
            _sample(refs.recent_impulse_option_30m, rng),
        )
    return (
        _sample(refs.unclassified_underlying_30m, rng),
        _sample(refs.unclassified_option_30m, rng),
    )


def evaluate_scenario(
    scenario: MarketScenario,
    refs: ReferenceDistributions,
    rng: random.Random,
    *,
    min_entry_score: float,
) -> ScenarioDecision:
    reason_codes: list[str] = []

    if scenario.sector_heat < 70:
        reason_codes.append("sector_heat_below_70")
    if scenario.sector_vs_qqq <= 0:
        reason_codes.append("sector_not_outperforming_qqq")
    if scenario.sector_breadth < 0.60:
        reason_codes.append("sector_breadth_below_60pct")
    if scenario.distance_to_20d_high < -0.02:
        reason_codes.append("too_far_below_20d_high")
    if scenario.distance_to_20d_high > 0.01:
        reason_codes.append("already_extended")
    if scenario.intraday_chg < 0.003:
        reason_codes.append("intraday_move_below_0_3pct")
    if scenario.rvol < 1.2:
        reason_codes.append("rvol_below_1_2x")
    if not scenario.above_vwap:
        reason_codes.append("below_vwap")
    if not scenario.orb_break:
        reason_codes.append("orb_not_triggered")
    if scenario.orb_volume_ratio < 1.3:
        reason_codes.append("orb_volume_below_1_3x")
    if scenario.option_spread_pct > 0.08:
        reason_codes.append("option_spread_too_wide")
    if scenario.gross_capacity_used_pct >= 0.75:
        reason_codes.append("risk_capacity_reserved_or_full")
    if scenario.is_leveraged_etf:
        reason_codes.append("leveraged_etf_options_blocked")

    score = 0.0
    score += min(max((scenario.sector_heat - 50.0) / 50.0, 0.0), 1.0) * 25.0
    score += min(max(scenario.sector_vs_qqq / 0.03, 0.0), 1.0) * 15.0
    score += min(max((scenario.sector_breadth - 0.50) / 0.50, 0.0), 1.0) * 15.0
    score += min(max(scenario.catalyst_score / 100.0, 0.0), 1.0) * 10.0
    score += min(max(scenario.rvol / 5.0, 0.0), 1.0) * 10.0
    score += 10.0 if -0.02 <= scenario.distance_to_20d_high <= 0.01 else 0.0
    score += 10.0 if scenario.orb_break else 0.0
    score += min(max((scenario.orb_volume_ratio - 1.0) / 1.0, 0.0), 1.0) * 5.0

    if score < min_entry_score:
        reason_codes.append("score_below_entry_threshold")

    hard_blocks = {
        "sector_heat_below_70",
        "sector_not_outperforming_qqq",
        "sector_breadth_below_60pct",
        "too_far_below_20d_high",
        "already_extended",
        "intraday_move_below_0_3pct",
        "rvol_below_1_2x",
        "below_vwap",
        "orb_not_triggered",
        "orb_volume_below_1_3x",
        "option_spread_too_wide",
        "leveraged_etf_options_blocked",
        "score_below_entry_threshold",
    }
    capacity_block = "risk_capacity_reserved_or_full" in reason_codes
    blocked = any(code in hard_blocks for code in reason_codes)

    if blocked:
        decision = "skip"
        size_mult = 0.0
        underlying, option = None, None
    elif capacity_block:
        decision = "watchlist_reserved_capacity"
        size_mult = 0.0
        underlying, option = sample_outcome(scenario, refs, rng)
    else:
        decision = "starter_entry"
        size_mult = 0.25
        if scenario.gross_capacity_used_pct > 0.50:
            size_mult *= 0.5
        underlying, option = sample_outcome(scenario, refs, rng)

    return ScenarioDecision(
        name=scenario.name,
        symbol=scenario.symbol,
        decision=decision,
        score=round(score, 2),
        size_mult=round(size_mult, 3),
        reason_codes=reason_codes,
        sampled_underlying_30m=underlying,
        sampled_option_30m=option,
    )


def baseline_scenarios() -> list[MarketScenario]:
    return [
        MarketScenario(
            name="clean_hot_sector_orb_amd",
            symbol="AMD",
            sector_heat=84,
            sector_vs_qqq=0.018,
            sector_breadth=0.72,
            catalyst_score=70,
            distance_to_20d_high=-0.008,
            intraday_chg=0.012,
            rvol=2.4,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=1.55,
            option_spread_pct=0.045,
            gross_capacity_used_pct=0.30,
            notes="Ideal first rollout case.",
        ),
        MarketScenario(
            name="hot_sector_but_no_orb",
            symbol="INTC",
            sector_heat=82,
            sector_vs_qqq=0.015,
            sector_breadth=0.68,
            catalyst_score=65,
            distance_to_20d_high=-0.006,
            intraday_chg=0.009,
            rvol=2.0,
            above_vwap=True,
            orb_break=False,
            orb_volume_ratio=1.05,
            option_spread_pct=0.035,
            gross_capacity_used_pct=0.25,
            notes="Should watch, not trade.",
        ),
        MarketScenario(
            name="single_stock_move_weak_sector",
            symbol="AMD",
            sector_heat=58,
            sector_vs_qqq=-0.004,
            sector_breadth=0.42,
            catalyst_score=35,
            distance_to_20d_high=-0.004,
            intraday_chg=0.015,
            rvol=3.2,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=1.8,
            option_spread_pct=0.04,
            gross_capacity_used_pct=0.25,
            notes="Blocks the isolated-name chase.",
        ),
        MarketScenario(
            name="already_extended_soxl",
            symbol="SOXL",
            sector_heat=91,
            sector_vs_qqq=0.035,
            sector_breadth=0.80,
            catalyst_score=85,
            distance_to_20d_high=0.055,
            intraday_chg=0.09,
            rvol=5.5,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=2.2,
            option_spread_pct=0.075,
            gross_capacity_used_pct=0.30,
            is_leveraged_etf=True,
            notes="Avoids chasing leveraged ETF after the move.",
        ),
        MarketScenario(
            name="wide_spread_soxl_otherwise_good",
            symbol="SOXL",
            sector_heat=86,
            sector_vs_qqq=0.022,
            sector_breadth=0.74,
            catalyst_score=75,
            distance_to_20d_high=-0.007,
            intraday_chg=0.018,
            rvol=3.8,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=1.65,
            option_spread_pct=0.095,
            gross_capacity_used_pct=0.30,
            is_leveraged_etf=True,
            notes="Forces shares/skip instead of bad option fill.",
        ),
        MarketScenario(
            name="crowded_book_top_ranked_intc",
            symbol="INTC",
            sector_heat=88,
            sector_vs_qqq=0.026,
            sector_breadth=0.78,
            catalyst_score=90,
            distance_to_20d_high=-0.004,
            intraday_chg=0.021,
            rvol=4.5,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=1.7,
            option_spread_pct=0.025,
            gross_capacity_used_pct=0.82,
            notes="Should not force trade; should reserve/replace via opportunity control.",
        ),
        MarketScenario(
            name="fakeout_below_vwap",
            symbol="MU",
            sector_heat=79,
            sector_vs_qqq=0.012,
            sector_breadth=0.64,
            catalyst_score=60,
            distance_to_20d_high=-0.01,
            intraday_chg=0.006,
            rvol=1.8,
            above_vwap=False,
            orb_break=True,
            orb_volume_ratio=1.35,
            option_spread_pct=0.05,
            gross_capacity_used_pct=0.35,
            notes="ORB alone is not enough.",
        ),
        MarketScenario(
            name="extreme_flow_same_bar",
            symbol="INTC",
            sector_heat=90,
            sector_vs_qqq=0.028,
            sector_breadth=0.82,
            catalyst_score=95,
            distance_to_20d_high=-0.002,
            intraday_chg=0.032,
            rvol=31.0,
            above_vwap=True,
            orb_break=True,
            orb_volume_ratio=2.4,
            option_spread_pct=0.03,
            gross_capacity_used_pct=0.40,
            notes="Fast tape case; should be tiny starter only.",
        ),
    ]


def generate_random_scenarios(count: int, rng: random.Random) -> list[MarketScenario]:
    symbols = ["AMD", "INTC", "MU", "NVDA", "SOXL"]
    scenarios: list[MarketScenario] = []
    for idx in range(count):
        hot = rng.random() < 0.45
        symbol = rng.choice(symbols)
        is_leveraged = symbol == "SOXL"
        sector_heat = rng.uniform(70, 96) if hot else rng.uniform(35, 72)
        sector_vs_qqq = rng.uniform(0.002, 0.04) if hot else rng.uniform(-0.02, 0.012)
        breadth = rng.uniform(0.60, 0.92) if hot else rng.uniform(0.25, 0.67)
        catalyst = rng.uniform(55, 100) if hot else rng.uniform(0, 70)
        distance = rng.triangular(-0.06, 0.05, -0.006)
        intraday = rng.triangular(-0.02, 0.08, 0.008)
        rvol = min(80.0, rng.lognormvariate(0.8 if hot else 0.1, 0.9))
        above_vwap = rng.random() < (0.78 if hot else 0.48)
        orb_break = rng.random() < (0.65 if hot else 0.35)
        orb_volume = rng.uniform(1.0, 2.8) if orb_break else rng.uniform(0.4, 1.2)
        spread = rng.uniform(0.02, 0.07)
        if is_leveraged:
            spread = rng.uniform(0.04, 0.14)
        capacity = rng.betavariate(2, 3)
        scenarios.append(
            MarketScenario(
                name=f"random_{idx:04d}",
                symbol=symbol,
                sector_heat=sector_heat,
                sector_vs_qqq=sector_vs_qqq,
                sector_breadth=breadth,
                catalyst_score=catalyst,
                distance_to_20d_high=distance,
                intraday_chg=intraday,
                rvol=rvol,
                above_vwap=above_vwap,
                orb_break=orb_break,
                orb_volume_ratio=orb_volume,
                option_spread_pct=spread,
                gross_capacity_used_pct=capacity,
                is_leveraged_etf=is_leveraged,
            )
        )
    return scenarios


def summarize_decisions(decisions: list[ScenarioDecision]) -> dict[str, Any]:
    by_decision = Counter(item.decision for item in decisions)
    entries = [item for item in decisions if item.decision == "starter_entry"]
    reserved = [item for item in decisions if item.decision == "watchlist_reserved_capacity"]
    skipped = [item for item in decisions if item.decision == "skip"]
    option_outcomes = [
        item.sampled_option_30m for item in entries if item.sampled_option_30m is not None
    ]
    underlying_outcomes = [
        item.sampled_underlying_30m for item in entries if item.sampled_underlying_30m is not None
    ]
    reason_counts = Counter(code for item in decisions for code in item.reason_codes)
    return {
        "total": len(decisions),
        "by_decision": dict(by_decision),
        "entries": len(entries),
        "reserved": len(reserved),
        "skipped": len(skipped),
        "entry_rate": len(entries) / len(decisions) if decisions else 0.0,
        "avg_entry_score": mean([item.score for item in entries]) if entries else None,
        "median_entry_score": median([item.score for item in entries]) if entries else None,
        "avg_sampled_underlying_30m": mean(underlying_outcomes) if underlying_outcomes else None,
        "avg_sampled_option_30m": mean(option_outcomes) if option_outcomes else None,
        "sampled_option_positive_rate": (
            sum(1 for value in option_outcomes if value > 0) / len(option_outcomes)
            if option_outcomes
            else None
        ),
        "top_reason_codes": reason_counts.most_common(12),
    }


def write_markdown(
    *,
    path: Path,
    summary: dict[str, Any],
    baseline_decisions: list[ScenarioDecision],
    random_decisions: list[ScenarioDecision],
    refs: ReferenceDistributions,
) -> None:
    lines: list[str] = []
    lines.append("# Early Sector Momentum Synthetic Scenario Playback")
    lines.append("")
    lines.append("This playback stress-tests the proposed sector heat + early entry + ORB lane.")
    lines.append(
        "Outcomes are sampled from local high-momentum validation distributions, so this is a strategy-shape test, not a price-perfect replay."
    )
    lines.append("")
    lines.append("## Reference Sample")
    lines.append("")
    lines.append(f"- same-bar underlying samples: `{len(refs.same_bar_underlying_30m)}`")
    lines.append(
        f"- recent-impulse underlying samples: `{len(refs.recent_impulse_underlying_30m)}`"
    )
    lines.append(f"- unclassified underlying samples: `{len(refs.unclassified_underlying_30m)}`")
    lines.append(f"- same-bar option samples: `{len(refs.same_bar_option_30m)}`")
    lines.append(f"- recent-impulse option samples: `{len(refs.recent_impulse_option_30m)}`")
    lines.append(f"- unclassified option samples: `{len(refs.unclassified_option_30m)}`")
    lines.append("")
    lines.append("## Aggregate Result")
    lines.append("")
    lines.append(f"- total scenarios: `{summary['total']}`")
    lines.append(f"- decisions: `{summary['by_decision']}`")
    lines.append(f"- entry rate: `{summary['entry_rate']:.2%}`")
    lines.append(f"- avg entry score: `{summary['avg_entry_score']}`")
    lines.append(f"- median entry score: `{summary['median_entry_score']}`")
    lines.append(f"- avg sampled underlying 30m: `{_pct(summary['avg_sampled_underlying_30m'])}`")
    lines.append(f"- avg sampled option 30m: `{_pct(summary['avg_sampled_option_30m'])}`")
    lines.append(
        f"- sampled option positive rate: `{_pct(summary['sampled_option_positive_rate'])}`"
    )
    lines.append("")
    lines.append("Top block/reason codes:")
    for code, count in summary["top_reason_codes"]:
        lines.append(f"- `{code}`: `{count}`")
    lines.append("")
    lines.append("## Hand-Built Scenarios")
    lines.append("")
    lines.append(
        "| Scenario | Symbol | Decision | Score | Size | Reasons | Sampled Underlying 30m | Sampled Option 30m |"
    )
    lines.append("|---|---|---:|---:|---:|---|---:|---:|")
    for item in baseline_decisions:
        lines.append(
            "| "
            + " | ".join(
                [
                    item.name,
                    item.symbol,
                    item.decision,
                    f"{item.score:.2f}",
                    f"{item.size_mult:.2f}",
                    ", ".join(item.reason_codes) or "ok",
                    _pct(item.sampled_underlying_30m),
                    _pct(item.sampled_option_30m),
                ]
            )
            + " |"
        )
    lines.append("")
    lines.append("## Random Scenario Notes")
    lines.append("")
    random_entries = [item for item in random_decisions if item.decision == "starter_entry"]
    random_reserved = [
        item for item in random_decisions if item.decision == "watchlist_reserved_capacity"
    ]
    lines.append(f"- random starter entries: `{len(random_entries)}`")
    lines.append(f"- random capacity-reserved watchlist cases: `{len(random_reserved)}`")
    lines.append("")
    lines.append("Top 10 random starter entries by score:")
    lines.append("")
    lines.append("| Scenario | Symbol | Score | Size | Underlying 30m | Option 30m |")
    lines.append("|---|---|---:|---:|---:|---:|")
    for item in sorted(random_entries, key=lambda row: row.score, reverse=True)[:10]:
        lines.append(
            f"| {item.name} | {item.symbol} | {item.score:.2f} | {item.size_mult:.2f} | "
            f"{_pct(item.sampled_underlying_30m)} | {_pct(item.sampled_option_30m)} |"
        )
    lines.append("")
    lines.append("## Interpretation")
    lines.append("")
    lines.append(
        "- The gates are selective by design; many hot-looking scenarios are skipped until ORB, VWAP, spread, and capacity agree."
    )
    lines.append(
        "- SOXL-style leveraged ETF cases are frequently blocked by extension or option-spread rules, which is desirable for the first rollout."
    )
    lines.append("- Capacity-reserved cases validate the need for top-N ranking before execution.")
    lines.append(
        "- Sampled option outcomes remain noisy, so starter size should stay small even when sector/ORB quality is high."
    )
    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Synthetic scenario playback for early sector momentum + ORB."
    )
    parser.add_argument(
        "--reference",
        default="data/analysis/high_momentum_validation_playback_20260425.csv",
    )
    parser.add_argument("--random-scenarios", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20260425)
    parser.add_argument("--min-entry-score", type=float, default=70.0)
    parser.add_argument(
        "--output-json",
        default="data/analysis/early_sector_scenario_playback_20260425.json",
    )
    parser.add_argument(
        "--output-md",
        default="data/analysis/early_sector_scenario_playback_20260425.md",
    )
    args = parser.parse_args()

    rng = random.Random(args.seed)
    refs = load_reference_distributions(PROJECT_ROOT / args.reference)
    scenarios = baseline_scenarios()
    random_scenarios = generate_random_scenarios(args.random_scenarios, rng)

    baseline_decisions = [
        evaluate_scenario(item, refs, rng, min_entry_score=args.min_entry_score)
        for item in scenarios
    ]
    random_decisions = [
        evaluate_scenario(item, refs, rng, min_entry_score=args.min_entry_score)
        for item in random_scenarios
    ]
    all_decisions = baseline_decisions + random_decisions
    summary = summarize_decisions(all_decisions)

    output = {
        "seed": args.seed,
        "reference": args.reference,
        "min_entry_score": args.min_entry_score,
        "summary": summary,
        "baseline_decisions": [asdict(item) for item in baseline_decisions],
        "random_decisions": [asdict(item) for item in random_decisions],
    }
    output_json = PROJECT_ROOT / args.output_json
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(output, indent=2) + "\n")

    write_markdown(
        path=PROJECT_ROOT / args.output_md,
        summary=summary,
        baseline_decisions=baseline_decisions,
        random_decisions=random_decisions,
        refs=refs,
    )
    print(json.dumps(summary, indent=2))
    print(f"Wrote {output_json}")
    print(f"Wrote {PROJECT_ROOT / args.output_md}")


if __name__ == "__main__":
    main()
