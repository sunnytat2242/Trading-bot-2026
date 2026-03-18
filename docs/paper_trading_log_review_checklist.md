# Paper Trading Log Review Checklist

**Purpose:** Help review tomorrow's paper-trading session by answering two key questions:

- Why did the bot skip trades?
- Why did the bot take trades?

**Important:** This checklist is for observation and feedback only. It does **not** change strategy logic or execution behavior.

---

## Main Log Files

Watch these first:

- [logs/scheduler.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/scheduler.log)
- [logs/run_paper.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/run_paper.log)

Also watch:

- Telegram alerts from the bot

---

## What To Capture During the Session

For every meaningful event, write down:

- ticker
- time
- what happened
- why it happened
- whether it looked correct, too strict, or too loose

Simple categories:

- `traded`
- `skipped`
- `exited`
- `warning`
- `unexpected`

---

## Why A Trade Was Skipped

Look for these log patterns in [logs/run_paper.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/run_paper.log):

- `Scanner failed`
- `No candidates at all`
- `skip — only ... bars`
- `Minervini FAIL`
- `Signal BLOCKED`
- JSON log with `"event": "trade_rejected"`
- `No signals passed gate`
- `No AI-approved signals`
- `All signals blocked by macro filter`
- `position sizer returned 0`
- `could not get live option quote`

Questions to ask:

- Was the skip caused by market quality, risk control, missing data, or over-filtering?
- Did the reason make sense?
- Did too many names fail for the same reason?
- Was the bot being wisely selective or just too restrictive?

Useful feedback examples:

- "Most names were rejected by the same gate. That may be too strict."
- "The AI layer rejected trades that otherwise looked reasonable."
- "The bot skipped because of data gaps, not because of market logic."

---

## Why A Trade Was Taken

Look for these log patterns:

- `Signal APPROVED`
- AI verdict logs with conviction
- macro filter pass logs
- portfolio construction / sizing logs
- `Placing stock entry`
- `Recorded stock trade`
- Telegram fill alerts

Questions to ask:

- Did the trade make sense from a trader perspective?
- Was it clearly higher-quality than the names that were skipped?
- Was the timing believable?
- Did position size feel reasonable?

Useful feedback examples:

- "The trade taken was cleaner than the rejected names."
- "The bot entered a name that did not look especially strong."
- "The bot traded too early / too late relative to the setup."

---

## Why A Trade Was Exited

Look for these patterns:

- `STOP triggered`
- `breakeven stop set`
- `profit target 2x ATR`
- `profit target 3x ATR`
- `profit target 5x ATR`
- `EARNINGS PROXIMITY`
- `MAX HOLD BREACHED`
- `STOP HIT`
- `EARNINGS EXIT`
- `MAX HOLD EXIT`

Questions to ask:

- Did the exit reason match what the chart was doing?
- Was the bot too quick to exit?
- Was the bot too slow to protect gains?
- Did the stop/trailing/profit logic feel consistent?

Useful feedback examples:

- "The stop was hit exactly where I would expect."
- "The bot protected capital well but may have cut the move too early."
- "The max-hold exit was correct because the trade was going nowhere."

---

## Signs Of Over-Filtering

These are warning signs that the bot may be too passive:

- many candidates found, but almost nothing reaches entry
- same rejection gate appears over and over
- reasonable-looking setups are consistently blocked
- AI rejects a large share of already-qualified signals
- no trades are taken even on a healthy market day

Feedback to record:

- which gate appears most often
- whether that gate feels justified
- whether the threshold may be too strict for real market conditions

---

## Signs Of Under-Filtering

These are warning signs that the bot may be too loose:

- weak or messy names are still getting entries
- multiple trades cluster in similar names or sectors too easily
- entries feel impulsive relative to the setup quality
- exits happen quickly because the original trade was low-quality

Feedback to record:

- which trades felt avoidable
- whether risk gates should have blocked them earlier

---

## Suggested Session Notes Template

Use this format for quick notes:

```text
Time:
Ticker:
Category: traded / skipped / exited / warning / unexpected
Observed reason:
Did it make sense?: yes / no / partly
Trader comment:
Potential follow-up:
```

Example:

```text
Time: 10:12 ET
Ticker: AAPL
Category: skipped
Observed reason: trade_rejected -> pdt_caution
Did it make sense?: yes
Trader comment: Good skip; setup was fine but not strong enough to spend scarce trade capacity.
Potential follow-up: none
```

---

## Best Feedback Questions After Market Close

1. Did the bot take at least some trades when the market offered valid setups?
2. Did the skipped trades feel correctly skipped?
3. Did the entered trades feel materially better than the skipped ones?
4. Did the exits protect capital without becoming overly defensive?
5. Was any behavior surprising, confusing, or hard to explain from the logs?

---

## What To Do With The Feedback

Group notes into these buckets:

- `good behavior`
- `too strict`
- `too loose`
- `data issue`
- `logging gap`
- `unexpected behavior`

This helps separate:

- strategy feedback
- risk-control feedback
- infrastructure/debugging feedback

---

## Final Goal

Tomorrow's session is not just about whether the bot made or lost paper money.

It is about whether the logs make it possible to answer:

> Why did it act the way it did?

If you can answer that clearly for both skipped and traded names, the session will produce high-quality feedback even if the trade count is low.
