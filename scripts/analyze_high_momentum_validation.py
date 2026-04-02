from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from learning.high_momentum_validation import build_validation_outputs_sync


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build a high-momentum validation dataset with path metrics and approximate option outcomes."
    )
    parser.add_argument("--input", default="logs/near_miss_rejections.csv")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument(
        "--output-csv",
        default="logs/high_momentum_validation.csv",
    )
    parser.add_argument(
        "--output-md",
        default="docs/high_momentum_validation.md",
    )
    args = parser.parse_args()

    rows, summary = build_validation_outputs_sync(
        input_path=Path(args.input),
        output_csv=Path(args.output_csv),
        output_md=Path(args.output_md),
        start_date=args.start_date,
        end_date=args.end_date,
    )
    print(
        f"Wrote {len(rows)} validation rows to {args.output_csv} and {args.output_md}. "
        f"Mode counts: {dict(summary['mode_counts'])}"
    )


if __name__ == "__main__":
    main()
