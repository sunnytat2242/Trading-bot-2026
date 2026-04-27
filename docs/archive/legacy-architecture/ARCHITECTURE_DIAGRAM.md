# Architecture Diagram — AI Trading Bot

## System Overview

```
                          ┌─────────────────────────────────────┐
                          │         USER / OPERATOR             │
                          │  CLI: python scripts/run_paper.py   │
                          └──────────────┬──────────────────────┘
                                         │
                          ┌──────────────▼──────────────────────┐
                          │        scripts/run_paper.py         │
                          │     Startup → Main Loop → Shutdown  │
                          └──────────────┬──────────────────────┘
                                         │
          ┌──────────────────────────────┬┴────────────────────────────────┐
          │                              │                                 │
          ▼                              ▼                                 ▼
┌──────────────────┐       ┌──────────────────────┐          ┌──────────────────────┐
│  config/settings │       │   core/events.py     │          │   core/clock.py      │
│  settings.yaml   │       │   Async Event Bus    │          │   Market Calendar    │
│  secrets.env     │       │   27 Event Types     │          │   Holidays, Hours    │
│                  │       │   Pub/Sub Pattern     │          │   No-Trade Zones     │
└──────────────────┘       └──────────┬───────────┘          └──────────────────────┘
                                      │
              ┌───────────────────────┬┴──────────────────────────┐
              │                       │                            │
              ▼                       ▼                            ▼
   ┌─────────────────┐   ┌─────────────────────┐    ┌─────────────────────┐
   │   DATA LAYER    │   │    RISK LAYER       │    │   STRATEGY LAYER    │
   │                 │   │                     │    │   (Phase 2-3)       │
   └────────┬────────┘   └──────────┬──────────┘    └──────────┬──────────┘
            │                       │                           │
            ▼                       ▼                           ▼
   ┌─────────────────┐   ┌─────────────────────┐    ┌─────────────────────┐
   │  EXECUTION      │   │   MONITORING        │    │   ML LAYER          │
   │  (Phase 3)      │   │   (Implemented)     │    │   (Phase 2-2b)      │
   └─────────────────┘   └────────┬────────────┘    └─────────────────────┘
                                  │
                                  ▼
                         ┌─────────────────────┐
                         │  TELEGRAM ALERTER   │
                         │  Health Check Loop  │──► Telegram Bot → Phone
                         │  EOD Summary Loop   │
                         └─────────────────────┘
```

---

## Data Layer — Three-Stage Market Data Pipeline

```
                    ┌──────────────────────────────────────┐
                    │  IBKR TWS / Gateway (Paper or Live)  │
                    │  Port 7497 (paper) / 7496 (live)     │
                    └──────────────────┬───────────────────┘
                                       │
                    ┌──────────────────▼───────────────────┐
                    │      data/ibkr_connector.py          │
                    │  ┌─────────────────────────────────┐ │
                    │  │ Async Watchdog (5s heartbeat)   │ │
                    │  │ order_map (keyed by permId)     │ │
                    │  │ position_map (keyed by conId)   │ │
                    │  │ 4-step reconnect + offline sync │ │
                    │  │ Data line tracker (100 max)     │ │
                    │  └─────────────────────────────────┘ │
                    └──────────────────┬───────────────────┘
                                       │
          ┌────────────────────────────┼────────────────────────────┐
          │                            │                            │
          ▼                            ▼                            ▼

┌───────────────────┐    ┌───────────────────┐    ┌───────────────────────┐
│  STAGE 1          │    │  STAGE 2          │    │  STAGE 3              │
│  Snapshot Scan    │    │  Greeks Stream    │    │  Persistent Stream    │
│                   │    │                   │    │                       │
│  50 tickers       │    │  Top 8 candidates │    │  Top 3 contracts      │
│  snapshot=True    │    │  ~1s stream each  │    │  Held open for live   │
│  0 data lines     │    │  genericTick=100  │    │  Greeks + bid/ask     │
│  Price/Vol/Spread │    │  Delta/Gamma/IV   │    │  Tick aggregation     │
│  Cancel immediate │    │  Cancel after     │    │  5m bar generation    │
│                   │    │  qualification    │    │                       │
│  Rank → Top 8 ──►│    │  Qualify → Top 3─►│    │  Store to DB          │
└───────────────────┘    └───────────────────┘    └───────────────────────┘
  0 persistent lines       Transient only           ≤3 persistent lines

              ─────────── IBKR 100-LINE LIMIT ───────────
              Total: ≤3 persistent + 10 reserved for TWS GUI = 13 max
```

---

## Event Bus — Cross-Module Communication

```
┌─────────────────────────────────────────────────────────────────────┐
│                     core/events.py — Event Bus                      │
│                  asyncio.gather (error isolation)                    │
├─────────────────────────────────────────────────────────────────────┤
│                                                                     │
│  FILL_RECEIVED ──────►  kill_switch.on_fill()                      │
│                 ──────►  pdt_counter.on_fill()                     │
│                 ──────►  [Phase 5] fill_tracker                    │
│                                                                     │
│  POSITION_UPDATED ───►  kill_switch.on_position_update()           │
│                   ───►  [Phase 3] portfolio_risk                   │
│                                                                     │
│  KILL_SWITCH_TRIGGERED ►  [Phase 3] order_manager.cancel_all()     │
│                        ►  telegram_alerter._on_kill_switch()       │
│                                                                     │
│  CONNECTION_LOST ────►  telegram_alerter._on_connection_lost()     │
│  CONNECTION_RESTORED ►  telegram_alerter._on_connection_restored() │
│                      ►  [Phase 3] order_manager.reconcile()        │
│                                                                     │
│  REGIME_CHANGED ─────►  telegram_alerter._on_regime_changed()     │
│                  ─────►  [Phase 3] signal_gate                     │
│                  ─────►  [Phase 3] position_sizer                  │
│                                                                     │
│  PROTECT_MODE_ENTERED ► telegram_alerter._on_protect_mode()        │
│  DRAWDOWN_THRESHOLD ──► telegram_alerter._on_drawdown()            │
│                                                                     │
│  CORPORATE_ACTION ───►  corporate_actions.adjust_bars()            │
│                   ───►  features.regenerate()                      │
│                                                                     │
│  PDT_LIMIT_REACHED ──►  telegram_alerter._on_pdt_limit()          │
│                   ──►  [Phase 3] signal_gate (swing-only)          │
│  DAILY_RESET ────────►  pdt_counter.daily_reset()                  │
│                  ────►  kill_switch.daily_reset()                   │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
```

---

## Database Layer — PostgreSQL Schema

```
┌────────────────────────────────────────────────────────────────────────┐
│                    PostgreSQL 16 (Docker)                               │
│                    db/schema.sql — 16 tables                           │
├────────────────────────────────────────────────────────────────────────┤
│                                                                        │
│  REFERENCE DATA                                                        │
│  ┌──────────────┐    ┌────────────────────┐                           │
│  │  instruments  │◄───│  corporate_actions  │                          │
│  │  (49 tickers) │    │  splits/dividends   │                          │
│  └──────┬───────┘    └────────────────────┘                           │
│         │ FK                                                           │
│  ───────┼──────────────────────────────────────────────                │
│         │                                                              │
│  MARKET DATA (Partitioned by Month — 2024-2028)                       │
│  ┌──────▼───────┐    ┌────────────────────┐    ┌───────────────┐      │
│  │    bars       │    │ option_snapshots    │    │  iv_surface    │     │
│  │  OHLCV + adj  │    │ Greeks + OI + IV   │    │  strike × exp  │     │
│  │  5m/1h/daily  │    │ bid/ask/volume     │    │                │     │
│  └──────────────┘    └────────────────────┘    └───────────────┘      │
│                                                                        │
│  FEATURE STORE (Dual Format)                                           │
│  ┌──────────────┐    ┌────────────────────┐                           │
│  │   features    │    │  feature_vectors    │                          │
│  │  Normalized   │    │  JSONB blob         │                          │
│  │  (IC monitor) │    │  (ML training)      │                          │
│  └──────────────┘    └────────────────────┘                           │
│                                                                        │
│  TRADING (Phase 3+)                                                    │
│  ┌──────────────┐    ┌────────────────────┐                           │
│  │   trades      │◄───│    trade_legs       │                          │
│  │  Entry/exit   │    │  Fill records       │                          │
│  │  P&L, regime  │    │  Pyramid legs       │                          │
│  └──────────────┘    └────────────────────┘                           │
│                                                                        │
│  RISK STATE (Crash Recovery)                                           │
│  ┌──────────────┐    ┌────────────────────┐                           │
│  │  daily_state  │    │    pdt_trades       │                          │
│  │  P&L, streak  │    │  Rolling 5-day      │                          │
│  │  drawdown %   │    │  window tracker     │                          │
│  └──────────────┘    └────────────────────┘                           │
│                                                                        │
│  ATTRIBUTION (Phase 5)                                                 │
│  ┌───────────────┐  ┌──────────────┐  ┌──────────┐  ┌─────────────┐  │
│  │ attr_model     │  │ attr_regime  │  │ attr_slip│  │ attr_constr │  │
│  │ P&L by model   │  │ P&L by rgm  │  │ slippage │  │ blocked sigs│  │
│  └───────────────┘  └──────────────┘  └──────────┘  └─────────────┘  │
│                                                                        │
│  ┌──────────────┐                                                      │
│  │  system_log   │                                                     │
│  │  Structured   │                                                     │
│  │  event log    │                                                     │
│  └──────────────┘                                                      │
└────────────────────────────────────────────────────────────────────────┘
```

---

## Risk Layer — Defense-in-Depth

```
                        ┌───────────────────────┐
                        │   INCOMING TRADE       │
                        │   Signal / Fill        │
                        └───────────┬───────────┘
                                    │
              ┌─────────────────────▼─────────────────────┐
              │  LAYER 1: Kill Switch (Event-Driven)      │
              │  Formula: realized + min(unrealized, 0)   │
              │  Threshold: 1.5% of account               │
              │  Fires on EVERY fill + position update    │
              │  30-second fallback polling backup         │
              │  Result: HALT ALL TRADING if breached     │
              └─────────────────────┬─────────────────────┘
                                    │ Pass
              ┌─────────────────────▼─────────────────────┐
              │  LAYER 2: PDT Counter                     │
              │  Rolling 5-business-day window             │
              │  Max 3 day trades (FINRA 4210)            │
              │  Swing-only fallback: DTE ≥ 7 only       │
              │  Result: BLOCK intraday if at limit       │
              └─────────────────────┬─────────────────────┘
                                    │ Pass
              ┌─────────────────────▼─────────────────────┐
              │  LAYER 3: Drawdown Ladder (Phase 3)       │
              │  5% DD → reduce 25%                       │
              │  8% DD → reduce 50%                       │
              │  10% DD → pause 3 days                    │
              │  15% DD → full stop, manual review        │
              └─────────────────────┬─────────────────────┘
                                    │ Pass
              ┌─────────────────────▼─────────────────────┐
              │  LAYER 4: Portfolio Constraints (Phase 3)  │
              │  Max 5 open positions                      │
              │  Max 2 per GICS sector                    │
              │  Max 3 correlated (EWMA > 0.75)           │
              │  Portfolio beta ≤ 2.0                      │
              │  Max 8% premium at risk                   │
              └─────────────────────┬─────────────────────┘
                                    │ Pass
              ┌─────────────────────▼─────────────────────┐
              │  LAYER 5: Position Sizer (Phase 3)        │
              │  contracts = risk_budget / eff_stop       │
              │  risk_budget = account × 1%               │
              │  Adjusted by: streak, drawdown, regime    │
              └─────────────────────┬─────────────────────┘
                                    │
                        ┌───────────▼───────────┐
                        │   ORDER APPROVED       │
                        │   → Execution Layer    │
                        └───────────────────────┘
```

---

## Full Trade Lifecycle

```
 SCAN                  QUALIFY               SIGNAL                EXECUTE              MANAGE
 ─────                 ───────               ──────                ───────              ──────

 Snapshot 50       ──► Greeks for 8     ──► ML Confidence    ──► Size Position    ──► Dual Stops
 tickers               candidates           ≥ 60%                 1% risk cap          ATR-based
 (Stage 1)             (Stage 2)            + 2 confirms          + spread cost        + 40% decay
      │                     │                + 3:1 R/R                │                    │
      │                     │                + Trend template         │                    │
      │                     │                + Regime allows          │                    │
      │                     │                + Liquidity OK           │                    │
      │                     │                     │                   │                    │
      ▼                     ▼                     ▼                   ▼                    ▼
 Rank by            Select strikes       Portfolio             Pyramid             Profit Ladder
 volume/MA          DTE 14-30            Construction          50/30/20            1x → breakeven
                    Delta 0.30-0.50      Alpha score           Minervini           2x → take 25%
                    OI ≥ 500             rank + alloc                              3x → take 25%
                    Spread ≤ $0.15                                                 5x → take 50%
```

---

## Regime Detection — Strategy Activation Matrix

```
                    ┌─────────────────────────────────────┐
                    │       REGIME CLASSIFIER              │
                    │  ADX(14) + Hurst(60d) + VIX %ile    │
                    │  + Realized Vol + SPY Direction      │
                    └──────────────┬──────────────────────┘
                                   │
          ┌────────────┬───────────┼───────────┬────────────┐
          ▼            ▼           ▼           ▼            ▼
    ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
    │ TRENDING │ │ MEAN-REV │ │ HIGH-VOL │ │ LOW-VOL  │ │  CRISIS  │
    │          │ │          │ │          │ │          │ │          │
    │ ADX > 25 │ │ ADX < 20 │ │ VIX 70-  │ │ VIX <    │ │ VIX ≥    │
    │ Hurst>55 │ │ Hurst<45 │ │ 89th %   │ │ 20th %   │ │ 90th %   │
    │          │ │          │ │          │ │          │ │          │
    │ Size:100%│ │ Size: 75%│ │ Size: 50%│ │ Size:100%│ │ Size: 0% │
    │ All      │ │ RSI/BB   │ │ ML ≥ 70% │ │ Breakout │ │ FULL     │
    │ setups   │ │ only     │ │ only     │ │ watch    │ │ STOP     │
    └──────────┘ └──────────┘ └──────────┘ └──────────┘ └──────────┘
```

---

## ML Pipeline — Phase 2 → 2b Evolution

```
 PHASE 2: Single Model                    PHASE 2b: Ensemble (after 150 trades)
 ─────────────────────                    ────────────────────────────────────────

 ┌─────────────────────┐                  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
 │  XGBoost Baseline   │                  │ Model A  │ │ Model B  │ │ Model C  │ │ Model D  │
 │  All features       │          ──►     │ Trend /  │ │ Options  │ │ Vol /    │ │ Mean-Rev │
 │  Binary classifier  │                  │ Momentum │ │ Micro-   │ │ Regime   │ │ RSI/BB   │
 │  Platt calibration  │                  │          │ │ structure│ │          │ │ extremes │
 │  Confidence ≥ 60%   │                  └────┬─────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘
 └─────────────────────┘                       │            │            │            │
                                               └────────────┼────────────┘            │
                                                            ▼                         │
                                               ┌────────────────────────┐             │
                                               │   Meta-Allocator       │◄────────────┘
                                               │   Weighted combiner    │
                                               │   ≥ 2 of 4 must agree │
                                               │   Ensemble ≥ 0.60     │
                                               └────────────────────────┘

 Training: Weekly (Saturday) + emergency on PSI > 25%
 Monitoring: IC per feature (retire if < 0.01 for 60d), PSI drift detection
```

---

## External Services & Data Flow

```
┌─────────────────────────────────────────────────────────────────┐
│                    EXTERNAL SERVICES                             │
│                                                                  │
│  ┌─────────────┐  ┌─────────────┐  ┌──────────┐  ┌──────────┐ │
│  │ IBKR TWS /  │  │ Polygon.io  │  │ yfinance │  │ Telegram │ │
│  │ Gateway     │  │ REST API    │  │          │  │ Bot API  │ │
│  │             │  │             │  │          │  │          │ │
│  │ Real-time   │  │ News/sent.  │  │ Hist.    │  │ Alerts   │ │
│  │ quotes,     │  │ Historical  │  │ daily    │  │ fills,   │ │
│  │ Greeks,     │  │ intraday    │  │ OHLCV    │  │ risk,    │ │
│  │ orders,     │  │ bars        │  │ backfill │  │ regime   │ │
│  │ fills       │  │             │  │          │  │ changes  │ │
│  └──────┬──────┘  └──────┬──────┘  └────┬─────┘  └────▲─────┘ │
│         │                │               │              │       │
└─────────┼────────────────┼───────────────┼──────────────┼───────┘
          │                │               │              │
          ▼                ▼               ▼              │
┌─────────────────────────────────────────────────────────┼───────┐
│                    TRADING BOT                           │       │
│                                                          │       │
│  ┌──────────────┐  ┌────────────┐  ┌────────────┐      │       │
│  │ ibkr_        │  │ polygon_   │  │ historical │      │       │
│  │ connector    │  │ client     │  │ backfill   │      │       │
│  └──────┬───────┘  └─────┬──────┘  └─────┬──────┘      │       │
│         │                │               │              │       │
│         └────────────────┼───────────────┘              │       │
│                          ▼                              │       │
│               ┌─────────────────────┐                   │       │
│               │   data/normalizer   │                   │       │
│               │   Source priority:  │                   │       │
│               │   IBKR > Polygon    │                   │       │
│               │   > yfinance        │                   │       │
│               └──────────┬──────────┘                   │       │
│                          ▼                              │       │
│               ┌─────────────────────┐                   │       │
│               │   PostgreSQL 16     │                   │       │
│               │   (Docker)          │                   │       │
│               └──────────┬──────────┘                   │       │
│                          ▼                              │       │
│               ┌─────────────────────┐                   │       │
│               │  features/pipeline  │                   │       │
│               │  technical + regime │                   │       │
│               │  + options features │                   │       │
│               └──────────┬──────────┘                   │       │
│                          ▼                              │       │
│               ┌─────────────────────┐                   │       │
│               │  strategy/          │                   │       │
│               │  regime → signal    │                   │       │
│               │  → construction     │                   │       │
│               └──────────┬──────────┘                   │       │
│                          ▼                              │       │
│               ┌─────────────────────┐   ┌──────────────┐ │       │
│               │  execution/         │──►│ monitoring/   │─┘       │
│               │  orders → stops     │   │ telegram_    │         │
│               │  → pyramiding       │   │ alerts.py    │         │
│               └─────────────────────┘   │ db_queries   │         │
│                                          │ weekly_report│         │
│               ┌─────────────────────┐   └──────────────┘         │
│               │  core/events.py     │          ▲                  │
│               │  Event Bus ─────────┼──────────┘                  │
│               │  (7 alert events)   │  Subscribes to:             │
│               └─────────────────────┘  CONNECTION_LOST/RESTORED   │
│                                         KILL_SWITCH_TRIGGERED     │
│                                         PDT_LIMIT_REACHED         │
│                                         REGIME_CHANGED            │
│                                         PROTECT_MODE_ENTERED      │
│                                         DRAWDOWN_THRESHOLD_HIT    │
└─────────────────────────────────────────────────────────────────┘
```

---

## Monitoring Agent — Telegram Alert Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│               monitoring/telegram_alerts.py                      │
│               TelegramAlerter (singleton)                        │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌─────────────────┐   ┌───────────────────┐                   │
│  │  Event Handlers  │   │  Background Loops  │                   │
│  │                  │   │                    │                   │
│  │  _on_connection_ │   │  Health Check Loop │                   │
│  │    lost/restored │   │  (every 5 min,     │                   │
│  │  _on_kill_switch │   │   market hours)    │                   │
│  │  _on_pdt_limit   │   │  → data gap check  │                   │
│  │  _on_regime_     │   │  → DB health check  │                   │
│  │    changed       │   │                    │                   │
│  │  _on_protect_    │   │  EOD Summary Loop  │                   │
│  │    mode          │   │  (4:05 PM ET daily)│                   │
│  │  _on_drawdown    │   │  → daily stats     │                   │
│  └────────┬─────────┘   └────────┬───────────┘                   │
│           │                      │                               │
│           └──────────┬───────────┘                               │
│                      ▼                                           │
│           ┌─────────────────────┐                                │
│           │  send_message()     │  Rate-limited: 1 msg/min       │
│           │  parse_mode=HTML    │  per alert type                 │
│           └────────┬────────────┘                                │
│                    │                                              │
└────────────────────┼──────────────────────────────────────────────┘
                     │
                     ▼
            ┌─────────────────┐
            │  Telegram Bot   │──► Your Phone
            │  Bot API        │    (Sunny)
            └─────────────────┘

  Data flow for health checks:
    monitoring/db_queries.py ──► PostgreSQL
    └── get_bars_count_since()     (detect data gaps)
    └── get_daily_summary()        (EOD report data)
    └── get_system_health()        (DB + pool status)
    └── get_weekly_stats()         (weekly report data)
```
