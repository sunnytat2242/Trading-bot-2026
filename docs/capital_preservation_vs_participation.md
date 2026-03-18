# Capital Preservation vs Participation

**Purpose:** Define the operating middle path for the trading bot: conservative enough to protect capital, but active enough to justify automation.  
**Date:** March 17, 2026  
**Related docs:** [`docs/workflow_spec.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/workflow_spec.md), [`docs/trader_workflow_diagram.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trader_workflow_diagram.md), [`config/settings.yaml`](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.yaml)

---

## Core Principle

The bot should not optimize for "never losing."

A bot that never loses usually does that by never trading, and a bot that never trades has no practical value.

The real objective is:

> lose small, survive adverse conditions, and still participate when the odds are favorable enough.

That means the bot should avoid both extremes:

- **Too aggressive:** overtrades, ignores uncertainty, takes avoidable damage
- **Too defensive:** filters out nearly everything, generates little value, and never compounds edge

The right design target is a controlled middle path.

---

## The Middle Path

The bot should respond to uncertainty by becoming:

- smaller
- slower
- stricter
- or flat

But not automatically all four at once.

This is the key distinction. A good capital-preservation system does not always shut down. It adapts its posture to the quality of the environment and the quality of the setup.

---

## Three Operating Modes

### 1. Normal Mode

This is the bot's standard operating state.

Behavior:

- trade qualified setups under normal risk rules
- use standard position sizing
- use standard conviction thresholds
- allow normal portfolio construction and trade management logic

Use when:

- broker and data systems are healthy
- no major event risk is active
- daily loss limits are not stressed
- regime is favorable or at least tradable

Trader meaning:

- the bot is active, but still disciplined

### 2. Caution Mode

This is the middle setting between normal trading and shutdown.

Behavior:

- take fewer trades
- reduce size
- require higher conviction
- avoid marginal setups
- preserve scarce resources like remaining PDT slots

Use when:

- one major constraint is elevated, but not catastrophic
- regime is mixed
- event risk is approaching
- drawdown or streak controls are active
- AI is unavailable but mechanical conditions remain acceptable in paper mode

Trader meaning:

- the bot still participates, but only on better-than-usual opportunities

### 3. Defense Mode

This is capital-protection mode.

Behavior:

- block new entries
- manage existing positions only
- prioritize exits, stop enforcement, and cleanup

Use when:

- kill switch is triggered
- daily loss cap is breached
- critical market data is unavailable
- broker connectivity is impaired
- market conditions are outside the bot's acceptable operating envelope

Trader meaning:

- do no further damage; survive first

---

## How This Applies to Current and Planned Fixes

### Earnings Proximity

Middle-path rule:

- stocks: move to caution mode as earnings approach
- options: move to defense mode earlier unless the strategy explicitly supports earnings holds

Recommended behavior:

- stock positions near earnings:
  - tighten rules
  - optionally reduce size or force exit
- options positions near earnings:
  - default to pre-earnings exit

Why:

- earnings risk is asymmetrical and hard to control, especially for options

### AI Unavailable

Middle-path rule:

- live trading: fail closed
- paper mode: allow controlled fallback if the goal is to keep collecting observations

Recommended behavior:

- live:
  - AI unavailable -> reject signal
- paper:
  - AI unavailable -> optional mechanical-only path with tighter thresholds

Why:

- this preserves safety in live mode without making paper mode useless for learning

### Monitoring Frequency

Middle-path rule:

- do not poll aggressively all the time
- only tighten monitoring where the instrument and setup justify it

Recommended behavior:

- stocks: standard cadence
- options: DTE-aware cadence
- near stop/target/event: temporary faster cadence

Why:

- protects against blind spots without creating unnecessary API or broker pressure

### PDT Constraints

Middle-path rule:

- do not spend the last day-trade slot casually
- do not freeze the strategy too early either

Recommended behavior:

- when one slot remains:
  - caution mode
  - higher conviction threshold
  - favor overnight-capable setups
- when no slots remain:
  - defense mode for new intraday trades

Why:

- preserves flexibility without removing the bot from the market prematurely

### Pyramiding

Middle-path rule:

- do not pyramid into unprotected positions
- do not ban pyramiding completely if it is part of the edge

Recommended behavior:

- only add when:
  - original trade is already working
  - stop is at breakeven or better
  - portfolio risk remains within policy

Why:

- pyramiding should scale winners, not multiply unmanaged risk

### Max Holding Period

Middle-path rule:

- give the trade enough time to work
- do not let dead trades occupy capital indefinitely

Recommended behavior:

- exit or review trades that exceed configured hold duration
- allow future tuning by instrument type or strategy class

Why:

- idle risk is still risk

---

## Decision Framework

When the bot encounters uncertainty, it should ask:

1. Is the risk measurable?
2. Is the downside bounded?
3. Is the setup still above threshold after applying stricter rules?

If the answer is:

- **yes / yes / yes** -> Normal mode or Caution mode
- **partly / yes / maybe** -> Caution mode
- **no / no / no** -> Defense mode

This is the practical middle path.

---

## Default Philosophy by Environment

### Paper Mode

Primary purpose:

- learn
- observe
- stress-test behavior
- gather evidence

Bias:

- slightly more permissive than live mode
- allow certain controlled fallbacks to keep generating observations

### Live Mode

Primary purpose:

- preserve capital
- avoid unforced errors
- trade only when conditions are genuinely acceptable

Bias:

- stricter than paper mode
- fail closed on missing critical inputs

---

## Final Operating Rule

The bot should not think in terms of:

> trade or do not trade

It should think in terms of:

> trade normally, trade cautiously, or defend capital

That is the operating model that best matches the actual goal:

> protect the account first, but still let the system participate when the opportunity is real.
