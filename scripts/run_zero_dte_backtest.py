from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.zero_dte.backtest import zero_dte_backtest_service
from services.zero_dte.fixtures import FIXTURE_NAMES, build_fixture


async def main() -> None:
    parser = argparse.ArgumentParser(description="Replay built-in zero-DTE fixtures.")
    parser.add_argument("--fixture", nargs="+", default=["neutral_take_profit"], choices=FIXTURE_NAMES)
    args = parser.parse_args()

    results = []
    for fixture_name in args.fixture:
        frames = build_fixture(fixture_name)
        result = await zero_dte_backtest_service.run_fixture(
            fixture_name=fixture_name,
            frames=frames,
        )
        results.append(result.model_dump(mode="json"))

    print(json.dumps(results, indent=2, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
