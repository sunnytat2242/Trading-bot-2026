# Strategy Research Baseline

Date: 2026-03-22

This note freezes the baseline that existed before the causal-harness refactor.

Reference reports:
- [local_options_daily_backtest_20260322_071029_472661.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_071029_472661.json)
- [local_options_daily_backtest_20260322_071804_114681.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_071804_114681.json)
- [etf_sweep_20260322_073312_682427.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/etf_sweep_20260322_073312_682427.json)

## Frozen Baseline

### Stock-only baseline

Universe:
- `TSLA,NVDA,AAPL,AMZN,BAC`

Performance:
- trades: `22`
- wins: `13`
- losses: `9`
- win rate: `59.09%`
- net pnl: `+$2,108.80`
- ROI on premium: `+13.98%`

Concentration:
- `TSLA`: `+$3,138.40`
- excluding `TSLA`, stock sleeve net pnl becomes `-$1,029.60`

### Combined stock + ETF baseline

Universe:
- `SPY,QQQ,IWM,TSLA,NVDA,AAPL,AMZN,BAC`

Performance:
- trades: `52`
- wins: `18`
- losses: `34`
- win rate: `34.62%`
- net pnl: `-$4,756.60`
- ROI on premium: `-9.60%`

Lane breakdown:
- ETF lane: `30` trades, `-$6,865.40`, ROI `-19.92%`
- stock lane: `22` trades, `+$2,108.80`, ROI `+13.98%`

Major drags:
- `IWM`: `-$5,403.10`
- `SPY`: `-$1,923.50`
- `BAC`: `-$666.50`

### ETF sweep baseline

Best-to-worst scenarios:
- `family_qqq_only`: `-$1,034.50`
- `family_no_iwm`: `-$3,431.40`
- `family_iv_cap`: `-$4,173.90`
- `family_nearterm_dte`: `-$4,516.10`
- `family_iwm_only`: `-$4,870.80`
- `family_short_hold`: `-$5,704.50`
- `current_merged_etf`: `-$6,865.40`
- `family_baseline_etf`: `-$8,281.20`
- `family_low_delta`: `-$8,549.70`

Interpretation:
- ETF bearish logic was structurally negative in the frozen baseline
- parameter changes reduced damage in some variants but did not produce edge

## Baseline Research Assumptions

These were the important pre-refactor assumptions:
- daily close-derived features were used with same-day option chain selection
- trade date in the report reflected the same daily bar used for signal generation
- exits were evaluated only from later daily option marks
- account model in the local harness was `$30k` with `1%` risk per trade

## Baseline Failure Signatures

- ETF losses were dominated by bearish entries during weak short-term pullbacks that often reversed.
- Stock losses came from calls with weak or stale short-term confirmation.
- The ranking function rewarded movement and extension.
- The configured premium stop did not resemble realized stopped losses in practice.

## Use Of This Baseline

This document is the comparison anchor for the next phases.

Any claimed improvement after the causal-harness refactor should be compared against these exact reports, not against memory or later retuned runs.
