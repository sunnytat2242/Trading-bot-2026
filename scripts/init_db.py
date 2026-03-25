"""
Database initialization script.

Usage:
    python scripts/init_db.py

Actions:
    1. Creates all tables (runs schema.sql)
    2. Seeds instruments table with S&P 500 tickers + GICS sectors
    3. Creates monthly partitions
    4. Verifies setup
"""

import asyncio
import logging
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from db.connection import db

logger = logging.getLogger(__name__)

# Top ~50 S&P 500 by options volume + liquidity (seed data)
# Full list loaded from CSV or API in production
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
    ("XYZ", "Block Inc.", "Financials", "Transaction Processing"),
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


async def init_database():
    """Initialize database with schema and seed data."""
    await db.init()

    # Check if schema already exists
    exists = await db.fetchval(
        "SELECT EXISTS(SELECT FROM pg_tables WHERE tablename = 'instruments')"
    )

    if exists:
        count = await db.fetchval("SELECT COUNT(*) FROM instruments")
        logger.info(f"Database already initialized ({count} instruments)")

        missing_tickers = await _missing_seed_tickers()
        if missing_tickers:
            logger.info(
                "Instruments table missing %s seeded tickers — seeding missing instruments...",
                len(missing_tickers),
            )
            await _seed_instruments()
    else:
        logger.info("Running schema.sql...")
        schema_path = Path(__file__).parent.parent / "db" / "schema.sql"
        schema_sql = schema_path.read_text()

        # Execute schema (split on statements for asyncpg)
        async with db.acquire() as conn:
            await conn.execute(schema_sql)

        logger.info("Schema created successfully")
        await _seed_instruments()

    # Verify
    count = await db.fetchval("SELECT COUNT(*) FROM instruments")
    tables = await db.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    )
    partition_count = len([t for t in tables if t["tablename"].startswith("bars_")])

    logger.info(f"Database ready: {count} instruments, {len(tables)} tables, {partition_count} partitions")

    await db.close()


async def _seed_instruments():
    """Insert seed instruments."""
    await db.executemany(
        """
        INSERT INTO instruments (ticker, name, gics_sector, gics_industry, in_watchlist)
        VALUES ($1, $2, $3, $4, true)
        ON CONFLICT (ticker) DO NOTHING
        """,
        [
            (ticker, name, sector, industry)
            for ticker, name, sector, industry in SEED_INSTRUMENTS
        ],
    )
    missing_after_seed = await _missing_seed_tickers()
    if missing_after_seed:
        raise RuntimeError(f"Seed verification failed; still missing: {sorted(missing_after_seed)}")
    logger.info(f"Seeded/verified {len(SEED_INSTRUMENTS)} instruments")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(init_database())
