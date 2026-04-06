# Module Doc: `strategy_center/models.py`

> **Status**: Replay-only
> **Last updated**: 2026-04-05
> **Entry point**: shared replay types only

## Purpose

`strategy_center/models.py` is no longer a full strategy-system type layer.

It now exists only to support the remaining replay utility in
[replay.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy_center/replay.py).

## Remaining Types

- `DirectionalFamily`
- `LegRole`
- `LegSide`
- `PricingBasis`
- `ProjectedPnlMethod`
- `UnderlyingCandidate`
- `StructureLeg`
- `StructureCandidate`
- `RankedOpportunity`

## Practical Rule

Do not add new strategy-runtime concepts here.

If a future system needs broader modeling, it should define a new type layer in
its own package rather than rebuilding the deleted `strategy_center` stack.
