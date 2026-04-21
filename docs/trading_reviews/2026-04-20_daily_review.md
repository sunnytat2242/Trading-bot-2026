# Daily Trading Review — Monday April 20, 2026

**Prepared for:** Third-Party Review  
**Account:** Alpaca Paper Trading  
**Account Equity (EOD):** $90,347.55  
**Day P&L:** -$1,971  (start equity $92,942 → end $91,063 after-hours snapshot)  
**Peak intraday P&L:** +$3,391 | **Trough:** -$2,003  

---

## Market Context

Today was a broad risk-on session. The major indices were green:

| ETF | Pre-mkt direction | Change today |
|-----|------------------|-------------|
| SPY | +0.4% | Positive |
| QQQ | n/a | Positive |
| IWM | flat | +0.55% |

Several individual names had **outsized single-day moves**, driven by earnings or analyst revisions:

| Stock | Prev Close | Today Close | Move |
|-------|-----------|------------|------|
| MXL (MaxLinear) | $26.30 | $32.01 | **+21.7%** |
| NKTR (Nektar) | $84.78 | $100.97 | **+19.1%** |
| GFS (GlobalFoundries) | $54.77 | $58.91 | **+7.6%** |
| MRVL (Marvell) | $139.71 | $148.47 | **+6.3%** |
| DELL | $196.54 | $204.33 | **+4.0%** |
| GS (Goldman Sachs) | $925.82 | $938.12 | **+1.3%** |
| STX (Seagate) | $547.41 | $539.25 | **-1.5%** |
| SOXS (3x Bear Semi) | $18.87 | $18.68 | **-1.0%** |

---

## Trades Executed Today

### CLOSED POSITIONS

---

#### 1. DELL $195C (May 1) — Profit-taking exit
**Type:** Long call (carried from prior day)  
**Action:** Sold 8 contracts — 4 @ $13.10 at 11:35 AM ET, 4 @ $12.10 at 11:45 AM ET  
**Blended exit:** $12.60 avg  
**Stock move:** DELL +3.96% to $204.33 — call was deep in the money  
**Why sold:** With DELL breaking $200 and the call well ITM, the bot harvested gains. The $195 strike with stock at $204 has $9 of intrinsic value alone. Selling into strength is correct risk management.  
**Assessment:** ✅ Correct exit discipline. No entry fill visible today so this was a prior-day hold. Profit captured on a momentum continuation.

---

#### 2. STX $580C (May 8) — Exit
**Type:** Long call (carried from prior day)  
**Action:** Sold 2 contracts @ $24.70 at 11:28 AM ET  
**Stock move:** STX -1.49% to $539.25 — call was deep out of the money at exit  
**Why sold:** With STX declining and the $580C well OTM (stock $41 below strike), this position had no near-term path to profit. Exiting to free capital.  
**Assessment:** ✅ Appropriate cut. Holding a far-OTM call on a declining stock into expiry risks total loss.

---

#### 3. GFS $55P (May 15) — Full round-trip, loss
**Type:** Directional long put (bearish)  
**Entry:** Bought 13 contracts @ $2.70 at 12:09 PM ET  
**Exit:** Sold 13 contracts @ $2.45 at 2:31 PM ET  
**Realized P&L:** **-$325**  
**Stock move:** GFS +7.6% to $58.91 (from $54.77 prev close)  
**Why entered:** Bot signaled bearish setup on GFS. Prev close $54.77, the $55P was slightly OTM.  
**What went wrong:** GFS had a strong single-day rally of +7.6%, likely driven by semiconductor sector tailwinds. The stock moved sharply against the put position. The bot correctly stopped out at -$0.25/contract rather than holding for further decay.  
**Assessment:** ⚠️ Loss accepted. The stop was taken in less than 2.5 hours — good loss discipline. However, entering a bearish position on a semiconductor name on a day when sector peers were all ripping (MRVL +6%, NKTR +19%) raises a question about macro regime alignment at entry.

---

#### 4. NKTR Bull Put Spread (May 15) — Full round-trip, large loss
**Type:** Credit spread (sell $105P, buy $100P)  
**Entry:** Entered both legs simultaneously at 12:29 PM ET  
  - Sold 8x $105P @ $5.70  
  - Bought 8x $100P @ $5.30  
  - Net credit collected: **$0.40/contract × 8 = $320**  
  
**Exit:** Legs closed separately during afternoon  
  - Bought back $105P @ $10.50 at 2:38 PM ET (closed short leg)  
  - Sold $100P @ $5.90 at 2:54 PM ET (closed long leg)  

**Realized P&L:**  
  - Short $105P: -$4.80 × 8 × 100 = **-$3,840**  
  - Long $100P: +$0.60 × 8 × 100 = **+$480**  
  - **Net realized: -$3,360**

**Stock move:** NKTR +19.1% to $100.97 (from $84.78 prev close)  
**Why entered:** With NKTR already up significantly, the bot identified a range-bound credit opportunity near the $100 level — the $105P was sold as a strike above current price with the thesis that NKTR would consolidate.  
**What went wrong:** NKTR continued to rally, compressing the short $105P toward ATM. High implied volatility from the day's move kept option prices elevated even as the stock advanced. The credit spread was entered during a momentum surge — the worst possible environment for premium collection.  
**Root cause:** The regime classifier approved entry (range conditions), but NKTR was in the middle of a +19% momentum event. The bot lacked a single-stock momentum velocity filter — a stock up >10% in a single session should not be a credit spread target.  
**Assessment:** ❌ Significant avoidable loss. $3,360 realized loss on a $320 max-profit trade. The risk/reward was 8.5:1 against us before entry. **This is the primary learning from today.**

---

### OPEN POSITIONS (entered today)

---

#### 5. MXL Bull Put Spread (May 15) — Open, losing
**Type:** Credit spread (sell $31P, buy $26P)  
**Entry:** Both legs at 12:29 PM ET  
  - Sold 11x $31P @ $3.00  
  - Bought 11x $26P @ $1.35  
  - Net credit: **$1.65/contract × 11 = $1,815 collected**  
  
**Current status:**  
  - Short $31P: current $3.40 → **-$440 unrealized**  
  - Long $26P: current $0.90 → **-$495 unrealized**  
  - **Spread net: -$935 unrealized** against $1,815 credit collected  

**Stock move:** MXL +21.7% to $32.01 (from $26.30 prev close)  
**Current stock vs strikes:** Stock $32.01 — short $31P is $1 OTM, long $26P is $6 OTM  
**Expiry:** May 15 (25 days)  
**Why entered:** Bull put spread on a name moving up — credit collected with stock above the short strike.  
**Current concern:** Both legs are losing despite MXL rallying strongly. This is IV expansion — when a stock gaps +21% on a single day, put implied volatility across the chain surges. The $31P should theoretically be cheaper now (more OTM) but is actually priced higher due to elevated IV. The spread is net losing despite being structurally positioned correctly.  
**Risk to monitor:** If MXL gives back gains and falls below $31, the short $31P becomes ITM and max loss accelerates. Max loss on the spread = ($31-$26-$1.65) × 11 × 100 = **-$3,685**.  
**Assessment:** ⚠️ Position is structurally on the right side (stock above short strike) but IV-inflated. At 25 days to expiry, theta decay should help if stock holds above $31. Decision point: if MXL pulls back below $31, cut the position.

---

#### 6. SOXS Bear Call Spread (May 8) — Open, small loss
**Type:** Credit spread (sell $20C, buy $25C)  
**Entry:** Both legs at 12:17 PM ET  
  - Sold 8x $20C @ $1.58  
  - Bought 8x $25C @ $0.85  
  - Net credit: **$0.73/contract × 8 = $584 collected**  

**Current status:**  
  - Short $20C: current $1.62 → **-$32 unrealized**  
  - Long $25C: current $0.56 → **-$232 unrealized**  
  - **Spread net: -$264 unrealized** against $584 credit collected  

**Stock move:** SOXS (3x bear semiconductor ETF) -1.0% to $18.68  
**Current stock vs strikes:** SOXS at $18.68 — short $20C is $1.32 OTM  
**Expiry:** May 8 (18 days)  
**Why entered:** Bearish on semiconductor sector (via SOXS call spread). If semis remain range-bound or continue falling, SOXS calls expire worthless and full credit is retained.  
**Assessment:** ✅ Structurally sound. SOXS at $18.68 is well below the $20 short strike. Small unrealized loss is from day-1 bid-ask spread effects. Max profit if SOXS < $20 at May 8 expiry = full $584 credit.

---

#### 7. MRVL $146C (May 8) — Open, small gain
**Type:** Long directional call (bullish)  
**Entry:** 1 contract @ $9.15 at 11:24 AM ET  
**Current:** $9.95 → **+$80 unrealized (+8.7%)**  
**Stock move:** MRVL +6.3% to $148.47  
**Why entered:** Strong momentum day on MRVL. Call entered on breakout above $146.  
**Assessment:** ✅ Correct directional read. Stock up +6.3%, position gaining. MRVL into earnings/momentum cycle — reasonable hold.

---

#### 8. GS $955C (May 8) — Open, small loss
**Type:** Long directional call (bullish)  
**Entry:** 3 contracts @ $18.85 at 11:53 AM ET  
**Current:** $18.60 → **-$75 unrealized (-1.3%)**  
**Stock move:** GS +1.33% to $938.12  
**Current stock vs strike:** GS at $938.12 — $955C is $17 OTM  
**Why entered:** GS up +1.3% with stock near breakout territory. Bullish momentum play.  
**Assessment:** ⚠️ Stock moved the right way but call is barely ITM-trajectory with 18 days to expiry. $955 strike needs a further +1.8% move from here. Worth monitoring — if GS stalls, time decay will accelerate losses.

---

### CARRIED POSITIONS (entered prior days, still open)

---

#### 9. IWM $276C (May 8) — Strong gain
**Type:** Long directional call (bullish)  
**Entry:** 8 contracts @ $5.92 (prior day)  
**Current:** $6.72 → **+$640 unrealized (+13.5%)**  
**Today's gain:** +$824 intraday  
**Stock move:** IWM +0.55% to $277.29  
**Assessment:** ✅ Position working well. Small-cap momentum continuing. Up $0.80/contract with 18 days left.

---

## P&L Summary

| Trade | Type | Contracts | Status | P&L |
|-------|------|-----------|--------|-----|
| DELL $195C exit | Long call (close) | 8 | Closed | unknown entry, profit taken |
| STX $580C exit | Long call (close) | 2 | Closed | exit at $24.70 |
| GFS $55P round-trip | Long put | 13 | Closed | **-$325** |
| NKTR $105P/$100P spread | Bull put spread | 8x | Closed | **-$3,360** |
| MXL $31P/$26P spread | Bull put spread | 11x | Open | **-$935 unrealized** |
| SOXS $20C/$25C spread | Bear call spread | 8x | Open | **-$264 unrealized** |
| MRVL $146C | Long call | 1 | Open | **+$80 unrealized** |
| GS $955C | Long call | 3 | Open | **-$75 unrealized** |
| IWM $276C (carry) | Long call | 8 | Open | **+$640 unrealized** |

**Realized P&L today:** approx -$3,685 (dominated by NKTR loss)  
**Unrealized (open positions):** approx -$554  
**Net account day P&L:** **-$1,971**

---

## Key Learnings

### 1. Do not sell premium on stocks in the middle of a momentum event

**The core error today:** The bot entered credit spreads (NKTR, MXL, GFS long put) on names that had already moved 10-20%+ in a single session. Premium collection strategies require a range-bound, low-velocity environment. A stock up +19% in one day is not range-bound — it is in a momentum regime.

**What should have happened:** The regime classifier marked the overall market as "range" (SPY sideways), but individual stocks were in violent momentum. The bot lacked a per-stock velocity gate. A filter of: *if stock has moved >8% intraday, do not enter premium collection trades* would have avoided both the NKTR loss and the MXL IV problem.

### 2. IV expansion destroys credit spread economics on gap-day entries

MXL moved +21.7% today. Even though the stock moved in the right direction for the bull put spread (up, away from the short put strike), both legs are currently losing because implied volatility across the entire chain expanded. When entering credit spreads on earnings-day/catalyst-day stocks, the premium you collect is offset by IV expansion that makes your short leg more expensive to close.

**Rule:** Avoid entering new credit spreads on a stock's earnings day or any day with a >10% single-day move.

### 3. Risk/reward on NKTR was deeply unfavorable

The NKTR trade collected $320 maximum profit and lost $3,360. That is a **10.5x loss vs max gain ratio**. This risk/reward is unacceptable regardless of win probability. A well-structured credit spread should have max loss in the 3-5x range of max credit. The $0.40 net credit on a $5 wide spread ($1.65/contract on MXL by comparison) is a sign the market was pricing significant risk into that structure.

### 4. Position sizing on spreading trades needs attention

NKTR had 8 contracts at a max loss of ~$4,000. MXL has 11 contracts at max loss of ~$3,685. Both individually represent 4-4.5% of account equity. The combined credit spread book is ~$7,700 max loss, or 8.5% of account. This is within risk limits but concentrated in two similar structures entered on the same day.

---

## Open Risk Summary (EOD)

| Position | Expiry | Max Loss | Max Profit | Current P&L | Key Risk |
|----------|--------|----------|-----------|-------------|----------|
| MXL $31P/$26P (x11) | May 15 | -$3,685 | +$1,815 | -$935 | MXL gives back gains, falls below $31 |
| SOXS $20C/$25C (x8) | May 8 | -$3,616 | +$584 | -$264 | Semis rally, SOXS spikes above $20 |
| MRVL $146C (x1) | May 8 | -$915 | unlimited | +$80 | MRVL reverses below $146 |
| GS $955C (x3) | May 8 | -$5,655 | unlimited | -$75 | GS fails to reach $955 by May 8 |
| IWM $276C (x8) | May 8 | -$4,736 | unlimited | +$640 | IWM reverses, small-caps sell off |

**Total max loss on open book:** ~$18,607 (20.6% of equity)  
**Current net unrealized:** -$554

---

## Recommendations for Review Panel

1. **Add a per-stock intraday velocity filter** — block new entries (especially credit spreads) on any stock that has moved >8% on the trading day. The market regime can be "range" at the index level while individual names are in violent momentum.

2. **Enforce minimum credit-to-width ratio** — NKTR collected $0.40 on a $5 wide spread (8% of width). A minimum of 20-25% of width should be required for any credit spread entry. This filters out low-probability, high-risk structures before they are placed.

3. **MXL spread requires active monitoring** — If MXL pulls back below $31 (the short put strike), the spread should be closed immediately to cap loss. Current buffer: stock at $32.01, $1 above the short strike.

4. **GS $955C reassess by Wednesday** — With 18 days to expiry and stock $17 below strike, this call needs GS to move another +1.8%. If GS stalls or pulls back, set a stop at 50% of premium paid ($9.42).
