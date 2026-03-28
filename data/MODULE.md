# data/ — Data Module

**Status:** Active runtime package

## Purpose

Provides market-data access, broker adapters, normalization, historical utilities, corporate-action handling, and external data clients used by the trading runtime.

This package also contains local research artifacts and generated data files. When you care about runtime behavior, focus on the Python modules rather than the stored parquet or review outputs.

## Main Files And Packages

### `brokers/`

Unified broker abstraction layer. The runtime routes order, position, quote, account, and scanner requests through broker adapters instead of coding directly against one provider.

### `execution/`

Factory and interface layer for the active execution broker used by the runtime.

### `alpaca_connector.py`

Low-level Alpaca connectivity and request helpers used by broker and execution flows.

### `ibkr_connector.py`

Low-level IBKR connectivity, reconnect handling, and market-data / order callbacks.

### `market_data.py` and `market/`

Market-data pipeline and provider abstractions used for scans, snapshots, Greeks, and quote retrieval.

### `corporate_actions.py`

Corporate-action detection and bar-adjustment pipeline to keep stored data usable after splits or dividends.

### `historical.py`

Historical data and backfill helpers used by setup and research flows.

### `normalizer.py`

Canonical bar normalization and persistence helpers.

### `options_chain.py`

Options-chain support surface. Some paths here are still narrower or more incremental than the rest of the package.

### `finnhub_client.py`

External event and research data helpers used by pre-market and enrichment workflows.

## Primary Consumers

- `scripts/run_paper.py`
- `scripts/pre_market_prep.py`
- `engine/scan_cycle.py`
- execution, monitoring, and research scripts across the repo

## Notes

- Older phase language in this file was partially stale.
- If this overview diverges from code, trust the active broker/execution factories, runtime scripts, and tests.
