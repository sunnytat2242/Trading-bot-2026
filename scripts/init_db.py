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


async def _run_migrations() -> None:
    """Apply additive schema migrations for tables added after initial schema creation."""
    migrations = [
        (
            "trade_review_labels",
            """
            CREATE TABLE IF NOT EXISTS trade_review_labels (
                review_id               SERIAL PRIMARY KEY,
                trade_id                INTEGER NOT NULL REFERENCES trades(trade_id) ON DELETE CASCADE,
                reviewed_at             TIMESTAMPTZ DEFAULT NOW(),
                reviewer                TEXT NOT NULL DEFAULT 'human',
                setup_family            TEXT NOT NULL,
                entry_confirmation      TEXT NOT NULL,
                direction_alignment     TEXT NOT NULL,
                thesis_confirmed_3bars  BOOLEAN,
                execution_quality       TEXT NOT NULL,
                exit_quality            TEXT NOT NULL,
                dominant_failure        TEXT,
                lesson                  TEXT,
                metadata                JSONB,
                UNIQUE (trade_id)
            );
            CREATE INDEX IF NOT EXISTS idx_trade_review_labels_trade ON trade_review_labels(trade_id);
            CREATE INDEX IF NOT EXISTS idx_trade_review_labels_date  ON trade_review_labels(reviewed_at DESC);
            """,
        ),
    ]
    for table_name, ddl in migrations:
        already = await db.fetchval(
            "SELECT EXISTS(SELECT FROM pg_tables WHERE tablename = $1)", table_name
        )
        if not already:
            async with db.acquire() as conn:
                await conn.execute(ddl)
            logger.info("Migration applied: created table '%s'", table_name)
        else:
            logger.debug("Migration skip: table '%s' already exists", table_name)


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

        await _run_migrations()

        missing_tickers = await _missing_seed_tickers()
        seed_tickers = [t[0] for t in SEED_INSTRUMENTS]
        unwatchlisted = await db.fetchval(
            "SELECT COUNT(*) FROM instruments WHERE ticker = ANY($1::text[]) AND in_watchlist = false",
            seed_tickers,
        )
        if missing_tickers or unwatchlisted:
            logger.info(
                "Instruments table missing %s seeded tickers, %s with in_watchlist=false — re-seeding...",
                len(missing_tickers),
                unwatchlisted,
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
        ON CONFLICT (ticker) DO UPDATE
          SET in_watchlist = true,
              name = EXCLUDED.name,
              gics_sector = EXCLUDED.gics_sector,
              gics_industry = EXCLUDED.gics_industry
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
