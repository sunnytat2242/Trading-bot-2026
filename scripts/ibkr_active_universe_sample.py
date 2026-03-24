"""
Fetch a repeatable random sample from IBKR's most-active stock scanner.

Usage:
    venv/bin/python scripts/ibkr_active_universe_sample.py --client-id 9
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import datetime
from pathlib import Path

import nest_asyncio
from ib_insync import IB, ScannerSubscription

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))


DEFAULT_EXCLUDE = {
    "SPY", "QQQ", "IWM", "DIA", "VXX", "UVXY", "SQQQ", "TQQQ",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sample random most-active stocks from IBKR")
    parser.add_argument("--client-id", type=int, default=9)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7497)
    parser.add_argument("--top", type=int, default=50, help="Number of most-active names to request")
    parser.add_argument("--sample-size", type=int, default=12, help="Number of random names to keep")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for repeatability")
    parser.add_argument("--min-price", type=float, default=20.0)
    parser.add_argument("--max-price", type=float, default=500.0)
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    ib = IB()
    started = datetime.now()
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8)
        sub = ScannerSubscription(
            instrument="STK",
            locationCode="STK.US.MAJOR",
            scanCode="HOT_BY_VOLUME",
            numberOfRows=args.top,
            abovePrice=args.min_price,
            belowPrice=args.max_price,
        )
        rows = ib.run(ib.reqScannerDataAsync(sub))
    finally:
        if ib.isConnected():
            ib.disconnect()

    ranked = []
    seen: set[str] = set()
    for idx, row in enumerate(rows or [], start=1):
        symbol = row.contractDetails.contract.symbol
        if symbol in seen or symbol in DEFAULT_EXCLUDE:
            continue
        seen.add(symbol)
        ranked.append({
            "rank": idx,
            "symbol": symbol,
            "distance": getattr(row, "distance", ""),
            "benchmark": getattr(row, "benchmark", ""),
            "projection": getattr(row, "projection", ""),
        })

    rng = random.Random(args.seed)
    sample = rng.sample(ranked, k=min(args.sample_size, len(ranked))) if ranked else []

    payload = {
        "summary": {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "client_id": args.client_id,
            "top_requested": args.top,
            "sample_size_requested": args.sample_size,
            "sample_size_actual": len(sample),
            "seed": args.seed,
            "min_price": args.min_price,
            "max_price": args.max_price,
        },
        "ranked": ranked,
        "sample": sample,
    }
    out = Path(args.output_dir) / f"ibkr_active_universe_sample_{started.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Active universe sample saved to {out}")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
