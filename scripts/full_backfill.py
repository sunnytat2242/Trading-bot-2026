"""
Full data backfill — seeds instruments, daily bars, VIX, intraday bars, features.

Runs everything that does NOT require IBKR:
    1. Seed 49 instruments (init_db.py data)
    2. Backfill 2 years daily bars via yfinance (all tickers + ^VIX)
    3. Backfill 1h bars via Polygon (6 months, top 10 tickers)
    4. Compute + store technical features from daily bars
    5. Classify current market regime using real VIX + SPY data

Usage:
    python scripts/full_backfill.py
"""

from __future__ import annotations

import asyncio
import logging
import math
import sys
from datetime import datetime, timedelta, timezone, date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.models import Bar, Timeframe
from db.connection import db

logger = logging.getLogger(__name__)


# ================================================================
# Step 1: Seed instruments
# ================================================================

SEED_INSTRUMENTS = [
    ("AAPL", "Apple Inc.", "Information Technology", "Technology Hardware"),
    ("MSFT", "Microsoft Corp.", "Information Technology", "Systems Software"),
    ("AMZN", "Amazon.com Inc.", "Consumer Discretionary", "Internet & Direct Marketing"),
    ("NVDA", "NVIDIA Corp.", "Information Technology", "Semiconductors"),
    ("GOOG", "Alphabet Inc. Class C", "Communication Services", "Interactive Media"),
    ("GOOGL", "Alphabet Inc. Class A", "Communication Services", "Interactive Media"),
    ("META", "Meta Platforms Inc.", "Communication Services", "Interactive Media"),
    ("TSLA", "Tesla Inc.", "Consumer Discretionary", "Automobile Manufacturers"),
    ("AMD", "Advanced Micro Devices", "Information Technology", "Semiconductors"),
    ("NFLX", "Netflix Inc.", "Communication Services", "Movies & Entertainment"),
    ("SPY", "SPDR S&P 500 ETF", "ETF", "ETF"),
    ("QQQ", "Invesco QQQ Trust", "ETF", "ETF"),
    ("IWM", "iShares Russell 2000 ETF", "ETF", "ETF"),
    ("JPM", "JPMorgan Chase & Co.", "Financials", "Diversified Banks"),
    ("BAC", "Bank of America Corp.", "Financials", "Diversified Banks"),
    ("GS", "Goldman Sachs Group", "Financials", "Investment Banking"),
    ("V", "Visa Inc.", "Financials", "Transaction Processing"),
    ("MA", "Mastercard Inc.", "Financials", "Transaction Processing"),
    ("DIS", "Walt Disney Co.", "Communication Services", "Movies & Entertainment"),
    ("CRM", "Salesforce Inc.", "Information Technology", "Application Software"),
    ("ADBE", "Adobe Inc.", "Information Technology", "Application Software"),
    ("PYPL", "PayPal Holdings", "Financials", "Transaction Processing"),
    ("SQ", "Block Inc.", "Financials", "Transaction Processing"),
    ("SHOP", "Shopify Inc.", "Information Technology", "Application Software"),
    ("UBER", "Uber Technologies", "Industrials", "Ground Transportation"),
    ("COIN", "Coinbase Global", "Financials", "Financial Exchanges"),
    ("MSTR", "Strategy Inc.", "Information Technology", "Application Software"),
    ("ORCL", "Oracle Corp.", "Information Technology", "Application Software"),
    ("PLTR", "Palantir Technologies Inc.", "Information Technology", "Application Software"),
    ("ASML", "ASML Holding N.V.", "Information Technology", "Semiconductor Equipment"),
    ("XOM", "Exxon Mobil Corp.", "Energy", "Integrated Oil & Gas"),
    ("CVX", "Chevron Corp.", "Energy", "Integrated Oil & Gas"),
    ("LLY", "Eli Lilly and Co.", "Health Care", "Pharmaceuticals"),
    ("UNH", "UnitedHealth Group", "Health Care", "Managed Health Care"),
    ("JNJ", "Johnson & Johnson", "Health Care", "Pharmaceuticals"),
    ("PFE", "Pfizer Inc.", "Health Care", "Pharmaceuticals"),
    ("MRNA", "Moderna Inc.", "Health Care", "Biotechnology"),
    ("HD", "Home Depot Inc.", "Consumer Discretionary", "Home Improvement Retail"),
    ("LOW", "Lowe's Cos.", "Consumer Discretionary", "Home Improvement Retail"),
    ("COST", "Costco Wholesale", "Consumer Staples", "Hypermarkets"),
    ("WMT", "Walmart Inc.", "Consumer Staples", "Hypermarkets"),
    ("KO", "Coca-Cola Co.", "Consumer Staples", "Soft Drinks"),
    ("PEP", "PepsiCo Inc.", "Consumer Staples", "Soft Drinks"),
    ("MCD", "McDonald's Corp.", "Consumer Discretionary", "Restaurants"),
    ("SBUX", "Starbucks Corp.", "Consumer Discretionary", "Restaurants"),
    ("BA", "Boeing Co.", "Industrials", "Aerospace & Defense"),
    ("CAT", "Caterpillar Inc.", "Industrials", "Construction Machinery"),
    ("DE", "Deere & Co.", "Industrials", "Agricultural Machinery"),
    ("GE", "GE Aerospace", "Industrials", "Aerospace & Defense"),
    ("RTX", "RTX Corp.", "Industrials", "Aerospace & Defense"),
    ("INTC", "Intel Corp.", "Information Technology", "Semiconductors"),
    ("MU", "Micron Technology", "Information Technology", "Semiconductors"),
    ("AVGO", "Broadcom Inc.", "Information Technology", "Semiconductors"),
    ("QCOM", "QUALCOMM Inc.", "Information Technology", "Semiconductors"),
    ("ARM", "Arm Holdings", "Information Technology", "Semiconductors"),
    ("AGQ", "ProShares Ultra Silver", "ETF", "Leveraged ETF"),
    ("UGL", "ProShares Ultra Gold", "ETF", "Leveraged ETF"),
]


async def _missing_seed_tickers() -> set[str]:
    seeded = {ticker for ticker, *_ in SEED_INSTRUMENTS}
    rows = await db.fetch("SELECT ticker FROM instruments WHERE ticker = ANY($1::text[])", list(seeded))
    present = {row["ticker"] for row in rows}
    return seeded - present


async def seed_instruments():
    """Ensure all 49 instruments are in the database."""
    await db.executemany(
        """
        INSERT INTO instruments (ticker, name, gics_sector, gics_industry, in_watchlist)
        VALUES ($1, $2, $3, $4, true)
        ON CONFLICT (ticker) DO NOTHING
        """,
        [(t, n, s, i) for t, n, s, i in SEED_INSTRUMENTS],
    )
    missing_after_seed = await _missing_seed_tickers()
    if missing_after_seed:
        raise RuntimeError(f"Seed verification failed; still missing: {sorted(missing_after_seed)}")
    count = await db.fetchval("SELECT COUNT(*) FROM instruments")
    logger.info(f"Instruments seeded/verified: {count} total")
    return count


# ================================================================
# Step 2: Backfill daily bars via yfinance
# ================================================================

async def backfill_daily_bars():
    """Fetch 2 years of daily OHLCV for all instruments + VIX."""
    import yfinance as yf

    rows = await db.fetch("SELECT instrument_id, ticker FROM instruments ORDER BY ticker")
    tickers = {r["ticker"]: r["instrument_id"] for r in rows}

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=settings.data.historical_daily_years * 365)

    total_bars = 0
    errors = 0

    # Add VIX to the download (not in instruments table, handle specially)
    all_tickers = list(tickers.keys())
    logger.info(f"Downloading daily bars for {len(all_tickers)} tickers...")

    # Download one ticker at a time (yfinance v1.2+ batch downloads changed format)
    for ticker in all_tickers:
        instrument_id = tickers.get(ticker)
        if not instrument_id:
            continue

        try:
            loop = asyncio.get_event_loop()
            df = await loop.run_in_executor(
                None,
                lambda t=ticker: yf.download(t, start=start, end=end, progress=False),
            )

            if df.empty:
                logger.warning(f"  {ticker}: empty response")
                errors += 1
                continue

            # yfinance v1.2+ uses MultiIndex columns — flatten them
            if hasattr(df.columns, 'levels') and len(df.columns.levels) > 1:
                df.columns = df.columns.get_level_values(0)

            bars = []
            for idx, row_data in df.iterrows():
                try:
                    open_price = float(row_data["Open"])
                    high_price = float(row_data["High"])
                    low_price = float(row_data["Low"])
                    close_price = float(row_data["Close"])
                    volume = float(row_data["Volume"])
                    if not all(math.isfinite(v) for v in (open_price, high_price, low_price, close_price, volume)):
                        continue
                    bars.append((
                        instrument_id,
                        Timeframe.D1.value,
                        idx.to_pydatetime().replace(tzinfo=timezone.utc),
                        open_price,
                        high_price,
                        low_price,
                        close_price,
                        int(volume),
                        "yfinance",
                        1.0,  # adj_factor
                    ))
                except (ValueError, TypeError):
                    continue

            if bars:
                await db.executemany(
                    """
                    INSERT INTO bars (instrument_id, timeframe, bar_time,
                        open, high, low, close, volume, source, adj_factor)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    ON CONFLICT (instrument_id, timeframe, bar_time) DO NOTHING
                    """,
                    bars,
                )
                total_bars += len(bars)
                logger.info(f"  {ticker}: {len(bars)} bars")

        except Exception as e:
            errors += 1
            logger.error(f"  {ticker} failed: {e}")

    # Also download VIX separately (not in instruments table but we need it)
    logger.info("Downloading VIX history...")
    try:
        loop = asyncio.get_event_loop()
        vix_df = await loop.run_in_executor(
            None,
            lambda: yf.download("^VIX", start=start, end=end, progress=False),
        )
        if not vix_df.empty:
            # Flatten MultiIndex columns if present
            if hasattr(vix_df.columns, 'levels') and len(vix_df.columns.levels) > 1:
                vix_df.columns = vix_df.columns.get_level_values(0)

            # Store VIX closes in a simple format for regime classifier
            vix_closes = []
            for idx, row_data in vix_df.iterrows():
                try:
                    vix_closes.append(float(row_data["Close"]))
                except (ValueError, TypeError):
                    continue
            logger.info(f"  VIX: {len(vix_closes)} data points downloaded")

            # Write to a local file for quick regime seeding
            vix_path = Path(__file__).parent.parent / "data" / "vix_history.csv"
            with open(vix_path, "w") as f:
                f.write("date,close\n")
                for idx, row_data in vix_df.iterrows():
                    try:
                        f.write(f"{idx.strftime('%Y-%m-%d')},{float(row_data['Close']):.2f}\n")
                    except (ValueError, TypeError):
                        continue
            logger.info(f"  VIX history saved to {vix_path}")
    except Exception as e:
        logger.error(f"VIX download failed: {e}")

    logger.info(f"Daily backfill complete: {total_bars} bars, {errors} errors")
    return total_bars


# ================================================================
# Step 3: Backfill intraday bars via Polygon
# ================================================================

async def backfill_intraday_polygon():
    """Fetch 1h bars (30 days) for top 10 tickers via Polygon."""
    from data.polygon_client import polygon

    if not settings.polygon.api_key:
        logger.warning("No Polygon API key — skipping intraday backfill")
        return 0

    # Top 10 most liquid tickers
    top_tickers = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA", "AMD", "META", "AMZN", "GOOGL"]

    rows = await db.fetch("SELECT instrument_id, ticker FROM instruments WHERE ticker = ANY($1)", top_tickers)
    ticker_map = {r["ticker"]: r["instrument_id"] for r in rows}

    end = datetime.now(timezone.utc)
    start_1h = end - timedelta(days=30)  # 30 days of 1h bars (Polygon free tier limit)

    total_bars = 0
    for ticker in top_tickers:
        instrument_id = ticker_map.get(ticker)
        if not instrument_id:
            continue

        try:
            raw_bars = await polygon.get_historical_bars(
                ticker, "1/hour",
                start_1h.strftime("%Y-%m-%d"),
                end.strftime("%Y-%m-%d"),
            )

            if not raw_bars:
                logger.warning(f"  {ticker}: no 1h bars from Polygon")
                continue

            bars = []
            for bar in raw_bars:
                bars.append((
                    instrument_id,
                    Timeframe.H1.value,
                    datetime.fromtimestamp(bar["t"] / 1000, tz=timezone.utc),
                    float(bar["o"]),
                    float(bar["h"]),
                    float(bar["l"]),
                    float(bar["c"]),
                    int(bar.get("v", 0)),
                    "polygon",
                    1.0,
                ))

            if bars:
                await db.executemany(
                    """
                    INSERT INTO bars (instrument_id, timeframe, bar_time,
                        open, high, low, close, volume, source, adj_factor)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    ON CONFLICT (instrument_id, timeframe, bar_time) DO NOTHING
                    """,
                    bars,
                )
                total_bars += len(bars)
                logger.info(f"    {ticker}: {len(bars)} 1h bars stored")

        except Exception as e:
            logger.error(f"    {ticker} 1h failed: {e}")

    await polygon.close()
    logger.info(f"Intraday backfill complete: {total_bars} bars")
    return total_bars


# ================================================================
# Step 4: Compute + store technical features
# ================================================================

async def compute_and_store_features():
    """Compute technical features from daily bars and store in feature_vectors."""
    from features.technical import compute_technical_features
    from core.models import Bar as BarModel

    rows = await db.fetch("SELECT instrument_id, ticker FROM instruments ORDER BY ticker")
    total_features = 0

    for row in rows:
        ticker = row["ticker"]
        instrument_id = row["instrument_id"]

        # Fetch daily bars
        bar_rows = await db.fetch(
            """
            SELECT * FROM bars
            WHERE instrument_id = $1 AND timeframe = '1d'
            ORDER BY bar_time ASC
            """,
            instrument_id,
        )

        if len(bar_rows) < 252:
            logger.debug(f"  {ticker}: only {len(bar_rows)} daily bars (need 252), skipping features")
            continue

        # Convert to Bar objects
        bars = [
            BarModel(
                instrument_id=instrument_id,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=r["bar_time"],
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=int(r["volume"]),
                source=r.get("source", "yfinance"),
            )
            for r in bar_rows
        ]

        # Compute features for most recent bar
        features = compute_technical_features(bars[-252:] if len(bars) > 252 else bars)
        if not features:
            continue

        # Store as feature_vector (JSONB) — filter out NaN/Inf values
        import json
        import math
        clean_features = {
            k: round(v, 6) for k, v in features.items()
            if isinstance(v, (int, float)) and not math.isnan(v) and not math.isinf(v)
        }
        if not clean_features:
            logger.warning(f"  {ticker}: all features are NaN, skipping")
            continue

        await db.execute(
            """
            INSERT INTO feature_vectors (instrument_id, timeframe, feature_time, features)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (instrument_id, timeframe, feature_time) DO UPDATE
              SET features = EXCLUDED.features
            """,
            instrument_id,
            Timeframe.D1.value,
            bars[-1].bar_time,
            json.dumps(clean_features),
        )
        total_features += 1
        logger.info(f"  {ticker}: {len(features)} features computed (ADX={features.get('adx_14', 0):.1f}, Hurst={features.get('hurst', 0):.3f})")

    logger.info(f"Features computed for {total_features} tickers")
    return total_features


# ================================================================
# Step 5: Classify current market regime
# ================================================================

async def classify_regime():
    """Classify current market regime using real data."""
    from strategy.regime_classifier import regime_classifier

    # Load VIX history
    vix_path = Path(__file__).parent.parent / "data" / "vix_history.csv"
    if vix_path.exists():
        vix_closes = []
        for line in vix_path.read_text().splitlines()[1:]:  # skip header
            try:
                _, close = line.split(",")
                vix_closes.append(float(close))
            except ValueError:
                continue
        regime_classifier.seed_vix_history(vix_closes)
        current_vix = vix_closes[-1] if vix_closes else 0
        logger.info(f"VIX history: {len(vix_closes)} days, current VIX={current_vix:.2f}")
    else:
        logger.warning("No VIX history file — regime classification will be UNKNOWN")
        return None

    # Get SPY features for ADX/Hurst
    spy_row = await db.fetchrow("SELECT instrument_id FROM instruments WHERE ticker = 'SPY'")
    if not spy_row:
        logger.warning("SPY not in instruments — can't classify regime")
        return None

    spy_features_row = await db.fetchrow(
        """
        SELECT features FROM feature_vectors
        WHERE instrument_id = $1 AND timeframe = '1d'
        ORDER BY feature_time DESC LIMIT 1
        """,
        spy_row["instrument_id"],
    )

    if not spy_features_row:
        logger.warning("No SPY features computed — can't classify regime")
        return None

    import json
    features = json.loads(spy_features_row["features"])
    adx = features.get("adx_14", 0)
    hurst = features.get("hurst", 0.5)

    # Get recent SPY daily returns for crash detection
    spy_bars = await db.fetch(
        """
        SELECT close FROM bars
        WHERE instrument_id = $1 AND timeframe = '1d'
        ORDER BY bar_time DESC LIMIT 6
        """,
        spy_row["instrument_id"],
    )
    spy_returns = []
    closes = [float(r["close"]) for r in reversed(spy_bars)]
    for i in range(1, len(closes)):
        spy_returns.append((closes[i] - closes[i - 1]) / closes[i - 1])

    # Classify
    regime = await regime_classifier.classify(
        adx=adx, hurst=hurst, vix=current_vix,
        spy_daily_returns=spy_returns,
    )

    status = regime_classifier.get_status()
    logger.info(f"\n{'='*60}")
    logger.info(f"CURRENT MARKET REGIME: {regime.value.upper()}")
    logger.info(f"  ADX={adx:.1f}, Hurst={hurst:.3f}, VIX={current_vix:.2f}")
    logger.info(f"  Active models: {status['active_models']}")
    logger.info(f"  Position size multiplier: {status['size_multiplier']}")
    logger.info(f"  Trading allowed: {status['trading_allowed']}")
    logger.info(f"  Recent SPY returns: {[f'{r:.2%}' for r in spy_returns]}")
    logger.info(f"{'='*60}\n")

    return regime


# ================================================================
# Main
# ================================================================

async def main():
    await db.init()

    logger.info("=" * 60)
    logger.info("FULL DATA BACKFILL — No IBKR Required")
    logger.info("=" * 60)

    # Step 1
    logger.info("\n--- Step 1: Seed instruments ---")
    count = await seed_instruments()

    # Step 2
    logger.info("\n--- Step 2: Backfill daily bars (yfinance, 2 years) ---")
    daily_bars = await backfill_daily_bars()

    # Step 3
    logger.info("\n--- Step 3: Backfill intraday bars (Polygon, 30 days) ---")
    intraday_bars = await backfill_intraday_polygon()

    # Step 4
    logger.info("\n--- Step 4: Compute technical features ---")
    features_count = await compute_and_store_features()

    # Step 5
    logger.info("\n--- Step 5: Classify current regime ---")
    regime = await classify_regime()

    # Summary
    logger.info("\n" + "=" * 60)
    logger.info("BACKFILL SUMMARY")
    logger.info(f"  Instruments: {count}")
    logger.info(f"  Daily bars: {daily_bars}")
    logger.info(f"  Intraday bars: {intraday_bars}")
    logger.info(f"  Features computed: {features_count}")
    logger.info(f"  Current regime: {regime.value if regime else 'UNKNOWN'}")

    # Final DB stats
    bar_count = await db.fetchval("SELECT COUNT(*) FROM bars")
    fv_count = await db.fetchval("SELECT COUNT(*) FROM feature_vectors")
    logger.info(f"  Total bars in DB: {bar_count}")
    logger.info(f"  Total feature vectors: {fv_count}")
    logger.info("=" * 60)

    await db.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(main())
