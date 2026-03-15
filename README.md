# AI Trading Bot

Personal AI/ML-powered trading bot for US stocks and options markets.

## Quick Start

```bash
# 1. Clone and enter project
cd trading-bot

# 2. Create virtual environment
python -m venv venv
source venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Set up secrets
cp config/secrets.env.example config/secrets.env
# Edit config/secrets.env with your credentials

# 5. Start PostgreSQL
docker-compose up -d

# 6. Verify database
python -c "import asyncio; from db.connection import db; asyncio.run(db.init()); print('DB OK')"
```

## Project Structure

```
trading-bot/
├── config/          # Configuration — single source of truth
├── core/            # Shared models, events, market clock
├── data/            # IBKR connector, market data, corporate actions
├── db/              # PostgreSQL schema, migrations, connection pool
├── docs/            # Design document + architecture breakdown
├── execution/       # Order management, stops, pyramiding
├── features/        # Feature engineering pipeline
├── ml/              # Model training, inference, monitoring
├── monitoring/      # Dashboard, Telegram alerts, attribution
├── risk/            # Kill switch, PDT counter, position sizing
├── scripts/         # Database init, historical backfill, run scripts
├── strategy/        # Regime classifier, signal gate, portfolio construction
└── tests/           # Unit + integration tests
```

## Documentation

- **Design Document:** `docs/design_document.md` — full trading rulebook and system design (9 review sessions)
- **Architecture:** `docs/architecture.md` — task breakdown, database schema, dependency graph, Phase 1 plan

## Build Phases

| Phase | Description | Status |
|-------|-------------|--------|
| Phase 1 | Data pipeline + infrastructure | **In progress** |
| Phase 2 | Single ML model (XGBoost baseline) | Planned |
| Phase 2b | Ensemble architecture (4 specialists) | Planned |
| Phase 3 | Signal + risk layer | Planned |
| Phase 4 | Paper trading (150+ trades) | Planned |
| Phase 5 | Go live + monitoring | Planned |

## Key Constraints

- **IBKR data line limit:** Max 100 concurrent streaming lines (≤10 tickers)
- **PDT rule:** 3 day trades per rolling 5 business days (accounts < $25k)
- **Risk cap:** 1% per trade, 1.5% daily loss cap
- **Paper trading gate:** 150+ trades with positive expectancy before live

## Tech Stack

Python 3.11+ · PostgreSQL 16 · ib_insync · XGBoost · Streamlit · Telegram
