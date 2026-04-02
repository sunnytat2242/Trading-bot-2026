# Near-Miss Lane Research

This report collapses repeated scan-cycle near-miss rows into one event per `trade_date + symbol + side + reason_family` and then classifies each event into an inferred entry lane for research.

Lane heuristics used:
- `fresh_breakout`: close to the breakout/breakdown threshold
- `pullback_continuation`: repeated late-after observations on liquid/flow-backed names
- `high_momentum_continuation`: first-bar confirmation misses or extreme RVOL near-misses
- `unclear_stale`: none of the above

Option payoff proxy thresholds: 15m >= 0.50%, 30m >= 0.75% in the trade direction.

## 2026-03-27

- Unique events: `17` across `16` symbols
- Reason families: `{'low_relative_volume_for_time_of_day': 10, 'mega-cap follow-through required': 2, 'first_bar_breakdown_lacks_confirmation': 5}`
- Side mix: `{'PUT': 17}`
- Lane mix: `{'fresh_breakout': 12, 'high_momentum_continuation': 5}`

| Lane | Events | Symbols | Avg Obs | 15m Dir Win | 30m Dir Win | 15m Payoff Proxy | 30m Payoff Proxy | 30m Raw Avg | Coverage 30m |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| fresh_breakout | 12 | 12 | 8.8 | 50.00% | 54.55% | 8.33% | 0.00% | 0.09% | 11 |
| high_momentum_continuation | 5 | 5 | 3.4 | 33.33% | 33.33% | 33.33% | 0.00% | 0.58% | 3 |

Top events:
- `META PUT` `fresh_breakout` score=0.697 rv=2.3x obs=12 reason=mega-cap follow-through required 30m=-0.72%
- `MARA PUT` `fresh_breakout` score=0.650 rv=1.2x obs=8 reason=low_relative_volume_for_time_of_day 30m=-0.13%
- `MSFT PUT` `fresh_breakout` score=0.629 rv=1.3x obs=12 reason=mega-cap follow-through required 30m=-0.26%
- `COIN PUT` `fresh_breakout` score=0.611 rv=1.1x obs=12 reason=low_relative_volume_for_time_of_day 30m=0.28%
- `MSTR PUT` `fresh_breakout` score=0.557 rv=1.0x obs=12 reason=low_relative_volume_for_time_of_day 30m=0.14%
- `DIS PUT` `fresh_breakout` score=0.543 rv=0.9x obs=4 reason=low_relative_volume_for_time_of_day 30m=-0.02%
- `ORCL PUT` `fresh_breakout` score=0.490 rv=0.6x obs=12 reason=low_relative_volume_for_time_of_day 30m=0.00%
- `MSTU PUT` `fresh_breakout` score=0.476 rv=0.6x obs=7 reason=low_relative_volume_for_time_of_day 30m=0.12%
- `XYZ PUT` `fresh_breakout` score=0.473 rv=0.5x obs=12 reason=low_relative_volume_for_time_of_day 30m=-0.06%
- `MARA PUT` `high_momentum_continuation` score=0.467 rv=1.2x obs=1 reason=first_bar_breakdown_lacks_confirmation 30m=-0.25%

## 2026-03-30

- Unique events: `6` across `6` symbols
- Reason families: `{'first_bar_breakdown_lacks_confirmation': 4, 'mega-cap follow-through required': 2}`
- Side mix: `{'PUT': 6}`
- Lane mix: `{'high_momentum_continuation': 6}`

| Lane | Events | Symbols | Avg Obs | 15m Dir Win | 30m Dir Win | 15m Payoff Proxy | 30m Payoff Proxy | 30m Raw Avg | Coverage 30m |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| high_momentum_continuation | 6 | 6 | 2.7 | 25.00% | 50.00% | 25.00% | 0.00% | 3.06% | 4 |

Top events:
- `TSLA PUT` `high_momentum_continuation` score=0.793 rv=82.3x obs=1 reason=mega-cap follow-through required 30m=n/a
- `NVDA PUT` `high_momentum_continuation` score=0.775 rv=33.4x obs=1 reason=mega-cap follow-through required 30m=n/a
- `MSTR PUT` `high_momentum_continuation` score=0.703 rv=33.3x obs=3 reason=first_bar_breakdown_lacks_confirmation 30m=-0.19%
- `ORCL PUT` `high_momentum_continuation` score=0.676 rv=25.7x obs=6 reason=first_bar_breakdown_lacks_confirmation 30m=0.14%
- `GV PUT` `high_momentum_continuation` score=0.667 rv=2.3x obs=1 reason=first_bar_breakdown_lacks_confirmation 30m=12.81%
- `COIN PUT` `high_momentum_continuation` score=0.594 rv=40.8x obs=4 reason=first_bar_breakdown_lacks_confirmation 30m=-0.52%

## 2026-03-31

- Unique events: `24` across `23` symbols
- Reason families: `{'first_bar_breakdown_lacks_confirmation': 1, 'late_after_breakdown': 12, 'late_after_breakout': 11}`
- Side mix: `{'PUT': 13, 'CALL': 11}`
- Lane mix: `{'high_momentum_continuation': 1, 'pullback_continuation': 23}`

| Lane | Events | Symbols | Avg Obs | 15m Dir Win | 30m Dir Win | 15m Payoff Proxy | 30m Payoff Proxy | 30m Raw Avg | Coverage 30m |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| high_momentum_continuation | 1 | 1 | 4.0 | 100.00% | 100.00% | 100.00% | 0.00% | -0.11% | 1 |
| pullback_continuation | 23 | 23 | 5.3 | 33.33% | 33.33% | 0.00% | 0.00% | 0.09% | 21 |

Top events:
- `MSTR PUT` `high_momentum_continuation` score=0.721 rv=39.9x obs=4 reason=first_bar_breakdown_lacks_confirmation 30m=-0.11%
- `TSLA CALL` `pullback_continuation` score=0.500 rv=80.1x obs=4 reason=late_after_breakout 30m=-0.51%
- `USO CALL` `pullback_continuation` score=0.500 rv=71.7x obs=4 reason=late_after_breakout 30m=-0.39%
- `QQQ CALL` `pullback_continuation` score=0.500 rv=70.4x obs=4 reason=late_after_breakout 30m=0.04%
- `NVDA CALL` `pullback_continuation` score=0.500 rv=39.5x obs=4 reason=late_after_breakout 30m=-0.03%
- `XLE CALL` `pullback_continuation` score=0.500 rv=36.2x obs=4 reason=late_after_breakout 30m=0.21%
- `CVX CALL` `pullback_continuation` score=0.500 rv=28.4x obs=4 reason=late_after_breakout 30m=0.18%
- `XOM CALL` `pullback_continuation` score=0.500 rv=26.9x obs=4 reason=late_after_breakout 30m=0.39%
- `MRNA CALL` `pullback_continuation` score=0.500 rv=23.9x obs=4 reason=late_after_breakout 30m=-1.25%
- `CAT CALL` `pullback_continuation` score=0.500 rv=23.6x obs=4 reason=late_after_breakout 30m=-0.25%

## 2026-04-01

- Unique events: `38` across `33` symbols
- Reason families: `{'late_after_breakdown': 15, 'late_after_breakout': 18, 'low_relative_volume_for_time_of_day': 2, 'mega-cap follow-through required': 2, 'first_bar_breakdown_lacks_confirmation': 1}`
- Side mix: `{'PUT': 20, 'CALL': 18}`
- Lane mix: `{'pullback_continuation': 26, 'fresh_breakout': 7, 'high_momentum_continuation': 4, 'unclear_stale': 1}`

| Lane | Events | Symbols | Avg Obs | 15m Dir Win | 30m Dir Win | 15m Payoff Proxy | 30m Payoff Proxy | 30m Raw Avg | Coverage 30m |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| fresh_breakout | 7 | 7 | 14.1 | 33.33% | 33.33% | 0.00% | 0.00% | 0.05% | 3 |
| high_momentum_continuation | 4 | 3 | 16.5 | 75.00% | 75.00% | 25.00% | 50.00% | -0.43% | 4 |
| pullback_continuation | 26 | 26 | 18.2 | 28.00% | 24.00% | 16.00% | 12.00% | 0.12% | 25 |
| unclear_stale | 1 | 1 | 2.0 | n/a | n/a | n/a | n/a | n/a | 0 |

Top events:
- `META PUT` `fresh_breakout` score=0.957 rv=1.6x obs=7 reason=mega-cap follow-through required 30m=n/a
- `MSTR PUT` `high_momentum_continuation` score=0.790 rv=39.3x obs=26 reason=late_after_breakdown 30m=0.58%
- `PFE CALL` `high_momentum_continuation` score=0.765 rv=11.6x obs=14 reason=late_after_breakout 30m=0.14%
- `SOXS PUT` `high_momentum_continuation` score=0.667 rv=67.2x obs=21 reason=late_after_breakdown 30m=-1.50%
- `SOXS PUT` `high_momentum_continuation` score=0.667 rv=50.4x obs=5 reason=first_bar_breakdown_lacks_confirmation 30m=-0.94%
- `PYPL PUT` `pullback_continuation` score=0.533 rv=14.2x obs=26 reason=late_after_breakdown 30m=0.16%
- `QQQ PUT` `fresh_breakout` score=0.521 rv=0.8x obs=6 reason=low_relative_volume_for_time_of_day 30m=n/a
- `BWET CALL` `unclear_stale` score=0.500 rv=155.5x obs=2 reason=late_after_breakout 30m=n/a
- `MU CALL` `pullback_continuation` score=0.500 rv=85.6x obs=16 reason=late_after_breakout 30m=0.98%
- `USO CALL` `fresh_breakout` score=0.500 rv=60.7x obs=26 reason=late_after_breakout 30m=-0.11%
