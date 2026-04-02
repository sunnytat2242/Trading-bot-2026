from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from learning.near_miss_lane_research import (
    analyze_events,
    build_events,
    load_rows,
    render_markdown_report,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collapse repeated near-miss rows into unique setup events and classify them into research lanes."
    )
    parser.add_argument("--input", default="logs/near_miss_rejections.csv")
    parser.add_argument("--output", help="Optional markdown output path")
    args = parser.parse_args()

    input_path = Path(args.input)
    rows = load_rows(input_path)
    events = build_events(rows)
    analysis = analyze_events(events)
    report = render_markdown_report(analysis)

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
        print(f"Wrote {len(events)} events to {output_path}")
    else:
        print(report)


if __name__ == "__main__":
    main()
