from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.zero_dte.candidate_service import zero_dte_candidate_service
from services.zero_dte.fixtures import FIXTURE_NAMES, build_fixture


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a zero-DTE dry-run against a built-in fixture.")
    parser.add_argument("--fixture", default="neutral_take_profit", choices=FIXTURE_NAMES)
    args = parser.parse_args()

    frames = build_fixture(args.fixture)
    first = frames[0]
    result = await zero_dte_candidate_service.dry_run(
        snapshot=first.snapshot,
        bars=first.bars,
        chain=first.chain,
        persist_candidate=False,
    )
    print(json.dumps(result.model_dump(mode="json"), indent=2, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
