"""
Append forward underlying returns to the mega-cap same-bar override CSV,
compare results against SPY, and save a learning review artifact.

Usage:
    venv/bin/python scripts/enrich_mega_cap_override_report.py
    venv/bin/python scripts/enrich_mega_cap_override_report.py --input logs/mega_cap_same_bar_overrides.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from engine.mega_cap_override_tracker import (
    MEGA_CAP_OVERRIDE_LEARNING_CSV_PATH,
    MEGA_CAP_OVERRIDE_LEARNING_JSON_PATH,
    MEGA_CAP_OVERRIDE_REPORT_PATH,
    build_mega_cap_override_learning_payload,
    build_mega_cap_override_learning_recommendations,
    enrich_mega_cap_override_rows,
    render_mega_cap_override_learning_report,
    save_mega_cap_override_learning_review,
    summarize_enriched_mega_cap_override_rows,
)


async def _run(
    input_path: Path,
    output_path: Path,
    *,
    benchmark_symbol: str,
) -> None:
    if not input_path.exists():
        print(f"No mega-cap override log found at {input_path}; " "nothing to enrich yet.")
        return

    with input_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    if not rows:
        print(f"Mega-cap override log is empty at {input_path}; " "nothing to enrich yet.")
        return

    enriched = await enrich_mega_cap_override_rows(
        rows,
        fetch_bars=execution_broker.get_bars,
        benchmark_symbol=benchmark_symbol,
    )
    fieldnames = list(enriched[0].keys()) if enriched else []

    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched)

    summary = summarize_enriched_mega_cap_override_rows(
        enriched,
        benchmark_symbol=benchmark_symbol,
    )
    recommendations = build_mega_cap_override_learning_recommendations(
        enriched,
        benchmark_symbol=benchmark_symbol,
    )
    payload = build_mega_cap_override_learning_payload(
        input_path=input_path,
        enriched_output_path=output_path,
        summary=summary,
        recommendations=recommendations,
    )
    save_mega_cap_override_learning_review(payload)

    print(f"Wrote {len(enriched)} enriched rows to {output_path}")
    print(
        f"Saved learning review to {MEGA_CAP_OVERRIDE_LEARNING_JSON_PATH} "
        f"and {MEGA_CAP_OVERRIDE_LEARNING_CSV_PATH}"
    )
    print(render_mega_cap_override_learning_report(summary, recommendations))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enrich mega-cap same-bar override CSV with forward returns and learning review."
    )
    parser.add_argument("--input", default=str(MEGA_CAP_OVERRIDE_REPORT_PATH))
    parser.add_argument("--output", help="Defaults to <input>_enriched.csv")
    parser.add_argument(
        "--benchmark-symbol",
        default="SPY",
        help="Benchmark symbol used for excess-return comparison (default: SPY)",
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = (
        Path(args.output)
        if args.output
        else input_path.with_name(f"{input_path.stem}_enriched.csv")
    )
    asyncio.run(
        _run(
            input_path=input_path,
            output_path=output_path,
            benchmark_symbol=str(args.benchmark_symbol).upper(),
        )
    )


if __name__ == "__main__":
    main()
