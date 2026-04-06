# Strategy Center Status

**Status:** Removed as an active strategy project  
**Last updated:** 2026-04-05

`strategy_center` is no longer a strategy stack.

The dead strategy-construction path was deleted. What remains is a minimal
replay utility package that can still be reused elsewhere for option-structure
replay and mark-to-exit comparisons.

## What Was Removed

These parts were intentionally deleted:

- strategy construction and runtime logic
- liquidity filtering and ranking logic
- bootstrap / blueprint planning code
- archived experiment runner scripts tied to the dead thesis
- tests and docs for those deleted modules

## What We Kept

These replay-oriented pieces remain:

- [strategy_center/replay.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy_center/replay.py)
- [strategy_center/models.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy_center/models.py)
- [strategy_center/templates.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy_center/templates.py)
- [strategy_center/__init__.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy_center/__init__.py)
- [strategy-center-models.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/strategy-center-models.md)

## Practical Rule

Do not restart the old `strategy_center` thesis.

If we reuse anything from this area later, reuse only the replay utility and
its supporting types.
