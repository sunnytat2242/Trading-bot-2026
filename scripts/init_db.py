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

from config.instruments import SEED_INSTRUMENTS
from db.connection import db

logger = logging.getLogger(__name__)


async def _missing_seed_tickers() -> set[str]:
    seeded = {ticker for ticker, *_ in SEED_INSTRUMENTS}
    rows = await db.fetch(
        "SELECT ticker FROM instruments WHERE ticker = ANY($1::text[])", list(seeded)
    )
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

    logger.info(
        f"Database ready: {count} instruments, {len(tables)} tables, {partition_count} partitions"
    )

    await db.close()


async def _seed_instruments():
    """Insert seed instruments."""
    await db.executemany(
        """
        INSERT INTO instruments (ticker, name, gics_sector, gics_industry, in_watchlist)
        VALUES ($1, $2, $3, $4, true)
        ON CONFLICT (ticker) DO NOTHING
        """,
        [(ticker, name, sector, industry) for ticker, name, sector, industry in SEED_INSTRUMENTS],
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
